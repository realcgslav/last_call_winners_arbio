"""Settings from the environment and .env (see .env.example). Decision 1 policy thresholds live here too."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


@dataclass(frozen=True)
class Settings:
    gemini_api_key: str = os.getenv("GEMINI_API_KEY", "").strip()
    live_model: str = os.getenv("ARBIO_LIVE_MODEL", "gemini-3.8-live").strip()
    decision_model: str = os.getenv("ARBIO_DECISION_MODEL", "gemini-decision-1").strip()
    default_voice: str = os.getenv("ARBIO_DEFAULT_VOICE", "Callirrhoe").strip()
    db_path: Path = Path(
        os.getenv("ARBIO_DB_PATH", str(BASE_DIR / "arbio_support.db"))
    )
    ai_credit_limit_eur: int = int(os.getenv("ARBIO_AI_CREDIT_LIMIT_EUR", "75"))

    # Thresholds of the deterministic policy over Decision 1 probabilities (app/decision_engine.policy_details).
    # A yes/no ("noul") answer is a probability in [0.01, 0.99]; the complexity score is a 0..3 rubric.
    threshold_safety_emergency: float = 0.65
    threshold_explicit_human: float = 0.70
    threshold_needs_human: float = 0.72
    threshold_complexity_score: float = 2.30  # 0..3 rubric


def get_settings() -> Settings:
    """Reload settings from environment on demand."""
    load_dotenv(BASE_DIR / ".env", override=False)
    return Settings(
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        live_model=os.getenv("ARBIO_LIVE_MODEL", "gemini-3.8-live").strip(),
        decision_model=os.getenv("ARBIO_DECISION_MODEL", "gemini-decision-1").strip(),
        default_voice=os.getenv("ARBIO_DEFAULT_VOICE", "Callirrhoe").strip(),
        db_path=Path(os.getenv("ARBIO_DB_PATH", str(BASE_DIR / "arbio_support.db"))),
        ai_credit_limit_eur=int(os.getenv("ARBIO_AI_CREDIT_LIMIT_EUR", "75")),
    )
