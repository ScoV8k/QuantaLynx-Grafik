"""Punkt wejścia: `uv run grafik` (pusta baza) lub `uv run grafik --demo` (dane przykładowe)."""

from __future__ import annotations

import argparse
import sys

from grafik import db
from grafik.config import load_settings
from grafik.seed import seed_demo


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="grafik", description="Grafik zmian restauracji – panel menadżerki")
    parser.add_argument("--demo", action="store_true", help="załaduj dane przykładowe do pustej bazy")
    parser.add_argument("--host", default="127.0.0.1", help="adres panelu (domyślnie 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="port panelu (domyślnie 8000)")
    args = parser.parse_args(argv)

    try:
        settings = load_settings()
    except ValueError as exc:
        sys.exit(f"Błąd konfiguracji (.env): {exc}")

    conn = db.connect(settings.database_path)
    try:
        if args.demo:
            if db.is_empty(conn):
                planned = seed_demo(conn)
                print(f"Załadowano dane demo. Planowany tydzień: {planned.isoformat()}")
            else:
                print("Baza zawiera już dane, pomijam ładowanie demo.")
    finally:
        conn.close()

    import uvicorn

    from grafik.web.app import create_app

    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print("UWAGA: panel nie ma logowania – każdy w tej sieci może go otworzyć i zmieniać grafik.")
    print(f"Panel: http://{args.host}:{args.port}  (Ctrl+C kończy)")
    uvicorn.run(create_app(settings), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
