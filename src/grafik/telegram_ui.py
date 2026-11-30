"""Czyste funkcje bota: callback_data, klawiatury i teksty. Bez I/O, więc łatwe do testowania.

Siatka działa jak „pędzel”: w górnym wierszu wybiera się stan (mogę / wolę nie / nie mogę),
a kliknięcie zmiany albo dnia ustawia ten stan. Ponowne kliknięcie tym samym pędzlem wraca do ✅.

Stan siatki jest zapisany w samym callback_data: cyfra pędzla + 14 cyfr siatki (kolejność
ALL_SLOTS). Bot nie trzyma więc szkicu siatki ani w pamięci, ani w bazie, a siatka działa
też po restarcie aplikacji. Telegram dopuszcza do 64 bajtów callback_data.
Ograniczenie: każdy przycisk niesie stan sprzed kliknięcia, więc dwa bardzo szybkie kliknięcia
(zanim klawiatura się odświeży) mogą zgubić pierwsze zaznaczenie. „Wyślij” zawsze wysyła
siatkę widoczną na ekranie, więc pracownik nie wyśle czegoś innego, niż widzi.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from grafik.domain import ALL_SLOTS, DAY_NAMES, NOTE_MAX_CHARS, Availability, Employee, Preferences, Shift
from grafik.render import week_title

CALLBACK_MAX_BYTES = 64

STATES = (Availability.CAN, Availability.PREFER_NOT, Availability.CANNOT)  # cyfry 0, 1, 2
ICONS = {Availability.CAN: "✅", Availability.PREFER_NOT: "🟡", Availability.CANNOT: "❌"}
LABELS = {Availability.CAN: "mogę", Availability.PREFER_NOT: "wolę nie", Availability.CANNOT: "nie mogę"}
SHIFT_LABELS = {Shift.MORNING: "7–15", Shift.EVENING: "15–23"}
EMPTY_GRID = "0" * len(ALL_SLOTS)
CAN = "0"
DEFAULT_BRUSH = "2"  # domyślnie wszystko jest ✅, więc zwykle zaznacza się „nie mogę”
NOOP = "x"


# --- callback_data ---------------------------------------------------------------


@dataclass(frozen=True)
class Paint:
    """Kliknięcie zmiany: ustaw jej stan pędzla."""

    week_id: int
    index: int  # pozycja w ALL_SLOTS
    brush: str
    grid: str  # stan siatki przed kliknięciem


@dataclass(frozen=True)
class PaintDay:
    """Kliknięcie dnia: ustaw obie zmiany tego dnia."""

    week_id: int
    day: int
    brush: str
    grid: str


@dataclass(frozen=True)
class PickBrush:
    week_id: int
    brush: str
    grid: str


@dataclass(frozen=True)
class AddNote:
    week_id: int
    brush: str
    grid: str  # siatka wraca w nowej wiadomości po wpisaniu uwagi


@dataclass(frozen=True)
class Submit:
    week_id: int
    grid: str


@dataclass(frozen=True)
class ChooseName:
    employee_id: int


@dataclass(frozen=True)
class Noop:
    pass


Callback = Paint | PaintDay | PickBrush | AddNote | Submit | ChooseName | Noop


def is_grid(code: str) -> bool:
    return len(code) == len(ALL_SLOTS) and all(c in "012" for c in code)


def is_brush(code: str) -> bool:
    return len(code) == 1 and code in "012"


def paint_data(week_id: int, index: int, brush: str, grid: str) -> str:
    return f"g:{week_id}:{index}:{brush}{grid}"


def day_data(week_id: int, day: int, brush: str, grid: str) -> str:
    return f"d:{week_id}:{day}:{brush}{grid}"


def brush_data(week_id: int, brush: str, grid: str) -> str:
    return f"b:{week_id}:{brush}{grid}"


def note_data(week_id: int, brush: str, grid: str) -> str:
    return f"n:{week_id}:{brush}{grid}"


def submit_data(week_id: int, grid: str) -> str:
    return f"s:{week_id}:{grid}"


def name_data(employee_id: int) -> str:
    return f"l:{employee_id}"


def _id(text: str) -> int | None:
    return int(text) if text.isascii() and text.isdigit() and len(text) <= 12 else None


def _state(text: str) -> tuple[str, str] | None:
    """'b' + 14 cyfr siatki -> (pędzel, siatka)."""
    brush, grid = text[:1], text[1:]
    return (brush, grid) if is_brush(brush) and is_grid(grid) else None


def parse_callback(data: str | None) -> Callback | None:
    """callback_data -> akcja. Cokolwiek nieznanego lub uszkodzonego daje None (nigdy wyjątek)."""
    if not data or len(data.encode()) > CALLBACK_MAX_BYTES:
        return None
    if data == NOOP:
        return Noop()
    kind, _, rest = data.partition(":")
    parts = rest.split(":")
    match kind, parts:
        case "g", [week, index, state]:
            w, i, st = _id(week), _id(index), _state(state)
            if w is not None and i is not None and i < len(ALL_SLOTS) and st:
                return Paint(w, i, *st)
        case "d", [week, day, state]:
            w, d, st = _id(week), _id(day), _state(state)
            if w is not None and d is not None and d < len(DAY_NAMES) and st:
                return PaintDay(w, d, *st)
        case "b", [week, state]:
            if (w := _id(week)) is not None and (st := _state(state)):
                return PickBrush(w, *st)
        case "n", [week, state]:
            if (w := _id(week)) is not None and (st := _state(state)):
                return AddNote(w, *st)
        case "s", [week, grid]:
            if (w := _id(week)) is not None and is_grid(grid):
                return Submit(w, grid)
        case "l", [employee]:
            if (e := _id(employee)) is not None:
                return ChooseName(e)
    return None


# --- siatka ----------------------------------------------------------------------


def paint(grid: str, index: int, brush: str) -> str:
    """Ustawia zmianę na stan pędzla; ta sama zmiana kliknięta tym samym pędzlem wraca do ✅."""
    value = CAN if grid[index] == brush else brush
    return grid[:index] + value + grid[index + 1:]


def paint_day(grid: str, day: int, brush: str) -> str:
    """Ustawia obie zmiany dnia; gdy obie już mają stan pędzla, wracają do ✅."""
    indexes = [i for i, slot in enumerate(ALL_SLOTS) if slot.day == day]
    value = CAN if all(grid[i] == brush for i in indexes) else brush
    cells = list(grid)
    for i in indexes:
        cells[i] = value
    return "".join(cells)


def grid_to_availability(grid: str) -> dict:
    return {slot: STATES[int(c)] for slot, c in zip(ALL_SLOTS, grid, strict=True)}


def to_preferences(employee_id: int, grid: str, note: str = "") -> Preferences:
    return Preferences(employee_id=employee_id, grid=grid_to_availability(grid), note=note)


def _day_label(week_start: date, day: int) -> str:
    d = week_start + timedelta(days=day)
    return f"{DAY_NAMES[day]} {d.day}.{d.month:02d}"


def grid_keyboard(week_id: int, week_start: date, grid: str, brush: str = DEFAULT_BRUSH,
                  has_note: bool = False) -> InlineKeyboardMarkup:
    """Wiersz pędzli, 7 wierszy [dzień | 7–15 | 15–23] i wiersz akcji [uwaga | wyślij]."""
    brushes = []
    for code, state in enumerate(STATES):
        label = f"{ICONS[state]} {LABELS[state]}"
        brushes.append(InlineKeyboardButton(f"• {label} •" if str(code) == brush else label,
                                            callback_data=brush_data(week_id, str(code), grid)))
    rows = [brushes]
    for day in range(len(DAY_NAMES)):
        row = [InlineKeyboardButton(_day_label(week_start, day), callback_data=day_data(week_id, day, brush, grid))]
        for index, slot in enumerate(ALL_SLOTS):
            if slot.day == day:
                state = STATES[int(grid[index])]
                row.append(InlineKeyboardButton(f"{SHIFT_LABELS[slot.shift]} {ICONS[state]}",
                                                callback_data=paint_data(week_id, index, brush, grid)))
        rows.append(row)
    rows.append([
        InlineKeyboardButton("📝 Zmień uwagę" if has_note else "📝 Dodaj uwagę",
                             callback_data=note_data(week_id, brush, grid)),
        InlineKeyboardButton("📨 Wyślij", callback_data=submit_data(week_id, grid)),
    ])
    return InlineKeyboardMarkup(rows)


def _title(week_start: date) -> str:
    return week_title(week_start).replace("Grafik", "Preferencje na", 1)


def grid_text(week_start: date, note: str = "", reminder: bool = False) -> str:
    """Treść wiadomości z siatką. Przypomnienie to sam tytuł."""
    title = f"<b>{escape(_title(week_start))}</b>"
    if reminder:
        return title
    lines = [title, "Wybierz stan u góry, potem klikaj zmiany lub dni."]
    if note:
        lines.append(f"Uwaga: „{escape(note)}”")
    return "\n".join(lines)


def summary_text(week_start: date, grid: str, note: str = "") -> str:
    """Treść po wysłaniu: tylko zmiany inne niż ✅ (reszta to „mogę”)."""
    states = grid_to_availability(grid)
    lines = [f"✅ <b>Wysłano: {escape(_title(week_start))}</b>"]
    for day in range(len(DAY_NAMES)):
        cells = [f"{SHIFT_LABELS[s.shift]} {ICONS[states[s]]}" for s in ALL_SLOTS
                 if s.day == day and states[s] is not Availability.CAN]
        if cells:
            lines.append(f"{_day_label(week_start, day)}: " + " · ".join(cells))
    if len(lines) == 1:
        lines.append("Wszystkie zmiany: ✅")
    if note:
        lines.append(f"Uwaga: „{escape(note)}”")
    return "\n".join(lines)


def note_prompt() -> str:
    return f"Napisz uwagę (do {NOTE_MAX_CHARS} znaków). /anuluj – bez zmian."


# --- powiązanie konta ------------------------------------------------------------


def names_keyboard(employees: list[Employee]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(e.name, callback_data=name_data(e.id))] for e in employees])


def escape(text: str) -> str:
    """Tekst użytkownika w wiadomości HTML Telegrama."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
