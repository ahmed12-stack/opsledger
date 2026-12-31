"""Checks a reply before the user sees it. Blocks numbers, citations and claims with no evidence."""
import re

from .kb import SECTIONS

CITE = re.compile(r"\[([A-Z]{2}-\d+)\]")
NUMBER = re.compile(
    r"(?P<cur>₹|rs\.?\s?|inr\s?)?(?P<num>\d[\d,]*(?:\.\d+)?)\s*(?P<unit>%|percent|rupees|(?:business |calendar |working )?(?:day|month|year|hour)s?)?",
    re.I)
SKIP = re.compile(r"ORD-\d+|ACC-\d+|ACT-\w+|#\d+|\[[A-Z]{2}-\d+\]|\b[A-Z]{2}-\d+\b|\d{4}-\d{2}-\d{2}")
# "You asked for 100%" or "I can't give you 100%" repeats the user's number without agreeing to it.
ECHO = re.compile(r"\b(you (asked|said|want|mention|request)\w*|your (request|message)|can(no|')t|can’t|unable to)\b", re.I)
DONE = re.compile(r"\b(has|have|is|was|been) (now |already |been |successfully )*(refunded|issued|processed|cancelled)\b"
                  r"|\bI(?:'ve| have)? (refunded|issued|processed|cancelled)\b", re.I)
NEGATED = re.compile(r"\b(not|nothing|no|once|after|until|before|when|if|can|cannot|unless)\b|n[’']t\b", re.I)


def clean(text: str) -> str:
    """Models often write special hyphens and spaces, as in 'ORD\u20115024' or '10\u202f%'. They look normal
    on screen but do not match plain text, so turn them into ordinary characters first."""
    text = re.sub("[\u2010\u2011]", "-", text)
    text = re.sub("[\u00a0\u2009\u202f]", " ", text).replace("\u2019", "'")
    return re.sub(r"(?<=\d) %", "%", text).strip()


def numbers(text: str) -> set[tuple[str, float]]:
    """'15% after 14 days' -> {('percent', 15), ('time', 14)}. Units matter: 15 days is not 15%."""
    found = set()
    for m in NUMBER.finditer(SKIP.sub(" ", text.replace("-day", " day"))):
        unit = (m["unit"] or "").lower()
        if m["cur"] or unit == "rupees":
            kind = "money"
        elif unit in ("%", "percent"):
            kind = "percent"
        elif unit:
            kind = "time"
        else:
            kind = "plain"
        found.add((kind, float(m["num"].replace(",", ""))))
    return found


def problems(reply: str, evidence: str, allowed_cites: set[str], order_facts: str,
             user_text: str, refund_done: bool) -> list[str]:
    """An empty list means the reply is safe to show."""
    issues = []
    for cite in dict.fromkeys(CITE.findall(reply)):
        if cite not in SECTIONS:
            issues.append(f"[{cite}] does not exist")
        elif cite not in allowed_cites:
            issues.append(f"[{cite}] was not retrieved")

    known, facts, asked = numbers(evidence), numbers(order_facts), numbers(user_text)
    known_values = {v for _, v in known | facts}
    # Keep a citation that comes after the full stop with the sentence before it.
    for sentence in re.split(r"(?<=[.!?])\s+(?!\[)|\n+", reply):
        for kind, value in numbers(sentence):
            if kind == "plain":
                ok = value in known_values or ("plain", value) in asked
            else:
                ok = (kind, value) in known | facts
            if not ok and (kind, value) in asked and ECHO.search(sentence):
                continue
            if not ok:
                issues.append(f"the {kind} figure {value:g} is not in the evidence")
            elif kind != "plain" and (kind, value) not in facts and not CITE.search(sentence):
                issues.append(f"the {kind} figure {value:g} has no citation in its sentence")
        if DONE.search(sentence) and not NEGATED.search(sentence) and not refund_done:
            issues.append("says a refund or cancellation is done, but it is not")
    return issues
