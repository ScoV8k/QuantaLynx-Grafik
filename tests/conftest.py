"""Wspólne fabryki dla testów reguł (i później solvera). Wyłącznie fikcyjne dane."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from datetime import date

import pytest

from grafik.domain import (
    DAYS_IN_WEEK,
    DEFAULT_WEEKLY_HOURS_LIMIT,
    Availability,
    Employee,
    History,
    Preferences,
    Schedule,
    Shift,
    Slot,
)

FICTIONAL_NAMES = (
    "Ala Testowa",
    "Bartek Próbny",
    "Celina Wzorcowa",
    "Darek Fikcyjny",
    "Ewa Przykładowa",
    "Filip Makietowy",
    "Gosia Szkicowa",
    "Henryk Zmyślony",
)


def make_employees(count: int = 7, limits: dict[int, int] | None = None) -> list[Employee]:
    """Pracownicy o id 1..count z fikcyjnymi nazwiskami; `limits` nadpisuje limit godzin wg id."""
    limits = limits or {}
    return [
        Employee(
            id=i,
            name=FICTIONAL_NAMES[(i - 1) % len(FICTIONAL_NAMES)],
            weekly_hours_limit=limits.get(i, DEFAULT_WEEKLY_HOURS_LIMIT),
        )
        for i in range(1, count + 1)
    ]


def make_preferences(employee_id: int, entries: Iterable[tuple[Slot, Availability]] = ()) -> Preferences:
    """Preferences z listy (slot, Availability). Sloty spoza listy = CAN."""
    return Preferences(employee_id=employee_id, grid=dict(entries))


def make_rotation_schedule(employee_ids: list[int]) -> Schedule:
    """Deterministyczny pełny grafik: dzień d zajmuje 4 kolejne osoby od indeksu 4*d (mod n).

    Dla 7 osób każdy ma 4 zmiany (32 h), nikt nie ma dwóch zmian dziennie,
    a osoby z wieczoru dnia d nie trafiają na poranek dnia d+1.
    Wynik dla id 1..7:
        Pon  R {1,2} W {3,4}
        Wt   R {5,6} W {7,1}
        Śr   R {2,3} W {4,5}
        Czw  R {6,7} W {1,2}
        Pt   R {3,4} W {5,6}
        Sob  R {7,1} W {2,3}
        Nd   R {4,5} W {6,7}
    """
    n = len(employee_ids)
    assert n >= 5, "rotacja wymaga co najmniej 5 osób"
    schedule = Schedule()
    for day in range(DAYS_IN_WEEK):
        base = 4 * day
        pick = [employee_ids[(base + k) % n] for k in range(4)]
        schedule.assignments[Slot(day, Shift.MORNING)] = pick[0:2]
        schedule.assignments[Slot(day, Shift.EVENING)] = pick[2:4]
    return schedule


def replace_in_slot(schedule: Schedule, slot: Slot, old: int, new: int) -> Schedule:
    """Zamienia osobę `old` na `new` w danym slocie (in place) i zwraca grafik."""
    ids = schedule.assignments[slot]
    assert old in ids, f"{old} nie ma w {slot.label()}"
    schedule.assignments[slot] = [new if e == old else e for e in ids]
    return schedule


@pytest.fixture
def employees() -> list[Employee]:
    return make_employees(7)


@pytest.fixture
def full_valid_schedule(employees: list[Employee]) -> Schedule:
    """Nowa instancja dla każdego testu, więc wolno ją modyfikować."""
    return make_rotation_schedule([e.id for e in employees])


@pytest.fixture
def all_can_preferences(employees: list[Employee]) -> dict[int, Preferences]:
    return {e.id: make_preferences(e.id) for e in employees}


@pytest.fixture
def no_response_preferences(employees: list[Employee]) -> dict[int, Preferences]:
    return {e.id: Preferences.no_response(e.id) for e in employees}


@pytest.fixture
def empty_history() -> History:
    return History()


@pytest.fixture
def preferences_factory() -> Callable[..., Preferences]:
    return make_preferences


# --- baza danych (tests/test_db.py, tests/test_seed.py) ---------------------------


def add_db_employees(conn, count: int = 7, limits: dict[int, int] | None = None) -> list[Employee]:
    """Dodaje `count` fikcyjnych osób do bazy (kolejne nazwiska z FICTIONAL_NAMES, unikalne)."""
    from grafik import db

    limits = limits or {}
    out = []
    for i in range(count):
        name = FICTIONAL_NAMES[i % len(FICTIONAL_NAMES)] + ("" if i < len(FICTIONAL_NAMES) else f" {i}")
        out.append(db.add_employee(conn, name, limits.get(i + 1, DEFAULT_WEEKLY_HOURS_LIMIT)))
    return out


def link_telegram(conn, employee_id: int, chat_id: int) -> None:
    """Powiązuje pracownika z kontem Telegram (prośba + potwierdzenie). user_id = chat_id."""
    from grafik import db

    request_id = db.create_link_request(conn, chat_id, chat_id, None, employee_id)
    db.confirm_link(conn, request_id)


def cannot_everywhere(employee_id: int) -> Preferences:
    """Odpowiedź „nie mogę” na każdej zmianie tygodnia."""
    from grafik.domain import ALL_SLOTS, Availability

    return make_preferences(employee_id, [(s, Availability.CANNOT) for s in ALL_SLOTS])


def make_schedule(entries: dict[Slot, list[int]] | None = None,
                  empty_reasons: dict[Slot, str] | None = None) -> Schedule:
    """Grafik z podanych slotów; pozostałe sloty puste (bez powodu)."""
    from grafik.domain import ALL_SLOTS

    assignments = {s: [] for s in ALL_SLOTS}
    assignments.update({s: list(ids) for s, ids in (entries or {}).items()})
    return Schedule(assignments=assignments, empty_reasons=dict(empty_reasons or {}))


def publish_week(conn, week_start, schedule: Schedule):
    """Tworzy tydzień, zapisuje grafik (source='solver') i przeprowadza go do PUBLISHED."""
    from grafik import db
    from grafik.domain import WeekStatus

    week = generate_week(conn, week_start, schedule)
    db.set_week_status(conn, week.id, WeekStatus.PUBLISHED)
    return db.get_week_by_id(conn, week.id)


def generate_week(conn, week_start, schedule: Schedule):
    """Tworzy tydzień (albo bierze istniejący), zapisuje grafik (source='solver') i ustawia GENERATED."""
    from grafik import db
    from grafik.domain import WeekStatus

    week = db.get_or_create_week(conn, week_start)
    db.save_schedule(conn, week.id, schedule, today=week_start)  # zapis "w tamtym czasie", także dla minionych tygodni
    db.set_week_status(conn, week.id, WeekStatus.GENERATED, solver_status="OPTIMAL")
    return db.get_week_by_id(conn, week.id)


def week_row(conn, week_id: int) -> dict:
    """Surowy wiersz tabeli weeks (także kolumny, których nie ma w db.Week, np. withdrawals)."""
    return dict(conn.execute("SELECT * FROM weeks WHERE id = ?", (week_id,)).fetchone())


def table_count(conn, table: str, week_id: int) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE week_id = ?", (week_id,)).fetchone()[0]


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "t.db"


@pytest.fixture
def conn(db_path):
    from grafik import db

    c = db.connect(db_path)
    yield c
    c.close()


TODAY = date(2026, 11, 30)  # stała data "dzisiaj" w testach bazy: tydzień 2026-11-30 trwa, 2026-12-07 planowany


@pytest.fixture(autouse=True)
def _fixed_today(monkeypatch):
    """Testy nie mogą zależeć od zegara: blokada minionych tygodni liczy się od TODAY."""
    from grafik import db

    monkeypatch.setattr(db, "_today", lambda: TODAY)
