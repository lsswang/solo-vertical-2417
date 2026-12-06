#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""学校准备金柜 / 实际仓位压力源 —— 离线命令行接口。

典型用法（先跑 ``python3 reserve_demo.py`` 生成 out/state_reserve）：

    python3 -m paperfund.reserve_cli pressure \\
        --state out/state_reserve --period 2026Q4 \\
        --mapping data/industry_map_2026Q4_benchmark_reclass.json --line 4
    python3 -m paperfund.reserve_cli accounts --state out/state_reserve
    python3 -m paperfund.reserve_cli flows   --state out/state_reserve --period 2026Q4
    python3 -m paperfund.reserve_cli flows   --state out/state_reserve --student STU-2026-YI
    python3 -m paperfund.reserve_cli recheck --state out/state_reserve --no VCH-PAY-2026Q3-0001
    python3 -m paperfund.reserve_cli recheck --state out/state_reserve --no PAY-2026Q4-0001

也可经主 CLI 转发：``python3 -m paperfund.cli reserve accounts --state ...``。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import present
from .loaders import load_limits, load_mapping
from .platform import Platform
from .reserve import (
    CATEGORY_RED,
    PressureSourceService,
    SchoolReserveCabinet,
)


def _cab(args: argparse.Namespace) -> SchoolReserveCabinet:
    return SchoolReserveCabinet(args.state)


def cmd_pressure(args: argparse.Namespace) -> int:
    cab = _cab(args)
    risk_state = args.risk or str(Path(args.state) / "risk")
    pf = Platform(risk_state)
    mapping = load_mapping(args.mapping)
    line = args.line
    if line is None and args.limits:
        line = load_limits(args.limits).cap_for(args.category)
    svc = PressureSourceService(pf, cab.book)
    rep = svc.compute(
        args.period, mapping, category=args.category, line=line,
        now=args.now, as_of=args.as_of)
    print(present.render_pressure_report(rep))
    print(f"\n压力事实已可封存：fact_id={rep.fact_id}；seal={rep.seal[:24]}…")
    return 0 if rep.triggered or line is None else 0


def cmd_accounts(args: argparse.Namespace) -> int:
    cab = _cab(args)
    print(present.render_accounts(cab.list_accounts()))
    print("\n试算平衡：", cab.trial_balance())
    return 0


def cmd_flows(args: argparse.Namespace) -> int:
    cab = _cab(args)
    flows = cab.list_flows(period=args.period, seat_id=args.seat, account_id=args.account,
                           student_id=args.student, payment_no=args.payment)
    title = "学生流水" + ("（本期 " + args.period + "）" if args.period else "")
    print(present.render_flows(flows, title=title))
    return 0


def cmd_payments(args: argparse.Namespace) -> int:
    cab = _cab(args)
    pays = cab.list_payments()
    if not pays:
        print("（暂无缴款单）")
        return 0
    for p in pays:
        print(f"{p.payment_no}  {p.voucher_no:<24} {p.period}  {p.status:<22} "
              f"{p.scheme:<26} 应缴 {p.levy_total}  {p.paid_at}  {p.signed_by}")
    return 0


def cmd_payment(args: argparse.Namespace) -> int:
    cab = _cab(args)
    pay = cab.get_payment(args.no)
    if pay is None:
        print(f"找不到缴款单 {args.no}", file=sys.stderr)
        return 2
    print(f"缴款单 {pay.payment_no} / 凭件 {pay.voucher_no}  {pay.status}")
    print(f"  期 {pay.period}；合同 {pay.contract_id}；方式 {pay.scheme}；"
          f"导致过线席 {pay.causing_seat or '-'}")
    print(f"  签缴 {pay.signed_by}（学生 {pay.student_id or '-'}，班 {pay.class_id or '-'}）；"
          f"创建 {pay.created_at}；付讫 {pay.paid_at}")
    print(f"  应缴合计 {pay.levy_total}；分录 {pay.entry_ids}；凭件封签 {pay.voucher_sha[:24]}")
    for a in pay.allocations:
        print(f"    归属 {a.seat_id} → {a.account_id}：实扣 {a.amount}（红类归属 {a.attribution_red}）")
        print(f"      依据：{a.reason}")
    print("  说明：" + pay.message)
    return 0


def cmd_recheck(args: argparse.Namespace) -> int:
    cab = _cab(args)
    result = cab.recheck_voucher(args.no)
    print(present.render_recheck(result))
    return 0 if result["ok"] else 2


def cmd_contracts(args: argparse.Namespace) -> int:
    cab = _cab(args)
    for c in cab.list_contracts():
        modes = "、".join(m["scheme"] for m in c.get("modes", []))
        print(f"{c['contract_id']}  {c.get('period')}  {c.get('status'):<9}  压力线 {c.get('line')}  "
              f"方式[{modes}]  {c.get('title', '')}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="paperfund.reserve_cli",
                                description="学校准备金柜 + 实际仓位压力源（离线）")
    p.add_argument("--state", default="out/state_reserve", help="准备金柜状态目录")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("pressure", help="从实际仓位计算当期行业压力来源")
    s.add_argument("--state", default="out/state_reserve")
    s.add_argument("--risk", default=None, help="穿透台 Platform 状态目录（默认 <state>/risk）")
    s.add_argument("--period", required=True)
    s.add_argument("--mapping", required=True)
    s.add_argument("--limits", default=None)
    s.add_argument("--category", default=CATEGORY_RED)
    s.add_argument("--line", default=None)
    s.add_argument("--as-of", default=None)
    s.add_argument("--now", default=None)
    s.set_defaults(func=cmd_pressure)

    s = sub.add_parser("accounts", help="查训练账户/准备金余额")
    s.add_argument("--state", default="out/state_reserve")
    s.set_defaults(func=cmd_accounts)

    s = sub.add_parser("flows", help="按本期/归属/学生查流水")
    s.add_argument("--state", default="out/state_reserve")
    s.add_argument("--period", default=None)
    s.add_argument("--seat", default=None)
    s.add_argument("--account", default=None)
    s.add_argument("--student", default=None)
    s.add_argument("--payment", default=None)
    s.set_defaults(func=cmd_flows)

    s = sub.add_parser("payments", help="列出全部缴款单")
    s.add_argument("--state", default="out/state_reserve")
    s.set_defaults(func=cmd_payments)

    s = sub.add_parser("payment", help="回查一张缴款单")
    s.add_argument("--state", default="out/state_reserve")
    s.add_argument("--no", required=True)
    s.set_defaults(func=cmd_payment)

    s = sub.add_parser("recheck", help="按原号复查旧期凭证")
    s.add_argument("--state", default="out/state_reserve")
    s.add_argument("--no", required=True)
    s.set_defaults(func=cmd_recheck)

    s = sub.add_parser("contracts", help="列出课堂合同")
    s.add_argument("--state", default="out/state_reserve")
    s.set_defaults(func=cmd_contracts)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (KeyError, FileNotFoundError) as e:
        print(f"[错误] {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
