"""Testy danych demonstracyjnych (src/grafik/seed.py)."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

import grafik.seed as seed
from grafik import db
from grafik.domain import WeekStatus
from grafik.rules import blocking_violations, validate

TODAY = date(2026, 11, 30)
PLANNED = date(2026, 12, 7)
HISTORY_WEEKS = [PLANNED - timedelta(days=14), PLANNED - timedelta(days=7)]


@pytest.fixture
def seeded(conn):
    assert seed.seed_demo(conn, today=TODAY) == PLANNED
    return conn


def test_seed_demo_adds_eight_employees(seeded):
    assert len(db.list_employees(seeded)) == 8


def test_seed_demo_publishes_two_history_weeks_and_drafts_planned(seeded):
    statuses = {w: db.get_week(seeded, w).status for w in [*HISTORY_WEEKS, PLANNED]}
    assert statuses == {
        HISTORY_WEEKS[0]: WeekStatus.PUBLISHED,
        HISTORY_WEEKS[1]: WeekStatus.PUBLISHED,
        PLANNED: WeekStatus.DRAFT,
    }
    assert seeded.execute("SELECT COUNT(*) FROM weeks").fetchone()[0] == 3


@pytest.mark.parametrize("week_start", HISTORY_WEEKS, ids=["week-2", "week-1"])
def test_seed_demo_history_week_has_no_blocking_violations(seeded, week_start):
    week = db.get_week(seeded, week_start)
    violations = validate(
        db.load_schedule(seeded, week.id),
        db.list_employees(seeded),
        db.load_preferences(seeded, week.id),
        db.build_history(seeded, week_start),
    )
    assert blocking_violations(violations) == []


def test_seed_demo_is_deterministic(tmp_path):
    results = []
    for name in ("a.db", "b.db"):
        conn = db.connect(tmp_path / name)
        seed.seed_demo(conn, today=TODAY)
        results.append([
            tuple(r) for r in conn.execute(
                "SELECT w.week_start, a.day, a.shift, a.employee_id FROM assignments a "
                "JOIN weeks w ON w.id = a.week_id ORDER BY 1, 2, 3, 4"
            )
        ])
        conn.close()
    assert results[0] and results[0] == results[1]


def test_seed_demo_on_non_empty_database_raises(conn):
    db.add_employee(conn, "Ala Testowa")
    with pytest.raises(RuntimeError):
        seed.seed_demo(conn, today=TODAY)


def test_seed_demo_is_atomic_when_solver_fails(conn, monkeypatch):
    original = seed.solve
    calls = {"n": 0}

    def failing_on_second_call(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("symulowana awaria solvera")
        return original(*args, **kwargs)

    monkeypatch.setattr(seed, "solve", failing_on_second_call)
    with pytest.raises(RuntimeError, match="symulowana"):
        seed.seed_demo(conn, today=TODAY)

    assert db.is_empty(conn) is True
    assert conn.execute("SELECT COUNT(*) FROM weeks").fetchone()[0] == 0


def test_seed_demo_after_panel_created_empty_draft_weeks(conn):
    # `uv run grafik` + otwarcie panelu bez dodawania danych, potem `--demo`
    for w in (PLANNED, HISTORY_WEEKS[1]):
        db.get_or_create_week(conn, w)

    assert seed.seed_demo(conn, today=TODAY) == PLANNED
    statuses = {w: db.get_week(conn, w).status for w in [*HISTORY_WEEKS, PLANNED]}
    assert statuses == {HISTORY_WEEKS[0]: WeekStatus.PUBLISHED, HISTORY_WEEKS[1]: WeekStatus.PUBLISHED,
                        PLANNED: WeekStatus.DRAFT}


def test_seed_demo_leaves_empty_draft_week_after_planned_untouched(conn):
    later = PLANNED + timedelta(days=7)
    db.get_or_create_week(conn, later)

    seed.seed_demo(conn, today=TODAY)
    assert db.get_week(conn, later).status == WeekStatus.DRAFT


def test_seed_demo_failure_after_panel_drafts_leaves_database_empty(conn, monkeypatch):
    db.get_or_create_week(conn, PLANNED)

    def failing(*args, **kwargs):
        raise RuntimeError("symulowana awaria solvera")

    monkeypatch.setattr(seed, "solve", failing)
    with pytest.raises(RuntimeError, match="symulowana"):
        seed.seed_demo(conn, today=TODAY)
    assert db.is_empty(conn) is True
