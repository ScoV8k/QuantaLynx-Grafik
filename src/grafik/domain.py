"""Model domeny grafiku. Czyste dane, bez I/O i bez logiki reguł."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from enum import Enum

DAYS_IN_WEEK = 7
DAY_NAMES = ("Pon", "Wt", "Śr", "Czw", "Pt", "Sob", "Nd")
WEEKEND_DAYS = (5, 6)  # sobota, niedziela
SHIFT_HOURS = 8
STAFF_PER_SHIFT = 2
DEFAULT_WEEKLY_HOURS_LIMIT = 40
WEEKEND_HISTORY_WEEKS = 2
NOTE_MAX_CHARS = 200  # uwaga do preferencji (bot i preferencje ręczne)
HOURLY_RATE_PLN = 32  # domyślna stawka godzinowa nowej osoby (statystyki miesięczne)
MAX_HOURLY_RATE_PLN = 1000


class Shift(Enum):
    MORNING = "7-15"
    EVENING = "15-23"


class Availability(Enum):
    CAN = "mogę"
    PREFER_NOT = "wolę nie"
    CANNOT = "nie mogę"


class WeekStatus(Enum):
    DRAFT = "DRAFT"
    COLLECTING = "COLLECTING"
    GENERATED = "GENERATED"
    PUBLISHED = "PUBLISHED"


def upcoming_week_start(today: date) -> date:
    """Poniedziałek tygodnia, który planujemy: zawsze następny (w poniedziałek też za 7 dni)."""
    return today + timedelta(days=7 - today.weekday())


@dataclass(frozen=True)
class Slot:
    day: int  # 0 = poniedziałek ... 6 = niedziela
    shift: Shift

    def __post_init__(self) -> None:
        if not 0 <= self.day < DAYS_IN_WEEK:
            raise ValueError(f"Nieprawidłowy dzień: {self.day}")

    @property
    def is_weekend(self) -> bool:
        return self.day in WEEKEND_DAYS

    def label(self) -> str:
        return f"{DAY_NAMES[self.day]} {self.shift.value}"


ALL_SLOTS: tuple[Slot, ...] = tuple(
    Slot(day, shift) for day in range(DAYS_IN_WEEK) for shift in Shift
)


@dataclass(frozen=True)
class Employee:
    id: int
    name: str
    weekly_hours_limit: int = DEFAULT_WEEKLY_HOURS_LIMIT
    hourly_rate: int = HOURLY_RATE_PLN  # zł/h, bieżąca stawka (statystyki liczą nią każdy miesiąc)


@dataclass
class Preferences:
    """Preferencje jednej osoby na tydzień. Brak wpisu w siatce oznacza CAN."""

    employee_id: int
    grid: dict[Slot, Availability] = field(default_factory=dict)
    note: str = ""
    responded: bool = True

    def availability(self, slot: Slot) -> Availability:
        return self.grid.get(slot, Availability.CAN)

    @classmethod
    def no_response(cls, employee_id: int) -> Preferences:
        """Kto nie odpowiedział, jest traktowany jako dostępny."""
        return cls(employee_id=employee_id, responded=False)


@dataclass(frozen=True)
class History:
    """Skrót poprzednich tygodni potrzebny regułom przełomu tygodnia i weekendów."""

    # pracownicy, którzy mieli zmianę 15-23 w ostatnią niedzielę poprzedniego tygodnia
    prev_sunday_evening: frozenset[int] = frozenset()
    # liczba zmian weekendowych w ostatnich WEEKEND_HISTORY_WEEKS tygodniach.
    # Pracownik z historią, ale bez weekendów, MUSI mieć wpis 0. Brak wpisu = nowa osoba.
    weekend_shift_counts: dict[int, int] = field(default_factory=dict)

    def weekend_count(self, employee_id: int) -> int:
        """Zmiany weekendowe z historii. Nowa osoba (brak wpisu) dostaje średnią zespołu,
        żeby nie zaniżała minimum i nie dostawała wszystkich weekendów."""
        if employee_id in self.weekend_shift_counts:
            return self.weekend_shift_counts[employee_id]
        if not self.weekend_shift_counts:
            return 0
        counts = self.weekend_shift_counts.values()
        return round(sum(counts) / len(counts))


@dataclass
class Schedule:
    assignments: dict[Slot, list[int]] = field(default_factory=dict)
    empty_reasons: dict[Slot, str] = field(default_factory=dict)  # powód niedoboru obsady

    def employees_on(self, slot: Slot) -> list[int]:
        return self.assignments.get(slot, [])

    def slots_of(self, employee_id: int) -> list[Slot]:
        """Sloty danej osoby w kolejności tygodnia."""
        return [s for s in ALL_SLOTS if employee_id in self.assignments.get(s, ())]

    def hours_of(self, employee_id: int) -> int:
        return len(self.slots_of(employee_id)) * SHIFT_HOURS

    def weekend_shifts_of(self, employee_id: int) -> int:
        return sum(1 for s in self.slots_of(employee_id) if s.is_weekend)
