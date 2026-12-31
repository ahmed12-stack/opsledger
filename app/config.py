"""Settings in one place. Secrets come only from environment variables."""
import os
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv() -> None:
    """Tiny .env reader for local runs. Real environment variables win."""
    path = ROOT / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip())


_load_dotenv()

GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")
GROQ_MODELS = [m.strip() for m in os.environ.get(
    "GROQ_MODELS", "openai/gpt-oss-120b,openai/gpt-oss-20b").split(",") if m.strip()]
GROQ_BASE_URL = os.environ.get("GROQ_BASE_URL", "https://api.groq.com/openai/v1")

# USD per 1M tokens (input, output), from console.groq.com/docs/models on 30 Dec 2026.
PRICES = {"openai/gpt-oss-120b": (0.33, 0.71), "openai/gpt-oss-20b": (0.17, 0.36)}

# The demo runs on a fixed date, so "20 days since delivery" stays true
# whenever someone opens the app, and the evals always give the same answer.
TODAY = date(2026, 12, 30)

DATA_DIR = ROOT / "data"
MAX_AGENT_STEPS = 6        # hard cap on model calls in one turn
GATEWAY_ATTEMPTS = 3       # tries per backend call
BACKOFF_SECONDS = 0.3      # doubles after each failed try
