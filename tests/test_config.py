"""Testy ustawień (src/grafik/config.py). Plik .env jest wyłączony, liczą się tylko zmienne z testu."""

from __future__ import annotations

import pytest

from grafik import config
from grafik.config import DEFAULT_DATABASE_PATH, DEFAULT_SOLVER_TIME_LIMIT_S, load_settings

VARS = ("DATABASE_PATH", "SOLVER_TIME_LIMIT_S", "TELEGRAM_BOT_TOKEN")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.setattr(config, "load_dotenv", lambda *a, **k: False)
    for name in VARS:
        monkeypatch.delenv(name, raising=False)


# --- A. podstawowe -------------------------------------------------------------


def test_load_settings_reads_environment(monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", "/tmp/inna.db")
    monkeypatch.setenv("SOLVER_TIME_LIMIT_S", "3.5")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:fikcyjny")
    s = load_settings()
    assert s.database_path == "/tmp/inna.db"
    assert s.solver_time_limit_s == 3.5
    assert s.telegram_bot_token == "123:fikcyjny"
    assert s.telegram_enabled


def test_load_settings_missing_variables_give_defaults():
    s = load_settings()
    assert s.database_path == DEFAULT_DATABASE_PATH
    assert s.solver_time_limit_s == DEFAULT_SOLVER_TIME_LIMIT_S
    assert s.telegram_bot_token is None
    assert not s.telegram_enabled


def test_load_settings_blank_variables_give_defaults(monkeypatch):
    for name in VARS:
        monkeypatch.setenv(name, "   ")
    s = load_settings()
    assert s.database_path == DEFAULT_DATABASE_PATH
    assert s.solver_time_limit_s == DEFAULT_SOLVER_TIME_LIMIT_S
    assert s.telegram_bot_token is None


def test_empty_token_disables_telegram(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    assert load_settings().telegram_enabled is False


# --- B. uwagi reviewera --------------------------------------------------------


@pytest.mark.parametrize("value", ["abc", "0", "-5", "nan", "inf", "10,5"])
def test_invalid_solver_time_limit_raises_readable_error(monkeypatch, value):
    monkeypatch.setenv("SOLVER_TIME_LIMIT_S", value)
    with pytest.raises(ValueError, match="SOLVER_TIME_LIMIT_S"):
        load_settings()
