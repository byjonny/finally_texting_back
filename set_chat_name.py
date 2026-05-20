#!/usr/bin/env python3
"""
Set a local display name for a chat in whatsapp-bridge/store/messages.db.

Usage:
  python3 set_chat_name.py 1234567890123@lid Alice
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "whatsapp-bridge" / "store" / "messages.db"


def main() -> int:
    if len(sys.argv) != 3:
        print("Usage: python3 set_chat_name.py <jid> <name>")
        return 2

    jid = sys.argv[1].strip()
    name = sys.argv[2].strip()
    if not jid or not name:
        print("Both jid and name are required.")
        return 2

    if not DB_PATH.exists():
        print(f"Database not found: {DB_PATH}")
        return 1

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO chats (jid, name, last_message_time)
            VALUES (?, ?, COALESCE((SELECT last_message_time FROM chats WHERE jid = ?), CURRENT_TIMESTAMP))
            ON CONFLICT(jid) DO UPDATE SET name = excluded.name
            """,
            (jid, name, jid),
        )
        conn.commit()

    print(f"Set {jid} name to {name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
