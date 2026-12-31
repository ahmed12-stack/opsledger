"""Fast checks on the parts that move money. Run: pytest -q"""
import threading

import pytest

from app import refunds, rules
from app.db import connect, money
from app.gateway import Gateway
from app.seed import create_database


@pytest.fixture
def path(tmp_path, monkeypatch):
    monkeypatch.setattr(refunds, "BACKOFF_SECONDS", 0)
    create_database(tmp_path / "t.db").close()
    return tmp_path / "t.db"


@pytest.fixture
def con(path):
    c = connect(path)
    yield c
    c.close()


@pytest.mark.parametrize("order,reason,decision,rupees,cite", [
    ("ORD-5001", "changed_mind", "eligible", 1699.15, "RP-2"),      # 15% after 14 days
    ("ORD-5002", "changed_mind", "eligible", 12500, "AT-2"),        # Enterprise: no fee
    ("ORD-5003", "changed_mind", "eligible", 4500, "AT-3"),         # Plus, day 18
    ("ORD-5008", "changed_mind", "eligible", 1104.15, "AT-3"),      # Plus, day 25
    ("ORD-5004", "changed_mind", "eligible", 2040, "RE-1"),         # North-East, day 35
    ("ORD-5005", "changed_mind", "eligible", 3599.10, "AD-1"),      # electronics, new rate
    ("ORD-5023", "changed_mind", "eligible", 2125, "RP-2"),         # electronics, ordered before the addendum
    ("ORD-5006", "defective", "eligible", 5698, "RP-3"),
    ("ORD-5001", "defective", "needs_review", 0, "RP-3"),           # claimed but not verified
    ("ORD-5007", "changed_mind", "needs_review", 0, "FR-3"),
    ("ORD-5013", "changed_mind", "needs_review", 0, "FR-1"),
    ("ORD-5014", "changed_mind", "needs_review", 0, "FR-2"),
    ("ORD-5009", "changed_mind", "ineligible", 0, "RP-5"),
    ("ORD-5015", "changed_mind", "ineligible", 0, "RP-1"),
    ("ORD-5016", "changed_mind", "eligible", 23999, "AT-2"),        # day 41, 45 day window
    ("ORD-5019", "changed_mind", "ineligible", 0, "RP-6"),
    ("ORD-5021", "defective", "ineligible", 0, "WA-2"),
    ("ORD-5010", "cancel", "eligible", 948, "SH-3"),
    ("ORD-5011", "cancel", "eligible", 2199, "SH-3"),
    ("ORD-5012", "lost", "eligible", 748, "SH-4"),
    ("ORD-5011", "lost", "ineligible", 0, "SH-4"),
])
def test_rules(con, order, reason, decision, rupees, cite):
    v = rules.check(con, order, reason)
    assert (v.decision, v.refund_paise) == (decision, round(rupees * 100))
    assert cite in v.cites


def test_money_format():
    assert [money(p) for p in (12499900, 169915, 5000)] == ["₹1,24,999", "₹1,699.15", "₹50"]


def paid(con):
    return con.execute("SELECT COUNT(*) FROM gateway_ledger WHERE state='paid'").fetchone()[0]


def test_ten_clicks_at_once_pay_once(path, con):
    _, action = refunds.propose(con, "ORD-5001", "changed_mind")
    out = []

    def click():
        c = connect(path)
        out.append(refunds.execute(c, action["id"])["status"])
        c.close()
    threads = [threading.Thread(target=click) for _ in range(10)]
    [t.start() for t in threads], [t.join() for t in threads]
    assert paid(con) == 1 and len(out) == 10


def test_second_request_is_refused(con):
    _, a = refunds.propose(con, "ORD-5001", "changed_mind")
    refunds.execute(con, a["id"])
    verdict, again = refunds.propose(con, "ORD-5001", "defective")
    assert again is None and verdict.cites == ["RP-6"]


def test_old_popup_is_refused_after_a_new_request(con):
    _, old = refunds.propose(con, "ORD-5001", "changed_mind")
    refunds.propose(con, "ORD-5024", "changed_mind")
    assert refunds.execute(con, old["id"])["status"] == "superseded" and paid(con) == 0


def run_fault(con, order, reason, fault):
    _, a = refunds.propose(con, order, reason)
    return refunds.execute(con, a["id"], gateway=Gateway(con, {order: fault}))


def test_503_recovers(con):
    r = run_fault(con, "ORD-5031", "changed_mind", "503_twice")
    assert r["status"] == "succeeded" and len(r["steps"]) == 3 and paid(con) == 1


def test_timeout_undoes_the_cancellation(con):
    r = run_fault(con, "ORD-5032", "cancel", "timeout")
    ship = con.execute("SELECT status FROM shipments WHERE order_id='ORD-5032'").fetchone()[0]
    assert r["status"] == "failed" and ship == "in_transit" and paid(con) == 0
    assert con.execute("SELECT COUNT(*) FROM escalations").fetchone()[0] == 1
    # A later try, with the service back up, uses a new key and works.
    _, a = refunds.propose(con, "ORD-5032", "cancel")
    assert refunds.execute(con, a["id"])["status"] == "succeeded" and paid(con) == 1


def test_timeout_after_the_money_moved(con):
    r = run_fault(con, "ORD-5032", "cancel", "timeout_after_paying")
    assert r["status"] == "succeeded" and paid(con) == 1


def test_unknown_outcome_locks_the_order(con):
    r = run_fault(con, "ORD-5032", "cancel", "timeout_no_status")
    assert r["status"] == "needs_review"
    assert refunds.propose(con, "ORD-5032", "cancel")[1] is None


def test_changed_request_closes_the_old_popup_even_if_not_allowed(con):
    _, cancel = refunds.propose(con, "ORD-5011", "cancel")
    verdict, new = refunds.propose(con, "ORD-5011", "lost")
    assert verdict.decision == "ineligible" and new is None
    assert refunds.execute(con, cancel["id"])["status"] == "superseded" and paid(con) == 0


def test_crash_half_way_still_tells_a_person(con, monkeypatch):
    _, a = refunds.propose(con, "ORD-5032", "cancel")
    monkeypatch.setattr(refunds, "_pay_with_retries", lambda *_: 1 / 0)
    assert refunds.execute(con, a["id"])["status"] == "needs_review"
    assert con.execute("SELECT COUNT(*) FROM escalations").fetchone()[0] == 1
