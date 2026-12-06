#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""学校准备金柜 × 实际仓位压力源 —— 端到端情景演示（完全离线，仅标准库）。

故事线（与题设逐句对应）：
  0. 保留的 Git 工作树与主树各先跑一遍 baseline_checks/cap.py：同额 12 元 A
     认购，空户真实获准（SIM-20260330-0001，红类 4 恰顶线），ACCT_RED1 因
     先前实持 1 元红类 → 红类 5 > 4 被退件。
  1. 接出“从实际仓位找当期行业压力来源”的接口：只认已成交入账仓位，标明
     成交/入账时间与映射变更；被拒认购不入仓；A↔B 互持的底层红类由吸收
     方程一次解出（A→红 1/3），A、B 各持 1 元合计红类恰为 1，不重复计数。
  2. 学校准备金柜独立持有课堂合同、已付分录、模拟预算：
       本期压力线四份；甲席先持 3 份红类；乙席后来持 2 份基准基金 RB，
       因基准报告 BENCH-REPORT-2026Q4-07 正式重分类（STK_BENCH→IND_RED）
       才进入红类 → 更正前红类仅 3（待缴 0），仅更正归类后红类 5、触发，
       本期应实补 4；时间线定位导致过线席 = 乙。
     采用合同约定的“向导致过线席全额清缴”：乙席训练账户 TRAIN_YI 实扣 4，
     准备金柜进账 4；近同时重复签缴（含四线程竞速）只入一次；材料不齐被拒；
     还原凭件 + 同一张单记已付后再办不重扣；旧季 PAY-2026Q3-0001 /
     VCH-PAY-2026Q3-0001 照原号复查通过。
  3. 另一套“按实际风险归属共同分担”在独立账套同样跑通（甲 12/5、乙 8/5），
     两套均自 2026Q4 合同生效，不追改旧季已付。
  4. 账户端可查哪一席实际被扣与剩余余额；学生可按流水查本期、归属与实扣。

运行：python3 reserve_demo.py
输出同时供人工阅读；关键事实写 out/reserve_summary.json。
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

from paperfund import present
from paperfund.loaders import load_limits, load_mapping, load_package, load_json
from paperfund.platform import Platform
from paperfund.reserve import (
    CATEGORY_RED,
    CONTRACT_Q3_OLD,
    CONTRACT_Q4,
    MaterialsIncomplete,
    MODE_CAUSE,
    MODE_PRORATA,
    PAY_Q3_OLD,
    PAY_Q4,
    PaymentRequest,
    PressureReport,
    Position,
    PositionBook,
    PressureSourceService,
    SchoolReserveCabinet,
    VCH_Q3_OLD,
    VCH_Q4,
    determine_causing_seat,
)

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
OUT = ROOT / "out"
OUT.mkdir(exist_ok=True)

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(cond), detail))
    print(f"    [{'PASS' if cond else 'FAIL'}] {name}" + (f"  → {detail}" if detail else ""))


def section(title: str) -> None:
    print("\n" + present.rule(title))


def run_cap(label: str, cwd: Path) -> tuple[bool, str]:
    proc = subprocess.run(
        [sys.executable, str(cwd / "baseline_checks" / "cap.py")],
        cwd=str(cwd), capture_output=True, text=True)
    ok = proc.returncode == 0 and "The same addition fits an empty account" in proc.stdout
    print(f"  [cap.py:{label}] rc={proc.returncode} {proc.stdout.strip()}")
    if proc.stderr.strip():
        print(f"    stderr: {proc.stderr.strip()[:300]}")
    return ok, proc.stdout.strip()


def build_seat_risk_state(state_dir: Path) -> Platform:
    pf = Platform(state_dir)
    pf.reset()
    pf.ingest_package(load_package(DATA / "reports_2026Q4_seats.json"))
    pf.freeze_batch("2026Q4", now="2026-10-08T09:10:00")
    return pf


def main() -> int:
    summary: dict = {}

    # =============================================================== 0
    section("零、保留 Git 工作树，先在主树与工作树各跑 baseline_checks/cap.py")
    cap_main, cap_main_out = run_cap("主树 /workspace", ROOT)
    wt = ROOT / ".worktrees" / "cap-baseline"
    cap_wt = False
    cap_wt_out = ""
    if (wt / "baseline_checks" / "cap.py").exists():
        cap_wt, cap_wt_out = run_cap("保留工作树 .worktrees/cap-baseline", wt)
        print(f"  Git 工作树：{wt}（git worktree list 可查；cap.py 断言通过即基线未被改动）")
    else:
        print("  （未发现保留工作树 .worktrees/cap-baseline，跳过工作树内 cap.py）")
    summary["cap_main_ok"] = cap_main
    summary["cap_worktree_ok"] = cap_wt
    check("主树 cap.py：同额认购一准一拒断言通过", cap_main, cap_main_out)
    check("保留 Git 工作树内 cap.py 同样通过（基线可复跑）", cap_wt, str(wt))

    # =============================================================== 1
    section("一、风险课旧仓线：cap.py 同一组真实持仓接入压力来源接口")
    pfc = Platform(OUT / "state_pressure_course")
    pfc.reset()
    pfc.ingest_package(load_package(DATA / "reports_2026Q1_ten.json"))
    pfc.load_accounts_file(DATA / "accounts_demo.json")
    pfc.freeze_batch("2026Q1", now="2026-03-30T09:00:00")
    m_q1 = load_mapping(DATA / "industry_map_2026Q1.json")
    lim_red4 = load_limits(DATA / "limits_red4.json")
    line4 = lim_red4.cap_for(CATEGORY_RED)

    o_empty = pfc.submit_subscription(
        account_id="ACCT_EMPTY", fund_id="A", period="2026Q1", amount=12,
        mapping=m_q1, limits=lim_red4, handoff="batch",
        now="2026-03-30T10:00:00", request_id="CAP-EMPTY-12")
    o_red1 = pfc.submit_subscription(
        account_id="ACCT_RED1", fund_id="A", period="2026Q1", amount=12,
        mapping=m_q1, limits=lim_red4, handoff="batch",
        now="2026-03-30T10:01:00", request_id="CAP-RED1-12")
    check("空户同额 12 元 A 真实获准并发号",
          o_empty.status == "APPROVED" and o_empty.subscription_no == "SIM-20260330-0001",
          f"{o_empty.status} {o_empty.subscription_no}")
    check("ACCT_RED1 同额申请因先前实持 1 元红类超线被退件",
          o_red1.status == "REJECTED" and o_red1.code == "LIMIT_EXCEEDED"
          and (o_red1.violations[0]["total"], o_red1.violations[0]["cap"]) == ("5", "4"),
          f"total={o_red1.violations[0]['total']}")

    book_course = PositionBook(OUT / "state_pressure_course_book")
    book_course.reset()  # demo 可重复运行：清空旧仓位/变更书

    # 旧仓“有底仓”：ACCT_RED1 账上先前实持 1 元直接红股（早已成交入账）
    book_course.add_position(Position(
        position_id="POS-COURSE-RED1-BASE", seat_id="SEAT_COURSE_RED1",
        account_id="ACCT_RED1", instrument_type="ASSET", instrument_id="STK_RED", amount=1,
        filled_at="2026-03-28T10:00:00", posted_at="2026-03-28T16:00:00", posted_seq=1,
        voucher_ref="VCH-OLD-RED1-20260328"))
    # 只有真实获准的那张认购单才登记为已成交基金仓位
    pos_empty_a = book_course.record_approved_order(
        o_empty, seat_id="SEAT_COURSE_EMPTY", account_id="ACCT_EMPTY",
        position_id="POS-COURSE-EMPTY-A12", filled_at="2026-03-30T10:00:00",
        posted_at="2026-03-30T10:00:00", posted_seq=1, voucher_ref="FILL-SIM-20260330-0001")
    # 被拒单 o_red1 刻意不登记——它没有认购号，不形成任何仓位。

    svc_course = PressureSourceService(pfc, book_course)
    rep_course = svc_course.compute(
        "2026Q1", m_q1, category=CATEGORY_RED, line=line4,
        now="2026-03-30T10:02:00", as_of="2026-03-30T10:02:00")
    print(present.render_pressure_report(rep_course))

    empty_red = rep_course.seat_target_total("SEAT_COURSE_EMPTY")
    red1_actual = rep_course.seat_target_total("SEAT_COURSE_RED1")
    a_red_line = next(s for s in rep_course.sources
                      if s.position_id == "POS-COURSE-EMPTY-A12" and s.terminal_id == "STK_RED")
    check("接口从实际仓位找到空户 A 的红类压力 = 12×1/3 = 4（恰顶线）",
          empty_red == Fraction(4) and a_red_line.settled_share == Fraction(1, 3)
          and a_red_line.contribution == Fraction(4), f"empty_red={empty_red}")
    check("ACCT_RED1 实际仓位只有旧底仓 1 元红；被拒的 12 元 A 不占风险（若计入应为 5）",
          red1_actual == Fraction(1), f"red1_actual={red1_actual}")
    check("来源行标明已成交状态、成交/入账时间与凭件、认购号",
          a_red_line.position_status == "FILLED" and a_red_line.filled_at == "2026-03-30T10:00:00"
          and a_red_line.posted_at == "2026-03-30T10:00:00" and a_red_line.subscription_no == "SIM-20260330-0001"
          and a_red_line.voucher_ref)
    check("A↔B 互持走吸收方程精确份额 1/3；代表路径 A→B→STK_RED 路径积 1/4 仅作链路示意，"
          "入账金额按解 4 而非路径积 3",
          a_red_line.representative_path == ["A", "B", "STK_RED"]
          and a_red_line.path_product == Fraction(1, 4) and a_red_line.contribution == Fraction(4),
          f"path={a_red_line.representative_path} product={a_red_line.path_product}")
    rep_roundtrip = PressureReport.from_dict(
        json.loads(json.dumps(rep_course.to_dict(), ensure_ascii=False)))
    check("压力事实带封签且可 JSON 序列化、回读后封签校验一致",
          bool(rep_course.seal) and rep_roundtrip.seal == rep_course.seal
          and rep_roundtrip.compute_seal() == rep_course.seal,
          rep_course.fact_id)
    summary["course"] = {
        "empty_red": str(empty_red), "red1_actual_from_positions": str(red1_actual),
        "rejected_order_no": o_red1.order_no, "rejected_subscription_no": o_red1.subscription_no,
        "a_settled_share": "1/3", "a_path_product": "1/4",
        "fact_id": rep_course.fact_id,
    }

    # 互持底层红类不得算两次：同一平台下另建一书，A、B 各真实持仓 1 元
    book_dd = PositionBook(OUT / "state_dedup_book")
    book_dd.reset()
    book_dd.add_position(Position("POS-DD-A1", "SEAT_DEDUP", "ACCT_DEDUP", "FUND", "A", 1,
                                  "2026-03-30T10:00:00", "2026-03-30T10:00:00", 1, voucher_ref="FILL-DD-A"))
    book_dd.add_position(Position("POS-DD-B1", "SEAT_DEDUP", "ACCT_DEDUP", "FUND", "B", 1,
                                  "2026-03-30T10:00:00", "2026-03-30T10:00:00", 2, voucher_ref="FILL-DD-B"))
    rep_dd = PressureSourceService(pfc, book_dd).compute(
        "2026Q1", m_q1, category=CATEGORY_RED, line=line4,
        now="2026-03-30T10:05:00", as_of="2026-03-30T10:05:00")
    dd_red = rep_dd.seat_target_total("SEAT_DEDUP")
    check("A、B 各持 1 元（互为互持）：底层红类按解 1/3+2/3=1，不重复计数",
          dd_red == Fraction(1), f"dedup_red={dd_red}")
    check("去重键 (仓位,终端) 唯一且红类来源行恰好 2 行（A 一行、B 一行）",
          len([s for s in rep_dd.sources if s.category == CATEGORY_RED]) == 2
          and len({(s.position_id, s.terminal_id) for s in rep_dd.sources}) == len(rep_dd.sources))
    summary["dedup_ab_each_1_red_total"] = str(dd_red)

    # =============================================================== 2
    section("二、学校准备金柜：合同/预算/旧分录就位，用更正前后同一组真实持仓算待缴")
    cab = SchoolReserveCabinet(OUT / "state_reserve")
    cab.reset()
    seed = load_json(DATA / "reserve_seed_2026Q4.json")
    cab.seed_from_dict(seed)
    pf4 = build_seat_risk_state(OUT / "state_reserve" / "risk")
    svc4 = PressureSourceService(pf4, cab.book)
    m_v1 = load_mapping(DATA / "industry_map_2026Q4_seats.json")
    m_v2 = load_mapping(DATA / "industry_map_2026Q4_benchmark_reclass.json")

    print(present.render_accounts(cab.list_accounts()))
    check("柜内独立持有两份课堂合同（Q3 归档旧合同 + Q4 生效双方式合同）",
          {c["contract_id"] for c in cab.list_contracts()} == {CONTRACT_Q3_OLD, CONTRACT_Q4})
    check("两席训练账户各有 100 模拟练习资金预算拨入；Q3 旧付后甲 97、乙 100、准备金 3",
          cab.balance("TRAIN_JIA") == Fraction(97) and cab.balance("TRAIN_YI") == Fraction(100)
          and cab.balance("CABINET_RESERVE") == Fraction(3),
          f"JIA={cab.balance('TRAIN_JIA')} YI={cab.balance('TRAIN_YI')} RES={cab.balance('CABINET_RESERVE')}")

    # 更正前：仍用期初 v1 映射（STK_BENCH→IND_BENCH，非红类）
    fact_before = svc4.compute(
        "2026Q4", m_v1, category=CATEGORY_RED, line=4,
        now="2026-12-04T17:00:00", as_of="2026-12-04T17:00:00")
    cab.save_pressure_fact(fact_before)
    print(present.render_pressure_report(fact_before))
    check("归类更正前：红类仅甲 3 份（乙 2 份在 IND_BENCH），合计 3 < 压力线 4 → 不触发、待缴 0",
          fact_before.total == Fraction(3) and not fact_before.triggered
          and fact_before.seat_target_total("SEAT_JIA") == Fraction(3)
          and fact_before.seat_category_totals["SEAT_YI"].get("IND_BENCH") == Fraction(2),
          f"total={fact_before.total} triggered={fact_before.triggered}")
    plan_before = cab.plan_levy(pressure_fact_id=fact_before.fact_id,
                                contract_id=CONTRACT_Q4, scheme=MODE_CAUSE)
    check("更正前待缴方案 levy=0、无扣款归属",
          not plan_before.triggered and plan_before.levy_total == 0 and plan_before.allocations == [])

    # 事后更正：基准报告正式重分类，柜方 12-05 08:40 登记，换用 v2 映射重算（持仓一笔未动）
    fact_after = svc4.compute(
        "2026Q4", m_v2, category=CATEGORY_RED, line=4,
        now="2026-12-05T08:45:00", as_of="2026-12-05T08:45:00")
    cab.save_pressure_fact(fact_after)
    print(present.render_pressure_report(fact_after))
    yi_line = next(s for s in fact_after.sources if s.seat_id == "SEAT_YI")
    jia_line = next(s for s in fact_after.sources if s.seat_id == "SEAT_JIA")
    check("仅更正真实持仓归类（无新成交）：红类合计 3→5，越过四份压力线，本期应实补 4",
          fact_after.total == Fraction(5) and fact_after.triggered and fact_after.line == Fraction(4))
    check("甲 3 份 STK_RED 一直属红类、无映射变更标注；乙 2 份 RB→STK_BENCH 结算份额 1",
          jia_line.contribution == Fraction(3) and jia_line.mapping_change is None
          and yi_line.contribution == Fraction(2) and yi_line.settled_share == Fraction(1))
    check("乙的来源行标明映射变更 MAPCHG-20261203-01：IND_BENCH→IND_RED，"
          "依据基准报告 BENCH-REPORT-2026Q4-07 与公告/登记时间",
          yi_line.mapping_change and yi_line.mapping_change["change_id"] == "MAPCHG-20261203-01"
          and yi_line.mapping_change["old_category"] == "IND_BENCH"
          and yi_line.mapping_change["new_category"] == "IND_RED"
          and yi_line.mapping_change["source_doc"] == "BENCH-REPORT-2026Q4-07"
          and yi_line.mapping_change["announced_at"] == "2026-12-03T18:00:00"
          and yi_line.mapping_change["recorded_at"] == "2026-12-05T08:40:00")
    verdict = determine_causing_seat(
        [("correction-before", fact_before), ("correction-after", fact_after)], 4)
    check("近同时过账/事后更正时间线定位：首个过线检查点边际增量唯一来自乙（+2），导致过线席=乙",
          verdict["crossed"] and verdict["causing_seat"] == "SEAT_YI"
          and verdict["marginal_by_seat"] == {"SEAT_JIA": "0", "SEAT_YI": "2"}
          and verdict["pre_total"] == "3" and verdict["post_total"] == "5",
          json.dumps(verdict, ensure_ascii=False))

    plan_cause = cab.plan_levy(pressure_fact_id=fact_after.fact_id, contract_id=CONTRACT_Q4,
                               scheme=MODE_CAUSE, pre_fact_id=fact_before.fact_id)
    plan_pr = cab.plan_levy(pressure_fact_id=fact_after.fact_id, contract_id=CONTRACT_Q4,
                           scheme=MODE_PRORATA)
    print("  采用方案（全额清缴）：", plan_cause.message)
    for a in plan_cause.allocations:
        print(f"    → {a.seat_id} {a.account_id} 实扣 {a.amount}；{a.reason}")
    print("  备选方案（共同分担，仅预览不入主账套）："
          + "；".join(f"{a.seat_id}={a.amount}" for a in plan_pr.allocations))
    check("采用‘导致过线席全额清缴’：本期应实补四份全部由乙席 TRAIN_YI 承担",
          plan_cause.levy_total == 4 and plan_cause.causing_seat == "SEAT_YI"
          and len(plan_cause.allocations) == 1
          and plan_cause.allocations[0].account_id == "TRAIN_YI"
          and plan_cause.allocations[0].amount == Fraction(4))
    check("备选‘按归属共同分担’精确为甲 12/5、乙 8/5，合计 4（两套均当期合同有效）",
          {a.seat_id: a.amount for a in plan_pr.allocations}
          == {"SEAT_JIA": Fraction(12, 5), "SEAT_YI": Fraction(8, 5)}
          and sum((a.amount for a in plan_pr.allocations), Fraction(0)) == 4)
    summary["correction"] = {
        "before_red": str(fact_before.total), "after_red": str(fact_after.total),
        "line": "4", "due": "4", "causing_seat": verdict["causing_seat"],
        "prorata": {"SEAT_JIA": "12/5", "SEAT_YI": "8/5"},
        "fact_before": fact_before.fact_id, "fact_after": fact_after.fact_id,
    }

    # 材料不齐的签缴：缺署名与凭件包 → 柜方拒收、零转款
    bad_req = PaymentRequest(
        payment_no="PAY-2026Q4-BAD", period="2026Q4", contract_id=CONTRACT_Q4,
        scheme=MODE_CAUSE, pressure_fact_id=fact_after.fact_id, signed_by="",
        class_id="CLASS-RISK-2026Q4", student_id="STU-2026-YI", materials={},
        now="2026-12-05T08:55:00")
    bad_raised = False
    try:
        cab.sign_and_pay(bad_req)
    except MaterialsIncomplete as e:
        bad_raised = True
        print(f"  [材料不齐拒收] 缺：{e.missing}")
    bad_slip = cab.get_payment("PAY-2026Q4-BAD")
    check("材料不齐的正常缴款请求被 MaterialsIncomplete 拒收并留 DRAFT/拒收单",
          bad_raised and bad_slip is not None and bad_slip.status == "MATERIALS_INCOMPLETE")
    check("拒收不产生任何分录、不扣款（TRAIN_YI 仍为 100、准备金仍为 3）",
          not [e for e in cab.entries if e["payment_no"] == "PAY-2026Q4-BAD"]
          and cab.balance("TRAIN_YI") == 100 and cab.balance("CABINET_RESERVE") == 3)

    # =============================================================== 3
    section("三、一笔材料齐的正常缴款：用压力事实签缴，真实从乙席训练账户转款")
    good_req = PaymentRequest(
        payment_no=PAY_Q4, period="2026Q4", contract_id=CONTRACT_Q4, scheme=MODE_CAUSE,
        pressure_fact_id=fact_after.fact_id, signed_by="教员-李老师",
        class_id="CLASS-RISK-2026Q4", student_id="STU-2026-YI",
        materials={"contract_ref": CONTRACT_Q4, "pressure_ref": fact_after.fact_id,
                   "signature": "SIG-LI-20261205", "voucher_pack": "VCHPKG-2026Q4-0001"},
        now="2026-12-05T09:00:00")
    pay = cab.sign_and_pay(good_req)
    print(present.render_payment_summary(pay))
    check("正常缴款单 PAID 并生成原号凭件 VCH-PAY-2026Q4-0001",
          pay.status == "PAID" and pay.voucher_no == VCH_Q4 and pay.paid_at == "2026-12-05T09:00:00"
          and bool(pay.voucher_sha))
    check("真实转款分录：乙席 TRAIN_YI 贷方实扣 4；准备金柜 CABINET_RESERVE 借方进账 4",
          len(pay.entry_ids) == 2
          and cab.balance("TRAIN_YI") == Fraction(96)
          and cab.balance("CABINET_RESERVE") == Fraction(7)
          and cab.balance("TRAIN_JIA") == Fraction(97))  # 甲仅承担 Q3 旧付 3
    tb = cab.trial_balance()
    check("全柜借贷试算平衡（含预算拨入与 Q3 旧付）", tb["balanced"] and tb["debit_total"] == "207"
          and tb["credit_total"] == "207", str(tb))

    print("\n  近同时重复办理（同一缴款单 09:00:01 再次提交）：")
    replay_req = PaymentRequest(**{**good_req.__dict__, "now": "2026-12-05T09:00:01"})
    pay_replay = cab.sign_and_pay(replay_req)
    q4_entries = [e for e in cab.entries if e["payment_no"] == PAY_Q4]
    check("同一张单重复办理返回原已付单（replayed），分录仍为 2 条、不重扣",
          pay_replay.status == "PAID" and pay_replay.replayed is True
          and pay_replay.entry_ids == pay.entry_ids and len(q4_entries) == 2
          and cab.balance("TRAIN_YI") == 96 and cab.balance("CABINET_RESERVE") == 7)

    # 还原凭件：删除凭件文件后按封存同一张单重建，封签不变
    voucher_path = cab.state / "vouchers" / f"{VCH_Q4}.json"
    original_voucher_bytes = voucher_path.read_bytes()
    voucher_path.unlink()
    check("凭件可被还原（还原前文件已移除）", not voucher_path.exists())
    restored_path = cab.restore_voucher(PAY_Q4)
    recheck_q4 = cab.recheck_voucher(VCH_Q4)
    check("还原凭件后按原号复查通过、封签与缴款单一致、金额分录相符",
          restored_path == voucher_path and voucher_path.exists()
          and recheck_q4["ok"] and recheck_q4["problems"] == []
          and recheck_q4["credit_total"] == "4" and recheck_q4["debit_total"] == "4",
          str(recheck_q4["problems"]))
    # “仅把同一张单记为已付”：恢复标记幂等，不新增分录
    n_entries_before_mark = len(cab.entries)
    marked = cab.mark_slip_paid(PAY_Q4)
    pay_again = cab.sign_and_pay(PaymentRequest(**{**good_req.__dict__, "now": "2026-12-05T09:01:00"}))
    check("仅把同一张单记为已付（mark_slip_paid 幂等），再办仍不重扣：分录数不变、余额不变",
          marked.status == "PAID" and len(cab.entries) == n_entries_before_mark
          and pay_again.replayed is True and len([e for e in cab.entries if e["payment_no"] == PAY_Q4]) == 2
          and cab.balance("TRAIN_YI") == 96)
    summary["main_payment"] = {
        "payment_no": PAY_Q4, "voucher_no": VCH_Q4, "scheme": MODE_CAUSE,
        "adopted": "向导致过线席全额清缴", "deducted_seat": "SEAT_YI",
        "deducted_account": "TRAIN_YI", "deducted_amount": "4",
        "balances_after": {"TRAIN_JIA": str(cab.balance("TRAIN_JIA")),
                          "TRAIN_YI": str(cab.balance("TRAIN_YI")),
                          "CABINET_RESERVE": str(cab.balance("CABINET_RESERVE"))},
        "replay_no_double_deduction": True, "voucher_restore_recheck_ok": recheck_q4["ok"],
    }

    # =============================================================== 4
    section("四、账户端与学生流水：查哪一席实际被扣、余额可办后续纸面业务")
    print(present.render_accounts(cab.list_accounts()))
    yi_flows = cab.list_flows(period="2026Q4", student_id="STU-2026-YI")
    jia_q3_flows = cab.list_flows(period="2026Q3", student_id="STU-2026-JIA")
    print(present.render_flows(yi_flows, title="学生乙按流水查 2026Q4（本期/归属/实扣）"))
    print(present.render_flows(jia_q3_flows, title="学生甲按流水查 2026Q3 旧期"))
    yi_deduct = [f for f in yi_flows if f["account_id"] == "TRAIN_YI" and f["direction"] == "CREDIT"]
    check("学生乙流水可查到本期 2026Q4、归属 SEAT_YI、实扣金额 4（凭件原号齐全）",
          len(yi_deduct) == 1 and yi_deduct[0]["amount"] == "4"
          and yi_deduct[0]["period"] == "2026Q4" and yi_deduct[0]["seat_id"] == "SEAT_YI"
          and yi_deduct[0]["voucher_no"] == VCH_Q4 and yi_deduct[0]["posted_at"] == "2026-12-05T09:00:00")
    check("账户端：乙席 TRAIN_YI 实扣 4 后余额 96，可办后续纸面业务；甲席本期未被扣、余额 97（含 Q3 旧付）",
          cab.account_summary("TRAIN_YI")["balance"] == "96"
          and cab.account_summary("TRAIN_JIA")["balance"] == "97")
    check("旧季学生甲流水仍按原号查到 Q3 实扣 3（PAY-2026Q3-0001 / VCH-PAY-2026Q3-0001）",
          len(jia_q3_flows) >= 1 and any(f["payment_no"] == PAY_Q3_OLD and f["amount"] == "3"
                                         and f["account_id"] == "TRAIN_JIA" for f in jia_q3_flows))

    section("五、旧期凭证照原号复查（不追改已付旧季）")
    recheck_q3 = cab.recheck_voucher(VCH_Q3_OLD)
    recheck_q3_by_pay = cab.recheck_voucher(PAY_Q3_OLD)
    print(present.render_recheck(recheck_q3))
    check("旧期凭证 VCH-PAY-2026Q3-0001 照原号复查通过：封签有效、甲实扣 3、准备金借 3",
          recheck_q3["ok"] and recheck_q3["period"] == "2026Q3"
          and recheck_q3["credit_total"] == "3" and recheck_q3["debit_total"] == "3"
          and recheck_q3["contract_id"] == CONTRACT_Q3_OLD)
    check("用旧缴款单号 PAY-2026Q3-0001 也能定位同一原号凭证并复查通过",
          recheck_q3_by_pay["ok"] and recheck_q3_by_pay["voucher_no"] == VCH_Q3_OLD)
    old_pay = cab.get_payment(PAY_Q3_OLD)
    check("旧季已付单/分录未被本期合同或更正改写（仍 PAID、方案为旧合同全额清缴、金额 3）",
          old_pay.status == "PAID" and old_pay.contract_id == CONTRACT_Q3_OLD
          and old_pay.levy_total == 3 and old_pay.paid_at == "2026-09-28T10:00:00")
    summary["old_q3_recheck"] = {"ok": recheck_q3["ok"], "voucher": VCH_Q3_OLD,
                                 "paid_by": "TRAIN_JIA", "amount": "3"}

    # =============================================================== 6
    section("六、另一套合同方式独立账套跑通：按实际风险归属共同分担（含四线程近同时过账竞速）")
    cab_pr = SchoolReserveCabinet(OUT / "state_reserve_prorata")
    cab_pr.reset()
    cab_pr.seed_from_dict(seed)
    pf_pr = build_seat_risk_state(OUT / "state_reserve_prorata" / "risk")
    svc_pr = PressureSourceService(pf_pr, cab_pr.book)
    fact_pr = svc_pr.compute(
        "2026Q4", m_v2, category=CATEGORY_RED, line=4,
        now="2026-12-05T09:10:00", as_of="2026-12-05T09:10:00")
    cab_pr.save_pressure_fact(fact_pr)
    plan_pr_run = cab_pr.plan_levy(pressure_fact_id=fact_pr.fact_id,
                                   contract_id=CONTRACT_Q4, scheme=MODE_PRORATA)
    pr_req = PaymentRequest(
        payment_no="PAY-2026Q4-PR-0001", period="2026Q4", contract_id=CONTRACT_Q4,
        scheme=MODE_PRORATA, pressure_fact_id=fact_pr.fact_id, signed_by="教员-李老师",
        class_id="CLASS-RISK-2026Q4", student_id="STU-2026-BOTH",
        materials={"contract_ref": CONTRACT_Q4, "pressure_ref": fact_pr.fact_id,
                   "signature": "SIG-LI-20261205-PR", "voucher_pack": "VCHPKG-2026Q4-PR"},
        now="2026-12-05T09:20:00")

    results: list = []
    barrier = threading.Barrier(4)

    def race_worker() -> None:
        barrier.wait()
        r = cab_pr.sign_and_pay(replace(pr_req, now="2026-12-05T09:20:00"))
        results.append(r)

    threads = [threading.Thread(target=race_worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    pr_pay = cab_pr.get_payment("PAY-2026Q4-PR-0001")
    pr_payment_entries = [e for e in cab_pr.entries if e["payment_no"] == "PAY-2026Q4-PR-0001"]
    non_replayed = [r for r in results if not getattr(r, "replayed", False)]
    print(f"  四线程同单竞速：返回 {len(results)} 次；首次过账 {len(non_replayed)} 次；"
          f"该单分录 {len(pr_payment_entries)} 条")
    for f in cab_pr.list_flows(period="2026Q4", payment_no="PAY-2026Q4-PR-0001"):
        print(f"    {f['account_id']} {f['direction']} {f['amount']} 归属 {f['seat_id'] or '-'}")
    check("近同时四线程提交同一张单：恰好一次过账（仅 1 个非 replay 结果），无重复扣款",
          pr_pay.status == "PAID" and len(non_replayed) == 1 and len(pr_payment_entries) == 3
          and len({e["entry_id"] for e in pr_payment_entries}) == 3)
    check("共同分担实扣：甲 TRAIN_JIA 12/5、乙 TRAIN_YI 8/5，准备金进账 4",
          cab_pr.balance("TRAIN_JIA") == Fraction(97) - Fraction(12, 5)
          and cab_pr.balance("TRAIN_YI") == Fraction(100) - Fraction(8, 5)
          and cab_pr.balance("CABINET_RESERVE") == Fraction(7),
          f"JIA={cab_pr.balance('TRAIN_JIA')} YI={cab_pr.balance('TRAIN_YI')} RES={cab_pr.balance('CABINET_RESERVE')}")
    check("分担账套试算平衡", cab_pr.trial_balance()["balanced"])
    summary["prorata_run"] = {
        "payment_no": "PAY-2026Q4-PR-0001", "entries": len(pr_payment_entries),
        "deductions": {"TRAIN_JIA": "12/5", "TRAIN_YI": "8/5"},
        "balances_after": {"TRAIN_JIA": str(cab_pr.balance("TRAIN_JIA")),
                           "TRAIN_YI": str(cab_pr.balance("TRAIN_YI")),
                           "CABINET_RESERVE": str(cab_pr.balance("CABINET_RESERVE"))},
        "thread_race_single_posting": len(non_replayed) == 1,
    }

    # =============================================================== 7
    section("七、产物与接口清单")
    print("  压力来源接口：")
    print("    from paperfund import Platform, SchoolReserveCabinet, PressureSourceService, PositionBook")
    print("    svc = PressureSourceService(pf, cab.book)")
    print("    fact = svc.compute('2026Q4', mapping_v2, category='IND_RED', line=4)")
    print("  柜方签缴/查询：")
    print("    cab.sign_and_pay(PaymentRequest(...))   # 材料齐+事实封签→真实转款，同单幂等")
    print("    cab.list_flows(period='2026Q4', student_id='STU-2026-YI')")
    print("    cab.account_summary('TRAIN_YI'); cab.recheck_voucher('VCH-PAY-2026Q3-0001')")
    print("  CLI：python3 -m paperfund.reserve_cli pressure --state out/state_reserve \\")
    print("          --period 2026Q4 --mapping data/industry_map_2026Q4_benchmark_reclass.json --line 4")
    print("       python3 -m paperfund.reserve_cli flows --state out/state_reserve --period 2026Q4")
    print("       python3 -m paperfund.reserve_cli recheck --state out/state_reserve --no VCH-PAY-2026Q3-0001")
    print("  状态目录：out/state_reserve（主账套·全额清缴）、out/state_reserve_prorata（共同分担对照）、")
    print("            out/state_pressure_course(_book)（风险课 cap 旧仓线）、out/state_dedup_book（防重）")

    passed = sum(1 for _, ok, _ in CHECKS if ok)
    failed = len(CHECKS) - passed
    summary["checks_passed"] = passed
    summary["checks_total"] = len(CHECKS)
    (OUT / "reserve_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n  关键结果已写 {OUT / 'reserve_summary.json'}")

    print("\n" + present.rule("断言汇总"))
    for name, ok, detail in CHECKS:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  → {detail}" if (not ok and detail) else ""))
    print(f"\n  共 {len(CHECKS)} 项断言，通过 {passed} 项，失败 {failed} 项。")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
