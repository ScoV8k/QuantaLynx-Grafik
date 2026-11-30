"""Model widoku: przekłada wynik cyklu na proste dane dla szablonów. Bez HTTP i bez SQL."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

from grafik import cycle, db, stats
from grafik.domain import (
    ALL_SLOTS,
    DAY_NAMES,
    SHIFT_HOURS,
    STAFF_PER_SHIFT,
    Availability,
    Employee,
    History,
    Preferences,
    Schedule,
    Shift,
    Slot,
    WeekStatus,
)
from grafik.rules import Rule, Severity, Violation, blocking_violations

MONTHS_GEN = ("stycznia", "lutego", "marca", "kwietnia", "maja", "czerwca", "lipca", "sierpnia", "września",
              "października", "listopada", "grudnia")
MIN_YEAR, MAX_YEAR = 2000, 2100  # zakres miesięcy w statystykach (chroni przed przepełnieniem dat)
MONTHS_NOM = ("styczeń", "luty", "marzec", "kwiecień", "maj", "czerwiec", "lipiec", "sierpień", "wrzesień",
              "październik", "listopad", "grudzień")
DAY_NAMES_FULL = ("Poniedziałek", "Wtorek", "Środa", "Czwartek", "Piątek", "Sobota", "Niedziela")
SHIFT_LABEL = {Shift.MORNING: "7–15", Shift.EVENING: "15–23"}

STEPS = (
    (WeekStatus.COLLECTING, "Zbieranie"),
    (WeekStatus.GENERATED, "Grafik do sprawdzenia"),
    (WeekStatus.PUBLISHED, "Rozesłany"),
)
_STEP_ORDER = {WeekStatus.DRAFT: 0, WeekStatus.COLLECTING: 1, WeekStatus.GENERATED: 2, WeekStatus.PUBLISHED: 3}


def week_label(start: date) -> str:
    end = start + timedelta(days=6)
    if start.month == end.month:
        return f"{start.day}–{end.day} {MONTHS_GEN[end.month - 1]} {end.year}"
    return f"{start.day} {MONTHS_GEN[start.month - 1]} – {end.day} {MONTHS_GEN[end.month - 1]} {end.year}"


def day_headers(start: date) -> list[dict]:
    return [
        {"short": DAY_NAMES[d], "date": f"{(start + timedelta(days=d)).day}.{(start + timedelta(days=d)).month}",
         "weekend": d >= 5}
        for d in range(7)
    ]


def stepper(status: WeekStatus) -> list[dict]:
    """Etapy tygodnia: done / current / todo."""
    current = _STEP_ORDER[status]
    out = []
    for st, label in STEPS:
        pos = _STEP_ORDER[st]
        state = "done" if pos < current or (st is WeekStatus.PUBLISHED and status is WeekStatus.PUBLISHED) else (
            "current" if pos == current else "todo")
        out.append({"label": label, "state": state})
    return out


def initials(name: str) -> str:
    return "".join(part[0] for part in name.split()[:2]).upper()


# --- grafik ------------------------------------------------------------------------


@dataclass
class Cell:
    slot: Slot
    kind: str | None  # "m" / "e" / None
    prefer_not: bool = False
    violation: bool = False


@dataclass
class Row:
    employee: Employee
    cells: list[list[Cell]]  # na każdy dzień: 0, 1 albo (ręcznie, z naruszeniem) 2 zmiany
    hours: int
    pct: int
    no_response: bool
    over_limit: bool
    weekend_shifts: int
    full: bool = False  # wypełniony limit tygodniowy (np. 40/40 h)


@dataclass
class Coverage:
    slot: Slot
    count: int
    reason: str | None

    @property
    def full(self) -> bool:
        return self.count >= STAFF_PER_SHIFT


@dataclass
class ScheduleView:
    rows: list[Row]
    coverage: list[list[Coverage]]  # [dzień][0 = rano, 1 = popołudnie]
    total_hours: int
    staffed: int
    hard: list[str]  # komunikaty naruszeń twardych (bez niedoborów obsady – te są w `understaffed`)
    soft: list[str]
    blocking: list[str]
    understaffed: list[Coverage] = field(default_factory=list)


def _message(v: Violation, names: dict[int, str]) -> str:
    """Komunikat dla menadżerki. Nieaktywna osoba na grafiku: nazwisko zamiast numeru."""
    if v.rule is Rule.UNKNOWN_EMPLOYEE and v.slot is not None:
        name = names.get(v.employee_id, f"pracownik #{v.employee_id}")
        return f"{v.slot.label()}: {name} jest nieaktywny(a) – zmień obsadę tej zmiany"
    return v.message


def schedule_view(ov: cycle.WeekOverview, names: dict[int, str] | None = None) -> ScheduleView | None:
    """`names`: wszyscy pracownicy, także nieaktywni (do komunikatów o osobach usuniętych z zespołu)."""
    if ov.schedule is None:
        return None
    names = names or {e.id: e.name for e in ov.employees}
    schedule = ov.schedule
    active = {e.id for e in ov.employees}
    flagged = {(v.employee_id, v.slot) for v in ov.violations if v.severity is Severity.HARD and v.slot}
    over = {v.employee_id for v in ov.violations if v.rule is Rule.HOURS_LIMIT}
    rows = []
    for e in ov.employees:
        prefs = ov.preferences.get(e.id) or Preferences.no_response(e.id)
        own = set(schedule.slots_of(e.id))
        days = []
        for day in range(7):
            days.append([
                Cell(
                    slot=slot,
                    kind="m" if slot.shift is Shift.MORNING else "e",
                    prefer_not=prefs.availability(slot) is Availability.PREFER_NOT,
                    violation=(e.id, slot) in flagged,
                )
                for slot in (Slot(day, Shift.MORNING), Slot(day, Shift.EVENING)) if slot in own
            ])
        hours = schedule.hours_of(e.id)
        rows.append(Row(
            employee=e, cells=days, hours=hours,
            pct=min(100, round(100 * hours / e.weekly_hours_limit)) if e.weekly_hours_limit else 0,
            no_response=e.id not in ov.preferences and ov.week.status is not WeekStatus.DRAFT,
            over_limit=e.id in over,
            weekend_shifts=schedule.weekend_shifts_of(e.id),
            full=bool(e.weekly_hours_limit) and hours >= e.weekly_hours_limit,
        ))
    coverage = [
        [Coverage(s, len([i for i in schedule.employees_on(s) if i in active]), schedule.empty_reasons.get(s))
         for s in (Slot(d, Shift.MORNING), Slot(d, Shift.EVENING))]
        for d in range(7)
    ]
    flat = [c for day in coverage for c in day]
    return ScheduleView(
        rows=rows,
        coverage=coverage,
        total_hours=sum(r.hours for r in rows),
        staffed=sum(1 for c in flat if c.full),
        hard=[_message(v, names) for v in ov.hard_violations if v.rule is not Rule.UNDERSTAFFED],
        soft=[v.message for v in ov.soft_violations],
        blocking=[_message(v, names) for v in blocking_violations(ov.violations) if v.rule is not Rule.UNDERSTAFFED],
        understaffed=[c for c in flat if not c.full],
    )


# --- edycja jednej zmiany -----------------------------------------------------------


@dataclass
class Candidate:
    employee: Employee
    checked: bool
    availability: str  # "can" / "prefer_not" / "cannot" / "no_answer"
    hours: int
    problems: list[str]


def candidates(employees: list[Employee], preferences: dict[int, Preferences], schedule: Schedule,
               history: History, slot: Slot, next_monday_morning: frozenset[int] = frozenset()) -> list[Candidate]:
    """Kto może wejść na zmianę. Problemy pokazujemy, ale nie blokujemy: w nagłej sytuacji
    menadżerka może świadomie złamać zasadę (publikacja wymaga wtedy potwierdzenia)."""
    on_slot = set(schedule.employees_on(slot))
    out = []
    for e in employees:
        prefs = preferences.get(e.id)
        own = set(schedule.slots_of(e.id)) - {slot}
        problems = []
        availability = "no_answer" if prefs is None else {
            Availability.CAN: "can", Availability.PREFER_NOT: "prefer_not", Availability.CANNOT: "cannot",
        }[prefs.availability(slot)]
        if availability == "cannot":
            problems.append("zgłosił(a) „nie mogę”")
        if any(s.day == slot.day for s in own):
            problems.append("ma już zmianę tego dnia")
        if slot.shift is Shift.MORNING:
            if slot.day == 0 and e.id in history.prev_sunday_evening:
                problems.append("odpoczynek po niedzielnej zmianie 15–23")
            elif slot.day > 0 and Slot(slot.day - 1, Shift.EVENING) in own:
                problems.append("odpoczynek po zmianie 15–23 dzień wcześniej")
        if slot.shift is Shift.EVENING and slot.day < 6 and Slot(slot.day + 1, Shift.MORNING) in own:
            problems.append("następnego dnia ma zmianę 7–15")
        if slot == Slot(6, Shift.EVENING) and e.id in next_monday_morning:
            problems.append("w następnym tygodniu ma poniedziałek 7–15")
        hours = len(own) * SHIFT_HOURS
        if hours + SHIFT_HOURS > e.weekly_hours_limit:
            problems.append(f"przekroczy limit {e.weekly_hours_limit} h")
        out.append(Candidate(e, e.id in on_slot, availability, hours, problems))
    # najpierw osoby na zmianie, potem bez problemów, potem reszta
    out.sort(key=lambda c: (not c.checked, bool(c.problems), c.availability != "can", c.employee.name))
    return out


def slot_title(start: date, slot: Slot) -> str:
    d = start + timedelta(days=slot.day)
    return f"{DAY_NAMES_FULL[slot.day]} {d.day}.{d.month}"


def all_slots() -> tuple[Slot, ...]:
    return ALL_SLOTS


# --- statystyki miesiąca ------------------------------------------------------------


def parse_month(value: str | None, today: date) -> tuple[int, int]:
    """`2026-11` -> (2026, 11); niepoprawna wartość lub rok spoza 2000–2100 = bieżący miesiąc."""
    try:
        year, month = (int(p) for p in (value or "").split("-"))
        date(year, month, 1)
    except ValueError:
        return today.year, today.month
    if not MIN_YEAR <= year <= MAX_YEAR:
        return today.year, today.month
    return year, month


def shift_month(year: int, month: int, delta: int) -> str:
    idx = year * 12 + month - 1 + delta
    return f"{idx // 12:04d}-{idx % 12 + 1:02d}"


def month_label(year: int, month: int) -> str:
    return f"{MONTHS_NOM[month - 1].capitalize()} {year}"


def short_date(d: date) -> str:
    return f"{d.day}.{d.month:02d}"


def week_range(start: date) -> str:
    end = start + timedelta(days=6)
    return f"{short_date(start)}–{short_date(end)}"


def pln(amount: int) -> str:
    """1280 -> „1 280 zł” (spacja niełamliwa między tysiącami)."""
    return f"{amount:,}".replace(",", "\u00a0") + "\u00a0zł"


def stats_rows(ms: stats.MonthStats) -> list[stats.EmployeeMonth]:
    """Osoby z największą liczbą godzin na górze."""
    return sorted(ms.rows, key=lambda r: (-r.hours, r.employee.name))
