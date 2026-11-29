"""Local chat page for one support conversation.

    python3 -m northwind.ui

Open http://127.0.0.1:8400 and click Start. The page does not call Grok until
then. Phone changes are a button, then a second click tells the agent.
"""

from __future__ import annotations

import asyncio
import os

import requests
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from northwind.agent import _line_id, load_ticket
from northwind.customer_actions import process_customer_action
from northwind.dispatch import fetch_one_ticket
from northwind.eval_cases import mentioned_phrases
from northwind.integrations import load_env
from northwind.trace import connect as trace_connect

PORT = 8400

# Phrase the button performs, the button label, and the sentence sent afterward.
# The sentence is not an exact action line, so the agent hook does not patch again.
_ACTIONS = {
    "airplane off": ("Turn airplane mode off", "Done. Airplane mode is off."),
    "airplane on": ("Turn airplane mode on", "Done. Airplane mode is on."),
    "mobile data off": ("Turn mobile data off", "Done. Mobile data is off."),
    "mobile data on": ("Turn mobile data on", "Done. Mobile data is on."),
    "data roaming off": ("Turn data roaming off", "Done. Data roaming is off."),
    "data roaming on": ("Turn data roaming on", "Done. Data roaming is on."),
    "restart": ("Restart the phone", "Done. The phone has been restarted."),
    "reseat sim": ("Reseat the SIM", "Done. The SIM is reseated."),
}
_PATCH_OK = {
    "Airplane mode modified",
    "Data modified",
    "Data roaming modified",
    "Device restarted",
    "SIM reseated",
}
_UNCHANGED = "I have not changed anything on the phone."


class ReplyBody(BaseModel):
    text: str


class ActionBody(BaseModel):
    phrase: str


class Session:
    def __init__(self) -> None:
        self.ticket = ""
        self.line_id: str | None = None
        self.run_id: str | None = None
        self.status = "idle"  # idle, working, waiting, stopped, error
        self.stop_reason: str | None = None
        self.error: str | None = None
        self.prompt = ""
        self.done_phrases: list[str] = []
        self.notices: list[dict] = []
        self.pending: asyncio.Future | None = None
        self.task: asyncio.Task | None = None

    def busy(self) -> bool:
        return self.task is not None and not self.task.done()


session = Session()
app = FastAPI(title="Northwind support chat")


def network_ok() -> bool:
    load_env()
    base = os.getenv("NETWORK_API_URL", "http://localhost:8300").rstrip("/")
    try:
        response = requests.get(f"{base}/health", timeout=2)
    except requests.RequestException:
        return False
    return response.status_code == 200


def _steps(run_id: str | None) -> list[dict]:
    if not run_id:
        return []
    conn = trace_connect()
    try:
        rows = conn.execute(
            """SELECT step_index, actor, message, tool_name
               FROM run_steps WHERE run_id = ? ORDER BY step_index""",
            (run_id,),
        ).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows]


def _messages(steps: list[dict], notices: list[dict], ticket: str) -> list[dict]:
    """Thread rows. The stored ticket is the header, not a chat bubble."""
    messages: list[dict] = []
    for step in steps:
        if step["actor"] == "user" and step["message"] == ticket:
            continue
        if step["actor"] == "tool":
            messages.append({"kind": "tool", "text": step["tool_name"] or "tool", "step": step["step_index"]})
        elif step["actor"] in ("agent", "user"):
            messages.append({"kind": step["actor"], "text": step["message"] or "", "step": step["step_index"]})
        for notice in notices:
            if notice["after_step"] == step["step_index"]:
                messages.append({"kind": "notice", "text": notice["text"], "step": step["step_index"]})
    return messages


def _action_view() -> dict | None:
    if session.status != "waiting":
        return None
    phrases = [phrase for phrase in mentioned_phrases(session.prompt) if phrase in _ACTIONS]
    if not phrases:
        return None
    buttons = []
    for phrase in phrases:
        label, _sentence = _ACTIONS[phrase]
        buttons.append({"phrase": phrase, "label": label, "done": phrase in session.done_phrases})
    relay = ""
    if session.done_phrases:
        bits = [_ACTIONS[phrase][1].removeprefix("Done. ") for phrase in session.done_phrases]
        relay = "Done. " + " ".join(bits)
    return {"buttons": buttons, "done": bool(session.done_phrases), "relay": relay}


def state() -> dict:
    steps = _steps(session.run_id)
    return {
        "status": session.status,
        "ticket": session.ticket,
        "stop_reason": session.stop_reason,
        "error": session.error,
        "network_ok": network_ok(),
        "action": _action_view(),
        "messages": _messages(steps, session.notices, session.ticket),
    }


def _finish(task: asyncio.Task) -> None:
    session.pending = None
    try:
        session.stop_reason = task.result()
        session.status = "stopped"
    except asyncio.CancelledError:
        session.status = "stopped"
        session.stop_reason = "interrupted"
    except Exception as exc:
        session.status = "error"
        session.error = str(exc)


async def _reply(message: str) -> str:
    loop = asyncio.get_running_loop()
    future: asyncio.Future = loop.create_future()
    session.prompt = message
    session.done_phrases = []
    session.pending = future
    session.status = "waiting"
    try:
        return await future
    finally:
        session.pending = None
        if session.status == "waiting":
            session.status = "working"


def _on_run(run_id: str) -> None:
    session.run_id = run_id


def _on_notice(text: str) -> None:
    steps = _steps(session.run_id)
    after = steps[-1]["step_index"] if steps else -1
    session.notices.append({"after_step": after, "text": text})


@app.get("/", response_class=HTMLResponse)
def page() -> str:
    return _PAGE


@app.get("/api/state")
def api_state() -> dict:
    return state()


@app.post("/api/start")
async def api_start() -> dict:
    if session.busy():
        raise HTTPException(409, "a conversation is already running")
    if not network_ok():
        raise HTTPException(503, "mock network API is not running")
    try:
        ticket = fetch_one_ticket()
    except SystemExit as exc:
        raise HTTPException(400, str(exc.code or exc)) from exc
    session.__init__()
    session.ticket = ticket
    session.line_id = _line_id(ticket)
    session.status = "working"
    session.task = asyncio.create_task(
        load_ticket(ticket, reply=_reply, on_run=_on_run, on_notice=_on_notice)
    )
    session.task.add_done_callback(_finish)
    return state()


@app.post("/api/action")
def api_action(body: ActionBody) -> dict:
    if session.status != "waiting" or session.pending is None or session.pending.done():
        raise HTTPException(409, "the agent is not waiting")
    view = _action_view()
    allowed = {button["phrase"] for button in (view or {}).get("buttons", [])}
    phrase = (body.phrase or "").strip().lower()
    if phrase not in allowed:
        raise HTTPException(409, "that action is not one this question asked for")
    if phrase in session.done_phrases:
        raise HTTPException(409, "that action was already taken")
    result = process_customer_action(phrase, session.line_id or "")
    steps = _steps(session.run_id)
    after = steps[-1]["step_index"] if steps else -1
    session.notices.append({"after_step": after, "text": result or "No phone change"})
    if result in _PATCH_OK:
        session.done_phrases.append(phrase)
    return state()


@app.post("/api/reply")
async def api_reply(body: ReplyBody) -> dict:
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(400, "reply is empty")
    if session.pending is None or session.pending.done():
        raise HTTPException(409, "the agent is not waiting")
    view = _action_view()
    if view is not None and text == view["relay"] and not view["done"]:
        raise HTTPException(409, "take the phone action first")
    session.pending.set_result(text)
    return state()


def main() -> None:
    uvicorn.run(app, host="127.0.0.1", port=PORT)


_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Northwind support</title>
<style>
  :root { color-scheme: light; }
  * { box-sizing: border-box; }
  body { margin: 0; font: 16px/1.45 "Iowan Old Style", Palatino, Georgia, serif; background: #f4f1ea; color: #1c1915; }
  header { display: flex; justify-content: space-between; gap: 16px; align-items: center; padding: 16px 20px; background: #1f3d34; color: #f4f1ea; }
  header h1 { margin: 0; font-size: 18px; font-weight: 600; letter-spacing: 0.01em; }
  header p { margin: 4px 0 0; font: 13px/1.4 ui-sans-serif, system-ui, sans-serif; opacity: 0.85; }
  button, textarea { font: 15px/1.3 ui-sans-serif, system-ui, sans-serif; }
  button { border: 0; border-radius: 999px; padding: 10px 16px; background: #e7c27a; color: #1c1915; cursor: pointer; }
  button:disabled { opacity: 0.45; cursor: default; }
  button.ghost { background: transparent; color: inherit; border: 1px solid currentColor; }
  button.tell { background: #1f3d34; color: #f4f1ea; }
  main { max-width: 760px; margin: 0 auto; padding: 16px; display: flex; flex-direction: column; min-height: calc(100vh - 74px); }
  .banner { background: #f3d6d0; color: #6d241c; border-radius: 10px; padding: 10px 12px; margin-bottom: 12px; font: 14px/1.4 ui-sans-serif, system-ui, sans-serif; }
  .ticket { background: #fff; border-radius: 12px; padding: 12px 14px; margin-bottom: 12px; white-space: pre-wrap; font: 14px/1.4 ui-sans-serif, system-ui, sans-serif; }
  #thread { flex: 1; display: flex; flex-direction: column; gap: 8px; padding-bottom: 12px; }
  .bubble { max-width: 78%; padding: 10px 12px; border-radius: 14px; white-space: pre-wrap; }
  .agent { align-self: flex-start; background: #fff; }
  .user { align-self: flex-end; background: #1f3d34; color: #f4f1ea; }
  .tool, .notice, .status { align-self: center; font: 13px/1.3 ui-sans-serif, system-ui, sans-serif; color: #5c564c; }
  .notice { color: #1f3d34; }
  form { display: flex; gap: 8px; align-items: end; position: sticky; bottom: 0; background: #f4f1ea; padding: 8px 0 12px; }
  textarea { flex: 1; resize: none; min-height: 52px; border-radius: 12px; border: 1px solid #d9d3c7; padding: 10px 12px; background: #fff; }
  .actions { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .actions p { margin: 0; font: 13px/1.3 ui-sans-serif, system-ui, sans-serif; color: #5c564c; }
</style>
</head>
<body>
<header>
  <div>
    <h1>Northwind support</h1>
    <p id="subtitle">One new incident at a time</p>
  </div>
  <button id="start" type="button">Start</button>
</header>
<main>
  <div id="banner" class="banner" hidden></div>
  <div id="ticket" class="ticket" hidden></div>
  <div id="thread"></div>
  <form id="composer">
    <textarea id="text" rows="2" placeholder="Reply to the agent"></textarea>
    <button id="send" type="submit">Send</button>
  </form>
</main>
<script>
const banner = document.getElementById("banner");
const ticket = document.getElementById("ticket");
const thread = document.getElementById("thread");
const composer = document.getElementById("composer");
const text = document.getElementById("text");
const send = document.getElementById("send");
const start = document.getElementById("start");
const subtitle = document.getElementById("subtitle");
let mode = "";
let threadHtml = "";

function esc(value) {
  return String(value ?? "").replace(/[&<>]/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[ch]));
}

function renderThread(messages, status, stopReason) {
  const rows = messages.map((row) => {
    if (row.kind === "tool") return `<div class="tool">Checked ${esc(row.text)}</div>`;
    if (row.kind === "notice") return `<div class="notice">${esc(row.text)}</div>`;
    return `<div class="bubble ${row.kind}">${esc(row.text)}</div>`;
  });
  if (status === "working") rows.push(`<div class="status">Checking the line…</div>`);
  if (status === "stopped" && stopReason) rows.push(`<div class="status">Stopped: ${esc(stopReason)}</div>`);
  if (status === "error") rows.push(`<div class="status">The conversation stopped with an error.</div>`);
  const html = rows.join("");
  if (html === threadHtml) return;
  const nearBottom = window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 80;
  threadHtml = html;
  thread.innerHTML = html;
  if (nearBottom) thread.lastElementChild?.scrollIntoView({ block: "nearest" });
}

function renderComposer(data) {
  const waiting = data.status === "waiting";
  const action = waiting ? data.action : null;
  const buttons = action ? action.buttons.map((b) => b.phrase + (b.done ? "1" : "0")).join(",") : "";
  const next = `${data.status}|${buttons}|${action ? action.done : ""}|${data.network_ok}`;
  start.disabled = data.status === "working" || data.status === "waiting" || !data.network_ok;
  if (next === mode) return;
  mode = next;
  if (!waiting) {
    composer.innerHTML = `<textarea id="text" rows="2" placeholder="Reply to the agent" disabled></textarea><button id="send" type="submit" disabled>Send</button>`;
    return;
  }
  if (!action) {
    composer.innerHTML = `<textarea id="text" rows="2" placeholder="Reply to the agent"></textarea><button id="send" type="submit">Send</button>`;
    composer.querySelector("#text").focus();
    return;
  }
  const tell = action.done ? "" : "disabled";
  const actionButtons = action.buttons.map((button) =>
    `<button type="button" class="do-action" data-phrase="${esc(button.phrase)}" ${button.done ? "disabled" : ""}>${esc(button.label)}</button>`
  ).join("");
  composer.innerHTML = `<div class="actions">
    <p>${action.done ? "The phone was updated." : "Use a button to change the phone, then tell the agent."}</p>
    ${actionButtons}
    <button type="button" id="tell" class="tell" ${tell}>Tell the agent</button>
    <button type="button" class="ghost" id="skip">I didn't change anything</button>
  </div>`;
}

async function post(url, body) {
  const response = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : "{}",
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || response.statusText);
  return data;
}

function show(data) {
  if (!data.network_ok) {
    banner.hidden = false;
    banner.textContent = "The mock network API is not running on port 8300. Start it, then refresh.";
  } else if (data.error) {
    banner.hidden = false;
    banner.textContent = data.error;
  } else {
    banner.hidden = true;
    banner.textContent = "";
  }
  ticket.hidden = !data.ticket;
  ticket.textContent = data.ticket || "";
  const first = (data.ticket || "").split("\\n")[0];
  subtitle.textContent = first || "One new incident at a time";
  if (data.error) subtitle.textContent = data.error;
  renderThread(data.messages || [], data.status, data.stop_reason);
  renderComposer(data);
}

async function refresh() {
  try { show(await (await fetch("/api/state")).json()); }
  catch (err) { banner.hidden = false; banner.textContent = err.message; }
}

start.addEventListener("click", async () => {
  start.disabled = true;
  try { show(await post("/api/start")); }
  catch (err) { banner.hidden = false; banner.textContent = err.message; start.disabled = false; }
});

composer.addEventListener("submit", async (event) => {
  event.preventDefault();
  const field = composer.querySelector("#text");
  if (!field) return;
  const value = field.value.trim();
  if (!value) return;
  field.disabled = true;
  try { show(await post("/api/reply", { text: value })); }
  catch (err) { banner.hidden = false; banner.textContent = err.message; field.disabled = false; }
});

composer.addEventListener("click", async (event) => {
  const id = event.target.id;
  const phrase = event.target.dataset ? event.target.dataset.phrase : "";
  if (event.target.classList.contains("do-action") && phrase) {
    event.target.disabled = true;
    try { show(await post("/api/action", { phrase })); }
    catch (err) {
      banner.hidden = false;
      banner.textContent = err.message;
      event.target.disabled = false;
    }
    return;
  }
  if (id === "tell") {
    const relay = (await (await fetch("/api/state")).json()).action?.relay;
    if (!relay) return;
    try { show(await post("/api/reply", { text: relay })); }
    catch (err) { banner.hidden = false; banner.textContent = err.message; }
    return;
  }
  if (id === "skip") {
    try { show(await post("/api/reply", { text: "I have not changed anything on the phone." })); }
    catch (err) { banner.hidden = false; banner.textContent = err.message; }
  }
});

refresh();
setInterval(refresh, 1000);
</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
