"""Restore the initial reservation and visitor data without deleting history."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from .storage import DEFAULT_DATABASE_PATH, DomainStore


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database",
        default=os.getenv("AURORA_DATABASE_PATH", str(DEFAULT_DATABASE_PATH)),
        help="SQLite database path (defaults to AURORA_DATABASE_PATH or the project database)",
    )
    args = parser.parse_args()
    store = DomainStore(Path(args.database))
    store.initialize()
    store.restore_baseline()
    print(f"Reservas e visitantes restaurados em {store.database_path}; sessões e histórico preservados.")


if __name__ == "__main__":
    main()
