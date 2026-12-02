"""Warstwa SQLite. Zapis i odczyt obiektów z domain.py.

Przejścia stanów tygodnia (kiedy wolno co zrobić) należą do cycle.py. Tutaj pilnujemy
tylko spójności danych:
- preferencje jednorazowe (klucz główny),
- opublikowany tydzień nie wraca do wcześniejszego statusu (trigger w bazie),
- opublikowanego grafiku nie nadpisze solver; menadżerka może go poprawiać ręcznie
  (nagła zmiana), co ustawia `changed_after_publish` -> poprawiony grafik trzeba
  ponownie rozesłać (ponowna publikacja zwiększa `published_version`).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from grafik.domain import (
    ALL_SLOTS,
    DEFAULT_WEEKLY_HOURS_LIMIT,
    HOURLY_RATE_PLN,
    WEEKEND_DAYS,
    WEEKEND_HISTORY_WEEKS,
    Availability,
    Employee,
    History,
    Preferences,
    Schedule,
    Shift,
    Slot,
    WeekStatus,
)

SCHEMA_VERSION = 4

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS employees (
    id                  INTEGER PRIMARY KEY,
    name                TEXT NOT NULL,
    weekly_hours_limit  INTEGER NOT NULL DEFAULT {DEFAULT_WEEKLY_HOURS_LIMIT} CHECK (weekly_hours_limit >= 0),
    hourly_rate         INTEGER NOT NULL DEFAULT {HOURLY_RATE_PLN} CHECK (hourly_rate >= 0),
    active              INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    telegram_user_id    INTEGER UNIQUE,
    telegram_chat_id    INTEGER,
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS link_requests (
    id                  INTEGER PRIMARY KEY,
    telegram_user_id    INTEGER NOT NULL,
    telegram_chat_id    INTEGER NOT NULL,
    telegram_username   TEXT,
    employee_id         INTEGER NOT NULL REFERENCES employees(id),
    status              TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'confirmed', 'rejected')),
    created_at          TEXT NOT NULL
);

-- jedno konto Telegram może mieć naraz tylko jedną oczekującą prośbę
CREATE UNIQUE INDEX IF NOT EXISTS link_requests_one_pending
    ON link_requests(telegram_user_id) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS weeks (
    id                      INTEGER PRIMARY KEY,
    week_start              TEXT NOT NULL UNIQUE,
    status                  TEXT NOT NULL DEFAULT 'DRAFT'
                            CHECK (status IN ('DRAFT', 'COLLECTING', 'GENERATED', 'PUBLISHED')),
    collecting_started_at   TEXT,
    generated_at            TEXT,
    published_at            TEXT,
    solver_status           TEXT,
    published_version       INTEGER NOT NULL DEFAULT 0,   -- ile razy grafik rozesłano
    schedule_revision       INTEGER NOT NULL DEFAULT 0,   -- rośnie przy każdej zmianie grafiku
    changed_after_publish   INTEGER NOT NULL DEFAULT 0 CHECK (changed_after_publish IN (0, 1)),
    withdrawals             INTEGER NOT NULL DEFAULT 0    -- ile razy wycofano rozesłany grafik
);

CREATE TABLE IF NOT EXISTS preferences (
    week_id       INTEGER NOT NULL REFERENCES weeks(id),
    employee_id   INTEGER NOT NULL REFERENCES employees(id),
    note          TEXT NOT NULL DEFAULT '',
    submitted_at  TEXT NOT NULL,
    PRIMARY KEY (week_id, employee_id)
);

CREATE TABLE IF NOT EXISTS preference_cells (
    week_id       INTEGER NOT NULL,
    employee_id   INTEGER NOT NULL,
    day           INTEGER NOT NULL CHECK (day BETWEEN 0 AND 6),
    shift         TEXT NOT NULL CHECK (shift IN ('MORNING', 'EVENING')),
    availability  TEXT NOT NULL CHECK (availability IN ('CAN', 'PREFER_NOT', 'CANNOT')),
    PRIMARY KEY (week_id, employee_id, day, shift),
    FOREIGN KEY (week_id, employee_id) REFERENCES preferences(week_id, employee_id) ON DELETE CASCADE
);

-- uwaga wpisana w bocie przed wysłaniem preferencji (przetrwa restart; znika po wysłaniu)
CREATE TABLE IF NOT EXISTS note_drafts (
    week_id       INTEGER NOT NULL REFERENCES weeks(id),
    employee_id   INTEGER NOT NULL REFERENCES employees(id),
    note          TEXT NOT NULL,
    PRIMARY KEY (week_id, employee_id)
);

CREATE TABLE IF NOT EXISTS assignments (
    week_id       INTEGER NOT NULL REFERENCES weeks(id),
    day           INTEGER NOT NULL CHECK (day BETWEEN 0 AND 6),
    shift         TEXT NOT NULL CHECK (shift IN ('MORNING', 'EVENING')),
    employee_id   INTEGER NOT NULL REFERENCES employees(id),
    source        TEXT NOT NULL CHECK (source IN ('solver', 'manual')),
    PRIMARY KEY (week_id, day, shift, employee_id)
);

CREATE TABLE IF NOT EXISTS empty_shifts (
    week_id   INTEGER NOT NULL REFERENCES weeks(id),
    day       INTEGER NOT NULL CHECK (day BETWEEN 0 AND 6),
    shift     TEXT NOT NULL CHECK (shift IN ('MORNING', 'EVENING')),
    reason    TEXT NOT NULL,
    PRIMARY KEY (week_id, day, shift)
);
"""


class PreferencesAlreadySubmitted(Exception):
    """Preferencje można wysłać raz na tydzień."""


class ScheduleLocked(Exception):
    """Grafik chroniony przed zmianą: opublikowanego nie nadpisuje solver (dozwolone tylko
    ręczne poprawki set_slot), a tygodni, które już minęły, nie wolno zmieniać wcale."""


class StateChanged(Exception):
    """Stan tygodnia jest inny niż oczekiwany (np. zmienił się w międzyczasie)."""


class NextWeekScheduled(Exception):
    """Kolejny tydzień ma już grafik, więc tego nie wolno wyczyścić."""


class InvalidStatusChange(ValueError):
    """Opublikowany tydzień nie może wrócić do wcześniejszego statusu."""


@dataclass(frozen=True)
class Week:
    id: int
    week_start: date
    status: WeekStatus
    solver_status: str | None = None
    published_version: int = 0
    changed_after_publish: bool = False
    schedule_revision: int = 0

    @property
    def needs_resend(self) -> bool:
        """Opublikowany grafik poprawiony ręcznie, a poprawka nie została jeszcze rozesłana."""
        return self.status is WeekStatus.PUBLISHED and self.changed_after_publish


@dataclass(frozen=True)
class LinkRequest:
    id: int
    telegram_user_id: int
    telegram_chat_id: int
    telegram_username: str | None
    employee_id: int
    status: str


# --- połączenie i schemat -------------------------------------------------------


def connect(path: str | Path, timeout: float = 5.0, check_same_thread: bool = True) -> sqlite3.Connection:
    """Nowe połączenie (jedno na żądanie / zadanie). Tworzy katalog i schemat, jeśli trzeba.

    `check_same_thread=False` tylko dla połączenia na jedno żądanie HTTP: FastAPI może otworzyć
    je w innym wątku puli niż ten, który obsługuje endpoint, ale nigdy nie używa go równolegle.
    """
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=timeout, check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")  # panel i bot czytają/piszą równolegle
    init_db(conn)
    return conn


# Rozesłany tydzień nie wraca do wcześniejszego statusu. Jedyny wyjątek to jawne wycofanie
# grafiku przed początkiem tygodnia (clear_schedule), które w tym samym UPDATE zwiększa withdrawals.
PUBLISHED_TRIGGER = """
CREATE TRIGGER weeks_published_is_final
BEFORE UPDATE OF status ON weeks
WHEN OLD.status = 'PUBLISHED' AND NEW.status <> 'PUBLISHED' AND NEW.withdrawals <= OLD.withdrawals
BEGIN
    SELECT RAISE(ABORT, 'opublikowany tydzień nie może wrócić do wcześniejszego statusu');
END;
"""


def init_db(conn: sqlite3.Connection) -> None:
    """Idempotentne: tworzy brakujące tabele, migruje starsze schematy i ustawia wersję."""
    with conn:
        conn.executescript(SCHEMA)
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(weeks)")}
        if "schedule_revision" not in columns:  # migracja v1 -> v2
            conn.execute("ALTER TABLE weeks ADD COLUMN schedule_revision INTEGER NOT NULL DEFAULT 0")
        if "withdrawals" not in columns:  # migracja v2 -> v3
            conn.execute("ALTER TABLE weeks ADD COLUMN withdrawals INTEGER NOT NULL DEFAULT 0")
        emp_columns = {r["name"] for r in conn.execute("PRAGMA table_info(employees)")}
        if "hourly_rate" not in emp_columns:  # migracja v3 -> v4
            conn.execute("ALTER TABLE employees ADD COLUMN hourly_rate INTEGER NOT NULL "
                         f"DEFAULT {HOURLY_RATE_PLN} CHECK (hourly_rate >= 0)")
        conn.execute("DROP TRIGGER IF EXISTS weeks_published_is_final")  # zawsze aktualna wersja
        conn.execute(PUBLISHED_TRIGGER)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


@contextmanager
def _write_tx(conn: sqlite3.Connection) -> Iterator[None]:
    """Transakcja z blokadą zapisu od początku (BEGIN IMMEDIATE).

    Sprawdzenie stanu tygodnia i zapis dzieją się atomowo, więc panel i bot nie
    mogą się przeplatać (np. publikacja między sprawdzeniem a zapisem).
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()


def _today() -> date:
    """Dzisiejsza data (osobna funkcja, żeby testy mogły ją ustalić)."""
    return date.today()


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def is_empty(conn: sqlite3.Connection) -> bool:
    """Brak danych użytkownika (np. przed załadowaniem danych demo).

    Pusty tydzień DRAFT nie jest danymi: panel zakłada go już przy samym otwarciu.
    Bez pracowników taki tydzień nie ma preferencji ani przydziałów.
    """
    q = ("SELECT (SELECT COUNT(*) FROM employees)"
         " + (SELECT COUNT(*) FROM weeks WHERE status != 'DRAFT')"
         " + (SELECT COUNT(*) FROM empty_shifts)")
    return conn.execute(q).fetchone()[0] == 0


# --- pracownicy -----------------------------------------------------------------


def _employee(row: sqlite3.Row) -> Employee:
    return Employee(id=row["id"], name=row["name"], weekly_hours_limit=row["weekly_hours_limit"],
                    hourly_rate=row["hourly_rate"])


def _ensure_name_free(conn: sqlite3.Connection, name: str, except_id: int | None = None) -> None:
    """W bocie pracownik wybiera nazwisko z listy, więc aktywne nazwiska muszą być unikalne."""
    row = conn.execute("SELECT id FROM employees WHERE active = 1 AND name = ? AND id IS NOT ?",
                       (name, except_id)).fetchone()
    if row is not None:
        raise ValueError(f"Aktywny pracownik o nazwisku „{name}” już istnieje")


def add_employee(conn: sqlite3.Connection, name: str, weekly_hours_limit: int = DEFAULT_WEEKLY_HOURS_LIMIT) -> Employee:
    _ensure_name_free(conn, name)
    with conn:
        cur = conn.execute(
            "INSERT INTO employees (name, weekly_hours_limit, created_at) VALUES (?, ?, ?)",
            (name, weekly_hours_limit, _now()),
        )
    return Employee(id=cur.lastrowid, name=name, weekly_hours_limit=weekly_hours_limit)


def update_employee(conn: sqlite3.Connection, employee_id: int, *, name: str | None = None,
                    weekly_hours_limit: int | None = None, hourly_rate: int | None = None) -> None:
    if name is not None:
        _ensure_name_free(conn, name, except_id=employee_id)
    with conn:
        if name is not None:
            conn.execute("UPDATE employees SET name = ? WHERE id = ?", (name, employee_id))
        if weekly_hours_limit is not None:
            conn.execute("UPDATE employees SET weekly_hours_limit = ? WHERE id = ?", (weekly_hours_limit, employee_id))
        if hourly_rate is not None:
            conn.execute("UPDATE employees SET hourly_rate = ? WHERE id = ?", (hourly_rate, employee_id))


def deactivate_employee(conn: sqlite3.Connection, employee_id: int) -> None:
    """Miękkie usunięcie: osoba znika z nowych grafików, ale zostaje w historii."""
    with conn:
        conn.execute("UPDATE employees SET active = 0 WHERE id = ?", (employee_id,))


def list_employees(conn: sqlite3.Connection, active_only: bool = True) -> list[Employee]:
    sql = "SELECT * FROM employees" + (" WHERE active = 1" if active_only else "") + " ORDER BY name, id"
    return [_employee(r) for r in conn.execute(sql)]


def is_active(conn: sqlite3.Connection, employee_id: int) -> bool:
    row = conn.execute("SELECT active FROM employees WHERE id = ?", (employee_id,)).fetchone()
    return bool(row and row["active"])


def get_employee(conn: sqlite3.Connection, employee_id: int) -> Employee | None:
    row = conn.execute("SELECT * FROM employees WHERE id = ?", (employee_id,)).fetchone()
    return _employee(row) if row else None


# --- powiązanie z Telegramem -----------------------------------------------------


def create_link_request(conn: sqlite3.Connection, telegram_user_id: int, telegram_chat_id: int,
                        telegram_username: str | None, employee_id: int) -> int:
    """Pracownik wybrał w bocie swoje nazwisko. Czeka na potwierdzenie menadżerki."""
    row = conn.execute("SELECT active FROM employees WHERE id = ?", (employee_id,)).fetchone()
    if row is None or not row["active"]:
        raise ValueError(f"Pracownik {employee_id} nie istnieje albo jest nieaktywny")
    try:
        with conn:
            cur = conn.execute(
                "INSERT INTO link_requests (telegram_user_id, telegram_chat_id, telegram_username, employee_id,"
                " created_at) VALUES (?, ?, ?, ?, ?)",
                (telegram_user_id, telegram_chat_id, telegram_username, employee_id, _now()),
            )
    except sqlite3.IntegrityError as exc:
        if exc.sqlite_errorname == "SQLITE_CONSTRAINT_UNIQUE":
            raise ValueError("To konto ma już prośbę czekającą na potwierdzenie") from exc
        raise
    return cur.lastrowid


def pending_link_requests(conn: sqlite3.Connection) -> list[LinkRequest]:
    rows = conn.execute("SELECT * FROM link_requests WHERE status = 'pending' ORDER BY id")
    return [
        LinkRequest(r["id"], r["telegram_user_id"], r["telegram_chat_id"], r["telegram_username"], r["employee_id"],
                    r["status"])
        for r in rows
    ]


def confirm_link(conn: sqlite3.Connection, request_id: int) -> int:
    """Menadżerka potwierdza: konto Telegram zostaje przypisane do pracownika. Zwraca jego id.

    Ewentualne wcześniejsze powiązanie tego konta z inną osobą jest zdejmowane, a inne
    oczekujące prośby o tego samego pracownika są odrzucane.
    """
    with _write_tx(conn):
        req = conn.execute("SELECT * FROM link_requests WHERE id = ?", (request_id,)).fetchone()
        if req is None:
            raise KeyError(request_id)
        if req["status"] != "pending":
            raise ValueError(f"Prośba {request_id} ma status {req['status']}, potwierdzić można tylko oczekującą")
        conn.execute("UPDATE employees SET telegram_user_id = NULL, telegram_chat_id = NULL WHERE telegram_user_id = ?",
                     (req["telegram_user_id"],))
        conn.execute("UPDATE employees SET telegram_user_id = ?, telegram_chat_id = ? WHERE id = ?",
                     (req["telegram_user_id"], req["telegram_chat_id"], req["employee_id"]))
        conn.execute("UPDATE link_requests SET status = 'confirmed' WHERE id = ?", (request_id,))
        conn.execute("UPDATE link_requests SET status = 'rejected' WHERE status = 'pending' AND employee_id = ?",
                     (req["employee_id"],))
    return req["employee_id"]


def reject_link(conn: sqlite3.Connection, request_id: int) -> bool:
    """Odrzuca oczekującą prośbę. False, gdy prośby nie ma albo nie jest już oczekująca."""
    with conn:
        cur = conn.execute("UPDATE link_requests SET status = 'rejected' WHERE id = ? AND status = 'pending'",
                           (request_id,))
    return cur.rowcount == 1


def pending_link_for(conn: sqlite3.Connection, telegram_user_id: int) -> LinkRequest | None:
    """Oczekująca prośba tego konta Telegram (najwyżej jedna)."""
    return next((r for r in pending_link_requests(conn) if r.telegram_user_id == telegram_user_id), None)


def employee_by_telegram(conn: sqlite3.Connection, telegram_user_id: int) -> Employee | None:
    row = conn.execute("SELECT * FROM employees WHERE telegram_user_id = ? AND active = 1",
                       (telegram_user_id,)).fetchone()
    return _employee(row) if row else None


def unlink_telegram(conn: sqlite3.Connection, employee_id: int) -> int | None:
    """Odłącza konto Telegram od pracownika. Zwraca chat_id odłączonego konta (None, gdy nie było)."""
    with _write_tx(conn):
        row = conn.execute("SELECT telegram_chat_id FROM employees WHERE id = ?", (employee_id,)).fetchone()
        if row is None:
            raise KeyError(employee_id)
        conn.execute("UPDATE employees SET telegram_user_id = NULL, telegram_chat_id = NULL WHERE id = ?",
                     (employee_id,))
    return row["telegram_chat_id"]


def telegram_usernames(conn: sqlite3.Connection) -> dict[int, str | None]:
    """employee_id -> nazwa konta Telegram (z potwierdzonej prośby) dla powiązanych aktywnych osób."""
    rows = conn.execute(
        "SELECT e.id, (SELECT r.telegram_username FROM link_requests r"
        "              WHERE r.employee_id = e.id AND r.status = 'confirmed'"
        "                AND r.telegram_user_id = e.telegram_user_id ORDER BY r.id DESC LIMIT 1) AS username"
        "  FROM employees e WHERE e.active = 1 AND e.telegram_user_id IS NOT NULL"
    )
    return {r["id"]: r["username"] for r in rows}


def telegram_chat_ids(conn: sqlite3.Connection) -> dict[int, int]:
    """employee_id -> chat_id dla aktywnych, powiązanych osób."""
    rows = conn.execute("SELECT id, telegram_chat_id FROM employees WHERE active = 1 AND telegram_chat_id IS NOT NULL")
    return {r["id"]: r["telegram_chat_id"] for r in rows}


# --- tygodnie --------------------------------------------------------------------


def _week(row: sqlite3.Row) -> Week:
    return Week(
        id=row["id"],
        week_start=date.fromisoformat(row["week_start"]),
        status=WeekStatus(row["status"]),
        solver_status=row["solver_status"],
        published_version=row["published_version"],
        changed_after_publish=bool(row["changed_after_publish"]),
        schedule_revision=row["schedule_revision"],
    )


def get_or_create_week(conn: sqlite3.Connection, week_start: date) -> Week:
    if week_start.weekday() != 0:
        raise ValueError(f"Tydzień musi zaczynać się w poniedziałek, a nie {week_start}")
    with conn:
        conn.execute("INSERT OR IGNORE INTO weeks (week_start) VALUES (?)", (week_start.isoformat(),))
    return get_week(conn, week_start)


def get_week(conn: sqlite3.Connection, week_start: date) -> Week | None:
    row = conn.execute("SELECT * FROM weeks WHERE week_start = ?", (week_start.isoformat(),)).fetchone()
    return _week(row) if row else None


def weeks_from(conn: sqlite3.Connection, start: date) -> list[Week]:
    """Tygodnie zaczynające się w `start` lub później, od najwcześniejszego."""
    rows = conn.execute("SELECT * FROM weeks WHERE week_start >= ? ORDER BY week_start", (start.isoformat(),))
    return [_week(r) for r in rows]


def published_weeks_between(conn: sqlite3.Connection, first: date, last: date) -> list[Week]:
    """Rozesłane tygodnie, które mają choć jeden dzień w przedziale [first, last]."""
    rows = conn.execute(
        "SELECT * FROM weeks WHERE status = 'PUBLISHED' AND week_start BETWEEN ? AND ? ORDER BY week_start",
        ((first - timedelta(days=6)).isoformat(), last.isoformat()),
    )
    return [_week(r) for r in rows]


def get_week_by_id(conn: sqlite3.Connection, week_id: int) -> Week:
    row = conn.execute("SELECT * FROM weeks WHERE id = ?", (week_id,)).fetchone()
    if row is None:
        raise KeyError(f"Nie ma tygodnia o id {week_id}")
    return _week(row)


_STATUS_TIMESTAMP = {
    WeekStatus.COLLECTING: "collecting_started_at",
    WeekStatus.GENERATED: "generated_at",
    WeekStatus.PUBLISHED: "published_at",
}


def _apply_status(conn: sqlite3.Connection, week_id: int, status: WeekStatus, solver_status: str | None) -> None:
    """Zmiana statusu wewnątrz otwartej transakcji."""
    conn.execute("UPDATE weeks SET status = ? WHERE id = ?", (status.value, week_id))
    if status in _STATUS_TIMESTAMP:
        conn.execute(f"UPDATE weeks SET {_STATUS_TIMESTAMP[status]} = ? WHERE id = ?", (_now(), week_id))
    if status is WeekStatus.PUBLISHED:
        conn.execute(
            "UPDATE weeks SET published_version = published_version + 1, changed_after_publish = 0 WHERE id = ?",
            (week_id,),
        )
    if solver_status is not None:
        conn.execute("UPDATE weeks SET solver_status = ? WHERE id = ?", (solver_status, week_id))


@contextmanager
def _status_errors() -> Iterator[None]:
    try:
        yield
    except sqlite3.IntegrityError as exc:
        if exc.sqlite_errorname == "SQLITE_CONSTRAINT_TRIGGER":
            raise InvalidStatusChange(str(exc)) from exc
        raise


def set_week_status(conn: sqlite3.Connection, week_id: int, status: WeekStatus,
                    solver_status: str | None = None) -> None:
    """Zmienia status bez warunków. PUBLISHED -> PUBLISHED to ponowne rozesłanie poprawionego grafiku.
    Cykl używa `transition`, które sprawdza stan wyjściowy."""
    with _status_errors(), _write_tx(conn):
        _apply_status(conn, week_id, status, solver_status)


def transition(conn: sqlite3.Connection, week_id: int, allowed_from: set[WeekStatus], to: WeekStatus,
               solver_status: str | None = None, expected_revision: int | None = None) -> bool:
    """Atomowe "sprawdź i zmień": zmienia status tylko, gdy obecny należy do `allowed_from`.

    - `expected_revision`: grafik nie mógł się zmienić od chwili, gdy go sprawdzano
      (np. publikacja po sprawdzeniu naruszeń),
    - PUBLISHED -> PUBLISHED (ponowne rozesłanie) tylko, gdy są nierozesłane zmiany.

    Zwraca False, gdy stan był inny (np. ktoś zdążył wcześniej), zamiast zgłaszać wyjątek.
    """
    with _status_errors(), _write_tx(conn):
        row = conn.execute("SELECT status, schedule_revision, changed_after_publish FROM weeks WHERE id = ?",
                           (week_id,)).fetchone()
        if row is None:
            raise KeyError(f"Nie ma tygodnia o id {week_id}")
        status = WeekStatus(row["status"])
        if status not in allowed_from:
            return False
        if expected_revision is not None and row["schedule_revision"] != expected_revision:
            return False
        if status is WeekStatus.PUBLISHED and to is WeekStatus.PUBLISHED and not row["changed_after_publish"]:
            return False
        _apply_status(conn, week_id, to, solver_status)
        return True


# --- preferencje -----------------------------------------------------------------


def save_preferences(conn: sqlite3.Connection, week_id: int, prefs: Preferences,
                     require_status: WeekStatus | None = None, today: date | None = None,
                     use_note_draft: bool = False) -> str:
    """Zapisuje odpowiedź pracownika i zwraca zapisaną uwagę. Druga próba dla tego samego tygodnia = wyjątek.

    `require_status` (cykl podaje COLLECTING) jest sprawdzany w tej samej transakcji co zapis,
    razem z tym, czy tydzień nie minął: odpowiedź nie trafi do już zamkniętego tygodnia.
    `use_note_draft` (bot): uwaga pochodzi ze szkicu odczytanego w tej samej transakcji,
    więc uwaga zapisana tuż przed wysłaniem nie zginie.
    """
    if not prefs.responded:
        raise ValueError("Brak odpowiedzi nie jest zapisywany: osoba bez wiersza = brak odpowiedzi")
    try:
        with _write_tx(conn):
            if require_status is not None and _status_in_tx(conn, week_id, today) is not require_status:
                raise StateChanged(f"Tydzień nie jest w stanie {require_status.value}")
            note = note_draft(conn, week_id, prefs.employee_id) if use_note_draft else prefs.note
            conn.execute(
                "INSERT INTO preferences (week_id, employee_id, note, submitted_at) VALUES (?, ?, ?, ?)",
                (week_id, prefs.employee_id, note, _now()),
            )
            conn.executemany(
                "INSERT INTO preference_cells (week_id, employee_id, day, shift, availability) VALUES (?, ?, ?, ?, ?)",
                [(week_id, prefs.employee_id, s.day, s.shift.name, prefs.availability(s).name) for s in ALL_SLOTS],
            )
            # szkic uwagi z bota jest już niepotrzebny (w tej samej transakcji co zapis)
            conn.execute("DELETE FROM note_drafts WHERE week_id = ? AND employee_id = ?", (week_id, prefs.employee_id))
    except sqlite3.IntegrityError as exc:
        if exc.sqlite_errorname == "SQLITE_CONSTRAINT_PRIMARYKEY":
            raise PreferencesAlreadySubmitted(prefs.employee_id) from exc
        raise
    return note


def load_preferences(conn: sqlite3.Connection, week_id: int) -> dict[int, Preferences]:
    """Tylko osoby, które odpowiedziały. Brak klucza = brak odpowiedzi."""
    out: dict[int, Preferences] = {}
    for r in conn.execute("SELECT * FROM preferences WHERE week_id = ?", (week_id,)):
        out[r["employee_id"]] = Preferences(employee_id=r["employee_id"], note=r["note"], responded=True)
    for r in conn.execute("SELECT * FROM preference_cells WHERE week_id = ?", (week_id,)):
        out[r["employee_id"]].grid[Slot(r["day"], Shift[r["shift"]])] = Availability[r["availability"]]
    return out


def save_note_draft(conn: sqlite3.Connection, week_id: int, employee_id: int, note: str) -> None:
    with conn:
        conn.execute("INSERT INTO note_drafts (week_id, employee_id, note) VALUES (?, ?, ?)"
                     " ON CONFLICT (week_id, employee_id) DO UPDATE SET note = excluded.note",
                     (week_id, employee_id, note))


def note_draft(conn: sqlite3.Connection, week_id: int, employee_id: int) -> str:
    row = conn.execute("SELECT note FROM note_drafts WHERE week_id = ? AND employee_id = ?",
                       (week_id, employee_id)).fetchone()
    return row["note"] if row else ""


def delete_note_draft(conn: sqlite3.Connection, week_id: int, employee_id: int) -> None:
    with conn:
        conn.execute("DELETE FROM note_drafts WHERE week_id = ? AND employee_id = ?", (week_id, employee_id))


# --- grafik ----------------------------------------------------------------------


def _status_in_tx(conn: sqlite3.Connection, week_id: int, today: date | None = None) -> WeekStatus:
    """Status odczytany wewnątrz otwartej transakcji zapisu. Tydzień, który minął, jest zamknięty."""
    row = conn.execute("SELECT status, week_start FROM weeks WHERE id = ?", (week_id,)).fetchone()
    if row is None:
        raise KeyError(f"Nie ma tygodnia o id {week_id}")
    week_end = date.fromisoformat(row["week_start"]) + timedelta(days=7)
    if week_end <= (today or _today()):
        raise ScheduleLocked(f"Tydzień {row['week_start']} już minął, nie można go zmieniać")
    return WeekStatus(row["status"])


def _ensure_no_duplicates(slot: Slot, employee_ids: list[int]) -> None:
    if len(set(employee_ids)) != len(employee_ids):
        raise ValueError(f"{slot.label()}: ta sama osoba wpisana więcej niż raz: {employee_ids}")


def save_schedule(conn: sqlite3.Connection, week_id: int, schedule: Schedule, source: str = "solver",
                  today: date | None = None) -> None:
    """Zastępuje cały grafik tygodnia (np. po ponownym wygenerowaniu).

    Opublikowany grafik jest chroniony: w nagłej sytuacji poprawia się go ręcznie (set_slot),
    a nie generuje od nowa.
    """
    for slot, ids in schedule.assignments.items():
        _ensure_no_duplicates(slot, ids)
    with _write_tx(conn):
        if _status_in_tx(conn, week_id, today) is WeekStatus.PUBLISHED:
            raise ScheduleLocked(week_id)
        _replace_schedule(conn, week_id, schedule, source)


@dataclass(frozen=True)
class InputSnapshot:
    """Dane wejściowe solvera, które mogą się zmienić w trakcie liczenia."""

    responded: frozenset[int]
    active: frozenset[int]
    # poprzedni tydzień (status, wycofania, rewizja): z niego pochodzi odpoczynek po niedzieli;
    # gdy w trakcie liczenia zostanie wyczyszczony lub poprawiony, wynik solvera jest nieaktualny
    previous_week: tuple | None = None


def input_snapshot(conn: sqlite3.Connection, week_id: int) -> InputSnapshot:
    responded = conn.execute("SELECT employee_id FROM preferences WHERE week_id = ?", (week_id,))
    active = conn.execute("SELECT id FROM employees WHERE active = 1")
    prev = conn.execute(
        "SELECT p.status, p.withdrawals, p.schedule_revision FROM weeks w"
        " JOIN weeks p ON p.week_start = date(w.week_start, '-7 days') WHERE w.id = ?", (week_id,)).fetchone()
    return InputSnapshot(frozenset(r[0] for r in responded), frozenset(r[0] for r in active),
                         tuple(prev) if prev else None)


GENERATED_SAVED = "saved"
GENERATED_STATE_CHANGED = "state_changed"
GENERATED_INPUT_CHANGED = "input_changed"


def save_generated_schedule(conn: sqlite3.Connection, week_id: int, schedule: Schedule,
                            expected: set[WeekStatus], solver_status: str, snapshot: InputSnapshot | None = None,
                            today: date | None = None) -> str:
    """Zapis grafiku z solvera i przejście do GENERATED w jednej transakcji.

    Zapisuje tylko, gdy tydzień nadal jest w stanie `expected` (np. dwie ostatnie odpowiedzi
    przyszły naraz i ktoś wygenerował wcześniej -> GENERATED_STATE_CHANGED) i gdy dane wejściowe
    są takie jak w `snapshot` (ktoś odpowiedział w trakcie liczenia -> GENERATED_INPUT_CHANGED,
    trzeba policzyć jeszcze raz). Inaczej niczego nie zapisuje.
    """
    for slot, ids in schedule.assignments.items():
        _ensure_no_duplicates(slot, ids)
    with _status_errors(), _write_tx(conn):
        status = _status_in_tx(conn, week_id, today)
        if status not in expected or status is WeekStatus.PUBLISHED:
            return GENERATED_STATE_CHANGED
        if snapshot is not None and input_snapshot(conn, week_id) != snapshot:
            return GENERATED_INPUT_CHANGED
        _replace_schedule(conn, week_id, schedule, "solver")
        _apply_status(conn, week_id, WeekStatus.GENERATED, solver_status)
        return GENERATED_SAVED


def _replace_schedule(conn: sqlite3.Connection, week_id: int, schedule: Schedule, source: str) -> None:
    conn.execute("UPDATE weeks SET schedule_revision = schedule_revision + 1 WHERE id = ?", (week_id,))
    conn.execute("DELETE FROM assignments WHERE week_id = ?", (week_id,))
    conn.execute("DELETE FROM empty_shifts WHERE week_id = ?", (week_id,))
    conn.executemany(
        "INSERT INTO assignments (week_id, day, shift, employee_id, source) VALUES (?, ?, ?, ?, ?)",
        [(week_id, s.day, s.shift.name, emp_id, source) for s, ids in schedule.assignments.items() for emp_id in ids],
    )
    conn.executemany(
        "INSERT INTO empty_shifts (week_id, day, shift, reason) VALUES (?, ?, ?, ?)",
        [(week_id, s.day, s.shift.name, reason) for s, reason in schedule.empty_reasons.items()],
    )


def set_slot(conn: sqlite3.Connection, week_id: int, slot: Slot, employee_ids: list[int],
             reason: str | None = None, today: date | None = None) -> None:
    """Ręczna edycja jednej zmiany przez menadżerkę. Nadpisuje stan, więc historia
    zawsze widzi grafik końcowy. Powód pustej zmiany ustawia wywołujący (cycle).

    Tygodnia, który już minął, nie wolno zmieniać (ScheduleLocked).
    Działa także po publikacji (nagła zmiana): tydzień zostaje PUBLISHED, ale dostaje
    znacznik changed_after_publish, dopóki poprawka nie zostanie ponownie rozesłana.
    """
    _ensure_no_duplicates(slot, employee_ids)
    with _write_tx(conn):
        status = _status_in_tx(conn, week_id, today)
        if status not in (WeekStatus.GENERATED, WeekStatus.PUBLISHED):  # np. grafik właśnie wyczyszczony
            raise StateChanged(f"Tydzień nie ma grafiku do edycji (status {status.value})")
        conn.execute("DELETE FROM assignments WHERE week_id = ? AND day = ? AND shift = ?",
                     (week_id, slot.day, slot.shift.name))
        conn.execute("DELETE FROM empty_shifts WHERE week_id = ? AND day = ? AND shift = ?",
                     (week_id, slot.day, slot.shift.name))
        conn.executemany(
            "INSERT INTO assignments (week_id, day, shift, employee_id, source) VALUES (?, ?, ?, ?, 'manual')",
            [(week_id, slot.day, slot.shift.name, emp_id) for emp_id in employee_ids],
        )
        if reason:
            conn.execute("INSERT INTO empty_shifts (week_id, day, shift, reason) VALUES (?, ?, ?, ?)",
                         (week_id, slot.day, slot.shift.name, reason))
        conn.execute("UPDATE weeks SET schedule_revision = schedule_revision + 1 WHERE id = ?", (week_id,))
        if status is WeekStatus.PUBLISHED:
            conn.execute("UPDATE weeks SET changed_after_publish = 1 WHERE id = ?", (week_id,))


def next_week_scheduled(conn: sqlite3.Connection, week_start: date) -> bool:
    """Czy tydzień po `week_start` ma już grafik (ułożony albo rozesłany)."""
    nxt = (week_start + timedelta(days=7)).isoformat()
    return conn.execute("SELECT 1 FROM weeks WHERE week_start = ? AND status IN ('GENERATED', 'PUBLISHED')",
                        (nxt,)).fetchone() is not None


def clear_schedule(conn: sqlite3.Connection, week_id: int, expected_revision: int,
                   today: date | None = None) -> WeekStatus:
    """Usuwa grafik tygodnia, który jeszcze się nie zaczął; preferencje zostają.

    Tydzień wraca do COLLECTING (można zbierać dalej albo ułożyć grafik od nowa). Rozesłany
    grafik zostaje wycofany (withdrawals + 1): przestaje liczyć się do historii. Numer rozesłanej
    wersji zostaje, więc kolejny rozesłany grafik będzie oznaczony jako poprawiony.
    Zwraca status sprzed czyszczenia. StateChanged, gdy grafik zmienił się od sprawdzenia.
    """
    with _status_errors(), _write_tx(conn):
        row = conn.execute("SELECT status, week_start, schedule_revision FROM weeks WHERE id = ?",
                           (week_id,)).fetchone()
        if row is None:
            raise KeyError(f"Nie ma tygodnia o id {week_id}")
        if date.fromisoformat(row["week_start"]) <= (today or _today()):
            raise ScheduleLocked(f"Tydzień {row['week_start']} już się zaczął, grafiku nie można wyczyścić")
        status = WeekStatus(row["status"])
        if status not in (WeekStatus.GENERATED, WeekStatus.PUBLISHED) or row["schedule_revision"] != expected_revision:
            raise StateChanged("Grafik zmienił się w międzyczasie")
        if next_week_scheduled(conn, date.fromisoformat(row["week_start"])):
            # grafik kolejnego tygodnia był układany z odpoczynkiem po niedzieli tego tygodnia
            raise NextWeekScheduled(row["week_start"])
        conn.execute("DELETE FROM assignments WHERE week_id = ?", (week_id,))
        conn.execute("DELETE FROM empty_shifts WHERE week_id = ?", (week_id,))
        conn.execute(
            "UPDATE weeks SET status = 'COLLECTING', generated_at = NULL, solver_status = NULL,"
            " changed_after_publish = 0, schedule_revision = schedule_revision + 1,"
            " withdrawals = withdrawals + (status = 'PUBLISHED') WHERE id = ?",
            (week_id,),
        )
    return status


def load_schedule(conn: sqlite3.Connection, week_id: int) -> Schedule:
    schedule = Schedule(assignments={s: [] for s in ALL_SLOTS})
    rows = conn.execute("SELECT * FROM assignments WHERE week_id = ? ORDER BY day, shift, employee_id", (week_id,))
    for r in rows:
        schedule.assignments[Slot(r["day"], Shift[r["shift"]])].append(r["employee_id"])
    for r in conn.execute("SELECT * FROM empty_shifts WHERE week_id = ?", (week_id,)):
        schedule.empty_reasons[Slot(r["day"], Shift[r["shift"]])] = r["reason"]
    return schedule


def has_schedule(conn: sqlite3.Connection, week_id: int) -> bool:
    q = "SELECT EXISTS(SELECT 1 FROM assignments WHERE week_id = ?) OR EXISTS(SELECT 1 FROM empty_shifts WHERE week_id = ?)"
    return bool(conn.execute(q, (week_id, week_id)).fetchone()[0])


# --- historia --------------------------------------------------------------------


def _published_week_id(conn: sqlite3.Connection, week_start: date) -> int | None:
    row = conn.execute("SELECT id FROM weeks WHERE week_start = ? AND status = 'PUBLISHED'",
                       (week_start.isoformat(),)).fetchone()
    return row["id"] if row else None


def build_history(conn: sqlite3.Connection, week_start: date) -> History:
    """Skrót historii dla tygodnia zaczynającego się w `week_start`.

    - Liczą się tylko tygodnie PUBLISHED (to, co faktycznie przepracowano, po edycjach).
    - prev_sunday_evening: tylko z tygodnia bezpośrednio poprzedzającego.
    - weekendy: z WEEKEND_HISTORY_WEEKS poprzednich tygodni, tylko aktywni pracownicy.
      Kto miał w tym oknie jakąkolwiek zmianę, dostaje jawny wpis (także 0), przeskalowany
      do pełnego okna, jeśli pracował tylko w części tygodni; kto nie miał żadnej, nie
      dostaje wpisu -> History.weekend_count liczy mu średnią zespołu.
    """
    prev_id = _published_week_id(conn, week_start - timedelta(days=7))
    prev_sunday_evening: frozenset[int] = frozenset()
    if prev_id is not None:
        rows = conn.execute("SELECT employee_id FROM assignments WHERE week_id = ? AND day = 6 AND shift = 'EVENING'",
                            (prev_id,))
        prev_sunday_evening = frozenset(r["employee_id"] for r in rows)

    window = [_published_week_id(conn, week_start - timedelta(days=7 * k)) for k in range(1, WEEKEND_HISTORY_WEEKS + 1)]
    window_ids = [w for w in window if w is not None]
    counts: dict[int, int] = {}
    if window_ids:
        marks = ",".join("?" * len(window_ids))
        weekend_days = ", ".join(str(d) for d in WEEKEND_DAYS)
        rows = conn.execute(
            f"SELECT a.employee_id,"
            f"       SUM(CASE WHEN a.day IN ({weekend_days}) THEN 1 ELSE 0 END) AS weekend,"
            f"       COUNT(DISTINCT a.week_id) AS weeks_worked"
            f"  FROM assignments a JOIN employees e ON e.id = a.employee_id"
            f" WHERE a.week_id IN ({marks}) AND e.active = 1"
            f" GROUP BY a.employee_id",
            window_ids,
        )
        # Normalizacja: kto pracował tylko w części okna (np. nowy od tygodnia -1), ma liczbę
        # przeskalowaną do pełnego okna, żeby nie wyglądał na "niedociążonego" weekendami.
        counts = {r["employee_id"]: round(r["weekend"] * len(window_ids) / r["weeks_worked"]) for r in rows}
    return History(prev_sunday_evening=prev_sunday_evening, weekend_shift_counts=counts)
