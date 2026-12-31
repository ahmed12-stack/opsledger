"""The eligibility engine. Every date window, tier rule and refund sum is worked out here.

The language model never sees this logic and cannot change its result. It can only
pass in an order ID and a reason.
"""
from datetime import date, timedelta
from typing import Literal

from pydantic import BaseModel

from .config import TODAY
from .db import money

Reason = Literal["changed_mind", "defective", "wrong_item", "cancel", "lost"]
Decision = Literal["eligible", "ineligible", "needs_review"]

NON_RETURNABLE = {"gift_card", "perishable", "personalised"}
HIGH_VALUE_PAISE = 50_000 * 100
ADDENDUM_START = date(2026, 11, 1)


class Line(BaseModel):
    """One step of the reasoning, with the policy section it comes from."""
    text: str
    cite: str
    amount_paise: int = 0


class Eligibility(BaseModel):
    order_id: str
    reason: Reason
    decision: Decision
    refund_paise: int = 0
    lines: list[Line]

    @property
    def cites(self) -> list[str]:
        return list(dict.fromkeys(line.cite for line in self.lines))


def check(con, order_id: str, reason: Reason, today: date = TODAY) -> Eligibility | None:
    """Returns None when the order does not exist."""
    o = con.execute("SELECT o.*, a.tier, a.region, a.fraud_flag, s.status AS ship_status, s.last_scan_on "
                    "FROM orders o JOIN accounts a ON a.id=o.account_id JOIN shipments s ON s.order_id=o.id "
                    "WHERE o.id=?", (order_id,)).fetchone()
    if o is None:
        return None

    # A delivered order cannot be cancelled, and an undelivered one cannot be returned.
    if o["status"] == "delivered" and reason == "cancel":
        reason = "changed_mind"
    elif o["status"] in ("processing", "in_transit") and reason != "lost":
        reason = "cancel"

    def result(decision: Decision, lines: list[Line], paise: int = 0) -> Eligibility:
        return Eligibility(order_id=order_id, reason=reason, decision=decision, refund_paise=paise, lines=lines)

    # 1. Checks that stop everything else.
    used = con.execute("SELECT status FROM refunds WHERE order_id=? AND status!='failed'", (order_id,)).fetchone()
    if used or o["status"] in ("refunded", "cancelled"):
        return result("ineligible", [Line(text="This order already has a refund on record.", cite="RP-6")])
    if o["fraud_flag"]:
        return result("needs_review", [Line(text="The account has a fraud flag, so the fraud team must review it.", cite="FR-1")])
    recent = con.execute(
        "SELECT COUNT(*) FROM refunds r JOIN orders x ON x.id=r.order_id WHERE x.account_id=? "
        "AND r.status='succeeded' AND r.created_on>=?",
        (o["account_id"], (today - timedelta(days=90)).isoformat())).fetchone()[0]
    if recent >= 3:
        return result("needs_review", [Line(text=f"The account has {recent} refunds in the last 90 days.", cite="FR-2")])

    price, shipping = o["price_paise"], o["shipping_paise"]
    price_line = Line(text=f"Item price paid: {money(price)}.", cite="PR-1", amount_paise=price)

    # 2. Work out the refund for this kind of request.
    if reason == "cancel":
        lines = [price_line]
        if o["ship_status"] == "not_shipped":
            lines.append(Line(text=f"Not shipped yet, so the {money(shipping)} shipping charge is refunded too.",
                              cite="SH-3", amount_paise=shipping))
        else:
            lines.append(Line(text=f"Already in transit: the shipment is recalled and the {money(shipping)} "
                                   "shipping charge is not refunded.", cite="SH-3"))
    elif reason == "lost":
        if o["ship_status"] != "in_transit":
            return result("ineligible", [Line(text="The parcel is not in transit, so it does not count as lost.", cite="SH-4")])
        quiet = (today - date.fromisoformat(o["last_scan_on"])).days
        if quiet < 7:
            return result("ineligible", [Line(text=f"The last carrier scan was {quiet} day{'' if quiet == 1 else 's'} ago, "
                                                   "and a parcel counts as lost only after 7 days without one.", cite="SH-4")])
        lines = [price_line, Line(text=f"No carrier scan for {quiet} days, so it counts as lost and the "
                                       f"{money(shipping)} shipping charge is refunded.", cite="SH-4", amount_paise=shipping)]
    else:
        lines = _delivered_return(o, reason, today, price_line)
        if isinstance(lines, tuple):          # (decision, lines): stopped early
            return result(lines[0], lines[1])

    # 3. Add it up, then apply the high-value check to the real total.
    total = sum(line.amount_paise for line in lines)
    if total > HIGH_VALUE_PAISE:
        lines.append(Line(text=f"The refund would be {money(total)}, above the ₹50,000 limit, so a manager must review it.", cite="FR-3"))
        return result("needs_review", lines)
    return result("eligible", lines, total)


def _delivered_return(o, reason: Reason, today: date, price_line: Line):
    days = (today - date.fromisoformat(o["delivered_on"])).days
    price, shipping = o["price_paise"], o["shipping_paise"]
    issue_ok = o["verified_issue"] is not None and o["verified_issue"] == reason

    # Return window: the longest one that applies (RP-7).
    window, cite = 30, "RP-1"
    if o["region"] == "North-East":
        window, cite = 40, "RE-1"
    if o["tier"] == "Enterprise" and window < 45:
        window, cite = 45, "AT-2"
    if days > window:
        lines = [Line(text=f"Delivered {days} days ago, past the {window} day return window.", cite=cite)]
        if reason == "defective" and o["category"] in ("electronics", "appliances") and days <= 365:
            lines.append(Line(text="A defect found after the window goes through warranty: repair or replacement.", cite="WA-2"))
        return "ineligible", lines

    window_line = Line(text=f"Delivered {days} days ago, inside the {window} day return window.", cite=cite)
    if reason in ("defective", "wrong_item"):
        if not issue_ok:
            return "needs_review", [window_line, Line(
                text="Support has not verified this problem yet, so a person must check photos first.", cite="RP-3")]
        return [window_line, price_line, Line(
            text=f"The problem is verified: no restocking fee, and the {money(shipping)} shipping charge is refunded.",
            cite="RP-3", amount_paise=shipping)]

    # From here on it is a change of mind.
    if o["category"] in NON_RETURNABLE:
        return "ineligible", [Line(text=f"This item type ({o['category'].replace('_', ' ')}) cannot be returned for a change of mind.", cite="RP-5")]

    lines = [window_line, price_line]
    fee_after, fee_cite = (21, "AT-3") if o["tier"] == "Plus" else (14, "RP-2")
    if o["tier"] == "Enterprise":
        lines.append(Line(text="Enterprise customers pay no restocking fee.", cite="AT-2"))
    elif days <= fee_after:
        lines.append(Line(text=f"No restocking fee, because the return is within {fee_after} days.", cite=fee_cite))
    else:
        percent, rate_cite = 15, "RP-2"
        if o["category"] == "electronics" and date.fromisoformat(o["ordered_on"]) >= ADDENDUM_START:
            percent, rate_cite = 10, "AD-1"
        fee = (price * percent + 50) // 100   # whole paise, halves rounded up
        if fee_cite == "AT-3":
            lines.append(Line(text=f"The return is after the {fee_after} day fee-free period for Plus.", cite="AT-3"))
        lines.append(Line(text=f"Restocking fee of {percent}%: {money(fee)} is deducted.", cite=rate_cite, amount_paise=-fee))
    if shipping:
        lines.append(Line(text=f"The {money(shipping)} shipping charge is not refunded on a change of mind.", cite="RP-4"))
    return lines
