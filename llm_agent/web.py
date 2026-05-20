#!/usr/bin/env python3
"""
Web UI for the LLM agent.
Run: uv run web.py
Open: http://localhost:3000
"""

import asyncio
import json
import os
from contextlib import AsyncExitStack

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse

from agent import Agent, SERVERS
from drafting import (
    add_event_listener,
    remove_event_listener,
    router as drafting_router,
    start_drafting,
    stop_drafting,
)

app = FastAPI(
    title="Local WhatsApp Agent Interface",
    description="One local server for chat control, WhatsApp draft review, and explicit draft approval.",
    version="0.1.0",
)

allowed_origins = [
    origin.strip()
    for origin in os.getenv("WEB_CORS_ORIGINS", "*").split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(drafting_router)

# ── shared agent instance (one per server process) ───────────────────────────

_agent: Agent | None = None
_stack: AsyncExitStack | None = None
_lock = asyncio.Lock()
_websockets: set[WebSocket] = set()


async def get_agent() -> Agent:
    global _agent, _stack
    if _agent is None:
        _stack = AsyncExitStack()
        _agent = Agent()
        await _agent.connect(_stack)
    return _agent


async def broadcast_event(event: dict):
    stale: list[WebSocket] = []
    encoded = json.dumps(event)
    for ws in list(_websockets):
        try:
            await ws.send_text(encoded)
        except Exception:
            stale.append(ws)
    for ws in stale:
        _websockets.discard(ws)


# ── HTML frontend ─────────────────────────────────────────────────────────────

HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>WhatsApp Agent</title>
<style>
  *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }

  :root {
    --bg: #0f0f0f;
    --surface: #1a1a1a;
    --surface2: #242424;
    --border: #2e2e2e;
    --text: #e8e8e8;
    --text-muted: #888;
    --user-bg: #1d4ed8;
    --agent-bg: #1a1a1a;
    --tool-bg: #111827;
    --tool-border: #1e3a5f;
    --tool-name: #38bdf8;
    --result-border: #14532d;
    --result-text: #86efac;
    --accent: #3b82f6;
    --radius: 12px;
    --font: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    --mono: "JetBrains Mono", "Fira Code", "SF Mono", monospace;
  }

  html, body { height: 100%; background: var(--bg); color: var(--text); font-family: var(--font); }

  /* ── layout ── */
  body { display: flex; flex-direction: column; height: 100vh; }

  header {
    display: flex; align-items: center; gap: 12px;
    padding: 14px 24px;
    border-bottom: 1px solid var(--border);
    background: var(--surface);
    flex-shrink: 0;
  }
  header h1 { font-size: 16px; font-weight: 600; }
  header .model { font-size: 12px; color: var(--text-muted); margin-left: auto; }
  header .status { width: 8px; height: 8px; border-radius: 50%; background: #22c55e; }
  .tabs { display: flex; gap: 6px; margin-left: 8px; }
  .tab {
    height: 32px; padding: 0 12px;
    border: 1px solid var(--border); border-radius: 8px;
    background: transparent; color: var(--text-muted);
    font-size: 13px; font-weight: 600; cursor: pointer;
  }
  .tab.active { background: var(--surface2); color: var(--text); border-color: #4b5563; }
  .view { flex: 1; min-height: 0; display: none; flex-direction: column; }
  .view.active { display: flex; }

  #chat {
    flex: 1; overflow-y: auto; padding: 24px;
    display: flex; flex-direction: column; gap: 16px;
  }

  /* ── messages ── */
  .msg { display: flex; flex-direction: column; max-width: 720px; gap: 4px; }
  .msg.user { align-self: flex-end; align-items: flex-end; }
  .msg.agent { align-self: flex-start; align-items: flex-start; }

  .bubble {
    padding: 12px 16px;
    border-radius: var(--radius);
    font-size: 14px; line-height: 1.6;
    white-space: pre-wrap; word-break: break-word;
  }
  .msg.user  .bubble { background: var(--user-bg); color: #fff; border-bottom-right-radius: 4px; }
  .msg.agent .bubble { background: var(--agent-bg); border: 1px solid var(--border); border-bottom-left-radius: 4px; }

  .label { font-size: 11px; color: var(--text-muted); padding: 0 4px; }

  /* ── tool cards ── */
  .tool-card {
    background: var(--tool-bg);
    border: 1px solid var(--tool-border);
    border-radius: var(--radius);
    overflow: hidden;
    font-family: var(--mono);
    font-size: 12px;
    max-width: 680px;
    align-self: flex-start;
  }
  .tool-header {
    display: flex; align-items: center; gap: 8px;
    padding: 8px 14px; cursor: pointer;
    user-select: none;
    border-bottom: 1px solid transparent;
    transition: background 0.15s;
  }
  .tool-header:hover { background: rgba(255,255,255,0.04); }
  .tool-header.open { border-bottom-color: var(--tool-border); }
  .tool-icon { font-size: 14px; }
  .tool-name { color: var(--tool-name); font-weight: 600; }
  .tool-status { margin-left: auto; font-size: 10px; color: var(--text-muted); }
  .tool-chevron { color: var(--text-muted); transition: transform 0.2s; }
  .tool-header.open .tool-chevron { transform: rotate(90deg); }

  .tool-body { display: none; }
  .tool-header.open + .tool-body { display: block; }

  .tool-section { padding: 10px 14px; }
  .tool-section + .tool-section { border-top: 1px solid var(--border); }
  .section-label { font-size: 10px; color: var(--text-muted); text-transform: uppercase; letter-spacing: 0.05em; margin-bottom: 6px; }
  .section-content {
    color: #d1d5db; white-space: pre-wrap; word-break: break-all;
    max-height: 300px; overflow-y: auto;
  }
  .section-content.result { color: var(--result-text); }

  /* ── typing cursor ── */
  .cursor::after { content: "▋"; animation: blink 1s step-end infinite; }
  @keyframes blink { 0%,100% { opacity: 1; } 50% { opacity: 0; } }

  /* ── input bar ── */
  #inputbar {
    display: flex; gap: 10px; align-items: flex-end;
    padding: 16px 24px;
    border-top: 1px solid var(--border);
    background: var(--surface);
    flex-shrink: 0;
  }
  #input {
    flex: 1; resize: none; max-height: 140px; min-height: 44px;
    background: var(--surface2); color: var(--text);
    border: 1px solid var(--border); border-radius: var(--radius);
    padding: 10px 14px; font-family: var(--font); font-size: 14px;
    outline: none; line-height: 1.5;
    transition: border-color 0.15s;
  }
  #input:focus { border-color: var(--accent); }
  #input::placeholder { color: var(--text-muted); }

  #send {
    height: 44px; padding: 0 18px;
    background: var(--accent); color: #fff;
    border: none; border-radius: var(--radius);
    font-size: 14px; font-weight: 600; cursor: pointer;
    transition: opacity 0.15s;
    flex-shrink: 0;
  }
  #send:disabled { opacity: 0.4; cursor: not-allowed; }

  #reset {
    height: 44px; padding: 0 14px;
    background: transparent; color: var(--text-muted);
    border: 1px solid var(--border); border-radius: var(--radius);
    font-size: 13px; cursor: pointer;
    transition: border-color 0.15s;
    flex-shrink: 0;
  }
  #reset:hover { border-color: var(--text-muted); }

  /* ── drafts ── */
  #draftsView { background: var(--bg); }
  .draft-toolbar {
    display: flex; align-items: center; gap: 10px;
    padding: 14px 24px; border-bottom: 1px solid var(--border);
    background: var(--surface);
    flex-shrink: 0;
  }
  .draft-toolbar h2 { font-size: 15px; font-weight: 650; margin-right: auto; }
  .draft-toolbar select, .draft-toolbar button {
    height: 34px; border-radius: 8px; border: 1px solid var(--border);
    background: var(--surface2); color: var(--text); padding: 0 10px;
    font-size: 13px;
  }
  .draft-toolbar button { cursor: pointer; font-weight: 600; }
  #draftsMeta { color: var(--text-muted); font-size: 12px; }
  #draftsList {
    flex: 1; overflow-y: auto; padding: 20px 24px;
    display: grid; grid-template-columns: repeat(auto-fill, minmax(340px, 1fr));
    align-content: start; gap: 14px;
  }
  .draft-card {
    border: 1px solid var(--border); border-radius: 8px;
    background: var(--surface); padding: 14px;
    display: flex; flex-direction: column; gap: 12px;
    min-width: 0;
  }
  .draft-head { display: flex; align-items: flex-start; gap: 10px; }
  .draft-title { min-width: 0; flex: 1; }
  .draft-title strong { display: block; font-size: 14px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .draft-title span { display: block; color: var(--text-muted); font-size: 11px; margin-top: 3px; }
  .draft-status {
    border: 1px solid #3f3f46; border-radius: 999px;
    padding: 3px 8px; color: #d4d4d8; font-size: 11px;
  }
  .draft-reason { color: var(--text-muted); font-size: 12px; line-height: 1.4; }
  .draft-editor {
    width: 100%; min-height: 112px; resize: vertical;
    border: 1px solid var(--border); border-radius: 8px;
    background: #111; color: var(--text);
    padding: 10px; font: 14px/1.5 var(--font);
  }
  .draft-context {
    border-top: 1px solid var(--border); padding-top: 10px;
    max-height: 160px; overflow-y: auto;
    color: #c7c7c7; font-size: 12px; line-height: 1.45;
  }
  .draft-context div + div { margin-top: 6px; }
  .draft-actions { display: flex; flex-wrap: wrap; gap: 8px; }
  .draft-actions button {
    height: 34px; padding: 0 11px; border-radius: 8px;
    border: 1px solid var(--border); color: var(--text);
    background: var(--surface2); cursor: pointer; font-weight: 650;
  }
  .draft-actions .approve { background: #15803d; border-color: #166534; color: #fff; }
  .draft-actions .reject { color: #fecaca; border-color: #7f1d1d; background: #2b1212; }
  .empty {
    grid-column: 1 / -1; color: var(--text-muted);
    border: 1px dashed var(--border); border-radius: 8px;
    padding: 40px; text-align: center;
  }

  /* ── scrollbar ── */
  #chat::-webkit-scrollbar { width: 6px; }
  #draftsList::-webkit-scrollbar, .draft-context::-webkit-scrollbar { width: 6px; }
  #chat::-webkit-scrollbar-track { background: transparent; }
  #draftsList::-webkit-scrollbar-track, .draft-context::-webkit-scrollbar-track { background: transparent; }
  #chat::-webkit-scrollbar-thumb,
  #draftsList::-webkit-scrollbar-thumb,
  .draft-context::-webkit-scrollbar-thumb { background: var(--border); border-radius: 3px; }

  @media (max-width: 720px) {
    header { padding: 12px 14px; flex-wrap: wrap; }
    header .model { width: 100%; margin-left: 20px; }
    #draftsList { grid-template-columns: 1fr; padding: 14px; }
    .draft-toolbar { padding: 12px 14px; flex-wrap: wrap; }
    .draft-toolbar h2 { width: 100%; }
  }
</style>
</head>
<body>

<header>
  <div class="status" id="dot"></div>
  <h1>WhatsApp Agent</h1>
  <nav class="tabs" aria-label="Views">
    <button class="tab active" id="chatTab" type="button">Prompt</button>
    <button class="tab" id="draftsTab" type="button">Drafts</button>
  </nav>
  <span class="model" id="modelLabel">connecting…</span>
</header>

<section class="view active" id="chatView">
  <div id="chat"></div>

  <div id="inputbar">
    <button id="reset" title="Clear conversation">↺ Reset</button>
    <textarea id="input" rows="1" placeholder="Ask the agent…" disabled></textarea>
    <button id="send" disabled>Send</button>
  </div>
</section>

<section class="view" id="draftsView">
  <div class="draft-toolbar">
    <h2>Drafts</h2>
    <span id="draftsMeta">loading…</span>
    <select id="draftStatus">
      <option value="pending">Pending</option>
      <option value="sent">Sent</option>
      <option value="rejected">Rejected</option>
    </select>
    <button id="scanDrafts" type="button">Scan now</button>
    <button id="refreshBridge" type="button">Refresh bridge</button>
    <button id="refreshDrafts" type="button">Refresh</button>
  </div>
  <div id="draftsList"></div>
</section>

<script>
const chat    = document.getElementById('chat');
const input   = document.getElementById('input');
const sendBtn = document.getElementById('send');
const resetBtn= document.getElementById('reset');
const dot     = document.getElementById('dot');
const modelLbl= document.getElementById('modelLabel');
const chatView = document.getElementById('chatView');
const draftsView = document.getElementById('draftsView');
const chatTab = document.getElementById('chatTab');
const draftsTab = document.getElementById('draftsTab');
const draftsList = document.getElementById('draftsList');
const draftsMeta = document.getElementById('draftsMeta');
const draftStatus = document.getElementById('draftStatus');
const scanDraftsBtn = document.getElementById('scanDrafts');
const refreshBridgeBtn = document.getElementById('refreshBridge');
const refreshDraftsBtn = document.getElementById('refreshDrafts');

let ws, agentBubble = null, currentToolCards = {};
let draftsLoaded = false;

// ── WebSocket ─────────────────────────────────────────────────────────────────
function connect() {
  ws = new WebSocket(`ws://${location.host}/ws`);

  ws.onopen = () => {
    dot.style.background = '#22c55e';
    input.disabled = false;
    sendBtn.disabled = false;
    fetch('/info').then(r=>r.json()).then(d => { modelLbl.textContent = d.model; });
  };

  ws.onclose = () => {
    dot.style.background = '#ef4444';
    input.disabled = true; sendBtn.disabled = true;
    modelLbl.textContent = 'disconnected — reload to reconnect';
    setTimeout(connect, 3000);
  };

  ws.onmessage = e => {
    const ev = JSON.parse(e.data);
    handleEvent(ev);
  };
}

// ── event rendering ───────────────────────────────────────────────────────────
function handleEvent(ev) {
  if (ev.type === 'text_delta') {
    if (!agentBubble) {
      agentBubble = addBubble('agent');
      agentBubble.classList.add('cursor');
    }
    agentBubble.textContent += ev.content;
    scrollBottom();
  }

  if (ev.type === 'tool_call') {
    const card = addToolCard(ev.id, ev.name, ev.args);
    currentToolCards[ev.id] = card;
    scrollBottom();
  }

  if (ev.type === 'tool_result') {
    const card = currentToolCards[ev.id];
    if (card) setToolResult(card, ev.content);
    scrollBottom();
  }

  if (ev.type === 'done') {
    if (agentBubble) agentBubble.classList.remove('cursor');
    agentBubble = null;
    currentToolCards = {};
    setInputEnabled(true);
  }

  if (ev.type === 'error') {
    if (agentBubble) agentBubble.classList.remove('cursor');
    agentBubble = null;
    const b = addBubble('agent');
    b.style.color = '#f87171';
    b.textContent = '⚠ ' + ev.content;
    setInputEnabled(true);
    scrollBottom();
  }

  if (ev.type === 'reset_ok') {
    chat.innerHTML = '';
    agentBubble = null; currentToolCards = {};
    setInputEnabled(true);
  }

  if (ev.type === 'draft_created') {
    const draft = ev.draft || {};
    const b = addBubble('agent');
    b.textContent = `Draft ready for ${draft.chat_name || draft.chat_jid}:\n\n${draft.draft_text}`;
    if (draftStatus.value === 'pending') loadDrafts();
    scrollBottom();
  }
}

// ── views ────────────────────────────────────────────────────────────────────
function showView(name) {
  const showingDrafts = name === 'drafts';
  chatView.classList.toggle('active', !showingDrafts);
  draftsView.classList.toggle('active', showingDrafts);
  chatTab.classList.toggle('active', !showingDrafts);
  draftsTab.classList.toggle('active', showingDrafts);
  if (showingDrafts && !draftsLoaded) loadDrafts();
}

chatTab.onclick = () => showView('chat');
draftsTab.onclick = () => showView('drafts');

// ── DOM helpers ───────────────────────────────────────────────────────────────
function addBubble(role) {
  const wrap = document.createElement('div');
  wrap.className = `msg ${role}`;
  const lbl = document.createElement('div');
  lbl.className = 'label';
  lbl.textContent = role === 'user' ? 'You' : 'Agent';
  const bubble = document.createElement('div');
  bubble.className = 'bubble';
  wrap.append(lbl, bubble);
  chat.appendChild(wrap);
  return bubble;
}

function addToolCard(id, name, args) {
  const card = document.createElement('div');
  card.className = 'tool-card';
  card.innerHTML = `
    <div class="tool-header" onclick="toggleCard(this)">
      <span class="tool-icon">⚙</span>
      <span class="tool-name">${name}</span>
      <span class="tool-status" id="status-${id}">running…</span>
      <span class="tool-chevron">›</span>
    </div>
    <div class="tool-body">
      <div class="tool-section">
        <div class="section-label">Arguments</div>
        <div class="section-content">${JSON.stringify(args, null, 2)}</div>
      </div>
      <div class="tool-section" id="result-${id}" style="display:none">
        <div class="section-label">Result</div>
        <div class="section-content result" id="resultcontent-${id}"></div>
      </div>
    </div>`;
  chat.appendChild(card);
  return card;
}

function setToolResult(card, content) {
  const header = card.querySelector('.tool-header');
  const statusEl = header.querySelector('.tool-status');
  statusEl.textContent = 'done';
  const resultSection = card.querySelector('[id^="result-"]');
  const resultContent = card.querySelector('[id^="resultcontent-"]');
  resultSection.style.display = 'block';
  resultContent.textContent = content.length > 2000 ? content.slice(0, 2000) + '…' : content;
}

function toggleCard(header) {
  header.classList.toggle('open');
}

function scrollBottom() {
  chat.scrollTop = chat.scrollHeight;
}

function setInputEnabled(on) {
  input.disabled = !on;
  sendBtn.disabled = !on;
  if (on) input.focus();
}

// ── send ──────────────────────────────────────────────────────────────────────
function send() {
  const text = input.value.trim();
  if (!text || sendBtn.disabled) return;

  const b = addBubble('user');
  b.textContent = text;
  scrollBottom();

  input.value = '';
  input.style.height = 'auto';
  setInputEnabled(false);

  ws.send(JSON.stringify({type: 'message', content: text}));
}

sendBtn.onclick = send;

input.addEventListener('keydown', e => {
  if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); }
});

input.addEventListener('input', () => {
  input.style.height = 'auto';
  input.style.height = Math.min(input.scrollHeight, 140) + 'px';
});

resetBtn.onclick = () => {
  ws.send(JSON.stringify({type: 'reset'}));
};

// ── drafts ───────────────────────────────────────────────────────────────────
async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: {'Content-Type': 'application/json', ...(options.headers || {})},
    ...options,
  });
  const text = await res.text();
  const body = text ? JSON.parse(text) : null;
  if (!res.ok) {
    const detail = body && body.detail ? body.detail : body;
    throw new Error(typeof detail === 'string' ? detail : JSON.stringify(detail));
  }
  return body;
}

function fmtTime(value) {
  if (!value) return '';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString([], {month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit'});
}

function messageLine(msg) {
  const sender = msg.is_from_me ? 'Me' : (msg.sender || 'Them');
  const content = msg.content || `[${msg.media_type || 'media'}]`;
  return `${fmtTime(msg.timestamp)} · ${sender}: ${content}`;
}

async function loadDrafts() {
  draftsLoaded = true;
  draftsMeta.textContent = 'loading…';
  draftsList.innerHTML = '';
  try {
    const drafts = await api(`/drafts?status=${encodeURIComponent(draftStatus.value)}`);
    draftsMeta.textContent = `${drafts.length} ${drafts.length === 1 ? 'draft' : 'drafts'}`;
    renderDrafts(drafts);
  } catch (err) {
    draftsMeta.textContent = 'error';
    draftsList.innerHTML = '';
    const empty = document.createElement('div');
    empty.className = 'empty';
    empty.textContent = err.message;
    draftsList.appendChild(empty);
  }
}

function renderDrafts(drafts) {
  draftsList.innerHTML = '';
  if (!drafts.length) {
    const empty = document.createElement('div');
    empty.className = 'empty';
    empty.textContent = draftStatus.value === 'pending' ? 'No pending drafts.' : `No ${draftStatus.value} drafts.`;
    draftsList.appendChild(empty);
    return;
  }

  for (const draft of drafts) {
    const card = document.createElement('article');
    card.className = 'draft-card';

    const head = document.createElement('div');
    head.className = 'draft-head';
    const title = document.createElement('div');
    title.className = 'draft-title';
    const name = document.createElement('strong');
    name.textContent = draft.chat_name || draft.chat_jid;
    const meta = document.createElement('span');
    meta.textContent = `${fmtTime(draft.source_message_timestamp)} · ${draft.chat_jid}`;
    title.append(name, meta);
    const status = document.createElement('span');
    status.className = 'draft-status';
    status.textContent = draft.status;
    head.append(title, status);

    const reason = document.createElement('div');
    reason.className = 'draft-reason';
    reason.textContent = draft.reason || 'Drafted from the latest unread context.';

    const editor = document.createElement('textarea');
    editor.className = 'draft-editor';
    editor.value = draft.draft_text || '';
    editor.disabled = draft.status !== 'pending';

    const context = document.createElement('div');
    context.className = 'draft-context';
    for (const msg of draft.messages_preview || []) {
      const line = document.createElement('div');
      line.textContent = messageLine(msg);
      context.appendChild(line);
    }

    const actions = document.createElement('div');
    actions.className = 'draft-actions';
    if (draft.status === 'pending') {
      const save = document.createElement('button');
      save.type = 'button';
      save.textContent = 'Save';
      save.onclick = async () => {
        save.disabled = true;
        try {
          await api(`/drafts/${draft.id}`, {method: 'PATCH', body: JSON.stringify({draft_text: editor.value})});
          await loadDrafts();
        } catch (err) {
          alert(err.message);
        } finally {
          save.disabled = false;
        }
      };

      const approve = document.createElement('button');
      approve.type = 'button';
      approve.className = 'approve';
      approve.textContent = 'Approve & send';
      approve.onclick = async () => {
        approve.disabled = true;
        try {
          if (editor.value !== draft.draft_text) {
            await api(`/drafts/${draft.id}`, {method: 'PATCH', body: JSON.stringify({draft_text: editor.value})});
          }
          await api(`/drafts/${draft.id}/approve`, {method: 'POST'});
          await loadDrafts();
        } catch (err) {
          alert(err.message);
        } finally {
          approve.disabled = false;
        }
      };

      const reject = document.createElement('button');
      reject.type = 'button';
      reject.className = 'reject';
      reject.textContent = 'Reject';
      reject.onclick = async () => {
        reject.disabled = true;
        try {
          await api(`/drafts/${draft.id}/reject`, {method: 'POST', body: JSON.stringify({reason: 'Rejected in web UI'})});
          await loadDrafts();
        } catch (err) {
          alert(err.message);
        } finally {
          reject.disabled = false;
        }
      };
      actions.append(save, approve, reject);
    }

    card.append(head, reason, editor, context, actions);
    draftsList.appendChild(card);
  }
}

draftStatus.onchange = loadDrafts;
refreshDraftsBtn.onclick = loadDrafts;
scanDraftsBtn.onclick = async () => {
  scanDraftsBtn.disabled = true;
  draftsMeta.textContent = 'scanning…';
  try {
    await api('/scan', {method: 'POST'});
    await loadDrafts();
  } catch (err) {
    draftsMeta.textContent = 'error';
    alert(err.message);
  } finally {
    scanDraftsBtn.disabled = false;
  }
};

refreshBridgeBtn.onclick = async () => {
  refreshBridgeBtn.disabled = true;
  draftsMeta.textContent = 'refreshing bridge…';
  try {
    await api('/refresh', {method: 'POST'});
    await loadDrafts();
  } catch (err) {
    draftsMeta.textContent = 'error';
    alert(err.message);
  } finally {
    refreshBridgeBtn.disabled = false;
  }
};

connect();
</script>
</body>
</html>"""


# ── API ───────────────────────────────────────────────────────────────────────

@app.get("/")
async def index():
    return HTMLResponse(HTML)


@app.get("/info")
async def info():
    return {"model": os.getenv("OPENAI_MODEL", "gpt-4o"),
            "servers": list(SERVERS.keys())}


@app.get("/interface")
async def interface():
    return {
        "name": "Local WhatsApp Agent Interface",
        "base_url": "http://localhost:3000",
        "description": (
            "Single HTTP/WebSocket interface for a frontend tunnel. Drafts are generated locally "
            "from allowed WhatsApp chats, and messages are only sent after explicit approval."
        ),
        "cors": {
            "allowed_origins": allowed_origins,
            "env": "WEB_CORS_ORIGINS",
        },
        "rest": [
            {
                "method": "GET",
                "path": "/health",
                "purpose": "Check drafting service health and readable allowlist chats.",
                "response": {
                    "ok": True,
                    "poll_seconds": 120,
                    "messages_per_chat": 20,
                    "store": "/absolute/path/to/drafts.json",
                    "readable_chats": ["49123456789@s.whatsapp.net"],
                },
            },
            {
                "method": "GET",
                "path": "/info",
                "purpose": "Return the active LLM model and connected MCP server names.",
                "response": {"model": "gpt-4o", "servers": ["whatsapp"]},
            },
            {
                "method": "GET",
                "path": "/state",
                "purpose": "Return scanner state keyed by chat JID.",
                "response": {
                    "49123456789@s.whatsapp.net": {
                        "last_source_message_id": "MESSAGE_ID",
                        "last_scanned_at": "2026-05-09T12:00:00+00:00",
                    }
                },
            },
            {
                "method": "POST",
                "path": "/scan",
                "purpose": "Immediately scan allowed chats and create pending drafts where needed.",
                "response": {
                    "scanned": 3,
                    "created": 1,
                    "results": [{"chat_jid": "49123456789@s.whatsapp.net", "created": True, "draft_id": "uuid"}],
                },
            },
            {
                "method": "POST",
                "path": "/refresh",
                "purpose": "Ask the bridge to refresh WhatsApp history, then run a scan.",
                "response": {
                    "refresh": {"success": True, "message": "History sync requested..."},
                    "scan": {"scanned": 3, "created": 1, "results": []},
                },
            },
            {
                "method": "GET",
                "path": "/drafts?status=pending",
                "purpose": "List drafts. status can be pending, sent, rejected, or omitted for all.",
                "response": [
                    {
                        "id": "uuid",
                        "chat_jid": "49123456789@s.whatsapp.net",
                        "chat_name": "Contact Name",
                        "status": "pending",
                        "draft_text": "Draft reply text",
                        "reason": "Why a response seems useful",
                        "messages_preview": [
                            {
                                "id": "MESSAGE_ID",
                                "sender": "49123456789@s.whatsapp.net",
                                "content": "Latest message",
                                "timestamp": "2026-05-09 12:00:00+00:00",
                                "is_from_me": False,
                            }
                        ],
                    }
                ],
            },
            {
                "method": "GET",
                "path": "/drafts/{draft_id}",
                "purpose": "Inspect one draft with its context and metadata.",
            },
            {
                "method": "PATCH",
                "path": "/drafts/{draft_id}",
                "purpose": "Update pending draft text before approval.",
                "body": {"draft_text": "Edited reply text"},
            },
            {
                "method": "POST",
                "path": "/drafts/{draft_id}/approve",
                "purpose": "Explicitly approve and send a pending draft through the allowlisted middleware.",
            },
            {
                "method": "POST",
                "path": "/drafts/{draft_id}/reject",
                "purpose": "Reject a pending draft without sending.",
                "body": {"reason": "Optional reason"},
            },
        ],
        "websocket": {
            "path": "/ws",
            "purpose": "Interactive agent chat plus live draft_created events.",
            "client_messages": [
                {"type": "message", "content": "Ask the local agent to inspect chats or explain drafts."},
                {"type": "reset"},
            ],
            "server_events": [
                {"type": "text", "content": "Agent response chunk"},
                {"type": "tool_call", "name": "whatsapp.list_chats", "arguments": {}},
                {"type": "tool_result", "name": "whatsapp.list_chats", "result": {}},
                {"type": "draft_created", "draft": {"id": "uuid", "status": "pending"}},
                {"type": "error", "content": "Error message"},
            ],
        },
        "safety": [
            "Readable and sendable chats are controlled by allowlist.json.",
            "Approving a draft is the only REST operation here that sends a WhatsApp message.",
            "Approval can still fail with 403 if the chat is not send-allowed.",
        ],
        "lovable_usage": {
            "connect_rest_to": "{tunnel_url}",
            "example_list_pending": "GET {tunnel_url}/drafts?status=pending",
            "example_scan": "POST {tunnel_url}/scan",
            "example_update": "PATCH {tunnel_url}/drafts/{draft_id}",
            "example_approve_send": "POST {tunnel_url}/drafts/{draft_id}/approve",
            "example_live_socket": "wss://{tunnel_host}/ws",
        },
    }


@app.websocket("/ws")
async def websocket(ws: WebSocket):
    await ws.accept()
    _websockets.add(ws)
    async with _lock:
        agent = await get_agent()

    try:
        while True:
            data = await ws.receive_text()
            msg = json.loads(data)

            if msg.get("type") == "reset":
                agent.reset()
                await ws.send_text(json.dumps({"type": "reset_ok"}))
                continue

            if msg.get("type") == "message":
                try:
                    async for event in agent.run_streaming(msg["content"]):
                        await ws.send_text(json.dumps(event))
                except Exception as e:
                    await ws.send_text(json.dumps({"type": "error", "content": str(e)}))

    except WebSocketDisconnect:
        pass
    finally:
        _websockets.discard(ws)


# ── startup / shutdown ────────────────────────────────────────────────────────

@app.on_event("startup")
async def startup():
    await get_agent()
    add_event_listener(broadcast_event)
    await start_drafting()


@app.on_event("shutdown")
async def shutdown():
    global _stack
    remove_event_listener(broadcast_event)
    await stop_drafting()
    if _stack:
        await _stack.aclose()


# ── main ──────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    uvicorn.run("web:app", host="127.0.0.1", port=3000, reload=False)
