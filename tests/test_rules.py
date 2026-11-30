"""Testy niezależnego walidatora reguł (src/grafik/rules.py) na ręcznie zbudowanych grafikach.

Bazowy grafik `full_valid_schedule` (id 1..7) opisany jest w conftest.make_rotation_schedule:
    Pon  R {1,2} W {3,4}
    Wt   R {5,6} W {7,1}
    Śr   R {2,3} W {4,5}
    Czw  R {6,7} W {1,2}
    Pt   R {3,4} W {5,6}
    Sob  R {7,1} W {2,3}
    Nd   R {4,5} W {6,7}
"""

from __future__ import annotations

import pytest

from conftest import make_employees, make_preferences, replace_in_slot
from grafik.domain import Availability, History, Schedule, Shift, Slot
from grafik.rules import (
    HARD_RULES,
    HOURS_BALANCE_TOLERANCE,
    WEEKEND_TOLERANCE,
    Rule,
    Severity,
    Violation,
    blocking_violations,
    hard_violations,
    validate,
)

MON_M, MON_E = Slot(0, Shift.MORNING), Slot(0, Shift.EVENING)
TUE_M, TUE_E = Slot(1, Shift.MORNING), Slot(1, Shift.EVENING)
WED_M, WED_E = Slot(2, Shift.MORNING), Slot(2, Shift.EVENING)
SUN_M, SUN_E = Slot(6, Shift.MORNING), Slot(6, Shift.EVENING)


def hard_rules(violations: list[Violation]) -> list[Rule]:
    return [v.rule for v in hard_violations(violations)]


def of_rule(violations: list[Violation], rule: Rule) -> list[Violation]:
    return [v for v in violations if v.rule is rule]


# --- 1. poprawny grafik -----------------------------------------------------


def test_full_valid_schedule_has_no_hard_violations(full_valid_schedule, employees, all_can_preferences):
    assert hard_violations(validate(full_valid_schedule, employees, all_can_preferences)) == []


def test_full_valid_schedule_has_no_violations_at_all(full_valid_schedule, employees, all_can_preferences):
    assert validate(full_valid_schedule, employees, all_can_preferences, History()) == []


def test_full_valid_schedule_staffs_every_slot_with_two_people(full_valid_schedule):
    from grafik.domain import ALL_SLOTS, STAFF_PER_SHIFT

    for slot in ALL_SLOTS:
        assert len(set(full_valid_schedule.employees_on(slot))) == STAFF_PER_SHIFT


def test_nobody_responded_full_schedule_is_valid(full_valid_schedule, employees, no_response_preferences):
    assert hard_violations(validate(full_valid_schedule, employees, no_response_preferences)) == []


# --- 2. reguły twarde osobno -----------------------------------------------


def test_cannot_assignment_is_hard_violation(full_valid_schedule, employees, all_can_preferences):
    all_can_preferences[1] = make_preferences(1, [(MON_M, Availability.CANNOT)])

    violations = hard_violations(validate(full_valid_schedule, employees, all_can_preferences))

    assert [(v.rule, v.employee_id, v.slot) for v in violations] == [(Rule.CANNOT, 1, MON_M)]


def test_two_shifts_same_day_violates_one_per_day(full_valid_schedule, employees, all_can_preferences):
    replace_in_slot(full_valid_schedule, MON_E, old=3, new=1)  # 1: Pon rano + Pon wieczór

    violations = hard_violations(validate(full_valid_schedule, employees, all_can_preferences))

    assert [(v.rule, v.employee_id) for v in violations] == [(Rule.ONE_PER_DAY, 1)]
    assert violations[0].slot.day == 0


def test_morning_and_evening_same_day_is_not_rest_violation(full_valid_schedule, employees, all_can_preferences):
    replace_in_slot(full_valid_schedule, MON_E, old=3, new=1)

    violations = validate(full_valid_schedule, employees, all_can_preferences)

    assert of_rule(violations, Rule.REST_11H) == []


def test_morning_after_evening_within_week_violates_rest(full_valid_schedule, employees, all_can_preferences):
    replace_in_slot(full_valid_schedule, TUE_M, old=5, new=3)  # 3: Pon wieczór -> Wt rano

    violations = hard_violations(validate(full_valid_schedule, employees, all_can_preferences))

    assert [(v.rule, v.employee_id, v.slot) for v in violations] == [(Rule.REST_11H, 3, TUE_M)]


def test_no_morning_shift_after_evening_across_weeks(full_valid_schedule, employees, all_can_preferences):
    history = History(prev_sunday_evening=frozenset({1}))  # 1 ma Pon rano w bazowym grafiku

    violations = hard_violations(validate(full_valid_schedule, employees, all_can_preferences, history))

    assert [(v.rule, v.employee_id, v.slot) for v in violations] == [(Rule.REST_11H, 1, MON_M)]


def test_prev_sunday_evening_allows_monday_evening(full_valid_schedule, employees, all_can_preferences):
    history = History(prev_sunday_evening=frozenset({3}))  # 3 ma Pon wieczór

    assert hard_violations(validate(full_valid_schedule, employees, all_can_preferences, history)) == []


def test_hours_over_default_limit_is_hard_violation(full_valid_schedule, employees, all_can_preferences):
    # 1: Pon R, Wt W, Śr W, Czw W, Sob R, Nd R = 6 zmian = 48 h > 40 h
    replace_in_slot(full_valid_schedule, WED_E, old=4, new=1)
    replace_in_slot(full_valid_schedule, SUN_M, old=4, new=1)

    violations = hard_violations(validate(full_valid_schedule, employees, all_can_preferences))

    assert [(v.rule, v.employee_id) for v in violations] == [(Rule.HOURS_LIMIT, 1)]
    assert "48" in violations[0].message


def test_hours_exactly_at_default_limit_is_allowed(full_valid_schedule, employees, all_can_preferences):
    replace_in_slot(full_valid_schedule, WED_E, old=4, new=1)  # 1: 5 zmian = 40 h

    assert full_valid_schedule.hours_of(1) == 40
    assert hard_violations(validate(full_valid_schedule, employees, all_can_preferences)) == []


def test_custom_hours_limit_24h_is_enforced(full_valid_schedule, all_can_preferences):
    employees = make_employees(7, limits={1: 24})  # 1 ma w bazie 32 h

    violations = hard_violations(validate(full_valid_schedule, employees, all_can_preferences))

    assert [(v.rule, v.employee_id) for v in violations] == [(Rule.HOURS_LIMIT, 1)]
    assert "24" in violations[0].message


def test_custom_hours_limit_not_reported_for_others(full_valid_schedule, all_can_preferences):
    employees = make_employees(7, limits={1: 32})

    assert hard_violations(validate(full_valid_schedule, employees, all_can_preferences)) == []


def test_one_person_on_shift_is_understaffed(full_valid_schedule, employees, all_can_preferences):
    full_valid_schedule.assignments[MON_M] = [1]

    violations = hard_violations(validate(full_valid_schedule, employees, all_can_preferences))

    assert [(v.rule, v.slot) for v in violations] == [(Rule.UNDERSTAFFED, MON_M)]
    assert "1/2" in violations[0].message


def test_missing_slot_in_assignments_is_understaffed(full_valid_schedule, employees, all_can_preferences):
    del full_valid_schedule.assignments[SUN_E]

    violations = hard_violations(validate(full_valid_schedule, employees, all_can_preferences))

    assert [(v.rule, v.slot) for v in violations] == [(Rule.UNDERSTAFFED, SUN_E)]


def test_empty_shift_reason_appears_in_understaffed_message(full_valid_schedule, employees, all_can_preferences):
    full_valid_schedule.assignments[MON_M] = []
    full_valid_schedule.empty_reasons[MON_M] = "wszyscy zgłosili „nie mogę”"

    violations = hard_violations(validate(full_valid_schedule, employees, all_can_preferences))

    assert [(v.rule, v.slot) for v in violations] == [(Rule.UNDERSTAFFED, MON_M)]
    assert "0/2" in violations[0].message
    assert "wszyscy zgłosili „nie mogę”" in violations[0].message


def test_three_people_on_shift_is_overstaffed(full_valid_schedule, employees, all_can_preferences):
    full_valid_schedule.assignments[MON_M] = [1, 2, 5]

    violations = hard_violations(validate(full_valid_schedule, employees, all_can_preferences))

    assert [(v.rule, v.slot) for v in violations] == [(Rule.OVERSTAFFED, MON_M)]
    assert "3/2" in violations[0].message


def test_duplicate_person_on_shift_is_overstaffed(full_valid_schedule, employees, all_can_preferences):
    full_valid_schedule.assignments[MON_M] = [1, 2, 1]

    violations = hard_violations(validate(full_valid_schedule, employees, all_can_preferences))

    assert [(v.rule, v.slot) for v in violations] == [(Rule.OVERSTAFFED, MON_M)]


def test_unknown_employee_is_hard_violation(full_valid_schedule, employees, all_can_preferences):
    full_valid_schedule.assignments[MON_M] = [1, 99]

    violations = of_rule(validate(full_valid_schedule, employees, all_can_preferences), Rule.UNKNOWN_EMPLOYEE)

    assert [(v.employee_id, v.slot) for v in violations] == [(99, MON_M)]
    assert violations[0].severity is Severity.HARD


def test_unknown_employee_does_not_count_towards_staffing(full_valid_schedule, employees, all_can_preferences):
    full_valid_schedule.assignments[MON_M] = [1, 99]

    violations = of_rule(validate(full_valid_schedule, employees, all_can_preferences), Rule.UNDERSTAFFED)

    assert [v.slot for v in violations] == [MON_M]


# --- 3. sytuacje, które NIE są naruszeniem ----------------------------------


def test_morning_then_evening_next_day_is_allowed(full_valid_schedule, employees, all_can_preferences):
    # w bazie 1: Pon rano, Wt wieczór
    assert MON_M in full_valid_schedule.slots_of(1) and TUE_E in full_valid_schedule.slots_of(1)

    assert of_rule(validate(full_valid_schedule, employees, all_can_preferences), Rule.REST_11H) == []


def test_evening_then_morning_two_days_later_is_allowed(full_valid_schedule, employees, all_can_preferences):
    # w bazie 3: Pon wieczór, Śr rano (dzień przerwy)
    assert MON_E in full_valid_schedule.slots_of(3) and WED_M in full_valid_schedule.slots_of(3)

    assert of_rule(validate(full_valid_schedule, employees, all_can_preferences), Rule.REST_11H) == []


def test_sunday_evening_and_monday_morning_same_week_do_not_wrap(full_valid_schedule, employees, all_can_preferences):
    # 6 ma Nd wieczór; dokładamy Pon rano tego samego tygodnia (to nie jest "następny dzień")
    replace_in_slot(full_valid_schedule, MON_M, old=2, new=6)

    assert hard_violations(validate(full_valid_schedule, employees, all_can_preferences)) == []


def test_morning_after_morning_is_allowed(full_valid_schedule, employees, all_can_preferences):
    replace_in_slot(full_valid_schedule, TUE_M, old=6, new=2)  # 2: Pon R, Wt R, Śr R

    assert hard_violations(validate(full_valid_schedule, employees, all_can_preferences)) == []


def test_employee_without_preferences_entry_is_available(full_valid_schedule, employees):
    assert hard_violations(validate(full_valid_schedule, employees, {})) == []


def test_slot_missing_from_grid_is_treated_as_can(full_valid_schedule, employees, all_can_preferences):
    # 1 ma "nie mogę" tylko na Pon wieczór, a pracuje Pon rano
    all_can_preferences[1] = make_preferences(1, [(MON_E, Availability.CANNOT)])

    assert hard_violations(validate(full_valid_schedule, employees, all_can_preferences)) == []


# --- 4. reguły miękkie ------------------------------------------------------


def test_prefer_not_assignment_is_soft_violation(full_valid_schedule, employees, all_can_preferences):
    all_can_preferences[1] = make_preferences(1, [(MON_M, Availability.PREFER_NOT)])

    violations = validate(full_valid_schedule, employees, all_can_preferences)

    prefer_not = of_rule(violations, Rule.PREFER_NOT)
    assert [(v.employee_id, v.slot, v.severity) for v in prefer_not] == [(1, MON_M, Severity.SOFT)]
    assert hard_violations(violations) == []


def test_all_prefer_not_gives_only_soft_violations(full_valid_schedule, employees):
    from grafik.domain import ALL_SLOTS

    prefs = {e.id: make_preferences(e.id, [(s, Availability.PREFER_NOT) for s in ALL_SLOTS]) for e in employees}

    violations = validate(full_valid_schedule, employees, prefs)

    assert hard_violations(violations) == []
    assert len(of_rule(violations, Rule.PREFER_NOT)) == 28


def _hours_schedule(top_slots: int, low_slots: int) -> Schedule:
    """Mini-grafik: osoba 1 ma `top_slots` porannych zmian, osoba 2 ma `low_slots`."""
    schedule = Schedule()
    for day in range(top_slots):
        schedule.assignments.setdefault(Slot(day, Shift.MORNING), []).append(1)
    for day in range(low_slots):
        schedule.assignments.setdefault(Slot(day, Shift.EVENING), []).append(2)
    return schedule


def test_hours_balance_reports_person_with_much_fewer_hours():
    employees = make_employees(2)
    schedule = _hours_schedule(top_slots=4, low_slots=1)  # 32 h vs 8 h

    balance = of_rule(validate(schedule, employees, {}), Rule.HOURS_BALANCE)

    assert [(v.employee_id, v.severity) for v in balance] == [(2, Severity.SOFT)]


def test_hours_balance_ignores_person_who_reached_own_limit():
    employees = make_employees(2, limits={2: 8})
    schedule = _hours_schedule(top_slots=4, low_slots=1)  # 2 ma 8 h = swój limit

    assert of_rule(validate(schedule, employees, {}), Rule.HOURS_BALANCE) == []


def test_hours_balance_difference_equal_to_tolerance_is_ok():
    employees = make_employees(2)
    schedule = _hours_schedule(top_slots=3, low_slots=2)  # 24 h vs 16 h

    assert 24 - 16 == HOURS_BALANCE_TOLERANCE
    assert of_rule(validate(schedule, employees, {}), Rule.HOURS_BALANCE) == []


def test_weekend_fairness_ok_without_history(full_valid_schedule, employees, all_can_preferences):
    assert of_rule(validate(full_valid_schedule, employees, all_can_preferences), Rule.WEEKEND_FAIRNESS) == []


def test_weekend_fairness_counts_history(full_valid_schedule, employees, all_can_preferences):
    # w bieżącym tygodniu wszyscy mają 1 zmianę weekendową, 7 ma 2;
    # w historii 1 miał 0, reszta 2 -> sumy: 1 -> 1, 7 -> 4, różnica 3 > tolerancja
    history = History(weekend_shift_counts={e.id: (0 if e.id == 1 else 2) for e in employees})

    fairness = of_rule(validate(full_valid_schedule, employees, all_can_preferences, history), Rule.WEEKEND_FAIRNESS)

    assert [(v.employee_id, v.severity) for v in fairness] == [(7, Severity.SOFT)]


def test_weekend_fairness_within_tolerance_is_ok(full_valid_schedule, employees, all_can_preferences):
    # 1 ma sumę 1 + WEEKEND_TOLERANCE, najmniej to 1 -> różnica równa tolerancji
    history = History(weekend_shift_counts={e.id: (WEEKEND_TOLERANCE if e.id == 1 else 0) for e in employees})

    assert of_rule(validate(full_valid_schedule, employees, all_can_preferences, history), Rule.WEEKEND_FAIRNESS) == []


def test_weekend_fairness_over_tolerance_from_history(full_valid_schedule, employees, all_can_preferences):
    history = History(weekend_shift_counts={e.id: (WEEKEND_TOLERANCE + 1 if e.id == 1 else 0) for e in employees})

    fairness = of_rule(validate(full_valid_schedule, employees, all_can_preferences, history), Rule.WEEKEND_FAIRNESS)

    assert [v.employee_id for v in fairness] == [1]


def test_new_employee_without_history_gets_team_average(full_valid_schedule, employees, all_can_preferences):
    # 7 jest nowy (brak wpisu) -> liczony jako średnia zespołu (4), więc nie zaniża minimum
    history = History(weekend_shift_counts={e.id: 4 for e in employees if e.id != 7})

    assert history.weekend_count(7) == 4
    assert of_rule(validate(full_valid_schedule, employees, all_can_preferences, history), Rule.WEEKEND_FAIRNESS) == []


def test_hours_balance_is_relative_to_each_limit(full_valid_schedule, all_can_preferences):
    # osoba 1 ma limit 16 h; przy rotacji wszyscy mają 32 h z 40 (80%), więc 1 nie może dostać 32 h.
    # Zabieramy jej zmiany do 8 h: 80% z 16 h to 12.8 h, brakuje 4.8 h <= tolerancji -> bez ostrzeżenia
    emps = make_employees(limits={1: 16})
    for slot in full_valid_schedule.slots_of(1)[1:]:
        replace_in_slot(full_valid_schedule, slot, 1, 99)

    violations = of_rule(validate(full_valid_schedule, emps, all_can_preferences), Rule.HOURS_BALANCE)

    assert [v.employee_id for v in violations if v.employee_id == 1] == []


# --- 5. severity --------------------------------------------------------------


@pytest.mark.parametrize("rule", sorted(HARD_RULES, key=lambda r: r.name), ids=lambda r: r.name)
def test_hard_rule_has_hard_severity(rule):
    assert Violation(rule, "test").severity is Severity.HARD


@pytest.mark.parametrize("rule", sorted(set(Rule) - HARD_RULES, key=lambda r: r.name), ids=lambda r: r.name)
def test_soft_rule_has_soft_severity(rule):
    assert Violation(rule, "test").severity is Severity.SOFT


# --- dopisane po review etapu 1 ---------------------------------------------


@pytest.mark.parametrize("day", range(6))
def test_rest_violation_detected_for_every_consecutive_day_pair(day):
    employees = make_employees()
    schedule = Schedule({Slot(day, Shift.EVENING): [1], Slot(day + 1, Shift.MORNING): [1]})

    violations = of_rule(validate(schedule, employees, {}), Rule.REST_11H)

    assert [(v.employee_id, v.slot) for v in violations] == [(1, Slot(day + 1, Shift.MORNING))]


def test_understaffed_with_reason_is_hard_but_not_blocking(full_valid_schedule, employees, all_can_preferences):
    full_valid_schedule.assignments[MON_M] = [1]
    full_valid_schedule.empty_reasons[MON_M] = "tylko 1 osoba dostępna"

    violations = validate(full_valid_schedule, employees, all_can_preferences)

    assert hard_rules(violations) == [Rule.UNDERSTAFFED]
    assert blocking_violations(violations) == []


@pytest.mark.parametrize("reason", [None, "", "   "])
def test_understaffed_without_real_reason_is_blocking(full_valid_schedule, employees, all_can_preferences, reason):
    full_valid_schedule.assignments[MON_M] = [1]
    if reason is not None:
        full_valid_schedule.empty_reasons[MON_M] = reason

    violations = blocking_violations(validate(full_valid_schedule, employees, all_can_preferences))

    assert [(v.rule, v.slot) for v in violations] == [(Rule.UNDERSTAFFED, MON_M)]


def test_other_hard_violations_stay_blocking_next_to_justified_gap(full_valid_schedule, employees, all_can_preferences):
    full_valid_schedule.assignments[MON_M] = [1]
    full_valid_schedule.empty_reasons[MON_M] = "brak osób"
    full_valid_schedule.assignments[MON_E] = [1, 3]  # ta sama osoba rano i wieczorem

    violations = blocking_violations(validate(full_valid_schedule, employees, all_can_preferences))

    assert Rule.ONE_PER_DAY in [v.rule for v in violations]
    assert Rule.UNDERSTAFFED not in [v.rule for v in violations]


def test_duplicate_in_slot_is_both_overstaffed_and_understaffed(full_valid_schedule, employees, all_can_preferences):
    full_valid_schedule.assignments[MON_M] = [1, 1]

    rules = hard_rules(validate(full_valid_schedule, employees, all_can_preferences))

    assert Rule.OVERSTAFFED in rules
    assert Rule.UNDERSTAFFED in rules
