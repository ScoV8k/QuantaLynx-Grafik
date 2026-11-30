"""Układanie tygodniowego grafiku solverem CP-SAT (OR-Tools).

Model:
- zmienna x[e, slot] = 1, gdy pracownik e pracuje na danej zmianie,
- reguły twarde z CLAUDE.md jako ograniczenia, poza obsadą "2 osoby",
- obsada ma zmienną niedoboru short[slot] z ogromną karą, żeby solver zawsze zwrócił
  grafik. Niedoobsadzona zmiana dostaje powód wyliczony po rozwiązaniu.

Cel (minimalizacja ważonej sumy kar, wagi od najważniejszej):
1. niedobór obsady,
2. przydział przy "wolę nie",
3. odchylenie liczby zmian od celu proporcjonalnego do limitu godzin (równe godziny),
4. maksymalna liczba zmian weekendowych (historia + bieżący tydzień) na osobę.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

from ortools.sat.python import cp_model

from grafik.domain import (
    ALL_SLOTS,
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

DEFAULT_TIME_LIMIT_S = 10.0

# Wagi celu. Niedobór musi dominować nad sumą wszystkich pozostałych kar.
W_SHORTAGE = 100_000
W_PREFER_NOT = 100
W_HOURS_DEVIATION = 10
W_WEEKEND_MAX = 30


@dataclass
class SolveResult:
    schedule: Schedule
    status: str  # OPTIMAL / FEASIBLE / NO_SOLUTION
    objective: float | None
    wall_time_s: float

    @property
    def optimal(self) -> bool:
        return self.status == "OPTIMAL"


def solve(
    employees: list[Employee],
    preferences: dict[int, Preferences],
    history: History | None = None,
    time_limit_s: float = DEFAULT_TIME_LIMIT_S,
    num_workers: int = 8,
) -> SolveResult:
    history = history or History()
    prefs = {e.id: preferences.get(e.id) or Preferences.no_response(e.id) for e in employees}

    model = cp_model.CpModel()
    x: dict[tuple[int, Slot], cp_model.IntVar] = {
        (e.id, s): model.new_bool_var(f"x_{e.id}_{s.day}_{s.shift.name}") for e in employees for s in ALL_SLOTS
    }

    # --- reguły twarde -----------------------------------------------------
    for e in employees:
        for s in ALL_SLOTS:
            if prefs[e.id].availability(s) is Availability.CANNOT:
                model.add(x[e.id, s] == 0)
        for day in range(DAYS_IN_WEEK):
            model.add_at_most_one(x[e.id, Slot(day, sh)] for sh in Shift)
        for day in range(DAYS_IN_WEEK - 1):
            model.add(x[e.id, Slot(day, Shift.EVENING)] + x[e.id, Slot(day + 1, Shift.MORNING)] <= 1)
        if e.id in history.prev_sunday_evening:
            model.add(x[e.id, Slot(0, Shift.MORNING)] == 0)
        model.add(sum(x[e.id, s] for s in ALL_SLOTS) * SHIFT_HOURS <= e.weekly_hours_limit)

    # --- obsada z niedoborem ------------------------------------------------
    short: dict[Slot, cp_model.IntVar] = {}
    for s in ALL_SLOTS:
        short[s] = model.new_int_var(0, STAFF_PER_SHIFT, f"short_{s.day}_{s.shift.name}")
        model.add(sum(x[e.id, s] for e in employees) + short[s] == STAFF_PER_SHIFT)

    # --- reguły miękkie ------------------------------------------------------
    prefer_not_terms = [
        x[e.id, s] for e in employees for s in ALL_SLOTS if prefs[e.id].availability(s) is Availability.PREFER_NOT
    ]

    hours_dev_terms = []
    total_limit = sum(e.weekly_hours_limit for e in employees)
    total_shifts = len(ALL_SLOTS) * STAFF_PER_SHIFT
    for e in employees:
        if total_limit == 0:
            break
        # cel w "zmianach x100", żeby uniknąć ułamków
        target = min(
            round(100 * total_shifts * e.weekly_hours_limit / total_limit),
            100 * (e.weekly_hours_limit // SHIFT_HOURS),
        )
        n_shifts = sum(x[e.id, s] for s in ALL_SLOTS)
        dev = model.new_int_var(0, 100 * len(ALL_SLOTS), f"dev_{e.id}")
        model.add_abs_equality(dev, 100 * n_shifts - target)
        hours_dev_terms.append(dev)

    weekend_slots = [s for s in ALL_SLOTS if s.is_weekend]
    max_hist = max(history.weekend_shift_counts.values(), default=0)
    weekend_max = model.new_int_var(0, max_hist + len(weekend_slots), "weekend_max")
    for e in employees:
        total = history.weekend_shift_counts.get(e.id, 0) + sum(x[e.id, s] for s in weekend_slots)
        model.add(weekend_max >= total)

    # odchylenia godzin są w jednostkach 1/100 zmiany, więc pozostałe kary mnożymy przez 100
    model.minimize(
        100 * W_SHORTAGE * sum(short.values())
        + 100 * W_PREFER_NOT * sum(prefer_not_terms)
        + W_HOURS_DEVIATION * sum(hours_dev_terms)
        + 100 * W_WEEKEND_MAX * weekend_max
    )

    # --- rozwiązanie -----------------------------------------------------------
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit_s
    solver.parameters.num_workers = num_workers
    solver.parameters.random_seed = 0
    status = solver.solve(model)

    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        reason = "solver nie znalazł rozwiązania w limicie czasu"
        return SolveResult(
            schedule=Schedule(assignments={}, empty_reasons={s: reason for s in ALL_SLOTS}),
            status="NO_SOLUTION",
            objective=None,
            wall_time_s=solver.wall_time,
        )

    assignments = {s: [e.id for e in employees if solver.value(x[e.id, s])] for s in ALL_SLOTS}
    schedule = Schedule(assignments=assignments)
    for s in ALL_SLOTS:
        if len(assignments[s]) < STAFF_PER_SHIFT:
            schedule.empty_reasons[s] = explain_shortage(s, schedule, employees, prefs, history)

    return SolveResult(
        schedule=schedule,
        status="OPTIMAL" if status == cp_model.OPTIMAL else "FEASIBLE",
        objective=solver.objective_value,
        wall_time_s=solver.wall_time,
    )


def explain_shortage(
    slot: Slot,
    schedule: Schedule,
    employees: list[Employee],
    prefs: dict[int, Preferences],
    history: History,
) -> str:
    """Opisuje po polsku, dlaczego osoby spoza zmiany nie mogły jej objąć."""
    staffed = schedule.employees_on(slot)
    reasons: Counter[str] = Counter()
    for e in employees:
        if e.id in staffed:
            continue
        reasons[_blocker(e, slot, schedule, prefs[e.id], history)] += 1

    head = f"obsada {len(staffed)}/{STAFF_PER_SHIFT}"
    if not employees:
        return f"{head}: brak pracowników"
    parts = [f"{n}× {why}" for why, n in reasons.most_common()]
    return f"{head}: " + ", ".join(parts)


def _blocker(e: Employee, slot: Slot, schedule: Schedule, prefs: Preferences, history: History) -> str:
    """Pierwszy powód, dla którego pracownik e nie może wejść na slot w danym grafiku."""
    if prefs.availability(slot) is Availability.CANNOT:
        return "nie może"
    own = set(schedule.slots_of(e.id))
    if any(s.day == slot.day for s in own):
        return "ma już zmianę tego dnia"
    if slot.shift is Shift.MORNING:
        if slot.day == 0 and e.id in history.prev_sunday_evening:
            return "odpoczynek po niedzielnej zmianie 15-23"
        if slot.day > 0 and Slot(slot.day - 1, Shift.EVENING) in own:
            return "odpoczynek po zmianie 15-23"
    if slot.shift is Shift.EVENING and slot.day < DAYS_IN_WEEK - 1 and Slot(slot.day + 1, Shift.MORNING) in own:
        return "następnego dnia ma zmianę 7-15"
    if (len(own) + 1) * SHIFT_HOURS > e.weekly_hours_limit:
        return "wyczerpany limit godzin"
    return "dostępny, ale nieprzydzielony"
