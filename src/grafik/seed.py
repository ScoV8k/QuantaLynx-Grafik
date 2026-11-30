"""Dane demonstracyjne (`uv run grafik --demo`). Wszystkie nazwiska są fikcyjne."""

from __future__ import annotations

import random
import sqlite3
from datetime import date, timedelta

from grafik import db
from grafik.domain import ALL_SLOTS, Availability, Preferences, WeekStatus, upcoming_week_start
from grafik.solver import solve

DEMO_EMPLOYEES: list[tuple[str, int]] = [
    ("Anna Kowalczyk", 40),
    ("Bartek Wiśniewski", 40),
    ("Celina Zając", 40),
    ("Dawid Mazurek", 40),
    ("Ewa Pawlak", 40),
    ("Filip Sobczak", 40),
    ("Gosia Lewandowska", 32),
    ("Hubert Kaczmarczyk", 24),
]
HISTORY_WEEKS = 2
SEED = 42


def _random_preferences(rng: random.Random, employee_id: int) -> Preferences:
    choices = [Availability.CAN] * 6 + [Availability.PREFER_NOT] * 2 + [Availability.CANNOT] * 2
    return Preferences(employee_id, grid={s: rng.choice(choices) for s in ALL_SLOTS})


def seed_demo(conn: sqlite3.Connection, today: date | None = None) -> date:
    """Wypełnia PUSTĄ bazę: pracownicy, 2 opublikowane tygodnie historii, bieżący tydzień DRAFT.

    Historia jest układana naszym solverem, więc spełnia reguły (także przełom tygodni).
    Całość albo nic: gdy coś się nie uda, baza wraca do stanu pustego, żeby kolejne
    `--demo` mogło spróbować ponownie. Zwraca poniedziałek planowanego tygodnia.
    """
    if not db.is_empty(conn):
        raise RuntimeError("Baza nie jest pusta: dane demo ładujemy tylko do pustej bazy.")
    try:
        return _seed(conn, today or date.today())
    except BaseException:
        _wipe(conn)
        raise


def _seed(conn: sqlite3.Connection, today: date) -> date:
    rng = random.Random(SEED)
    employees = [db.add_employee(conn, name, limit) for name, limit in DEMO_EMPLOYEES]
    planned = upcoming_week_start(today)

    for k in range(HISTORY_WEEKS, 0, -1):  # od najstarszego, żeby historia narastała
        week_start = planned - timedelta(days=7 * k)
        week = db.get_or_create_week(conn, week_start)
        prefs = {e.id: _random_preferences(rng, e.id) for e in employees}
        for p in prefs.values():
            db.save_preferences(conn, week.id, p)
        result = solve(employees, prefs, db.build_history(conn, week_start), time_limit_s=10)
        if not result.usable:
            raise RuntimeError(f"Solver nie ułożył grafiku demo dla {week_start}: {result.status}")
        db.save_schedule(conn, week.id, result.schedule, today=week_start)  # historia zapisywana wstecz
        db.set_week_status(conn, week.id, WeekStatus.GENERATED, solver_status=result.status)
        db.set_week_status(conn, week.id, WeekStatus.PUBLISHED)

    db.get_or_create_week(conn, planned)
    return planned


def _wipe(conn: sqlite3.Connection) -> None:
    """Czyści bazę po nieudanym seedzie. Bezpieczne, bo seed działa tylko na pustej bazie."""
    if conn.in_transaction:
        conn.rollback()
    with conn:
        for table in ("preference_cells", "preferences", "assignments", "empty_shifts", "link_requests", "weeks",
                      "employees"):
            conn.execute(f"DELETE FROM {table}")
