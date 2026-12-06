"""Offline command-line interface for the paper-fund penetration desk.

Examples
--------
python -m paperfund.cli ingest   --state state --package data/reports_2026Q1_ten.json
python -m paperfund.cli accounts --state state --file data/accounts_demo.json
python -m paperfund.cli freeze   --state state --period 2026Q1
python -m paperfund.cli review   --state state --account ACCT_EMPTY --fund A \
    --period 2026Q1 --amount 12 --mapping data/industry_map_2026Q1.json \
    --limits data/limits_red4.json --handoff batch
python -m paperfund.cli order   --state state --no SIM-20260330-0001
python -m paperfund.cli trace   --state state --account ACCT_LOOP --fund W \
    --period 2026Q3 --amount 76
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import present
from .loaders import load_limits, load_mapping, load_package
from .model import APPROVED
from .platform import BatchIncomplete, Platform
from .engine import NecessaryReportMissing


def _platform(args: argparse.Namespace) -> Platform:
    return Platform(args.state)


def cmd_ingest(args: argparse.Namespace) -> int:
    pf = _platform(args)
    pkg = load_package(args.package)
    reps = pf.ingest_package(pkg)
    print(f"已收成分份额表 {len(reps)} 份，期 {pkg['period']}：")
    for r in reps:
        print(f"  - {r.fund_id:<4} {len(r.rows)} 行  doc={r.doc_id}  sha={r.content_sha}")
    return 0


def cmd_accounts(args: argparse.Namespace) -> int:
    pf = _platform(args)
    accs = pf.load_accounts_file(args.file)
    for a in accs:
        print(f"已登记账户 {a.account_id}（{a.name}）直接持仓 {a.direct_holdings}")
    return 0


def cmd_freeze(args: argparse.Namespace) -> int:
    pf = _platform(args)
    expected = args.expected.split(",") if args.expected else None
    try:
        rec = pf.freeze_batch(args.period, expected=expected, now=args.now)
    except BatchIncomplete as e:
        print(f"[冻结失败] {e}")
        print(f"  缺失基金报告：{e.missing}")
        return 2
    print(present.rule(f"整批冻结完成 {rec['batch_id']} @ {rec['frozen_at']}"))
    print(f"  期 {rec['period']}：冻结 {len(rec['report_ids'])} 只基金的最终资产明细")
    for art in rec["artifacts"]:
        r = art["result"]
        terms = "，".join(f"{k}={v}" for k, v in r["terminal_fractions"].items()) or "（无终端落点）"
        print(f"  - {art['fund_id']:<4} 指纹 {r['fingerprint']}  落点: {terms}  未知={r['unattributable']}")
    if rec["closed_groups"]:
        for g in rec["closed_groups"]:
            print(f"  封闭组 {g['group_id']}: {g['member_funds']}")
    return 0


def cmd_issue(args: argparse.Namespace) -> int:
    pf = _platform(args)
    try:
        art = pf.issue_named_report(args.period, args.fund, now=args.now)
    except NecessaryReportMissing as e:
        print(f"[签发失败] {e}")
        print(f"  缺失链：{' → '.join(e.missing_chain)}")
        return 2
    print(present.render_artifact_brief(art))
    print(f"\n签件已落盘：reports/{art.report_id}.json")
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    pf = _platform(args)
    mapping = load_mapping(args.mapping)
    limits = load_limits(args.limits)
    order = pf.submit_subscription(
        account_id=args.account,
        fund_id=args.fund,
        period=args.period,
        amount=args.amount,
        mapping=mapping,
        limits=limits,
        handoff=args.handoff,
        report_id=args.report_id,
        now=args.now,
        request_id=args.request_id or "",
        desk_open=not args.desk_down,
    )
    print(present.render_order(order))
    print(f"\n风险单已存：orders/{order.order_no}.json")
    return 0 if order.status == APPROVED else 3


def cmd_order(args: argparse.Namespace) -> int:
    pf = _platform(args)
    try:
        order = pf.get_order(args.no)
    except KeyError as e:
        print(str(e))
        return 2
    print(present.render_order(order))
    return 0


def cmd_orders(args: argparse.Namespace) -> int:
    pf = _platform(args)
    idx = pf.list_order_index()
    if not idx:
        print("（暂无风险单）")
        return 0
    for i in idx:
        print(f"{i['order_no']}  {i.get('subscription_no',''):<20} {i['status']:<8} {i['code']:<28} "
              f"{i['account_id']} {i['fund_id']} {i['period']} {i['created_at']}")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    pf = _platform(args)
    if args.report_id:
        d = pf.get_report_dict(args.report_id)
        if d is None:
            print(f"找不到签件 {args.report_id}")
            return 2
        print(present.render_result(_result_from_dict(d["result"], args.period, args.fund or d["fund_id"])))
        print(f"\n签件 {d['report_id']} {d['handoff']} 封签 {d['seal']}")
        return 0
    d = pf.get_named_report_dict(args.period, args.fund, "PER_DOC")
    if d is None:
        b = pf.batch_report_dict(args.period, args.fund)
        d = b
    if d is None:
        print(f"期 {args.period} 基金 {args.fund} 无已签发报告（逐件法需先 issue；整批法需先 freeze）")
        return 2
    print(present.render_result(_result_from_dict(d["result"], args.period, args.fund)))
    print(f"\n签件 {d['report_id']} {d['handoff']} 封签 {d['seal']}")
    return 0


def _result_from_dict(r: dict, period: str, fund_id: str):
    from fractions import Fraction
    from .model import ClosedGroupInfo, LookThroughResult

    return LookThroughResult(
        period=r["period"],
        fund_id=r["fund_id"],
        terminal_fractions={k: Fraction(v) for k, v in r["terminal_fractions"].items()},
        terminal_kinds=dict(r["terminal_kinds"]),
        terminal_names=dict(r.get("terminal_names", {})),
        unattributable=Fraction(r["unattributable"]),
        closed_groups=[ClosedGroupInfo.from_dict(g) for g in r.get("closed_groups", [])],
        group_trap={k: Fraction(v) for k, v in r.get("group_trap", {}).items()},
    )


def cmd_batch(args: argparse.Namespace) -> int:
    pf = _platform(args)
    rec = pf.get_batch(args.period)
    if rec is None:
        print(f"期 {args.period} 尚未冻结批次")
        return 2
    print(present.rule(f"批次 {rec['batch_id']}"))
    print(f"冻结时间 {rec['frozen_at']}；期望 {rec['expected']}；实到 {rec['received']}")
    print(f"报告件 {len(rec['report_ids'])}：")
    for rid in rec["report_ids"]:
        print(f"  - {rid}")
    for g in rec["closed_groups"]:
        print(f"封闭组 {g['group_id']}: 成员 {g['member_funds']}")
    return 0


def cmd_trace(args: argparse.Namespace) -> int:
    pf = _platform(args)
    trace = pf.trace_fund(
        account_id=args.account, fund_id=args.fund, period=args.period, amount=args.amount
    )
    print(present.render_trace(trace))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="paperfund.cli", description="纸面基金穿透台（离线）")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--state", default="paperfund_state", help="状态目录（默认 ./paperfund_state）")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("ingest", parents=[common], help="登记/收齐一期成分份额表包")
    s.add_argument("--package", required=True)
    s.set_defaults(func=cmd_ingest)

    s = sub.add_parser("accounts", parents=[common], help="登记账户与直接持仓")
    s.add_argument("--file", required=True)
    s.set_defaults(func=cmd_accounts)

    s = sub.add_parser("freeze", parents=[common], help="整批冻结同季全部基金穿透报告")
    s.add_argument("--period", required=True)
    s.add_argument("--expected", default="", help="逗号分隔的期望基金清单")
    s.add_argument("--now", default=None)
    s.set_defaults(func=cmd_freeze)

    s = sub.add_parser("issue", parents=[common], help="逐件签发一只基金的具名穿透报告")
    s.add_argument("--period", required=True)
    s.add_argument("--fund", required=True)
    s.add_argument("--now", default=None)
    s.set_defaults(func=cmd_issue)

    s = sub.add_parser("review", parents=[common], help="风险席审单：核准行业上限并办认购")
    s.add_argument("--account", required=True)
    s.add_argument("--fund", required=True)
    s.add_argument("--period", required=True)
    s.add_argument("--amount", required=True, help="拟申购金额（元，有理数可写 12 或 1/3）")
    s.add_argument("--mapping", required=True)
    s.add_argument("--limits", required=True)
    s.add_argument("--handoff", choices=["batch", "per_doc", "report_id"], default="batch")
    s.add_argument("--report-id", default=None)
    s.add_argument("--request-id", default="")
    s.add_argument("--now", default=None)
    s.add_argument("--desk-down", action="store_true", help="模拟穿透席停工（逐件法无签件）")
    s.set_defaults(func=cmd_review)

    s = sub.add_parser("order", parents=[common], help="按风险单号/认购号回查")
    s.add_argument("--no", required=True)
    s.set_defaults(func=cmd_order)

    s = sub.add_parser("orders", parents=[common], help="列出全部风险单")
    s.set_defaults(func=cmd_orders)

    s = sub.add_parser("report", parents=[common], help="回查具名穿透报告")
    s.add_argument("--period", default=None)
    s.add_argument("--fund", default=None)
    s.add_argument("--report-id", default=None)
    s.set_defaults(func=cmd_report)

    s = sub.add_parser("batch", parents=[common], help="回查冻结批次")
    s.add_argument("--period", required=True)
    s.set_defaults(func=cmd_batch)

    s = sub.add_parser("trace", parents=[common], help="回查封闭组未知质量传入路径")
    s.add_argument("--account", required=True)
    s.add_argument("--fund", required=True)
    s.add_argument("--period", required=True)
    s.add_argument("--amount", required=True)
    s.set_defaults(func=cmd_trace)
    return p


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] == "reserve":
        # 转发到准备金柜 CLI：python -m paperfund.cli reserve accounts --state ...
        from .reserve_cli import main as reserve_main
        return reserve_main(argv[1:])
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (KeyError, FileNotFoundError) as e:
        print(f"[错误] {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
