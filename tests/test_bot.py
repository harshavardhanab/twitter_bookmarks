"""Tests for the Telegram command bot (`bm.bot`)."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bm import bot, cli, db


class ParseCommandTests(unittest.TestCase):
    def test_parse_command_variants(self):
        self.assertEqual(bot.parse_command("/sync"), ("sync", []))
        self.assertEqual(bot.parse_command("/sync@X_bm_likes_bot"), ("sync", []))
        self.assertEqual(bot.parse_command("  /SYNC@X_bm_likes_bot  hn "), ("sync", ["hn"]))
        self.assertEqual(bot.parse_command("/status"), ("status", []))
        self.assertIsNone(bot.parse_command("hello world"))
        self.assertIsNone(bot.parse_command("/"))
        self.assertIsNone(bot.parse_command(""))


class HandleUpdateTests(unittest.TestCase):
    def _make_state(self):
        sent: list[str] = []
        spawned: list[list[str]] = []

        def send_fn(token: str, chat_id: str, text: str) -> None:
            sent.append(text)

        def spawn_fn(argv, **_kwargs):
            spawned.append(argv)
            proc = mock.Mock()
            proc.poll.return_value = None  # still running
            return proc

        state = bot.BotState(
            token="123:ABC",
            chat_id="123456",
            send_fn=send_fn,
            spawn_fn=spawn_fn,
        )
        return state, sent, spawned

    def test_ignores_unauthorized_chat_id(self):
        state, sent, spawned = self._make_state()
        bot.handle_update(
            state,
            {"update_id": 1, "message": {"chat": {"id": 999999}, "text": "/sync"}},
        )
        self.assertEqual(sent, [])
        self.assertEqual(spawned, [])

    def test_sync_spawns_and_blocks_concurrent(self):
        state, sent, spawned = self._make_state()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"BM_HOME": tmp}):
            bot.handle_update(
                state,
                {"update_id": 1, "message": {"chat": {"id": 123456}, "text": "/sync"}},
            )
            self.assertEqual(len(spawned), 1)
            self.assertIn("Starting", sent[0])

            # Second /sync while proc is still running should not spawn
            bot.handle_update(
                state,
                {"update_id": 2, "message": {"chat": {"id": 123456}, "text": "/sync"}},
            )
            self.assertEqual(len(spawned), 1)
            self.assertIn("already running", sent[1])

    def test_sync_respects_lock_dir(self):
        state, sent, spawned = self._make_state()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"BM_HOME": tmp}):
            (Path(tmp) / ".sync.lock").mkdir()
            bot.handle_update(
                state,
                {"update_id": 1, "message": {"chat": {"id": 123456}, "text": "/sync"}},
            )
        self.assertEqual(spawned, [])
        self.assertIn("already running", sent[0])

    def test_sync_source_arg_and_invalid_arg(self):
        state, sent, spawned = self._make_state()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"BM_HOME": tmp}):
            bot.handle_update(
                state,
                {"update_id": 1, "message": {"chat": {"id": 123456}, "text": "/sync foo"}},
            )
            self.assertEqual(spawned, [])
            self.assertIn("Usage:", sent[0])

            bot.handle_update(
                state,
                {"update_id": 2, "message": {"chat": {"id": 123456}, "text": "/sync hn"}},
            )
            self.assertEqual(len(spawned), 1)
            self.assertEqual(spawned[0][-2:], ["--source", "hn"])
            self.assertIn("(hn)", sent[1])

    def test_status_formats_db_stats(self):
        state, sent, _ = self._make_state()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"BM_HOME": tmp}):
            conn = db.connect()
            db.set_setting(conn, "last_sync_hn", "2026-11-26T02:30:00+00:00")
            db.set_setting(conn, "last_sync_new_hn", "2")
            db.set_setting(conn, "last_sync_x_bookmarks", "2026-11-26T02:31:00+00:00")
            db.set_setting(conn, "last_sync_new_x_bookmarks", "3")
            db.set_setting(
                conn,
                "last_sync_summary",
                json.dumps(
                    {
                        "finished_at": "2026-11-26T02:32:00+00:00",
                        "duration_s": 18.0,
                        "failed": [],
                        "hn_new": 2,
                        "x_bookmarks_new": 3,
                        "x_likes_new": None,
                    }
                ),
            )
            conn.close()
            bot.handle_update(
                state,
                {"update_id": 1, "message": {"chat": {"id": 123456}, "text": "/status"}},
            )
        self.assertEqual(len(sent), 1)
        self.assertIn("bm status", sent[0])
        self.assertIn("idle", sent[0])
        self.assertIn("Totals", sent[0])
        self.assertIn("+2 new (", sent[0])
        self.assertIn("+3 new (", sent[0])
        self.assertIn("Last run", sent[0])
        self.assertIn("3 bookmarks, 2 HN", sent[0])
        self.assertLess(sent[0].index("Last run"), sent[0].index("Totals"))
        self.assertLess(sent[0].index("Last sync"), sent[0].index("Totals"))

    def test_cmd_sync_persists_last_sync_summary_and_new_counts(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"BM_HOME": tmp}):
            conn = db.connect()
            db.set_setting(conn, "hn_user", "alice")
            args = argparse.Namespace(
                source="hn",
                full=False,
                no_links=True,
                no_embed=True,
                notify=False,
            )
            with mock.patch("bm.hn.sync", return_value={"seen": 10, "new": 4, "updated": 0, "missing": 0}):
                rc = cli.cmd_sync(args, conn)
            self.assertEqual(rc, 0)
            self.assertEqual(db.get_setting(conn, "last_sync_new_hn"), "4")
            summary = json.loads(db.get_setting(conn, "last_sync_summary") or "{}")
            self.assertEqual(summary["hn_new"], 4)
            self.assertEqual(summary["failed"], [])
            conn.close()

    def test_help_command(self):
        state, sent, _ = self._make_state()
        bot.handle_update(
            state,
            {"update_id": 1, "message": {"chat": {"id": 123456}, "text": "/help"}},
        )
        self.assertEqual(len(sent), 1)
        self.assertIn("/sync", sent[0])
        self.assertIn("/status", sent[0])


if __name__ == "__main__":
    unittest.main()
