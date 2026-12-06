"""Unit + scenario tests for the paper-fund penetration platform.

Run:  python -m unittest discover -s tests -v
(standard library only, fully offline)
"""
from __future__ import annotations

import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

from paperfund.engine import LookThroughEngine, NecessaryReportMissing
from paperfund.loaders import load_limits, load_mapping, load_package
from paperfund.model import ConstituentRow, QuarterReport
from paperfund.platform import BatchIncomplete, Platform

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"


def make_platform() -> Platform:
    tmp = tempfile.mkdtemp(prefix="pf-test-")
    pf = Platform(tmp)
    pf.reset()
    for name in [
        "reports_2026Q1_ten.json",
        "reports_2026Q2_change.json",
        "reports_2026Q3_loop.json",
        "reports_2026Q4_partial.json",
    ]:
        pf.ingest_package(load_package(DATA / name))
    pf.load_accounts_file(DATA / "accounts_demo.json")
    return pf


class CoreMathTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.pf = make_platform()
        cls.eng = cls.pf.build_engine("2026Q1")

    def test_ab_cross_hold_red_one_third(self) -> None:
        a = self.eng.look_through("A")
        self.assertEqual(a.terminal_fractions["STK_RED"], Fraction(1, 3))
        self.assertEqual(a.terminal_fractions["STK_BLUE"], Fraction(2, 3))
        self.assertTrue(a.check_sums_to_one())
        self.assertEqual(a.unattributable, 0)

    def test_b_mirror(self) -> None:
        b = self.eng.look_through("B")
        self.assertEqual(b.terminal_fractions["STK_RED"], Fraction(2, 3))
        self.assertEqual(b.terminal_fractions["STK_BLUE"], Fraction(1, 3))
        self.assertTrue(b.check_sums_to_one())

    def test_all_ten_funds_settle_and_sum_to_one(self) -> None:
        results = self.eng.settle_all()
        self.assertEqual(set(results), {"A", "B", "C", "D", "E", "F", "G", "H", "I", "J"})
        for fid, r in results.items():
            self.assertTrue(r.check_sums_to_one(), fid)
            self.assertGreaterEqual(r.unattributable, 0)
        # Cash is an independent terminal category for C/G/J.
        self.assertEqual(results["C"].terminal_kinds["CASH"], "CASH")
        self.assertEqual(results["C"].terminal_fractions["CASH"], Fraction(1, 2))

    def test_only_ab_have_fund_edges(self) -> None:
        fund_edge_sources = {s for (s, _d), w in self.eng.fund_edge_w.items() if w > 0}
        self.assertEqual(fund_edge_sources, {"A", "B"})
        self.assertEqual(self.eng.closed_groups(), [])


class QuarterChangeTests(unittest.TestCase):
    def test_q2_b_all_red_a_red_half(self) -> None:
        pf = make_platform()
        eng = pf.build_engine("2026Q2")
        a = eng.look_through("A")
        self.assertEqual(a.terminal_fractions["STK_RED"], Fraction(1, 2))
        self.assertEqual(a.terminal_fractions["STK_BLUE"], Fraction(1, 2))
        self.assertTrue(a.check_sums_to_one())


class ClosedLoopCaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.pf = make_platform()
        cls.eng = cls.pf.build_engine("2026Q3")

    def test_three_node_cycle_solved_exact(self) -> None:
        x = self.eng.look_through("X")
        self.assertEqual(
            x.terminal_fractions,
            {"STK_BLUE": Fraction(9, 19), "STK_RED": Fraction(6, 19), "CASH": Fraction(4, 19)},
        )
        y = self.eng.look_through("Y")
        self.assertEqual(y.terminal_fractions["STK_RED"], Fraction(9, 19))
        z = self.eng.look_through("Z")
        self.assertEqual(z.terminal_fractions["CASH"], Fraction(9, 19))

    def test_feeder_w_split(self) -> None:
        w = self.eng.look_through("W")
        self.assertEqual(
            w.terminal_fractions,
            {
                "STK_GREEN": Fraction(1, 2),
                "STK_BLUE": Fraction(9, 76),
                "STK_RED": Fraction(3, 38),
                "CASH": Fraction(1, 19),
            },
        )
        self.assertEqual(w.unattributable, Fraction(1, 4))
        self.assertTrue(w.check_sums_to_one())

    def test_pure_closed_group_listed(self) -> None:
        groups = self.eng.closed_groups()
        self.assertEqual(len(groups), 1)
        g = groups[0]
        self.assertEqual(g.member_funds, ["P", "Q"])
        self.assertEqual({(e["src"], e["dst"]) for e in g.edges}, {("P", "Q"), ("Q", "P")})
        w = self.eng.look_through("W")
        self.assertEqual(w.group_trap[g.group_id], Fraction(1, 4))
        p = self.eng.look_through("P")
        self.assertEqual(p.unattributable, 1)

    def test_trace_into_account(self) -> None:
        trace = self.eng.unknown_trace("ACCT_LOOP", "W", 76)
        self.assertEqual(trace.total_unknown, Fraction(19))
        gt = trace.group_traces[0]
        ch = gt["entry_channels"][0]
        self.assertEqual((ch["src"], ch["dst"]), ("W", "P"))
        self.assertEqual(ch["weight"], "1/4")
        self.assertEqual(ch["flow_amount"], "19")
        self.assertEqual(ch["representative_path"], ["W", "P"])
        self.assertEqual(gt["trapped_mass"], "19")


class RiskApprovalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.pf = make_platform()
        self.pf.freeze_batch("2026Q1", now="2026-03-30T09:00:00")
        self.mapping = load_mapping(DATA / "industry_map_2026Q1.json")
        self.limits = load_limits(DATA / "limits_red4.json")

    def test_cap_equality_approves_and_issues_number(self) -> None:
        order = self.pf.submit_subscription(
            account_id="ACCT_EMPTY", fund_id="A", period="2026Q1", amount=12,
            mapping=self.mapping, limits=self.limits, handoff="batch",
            now="2026-03-30T10:00:00",
        )
        self.assertEqual(order.status, "APPROVED")
        self.assertEqual(order.code, "OK")
        self.assertEqual(order.subscription_no, "SIM-20260330-0001")
        red = next(c for c in order.category_checks if c.category == "IND_RED")
        self.assertEqual(red.total, Fraction(4))
        self.assertFalse(red.exceeded)

    def test_direct_red_one_breaks_cap_with_asset_provenance(self) -> None:
        order = self.pf.submit_subscription(
            account_id="ACCT_RED1", fund_id="A", period="2026Q1", amount=12,
            mapping=self.mapping, limits=self.limits, handoff="batch",
            now="2026-03-30T10:05:00",
        )
        self.assertEqual(order.status, "REJECTED")
        self.assertEqual(order.code, "LIMIT_EXCEEDED")
        v = order.violations[0]
        self.assertEqual(v["category"], "IND_RED")
        self.assertEqual((v["total"], v["cap"], v["excess"]), ("5", "4", "1"))
        root = v["root_assets"][0]
        self.assertEqual(root["terminal_id"], "STK_RED")
        self.assertEqual(root["total_amount"], "5")

    def test_q2_rejection_shows_six_red_from_b(self) -> None:
        self.pf.freeze_batch("2026Q2", now="2026-06-30T09:00:00")
        m2 = load_mapping(DATA / "industry_map_2026Q2.json")
        order = self.pf.submit_subscription(
            account_id="ACCT_EMPTY", fund_id="A", period="2026Q2", amount=12,
            mapping=m2, limits=self.limits, handoff="batch",
            now="2026-06-30T10:00:00",
        )
        self.assertEqual(order.status, "REJECTED")
        v = order.violations[0]
        self.assertEqual(v["total"], "6")
        self.assertEqual(v["excess"], "2")
        root = v["root_assets"][0]
        self.assertEqual((root["terminal_id"], root["fund_lookthrough_amount"], root["fund_fraction"]),
                         ("STK_RED", "6", "1/2"))

    def test_closed_loop_blocks_even_with_lenient_limits(self) -> None:
        self.pf.freeze_batch("2026Q3", now="2026-09-30T09:00:00")
        lenient = load_limits(DATA / "limits_lenient.json")
        order = self.pf.submit_subscription(
            account_id="ACCT_LOOP", fund_id="W", period="2026Q3", amount=76,
            mapping=self.mapping, limits=lenient, handoff="batch",
            now="2026-09-30T10:00:00",
        )
        self.assertEqual(order.status, "BLOCKED")
        self.assertEqual(order.code, "CLOSED_LOOP_UNATTRIBUTABLE")
        self.assertEqual(order.subscription_no, "")
        self.assertIsNotNone(order.closed_trace)
        self.assertEqual(order.closed_trace["total_unknown"], "19")

    def test_old_order_immutable_after_new_quarter(self) -> None:
        old = self.pf.submit_subscription(
            account_id="ACCT_EMPTY", fund_id="A", period="2026Q1", amount=12,
            mapping=self.mapping, limits=self.limits, handoff="batch",
            now="2026-03-30T10:00:00",
        )
        path = self.pf.state / "orders" / f"{old.order_no}.json"
        before = path.read_text(encoding="utf-8")
        q1_batch = (self.pf.state / "batches" / "2026Q1.json").read_bytes()
        self.pf.freeze_batch("2026Q2", now="2026-06-30T09:00:00")
        m2 = load_mapping(DATA / "industry_map_2026Q2.json")
        self.pf.submit_subscription(
            account_id="ACCT_EMPTY", fund_id="A", period="2026Q2", amount=12,
            mapping=m2, limits=self.limits, handoff="batch",
            now="2026-06-30T10:00:00",
        )
        self.assertEqual(path.read_text(encoding="utf-8"), before)
        self.assertEqual((self.pf.state / "batches" / "2026Q1.json").read_bytes(), q1_batch)
        reloaded = self.pf.get_order(old.subscription_no)
        self.assertEqual(reloaded.status, "APPROVED")
        red = next(c for c in reloaded.category_checks if c.category == "IND_RED")
        self.assertEqual(red.total, Fraction(4))

    def test_reclassification_does_not_rewrite_report(self) -> None:
        before = self.pf.batch_report_dict("2026Q1", "A")["result"]["fingerprint"]
        reclass = load_mapping(DATA / "industry_map_2026Q1_reclass.json")
        order = self.pf.submit_subscription(
            account_id="ACCT_EMPTY", fund_id="A", period="2026Q1", amount=12,
            mapping=reclass, limits=self.limits, handoff="batch",
            now="2026-03-30T10:30:00",
        )
        self.assertEqual(order.status, "APPROVED")
        red_asset = next(e for e in order.asset_exposures if e.terminal_id == "STK_RED")
        self.assertEqual(red_asset.category, "IND_RECLASS_RED")
        after = self.pf.batch_report_dict("2026Q1", "A")["result"]["fingerprint"]
        self.assertEqual(before, after)


class HandoffModeTests(unittest.TestCase):
    def test_batch_vs_perdoc_same_fingerprint_and_outage_contrast(self) -> None:
        batch_pf = make_platform()
        doc_pf = make_platform()
        batch_pf.freeze_batch("2026Q1", now="2026-03-30T09:00:00")

        # Day 1: only A is requested in per-doc mode.
        art_a = doc_pf.issue_named_report("2026Q1", "A", now="2026-03-30T10:00:00")
        o_a_doc = doc_pf.submit_subscription(
            account_id="ACCT_EMPTY", fund_id="A", period="2026Q1", amount=12,
            mapping=load_mapping(DATA / "industry_map_2026Q1.json"),
            limits=load_limits(DATA / "limits_red4.json"),
            handoff="per_doc", now="2026-03-30T10:01:00",
        )
        self.assertEqual(o_a_doc.status, "APPROVED")
        self.assertEqual(
            art_a.result.fingerprint(),
            batch_pf.batch_report_dict("2026Q1", "A")["result"]["fingerprint"],
        )
        # C has no per-doc signed artifact yet.
        self.assertIsNone(doc_pf.get_named_report_dict("2026Q1", "C", "PER_DOC"))

        # Outage window: per-doc C blocked for lack of signed report.
        o_down = doc_pf.submit_subscription(
            account_id="ACCT_EMPTY", fund_id="C", period="2026Q1", amount=10,
            mapping=load_mapping(DATA / "industry_map_2026Q1.json"),
            limits=load_limits(DATA / "limits_red4.json"),
            handoff="per_doc", desk_open=False, now="2026-03-30T11:00:00",
        )
        self.assertEqual(o_down.code, "SIGNED_REPORT_NOT_AVAILABLE")

        # Batch mode can review C from the pre-frozen batch even during outage.
        o_c_batch = batch_pf.submit_subscription(
            account_id="ACCT_EMPTY", fund_id="C", period="2026Q1", amount=10,
            mapping=load_mapping(DATA / "industry_map_2026Q1.json"),
            limits=load_limits(DATA / "limits_red4.json"),
            handoff="batch", now="2026-03-30T11:00:00",
        )
        self.assertEqual(o_c_batch.status, "APPROVED")

        # Recovery: per-doc C issued and matches batch fingerprint.
        art_c = doc_pf.issue_named_report("2026Q1", "C", now="2026-03-30T11:20:00")
        o_c_doc = doc_pf.submit_subscription(
            account_id="ACCT_EMPTY", fund_id="C", period="2026Q1", amount=10,
            mapping=load_mapping(DATA / "industry_map_2026Q1.json"),
            limits=load_limits(DATA / "limits_red4.json"),
            handoff="per_doc", now="2026-03-30T11:21:00",
        )
        self.assertEqual(o_c_doc.status, "APPROVED")
        self.assertEqual(
            art_c.result.fingerprint(),
            batch_pf.batch_report_dict("2026Q1", "C")["result"]["fingerprint"],
        )

    def test_perdoc_issuance_pulls_recursive_voucher(self) -> None:
        pf = make_platform()
        # A's report references B; B's voucher is present in the received package.
        art = pf.issue_named_report("2026Q1", "A")
        self.assertIn("VCH-2026Q1-B", art.source_doc_ids)
        self.assertIn("VCH-2026Q1-A", art.source_doc_ids)


class IncompleteReportsTests(unittest.TestCase):
    def test_batch_freeze_reports_missing_pc(self) -> None:
        pf = make_platform()
        with self.assertRaises(BatchIncomplete) as ctx:
            pf.freeze_batch("2026Q4", expected=["PA", "PB", "PC"])
        self.assertEqual(ctx.exception.missing, ["PC"])

    def test_perdoc_chain_missing(self) -> None:
        pf = make_platform()
        with self.assertRaises(NecessaryReportMissing) as ctx:
            pf.issue_named_report("2026Q4", "PA")
        self.assertEqual(ctx.exception.missing_chain, ["PA", "PB", "PC"])

    def test_submit_blocks_with_distinct_code(self) -> None:
        pf = make_platform()
        order = pf.submit_subscription(
            account_id="ACCT_EMPTY", fund_id="PA", period="2026Q4", amount=10,
            mapping=load_mapping(DATA / "industry_map_2026Q1.json"),
            limits=load_limits(DATA / "limits_red4.json"),
            handoff="per_doc", now="2026-12-01T10:00:00",
        )
        self.assertEqual(order.status, "BLOCKED")
        self.assertEqual(order.code, "REPORTS_INCOMPLETE")
        self.assertEqual(order.missing, ["PA", "PB", "PC"])

    def test_late_receipt_unblocks(self) -> None:
        pf = make_platform()
        pf.ingest_report(QuarterReport(
            period="2026Q4", fund_id="PC",
            rows=[ConstituentRow("STK_WHITE", "ASSET", "1")],
            source="late", received_at="2026-12-02T09:30:00",
        ))
        rec = pf.freeze_batch("2026Q4", now="2026-12-02T09:40:00")
        self.assertEqual(len(rec["artifacts"]), 3)
        order = pf.submit_subscription(
            account_id="ACCT_EMPTY", fund_id="PA", period="2026Q4", amount=10,
            mapping=load_mapping(DATA / "industry_map_2026Q1.json"),
            limits=load_limits(DATA / "limits_red4.json"),
            handoff="batch", now="2026-12-02T10:00:00",
        )
        self.assertEqual(order.status, "APPROVED")


class PersistenceTests(unittest.TestCase):
    def test_orders_survive_reopen(self) -> None:
        tmp = tempfile.mkdtemp(prefix="pf-persist-")
        pf1 = Platform(tmp)
        pf1.ingest_package(load_package(DATA / "reports_2026Q1_ten.json"))
        pf1.load_accounts_file(DATA / "accounts_demo.json")
        pf1.freeze_batch("2026Q1", now="2026-03-30T09:00:00")
        order = pf1.submit_subscription(
            account_id="ACCT_EMPTY", fund_id="A", period="2026Q1", amount=12,
            mapping=load_mapping(DATA / "industry_map_2026Q1.json"),
            limits=load_limits(DATA / "limits_red4.json"), handoff="batch",
            now="2026-03-30T10:00:00",
        )
        pf2 = Platform(tmp)
        reloaded = pf2.get_order(order.order_no)
        self.assertEqual(reloaded.subscription_no, order.subscription_no)
        self.assertEqual(reloaded.status, "APPROVED")
        red = next(c for c in reloaded.category_checks if c.category == "IND_RED")
        self.assertEqual(red.total, Fraction(4))


if __name__ == "__main__":
    unittest.main(verbosity=2)
