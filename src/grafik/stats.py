"""Statystyki miesięczne pracowników. Czysta logika: dane wejściowe podaje `cycle.month_overview`.

Zmiana należy do miesiąca według daty dnia, nie tygodnia, więc tydzień na przełomie
miesięcy dzieli się między oba miesiące. Liczą się tylko tygodnie podane na wejściu
(w aplikacji: rozesłane, PUBLISHED).
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, timedelta

from grafik.domain import (
    ALL_SLOTS,
    DAYS_IN_WEEK,
    HOURLY_RATE_PLN,
    SHIFT_HOURS,
    Availability,
    Employee,
    Preferences,
    Schedule,
)


@dataclass(frozen=True)
class WeekData:
    week_start: date
    schedule: Schedule
    preferences: dict[int, Preferences]  # tylko osoby, które odpowiedziały


@dataclass
class EmployeeMonth:
    employee: Employee
    active: bool = True
    shifts: int = 0
    responded_weeks: int = 0  # tygodnie z wysłanymi preferencjami
    prefer_not_marked: int = 0  # pola „wolę nie” w dniach tego miesiąca
    cannot_marked: int = 0  # pola „nie mogę” w dniach tego miesiąca

    @property
    def hours(self) -> int:
        return self.shifts * SHIFT_HOURS

    @property
    def pay(self) -> int:
        return self.hours * HOURLY_RATE_PLN


@dataclass
class MonthStats:
    year: int
    month: int
    rows: list[EmployeeMonth]
    weeks_counted: list[date]
    weeks_missing: list[date]  # tygodnie nachodzące na miesiąc bez rozesłanego grafiku

    @property
    def total_hours(self) -> int:
        return sum(r.hours for r in self.rows)

    @property
    def total_pay(self) -> int:
        return sum(r.pay for r in self.rows)


def month_bounds(year: int, month: int) -> tuple[date, date]:
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def mondays_overlapping(year: int, month: int) -> list[date]:
    """Poniedziałki tygodni, które mają choć jeden dzień w danym miesiącu."""
    first, last = month_bounds(year, month)
    monday = first - timedelta(days=first.weekday())
    out = []
    while monday <= last:
        out.append(monday)
        monday += timedelta(days=7)
    return out


def monthly_stats(year: int, month: int, employees: list[Employee], weeks: list[WeekData],
                  active_ids: set[int] | None = None) -> MonthStats:
    """`active_ids`: kto jest aktywny (None = wszyscy). Osoba nieaktywna ma wiersz tylko wtedy,
    gdy w tym miesiącu pracowała – jej godziny i wynagrodzenie nadal się należą."""
    first, last = month_bounds(year, month)
    mondays = mondays_overlapping(year, month)
    by_start = {w.week_start: w for w in weeks if w.week_start in mondays}
    rows = {e.id: EmployeeMonth(e, active=active_ids is None or e.id in active_ids) for e in employees}

    for start, week in by_start.items():
        in_month = {d for d in range(DAYS_IN_WEEK) if first <= start + timedelta(days=d) <= last}
        for row in rows.values():
            eid = row.employee.id
            prefs = week.preferences.get(eid)
            if prefs is not None:
                row.responded_weeks += 1
            for slot in ALL_SLOTS:
                if slot.day not in in_month:
                    continue
                if eid in week.schedule.employees_on(slot):
                    row.shifts += 1
                if prefs is not None:
                    availability = prefs.availability(slot)
                    row.prefer_not_marked += availability is Availability.PREFER_NOT
                    row.cannot_marked += availability is Availability.CANNOT

    return MonthStats(
        year=year, month=month, rows=[r for r in rows.values() if r.active or r.shifts],
        weeks_counted=sorted(by_start),
        weeks_missing=[m for m in mondays if m not in by_start],
    )
