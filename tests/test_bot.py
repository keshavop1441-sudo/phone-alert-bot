from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
import re
import tempfile
from threading import Thread
import unittest
from unittest.mock import Mock, patch

from bot import check_telegram, deliver, find_chat_ids, reminder_alerts, run_once
from config import Settings
from models import Alert, Candidate, EarningsEvent
from notifier import DeliveryDeferred, DeliveryError
from state import AlertState


NOW = datetime(2026, 11, 24, 12, tzinfo=timezone.utc)
STORY = Candidate(
    title="Nvidia names Jane Smith as Chief Financial Officer",
    url="https://example.com/nvidia/new-cfo",
    source="Nvidia",
    kind="news",
    published_at=NOW - timedelta(minutes=5),
    entity="Nvidia",
    verified=True,
)
ALERT = Alert("Nvidia appoints CFO", STORY.url, "Nvidia", "GOVERNANCE", "HIGH", "Nvidia",
              ("url:cfo", "event:appointment"))


class BotTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "alerts.sqlite3"
        self.settings = Settings(state_path=self.path)
        self.notifier = Mock()
        self.notifier.channels.return_value = ("telegram",)

    def test_restart_deduplicates_transport_attempts(self):
        self.assertEqual(deliver([ALERT], self.settings, self.notifier, NOW, False), (1, 0))
        self.assertEqual(deliver([ALERT], self.settings, self.notifier, NOW, False), (0, 0))
        self.notifier.send.assert_called_once_with("telegram", ALERT)

    def test_local_limit_defers_delivery_without_failing_poll_or_consuming_alert(self):
        self.notifier.channels.return_value = ("whatsapp",)
        self.notifier.send.side_effect = DeliveryDeferred("rate cap", uncertain=False)
        with self.assertLogs("phone-alerts", level="INFO") as logs:
            self.assertEqual(deliver([ALERT], self.settings, self.notifier, NOW, False), (0, 0))
        self.assertIn("deferred", " ".join(logs.output))
        self.notifier.send.side_effect = None
        self.assertEqual(deliver([ALERT], self.settings, self.notifier, NOW, False), (1, 0))

    def test_uncertain_attempt_is_retained_and_certain_rejection_can_retry(self):
        self.notifier.channels.return_value = ("whatsapp",)
        self.notifier.send.side_effect = DeliveryError("rejected", uncertain=False)
        self.assertEqual(deliver([ALERT], self.settings, self.notifier, NOW, False), (0, 1))
        self.notifier.send.side_effect = DeliveryError("timeout", uncertain=True)
        self.assertEqual(deliver([ALERT], self.settings, self.notifier, NOW, False), (0, 1))
        self.notifier.send.side_effect = None
        self.assertEqual(deliver([ALERT], self.settings, self.notifier, NOW, False), (0, 0))
        self.assertEqual(self.notifier.send.call_count, 2)

    def test_telegram_network_failure_retries_next_cycle(self):
        self.notifier.send.side_effect = DeliveryError("network failure", uncertain=True)
        self.assertEqual(deliver([ALERT], self.settings, self.notifier, NOW, False), (0, 1))
        self.notifier.send.side_effect = None
        self.assertEqual(deliver([ALERT], self.settings, self.notifier, NOW, False), (1, 0))
        self.assertEqual(self.notifier.send.call_count, 2)

    def test_first_telegram_run_seeds_without_sending_and_sends_new_event(self):
        settings = replace(self.settings, notification_channels=("telegram",))
        fresh = replace(STORY, title="Nvidia names another chief executive officer",
                        url="https://example.com/new-ceo", published_at=NOW + timedelta(minutes=2))
        with patch("bot.get_sources", return_value=[("test", lambda _now: [STORY])]), patch("bot.Notifier") as cls:
            cls.return_value.channels.return_value = ("telegram",)
            self.assertEqual(run_once(settings, now=NOW), 0)
            cls.return_value.send.assert_not_called()
        with AlertState(self.path) as state:
            self.assertEqual(state.telegram_baseline(), NOW)
            self.assertGreater(state.db.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0], 0)
        with patch("bot.get_sources", return_value=[("test", lambda _now: [STORY, fresh])]), patch("bot.Notifier") as cls:
            cls.return_value.channels.return_value = ("telegram",)
            self.assertEqual(run_once(settings, now=NOW + timedelta(minutes=3)), 0)
            self.assertEqual(cls.return_value.send.call_count, 1)

    def test_first_run_never_creates_baseline_on_total_source_failure(self):
        def bad_source(_now):
            raise RuntimeError("offline")
        settings = replace(self.settings, notification_channels=("telegram",))
        with patch("bot.get_sources", return_value=[("bad", bad_source)]):
            self.assertEqual(run_once(settings, now=NOW), 1)
        self.assertFalse(self.path.exists())

    def test_claim_is_visible_to_another_connection_and_bounded_by_destination(self):
        with AlertState(self.path) as writer, AlertState(self.path) as reader:
            self.assertIsNotNone(writer.claim("telegram", ALERT.keys, NOW))
            self.assertIsNone(reader.claim("telegram", ("event:appointment", "url:rewrite"), NOW))
            self.assertIsNotNone(reader.claim("ntfy", ALERT.keys, NOW))
            future = NOW + timedelta(days=2)
            self.assertIsNone(reader.claim("telegram", ALERT.keys, future))
            self.assertIsNotNone(reader.claim("telegram", ("event:appointment", "url:new-event"), future))

    def test_earnings_exact_cutoffs_and_date_only(self):
        starts_at = NOW + timedelta(hours=24)
        event = EarningsEvent("NVDA", "Nvidia", starts_at.date(), "release", starts_at, STORY.url, "IR")
        date_only = EarningsEvent("AMD", "AMD", starts_at.date(), "amc", url=STORY.url)
        self.assertEqual(reminder_alerts([event, date_only], NOW - timedelta(seconds=1)), [])
        self.assertTrue(reminder_alerts([event, date_only], NOW)[0].keys[0].endswith(":24h"))
        self.assertEqual(reminder_alerts([event], NOW + timedelta(minutes=45)), [])
        self.assertTrue(reminder_alerts([event], starts_at - timedelta(hours=1))[0].keys[0].endswith(":1h"))
        self.assertEqual(reminder_alerts([event], starts_at), [])

    def test_release_time_takes_priority_over_call(self):
        starts_at = NOW + timedelta(hours=24)
        release = EarningsEvent("GOOGL", "Alphabet / Google", starts_at.date(), "release",
                                starts_at, STORY.url, "IR")
        call = EarningsEvent("GOOG", release.entity, starts_at.date(), "call",
                             starts_at + timedelta(minutes=15), release.url, "IR")
        reminders = reminder_alerts([call, release], NOW + timedelta(minutes=15))
        self.assertEqual(len(reminders), 1)
        self.assertIn("release", reminders[0].title)

    def test_failing_source_does_not_stop_fresh_news_dry_run(self):
        stale = Candidate(
            "Nvidia appoints another chief executive officer", "https://example.com/stale",
            STORY.source, "news", NOW - timedelta(days=2), entity="Nvidia", verified=True,
        )

        def broken(_now):
            raise RuntimeError("token must never appear in source error logs")

        feeds = [("broken feed", broken), ("working feed", lambda _now: [stale, STORY])]
        output = StringIO()
        with patch("bot.get_sources", return_value=feeds), redirect_stdout(output), self.assertLogs() as audit:
            self.assertEqual(run_once(self.settings, dry_run=True, now=NOW), 0)
        self.assertIn(STORY.title, output.getvalue())
        self.assertNotIn(stale.title, output.getvalue())
        self.assertNotIn("token must never", " ".join(audit.output))
        self.assertFalse(self.path.exists())

    @patch("notifier.requests.get")
    @patch("notifier.requests.post")
    def test_whatsapp_rejection_and_retry_are_independent_of_telegram_history(self, post, get):
        settings = replace(
            self.settings,
            notification_channels=("telegram", "whatsapp"),
            telegram_bot_token="123456:abcdefghijklmnopqrstuvwxyz",
            telegram_chat_id="123",
            telegram_allowed_chat_id="123",
            whatsapp_access_token="fake-meta",
            whatsapp_phone_number_id="120000000001",
            whatsapp_test_waba_id="120000000002",
            whatsapp_to="+12025550123",
            whatsapp_allowed_to="+12025550123",
        )
        get.side_effect = [
            Mock(status_code=200, json=lambda: {"data": [{"id": "120000000001"}]}),
            Mock(status_code=200, json=lambda: {"data": []}),
        ] * 2
        post.side_effect = [
            Mock(status_code=200, json=lambda: {"ok": True, "result": {"message_id": 17}}),
            Mock(status_code=400, json=lambda: {"error": {"code": 131047}}),
            Mock(status_code=200, json=lambda: {"messages": [{"id": "wamid.test"}]}),
        ]
        with (
            patch("bot.get_sources", return_value=[("test", lambda _now: [STORY])]),
            patch("notifier.time", side_effect=[NOW.timestamp(), NOW.timestamp(), NOW.timestamp() + 60]),
            self.assertLogs(),
        ):
            self.assertEqual(run_once(settings, now=NOW), 1)
            self.assertEqual(run_once(settings, now=NOW), 0)
            self.assertEqual(run_once(settings, now=NOW), 0)
        urls = [call.args[0] for call in post.call_args_list]
        self.assertEqual(len(urls), 3)
        self.assertTrue(urls[0].endswith("/sendMessage"))
        self.assertEqual(urls[1:], ["https://graph.facebook.com/v27.0/120000000001/messages"] * 2)

    def test_run_uses_real_http_and_sends_one_push_to_local_sink(self):
        received = []

        class Sink(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8")
                received.append((
                    self.path,
                    self.headers["X-Priority"],
                    self.headers["X-Title"],
                    self.headers["X-Click"],
                    body,
                ))
                payload = b'{"event":"message","id":"local-test"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_):
                pass

        candidate = Candidate(
            "SEC files antitrust lawsuit against Nvidia", "https://example.com/antitrust",
            "SEC", "regulator", NOW - timedelta(minutes=1), entity="Nvidia", verified=True,
        )
        with ThreadingHTTPServer(("127.0.0.1", 0), Sink) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                settings = Settings(notification_channels=("ntfy",),
                                    ntfy_url=f"http://127.0.0.1:{server.server_port}/alerts",
                                    state_path=self.path)
                with patch("bot.get_sources", return_value=[("test", lambda _now: [candidate])]):
                    self.assertEqual(run_once(settings, now=NOW), 0)
                    self.assertEqual(run_once(settings, now=NOW), 0)
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(len(received), 1)
        path, priority, raw_title, click, body = received[0]
        self.assertEqual((path, priority, click), ("/alerts", "5", candidate.url))
        title = str(make_header(decode_header(raw_title)))
        self.assertTrue(title.startswith("Nvidia · "))
        self.assertEqual(body, candidate.title)
        self.assertNotIn("Source:", body)
        self.assertNotIn("2026-11-24", body)
        self.assertNotIn("http", body)

    def test_per_run_commentator_cap_limits_macro_and_prioritizes_critical(self):
        burry_high_1 = Alert(
            "Michael Burry flags semiconductor valuation risks",
            "https://example.com/burry-1",
            "Michael Burry",
            "MARKET CALL",
            "HIGH",
            "News",
            ("url:burry-1",),
        )
        burry_critical = Alert(
            "Scion Asset Management 13F discloses new short position",
            "https://example.com/burry-2",
            "Michael Burry",
            "SEC FILING",
            "CRITICAL",
            "SEC",
            ("url:burry-2",),
        )
        burry_high_2 = Alert(
            "Michael Burry warns of credit slowdown",
            "https://example.com/burry-3",
            "Michael Burry",
            "MARKET CALL",
            "HIGH",
            "News",
            ("url:burry-3",),
        )
        self.notifier.channels.return_value = ("ntfy",)
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(
                deliver([burry_high_1, burry_critical, burry_high_2], self.settings, self.notifier, NOW, True),
                (0, 0),
            )
        lines = output.getvalue().strip().splitlines()
        self.assertEqual(lines, [f"Michael Burry · SEC FILING | {burry_critical.title}"])

        self.assertEqual(
            deliver([burry_high_1, burry_critical, burry_high_2], self.settings, self.notifier, NOW, False),
            (1, 0),
        )
        self.notifier.send.assert_called_once_with("ntfy", burry_critical)

    def test_company_alerts_prioritized_over_commentators_and_capped_at_two(self):
        cramer = Alert(
            "Jim Cramer warns on chip multiples",
            "https://example.com/cramer-1",
            "Jim Cramer",
            "MARKET CALL",
            "HIGH",
            "News",
            ("url:cramer-1",),
        )
        nvda_1 = Alert(
            "Nvidia unveils Rubin Ultra GPU architecture",
            "https://example.com/nvda-1",
            "Nvidia",
            "PRODUCT / CHIP",
            "HIGH",
            "Nvidia",
            ("url:nvda-1",),
        )
        nvda_2 = Alert(
            "Nvidia signs $5B sovereign AI cloud contract",
            "https://example.com/nvda-2",
            "Nvidia",
            "DEAL / M&A",
            "HIGH",
            "Reuters",
            ("url:nvda-2",),
        )
        nvda_3 = Alert(
            "Nvidia expands HBM4 supplier qualification",
            "https://example.com/nvda-3",
            "Nvidia",
            "PRODUCT / CHIP",
            "HIGH",
            "Reuters",
            ("url:nvda-3",),
        )
        msft = Alert(
            "Microsoft launches Azure Maia 300 accelerator",
            "https://example.com/msft-1",
            "Microsoft",
            "PRODUCT / CHIP",
            "HIGH",
            "Microsoft",
            ("url:msft-1",),
        )
        self.notifier.channels.return_value = ("ntfy",)
        delivered, errors = deliver(
            [cramer, nvda_1, nvda_2, nvda_3, msft], self.settings, self.notifier, NOW, False
        )
        self.assertEqual((delivered, errors), (4, 0))
        sent = [call.args[1] for call in self.notifier.send.call_args_list]
        self.assertEqual(sent, [nvda_1, nvda_2, msft, cramer])

    def test_per_alert_delivery_error_does_not_disable_channel(self):
        second = Alert("Nvidia appoints CEO", "https://example.com/nvidia/new-ceo", "Nvidia",
                       "GOVERNANCE", "HIGH", "Nvidia", ("url:ceo",))
        self.notifier.channels.return_value = ("ntfy",)
        self.notifier.send.side_effect = [
            DeliveryError("bad header", uncertain=False, per_alert=True),
            None,
        ]
        with self.assertLogs("phone-alerts", level="ERROR"):
            self.assertEqual(deliver([ALERT, second], self.settings, self.notifier, NOW, False), (1, 1))
        self.assertEqual(self.notifier.send.call_count, 2)

    def test_seed_telegram_respects_allowed_entities(self):
        from filters import classify

        settings = replace(self.settings, notification_channels=("telegram",), enabled_entities=("Nvidia",))
        outside = Candidate(
            "Broadcom declares a $1 quarterly dividend", "https://example.com/avgo",
            "Reuters", "news", NOW - timedelta(minutes=1), entity="Broadcom", verified=True,
        )
        story_alert = classify(STORY, allowed_entities=("Nvidia",))
        outside_alert = classify(outside)
        self.assertIsNotNone(story_alert)
        self.assertIsNotNone(outside_alert)
        with patch("bot.get_sources", return_value=[("test", lambda _now: [STORY, outside])]), patch("bot.Notifier") as cls:
            cls.return_value.channels.return_value = ("telegram",)
            self.assertEqual(run_once(settings, now=NOW), 0)
            cls.return_value.send.assert_not_called()
        with AlertState(self.path) as state:
            self.assertTrue(state.seen("telegram", story_alert.keys, NOW))
            self.assertFalse(state.seen("telegram", outside_alert.keys, NOW))

    def test_state_uses_delete_journal_mode(self):
        with AlertState(self.path) as state:
            mode = state.db.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(mode.lower(), "delete")

    def test_run_once_excludes_companies_outside_enabled_entities(self):
        starts_at = NOW + timedelta(hours=24)
        outside_news = Candidate(
            "Broadcom declares a $1 quarterly dividend", "https://example.com/avgo",
            "Reuters", "news", NOW - timedelta(minutes=1), entity="Broadcom", verified=True,
        )
        outside_event = EarningsEvent("TSM", "TSMC", starts_at.date(), "release", starts_at, STORY.url, "IR")
        self.assertEqual(reminder_alerts([outside_event], NOW, allowed_entities=self.settings.enabled_entities), [])
        with patch("bot.get_sources", return_value=[("test", lambda _now: [outside_news, outside_event])]):
            with patch("bot.Notifier") as cls:
                self.assertEqual(run_once(self.settings, now=NOW), 0)
                cls.return_value.send.assert_not_called()

    def test_alerts_workflow_schedule_does_not_require_event_repository(self):
        workflow_path = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "alerts.yml"
        text = workflow_path.read_text(encoding="utf-8")

        self.assertIn("cron: '7,27,47 12-23 * * *'", text)
        self.assertIn("cron: '17 0-11 * * *'", text)

        def job_if_expr(job_name: str) -> str:
            match = re.search(
                rf"(?m)^  {re.escape(job_name)}:\n    if: >-\n((?:      .+\n)+)",
                text,
            )
            self.assertIsNotNone(match, f"Missing if: block for job {job_name}")
            return " ".join(line.strip() for line in match.group(1).splitlines())

        class SafeNull:
            def __getattr__(self, _name):
                return self

            def __bool__(self):
                return False

            def __eq__(self, other):
                return other is None or isinstance(other, SafeNull)

        def eval_gha_if(
            expr: str,
            *,
            event_name: str,
            dry_run: bool,
            repo_private: bool | None,
            ref_name: str,
            default_branch: str | None,
            hosted_enabled: str,
            schedule_enabled: str,
        ) -> bool:
            py_expr = expr.replace("&&", " and ").replace("||", " or ")
            py_expr = re.sub(r"!(?!=)", " not ", py_expr)
            repo = (
                SafeNull()
                if repo_private is None
                else type("Repo", (), {"private": repo_private, "default_branch": default_branch})()
            )
            env = {
                "github": type(
                    "GitHub",
                    (),
                    {
                        "event_name": event_name,
                        "ref_name": ref_name,
                        "event": type("Event", (), {"repository": repo})(),
                    },
                )(),
                "inputs": type("Inputs", (), {"dry_run": dry_run})(),
                "vars": type(
                    "Vars",
                    (),
                    {
                        "HOSTED_POLL_ENABLED": hosted_enabled,
                        "ALERTS_SCHEDULE_ENABLED": schedule_enabled,
                    },
                )(),
            }
            return bool(eval(py_expr, {"__builtins__": {}}, env))

        hosted_if = job_if_expr("hosted_poll")
        poll_if = job_if_expr("poll")

        # On schedule events, github.event.repository is null; both jobs must still run when enabled.
        self.assertTrue(
            eval_gha_if(
                hosted_if,
                event_name="schedule",
                dry_run=False,
                repo_private=None,
                ref_name="main",
                default_branch=None,
                hosted_enabled="true",
                schedule_enabled="",
            )
        )
        self.assertFalse(
            eval_gha_if(
                hosted_if,
                event_name="schedule",
                dry_run=False,
                repo_private=None,
                ref_name="main",
                default_branch=None,
                hosted_enabled="false",
                schedule_enabled="",
            )
        )
        self.assertTrue(
            eval_gha_if(
                poll_if,
                event_name="schedule",
                dry_run=False,
                repo_private=None,
                ref_name="main",
                default_branch=None,
                hosted_enabled="",
                schedule_enabled="true",
            )
        )
        self.assertFalse(
            eval_gha_if(
                poll_if,
                event_name="schedule",
                dry_run=False,
                repo_private=None,
                ref_name="main",
                default_branch=None,
                hosted_enabled="",
                schedule_enabled="false",
            )
        )

        # On workflow_dispatch, private repo and default branch checks remain enforced.
        self.assertTrue(
            eval_gha_if(
                hosted_if,
                event_name="workflow_dispatch",
                dry_run=False,
                repo_private=True,
                ref_name="main",
                default_branch="main",
                hosted_enabled="true",
                schedule_enabled="",
            )
        )
        self.assertFalse(
            eval_gha_if(
                hosted_if,
                event_name="workflow_dispatch",
                dry_run=False,
                repo_private=False,
                ref_name="main",
                default_branch="main",
                hosted_enabled="true",
                schedule_enabled="",
            )
        )
        self.assertFalse(
            eval_gha_if(
                hosted_if,
                event_name="workflow_dispatch",
                dry_run=False,
                repo_private=True,
                ref_name="feature",
                default_branch="main",
                hosted_enabled="true",
                schedule_enabled="",
            )
        )
        self.assertFalse(
            eval_gha_if(
                hosted_if,
                event_name="workflow_dispatch",
                dry_run=True,
                repo_private=True,
                ref_name="main",
                default_branch="main",
                hosted_enabled="true",
                schedule_enabled="",
            )
        )
        self.assertTrue(
            eval_gha_if(
                poll_if,
                event_name="workflow_dispatch",
                dry_run=False,
                repo_private=True,
                ref_name="main",
                default_branch="main",
                hosted_enabled="",
                schedule_enabled="true",
            )
        )
        self.assertFalse(
            eval_gha_if(
                poll_if,
                event_name="workflow_dispatch",
                dry_run=False,
                repo_private=False,
                ref_name="main",
                default_branch="main",
                hosted_enabled="",
                schedule_enabled="true",
            )
        )
