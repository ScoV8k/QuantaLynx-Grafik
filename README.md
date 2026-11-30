## Identyfikacja Problmeu

Menadżerka restauracji co tydzień musi sama układać grafik na podstawie preferencji i dostępnosci  pracowników. Preferencje zbierane sa na prywatnych czatach na telegramie w formie zwyklych wiadomosci tekstowych. Nastepnie menadżerka musi stworzyć grafik na podstawie preferencji i zasad tworzenia grafiku takich jak: równe godzinowe obłożenie pracowników, nie dawanie zmian po sobie tym samym osobom itp. Największym problemem jest samo ułożenie grafiku uwzględniającego preferencje, a dodatkowo powtarzalną czasochłonną czynnoscia jest otworzenie czatu z kazdym pracownikiem zebranie i uwzglednienie preferencji.

## Moje przemyslenia

Pierwszym pomyslem bylo stworzenie typowej aplikacji do tworzenia harmonogramow z podzialem na konta dla menadzera (osobę tworzącą plan) i pracowników. Pracownicy dostają konta gdzie zaznaczają dostępno do danego dnia a menadzer ktoregos dnia klika w wygenerowanie planu.

Jednak stwierdziłem ze strony pracownika może poniekąd dodawać pracy, ponieważ każdy dostaje dane logowania o których trzeba pamiętać, trzeba pamiętać żeby w odpowiednim czasie wchodzić na strone i pomyałem sobie że można wykorzystać już używany kanał komunikacji czyli telegram i tam zaznaczać preferencje.

Zastanawiam się nad dodaniem modelu LLM który analizowałby wiadomoi w formie tekstowej pracowników, ale na tym etapie wydaje się to wcale nie łatwiejsze niż zaznaczanie pozycji i wymagające większej złożonosci programistycznej/architektonicznej, lecz to rozwiazanie zostaje do rozpatrzenia w przyszlosci i ewentualnej implementacji

## Problemy

Zanim wybrałem bota, do którego piszą pracownicy, rozważałem kilka innych sposobów zbierania preferencji:
- bot dodany do grupy, który czyta wszystkie wiadomości: za ciężkie, trzeba odróżniać wiadomości o grafiku od zwykłej rozmowy, a poza tym pracownicy piszą prywatnie, a nie na grupie
- eksport czatu z Telegrama: działa tylko na komputerze i nie da się go łatwo zautomatyzować
- przekazywanie wiadomości przez menadżerkę do bota poprzez opcje forward: przy prywatnych czatach musiałaby wchodzić w każdy czat osobno i powtarzać to wiele razy. Ta opcja byłaby bardzo atrakcyjna przy grupowym czacie gdzie wszyscy zgłaszają swoje preferencje.

Ostatecznie bot wysyła każdemu pracownikowi siatkę przycisków (7 dni × 2 zmiany) do zaznaczenia. Nie trzeba się logować, bo bot rozpoznaje osobę po koncie Telegram (po jednorazowym powiązaniu konta z nazwiskiem, opisanym w wymaganiach), i nie ma błędów odczytywania tekstu.

Ograniczenie: aplikacja działa na komputerze menadżerki, więc w czasie zbierania preferencji komputer musi być włączony. Docelowo wdrożyłbym ją na serwer w chmurze.

## Główne założenia projektowe
- codziennie 2 zmiany 7-15 i 15-23 po 2 osoby na zmianie
- grafik układany na podstawie preferencji i aktualizowany co tydzień
- przebieg cyklu: menadżerka klika „Rozpocznij zbieranie” w panelu -> bot wysyła pracownikom tabele preferencji -> grafik generuje się sam, gdy odpowiedzą wszyscy, albo gdy menadżerka kliknie „Zamknij zbieranie i generuj grafik” (zwykle w sobotę), także jeśli nie wszystkie preferencje są zebrane -> menadżerka przegląda grafik do akceptacji (może go ręcznie zmienić) -> przycisk „Roześlij grafik” wysyła gotowy plan
- gotowy plan jest w formie tabeli: nazwiska każdej osoby po lewej, dni na górze, a w środku przydzielona zmiana

## Wymagania

### Funkcjonalne
- jeden link Telegram wysyłany do wszystkich pracowników z panelem wyboru swojego nazwiska w telegramie - po wybraniu menadżerka musi potwierdzić na platformie powiązanie nazwisko - konto telegram
- po kliknięciu menadżerki bot wysyła pracownikom siatkę przycisków na telegramie z preferencjami: przy każdej zmianie mogę / nie mogę / wolę nie, plus pole na uwagę dla menadżerki
- preferencje można wysłać raz, bez poprawek
- grafik powstaje automatycznie, gdy odpowiedzą wszyscy, lub na przycisk menadżerki; kto nie odpowie, jest traktowany jako dostępny i oznaczony w grafiku, a jeśli nikt nie odpowie, grafik i tak powstaje
- zasady twarde:
  - brak przydziału przy „nie mogę”
  - max 1 zmiana dziennie na osobę
  - 11 h odpoczynku: po zmianie 15-23 ta sama osoba nie może mieć zmiany 7-15 następnego dnia, także na przełomie tygodni
  - każdy pracownik ma tygodniowy limit godzin
  - 2 osoby na zmianie
- zasady miękkie:
  - unikanie „wolę nie”
  - równe godziny
  - sprawiedliwy podział weekendów (w weekendy jest duże obłożenie, więc ta sama osoba nie może ciągle dostawać weekendów)
- jeśli zmiany nie da się obsadzić, aplikacja pokazuje pustą zmianę razem z powodem
- menadżerka może ręcznie zmieniać grafik, a aplikacja ostrzega o złamaniu zasad
- tryb symulatora: preferencje zaznaczane w panelu za każdego pracownika, bez Telegrama

### Niefunkcjonalne
- uruchomienie jedną komendą
- dane w SQLite, w tym historia poprzednich grafików potrzebna do pilnowania odpoczynku na przełomie tygodni i podziału weekendów
- testy reguł grafiku
- limit czasu solvera i testów, żeby nic się nie zawiesiło

### Na potrzeby projektu
- Jako że według instrukcji dane mają nie być prawdziwe to wszystkie nazwiska na ten moment w aplikacji są wymyślone
- Aplikacja będzie realnie zsynchronizowana z telegramem (wymaga klucza), ale żeby można było przetestować aplikację bez tokenu, dostępny będzie symulator w formie demo (do zaznaczenia preferencji pracowników)