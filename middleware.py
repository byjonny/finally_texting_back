#!/usr/bin/env python3
"""
WhatsApp middleware — sits between the MCP server and the bridge.

Runs on 127.0.0.1:8081. Edit allowlist.json at any time — changes apply
on the next request, no restart needed.

Usage:
  python middleware.py

Test with curl:
  curl -s http://127.0.0.1:8081/allowlist | python3 -m json.tool
  curl -s -X POST http://127.0.0.1:8081/api/send \
    -H "Content-Type: application/json" \
    -d '{"recipient":"49123456789@s.whatsapp.net","message":"hi"}' | python3 -m json.tool
"""

import json
import os
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.request import urlopen, Request
from urllib.error import URLError, HTTPError

BRIDGE_URL  = "http://127.0.0.1:8080"
LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = 8081
ALLOWLIST   = os.path.join(os.path.dirname(os.path.abspath(__file__)), "allowlist.json")
SEND_ALIASES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "send_aliases.json")


# ── config ─────────────────────────────────────────────────────────────────────

def load_config() -> dict:
    try:
        with open(ALLOWLIST) as f:
            return json.load(f)
    except FileNotFoundError:
        print(f"[middleware] ERROR: allowlist.json not found at {ALLOWLIST}", flush=True)
        return {"tools": {}, "contacts": {}}
    except json.JSONDecodeError as e:
        print(f"[middleware] ERROR: allowlist.json parse error: {e}", flush=True)
        return {"tools": {}, "contacts": {}}


def load_send_aliases() -> dict:
    try:
        with open(SEND_ALIASES) as f:
            return json.load(f).get("aliases", {})
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as e:
        print(f"[middleware] ERROR: send_aliases.json parse error: {e}", flush=True)
        return {}


def normalize_jid(recipient: str) -> str:
    recipient = recipient.strip().replace(" ", "")
    if recipient.startswith("+"):
        recipient = recipient[1:]
    return recipient if "@" in recipient else f"{recipient}@s.whatsapp.net"


def resolve_send_jid(jid: str) -> str:
    return load_send_aliases().get(jid, jid)


def can_send(jid: str) -> bool:
    cfg = load_config()
    contact = cfg.get("contacts", {}).get(jid, {})
    return bool(contact.get("send", False))


def can_read(jid: str) -> bool:
    cfg = load_config()
    contact = cfg.get("contacts", {}).get(jid, {})
    return bool(contact.get("read", False))


def readable_jids() -> list[str]:
    cfg = load_config()
    return [jid for jid, perms in cfg.get("contacts", {}).items() if perms.get("read", False)]


# ── HTTP handler ───────────────────────────────────────────────────────────────

class MiddlewareHandler(BaseHTTPRequestHandler):

    def log_message(self, fmt, *args):
        print(f"[middleware] {fmt % args}", flush=True)

    def send_json(self, status: int, body: dict):
        encoded = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", 0))
        return self.rfile.read(length) if length else b""

    def forward(self, path: str, body: bytes) -> tuple[int, dict]:
        url = f"{BRIDGE_URL}{path}"
        req = Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read())
        except HTTPError as e:
            raw = e.read().decode(errors="replace")
            try:
                return e.code, json.loads(raw)
            except json.JSONDecodeError:
                return e.code, {"success": False, "message": raw or e.reason}
        except URLError as e:
            return 502, {"success": False, "message": f"Bridge unreachable: {e.reason}"}
        except json.JSONDecodeError:
            return 502, {"success": False, "message": "Bridge returned invalid JSON"}

    # ── GET /allowlist  (read current config) ──────────────────────────────────
    def do_GET(self):
        if self.path == "/allowlist":
            cfg = load_config()
            self.send_json(200, {
                "tools":    cfg.get("tools", {}),
                "contacts": cfg.get("contacts", {}),
                "send_aliases": load_send_aliases(),
            })
        else:
            self.send_json(404, {"success": False, "message": "Not found"})

    # ── POST /api/send | /api/download ─────────────────────────────────────────
    def do_POST(self):
        body = self.read_body()
        try:
            payload = json.loads(body) if body else {}
        except json.JSONDecodeError:
            self.send_json(400, {"success": False, "message": "Invalid JSON"})
            return

        if self.path == "/api/send":
            recipient = payload.get("recipient", "")
            if not recipient:
                self.send_json(400, {"success": False, "message": "recipient is required"})
                return

            # normalise: bare phone number → JID, then apply explicit send aliases.
            jid = normalize_jid(recipient)
            target_jid = resolve_send_jid(jid)

            if not can_send(target_jid):
                print(f"[middleware] BLOCKED send → {jid} resolved to {target_jid}", flush=True)
                self.send_json(403, {
                    "success": False,
                    "message": f"Sending to {target_jid} is not allowed. "
                               f"Add it to allowlist.json → contacts → send: true."
                })
                return

            if target_jid != jid:
                payload["recipient"] = target_jid
                body = json.dumps(payload).encode()
                print(f"[middleware] ALLOWED  send → {jid} resolved to {target_jid}", flush=True)
            else:
                print(f"[middleware] ALLOWED  send → {target_jid}", flush=True)
            status, result = self.forward("/api/send", body)
            self.send_json(status, result)

        elif self.path == "/api/refresh":
            print("[middleware] ALLOWED  refresh history", flush=True)
            status, result = self.forward("/api/refresh", body or b"{}")
            self.send_json(status, result)

        elif self.path == "/api/download":
            chat_jid = payload.get("chat_jid", "")
            if not chat_jid:
                self.send_json(400, {"success": False, "message": "chat_jid is required"})
                return

            if not can_read(chat_jid):
                print(f"[middleware] BLOCKED download ← {chat_jid}", flush=True)
                self.send_json(403, {
                    "success": False,
                    "message": f"Reading from {chat_jid} is not allowed. "
                               f"Add it to allowlist.json → contacts → read: true."
                })
                return

            print(f"[middleware] ALLOWED  download ← {chat_jid}", flush=True)
            status, result = self.forward("/api/download", body)
            self.send_json(status, result)

        else:
            self.send_json(404, {"success": False, "message": f"Unknown path: {self.path}"})


# ── main ───────────────────────────────────────────────────────────────────────

def main():
    if not os.path.exists(ALLOWLIST):
        print(f"[middleware] ERROR: allowlist.json not found at {ALLOWLIST}")
        sys.exit(1)

    server = HTTPServer((LISTEN_HOST, LISTEN_PORT), MiddlewareHandler)
    print(f"[middleware] Listening on http://{LISTEN_HOST}:{LISTEN_PORT}", flush=True)
    print(f"[middleware] Config:    {ALLOWLIST}", flush=True)
    print(f"[middleware] Bridge:    {BRIDGE_URL}\n", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[middleware] Stopped.")


if __name__ == "__main__":
    main()
