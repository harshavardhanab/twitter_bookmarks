"""Telegram notifications for `bm sync`."""

from __future__ import annotations

import html
import os
import sqlite3
from typing import Callable

import httpx

from . import db

MAX_MESSAGE_LEN = 4000


class NotifyError(RuntimeError):
    """Raised when sending a notification fails."""


def _clean(val: str | None) -> str | None:
    if val is None:
        return None
    s = val.strip()
    return s if s else None


def get_telegram_config(conn: sqlite3.Connection) -> tuple[str | None, str | None]:
    """Return (bot_token, chat_id) from env vars or DB settings."""
    token = _clean(os.environ.get("BM_TELEGRAM_BOT_TOKEN")) or _clean(
        db.get_setting(conn, "telegram_bot_token")
    )
    chat_id = _clean(os.environ.get("BM_TELEGRAM_CHAT_ID")) or _clean(
        db.get_setting(conn, "telegram_chat_id")
    )
    return token, chat_id


def _fmt_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    if total < 60:
        return f"{total}s"
    mins, secs = divmod(total, 60)
    if mins < 60:
        return f"{mins}m {secs}s"
    hours, mins = divmod(mins, 60)
    return f"{hours}h {mins}m {secs}s"


def _err_text(err: str, limit: int = 300) -> str:
    s = err.strip()
    if len(s) > limit:
        s = s[: limit - 3] + "..."
    return f"❌ <code>{html.escape(s)}</code>"


def format_sync_summary(report: dict) -> str:
    """Format a `bm sync` report dict as an HTML Telegram message."""
    failed: list[str] = report.get("failed") or []
    errors: dict[str, str] = report.get("errors") or {}
    dur = _fmt_duration(float(report.get("duration_s") or 0))

    if not failed:
        header = f"✅ <b>bm sync succeeded</b> ({dur})"
    else:
        failed_str = html.escape(", ".join(failed))
        header = f"❌ <b>bm sync failed</b>: {failed_str} ({dur})"

    lines = [header]

    # HN
    if report.get("hn_skipped"):
        lines.append("• <b>HN</b>: skipped")
    elif "hn" in errors:
        lines.append(f"• <b>HN</b>: {_err_text(errors['hn'])}")
    elif report.get("hn") is not None:
        hn = report["hn"]
        lines.append(
            f"• <b>HN</b>: {hn.get('new', 0)} new, {hn.get('updated', 0)} updated "
            f"({hn.get('seen', 0)} seen)"
        )

    # X
    if report.get("x_skipped"):
        lines.append("• <b>X</b>: skipped")
    elif "x" in errors:
        lines.append(f"• <b>X</b>: {_err_text(errors['x'])}")
    else:
        for key, label in (("bookmarks", "X bookmarks"), ("likes", "X likes")):
            err_key = f"x {key}"
            stats = report.get(f"x_{key}")
            if err_key in errors:
                lines.append(f"• <b>{label}</b>: {_err_text(errors[err_key])}")
            elif stats is not None:
                stopped = stats.get("stopped")
                suffix = f" (stopped: {html.escape(str(stopped))})" if stopped else ""
                lines.append(
                    f"• <b>{label}</b>: {stats.get('new', 0)} new "
                    f"({stats.get('tweets', 0)} tweets){suffix}"
                )

    # X threads
    threads = report.get("x_threads")
    if "x threads" in errors:
        lines.append(f"• <b>X threads</b>: {_err_text(errors['x threads'])}")
    elif threads and threads.get("checked", 0) > 0:
        lines.append(
            f"• <b>X threads</b>: {threads.get('checked', 0)} checked, "
            f"{threads.get('with_replies', 0)} with replies "
            f"({threads.get('replies', 0)} replies)"
        )

    # Links
    if "links" in errors:
        lines.append(f"• <b>Links</b>: {_err_text(errors['links'])}")
    elif report.get("links") is not None:
        links = report["links"]
        lines.append(
            f"• <b>Links</b>: {links.get('fetched', 0)} fetched "
            f"({links.get('ok', 0)} ok, {links.get('failed', 0)} failed)"
        )

    # Embed
    if "embed" in errors:
        lines.append(f"• <b>Embed</b>: {_err_text(errors['embed'])}")
    elif report.get("embed") is not None:
        emb = report["embed"]
        items = emb.get("items", 0)
        if items == 0:
            lines.append("• <b>Embed</b>: up to date")
        else:
            lines.append(
                f"• <b>Embed</b>: {items} items ({emb.get('chunks', 0)} chunks)"
            )

    # Unexpected crash
    if "sync" in errors:
        lines.append(f"• <b>Error</b>: {_err_text(errors['sync'])}")

    msg = "\n".join(lines)
    if len(msg) <= MAX_MESSAGE_LEN:
        return msg

    # Truncate cleanly at line boundaries so HTML tags stay balanced
    out: list[str] = []
    total = 0
    suffix = "\n<i>…(truncated)</i>"
    budget = MAX_MESSAGE_LEN - len(suffix)
    for line in lines:
        add = len(line) + (1 if out else 0)
        if total + add > budget:
            break
        out.append(line)
        total += add
    if not out:
        return header[: MAX_MESSAGE_LEN - 3] + "..."
    return "\n".join(out) + suffix


def send_telegram(
    token: str,
    chat_id: str,
    text: str,
    parse_mode: str = "HTML",
    timeout: float = 15.0,
) -> None:
    """Send a message via the Telegram Bot API."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": parse_mode,
        "disable_web_page_preview": True,
    }
    try:
        resp = httpx.post(url, json=payload, timeout=timeout)
    except httpx.HTTPError as e:
        msg = str(e).replace(token, "<redacted>")
        raise NotifyError(f"Telegram request failed: {msg}") from e

    try:
        data = resp.json()
    except ValueError:
        data = {}

    if resp.status_code >= 400 or not data.get("ok"):
        desc = data.get("description") or f"HTTP {resp.status_code}"
        raise NotifyError(f"Telegram API error: {desc}")


def notify_sync(
    conn: sqlite3.Connection,
    report: dict,
    log: Callable[[str], None] = print,
) -> bool:
    """Send a sync summary to Telegram if configured. Never raises."""
    token, chat_id = get_telegram_config(conn)
    if not token or not chat_id:
        log("notify: skipped (configure telegram_bot_token and telegram_chat_id via bm config)")
        return False

    try:
        text = format_sync_summary(report)
        send_telegram(token, chat_id, text)
    except Exception as e:
        log(f"notify: telegram failed: {e}")
        return False

    log("notify: telegram sent")
    return True
