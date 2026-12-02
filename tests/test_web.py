"""Testy smoke panelu: strony się renderują, a akcje przechodzą przez cykl (CLAUDE.md: UI tylko smoke)."""

from __future__ import annotations

import html as html_lib
import re
import warnings
from datetime import timedelta

import pytest

with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    from fastapi.testclient import TestClient

from conftest import TODAY, link_telegram
from grafik import db
from grafik.bot import NotifyTimeout, Report
from grafik.config import Settings
from grafik.domain import HOURLY_RATE_PLN, WeekStatus, upcoming_week_start
from grafik.seed import seed_demo
from grafik.web import views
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


@pytest.mark.parametrize("url", ["/tydzien", "/preferencje", "/pracownicy"])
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


def test_full_cycle_through_manual_prefs(demo, db_path):
    client, week_id, ids = demo
    r = client.post(f"/tydzien/{week_id}/start")
    assert ("ok", "Zbieranie rozpoczęte – preferencje można wpisać w zakładce Preferencje ręczne") in toasts(r.text)

    for emp_id in ids:
        r = client.post("/preferencje", data={"employee": str(emp_id), "c_0_MORNING": "CANNOT", "note": "test"})
    assert any("grafik ułożył się automatycznie" in t for _, t in toasts(r.text))
    assert status(db_path, week_id) is WeekStatus.GENERATED

    week_html = client.get("/tydzien").text
    assert week_html.count('class="sched__person"') == len(ids)
    assert "Roześlij grafik" in week_html


def test_manual_prefs_rejects_second_submission(demo):
    client, week_id, ids = demo
    client.post(f"/tydzien/{week_id}/start")
    client.post("/preferencje", data={"employee": str(ids[0])})
    r = client.post("/preferencje", data={"employee": str(ids[0])})
    assert ("err", "Preferencje na ten tydzień zostały już wysłane") in toasts(r.text)


def test_manual_prefs_ignores_unknown_cell_values(demo):
    client, week_id, ids = demo
    client.post(f"/tydzien/{week_id}/start")
    r = client.post("/preferencje", data={"employee": str(ids[0]), "c_0_MORNING": "HACK"})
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
    client.post("/preferencje", data={"employee": str(ids[0]), "c_0_MORNING": "CANNOT"})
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


def test_manual_prefs_outside_collecting(demo):
    client, _, ids = demo
    assert "Zbieranie preferencji nie trwa" in client.get("/preferencje").text
    r = client.post("/preferencje", data={"employee": str(ids[0])})
    assert toasts(r.text)[0][0] == "err"


def test_manual_prefs_renders_selects_that_work_without_js(demo):
    client, week_id, ids = demo
    client.post(f"/tydzien/{week_id}/start")
    html = client.get("/preferencje?osoba=abc").text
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
    class Broken:
        def send_schedule(self, week_id, recipients, version):
            raise RuntimeError("brak sieci")

    client.app.state.notifier = Broken()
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
        r = client.post("/preferencje", data={"employee": str(emp_id)})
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
    from grafik.cycle import image_version

    week = _generated_week(conn)
    assert week.published_version == 0
    assert image_version(week) == {"version": 1, "corrected": False}


def test_image_version_of_published_week(conn):
    from grafik import cycle
    from grafik.cycle import image_version

    week = _generated_week(conn)
    cycle.publish(conn, week.id)
    week = db.get_week_by_id(conn, week.id)
    assert week.published_version == 1 and not week.needs_resend
    assert image_version(week) == {"version": 1, "corrected": False}


def test_image_version_of_corrected_week_awaiting_resend(conn):
    from grafik import cycle
    from grafik.cycle import image_version

    week = _generated_week(conn)
    cycle.publish(conn, week.id)
    _touch_monday_morning(conn, week.id)
    week = db.get_week_by_id(conn, week.id)
    assert week.needs_resend
    assert image_version(week) == {"version": 2, "corrected": True}


def test_image_version_before_first_publish_matches_published_version(conn):
    from grafik import cycle
    from grafik.cycle import image_version

    week = _generated_week(conn)
    expected = image_version(week)["version"]
    out = cycle.publish(conn, week.id)
    assert out.published and out.version == expected


def test_image_version_before_correction_matches_published_version(conn):
    from grafik import cycle
    from grafik.cycle import image_version

    week = _generated_week(conn)
    cycle.publish(conn, week.id)
    _touch_monday_morning(conn, week.id)
    expected = image_version(db.get_week_by_id(conn, week.id))
    out = cycle.publish(conn, week.id)
    assert out.published and out.is_correction
    assert out.version == expected["version"] and expected["corrected"]


# --- etap 6: bot Telegram (atrapa notifiera) ------------------------------------------


class FakeNotifier:
    """Atrapa TelegramNotifier: zapisuje wywołania; `fail` = employee_id -> powód; `error` = wyjątek;
    `link_report` = wynik account_linked (raport wysyłki siatki albo None)."""

    def __init__(self, fail: dict[int, str] | None = None, error: Exception | None = None,
                 link_report: Report | None = None) -> None:
        self.fail, self.error, self.link_report = fail or {}, error, link_report
        self.grids: list[tuple] = []
        self.schedules: list[tuple] = []
        self.linked: list[int] = []
        self.withdrawn: list[tuple] = []
        self.unlinked: list[int] = []

    def _report(self, recipients) -> Report:
        if self.error is not None:
            raise self.error
        return Report(sent=sorted(e for e in recipients if e not in self.fail),
                      failed={e: why for e, why in self.fail.items() if e in recipients})

    def send_grids(self, week_id, recipients, reminder=False):
        self.grids.append((week_id, dict(recipients), reminder))
        return self._report(recipients)

    def send_schedule(self, week_id, recipients, version):
        self.schedules.append((week_id, dict(recipients), version))
        return self._report(recipients)

    def account_linked(self, employee_id):
        self.linked.append(employee_id)
        return self.link_report

    def schedule_withdrawn(self, week_id, recipients):
        self.withdrawn.append((week_id, dict(recipients)))
        return self._report(recipients)

    def account_unlinked(self, chat_id):
        self.unlinked.append(chat_id)
        if self.error is not None:
            raise self.error


def _link(db_path, pairs: dict[int, int]) -> None:
    conn = db.connect(db_path)
    try:
        for employee_id, chat in pairs.items():
            link_telegram(conn, employee_id, chat)
    finally:
        conn.close()


def _names(db_path) -> dict[int, str]:
    conn = db.connect(db_path)
    try:
        return {e.id: e.name for e in db.list_employees(conn)}
    finally:
        conn.close()


def _toasts(r) -> list[tuple[str, str]]:
    return [(kind, html_lib.unescape(text)) for kind, text in toasts(r.text)]


def test_remind_without_notifier_shows_error(demo):
    client, week_id, _ = demo
    client.post(f"/tydzien/{week_id}/start")
    kind, text = _toasts(client.post(f"/tydzien/{week_id}/przypomnij"))[0]
    assert kind == "err" and "Bot Telegram nie działa" in text


def test_remind_sends_only_to_linked_without_answer(demo, db_path):
    client, week_id, ids = demo
    _link(db_path, {ids[0]: 2001, ids[1]: 2002})
    client.post(f"/tydzien/{week_id}/start")
    client.post("/preferencje", data={"employee": str(ids[0])})
    fake = FakeNotifier()
    client.app.state.notifier = fake
    r = client.post(f"/tydzien/{week_id}/przypomnij")
    assert fake.grids == [(week_id, {ids[1]: 2002}, True)]
    kind, text = _toasts(r)[0]
    assert kind == "ok" and "Przypomnienie" in text and "1 z 1" in text


def test_remind_when_all_linked_answered(demo, db_path):
    client, week_id, ids = demo
    _link(db_path, {ids[0]: 2001})
    client.post(f"/tydzien/{week_id}/start")
    client.post("/preferencje", data={"employee": str(ids[0])})
    fake = FakeNotifier()
    client.app.state.notifier = fake
    kind, text = _toasts(client.post(f"/tydzien/{week_id}/przypomnij"))[0]
    assert kind == "ok" and "Nie ma komu przypominać" in text
    assert fake.grids == []


def test_remind_outside_collecting_shows_error(demo):
    client, week_id, _ = demo
    client.app.state.notifier = FakeNotifier()
    assert _toasts(client.post(f"/tydzien/{week_id}/przypomnij"))[0][0] == "err"


def test_remind_button_visible_only_with_bot_and_missing_linked(demo, db_path):
    client, week_id, ids = demo
    _link(db_path, {ids[0]: 2001})
    client.post(f"/tydzien/{week_id}/start")
    assert "/przypomnij" not in client.get("/tydzien").text
    client.app.state.notifier = FakeNotifier()
    assert f"/tydzien/{week_id}/przypomnij" in client.get("/tydzien").text


def test_start_collecting_sends_grids_through_notifier(demo, db_path):
    client, week_id, ids = demo
    _link(db_path, {ids[0]: 2001, ids[1]: 2002})
    fake = FakeNotifier()
    client.app.state.notifier = fake
    kind, text = _toasts(client.post(f"/tydzien/{week_id}/start"))[0]
    assert fake.grids == [(week_id, {ids[0]: 2001, ids[1]: 2002}, False)]
    assert kind == "ok" and "2 z 2" in text


def test_start_collecting_with_failed_delivery_shows_error(demo, db_path):
    client, week_id, ids = demo
    _link(db_path, {ids[0]: 2001, ids[1]: 2002})
    client.app.state.notifier = FakeNotifier(fail={ids[1]: "zablokował(a) bota"})
    kind, text = _toasts(client.post(f"/tydzien/{week_id}/start"))[0]
    names = _names(db_path)
    assert kind == "err" and f"nie dotarło do: {names[ids[1]]} (zablokował(a) bota)" in text
    assert status(db_path, week_id) is WeekStatus.COLLECTING


def test_publish_with_failed_delivery_shows_error_and_unlinked(demo, db_path):
    client, week_id, ids = generated(demo, db_path)
    _link(db_path, {ids[0]: 2001, ids[1]: 2002})
    fake = FakeNotifier(fail={ids[0]: "zablokował(a) bota"})
    client.app.state.notifier = fake
    kind, text = _toasts(client.post(f"/tydzien/{week_id}/rozeslij", data={"ack": "1"}))[0]
    names = _names(db_path)
    assert kind == "err"
    assert "1 z 2" in text
    assert f"nie dotarło do: {names[ids[0]]} (zablokował(a) bota)" in text
    assert "bez Telegrama" in text and names[ids[2]] in text and names[ids[1]] not in text.split("bez Telegrama")[1]
    assert status(db_path, week_id) is WeekStatus.PUBLISHED
    assert fake.schedules == [(week_id, {ids[0]: 2001, ids[1]: 2002}, 1)]


def test_publish_with_full_delivery_shows_ok(demo, db_path):
    client, week_id, ids = generated(demo, db_path)
    _link(db_path, {i: 3000 + i for i in ids})
    client.app.state.notifier = FakeNotifier()
    kind, text = _toasts(client.post(f"/tydzien/{week_id}/rozeslij", data={"ack": "1"}))[0]
    assert kind == "ok" and f"{len(ids)} z {len(ids)}" in text and "bez Telegrama" not in text


def test_link_confirm_calls_account_linked(demo, db_path):
    client, _, ids = demo
    conn = db.connect(db_path)
    rid = db.create_link_request(conn, 111, 111, None, ids[2])
    conn.close()
    fake = FakeNotifier()
    client.app.state.notifier = fake
    assert ("ok", "Konto Telegram powiązane") in _toasts(client.post(f"/powiazania/{rid}/potwierdz"))
    assert fake.linked == [ids[2]]


def test_link_confirm_survives_notifier_error(demo, db_path):
    client, _, ids = demo
    conn = db.connect(db_path)
    rid = db.create_link_request(conn, 111, 111, None, ids[2])
    conn.close()

    class Broken(FakeNotifier):
        def account_linked(self, employee_id):
            raise RuntimeError("brak sieci")

    client.app.state.notifier = Broken()
    kind, text = _toasts(client.post(f"/powiazania/{rid}/potwierdz"))[0]
    assert kind == "err" and "Konto powiązane" in text
    conn = db.connect(db_path)
    assert ids[2] in db.telegram_chat_ids(conn)
    conn.close()


def test_lifespan_with_token_when_bot_does_not_start(db_path, monkeypatch):
    import grafik.bot

    calls = []

    async def no_bot(settings):
        calls.append(settings)
        return None

    monkeypatch.setattr(grafik.bot, "start_bot", no_bot)
    app = create_app(Settings(database_path=str(db_path), solver_time_limit_s=5, telegram_bot_token="123:fikcyjny"))
    with TestClient(app) as c:
        assert len(calls) == 1
        assert c.app.state.notifier is None
        assert c.get("/tydzien").status_code == 200


def test_lifespan_sets_notifier_and_stops_runner(db_path, monkeypatch):
    import grafik.bot

    stopped = []
    notifier = FakeNotifier()

    class Runner:
        def __init__(self):
            self.notifier = notifier

        async def stop(self):
            stopped.append(True)

    async def fake_start(settings):
        return Runner()

    monkeypatch.setattr(grafik.bot, "start_bot", fake_start)
    app = create_app(Settings(database_path=str(db_path), solver_time_limit_s=5, telegram_bot_token="123:fikcyjny"))
    with TestClient(app) as c:
        assert c.app.state.notifier is notifier
    assert stopped == [True] and app.state.notifier is None


def test_lifespan_without_token_does_not_start_bot(db_path, monkeypatch):
    import grafik.bot

    async def must_not_run(settings):
        raise AssertionError("bot nie powinien startować bez tokenu")

    monkeypatch.setattr(grafik.bot, "start_bot", must_not_run)
    with TestClient(create_app(Settings(database_path=str(db_path)))) as c:
        assert c.app.state.notifier is None


# --- W3: przekroczenie czasu notifiera ---------------------------------------------
# TelegramNotifier._run zamienia przekroczenie czasu na bot.NotifyTimeout z czytelnym komunikatem
# (konwersję sprawdza test w test_bot.py); tu atrapa rzuca od razu NotifyTimeout.

TIMEOUT = NotifyTimeout("przekroczono czas wysyłki – część wiadomości mogła dotrzeć")


def test_publish_notifier_timeout_message_mentions_time(demo, db_path):
    """W3: komunikat nie może się kończyć pustym ': ' – ma mówić o przekroczeniu czasu."""
    client, week_id, _ = generated(demo, db_path)
    client.app.state.notifier = FakeNotifier(error=TIMEOUT)
    kind, text = _toasts(client.post(f"/tydzien/{week_id}/rozeslij", data={"ack": "1"}))[0]
    assert kind == "err"
    assert not text.rstrip().endswith(":")
    assert "przekroczono czas" in text
    assert status(db_path, week_id) is WeekStatus.PUBLISHED


def test_start_collecting_notifier_timeout_message_mentions_time(demo, db_path):
    """W3: to samo przy wysyłce siatki po starcie zbierania."""
    client, week_id, ids = demo
    _link(db_path, {ids[0]: 2001})
    client.app.state.notifier = FakeNotifier(error=TIMEOUT)
    kind, text = _toasts(client.post(f"/tydzien/{week_id}/start"))[0]
    assert kind == "err"
    assert not text.rstrip().endswith(":")
    assert "przekroczono czas" in text
    assert status(db_path, week_id) is WeekStatus.COLLECTING


# --- potwierdzenie powiązania: raport wysyłki siatki ------------------------------------


def _link_request(db_path, user_id: int, employee_id: int) -> int:
    conn = db.connect(db_path)
    try:
        return db.create_link_request(conn, user_id, user_id, None, employee_id)
    finally:
        conn.close()


def test_link_confirm_shows_error_when_grid_did_not_arrive(demo, db_path):
    client, _, ids = demo
    rid = _link_request(db_path, 111, ids[2])
    client.app.state.notifier = FakeNotifier(link_report=Report(failed={ids[2]: "zablokował(a) bota"}))
    kind, text = _toasts(client.post(f"/powiazania/{rid}/potwierdz"))[0]
    assert kind == "err"
    assert "siatka preferencji nie dotarła" in text and "zablokował(a) bota" in text


def test_link_confirm_ok_when_grid_arrived(demo, db_path):
    client, _, ids = demo
    rid = _link_request(db_path, 111, ids[2])
    client.app.state.notifier = FakeNotifier(link_report=Report(sent=[ids[2]]))
    assert ("ok", "Konto Telegram powiązane") in _toasts(client.post(f"/powiazania/{rid}/potwierdz"))


# --- ponowne wysłanie rozesłanego grafiku (/wyslij-ponownie) ---------------------------


def _week(db_path, week_id: int) -> db.Week:
    conn = db.connect(db_path)
    try:
        return db.get_week_by_id(conn, week_id)
    finally:
        conn.close()


def published(demo, db_path):
    client, week_id, ids = generated(demo, db_path)
    client.post(f"/tydzien/{week_id}/rozeslij", data={"ack": "1"}, headers=HX)
    assert status(db_path, week_id) is WeekStatus.PUBLISHED
    return client, week_id, ids


def test_resend_without_notifier_shows_error(demo, db_path):
    client, week_id, ids = published(demo, db_path)
    _link(db_path, {ids[0]: 2001})
    kind, text = _toasts(client.post(f"/tydzien/{week_id}/wyslij-ponownie"))[0]
    assert kind == "err" and "Bot Telegram nie działa" in text


def test_resend_sends_same_version_to_linked(demo, db_path):
    client, week_id, ids = published(demo, db_path)
    _link(db_path, {ids[0]: 2001, ids[1]: 2002})
    before = _week(db_path, week_id)
    fake = FakeNotifier()
    client.app.state.notifier = fake
    kind, text = _toasts(client.post(f"/tydzien/{week_id}/wyslij-ponownie"))[0]
    assert kind == "ok" and "wysłany ponownie" in text and "2 z 2" in text
    assert fake.schedules == [(week_id, {ids[0]: 2001, ids[1]: 2002}, before.published_version)]


def test_resend_does_not_change_version_or_state(demo, db_path):
    client, week_id, ids = published(demo, db_path)
    _link(db_path, {ids[0]: 2001})
    before = _week(db_path, week_id)
    client.app.state.notifier = FakeNotifier()
    client.post(f"/tydzien/{week_id}/wyslij-ponownie")
    after = _week(db_path, week_id)
    assert (after.status, after.published_version, after.needs_resend) == (
        WeekStatus.PUBLISHED, before.published_version, False)


def test_resend_with_failed_delivery_shows_error(demo, db_path):
    client, week_id, ids = published(demo, db_path)
    _link(db_path, {ids[0]: 2001, ids[1]: 2002})
    client.app.state.notifier = FakeNotifier(fail={ids[1]: "nie znaleziono czatu"})
    kind, text = _toasts(client.post(f"/tydzien/{week_id}/wyslij-ponownie"))[0]
    assert kind == "err" and "1 z 2" in text and "nie znaleziono czatu" in text


def test_resend_of_week_awaiting_correction_shows_error(demo, db_path):
    client, week_id, ids = published(demo, db_path)
    _link(db_path, {ids[0]: 2001})
    client.post(f"/tydzien/{week_id}/zmiana/0/morning", data={"employee": [str(ids[2]), str(ids[3])]}, headers=HX)
    assert _week(db_path, week_id).needs_resend
    fake = FakeNotifier()
    client.app.state.notifier = fake
    kind, _ = _toasts(client.post(f"/tydzien/{week_id}/wyslij-ponownie"))[0]
    assert kind == "err" and fake.schedules == []


def test_resend_of_unpublished_week_shows_error(demo, db_path):
    client, week_id, ids = generated(demo, db_path)
    _link(db_path, {ids[0]: 2001})
    fake = FakeNotifier()
    client.app.state.notifier = fake
    assert _toasts(client.post(f"/tydzien/{week_id}/wyslij-ponownie"))[0][0] == "err"
    assert fake.schedules == []


def test_resend_without_linked_shows_error(demo, db_path):
    client, week_id, _ = published(demo, db_path)
    fake = FakeNotifier()
    client.app.state.notifier = fake
    assert _toasts(client.post(f"/tydzien/{week_id}/wyslij-ponownie"))[0][0] == "err"
    assert fake.schedules == []


def test_resend_unknown_week_shows_error(client):
    client.app.state.notifier = FakeNotifier()
    assert _toasts(client.post("/tydzien/999/wyslij-ponownie"))[0][0] == "err"


def test_resend_notifier_timeout_keeps_publication(demo, db_path):
    client, week_id, ids = published(demo, db_path)
    _link(db_path, {ids[0]: 2001})
    client.app.state.notifier = FakeNotifier(error=TIMEOUT)
    kind, text = _toasts(client.post(f"/tydzien/{week_id}/wyslij-ponownie"))[0]
    assert kind == "err" and "przekroczono czas" in text
    assert status(db_path, week_id) is WeekStatus.PUBLISHED


def test_resend_button_hidden_without_bot(demo, db_path):
    client, week_id, ids = published(demo, db_path)
    _link(db_path, {ids[0]: 2001})
    html = client.get("/tydzien").text
    assert "/wyslij-ponownie" not in html
    assert "Pobierz obrazek" in html


def test_resend_button_visible_with_bot_and_linked(demo, db_path):
    client, week_id, ids = published(demo, db_path)
    _link(db_path, {ids[0]: 2001})
    client.app.state.notifier = FakeNotifier()
    html = client.get("/tydzien").text
    assert f"/tydzien/{week_id}/wyslij-ponownie" in html and "Roześlij ponownie" in html


def test_resend_button_hidden_without_linked(demo, db_path):
    client, _, _ = published(demo, db_path)
    client.app.state.notifier = FakeNotifier()
    assert "/wyslij-ponownie" not in client.get("/tydzien").text


def test_resend_button_hidden_when_week_awaits_correction(demo, db_path):
    client, week_id, ids = published(demo, db_path)
    _link(db_path, {ids[0]: 2001})
    client.post(f"/tydzien/{week_id}/zmiana/0/morning", data={"employee": [str(ids[2]), str(ids[3])]}, headers=HX)
    client.app.state.notifier = FakeNotifier()
    html = client.get("/tydzien").text
    assert "/wyslij-ponownie" not in html and "Roześlij poprawiony grafik" in html


def test_resend_button_hidden_before_publish(demo, db_path):
    client, _, ids = generated(demo, db_path)
    _link(db_path, {ids[0]: 2001})
    client.app.state.notifier = FakeNotifier()
    assert "/wyslij-ponownie" not in client.get("/tydzien").text


# --- czyszczenie grafiku (/tydzien/{id}/wyczysc) ------------------------------------------


def _db_state(db_path, week_id: int) -> tuple[WeekStatus, int, int]:
    """(status, liczba przydziałów, liczba odpowiedzi) tygodnia."""
    conn = db.connect(db_path)
    try:
        week = db.get_week_by_id(conn, week_id)
        assignments = conn.execute("SELECT COUNT(*) FROM assignments WHERE week_id = ?", (week_id,)).fetchone()[0]
        return week.status, assignments, len(db.load_preferences(conn, week_id))
    finally:
        conn.close()


def _week_html(client, start=PLANNED) -> str:
    return html_lib.unescape(client.get(f"/tydzien?od={start.isoformat()}").text)


def _clear_form(html: str) -> str:
    match = re.search(r'<form[^>]*action="/tydzien/\d+/wyczysc"[^>]*>', html)
    assert match, "brak formularza „Wyczyść grafik”"
    return match.group(0)


def test_clear_generated_week_without_notification(demo, db_path):
    client, week_id, ids = generated(demo, db_path)
    _link(db_path, {ids[0]: 2001})
    fake = FakeNotifier()
    client.app.state.notifier = fake
    kind, text = _toasts(client.post(f"/tydzien/{week_id}/wyczysc"))[0]
    assert kind == "ok" and "wyczyszczony" in text and "wycofani" not in text
    assert fake.withdrawn == []
    assert _db_state(db_path, week_id)[:2] == (WeekStatus.COLLECTING, 0)


def test_clear_keeps_answers_from_manual_prefs(demo, db_path):
    client, week_id, ids = demo
    client.post(f"/tydzien/{week_id}/start")
    client.post("/preferencje", data={"employee": str(ids[0]), "c_0_MORNING": "CANNOT"})
    client.post(f"/tydzien/{week_id}/zamknij")
    client.post(f"/tydzien/{week_id}/wyczysc")
    assert _db_state(db_path, week_id) == (WeekStatus.COLLECTING, 0, 1)


def test_clear_published_without_bot_asks_to_inform_staff(demo, db_path):
    client, week_id, ids = published(demo, db_path)
    _link(db_path, {ids[0]: 2001})
    kind, text = _toasts(client.post(f"/tydzien/{week_id}/wyczysc"))[0]
    assert kind == "ok" and "wyczyszczony" in text and "poinformuj" in text
    assert _db_state(db_path, week_id)[:2] == (WeekStatus.COLLECTING, 0)


def test_clear_published_without_linked_asks_to_inform_in_person(demo, db_path):
    client, week_id, _ = published(demo, db_path)
    fake = FakeNotifier()
    client.app.state.notifier = fake
    kind, text = _toasts(client.post(f"/tydzien/{week_id}/wyczysc"))[0]
    assert kind == "ok" and "Nikt nie ma Telegrama" in text
    assert fake.withdrawn == []


def test_clear_published_notifies_linked_and_lists_unlinked(demo, db_path):
    client, week_id, ids = published(demo, db_path)
    _link(db_path, {ids[0]: 2001, ids[1]: 2002})
    fake = FakeNotifier()
    client.app.state.notifier = fake
    kind, text = _toasts(client.post(f"/tydzien/{week_id}/wyczysc"))[0]
    names = _names(db_path)
    assert fake.withdrawn == [(week_id, {ids[0]: 2001, ids[1]: 2002})]
    assert kind == "ok"
    assert "dostało 2 z 2" in text
    tail = text.split("bez Telegrama")[1]
    assert all(names[i] in tail for i in ids[2:])
    assert names[ids[0]] not in tail and names[ids[1]] not in tail
    assert _db_state(db_path, week_id)[0] is WeekStatus.COLLECTING


def test_clear_published_all_linked_has_no_unlinked_list(demo, db_path):
    client, week_id, ids = published(demo, db_path)
    _link(db_path, {i: 3000 + i for i in ids})
    client.app.state.notifier = FakeNotifier()
    kind, text = _toasts(client.post(f"/tydzien/{week_id}/wyczysc"))[0]
    assert kind == "ok" and f"{len(ids)} z {len(ids)}" in text and "bez Telegrama" not in text


def test_clear_published_partial_failure_shows_error(demo, db_path):
    client, week_id, ids = published(demo, db_path)
    _link(db_path, {ids[0]: 2001, ids[1]: 2002})
    client.app.state.notifier = FakeNotifier(fail={ids[1]: "zablokował(a) bota"})
    kind, text = _toasts(client.post(f"/tydzien/{week_id}/wyczysc"))[0]
    names = _names(db_path)
    assert kind == "err"
    assert "1 z 2" in text
    assert f"nie dotarło do: {names[ids[1]]} (zablokował(a) bota)" in text
    assert _db_state(db_path, week_id)[:2] == (WeekStatus.COLLECTING, 0)


def test_clear_published_notifier_error_still_clears(demo, db_path):
    client, week_id, ids = published(demo, db_path)
    _link(db_path, {ids[0]: 2001})
    client.app.state.notifier = FakeNotifier(error=TIMEOUT)
    kind, text = _toasts(client.post(f"/tydzien/{week_id}/wyczysc"))[0]
    assert kind == "err" and "wyczyszczony" in text and "przekroczono czas" in text
    assert _db_state(db_path, week_id)[:2] == (WeekStatus.COLLECTING, 0)


def test_clear_current_week_shows_error_and_keeps_schedule(demo, db_path):
    client, _, _ = demo
    conn = db.connect(db_path)
    current = db.get_week(conn, TODAY)
    conn.close()
    fake = FakeNotifier()
    client.app.state.notifier = fake
    kind, _ = _toasts(client.post(f"/tydzien/{current.id}/wyczysc"))[0]
    assert kind == "err"
    status_, assignments, _ = _db_state(db_path, current.id)
    assert status_ is WeekStatus.PUBLISHED and assignments > 0
    assert fake.withdrawn == []


def test_clear_draft_week_shows_error(demo, db_path):
    client, week_id, _ = demo
    assert _toasts(client.post(f"/tydzien/{week_id}/wyczysc"))[0][0] == "err"
    assert status(db_path, week_id) is WeekStatus.DRAFT


def test_clear_unknown_week_shows_error(client):
    assert _toasts(client.post("/tydzien/999/wyczysc"))[0][0] == "err"


def test_clear_button_for_generated_week(demo, db_path):
    client, week_id, _ = generated(demo, db_path)
    html = _week_html(client)
    form = _clear_form(html)
    assert f"/tydzien/{week_id}/wyczysc" in form and "data-confirm" in form
    assert "wycofany" not in form
    assert "Wyczyść grafik" in html


def test_clear_button_for_published_week_warns_about_withdrawal(demo, db_path):
    client, week_id, _ = published(demo, db_path)
    form = _clear_form(_week_html(client))
    assert f"/tydzien/{week_id}/wyczysc" in form
    assert "wycofany" in form


@pytest.mark.parametrize("step", ["draft", "collecting"])
def test_clear_button_hidden_without_schedule(demo, step):
    client, week_id, _ = demo
    if step == "collecting":
        client.post(f"/tydzien/{week_id}/start")
    assert "/wyczysc" not in _week_html(client)


def test_clear_button_hidden_for_current_week(demo):
    client, _, _ = demo
    assert "/wyczysc" not in _week_html(client, TODAY)


def test_manual_prefs_works_again_after_clear(demo, db_path):
    client, week_id, ids = generated(demo, db_path)
    client.post(f"/tydzien/{week_id}/wyczysc")
    r = client.post("/preferencje", data={"employee": str(ids[0])})
    assert ("ok", "Preferencje zapisane") in toasts(r.text)


# --- odłączanie Telegramu (/pracownicy/{id}/odlacz-telegram) ------------------------------


def _chat_ids(db_path) -> dict[int, int]:
    conn = db.connect(db_path)
    try:
        return db.telegram_chat_ids(conn)
    finally:
        conn.close()


def test_unlink_without_bot_unlinks(demo, db_path):
    client, _, ids = demo
    _link(db_path, {ids[0]: 2001, ids[1]: 2002})
    kind, text = _toasts(client.post(f"/pracownicy/{ids[0]}/odlacz-telegram"))[0]
    assert (kind, text) == ("ok", "Telegram odłączony")
    assert _chat_ids(db_path) == {ids[1]: 2002}


def test_unlink_with_bot_informs_the_account(demo, db_path):
    client, _, ids = demo
    _link(db_path, {ids[0]: 2001})
    fake = FakeNotifier()
    client.app.state.notifier = fake
    assert ("ok", "Telegram odłączony") in _toasts(client.post(f"/pracownicy/{ids[0]}/odlacz-telegram"))
    assert fake.unlinked == [2001]
    assert _chat_ids(db_path) == {}


def test_unlink_notifier_error_does_not_undo_unlink(demo, db_path):
    client, _, ids = demo
    _link(db_path, {ids[0]: 2001})
    client.app.state.notifier = FakeNotifier(error=RuntimeError("brak sieci"))
    kind, text = _toasts(client.post(f"/pracownicy/{ids[0]}/odlacz-telegram"))[0]
    assert kind == "ok" and "odłączony" in text and "nie wysłał" in text
    assert _chat_ids(db_path) == {}


def test_unlink_not_linked_employee_shows_error(demo, db_path):
    client, _, ids = demo
    fake = FakeNotifier()
    client.app.state.notifier = fake
    assert _toasts(client.post(f"/pracownicy/{ids[0]}/odlacz-telegram"))[0][0] == "err"
    assert fake.unlinked == []


def test_unlink_unknown_employee_shows_error(client):
    assert _toasts(client.post("/pracownicy/999/odlacz-telegram"))[0][0] == "err"


def test_unlink_button_only_for_linked(demo, db_path):
    client, _, ids = demo
    _link(db_path, {ids[0]: 2001})
    html = client.get("/pracownicy").text
    assert f"/pracownicy/{ids[0]}/odlacz-telegram" in html
    assert all(f"/pracownicy/{i}/odlacz-telegram" not in html for i in ids[1:])
    assert "Odłącz" in html


def test_unlink_button_disappears_after_unlink(demo, db_path):
    client, _, ids = demo
    _link(db_path, {ids[0]: 2001})
    client.post(f"/pracownicy/{ids[0]}/odlacz-telegram")
    assert "/odlacz-telegram" not in client.get("/pracownicy").text


# --- komunikaty przy błędzie notifiera (poprawki z recenzji) ---------------------------------


def test_resend_notifier_error_message_starts_with_resend_failed(demo, db_path):
    client, week_id, ids = published(demo, db_path)
    _link(db_path, {ids[0]: 2001})
    client.app.state.notifier = FakeNotifier(error=RuntimeError("brak sieci"))
    kind, text = _toasts(client.post(f"/tydzien/{week_id}/wyslij-ponownie"))[0]
    assert kind == "err"
    assert text.startswith("Ponowne wysłanie grafiku nie powiodło się")
    assert "brak sieci" in text


def test_publish_notifier_error_message_says_published_but_not_sent(demo, db_path):
    client, week_id, ids = generated(demo, db_path)
    _link(db_path, {ids[0]: 2001})
    client.app.state.notifier = FakeNotifier(error=RuntimeError("brak sieci"))
    kind, text = _toasts(client.post(f"/tydzien/{week_id}/rozeslij", data={"ack": "1"}))[0]
    assert kind == "err"
    assert text.startswith("Grafik opublikowany (wersja 1), ale wysyłka nie powiodła się")
    assert text.count("nie powiodła się") == 1 and "brak sieci" in text


# --- statystyki miesiąca (/statystyki) -------------------------------------------------


def test_stats_page_renders_on_empty_database(client):
    r = client.get("/statystyki")
    assert r.status_code == 200 and "Listopad 2026" in r.text


def test_stats_page_defaults_to_current_month(demo):
    client, _, _ = demo
    r = client.get("/statystyki")
    assert r.status_code == 200
    assert "Listopad 2026" in r.text  # TODAY = 2026-11-30
    assert "Godziny zespołu" in r.text  # demo ma rozesłane tygodnie w listopadzie


def test_stats_page_for_given_month(demo):
    client, _, _ = demo
    r = client.get("/statystyki?miesiac=2026-12")
    assert r.status_code == 200 and "Grudzień 2026" in r.text
    assert "miesiac=2026-11" in r.text and "miesiac=2027-01" in r.text


def test_stats_page_with_invalid_month_falls_back_to_current(demo):
    client, _, _ = demo
    for value in ("zle", "2026-13", "2026"):
        r = client.get(f"/statystyki?miesiac={value}")
        assert r.status_code == 200 and "Listopad 2026" in r.text


def test_navigation_has_stats_link(client):
    html = client.get("/tydzien").text
    assert '<a href="/statystyki"' in html and ">Statystyki</a>" in html


# --- grafik tygodnia: wypełniony limit i puste komórki ------------------------------------


def _schedule(db_path, week_id: int):
    conn = db.connect(db_path)
    try:
        return db.load_schedule(conn, week_id)
    finally:
        conn.close()


def _person_rows(html: str) -> dict[str, str]:
    """Nazwisko (tak jak w HTML) -> fragment wiersza grafiku tej osoby."""
    tbody = html.split('<table class="sched">')[1].split("<tbody>")[1].split("</tbody>")[0]
    out = {}
    for chunk in tbody.split("<tr>")[1:]:
        m = re.search(r'class="sched__person">([^<]*)<', chunk)
        if m:
            out[m.group(1)] = chunk
    return out


def test_week_bar_is_full_only_when_hours_reach_limit(demo, db_path):
    client, week_id, ids = generated(demo, db_path)
    schedule = _schedule(db_path, week_id)
    worked = [i for i in ids if schedule.hours_of(i) > 0]
    full_id, below_id = worked[0], worked[1]
    conn = db.connect(db_path)
    db.update_employee(conn, full_id, weekly_hours_limit=schedule.hours_of(full_id))
    db.update_employee(conn, below_id, weekly_hours_limit=schedule.hours_of(below_id) + 8)
    names = {e.id: e.name for e in db.list_employees(conn)}
    conn.close()

    rows = _person_rows(client.get("/tydzien").text)
    assert "bar--full" in rows[html_lib.escape(names[full_id])]
    assert "bar--full" not in rows[html_lib.escape(names[below_id])]


def test_week_bar_full_after_limit_change_through_panel(demo, db_path):
    client, week_id, ids = generated(demo, db_path)
    schedule = _schedule(db_path, week_id)
    eid = next(i for i in ids if schedule.hours_of(i) > 0)
    name = html_lib.escape(_names(db_path)[eid])
    client.post(f"/pracownicy/{eid}/limit", data={"limit": str(schedule.hours_of(eid))})
    assert "bar--full" in _person_rows(client.get("/tydzien").text)[name]


def test_empty_cells_in_editable_week_open_day_editor(demo, db_path):
    client, week_id, ids = generated(demo, db_path)
    schedule = _schedule(db_path, week_id)
    eid = ids[0]
    off_days = [d for d in range(7) if not any(s.day == d for s in schedule.slots_of(eid))]
    assert off_days
    html = client.get("/tydzien").text
    for d in off_days:
        assert f'hx-get="/tydzien/{week_id}/dzien/{d}?osoba={eid}"' in html


def _current_tab(html: str) -> str:
    m = re.search(r'shifttabs__tab--on"[^>]*>\s*([^\s<]+)', html)
    assert m, "brak aktywnej zakładki zmiany"
    return m.group(1)


def test_day_editor_shows_shift_tabs_and_focused_person(demo, db_path):
    client, week_id, ids = generated(demo, db_path)
    r = client.get(f"/tydzien/{week_id}/dzien/2?osoba={ids[0]}")
    assert r.status_code == 200
    assert "shifttabs" in r.text
    assert r.text.count("cand--focus") == 1


def test_day_editor_opens_morning_when_day_is_fully_staffed(demo, db_path):
    client, week_id, ids = generated(demo, db_path)
    schedule = _schedule(db_path, week_id)
    from grafik.domain import Shift, Slot
    day = next(d for d in range(7)
               if len(schedule.employees_on(Slot(d, Shift.MORNING))) == 2
               and len(schedule.employees_on(Slot(d, Shift.EVENING))) == 2)
    assert _current_tab(client.get(f"/tydzien/{week_id}/dzien/{day}").text) == "7–15"


def test_day_editor_opens_first_understaffed_shift(demo, db_path):
    client, week_id, ids = generated(demo, db_path)
    from grafik.domain import Shift, Slot
    evening = _schedule(db_path, week_id).employees_on(Slot(3, Shift.EVENING))
    client.post(f"/tydzien/{week_id}/zmiana/3/evening", data={"employee": [str(evening[0])]}, headers=HX)
    html = client.get(f"/tydzien/{week_id}/dzien/3?osoba={ids[0]}").text
    assert _current_tab(html) == "15–23"
    assert "1/2" in html


def test_day_editor_unknown_day_is_404(demo, db_path):
    client, week_id, _ = generated(demo, db_path)
    assert client.get(f"/tydzien/{week_id}/dzien/9").status_code == 404
    assert client.get(f"/tydzien/{week_id}/dzien/-1").status_code == 404
    assert client.get("/tydzien/9999/dzien/0").status_code == 404


def test_day_editor_without_osoba_has_no_focus(demo, db_path):
    client, week_id, _ = generated(demo, db_path)
    r = client.get(f"/tydzien/{week_id}/dzien/0?osoba=abc")
    assert r.status_code == 200 and "cand--focus" not in r.text


def test_past_published_week_has_no_empty_cell_buttons(demo):
    client, _, _ = demo
    html = client.get(f"/tydzien?od={(PLANNED - timedelta(days=14)).isoformat()}").text
    table = html.split('<table class="sched">')[1].split("</table>")[0]
    assert "/dzien/" not in table
    assert '<button type="button" class="sched__off"' not in table
    assert 'class="sched__off"' in table


@pytest.mark.parametrize("value", ["0001-01", "9999-12", "1999-12", "2101-01"])
def test_stats_page_with_out_of_range_year_falls_back_to_current(demo, value):
    client, _, _ = demo
    r = client.get(f"/statystyki?miesiac={value}")
    assert r.status_code == 200
    assert "Listopad 2026" in r.text


def test_stats_rows_sorted_by_hours_then_name():
    from grafik import stats
    from grafik.domain import Employee

    rows = [stats.EmployeeMonth(Employee(i, n), shifts=s) for i, n, s in
            [(1, "Zofia Testowa", 2), (2, "Adam Próbny", 2), (3, "Bogdan Wzorcowy", 5)]]
    ms = stats.MonthStats(2026, 11, rows, [], [])
    assert [r.employee.id for r in views.stats_rows(ms)] == [3, 2, 1]


def test_stats_page_marks_inactive_employee_who_worked(demo, db_path):
    client, _, _ = demo
    conn = db.connect(db_path)
    from grafik import cycle

    ms = cycle.month_overview(conn, 2026, 11)
    worker = next(r.employee for r in ms.rows if r.hours > 0)
    db.deactivate_employee(conn, worker.id)
    conn.close()
    tbody = client.get("/statystyki?miesiac=2026-11").text.split("<tbody>")[1].split("</tbody>")[0]
    row = next(c for c in tbody.split("<tr>") if html_lib.escape(worker.name) in c)
    assert "nieaktywny(a)" in row


def test_edit_routes_refuse_non_editable_week(demo):
    client, week_id, _ = demo  # tydzień planowany w stanie DRAFT
    assert client.get(f"/tydzien/{week_id}/dzien/0").status_code == 409
    assert client.get(f"/tydzien/{week_id}/zmiana/0/morning").status_code == 409


def test_edit_routes_refuse_past_published_week(demo, db_path):
    client, _, _ = demo
    conn = db.connect(db_path)
    past = db.get_week(conn, PLANNED - timedelta(days=14))
    conn.close()
    assert past.status is WeekStatus.PUBLISHED
    assert client.get(f"/tydzien/{past.id}/dzien/0").status_code == 409
    assert client.get(f"/tydzien/{past.id}/zmiana/0/evening").status_code == 409


def test_shift_tab_keeps_focused_person(demo, db_path):
    client, week_id, ids = generated(demo, db_path)
    html = client.get(f"/tydzien/{week_id}/zmiana/2/morning?osoba={ids[0]}").text
    assert f'hx-get="/tydzien/{week_id}/zmiana/2/evening?osoba={ids[0]}"' in html
    assert html.count("cand--focus") == 1


def test_week_bar_is_full_when_hours_exceed_limit(demo, db_path):
    client, week_id, ids = generated(demo, db_path)
    schedule = _schedule(db_path, week_id)
    eid = next(i for i in ids if schedule.hours_of(i) > 8)
    conn = db.connect(db_path)
    db.update_employee(conn, eid, weekly_hours_limit=schedule.hours_of(eid) - 8)
    name = html_lib.escape(db.get_employee(conn, eid).name)
    conn.close()
    assert "bar--full" in _person_rows(client.get("/tydzien").text)[name]


def test_stats_table_shows_pay_formatted_with_pln(demo):
    client, _, _ = demo
    html = client.get("/statystyki?miesiac=2026-11").text
    tbody = html.split('<table class="table">')[1].split("<tbody>")[1].split("</tbody>")[0]
    assert "Wynagrodzenie" in html and "Razem" in html
    assert re.search(r"\d[\d\u00a0]*\u00a0zł", tbody), "brak kwoty w formacie pln()"


def test_pln_formats_thousands_with_nonbreaking_space():

    assert views.pln(1280) == "1 280 zł"
    assert views.pln(0) == "0 zł"


def test_stats_page_pay_matches_month_overview(demo, db_path):
    from grafik import cycle

    client, _, _ = demo
    conn = db.connect(db_path)
    ms = cycle.month_overview(conn, 2026, 11)
    conn.close()
    assert ms.total_pay > 0
    tfoot = client.get("/statystyki?miesiac=2026-11").text.split("<tfoot>")[1].split("</tfoot>")[0]
    assert views.pln(ms.total_pay) in tfoot
    assert f"{ms.total_hours} h" in tfoot


# --- regresja: układ strony tygodnia (.split) -----------------------------------------------


def test_collecting_week_renders_split_layout(demo):
    client, week_id, _ = demo
    client.post(f"/tydzien/{week_id}/start")
    html = client.get("/tydzien").text
    assert '<div class="split">' in html


def test_css_defines_split_selector_exactly_once():
    from pathlib import Path

    import grafik.web

    css = (Path(grafik.web.__file__).parent / "static" / "app.css").read_text(encoding="utf-8")
    assert len(re.findall(r"(?:^|[\s,}])\.split\s*[{,]", css)) == 1


# --- stawka w statystykach ---------------------------------------------------------------


def test_stats_page_has_rate_input_per_employee(demo):
    client, _, ids = demo
    html = client.get("/statystyki?miesiac=2026-11").text
    assert f'action="/statystyki/{ids[0]}/stawka"' in html
    assert 'name="rate"' in html


def test_stats_rate_update_changes_pay_and_keeps_month(demo, db_path):
    client, _, ids = demo
    r = client.post(f"/statystyki/{ids[0]}/stawka", data={"rate": "45", "miesiac": "2026-10"},
                    follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"].startswith("/statystyki?miesiac=2026-10&ok=")
    conn = db.connect(db_path)
    try:
        assert db.get_employee(conn, ids[0]).hourly_rate == 45
    finally:
        conn.close()


@pytest.mark.parametrize("rate", ["-1", "1001", "abc", "32.5", ""])
def test_stats_rate_out_of_range_rejected(demo, db_path, rate):
    client, _, ids = demo
    r = client.post(f"/statystyki/{ids[0]}/stawka", data={"rate": rate, "miesiac": "2026-11"})
    assert any(kind == "err" for kind, _ in toasts(r.text))
    conn = db.connect(db_path)
    try:
        assert db.get_employee(conn, ids[0]).hourly_rate == HOURLY_RATE_PLN
    finally:
        conn.close()


def test_stats_rate_for_unknown_employee(demo):
    client, _, _ = demo
    r = client.post("/statystyki/9999/stawka", data={"rate": "40"})
    assert ("err", "Nie ma takiego pracownika") in toasts(r.text)


def test_navigation_has_manual_prefs_link(client):
    html = client.get("/tydzien").text
    assert '<a href="/preferencje"' in html and ">Preferencje ręczne</a>" in html
    assert "Symulator" not in html


def test_stats_page_shows_pay_with_new_rate(demo, db_path):
    from grafik import cycle

    client, _, _ = demo
    conn = db.connect(db_path)
    try:
        worker = next(r for r in cycle.month_overview(conn, 2026, 11).rows if r.hours > 0)
    finally:
        conn.close()
    client.post(f"/statystyki/{worker.employee.id}/stawka", data={"rate": "45", "miesiac": "2026-11"})
    tbody = client.get("/statystyki?miesiac=2026-11").text.split("<tbody>")[1].split("</tbody>")[0]
    row = next(c for c in tbody.split("<tr>") if html_lib.escape(worker.employee.name) in c)
    assert views.pln(worker.hours * 45) in row
    assert 'value="45"' in row


def test_stats_rate_can_be_changed_for_inactive_employee(demo, db_path):
    client, _, ids = demo
    conn = db.connect(db_path)
    db.deactivate_employee(conn, ids[0])
    conn.close()
    r = client.post(f"/statystyki/{ids[0]}/stawka", data={"rate": "40"})
    assert ("ok", "Zapisano stawkę") in toasts(r.text)


def test_employee_limit_non_numeric_shows_error_toast(demo):
    client, _, ids = demo
    r = client.post(f"/pracownicy/{ids[0]}/limit", data={"limit": "abc"})
    assert r.status_code == 200
    assert ("err", "Limit godzin musi mieścić się w 0–168") in toasts(r.text)


def test_old_simulator_url_redirects_to_manual_prefs(client):
    r = client.get("/symulator?osoba=3", follow_redirects=False)
    assert r.status_code == 308
    assert r.headers["location"] == "/preferencje?osoba=3"
