"""Cykl tygodnia: jedyne miejsce reguł procesu (kto i kiedy może co zrobić).

DRAFT --start_collecting--> COLLECTING --(wszyscy odpowiedzieli / close_and_generate)--> GENERATED
GENERATED --regenerate (z potwierdzeniem)--> GENERATED
GENERATED --publish--> PUBLISHED --edit_slot--> PUBLISHED + needs_resend --publish--> PUBLISHED (wersja + 1)

Cykl nie wysyła wiadomości. Zwraca, komu wysłać (employee_id -> chat_id); wysyła panel albo bot.
Panel, bot i preferencje ręczne wołają tylko te funkcje.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field, replace
from datetime import date, timedelta

from grafik import db, stats
from grafik.config import Settings
from grafik.domain import (
    NOTE_MAX_CHARS,
    STAFF_PER_SHIFT,
    Employee,
    Preferences,
    Schedule,
    Shift,
    Slot,
    WeekStatus,
    upcoming_week_start,
)
from grafik.rules import Rule, Severity, Violation, blocking_violations, validate
from grafik.solver import SolveResult, solve

MANUAL_GAP_REASON = "ręczna zmiana menadżerki"
MAX_GENERATE_ATTEMPTS = 3  # ponowne liczenie, gdy ktoś odpowie w trakcie pracy solvera

# nazwy akcji, które panel może pokazać jako przyciski
START_COLLECTING = "start_collecting"
SUBMIT_PREFERENCES = "submit_preferences"
CLOSE_AND_GENERATE = "close_and_generate"
REGENERATE = "regenerate"
EDIT = "edit"
PUBLISH = "publish"
CLEAR = "clear"

NEXT_WEEK_SCHEDULED = "Kolejny tydzień ma już grafik – najpierw wyczyść tamten"
ALREADY_SUBMITTED = "Preferencje na ten tydzień zostały już wysłane"


class CycleError(Exception):
    """Akcja niedozwolona w obecnym stanie. Komunikat po polsku, do pokazania użytkownikowi."""


class NoteTooLong(CycleError):
    """Uwaga przekracza NOTE_MAX_CHARS (można ją poprawić i spróbować ponownie)."""


@dataclass
class GenerateOutcome:
    generated: bool
    message: str
    result: SolveResult | None = None


@dataclass
class SubmitOutcome:
    auto_generate: GenerateOutcome | None = None  # wypełnione, gdy odpowiedź była ostatnią brakującą
    note: str = ""  # zapisana uwaga


@dataclass
class ClearOutcome:
    was_published: bool
    recipients: dict[int, int] = field(default_factory=dict)  # komu wysłać informację o wycofaniu


@dataclass
class PublishOutcome:
    published: bool
    version: int = 0
    recipients: dict[int, int] = field(default_factory=dict)  # employee_id -> chat_id
    violations: list[Violation] = field(default_factory=list)  # blokujące, gdy brak potwierdzenia
    is_correction: bool = False  # ponowne rozesłanie po poprawce


@dataclass
class WeekOverview:
    week: db.Week
    employees: list[Employee]
    preferences: dict[int, Preferences]
    responded: list[int]
    missing: list[int]
    schedule: Schedule | None
    violations: list[Violation]
    hours: dict[int, int]
    weekend_shifts: dict[int, int]
    actions: set[str]

    @property
    def hard_violations(self) -> list[Violation]:
        return [v for v in self.violations if v.severity is Severity.HARD]

    @property
    def soft_violations(self) -> list[Violation]:
        return [v for v in self.violations if v.severity is Severity.SOFT]


# --- pomocnicze ------------------------------------------------------------------


def _week(conn: sqlite3.Connection, week_id: int) -> db.Week:
    try:
        return db.get_week_by_id(conn, week_id)
    except KeyError as exc:
        raise CycleError("Nie ma takiego tygodnia") from exc


def _is_past(week: db.Week, today: date | None = None) -> bool:
    return week.week_start + timedelta(days=7) <= (today or db._today())


def _require(week: db.Week, allowed: set[WeekStatus], message: str) -> None:
    if week.status not in allowed:
        raise CycleError(message)


def planned_week(conn: sqlite3.Connection, today: date | None = None) -> db.Week:
    """Najbliższy tydzień do zaplanowania (od najbliższego poniedziałku)."""
    return db.get_or_create_week(conn, upcoming_week_start(today or db._today()))


def working_week(conn: sqlite3.Connection, today: date | None = None) -> db.Week:
    """Tydzień, nad którym menadżerka teraz pracuje: najwcześniejszy nierozesłany od najbliższego
    poniedziałku wzwyż. Gdy wszystkie są rozesłane – ostatni z nich (stamtąd tworzy się kolejny)."""
    planned = planned_week(conn, today)
    weeks = db.weeks_from(conn, planned.week_start)
    return next((w for w in weeks if w.status is not WeekStatus.PUBLISHED), weeks[-1])


def can_plan_next(conn: sqlite3.Connection, week: db.Week, today: date | None = None) -> bool:
    nxt = db.get_week(conn, week.week_start + timedelta(days=7))
    return week.status is WeekStatus.PUBLISHED and not _is_past(week, today) and nxt is None


def plan_next_week(conn: sqlite3.Connection, week_id: int) -> db.Week:
    """Po rozesłaniu grafiku można od razu zacząć kolejny tydzień (nowy tydzień w stanie DRAFT)."""
    week = _week(conn, week_id)
    if _is_past(week):
        raise CycleError("Ten tydzień już minął")
    _require(week, {WeekStatus.PUBLISHED}, "Kolejny tydzień można zaplanować dopiero po rozesłaniu grafiku")
    return db.get_or_create_week(conn, week.week_start + timedelta(days=7))


# --- zbieranie preferencji -------------------------------------------------------


def start_collecting(conn: sqlite3.Connection, week_id: int) -> dict[int, int]:
    """DRAFT -> COLLECTING. Zwraca odbiorców siatki preferencji (powiązani z Telegramem)."""
    week = _week(conn, week_id)
    if _is_past(week):
        raise CycleError("Ten tydzień już minął")
    if not db.transition(conn, week_id, {WeekStatus.DRAFT}, WeekStatus.COLLECTING):
        raise CycleError("Zbieranie preferencji można rozpocząć tylko dla nowego tygodnia")
    return db.telegram_chat_ids(conn)


def submit_preferences(conn: sqlite3.Connection, week_id: int, prefs: Preferences,
                       settings: Settings, use_note_draft: bool = False) -> SubmitOutcome:
    """Jednorazowe wysłanie preferencji. Gdy odpowiedzą wszyscy aktywni, grafik generuje się sam.

    `use_note_draft` (bot): uwaga ze szkicu, odczytana w tej samej transakcji co zapis.
    """
    week = _week(conn, week_id)
    if _is_past(week):
        raise CycleError("Ten tydzień już minął")
    _require(week, {WeekStatus.COLLECTING}, "Zbieranie preferencji jest zamknięte")
    if not db.is_active(conn, prefs.employee_id):
        raise CycleError("Nieznany lub nieaktywny pracownik")
    if len(prefs.note) > NOTE_MAX_CHARS:
        raise NoteTooLong(f"Uwaga może mieć najwyżej {NOTE_MAX_CHARS} znaków")
    try:
        # status sprawdzany ponownie w transakcji zapisu: odpowiedź nie trafi do zamkniętego tygodnia
        note = db.save_preferences(conn, week_id, prefs, require_status=WeekStatus.COLLECTING,
                                   use_note_draft=use_note_draft)
    except db.PreferencesAlreadySubmitted as exc:
        raise CycleError("Preferencje na ten tydzień zostały już wysłane") from exc
    except (db.StateChanged, db.ScheduleLocked) as exc:
        raise CycleError("Zbieranie preferencji jest zamknięte") from exc
    except ValueError as exc:
        raise CycleError(str(exc)) from exc

    if not missing_responses(conn, week_id):
        try:
            return SubmitOutcome(auto_generate=_generate(conn, week, settings, {WeekStatus.COLLECTING}), note=note)
        except CycleError as exc:
            # odpowiedź jest zapisana; grafik wygeneruje menadżerka, gdy usunie przeszkodę
            return SubmitOutcome(auto_generate=GenerateOutcome(generated=False, message=str(exc)), note=note)
    return SubmitOutcome(note=note)


# --- konto Telegram ---------------------------------------------------------------


def linkable_employees(conn: sqlite3.Connection) -> list[Employee]:
    """Aktywni pracownicy bez powiązanego konta (do wyboru w bocie)."""
    linked = db.telegram_chat_ids(conn)
    return [e for e in db.list_employees(conn) if e.id not in linked]


def request_link(conn: sqlite3.Connection, telegram_user_id: int, chat_id: int, username: str | None,
                 employee_id: int) -> Employee:
    """Pracownik wybrał w bocie swoje nazwisko: prośba czeka na potwierdzenie menadżerki."""
    if (me := db.employee_by_telegram(conn, telegram_user_id)) is not None:
        raise CycleError(f"To konto jest już powiązane: {me.name}")
    employee = db.get_employee(conn, employee_id)
    if employee is None or not db.is_active(conn, employee_id):
        raise CycleError("Nie ma takiej osoby. Wyślij /start, żeby zobaczyć aktualną listę.")
    if employee_id in db.telegram_chat_ids(conn):
        raise CycleError("Ta osoba ma już powiązane konto. Jeśli to pomyłka, zgłoś się do menadżerki.")
    try:
        db.create_link_request(conn, telegram_user_id, chat_id, username, employee_id)
    except ValueError as exc:
        raise CycleError(str(exc)) from exc
    return employee


def unlink_telegram(conn: sqlite3.Connection, employee_id: int) -> int:
    """Menadżerka odłącza konto Telegram. Zwraca chat_id, żeby bot mógł o tym poinformować."""
    if not db.is_active(conn, employee_id):
        raise CycleError("Nie ma takiego aktywnego pracownika")
    chat = db.unlink_telegram(conn, employee_id)
    if chat is None:
        raise CycleError("Ten pracownik nie ma powiązanego konta Telegram")
    return chat


# --- preferencje w bocie ------------------------------------------------------------


def open_week_for(conn: sqlite3.Connection, employee_id: int, today: date | None = None) -> db.Week | None:
    """Tydzień, na który ta osoba może teraz wysłać preferencje (zbieranie trwa, jeszcze nie odpowiedziała)."""
    today = today or db._today()
    for week in db.weeks_from(conn, today - timedelta(days=today.weekday())):
        if week.status is WeekStatus.COLLECTING and submission_blocker(conn, week.id, employee_id, today) is None:
            return week
    return None


def submission_blocker(conn: sqlite3.Connection, week_id: int, employee_id: int,
                       today: date | None = None) -> str | None:
    """Dlaczego ta osoba nie może teraz wysłać preferencji na ten tydzień (None = może)."""
    try:
        week = db.get_week_by_id(conn, week_id)
    except KeyError:
        return "Nie ma takiego tygodnia"
    if _is_past(week, today) or week.status is not WeekStatus.COLLECTING:
        return "Zbieranie preferencji jest zamknięte"
    if not db.is_active(conn, employee_id):
        return "Nieznany lub nieaktywny pracownik"
    if employee_id in db.load_preferences(conn, week_id):
        return ALREADY_SUBMITTED
    return None


def save_note_draft(conn: sqlite3.Connection, week_id: int, employee_id: int, note: str) -> str:
    """Uwaga wpisana w bocie przed wysłaniem siatki. Zwraca zapisaną (przyciętą z białych znaków) treść."""
    if (reason := submission_blocker(conn, week_id, employee_id)) is not None:
        raise CycleError(reason)
    note = " ".join(note.split())
    if len(note) > NOTE_MAX_CHARS:
        raise NoteTooLong(f"Uwaga może mieć najwyżej {NOTE_MAX_CHARS} znaków (masz {len(note)})")
    db.save_note_draft(conn, week_id, employee_id, note)
    return note


def reminder_recipients(conn: sqlite3.Connection, week_id: int) -> dict[int, int]:
    """Powiązani z Telegramem, którzy jeszcze nie odpowiedzieli (employee_id -> chat_id)."""
    week = _week(conn, week_id)
    if _is_past(week) or week.status is not WeekStatus.COLLECTING:
        raise CycleError("Przypomnieć można tylko w trakcie zbierania preferencji")
    missing = set(missing_responses(conn, week_id))
    return {eid: chat for eid, chat in db.telegram_chat_ids(conn).items() if eid in missing}


# co pokazać pracownikowi na prośbę o grafik (powód zamiast grafiku)
NOT_PUBLISHED = "not_published"
BEING_CORRECTED = "being_corrected"


def visible_schedule(conn: sqlite3.Connection, week_start: date,
                     today: date | None = None) -> tuple[db.Week | None, str | None]:
    """Grafik, który pracownik może zobaczyć na dany tydzień: (tydzień, None) albo (None, powód).

    Pokazujemy tylko rozesłaną wersję. Gdy menadżerka poprawia grafik po rozesłaniu
    (needs_resend), zmiany są zapisane w miejscu, więc starej wersji nie ma: powód BEING_CORRECTED.
    """
    week = db.get_week(conn, week_start)
    if week is None or week.status is not WeekStatus.PUBLISHED or _is_past(week, today):
        return None, NOT_PUBLISHED
    if week.needs_resend:
        return None, BEING_CORRECTED
    return week, None


def resend_recipients(conn: sqlite3.Connection, week_id: int) -> dict[int, int]:
    """Ponowne wysłanie tej samej, już rozesłanej wersji (np. komuś nie dotarło). Bez zmiany wersji."""
    week = _week(conn, week_id)
    if _is_past(week):
        raise CycleError("Ten tydzień już minął")
    _require(week, {WeekStatus.PUBLISHED}, "Ponownie wysłać można tylko rozesłany grafik")
    if week.needs_resend:
        raise CycleError("Grafik ma nierozesłane poprawki – roześlij poprawiony grafik")
    return db.telegram_chat_ids(conn)


def missing_responses(conn: sqlite3.Connection, week_id: int) -> list[int]:
    """Aktywni pracownicy, którzy jeszcze nie odpowiedzieli."""
    responded = db.load_preferences(conn, week_id)
    return [e.id for e in db.list_employees(conn) if e.id not in responded]


# --- generowanie -----------------------------------------------------------------


def close_and_generate(conn: sqlite3.Connection, week_id: int, settings: Settings) -> GenerateOutcome:
    """Zamknięcie zbierania i grafik mimo braków. Brak odpowiedzi = dostępny."""
    week = _week(conn, week_id)
    _require(week, {WeekStatus.COLLECTING}, "Grafik można wygenerować tylko w trakcie zbierania preferencji")
    return _generate(conn, week, settings, {WeekStatus.COLLECTING})


def regenerate(conn: sqlite3.Connection, week_id: int, settings: Settings, confirm: bool = False) -> GenerateOutcome:
    """Ponowne ułożenie grafiku (np. po zmianie limitów). Nadpisuje ręczne poprawki."""
    week = _week(conn, week_id)
    _require(week, {WeekStatus.GENERATED}, "Ponownie wygenerować można tylko nieopublikowany grafik")
    if not confirm:
        raise CycleError("Ponowne generowanie nadpisze ręczne poprawki: potwierdź operację")
    return _generate(conn, week, settings, {WeekStatus.GENERATED})


def _generate(conn: sqlite3.Connection, week: db.Week, settings: Settings,
              expected: set[WeekStatus]) -> GenerateOutcome:
    if _is_past(week):
        raise CycleError("Ten tydzień już minął")
    for _ in range(MAX_GENERATE_ATTEMPTS):
        # sprawdzane przy każdej próbie: poprzedni tydzień mógł zostać wyczyszczony w trakcie liczenia
        prev = db.get_week(conn, week.week_start - timedelta(days=7))
        # Trwający, nieopublikowany poprzedni tydzień blokuje (11 h na przełomie tygodni).
        # Miniony nieopublikowany jest zamknięty na stałe i liczy się jak pusty: nie blokuje.
        if prev is not None and prev.status is not WeekStatus.PUBLISHED and not _is_past(prev):
            raise CycleError(
                f"Najpierw opublikuj grafik na tydzień od {prev.week_start.isoformat()} "
                "(potrzebny do zasady 11 h odpoczynku na przełomie tygodni)"
            )
        snapshot = db.input_snapshot(conn, week.id)
        employees = db.list_employees(conn)
        preferences = db.load_preferences(conn, week.id)
        history = db.build_history(conn, week.week_start)
        result = solve(employees, preferences, history, time_limit_s=settings.solver_time_limit_s)
        if not result.usable:
            reason = next(iter(result.schedule.empty_reasons.values()), result.status)
            raise CycleError(f"Nie udało się ułożyć grafiku: {reason}. Spróbuj ponownie.")
        try:
            saved = db.save_generated_schedule(conn, week.id, result.schedule, expected, result.status,
                                               snapshot=snapshot)
        except db.ScheduleLocked as exc:
            raise CycleError("Ten tydzień już minął") from exc
        if saved == db.GENERATED_SAVED:
            return GenerateOutcome(generated=True, message="Grafik wygenerowany", result=result)
        if saved == db.GENERATED_STATE_CHANGED:
            current = _week(conn, week.id).status
            message = ("Grafik został już opublikowany" if current is WeekStatus.PUBLISHED
                       else "Grafik został już wygenerowany")
            return GenerateOutcome(generated=False, message=message, result=result)
        # GENERATED_INPUT_CHANGED: ktoś odpowiedział w trakcie liczenia -> liczymy jeszcze raz
    raise CycleError("Odpowiedzi zmieniały się w trakcie układania grafiku. Spróbuj ponownie.")


# --- edycja i publikacja ---------------------------------------------------------


def edit_slot(conn: sqlite3.Connection, week_id: int, slot: Slot, employee_ids: list[int],
              reason: str | None = None) -> list[Violation]:
    """Ręczna zmiana jednej zmiany. Zwraca wszystkie naruszenia reguł w tygodniu (ostrzeżenia)."""
    week = _week(conn, week_id)
    _require(week, {WeekStatus.GENERATED, WeekStatus.PUBLISHED}, "Grafik można edytować dopiero po wygenerowaniu")
    if len(set(employee_ids)) < STAFF_PER_SHIFT and not (reason and reason.strip()):
        reason = MANUAL_GAP_REASON
    elif len(set(employee_ids)) >= STAFF_PER_SHIFT:
        reason = None
    try:
        db.set_slot(conn, week_id, slot, employee_ids, reason=reason)
    except db.ScheduleLocked as exc:
        raise CycleError(str(exc)) from exc
    except db.StateChanged as exc:
        raise CycleError("Grafik został w międzyczasie wyczyszczony – odśwież stronę") from exc
    except ValueError as exc:
        raise CycleError(str(exc)) from exc
    violations = _violations(conn, _week(conn, week_id))
    if slot == Slot(6, Shift.EVENING):
        violations += _next_week_rest_violations(conn, week)
    return violations


def _next_week_rest_violations(conn: sqlite3.Connection, week: db.Week) -> list[Violation]:
    """Zmiana Nd 15-23 może złamać 11 h odpoczynku z poniedziałkiem następnego tygodnia.

    Następnego tygodnia nie zmieniamy (może być już rozesłany): tylko ostrzegamy.
    """
    nxt = db.get_week(conn, week.week_start + timedelta(days=7))
    if nxt is None:
        return []
    return [
        replace(v, message=f"Następny tydzień ({nxt.week_start.isoformat()}): {v.message}")
        for v in _violations(conn, nxt)
        if v.rule is Rule.REST_11H
    ]


def publish(conn: sqlite3.Connection, week_id: int, acknowledge_violations: bool = False) -> PublishOutcome:
    """Rozesłanie grafiku albo jego poprawionej wersji.

    Przy naruszeniach blokujących (np. ręczny przydział mimo "nie mogę") wymaga
    potwierdzenia: bez niego zwraca listę naruszeń i nic nie publikuje.
    """
    week = _week(conn, week_id)
    if _is_past(week):
        raise CycleError("Ten tydzień już minął")
    is_resend = week.status is WeekStatus.PUBLISHED
    # poprawka: ponowne rozesłanie albo pierwsza publikacja po wycofaniu (pracownicy znali wcześniejszą wersję)
    is_correction = is_resend or week.published_version > 0
    if is_resend and not week.needs_resend:
        raise CycleError("Grafik jest już rozesłany i nie ma nowych zmian")
    _require(week, {WeekStatus.GENERATED, WeekStatus.PUBLISHED}, "Najpierw wygeneruj grafik")

    blocking = blocking_violations(_violations(conn, week))
    if blocking and not acknowledge_violations:
        return PublishOutcome(published=False, violations=blocking)

    # publikujemy dokładnie tę wersję grafiku, którą sprawdziliśmy (schedule_revision);
    # ponowne rozesłanie przejdzie tylko raz (transition sprawdza changed_after_publish)
    if not db.transition(conn, week_id, {week.status}, WeekStatus.PUBLISHED,
                         expected_revision=week.schedule_revision):
        current = _week(conn, week_id)
        if current.status is WeekStatus.PUBLISHED and not current.needs_resend:
            raise CycleError("Grafik jest już rozesłany i nie ma nowych zmian")
        raise CycleError("Grafik zmienił się w międzyczasie: sprawdź go i opublikuj ponownie")
    after = _week(conn, week_id)
    return PublishOutcome(
        published=True,
        version=after.published_version,
        recipients=db.telegram_chat_ids(conn),
        is_correction=is_correction,
    )


def image_version(week: db.Week) -> dict:
    """Wersja na obrazku: rozesłana albo ta, która zaraz zostanie rozesłana."""
    if week.status is WeekStatus.PUBLISHED and not week.needs_resend:
        return {"version": max(1, week.published_version), "corrected": week.published_version > 1}
    nxt = week.published_version + 1
    return {"version": nxt, "corrected": nxt > 1}


def clear_schedule(conn: sqlite3.Connection, week_id: int) -> ClearOutcome:
    """Usuwa grafik tygodnia, który jeszcze się nie zaczął. Preferencje zostają, tydzień wraca
    do zbierania. Rozesłany grafik jest wycofywany: zwracamy, komu wysłać o tym informację."""
    week = _week(conn, week_id)
    if not _not_started(week):
        raise CycleError("Ten tydzień już się zaczął – grafik można tylko poprawiać")
    _require(week, {WeekStatus.GENERATED, WeekStatus.PUBLISHED}, "Ten tydzień nie ma grafiku do wyczyszczenia")
    try:
        # blokadę „kolejny tydzień ma już grafik” sprawdza baza w transakcji czyszczenia
        previous = db.clear_schedule(conn, week_id, expected_revision=week.schedule_revision)
    except db.NextWeekScheduled as exc:
        raise CycleError(NEXT_WEEK_SCHEDULED) from exc
    except (db.StateChanged, db.ScheduleLocked) as exc:
        raise CycleError("Grafik zmienił się w międzyczasie: sprawdź go i spróbuj ponownie") from exc
    was_published = previous is WeekStatus.PUBLISHED
    return ClearOutcome(was_published=was_published,
                        recipients=db.telegram_chat_ids(conn) if was_published else {})


def _not_started(week: db.Week, today: date | None = None) -> bool:
    return week.week_start > (today or db._today())


# --- podgląd ---------------------------------------------------------------------


def _violations(conn: sqlite3.Connection, week: db.Week) -> list[Violation]:
    if not db.has_schedule(conn, week.id):
        return []
    return validate(
        db.load_schedule(conn, week.id),
        db.list_employees(conn),
        db.load_preferences(conn, week.id),
        db.build_history(conn, week.week_start),
    )


def available_actions(week: db.Week, today: date | None = None) -> set[str]:
    if _is_past(week, today):
        return set()
    match week.status:
        case WeekStatus.DRAFT:
            return {START_COLLECTING}
        case WeekStatus.COLLECTING:
            return {SUBMIT_PREFERENCES, CLOSE_AND_GENERATE}
        case WeekStatus.GENERATED:
            actions = {REGENERATE, EDIT, PUBLISH}
        case WeekStatus.PUBLISHED:
            actions = {EDIT, PUBLISH} if week.needs_resend else {EDIT}
        case _:
            return set()
    if _not_started(week, today):
        actions.add(CLEAR)
    return actions


def week_overview(conn: sqlite3.Connection, week_id: int) -> WeekOverview:
    """Wszystko, czego potrzebuje ekran tygodnia w panelu."""
    week = _week(conn, week_id)
    employees = db.list_employees(conn)
    preferences = db.load_preferences(conn, week_id)
    schedule = db.load_schedule(conn, week_id) if db.has_schedule(conn, week_id) else None
    return WeekOverview(
        week=week,
        employees=employees,
        preferences=preferences,
        responded=[e.id for e in employees if e.id in preferences],
        missing=[e.id for e in employees if e.id not in preferences],
        schedule=schedule,
        violations=_violations(conn, week),
        hours={e.id: schedule.hours_of(e.id) if schedule else 0 for e in employees},
        weekend_shifts={e.id: schedule.weekend_shifts_of(e.id) if schedule else 0 for e in employees},
        actions=_actions_with_neighbours(conn, week),
    )


def _actions_with_neighbours(conn: sqlite3.Connection, week: db.Week) -> set[str]:
    """available_actions + to, czego nie widać z samego tygodnia: CLEAR znika, gdy kolejny tydzień
    ma już grafik (clear_schedule i tak by to odrzuciło)."""
    actions = available_actions(week)
    if db.next_week_scheduled(conn, week.week_start):
        actions.discard(CLEAR)
    return actions


def month_overview(conn: sqlite3.Connection, year: int, month: int) -> stats.MonthStats:
    """Statystyki miesiąca z rozesłanych grafików (stan końcowy po poprawkach).
    Aktywni zawsze, nieaktywni tylko wtedy, gdy w tym miesiącu pracowali."""
    first, last = stats.month_bounds(year, month)
    weeks = [
        stats.WeekData(w.week_start, db.load_schedule(conn, w.id), db.load_preferences(conn, w.id))
        for w in db.published_weeks_between(conn, first, last)
    ]
    active = {e.id for e in db.list_employees(conn)}
    return stats.monthly_stats(year, month, db.list_employees(conn, active_only=False), weeks, active)
