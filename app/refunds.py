"""The refund executor. A refund happens only here, and only after a person clicks approve.

Steps: claim the order, recall the parcel if needed, pay, then record the result.
If paying fails, undo the recall and tell a person. Nothing is left half done in silence.
"""
import json
import sqlite3
import time
import uuid

from . import rules
from .config import BACKOFF_SECONDS, GATEWAY_ATTEMPTS, TODAY
from .db import add_escalation, money
from .gateway import CHAOS_FAULTS, Gateway, Timeout, Unavailable


def propose(con, order_id: str, reason: rules.Reason) -> tuple[rules.Eligibility | None, dict | None]:
    """Run the rules and, if they allow it, queue ONE action for a person to approve."""
    # A new request closes any older pop-up first, even if the new one turns out not to be allowed.
    con.execute("UPDATE actions SET status='superseded' WHERE status='pending'")
    verdict = rules.check(con, order_id, reason)
    if verdict is None or verdict.decision != "eligible":
        return verdict, None
    action = {"id": "ACT-" + uuid.uuid4().hex[:8], "order_id": order_id, "reason": verdict.reason,
              "amount_paise": verdict.refund_paise}
    con.execute("INSERT INTO actions (id,order_id,reason,amount_paise,status) VALUES (?,?,?,?,'pending')",
                tuple(action.values()))
    return verdict, action


def reject(con, action_id: str) -> bool:
    return con.execute("UPDATE actions SET status='rejected' WHERE id=? AND status='pending'",
                       (action_id,)).rowcount == 1


def _claim(con, action_id: str):
    """Atomically take the action. Only one caller can win, even on a double click."""
    con.execute("BEGIN IMMEDIATE")
    try:
        a = con.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
        if a is None or a["status"] != "pending":
            con.execute("ROLLBACK")
            return a, None, None
        # The order may have changed since the pop-up appeared, so run the rules again.
        verdict = rules.check(con, a["order_id"], a["reason"])
        if verdict is None or verdict.decision != "eligible" or verdict.refund_paise != a["amount_paise"]:
            con.execute("UPDATE actions SET status='rejected' WHERE id=?", (action_id,))
            con.execute("COMMIT")
            return a, None, "changed"
        failed = con.execute("SELECT COUNT(*) FROM refunds WHERE order_id=?", (a["order_id"],)).fetchone()[0]
        key = f"refund-{a['order_id']}-{failed + 1}"
        con.execute("INSERT INTO refunds (order_id,amount_paise,reason,status,idempotency_key,created_on) "
                    "VALUES (?,?,?,'processing',?,?)",
                    (a["order_id"], a["amount_paise"], a["reason"], key, TODAY.isoformat()))
        con.execute("UPDATE actions SET status='executing' WHERE id=?", (action_id,))
        con.execute("COMMIT")
        return a, key, None
    except sqlite3.IntegrityError:            # the unique index caught a second live refund
        con.execute("ROLLBACK")
        return a, None, "changed"


def execute(con, action_id: str, chaos: bool = False, gateway: Gateway | None = None) -> dict:
    """Returns {status, message, steps}. Safe to call twice with the same action."""
    a, key, problem = _claim(con, action_id)
    if a is None:
        return {"status": "not_found", "message": "That approval does not exist.", "steps": []}
    if problem:
        return {"status": "refused", "message": "The order changed after this approval was created, "
                                                "so nothing was refunded. Please ask again.", "steps": []}
    if key is None:
        if a["status"] == "done":
            return {**json.loads(a["result_json"]), "replayed": True}
        words = {"executing": "This refund is already being processed.",
                 "rejected": "This request was declined, so nothing was refunded.",
                 "superseded": "A newer request replaced this one, so nothing was refunded."}
        return {"status": a["status"], "message": words[a["status"]], "steps": []}

    gateway = gateway or Gateway(con, CHAOS_FAULTS if chaos else {})
    steps: list[dict] = []
    try:
        result = _run(con, a, key, gateway, steps)
    except Exception as err:                  # a bug or crash must still reach a person
        if con.in_transaction:
            con.execute("ROLLBACK")
        con.execute("UPDATE refunds SET status='needs_review' WHERE idempotency_key=?", (key,))
        ticket = add_escalation(con, a["order_id"], "payments", f"Unexpected error during {key}: {type(err).__name__}")
        result = {"status": "needs_review", "message": f"Something went wrong part way. The order is locked and "
                                                       f"the payments team has it as ticket #{ticket}."}
    result["steps"] = steps
    con.execute("UPDATE actions SET status='done', result_json=? WHERE id=?", (json.dumps(result), action_id))
    return result


def _run(con, a, key: str, gateway: Gateway, steps: list) -> dict:
    order_id, amount = a["order_id"], a["amount_paise"]
    before = con.execute("SELECT o.status AS order_status, s.status AS ship_status FROM orders o "
                         "JOIN shipments s ON s.order_id=o.id WHERE o.id=?", (order_id,)).fetchone()

    recalled = before["ship_status"] in ("not_shipped", "in_transit")
    if recalled:
        con.execute("UPDATE shipments SET status='recalled' WHERE order_id=?", (order_id,))
        steps.append({"step": "cancel shipment", "result": "ok"})

    paid = _pay_with_retries(order_id, key, amount, gateway, steps)

    if paid is None:      # cannot tell whether money moved: do not guess, do not retry, lock it
        con.execute("UPDATE refunds SET status='needs_review' WHERE idempotency_key=?", (key,))
        ticket = add_escalation(con, order_id, "payments", f"Cannot confirm whether {key} was paid. Order locked.")
        return {"status": "needs_review", "message": f"I could not confirm whether the {money(amount)} refund went through. "
                f"The order is locked so it cannot be paid twice, and the payments team has it as ticket #{ticket}."}

    if paid is False:     # definitely not paid: put everything back
        con.execute("BEGIN IMMEDIATE")
        con.execute("UPDATE refunds SET status='failed' WHERE idempotency_key=?", (key,))
        if recalled:
            con.execute("UPDATE shipments SET status=? WHERE order_id=?", (before["ship_status"], order_id))
            steps.append({"step": "undo: restore shipment", "result": "ok"})
        ticket = add_escalation(con, order_id, "payments", f"Refund {key} of {money(amount)} failed after retries.")
        con.execute("COMMIT")
        undone = " I also undid the shipment cancellation, so the parcel is still on its way." if recalled else ""
        return {"status": "failed", "message": f"The payment service did not respond, so no money was refunded for {order_id}."
                f"{undone} The payments team has it as ticket #{ticket}."}

    con.execute("BEGIN IMMEDIATE")
    con.execute("UPDATE refunds SET status='succeeded' WHERE idempotency_key=?", (key,))
    con.execute("UPDATE orders SET status=? WHERE id=?", ("cancelled" if recalled else "refunded", order_id))
    con.execute("COMMIT")
    return {"status": "succeeded", "message": f"Done. {money(amount)} was refunded for {order_id}"
            f"{' and the shipment was cancelled' if recalled else ''}. It should arrive in 5 to 7 business days [PM-2]."}


def _pay_with_retries(order_id, key, amount, gateway, steps) -> bool | None:
    """True = paid, False = definitely not paid, None = cannot tell."""
    for attempt in range(1, GATEWAY_ATTEMPTS + 1):
        try:
            gateway.refund(order_id, key, amount)
            steps.append({"step": f"refund, try {attempt}", "result": "ok"})
            return True
        except (Unavailable, Timeout) as err:
            steps.append({"step": f"refund, try {attempt}", "result": str(err)})
            if attempt < GATEWAY_ATTEMPTS:
                time.sleep(BACKOFF_SECONDS * 2 ** (attempt - 1))
    # A timeout does not mean "not paid". Ask the payment service before undoing anything.
    try:
        if gateway.was_paid(order_id, key):
            steps.append({"step": "check payment status", "result": "it was paid after all"})
            return True
        if not gateway.void(key):
            return True
        steps.append({"step": "check payment status", "result": "not paid; key blocked"})
        return False
    except (Unavailable, Timeout) as err:
        steps.append({"step": "check payment status", "result": str(err)})
        return None
