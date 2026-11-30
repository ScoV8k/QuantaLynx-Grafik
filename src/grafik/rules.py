"""Niezależny walidator reguł grafiku.

Sprawdza dowolny grafik (z solvera albo ręcznie edytowany) i zwraca listę naruszeń.
Celowo NIE importuje solvera: testy solvera weryfikują jego wynik tym modułem.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from grafik.domain import (
    ALL_SLOTS,
    DAY_NAMES,
    DAYS_IN_WEEK,
    SHIFT_HOURS,
    STAFF_PER_SHIFT,
    Availability,
    Employee,
    History,
    Preferences,
    Schedule,
    Shift,
    Slot,
)

# Tolerancje reguł miękkich
HOURS_BALANCE_TOLERANCE = SHIFT_HOURS  # różnica godzin większa niż 1 zmiana = ostrzeżenie
WEEKEND_TOLERANCE = 2  # różnica liczby zmian weekendowych (historia + bieżący tydzień)


class Severity(Enum):
    HARD = "twarda"
    SOFT = "miękka"


class Rule(Enum):
    UNKNOWN_EMPLOYEE = "nieznany pracownik"
    CANNOT = "nie mogę"
    ONE_PER_DAY = "max 1 zmiana dziennie"
    REST_11H = "11 h odpoczynku"
    HOURS_LIMIT = "limit godzin"
    UNDERSTAFFED = "za mało osób"
    OVERSTAFFED = "za dużo osób"
    PREFER_NOT = "wolę nie"
    HOURS_BALANCE = "równe godziny"
    WEEKEND_FAIRNESS = "sprawiedliwe weekendy"


HARD_RULES = frozenset(
    {
        Rule.UNKNOWN_EMPLOYEE,
        Rule.CANNOT,
        Rule.ONE_PER_DAY,
        Rule.REST_11H,
        Rule.HOURS_LIMIT,
        Rule.UNDERSTAFFED,
        Rule.OVERSTAFFED,
    }
)


@dataclass(frozen=True)
class Violation:
    rule: Rule
    message: str
    employee_id: int | None = None
    slot: Slot | None = None
    # niedobór obsady z podanym powodem: nadal widoczny w panelu, ale nie blokuje grafiku
    justified: bool = False

    @property
    def severity(self) -> Severity:
        return Severity.HARD if self.rule in HARD_RULES else Severity.SOFT


def validate(
    schedule: Schedule,
    employees: list[Employee],
    preferences: dict[int, Preferences],
    history: History | None = None,
) -> list[Violation]:
    """Zwraca wszystkie naruszenia reguł (twarde i miękkie).

    Brak preferencji dla pracownika = traktowany jako dostępny (brak odpowiedzi).
    """
    history = history or History()
    by_id = {e.id: e for e in employees}
    violations: list[Violation] = []

    violations += _check_unknown_and_staffing(schedule, by_id)
    known_ids = [e.id for e in employees]
    for emp_id in known_ids:
        prefs = preferences.get(emp_id) or Preferences.no_response(emp_id)
        violations += _check_availability(schedule, by_id[emp_id], prefs)
        violations += _check_one_per_day(schedule, by_id[emp_id])
        violations += _check_rest(schedule, by_id[emp_id], history)
        violations += _check_hours_limit(schedule, by_id[emp_id])
    violations += _check_hours_balance(schedule, employees)
    violations += _check_weekend_fairness(schedule, employees, history)
    return violations


def hard_violations(violations: list[Violation]) -> list[Violation]:
    return [v for v in violations if v.severity is Severity.HARD]


def blocking_violations(violations: list[Violation]) -> list[Violation]:
    """Naruszenia twarde bez uzasadnienia. Pusta lista = grafik zgodny z regułami twardymi.

    Jedyne miejsce, które decyduje, co blokuje grafik (testy solvera, akceptacja w cyklu).
    """
    return [v for v in hard_violations(violations) if not v.justified]


# --- reguły twarde ---------------------------------------------------------


def _check_unknown_and_staffing(schedule: Schedule, by_id: dict[int, Employee]) -> list[Violation]:
    out: list[Violation] = []
    for slot in ALL_SLOTS:
        ids = schedule.employees_on(slot)
        for emp_id in ids:
            if emp_id not in by_id:
                out.append(Violation(Rule.UNKNOWN_EMPLOYEE, f"{slot.label()}: nieznany pracownik #{emp_id}", emp_id, slot))
        unique = {i for i in ids if i in by_id}  # nieznane osoby nie liczą się do obsady
        if len(set(ids)) != len(ids):
            out.append(Violation(Rule.OVERSTAFFED, f"{slot.label()}: ta sama osoba wpisana dwa razy", None, slot))
        if len(unique) < STAFF_PER_SHIFT:
            reason = schedule.empty_reasons.get(slot)
            suffix = f" (powód: {reason})" if reason else ""
            out.append(
                Violation(
                    Rule.UNDERSTAFFED,
                    f"{slot.label()}: {len(unique)}/{STAFF_PER_SHIFT} osób{suffix}",
                    None,
                    slot,
                    justified=bool(reason and reason.strip()),
                )
            )
        elif len(unique) > STAFF_PER_SHIFT:
            out.append(Violation(Rule.OVERSTAFFED, f"{slot.label()}: {len(unique)}/{STAFF_PER_SHIFT} osób", None, slot))
    return out


def _check_availability(schedule: Schedule, emp: Employee, prefs: Preferences) -> list[Violation]:
    out: list[Violation] = []
    for slot in schedule.slots_of(emp.id):
        match prefs.availability(slot):
            case Availability.CANNOT:
                out.append(Violation(Rule.CANNOT, f"{emp.name}: {slot.label()} – zgłoszono „nie mogę”", emp.id, slot))
            case Availability.PREFER_NOT:
                out.append(Violation(Rule.PREFER_NOT, f"{emp.name}: {slot.label()} – zgłoszono „wolę nie”", emp.id, slot))
    return out


def _check_one_per_day(schedule: Schedule, emp: Employee) -> list[Violation]:
    out: list[Violation] = []
    days = [s.day for s in schedule.slots_of(emp.id)]
    for day in sorted(set(days)):
        if days.count(day) > 1:
            out.append(
                Violation(Rule.ONE_PER_DAY, f"{emp.name}: dwie zmiany w dniu {DAY_NAMES[day]}", emp.id, Slot(day, Shift.MORNING))
            )
    return out


def _check_rest(schedule: Schedule, emp: Employee, history: History) -> list[Violation]:
    """Po zmianie 15-23 nie wolno mieć zmiany 7-15 następnego dnia (także na przełomie tygodni)."""
    out: list[Violation] = []
    slots = set(schedule.slots_of(emp.id))
    monday_morning = Slot(0, Shift.MORNING)
    if emp.id in history.prev_sunday_evening and monday_morning in slots:
        out.append(
            Violation(Rule.REST_11H, f"{emp.name}: {monday_morning.label()} po niedzielnej zmianie 15-23 z poprzedniego tygodnia", emp.id, monday_morning)
        )
    for day in range(DAYS_IN_WEEK - 1):
        next_morning = Slot(day + 1, Shift.MORNING)
        if Slot(day, Shift.EVENING) in slots and next_morning in slots:
            out.append(Violation(Rule.REST_11H, f"{emp.name}: {next_morning.label()} zaraz po zmianie 15-23", emp.id, next_morning))
    return out


def _check_hours_limit(schedule: Schedule, emp: Employee) -> list[Violation]:
    hours = schedule.hours_of(emp.id)
    if hours > emp.weekly_hours_limit:
        return [Violation(Rule.HOURS_LIMIT, f"{emp.name}: {hours} h przy limicie {emp.weekly_hours_limit} h", emp.id)]
    return []


# --- reguły miękkie --------------------------------------------------------


def _check_hours_balance(schedule: Schedule, employees: list[Employee]) -> list[Violation]:
    """Równe godziny liczone względem limitu każdej osoby (decyzja: proporcjonalnie do etatu).

    Najbardziej obciążona osoba wyznacza wskaźnik godziny/limit. Ostrzegamy, gdy ktoś ma
    o więcej niż HOURS_BALANCE_TOLERANCE godzin mniej, niż wynikałoby z tego wskaźnika
    dla jego limitu. Osoby na własnym limicie nie są traktowane jako "pokrzywdzone".
    """
    staff = [e for e in employees if e.weekly_hours_limit >= SHIFT_HOURS]
    if not staff:
        return []
    hours = {e.id: schedule.hours_of(e.id) for e in staff}
    top_ratio = max(hours[e.id] / e.weekly_hours_limit for e in staff)
    out: list[Violation] = []
    for e in staff:
        h = hours[e.id]
        expected = min(e.weekly_hours_limit, top_ratio * e.weekly_hours_limit)
        if h < e.weekly_hours_limit and expected - h > HOURS_BALANCE_TOLERANCE:
            out.append(
                Violation(
                    Rule.HOURS_BALANCE,
                    f"{e.name}: {h} h z {e.weekly_hours_limit} h limitu, przy obciążeniu innych ok. {round(expected)} h",
                    e.id,
                )
            )
    return out


def _check_weekend_fairness(schedule: Schedule, employees: list[Employee], history: History) -> list[Violation]:
    """Liczba zmian weekendowych (historia + bieżący tydzień) nie powinna się zbytnio różnić."""
    if not employees:
        return []
    totals = {
        e.id: history.weekend_count(e.id) + schedule.weekend_shifts_of(e.id) for e in employees
    }
    low = min(totals.values())
    out: list[Violation] = []
    for e in employees:
        if totals[e.id] - low > WEEKEND_TOLERANCE:
            out.append(
                Violation(Rule.WEEKEND_FAIRNESS, f"{e.name}: {totals[e.id]} zmian weekendowych (najmniej: {low})", e.id)
            )
    return out
