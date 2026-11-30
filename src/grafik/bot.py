"""Bot Telegram. Warstwa zewnętrzna: reguły procesu są w cycle.py, wygląd wiadomości w telegram_ui.py.

Bot działa w tej samej pętli asyncio co panel (start i stop w `lifespan` FastAPI, polling).
Funkcje cyklu są synchroniczne (solver liczy do SOLVER_TIME_LIMIT_S), więc bot woła je przez
`asyncio.to_thread`, każde wywołanie z własnym połączeniem do bazy. Aktualizacje są obsługiwane
równolegle: liczenie grafiku po ostatniej odpowiedzi nie wstrzymuje kliknięć innych osób.

Panel (trasy synchroniczne, w puli wątków) wysyła wiadomości przez `TelegramNotifier`,
który przekazuje korutyny do pętli bota (`run_coroutine_threadsafe`).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from telegram import BotCommand, CallbackQuery, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from grafik import cycle, db
from grafik import telegram_ui as ui
from grafik.config import Settings
from grafik.render import telegram_image

log = logging.getLogger(__name__)

COMMANDS = [
    BotCommand("start", "powiązanie konta i siatka preferencji"),
    BotCommand("grafik", "grafik na bieżący tydzień"),
    BotCommand("nastepny", "grafik na kolejny tydzień"),
    BotCommand("pomoc", "co potrafi ten bot"),
]
SEND_CONCURRENCY = 5  # zespół do ~18 osób: równolegle, ale z zapasem do limitów Telegrama
MAX_RETRY_AFTER_S = 30
NOTIFY_TIMEOUT_S = 120


@dataclass
class Report:
    """Wynik wysyłki do wielu osób: komu się udało, komu nie (employee_id -> powód)."""

    sent: list[int] = field(default_factory=list)
    failed: dict[int, str] = field(default_factory=dict)


class NotifyTimeout(Exception):
    """Wysyłka trwała za długo i została przerwana; część wiadomości mogła dotrzeć."""


# --- dostęp do bazy z wątku ------------------------------------------------------


async def _db(settings: Settings, fn: Callable[..., Any], *args: Any) -> Any:
    """Wywołuje fn(conn, *args) w osobnym wątku z własnym połączeniem do bazy."""

    def work() -> Any:
        conn = db.connect(settings.database_path)
        try:
            return fn(conn, *args)
        finally:
            conn.close()

    return await asyncio.to_thread(work)


def _settings(context: ContextTypes.DEFAULT_TYPE) -> Settings:
    return context.application.bot_data["settings"]


# --- wysyłka (używana przez panel; `bot` może być atrapą w testach) ------------------


def _reason(exc: Exception) -> str:
    if isinstance(exc, Forbidden):
        return "zablokował(a) bota"
    if isinstance(exc, BadRequest) and "chat not found" in str(exc).lower():
        return "nie znaleziono czatu"
    if isinstance(exc, TimedOut):  # odpowiedź nie przyszła, ale Telegram mógł wiadomość przyjąć
        return "przekroczono czas – wiadomość mogła dotrzeć"
    if isinstance(exc, NetworkError):
        return "błąd sieci"
    return str(exc)[:80] or type(exc).__name__


def _retry_seconds(exc: RetryAfter) -> float:
    # PTB 22 trzyma czas jako timedelta; publiczny `retry_after` bywa int (z ostrzeżeniem) albo timedelta
    value = getattr(exc, "_retry_after", None)
    if value is None:
        value = exc.retry_after
    return value.total_seconds() if isinstance(value, timedelta) else float(value)


async def _deliver(report: Report, employee_id: int, send: Callable[[], Awaitable[Any]],
                   limit: asyncio.Semaphore) -> None:
    async with limit:
        for attempt in range(2):
            try:
                await send()
            except RetryAfter as exc:  # limit Telegrama: jedna ponowna próba po wskazanym czasie
                wait = _retry_seconds(exc)
                if attempt == 0 and wait <= MAX_RETRY_AFTER_S:
                    await asyncio.sleep(wait)
                    continue
                report.failed[employee_id] = "limit wiadomości Telegrama"
            except Exception as exc:  # noqa: BLE001 - błąd jednej osoby nie przerywa wysyłki do reszty
                log.warning("Wysyłka do pracownika %s nie powiodła się: %s", employee_id, exc)
                report.failed[employee_id] = _reason(exc)
            else:
                report.sent.append(employee_id)
            return


async def _send_to_all(recipients: dict[int, int],
                       make: Callable[[int, int], Callable[[], Awaitable[Any]]]) -> Report:
    report, limit = Report(), asyncio.Semaphore(SEND_CONCURRENCY)
    await asyncio.gather(*(_deliver(report, eid, make(eid, chat), limit) for eid, chat in recipients.items()))
    report.sent.sort()
    return report


async def send_grids(bot: Any, settings: Settings, week_id: int, recipients: dict[int, int],
                     reminder: bool = False) -> Report:
    """Siatka preferencji dla każdego odbiorcy (start zbierania albo przypomnienie)."""

    def load(conn: sqlite3.Connection) -> tuple[db.Week, dict[int, str]]:
        week = db.get_week_by_id(conn, week_id)
        return week, {eid: db.note_draft(conn, week_id, eid) for eid in recipients}

    week, notes = await _db(settings, load)

    def make(eid: int, chat: int) -> Callable[[], Awaitable[Any]]:
        return lambda: bot.send_message(
            chat, ui.grid_text(week.week_start, notes[eid], reminder=reminder), parse_mode=ParseMode.HTML,
            reply_markup=ui.grid_keyboard(week.id, week.week_start, ui.EMPTY_GRID, has_note=bool(notes[eid])))

    return await _send_to_all(recipients, make)


async def send_schedule(bot: Any, settings: Settings, week_id: int, recipients: dict[int, int],
                        version: int) -> Report:
    """Samo zdjęcie grafiku (bez podpisu) dla każdego odbiorcy, z wyróżnionym jego wierszem.
    Poprawkę widać na obrazku („Wersja N · poprawiony”)."""

    def load(conn: sqlite3.Connection) -> tuple:
        return db.get_week_by_id(conn, week_id), db.list_employees(conn), db.load_schedule(conn, week_id)

    week, employees, schedule = await _db(settings, load)

    def make(eid: int, chat: int) -> Callable[[], Awaitable[Any]]:
        async def send() -> None:
            png = await asyncio.to_thread(telegram_image, week.week_start, employees, schedule,
                                          version, version > 1, eid)
            await bot.send_photo(chat, photo=png)
        return send

    return await _send_to_all(recipients, make)


async def account_linked(bot: Any, settings: Settings, employee_id: int) -> Report | None:
    """Po potwierdzeniu w panelu: powitanie i od razu siatka, jeśli zbieranie trwa.
    Zwraca raport wysyłki siatki (None, gdy siatki nie było do wysłania)."""

    def load(conn: sqlite3.Connection) -> tuple:
        chat = db.telegram_chat_ids(conn).get(employee_id)
        return chat, db.get_employee(conn, employee_id), cycle.open_week_for(conn, employee_id)

    chat, employee, week = await _db(settings, load)
    if chat is None or employee is None:
        return None
    await bot.send_message(chat, f"Konto powiązane: <b>{ui.escape(employee.name)}</b>. "
                                 "Tutaj dostaniesz siatkę preferencji i gotowy grafik.", parse_mode=ParseMode.HTML)
    if week is None:
        return None
    return await send_grids(bot, settings, week.id, {employee_id: chat})


class TelegramNotifier:
    """Synchroniczny most dla tras panelu (pula wątków) do pętli, w której działa bot."""

    def __init__(self, bot: Any, settings: Settings, loop: asyncio.AbstractEventLoop) -> None:
        self.bot, self.settings, self.loop = bot, settings, loop

    def _run(self, coro: Awaitable[Any]) -> Any:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:  # wywołanie z pętli bota zablokowałoby ją na zawsze
            coro.close()  # type: ignore[attr-defined]
            raise RuntimeError("TelegramNotifier wywołany z pętli zdarzeń – użyj funkcji async")
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)  # type: ignore[arg-type]
        try:
            return future.result(timeout=NOTIFY_TIMEOUT_S)
        except concurrent.futures.TimeoutError as exc:
            future.cancel()
            raise NotifyTimeout("przekroczono czas wysyłki – część wiadomości mogła dotrzeć") from exc

    def send_grids(self, week_id: int, recipients: dict[int, int], reminder: bool = False) -> Report:
        return self._run(send_grids(self.bot, self.settings, week_id, recipients, reminder))

    def send_schedule(self, week_id: int, recipients: dict[int, int], version: int) -> Report:
        return self._run(send_schedule(self.bot, self.settings, week_id, recipients, version))

    def account_linked(self, employee_id: int) -> Report | None:
        return self._run(account_linked(self.bot, self.settings, employee_id))


# --- komendy -------------------------------------------------------------------------


async def _send_grid(chat: Any, week: db.Week, note: str, brush: str = ui.DEFAULT_BRUSH,
                     grid: str = ui.EMPTY_GRID) -> None:
    await chat.send_message(
        ui.grid_text(week.week_start, note), parse_mode=ParseMode.HTML,
        reply_markup=ui.grid_keyboard(week.id, week.week_start, grid, brush, has_note=bool(note)))


def _start_state(conn: sqlite3.Connection, user_id: int) -> dict:
    employee = db.employee_by_telegram(conn, user_id)
    if employee is not None:
        week = cycle.open_week_for(conn, employee.id)
        return {"employee": employee, "week": week,
                "note": db.note_draft(conn, week.id, employee.id) if week else ""}
    pending = db.pending_link_for(conn, user_id)
    if pending is not None:
        return {"pending": db.get_employee(conn, pending.employee_id)}
    linked = db.telegram_chat_ids(conn)
    return {"free": [e for e in db.list_employees(conn) if e.id not in linked]}


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = await _db(_settings(context), _start_state, update.effective_user.id)
    chat = update.effective_chat
    if employee := state.get("employee"):
        if state["week"] is not None:
            await chat.send_message(f"Cześć, {employee.name}! Zaznacz, kiedy możesz pracować.")
            await _send_grid(chat, state["week"], state["note"])
        else:
            await chat.send_message(f"Cześć, {employee.name}! Teraz nie zbieramy preferencji. Grafik przyjdzie "
                                    "tutaj, gdy menadżerka go roześle. /grafik – bieżący tydzień, "
                                    "/nastepny – kolejny.")
    elif "pending" in state:
        name = state["pending"].name if state["pending"] else "?"
        await chat.send_message(f"Prośba o powiązanie jako {name} czeka na potwierdzenie menadżerki.")
    elif not state["free"]:
        await chat.send_message("Nie ma wolnych nazwisk do wyboru. Poproś menadżerkę o dodanie Cię w panelu.")
    else:
        await chat.send_message("Cześć! Wybierz swoje imię i nazwisko. Menadżerka potwierdzi powiązanie w panelu.",
                                reply_markup=ui.names_keyboard(state["free"]))


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_chat.send_message(
        "Ten bot zbiera preferencje do grafiku zmian i rozsyła gotowy grafik.\n"
        "/start – powiązanie konta albo siatka preferencji, jeśli zbieranie trwa\n"
        "/grafik – grafik na bieżący tydzień\n"
        "/nastepny – grafik na kolejny tydzień, jeśli jest już gotowy")


def _schedule_for(conn: sqlite3.Connection, user_id: int, week_start: date) -> dict:
    employee = db.employee_by_telegram(conn, user_id)
    if employee is None:
        return {}
    week, reason = cycle.visible_schedule(conn, week_start)
    out: dict = {"employee": employee, "reason": reason}
    if week is not None:
        out |= {"week": week, "employees": db.list_employees(conn), "schedule": db.load_schedule(conn, week.id)}
    else:
        open_week = cycle.open_week_for(conn, employee.id)
        out["asks_preferences"] = open_week is not None and open_week.week_start == week_start
    return out


async def _show_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE, week_start: date,
                         missing: str) -> None:
    state = await _db(_settings(context), _schedule_for, update.effective_user.id, week_start)
    chat = update.effective_chat
    if not state:
        await chat.send_message("Najpierw powiąż konto: /start")
        return
    if state["reason"] == cycle.BEING_CORRECTED:
        await chat.send_message("Grafik jest właśnie poprawiany. Nowa wersja przyjdzie tutaj, "
                                "gdy menadżerka ją roześle.")
        return
    if state["reason"] is not None:
        hint = " Zbieramy jeszcze preferencje – wyślij swoje: /start" if state.get("asks_preferences") else ""
        await chat.send_message(missing + hint)
        return
    week, version = state["week"], cycle.image_version(state["week"])
    png = await asyncio.to_thread(telegram_image, week.week_start, state["employees"], state["schedule"],
                                  version["version"], version["corrected"], state["employee"].id)
    await chat.send_photo(png)


def _monday(today: date) -> date:
    return today - timedelta(days=today.weekday())


async def cmd_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _show_schedule(update, context, _monday(db._today()),
                         "Na ten tydzień nie ma jeszcze rozesłanego grafiku.")


async def cmd_next_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _show_schedule(update, context, _monday(db._today()) + timedelta(days=7),
                         "Grafik na kolejny tydzień nie jest jeszcze gotowy.")


# --- uwaga ---------------------------------------------------------------------------


async def _return_grid(update: Update, context: ContextTypes.DEFAULT_TYPE, pending: dict) -> None:
    """Po uwadze (albo /anuluj) siatka wraca w nowej wiadomości z zachowanym zaznaczeniem."""

    def load(conn: sqlite3.Connection) -> tuple:
        employee = db.employee_by_telegram(conn, update.effective_user.id)
        if employee is None:
            return None, "", "To konto nie jest powiązane z pracownikiem. Wyślij /start."
        if (reason := cycle.submission_blocker(conn, pending["week"], employee.id)) is not None:
            return None, "", reason
        return db.get_week_by_id(conn, pending["week"]), db.note_draft(conn, pending["week"], employee.id), None

    week, note, error = await _db(_settings(context), load)
    if error:
        await update.effective_chat.send_message(error)
        return
    await _send_grid(update.effective_chat, week, note, pending["brush"], pending["grid"])


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    pending = context.user_data.pop("note", None)
    if pending is None:
        await update.effective_chat.send_message("Nie ma nic do anulowania.")
        return
    await update.effective_chat.send_message("Uwaga bez zmian.")
    await _return_grid(update, context, pending)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    pending = context.user_data.get("note")
    chat = update.effective_chat
    if pending is None:
        await chat.send_message("Nie rozumiem tej wiadomości. /start – siatka preferencji, /grafik – grafik.")
        return

    def save(conn: sqlite3.Connection) -> tuple:
        employee = db.employee_by_telegram(conn, update.effective_user.id)
        if employee is None:
            return None, "Najpierw powiąż konto: /start", False
        try:
            return cycle.save_note_draft(conn, pending["week"], employee.id, update.message.text or ""), None, False
        except cycle.NoteTooLong as exc:
            return None, str(exc), True
        except cycle.CycleError as exc:
            return None, str(exc), False

    note, error, can_retry = await _db(_settings(context), save)
    if can_retry:  # za długa: dajemy szansę poprawić
        await chat.send_message(f"{error}. Napisz krótszą albo /anuluj.")
        return
    context.user_data.pop("note", None)
    if error:
        await chat.send_message(error)
        return
    await chat.send_message(f"Zapisano uwagę: „{note}”." if note else "Uwaga jest pusta – usunięto ją.")
    await _return_grid(update, context, pending)


# --- przyciski ---------------------------------------------------------------------


async def _answer(query: CallbackQuery, text: str | None = None, alert: bool = False) -> None:
    """Odpowiedź na kliknięcie. Po ~15 s Telegram jej nie przyjmie – to nie może przerwać obsługi."""
    with suppress(TelegramError):
        await query.answer(text, show_alert=alert)


async def _drop_keyboard(query: CallbackQuery) -> None:
    with suppress(TelegramError):  # np. klawiatura już zdjęta
        await query.edit_message_reply_markup(reply_markup=None)


async def _set_keyboard(query: CallbackQuery, week: db.Week, grid: str, brush: str, note: str) -> None:
    with suppress(BadRequest):  # "message is not modified" przy podwójnym kliknięciu
        await query.edit_message_reply_markup(
            reply_markup=ui.grid_keyboard(week.id, week.week_start, grid, brush, has_note=bool(note)))


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query.message is None or query.message.chat.type != "private":
        await _answer(query)
        return
    action = ui.parse_callback(query.data)
    settings, user = _settings(context), update.effective_user
    match action:
        case None:
            await _answer(query, "Ten przycisk jest nieaktualny.", alert=True)
            await _drop_keyboard(query)
            return
        case ui.Noop():
            await _answer(query)
            return
        case ui.ChooseName(employee_id):
            await _choose_name(update, settings, employee_id)
            return

    # przyciski siatki: osoba zawsze z konta Telegram, nigdy z danych przycisku
    employee, week, note, error = await _db(settings, _grid_context, user.id, action.week_id)
    if error:
        await _answer(query, error, alert=True)
        await _drop_keyboard(query)
        return
    match action:
        case ui.Paint(_, index, brush, grid):
            await _answer(query)
            await _set_keyboard(query, week, ui.paint(grid, index, brush), brush, note)
        case ui.PaintDay(_, day, brush, grid):
            await _answer(query)
            await _set_keyboard(query, week, ui.paint_day(grid, day, brush), brush, note)
        case ui.PickBrush(_, brush, grid):
            await _answer(query)
            await _set_keyboard(query, week, grid, brush, note)
        case ui.AddNote(week_id, brush, grid):
            # siatka znika na czas pisania uwagi i wraca w nowej wiadomości z tym samym zaznaczeniem
            context.user_data["note"] = {"week": week_id, "brush": brush, "grid": grid}
            await _answer(query)
            with suppress(TelegramError):
                await query.edit_message_text(ui.note_prompt(), reply_markup=None)
        case ui.Submit(_, grid):
            await _submit(update, context, employee.id, week, grid, note)


def _grid_context(conn: sqlite3.Connection, user_id: int, week_id: int) -> tuple:
    employee = db.employee_by_telegram(conn, user_id)
    if employee is None:
        return None, None, "", "To konto nie jest powiązane z pracownikiem. Wyślij /start."
    if (reason := cycle.submission_blocker(conn, week_id, employee.id)) is not None:
        return employee, None, "", reason
    return employee, db.get_week_by_id(conn, week_id), db.note_draft(conn, week_id, employee.id), None


async def _submit(update: Update, context: ContextTypes.DEFAULT_TYPE, employee_id: int, week: db.Week,
                  grid: str, note: str) -> None:
    query, settings = update.callback_query, _settings(context)
    await _answer(query, "Wysyłam…")
    try:
        await _db(settings, cycle.submit_preferences, week.id, ui.to_preferences(employee_id, grid, note), settings)
    except cycle.CycleError as exc:
        await query.message.chat.send_message(str(exc))
        await _drop_keyboard(query)
        return
    context.user_data.pop("note", None)
    with suppress(TelegramError):
        await query.edit_message_text(ui.summary_text(week.week_start, grid, note), parse_mode=ParseMode.HTML,
                                      reply_markup=None)


async def _choose_name(update: Update, settings: Settings, employee_id: int) -> None:
    query, user = update.callback_query, update.effective_user

    def link(conn: sqlite3.Connection) -> tuple[str | None, str | None]:
        if (me := db.employee_by_telegram(conn, user.id)) is not None:
            return None, f"To konto jest już powiązane: {me.name}"
        employee = db.get_employee(conn, employee_id)
        if employee is None or not db.is_active(conn, employee_id):
            return None, "Nie ma takiej osoby. Wyślij /start, żeby zobaczyć aktualną listę."
        if employee_id in db.telegram_chat_ids(conn):
            return None, "Ta osoba ma już powiązane konto. Jeśli to pomyłka, zgłoś się do menadżerki."
        try:
            db.create_link_request(conn, user.id, update.effective_chat.id, user.username, employee_id)
        except ValueError as exc:
            return None, str(exc)
        return employee.name, None

    name, error = await _db(settings, link)
    if error:
        await _answer(query, error, alert=True)
        return
    await _answer(query)
    with suppress(TelegramError):
        await query.edit_message_text(
            f"Wysłano prośbę o powiązanie jako <b>{ui.escape(name)}</b>. "
            "Gdy menadżerka potwierdzi ją w panelu, dostaniesz tu wiadomość.", parse_mode=ParseMode.HTML)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Błąd w obsłudze aktualizacji Telegrama", exc_info=context.error)
    if isinstance(update, Update) and update.callback_query is not None:
        await _answer(update.callback_query, "Coś poszło nie tak. Spróbuj ponownie.", alert=True)


# --- uruchomienie ------------------------------------------------------------------


def build_application(settings: Settings) -> Application:
    # concurrent_updates: kliknięcia nie czekają, aż solver skończy liczyć grafik po czyjejś odpowiedzi;
    # podwójne wysłanie preferencji i tak zatrzymuje baza (klucz główny)
    application = Application.builder().token(settings.telegram_bot_token).concurrent_updates(True).build()
    application.bot_data["settings"] = settings
    private = filters.ChatType.PRIVATE
    application.add_handler(CommandHandler("start", cmd_start, filters=private))
    application.add_handler(CommandHandler("grafik", cmd_schedule, filters=private))
    application.add_handler(CommandHandler("nastepny", cmd_next_schedule, filters=private))
    application.add_handler(CommandHandler(["pomoc", "help"], cmd_help, filters=private))
    application.add_handler(CommandHandler("anuluj", cmd_cancel, filters=private))
    application.add_handler(CallbackQueryHandler(on_callback))
    application.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, on_text))
    application.add_error_handler(on_error)
    return application


@dataclass
class BotRunner:
    application: Application
    notifier: TelegramNotifier | None

    async def stop(self) -> None:
        with suppress(Exception):
            if self.application.updater and self.application.updater.running:
                await self.application.updater.stop()
            if self.application.running:
                await self.application.stop()
            await self.application.shutdown()


async def start_bot(settings: Settings) -> BotRunner | None:
    """Startuje bota w bieżącej pętli. Przy błędnym tokenie lub braku sieci zwraca None:
    panel działa dalej w trybie symulatora."""
    application = None
    try:
        application = build_application(settings)
        await application.initialize()  # getMe: sprawdza token
        await application.bot.set_my_commands(COMMANDS)
        await application.start()
        await application.updater.start_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY])
    except Exception as exc:  # noqa: BLE001 - bot jest opcjonalny, panel ma działać mimo to
        print(f"UWAGA: bot Telegram nie wystartował ({type(exc).__name__}: {exc}). "
              "Panel działa w trybie symulatora.")
        if application is not None:
            await BotRunner(application, None).stop()
        return None
    print(f"Bot Telegram działa: @{application.bot.username}")
    return BotRunner(application, TelegramNotifier(application.bot, settings, asyncio.get_running_loop()))
