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

### 3b. Cykl (`cycle.py`, `config.py`, `tests/test_cycle.py`)
- Cykl jest jedynym miejscem reguł procesu; nie wysyła wiadomości, tylko zwraca komu wysłać (panel/bot wysyłają).
- Przejścia:
  - `start_collecting` (DRAFT → COLLECTING, zwraca odbiorców siatki),
  - `submit_preferences` (tylko COLLECTING, jednorazowo, tylko aktywni; gdy odpowiedzą wszyscy aktywni → automatyczne generowanie),
  - `close_and_generate` (COLLECTING → GENERATED mimo braków),
  - `regenerate` (GENERATED, wymaga potwierdzenia, nadpisuje ręczne poprawki),
  - `edit_slot` (GENERATED/PUBLISHED, nie dla minionych tygodni; zwraca ostrzeżenia z `rules`),
  - `publish` (GENERATED lub PUBLISHED z `needs_resend`; przy naruszeniach blokujących wymaga potwierdzenia; zwraca odbiorców i wersję).
- Generowanie: blokada, gdy poprzedni tydzień istnieje, nie jest PUBLISHED i jeszcze trwa (nie minął). Miniony nieopublikowany tydzień jest zablokowany na stałe (nie da się go już opublikować), liczy się jak pusty (brak historii) i NIE blokuje kolejnego tygodnia; solver poza transakcją; `usable=False` → nic nie zapisujemy, tydzień zostaje w COLLECTING; zapis grafiku + zmiana statusu atomowo i tylko jeśli stan się nie zmienił (dwie jednoczesne ostatnie odpowiedzi nie generują dwa razy).
- Brak ponownego otwierania zbierania (spóźnione osoby = ręczna poprawka).
- Po rozesłaniu grafiku można od razu zaplanować kolejny tydzień (`plan_next_week`); panel i preferencje ręczne pracują na najbliższym nierozesłanym tygodniu (`working_week`).
- `week_overview`: status, wersja, kto odpowiedział, uwagi, grafik, naruszenia, godziny i weekendy, dostępne akcje.
- `config.py`: `Settings` z `.env` (`DATABASE_PATH`, `SOLVER_TIME_LIMIT_S`, `TELEGRAM_BOT_TOKEN`).
- **Testy:** tabela przejść, preferencje, auto-generowanie (także podwójne), poprzedni tydzień, solver bez rozwiązania, edycja i publikacja z potwierdzeniem, scenariusz end-to-end przez dwa tygodnie.

**Gotowe, gdy:** cały cykl przechodzi w teście bez UI.

## Etap 4: Panel menadżerki + preferencje ręczne (~2 h), kamień milowy MVP
**Pliki:** `web/app.py`, `web/templates/*`, `web/static/` (`app.css`, `app.js`, HTMX)
- Strony:
  - **Pracownicy:** lista, limit godzin, status powiązania z Telegramem, przycisk „Potwierdź powiązanie”.
  - **Tydzień:** status cyklu, kto odpowiedział, przyciski „Rozpocznij zbieranie” i „Zamknij zbieranie i generuj grafik”.
  - **Preferencje ręczne** (dawniej „symulator”): siatka 7×2 za każdego pracownika, działa bez Telegrama.
  - **Grafik:** tabela z nazwiskami po lewej i dniami u góry, kolory według preferencji, puste zmiany z powodem, znacznik „brak odpowiedzi”, edycja komórki przez HTMX z ostrzeżeniami, sumy godzin, przycisk „Roześlij grafik”.
  - Przed publikacją panel wyraźnie wylicza wszystkie niedoobsadzone zmiany (także te z powodem „ręczna zmiana menadżerki”), żeby przypadkowe usunięcie osoby nie przeszło niezauważone. Edycja Nd 15-23 pokazuje też ostrzeżenia z następnego tygodnia.
- `main.py`: `uv run grafik` uruchamia uvicorn i bota w tle, jeśli jest token.
- **Testy:** smoke testy przez `TestClient` (strony się renderują, pełny cykl przez HTTP).

**Gotowe, gdy:** przechodzę cały tydzień w przeglądarce bez Telegrama (preferencje ręczne).

## Etap 5: Obrazek grafiku (~0,5 h)
**Pliki:** `render.py`, `assets/fonts/` (Inter TTF + OFL), `tests/test_render.py`
- `render_schedule(week_start, employees, schedule, version, corrected, highlight)` → PNG (bajty), szerokość 1280 px (Telegram nie zmniejsza), wysokość zależna od liczby osób; rysowane w 2× i skalowane (ostry tekst).
- Wygląd jak tabela w panelu: nazwiska po lewej, dni u góry, kafelki 7–15 / 15–23, weekend wyszarzony, linie siatki, kolumna godzin, stopka z legendą i niepełną obsadą. Bez znaczników roboczych („wolę nie”, ostrzeżenia).
- Decyzje: każdy pracownik dostaje obrazek z **wyróżnionym własnym wierszem**; wysyłka jako **zdjęcie**; po korekcie nagłówek **„Wersja N · poprawiony”** (bez zaznaczania pojedynczych komórek); kolumna godzin zostaje.
- Dwie wersje: **Telegram** (`telegram_image`: 1280 px, wyróżniony wiersz odbiorcy, bez kolumny godzin) i **pobranie** (`download_image`: cały grafik z godzinami, 2560 px).
- Założenie: zespół do ~18 osób – zdjęcie mieści się w 1280 px dłuższego boku, więc Telegram go nie zmniejsza; bez dzielenia na części.
- Na obrazku tylko aktywni (jak w panelu); zmiana obsadzona przez osobę spoza zespołu liczy się jako niepełna obsada.
- Panel: podgląd wersji Telegram w oknie rozsyłania (`/tydzien/{id}/obrazek.png`) i „Pobierz obrazek” (`?pobierz=1`) na rozesłanym tygodniu.
- **Testy:** PNG 1280 px, wysokość rośnie z liczbą osób, przypadki brzegowe (0/1/25 osób, długie nazwisko, dwie zmiany jednego dnia), polskie znaki, kolor komórek w wyliczonych miejscach, endpoint PNG.

## Etap 6: Bot Telegram (~2 h)
**Pliki:** `bot.py`
- `/start` przez wspólny link, potem przyciski z nazwiskami. Wybór daje status „oczekuje” w panelu, a po potwierdzeniu przez menadżerkę konto jest powiązane.
- Rozpoczęcie zbierania wysyła powiązanym osobom siatkę inline 7×2. Każde kliknięcie przełącza MOGĘ → WOLĘ_NIE → NIE_MOGĘ, a wiadomość jest edytowana na bieżąco. Dalej pole uwagi i „Wyślij”. Po wysłaniu edycja jest zablokowana.
- „Roześlij grafik” wysyła każdemu PNG przez `send_photo`.
- Bot korzysta wyłącznie z `cycle.py`, bez własnej logiki.
- Funkcje cyklu są synchroniczne (solver do `SOLVER_TIME_LIMIT_S`): bot woła je przez `asyncio.to_thread`, każde wywołanie z własnym połączeniem do bazy.
- **Testy:** budowanie klawiatury i parsowanie `callback_data` jako czyste funkcje. Bez prawdziwego API.
- **Ustalenia (etap 6):**
  - bot startuje w `lifespan` FastAPI (ta sama pętla, polling); zły token lub brak sieci = ostrzeżenie i tryb bez Telegrama (preferencje ręczne);
  - siatka z „pędzlem” (wiersz mogę / wolę nie / nie mogę, klik w zmianę lub dzień, ponowny klik = ✅); stan w `callback_data` (pędzel + 14 cyfr); uwaga do 200 znaków w tabeli `note_drafts` (przetrwa restart). Mini App Telegrama odrzucona: wymaga publicznego HTTPS;
  - panel woła bota przez `TelegramNotifier`, który zwraca raport wysyłki (komu nie dotarło i dlaczego);
  - osoby bez Telegrama: lista „przekaż osobiście” po rozesłaniu;
  - przycisk „Przypomnij” w panelu (ponowna siatka dla powiązanych bez odpowiedzi) i „Roześlij ponownie” (ta sama wersja, bez zmiany numeru);
  - zdjęcia grafiku bez podpisu (poprawkę widać na obrazku); `/grafik` = bieżący tydzień, `/nastepny` = kolejny; w trakcie poprawki komunikat zamiast grafiku;
  - bot obsługuje aktualizacje równolegle (solver po ostatniej odpowiedzi nie blokuje kliknięć).
  - aktualizacje jednej osoby po kolei (blokada w `user_data`), uwaga ze szkicu czytana w transakcji zapisu preferencji;
  - menadżerka może odłączyć konto Telegram (bot informuje tę osobę);
  - „Wyczyść grafik” dla tygodnia, który się nie zaczął: przydziały znikają, preferencje zostają, tydzień wraca do zbierania; rozesłany grafik jest wycofywany (licznik `withdrawals` + trigger, przestaje liczyć się do historii, bot informuje pracowników); zablokowane, gdy kolejny tydzień ma już grafik.

## Etap 6b: Statystyki miesięczne i wygoda edycji (dodane 30.11)
**Pliki:** `stats.py`, `cycle.month_overview`, `db.published_weeks_between`, `web/templates/stats.html`, `tests/test_stats.py`
- Zakładka „Statystyki” (`/statystyki?miesiac=RRRR-MM`): tylko rozesłane tygodnie (stan końcowy); aktywni zawsze, nieaktywni tylko z godzinami w danym miesiącu (wynagrodzenie się należy); zmiana należy do miesiąca według daty dnia (tydzień na przełomie dzieli się).
- Pracownik: godziny w miesiącu (bez limitu górnego), wynagrodzenie według stawki pracownika (`Employee.hourly_rate`, domyślnie `HOURLY_RATE_PLN` = 32 zł/h, edycja w tabeli statystyk), odpowiedzi na preferencje (tygodnie z odpowiedzią / tygodnie z grafikiem), zgłoszone „wolę nie” i „nie mogę” w dniach miesiąca. Zespół: suma godzin i wynagrodzeń. Bez eksportu CSV.
- Grafik tygodnia: wypełniony limit (np. 40/40 h) = czerwony pasek w kolumnie godzin; tylko panel, nie obrazek.
- Klik w pustą komórkę grafiku otwiera edycję dnia (okno zmiany z przełącznikiem 7–15 / 15–23, najpierw niepełna zmiana, klikniętą osobę wyróżniono).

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
