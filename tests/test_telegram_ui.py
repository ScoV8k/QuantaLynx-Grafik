"""Testy czystych funkcji bota (src/grafik/telegram_ui.py): callback_data, siatka z pędzlem, teksty.

Bez Telegrama i bez bazy.
"""

from __future__ import annotations

import re
from datetime import date

import pytest

from grafik import telegram_ui as ui
from grafik.domain import ALL_SLOTS, DAY_NAMES, Availability, Employee, Shift, Slot

WEEK = date(2026, 12, 7)
GRID = "01201201201201"  # wszystkie trzy stany, różne na sąsiednich zmianach
MAX_ID = 10**12 - 1  # najdłuższy identyfikator akceptowany w callback_data (12 cyfr)
HOSTILE = "<b>Ala & Bartek</b> <script>"
N = len(ALL_SLOTS)


def _no_raw_html(text: str) -> None:
    """Poza dozwolonymi tagami <b>/</b> nie ma surowego '<', a '&' występuje tylko jako encja."""
    stripped = re.sub(r"</?b>", "", text)
    assert "<" not in stripped
    assert re.fullmatch(r"([^&]|&(amp|lt|gt);)*", stripped, flags=re.S)


def _idx(day: int, shift: Shift) -> int:
    return ALL_SLOTS.index(Slot(day, shift))


# --- parse_callback: dane uszkodzone dają None, nigdy wyjątek ----------------------


@pytest.mark.parametrize("data", [None, ""])
def test_parse_callback_empty_is_none(data):
    assert ui.parse_callback(data) is None


@pytest.mark.parametrize("data", [
    "g", "g:", "g:1", "g:1:0", "g:1:0:" + GRID, "g:1:0:2" + GRID + ":x",
    "d:1", "d:1:0", "d:1:0:" + GRID, "b:1", "b:1:" + GRID, "n", "n:1", "n:1:2", "n:1:" + GRID,
    "s:1", "s:1:2" + GRID, "s:1:" + GRID + ":x", "l", "l:1:2", "z:1", ":", "::::", "xx",
])
def test_parse_callback_wrong_format_is_none(data):
    assert ui.parse_callback(data) is None


def test_parse_callback_longer_than_64_bytes_is_none():
    assert ui.parse_callback("n:" + "1" * 63) is None
    assert ui.parse_callback("x" * 65) is None


def test_parse_callback_rejects_multibyte_data_over_64_bytes_even_if_short_in_chars():
    data = "n:1:" + "ż" * 31  # 35 znaków, 66 bajtów
    assert len(data) <= 64 < len(data.encode())
    assert ui.parse_callback(data) is None


@pytest.mark.parametrize("week", ["abc", "-1", "+1", " 1", "1.0", "", "1" * 13])
def test_parse_callback_non_digit_or_too_long_id_is_none(week):
    assert ui.parse_callback(f"g:{week}:0:2{GRID}") is None
    assert ui.parse_callback(f"d:{week}:0:2{GRID}") is None
    assert ui.parse_callback(f"b:{week}:2{GRID}") is None
    assert ui.parse_callback(f"n:{week}:2{GRID}") is None
    assert ui.parse_callback(f"s:{week}:{GRID}") is None
    assert ui.parse_callback(f"l:{week}") is None


@pytest.mark.parametrize("digit", ["١", "²", "５"])  # arabska cyfra, indeks górny, cyfra pełnej szerokości
def test_parse_callback_non_ascii_digits_are_none(digit):
    assert digit.isdigit()
    assert ui.parse_callback(f"n:{digit}:2{GRID}") is None
    assert ui.parse_callback(f"l:{digit}") is None
    assert ui.parse_callback(f"g:1:{digit}:2{GRID}") is None
    assert ui.parse_callback(f"d:1:{digit}:2{GRID}") is None
    assert ui.parse_callback(f"b:1:{digit}{GRID}") is None


@pytest.mark.parametrize("index", [N, N + 1, 99])
def test_parse_callback_paint_index_out_of_range_is_none(index):
    assert ui.parse_callback(f"g:1:{index}:2{GRID}") is None


def test_parse_callback_paint_last_index_is_accepted():
    assert ui.parse_callback(f"g:1:{N - 1}:2{GRID}") == ui.Paint(1, N - 1, "2", GRID)


@pytest.mark.parametrize("day", [len(DAY_NAMES), 8, 99])
def test_parse_callback_paint_day_out_of_range_is_none(day):
    assert ui.parse_callback(f"d:1:{day}:2{GRID}") is None


def test_parse_callback_paint_day_last_day_is_accepted():
    assert ui.parse_callback(f"d:1:6:0{GRID}") == ui.PaintDay(1, 6, "0", GRID)


@pytest.mark.parametrize("grid", [GRID[:-1], GRID + "0", "", "0" * 28])
def test_parse_callback_wrong_grid_length_is_none(grid):
    assert ui.parse_callback(f"s:1:{grid}") is None
    assert ui.parse_callback(f"g:1:0:2{grid}") is None
    assert ui.parse_callback(f"d:1:0:2{grid}") is None
    assert ui.parse_callback(f"b:1:2{grid}") is None
    assert ui.parse_callback(f"n:1:2{grid}") is None


@pytest.mark.parametrize("bad", ["3", "a", "-", " ", "٠"])
def test_parse_callback_grid_chars_outside_012_are_none(bad):
    grid = bad + GRID[1:]
    assert ui.parse_callback(f"s:1:{grid}") is None
    assert ui.parse_callback(f"g:1:0:2{grid}") is None
    assert ui.parse_callback(f"n:1:2{grid}") is None


@pytest.mark.parametrize("bad", ["3", "a", "-", " ", "٠"])
def test_parse_callback_brush_outside_012_is_none(bad):
    assert ui.parse_callback(f"g:1:0:{bad}{GRID}") is None
    assert ui.parse_callback(f"d:1:0:{bad}{GRID}") is None
    assert ui.parse_callback(f"b:1:{bad}{GRID}") is None
    assert ui.parse_callback(f"n:1:{bad}{GRID}") is None


def test_parse_callback_noop():
    assert ui.parse_callback(ui.NOOP) == ui.Noop()


# --- round-trip --------------------------------------------------------------------


@pytest.mark.parametrize("week_id", [0, 1, 42, MAX_ID])
@pytest.mark.parametrize("brush", ["0", "1", "2"])
def test_paint_data_round_trip(week_id, brush):
    for index in (0, 7, N - 1):
        assert ui.parse_callback(ui.paint_data(week_id, index, brush, GRID)) == ui.Paint(week_id, index, brush, GRID)


@pytest.mark.parametrize("week_id", [0, 1, MAX_ID])
@pytest.mark.parametrize("brush", ["0", "1", "2"])
def test_day_data_round_trip(week_id, brush):
    for day in range(len(DAY_NAMES)):
        assert ui.parse_callback(ui.day_data(week_id, day, brush, GRID)) == ui.PaintDay(week_id, day, brush, GRID)


@pytest.mark.parametrize("week_id", [0, 1, MAX_ID])
@pytest.mark.parametrize("brush", ["0", "1", "2"])
def test_brush_data_round_trip(week_id, brush):
    assert ui.parse_callback(ui.brush_data(week_id, brush, GRID)) == ui.PickBrush(week_id, brush, GRID)


@pytest.mark.parametrize("week_id", [0, 1, MAX_ID])
@pytest.mark.parametrize("brush", ["0", "1", "2"])
def test_note_data_round_trip(week_id, brush):
    assert ui.parse_callback(ui.note_data(week_id, brush, GRID)) == ui.AddNote(week_id, brush, GRID)


@pytest.mark.parametrize("week_id", [0, 1, MAX_ID])
def test_submit_data_round_trip(week_id):
    assert ui.parse_callback(ui.submit_data(week_id, GRID)) == ui.Submit(week_id, GRID)


@pytest.mark.parametrize("employee_id", [1, 17, MAX_ID])
def test_name_data_round_trip(employee_id):
    assert ui.parse_callback(ui.name_data(employee_id)) == ui.ChooseName(employee_id)


# --- paint / paint_day -----------------------------------------------------------


def test_state_order_matches_labels():
    assert ui.STATES == (Availability.CAN, Availability.PREFER_NOT, Availability.CANNOT)


def test_default_brush_is_cannot():
    assert ui.DEFAULT_BRUSH == "2"
    assert ui.STATES[int(ui.DEFAULT_BRUSH)] is Availability.CANNOT


@pytest.mark.parametrize("brush", ["1", "2"])
def test_paint_sets_brush_state_on_can_slot(brush):
    assert ui.paint(ui.EMPTY_GRID, 5, brush)[5] == brush


def test_paint_same_brush_again_restores_can():
    once = ui.paint(ui.EMPTY_GRID, 5, "2")
    assert ui.paint(once, 5, "2") == ui.EMPTY_GRID


def test_paint_other_brush_overwrites_instead_of_restoring():
    cannot = ui.paint(ui.EMPTY_GRID, 5, "2")
    assert ui.paint(cannot, 5, "1")[5] == "1"


def test_paint_with_can_brush_on_can_slot_stays_can():
    assert ui.paint(ui.EMPTY_GRID, 3, "0") == ui.EMPTY_GRID


def test_paint_with_can_brush_clears_other_state():
    assert ui.paint(GRID, 2, "0")[2] == "0"  # GRID[2] == "2"


def test_paint_changes_only_clicked_position():
    after = ui.paint(GRID, 3, "1")  # GRID[3] == "0"
    assert len(after) == len(GRID)
    assert [i for i, (a, b) in enumerate(zip(GRID, after)) if a != b] == [3]


def test_paint_day_sets_both_shifts_of_that_day_only():
    after = ui.paint_day(ui.EMPTY_GRID, 2, "2")
    changed = [i for i, (a, b) in enumerate(zip(ui.EMPTY_GRID, after)) if a != b]
    assert sorted(changed) == sorted([_idx(2, Shift.MORNING), _idx(2, Shift.EVENING)])
    assert all(after[i] == "2" for i in changed)


def test_paint_day_when_both_already_have_brush_restores_can():
    painted = ui.paint_day(ui.EMPTY_GRID, 4, "1")
    assert ui.paint_day(painted, 4, "1") == ui.EMPTY_GRID


def test_paint_day_when_only_one_shift_has_brush_sets_both():
    grid = ui.paint(ui.EMPTY_GRID, _idx(0, Shift.MORNING), "2")
    after = ui.paint_day(grid, 0, "2")
    assert after[_idx(0, Shift.MORNING)] == "2" and after[_idx(0, Shift.EVENING)] == "2"


def test_paint_day_overwrites_mixed_states():
    grid = ui.paint(ui.EMPTY_GRID, _idx(1, Shift.MORNING), "1")
    grid = ui.paint(grid, _idx(1, Shift.EVENING), "2")
    after = ui.paint_day(grid, 1, "2")
    assert after[_idx(1, Shift.MORNING)] == "2" and after[_idx(1, Shift.EVENING)] == "2"


# --- grid_keyboard -----------------------------------------------------------------


def _buttons(markup):
    return [b for row in markup.inline_keyboard for b in row]


@pytest.mark.parametrize("week_id", [1, MAX_ID])
@pytest.mark.parametrize("grid", [ui.EMPTY_GRID, GRID, "2" * N])
@pytest.mark.parametrize("brush", ["0", "1", "2"])
def test_grid_keyboard_callback_data_fits_64_bytes(week_id, grid, brush):
    for button in _buttons(ui.grid_keyboard(week_id, WEEK, grid, brush, has_note=True)):
        assert len(button.callback_data.encode()) <= ui.CALLBACK_MAX_BYTES
        assert ui.parse_callback(button.callback_data) is not None


def test_grid_keyboard_layout_brushes_seven_days_and_actions():
    rows = ui.grid_keyboard(1, WEEK, GRID).inline_keyboard
    assert len(rows) == 1 + 7 + 1
    assert len(rows[0]) == 3
    assert all(len(row) == 3 for row in rows[1:8])
    assert len(rows[8]) == 2


def test_grid_keyboard_brush_row_picks_each_state_keeping_grid():
    row = ui.grid_keyboard(4, WEEK, GRID, "1").inline_keyboard[0]
    assert [ui.parse_callback(b.callback_data) for b in row] == [
        ui.PickBrush(4, "0", GRID), ui.PickBrush(4, "1", GRID), ui.PickBrush(4, "2", GRID)]


@pytest.mark.parametrize("brush", ["0", "1", "2"])
def test_grid_keyboard_marks_only_selected_brush(brush):
    row = ui.grid_keyboard(1, WEEK, GRID, brush).inline_keyboard[0]
    marked = [i for i, b in enumerate(row) if b.text.startswith("• ") and b.text.endswith(" •")]
    assert marked == [int(brush)]
    assert ui.ICONS[ui.STATES[int(brush)]] in row[int(brush)].text


def test_grid_keyboard_default_brush_is_cannot():
    row = ui.grid_keyboard(1, WEEK, GRID).inline_keyboard[0]
    assert row[2].text.startswith("•") and "❌" in row[2].text
    assert not row[0].text.startswith("•") and not row[1].text.startswith("•")


def test_grid_keyboard_day_buttons_paint_whole_day_with_date():
    rows = ui.grid_keyboard(3, WEEK, GRID, "1").inline_keyboard
    for day, row in enumerate(rows[1:8]):
        assert row[0].text.startswith(DAY_NAMES[day])
        assert ui.parse_callback(row[0].callback_data) == ui.PaintDay(3, day, "1", GRID)
    assert rows[1][0].text == "Pon 7.12"
    assert rows[7][0].text == "Nd 13.12"


def test_grid_keyboard_shift_buttons_paint_matching_slot_with_current_brush():
    rows = ui.grid_keyboard(5, WEEK, GRID, "0").inline_keyboard
    for day, row in enumerate(rows[1:8]):
        for button, shift in zip(row[1:], (Shift.MORNING, Shift.EVENING)):
            action = ui.parse_callback(button.callback_data)
            assert isinstance(action, ui.Paint)
            assert (action.week_id, action.brush, action.grid) == (5, "0", GRID)
            assert ALL_SLOTS[action.index] == Slot(day, shift)


def test_grid_keyboard_icons_follow_grid_state():
    rows = ui.grid_keyboard(1, WEEK, GRID).inline_keyboard
    for day, row in enumerate(rows[1:8]):
        for button, shift in zip(row[1:], (Shift.MORNING, Shift.EVENING)):
            assert button.text.endswith(ui.ICONS[ui.STATES[int(GRID[_idx(day, shift)])]])


def test_grid_keyboard_action_row_has_note_with_brush_and_submit_with_grid():
    row = ui.grid_keyboard(9, WEEK, GRID, "1").inline_keyboard[8]
    assert ui.parse_callback(row[0].callback_data) == ui.AddNote(9, "1", GRID)
    assert ui.parse_callback(row[1].callback_data) == ui.Submit(9, GRID)


def test_grid_keyboard_note_button_label_depends_on_has_note():
    assert "Dodaj" in ui.grid_keyboard(1, WEEK, GRID, has_note=False).inline_keyboard[8][0].text
    assert "Zmień" in ui.grid_keyboard(1, WEEK, GRID, has_note=True).inline_keyboard[8][0].text


# --- to_preferences ----------------------------------------------------------------


def test_to_preferences_maps_grid_in_all_slots_order():
    prefs = ui.to_preferences(3, GRID, note="uwaga")
    assert prefs.employee_id == 3 and prefs.note == "uwaga"
    for index, slot in enumerate(ALL_SLOTS):
        assert prefs.grid[slot] is ui.STATES[int(GRID[index])]


def test_to_preferences_first_positions_are_monday_morning_then_evening():
    grid = "21" + "0" * (N - 2)
    prefs = ui.to_preferences(1, grid)
    assert prefs.grid[Slot(0, Shift.MORNING)] is Availability.CANNOT
    assert prefs.grid[Slot(0, Shift.EVENING)] is Availability.PREFER_NOT
    assert prefs.grid[Slot(6, Shift.EVENING)] is Availability.CAN


def test_to_preferences_covers_every_slot():
    assert set(ui.to_preferences(1, ui.EMPTY_GRID).grid) == set(ALL_SLOTS)


# --- teksty i escape HTML ---------------------------------------------------------


def test_grid_text_escapes_note():
    text = ui.grid_text(WEEK, note=HOSTILE)
    assert "&lt;b&gt;Ala &amp; Bartek&lt;/b&gt; &lt;script&gt;" in text
    _no_raw_html(text)


def test_grid_text_reminder_is_only_the_title():
    assert ui.grid_text(WEEK, note="x", reminder=True) == "<b>Preferencje na 7–13 grudnia 2026</b>"
    assert ui.grid_text(WEEK).startswith("<b>Preferencje na 7–13 grudnia 2026</b>\n")


def test_summary_text_escapes_note():
    text = ui.summary_text(WEEK, GRID, note=HOSTILE)
    assert "&lt;script&gt;" in text and "&amp;" in text
    _no_raw_html(text)


def test_summary_text_lists_only_shifts_other_than_can():
    lines = ui.summary_text(WEEK, GRID).splitlines()
    states = ui.grid_to_availability(GRID)
    days_with_exceptions = {s.day for s in ALL_SLOTS if states[s] is not Availability.CAN}
    assert len(lines) == 1 + len(days_with_exceptions)
    assert lines[1].startswith("Pon 7.12:")
    assert ui.ICONS[Availability.CAN] not in "".join(lines[1:])


def test_summary_text_all_can_is_one_line():
    lines = ui.summary_text(WEEK, ui.EMPTY_GRID).splitlines()
    assert lines[1:] == ["Wszystkie zmiany: ✅"]


def test_note_prompt_mentions_limit_and_cancel():
    prompt = ui.note_prompt()
    assert "200" in prompt and "/anuluj" in prompt


def test_names_keyboard_shows_names_verbatim_and_round_trips():
    markup = ui.names_keyboard([Employee(7, "Ala <Testowa> & Co", 40)])
    button = _buttons(markup)[0]
    assert button.text == "Ala <Testowa> & Co"  # tekst przycisku nie jest HTML-em
    assert ui.parse_callback(button.callback_data) == ui.ChooseName(7)


def test_escape_is_public():
    assert ui.escape("<a & b>") == "&lt;a &amp; b&gt;"


@pytest.mark.parametrize("name", ["toggle", "toggle_data", "schedule_caption", "my_shifts", "Toggle"])
def test_old_toggle_and_caption_api_is_removed(name):
    assert not hasattr(ui, name)
