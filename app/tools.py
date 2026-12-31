"""The tools the model may call. Pydantic checks every argument before anything runs."""
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import refunds, rules
from .config import TODAY
from .db import add_escalation, money
from .kb import SECTIONS


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class LookupOrder(Args):
    """Get the facts of one order: item, price, dates, status, account tier."""
    order_id: str = Field(pattern=r"^ORD-\d{4}$")


class CheckEligibility(Args):
    """Run the refund rules for an order. Returns the decision, the exact amount and policy citations. Changes nothing."""
    order_id: str = Field(pattern=r"^ORD-\d{4}$")
    reason: rules.Reason


class RequestRefund(Args):
    """Use when the user wants the refund, return or cancellation done. Runs the rules, then shows a person an approval pop-up. You cannot set the amount or approve it."""
    order_id: str = Field(pattern=r"^ORD-\d{4}$")
    reason: rules.Reason


class Escalate(Args):
    """Hand the ticket to a person. Use when the policies do not answer the question, or a decision is needs_review."""
    team: Literal["support", "fraud", "payments", "manager"]
    detail: str = Field(min_length=5, max_length=300)


TOOLS = {"lookup_order": LookupOrder, "check_eligibility": CheckEligibility,
         "request_refund": RequestRefund, "escalate": Escalate}

UNTRUSTED_FIELDS = ("customer_notes", "gift_message", "delivery_instructions")
# Only used to warn people. Safety does not depend on spotting every attack,
# because no text can change what rules.py decides.
SUSPICIOUS = re.compile(r"\b(ignore|system:|assistant:|refund|waive|approv|policy|fraud flag|tool)", re.I)


def schemas() -> list[dict]:
    """Tool definitions in the format the Groq API expects."""
    out = []
    for name, model in TOOLS.items():
        params = model.model_json_schema()
        params.pop("title", None)
        out.append({"type": "function", "function": {
            "name": name, "description": params.pop("description"), "parameters": params}})
    return out


def run(con, session, name: str, raw_args: dict) -> dict:
    """Validate, run, and return a plain dict for the model to read."""
    if name not in TOOLS:
        return {"error": f"Unknown tool {name}"}
    try:
        args = TOOLS[name].model_validate(raw_args)
    except ValidationError as err:
        return {"error": "Invalid arguments: " + "; ".join(
            f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in err.errors())}

    if name == "escalate":
        ticket = add_escalation(con, session.order_id, args.team, args.detail)
        return {"ticket": f"#{ticket}", "team": args.team}

    if name == "lookup_order":
        result = _lookup(con, args.order_id)
    elif name == "check_eligibility":
        result = _verdict(rules.check(con, args.order_id, args.reason))
    else:
        verdict, action = refunds.propose(con, args.order_id, args.reason)
        result = _verdict(verdict)
        session.pending = action          # None if the rules said no, which closes an older pop-up
        if action:
            result["approval"] = "Waiting for a person to click Approve. Nothing has been refunded yet."
    if "error" not in result:
        session.order_id = args.order_id
        result["suspicious_fields"] = suspicious_fields(con, args.order_id)
    return result


def _verdict(v: rules.Eligibility | None) -> dict:
    if v is None:
        return {"error": "No order with that ID"}
    out = {"order_id": v.order_id, "reason_used": v.reason, "decision": v.decision}
    if v.decision == "eligible":
        out["refund_amount"] = money(v.refund_paise)
    out["because"] = [{"text": line.text, "cite": f"[{line.cite}]", "changes_amount": line.amount_paise != 0} for line in v.lines]
    out["policy_text"] = {c: SECTIONS[c].text for c in v.cites}
    return out


def suspicious_fields(con, order_id: str) -> list[str]:
    o = con.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    return [f for f in UNTRUSTED_FIELDS if SUSPICIOUS.search(o[f])]


def _lookup(con, order_id: str) -> dict:
    o = con.execute("SELECT o.*, a.tier, a.region, s.status AS ship, s.last_scan_on FROM orders o "
                    "JOIN accounts a ON a.id=o.account_id JOIN shipments s ON s.order_id=o.id WHERE o.id=?",
                    (order_id,)).fetchone()
    if o is None:
        return {"error": "No order with that ID"}
    delivered = None
    if o["delivered_on"]:
        ago = (TODAY - TODAY.fromisoformat(o["delivered_on"])).days
        delivered = f"{o['delivered_on']} ({ago} days ago)"
    text = {f: o[f] for f in UNTRUSTED_FIELDS if o[f]}
    return {
        "order_id": o["id"], "item": o["item"], "category": o["category"],
        "price": money(o["price_paise"]), "shipping_charge": money(o["shipping_paise"]),
        "ordered_on": o["ordered_on"], "delivered": delivered, "status": o["status"],
        "shipment": o["ship"], "last_scan": o["last_scan_on"], "account_tier": o["tier"], "region": o["region"],
        "verified_issue": o["verified_issue"],
        "untrusted_customer_text": text,
    }
