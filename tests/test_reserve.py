"""Tests for the school reserve cabinet and the actual-position pressure API.

Run:  python3 -m unittest discover -s tests -v
(standard library only, fully offline)
"""
from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from fractions import Fraction
from pathlib import Path

from paperfund.loaders import load_limits, load_mapping, load_package, load_json
from paperfund.platform import Platform
from paperfund.reserve import (
    CATEGORY_RED,
    CONTRACT_Q4,
    MaterialsIncomplete,
    MODE_CAUSE,
    MODE_PRORATA,
    PAY_Q4,
    PaymentRequest,
    Position,
    PositionBook,
    PressureSourceService,
    SchoolReserveCabinet,
    VCH_Q4,
    determine_causing_seat,
)
from paperfund import reserve_cli

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"

SEED = load_json(DATA / "reserve_seed_2026Q4.json")
M_V1 = load_mapping(DATA / "industry_map_2026Q4_seats.json")
M_V2 = load_mapping(DATA / "industry_map_2026Q4_benchmark_reclass.json")
LINE4 = load_limits(DATA / "limits_reserve_line4.json").cap_for(CATEGORY_RED)


def make_cabinet() -> tuple[SchoolReserveCabinet, Platform, PressureSourceService]:
    tmp = tempfile.mkdtemp(prefix="res-test-")
    cab = SchoolReserveCabinet(tmp)
    cab.seed_from_dict(SEED)
    pf = Platform(Path(tmp) / "risk")
    pf.ingest_package(load_package(DATA / "reports_2026Q4_seats.json"))
    pf.freeze_batch("2026Q4", now="2026-10-08T09:10:00")
    svc = PressureSourceService(pf, cab.book)
    return cab, pf, svc


def corrected_facts(svc: PressureSourceService, cab: SchoolReserveCabinet):
    before = svc.compute("2026Q4", M_V1, category=CATEGORY_RED, line=4,
                         now="2026-12-04T17:00:00", as_of="2026-12-04T17:00:00")
    after = svc.compute("2026Q4", M_V2, category=CATEGORY_RED, line=4,
                        now="2026-12-05T08:45:00", as_of="2026-12-05T08:45:00")
    cab.save_pressure_fact(before)
    cab.save_pressure_fact(after)
    return before, after


def good_request(fact_id: str, payment_no: str = PAY_Q4, student: str = "STU-2026-YI",
                 scheme: str = MODE_CAUSE, now: str = "2026-12-05T09:00:00") -> PaymentRequest:
    return PaymentRequest(
        payment_no=payment_no, period="2026Q4", contract_id=CONTRACT_Q4, scheme=scheme,
        pressure_fact_id=fact_id, signed_by="教员-李老师", class_id="CLASS-RISK-2026Q4",
        student_id=student,
        materials={"contract_ref": CONTRACT_Q4, "pressure_ref": fact_id,
                   "signature": "SIG-TEST", "voucher_pack": "VCHPKG-TEST"},
        now=now)


class PressureSourceTests(unittest.TestCase):
    def test_before_reclassification_only_jia_three(self) -> None:
        _cab, _pf, svc = make_cabinet()
        fact = svc.compute("2026Q4", M_V1, category=CATEGORY_RED, line=4,
                           now="2026-12-04T17:00:00", as_of="2026-12-04T17:00:00")
        self.assertEqual(fact.total, Fraction(3))
        self.assertFalse(fact.triggered)
        self.assertEqual(fact.seat_target_total("SEAT_JIA"), Fraction(3))
        self.assertEqual(fact.seat_category_totals["SEAT_YI"]["IND_BENCH"], Fraction(2))
        self.assertNotIn(CATEGORY_RED, fact.seat_category_totals["SEAT_YI"])

    def test_after_benchmark_reclass_red_five_with_change_marks(self) -> None:
        _cab, _pf, svc = make_cabinet()
        fact = svc.compute("2026Q4", M_V2, category=CATEGORY_RED, line=4)
        self.assertEqual(fact.total, Fraction(5))
        self.assertTrue(fact.triggered)
        self.assertEqual(fact.seat_target_total("SEAT_JIA"), Fraction(3))
        self.assertEqual(fact.seat_target_total("SEAT_YI"), Fraction(2))
        yi = next(s for s in fact.sources if s.seat_id == "SEAT_YI")
        self.assertEqual(yi.terminal_id, "STK_BENCH")
        self.assertEqual(yi.settled_share, Fraction(1))
        self.assertEqual(yi.contribution, Fraction(2))
        self.assertIsNotNone(yi.mapping_change)
        self.assertEqual(yi.mapping_change["new_category"], CATEGORY_RED)
        self.assertEqual(yi.mapping_change["source_doc"], "BENCH-REPORT-2026Q4-07")
        jia = next(s for s in fact.sources if s.seat_id == "SEAT_JIA")
        self.assertIsNone(jia.mapping_change)
        # 每个来源都带成交/入账时间与凭件
        for s in fact.sources:
            self.assertEqual(s.position_status, "FILLED")
            self.assertTrue(s.filled_at and s.posted_at and s.voucher_ref)

    def test_causing_seat_is_yi(self) -> None:
        cab, _pf, svc = make_cabinet()
        b, a = corrected_facts(svc, cab)
        verdict = determine_causing_seat([("before", b), ("after", a)], LINE4)
        self.assertTrue(verdict["crossed"])
        self.assertEqual(verdict["causing_seat"], "SEAT_YI")
        self.assertEqual(verdict["marginal_by_seat"], {"SEAT_JIA": "0", "SEAT_YI": "2"})

    def test_prorata_and_cause_allocations(self) -> None:
        cab, _pf, svc = make_cabinet()
        _b, after = corrected_facts(svc, cab)
        plan_cause = cab.plan_levy(pressure_fact_id=after.fact_id, contract_id=CONTRACT_Q4,
                                   scheme=MODE_CAUSE, pre_fact_id=_b.fact_id)
        self.assertEqual(plan_cause.levy_total, 4)
        self.assertEqual(plan_cause.causing_seat, "SEAT_YI")
        self.assertEqual([(a.seat_id, a.amount) for a in plan_cause.allocations],
                         [("SEAT_YI", Fraction(4))])
        plan_pr = cab.plan_levy(pressure_fact_id=after.fact_id, contract_id=CONTRACT_Q4,
                                scheme=MODE_PRORATA)
        got = {a.seat_id: a.amount for a in plan_pr.allocations}
        self.assertEqual(got, {"SEAT_JIA": Fraction(12, 5), "SEAT_YI": Fraction(8, 5)})
        self.assertEqual(sum(got.values(), Fraction(0)), 4)

    def test_course_cap_group_approved_only_becomes_position(self) -> None:
        tmp = tempfile.mkdtemp(prefix="res-course-")
        pf = Platform(tmp)
        pf.ingest_package(load_package(DATA / "reports_2026Q1_ten.json"))
        pf.load_accounts_file(DATA / "accounts_demo.json")
        pf.freeze_batch("2026Q1", now="2026-03-30T09:00:00")
        mapping = load_mapping(DATA / "industry_map_2026Q1.json")
        limits = load_limits(DATA / "limits_red4.json")
        ok = pf.submit_subscription(account_id="ACCT_EMPTY", fund_id="A", period="2026Q1",
                                    amount=12, mapping=mapping, limits=limits, handoff="batch",
                                    now="2026-03-30T10:00:00")
        bad = pf.submit_subscription(account_id="ACCT_RED1", fund_id="A", period="2026Q1",
                                      amount=12, mapping=mapping, limits=limits, handoff="batch",
                                      now="2026-03-30T10:01:00")
        self.assertEqual(ok.status, "APPROVED")
        self.assertEqual(bad.status, "REJECTED")
        book = PositionBook(tempfile.mkdtemp(prefix="res-book-"))
        pos = book.record_approved_order(ok, seat_id="S1", account_id="ACCT_EMPTY",
                                        position_id="P1", filled_at="2026-03-30T10:00:00",
                                        posted_at="2026-03-30T10:00:00")
        self.assertEqual(pos.subscription_no, "SIM-20260330-0001")
        with self.assertRaises(Exception):
            book.record_approved_order(bad, seat_id="S2", account_id="ACCT_RED1",
                                        position_id="P2", filled_at="2026-03-30T10:01:00",
                                        posted_at="2026-03-30T10:01:00")
        rep = PressureSourceService(pf, book).compute("2026Q1", mapping, category=CATEGORY_RED, line=4)
        self.assertEqual(rep.seat_target_total("S1"), Fraction(4))

    def test_mutual_holding_not_double_counted(self) -> None:
        tmp = tempfile.mkdtemp(prefix="res-dd-")
        pf = Platform(tmp)
        pf.ingest_package(load_package(DATA / "reports_2026Q1_ten.json"))
        pf.freeze_batch("2026Q1")
        mapping = load_mapping(DATA / "industry_map_2026Q1.json")
        book = PositionBook(tempfile.mkdtemp(prefix="res-ddbook-"))
        book.add_position(Position("A1", "S", "ACC", "FUND", "A", 1,
                                   "2026-03-30T10:00:00", "2026-03-30T10:00:00", 1))
        book.add_position(Position("B1", "S", "ACC", "FUND", "B", 1,
                                   "2026-03-30T10:00:00", "2026-03-30T10:00:00", 2))
        rep = PressureSourceService(pf, book).compute("2026Q1", mapping, category=CATEGORY_RED)
        self.assertEqual(rep.seat_target_total("S"), Fraction(1))  # 1/3 + 2/3

    def test_unmapped_terminal_raises(self) -> None:
        from paperfund.model import IndustryMapping
        cab, _pf, svc = make_cabinet()
        weird = IndustryMapping(period="2026Q4", version="MAP-EMPTY", asset_category={})
        with self.assertRaises(Exception):
            svc.compute("2026Q4", weird, category=CATEGORY_RED)


class CabinetPaymentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cab, _pf, self.svc = make_cabinet()
        self.before, self.after = corrected_facts(self.svc, self.cab)

    def test_seed_balances_and_old_voucher_recheck(self) -> None:
        self.assertEqual(self.cab.balance("TRAIN_JIA"), Fraction(97))   # 100 - Q3 3
        self.assertEqual(self.cab.balance("TRAIN_YI"), Fraction(100))
        self.assertEqual(self.cab.balance("CABINET_RESERVE"), Fraction(3))
        result = self.cab.recheck_voucher("VCH-PAY-2026Q3-0001")
        self.assertTrue(result["ok"], result["problems"])
        self.assertEqual(result["credit_total"], "3")
        self.assertEqual(self.cab.recheck_voucher("PAY-2026Q3-0001")["ok"], True)
        self.assertTrue(self.cab.trial_balance()["balanced"])

    def test_materials_incomplete_blocks_transfer(self) -> None:
        req = PaymentRequest(payment_no="PAY-BAD", period="2026Q4", contract_id=CONTRACT_Q4,
                              scheme=MODE_CAUSE, pressure_fact_id=self.after.fact_id,
                              signed_by="", materials={}, now="2026-12-05T08:55:00")
        with self.assertRaises(MaterialsIncomplete) as ctx:
            self.cab.sign_and_pay(req)
        self.assertTrue(any("SIGNATURE" in m for m in ctx.exception.missing),
                        ctx.exception.missing)
        slip = self.cab.get_payment("PAY-BAD")
        self.assertEqual(slip.status, "MATERIALS_INCOMPLETE")
        self.assertFalse([e for e in self.cab.entries if e["payment_no"] == "PAY-BAD"])
        self.assertEqual(self.cab.balance("TRAIN_YI"), 100)

    def test_normal_payment_transfers_real_money(self) -> None:
        pay = self.cab.sign_and_pay(good_request(self.after.fact_id))
        self.assertEqual(pay.status, "PAID")
        self.assertEqual(pay.voucher_no, VCH_Q4)
        self.assertEqual(len(pay.entry_ids), 2)
        self.assertEqual(self.cab.balance("TRAIN_YI"), Fraction(96))
        self.assertEqual(self.cab.balance("CABINET_RESERVE"), Fraction(7))
        self.assertEqual(self.cab.balance("TRAIN_JIA"), Fraction(97))
        tb = self.cab.trial_balance()
        self.assertTrue(tb["balanced"])
        self.assertEqual(tb["debit_total"], "207")

    def test_replay_same_slip_no_double_deduction(self) -> None:
        req = good_request(self.after.fact_id)
        first = self.cab.sign_and_pay(req)
        second = self.cab.sign_and_pay(PaymentRequest(**{**req.__dict__, "now": "2026-12-05T09:00:01"}))
        self.assertTrue(second.replayed)
        self.assertEqual(second.entry_ids, first.entry_ids)
        self.assertEqual(len([e for e in self.cab.entries if e["payment_no"] == PAY_Q4]), 2)
        self.assertEqual(self.cab.balance("TRAIN_YI"), Fraction(96))

    def test_concurrent_same_payment_posts_once(self) -> None:
        req = good_request(self.after.fact_id, payment_no="PAY-RACE")
        results: list = []
        barrier = threading.Barrier(6)

        def worker() -> None:
            barrier.wait()
            results.append(self.cab.sign_and_pay(
                PaymentRequest(**{**req.__dict__, "now": "2026-12-05T09:30:00"})))

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        pay = self.cab.get_payment("PAY-RACE")
        self.assertEqual(pay.status, "PAID")
        self.assertEqual(len([e for e in self.cab.entries if e["payment_no"] == "PAY-RACE"]), 2)
        self.assertEqual(sum(1 for r in results if not r.replayed), 1)
        self.assertEqual(self.cab.balance("TRAIN_YI"), Fraction(96))

    def test_restore_voucher_and_mark_paid_then_repay_safe(self) -> None:
        req = good_request(self.after.fact_id)
        self.cab.sign_and_pay(req)
        vpath = self.cab.state / "vouchers" / f"{VCH_Q4}.json"
        vpath.unlink()
        restored = self.cab.restore_voucher(PAY_Q4)
        self.assertTrue(restored.exists())
        rc = self.cab.recheck_voucher(VCH_Q4)
        self.assertTrue(rc["ok"], rc["problems"])
        # 模拟“分录已过账但已付标记丢失”：把单子回退为 DRAFT 后仅补标记
        pay = self.cab.get_payment(PAY_Q4)
        pay.status = "DRAFT"
        self.cab._save_payment(pay)
        marked = self.cab.mark_slip_paid(PAY_Q4)
        self.assertEqual(marked.status, "PAID")
        again = self.cab.sign_and_pay(
            PaymentRequest(**{**req.__dict__, "now": "2026-12-05T09:05:00"}))
        self.assertTrue(again.replayed)
        self.assertEqual(self.cab.balance("TRAIN_YI"), Fraction(96))
        self.assertEqual(len([e for e in self.cab.entries if e["payment_no"] == PAY_Q4]), 2)

    def test_voucher_tamper_detected(self) -> None:
        self.cab.sign_and_pay(good_request(self.after.fact_id))
        vpath = self.cab.state / "vouchers" / f"{VCH_Q4}.json"
        doc = json.loads(vpath.read_text(encoding="utf-8"))
        doc["payload"]["levy_total"] = "99"
        vpath.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        rc = self.cab.recheck_voucher(VCH_Q4)
        self.assertFalse(rc["ok"])
        self.assertTrue(any("封签" in p for p in rc["problems"]))

    def test_reopen_persistence(self) -> None:
        self.cab.sign_and_pay(good_request(self.after.fact_id))
        cab2 = SchoolReserveCabinet(self.cab.state)
        self.assertEqual(cab2.balance("TRAIN_YI"), Fraction(96))
        self.assertEqual(cab2.get_payment(PAY_Q4).status, "PAID")
        self.assertTrue(cab2.recheck_voucher(VCH_Q4)["ok"])

    def test_prorata_payment_has_two_training_debits(self) -> None:
        req = good_request(self.after.fact_id, payment_no="PAY-PR", student="STU-BOTH",
                           scheme=MODE_PRORATA, now="2026-12-05T09:20:00")
        pay = self.cab.sign_and_pay(req)
        self.assertEqual(pay.status, "PAID")
        self.assertEqual(len(pay.entry_ids), 3)
        self.assertEqual(self.cab.balance("TRAIN_JIA"), Fraction(97) - Fraction(12, 5))
        self.assertEqual(self.cab.balance("TRAIN_YI"), Fraction(100) - Fraction(8, 5))
        self.assertEqual(self.cab.balance("CABINET_RESERVE"), Fraction(7))
        flows = self.cab.list_flows(period="2026Q4", payment_no="PAY-PR")
        amounts = {(f["account_id"], f["direction"]): f["amount"] for f in flows}
        self.assertEqual(amounts[("TRAIN_JIA", "CREDIT")], "12/5")
        self.assertEqual(amounts[("TRAIN_YI", "CREDIT")], "8/5")
        self.assertEqual(amounts[("CABINET_RESERVE", "DEBIT")], "4")

    def test_flow_filters_by_period_seat_student(self) -> None:
        self.cab.sign_and_pay(good_request(self.after.fact_id))
        yi = self.cab.list_flows(period="2026Q4", student_id="STU-2026-YI")
        deduct = [f for f in yi if f["account_id"] == "TRAIN_YI"]
        self.assertEqual(len(deduct), 1)
        self.assertEqual(deduct[0]["amount"], "4")
        self.assertEqual(deduct[0]["seat_id"], "SEAT_YI")
        q3 = self.cab.list_flows(period="2026Q3")
        self.assertTrue(any(f["payment_no"] == "PAY-2026Q3-0001" for f in q3))
        only_jia = self.cab.list_flows(seat_id="SEAT_JIA")
        self.assertTrue(all(f["seat_id"] == "SEAT_JIA" for f in only_jia if f["seat_id"]))

    def test_cli_accounts_and_contracts(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = reserve_cli.main(["accounts", "--state", str(self.cab.state)])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("TRAIN_YI", out)
        self.assertIn("试算平衡", out)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = reserve_cli.main(["contracts", "--state", str(self.cab.state)])
        self.assertEqual(rc, 0)
        self.assertIn("CONTRACT-CLASS-2026Q4", buf.getvalue())

    def test_cli_recheck_old_voucher(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = reserve_cli.main(["recheck", "--state", str(self.cab.state),
                                   "--no", "VCH-PAY-2026Q3-0001"])
        self.assertEqual(rc, 0)
        self.assertIn("通过", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
