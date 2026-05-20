#!/usr/bin/env python3
"""
Local WhatsApp drafting module.

Used by:
  web.py

API:
  GET    /health
  GET    /drafts?status=pending
  GET    /drafts/{draft_id}
  PATCH  /drafts/{draft_id}          {"draft_text": "..."}
  POST   /drafts/{draft_id}/approve
  POST   /drafts/{draft_id}/reject   {"reason": "..."}
  POST   /scan

The server continuously scans readable chats from ../allowlist.json. It creates
drafts for conversations where the latest message appears to need a response,
but it only sends after a draft is explicitly approved through the API.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from dotenv import load_dotenv
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

try:
    from openai import AsyncOpenAI
except ImportError:  # pragma: no cover - dependency is declared in pyproject
    AsyncOpenAI = None


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
load_dotenv(HERE / ".env")

ALLOWLIST_PATH = ROOT / "allowlist.json"
SEND_ALIASES_PATH = ROOT / "send_aliases.json"
MESSAGES_DB_PATH = ROOT / "whatsapp-bridge" / "store" / "messages.db"
STORE_PATH = Path(os.getenv("DRAFT_STORE_PATH", ROOT / "drafts.json"))
CONTEXT_PATH = Path(os.getenv("AGENT_CONTEXT_PATH", ROOT / "agent_context.md"))
MIDDLEWARE_SEND_URL = os.getenv("MIDDLEWARE_SEND_URL", "http://127.0.0.1:8081/api/send")
MIDDLEWARE_REFRESH_URL = os.getenv("MIDDLEWARE_REFRESH_URL", "http://127.0.0.1:8081/api/refresh")

POLL_SECONDS = int(os.getenv("DRAFT_POLL_SECONDS", "120"))
MESSAGES_PER_CHAT = int(os.getenv("DRAFT_MESSAGES_PER_CHAT", "20"))

class DraftUpdate(BaseModel):
    draft_text: str = Field(min_length=1)


class RejectRequest(BaseModel):
    reason: str | None = None


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_allowlist() -> dict[str, Any]:
    try:
        return json.loads(ALLOWLIST_PATH.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {"tools": {}, "contacts": {}}


def load_send_aliases() -> dict[str, str]:
    try:
        return json.loads(SEND_ALIASES_PATH.read_text()).get("aliases", {})
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def normalize_jid(recipient: str) -> str:
    recipient = recipient.strip().replace(" ", "")
    if recipient.startswith("+"):
        recipient = recipient[1:]
    return recipient if "@" in recipient else f"{recipient}@s.whatsapp.net"


def resolve_send_jid(jid: str) -> str:
    normalized = normalize_jid(jid)
    return load_send_aliases().get(normalized, normalized)


def load_agent_context() -> str:
    try:
        return CONTEXT_PATH.read_text().strip()
    except FileNotFoundError:
        return ""


def readable_chats() -> list[str]:
    contacts = load_allowlist().get("contacts", {})
    return [jid for jid, perms in contacts.items() if perms.get("read")]


def can_send(jid: str) -> bool:
    target_jid = resolve_send_jid(jid)
    return bool(load_allowlist().get("contacts", {}).get(target_jid, {}).get("send"))


def ensure_store() -> None:
    if not STORE_PATH.exists():
        STORE_PATH.write_text(json.dumps({"drafts": [], "state": {}}, indent=2))


class DraftStore:
    def __init__(self, path: Path):
        self.path = path
        self.lock = asyncio.Lock()
        ensure_store()

    def _read(self) -> dict[str, Any]:
        ensure_store()
        try:
            return json.loads(self.path.read_text())
        except json.JSONDecodeError:
            return {"drafts": [], "state": {}}

    def _write(self, data: dict[str, Any]) -> None:
        tmp = self.path.with_suffix(f"{self.path.suffix}.tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
        tmp.replace(self.path)

    async def list_drafts(self, status: str | None = None) -> list[dict[str, Any]]:
        async with self.lock:
            drafts = self._read().get("drafts", [])
            if status:
                drafts = [d for d in drafts if d.get("status") == status]
            return sorted(drafts, key=lambda d: d.get("created_at", ""), reverse=True)

    async def get_draft(self, draft_id: str) -> dict[str, Any]:
        async with self.lock:
            for draft in self._read().get("drafts", []):
                if draft.get("id") == draft_id:
                    return draft
        raise HTTPException(status_code=404, detail="Draft not found")

    async def source_has_draft(self, chat_jid: str, source_message_id: str) -> bool:
        async with self.lock:
            for draft in self._read().get("drafts", []):
                if draft.get("chat_jid") == chat_jid and draft.get("source_message_id") == source_message_id:
                    return True
            return False

    async def add_draft(self, draft: dict[str, Any]) -> dict[str, Any]:
        async with self.lock:
            data = self._read()
            data.setdefault("drafts", []).append(draft)
            self._write(data)
            return draft

    async def update_draft(self, draft_id: str, **changes: Any) -> dict[str, Any]:
        async with self.lock:
            data = self._read()
            for draft in data.get("drafts", []):
                if draft.get("id") == draft_id:
                    draft.update(changes)
                    draft["updated_at"] = now_iso()
                    self._write(data)
                    return draft
        raise HTTPException(status_code=404, detail="Draft not found")

    async def get_chat_state(self, chat_jid: str) -> dict[str, Any]:
        async with self.lock:
            return self._read().setdefault("state", {}).get(chat_jid, {})

    async def update_chat_state(self, chat_jid: str, **changes: Any) -> None:
        async with self.lock:
            data = self._read()
            state = data.setdefault("state", {}).setdefault(chat_jid, {})
            state.update(changes)
            state["last_scanned_at"] = now_iso()
            self._write(data)

    async def raw_state(self) -> dict[str, Any]:
        async with self.lock:
            return self._read().get("state", {})


store = DraftStore(STORE_PATH)
router = APIRouter()
scan_lock = asyncio.Lock()
poll_task: asyncio.Task | None = None
EventListener = Callable[[dict[str, Any]], Awaitable[None]]
event_listeners: set[EventListener] = set()


def add_event_listener(listener: EventListener) -> None:
    event_listeners.add(listener)


def remove_event_listener(listener: EventListener) -> None:
    event_listeners.discard(listener)


async def emit_event(event: dict[str, Any]) -> None:
    if not event_listeners:
        return
    await asyncio.gather(*(listener(event) for listener in list(event_listeners)), return_exceptions=True)


async def start_drafting() -> None:
    global poll_task
    if poll_task and not poll_task.done():
        return
    poll_task = asyncio.create_task(poll_loop())


async def stop_drafting() -> None:
    global poll_task
    if not poll_task:
        return
    poll_task.cancel()
    try:
        await poll_task
    except asyncio.CancelledError:
        pass
    poll_task = None


def recent_messages(chat_jid: str, limit: int) -> list[dict[str, Any]]:
    if not MESSAGES_DB_PATH.exists():
        return []

    conn = sqlite3.connect(MESSAGES_DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT
                messages.id,
                messages.chat_jid,
                messages.sender,
                messages.content,
                messages.timestamp,
                messages.is_from_me,
                messages.media_type,
                chats.name AS chat_name
            FROM messages
            JOIN chats ON messages.chat_jid = chats.jid
            WHERE messages.chat_jid = ?
            ORDER BY messages.timestamp DESC
            LIMIT ?
            """,
            (chat_jid, limit),
        ).fetchall()
    finally:
        conn.close()

    messages = [dict(row) for row in rows]
    messages.reverse()
    return messages


def render_messages(messages: list[dict[str, Any]]) -> str:
    lines = []
    for msg in messages:
        sender = "Me" if msg.get("is_from_me") else (msg.get("sender") or "Them")
        content = msg.get("content") or f"[{msg.get('media_type') or 'media'}]"
        lines.append(f"[{msg.get('timestamp')}] {sender}: {content}")
    return "\n".join(lines)


def heuristic_decision(messages: list[dict[str, Any]]) -> dict[str, Any]:
    latest = messages[-1] if messages else {}
    if not latest or latest.get("is_from_me"):
        return {"needs_response": False, "draft_reply": "", "reason": "Latest message is from me."}
    content = (latest.get("content") or "").strip()
    if not content:
        return {"needs_response": False, "draft_reply": "", "reason": "Latest inbound message has no text content."}
    return {
        "needs_response": True,
        "draft_reply": "Thanks for the message. I will get back to you soon.",
        "reason": "Latest message is inbound; OPENAI_API_KEY is unavailable, so a conservative placeholder was used.",
    }


async def llm_decision(chat_jid: str, chat_name: str | None, messages: list[dict[str, Any]]) -> dict[str, Any]:
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key or api_key.startswith("sk-your") or AsyncOpenAI is None:
        return heuristic_decision(messages)

    model = os.getenv("OPENAI_MODEL", "gpt-4o")
    client = AsyncOpenAI(api_key=api_key)
    prompt = {
        "chat_jid": chat_jid,
        "chat_name": chat_name,
        "messages": render_messages(messages),
        "user_context": load_agent_context(),
    }
    response = await client.chat.completions.create(
        model=model,
        response_format={"type": "json_object"},
        messages=[
            {
                "role": "system",
                "content": (
                    "You draft WhatsApp replies for the user. Decide whether the user likely needs "
                    "to respond to the conversation. Be conservative: do not draft if the latest "
                    "message is from the user, if the conversation seems complete, or if a reply "
                    "would require facts you do not know. Return JSON with keys: needs_response "
                    "(boolean), draft_reply (string), reason (string). Draft in the user's likely "
                    "tone, concise and natural. Use the provided user_context for style, contact "
                    "notes, preferences, and constraints. Never claim the message was sent."
                ),
            },
            {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
        ],
    )

    raw = response.choices[0].message.content or "{}"
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {"needs_response": False, "draft_reply": "", "reason": f"Model returned invalid JSON: {raw[:200]}"}

    return {
        "needs_response": bool(parsed.get("needs_response")),
        "draft_reply": str(parsed.get("draft_reply") or "").strip(),
        "reason": str(parsed.get("reason") or "").strip(),
    }


async def scan_chat(chat_jid: str) -> dict[str, Any]:
    messages = recent_messages(chat_jid, MESSAGES_PER_CHAT)
    if not messages:
        await store.update_chat_state(chat_jid, empty=True)
        return {"chat_jid": chat_jid, "created": False, "reason": "No messages found."}

    latest = messages[-1]
    latest_id = latest["id"]
    state = await store.get_chat_state(chat_jid)
    if state.get("last_seen_message_id") == latest_id:
        return {"chat_jid": chat_jid, "created": False, "reason": "No new latest message."}

    if latest.get("is_from_me"):
        await store.update_chat_state(chat_jid, last_seen_message_id=latest_id)
        return {"chat_jid": chat_jid, "created": False, "reason": "Latest message is from me."}

    if await store.source_has_draft(chat_jid, latest_id):
        await store.update_chat_state(chat_jid, last_seen_message_id=latest_id)
        return {"chat_jid": chat_jid, "created": False, "reason": "Draft already exists for latest message."}

    decision = await llm_decision(chat_jid, latest.get("chat_name"), messages)
    if not decision["needs_response"] or not decision["draft_reply"]:
        await store.update_chat_state(chat_jid, last_seen_message_id=latest_id)
        return {"chat_jid": chat_jid, "created": False, "reason": decision.get("reason") or "No response needed."}

    created_at = now_iso()
    draft = {
        "id": str(uuid.uuid4()),
        "chat_jid": chat_jid,
        "chat_name": latest.get("chat_name"),
        "source_message_id": latest_id,
        "source_message_timestamp": latest.get("timestamp"),
        "status": "pending",
        "draft_text": decision["draft_reply"],
        "reason": decision.get("reason", ""),
        "messages_preview": messages[-8:],
        "created_at": created_at,
        "updated_at": created_at,
    }
    await store.add_draft(draft)
    await store.update_chat_state(chat_jid, last_seen_message_id=latest_id)
    await emit_event({"type": "draft_created", "draft": draft})
    return {"chat_jid": chat_jid, "created": True, "draft_id": draft["id"]}


async def scan_allowed_chats() -> dict[str, Any]:
    async with scan_lock:
        results = []
        for chat_jid in readable_chats():
            try:
                results.append(await scan_chat(chat_jid))
            except Exception as exc:
                results.append({"chat_jid": chat_jid, "created": False, "error": str(exc)})
        return {"scanned_at": now_iso(), "results": results}


async def poll_loop() -> None:
    while True:
        try:
            await scan_allowed_chats()
        except Exception as exc:
            print(f"[drafting] scan failed: {exc}", flush=True)
        await asyncio.sleep(POLL_SECONDS)


def send_via_middleware(recipient: str, message: str) -> dict[str, Any]:
    payload = json.dumps({"recipient": resolve_send_jid(recipient), "message": message}).encode()
    request = Request(
        MIDDLEWARE_SEND_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=30) as response:
            raw = response.read().decode()
            return json.loads(raw) if raw else {"success": True}
    except HTTPError as exc:
        raw = exc.read().decode(errors="replace")
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = {"success": False, "message": raw or exc.reason}
        raise HTTPException(status_code=exc.code, detail=body)
    except URLError as exc:
        raise HTTPException(status_code=502, detail=f"Middleware unreachable: {exc.reason}")
    except json.JSONDecodeError:
        raise HTTPException(status_code=502, detail="Middleware returned invalid JSON")


def refresh_bridge_history() -> dict[str, Any]:
    payload = json.dumps({}).encode()
    request = Request(
        MIDDLEWARE_REFRESH_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=30) as response:
            raw = response.read().decode()
            return json.loads(raw) if raw else {"success": True}
    except HTTPError as exc:
        raw = exc.read().decode(errors="replace")
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = {"success": False, "message": raw or exc.reason}
        raise HTTPException(status_code=exc.code, detail=body)
    except URLError as exc:
        raise HTTPException(status_code=502, detail=f"Middleware unreachable: {exc.reason}")
    except json.JSONDecodeError:
        raise HTTPException(status_code=502, detail="Middleware returned invalid JSON")


@router.get("/health")
async def health() -> dict[str, Any]:
    return {
        "ok": True,
        "poll_seconds": POLL_SECONDS,
        "messages_per_chat": MESSAGES_PER_CHAT,
        "store": str(STORE_PATH),
        "readable_chats": readable_chats(),
    }


@router.get("/state")
async def state() -> dict[str, Any]:
    return await store.raw_state()


@router.post("/scan")
async def scan() -> dict[str, Any]:
    return await scan_allowed_chats()


@router.post("/refresh")
async def refresh() -> dict[str, Any]:
    refresh_result = refresh_bridge_history()
    scan_result = await scan_allowed_chats()
    return {"refresh": refresh_result, "scan": scan_result}


@router.get("/drafts")
async def list_drafts(
    status: Literal["pending", "sent", "rejected"] | None = Query(default="pending"),
) -> list[dict[str, Any]]:
    return await store.list_drafts(status=status)


@router.get("/drafts/{draft_id}")
async def get_draft(draft_id: str) -> dict[str, Any]:
    return await store.get_draft(draft_id)


@router.patch("/drafts/{draft_id}")
async def update_draft(draft_id: str, update: DraftUpdate) -> dict[str, Any]:
    draft = await store.get_draft(draft_id)
    if draft.get("status") != "pending":
        raise HTTPException(status_code=409, detail="Only pending drafts can be updated")
    return await store.update_draft(draft_id, draft_text=update.draft_text)


@router.post("/drafts/{draft_id}/reject")
async def reject_draft(draft_id: str, body: RejectRequest | None = None) -> dict[str, Any]:
    draft = await store.get_draft(draft_id)
    if draft.get("status") != "pending":
        raise HTTPException(status_code=409, detail="Only pending drafts can be rejected")
    return await store.update_draft(
        draft_id,
        status="rejected",
        rejected_reason=(body.reason if body else None),
    )


@router.post("/drafts/{draft_id}/approve")
async def approve_draft(draft_id: str) -> dict[str, Any]:
    draft = await store.get_draft(draft_id)
    if draft.get("status") != "pending":
        raise HTTPException(status_code=409, detail="Only pending drafts can be approved")
    if not can_send(draft["chat_jid"]):
        raise HTTPException(status_code=403, detail=f"Sending to {draft['chat_jid']} is not allowed")

    result = send_via_middleware(draft["chat_jid"], draft["draft_text"])
    if not result.get("success", False):
        raise HTTPException(status_code=502, detail=result)

    return await store.update_draft(
        draft_id,
        status="sent",
        sent_at=now_iso(),
        send_result=result,
    )
