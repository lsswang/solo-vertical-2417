#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""纸面基金穿透台 —— 端到端情景演示（完全离线，仅标准库）。

覆盖题设全部情节：
  1. A/B 互持有理数求解：1 元 A 的红股落点 = 1/3；
  2. 十只基金季报（仅 A↔B 共持），整批法事前冻结全部组合；
  3. 空户认购 12 元 A、红类上限 4 → 红类恰为 4，准入并签发模拟认购号；
  4. 原报告下本户再添 1 元直接红股 → 红类 5 > 4，退件且定位 STK_RED；
  5. 整批法 vs 逐件法时间线：第一天只问 A；停工时问从未办理的 C——
     整批法凭先前冻结的 C 件审单；逐件法 C 无签件即等恢复；恢复后两路结果指纹相同；
  6. 新季 B 全投红股 → 12 元 A 红类增为 6 → 退件；旧 Q1 风险单/报告字节不变；
     行业重新分类不改写原基金报告与旧单；
  7. 三节点互持 X-Y-Z + 纯内部封闭组 P-Q：76 元 W 有 19 元未知质量沿
     W→P(1/4) 传入封闭组，回查完整路径；
  8. 区分“未收齐季报”（Q4 缺 PC，REPORTS_INCOMPLETE）与
     “齐件后查明封闭循环”（Q3，CLOSED_LOOP_UNATTRIBUTABLE）；补收后可结算。

运行：python3 demo.py
"""
from __future__ import annotations

import hashlib
import json
import sys
from fractions import Fraction
from pathlib import Path

from paperfund import present
from paperfund.engine import NecessaryReportMissing
from paperfund.loaders import load_limits, load_mapping, load_package
from paperfund.model import ConstituentRow, QuarterReport
from paperfund.platform import BatchIncomplete, Platform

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


def load_fixture_platform(dirname: str) -> Platform:
    pf = Platform(OUT / dirname)
    pf.reset()
    for fname in [
        "reports_2026Q1_ten.json",
        "reports_2026Q2_change.json",
        "reports_2026Q3_loop.json",
        "reports_2026Q4_partial.json",
    ]:
        pf.ingest_package(load_package(DATA / fname))
    pf.load_accounts_file(DATA / "accounts_demo.json")
    return pf


def main() -> int:
    m_q1 = load_mapping(DATA / "industry_map_2026Q1.json")
    m_q2 = load_mapping(DATA / "industry_map_2026Q2.json")
    m_q3 = load_mapping(DATA / "industry_map_2026Q3.json")
    m_q4 = load_mapping(DATA / "industry_map_2026Q4.json")
    m_reclass = load_mapping(DATA / "industry_map_2026Q1_reclass.json")
    lim_red4 = load_limits(DATA / "limits_red4.json")
    lim_lenient = load_limits(DATA / "limits_lenient.json")

    # =============================================================== 1
    section("一、两基金互持：认购一份 A 到底增加多少行业敞口（有理数求解）")
    pf_math = Platform(OUT / "state_math")
    pf_math.reset()
    pf_math.ingest_package(load_package(DATA / "reports_2026Q1_ten.json"))
    eng = pf_math.build_engine("2026Q1")
    rA = eng.look_through("A")
    rB = eng.look_through("B")
    print("  题设方程（份额均为有理数）：")
    print("    A = 1/2 蓝股 + 1/2 B；  B = 1/2 红股 + 1/2 A")
    print("  设 a=每元 A 最终到红股的比例，b=每元 B 到红股的比例：")
    print("    b = 1/2 + (1/2)a；  a = (1/2)b  ⇒  a = 1/3，b = 2/3")
    print("  蓝股同理：A 的蓝股 = 1/2 + (1/2)*(B 的蓝股 1/3) = 2/3")
    print(present.render_result(rA))
    check("A → 红股 = 1/3", rA.terminal_fractions.get("STK_RED") == Fraction(1, 3),
          f"实得 {rA.terminal_fractions.get('STK_RED')}")
    check("A → 蓝股 = 2/3", rA.terminal_fractions.get("STK_BLUE") == Fraction(2, 3),
          f"实得 {rA.terminal_fractions.get('STK_BLUE')}")
    check("A 非负且合计为 1", rA.check_sums_to_one())
    check("B → 红股 = 2/3、蓝股 = 1/3",
          rB.terminal_fractions.get("STK_RED") == Fraction(2, 3)
          and rB.terminal_fractions.get("STK_BLUE") == Fraction(1, 3))

    # =============================================================== 2
    section("二、整批法：按收齐的同季报告批，事前计全部十只组合并冻结")
    pfb = load_fixture_platform("state_batch")
    batch_q1 = pfb.freeze_batch("2026Q1", now="2026-03-30T09:00:00")
    print(f"  批次 {batch_q1['batch_id']} 冻结于 {batch_q1['frozen_at']}")
    print("  十只基金冻结结果（仅 A/B 含基金互持边）：")
    for art in batch_q1["artifacts"]:
        r = art["result"]
        terms = "，".join(
            f"{r['terminal_names'].get(k, k)}={v}" for k, v in r["terminal_fractions"].items()
        ) or "无终端"
        flag = "  <-- 互持" if art["fund_id"] in ("A", "B") else ""
        print(f"    {art['fund_id']:<3} {terms:<46} 未知质量={r['unattributable']}{flag}")
    check("整批冻结覆盖全部 10 只基金", len(batch_q1["artifacts"]) == 10)
    batch_c = pfb.batch_report_dict("2026Q1", "C")
    check("C 的冻结明细：绿股 1/2 + 登记现金 1/2",
          batch_c["result"]["terminal_fractions"] == {"STK_GREEN": "1/2", "CASH": "1/2"},
          str(batch_c["result"]["terminal_fractions"]))
    check("Q1 批次无封闭组（A/B 循环有终端泄漏，全部可穿透）",
          batch_q1["closed_groups"] == [])

    # =============================================================== 3
    section("三、空户认购 12 元 A：红类上限 4，恰好顶格 → 准入并发号")
    o_a = pfb.submit_subscription(
        account_id="ACCT_EMPTY", fund_id="A", period="2026Q1", amount=12,
        mapping=m_q1, limits=lim_red4, handoff="batch",
        now="2026-03-30T10:00:00", request_id="REQ-DAY1-A-BATCH",
    )
    print(present.render_order(o_a))
    red_a = next(c for c in o_a.category_checks if c.category == "IND_RED")
    blue_a = next(c for c in o_a.category_checks if c.category == "IND_BLUE")
    check("结论 APPROVED 并签发模拟认购号",
          o_a.status == "APPROVED" and o_a.subscription_no == "SIM-20260330-0001",
          f"{o_a.status} / {o_a.subscription_no}")
    check("12×1/3 = 红类绝对额 4，等于上限不超限（上限为 ≤）",
          red_a.total == Fraction(4) and red_a.cap == Fraction(4) and not red_a.exceeded,
          f"red total={red_a.total} cap={red_a.cap}")
    check("12×2/3 = 蓝类 8，其余宽松", blue_a.total == Fraction(8) and blue_a.cap is None)
    red_asset = next(e for e in o_a.asset_exposures if e.terminal_id == "STK_RED")
    check("红股底层穿透金额=4（份额 1/3）",
          red_asset.fund_amount == Fraction(4) and red_asset.fund_fraction == Fraction(1, 3))

    # =============================================================== 4
    section("四、沿用原 Q1 报告，仅在本户账上添 1 元直接红股 → 红类 5 超限退件")
    o_red1 = pfb.submit_subscription(
        account_id="ACCT_RED1", fund_id="A", period="2026Q1", amount=12,
        mapping=m_q1, limits=lim_red4, handoff="batch",
        now="2026-03-30T10:05:00", request_id="REQ-RED1-DIRECT",
    )
    print(present.render_order(o_red1))
    check("结论 REJECTED / LIMIT_EXCEEDED",
          o_red1.status == "REJECTED" and o_red1.code == "LIMIT_EXCEEDED")
    v = o_red1.violations[0]
    check("红类合计 5 = 直接 1 + 穿透 4，上限 4，超出 1",
          v["category"] == "IND_RED" and v["total"] == "5" and v["cap"] == "4"
          and v["excess"] == "1" and v["direct"] == "1" and v["via_fund"] == "4",
          f"total={v['total']} excess={v['excess']}")
    root = v["root_assets"][0]
    check("超限可看见来自底层资产 STK_RED 红股（合计 5：直接 1+基金 4）",
          root["terminal_id"] == "STK_RED" and root["total_amount"] == "5"
          and root["direct_amount"] == "1" and root["fund_lookthrough_amount"] == "4",
          str(root))

    # =============================================================== 5
    section("五、交接方式时间线：第一天只问 A；穿透席停工时问从未办理的 C")
    pfd = load_fixture_platform("state_doc")
    print("  [逐件法] 第一天仅就已请求的 A 生成具名签件（递归拉取其所需 B 凭单）")
    art_a_doc = pfd.issue_named_report("2026Q1", "A", now="2026-03-30T10:00:00")
    print(f"    签发 {art_a_doc.report_id} 封签 {art_a_doc.seal[:16]} 指纹 {art_a_doc.result.fingerprint()}")
    o_a_doc = pfd.submit_subscription(
        account_id="ACCT_EMPTY", fund_id="A", period="2026Q1", amount=12,
        mapping=m_q1, limits=lim_red4, handoff="per_doc",
        now="2026-03-30T10:01:00", request_id="REQ-DAY1-A-DOC",
    )
    print(f"    逐件法 A 审单：{o_a_doc.status} {o_a_doc.subscription_no}；"
          f"红类合计 {next(c for c in o_a_doc.category_checks if c.category=='IND_RED').total}")
    check("逐件法 A 同样准入、红类=4",
          o_a_doc.status == "APPROVED"
          and next(c for c in o_a_doc.category_checks if c.category == "IND_RED").total == Fraction(4))
    check("同一冻结期 A：整批件与逐件件结算指纹完全相同（两路一致）",
          art_a_doc.result.fingerprint()
          == pfb.batch_report_dict("2026Q1", "A")["result"]["fingerprint"])

    print("\n  [停工窗口 11:00] 风险席就一只从未办理的基金 C 发起申请：")
    o_c_down = pfd.submit_subscription(
        account_id="ACCT_EMPTY", fund_id="C", period="2026Q1", amount=10,
        mapping=m_q1, limits=lim_red4, handoff="per_doc", desk_open=False,
        now="2026-03-30T11:00:00", request_id="REQ-C-DURING-OUTAGE-DOC",
    )
    print(present.render_order(o_c_down))
    check("逐件法 C 无签件且穿透席停工 → BLOCKED / SIGNED_REPORT_NOT_AVAILABLE，等待恢复",
          o_c_down.status == "BLOCKED" and o_c_down.code == "SIGNED_REPORT_NOT_AVAILABLE")
    check("逐件法状态目录中确实没有 C 的签件",
          pfd.get_named_report_dict("2026Q1", "C", "PER_DOC") is None)

    print("\n  [整批法对照] 同一停工窗口，风险席直接取先前冻结的 C 报告审单：")
    o_c_batch = pfb.submit_subscription(
        account_id="ACCT_EMPTY", fund_id="C", period="2026Q1", amount=10,
        mapping=m_q1, limits=lim_red4, handoff="batch",
        now="2026-03-30T11:00:00", request_id="REQ-C-DURING-OUTAGE-BATCH",
    )
    print(present.render_order(o_c_batch))
    c_green = next(e for e in o_c_batch.asset_exposures if e.terminal_id == "STK_GREEN")
    c_cash = next(e for e in o_c_batch.asset_exposures if e.terminal_id == "CASH")
    check("整批法凭事前冻结的 C 件在停工期间照常准入（绿 5、现金 5）",
          o_c_batch.status == "APPROVED" and c_green.fund_amount == Fraction(5)
          and c_cash.fund_amount == Fraction(5),
          f"{o_c_batch.subscription_no}")

    print("\n  [恢复 11:20] 逐件法补签 C 并审单：")
    art_c_doc = pfd.issue_named_report("2026Q1", "C", now="2026-03-30T11:20:00")
    o_c_doc = pfd.submit_subscription(
        account_id="ACCT_EMPTY", fund_id="C", period="2026Q1", amount=10,
        mapping=m_q1, limits=lim_red4, handoff="per_doc",
        now="2026-03-30T11:21:00", request_id="REQ-C-AFTER-RECOVERY-DOC",
    )
    print(f"    恢复后 C 审单：{o_c_doc.status} {o_c_doc.subscription_no}")
    check("恢复后逐件法 C 准入", o_c_doc.status == "APPROVED")
    check("同一冻结期 C：整批冻结件与逐件补签件份额/未知质量指纹相同",
          art_c_doc.result.fingerprint()
          == pfb.batch_report_dict("2026Q1", "C")["result"]["fingerprint"],
          f"doc={art_c_doc.result.fingerprint()[:12]} batch={pfb.batch_report_dict('2026Q1','C')['result']['fingerprint'][:12]}")

    # =============================================================== 6
    section("六、新季成分变更（Q2：B 全投红股）→ 12 元 A 红类增为 6，须退件")
    old_order_path = pfb.state / "orders" / f"{o_a.order_no}.json"
    old_order_text_before = old_order_path.read_text(encoding="utf-8")
    old_batch_q1_bytes = (pfb.state / "batches" / "2026Q1.json").read_bytes()

    batch_q2 = pfb.freeze_batch("2026Q2", now="2026-06-30T09:00:00")
    eng2 = pfb.build_engine("2026Q2")
    r_a_q2 = eng2.look_through("A")
    print(present.render_result(r_a_q2, subscribe_amount=12))
    check("Q2 A：红股份额 1/2（12 元 → 红类 6），蓝股 1/2",
          r_a_q2.terminal_fractions.get("STK_RED") == Fraction(1, 2)
          and r_a_q2.terminal_fractions.get("STK_BLUE") == Fraction(1, 2))
    o_q2 = pfb.submit_subscription(
        account_id="ACCT_EMPTY", fund_id="A", period="2026Q2", amount=12,
        mapping=m_q2, limits=lim_red4, handoff="batch",
        now="2026-06-30T10:00:00", request_id="REQ-Q2-A-NEW",
    )
    print(present.render_order(o_q2))
    v2 = o_q2.violations[0] if o_q2.violations else {}
    check("Q2 申请被退件 LIMIT_EXCEEDED",
          o_q2.status == "REJECTED" and o_q2.code == "LIMIT_EXCEEDED")
    check("Q2 红类合计 6 > 上限 4，超出 2，来自 STK_RED（A→B→红股，份额 1/2）",
          v2.get("category") == "IND_RED" and v2.get("total") == "6"
          and v2.get("excess") == "2"
          and v2["root_assets"][0]["terminal_id"] == "STK_RED"
          and v2["root_assets"][0]["fund_lookthrough_amount"] == "6"
          and v2["root_assets"][0]["fund_fraction"] == "1/2",
          str(v2.get("root_assets")))

    print("\n  旧 Q1 风险单回查（新季成分变化不得改写旧单）：")
    old_order_text_after = old_order_path.read_text(encoding="utf-8")
    o_old = pfb.get_order(o_a.subscription_no)
    red_old = next(c for c in o_old.category_checks if c.category == "IND_RED")
    check("旧风险单文件内容字节不变", old_order_text_before == old_order_text_after)
    check("Q1 批次冻结文件字节不变",
          (pfb.state / "batches" / "2026Q1.json").read_bytes() == old_batch_q1_bytes)
    check("旧单仍为 APPROVED、认购号有效、红类快照=4、报告指纹仍指向 Q1 件",
          o_old.status == "APPROVED" and o_old.subscription_no == o_a.subscription_no
          and red_old.total == Fraction(4)
          and o_old.report_fingerprint
          == pfb.batch_report_dict("2026Q1", "A")["result"]["fingerprint"],
          f"old red={red_old.total} report={o_old.report_id}")

    print("\n  行业重新分类对照（v2 把红股改挂‘重分类后红类’）：")
    fp_q1_a_before = pfb.batch_report_dict("2026Q1", "A")["result"]["fingerprint"]
    o_reclass = pfb.submit_subscription(
        account_id="ACCT_EMPTY", fund_id="A", period="2026Q1", amount=12,
        mapping=m_reclass, limits=lim_red4, handoff="batch",
        now="2026-03-30T10:30:00", request_id="REQ-RECLASS-V2",
    )
    cats = {c.category: c.total for c in o_reclass.category_checks}
    red_reclass_asset = next(e for e in o_reclass.asset_exposures if e.terminal_id == "STK_RED")
    fp_q1_a_after = pfb.batch_report_dict("2026Q1", "A")["result"]["fingerprint"]
    print(f"    新审单归类：{ {k: str(v) for k,v in cats.items()} }")
    check("重分类只影响新审单归类：红股 4 元改挂 IND_RECLASS_RED（该类无上限→准入）；"
          "旧政策 IND_RED 仅余 0 元核限行",
          o_reclass.status == "APPROVED"
          and red_reclass_asset.category == "IND_RECLASS_RED"
          and red_reclass_asset.total_amount == Fraction(4)
          and cats.get("IND_RECLASS_RED") == Fraction(4)
          and cats.get("IND_RED") == Fraction(0))
    check("基金层穿透报告（资产份额）指纹不因行业重分类改变",
          fp_q1_a_before == fp_q1_a_after)
    check("原 Q1 旧风险单仍未被改写",
          (pfb.state / "orders" / f"{o_a.order_no}.json").read_text(encoding="utf-8") == old_order_text_before)

    # =============================================================== 7
    section("七、三节点互持 + 纯内部封闭组：查回未知质量沿哪些持仓传入本户")
    pfl = load_fixture_platform("state_loop")
    pfl.freeze_batch("2026Q3", now="2026-09-30T09:00:00")
    eng3 = pfl.build_engine("2026Q3")
    r_w = eng3.look_through("W")
    print(present.render_result(r_w, subscribe_amount=76))
    check("W 落点精确为：绿 1/2、蓝 9/76、红 3/38、现金 1/19、未知 1/4",
          r_w.terminal_fractions == {
              "STK_GREEN": Fraction(1, 2),
              "STK_BLUE": Fraction(9, 76),
              "STK_RED": Fraction(3, 38),
              "CASH": Fraction(1, 19),
          } and r_w.unattributable == Fraction(1, 4),
          str({k: str(v) for k, v in r_w.terminal_fractions.items()}))
    r_x = eng3.look_through("X")
    check("三节点循环 X-Y-Z 有终端泄漏，解出 X：蓝 9/19、红 6/19、现金 4/19（全可穿透）",
          r_x.terminal_fractions == {
              "STK_BLUE": Fraction(9, 19), "STK_RED": Fraction(6, 19), "CASH": Fraction(4, 19)
          })
    check("明列唯一纯内部封闭组 CG01={P,Q}",
          [g.group_id for g in r_w.closed_groups] == ["CG01"]
          and r_w.closed_groups[0].member_funds == ["P", "Q"])

    trace = pfl.trace_fund(account_id="ACCT_LOOP", fund_id="W", period="2026Q3", amount=76)
    print(present.render_trace(trace))
    gt = trace["group_traces"][0]
    ch = gt["entry_channels"][0]
    check("76 元 W 的未知质量 = 19 元", trace["total_unknown"] == "19")
    check("未知质量经入口边 W→P（表内份额 1/4，递归结算到达比例 1/4）传入封闭组",
          gt["trapped_mass"] == "19" and ch["src"] == "W" and ch["dst"] == "P"
          and ch["weight"] == "1/4" and ch["root_cross_fraction"] == "1/4"
          and ch["flow_amount"] == "19" and ch["representative_path"] == ["W", "P"]
          and ch["path_product"] == "1/4")
    check("组内 P→Q、Q→P 各以权重 1 永久循环，每轮携带 19 元",
          {(e["src"], e["dst"], e["circulating_amount"]) for e in gt["internal_circulation"]}
          == {("P", "Q", "19"), ("Q", "P", "19")})

    o_loop = pfl.submit_subscription(
        account_id="ACCT_LOOP", fund_id="W", period="2026Q3", amount=76,
        mapping=m_q3, limits=lim_lenient, handoff="batch",
        now="2026-09-30T10:00:00", request_id="REQ-LOOP-W-76",
    )
    print(present.render_order(o_loop))
    check("资料齐全但价值不可全穿透 → BLOCKED / CLOSED_LOOP_UNATTRIBUTABLE，不发认购号",
          o_loop.status == "BLOCKED" and o_loop.code == "CLOSED_LOOP_UNATTRIBUTABLE"
          and o_loop.subscription_no == "")
    check("风险单内嵌未知质量回查（19 元 / CG01 / W→P）",
          o_loop.closed_trace is not None
          and o_loop.closed_trace["total_unknown"] == "19"
          and o_loop.closed_trace["group_traces"][0]["group"]["group_id"] == "CG01")
    back = pfl.get_order(o_loop.order_no)
    check("回查接口可按风险单号取回封闭组追溯",
          back.code == "CLOSED_LOOP_UNATTRIBUTABLE" and back.closed_trace is not None)

    # =============================================================== 8
    section("八、两个原因必须可区分：未收齐的季报 vs 齐件后查明的封闭循环")
    pfp = load_fixture_platform("state_partial")
    print("  [原因①] Q4 期望 PA/PB/PC 三份季报，实到 PA/PB：")
    try:
        pfp.freeze_batch("2026Q4", expected=["PA", "PB", "PC"], now="2026-12-01T09:00:00")
        check("Q4 整批冻结应失败", False, "未抛 BatchIncomplete")
    except BatchIncomplete as e:
        print(f"    冻结被拒：{e}")
        check("BatchIncomplete 明确列出缺失 PC、实到 PA/PB",
              e.missing == ["PC"] and e.received == ["PA", "PB"])
    try:
        pfp.issue_named_report("2026Q4", "PA", now="2026-12-01T09:10:00")
        check("逐件签发 PA 应因 PC 缺失失败", False)
    except NecessaryReportMissing as e:
        print(f"    逐件签发被拒：缺失链 {' → '.join(e.missing_chain)}")
        check("递归穿透发现必需凭单缺失链 PA→PB→PC", e.missing_chain == ["PA", "PB", "PC"])
    o_miss = pfp.submit_subscription(
        account_id="ACCT_EMPTY", fund_id="PA", period="2026Q4", amount=10,
        mapping=m_q4, limits=lim_red4, handoff="per_doc",
        now="2026-12-01T10:00:00", request_id="REQ-Q4-MISSING",
    )
    print(present.render_order(o_miss))
    check("审单阻断码 REPORTS_INCOMPLETE（未收齐季报），与封闭循环码不同",
          o_miss.status == "BLOCKED" and o_miss.code == "REPORTS_INCOMPLETE"
          and o_miss.missing == ["PA", "PB", "PC"])
    check("原因②对照：Q3 单子码为 CLOSED_LOOP_UNATTRIBUTABLE（资料齐、结构封闭）",
          o_loop.code == "CLOSED_LOOP_UNATTRIBUTABLE" and o_miss.code != o_loop.code)

    print("\n  [补收] 12-02 收到 PC 成分表（PC 全投白股）后：")
    pfp.ingest_report(QuarterReport(
        period="2026Q4", fund_id="PC",
        rows=[ConstituentRow(target="STK_WHITE", kind="ASSET", weight="1", ref="PC-Q4-LATE")],
        source="PC-2026Q4-补收", received_at="2026-12-02T09:30:00",
    ))
    b_q4 = pfp.freeze_batch("2026Q4", now="2026-12-02T09:40:00")
    r_pa = pfp.build_engine("2026Q4").look_through("PA")
    print(present.render_result(r_pa))
    check("补收后 Q4 可整批冻结（3 件）且 PA 解为绿 1/2、蓝 1/4、白 1/4，无未知质量",
          len(b_q4["artifacts"]) == 3
          and r_pa.terminal_fractions == {
              "STK_GREEN": Fraction(1, 2), "STK_BLUE": Fraction(1, 4), "STK_WHITE": Fraction(1, 4)}
          and r_pa.unattributable == 0)
    o_recover = pfp.submit_subscription(
        account_id="ACCT_EMPTY", fund_id="PA", period="2026Q4", amount=10,
        mapping=m_q4, limits=lim_red4, handoff="batch",
        now="2026-12-02T10:00:00", request_id="REQ-Q4-AFTER-RECEIPT",
    )
    check("补收齐件后 PA 认购准入", o_recover.status == "APPROVED", o_recover.subscription_no)

    # =============================================================== 9
    section("九、离线接口与产物清单")
    print("  发报告：python -m paperfund.cli ingest  --state <dir> --package data/...json")
    print("          python -m paperfund.cli freeze  --state <dir> --period 2026Q1")
    print("          python -m paperfund.cli issue   --state <dir> --period 2026Q1 --fund C")
    print("  办认购：python -m paperfund.cli review  --state <dir> --account ACCT_EMPTY \\")
    print("              --fund A --period 2026Q1 --amount 12 \\")
    print("              --mapping data/industry_map_2026Q1.json --limits data/limits_red4.json \\")
    print("              --handoff batch            # 或 --handoff per_doc [--desk-down]")
    print("  回查：  python -m paperfund.cli order   --state <dir> --no SIM-20260330-0001")
    print("          python -m paperfund.cli report  --state <dir> --period 2026Q1 --fund A")
    print("          python -m paperfund.cli trace  --state <dir> --account ACCT_LOOP --fund W --period 2026Q3 --amount 76")
    print("  状态目录：out/state_batch（整批法）、out/state_doc（逐件法）、out/state_loop、out/state_partial")

    summary = {
        "core_A_red_fraction_Q1": "1/3",
        "core_A_blue_fraction_Q1": "2/3",
        "subscribe_12_A_Q1_red_amount": "4",
        "Q1_order_A": {"order_no": o_a.order_no, "subscription_no": o_a.subscription_no,
                       "status": o_a.status, "code": o_a.code},
        "red1_order": {"order_no": o_red1.order_no, "status": o_red1.status, "code": o_red1.code,
                       "red_total": o_red1.violations[0]["total"]},
        "doc_A_fingerprint_match_batch": (
            art_a_doc.result.fingerprint()
            == pfb.batch_report_dict("2026Q1", "A")["result"]["fingerprint"]
        ),
        "C_during_outage_doc": o_c_down.code,
        "C_during_outage_batch": o_c_batch.status,
        "C_after_recovery_doc": o_c_doc.status,
        "Q2_A_red_fraction": "1/2",
        "Q2_subscribe_12_A_red_amount": "6",
        "Q2_order": {"order_no": o_q2.order_no, "status": o_q2.status, "code": o_q2.code},
        "old_Q1_order_unchanged": old_order_text_before == old_order_text_after,
        "reclass_report_fingerprint_unchanged": fp_q1_a_before == fp_q1_a_after,
        "Q3_W": {"green": "1/2", "blue": "9/76", "red": "3/38", "cash": "1/19", "unknown": "1/4"},
        "Q3_loop_trace_unknown_yuan_on_76": "19",
        "Q3_loop_order_code": o_loop.code,
        "Q4_missing_order_code": o_miss.code,
        "Q4_recovered_order": {"status": o_recover.status, "subscription_no": o_recover.subscription_no},
        "checks_passed": sum(1 for _, ok, _ in CHECKS if ok),
        "checks_total": len(CHECKS),
    }
    (OUT / "demo_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"  关键结果已写 {OUT / 'demo_summary.json'}")

    print("\n" + present.rule("断言汇总"))
    failed = 0
    for name, ok, detail in CHECKS:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}")
        if not ok:
            failed += 1
    print(f"\n  共 {len(CHECKS)} 项断言，通过 {len(CHECKS) - failed} 项，失败 {failed} 项。")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
