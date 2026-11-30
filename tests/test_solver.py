"""Testy solvera CP-SAT (src/grafik/solver.py).

Każdy wynik weryfikujemy niezależnym walidatorem (`rules.blocking_violations`) oraz
asercjami na własnościach grafiku (godziny, liczby, powody), a nie na konkretnych przydziałach.
Solver zawsze dostaje `num_workers=1` (determinizm) i krótki limit czasu.
"""

from __future__ import annotations

import random
import time

from conftest import make_employees, make_preferences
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
from grafik.rules import HOURS_BALANCE_TOLERANCE, Rule, blocking_violations, validate
from grafik.solver import SolveResult, solve

TIME_LIMIT_S = 5.0
MON_M, MON_E = Slot(0, Shift.MORNING), Slot(0, Shift.EVENING)
WEEKEND = [s for s in ALL_SLOTS if s.is_weekend]


def run(
    employees: list[Employee],
    preferences: dict[int, Preferences] | None = None,
    history: History | None = None,
    time_limit_s: float = TIME_LIMIT_S,
) -> SolveResult:
    return solve(employees, preferences or {}, history, time_limit_s=time_limit_s, num_workers=1)


def blocking(result: SolveResult, employees, preferences=None, history=None):
    return blocking_violations(validate(result.schedule, employees, preferences or {}, history))


def soft_rules(result: SolveResult, employees, preferences=None, history=None) -> list[Rule]:
    return [v.rule for v in validate(result.schedule, employees, preferences or {}, history)]


def everywhere(employee_id: int, availability: Availability) -> Preferences:
    return make_preferences(employee_id, [(s, availability) for s in ALL_SLOTS])


def assert_fully_staffed(schedule: Schedule) -> None:
    for s in ALL_SLOTS:
        assert len(set(schedule.employees_on(s))) == STAFF_PER_SHIFT, f"{s.label()}: {schedule.employees_on(s)}"
    assert schedule.empty_reasons == {}


# --- A. testy podstawowe ----------------------------------------------------


def test_full_schedule_for_eight_employees_without_preferences():
    emps = make_employees(8)
    prefs = {e.id: make_preferences(e.id) for e in emps}
    result = run(emps, prefs)
    assert result.status == "OPTIMAL"
    assert_fully_staffed(result.schedule)
    assert blocking(result, emps, prefs) == []


def test_full_schedule_for_seven_employees_without_preferences():
    emps = make_employees(7)
    result = run(emps, {e.id: make_preferences(e.id) for e in emps})
    assert result.status == "OPTIMAL"
    assert_fully_staffed(result.schedule)
    assert blocking(result, emps) == []


def test_nobody_responded_gives_full_schedule():
    emps = make_employees(7)
    result = run(emps, {})
    assert result.status in ("OPTIMAL", "FEASIBLE")
    assert_fully_staffed(result.schedule)
    assert blocking(result, emps) == []


def test_cannot_everywhere_gives_zero_hours():
    emps = make_employees(8)
    prefs = {1: everywhere(1, Availability.CANNOT)}
    result = run(emps, prefs)
    assert result.schedule.hours_of(1) == 0
    assert blocking(result, emps, prefs) == []


def test_cannot_on_single_slot_is_respected():
    emps = make_employees(8)
    prefs = {e.id: make_preferences(e.id, [(MON_M, Availability.CANNOT)]) for e in emps[:6]}
    result = run(emps, prefs)
    assert set(result.schedule.employees_on(MON_M)) <= {7, 8}
    assert blocking(result, emps, prefs) == []


def test_no_monday_morning_after_previous_sunday_evening():
    emps = make_employees(8)
    history = History(prev_sunday_evening=frozenset({1, 2, 3, 4, 5, 6}))
    result = run(emps, {}, history)
    assert not set(result.schedule.employees_on(MON_M)) & {1, 2, 3, 4, 5, 6}
    assert_fully_staffed(result.schedule)
    assert blocking(result, emps, {}, history) == []


def test_hours_limit_16_allows_at_most_two_shifts():
    emps = make_employees(8, limits={1: 16, 2: 16})
    result = run(emps, {})
    assert result.schedule.hours_of(1) <= 16
    assert result.schedule.hours_of(2) <= 16
    assert blocking(result, emps) == []


def test_no_employee_has_two_shifts_on_one_day():
    emps = make_employees(7)
    result = run(emps, {})
    for e in emps:
        days = [s.day for s in result.schedule.slots_of(e.id)]
        assert len(days) == len(set(days)), f"{e.name}: {days}"
    assert blocking(result, emps) == []


def test_eleven_hours_rest_within_week():
    emps = make_employees(7)
    result = run(emps, {})
    for e in emps:
        own = set(result.schedule.slots_of(e.id))
        for day in range(DAYS_IN_WEEK - 1):
            assert not (Slot(day, Shift.EVENING) in own and Slot(day + 1, Shift.MORNING) in own), (
                f"{e.name}: {Slot(day + 1, Shift.MORNING).label()} po wieczorze"
            )
    assert Rule.REST_11H not in soft_rules(result, emps)
    assert blocking(result, emps) == []


def test_all_prefer_not_everywhere_still_fully_staffed():
    emps = make_employees(8)
    prefs = {e.id: everywhere(e.id, Availability.PREFER_NOT) for e in emps}
    result = run(emps, prefs)
    assert_fully_staffed(result.schedule)
    assert blocking(result, emps, prefs) == []


def test_prefer_not_avoided_when_alternatives_exist():
    emps = make_employees(8)
    prefs = {1: make_preferences(1, [(MON_M, Availability.PREFER_NOT)])}
    result = run(emps, prefs)
    assert 1 not in result.schedule.employees_on(MON_M)
    assert Rule.PREFER_NOT not in soft_rules(result, emps, prefs)
    assert blocking(result, emps, prefs) == []


def test_too_few_employees_leaves_understaffed_shifts_with_reasons():
    emps = make_employees(3)
    result = run(emps, {})
    understaffed = [s for s in ALL_SLOTS if len(result.schedule.employees_on(s)) < STAFF_PER_SHIFT]
    assert understaffed, "3 osoby nie mogą obsadzić 28 miejsc"
    for s in understaffed:
        assert result.schedule.empty_reasons.get(s, "").strip(), f"{s.label()} bez powodu"
    assert blocking(result, emps) == []


def test_all_cannot_leaves_every_slot_empty_with_reason():
    emps = make_employees(4)
    prefs = {e.id: everywhere(e.id, Availability.CANNOT) for e in emps}
    result = run(emps, prefs)
    for s in ALL_SLOTS:
        assert result.schedule.employees_on(s) == []
        assert "nie może" in result.schedule.empty_reasons[s]
    assert blocking(result, emps, prefs) == []


def test_zero_employees_gives_no_staff_reason_for_every_slot():
    result = run([], {})
    for s in ALL_SLOTS:
        assert result.schedule.employees_on(s) == []
        assert result.schedule.empty_reasons[s] == "obsada 0/2: brak pracowników"
    assert blocking(result, []) == []


def test_preferences_of_unknown_employee_are_ignored():
    emps = make_employees(7)
    prefs = {99: everywhere(99, Availability.CANNOT), 1: make_preferences(1)}
    result = run(emps, prefs)
    assert all(99 not in result.schedule.employees_on(s) for s in ALL_SLOTS)
    assert_fully_staffed(result.schedule)
    assert blocking(result, emps, prefs) == []


def test_larger_random_instance_finishes_within_time_limit():
    rng = random.Random(1)
    emps = make_employees(10)
    choices = list(Availability)
    prefs = {e.id: make_preferences(e.id, [(s, rng.choice(choices)) for s in ALL_SLOTS]) for e in emps}
    start = time.perf_counter()
    result = run(emps, prefs, time_limit_s=4.0)
    elapsed = time.perf_counter() - start
    assert elapsed < 5.0
    assert result.status in ("OPTIMAL", "FEASIBLE")
    assert blocking(result, emps, prefs) == []


# --- B. uwagi reviewera -------------------------------------------------------


def _weekend_cannot_scenario() -> tuple[list[Employee], dict[int, Preferences]]:
    emps = make_employees(6)
    prefs = {e.id: make_preferences(e.id, [(s, Availability.CANNOT) for s in WEEKEND]) for e in emps}
    return emps, prefs


def test_hours_balanced_when_shifts_are_scarce():
    emps, prefs = _weekend_cannot_scenario()
    result = run(emps, prefs)
    hours = [result.schedule.hours_of(e.id) for e in emps]
    assert blocking(result, emps, prefs) == []
    assert max(hours) - min(hours) <= HOURS_BALANCE_TOLERANCE, f"godziny: {hours}"
    assert Rule.HOURS_BALANCE not in soft_rules(result, emps, prefs)


def test_solver_hours_balance_consistent_with_validator():
    emps = make_employees(10) + [Employee(11, "Igor Niby", 16)]
    result = run(emps, {})
    assert result.status == "OPTIMAL"
    assert blocking(result, emps) == []
    hours = {e.id: result.schedule.hours_of(e.id) for e in emps}
    assert Rule.HOURS_BALANCE not in soft_rules(result, emps), f"godziny: {hours}"


def test_weekends_fair_with_history():
    emps = make_employees(8)
    history = History(weekend_shift_counts={1: 4, 2: 2, 3: 2, 4: 2})
    result = run(emps, {}, history)
    totals = {e.id: history.weekend_shift_counts.get(e.id, 0) + result.schedule.weekend_shifts_of(e.id) for e in emps}
    assert blocking(result, emps, {}, history) == []
    assert Rule.WEEKEND_FAIRNESS not in soft_rules(result, emps, {}, history), f"weekendy: {totals}"


def test_very_high_hours_limit_gives_one_shift_per_day():
    emps = [Employee(1, "Ala Testowa", 200)]
    result = run(emps, {})
    assert result.status != "NO_SOLUTION"
    assert len(result.schedule.slots_of(1)) == DAYS_IN_WEEK
    assert blocking(result, emps) == []


def test_shortage_reason_mentions_rest_after_previous_sunday():
    emps = make_employees(3)
    prefs = {e.id: everywhere(e.id, Availability.PREFER_NOT) for e in emps}
    history = History(prev_sunday_evening=frozenset({1, 2}))
    result = run(emps, prefs, history)
    assert blocking(result, emps, prefs, history) == []
    reason = result.schedule.empty_reasons.get(MON_M, "")
    assert "odpoczynek po niedzielnej zmianie" in reason, f"powód: {reason!r}"


def test_limit_below_one_shift_reason_is_not_exhausted():
    emps = [Employee(1, "Ala Testowa", 0), Employee(2, "Bartek Próbny", 4)]
    result = run(emps, {})
    assert result.schedule.hours_of(1) == 0
    assert result.schedule.hours_of(2) == 0
    assert blocking(result, emps) == []
    for s in ALL_SLOTS:
        reason = result.schedule.empty_reasons[s]
        assert "limit" in reason, f"{s.label()}: {reason!r}"
        assert "wyczerpany" not in reason, f"{s.label()}: {reason!r}"


def test_same_input_gives_identical_schedule():
    emps, prefs = _weekend_cannot_scenario()
    results = [run(emps, prefs) for _ in range(3)]
    first = results[0].schedule
    for r in results[1:]:
        assert r.schedule.assignments == first.assignments
        assert r.schedule.empty_reasons == first.empty_reasons


def test_timeout_reason_mentions_time_limit():
    # limit czasu ~0 s: CP-SAT kończy się ze statusem UNKNOWN, zanim cokolwiek znajdzie
    emps = make_employees(8)
    result = run(emps, {}, time_limit_s=1e-9)
    assert result.status == "NO_SOLUTION"
    for s in ALL_SLOTS:
        assert "czasu" in result.schedule.empty_reasons[s]
    assert blocking(result, emps) == []


# --- C. testy dopisane przy poprawkach po review -------------------------------


def test_hours_proportional_to_mixed_limits():
    # 3 x 20 h, 3 x 30 h, 3 x 40 h: obciążenie względem limitu ma być podobne
    emps = make_employees(9, limits={1: 20, 2: 20, 3: 20, 4: 30, 5: 30, 6: 30})
    result = run(emps)

    assert_fully_staffed(result.schedule)
    assert blocking(result, emps) == []
    assert Rule.HOURS_BALANCE not in soft_rules(result, emps)
    ratios = [result.schedule.hours_of(e.id) / e.weekly_hours_limit for e in emps]
    assert max(ratios) - min(ratios) <= 0.4, f"obciążenia: {ratios}"


def test_new_employee_without_history_does_not_take_all_weekends():
    # 1..7 mają po 2 weekendy w historii, 8 jest nowy -> liczony jak średnia (2)
    emps = make_employees(8)
    history = History(weekend_shift_counts={e.id: 2 for e in emps if e.id != 8})
    result = run(emps, history=history)

    assert blocking(result, emps, {}, history) == []
    assert result.schedule.weekend_shifts_of(8) <= 2
    assert Rule.WEEKEND_FAIRNESS not in soft_rules(result, emps, {}, history)


def test_prefer_not_beats_small_hours_imbalance():
    # 8 osób; osoba 1 ma "wolę nie" na wszystkim -> nie dostaje żadnej zmiany,
    # mimo że wyrównanie godzin "chciałoby" ją obciążyć (pozostali 7 obsadzi 28 miejsc)
    emps = make_employees(8)
    prefs = {1: everywhere(1, Availability.PREFER_NOT)}
    result = run(emps, prefs)

    assert_fully_staffed(result.schedule)
    assert result.schedule.hours_of(1) == 0


def test_infeasible_model_reason_differs_from_timeout():
    emps = [Employee(1, "Ujemny Limit", -8)]
    result = run(emps)

    assert result.status == "NO_SOLUTION"
    assert not result.usable
    assert all("czasu" not in r for r in result.schedule.empty_reasons.values())


def test_usable_flag_true_for_real_solution():
    emps = make_employees(8)
    assert run(emps).usable
