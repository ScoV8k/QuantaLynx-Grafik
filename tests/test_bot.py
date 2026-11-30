"""Testy bota (src/grafik/bot.py) bez prawdziwego API Telegrama.

Atrapy: `FakeBot` (async send_message / send_photo), `FakeChat`, `FakeQuery` i proste obiekty
Update na SimpleNamespace. Korutyny uruchamiamy przez asyncio.run w zwykłym teście.
"""

from __future__ import annotations

import asyncio
import threading
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TimedOut

from conftest import TODAY, add_db_employees, link_telegram, make_preferences, make_rotation_schedule, publish_week
from grafik import bot, cycle, db
from grafik import telegram_ui as ui
from grafik.config import Settings
from grafik.domain import ALL_SLOTS, Availability, Shift, Slot, WeekStatus
from grafik.rules import blocking_violations, validate

CUR = TODAY - timedelta(days=TODAY.weekday())  # bieżący tydzień (2026-11-30)
WEEK = date(2026, 12, 7)  # kolejny tydzień
GRID = "01201201201201"
CHAT = {0: 1001, 1: 1002, 2: 1003}  # indeks w `ids` -> chat_id (= telegram user_id w link_telegram)
STRANGER = 7777  # konto Telegram bez powiązania


# --- atrapy --------------------------------------------------------------------------


class FakeBot:
    """Zapisuje wysłane wiadomości. `fail[chat_id]` = lista wyjątków rzucanych po kolei (None = sukces)."""

    def __init__(self, fail: dict[int, list[Exception | None]] | None = None) -> None:
        self.messages: list[SimpleNamespace] = []
        self.photos: list[SimpleNamespace] = []
        self.photo_kwargs: list[dict] = []
        self.fail = {k: list(v) for k, v in (fail or {}).items()}
        self.attempts: dict[int, int] = {}

    def _maybe_fail(self, chat_id: int) -> None:
        self.attempts[chat_id] = self.attempts.get(chat_id, 0) + 1
        if self.fail.get(chat_id):
            exc = self.fail[chat_id].pop(0)
            if exc is not None:
                raise exc

    async def send_message(self, chat_id, text, **kwargs):
        self._maybe_fail(chat_id)
        self.messages.append(SimpleNamespace(chat_id=chat_id, text=text, **kwargs))

    async def send_photo(self, chat_id, photo=None, **kwargs):
        self._maybe_fail(chat_id)
        self.photos.append(SimpleNamespace(chat_id=chat_id, photo=photo))
        self.photo_kwargs.append(kwargs)


class FakeChat:
    def __init__(self, chat_id: int, type_: str = "private") -> None:
        self.id, self.type = chat_id, type_
        self.sent: list[str] = []
        self.markups: list = []
        self.photos: list[tuple[tuple, dict]] = []

    async def send_message(self, text, **kwargs):
        self.sent.append(text)
        self.markups.append(kwargs.get("reply_markup"))

    async def send_photo(self, *args, **kwargs):
        self.photos.append((args, kwargs))


class FakeQuery:
    def __init__(self, data: str | None, chat: FakeChat | None, answer_error: Exception | None = None) -> None:
        self.data = data
        self.message = SimpleNamespace(chat=chat) if chat is not None else None
        self.answers: list[tuple[str | None, bool]] = []
        self.markups: list = []
        self.edits: list[str] = []
        self.edit_markups: list = []
        self.answer_error = answer_error

    async def answer(self, text=None, show_alert=False, **kwargs):
        self.answers.append((text, show_alert))
        if self.answer_error is not None:
            raise self.answer_error

    async def edit_message_reply_markup(self, reply_markup=None, **kwargs):
        self.markups.append(reply_markup)

    async def edit_message_text(self, text, reply_markup=None, **kwargs):
        self.edits.append(text)
        self.edit_markups.append(reply_markup)


def _context(settings: Settings, user_data: dict) -> SimpleNamespace:
    return SimpleNamespace(application=SimpleNamespace(bot_data={"settings": settings}), user_data=user_data)


def click(settings: Settings, user_id: int, data: str | None, chat_type: str = "private",
          user_data: dict | None = None, answer_error: Exception | None = None) -> tuple[FakeQuery, dict]:
    chat = FakeChat(user_id, chat_type)
    query = FakeQuery(data, chat, answer_error)
    update = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=user_id, username=None),
                             effective_chat=chat)
    user_data = {} if user_data is None else user_data
    asyncio.run(bot.on_callback(update, _context(settings, user_data)))
    return query, user_data


def command(settings: Settings, user_id: int, handler, text: str | None = None,
            user_data: dict | None = None) -> tuple[FakeChat, dict]:
    """Komenda albo zwykła wiadomość (on_text) od użytkownika `user_id` w czacie prywatnym."""
    chat = FakeChat(user_id)
    update = SimpleNamespace(effective_user=SimpleNamespace(id=user_id, username=None), effective_chat=chat,
                             message=SimpleNamespace(text=text), callback_query=None)
    user_data = {} if user_data is None else user_data
    asyncio.run(handler(update, _context(settings, user_data)))
    return chat, user_data


def submit_of(markup) -> ui.Submit:
    return ui.parse_callback(markup.inline_keyboard[8][1].callback_data)


def selected_brush(markup) -> str:
    row = markup.inline_keyboard[0]
    marked = [i for i, b in enumerate(row) if b.text.startswith("•")]
    assert len(marked) == 1
    return str(marked[0])


# --- fixtures ------------------------------------------------------------------------


@pytest.fixture
def settings(db_path) -> Settings:
    return Settings(database_path=str(db_path), solver_time_limit_s=5)


@pytest.fixture
def ids(conn) -> list[int]:
    out = [e.id for e in add_db_employees(conn, 7)]
    for k, chat in CHAT.items():
        link_telegram(conn, out[k], chat)
    return out


@pytest.fixture
def collecting(conn, ids) -> db.Week:
    week = db.get_or_create_week(conn, WEEK)
    cycle.start_collecting(conn, week.id)
    return db.get_week_by_id(conn, week.id)


@pytest.fixture
def published(conn, ids) -> db.Week:
    return publish_week(conn, WEEK, make_rotation_schedule(ids))


@pytest.fixture
def images(monkeypatch) -> list[tuple]:
    """Podmienia renderowanie obrazka (szybciej) i zapisuje argumenty wywołań."""
    calls: list[tuple] = []

    def fake_image(week_start, employees, schedule, version=1, corrected=False, highlight=None):
        calls.append((week_start, version, corrected, highlight))
        return b"PNG-" + str(highlight).encode()

    monkeypatch.setattr(bot, "telegram_image", fake_image)
    return calls


@pytest.fixture
def sleeps(monkeypatch) -> list[float]:
    """asyncio.sleep w bocie nie czeka naprawdę; zapisuje, ile miał czekać."""
    waited: list[float] = []

    async def fake_sleep(delay, *args, **kwargs):
        waited.append(delay)

    monkeypatch.setattr(bot.asyncio, "sleep", fake_sleep)
    return waited


def recipients(ids: list[int], *ks: int) -> dict[int, int]:
    return {ids[k]: CHAT[k] for k in ks}


def send_schedule(fake: FakeBot, settings: Settings, week: db.Week, to: dict[int, int],
                  version: int = 1) -> bot.Report:
    return asyncio.run(bot.send_schedule(fake, settings, week.id, to, version))


def mark_needs_resend(conn, week: db.Week) -> None:
    same = db.load_schedule(conn, week.id).employees_on(Slot(0, Shift.MORNING))
    cycle.edit_slot(conn, week.id, Slot(0, Shift.MORNING), list(same))
    assert db.get_week_by_id(conn, week.id).needs_resend


# --- send_schedule -----------------------------------------------------------------


def test_send_schedule_highlights_each_recipient(settings, ids, published, images):
    fake = FakeBot()
    report = send_schedule(fake, settings, published, recipients(ids, 0, 1, 2))
    assert sorted(c[3] for c in images) == sorted([ids[0], ids[1], ids[2]])
    by_chat = {p.chat_id: p for p in fake.photos}
    for k in (0, 1, 2):
        assert by_chat[CHAT[k]].photo == b"PNG-" + str(ids[k]).encode()
    assert report.sent == sorted([ids[0], ids[1], ids[2]]) and report.failed == {}


def test_send_schedule_photo_has_no_caption(settings, ids, published, images):
    fake = FakeBot()
    send_schedule(fake, settings, published, recipients(ids, 0, 1))
    assert len(fake.photo_kwargs) == 2
    for kwargs in fake.photo_kwargs:
        assert kwargs.get("caption") is None and "parse_mode" not in kwargs


def test_send_schedule_first_version_is_not_marked_corrected(settings, ids, published, images):
    send_schedule(FakeBot(), settings, published, recipients(ids, 0), version=1)
    assert images == [(WEEK, 1, False, ids[0])]


def test_send_schedule_correction_is_visible_on_image_only(settings, ids, published, images):
    fake = FakeBot()
    send_schedule(fake, settings, published, recipients(ids, 0), version=2)
    assert images == [(WEEK, 2, True, ids[0])]
    assert fake.photo_kwargs[0].get("caption") is None and fake.messages == []


def test_send_schedule_forbidden_goes_to_failed_with_reason(settings, ids, published, images):
    fake = FakeBot(fail={CHAT[1]: [Forbidden("Forbidden: bot was blocked by the user")]})
    report = send_schedule(fake, settings, published, recipients(ids, 0, 1, 2))
    assert report.failed == {ids[1]: "zablokował(a) bota"}
    assert report.sent == sorted([ids[0], ids[2]])


def test_send_schedule_chat_not_found_reason(settings, ids, published, images):
    fake = FakeBot(fail={CHAT[0]: [BadRequest("Chat not found")]})
    report = send_schedule(fake, settings, published, recipients(ids, 0))
    assert report.failed == {ids[0]: "nie znaleziono czatu"}


def test_send_schedule_network_error_reason(settings, ids, published, images):
    fake = FakeBot(fail={CHAT[0]: [NetworkError("connection reset")]})
    report = send_schedule(fake, settings, published, recipients(ids, 0))
    assert report.failed == {ids[0]: "błąd sieci"}


def test_send_schedule_timed_out_is_reported_as_possibly_delivered(settings, ids, published, images):
    fake = FakeBot(fail={CHAT[0]: [TimedOut()]})
    report = send_schedule(fake, settings, published, recipients(ids, 0))
    assert "mogła dotrzeć" in report.failed.get(ids[0], "")


def test_send_schedule_unexpected_error_of_one_does_not_stop_others(settings, ids, published, images):
    fake = FakeBot(fail={CHAT[0]: [RuntimeError("coś się zepsuło")]})
    report = send_schedule(fake, settings, published, recipients(ids, 0, 1, 2))
    assert set(report.failed) == {ids[0]} and "zepsuło" in report.failed[ids[0]]
    assert {p.chat_id for p in fake.photos} == {CHAT[1], CHAT[2]}


def test_send_schedule_retry_after_retries_once(settings, ids, published, images, sleeps):
    fake = FakeBot(fail={CHAT[0]: [RetryAfter(3)]})
    report = send_schedule(fake, settings, published, recipients(ids, 0))
    assert sleeps == [3]
    assert fake.attempts[CHAT[0]] == 2
    assert report.sent == [ids[0]] and report.failed == {}


def test_send_schedule_retry_after_twice_fails_with_limit_reason(settings, ids, published, images, sleeps):
    fake = FakeBot(fail={CHAT[0]: [RetryAfter(2), RetryAfter(2)]})
    report = send_schedule(fake, settings, published, recipients(ids, 0))
    assert fake.attempts[CHAT[0]] == 2
    assert report.failed == {ids[0]: "limit wiadomości Telegrama"}


def test_send_schedule_retry_after_too_long_is_not_awaited(settings, ids, published, images, sleeps):
    fake = FakeBot(fail={CHAT[0]: [RetryAfter(bot.MAX_RETRY_AFTER_S + 1)]})
    report = send_schedule(fake, settings, published, recipients(ids, 0))
    assert sleeps == [] and fake.attempts[CHAT[0]] == 1
    assert ids[0] in report.failed


def test_send_schedule_retry_after_timedelta_waits_the_given_time(settings, ids, published, images, sleeps,
                                                                  monkeypatch):
    """PTB 22 z PTB_TIMEDELTA=true zwraca retry_after jako timedelta: czekamy dokładnie tyle."""
    monkeypatch.setenv("PTB_TIMEDELTA", "true")
    exc = RetryAfter(timedelta(seconds=7))
    assert isinstance(exc.retry_after, timedelta)
    fake = FakeBot(fail={CHAT[0]: [exc]})
    report = send_schedule(fake, settings, published, recipients(ids, 0))
    assert sleeps == [7]
    assert report.sent == [ids[0]]


@pytest.mark.parametrize("value", [5, timedelta(seconds=5), timedelta(milliseconds=1500)])
def test_retry_seconds_accepts_int_and_timedelta(value, monkeypatch):
    monkeypatch.setenv("PTB_TIMEDELTA", "true")
    expected = value.total_seconds() if isinstance(value, timedelta) else float(value)
    assert bot._retry_seconds(RetryAfter(value)) == pytest.approx(expected)


def test_send_schedule_empty_recipients(settings, ids, published, images):
    report = send_schedule(FakeBot(), settings, published, {})
    assert report.sent == [] and report.failed == {}


# --- send_grids ----------------------------------------------------------------------


def test_send_grids_sends_empty_grid_with_default_brush(settings, ids, collecting):
    fake = FakeBot()
    report = asyncio.run(bot.send_grids(fake, settings, collecting.id, recipients(ids, 0, 1)))
    assert report.sent == sorted([ids[0], ids[1]])
    for m in fake.messages:
        assert submit_of(m.reply_markup) == ui.Submit(collecting.id, ui.EMPTY_GRID)
        assert selected_brush(m.reply_markup) == ui.DEFAULT_BRUSH
        assert "Przypomnienie" not in m.text


def test_send_grids_marks_note_when_draft_exists(conn, settings, ids, collecting):
    cycle.save_note_draft(conn, collecting.id, ids[0], "w środę od 16")
    fake = FakeBot()
    asyncio.run(bot.send_grids(fake, settings, collecting.id, recipients(ids, 0, 1)))
    by_chat = {m.chat_id: m for m in fake.messages}
    assert "Zmień" in by_chat[CHAT[0]].reply_markup.inline_keyboard[8][0].text
    assert "w środę od 16" in by_chat[CHAT[0]].text
    assert "Dodaj" in by_chat[CHAT[1]].reply_markup.inline_keyboard[8][0].text


def test_send_grids_reminder_text(settings, ids, collecting):
    fake = FakeBot()
    asyncio.run(bot.send_grids(fake, settings, collecting.id, recipients(ids, 0), reminder=True))
    # przypomnienie to sam tytuł („Preferencje na …”) i siatka
    assert fake.messages[0].text == "<b>Preferencje na 7–13 grudnia 2026</b>"
    assert fake.messages[0].reply_markup is not None


# --- account_linked ----------------------------------------------------------------


def test_account_linked_sends_greeting_and_grid_while_collecting(settings, ids, collecting):
    fake = FakeBot()
    report = asyncio.run(bot.account_linked(fake, settings, ids[0]))
    assert [m.chat_id for m in fake.messages] == [CHAT[0], CHAT[0]]
    assert "Ala Testowa" in fake.messages[0].text
    assert fake.messages[1].reply_markup is not None
    assert report is not None and report.sent == [ids[0]] and report.failed == {}


def test_account_linked_reports_grid_that_did_not_arrive(settings, ids, collecting):
    fake = FakeBot(fail={CHAT[0]: [None, Forbidden("Forbidden: bot was blocked by the user")]})
    report = asyncio.run(bot.account_linked(fake, settings, ids[0]))
    assert report is not None and report.failed == {ids[0]: "zablokował(a) bota"}


def test_account_linked_only_greeting_when_not_collecting(conn, settings, ids):
    db.get_or_create_week(conn, WEEK)  # DRAFT
    fake = FakeBot()
    report = asyncio.run(bot.account_linked(fake, settings, ids[0]))
    assert len(fake.messages) == 1 and "Ala Testowa" in fake.messages[0].text
    assert report is None


def test_account_linked_escapes_name(conn, settings):
    employee = db.add_employee(conn, "Ala <Testowa> & Co")
    link_telegram(conn, employee.id, 4242)
    fake = FakeBot()
    asyncio.run(bot.account_linked(fake, settings, employee.id))
    assert "Ala &lt;Testowa&gt; &amp; Co" in fake.messages[0].text


def test_account_linked_without_telegram_sends_nothing(settings, ids):
    fake = FakeBot()
    assert asyncio.run(bot.account_linked(fake, settings, ids[5])) is None
    assert fake.messages == []


# --- TelegramNotifier ----------------------------------------------------------------


def test_notifier_called_from_bot_loop_raises_runtime_error(settings):
    async def main():
        notifier = bot.TelegramNotifier(FakeBot(), settings, asyncio.get_running_loop())
        with pytest.raises(RuntimeError):
            notifier.send_grids(1, {})

    asyncio.run(main())


def test_notifier_from_worker_thread_runs_on_bot_loop(settings, ids, collecting):
    fake = FakeBot()

    async def main():
        notifier = bot.TelegramNotifier(fake, settings, asyncio.get_running_loop())
        return await asyncio.to_thread(notifier.send_grids, collecting.id, recipients(ids, 0))

    report = asyncio.run(main())
    assert report.sent == [ids[0]] and len(fake.messages) == 1


def test_notifier_send_schedule_passes_version(settings, ids, published, images):
    fake = FakeBot()

    async def main():
        notifier = bot.TelegramNotifier(fake, settings, asyncio.get_running_loop())
        return await asyncio.to_thread(notifier.send_schedule, published.id, recipients(ids, 0), 3)

    report = asyncio.run(main())
    assert report.sent == [ids[0]] and images == [(WEEK, 3, True, ids[0])]


def test_notifier_timeout_raises_notify_timeout_and_cancels(settings, monkeypatch):
    """Pętla bota w osobnym wątku; korutyna czeka dłużej niż NOTIFY_TIMEOUT_S."""
    monkeypatch.setattr(bot, "NOTIFY_TIMEOUT_S", 0.05)
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    cancelled = threading.Event()

    async def slow():
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    try:
        notifier = bot.TelegramNotifier(FakeBot(), settings, loop)
        with pytest.raises(bot.NotifyTimeout, match="przekroczono czas"):
            notifier._run(slow())
        assert cancelled.wait(2), "korutyna nie została anulowana po przekroczeniu czasu"
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(2)
        loop.close()


# --- /start --------------------------------------------------------------------------


def test_start_linked_with_open_week_sends_grid(settings, ids, collecting):
    chat, _ = command(settings, CHAT[0], bot.cmd_start)
    assert len(chat.sent) == 1  # sama siatka, bez powitania
    assert submit_of(chat.markups[0]) == ui.Submit(collecting.id, ui.EMPTY_GRID)
    assert selected_brush(chat.markups[0]) == ui.DEFAULT_BRUSH


def test_start_linked_with_open_week_shows_note_draft(conn, settings, ids, collecting):
    cycle.save_note_draft(conn, collecting.id, ids[0], "w piątek od 17")
    chat, _ = command(settings, CHAT[0], bot.cmd_start)
    assert "w piątek od 17" in chat.sent[0]
    assert "Zmień" in chat.markups[0].inline_keyboard[8][0].text


def test_start_linked_after_submission_sends_no_grid(conn, settings, ids, collecting):
    cycle.submit_preferences(conn, collecting.id, make_preferences(ids[0]), settings)
    chat, _ = command(settings, CHAT[0], bot.cmd_start)
    assert len(chat.sent) == 1 and "nie zbieramy" in chat.sent[0]
    assert chat.markups == [None]


def test_start_linked_without_open_week(conn, settings, ids):
    db.get_or_create_week(conn, WEEK)  # DRAFT
    chat, _ = command(settings, CHAT[0], bot.cmd_start)
    assert len(chat.sent) == 1
    assert "nie zbieramy" in chat.sent[0] and "/grafik" in chat.sent[0]


def test_start_with_pending_request_says_it_waits(conn, settings, ids):
    db.create_link_request(conn, STRANGER, STRANGER, None, ids[4])
    chat, _ = command(settings, STRANGER, bot.cmd_start)
    assert len(chat.sent) == 1
    assert "potwierdzenie" in chat.sent[0] and "Ewa Przykładowa" in chat.sent[0]


def test_start_unlinked_lists_only_free_names(settings, ids):
    chat, _ = command(settings, STRANGER, bot.cmd_start)
    buttons = [row[0] for row in chat.markups[0].inline_keyboard]
    assert [ui.parse_callback(b.callback_data) for b in buttons] == [ui.ChooseName(i) for i in ids[3:]]
    assert "Ala Testowa" not in [b.text for b in buttons]


def test_start_unlinked_without_free_names(conn, settings):
    employees = add_db_employees(conn, 2)
    for e, chat_id in zip(employees, (2001, 2002)):
        link_telegram(conn, e.id, chat_id)
    chat, _ = command(settings, STRANGER, bot.cmd_start)
    assert len(chat.sent) == 1 and "nazwisk" in chat.sent[0] and chat.markups == [None]
    assert chat.markups == [None]


# --- /grafik i /nastepny ------------------------------------------------------------


def test_schedule_shows_current_week_photo_without_caption(conn, settings, ids, images):
    publish_week(conn, CUR, make_rotation_schedule(ids))
    chat, _ = command(settings, CHAT[1], bot.cmd_schedule)
    assert chat.sent == []
    assert len(chat.photos) == 1
    args, kwargs = chat.photos[0]
    assert b"PNG-" + str(ids[1]).encode() in (*args, kwargs.get("photo"))
    assert kwargs.get("caption") is None
    assert [(c[0], c[3]) for c in images] == [(CUR, ids[1])]


def test_schedule_ignores_published_next_week(conn, settings, ids, published, images):
    chat, _ = command(settings, CHAT[0], bot.cmd_schedule)
    assert chat.photos == [] and images == []
    assert chat.sent == ["Brak grafiku na ten tydzień."]


def test_schedule_when_current_week_is_being_corrected(conn, settings, ids, images):
    week = publish_week(conn, CUR, make_rotation_schedule(ids))
    mark_needs_resend(conn, week)
    chat, _ = command(settings, CHAT[0], bot.cmd_schedule)
    assert chat.photos == [] and images == []
    assert len(chat.sent) == 1 and "poprawiany" in chat.sent[0]


def test_schedule_unlinked_asks_to_link(conn, settings, ids, images):
    publish_week(conn, CUR, make_rotation_schedule(ids))
    chat, _ = command(settings, STRANGER, bot.cmd_schedule)
    assert chat.photos == [] and chat.sent == ["Najpierw powiąż konto: /start"]


def test_next_schedule_shows_next_week_photo(conn, settings, ids, published, images):
    chat, _ = command(settings, CHAT[2], bot.cmd_next_schedule)
    assert len(chat.photos) == 1 and chat.photos[0][1].get("caption") is None
    assert [(c[0], c[3]) for c in images] == [(WEEK, ids[2])]


def test_next_schedule_image_shows_correction_version(conn, settings, ids, images):
    week = db.get_or_create_week(conn, WEEK)
    cycle.start_collecting(conn, week.id)
    cycle.close_and_generate(conn, week.id, settings)
    cycle.publish(conn, week.id, acknowledge_violations=True)
    mark_needs_resend(conn, week)
    cycle.publish(conn, week.id, acknowledge_violations=True)
    command(settings, CHAT[0], bot.cmd_next_schedule)
    assert images == [(WEEK, 2, True, ids[0])]


def test_next_schedule_ignores_current_week(conn, settings, ids, images):
    publish_week(conn, CUR, make_rotation_schedule(ids))
    chat, _ = command(settings, CHAT[0], bot.cmd_next_schedule)
    assert chat.photos == []
    assert chat.sent == ["Grafik na kolejny tydzień nie jest jeszcze gotowy."]


def test_next_schedule_while_collecting_hints_start_for_missing_answer(settings, ids, collecting, images):
    chat, _ = command(settings, CHAT[0], bot.cmd_next_schedule)
    assert len(chat.sent) == 1
    assert chat.sent[0].startswith("Grafik na kolejny tydzień nie jest jeszcze gotowy.")
    assert "/start" in chat.sent[0]


def test_next_schedule_while_collecting_no_hint_after_answer(conn, settings, ids, collecting, images):
    cycle.submit_preferences(conn, collecting.id, make_preferences(ids[0]), settings)
    chat, _ = command(settings, CHAT[0], bot.cmd_next_schedule)
    assert chat.sent == ["Grafik na kolejny tydzień nie jest jeszcze gotowy."]


def test_schedule_no_hint_when_collecting_is_for_other_week(settings, ids, collecting, images):
    """Zbieranie trwa na kolejny tydzień: /grafik (bieżący) nie dopisuje prośby o preferencje."""
    chat, _ = command(settings, CHAT[0], bot.cmd_schedule)
    assert chat.sent == ["Brak grafiku na ten tydzień."]


def test_next_schedule_when_being_corrected(conn, settings, ids, published, images):
    mark_needs_resend(conn, published)
    chat, _ = command(settings, CHAT[0], bot.cmd_next_schedule)
    assert chat.photos == [] and "poprawiany" in chat.sent[0]


# --- on_callback: pędzel ---------------------------------------------------------


def test_paint_click_sets_brush_state_and_keeps_brush(settings, ids, collecting):
    query, _ = click(settings, CHAT[0], ui.paint_data(collecting.id, 0, "2", ui.EMPTY_GRID))
    assert query.answers == [(None, False)]
    markup = query.markups[-1]
    assert submit_of(markup) == ui.Submit(collecting.id, "2" + "0" * (len(ALL_SLOTS) - 1))
    assert selected_brush(markup) == "2"


def test_paint_click_same_brush_restores_can(settings, ids, collecting):
    grid = "1" + "0" * (len(ALL_SLOTS) - 1)
    query, _ = click(settings, CHAT[0], ui.paint_data(collecting.id, 0, "1", grid))
    assert submit_of(query.markups[-1]) == ui.Submit(collecting.id, ui.EMPTY_GRID)


def test_paint_click_saves_nothing(conn, settings, ids, collecting):
    click(settings, CHAT[0], ui.paint_data(collecting.id, 3, "2", GRID))
    assert db.load_preferences(conn, collecting.id) == {}


def test_paint_day_click_sets_both_shifts(settings, ids, collecting):
    query, _ = click(settings, CHAT[0], ui.day_data(collecting.id, 2, "2", ui.EMPTY_GRID))
    grid = submit_of(query.markups[-1]).grid
    assert grid == ui.paint_day(ui.EMPTY_GRID, 2, "2")
    assert grid[ALL_SLOTS.index(Slot(2, Shift.MORNING))] == "2"
    assert grid[ALL_SLOTS.index(Slot(2, Shift.EVENING))] == "2"


def test_paint_day_click_when_both_painted_restores_can(settings, ids, collecting):
    painted = ui.paint_day(ui.EMPTY_GRID, 5, "1")
    query, _ = click(settings, CHAT[0], ui.day_data(collecting.id, 5, "1", painted))
    assert submit_of(query.markups[-1]).grid == ui.EMPTY_GRID


def test_pick_brush_changes_selection_and_keeps_grid(settings, ids, collecting):
    query, _ = click(settings, CHAT[0], ui.brush_data(collecting.id, "1", GRID))
    assert query.answers == [(None, False)]
    markup = query.markups[-1]
    assert selected_brush(markup) == "1"
    assert submit_of(markup) == ui.Submit(collecting.id, GRID)


def test_keyboard_keeps_note_label_after_paint(conn, settings, ids, collecting):
    cycle.save_note_draft(conn, collecting.id, ids[0], "uwaga")
    query, _ = click(settings, CHAT[0], ui.paint_data(collecting.id, 0, "2", ui.EMPTY_GRID))
    assert "Zmień" in query.markups[-1].inline_keyboard[8][0].text


def test_paint_click_for_closed_week_drops_keyboard(conn, settings, ids):
    week = db.get_or_create_week(conn, WEEK)  # DRAFT
    query, _ = click(settings, CHAT[0], ui.paint_data(week.id, 0, "2", ui.EMPTY_GRID))
    assert query.answers[-1] == ("Zbieranie preferencji jest zamknięte", True)
    assert query.markups == [None]


def test_noop_click_only_answers(settings, ids, collecting):
    query, _ = click(settings, CHAT[0], ui.NOOP)
    assert query.answers == [(None, False)] and query.markups == [] and query.edits == []


# --- on_callback: wysłanie -----------------------------------------------------------


def test_submit_click_saves_preferences_and_shows_summary(conn, settings, ids, collecting):
    cycle.save_note_draft(conn, collecting.id, ids[0], "uwaga ze szkicu")
    pending = {"week": collecting.id, "brush": "2", "grid": GRID}
    query, user_data = click(settings, CHAT[0], ui.submit_data(collecting.id, GRID), user_data={"note": pending})
    prefs = db.load_preferences(conn, collecting.id)[ids[0]]
    assert prefs.grid == ui.grid_to_availability(GRID)
    assert prefs.note == "uwaga ze szkicu"
    assert query.edits == [ui.summary_text(WEEK, GRID, "uwaga ze szkicu")]
    assert query.edit_markups == [None]
    assert "note" not in user_data
    assert db.note_draft(conn, collecting.id, ids[0]) == ""


def test_second_submit_gets_short_toast_and_keeps_first_answer(conn, settings, ids, collecting):
    """Powtórne „Wyślij” (np. ze starszej siatki): krótki toast bez alertu, klawiatura zdjęta, bez zapisu."""
    click(settings, CHAT[0], ui.submit_data(collecting.id, GRID))
    query, _ = click(settings, CHAT[0], ui.submit_data(collecting.id, "2" * len(ALL_SLOTS)))
    text, alert = query.answers[-1]
    assert not alert and "wysłane" in text.lower()
    assert query.markups == [None]
    assert db.load_preferences(conn, collecting.id)[ids[0]].grid == ui.grid_to_availability(GRID)
    assert db.load_preferences(conn, collecting.id)[ids[0]].grid == ui.grid_to_availability(GRID)


def test_unlinked_user_cannot_submit(conn, settings, ids, collecting):
    query, _ = click(settings, STRANGER, ui.submit_data(collecting.id, GRID))
    text, alert = query.answers[-1]
    assert alert and "nie jest powiązane" in text
    assert db.load_preferences(conn, collecting.id) == {}


def test_forwarded_button_submits_only_for_clicking_user(conn, settings, ids, collecting):
    """Przycisk z cudzej siatki nie zawiera employee_id: wysyła się za klikającego, nie za właściciela."""
    click(settings, CHAT[1], ui.submit_data(collecting.id, GRID))
    assert set(db.load_preferences(conn, collecting.id)) == {ids[1]}


def test_click_in_group_chat_is_ignored(conn, settings, ids, collecting):
    query, _ = click(settings, CHAT[0], ui.submit_data(collecting.id, GRID), chat_type="group")
    assert query.answers == [(None, False)]
    assert query.edits == [] and query.markups == []
    assert db.load_preferences(conn, collecting.id) == {}


def test_click_without_message_is_ignored(conn, settings, ids, collecting):
    query = FakeQuery(ui.submit_data(collecting.id, GRID), None)
    update = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=CHAT[0]), effective_chat=None)
    asyncio.run(bot.on_callback(update, _context(settings, {})))
    assert query.answers == [(None, False)]
    assert db.load_preferences(conn, collecting.id) == {}


def test_broken_callback_data_shows_alert_and_drops_keyboard(settings, ids, collecting):
    query, _ = click(settings, CHAT[0], "g:1:99:abc")
    assert query.answers[-1][1] is True
    assert query.markups == [None]


def test_click_for_closed_week_shows_reason(conn, settings, ids):
    week = db.get_or_create_week(conn, WEEK)  # DRAFT
    query, _ = click(settings, CHAT[0], ui.submit_data(week.id, GRID))
    assert query.answers[-1] == ("Zbieranie preferencji jest zamknięte", True)
    assert db.load_preferences(conn, week.id) == {}


def test_submit_is_saved_even_when_answer_query_is_too_old(conn, settings, ids, collecting):
    """Odpowiedź na stare kliknięcie się nie uda, ale preferencje muszą się zapisać, a siatka zamienić w podsumowanie."""
    query, _ = click(settings, CHAT[0], ui.submit_data(collecting.id, GRID),
                     answer_error=BadRequest("Query is too old and response timeout expired or query id is invalid"))
    assert ids[0] in db.load_preferences(conn, collecting.id)
    assert query.edits == [ui.summary_text(WEEK, GRID)]


def test_paint_works_even_when_answer_query_is_too_old(settings, ids, collecting):
    query, _ = click(settings, CHAT[0], ui.paint_data(collecting.id, 0, "2", ui.EMPTY_GRID),
                     answer_error=BadRequest("Query is too old and response timeout expired or query id is invalid"))
    assert submit_of(query.markups[-1]).grid[0] == "2"


def test_last_answer_via_bot_generates_valid_schedule(conn, settings, ids, collecting):
    """Ostatnia brakująca odpowiedź (z bota) układa grafik; wynik bez naruszeń blokujących."""
    monday = [(Slot(0, Shift.MORNING), Availability.CANNOT), (Slot(0, Shift.EVENING), Availability.CANNOT)]
    for eid in ids[1:]:
        cycle.submit_preferences(conn, collecting.id, make_preferences(eid, monday if eid == ids[1] else []),
                                 settings)
    assert db.get_week_by_id(conn, collecting.id).status is WeekStatus.COLLECTING

    click(settings, CHAT[0], ui.submit_data(collecting.id, GRID))

    week = db.get_week_by_id(conn, collecting.id)
    assert week.status is WeekStatus.GENERATED
    schedule = db.load_schedule(conn, week.id)
    preferences = db.load_preferences(conn, week.id)
    violations = validate(schedule, db.list_employees(conn), preferences, db.build_history(conn, week.week_start))
    assert blocking_violations(violations) == []
    cannot = {s for s, a in preferences[ids[0]].grid.items() if a is Availability.CANNOT}
    assert all(ids[0] not in schedule.employees_on(s) for s in cannot)
    assert all(ids[1] not in schedule.employees_on(s) for s, _ in monday)


# --- uwaga: AddNote -> on_text / cmd_cancel -----------------------------------------


def _start_note(settings, collecting, brush: str = "1", grid: str = GRID) -> tuple[FakeQuery, dict]:
    return click(settings, CHAT[0], ui.note_data(collecting.id, brush, grid))


def test_add_note_click_turns_grid_into_prompt(settings, ids, collecting):
    query, user_data = _start_note(settings, collecting)
    assert user_data["note"] == {"week": collecting.id, "brush": "1", "grid": GRID}
    assert query.edits == [ui.note_prompt()]
    assert query.edit_markups == [None]
    assert query.answers == [(None, False)]


def test_note_text_saves_draft_and_returns_grid_in_new_message(conn, settings, ids, collecting):
    _, user_data = _start_note(settings, collecting, brush="1", grid=GRID)
    chat, user_data = command(settings, CHAT[0], bot.on_text, "  w  piątek od 17 ", user_data)
    assert db.note_draft(conn, collecting.id, ids[0]) == "w piątek od 17"
    assert "note" not in user_data
    assert "w piątek od 17" in chat.sent[0]
    grid_markup = chat.markups[-1]
    assert submit_of(grid_markup) == ui.Submit(collecting.id, GRID)
    assert selected_brush(grid_markup) == "1"
    assert "Zmień" in grid_markup.inline_keyboard[8][0].text
    assert "w piątek od 17" in chat.sent[-1]


def test_note_text_too_long_asks_for_shorter_and_keeps_state(conn, settings, ids, collecting):
    cycle.save_note_draft(conn, collecting.id, ids[0], "pierwsza")
    _, user_data = _start_note(settings, collecting)
    chat, user_data = command(settings, CHAT[0], bot.on_text, "a" * 201, user_data)
    assert len(chat.sent) == 1 and "krótszą" in chat.sent[0] and "/anuluj" in chat.sent[0]
    assert chat.markups == [None]
    assert user_data["note"] == {"week": collecting.id, "brush": "1", "grid": GRID}
    assert db.note_draft(conn, collecting.id, ids[0]) == "pierwsza"


def test_note_text_too_long_then_short_saves(conn, settings, ids, collecting):
    _, user_data = _start_note(settings, collecting)
    command(settings, CHAT[0], bot.on_text, "a" * 201, user_data)
    command(settings, CHAT[0], bot.on_text, "krótko", user_data)
    assert db.note_draft(conn, collecting.id, ids[0]) == "krótko"
    assert "note" not in user_data


def test_empty_note_text_removes_draft_and_returns_grid(conn, settings, ids, collecting):
    cycle.save_note_draft(conn, collecting.id, ids[0], "stara uwaga")
    _, user_data = _start_note(settings, collecting)
    chat, user_data = command(settings, CHAT[0], bot.on_text, "   ", user_data)
    assert db.note_draft(conn, collecting.id, ids[0]) == ""
    assert len(chat.sent) == 1 and "Uwaga" not in chat.sent[0]  # siatka wraca bez uwagi
    assert "Dodaj" in chat.markups[-1].inline_keyboard[8][0].text
    assert "note" not in user_data


def test_text_outside_note_mode_is_not_saved(conn, settings, ids, collecting):
    chat, user_data = command(settings, CHAT[0], bot.on_text, "dzień dobry")
    assert len(chat.sent) == 1 and "Nie rozumiem" in chat.sent[0]
    assert db.note_draft(conn, collecting.id, ids[0]) == ""
    assert "note" not in user_data


def test_note_text_after_collecting_closed_shows_reason(conn, settings, ids, collecting):
    _, user_data = _start_note(settings, collecting)
    cycle.close_and_generate(conn, collecting.id, settings)
    chat, user_data = command(settings, CHAT[0], bot.on_text, "za późno", user_data)
    assert chat.sent == ["Zbieranie preferencji jest zamknięte"]
    assert chat.markups == [None]
    assert "note" not in user_data


def test_cancel_returns_grid_without_changing_note(conn, settings, ids, collecting):
    cycle.save_note_draft(conn, collecting.id, ids[0], "pierwsza")
    _, user_data = _start_note(settings, collecting, brush="0", grid=GRID)
    chat, user_data = command(settings, CHAT[0], bot.cmd_cancel, "/anuluj", user_data)
    assert len(chat.sent) == 1 and "pierwsza" in chat.sent[0]  # siatka wraca z dotychczasową uwagą
    assert db.note_draft(conn, collecting.id, ids[0]) == "pierwsza"
    assert submit_of(chat.markups[-1]) == ui.Submit(collecting.id, GRID)
    assert selected_brush(chat.markups[-1]) == "0"
    assert "note" not in user_data


def test_cancel_without_pending_note(settings, ids, collecting):
    chat, _ = command(settings, CHAT[0], bot.cmd_cancel, "/anuluj")
    assert chat.sent == ["Nie ma nic do anulowania."]


# --- powiązanie konta ------------------------------------------------------------


def test_choose_name_creates_link_request(conn, settings, ids):
    query, _ = click(settings, STRANGER, ui.name_data(ids[4]))
    pending = db.pending_link_for(conn, STRANGER)
    assert pending is not None and pending.employee_id == ids[4]
    assert query.edits and "Wysłano prośbę" in query.edits[0]


def test_choose_name_of_already_linked_employee_is_rejected(conn, settings, ids):
    query, _ = click(settings, STRANGER, ui.name_data(ids[0]))
    assert query.answers[-1][1] is True
    assert db.pending_link_for(conn, STRANGER) is None


# --- uruchomienie ------------------------------------------------------------------


def test_build_application_handles_updates_concurrently():
    """Liczenie grafiku po ostatniej odpowiedzi nie może blokować kliknięć innych osób."""
    application = bot.build_application(Settings(telegram_bot_token="123456:TEST-fikcyjny-token"))
    assert application.concurrent_updates > 1


# --- wycofanie grafiku i odłączenie konta ---------------------------------------------


def test_schedule_withdrawn_sends_week_title_to_each_recipient(settings, ids, published):
    fake = FakeBot()
    report = asyncio.run(bot.schedule_withdrawn(fake, settings, published.id, recipients(ids, 0, 1, 2)))
    assert sorted(m.chat_id for m in fake.messages) == sorted(CHAT.values())
    for m in fake.messages:
        assert ui.week_title(WEEK) in m.text
    assert report.sent == sorted([ids[0], ids[1], ids[2]]) and report.failed == {}
    assert fake.photos == []


def test_schedule_withdrawn_reports_blocked_bot(settings, ids, published):
    fake = FakeBot(fail={CHAT[1]: [Forbidden("Forbidden: bot was blocked by the user")]})
    report = asyncio.run(bot.schedule_withdrawn(fake, settings, published.id, recipients(ids, 0, 1)))
    assert report.failed == {ids[1]: "zablokował(a) bota"}
    assert report.sent == [ids[0]]
    assert [m.chat_id for m in fake.messages] == [CHAT[0]]


def test_schedule_withdrawn_without_recipients_sends_nothing(settings, ids, published):
    fake = FakeBot()
    report = asyncio.run(bot.schedule_withdrawn(fake, settings, published.id, {}))
    assert fake.messages == [] and report.sent == [] and report.failed == {}


def test_notifier_schedule_withdrawn_runs_on_bot_loop(settings, ids, published):
    fake = FakeBot()

    async def main():
        notifier = bot.TelegramNotifier(fake, settings, asyncio.get_running_loop())
        return await asyncio.to_thread(notifier.schedule_withdrawn, published.id, recipients(ids, 0))

    report = asyncio.run(main())
    assert report.sent == [ids[0]] and [m.chat_id for m in fake.messages] == [CHAT[0]]


def test_account_unlinked_message_points_to_start(settings):
    fake = FakeBot()
    asyncio.run(bot.account_unlinked(fake, 4242))
    assert [m.chat_id for m in fake.messages] == [4242]
    assert "/start" in fake.messages[0].text


def test_notifier_account_unlinked_runs_on_bot_loop(settings):
    fake = FakeBot()

    async def main():
        notifier = bot.TelegramNotifier(fake, settings, asyncio.get_running_loop())
        await asyncio.to_thread(notifier.account_unlinked, 4242)

    asyncio.run(main())
    assert [m.chat_id for m in fake.messages] == [4242]


def test_unlinked_account_is_not_recognized_by_grid_buttons(conn, settings, ids, collecting):
    cycle.unlink_telegram(conn, ids[0])
    query, _ = click(settings, CHAT[0], ui.submit_data(collecting.id, GRID))
    text, alert = query.answers[-1]
    assert alert and "nie jest powiązane" in text
    assert db.load_preferences(conn, collecting.id) == {}


def test_unlinked_account_start_lists_own_name_again(conn, settings, ids):
    cycle.unlink_telegram(conn, ids[0])
    chat, _ = command(settings, CHAT[0], bot.cmd_start)
    buttons = [row[0] for row in chat.markups[0].inline_keyboard]
    assert ui.ChooseName(ids[0]) in [ui.parse_callback(b.callback_data) for b in buttons]


def test_unlinked_account_can_request_link_again(conn, settings, ids):
    cycle.unlink_telegram(conn, ids[0])
    query, _ = click(settings, CHAT[0], ui.name_data(ids[0]))
    pending = db.pending_link_for(conn, CHAT[0])
    assert pending is not None and pending.employee_id == ids[0]
    assert query.edits and "Wysłano prośbę" in query.edits[0]
    db.confirm_link(conn, pending.id)
    assert db.employee_by_telegram(conn, CHAT[0]).id == ids[0]


def test_unlinked_account_schedule_command_asks_to_link(conn, settings, ids, images):
    publish_week(conn, CUR, make_rotation_schedule(ids))
    cycle.unlink_telegram(conn, ids[0])
    chat, _ = command(settings, CHAT[0], bot.cmd_schedule)
    assert chat.photos == [] and len(chat.sent) == 1 and "/start" in chat.sent[0]


# --- powiązanie: komunikaty z cycle.request_link ------------------------------------------


def test_choose_name_from_linked_account_shows_alert(conn, settings, ids):
    query, _ = click(settings, CHAT[0], ui.name_data(ids[4]))
    text, alert = query.answers[-1]
    assert alert and text
    assert db.pending_link_for(conn, CHAT[0]) is None


def test_choose_name_of_inactive_employee_shows_alert(conn, settings, ids):
    db.deactivate_employee(conn, ids[4])
    query, _ = click(settings, STRANGER, ui.name_data(ids[4]))
    text, alert = query.answers[-1]
    assert alert and text
    assert db.pending_link_for(conn, STRANGER) is None


def test_choose_second_name_while_request_pending_shows_alert(conn, settings, ids):
    click(settings, STRANGER, ui.name_data(ids[4]))
    query, _ = click(settings, STRANGER, ui.name_data(ids[5]))
    text, alert = query.answers[-1]
    assert alert and text
    assert db.pending_link_for(conn, STRANGER).employee_id == ids[4]


# --- tryb uwagi: /start i tekst poza trybem ---------------------------------------------------


def test_start_in_note_mode_cancels_note_mode(conn, settings, ids, collecting):
    _, user_data = _start_note(settings, collecting)
    assert "note" in user_data
    command(settings, CHAT[0], bot.cmd_start, "/start", user_data)
    assert "note" not in user_data
    chat, _ = command(settings, CHAT[0], bot.on_text, "to nie jest uwaga", user_data)
    assert db.note_draft(conn, collecting.id, ids[0]) == ""
    assert len(chat.sent) == 1 and "to nie jest uwaga" not in chat.sent[0]  # bez potwierdzenia zapisu
    assert chat.markups == [None]  # siatka nie wraca jak po zapisanej uwadze


def test_text_outside_note_mode_hints_add_note_button_and_start(settings, ids, collecting):
    chat, _ = command(settings, CHAT[0], bot.on_text, "dzień dobry")
    assert len(chat.sent) == 1 and "/start" in chat.sent[0]
    assert chat.markups == [None]


# --- współbieżne aktualizacje jednej osoby (concurrent_updates + _one_at_a_time) ------------
# Atrapy oddają sterowanie (asyncio.sleep(0)) przy każdym wywołaniu API, a `inline_db` wykonuje
# dostęp do bazy w pętli (bez wątków) po asyncio.sleep(0). Przeplot jest więc deterministyczny:
# bez blokady obsługi tej samej osoby oba handlery czytałyby stan, zanim którykolwiek go zapisze.


@pytest.fixture
def inline_db(monkeypatch):
    async def fake_db(settings, fn, *args):
        await asyncio.sleep(0)
        conn = db.connect(settings.database_path)
        try:
            return fn(conn, *args)
        finally:
            conn.close()

    monkeypatch.setattr(bot, "_db", fake_db)


class SlowChat(FakeChat):
    async def send_message(self, text, **kwargs):
        await asyncio.sleep(0)
        await super().send_message(text, **kwargs)


class SlowQuery(FakeQuery):
    async def answer(self, text=None, show_alert=False, **kwargs):
        await asyncio.sleep(0)
        await super().answer(text, show_alert, **kwargs)

    async def edit_message_reply_markup(self, reply_markup=None, **kwargs):
        await asyncio.sleep(0)
        await super().edit_message_reply_markup(reply_markup, **kwargs)

    async def edit_message_text(self, text, reply_markup=None, **kwargs):
        await asyncio.sleep(0)
        await super().edit_message_text(text, reply_markup, **kwargs)


def _user(user_id: int) -> SimpleNamespace:
    return SimpleNamespace(id=user_id, username=None)


def click_update(chat: FakeChat, user_id: int, data: str) -> tuple[SimpleNamespace, SlowQuery]:
    query = SlowQuery(data, chat)
    return SimpleNamespace(callback_query=query, effective_user=_user(user_id), effective_chat=chat), query


def text_update(chat: FakeChat, user_id: int, text: str) -> SimpleNamespace:
    return SimpleNamespace(effective_user=_user(user_id), effective_chat=chat, message=SimpleNamespace(text=text),
                           callback_query=None)


def run_together(settings: Settings, user_data: dict, *calls) -> None:
    """Wszystkie (handler, update) naraz w jednej pętli, ze wspólnym user_data (jak w PTB)."""

    async def main():
        context = _context(settings, user_data)
        await asyncio.gather(*(handler(update, context) for handler, update in calls))

    asyncio.run(main())


def _grid_messages(chat: FakeChat) -> list:
    return [m for m in chat.markups if m is not None and len(m.inline_keyboard) > 8]


def _confirmations(chat: FakeChat, *notes: str) -> list[str]:
    """Potwierdzenie zapisu uwagi = siatka wracająca po uwadze i pokazująca jej treść
    (dokładne sformułowania komunikatów mogą się zmieniać)."""
    return [t for t, m in zip(chat.sent, chat.markups)
            if m is not None and len(m.inline_keyboard) > 8 and any(n in t for n in notes)]


def test_concurrent_double_submit_saves_once_without_alert(conn, settings, ids, collecting, inline_db):
    chat = SlowChat(CHAT[0])
    other = "2" * len(ALL_SLOTS)
    u1, q1 = click_update(chat, CHAT[0], ui.submit_data(collecting.id, GRID))
    u2, q2 = click_update(chat, CHAT[0], ui.submit_data(collecting.id, other))

    run_together(settings, {}, (bot.on_callback, u1), (bot.on_callback, u2))

    prefs = db.load_preferences(conn, collecting.id)
    assert set(prefs) == {ids[0]}
    assert prefs[ids[0]].grid == ui.grid_to_availability(GRID)  # pierwsze kliknięcie wygrywa
    assert not any(alert for _, alert in q1.answers + q2.answers)
    assert [len(q.edits) for q in (q1, q2)] == [1, 0]  # podsumowanie tylko raz
    assert not any("już wysłane" in s for s in chat.sent)


@pytest.mark.parametrize("order", ["note_first", "submit_first"])
def test_concurrent_add_note_and_submit_leave_consistent_state(conn, settings, ids, collecting, inline_db, order):
    chat = SlowChat(CHAT[0])
    note_upd, _ = click_update(chat, CHAT[0], ui.note_data(collecting.id, "1", GRID))
    submit_upd, _ = click_update(chat, CHAT[0], ui.submit_data(collecting.id, GRID))
    calls = [(bot.on_callback, note_upd), (bot.on_callback, submit_upd)]
    user_data: dict = {}

    run_together(settings, user_data, *(calls if order == "note_first" else calls[::-1]))

    saved = ids[0] in db.load_preferences(conn, collecting.id)
    waiting_for_note = "note" in user_data
    assert saved != waiting_for_note, f"saved={saved}, note mode={waiting_for_note}"
    assert saved  # „Wyślij” nie może zginąć


def test_concurrent_two_note_texts_save_only_one(conn, settings, ids, collecting, inline_db):
    chat = SlowChat(CHAT[0])
    user_data = {"note": {"week": collecting.id, "brush": "1", "grid": GRID}}

    run_together(settings, user_data,
                 (bot.on_text, text_update(chat, CHAT[0], "pierwsza")),
                 (bot.on_text, text_update(chat, CHAT[0], "druga")))

    draft = db.note_draft(conn, collecting.id, ids[0])
    assert draft in ("pierwsza", "druga")
    confirmed = _confirmations(chat, "pierwsza", "druga")
    assert len(confirmed) == 1 and draft in confirmed[0]  # potwierdzona ta, która jest zapisana
    assert len(_grid_messages(chat)) == 1  # druga wiadomość nie zwraca drugiej siatki
    other = "druga" if draft == "pierwsza" else "pierwsza"
    assert not any(other in t for t in chat.sent)  # druga nie jest potwierdzana jako uwaga
    assert "note" not in user_data


@pytest.mark.parametrize("order", ["text_first", "submit_first"])
def test_concurrent_note_text_and_submit_never_confirm_lost_note(conn, settings, ids, collecting, inline_db, order):
    """Nie może być „Zapisano uwagę: X”, a w preferencjach stara uwaga. Gdy uwaga nie weszła,
    bot ma powiedzieć, że preferencje zostały już wysłane."""
    cycle.save_note_draft(conn, collecting.id, ids[0], "stara uwaga")
    chat = SlowChat(CHAT[0])
    user_data = {"note": {"week": collecting.id, "brush": "1", "grid": GRID}}
    submit_upd, _ = click_update(chat, CHAT[0], ui.submit_data(collecting.id, GRID))
    calls = [(bot.on_text, text_update(chat, CHAT[0], "nowa uwaga")), (bot.on_callback, submit_upd)]

    run_together(settings, user_data, *(calls if order == "text_first" else calls[::-1]))

    prefs = db.load_preferences(conn, collecting.id)
    assert ids[0] in prefs
    confirmed = _confirmations(chat, "nowa uwaga")
    if confirmed:
        assert prefs[ids[0]].note == "nowa uwaga"
    else:
        assert any("już wysłane" in s for s in chat.sent), chat.sent


def test_concurrent_updates_of_different_people_are_not_serialized(conn, settings, ids, collecting, inline_db):
    """Blokada jest per osoba (user_data): różne osoby wysyłają równolegle i obie się zapisują."""
    chat0, chat1 = SlowChat(CHAT[0]), SlowChat(CHAT[1])
    u0, _ = click_update(chat0, CHAT[0], ui.submit_data(collecting.id, GRID))
    u1, _ = click_update(chat1, CHAT[1], ui.submit_data(collecting.id, GRID))

    async def main():
        await asyncio.gather(bot.on_callback(u0, _context(settings, {})),
                             bot.on_callback(u1, _context(settings, {})))

    asyncio.run(main())
    assert set(db.load_preferences(conn, collecting.id)) == {ids[0], ids[1]}


def test_add_note_clears_stale_note_too_late_flag(settings, ids, collecting):
    """Flaga z wcześniejszego wyścigu nie może sprawić, że nowa uwaga dostanie „tej uwagi nie dodano”."""
    _, user_data = click(settings, CHAT[0], ui.note_data(collecting.id, "2", GRID),
                         user_data={"note_too_late": collecting.id})
    assert "note_too_late" not in user_data
    assert user_data["note"]["week"] == collecting.id
