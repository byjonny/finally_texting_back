#!/usr/bin/env python3
"""
LLM Agent — connects to one or more MCP servers, exposes all their tools
to an OpenAI model, and runs a standard tool-calling agent loop.

Architecture:
  User prompt
    → OpenAI (with all MCP tools listed)
    → tool calls (if any) → executed via MCP → results fed back
    → OpenAI (with results) → ... loop until final text response
    → print response

To add more MCP servers (Google Calendar, etc.) add an entry to SERVERS below.

Usage:
  uv run agent.py
  uv run agent.py --once "show me my last 5 WhatsApp messages"
"""

import asyncio
import json
import os
import sys
import argparse
import shutil
from contextlib import AsyncExitStack
from typing import Any

from dotenv import load_dotenv
from openai import AsyncOpenAI
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))

# ── MCP server definitions ────────────────────────────────────────────────────
# Add more servers here — each becomes a block of tools available to the agent.

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
_WHATSAPP_SERVER_DIR = os.path.join(_HERE, "..", "whatsapp-mcp-server")
_CONTEXT_PATH = os.getenv("AGENT_CONTEXT_PATH", os.path.join(_ROOT, "agent_context.md"))
_UV_COMMAND = (
    shutil.which("uv")
    or os.path.expanduser("~/.local/bin/uv")
    or os.path.expanduser("~/.cargo/bin/uv")
    or "uv"
)

SERVERS: dict[str, StdioServerParameters] = {
    "whatsapp": StdioServerParameters(
        command=_UV_COMMAND,
        args=["--directory", _WHATSAPP_SERVER_DIR, "run", "main.py"],
    ),
    # "google_calendar": StdioServerParameters(
    #     command="uv",
    #     args=["--directory", "/path/to/calendar-server", "run", "main.py"],
    # ),
}

# ── system prompt ─────────────────────────────────────────────────────────────

SYSTEM_PROMPT = """You are a personal assistant with access to the user's WhatsApp.

You can read message history and send messages — but only to contacts explicitly
permitted in the allowlist. If a tool call is blocked (403 / PermissionError),
tell the user clearly and do not retry.

Guidelines:
- Be concise. Don't summarise what you just did unless asked.
- When reading messages, show the most relevant parts rather than full dumps.
- When drafting a reply, show the draft to the user and ask for confirmation
  before actually sending — unless the user explicitly says "send it".
- Never fabricate message content.
"""


def load_agent_context() -> str:
    try:
        with open(_CONTEXT_PATH) as f:
            return f.read().strip()
    except FileNotFoundError:
        return ""


def build_system_prompt() -> str:
    context = load_agent_context()
    if not context:
        return SYSTEM_PROMPT
    return f"{SYSTEM_PROMPT}\n\nUser-provided context from agent_context.md:\n{context}"


# ── MCP ↔ OpenAI bridge ───────────────────────────────────────────────────────

def _mcp_tool_to_openai(tool) -> dict:
    """Convert an MCP ToolDefinition to an OpenAI function-calling spec."""
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description or "",
            "parameters": tool.inputSchema or {"type": "object", "properties": {}},
        },
    }


def _tool_content_to_text(content: list) -> str:
    """Preserve all MCP content blocks instead of dropping list results after item 0."""
    if not content:
        return ""
    texts = [getattr(item, "text", str(item)) for item in content]
    if len(texts) == 1:
        return texts[0]

    parsed = []
    all_json = True
    for text in texts:
        try:
            parsed.append(json.loads(text))
        except json.JSONDecodeError:
            all_json = False
            break
    if all_json:
        return json.dumps(parsed)
    return "\n".join(texts)


# ── Agent core ────────────────────────────────────────────────────────────────

class Agent:
    def __init__(self):
        api_key = os.getenv("OPENAI_API_KEY")
        if not api_key or api_key.startswith("sk-your"):
            print("ERROR: set OPENAI_API_KEY in llm_agent/.env")
            sys.exit(1)

        self.llm = AsyncOpenAI(api_key=api_key)
        self.model = os.getenv("OPENAI_MODEL", "gpt-4o")
        self.history: list[dict] = [{"role": "system", "content": build_system_prompt()}]

        # populated during connect()
        self._sessions: dict[str, ClientSession] = {}
        self._tools: list[dict] = []
        self._tool_owner: dict[str, str] = {}  # tool_name → server_name

    # ── connection ────────────────────────────────────────────────────────────

    async def connect(self, stack: AsyncExitStack):
        for name, params in SERVERS.items():
            read, write = await stack.enter_async_context(stdio_client(params))
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            self._sessions[name] = session

            tools_resp = await session.list_tools()
            for tool in tools_resp.tools:
                self._tools.append(_mcp_tool_to_openai(tool))
                self._tool_owner[tool.name] = name

        names = ", ".join(f"{n}({len([t for t in self._tools if self._tool_owner.get(t['function']['name']) == n])} tools)"
                          for n in self._sessions)
        print(f"  Connected: {names}\n")

    # ── tool execution ────────────────────────────────────────────────────────

    async def _call_tool(self, name: str, arguments: dict) -> str:
        server = self._tool_owner.get(name)
        if not server:
            return json.dumps({"error": f"Unknown tool: {name}"})
        session = self._sessions[server]
        try:
            result = await session.call_tool(name, arguments)
            if result.isError:
                return json.dumps({"error": _tool_content_to_text(result.content) or "tool error"})
            return _tool_content_to_text(result.content)
        except Exception as e:
            return json.dumps({"error": str(e)})

    # ── non-streaming loop (CLI) ──────────────────────────────────────────────

    async def run(self, user_message: str) -> str:
        """Send one user message, run the tool loop, return the final reply."""
        self.history.append({"role": "user", "content": user_message})

        while True:
            response = await self.llm.chat.completions.create(
                model=self.model,
                messages=self.history,
                tools=self._tools or None,
                tool_choice="auto" if self._tools else None,
            )
            msg = response.choices[0].message
            self.history.append(msg.model_dump(exclude_none=True))

            if not msg.tool_calls:
                return msg.content or ""

            print(f"  ↳ tools: {', '.join(tc.function.name for tc in msg.tool_calls)}")
            results = await asyncio.gather(*[
                self._call_tool(tc.function.name, json.loads(tc.function.arguments or "{}"))
                for tc in msg.tool_calls
            ])
            for tc, result in zip(msg.tool_calls, results):
                self.history.append({"role": "tool", "tool_call_id": tc.id, "content": result})

    # ── streaming loop (web UI) ───────────────────────────────────────────────

    async def run_streaming(self, user_message: str):
        """
        Async generator that yields events for the web UI:
          {"type": "text_delta",   "content": str}
          {"type": "tool_call",    "id": str, "name": str, "args": dict}
          {"type": "tool_result",  "id": str, "name": str, "content": str}
          {"type": "done"}
          {"type": "error",        "content": str}
        """
        self.history.append({"role": "user", "content": user_message})

        while True:
            # ── stream from OpenAI ────────────────────────────────────────────
            stream = await self.llm.chat.completions.create(
                model=self.model,
                messages=self.history,
                tools=self._tools or None,
                tool_choice="auto" if self._tools else None,
                stream=True,
            )

            text_content = ""
            # accumulated tool calls: index → {id, name, arguments_str}
            pending: dict[int, dict] = {}

            async for chunk in stream:
                delta = chunk.choices[0].delta if chunk.choices else None
                if delta is None:
                    continue

                # text chunk
                if delta.content:
                    text_content += delta.content
                    yield {"type": "text_delta", "content": delta.content}

                # tool call chunks
                if delta.tool_calls:
                    for tc_chunk in delta.tool_calls:
                        idx = tc_chunk.index
                        if idx not in pending:
                            pending[idx] = {"id": "", "name": "", "arguments": ""}
                        if tc_chunk.id:
                            pending[idx]["id"] = tc_chunk.id
                        if tc_chunk.function and tc_chunk.function.name:
                            pending[idx]["name"] += tc_chunk.function.name
                        if tc_chunk.function and tc_chunk.function.arguments:
                            pending[idx]["arguments"] += tc_chunk.function.arguments

            # ── build history entry ───────────────────────────────────────────
            tool_calls_list = [
                {
                    "id": v["id"],
                    "type": "function",
                    "function": {"name": v["name"], "arguments": v["arguments"]},
                }
                for v in pending.values()
            ]
            assistant_msg: dict = {"role": "assistant"}
            if text_content:
                assistant_msg["content"] = text_content
            if tool_calls_list:
                assistant_msg["tool_calls"] = tool_calls_list
            self.history.append(assistant_msg)

            # ── no tool calls → done ──────────────────────────────────────────
            if not pending:
                yield {"type": "done"}
                return

            # ── execute tool calls ────────────────────────────────────────────
            for v in pending.values():
                tc_id   = v["id"]
                tc_name = v["name"]
                try:
                    tc_args = json.loads(v["arguments"] or "{}")
                except json.JSONDecodeError:
                    tc_args = {}

                yield {"type": "tool_call", "id": tc_id, "name": tc_name, "args": tc_args}
                result = await self._call_tool(tc_name, tc_args)
                yield {"type": "tool_result", "id": tc_id, "name": tc_name, "content": result}

                self.history.append({
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "content": result,
                })

            # loop → call LLM again with tool results

    def reset(self):
        """Clear conversation history and reload the editable context file."""
        self.history = [{"role": "system", "content": build_system_prompt()}]


# ── CLI ───────────────────────────────────────────────────────────────────────

async def main():
    parser = argparse.ArgumentParser(description="LLM agent with MCP tools")
    parser.add_argument("--once", metavar="PROMPT",
                        help="Run one prompt and exit (non-interactive)")
    args = parser.parse_args()

    agent = Agent()

    async with AsyncExitStack() as stack:
        print("\nStarting agent...")
        await agent.connect(stack)

        if args.once:
            reply = await agent.run(args.once)
            print(f"\n{reply}\n")
            return

        # interactive REPL
        print("Type your message. Commands: /reset  /quit\n")
        print("─" * 60)

        while True:
            try:
                user_input = input("\nYou: ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\nGoodbye.")
                break

            if not user_input:
                continue
            if user_input == "/quit":
                print("Goodbye.")
                break
            if user_input == "/reset":
                agent.reset()
                print("  Conversation cleared.")
                continue

            reply = await agent.run(user_input)
            print(f"\nAgent: {reply}")


if __name__ == "__main__":
    asyncio.run(main())
