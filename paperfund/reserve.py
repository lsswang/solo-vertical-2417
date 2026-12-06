"""席位实际仓位压力源接口 + 学校准备金柜（课堂合同 / 已付分录 / 模拟预算）。

本模块在既有穿透台（:mod:`paperfund.platform` + 有理穿透引擎）之上加两层：

1. :class:`PositionBook` / :class:`PressureSourceService`
   —— 只认**已经成交且入账**的真实仓位（直接标的或已获准的基金认购），
   从实际仓位沿冻结季报穿透到具名终端，套用**当期正式行业映射**，
   逐席、逐行业给出压力来源，并标明成交时间、入账时间与映射变更。
   被拒认购不会形成仓位；互持基金的底层红类由吸收方程组一次性解出，
   绝不沿路径重复计数。

2. :class:`SchoolReserveCabinet`
   —— 学校准备金柜独立持有课堂合同、已付分录与模拟预算。它只接受以
   **已封存压力事实**为依据的签缴；材料齐、事实封签校验通过后，才在
   训练资金账户与准备金账户之间做真实的台账转款（借贷分录、幂等键、
   文件锁 + 线程锁），学生可按流水查到本期、归属与实扣金额。

全部金额仍为 :class:`fractions.Fraction` 精确有理数，JSON 中以 ``"12/5"``
字符串保存；纯标准库、离线可重复运行。
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Any, Iterator

from .fracutil import F, FractionCodec, fstr
from .model import APPROVED, IndustryMapping, RiskOrder

# ---------------------------------------------------------------- constants
PERIOD_CURRENT = "2026Q4"
CATEGORY_RED = "IND_RED"
PRESSURE_LINE = 4  # 本期压力线为四份

SEAT_JIA = "SEAT_JIA"  # 甲席：先持三份红类
SEAT_YI = "SEAT_YI"    # 乙席：后来两份，经基准报告正式重分类进红类

ACCT_TRAIN_JIA = "TRAIN_JIA"
ACCT_TRAIN_YI = "TRAIN_YI"
ACCT_RESERVE = "CABINET_RESERVE"
ACCT_BUDGET_POOL = "BUDGET_POOL"

KIND_TRAINING = "TRAINING"
KIND_RESERVE = "RESERVE"
KIND_BUDGET = "BUDGET"

POS_FILLED = "FILLED"          # 已成交且已入账（计入风险）
POS_PENDING = "PENDING"        # 已报未成交（不计）
POS_CANCELLED = "CANCELLED"    # 已撤/被拒（不计）

INSTRUMENT_ASSET = "ASSET"
INSTRUMENT_FUND = "FUND"

MODE_PRORATA = "PRO_RATA_ATTRIBUTION"   # 按实际风险归属共同分担
MODE_CAUSE = "FULL_BY_CAUSING_SEAT"     # 向导致这次过线的席全额清缴

CONTRACT_Q4 = "CONTRACT-CLASS-2026Q4"
CONTRACT_Q3_OLD = "CONTRACT-CLASS-2026Q3-OLD"
PAY_Q4 = "PAY-2026Q4-0001"
VCH_Q4 = "VCH-PAY-2026Q4-0001"
PAY_Q3_OLD = "PAY-2026Q3-0001"
VCH_Q3_OLD = "VCH-PAY-2026Q3-0001"

PAY_PAID = "PAID"
PAY_DRAFT = "DRAFT"
PAY_MATERIALS_BAD = "MATERIALS_INCOMPLETE"

DEBIT = "DEBIT"
CREDIT = "CREDIT"


def iso_now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def sha16(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def canonical_seal(payload: Any) -> str:
    return hashlib.sha256(FractionCodec.canonical_bytes(payload)).hexdigest()


class ReserveError(RuntimeError):
    """准备金柜业务错误基类。"""


class MaterialsIncomplete(ReserveError):
    """签缴材料不齐，柜方拒绝受理且不发生任何转款。"""

    def __init__(self, payment_no: str, missing: list[str]):
        self.payment_no = payment_no
        self.missing = missing
        super().__init__(f"缴款单 {payment_no} 材料不齐，缺：{missing}")


class PressureFactError(ReserveError):
    """压力事实无法从真实仓位结算（缺报告 / 映射未覆盖等）。"""


class VoucherRecheckFailed(ReserveError):
    """旧期凭件按原号复查时封签或分录对不上。"""


# ------------------------------------------------------------- domain bits
@dataclass
class MappingChange:
    """一次正式行业映射变更（如基准报告把某标的重分类进红类）。"""

    change_id: str
    period: str
    asset_id: str
    old_category: str
    new_category: str
    mapping_from_version: str
    mapping_to_version: str
    announced_at: str   # 基准报告正式发布/生效时间
    recorded_at: str    # 柜方/风险席事后登记更正时间
    source_doc: str     # 基准报告编号
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "change_id": self.change_id,
            "period": self.period,
            "asset_id": self.asset_id,
            "old_category": self.old_category,
            "new_category": self.new_category,
            "mapping_from_version": self.mapping_from_version,
            "mapping_to_version": self.mapping_to_version,
            "announced_at": self.announced_at,
            "recorded_at": self.recorded_at,
            "source_doc": self.source_doc,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "MappingChange":
        return cls(**{k: d[k] for k in (
            "change_id", "period", "asset_id", "old_category", "new_category",
            "mapping_from_version", "mapping_to_version", "announced_at",
            "recorded_at", "source_doc")}, note=d.get("note", ""))


@dataclass
class Position:
    """一笔真实仓位：成交、入账后才成为压力来源。"""

    position_id: str
    seat_id: str
    account_id: str           # 对应的训练资金账户
    instrument_type: str      # ASSET | FUND
    instrument_id: str        # 终端标的 id 或基金 id
    amount: Any               # 持仓金额（元/份，Fraction 可 coerce）
    filled_at: str            # 成交时间
    posted_at: str            # 入账时间
    posted_seq: int = 0       # 同一入账时刻的顺序号（近同时过账排序）
    status: str = POS_FILLED
    voucher_ref: str = ""     # 成交流水/凭件号
    source_order_no: str = "" # 若来自风险席获准单
    subscription_no: str = "" # 若来自真实获准认购号

    def __post_init__(self) -> None:
        self.amount = F(self.amount)
        if self.amount <= 0:
            raise ValueError(f"持仓金额必须为正：{self.position_id}={self.amount}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "position_id": self.position_id,
            "seat_id": self.seat_id,
            "account_id": self.account_id,
            "instrument_type": self.instrument_type,
            "instrument_id": self.instrument_id,
            "amount": fstr(self.amount),
            "filled_at": self.filled_at,
            "posted_at": self.posted_at,
            "posted_seq": self.posted_seq,
            "status": self.status,
            "voucher_ref": self.voucher_ref,
            "source_order_no": self.source_order_no,
            "subscription_no": self.subscription_no,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Position":
        return cls(
            position_id=d["position_id"], seat_id=d["seat_id"], account_id=d["account_id"],
            instrument_type=d["instrument_type"], instrument_id=d["instrument_id"],
            amount=F(d["amount"]), filled_at=d["filled_at"], posted_at=d["posted_at"],
            posted_seq=int(d.get("posted_seq", 0)), status=d.get("status", POS_FILLED),
            voucher_ref=d.get("voucher_ref", ""), source_order_no=d.get("source_order_no", ""),
            subscription_no=d.get("subscription_no", ""),
        )


@dataclass
class SourceLine:
    """压力来源明细行：一笔仓位 → 一个底层终端 → 一个行业类别。"""

    seat_id: str
    account_id: str
    position_id: str
    position_status: str
    instrument_type: str
    instrument_id: str
    instrument_name: str
    amount_position: Fraction          # 该仓位金额
    terminal_id: str
    terminal_name: str
    settled_share: Fraction | None    # 穿透结算份额（直接标的为 1）
    contribution: Fraction            # 计入该行业的精确金额
    category: str
    category_name: str
    filled_at: str
    posted_at: str
    posted_seq: int
    voucher_ref: str
    subscription_no: str
    representative_path: list[str] = field(default_factory=list)
    path_product: Fraction | None = None
    mapping_version: str = ""
    mapping_change: dict[str, Any] | None = None  # 命中的映射变更（标明映射变更）

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "account_id": self.account_id,
            "position_id": self.position_id,
            "position_status": self.position_status,
            "instrument_type": self.instrument_type,
            "instrument_id": self.instrument_id,
            "instrument_name": self.instrument_name,
            "amount_position": fstr(self.amount_position),
            "terminal_id": self.terminal_id,
            "terminal_name": self.terminal_name,
            "settled_share": None if self.settled_share is None else fstr(self.settled_share),
            "contribution": fstr(self.contribution),
            "category": self.category,
            "category_name": self.category_name,
            "filled_at": self.filled_at,
            "posted_at": self.posted_at,
            "posted_seq": self.posted_seq,
            "voucher_ref": self.voucher_ref,
            "subscription_no": self.subscription_no,
            "representative_path": list(self.representative_path),
            "path_product": None if self.path_product is None else fstr(self.path_product),
            "mapping_version": self.mapping_version,
            "mapping_change": self.mapping_change,
        }


@dataclass
class PressureReport:
    """从真实仓位算出的当期行业压力事实（带封签的不可变快照）。"""

    fact_id: str
    period: str
    category: str
    category_name: str
    mapping_version: str
    mapping_fingerprint: str
    generated_at: str
    as_of: str
    line: Fraction | None
    total: Fraction                      # 目标行业合计
    triggered: bool                      # 合计是否达到/越过压力线
    category_totals: dict[str, Fraction] # 全行业合计
    seat_category_totals: dict[str, dict[str, Fraction]]
    sources: list[SourceLine]
    included_position_ids: list[str]
    mapping_changes: list[MappingChange]
    seal: str = ""

    def seat_target_total(self, seat_id: str) -> Fraction:
        return self.seat_category_totals.get(seat_id, {}).get(self.category, Fraction(0))

    def seal_payload(self) -> dict[str, Any]:
        return {
            "fact_id": self.fact_id,
            "period": self.period,
            "category": self.category,
            "mapping_version": self.mapping_version,
            "mapping_fingerprint": self.mapping_fingerprint,
            "as_of": self.as_of,
            "line": None if self.line is None else fstr(self.line),
            "total": fstr(self.total),
            "category_totals": {k: fstr(v) for k, v in sorted(self.category_totals.items())},
            "seat_category_totals": {
                s: {c: fstr(v) for c, v in sorted(cats.items())}
                for s, cats in sorted(self.seat_category_totals.items())
            },
            "sources": [s.to_dict() for s in self.sources],
            "included_position_ids": sorted(self.included_position_ids),
            "mapping_changes": [c.to_dict() for c in self.mapping_changes],
        }

    def compute_seal(self) -> str:
        return canonical_seal(self.seal_payload())

    def to_dict(self) -> dict[str, Any]:
        d = self.seal_payload()
        d["category_name"] = self.category_name
        d["generated_at"] = self.generated_at
        d["triggered"] = self.triggered
        d["seal"] = self.seal
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "PressureReport":
        reps = [SourceLine(
            seat_id=s["seat_id"], account_id=s["account_id"], position_id=s["position_id"],
            position_status=s["position_status"], instrument_type=s["instrument_type"],
            instrument_id=s["instrument_id"], instrument_name=s["instrument_name"],
            amount_position=F(s["amount_position"]), terminal_id=s["terminal_id"],
            terminal_name=s["terminal_name"],
            settled_share=None if s.get("settled_share") is None else F(s["settled_share"]),
            contribution=F(s["contribution"]), category=s["category"],
            category_name=s["category_name"], filled_at=s["filled_at"], posted_at=s["posted_at"],
            posted_seq=int(s.get("posted_seq", 0)), voucher_ref=s.get("voucher_ref", ""),
            subscription_no=s.get("subscription_no", ""),
            representative_path=s.get("representative_path", []),
            path_product=None if s.get("path_product") is None else F(s["path_product"]),
            mapping_version=s.get("mapping_version", ""), mapping_change=s.get("mapping_change"),
        ) for s in d["sources"]]
        return cls(
            fact_id=d["fact_id"], period=d["period"], category=d["category"],
            category_name=d.get("category_name", d["category"]),
            mapping_version=d["mapping_version"], mapping_fingerprint=d.get("mapping_fingerprint", ""),
            generated_at=d.get("generated_at", ""), as_of=d.get("as_of", ""),
            line=None if d.get("line") is None else F(d["line"]),
            total=F(d["total"]), triggered=bool(d.get("triggered", False)),
            category_totals={k: F(v) for k, v in d.get("category_totals", {}).items()},
            seat_category_totals={
                s: {c: F(v) for c, v in cats.items()}
                for s, cats in d.get("seat_category_totals", {}).items()
            },
            sources=reps, included_position_ids=list(d.get("included_position_ids", [])),
            mapping_changes=[MappingChange.from_dict(c) for c in d.get("mapping_changes", [])],
            seal=d.get("seal", ""),
        )


@dataclass
class AllocationLine:
    seat_id: str
    account_id: str
    amount: Fraction
    attribution_red: Fraction       # 该席经认定的红类归属额
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id, "account_id": self.account_id,
            "amount": fstr(self.amount), "attribution_red": fstr(self.attribution_red),
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "AllocationLine":
        return cls(seat_id=d["seat_id"], account_id=d["account_id"], amount=F(d["amount"]),
                   attribution_red=F(d.get("attribution_red", 0)), reason=d.get("reason", ""))


@dataclass
class PaymentRequest:
    payment_no: str
    period: str
    contract_id: str
    scheme: str
    pressure_fact_id: str
    signed_by: str = ""
    class_id: str = ""
    student_id: str = ""
    materials: dict[str, str] = field(default_factory=dict)
    now: str | None = None


# ------------------------------------------------------------- position book
class PositionBook:
    """实际仓位与映射变更台账（JSON 持久化，原子替换）。"""

    def __init__(self, state_dir: str | Path):
        self.dir = Path(state_dir) / "positions"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.positions_path = self.dir / "positions.json"
        self.changes_path = self.dir / "mapping_changes.json"
        self.positions: dict[str, Position] = {}
        self.changes: dict[str, MappingChange] = {}
        self._load()

    def _read(self, path: Path, default: Any) -> Any:
        if not path.exists():
            return default
        return FractionCodec.loads(path.read_text(encoding="utf-8"))

    def _write(self, path: Path, obj: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(FractionCodec.dumps(obj), encoding="utf-8")
        os.replace(tmp, path)

    def _load(self) -> None:
        for d in self._read(self.positions_path, []) or []:
            p = Position.from_dict(d)
            self.positions[p.position_id] = p
        for d in self._read(self.changes_path, []) or []:
            c = MappingChange.from_dict(d)
            self.changes[c.change_id] = c

    def save(self) -> None:
        self._write(self.positions_path, [p.to_dict() for p in sorted(
            self.positions.values(), key=lambda p: (p.posted_at, p.posted_seq, p.position_id))])
        self._write(self.changes_path, [c.to_dict() for c in sorted(
            self.changes.values(), key=lambda c: c.announced_at)])

    def reset(self) -> None:
        """清空账本（demo/测试可重复运行）。"""
        import shutil
        if self.dir.exists():
            shutil.rmtree(self.dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.positions = {}
        self.changes = {}

    def add_position(self, pos: Position) -> Position:
        if pos.position_id in self.positions:
            raise ReserveError(f"仓位号重复：{pos.position_id}")
        self.positions[pos.position_id] = pos
        self.save()
        return pos

    def add_mapping_change(self, change: MappingChange) -> MappingChange:
        self.changes[change.change_id] = change
        self.save()
        return change

    def seed(self, positions: list[dict[str, Any]], changes: list[dict[str, Any]]) -> None:
        for d in positions:
            p = Position.from_dict(d)
            self.positions[p.position_id] = p
        for d in changes:
            c = MappingChange.from_dict(d)
            self.changes[c.change_id] = c
        self.save()

    def record_approved_order(
        self,
        order: RiskOrder,
        *,
        seat_id: str,
        account_id: str,
        position_id: str,
        filled_at: str,
        posted_at: str,
        posted_seq: int = 0,
        voucher_ref: str = "",
    ) -> Position:
        """把一笔**真实获准**的风险认购单登记为已成交基金仓位。

        被拒/阻断单没有认购号，调用方根本不应调用本方法；这里再做一次硬校验。
        """
        if order.status != APPROVED or not order.subscription_no:
            raise ReserveError(
                f"风险单 {order.order_no} 状态为 {order.status}/{order.code}，"
                "未签发认购号，不能登记为实际仓位（被拒认购不占风险）")
        pos = Position(
            position_id=position_id, seat_id=seat_id, account_id=account_id,
            instrument_type=INSTRUMENT_FUND, instrument_id=order.fund_id, amount=order.amount,
            filled_at=filled_at, posted_at=posted_at, posted_seq=posted_seq,
            status=POS_FILLED, voucher_ref=voucher_ref or f"FILL-{order.subscription_no}",
            source_order_no=order.order_no, subscription_no=order.subscription_no,
        )
        return self.add_position(pos)

    def list_positions(
        self,
        *,
        as_of: str | None = None,
        seat_id: str | None = None,
        status: str | None = POS_FILLED,
    ) -> list[Position]:
        out = list(self.positions.values())
        if status is not None:
            out = [p for p in out if p.status == status]
        if seat_id is not None:
            out = [p for p in out if p.seat_id == seat_id]
        if as_of is not None:
            # ISO 定长时间串可字典序比较；近同时过账用 posted_seq 兜底排序。
            out = [p for p in out if (p.posted_at, p.posted_seq) <= (as_of, 10**9)]
        return sorted(out, key=lambda p: (p.posted_at, p.posted_seq, p.position_id))

    def change_for_asset(self, asset_id: str, mapping_version: str) -> MappingChange | None:
        hits = [c for c in self.changes.values()
                if c.asset_id == asset_id and c.mapping_to_version == mapping_version]
        if hits:
            return sorted(hits, key=lambda c: c.recorded_at)[-1]
        # 退一步：任何把该标的改入当前映射类别的变更
        hits = [c for c in self.changes.values() if c.asset_id == asset_id]
        return sorted(hits, key=lambda c: c.recorded_at)[-1] if hits else None


# --------------------------------------------------------- pressure source API
class PressureSourceService:
    """从实际仓位找当期行业压力来源（穿透 + 当季映射 + 变更标注 + 去重）。"""

    def __init__(self, platform: Any, book: PositionBook):
        self.platform = platform
        self.book = book

    def _terminal_route(
        self, engine: Any, fund_id: str, terminal_id: str, direct_weight: Fraction
    ) -> tuple[list[str], Fraction]:
        """构造一条代表性链路与路径权重积（精确金额仍以吸收方程解为准）。"""
        holder = None
        for f, d in engine.terminal_direct.items():
            if terminal_id in d and d[terminal_id] > 0 and (f == fund_id or True):
                # 优先选能从 fund_id 沿正基金边到达的直接持有人
                if f == fund_id:
                    holder = f
                    break
                if fund_id in engine.fund_adj or True:
                    path_to_f = engine._representative_path(fund_id, f)
                    if path_to_f[-1] == f:
                        holder = f
                        break
        if holder is None:
            return [fund_id, terminal_id], direct_weight
        route = engine._representative_path(fund_id, holder)
        if route[-1] != holder:
            route = [fund_id, holder]
        route = route + [terminal_id]
        product = Fraction(1)
        for a, b in zip(route, route[1:]):
            if b in engine.terminal_direct.get(a, {}):
                product *= engine.terminal_direct[a][b]
            else:
                product *= engine.fund_edge_w.get((a, b), Fraction(0))
        return route, product

    def compute(
        self,
        period: str,
        mapping: IndustryMapping,
        *,
        category: str = CATEGORY_RED,
        line: Any = None,
        now: str | None = None,
        as_of: str | None = None,
    ) -> PressureReport:
        now = now or iso_now()
        as_of = as_of or now
        positions = self.book.list_positions(as_of=as_of)

        engine = self.platform.build_engine(period) if self.platform is not None else None
        if engine is None and any(p.instrument_type == INSTRUMENT_FUND for p in positions):
            raise PressureFactError(f"期 {period} 无收到的成分报告，无法穿透基金仓位")

        lines: list[SourceLine] = []
        seen_keys: set[tuple[str, str]] = set()
        category_totals: dict[str, Fraction] = {}
        seat_cat: dict[str, dict[str, Fraction]] = {}

        def _add_cat(seat: str, cat: str, amt: Fraction) -> None:
            category_totals[cat] = category_totals.get(cat, Fraction(0)) + amt
            seat_cat.setdefault(seat, {})
            seat_cat[seat][cat] = seat_cat[seat].get(cat, Fraction(0)) + amt

        for pos in positions:
            # 防重：同一仓位的同一终端只允许出现一次（聚合层绝不重复累加）。
            term_amounts: dict[str, tuple[Fraction, Fraction | None, list[str], Fraction | None, str]] = {}
            if pos.instrument_type == INSTRUMENT_ASSET:
                term_amounts[pos.instrument_id] = (pos.amount, Fraction(1), [pos.instrument_id], Fraction(1), "具名直接持仓")
            else:
                if engine is None or pos.instrument_id not in engine.reports:
                    raise PressureFactError(
                        f"基金仓位 {pos.position_id}（{pos.instrument_id}）缺期 {period} 凭单，不能结算")
                result = engine.look_through(pos.instrument_id)
                for tid, frac in result.terminal_fractions.items():
                    route, product = self._terminal_route(
                        engine, pos.instrument_id, tid,
                        engine.terminal_direct.get(pos.instrument_id, {}).get(tid, frac))
                    term_amounts[tid] = (pos.amount * frac, frac, route, product,
                                         result.terminal_names.get(tid, tid))

            for tid, (contrib, share, route, product, tname) in term_amounts.items():
                key = (pos.position_id, tid)
                if key in seen_keys:  # 结构性去重保险
                    raise PressureFactError(f"压力来源重复计入：{key}")
                seen_keys.add(key)

                cat = mapping.category_of(tid)
                if cat is None:
                    raise PressureFactError(
                        f"终端标的 {tid} 不在当季映射 {mapping.version} 中，无法归类（MAPPING_MISSING）")
                change = self.book.change_for_asset(tid, mapping.version)
                change_dict = change.to_dict() if change is not None else None
                line_name = mapping.name_of(cat)
                lines.append(SourceLine(
                    seat_id=pos.seat_id, account_id=pos.account_id, position_id=pos.position_id,
                    position_status=pos.status, instrument_type=pos.instrument_type,
                    instrument_id=pos.instrument_id,
                    instrument_name=("直接持仓 " + tid) if pos.instrument_type == INSTRUMENT_ASSET
                    else f"基金 {pos.instrument_id} 持仓",
                    amount_position=pos.amount, terminal_id=tid,
                    terminal_name=self._terminal_name(engine, tid, tname),
                    settled_share=share, contribution=contrib, category=cat,
                    category_name=line_name, filled_at=pos.filled_at, posted_at=pos.posted_at,
                    posted_seq=pos.posted_seq, voucher_ref=pos.voucher_ref,
                    subscription_no=pos.subscription_no, representative_path=route,
                    path_product=product, mapping_version=mapping.version,
                    mapping_change=change_dict,
                ))
                _add_cat(pos.seat_id, cat, contrib)

        target_total = category_totals.get(category, Fraction(0))
        line_f = None if line is None else F(line)
        triggered = line_f is not None and target_total >= line_f

        id_payload = "|".join([
            mapping.version, as_of,
            ",".join(f"{p.position_id}:{fstr(p.amount)}:{p.posted_at}:{p.posted_seq}" for p in positions),
        ])
        fact_id = f"PF-{period}-{category}-{sha16(id_payload)}"

        fact = PressureReport(
            fact_id=fact_id,
            period=period, category=category, category_name=mapping.name_of(category),
            mapping_version=mapping.version, mapping_fingerprint=mapping.fingerprint(),
            generated_at=now, as_of=as_of, line=line_f, total=target_total,
            triggered=triggered, category_totals=category_totals,
            seat_category_totals=seat_cat, sources=lines,
            included_position_ids=sorted(p.position_id for p in positions),
            mapping_changes=sorted(self.book.changes.values(), key=lambda c: c.recorded_at),
        )
        fact.seal = fact.compute_seal()
        return fact

    @staticmethod
    def _terminal_name(engine: Any, tid: str, fallback: str) -> str:
        if engine is not None:
            return engine.terminal_names.get(tid, fallback or tid)
        return fallback or tid


# ------------------------------------------------------------- allocation
def allocate_pro_rata(
    attribution: dict[str, Fraction], total: Any
) -> dict[str, Fraction]:
    """按实际风险归属额比例分摊本期补准备款（精确有理）。"""
    total = F(total)
    base = sum((F(v) for v in attribution.values()), Fraction(0))
    if base == 0:
        raise ReserveError("没有任何红类归属，无法按归属共同分担")
    return {seat: total * F(amt) / base for seat, amt in attribution.items()}


def allocate_full_by_cause(causing_seat: str, total: Any) -> dict[str, Fraction]:
    """由导致本次过线的席全额清缴。"""
    if not causing_seat:
        raise ReserveError("未识别出导致过线的席，不能适用全额清缴")
    return {causing_seat: F(total)}


def determine_causing_seat(
    checkpoints: list[tuple[str, PressureReport]], line: Any
) -> dict[str, Any]:
    """沿时间线快照找首个使目标行业合计达到/越过压力线的检查点。

    返回该检查点相对前一快照的逐席边际增量；唯一正增量席即“导致过线的席”。
    这同时解决“近同时过账”：快照按入账时间/顺序切分，边际只认仓位与归类事实。
    """
    line_f = F(line)
    prev_total = Fraction(0)
    prev_seat: dict[str, Fraction] = {}
    for label, rep in checkpoints:
        cur_total = rep.total
        cur_seat = {s: rep.seat_target_total(s) for s in rep.seat_category_totals}
        if cur_total >= line_f and prev_total < line_f:
            seats = set(cur_seat) | set(prev_seat)
            marginal = {
                s: cur_seat.get(s, Fraction(0)) - prev_seat.get(s, Fraction(0))
                for s in seats
            }
            positive = {s: d for s, d in marginal.items() if d > 0}
            cause = next(iter(positive)) if len(positive) == 1 else (
                max(positive, key=lambda s: positive[s]) if positive else "")
            return {
                "crossed": True, "checkpoint": label,
                "pre_total": fstr(prev_total), "post_total": fstr(cur_total),
                "line": fstr(line_f),
                "marginal_by_seat": {s: fstr(d) for s, d in sorted(marginal.items())},
                "positive_marginal_seats": sorted(positive),
                "causing_seat": cause,
                "rule": "首个越过压力线的检查点上，红类边际增量唯一来自该席"
                        if len(positive) == 1 else "过线增量来自多席，需按合同归属条款判定",
            }
        prev_total = cur_total
        prev_seat = cur_seat
    return {"crossed": False, "line": fstr(line_f),
            "last_total": fstr(checkpoints[-1][1].total) if checkpoints else "0"}


# ------------------------------------------------------------- cabinet
class SchoolReserveCabinet:
    """学校准备金柜：合同、账户、分录、缴款单、凭件、流水与复查。"""

    def __init__(self, state_dir: str | Path):
        self.state = Path(state_dir)
        for sub in ("contracts", "accounts", "entries", "payments", "vouchers",
                    "pressure_facts", "positions"):
            (self.state / sub).mkdir(parents=True, exist_ok=True)
        self.book = PositionBook(self.state)
        self._thread_lock = threading.RLock()
        self._lock_path = self.state / "cabinet.lock"
        self.accounts: dict[str, dict[str, Any]] = self._read_json(
            self.state / "accounts" / "accounts.json", default={}) or {}
        self.seats: dict[str, dict[str, Any]] = self._read_json(
            self.state / "accounts" / "seats.json", default={}) or {}
        self.entries: list[dict[str, Any]] = self._read_json(
            self.state / "entries" / "journal.json", default=[]) or []
        self.entries_by_id: dict[str, dict[str, Any]] = {e["entry_id"]: e for e in self.entries}

    # ------------------------------------------------------------ storage
    def _read_json(self, path: Path, default: Any = None) -> Any:
        if not path.exists():
            return default
        return FractionCodec.loads(path.read_text(encoding="utf-8"))

    def _write_json(self, path: Path, obj: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(FractionCodec.dumps(obj), encoding="utf-8")
        os.replace(tmp, path)

    @contextmanager
    def _tx(self) -> Iterator[None]:
        """进程内线程锁 + 跨进程文件锁，保证近同时过账只入一次。"""
        self._thread_lock.acquire()
        lock_f = open(self._lock_path, "w")
        try:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
            finally:
                lock_f.close()
                self._thread_lock.release()

    def reset(self) -> None:
        import shutil
        if self.state.exists():
            shutil.rmtree(self.state)
        self.__init__(self.state)

    # ------------------------------------------------------------ seed
    def seed_from_dict(self, seed: dict[str, Any]) -> None:
        """灌入课堂合同、席位-训练账户、模拟预算拨入与旧季已付分录/凭件。"""
        with self._tx():
            self.class_id = seed.get("class_id", "")
            # 席位与训练账户
            for s in seed.get("seats", []):
                self.seats[s["seat_id"]] = dict(s)
            self._write_json(self.state / "accounts" / "seats.json", self.seats)

            for g in seed.get("budget_grants", []):
                aid = g["account_id"]
                self.accounts[aid] = {
                    "account_id": aid, "name": g.get("name", aid),
                    "kind": g.get("kind", KIND_TRAINING),
                    "note": g.get("note", ""),
                }
                amount = F(g.get("amount", 0))
                if amount > 0:
                    at = g.get("at", iso_now())
                    pool = ACCT_BUDGET_POOL
                    self.accounts.setdefault(pool, {
                        "account_id": pool, "name": "学校模拟预算池", "kind": KIND_BUDGET, "note": "模拟预算来源"})
                    self._append_entries_locked([
                        {"entry_id": f"JE-GRANT-{aid}-D", "payment_no": "BUDGET-GRANT",
                         "period": seed.get("period", ""), "posted_at": at,
                         "account_id": aid, "direction": DEBIT, "amount": fstr(amount),
                         "seat_id": "", "student_id": "", "memo": g.get("memo", "模拟练习预算拨入")},
                        {"entry_id": f"JE-GRANT-{aid}-C", "payment_no": "BUDGET-GRANT",
                         "period": seed.get("period", ""), "posted_at": at,
                         "account_id": pool, "direction": CREDIT, "amount": fstr(amount),
                         "seat_id": "", "student_id": "", "memo": f"预算拨入 {aid}"},
                    ])
            self._write_json(self.state / "accounts" / "accounts.json", self.accounts)

            for c in seed.get("contracts", []):
                self._write_json(self.state / "contracts" / f"{c['contract_id']}.json", c)

            self.book.seed(seed.get("positions", []), seed.get("mapping_changes", []))

            for op in seed.get("old_payments", []):
                self._seed_old_payment(op)

    def _seed_old_payment(self, op: dict[str, Any]) -> None:
        pay_no = op["payment_no"]
        voucher_no = op.get("voucher_no", f"VCH-{pay_no}")
        entries: list[dict[str, Any]] = []
        for i, e in enumerate(op.get("entries", [])):
            eid = e.get("entry_id") or f"JE-{pay_no}-{i}"
            entries.append({
                "entry_id": eid, "payment_no": pay_no, "period": op["period"],
                "posted_at": op["paid_at"], "account_id": e["account_id"],
                "direction": e["direction"], "amount": fstr(F(e["amount"])),
                "seat_id": e.get("seat_id", ""), "student_id": op.get("student_id", ""),
                "memo": e.get("memo", ""),
            })
        self._append_entries_locked(entries)
        allocations = [AllocationLine(
            seat_id=a["seat_id"], account_id=a["account_id"], amount=F(a["amount"]),
            attribution_red=F(a.get("attribution_red", 0)), reason=a.get("reason", ""))
            for a in op.get("allocations", [])]
        pay = Payment(
            payment_no=pay_no, voucher_no=voucher_no, period=op["period"],
            contract_id=op["contract_id"], scheme=op.get("scheme", MODE_CAUSE),
            status=PAY_PAID, created_at=op.get("paid_at", ""), paid_at=op["paid_at"],
            signed_by=op.get("signed_by", ""), class_id=op.get("class_id", self.class_id),
            student_id=op.get("student_id", ""), pressure_fact_id=op.get("pressure_fact_id", ""),
            levy_total=sum((a.amount for a in allocations), Fraction(0)) or F(op.get("total", 0)),
            line=F(op.get("line", 0)) if op.get("line") else None,
            allocations=allocations, entry_ids=[e["entry_id"] for e in entries],
            materials=op.get("materials", {"seed": "旧季已付凭证包"}), message=op.get("note", "旧季已付，照原号封存"),
        )
        voucher = self._build_voucher_dict(pay, extra_payload=op.get("voucher_payload"))
        pay.voucher_sha = voucher["seal"]
        self._write_json(self.state / "vouchers" / f"{voucher_no}.json", voucher)
        self._save_payment(pay)

    # ------------------------------------------------------------ contracts
    def get_contract(self, contract_id: str) -> dict[str, Any]:
        d = self._read_json(self.state / "contracts" / f"{contract_id}.json", default=None)
        if d is None:
            raise KeyError(f"课堂合同不存在：{contract_id}")
        return d

    def list_contracts(self) -> list[dict[str, Any]]:
        out = []
        for p in sorted((self.state / "contracts").glob("*.json")):
            out.append(self._read_json(p, default={}))
        return out

    def seat_account(self, seat_id: str) -> str:
        s = self.seats.get(seat_id)
        if not s:
            raise KeyError(f"未登记策略席：{seat_id}")
        return s["training_account_id"]

    # ------------------------------------------------------------ pressure facts
    def save_pressure_fact(self, report: PressureReport) -> PressureReport:
        path = self.state / "pressure_facts" / f"{report.fact_id}.json"
        if not path.exists():
            self._write_json(path, report.to_dict())
            idx = self._read_json(self.state / "pressure_facts" / "index.json", default=[]) or []
            if report.fact_id not in idx:
                idx.append(report.fact_id)
                self._write_json(self.state / "pressure_facts" / "index.json", sorted(idx))
        return report

    def get_pressure_fact(self, fact_id: str) -> PressureReport:
        d = self._read_json(self.state / "pressure_facts" / f"{fact_id}.json", default=None)
        if d is None:
            raise KeyError(f"压力事实不存在：{fact_id}")
        rep = PressureReport.from_dict(d)
        if rep.compute_seal() != rep.seal:
            raise PressureFactError(f"压力事实封签校验失败：{fact_id}")
        return rep

    # ------------------------------------------------------------ plan
    def plan_levy(
        self,
        *,
        pressure_fact_id: str,
        contract_id: str,
        scheme: str,
        pre_fact_id: str | None = None,
        now: str | None = None,
    ) -> "DuePlan":
        """用已封存压力事实 + 当期合同生成待缴方案（不发生转款）。"""
        contract = self.get_contract(contract_id)
        if contract.get("status") != "EFFECTIVE":
            raise ReserveError(f"合同 {contract_id} 非当期有效状态：{contract.get('status')}")
        modes = {m["scheme"] for m in contract.get("modes", [])}
        if scheme not in modes:
            raise ReserveError(f"合同 {contract_id} 未约定结算方式 {scheme}；可选 {sorted(modes)}")

        fact = self.get_pressure_fact(pressure_fact_id)
        line = F(contract.get("line", fact.line or 0))
        if fact.line is not None and F(fact.line) != line:
            raise ReserveError("压力事实压力线与合同压力线不一致，拒绝签缴")

        if not fact.triggered:
            return DuePlan(period=fact.period, contract_id=contract_id, scheme=scheme, line=line,
                           levy_total=Fraction(0), triggered=False, pressure_fact_id=fact.fact_id,
                           allocations=[], causing_seat="",
                           message=f"红类合计 {fstr(fact.total)} < 压力线 {fstr(line)}，本期不触发补准备")

        levy_total = line  # 合同计提规则：触发后按压力线四份全额计提
        causing = ""
        if scheme == MODE_CAUSE:
            if pre_fact_id:
                pre = self.get_pressure_fact(pre_fact_id)
                verdict = determine_causing_seat(
                    [(f"pre:{pre.as_of}", pre), (f"post:{fact.as_of}", fact)], line)
                causing = verdict.get("causing_seat", "")
            else:
                changed_seats = sorted({
                    s.seat_id for s in fact.sources
                    if s.mapping_change and s.mapping_change.get("new_category") == fact.category
                    and s.category == fact.category
                })
                causing = changed_seats[0] if len(changed_seats) == 1 else ""
            if not causing:
                raise ReserveError("无法从压力事实确定导致过线的席，全额清缴方式不能适用")
            amounts = allocate_full_by_cause(causing, levy_total)
            reason = self._cause_reason(fact, causing)
        else:
            attribution = {s: fact.seat_target_total(s) for s in self.seats or fact.seat_category_totals}
            attribution = {s: a for s, a in attribution.items() if a > 0}
            amounts = allocate_pro_rata(attribution, levy_total)
            reason = "按各席经穿透与当季正式映射认定的红类归属额比例共同分担"

        allocations = []
        for seat, amt in sorted(amounts.items()):
            allocations.append(AllocationLine(
                seat_id=seat, account_id=self.seat_account(seat), amount=amt,
                attribution_red=fact.seat_target_total(seat),
                reason=reason if scheme == MODE_CAUSE else
                f"红类归属 {fstr(fact.seat_target_total(seat))} / 合计 {fstr(fact.total)}，"
                f"分摊 {fstr(levy_total)} × 归属比例"))
        return DuePlan(period=fact.period, contract_id=contract_id, scheme=scheme, line=line,
                       levy_total=levy_total, triggered=True, pressure_fact_id=fact.fact_id,
                       allocations=allocations, causing_seat=causing,
                       message=f"压力事实 {fact.fact_id}：红类 {fstr(fact.total)} ≥ 线 {fstr(line)}，"
                               f"本期应实补 {fstr(levy_total)} 个单位；方式 {scheme}")

    @staticmethod
    def _cause_reason(fact: PressureReport, seat: str) -> str:
        changed = [s for s in fact.sources if s.seat_id == seat and s.mapping_change]
        if changed:
            c = changed[0].mapping_change
            return (f"该席 {changed[0].voucher_ref or changed[0].position_id} 的 {c['asset_id']} 共 "
                    f"{fstr(changed[0].contribution)} 份，因基准报告 {c['source_doc']} 于 "
                    f"{c['announced_at']} 正式从 {c['old_category']} 重分类进 {fact.category}，"
                    f"使合计红类越过压力线")
        return "该席的真实红类持仓是越过压力线的边际来源"

    # ------------------------------------------------------------ materials
    def check_materials(self, req: PaymentRequest) -> list[str]:
        missing: list[str] = []
        try:
            contract = self.get_contract(req.contract_id)
        except KeyError:
            return ["CONTRACT（课堂合同不存在）"]
        if contract.get("period") != req.period:
            missing.append("CONTRACT（合同期与缴款期不一致）")
        if contract.get("status") != "EFFECTIVE":
            missing.append(f"CONTRACT（合同状态 {contract.get('status')} 非生效）")
        if req.scheme not in {m["scheme"] for m in contract.get("modes", [])}:
            missing.append(f"SCHEME（合同未约定 {req.scheme}）")
        try:
            fact = self.get_pressure_fact(req.pressure_fact_id)
            if fact.period != req.period:
                missing.append("PRESSURE_FACT（压力事实期不一致）")
            if not fact.triggered:
                missing.append("PRESSURE_FACT（压力事实未触发压力线）")
        except KeyError:
            missing.append("PRESSURE_FACT（压力事实未入库）")
            fact = None
        except PressureFactError:
            missing.append("PRESSURE_FACT（封签校验失败）")
            fact = None
        if not req.signed_by.strip():
            missing.append("SIGNATURE（缺少教员/学生签缴署名）")
        if not req.materials.get("voucher_pack"):
            missing.append("VOUCHER_PACK（缺少成交流水/凭件包编号）")
        if not req.materials.get("contract_ref"):
            missing.append("CONTRACT_REF（缺少合同凭件引用）")
        if not req.materials.get("pressure_ref"):
            missing.append("PRESSURE_REF（缺少压力事实凭件引用）")
        # 事实里每条来源都必须带成交入账凭件号
        if fact is not None and any(not s.voucher_ref for s in fact.sources):
            missing.append("POSITION_VOUCHER（存在缺成交凭件号的压力来源）")
        return missing

    # ------------------------------------------------------------ payments
    def _save_payment(self, pay: "Payment") -> None:
        self._write_json(self.state / "payments" / f"{pay.payment_no}.json", pay.to_dict())

    def get_payment(self, payment_no: str) -> "Payment | None":
        path = self.state / "payments" / f"{payment_no}.json"
        if not path.exists():
            return None
        return Payment.from_dict(self._read_json(path, default={}))

    def list_payments(self) -> list["Payment"]:
        out = []
        for p in sorted((self.state / "payments").glob("*.json")):
            out.append(Payment.from_dict(self._read_json(p, default={})))
        return out

    def _append_entries_locked(self, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        added = []
        for e in entries:
            if e["entry_id"] in self.entries_by_id:
                continue  # 分录幂等：同号不重复入账
            self.entries.append(e)
            self.entries_by_id[e["entry_id"]] = e
            added.append(e)
        if added:
            self._write_json(self.state / "entries" / "journal.json", self.entries)
        return added

    def sign_and_pay(self, req: PaymentRequest) -> "Payment":
        """材料齐 + 压力事实有效 → 真实转款；同一张单重复办理只回原单，不重扣。"""
        now = req.now or iso_now()
        with self._tx():
            existing = self.get_payment(req.payment_no)
            if existing is not None and existing.status == PAY_PAID:
                existing.replayed = True
                return existing  # 幂等返回：不新增任何分录、不动余额

            missing = self.check_materials(req)
            if missing:
                slip = Payment(
                    payment_no=req.payment_no, voucher_no="", period=req.period,
                    contract_id=req.contract_id, scheme=req.scheme, status=PAY_MATERIALS_BAD,
                    created_at=now, paid_at="", signed_by=req.signed_by, class_id=req.class_id,
                    student_id=req.student_id, pressure_fact_id=req.pressure_fact_id,
                    levy_total=Fraction(0), allocations=[], entry_ids=[],
                    materials=dict(req.materials), message="材料不齐，柜方不予受理：" + "、".join(missing),
                )
                self._save_payment(slip)
                raise MaterialsIncomplete(req.payment_no, missing)

            plan = self.plan_levy(
                pressure_fact_id=req.pressure_fact_id, contract_id=req.contract_id,
                scheme=req.scheme, now=now)
            if not plan.triggered or plan.levy_total <= 0:
                raise ReserveError("压力事实未触发计提，不能签缴补准备款")

            pay = Payment(
                payment_no=req.payment_no,
                voucher_no=f"VCH-{req.payment_no}",
                period=req.period, contract_id=req.contract_id, scheme=req.scheme,
                status=PAY_DRAFT, created_at=now, paid_at="", signed_by=req.signed_by,
                class_id=req.class_id, student_id=req.student_id,
                pressure_fact_id=req.pressure_fact_id, levy_total=plan.levy_total,
                line=plan.line, allocations=plan.allocations, entry_ids=[],
                materials=dict(req.materials), message=plan.message,
                causing_seat=plan.causing_seat,
            )

            new_entries: list[dict[str, Any]] = []
            for i, a in enumerate(plan.allocations):
                new_entries.append({
                    "entry_id": f"JE-{req.payment_no}-T{i}",
                    "payment_no": req.payment_no, "period": req.period, "posted_at": now,
                    "account_id": a.account_id, "direction": CREDIT,  # 训练资金账户出钱
                    "amount": fstr(a.amount), "seat_id": a.seat_id,
                    "student_id": req.student_id,
                    "memo": f"本期补准备款实扣（{pay.scheme}）：{a.reason}",
                })
            new_entries.append({
                "entry_id": f"JE-{req.payment_no}-R",
                "payment_no": req.payment_no, "period": req.period, "posted_at": now,
                "account_id": ACCT_RESERVE, "direction": DEBIT,  # 准备金柜进账
                "amount": fstr(plan.levy_total), "seat_id": "", "student_id": req.student_id,
                "memo": f"准备金柜收到 {req.period} 补准备款（{len(plan.allocations)} 个归属席）",
            })
            added = self._append_entries_locked(new_entries)
            if len(added) != len(new_entries):
                # 极端并发下分录号已存在：说明另一路已过账，回查原单即可。
                existing = self.get_payment(req.payment_no)
                if existing is not None and existing.status == PAY_PAID:
                    existing.replayed = True
                    return existing

            pay.entry_ids = [e["entry_id"] for e in new_entries]
            voucher = self._build_voucher_dict(pay)
            pay.voucher_sha = voucher["seal"]
            self._write_json(self.state / "vouchers" / f"{pay.voucher_no}.json", voucher)
            pay.status = PAY_PAID
            pay.paid_at = now
            self._save_payment(pay)
            return pay

    def mark_slip_paid(self, payment_no: str, paid_at: str | None = None) -> "Payment":
        """恢复程序：凭件还原后，仅把同一张单记为已付（补登状态，绝不新增扣款）。"""
        with self._tx():
            pay = self.get_payment(payment_no)
            if pay is None:
                raise KeyError(f"缴款单不存在：{payment_no}")
            if pay.status == PAY_PAID:
                return pay
            if not pay.entry_ids or any(eid not in self.entries_by_id for eid in pay.entry_ids):
                raise ReserveError(f"同一张单 {payment_no} 缺少已登记分录，不能仅凭标记记为已付")
            pay.status = PAY_PAID
            pay.paid_at = paid_at or iso_now()
            self._save_payment(pay)
            return pay

    def restore_voucher(self, payment_no: str) -> Path:
        """还原凭件：按封存的同一张单与分录重建原始凭件文件（内容封签不变）。"""
        with self._tx():
            pay = self.get_payment(payment_no)
            if pay is None:
                raise KeyError(f"缴款单不存在：{payment_no}")
            voucher = self._build_voucher_dict(pay)
            path = self.state / "vouchers" / f"{pay.voucher_no}.json"
            self._write_json(path, voucher)
            return path

    def _build_voucher_dict(self, pay: "Payment", extra_payload: dict[str, Any] | None = None) -> dict[str, Any]:
        entry_dicts = [self.entries_by_id[eid] for eid in pay.entry_ids if eid in self.entries_by_id]
        fact_dict = None
        if pay.pressure_fact_id:
            fp = self.state / "pressure_facts" / f"{pay.pressure_fact_id}.json"
            if fp.exists():
                fact_dict = self._read_json(fp, default=None)
        payload = {
            "voucher_no": pay.voucher_no or f"VCH-{pay.payment_no}",
            "payment_no": pay.payment_no,
            "period": pay.period,
            "contract_id": pay.contract_id,
            "scheme": pay.scheme,
            "issued_at": pay.paid_at or pay.created_at,
            "signed_by": pay.signed_by,
            "class_id": pay.class_id,
            "student_id": pay.student_id,
            "levy_total": fstr(pay.levy_total),
            "line": None if pay.line is None else fstr(pay.line),
            "allocations": [a.to_dict() for a in pay.allocations],
            "entries": entry_dicts,
            "pressure_fact_id": pay.pressure_fact_id,
            "pressure_fact_seal": (fact_dict or {}).get("seal", ""),
            "materials": pay.materials,
            "note": pay.message,
        }
        if extra_payload:
            payload.update(extra_payload)
        return {"voucher_no": payload["voucher_no"], "payment_no": pay.payment_no,
                "seal": canonical_seal(payload), "payload": payload}

    # ------------------------------------------------------------ recheck
    def recheck_voucher(self, no: str) -> dict[str, Any]:
        """旧期凭证照原号复查：按凭证号/缴款单号取回，验封签、对分录、核金额。"""
        pay = self.get_payment(no)
        if pay is not None:
            # 给的是缴款单号：定位到同一张单的原号凭件
            voucher_no = pay.voucher_no or f"VCH-{pay.payment_no}"
        else:
            # 给的是凭证号 VCH-...：按凭证号反查缴款单
            voucher_no = no
            for p in self.list_payments():
                if p.voucher_no == no:
                    pay = p
                    voucher_no = p.voucher_no
                    break
        if pay is None:
            return {"ok": False, "query_no": no, "problems": [f"按原号找不到凭证/缴款单：{no}"]}
        voucher_path = self.state / "vouchers" / f"{voucher_no}.json"
        problems: list[str] = []
        voucher = self._read_json(voucher_path, default=None) if voucher_path.exists() else None
        if voucher is None:
            problems.append(f"凭件文件缺失：{voucher_path.name}")
        else:
            if canonical_seal(voucher["payload"]) != voucher.get("seal"):
                problems.append("凭件封签重算不一致（凭件被改动）")
            if voucher.get("seal") != pay.voucher_sha:
                problems.append("凭件封签与缴款单记录的封签不一致")
        # 分录核对
        debit = sum((F(e["amount"]) for e in self.entries
                     if e["payment_no"] == pay.payment_no and e["direction"] == DEBIT), Fraction(0))
        credit = sum((F(e["amount"]) for e in self.entries
                      if e["payment_no"] == pay.payment_no and e["direction"] == CREDIT), Fraction(0))
        if pay.status != PAY_PAID:
            problems.append(f"缴款单状态为 {pay.status}，不是已付")
        if debit != pay.levy_total:
            problems.append(f"借方分录合计 {fstr(debit)} != 应缴 {fstr(pay.levy_total)}")
        if credit != pay.levy_total:
            problems.append(f"贷方（各训练账户实扣）合计 {fstr(credit)} != 应缴 {fstr(pay.levy_total)}")
        linked = [eid for eid in pay.entry_ids if eid not in self.entries_by_id]
        if linked:
            problems.append(f"缴款单引用的分录缺失：{linked}")
        return {
            "ok": not problems,
            "query_no": no,
            "voucher_no": pay.voucher_no,
            "payment_no": pay.payment_no,
            "period": pay.period,
            "contract_id": pay.contract_id,
            "scheme": pay.scheme,
            "paid_at": pay.paid_at,
            "signed_by": pay.signed_by,
            "levy_total": fstr(pay.levy_total),
            "debit_total": fstr(debit),
            "credit_total": fstr(credit),
            "entry_ids": list(pay.entry_ids),
            "problems": problems,
        }

    # ------------------------------------------------------------ queries
    def balance(self, account_id: str) -> Fraction:
        """资产类账户余额 = 借 − 贷；预算池（来源方）返回贷−借的预算余额。"""
        total = Fraction(0)
        for e in self.entries:
            if e["account_id"] != account_id:
                continue
            amt = F(e["amount"])
            total += amt if e["direction"] == DEBIT else -amt
        kind = self.accounts.get(account_id, {}).get("kind", KIND_TRAINING)
        if kind == KIND_BUDGET:
            return -total
        return total

    def account_summary(self, account_id: str) -> dict[str, Any]:
        meta = self.accounts.get(account_id, {"account_id": account_id, "name": account_id, "kind": "UNKNOWN"})
        flows = [e for e in self.entries if e["account_id"] == account_id]
        return {
            "account_id": account_id, "name": meta.get("name", account_id),
            "kind": meta.get("kind", ""), "balance": fstr(self.balance(account_id)),
            "entry_count": len(flows),
            "flows": [self._flow_dict(e) for e in sorted(flows, key=lambda e: (e["posted_at"], e["entry_id"]))],
        }

    def list_accounts(self) -> list[dict[str, Any]]:
        return [self.account_summary(aid) for aid in sorted(self.accounts)]

    def trial_balance(self) -> dict[str, Any]:
        debit = sum((F(e["amount"]) for e in self.entries if e["direction"] == DEBIT), Fraction(0))
        credit = sum((F(e["amount"]) for e in self.entries if e["direction"] == CREDIT), Fraction(0))
        return {"debit_total": fstr(debit), "credit_total": fstr(credit),
                "balanced": debit == credit, "entry_count": len(self.entries)}

    @staticmethod
    def _flow_dict(e: dict[str, Any], pay: "Payment | None" = None) -> dict[str, Any]:
        attribution = ""
        signed_by = ""
        voucher_no = f"VCH-{e['payment_no']}" if e["payment_no"].startswith("PAY-") else ""
        if pay is not None:
            signed_by = pay.signed_by
            voucher_no = pay.voucher_no or voucher_no
            attribution = next(
                (f"{a.seat_id}:{fstr(a.amount)}" for a in pay.allocations
                 if a.seat_id == e.get("seat_id")),
                "") or ""
        return {
            "flow_id": e["entry_id"],
            "period": e.get("period", ""),
            "payment_no": e["payment_no"],
            "voucher_no": voucher_no,
            "posted_at": e["posted_at"],
            "account_id": e["account_id"],
            "direction": e["direction"],
            "amount": e["amount"],
            "seat_id": e.get("seat_id", ""),
            "student_id": e.get("student_id", ""),
            "signed_by": signed_by,
            "attribution": attribution,
            "memo": e.get("memo", ""),
        }

    def list_flows(
        self,
        *,
        period: str | None = None,
        seat_id: str | None = None,
        account_id: str | None = None,
        student_id: str | None = None,
        payment_no: str | None = None,
    ) -> list[dict[str, Any]]:
        """学生流水查询：可按本期 / 归属席 / 账户 / 学生 / 缴款单过滤。"""
        pays = {p.payment_no: p for p in self.list_payments()}
        out = []
        for e in sorted(self.entries, key=lambda e: (e["posted_at"], e["entry_id"])):
            if period is not None and e.get("period") != period:
                continue
            if seat_id is not None and e.get("seat_id") != seat_id:
                continue
            if account_id is not None and e["account_id"] != account_id:
                continue
            if student_id is not None and e.get("student_id") != student_id:
                continue
            if payment_no is not None and e["payment_no"] != payment_no:
                continue
            out.append(self._flow_dict(e, pays.get(e["payment_no"])))
        return out


@dataclass
class DuePlan:
    period: str
    contract_id: str
    scheme: str
    line: Fraction
    levy_total: Fraction
    triggered: bool
    pressure_fact_id: str
    allocations: list[AllocationLine]
    causing_seat: str = ""
    message: str = ""


@dataclass
class Payment:
    payment_no: str
    voucher_no: str
    period: str
    contract_id: str
    scheme: str
    status: str
    created_at: str
    paid_at: str
    signed_by: str
    class_id: str
    student_id: str
    pressure_fact_id: str
    levy_total: Fraction
    allocations: list[AllocationLine]
    entry_ids: list[str]
    materials: dict[str, str]
    message: str = ""
    line: Fraction | None = None
    voucher_sha: str = ""
    causing_seat: str = ""
    replayed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "payment_no": self.payment_no, "voucher_no": self.voucher_no,
            "period": self.period, "contract_id": self.contract_id, "scheme": self.scheme,
            "status": self.status, "created_at": self.created_at, "paid_at": self.paid_at,
            "signed_by": self.signed_by, "class_id": self.class_id, "student_id": self.student_id,
            "pressure_fact_id": self.pressure_fact_id, "levy_total": fstr(self.levy_total),
            "line": None if self.line is None else fstr(self.line),
            "allocations": [a.to_dict() for a in self.allocations],
            "entry_ids": list(self.entry_ids), "materials": dict(self.materials),
            "message": self.message, "voucher_sha": self.voucher_sha,
            "causing_seat": self.causing_seat,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Payment":
        return cls(
            payment_no=d["payment_no"], voucher_no=d.get("voucher_no", ""),
            period=d["period"], contract_id=d["contract_id"], scheme=d["scheme"],
            status=d["status"], created_at=d.get("created_at", ""), paid_at=d.get("paid_at", ""),
            signed_by=d.get("signed_by", ""), class_id=d.get("class_id", ""),
            student_id=d.get("student_id", ""), pressure_fact_id=d.get("pressure_fact_id", ""),
            levy_total=F(d.get("levy_total", 0)),
            allocations=[AllocationLine.from_dict(a) for a in d.get("allocations", [])],
            entry_ids=list(d.get("entry_ids", [])), materials=dict(d.get("materials", {})),
            message=d.get("message", ""),
            line=None if d.get("line") is None else F(d["line"]),
            voucher_sha=d.get("voucher_sha", ""), causing_seat=d.get("causing_seat", ""),
        )


def load_seed(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))
