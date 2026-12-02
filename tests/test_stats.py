"""Testy statystyk miesięcznych (src/grafik/stats.py). Czysta logika, bez bazy.

Tydzień od 2026-11-30 ma 1 dzień listopada (pon 30.11) i 6 dni grudnia (1.12–6.12).
"""

from __future__ import annotations

from datetime import date

import pytest

from conftest import make_employees, make_preferences, make_schedule
from grafik.domain import ALL_SLOTS, HOURLY_RATE_PLN, Availability, Shift, Slot
from grafik.stats import WeekData, monthly_stats, month_bounds, mondays_overlapping

BORDER = date(2026, 11, 30)  # pon 30.11, wt–nd w grudniu
DEC_WEEK = date(2026, 12, 7)  # cały w grudniu
OLD = date(2026, 11, 16)  # cały w listopadzie

MON_M, MON_E = Slot(0, Shift.MORNING), Slot(0, Shift.EVENING)
TUE_M, TUE_E = Slot(1, Shift.MORNING), Slot(1, Shift.EVENING)
SAT_M = Slot(5, Shift.MORNING)


def row(stats, employee_id: int):
    return next(r for r in stats.rows if r.employee.id == employee_id)


# --- granice miesiąca ---------------------------------------------------------------


def test_month_bounds_december():
    assert month_bounds(2026, 12) == (date(2026, 12, 1), date(2026, 12, 31))


def test_mondays_overlapping_include_week_started_in_previous_month():
    assert mondays_overlapping(2026, 12) == [
        date(2026, 11, 30), date(2026, 12, 7), date(2026, 12, 14), date(2026, 12, 21), date(2026, 12, 28)]


def test_mondays_overlapping_month_starting_on_sunday():
    # 1.11.2026 to niedziela: tydzień od 26.10 ma jeden dzień listopada
    assert mondays_overlapping(2026, 11)[0] == date(2026, 10, 26)
    assert mondays_overlapping(2026, 11)[-1] == date(2026, 11, 30)


# --- tydzień na przełomie miesięcy ----------------------------------------------------


@pytest.fixture
def border_week() -> WeekData:
    schedule = make_schedule({MON_M: [1, 2], TUE_M: [1, 3], SAT_M: [1, 4]})
    return WeekData(BORDER, schedule, {})


def test_border_week_shift_on_monday_counts_to_november(border_week):
    nov = monthly_stats(2026, 11, make_employees(4), [border_week])
    assert (row(nov, 1).shifts, row(nov, 1).hours) == (1, 8)
    assert row(nov, 3).shifts == 0


def test_border_week_shifts_from_tuesday_count_to_december(border_week):
    dec = monthly_stats(2026, 12, make_employees(4), [border_week])
    assert (row(dec, 1).shifts, row(dec, 1).hours) == (2, 16)
    assert row(dec, 2).shifts == 0


def test_border_week_counted_in_both_months(border_week):
    assert monthly_stats(2026, 11, make_employees(4), [border_week]).weeks_counted == [BORDER]
    assert monthly_stats(2026, 12, make_employees(4), [border_week]).weeks_counted == [BORDER]


def test_border_week_hours_add_up_across_months(border_week):
    emps = make_employees(4)
    nov = monthly_stats(2026, 11, emps, [border_week])
    dec = monthly_stats(2026, 12, emps, [border_week])
    assert nov.total_hours + dec.total_hours == 6 * 8


# --- miesiąc bez danych ---------------------------------------------------------------


def test_month_without_data_is_all_zero_and_lists_all_mondays_as_missing():
    s = monthly_stats(2026, 12, make_employees(3), [])
    assert s.weeks_counted == []
    assert s.weeks_missing == mondays_overlapping(2026, 12)
    assert (s.total_hours, s.total_pay) == (0, 0)
    for r in s.rows:
        assert (r.shifts, r.hours, r.pay, r.responded_weeks, r.prefer_not_marked, r.cannot_marked) == (0,) * 6


def test_month_without_employees_has_no_rows_and_zero_totals():
    s = monthly_stats(2026, 12, [], [WeekData(DEC_WEEK, make_schedule({MON_M: [1, 2]}), {})])
    assert s.rows == [] and s.total_hours == 0 and s.total_pay == 0


def test_week_outside_month_is_ignored():
    prefs = make_preferences(1, [(MON_E, Availability.CANNOT), (TUE_E, Availability.PREFER_NOT)])
    week = WeekData(OLD, make_schedule({MON_M: [1, 2]}), {1: prefs})
    s = monthly_stats(2026, 12, make_employees(2), [week])
    assert s.weeks_counted == []
    assert OLD not in s.weeks_missing
    r = row(s, 1)
    assert (r.shifts, r.responded_weeks, r.prefer_not_marked, r.cannot_marked) == (0, 0, 0, 0)


def test_weeks_missing_lists_only_mondays_without_data():
    s = monthly_stats(2026, 12, make_employees(2), [WeekData(DEC_WEEK, make_schedule(), {})])
    assert s.weeks_counted == [DEC_WEEK]
    assert s.weeks_missing == [date(2026, 11, 30), date(2026, 12, 14), date(2026, 12, 21), date(2026, 12, 28)]


def test_weeks_counted_are_sorted():
    weeks = [WeekData(DEC_WEEK, make_schedule(), {}), WeekData(BORDER, make_schedule(), {})]
    assert monthly_stats(2026, 12, make_employees(2), weeks).weeks_counted == [BORDER, DEC_WEEK]


# --- wynagrodzenie -------------------------------------------------------------------------


def test_pay_is_hours_times_hourly_rate():
    week = WeekData(DEC_WEEK, make_schedule({MON_M: [1, 2], TUE_M: [1, 3]}), {})
    s = monthly_stats(2026, 12, make_employees(3), [week])
    assert HOURLY_RATE_PLN == 32
    assert (row(s, 1).hours, row(s, 1).pay) == (16, 16 * 32)
    assert row(s, 2).pay == 8 * 32


def test_total_hours_and_total_pay_sum_rows():
    week = WeekData(DEC_WEEK, make_schedule({MON_M: [1, 2], TUE_M: [1, 3]}), {})
    s = monthly_stats(2026, 12, make_employees(4), [week])
    assert s.total_hours == 32
    assert s.total_pay == 32 * 32 == sum(r.pay for r in s.rows)


def test_hours_over_weekly_limit_count_in_full():
    """Brak górnego limitu w statystykach: 7 zmian przy limicie 16 h to 56 h."""
    week = WeekData(DEC_WEEK, make_schedule({Slot(d, Shift.MORNING): [1, 2] for d in range(7)}), {})
    s = monthly_stats(2026, 12, make_employees(2, limits={1: 16}), [week])
    assert row(s, 1).hours == 56 and row(s, 1).pay == 56 * 32


# --- „wolę nie” i „nie mogę” ------------------------------------------------------------


@pytest.fixture
def border_with_prefs() -> WeekData:
    prefs = make_preferences(1, [
        (MON_M, Availability.PREFER_NOT),  # 30.11, przydzielone
        (TUE_M, Availability.PREFER_NOT),  # 1.12, przydzielone
        (SAT_M, Availability.PREFER_NOT),  # 5.12, bez przydziału
        (MON_E, Availability.CANNOT),  # 30.11
        (TUE_E, Availability.CANNOT),  # 1.12
        (Slot(6, Shift.EVENING), Availability.CANNOT),  # 6.12
    ])
    return WeekData(BORDER, make_schedule({MON_M: [1, 2], TUE_M: [1, 2]}), {1: prefs})


def test_prefer_not_counts_marks_also_without_assignment(border_with_prefs):
    dec = monthly_stats(2026, 12, make_employees(2), [border_with_prefs])
    assert row(dec, 1).prefer_not_marked == 2  # 1.12 (przydzielone) i 5.12 (bez przydziału)


def test_prefer_not_outside_month_not_counted(border_with_prefs):
    nov = monthly_stats(2026, 11, make_employees(2), [border_with_prefs])
    assert row(nov, 1).prefer_not_marked == 1  # tylko 30.11


def test_cannot_outside_month_not_counted(border_with_prefs):
    dec = monthly_stats(2026, 12, make_employees(2), [border_with_prefs])
    nov = monthly_stats(2026, 11, make_employees(2), [border_with_prefs])
    assert row(dec, 1).cannot_marked == 2
    assert row(nov, 1).cannot_marked == 1


def test_all_cannot_week_inside_month_counts_every_slot():
    prefs = make_preferences(1, [(s, Availability.CANNOT) for s in ALL_SLOTS])
    s = monthly_stats(2026, 12, make_employees(1), [WeekData(DEC_WEEK, make_schedule(), {1: prefs})])
    assert row(s, 1).cannot_marked == 14


# --- odpowiedzi ------------------------------------------------------------------------------


def test_responded_weeks_counts_only_weeks_with_preferences():
    weeks = [
        WeekData(BORDER, make_schedule(), {1: make_preferences(1)}),
        WeekData(DEC_WEEK, make_schedule(), {1: make_preferences(1), 2: make_preferences(2)}),
    ]
    s = monthly_stats(2026, 12, make_employees(3), weeks)
    assert [row(s, i).responded_weeks for i in (1, 2, 3)] == [2, 1, 0]


def test_no_response_has_zero_marks_but_counts_hours():
    week = WeekData(DEC_WEEK, make_schedule({MON_M: [1, 2]}), {})
    r = row(monthly_stats(2026, 12, make_employees(2), [week]), 1)
    assert (r.shifts, r.responded_weeks, r.prefer_not_marked, r.cannot_marked) == (1, 0, 0, 0)


# --- osoby spoza listy -----------------------------------------------------------------------


def test_person_outside_employees_has_no_row():
    week = WeekData(BORDER, make_schedule({MON_M: [1, 99], MON_E: [2, 99]}), {99: make_preferences(99)})
    nov = monthly_stats(2026, 11, make_employees(2), [week])
    assert {r.employee.id for r in nov.rows} == {1, 2}
    assert nov.total_hours == 16  # tylko wiersze z listy employees


def test_pay_uses_each_employees_own_rate():
    from dataclasses import replace

    a, b = make_employees(2)
    employees = [replace(a, hourly_rate=40), b]
    week = WeekData(DEC_WEEK, make_schedule({MON_M: [1, 2], TUE_M: [1, 2]}), {})
    s = monthly_stats(2026, 12, employees, [week])
    assert row(s, 1).pay == 16 * 40
    assert row(s, 2).pay == 16 * HOURLY_RATE_PLN
    assert s.total_pay == 16 * 40 + 16 * HOURLY_RATE_PLN
