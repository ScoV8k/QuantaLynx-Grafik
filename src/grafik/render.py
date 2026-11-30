"""Obrazek grafiku (PNG): wersja na Telegram i wersja do pobrania z panelu.

Ten sam układ co tabela w panelu: nazwiska po lewej, dni u góry, kafelek zmiany w komórce.

- Telegram (`telegram_image`): 1280 px szerokości, wyróżniony wiersz odbiorcy, bez kolumny
  godzin. Telegram wyświetla zdjęcia z dłuższym bokiem do 1280 px bez zmniejszania; przy
  zespole do ok. 18 osób (założenie projektu) obrazek mieści się w całości.
- Pobranie (`download_image`): cały grafik z kolumną godzin, 2560 px (2× ostrzej).

Rysujemy zawsze w skali 2× (ostry tekst i zaokrąglenia); wersja 1280 px jest zmniejszana.
Pokazujemy tylko osoby z listy `employees` (aktywne) – tak jak panel; zmiana obsadzona przez
osobę spoza listy liczy się jako niepełna obsada.
"""

from __future__ import annotations

import functools
import io
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from grafik.domain import DAY_NAMES, STAFF_PER_SHIFT, Employee, Schedule, Shift, Slot

FONTS = Path(__file__).parent / "assets" / "fonts"
WIDTH = 1280  # szerokość bazowa (wersja Telegram)
S = 2  # skala rysowania
MAX_NAME_CHARS = 120  # dłuższe nazwy i tak są skracane; limit chroni przed bardzo długim wejściem

MONTHS_GEN = ("stycznia", "lutego", "marca", "kwietnia", "maja", "czerwca", "lipca", "sierpnia", "września",
              "października", "listopada", "grudnia")

# kolory jak w panelu (app.css)
BG = "#FFFFFF"
LINE = "#E5E4DF"
HEAD_BG = "#FAFAF8"
WEEKEND = "#F4F3EE"
WEEKEND_HEAD = "#EDECE5"
INK = "#1A1A18"
MUTED = "#4B4B46"
FAINT = "#9A9A93"
MORNING = "#EAF2FB"
MORNING_LINE = "#C9DDF2"
MORNING_INK = "#17406F"
EVENING = "#1F2A44"
EVENING_INK = "#F3F5F9"
ACCENT = "#0F5F58"
HIGHLIGHT = "#E3F0EE"
WARN_BG = "#FEF3E2"
WARN_INK = "#8A4B08"
BAD_INK = "#912018"

# geometria w px wynikowych (mnożona przez S przy rysowaniu)
PAD = 40
NAME_COL = 250
HOURS_COL = 90
HEADER_H = 96
TABLE_HEAD_H = 58
ROW_H = 50
ROW_H_DOUBLE = 80
FOOTER_H = 64
CHIP_H = 30


@dataclass(frozen=True)
class _Fonts:
    title: ImageFont.FreeTypeFont
    label: ImageFont.FreeTypeFont
    name: ImageFont.FreeTypeFont
    name_bold: ImageFont.FreeTypeFont
    chip: ImageFont.FreeTypeFont
    small: ImageFont.FreeTypeFont
    small_bold: ImageFont.FreeTypeFont


@functools.lru_cache(maxsize=1)
def _fonts() -> _Fonts:
    def f(weight: str, size: int) -> ImageFont.FreeTypeFont:
        return ImageFont.truetype(str(FONTS / f"Inter-{weight}.ttf"), size * S)

    return _Fonts(
        title=f("Bold", 32), label=f("SemiBold", 16), name=f("SemiBold", 17), name_bold=f("Bold", 17),
        chip=f("SemiBold", 15), small=f("Regular", 14), small_bold=f("SemiBold", 14),
    )


def week_title(start: date) -> str:
    end = start + timedelta(days=6)
    if start.month == end.month:
        return f"Grafik {start.day}–{end.day} {MONTHS_GEN[end.month - 1]} {end.year}"
    if start.year == end.year:
        return f"Grafik {start.day} {MONTHS_GEN[start.month - 1]} – {end.day} {MONTHS_GEN[end.month - 1]} {end.year}"
    return (f"Grafik {start.day} {MONTHS_GEN[start.month - 1]} {start.year} – "
            f"{end.day} {MONTHS_GEN[end.month - 1]} {end.year}")


def _fit(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_w: float) -> str:
    """Skraca tekst z wielokropkiem, żeby zmieścił się w max_w (wyszukiwanie binarne)."""
    text = text[:MAX_NAME_CHARS]
    if draw.textlength(text, font=font) <= max_w:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if draw.textlength(text[:mid] + "…", font=font) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + "…"


def telegram_image(week_start: date, employees: list[Employee], schedule: Schedule, version: int = 1,
                   corrected: bool = False, highlight: int | None = None) -> bytes:
    """Zdjęcie dla pracownika: jego wiersz wyróżniony, bez kolumny godzin, 1280 px."""
    return render_schedule(week_start, employees, schedule, version, corrected, highlight,
                           show_hours=False, scale=1)


def download_image(week_start: date, employees: list[Employee], schedule: Schedule, version: int = 1,
                   corrected: bool = False) -> bytes:
    """Cały grafik do pobrania na komputer: z kolumną godzin, 2560 px."""
    return render_schedule(week_start, employees, schedule, version, corrected, show_hours=True, scale=2)


def render_schedule(
    week_start: date,
    employees: list[Employee],
    schedule: Schedule,
    version: int = 1,
    corrected: bool = False,
    highlight: int | None = None,
    show_hours: bool = True,
    scale: int = 1,
) -> bytes:
    """PNG z grafikiem tygodnia (szerokość WIDTH × scale, scale 1 albo 2).

    - `employees`: wiersze w tej kolejności (aktywni pracownicy).
    - `highlight`: id pracownika, którego wiersz jest wyróżniony (jego własny obrazek).
    - `corrected`: poprawiona wersja po rozesłaniu -> nagłówek „Wersja N · poprawiony”.
    """
    rows: list[tuple[int, str]] = [(e.id, e.name) for e in employees]
    row_ids = {i for i, _ in rows}
    hours_col = HOURS_COL if show_hours else 0

    slots_by_row = {i: schedule.slots_of(i) for i, _ in rows}
    heights = [ROW_H_DOUBLE if len({s.day for s in slots}) < len(slots) else ROW_H
               for slots in (slots_by_row[i] for i, _ in rows)]
    gaps = [s for s in (Slot(d, sh) for d in range(7) for sh in Shift)
            if len([i for i in schedule.employees_on(s) if i in row_ids]) < STAFF_PER_SHIFT]

    table_w = WIDTH - 2 * PAD
    day_w = (table_w - NAME_COL - hours_col) / 7
    table_h = TABLE_HEAD_H + sum(heights)
    height = PAD + HEADER_H + table_h + FOOTER_H + PAD

    img = Image.new("RGB", (WIDTH * S, height * S), BG)
    draw = ImageDraw.Draw(img)
    fonts = _fonts()

    def px(v: float) -> int:
        return round(v * S)

    def rect(x0, y0, x1, y1, fill=None, outline=None, radius=0, width=1):
        draw.rounded_rectangle((px(x0), px(y0), px(x1), px(y1)), radius=px(radius), fill=fill,
                               outline=outline, width=px(width) if outline else 0)

    def text(x, y, s, font, fill, anchor="la"):
        draw.text((px(x), px(y)), s, font=font, fill=fill, anchor=anchor)

    # --- nagłówek ---
    top = PAD
    text(PAD, top + 6, week_title(week_start), fonts.title, INK)
    badge = f"Wersja {version} · poprawiony" if corrected else (f"Wersja {version}" if version > 1 else "")
    if badge:
        bw = draw.textlength(badge, font=fonts.small_bold) / S + 28
        x1 = WIDTH - PAD
        rect(x1 - bw, top + 8, x1, top + 40, fill=WARN_BG if corrected else HEAD_BG, radius=16)
        text(x1 - bw / 2, top + 24, badge, fonts.small_bold, WARN_INK if corrected else MUTED, anchor="mm")
    if highlight is not None and highlight in row_ids:
        text(PAD, top + 58, "Twój wiersz jest wyróżniony", fonts.small, MUTED)

    # --- tabela ---
    x0, y0 = PAD, PAD + HEADER_H
    xs = [x0, x0 + NAME_COL] + [x0 + NAME_COL + day_w * (d + 1) for d in range(7)]
    if show_hours:
        xs.append(x0 + table_w)

    # tła: nagłówek, weekend, wyróżniony wiersz
    rect(x0, y0, x0 + table_w, y0 + TABLE_HEAD_H, fill=HEAD_BG)
    for d in (5, 6):
        rect(xs[d + 1], y0, xs[d + 2], y0 + TABLE_HEAD_H, fill=WEEKEND_HEAD)
        rect(xs[d + 1], y0 + TABLE_HEAD_H, xs[d + 2], y0 + table_h, fill=WEEKEND)
    y = y0 + TABLE_HEAD_H
    row_tops = []
    for (emp_id, _), h in zip(rows, heights, strict=True):
        row_tops.append(y)
        if emp_id == highlight:
            rect(x0, y, x0 + table_w, y + h, fill=HIGHLIGHT)
            rect(x0, y, x0 + 6, y + h, fill=ACCENT)
        y += h

    # nagłówki kolumn
    for d in range(7):
        cx = (xs[d + 1] + xs[d + 2]) / 2
        day = week_start + timedelta(days=d)
        text(cx, y0 + 20, DAY_NAMES[d].upper(), fonts.label, MUTED, anchor="mm")
        text(cx, y0 + 41, f"{day.day}.{day.month}", fonts.small, FAINT, anchor="mm")
    if show_hours:
        text(xs[-1] - 16, y0 + TABLE_HEAD_H / 2, "GODZ.", fonts.label, MUTED, anchor="rm")

    # wiersze
    for (emp_id, name), top_y, h in zip(rows, row_tops, heights, strict=True):
        own = slots_by_row[emp_id]
        bold = emp_id == highlight
        name_font = fonts.name_bold if bold else fonts.name
        label = _fit(draw, name, name_font, (NAME_COL - 36) * S)
        text(x0 + 20, top_y + h / 2, label, name_font, INK, anchor="lm")
        for d in range(7):
            day_slots = [s for s in own if s.day == d]
            cx = (xs[d + 1] + xs[d + 2]) / 2
            if not day_slots:
                text(cx, top_y + h / 2, "·", fonts.name, "#C4C3BD", anchor="mm")
                continue
            chip_w = min(day_w - 20, 96)
            n = len(day_slots)
            start_y = top_y + (h - (n * CHIP_H + (n - 1) * 8)) / 2
            for k, s in enumerate(day_slots):
                cy = start_y + k * (CHIP_H + 8)
                morning = s.shift is Shift.MORNING
                rect(cx - chip_w / 2, cy, cx + chip_w / 2, cy + CHIP_H, radius=8,
                     fill=MORNING if morning else EVENING, outline=MORNING_LINE if morning else EVENING)
                text(cx, cy + CHIP_H / 2, "7–15" if morning else "15–23", fonts.chip,
                     MORNING_INK if morning else EVENING_INK, anchor="mm")
        if show_hours:
            text(xs[-1] - 16, top_y + h / 2, f"{schedule.hours_of(emp_id)} h",
                 fonts.name_bold if bold else fonts.name, INK, anchor="rm")

    # tła tabeli są prostokątne: przycinamy je do zaokrąglonej ramki (rogi nie wystają)
    mask = Image.new("L", img.size, 255)
    mdraw = ImageDraw.Draw(mask)
    mdraw.rectangle((px(x0), px(y0), px(x0 + table_w), px(y0 + table_h)), fill=0)
    mdraw.rounded_rectangle((px(x0), px(y0), px(x0 + table_w), px(y0 + table_h)), radius=px(12), fill=255)
    img = Image.composite(img, Image.new("RGB", img.size, BG), mask)
    draw = ImageDraw.Draw(img)

    # linie siatki
    for x in xs[1:-1]:
        draw.line((px(x), px(y0), px(x), px(y0 + table_h)), fill=LINE, width=px(1))
    draw.line((px(x0), px(y0 + TABLE_HEAD_H), px(x0 + table_w), px(y0 + TABLE_HEAD_H)), fill=LINE, width=px(1))
    for top_y in row_tops[1:]:
        draw.line((px(x0), px(top_y), px(x0 + table_w), px(top_y)), fill=LINE, width=px(1))
    rect(x0, y0, x0 + table_w, y0 + table_h, outline=LINE, radius=12, width=1)

    # --- stopka: legenda i niepełna obsada ---
    fy = y0 + table_h + 24
    lx = PAD
    for fill, outline, label in ((MORNING, MORNING_LINE, "Ranna 7–15"), (EVENING, EVENING, "Popołudniowa 15–23")):
        rect(lx, fy + 2, lx + 18, fy + 20, fill=fill, outline=outline, radius=4)
        text(lx + 26, fy + 11, label, fonts.small, MUTED, anchor="lm")
        lx += 26 + draw.textlength(label, font=fonts.small) / S + 28
    if gaps:
        gap_txt = ("Niepełna obsada: " + ", ".join(
            f"{DAY_NAMES[s.day]} {'7–15' if s.shift is Shift.MORNING else '15–23'}" for s in gaps)
            if len(gaps) <= 4 else f"Niepełna obsada: {len(gaps)} zmian")
        gap_txt = _fit(draw, gap_txt, fonts.small_bold, (WIDTH - PAD - lx - 8) * S)
        text(WIDTH - PAD, fy + 11, gap_txt, fonts.small_bold, BAD_INK, anchor="rm")

    out = img if scale == S else img.resize((WIDTH * scale, height * scale), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
