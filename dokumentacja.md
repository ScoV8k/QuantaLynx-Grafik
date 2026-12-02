# Dokumentacja

Spis treści:
1. [Jak działa aplikacja](#jak-dziala)
2. [Wymagania](#wymagania)
3. [Założenia i rozważane rozwiązania](#zalozenia)
4. [Architektura](#architektura)
5. [Solver i reguły](#solver)
6. [Bot Telegram](#bot)
7. [Dane i konfiguracja](#dane)
8. [Testy](#testy)

<a id="jak-dziala"></a>
## Jak działa aplikacja

Tydzień przechodzi przez stany: **DRAFT → COLLECTING** (zbieranie) **→ GENERATED** (do sprawdzenia) **→ PUBLISHED** (rozesłany).

### 0. Powiązanie z Telegramem
Pracownik wysyła botowi `/start` i wybiera swoje nazwisko. W zakładce „Pracownicy” menadżerka ustawia limit godzin każdej osoby.

<img src="docs/images/jak-dziala/tel_nazwisko.PNG" alt="Wybór nazwiska w bocie" width="260">

Wybór trafia do panelu jako prośba o powiązanie. Menadżerka potwierdza ją albo odrzuca:

![Potwierdzenie powiązania](docs/images/jak-dziala/08-potwierdzenie-powiazania.png)

### 1. Zbieranie
Menadżerka klika „Rozpocznij zbieranie”, a bot wysyła wszystkim siatkę preferencji. Grafik ułoży się sam, gdy wszyscy odpowiedzą, albo po „Zamknij zbieranie”. Kto nie odpowiedział, jest traktowany jako dostępny.

![Zbieranie preferencji](docs/images/jak-dziala/01-zbieranie.png)

### 2. Dostępność
Każdy zaznacza w siatce 7 dni × 2 zmiany: **mogę**, **wolę nie** albo **nie mogę**. Może dodać uwagę. Wysyła raz, bez późniejszych zmian. Za osoby bez Telegrama siatkę wypełnia menadżerka w zakładce „Preferencje ręczne”.

<img src="docs/images/jak-dziala/tel_preferencje.PNG" alt="Siatka preferencji w bocie" width="260">

Ta sama siatka w panelu, w zakładce „Preferencje ręczne”:

![Preferencje ręczne](docs/images/jak-dziala/02-preferencje-reczne.png)

### 3. Solver
Solver CP-SAT nigdy nie łamie zasad:
- nie przydziela zmiany przy „nie mogę”;
- daje najwyżej 1 zmianę dziennie;
- po 15–23 nie przydziela 7–15 następnego dnia (11 h odpoczynku);
- przestrzega limitu godzin;
- obsadza 2 osoby na zmianę, a gdy się nie da, zostawia zmianę niepełną z powodem.

Poza tym unika „wolę nie” oraz dzieli godziny i weekendy sprawiedliwie.

### 4. Sprawdzenie i poprawki
Grafik pokazuje osoby, ich zmiany, godziny wobec limitu i obsadę. Czerwony pasek oznacza wypełniony limit.

![Grafik tygodnia](docs/images/jak-dziala/03-grafik.png)

Kliknięcie w komórkę otwiera okno dnia. Przy każdej osobie widać jej preferencję i to, czy złamałaby zasadę.

![Edycja zmiany](docs/images/jak-dziala/04-edycja-zmiany.png)

### 5. Rozesłanie
Menadżerka zatwierdza podgląd, a każdy pracownik dostaje w Telegramie obrazek z wyróżnionym własnym wierszem. Poprawkę po rozesłaniu wysyła się jako nową wersję. Rozesłany tydzień staje się historią dla kolejnych.

![Rozsyłanie](docs/images/jak-dziala/05-rozsylanie.png)

Tak pracownik widzi potwierdzenie swoich preferencji i gotowy grafik w Telegramie:

<img src="docs/images/jak-dziala/tel_gotowy_grafik.PNG" alt="Grafik w Telegramie" width="260">

### 6. Statystyki
Za cały miesiąc, z rozesłanych grafików, dla każdej osoby:
- godziny,
- wynagrodzenie według stawki godzinowej pracownika (domyślnie 32 zł/h, edytowalna w tabeli statystyk),
- liczba odpowiedzi na preferencje,
- zgłoszone „wolę nie” i „nie mogę”.

![Statystyki](docs/images/jak-dziala/07-statystyki.png)

<a id="wymagania"></a>
## Wymagania

### Główne założenia
- Codziennie 2 zmiany, 7–15 i 15–23, po 2 osoby na zmianie.
- Grafik układany na podstawie preferencji i aktualizowany co tydzień.
- Przebieg cyklu: menadżerka klika „Rozpocznij zbieranie” w panelu → bot wysyła pracownikom siatkę preferencji → grafik generuje się sam, gdy odpowiedzą wszyscy, albo gdy menadżerka kliknie „Zamknij zbieranie i generuj grafik” (zwykle w sobotę), także jeśli nie wszystkie preferencje są zebrane → menadżerka przegląda grafik (może go ręcznie zmienić) → „Roześlij grafik” wysyła gotowy plan.
- Gotowy plan ma formę tabeli: nazwiska po lewej, dni u góry, w środku przydzielona zmiana.

### Funkcjonalne
- Jeden link do bota Telegram, wspólny dla wszystkich pracowników. Pracownik wybiera w bocie swoje nazwisko, a menadżerka potwierdza w panelu powiązanie nazwiska z kontem Telegram.
- Po kliknięciu menadżerki bot wysyła pracownikom siatkę przycisków z preferencjami: przy każdej zmianie „mogę” / „wolę nie” / „nie mogę”, plus pole na uwagę dla menadżerki.
- Preferencje można wysłać raz, bez poprawek.
- Grafik powstaje automatycznie, gdy odpowiedzą wszyscy, albo na przycisk menadżerki. Kto nie odpowie, jest traktowany jako dostępny i oznaczony w grafiku. Jeśli nikt nie odpowie, grafik i tak powstaje.
- Zasady twarde:
  - brak przydziału przy „nie mogę”;
  - maksymalnie 1 zmiana dziennie na osobę;
  - 11 h odpoczynku: po zmianie 15–23 ta sama osoba nie może mieć zmiany 7–15 następnego dnia, także na przełomie tygodni;
  - każdy pracownik ma tygodniowy limit godzin;
  - 2 osoby na zmianie.
- Zasady miękkie:
  - unikanie „wolę nie”;
  - równe godziny;
  - sprawiedliwy podział weekendów (w weekendy jest duże obłożenie, więc ta sama osoba nie może ciągle dostawać weekendów).
- Jeśli zmiany nie da się obsadzić, aplikacja pokazuje pustą zmianę razem z powodem.
- Menadżerka może ręcznie zmieniać grafik, a aplikacja ostrzega o złamaniu zasad.
- Preferencje ręczne: menadżerka zaznacza w panelu preferencje za pracownika, bez Telegrama.

### Dodane w trakcie
- Poprawka po rozesłaniu: rozesłany grafik można zmienić ręcznie (nagła sytuacja) i rozesłać ponownie jako nową wersję. Tygodni, które minęły, nie da się zmieniać.
- Planowanie kolejnego tygodnia od razu po rozesłaniu bieżącego.
- „Przypomnij” (ponowna siatka dla osób bez odpowiedzi) i „Roześlij ponownie” (ta sama wersja grafiku).
- „Wyczyść grafik” dla tygodnia, który się jeszcze nie zaczął: przydziały znikają, preferencje zostają, tydzień wraca do zbierania.
- Odłączenie konta Telegram pracownika przez menadżerkę.
- Pobranie obrazka całego grafiku z panelu.
- Zakładka „Statystyki” z podsumowaniem miesiąca i edytowalną stawką godzinową.

### Niefunkcjonalne
- Uruchomienie jedną komendą.
- Dane w SQLite, w tym historia poprzednich grafików potrzebna do pilnowania odpoczynku na przełomie tygodni i podziału weekendów.
- Testy reguł grafiku.
- Limit czasu solvera i testów, żeby nic się nie zawiesiło.
- Aplikacja działa bez tokenu Telegrama.
- Wszystkie nazwiska i dane w aplikacji są fikcyjne.

<a id="zalozenia"></a>
## Założenia i rozważane rozwiązania

### Konta w aplikacji czy Telegram
Pierwszym pomysłem była typowa aplikacja do harmonogramów z kontami dla menadżerki i pracowników: pracownik loguje się i zaznacza dostępność, a menadżerka w wybranym dniu generuje plan. Uznałem jednak, że po stronie pracownika to dodatkowa praca: trzeba pamiętać dane logowania i wejść na stronę w odpowiednim czasie. Dlatego wykorzystałem kanał, którego zespół już używa, czyli Telegram.

### Sposób zbierania preferencji
Zanim wybrałem bota, do którego piszą pracownicy, rozważałem:
- **bota w grupie, który czyta wszystkie wiadomości:** za ciężkie, trzeba odróżniać wiadomości o grafiku od zwykłej rozmowy, a pracownicy piszą prywatnie, nie na grupie;
- **eksport czatu z Telegrama:** działa tylko na komputerze i trudno go zautomatyzować;
- **przekazywanie wiadomości do bota przez menadżerkę (forward):** przy prywatnych czatach musiałaby wchodzić w każdy czat osobno. Ta opcja byłaby atrakcyjna przy czacie grupowym, gdzie wszyscy zgłaszają preferencje.

Ostatecznie bot wysyła każdemu siatkę przycisków 7 dni × 2 zmiany. Nie trzeba się logować, bo bot rozpoznaje osobę po koncie Telegram (po jednorazowym powiązaniu), i nie ma błędów odczytywania tekstu.

Siatka działa jak „pędzel”: wybiera się stan (mogę / wolę nie / nie mogę), a potem klika zmiany albo cały dzień. Telegram Mini App odrzuciłem, bo wymaga publicznego adresu HTTPS.

### Model językowy
Rozważałem model LLM, który czytałby zwykłe wiadomości pracowników. Na tym etapie nie byłoby to łatwiejsze dla pracownika niż zaznaczenie przycisków, a wymagałoby bardziej złożonej architektury. Zostaje do rozważenia w przyszłości.

### Interfejs panelu
Jinja2 + HTMX z własnym arkuszem `app.css`. Rozważałem React, ale wybrałem pozostanie przy Pythonie, bez budowania projektu w Node.js.

### Ograniczenie
Aplikacja działa na komputerze menadżerki, więc w czasie zbierania preferencji komputer musi być włączony. Docelowo wdrożyłbym ją na serwer w chmurze.

<a id="architektura"></a>
## Architektura

Kod jest w `src/grafik/`. Logika domenowa nie zależy od warstw zewnętrznych (panel, bot, obrazek).

| Moduł | Rola |
|---|---|
| `domain.py` | modele i stałe (pracownik, zmiana, preferencje, grafik, historia), bez I/O |
| `rules.py` | niezależny walidator reguł, zwraca listę naruszeń; nie importuje solvera |
| `solver.py` | układanie grafiku solverem CP-SAT z limitem czasu |
| `db.py` | SQLite: pracownicy, tygodnie, preferencje, przydziały, historia |
| `cycle.py` | cykl tygodnia i przejścia stanów; jedyne miejsce reguł procesu |
| `stats.py` | statystyki miesięczne z rozesłanych grafików |
| `render.py` | obrazek PNG grafiku (Pillow) |
| `bot.py`, `telegram_ui.py` | bot Telegram i budowanie jego klawiatur |
| `web/` | panel menadżerki: FastAPI, szablony Jinja2, HTMX |
| `seed.py` | dane demo (`--demo`) |
| `config.py`, `main.py` | ustawienia z `.env` i uruchomienie panelu oraz bota |

Cykl nie wysyła wiadomości sam. Zwraca listę odbiorców, a wysyłką zajmuje się panel albo bot. Bot startuje w tym samym procesie co panel. Gdy tokenu nie ma albo jest błędny, aplikacja działa dalej bez Telegrama.

Stany tygodnia:

| Stan | Znaczenie | Dostępne akcje |
|---|---|---|
| DRAFT | tydzień utworzony | rozpocznij zbieranie |
| COLLECTING | zbieranie preferencji | przypomnij, zamknij i generuj |
| GENERATED | grafik do sprawdzenia | edycja zmian, ułóż ponownie, wyczyść, roześlij |
| PUBLISHED | grafik rozesłany | poprawka i ponowne rozesłanie, roześlij ponownie, zaplanuj kolejny tydzień |

<a id="solver"></a>
## Solver i reguły

Solver to CP-SAT z biblioteki OR-Tools. Dla każdej osoby i każdej zmiany ma zmienną „pracuje / nie pracuje”. Reguły twarde są ograniczeniami modelu. Wyjątkiem jest obsada 2 osób: niedobór ma ogromną karę, dzięki czemu solver zawsze zwraca grafik, a niedoobsadzona zmiana dostaje powód, np. „tylko 1 osoba dostępna (3× nie mogę, 2× odpoczynek po zmianie 15–23)”.

Cel to ważona suma kar, od najważniejszej:

| Kara | Waga | Opis |
|---|---|---|
| niedobór obsady | 10 000 000 | za każde brakujące miejsce na zmianie |
| „wolę nie” | 1 000 | za każdy przydział przy „wolę nie” |
| weekendy | 100 | kwadrat liczby zmian weekendowych (2 poprzednie tygodnie + bieżący) |
| godziny | 1 × współczynnik osoby | kwadrat liczby zmian ważony limitem, więc godziny wyrównują się proporcjonalnie do etatu |

„Wolę nie” ma pierwszeństwo przed wyrównaniem godzin i weekendów. Nowa osoba bez historii weekendów dostaje średnią zespołu. Solver ma limit czasu (`SOLVER_TIME_LIMIT_S`, domyślnie 10 s), a na danych restauracji kończy w ułamku sekundy.

Walidator `rules.py` sprawdza każdy grafik niezależnie od solvera: wynik solvera, ręczne poprawki menadżerki i grafik przed rozesłaniem. Naruszenia mają typ, wagę (twarda / miękka), osobę i zmianę oraz komunikat po polsku. Miękkie reguły mają tolerancję: różnica godzin większa niż jedna zmiana albo różnica zmian weekendowych większa niż 2 daje ostrzeżenie.

<a id="bot"></a>
## Bot Telegram

Komendy:
- `/start` – wybór nazwiska i prośba o powiązanie konta;
- `/grafik` – grafik bieżącego tygodnia;
- `/nastepny` – grafik kolejnego tygodnia, jeśli jest już rozesłany;
- `/pomoc` – lista komend;
- `/anuluj` – przerwanie wpisywania uwagi.

Bot wysyła siatkę preferencji, przypomnienia i obrazek grafiku z wyróżnionym wierszem odbiorcy. Informuje też pracownika o odłączeniu konta i o wycofaniu rozesłanego grafiku. Po rozesłaniu panel pokazuje raport: komu wiadomość nie dotarła i kto nie ma Telegrama (grafik trzeba mu przekazać osobiście).

<a id="dane"></a>
## Dane i konfiguracja

Dane są w SQLite (`data/grafik.db`). Najważniejsze tabele: `employees`, `link_requests`, `weeks`, `preferences` z `preference_cells`, `assignments`, `empty_shifts` i `note_drafts` (szkic uwagi z bota).

Historia dla kolejnych tygodni to końcowy stan grafików rozesłanych, z ręcznymi poprawkami, tylko dla aktywnych pracowników. Odpoczynek na przełomie tygodni sprawdzany jest z poprzedniego tygodnia, a weekendy liczone z 2 poprzednich tygodni (niepełne okno jest skalowane).

Ustawienia w pliku `.env` (wzór w `.env.example`):

| Zmienna | Domyślnie | Opis |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | puste | token bota od @BotFather; puste = tryb bez Telegrama |
| `DATABASE_PATH` | `data/grafik.db` | ścieżka do bazy |
| `SOLVER_TIME_LIMIT_S` | 10 | limit czasu solvera w sekundach |

<a id="testy"></a>
## Testy

```bash
uv run pytest
```

867 testów, ok. 20 s, z globalnym limitem 30 s na test. Priorytet: solver, potem reguły, potem cykl. Panel i bot mają testy smoke.

- Każdy wynik solvera w testach sprawdza niezależny walidator (`rules.blocking_violations()` musi być pusta), a nie logika solvera.
- Każda reguła twarda ma osobny test. Do tego przypadki brzegowe: nikt nie odpowiedział, za mało ludzi, przełom tygodni.
- Daty w testach są stałe (dzisiaj = 30.11.2026), więc wyniki nie zależą od zegara.
- Bot jest testowany bez prawdziwego API Telegrama: klawiatury i dane przycisków jako czyste funkcje.

Co testuje każdy plik w `tests/`:

| Plik | Co sprawdza |
|---|---|
| `test_solver.py` | solver: każda reguła twarda, unikanie „wolę nie”, równe godziny i weekendy, za mało ludzi (puste zmiany z powodem), przełom tygodni, limit czasu |
| `test_rules.py` | walidator na ręcznie zbudowanych grafikach: każda reguła twarda osobno, reguły miękkie i ich tolerancje |
| `test_cycle.py` | cykl tygodnia: dozwolone przejścia stanów, jednorazowe preferencje, automatyczne generowanie, edycja i rozesłanie z potwierdzeniem, poprawki po rozesłaniu, czyszczenie grafiku, scenariusz przez kilka tygodni |
| `test_db.py` | baza SQLite: zapis i odczyt pracowników, preferencji i grafików, blokada drugiej odpowiedzi, budowanie historii, powiązania z Telegramem |
| `test_stats.py` | statystyki miesięczne: granice miesiąca, tydzień na przełomie miesięcy, godziny, wynagrodzenie, liczniki preferencji |
| `test_render.py` | obrazek grafiku: wymiary, kolory komórek, wyróżniony wiersz, polskie znaki, przypadki brzegowe (0, 1 i wiele osób) |
| `test_bot.py` | bot na atrapach Telegrama: powiązanie konta, wysyłanie siatki i preferencji, uwaga, rozsyłanie grafiku i raport błędów wysyłki |
| `test_telegram_ui.py` | czyste funkcje bota: odczyt danych przycisków, siatka z „pędzlem”, teksty wiadomości |
| `test_web.py` | testy smoke panelu: strony się wyświetlają, pełny cykl przez HTTP z preferencjami ręcznymi, edycja zmian, rozsyłanie, statystyki |
| `test_seed.py` | dane demo: 8 osób, 2 rozesłane tygodnie historii bez naruszeń, powtarzalność |
| `test_config.py` | ustawienia z `.env`: wartości domyślne, brak tokenu, błędny limit czasu |
| `test_smoke.py` | import całej aplikacji bez błędów |
