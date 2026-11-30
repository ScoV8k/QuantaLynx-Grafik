"""Testy obrazka grafiku (src/grafik/render.py).

Nie porównujemy z wzorcem (Pillow różni się między wersjami): sprawdzamy wymiary,
kolory pikseli w miejscach wyliczonych ze stałych modułu i brak wyjątków.
Sekcja B opisuje oczekiwane zachowanie z uwag reviewera i może być czerwona.
"""

from __future__ import annotations

import io
import subprocess
import sys
import textwrap
from datetime import date

import pytest
from PIL import Image, ImageColor

from conftest import make_employees, make_rotation_schedule, make_schedule
from grafik.domain import Employee, Shift, Slot
from grafik.render import (
    BAD_INK,
    EVENING,
    FOOTER_H,
    HEADER_H,
    HIGHLIGHT,
    HOURS_COL,
    MORNING,
    NAME_COL,
    PAD,
    ROW_H,
    ROW_H_DOUBLE,
    TABLE_HEAD_H,
    WEEKEND,
    WIDTH,
    download_image,
    render_schedule,
    telegram_image,
    week_title,
)

WEEK = date(2026, 12, 7)
WHITE = (255, 255, 255)
TOL = 12
CHIP_W = 96  # min(day_w - 20, 96) w render.py; day_w ≈ 122,9 px, więc 96

MON_M = Slot(0, Shift.MORNING)
MON_E = Slot(0, Shift.EVENING)


# --- pomocnicze ----------------------------------------------------------------


def to_rgb(png: bytes) -> Image.Image:
    return Image.open(io.BytesIO(png)).convert("RGB")


def rgb(hex_color: str) -> tuple[int, int, int]:
    return ImageColor.getrgb(hex_color)[:3]


def dist(a: tuple[int, int, int], b: tuple[int, int, int]) -> float:
    return sum((x - y) ** 2 for x, y in zip(a, b, strict=True)) ** 0.5


def assert_color(img: Image.Image, xy: tuple[float, float], expected: tuple[int, int, int]) -> None:
    px = img.getpixel((round(xy[0]), round(xy[1])))
    assert dist(px, expected) < TOL, f"piksel {xy} = {px}, oczekiwano {expected}"


def day_w() -> float:
    return (WIDTH - 2 * PAD - NAME_COL - HOURS_COL) / 7


def cell_left(day: int) -> float:
    return PAD + NAME_COL + day_w() * day


def cell_center_x(day: int) -> float:
    return cell_left(day) + day_w() / 2


def row_top(row: int, heights: list[int] | None = None) -> float:
    heights = heights or [ROW_H] * row
    return PAD + HEADER_H + TABLE_HEAD_H + sum(heights[:row])


def empty_cell_probe(day: int, row: int) -> tuple[float, float]:
    """Punkt w pustej komórce z dala od kropki „·” na środku i od linii siatki."""
    return cell_left(day) + day_w() * 0.25, row_top(row) + ROW_H * 0.25


def chip_probe(day: int, row: int) -> tuple[float, float]:
    """Punkt w kafelku (pojedyncza zmiana w wierszu ROW_H): obok tekstu, w połowie wysokości."""
    return cell_center_x(day) - CHIP_W / 2 + CHIP_W * 0.15, row_top(row) + ROW_H / 2


def base_height() -> int:
    return PAD + HEADER_H + TABLE_HEAD_H + FOOTER_H + PAD


def footer_band(img: Image.Image, rows: int) -> Image.Image:
    """Prawa połowa pasa stopki (tam jest napis o niepełnej obsadzie)."""
    top = PAD + HEADER_H + TABLE_HEAD_H + rows * ROW_H
    return img.crop((WIDTH // 2, top, WIDTH - PAD // 2, top + FOOTER_H))


def count_near(img: Image.Image, color: tuple[int, int, int], tol: float = TOL) -> int:
    data = img.tobytes()
    return sum(1 for i in range(0, len(data), 3) if dist(tuple(data[i:i + 3]), color) < tol)


def full_schedule_without_gaps(ids: list[int]):
    return make_rotation_schedule(ids)


# --- A1. wymiary ---------------------------------------------------------------


def test_render_returns_png(employees):
    png = render_schedule(WEEK, employees, make_rotation_schedule([e.id for e in employees]))
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert Image.open(io.BytesIO(png)).format == "PNG"


def test_width_is_always_1280():
    for n in (0, 1, 8, 25):
        img = to_rgb(render_schedule(WEEK, make_employees(n), make_schedule()))
        assert img.width == WIDTH == 1280, n


def test_height_grows_by_row_height_per_person():
    for n in (0, 1, 8, 25):
        img = to_rgb(render_schedule(WEEK, make_employees(n), make_schedule()))
        assert img.height == base_height() + n * ROW_H, n


def test_two_shifts_same_day_make_row_taller():
    emps = make_employees(2)
    single = to_rgb(render_schedule(WEEK, emps, make_schedule({MON_M: [1]})))
    double = to_rgb(render_schedule(WEEK, emps, make_schedule({MON_M: [1], MON_E: [1]})))
    assert double.height - single.height == ROW_H_DOUBLE - ROW_H


# --- A3. nazwiska ----------------------------------------------------------------


def test_long_name_with_polish_characters_renders():
    long_name = ("Żółć Ślęzak-Łęcka " * 20)[:300]
    assert len(long_name) == 300
    emps = [Employee(id=1, name=long_name), Employee(id=2, name="Żółć Ślęzak-Łęcka")]
    img = to_rgb(render_schedule(WEEK, emps, make_schedule({MON_M: [1, 2]})))
    assert img.width == WIDTH


# --- A4. kolory ----------------------------------------------------------------


def test_empty_weekday_cell_is_white():
    img = to_rgb(render_schedule(WEEK, make_employees(1), make_schedule()))
    assert_color(img, empty_cell_probe(0, 0), WHITE)


def test_empty_weekend_cells_have_weekend_background():
    img = to_rgb(render_schedule(WEEK, make_employees(1), make_schedule()))
    for day in (5, 6):
        assert_color(img, empty_cell_probe(day, 0), rgb(WEEKEND))


def test_morning_chip_has_morning_color():
    img = to_rgb(render_schedule(WEEK, make_employees(1), make_schedule({MON_M: [1]})))
    assert_color(img, chip_probe(0, 0), rgb(MORNING))


def test_evening_chip_has_evening_color():
    img = to_rgb(render_schedule(WEEK, make_employees(1), make_schedule({MON_E: [1]})))
    assert_color(img, chip_probe(0, 0), rgb(EVENING))


def test_weekend_chip_keeps_shift_color():
    sat_m = Slot(5, Shift.MORNING)
    img = to_rgb(render_schedule(WEEK, make_employees(1), make_schedule({sat_m: [1]})))
    assert_color(img, chip_probe(5, 0), rgb(MORNING))


# --- A5. wyróżnienie -------------------------------------------------------------


def test_highlighted_row_has_highlight_background():
    emps = make_employees(3)
    img = to_rgb(render_schedule(WEEK, emps, make_schedule(), highlight=2))
    assert_color(img, empty_cell_probe(0, 1), rgb(HIGHLIGHT))
    assert_color(img, empty_cell_probe(0, 0), WHITE)
    assert_color(img, empty_cell_probe(0, 2), WHITE)


def test_highlight_outside_list_changes_nothing():
    emps = make_employees(3)
    schedule = make_schedule({MON_M: [1, 2]})
    plain = render_schedule(WEEK, emps, schedule)
    assert render_schedule(WEEK, emps, schedule, highlight=999) == plain


# --- A6/B11. tytuł ---------------------------------------------------------------


def test_week_title_within_one_month():
    assert week_title(date(2026, 12, 7)) == "Grafik 7–13 grudnia 2026"


def test_week_title_across_months():
    assert week_title(date(2026, 11, 30)) == "Grafik 30 listopada – 6 grudnia 2026"


def test_week_title_across_years_names_both_years():
    title = week_title(date(2026, 12, 28))
    assert "2026" in title and "2027" in title
    assert title == "Grafik 28 grudnia 2026 – 3 stycznia 2027"


# --- stopka: niepełna obsada -----------------------------------------------------


def test_full_schedule_has_no_gap_notice():
    emps = make_employees(7)
    img = to_rgb(render_schedule(WEEK, emps, full_schedule_without_gaps([e.id for e in emps])))
    assert count_near(footer_band(img, 7), rgb(BAD_INK)) == 0


def test_understaffed_shift_shows_gap_notice():
    emps = make_employees(7)
    schedule = full_schedule_without_gaps([e.id for e in emps])
    schedule.assignments[MON_M] = schedule.assignments[MON_M][:1]
    img = to_rgb(render_schedule(WEEK, emps, schedule))
    assert count_near(footer_band(img, 7), rgb(BAD_INK)) > 0


def test_inactive_person_on_shift_does_not_count_towards_staffing():
    """B10: osoba spoza `employees` (nieaktywna) nie obsadza zmiany – jak w panelu („7–15 1/2”).

    Obrazek z 1 aktywną + 1 nieaktywną osobą na Pon 7–15 powinien mieć napis o niepełnej obsadzie,
    tak jak obrazek z samą 1 aktywną osobą.
    """
    emps = make_employees(7)
    ids = [e.id for e in emps]
    gone = 99
    one_active = full_schedule_without_gaps(ids)
    one_active.assignments[MON_M] = one_active.assignments[MON_M][:1]
    with_inactive = full_schedule_without_gaps(ids)
    with_inactive.assignments[MON_M] = [with_inactive.assignments[MON_M][0], gone]

    img_one = to_rgb(render_schedule(WEEK, emps, one_active))
    img_inactive = to_rgb(render_schedule(WEEK, emps, with_inactive))

    assert count_near(footer_band(img_one, 7), rgb(BAD_INK)) > 0
    assert count_near(footer_band(img_inactive, 7), rgb(BAD_INK)) > 0


def test_inactive_person_on_schedule_gets_no_row():
    """Decyzja: na obrazku (jak w panelu) tylko aktywni; pracownicy nie dostają osoby spoza zespołu."""
    emps = make_employees(7)
    schedule = full_schedule_without_gaps([e.id for e in emps])
    schedule.assignments[MON_M] = [schedule.assignments[MON_M][0], 99]
    img = to_rgb(render_schedule(WEEK, emps, schedule))
    assert img.height == base_height() + 7 * ROW_H


# --- wersja -------------------------------------------------------------------------


def test_version_badge_variants_render():
    emps = make_employees(2)
    schedule = make_schedule({MON_M: [1, 2]})
    first = render_schedule(WEEK, emps, schedule, version=1)
    second = render_schedule(WEEK, emps, schedule, version=2, corrected=True)
    assert first != second
    assert to_rgb(first).size == to_rgb(second).size


# --- B9. limity Telegram sendPhoto -----------------------------------------------


def test_team_of_18_fits_telegram_without_downscaling():
    """Decyzja: zespół do 18 osób. Telegram nie zmniejsza zdjęć z dłuższym bokiem ≤ 1280 px."""
    emps = make_employees(18)
    png = telegram_image(WEEK, emps, make_rotation_schedule([e.id for e in emps]), highlight=emps[0].id)
    w, h = Image.open(io.BytesIO(png)).size
    assert w == 1280 and max(w, h) <= 1280, (w, h)


def test_telegram_image_has_no_hours_column():
    emps = make_employees(3)
    schedule = make_schedule({MON_M: [1, 2]})
    with_hours = to_rgb(render_schedule(WEEK, emps, schedule))
    tg = to_rgb(telegram_image(WEEK, emps, schedule))
    assert tg.size == with_hours.size
    assert tg.tobytes() != with_hours.tobytes()
    # kolumna Nd zajmuje teraz miejsce, gdzie była kolumna godzin: pusta komórka Nd = tło weekendu
    x = WIDTH - PAD - 20
    y = PAD + HEADER_H + TABLE_HEAD_H + ROW_H // 4
    assert_color(tg, (x, y), rgb(WEEKEND))


def test_download_image_is_double_resolution_with_hours():
    emps = make_employees(3)
    schedule = make_schedule({MON_M: [1, 2]})
    base = to_rgb(render_schedule(WEEK, emps, schedule))
    big = to_rgb(download_image(WEEK, emps, schedule))
    assert big.size == (base.width * 2, base.height * 2)


# --- B12. wydajność ----------------------------------------------------------------


def test_very_long_name_renders_quickly():
    """Nazwisko 10 000 znaków: < 1 s. Mierzymy w osobnym procesie, żeby wolny render
    (np. skracanie znak po znaku) nie blokował całego zestawu do globalnego timeoutu."""
    script = textwrap.dedent("""
        import time
        from datetime import date
        from grafik.domain import Employee, Shift, Slot, ALL_SLOTS, Schedule
        from grafik.render import render_schedule
        emps = [Employee(id=1, name="Ł" * 10_000), Employee(id=2, name="Ala Testowa")]
        assignments = {s: [] for s in ALL_SLOTS}
        assignments[Slot(0, Shift.MORNING)] = [1, 2]
        render_schedule(date(2026, 12, 7), emps[1:], Schedule(assignments={}))  # rozgrzewka (fonty, import)
        start = time.perf_counter()
        render_schedule(date(2026, 12, 7), emps, Schedule(assignments=assignments))
        print(time.perf_counter() - start)
    """)
    try:
        out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=8, check=True)
    except subprocess.TimeoutExpired:
        pytest.fail("render z nazwiskiem 10 000 znaków trwał ponad 8 s (oczekiwano < 1 s)")
    assert float(out.stdout.strip()) < 1.0
