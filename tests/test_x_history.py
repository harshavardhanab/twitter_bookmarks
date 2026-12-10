import json
import sqlite3
import unittest
from urllib.parse import parse_qs, urlencode, urlsplit

from bm import db
from bm.x import XError, _first_timeline_url, parse_tweet, store


class HistoryTests(unittest.TestCase):
    def test_first_page_removes_only_cursor(self):
        variables = {"count": 20, "cursor": "next-page", "feature": True}
        query = urlencode({"variables": json.dumps(variables), "features": "kept"})
        result = _first_timeline_url("https://api.x.com/graphql/id/BookmarkTimeline?" + query)
        params = parse_qs(urlsplit(result).query)
        self.assertEqual(json.loads(params["variables"][0]), {"count": 20, "feature": True})
        self.assertEqual(params["features"], ["kept"])
        with self.assertRaises(XError):
            _first_timeline_url("https://api.x.com/graphql/id/BookmarkTimeline")

    def test_new_tweet_fields(self):
        tweet = {
            "rest_id": "123", "legacy": {},
            "details": {"created_at_ms": 1767225600000, "full_text": "See https://t.co/a"},
            "counts": {"favorite_count": 7},
            "url_entities": [{"url": "https://t.co/a", "expanded_url": "https://example.com/"}],
            "media_entities2": [{"type": "photo", "media_url_https": "https://img.example/a"}],
            "core": {"user_results": {"result": {"core": {"screen_name": "alice", "name": "Alice"}}}},
        }
        item = parse_tweet(tweet)
        self.assertEqual(item["created_at"], "2026-01-01T00:00:00Z")
        self.assertEqual(item["text"], "See https://example.com/")
        self.assertEqual(item["links"], ["https://example.com/"])
        self.assertEqual(item["meta"]["favorite"], 7)
        self.assertEqual(item["meta"]["media"][0]["url"], "https://img.example/a")

    def test_history_capture_preserves_existing_richer_data(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(db.SCHEMA)
        old = {"source": "x", "source_id": "123", "kind": "tweet", "text": "Longer text",
               "title": "An article", "meta": {"quoted": {"id": "456"}},
               "raw": {"legacy": {"full_text": "Longer text"}}}
        db.upsert_item(conn, old)
        incoming = {"source": "x", "source_id": "123", "kind": "tweet", "text": "Longer",
                    "meta": {"favorite": 7}, "raw": {"details": {}}}
        store(conn, [incoming])
        row = conn.execute("SELECT * FROM items WHERE source_id = '123'").fetchone()
        self.assertEqual(row["text"], "Longer text")
        self.assertEqual(row["title"], "An article")
        self.assertEqual(json.loads(row["meta"])["quoted"]["id"], "456")
        self.assertEqual(json.loads(row["meta"])["favorite"], 7)
        self.assertIn("legacy", json.loads(row["raw"]))
        conn.close()


if __name__ == "__main__":
    unittest.main()
