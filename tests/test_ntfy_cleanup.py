from contextlib import closing
from dataclasses import replace
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import requests

from config import Settings
from models import Alert
from notifier import Notifier, NTFY_SEQUENCE_ID
from state import AlertState


ALERT = Alert(
    title="Nvidia launches a new chip",
    url="https://example.com/source",
    entity="Nvidia",
    category="AI Release",
    urgency="CRITICAL",
    source="Official source",
    keys=("cleanup-test",),
)
TOPIC = "https://ntfy.example/topic"
HOUR = 3600


class NtfyAutoDeleteTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "alerts.sqlite3"
        self.settings = Settings(
            notification_channels=("ntfy",),
            send_spacing_seconds=0,
            state_path=self.path,
            ntfy_url=TOPIC,
        )

    def _seed(self, seq_id: str, sent_at: float, topic: str = TOPIC) -> None:
        with AlertState(self.path) as state:
            state.record_ntfy_sent(seq_id, topic, sent_at)

    def _deleted_at(self, seq_id: str):
        with closing(sqlite3.connect(self.path)) as _conn, _conn as db:
            return db.execute("SELECT deleted_at FROM ntfy_sent WHERE seq_id = ?", (seq_id,)).fetchone()[0]

    @patch("notifier.requests.post")
    def test_publish_carries_unique_sequence_id_done_action_and_is_recorded(self, post):
        post.return_value = Mock(status_code=200, json=lambda: {"event": "message", "id": "m1"})
        notifier = Notifier(self.settings)
        notifier.send("ntfy", ALERT)
        notifier.send("ntfy", ALERT)
        first, second = (call.kwargs["headers"] for call in post.call_args_list)
        self.assertRegex(first["X-Sequence-ID"], NTFY_SEQUENCE_ID)
        self.assertNotEqual(first["X-Sequence-ID"], second["X-Sequence-ID"])
        self.assertEqual(first["X-Click"], ALERT.url)
        self.assertEqual(
            first["X-Actions"],
            f"http, Done, {TOPIC}/{first['X-Sequence-ID']}, method=DELETE, clear=true",
        )
        self.assertLessEqual(len(first["X-Actions"].split(";")), 3)
        first["X-Actions"].encode("ascii")
        with closing(sqlite3.connect(self.path)) as _conn, _conn as db:
            rows = db.execute("SELECT seq_id, deleted_at FROM ntfy_sent ORDER BY sent_at").fetchall()
        self.assertEqual({row[0] for row in rows}, {first["X-Sequence-ID"], second["X-Sequence-ID"]})
        self.assertTrue(all(row[1] is None for row in rows))

    @patch("notifier.requests.post")
    def test_done_action_carries_token_for_protected_topic(self, post):
        post.return_value = Mock(status_code=200, json=lambda: {"event": "message", "id": "m1"})
        Notifier(replace(self.settings, ntfy_token="tk_secret123")).send("ntfy", ALERT)
        headers = post.call_args.kwargs["headers"]
        self.assertTrue(headers["X-Actions"].endswith(", headers.Authorization=Bearer tk_secret123"))
        self.assertEqual(headers["Authorization"], "Bearer tk_secret123")

    @patch("notifier.requests.post")
    def test_certain_publish_failure_forgets_the_sequence_id(self, post):
        post.return_value = Mock(status_code=400, json=lambda: {})
        with self.assertRaises(Exception):
            Notifier(self.settings).send("ntfy", ALERT)
        with closing(sqlite3.connect(self.path)) as _conn, _conn as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM ntfy_sent").fetchone()[0], 0)

    @patch("notifier.requests.delete")
    def test_cleanup_deletes_only_old_undeleted_rows_on_this_topic(self, delete):
        now = 1_000_000.0
        self._seed("aold1", now - 30 * HOUR)
        self._seed("aold2", now - 25 * HOUR)
        self._seed("afresh", now - 2 * HOUR)
        self._seed("aother", now - 40 * HOUR, topic="https://ntfy.example/other")
        self._seed("adone", now - 50 * HOUR)
        with AlertState(self.path) as state:
            state.mark_ntfy_deleted("adone", now - 10 * HOUR)
        delete.side_effect = [Mock(status_code=200), Mock(status_code=404)]
        with self.assertLogs(level="INFO") as logs:
            result = Notifier(self.settings).cleanup_ntfy(now=now)
        self.assertEqual(result, (2, 0, 2))
        urls = [call.args[0] for call in delete.call_args_list]
        self.assertEqual(urls, [f"{TOPIC}/aold1", f"{TOPIC}/aold2"])
        self.assertFalse(delete.call_args.kwargs["allow_redirects"])
        self.assertLessEqual(delete.call_args.kwargs["timeout"], 5)
        self.assertEqual(self._deleted_at("aold1"), now)
        self.assertEqual(self._deleted_at("aold2"), now)
        self.assertIsNone(self._deleted_at("afresh"))
        self.assertIsNone(self._deleted_at("aother"))
        self.assertIn("removed 2 old alert", " ".join(logs.output))
        # A second run has nothing left to do.
        delete.reset_mock()
        self.assertEqual(Notifier(self.settings).cleanup_ntfy(now=now), (0, 0, 0))
        delete.assert_not_called()

    @patch("notifier.requests.delete")
    def test_cleanup_respects_per_run_cap_and_disable_switch(self, delete):
        now = 2_000_000.0
        for index in range(5):
            self._seed(f"acap{index}", now - (48 - index) * HOUR)
        delete.return_value = Mock(status_code=200)
        capped = replace(self.settings, ntfy_delete_max_per_run=2)
        self.assertEqual(Notifier(capped).cleanup_ntfy(now=now), (2, 0, 2))
        self.assertEqual([c.args[0] for c in delete.call_args_list], [f"{TOPIC}/acap0", f"{TOPIC}/acap1"])
        delete.reset_mock()
        self.assertEqual(Notifier(replace(self.settings, ntfy_delete_after_hours=0)).cleanup_ntfy(now=now), (0, 0, 0))
        self.assertEqual(Notifier(replace(self.settings, notification_channels=("telegram",))).cleanup_ntfy(now=now),
                         (0, 0, 0))
        delete.assert_not_called()

    @patch("notifier.requests.delete")
    @patch("notifier.requests.post")
    def test_dry_run_sends_nothing_and_changes_nothing(self, post, delete):
        now = 3_000_000.0
        self._seed("adry", now - 30 * HOUR)
        with self.assertLogs(level="INFO"):
            self.assertEqual(Notifier(self.settings).cleanup_ntfy(dry_run=True, now=now), (0, 0, 1))
        delete.assert_not_called()
        post.assert_not_called()
        self.assertIsNone(self._deleted_at("adry"))

    def test_dry_run_without_state_file_creates_nothing(self):
        self.assertEqual(Notifier(self.settings).cleanup_ntfy(dry_run=True), (0, 0, 0))
        self.assertFalse(self.path.exists())

    @patch("notifier.requests.delete")
    def test_failures_never_raise_and_are_retried_next_run(self, delete):
        now = 4_000_000.0
        self._seed("afail1", now - 30 * HOUR)
        self._seed("afail2", now - 29 * HOUR)
        self._seed("afail3", now - 28 * HOUR)
        delete.side_effect = [
            requests.exceptions.ReadTimeout(),
            Mock(status_code=500),
            Mock(status_code=403),
        ]
        with self.assertLogs(level="INFO"):
            self.assertEqual(Notifier(self.settings).cleanup_ntfy(now=now), (0, 3, 3))
        for seq_id in ("afail1", "afail2", "afail3"):
            self.assertIsNone(self._deleted_at(seq_id))
        delete.side_effect = [Mock(status_code=429)]
        with self.assertLogs(level="INFO"):
            self.assertEqual(Notifier(self.settings).cleanup_ntfy(now=now), (0, 1, 3))
        self.assertEqual(delete.call_count, 4)

    @patch("notifier.AlertState", side_effect=sqlite3.OperationalError("locked"))
    def test_state_errors_never_raise(self, _state):
        with self.assertLogs(level="WARNING"):
            self.assertEqual(Notifier(self.settings).cleanup_ntfy(now=1.0), (0, 0, 0))

    def test_new_table_migrates_into_existing_database(self):
        with closing(sqlite3.connect(self.path)) as _conn, _conn as db:
            db.execute(
                "CREATE TABLE deliveries (channel TEXT NOT NULL, key_hash TEXT NOT NULL, claim_id TEXT NOT NULL,"
                " status TEXT NOT NULL, expires_at INTEGER NOT NULL, PRIMARY KEY (channel, key_hash))"
            )
            db.execute("INSERT INTO deliveries VALUES ('ntfy', 'h', 'c', 'sent', 9999999999)")
        self._seed("amigr", 10.0)
        with closing(sqlite3.connect(self.path)) as _conn, _conn as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM ntfy_sent").fetchone()[0], 1)

    def test_settings_read_new_variables(self):
        env = {"NOTIFICATION_CHANNELS": "ntfy", "NTFY_URL": TOPIC,
               "NTFY_DELETE_AFTER_HOURS": "6", "NTFY_DELETE_MAX_PER_RUN": "3"}
        with patch.dict(os.environ, env, clear=True), patch("config.load_dotenv"):
            settings = Settings.from_env(mode="test")
        self.assertEqual((settings.ntfy_delete_after_hours, settings.ntfy_delete_max_per_run), (6, 3))
        with patch.dict(os.environ, {"NOTIFICATION_CHANNELS": "ntfy", "NTFY_URL": TOPIC}, clear=True), \
                patch("config.load_dotenv"):
            settings = Settings.from_env(mode="test")
        self.assertEqual((settings.ntfy_delete_after_hours, settings.ntfy_delete_max_per_run), (24, 20))


class RunOnceNtfyCleanupTests(unittest.TestCase):
    """End to end: an alert delivered by run_once is removed from the phone by a later run_once."""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "alerts.sqlite3"
        self.settings = Settings(notification_channels=("ntfy",), send_spacing_seconds=0,
                                 state_path=self.path, ntfy_url=TOPIC)
        env = patch.dict(os.environ, {"EDITOR_ENABLED": "false"})
        env.start()
        self.addCleanup(env.stop)

    def run_at(self, when, records, *, dry_run=False):
        import bot
        with patch("bot.get_sources", return_value=[("test", lambda _now: list(records))]), \
                patch("bot._sources.fetch_article_summary", return_value=""), \
                patch("notifier.time", return_value=when.timestamp()):
            return bot.run_once(self.settings, now=when, dry_run=dry_run)

    @patch("notifier.requests.delete")
    @patch("notifier.requests.post")
    def test_alert_sent_by_run_once_is_deleted_after_the_window_by_a_later_run(self, post, delete):
        from datetime import datetime, timedelta, timezone
        from models import Candidate
        start = datetime(2026, 11, 24, 12, tzinfo=timezone.utc)
        story = Candidate("SEC files antitrust lawsuit against Nvidia", "https://example.com/antitrust",
                          "SEC", "regulator", start - timedelta(minutes=1), entity="Nvidia", verified=True)
        post.return_value = Mock(status_code=200, json=lambda: {"event": "message", "id": "m1"})
        delete.return_value = Mock(status_code=200)
        self.assertEqual(self.run_at(start, [story]), 0)
        self.assertEqual(post.call_count, 1)
        seq_id = post.call_args.kwargs["headers"]["X-Sequence-ID"]
        # Inside the 24 h window nothing is deleted, and nothing is sent twice.
        self.assertEqual(self.run_at(start + timedelta(hours=23), [story]), 0)
        delete.assert_not_called()
        self.assertEqual(post.call_count, 1)
        # A dry run past the window only counts.
        self.assertEqual(self.run_at(start + timedelta(hours=25), [], dry_run=True), 0)
        delete.assert_not_called()
        # The next real run removes it from the phone, once, even with no new headlines.
        self.assertEqual(self.run_at(start + timedelta(hours=25), []), 0)
        self.assertEqual([c.args[0] for c in delete.call_args_list], [f"{TOPIC}/{seq_id}"])
        self.assertEqual(self.run_at(start + timedelta(hours=26), []), 0)
        self.assertEqual(delete.call_count, 1)
        post.assert_called_once()

    @patch("notifier.requests.delete")
    @patch("notifier.requests.post")
    def test_cleanup_still_runs_when_no_source_could_be_read(self, post, delete):
        now = 5_000_000.0
        with AlertState(self.path) as state:
            state.record_ntfy_sent("aunread", TOPIC, now - 30 * HOUR)
        delete.return_value = Mock(status_code=200)
        import bot
        from datetime import datetime, timezone
        failing = [("broken", Mock(side_effect=RuntimeError("down")))]
        with patch("bot.get_sources", return_value=failing), patch("notifier.time", return_value=now):
            self.assertEqual(bot.run_once(self.settings, now=datetime.fromtimestamp(now, timezone.utc)), 1)
        self.assertEqual([c.args[0] for c in delete.call_args_list], [f"{TOPIC}/aunread"])
        post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
