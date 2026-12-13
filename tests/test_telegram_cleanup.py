from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import requests

import bot
from config import ConfigurationError, Settings
from models import Alert
from notifier import TELEGRAM_DONE_CALLBACK, Notifier
from state import AlertState


ALERT = Alert(
    title="Company ships a model",
    url="https://example.com/source",
    entity="Company",
    category="AI Release",
    urgency="CRITICAL",
    source="Official source",
    keys=("cleanup-test",),
)
NOW = 1_800_000_000.0


def ok(result=True):
    return Mock(status_code=200, json=lambda: {"ok": True, "result": result})


def sent(message_id):
    return ok({"message_id": message_id})


def tap(update_id, message_id, chat_id=123, data=TELEGRAM_DONE_CALLBACK):
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"q{update_id}", "from": {"id": chat_id}, "data": data,
            "message": {"message_id": message_id, "chat": {"id": chat_id}},
        },
    }


def method(call):
    return call.args[0].rsplit("/", 1)[-1]


class TelegramCleanupTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.settings = Settings(
            notification_channels=("telegram",),
            telegram_bot_token="123456:abcdefghijklmnopqrstuvwxyz",
            telegram_chat_id="123",
            telegram_allowed_chat_id="123",
            send_spacing_seconds=0,
            state_path=Path(directory.name) / "alerts.sqlite3",
        )
        self.notifier = Notifier(self.settings)

    def record(self, message_id, group, sent_at):
        with AlertState(self.settings.state_path) as state:
            state.record_telegram_message("123", message_id, group, sent_at)

    def pending(self):
        with AlertState(self.settings.state_path) as state:
            return [row[0] for row in state.telegram_messages_due("123", NOW + 10**9, 1000)]

    @patch("notifier.requests.post")
    def test_send_attaches_done_button_and_records_message_id(self, post):
        post.return_value = sent(41)
        self.notifier.send("telegram", ALERT)
        payload = post.call_args.kwargs["json"]
        button = payload["reply_markup"]["inline_keyboard"][0][0]
        self.assertIn("Done", button["text"])
        self.assertEqual(button["callback_data"], TELEGRAM_DONE_CALLBACK)
        self.assertEqual(self.pending(), [41])
        with closing(sqlite3.connect(self.settings.state_path)) as _conn, _conn as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM deliveries LIMIT 0").description)
            stored = db.execute("SELECT chat_hash FROM telegram_messages").fetchone()[0]
        self.assertNotIn("123", stored)

    @patch("notifier.requests.post")
    def test_multi_chunk_alert_is_recorded_and_deleted_together(self, post):
        post.side_effect = [sent(message_id) for message_id in range(50, 60)]
        self.notifier.send("telegram", replace(ALERT, title="A" * 9000))
        parts = post.call_count
        self.assertGreater(parts, 1)
        expected = list(range(50, 50 + parts))
        self.assertEqual(sorted(self.pending()), expected)
        post.reset_mock(side_effect=True)
        post.side_effect = [ok([tap(9, 51)])] + [ok() for _ in range(parts + 1)]
        with patch("notifier.time", return_value=NOW):
            summary = Notifier(replace(self.settings, telegram_delete_after_hours=0)).cleanup_telegram()
        deleted = [call.kwargs["json"]["message_id"] for call in post.call_args_list if method(call) == "deleteMessage"]
        self.assertEqual(sorted(deleted), expected)
        self.assertEqual(summary["deleted"], parts)
        self.assertEqual(self.pending(), [])
        self.assertEqual(method(post.call_args_list[-1]), "answerCallbackQuery")

    @patch("notifier.requests.post")
    def test_tap_from_other_chat_is_ignored_but_offset_persists(self, post):
        self.record(70, "alert:x", NOW)
        post.side_effect = [ok([tap(100, 70, chat_id=999), tap(101, 70, data="other")])]
        with patch("notifier.time", return_value=NOW):
            summary = self.notifier.cleanup_telegram()
        self.assertEqual([method(call) for call in post.call_args_list], ["getUpdates"])
        self.assertEqual(summary["ignored"], 2)
        self.assertEqual(self.pending(), [70])
        with AlertState(self.settings.state_path) as state:
            self.assertEqual(state.telegram_update_offset(), 102)
        post.reset_mock(side_effect=True)
        post.return_value = ok([])
        with patch("notifier.time", return_value=NOW):
            self.notifier.cleanup_telegram()
        request = post.call_args_list[0].kwargs["json"]
        self.assertEqual(request["offset"], 102)
        self.assertEqual(request["allowed_updates"], ["callback_query"])

    @patch("notifier.requests.post")
    def test_old_messages_are_deleted_and_missing_counts_as_done(self, post):
        self.record(1, "alert:a", NOW - 30 * 3600)   # due, deletable
        self.record(2, "alert:b", NOW - 25 * 3600)   # due, already gone
        self.record(3, "alert:c", NOW - 60 * 3600)   # past Telegram's 48 h window
        self.record(4, "alert:d", NOW - 2 * 3600)    # too new
        gone = Mock(status_code=400, json=lambda: {"ok": False, "description": "Bad Request: message to delete not found"})
        post.side_effect = [ok([]), ok(), gone]
        with patch("notifier.time", return_value=NOW):
            summary = self.notifier.cleanup_telegram()
        deleted = [call.kwargs["json"]["message_id"] for call in post.call_args_list if method(call) == "deleteMessage"]
        self.assertEqual(deleted, [1, 2])
        self.assertEqual((summary["deleted"], summary["expired"]), (2, 1))
        self.assertEqual(self.pending(), [4])

    @patch("notifier.requests.post")
    def test_zero_hours_disables_age_based_deletion(self, post):
        self.record(1, "alert:a", NOW - 30 * 3600)
        post.return_value = ok([])
        with patch("notifier.time", return_value=NOW):
            Notifier(replace(self.settings, telegram_delete_after_hours=0)).cleanup_telegram()
        self.assertEqual([method(call) for call in post.call_args_list], ["getUpdates"])
        self.assertEqual(self.pending(), [1])

    @patch("notifier.requests.post")
    def test_failures_never_raise_and_tap_is_retried(self, post):
        self.record(5, "alert:a", NOW)
        post.side_effect = [ok([tap(20, 5)]), requests.ConnectionError("private")]
        with patch("notifier.time", return_value=NOW):
            summary = self.notifier.cleanup_telegram()
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(self.pending(), [5])
        with AlertState(self.settings.state_path) as state:
            self.assertEqual(state.telegram_update_offset(), 0)
        post.side_effect = requests.ConnectionError("private")
        self.assertEqual(self.notifier.cleanup_telegram()["failed"], 0)
        post.side_effect = [Mock(status_code=409, json=lambda: {"ok": False}), Mock(status_code=500, json=lambda: {})]
        self.record(6, "alert:b", NOW - 30 * 3600)
        with patch("notifier.time", return_value=NOW):
            summary = self.notifier.cleanup_telegram()
        self.assertEqual(summary["failed"], 1)
        post.side_effect = RuntimeError("boom")
        self.assertIsNone(self.notifier.cleanup_telegram())

    @patch("notifier.requests.post")
    def test_per_run_delete_cap(self, post):
        for message_id in range(1, 80):
            self.record(message_id, f"alert:{message_id}", NOW - 30 * 3600)
        post.side_effect = [ok([])] + [ok()] * 100
        with patch("notifier.time", return_value=NOW):
            summary = self.notifier.cleanup_telegram()
        self.assertEqual(summary["deleted"], 60)
        self.assertEqual(len(self.pending()), 19)

    @patch("notifier.requests.post")
    def test_unconfigured_telegram_makes_no_requests(self, post):
        self.assertIsNone(Notifier(replace(self.settings, telegram_allowed_chat_id="124")).cleanup_telegram())
        post.assert_not_called()

    def test_delete_after_hours_setting_defaults_and_clamps(self):
        base = {"NOTIFICATION_CHANNELS": "ntfy", "NTFY_URL": "https://ntfy.example/topic"}
        for raw, expected in ((None, 24), ("0", 0), ("12", 12), ("72", 47)):
            env = dict(base) if raw is None else {**base, "TELEGRAM_DELETE_AFTER_HOURS": raw}
            with self.subTest(raw=raw), patch.dict("os.environ", env, clear=True), patch("config.load_dotenv"):
                self.assertEqual(Settings.from_env(mode="test").telegram_delete_after_hours, expected)
        with patch.dict("os.environ", {**base, "TELEGRAM_DELETE_AFTER_HOURS": "soon"}, clear=True), patch("config.load_dotenv"):
            with self.assertRaises(ConfigurationError):
                Settings.from_env(mode="test")

    @patch("notifier.requests.post")
    def test_dry_run_sends_nothing(self, post):
        with (
            patch.object(sys, "argv", ["bot.py", "--once", "--dry-run"]),
            patch("bot.Settings.from_env", return_value=self.settings),
            patch("bot.run_once", return_value=0) as run_once,
        ):
            self.assertEqual(bot.main(), 0)
        run_once.assert_called_once()
        post.assert_not_called()

    @patch("notifier.requests.post")
    def test_live_run_cleans_up_before_polling(self, post):
        post.return_value = ok([])
        with (
            patch.object(sys, "argv", ["bot.py", "--once"]),
            patch("bot.Settings.from_env", return_value=self.settings),
            patch("bot.run_once", return_value=0),
        ):
            self.assertEqual(bot.main(), 0)
        self.assertEqual([method(call) for call in post.call_args_list], ["getUpdates"])


if __name__ == "__main__":
    unittest.main()
