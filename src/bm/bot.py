"""Always-on Telegram command bot (`/sync`, `/status`, `/help`)."""

from __future__ import annotations

import html
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

import httpx

from . import api, db, notify


def parse_command(text: str) -> tuple[str, list[str]] | None:
    """Parse '/cmd@bot arg1 arg2' into ('cmd', ['arg1', 'arg2']), or None."""
    s = (text or "").strip()
    if not s.startswith("/"):
        return None
    parts = s.split()
    head = parts[0][1:]
    if "@" in head:
        head = head.split("@", 1)[0]
    cmd = head.lower()
    if not cmd:
        return None
    return cmd, parts[1:]


def _fmt_local_ts(iso_ts: str | None) -> str:
    if not iso_ts:
        return "never"
    try:
        dt = datetime.fromisoformat(iso_ts)
        return dt.astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return iso_ts


def _fmt_source_sync(ts: str | None, new_count: str | None) -> str:
    base = _fmt_local_ts(ts)
    if new_count is not None:
        return f"+{html.escape(new_count)} new ({base})"
    return base


def format_status(conn: sqlite3.Connection, sync_running: bool) -> str:
    """Format `api.stats(conn)` as an HTML Telegram status message."""
    st = api.stats(conn)
    state_label = "🔄 sync running" if sync_running else "idle"
    lists = st.get("lists") or {}
    links = st.get("links") or {}
    last = st.get("last_sync") or {}

    new_hn = db.get_setting(conn, "last_sync_new_hn")
    new_bm = db.get_setting(conn, "last_sync_new_x_bookmarks")
    new_likes = db.get_setting(conn, "last_sync_new_x_likes")

    lines = [f"📊 <b>bm status</b> ({state_label})"]

    raw_summary = db.get_setting(conn, "last_sync_summary")
    if raw_summary:
        try:
            s = json.loads(raw_summary)
            failed = s.get("failed") or []
            badge = "✅" if not failed else f"❌ failed: {html.escape(', '.join(failed))}"
            when = _fmt_local_ts(s.get("finished_at"))
            dur = notify._fmt_duration(float(s.get("duration_s") or 0))
            parts = []
            if s.get("x_bookmarks_new") is not None:
                parts.append(f"{s['x_bookmarks_new']} bookmarks")
            if s.get("x_likes_new") is not None:
                parts.append(f"{s['x_likes_new']} likes")
            if s.get("hn_new") is not None:
                parts.append(f"{s['hn_new']} HN")
            grabbed = f" — {', '.join(parts)}" if parts else ""
            lines.append(f"• <b>Last run</b>: {badge} at {when} ({dur}){grabbed}")
        except (ValueError, TypeError):
            pass

    lines.extend([
        "• <b>Last sync</b>:",
        f"  X bookmarks: {_fmt_source_sync(last.get('x_bookmarks'), new_bm)}",
        f"  X likes: {_fmt_source_sync(last.get('x_likes'), new_likes)}",
        f"  HN: {_fmt_source_sync(last.get('hn'), new_hn)}",
        f"• <b>Totals</b>: {st.get('items', 0)} items "
        f"(X bookmarks: {lists.get('bookmark', 0)}, "
        f"X likes: {lists.get('like', 0)}, "
        f"HN: {lists.get('favorite', 0)})",
        f"• <b>Links</b>: {links.get('with_text', 0)} ok, "
        f"{links.get('pending', 0)} pending, "
        f"{links.get('failed', 0)} failed · "
        f"<b>Embedded</b>: {st.get('embedded_items', 0)}",
    ])

    return "\n".join(lines)


def is_sync_running(proc: subprocess.Popen | None) -> bool:
    """True if a child sync process is still running or `.sync.lock` exists."""
    if proc is not None and proc.poll() is None:
        return True
    return (db.home() / ".sync.lock").exists()


def _sync_command(source: str | None) -> list[str]:
    script = Path(__file__).resolve().parents[2] / "scripts" / "bm-sync.sh"
    extra = ["--source", source] if source else []
    if script.is_file() and os.access(script, os.X_OK):
        return ["/bin/bash", str(script), *extra]
    return [sys.executable, "-m", "bm.cli", "sync", "--notify", *extra]


@dataclass
class BotState:
    token: str
    chat_id: str
    proc: subprocess.Popen | None = None
    send_fn: Callable[[str, str, str], None] = notify.send_telegram
    spawn_fn: Callable[..., subprocess.Popen] = subprocess.Popen


def _reply(state: BotState, text: str, log: Callable[[str], None]) -> None:
    try:
        state.send_fn(state.token, state.chat_id, text)
    except Exception as e:
        log(f"bot: failed to send reply: {e}")


def handle_update(
    state: BotState,
    update: dict,
    log: Callable[[str], None] = print,
) -> None:
    """Handle one Telegram update dict."""
    if state.proc is not None and state.proc.poll() is not None:
        state.proc = None

    msg = update.get("message")
    if not isinstance(msg, dict):
        return

    chat = msg.get("chat") or {}
    if str(chat.get("id")) != str(state.chat_id):
        return

    parsed = parse_command(msg.get("text") or "")
    if parsed is None:
        return

    cmd, args = parsed
    if cmd == "sync":
        source: str | None = None
        if args:
            if len(args) == 1 and args[0].lower() in ("hn", "x"):
                source = args[0].lower()
            else:
                _reply(state, "Usage: <code>/sync [hn|x]</code>", log)
                return

        if is_sync_running(state.proc):
            _reply(state, "⏳ A sync is already running.", log)
            return

        cmd_argv = _sync_command(source)
        state.proc = state.spawn_fn(
            cmd_argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        label = f" ({source})" if source else ""
        _reply(state, f"🔄 Starting <b>bm sync{label}</b>…", log)
        return

    if cmd == "status":
        conn = db.connect()
        try:
            text = format_status(conn, is_sync_running(state.proc))
        finally:
            conn.close()
        _reply(state, text, log)
        return

    if cmd in ("help", "start"):
        _reply(
            state,
            "<b>bm commands</b>\n"
            "• /sync — sync HN + X, fetch links, embed\n"
            "• /sync hn or /sync x — sync one source\n"
            "• /status — counts and last sync times\n"
            "• /help — show this message",
            log,
        )
        return

    _reply(state, "Unknown command. Try /sync, /status, or /help.", log)


def _register_commands(
    client: httpx.Client,
    token: str,
    log: Callable[[str], None] = print,
) -> None:
    """Register bot commands with Telegram (best-effort)."""
    try:
        client.post(
            f"https://api.telegram.org/bot{token}/setMyCommands",
            json={
                "commands": [
                    {"command": "sync", "description": "Start bm sync (optional: hn or x)"},
                    {"command": "status", "description": "Show bookmark counts and last sync"},
                    {"command": "help", "description": "Show available commands"},
                ]
            },
            timeout=10.0,
        )
    except Exception as e:
        msg = str(e).replace(token, "<redacted>")
        log(f"bot: setMyCommands skipped: {msg}")


def run_bot(log: Callable[[str], None] = print) -> int:
    """Run the long-polling Telegram command bot until SIGINT/SIGTERM."""
    conn = db.connect()
    try:
        token, chat_id = notify.get_telegram_config(conn)
    finally:
        conn.close()

    if not token or not chat_id:
        log(
            "bot: telegram_bot_token and telegram_chat_id must be configured "
            "(run `bm config telegram_bot_token <token>` and `bm config telegram_chat_id <id>`)"
        )
        return 1

    stopped = False

    def _stop(_signum, _frame):
        nonlocal stopped
        stopped = True

    prev_int = signal.signal(signal.SIGINT, _stop)
    prev_term = signal.signal(signal.SIGTERM, _stop)

    state = BotState(token=token, chat_id=chat_id)
    offset: int | None = None
    backoff = 5

    try:
        with httpx.Client(timeout=45.0) as client:
            _register_commands(client, token, log=log)

            # Drain stale updates on startup so old messages don't trigger syncs
            try:
                resp = client.get(
                    f"https://api.telegram.org/bot{token}/getUpdates",
                    params={"timeout": 0, "allowed_updates": '["message"]'},
                    timeout=10.0,
                )
                data = resp.json()
                if data.get("ok") and data.get("result"):
                    offset = max(u["update_id"] for u in data["result"]) + 1
            except Exception as e:
                log(f"bot: initial drain failed: {str(e).replace(token, '<redacted>')}")

            log("bot: listening for Telegram commands")
            while not stopped:
                try:
                    params: dict = {"timeout": 30, "allowed_updates": '["message"]'}
                    if offset is not None:
                        params["offset"] = offset
                    resp = client.get(
                        f"https://api.telegram.org/bot{token}/getUpdates",
                        params=params,
                    )
                    data = resp.json()
                    if resp.status_code >= 400 or not data.get("ok"):
                        raise notify.NotifyError(
                            data.get("description") or f"HTTP {resp.status_code}"
                        )
                    backoff = 5
                    for upd in data.get("result", []):
                        offset = upd["update_id"] + 1
                        handle_update(state, upd, log=log)
                except Exception as e:
                    if stopped:
                        break
                    msg = str(e).replace(token, "<redacted>")
                    log(f"bot: poll error ({msg}); retrying in {backoff}s")
                    for _ in range(backoff):
                        if stopped:
                            break
                        time.sleep(1)
                    backoff = min(backoff * 2, 30)
    finally:
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)

    log("bot: stopped")
    return 0
