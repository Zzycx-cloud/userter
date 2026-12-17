"""Restore a SQLite backup while the bot service is stopped."""

from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path

from dotenv import load_dotenv

from database import Database


async def _restore(database_path: Path, backup_path: Path) -> str | None:
    return await Database(database_path).restore_backup(backup_path)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup_path", type=Path, help="Verified userbot_*.db backup file")
    args = parser.parse_args()
    load_dotenv(override=False)
    database_path = Path(os.getenv("DATABASE_PATH", "data/userbot.db")).expanduser()
    previous = asyncio.run(_restore(database_path, args.backup_path))
    print(f"Restored {args.backup_path} to {database_path}")
    if previous:
        print(f"Previous database retained at {previous}")


if __name__ == "__main__":
    main()
