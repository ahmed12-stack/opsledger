"""Pretend payment company and courier, plus the faults that Chaos Mode switches on.

The payment company keeps its own ledger by idempotency key: the same key is
never paid twice, no matter how many times we call.
"""
import time
from dataclasses import dataclass, field

from .seed import CHAOS_503_ORDER, CHAOS_TIMEOUT_ORDER


class Unavailable(Exception):
    """503: the service said it is down. Nothing happened."""


class Timeout(Exception):
    """No answer. The payment may or may not have gone through."""


# order ID -> fault: used only when Chaos Mode is on
CHAOS_FAULTS = {CHAOS_503_ORDER: "503_twice", CHAOS_TIMEOUT_ORDER: "timeout"}


@dataclass
class Gateway:
    con: object
    faults: dict = field(default_factory=dict)
    calls: dict = field(default_factory=dict)

    def refund(self, order_id: str, key: str, amount_paise: int) -> None:
        self.calls[order_id] = self.calls.get(order_id, 0) + 1
        fault = self.faults.get(order_id)
        if fault == "503_twice" and self.calls[order_id] <= 2:
            raise Unavailable("503 Service Unavailable")
        if fault in ("timeout", "timeout_no_status"):
            time.sleep(0.2)
            raise Timeout("No reply from the payment service")
        row = self.con.execute("SELECT state FROM gateway_ledger WHERE idempotency_key=?", (key,)).fetchone()
        if row and row["state"] == "void":
            raise Unavailable("This key was cancelled")
        self.con.execute("INSERT OR IGNORE INTO gateway_ledger VALUES (?,?,'paid')", (key, amount_paise))
        if fault == "timeout_after_paying":      # worst case: paid, but the reply was lost
            raise Timeout("No reply from the payment service")

    def was_paid(self, order_id: str, key: str) -> bool:
        if self.faults.get(order_id) == "timeout_no_status":
            raise Unavailable("Status check is down")
        row = self.con.execute("SELECT state FROM gateway_ledger WHERE idempotency_key=?", (key,)).fetchone()
        return bool(row and row["state"] == "paid")

    def void(self, key: str) -> bool:
        """Block this key for good, so a late request cannot pay after we have undone the rest.
        Returns False if the money had already gone out."""
        self.con.execute("INSERT OR IGNORE INTO gateway_ledger VALUES (?,0,'void')", (key,))
        row = self.con.execute("SELECT state FROM gateway_ledger WHERE idempotency_key=?", (key,)).fetchone()
        return row["state"] == "void"
