# CLAUDE.md

Grafik zmian dla restauracji. Pracownicy zgłaszają dostępność przez bota Telegram (siatka przycisków), solver CP-SAT układa tygodniowy grafik, menadżerka akceptuje go w panelu i rozsyła jako obrazek. Pełne wymagania: [README.md](README.md). Treść zadania: [docs/](docs/).

## Komendy
- `uv run grafik`: uruchomienie aplikacji (panel + bot, jeśli jest token)
- `uv run pytest`: testy (globalny timeout 30 s w `pyproject.toml`)

## Stack
Python 3.12+, uv, OR-Tools (CP-SAT), FastAPI + Jinja2 + HTMX (vendorowany w `web/static`), własny `app.css` (bez frameworka CSS), python-telegram-bot, Pillow (obrazek grafiku), SQLite (`sqlite3`).

## Architektura (`src/grafik/`)
- `domain.py`: modele i stałe. Bez I/O.
- `rules.py`: **niezależny** walidator reguł, który zwraca listę naruszeń. Nie importuje solvera.
- `solver.py`: CP-SAT. Zawsze z `max_time_in_seconds`. Gdy zmiany nie da się obsadzić, zwraca ją pustą z powodem.
- `db.py`: SQLite, w tym historia grafików (odpoczynek na przełomie tygodni, weekendy).
- `cycle.py`: cykl zbierania → generowania → akceptacji → rozesłania.
- `bot.py`, `web/`, `render.py`: warstwy zewnętrzne. Logika domenowa tu nie trafia.

## Reguły grafiku (jedno źródło prawdy)
Zmiany: 7–15 i 15–23 codziennie, po 2 osoby.
Twarde:
1. Brak przydziału przy „nie mogę”.
2. Maksymalnie 1 zmiana dziennie na osobę.
3. 11 h odpoczynku: po 15–23 nie ma 7–15 następnego dnia, również na przełomie tygodni (z historii).
4. Tygodniowy limit godzin na pracownika.
5. 2 osoby na zmianie, a jeśli się nie da, zmiana pusta z powodem.

Miękkie: unikanie „wolę nie”, równe godziny, sprawiedliwy podział weekendów.
Ustalenia: domyślny limit 40 h/tydz. (per pracownik), weekend = sobota + niedziela, sprawiedliwość weekendów liczona z 2 poprzednich tygodni + bieżącego.
Równe godziny = proporcjonalnie do limitu osoby (nie bezwzględnie). Nowa osoba bez historii weekendów = średnia zespołu; osoba z historią bez weekendów musi mieć w `History` jawne 0.
Brak odpowiedzi oznacza, że pracownik jest dostępny i dostaje znacznik w grafiku.
Publikacja: opublikowany grafik można poprawiać ręcznie (nagła zmiana) i rozesłać ponownie; solver go nie nadpisuje; tygodni, które minęły, nie wolno zmieniać. Historia = grafik końcowy z tygodni PUBLISHED, tylko aktywni, niepełne okno skalowane do 2 tygodni.
Daty w testach: `db._today()` ustalane w `conftest.py` (TODAY = 2026-11-30); kod nie może zależeć od zegara bez możliwości podmiany.

## Zasady pracy
- Małe kroki, ale commit obejmuje spójną, działającą całość (np. moduł + testy, poprawki po review). Drobiazgi (jedna linia w .gitignore, literówka) dołączaj do najbliższego sensownego commita, nie commituj ich osobno. Nigdy nie squashować.
- Wiadomości commitów po angielsku (tryb rozkazujący, np. "Add solver timeout").
- **README.md piszę sam.** Nie edytuj go bez wyraźnej prośby.
- Tylko fikcyjne nazwiska i dane.
- Aplikacja musi działać bez tokenu Telegrama (preferencje ręczne w panelu).
- Nowa zależność tylko z jednozdaniowym uzasadnieniem.
- Gdy wymaganie jest niejasne, pytaj, zamiast zgadywać.
- Trzymamy się [PLAN.md](PLAN.md), ale wolno od niego odejść, gdy implementacja tego wymaga. Wtedy jawnie poinformuj użytkownika, co i dlaczego się zmieniło.

## Testy
- Priorytet: solver > rules > cycle. Bot i UI testujemy tylko smoke testami.
- Każdy wynik solvera w testach weryfikujemy przez `rules.blocking_violations()` (musi być pusta), a nie przez logikę solvera. Niedobór obsady z powodem jest widoczny, ale nie blokuje.
- Każda reguła twarda ma osobny test. Do tego przypadki brzegowe: nikt nie odpowiedział, za mało ludzi, przełom tygodni.
- Testy deterministyczne i szybkie. Solver w testach ma krótki limit czasu.

## Subagenci
- `test-writer`: przy pisaniu logiki domenowej (rules, solver, cycle). Pisze tylko w `tests/`.
- `reviewer`: tylko do odczytu. Proponuj go po każdym większym kroku, przed commitem.
