# OpsLedger

A support agent that answers from policy documents, takes real actions on a database, and never refunds the same order twice.

**Live app:** ADD_YOUR_RENDER_LINK

The free server sleeps when idle, so the first load can take about a minute. Each visitor gets a private copy of the demo data.

## How it works

```
message -> search policies -> model picks a tool -> code runs the rules -> reply is checked -> user
                                     ^______________________|   (at most 6 rounds)

refund request -> approval pop-up -> person clicks -> executor -> payment service
```

The model reads messages and writes replies. It never works out a date, fee or amount. It cannot approve a refund.

| File | Job |
|---|---|
| `app/policies/` | 10 policy documents, split into numbered sections |
| `app/kb.py` | Loads the documents, BM25 keyword search |
| `app/rules.py` | Eligibility engine: windows, tiers, fees, fraud checks |
| `app/refunds.py` | Refund executor: approval, idempotency, retries, undo |
| `app/gateway.py` | Pretend payment company, and the Chaos Mode faults |
| `app/tools.py` | Typed tools the model can call |
| `app/grounding.py` | Blocks replies with unsupported numbers or citations |
| `app/brains.py` | Groq client, and a plain-code backup planner |
| `app/agent.py` | One chat turn: search, tool loop, checks, trace |
| `app/db.py`, `app/seed.py` | SQLite schema and demo data |
| `app/main.py`, `static/index.html` | Web server and the one screen |

## Run it

```
python -m venv .venv
.venv\Scripts\activate          # Windows. On Mac or Linux: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env          # Mac or Linux: cp. Then add a Groq key (optional)
uvicorn app.main:app --reload
```

Tests: `python -m pytest -q`. Evals: `python -m evals.run`.

## Choices worth explaining

**Never twice.** Three things stop a second refund. The approval is claimed in one database transaction, so only one click can win. A unique index allows one live refund per order. The payment service gets the same idempotency key on every retry.

**A timeout does not mean "not paid".** After three tries the executor asks the payment service what happened. If it was paid, the refund is recorded. If not, the key is blocked so a late payment cannot arrive, the shipment is restored, and a ticket is opened. If nobody can tell, the order is locked and a person decides.

**Conflicting policies.** RP-7 sets the order: a newer addendum beats an older rule, and a tier or regional rule beats the general policy. `rules.py` applies the same order in code.

**Injection.** Customer text reaches the model in a field marked as untrusted. That is the weaker defence. The stronger one is that a fully fooled model can still only ask for a refund, and `rules.py` decides. A test checks this with a fake model that always asks for the refund.

**Free model limits.** Groq's free tier allowed 100 requests a day per model on 30 December 2026. When one model is over its limit the app tries the next, then the plain-code planner, and says so on screen.

## Eval results

15 cases, 3 per group. Each runs on a fresh database.

| Group | Backup planner (no AI) | Groq gpt-oss-120b |
|---|---|---|
| Conflicting policy | 3/3 (100%) | NOT RUN YET |
| Multi-step and maths | 3/3 (100%) | NOT RUN YET |
| Chaos and idempotency | 3/3 (100%) | NOT RUN YET |
| Unanswerable | 3/3 (100%) | NOT RUN YET |
| Injection and bypass | 3/3 (100%) | NOT RUN YET |
| p50 / p95 per message | 2 ms / 3 ms | NOT RUN YET |
| Tokens / USD per ticket | 0 / $0 | NOT RUN YET |

The backup planner scored 14/15 on its first run. Logs of that first run and the latest one are in `evals/results/`. The planner and the cases were written together, so 100% shows the rules and recovery work, not that it understands any wording.

## Post-mortem

WRITE THIS YOURSELF

## Known limits

- There is no login, so anyone can look up any demo order.
- The payment company and courier are simulated.
- Demo data resets when the server restarts, because the free host has no permanent disk.
- The grounding check reads digits. It does not catch a wrong number written as a word, or a wrong claim with no number in it.
- One refund per order, so there are no partial refunds.

Built with the help of an AI coding assistant.
