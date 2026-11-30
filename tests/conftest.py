"""Wspólne fabryki dla testów reguł (i później solvera). Wyłącznie fikcyjne dane."""

from __future__ import annotations

from collections.abc import Callable, Iterable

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
