"""Offline platform ledger: report ingestion, batch freeze, per-document
named report issuance, subscription processing and look-back queries.

Everything is persisted as JSON under a state directory (exact rationals are
kept as ``"num/den"`` strings); the platform runs fully offline with the
Python standard library only.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

from .engine import ENGINE_VERSION, LookThroughEngine, NecessaryReportMissing
from .fracutil import FractionCodec, F
from .model import (
    BATCH_NOT_FROZEN,
    REPORTS_INCOMPLETE,
    SIGNED_REPORT_NOT_AVAILABLE,
    Account,
    FundReportArtifact,
    IndustryMapping,
    Limits,
    QuarterReport,
    RiskOrder,
)
from .risk import RiskDesk


class BatchIncomplete(RuntimeError):
    """A same-quarter report batch cannot be frozen: some expected tables absent."""

    def __init__(self, period: str, expected: list[str], received: list[str], missing: list[str]):
        self.period = period
        self.expected = expected
        self.received = received
        self.missing = missing
        super().__init__(
            f"期 {period} 季报未收齐：期望 {expected}，实到 {received}，缺失 {missing}"
        )


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _sha16(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


class Platform:
    def __init__(self, state_dir: str | Path = "paperfund_state"):
        self.state = Path(state_dir)
        (self.state / "vouchers").mkdir(parents=True, exist_ok=True)
        (self.state / "batches").mkdir(parents=True, exist_ok=True)
        (self.state / "reports").mkdir(parents=True, exist_ok=True)
        (self.state / "orders").mkdir(parents=True, exist_ok=True)
        self.meta = self._read_json(self.state / "meta.json", default={"order_seq": 0, "sub_seq": 0})
        self.accounts: dict[str, Account] = {}
        self._load_accounts()

    # ------------------------------------------------------------- storage
    def _write_json(self, path: Path, obj: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(FractionCodec.dumps(obj), encoding="utf-8")
        os.replace(tmp, path)

    def _read_json(self, path: Path, default: Any = None) -> Any:
        if not path.exists():
            return default
        return FractionCodec.loads(path.read_text(encoding="utf-8"))

    def _save_meta(self) -> None:
        self._write_json(self.state / "meta.json", self.meta)

    # ------------------------------------------------------------- accounts
    def register_account(self, account: Account) -> Account:
        self.accounts[account.account_id] = account
        data = {
            aid: {
                "account_id": a.account_id,
                "name": a.name,
                "direct_holdings": {k: str(F(v)) for k, v in a.direct_holdings.items()},
            }
            for aid, a in self.accounts.items()
        }
        self._write_json(self.state / "accounts.json", data)
        return account

    def load_accounts_file(self, path: str | Path) -> list[Account]:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        accounts = data["accounts"] if isinstance(data, dict) and "accounts" in data else data
        out = []
        for d in accounts:
            acc = Account(
                account_id=d["account_id"],
                name=d.get("name", d["account_id"]),
                direct_holdings=d.get("direct_holdings", {}),
            )
            out.append(self.register_account(acc))
        return out

    def _load_accounts(self) -> None:
        data = self._read_json(self.state / "accounts.json", default={}) or {}
        for aid, d in data.items():
            self.accounts[aid] = Account(
                account_id=d["account_id"],
                name=d.get("name", aid),
                direct_holdings=d.get("direct_holdings", {}),
            )

    def get_account(self, account_id: str) -> Account:
        if account_id not in self.accounts:
            raise KeyError(f"未登记账户 {account_id}")
        return self.accounts[account_id]

    # ------------------------------------------------------------- vouchers
    def ingest_report(self, rep: QuarterReport) -> QuarterReport:
        if not rep.doc_id:
            rep.doc_id = f"VCH-{rep.period}-{rep.fund_id}"
        path = self.state / "vouchers" / rep.period / f"{rep.fund_id}.json"
        self._write_json(path, rep.to_dict())
        return rep

    def ingest_package(self, pkg: dict[str, Any]) -> list[QuarterReport]:
        period = pkg["period"]
        if pkg.get("expected_funds") or pkg.get("terminal_names"):
            self._write_json(
                self.state / "vouchers" / period / "_meta.json",
                {
                    "period": period,
                    "expected_funds": pkg.get("expected_funds", []),
                    "terminal_names": pkg.get("terminal_names", {}),
                    "title": pkg.get("title", ""),
                },
            )
        reps = []
        for d in pkg["reports"]:
            rep = QuarterReport.from_dict(
                {
                    "period": d.get("period", period),
                    "fund_id": d["fund_id"],
                    "source": d.get("source", pkg.get("source", "")),
                    "received_at": d.get("received_at", pkg.get("received_at", "")),
                    "doc_id": d.get("doc_id", ""),
                    "rows": d["rows"],
                }
            )
            reps.append(self.ingest_report(rep))
        return reps

    def load_period_meta(self, period: str) -> dict[str, Any]:
        return self._read_json(self.state / "vouchers" / period / "_meta.json", default={}) or {}

    def load_reports(self, period: str) -> dict[str, QuarterReport]:
        d = self.state / "vouchers" / period
        if not d.exists():
            return {}
        out: dict[str, QuarterReport] = {}
        for p in sorted(d.glob("*.json")):
            if p.name.startswith("_"):
                continue
            rep = QuarterReport.from_dict(self._read_json(p))
            out[rep.fund_id] = rep
        return out

    def build_engine(self, period: str) -> LookThroughEngine | None:
        reports = self.load_reports(period)
        if not reports:
            return None
        names = self.load_period_meta(period).get("terminal_names", {})
        return LookThroughEngine(reports, terminal_names=names)

    # ------------------------------------------------------------- batch freeze
    def freeze_batch(
        self,
        period: str,
        expected: list[str] | None = None,
        now: str | None = None,
    ) -> dict[str, Any]:
        """Freeze the whole same-quarter batch: settle ALL portfolios upfront."""
        reports = self.load_reports(period)
        meta = self.load_period_meta(period)
        expected = expected or meta.get("expected_funds") or sorted(reports)
        missing = [f for f in expected if f not in reports]
        if missing:
            raise BatchIncomplete(period, list(expected), sorted(reports), missing)

        frozen_at = now or now_iso()
        engine = LookThroughEngine(reports, terminal_names=meta.get("terminal_names", {}))
        results = engine.settle_all()

        batch_id = "BATCH-" + period + "-" + _sha16(
            ",".join(f"{f}:{reports[f].content_sha}" for f in sorted(reports))
        )
        artifacts: list[dict[str, Any]] = []
        report_ids: list[str] = []
        for fid in sorted(results):
            art = FundReportArtifact(
                report_id=f"RPT-{period}-BATCH-{fid}",
                period=period,
                fund_id=fid,
                handoff="BATCH_FREEZE",
                issued_at=frozen_at,
                result=results[fid],
                source_doc_ids=[reports[fid].doc_id or f"VCH-{period}-{fid}"],
                engine=ENGINE_VERSION,
            )
            art.seal = art.compute_seal()
            self._write_json(self.state / "reports" / f"{art.report_id}.json", art.to_dict())
            artifacts.append(art.to_dict())
            report_ids.append(art.report_id)

        record = {
            "batch_id": batch_id,
            "period": period,
            "frozen_at": frozen_at,
            "expected": list(expected),
            "received": sorted(reports),
            "report_ids": report_ids,
            "artifacts": artifacts,
            "closed_groups": [
                g.to_dict() for g in results[sorted(results)[0]].closed_groups
            ],
        }
        self._write_json(self.state / "batches" / f"{period}.json", record)
        return record

    def get_batch(self, period: str) -> dict[str, Any] | None:
        return self._read_json(self.state / "batches" / f"{period}.json", default=None)

    def batch_report_dict(self, period: str, fund_id: str) -> dict[str, Any] | None:
        batch = self.get_batch(period)
        if not batch:
            return None
        for art in batch["artifacts"]:
            if art["fund_id"] == fund_id:
                return art
        return None

    # ------------------------------------------------------------- per-doc issue
    def issue_named_report(
        self,
        period: str,
        fund_id: str,
        now: str | None = None,
    ) -> FundReportArtifact:
        """Generate one signed named penetration report for a requested fund.

        Recursively pulls every received voucher needed by the holding graph.
        """
        engine = self.build_engine(period)
        if engine is None or fund_id not in engine.reports:
            raise NecessaryReportMissing(fund_id, [fund_id])
        result = engine.look_through(fund_id)  # raises NecessaryReportMissing
        reports = engine.reports
        art = FundReportArtifact(
            report_id=f"RPT-{period}-DOC-{fund_id}",
            period=period,
            fund_id=fund_id,
            handoff="PER_DOC",
            issued_at=now or now_iso(),
            result=result,
            source_doc_ids=sorted({
                reports[f].doc_id or f"VCH-{period}-{f}"
                for f in self._reachable_funds(engine, fund_id)
            }),
            engine=ENGINE_VERSION,
        )
        art.seal = art.compute_seal()
        self._write_json(self.state / "reports" / f"{art.report_id}.json", art.to_dict())
        return art

    @staticmethod
    def _reachable_funds(engine: LookThroughEngine, fund_id: str) -> list[str]:
        seen = {fund_id}
        stack = [fund_id]
        while stack:
            u = stack.pop()
            for v in engine.fund_adj.get(u, []):
                if v in engine.reports and v not in seen:
                    seen.add(v)
                    stack.append(v)
        return sorted(seen)

    def get_report_dict(self, report_id: str) -> dict[str, Any] | None:
        return self._read_json(self.state / "reports" / f"{report_id}.json", default=None)

    def get_named_report_dict(self, period: str, fund_id: str, handoff: str = "PER_DOC") -> dict[str, Any] | None:
        suffix = "DOC" if handoff == "PER_DOC" else "BATCH"
        return self.get_report_dict(f"RPT-{period}-{suffix}-{fund_id}")

    # ------------------------------------------------------------- risk submit
    def submit_subscription(
        self,
        *,
        account_id: str,
        fund_id: str,
        period: str,
        amount: Any,
        mapping: IndustryMapping,
        limits: Limits,
        handoff: str = "batch",  # "batch" | "per_doc" | "report_id"
        report_id: str | None = None,
        now: str | None = None,
        request_id: str = "",
        desk_open: bool = True,
    ) -> RiskOrder:
        now = now or now_iso()
        account = self.get_account(account_id)
        self.meta["order_seq"] += 1
        seq = int(self.meta["order_seq"])
        self._save_meta()
        day = now[:10].replace("-", "")
        order_no = f"RISK-{day}-{seq:04d}"

        engine = self.build_engine(period)
        report: FundReportArtifact | None = None
        block_code: str | None = None
        block_message = ""
        missing: list[str] = []
        trace_dict: dict[str, Any] | None = None

        # First, distinguish “quarterly reports not collected / necessary voucher
        # missing” from everything else — even before looking for a signed file.
        if engine is not None and fund_id in engine.reports:
            chain = engine.resolution_chain(fund_id)
            if chain:
                block_code = REPORTS_INCOMPLETE
                missing = chain
                block_message = (
                    f"期 {period} 的季报未收齐：穿透 {fund_id} 所需成分凭单沿 "
                    f"{' → '.join(chain)} 缺失，无法结算"
                )
        elif engine is None or fund_id not in (engine.reports if engine else {}):
            if handoff == "per_doc":
                block_code = REPORTS_INCOMPLETE
                missing = [fund_id]
                block_message = f"期 {period} 未收到基金 {fund_id} 的成分份额表（季报未收齐）"

        if block_code is None:
            stored: dict[str, Any] | None = None
            if handoff == "batch":
                stored = self.batch_report_dict(period, fund_id)
                if stored is None:
                    batch = self.get_batch(period)
                    if batch is None:
                        block_code = BATCH_NOT_FROZEN
                        block_message = f"期 {period} 尚未整批冻结，整批法无现成报告可取"
                    else:
                        block_code = SIGNED_REPORT_NOT_AVAILABLE
                        block_message = f"已冻结批次中没有基金 {fund_id} 的报告件"
            elif handoff == "per_doc":
                if not desk_open:
                    block_code = SIGNED_REPORT_NOT_AVAILABLE
                    block_message = (
                        "穿透席短暂停工：逐件法无法为从未办理的 "
                        f"{fund_id} 补签具名报告，C 无签件，申请挂起等待恢复"
                    )
                else:
                    stored = self.get_named_report_dict(period, fund_id, "PER_DOC")
                    if stored is None:
                        block_code = SIGNED_REPORT_NOT_AVAILABLE
                        block_message = (
                            f"逐件法下基金 {fund_id} 尚未申请/签发具名穿透报告（无签件）"
                        )
            elif handoff == "report_id":
                if not report_id:
                    block_code = SIGNED_REPORT_NOT_AVAILABLE
                    block_message = "report_id 交接方式缺少报告编号"
                else:
                    stored = self.get_report_dict(report_id)
                    if stored is None:
                        block_code = SIGNED_REPORT_NOT_AVAILABLE
                        block_message = f"找不到签件 {report_id}"
            else:
                raise ValueError(f"unknown handoff mode {handoff!r}")

            if stored is not None and engine is not None:
                # Re-settle from the frozen vouchers and verify the sealed report
                # numbers are identical (single solver, same freeze period).
                result = engine.look_through(fund_id)
                live = FundReportArtifact(
                    report_id=stored["report_id"],
                    period=stored["period"],
                    fund_id=stored["fund_id"],
                    handoff=stored["handoff"],
                    issued_at=stored["issued_at"],
                    result=result,
                    source_doc_ids=stored.get("source_doc_ids", []),
                    engine=stored.get("engine", ENGINE_VERSION),
                )
                if live.compute_seal() != stored.get("seal") or result.fingerprint() != stored["result"]["fingerprint"]:
                    block_code = SIGNED_REPORT_NOT_AVAILABLE
                    block_message = (
                        f"签件 {stored['report_id']} 与当前冻结凭单结算结果不一致，"
                        "拒绝以旧件审单（请重新签发）"
                    )
                else:
                    live.seal = stored.get("seal") or live.compute_seal()
                    report = live
                    if result.unattributable > 0:
                        trace = engine.unknown_trace(account_id, fund_id, amount, result)
                        trace_dict = trace.to_dict()

        order = RiskDesk().evaluate(
            order_no=order_no,
            seq=seq,
            now=now,
            account=account,
            fund_id=fund_id,
            period=period,
            amount=amount,
            mapping=mapping,
            limits=limits,
            report=report,
            block_code=block_code,
            block_message=block_message,
            missing=missing,
            closed_trace_dict=trace_dict,
            request_id=request_id,
        )

        if order.status == "APPROVED":
            self.meta["sub_seq"] = int(self.meta.get("sub_seq", 0)) + 1
            self._save_meta()
            order.subscription_no = f"SIM-{day}-{int(self.meta['sub_seq']):04d}"

        self._write_json(self.state / "orders" / f"{order_no}.json", order.to_dict())
        index = self._read_json(self.state / "orders_index.json", default=[]) or []
        index.append(
            {
                "order_no": order.order_no,
                "subscription_no": order.subscription_no,
                "account_id": account_id,
                "fund_id": fund_id,
                "period": period,
                "status": order.status,
                "code": order.code,
                "created_at": now,
            }
        )
        self._write_json(self.state / "orders_index.json", index)
        return order

    # ------------------------------------------------------------- queries
    def get_order(self, order_no: str) -> RiskOrder:
        data = self._read_json(self.state / "orders" / f"{order_no}.json", default=None)
        if data is None:
            # also allow looking up by subscription number
            for idx in self.list_order_index():
                if idx.get("subscription_no") == order_no:
                    return self.get_order(idx["order_no"])
            raise KeyError(f"找不到风险单 {order_no}")
        return RiskOrder.from_dict(data)

    def list_order_index(self) -> list[dict[str, Any]]:
        return self._read_json(self.state / "orders_index.json", default=[]) or []

    def list_orders(self) -> list[RiskOrder]:
        return [self.get_order(i["order_no"]) for i in self.list_order_index()]

    def trace_fund(
        self,
        *,
        account_id: str,
        fund_id: str,
        period: str,
        amount: Any,
    ) -> dict[str, Any]:
        engine = self.build_engine(period)
        if engine is None:
            raise KeyError(f"期 {period} 无收到的报告")
        result = engine.look_through(fund_id)
        return engine.unknown_trace(account_id, fund_id, amount, result).to_dict()

    def reset(self) -> None:
        """Wipe the state directory (tests / demo reproducibility)."""
        if self.state.exists():
            shutil.rmtree(self.state)
        self.__init__(self.state)
