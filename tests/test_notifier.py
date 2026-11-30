from dataclasses import replace
from datetime import datetime, timezone
from email.header import decode_header, make_header
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import requests

from config import ConfigurationError, Settings
from models import Alert
from notifier import (
    DeliveryDeferred,
    DeliveryError,
    NTFY_BODY_MAX_CHARS,
    Notifier,
    _in_quiet_hours,
    _ntfy_body,
    _plain_english,
    _select_best_detail,
)
from state import AlertState, WHATSAPP_DAILY_LIMIT


ALERT = Alert(
    title="Company <test> & more",
    url="https://example.com/source?one=1&two=2",
    entity="Company & Labs",
    category="AI Release",
    urgency="CRITICAL",
    source="Official source",
    keys=("test",),
)

WHATSAPP_ENV = {
    "NOTIFICATION_CHANNELS": "whatsapp",
    "WHATSAPP_ACCESS_TOKEN": "fake-meta-token",
    "WHATSAPP_PHONE_NUMBER_ID": "120000000001",
    "WHATSAPP_TEST_WABA_ID": "120000000002",
    "WHATSAPP_TO": "+12025550123",
    "WHATSAPP_ALLOWED_TO": "+12025550123",
}


class NotifierTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.settings = Settings(
            notification_channels=("telegram", "ntfy"),
            telegram_bot_token="123456:abcdefghijklmnopqrstuvwxyz",
            telegram_chat_id="123",
            telegram_allowed_chat_id="123",
            send_spacing_seconds=0,
            state_path=Path(directory.name) / "alerts.sqlite3",
            ntfy_url="https://ntfy.example/topic",
            ntfy_token="test-ntfy-token",
        )
        self.notifier = Notifier(self.settings)

    def test_channels_route_backup_and_test(self):
        high = replace(ALERT, urgency="HIGH")
        self.assertEqual(self.notifier.channels(ALERT), ("telegram", "ntfy"))
        self.assertEqual(self.notifier.channels(high), ("telegram", "ntfy"))
        critical_only = Notifier(replace(self.settings, ntfy_min_urgency="critical"))
        self.assertEqual(critical_only.channels(high), ("telegram",))
        self.assertEqual(critical_only.channels(high, test=True), ("telegram", "ntfy"))
        ntfy_only = Notifier(replace(self.settings, notification_channels=("ntfy",), ntfy_min_urgency="critical"))
        self.assertEqual(ntfy_only.channels(high), ())
        self.assertEqual(ntfy_only.channels(ALERT), ("ntfy",))

    @patch("notifier.requests.post")
    def test_telegram_sends_plain_text_and_source_url(self, post):
        post.return_value = Mock(
            status_code=200, json=lambda: {"ok": True, "result": {"message_id": 123}}
        )
        self.notifier.send("telegram", ALERT)
        args, kwargs = post.call_args
        self.assertTrue(args[0].endswith("/sendMessage"))
        self.assertFalse(kwargs["allow_redirects"])
        message = kwargs["json"]
        self.assertNotIn("parse_mode", message)
        self.assertEqual(message["chat_id"], "123")
        self.assertIn("Company & Labs", message["text"])
        self.assertIn("Company <test> & more", message["text"])
        self.assertIn("\nhttps://example.com/source?one=1&two=2", message["text"])

    @patch("notifier.requests.post")
    def test_reject_non_http_link(self, post):
        post.return_value = Mock(
            status_code=200, json=lambda: {"ok": True, "result": {"message_id": 123}}
        )
        self.notifier.send("telegram", replace(ALERT, url="javascript:alert(1)"))
        self.assertNotIn("javascript:", post.call_args.kwargs["json"]["text"])

    @patch("notifier.requests.post")
    def test_ntfy_sends_max_priority_and_source_click(self, post):
        post.return_value = Mock(status_code=200, json=lambda: {"event": "message", "id": "abcdefgh"})
        stamped = replace(ALERT, published_at=datetime(2026, 11, 24, 15, 30, tzinfo=timezone.utc))
        self.notifier.send("ntfy", stamped)
        args, kwargs = post.call_args
        self.assertEqual(args[0], "https://ntfy.example/topic")
        self.assertEqual(kwargs["headers"]["X-Priority"], "5")
        self.assertEqual(kwargs["headers"]["X-Tags"], "rotating_light")
        self.assertEqual(kwargs["headers"]["X-Click"], ALERT.url)
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer test-ntfy-token")
        title = str(make_header(decode_header(kwargs["headers"]["X-Title"])))
        self.assertEqual(title, "Company & Labs · AI Release")
        self.assertNotIn("🚨", title)
        self.assertNotIn("⚡", title)
        body = kwargs["data"].decode("utf-8")
        self.assertEqual(body, ALERT.title)
        self.assertNotIn("Source:", body)
        self.assertNotIn("Time:", body)
        self.assertNotIn("2026-11-24", body)
        self.assertNotIn("http", body)

        self.notifier.send("ntfy", replace(ALERT, urgency="HIGH"))
        self.assertEqual(post.call_args.kwargs["headers"]["X-Priority"], "4")
        self.assertEqual(post.call_args.kwargs["headers"]["X-Tags"], "robot")
        high_title = str(make_header(decode_header(post.call_args.kwargs["headers"]["X-Title"])))
        self.assertEqual(high_title, "Company & Labs · AI Release")
        self.assertNotIn("⚡", high_title)

    @patch("notifier.requests.post")
    def test_ntfy_category_specific_x_tags_and_clean_speaker_oneliner(self, post):
        post.return_value = Mock(status_code=200, json=lambda: {"event": "message", "id": "tag-1"})
        expected_tags = [
            ("CRITICAL", "AI LEAK", "rotating_light"),
            ("CRITICAL", "CONTROVERSY", "rotating_light"),
            ("HIGH", "AI LEAK", "detective"),
            ("HIGH", "CONTROVERSY", "warning"),
            ("HIGH", "AI OUTAGE", "warning"),
            ("HIGH", "AI RELEASE", "robot"),
            ("HIGH", "AI ACCESS", "robot"),
            ("HIGH", "AI RESEARCH", "robot"),
            ("HIGH", "DEAL / M&A", "moneybag"),
            ("HIGH", "FUNDING", "moneybag"),
            ("HIGH", "AI PRICING", "moneybag"),
            ("HIGH", "EARNINGS", "chart_with_upwards_trend"),
            ("HIGH", "EARNINGS REMINDER", "chart_with_upwards_trend"),
            ("HIGH", "REGULATORY", "scales"),
            ("HIGH", "SEC ACTION", "scales"),
            ("HIGH", "FED RATE", "bank"),
            ("HIGH", "US INFLATION", "bank"),
            ("HIGH", "PRODUCT / CHIP", "zap"),
            ("HIGH", "JIM CRAMER", "zap"),
        ]
        for urgency, category, expected in expected_tags:
            with self.subTest(urgency=urgency, category=category):
                self.notifier.send("ntfy", replace(ALERT, urgency=urgency, category=category))
                self.assertEqual(post.call_args.kwargs["headers"]["X-Tags"], expected)

        speaker_alert = replace(
            ALERT,
            entity="Alphabet / Google",
            category="AI LEAK",
            urgency="HIGH",
            title="@testingcatalog: Google preparing to release Antigravity Bundles",
            url="https://x.com/testingcatalog/status/2125999999999999999",
        )
        self.notifier.send("ntfy", speaker_alert)
        headers = post.call_args.kwargs["headers"]
        body = post.call_args.kwargs["data"].decode("utf-8")
        self.assertEqual(headers["X-Tags"], "detective")
        self.assertEqual(headers["X-Click"], "https://x.com/testingcatalog/status/2125999999999999999")
        self.assertEqual(body, "Google preparing to release Antigravity Bundles")
        self.assertNotIn("@testingcatalog", body)
        self.assertNotIn("Source:", body)
        self.assertNotIn("Time:", body)
        self.assertNotIn("http", body)

    @patch("notifier.requests.post")
    def test_ntfy_body_is_clean_single_line_without_embedded_urls(self, post):
        post.return_value = Mock(status_code=200, json=lambda: {"event": "message", "id": "clean-1"})
        noisy = replace(
            ALERT,
            title="Nvidia launches\nRubin GPU platform  https://t.co/abc123",
            published_at=datetime(2026, 11, 24, 15, 30, tzinfo=timezone.utc),
        )
        self.notifier.send("ntfy", noisy)
        body = post.call_args.kwargs["data"].decode("utf-8")
        self.assertEqual(body, "Nvidia launches Rubin GPU platform")
        self.assertNotIn("\n", body)
        self.assertNotIn("http", body)
        self.assertEqual(post.call_args.kwargs["headers"]["X-Click"], ALERT.url)

    def test_ntfy_bounds_direct_alerts_without_cutting_a_word(self):
        title = "A" * 170 + " confirmed update with more detail"
        body = _ntfy_body(replace(ALERT, title=title))
        self.assertEqual(body, "A" * 170 + "…")
        self.assertLessEqual(len(body), 180)

    @patch("notifier.requests.post")
    def test_ntfy_body_two_line_explanatory_and_redundancy_suppression(self, post):
        post.return_value = Mock(status_code=200, json=lambda: {"event": "message", "id": "two-line-1"})
        explanatory = replace(
            ALERT,
            entity="DeepSeek",
            category="AI RESEARCH",
            urgency="HIGH",
            title="DeepSeek flags safety concerns ahead of V4 Pro release",
            summary=(
                "A third-party safety evaluation on DeepSeek's flagship V4 Pro model found autonomous "
                "replication risks. Researchers urged stronger guardrails before deployment. "
                "https://example.com/report The post DeepSeek V4 Pro appeared first on NewsSite"
            ),
            url="https://example.com/deepseek-v4-safety",
        )
        self.notifier.send("ntfy", explanatory)
        headers = post.call_args.kwargs["headers"]
        body = post.call_args.kwargs["data"].decode("utf-8")
        lines = body.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], explanatory.title)
        self.assertIn("third-party safety evaluation", lines[1])
        self.assertIn("stronger guardrails", lines[1])
        self.assertLessEqual(len(body), 360)
        self.assertNotIn("Source:", body)
        self.assertNotIn("Time:", body)
        self.assertNotIn("http", body)
        self.assertNotIn("appeared first on", body)
        self.assertEqual(headers["X-Click"], explanatory.url)
        self.assertEqual(headers["X-Tags"], "robot")

        # Redundant summary (word overlap >= 0.70) emits only Line 1 without repeating.
        redundant = replace(
            ALERT,
            title="Nvidia acquires Run:ai to expand AI cluster orchestration",
            summary="Nvidia acquires Run:ai to expand cluster orchestration platforms.",
        )
        redundant_body = _ntfy_body(redundant)
        self.assertEqual(redundant_body, redundant.title)
        self.assertNotIn("\n", redundant_body)

        # Summary starting with headline prefix strips the prefix and keeps fresh detail.
        prefixed = replace(
            ALERT,
            title="Genie 4 generally available",
            summary="Genie 4 generally available: Released real-time interactive world generation across the Gemini API.",
        )
        prefixed_body = _ntfy_body(prefixed)
        self.assertEqual(
            prefixed_body,
            "Genie 4 generally available\nReleased real-time interactive world generation across the Gemini API.",
        )

        # Long 2-line body stays <= 360 chars without cutting a word mid-token.
        long_summary = (
            "The new architecture cuts memory bandwidth bottlenecks across multi-node training clusters "
            "while enabling deterministic fp8 checkpoints for enterprise workloads and sovereign clouds. "
            + ("additional context " * 20)
        )
        bounded = _ntfy_body(replace(ALERT, title="Nvidia unveils Rubin Ultra rack architecture", summary=long_summary))
        self.assertIn("\n", bounded)
        self.assertLessEqual(len(bounded), NTFY_BODY_MAX_CHARS)
        self.assertFalse(bounded.endswith("additional conte…"))

    def test_ntfy_body_never_leaves_unclosed_parenthetical_in_quote_summary(self):
        # Multi-sentence quoted tweet inside (...) must not split mid-parenthetical, and cheerleading is stripped.
        quoted = replace(
            ALERT,
            entity="Nvidia",
            category="AI RELEASE",
            title="@nvidiaai: Nemotron-Labs-VisualCreation pairs a new image model with reasoning controls.",
            summary=(
                "Visual creation has joined the Nemotron family! "
                "(Re @Kongkong: Pixel as Code. Powered entirely by Nemotron reasoning and image synthesis.)"
            ),
        )
        body = _ntfy_body(quoted)
        lines = body.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertFalse(lines[0].startswith("@nvidiaai:"))
        self.assertNotIn("joined the Nemotron family", lines[1])
        self.assertNotIn("@Kongkong", lines[1])
        self.assertEqual(lines[1].count("("), lines[1].count(")"))
        self.assertIn("Powered entirely by Nemotron reasoning and image synthesis.)", lines[1])

        # Word-boundary truncation inside a long parenthetical closes cleanly as "…)" and stays <= 380 chars.
        long_quote = replace(
            quoted,
            title="@nvidiaai: " + ("Nemotron visual model release update " * 4).strip(),
            summary=(
                "Demo context (Re @Kongkong: Pixel as Code. Powered entirely by Nemotron reasoning and multi-step image "
                "synthesis across architectural CAD diagrams, floor plans, schematic blueprints, interactive dashboards, "
                "and collaborative visual workflows for enterprise engineering teams.)"
            ),
        )
        long_body = _ntfy_body(long_quote)
        self.assertLessEqual(len(long_body), NTFY_BODY_MAX_CHARS)
        line2 = long_body.splitlines()[1]
        self.assertNotIn("@Kongkong", line2)
        self.assertEqual(line2.count("("), line2.count(")"))
        self.assertTrue(line2.endswith("…)"))

        # Dangling <15c open parenthetical at boundary is dropped cleanly instead of emitting "(Re…".
        dangling_quote = replace(
            quoted,
            title="@nvidiaai: " + ("A" * 160),
            summary=(
                "The new release cuts inference memory costs by 40% for enterprise cloud developers deploying visual "
                "models across multi-node GPU clusters with automated reasoning controls across enterprise teams today "
                "(Re: Extra context here.)"
            ),
        )
        dangling_body = _ntfy_body(dangling_quote)
        self.assertLessEqual(len(dangling_body), NTFY_BODY_MAX_CHARS)
        dangling_l2 = dangling_body.splitlines()[1]
        self.assertEqual(dangling_l2.count("("), dangling_l2.count(")"))

    def test_plain_english_jargon_translation_lead_ins_and_idempotency(self):
        cases = [
            (
                "@_mohansolo: Just to make clear what happened here: the account ban was related to account inactivity.",
                "Varun Mohan: The account ban was related to account inactivity.",
            ),
            (
                "@legit_api: Anthropic has added a new Opus Next ckpt in stealth testing",
                "Anthropic has added a new Opus Next test checkpoint in stealth testing",
            ),
            (
                "unlike the previous ckpt which has a JV of 30 on xhigh, this one has double that (60) for final ckpts",
                "Unlike the previous test checkpoint which has a thinking budget of 30 on max-effort mode, this one has double that (60) for final test checkpoints",
            ),
            (
                "Claude 5 hits SOTA on coding with revenue up 45% YoY, 4% MoM, and 12% QoQ",
                "Claude 5 hits state-of-the-art on coding with revenue up 45% year-over-year, 4% month-over-month, and 12% quarter-over-quarter",
            ),
            (
                "Federal Reserve cuts interest rates by 25 bps after inflation cools",
                "Federal Reserve cuts interest rates by 0.25% (25 bps) after inflation cools",
            ),
            (
                "Scion Asset Management Form 13F discloses new Nvidia short position",
                "Scion Asset Management quarterly portfolio filing (13F) discloses new Nvidia short position",
            ),
            (
                "Michael Burry's 13F filing discloses new Nvidia short position",
                "Michael Burry's 13F filing discloses new Nvidia short position",
            ),
            (
                "Gemini 4 is now GA for all API developers",
                "Gemini 4 is now generally available for all API developers",
            ),
            (
                "Genie 4 (genie-4) generally available (GA)",
                "Genie 4 (genie-4) generally available",
            ),
            (
                "Google expands data center in Atlanta, GA for mom and pop shops",
                "Google expands data center in Atlanta, GA for mom and pop shops",
            ),
            (
                "> Earlier this month, we saw teasers. > Besides that, Hermes support is in the works.",
                "Earlier this month, we saw teasers. Besides that, Hermes support is in the works.",
            ),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                translated = _plain_english(raw)
                self.assertEqual(translated, expected)
                # Strict idempotency: running _plain_english twice produces identical output.
                self.assertEqual(_plain_english(translated), translated)

    def test_select_best_detail_prefers_factual_substance_and_strips_pr_fluff(self):
        # 1. @_mohansolo ban tweet -> Varun Mohan label, lead-in stripped, PR sign-off dropped!
        mohan_alert = replace(
            ALERT,
            entity="Alphabet / Google",
            category="AI ACCESS",
            title=(
                "@_mohansolo: Just to make clear what happened here: the account ban was related to "
                "account inactivity and trial activation after a long time and not Antigravity usage."
            ),
            summary="Will continue to take these cases very seriously and hope the clarification clears up the narrative!",
        )
        mohan_body = _ntfy_body(mohan_alert)
        self.assertEqual(
            mohan_body,
            "Varun Mohan: The account ban was related to account inactivity and trial activation after a long time and not Antigravity usage.",
        )
        self.assertNotIn("\n", mohan_body)
        self.assertNotIn("@_mohansolo", mohan_body)
        self.assertNotIn("Will continue to take", mohan_body)

        # 2. @legit_api Opus Next tweet -> no @legit_api prefix, ckpt/JV/xhigh translated cleanly!
        legit_alert = replace(
            ALERT,
            entity="Anthropic",
            category="AI LEAK",
            title="@legit_api: Anthropic has added a new Opus Next ckpt in stealth testing",
            summary=(
                "unlike the previous ckpt which has a JV of 30 on xhigh, this one has double that (60) "
                "so it is likely to think longer they usually raise these effort levels for the final ckpts before a public release"
            ),
        )
        legit_body = _ntfy_body(legit_alert)
        legit_lines = legit_body.splitlines()
        self.assertEqual(len(legit_lines), 2)
        self.assertEqual(legit_lines[0], "Anthropic has added a new Opus Next test checkpoint in stealth testing")
        self.assertNotIn("@legit_api", legit_body)
        self.assertNotIn("ckpt", legit_body.lower())
        self.assertNotIn("xhigh", legit_body.lower())
        self.assertIn("thinking budget of 30 on max-effort mode", legit_lines[1])
        self.assertIn("final test checkpoints before a public release", legit_lines[1])
        self.assertLessEqual(len(legit_body), NTFY_BODY_MAX_CHARS)

        # 3. @nvidiaai Nemotron tweet -> no @nvidiaai prefix, cheerleading stripped!
        nvidia_alert = replace(
            ALERT,
            entity="Nvidia",
            category="AI RELEASE",
            title="@nvidiaai: Nemotron-Labs-VisualCreation pairs a new image model with an agent that uses visual tokens and code to create images and editable visual artifacts.",
            summary="Visual creation has joined the Nemotron family!",
        )
        nvidia_body = _ntfy_body(nvidia_alert)
        self.assertEqual(
            nvidia_body,
            "Nemotron-Labs-VisualCreation pairs a new image model with an agent that uses visual tokens and code to create images and editable visual artifacts.",
        )
        self.assertNotIn("\n", nvidia_body)
        self.assertNotIn("@nvidiaai", nvidia_body)
        self.assertNotIn("joined the Nemotron family", nvidia_body)

        # 4. @testingcatalog tweet -> no @testingcatalog prefix, zero '> ', teaser stripped, Hermes kept!
        tc_alert = replace(
            ALERT,
            entity="Alphabet / Google",
            category="AI LEAK",
            title="@testingcatalog: Google AI subscription support is coming to OpenClaw from December 2, it seems.",
            summary=(
                '> Earlier this month, we\'ve got some teasers, ponting to December 2 as a "starting point". '
                "> Besides that, we know that Google AI sub support is in the works on Hermes as well."
            ),
        )
        tc_body = _ntfy_body(tc_alert)
        tc_lines = tc_body.splitlines()
        self.assertEqual(len(tc_lines), 2)
        self.assertEqual(tc_lines[0], "Google AI subscription support is coming to OpenClaw from December 2, it seems.")
        self.assertEqual(tc_lines[1], "Besides that, we know that Google AI sub support is in the works on Hermes as well.")
        self.assertNotIn("> ", tc_body)
        self.assertNotIn("teasers", tc_body)

        # 5. _select_best_detail picks factual cause/numbers over filler and vague hype!
        picked = _select_best_detail(
            "Google doubles Gemini API free tier limits",
            (
                "We're thrilled to share this historic new chapter for our amazing community! "
                "Stay tuned for more details coming soon. "
                "The update raises free daily limits from 1,000 to 2,000 requests because developers hit rate limits during peak traffic. "
                "Click here to read more on our blog."
            ),
            max_chars=220,
        )
        self.assertEqual(
            picked,
            "The update raises free daily limits from 1,000 to 2,000 requests because developers hit rate limits during peak traffic.",
        )
        self.assertEqual(
            _select_best_detail(
                "Nvidia launches Nemotron update",
                "We are so excited to share this! Stay tuned for more details and follow us for updates.",
            ),
            "",
        )

        # 6. Joined newline-separated sentences without trailing period get a clean period separator.
        joined_x = _select_best_detail(
            "Anthropic has added a new Opus Next test checkpoint in stealth testing",
            (
                "unlike the previous ckpt which has a JV of 30 on xhigh, this one has double that (60) so it is likely to think longer\n"
                "they usually raise these effort levels for the final ckpts before a public release"
            ),
            max_chars=300,
        )
        self.assertIn("so it is likely to think longer. They usually raise these effort levels", joined_x)

        # 7. Complete sentences beat truncated '...' RSS fragments (SCMP DeepSeek V4 Pro regression).
        scmp_picked = _select_best_detail(
            "DeepSeek flags safety concerns ahead of flagship AI launch",
            (
                "A third-party safety evaluation of DeepSeek's flagship V4 Pro model flagged autonomous replication concerns before public release. "
                "The researchers said the model showed \"limited ability\" to copy itself across 40% of clusters though it resisted..."
            ),
            max_chars=170,
        )
        self.assertIn("flagship V4 Pro model", scmp_picked)
        self.assertFalse(scmp_picked.endswith("resisted..."))

        # 8. Raw @handles and "Update on this:" inside quote notes are stripped; redundant promo quotes drop cleanly.
        self.assertEqual(
            _plain_english("(Re @itsnoahd: Update on this: This account has since been unbanned and I am back in action.)"),
            "(Re: This account has since been unbanned and I am back in action.)",
        )
        self.assertEqual(
            _select_best_detail(
                "Nemotron-Labs-VisualCreation pairs a new image model with visual tokens and code.",
                "(Re @Kongkong: Nemotron-Labs-VisualCreation visual tokens and code for images.)",
            ),
            "",
        )

        # 9. Incomplete table/list lead-in sentences ending in ':' are rejected cleanly.
        self.assertEqual(
            _select_best_detail(
                'Google Antigravity ACP using "custom-agent" consumes 4x quota per token',
                (
                    "Starting in agy 1.5.17, running custom-agent consumes 4.00x Gemini weekly quota per token compared to 1.5.16. "
                    "Normalizing each run by native token usage at API rates ($3/M input, $15/M output):"
                ),
                max_chars=300,
            ),
            "Starting in agy 1.5.17, running custom-agent consumes 4.00x Gemini weekly quota per token compared to 1.5.16.",
        )

        # 10. Inverted-pyramid weighting + dangling back-reference guard prevent deep background history
        # ("Judge Jon Tigar denied it...") from hijacking lead paragraphs (TorrentFreak Nvidia/Adobe regression).
        tf_pool = (
            "Several book authors have filed an amended complaint accusing NVIDIA of seeding pirated books via BitTorrent, "
            "after downloading them from shadow libraries including Anna's Archive and LibGen. "
            "The filing claims internal staff discussed sharing datasets with Adobe researchers. "
            "Plaintiffs seek statutory copyright damages over the training corpus. "
            "The copyright dispute has been winding through California federal court since 2024. "
            "Earlier this year, NVIDIA asked the court to dismiss the BitTorrent piracy claims. "
            "The request didn't get very far. "
            "Judge Jon Tigar denied it, noting that the complaint mentioned BitTorrent only once, in a description of the "
            'pirate site Bibliotik, while describing the file-sharing protocol as "merely a tool, not a library or dataset."'
        )
        tf_picked = _select_best_detail(
            "Nvidia Seeded Pirated Books and Shared Them with Adobe, Authors Allege",
            tf_pool,
            max_chars=240,
        )
        self.assertIn("amended complaint accusing NVIDIA of seeding pirated books via BitTorrent", tf_picked)
        self.assertNotIn("Judge Jon Tigar denied it", tf_picked)

        # TechCrunch vague ledes still yield to concrete factual sentences at position 1.
        tc_openai_picked = _select_best_detail(
            "OpenAI's new countersuit accuses Apple of blocking AI rivals",
            (
                "After Apple sued OpenAI this summer, OpenAI has fired back with a new countersuit of its own. "
                "The filing alleges Apple pressured hardware suppliers and app partners to restrict rival AI assistants across iOS devices."
            ),
            max_chars=160,
        )
        self.assertIn("pressured hardware suppliers", tc_openai_picked)
        self.assertNotIn("fired back", tc_openai_picked)

    @patch("notifier.requests.post")
    def test_ntfy_idn_click_url_is_punycoded_and_ascii_safe(self, post):
        post.return_value = Mock(status_code=200, json=lambda: {"event": "message", "id": "idn-1"})
        idn_alert = replace(ALERT, url="https://bücher.example/pfad?q=ü")
        self.notifier.send("ntfy", idn_alert)
        click = post.call_args.kwargs["headers"]["X-Click"]
        click.encode("ascii")
        self.assertIn("xn--bcher-kva.example", click)
        self.assertIn("%C3%BC", click)

    @patch("notifier.sleep")
    @patch("notifier.requests.post")
    def test_ntfy_429_retries_once_with_bounded_retry_after(self, post, pause):
        post.side_effect = [
            Mock(status_code=429, headers={"Retry-After": "30"}),
            Mock(status_code=200, json=lambda: {"event": "message", "id": "ok-after-429"}),
        ]
        self.notifier.send("ntfy", ALERT)
        self.assertEqual(post.call_count, 2)
        pause.assert_called_once_with(10.0)

        pause.reset_mock()
        post.reset_mock()
        post.side_effect = [
            Mock(status_code=429, headers={}),
            Mock(status_code=429, headers={}),
        ]
        with self.assertRaises(DeliveryError) as exc:
            self.notifier.send("ntfy", ALERT)
        self.assertFalse(exc.exception.uncertain)
        self.assertEqual(post.call_count, 2)
        pause.assert_called_once_with(2.0)

    @patch("notifier.requests.post")
    def test_ntfy_502_503_504_are_not_uncertain(self, post):
        for status in (502, 503, 504):
            with self.subTest(status=status):
                post.return_value = Mock(status_code=status)
                with self.assertRaises(DeliveryError) as exc:
                    self.notifier.send("ntfy", ALERT)
                self.assertFalse(exc.exception.uncertain)

    @patch("notifier.time", return_value=100000)
    def test_hosted_ntfy_cap_respects_provider_limit_and_lower_override(self, _now):
        for host, configured, expected in (
            ("ntfy.sh", 300, 250), ("ntfy.sh", 125, 125), ("ntfy.example", 300, 300),
        ):
            with self.subTest(host=host, configured=configured):
                target = f"https://{host}/topic"
                notifier = Notifier(replace(self.settings, ntfy_url=target, max_sends_per_24h=configured))
                state = Mock()
                notifier._reserve_ntfy_attempt(state, target)
                state.reserve_ntfy_attempt.assert_called_once_with(
                    target, 100000, self.settings.send_spacing_seconds, expected,
                )

    @patch("notifier.time")
    @patch("notifier.sleep")
    @patch("notifier.requests.post")
    def test_ntfy_spacing_and_24h_cap(self, post, pause, current_time):
        post.return_value = Mock(status_code=200, json=lambda: {"event": "message", "id": "spaced-1"})
        settings = replace(self.settings, send_spacing_seconds=3, max_sends_per_24h=2)

        def advance(seconds):
            current_time.return_value += seconds

        pause.side_effect = advance
        current_time.return_value = 200_000
        Notifier(settings).send("ntfy", ALERT)
        current_time.return_value += 1
        Notifier(settings).send("ntfy", ALERT)
        pause.assert_called_once()
        self.assertAlmostEqual(pause.call_args.args[0], 2.05, places=6)
        current_time.return_value += 3
        with self.assertRaises(DeliveryDeferred):
            Notifier(settings).send("ntfy", ALERT)
        self.assertEqual(post.call_count, 2)

    @patch("notifier.time")
    @patch("notifier.sleep")
    @patch("notifier.requests.post")
    def test_spacing_sleep_buffer_survives_early_wakeup_jitter(self, post, pause, current_time):
        post.return_value = Mock(status_code=200, json=lambda: {"event": "message", "id": "jitter-1"})
        settings = replace(self.settings, send_spacing_seconds=3, max_sends_per_24h=10)

        def advance_early(seconds):
            current_time.return_value += seconds - 0.01

        pause.side_effect = advance_early
        current_time.return_value = 300_000.0
        notifier = Notifier(settings)
        notifier.send("ntfy", ALERT)
        current_time.return_value += 1.0
        notifier.send("ntfy", ALERT)
        self.assertEqual(post.call_count, 2)
        pause.assert_called_once()
        self.assertAlmostEqual(pause.call_args.args[0], 2.05, places=6)

        pause.reset_mock()
        post.reset_mock()
        post.return_value = Mock(status_code=200, json=lambda: {"ok": True, "result": {"message_id": 9}})
        current_time.return_value = 400_000.0
        notifier.send("telegram", ALERT)
        current_time.return_value += 1.0
        notifier.send("telegram", ALERT)
        self.assertEqual(post.call_count, 2)
        pause.assert_called_once()
        self.assertAlmostEqual(pause.call_args.args[0], 2.05, places=6)

    @patch("notifier.Header", side_effect=UnicodeEncodeError("ascii", "x", 0, 1, "bad"))
    @patch("notifier.requests.post")
    def test_ntfy_header_encoding_error_raises_per_alert_delivery_error(self, post, _header):
        with self.assertRaises(DeliveryError) as exc:
            self.notifier.send("ntfy", ALERT)
        self.assertFalse(exc.exception.uncertain)
        self.assertTrue(exc.exception.per_alert)
        post.assert_not_called()

    @patch("config.load_dotenv")
    def test_watchlist_entities_and_ntfy_settings_parsing(self, _dotenv):
        env = {
            "NOTIFICATION_CHANNELS": "ntfy",
            "NTFY_URL": "https://ntfy.sh/private-topic-123",
            "NTFY_TOKEN": "tk_secret",
            "WATCHLIST_ENTITIES": "NVDA, amzn, google, z.ai, kimi, samsung",
        }
        with patch.dict(os.environ, env, clear=True):
            cfg = Settings.from_env(mode="once")
        self.assertEqual(cfg.ntfy_min_urgency, "high")
        self.assertEqual(
            cfg.enabled_entities,
            ("Nvidia", "Amazon", "Alphabet / Google", "Zhipu AI", "Moonshot AI", "Samsung"),
        )
        self.assertNotIn("private-topic-123", repr(cfg))
        self.assertNotIn("tk_secret", repr(cfg))

        with patch.dict(os.environ, env | {"WATCHLIST_ENTITIES": "cramer, burry, trump, cpi, fed"}, clear=True):
            macro_cfg = Settings.from_env(mode="once")
        self.assertEqual(
            macro_cfg.enabled_entities,
            ("Jim Cramer", "Michael Burry", "Donald Trump", "US Inflation", "Fed Rate"),
        )

        with patch.dict(os.environ, env | {"WATCHLIST_ENTITIES": "UnknownCo"}, clear=True):
            with self.assertRaisesRegex(ConfigurationError, "Unknown company"):
                Settings.from_env(mode="once")

        with patch.dict(os.environ, env | {"NTFY_MIN_URGENCY": "low"}, clear=True):
            with self.assertRaisesRegex(ConfigurationError, "high or critical"):
                Settings.from_env(mode="once")

    @patch("notifier.requests.post")
    def test_distinguishes_timeout_from_definite_rejection_and_hides_credentials(self, post):
        for failure, uncertain in (
            (requests.exceptions.ConnectTimeout("secret"), False),
            (requests.exceptions.ReadTimeout("secret"), True),
        ):
            with self.subTest(failure=failure):
                post.side_effect = failure
                with self.assertRaises(DeliveryError) as exc:
                    self.notifier.send("telegram", ALERT)
                self.assertEqual(exc.exception.uncertain, uncertain)
                self.assertNotIn("secret", str(exc.exception))
                self.assertTrue(exc.exception.__suppress_context__)

        post.side_effect = None
        for status, uncertain in ((429, False), (408, True), (502, True), (307, True)):
            with self.subTest(status=status):
                post.return_value = Mock(status_code=status)
                with self.assertRaises(DeliveryError) as exc:
                    self.notifier.send("telegram", ALERT)
                self.assertEqual(exc.exception.uncertain, uncertain)

    @patch("notifier.requests.post")
    def test_rejects_unconfirmed_success(self, post):
        post.return_value = Mock(status_code=200, json=lambda: {"ok": True})
        with self.assertRaises(DeliveryError) as exc:
            self.notifier.send("telegram", ALERT)
        self.assertTrue(exc.exception.uncertain)

    @patch("notifier.sleep")
    @patch("notifier.requests.post")
    def test_rate_limit_retries_after_server_delay(self, post, pause):
        post.side_effect = [
            Mock(status_code=429, json=lambda: {"parameters": {"retry_after": 75}}),
            Mock(status_code=200, json=lambda: {"ok": True, "result": {"message_id": 7}}),
        ]
        self.notifier.send("telegram", ALERT)
        self.assertEqual(post.call_count, 2)
        pause.assert_called_once_with(75)

    @patch("notifier.requests.post")
    def test_recipient_lock_blocks_all_sends(self, post):
        with self.assertRaisesRegex(DeliveryError, "must match"):
            Notifier(replace(self.settings, telegram_allowed_chat_id="124")).send("telegram", ALERT)
        post.assert_not_called()

    @patch("notifier.requests.post")
    def test_long_message_is_split_and_remainder_retries(self, post):
        long_alert = replace(ALERT, title="A" * 9000)
        post.side_effect = [
            Mock(status_code=200, json=lambda: {"ok": True, "result": {"message_id": 7}}),
            requests.ReadTimeout("private"),
        ]
        with self.assertRaises(DeliveryError):
            self.notifier.send("telegram", long_alert)
        first = post.call_args_list[0].kwargs["json"]["text"]
        post.side_effect = None
        post.return_value = Mock(status_code=200, json=lambda: {"ok": True, "result": {"message_id": 8}})
        self.notifier.send("telegram", long_alert)
        retried = [call.kwargs["json"]["text"] for call in post.call_args_list[2:]]
        self.assertNotIn(first, retried)
        self.assertTrue(all(len(chunk) <= 4096 for chunk in retried))
        self.assertTrue(retried[-1].endswith(ALERT.url))

    @patch("notifier.time")
    @patch("notifier.sleep")
    @patch("notifier.requests.post")
    def test_persistent_spacing_and_one_daily_cap_notice(self, post, pause, current_time):
        post.return_value = Mock(status_code=200, json=lambda: {"ok": True, "result": {"message_id": 7}})
        settings = replace(self.settings, send_spacing_seconds=3, max_sends_per_24h=3)

        def advance(seconds):
            current_time.return_value += seconds

        pause.side_effect = advance
        current_time.return_value = 100_000
        Notifier(settings).send("telegram", ALERT)
        current_time.return_value += 1
        Notifier(settings).send("telegram", ALERT)
        pause.assert_called_once()
        self.assertAlmostEqual(pause.call_args.args[0], 2.05, places=6)
        current_time.return_value += 3
        with self.assertRaisesRegex(DeliveryError, "cap"):
            Notifier(settings).send("telegram", ALERT)
        current_time.return_value += 3
        with self.assertRaisesRegex(DeliveryError, "cap"):
            Notifier(settings).send("telegram", ALERT)
        self.assertEqual(post.call_count, 3)
        self.assertIn("limit reached", post.call_args.kwargs["json"]["text"])


class WhatsAppTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.settings = Settings(
            notification_channels=("whatsapp",),
            whatsapp_access_token=WHATSAPP_ENV["WHATSAPP_ACCESS_TOKEN"],
            whatsapp_phone_number_id=WHATSAPP_ENV["WHATSAPP_PHONE_NUMBER_ID"],
            whatsapp_test_waba_id=WHATSAPP_ENV["WHATSAPP_TEST_WABA_ID"],
            whatsapp_to=WHATSAPP_ENV["WHATSAPP_TO"],
            whatsapp_allowed_to=WHATSAPP_ENV["WHATSAPP_ALLOWED_TO"],
            state_path=Path(directory.name) / "alerts.sqlite3",
        )
        get = patch("notifier.requests.get", side_effect=[
            Mock(status_code=200, json=lambda: {"data": [{"id": "120000000001"}]}),
            Mock(status_code=200, json=lambda: {"data": []}),
        ])
        self.get = get.start()
        self.addCleanup(get.stop)

    @patch("config.load_dotenv")
    def test_configuration_allows_whatsapp_only_and_requires_country_code(self, _dotenv):
        with patch.dict(os.environ, WHATSAPP_ENV, clear=True):
            result = Settings.from_env(mode="test")
        self.assertEqual(result.notification_channels, ("whatsapp",))
        self.assertEqual(result.whatsapp_to, WHATSAPP_ENV["WHATSAPP_TO"])
        self.assertNotIn(result.whatsapp_to, repr(result))
        self.assertNotIn(result.whatsapp_access_token, repr(result))

        with patch.dict(os.environ, WHATSAPP_ENV | {"WHATSAPP_TO": "2025550123"}, clear=True):
            with self.assertRaisesRegex(ConfigurationError, "international number"):
                Settings.from_env(mode="test")

    @patch("config.load_dotenv")
    def test_public_dry_run_accepts_whatsapp_without_credentials(self, _dotenv):
        with patch.dict(os.environ, {"NOTIFICATION_CHANNELS": "whatsapp"}, clear=True):
            settings = Settings.from_env(mode="once", dry_run=True)
        self.assertEqual(settings.notification_channels, ("whatsapp",))
        self.assertEqual(settings.whatsapp_access_token, "")

    def test_whatsapp_routes_high_critical_and_tests_with_other_channels(self):
        high = replace(ALERT, urgency="HIGH")
        notifier = Notifier(replace(self.settings, notification_channels=("telegram", "ntfy", "whatsapp")))
        self.assertEqual(notifier.channels(high), ("telegram", "ntfy", "whatsapp"))
        self.assertEqual(notifier.channels(ALERT), ("telegram", "ntfy", "whatsapp"))
        critical_only = Notifier(replace(self.settings, notification_channels=("telegram", "ntfy", "whatsapp"), ntfy_min_urgency="critical"))
        self.assertEqual(critical_only.channels(high), ("telegram", "whatsapp"))
        self.assertEqual(critical_only.channels(high, test=True), ("telegram", "ntfy", "whatsapp"))

    @patch("notifier.requests.post")
    def test_cloud_api_posts_only_service_text_with_https_link(self, post):
        post.return_value = Mock(status_code=200, json=lambda: {"messages": [{"id": "wamid.test"}]})
        Notifier(self.settings).send("whatsapp", ALERT)
        args, kwargs = post.call_args
        self.assertEqual(args[0], "https://graph.facebook.com/v27.0/120000000001/messages")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer fake-meta-token")
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(kwargs["json"], {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": WHATSAPP_ENV["WHATSAPP_TO"],
            "type": "text",
            "text": {
                "body": f"🚨 CRITICAL [AI Release] | Company & Labs\n{ALERT.title}\n{ALERT.url}",
                "preview_url": False,
            },
        })
        self.assertEqual(self.get.call_count, 2)
        self.assertTrue(all(not call.kwargs["allow_redirects"] for call in self.get.call_args_list))
        self.assertTrue(all(call.args[0].endswith("/120000000002/phone_numbers") for call in self.get.call_args_list))

    @patch("notifier.requests.post")
    def test_read_only_check_never_posts_or_creates_state(self, post):
        Notifier(self.settings).check_whatsapp_sender()
        post.assert_not_called()
        self.assertFalse(self.settings.state_path.exists())

    @patch("notifier.requests.post")
    def test_live_sender_and_unavailable_verification_never_post(self, post):
        for response in (
            Mock(status_code=200, json=lambda: {"data": [{"id": "120000000001"}]}),
            Mock(status_code=403),
            Mock(status_code=200, json=lambda: {"data": [], "paging": {"next": "https://example.com"}}),
        ):
            with self.subTest(status=response.status_code):
                self.get.side_effect = [
                    Mock(status_code=200, json=lambda: {"data": [{"id": "120000000001"}]}),
                    response,
                ]
                with patch("notifier.time", return_value=100_000 + self.get.call_count * 60):
                    with self.assertRaisesRegex(DeliveryError, "verification|live") as failure:
                        Notifier(self.settings).send("whatsapp", ALERT)
                self.assertFalse(failure.exception.uncertain)
        post.assert_not_called()

    @patch("notifier.requests.post")
    def test_mismatched_recipient_or_messaging_override_is_blocked(self, post):
        for settings in (
            replace(self.settings, whatsapp_to="+12025550124"),
            replace(self.settings, whatsapp_messaging_account_id="120000000003"),
        ):
            with self.assertRaises(DeliveryError):
                Notifier(settings).send("whatsapp", ALERT)
        self.get.assert_not_called()
        post.assert_not_called()

    @patch("notifier.requests.post")
    def test_strip_untrusted_links_and_controls_from_whatsapp_content(self, post):
        post.return_value = Mock(status_code=200, json=lambda: {"messages": [{"id": "wamid.test"}]})
        alert = replace(ALERT, title="Headline\u202e https://example.com/untrusted", url="http://127.0.0.1/")
        Notifier(self.settings).send("whatsapp", alert)
        body = post.call_args.kwargs["json"]["text"]["body"]
        self.assertTrue(body.endswith("\nHeadline"))
        self.assertNotIn("\u202e", body)
        self.assertNotIn("http", body)

    @patch("notifier.requests.post")
    def test_burst_and_daily_limits_survive_notifier_restarts(self, post):
        start = 100_000
        sender = self.settings.whatsapp_phone_number_id
        with AlertState(self.settings.state_path) as state:
            state.reserve_whatsapp_attempt(sender, start)
        with patch("notifier.time", return_value=start + 59):
            with self.assertRaisesRegex(DeliveryError, "60 seconds"):
                Notifier(self.settings).send("whatsapp", ALERT)
        with AlertState(self.settings.state_path) as state:
            for index in range(1, WHATSAPP_DAILY_LIMIT):
                state.reserve_whatsapp_attempt(sender, start + index * 60)
        with patch("notifier.time", return_value=start + WHATSAPP_DAILY_LIMIT * 60):
            with self.assertRaisesRegex(DeliveryError, "rolling 24 hours"):
                Notifier(self.settings).send("whatsapp", ALERT)
        self.get.assert_not_called()
        post.assert_not_called()

    @patch("notifier.requests.post")
    def test_closed_window_is_rejected_without_a_template_fallback(self, post):
        post.return_value = Mock(
            status_code=400,
            json=lambda: {"error": {"code": 131047, "message": "private raw error"}},
        )
        with self.assertRaisesRegex(DeliveryError, "24-hour window") as failure:
            Notifier(self.settings).send("whatsapp", ALERT)
        self.assertFalse(failure.exception.uncertain)
        self.assertNotIn("private raw error", str(failure.exception))
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs["json"]["type"], "text")
        self.assertNotIn("messaging_account_id", post.call_args.kwargs["json"])

    @patch("notifier.requests.post")
    def test_whatsapp_requires_a_message_id_to_confirm_acceptance(self, post):
        post.return_value = Mock(status_code=200, json=lambda: {"messages": [{"id": ""}]})
        with self.assertRaises(DeliveryError) as failure:
            Notifier(self.settings).send("whatsapp", ALERT)
        self.assertTrue(failure.exception.uncertain)


class ExpandedPlainEnglishAndQuietHoursTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state_path = Path(directory.name) / "alerts.sqlite3"
        self.settings = Settings(
            notification_channels=("ntfy",),
            send_spacing_seconds=0,
            state_path=self.state_path,
            ntfy_url="https://ntfy.example/topic",
            ntfy_token="test-ntfy-token",
        )

    def test_expanded_jargon_translation_and_idempotency(self):
        cases = [
            (
                "Anthropic reaches $10B ARR across enterprise accounts",
                "Anthropic reaches $10B annual recurring revenue (ARR) across enterprise accounts",
            ),
            (
                "Anthropic reaches $10B annual recurring revenue (ARR) across enterprise accounts",
                "Anthropic reaches $10B annual recurring revenue (ARR) across enterprise accounts",
            ),
            (
                "Meta boosts 2026 capex to $65B for AI data centers",
                "Meta boosts 2026 capital spending to $65B for AI data centers",
            ),
            (
                "Capex surges 40% at Amazon Web Services",
                "Capital spending surges 40% at Amazon Web Services",
            ),
            (
                "TSMC expands CoWoS capacity by 50% for Nvidia GPUs",
                "TSMC expands advanced chip packaging (CoWoS) capacity by 50% for Nvidia GPUs",
            ),
            (
                "AMD Instinct MI400 faces CoWoS packaging bottleneck",
                "AMD Instinct MI400 faces CoWoS packaging bottleneck",
            ),
            (
                "DOJ files complaint against Google search deals",
                "US Justice Department files complaint against Google search deals",
            ),
            (
                "US DOJ probes Nvidia over AI accelerator supply",
                "US Justice Department probes Nvidia over AI accelerator supply",
            ),
            (
                "US Justice Department (DOJ) probes Nvidia",
                "US Justice Department (DOJ) probes Nvidia",
            ),
            (
                "FTC opens inquiry into Microsoft cloud licensing",
                "US antitrust regulator (FTC) opens inquiry into Microsoft cloud licensing",
            ),
            (
                "FTC files antitrust lawsuit against Meta Platforms",
                "FTC files antitrust lawsuit against Meta Platforms",
            ),
            (
                "Federal Trade Commission (FTC) reviews AI partnership",
                "Federal Trade Commission (FTC) reviews AI partnership",
            ),
            (
                'Google Antigravity ACP using "custom-agent" consumes 4x quota per token',
                'Google Antigravity agent protocol (ACP) using "custom-agent" consumes 4x quota per token',
            ),
            (
                "ACP expands retail distribution network",
                "ACP expands retail distribution network",
            ),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                once = _plain_english(raw)
                self.assertEqual(once, expected)
                # Strictly idempotent: running a second time produces the exact same string.
                self.assertEqual(_plain_english(once), once)

    def test_in_quiet_hours_normal_and_midnight_wrap(self):
        self.assertFalse(_in_quiet_hours("", datetime(2026, 11, 24, 3, 0, tzinfo=timezone.utc)))
        self.assertFalse(_in_quiet_hours("invalid", datetime(2026, 11, 24, 3, 0, tzinfo=timezone.utc)))
        self.assertFalse(_in_quiet_hours("01:00-01:00", datetime(2026, 11, 24, 1, 0, tzinfo=timezone.utc)))
        self.assertFalse(_in_quiet_hours("25:00-07:00", datetime(2026, 11, 24, 3, 0, tzinfo=timezone.utc)))

        # Normal window: 01:00-07:00 UTC
        self.assertFalse(_in_quiet_hours("01:00-07:00", datetime(2026, 11, 24, 0, 59, tzinfo=timezone.utc)))
        self.assertTrue(_in_quiet_hours("01:00-07:00", datetime(2026, 11, 24, 1, 0, tzinfo=timezone.utc)))
        self.assertTrue(_in_quiet_hours("01:00-07:00", datetime(2026, 11, 24, 6, 59, tzinfo=timezone.utc)))
        self.assertFalse(_in_quiet_hours("01:00-07:00", datetime(2026, 11, 24, 7, 0, tzinfo=timezone.utc)))

        # Midnight-wrapping window: 19:30-01:30 UTC
        self.assertFalse(_in_quiet_hours("19:30-01:30", datetime(2026, 11, 24, 19, 29, tzinfo=timezone.utc)))
        self.assertTrue(_in_quiet_hours("19:30-01:30", datetime(2026, 11, 24, 19, 30, tzinfo=timezone.utc)))
        self.assertTrue(_in_quiet_hours("19:30-01:30", datetime(2026, 11, 24, 23, 59, tzinfo=timezone.utc)))
        self.assertTrue(_in_quiet_hours("19:30-01:30", datetime(2026, 11, 25, 0, 30, tzinfo=timezone.utc)))
        self.assertTrue(_in_quiet_hours("19:30-01:30", datetime(2026, 11, 25, 1, 29, tzinfo=timezone.utc)))
        self.assertFalse(_in_quiet_hours("19:30-01:30", datetime(2026, 11, 25, 1, 30, tzinfo=timezone.utc)))
        self.assertFalse(_in_quiet_hours("19:30-01:30", datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)))

    @patch("notifier.requests.post")
    def test_ntfy_quiet_hours_silences_high_but_keeps_critical_at_max_priority(self, post):
        post.return_value = Mock(status_code=200, json=lambda: {"event": "message", "id": "qh-1"})

        class _QuietSettings:
            def __init__(self, base: Settings, quiet_hours_utc: str) -> None:
                self._base = base
                self.quiet_hours_utc = quiet_hours_utc

            def __getattr__(self, name: str):
                return getattr(self._base, name)

        quiet_notifier = Notifier(_QuietSettings(self.settings, "19:30-01:30"))
        high_alert = replace(ALERT, urgency="HIGH")
        critical_alert = replace(ALERT, urgency="CRITICAL")

        # Inside midnight-wrapping quiet window (22:00 UTC): HIGH -> "2", CRITICAL -> "5"
        with patch("notifier._in_quiet_hours", side_effect=lambda w: _in_quiet_hours(w, datetime(2026, 11, 24, 22, 0, tzinfo=timezone.utc))):
            quiet_notifier.send("ntfy", high_alert)
            self.assertEqual(post.call_args.kwargs["headers"]["X-Priority"], "2")

            quiet_notifier.send("ntfy", critical_alert)
            self.assertEqual(post.call_args.kwargs["headers"]["X-Priority"], "5")

        # Outside quiet window (12:00 UTC): HIGH -> "4"
        with patch("notifier._in_quiet_hours", side_effect=lambda w: _in_quiet_hours(w, datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc))):
            quiet_notifier.send("ntfy", high_alert)
            self.assertEqual(post.call_args.kwargs["headers"]["X-Priority"], "4")

