"""Tests for Telegram notifications (`bm.notify` and CLI integration)."""

from __future__ import annotations

import argparse
import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import httpx

from bm import cli, db, notify


def _temp_conn(test_case: unittest.TestCase):
    tmp = tempfile.TemporaryDirectory()
    test_case.addCleanup(tmp.cleanup)
    with mock.patch.dict(os.environ, {"BM_HOME": tmp.name}):
        conn = db.connect()
    test_case.addCleanup(conn.close)
    return conn


class NotifyFormattingTests(unittest.TestCase):
    def test_format_success_with_new_items(self):
        report = {
            "duration_s": 144,
            "failed": [],
            "errors": {},
            "hn": {"seen": 30, "new": 2, "updated": 1, "missing": 0},
            "hn_skipped": False,
            "x_bookmarks": {"responses": 2, "tweets": 40, "new": 3, "scrolls": 2},
            "x_likes": {"responses": 1, "tweets": 20, "new": 0, "scrolls": 1},
            "x_threads": {"checked": 2, "with_replies": 1, "replies": 4},
            "x_skipped": False,
            "links": {"fetched": 5, "ok": 4, "failed": 1, "skipped_type": 0},
            "embed": {"items": 5, "chunks": 22},
        }
        msg = notify.format_sync_summary(report)
        self.assertIn("✅ <b>bm sync succeeded</b> (2m 24s)", msg)
        self.assertIn("• <b>HN</b>: 2 new, 1 updated (30 seen)", msg)
        self.assertIn("• <b>X bookmarks</b>: 3 new (40 tweets)", msg)
        self.assertIn("• <b>X likes</b>: 0 new (20 tweets)", msg)
        self.assertIn("• <b>X threads</b>: 2 checked, 1 with replies (4 replies)", msg)
        self.assertIn("• <b>Links</b>: 5 fetched (4 ok, 1 failed)", msg)
        self.assertIn("• <b>Embed</b>: 5 items (22 chunks)", msg)

    def test_format_success_up_to_date(self):
        report = {
            "duration_s": 12,
            "failed": [],
            "errors": {},
            "hn": {"seen": 30, "new": 0, "updated": 0, "missing": 0},
            "hn_skipped": False,
            "x_bookmarks": {"responses": 1, "tweets": 20, "new": 0, "scrolls": 0},
            "x_likes": {"responses": 1, "tweets": 20, "new": 0, "scrolls": 0},
            "x_threads": {"checked": 0, "with_replies": 0, "replies": 0},
            "x_skipped": False,
            "links": {"fetched": 0, "ok": 0, "failed": 0, "skipped_type": 0},
            "embed": {"items": 0, "chunks": 0},
        }
        msg = notify.format_sync_summary(report)
        self.assertIn("✅ <b>bm sync succeeded</b> (12s)", msg)
        self.assertIn("• <b>Embed</b>: up to date", msg)
        self.assertNotIn("X threads", msg)

    def test_format_partial_failure_and_html_escaping(self):
        report = {
            "duration_s": 5,
            "failed": ["x"],
            "errors": {"x": "Not logged in <script>&test</script>. Run `bm x login` first."},
            "hn": {"seen": 30, "new": 0, "updated": 0, "missing": 0},
            "hn_skipped": False,
            "x_bookmarks": None,
            "x_likes": None,
            "x_threads": None,
            "x_skipped": False,
            "links": {"fetched": 0, "ok": 0, "failed": 0, "skipped_type": 0},
            "embed": {"items": 0, "chunks": 0},
        }
        msg = notify.format_sync_summary(report)
        self.assertIn("❌ <b>bm sync failed</b>: x (5s)", msg)
        self.assertIn("&lt;script&gt;&amp;test&lt;/script&gt;", msg)
        self.assertNotIn("<script>", msg)

    def test_format_truncates_long_messages(self):
        report = {
            "duration_s": 1,
            "failed": ["x", "hn", "links", "embed"],
            "errors": {
                "hn": "e" * 500,
                "x": "x" * 500,
                "links": "l" * 500,
                "embed": "m" * 500,
                "sync": "s" * 500,
            },
        }
        with mock.patch.object(notify, "MAX_MESSAGE_LEN", 200):
            msg = notify.format_sync_summary(report)
        self.assertLessEqual(len(msg), 200)
        self.assertTrue(msg.endswith("<i>…(truncated)</i>"))


class TelegramConfigAndSendTests(unittest.TestCase):
    def test_get_telegram_config_env_overrides_db(self):
        conn = _temp_conn(self)
        db.set_setting(conn, "telegram_bot_token", "db-token-1234")
        db.set_setting(conn, "telegram_chat_id", "111")

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BM_TELEGRAM_BOT_TOKEN", None)
            os.environ.pop("BM_TELEGRAM_CHAT_ID", None)
            self.assertEqual(notify.get_telegram_config(conn), ("db-token-1234", "111"))

        with mock.patch.dict(
            os.environ,
            {"BM_TELEGRAM_BOT_TOKEN": " env-tok ", "BM_TELEGRAM_CHAT_ID": " 222 "},
        ):
            self.assertEqual(notify.get_telegram_config(conn), ("env-tok", "222"))

    def test_send_telegram_success(self):
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {"ok": True, "result": {"message_id": 1}}
        with mock.patch("bm.notify.httpx.post", return_value=resp) as post:
            notify.send_telegram("123:ABC", "999", "hello")
        post.assert_called_once()
        args, kwargs = post.call_args
        self.assertEqual(args[0], "https://api.telegram.org/bot123:ABC/sendMessage")
        self.assertEqual(kwargs["json"]["chat_id"], "999")
        self.assertEqual(kwargs["json"]["text"], "hello")
        self.assertEqual(kwargs["json"]["parse_mode"], "HTML")

    def test_send_telegram_api_error(self):
        resp = mock.Mock(status_code=400)
        resp.json.return_value = {"ok": False, "description": "Bad Request: chat not found"}
        with mock.patch("bm.notify.httpx.post", return_value=resp):
            with self.assertRaises(notify.NotifyError) as ctx:
                notify.send_telegram("123:ABC", "999", "hello")
        self.assertIn("chat not found", str(ctx.exception))

    def test_send_telegram_redacts_token_on_network_error(self):
        tok = "987654:SECRET_TOKEN"
        with mock.patch(
            "bm.notify.httpx.post",
            side_effect=httpx.ConnectError(f"failed connecting to https://api.telegram.org/bot{tok}/sendMessage"),
        ):
            with self.assertRaises(notify.NotifyError) as ctx:
                notify.send_telegram(tok, "999", "hello")
        self.assertNotIn(tok, str(ctx.exception))
        self.assertIn("<redacted>", str(ctx.exception))

    def test_notify_sync_skips_when_unconfigured(self):
        conn = _temp_conn(self)
        logs: list[str] = []
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BM_TELEGRAM_BOT_TOKEN", None)
            os.environ.pop("BM_TELEGRAM_CHAT_ID", None)
            ok = notify.notify_sync(conn, {"failed": [], "errors": {}}, log=logs.append)
        self.assertFalse(ok)
        self.assertTrue(any("skipped" in line for line in logs))

    def test_notify_sync_does_not_raise_on_send_failure(self):
        conn = _temp_conn(self)
        db.set_setting(conn, "telegram_bot_token", "123:ABC")
        db.set_setting(conn, "telegram_chat_id", "999")
        logs: list[str] = []
        with mock.patch("bm.notify.send_telegram", side_effect=notify.NotifyError("boom")):
            ok = notify.notify_sync(conn, {"failed": [], "errors": {}}, log=logs.append)
        self.assertFalse(ok)
        self.assertTrue(any("telegram failed: boom" in line for line in logs))


class CliNotifyIntegrationTests(unittest.TestCase):
    def test_cmd_config_masks_token(self):
        conn = _temp_conn(self)
        db.set_setting(conn, "telegram_bot_token", "123456789:ABCDEFG_XYZ")
        db.set_setting(conn, "hn_user", "alice")

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.cmd_config(argparse.Namespace(key=None, value=None), conn)
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("hn_user = alice", out)
        self.assertIn("telegram_bot_token = ****..._XYZ", out)
        self.assertNotIn("123456789:ABCDEFG_XYZ", out)

    def test_cmd_sync_notify_on_success_and_failure(self):
        conn = _temp_conn(self)
        db.set_setting(conn, "hn_user", "alice")
        args = argparse.Namespace(
            source="hn",
            full=False,
            no_links=True,
            no_embed=True,
            notify=True,
        )

        # Success case
        with (
            mock.patch("bm.hn.sync", return_value={"seen": 5, "new": 1, "updated": 0, "missing": 0}),
            mock.patch("bm.notify.notify_sync", return_value=True) as nsync,
        ):
            rc = cli.cmd_sync(args, conn)
        self.assertEqual(rc, 0)
        nsync.assert_called_once()
        report = nsync.call_args[0][1]
        self.assertEqual(report["failed"], [])
        self.assertEqual(report["hn"]["new"], 1)

        # Failure case
        with (
            mock.patch("bm.hn.sync", side_effect=RuntimeError("hn down")),
            mock.patch("bm.notify.notify_sync", return_value=True) as nsync,
        ):
            rc = cli.cmd_sync(args, conn)
        self.assertEqual(rc, 1)
        nsync.assert_called_once()
        report = nsync.call_args[0][1]
        self.assertEqual(report["failed"], ["hn"])
        self.assertIn("hn down", report["errors"]["hn"])


if __name__ == "__main__":
    unittest.main()
