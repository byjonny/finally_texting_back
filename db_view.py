#!/usr/bin/env python3
"""
Usage:
  python db_view.py                        # list all chats
  python db_view.py chats <name>           # find chats matching a name
  python db_view.py messages <jid>         # all messages for a chat JID
  python db_view.py watch                  # live-refresh every 2s
"""

import sqlite3
import sys
import os
import time

DB_PATH = os.path.join(os.path.dirname(__file__), "whatsapp-bridge", "store", "messages.db")


def connect():
    if not os.path.exists(DB_PATH):
        print(f"Database not found: {DB_PATH}")
        print("Start the bridge first.")
        sys.exit(1)
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def table_exists(conn, table):
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?", (table,)
    ).fetchone()
    return row is not None


def query_variants(query):
    values = {query}
    if "@" not in query and query:
        values.add(f"{query}@s.whatsapp.net")
        values.add(f"{query}@lid")
    if "@" in query:
        values.add(query.split("@", 1)[0])
    return values


def resolve_chat_jids(conn, query):
    variants = query_variants(query)
    exact = tuple(variants)
    like_args = tuple(f"%{value}%" for value in variants)

    matches = set()
    if exact:
        placeholders = ",".join("?" for _ in exact)
        rows = conn.execute(
            f"SELECT jid FROM chats WHERE jid IN ({placeholders})", exact
        ).fetchall()
        matches.update(r["jid"] for r in rows)

    for pattern in like_args:
        rows = conn.execute(
            "SELECT jid FROM chats WHERE jid LIKE ? OR lower(name) LIKE lower(?)",
            (pattern, pattern),
        ).fetchall()
        matches.update(r["jid"] for r in rows)

    if table_exists(conn, "chat_aliases"):
        if exact:
            placeholders = ",".join("?" for _ in exact)
            rows = conn.execute(
                f"""
                SELECT chat_jid FROM chat_aliases WHERE alias IN ({placeholders})
                UNION
                SELECT alias FROM chat_aliases WHERE chat_jid IN ({placeholders})
                """,
                exact + exact,
            ).fetchall()
            matches.update(r[0] for r in rows)
        for pattern in like_args:
            rows = conn.execute(
                """
                SELECT chat_jid FROM chat_aliases WHERE alias LIKE ? OR chat_jid LIKE ?
                UNION
                SELECT alias FROM chat_aliases WHERE alias LIKE ? OR chat_jid LIKE ?
                """,
                (pattern, pattern, pattern, pattern),
            ).fetchall()
            matches.update(r[0] for r in rows)

    for pattern in like_args:
        rows = conn.execute(
            "SELECT DISTINCT chat_jid FROM messages WHERE sender LIKE ?", (pattern,)
        ).fetchall()
        matches.update(r["chat_jid"] for r in rows)
        if table_exists(conn, "live_events"):
            rows = conn.execute(
                """
                SELECT DISTINCT chat_jid FROM live_events
                WHERE raw_chat_jid LIKE ? OR sender LIKE ? OR raw_sender LIKE ?
                   OR sender_alt LIKE ? OR recipient_alt LIKE ?
                """,
                (pattern, pattern, pattern, pattern, pattern),
            ).fetchall()
            matches.update(r["chat_jid"] for r in rows)

    return sorted(m for m in matches if m)


# ── list all chats ────────────────────────────────────────────────────────────

def cmd_list(conn):
    rows = conn.execute("""
        SELECT c.jid, c.name, c.last_message_time, COUNT(m.id) AS n
        FROM chats c
        LEFT JOIN messages m ON m.chat_jid = c.jid
        GROUP BY c.jid
        ORDER BY c.last_message_time DESC
    """).fetchall()

    if not rows:
        print("No chats yet.")
        return

    print(f"\n{'NAME':<35} {'MSGS':>5}  {'LAST ACTIVE':<20}  JID")
    print("─" * 95)
    for r in rows:
        name = (r["name"] or r["jid"])[:34]
        last = (r["last_message_time"] or "")[:19]
        print(f"{name:<35} {r['n']:>5}  {last:<20}  {r['jid']}")
    print()


# ── find chats by contact name ────────────────────────────────────────────────

def cmd_chats(conn, query):
    rows = conn.execute("""
        SELECT c.jid, c.name, c.last_message_time, COUNT(m.id) AS n
        FROM chats c
        LEFT JOIN messages m ON m.chat_jid = c.jid
        WHERE lower(c.name) LIKE lower(?)
        GROUP BY c.jid
        ORDER BY c.last_message_time DESC
    """, (f"%{query}%",)).fetchall()

    if not rows:
        print(f"No chats matching '{query}'.")
        return

    print(f"\nChats matching '{query}':\n")
    print(f"  {'NAME':<35} {'MSGS':>5}  {'LAST ACTIVE':<20}  JID")
    print("  " + "─" * 90)
    for r in rows:
        name = (r["name"] or r["jid"])[:34]
        last = (r["last_message_time"] or "")[:19]
        print(f"  {name:<35} {r['n']:>5}  {last:<20}  {r['jid']}")
    print()
    print("  → To read messages:  python db_view.py messages <JID>")
    print()


# ── all messages for a JID ────────────────────────────────────────────────────

def cmd_messages(conn, jid):
    chat_jids = resolve_chat_jids(conn, jid)

    if not chat_jids:
        print(f"No chat found for JID '{jid}'.")
        return

    placeholders = ",".join("?" for _ in chat_jids)
    chat_rows = conn.execute(
        f"SELECT jid, name FROM chats WHERE jid IN ({placeholders}) ORDER BY last_message_time DESC",
        tuple(chat_jids),
    ).fetchall()
    names = {r["jid"]: (r["name"] or r["jid"]) for r in chat_rows}
    primary_jid = chat_rows[0]["jid"] if chat_rows else chat_jids[0]
    name = names.get(primary_jid, primary_jid)

    message_rows = conn.execute(f"""
        SELECT id, chat_jid, timestamp, sender, content, is_from_me, media_type, filename, 'messages' AS source
        FROM messages
        WHERE chat_jid IN ({placeholders})
    """, tuple(chat_jids)).fetchall()

    rows = list(message_rows)
    if table_exists(conn, "live_events"):
        live_rows = conn.execute(f"""
            SELECT id, chat_jid, timestamp, sender, content, is_from_me, media_type, filename, 'live' AS source
            FROM live_events
            WHERE chat_jid IN ({placeholders}) OR raw_chat_jid IN ({placeholders})
        """, tuple(chat_jids) + tuple(chat_jids)).fetchall()
        seen = {(r["id"], r["chat_jid"]) for r in message_rows}
        rows.extend(
            r for r in live_rows
            if (r["id"], r["chat_jid"]) not in seen
        )

    msgs = sorted(rows, key=lambda r: r["timestamp"] or "")

    print(f"\n  Chat : {name}")
    print(f"  JID  : {primary_jid}")
    if len(chat_jids) > 1:
        print(f"  Also : {', '.join(j for j in chat_jids if j != primary_jid)}")
    print(f"  Total: {len(msgs)} messages\n")
    print(f"  {'TIME':<17} {'DIR'} {'SENDER':<20}  MESSAGE")
    print("  " + "─" * 90)

    for m in msgs:
        ts = (m["timestamp"] or "")[:16]
        direction = "→" if m["is_from_me"] else "←"
        sender = "you" if m["is_from_me"] else (m["sender"] or "?")[:19]
        if m["media_type"]:
            body = f"[{m['media_type']}: {m['filename'] or ''}]"
        else:
            body = (m["content"] or "")[:100]
        print(f"  {ts:<17} {direction}  {sender:<20}  {body}")
    print()


# ── live watch ────────────────────────────────────────────────────────────────

def cmd_watch():
    seen_chats: set = set()
    seen_count = 0
    print("Watching for new data (Ctrl+C to stop)...\n")

    while True:
        try:
            conn = connect()
            chats = conn.execute(
                "SELECT jid, name, last_message_time FROM chats ORDER BY last_message_time DESC"
            ).fetchall()
            count = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            conn.close()

            for c in chats:
                if c["jid"] not in seen_chats:
                    print(f"  + chat    {(c['name'] or c['jid']):<35}  {c['jid']}")
                    seen_chats.add(c["jid"])

            if count != seen_count:
                diff = count - seen_count
                label = f"+{diff}" if seen_count > 0 else str(count)
                print(f"  + messages stored: {count}  ({label} new)")
                seen_count = count

        except Exception as e:
            print(f"  (error: {e})")

        time.sleep(2)


# ── main ──────────────────────────────────────────────────────────────────────

def main():
    args = sys.argv[1:]

    if not args:
        cmd_list(connect())

    elif args[0] == "chats":
        if len(args) < 2:
            print("Usage: python db_view.py chats <name>")
        else:
            cmd_chats(connect(), " ".join(args[1:]))

    elif args[0] == "messages":
        if len(args) < 2:
            print("Usage: python db_view.py messages <jid>")
        else:
            cmd_messages(connect(), args[1])

    elif args[0] == "watch":
        cmd_watch()

    else:
        print(__doc__)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
