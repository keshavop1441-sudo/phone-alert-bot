from datetime import date, timedelta
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from config import Settings, _safe_service_url
from state import AlertState, _iso_day


class NtfySentPruneTests(unittest.TestCase):
    def test_rows_whose_delete_never_succeeds_are_dropped_after_two_weeks(self):
        with TemporaryDirectory() as folder, AlertState(Path(folder) / "s.sqlite3") as state:
            topic = "https://ntfy.sh/topic"
            state.record_ntfy_sent("old0123456789", topic, 1000.0)
            state.record_ntfy_sent("new0123456789", topic, 1000.0 + 15 * 86400)
            due = state.ntfy_due_for_delete(topic, 1000.0 + 16 * 86400, 10)
            self.assertEqual(due, ["new0123456789"])

    def test_marking_a_delete_also_drops_stale_undeleted_rows(self):
        with TemporaryDirectory() as folder, AlertState(Path(folder) / "s.sqlite3") as state:
            topic = "https://ntfy.sh/topic"
            state.record_ntfy_sent("old0123456789", topic, 1000.0)
            state.record_ntfy_sent("mid0123456789", topic, 1000.0 + 14 * 86400)
            state.mark_ntfy_deleted("mid0123456789", 1000.0 + 15 * 86400)
            (count,) = state.db.execute("SELECT COUNT(*) FROM ntfy_sent").fetchone()
            self.assertEqual(count, 1)


class MemoryQuotePruneTests(unittest.TestCase):
    def test_old_quotes_are_pruned_and_recent_ones_kept(self):
        today = date.today()
        old = (today - timedelta(days=400)).isoformat()
        recent = (today - timedelta(days=10)).isoformat()
        with TemporaryDirectory() as folder, AlertState(Path(folder) / "s.sqlite3") as state:
            state.remember_memory_quote("DDR5", old, "1.0")
            state.remember_memory_quote("DDR5", recent, "2.0")
            state.remember_memory_quote("DDR5", today.isoformat(), "3.0")
            rows = state.db.execute("SELECT as_of FROM memory_quotes ORDER BY as_of").fetchall()
            self.assertEqual([row[0] for row in rows], [recent, today.isoformat()])

    def test_impossible_dates_are_ignored_instead_of_crashing(self):
        self.assertFalse(_iso_day("2026-13-45"))
        with TemporaryDirectory() as folder, AlertState(Path(folder) / "s.sqlite3") as state:
            state.remember_memory_quote("DDR5", "2026-02-30", "1.0")
            self.assertIsNone(state.memory_quote_before("DDR5", "2026-02-30", 6))


class SettingsSecretReprTests(unittest.TestCase):
    def test_api_keys_and_contact_details_stay_out_of_repr(self):
        settings = Settings(
            finnhub_api_key="fh_secret", x_bearer_token="x_secret", llm_api_key="llm_secret",
            llm_api_url="https://llm.example/v1?key=url_secret", sec_user_agent="Name owner@example.com",
            bridges=[{"platform": "x", "account": "openai", "url": "https://bridge.example/?t=bridge_secret"}],
        )
        text = repr(settings)
        for secret in ("fh_secret", "x_secret", "llm_secret", "url_secret", "owner@example.com", "bridge_secret"):
            self.assertNotIn(secret, text)

    def test_malformed_port_is_rejected(self):
        self.assertFalse(_safe_service_url("https://ntfy.sh:abc/topic"))
        self.assertTrue(_safe_service_url("https://ntfy.sh:443/topic?auth=abc"))
        with patch("config.load_dotenv"), patch.dict(
            os.environ, {"NOTIFICATION_CHANNELS": "ntfy", "NTFY_URL": "https://ntfy.sh:abc/topic"}, clear=True,
        ):
            with self.assertRaises(Exception):
                Settings.from_env(mode="test")


if __name__ == "__main__":
    unittest.main()
