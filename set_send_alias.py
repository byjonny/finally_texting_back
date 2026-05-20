#!/usr/bin/env python3
"""
Map a local chat JID to the JID that should actually receive outbound messages.

Usage:
  python3 set_send_alias.py 1234567890123@lid 49123456789@s.whatsapp.net
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent
ALIASES_PATH = ROOT / "send_aliases.json"
ALLOWLIST_PATH = ROOT / "allowlist.json"


def normalize_jid(value: str) -> str:
    value = value.strip().replace(" ", "")
    if value.startswith("+"):
        value = value[1:]
    return value if "@" in value else f"{value}@s.whatsapp.net"


def read_json(path: Path, default: dict) -> dict:
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")


def main() -> int:
    if len(sys.argv) != 3:
        print("Usage: python3 set_send_alias.py <from_jid> <to_jid_or_phone>")
        return 2

    source = normalize_jid(sys.argv[1])
    target = normalize_jid(sys.argv[2])

    aliases = read_json(ALIASES_PATH, {"aliases": {}})
    aliases.setdefault("aliases", {})[source] = target
    write_json(ALIASES_PATH, aliases)

    allowlist = read_json(ALLOWLIST_PATH, {"tools": {}, "contacts": {}})
    contacts = allowlist.setdefault("contacts", {})
    contact = contacts.setdefault(target, {})
    contact["send"] = True
    contact.setdefault("read", False)
    write_json(ALLOWLIST_PATH, allowlist)

    print(f"Outbound messages to {source} will be sent to {target}")
    print(f"Ensured {target} has send: true in allowlist.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
