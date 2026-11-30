"""Ustawienia z `.env` / zmiennych środowiskowych."""

from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

DEFAULT_DATABASE_PATH = "data/grafik.db"
DEFAULT_SOLVER_TIME_LIMIT_S = 10.0
MAX_SOLVER_TIME_LIMIT_S = 300.0  # solver nigdy nie może działać bez limitu


@dataclass(frozen=True)
class Settings:
    database_path: str = DEFAULT_DATABASE_PATH
    solver_time_limit_s: float = DEFAULT_SOLVER_TIME_LIMIT_S
    telegram_bot_token: str | None = None

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_bot_token)


def load_settings() -> Settings:
    load_dotenv()
    return Settings(
        database_path=os.getenv("DATABASE_PATH", "").strip() or DEFAULT_DATABASE_PATH,
        solver_time_limit_s=_time_limit(os.getenv("SOLVER_TIME_LIMIT_S", "").strip()),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip() or None,
    )


def _time_limit(raw: str) -> float:
    if not raw:
        return DEFAULT_SOLVER_TIME_LIMIT_S
    try:
        value = float(raw)
    except ValueError:
        value = float("nan")
    if not (0 < value <= MAX_SOLVER_TIME_LIMIT_S):  # odrzuca też nan i inf
        raise ValueError(
            f"SOLVER_TIME_LIMIT_S musi być liczbą sekund z zakresu (0, {MAX_SOLVER_TIME_LIMIT_S:g}], "
            f"np. 10 lub 2.5; podano: {raw!r}"
        )
    return value
