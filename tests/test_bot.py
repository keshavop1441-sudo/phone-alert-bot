from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
import os
import re
import sqlite3
import tempfile
from threading import Thread
import unittest
from unittest.mock import Mock, patch

# These tests cover the original rule pipeline; the news editor has its own tests.
os.environ["EDITOR_ENABLED"] = "false"

from bot import (
    DeliveryCounts,
    _candidate_alerts,
    _clean_detail_text,
    _fuse_sibling_summaries,
    _hourly_delivery_key,
    _publisher_tier,
    _story_tokens,
    check_telegram,
    collect,
    deliver,
    find_chat_ids,
    hourly_slot_allowance,
    reminder_alerts,
    run_once,
)
from config import Settings
from filters import classify
from models import Alert, Candidate, EarningsEvent
from notifier import DeliveryDeferred, DeliveryError, Notifier, _ntfy_body
from state import AlertState, tokens_similar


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
        article_patcher = patch("bot._sources.fetch_article_summary", return_value="")
        article_patcher.start()
        self.addCleanup(article_patcher.stop)
        gloss_patcher = patch("bot._sources.fetch_entity_gloss", return_value="", create=True)
        gloss_patcher.start()
        self.addCleanup(gloss_patcher.stop)

    def test_major_lookback_recovers_late_official_events_and_policy_without_old_commentary(self):
        published = NOW - timedelta(hours=9)
        release = Candidate(
            "Fed holds at 3.75%–4.00% (0 bp change)", "https://www.federalreserve.gov/decision",
            "Fed", "macro", published, entity="Fed Rate", external_id="fomc:2026-11-24", verified=True,
        )
        policy = Candidate(
            "New York launches statewide moratorium on new hyperscale data centers",
            "https://reuters.example/policy", "Reuters", "news", published,
        )
        market_call = Candidate(
            "Jim Cramer says buy Nvidia on a pullback",
            "https://reuters.example/call", "Reuters", "news", published,
        )
        filing = Candidate(
            "Nvidia Flags Taiwan Chip Shipments in US Compliance Review",
            "https://bloomberg.example/taiwan-review", "Bloomberg", "news", published,
        )
        expired = replace(release, published_at=NOW - timedelta(hours=25), external_id="fomc:2026-11-23")
        rumor = replace(policy, title="New York considers data center moratorium", url="https://reuters.example/rumor")
        alerts = _candidate_alerts([market_call, policy, expired, release, rumor, filing], self.settings, NOW)
        self.assertEqual([alert.category for alert in alerts], ["FED RATE", "REGULATORY", "AI POLICY"])

    def test_poll_summary_distinguishes_accepted_and_duplicate_alerts(self):
        summary = self.path.parent / "summary.md"
        settings = replace(self.settings, notification_channels=("ntfy",))
        self.notifier.channels.return_value = ("ntfy",)
        with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}):
            with patch("bot.get_sources", return_value=[("test", lambda _now: [STORY])]):
                with patch("bot.Notifier", return_value=self.notifier):
                    self.assertEqual(run_once(settings, now=NOW), 0)
                    self.assertEqual(run_once(settings, now=NOW + timedelta(minutes=20)), 0)
        report = summary.read_text(encoding="utf-8")
        self.assertIn("Provider accepted: 1", report)
        self.assertIn("Duplicate alerts: 1", report)
        self.assertNotIn(STORY.url, report)
        self.assertNotIn(STORY.title, report)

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
        self.assertTrue(reminder_alerts([event], NOW + timedelta(minutes=45))[0].keys[0].endswith(":24h"))
        self.assertEqual(reminder_alerts([event], NOW + timedelta(minutes=75)), [])
        self.assertTrue(reminder_alerts([event], starts_at - timedelta(hours=1))[0].keys[0].endswith(":1h"))
        self.assertEqual(reminder_alerts([event], starts_at - timedelta(minutes=15)), [])
        self.assertEqual(reminder_alerts([event], starts_at), [])

    def test_hourly_polls_reach_every_earnings_reminder_window(self):
        # Live polls run near :11 each hour and can start several minutes late.
        base = datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc)
        for start_minute in range(0, 60, 5):
            starts_at = base + timedelta(days=2, hours=21, minutes=start_minute)
            event = EarningsEvent("NVDA", "Nvidia", starts_at.date(), "release", starts_at, STORY.url, "IR")
            for lag in (0, 7, 14):
                polls = [base + timedelta(hours=hour, minutes=11 + lag) for hour in range(80)]
                keys = {alert.keys[0].rsplit(":", 1)[1] for poll in polls for alert in reminder_alerts([event], poll)}
                self.assertEqual(keys, {"24h", "1h"}, (start_minute, lag))

    def test_earnings_reminder_shows_india_time_and_real_lead(self):
        starts_at = datetime(2026, 12, 16, 16, 30, tzinfo=timezone(timedelta(hours=-5)))
        event = EarningsEvent("MU", "Micron", starts_at.date(), "release", starts_at, STORY.url, "IR")
        [early] = reminder_alerts([event], starts_at - timedelta(hours=24))
        self.assertIn("in about 24h · Thu 17 Dec 03:00 IST", early.title)
        [late] = reminder_alerts([event], starts_at - timedelta(minutes=20))
        self.assertIn("in 20 min · Thu 17 Dec 03:00 IST", late.title)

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
        self.assertEqual(
            lines,
            [
                "Michael Burry · SEC FILING | "
                "Scion Asset Management quarterly portfolio filing (13F) discloses new short position"
            ],
        )

        self.assertEqual(
            deliver([burry_high_1, burry_critical, burry_high_2], self.settings, self.notifier, NOW, False),
            (1, 0),
        )
        self.notifier.send.assert_called_once_with("ntfy", burry_critical)

    def test_access_changes_get_a_slot_among_same_urgency_company_news(self):
        launch = Alert(
            "OpenAI launches a new model", "https://example.com/model", "OpenAI",
            "AI RELEASE", "HIGH", "OpenAI", ("url:model",),
        )
        research = replace(launch, title="OpenAI publishes new benchmarks", keys=("url:benchmarks",))
        access = replace(
            launch, title="Codex GPT-6.2 reaches usage limits faster",
            category="AI ACCESS", keys=("url:codex-usage",),
        )
        self.assertEqual(deliver([launch, research, access], self.settings, self.notifier, NOW, False), (1, 0))
        self.assertEqual(self.notifier.send.call_args.args[1], access)
        self.assertEqual(
            deliver([launch, research], self.settings, self.notifier, NOW + timedelta(hours=1), False),
            (1, 0),
        )
        self.assertEqual(self.notifier.send.call_args.args[1], launch)

    def test_distinct_identified_usage_changes_survive_similar_wording(self):
        access = Alert(
            "GPT-6.2 Codex usage limits reached 40% faster for Astra",
            "https://example.com/usage-1", "OpenAI", "AI ACCESS",
            "HIGH", "OpenAI", ("url:1", "event:astra-40"),
        )
        duplicate = replace(access, title="Codex users hit Astra limits sooner", keys=("url:2", "event:astra-40"))
        different = replace(
            access, title="GPT-6.2 Codex usage limits reached 30% faster for Astra",
            keys=("url:3", "event:astra-30"),
        )
        self.assertTrue(tokens_similar(_story_tokens(access.entity, access.title), _story_tokens(different.entity, different.title)))
        self.assertEqual(deliver([access, duplicate], self.settings, self.notifier, NOW, False), (1, 0))
        later = NOW + timedelta(hours=1)
        self.assertEqual(deliver([duplicate, different], self.settings, self.notifier, later, False), (1, 0))
        self.assertEqual([call.args[1] for call in self.notifier.send.call_args_list], [access, different])

    def test_dry_run_honors_destination_urgency_without_writing_state(self):
        settings = replace(self.settings, notification_channels=("ntfy",), ntfy_min_urgency="critical")
        output = StringIO()
        with redirect_stdout(output):
            deliver([ALERT, replace(ALERT, urgency="CRITICAL")], settings, Notifier(settings), NOW, True)
        self.assertEqual(output.getvalue().splitlines(), [f"Nvidia · GOVERNANCE | {ALERT.title}"])
        self.assertFalse(self.path.exists())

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
        with patch("bot.MAX_NEWS_PER_POLL", 3):
            delivered, errors = deliver(
                [cramer, nvda_1, nvda_2, nvda_3, msft], self.settings, self.notifier, NOW, False
            )
        self.assertEqual((delivered, errors), (3, 0))
        sent = [call.args[1] for call in self.notifier.send.call_args_list]
        self.assertEqual(sent, [nvda_2, nvda_1, msft])

    def test_slightly_future_headline_still_counts_as_this_hours_news(self):
        older = replace(ALERT, published_at=NOW - timedelta(hours=6))
        skewed = replace(ALERT, published_at=NOW + timedelta(minutes=2))
        self.assertEqual(_hourly_delivery_key(skewed, NOW)[0], 0)
        self.assertLess(_hourly_delivery_key(skewed, NOW), _hourly_delivery_key(older, NOW))
        self.assertEqual(_hourly_delivery_key(replace(ALERT, published_at=NOW + timedelta(minutes=10)), NOW)[0], 1)

    def test_one_send_per_hourly_slot_reaches_twelve_and_does_not_burst(self):
        news = [
            replace(
                ALERT, entity=f"Company {index}", category="MAJOR NEWS",
                title=f"Company {index} signs a $2 billion supply deal",
                keys=(f"url:news:{index}",),
                published_at=NOW - timedelta(minutes=index + 1),
            )
            for index in range(12)
        ]
        self.notifier.channels.return_value = ("ntfy",)
        self.assertEqual(hourly_slot_allowance(0, None, NOW), 1)
        self.assertEqual(hourly_slot_allowance(12, None, NOW), 0)
        self.assertEqual(hourly_slot_allowance(3, NOW, NOW + timedelta(minutes=30)), 0)
        self.assertEqual(hourly_slot_allowance(3, NOW, NOW + timedelta(hours=3)), 1)
        # One poll holds the other eleven. It does not dump the day.
        self.assertEqual(deliver(news, self.settings, self.notifier, NOW, False), (1, 0))
        same_hour = DeliveryCounts()
        self.assertEqual(
            deliver(news, self.settings, self.notifier, NOW + timedelta(minutes=30), False, counts=same_hour),
            (0, 0),
        )
        self.assertGreaterEqual(same_hour.capped, 1)
        for hour in range(1, 12):
            delivered, errors = deliver(
                news, self.settings, self.notifier, NOW + timedelta(hours=hour), False,
            )
            self.assertEqual((delivered, errors), (1, 0))
        self.assertEqual(self.notifier.send.call_count, 12)
        sent_entities = {call.args[1].entity for call in self.notifier.send.call_args_list}
        self.assertEqual(len(sent_entities), 12)
        counts = DeliveryCounts()
        extra = replace(
            ALERT, entity="Company 12", category="MAJOR NEWS",
            title="Company 12 opens a $3 billion plant", keys=("url:news:12",),
        )
        fed = replace(
            ALERT, urgency="CRITICAL", category="FED RATE", entity="Fed Rate",
            title="Fed holds at 3.75%", keys=("url:fed",),
        )
        reminder = replace(ALERT, category="EARNINGS REMINDER", entity="Nvidia", keys=("reminder:nvda",))
        self.assertEqual(
            deliver(
                [extra, fed, reminder], self.settings, self.notifier,
                NOW + timedelta(hours=12), False, counts=counts,
            ),
            (2, 0),
        )
        self.assertEqual(counts.daily_capped, 1)
        self.assertEqual(
            [call.args[1].category for call in self.notifier.send.call_args_list[-2:]],
            ["FED RATE", "EARNINGS REMINDER"],
        )

    def test_missed_hour_sends_one_on_the_next_poll(self):
        first = replace(
            ALERT, entity="Intel", category="MAJOR NEWS",
            title="Intel opens a new chip plant in Ohio", keys=("url:intel",),
        )
        later = [
            replace(
                ALERT, entity=f"Company {index}", category="DEAL / M&A",
                title=f"Company {index} buys a chip team for $500 million", keys=(f"url:deal:{index}",),
            )
            for index in range(6)
        ]
        self.notifier.channels.return_value = ("ntfy",)
        self.assertEqual(deliver([first], self.settings, self.notifier, NOW, False), (1, 0))
        counts = DeliveryCounts()
        self.assertEqual(
            deliver(later, self.settings, self.notifier, NOW + timedelta(hours=3), False, counts=counts),
            (1, 0),
        )
        self.assertGreaterEqual(counts.capped, 1)
        self.assertEqual(self.notifier.send.call_count, 2)

    def test_cheap_explainer_does_not_fill_the_hourly_slot(self):
        explainer = replace(
            ALERT, entity="Alphabet / Google", category="MAJOR NEWS",
            title="Why China plays down new encryption rules",
            keys=("url:why",),
        )
        real = replace(
            ALERT, entity="Amazon", category="FUNDING",
            title="Amazon sold $13 billion of 0.75% convertible notes due 2030",
            keys=("url:notes",),
            summary="Amazon expects about $12.96 billion after fees.",
        )
        commentary = replace(
            ALERT, entity="Jim Cramer", category="MARKET CALL",
            title="Jim Cramer says buy Nvidia on a pullback",
            keys=("url:cramer",),
        )
        self.notifier.channels.return_value = ("ntfy",)
        empty = DeliveryCounts()
        self.assertEqual(
            deliver([explainer, commentary], self.settings, self.notifier, NOW, False, counts=empty),
            (0, 0),
        )
        self.assertGreaterEqual(empty.importance_filtered, 1)
        self.notifier.send.assert_not_called()
        self.assertEqual(
            deliver([explainer, commentary, real], self.settings, self.notifier, NOW, False),
            (1, 0),
        )
        self.assertEqual(self.notifier.send.call_args.args[1], real)

    def test_repeat_headline_does_not_take_the_next_hour_and_a_new_fact_does(self):
        filing = classify(Candidate(
            "New York Times files copyright lawsuit against OpenAI",
            "https://www.reuters.com/technology/nyt-openai",
            "Reuters", "news", published_at=NOW,
        ))
        rewrite = classify(Candidate(
            "NYT sues OpenAI and Microsoft over ChatGPT copyright",
            "https://www.bloomberg.com/news/nyt-openai-chatgpt",
            "Bloomberg", "news", published_at=NOW,
        ))
        order = classify(Candidate(
            "Judge orders OpenAI to pay $300 million in New York Times copyright case",
            "https://www.reuters.com/technology/nyt-openai-order",
            "Reuters", "news", published_at=NOW,
        ))
        self.assertIsNotNone(filing)
        self.assertIsNotNone(rewrite)
        self.assertIsNotNone(order)
        self.assertEqual(filing.entity, "OpenAI")
        self.assertEqual(
            {key for key in filing.keys if key.startswith("event:")},
            {key for key in rewrite.keys if key.startswith("event:")},
        )
        self.assertTrue(any(key.startswith("fact:") for key in order.keys))
        self.notifier.channels.return_value = ("ntfy",)
        self.assertEqual(deliver([filing], self.settings, self.notifier, NOW, False), (1, 0))
        counts = DeliveryCounts()
        self.assertEqual(
            deliver([rewrite], self.settings, self.notifier, NOW + timedelta(hours=1), False, counts=counts),
            (0, 0),
        )
        self.assertGreaterEqual(counts.duplicate, 1)
        self.notifier.send.reset_mock()
        self.assertEqual(
            deliver([order], self.settings, self.notifier, NOW + timedelta(hours=2), False),
            (1, 0),
        )
        self.assertEqual(self.notifier.send.call_args.args[1].entity, "OpenAI")
        self.assertIn("300", self.notifier.send.call_args.args[1].title)

    def test_pointless_follow_on_does_not_fill_the_hour(self):
        follow = Candidate(
            "New York Times sues SpaceX over alleged Grok copyright breaches",
            "https://www.nytimes.com/2026/12/08/technology/grok-suit",
            "New York Times",
            "news",
            published_at=NOW,
            summary=(
                "Lawsuit targeting Elon Musk's company follows similar filing "
                "brought by publisher against OpenAI and Microsoft."
            ),
        )
        self.assertEqual(_candidate_alerts([follow], self.settings, NOW), [])
        mistagged = replace(
            ALERT,
            entity="OpenAI",
            category="MAJOR NEWS",
            title="New York Times sues SpaceX over alleged Grok copyright breaches",
            summary=follow.summary,
            keys=("url:grok-follow", "event:grok-follow"),
        )
        real = replace(
            ALERT,
            entity="Samsung",
            category="DEAL / M&A",
            title="Samsung to buy Modexus for $14.5 billion",
            keys=("url:modexus-real", "event:modexus-real"),
        )
        self.notifier.channels.return_value = ("ntfy",)
        empty = DeliveryCounts()
        self.assertEqual(
            deliver([mistagged], self.settings, self.notifier, NOW, False, counts=empty),
            (0, 0),
        )
        self.assertGreaterEqual(empty.importance_filtered, 1)
        self.notifier.send.assert_not_called()
        self.assertEqual(
            deliver([mistagged, real], self.settings, self.notifier, NOW + timedelta(hours=1), False),
            (1, 0),
        )
        self.assertEqual(self.notifier.send.call_args.args[1], real)

    def test_same_deal_collapses_across_wording_and_a_price_still_sends(self):
        bare = classify(Candidate(
            "Samsung to Buy Modexus Solutions",
            "https://www.reuters.com/technology/samsung-modexus",
            "Reuters", "news", published_at=NOW,
        ))
        priced = classify(Candidate(
            "Samsung to Buy Modexus for $14.5 Billion in Data Center Push",
            "https://www.bloomberg.com/news/samsung-modexus-price",
            "Bloomberg", "news", published_at=NOW,
        ))
        self.assertIsNotNone(bare)
        self.assertIsNotNone(priced)
        self.assertEqual(
            {key for key in bare.keys if key.startswith("event:")},
            {key for key in priced.keys if key.startswith("event:")},
        )
        self.assertFalse(any(key.startswith("fact:") for key in bare.keys))
        self.assertTrue(any(key.startswith("fact:") for key in priced.keys))
        self.notifier.channels.return_value = ("ntfy",)
        self.assertEqual(deliver([bare], self.settings, self.notifier, NOW, False), (1, 0))
        self.notifier.send.reset_mock()
        self.assertEqual(
            deliver([priced], self.settings, self.notifier, NOW + timedelta(hours=1), False),
            (1, 0),
        )
        self.assertIn("14.5", self.notifier.send.call_args.args[1].title)

    def test_quiet_hour_uses_an_unsent_concrete_event_from_the_last_day(self):
        fresh = replace(
            ALERT, entity="AMD", category="PRODUCT / CHIP",
            title="AMD launches MI400", keys=("url:fresh",),
            published_at=NOW - timedelta(minutes=20),
        )
        older = replace(
            ALERT, entity="Nvidia", category="DEAL / M&A",
            title="Nvidia buys a networking company for $5 billion",
            keys=("url:older",), published_at=NOW - timedelta(hours=8),
        )
        self.notifier.channels.return_value = ("ntfy",)
        self.assertEqual(deliver([older, fresh], self.settings, self.notifier, NOW, False), (1, 0))
        self.assertEqual(self.notifier.send.call_args.args[1], fresh)
        self.notifier.send.reset_mock()
        self.assertEqual(
            deliver([older], self.settings, self.notifier, NOW + timedelta(hours=1), False),
            (1, 0),
        )
        self.assertEqual(self.notifier.send.call_args.args[1], older)

        published = NOW - timedelta(hours=10)
        launch = Candidate(
            "Google launches Gemini 4 Live",
            "https://www.reuters.com/technology/google-gemini-live",
            "Reuters", "news", published,
        )
        commentary = Candidate(
            "Jim Cramer says buy Nvidia on a pullback",
            "https://www.reuters.com/markets/cramer-nvidia",
            "Reuters", "news", published,
        )
        blog = Candidate(
            "AMD launches MI400 accelerator",
            "https://obscure.example/amd-mi400",
            "Chip Blog", "news", published,
        )
        too_old = replace(launch, url="https://www.reuters.com/technology/old-gemini", published_at=NOW - timedelta(hours=25))
        alerts = _candidate_alerts([commentary, blog, too_old, launch], self.settings, NOW)
        self.assertEqual([alert.title for alert in alerts], ["Google launches Gemini 4 Live"])

    def test_one_company_cannot_take_the_day(self):
        nvidia = [
            replace(ALERT, category="MAJOR NEWS", title=title, keys=(f"url:nv:{index}",))
            for index, title in enumerate((
                "Nvidia opens a new chip plant in Arizona",
                "Nvidia buys a networking company for $5 billion",
                "Nvidia raises capital spending to $40 billion",
                "Nvidia ships the first Rubin rack to cloud customers",
            ))
        ]
        amd = replace(
            ALERT, entity="AMD", category="PRODUCT / CHIP", title="AMD launches MI400",
            keys=("url:amd",),
        )
        self.notifier.channels.return_value = ("ntfy",)
        for hour in range(3):
            self.assertEqual(
                deliver(nvidia[hour:], self.settings, self.notifier, NOW + timedelta(hours=hour), False),
                (1, 0),
            )
        counts = DeliveryCounts()
        self.assertEqual(
            deliver([nvidia[3], amd], self.settings, self.notifier, NOW + timedelta(hours=3), False, counts=counts),
            (1, 0),
        )
        self.assertEqual(counts.entity_capped, 1)
        self.assertEqual(self.notifier.send.call_args.args[1].entity, "AMD")

    def test_general_news_does_not_fill_the_day_before_a_material_launch(self):
        general = [
            replace(ALERT, entity=f"Company {i}", title=f"Company {i} appoints a new finance chief", keys=(f"url:general:{i}",))
            for i in range(6)
        ]
        launch = replace(
            ALERT, entity="OpenAI", category="AI RELEASE", title="OpenAI launches a new model",
            keys=("url:model-new", "story:model-new"),
        )
        self.notifier.channels.return_value = ("ntfy",)
        delivered, errors = deliver([*general, launch], self.settings, self.notifier, NOW, False)
        self.assertEqual((delivered, errors), (1, 0))
        self.assertEqual(self.notifier.send.call_args.args[1], launch)
        self.assertEqual(deliver(general, self.settings, self.notifier, NOW + timedelta(hours=1), False), (1, 0))

    def test_junk_is_not_added_to_fill_the_daily_budget(self):
        junk = [
            Candidate(
                "The Morning Risk Report: Google’s AI School Push Faces Backlash",
                "https://example.com/risk", "Wall Street Journal", "news", NOW,
            ),
            Candidate(
                "The closed-loop cooling myth: What the label gets wrong about data center water use",
                "https://example.com/myth", "Amazon News", "news", NOW, entity="Amazon", verified=True,
            ),
            Candidate(
                "Anthropic data centre partner looks to raise $5bn in first post-IPO deal",
                "https://example.com/raise", "Financial Times", "news", NOW,
            ),
            Candidate(
                "Meta Announces Quarterly Cash Dividend",
                "https://example.com/dividend", "Meta Investor Press Releases", "news", NOW,
                entity="Meta", verified=True,
            ),
        ]
        launch = Candidate(
            "Google launches Gemini 4 Live",
            "https://example.org/gemini", "Reuters", "news", NOW,
        )
        alerts = _candidate_alerts([*junk, launch], self.settings, NOW)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].entity, "Alphabet / Google")
        self.notifier.channels.return_value = ("ntfy",)
        self.assertEqual(deliver(alerts, self.settings, self.notifier, NOW, False), (1, 0))

    def test_news_limit_reserves_a_slot_atomically_and_releases_rejected_attempts(self):
        first, second = ("url:one",), ("url:two",)
        with AlertState(self.path) as writer, AlertState(self.path) as reader:
            claim = writer.claim("ntfy", first, NOW, daily_news_limit=1)
            self.assertIsNotNone(claim)
            self.assertIsNone(reader.claim("ntfy", second, NOW, daily_news_limit=1))
            self.assertIsNotNone(reader.claim("telegram", second, NOW, daily_news_limit=1))
            writer.release(claim)
            claim = reader.claim("ntfy", second, NOW, daily_news_limit=1)
            self.assertIsNotNone(claim)
            reader.complete(claim, uncertain=True)
            self.assertTrue(writer.news_limit_reached("ntfy", NOW, 1))

    def test_one_story_across_source_category_changes_and_cache_restart(self):
        first = Candidate(
            "Amazon releases its first open-weight model, Ergo, to protect enterprise data",
            "https://techcrunch.example/ergo-launch", "TechCrunch", "news", NOW,
        )
        recap = Candidate(
            "Amazon's Ergo open-weight model outperforms rivals on coding benchmarks",
            "https://the-decoder.example/ergo-comparison", "The Decoder", "news", NOW,
        )
        other = Candidate(
            "Amazon unveils Trainium3SR AI accelerator for inference",
            "https://aws.example/trainium", "AWS News", "news", NOW, entity="Amazon", verified=True,
        )
        self.notifier.channels.return_value = ("ntfy",)
        first_alert, recap_alert = _candidate_alerts([first, recap], self.settings, NOW)
        self.assertEqual({first_alert.category, recap_alert.category}, {"AI RELEASE", "AI RESEARCH"})
        self.assertEqual(
            deliver([first_alert], self.settings, self.notifier, NOW, False), (1, 0)
        )
        counts = DeliveryCounts()
        next_poll = NOW + timedelta(hours=40)
        variants = _candidate_alerts(
            [replace(recap, published_at=next_poll), replace(other, published_at=next_poll)], self.settings, next_poll,
        )
        self.assertEqual(
            deliver(_fuse_sibling_summaries(variants), self.settings, self.notifier, next_poll, False, counts=counts),
            (1, 0),
        )
        self.assertEqual(counts.duplicate, 1)
        self.assertEqual(self.notifier.send.call_args.args[1].url, other.url)

    def test_exact_sibling_with_direct_link_preserves_keys_across_entities(self):
        first = replace(
            ALERT, url="https://news.google.com/rss/articles/CBMiWrapper",
            entity="OpenAI", title="OpenAI and AWS expand their cloud partnership",
            keys=("url:wrapper", "story:partnership-expansion"),
        )
        sibling = replace(
            first, entity="Amazon", url="https://aws.example/openai",
            keys=("url:direct", "story:partnership-expansion"),
        )
        first, sibling = _fuse_sibling_summaries([first, sibling])
        self.assertEqual(first.url, sibling.url)
        self.assertIn("url:direct", first.keys)
        self.notifier.channels.return_value = ("ntfy",)
        self.assertEqual(deliver([first, sibling], self.settings, self.notifier, NOW, False), (1, 0))
        self.assertEqual(
            deliver([replace(sibling, keys=("url:direct",))], self.settings, self.notifier,
                    NOW + timedelta(days=4), False),
            (0, 0),
        )

    def test_combined_launch_covers_the_products_and_keeps_an_unseen_one_eligible(self):
        self.notifier.channels.return_value = ("ntfy",)
        first = classify(Candidate(
            "Google launches Gemini 4 Live", "https://example.org/first", "Reuters", "news",
        ))
        second = classify(Candidate(
            "Google launches Gemini 4 Live Translate", "https://example.org/second", "Reuters", "news",
        ))
        both = classify(Candidate(
            "Introducing Gemini 4 Live and Gemini 4 Live Translate", "https://example.org/both",
            "Google Gemini Blog", "news", verified=True, entity="Alphabet / Google",
        ))
        self.assertEqual(len(both.covered_releases), 2)
        self.assertEqual(deliver([first], self.settings, self.notifier, NOW, False), (1, 0))
        next_hour = NOW + timedelta(hours=1)
        self.assertEqual(deliver([second, both], self.settings, self.notifier, next_hour, False), (1, 0))
        self.assertEqual(self.notifier.send.call_args_list[-1].args[1].url, both.url)
        self.assertEqual(
            deliver([first, second], self.settings, self.notifier, NOW + timedelta(hours=2), False),
            (0, 0),
        )

    def test_joint_launch_leaves_a_model_still_in_testing_eligible(self):
        self.notifier.channels.return_value = ("ntfy",)
        joint = classify(Candidate(
            "Introducing Gemini 4 Live and Gemini 4 Live Translate while Gemini 4 Ultra remains in testing",
            "https://example.org/joint", "Google Gemini Blog", "news", verified=True,
            entity="Alphabet / Google",
        ))
        ultra = classify(Candidate(
            "Google launches Gemini 4 Ultra", "https://example.org/ultra", "Reuters", "news",
        ))
        self.assertEqual(deliver([joint], self.settings, self.notifier, NOW, False), (1, 0))
        self.assertEqual(deliver([ultra], self.settings, self.notifier, NOW + timedelta(hours=1), False), (1, 0))

    def test_compliance_program_does_not_block_a_later_export_control(self):
        self.notifier.channels.return_value = ("ntfy",)
        program = classify(Candidate(
            "NVIDIA Announces Expanded National Security and Export Controls Compliance Programs",
            "https://nvidia.example/compliance", "Nvidia Press Releases", "news",
            entity="Nvidia", verified=True,
        ))
        action = classify(Candidate(
            "US tightens Nvidia export controls as past restrictions backfire",
            "https://reuters.example/controls", "Reuters", "news",
        ))
        self.assertIsNone(program)
        self.assertEqual(action.urgency, "CRITICAL")
        self.assertEqual(deliver([action], self.settings, self.notifier, NOW, False), (1, 0))

    def test_retirement_stays_eligible_after_the_public_launch(self):
        self.notifier.channels.return_value = ("ntfy",)
        public = classify(Candidate(
            "Google launches Gemini 4 Live", "https://example.org/launch", "Reuters", "news",
        ))
        retired = classify(Candidate(
            "Google retires Gemini 4 Live", "https://example.org/retire", "Reuters", "news",
        ))
        self.assertEqual(deliver([public], self.settings, self.notifier, NOW, False), (1, 0))
        self.assertEqual(
            deliver([retired], self.settings, self.notifier, NOW + timedelta(hours=3), False),
            (1, 0),
        )

    def test_private_beta_does_not_hide_public_launch(self):
        self.notifier.channels.return_value = ("ntfy",)
        titles = (
            "Google releases Gemini 4 Live in private beta",
            "Google releases Gemini 4 Live after testing in private beta",
            "Google launches Gemini 4 Live",
        )
        for i, title in enumerate(titles):
            alert = classify(Candidate(title, f"https://example.org/{i}", "Reuters", "news"))
            self.assertIsNotNone(alert)
            self.assertEqual(deliver([alert], self.settings, self.notifier, NOW + timedelta(hours=i), False),
                             (int(i < 2), 0))

    def test_data_center_reports_keep_distinct_locations_and_amounts(self):
        self.notifier.channels.return_value = ("ntfy",)
        titles = (
            "Google invests $17 billion in Georgia data center campus",
            "Alphabet to spend $17bn on a data center in Georgia",
            "Google invests $17 billion in Texas data center campus",
            "Google invests $25 billion in Georgia data center campus",
        )
        for i, title in enumerate(titles):
            alert = classify(Candidate(title, f"https://example.org/{i}", "Reuters", "news"))
            self.assertIsNotNone(alert)
            self.assertEqual(deliver([alert], self.settings, self.notifier, NOW + timedelta(hours=i), False),
                             (int(i != 1), 0))

    def test_combined_launch_defers_while_an_overlapping_delivery_is_pending(self):
        with AlertState(self.settings.state_path) as state:
            first = state.claim("ntfy", ("url:first", "story:first"), NOW)
            self.assertIsNotNone(first)
            keys = ("url:combined",)
            members = ("story:first", "story:second")
            self.assertIsNone(state.claim("ntfy", keys, NOW, covered_releases=members))
            state.release(first)
            combined = state.claim("ntfy", keys, NOW, covered_releases=members)
            self.assertIsNotNone(combined)
            state.complete(combined)
            self.assertIsNone(state.claim("ntfy", ("url:alternate", "story:first"), NOW))

    def test_reprint_seen_during_the_story_window_stays_deduplicated_afterward(self):
        with AlertState(self.settings.state_path) as state:
            story = "story:launch"
            claim = state.claim("ntfy", ("url:original", story), NOW)
            self.assertIsNotNone(claim)
            state.complete(claim)
            self.assertTrue(state.seen_report("ntfy", ("url:reprint", story), NOW + timedelta(hours=24)))
            later = NOW + timedelta(days=4)
            self.assertFalse(state.seen("ntfy", (story,), later))
            self.assertTrue(state.seen("ntfy", ("url:reprint",), later))

    def test_unresolved_news_url_is_held_until_it_can_point_to_the_source(self):
        wrapped = replace(ALERT, url="https://news.google.com/rss/articles/CBMiUnresolved")
        self.notifier.channels.return_value = ("ntfy",)
        counts = DeliveryCounts()
        with patch("bot._decode_google_news_url", return_value=wrapped.url):
            self.assertEqual(deliver([wrapped], self.settings, self.notifier, NOW, False, counts=counts), (0, 0))
        self.notifier.send.assert_not_called()
        self.assertEqual(counts.unresolved_link, 1)
        with patch("bot._decode_google_news_url", return_value=ALERT.url):
            self.assertEqual(deliver([wrapped], self.settings, self.notifier, NOW, False), (1, 0))
        self.assertEqual(self.notifier.send.call_args.args[1].url, ALERT.url)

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
        self.assertIn("cron: '13,43 0-11 * * *'", text)
        self.assertNotIn("cron: '17 0-11 * * *'", text)

        for job_name in ("check", "hosted_dry_run", "hosted_poll"):
            job_match = re.search(
                rf"(?ms)^  {re.escape(job_name)}:\n(.*?)(?=^  [a-z_]+:\n|\Z)",
                text,
            )
            self.assertIsNotNone(job_match, f"Missing job {job_name}")
            job_block = job_match.group(1)
            self.assertIn("uses: actions/setup-python@", job_block, f"Missing setup-python in {job_name}")
            self.assertIn("cache: 'pip'", job_block, f"Missing pip cache in {job_name}")
            self.assertIn(
                "cache-dependency-path: requirements.txt",
                job_block,
                f"Missing cache-dependency-path in {job_name}",
            )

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
            external_enabled: str = "",
            external_timer: bool = False,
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
                "inputs": type("Inputs", (), {"dry_run": dry_run, "external_timer": external_timer})(),
                "vars": type(
                    "Vars",
                    (),
                    {
                        "HOSTED_POLL_ENABLED": hosted_enabled,
                        "ALERTS_SCHEDULE_ENABLED": schedule_enabled,
                        "EXTERNAL_POLL_ENABLED": external_enabled,
                    },
                )(),
            }
            return bool(eval(py_expr, {"__builtins__": {}, "true": True, "false": False}, env))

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

        self.assertFalse(eval_gha_if(
            hosted_if, event_name="schedule", dry_run=False, repo_private=None,
            ref_name="main", default_branch=None, hosted_enabled="true", schedule_enabled="",
            external_enabled="true",
        ))
        self.assertTrue(eval_gha_if(
            hosted_if, event_name="workflow_dispatch", dry_run=False, repo_private=True,
            ref_name="main", default_branch="main", hosted_enabled="true", schedule_enabled="",
            external_enabled="true",
        ))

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
        self.assertTrue(eval_gha_if(
            hosted_if, event_name="workflow_dispatch", dry_run=False, repo_private=False,
            ref_name="main", default_branch="main", hosted_enabled="true", schedule_enabled="",
            external_timer=True,
        ))
        self.assertTrue(eval_gha_if(
            hosted_if, event_name="workflow_dispatch", dry_run="false", repo_private=False,
            ref_name="main", default_branch="main", hosted_enabled="true", schedule_enabled="",
            external_timer="true",
        ))
        self.assertTrue(eval_gha_if(
            hosted_if, event_name="workflow_dispatch", dry_run=False, repo_private=False,
            ref_name="main", default_branch="main", hosted_enabled="false", schedule_enabled="",
            external_timer=True,
        ))
        self.assertFalse(eval_gha_if(
            poll_if, event_name="workflow_dispatch", dry_run=False, repo_private=False,
            ref_name="main", default_branch="main", hosted_enabled="true", schedule_enabled="true",
            external_enabled="true", external_timer=True,
        ))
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
        self.assertFalse(eval_gha_if(
            poll_if, event_name="workflow_dispatch", dry_run=False, repo_private=True,
            ref_name="main", default_branch="main", hosted_enabled="true", schedule_enabled="true",
            external_enabled="true", external_timer=True,
        ))
        self.assertTrue(eval_gha_if(
            hosted_if, event_name="workflow_dispatch", dry_run=False, repo_private=True,
            ref_name="main", default_branch="main", hosted_enabled="true", schedule_enabled="true",
            external_enabled="true", external_timer=True,
        ))
        self.assertFalse(eval_gha_if(
            poll_if, event_name="schedule", dry_run=False, repo_private=None,
            ref_name="main", default_branch=None, hosted_enabled="", schedule_enabled="true",
            external_enabled="true",
        ))

    def test_publisher_tier_ranking_tiers(self):
        for source in (
            "Reuters",
            "Reuters.com",
            "Bloomberg",
            "Bloomberg.com",
            "The Wall Street Journal",
            "WSJ",
            "Financial Times",
            "FT",
            "CNBC",
            "The New York Times",
            "NYT",
            "The Information",
            "TechCrunch",
            "The Verge",
            "Ars Technica",
            "Nikkei Asia",
            "South China Morning Post",
            "SCMP",
            "Associated Press",
            "AP News",
            "The Washington Post",
            "Barron's",
            "Barron\u2019s",
            "WIRED",
            "SemiAnalysis",
        ):
            with self.subTest(tier0=source):
                self.assertEqual(_publisher_tier(source), 0)

        for source in ("Fruitnet", "Local Silicon Daily", ""):
            with self.subTest(tier1=source):
                self.assertEqual(_publisher_tier(source), 1)

        for source in (
            "Yahoo Finance",
            "Yahoo! Finance",
            "MSN",
            "AOL",
            "MarketWatch",
            "Google News: AI",
            "Reuters via Yahoo Finance",
        ):
            with self.subTest(tier2=source):
                self.assertEqual(_publisher_tier(source), 2)

    def test_tier1_publisher_beats_obscure_blog_and_aggregator_even_when_older(self):
        fruitnet = Candidate(
            title="Trump announces new tariffs on semiconductor imports",
            url="https://fruitnet.example/trump-tariffs",
            source="Fruitnet",
            kind="news",
            published_at=NOW - timedelta(minutes=1),
            verified=False,
        )
        yahoo = Candidate(
            title="Trump announces sweeping new tariffs on chip imports",
            url="https://yahoo.example/trump-tariffs",
            source="Yahoo Finance",
            kind="news",
            published_at=NOW - timedelta(seconds=30),
            verified=False,
        )
        decoder = Candidate(
            title="Trump announces sweeping new tariffs on foreign chipmakers",
            url="https://the-decoder.example/trump-tariffs",
            source="The Decoder",
            kind="news",
            published_at=NOW - timedelta(seconds=20),
            verified=False,
        )
        reuters = Candidate(
            title="Trump announces new tariffs on foreign chipmakers",
            url="https://reuters.example/trump-tariffs",
            source="Reuters",
            kind="news",
            published_at=NOW - timedelta(minutes=3),
            verified=False,
        )
        alerts = _candidate_alerts([fruitnet, yahoo, decoder, reuters], self.settings, NOW)
        # Strict allowlist drops Fruitnet and Yahoo Finance; Tier-0 Reuters still outranks specialist The Decoder.
        self.assertEqual([alert.source for alert in alerts], ["Reuters", "The Decoder"])

        # End-to-end delivery picks Reuters and deduplicates The Decoder.
        output = StringIO()
        with patch("bot.get_sources", return_value=[("gnews", lambda _now: [fruitnet, yahoo, decoder, reuters])]), redirect_stdout(output):
            self.assertEqual(run_once(self.settings, dry_run=True, now=NOW), 0)
        lines = output.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn(reuters.title, lines[0])

        # Verified official feed still takes precedence over unverified Tier-1 news.
        official = Candidate(
            title="AMD acquires World Labs to expand spatial AI compute",
            url="https://ir.amd.example/world-labs",
            source="AMD Newsroom",
            kind="news",
            published_at=NOW - timedelta(minutes=8),
            entity="AMD",
            verified=True,
        )
        bloomberg = Candidate(
            title="AMD acquires World Labs in $8.2 billion spatial AI deal",
            url="https://bloomberg.example/amd-world-labs",
            source="Bloomberg",
            kind="news",
            published_at=NOW - timedelta(minutes=1),
            verified=False,
        )
        ranked = _candidate_alerts([bloomberg, official], self.settings, NOW)
        self.assertEqual([alert.source for alert in ranked], ["AMD Newsroom", "Bloomberg"])

    def test_x_url_decoding_fxtwitter_enrichment_speaker_attribution_and_news_link_decode(self):
        gnews_x_url = "https://news.google.com/rss/articles/CBMiXPOST1"
        gnews_tracker_url = "https://news.google.com/rss/articles/CBMiTRACKER1"
        gnews_stale_x_url = "https://news.google.com/rss/articles/CBMiSTALE1"
        gnews_reuters_url = "https://news.google.com/rss/articles/CBMiREUTERS1"

        x_candidate = Candidate(
            title="We made a billing mistake at launch...",
            url=gnews_x_url,
            source="X: OpenAI",
            kind="social",
            published_at=NOW - timedelta(minutes=10),
            entity="",
            account="",
            verified=True,
        )
        tracker_candidate = Candidate(
            title="Google Antigravity...",
            url=gnews_tracker_url,
            source="X: AI Trackers",
            kind="social",
            published_at=NOW - timedelta(minutes=8),
            entity="",
            account="",
            verified=True,
        )
        stale_x_candidate = Candidate(
            title="Old tweet resurfaced by Google News",
            url=gnews_stale_x_url,
            source="X: OpenAI",
            kind="social",
            published_at=NOW - timedelta(minutes=5),
            entity="OpenAI",
            account="",
            verified=True,
        )
        reuters_candidate = Candidate(
            title="Nvidia acquires Run:ai to expand AI cluster orchestration",
            url=gnews_reuters_url,
            source="Reuters",
            kind="news",
            published_at=NOW - timedelta(minutes=12),
            verified=False,
        )

        decoded_map = {
            gnews_x_url: "https://x.com/thsottiaux/status/2125784147889393806",
            gnews_tracker_url: "https://x.com/testingcatalog/status/2125999999999999999",
            gnews_stale_x_url: "https://x.com/sama/status/1111111111111111111",
            gnews_reuters_url: "https://www.reuters.com/technology/nvidia-acquires-runai-2026-11-24/",
        }
        enriched_map = {
            "https://x.com/thsottiaux/status/2125784147889393806": {
                "handle": "thsottiaux",
                "author": "Thibault Sottiaux",
                "text": (
                    "We made a billing mistake at launch of GPT-6.2 that incorrectly discounted "
                    "GPT-6.2 Astra and Sol usage for most users. Comparing to last week, you will "
                    "reach your limits 40% faster on GPT-6.2 Astra and 25% faster on Sol."
                ),
                "created_at": NOW - timedelta(minutes=15),
                "url": "https://x.com/thsottiaux/status/2125784147889393806",
            },
            "https://x.com/testingcatalog/status/2125999999999999999": {
                "handle": "testingcatalog",
                "author": "TestingCatalog",
                "text": "Google is preparing to release Antigravity Bundles for developers",
                "created_at": NOW - timedelta(minutes=12),
                "url": "https://x.com/testingcatalog/status/2125999999999999999",
            },
            "https://x.com/sama/status/1111111111111111111": {
                "handle": "sama",
                "author": "Sam Altman",
                "text": "Today we're releasing GPT-5 for everyone.",
                "created_at": NOW - timedelta(days=3),
                "url": "https://x.com/sama/status/1111111111111111111",
            },
        }

        with (
            patch("bot._sources.decode_google_news_url", side_effect=lambda url, timeout=10.0: decoded_map.get(url, url), create=True),
            patch("bot._sources.enrich_x_post", side_effect=lambda url, timeout=10.0: enriched_map.get(url), create=True),
        ):
            alerts = _candidate_alerts(
                [x_candidate, tracker_candidate, stale_x_candidate, reuters_candidate],
                self.settings,
                NOW,
            )

        by_entity = {(a.entity, a.category): a for a in alerts}
        # Stale X post whose fxtwitter created_at is 3 days old must be dropped!
        self.assertEqual(len(alerts), 3)

        openai_alert = by_entity[("OpenAI", "AI ACCESS")]
        self.assertEqual(openai_alert.url, "https://x.com/thsottiaux/status/2125784147889393806")
        self.assertTrue(openai_alert.title.startswith("Tibo (OpenAI) said "))
        self.assertNotIn("Tibo (OpenAI):", openai_alert.title)
        self.assertIn("40% faster", openai_alert.title)

        tracker_alert = by_entity[("Alphabet / Google", "AI LEAK")]
        self.assertEqual(tracker_alert.url, "https://x.com/testingcatalog/status/2125999999999999999")
        self.assertFalse(tracker_alert.title.startswith("@testingcatalog:"))
        self.assertIn("Antigravity Bundles", tracker_alert.title)

        reuters_alert = by_entity[("Nvidia", "DEAL / M&A")]
        self.assertEqual(reuters_alert.url, "https://www.reuters.com/technology/nvidia-acquires-runai-2026-11-24/")
        self.assertNotIn("news.google.com", reuters_alert.url)
        # Canonical decoded URL hash is appended to keys for dedup against direct RSS.
        self.assertGreaterEqual(sum(k.startswith("url:") for k in reuters_alert.keys), 2)

    def test_social_decode_cap_never_starves_matched_x_post_beyond_10_casual_candidates(self):
        # 12 casual social candidates arrive newer than candidate #13 (which has a real release);
        # plus another matched social candidate beyond the pre-decode cap still decodes post-match.
        casual = [
            Candidate(
                title=f"Interesting thought #{i} on scaling curves today",
                url=f"https://news.google.com/rss/articles/CBMiCASUAL{i}",
                source="X: AI Trackers",
                kind="social",
                published_at=NOW - timedelta(minutes=1 + i),
                entity="",
                account="",
                verified=True,
            )
            for i in range(12)
        ]
        mohan_url = "https://news.google.com/rss/articles/CBMiMOHAN11"
        mohan = Candidate(
            title="New Antigravity release the day after Thanksgiving with many improvements!",
            url=mohan_url,
            source="X: Google AI",
            kind="social",
            published_at=NOW - timedelta(minutes=20),
            entity="Alphabet / Google",
            account="",
            verified=True,
        )
        # Also test a post-match decode when 12 high-signal social items already consumed the 10 pre-decode slots.
        signal_fillers = [
            Candidate(
                title=f"Testing new Gemini API prompt idea #{i}",
                url=f"https://news.google.com/rss/articles/CBMiSIG{i}",
                source="X: AI Trackers",
                kind="social",
                published_at=NOW - timedelta(minutes=1 + i),
                entity="",
                account="",
                verified=True,
            )
            for i in range(11)
        ]
        bcherny_url = "https://news.google.com/rss/articles/CBMiBCHERNY12"
        bcherny = Candidate(
            title="We just shipped Claude Code MCP support and new tool use features.",
            url=bcherny_url,
            source="X: Anthropic",
            kind="social",
            published_at=NOW - timedelta(minutes=25),
            entity="Anthropic",
            account="",
            verified=True,
        )

        def fake_decode(url, timeout=10.0):
            if url == mohan_url:
                return "https://x.com/_mohansolo/status/2126500000000000001/photo/1"
            if url == bcherny_url:
                return "https://x.com/bcherny/status/2126500000000000002"
            return f"https://x.com/scaling01/status/2126000000000000{url[-1:]}"

        def fake_enrich(url, timeout=10.0):
            if "_mohansolo" in url:
                return {
                    "handle": "_mohansolo",
                    "author": "Mohan",
                    "text": "New Antigravity release is now live with major Gemini improvements!",
                    "created_at": NOW - timedelta(minutes=20),
                    "url": "https://x.com/_mohansolo/status/2126500000000000001",
                }
            if "bcherny" in url:
                return {
                    "handle": "bcherny",
                    "author": "Boris Cherny",
                    "text": "We just shipped Claude Code MCP support and new tool use features.",
                    "created_at": NOW - timedelta(minutes=25),
                    "url": "https://x.com/bcherny/status/2126500000000000002",
                }
            return {
                "handle": "scaling01",
                "author": "Scaling",
                "text": "Just casual benchmark chatter.",
                "created_at": NOW - timedelta(minutes=5),
                "url": url,
            }

        with (
            patch("bot._sources.decode_google_news_url", side_effect=fake_decode, create=True),
            patch("bot._sources.enrich_x_post", side_effect=fake_enrich, create=True),
        ):
            alerts_casual = _candidate_alerts([*casual, mohan], self.settings, NOW)
            alerts_post_match = _candidate_alerts([*signal_fillers, bcherny], self.settings, NOW)

        self.assertEqual(len(alerts_casual), 1)
        self.assertEqual(alerts_casual[0].url, "https://x.com/_mohansolo/status/2126500000000000001")
        self.assertNotIn("news.google.com", alerts_casual[0].url)
        self.assertTrue(alerts_casual[0].title.startswith("Varun Mohan announced "))
        self.assertNotIn("Varun Mohan:", alerts_casual[0].title)

        self.assertEqual(len(alerts_post_match), 1)
        self.assertEqual(alerts_post_match[0].url, "https://x.com/bcherny/status/2126500000000000002")
        self.assertNotIn("news.google.com", alerts_post_match[0].url)
        self.assertTrue(alerts_post_match[0].title.startswith("Boris Cherny announced "))
        self.assertNotIn("Boris Cherny:", alerts_post_match[0].title)

    def test_entity_extra_tokens_and_speaker_prefix_semantic_dedup(self):
        # Both legacy @handle: and plain-English Speaker: prefixes are ignored by _story_tokens so X & Reuters deduplicate.
        x_tokens = _story_tokens("OpenAI", "@thsottiaux: OpenAI lowers API pricing for GPT-6 models")
        speaker_tokens = _story_tokens("OpenAI", "Tibo (OpenAI): OpenAI lowers API pricing for GPT-6 models")
        wire_tokens = _story_tokens("OpenAI", "OpenAI lowers API pricing for ChatGPT models")
        self.assertEqual(x_tokens, wire_tokens)
        self.assertEqual(speaker_tokens, wire_tokens)
        self.assertNotIn("tibo", speaker_tokens)
        self.assertNotIn("thsottiaux", x_tokens)
        self.assertNotIn("chatgpt", wire_tokens)
        self.assertNotIn("gpt", x_tokens)
        self.assertNotIn("claude", _story_tokens("Anthropic", "Claude ships MCP support"))
        self.assertNotIn("qwen", _story_tokens("Alibaba", "Qwen ships coding model"))
        self.assertNotIn("kimi", _story_tokens("Moonshot AI", "Kimi ships reasoning model"))
        self.assertNotIn("glm", _story_tokens("Zhipu AI", "GLM and ZAI model launch"))
        self.assertNotIn("inkling", _story_tokens("Thinking Machines Lab", "Mira Murati unveils Inkling in Tinker"))
        self.assertNotIn("cpi", _story_tokens("US Inflation", "US CPI and PCE and PPI report"))

    def test_cross_source_semantic_dedup_dry_run_and_persisted_across_runs(self):
        a1 = Alert(
            "AMD acquires World Labs",
            "https://reuters.example/amd-world-labs",
            "AMD",
            "DEAL / M&A",
            "HIGH",
            "Reuters",
            ("url:amd-1",),
        )
        a2 = Alert(
            "AMD closes $8.2 billion acquisition of Fei-Fei Li's World Labs",
            "https://bloomberg.example/amd-world-labs",
            "AMD",
            "DEAL / M&A",
            "HIGH",
            "Bloomberg",
            ("url:amd-2",),
        )
        a3 = Alert(
            "AMD completes World Labs acquisition in $8.2B deal",
            "https://cnbc.example/amd-world-labs",
            "AMD",
            "DEAL / M&A",
            "HIGH",
            "CNBC",
            ("url:amd-3",),
        )
        different = Alert(
            "AMD unveils MI400 AI accelerator",
            "https://reuters.example/amd-mi400",
            "AMD",
            "PRODUCT / CHIP",
            "HIGH",
            "Reuters",
            ("url:amd-4",),
        )
        self.assertTrue(tokens_similar(_story_tokens("AMD", a1.title), _story_tokens("AMD", a2.title)))
        self.assertFalse(tokens_similar(_story_tokens("AMD", a1.title), _story_tokens("AMD", different.title)))

        # In-run dry_run deduplicates paraphrased outlets while preserving distinct company stories.
        self.notifier.channels.return_value = ("ntfy",)
        output = StringIO()
        counts = DeliveryCounts()
        with redirect_stdout(output):
            self.assertEqual(
                deliver([a1, a2, a3, different], self.settings, self.notifier, NOW, True, counts=counts),
                (0, 0),
            )
        lines = output.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn(a1.title, lines[0])
        self.assertGreaterEqual(counts.duplicate, 2)
        self.assertGreaterEqual(counts.capped, 1)

        # Persisted delivery: Run 1 sends a1 and suppresses in-run paraphrase a2.
        self.assertEqual(deliver([a1, a2], self.settings, self.notifier, NOW, False), (1, 0))
        self.notifier.send.assert_called_once_with("ntfy", a1)

        # Next hour: a3 is suppressed via SQLite recent_stories, but the other story delivers.
        self.notifier.send.reset_mock()
        later = NOW + timedelta(hours=1)
        self.assertEqual(deliver([a3, different], self.settings, self.notifier, later, False), (1, 0))
        self.notifier.send.assert_called_once_with("ntfy", different)

        # Channel isolation: telegram has not seen a3 yet so it still delivers.
        self.notifier.send.reset_mock()
        self.notifier.channels.return_value = ("telegram",)
        self.assertEqual(deliver([a3], self.settings, self.notifier, later, False), (1, 0))
        self.notifier.send.assert_called_once_with("telegram", a3)

        # TTL expiration: after 36h, ntfy prunes expired story and allows a fresh story with overlapping tokens.
        self.notifier.send.reset_mock()
        self.notifier.channels.return_value = ("ntfy",)
        after_ttl = NOW + timedelta(hours=36, minutes=1)
        followup = Alert(
            "AMD acquires World Labs robotics division",
            "https://reuters.example/amd-world-labs-followup",
            "AMD",
            "DEAL / M&A",
            "HIGH",
            "Reuters",
            ("url:amd-5",),
        )
        self.assertEqual(deliver([followup], self.settings, self.notifier, after_ttl, False), (1, 0))
        self.notifier.send.assert_called_once_with("ntfy", followup)

    def test_semantic_dedup_does_not_record_failed_delivery_or_suppress_earnings_reminders(self):
        first = Alert(
            "OpenAI acquires Orchestra Bio",
            "https://openai.example/orchestra-bio",
            "OpenAI",
            "DEAL / M&A",
            "HIGH",
            "OpenAI News",
            ("url:oa-1",),
        )
        paraphrase = Alert(
            "OpenAI closes acquisition of biotech startup Orchestra Bio",
            "https://techcrunch.example/orchestra-bio",
            "OpenAI",
            "DEAL / M&A",
            "HIGH",
            "TechCrunch",
            ("url:oa-2",),
        )
        self.notifier.channels.return_value = ("ntfy",)
        self.notifier.send.side_effect = [
            DeliveryError("bad header", uncertain=False, per_alert=True),
            None,
        ]
        with self.assertLogs("phone-alerts", level="ERROR"):
            self.assertEqual(deliver([first, paraphrase], self.settings, self.notifier, NOW, False), (1, 1))
        self.assertEqual(self.notifier.send.call_args_list[-1].args, ("ntfy", paraphrase))

        # 24h earnings reminder must never suppress the 1h earnings reminder 23h later.
        self.notifier.send.reset_mock()
        self.notifier.send.side_effect = None
        reminder_24h = Alert(
            "Earnings release (FY27 Q3) in about 24h · 2026-11-25 21:00+00:00",
            "https://ir.nvidia.example/earnings",
            "Nvidia",
            "EARNINGS REMINDER",
            "HIGH",
            "Issuer schedule",
            ("reminder:NVDA:2026-11-25:24h",),
        )
        reminder_1h = Alert(
            "Earnings release (FY27 Q3) in about 1h · 2026-11-25 21:00+00:00",
            "https://ir.nvidia.example/earnings",
            "Nvidia",
            "EARNINGS REMINDER",
            "HIGH",
            "Issuer schedule",
            ("reminder:NVDA:2026-11-25:1h",),
        )
        self.assertEqual(deliver([reminder_24h], self.settings, self.notifier, NOW, False), (1, 0))
        self.assertEqual(
            deliver([reminder_1h], self.settings, self.notifier, NOW + timedelta(hours=23), False),
            (1, 0),
        )

    def test_recent_stories_backward_compatible_with_legacy_sqlite_db(self):
        # Simulate a legacy DB that only has the original deliveries table.
        legacy_db = sqlite3.connect(self.path)
        legacy_db.execute("PRAGMA journal_mode=DELETE")
        legacy_db.execute(
            """
            CREATE TABLE deliveries (
                channel TEXT NOT NULL,
                key_hash TEXT NOT NULL,
                claim_id TEXT NOT NULL,
                status TEXT NOT NULL,
                expires_at INTEGER NOT NULL,
                PRIMARY KEY (channel, key_hash)
            )
            """
        )
        legacy_db.commit()
        legacy_db.close()

        tokens_a = _story_tokens("AMD", "AMD acquires World Labs")
        tokens_b = _story_tokens("AMD", "AMD closes $8.2 billion acquisition of Fei-Fei Li's World Labs")
        with AlertState(self.path) as state:
            self.assertFalse(state.seen_similar("ntfy", "AMD", tokens_a, NOW))
            state.record_story("ntfy", "AMD", tokens_a, NOW)
            self.assertTrue(state.seen_similar("ntfy", "AMD", tokens_b, NOW + timedelta(hours=1)))
            self.assertFalse(state.seen_similar("ntfy", "AMD", tokens_b, NOW + timedelta(hours=37)))
            mode = state.db.execute("PRAGMA journal_mode").fetchone()[0]
            integrity = state.db.execute("PRAGMA integrity_check").fetchone()
        self.assertEqual(mode.lower(), "delete")
        self.assertEqual(integrity, ("ok",))

    def test_clean_detail_text_strips_boilerplate_and_urls(self):
        self.assertEqual(_clean_detail_text("Hacker News (512 points)"), "")
        self.assertEqual(
            _clean_detail_text(
                "Hacker News (617 points). DeepCrossAttention runs 3x faster https://arxiv.org/abs/1234 more…"
            ),
            "DeepCrossAttention runs 3x faster",
        )
        self.assertEqual(
            _clean_detail_text(
                "Anthropic launched new safety evals. [...] The post Anthropic safety appeared first on The Decoder"
            ),
            "Anthropic launched new safety evals.",
        )

    def test_social_note_tweet_splits_lead_and_drops_raw_re_dialogue(self):
        gnews_url = "https://news.google.com/rss/articles/CBMiQUOTE1"
        candidate = Candidate(
            title="Today we are launching Claude Code remote teams...",
            url=gnews_url,
            source="X: Anthropic",
            kind="social",
            published_at=NOW - timedelta(minutes=10),
            entity="Anthropic",
            verified=True,
        )
        enriched = {
            "handle": "bcherny",
            "author": "Boris Cherny",
            "text": (
                "We just shipped Claude Code remote team workspaces for all Pro and Max plans. "
                "Teams can now share MCP server configs and audit trails across repositories."
            ),
            "created_at": NOW - timedelta(minutes=12),
            "url": "https://x.com/bcherny/status/2126500000000000101",
            "quote_author": "devlead",
            "quote_text": "Our team has been waiting for shared Claude Code MCP configs all quarter.",
            "article_preview": "",
        }
        with (
            patch("bot._sources.decode_google_news_url", return_value=enriched["url"]),
            patch("bot._sources.enrich_x_post", return_value=enriched),
        ):
            alerts = _candidate_alerts([candidate], self.settings, NOW)
        self.assertEqual(len(alerts), 1)
        alert = alerts[0]
        self.assertEqual(
            alert.title,
            "Boris Cherny announced Claude Code remote team workspaces for all Pro and Max plans.",
        )
        self.assertIn("share MCP server configs and audit trails", alert.summary)
        self.assertNotIn("(Re:", alert.summary)
        self.assertNotIn("@devlead", alert.summary)
        body = _ntfy_body(alert)
        self.assertNotIn("\n", body)
        self.assertNotIn("Boris Cherny:", body)
        self.assertIn("share MCP server configs and audit trails", body)

    def test_post_dedup_article_fetch_never_starves_github_and_caps_at_eight(self):
        # 1. Rich multi-sentence RSS summary (>= 320 chars with concrete facts) needs zero HTTP fetches.
        rich = Candidate(
            title="Nvidia acquires Run:ai to expand AI cluster orchestration",
            url="https://techcrunch.example/nvidia-runai",
            source="TechCrunch",
            kind="news",
            published_at=NOW - timedelta(minutes=5),
            summary=(
                "The $700M acquisition strengthens Nvidia's GPU scheduling stack for hyperscalers and enterprise "
                "cloud operators across multi-region Kubernetes fleets. Run:ai's workload orchestration layer "
                "boosts cluster utilization by up to 2x across multi-tenant inference workloads while reducing "
                "idle GPU capacity by 45% for enterprise AI teams. The post Nvidia appeared first on TechCrunch"
            ),
            verified=False,
        )
        with patch("bot._sources.fetch_article_summary") as mock_fetch:
            alerts = _candidate_alerts([rich], self.settings, NOW)
            deliver(alerts, self.settings, self.notifier, NOW, False)
        mock_fetch.assert_not_called()
        self.assertEqual(len(alerts), 1)
        self.assertIn("The $700M acquisition strengthens Nvidia's GPU scheduling stack", alerts[0].summary)
        self.assertNotIn("appeared first on", alerts[0].summary)

        # 2. Vague TechCrunch RSS blurb (< 320 chars, even if >= 180 chars!) fetches deeper article paragraphs
        # on the surviving winner so single-heading synthesis picks concrete facts instead of snarky/vague opener.
        vague_tc = Candidate(
            title="Anthropic denies that Claude is 'trained to sabotage work'",
            url="https://techcrunch.com/2026/11/29/anthropic-denies-claude-sabotage/",
            source="TechCrunch",
            kind="news",
            published_at=NOW - timedelta(minutes=4),
            summary=(
                "Anthropic has been trying to address accusations that its Claude AI models are sabotaging user work "
                "across several online developer forums and social media threads over the past several days."
            ),
            verified=False,
        )
        fetched_pool = (
            "Anthropic has been trying to address accusations that its Claude AI models are sabotaging user work. "
            "For example, Pietro Schirano, a startup founder, claimed Claude sabotaged research. "
            "An independent evaluation across 295 coding test sessions found no evidence of sabotage, and Claude completed more tasks with AI context."
        )
        self.notifier.send.reset_mock()
        with patch("bot._sources.fetch_article_summary", return_value=fetched_pool) as mock_fetch:
            tc_alerts = _candidate_alerts([vague_tc], self.settings, NOW)
            mock_fetch.assert_not_called()  # Never fetched before dedup!
            deliver(tc_alerts, self.settings, self.notifier, NOW + timedelta(hours=1), False)
        mock_fetch.assert_called_once()
        delivered_tc = self.notifier.send.call_args.args[1]
        tc_body = _ntfy_body(delivered_tc)
        self.assertNotIn("\n", tc_body)
        self.assertIn("295 coding test sessions found no evidence of sabotage", tc_body)
        self.assertNotIn("Pietro Schirano", tc_body)
        self.assertNotIn("has been trying to address", tc_body)

        # 3. Duplicates & entity-capped candidates NEVER starve an open-web winner like GitHub #1890!
        nvda_topics = (
            "Nvidia unveils Rubin Ultra GPU rack architecture",
            "Nvidia signs $5B sovereign cloud contract in Europe",
            "Nvidia expands HBM4 supplier qualification with SK Hynix",
            "Nvidia launches Blackwell inference networking switch",
            "Nvidia opens automotive simulation lab in Munich",
            "Nvidia releases CUDA quantum compiler toolkit",
            "Nvidia partners with Foxconn on liquid cooling racks",
            "Nvidia announces robotics foundation model updates",
            "Nvidia unveils Rubin Ultra GPU rack architecture",  # duplicate
            "Nvidia unveils Rubin Ultra GPU rack architecture",  # duplicate
        )
        capped_dupes = [
            Alert(
                title=topic,
                url=f"https://openblog.example/nvda-{i}",
                entity="Nvidia",
                category="PRODUCT / CHIP",
                urgency="HIGH",
                source="TechCrunch",
                keys=(f"url:nvda-{i}",),
                published_at=NOW - timedelta(minutes=i + 1),
                summary="",
            )
            for i, topic in enumerate(nvda_topics)
        ]
        gh_winner = Alert(
            title='Google Antigravity ACP using "custom-agent" consumes 4x quota per token',
            url="https://github.com/google-antigravity/antigravity-cli/issues/1890",
            entity="Alphabet / Google",
            category="AI ACCESS",
            urgency="HIGH",
            source="Hacker News",
            keys=("url:gh-1890",),
            published_at=NOW - timedelta(minutes=15),
            summary="",
        )
        self.notifier.send.reset_mock()
        with (
            patch("bot.MAX_NEWS_PER_POLL", 3),
            patch(
                "bot._sources.fetch_article_summary",
                side_effect=lambda url, timeout=4.0: (
                    "Starting in agy 1.5.17, running custom-agent consumes 4.00x Gemini weekly quota per token compared to 1.5.16, while the default agent is unaffected."
                    if "issues/1890" in url
                    else f"Benchmark breakdown for {url.rsplit('/', 1)[-1]} showing 3x throughput gains."
                ),
            ) as mock_fetch,
        ):
            delivered, errors = deliver([*capped_dupes, gh_winner], self.settings, self.notifier, NOW, False)
        self.assertEqual((delivered, errors), (3, 0))  # 2 Nvidia (capped) + 1 GitHub winner
        self.assertEqual(mock_fetch.call_count, 3)  # Zero fetches wasted on the 8 capped Nvidia alerts!
        sent_by_url = {call.args[1].url: call.args[1] for call in self.notifier.send.call_args_list}
        gh_body = _ntfy_body(sent_by_url[gh_winner.url])
        self.assertNotIn("\n", gh_body)
        self.assertIn("4.00x Gemini weekly quota per token compared to 1.5.16", gh_body)

        # 4. Ten distinct surviving winners across entities still cap article fetches strictly at 8/run.
        distinct_entities = ("Nvidia", "AMD", "Intel", "Meta", "Microsoft", "OpenAI", "Anthropic", "Amazon", "Samsung", "Micron")
        ten_winners = [
            Alert(
                title=f"{ent} unveils next-generation AI platform",
                url=f"https://openblog.example/{ent.lower()}-launch",
                entity=ent,
                category="PRODUCT / CHIP",
                urgency="HIGH",
                source="TechCrunch",
                keys=(f"url:cap-{i}",),
                published_at=NOW - timedelta(minutes=i + 1),
                summary="",
            )
            for i, ent in enumerate(distinct_entities)
        ]
        self.notifier.send.reset_mock()
        with (
            patch("bot.MAX_NEWS_PER_POLL", 10),
            patch("bot.MAX_NEWS_PER_DAY", 20),
            patch("bot.MAX_ALERTS_PER_COMPANY_DAY", 20),
            patch("bot.MAX_GENERAL_NEWS_PER_DAY", 20),
            patch(
                "bot._sources.fetch_article_summary",
                side_effect=lambda url, timeout=4.0: f"Detailed benchmark breakdown for {url.rsplit('/', 1)[-1]} showing 3x throughput gains.",
            ) as mock_fetch,
        ):
            delivered, errors = deliver(ten_winners, self.settings, self.notifier, NOW + timedelta(minutes=5), False)
        self.assertEqual((delivered, errors), (10, 0))
        self.assertEqual(mock_fetch.call_count, 8)
        sent_alerts = [call.args[1] for call in self.notifier.send.call_args_list]
        self.assertEqual(sum(bool(a.summary) for a in sent_alerts), 8)

    def test_dry_run_shows_both_headline_and_explanatory_detail(self):
        rich_alert = Alert(
            "Nvidia acquires Run:ai",
            "https://techcrunch.example/nvidia-runai",
            "Nvidia",
            "DEAL / M&A",
            "HIGH",
            "TechCrunch",
            ("url:runai-1",),
            summary="The $700M acquisition gives Nvidia enterprise GPU scheduling software for multi-tenant AI clusters.",
        )
        self.notifier.channels.return_value = ("ntfy",)
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(deliver([rich_alert], self.settings, self.notifier, NOW, True), (0, 0))
        lines = output.getvalue().strip().splitlines()
        self.assertEqual(
            lines,
            [
                "Nvidia · DEAL / M&A | Nvidia acquires Run:ai — "
                "The $700M acquisition gives Nvidia enterprise GPU scheduling software for multi-tenant AI clusters."
            ],
        )

    def test_importance_filter_v2_evaluate_brief_fail_open_and_legacy_allows(self):
        llm_settings = replace(
            self.settings,
            llm_filter_enabled=True,
            llm_api_url="https://llm.example/v1/chat/completions",
            llm_model="test-model",
        )
        alert_keep = replace(ALERT, keys=("url:keep",), title="Nvidia unveils Rubin GPU")
        alert_drop = replace(ALERT, keys=("url:drop",), title="Nvidia updates driver notes")
        alert_err = replace(ALERT, keys=("url:err",), title="AMD launches MI400 accelerator", entity="AMD")

        # 1. evaluate() returning (keep, heading) sets editorial=True with single heading in title & summary=""!
        judge_v2 = Mock()
        judge_v2.evaluate.side_effect = [
            (True, "Nvidia unveils Rubin GPU — ships with 288GB HBM4 memory and 3x inference speed"),
            (False, ""),
            RuntimeError("upstream 503"),
        ]
        with (
            patch("bot.ImportanceFilter", return_value=judge_v2),
            patch("bot.MAX_NEWS_PER_POLL", 3),
        ):
            delivered, errors = deliver([alert_keep, alert_drop, alert_err], llm_settings, self.notifier, NOW, False)
        self.assertEqual((delivered, errors), (2, 0))
        sent = [call.args[1] for call in self.notifier.send.call_args_list]
        self.assertEqual(sent[0].title, "Nvidia unveils Rubin GPU — ships with 288GB HBM4 memory and 3x inference speed")
        self.assertEqual(sent[0].summary, "")
        self.assertTrue(getattr(sent[0], "editorial", False))
        self.assertEqual(_ntfy_body(sent[0]), sent[0].title)
        # Error fails open so alert_err still delivers untouched.
        self.assertEqual(sent[1], alert_err)

        # 2. --with-llm combined with --dry-run previews LLM headings without sending or creating state.
        dry_judge = Mock()
        dry_judge.evaluate.return_value = (
            True,
            "OpenAI acquires Orchestra Bio (a clinical-trial AI biotech startup) to expand healthcare research",
        )
        dry_alert = Alert(
            "OpenAI acquires Orchestra Bio",
            "https://reuters.example/openai-orchestra",
            "OpenAI",
            "DEAL / M&A",
            "HIGH",
            "Reuters",
            ("url:oa-llm-dry",),
        )
        output = StringIO()
        with patch("bot.ImportanceFilter", return_value=dry_judge), redirect_stdout(output):
            result = deliver([dry_alert], self.settings, self.notifier, NOW, True, with_llm=True)
        self.assertEqual(result, (0, 0))
        self.assertIn(
            "OpenAI acquires Orchestra Bio (a clinical-trial AI biotech startup) to expand healthcare research",
            output.getvalue(),
        )
        dry_judge.evaluate.assert_called_once()

        # 3. Legacy filter with only allows() still works as fallback.
        self.notifier.send.reset_mock()
        legacy_alert = replace(ALERT, keys=("url:legacy",), title="Intel announces 18A fab milestone", entity="Intel")
        legacy_judge = Mock(spec=["allows"])
        legacy_judge.allows.return_value = True
        with patch("bot.ImportanceFilter", return_value=legacy_judge):
            delivered, errors = deliver(
                [legacy_alert], llm_settings, self.notifier, NOW + timedelta(hours=1), False,
            )
        self.assertEqual((delivered, errors), (1, 0))
        legacy_judge.allows.assert_called_once_with(legacy_alert)

    def test_plain_english_end_to_end_social_and_github_issue_notifications(self):
        mohan_gnews = "https://news.google.com/rss/articles/CBMiMOHANBAN"
        legit_gnews = "https://news.google.com/rss/articles/CBMiLEGITOPUS"
        nvidia_gnews = "https://news.google.com/rss/articles/CBMiNVIDIANEMOTRON"
        tc_gnews = "https://news.google.com/rss/articles/CBMiTCOPENCLAW"

        candidates = [
            Candidate(
                title="Just to make clear what happened here: the account ban...",
                url=mohan_gnews,
                source="X: Google & DeepMind",
                kind="social",
                published_at=NOW - timedelta(minutes=10),
                entity="Alphabet / Google",
                verified=True,
            ),
            Candidate(
                title="Anthropic has added a new Opus Next ckpt in stealth testing",
                url=legit_gnews,
                source="X: AI Leak & Release Trackers",
                kind="social",
                published_at=NOW - timedelta(minutes=9),
                entity="",
                verified=True,
            ),
            Candidate(
                title="Nemotron-Labs-VisualCreation pairs a new image model...",
                url=nvidia_gnews,
                source="X: Chips, Asia AI & Voices",
                kind="social",
                published_at=NOW - timedelta(minutes=8),
                entity="",
                verified=True,
            ),
            Candidate(
                title="Google AI subscription support is coming to OpenClaw from December 2...",
                url=tc_gnews,
                source="X: AI Leak & Release Trackers",
                kind="social",
                published_at=NOW - timedelta(minutes=7),
                entity="",
                verified=True,
            ),
            Candidate(
                title='Google Antigravity ACP using "custom-agent" consumes 4x quota per token',
                url="https://github.com/google-antigravity/antigravity-cli/issues/1890",
                source="Hacker News",
                kind="news",
                published_at=NOW - timedelta(minutes=6),
                summary="Hacker News (240 points)",
                entity="",
                verified=False,
            ),
        ]

        decoded_map = {
            mohan_gnews: "https://x.com/_mohansolo/status/2127000000000000001",
            legit_gnews: "https://x.com/legit_api/status/2127000000000000002",
            nvidia_gnews: "https://x.com/nvidiaai/status/2127000000000000003",
            tc_gnews: "https://x.com/testingcatalog/status/2127000000000000004",
        }
        enriched_map = {
            decoded_map[mohan_gnews]: {
                "handle": "_mohansolo",
                "author": "Varun Mohan",
                "text": (
                    "Just to make clear what happened here: the account ban was related to account inactivity "
                    "and trial activation after a long time and not Antigravity usage.\n"
                    "Will continue to take these cases very seriously and hope the clarification clears up the narrative!"
                ),
                "created_at": NOW - timedelta(minutes=10),
                "url": decoded_map[mohan_gnews],
            },
            decoded_map[legit_gnews]: {
                "handle": "legit_api",
                "author": "Legit API",
                "text": (
                    "Anthropic has added a new Opus Next ckpt in stealth testing\n"
                    "unlike the previous ckpt which has a JV of 30 on xhigh, this one has double that (60) "
                    "so it is likely to think longer they usually raise these effort levels for the final ckpts before a public release"
                ),
                "created_at": NOW - timedelta(minutes=9),
                "url": decoded_map[legit_gnews],
            },
            decoded_map[nvidia_gnews]: {
                "handle": "nvidiaai",
                "author": "NVIDIA AI",
                "text": (
                    "Nemotron-Labs-VisualCreation pairs a new image model with an agent that uses visual tokens "
                    "and code to create images and editable visual artifacts.\n"
                    "Visual creation has joined the Nemotron family!"
                ),
                "created_at": NOW - timedelta(minutes=8),
                "url": decoded_map[nvidia_gnews],
            },
            decoded_map[tc_gnews]: {
                "handle": "testingcatalog",
                "author": "TestingCatalog",
                "text": (
                    "Google AI subscription support is coming to OpenClaw from December 2, it seems.\n"
                    "> Earlier this month, we've got some teasers, ponting to December 2 as a \"starting point\".\n"
                    "> Besides that, we know that Google AI sub support is in the works on Hermes as well."
                ),
                "created_at": NOW - timedelta(minutes=7),
                "url": decoded_map[tc_gnews],
            },
        }
        gh_prose = (
            "Starting in agy 1.5.17, running custom-agent consumes 4.00x Gemini weekly quota per token "
            "compared to 1.5.16, while the default agent is unaffected."
        )

        with (
            patch("bot._sources.decode_google_news_url", side_effect=lambda url, timeout=10.0: decoded_map.get(url, url), create=True),
            patch("bot._sources.enrich_x_post", side_effect=lambda url, timeout=10.0: enriched_map.get(url), create=True),
            patch("bot._sources.fetch_article_summary", return_value=gh_prose),
            patch("bot.MAX_NEWS_PER_POLL", 4),
        ):
            alerts = _candidate_alerts(candidates, self.settings, NOW)
            deliver(alerts, self.settings, self.notifier, NOW, False)

        by_url = {call.args[1].url: call.args[1] for call in self.notifier.send.call_args_list}
        # Note: Alphabet / Google has 3 alerts (mohan, tc, gh) so entity cap keeps top 2 (both AI ACCESS: mohan & gh)!
        self.assertIn(decoded_map[mohan_gnews], by_url)
        self.assertIn(decoded_map[legit_gnews], by_url)
        self.assertIn(decoded_map[nvidia_gnews], by_url)
        self.assertIn("https://github.com/google-antigravity/antigravity-cli/issues/1890", by_url)

        mohan_body = _ntfy_body(by_url[decoded_map[mohan_gnews]])
        self.assertEqual(
            mohan_body,
            "Varun Mohan clarified that the account ban was related to account inactivity and trial activation after a long time, not Antigravity usage.",
        )
        self.assertNotIn("\n", mohan_body)
        self.assertNotIn("Varun Mohan:", mohan_body)
        self.assertNotIn("Will continue to take", mohan_body)
        self.assertNotIn("@_mohansolo", mohan_body)

        legit_body = _ntfy_body(by_url[decoded_map[legit_gnews]])
        self.assertNotIn("\n", legit_body)
        self.assertTrue(legit_body.startswith("Anthropic has added a new Opus Next test checkpoint in stealth testing — "))
        self.assertNotIn("@legit_api", legit_body)
        self.assertNotIn("ckpt", legit_body.lower())
        self.assertNotIn("xhigh", legit_body.lower())
        self.assertIn("thinking budget of 30 on max-effort mode", legit_body)
        self.assertLessEqual(len(legit_body), 320)

        nvidia_body = _ntfy_body(by_url[decoded_map[nvidia_gnews]])
        self.assertEqual(
            nvidia_body,
            "Nemotron-Labs-VisualCreation pairs a new image model with an agent that uses visual tokens "
            "and code to create images and editable visual artifacts.",
        )
        self.assertNotIn("\n", nvidia_body)
        self.assertNotIn("@nvidiaai", nvidia_body)
        self.assertNotIn("joined the Nemotron family", nvidia_body)

        tc_alert = next(a for a in alerts if a.url == decoded_map[tc_gnews])
        tc_body = _ntfy_body(tc_alert)
        self.assertNotIn("\n", tc_body)
        self.assertEqual(
            tc_body,
            "Google AI subscription support is coming to OpenClaw from December 2, it seems — "
            "Besides that, we know that Google AI sub support is in the works on Hermes as well.",
        )
        self.assertNotIn("@testingcatalog", tc_body)
        self.assertNotIn("> ", tc_body)

        gh_body = _ntfy_body(by_url["https://github.com/google-antigravity/antigravity-cli/issues/1890"])
        self.assertNotIn("\n", gh_body)
        self.assertTrue(gh_body.startswith('Google Antigravity agent protocol (ACP) using "custom-agent" consumes 4x quota per token — '))
        self.assertIn("4.00x Gemini weekly quota per token compared to 1.5.16", gh_body)
        self.assertLessEqual(len(gh_body), 320)

    def test_social_quote_extraction_drops_raw_handles_chatter_and_re_dialogue(self):
        mohan_url = "https://news.google.com/rss/articles/CBMiMOHANQUOTE"
        nvidia_url = "https://news.google.com/rss/articles/CBMiNVIDIAQUOTE"
        candidates = [
            Candidate(
                title="Just to make clear what happened here: the account ban...",
                url=mohan_url,
                source="X: Google & DeepMind",
                kind="social",
                published_at=NOW - timedelta(minutes=5),
                entity="Alphabet / Google",
                verified=True,
            ),
            Candidate(
                title="Nemotron-Labs-VisualCreation pairs a new image model...",
                url=nvidia_url,
                source="X: Chips, Asia AI & Voices",
                kind="social",
                published_at=NOW - timedelta(minutes=4),
                entity="",
                verified=True,
            ),
        ]
        decoded = {
            mohan_url: "https://x.com/_mohansolo/status/2127000000000000011",
            nvidia_url: "https://x.com/nvidiaai/status/2127000000000000012",
        }
        enriched = {
            decoded[mohan_url]: {
                "handle": "_mohansolo",
                "author": "Varun Mohan",
                "text": (
                    "Just to make clear what happened here: the account ban was related to account inactivity "
                    "and trial activation after a long time and not Antigravity usage.\n"
                    "Will continue to take these cases very seriously and hope the clarification clears up the narrative!"
                ),
                "created_at": NOW - timedelta(minutes=5),
                "url": decoded[mohan_url],
                "quote_author": "itsnoahd",
                "quote_text": (
                    "Update on this: This account has since been unbanned and I am back in action.\n"
                    "I did not expect so many people to see this.\n"
                    "And as such, I want to be careful about how I handle things."
                ),
            },
            decoded[nvidia_url]: {
                "handle": "nvidiaai",
                "author": "NVIDIA AI",
                "text": (
                    "Nemotron-Labs-VisualCreation pairs a new image model with an agent that uses visual tokens "
                    "and code to create images and editable visual artifacts.\n"
                    "Visual creation has joined the Nemotron family!"
                ),
                "created_at": NOW - timedelta(minutes=4),
                "url": decoded[nvidia_url],
                "quote_author": "Kongkong",
                "quote_text": (
                    "Pixel as Code.\n"
                    "Powered entirely by Nemotron.\n"
                    "🎨 Meet Nemotron-Labs-VisualCreation: visual tokens + programs for images, editable webpages, and more.\n"
                    "Today we're sharing our first Nemotron image model for non-commercial research and evaluation."
                ),
            },
        }
        with (
            patch("bot._sources.decode_google_news_url", side_effect=lambda url, timeout=10.0: decoded.get(url, url), create=True),
            patch("bot._sources.enrich_x_post", side_effect=lambda url, timeout=10.0: enriched.get(url), create=True),
        ):
            alerts = _candidate_alerts(candidates, self.settings, NOW)

        by_url = {alert.url: alert for alert in alerts}

        # Varun Mohan: clean third-person news heading with ZERO "(Re: ...)" dialogue or first-person reply paste!
        mohan_body = _ntfy_body(by_url[decoded[mohan_url]])
        self.assertNotIn("\n", mohan_body)
        self.assertNotIn("@itsnoahd", mohan_body)
        self.assertNotIn("(Re:", mohan_body)
        self.assertNotIn("Varun Mohan:", mohan_body)
        self.assertNotIn("Update on this", mohan_body)
        self.assertNotIn("I am back in action", mohan_body)
        self.assertNotIn("did not expect", mohan_body.lower())
        self.assertNotIn("And as such", mohan_body)
        self.assertEqual(
            mohan_body,
            "Varun Mohan clarified that the account ban was related to account inactivity and trial activation after a long time, not Antigravity usage.",
        )

        # Nvidia: factual release scope from quote is woven cleanly as third-person prose with ZERO "(Re: ...)"!
        nvidia_body = _ntfy_body(by_url[decoded[nvidia_url]])
        self.assertNotIn("\n", nvidia_body)
        self.assertNotIn("@Kongkong", nvidia_body)
        self.assertNotIn("(Re:", nvidia_body)
        self.assertNotIn("🎨", nvidia_body)
        self.assertIn("first Nemotron image model for non-commercial research and evaluation", nvidia_body)

    def test_fuse_sibling_summaries_enriches_paywalled_winner_and_pr_fluff_aws_quick(self):
        reuters_winner = Alert(
            title="Taiwan's Gigabyte traces banned Nvidia chips reportedly in China to Malaysian customer",
            url="https://www.reuters.com/technology/gigabyte-traces-banned-nvidia-chips-2026-11-24/",
            entity="Nvidia",
            category="CONTROVERSY",
            urgency="CRITICAL",
            source="Reuters",
            keys=("url:reuters-smuggling", "event:nvidia-smuggling"),
            published_at=NOW - timedelta(minutes=3),
            summary="",
        )
        decoder_sibling = Alert(
            title="Gigabyte traced restricted Nvidia AI chips found in China to a Malaysian buyer",
            url="https://the-decoder.com/gigabyte-nvidia-chips-malaysia/",
            entity="Nvidia",
            category="CONTROVERSY",
            urgency="CRITICAL",
            source="The Decoder",
            keys=("url:decoder-smuggling", "event:nvidia-smuggling"),
            published_at=NOW - timedelta(minutes=4),
            summary=(
                "Server maker Gigabyte confirmed the restricted Blackwell systems were shipped through an "
                "authorized Malaysian distributor in compliance with export controls before resurfacing in Shanghai."
            ),
        )
        unrelated_nvidia = Alert(
            title="Nvidia launches Rubin Ultra rack architecture for cloud clusters",
            url="https://www.tomshardware.com/nvidia-rubin-ultra-rack",
            entity="Nvidia",
            category="PRODUCT / CHIP",
            urgency="HIGH",
            source="Tom's Hardware",
            keys=("url:rubin-ultra", "event:nvidia-chip-rubin"),
            published_at=NOW - timedelta(minutes=2),
            summary=(
                "The Rubin Ultra rack doubles HBM4 memory bandwidth and cuts training power usage by 35% "
                "across hyperscale AI data centers starting next quarter."
            ),
        )
        empty_unrelated = Alert(
            title="Nvidia announces new quarterly dividend increase for shareholders",
            url="https://www.reuters.com/markets/nvidia-dividend-2026/",
            entity="Nvidia",
            category="GOVERNANCE",
            urgency="HIGH",
            source="Reuters",
            keys=("url:reuters-dividend", "event:nvidia-dividend"),
            published_at=NOW - timedelta(minutes=1),
            summary="",
        )

        fused = _fuse_sibling_summaries([reuters_winner, unrelated_nvidia, decoder_sibling, empty_unrelated])

        # Reuters winner keeps its headline & reuters.com click URL and inherits The Decoder's rich summary.
        self.assertEqual(fused[0].title, reuters_winner.title)
        self.assertEqual(fused[0].url, reuters_winner.url)
        self.assertEqual(fused[0].source, "Reuters")
        self.assertIn("authorized Malaysian distributor", fused[0].summary)
        body = _ntfy_body(fused[0])
        self.assertNotIn("\n", body)
        self.assertIn("Gigabyte (a server maker)", body)
        self.assertIn("Malaysian distributor", body)
        self.assertLessEqual(len(body), 320)

        # Unrelated Nvidia story (empty summary) does NOT inherit unrelated Rubin or Gigabyte summaries.
        self.assertEqual(fused[3].summary, "")

        # AWS Quick regression: even when AWS News has 161 chars of PR fluff, CNBC sibling's concrete facts fuse!
        aws_winner = Alert(
            title="AWS Quick's new AI-native productivity tools",
            url="https://aws.amazon.com/blogs/aws/aws-quick-productivity-tools/",
            entity="Amazon",
            category="PRODUCT / CHIP",
            urgency="HIGH",
            source="AWS News",
            keys=("url:aws-quick", "event:chip:aws-quick"),
            published_at=NOW - timedelta(minutes=2),
            summary=(
                "AWS Quick is excited to unveil new AI-native productivity tools designed to transform how teams "
                "collaborate and innovate faster across modern cloud workspaces today."
            ),
        )
        cnbc_sibling = Alert(
            title="Amazon's AWS adds tools to Quick productivity software to challenge Microsoft",
            url="https://www.cnbc.com/2026/11/29/amazon-aws-quick-office-tools.html",
            entity="Amazon",
            category="PRODUCT / CHIP",
            urgency="HIGH",
            source="CNBC",
            keys=("url:cnbc-quick", "event:chip:aws-quick"),
            published_at=NOW - timedelta(minutes=3),
            summary=(
                "Amazon launched AI-powered word processor, spreadsheet apps to challenge Microsoft 365 and Google Workspace."
            ),
        )
        aws_fused = _fuse_sibling_summaries([aws_winner, cnbc_sibling])
        self.assertIn("AI-powered word processor, spreadsheet apps to challenge Microsoft", aws_fused[0].summary)
        aws_body = _ntfy_body(aws_fused[0])
        self.assertNotIn("\n", aws_body)
        self.assertIn("AI-powered word processor, spreadsheet apps to challenge Microsoft", aws_body)
        self.assertNotIn("excited to unveil", aws_body)

        # Sibling headline fusion: even when CNBC sibling has an EMPTY summary, its concrete headline enriches AWS News!
        cnbc_empty_summary_sibling = replace(
            cnbc_sibling,
            title="Amazon unveils AI-powered word processor, spreadsheet apps to challenge Microsoft",
            summary="",
        )
        aws_headline_fused = _fuse_sibling_summaries([aws_winner, cnbc_empty_summary_sibling])
        aws_hl_body = _ntfy_body(aws_headline_fused[0])
        self.assertNotIn("\n", aws_hl_body)
        self.assertIn("Amazon unveils AI-powered word processor, spreadsheet apps to challenge Microsoft", aws_hl_body)
        self.assertNotIn("excited to unveil", aws_hl_body)

        # Token-similarity match (even with distinct event keys) also fuses sibling context.
        token_winner = Alert(
            title="Amazon prepares to sell Trainium AI chips externally to compete with Nvidia",
            url="https://www.reuters.com/technology/amazon-trainium-external-sales/",
            entity="Amazon",
            category="PRODUCT / CHIP",
            urgency="HIGH",
            source="Reuters",
            keys=("url:reuters-trainium",),
            published_at=NOW - timedelta(minutes=3),
            summary="",
        )
        token_sibling = Alert(
            title="Amazon prepares to sell Trainium AI chips externally against Nvidia",
            url="https://www.cnbc.com/2026/11/24/amazon-trainium-chips-external.html",
            entity="Amazon",
            category="PRODUCT / CHIP",
            urgency="HIGH",
            source="CNBC",
            keys=("url:cnbc-trainium",),
            published_at=NOW - timedelta(minutes=4),
            summary=(
                "AWS has pitched standalone Trainium3 server racks to enterprise buyers outside its cloud "
                "platform, marking a major shift in custom silicon commercialization."
            ),
        )
        token_fused = _fuse_sibling_summaries([token_winner, token_sibling])
        self.assertEqual(token_fused[0].url, token_winner.url)
        self.assertIn("standalone Trainium3 server racks", token_fused[0].summary)

    def test_riverlane_empty_reuters_summary_weaves_inline_startup_gloss_via_fetch_entity_gloss(self):
        riverlane = Alert(
            title="Nvidia-backed UK quantum start-up Riverlane valued at $1.2 billion",
            url="https://www.reuters.com/technology/riverlane-quantum-valuation-2026/",
            entity="Nvidia",
            category="FUNDING",
            urgency="HIGH",
            source="Reuters",
            keys=("url:reuters-riverlane",),
            published_at=NOW - timedelta(minutes=2),
            summary="",
        )
        self.notifier.channels.return_value = ("ntfy",)
        with patch(
            "bot._sources.fetch_entity_gloss",
            return_value="builds quantum error-correction software",
            create=True,
        ) as mock_gloss:
            delivered, errors = deliver([riverlane], self.settings, self.notifier, NOW, False)
        self.assertEqual((delivered, errors), (1, 0))
        mock_gloss.assert_called_once_with("Riverlane", domain_hint="Nvidia", timeout=3.0)
        sent_alert = self.notifier.send.call_args.args[1]
        body = _ntfy_body(sent_alert)
        self.assertEqual(
            body,
            "Nvidia-backed UK quantum start-up Riverlane (which builds quantum error-correction software) valued at $1.2 billion",
        )
        self.assertNotIn("\n", body)
        self.assertLessEqual(len(body), 320)

    def test_collect_wires_thread_safe_http_cache_and_logs_degraded_health(self):
        seen_caches = []

        def fake_get_sources(_settings, *, http_cache=None):
            seen_caches.append(http_cache)
            return [
                ("ok-source", lambda _now: [STORY]),
                ("bad-1", lambda _now: (_ for _ in ()).throw(RuntimeError("boom-1"))),
                ("bad-2", lambda _now: (_ for _ in ()).throw(RuntimeError("boom-2"))),
            ]

        fake_get = Mock(return_value=("etag-1", "Wed, 24 Nov 2026 12:00:00 GMT"))
        fake_set = Mock()
        with (
            patch("bot.get_sources", new=fake_get_sources),
            patch.object(AlertState, "get_feed_cache", fake_get, create=True),
            patch.object(AlertState, "set_feed_cache", fake_set, create=True),
            self.assertLogs("phone-alerts", level="WARNING") as logs,
        ):
            _, successes, total = collect(self.settings, NOW, dry_run=False)
            self.assertEqual((successes, total), (1, 3))
            live_cache = seen_caches[-1]
            self.assertIsNotNone(live_cache)
            self.assertEqual(live_cache.get_feed_cache("https://example.com/feed.xml"), ("etag-1", "Wed, 24 Nov 2026 12:00:00 GMT"))
            live_cache.set_feed_cache("https://example.com/feed.xml", "etag-2", None, NOW)
            fake_set.assert_called_once()

            collect(self.settings, NOW, dry_run=True)
            self.assertIsNone(seen_caches[-1])

        self.assertIn("Source health degraded: only 1/3 sources succeeded.", "\n".join(logs.output))

    def test_pointer_post_uses_the_linked_article_and_drops_a_bare_pointer(self):
        article = (
            "Anthropic rolled out newer Opus Next and Sonnet Next checkpoints to testers, "
            "while a new chart shows an internal model scoring 186.3 against Fable 5.2. "
            "Testers say the newest Opus Next checkpoint is the strongest one yet."
        )
        post = Candidate(
            title=(
                "More outputs below "
                "https://www.testingcatalog.com/anthropic-tests-new-opus-next-and-sonnet-next-checkpoints/"
            ),
            url="https://x.com/testingcatalog/status/1",
            source="X: AI Leak & Release Trackers",
            kind="social",
            published_at=NOW - timedelta(minutes=5),
            account="testingcatalog",
            verified=True,
        )
        with patch("bot._fetch_article_summary", return_value=article):
            explained = _candidate_alerts([post], self.settings, NOW)
        self.assertEqual(len(explained), 1)
        self.assertIn("Opus Next", explained[0].title)
        self.assertNotIn("More outputs below", explained[0].title)
        self.assertIn("testingcatalog.com", explained[0].url)
        self.assertIn("strongest one yet", explained[0].summary)

        flashback = (
            "Anthropic rolled out newer Opus Next and Sonnet Next checkpoints to testers, "
            "while a new chart shows an internal model scoring 186.3 against Fable 5.2. "
            "Early on December 2, tester Legit reported that stealth testing had ended the night before."
        )
        with patch("bot._fetch_article_summary", return_value=flashback):
            current = _candidate_alerts([post], self.settings, NOW)
        self.assertEqual(len(current), 1)
        self.assertIn("186.3", current[0].title)
        self.assertEqual(current[0].summary, "")

        bare = _candidate_alerts([post], self.settings, NOW)
        self.assertEqual(bare, [])


class EditorSendLogTests(unittest.TestCase):
    def test_send_log_names_the_headline_so_repeats_can_be_audited(self):
        import bot
        alert = Alert(title="Huawei unveils Ascend 950 AI chip.  Rivals Nvidia H20 in China",
                      url="https://example.com/a", entity="Huawei", category="CHIPS", urgency="HIGH",
                      source="Reuters", keys=("url:a",))
        notifier = Mock()
        notifier.channels.return_value = ["ntfy"]
        with self.assertLogs("phone-alerts", level="INFO") as logs:
            self.assertEqual(bot._send_editor_alert(alert, notifier), "sent")
        self.assertIn("ntfy accepted CHIPS for Huawei: Huawei unveils Ascend 950 AI chip. Rivals Nvidia", logs.output[0])
