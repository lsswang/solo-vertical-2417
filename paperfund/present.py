"""Human-readable Chinese rendering for penetration reports, orders and traces."""
from __future__ import annotations

import unicodedata
from typing import Any

from .fracutil import fnum, fstr, yuan
from .model import (
    APPROVED,
    BLOCKED,
    REJECTED,
    FundReportArtifact,
    LookThroughResult,
    RiskOrder,
)

W = 78


def _display_width(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in s)


def rule(title: str = "", char: str = "=") -> str:
    if title:
        head = f" {title} "
        pad = max(0, W - _display_width(head))
        return head + char * pad
    return char * W


def kv(label: str, value: Any) -> str:
    return f"  {label:<28} {value}"


def render_result(result: LookThroughResult, *, subscribe_amount=None) -> str:
    lines: list[str] = []
    lines.append(rule(f"穿透报告 {result.period} / {result.fund_id}"))
    lines.append(f"  具名最终资产/现金落点（有理数份额，合计含未知质量=1）：")
    total = 0
    for tid, frac in sorted(result.terminal_fractions.items(), key=lambda kv: (-kv[1], kv[0])):
        name = result.terminal_names.get(tid, tid)
        kind = "现金" if result.terminal_kinds.get(tid) == "CASH" else "具名资产"
        money = f"，认购 {fstr(subscribe_amount)} 元对应 {yuan(subscribe_amount * frac)}" if subscribe_amount is not None else ""
        lines.append(
            f"    - [{kind}] {name}（{tid}）: {fnum(frac)}"
            + money
        )
        total += frac
    if result.unattributable > 0:
        lines.append(
            f"    - [无法归属质量] 封闭循环留存: {fnum(result.unattributable)}"
            f"{'，认购对应 ' + yuan(subscribe_amount * result.unattributable) if subscribe_amount is not None else ''}"
        )
    else:
        lines.append(f"    - [无法归属质量] 0（全部价值可穿透）")
    lines.append(f"  校验：已归属 {fstr(result.attributed_total())} + 未知 {fstr(result.unattributable)} = 1 "
                 f"({'通过' if result.check_sums_to_one() else '失败'})；指纹 {result.fingerprint()}")
    for g in result.closed_groups:
        lines.append(f"  封闭组 {g.group_id}：成员 {('、'.join(g.member_funds))}（纯内部循环，无终端出口）")
        for e in g.edges:
            lines.append(f"      持仓边 {e['src']} → {e['dst']}  份额 {e['weight']}")
        q = result.group_trap.get(g.group_id)
        if q is not None:
            lines.append(f"      本基金价值落入该组的比例：{fnum(q)}")
    return "\n".join(lines)


def render_category_checks(order: RiskOrder) -> str:
    lines = ["  逐行业绝对金额核准（本户直接持仓 + 申购穿透）："]
    for c in order.category_checks:
        cap = "无上限（宽松）" if c.cap is None else f"{c.cap} 元"
        flag = "  ✗ 超限" if c.exceeded else "  ✓"
        lines.append(
            f"    {flag} {c.category_name}（{c.category}）: "
            f"合计 {yuan(c.total)} = 直接 {yuan(c.direct)} + 基金穿透 {yuan(c.via_fund)}；"
            f"上限 {cap}"
            + (f"；超出 {yuan(c.excess)}" if c.exceeded else "")
        )
    return "\n".join(lines)


def render_violations(order: RiskOrder) -> str:
    lines: list[str] = []
    for v in order.violations:
        if v.get("code") == "CLOSED_LOOP_UNATTRIBUTABLE":
            lines.append("  ✗ 阻断原因：齐件后查明纯内部封闭循环")
            lines.append(f"      不可归属比例 {v['unattributable_fraction']}，"
                         f"对应认购金额 {v['unattributable_amount']} 元")
            for g in v.get("closed_groups", []):
                lines.append(f"      封闭组 {g['group_id']}：{('、'.join(g['member_funds']))}")
        else:
            lines.append(
                f"  ✗ 超限行业：{v['category_name']}（{v['category']}）"
                f" 合计 {v['total']} > 上限 {v['cap']}，超出 {v['excess']} 元"
            )
            lines.append("      超限来自以下底层资产（按贡献排序）：")
            for a in v.get("root_assets", []):
                lines.append(
                    f"        · {a['terminal_name']}（{a['terminal_id']}，{a['kind']}）"
                    f"：合计 {a['total_amount']} 元"
                    f"（本户直接 {a['direct_amount']} + 基金穿透 {a['fund_lookthrough_amount']}"
                    + (f"，报告份额 {a['fund_fraction']}" if a.get("fund_fraction") else "")
                    + "）"
                )
    return "\n".join(lines)


def render_trace(trace: dict[str, Any]) -> str:
    lines = [rule("未知质量回查（封闭循环沿持仓传入本户）", "-")]
    lines.append(f"  账户 {trace['account_id']} 认购基金 {trace['fund_id']}，金额 {trace['amount']} 元")
    lines.append(f"  永久不能归属的质量合计：{trace['total_unknown']} 元")
    if not trace["group_traces"]:
        lines.append("  （无封闭组流入，未知质量为 0）")
    for gt in trace["group_traces"]:
        g = gt["group"]
        lines.append(f"  ┌─ 封闭组 {g['group_id']}：成员 {('、'.join(g['member_funds']))}")
        lines.append(f"  │  落入该组的未知质量：{gt['trapped_mass']} 元")
        for ch in gt["entry_channels"]:
            path = " → ".join(ch["representative_path"])
            lines.append(
                f"  │  入口持仓边 {ch['src']} → {ch['dst']}（表内份额 {ch['weight']}）；"
                f"沿递归结算从申购基金到达该入口的比例 {ch['root_cross_fraction']}，"
                f"传入本户未知质量 {ch['flow_amount']} 元"
            )
            lines.append(f"  │  代表路径：{path}（路径权重积 {ch['path_product']}）")
        for e in gt["internal_circulation"]:
            lines.append(
                f"  │  组内循环边 {e['src']} → {e['dst']} 份额 {e['weight']}，"
                f"每轮循环携带 {e['circulating_amount']} 元（永久留存，不分行业）"
            )
        lines.append("  └─ 原据：该组各基金收到的成分份额表行已随报告封存")
    return "\n".join(lines)


def render_order(order: RiskOrder) -> str:
    status_cn = {APPROVED: "准入 / 已发模拟认购号", REJECTED: "退件 / 上限超限", BLOCKED: "中止 / 资料或穿透性不满足"}
    lines = [rule(f"风险单回查 {order.order_no}")]
    lines.append(kv("结论", f"{order.status}（{order.code}）— {status_cn.get(order.status, '')}"))
    if order.subscription_no:
        lines.append(kv("模拟认购号", order.subscription_no))
    lines.append(kv("账户", f"{order.account_name}（{order.account_id}）"))
    lines.append(kv("申请", f"认购 {order.fund_id} / 期 {order.period} / {yuan(order.amount)}"))
    lines.append(kv("时间", order.created_at))
    lines.append(kv("依据报告", f"{order.report_id or '（无）'} 指纹 {order.report_fingerprint or '-'} 封签 {order.report_seal[:12] or '-'}"))
    lines.append(kv("行业映射", f"{order.mapping_version or '-'}（{order.mapping_fingerprint or '-'}）"))
    lines.append(kv("上限指纹", order.limits_fingerprint or "-"))
    if order.account_holdings_snapshot:
        lines.append(kv("直接持仓快照", order.account_holdings_snapshot))
    if order.missing:
        lines.append(kv("缺失链", " → ".join(order.missing)))
    lines.append("  说明：" + order.message)
    if order.category_checks:
        lines.append(render_category_checks(order))
    if order.violations:
        lines.append(render_violations(order))
    if order.closed_trace:
        lines.append(render_trace(order.closed_trace))
    return "\n".join(lines)


def render_artifact_brief(art: FundReportArtifact) -> str:
    return render_result(art.result) + f"\n  签件 {art.report_id}（{art.handoff}）封签 {art.seal[:16]}"


# ------------------------------------------------- reserve cabinet views
def render_pressure_report(rep: Any) -> str:
    """渲染 PressureReport：逐席压力来源 + 成交/入账时间 + 映射变更标注。"""
    lines = [rule(f"当期行业压力来源事实 {rep.fact_id}（{rep.period} / {rep.category}）")]
    line_txt = "无压力线" if rep.line is None else f"{rep.line} 个单位"
    flag = "✗ 已触及/越过压力线" if rep.triggered else "✓ 未达压力线"
    lines.append(f"  当期映射 {rep.mapping_version}（指纹 {rep.mapping_fingerprint}）；"
                 f"截至 {rep.as_of}；压力线 {line_txt}；红类合计 {rep.total} 个单位 {flag}")
    lines.append("  逐席红类归属：" + "；".join(
        f"{seat}={cats.get(rep.category, 0)}"
        for seat, cats in sorted(rep.seat_category_totals.items())))
    lines.append("  压力来源明细（只含已成交且已入账仓位；被拒认购不在内）：")
    for s in rep.sources:
        chg = ""
        if s.mapping_change:
            c = s.mapping_change
            chg = (f"  ⚠映射变更 {c['change_id']}：{c['asset_id']} 由 {c['old_category']} 改挂 "
                   f"{c['new_category']}（基准报告 {c['source_doc']}，公告 {c['announced_at']}，"
                   f"事后登记 {c['recorded_at']}）")
        share = "" if s.settled_share is None else f"，结算份额 {s.settled_share}"
        path = ""
        if s.representative_path:
            path = f"；代表链路 {'→'.join(s.representative_path)}" + (
                f"（路径积 {s.path_product}，精确额以吸收方程解为准）" if s.path_product else "")
        lines.append(
            f"    · [{s.position_status}] {s.seat_id} / {s.account_id}：{s.position_id} "
            f"（{s.instrument_name} {s.amount_position}）→ {s.terminal_name}（{s.terminal_id}）"
            f" → {s.category_name}（{s.category}）")
        lines.append(
            f"        贡献 {s.contribution} 个单位{share}；成交 {s.filled_at}；入账 {s.posted_at}"
            f"（序 {s.posted_seq}）；凭件 {s.voucher_ref}"
            + (f"；认购号 {s.subscription_no}" if s.subscription_no else "")
            + path + chg)
    lines.append(f"  纳入仓位 {len(rep.included_position_ids)} 笔：{', '.join(rep.included_position_ids)}")
    lines.append(f"  封签 {rep.seal[:20]}…（canonical SHA-256）")
    return "\n".join(lines)


def render_accounts(summaries: list[dict[str, Any]]) -> str:
    lines = [rule("训练资金账户 / 准备金柜余额（账户端）", "-")]
    kind_cn = {"TRAINING": "训练资金账户", "RESERVE": "准备金账户", "BUDGET": "模拟预算池"}
    for a in summaries:
        lines.append(f"  · {a['name']}（{a['account_id']}，{kind_cn.get(a['kind'], a['kind'])}）"
                     f"：余额 {a['balance']} 个单位；分录 {a['entry_count']} 笔")
    return "\n".join(lines)


def render_flows(flows: list[dict[str, Any]], title: str = "学生流水查询") -> str:
    lines = [rule(f"{title}（{len(flows)} 行）", "-")]
    if not flows:
        lines.append("  （无流水）")
        return "\n".join(lines)
    for f in flows:
        direction = "实扣/贷" if f["direction"] == "CREDIT" else "入账/借"
        attr = f"；归属 {f['seat_id']}" if f.get("seat_id") else ""
        stu = f"；学生 {f['student_id']}" if f.get("student_id") else ""
        lines.append(
            f"  {f['posted_at']}  {f['period']}  {f['payment_no']}  {f['account_id']} "
            f"{direction} {f['amount']}{attr}{stu}")
        lines.append(f"      凭件 {f.get('voucher_no', '')}；{f.get('memo', '')}")
    return "\n".join(lines)


def render_payment_summary(pay: Any) -> str:
    lines = [rule(f"缴款单 {pay.payment_no}（{pay.status}）")]
    lines.append(kv("凭件原号", pay.voucher_no or "（未生成）"))
    lines.append(kv("期 / 班", f"{pay.period} / {pay.class_id or '-'}"))
    lines.append(kv("课堂合同", pay.contract_id))
    lines.append(kv("结算方式", pay.scheme + (f"（导致过线席 {pay.causing_seat}）" if pay.causing_seat else "")))
    lines.append(kv("签缴", f"{pay.signed_by}（学生 {pay.student_id or '-'}）"))
    lines.append(kv("创建 / 付讫", f"{pay.created_at} / {pay.paid_at or '-'}"))
    lines.append(kv("压力事实", pay.pressure_fact_id + f"（封签 {pay.voucher_sha[:16]}…）" if pay.voucher_sha else pay.pressure_fact_id))
    lines.append(kv("本期应实补", f"{pay.levy_total} 个单位"))
    lines.append("  归属与实扣分录：")
    for a in pay.allocations:
        lines.append(f"    · {a.seat_id} → {a.account_id}：实扣 {a.amount} 个单位"
                     f"（红类归属 {a.attribution_red}）")
        lines.append(f"        依据：{a.reason}")
    lines.append(f"  台账分录号：{', '.join(pay.entry_ids)}")
    lines.append("  说明：" + pay.message)
    return "\n".join(lines)


def render_recheck(result: dict[str, Any]) -> str:
    head = f"凭件复查 {result.get('query_no')} → {'✓ 通过' if result['ok'] else '✗ 异常'}"
    lines = [rule(head, "-")]
    lines.append(f"  凭证号 {result.get('voucher_no')}；缴款单 {result.get('payment_no')}；"
                 f"期 {result.get('period')}；合同 {result.get('contract_id')}；方式 {result.get('scheme')}")
    lines.append(f"  已付时间 {result.get('paid_at')}；签缴 {result.get('signed_by')}；"
                 f"应缴 {result.get('levy_total')}；借方合计 {result.get('debit_total')}；"
                 f"训练账户实扣合计 {result.get('credit_total')}")
    for p in result.get("problems", []):
        lines.append(f"  ✗ {p}")
    return "\n".join(lines)
