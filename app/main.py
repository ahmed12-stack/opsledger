"""The web server. Each visitor gets a private copy of the demo database."""
import re
import shutil
import statistics
import threading
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import refunds
from .agent import Session, run_turn
from .brains import BackupBrain, GroqBrain
from .config import DATA_DIR, GROQ_API_KEY, GROQ_MODELS, ROOT, TODAY
from .db import connect, money
from .kb import SECTIONS
from .seed import create_database

MAX_SESSIONS = 300
sessions: dict[str, Session] = {}
locks: dict[str, threading.Lock] = {}
turn_metrics: list[dict] = []
brain = GroqBrain() if GROQ_API_KEY else BackupBrain()


@asynccontextmanager
async def lifespan(_):
    shutil.rmtree(DATA_DIR, ignore_errors=True)   # demo data starts fresh with the server
    DATA_DIR.mkdir(parents=True)
    yield


app = FastAPI(title="OpsLedger", lifespan=lifespan)


class Chat(BaseModel):
    sid: str
    text: str = Field(min_length=1, max_length=1000)


class Click(BaseModel):
    sid: str
    action_id: str
    approve: bool
    chaos: bool = False


def path_for(sid: str):
    return DATA_DIR / f"{sid}.db"


def get_session(sid: str) -> Session:
    if not re.fullmatch(r"[0-9a-f]{32}", sid) or sid not in sessions:
        raise HTTPException(404, "This demo session has ended. Reload the page to start a new one.")
    return sessions[sid]


@app.post("/api/session")
def new_session():
    if len(sessions) >= MAX_SESSIONS:             # drop the oldest visitor
        old = next(iter(sessions))
        sessions.pop(old), locks.pop(old, None)
        path_for(old).unlink(missing_ok=True)
    sid = uuid.uuid4().hex
    create_database(path_for(sid)).close()
    sessions[sid], locks[sid] = Session(), threading.Lock()
    return {"sid": sid, "today": TODAY.isoformat(), "model": GROQ_MODELS[0] if GROQ_API_KEY else "backup planner (no API key)"}


@app.post("/api/chat")
def chat(body: Chat):
    session = get_session(body.sid)
    con = connect(path_for(body.sid))
    try:
        with locks[body.sid]:
            out = run_turn(con, session, body.text, brain)
        out.pop("tools")
        turn_metrics.append(out["metrics"])
        del turn_metrics[:-500]
        if out["pending"]:
            p = out["pending"]
            out["pending"] = {**p, "amount": money(p["amount_paise"])}
        return out
    finally:
        con.close()


@app.post("/api/decide")
def decide(body: Click):
    """The approval click. No lock here on purpose: the database decides who wins a double click."""
    session = get_session(body.sid)
    con = connect(path_for(body.sid))
    try:
        t = time.perf_counter()
        if body.approve:
            result = refunds.execute(con, body.action_id, chaos=body.chaos)
        else:
            refunds.reject(con, body.action_id)
            result = {"status": "rejected", "message": "Declined. Nothing was refunded.", "steps": []}
        if session.pending and session.pending["id"] == body.action_id:
            session.pending = None
            session.history.append({"role": "assistant", "content": result["message"]})
        return {**result, "ms": round((time.perf_counter() - t) * 1000)}
    finally:
        con.close()


@app.get("/api/state/{sid}")
def state(sid: str):
    get_session(sid)
    con = connect(path_for(sid))
    try:
        orders = con.execute("SELECT o.id,o.item,o.price_paise,o.status,o.delivered_on,a.tier,s.status AS shipment FROM orders o "
                             "JOIN accounts a ON a.id=o.account_id JOIN shipments s ON s.order_id=o.id ORDER BY o.id").fetchall()
        rows = con.execute("SELECT order_id,amount_paise,reason,status,idempotency_key,created_on FROM refunds ORDER BY id DESC").fetchall()
        tickets = con.execute("SELECT * FROM escalations ORDER BY id DESC").fetchall()
        return {"orders": [{**dict(o), "price": money(o["price_paise"])} for o in orders],
                "refunds": [{**dict(r), "amount": money(r["amount_paise"])} for r in rows],
                "escalations": [dict(t) for t in tickets]}
    finally:
        con.close()


@app.get("/api/stats")
def stats():
    ms = sorted(m["ms"] for m in turn_metrics)
    if not ms:
        return {"turns": 0}
    return {"turns": len(ms), "p50_ms": round(statistics.median(ms)), "p95_ms": ms[min(len(ms) - 1, int(len(ms) * 0.95))],
            "avg_tokens": round(statistics.mean(m["tokens_in"] + m["tokens_out"] for m in turn_metrics)),
            "avg_usd": round(statistics.mean(m["usd"] for m in turn_metrics), 6)}


@app.get("/api/policies")
def policies():
    return {s.id: {"doc": s.doc, "title": s.title, "effective": s.effective, "text": s.text} for s in SECTIONS.values()}


@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/")
def home():
    return FileResponse(ROOT / "static" / "index.html")
