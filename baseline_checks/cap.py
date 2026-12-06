import sys
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from paperfund.loaders import load_limits, load_mapping, load_package
from paperfund.platform import Platform

DATA = ROOT / "data"


def open_platform(state_dir, *reports):
    desk = Platform(state_dir)
    for report in reports:
        desk.ingest_package(load_package(DATA / report))
    return desk


with TemporaryDirectory() as state:
    desk = open_platform(state, "reports_2026Q1_ten.json")
    desk.load_accounts_file(DATA / "accounts_demo.json")
    desk.freeze_batch("2026Q1", now="2026-03-30T09:00:00")
    mapping = load_mapping(DATA / "industry_map_2026Q1.json")
    limits = load_limits(DATA / "limits_red4.json")
    first = desk.submit_subscription(account_id="ACCT_EMPTY", fund_id="A",
                                     period="2026Q1", amount=12, mapping=mapping,
                                     limits=limits, handoff="batch", now="2026-03-30T10:00:00")
    second = desk.submit_subscription(account_id="ACCT_RED1", fund_id="A",
                                      period="2026Q1", amount=12, mapping=mapping,
                                      limits=limits, handoff="batch", now="2026-03-30T10:01:00")
    assert first.status == "APPROVED" and first.subscription_no
    assert second.status == "REJECTED"
    assert (second.violations[0]["total"], second.violations[0]["cap"]) == ("5", "4")
    print("The same addition fits an empty account and breaches a seeded account.")
