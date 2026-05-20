#!/usr/bin/env python3
"""
Mock agent — connects to the WhatsApp MCP server exactly as Claude would.
No LLM: actions are driven by CLI arguments.

Usage:
  python agent.py --chat 49123456789@s.whatsapp.net --read
  python agent.py --chat 49123456789@s.whatsapp.net --send "hey, test"
  python agent.py --chat 49123456789@s.whatsapp.net --read --send "replying now"
  python agent.py --chat 49123456789@s.whatsapp.net --read --limit 20

To swap in a real LLM later: subclass BaseAgent and override decide().
"""

import asyncio
import argparse
import json
import os
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SERVER_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "whatsapp-mcp-server")


# ── MCP tool wrapper ──────────────────────────────────────────────────────────
# This is the same interface Claude uses — just typed Python instead of LLM.

class WhatsAppClient:
    def __init__(self, session: ClientSession):
        self._s = session

    async def _call(self, tool: str, args: dict):
        result = await self._s.call_tool(tool, args)
        if not result.content:
            return None
        raw_items = [getattr(item, "text", str(item)) for item in result.content]
        if len(raw_items) > 1:
            parsed = []
            try:
                for item in raw_items:
                    parsed.append(json.loads(item))
                return parsed
            except json.JSONDecodeError:
                return "\n".join(raw_items)
        raw = raw_items[0]
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw  # formatted text — return as-is

    async def list_chats(self, limit: int = 20) -> list:
        return await self._call("list_chats", {"limit": limit}) or []

    async def list_messages(self, chat_jid: str, limit: int = 10) -> list:
        return await self._call("list_messages", {"chat_jid": chat_jid, "limit": limit}) or []

    async def send_message(self, recipient: str, message: str) -> dict:
        return await self._call("send_message", {"recipient": recipient, "message": message}) or {}


# ── Agent interface ───────────────────────────────────────────────────────────
# Swap decide() for an LLM call when ready.

class BaseAgent:
    async def decide(self, messages: list, chat_jid: str) -> str | None:
        """
        Receives the message history, returns a reply string or None.
        - MockAgent:  returns the --send argument as-is
        - LLM agent:  pass messages to Claude/GPT, return its reply
        """
        raise NotImplementedError


class MockAgent(BaseAgent):
    """Script-driven — reply is set at construction time, no LLM involved."""

    def __init__(self, reply: str | None):
        self._reply = reply

    async def decide(self, messages: list, chat_jid: str) -> str | None:
        return self._reply


# ── Runner ────────────────────────────────────────────────────────────────────

def _fmt(msg: dict) -> str:
    ts        = (msg.get("timestamp") or "")[:16]
    direction = "→" if msg.get("is_from_me") else "←"
    sender    = "you" if msg.get("is_from_me") else (msg.get("sender") or "?")[:20]
    content   = msg.get("content") or f"[{msg.get('media_type', 'media')}]"
    return f"  {ts}  {direction}  {sender:<22}  {content}"


async def run(chat_jid: str, agent: BaseAgent, limit: int, do_read: bool, do_send: bool):
    server_params = StdioServerParameters(
        command="uv",
        args=["--directory", SERVER_DIR, "run", "main.py"],
    )

    async with stdio_client(server_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            wa = WhatsAppClient(session)

            # Step 1 — read ───────────────────────────────────────────────────
            messages = ""
            if do_read:
                print(f"\n── last {limit} messages from {chat_jid} ──\n")
                messages = await wa.list_messages(chat_jid, limit=limit)
                if messages:
                    # MCP returns a formatted text block (same as Claude receives)
                    print(messages if isinstance(messages, str) else "\n".join(_fmt(m) for m in reversed(messages)))
                else:
                    print("  (none — bridge running? JID in allowlist?)")

            # Step 2 — agent decides ──────────────────────────────────────────
            if do_send:
                reply = await agent.decide(messages, chat_jid)
                if reply:
                    print(f"\n── sending → {reply!r}\n")
                    result = await wa.send_message(chat_jid, reply)
                    print(f"  {result}")
                else:
                    print("\n── agent chose not to reply")


# ── CLI ───────────────────────────────────────────────────────────────────────

def main():
    p = argparse.ArgumentParser(description="WhatsApp mock agent")
    p.add_argument("--chat",  required=True,
                   help="Chat JID  e.g. 49123456789@s.whatsapp.net")
    p.add_argument("--read",  action="store_true",
                   help="Fetch recent messages before acting")
    p.add_argument("--send",  metavar="MSG",
                   help="Message to send (skips LLM, sends this directly)")
    p.add_argument("--limit", type=int, default=10,
                   help="Number of messages to read (default 10)")
    args = p.parse_args()

    if not args.read and not args.send:
        p.error("Specify at least --read or --send MSG")

    agent = MockAgent(reply=args.send)
    asyncio.run(run(
        chat_jid=args.chat,
        agent=agent,
        limit=args.limit,
        do_read=args.read,
        do_send=bool(args.send),
    ))


if __name__ == "__main__":
    main()
