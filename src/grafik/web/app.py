"""Panel menadżerki (FastAPI + Jinja2 + HTMX). Trasy są cienkie: logika procesu jest w cycle.py."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from grafik import cycle, db
from grafik.config import Settings
from grafik.domain import (
    ALL_SLOTS,
    MAX_HOURLY_RATE_PLN,
    NOTE_MAX_CHARS,
    STAFF_PER_SHIFT,
    Availability,
    Preferences,
    Shift,
    Slot,
    WeekStatus,
    upcoming_week_start,
)
from grafik.render import download_image, telegram_image
from grafik.web import views

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Bot Telegram startuje razem z panelem (ta sama pętla), jeśli jest token."""
    runner = None
    if app.state.settings.telegram_enabled:
        from grafik.bot import start_bot

        runner = await start_bot(app.state.settings)
        if runner is not None:
            app.state.notifier = runner.notifier
    try:
        yield
    finally:
        if runner is not None:
            app.state.notifier = None
            await runner.stop()


def create_app(settings: Settings) -> FastAPI:
    app = FastAPI(title="Grafik", docs_url=None, redoc_url=None, openapi_url=None, lifespan=_lifespan)
    app.state.settings = settings
    # TelegramNotifier, gdy bot działa; None = tryb bez Telegrama, preferencje ręczne (bez tokenu albo bot nie wystartował)
    app.state.notifier = None
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    @app.middleware("http")
    async def reject_cross_site_posts(request: Request, call_next):
        """Ochrona przed CSRF: zmiany stanu tylko z samego panelu.

        Bez tego dowolna strona otwarta w tej samej przeglądarce mogłaby wysłać formularz
        (np. opublikować grafik). Przeglądarki dodają Sec-Fetch-Site / Origin do POST-ów.
        """
        if request.method not in ("GET", "HEAD", "OPTIONS") and not _same_origin(request):
            return PlainTextResponse("Odrzucono żądanie spoza panelu.", status_code=403)
        return await call_next(request)

    _routes(app)
    return app


def _same_origin(request: Request) -> bool:
    site = request.headers.get("sec-fetch-site")
    if site is not None:
        return site in ("same-origin", "none")
    origin = request.headers.get("origin")
    if origin is not None:
        host = request.headers.get("host", "")
        return origin.split("://", 1)[-1] == host
    return True  # brak obu nagłówków: nie przeglądarka (np. curl, testy) – nie da się tak zrobić CSRF


# --- pomocnicze ------------------------------------------------------------------


def get_conn(request: Request) -> Iterator[sqlite3.Connection]:
    conn = db.connect(request.app.state.settings.database_path, check_same_thread=False)
    try:
        yield conn
    finally:
        conn.close()


Conn = Depends(get_conn)


def _render(request: Request, name: str, **ctx) -> HTMLResponse:
    ctx.setdefault("ok", request.query_params.get("ok"))
    ctx.setdefault("err", request.query_params.get("err"))
    return templates.TemplateResponse(request, name, {"telegram": _notifier(request) is not None, **ctx})


def _back(url: str, ok: str | None = None, err: str | None = None, htmx: bool = False) -> Response:
    """Po akcji wracamy na stronę z komunikatem (PRG). Dla HTMX: przeładowanie przez HX-Redirect."""
    params = {k: v for k, v in (("ok", ok), ("err", err)) if v}
    sep = "&" if "?" in url else "?"
    target = url + (sep + urlencode(params) if params else "")
    if htmx:
        return Response(status_code=204, headers={"HX-Redirect": target})
    return RedirectResponse(target, status_code=303)


def _notifier(request: Request):
    return request.app.state.notifier


def _delivery(report, names: dict[int, str]) -> str:
    """'nie dotarło do: Ola (zablokował(a) bota), …' albo pusty napis."""
    if not report.failed:
        return ""
    return "nie dotarło do: " + ", ".join(f"{names.get(eid, eid)} ({why})" for eid, why in report.failed.items())


def _week_url(week: db.Week) -> str:
    return f"/tydzien?od={week.week_start.isoformat()}"


def _week_or_404(conn: sqlite3.Connection, week_id: int) -> db.Week:
    try:
        return db.get_week_by_id(conn, week_id)
    except KeyError:
        return None  # type: ignore[return-value]


def _slot(day: int, shift: str) -> Slot | None:
    try:
        return Slot(day, Shift[shift.upper()])
    except (KeyError, ValueError):
        return None


def _is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


def _int(value: object) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _names(conn: sqlite3.Connection) -> dict[int, str]:
    return {e.id: e.name for e in db.list_employees(conn, active_only=False)}


# --- trasy -----------------------------------------------------------------------


def _routes(app: FastAPI) -> None:  # noqa: C901 - lista tras czyta się najlepiej w jednym miejscu
    @app.get("/")
    def home() -> Response:
        return RedirectResponse("/tydzien", status_code=303)

    # ---- tydzień ----

    @app.get("/tydzien", response_class=HTMLResponse)
    def week_page(request: Request, od: str | None = None, conn: sqlite3.Connection = Conn) -> Response:
        planned = upcoming_week_start(db._today())
        try:
            start = date.fromisoformat(od) if od else None
        except ValueError:
            start = None
        if start is None:
            start = cycle.working_week(conn).week_start
        start -= timedelta(days=start.weekday())
        week = db.get_week(conn, start)
        if week is None and start == planned:
            week = cycle.planned_week(conn)
        prev_start, next_start = start - timedelta(days=7), start + timedelta(days=7)
        ctx = {
            "nav": "week",
            "start": start,
            "label": views.week_label(start),
            "days": views.day_headers(start),
            "prev": prev_start.isoformat() if db.get_week(conn, prev_start) else None,
            "next": next_start.isoformat() if start < planned or db.get_week(conn, next_start) else None,
            "week": week,
            "can_plan_next": week is not None and cycle.can_plan_next(conn, week),
            "next_label": views.week_label(next_start),
        }
        if week is None:
            return _render(request, "week.html", **ctx)
        ov = cycle.week_overview(conn, week.id)
        names = _names(conn)
        ctx.update(
            ov=ov,
            steps=views.stepper(week.status),
            sched=views.schedule_view(ov, names),
            past=start + timedelta(days=7) <= db._today(),
            linked=set(db.telegram_chat_ids(conn)),
            names=names,
        )
        return _render(request, "week.html", **ctx)

    @app.post("/tydzien/{week_id}/start")
    def start_collecting(request: Request, week_id: int, conn: sqlite3.Connection = Conn) -> Response:
        week = _week_or_404(conn, week_id)
        if week is None:
            return _back("/tydzien", err="Nie ma takiego tygodnia")
        try:
            recipients = cycle.start_collecting(conn, week_id)
        except cycle.CycleError as exc:
            return _back(_week_url(week), err=str(exc))
        notifier = _notifier(request)
        if notifier is None or not recipients:
            return _back(_week_url(week), ok="Zbieranie rozpoczęte – preferencje można wpisać w zakładce Preferencje ręczne")
        return _send_grids(notifier, conn, week, recipients, "Zbieranie rozpoczęte")

    def _send_grids(notifier, conn: sqlite3.Connection, week: db.Week, recipients: dict[int, int],
                    what: str, reminder: bool = False) -> Response:
        try:
            report = notifier.send_grids(week.id, recipients, reminder=reminder)
        except Exception as exc:  # noqa: BLE001 - stan tygodnia już zapisany; wysyłkę można powtórzyć
            return _back(_week_url(week), err=f"{what}, ale wysyłka siatki przez Telegram nie powiodła się: {exc}")
        msg = f"{what} – siatkę wysłano do {len(report.sent)} z {len(recipients)} os. przez Telegram"
        if report.failed:
            return _back(_week_url(week), err=f"{msg}; {_delivery(report, _names(conn))}")
        return _back(_week_url(week), ok=msg)

    @app.post("/tydzien/{week_id}/przypomnij")
    def remind(request: Request, week_id: int, conn: sqlite3.Connection = Conn) -> Response:
        week = _week_or_404(conn, week_id)
        if week is None:
            return _back("/tydzien", err="Nie ma takiego tygodnia")
        notifier = _notifier(request)
        if notifier is None:
            return _back(_week_url(week), err="Bot Telegram nie działa – przypomnienie nie zostało wysłane")
        try:
            recipients = cycle.reminder_recipients(conn, week_id)
        except cycle.CycleError as exc:
            return _back(_week_url(week), err=str(exc))
        if not recipients:
            return _back(_week_url(week), ok="Nie ma komu przypominać – wszyscy z Telegramem już odpowiedzieli")
        return _send_grids(notifier, conn, week, recipients, "Przypomnienie", reminder=True)

    @app.post("/tydzien/{week_id}/kolejny")
    def plan_next(week_id: int, conn: sqlite3.Connection = Conn) -> Response:
        week = _week_or_404(conn, week_id)
        if week is None:
            return _back("/tydzien", err="Nie ma takiego tygodnia")
        try:
            nxt = cycle.plan_next_week(conn, week_id)
        except cycle.CycleError as exc:
            return _back(_week_url(week), err=str(exc))
        return _back(_week_url(nxt), ok=f"Utworzono tydzień {views.week_label(nxt.week_start)}")

    @app.post("/tydzien/{week_id}/zamknij")
    def close_and_generate(request: Request, week_id: int, conn: sqlite3.Connection = Conn) -> Response:
        week = _week_or_404(conn, week_id)
        if week is None:
            return _back("/tydzien", err="Nie ma takiego tygodnia")
        try:
            out = cycle.close_and_generate(conn, week_id, request.app.state.settings)
        except cycle.CycleError as exc:
            return _back(_week_url(week), err=str(exc))
        return _back(_week_url(week), ok=out.message) if out.generated else _back(_week_url(week), err=out.message)

    @app.post("/tydzien/{week_id}/uloz-ponownie")
    def regenerate(request: Request, week_id: int, conn: sqlite3.Connection = Conn) -> Response:
        week = _week_or_404(conn, week_id)
        if week is None:
            return _back("/tydzien", err="Nie ma takiego tygodnia")
        try:
            out = cycle.regenerate(conn, week_id, request.app.state.settings, confirm=True)
        except cycle.CycleError as exc:
            return _back(_week_url(week), err=str(exc))
        return _back(_week_url(week), ok="Grafik ułożony od nowa" if out.generated else None,
                     err=None if out.generated else out.message)

    # ---- edycja zmiany (panel boczny) ----

    def _edit_drawer(request: Request, conn: sqlite3.Connection, week: db.Week, slot: Slot,
                     focus: int | None = None) -> Response:
        schedule = db.load_schedule(conn, week.id)
        employees = db.list_employees(conn)
        nxt = db.get_week(conn, week.week_start + timedelta(days=7))
        next_monday = (frozenset(db.load_schedule(conn, nxt.id).employees_on(Slot(0, Shift.MORNING)))
                       if nxt else frozenset())
        people = views.candidates(employees, db.load_preferences(conn, week.id), schedule,
                                  db.build_history(conn, week.week_start), slot, next_monday)
        active = {e.id for e in employees}
        tabs = [{"slot": s, "label": views.SHIFT_LABEL[s.shift], "current": s == slot,
                 "count": len([i for i in schedule.employees_on(s) if i in active])}
                for s in (Slot(slot.day, Shift.MORNING), Slot(slot.day, Shift.EVENING))]
        return _render(request, "_edit_shift.html", week=week, slot=slot, people=people, tabs=tabs, focus=focus,
                       staff=STAFF_PER_SHIFT,
                       title=views.slot_title(week.week_start, slot), shift_label=views.SHIFT_LABEL[slot.shift],
                       reason=schedule.empty_reasons.get(slot, ""),
                       sunday_evening=slot == Slot(6, Shift.EVENING))

    @app.get("/tydzien/{week_id}/zmiana/{day}/{shift}", response_class=HTMLResponse)
    def edit_form(request: Request, week_id: int, day: int, shift: str, osoba: str | None = None,
                  conn: sqlite3.Connection = Conn) -> Response:
        week, slot = _week_or_404(conn, week_id), _slot(day, shift)
        if week is None or slot is None:
            return HTMLResponse("", status_code=404)
        if cycle.EDIT not in cycle.available_actions(week):
            return HTMLResponse("", status_code=409)
        return _edit_drawer(request, conn, week, slot, _int(osoba))

    @app.get("/tydzien/{week_id}/dzien/{day}", response_class=HTMLResponse)
    def edit_day(request: Request, week_id: int, day: int, osoba: str | None = None,
                 conn: sqlite3.Connection = Conn) -> Response:
        """Edycja dnia (klik w pustą komórkę): otwiera pierwszą niepełną zmianę tego dnia, inaczej 7–15."""
        week = _week_or_404(conn, week_id)
        if week is None or not 0 <= day <= 6:
            return HTMLResponse("", status_code=404)
        if cycle.EDIT not in cycle.available_actions(week):
            return HTMLResponse("", status_code=409)
        schedule = db.load_schedule(conn, week_id)
        active = {e.id for e in db.list_employees(conn)}
        shifts = (Slot(day, Shift.MORNING), Slot(day, Shift.EVENING))
        slot = next((s for s in shifts if len([i for i in schedule.employees_on(s) if i in active]) < STAFF_PER_SHIFT),
                    shifts[0])
        return _edit_drawer(request, conn, week, slot, _int(osoba))

    @app.post("/tydzien/{week_id}/zmiana/{day}/{shift}")
    def edit_save(request: Request, week_id: int, day: int, shift: str,
                  employee: list[str] = Form(default=[]), reason: str = Form(default=""),
                  conn: sqlite3.Connection = Conn) -> Response:
        week, slot = _week_or_404(conn, week_id), _slot(day, shift)
        if week is None or slot is None:
            return _back("/tydzien", err="Nie ma takiej zmiany", htmx=_is_htmx(request))
        ids = [_int(v) for v in employee]
        if any(i is None or not db.is_active(conn, i) for i in ids):
            return _back(_week_url(week), err="Nieznany lub nieaktywny pracownik", htmx=_is_htmx(request))
        try:
            violations = cycle.edit_slot(conn, week_id, slot, ids, reason=reason.strip()[:200] or None)
        except cycle.CycleError as exc:
            return _back(_week_url(week), err=str(exc), htmx=_is_htmx(request))
        nxt = [v for v in violations if v.message.startswith("Następny tydzień")]
        ok = "Zapisano zmianę" + (f" · uwaga: {nxt[0].message}" if nxt else "")
        return _back(_week_url(week), ok=ok, htmx=_is_htmx(request))

    # ---- obrazek grafiku ----

    @app.get("/tydzien/{week_id}/obrazek.png")
    def schedule_image(week_id: int, dla: str | None = None, pobierz: str | None = None,
                       conn: sqlite3.Connection = Conn) -> Response:
        week = _week_or_404(conn, week_id)
        if week is None or not db.has_schedule(conn, week_id):
            return Response(status_code=404)
        employees, schedule = db.list_employees(conn), db.load_schedule(conn, week_id)
        headers = {"Cache-Control": "no-store"}
        if pobierz in ("1", "true"):
            # cały grafik z godzinami, wyższa rozdzielczość – do pobrania na komputer
            png = download_image(week.week_start, employees, schedule, **cycle.image_version(week))
            headers["Content-Disposition"] = f'attachment; filename="grafik-{week.week_start.isoformat()}.png"'
        else:
            # to, co dostaje pracownik na Telegramie (opcjonalnie z jego wyróżnionym wierszem)
            png = telegram_image(week.week_start, employees, schedule, **cycle.image_version(week), highlight=_int(dla))
        return Response(png, media_type="image/png", headers=headers)

    # ---- rozesłanie (okno) ----

    def _publish_ctx(conn: sqlite3.Connection, week: db.Week) -> dict:
        ov = cycle.week_overview(conn, week.id)
        linked = db.telegram_chat_ids(conn)
        return {
            "week": week,
            "label": views.week_label(week.week_start),
            "days": views.day_headers(week.week_start),
            "sched": views.schedule_view(ov, _names(conn)),
            "recipients": len(linked),
            "unlinked": [e.name for e in ov.employees if e.id not in linked],
            "names": {e.id: e.name for e in ov.employees},
        }

    @app.get("/tydzien/{week_id}/rozeslij", response_class=HTMLResponse)
    def publish_form(request: Request, week_id: int, conn: sqlite3.Connection = Conn) -> Response:
        week = _week_or_404(conn, week_id)
        if week is None:
            return HTMLResponse("", status_code=404)
        return _render(request, "_publish.html", **_publish_ctx(conn, week))

    @app.post("/tydzien/{week_id}/rozeslij")
    def publish(request: Request, week_id: int, ack: str | None = Form(default=None),
                conn: sqlite3.Connection = Conn) -> Response:
        week = _week_or_404(conn, week_id)
        if week is None:
            return _back("/tydzien", err="Nie ma takiego tygodnia", htmx=_is_htmx(request))
        try:
            out = cycle.publish(conn, week_id, acknowledge_violations=bool(ack))
        except cycle.CycleError as exc:
            return _back(_week_url(week), err=str(exc), htmx=_is_htmx(request))
        if not out.published:
            return _render(request, "_publish.html", **_publish_ctx(conn, db.get_week_by_id(conn, week_id)),
                           need_ack=True)
        what = "Poprawiony grafik" if out.is_correction else "Grafik"
        htmx = _is_htmx(request)
        notifier = _notifier(request)
        if notifier is None:
            return _back(_week_url(week), ok=f"{what} oznaczony jako rozesłany (bez wysyłki przez Telegram) · "
                                            f"wersja {out.version}", htmx=htmx)
        return _send_schedule(notifier, conn, week, out.recipients, out.version,
                              f"{what} opublikowany (wersja {out.version}), ale wysyłka nie powiodła się",
                              f"{what} rozesłany", f" · wersja {out.version}", htmx)

    def _send_schedule(notifier, conn: sqlite3.Connection, week: db.Week, recipients: dict[int, int],
                       version: int, failed_msg: str, done_what: str, suffix: str = "",
                       htmx: bool = False) -> Response:
        try:
            report = notifier.send_schedule(week.id, recipients, version)
        except Exception as exc:  # noqa: BLE001 - publikacja już zapisana; wysyłkę można powtórzyć
            return _back(_week_url(week), err=f"{failed_msg}: {exc}", htmx=htmx)
        msg = f"{done_what} do {len(report.sent)} z {len(recipients)} os. przez Telegram{suffix}"
        unlinked = [e.name for e in db.list_employees(conn) if e.id not in recipients]
        if unlinked:
            msg += f" · bez Telegrama (przekaż osobiście): {', '.join(unlinked)}"
        if report.failed:
            return _back(_week_url(week), err=f"{msg}; {_delivery(report, _names(conn))}", htmx=htmx)
        return _back(_week_url(week), ok=msg, htmx=htmx)

    @app.post("/tydzien/{week_id}/wyslij-ponownie")
    def resend(request: Request, week_id: int, conn: sqlite3.Connection = Conn) -> Response:
        week = _week_or_404(conn, week_id)
        if week is None:
            return _back("/tydzien", err="Nie ma takiego tygodnia")
        notifier = _notifier(request)
        if notifier is None:
            return _back(_week_url(week), err="Bot Telegram nie działa – grafik nie został wysłany")
        try:
            recipients = cycle.resend_recipients(conn, week_id)
        except cycle.CycleError as exc:
            return _back(_week_url(week), err=str(exc))
        if not recipients:
            return _back(_week_url(week), err="Nikt nie ma powiązanego konta Telegram")
        return _send_schedule(notifier, conn, week, recipients, week.published_version,
                              "Ponowne wysłanie grafiku nie powiodło się", "Grafik wysłany ponownie", f" · wersja {week.published_version}")

    @app.post("/tydzien/{week_id}/wyczysc")
    def clear(request: Request, week_id: int, conn: sqlite3.Connection = Conn) -> Response:
        week = _week_or_404(conn, week_id)
        if week is None:
            return _back("/tydzien", err="Nie ma takiego tygodnia")
        try:
            out = cycle.clear_schedule(conn, week_id)
        except cycle.CycleError as exc:
            return _back(_week_url(week), err=str(exc))
        msg = "Grafik wyczyszczony – preferencje zostały, tydzień wrócił do zbierania"
        notifier = _notifier(request)
        if not out.was_published:
            return _back(_week_url(week), ok=msg)
        if notifier is None:
            return _back(_week_url(week), ok=f"{msg}. Grafik był rozesłany – poinformuj pracowników, że nie obowiązuje")
        if not out.recipients:
            return _back(_week_url(week), ok=f"{msg}. Nikt nie ma Telegrama – poinformuj pracowników osobiście")
        try:
            report = notifier.schedule_withdrawn(week_id, out.recipients)
        except Exception as exc:  # noqa: BLE001 - grafik już wyczyszczony
            return _back(_week_url(week), err=f"{msg}, ale informacja o wycofaniu nie została wysłana: {exc}")
        info = f"{msg}. Informację o wycofaniu dostało {len(report.sent)} z {len(out.recipients)} os."
        unlinked = [e.name for e in db.list_employees(conn) if e.id not in out.recipients]
        if unlinked:
            info += f" · bez Telegrama (poinformuj osobiście): {', '.join(unlinked)}"
        if report.failed:
            return _back(_week_url(week), err=f"{info}; {_delivery(report, _names(conn))}")
        return _back(_week_url(week), ok=info)

    # ---- statystyki ----

    @app.get("/statystyki", response_class=HTMLResponse)
    def stats_page(request: Request, miesiac: str | None = None, conn: sqlite3.Connection = Conn) -> Response:
        year, month = views.parse_month(miesiac, db._today())
        ms = cycle.month_overview(conn, year, month)
        return _render(request, "stats.html", nav="stats", ms=ms, rows=views.stats_rows(ms),
                       label=views.month_label(year, month),
                       prev=views.shift_month(year, month, -1), next=views.shift_month(year, month, 1),
                       week_range=views.week_range, pln=views.pln, miesiac=f"{year:04d}-{month:02d}",
                       max_rate=MAX_HOURLY_RATE_PLN)

    @app.post("/statystyki/{employee_id}/stawka")
    def employee_rate(employee_id: int, rate: str = Form(""), miesiac: str = Form(""),
                      conn: sqlite3.Connection = Conn) -> Response:
        """Stawkę można zmienić też osobie nieaktywnej: jej wiersz bywa w statystykach."""
        year, month = views.parse_month(miesiac, db._today())
        back = f"/statystyki?miesiac={year:04d}-{month:02d}"
        if db.get_employee(conn, employee_id) is None:
            return _back(back, err="Nie ma takiego pracownika")
        value = _int(rate)
        if value is None or not 0 <= value <= MAX_HOURLY_RATE_PLN:
            return _back(back, err=f"Stawka musi być liczbą całkowitą 0–{MAX_HOURLY_RATE_PLN} zł/h")
        db.update_employee(conn, employee_id, hourly_rate=value)
        return _back(back, ok="Zapisano stawkę")

    # ---- preferencje ręczne (bez Telegrama) ----

    @app.get("/symulator")
    def old_simulator_url(request: Request) -> Response:
        """Dawny adres zakładki – stare zakładki w przeglądarce nadal działają."""
        query = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse(f"/preferencje{query}", status_code=308)

    @app.get("/preferencje", response_class=HTMLResponse)
    def manual_prefs(request: Request, osoba: str | None = None, conn: sqlite3.Connection = Conn) -> Response:
        week = cycle.working_week(conn)
        employees = db.list_employees(conn)
        prefs = db.load_preferences(conn, week.id)
        open_ids = [e.id for e in employees if e.id not in prefs]
        wanted = _int(osoba)
        selected = wanted if wanted in open_ids else (open_ids[0] if open_ids else None)
        return _render(
            request, "manual_prefs.html", nav="prefs", week=week, label=views.week_label(week.week_start),
            days=views.day_headers(week.week_start), employees=employees, sent=set(prefs), selected=selected,
            selected_name=next((e.name for e in employees if e.id == selected), None),
            collecting=week.status is WeekStatus.COLLECTING,
            shifts=[(Shift.MORNING, "7–15"), (Shift.EVENING, "15–23")],
            prefs=[("CAN", "mogę"), ("PREFER_NOT", "wolę nie"), ("CANNOT", "nie mogę")], note_max=NOTE_MAX_CHARS,
        )

    @app.post("/preferencje")
    async def manual_prefs_submit(request: Request, conn: sqlite3.Connection = Conn) -> Response:
        form = await request.form()
        week = await run_in_threadpool(cycle.working_week, conn)
        employee_id = _int(form.get("employee"))
        if employee_id is None:
            return _back("/preferencje", err="Wybierz pracownika")
        grid = {}
        for slot in ALL_SLOTS:
            value = str(form.get(f"c_{slot.day}_{slot.shift.name}", "CAN"))
            grid[slot] = Availability[value] if value in Availability.__members__ else Availability.CAN
        prefs = Preferences(employee_id, grid=grid, note=str(form.get("note", "")).strip()[:NOTE_MAX_CHARS])
        try:
            # w puli wątków: ostatnia odpowiedź uruchamia solver, który nie może blokować serwera
            out = await run_in_threadpool(cycle.submit_preferences, conn, week.id, prefs, request.app.state.settings)
        except cycle.CycleError as exc:
            return _back(f"/preferencje?osoba={employee_id}", err=str(exc))
        if out.auto_generate is not None:
            if out.auto_generate.generated:
                return _back(_week_url(week), ok="Wszyscy odpowiedzieli – grafik ułożył się automatycznie")
            return _back(_week_url(week), err=f"Wszyscy odpowiedzieli, ale: {out.auto_generate.message}")
        return _back("/preferencje", ok="Preferencje zapisane")

    # ---- pracownicy ----

    @app.get("/pracownicy", response_class=HTMLResponse)
    def employees_page(request: Request, conn: sqlite3.Connection = Conn) -> Response:
        employees = db.list_employees(conn)
        names = {e.id: e.name for e in db.list_employees(conn, active_only=False)}
        return _render(request, "employees.html", nav="emp", employees=employees,
                       usernames=db.telegram_usernames(conn), requests=db.pending_link_requests(conn), names=names,
                       pending_ids={r.employee_id for r in db.pending_link_requests(conn)})

    @app.post("/pracownicy")
    def employee_add(name: str = Form(...), limit: int = Form(40), conn: sqlite3.Connection = Conn) -> Response:
        name = " ".join(name.split())
        if not name:
            return _back("/pracownicy", err="Podaj imię i nazwisko")
        if not 0 <= limit <= 168:
            return _back("/pracownicy", err="Limit godzin musi mieścić się w 0–168")
        try:
            db.add_employee(conn, name, limit)
        except ValueError as exc:
            return _back("/pracownicy", err=str(exc))
        return _back("/pracownicy", ok=f"Dodano: {name}")

    @app.post("/pracownicy/{employee_id}/limit")
    def employee_limit(employee_id: int, limit: str = Form(""), conn: sqlite3.Connection = Conn) -> Response:
        if not db.is_active(conn, employee_id):
            return _back("/pracownicy", err="Nie ma takiego aktywnego pracownika")
        value = _int(limit)
        if value is None or not 0 <= value <= 168:
            return _back("/pracownicy", err="Limit godzin musi mieścić się w 0–168")
        db.update_employee(conn, employee_id, weekly_hours_limit=value)
        return _back("/pracownicy", ok="Zapisano limit")

    @app.post("/pracownicy/{employee_id}/odlacz-telegram")
    def employee_unlink(request: Request, employee_id: int, conn: sqlite3.Connection = Conn) -> Response:
        try:
            chat = cycle.unlink_telegram(conn, employee_id)
        except cycle.CycleError as exc:
            return _back("/pracownicy", err=str(exc))
        notifier = _notifier(request)
        if notifier is not None:
            try:
                notifier.account_unlinked(chat)
            except Exception:  # noqa: BLE001 - konto i tak odłączone; informacja jest tylko uprzejmością
                return _back("/pracownicy", ok="Telegram odłączony (bot nie wysłał tej osobie informacji)")
        return _back("/pracownicy", ok="Telegram odłączony")

    @app.post("/pracownicy/{employee_id}/dezaktywuj")
    def employee_deactivate(employee_id: int, conn: sqlite3.Connection = Conn) -> Response:
        if not db.is_active(conn, employee_id):
            return _back("/pracownicy", err="Nie ma takiego aktywnego pracownika")
        db.deactivate_employee(conn, employee_id)
        return _back("/pracownicy", ok="Pracownik dezaktywowany (zostaje w historii)")

    @app.post("/powiazania/{request_id}/potwierdz")
    def link_confirm(request: Request, request_id: int, conn: sqlite3.Connection = Conn) -> Response:
        try:
            employee_id = db.confirm_link(conn, request_id)
        except KeyError:
            return _back("/pracownicy", err="Nie ma takiej prośby o powiązanie")
        except ValueError:
            return _back("/pracownicy", err="Tę prośbę już rozpatrzono")
        notifier = _notifier(request)
        if notifier is not None:
            try:
                grid = notifier.account_linked(employee_id)
            except Exception as exc:  # noqa: BLE001 - powiązanie zapisane; pracownik może wysłać /start
                return _back("/pracownicy", err=f"Konto powiązane, ale bot nie wysłał powitania: {exc}")
            if grid is not None and grid.failed:
                why = next(iter(grid.failed.values()))
                return _back("/pracownicy", err=f"Konto powiązane, ale siatka preferencji nie dotarła ({why}) – "
                                                "pracownik może wysłać /start")
        return _back("/pracownicy", ok="Konto Telegram powiązane")

    @app.post("/powiazania/{request_id}/odrzuc")
    def link_reject(request_id: int, conn: sqlite3.Connection = Conn) -> Response:
        if not db.reject_link(conn, request_id):
            return _back("/pracownicy", err="Nie ma takiej oczekującej prośby")
        return _back("/pracownicy", ok="Prośba odrzucona")
