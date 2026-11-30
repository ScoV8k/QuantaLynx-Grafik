"""Testy smoke panelu: strony się renderują, a akcje przechodzą przez cykl (CLAUDE.md: UI tylko smoke)."""

from __future__ import annotations

import re
import warnings
from datetime import timedelta

import pytest

with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    from fastapi.testclient import TestClient

from conftest import TODAY
from grafik import db
from grafik.config import Settings
from grafik.domain import WeekStatus, upcoming_week_start
from grafik.seed import seed_demo
from grafik.web.app import create_app

PLANNED = upcoming_week_start(TODAY)
HX = {"HX-Request": "true"}


@pytest.fixture
def client(db_path):
    return TestClient(create_app(Settings(database_path=str(db_path), solver_time_limit_s=5)))


@pytest.fixture
def demo(db_path, client):
    conn = db.connect(db_path)
    seed_demo(conn, today=TODAY)
    week = db.get_week(conn, PLANNED)
    ids = [e.id for e in db.list_employees(conn)]
    conn.close()
    return client, week.id, ids


def toasts(html: str) -> list[tuple[str, str]]:
    return re.findall(r'toast--(ok|err)"[^>]*>([^<]*)', html)


def status(db_path, week_id: int) -> WeekStatus:
    conn = db.connect(db_path)
    try:
        return db.get_week_by_id(conn, week_id).status
    finally:
        conn.close()


def generated(demo, db_path):
    client, week_id, ids = demo
    client.post(f"/tydzien/{week_id}/start")
    client.post(f"/tydzien/{week_id}/zamknij")
    assert status(db_path, week_id) is WeekStatus.GENERATED
    return client, week_id, ids


# --- puste i podstawowe strony ---------------------------------------------------


@pytest.mark.parametrize("url", ["/tydzien", "/symulator", "/pracownicy"])
def test_pages_render_on_empty_database(client, url):
    r = client.get(url)
    assert r.status_code == 200
    assert "Grafik" in r.text


def test_root_redirects_to_week(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/tydzien"


def test_static_assets_are_served(client):
    for path in ("/static/app.css", "/static/app.js", "/static/htmx.min.js"):
        assert client.get(path).status_code == 200


def test_unknown_week_date_shows_empty_state(client):
    r = client.get("/tydzien?od=2020-01-06")
    assert r.status_code == 200 and "Brak grafiku" in r.text


def test_invalid_week_date_falls_back_to_planned_week(client):
    assert client.get("/tydzien?od=nie-data").status_code == 200


# --- pełny cykl przez HTTP ----------------------------------------------------------


def test_full_cycle_through_simulator(demo, db_path):
    client, week_id, ids = demo
    r = client.post(f"/tydzien/{week_id}/start")
    assert ("ok", "Zbieranie rozpoczęte – preferencje można wpisać w symulatorze") in toasts(r.text)

    for emp_id in ids:
        r = client.post("/symulator", data={"employee": str(emp_id), "c_0_MORNING": "CANNOT", "note": "test"})
    assert any("grafik ułożył się automatycznie" in t for _, t in toasts(r.text))
    assert status(db_path, week_id) is WeekStatus.GENERATED

    week_html = client.get("/tydzien").text
    assert week_html.count('class="sched__person"') == len(ids)
    assert "Roześlij grafik" in week_html


def test_simulator_rejects_second_submission(demo):
    client, week_id, ids = demo
    client.post(f"/tydzien/{week_id}/start")
    client.post("/symulator", data={"employee": str(ids[0])})
    r = client.post("/symulator", data={"employee": str(ids[0])})
    assert ("err", "Preferencje na ten tydzień zostały już wysłane") in toasts(r.text)


def test_simulator_ignores_unknown_cell_values(demo):
    client, week_id, ids = demo
    client.post(f"/tydzien/{week_id}/start")
    r = client.post("/symulator", data={"employee": str(ids[0]), "c_0_MORNING": "HACK"})
    assert ("ok", "Preferencje zapisane") in toasts(r.text)


def test_edit_drawer_lists_all_active_employees(demo, db_path):
    client, week_id, ids = generated(demo, db_path)
    r = client.get(f"/tydzien/{week_id}/zmiana/0/morning")
    assert r.status_code == 200
    assert r.text.count('name="employee"') == len(ids)


def test_edit_unknown_slot_is_404(demo, db_path):
    client, week_id, _ = generated(demo, db_path)
    assert client.get(f"/tydzien/{week_id}/zmiana/9/morning").status_code == 404
    assert client.get(f"/tydzien/{week_id}/zmiana/0/noon").status_code == 404


def test_edit_save_redirects_via_htmx_and_shows_gap(demo, db_path):
    client, week_id, ids = generated(demo, db_path)
    r = client.post(f"/tydzien/{week_id}/zmiana/0/morning", data={"employee": [str(ids[0])]}, headers=HX)
    assert r.status_code == 204 and "ok=Zapisano" in r.headers["HX-Redirect"]
    assert "ręczna zmiana menadżerki" in client.get("/tydzien").text


def test_publish_with_violation_requires_acknowledgement(demo, db_path):
    client, week_id, ids = demo
    client.post(f"/tydzien/{week_id}/start")
    client.post("/symulator", data={"employee": str(ids[0]), "c_0_MORNING": "CANNOT"})
    client.post(f"/tydzien/{week_id}/zamknij")
    client.post(f"/tydzien/{week_id}/zmiana/0/morning", data={"employee": [str(ids[0]), str(ids[1])]}, headers=HX)

    r = client.post(f"/tydzien/{week_id}/rozeslij", headers=HX)
    assert r.status_code == 200 and "check--need" in r.text
    assert status(db_path, week_id) is WeekStatus.GENERATED

    r = client.post(f"/tydzien/{week_id}/rozeslij", data={"ack": "1"}, headers=HX)
    assert r.status_code == 204 and "wersja+1" in r.headers["HX-Redirect"]
    assert status(db_path, week_id) is WeekStatus.PUBLISHED


def test_correction_after_publish_offers_resend(demo, db_path):
    client, week_id, ids = generated(demo, db_path)
    client.post(f"/tydzien/{week_id}/rozeslij", data={"ack": "1"}, headers=HX)
    client.post(f"/tydzien/{week_id}/zmiana/0/morning", data={"employee": [str(ids[2]), str(ids[3])]}, headers=HX)

    html = client.get("/tydzien").text
    assert "Roześlij poprawiony grafik" in html


def test_past_week_is_read_only(demo):
    client, _, _ = demo
    html = client.get(f"/tydzien?od={(PLANNED - timedelta(days=14)).isoformat()}").text
    assert "tylko do podglądu" in html
    assert "hx-get" not in html.split('<table class="sched">')[1].split("</table>")[0]


def test_regenerate_and_close_errors_are_shown(demo):
    client, week_id, _ = demo
    r = client.post(f"/tydzien/{week_id}/uloz-ponownie")
    assert toasts(r.text) and toasts(r.text)[0][0] == "err"


# --- pracownicy i Telegram ------------------------------------------------------------


def test_employee_add_duplicate_and_limit(client):
    assert ("ok", "Dodano: Nowa Osoba") in toasts(client.post("/pracownicy", data={"name": "  Nowa   Osoba ", "limit": "32"}).text)
    assert toasts(client.post("/pracownicy", data={"name": "Nowa Osoba"}).text)[0][0] == "err"
    assert toasts(client.post("/pracownicy", data={"name": "Ktoś", "limit": "500"}).text)[0][0] == "err"


def test_link_request_confirm_flow(demo, db_path):
    client, _, ids = demo
    conn = db.connect(db_path)
    rid = db.create_link_request(conn, 111, 111, "fikcyjne_konto", ids[0])
    conn.close()
    assert "fikcyjne_konto" in client.get("/pracownicy").text
    r = client.post(f"/powiazania/{rid}/potwierdz")
    assert ("ok", "Konto Telegram powiązane") in toasts(r.text)
    assert "@fikcyjne_konto" in r.text
    assert toasts(client.post(f"/powiazania/{rid}/potwierdz").text)[0][0] == "err"


def test_deactivate_employee(demo):
    client, _, ids = demo
    r = client.post(f"/pracownicy/{ids[0]}/dezaktywuj")
    assert toasts(r.text)[0][0] == "ok"


# --- poprawki po review etapu 4 ------------------------------------------------------


def test_cross_site_post_is_rejected(demo, db_path):
    client, week_id, _ = demo
    r = client.post(f"/tydzien/{week_id}/start", headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403
    r = client.post(f"/tydzien/{week_id}/start", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    assert status(db_path, week_id) is WeekStatus.DRAFT


def test_same_origin_post_is_accepted(demo, db_path):
    client, week_id, _ = demo
    r = client.post(f"/tydzien/{week_id}/start", headers={"Sec-Fetch-Site": "same-origin", "Origin": "http://testserver"})
    assert r.status_code == 200
    assert status(db_path, week_id) is WeekStatus.COLLECTING


def test_two_shifts_same_day_are_both_visible(demo, db_path):
    client, week_id, ids = generated(demo, db_path)
    sched = client.get("/tydzien").text
    before = sched.count('class="chip chip--')
    conn = db.connect(db_path)
    schedule = db.load_schedule(conn, week_id)
    conn.close()
    from grafik.domain import Shift, Slot
    evening = schedule.employees_on(Slot(2, Shift.EVENING))
    worker = next(i for i in ids if i not in evening and i not in schedule.employees_on(Slot(2, Shift.MORNING)))
    client.post(f"/tydzien/{week_id}/zmiana/2/morning",
                data={"employee": [str(worker), str(schedule.employees_on(Slot(2, Shift.MORNING))[0])]}, headers=HX)
    client.post(f"/tydzien/{week_id}/zmiana/2/evening", data={"employee": [str(worker), str(evening[0])]}, headers=HX)
    html = client.get("/tydzien").text
    # podmiany 1:1, więc liczba kafelków się nie zmienia – o ile druga zmiana tej osoby też jest widoczna
    assert html.count('class="chip chip--') == before
    assert "dwie zmiany w dniu" in html


def test_inactive_employee_on_schedule_is_named_and_not_counted(demo, db_path):
    client, week_id, _ = generated(demo, db_path)
    conn = db.connect(db_path)
    schedule = db.load_schedule(conn, week_id)
    from grafik.domain import Shift, Slot
    gone = schedule.employees_on(Slot(3, Shift.MORNING))[0]
    name = db.get_employee(conn, gone).name
    db.deactivate_employee(conn, gone)
    conn.close()
    html = client.get("/tydzien").text
    assert f"{name} jest nieaktywny(a)" in html
    assert "7–15 1/2" in html
    assert "#" + str(gone) not in html.split('aria-label="Do sprawdzenia"')[1]


def test_edit_rejects_bad_and_inactive_ids(demo, db_path):
    client, week_id, ids = generated(demo, db_path)
    for value in ("abc", "9999"):
        r = client.post(f"/tydzien/{week_id}/zmiana/0/morning", data={"employee": [value]}, headers=HX)
        assert r.status_code == 204 and "err=" in r.headers["HX-Redirect"]
    conn = db.connect(db_path)
    db.deactivate_employee(conn, ids[0])
    conn.close()
    r = client.post(f"/tydzien/{week_id}/zmiana/0/morning", data={"employee": [str(ids[0])]}, headers=HX)
    assert "err=" in r.headers["HX-Redirect"]


def test_edit_of_past_week_is_rejected(demo, db_path):
    client, _, ids = demo
    conn = db.connect(db_path)
    past = db.get_week(conn, PLANNED - timedelta(days=14))
    conn.close()
    r = client.post(f"/tydzien/{past.id}/zmiana/0/morning", data={"employee": [str(ids[0]), str(ids[1])]}, headers=HX)
    assert "err=" in r.headers["HX-Redirect"]


def test_sunday_evening_candidates_warn_about_next_monday(demo, db_path):
    """Edycja Nd 15–23 bieżącego tygodnia: osoba z Pon 7–15 w planowanym tygodniu ma ostrzeżenie."""
    client, week_id, _ = generated(demo, db_path)
    conn = db.connect(db_path)
    from grafik.domain import Shift, Slot
    monday = db.load_schedule(conn, week_id).employees_on(Slot(0, Shift.MORNING))
    current = db.get_week(conn, PLANNED - timedelta(days=7))
    conn.close()
    html = client.get(f"/tydzien/{current.id}/zmiana/6/evening").text
    assert "w następnym tygodniu ma poniedziałek 7–15" in html
    assert len(monday) == 2


def test_republish_without_changes_shows_error(demo, db_path):
    client, week_id, _ = generated(demo, db_path)
    client.post(f"/tydzien/{week_id}/rozeslij", data={"ack": "1"}, headers=HX)
    r = client.post(f"/tydzien/{week_id}/rozeslij", headers=HX)
    assert "err=" in r.headers["HX-Redirect"]


def test_simulator_outside_collecting(demo):
    client, _, ids = demo
    assert "Zbieranie preferencji nie trwa" in client.get("/symulator").text
    r = client.post("/symulator", data={"employee": str(ids[0])})
    assert toasts(r.text)[0][0] == "err"


def test_simulator_renders_selects_that_work_without_js(demo):
    client, week_id, ids = demo
    client.post(f"/tydzien/{week_id}/start")
    html = client.get("/symulator?osoba=abc").text
    assert html.count("data-pref-select") == 14
    assert '<option value="CANNOT">' in html


def test_actions_on_missing_records(client):
    assert toasts(client.post("/tydzien/999/start").text)[0][0] == "err"
    assert toasts(client.post("/pracownicy/999/limit", data={"limit": "20"}).text)[0][0] == "err"
    assert toasts(client.post("/pracownicy/999/dezaktywuj").text)[0][0] == "err"
    assert ("err", "Nie ma takiej prośby o powiązanie") in toasts(client.post("/powiazania/999/potwierdz").text)
    assert toasts(client.post("/powiazania/999/odrzuc").text)[0][0] == "err"


def test_publish_without_bot_does_not_claim_telegram_delivery(demo, db_path):
    client, week_id, _ = generated(demo, db_path)
    r = client.post(f"/tydzien/{week_id}/rozeslij", data={"ack": "1"}, headers=HX)
    assert "bez+wysy%C5%82ki" in r.headers["HX-Redirect"]


def test_failed_notification_keeps_publication(demo, db_path):
    client, week_id, _ = generated(demo, db_path)
    client.app.state.telegram_active = True

    def broken(week_id, outcome):
        raise RuntimeError("brak sieci")

    client.app.state.on_publish = broken
    r = client.post(f"/tydzien/{week_id}/rozeslij", data={"ack": "1"}, headers=HX)
    assert "err=" in r.headers["HX-Redirect"]
    assert status(db_path, week_id) is WeekStatus.PUBLISHED


def test_past_draft_week_says_it_passed(demo, db_path):
    client, _, _ = demo
    conn = db.connect(db_path)
    db.get_or_create_week(conn, PLANNED - timedelta(days=28))
    conn.close()
    html = client.get(f"/tydzien?od={(PLANNED - timedelta(days=28)).isoformat()}").text
    assert "minął bez grafiku" in html


def test_plan_next_week_button_after_publish(demo, db_path):
    client, week_id, ids = generated(demo, db_path)
    assert "Zaplanuj kolejny tydzień" not in client.get("/tydzien").text
    client.post(f"/tydzien/{week_id}/rozeslij", data={"ack": "1"}, headers=HX)
    assert "Zaplanuj kolejny tydzień" in client.get("/tydzien").text

    r = client.post(f"/tydzien/{week_id}/kolejny")
    nxt = PLANNED + timedelta(days=7)
    assert r.status_code == 200 and str(nxt.day) in r.text
    assert "Rozpocznij zbieranie" in client.get("/tydzien").text  # domyślnie otwiera nowy tydzień

    conn = db.connect(db_path)
    new_week = db.get_week(conn, nxt)
    conn.close()
    client.post(f"/tydzien/{new_week.id}/start")
    for emp_id in ids:
        r = client.post("/symulator", data={"employee": str(emp_id)})
    assert status(db_path, new_week.id) is WeekStatus.GENERATED


# --- obrazek grafiku (/tydzien/{id}/obrazek.png) -------------------------------------


def _png_size(content: bytes) -> tuple[int, int]:
    import io

    from PIL import Image

    return Image.open(io.BytesIO(content)).size


def test_image_of_unknown_week_is_404(client):
    assert client.get("/tydzien/9999/obrazek.png").status_code == 404


def test_image_of_week_without_schedule_is_404(demo, db_path):
    client, week_id, _ = demo
    assert status(db_path, week_id) is WeekStatus.DRAFT
    assert client.get(f"/tydzien/{week_id}/obrazek.png").status_code == 404


def test_image_after_generation_is_png_not_cached(demo, db_path):
    client, week_id, _ = generated(demo, db_path)
    r = client.get(f"/tydzien/{week_id}/obrazek.png")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"
    assert r.headers["cache-control"] == "no-store"
    assert _png_size(r.content)[0] == 1280


def test_image_with_invalid_dla_is_ok(demo, db_path):
    client, week_id, _ = generated(demo, db_path)
    r = client.get(f"/tydzien/{week_id}/obrazek.png", params={"dla": "abc"})
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"


def test_image_with_dla_highlights_person(demo, db_path):
    client, week_id, ids = generated(demo, db_path)
    plain = client.get(f"/tydzien/{week_id}/obrazek.png").content
    own = client.get(f"/tydzien/{week_id}/obrazek.png", params={"dla": str(ids[0])})
    assert own.status_code == 200 and own.content != plain


def test_image_download_sets_attachment_filename(demo, db_path):
    client, week_id, _ = generated(demo, db_path)
    r = client.get(f"/tydzien/{week_id}/obrazek.png", params={"pobierz": "1"})
    disposition = r.headers.get("content-disposition", "")
    assert disposition.startswith("attachment")
    assert f'filename="grafik-{PLANNED.isoformat()}.png"' in disposition


def test_image_without_pobierz_has_no_content_disposition(demo, db_path):
    client, week_id, _ = generated(demo, db_path)
    r = client.get(f"/tydzien/{week_id}/obrazek.png")
    assert "content-disposition" not in r.headers


def test_image_with_pobierz_zero_is_not_attachment(demo, db_path):
    client, week_id, _ = generated(demo, db_path)
    r = client.get(f"/tydzien/{week_id}/obrazek.png", params={"pobierz": "0"})
    assert "attachment" not in r.headers.get("content-disposition", "")


# --- image_version: numer wersji na obrazku == numer z publikacji -------------------


def _generated_week(conn) -> db.Week:
    """Tydzień PLANNED w GENERATED z pełnym grafikiem rotacyjnym (bez naruszeń blokujących)."""
    from conftest import add_db_employees, make_rotation_schedule

    staff = add_db_employees(conn, 7)
    week = db.get_or_create_week(conn, PLANNED)
    db.save_schedule(conn, week.id, make_rotation_schedule([e.id for e in staff]))
    db.set_week_status(conn, week.id, WeekStatus.GENERATED, solver_status="OPTIMAL")
    return db.get_week_by_id(conn, week.id)


def _touch_monday_morning(conn, week_id: int) -> None:
    from grafik import cycle
    from grafik.domain import Shift, Slot

    slot = Slot(0, Shift.MORNING)
    cycle.edit_slot(conn, week_id, slot, list(db.load_schedule(conn, week_id).employees_on(slot)))


def test_image_version_of_generated_week(conn):
    from grafik.web.app import image_version

    week = _generated_week(conn)
    assert week.published_version == 0
    assert image_version(week) == {"version": 1, "corrected": False}


def test_image_version_of_published_week(conn):
    from grafik import cycle
    from grafik.web.app import image_version

    week = _generated_week(conn)
    cycle.publish(conn, week.id)
    week = db.get_week_by_id(conn, week.id)
    assert week.published_version == 1 and not week.needs_resend
    assert image_version(week) == {"version": 1, "corrected": False}


def test_image_version_of_corrected_week_awaiting_resend(conn):
    from grafik import cycle
    from grafik.web.app import image_version

    week = _generated_week(conn)
    cycle.publish(conn, week.id)
    _touch_monday_morning(conn, week.id)
    week = db.get_week_by_id(conn, week.id)
    assert week.needs_resend
    assert image_version(week) == {"version": 2, "corrected": True}


def test_image_version_before_first_publish_matches_published_version(conn):
    from grafik import cycle
    from grafik.web.app import image_version

    week = _generated_week(conn)
    expected = image_version(week)["version"]
    out = cycle.publish(conn, week.id)
    assert out.published and out.version == expected


def test_image_version_before_correction_matches_published_version(conn):
    from grafik import cycle
    from grafik.web.app import image_version

    week = _generated_week(conn)
    cycle.publish(conn, week.id)
    _touch_monday_morning(conn, week.id)
    expected = image_version(db.get_week_by_id(conn, week.id))
    out = cycle.publish(conn, week.id)
    assert out.published and out.is_correction
    assert out.version == expected["version"] and expected["corrected"]
