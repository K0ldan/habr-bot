import datetime
import sqlite3
import unittest
from unittest.mock import Mock, patch

import main as bot


def response(status, description=""):
    result = Mock(ok=status == 200, status_code=status)
    result.json.return_value = {"ok": status == 200, "description": description}
    return result


class BotTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.multiple(
            bot, TURSO_DATABASE_URL=None, TURSO_AUTH_TOKEN=None,
            TELEGRAM_BOT_TOKEN="fake", TELEGRAM_CHAT_ID="one,two",
            HABR_RSS_FEEDS=[("test", "mock")],
        ))
        self.post = self.enterContext(patch.object(bot.requests, "post"))
        self.parse = self.enterContext(patch.object(bot.feedparser, "parse"))
        self.enterContext(patch.object(bot.time, "sleep"))
        self.enterContext(patch.object(bot, "extract_structured_data",
                                       return_value=bot.EnrichedArticle(summary="summary")))
        conn = sqlite3.connect(":memory:")
        with patch.object(sqlite3, "connect", return_value=conn):
            self.db = bot.Database()
        self.addCleanup(self.db.close)
        self.enterContext(patch.object(self.db, "close"))
        self.enterContext(patch.object(bot, "Database", return_value=self.db))

    def test_partial_delivery_retry(self):
        url = "https://habr.com/ru/articles/1/"
        article = bot.feedparser.FeedParserDict(link=url, title="Example")
        feed = bot.feedparser.FeedParserDict(entries=[article])
        self.parse.return_value = feed
        self.post.side_effect = [response(200), response(403), response(200)]
        with self.assertRaisesRegex(RuntimeError, "403"):
            bot.main()
        self.assertFalse(self.db.is_already_seen(url))
        feed.entries.append(bot.feedparser.FeedParserDict(
            link=url + "other", title="Newer", published_parsed=(2026, 12, 30)))
        bot.main()
        self.assertTrue(self.db.is_already_seen(url))
        self.assertEqual([c.kwargs["json"]["chat_id"] for c in self.post.call_args_list],
                         ["one", "two", "two"])

    def test_fallback_failure(self):
        self.post.side_effect = [response(400, "can't parse entities"), response(429)]
        with self.assertRaisesRegex(bot.TelegramError, "429"):
            bot.post_telegram("one", "<b>A &amp; B", {})
        payload = self.post.call_args.kwargs["json"]
        self.assertNotIn("parse_mode", payload)
        self.assertEqual(payload["text"], "A & B")

    def test_network_error(self):
        self.post.side_effect = bot.requests.Timeout("private-url")
        with self.assertRaises(bot.TelegramError) as error:
            bot.post_telegram("one", "test", {})
        self.assertNotIn("private-url", str(error.exception))

    def test_digest_window_and_retry(self):
        for i in range(55):
            self.db.save_article(f"https://habr.com/{i}", "Example", "Test")
        self.db.conn.execute("UPDATE articles SET created_at=datetime('now','-8 days') "
                             "WHERE url='https://habr.com/0'")
        self.assertEqual(len(self.db.get_recent_articles()), 54)
        sunday = datetime.datetime(2023, 1, 1, tzinfo=datetime.timezone.utc)
        self.post.side_effect = [response(403), response(200)]
        with patch.object(bot.datetime, "datetime") as clock:
            clock.now.return_value = sunday
            with self.assertRaises(bot.TelegramError):
                bot.send_sunday_digest(self.db, ["one"])
            self.assertFalse(self.db.is_digest_sent("2022-W52"))
            bot.send_sunday_digest(self.db, ["one"])
            self.assertTrue(self.db.is_digest_sent("2022-W52"))

    def test_rss_failure(self):
        self.parse.return_value = bot.feedparser.FeedParserDict(status=503, entries=[])
        with self.assertRaisesRegex(RuntimeError, "RSS"):
            bot.main()
        self.post.assert_not_called()

    def test_empty_recipients(self):
        with patch.object(bot, "TELEGRAM_CHAT_ID", " , "):
            with self.assertRaisesRegex(RuntimeError, "TELEGRAM_CHAT_ID"):
                bot.main()
