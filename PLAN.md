# Plan budowy (wstępny)

Termin: 3.12.2026. Budżet: ~10 h. Zasada: **po etapie 4 aplikacja ma działać end-to-end bez Telegrama.** Bot jest dodatkiem na działającym rdzeniu, więc gdy zabraknie czasu, tniemy od końca.

Każdy etap kończy się tak:
1. Testy przechodzą (`uv run pytest`).
2. Przegląd subagentem `reviewer`.
3. Poprawki.
4. Commit, a przy większych etapach kilka commitów.

---

## Ustalenia
- Limit godzin: 40 h/tydz. domyślnie, ustawiany per pracownik.
- Weekend: sobota + niedziela.
- Sprawiedliwość weekendów: 2 poprzednie tygodnie z historii (seed wczytuje 2 przykładowe tygodnie).
- Siatka w bocie: kliknięcie przełącza mogę → wolę nie → nie mogę.
- Plan nie jest sztywny: odstępstwa są dozwolone, ale zgłaszane użytkownikowi.

## Etap 0: Szkielet ✅
uv, zależności, struktura, CLAUDE.md, subagenci.

## Etap 1: Model domeny + walidator reguł (~1,5 h)
**Pliki:** `domain.py`, `rules.py`, `tests/conftest.py`, `tests/test_rules.py`
- Typy:
  - `Employee` (id, imię i nazwisko, tygodniowy limit godzin),
  - `ShiftSlot` (dzień 0–6, zmiana: RANO/POPOŁUDNIE),
  - `Availability` (MOGĘ / WOLĘ_NIE / NIE_MOGĘ),
  - `Preferences` (siatka 7×2 + uwaga + flaga „brak odpowiedzi”),
  - `Schedule` (przydziały + puste zmiany z powodem),
  - `History` (ostatni tydzień i liczniki weekendów).
- Funkcja `validate(schedule, employees, prefs, history) -> list[Violation]`. Każde naruszenie ma typ reguły, twarda/miękka, kogo i którego slotu dotyczy oraz czytelny komunikat po polsku.
- **Testy:** test-writer, każda reguła osobno, w tym przełom tygodni.

**Gotowe, gdy:** walidator wykrywa każde naruszenie twarde na ręcznie zbudowanych grafikach.

## Etap 2: Solver CP-SAT (~2 h), najważniejsza część
**Pliki:** `solver.py`, `tests/test_solver.py`
- Zmienne `x[pracownik, dzień, zmiana]`.
- Ograniczenia twarde z CLAUDE.md. Ograniczenie „2 osoby” jest miękkie z bardzo dużą karą (zmienna niedoboru), żeby solver zawsze zwracał wynik.
- Cel: ważona suma kar za:
  - niedobór obsady (ogromna),
  - „wolę nie” (duża),
  - rozrzut godzin (max − min),
  - nierówne weekendy z uwzględnieniem historii.
- Diagnoza pustej zmiany, czyli powód po polsku, np.: „tylko 1 osoba dostępna (3 × nie mogę, 2 × odpoczynek po zmianie wieczornej, 1 × limit godzin)”.
- `max_time_in_seconds` z `.env`. Status (OPTIMAL/FEASIBLE/timeout) zwracany razem z wynikiem.
- **Testy:**
  - każdy wynik przechodzi przez `rules.validate` i nie ma naruszeń twardych,
  - scenariusze: nikt nie odpowiedział, za mało ludzi, wszyscy „wolę nie”, niedziela wieczór → poniedziałek rano, równowaga weekendów po kilku tygodniach, limit czasu na dużej instancji.

**Gotowe, gdy:** solver na realistycznych danych (8–10 osób) daje poprawny grafik w < 2 s.

## Etap 3: Baza SQLite + cykl tygodnia (~1,5 h)
### 3a. Baza (`db.py`, `seed.py`, `tests/test_db.py`)
- `sqlite3` ze stdlib, bez ORM. `PRAGMA foreign_keys=ON`, WAL, `user_version` jako wersja schematu.
- Tabele: `employees` (miękkie usuwanie `active`, `telegram_user_id` po potwierdzeniu), `link_requests`, `weeks` (poniedziałek ISO, status, `solver_status`), `preferences` (wiersz = odpowiedź; PK blokuje drugie wysłanie), `preference_cells`, `assignments` (`source` solver/manual), `empty_shifts`.
- Funkcje zwracają obiekty z `domain.py`; przejścia stanów należą do `cycle.py`.
- `assignments` trzyma stan końcowy po edycjach menadżerki (to on liczy się do historii).
- Po publikacji (rozesłaniu) grafik można dalej poprawiać ręcznie w nagłych sytuacjach: tydzień zostaje PUBLISHED, dostaje `changed_after_publish`, a panel pokazuje „Roześlij poprawiony grafik” (ponowna publikacja, `published_version` + 1). Solver nie nadpisuje opublikowanego grafiku, a status PUBLISHED nie wraca do wcześniejszego (trigger). Sprawdzenie statusu i zapis w jednej transakcji `BEGIN IMMEDIATE`.
- `build_history(week_start)`: tylko tygodnie PUBLISHED; `prev_sunday_evening` tylko z tygodnia przyległego; weekendy z 2 poprzednich tygodni; kto miał tam jakąkolwiek zmianę → jawny wpis (także 0), kto nie miał → brak wpisu (średnia zespołu).
- Dane demo tylko na żądanie: `uv run grafik --demo` (8 fikcyjnych osób, 2 opublikowane tygodnie historii ułożone solverem, bieżący tydzień DRAFT). Bez flagi baza startuje pusta.

### 3b. Cykl (`cycle.py`, `tests/test_cycle.py`)
- Stany tygodnia: `DRAFT → COLLECTING → GENERATED → PUBLISHED`. Przejścia:
  - `start_collecting()`,
  - `submit_preferences()`: jednorazowo, druga próba zwraca błąd,
  - auto-generowanie, gdy odpowiedzą wszyscy,
  - `close_and_generate()`,
  - `edit_assignment()`, które zwraca ostrzeżenia z `rules`,
  - `publish()` oraz ponowne rozesłanie po korekcie (`republish`, gdy `Week.needs_resend`); bot wysyła wtedy poprawiony obrazek z dopiskiem „zmiana w grafiku”.
- Cykl przed akceptacją sprawdza `SolveResult.usable` (NO_SOLUTION daje pusty grafik, który przechodzi `blocking_violations`). Limit czasu solvera z `.env` (`SOLVER_TIME_LIMIT_S`).
- **Testy:** przejścia stanów, jednorazowość preferencji, auto-generowanie, historia trafiająca do solvera. Baza w `tmp_path`.

**Gotowe, gdy:** cały cykl przechodzi w teście bez UI.

## Etap 4: Panel menadżerki + symulator (~2 h), kamień milowy MVP
**Pliki:** `web/app.py`, `web/templates/*`, `web/static/` (Pico.css, HTMX)
- Strony:
  - **Pracownicy:** lista, limit godzin, status powiązania z Telegramem, przycisk „Potwierdź powiązanie”.
  - **Tydzień:** status cyklu, kto odpowiedział, przyciski „Rozpocznij zbieranie” i „Zamknij zbieranie i generuj grafik”.
  - **Symulator:** siatka 7×2 za każdego pracownika, działa bez Telegrama.
  - **Grafik:** tabela z nazwiskami po lewej i dniami u góry, kolory według preferencji, puste zmiany z powodem, znacznik „brak odpowiedzi”, edycja komórki przez HTMX z ostrzeżeniami, sumy godzin, przycisk „Roześlij grafik”.
- `main.py`: `uv run grafik` uruchamia uvicorn i bota w tle, jeśli jest token.
- **Testy:** smoke testy przez `TestClient` (strony się renderują, pełny cykl przez HTTP).

**Gotowe, gdy:** przechodzę cały tydzień w przeglądarce w trybie symulatora.

## Etap 5: Obrazek grafiku (~0,5 h)
**Pliki:** `render.py`
- Pillow rysuje PNG z tymi samymi danymi i kolorami co panel. Font z polskimi znakami trzymamy w repo.
- Podgląd PNG w panelu, a w trybie bez tokenu przycisk „Pobierz obrazek”.
- **Test:** smoke testy (PNG się generuje, wymiary rosną z liczbą osób).

## Etap 6: Bot Telegram (~2 h)
**Pliki:** `bot.py`
- `/start` przez wspólny link, potem przyciski z nazwiskami. Wybór daje status „oczekuje” w panelu, a po potwierdzeniu przez menadżerkę konto jest powiązane.
- Rozpoczęcie zbierania wysyła powiązanym osobom siatkę inline 7×2. Każde kliknięcie przełącza MOGĘ → WOLĘ_NIE → NIE_MOGĘ, a wiadomość jest edytowana na bieżąco. Dalej pole uwagi i „Wyślij”. Po wysłaniu edycja jest zablokowana.
- „Roześlij grafik” wysyła każdemu PNG przez `send_photo`.
- Bot korzysta wyłącznie z `cycle.py`, bez własnej logiki.
- **Testy:** budowanie klawiatury i parsowanie `callback_data` jako czyste funkcje. Bez prawdziwego API.

## Etap 7: Domknięcie (~1 h)
- Uruchomienie od zera na czystym klonie zgodnie z README.
- README: sekcje wymagane w zadaniu piszesz sam. Ja mogę tylko zebrać notatki o decyzjach i pomyłkach agenta.
- Eksport sesji do `sessions/`, prezentacja (do 10 slajdów).

---

## Kolejność cięcia przy braku czasu
1. Bot: uproszczone pole uwagi i powiązanie kont.
2. Obrazek: zostaje tylko podgląd w panelu.
3. Miękka reguła weekendów z historią: zostaje tylko w obrębie tygodnia.

Rdzeń (etapy 1–4) nie podlega cięciu.

## Dziennik decyzji i pomyłek agenta
Na bieżąco notuj w `NOTES.md` (dla siebie, do README):
- decyzje i alternatywy,
- co zmieniło się w trakcie,
- gdzie agent się pomylił i jak to wyszło: test, reviewer czy ręczne sprawdzenie.
