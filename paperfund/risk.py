"""Risk desk: aggregate account direct holdings + look-through subscription
exposure against the current-quarter official industry caps.

The desk only consumes a frozen/issued penetration result and an industry
mapping; it never mutates fund reports.
"""
from __future__ import annotations

from fractions import Fraction
from typing import Any

from .fracutil import F, fstr
from .model import (
    APPROVED,
    BLOCKED,
    LIMIT_EXCEEDED,
    MAPPING_MISSING,
    OK,
    REJECTED,
    Account,
    AssetExposure,
    CategoryCheck,
    FundReportArtifact,
    IndustryMapping,
    Limits,
    RiskOrder,
)


class RiskDesk:
    """Pure evaluation logic; persistence/numbering lives in :class:`Platform`."""

    def evaluate(
        self,
        *,
        order_no: str,
        seq: int,
        now: str,
        account: Account,
        fund_id: str,
        period: str,
        amount: Any,
        mapping: IndustryMapping,
        limits: Limits,
        report: FundReportArtifact | None,
        block_code: str | None = None,
        block_message: str = "",
        missing: list[str] | None = None,
        closed_trace_dict: dict[str, Any] | None = None,
        request_id: str = "",
        subscription_no: str = "",
    ) -> RiskOrder:
        amount = F(amount)
        holdings = account.holdings()
        snapshot = {k: fstr(v) for k, v in sorted(holdings.items())}

        # ---- hard block: no usable signed report -------------------------
        if report is None or block_code is not None:
            code = block_code or "REPORT_UNAVAILABLE"
            status = BLOCKED
            return RiskOrder(
                order_no=order_no,
                status=status,
                code=code,
                message=block_message or self._default_block_message(code, fund_id),
                account_id=account.account_id,
                account_name=account.name,
                fund_id=fund_id,
                period=period,
                amount=amount,
                created_at=now,
                subscription_no="",
                request_id=request_id,
                account_holdings_snapshot=snapshot,
                missing=list(missing or []),
                seq=seq,
            )

        result = report.result

        # ---- mapping completeness ---------------------------------------
        unmapped: list[str] = []
        all_terminal_ids = set(result.terminal_fractions) | set(holdings)
        for tid in sorted(all_terminal_ids):
            if mapping.category_of(tid) is None:
                unmapped.append(tid)
        if unmapped:
            return RiskOrder(
                order_no=order_no,
                status=BLOCKED,
                code=MAPPING_MISSING,
                message=(
                    f"当季行业映射 {mapping.version} 未覆盖最终标的 {unmapped}，"
                    "无法逐行业核准上限"
                ),
                account_id=account.account_id,
                account_name=account.name,
                fund_id=fund_id,
                period=period,
                amount=amount,
                created_at=now,
                request_id=request_id,
                report_id=report.report_id,
                report_seal=report.seal,
                report_fingerprint=result.fingerprint(),
                mapping_version=mapping.version,
                mapping_fingerprint=mapping.fingerprint(),
                limits_fingerprint=limits.fingerprint(),
                account_holdings_snapshot=snapshot,
                missing=unmapped,
                seq=seq,
            )

        # ---- build per-asset exposures (direct + fund look-through) -------
        exposures: dict[str, AssetExposure] = {}

        def _ensure(tid: str) -> AssetExposure:
            if tid not in exposures:
                kind = result.terminal_kinds.get(tid, "ASSET")
                name = result.terminal_names.get(tid, tid)
                cat = mapping.category_of(tid)
                exposures[tid] = AssetExposure(
                    terminal_id=tid,
                    terminal_name=name,
                    kind=kind,
                    category=cat,
                    category_name=mapping.name_of(cat) if cat else tid,
                    direct_amount=Fraction(0),
                    fund_amount=Fraction(0),
                    total_amount=Fraction(0),
                )
            return exposures[tid]

        for tid, amt in holdings.items():
            ex = _ensure(tid)
            ex.direct_amount += amt
            ex.total_amount += amt

        for tid, frac in result.terminal_fractions.items():
            ex = _ensure(tid)
            add = amount * frac
            ex.fund_amount += add
            ex.total_amount += add
            ex.fund_fraction = frac if ex.fund_fraction is None else ex.fund_fraction + frac

        exposure_list = sorted(exposures.values(), key=lambda e: (-e.total_amount, e.terminal_id))

        # ---- aggregate per industry/category -----------------------------
        cat_direct: dict[str, Fraction] = {}
        cat_fund: dict[str, Fraction] = {}
        cat_name: dict[str, str] = {}
        for ex in exposure_list:
            cat = ex.category or f"UNMAPPED:{ex.terminal_id}"
            cat_direct[cat] = cat_direct.get(cat, Fraction(0)) + ex.direct_amount
            cat_fund[cat] = cat_fund.get(cat, Fraction(0)) + ex.fund_amount
            cat_name[cat] = ex.category_name

        checks: list[CategoryCheck] = []
        violations: list[dict[str, Any]] = []
        all_cats = sorted(set(cat_direct) | set(cat_fund) | set(limits.caps))
        for cat in all_cats:
            direct = cat_direct.get(cat, Fraction(0))
            via = cat_fund.get(cat, Fraction(0))
            total = direct + via
            cap = limits.cap_for(cat)
            exceeded = cap is not None and total > cap
            excess = (total - cap) if exceeded else Fraction(0)
            checks.append(
                CategoryCheck(
                    category=cat,
                    category_name=cat_name.get(cat, mapping.name_of(cat)),
                    total=total,
                    cap=cap,
                    direct=direct,
                    via_fund=via,
                    exceeded=exceeded,
                    excess=excess,
                )
            )
            if exceeded:
                # Asset-level provenance so the reject shows the exact underlying
                # asset that pushes the category over its absolute cap.
                assets = [
                    {
                        "terminal_id": e.terminal_id,
                        "terminal_name": e.terminal_name,
                        "kind": e.kind,
                        "direct_amount": fstr(e.direct_amount),
                        "fund_lookthrough_amount": fstr(e.fund_amount),
                        "fund_fraction": None if e.fund_fraction is None else fstr(e.fund_fraction),
                        "total_amount": fstr(e.total_amount),
                    }
                    for e in sorted(
                        (e for e in exposure_list if e.category == cat),
                        key=lambda e: -e.total_amount,
                    )
                ]
                violations.append(
                    {
                        "code": LIMIT_EXCEEDED,
                        "category": cat,
                        "category_name": cat_name.get(cat, mapping.name_of(cat)),
                        "cap": fstr(cap),
                        "total": fstr(total),
                        "direct": fstr(direct),
                        "via_fund": fstr(via),
                        "excess": fstr(excess),
                        "root_assets": assets,
                    }
                )

        # ---- penetrability gate: closed-loop unattributable mass ---------
        if result.unattributable > 0:
            groups = [g.to_dict() for g in result.closed_groups]
            return RiskOrder(
                order_no=order_no,
                status=BLOCKED,
                code="CLOSED_LOOP_UNATTRIBUTABLE",
                message=(
                    f"报告齐件但基金 {fund_id} 有 {fstr(result.unattributable)} 的价值"
                    "永久留在纯内部封闭组，无法穿透到具名标的，不满足‘所有价值可穿透’"
                ),
                account_id=account.account_id,
                account_name=account.name,
                fund_id=fund_id,
                period=period,
                amount=amount,
                created_at=now,
                request_id=request_id,
                report_id=report.report_id,
                report_seal=report.seal,
                report_fingerprint=result.fingerprint(),
                mapping_version=mapping.version,
                mapping_fingerprint=mapping.fingerprint(),
                limits_fingerprint=limits.fingerprint(),
                account_holdings_snapshot=snapshot,
                category_checks=checks,
                asset_exposures=exposure_list,
                violations=[
                    {
                        "code": "CLOSED_LOOP_UNATTRIBUTABLE",
                        "unattributable_fraction": fstr(result.unattributable),
                        "unattributable_amount": fstr(amount * result.unattributable),
                        "closed_groups": groups,
                    }
                ],
                closed_trace=closed_trace_dict,
                seq=seq,
            )

        # ---- limit gate ---------------------------------------------------
        if violations:
            top = violations[0]
            root = top["root_assets"][0] if top["root_assets"] else {}
            message = (
                f"行业 {top['category_name']}（{top['category']}）合计 {top['total']} 元 "
                f"超过绝对上限 {top['cap']} 元，超限 {top['excess']} 元；"
                f"首要底层资产 {root.get('terminal_name', '')}({root.get('terminal_id', '')}) "
                f"贡献 {root.get('total_amount', '?')} 元"
            )
            return RiskOrder(
                order_no=order_no,
                status=REJECTED,
                code=LIMIT_EXCEEDED,
                message=message,
                account_id=account.account_id,
                account_name=account.name,
                fund_id=fund_id,
                period=period,
                amount=amount,
                created_at=now,
                request_id=request_id,
                report_id=report.report_id,
                report_seal=report.seal,
                report_fingerprint=result.fingerprint(),
                mapping_version=mapping.version,
                mapping_fingerprint=mapping.fingerprint(),
                limits_fingerprint=limits.fingerprint(),
                account_holdings_snapshot=snapshot,
                category_checks=checks,
                asset_exposures=exposure_list,
                violations=violations,
                closed_trace=closed_trace_dict,
                seq=seq,
            )

        # ---- approve: issue simulated subscription number ----------------
        return RiskOrder(
            order_no=order_no,
            status=APPROVED,
            code=OK,
            message=(
                f"报告齐全、{fund_id} 全部价值可穿透（合计 1），"
                "各行业绝对金额均在上限内，签发模拟认购号"
            ),
            account_id=account.account_id,
            account_name=account.name,
            fund_id=fund_id,
            period=period,
            amount=amount,
            created_at=now,
            subscription_no=subscription_no,
            request_id=request_id,
            report_id=report.report_id,
            report_seal=report.seal,
            report_fingerprint=result.fingerprint(),
            mapping_version=mapping.version,
            mapping_fingerprint=mapping.fingerprint(),
            limits_fingerprint=limits.fingerprint(),
            account_holdings_snapshot=snapshot,
            category_checks=checks,
            asset_exposures=exposure_list,
            violations=[],
            closed_trace=closed_trace_dict,
            seq=seq,
        )

    @staticmethod
    def _default_block_message(code: str, fund_id: str) -> str:
        if code == "REPORTS_INCOMPLETE":
            return f"基金 {fund_id} 所需季报未收齐，无法结算穿透，审单中止"
        if code == "SIGNED_REPORT_NOT_AVAILABLE":
            return f"逐件法下基金 {fund_id} 尚无穿透席签发的具名报告（签件），等待恢复后补签"
        if code == "BATCH_NOT_FROZEN":
            return f"该期同季报告批尚未整批冻结，整批法无可取现成报告"
        return f"基金 {fund_id} 缺少可用穿透报告（{code}）"
