# finally_texting_back

Local WhatsApp tooling for reading conversations, drafting replies, and sending only after explicit approval.

This project is a small personal stack built around a WhatsApp bridge, an MCP server, a local safety middleware, and a lightweight web/drafting layer. It is meant to keep the risky parts boring: contacts are allowlisted, local data stays local, and generated replies are drafts until you approve them.

## What It Does

- Connects to your WhatsApp account through the WhatsApp Web multi-device API.
- Stores WhatsApp message history locally in SQLite.
- Exposes WhatsApp tools through MCP for local agents.
- Adds an allowlist gate for read/send access.
- Watches allowed chats and creates draft replies.
- Lets you review, edit, reject, or approve drafts before anything is sent.

## Safety Model

This repo is designed for local use. Do not commit runtime data.

Ignored by default:

- `llm_agent/.env`
- `allowlist.json`
- `send_aliases.json`
- `drafts.json`
- `whatsapp-bridge/store/*.db`
- `.venv/`
- `__pycache__/`

The important rule: the agent may draft, but it should not send silently. Sending goes through the middleware and requires the contact to be allowed for `send`.

## Requirements

- Go
- Python 3.11+
- `uv`
- A WhatsApp account
- Optional: FFmpeg for audio conversion

Install `uv` if needed:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

## Setup

Clone the repo:

```bash
git clone https://github.com/byjonny/finally_texting_back.git
cd finally_texting_back
```

Create your local environment file:

```bash
mkdir -p llm_agent
cat > llm_agent/.env <<'EOF'
OPENAI_API_KEY=your_key_here
OPENAI_MODEL=gpt-5
DRAFT_POLL_SECONDS=120
DRAFT_MESSAGES_PER_CHAT=20
DRAFT_STORE_PATH=../drafts.json
EOF
```

Create a local `allowlist.json`:

```json
{
  "tools": {
    "list_chats": true,
    "list_messages": true,
    "get_chat": true,
    "get_message_context": true,
    "get_last_interaction": true,
    "get_direct_chat_by_contact": false,
    "get_contact_chats": false,
    "search_contacts": false,
    "send_message": true,
    "send_file": false,
    "send_audio_message": false,
    "download_media": false
  },
  "contacts": {
    "49123456789@s.whatsapp.net": {
      "read": true,
      "send": true
    }
  }
}
```

Replace the example JID with your contact's WhatsApp JID.

## Run

Start the full local stack:

```bash
./start.sh
```

On first launch, the WhatsApp bridge will ask you to scan a QR code with WhatsApp.

The web UI and drafting API run at:

```text
http://127.0.0.1:3000
```

## Draft API

Useful endpoints:

```bash
curl -s http://127.0.0.1:3000/health | python3 -m json.tool
curl -s -X POST http://127.0.0.1:3000/scan | python3 -m json.tool
curl -s http://127.0.0.1:3000/drafts | python3 -m json.tool
```

Approve and send a draft:

```bash
curl -s -X POST http://127.0.0.1:3000/drafts/DRAFT_ID/approve | python3 -m json.tool
```

Reject a draft:

```bash
curl -s -X POST http://127.0.0.1:3000/drafts/DRAFT_ID/reject \
  -H "Content-Type: application/json" \
  -d '{"reason":"Not needed"}' | python3 -m json.tool
```

## MCP Server

The MCP server lives in `whatsapp-mcp-server/`.

Example config shape:

```json
{
  "mcpServers": {
    "whatsapp": {
      "command": "/path/to/uv",
      "args": [
        "--directory",
        "/path/to/finally_texting_back/whatsapp-mcp-server",
        "run",
        "main.py"
      ]
    }
  }
}
```

## Project Layout

- `whatsapp-bridge/`: Go WhatsApp bridge and local SQLite storage.
- `whatsapp-mcp-server/`: MCP tools for WhatsApp reads/sends/media.
- `middleware.py`: local allowlist gate between MCP and bridge.
- `llm_agent/`: local web UI, agent runner, and draft generator.
- `start.sh`: starts bridge, middleware, and web/drafting server.
- `db_view.py`: small local helper for inspecting message data.

## Notes

This project handles private conversations. Keep it local, keep the allowlist tight, and rotate any key that accidentally gets printed, copied, or committed.
