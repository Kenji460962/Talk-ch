import os
import sqlite3
import unittest
from html.parser import HTMLParser
from unittest.mock import patch

os.environ.setdefault("FLASK_SECRET_KEY", "test-only-wiki-badges-key-123456789012")

import wiki


class FakeRequest:
    def __init__(self, form):
        self.session = {"member_id": 1, "staff_role": None}
        self._form = form

    async def form(self):
        return self._form


class LinkAttributeParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.links.append(dict(attrs))


class WikiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, public_id TEXT, username TEXT)")
        self.db.execute("INSERT INTO users VALUES (1, 'member-public-id', 'Editor')")
        self.db.commit()

    def tearDown(self):
        self.db.close()

    async def db_query(self, sql, params=None):
        cursor = self.db.execute(sql, params or [])
        rows = [dict(row) for row in cursor.fetchall()] if cursor.description else []
        self.db.commit()
        return rows

    async def test_existing_revision_schema_migrates_without_guessing_authors(self):
        self.db.executescript("""
            CREATE TABLE wiki_pages (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL UNIQUE,
                deleted INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE wiki_revisions (id INTEGER PRIMARY KEY AUTOINCREMENT, page_id INTEGER NOT NULL,
                body TEXT NOT NULL, summary TEXT, username TEXT, created_at TEXT NOT NULL);
            INSERT INTO wiki_pages (title) VALUES ('Old page');
            INSERT INTO wiki_revisions (page_id, body, username, created_at)
                VALUES (1, 'legacy body', 'Editor', '2026-01-01');
        """)
        with patch.object(wiki, "_q", self.db_query):
            await wiki.ensure_tables()
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(wiki_revisions)")}
        self.assertTrue({"editor_public_id", "added_chars"}.issubset(columns))
        old = self.db.execute("SELECT editor_public_id, added_chars FROM wiki_revisions WHERE id = 1").fetchone()
        self.assertIsNone(old["editor_public_id"])
        self.assertEqual(old["added_chars"], 0)

    async def test_new_revisions_store_member_id_and_positive_length_growth(self):
        with patch.object(wiki, "_q", self.db_query), \
             patch.object(wiki, "_public_id", new=lambda request: _public_id()):
            await wiki.ensure_tables()
            await self.db_query(
                "INSERT INTO wiki_editors (public_id, status, updated_at) VALUES (?, 'approved', ?)",
                ["member-public-id", "2026-01-01"],
            )
            first = await wiki.edit_save(FakeRequest({"title": "Page", "body": "abcd", "base": "0"}))
            second = await wiki.edit_save(FakeRequest({"title": "Page", "body": "abcdefg", "base": "1"}))
        self.assertEqual(first.status_code, 303)
        self.assertEqual(second.status_code, 303)
        rows = self.db.execute(
            "SELECT editor_public_id, added_chars FROM wiki_revisions ORDER BY id"
        ).fetchall()
        self.assertEqual([(row["editor_public_id"], row["added_chars"]) for row in rows],
                         [("member-public-id", 4), ("member-public-id", 3)])

    async def test_badges_use_approved_state_and_thresholds(self):
        async def query(sql, params=None):
            if "SELECT status FROM wiki_editors" in sql:
                return [{"status": "approved"}]
            return [{"edit_count": 50, "added_chars": 2000}]

        with patch.object(wiki, "_q", query):
            result = await wiki.profile_badges("member-public-id")
        labels = [badge["label"] for badge in result["badges"]]
        self.assertEqual(labels, ["Wiki編集者", "Wiki編集 10回", "Wiki編集 50回",
                                  "Wiki加筆 500字", "Wiki加筆 2,000字"])

    def test_url_wiki_syntax_and_plain_urls_are_safe_clickable_links(self):
        rendered, _ = wiki.render(
            "[[https://example.com/a?x=1&y=2|公式ページ]] https://example.com/plain", set()
        )
        self.assertIn('href="https://example.com/a?x=1&amp;y=2"', str(rendered))
        self.assertIn(">公式ページ</a>", str(rendered))
        self.assertIn('href="https://example.com/plain"', str(rendered))

    def test_unsafe_scheme_is_not_rendered_as_external_link(self):
        rendered, _ = wiki.render("[[javascript:alert(1)|危険リンク]]", set())
        self.assertNotIn('href="javascript:', str(rendered))

    def test_external_url_quotes_cannot_inject_attributes(self):
        rendered, _ = wiki.render(
            '[[https://example.com/" onmouseover="alert(1)|リンク]]', set()
        )
        parser = LinkAttributeParser()
        parser.feed(str(rendered))
        self.assertEqual(len(parser.links), 1)
        self.assertEqual(set(parser.links[0]), {"href", "target", "rel"})


async def _public_id():
    return "member-public-id"


if __name__ == "__main__":
    unittest.main()
