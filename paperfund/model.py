"""Core domain objects for the paper-fund penetration desk.

All weights and money amounts are :class:`fractions.Fraction` so every
settlement is exact rational arithmetic.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any

from .fracutil import F, FractionCodec, fstr

# Constituent target kinds -------------------------------------------------
KIND_FUND = "FUND"        # target is another simulated fund (recursive holding)
KIND_ASSET = "ASSET"      # target is a named final asset (stock / bond / ...)
KIND_CASH = "CASH"        # explicitly registered cash position, own final category

TERMINAL_KINDS = (KIND_ASSET, KIND_CASH)

# Decision / block codes ----------------------------------------------------
OK = "OK"
LIMIT_EXCEEDED = "LIMIT_EXCEEDED"                      # reports complete+penetrable, cap breached
REPORTS_INCOMPLETE = "REPORTS_INCOMPLETE"              # 未收齐的季报 / necessary voucher missing
BATCH_NOT_FROZEN = "BATCH_NOT_FROZEN"                  # batch handoff has no frozen batch
SIGNED_REPORT_NOT_AVAILABLE = "SIGNED_REPORT_NOT_AVAILABLE"  # per-doc: never issued / desk down
CLOSED_LOOP_UNATTRIBUTABLE = "CLOSED_LOOP_UNATTRIBUTABLE"    # 齐件后查明封闭循环
MAPPING_MISSING = "MAPPING_MISSING"                    # terminal asset without official industry

APPROVED = "APPROVED"
REJECTED = "REJECTED"
BLOCKED = "BLOCKED"  # cannot even evaluate limits (missing report / closed loop gate)


@dataclass(frozen=True)
class ConstituentRow:
    """One row of a received constituent share table (成分份额表行)."""

    target: str
    kind: str
    weight: Any  # Fraction-coercible; stored as Fraction
    ref: str = ""  # source line / voucher row reference

    def __post_init__(self) -> None:
        object.__setattr__(self, "weight", F(self.weight))
        if self.weight < 0:
            raise ValueError(f"negative weight for {self.target}: {self.weight}")
        if self.kind not in (KIND_FUND, KIND_ASSET, KIND_CASH):
            raise ValueError(f"unknown constituent kind {self.kind!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "kind": self.kind,
            "weight": fstr(self.weight),
            "ref": self.ref,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ConstituentRow":
        return cls(target=d["target"], kind=d["kind"], weight=d["weight"], ref=d.get("ref", ""))


@dataclass
class QuarterReport:
    """A actually-received quarterly constituent table for one fund."""

    period: str
    fund_id: str
    rows: list[ConstituentRow]
    source: str = ""
    received_at: str = ""
    doc_id: str = ""  # voucher id assigned by the ledger

    @property
    def content_sha(self) -> str:
        import hashlib

        payload = {
            "period": self.period,
            "fund_id": self.fund_id,
            "rows": [r.to_dict() for r in sorted(self.rows, key=lambda r: (r.kind, r.target, r.ref))],
            "source": self.source,
        }
        return hashlib.sha256(FractionCodec.canonical_bytes(payload)).hexdigest()[:16]

    def weight_sum(self):
        from fractions import Fraction

        return sum((r.weight for r in self.rows), Fraction(0))

    def to_dict(self) -> dict[str, Any]:
        return {
            "period": self.period,
            "fund_id": self.fund_id,
            "source": self.source,
            "received_at": self.received_at,
            "doc_id": self.doc_id,
            "content_sha": self.content_sha,
            "rows": [r.to_dict() for r in self.rows],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "QuarterReport":
        return cls(
            period=d["period"],
            fund_id=d["fund_id"],
            rows=[ConstituentRow.from_dict(r) for r in d["rows"]],
            source=d.get("source", ""),
            received_at=d.get("received_at", ""),
            doc_id=d.get("doc_id", ""),
        )


@dataclass(frozen=True)
class IndustryMapping:
    """The official current-quarter industry mapping (当季正式行业映射)."""

    period: str
    version: str
    asset_category: dict[str, str]  # terminal id -> industry/category id
    category_name: dict[str, str] = field(default_factory=dict)

    def category_of(self, terminal_id: str) -> str | None:
        return self.asset_category.get(terminal_id)

    def name_of(self, category: str) -> str:
        return self.category_name.get(category, category)

    def fingerprint(self) -> str:
        import hashlib

        return hashlib.sha256(
            FractionCodec.canonical_bytes(
                {"period": self.period, "version": self.version, "m": self.asset_category}
            )
        ).hexdigest()[:16]

    def to_dict(self) -> dict[str, Any]:
        return {
            "period": self.period,
            "version": self.version,
            "asset_category": self.asset_category,
            "category_name": self.category_name,
            "fingerprint": self.fingerprint(),
        }


@dataclass(frozen=True)
class Limits:
    """Absolute yuan caps per industry/category. ``None`` means lenient/unlimited."""

    caps: dict[str, Any]  # category -> Fraction | None

    def cap_for(self, category: str):
        c = self.caps.get(category)
        return None if c is None else F(c)

    def fingerprint(self) -> str:
        import hashlib

        norm = {k: (None if v is None else fstr(F(v))) for k, v in sorted(self.caps.items())}
        return hashlib.sha256(FractionCodec.canonical_bytes(norm)).hexdigest()[:16]

    def to_dict(self) -> dict[str, Any]:
        return {k: (None if v is None else fstr(F(v))) for k, v in sorted(self.caps.items())}


@dataclass(frozen=True)
class Account:
    account_id: str
    name: str
    direct_holdings: dict[str, Any] = field(default_factory=dict)  # terminal asset id -> yuan

    def holdings(self) -> dict[str, Fraction]:
        return {k: F(v) for k, v in self.direct_holdings.items()}


@dataclass
class ClosedGroupInfo:
    """An explicitly listed pure internal closed group (封闭组)."""

    group_id: str
    member_funds: list[str]
    edges: list[dict[str, Any]]  # {src, dst, weight}
    note: str = "组内全部成分份额只指向组内基金，无任何终端资产/现金出口，价值永久循环"

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_id": self.group_id,
            "member_funds": list(self.member_funds),
            "edges": self.edges,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ClosedGroupInfo":
        return cls(
            group_id=d["group_id"],
            member_funds=list(d["member_funds"]),
            edges=list(d["edges"]),
            note=d.get("note", ""),
        )


@dataclass
class LookThroughResult:
    """Exact penetration result for one fund in one frozen period."""

    period: str
    fund_id: str
    terminal_fractions: dict[str, Fraction]  # terminal id -> fraction of fund value
    terminal_kinds: dict[str, str]
    terminal_names: dict[str, str] = field(default_factory=dict)
    unattributable: Fraction = Fraction(0)
    closed_groups: list[ClosedGroupInfo] = field(default_factory=list)
    group_trap: dict[str, Fraction] = field(default_factory=dict)  # group_id -> trapped fraction
    resolvable: bool = True
    missing_chain: list[str] = field(default_factory=list)

    def attributed_total(self) -> Fraction:
        from fractions import Fraction

        return sum(self.terminal_fractions.values(), Fraction(0))

    def check_sums_to_one(self) -> bool:
        from fractions import Fraction

        return self.attributed_total() + F(self.unattributable) == Fraction(1)

    def fingerprint(self) -> str:
        """Stable identity of the settlement numbers (mode-independent)."""
        import hashlib

        payload = {
            "period": self.period,
            "fund_id": self.fund_id,
            "terminal_fractions": {k: fstr(v) for k, v in sorted(self.terminal_fractions.items())},
            "unattributable": fstr(self.unattributable),
            "group_trap": {k: fstr(v) for k, v in sorted(self.group_trap.items())},
            "closed_groups": [g.group_id for g in sorted(self.closed_groups, key=lambda g: g.group_id)],
        }
        return hashlib.sha256(FractionCodec.canonical_bytes(payload)).hexdigest()[:20]

    def core_dict(self) -> dict[str, Any]:
        return {
            "period": self.period,
            "fund_id": self.fund_id,
            "terminal_fractions": {k: fstr(v) for k, v in sorted(self.terminal_fractions.items())},
            "terminal_kinds": dict(sorted(self.terminal_kinds.items())),
            "terminal_names": dict(sorted(self.terminal_names.items())),
            "unattributable": fstr(self.unattributable),
            "group_trap": {k: fstr(v) for k, v in sorted(self.group_trap.items())},
            "closed_groups": [g.to_dict() for g in self.closed_groups],
            "fingerprint": self.fingerprint(),
            "sums_to_one": self.check_sums_to_one(),
        }


@dataclass
class FundReportArtifact:
    """A signed/issued named penetration report (具名穿透报告 / 签件)."""

    report_id: str
    period: str
    fund_id: str
    handoff: str  # "BATCH_FREEZE" | "PER_DOC"
    issued_at: str
    result: LookThroughResult
    source_doc_ids: list[str] = field(default_factory=list)
    engine: str = "paperfund-lt/1.0"
    seal: str = ""

    def seal_payload(self) -> dict[str, Any]:
        return {
            "report_id": self.report_id,
            "period": self.period,
            "fund_id": self.fund_id,
            "handoff": self.handoff,
            "engine": self.engine,
            "core": self.result.core_dict(),
            "source_doc_ids": sorted(self.source_doc_ids),
        }

    def compute_seal(self) -> str:
        import hashlib

        return hashlib.sha256(FractionCodec.canonical_bytes(self.seal_payload())).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "report_id": self.report_id,
            "period": self.period,
            "fund_id": self.fund_id,
            "handoff": self.handoff,
            "issued_at": self.issued_at,
            "engine": self.engine,
            "seal": self.seal,
            "source_doc_ids": self.source_doc_ids,
            "result": self.result.core_dict(),
        }


@dataclass
class AssetExposure:
    """One underlying terminal asset's contribution to an account's category total."""

    terminal_id: str
    terminal_name: str
    kind: str
    category: str | None
    category_name: str
    direct_amount: Fraction
    fund_amount: Fraction          # subscription amount * look-through fraction
    total_amount: Fraction
    fund_fraction: Fraction | None = None  # fraction from the subscribed fund report

    def to_dict(self) -> dict[str, Any]:
        return {
            "terminal_id": self.terminal_id,
            "terminal_name": self.terminal_name,
            "kind": self.kind,
            "category": self.category,
            "category_name": self.category_name,
            "direct_amount": fstr(self.direct_amount),
            "fund_amount": fstr(self.fund_amount),
            "total_amount": fstr(self.total_amount),
            "fund_fraction": None if self.fund_fraction is None else fstr(self.fund_fraction),
        }


@dataclass
class CategoryCheck:
    category: str
    category_name: str
    total: Fraction
    cap: Fraction | None
    direct: Fraction
    via_fund: Fraction
    exceeded: bool
    excess: Fraction

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "category_name": self.category_name,
            "total": fstr(self.total),
            "cap": None if self.cap is None else fstr(self.cap),
            "direct": fstr(self.direct),
            "via_fund": fstr(self.via_fund),
            "exceeded": self.exceeded,
            "excess": fstr(self.excess),
        }


@dataclass
class ClosedTraceStep:
    """One edge in the unknown-quality propagation into the account."""

    level: int
    src: str
    dst: str
    edge_kind: str          # "ACCOUNT_SUBSCRIPTION" | "FUND_HOLDING" | "CLOSED_LOOP_EDGE"
    weight: Fraction        # share carried across this edge relative to source value
    flow_amount: Fraction   # yuan of unknown quality crossing this edge (account yuan)
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "src": self.src,
            "dst": self.dst,
            "edge_kind": self.edge_kind,
            "weight": fstr(self.weight),
            "flow_amount": fstr(self.flow_amount),
            "note": self.note,
        }


@dataclass
class ClosedTrace:
    """Trace of permanently-unattributable mass from a subscription into closed groups."""

    account_id: str
    fund_id: str
    amount: Fraction
    total_unknown: Fraction
    group_traces: list[dict[str, Any]]  # per group: group + entry edge + steps + mass

    def to_dict(self) -> dict[str, Any]:
        return {
            "account_id": self.account_id,
            "fund_id": self.fund_id,
            "amount": fstr(self.amount),
            "total_unknown": fstr(self.total_unknown),
            "group_traces": self.group_traces,
        }


@dataclass
class RiskOrder:
    """Immutable risk decision / simulated subscription order (旧风险单不可改写)."""

    order_no: str
    status: str            # APPROVED / REJECTED / BLOCKED
    code: str
    message: str
    account_id: str
    account_name: str
    fund_id: str
    period: str
    amount: Fraction
    created_at: str
    subscription_no: str = ""  # 模拟认购号，仅 APPROVED 时签发
    request_id: str = ""
    # immutable snapshots
    report_id: str = ""
    report_seal: str = ""
    report_fingerprint: str = ""
    mapping_version: str = ""
    mapping_fingerprint: str = ""
    limits_fingerprint: str = ""
    account_holdings_snapshot: dict[str, str] = field(default_factory=dict)
    category_checks: list[CategoryCheck] = field(default_factory=list)
    asset_exposures: list[AssetExposure] = field(default_factory=list)
    violations: list[dict[str, Any]] = field(default_factory=list)
    closed_trace: dict[str, Any] | None = None
    missing: list[str] = field(default_factory=list)
    seq: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_no": self.order_no,
            "status": self.status,
            "code": self.code,
            "message": self.message,
            "request_id": self.request_id,
            "account_id": self.account_id,
            "account_name": self.account_name,
            "fund_id": self.fund_id,
            "period": self.period,
            "amount": fstr(self.amount),
            "created_at": self.created_at,
            "subscription_no": self.subscription_no,
            "report_id": self.report_id,
            "report_seal": self.report_seal,
            "report_fingerprint": self.report_fingerprint,
            "mapping_version": self.mapping_version,
            "mapping_fingerprint": self.mapping_fingerprint,
            "limits_fingerprint": self.limits_fingerprint,
            "account_holdings_snapshot": dict(self.account_holdings_snapshot),
            "category_checks": [c.to_dict() for c in self.category_checks],
            "asset_exposures": [a.to_dict() for a in self.asset_exposures],
            "violations": self.violations,
            "closed_trace": self.closed_trace,
            "missing": list(self.missing),
            "seq": self.seq,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "RiskOrder":
        return cls(
            order_no=d["order_no"],
            status=d["status"],
            code=d["code"],
            message=d["message"],
            account_id=d["account_id"],
            account_name=d.get("account_name", ""),
            fund_id=d["fund_id"],
            period=d["period"],
            amount=F(d["amount"]),
            created_at=d["created_at"],
            subscription_no=d.get("subscription_no", ""),
            request_id=d.get("request_id", ""),
            report_id=d.get("report_id", ""),
            report_seal=d.get("report_seal", ""),
            report_fingerprint=d.get("report_fingerprint", ""),
            mapping_version=d.get("mapping_version", ""),
            mapping_fingerprint=d.get("mapping_fingerprint", ""),
            limits_fingerprint=d.get("limits_fingerprint", ""),
            account_holdings_snapshot=d.get("account_holdings_snapshot", {}),
            category_checks=[CategoryCheck(**{k: (F(v) if k in ("total", "cap", "direct", "via_fund", "excess") and v is not None else v) for k, v in c.items()}) for c in d.get("category_checks", [])],
            asset_exposures=[AssetExposure(**{k: (F(v) if k in ("direct_amount", "fund_amount", "total_amount", "fund_fraction") and v is not None else v) for k, v in a.items()}) for a in d.get("asset_exposures", [])],
            violations=d.get("violations", []),
            closed_trace=d.get("closed_trace"),
            missing=d.get("missing", []),
            seq=d.get("seq", 0),
        )
