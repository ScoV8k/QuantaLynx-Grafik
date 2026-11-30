"""Układanie tygodniowego grafiku solverem CP-SAT (OR-Tools).

Model:
- zmienna x[e, slot] = 1, gdy pracownik e pracuje na danej zmianie,
- reguły twarde z CLAUDE.md jako ograniczenia, poza obsadą "2 osoby",
- obsada ma zmienną niedoboru short[slot] z ogromną karą, żeby solver zawsze zwrócił
  grafik. Niedoobsadzona zmiana dostaje powód wyliczony po rozwiązaniu.

Cel (minimalizacja ważonej sumy kar, wagi od najważniejszej):
1. niedobór obsady,
2. przydział przy "wolę nie",
3. równe godziny: suma kwadratów obciążenia (godziny / limit osoby). Kwadrat karze
   rozrzut, więc wyrównuje godziny także przy niedoborze ludzi, a liczenie względem
   limitu jest spójne z walidatorem (decyzja: proporcjonalnie do etatu),
4. sprawiedliwe weekendy: suma kwadratów (historia + bieżący tydzień) na osobę.
   Nowa osoba bez historii dostaje średnią zespołu (History.weekend_count).

Domyślnie num_workers=1: wynik jest powtarzalny, a instancja jest mała (setne sekundy).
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
W_SHORTAGE = 10_000_000
W_PREFER_NOT = 1_000
W_HOURS = 1  # mnożone przez współczynnik osoby, patrz _hours_coef
W_WEEKEND = 100
# Przesunięcie jednej zmiany z osoby z 5 zmianami do osoby z 3 (limit 40 h) daje 2*100 = 200,
# czyli mniej niż jedno "wolę nie" (1000): "wolę nie" ma pierwszeństwo przed wyrównaniem.

NO_SOLUTION_TIMEOUT = "solver nie znalazł rozwiązania w limicie czasu"
NO_SOLUTION_INFEASIBLE = "błąd modelu: brak dopuszczalnego rozwiązania"


@dataclass
class SolveResult:
    schedule: Schedule
    status: str  # OPTIMAL / FEASIBLE / NO_SOLUTION
    objective: float | None
    wall_time_s: float

    @property
    def optimal(self) -> bool:
        return self.status == "OPTIMAL"

    @property
    def usable(self) -> bool:
        """NO_SOLUTION daje pusty grafik z powodami, który przeszedłby blocking_violations().
        Cykl musi sprawdzać to pole, zanim pozwoli zaakceptować grafik."""
        return self.status != "NO_SOLUTION"


def solve(
    employees: list[Employee],
    preferences: dict[int, Preferences],
    history: History | None = None,
    time_limit_s: float = DEFAULT_TIME_LIMIT_S,
    num_workers: int = 1,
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

    n_shifts = {e.id: sum(x[e.id, s] for s in ALL_SLOTS) for e in employees}
    hours_terms = []
    for e in employees:
        if e.weekly_hours_limit < SHIFT_HOURS:
            continue  # i tak nie może mieć żadnej zmiany
        sq = model.new_int_var(0, DAYS_IN_WEEK**2, f"sq_{e.id}")
        model.add_multiplication_equality(sq, [n_shifts[e.id], n_shifts[e.id]])
        hours_terms.append(_hours_coef(e) * sq)

    weekend_slots = [s for s in ALL_SLOTS if s.is_weekend]
    weekend_terms = []
    for e in employees:
        base = history.weekend_count(e.id)
        hi = base + len(weekend_slots)
        total = model.new_int_var(base, hi, f"wk_{e.id}")
        model.add(total == base + sum(x[e.id, s] for s in weekend_slots))
        sq = model.new_int_var(0, hi * hi, f"wksq_{e.id}")
        model.add_multiplication_equality(sq, [total, total])
        weekend_terms.append(sq)

    model.minimize(
        W_SHORTAGE * sum(short.values())
        + W_PREFER_NOT * sum(prefer_not_terms)
        + W_HOURS * sum(hours_terms)
        + W_WEEKEND * sum(weekend_terms)
    )

    # --- rozwiązanie -----------------------------------------------------------
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit_s
    solver.parameters.num_workers = num_workers
    solver.parameters.random_seed = 0
    status = solver.solve(model)

    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        reason = NO_SOLUTION_TIMEOUT if status == cp_model.UNKNOWN else NO_SOLUTION_INFEASIBLE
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
            schedule.empty_reasons[s] = explain_shortage(
                s, schedule, employees, prefs, history, timed_out=status != cp_model.OPTIMAL
            )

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
    timed_out: bool = False,
) -> str:
    """Opisuje po polsku, dlaczego osoby spoza zmiany nie mogły jej objąć."""
    staffed = schedule.employees_on(slot)
    reasons: Counter[str] = Counter()
    for e in employees:
        if e.id in staffed:
            continue
        why = _blocker(e, slot, schedule, prefs[e.id], history)
        if why == AVAILABLE_UNASSIGNED and timed_out:
            why += " (limit czasu solvera)"
        reasons[why] += 1

    head = f"obsada {len(staffed)}/{STAFF_PER_SHIFT}"
    if not employees:
        return f"{head}: brak pracowników"
    parts = [f"{n}× {why}" for why, n in reasons.most_common()]
    return f"{head}: " + ", ".join(parts)


AVAILABLE_UNASSIGNED = "dostępny, ale nieprzydzielony"


def _hours_coef(e: Employee) -> int:
    """Waga kwadratu liczby zmian: 100 * 40 / limit (dla 40 h = 100, dla 20 h = 200).

    Minimum sumy n_i^2 / limit_i przy stałej liczbie zmian wypada dla n_i proporcjonalnych
    do limit_i, czyli równego obciążenia względem etatu. (Waga 1/limit^2 dawałaby
    n_i proporcjonalne do limit_i^2 i krzywdziła niepełne etaty.)"""
    return round(100 * 40 / e.weekly_hours_limit)


def _blocker(e: Employee, slot: Slot, schedule: Schedule, prefs: Preferences, history: History) -> str:
    """Główny powód, dla którego pracownik e nie może wejść na slot w danym grafiku.

    Najpierw przyczyny stałe (niezależne od reszty grafiku), potem te, które wynikają
    z innych przydziałów tej osoby.
    """
    # stałe
    if prefs.availability(slot) is Availability.CANNOT:
        return "nie może"
    if e.weekly_hours_limit < SHIFT_HOURS:
        return "limit godzin poniżej jednej zmiany"
    if slot == Slot(0, Shift.MORNING) and e.id in history.prev_sunday_evening:
        return "odpoczynek po niedzielnej zmianie 15-23"
    # zależne od grafiku
    own = set(schedule.slots_of(e.id))
    if any(s.day == slot.day for s in own):
        return "ma już zmianę tego dnia"
    if slot.shift is Shift.MORNING and slot.day > 0 and Slot(slot.day - 1, Shift.EVENING) in own:
        return "odpoczynek po zmianie 15-23"
    if slot.shift is Shift.EVENING and slot.day < DAYS_IN_WEEK - 1 and Slot(slot.day + 1, Shift.MORNING) in own:
        return "następnego dnia ma zmianę 7-15"
    if (len(own) + 1) * SHIFT_HOURS > e.weekly_hours_limit:
        return "wyczerpany limit godzin"
    return AVAILABLE_UNASSIGNED
