# Grafik zmian dla restauracji
![alt text](<docs/images/demo img.png>)
# 1. Dla kogo i jak było wcześniej

## Identyfikacja problemu

Menadżerka restauracji co tydzień musi sama układać grafik na podstawie preferencji i dostępności pracowników. Preferencje zbierane są na prywatnych czatach na Telegramie w formie zwykłych wiadomości tekstowych. W rezultacie musi przeprowadzić rozmowę z 8 pracownikami na Telegramie.

Następnie, po zebraniu preferencji, menadżerka musi stworzyć grafik samodzielnie, manualnie w Excelu, co zabiera jej ok. 20–30 minut, uwzględniając wcześniej zebraną dostępność pracowników i liczbę przepracowanych przez nich godzin w poprzednich tygodniach.

## Propozycja aplikacji

Mój pomysł polega na zautomatyzowaniu procesu tworzenia grafiku przez menadżerkę poprzez jego automatyczne generowanie na podstawie preferencji pracowników, zbieranych także automatycznie przy pomocy już używanego komunikatora Telegram.

---

# 2. Jak uruchomić

Aplikacja wymaga narzędzia **uv** do uruchomienia.

## Uruchom aplikację

Otwórz aplikację w katalogu głównym projektu i uruchom ją za pomocą komendy:

**Tryb demo** – aplikacja uruchamiana jest z wcześniej wczytanymi 2 tygodniami harmonogramu.

```bash
uv run grafik --demo
```

**Tryb oryginalny** – aplikacja uruchamiana jest bez pracowników i grafików.

```bash
uv run grafik
```

## Otwórz panel

Gdy terminal wyświetli adres panelu, aplikacja powinna być dostępna z poziomu przeglądarki pod adresem:

[http://127.0.0.1:8000](http://127.0.0.1:8000)

## Dodatkowe informacje

### Baza danych

Aplikacja domyślnie zapisuje dane w pliku `data/grafik.db`. Dane są zachowywane po zamknięciu aplikacji.

Uruchomienie aplikacji w trybie demo wczyta i zapisze przykładowe dane do pliku, co poskutkuje wyswietleniam ich również w wersji oryginalnej. W celu wyczyszczenia danych trzeba usunąć plik `data/grafik.db`.

### Telegram

Aplikacja korzysta z tokenu Telegrama. Do jej demonstracji nie jest on potrzebny. Aplikację można uruchomić w trybie symulatora, w którym można samodzielnie zaznaczyć preferencje pracowników (co normalnie wykonuje się przez Telegram).

W ramach testów, do czego zachęcam, można stworzyć swojego bota na Telegramie:

1. Otwórz czat z [@BotFather](https://t.me/BotFather).
2. Wpisz komendę `/newbot` i nadaj nazwę swojemu botowi.
3. W rezultacie otrzymasz token, który należy wkleić do pliku `.env` aplikacji.

Po uruchomieniu aplikacji w czacie z botem wystarczy napisać `/start`. Pojawi się wybór nazwisk pracowników do wybrania z panelu, co powiąże nas (w tym przypadku pracownika) z aplikacją.

---

# Jak to działa

Aplikacja umożliwia zebranie preferencji pracowników dotyczących zmian i wygenerowanie grafiku zmian dla restauracji: po dwie zmiany dziennie (7-15 i 15-23). Każdą zmianę obstawiają 2 osoby.

Workflow aplikacji przedstawiony jest na poniższym diagramie:

<img src="docs/images/diagram.jpeg" alt="Cykl działania aplikacji" width="450">


## Przebieg tygodnia

1. **Zbieranie.** Menadżerka otwiera tydzień w panelu, a bot wysyła każdemu siatkę preferencji zmian. Pracownik zaznacza „mogę”, „wolę nie” albo „nie mogę” i wysyła odpowiedź raz.
2. **Układanie.** Gdy odpowiedzą wszyscy (albo menadżerka zamknie zbieranie), solver układa grafik. Kto nie odpowiedział, jest traktowany jako dostępny.
3. **Sprawdzenie.** Menadżerka może ręcznie zmienić każdą zmianę. Panel ostrzega, gdy poprawka łamie zasady układania grafiku.
4. **Rozesłanie.** Każdy dostaje w Telegramie obrazek grafiku z wyróżnionym własnym wierszem.
5. **Historia i statystyki.** Rozesłane grafiki są historią dla kolejnych tygodni i podstawą miesięcznych statystyk.

## Najważniejsze zasady solvera

Zasady twarde, których nigdy nie łamie:
- nie przydziela zmiany, na którą ktoś zgłosił „nie mogę”;
- daje najwyżej 1 zmianę dziennie na osobę;
- zapewnia 11 h odpoczynku: po 15–23 nie przydziela 7–15 następnego dnia, także z niedzieli na poniedziałek kolejnego tygodnia;
- przestrzega tygodniowego limitu godzin każdej osoby (domyślnie 40 h, ale do zmiany w aplikacji);
- obsadza zmianę 2 osobami, a gdy się nie da, zostawia ją niepełną z opisanym powodem.


Szczegółowy opis każdego kroku ze zrzutami ekranu: [dokumentacja.md → Jak działa aplikacja](dokumentacja.md#jak-dziala).


---

# 3. Najważniejsze decyzje

### Decyzje funkcjonalne 

- Telegram zamiast osobnych kont pracowników. Konta wymagałyby pamiętania haseł i regularnego wchodzenia na stronę. Telegram jest już używannym komunikatorem przez pracowników, więc zdecydowałem się na użycie bota w celu zbierania preferencji i rozsyłania grafiku.

- Rozważałem mały model LLM wyciągający preferencje z wiadomosci z pracownikami. Takie rozwiązanie byłoby dobre w przypadku grupy Telegram na której każdy pisze o swoich preferencjach. Jako że kanał komuinakcj to każdy czat osobno (w sumie 8), uprosciłem to botem i przyciskami które będą szybsze i łatwiejsze w implenetacji.

- Aplikacja musi dać się pokazać bez klucza, a także musi być odporna na przypadek gdzie ktos z jakiegos powodu zrezygnuje z telegrama, a więc istnieje panel "Preferencje ręczne", który można potraktować jako symulator do aplikacji bez powiązanego Telegrama lub można go wykorzystać do wprowadzania ręcznych preferencji w przypadku braku Telegrama przez pracownika.

- Grafik jako obrazek PNG wysyłano bezpoednio do pracownika z podswietleniem jego tabelii. Najwygodniejsza forma, która już jest używana przez menadżerkę.

### Decyzje techniczne

 - Zastosowanie solvera do układania grafiku. Pozwala modelować ograniczenia, których trzeba przestrzegać - jest to najszybsze matematyczne rozwiązanie, bez używania cięższego AI.

 - Zastosowanie bazy danych SQLite. Baza danych jest potrzebna do przetrzymywania poprzednich grafików i aktualnych pracowników. Nie będzie to rozbudowana baza dlatego nie potrzeba rozwiązania chmurowego i SQLite wydaje się wystarczającyh na potrzeby projektu.

- Jinja i HTMX do Frontendu. Zastosowałbym Node.js z React, ale zmniejszy to stack technologiczny do samego pythona, bez dużej ilości JS.

Mniejsze decyzje w funkcjonalnosciach w dokumentacji: [dokumentacja.md → Wymagania](dokumentacja.md#wymagania).


# 4. Gdzie agent się pomylił

Agent nie mylił się często, ponieważ używałem reviewera, który sprawdzał poprawność rozwiązań, a później główny agent sam proponował mi poprawki.

Głównie sam musiałem ingerować w nielicznych przypadkach:

1. Przy dodaniu pierwszej wersji statystyk agent popsuł widok tygodnia. Użył do wyświetlenia statystyk klasy `.split`, która była wykorzystywana w panelu tygodnia. Nadpisało to klasę i spowodowało błąd wyświetlania tygodnia.

2. Agent sam zaimplementował wysyłanie 2 grafików w sytuacji, gdy menadżerka stworzyła już grafik na kolejny tydzień, mimo że plan zakładał wysyłanie 1 grafiku. Rozwiązane to zostało poprzez wprowadzenie nowej komendy `/następny`, wyświetlającej grafik na kolejny tydzień, jeśli już taki istnieje.

# 5. Czego nie zrobiono i co dalej

Zrealizowane zostały wszystkie wczesniejsze założenia i funcjonalnosci.

### Co dalej?

Możnaby było rozwijać aplikacje o konkretne funkcjonalnosci:
1. Dodałbym bardziej elastyczne mozliwosci grafiku. Np. Ktos musi wychodzic godzine wczesniej i bedzie pracowal do 22. Taka elastycznosc wymagalaby dodawania nowych reguł i rozbudowania solvera
2. Wdrożyłbym rozwiązanie na chmurę - tak naprawdę rozwiązanie wymaga tego jesli przez caly czas ma byc mozliwosc zbierania preferencji przez pracownikow (a oni moga to robic w dowolnym momencie)
3. Dodac wymiane zmian bezposrednio miedzy pracownikami.
4. Ewentualny model LLM do czytania preferencji z wiadomosci tekstowych (w tej wersji aplikacji nie jest to do konca potrzebne) - ale do rozwazenia

---

# Testy

867 testów, ok. 20 s, z globalnym limitem 30 s na test. Priorytet: solver, potem reguły, potem cykl. Panel i bot mają testy smoke.

Szczegółowy opis: [dokumentacja.md → Testy](dokumentacja.md#testy).

--------------


w  na podstawie preferencji i zasad tworzenia grafiku takich jak: równe godzinowe obłożenie pracowników, nie dawanie zmian po sobie tym samym osobom itp. Największym problemem jest samo ułożenie grafiku uwzględniającego preferencje, a dodatkowo powtarzalną czasochłonną czynnoscia jest otworzenie czatu z kazdym pracownikiem zebranie i uwzglednienie preferencji.