import json
import tempfile
import unittest
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from requests import Response

from config import Settings
from sources import (
    fetch_earnings_schedule,
    fetch_finnhub_earnings,
    fetch_google_news,
    fetch_hugging_face,
    fetch_issuer_calls,
    fetch_rss_bridge,
    fetch_sec_atom,
    fetch_sec_company,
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

    def test_get_sources_scopes_to_enabled_17_companies(self):
        names = {name for name, _ in get_sources(Settings(sec_user_agent="Test test@example.org"))}
        self.assertIn("Amazon News", names)
        self.assertIn("AWS News", names)
        self.assertIn("Samsung Newsroom", names)
        self.assertIn("Federal Reserve Monetary Policy", names)
        self.assertIn("BLS Consumer Price Index", names)
        self.assertIn("Hugging Face: zai-org", names)
        self.assertIn("SEC Submissions: AMZN", names)
        for name in ("Google News: Jim Cramer", "Google News: Michael Burry", "Google News: Donald Trump", "Google News: US Inflation", "Google News: Fed Rate"):
            self.assertIn(name, names)
        self.assertNotIn("SEC Submissions: WDC", names)
        self.assertNotIn("SEC Submissions: TSM", names)
        self.assertNotIn("SEC Submissions: AVGO", names)


if __name__ == "__main__":
    unittest.main()
