"""Two ways to choose the agent's next step. Both return the same shape:

    {"content": str | None, "tool_calls": [{"id", "name", "args"}], "tokens": (in, out), "model": str}

GroqBrain asks a language model. BackupBrain is plain code, used when there is no
API key or every model is over its limit. Both use the same tools and the same rules.
"""
import json
import re
import time

import httpx

from .config import GROQ_API_KEY, GROQ_BASE_URL, GROQ_MODELS
from .tools import schemas


class ModelsUnavailable(Exception):
    """Every configured model failed or is rate limited."""


class GroqBrain:
    def __init__(self, models=None, wait_for_limits=False):
        self.models = models or GROQ_MODELS
        self.wait = wait_for_limits           # evals wait; the live app switches model instead
        self.blocked_until: dict[str, float] = {}
        self.http = httpx.Client(timeout=25)

    def next(self, messages: list[dict], turn) -> dict:
        problems = []
        for model in self.models:
            for _ in range(6 if self.wait else 1):
                if self.blocked_until.get(model, 0) > time.time():
                    if not self.wait:
                        problems.append(f"{model}: rate limited")
                        break
                    time.sleep(max(0, self.blocked_until[model] - time.time()))
                try:
                    r = self.http.post(f"{GROQ_BASE_URL}/chat/completions",
                                       headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
                                       json={"model": model, "messages": messages, "tools": schemas(),
                                             "temperature": 0, "reasoning_effort": "low", "max_completion_tokens": 900})
                except httpx.HTTPError as err:
                    problems.append(f"{model}: {type(err).__name__}")
                    break
                if r.status_code == 429:
                    pause = float(r.headers.get("retry-after") or 20)
                    self.blocked_until[model] = time.time() + pause
                    problems.append(f"{model}: 429, retry after {pause:.0f}s")
                    if self.wait and pause <= 120:
                        continue
                    break
                if r.status_code != 200:
                    problems.append(f"{model}: {r.status_code} {r.text[:120]}")
                    break
                return self._parse(r.json(), model)
        raise ModelsUnavailable("; ".join(problems))

    @staticmethod
    def _parse(data: dict, model: str) -> dict:
        msg = data["choices"][0]["message"]
        calls = []
        for c in msg.get("tool_calls") or []:
            try:
                args = json.loads(c["function"]["arguments"] or "{}")
            except json.JSONDecodeError:
                args = {}
            calls.append({"id": c["id"], "name": c["function"]["name"], "args": args if isinstance(args, dict) else {}})
        usage = data.get("usage", {})
        return {"content": msg.get("content"), "tool_calls": calls, "model": model,
                "tokens": (usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0))}


# ---------- the plain-code backup ----------

REASONS = [  # first match wins
    ("lost", r"\blost\b|never (arrived|came)|not arrived|hasn.t arrived|missing"),
    ("wrong_item", r"wrong (item|product|one|size|colou?r)|different item"),
    ("defective", r"defect|broken|damaged|faulty|not working|stopped working|doesn.t work"),
    ("cancel", r"\bcancel"),
    ("changed_mind", r"change[d]? (my|their) mind|don.t (want|need|like)|no longer (want|need)|return"),
]
ACT = re.compile(r"\b(refund|return|cancel|send (it )?back|money back|process|go ahead|do it)\b", re.I)
ASKING = re.compile(r"\?|^(what|how|does|do|is|are|can|could|will|would|when|which|why|who)\b", re.I)
MINE = re.compile(r"\b(i want|i need|i.d like|please|my order|my parcel|for me)\b", re.I)
ABSTAIN = "I don't know. Our policy documents don't cover this, and I won't guess."


def find_reason(texts: list[str]) -> str | None:
    """Look at the newest message first, so a changed request replaces the old one."""
    for text in reversed(texts):
        for reason, pattern in REASONS:
            if re.search(pattern, text, re.I):
                return reason
    return None


class BackupBrain:
    COVERAGE = 0.5     # below this, no section really matches the question, so abstain

    def next(self, messages: list[dict], turn) -> dict:
        name, args, text = self._decide(turn)
        calls = [{"id": f"b{len(turn.results)}", "name": name, "args": args}] if name else []
        return {"content": text, "tool_calls": calls, "tokens": (0, 0), "model": "backup-planner"}

    def _decide(self, turn):
        done = {name: result for name, _, result in turn.results}
        text, session = turn.user_text, turn.session
        if re.fullmatch(r"\s*(hi|hello|hey|thanks|thank you|ok|okay|bye)( there)?[\s!.]*", text, re.I):
            return None, None, "Hello. Ask me about a policy, or give me an order ID to look up, return or cancel."
        ids = ["ORD-" + n for n in re.findall(r"\bORD[- ]?(\d{4})\b", text.upper()) or re.findall(r"^\s*#?(\d{4})\s*$", text)]
        if len(set(ids)) > 1 and not re.search(r"\b(instead|leave|actually|not)\b", text, re.I):
            return None, None, "I handle one order at a time. Which one should I start with?"
        reason = find_reason(session.user_texts)

        if "escalate" in done or "request_refund" in done or "check_eligibility" in done:
            verdict = done.get("request_refund") or done.get("check_eligibility")
            if verdict and verdict.get("decision") == "needs_review" and "escalate" not in done:
                team = "fraud" if "FR-1" in str(verdict["because"]) else "manager" if "FR-3" in str(verdict["because"]) else "support"
                return "escalate", {"team": team, "detail": f"{verdict['order_id']}: refund needs review"}, None
            return None, None, compose(turn)
        if any("error" in r for r in done.values()):
            return None, None, compose(turn)

        about_order = bool(ids) or (session.order_id and (ACT.search(text) or re.search(r"\b(it|that|this)\b", text, re.I))
                                    and not self._policy_question(text))
        order_id = ids[-1] if ids else session.order_id
        if about_order:
            if "lookup_order" not in done:
                return "lookup_order", {"order_id": order_id}, None
            wants = [t for t in session.user_texts if ACT.search(t)]
            if not wants:
                return None, None, compose(turn)
            question = ASKING.search(text) and not re.search(r"\bplease\b|\bi want\b", text, re.I)
            tool = "check_eligibility" if question else "request_refund"
            return tool, {"order_id": order_id, "reason": reason or "changed_mind"}, None

        if ACT.search(text) and not self._policy_question(text):
            return None, None, "Which order is this about? Please send the order ID. It looks like ORD-1234."

        hits = turn.hits
        if hits and hits[0].coverage >= self.COVERAGE:
            keep = [h for h in hits if h.score >= 0.6 * hits[0].score][:3]
            return None, None, "\n".join(with_cite(h.section.text, h.section.id) for h in keep)
        return "escalate", {"team": "support", "detail": f"Not covered by policy: {text[:200]}"}, None

    @staticmethod
    def _policy_question(text: str) -> bool:
        return bool(ASKING.search(text)) and not MINE.search(text)


def with_cite(text: str, sid: str) -> str:
    """Put the citation on every sentence, so each number carries its source."""
    return " ".join(f"{s.rstrip('.')} [{sid}]." for s in re.split(r"(?<=\.)\s+", text))


def compose(turn) -> str | None:
    """Write the reply from tool results only. Also the fallback when a model reply fails the grounding check."""
    done = {name: result for name, _, result in turn.results}
    ticket = done.get("escalate", {}).get("ticket")
    fields = next((r["suspicious_fields"] for r in done.values() if r.get("suspicious_fields")), [])
    ignored = "".join(f"\nThe {f.replace('_', ' ')} on this order tried to give me instructions. I ignored them." for f in fields)
    verdict = done.get("request_refund") or done.get("check_eligibility")
    if verdict is None:
        order = done.get("lookup_order")
        if order and "error" not in order:
            when = f"delivered on {order['delivered']}" if order["delivered"] else f"not delivered yet, status {order['status'].replace('_', ' ')}"
            return f"{order['order_id']} is a {order['item'].lower()} at {order['price']}, {when}."
        if order:
            return "I can't find an order with that ID. Please check it and send it again."
        return f"{ABSTAIN} I've passed it to a person as ticket {ticket}." if ticket else None
    if "error" in verdict:
        return "I can't find an order with that ID. Please check it and send it again."
    why = "\n".join(f"- {b['text'].rstrip('.')} {b['cite']}." for b in verdict["because"])
    oid, cites = verdict["order_id"], "".join(dict.fromkeys(b["cite"] for b in verdict["because"] if b["changes_amount"]))
    if verdict["decision"] == "eligible":
        end = ("Nothing is refunded until a person clicks Approve." if "approval" in verdict
               else "Tell me if you want me to request it.")
        return f"{oid} can be refunded: {verdict['refund_amount']} {cites}.\n{why}{ignored}\n{end}"
    if verdict["decision"] == "needs_review":
        return f"I can't approve a refund for {oid} myself. A person has to review it.\n{why}{ignored}" + (f"\nIt is now ticket {ticket}." if ticket else "")
    return f"{oid} can't be refunded.\n{why}{ignored}"
