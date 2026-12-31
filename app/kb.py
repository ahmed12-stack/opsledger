"""Loads the policy documents and searches them with BM25 keyword scoring."""
import math
import re
from collections import Counter
from dataclasses import dataclass

from .config import ROOT

STOP = set("a an the of for to in on is are be do does did i my me we you your it its this that and or "
           "if can could will would what which when how much many long with from by at as after there "
           "have has get got any am was were not no about please tell need want our us they their "
           "still policy rule happen customer who just so but than then happens something".split())
# Dates say when, not what. The policies rarely contain them, so they would only drag the score down.
MONTHS = set("january february march april may june july august september october november december".split())
SYNONYMS = {"money": "refund", "cancelled": "cancel", "cancellation": "cancel", "broken": "defective",
            "faulty": "defective", "missing": "lost", "ne": "north-east", "northeast": "north-east", "cod": "cash"}


@dataclass(frozen=True)
class Section:
    id: str
    doc: str
    effective: str
    title: str
    text: str


def words(text: str) -> list[str]:
    """Lower-case, drop filler words, and strip simple endings so 'returns' matches 'return'."""
    out = []
    for w in re.findall(r"[a-z]+(?:-[a-z]+)*|\d+", text.lower()):
        if w in STOP or w in MONTHS or w.isdigit():
            continue
        if w.endswith("ies"):
            w = w[:-3] + "y"
        w = SYNONYMS.get(w, w)
        for ending in ("ing", "ed", "es", "s"):
            if w.endswith(ending) and len(w) - len(ending) >= 4:
                w = w[: -len(ending)]
                break
        out.append(w.rstrip("e") if len(w) > 4 else w)
    return out


def load_sections() -> dict[str, Section]:
    sections = {}
    for path in sorted((ROOT / "app" / "policies").glob("*.md")):
        head, *parts = path.read_text(encoding="utf-8").split("\n## ")
        _, doc, effective = [p.strip() for p in head.lstrip("# ").split("|")]
        for part in parts:
            title_line, text = part.split("\n", 1)
            sid, title = [p.strip() for p in title_line.split("|")]
            sections[sid] = Section(sid, doc, effective.replace("effective ", ""), title, " ".join(text.split()))
    return sections


SECTIONS = load_sections()
_docs = {sid: Counter(words(f"{s.doc} {s.title} {s.title} {s.text}")) for sid, s in SECTIONS.items()}
_avg_len = sum(sum(c.values()) for c in _docs.values()) / len(_docs)


def _idf(term: str) -> float:
    """Rare words count more. A word found in no document gets the highest value."""
    n = sum(term in c for c in _docs.values())
    return math.log(1 + (len(_docs) - n + 0.5) / (n + 0.5))


@dataclass(frozen=True)
class Hit:
    section: Section
    score: float      # BM25
    coverage: float   # 0 to 1: how much of the question's important wording this section contains


def search(query: str, k: int = 5) -> list[Hit]:
    terms = list(dict.fromkeys(words(query)))
    total = sum(_idf(t) for t in terms) or 1.0
    hits = []
    for sid, counts in _docs.items():
        length = sum(counts.values())
        score = found = 0.0
        for t in terms:
            tf = counts[t]
            if tf:
                score += _idf(t) * tf * 2.5 / (tf + 1.5 * (0.25 + 0.75 * length / _avg_len))
                found += _idf(t)
        if score:
            hits.append(Hit(SECTIONS[sid], round(score, 2), round(found / total, 2)))
    return sorted(hits, key=lambda h: -h.score)[:k]
