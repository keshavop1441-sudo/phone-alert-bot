import json
import os
import tempfile
import unittest
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import requests
from requests import Response

from config import (
    DEFAULT_ENABLED_ENTITIES,
    ENTITIES,
    ENTITY_INPUT_ALIASES,
    SOCIAL_ACCOUNTS,
    ConfigurationError,
    Settings,
)
from sources import (
    AI_PRODUCT_TRIGGER_TERMS,
    CHIP_INFRA_TRIGGER_TERMS,
    COMPANY_CATALYST_NEWS_GROUPS,
    NEWS_GROUP_QUERIES,
    NEWS_TRIGGER_TERMS,
    OFFICIAL_FEEDS,
    OFFICIAL_MACRO_FEEDS,
    OFFICIAL_MIRROR_FEEDS,
    SOCIAL_NEWS_GROUPS,
    fetch_earnings_schedule,
    fetch_finnhub_earnings,
    fetch_google_news,
    fetch_google_news_social,
    fetch_hugging_face,
    fetch_issuer_calls,
    fetch_major_incidents,
    fetch_official_rss,
    fetch_rss_bridge,
    fetch_sec_atom,
    fetch_sec_company,
    fetch_usage_announcements,
    fetch_x_api,
    get_sources,
)

NOW = datetime(2026, 11, 24, 12, tzinfo=UTC)
PUBDATE = "Tue, 24 Nov 2026 11:30:00 GMT"


def response(body, url="https://example.com/feed", content_type="application/xml"):
    result = Response()
    result.status_code = 200
    result.url = url
    result.headers["Content-Type"] = content_type
    result._content = body.encode("utf-8")
    return result


def json_response(payload):
    return response(json.dumps(payload), content_type="application/json")


def rss(entries):
    return '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>' + entries + "</channel></rss>"


class SourceTests(unittest.TestCase):
    def test_sec_atom_matches_cik_and_submissions_match_accession(self):
        index = "https://www.sec.gov/Archives/edgar/data/1045810/000104581026000090/0001045810-26-000090-index.htm"
        atom = f"""<feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <id>urn:tag:sec.gov,2008:accession-number=0001045810-26-000090</id>
            <title>8-K - NVIDIA CORP (0001045810) (Filer)</title>
            <summary type="html">&lt;b&gt;Item 5.02&lt;/b&gt;&lt;br/&gt;Item 9.01</summary>
            <updated>2026-11-24T09:30:00Z</updated><link href="{index}"/>
          </entry>
          <entry>
            <id>0002145371-26-000001</id><title>8-K - Other company</title>
            <link href="https://www.sec.gov/Archives/edgar/data/2145371/000214537126000001/0002145371-26-000001-index.htm"/>
          </entry></feed>"""
        json_body = {"filings": {"recent": {
            "form": ["8-K", "4"], "accessionNumber": ["0001045810-26-000090", "0001045810-26-000091"],
            "acceptanceDateTime": ["2026-11-24T09:30:00.000Z", "2026-11-24T10:30:00.000Z"],
            "items": ["5.02,9.01", ""],
        }}}
        with patch("sources._get", side_effect=[response(atom), json_response(json_body)]) as get:
            atom_items = fetch_sec_atom(NOW, timeout=2, user_agent="Test contact@example.org")
            json_items = fetch_sec_company(NOW, ticker="NVDA", cik=1045810, timeout=2, user_agent="Test contact@example.org")
        self.assertEqual(len(atom_items), 1)
        self.assertEqual(len(json_items), 1)
        self.assertEqual(atom_items[0].external_id, json_items[0].external_id)
        self.assertEqual(atom_items[0].entity, "Nvidia")
        self.assertEqual(atom_items[0].published_at, json_items[0].published_at)
        self.assertIn("Item 5.02", atom_items[0].summary)
        self.assertIn("Item 5.02", json_items[0].summary)
        for request in get.call_args_list:
            self.assertEqual(request.kwargs["headers"]["User-Agent"], "Test contact@example.org")
            self.assertTrue(request.kwargs["sec"])

    def test_foreign_issuer_filings_require_a_material_document_match(self):
        filings = {"filings": {"recent": {
            "form": ["6-K", "6-K", "6-K"],
            "accessionNumber": ["0001104659-26-130757", "0001104659-26-130115", "0001104659-26-124859"],
            "acceptanceDateTime": ["2026-11-24T09:30:00Z", "2026-11-24T08:30:00Z", "2026-11-23T09:30:00Z"],
            "items": ["", "", ""], "primaryDocument": ["one.htm", "two.htm", "three.htm"],
        }}}
        routine = response("<p>Grant of Awards Pursuant to the 2024 Plan</p>")
        results = response("<p>Announcement of the September Quarter 2026 Results</p>")
        with patch("sources._get", side_effect=[json_response(filings), routine, results]) as get:
            result, = fetch_sec_company(
                NOW, ticker="BABA", cik=1577552, timeout=2, user_agent="Test contact@example.org",
            )
        self.assertEqual(result.title, "Alibaba reports quarterly results (Form 6-K)")
        self.assertEqual(result.external_id, "sec:0001104659-26-130115")
        self.assertTrue(result.url.endswith("/two.htm"))
        self.assertEqual(get.call_count, 3)

    def test_google_news_keeps_story_link_and_removes_publication_suffix(self):
        xml = rss(f"""<item><title>Intel appoints CFO - Reuters</title><guid>unique-id</guid>
            <link>https://news.google.com/rss/articles/XYZ</link>
            <source url="https://www.reuters.com/">Reuters</source>
            <description>Intel appoints CFO Reuters</description><pubDate>{PUBDATE}</pubDate></item>""")
        with patch("sources._get", return_value=response(xml)) as get:
            item, = fetch_google_news(NOW, group="Intel", query='"Intel"', timeout=2)
        self.assertEqual(item.title, "Intel appoints CFO")
        self.assertEqual(item.source, "Reuters")
        self.assertEqual(item.url, "https://news.google.com/rss/articles/XYZ")
        self.assertFalse(item.verified)
        self.assertIn("when:1d", get.call_args.kwargs["params"]["q"])

    def test_hugging_face_requires_publisher_and_weight_artifact_tag(self):
        models = [
            {"id": "Qwen/Qwen3.5", "tags": ["safetensors"], "createdAt": "2026-11-24T10:00:00Z"},
            {"id": "unaffiliated/Qwen3.5", "tags": ["safetensors"], "createdAt": "2026-11-24T10:00:00Z"},
            {"id": "Qwen/Readme", "tags": [], "createdAt": "2026-11-24T10:00:00Z"},
            {"id": "Qwen/Disabled", "tags": ["pytorch"], "createdAt": "2026-11-24T10:00:00Z", "disabled": True},
        ]
        with patch("sources._get", return_value=json_response(models)):
            model, = fetch_hugging_face(NOW, org="Qwen", entity="Alibaba", timeout=2)
        self.assertEqual(model.external_id, "hf:qwen/qwen3.5")
        self.assertTrue(model.verified)
        self.assertEqual(model.published_at, NOW - timedelta(hours=2))

    def test_bridge_accepts_only_attributable_original_status_links(self):
        xml = rss(f"""<item><title>We reset your free tier usage quota</title>
            <link>https://mirror.example/OpenAIDevs/status/123#fragment</link><pubDate>{PUBDATE}</pubDate></item>
            <item><title>RT @unrelated: We removed free quotas</title>
            <link>https://x.com/OpenAIDevs/status/124</link><pubDate>{PUBDATE}</pubDate></item>
            <item><title>Impersonation</title>
            <link>https://x.com/Other/status/125</link><pubDate>{PUBDATE}</pubDate></item>""")
        with patch("sources._get", return_value=response(xml, "https://mirror.example/OpenAIDevs/rss")):
            item, = fetch_rss_bridge(NOW, platform="x", account="openaidevs",
                                     url="https://mirror.example/OpenAIDevs/rss", timeout=2)
        self.assertEqual(item.url, "https://x.com/OpenAIDevs/status/123")
        self.assertEqual(item.external_id, "x:123")
        self.assertTrue(item.verified)
        self.assertEqual(item.account, "openaidevs")

    def test_truth_bridge_requires_truth_social_post_link(self):
        xml = rss(f"""<item><title>Tariffs effective tomorrow</title>
            <link>https://truthsocial.com/@realDonaldTrump/posts/126</link><pubDate>{PUBDATE}</pubDate></item>""")
        with patch("sources._get", return_value=response(xml)):
            item, = fetch_rss_bridge(NOW, platform="truth", account="realdonaldtrump",
                                     url="https://example.com/feed", timeout=2)
        self.assertEqual(item.entity, "Donald Trump")
        self.assertEqual(item.external_id, "truth:126")

    def test_x_api_uses_verified_author_and_long_post_text(self):
        payload = {"data": [
            {"author_id": "1", "id": "123", "created_at": "2026-11-24T11:30:00Z",
             "text": "Short", "note_tweet": {"text": "Full free-tier update"}},
            {"author_id": "2", "id": "456", "created_at": "2026-11-24T11:30:00Z", "text": "Other author"},
        ], "includes": {"users": [{"id": "1", "username": "OpenAIDevs"}, {"id": "2", "username": "other"}]}}
        with patch("sources._get", return_value=json_response(payload)):
            item, = fetch_x_api(NOW, token="test", accounts=("openaidevs",), timeout=2)
        self.assertEqual(item.url, "https://x.com/openaidevs/status/123")
        self.assertEqual(item.title, "Full free-tier update")

    def test_finnhub_market_session_does_not_create_an_exact_time(self):
        body = {"earningsCalendar": [
            {"symbol": "GOOG", "date": "2026-11-25", "hour": "amc", "year": 2026, "quarter": 4},
            {"symbol": "NOTWATCHED", "date": "2026-11-25", "hour": "bmo"},
            {"symbol": "MSFT", "date": "bad"},
        ]}
        with patch("sources._get", return_value=json_response(body)) as get:
            event, = fetch_finnhub_earnings(NOW, key="test", timeout=2)
        self.assertEqual(event.ticker, "GOOGL")
        self.assertEqual(event.timing, "amc")
        self.assertEqual(event.period, "FY2026 Q4")
        self.assertIsNone(event.starts_at)
        self.assertNotIn("token", get.call_args.kwargs["params"])

    def test_issuer_calendar_skips_conference_and_preserves_wall_clock_time(self):
        feed_url = "https://investor.nvidia.com/rss/event.aspx"
        page_url = "https://investor.nvidia.com/next-results"
        feed = response(rss(f"""<item><title>11/25/2026 : NVIDIA Financial Results</title>
            <link>{page_url}</link></item>
            <item><title>Tech conference</title><link>https://investor.nvidia.com/other</link></item>"""), feed_url)
        page = response('<a href="/DownloadICal.aspx?id=1883&amp;platform=iCal">Calendar</a>', page_url)
        ical = response('BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nDTSTART;TZID="America/New_York":20261125T170000\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n')
        with patch("sources._get", side_effect=[feed, page, ical]) as get:
            event, = fetch_issuer_calls(NOW, ticker="NVDA", feed_url=feed_url, timeout=2)
        self.assertEqual(event.timing, "call")
        self.assertEqual(event.starts_at.hour, 17)
        self.assertEqual(event.starts_at.utcoffset(), timedelta(hours=-5))
        self.assertEqual(get.call_count, 3)

    def test_exact_schedule_requires_explicit_timezone_and_preserves_local_date(self):
        with tempfile.TemporaryDirectory() as directory:
            schedule = Path(directory, "earnings.json")
            schedule.write_text(json.dumps({"events": [
                {"ticker": "NVDA", "starts_at": "2026-11-25T20:00:00-05:00",
                 "url": "https://investor.nvidia.com/", "period": "FY27 Q4", "event_type": "call"},
                {"ticker": "MSFT", "starts_at": "2026-11-25T16:00:00", "url": "https://example.com"},
            ]}), encoding="utf-8")
            with self.assertLogs("sources", level="WARNING"):
                event, = fetch_earnings_schedule(NOW, path=schedule)
        self.assertEqual(event.date, date(2026, 11, 25))
        self.assertEqual(event.starts_at.utcoffset(), timedelta(hours=-5))
        self.assertEqual(event.timing, "call")
        self.assertEqual(event.period, "FY27 Q4")

    def test_usage_tracker_retrieves_original_antigravity_and_codex_announcements(self):
        now = datetime(2026, 11, 26, 8, 30, tzinfo=UTC)
        notices = (
            (
                "Antigravity usage notices", "_mohansolo", "Alphabet / Google", "2125851902009311306",
                "2026-11-26T07:19:24Z",
                "Resetting Gemini quota for all Antigravity users for Thanksgiving!",
            ),
            (
                "Codex usage notices", "thsottiaux", "OpenAI", "2125784147889393806",
                "2026-11-26T02:50:10Z",
                "Comparing to last week, you will reach your limits 40% faster on GPT-6.2 Astra and 25% faster on Sol.",
            ),
        )
        for name, account, entity, post_id, stamp, body in notices:
            with self.subTest(account=account):
                url = f"https://x.com/{account}/status/{post_id}"
                event = {"lifecycle": "confirmed", "evidence": [
                    {"sourceUrl": f"https://unrelated.example/{account}/status/123", "publishedAt": stamp},
                    {"sourceUrl": url, "publishedAt": stamp},
                    {"sourceUrl": f"https://x.com/{account}/status/999", "publishedAt": stamp},
                ]}
                post = {"id": post_id, "url": url, "author": {"screen_name": account}, "text": body}
                with (
                    patch("sources._usage_tracker_cache", {}),
                    patch("sources._get", side_effect=[
                        json_response({"events": [event, event]}), json_response({"tweet": post}),
                    ]) as get,
                ):
                    alerts = fetch_usage_announcements(
                        now, name=name, url="https://nextreset.org/api/v1/events.json", account=account,
                        timeout=10, window_minutes=360,
                    )
                self.assertEqual(get.call_count, 2)
                get.assert_called_with(f"https://api.fxtwitter.com/{account}/status/{post_id}", 4)
                self.assertEqual(len(alerts), 1)
                candidate = alerts[0]
                self.assertEqual(candidate.title, body)
                self.assertEqual(candidate.summary, body)
                self.assertEqual(candidate.source, f"{name}: X @{account} via NextReset")
                self.assertEqual(candidate.published_at, datetime.fromisoformat(stamp))
                self.assertEqual((candidate.account, candidate.entity, candidate.url), (account, entity, url))
                self.assertEqual((candidate.kind, candidate.external_id, candidate.verified), ("social", f"x:{post_id}", True))

    def test_usage_tracker_skips_old_events_and_bounds_post_mirror_errors(self):
        account = "thsottiaux"
        tracker = "https://nextreset.org/api/v1/events.json"

        def event(post_id, age):
            return {"lifecycle": "confirmed", "evidence": [{
                "sourceUrl": f"https://twitter.com/{account}/status/{post_id}",
                "publishedAt": (NOW - timedelta(minutes=age)).isoformat(),
            }]}

        post = {
            "id": "200", "url": f"https://x.com/{account}/status/200",
            "author": {"screen_name": "unrelated"}, "text": "Banked reset is online.",
        }
        with (
            patch("sources._usage_tracker_cache", {}),
            patch("sources._get", side_effect=[
                json_response({"events": [event(400, 500), event(100, 2), event(200, 1), event(300, 3)]}),
                json_response({"tweet": post}), requests.Timeout(),
            ]) as get,
            self.assertLogs("sources", level="WARNING"),
            self.assertRaises(requests.Timeout),
        ):
            fetch_usage_announcements(
                NOW, name="Codex usage notices", url=tracker, account=account, timeout=10, window_minutes=360,
            )
        self.assertEqual([call.args[0] for call in get.call_args_list], [
            tracker, f"https://api.fxtwitter.com/{account}/status/200",
            f"https://api.fxtwitter.com/{account}/status/100",
        ])

    def test_usage_tracker_snapshots_are_separate_and_reused_for_five_minutes(self):
        feeds = dict(get_sources(Settings()))
        with (
            patch("sources._usage_tracker_cache", {}),
            patch("sources.time.monotonic", return_value=1000) as monotonic,
            patch("sources._get", return_value=json_response({"events": []})) as get,
        ):
            for elapsed in (0, 180, 300):
                monotonic.return_value = 1000 + elapsed
                for name in ("Codex usage notices", "Antigravity usage notices"):
                    self.assertEqual(feeds[name](NOW + timedelta(seconds=elapsed)), [])
                self.assertEqual(get.call_count, 4 if elapsed == 300 else 2)
        self.assertEqual(len({call.args[0] for call in get.call_args_list}), 2)

    def test_get_sources_scopes_to_enabled_entities(self):
        names = {name for name, _ in get_sources(Settings(sec_user_agent="Test test@example.org"))}
        for name in (
            "Amazon News", "AWS News", "Samsung Newsroom",
            "Federal Reserve Monetary Policy", "BLS Consumer Price Index",
            "Google Gemini Blog", "Nvidia Blog", "Nvidia Investor Press Releases",
            "Meta Newsroom", "Meta Investor Press Releases", "Microsoft Blog",
            "Micron Press Releases", "SK Hynix Newsroom",
            "Anthropic News", "Anthropic Research", "Anthropic Engineering",
            "Hugging Face: zai-org", "SEC Submissions: AMZN",
            "Google News: Jim Cramer", "Google News: Michael Burry",
            "Google News: Donald Trump", "Google News: US Inflation", "Google News: Fed Rate",
            "Google News: AI Policy", "BEA Personal Income and Outlays", "OpenAI Status", "Claude Status",
            "X: Google DeepMind & AI Studio", "X: Google AI Leaders",
            "X: OpenAI",
            "X: Thinking Machines Lab", "X: Anthropic & Claude Code",
            "X: Nvidia", "X: DeepSeek", "X: Alibaba / Qwen", "X: Moonshot AI",
            "X: Zhipu AI", "X: Meta AI", "X: Microsoft",
            "X: Jim Cramer", "X: Michael Burry", "Truth Social @realDonaldTrump",
        ):
            self.assertIn(name, names)
        self.assertNotIn("X: OpenAI Official & Execs", names)
        self.assertNotIn("X: OpenAI Product & Research", names)
        self.assertNotIn("Qwen3 Releases", names)
        self.assertIn("SEC Submissions: ANT", names)
        self.assertNotIn("SEC Submissions: WDC", names)
        self.assertNotIn("SEC Submissions: TSM", names)
        self.assertNotIn("SEC Submissions: AVGO", names)

    def test_config_thinking_machines_handles_defaults_and_ntfy_channel(self):
        self.assertIn("Thinking Machines Lab", ENTITIES)
        self.assertIn("Thinking Machines Lab", DEFAULT_ENABLED_ENTITIES)
        self.assertIn("AI Policy", DEFAULT_ENABLED_ENTITIES)
        self.assertEqual(len(DEFAULT_ENABLED_ENTITIES), 24)
        for alias in ("thinking machines", "thinking machines lab", "thinking mind", "thinkymachines", "mira murati"):
            self.assertEqual(ENTITY_INPUT_ALIASES[alias], "Thinking Machines Lab")
        self.assertEqual(Settings().news_max_age_minutes, 360)
        self.assertEqual(len(SOCIAL_ACCOUNTS), 38)
        for handle, entity in (
            ("_mohansolo", "Alphabet / Google"),
            ("thsottiaux", "OpenAI"),
            ("_catwu", "OpenAI"),
            ("thinkymachines", "Thinking Machines Lab"),
            ("miramurati", "Thinking Machines Lab"),
            ("johnschulman2", "Thinking Machines Lab"),
            ("bcherny", "Anthropic"),
            ("trq212", "OpenAI"),
            ("zai_org", "Zhipu AI"),
            ("michaeljburry", "Michael Burry"),
        ):
            self.assertEqual(SOCIAL_ACCOUNTS[handle], entity)
        grouped_handles = {
            handle.lower()
            for _, _, _, accounts in SOCIAL_NEWS_GROUPS
            for handle in accounts
        }
        self.assertEqual(grouped_handles, set(SOCIAL_ACCOUNTS))
        self.assertIn(
            ("Thinking Machines Lab", '"Thinking Machines Lab" OR "Mira Murati"'),
            NEWS_GROUP_QUERIES["US AI labs"],
        )
        with patch.dict(os.environ, {"NOTIFY_CHANNEL": "ntfy", "NTFY_URL": "https://ntfy.sh/test-topic"}, clear=True):
            settings = Settings.from_env(mode="run", dry_run=True)
        self.assertEqual(settings.notification_channels, ("ntfy",))
        bridges = [
            {"platform": "x", "account": "openai", "url": f"https://bridge.example/{i}"}
            for i in range(25)
        ]
        with patch.dict(os.environ, {"BRIDGE_FEEDS_JSON": json.dumps(bridges)}, clear=True):
            settings = Settings.from_env(mode="run", dry_run=True)
        self.assertEqual(len(settings.bridges), 25)
        too_many = bridges * 5
        with patch.dict(os.environ, {"BRIDGE_FEEDS_JSON": json.dumps(too_many)}, clear=True):
            with self.assertRaises(ConfigurationError):
                Settings.from_env(mode="run", dry_run=True)

    def test_status_filters_minor_resolved_and_future_incidents(self):
        first = {
            "id": "broad-service-incident",
            "name": "Widespread errors across Claude Code and the Claude API",
            "created_at": NOW.isoformat(),
            "status": "identified",
            "impact": "major",
            "shortlink": "https://unused.example/shortlink",
        }
        rows = [
            first,
            {**first, "id": "small", "impact": "minor"},
            {**first, "id": "closed", "status": "resolved"},
            {**first, "id": "future", "created_at": (NOW + timedelta(hours=1)).isoformat()},
        ]
        url = "https://status.claude.com/api/v2/incidents.json"
        with patch("sources._get", return_value=json_response({"incidents": rows})) as get:
            alert, = fetch_major_incidents(NOW, name="Claude Status", url=url, entity="Anthropic", timeout=10)
        get.assert_called_once_with(url, 5)
        self.assertEqual((alert.kind, alert.entity, alert.summary), ("status", "Anthropic", "major"))
        self.assertTrue(alert.verified)
        self.assertEqual(alert.url, "https://status.claude.com/incidents/broad-service-incident")

    def test_mirror_feeds_are_unverified_while_official_feeds_are_verified(self):
        xml = rss(f"""<item><title>Anthropic launches Claude Sonnet 5</title>
            <link>https://www.anthropic.com/news/claude-5</link><pubDate>{PUBDATE}</pubDate></item>""")
        with patch("sources._get", return_value=response(xml)):
            official, = fetch_official_rss(NOW, name="Google Gemini Blog", url="https://blog.google/products/gemini/rss/", entity="Alphabet / Google", timeout=2)
            mirror, = fetch_official_rss(NOW, name="Anthropic News", url=OFFICIAL_MIRROR_FEEDS[0][1], entity="Anthropic", timeout=2, verified=False)
        self.assertTrue(official.verified)
        self.assertFalse(mirror.verified)
        self.assertEqual(len(OFFICIAL_MIRROR_FEEDS), 3)
        self.assertGreaterEqual(len(OFFICIAL_FEEDS) + len(OFFICIAL_MACRO_FEEDS), 22)
        self.assertNotIn("Qwen3 Releases", {name for name, _, _ in OFFICIAL_FEEDS})

    def test_google_news_social_filters_replies_retweets_and_retries_429(self):
        xml = rss(f"""
            <item><title>Today we're launching Claude Code MCP support - X</title><guid>g1</guid>
                <link>https://news.google.com/rss/articles/A1</link>
                <source url="https://x.com">X</source><pubDate>{PUBDATE}</pubDate></item>
            <item><title>@someone thanks for the feedback! - X</title><guid>g2</guid>
                <link>https://news.google.com/rss/articles/A2</link>
                <source url="https://x.com">X</source><pubDate>{PUBDATE}</pubDate></item>
            <item><title>RT @other: Retweeted post - X</title><guid>g3</guid>
                <link>https://news.google.com/rss/articles/A3</link>
                <source url="https://x.com">X</source><pubDate>{PUBDATE}</pubDate></item>
        """)
        rate_limited = Response()
        rate_limited.status_code = 429
        http_429 = requests.HTTPError(response=rate_limited)
        with (
            patch("sources._pace_gnews"),
            patch("sources._cooldown_gnews") as cooldown,
            patch("sources.random.uniform", return_value=0.25),
            patch("sources.time.sleep") as sleep,
            patch("sources._get", side_effect=[http_429, response(xml)]) as get,
        ):
            items = fetch_google_news_social(
                NOW, group="Anthropic & Claude Code", entity="Anthropic",
                platform="x", accounts=("anthropicai", "bcherny"), timeout=2,
            )
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].title, "Today we're launching Claude Code MCP support")
        self.assertEqual(items[0].kind, "social")
        self.assertEqual(items[0].entity, "Anthropic")
        self.assertEqual(items[0].source, "X: Anthropic & Claude Code")
        self.assertEqual(items[0].account, "")
        self.assertTrue(items[0].verified)
        self.assertEqual(get.call_count, 2)
        cooldown.assert_called_once_with()
        sleep.assert_called_once_with(1.75)
        self.assertEqual(
            get.call_args.kwargs["params"]["q"],
            "(site:x.com/anthropicai/status OR site:x.com/bcherny/status) when:1d",
        )

    def test_anthropic_release_notes_promotes_summary_sentence_to_title(self):
        xml = rss(f"""
            <item>
                <title>Claude Platform release notes — November 25, 2026</title>
                <link>https://platform.claude.com/docs/en/release-notes/2026-11-25</link>
                <description>&lt;p&gt;November 25, 2026.&lt;/p&gt;&lt;p&gt;We've launched Claude Fable 5.2, our latest flagship model. See docs for details.&lt;/p&gt;</description>
                <pubDate>{PUBDATE}</pubDate>
            </item>
            <item>
                <title>Claude Platform release notes — November 24, 2026</title>
                <link>https://platform.claude.com/docs/en/release-notes/2026-11-24</link>
                <description>&lt;p&gt;Fast mode is now generally available for the Messages API at $16 USD per MTok.&lt;/p&gt;</description>
                <pubDate>{PUBDATE}</pubDate>
            </item>
            <item>
                <title>Claude Platform release notes — November 23, 2026</title>
                <link>https://platform.claude.com/docs/en/release-notes/2026-11-23</link>
                <description></description>
                <pubDate>{PUBDATE}</pubDate>
            </item>
        """)
        with patch("sources._get", return_value=response(xml)):
            items = fetch_official_rss(
                NOW, name="Anthropic Release Notes",
                url="https://platform.claude.com/docs/en/release-notes/feed.xml",
                entity="Anthropic", timeout=2,
            )
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0].title, "We've launched Claude Fable 5.2, our latest flagship model.")
        self.assertEqual(
            items[1].title,
            "Claude Platform: Fast mode is now generally available for the Messages API at $16 USD per MTok.",
        )
        self.assertEqual(items[2].title, "Claude Platform release notes — November 23, 2026")

    def test_gnews_retries_429_5xx_timeout_and_updates_adaptive_cooldown(self):
        import sources as src

        xml = rss(f"""<item><title>Nvidia unveils Rubin GPU - Reuters</title><guid>r1</guid>
            <link>https://news.google.com/rss/articles/R1</link>
            <source url="https://www.reuters.com/">Reuters</source><pubDate>{PUBDATE}</pubDate></item>""")

        def http_err(code):
            resp = Response()
            resp.status_code = code
            return requests.HTTPError(response=resp)

        with (
            patch("sources._pace_gnews"),
            patch("sources.random.uniform", side_effect=[0.1, 0.2, 0.3]),
            patch("sources.time.sleep") as sleep,
            patch("sources.time.monotonic", return_value=100.0),
            patch("sources._get", side_effect=[http_err(429), http_err(503), requests.Timeout(), response(xml)]) as get,
        ):
            src._gnews_next = 0.0
            items = fetch_google_news(NOW, group="Nvidia", query='"Nvidia"', timeout=2)
            self.assertEqual(src._gnews_next, 103.0)
        self.assertEqual(len(items), 1)
        self.assertEqual(get.call_count, 4)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1.6, 3.2, 6.3])

        with (
            patch("sources._pace_gnews"),
            patch("sources._cooldown_gnews"),
            patch("sources.random.uniform", return_value=0.0),
            patch("sources.time.sleep") as sleep,
            patch("sources._get", side_effect=[http_err(429)] * 4) as get,
        ):
            with self.assertRaises(requests.HTTPError):
                fetch_google_news(NOW, group="Nvidia", query='"Nvidia"', timeout=2)
        self.assertEqual(get.call_count, 4)
        self.assertEqual(sleep.call_count, 3)

        with (
            patch("sources._pace_gnews"),
            patch("sources.time.sleep") as sleep,
            patch("sources._get", side_effect=http_err(404)) as get,
        ):
            with self.assertRaises(requests.HTTPError):
                fetch_google_news(NOW, group="Nvidia", query='"Nvidia"', timeout=2)
        self.assertEqual(get.call_count, 1)
        sleep.assert_not_called()

    def test_openai_social_group_consolidated_with_trq212(self):
        openai_groups = [entry for entry in SOCIAL_NEWS_GROUPS if entry[1] == "OpenAI"]
        self.assertEqual(len(openai_groups), 1)
        self.assertEqual(
            set(openai_groups[0][3]),
            {"openai", "openaidevs", "sama", "gdb", "thsottiaux", "markchen90", "_catwu", "trq212"},
        )
        anthropic_groups = [entry for entry in SOCIAL_NEWS_GROUPS if entry[1] == "Anthropic"]
        self.assertEqual(len(anthropic_groups), 1)
        self.assertNotIn("trq212", anthropic_groups[0][3])

    def test_google_news_social_truth_social_formatting(self):
        xml = rss(f"""<item><title>New semiconductor tariffs start tomorrow - Truth Social</title><guid>t1</guid>
            <link>https://news.google.com/rss/articles/T1</link>
            <source url="https://truthsocial.com">Truth Social</source><pubDate>{PUBDATE}</pubDate></item>""")
        with patch("sources._pace_gnews"), patch("sources._get", return_value=response(xml)) as get:
            item, = fetch_google_news_social(
                NOW, group="Donald Trump", entity="Donald Trump",
                platform="truth", accounts=("realDonaldTrump",), timeout=2,
            )
        self.assertEqual(item.title, "New semiconductor tariffs start tomorrow")
        self.assertEqual(item.source, "Truth Social @realDonaldTrump")
        self.assertEqual(item.account, "realdonaldtrump")
        self.assertEqual(item.entity, "Donald Trump")
        self.assertTrue(item.verified)
        self.assertEqual(
            get.call_args.kwargs["params"]["q"],
            "site:truthsocial.com/@realDonaldTrump/posts when:1d",
        )

    def test_x_api_chunks_large_account_list_and_uses_window_minutes(self):
        all_handles = tuple(SOCIAL_ACCOUNTS)
        empty = json_response({"data": [], "includes": {"users": []}})
        with patch("sources._get", return_value=empty) as get:
            fetch_x_api(NOW, token="test", accounts=all_handles, timeout=2, window_minutes=120)
        self.assertGreaterEqual(get.call_count, 2)
        for call in get.call_args_list:
            query = call.kwargs["params"]["query"]
            self.assertLessEqual(len(query), 512)
            self.assertEqual(call.kwargs["params"]["start_time"], "2026-11-24T10:00:00Z")

    def test_issuer_calendar_handles_invalid_date_prefix(self):
        feed_url = "https://investor.nvidia.com/rss/event.aspx"
        page_url = "https://investor.nvidia.com/next-results"
        feed = response(rss(f"""<item><title>99/99/2026 : NVIDIA Financial Results</title>
            <link>{page_url}</link></item>"""), feed_url)
        page = response('<a href="/DownloadICal.aspx?id=1883">Calendar</a>', page_url)
        ical = response('BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nDTSTART;TZID="America/New_York":20261125T170000\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n')
        with patch("sources._get", side_effect=[feed, page, ical]):
            event, = fetch_issuer_calls(NOW, ticker="NVDA", feed_url=feed_url, timeout=2)
        self.assertEqual(event.ticker, "NVDA")

    def test_deep_company_query_coverage_and_catalyst_groups(self):
        names = {name for name, _ in get_sources(Settings())}
        for expected in (
            "Google News: Nvidia",
            "Google News: Microsoft",
            "Google News: Meta",
            "Google News: AMD",
            "Google News: Intel",
            "Google News: SK Hynix",
            "Google News: OpenAI",
            "Google News: DeepSeek and Alibaba",
            "Google News: Moonshot and Zhipu",
            "Google News: Semiconductors & AI Chips",
            "Google News: Memory & Foundry",
            "Google News: Cloud & AI Products",
            "Google News: AI Labs Releases & Funding",
            "Google News: AI Tool Usage",
            "Antigravity usage notices",
            "Codex usage notices",
        ):
            self.assertIn(expected, names)
        for term in ("acquires", "partnership", "funding", "valuation", "IPO", "layoffs", "outage"):
            self.assertIn(term, NEWS_TRIGGER_TERMS)
        for term in ("Blackwell", "Rubin", "HBM4", "2nm", "Trainium", "MI350", "NAND", "DRAM", "capex"):
            self.assertIn(term, CHIP_INFRA_TRIGGER_TERMS)
        for term in ("launches", "unveils", "Claude", "Gemini", "GPT", "Codex", "Qwen", "DeepSeek", "Kimi", "GLM", "Inkling"):
            self.assertIn(term, AI_PRODUCT_TRIGGER_TERMS)
        covered_companies = {
            entity
            for entries in NEWS_GROUP_QUERIES.values()
            for entity, _ in entries
        }
        for company in DEFAULT_ENABLED_ENTITIES:
            if company not in {"Jim Cramer", "Michael Burry", "Donald Trump", "US Inflation", "Fed Rate", "AI Policy"}:
                self.assertIn(company, covered_companies)
        self.assertEqual(len(COMPANY_CATALYST_NEWS_GROUPS), 5)


if __name__ == "__main__":
    unittest.main()
