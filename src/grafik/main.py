"""Punkt wejścia: `uv run grafik` (pusta baza) lub `uv run grafik --demo` (dane przykładowe)."""

from __future__ import annotations

import argparse

from grafik import db
from grafik.config import load_settings
from grafik.seed import seed_demo


def main(argv: list[str] | None = None) -> None:
    settings = load_settings()
    parser = argparse.ArgumentParser(prog="grafik", description="Grafik zmian restauracji")
    parser.add_argument("--demo", action="store_true", help="załaduj dane przykładowe do pustej bazy")
    args = parser.parse_args(argv)

    conn = db.connect(settings.database_path)
    if args.demo:
        if db.is_empty(conn):
            planned = seed_demo(conn)
            print(f"Załadowano dane demo. Planowany tydzień: {planned.isoformat()}")
        else:
            print("Baza zawiera już dane, pomijam ładowanie demo.")
    print(f"Pracownicy: {len(db.list_employees(conn))}. Panel i bot pojawią się w kolejnych etapach.")


if __name__ == "__main__":
    main()
