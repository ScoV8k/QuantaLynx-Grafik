"""Testy warstwy SQLite (src/grafik/db.py) i upcoming_week_start z domain.py.

Każdy test dostaje świeży plik bazy w tmp_path. Testy z sekcji „uwagi reviewera”
opisują oczekiwane zachowanie i mogą być czerwone, dopóki kod nie zostanie poprawiony.
"""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta

import pytest

from conftest import (
    add_db_employees,
    generate_week,
    link_telegram,
    make_rotation_schedule,
    make_schedule,
    publish_week,
    table_count,
    week_row,
)
from grafik import db
from grafik.domain import (
    ALL_SLOTS,
    HOURLY_RATE_PLN,
    Availability,
    Preferences,
    Shift,
    Slot,
    WeekStatus,
    upcoming_week_start,
)

WEEK = date(2026, 12, 7)  # poniedziałek planowanego tygodnia
WEEK_M1 = WEEK - timedelta(days=7)
WEEK_M2 = WEEK - timedelta(days=14)
WEEK_M3 = WEEK - timedelta(days=21)

MON_M = Slot(0, Shift.MORNING)
MON_E = Slot(0, Shift.EVENING)
TUE_M = Slot(1, Shift.MORNING)
SAT_M = Slot(5, Shift.MORNING)
SAT_E = Slot(5, Shift.EVENING)
SUN_M = Slot(6, Shift.MORNING)
SUN_E = Slot(6, Shift.EVENING)


def assignments_rows(conn: sqlite3.Connection, week_id: int) -> list[tuple]:
    return [tuple(r) for r in conn.execute(
        "SELECT day, shift, employee_id, source FROM assignments WHERE week_id = ? ORDER BY day, shift, employee_id",
        (week_id,),
    )]


# =============================================================================
# A. Podstawowe
# =============================================================================

# --- schemat ----------------------------------------------------------------


def test_connect_twice_on_same_file_is_idempotent(db_path):
    c1 = db.connect(db_path)
    db.add_employee(c1, "Ala Testowa")
    c1.close()
    c2 = db.connect(db_path)
    assert [e.name for e in db.list_employees(c2)] == ["Ala Testowa"]
    c2.close()


def test_user_version_equals_schema_version(conn):
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION


# --- pracownicy -------------------------------------------------------------


def test_add_and_list_employees(conn):
    a = db.add_employee(conn, "Ala Testowa", 32)
    b = db.add_employee(conn, "Bartek Próbny")
    assert db.list_employees(conn) == [a, b]
    assert a.weekly_hours_limit == 32 and b.weekly_hours_limit == 40


def test_update_employee_changes_name_and_limit(conn):
    a = db.add_employee(conn, "Ala Testowa")
    db.update_employee(conn, a.id, name="Ala Zmieniona", weekly_hours_limit=24)
    got = db.get_employee(conn, a.id)
    assert got.name == "Ala Zmieniona" and got.weekly_hours_limit == 24


def test_list_employees_active_only_skips_deactivated(conn):
    a = db.add_employee(conn, "Ala Testowa")
    b = db.add_employee(conn, "Bartek Próbny")
    db.deactivate_employee(conn, b.id)
    assert db.list_employees(conn) == [a]
    assert db.list_employees(conn, active_only=False) == [a, b]


# --- preferencje ------------------------------------------------------------


def test_preferences_roundtrip_full_grid_and_note(conn):
    (a,) = add_db_employees(conn, 1)
    week = db.get_or_create_week(conn, WEEK)
    grid = {
        MON_M: Availability.CANNOT,
        MON_E: Availability.PREFER_NOT,
        TUE_M: Availability.CAN,
        SUN_E: Availability.CANNOT,
        SAT_M: Availability.PREFER_NOT,
    }
    db.save_preferences(conn, week.id, Preferences(a.id, grid=grid, note="egzamin w środę"))

    loaded = db.load_preferences(conn, week.id)[a.id]
    assert loaded.responded is True
    assert loaded.note == "egzamin w środę"
    for slot in ALL_SLOTS:
        assert loaded.availability(slot) is grid.get(slot, Availability.CAN), slot.label()


def test_load_preferences_has_no_key_for_employee_without_response(conn):
    a, _b = add_db_employees(conn, 2)
    week = db.get_or_create_week(conn, WEEK)
    db.save_preferences(conn, week.id, Preferences(a.id))
    assert set(db.load_preferences(conn, week.id)) == {a.id}


def test_second_preferences_submission_raises_already_submitted(conn):
    (a,) = add_db_employees(conn, 1)
    week = db.get_or_create_week(conn, WEEK)
    db.save_preferences(conn, week.id, Preferences(a.id))
    with pytest.raises(db.PreferencesAlreadySubmitted):
        db.save_preferences(conn, week.id, Preferences(a.id, grid={MON_M: Availability.CANNOT}))
    assert db.load_preferences(conn, week.id)[a.id].availability(MON_M) is Availability.CAN


def test_preferences_for_unknown_week_raise_integrity_error(conn):
    (a,) = add_db_employees(conn, 1)
    with pytest.raises(sqlite3.IntegrityError) as exc_info:
        db.save_preferences(conn, 999, Preferences(a.id))
    assert not isinstance(exc_info.value, db.PreferencesAlreadySubmitted)


# --- grafik -----------------------------------------------------------------


def test_schedule_roundtrip_with_empty_reasons(conn):
    emps = add_db_employees(conn, 7)
    week = db.get_or_create_week(conn, WEEK)
    schedule = make_rotation_schedule([e.id for e in emps])
    schedule.assignments[SUN_M] = []
    schedule.empty_reasons[SUN_M] = "Nikt nie może"
    db.save_schedule(conn, week.id, schedule)

    loaded = db.load_schedule(conn, week.id)
    assert {s: sorted(ids) for s, ids in loaded.assignments.items()} == \
        {s: sorted(schedule.assignments[s]) for s in ALL_SLOTS}
    assert loaded.empty_reasons == {SUN_M: "Nikt nie może"}


def test_save_schedule_replaces_previous(conn):
    add_db_employees(conn, 7)
    week = db.get_or_create_week(conn, WEEK)
    db.save_schedule(conn, week.id, make_schedule({MON_M: [1, 2]}, {SUN_E: "brak"}))
    db.save_schedule(conn, week.id, make_schedule({TUE_M: [3, 4]}))

    loaded = db.load_schedule(conn, week.id)
    assert loaded.assignments[MON_M] == []
    assert sorted(loaded.assignments[TUE_M]) == [3, 4]
    assert loaded.empty_reasons == {}


def test_set_slot_overwrites_one_slot_with_manual_source(conn):
    emps = add_db_employees(conn, 7)
    week = db.get_or_create_week(conn, WEEK)
    db.save_schedule(conn, week.id, make_rotation_schedule([e.id for e in emps]))
    db.set_week_status(conn, week.id, WeekStatus.GENERATED)
    db.set_slot(conn, week.id, MON_M, [6, 7])

    loaded = db.load_schedule(conn, week.id)
    assert sorted(loaded.assignments[MON_M]) == [6, 7]
    sources = {(day, shift): src for day, shift, _, src in assignments_rows(conn, week.id)}
    assert sources[(0, "MORNING")] == "manual"
    assert all(src == "solver" for key, src in sources.items() if key != (0, "MORNING"))


def test_set_slot_sets_empty_reason(conn):
    emps = add_db_employees(conn, 7)
    week = db.get_or_create_week(conn, WEEK)
    db.save_schedule(conn, week.id, make_rotation_schedule([e.id for e in emps]))
    db.set_week_status(conn, week.id, WeekStatus.GENERATED)
    db.set_slot(conn, week.id, MON_M, [], reason="Remont kuchni")
    loaded = db.load_schedule(conn, week.id)
    assert loaded.assignments[MON_M] == []
    assert loaded.empty_reasons == {MON_M: "Remont kuchni"}


def test_set_slot_without_reason_removes_previous_reason(conn):
    add_db_employees(conn, 7)
    week = db.get_or_create_week(conn, WEEK)
    db.save_schedule(conn, week.id, make_schedule({}, {MON_M: "Nikt nie może"}))
    db.set_week_status(conn, week.id, WeekStatus.GENERATED)
    db.set_slot(conn, week.id, MON_M, [1, 2])
    assert db.load_schedule(conn, week.id).empty_reasons == {}


@pytest.mark.parametrize("status", [WeekStatus.DRAFT, WeekStatus.COLLECTING])
def test_set_slot_on_week_without_schedule_raises_state_changed(conn, status):
    """Np. grafik wyczyszczony między sprawdzeniem a zapisem ręcznej zmiany: nic nie trafia do bazy."""
    add_db_employees(conn, 7)
    week = db.get_or_create_week(conn, WEEK)
    db.set_week_status(conn, week.id, status)
    with pytest.raises(db.StateChanged):
        db.set_slot(conn, week.id, MON_M, [1, 2])
    assert not db.has_schedule(conn, week.id)


def test_save_schedule_on_published_week_raises_locked(conn):
    emps = add_db_employees(conn, 7)
    week = publish_week(conn, WEEK, make_rotation_schedule([e.id for e in emps]))
    before = assignments_rows(conn, week.id)
    with pytest.raises(db.ScheduleLocked):
        db.save_schedule(conn, week.id, make_schedule())
    assert assignments_rows(conn, week.id) == before


def test_set_slot_on_published_week_is_allowed_and_marks_resend(conn):
    """Nagła zmiana po rozesłaniu: menadżerka może poprawić opublikowany grafik."""
    emps = add_db_employees(conn, 7)
    week = publish_week(conn, WEEK, make_rotation_schedule([e.id for e in emps]))
    assert db.get_week_by_id(conn, week.id).published_version == 1
    assert not db.get_week_by_id(conn, week.id).needs_resend

    db.set_slot(conn, week.id, MON_M, [6, 7])

    after = db.get_week_by_id(conn, week.id)
    assert after.status is WeekStatus.PUBLISHED
    assert after.needs_resend
    assert sorted(db.load_schedule(conn, week.id).employees_on(MON_M)) == [6, 7]


def test_republish_after_correction_clears_flag_and_bumps_version(conn):
    emps = add_db_employees(conn, 7)
    week = publish_week(conn, WEEK, make_rotation_schedule([e.id for e in emps]))
    db.set_slot(conn, week.id, MON_M, [6, 7])

    db.set_week_status(conn, week.id, WeekStatus.PUBLISHED)  # "Roześlij poprawiony grafik"

    after = db.get_week_by_id(conn, week.id)
    assert after.published_version == 2
    assert not after.needs_resend


def test_correction_after_publish_counts_in_history(conn):
    emps = add_db_employees(conn, 7)
    week = publish_week(conn, WEEK_M1, make_rotation_schedule([e.id for e in emps]))
    sun_e = Slot(6, Shift.EVENING)
    db.set_slot(conn, week.id, sun_e, [1, 2])  # korekta po rozesłaniu, jeszcze nierozesłana

    assert db.build_history(conn, WEEK).prev_sunday_evening == frozenset({1, 2})


def test_status_rollback_from_published_raises_invalid_status_change(conn):
    emps = add_db_employees(conn, 7)
    week = publish_week(conn, WEEK, make_rotation_schedule([e.id for e in emps]))
    with pytest.raises(db.InvalidStatusChange):
        db.set_week_status(conn, week.id, WeekStatus.GENERATED)


# --- historia: grafik końcowy po edycji ----------------------------------------


def test_history_sees_manual_edit_made_before_publishing(conn):
    emps = add_db_employees(conn, 7)
    week = db.get_or_create_week(conn, WEEK_M1)
    # rotacja: Sob R{7,1} W{2,3}, Nd R{4,5} W{6,7}
    db.save_schedule(conn, week.id, make_rotation_schedule([e.id for e in emps]))
    db.set_week_status(conn, week.id, WeekStatus.GENERATED, solver_status="OPTIMAL")
    db.set_slot(conn, week.id, SUN_E, [1, 2])
    db.set_week_status(conn, week.id, WeekStatus.PUBLISHED)

    history = db.build_history(conn, WEEK)
    assert history.prev_sunday_evening == frozenset({1, 2})
    assert history.weekend_shift_counts == {1: 2, 2: 2, 3: 1, 4: 1, 5: 1, 6: 0, 7: 1}


# --- historia: okno i statusy ---------------------------------------------------


def test_history_ignores_previous_week_that_is_only_generated(conn):
    add_db_employees(conn, 4)
    week = db.get_or_create_week(conn, WEEK_M1)
    db.save_schedule(conn, week.id, make_schedule({SUN_E: [1, 2], SAT_M: [3, 4]}))
    db.set_week_status(conn, week.id, WeekStatus.GENERATED)

    history = db.build_history(conn, WEEK)
    assert history.prev_sunday_evening == frozenset()
    assert history.weekend_shift_counts == {}


def test_history_gap_week_gives_no_prev_sunday_but_counts_week_minus_two(conn):
    add_db_employees(conn, 4)
    publish_week(conn, WEEK_M2, make_schedule({SUN_E: [1, 2], SAT_M: [1, 3]}))

    history = db.build_history(conn, WEEK)
    assert history.prev_sunday_evening == frozenset()
    assert history.weekend_shift_counts == {1: 2, 2: 1, 3: 1}


def test_history_ignores_week_outside_window(conn):
    add_db_employees(conn, 4)
    publish_week(conn, WEEK_M3, make_schedule({SUN_E: [1, 2], SAT_M: [3, 4]}))
    assert db.build_history(conn, WEEK).weekend_shift_counts == {}


def test_history_weekday_only_employee_has_explicit_zero(conn):
    add_db_employees(conn, 4)
    publish_week(conn, WEEK_M1, make_schedule({MON_M: [3, 4], SAT_M: [1, 2]}))
    counts = db.build_history(conn, WEEK).weekend_shift_counts
    assert counts[3] == 0 and counts[4] == 0


def test_history_employee_without_shifts_in_window_has_no_key(conn):
    add_db_employees(conn, 5)
    publish_week(conn, WEEK_M1, make_schedule({MON_M: [3, 4], SAT_M: [1, 2]}))
    assert 5 not in db.build_history(conn, WEEK).weekend_shift_counts


# --- tygodnie -----------------------------------------------------------------


def test_get_or_create_week_rejects_non_monday(conn):
    with pytest.raises(ValueError):
        db.get_or_create_week(conn, date(2026, 12, 8))


def test_get_or_create_week_is_idempotent(conn):
    w1 = db.get_or_create_week(conn, WEEK)
    w2 = db.get_or_create_week(conn, WEEK)
    assert w1 == w2
    assert w1.status is WeekStatus.DRAFT
    assert conn.execute("SELECT COUNT(*) FROM weeks").fetchone()[0] == 1


# --- upcoming_week_start ------------------------------------------------------


def test_upcoming_week_start_on_monday_is_next_monday():
    assert upcoming_week_start(date(2026, 11, 30)) == date(2026, 12, 7)


def test_upcoming_week_start_on_sunday_is_next_day():
    assert upcoming_week_start(date(2026, 12, 6)) == date(2026, 12, 7)


def test_upcoming_week_start_on_wednesday_is_nearest_monday():
    assert upcoming_week_start(date(2026, 12, 2)) == date(2026, 12, 7)


# --- Telegram -----------------------------------------------------------------


def test_telegram_account_moved_to_other_employee_unlinks_first(conn):
    a, b = add_db_employees(conn, 2)
    db.confirm_link(conn, db.create_link_request(conn, 555, 9001, "konto_testowe", a.id))
    db.confirm_link(conn, db.create_link_request(conn, 555, 9001, "konto_testowe", b.id))

    assert db.employee_by_telegram(conn, 555) == b
    assert db.telegram_chat_ids(conn) == {b.id: 9001}
    row = conn.execute("SELECT telegram_user_id, telegram_chat_id FROM employees WHERE id = ?", (a.id,)).fetchone()
    assert tuple(row) == (None, None)


def test_employee_by_telegram_returns_none_for_unknown_account(conn):
    add_db_employees(conn, 1)
    assert db.employee_by_telegram(conn, 12345) is None


def test_telegram_chat_ids_skips_unlinked_and_inactive(conn):
    a, _b, c = add_db_employees(conn, 3)
    db.confirm_link(conn, db.create_link_request(conn, 501, 9501, None, a.id))
    db.confirm_link(conn, db.create_link_request(conn, 503, 9503, None, c.id))
    db.deactivate_employee(conn, c.id)
    assert db.telegram_chat_ids(conn) == {a.id: 9501}


# =============================================================================
# B. Uwagi reviewera (oczekiwane zachowanie, mogą być czerwone)
# =============================================================================


def test_published_week_stays_locked_after_status_rollback_attempt(conn):
    emps = add_db_employees(conn, 7)
    week = publish_week(conn, WEEK, make_rotation_schedule([e.id for e in emps]))
    before = assignments_rows(conn, week.id)
    with pytest.raises(Exception):  # noqa: B017 - dowolny wyjątek: przy zmianie statusu lub przy set_slot
        db.set_week_status(conn, week.id, WeekStatus.DRAFT)
        db.set_slot(conn, week.id, MON_M, [6, 7])
    assert assignments_rows(conn, week.id) == before


def test_published_week_status_cannot_change(conn):
    emps = add_db_employees(conn, 7)
    week = publish_week(conn, WEEK, make_rotation_schedule([e.id for e in emps]))
    for status in (WeekStatus.DRAFT, WeekStatus.COLLECTING, WeekStatus.GENERATED):
        try:
            db.set_week_status(conn, week.id, status)
        except Exception:  # noqa: BLE001 - odrzucenie zmiany jest poprawnym zachowaniem
            pass
        assert db.get_week_by_id(conn, week.id).status is WeekStatus.PUBLISHED, status


def test_status_check_and_write_are_atomic_across_connections(db_path, monkeypatch):
    """Publikacja z drugiego połączenia nie może wejść między sprawdzenie statusu a zapis grafiku."""
    c1 = db.connect(db_path)
    c2 = db.connect(db_path, timeout=0.1)
    emps = add_db_employees(c1, 7)
    week = db.get_or_create_week(c1, WEEK)
    db.set_week_status(c1, week.id, WeekStatus.GENERATED)

    original = db._status_in_tx
    attempts: list[Exception] = []

    def check_then_try_publish_elsewhere(conn, week_id, today=None):
        status = original(conn, week_id, today)
        try:
            db.set_week_status(c2, week_id, WeekStatus.PUBLISHED)
        except sqlite3.OperationalError as exc:  # baza zablokowana przez trwający zapis c1
            attempts.append(exc)
        return status

    monkeypatch.setattr(db, "_status_in_tx", check_then_try_publish_elsewhere)
    try:
        db.save_schedule(c1, week.id, make_rotation_schedule([e.id for e in emps]))
        assert attempts, "drugie połączenie nie powinno móc opublikować w trakcie zapisu"
        assert db.get_week_by_id(c2, week.id).status is WeekStatus.GENERATED
    finally:
        c1.close()
        c2.close()


def test_history_skips_deactivated_employees(conn):
    a, b, x = add_db_employees(conn, 3)
    publish_week(conn, WEEK_M2, make_schedule({SAT_M: [x.id], SUN_M: [x.id], SAT_E: [a.id]}))
    publish_week(conn, WEEK_M1, make_schedule({SAT_M: [x.id], SUN_E: [a.id], MON_M: [b.id]}))
    db.deactivate_employee(conn, x.id)

    history = db.build_history(conn, WEEK)
    assert history.weekend_shift_counts == {a.id: 2, b.id: 0}
    assert history.weekend_count(999) == 1  # nowa osoba = średnia aktywnych (2 + 0) / 2


def test_confirm_rejected_link_request_raises_and_does_not_link(conn):
    (a,) = add_db_employees(conn, 1)
    req = db.create_link_request(conn, 555, 9001, None, a.id)
    db.reject_link(conn, req)
    with pytest.raises(ValueError):
        db.confirm_link(conn, req)
    assert db.employee_by_telegram(conn, 555) is None


def test_confirming_one_request_rejects_other_pending_for_same_employee(conn):
    (a,) = add_db_employees(conn, 1)
    r1 = db.create_link_request(conn, 501, 9501, None, a.id)
    r2 = db.create_link_request(conn, 502, 9502, None, a.id)
    db.confirm_link(conn, r1)
    status = conn.execute("SELECT status FROM link_requests WHERE id = ?", (r2,)).fetchone()[0]
    assert status == "rejected"
    assert db.employee_by_telegram(conn, 501) == a


def test_link_request_for_inactive_employee_raises(conn):
    (a,) = add_db_employees(conn, 1)
    db.deactivate_employee(conn, a.id)
    with pytest.raises(ValueError):
        db.create_link_request(conn, 555, 9001, None, a.id)


def test_second_pending_request_from_same_account_raises(conn):
    a, b = add_db_employees(conn, 2)
    db.create_link_request(conn, 555, 9001, None, a.id)
    with pytest.raises((ValueError, sqlite3.IntegrityError)):
        db.create_link_request(conn, 555, 9001, None, b.id)
    assert len(db.pending_link_requests(conn)) == 1


def test_add_employee_with_duplicate_active_name_raises(conn):
    db.add_employee(conn, "Ala Testowa")
    with pytest.raises(ValueError):
        db.add_employee(conn, "Ala Testowa")


def test_save_preferences_rejects_no_response(conn):
    (a,) = add_db_employees(conn, 1)
    week = db.get_or_create_week(conn, WEEK)
    with pytest.raises(ValueError):
        db.save_preferences(conn, week.id, Preferences.no_response(a.id))
    assert db.load_preferences(conn, week.id) == {}


def test_get_week_by_id_unknown_raises_key_error(conn):
    with pytest.raises(KeyError):
        db.get_week_by_id(conn, 999)


def test_save_schedule_with_duplicate_employee_in_slot_raises(conn):
    add_db_employees(conn, 2)
    week = db.get_or_create_week(conn, WEEK)
    with pytest.raises(ValueError):
        db.save_schedule(conn, week.id, make_schedule({MON_M: [1, 1]}))


def test_set_slot_with_duplicate_employee_raises(conn):
    add_db_employees(conn, 2)
    week = db.get_or_create_week(conn, WEEK)
    with pytest.raises(ValueError):
        db.set_slot(conn, week.id, MON_M, [1, 1])


def test_is_empty_true_when_only_empty_draft_week_exists(conn):
    # samo otwarcie panelu zakłada pusty tydzień DRAFT; to nie blokuje `--demo`
    db.get_or_create_week(conn, WEEK)
    assert db.is_empty(conn) is True


def test_is_empty_false_when_non_draft_week_exists_without_employees(conn):
    week = db.get_or_create_week(conn, WEEK)
    db.set_week_status(conn, week.id, WeekStatus.COLLECTING)
    assert db.is_empty(conn) is False


def test_is_empty_false_when_employee_exists(conn):
    add_db_employees(conn, 1)
    assert db.is_empty(conn) is False


# =============================================================================
# C. Dopisane przy poprawkach: miniony tydzień, korekta bieżącego, normalizacja
# =============================================================================


def test_past_week_cannot_be_edited_even_when_published(conn):
    # TODAY = 2026-11-30, więc tydzień 2026-11-23 już minął
    emps = add_db_employees(conn, 7)
    week = publish_week(conn, WEEK_M2, make_rotation_schedule([e.id for e in emps]))
    before = assignments_rows(conn, week.id)

    with pytest.raises(db.ScheduleLocked, match="minął"):
        db.set_slot(conn, week.id, MON_M, [6, 7])
    assert assignments_rows(conn, week.id) == before
    assert not db.get_week_by_id(conn, week.id).needs_resend


def test_past_unpublished_week_cannot_get_new_schedule(conn):
    week = db.get_or_create_week(conn, WEEK_M2)
    with pytest.raises(db.ScheduleLocked, match="minął"):
        db.save_schedule(conn, week.id, make_schedule({MON_M: [1, 2]}))


def test_current_week_published_can_still_be_corrected(conn):
    # tydzień 2026-11-30 trwa (TODAY) -> nagła zmiana jest możliwa
    emps = add_db_employees(conn, 7)
    week = publish_week(conn, WEEK_M1, make_rotation_schedule([e.id for e in emps]))

    db.set_slot(conn, week.id, SUN_E, [1, 2])

    assert db.get_week_by_id(conn, week.id).needs_resend


def test_history_scales_partial_window_to_full_window(conn):
    # A pracuje w obu tygodniach (1 + 1 weekend = 2); N tylko w tygodniu -1 (1 weekend -> skala x2 = 2)
    a, n = add_db_employees(conn, 2)
    publish_week(conn, WEEK_M2, make_schedule({SAT_M: [a.id], TUE_M: [a.id]}))
    publish_week(conn, WEEK_M1, make_schedule({SAT_M: [a.id], SUN_M: [n.id]}))

    assert db.build_history(conn, WEEK).weekend_shift_counts == {a.id: 2, n.id: 2}


def test_history_scaling_keeps_zero_for_weekday_only_worker(conn):
    a, n = add_db_employees(conn, 2)
    publish_week(conn, WEEK_M2, make_schedule({SAT_M: [a.id]}))
    publish_week(conn, WEEK_M1, make_schedule({SAT_M: [a.id], TUE_M: [n.id]}))

    assert db.build_history(conn, WEEK).weekend_shift_counts == {a.id: 2, n.id: 0}


def test_update_employee_to_taken_name_raises(conn):
    a, b = add_db_employees(conn, 2)
    with pytest.raises(ValueError):
        db.update_employee(conn, b.id, name=a.name)
    db.update_employee(conn, a.id, name=a.name)  # ta sama osoba może "zmienić" na swoje nazwisko


def test_deactivated_name_can_be_reused(conn):
    (a,) = add_db_employees(conn, 1)
    db.deactivate_employee(conn, a.id)
    assert db.add_employee(conn, a.name).id != a.id


# --- etap 6: powiązanie z botem i szkice uwag --------------------------------------


def test_confirm_link_returns_employee_id(conn):
    _a, b = add_db_employees(conn, 2)
    request_id = db.create_link_request(conn, 701, 9701, None, b.id)
    assert db.confirm_link(conn, request_id) == b.id
    assert db.employee_by_telegram(conn, 701) == b


def test_pending_link_for_returns_request_of_that_account(conn):
    a, b = add_db_employees(conn, 2)
    db.create_link_request(conn, 801, 9801, "konto_a", a.id)
    rid = db.create_link_request(conn, 802, 9802, "konto_b", b.id)
    pending = db.pending_link_for(conn, 802)
    assert pending is not None and pending.id == rid and pending.employee_id == b.id


def test_pending_link_for_none_for_unknown_account(conn):
    add_db_employees(conn, 1)
    assert db.pending_link_for(conn, 12345) is None


def test_pending_link_for_none_after_confirm_or_reject(conn):
    a, b = add_db_employees(conn, 2)
    db.confirm_link(conn, db.create_link_request(conn, 901, 9901, None, a.id))
    db.reject_link(conn, db.create_link_request(conn, 902, 9902, None, b.id))
    assert db.pending_link_for(conn, 901) is None
    assert db.pending_link_for(conn, 902) is None


def test_note_draft_missing_is_empty_string(conn):
    (a,) = add_db_employees(conn, 1)
    week = db.get_or_create_week(conn, WEEK)
    assert db.note_draft(conn, week.id, a.id) == ""


def test_note_draft_upsert_overwrites(conn):
    a, b = add_db_employees(conn, 2)
    week = db.get_or_create_week(conn, WEEK)
    db.save_note_draft(conn, week.id, a.id, "pierwsza")
    db.save_note_draft(conn, week.id, a.id, "druga")
    db.save_note_draft(conn, week.id, b.id, "inna osoba")
    assert db.note_draft(conn, week.id, a.id) == "druga"
    assert db.note_draft(conn, week.id, b.id) == "inna osoba"
    assert conn.execute("SELECT COUNT(*) FROM note_drafts").fetchone()[0] == 2


def test_note_draft_is_per_week(conn):
    (a,) = add_db_employees(conn, 1)
    w1, w2 = db.get_or_create_week(conn, WEEK), db.get_or_create_week(conn, WEEK + timedelta(days=7))
    db.save_note_draft(conn, w1.id, a.id, "tydzień 1")
    assert db.note_draft(conn, w2.id, a.id) == ""


def test_delete_note_draft_removes_only_that_person(conn):
    a, b = add_db_employees(conn, 2)
    week = db.get_or_create_week(conn, WEEK)
    db.save_note_draft(conn, week.id, a.id, "x")
    db.save_note_draft(conn, week.id, b.id, "y")
    db.delete_note_draft(conn, week.id, a.id)
    db.delete_note_draft(conn, week.id, a.id)  # drugi raz: bez błędu
    assert db.note_draft(conn, week.id, a.id) == ""
    assert db.note_draft(conn, week.id, b.id) == "y"


def test_note_draft_survives_reconnect(db_path):
    conn = db.connect(db_path)
    (a,) = add_db_employees(conn, 1)
    week = db.get_or_create_week(conn, WEEK)
    db.save_note_draft(conn, week.id, a.id, "po restarcie")
    conn.close()
    conn = db.connect(db_path)
    try:
        assert db.note_draft(conn, week.id, a.id) == "po restarcie"
    finally:
        conn.close()


# =============================================================================
# D. Czyszczenie grafiku (clear_schedule), wycofanie rozesłanego grafiku, migracja v2 -> v3
# =============================================================================

GAP_REASON = "brak chętnych"


def _schedule_with_gap(ids: list[int]):
    """Rotacja z pustym poniedziałkowym porankiem (z powodem), żeby było co usuwać w empty_shifts."""
    schedule = make_rotation_schedule(ids)
    schedule.assignments[MON_M] = []
    schedule.empty_reasons[MON_M] = GAP_REASON
    return schedule


def _save_answers(conn, week_id: int, ids: list[int]) -> None:
    db.save_preferences(conn, week_id, Preferences(ids[0], grid={MON_M: Availability.CANNOT, SAT_E: Availability.PREFER_NOT},
                                                   note="wolę rano"))
    db.save_preferences(conn, week_id, Preferences(ids[1], grid={}, note=""))


@pytest.fixture
def staff_ids(conn) -> list[int]:
    return [e.id for e in add_db_employees(conn, 7)]


@pytest.fixture
def gen_week(conn, staff_ids) -> db.Week:
    """Planowany tydzień (2026-12-07) w GENERATED, z dwiema odpowiedziami i pustą zmianą z powodem."""
    week = db.get_or_create_week(conn, WEEK)
    _save_answers(conn, week.id, staff_ids)
    return generate_week(conn, WEEK, _schedule_with_gap(staff_ids))


@pytest.fixture
def pub_week(conn, gen_week) -> db.Week:
    db.set_week_status(conn, gen_week.id, WeekStatus.PUBLISHED)
    return db.get_week_by_id(conn, gen_week.id)


def _snapshot(conn, week_id: int) -> tuple:
    """Wszystko, co clear_schedule mógłby zmienić (do sprawdzania „nic nie zmienione”)."""
    return (week_row(conn, week_id), assignments_rows(conn, week_id), db.load_schedule(conn, week_id).empty_reasons,
            db.load_preferences(conn, week_id), table_count(conn, "preference_cells", week_id))


def test_clear_generated_removes_assignments_and_empty_shifts(conn, gen_week):
    assert table_count(conn, "assignments", gen_week.id) > 0 and table_count(conn, "empty_shifts", gen_week.id) == 1
    db.clear_schedule(conn, gen_week.id, expected_revision=gen_week.schedule_revision)
    assert table_count(conn, "assignments", gen_week.id) == 0
    assert table_count(conn, "empty_shifts", gen_week.id) == 0
    assert not db.has_schedule(conn, gen_week.id)


def test_clear_keeps_preferences_and_cells(conn, gen_week, staff_ids):
    before = db.load_preferences(conn, gen_week.id)
    cells = table_count(conn, "preference_cells", gen_week.id)
    db.clear_schedule(conn, gen_week.id, expected_revision=gen_week.schedule_revision)
    assert db.load_preferences(conn, gen_week.id) == before
    assert set(before) == {staff_ids[0], staff_ids[1]} and before[staff_ids[0]].note == "wolę rano"
    assert table_count(conn, "preference_cells", gen_week.id) == cells == 2 * len(ALL_SLOTS)


def test_clear_generated_resets_week_row_and_returns_previous_status(conn, gen_week):
    assert week_row(conn, gen_week.id)["generated_at"] is not None
    previous = db.clear_schedule(conn, gen_week.id, expected_revision=gen_week.schedule_revision)
    row = week_row(conn, gen_week.id)
    assert previous is WeekStatus.GENERATED
    assert row["status"] == "COLLECTING"
    assert row["generated_at"] is None and row["solver_status"] is None
    assert row["changed_after_publish"] == 0
    assert row["schedule_revision"] == gen_week.schedule_revision + 1
    assert row["withdrawals"] == 0  # nic nie było rozesłane
    assert row["published_version"] == 0


def test_clear_published_counts_withdrawal_and_keeps_version(conn, pub_week):
    assert pub_week.published_version == 1
    previous = db.clear_schedule(conn, pub_week.id, expected_revision=pub_week.schedule_revision)
    row = week_row(conn, pub_week.id)
    assert previous is WeekStatus.PUBLISHED
    assert row["status"] == "COLLECTING"
    assert row["withdrawals"] == 1
    assert row["published_version"] == 1
    assert row["schedule_revision"] == pub_week.schedule_revision + 1
    assert table_count(conn, "assignments", pub_week.id) == 0


def test_clear_published_with_unsent_correction_resets_changed_flag(conn, pub_week, staff_ids):
    db.set_slot(conn, pub_week.id, TUE_M, [staff_ids[0], staff_ids[1]])
    corrected = db.get_week_by_id(conn, pub_week.id)
    assert corrected.needs_resend
    db.clear_schedule(conn, pub_week.id, expected_revision=corrected.schedule_revision)
    after = db.get_week_by_id(conn, pub_week.id)
    assert after.status is WeekStatus.COLLECTING and not after.changed_after_publish and not after.needs_resend
    assert week_row(conn, pub_week.id)["withdrawals"] == 1


def test_clear_week_starting_today_is_locked_and_unchanged(conn, staff_ids):
    week = generate_week(conn, WEEK_M1, make_rotation_schedule(staff_ids))  # WEEK_M1 == TODAY (poniedziałek)
    before = _snapshot(conn, week.id)
    with pytest.raises(db.ScheduleLocked):
        db.clear_schedule(conn, week.id, expected_revision=week.schedule_revision)
    assert _snapshot(conn, week.id) == before


def test_clear_published_past_week_is_locked_and_unchanged(conn, staff_ids):
    week = publish_week(conn, WEEK_M2, make_rotation_schedule(staff_ids))
    before = _snapshot(conn, week.id)
    with pytest.raises(db.ScheduleLocked):
        db.clear_schedule(conn, week.id, expected_revision=week.schedule_revision)
    assert _snapshot(conn, week.id) == before


def test_clear_uses_given_today_for_lock(conn, gen_week):
    with pytest.raises(db.ScheduleLocked):
        db.clear_schedule(conn, gen_week.id, expected_revision=gen_week.schedule_revision, today=WEEK)
    assert db.get_week_by_id(conn, gen_week.id).status is WeekStatus.GENERATED
    db.clear_schedule(conn, gen_week.id, expected_revision=gen_week.schedule_revision,
                      today=WEEK - timedelta(days=1))  # niedziela przed tygodniem: jeszcze wolno
    assert db.get_week_by_id(conn, gen_week.id).status is WeekStatus.COLLECTING


def test_clear_with_stale_revision_raises_state_changed_and_keeps_schedule(conn, gen_week):
    before = _snapshot(conn, gen_week.id)
    with pytest.raises(db.StateChanged):
        db.clear_schedule(conn, gen_week.id, expected_revision=gen_week.schedule_revision - 1)
    assert _snapshot(conn, gen_week.id) == before


@pytest.mark.parametrize("status", [WeekStatus.DRAFT, WeekStatus.COLLECTING])
def test_clear_without_schedule_status_raises_state_changed(conn, staff_ids, status):
    week = db.get_or_create_week(conn, WEEK)
    if status is WeekStatus.COLLECTING:
        db.set_week_status(conn, week.id, WeekStatus.COLLECTING)
    _save_answers(conn, week.id, staff_ids)
    week = db.get_week_by_id(conn, week.id)
    before = _snapshot(conn, week.id)
    with pytest.raises(db.StateChanged):
        db.clear_schedule(conn, week.id, expected_revision=week.schedule_revision)
    assert _snapshot(conn, week.id) == before


def test_clear_unknown_week_raises_key_error(conn):
    with pytest.raises(KeyError):
        db.clear_schedule(conn, 999, expected_revision=0)


@pytest.mark.parametrize("status", [WeekStatus.DRAFT, WeekStatus.COLLECTING, WeekStatus.GENERATED])
def test_trigger_still_blocks_set_week_status_rollback_from_published(conn, pub_week, status):
    with pytest.raises(db.InvalidStatusChange):
        db.set_week_status(conn, pub_week.id, status)
    assert db.get_week_by_id(conn, pub_week.id).status is WeekStatus.PUBLISHED
    assert week_row(conn, pub_week.id)["withdrawals"] == 0


def test_trigger_blocks_direct_status_update_without_withdrawal(conn, pub_week):
    with pytest.raises(sqlite3.IntegrityError):
        with conn:
            conn.execute("UPDATE weeks SET status = 'COLLECTING' WHERE id = ?", (pub_week.id,))
    assert db.get_week_by_id(conn, pub_week.id).status is WeekStatus.PUBLISHED


def test_trigger_blocks_status_update_that_keeps_withdrawals_equal(conn, pub_week):
    with pytest.raises(sqlite3.IntegrityError):
        with conn:
            conn.execute("UPDATE weeks SET status = 'DRAFT', withdrawals = withdrawals WHERE id = ?", (pub_week.id,))
    assert db.get_week_by_id(conn, pub_week.id).status is WeekStatus.PUBLISHED


def test_trigger_blocks_status_update_that_decreases_withdrawals(conn, pub_week):
    """Specyfikacja: PUBLISHED -> inny status tylko, gdy ten sam UPDATE ZWIĘKSZA withdrawals."""
    with pytest.raises(sqlite3.IntegrityError):
        with conn:
            conn.execute("UPDATE weeks SET status = 'DRAFT', withdrawals = withdrawals - 1 WHERE id = ?",
                         (pub_week.id,))
    assert db.get_week_by_id(conn, pub_week.id).status is WeekStatus.PUBLISHED


def test_trigger_allows_status_update_that_increases_withdrawals(conn, pub_week):
    with conn:
        conn.execute("UPDATE weeks SET status = 'COLLECTING', withdrawals = withdrawals + 1 WHERE id = ?",
                     (pub_week.id,))
    assert db.get_week_by_id(conn, pub_week.id).status is WeekStatus.COLLECTING


def test_second_withdrawal_after_republishing(conn, pub_week, staff_ids):
    db.clear_schedule(conn, pub_week.id, expected_revision=pub_week.schedule_revision)
    week = generate_week(conn, WEEK, make_rotation_schedule(staff_ids))
    db.set_week_status(conn, week.id, WeekStatus.PUBLISHED)
    republished = db.get_week_by_id(conn, week.id)
    assert republished.status is WeekStatus.PUBLISHED and republished.published_version == 2

    previous = db.clear_schedule(conn, week.id, expected_revision=republished.schedule_revision)

    row = week_row(conn, week.id)
    assert previous is WeekStatus.PUBLISHED
    assert (row["status"], row["withdrawals"], row["published_version"]) == ("COLLECTING", 2, 2)


def test_clear_generated_after_earlier_withdrawal_does_not_count_again(conn, pub_week, staff_ids):
    db.clear_schedule(conn, pub_week.id, expected_revision=pub_week.schedule_revision)
    week = generate_week(conn, WEEK, make_rotation_schedule(staff_ids))
    db.clear_schedule(conn, week.id, expected_revision=week.schedule_revision)
    assert week_row(conn, week.id)["withdrawals"] == 1


def test_withdrawn_week_no_longer_counts_in_history(conn, pub_week, staff_ids):
    nxt = WEEK + timedelta(days=7)
    before = db.build_history(conn, nxt)
    assert before.prev_sunday_evening  # niedzielny wieczór z rozesłanego grafiku
    db.clear_schedule(conn, pub_week.id, expected_revision=pub_week.schedule_revision)
    after = db.build_history(conn, nxt)
    assert after.prev_sunday_evening == frozenset()
    assert after.weekend_shift_counts == {}  # w oknie nie ma już żadnego rozesłanego tygodnia


# --- migracja v2 -> v3 ---------------------------------------------------------------

V2_WEEKS = """
CREATE TABLE weeks (
    id                      INTEGER PRIMARY KEY,
    week_start              TEXT NOT NULL UNIQUE,
    status                  TEXT NOT NULL DEFAULT 'DRAFT'
                            CHECK (status IN ('DRAFT', 'COLLECTING', 'GENERATED', 'PUBLISHED')),
    collecting_started_at   TEXT,
    generated_at            TEXT,
    published_at            TEXT,
    solver_status           TEXT,
    published_version       INTEGER NOT NULL DEFAULT 0,
    schedule_revision       INTEGER NOT NULL DEFAULT 0,
    changed_after_publish   INTEGER NOT NULL DEFAULT 0 CHECK (changed_after_publish IN (0, 1))
);
CREATE TRIGGER weeks_published_is_final
BEFORE UPDATE OF status ON weeks
WHEN OLD.status = 'PUBLISHED' AND NEW.status <> 'PUBLISHED'
BEGIN
    SELECT RAISE(ABORT, 'opublikowany tydzień nie może wrócić do wcześniejszego statusu');
END;
INSERT INTO weeks (week_start, status, generated_at, solver_status, published_version, schedule_revision)
    VALUES ('2026-11-30', 'PUBLISHED', '2026-11-20T10:00:00+00:00', 'OPTIMAL', 1, 3),
           ('2026-12-07', 'PUBLISHED', '2026-11-27T10:00:00+00:00', 'OPTIMAL', 2, 5);
PRAGMA user_version = 2;
"""


@pytest.fixture
def v2_db(db_path):
    raw = sqlite3.connect(db_path)
    raw.executescript(V2_WEEKS)
    raw.close()
    return db_path


def _trigger_sql(conn) -> str:
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = 'weeks_published_is_final'")
    return row.fetchone()[0]


def test_migration_v2_adds_withdrawals_column_and_bumps_version(v2_db):
    conn = db.connect(v2_db)
    try:
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(weeks)")}
        assert "withdrawals" in columns
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    finally:
        conn.close()


def test_migration_v2_replaces_trigger_with_withdrawal_aware_one(v2_db):
    conn = db.connect(v2_db)
    try:
        assert "withdrawals" in _trigger_sql(conn)
        triggers = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type = 'trigger'"
                                " AND name = 'weeks_published_is_final'").fetchone()[0]
        assert triggers == 1
    finally:
        conn.close()


def test_migration_v2_keeps_data(v2_db):
    conn = db.connect(v2_db)
    try:
        cur, nxt = db.get_week(conn, WEEK_M1), db.get_week(conn, WEEK)
        assert (cur.status, cur.published_version, cur.schedule_revision) == (WeekStatus.PUBLISHED, 1, 3)
        assert (nxt.status, nxt.published_version, nxt.schedule_revision) == (WeekStatus.PUBLISHED, 2, 5)
        assert week_row(conn, nxt.id)["withdrawals"] == 0
        assert week_row(conn, nxt.id)["solver_status"] == "OPTIMAL"
    finally:
        conn.close()


def test_migrated_db_allows_clear_and_still_blocks_rollback(v2_db):
    conn = db.connect(v2_db)
    try:
        cur, nxt = db.get_week(conn, WEEK_M1), db.get_week(conn, WEEK)
        with pytest.raises(db.InvalidStatusChange):
            db.set_week_status(conn, nxt.id, WeekStatus.GENERATED)
        assert db.clear_schedule(conn, nxt.id, expected_revision=5) is WeekStatus.PUBLISHED
        assert week_row(conn, nxt.id)["withdrawals"] == 1
        assert db.get_week_by_id(conn, nxt.id).status is WeekStatus.COLLECTING
        assert db.get_week_by_id(conn, cur.id).status is WeekStatus.PUBLISHED
    finally:
        conn.close()


def test_init_db_twice_keeps_single_current_trigger(v2_db):
    conn = db.connect(v2_db)
    try:
        db.init_db(conn)
        db.init_db(conn)
        assert "withdrawals" in _trigger_sql(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    finally:
        conn.close()


# =============================================================================
# E. Odłączanie Telegramu (db.unlink_telegram) i uwaga ze szkicu przy zapisie preferencji
# =============================================================================


def test_unlink_telegram_returns_chat_id_and_clears_link(conn, staff_ids):
    link_telegram(conn, staff_ids[0], 5001)
    assert db.unlink_telegram(conn, staff_ids[0]) == 5001
    assert staff_ids[0] not in db.telegram_chat_ids(conn)
    assert staff_ids[0] not in db.telegram_usernames(conn)
    assert db.employee_by_telegram(conn, 5001) is None
    row = conn.execute("SELECT telegram_user_id, telegram_chat_id FROM employees WHERE id = ?",
                       (staff_ids[0],)).fetchone()
    assert tuple(row) == (None, None)


def test_unlink_telegram_without_link_returns_none(conn, staff_ids):
    assert db.unlink_telegram(conn, staff_ids[0]) is None


def test_unlink_telegram_unknown_employee_raises_key_error(conn):
    with pytest.raises(KeyError):
        db.unlink_telegram(conn, 999)


def test_unlink_telegram_touches_only_that_employee(conn, staff_ids):
    link_telegram(conn, staff_ids[0], 5001)
    link_telegram(conn, staff_ids[1], 5002)
    db.unlink_telegram(conn, staff_ids[0])
    assert db.telegram_chat_ids(conn) == {staff_ids[1]: 5002}


def test_unlinked_account_can_be_linked_again(conn, staff_ids):
    link_telegram(conn, staff_ids[0], 5001)
    db.unlink_telegram(conn, staff_ids[0])
    link_telegram(conn, staff_ids[0], 5001)
    assert db.telegram_chat_ids(conn) == {staff_ids[0]: 5001}
    assert db.employee_by_telegram(conn, 5001).id == staff_ids[0]


def test_save_preferences_with_note_draft_uses_draft(conn, staff_ids):
    week = db.get_or_create_week(conn, WEEK)
    db.save_note_draft(conn, week.id, staff_ids[0], "ze szkicu")
    note = db.save_preferences(conn, week.id, Preferences(staff_ids[0], grid={}, note="z obiektu"),
                               use_note_draft=True)
    assert note == "ze szkicu"
    assert db.load_preferences(conn, week.id)[staff_ids[0]].note == "ze szkicu"
    assert db.note_draft(conn, week.id, staff_ids[0]) == ""


def test_save_preferences_with_note_draft_but_no_draft_saves_empty_note(conn, staff_ids):
    week = db.get_or_create_week(conn, WEEK)
    note = db.save_preferences(conn, week.id, Preferences(staff_ids[0], grid={}, note="z obiektu"),
                               use_note_draft=True)
    assert note == "" and db.load_preferences(conn, week.id)[staff_ids[0]].note == ""


def test_save_preferences_without_flag_uses_prefs_note(conn, staff_ids):
    week = db.get_or_create_week(conn, WEEK)
    db.save_note_draft(conn, week.id, staff_ids[0], "ze szkicu")
    note = db.save_preferences(conn, week.id, Preferences(staff_ids[0], grid={}, note="z obiektu"))
    assert note == "z obiektu"
    assert db.load_preferences(conn, week.id)[staff_ids[0]].note == "z obiektu"


# --- stawka godzinowa (v4) ------------------------------------------------------


def test_new_employee_gets_default_hourly_rate(conn):
    e = db.add_employee(conn, "Ala Testowa")
    assert db.get_employee(conn, e.id).hourly_rate == HOURLY_RATE_PLN


def test_update_employee_changes_only_hourly_rate(conn):
    e = db.add_employee(conn, "Ala Testowa", 24)
    db.update_employee(conn, e.id, hourly_rate=45)
    got = db.get_employee(conn, e.id)
    assert (got.name, got.weekly_hours_limit, got.hourly_rate) == ("Ala Testowa", 24, 45)


def test_negative_hourly_rate_rejected_by_schema(conn):
    e = db.add_employee(conn, "Ala Testowa")
    with pytest.raises(sqlite3.IntegrityError):
        db.update_employee(conn, e.id, hourly_rate=-1)


def test_migration_v3_adds_hourly_rate_with_default(db_path):
    raw = sqlite3.connect(db_path)
    raw.executescript(
        "CREATE TABLE employees (id INTEGER PRIMARY KEY, name TEXT NOT NULL,"
        " weekly_hours_limit INTEGER NOT NULL DEFAULT 40, active INTEGER NOT NULL DEFAULT 1,"
        " telegram_user_id INTEGER UNIQUE, telegram_chat_id INTEGER, created_at TEXT NOT NULL);"
        "INSERT INTO employees (name, weekly_hours_limit, created_at) VALUES ('Ala Testowa', 32, 'x');"
        "PRAGMA user_version = 3;"
    )
    raw.close()
    conn = db.connect(db_path)
    try:
        (e,) = db.list_employees(conn)
        assert (e.name, e.weekly_hours_limit, e.hourly_rate) == ("Ala Testowa", 32, HOURLY_RATE_PLN)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    finally:
        conn.close()


def test_is_empty_false_when_draft_week_has_empty_shift(conn):
    week = db.get_or_create_week(conn, WEEK)
    with conn:
        conn.execute("INSERT INTO empty_shifts (week_id, day, shift, reason) VALUES (?, 0, 'MORNING', 'x')",
                     (week.id,))
    assert db.is_empty(conn) is False
