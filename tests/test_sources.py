import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import requests
import sources
from requests import Response

from config import (
    AI_TRACKER_ACCOUNTS,
    BRAND_SOCIAL_ACCOUNTS,
    DEFAULT_ENABLED_ENTITIES,
    ENTITIES,
    ENTITY_INPUT_ALIASES,
    SOCIAL_ACCOUNTS,
    SPEAKER_LABELS,
    ConfigurationError,
    Settings,
)
from sources import (
    AI_PRODUCT_TRIGGER_TERMS,
    AI_USAGE_TRIGGER_TERMS,
    ARTICLE_SUMMARY_MAX_PARAGRAPHS,
    ARTICLE_SUMMARY_POOL_MAX_CHARS,
    CHIP_INFRA_TRIGGER_TERMS,
    COMPANY_CATALYST_NEWS_GROUPS,
    GOOGLE_NEWS_GAP_SECONDS,
    MACRO_AND_VOICE_NEWS_GROUPS,
    NEWS_GROUP_QUERIES,
    NEWS_TRIGGER_TERMS,
    OFFICIAL_FEEDS,
    OFFICIAL_MACRO_FEEDS,
    OFFICIAL_MIRROR_FEEDS,
    REUTERS_NEWS_GROUPS,
    RUNTIME_CACHE_MAX_ENTRIES,
    SOCIAL_NEWS_GROUPS,
    TIER1_DIRECT_FEEDS,
    clear_runtime_caches,
    decode_google_news_url,
    enrich_x_post,
    fetch_article_summary,
    fetch_earnings_schedule,
    fetch_entity_gloss,
    fetch_finnhub_earnings,
    fetch_gcp_status,
    fetch_gemini_changelog,
    fetch_google_news,
    fetch_google_news_social,
    fetch_hacker_news,
    fetch_hugging_face,
    fetch_issuer_calls,
    fetch_major_incidents,
    fetch_official_rss,
    TRENDFORCE_DRAM_URL,
    TRENDFORCE_PRESS_URL,
    _trendforce_price_candidates,
    fetch_trendforce_press,
    fetch_trendforce_prices,
    fetch_rss_bridge,
    fetch_sec_atom,
    fetch_sec_company,
    fetch_usage_announcements,
    fetch_x_api,
    get_sources,
)
from state import AlertState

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
    def setUp(self):
        clear_runtime_caches()

    def tearDown(self):
        clear_runtime_caches()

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

    def test_x_bridge_uses_post_id_time_when_feed_time_is_wrong_or_missing(self):
        # 1111111111111111111 was posted in 2019; a bridge that stamps fetch time must not make it new.
        xml = rss(f"""<item><title>Old post resurfaced by the bridge</title>
            <link>https://x.com/OpenAIDevs/status/1111111111111111111</link><pubDate>{PUBDATE}</pubDate></item>
            <item><title>Post without a feed time</title>
            <link>https://x.com/OpenAIDevs/status/2125784147889393806</link></item>""")
        with patch("sources._get", return_value=response(xml)):
            old, undated = fetch_rss_bridge(NOW, platform="x", account="openaidevs",
                                            url="https://example.com/feed", timeout=2)
        self.assertEqual(old.published_at.year, 2019)
        self.assertEqual(undated.published_at, datetime(2026, 11, 26, 2, 50, 10, 673000, tzinfo=UTC))

    def test_usage_tracker_does_not_make_an_old_post_look_new(self):
        account = "thsottiaux"
        event = {"lifecycle": "confirmed", "evidence": [{
            "sourceUrl": f"https://x.com/{account}/status/1111111111111111111",
            "publishedAt": (NOW - timedelta(minutes=5)).isoformat(),
        }]}
        with (
            patch("sources._usage_tracker_cache", {}),
            patch("sources._get", side_effect=[json_response({"events": [event]})]) as get,
        ):
            alerts = fetch_usage_announcements(
                NOW, name="Codex usage notices", url="https://nextreset.org/api/v1/events.json",
                account=account, timeout=10, window_minutes=360,
            )
        self.assertEqual(alerts, [])
        self.assertEqual(get.call_count, 1)

    def test_usage_tracker_reads_a_scheduled_reset_announcement(self):
        account = "thsottiaux"
        post_id = "2134162240869916889"
        stamp = "2026-12-19T05:41:43Z"
        url = f"https://x.com/{account}/status/{post_id}"
        body = "OK fine. Reset landing tomorrow by 4pm PST. Merry GPT-6.3 Astra."
        event = {"lifecycle": "scheduled", "evidence": [{"sourceUrl": url, "publishedAt": stamp}]}
        skipped = {"lifecycle": "expired_unconfirmed", "evidence": [{
            "sourceUrl": f"https://x.com/{account}/status/2131602423676641488",
            "publishedAt": stamp,
        }]}
        post = {"id": post_id, "url": url, "author": {"screen_name": account}, "text": body}
        now = datetime(2026, 12, 19, 9, 11, tzinfo=UTC)
        with (
            patch("sources._usage_tracker_cache", {}),
            patch("sources._get", side_effect=[
                json_response({"events": [event, skipped]}), json_response({"tweet": post}),
            ]) as get,
        ):
            alerts = fetch_usage_announcements(
                now, name="Codex usage notices", url="https://nextreset.org/api/v1/events.json",
                account=account, timeout=10, window_minutes=360,
            )
        self.assertEqual(get.call_count, 2)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].title, body)
        self.assertEqual(alerts[0].url, url)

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
        adapters = get_sources(Settings(sec_user_agent="Test test@example.org"))
        names = {name for name, _ in adapters}
        for name in (
            "AWS News", "Samsung Newsroom: Semiconductors", "Samsung Newsroom: Corporate",
            "Federal Reserve Monetary Policy", "BLS Consumer Price Index",
            "BLS Producer Price Index", "BEA Personal Income and Outlays",
            "Google Gemini Blog", "Nvidia Press Releases",
            "Meta Investor Press Releases", "Microsoft Blog",
            "Micron Press Releases", "SK Hynix Newsroom",
            "Anthropic News", "Anthropic Research",
            "OpenAI Status", "Claude Status", "Google Cloud Status",
            "Gemini API Changelog", "Hacker News",
            "CNBC Tech", "WSJ Tech", "FT Tech",
            "Bloomberg Tech", "SCMP Tech", "TestingCatalog", "SemiAnalysis",
            "Hugging Face: zai-org", "SEC Submissions: AMZN",
            "Google News: Reuters: Tech, AI & Chips",
            "Google News: Reuters: Macro, Trump & Policy",
            "Google News: Chips & Semiconductors",
            "Google News: Memory & Foundry",
            "Google News: Hyperscalers & Cloud",
            "Google News: US AI Labs",
            "Google News: China AI Labs",
            "Google News: AI Leaks, Resets & Controversies",
            "Google News: Burry & Cramer",
            "Google News: Trump & AI Policy",
            "Google News: Inflation & Fed",
            "X: Google & DeepMind",
            "X: OpenAI",
            "X: Anthropic & Thinking Machines",
            "X: AI Leak & Release Trackers",
            "X: Chips, Asia AI & Voices",
            "Truth Social @realDonaldTrump",
            "TrendForce DRAM prices",
            "TrendForce NAND prices",
            "TrendForce Press Center",
        ):
            self.assertIn(name, names)
        self.assertNotIn("X: OpenAI Official & Execs", names)
        self.assertNotIn("X: OpenAI Product & Research", names)
        self.assertNotIn("Qwen3 Releases", names)
        self.assertIn("SEC Submissions: ANT", names)
        self.assertNotIn("SEC Submissions: WDC", names)
        self.assertNotIn("SEC Submissions: TSM", names)
        self.assertNotIn("SEC Submissions: AVGO", names)

        # Verify Google News adapters are scheduled after non-Google-News adapters and total <= 18.
        is_gnews = [
            name.startswith(("Google News:", "X:", "Truth Social "))
            for name, _ in adapters
        ]
        first_gnews = is_gnews.index(True)
        self.assertTrue(all(is_gnews[first_gnews:]))
        self.assertEqual(sum(is_gnews), 17)

    def test_config_thinking_machines_handles_defaults_and_ntfy_channel(self):
        self.assertIn("Thinking Machines Lab", ENTITIES)
        self.assertIn("Thinking Machines Lab", DEFAULT_ENABLED_ENTITIES)
        self.assertIn("AI Policy", DEFAULT_ENABLED_ENTITIES)
        self.assertEqual(len(DEFAULT_ENABLED_ENTITIES), 25)
        self.assertIn("Memory Prices", DEFAULT_ENABLED_ENTITIES)
        self.assertEqual(ENTITY_INPUT_ALIASES["memory prices"], "Memory Prices")
        for alias in ("thinking machines", "thinking machines lab", "thinking mind", "thinkymachines", "mira murati"):
            self.assertEqual(ENTITY_INPUT_ALIASES[alias], "Thinking Machines Lab")
        self.assertEqual(Settings().news_max_age_minutes, 360)
        self.assertEqual(Settings().fetch_workers, 12)
        self.assertEqual(
            AI_TRACKER_ACCOUNTS,
            frozenset({"testingcatalog", "legit_api", "btibor91", "scaling01", "kimmonismus"}),
        )
        self.assertNotIn("chubby", AI_TRACKER_ACCOUNTS)
        self.assertEqual(len(SOCIAL_ACCOUNTS), 38)
        for handle, entity in (
            ("_mohansolo", "Alphabet / Google"),
            ("barret_zoph", "Alphabet / Google"),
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
        self.assertTrue(AI_TRACKER_ACCOUNTS.issubset(grouped_handles))
        self.assertEqual(len(SOCIAL_NEWS_GROUPS), 6)
        self.assertIn(
            ("Thinking Machines Lab", '"Thinking Machines Lab" OR "Mira Murati"'),
            NEWS_GROUP_QUERIES["US AI Labs"],
        )
        with (
            patch("config.load_dotenv"),
            patch.dict(os.environ, {"NOTIFY_CHANNEL": "ntfy", "NTFY_URL": "https://ntfy.sh/test-topic"}, clear=True),
        ):
            settings = Settings.from_env(mode="run", dry_run=True)
        self.assertEqual(settings.notification_channels, ("ntfy",))
        self.assertEqual(settings.fetch_workers, 12)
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
        self.assertEqual(len(OFFICIAL_MIRROR_FEEDS), 2)
        self.assertGreaterEqual(len(OFFICIAL_FEEDS) + len(OFFICIAL_MACRO_FEEDS), 20)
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
        anthropic_tml = [entry for entry in SOCIAL_NEWS_GROUPS if entry[0] == "Anthropic & Thinking Machines"]
        self.assertEqual(len(anthropic_tml), 1)
        self.assertEqual(anthropic_tml[0][1], "")
        self.assertNotIn("trq212", anthropic_tml[0][3])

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
            "Google News: Reuters: Tech, AI & Chips",
            "Google News: Reuters: Macro, Trump & Policy",
            "Google News: Chips & Semiconductors",
            "Google News: Memory & Foundry",
            "Google News: Hyperscalers & Cloud",
            "Google News: US AI Labs",
            "Google News: China AI Labs",
            "Google News: AI Leaks, Resets & Controversies",
            "Google News: Burry & Cramer",
            "Google News: Trump & AI Policy",
            "Google News: Inflation & Fed",
            "Antigravity usage notices",
            "Codex usage notices",
        ):
            self.assertIn(expected, names)
        for term in ("acquires", "partnership", "funding", "valuation", "IPO", "layoffs", "outage", "leaked", "whistleblower"):
            self.assertIn(term, NEWS_TRIGGER_TERMS)
        for term in ("Blackwell", "Rubin", "HBM4", "2nm", "Trainium", "MI350", "NAND", "DRAM", "capex", "smuggled"):
            self.assertIn(term, CHIP_INFRA_TRIGGER_TERMS)
        for term in ("launches", "unveils", "Claude", "Gemini", "GPT", "Codex", "Qwen", "DeepSeek", "Kimi", "GLM", "Inkling", "leaked"):
            self.assertIn(term, AI_PRODUCT_TRIGGER_TERMS)
        for term in ("quota reset", "extra usage", "bonus credits", "leaked", "unreleased", "whistleblower", "sabotage"):
            self.assertIn(term, AI_USAGE_TRIGGER_TERMS)
        covered_companies = {
            entity
            for entries in NEWS_GROUP_QUERIES.values()
            for entity, _ in entries
        }
        for company in DEFAULT_ENABLED_ENTITIES:
            if company not in {
                "Jim Cramer", "Michael Burry", "Donald Trump", "US Inflation", "Fed Rate",
                "AI Policy", "Memory Prices",
            }:
                self.assertIn(company, covered_companies)
        self.assertEqual(len(REUTERS_NEWS_GROUPS), 2)
        self.assertEqual(len(NEWS_GROUP_QUERIES), 5)
        self.assertEqual(len(COMPANY_CATALYST_NEWS_GROUPS), 1)
        self.assertEqual(len(MACRO_AND_VOICE_NEWS_GROUPS), 3)
        self.assertEqual(GOOGLE_NEWS_GAP_SECONDS, 0.45)

    def test_decode_google_news_url_decodes_fbv4je_and_handles_errors(self):
        direct = "https://www.reuters.com/technology/story-123"
        self.assertEqual(decode_google_news_url(direct), direct)

        gnews_url = "https://news.google.com/rss/articles/CBMiTESTTOKEN123?oc=5"
        html_page = response(
            '<div data-n-a-sg="SIG_VALUE" data-n-a-ts="1795800000"></div>',
            "https://news.google.com/rss/articles/CBMiTESTTOKEN123",
            content_type="text/html",
        )
        inner = json.dumps(["garturlres", "https://x.com/thsottiaux/status/2125784147889393806", 1])
        batch_body = ")]}'\n\n" + json.dumps([["wrb.fr", "Fbv4je", inner, None, None, None, "generic"]])
        batch_resp = response(batch_body, "https://news.google.com/_/DotsSplashUi/data/batchexecute", content_type="application/json")

        with (
            patch("sources._get", return_value=html_page) as mock_get,
            patch("sources._post", return_value=batch_resp) as mock_post,
        ):
            decoded = decode_google_news_url(gnews_url, timeout=5.0)

        self.assertEqual(decoded, "https://x.com/thsottiaux/status/2125784147889393806")
        self.assertEqual(mock_get.call_args.args[0], "https://news.google.com/rss/articles/CBMiTESTTOKEN123")
        self.assertIn("Mozilla/5.0", mock_get.call_args.kwargs["headers"]["User-Agent"])
        self.assertEqual(mock_post.call_args.args[0], "https://news.google.com/_/DotsSplashUi/data/batchexecute")
        self.assertIn("Fbv4je", mock_post.call_args.kwargs["data"]["f.req"])
        self.assertIn("SIG_VALUE", mock_post.call_args.kwargs["data"]["f.req"])

        # Network or parse errors return original URL cleanly without raising.
        clear_runtime_caches()
        with patch("sources._get", side_effect=requests.Timeout()):
            self.assertEqual(decode_google_news_url(gnews_url), gnews_url)
        with patch("sources._get", return_value=response("<html>no attrs</html>", content_type="text/html")):
            self.assertEqual(decode_google_news_url(gnews_url), gnews_url)

    def test_enrich_x_post_primary_fxtwitter_and_oembed_fallback(self):
        self.assertIsNone(enrich_x_post("https://www.reuters.com/tech/article"))

        fx_payload = {
            "tweet": {
                "id": "2125784147889393806",
                "text": "Full untruncated note_tweet explaining the GPT-6.2 usage allowance change in detail.",
                "created_at": "Thu Nov 26 02:50:10 +0000 2026",
                "author": {"screen_name": "thsottiaux", "name": "Tibo"},
            }
        }
        with patch("sources._get", return_value=json_response(fx_payload)) as mock_get:
            info = enrich_x_post("https://twitter.com/thsottiaux/status/2125784147889393806", timeout=6.0)
        mock_get.assert_called_once_with("https://api.fxtwitter.com/thsottiaux/status/2125784147889393806", 6.0)
        self.assertIsNotNone(info)
        self.assertEqual(info["handle"], "thsottiaux")
        self.assertEqual(info["author"], "Tibo")
        self.assertIn("Full untruncated note_tweet", info["text"])
        self.assertEqual(info["created_at"], datetime(2026, 11, 26, 2, 50, 10, tzinfo=UTC))
        self.assertEqual(info["url"], "https://x.com/thsottiaux/status/2125784147889393806")

        # Fallback to oEmbed when fxtwitter fails.
        clear_runtime_caches()
        oembed_payload = {
            "author_name": "Tibo",
            "author_url": "https://twitter.com/thsottiaux",
            "html": (
                '<blockquote class="twitter-tweet"><p lang="en" dir="ltr">We reset usage limits today.'
                '<br><br>Details on GPT-6.2.</p>&mdash; Tibo (@thsottiaux) '
                '<a href="https://x.com/thsottiaux/status/2125784147889393806">November 26, 2026</a></blockquote>'
            ),
        }
        with patch("sources._get", side_effect=[requests.Timeout(), json_response(oembed_payload)]) as mock_get:
            fallback = enrich_x_post("https://x.com/thsottiaux/status/2125784147889393806", timeout=5.0)
        self.assertEqual(mock_get.call_count, 2)
        self.assertEqual(mock_get.call_args.args[0], "https://publish.twitter.com/oembed")
        self.assertEqual(fallback["handle"], "thsottiaux")
        self.assertEqual(fallback["author"], "Tibo")
        self.assertEqual(fallback["text"], "We reset usage limits today. Details on GPT-6.2.")
        self.assertIsNone(fallback["created_at"])
        self.assertEqual(fallback["url"], "https://x.com/thsottiaux/status/2125784147889393806")

        # Media URLs (/photo/1, /video/1) canonicalize to /status/<id>.
        for suffix in ("/photo/1", "/video/1"):
            clear_runtime_caches()
            media_payload = {
                "tweet": {
                    "id": "2126406628249575466",
                    "text": "Spotted new Claude Opus 5.5 endpoint in API telemetry.",
                    "created_at": "Fri Nov 27 18:10:00 +0000 2026",
                    "author": {"screen_name": "btibor91", "name": "Tibor Blaho"},
                }
            }
            with patch("sources._get", return_value=json_response(media_payload)) as mock_get:
                media_info = enrich_x_post(
                    f"https://x.com/btibor91/status/2126406628249575466{suffix}", timeout=5.0,
                )
            mock_get.assert_called_once_with("https://api.fxtwitter.com/btibor91/status/2126406628249575466", 5.0)
            self.assertIsNotNone(media_info)
            self.assertEqual(media_info["handle"], "btibor91")
            self.assertEqual(media_info["url"], "https://x.com/btibor91/status/2126406628249575466")

        # Total failure returns None without raising.
        clear_runtime_caches()
        with patch("sources._get", side_effect=[requests.Timeout(), requests.ConnectionError()]):
            self.assertIsNone(enrich_x_post("https://x.com/thsottiaux/status/2125784147889393806"))

    def test_enrich_x_post_preserves_quote_and_article_preview_fields(self):
        fx_payload = {
            "tweet": {
                "id": "2126500000000000099",
                "text": "Visual creation has joined the Nemotron family! It pairs a new image model with reasoning controls.",
                "created_at": "Sun Nov 29 12:00:00 +0000 2026",
                "author": {"screen_name": "nvidiaai", "name": "NVIDIA AI"},
                "quote": {
                    "author": {"screen_name": "Kongkong"},
                    "text": "Demo of Nemotron-Labs-VisualCreation generating architectural schematics in real time.",
                },
                "article": {
                    "preview_text": "Read the full technical overview of Nemotron-Labs-VisualCreation benchmarks.",
                },
            }
        }
        with patch("sources._get", return_value=json_response(fx_payload)):
            info = enrich_x_post("https://x.com/nvidiaai/status/2126500000000000099", timeout=5.0)
        self.assertIsNotNone(info)
        self.assertEqual(info["quote_author"], "Kongkong")
        self.assertIn("generating architectural schematics", info["quote_text"])
        self.assertIn("technical overview", info["article_preview"])

        # Missing quote/article and oEmbed fallback both default new keys to "".
        clear_runtime_caches()
        oembed_payload = {
            "author_name": "NVIDIA AI",
            "author_url": "https://x.com/nvidiaai",
            "html": '<blockquote class="twitter-tweet"><p>Nemotron update launched.</p></blockquote>',
        }
        with patch("sources._get", side_effect=[requests.Timeout(), json_response(oembed_payload)]):
            fallback = enrich_x_post("https://x.com/nvidiaai/status/2126500000000000099", timeout=5.0)
        self.assertEqual(fallback["quote_author"], "")
        self.assertEqual(fallback["quote_text"], "")
        self.assertEqual(fallback["article_preview"], "")

    def test_fetch_article_summary_priority_jsonld_guard_paywall_skip_and_cap(self):
        import sources as src

        session = src._session()

        # 1. Paywall / social / wrapper hosts are skipped immediately with zero HTTP calls.
        with patch.object(session, "get") as mock_get:
            for skipped in (
                "https://www.reuters.com/technology/story-1",
                "https://www.wsj.com/tech/story-2",
                "https://www.ft.com/content/story-3",
                "https://www.bloomberg.com/news/story-4",
                "https://www.scmp.com/tech/story-5",
                "https://www.barrons.com/articles/story-6",
                "https://x.com/openai/status/12345",
                "https://twitter.com/openai/status/12345",
                "https://truthsocial.com/@realDonaldTrump/posts/123",
                "https://news.google.com/rss/articles/CBMiTEST",
            ):
                with self.subTest(skipped=skipped):
                    self.assertEqual(fetch_article_summary(skipped), "")
        mock_get.assert_not_called()

        # 2. og:description wins, strips URLs/boilerplate; boilerplate og falls back to meta description.
        og_html = (
            '<html><head>'
            '<meta property="og:description" content="OpenAI countersuit accuses Apple of pressuring hardware vendors to block rival AI apps. https://t.co/xyz The post OpenAI countersues appeared first on TechSite">'
            '<meta name="description" content="Fallback description that should not be used when og is valid.">'
            '</head><body><p>Body paragraph.</p></body></html>'
        )
        with patch.object(session, "get", return_value=response(og_html, "https://techsite.example/story", "text/html; charset=utf-8")) as mock_get:
            summary = fetch_article_summary("https://techsite.example/story", timeout=3.5)
        self.assertEqual(
            summary,
            "OpenAI countersuit accuses Apple of pressuring hardware vendors to block rival AI apps.",
        )
        self.assertTrue(mock_get.call_args.kwargs["stream"])
        self.assertIn("text/html", mock_get.call_args.kwargs["headers"]["Accept"])
        self.assertEqual(mock_get.call_args.kwargs["timeout"], 3.5)

        boilerplate_og_html = (
            '<html><head>'
            '<meta property="og:description" content="Read the latest tech news and breaking stories from TechSite.">'
            '<meta name="description" content="Google DeepCrossAttention delivers comparable model quality while running up to 3x faster in training. more…">'
            '</head></html>'
        )
        with patch.object(session, "get", return_value=response(boilerplate_og_html, "https://techsite.example/dca", "text/html")):
            summary = fetch_article_summary("https://techsite.example/dca")
        self.assertEqual(
            summary,
            "Google DeepCrossAttention delivers comparable model quality while running up to 3x faster in training.",
        )

        # 3. JSON-LD: NEVER extracts Person author bio; DOES extract NewsArticle/Article/BlogPosting.
        ld_person_only_html = (
            '<html><head><script type="application/ld+json">'
            + json.dumps({
                "@context": "https://schema.org",
                "@graph": [
                    {
                        "@type": "Person",
                        "name": "Jane Reporter",
                        "description": "Jane Reporter is a senior AI journalist covering Silicon Valley startups since 2018.",
                    },
                    {
                        "@type": "WebSite",
                        "description": "Independent news site covering artificial intelligence and chips daily.",
                    },
                ],
            })
            + '</script></head><body>'
            '<nav><p>Subscribe to our daily newsletter for exclusive AI coverage and events.</p></nav>'
            '<article><p>Anthropic denied allegations that Claude models intentionally sabotage benchmark evaluations during testing. [...]</p></article>'
            '</body></html>'
        )
        with patch.object(session, "get", return_value=response(ld_person_only_html, "https://the-decoder.example/a", "text/html")):
            summary = fetch_article_summary("https://the-decoder.example/a")
        self.assertNotIn("senior AI journalist", summary)
        self.assertNotIn("daily newsletter", summary)
        self.assertEqual(
            summary,
            "Anthropic denied allegations that Claude models intentionally sabotage benchmark evaluations during testing.",
        )

        ld_article_html = (
            '<html><head><script type="application/ld+json">'
            + json.dumps({
                "@context": "https://schema.org",
                "@graph": [
                    {
                        "@type": "Person",
                        "description": "Author bio that must never be returned as an article summary.",
                    },
                    {
                        "@type": ["Article", "NewsArticle"],
                        "description": "A third-party safety audit on DeepSeek V4 Pro flagged autonomous replication risks prior to launch.",
                    },
                ],
            })
            + '</script></head><body><p>Should not need paragraph fallback here.</p></body></html>'
        )
        with patch.object(session, "get", return_value=response(ld_article_html, "https://opennews.example/ds", "text/html")):
            summary = fetch_article_summary("https://opennews.example/ds")
        self.assertEqual(
            summary,
            "A third-party safety audit on DeepSeek V4 Pro flagged autonomous replication risks prior to launch.",
        )

        # 4. Enforces 300,000-byte read cap (allowing large 240KB articles like TechCrunch while stopping past 300KB).
        mid_240k = (
            "<html><body>" + ("x" * 235_000)
            + "<p>An independent study across 295 test sessions found no evidence of Claude sabotaging AI coding tasks.</p>"
            + "</body></html>"
        )
        with patch.object(session, "get", return_value=response(mid_240k, "https://techcrunch.example/story", "text/html")):
            self.assertIn("295 test sessions", fetch_article_summary("https://techcrunch.example/story"))

        huge_prefix = "<html><body>" + ("x" * 310_000) + "<p>Past cap paragraph that should never be read at all.</p></body></html>"
        with patch.object(session, "get", return_value=response(huge_prefix, "https://opennews.example/huge", "text/html")):
            self.assertEqual(fetch_article_summary("https://opennews.example/huge"), "")

        streamed_chunks = [
            b'<html><head><meta property="og:description" content="Streamed article summary explaining Gemini 4 Pro reasoning upgrades across enterprise clouds."></head><body>',
            b"a" * 200_000,
            b"b" * 200_000,
        ]
        stream_resp = Response()
        stream_resp.status_code = 200
        stream_resp.url = "https://opennews.example/stream"
        stream_resp.headers["Content-Type"] = "text/html; charset=utf-8"
        stream_resp._content_consumed = True
        with (
            patch.object(stream_resp, "iter_content", return_value=iter(streamed_chunks)),
            patch.object(session, "get", return_value=stream_resp),
        ):
            self.assertEqual(
                fetch_article_summary("https://opennews.example/stream"),
                "Streamed article summary explaining Gemini 4 Pro reasoning upgrades across enterprise clouds.",
            )

        with patch.object(session, "get", side_effect=requests.Timeout()):
            self.assertEqual(fetch_article_summary("https://opennews.example/timeout"), "")

        err_resp = Response()
        err_resp.status_code = 403
        err_resp.url = "https://opennews.example/blocked"
        with patch.object(session, "get", return_value=err_resp):
            self.assertEqual(fetch_article_summary("https://opennews.example/blocked"), "")

    def test_fetch_article_summary_rejects_author_bylines_and_github_issue_templates(self):
        import sources as src

        session = src._session()

        # 1. Author byline paragraphs (job-title list without sentence punctuation, or "By ...") are skipped
        # so fetch_article_summary advances to the real prose paragraph.
        research_blog_html = (
            "<html><body>"
            "<p>By Google Research AI Systems Team and Contributors</p>"
            "<p>Kyriakos Axiotis, Staff Research Scientist, and Thomas Fu, Principal Engineer, Google Research</p>"
            "<p>We present DeepCrossAttention (DCA), an architecture that enhances transformer networks "
            "to match quality up to 3x faster.</p>"
            "</body></html>"
        )
        with patch.object(
            session,
            "get",
            return_value=response(
                research_blog_html,
                "https://research.google/blog/supercharging-transformer-residual-connections/",
                "text/html; charset=utf-8",
            ),
        ):
            summary = fetch_article_summary(
                "https://research.google/blog/supercharging-transformer-residual-connections/"
            )
        self.assertNotIn("Staff Research Scientist", summary)
        self.assertNotIn("By Google Research", summary)
        self.assertEqual(
            summary,
            "We present DeepCrossAttention (DCA), an architecture that enhances transformer networks "
            "to match quality up to 3x faster.",
        )

        # 2. GitHub issue raw og:description stubs & issue-template metadata are rejected cleanly.
        gh_issue_url = "https://github.com/google-antigravity/antigravity-cli/issues/1890"
        gh_issue_html = (
            '<html><head>'
            '<meta property="og:description" content="Antigravity CLI Version 1.5.17 (regressed vs 1.5.16) '
            'Environment Context OS: Linux x86_64 (Fedora 45) Shell: bash Terminal Emulator: not applicable '
            '(reproduced via headless agy acp stdio client) Ru...">'
            '</head><body>'
            '<p>Environment Context OS: Linux x86_64 Shell: bash Steps to Reproduce: run agy acp.</p>'
            '</body></html>'
        )
        with patch.object(
            session,
            "get",
            return_value=response(gh_issue_html, gh_issue_url, "text/html; charset=utf-8"),
        ):
            self.assertEqual(fetch_article_summary(gh_issue_url), "")

        # Non-GitHub page with bug-report template og:description also falls back to clean prose.
        bug_report_html = (
            '<html><head>'
            '<meta property="og:description" content="Steps to Reproduce: OS: Linux x86_64 Shell: bash Terminal Emulator: kitty">'
            '</head><body>'
            '<p>A regression in the custom-agent handler caused quota metering to multiply token usage by four.</p>'
            '</body></html>'
        )
        with patch.object(
            session,
            "get",
            return_value=response(bug_report_html, "https://bugs.example/report/1", "text/html"),
        ):
            self.assertEqual(
                fetch_article_summary("https://bugs.example/report/1"),
                "A regression in the custom-agent handler caused quota metering to multiply token usage by four.",
            )

    def test_fetch_gemini_changelog_parses_markdown_sections(self):
        md = """# Release notes

## November 24, 2026  {% id="11-24-2026" %}

*   **Genie 4 (`genie-4`) generally available (GA)**: Released
    [Genie 4](/docs/models/genie-4) for real-time world generation.

*   **Tool retrieval (Preview)**: Load function schemas on demand.

## November 23, 2026  {% id="11-23-2026" %}

*   **Gemini 4 Neon (`gemini-4-neon`) generally available**: Frontier model launched.
"""
        resp = response(md, "https://aistudio.google.com/docs/changelog", content_type="text/markdown; charset=utf-8")
        with patch("sources._get", return_value=resp) as mock_get:
            items = fetch_gemini_changelog(NOW, timeout=8.0)
        mock_get.assert_called_once_with(
            "https://ai.google.dev/gemini-api/docs/changelog.md",
            8.0,
            headers={"Accept": "text/markdown, text/plain"},
        )
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0].title, "Genie 4 (genie-4) generally available (GA)")
        self.assertEqual(items[0].entity, "Alphabet / Google")
        self.assertEqual(items[0].source, "Gemini API Changelog")
        self.assertTrue(items[0].verified)
        self.assertEqual(items[0].published_at, datetime(2026, 11, 24, 12, 0, tzinfo=UTC))
        self.assertEqual(items[0].url, "https://ai.google.dev/gemini-api/docs/changelog#11-24-2026")
        self.assertEqual(items[1].title, "Gemini API: Tool retrieval (Preview)")
        self.assertEqual(items[2].published_at, datetime(2026, 11, 23, 23, 59, tzinfo=UTC))

    def test_gemini_changelog_entry_identity_survives_reordering(self):
        released = "* **Gemini 4 Live**: Released the model on the Gemini API."
        removed = "* **Gemini 4 Live**: Deprecated the older preview endpoint."
        heading = "## November 24, 2026\n\n"
        with patch("sources._get") as get:
            get.return_value.text = f"{heading}{released}\n{removed}"
            before = fetch_gemini_changelog(NOW)
            get.return_value.text = f"{heading}{removed}\n{released}"
            after = fetch_gemini_changelog(NOW)
        self.assertNotEqual(before[0].external_id, before[1].external_id)
        self.assertEqual([item.external_id for item in before], [item.external_id for item in reversed(after)])

    def test_fetch_hacker_news_maps_story_urls_and_timestamps(self):
        payload = {
            "hits": [
                {
                    "objectID": "50676723",
                    "title": "Claude sabotaging ML research tasks?",
                    "url": "https://example.org/claude-bench",
                    "created_at": "2026-11-24T11:15:00Z",
                    "points": 744,
                    "story_text": None,
                },
                {
                    "objectID": "50676724",
                    "title": "Ask HN: Gemini API rate limit reset",
                    "url": "",
                    "created_at": "2026-11-24T10:00:00Z",
                    "points": 180,
                    "story_text": "Anyone else seeing limits reset?",
                },
            ]
        }
        with patch("sources._get", return_value=json_response(payload)) as mock_get:
            items = fetch_hacker_news(NOW, timeout=6.0)
        self.assertEqual(mock_get.call_args.kwargs["params"]["numericFilters"], "points>120")
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].source, "Hacker News")
        self.assertEqual(items[0].kind, "news")
        self.assertFalse(items[0].verified)
        self.assertEqual(items[0].entity, "")
        self.assertEqual(items[0].url, "https://example.org/claude-bench")
        self.assertEqual(items[0].published_at, datetime(2026, 11, 24, 11, 15, tzinfo=UTC))
        self.assertEqual(items[0].external_id, "hn:50676723")
        self.assertEqual(items[1].url, "https://news.ycombinator.com/item?id=50676724")

    def test_fetch_gcp_status_keeps_active_outages_and_skips_resolved(self):
        atom = """<feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <id>tag:status.cloud.google.com,2026:outage-1</id>
            <title>SERVICE OUTAGE: Vertex AI and Gemini API elevated errors in us-central1</title>
            <updated>2026-11-24T11:45:00Z</updated>
            <link href="https://status.cloud.google.com/incidents/outage-1"/>
          </entry>
          <entry>
            <id>tag:status.cloud.google.com,2026:resolved-1</id>
            <title>RESOLVED: Multiple services were experiencing issues in europe-west2.</title>
            <updated>2026-11-24T11:30:00Z</updated>
            <link href="https://status.cloud.google.com/incidents/resolved-1"/>
          </entry>
        </feed>"""
        with patch("sources._get", return_value=response(atom)):
            items = fetch_gcp_status(NOW, timeout=10.0)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].kind, "status")
        self.assertEqual(items[0].entity, "Alphabet / Google")
        self.assertEqual(items[0].summary, "critical")
        self.assertTrue(items[0].verified)

    def test_source_list_drops_dead_junk_and_duplicate_feeds(self):
        """Audit 2026-12-13: these feeds were dead, mostly lifestyle/promo, or duplicated a better feed."""
        settings = Settings(sec_user_agent="Test test@example.org")
        names = {name for name, _ in get_sources(settings)}
        for removed in (
            "CNBC Mad Money",  # newest item dated 2017
            "WSJ US Business", "9to5Google", "BleepingComputer", "Wired AI",
            "Amazon News", "Meta Newsroom", "Nvidia Blog", "Google AI Blog",
            "Nvidia Investor Press Releases",  # same releases as Nvidia Press Releases
            "Anthropic Engineering", "Samsung Newsroom", "Hugging Face: nvidia",
        ):
            self.assertNotIn(removed, names)
        all_feeds = (
            [url for _, url, _ in OFFICIAL_FEEDS] + [url for _, url, _ in OFFICIAL_MACRO_FEEDS]
            + [url for _, url, _ in TIER1_DIRECT_FEEDS] + [url for _, url, _ in OFFICIAL_MIRROR_FEEDS]
        )
        self.assertEqual(len(all_feeds), len(set(all_feeds)))
        official = {name: (url, entity) for name, url, entity in OFFICIAL_FEEDS}
        self.assertEqual(
            official["Samsung Newsroom: Semiconductors"],
            ("https://news.samsung.com/global/category/products/semiconductors/feed", "Samsung"),
        )
        self.assertEqual(
            official["Samsung Newsroom: Corporate"],
            ("https://news.samsung.com/global/category/corporate/feed", "Samsung"),
        )
        self.assertNotIn("nvidia", sources.HF_ORGS)

    def test_tier1_direct_feeds_configuration_and_canonical_candidates(self):
        self.assertEqual(len(TIER1_DIRECT_FEEDS), 19)
        urls_by_name = {name: (url, publisher) for name, url, publisher in TIER1_DIRECT_FEEDS}
        self.assertEqual(urls_by_name["CNBC Tech"], ("https://www.cnbc.com/id/19854910/device/rss/rss.html", "CNBC"))
        self.assertEqual(urls_by_name["WSJ Tech"], ("https://feeds.content.dowjones.io/public/rss/RSSWSJD", "Wall Street Journal"))
        self.assertEqual(urls_by_name["SemiAnalysis"], ("https://newsletter.semianalysis.com/feed", "SemiAnalysis"))
        self.assertEqual(urls_by_name["TestingCatalog"], ("https://www.testingcatalog.com/rss/", "TestingCatalog"))
        for _, url, publisher in TIER1_DIRECT_FEEDS:
            self.assertNotIn("news.google.com", url)
            self.assertTrue(publisher)

        feeds = dict(get_sources(Settings()))
        xml = rss(f"""<item><title>Nvidia Rubin ramp accelerates</title>
            <link>https://www.cnbc.com/2026/11/24/nvidia-rubin.html</link>
            <pubDate>{PUBDATE}</pubDate></item>""")
        with patch("sources._get", return_value=response(xml)):
            item, = feeds["CNBC Tech"](NOW)
        self.assertEqual(item.source, "CNBC")
        self.assertEqual(item.entity, "")
        self.assertFalse(item.verified)
        self.assertEqual(item.url, "https://www.cnbc.com/2026/11/24/nvidia-rubin.html")

    def test_google_news_social_rejects_mid_title_reposted_entries(self):
        xml = rss(f"""
            <item><title>NVIDIA reposted - X</title><guid>r1</guid>
                <link>https://news.google.com/rss/articles/R1</link>
                <source url="https://x.com">X</source><pubDate>{PUBDATE}</pubDate></item>
            <item><title>Cassandra Unchained reposted - X</title><guid>r2</guid>
                <link>https://news.google.com/rss/articles/R2</link>
                <source url="https://x.com">X</source><pubDate>{PUBDATE}</pubDate></item>
            <item><title>Retweeted by someone - X</title><guid>r3</guid>
                <link>https://news.google.com/rss/articles/R3</link>
                <source url="https://x.com">X</source><pubDate>{PUBDATE}</pubDate></item>
            <item><title>Launching Rubin Ultra next quarter - X</title><guid>r4</guid>
                <link>https://news.google.com/rss/articles/R4</link>
                <source url="https://x.com">X</source><pubDate>{PUBDATE}</pubDate></item>
        """)
        with patch("sources._pace_gnews"), patch("sources._get", return_value=response(xml)):
            items = fetch_google_news_social(
                NOW, group="Chips, Asia AI & Voices", entity="",
                platform="x", accounts=("nvidia", "michaeljburry"), timeout=2,
            )
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].title, "Launching Rubin Ultra next quarter")

    def test_pooled_http_session_reused_and_preserves_auth_redirect_guard(self):
        import sources as src

        s1 = src._session()
        s2 = src._session()
        self.assertIs(s1, s2)
        adapter = s1.get_adapter("https://example.com")
        self.assertEqual(adapter._pool_connections, 16)
        self.assertEqual(adapter._pool_maxsize, 16)

        ok = response("{}", content_type="application/json")
        with patch.object(s1, "get", return_value=ok) as session_get:
            src._get("https://api.x.com/2/tweets", 5.0, headers={"Authorization": "Bearer secret"})
        session_get.assert_called_once()
        self.assertFalse(session_get.call_args.kwargs["allow_redirects"])
        self.assertEqual(session_get.call_args.kwargs["timeout"], 5.0)

    def test_get_streams_body_with_size_cap_and_total_deadline(self):
        import io

        import sources as src

        def streamed(body: bytes, status: int = 200) -> Response:
            result = Response()
            result.status_code = status
            result.url = "https://example.com/feed"
            result.raw = io.BytesIO(body)
            return result

        session = src._session()
        with patch.object(session, "get", return_value=streamed(b"<rss/>")) as session_get:
            got = src._get("https://example.com/feed", 5.0)
        self.assertTrue(session_get.call_args.kwargs["stream"])
        self.assertEqual(got.content, b"<rss/>")

        with patch.object(src, "HTTP_MAX_RESPONSE_BYTES", 100_000), \
                patch.object(session, "get", return_value=streamed(b"x" * 200_000)):
            with self.assertRaises(ValueError):
                src._get("https://example.com/huge", 5.0)

        clock = iter([0.0, 1000.0, 2000.0, 3000.0])
        with patch.object(src.time, "monotonic", side_effect=lambda: next(clock)), \
                patch.object(session, "get", return_value=streamed(b"y" * 10)):
            with self.assertRaises(requests.Timeout):
                src._get("https://example.com/slow", 5.0)

        with patch.object(session, "get", return_value=streamed(b"gone", status=404)):
            with self.assertRaises(requests.HTTPError) as caught:
                src._get("https://example.com/missing", 5.0)
        self.assertEqual(caught.exception.response.status_code, 404)

    def test_speaker_labels_and_brand_social_accounts_partition_social_accounts(self):
        self.assertEqual(set(SPEAKER_LABELS) & set(BRAND_SOCIAL_ACCOUNTS), set())
        self.assertEqual(set(SPEAKER_LABELS) | set(BRAND_SOCIAL_ACCOUNTS), set(SOCIAL_ACCOUNTS))
        self.assertEqual(SPEAKER_LABELS["_mohansolo"], "Varun Mohan")
        self.assertEqual(SPEAKER_LABELS["thsottiaux"], "Tibo (OpenAI)")
        self.assertEqual(SPEAKER_LABELS["bcherny"], "Boris Cherny")
        self.assertEqual(SPEAKER_LABELS["officiallogank"], "Logan Kilpatrick")
        self.assertIn("nvidiaai", BRAND_SOCIAL_ACCOUNTS)
        self.assertIn("openai", BRAND_SOCIAL_ACCOUNTS)
        self.assertIn("anthropicai", BRAND_SOCIAL_ACCOUNTS)

    def test_enrich_x_post_cleans_markdown_quote_prefixes_and_stray_tabs(self):
        fx_payload = {
            "tweet": {
                "id": "2126600000000000100",
                "text": (
                    "Google AI subscription support is coming to OpenClaw from December 2, it seems.\r\n\r\n"
                    "> Earlier this month, we've got some teasers, pointing to December 2 as a \"starting point\".\n"
                    ">\tBesides that,\twe know that Google AI sub support is in the works on Hermes as well."
                ),
                "created_at": "Sun Nov 29 14:00:00 +0000 2026",
                "author": {"screen_name": "testingcatalog", "name": "TestingCatalog"},
                "quote": {
                    "author": {"screen_name": "hermes_dev"},
                    "text": "&gt; Native\tGoogle AI subscription billing lands next week.",
                },
            }
        }
        with patch("sources._get", return_value=json_response(fx_payload)):
            info = enrich_x_post("https://x.com/testingcatalog/status/2126600000000000100", timeout=5.0)
        self.assertIsNotNone(info)
        self.assertNotIn("> ", info["text"])
        self.assertNotIn("\t", info["text"])
        self.assertNotIn("\r", info["text"])
        self.assertEqual(
            info["text"].splitlines(),
            [
                "Google AI subscription support is coming to OpenClaw from December 2, it seems.",
                "Earlier this month, we've got some teasers, pointing to December 2 as a \"starting point\".",
                "Besides that, we know that Google AI sub support is in the works on Hermes as well.",
            ],
        )
        self.assertEqual(info["quote_text"], "Native Google AI subscription billing lands next week.")

    def test_fetch_article_summary_collects_multi_paragraph_pool_and_github_issue_prose(self):
        import sources as src

        session = src._session()

        # 1. Multi-paragraph open article returns a richer clean pool (og + clean <p> paragraphs, <= 900c).
        multi_para_html = (
            "<html><head>"
            '<meta property="og:description" content="A major developer quota change is rolling out across Gemini API tiers this week.">'
            "</head><body>"
            "<p>By Staff Reporter</p>"
            "<p>Stay tuned for our upcoming developer livestream next month with more announcements.</p>"
            "<p>Google doubled the free daily request allowance from 1,000 to 2,000 requests after developers hit rate limits during peak workloads.</p>"
            "<p>The higher ceiling applies automatically to existing API keys without requiring paid billing activation.</p>"
            "</body></html>"
        )
        with patch.object(session, "get", return_value=response(multi_para_html, "https://openblog.example/gemini-quota", "text/html")):
            pool = fetch_article_summary("https://openblog.example/gemini-quota")
        self.assertLessEqual(len(pool), 1200)
        self.assertNotIn("By Staff Reporter", pool)
        self.assertIn("doubled the free daily request allowance from 1,000 to 2,000 requests", pool)
        self.assertIn("existing API keys without requiring paid billing activation", pool)

        # 2. GitHub issue HTML with template headers + real bug prose underneath extracts the real prose!
        gh_url = "https://github.com/google-antigravity/antigravity-cli/issues/1890"
        gh_prose_html = (
            "<html><head>"
            '<meta property="og:description" content="Antigravity CLI Version 1.5.17 Environment Context OS: Linux x86_64 Shell: bash">'
            "</head><body>"
            "<p>We read every piece of feedback, and take your input very seriously.</p>"
            "<h2>Environment Context</h2>"
            "<p>OS: Linux x86_64 (Fedora 45)<br>Shell: bash<br>CLI Version: 1.5.17</p>"
            "<h2>Steps to Reproduce</h2>"
            "<p>Run agy acp with custom-agent enabled in headless stdio mode.</p>"
            "<h2>Describe the bug</h2>"
            "<p>When running Google Antigravity via ACP with a custom-agent profile, each tool call is billed four times, exhausting user quota 4x faster than normal CLI sessions.</p>"
            "</body></html>"
        )
        with patch.object(session, "get", return_value=response(gh_prose_html, gh_url, "text/html; charset=utf-8")):
            gh_summary = fetch_article_summary(gh_url)
        self.assertNotIn("Environment Context", gh_summary)
        self.assertNotIn("Fedora 45", gh_summary)
        self.assertNotIn("We read every piece of feedback", gh_summary)
        self.assertIn("each tool call is billed four times, exhausting user quota 4x faster", gh_summary)

        # 3. GitHub React SSR embedded JSON markdown body also extracts clean prose under template headings.
        clear_runtime_caches()
        gh_react_md = (
            "## Environment Context\n"
            "OS: Linux x86_64\n"
            "Shell: bash\n\n"
            "## Actual Behavior\n"
            "The ACP custom-agent adapter counts cached prompt tokens four times per request, draining daily token limits 4x faster than expected.\n\n"
            "## Steps to Reproduce\n"
            "```bash\nagy acp --custom-agent test\n```"
        )
        gh_react_html = (
            "<html><head>"
            '<meta property="og:description" content="Environment Context OS: Linux x86_64 Shell: bash">'
            "</head><body>"
            f'<script type="application/json">{json.dumps({"payload": {"issue": {"body": gh_react_md}}})}</script>'
            "</body></html>"
        )
        with patch.object(session, "get", return_value=response(gh_react_html, gh_url, "text/html; charset=utf-8")):
            gh_react_summary = fetch_article_summary(gh_url)
        self.assertNotIn("Environment Context", gh_react_summary)
        self.assertIn("counts cached prompt tokens four times per request, draining daily token limits 4x faster", gh_react_summary)

        # 4. Bold **Summary** under "### Steps to Reproduce" AND "### Actual Behavior / Error Screenshots" both extract cleanly.
        clear_runtime_caches()
        gh_issue_1890_md = (
            "### Environment Context\n"
            "OS: Linux x86_64 (Fedora 45)\n"
            "Shell: bash\n\n"
            "### Steps to Reproduce\n\n"
            "**Summary**\n\n"
            "Starting in agy 1.5.17, running `agy acp --agent <custom-agent>` consumes exactly 4.00× "
            "Gemini weekly and 5-hour quota per token compared to default sessions.\n\n"
            "### Actual Behavior / Error Screenshots\n\n"
            "The ACP custom-agent bridge bills cached input tokens four times per turn even on short prompts.\n"
        )
        gh_issue_1890_html = (
            "<html><head>"
            '<meta property="og:description" content="Antigravity CLI Version 1.5.17 Environment Context OS: Linux x86_64 Shell: bash">'
            "</head><body>"
            f'<script type="application/json">{json.dumps({"payload": {"issue": {"body": gh_issue_1890_md}}})}</script>'
            "</body></html>"
        )
        with patch.object(session, "get", return_value=response(gh_issue_1890_html, gh_url, "text/html; charset=utf-8")):
            gh_1890_summary = fetch_article_summary(gh_url)
        self.assertNotIn("Fedora 45", gh_1890_summary)
        self.assertIn("consumes exactly 4.00× Gemini weekly and 5-hour quota per token", gh_1890_summary)
        self.assertIn("custom-agent", gh_1890_summary)
        self.assertIn("bills cached input tokens four times per turn", gh_1890_summary)

    def test_runtime_caches_deduplicate_decode_enrich_and_article_summary(self):
        import sources as src

        # 1. Google News URL decode cache avoids back-to-back network decodes for the same token.
        gnews_url_1 = "https://news.google.com/rss/articles/CBMiCACHETOKEN?oc=5"
        gnews_url_2 = "https://news.google.com/articles/CBMiCACHETOKEN"
        html_page = response(
            '<div data-n-a-sg="SIG_CACHE" data-n-a-ts="1795800000"></div>',
            "https://news.google.com/rss/articles/CBMiCACHETOKEN",
            content_type="text/html",
        )
        inner = json.dumps(["garturlres", "https://www.reuters.com/tech/cached-story", 1])
        batch_body = ")]}'\n\n" + json.dumps([["wrb.fr", "Fbv4je", inner, None, None, None, "generic"]])
        batch_resp = response(
            batch_body,
            "https://news.google.com/_/DotsSplashUi/data/batchexecute",
            content_type="application/json",
        )
        with (
            patch("sources._get", return_value=html_page) as mock_get,
            patch("sources._post", return_value=batch_resp) as mock_post,
        ):
            self.assertEqual(decode_google_news_url(gnews_url_1), "https://www.reuters.com/tech/cached-story")
            self.assertEqual(decode_google_news_url(gnews_url_2), "https://www.reuters.com/tech/cached-story")
        self.assertEqual(mock_get.call_count, 1)
        self.assertEqual(mock_post.call_count, 1)

        # 2. X enrichment cache deduplicates across x.com/twitter.com/media variants and returns a copy.
        fx_payload = {
            "tweet": {
                "id": "2126999999999999999",
                "text": "Gemini 4 Pro rate limits doubled for developer accounts.",
                "created_at": "Mon Nov 30 06:00:00 +0000 2026",
                "author": {"screen_name": "OfficialLoganK", "name": "Logan Kilpatrick"},
            }
        }
        with patch("sources._get", return_value=json_response(fx_payload)) as mock_get:
            first = enrich_x_post("https://twitter.com/OfficialLoganK/status/2126999999999999999")
            first["text"] = "mutated locally"
            second = enrich_x_post("https://x.com/officiallogank/status/2126999999999999999/photo/1")
        self.assertEqual(mock_get.call_count, 1)
        self.assertEqual(second["text"], "Gemini 4 Pro rate limits doubled for developer accounts.")

        # 3. Article summary cache deduplicates completed fetches while allowing retry after Timeout.
        session = src._session()
        article_url = "https://openblog.example/cached-article"
        article_html = (
            '<html><head><meta property="og:description" '
            'content="Anthropic reduced Claude API prompt caching prices by 50 percent across all tiers.">'
            "</head></html>"
        )
        with patch.object(session, "get", side_effect=requests.Timeout()) as mock_get:
            self.assertEqual(fetch_article_summary(article_url), "")
        self.assertEqual(mock_get.call_count, 1)
        with patch.object(
            session, "get", return_value=response(article_html, article_url, "text/html; charset=utf-8")
        ) as mock_get:
            first_summary = fetch_article_summary(article_url)
            second_summary = fetch_article_summary(article_url)
        self.assertEqual(mock_get.call_count, 1)
        self.assertEqual(first_summary, second_summary)
        self.assertIn("reduced Claude API prompt caching prices", first_summary)

        # 4. Cache size is bounded to RUNTIME_CACHE_MAX_ENTRIES and clear_runtime_caches resets all three.
        for i in range(RUNTIME_CACHE_MAX_ENTRIES + 10):
            src._cache_set(src._decoded_url_cache, f"tok-{i}", f"https://example.com/{i}")
        self.assertEqual(len(src._decoded_url_cache), RUNTIME_CACHE_MAX_ENTRIES)
        self.assertNotIn("tok-0", src._decoded_url_cache)
        self.assertIn(f"tok-{RUNTIME_CACHE_MAX_ENTRIES + 9}", src._decoded_url_cache)

        clear_runtime_caches()
        self.assertEqual(len(src._decoded_url_cache), 0)
        self.assertEqual(len(src._enriched_x_cache), 0)
        self.assertEqual(len(src._article_summary_cache), 0)

    def test_feed_http_cache_sqlite_conditional_get_and_304_not_modified(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "state.sqlite3"
            with AlertState(db_path) as state:
                journal_mode = state.db.execute("PRAGMA journal_mode").fetchone()
                self.assertEqual(journal_mode, ("delete",))

                # Cache miss -> ("", ""), store -> hit, prune after >7 days.
                self.assertEqual(state.get_feed_cache("https://example.com/rss"), ("", ""))
                state.set_feed_cache("https://example.com/old", '"old-etag"', "Mon, 23 Nov 2026 00:00:00 GMT", NOW)
                self.assertEqual(
                    state.get_feed_cache("https://example.com/old"),
                    ('"old-etag"', "Mon, 23 Nov 2026 00:00:00 GMT"),
                )
                later = NOW + timedelta(days=8)
                state.set_feed_cache("https://example.com/fresh", '"fresh-etag"', "", later)
                self.assertEqual(state.get_feed_cache("https://example.com/old"), ("", ""))
                self.assertEqual(state.get_feed_cache("https://example.com/fresh"), ('"fresh-etag"', ""))

                # Thread-safety check across ThreadPoolExecutor workers.
                def worker(idx: int) -> tuple[str, str]:
                    u = f"https://example.com/thread/{idx}"
                    state.set_feed_cache(u, f'"etag-{idx}"', "", later)
                    return state.get_feed_cache(u)

                with ThreadPoolExecutor(max_workers=6) as pool:
                    results = list(pool.map(worker, range(12)))
                self.assertEqual(results, [(f'"etag-{i}"', "") for i in range(12)])

                # Conditional GET flow via get_sources(http_cache=state) for TIER1_DIRECT_FEEDS and HF_ORGS.
                feeds = dict(get_sources(Settings(), http_cache=state))
                cnbc_url = "https://www.cnbc.com/id/19854910/device/rss/rss.html"
                xml_1 = rss(
                    f'<item><title>Nvidia unveils Rubin GPU</title>'
                    f'<link>https://www.cnbc.com/2026/11/24/rubin.html</link><pubDate>{PUBDATE}</pubDate></item>'
                )
                resp_200 = response(xml_1, cnbc_url)
                resp_200.headers["ETag"] = '"cnbc-v1"'
                resp_200.headers["Last-Modified"] = "Tue, 24 Nov 2026 11:30:00 GMT"

                resp_304 = Response()
                resp_304.status_code = 304
                resp_304.url = cnbc_url

                xml_2 = rss(
                    f'<item><title>Nvidia raises full-year guidance</title>'
                    f'<link>https://www.cnbc.com/2026/11/24/guidance.html</link><pubDate>{PUBDATE}</pubDate></item>'
                )
                resp_200_updated = response(xml_2, cnbc_url)
                resp_200_updated.headers["ETag"] = '"cnbc-v2"'
                resp_200_updated.headers["Last-Modified"] = "Tue, 24 Nov 2026 12:00:00 GMT"

                with patch("sources._get", side_effect=[resp_200, resp_304, resp_200_updated]) as mock_get:
                    first_items = feeds["CNBC Tech"](NOW)
                    second_items = feeds["CNBC Tech"](NOW + timedelta(minutes=10))
                    third_items = feeds["CNBC Tech"](NOW + timedelta(minutes=20))

                self.assertEqual(len(first_items), 1)
                self.assertEqual(first_items[0].title, "Nvidia unveils Rubin GPU")
                # HTTP 304 replays cached feed entries so held/unscreened stories are not lost next poll.
                self.assertEqual(len(second_items), 1)
                self.assertEqual(second_items[0].title, "Nvidia unveils Rubin GPU")
                self.assertEqual(len(third_items), 1)
                self.assertEqual(third_items[0].title, "Nvidia raises full-year guidance")

                self.assertNotIn("headers", mock_get.call_args_list[0].kwargs)
                self.assertEqual(
                    mock_get.call_args_list[1].kwargs["headers"],
                    {"If-None-Match": '"cnbc-v1"', "If-Modified-Since": "Tue, 24 Nov 2026 11:30:00 GMT"},
                )
                self.assertEqual(
                    mock_get.call_args_list[2].kwargs["headers"],
                    {"If-None-Match": '"cnbc-v1"', "If-Modified-Since": "Tue, 24 Nov 2026 11:30:00 GMT"},
                )
                self.assertEqual(
                    state.get_feed_cache(cnbc_url),
                    ('"cnbc-v2"', "Tue, 24 Nov 2026 12:00:00 GMT"),
                )

                # Hugging Face orgs get distinct cache keys and short-circuit on HTTP 304.
                hf_models = [{"id": "Qwen/Qwen4", "tags": ["safetensors"], "createdAt": "2026-11-24T10:00:00Z"}]
                hf_200 = json_response(hf_models)
                hf_200.headers["ETag"] = '"hf-qwen-1"'
                hf_304 = Response()
                hf_304.status_code = 304
                hf_304.url = "https://huggingface.co/api/models"
                with patch("sources._get", side_effect=[hf_200, hf_304]) as mock_get:
                    hf_first = feeds["Hugging Face: Qwen"](NOW)
                    hf_second = feeds["Hugging Face: Qwen"](NOW + timedelta(minutes=10))
                self.assertEqual(len(hf_first), 1)
                self.assertEqual(len(hf_second), 1)
                self.assertEqual(hf_second[0].title, "Alibaba publishes Qwen4")
                self.assertEqual(mock_get.call_args_list[1].kwargs["headers"], {"If-None-Match": '"hf-qwen-1"'})
                self.assertEqual(
                    state.get_feed_cache("https://huggingface.co/api/models?author=Qwen"),
                    ('"hf-qwen-1"', ""),
                )
                self.assertEqual(
                    state.get_feed_cache("https://huggingface.co/api/models?author=nvidia"),
                    ("", ""),
                )

    def test_quiet_hours_utc_config_validation(self):
        self.assertEqual(Settings().quiet_hours_utc, "")
        with patch("config.load_dotenv"), patch.dict(os.environ, {}, clear=True):
            self.assertEqual(Settings.from_env(mode="run", dry_run=True).quiet_hours_utc, "")

        for valid in ("09:00-17:30", "00:00-23:59", "22:00-06:00", "18:30-01:45"):
            with self.subTest(valid=valid):
                with (
                    patch("config.load_dotenv"),
                    patch.dict(os.environ, {"QUIET_HOURS_UTC": valid}, clear=True),
                ):
                    settings = Settings.from_env(mode="run", dry_run=True)
                self.assertEqual(settings.quiet_hours_utc, valid)

        for invalid in (
            "24:00-06:00",
            "22:60-06:00",
            "22:00-24:00",
            "22:00-06:60",
            "9:00-17:00",
            "22:00",
            "22:00 to 06:00",
            "ab:cd-ef:gh",
            "-06:00",
        ):
            with self.subTest(invalid=invalid):
                with (
                    patch("config.load_dotenv"),
                    patch.dict(os.environ, {"QUIET_HOURS_UTC": invalid}, clear=True),
                ):
                    with self.assertRaises(ConfigurationError):
                        Settings.from_env(mode="run", dry_run=True)

    def test_fetch_article_summary_deeper_2000_char_and_8_paragraph_pool(self):
        import sources as src

        self.assertEqual(ARTICLE_SUMMARY_POOL_MAX_CHARS, 2000)
        self.assertEqual(ARTICLE_SUMMARY_MAX_PARAGRAPHS, 8)
        session = src._session()

        paragraphs = [
            "Paragraph 1 covers Nvidia's latest strategic investment round alongside sovereign wealth funds and semiconductor suppliers targeting next-generation quantum-classical hybrid supercomputers across European laboratories.",
            "Paragraph 2 reports that institutional investors committed $250 million in fresh equity capital, lifting total funding above half a billion dollars as hardware roadmaps converge on logical qubit milestones.",
            "Paragraph 3 outlines how major cloud infrastructure operators plan to pair GPU clusters with cryogenic control chips to accelerate molecular simulation, materials discovery, and cryptography verification workloads.",
            "Paragraph 4 quotes chief financial officers describing rising enterprise spending on fault-tolerant computing stacks, specialty interconnect silicon, and low-latency calibration firmware during fiscal 2027.",
            "Paragraph 5 details manufacturing partnerships with European foundries to fabricate specialized decoder ASICs capable of processing millions of syndrome measurements per second under tight power envelopes.",
            "Paragraph 6 notes that regulatory filings confirm board representation for lead backers while preserving independent licensing across competing trapped-ion, photonic, and neutral-atom hardware vendors.",
            "Paragraph 7 explains that Riverlane is a Cambridge-based quantum error-correction software startup building fault-tolerant decoders for commercial quantum processors.",
            "Paragraph 8 notes that existing cloud partners will deploy the updated control stack across pilot installations starting next quarter.",
            "Paragraph 9 is beyond the eight-paragraph cap and should not be appended to the extracted summary pool.",
        ]
        html = (
            "<html><body>"
            "<p>By Jane Reporter</p>"
            + "".join(f"<p>{p}</p>" for p in paragraphs)
            + "</body></html>"
        )
        article_url = "https://openblog.example/deep-acquisition-article"
        with patch.object(session, "get", return_value=response(html, article_url, "text/html; charset=utf-8")):
            pool = fetch_article_summary(article_url)
        self.assertGreater(len(pool), 1200)
        self.assertLessEqual(len(pool), 2000)
        self.assertNotIn("By Jane Reporter", pool)
        self.assertIn("Riverlane is a Cambridge-based quantum error-correction software startup", pool)
        self.assertIn("Paragraph 8 notes", pool)
        self.assertNotIn("Paragraph 9 is beyond", pool)

    def test_fetch_entity_gloss_valid_startup_disambiguation_homonym_and_caching(self):
        import sources as src

        session = src._session()

        # 1. Valid startup/tech match with domain hint and Accept: application/json header.
        riverlane_payload = {
            "type": "standard",
            "title": "Riverlane",
            "description": "UK quantum error-correction software company",
            "extract": "Riverlane is a UK quantum error-correction software company headquartered in Cambridge.",
        }
        with patch.object(session, "get", return_value=json_response(riverlane_payload)) as mock_get:
            gloss1 = fetch_entity_gloss("Riverlane", domain_hint="quantum")
            gloss2 = fetch_entity_gloss("Riverlane", domain_hint="quantum")
        self.assertEqual(gloss1, "a UK quantum error-correction software company")
        self.assertEqual(gloss2, gloss1)
        self.assertLessEqual(len(gloss1), 90)
        self.assertEqual(mock_get.call_count, 1)
        self.assertEqual(
            mock_get.call_args.args[0],
            "https://en.wikipedia.org/api/rest_v1/page/summary/Riverlane",
        )
        self.assertEqual(mock_get.call_args.kwargs["headers"]["Accept"], "application/json")

        # 2. AI safety organization match ("an AI ...") and tracked entity domain_hint ("Anthropic" / "Nvidia").
        metr_payload = {
            "type": "standard",
            "title": "METR",
            "description": "AI safety evaluation organization",
            "extract": "METR (Model Evaluation & Threat Research) is a non-profit research organization that evaluates frontier AI models.",
        }
        with patch.object(session, "get", return_value=json_response(metr_payload)):
            metr_gloss = fetch_entity_gloss("METR", domain_hint="AI safety")
            metr_from_entity = fetch_entity_gloss("METR", domain_hint="Anthropic")
        self.assertEqual(metr_gloss, "an AI safety evaluation organization")
        self.assertEqual(metr_from_entity, "an AI safety evaluation organization")

        with patch.object(session, "get", return_value=json_response(riverlane_payload)):
            self.assertEqual(
                fetch_entity_gloss("Riverlane", domain_hint="Nvidia"),
                "a UK quantum error-correction software company",
            )

        # 3. Generic short description falls back to richer extract first sentence.
        runai_payload = {
            "type": "standard",
            "title": "Run:ai",
            "description": "Israeli software company",
            "extract": "Run:ai is an Israeli software company developing GPU orchestration tools for AI workloads.",
        }
        with patch.object(session, "get", return_value=json_response(runai_payload)):
            runai_gloss = fetch_entity_gloss("Run:ai", domain_hint="AI GPU")
        self.assertEqual(
            runai_gloss,
            "an Israeli software company developing GPU orchestration tools for AI workloads",
        )
        self.assertLessEqual(len(runai_gloss), 90)

        # 4. Disambiguation page (Wikipedia + empty Wikidata fallback) is rejected and cached as "".
        disambig_payload = {
            "type": "disambiguation",
            "title": "Scale",
            "description": "Topics referred to by the same term",
            "extract": "Scale may refer to several topics.",
        }
        empty_wikidata = {"search": [{"id": "Q1", "label": "Scale", "description": "Wikimedia disambiguation page"}]}
        with patch.object(
            session,
            "get",
            side_effect=[json_response(disambig_payload), json_response(empty_wikidata)],
        ) as mock_get:
            self.assertEqual(fetch_entity_gloss("Scale"), "")
            self.assertEqual(fetch_entity_gloss("Scale"), "")
        self.assertEqual(mock_get.call_count, 2)

        # 5. Wrong non-tech homonym is rejected across Wikipedia + Wikidata.
        wrong_homonym = {
            "type": "standard",
            "title": "Orchestra",
            "description": "Large instrumental ensemble",
            "extract": "An orchestra is a large instrumental ensemble typical of classical music.",
        }
        wrong_wikidata = {"search": [{"id": "Q2", "label": "Orchestra", "description": "large instrumental ensemble"}]}
        with patch.object(session, "get", side_effect=[json_response(wrong_homonym), json_response(wrong_wikidata)]):
            self.assertEqual(fetch_entity_gloss("Orchestra"), "")

        # 6. Tech/finance homonym mismatching domain_hint is rejected across Wikipedia + Wikidata.
        mercury_fintech = {
            "type": "standard",
            "title": "Mercury",
            "description": "American fintech banking startup",
            "extract": "Mercury is an American fintech company offering business banking services.",
        }
        mercury_wikidata = {"search": [{"id": "Q3", "label": "Mercury", "description": "American fintech banking startup"}]}
        with patch.object(session, "get", side_effect=[json_response(mercury_fintech), json_response(mercury_wikidata)]):
            self.assertEqual(fetch_entity_gloss("Mercury", domain_hint="quantum"), "")

        # 7. Timeout never raises and is not cached, allowing subsequent retry to succeed.
        with patch.object(session, "get", side_effect=requests.Timeout()) as mock_get:
            self.assertEqual(fetch_entity_gloss("Gigabyte", domain_hint="hardware"), "")
        self.assertEqual(mock_get.call_count, 1)
        gigabyte_payload = {
            "type": "standard",
            "title": "Gigabyte",
            "description": "Taiwanese computer hardware manufacturer",
            "extract": "Gigabyte Technology is a Taiwanese manufacturer of motherboards and AI servers.",
        }
        with patch.object(session, "get", return_value=json_response(gigabyte_payload)):
            self.assertEqual(
                fetch_entity_gloss("Gigabyte", domain_hint="hardware"),
                "a Taiwanese computer hardware manufacturer",
            )

        # 8. clear_runtime_caches() clears _entity_gloss_cache.
        self.assertGreater(len(src._entity_gloss_cache), 0)
        clear_runtime_caches()
        self.assertEqual(len(src._entity_gloss_cache), 0)

    def test_fetch_entity_gloss_wikidata_fallback_on_404_and_homonym_rejection(self):
        import sources as src

        session = src._session()
        wiki_404 = Response()
        wiki_404.status_code = 404
        wiki_404.url = "https://en.wikipedia.org/api/rest_v1/page/summary/Riverlane"

        # 1. Wikipedia 404 falls back to Wikidata wbsearchentities, skipping place/person homonyms and caching result.
        wikidata_riverlane = {
            "search": [
                {
                    "id": "Q10",
                    "label": "Riverlane",
                    "description": "street in Cambridge, UK",
                },
                {
                    "id": "Q55829791",
                    "label": "Riverlane",
                    "description": "quantum computing company based in Cambridge, UK",
                    "match": {"type": "label", "language": "en", "text": "Riverlane"},
                },
            ]
        }
        with patch.object(
            session,
            "get",
            side_effect=[wiki_404, json_response(wikidata_riverlane)],
        ) as mock_get:
            gloss1 = fetch_entity_gloss("Riverlane", domain_hint="Nvidia")
            gloss2 = fetch_entity_gloss("Riverlane", domain_hint="Nvidia")
        self.assertEqual(gloss1, "a quantum computing company based in Cambridge, UK")
        self.assertEqual(gloss2, gloss1)
        self.assertLessEqual(len(gloss1), 90)
        self.assertEqual(mock_get.call_count, 2)
        self.assertEqual(mock_get.call_args_list[1].args[0], "https://www.wikidata.org/w/api.php")
        self.assertEqual(
            mock_get.call_args_list[1].kwargs["params"],
            {
                "action": "wbsearchentities",
                "search": "Riverlane",
                "language": "en",
                "format": "json",
                "limit": "5",
            },
        )

        # 2. Wikidata person, place, disambiguation, unrelated-label, and domain_hint mismatches are all rejected.
        wikidata_homonyms = {
            "search": [
                {"id": "Q101", "label": "Helios", "description": "Wikimedia disambiguation page"},
                {"id": "Q102", "label": "Helios", "description": "British computer scientist and AI researcher"},
                {"id": "Q103", "label": "Helios", "description": "small village in southern Greece"},
                {"id": "Q104", "label": "Helios Restaurant", "description": "AI-themed dining company"},
            ]
        }
        with patch.object(
            session,
            "get",
            side_effect=[wiki_404, json_response(wikidata_homonyms)],
        ) as mock_get:
            self.assertEqual(fetch_entity_gloss("Helios", domain_hint="Nvidia"), "")
            self.assertEqual(fetch_entity_gloss("Helios", domain_hint="Nvidia"), "")
        self.assertEqual(mock_get.call_count, 2)

        # 3. Wikidata company mismatching explicit domain_hint is rejected.
        wikidata_fintech = {
            "search": [
                {"id": "Q201", "label": "Atlas", "description": "American fintech payments company"},
            ]
        }
        with patch.object(session, "get", side_effect=[wiki_404, json_response(wikidata_fintech)]):
            self.assertEqual(fetch_entity_gloss("Atlas", domain_hint="quantum"), "")


    def test_trendforce_public_spot_rows_keep_material_moves_and_baselines(self):
        weekly = """
        <div class="price-title">Module Spot Price</div>
        <p>Last Update 2026-11-23 14:40 (GMT+8)</p>
        <table>
          <tr><th>Item</th><th>Weekly High</th><th>Session Average</th><th>Average Change</th></tr>
          <tr><td>DDR5 RDIMM 32GB 4800/5600</td><td>1,700.00</td><td>1,645.00</td><td>-11.80 %</td></tr>
          <tr><td>DDR5 UDIMM 16GB</td><td>283.00</td><td>244.333</td><td>0.00 %</td></tr>
        </table>
        """
        daily = """
        <div class="price-title">DRAM Spot Price</div>
        <p>Last Update 2026-12-04 11:00 (GMT+8)</p>
        <table>
          <tr><th>Item</th><th>Daily High</th><th>Session Average</th><th>Session Change</th></tr>
          <tr><td><span title="Samsung, SK Hynix, Micron">DDR5 16Gb (2Gx8) 4800/5600</span></td>
              <td>71.00</td><td>58.167</td><td>-0.23 %</td></tr>
        </table>
        <div class="price-title">DRAM Contract Price</div>
        <p>Last Update 2026-12-04 11:00 (GMT+8)</p>
        <table>
          <tr><th>Item</th><th>Session Average</th><th>Average Change</th></tr>
          <tr><td>DDR5 16Gb</td><td>80.00</td><td>24.06 %</td></tr>
        </table>
        """
        later = daily.replace("58.167", "50.000").replace("-0.23 %", "-0.10 %").replace("2026-12-04", "2026-12-11")
        press = """
        <a href="/presscenter/news/20261123-13000.html"><strong>TrendForce forecasts DDR5 contract prices will rise 13-18% quarter over quarter in 1Q27.</strong></a>
        <h4><strong>23 November 2026</strong></h4>
        <a href="/presscenter/news/20261123-13001.html"><strong>Global NAND Flash revenue rose by 25.2% QoQ in 3Q26, Says TrendForce</strong></a>
        <h4><strong>23 November 2026</strong></h4>
        """
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "memory.sqlite3"
            module_rows = _trendforce_price_candidates(
                weekly, now=datetime(2026, 11, 23, 8, tzinfo=UTC), page=TRENDFORCE_DRAM_URL,
                state=None, max_age_minutes=360, nand=False,
            )
            self.assertEqual(len(module_rows), 1)
            self.assertIn("fell 11.80%", module_rows[0].title)
            self.assertNotIn("Samsung", module_rows[0].title)
            with patch("sources._get", return_value=response(daily, TRENDFORCE_DRAM_URL, "text/html")):
                self.assertEqual(fetch_trendforce_prices(
                    datetime(2026, 12, 4, 4, tzinfo=UTC), url=TRENDFORCE_DRAM_URL, timeout=5,
                    state_path=path, record=True, max_age_minutes=360,
                ), [])
            with patch("sources._get", return_value=response(later, TRENDFORCE_DRAM_URL, "text/html")):
                moved = fetch_trendforce_prices(
                    datetime(2026, 12, 11, 4, tzinfo=UTC), url=TRENDFORCE_DRAM_URL, timeout=5,
                    state_path=path, record=True, max_age_minutes=360,
                )
            self.assertEqual(len(moved), 1)
            self.assertIn("from 58.167 on 2026-12-04", moved[0].title)
            with AlertState(path) as state:
                self.assertEqual(
                    state.memory_quote_before("dram-spot:ddr5-16gb-2gx8-4800-5600", "2026-12-11", 6),
                    ("2026-12-04", "58.167"),
                )
        with patch("sources._get", return_value=response(press, TRENDFORCE_PRESS_URL, "text/html")):
            headlines = fetch_trendforce_press(
                datetime(2026, 11, 23, 12, tzinfo=UTC), url=TRENDFORCE_PRESS_URL,
                timeout=5, max_age_minutes=360,
            )
        self.assertEqual(len(headlines), 1)
        self.assertIn("13-18%", headlines[0].title)
        self.assertTrue(headlines[0].url.startswith("https://www.trendforce.com/presscenter/news/"))


class SecFilingNarrativeTests(unittest.TestCase):
    def test_item_narrative_states_the_offering_and_ignores_the_cover_page(self):
        from sources import sec_filing_narrative

        plain = (
            "Table of Contents ITEM 8.01. OTHER EVENTS. 3 ITEM 9.01. FINANCIAL STATEMENTS AND EXHIBITS. 4 "
            "ITEM 8.01. OTHER EVENTS. On December 4, 2026, Amazon.com, Inc. (the “Company”) completed its "
            "previously announced private unregistered offering of $13,000,000,000 aggregate principal amount of its "
            "0.75% convertible senior notes due 2030 (the “Notes”). The estimated net proceeds from the "
            "offering were approximately $12.960 billion. ITEM 9.01. FINANCIAL STATEMENTS AND EXHIBITS. "
            "The descriptions are qualified in their entirety by the exhibits."
        )
        brief = sec_filing_narrative(plain)
        self.assertIn("Amazon sold $13 billion of 0.75% convertible notes due 2030.", brief)
        self.assertIn("It expects about $12.96 billion after fees.", brief)
        self.assertNotIn("aggregate", brief.lower())
        self.assertNotIn("unregistered", brief.lower())
        self.assertNotIn("Company", brief)
        self.assertNotIn("qualified in their entirety", brief)

    def test_index_link_points_at_the_8k_not_the_exhibit(self):
        from sources import _sec_primary_document_url

        html = (
            '<a href="/ix?doc=/Archives/edgar/data/1018724/000110465926134848/tm2631152d1_8k.htm">8-K</a>'
            '<a href="/Archives/edgar/data/1018724/000110465926134848/tm2631152d1_ex99-1.htm">EX-99.1</a>'
        )
        url = _sec_primary_document_url(
            "https://www.sec.gov/Archives/edgar/data/1018724/000110465926134848/x-index.htm",
            html,
        )
        self.assertEqual(
            url,
            "https://www.sec.gov/Archives/edgar/data/1018724/000110465926134848/tm2631152d1_8k.htm",
        )


class MacroFeedRetryTests(unittest.TestCase):
    def test_unparsed_fresh_release_clears_the_feed_cache(self):
        from models import Candidate

        now = datetime(2026, 12, 16, 19, 0, tzinfo=UTC)
        fresh = Candidate(
            title="Federal Reserve issues FOMC statement",
            url="https://www.federalreserve.gov/newsevents/pressreleases/monetary20261216a.htm",
            source="Federal Reserve",
            kind="news",
            published_at=now - timedelta(minutes=20),
            entity="Fed Rate",
            verified=True,
        )
        cleared = []

        class Cache:
            def set_feed_cache(self, url, etag, last_modified, when):
                cleared.append((url, etag, last_modified))

        with patch.object(sources, "fetch_official_rss", return_value=[fresh]), \
                patch.object(sources, "macro_candidates", return_value=[]):
            result = sources.fetch_official_macro(
                now, name="Fed Rate", url="https://www.federalreserve.gov/feeds/press_monetary.xml",
                entity="Fed Rate", timeout=5, max_age_minutes=24 * 60, http_cache=Cache(),
            )
        self.assertEqual(result, [])
        self.assertEqual(cleared, [("https://www.federalreserve.gov/feeds/press_monetary.xml", "", "")])


if __name__ == "__main__":
    unittest.main()
