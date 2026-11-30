"""Testy cyklu tygodnia (src/grafik/cycle.py).

TODAY = 2026-11-30 (conftest). Planowany tydzień = 2026-12-07; jego poprzednik 2026-11-30
jest zwykle opublikowany (fixture `week`), bo bez tego generowanie jest zablokowane.
Sekcja B opisuje oczekiwane zachowanie z uwag reviewera i może być czerwona.
"""

from __future__ import annotations

import dataclasses
import sqlite3
from datetime import date, timedelta

import pytest

from conftest import (
    add_db_employees,
    cannot_everywhere,
    generate_week,
    link_telegram,
    make_preferences,
    make_rotation_schedule,
    make_schedule,
    publish_week,
    table_count,
    week_row,
)
from grafik import cycle, db
from grafik.config import Settings
from grafik.cycle import CycleError
from grafik.domain import (
    ALL_SLOTS,
    STAFF_PER_SHIFT,
    Availability,
    Preferences,
    Shift,
    Slot,
    WeekStatus,
)
from grafik.rules import Rule, blocking_violations, validate
from grafik.solver import SolveResult

SETTINGS = Settings(solver_time_limit_s=5)

WEEK = date(2026, 12, 7)
PREV = WEEK - timedelta(days=7)  # 2026-11-30, trwa
NEXT = WEEK + timedelta(days=7)  # 2026-12-14

MON_M = Slot(0, Shift.MORNING)
MON_E = Slot(0, Shift.EVENING)
SUN_M = Slot(6, Shift.MORNING)
SUN_E = Slot(6, Shift.EVENING)


# --- pomocnicze ----------------------------------------------------------------


@pytest.fixture
def staff(conn):
    return add_db_employees(conn, 7)


@pytest.fixture
def ids(staff) -> list[int]:
    return [e.id for e in staff]


@pytest.fixture
def week(conn, ids) -> db.Week:
    """Tydzień 2026-12-07 w DRAFT, poprzedni (2026-11-30) opublikowany rotacją."""
    publish_week(conn, PREV, make_rotation_schedule(ids))
    return db.get_or_create_week(conn, WEEK)


def status_of(conn, week_id: int) -> WeekStatus:
    return db.get_week_by_id(conn, week_id).status


def week_violations(conn, week_id: int):
    w = db.get_week_by_id(conn, week_id)
    return validate(db.load_schedule(conn, week_id), db.list_employees(conn),
                    db.load_preferences(conn, week_id), db.build_history(conn, w.week_start))


def sources(conn, week_id: int) -> set[str]:
    return {r[0] for r in conn.execute("SELECT DISTINCT source FROM assignments WHERE week_id = ?", (week_id,))}


def to_collecting(conn, week_id: int) -> None:
    cycle.start_collecting(conn, week_id)


def to_generated(conn, week_id: int) -> None:
    cycle.start_collecting(conn, week_id)
    out = cycle.close_and_generate(conn, week_id, SETTINGS)
    assert out.generated, out.message


def to_published(conn, week_id: int) -> None:
    to_generated(conn, week_id)
    out = cycle.publish(conn, week_id, acknowledge_violations=True)
    assert out.published


def to_needs_resend(conn, week_id: int) -> None:
    to_published(conn, week_id)
    same = db.load_schedule(conn, week_id).employees_on(MON_M)
    cycle.edit_slot(conn, week_id, MON_M, list(same))
    assert db.get_week_by_id(conn, week_id).needs_resend


# =============================================================================
# A. Podstawowe
# =============================================================================

# --- 1. tabela przejść ---------------------------------------------------------

STATE_BUILDERS = {
    "DRAFT": lambda conn, wid: None,
    "COLLECTING": to_collecting,
    "GENERATED": to_generated,
    "PUBLISHED": to_published,
    "PUBLISHED_NEEDS_RESEND": to_needs_resend,
}


def _do_action(action: str, conn, week_id: int, employee_id: int):
    match action:
        case cycle.START_COLLECTING:
            return cycle.start_collecting(conn, week_id)
        case cycle.SUBMIT_PREFERENCES:
            return cycle.submit_preferences(conn, week_id, make_preferences(employee_id), SETTINGS)
        case cycle.CLOSE_AND_GENERATE:
            return cycle.close_and_generate(conn, week_id, SETTINGS)
        case cycle.REGENERATE:
            return cycle.regenerate(conn, week_id, SETTINGS, confirm=True)
        case cycle.EDIT:
            current = db.load_schedule(conn, week_id).employees_on(MON_M) if db.has_schedule(conn, week_id) else []
            return cycle.edit_slot(conn, week_id, MON_M, list(current))
        case cycle.PUBLISH:
            return cycle.publish(conn, week_id, acknowledge_violations=True)
    raise AssertionError(action)


ALL_ACTIONS = (cycle.START_COLLECTING, cycle.SUBMIT_PREFERENCES, cycle.CLOSE_AND_GENERATE,
               cycle.REGENERATE, cycle.EDIT, cycle.PUBLISH)


@pytest.mark.parametrize("action", ALL_ACTIONS)
@pytest.mark.parametrize("state", list(STATE_BUILDERS))
def test_action_allowed_iff_listed_in_available_actions(conn, week, ids, state, action):
    STATE_BUILDERS[state](conn, week.id)
    current = db.get_week_by_id(conn, week.id)
    allowed = action in cycle.available_actions(current)
    try:
        _do_action(action, conn, week.id, ids[0])
        raised = False
    except CycleError:
        raised = True
    assert raised is not allowed, f"{state}/{action}: available={allowed}, CycleError={raised}"


def test_available_actions_empty_for_past_week(conn, week):
    to_generated(conn, week.id)
    w = db.get_week_by_id(conn, week.id)
    assert cycle.available_actions(w, today=WEEK + timedelta(days=7)) == set()


# --- 2. start_collecting -------------------------------------------------------


def test_start_collecting_returns_chat_ids_of_linked_active_employees_only(conn, week, ids):
    link_telegram(conn, ids[0], 1001)
    link_telegram(conn, ids[1], 1002)
    db.deactivate_employee(conn, ids[1])
    assert cycle.start_collecting(conn, week.id) == {ids[0]: 1001}
    assert status_of(conn, week.id) is WeekStatus.COLLECTING


# --- 3. submit_preferences: błędy ---------------------------------------------


def test_submit_preferences_outside_collecting_raises(conn, week, ids):
    with pytest.raises(CycleError):
        cycle.submit_preferences(conn, week.id, make_preferences(ids[0]), SETTINGS)
    assert db.load_preferences(conn, week.id) == {}


def test_submit_preferences_twice_raises(conn, week, ids):
    to_collecting(conn, week.id)
    cycle.submit_preferences(conn, week.id, make_preferences(ids[0]), SETTINGS)
    with pytest.raises(CycleError):
        cycle.submit_preferences(conn, week.id, make_preferences(ids[0], [(MON_M, Availability.CANNOT)]), SETTINGS)
    assert db.load_preferences(conn, week.id)[ids[0]].availability(MON_M) is Availability.CAN


def test_submit_preferences_inactive_employee_raises(conn, week, ids):
    to_collecting(conn, week.id)
    db.deactivate_employee(conn, ids[0])
    with pytest.raises(CycleError):
        cycle.submit_preferences(conn, week.id, make_preferences(ids[0]), SETTINGS)


def test_submit_preferences_unknown_employee_raises(conn, week):
    to_collecting(conn, week.id)
    with pytest.raises(CycleError):
        cycle.submit_preferences(conn, week.id, make_preferences(999), SETTINGS)


def test_submit_preferences_no_response_object_raises(conn, week, ids):
    to_collecting(conn, week.id)
    with pytest.raises(CycleError):
        cycle.submit_preferences(conn, week.id, Preferences.no_response(ids[0]), SETTINGS)
    assert db.load_preferences(conn, week.id) == {}


# --- 4. auto-generowanie -------------------------------------------------------


def test_last_response_auto_generates_schedule(conn, week, ids):
    to_collecting(conn, week.id)
    for eid in ids[:-1]:
        assert cycle.submit_preferences(conn, week.id, make_preferences(eid), SETTINGS).auto_generate is None
    out = cycle.submit_preferences(conn, week.id, make_preferences(ids[-1]), SETTINGS)
    assert out.auto_generate is not None and out.auto_generate.generated
    assert status_of(conn, week.id) is WeekStatus.GENERATED
    assert blocking_violations(week_violations(conn, week.id)) == []


def test_no_auto_generate_while_someone_missing(conn, week, ids):
    to_collecting(conn, week.id)
    for eid in ids[:-1]:
        out = cycle.submit_preferences(conn, week.id, make_preferences(eid), SETTINGS)
    assert out.auto_generate is None
    assert status_of(conn, week.id) is WeekStatus.COLLECTING
    assert not db.has_schedule(conn, week.id)


def test_auto_generate_blocked_by_unpublished_previous_week_keeps_response(conn, ids):
    prev = db.get_or_create_week(conn, PREV)
    assert db.save_generated_schedule(conn, prev.id, make_rotation_schedule(ids), {WeekStatus.DRAFT}, "OPTIMAL")
    w = db.get_or_create_week(conn, WEEK)
    to_collecting(conn, w.id)
    for eid in ids:
        out = cycle.submit_preferences(conn, w.id, make_preferences(eid), SETTINGS)
    assert out.auto_generate is not None
    assert out.auto_generate.generated is False
    assert "Najpierw opublikuj" in out.auto_generate.message
    assert set(db.load_preferences(conn, w.id)) == set(ids)
    assert status_of(conn, w.id) is WeekStatus.COLLECTING


# --- 5. nikt nie odpowiedział --------------------------------------------------


def test_close_and_generate_without_responses_gives_full_schedule(conn, week, ids):
    to_collecting(conn, week.id)
    out = cycle.close_and_generate(conn, week.id, SETTINGS)
    assert out.generated
    schedule = db.load_schedule(conn, week.id)
    assert all(len(schedule.employees_on(s)) == STAFF_PER_SHIFT for s in ALL_SLOTS)
    assert schedule.empty_reasons == {}
    overview = cycle.week_overview(conn, week.id)
    assert overview.missing == [e.id for e in db.list_employees(conn)]
    assert overview.responded == []
    assert blocking_violations(overview.violations) == []


# --- 6. poprzedni tydzień ------------------------------------------------------


def test_generate_blocked_when_previous_week_generated_not_published(conn, ids):
    prev = db.get_or_create_week(conn, PREV)
    db.save_generated_schedule(conn, prev.id, make_rotation_schedule(ids), {WeekStatus.DRAFT}, "OPTIMAL")
    w = db.get_or_create_week(conn, WEEK)
    to_collecting(conn, w.id)
    with pytest.raises(CycleError, match="Najpierw opublikuj"):
        cycle.close_and_generate(conn, w.id, SETTINGS)
    assert status_of(conn, w.id) is WeekStatus.COLLECTING


def test_generate_allowed_when_previous_week_does_not_exist(conn, staff):
    w = db.get_or_create_week(conn, WEEK)
    to_collecting(conn, w.id)
    assert cycle.close_and_generate(conn, w.id, SETTINGS).generated
    assert blocking_violations(week_violations(conn, w.id)) == []


def test_no_morning_shift_after_evening_across_weeks(conn, ids):
    a, b = ids[0], ids[1]
    publish_week(conn, PREV, make_schedule({SUN_E: [a, b]}))
    w = db.get_or_create_week(conn, WEEK)
    to_collecting(conn, w.id)
    # pozostali wolą nie Pon 7-15, więc bez reguły solver wybrałby a i b
    for eid in ids[2:]:
        cycle.submit_preferences(conn, w.id, make_preferences(eid, [(MON_M, Availability.PREFER_NOT)]), SETTINGS)
    assert cycle.close_and_generate(conn, w.id, SETTINGS).generated
    mon_m = db.load_schedule(conn, w.id).employees_on(MON_M)
    assert a not in mon_m and b not in mon_m
    assert blocking_violations(week_violations(conn, w.id)) == []


# --- 7. solver bez rozwiązania -------------------------------------------------


def test_no_solution_raises_and_keeps_collecting(conn, week, monkeypatch):
    def fake_solve(*args, **kwargs):
        return SolveResult(schedule=make_schedule(empty_reasons={MON_M: "brak rozwiązania"}),
                           status="NO_SOLUTION", objective=None, wall_time_s=0.0)

    monkeypatch.setattr(cycle, "solve", fake_solve)
    to_collecting(conn, week.id)
    with pytest.raises(CycleError):
        cycle.close_and_generate(conn, week.id, SETTINGS)
    assert status_of(conn, week.id) is WeekStatus.COLLECTING
    assert not db.has_schedule(conn, week.id)


# --- 8. regenerate -------------------------------------------------------------


def test_regenerate_without_confirm_raises(conn, week):
    to_generated(conn, week.id)
    with pytest.raises(CycleError):
        cycle.regenerate(conn, week.id, SETTINGS)


def test_regenerate_with_confirm_overwrites_manual_edit(conn, week):
    to_generated(conn, week.id)
    same = db.load_schedule(conn, week.id).employees_on(MON_M)
    cycle.edit_slot(conn, week.id, MON_M, list(same))
    assert "manual" in sources(conn, week.id)
    assert cycle.regenerate(conn, week.id, SETTINGS, confirm=True).generated
    assert sources(conn, week.id) == {"solver"}
    assert status_of(conn, week.id) is WeekStatus.GENERATED


# --- 9. edit_slot --------------------------------------------------------------


def test_edit_slot_returns_violations(conn, week):
    to_generated(conn, week.id)
    schedule = db.load_schedule(conn, week.id)
    evening = schedule.employees_on(MON_E)
    morning = schedule.employees_on(MON_M)
    violations = cycle.edit_slot(conn, week.id, MON_M, [evening[0], morning[1]])
    assert any(v.rule is Rule.ONE_PER_DAY and v.employee_id == evening[0] for v in violations)


def test_edit_slot_below_staffing_gets_manual_reason_and_does_not_block_publish(conn, week):
    to_generated(conn, week.id)
    one = db.load_schedule(conn, week.id).employees_on(MON_M)[:1]
    violations = cycle.edit_slot(conn, week.id, MON_M, one)
    assert db.load_schedule(conn, week.id).empty_reasons[MON_M] == cycle.MANUAL_GAP_REASON
    assert blocking_violations(violations) == []
    assert cycle.publish(conn, week.id).published


def test_edit_slot_full_staffing_removes_reason(conn, week):
    to_generated(conn, week.id)
    two = db.load_schedule(conn, week.id).employees_on(MON_M)
    cycle.edit_slot(conn, week.id, MON_M, two[:1])
    cycle.edit_slot(conn, week.id, MON_M, list(two))
    assert MON_M not in db.load_schedule(conn, week.id).empty_reasons


def test_edit_slot_in_published_sets_needs_resend(conn, week):
    to_published(conn, week.id)
    assert not db.get_week_by_id(conn, week.id).needs_resend
    same = db.load_schedule(conn, week.id).employees_on(MON_M)
    cycle.edit_slot(conn, week.id, MON_M, list(same))
    w = db.get_week_by_id(conn, week.id)
    assert w.status is WeekStatus.PUBLISHED and w.needs_resend


def test_edit_slot_in_past_week_raises(conn, week, ids, monkeypatch):
    prev = db.get_week(conn, PREV)
    monkeypatch.setattr(db, "_today", lambda: WEEK)  # tydzień 2026-11-30 właśnie minął
    with pytest.raises(CycleError):
        cycle.edit_slot(conn, prev.id, MON_M, [ids[0], ids[1]])
    assert not db.get_week_by_id(conn, prev.id).needs_resend


# --- 10. publish ---------------------------------------------------------------


@pytest.fixture
def generated_with_cannot(conn, week, ids):
    """GENERATED, a ids[0] ręcznie wpisany na Pon 7-15 mimo „nie mogę wszędzie”."""
    to_collecting(conn, week.id)
    cycle.submit_preferences(conn, week.id, cannot_everywhere(ids[0]), SETTINGS)
    assert cycle.close_and_generate(conn, week.id, SETTINGS).generated
    other = [e for e in db.load_schedule(conn, week.id).employees_on(MON_M) if e != ids[0]][0]
    cycle.edit_slot(conn, week.id, MON_M, [ids[0], other])
    return week


def test_publish_with_blocking_violation_without_ack_does_not_publish(conn, generated_with_cannot, ids):
    out = cycle.publish(conn, generated_with_cannot.id)
    assert out.published is False
    assert any(v.rule is Rule.CANNOT and v.employee_id == ids[0] for v in out.violations)
    w = db.get_week_by_id(conn, generated_with_cannot.id)
    assert w.status is WeekStatus.GENERATED and w.published_version == 0


def test_publish_with_ack_publishes_version_1_with_recipients(conn, generated_with_cannot, ids):
    link_telegram(conn, ids[2], 3003)
    out = cycle.publish(conn, generated_with_cannot.id, acknowledge_violations=True)
    assert out.published and out.version == 1 and not out.is_correction
    assert out.recipients == {ids[2]: 3003}
    assert status_of(conn, generated_with_cannot.id) is WeekStatus.PUBLISHED


def test_republish_after_correction_is_version_2(conn, week):
    to_published(conn, week.id)
    same = db.load_schedule(conn, week.id).employees_on(MON_M)
    cycle.edit_slot(conn, week.id, MON_M, list(same))
    out = cycle.publish(conn, week.id)
    assert out.published and out.version == 2 and out.is_correction
    assert not db.get_week_by_id(conn, week.id).needs_resend


def test_publish_without_changes_after_correction_raises(conn, week):
    to_needs_resend(conn, week.id)
    assert cycle.publish(conn, week.id).published
    with pytest.raises(CycleError):
        cycle.publish(conn, week.id)
    assert db.get_week_by_id(conn, week.id).published_version == 2


# --- 11. week_overview ---------------------------------------------------------


def test_week_overview_before_generation(conn, week, ids):
    to_collecting(conn, week.id)
    cycle.submit_preferences(conn, week.id, make_preferences(ids[0]), SETTINGS)
    ov = cycle.week_overview(conn, week.id)
    assert ov.responded == [ids[0]]
    assert set(ov.missing) == set(ids[1:])
    assert ov.schedule is None
    assert ov.violations == []
    assert ov.hours == {eid: 0 for eid in ids}
    assert ov.weekend_shifts == {eid: 0 for eid in ids}
    assert ov.actions == {cycle.SUBMIT_PREFERENCES, cycle.CLOSE_AND_GENERATE}


def test_week_overview_after_generation(conn, week, ids):
    to_generated(conn, week.id)
    ov = cycle.week_overview(conn, week.id)
    schedule = db.load_schedule(conn, week.id)
    assert ov.schedule == schedule
    assert ov.hours == {eid: schedule.hours_of(eid) for eid in ids}
    assert sum(ov.hours.values()) == len(ALL_SLOTS) * STAFF_PER_SHIFT * 8
    assert ov.weekend_shifts == {eid: schedule.weekend_shifts_of(eid) for eid in ids}
    assert sum(ov.weekend_shifts.values()) == 4 * STAFF_PER_SHIFT
    assert ov.hard_violations == []
    assert ov.actions == {cycle.REGENERATE, cycle.EDIT, cycle.PUBLISH, cycle.CLEAR}  # tydzień jeszcze się nie zaczął


# --- 12. end-to-end przez dwa tygodnie -----------------------------------------


def test_two_week_cycle_history_sees_corrected_schedule(conn, ids, monkeypatch):
    link_telegram(conn, ids[0], 1001)
    publish_week(conn, PREV, make_rotation_schedule(ids))

    # tydzień 2026-12-07
    w1 = cycle.planned_week(conn)
    assert w1.week_start == WEEK
    assert cycle.start_collecting(conn, w1.id) == {ids[0]: 1001}
    for eid in ids:
        out = cycle.submit_preferences(conn, w1.id, make_preferences(eid), SETTINGS)
    assert out.auto_generate.generated
    assert cycle.publish(conn, w1.id).published

    # nagła zmiana: na Nd 15-23 wchodzi osoba, która w niedzielę nie pracuje
    s1 = db.load_schedule(conn, w1.id)
    sunday = set(s1.employees_on(SUN_M)) | set(s1.employees_on(SUN_E))
    newcomer = next(e for e in ids if e not in sunday and s1.hours_of(e) <= 32)
    kept = s1.employees_on(SUN_E)[0]
    cycle.edit_slot(conn, w1.id, SUN_E, [kept, newcomer])
    corrected = cycle.publish(conn, w1.id)
    assert corrected.published and corrected.is_correction and corrected.version == 2

    # tydzień 2026-12-14
    monkeypatch.setattr(db, "_today", lambda: WEEK)
    w2 = cycle.planned_week(conn)
    assert w2.week_start == NEXT
    cycle.start_collecting(conn, w2.id)
    assert cycle.close_and_generate(conn, w2.id, SETTINGS).generated

    history = db.build_history(conn, NEXT)
    assert history.prev_sunday_evening == frozenset({kept, newcomer})
    mon_m = db.load_schedule(conn, w2.id).employees_on(MON_M)
    assert kept not in mon_m and newcomer not in mon_m
    assert blocking_violations(week_violations(conn, w2.id)) == []
    assert cycle.publish(conn, w2.id).published


# =============================================================================
# B. Uwagi reviewera (oczekiwane zachowanie, mogą być czerwone)
# =============================================================================


def test_past_unpublished_previous_week_does_not_block_generation(conn, week, monkeypatch):
    """14. KRYTYCZNE: tydzień 12-07 nigdy nie opublikowany i już minął -> nie blokuje 12-14."""
    to_generated(conn, week.id)
    monkeypatch.setattr(db, "_today", lambda: date(2026, 12, 15))
    w2 = db.get_or_create_week(conn, NEXT)
    cycle.start_collecting(conn, w2.id)
    out = cycle.close_and_generate(conn, w2.id, SETTINGS)
    assert out.generated
    assert db.build_history(conn, NEXT).prev_sunday_evening == frozenset()
    assert blocking_violations(week_violations(conn, w2.id)) == []


def test_preferences_saved_during_solving_are_not_lost(conn, db_path, week, ids, monkeypatch):
    """15. Odpowiedź zapisana w trakcie liczenia nie może dać grafiku z naruszeniem „nie mogę”."""
    late = ids[-1]
    real_solve = cycle.solve
    answered = {"done": False}

    def solve_with_late_answer(*args, **kwargs):
        result = real_solve(*args, **kwargs)
        if not answered["done"]:  # spóźniona odpowiedź przychodzi raz, w trakcie pierwszego liczenia
            answered["done"] = True
            other = db.connect(db_path)
            try:
                db.save_preferences(other, week.id, cannot_everywhere(late))
            finally:
                other.close()
        return result

    monkeypatch.setattr(cycle, "solve", solve_with_late_answer)
    to_collecting(conn, week.id)
    try:
        cycle.close_and_generate(conn, week.id, SETTINGS)
    except CycleError:
        pass
    assert late in db.load_preferences(conn, week.id)  # odpowiedź nie przepadła
    if db.has_schedule(conn, week.id):
        cannot = [v for v in week_violations(conn, week.id) if v.rule is Rule.CANNOT]
        assert cannot == [], [v.message for v in cannot]


def test_submit_preferences_not_saved_when_week_changed_after_status_read(conn, week, ids, monkeypatch):
    """16. Odczyt statusu i zapis preferencji muszą być atomowe."""
    to_generated(conn, week.id)
    stale = dataclasses.replace(db.get_week_by_id(conn, week.id), status=WeekStatus.COLLECTING)
    monkeypatch.setattr(cycle, "_week", lambda c, wid: stale)
    try:
        cycle.submit_preferences(conn, week.id, make_preferences(ids[0]), SETTINGS)
    except CycleError:
        pass
    assert ids[0] not in db.load_preferences(conn, week.id)


def test_concurrent_correction_publish_increments_version_once(conn, week, monkeypatch):
    """17. Dwa równoległe rozesłania tej samej poprawki: tylko jedno publikuje."""
    to_needs_resend(conn, week.id)
    before = db.get_week_by_id(conn, week.id).published_version
    real_violations = cycle._violations
    results: list = []
    nested = {"done": False}

    def violations_with_second_publish(c, w):
        if not nested["done"]:
            nested["done"] = True
            try:
                results.append(cycle.publish(conn, week.id))
            except CycleError as exc:
                results.append(exc)
        return real_violations(c, w)

    monkeypatch.setattr(cycle, "_violations", violations_with_second_publish)
    try:
        results.append(cycle.publish(conn, week.id))
    except CycleError as exc:
        results.append(exc)

    published = [r for r in results if isinstance(r, cycle.PublishOutcome) and r.published]
    assert len(published) == 1
    assert db.get_week_by_id(conn, week.id).published_version == before + 1


@pytest.fixture
def cannot_mon_m(conn, week, ids):
    """GENERATED bez naruszeń; ids[0] zgłosił „nie mogę” na Pon 7-15."""
    to_collecting(conn, week.id)
    cycle.submit_preferences(conn, week.id, make_preferences(ids[0], [(MON_M, Availability.CANNOT)]), SETTINGS)
    assert cycle.close_and_generate(conn, week.id, SETTINGS).generated
    assert blocking_violations(week_violations(conn, week.id)) == []
    return ids[0]


def _edit_before_transition(conn, monkeypatch, week_id: int, employee_id: int):
    """Podmienia db.transition: tuż przed zmianą statusu ktoś wpisuje osobę na Pon 7-15."""
    real_transition = db.transition
    done = {"x": False}

    def transition_after_edit(c, wid, allowed_from, to, solver_status=None, **kwargs):
        if not done["x"] and to is WeekStatus.PUBLISHED:
            done["x"] = True
            other = [e for e in db.load_schedule(c, wid).employees_on(MON_M) if e != employee_id][0]
            db.set_slot(c, wid, MON_M, [employee_id, other])
        return real_transition(c, wid, allowed_from, to, solver_status, **kwargs)

    monkeypatch.setattr(db, "transition", transition_after_edit)


def test_publish_does_not_publish_violation_added_concurrently(conn, week, cannot_mon_m, monkeypatch):
    """18a. Edycja między sprawdzeniem naruszeń a publikacją nie może przejść bez potwierdzenia."""
    _edit_before_transition(conn, monkeypatch, week.id, cannot_mon_m)
    try:
        out = cycle.publish(conn, week.id)
        published = out.published
    except CycleError:
        published = False
    assert not published
    assert status_of(conn, week.id) is WeekStatus.GENERATED


def test_republish_keeps_needs_resend_for_concurrent_unsent_edit(conn, week, cannot_mon_m, monkeypatch):
    """18b. Korekta rozesłana bez potwierdzenia nie może wyczyścić needs_resend dla zmiany,
    której nikt nie sprawdził."""
    assert cycle.publish(conn, week.id).published
    same = db.load_schedule(conn, week.id).employees_on(MON_E)
    cycle.edit_slot(conn, week.id, MON_E, list(same))
    assert db.get_week_by_id(conn, week.id).needs_resend
    _edit_before_transition(conn, monkeypatch, week.id, cannot_mon_m)
    try:
        out = cycle.publish(conn, week.id)
        published = out.published
    except CycleError:
        published = False
    assert not published
    assert db.get_week_by_id(conn, week.id).needs_resend


def test_edit_sunday_evening_reports_rest_violation_in_published_next_week(conn, week, ids):
    """19. Nd 15-23 tygodnia N vs Pon 7-15 opublikowanego N+1."""
    rotation = make_rotation_schedule(ids)
    publish_week(conn, WEEK, rotation)
    nxt = publish_week(conn, NEXT, make_rotation_schedule(ids))
    person = rotation.employees_on(MON_M)[0]  # w N+1 ma Pon 7-15
    assert person not in rotation.employees_on(SUN_M)
    keep = rotation.employees_on(SUN_E)[0]
    violations = cycle.edit_slot(conn, week.id, SUN_E, [keep, person])
    rest = [v for v in violations if v.rule is Rule.REST_11H and v.employee_id == person]
    assert rest or db.get_week_by_id(conn, nxt.id).needs_resend


def test_submit_preferences_to_past_collecting_week_raises(conn, week, ids, monkeypatch):
    """21. Zbieranie do tygodnia, który minął, jest zamknięte."""
    to_collecting(conn, week.id)
    monkeypatch.setattr(db, "_today", lambda: NEXT)
    with pytest.raises(CycleError):
        cycle.submit_preferences(conn, week.id, make_preferences(ids[0]), SETTINGS)
    assert ids[0] not in db.load_preferences(conn, week.id)


# =============================================================================
# C. Dopisane przy poprawkach po review etapu 3b
# =============================================================================


def test_regenerate_uses_current_staff_and_limits(conn, week, ids):
    to_generated(conn, week.id)
    db.deactivate_employee(conn, ids[0])
    db.update_employee(conn, ids[1], weekly_hours_limit=8)

    out = cycle.regenerate(conn, week.id, SETTINGS, confirm=True)

    schedule = db.load_schedule(conn, week.id)
    assert out.generated
    assert schedule.hours_of(ids[0]) == 0
    assert schedule.hours_of(ids[1]) <= 8


def test_employee_deactivated_after_generation_blocks_publish_until_acknowledged(conn, week, ids):
    to_generated(conn, week.id)
    worker = next(i for i in ids if db.load_schedule(conn, week.id).hours_of(i) > 0)
    db.deactivate_employee(conn, worker)

    out = cycle.publish(conn, week.id)

    assert not out.published
    assert any(v.rule is Rule.UNKNOWN_EMPLOYEE for v in out.violations)


def test_new_employee_in_collecting_delays_auto_generation(conn, week, ids):
    to_collecting(conn, week.id)
    newbie = db.add_employee(conn, "Nowa Osoba Testowa")
    for emp_id in ids:
        out = cycle.submit_preferences(conn, week.id, make_preferences(emp_id, []), SETTINGS)
        assert out.auto_generate is None
    assert cycle.missing_responses(conn, week.id) == [newbie.id]

    out = cycle.submit_preferences(conn, week.id, make_preferences(newbie.id, []), SETTINGS)
    assert out.auto_generate is not None and out.auto_generate.generated


def test_late_answer_during_solving_triggers_recalculation(conn, db_path, week, ids, monkeypatch):
    calls = {"n": 0}
    real_solve = cycle.solve

    def counting_solve(*args, **kwargs):
        calls["n"] += 1
        result = real_solve(*args, **kwargs)
        if calls["n"] == 1:
            other = db.connect(db_path)
            try:
                db.save_preferences(other, week.id, cannot_everywhere(ids[-1]))
            finally:
                other.close()
        return result

    monkeypatch.setattr(cycle, "solve", counting_solve)
    to_collecting(conn, week.id)
    out = cycle.close_and_generate(conn, week.id, SETTINGS)

    assert out.generated
    assert calls["n"] == 2
    assert db.load_schedule(conn, week.id).hours_of(ids[-1]) == 0


def test_schema_migrates_v1_weeks_table(db_path):
    conn = sqlite3.connect(db_path)
    conn.executescript(
        "CREATE TABLE weeks (id INTEGER PRIMARY KEY, week_start TEXT NOT NULL UNIQUE,"
        " status TEXT NOT NULL DEFAULT 'DRAFT', collecting_started_at TEXT, generated_at TEXT,"
        " published_at TEXT, solver_status TEXT, published_version INTEGER NOT NULL DEFAULT 0,"
        " changed_after_publish INTEGER NOT NULL DEFAULT 0);"
        "INSERT INTO weeks (week_start) VALUES ('2026-12-07'); PRAGMA user_version = 1;"
    )
    conn.close()

    migrated = db.connect(db_path)
    assert db.get_week(migrated, WEEK).schedule_revision == 0
    assert migrated.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION


# --- planowanie kolejnego tygodnia po rozesłaniu ----------------------------------------


def test_plan_next_week_only_after_publish(conn, week, ids):
    with pytest.raises(CycleError, match="po rozesłaniu"):
        cycle.plan_next_week(conn, week.id)
    to_published(conn, week.id)

    nxt = cycle.plan_next_week(conn, week.id)

    assert nxt.week_start == WEEK + timedelta(days=7)
    assert nxt.status is WeekStatus.DRAFT
    assert cycle.can_plan_next(conn, db.get_week_by_id(conn, week.id)) is False  # już istnieje


def test_working_week_moves_to_next_unpublished(conn, week, ids):
    assert cycle.working_week(conn).id == week.id
    to_published(conn, week.id)
    assert cycle.working_week(conn).id == week.id  # wszystko rozesłane: zostaje ostatni

    nxt = cycle.plan_next_week(conn, week.id)

    assert cycle.working_week(conn).id == nxt.id


def test_next_week_can_be_generated_with_history_of_published_week(conn, week, ids):
    to_published(conn, week.id)
    nxt = cycle.plan_next_week(conn, week.id)
    to_generated(conn, nxt.id)

    sunday_evening = db.load_schedule(conn, week.id).employees_on(Slot(6, Shift.EVENING))
    monday_morning = db.load_schedule(conn, nxt.id).employees_on(MON_M)
    assert not set(sunday_evening) & set(monday_morning)


# =============================================================================
# C. Etap 6: bot Telegram (zbieranie przez bota, uwagi, przypomnienia, /grafik)
# =============================================================================

NOTE_MAX = 200


# --- submission_blocker ----------------------------------------------------------


def test_submission_blocker_none_when_collecting_and_not_answered(conn, week, ids):
    to_collecting(conn, week.id)
    assert cycle.submission_blocker(conn, week.id, ids[0]) is None


def test_submission_blocker_unknown_week(conn, week, ids):
    assert cycle.submission_blocker(conn, 9999, ids[0]) == "Nie ma takiego tygodnia"


@pytest.mark.parametrize("state", ["DRAFT", "GENERATED", "PUBLISHED"])
def test_submission_blocker_when_not_collecting(conn, week, ids, state):
    STATE_BUILDERS[state](conn, week.id)
    assert cycle.submission_blocker(conn, week.id, ids[0]) == "Zbieranie preferencji jest zamknięte"


def test_submission_blocker_for_past_week(conn, week, ids):
    to_collecting(conn, week.id)
    after = WEEK + timedelta(days=7)
    assert cycle.submission_blocker(conn, week.id, ids[0], today=after) == "Zbieranie preferencji jest zamknięte"


def test_submission_blocker_inactive_employee(conn, week, ids):
    to_collecting(conn, week.id)
    db.deactivate_employee(conn, ids[0])
    assert cycle.submission_blocker(conn, week.id, ids[0]) == "Nieznany lub nieaktywny pracownik"


def test_submission_blocker_unknown_employee(conn, week):
    to_collecting(conn, week.id)
    assert cycle.submission_blocker(conn, week.id, 999) == "Nieznany lub nieaktywny pracownik"


def test_submission_blocker_already_submitted(conn, week, ids):
    to_collecting(conn, week.id)
    cycle.submit_preferences(conn, week.id, make_preferences(ids[0]), SETTINGS)
    assert "już wysłane" in cycle.submission_blocker(conn, week.id, ids[0])
    assert cycle.submission_blocker(conn, week.id, ids[1]) is None


# --- open_week_for ---------------------------------------------------------------


def test_open_week_for_returns_collecting_week(conn, week, ids):
    to_collecting(conn, week.id)
    assert cycle.open_week_for(conn, ids[0]).id == week.id


def test_open_week_for_none_when_draft(conn, week, ids):
    assert cycle.open_week_for(conn, ids[0]) is None


def test_open_week_for_none_after_submission(conn, week, ids):
    to_collecting(conn, week.id)
    cycle.submit_preferences(conn, week.id, make_preferences(ids[0]), SETTINGS)
    assert cycle.open_week_for(conn, ids[0]) is None
    assert cycle.open_week_for(conn, ids[1]).id == week.id


def test_open_week_for_none_for_inactive_employee(conn, week, ids):
    to_collecting(conn, week.id)
    db.deactivate_employee(conn, ids[0])
    assert cycle.open_week_for(conn, ids[0]) is None


def test_open_week_for_none_after_week_passed(conn, week, ids):
    to_collecting(conn, week.id)
    assert cycle.open_week_for(conn, ids[0], today=WEEK + timedelta(days=7)) is None


# --- save_note_draft ------------------------------------------------------------


def test_save_note_draft_normalizes_whitespace(conn, week, ids):
    to_collecting(conn, week.id)
    saved = cycle.save_note_draft(conn, week.id, ids[0], "  w  środę\n\tmogę   od 16  ")
    assert saved == "w środę mogę od 16"
    assert db.note_draft(conn, week.id, ids[0]) == "w środę mogę od 16"


def test_save_note_draft_accepts_exactly_200_chars(conn, week, ids):
    to_collecting(conn, week.id)
    assert cycle.save_note_draft(conn, week.id, ids[0], "a" * NOTE_MAX) == "a" * NOTE_MAX


def test_save_note_draft_rejects_201_chars_and_keeps_previous(conn, week, ids):
    to_collecting(conn, week.id)
    cycle.save_note_draft(conn, week.id, ids[0], "pierwsza")
    with pytest.raises(CycleError, match="200"):
        cycle.save_note_draft(conn, week.id, ids[0], "a" * (NOTE_MAX + 1))
    assert db.note_draft(conn, week.id, ids[0]) == "pierwsza"


def test_save_note_draft_length_counted_after_normalization(conn, week, ids):
    to_collecting(conn, week.id)
    note = "a " * 100 + "     "  # 205 znaków surowo, 199 po normalizacji
    assert len(cycle.save_note_draft(conn, week.id, ids[0], note)) == 199


def test_save_note_draft_after_submission_raises(conn, week, ids):
    to_collecting(conn, week.id)
    cycle.submit_preferences(conn, week.id, make_preferences(ids[0]), SETTINGS)
    with pytest.raises(CycleError):
        cycle.save_note_draft(conn, week.id, ids[0], "za późno")
    assert db.note_draft(conn, week.id, ids[0]) == ""


def test_save_note_draft_outside_collecting_raises(conn, week, ids):
    with pytest.raises(CycleError):
        cycle.save_note_draft(conn, week.id, ids[0], "uwaga")


def test_note_draft_removed_after_submit_preferences(conn, week, ids):
    to_collecting(conn, week.id)
    cycle.save_note_draft(conn, week.id, ids[0], "szkic")
    prefs = dataclasses.replace(make_preferences(ids[0]), note="szkic")
    cycle.submit_preferences(conn, week.id, prefs, SETTINGS)
    assert db.note_draft(conn, week.id, ids[0]) == ""
    assert db.load_preferences(conn, week.id)[ids[0]].note == "szkic"


def test_submit_preferences_rejects_note_over_200_chars(conn, week, ids):
    to_collecting(conn, week.id)
    prefs = dataclasses.replace(make_preferences(ids[0]), note="a" * (NOTE_MAX + 1))
    with pytest.raises(CycleError):
        cycle.submit_preferences(conn, week.id, prefs, SETTINGS)
    assert db.load_preferences(conn, week.id) == {}


def test_submit_preferences_accepts_note_of_200_chars(conn, week, ids):
    to_collecting(conn, week.id)
    prefs = dataclasses.replace(make_preferences(ids[0]), note="a" * NOTE_MAX)
    cycle.submit_preferences(conn, week.id, prefs, SETTINGS)
    assert db.load_preferences(conn, week.id)[ids[0]].note == "a" * NOTE_MAX


# --- reminder_recipients ----------------------------------------------------------


@pytest.mark.parametrize("state", ["DRAFT", "GENERATED", "PUBLISHED"])
def test_reminder_recipients_outside_collecting_raises(conn, week, ids, state):
    STATE_BUILDERS[state](conn, week.id)
    with pytest.raises(CycleError):
        cycle.reminder_recipients(conn, week.id)


def test_reminder_recipients_for_past_collecting_week_raises(conn, week, ids, monkeypatch):
    to_collecting(conn, week.id)
    monkeypatch.setattr(db, "_today", lambda: WEEK + timedelta(days=7))
    with pytest.raises(CycleError):
        cycle.reminder_recipients(conn, week.id)


def test_reminder_recipients_unknown_week_raises(conn, week):
    with pytest.raises(CycleError):
        cycle.reminder_recipients(conn, 9999)


def test_reminder_recipients_only_linked_without_answer(conn, week, ids):
    link_telegram(conn, ids[0], 1001)
    link_telegram(conn, ids[1], 1002)
    link_telegram(conn, ids[2], 1003)
    to_collecting(conn, week.id)
    cycle.submit_preferences(conn, week.id, make_preferences(ids[0]), SETTINGS)
    db.deactivate_employee(conn, ids[2])
    # ids[3..] nie odpowiedzieli, ale nie mają Telegrama
    assert cycle.reminder_recipients(conn, week.id) == {ids[1]: 1002}


# --- NoteTooLong ------------------------------------------------------------------


def test_note_too_long_is_a_cycle_error():
    assert issubclass(cycle.NoteTooLong, CycleError)


def test_save_note_draft_too_long_raises_note_too_long(conn, week, ids):
    to_collecting(conn, week.id)
    with pytest.raises(cycle.NoteTooLong):
        cycle.save_note_draft(conn, week.id, ids[0], "a" * (NOTE_MAX + 1))


def test_save_note_draft_closed_week_is_not_note_too_long(conn, week, ids):
    """Zamknięte zbieranie to zwykły CycleError: bot nie prosi wtedy o krótszą uwagę."""
    with pytest.raises(CycleError) as exc:
        cycle.save_note_draft(conn, week.id, ids[0], "uwaga")
    assert not isinstance(exc.value, cycle.NoteTooLong)


def test_submit_preferences_too_long_note_raises_note_too_long(conn, week, ids):
    to_collecting(conn, week.id)
    prefs = dataclasses.replace(make_preferences(ids[0]), note="a" * (NOTE_MAX + 1))
    with pytest.raises(cycle.NoteTooLong):
        cycle.submit_preferences(conn, week.id, prefs, SETTINGS)


def test_empty_note_draft_clears_previous(conn, week, ids):
    to_collecting(conn, week.id)
    cycle.save_note_draft(conn, week.id, ids[0], "pierwsza")
    assert cycle.save_note_draft(conn, week.id, ids[0], "   ") == ""
    assert db.note_draft(conn, week.id, ids[0]) == ""


# --- visible_schedule: co pracownik widzi w /grafik i /nastepny --------------------


def test_visible_schedule_returns_published_week(conn, week, ids):
    shown, reason = cycle.visible_schedule(conn, PREV)
    assert reason is None and shown.id == db.get_week(conn, PREV).id


def test_visible_schedule_missing_week_is_not_published(conn, week, ids):
    assert cycle.visible_schedule(conn, NEXT) == (None, cycle.NOT_PUBLISHED)


@pytest.mark.parametrize("state", ["DRAFT", "COLLECTING", "GENERATED"])
def test_visible_schedule_unpublished_week_is_not_published(conn, week, ids, state):
    STATE_BUILDERS[state](conn, week.id)
    assert cycle.visible_schedule(conn, WEEK) == (None, cycle.NOT_PUBLISHED)


def test_visible_schedule_published_week_is_visible(conn, week, ids):
    to_published(conn, week.id)
    shown, reason = cycle.visible_schedule(conn, WEEK)
    assert reason is None and shown.id == week.id


def test_visible_schedule_week_awaiting_resend_is_being_corrected(conn, week, ids):
    to_needs_resend(conn, week.id)
    assert cycle.visible_schedule(conn, WEEK) == (None, cycle.BEING_CORRECTED)


def test_visible_schedule_after_resend_is_visible_again(conn, week, ids):
    to_needs_resend(conn, week.id)
    cycle.publish(conn, week.id, acknowledge_violations=True)
    shown, reason = cycle.visible_schedule(conn, WEEK)
    assert reason is None and shown.published_version == 2


def test_visible_schedule_past_week_is_not_published(conn, week, ids):
    to_published(conn, week.id)
    assert cycle.visible_schedule(conn, WEEK, today=NEXT) == (None, cycle.NOT_PUBLISHED)
    assert cycle.visible_schedule(conn, PREV, today=WEEK) == (None, cycle.NOT_PUBLISHED)


def test_visible_schedule_on_last_day_of_week_is_still_visible(conn, week, ids):
    to_published(conn, week.id)
    shown, reason = cycle.visible_schedule(conn, WEEK, today=WEEK + timedelta(days=6))
    assert reason is None and shown.id == week.id


def test_visible_schedule_reasons_are_distinct():
    assert cycle.NOT_PUBLISHED != cycle.BEING_CORRECTED


def test_current_published_weeks_is_removed():
    assert not hasattr(cycle, "current_published_weeks")


# --- resend_recipients: ponowne wysłanie tej samej wersji --------------------------


def test_resend_recipients_returns_linked_for_published_week(conn, week, ids):
    link_telegram(conn, ids[0], 1001)
    link_telegram(conn, ids[1], 1002)
    to_published(conn, week.id)
    assert cycle.resend_recipients(conn, week.id) == {ids[0]: 1001, ids[1]: 1002}


def test_resend_recipients_does_not_change_version_or_state(conn, week, ids):
    to_published(conn, week.id)
    before = db.get_week_by_id(conn, week.id)
    cycle.resend_recipients(conn, week.id)
    after = db.get_week_by_id(conn, week.id)
    assert (after.status, after.published_version, after.needs_resend) == (
        before.status, before.published_version, before.needs_resend)


@pytest.mark.parametrize("state", ["DRAFT", "COLLECTING", "GENERATED"])
def test_resend_recipients_requires_published(conn, week, ids, state):
    STATE_BUILDERS[state](conn, week.id)
    with pytest.raises(CycleError, match="rozesłany"):
        cycle.resend_recipients(conn, week.id)


def test_resend_recipients_rejects_week_awaiting_resend(conn, week, ids):
    to_needs_resend(conn, week.id)
    with pytest.raises(CycleError, match="poprawki"):
        cycle.resend_recipients(conn, week.id)


def test_resend_recipients_rejects_past_week(conn, week, ids, monkeypatch):
    to_published(conn, week.id)
    monkeypatch.setattr(db, "_today", lambda: NEXT)
    with pytest.raises(CycleError, match="minął"):
        cycle.resend_recipients(conn, week.id)


def test_resend_recipients_unknown_week(conn, week):
    with pytest.raises(CycleError):
        cycle.resend_recipients(conn, 9999)


def test_resend_recipients_without_linked_is_empty(conn, week, ids):
    to_published(conn, week.id)
    assert cycle.resend_recipients(conn, week.id) == {}


# =============================================================================
# D. Czyszczenie grafiku (cycle.clear_schedule) i wycofanie rozesłanego grafiku
# =============================================================================


def _generated_next(conn, week_id: int) -> db.Week:
    """Kolejny tydzień (NEXT) z grafikiem GENERATED; WEEK musi być rozesłany."""
    nxt = cycle.plan_next_week(conn, week_id)
    to_generated(conn, nxt.id)
    return db.get_week_by_id(conn, nxt.id)


def test_clear_generated_returns_not_published_without_recipients(conn, week, ids):
    link_telegram(conn, ids[0], 1001)
    to_generated(conn, week.id)
    out = cycle.clear_schedule(conn, week.id)
    assert out == cycle.ClearOutcome(was_published=False, recipients={})
    assert status_of(conn, week.id) is WeekStatus.COLLECTING
    assert not db.has_schedule(conn, week.id)


def test_clear_published_returns_linked_active_recipients(conn, week, ids):
    link_telegram(conn, ids[0], 1001)
    link_telegram(conn, ids[1], 1002)
    link_telegram(conn, ids[2], 1003)
    to_published(conn, week.id)
    db.deactivate_employee(conn, ids[2])
    out = cycle.clear_schedule(conn, week.id)
    assert out.was_published is True
    assert out.recipients == {ids[0]: 1001, ids[1]: 1002}
    assert status_of(conn, week.id) is WeekStatus.COLLECTING
    assert week_row(conn, week.id)["withdrawals"] == 1


def test_clear_published_without_linked_has_empty_recipients(conn, week):
    to_published(conn, week.id)
    out = cycle.clear_schedule(conn, week.id)
    assert out.was_published is True and out.recipients == {}


def test_clear_week_awaiting_resend(conn, week):
    to_needs_resend(conn, week.id)
    out = cycle.clear_schedule(conn, week.id)
    after = db.get_week_by_id(conn, week.id)
    assert out.was_published
    assert after.status is WeekStatus.COLLECTING and not after.needs_resend
    assert week_row(conn, week.id)["withdrawals"] == 1


@pytest.mark.parametrize("state", ["DRAFT", "COLLECTING"])
def test_clear_without_schedule_raises(conn, week, state):
    STATE_BUILDERS[state](conn, week.id)
    with pytest.raises(CycleError):
        cycle.clear_schedule(conn, week.id)
    assert status_of(conn, week.id) is WeekStatus[state]


def test_clear_current_week_raises_and_keeps_publication(conn, week, ids):
    current = db.get_week(conn, PREV)  # zaczął się dziś (TODAY = poniedziałek)
    with pytest.raises(CycleError, match="zaczął"):
        cycle.clear_schedule(conn, current.id)
    assert status_of(conn, current.id) is WeekStatus.PUBLISHED
    assert db.has_schedule(conn, current.id)


def test_clear_unknown_week_raises(conn, week):
    with pytest.raises(CycleError):
        cycle.clear_schedule(conn, 999)


def test_clear_keeps_preferences(conn, week, ids):
    to_collecting(conn, week.id)
    cycle.submit_preferences(conn, week.id, cannot_everywhere(ids[0]), SETTINGS)
    cycle.submit_preferences(conn, week.id, make_preferences(ids[1], [(MON_M, Availability.PREFER_NOT)]), SETTINGS)
    cycle.close_and_generate(conn, week.id, SETTINGS)
    before = db.load_preferences(conn, week.id)
    cycle.clear_schedule(conn, week.id)
    assert db.load_preferences(conn, week.id) == before


def test_regenerated_after_clear_respects_kept_cannot(conn, week, ids):
    to_collecting(conn, week.id)
    cycle.submit_preferences(conn, week.id, cannot_everywhere(ids[0]), SETTINGS)
    cycle.submit_preferences(conn, week.id, make_preferences(ids[1], [(MON_M, Availability.CANNOT)]), SETTINGS)
    cycle.close_and_generate(conn, week.id, SETTINGS)
    cycle.publish(conn, week.id, acknowledge_violations=True)
    cycle.clear_schedule(conn, week.id)

    out = cycle.close_and_generate(conn, week.id, SETTINGS)

    assert out.generated, out.message
    schedule = db.load_schedule(conn, week.id)
    assert schedule.hours_of(ids[0]) == 0
    assert ids[1] not in schedule.employees_on(MON_M)
    assert blocking_violations(week_violations(conn, week.id)) == []


def test_republish_after_withdrawal_is_version_2_marked_corrected(conn, week):
    to_published(conn, week.id)
    cycle.clear_schedule(conn, week.id)
    assert cycle.close_and_generate(conn, week.id, SETTINGS).generated
    generated = db.get_week_by_id(conn, week.id)
    assert cycle.image_version(generated) == {"version": 2, "corrected": True}
    assert blocking_violations(week_violations(conn, week.id)) == []

    out = cycle.publish(conn, week.id)

    assert out.published and out.version == 2
    after = db.get_week_by_id(conn, week.id)
    assert after.status is WeekStatus.PUBLISHED and after.published_version == 2
    assert cycle.image_version(after) == {"version": 2, "corrected": True}


def test_generated_clear_keeps_version_numbering(conn, week):
    """Czyszczenie nierozesłanego grafiku nie zmienia numeracji: pierwsza publikacja to nadal wersja 1."""
    to_generated(conn, week.id)
    cycle.clear_schedule(conn, week.id)
    cycle.close_and_generate(conn, week.id, SETTINGS)
    out = cycle.publish(conn, week.id, acknowledge_violations=True)
    assert out.version == 1
    assert cycle.image_version(db.get_week_by_id(conn, week.id)) == {"version": 1, "corrected": False}


def test_submit_preferences_after_clear_by_employee_without_answer(conn, week, ids):
    to_collecting(conn, week.id)
    cycle.submit_preferences(conn, week.id, make_preferences(ids[0]), SETTINGS)
    cycle.close_and_generate(conn, week.id, SETTINGS)
    cycle.clear_schedule(conn, week.id)

    out = cycle.submit_preferences(conn, week.id, make_preferences(ids[1], [(MON_E, Availability.CANNOT)]), SETTINGS)

    assert out.auto_generate is None  # inni wciąż nie odpowiedzieli
    assert set(db.load_preferences(conn, week.id)) == {ids[0], ids[1]}
    with pytest.raises(CycleError):
        cycle.submit_preferences(conn, week.id, make_preferences(ids[0]), SETTINGS)


def test_last_answer_after_clear_generates_again(conn, week, ids):
    to_collecting(conn, week.id)
    for eid in ids[:-1]:
        cycle.submit_preferences(conn, week.id, make_preferences(eid), SETTINGS)
    cycle.close_and_generate(conn, week.id, SETTINGS)
    cycle.clear_schedule(conn, week.id)

    out = cycle.submit_preferences(conn, week.id, make_preferences(ids[-1], [(MON_M, Availability.CANNOT)]), SETTINGS)

    assert out.auto_generate is not None and out.auto_generate.generated
    assert status_of(conn, week.id) is WeekStatus.GENERATED
    assert ids[-1] not in db.load_schedule(conn, week.id).employees_on(MON_M)
    assert blocking_violations(week_violations(conn, week.id)) == []


def test_withdrawn_week_does_not_count_in_next_week_history(conn, week, ids):
    to_published(conn, week.id)
    before = db.build_history(conn, NEXT)
    assert before.prev_sunday_evening == frozenset(db.load_schedule(conn, week.id).employees_on(SUN_E))
    assert before.prev_sunday_evening

    cycle.clear_schedule(conn, week.id)
    after = db.build_history(conn, NEXT)

    # odniesienie: ta sama historia, w której tydzień WEEK nigdy nie był rozesłany
    ref = db.connect(":memory:")
    try:
        ref_ids = [e.id for e in add_db_employees(ref, 7)]
        assert ref_ids == ids
        publish_week(ref, PREV, make_rotation_schedule(ref_ids))
        cycle.start_collecting(ref, db.get_or_create_week(ref, WEEK).id)
        expected = db.build_history(ref, NEXT)
    finally:
        ref.close()
    assert after.prev_sunday_evening == frozenset()
    assert after.weekend_shift_counts == expected.weekend_shift_counts
    assert after.weekend_shift_counts != before.weekend_shift_counts


@pytest.mark.parametrize("next_state", ["GENERATED", "PUBLISHED"])
def test_clear_blocked_when_next_week_has_schedule(conn, week, next_state):
    to_published(conn, week.id)
    nxt = _generated_next(conn, week.id)
    if next_state == "PUBLISHED":
        cycle.publish(conn, nxt.id, acknowledge_violations=True)
    with pytest.raises(CycleError, match="Kolejny tydzień"):
        cycle.clear_schedule(conn, week.id)
    assert status_of(conn, week.id) is WeekStatus.PUBLISHED
    assert db.has_schedule(conn, week.id)


@pytest.mark.parametrize("next_state", ["DRAFT", "COLLECTING"])
def test_clear_allowed_when_next_week_has_no_schedule(conn, week, next_state):
    to_published(conn, week.id)
    nxt = cycle.plan_next_week(conn, week.id)
    if next_state == "COLLECTING":
        cycle.start_collecting(conn, nxt.id)
    out = cycle.clear_schedule(conn, week.id)
    assert out.was_published and status_of(conn, week.id) is WeekStatus.COLLECTING


def test_next_week_cannot_be_generated_after_previous_withdrawn(conn, week):
    to_published(conn, week.id)
    nxt = cycle.plan_next_week(conn, week.id)
    cycle.start_collecting(conn, nxt.id)
    cycle.clear_schedule(conn, week.id)
    with pytest.raises(CycleError, match="Najpierw opublikuj"):
        cycle.close_and_generate(conn, nxt.id, SETTINGS)


@pytest.mark.parametrize("state", ["GENERATED", "PUBLISHED", "PUBLISHED_NEEDS_RESEND"])
def test_available_actions_include_clear_for_future_week_with_schedule(conn, week, state):
    STATE_BUILDERS[state](conn, week.id)
    assert cycle.CLEAR in cycle.available_actions(db.get_week_by_id(conn, week.id))


@pytest.mark.parametrize("state", ["DRAFT", "COLLECTING"])
def test_available_actions_exclude_clear_without_schedule(conn, week, state):
    STATE_BUILDERS[state](conn, week.id)
    assert cycle.CLEAR not in cycle.available_actions(db.get_week_by_id(conn, week.id))


def test_available_actions_exclude_clear_for_current_week(conn, week):
    current = db.get_week(conn, PREV)
    assert current.status is WeekStatus.PUBLISHED
    assert cycle.CLEAR not in cycle.available_actions(current)


@pytest.mark.parametrize("today", [WEEK, WEEK + timedelta(days=3), WEEK + timedelta(days=7)])
def test_available_actions_exclude_clear_once_week_started(conn, week, today):
    to_generated(conn, week.id)
    assert cycle.CLEAR not in cycle.available_actions(db.get_week_by_id(conn, week.id), today=today)


def test_available_actions_include_clear_day_before_week(conn, week):
    to_generated(conn, week.id)
    assert cycle.CLEAR in cycle.available_actions(db.get_week_by_id(conn, week.id), today=WEEK - timedelta(days=1))


@pytest.mark.parametrize("state", list(STATE_BUILDERS))
def test_clear_allowed_iff_listed_in_available_actions(conn, week, state):
    STATE_BUILDERS[state](conn, week.id)
    allowed = cycle.CLEAR in cycle.available_actions(db.get_week_by_id(conn, week.id))
    try:
        cycle.clear_schedule(conn, week.id)
        raised = False
    except CycleError:
        raised = True
    assert raised is not allowed


def test_clear_race_schedule_edited_between_read_and_write(conn, week, ids, monkeypatch):
    to_generated(conn, week.id)
    original = db.clear_schedule

    def edit_first(c, week_id, *args, **kwargs):
        db.set_slot(c, week_id, MON_M, [ids[5], ids[6]])  # ktoś poprawił grafik w międzyczasie
        return original(c, week_id, *args, **kwargs)

    monkeypatch.setattr(db, "clear_schedule", edit_first)
    with pytest.raises(CycleError, match="w międzyczasie"):
        cycle.clear_schedule(conn, week.id)
    assert status_of(conn, week.id) is WeekStatus.GENERATED
    assert db.load_schedule(conn, week.id).employees_on(MON_M) == sorted([ids[5], ids[6]])


def test_clear_race_published_in_between_reports_withdrawal(conn, week, ids, monkeypatch):
    """Grafik rozesłany między odczytem a zapisem: czyszczenie musi go potraktować jako wycofanie."""
    link_telegram(conn, ids[0], 1001)
    to_generated(conn, week.id)
    original = db.clear_schedule

    def publish_first(c, week_id, *args, **kwargs):
        assert cycle.publish(c, week_id, acknowledge_violations=True).published
        return original(c, week_id, *args, **kwargs)

    monkeypatch.setattr(db, "clear_schedule", publish_first)
    try:
        out = cycle.clear_schedule(conn, week.id)
    except CycleError:
        assert status_of(conn, week.id) is WeekStatus.PUBLISHED  # odrzucone: grafik nietknięty
        return
    assert out.was_published and out.recipients == {ids[0]: 1001}
    assert week_row(conn, week.id)["withdrawals"] == 1


def test_clear_race_next_week_generated_in_between(conn, week, ids, monkeypatch):
    """Kolejny tydzień ułożony między sprawdzeniem blokady a zapisem: wycofanie nie może przejść,
    bo grafik kolejnego tygodnia liczył odpoczynek po niedzieli tego tygodnia."""
    to_published(conn, week.id)
    nxt = cycle.plan_next_week(conn, week.id)
    cycle.start_collecting(conn, nxt.id)
    original = db.clear_schedule

    def generate_next_first(c, week_id, *args, **kwargs):
        assert cycle.close_and_generate(c, nxt.id, SETTINGS).generated
        return original(c, week_id, *args, **kwargs)

    monkeypatch.setattr(db, "clear_schedule", generate_next_first)
    with pytest.raises(CycleError):
        cycle.clear_schedule(conn, week.id)
    assert status_of(conn, week.id) is WeekStatus.PUBLISHED


# =============================================================================
# E. Konto Telegram: request_link, linkable_employees, unlink_telegram
# =============================================================================

STRANGER = 7777


def test_linkable_employees_are_active_without_account(conn, ids):
    link_telegram(conn, ids[0], 1001)
    db.deactivate_employee(conn, ids[1])
    assert [e.id for e in cycle.linkable_employees(conn)] == ids[2:]


def test_linkable_employees_include_employee_with_pending_request(conn, ids):
    db.create_link_request(conn, STRANGER, STRANGER, None, ids[0])
    assert ids[0] in [e.id for e in cycle.linkable_employees(conn)]


def test_request_link_creates_pending_request_and_returns_employee(conn, ids):
    employee = cycle.request_link(conn, STRANGER, STRANGER + 1, "fikcyjny_login", ids[3])
    assert employee.id == ids[3] and employee.name == db.get_employee(conn, ids[3]).name
    pending = db.pending_link_for(conn, STRANGER)
    assert (pending.employee_id, pending.telegram_chat_id, pending.telegram_username) == (
        ids[3], STRANGER + 1, "fikcyjny_login")


def test_request_link_from_already_linked_account_raises(conn, ids):
    link_telegram(conn, ids[0], STRANGER)
    with pytest.raises(CycleError, match="już powiązane"):
        cycle.request_link(conn, STRANGER, STRANGER, None, ids[3])
    assert db.pending_link_for(conn, STRANGER) is None


def test_request_link_for_inactive_employee_raises(conn, ids):
    db.deactivate_employee(conn, ids[3])
    with pytest.raises(CycleError, match="Nie ma takiej osoby"):
        cycle.request_link(conn, STRANGER, STRANGER, None, ids[3])
    assert db.pending_link_for(conn, STRANGER) is None


def test_request_link_for_unknown_employee_raises(conn, ids):
    with pytest.raises(CycleError, match="Nie ma takiej osoby"):
        cycle.request_link(conn, STRANGER, STRANGER, None, 999)


def test_request_link_for_employee_with_account_raises(conn, ids):
    link_telegram(conn, ids[0], 1001)
    with pytest.raises(CycleError, match="ma już powiązane konto"):
        cycle.request_link(conn, STRANGER, STRANGER, None, ids[0])
    assert db.pending_link_for(conn, STRANGER) is None


def test_request_link_second_pending_request_raises(conn, ids):
    cycle.request_link(conn, STRANGER, STRANGER, None, ids[3])
    with pytest.raises(CycleError):
        cycle.request_link(conn, STRANGER, STRANGER, None, ids[4])
    assert db.pending_link_for(conn, STRANGER).employee_id == ids[3]


def test_unlink_telegram_returns_chat_id(conn, ids):
    link_telegram(conn, ids[0], 1001)
    assert cycle.unlink_telegram(conn, ids[0]) == 1001
    assert ids[0] not in db.telegram_chat_ids(conn)
    assert db.employee_by_telegram(conn, 1001) is None


def test_unlink_telegram_without_account_raises(conn, ids):
    with pytest.raises(CycleError, match="nie ma powiązanego"):
        cycle.unlink_telegram(conn, ids[0])


def test_unlink_telegram_unknown_employee_raises(conn, ids):
    with pytest.raises(CycleError):
        cycle.unlink_telegram(conn, 999)


def test_unlink_telegram_inactive_employee_raises_and_keeps_link(conn, ids):
    link_telegram(conn, ids[0], 1001)
    db.deactivate_employee(conn, ids[0])
    with pytest.raises(CycleError, match="aktywnego"):
        cycle.unlink_telegram(conn, ids[0])
    row = conn.execute("SELECT telegram_chat_id FROM employees WHERE id = ?", (ids[0],)).fetchone()
    assert row[0] == 1001


def test_unlinked_employee_can_request_link_again_and_be_relinked(conn, ids):
    link_telegram(conn, ids[0], 1001)
    cycle.unlink_telegram(conn, ids[0])
    assert ids[0] in [e.id for e in cycle.linkable_employees(conn)]

    cycle.request_link(conn, 1001, 1001, None, ids[0])
    db.confirm_link(conn, db.pending_link_for(conn, 1001).id)

    assert db.telegram_chat_ids(conn) == {ids[0]: 1001}
    assert db.employee_by_telegram(conn, 1001).id == ids[0]


def test_unlinked_employee_gets_no_grid_when_collecting_starts(conn, week, ids):
    link_telegram(conn, ids[0], 1001)
    link_telegram(conn, ids[1], 1002)
    cycle.unlink_telegram(conn, ids[0])
    assert cycle.start_collecting(conn, week.id) == {ids[1]: 1002}


# =============================================================================
# F. Uwaga ze szkicu przy wysyłaniu preferencji (use_note_draft)
# =============================================================================


def test_submit_with_note_draft_saves_and_returns_draft(conn, week, ids):
    to_collecting(conn, week.id)
    cycle.save_note_draft(conn, week.id, ids[0], "w czwartek od 12")
    out = cycle.submit_preferences(conn, week.id, Preferences(ids[0], grid={}, note="stara"), SETTINGS,
                                   use_note_draft=True)
    assert out.note == "w czwartek od 12"
    assert db.load_preferences(conn, week.id)[ids[0]].note == "w czwartek od 12"
    assert db.note_draft(conn, week.id, ids[0]) == ""


def test_submit_without_flag_uses_prefs_note(conn, week, ids):
    to_collecting(conn, week.id)
    cycle.save_note_draft(conn, week.id, ids[0], "ze szkicu")
    out = cycle.submit_preferences(conn, week.id, Preferences(ids[0], grid={}, note="z formularza"), SETTINGS)
    assert out.note == "z formularza"
    assert db.load_preferences(conn, week.id)[ids[0]].note == "z formularza"


def test_submit_with_note_draft_returns_note_also_when_it_triggers_generation(conn, week, ids):
    to_collecting(conn, week.id)
    for eid in ids[1:]:
        cycle.submit_preferences(conn, week.id, make_preferences(eid), SETTINGS)
    cycle.save_note_draft(conn, week.id, ids[0], "ostatnia uwaga")
    out = cycle.submit_preferences(conn, week.id, make_preferences(ids[0]), SETTINGS, use_note_draft=True)
    assert out.auto_generate is not None and out.auto_generate.generated
    assert out.note == "ostatnia uwaga"
    assert blocking_violations(week_violations(conn, week.id)) == []


# --- wyścigi czyszczenia z układaniem kolejnego tygodnia i z ręczną edycją -------------


def test_clear_during_next_week_generation_does_not_save_next_week(conn, week, ids, monkeypatch):
    """Tydzień N wyczyszczony w trakcie liczenia N+1: wynik solvera opiera się na wycofanej niedzieli,
    więc nie może się zapisać (inaczej N+1 miałby grafik, a N nie dałoby się już wyczyścić)."""
    to_published(conn, week.id)
    nxt = cycle.plan_next_week(conn, week.id)
    cycle.start_collecting(conn, nxt.id)
    real_solve = cycle.solve
    cleared = []

    def solve_while_clearing(*args, **kwargs):
        if not cleared:
            cycle.clear_schedule(conn, week.id)
            cleared.append(True)
        return real_solve(*args, **kwargs)

    monkeypatch.setattr(cycle, "solve", solve_while_clearing)
    with pytest.raises(CycleError, match="Najpierw opublikuj"):
        cycle.close_and_generate(conn, nxt.id, SETTINGS)
    assert status_of(conn, nxt.id) is WeekStatus.COLLECTING
    assert not db.has_schedule(conn, nxt.id)
    assert status_of(conn, week.id) is WeekStatus.COLLECTING


def test_input_snapshot_tracks_previous_week(conn, week, ids):
    to_published(conn, week.id)
    nxt = cycle.plan_next_week(conn, week.id)
    before = db.input_snapshot(conn, nxt.id)
    cycle.clear_schedule(conn, week.id)
    assert db.input_snapshot(conn, nxt.id) != before


def test_edit_after_clear_is_rejected_and_leaves_no_assignments(conn, week, ids, monkeypatch):
    """edit_slot sprawdził status, a zanim zapisał, grafik został wyczyszczony."""
    to_generated(conn, week.id)
    real_set_slot = db.set_slot

    def clear_first(c, week_id, *args, **kwargs):
        cycle.clear_schedule(c, week_id)
        return real_set_slot(c, week_id, *args, **kwargs)

    monkeypatch.setattr(db, "set_slot", clear_first)
    with pytest.raises(CycleError, match="wyczyszczony"):
        cycle.edit_slot(conn, week.id, Slot(0, Shift.MORNING), ids[:2])
    assert not db.has_schedule(conn, week.id)
    assert status_of(conn, week.id) is WeekStatus.COLLECTING


# --- statystyki miesiąca (cycle.month_overview) --------------------------------------


def _row(ms, employee_id: int):
    return next(r for r in ms.rows if r.employee.id == employee_id)


def test_month_overview_counts_published_week_started_in_previous_month(conn, ids):
    publish_week(conn, PREV, make_schedule({MON_M: ids[:2], Slot(1, Shift.MORNING): ids[:2]}))  # 30.11 i 1.12
    ms = cycle.month_overview(conn, 2026, 12)
    assert ms.weeks_counted == [PREV]
    assert _row(ms, ids[0]).shifts == 1  # tylko wtorek 1.12


def test_month_overview_ignores_generated_week(conn, ids):
    publish_week(conn, PREV, make_schedule())
    generate_week(conn, WEEK, make_schedule({MON_M: ids[:2]}))
    ms = cycle.month_overview(conn, 2026, 12)
    assert ms.weeks_counted == [PREV]
    assert WEEK in ms.weeks_missing
    assert _row(ms, ids[0]).shifts == 0


def test_month_overview_ignores_published_week_outside_month(conn, ids):
    publish_week(conn, date(2026, 11, 23), make_schedule({MON_M: ids[:2]}))
    ms = cycle.month_overview(conn, 2026, 12)
    assert ms.weeks_counted == []


def test_month_overview_uses_final_schedule_after_correction(conn, ids):
    week = publish_week(conn, PREV, make_schedule({Slot(1, Shift.MORNING): ids[:2]}))
    cycle.edit_slot(conn, week.id, Slot(1, Shift.MORNING), [ids[2], ids[3]])
    ms = cycle.month_overview(conn, 2026, 12)
    assert _row(ms, ids[0]).shifts == 0 and _row(ms, ids[2]).shifts == 1


def test_month_overview_shows_inactive_employee_who_worked_in_month(conn, ids):
    publish_week(conn, PREV, make_schedule({Slot(1, Shift.MORNING): ids[:2]}))
    db.deactivate_employee(conn, ids[0])
    ms = cycle.month_overview(conn, 2026, 12)
    gone = _row(ms, ids[0])
    assert (gone.active, gone.hours) == (False, 8)
    assert _row(ms, ids[1]).active
    assert ms.total_hours == 16  # wynagrodzenie osoby nieaktywnej nadal się należy


def test_month_overview_hides_inactive_employee_without_shifts(conn, ids):
    publish_week(conn, PREV, make_schedule({Slot(1, Shift.MORNING): ids[1:3]}))
    db.deactivate_employee(conn, ids[0])
    ms = cycle.month_overview(conn, 2026, 12)
    assert ids[0] not in {r.employee.id for r in ms.rows}


def test_month_overview_reads_preferences_from_db(conn, ids):
    week = db.get_or_create_week(conn, PREV)
    db.save_preferences(conn, week.id, make_preferences(ids[0], [
        (Slot(1, Shift.MORNING), Availability.PREFER_NOT), (Slot(2, Shift.EVENING), Availability.CANNOT)]))
    publish_week(conn, PREV, make_schedule({Slot(1, Shift.MORNING): ids[:2]}))
    ms = cycle.month_overview(conn, 2026, 12)
    r = _row(ms, ids[0])
    assert (r.responded_weeks, r.prefer_not_marked, r.cannot_marked) == (1, 1, 1)
    assert _row(ms, ids[1]).responded_weeks == 0
