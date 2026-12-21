import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from filters import (
    LOW_QUALITY_PUBLISHERS,
    TRUSTED_NEWS_PUBLISHERS,
    ImportanceFilter,
    _issuer,
    classify,
)
from models import Candidate


def candidate(title, *, url="https://example.org/news/1", kind="news", source="Reuters", **fields):
    return Candidate(title, url, source, kind, **fields)


class RuleTests(unittest.TestCase):
    def test_denial_and_trailing_poll_attribution_are_not_confirmations(self):
        for title in (
            "Google has not announced Gemini 4 Live",
            "Google has not yet publicly released Gemini 4 Live",
            "Fed raises rates by 25 basis points: Reuters poll",
        ):
            with self.subTest(title=title):
                self.assertIsNone(classify(candidate(title)))
        self.assertEqual(classify(candidate("Fed raises rates by 25 basis points")).category, "FED RATE")
        release = classify(candidate(
            "Introducing Gemini 4 Live and Gemini 4 Live Translate",
            entity="Alphabet / Google", source="Google Gemini Blog", verified=True,
        ))
        self.assertEqual(release.title, "Google introduced Gemini 4 Live and Gemini 4 Live Translate")

    def test_fed_forecasts_and_irrelevant_mentions_do_not_trigger_critical_alerts(self):
        for title in (
            "Fed to raise interest rates this month and again early next year",
            "Reuters poll: Fed raises rates in December, then holds through spring",
            "Fed will hold key rates near 4% for years, Fed Chair Powell says",
            "Nvidia GPU Prices Defy Market Turmoil: Silicon Data",
        ):
            with self.subTest(title=title):
                self.assertIsNone(classify(candidate(
                    title, summary="Investors are watching uncertainty over U.S. export controls.",
                )))
        for title in (
            "Fed cuts interest rates as investors expect another cut in March",
            "Fed rate cut of 25 basis points follows three months of unchanged rates",
            "US central bank cuts interest rates as Fed chair Powell flags mounting risks",
            "Federal Reserve issues FOMC statement",
        ):
            with self.subTest(title=title):
                result = classify(candidate(title))
                self.assertIsNotNone(result)
                self.assertEqual((result.category, result.urgency), ("FED RATE", "CRITICAL"))

    def test_conference_arrival_and_past_employer_are_not_company_events(self):
        self.assertIsNone(classify(candidate(
            "Nvidia’s Huang Arrives at GTC Expo and Takes the Stage",
            summary="Lawmakers demand Nvidia turn over a redacted safety report.",
        )))
        for title in (
            "Former Google AI Scientist Dean Raises $1.2 Billion, FT Says",
            "Google’s former top scientist raises $1.2bn for AI start-up",
        ):
            with self.subTest(title=title):
                self.assertIsNone(classify(candidate(title)))
        raised = classify(candidate("Alphabet-backed startup raises $1.2 billion in Series B funding"))
        self.assertEqual(raised.entity, "Alphabet / Google")
        hearing = classify(candidate("Nvidia CEO back on Capitol Hill as company's top lawyer is grilled by lawmakers"))
        self.assertEqual((hearing.category, hearing.urgency), ("REGULATORY", "CRITICAL"))

    def test_model_launch_uses_the_title_and_does_not_credit_a_future_variant(self):
        launched = classify(candidate("Google launches Gemini 4 Live", url="https://example.org/launch"))
        with_recap = classify(candidate(
            "Google launches Gemini 4 Live", url="https://example.org/recap",
            summary="Google also releases Ember, a text model.",
        ))
        self.assertTrue({key for key in launched.keys if key.startswith("story:")})
        self.assertEqual(
            {key for key in launched.keys if key.startswith(("story:", "event:"))},
            {key for key in with_recap.keys if key.startswith(("story:", "event:"))},
        )
        partial = classify(candidate("Google launches Gemini 4 Live and Gemini 4 Live Translate remains in testing"))
        self.assertFalse(partial.covered_releases)
        for title in (
            "Google will introduce Gemini 4 Live and Gemini 4 Live Translate next month",
            "Google launches a pilot for Gemini 4 Live and Gemini 4 Live Translate",
            "Google announces a patch for Gemini 4 Live across devices",
        ):
            with self.subTest(title=title):
                result = classify(candidate(title))
                if result is not None:
                    self.assertFalse(result.covered_releases)
                    self.assertFalse(set(result.keys) & set(launched.keys))

    def test_tracker_claim_does_not_confirm_a_launch(self):
        fields = dict(kind="social", account="@testingcatalog", verified=True)
        self.assertIsNone(classify(candidate("BREAKING: Gemini 4 Live is now available!", **fields)))
        self.assertIsNone(classify(candidate(
            "Anthropic has ended the stealth testing for the current checkpoints of Opus Next", **fields,
        )))
        sighting = classify(candidate("Gemini 4 Live spotted in Google Cloud billing catalog"))
        launch = classify(candidate("Google launches Gemini 4 Live", url="https://example.org/official"))
        self.assertEqual(sighting.category, "AI LEAK")
        self.assertTrue(set(sighting.superseded_by) & set(launch.keys))
        self.assertFalse(set(sighting.keys) & set(launch.keys))

    def test_forecasts_retail_discounts_and_promotional_updates_do_not_push(self):
        for title, fields in (
            ("Wall St brokerages expect Fed to raise rates in 2027 as inflation persists", {}),
            ("AceMagic's Panther Lake mini PC gets $260 discount on Amazon", {"source": "Tom's Hardware"}),
            ("Get the latest updates on how Amazon supports small businesses, creates jobs and develops educational programs near AWS data centers", {"entity": "Amazon", "verified": True}),
            ("We're now live! Watch NVIDIA leaders live from GTC", {"kind": "social", "account": "@nvidiaai", "verified": True}),
            ("OpenAI struggles to close $20 billion funding round as investors balk at its valuation", {"source": "The Decoder"}),
            ("OpenAI struggles to close $20 billion fundraise as investor doubts grow, FT reports", {}),
            ("Amazon boasts about having an insane 1T base model that beats Kimi-K3 but then don't release it", {"kind": "social", "account": "@testingcatalog", "verified": True}),
        ):
            with self.subTest(title=title):
                self.assertIsNone(classify(candidate(title, **fields)))

    def test_multi_company_tracker_recap_cannot_misattribute_quota_news(self):
        fields = dict(kind="social", source="X: AI Leak & Release Trackers", account="@testingcatalog", verified=True)
        quota = (
            "Antigravity reset Gemini quota again and is removing Gemini 3.8 Flash "
            "and Gemini 4 Argon from the selector."
        )
        for recap in (
            f"AI updates today\n- Anthropic releases the Claude Watch app.\n- {quota}\n- OpenAI announces a model.",
            f"Anthropic releases the Claude Watch app. {quota} OpenAI announces a model.",
        ):
            self.assertIsNone(classify(candidate(recap, **fields)))
        alert = classify(candidate(quota, **fields))
        self.assertEqual((alert.entity, alert.category), ("Alphabet / Google", "AI ACCESS"))

    def test_orbital_hardware_rewrites_share_an_identity_but_ground_launch_does_not(self):
        headlines = (
            "NVIDIA Launches Vera Rubin NVL72 Space Computing Platform in Partnership With SpaceX",
            "Nvidia develops GPU system for space that will launch next year with SpaceX",
            "Nvidia unveils Kyber Galaxy to put 72 Rubin GPUs on solar-powered SpaceX satellites",
            "NVIDIA and AWS Bring Vera Rubin to General Availability on Amazon EC2",
        )
        alerts = [
            classify(candidate(title, url=f"https://example.org/{i}", entity="Nvidia", verified=True))
            for i, title in enumerate(headlines)
        ]
        for alert in alerts:
            self.assertIsNotNone(alert)
        for alert in alerts[:3]:
            self.assertIn("story:rubin-orbital-computing", alert.keys)
        self.assertNotIn("story:rubin-orbital-computing", alerts[3].keys)
        partnership = classify(candidate(
            "Nvidia partners with SpaceX to launch datacenters into space",
            url="https://example.org/spacex-deal",
        ))
        self.assertIsNotNone(partnership)
        self.assertIn("story:rubin-orbital-computing", partnership.keys)
        self.assertIsNone(classify(candidate(
            "The Morning Risk Report: Google’s AI School Push Faces Backlash",
            source="Wall Street Journal",
        )))
        self.assertIsNotNone(classify(candidate(
            "Google’s AI school push faces backlash from parents and teachers",
            source="Reuters",
        )))
        self.assertIsNone(classify(candidate(
            "Meta Announces Quarterly Cash Dividend",
            source="Meta Investor Press Releases", entity="Meta", verified=True,
        )))
        self.assertIsNone(classify(candidate(
            "Anthropic data centre partner looks to raise $5bn in first post-IPO deal",
            source="Financial Times",
        )))
        self.assertIsNone(classify(candidate(
            "The closed-loop cooling myth: What the label gets wrong about data center water use",
            source="Amazon News", entity="Amazon", verified=True,
        )))

    def test_named_open_model_and_numbered_launch_order_are_real_events(self):
        model = classify(candidate(
            "MedGemma 2: Google unveils open model for health AI",
            source="Reuters",
        ))
        self.assertIsNotNone(model)
        self.assertEqual((model.entity, model.category), ("Alphabet / Google", "AI RELEASE"))
        order = classify(candidate(
            "Amazon orders 120 Blue Origin launches to challenge Starlink",
            source="Reuters",
        ))
        self.assertIsNotNone(order)
        self.assertEqual((order.entity, order.category), ("Amazon", "DEAL / M&A"))
        self.assertIsNone(classify(candidate(
            "MedGemma 2: Google unveils open model for health AI",
            source="Deccan Herald",
        )))
        self.assertIsNone(classify(candidate(
            "Google launches Pillowfort AI tool to create games: features and how it works",
            source="Reuters",
        )))
        self.assertIsNone(classify(candidate(
            "Google Launches YouTube Insights for advertiser measurement",
            source="Reuters",
        )))

    def test_partners_share_an_expansion_story_across_entities(self):
        openai = classify(candidate(
            "OpenAI and AWS expand partnership at re:Invent",
            source="OpenAI News", verified=True, url="https://openai.example/aws",
        ))
        aws = classify(candidate(
            "Amazon's AWS expands its partnership with OpenAI", url="https://reuters.example/partnership",
        ))
        self.assertNotEqual(openai.entity, aws.entity)
        self.assertEqual(
            {key for key in openai.keys if key.startswith("story:")},
            {key for key in aws.keys if key.startswith("story:")},
        )
        self.assertTrue(any(key.startswith("story:partnership-expansion:") for key in openai.keys))

    def test_corporate_compliance_rewrites_leave_the_subpoena_distinct(self):
        press_release = classify(candidate(
            "NVIDIA Announces Expanded National Security and Export Controls Compliance Programs",
            source="Nvidia Press Releases", entity="Nvidia", verified=True, url="https://nvidia.example/compliance",
        ))
        rewrite = classify(candidate(
            "Nvidia cracks down on Chinese chip smuggling with new GPU tracking mandate",
            source="The Register", url="https://register.example/tracking",
        ))
        subpoena = classify(candidate(
            "DOJ Sent Nvidia Subpoenas for Help in Chip Smuggling Probes",
            source="Bloomberg", url="https://bloomberg.example/subpoena",
        ))
        self.assertIsNone(press_release)
        self.assertIn("story:nvidia-export-compliance", rewrite.keys)
        self.assertTrue(set(rewrite.keys).isdisjoint(subpoena.keys))
        self.assertEqual((subpoena.category, subpoena.urgency), ("REGULATORY", "CRITICAL"))

    def test_unreleased_model_is_not_a_launch_and_stays_outside_a_joint_release(self):
        self.assertIsNone(classify(candidate(
            "When released, it will be the first realtime voice model based on the Gemini 4 series.",
            kind="social", source="X @geminiapp", account="geminiapp", verified=True,
            entity="Alphabet / Google",
        )))
        joint = classify(candidate(
            "Introducing Gemini 4 Live and Gemini 4 Live Translate while Gemini 4 Ultra remains in testing",
            entity="Alphabet / Google", source="Google Gemini Blog", verified=True,
            url="https://example.org/joint",
        ))
        aside = classify(candidate(
            "Google launches Gemini 4 Live and Gemini 4 Flash, while Gemini 4 Ultra is still in testing",
            url="https://example.org/aside",
        ))
        live = classify(candidate("Google launches Gemini 4 Live", url="https://example.org/live"))
        translate = classify(candidate(
            "Google launches Gemini 4 Live Translate", url="https://example.org/translate",
        ))
        flash = classify(candidate("Google launches Gemini 4 Flash", url="https://example.org/flash"))
        ultra = classify(candidate("Google launches Gemini 4 Ultra", url="https://example.org/ultra"))
        for alert in (joint, aside, live, translate, flash, ultra):
            self.assertIsNotNone(alert)
        self.assertTrue(set(joint.covered_releases) & set(live.keys))
        self.assertTrue(set(joint.covered_releases) & set(translate.keys))
        self.assertFalse(set(joint.covered_releases) & set(ultra.keys))
        self.assertFalse(set(joint.keys) & set(ultra.keys))
        self.assertTrue(set(aside.covered_releases) & set(live.keys))
        self.assertTrue(set(aside.covered_releases) & set(flash.keys))
        self.assertFalse(set(aside.covered_releases) & set(ultra.keys))

    def test_private_beta_public_launch_and_retirement_use_different_identities(self):
        beta = classify(candidate("Google releases Gemini 4 Live in private beta"))
        public = classify(candidate("Google launches Gemini 4 Live", url="https://example.org/public"))
        retired = classify(candidate("Google retires Gemini 4 Live", url="https://example.org/retired"))
        self.assertEqual(
            (beta.category, public.category, retired.category),
            ("AI RELEASE", "AI RELEASE", "AI RELEASE"),
        )

        def identity(alert):
            return {key for key in alert.keys if key.startswith(("event:", "story:"))}

        self.assertTrue(identity(beta).isdisjoint(identity(public)))
        self.assertTrue(identity(public).isdisjoint(identity(retired)))
        self.assertTrue(identity(beta).isdisjoint(identity(retired)))

    def test_compliance_program_does_not_share_an_export_control_event(self):
        program = classify(candidate(
            "NVIDIA Announces Expanded National Security and Export Controls Compliance Programs",
            source="Nvidia Press Releases", entity="Nvidia", verified=True,
        ))
        action = classify(candidate("US tightens Nvidia export controls as past restrictions backfire"))
        self.assertIsNone(program)
        self.assertEqual((action.category, action.urgency), ("REGULATORY", "CRITICAL"))

    def test_disclosed_shipment_review_and_filing_delay_are_one_critical_event(self):
        review = classify(candidate(
            "Nvidia Flags Taiwan Chip Shipments in US Compliance Review",
            source="Bloomberg",
            url="https://bloomberg.example/taiwan-review",
        ))
        combined = classify(candidate(
            "Nvidia probes Taiwan shipments, delays earnings filing",
            source="Nikkei Asia",
            url="https://nikkei.example/nvidia-filing",
        ))
        weakness = classify(candidate(
            "Nvidia delays its quarterly earnings report after a material weakness in internal controls",
            source="Financial Times",
            url="https://ft.example/nvidia-controls",
        ))
        self.assertEqual((review.entity, review.category, review.urgency), ("Nvidia", "REGULATORY", "CRITICAL"))
        review_event = {key for key in review.keys if key.startswith("event:")}
        self.assertTrue(review_event)
        self.assertEqual(review_event, {key for key in combined.keys if key.startswith("event:")})
        self.assertEqual(review_event, {key for key in weakness.keys if key.startswith("event:")})
        self.assertIsNone(classify(candidate("Nvidia may delay its quarterly earnings filing")))
        self.assertIsNone(classify(candidate(
            "He speaks about Nvidia's decision to delay release of a SEC report and the tech giant's future",
            source="Bloomberg",
        )))
        self.assertIsNone(classify(candidate(
            "Jay Goldberg, a Seaport Securities analyst, says Nvidia's CEO could be fired again",
            source="Bloomberg",
        )))
        testimony = classify(candidate("Jensen Huang’s closed-door House testimony: five takeaways"))
        self.assertTrue(review_event.isdisjoint(testimony.keys if testimony else ()))

    def test_one_liner_drops_technical_and_editorial_asides(self):
        self.assertIsNone(
            classify(candidate("NVIDIA Beats Earnings Expectations as Stock Tests 2022 Oversold Levels"))
        )
        earnings = classify(candidate("NVIDIA Reports Q3 Earnings as Stock Tests 2022 Oversold Levels"))
        self.assertIsNone(classify(candidate("Trump announces new tariffs, undeterred by midterms defeat")))
        tariffs = classify(candidate("Trump imposes 25% tariffs on imported chips, undeterred by midterms defeat"))
        self.assertIsNotNone(earnings)
        self.assertIsNotNone(tariffs)
        self.assertEqual(earnings.title, "NVIDIA Reports Q3 Earnings")
        self.assertEqual(tariffs.title, "Trump imposes 25% tariffs on imported chips")

    def test_ticker_alias_coverage(self):
        examples = {
            "NVDA": "Nvidia", "AMZN": "Amazon", "GOOGL": "Alphabet / Google", "MSFT": "Microsoft",
            "META": "Meta", "AMD": "AMD", "INTC": "Intel", "MU": "Micron",
            "000660.KS": "SK Hynix", "005930.KS": "Samsung", "SNDK": "SanDisk",
            "WDC": "Western Digital", "TSM": "TSMC", "AVGO": "Broadcom", "BABA": "Alibaba",
        }
        for ticker, entity in examples.items():
            with self.subTest(ticker=ticker):
                alert = classify(candidate(f"{ticker} board approves a $5 billion stock buyback"))
                self.assertEqual((alert.entity, alert.category), (entity, "GOVERNANCE"))

    def test_relevant_headlines(self):
        examples = {
            "Nvidia declares a $0.01 quarterly dividend": ("Nvidia", "GOVERNANCE", "HIGH"),
            "Intel names Jane Doe as its next CEO": ("Intel", "GOVERNANCE", "HIGH"),
            "Microsoft CEO to step down in March": ("Microsoft", "GOVERNANCE", "HIGH"),
            "Nvidia announces a 10-for-1 stock split": ("Nvidia", "GOVERNANCE", "HIGH"),
            "SEC subpoenas Nvidia over its reporting practices": ("Nvidia", "REGULATORY", "CRITICAL"),
            "EU fines Google in antitrust ruling": ("Alphabet / Google", "REGULATORY", "CRITICAL"),
            "US allows Nvidia to sell H200 chips to China": ("Nvidia", "REGULATORY", "CRITICAL"),
            "Meta reports third quarter 2026 results": ("Meta", "EARNINGS", "CRITICAL"),
            "Micron lowers its full-year revenue outlook": ("Micron", "EARNINGS", "CRITICAL"),
            "DeepMind introduces Gemini 3.2 Flash": ("Alphabet / Google", "AI RELEASE", "HIGH"),
            "OpenAI releases GPT-5.5.": ("OpenAI", "AI RELEASE", "HIGH"),
            "Anthropic unveils Claude Sonnet 5": ("Anthropic", "AI RELEASE", "HIGH"),
            "xAI launches Grok 6": ("xAI", "AI RELEASE", "HIGH"),
            "DeepSeek releases DeepSeek-V4": ("DeepSeek", "AI RELEASE", "HIGH"),
            "Qwen releases Qwen4": ("Alibaba", "AI RELEASE", "HIGH"),
            "Moonshot AI releases Kimi K3": ("Moonshot AI", "AI RELEASE", "HIGH"),
            "Zhipu launches GLM-6": ("Zhipu AI", "AI RELEASE", "HIGH"),
            "Z.ai releases GLM-5.3": ("Zhipu AI", "AI RELEASE", "HIGH"),
            "Amazon reports third quarter 2026 results": ("Amazon", "EARNINGS", "CRITICAL"),
            "Amazon launches Nova 2 Pro": ("Amazon", "AI RELEASE", "HIGH"),
            "Samsung Electronics reports quarterly financial results": ("Samsung", "EARNINGS", "CRITICAL"),
            "ByteDance releases Seedance 3": ("ByteDance", "AI RELEASE", "HIGH"),
            "OpenAI lowers API prices for GPT-5": ("OpenAI", "AI PRICING", "HIGH"),
        }
        for title, expected in examples.items():
            with self.subTest(title=title):
                alert = classify(candidate(title))
                self.assertIsNotNone(alert)
                self.assertEqual((alert.entity, alert.category, alert.urgency), expected)

    def test_noise_and_unrelated_issuers(self):
        headlines = [
            "Opinion: Nvidia should increase its dividend",
            "Nvidia earnings preview: What to expect",
            "Microsoft will report financial results next month",
            "Nvidia shares jump after earnings results",
            "Palantir reports quarterly earnings while Nvidia slips",
            "Nvidia analysts raise guidance ahead of earnings",
            "Why investors are watching Nvidia's next stock split",
            "SEC charges consultant for insider trading in Nvidia shares",
            "Google updates guidance for developers using AI Studio",
            "A fake screenshot says that MU could pay a dividend",
            "mu board declares a first dividend",
            "OpenAI product news: A redesigned interface arrives",
            "OpenAI rumored to release GPT-5.5",
            "Google launches a Gemma 3 LoRA adapter",
        ]
        for title in headlines:
            with self.subTest(title=title):
                self.assertIsNone(classify(candidate(title)))

    def test_official_summary_supports_material_filings(self):
        fields = dict(kind="filing", entity="Nvidia", verified=True)
        routine = candidate("Nvidia files Form 8-K", summary="Item 7.01, Item 9.01", **fields)
        material = candidate("Nvidia files Form 8-K", summary="Item 2.02, Item 9.01", **fields)
        self.assertIsNone(classify(routine))
        self.assertEqual(classify(material).category, "EARNINGS")
        first = classify(candidate("Nvidia files Form 8-K", summary="Item 1.01", **fields))
        second = classify(candidate("Nvidia files Form 8-K", url="https://example.org/second", summary="Item 1.05", **fields))
        self.assertFalse(set(first.keys) & set(second.keys))
        self.assertIsNone(classify(candidate("Nvidia files Form 8-K", kind="filing", entity="Nvidia", summary="Item 2.02")))

    def test_regulator_targets_issuer(self):
        enforcement = candidate("In the Matter of Broadcom Inc.", kind="regulator", verified=True)
        self.assertEqual(classify(enforcement).category, "SEC ACTION")
        unrelated = candidate("SEC Charges Analyst for Insider Trading in Shares of Nvidia", kind="regulator", verified=True)
        self.assertIsNone(classify(unrelated))

    def test_social_requires_attribution_and_relevant_content(self):
        example = "We just reset quotas for the Gemini API free tier."
        self.assertEqual(classify(candidate(example, kind="social", account="@GoogleAIStudio", verified=True)).category, "AI ACCESS")
        self.assertIsNone(classify(candidate(example, kind="social", account="@GoogleAIStudio")))
        self.assertIsNone(classify(candidate(example, kind="social", account="@unrelated", verified=True)))
        self.assertEqual(
            classify(candidate("We updated our free tier quotas.", kind="social", account="@AnthropicAI", verified=True)).category,
            "AI ACCESS",
        )
        trump_fields = dict(kind="social", account="realDonaldTrump", verified=True)
        self.assertEqual(classify(candidate("New semiconductor tariffs go into effect.", **trump_fields)).category, "TRUMP POST")
        self.assertIsNone(classify(candidate("Great visit with the team today.", **trump_fields)))
        self.assertIsNone(classify(candidate("AI is changing markets.", kind="social", account="POTUS", verified=True)))

    def test_antigravity_holiday_reset_is_an_attributed_one_liner(self):
        original = classify(candidate(
            "Resetting Gemini quota for all Antigravity users for Thanksgiving! "
            "We're very thankful for everyone building with us.",
            url="https://x.com/_mohansolo/status/2125851902009311306",
            kind="social", account="@_mohansolo", verified=True,
        ))
        wire = classify(candidate("Antigravity resets Gemini quota for all users for Thanksgiving"))
        self.assertEqual((original.entity, original.category), ("Alphabet / Google", "AI ACCESS"))
        self.assertEqual(original.title, "Antigravity resets Gemini quota for all users for Thanksgiving")
        self.assertEqual(wire.title, original.title)
        self.assertTrue(any(key.startswith("event:") for key in set(original.keys) & set(wire.keys)))

        greeting = classify(candidate(
            "Happy Thanksgiving! Resetting Gemini quota for everyone using Antigravity.",
            kind="social", account="@_mohansolo", verified=True,
        ))
        self.assertEqual(greeting.category, "AI ACCESS")
        self.assertEqual(greeting.title, "Resetting Gemini quota for everyone using Antigravity.")

    def test_openai_usage_meter_correction_keeps_the_numbers(self):
        openai = classify(candidate(
            "We made a billing mistake at launch of GPT-6.2 that incorrectly discounted "
            "GPT-6.2 Astra and Sol usage for most users.",
            summary=(
                "We've fixed this now, so the same work will use more of your plan's usage allowance. "
                "Comparing to last week, you will reach your limits 40% faster on GPT-6.2 Astra "
                "and 25% faster on Sol. Other models weren't affected."
            ),
            url="https://x.com/thsottiaux/status/2125784147889393806",
            kind="social", account="@thsottiaux", verified=True,
        ))
        article = classify(candidate(
            "OpenAI warns GPT-6.2 Astra will hit usage limits 40% faster because it fixed a bug",
            source="BleepingComputer",
        ))
        full_post = classify(candidate(
            "We made a billing mistake at launch of GPT-6.2 that incorrectly discounted "
            "GPT-6.2 Astra and Sol usage for most users. We've fixed this now, so the same work "
            "will use more of your plan's usage allowance. Comparing to last week, you will reach "
            "your limits 40% faster on GPT-6.2 Astra and 25% faster on Sol.",
            url="https://x.com/thsottiaux/status/2125784147889393806",
            kind="social", account="@thsottiaux", verified=True,
        ))
        self.assertEqual((openai.entity, openai.category), ("OpenAI", "AI ACCESS"))
        self.assertEqual(
            openai.title,
            "Usage limits reached 40% faster on GPT-6.2 Astra and 25% faster on Sol vs. last week",
        )
        self.assertEqual(full_post.title, openai.title)
        tracked = classify(candidate(
            "GPT-6.2 usage update. Compared with last week, you will hit limits "
            "40% faster on GPT-6.2 Astra and 25% faster on Sol.",
            source="Codex usage notices: X @thsottiaux via NextReset",
            kind="social", account="@thsottiaux", verified=True,
        ))
        codex = classify(candidate(
            "GPT-6.2 usage update for Codex. Compared with last week, you will hit limits "
            "40% faster on GPT-6.2 Astra and 25% faster on Sol.",
            kind="social", account="@thsottiaux", verified=True,
        ))
        self.assertEqual(
            codex.title,
            "Codex usage limits reached 40% faster on GPT-6.2 Astra and 25% faster on Sol vs. last week",
        )
        self.assertEqual(tracked.title, codex.title)
        self.assertEqual(article.title, "GPT-6.2 Astra usage limits reached 40% faster")
        self.assertTrue(any(key.startswith("event:") for key in set(openai.keys) & set(article.keys)))

    def test_dev_tool_access_distinguishes_a_reset_from_a_limit_change(self):
        cut = classify(candidate(
            "Codex reduces usage limits for free accounts", url="https://example.org/codex/cut",
        ))
        grant = classify(candidate(
            "OpenAI adds one banked reset for Go, Plus, Pro and Business",
            url="https://example.org/codex/grant",
        ))
        self.assertEqual((cut.entity, cut.category), ("OpenAI", "AI ACCESS"))
        self.assertEqual(grant.category, "AI ACCESS")
        self.assertFalse(set(cut.keys) & set(grant.keys))
        announced = classify(candidate(
            "OK fine. Reset landing tomorrow by 4pm PST. Merry GPT-6.3 Astra.",
            url="https://x.com/thsottiaux/status/2134162240869916889",
            kind="social", account="@thsottiaux", verified=True,
        ))
        landed = classify(candidate(
            "Happy GPT-6.3 Astra day. Reset landed.",
            url="https://x.com/thsottiaux/status/2131602423676641488",
            kind="social", account="@thsottiaux", verified=True,
        ))
        self.assertEqual((announced.entity, announced.category), ("OpenAI", "AI ACCESS"))
        self.assertIn("Reset landing tomorrow by 4pm PST", announced.title)
        self.assertEqual((landed.entity, landed.category), ("OpenAI", "AI ACCESS"))
        self.assertIn("Reset landed", landed.title)
        for title in (
            "Antigravity quotas reset automatically every five hours",
            "My Gemini quota reset early in Antigravity!",
            "Codex might cut usage limits for free accounts",
            "Reminder: OpenAI cut Codex quotas two weeks ago.",
            "Happy Thanksgiving! We're grateful for everyone using Antigravity.",
        ):
            with self.subTest(title=title):
                self.assertIsNone(classify(candidate(title)))
                self.assertIsNone(classify(candidate(title, kind="social", account="@_mohansolo", verified=True)))

    def test_social_release_omits_filler_sentences(self):
        item = candidate(
            "We just shipped Claude Code MCP support. It took a lot of work. "
            "Huge thanks to everyone who helped!",
            kind="social", account="@bcherny", verified=True,
        )
        self.assertEqual(classify(item).title, "We just shipped Claude Code MCP support.")

    def test_social_ai_dev_team_releases_pricing_outages_research_and_noise(self):
        positive = [
            ("We just shipped Claude Code MCP support and new tool use features.", dict(account="@bcherny"), ("Anthropic", "AI RELEASE"), False),
            ("Today we're releasing Inkling 2 Mini with fine-tuning and FP8 support in Tinker.", dict(account="@miramurati"), ("Thinking Machines Lab", "AI RELEASE"), True),
            ("Announcing Codex CLI updates with sandbox execution.", dict(account="@thsottiaux"), ("OpenAI", "AI RELEASE"), False),
            ("Antigravity IDE is now available in Google AI Studio.", dict(account="@_mohansolo"), ("Alphabet / Google", "AI RELEASE"), False),
            ("We are increasing API token pricing for high-context batch jobs.", dict(account="@OpenAIDevs"), ("OpenAI", "AI PRICING"), True),
            ("Rate limits and free tier quotas have been doubled for DeepSeek API.", dict(account="@deepseek_ai"), ("DeepSeek", "AI ACCESS"), False),
            ("Investigating elevated error rates and partial outage on the Claude API.", dict(entity="Anthropic"), ("Anthropic", "AI OUTAGE"), False),
            ("Publishing our new technical report with SOTA SWE-bench results.", dict(account="@thinkymachines"), ("Thinking Machines Lab", "AI RESEARCH"), False),
            ("Excited to share I am joining OpenAI as Head of Core Product.", dict(account="@_catwu"), ("OpenAI", "GOVERNANCE"), False),
            ("Open-sourcing quantized MLX and ONNX weights for Qwen4.", dict(account="@alibaba_qwen"), ("Alibaba", "AI RELEASE"), True),
        ]
        for text, kwargs, expected, expects_event_key in positive:
            with self.subTest(text=text):
                alert = classify(candidate(text, kind="social", verified=True, **kwargs))
                self.assertIsNotNone(alert)
                self.assertEqual((alert.entity, alert.category), expected)
                self.assertEqual(any(k.startswith("event:") for k in alert.keys), expects_event_key)

        negative = [
            ("@jxnlco very tool of you", dict(account="@trq212")),
            ("We're hiring engineers to build Claude Code!", dict(account="@bcherny")),
            ("See you at NeurIPS booth #42 tomorrow!", dict(account="@OpenAI")),
            ("Happy birthday to the best team ever!", dict(account="@sama")),
            ("Coffee tastes great this morning.", dict(entity="Anthropic")),
            ("It’s been two weeks since we released Claude Fable 5.2. Here’s what people have been exploring with it...", dict(account="@AnthropicAI")),
        ]
        for text, kwargs in negative:
            with self.subTest(noise=text):
                self.assertIsNone(classify(candidate(text, kind="social", verified=True, **kwargs)))

    def test_social_voices_and_trump_allowed_entities_scope(self):
        self.assertEqual(
            classify(candidate("Short NVDA, AI bubble is peaking.", kind="social", account="@michaeljburry", verified=True)).category,
            "MICHAEL BURRY",
        )
        self.assertIsNone(classify(candidate("Listening to Metallica tonight.", kind="social", account="@michaeljburry", verified=True)))
        self.assertEqual(
            classify(candidate("Buy Nvidia on this pullback.", kind="social", account="@jimcramer", verified=True)).category,
            "JIM CRAMER",
        )
        self.assertEqual(
            classify(candidate("Bear market incoming, sell everything.", kind="social", account="@jimcramer", verified=True)).category,
            "JIM CRAMER",
        )
        self.assertIsNone(classify(candidate("Great dinner in New York tonight!", kind="social", account="@jimcramer", verified=True)))
        self.assertIsNone(
            classify(
                candidate("New semiconductor tariffs go into effect.", kind="social", account="realDonaldTrump", verified=True),
                allowed_entities=frozenset({"Nvidia", "OpenAI"}),
            )
        )

    def test_thinking_machines_lab_news_and_api_price_increases(self):
        t = classify(candidate("Thinking Machines Lab launches Inkling 2 Mini"))
        self.assertIsNotNone(t)
        self.assertEqual((t.entity, t.category), ("Thinking Machines Lab", "AI RELEASE"))
        m = classify(candidate("Mira Murati unveils new flagship model for Thinking Machines"))
        self.assertIsNotNone(m)
        self.assertEqual((m.entity, m.category), ("Thinking Machines Lab", "AI RELEASE"))
        p = classify(candidate("OpenAI raises API pricing for GPT-5"))
        self.assertIsNotNone(p)
        self.assertEqual((p.entity, p.category), ("OpenAI", "AI PRICING"))

    def test_model_dedup_matches_news_and_filters_variants(self):
        official = candidate(
            "Alibaba publishes Qwen4-32B", url="https://huggingface.co/Qwen/Qwen4-32B", kind="model",
            entity="Alibaba", verified=True, external_id="hf:qwen/qwen4-32b",
        )
        news = candidate("Qwen releases Qwen4 open-weight model")
        same_event = set(classify(official).keys) & set(classify(news).keys)
        self.assertTrue(any(key.startswith("event:") for key in same_event))
        variant = candidate("Alibaba publishes Qwen4-32B-GGUF", kind="model", entity="Alibaba", verified=True)
        generic = candidate("Alibaba publishes experimental-repo", kind="model", entity="Alibaba", verified=True)
        self.assertIsNone(classify(variant))
        self.assertIsNone(classify(generic))

    def test_exact_url_and_semantic_earnings_keys(self):
        title = "Nvidia reports quarterly earnings of $2 per share"
        first = classify(candidate(title, url="https://example.org/company?a=1&utm_source=rss#results"))
        second = classify(candidate(title, url="https://example.org/company?a=1&fbclid=abc"))
        self.assertEqual(first.keys, second.keys)
        sec = classify(candidate(
            "Nvidia files Form 8-K", url="https://example.org/edgar", kind="filing",
            entity="Nvidia", summary="Item 2.02", verified=True,
        ))
        self.assertTrue(any(key.startswith("event:") for key in set(first.keys) & set(sec.keys)))
        self.assertIsNone(classify(candidate(title, url="javascript:alert(1)")))

    def test_broad_policy_actions_are_urgent_and_preserve_jurisdiction(self):
        stories = (
            ("First statewide moratorium on new hyperscale data centers launched by Governor Kathy Hochul", "ny-moratorium"),
            ("Maine signs statewide moratorium on new data centers", "maine-moratorium"),
            ("FERC orders all six regional grid operators to reform tariffs for data centers", "ferc-grid"),
            ("Italy bans DeepSeek across the country", "italy-ai"),
            ("Taiwan earthquake halts semiconductor production", "taiwan-chips"),
        )
        results = []
        for title, suffix in stories:
            with self.subTest(title=title):
                alert = classify(candidate(title, url=f"https://example.org/{suffix}"))
                self.assertIsNotNone(alert)
                self.assertEqual((alert.entity, alert.category, alert.urgency), ("AI Policy", "AI POLICY", "CRITICAL"))
                self.assertTrue(any(key.startswith("event:") for key in alert.keys))
                results.append(alert)
        self.assertTrue(set(results[0].keys).isdisjoint(results[1].keys))
        repeated = classify(candidate("New York imposes moratorium on new hyperscale data centres",
                                      url="https://example.org/other-wire"))
        self.assertTrue(any(key.startswith("event:") and key in repeated.keys for key in results[0].keys))
        self.assertIsNone(classify(candidate(stories[0][0]), allowed_entities={"Nvidia"}))

    def test_concrete_major_supply_halt_keeps_the_report_attribution(self):
        headline = "Nvidia halts server shipments to four Southeast Asian countries"
        alert = classify(candidate(headline, source="Financial Times"))
        self.assertEqual((alert.entity, alert.category, alert.urgency), ("Nvidia", "SUPPLY CHAIN", "CRITICAL"))
        self.assertEqual(alert.title, f"{headline}, Financial Times reports")
        self.assertIsNone(classify(candidate(headline, source="Unknown blog")))
        self.assertIsNone(classify(candidate("Nvidia could halt server shipments to Southeast Asia", source="Reuters")))
        attributed = classify(candidate(f"{headline}, FT reports", source="Reuters"))
        self.assertEqual(attributed.title, f"{headline}, FT reports")

    def test_broad_formal_tariff_proposal_and_imposition_have_distinct_alerts(self):
        proposed = "Trump proposes new tariffs on 14 trading partners including China and the EU"
        proposal = classify(candidate(proposed, source="Reuters", url="https://example.org/official-proposal"))
        enacted = classify(candidate("Trump imposes 20% tariffs on imports from China",
                                     source="Reuters", url="https://example.org/official-imposition"))
        self.assertEqual((proposal.title, proposal.urgency), (proposed, "HIGH"))
        self.assertEqual(enacted.urgency, "CRITICAL")
        self.assertTrue(set(proposal.keys).isdisjoint(enacted.keys))
        self.assertIsNone(classify(candidate(proposed, source="Unknown blog")))

    def test_policy_comments_proposals_and_local_zoning_do_not_alert(self):
        titles = (
            "Oregon governor endorses local moratoria on data centers",
            "Oregon county board bans new data centers in countywide zoning decision",
            "US Senate considers nationwide AI ban",
            "India could suspend AI chatbots nationwide",
            "Virginia blocks a planned data center",
            "New trade war could be brewing after Trump announces proposed tariff hikes",
        )
        for title in titles:
            with self.subTest(title=title):
                self.assertIsNone(classify(candidate(title)))

    def test_allowed_entities_scopes_classification(self):
        allowed = frozenset({"Nvidia", "Amazon", "Zhipu AI", "Samsung"})
        self.assertIsNotNone(classify(candidate("Amazon reports third quarter 2026 results"), allowed_entities=allowed))
        self.assertIsNone(classify(candidate("TSMC reports third quarter 2026 results"), allowed_entities=allowed))
        self.assertIsNone(classify(candidate("Broadcom approves share buyback"), allowed_entities=allowed))
        self.assertIsNone(classify(candidate("xAI launches Grok 6"), allowed_entities=allowed))

    def test_policy_commentary_does_not_count_as_a_new_action(self):
        for title in (
            "NVIDIA AI Chip \u2014 US Export Controls Backfire as China Accelerates Tech Independence",
            "Trump's New Tariffs Raise Concerns Over Farm Costs, Soybean Exports and Global Trade",
        ):
            with self.subTest(title=title):
                self.assertIsNone(classify(candidate(title)))

        for title, category in (
            ("US tightens Nvidia export controls as past restrictions backfire", "REGULATORY"),
            ("Nvidia says US export controls were tightened", "REGULATORY"),
            ("Trump raises tariffs on soybean imports, drawing concern from farmers", "TRUMP NEWS"),
            ("Trump announces tariffs on soybean imports as farmers raise concerns", "TRUMP NEWS"),
        ):
            with self.subTest(title=title):
                self.assertEqual(classify(candidate(title)).category, category)

    def test_macro_voices_and_export_accusation(self):
        examples = {
            "Jim Cramer says buy Nvidia shares after earnings pullback": ("Jim Cramer", "JIM CRAMER", "HIGH"),
            "Michael Burry's Scion Asset Management discloses new short position in Nvidia in 13F filing": ("Michael Burry", "MICHAEL BURRY", "CRITICAL"),
            "Donald Trump announces 25% tariffs on imported semiconductors": ("Donald Trump", "TRUMP NEWS", "CRITICAL"),
            "US CPI inflation cools to 2.4% YoY, below expectations": ("US Inflation", "US INFLATION", "CRITICAL"),
            "Federal Reserve cuts interest rates by 25 basis points as Powell signals pause": ("Fed Rate", "FED RATE", "CRITICAL"),
            "Schumer accuses Nvidia CEO of violating U.S. export control law": ("Nvidia", "REGULATORY", "CRITICAL"),
        }
        for title, expected in examples.items():
            with self.subTest(title=title):
                alert = classify(candidate(title))
                self.assertIsNotNone(alert)
                self.assertEqual((alert.entity, alert.category, alert.urgency), expected)
        for noise_title in (
            "US CPI preview: What to expect from tomorrow's inflation report",
            "Morning Call Sheet: What to watch in CPI inflation report",
            "Economists expect US CPI inflation to cool to 2.5% YoY",
            "Seth Meyers responds to Trump's AI meme of Jensen Huang",
            "Poll shows voters split on Trump tariff plans",
            "Trump floats idea of tariffs on imported chips",
            "Jim Cramer vs. Robert Kiyosaki: Whose 5 picks made more money in 2026?",
            "Jim Cramer picks Best Buy, Abercrombie after retail earnings rally",
            "Jim Cramer's Lightning Round: Nvidia is a hold",
            "Jim Cramer reacts to Nvidia earnings on Mad Money recap",
            "Bitcoin Price Falls Below $60,000 Again – Will US Inflation Data Trigger Another Sell-off?",
            "Hassett says he never discussed his Nvidia stake with Trump",
            "Michael Burry Has a Urgent Message For Nvidia Stock Investors",
            "Michael Burry says AI stocks are in a massive bubble",
            "NVIDIA Tumbles 9% as Jensen Huang Rally Fades and Michael Burry Eyes a Fresh Short Near $200",
            "'Big Short' Investor Michael Burry Just Closed His Bet Against the Nasdaq. Here's What Investors Should Do Now",
            "December Fed rate hike looks locked in as traders bet on tightening",
            "Fed likely to raise interest rates next month",
            "Morning Call Sheet: Fed rate decision preview",
            "Wall Street analysts predict 25 bps Fed rate cut",
            "Fed’s preferred inflation gauge accelerated to 3.8% in October, likely sealing rate hike",
            "Jim Cramer Says Tuesday's Stock Market Pullback Is Actually Good News",
        ):
            with self.subTest(noise_title=noise_title):
                self.assertIsNone(classify(candidate(noise_title)))
        cramer_crash = classify(candidate("Jim Cramer warns of stock market crash"))
        self.assertIsNotNone(cramer_crash)
        self.assertEqual(cramer_crash.category, "JIM CRAMER")
        fed_speech = classify(candidate("Jerome Powell signals hawkish stance on interest rates", url="https://example.org/news/fed-1"))
        fed_decision = classify(candidate("Federal Reserve raises interest rates for the 1st time since 2023", url="https://example.org/news/fed-2"))
        self.assertIsNotNone(fed_speech)
        self.assertIsNotNone(fed_decision)
        self.assertFalse(set(fed_speech.keys) & set(fed_decision.keys))
        trump_a = classify(candidate("Donald Trump announces 25% tariffs on imported semiconductors"))
        trump_b = classify(candidate("President Trump imposes new tariffs on foreign chipmakers"))
        self.assertIsNotNone(trump_a)
        self.assertIsNotNone(trump_b)
        self.assertTrue(any(k.startswith("event:") for k in set(trump_a.keys) & set(trump_b.keys)))
        burry_a = classify(candidate("Michael Burry reveals new short bets against Nvidia"))
        burry_b = classify(candidate("Scion Asset Management 13F filing shows Michael Burry shorts chip stocks"))
        self.assertIsNotNone(burry_a)
        self.assertIsNotNone(burry_b)
        self.assertTrue(any(k.startswith("event:") for k in set(burry_a.keys) & set(burry_b.keys)))
        self.assertEqual(
            classify(candidate("Federal Reserve issues FOMC statement", kind="news", entity="Fed Rate", verified=True)).category,
            "FED RATE",
        )
        self.assertEqual(
            classify(candidate("Consumer Price Index - October 2026", kind="news", entity="US Inflation", verified=True)).category,
            "US INFLATION",
        )

    def test_deep_company_categories_and_anti_noise(self):
        positive = {
            "Nvidia acquires Run:ai to expand AI cluster orchestration": ("Nvidia", "DEAL / M&A"),
            "SoftBank invests $40 billion in OpenAI": ("OpenAI", "DEAL / M&A"),
            "Pentagon awards Amazon $10 billion cloud contract": ("Amazon", "DEAL / M&A"),
            "Microsoft partners with AMD on next-generation AI data centers": ("Microsoft", "DEAL / M&A"),
            "Anthropic raises $5 billion in Series E funding at $60 billion valuation": ("Anthropic", "FUNDING"),
            "Thinking Machines Lab valued at $12 billion after seed round": ("Thinking Machines Lab", "FUNDING"),
            "Moonshot AI raises $1 billion in new funding round": ("Moonshot AI", "FUNDING"),
            "Zhipu AI prepares for IPO in Shanghai": ("Zhipu AI", "FUNDING"),
            "Nvidia unveils Rubin AI chip architecture for next-generation data centers": ("Nvidia", "PRODUCT / CHIP"),
            "SK Hynix begins mass production of HBM4 memory chips": ("SK Hynix", "PRODUCT / CHIP"),
            "Micron starts mass production of HBM4 for AI accelerators": ("Micron", "PRODUCT / CHIP"),
            "Samsung Foundry begins 2nm mass production for AI chips": ("Samsung", "PRODUCT / CHIP"),
            "Intel starts 18A mass production at Arizona foundry": ("Intel", "PRODUCT / CHIP"),
            "AMD launches Instinct MI350 AI accelerators": ("AMD", "PRODUCT / CHIP"),
            "Amazon unveils Trainium3 AI chips at AWS event": ("Amazon", "PRODUCT / CHIP"),
            "Google unveils Ironwood TPU for AI inference": ("Alphabet / Google", "PRODUCT / CHIP"),
            "SanDisk launches enterprise NVMe SSD for AI data centers": ("SanDisk", "PRODUCT / CHIP"),
            "AWS suffers major outage across US-East region": ("Amazon", "MAJOR NEWS"),
            "Intel lays off 15,000 employees in sweeping restructuring plan": ("Intel", "MAJOR NEWS"),
            "Meta boosts 2026 capex to $65 billion for AI data centers": ("Meta", "MAJOR NEWS"),
            "Jury orders Samsung to pay $300 million in patent verdict": ("Samsung", "MAJOR NEWS"),
        }
        for title, expected in positive.items():
            with self.subTest(title=title):
                alert = classify(candidate(title))
                self.assertIsNotNone(alert)
                self.assertEqual((alert.entity, alert.category), expected)

        noise = [
            "Nvidia stock rises 4% after Blackwell demand optimism",
            "3 reasons to buy Nvidia stock right now",
            "Should you buy AMD stock after MI350 launch?",
            "Analyst raises price target on Micron to $150",
            "Morgan Stanley upgrades Intel to Overweight",
            "OpenAI reportedly in talks to raise $40 billion",
            "Nvidia rumored to unveil Rubin chip next year",
            "Why Nvidia stock is surging today",
            "SanDisk SSD review: Hands-on with the latest drive",
            "AMD's 12-core Ryzen 9 7900X drops to $315 at Newegg for Black Friday, $234 below its launch price",
        ]
        for title in noise:
            with self.subTest(noise=title):
                self.assertIsNone(classify(candidate(title)))

    def test_oneliner_title_cleaning_and_truncation(self):
        cleaned_cases = [
            ("Breaking: Nvidia unveils Rubin AI chip - Reuters", "Nvidia unveils Rubin AI chip"),
            ("EXCLUSIVE: Anthropic raises $5 billion in Series E funding | Bloomberg", "Anthropic raises $5 billion in Series E funding"),
            ("Watch: Intel starts 18A mass production - CNBC", "Intel starts 18A mass production"),
            ("Update: AWS suffers major outage across US-East - The Verge", "AWS suffers major outage across US-East"),
        ]
        for raw, expected in cleaned_cases:
            with self.subTest(raw=raw):
                alert = classify(candidate(raw))
                self.assertIsNotNone(alert)
                self.assertEqual(alert.title, expected)

        social = classify(candidate(
            "We just shipped Claude Code MCP support! https://t.co/abc123XYZ - X",
            kind="social", account="@bcherny", verified=True,
        ))
        self.assertIsNotNone(social)
        self.assertEqual(social.title, "We just shipped Claude Code MCP support!")
        self.assertNotIn("https://", social.title)

        cpi = classify(candidate("Consumer Price Index - October 2026", kind="news", entity="US Inflation", verified=True))
        self.assertEqual(cpi.title, "Consumer Price Index - October 2026")

        long_headline = (
            "Nvidia unveils Rubin AI chip architecture with massive HBM4 bandwidth improvements "
            "for hyperscale cloud data centers worldwide, doubling training throughput across "
            "enterprise clusters and introducing next-generation NVLink interconnects for trillion-parameter models."
        )
        long_alert = classify(candidate(long_headline))
        self.assertIsNotNone(long_alert)
        self.assertLessEqual(len(long_alert.title), 200)
        self.assertTrue(long_alert.title.endswith("…"))

    def test_regex_word_boundary_fixes_inflation_and_currency(self):
        cases = {
            "US PCE inflation rises 3.8% YoY as real spending dips in October": ("US Inflation", "US INFLATION", "CRITICAL"),
            "Breaking: US core PCE inflation rises to 3.3% YoY in October vs 3.2% expected": ("US Inflation", "US INFLATION", "CRITICAL"),
            "US CPI inflation rises 2.9 percent YoY vs. expected 2.8%": ("US Inflation", "US INFLATION", "CRITICAL"),
            "SoftBank invests $40B in OpenAI": ("OpenAI", "DEAL / M&A", "HIGH"),
            "Nvidia invests $500M in AI startup": ("Nvidia", "DEAL / M&A", "HIGH"),
            "Meta boosts 2026 capex to $65B for AI data centers": ("Meta", "MAJOR NEWS", "HIGH"),
            "AWS expands five-year cloud deal with ClickHouse to USD $1.5bn": ("Amazon", "DEAL / M&A", "HIGH"),
            "Alibaba sells US$482m of ZTO Express stake": ("Alibaba", "DEAL / M&A", "HIGH"),
            "Anthropic raises €2.5bn in Series F funding": ("Anthropic", "FUNDING", "HIGH"),
            "Nvidia commits £500m to UK AI data center partnership": ("Nvidia", "DEAL / M&A", "HIGH"),
        }
        for title, expected in cases.items():
            with self.subTest(title=title):
                alert = classify(candidate(title))
                self.assertIsNotNone(alert)
                self.assertEqual((alert.entity, alert.category, alert.urgency), expected)

    def test_live_false_positives_rejected_and_billing_classified(self):
        rejected_news = [
            "Polymarket launches prediction markets for Nvidia GPU rental prices through 2028",
            "Oracle secures funding for OpenAI data centers",
            "Amazon reaches $27 billion in cumulative ecommerce exports from India",
            "Amazon Business Reaches $60 Billion in Annualized Gross Sales",
            "‘This Is Where I Will Short Nvidia Stock Again,’ Says ‘Big Short’ Michael Burry",
            "Intel (INTC): Buy, Sell, or Hold Post Q2 Earnings?",
            "Alibaba Lands Olympic Cloud Deal, Is The 56% Undervaluation Real?",
            "Meta Launches New AI Glasses — Is META Stock a Buy Now?",
            "AMD, Broadcom, CoreWeave stocks mixed on Nvidia Q3 earnings beat",
            "Microsoft announces quarterly earnings release date",
            "Nvidia and 3 AI Chip Stocks for Export Control Resilient Growth",
            "Microsoft’s Voluntary Exit Is Not a Layoff",
            "This Is a Huge Week for the Stock Market: PCE Inflation and Fed Minutes Ahead",
            "SK hynix president's share purchase pays off overnight as Huang returns to Nvidia",
        ]
        for title in rejected_news:
            with self.subTest(rejected_news=title):
                self.assertIsNone(classify(candidate(title)))

        self.assertIsNone(classify(candidate(
            "Claude Platform release notes — November 23, 2026",
            source="Anthropic Release Notes", entity="Anthropic", verified=True,
        )))

        qwen_audio = classify(candidate(
            "🎙️ New multilingual capabilities are here for Qwen-Audio-3.1! Especially for Chinese dialects. "
            "We previously released the Qwen-Audio-3.1 series of speech foundation models. "
            "Today, we are bringing the enhanced multilingual capabilities, with a strong focus",
            kind="social", account="@alibaba_qwen", verified=True,
        ))
        self.assertIsNotNone(qwen_audio)
        self.assertEqual((qwen_audio.entity, qwen_audio.category), ("Alibaba", "AI RELEASE"))
        self.assertTrue(qwen_audio.title.startswith("New multilingual capabilities are here for Qwen-Audio-3.1!"))
        self.assertTrue(any(k.startswith("event:") for k in qwen_audio.keys))

        deal = classify(candidate("Amazon reaches a deal with Anthropic on Trainium chips"))
        self.assertIsNotNone(deal)
        self.assertEqual((deal.entity, deal.category), ("Amazon", "DEAL / M&A"))

        billing = classify(candidate(
            "We made a billing mistake at launch of GPT-6.2 and counted requests against your plan's usage allowance.",
            kind="social", account="@OpenAIDevs", verified=True,
        ))
        self.assertIsNotNone(billing)
        self.assertEqual((billing.entity, billing.category), ("OpenAI", "AI PRICING"))

        allowance = classify(candidate(
            "We are doubling your plan's usage allowance for Claude Pro today.",
            kind="social", account="@AnthropicAI", verified=True,
        ))
        self.assertIsNotNone(allowance)
        self.assertEqual((allowance.entity, allowance.category), ("Anthropic", "AI ACCESS"))

        rejected_social = [
            ("People love running Inkling 2 Mini locally — we saw this before launch!", dict(account="@miramurati")),
            ("PSA, you can now run tools via the Gemini API CLI we shipped a few weeks ago!", dict(account="@GoogleAIStudio")),
            ("Here is a walkthrough of our previously released Claude Sonnet 5 model.", dict(account="@AnthropicAI")),
            ("Several days ago we launched a new benchmark harness for Codex.", dict(account="@OpenAIDevs")),
            ("New Portpourri portfolio review featured today on Substack.", dict(account="@michaeljburry")),
            ("My portfolio review was discussed on CNBC this morning.", dict(account="@michaeljburry")),
        ]
        for text, kwargs in rejected_social:
            with self.subTest(rejected_social=text):
                self.assertIsNone(classify(candidate(text, kind="social", verified=True, **kwargs)))

    def test_anthropic_aliases_broadened_models_and_release_notes(self):
        mirror = classify(candidate(
            "Introducing Claude Fable 5.2 and Claude Mythos 5.2",
            url="https://www.anthropic.com/news/claude-fable-5-2",
            source="Anthropic News", entity="Anthropic", verified=False,
        ))
        release_note = classify(candidate(
            "We've launched Claude Fable 5.2, our latest flagship model.",
            url="https://platform.claude.com/docs/en/release-notes/2026-11-25",
            source="Anthropic Release Notes", entity="Anthropic", verified=True,
        ))
        self.assertIsNotNone(mirror)
        self.assertIsNotNone(release_note)
        self.assertEqual((mirror.entity, mirror.category), ("Anthropic", "AI RELEASE"))
        self.assertEqual((release_note.entity, release_note.category), ("Anthropic", "AI RELEASE"))
        self.assertEqual(len(mirror.covered_releases), 2)
        self.assertTrue(set(mirror.covered_releases) & set(release_note.keys))

        models = {
            "OpenAI releases GPT-6.2 Astra": ("OpenAI", "AI RELEASE"),
            "Google announces Gemini 4 flagship AI model after months of delays": ("Alphabet / Google", "AI RELEASE"),
            "Google releases EmbeddingGemma 2 open-weight model": ("Alphabet / Google", "AI RELEASE"),
            "Google unveils Gemini Neon 2.5": ("Alphabet / Google", "AI RELEASE"),
            "Anthropic launches Claude 5": ("Anthropic", "AI RELEASE"),
        }
        for title, expected in models.items():
            with self.subTest(model_title=title):
                alert = classify(candidate(title))
                self.assertIsNotNone(alert)
                self.assertEqual((alert.entity, alert.category), expected)

        self.assertIsNone(classify(candidate("Claude in 2026: what to watch")))

    def test_high_signal_company_recall_and_wire_prefixes(self):
        wire_cases = [
            ("UPDATE 1-Nvidia unveils Rubin AI chip", ("Nvidia", "PRODUCT / CHIP"), "Nvidia unveils Rubin AI chip"),
            ("BRIEF-Intel starts 18A mass production", ("Intel", "PRODUCT / CHIP"), "Intel starts 18A mass production"),
            ("RPT-AMD acquires World Labs", ("AMD", "DEAL / M&A"), "AMD acquires World Labs"),
            ("CORRECTED-Meta boosts 2026 capex to $65B for AI data centers", ("Meta", "MAJOR NEWS"), "Meta boosts 2026 capex to $65B for AI data centers"),
            ("Watch AMD Acquires Fei-Fei Li’s World Labs for $8.2 Billion", ("AMD", "DEAL / M&A"), "AMD Acquires Fei-Fei Li’s World Labs for $8.2 Billion"),
            ("Exclusive / OpenAI raises $40B in new funding round", ("OpenAI", "FUNDING"), "OpenAI raises $40B in new funding round"),
        ]
        for raw, expected, cleaned in wire_cases:
            with self.subTest(wire=raw):
                alert = classify(candidate(raw))
                self.assertIsNotNone(alert)
                self.assertEqual((alert.entity, alert.category), expected)
                self.assertEqual(alert.title, cleaned)

        corporate_cases = {
            "NVIDIA Board Reinstates Jensen Huang as President, CEO and Board Director": ("Nvidia", "GOVERNANCE"),
            "Samsung Electronics Announces New Leadership": ("Samsung", "GOVERNANCE"),
            "SK Hynix Plans More Than $28 Billion Share Buyback": ("SK Hynix", "GOVERNANCE"),
            "Amazon to purchase Decart's AI optimization technology": ("Amazon", "DEAL / M&A"),
            "AMD to buy Fei-Fei Li's World Labs in $8.2 billion bet": ("AMD", "DEAL / M&A"),
            "AMD acquiring Fei-Fei Li's World Labs": ("AMD", "DEAL / M&A"),
            "AMD Closes $8.2 Billion World Labs Acquisition": ("AMD", "DEAL / M&A"),
            "Intel announces $5.7 billion AI-driven capital investment in Ireland": ("Intel", "DEAL / M&A"),
            "Alibaba AI chip unit T-Head files for Hong Kong IPO": ("Alibaba", "FUNDING"),
            "SK Hynix Scraps Solidigm US IPO": ("SK Hynix", "FUNDING"),
            "Alibaba launches $10.2 billion share placement": ("Alibaba", "FUNDING"),
            "Z.AI launches $5 billion Hong Kong share, convertible bond sales": ("Zhipu AI", "FUNDING"),
            "Moonshot AI has filed for Hong Kong IPO": ("Moonshot AI", "FUNDING"),
            "Moonshot AI Plans Hong Kong IPO After Kimi K3 Model Debut": ("Moonshot AI", "FUNDING"),
            "NVIDIA Pays $300 Million to Settle Eight-Year-Old Lawsuit Over Crypto Disclosures": ("Nvidia", "MAJOR NEWS"),
            "AMD Forecast Exceeds Estimates After AI Chip Demand Soars": ("AMD", "EARNINGS"),
        }
        for title, expected in corporate_cases.items():
            with self.subTest(corporate=title):
                alert = classify(candidate(title))
                self.assertIsNotNone(alert)
                self.assertEqual((alert.entity, alert.category), expected)

        official_blogs = [
            ("Introducing Tool Retrieval in the Gemini API", "Alphabet / Google"),
            ("Introducing Muse in the UK: A Personal AI Agent You Control", "Meta"),
            ("OpenAI and Cisco introduce Shirudo", "OpenAI"),
        ]
        for title, entity in official_blogs:
            with self.subTest(blog=title):
                alert = classify(candidate(title, entity=entity, verified=True))
                self.assertIsNotNone(alert)
                self.assertEqual((alert.entity, alert.category), (entity, "AI RELEASE"))

        social_recall = [
            ("We’re now testing Private Inference, a new privacy offering for ChatGPT users.", dict(account="@OpenAI"), ("OpenAI", "AI RELEASE")),
            ("Say hello to 60+ new expressive voices in Gemini Live.", dict(account="@GeminiApp"), ("Alphabet / Google", "AI RELEASE")),
            ("We just added structured outputs to the Gemini API.", dict(account="@GoogleAIStudio"), ("Alphabet / Google", "AI RELEASE")),
        ]
        for text, kwargs, expected in social_recall:
            with self.subTest(social=text):
                alert = classify(candidate(text, kind="social", verified=True, **kwargs))
                self.assertIsNotNone(alert)
                self.assertEqual((alert.entity, alert.category), expected)

    def test_strict_trusted_news_publisher_allowlist(self):
        headline = "Nvidia unveils Rubin AI chip architecture for data centers"
        rejected_sources = [
            "BASENOR - Tesla Accessories", "bsinews.id", "Demokratis.co.id", "Peradaban.id",
            "Limapagi", "SSBCrack", "Yahoo Finance", "Yahoo Finance Singapore",
            "Reuters via Yahoo Finance", "Bloomberg via MSN", "GitHub", "TechRepublic",
            "Blockonomi", "Fruitnet", "Fixture feed", "Unknown blog", "",
            "The Motley Fool", "Zacks", "Zacks Investment Research", "Insider Monkey",
            "TipRanks", "Simply Wall St", "MarketBeat", "24/7 Wall St.", "InvestorPlace",
            "GuruFocus", "Benzinga", "Seeking Alpha", "Barchart", "TradingView",
            "Investing.com", "Investing.com India", "StockNews", "Defense World",
            "Finbold", "BeInCrypto", "NewsCord", "TIKR.com", "BigGo Finance",
            "Pluang", "tmgm.com", "equiti.com", "IndexBox", "InformationWeek",
        ]
        self.assertGreaterEqual(len(TRUSTED_NEWS_PUBLISHERS), 40)
        for source in rejected_sources:
            with self.subTest(rejected=source):
                self.assertIsNone(classify(candidate(headline, source=source, verified=False)))

        allowed_sources = [
            "Reuters", "Bloomberg", "Bloomberg Tech", "The Wall Street Journal", "WSJ",
            "Financial Times", "FT", "CNBC", "CNBC Tech", "Associated Press", "AP News",
            "Dow Jones", "Barron's", "New York Times", "Washington Post", "The Economist",
            "BBC News", "Axios", "Semafor", "Politico", "Nikkei Asia", "SCMP",
            "The Information", "TechCrunch", "The Verge", "Ars Technica", "WIRED",
            "SemiAnalysis", "SemiEngineering", "Tom's Hardware", "TechPowerUp", "VideoCardz",
            "BleepingComputer", "The Register", "9to5Google", "The Decoder",
            "TestingCatalog", "Simon Willison", "Hacker News", "Korea Economic Daily", "DigiTimes",
        ]
        for source in allowed_sources:
            with self.subTest(allowed=source):
                self.assertIsNotNone(classify(candidate(headline, source=source, verified=False)))

        # Official verified=True feeds bypass the unverified news allowlist.
        self.assertIsNotNone(classify(candidate(headline, source="Custom IR Feed", entity="Nvidia", verified=True)))
        # Unverified AI Policy also enforces the strict allowlist.
        policy_title = "Maine signs statewide moratorium on new data centers"
        self.assertIsNone(classify(candidate(policy_title, source="bsinews.id", verified=False)))
        self.assertIsNotNone(classify(candidate(policy_title, source="Reuters", verified=False)))

    def test_ai_access_reset_fixes_and_expanded_coverage(self):
        # False-positive guides/explainers must be rejected.
        for noise in (
            "Antigravity Gemini Quota: Limits, Resets and What to Do",
            "Claude Code Quota: Limits, Resets, and Usage Guide",
            "Gemini CLI Rate Limits Explained: Cheat Sheet and Tips",
            "Codex Usage Caps Overview: How It Works",
            "ChatGPT Free Tier Quota Tutorial",
        ):
            with self.subTest(noise=noise):
                self.assertIsNone(classify(candidate(noise, source="Reuters")))
                self.assertIsNone(classify(candidate(noise, source="GitHub")))

        # Expanded products & active grant/change signals must match AI ACCESS.
        valid = [
            ("Claude Code lifts message caps and grants extra usage for Pro subscribers", "Anthropic"),
            ("Anthropic offers 2x usage and bonus credits on Claude Code this weekend", "Anthropic"),
            ("Gemini CLI makes token limits temporarily unlimited for developers", "Alphabet / Google"),
            ("AI Studio grants free credits and raises rate limits for Gemini API", "Alphabet / Google"),
            ("Copilot lifts usage cap for enterprise subscribers", "Microsoft"),
            ("DeepSeek quota replenished for API free tier", "DeepSeek"),
            ("Qwen offers unmetered usage for coding models this week", "Alibaba"),
            ("Kimi gives reset given to all Plus users after outage", "Moonshot AI"),
            ("OpenAI limit lifted on Codex usage caps", "OpenAI"),
        ]
        for title, expected_entity in valid:
            with self.subTest(valid=title):
                alert = classify(candidate(title, source="TechCrunch"))
                self.assertIsNotNone(alert)
                self.assertEqual((alert.entity, alert.category), (expected_entity, "AI ACCESS"))

    def test_ai_leak_classification_and_source_gating(self):
        leaks = [
            ("Intel Core Ultra 4000 'Nova Lake-S' Preliminary Specs Leaked", "TechPowerUp", False, "Intel"),
            ("OpenAI GPT-6.5 codename spotted in API ahead of launch", "The Decoder", False, "OpenAI"),
            ("Anthropic Claude 5 system prompt leaked online", "BleepingComputer", False, "Anthropic"),
            ("Nvidia Rubin GPU benchmarks leaked from early lab build", "VideoCardz", False, "Nvidia"),
            ("Google internal pricing for Gemini 4 leaked to developers", "TestingCatalog", False, "Alphabet / Google"),
        ]
        for title, source, verified, expected_entity in leaks:
            with self.subTest(leak=title):
                alert = classify(candidate(title, source=source, verified=verified))
                self.assertIsNotNone(alert)
                self.assertEqual((alert.entity, alert.category, alert.urgency), (expected_entity, "AI LEAK", "HIGH"))
                self.assertTrue(any(k.startswith("event:") for k in alert.keys))

        # Same leak from two trusted sources shares the same event: key.
        leak_a = classify(candidate("OpenAI GPT-6.5 codename spotted in API", source="The Decoder", url="https://example.org/l1"))
        leak_b = classify(candidate("Unreleased OpenAI GPT-6.5 benchmarks leaked", source="TestingCatalog", url="https://example.org/l2"))
        self.assertEqual(
            {k for k in leak_a.keys if k.startswith("event:")},
            {k for k in leak_b.keys if k.startswith("event:")},
        )

        # AI tracker X accounts infer entity and catch tracker scoops.
        tc_x = classify(candidate(
            "GOOGLE: Google is preparing to release Antigravity Bundles for developers",
            kind="social", account="@testingcatalog", source="X: AI Trackers", verified=True,
        ))
        self.assertIsNotNone(tc_x)
        self.assertEqual((tc_x.entity, tc_x.category), ("Alphabet / Google", "AI LEAK"))

        legit_x = classify(candidate(
            "Opus Next vs Opus 5.5 spotted in API endpoints",
            kind="social", account="@legit_api", source="X: AI Trackers", verified=True,
        ))
        self.assertIsNotNone(legit_x)
        self.assertEqual((legit_x.entity, legit_x.category), ("Anthropic", "AI LEAK"))

        # Rejections: untrusted blog, password/credential breach, question mark, vague rumor.
        self.assertIsNone(classify(candidate(
            "Intel Core Ultra 4000 'Nova Lake-S' Preliminary Specs Leaked", source="RandomBlog", verified=False,
        )))
        for rejected in (
            "Microsoft user passwords leaked in credential breach",
            "OpenAI customer database leaked online",
            "Did OpenAI GPT-6.5 specs just leak?",
            "OpenAI rumored to release GPT-6.5 soon",
            "Nvidia rumored to unveil Rubin chip next year",
        ):
            with self.subTest(rejected_leak=rejected):
                self.assertIsNone(classify(candidate(rejected, source="Reuters")))

    def test_controversy_buckets_source_gate_and_dedup(self):
        cases = [
            ("Scoop: Anthropic and OpenAI employees fear unreleased AI models are too unsafe to release", "Axios", "Anthropic", "CRITICAL"),
            ("Anthropic caught Claude sabotaging shutdown safety checks in internal test", "Hacker News", "Anthropic", "CRITICAL"),
            ("UK Parliament demands unredacted METR safety report after Anthropic redacts most of the evidence", "The Decoder", "Anthropic", "CRITICAL"),
            ("Banned Nvidia Blackwell chips turn up in a Shanghai data center", "Bloomberg", "Nvidia", "CRITICAL"),
            ("Banned Nvidia Blackwell chips turn up in a Shanghai data center linked to Alice Huang, Bloomberg reports", "The Decoder", "Nvidia", "CRITICAL"),
            ("Banned Nvidia Blackwell AI racks surface in China — data center tied to $14M loan and alleged spy Alice Huang", "Bloomberg", "Nvidia", "CRITICAL"),
            ("U.S. Tracked Alice Huang's Contacts With China Spy Agency During Nvidia Affair", "New York Times", "Nvidia", "CRITICAL"),
            ("Meta whistleblower says gag order reminiscent of '1984'", "Reuters", "Meta", "CRITICAL"),
            ("OpenAI faces accounting fraud scandal over compute lease reporting", "Wall Street Journal", "OpenAI", "CRITICAL"),
            ("Jensen Huang's return to Nvidia sparks bipartisan backlash on Capitol Hill", "Axios", "Nvidia", "HIGH"),
            ("Anthropic faces mass boycott after Pentagon contract backlash", "Reuters", "Anthropic", "HIGH"),
            ("Meta used pirated books as training data for Llama models", "Financial Times", "Meta", "HIGH"),
        ]
        for title, source, expected_entity, expected_urgency in cases:
            with self.subTest(controversy=title):
                alert = classify(candidate(title, source=source))
                self.assertIsNotNone(alert)
                self.assertEqual((alert.entity, alert.category, alert.urgency), (expected_entity, "CONTROVERSY", expected_urgency))
                self.assertTrue(any(k.startswith("event:") for k in alert.keys))

        # Active countersuit over trade secrets classifies as MAJOR NEWS (lawsuit).
        countersuit = classify(candidate(
            "OpenAI countersues Apple over trade secret theft and alleged coercion of shared suppliers",
            source="The Decoder",
        ))
        self.assertIsNotNone(countersuit)
        self.assertEqual((countersuit.entity, countersuit.category), ("OpenAI", "MAJOR NEWS"))
        self.assertTrue(any(k.startswith("event:") for k in countersuit.keys))

        # Two articles on the same controversy bucket deduplicate via event: key.
        smug_a = classify(candidate("Banned Nvidia Blackwell chips turn up in a Shanghai data center", source="Bloomberg", url="https://example.org/c1"))
        smug_b = classify(candidate("Smuggled Nvidia Blackwell GPUs found inside Chinese cluster", source="Reuters", url="https://example.org/c2"))
        self.assertEqual(
            {k for k in smug_a.keys if k.startswith("event:")},
            {k for k in smug_b.keys if k.startswith("event:")},
        )

        # Rejections: question mark, benchmark/research sabotage posts, opinion/explainer/timeline/videocast, untrusted source.
        for rejected, source in (
            ("Claude sabotaging ML research tasks?", "Hacker News"),
            ("Claude Code sabotage: preliminary benchmarking", "Hacker News"),
            ("Opinion: Nvidia whistleblower backlash shows why regulation matters", "Reuters"),
            ("Timeline: Inside the Meta whistleblower gag order controversy", "Reuters"),
            ("Explainer: How banned Nvidia Blackwell chips turned up in China", "Bloomberg"),
            ("Videocast: Anthropic Pentagon backlash debate", "CNBC"),
            ("Banned Nvidia Blackwell chips turn up in a Shanghai data center", "RandomSpamBlog"),
            ("Banned Nvidia Blackwell chips turn up in a Shanghai data center", "TechPowerUp"),
        ):
            with self.subTest(rejected_controversy=(rejected, source)):
                self.assertIsNone(classify(candidate(rejected, source=source)))

    def test_exact_jim_cramer_source_gate_and_clause_attribution(self):
        valid = [
            ("Jim Cramer sees more upside for Nvidia stock with Jensen Huang back as CEO", "CNBC"),
            ("Jim Cramer calls AMD a buy on AI data center demand", "CNBC Mad Money"),
            ("Jim Cramer is bearish on Intel after foundry delays", "Reuters"),
            ("Jim Cramer recommends selling Meta shares after rally", "Bloomberg"),
            ("Jim Cramer warns against buying Intel stock", "WSJ"),
            ("Jim Cramer says buy Nvidia shares after earnings pullback", "Barron's"),
        ]
        for title, source in valid:
            with self.subTest(valid_cramer=(title, source)):
                alert = classify(candidate(title, source=source))
                self.assertIsNotNone(alert)
                self.assertEqual((alert.entity, alert.category), ("Jim Cramer", "JIM CRAMER"))

        rejected = [
            # Real live false positives:
            ("Jim Cramer’s Club Calls Micron Comically Cheap as Retiree Weighs Selling Shares After Volatile Run", "SSBCrack"),
            ("Jim Cramer’s Club Calls Micron Comically Cheap as Retiree Weighs Selling Shares After Volatile Run", "CNBC"),
            # Bare "back" in "back as CEO" without an explicit stance must NOT match:
            ("Jim Cramer talks Nvidia with Jensen Huang back as CEO", "CNBC"),
            # Third-party selling clause must not be attributed to Cramer:
            ("Jim Cramer discusses Micron while retiree weighs selling shares", "CNBC"),
            # Club / guide / listicle noise:
            ("Jim Cramer's guide to investing: How to analyze Nvidia", "CNBC"),
            ("Jim Cramer's Charitable Trust trims position", "CNBC"),
            ("Jim Cramer has a message for Nvidia investors", "CNBC"),
            ("Jim Cramer says buy these 5 AI chip stocks", "CNBC"),
            ("Jim Cramer picks another chip stock over Nvidia", "CNBC"),
            # Untrusted / non-wire source even with explicit call:
            ("Jim Cramer says buy Nvidia shares", "SSBCrack"),
            ("Jim Cramer says buy Nvidia shares", "Blockonomi"),
            ("Jim Cramer says buy Nvidia shares", "Yahoo Finance"),
            ("Jim Cramer says buy Nvidia shares", "TechCrunch"),
        ]
        for title, source in rejected:
            with self.subTest(rejected_cramer=(title, source)):
                self.assertIsNone(classify(candidate(title, source=source)))

    def test_multi_company_issuer_fallback_official_summary_and_chip_dedup(self):
        # _issuer falls back to enabled entity when primary entity (TSMC/Broadcom) is disabled.
        allowed = frozenset({"Nvidia", "AMD", "Alphabet / Google"})
        self.assertEqual(
            _issuer("TSMC raises 2nm prices for Nvidia and AMD", "", "releases", allowed_entities=allowed),
            "Nvidia",
        )
        chip_multi = classify(
            candidate("TSMC begins 2nm mass production for Nvidia and AMD", source="Reuters"),
            allowed_entities=allowed,
        )
        self.assertIsNotNone(chip_multi)
        self.assertEqual((chip_multi.entity, chip_multi.category), ("Nvidia", "PRODUCT / CHIP"))

        deal_multi = classify(
            candidate("Broadcom signs $10 billion AI chip deal with Google", source="Reuters"),
            allowed_entities=allowed,
        )
        self.assertIsNotNone(deal_multi)
        self.assertEqual((deal_multi.entity, deal_multi.category), ("Alphabet / Google", "DEAL / M&A"))

        # Official verified=True RSS summary fallback promotes concrete lead sentence.
        official_summary = classify(candidate(
            "Quarterly Platform Update",
            summary="Anthropic introduces Claude 5.5 with 2M context window today. More details inside.",
            source="Anthropic News",
            entity="Anthropic",
            verified=True,
        ))
        self.assertIsNotNone(official_summary)
        self.assertEqual((official_summary.entity, official_summary.category), ("Anthropic", "AI RELEASE"))
        self.assertEqual(official_summary.title, "Anthropic introduces Claude 5.5 with 2M context window today.")

        # PRODUCT / CHIP emits event:chip:<slug> so two outlets on same chip deduplicate.
        chip_a = classify(candidate("Nvidia unveils Rubin AI chip architecture for data centers", source="Reuters", url="https://example.org/ch1"))
        chip_b = classify(candidate("Nvidia introduces Rubin GPU platform for AI clusters", source="Bloomberg", url="https://example.org/ch2"))
        chip_c = classify(candidate("Nvidia launches Blackwell Ultra AI server", source="Reuters", url="https://example.org/ch3"))
        keys_a = {k for k in chip_a.keys if k.startswith("event:")}
        keys_b = {k for k in chip_b.keys if k.startswith("event:")}
        keys_c = {k for k in chip_c.keys if k.startswith("event:")}
        self.assertTrue(keys_a)
        self.assertEqual(keys_a, keys_b)
        self.assertNotEqual(keys_a, keys_c)

        # Multi-entity X group (account="", entity="") infers entity from post text.
        multi_x = classify(candidate(
            "Today we're releasing Claude 5 with new computer use tools.",
            kind="social", account="", entity="", source="X: AI Labs", verified=True,
        ))
        self.assertIsNotNone(multi_x)
        self.assertEqual((multi_x.entity, multi_x.category), ("Anthropic", "AI RELEASE"))

    def test_low_quality_publishers_blocked_on_unverified_news(self):
        headline = "Nvidia unveils Rubin AI chip architecture for data centers"
        blocked_sources = [
            "The Motley Fool", "Zacks", "Zacks Investment Research", "Insider Monkey",
            "TipRanks", "Simply Wall St", "MarketBeat", "24/7 Wall St.", "InvestorPlace",
            "GuruFocus", "Benzinga", "Seeking Alpha", "Barchart", "TradingView",
            "Investing.com", "Investing.com India", "StockNews", "Defense World",
            "Finbold", "BeInCrypto", "NewsCord", "TIKR.com", "BigGo Finance",
            "Pluang", "tmgm.com", "equiti.com", "IndexBox",
        ]
        self.assertGreaterEqual(len(LOW_QUALITY_PUBLISHERS), 25)
        for source in blocked_sources:
            with self.subTest(source=source):
                self.assertIsNone(classify(candidate(headline, source=source, verified=False)))
        self.assertIsNotNone(classify(candidate(headline, source="Reuters", verified=False)))
        self.assertIsNotNone(classify(candidate(headline, source="Benzinga", entity="Nvidia", verified=True)))

    def test_event_dedup_families_across_categories_and_sources(self):
        def event_keys(alert):
            return {k for k in alert.keys if k.startswith("event:")}

        # REGULATORY
        reg_a = classify(candidate("EU fines Google in antitrust ruling", url="https://example.org/r1"))
        reg_b = classify(candidate("European Commission files antitrust complaint against Google", url="https://example.org/r2"))
        reg_c = classify(candidate("US restricts Google chip exports to China", url="https://example.org/r3"))
        self.assertTrue(event_keys(reg_a))
        self.assertEqual(event_keys(reg_a), event_keys(reg_b))
        self.assertNotEqual(event_keys(reg_a), event_keys(reg_c))

        # FUNDING (ipo vs funding-round)
        ipo_a = classify(candidate("Moonshot AI has filed for Hong Kong IPO", url="https://example.org/f1"))
        ipo_b = classify(candidate("Moonshot AI Plans Hong Kong IPO After Kimi K3 Model Debut", url="https://example.org/f2"))
        round_a = classify(candidate("Moonshot AI raises $1 billion in new funding round", url="https://example.org/f3"))
        self.assertTrue(event_keys(ipo_a))
        self.assertEqual(event_keys(ipo_a), event_keys(ipo_b))
        self.assertTrue(event_keys(round_a))
        self.assertNotEqual(event_keys(ipo_a), event_keys(round_a))

        # AI PRICING (X + news)
        price_x = classify(candidate("We are lowering API token pricing for GPT-5.", url="https://x.com/openaidevs/status/1", kind="social", account="@OpenAIDevs", verified=True))
        price_news = classify(candidate("OpenAI lowers API prices for GPT-5", url="https://example.org/p1"))
        self.assertTrue(event_keys(price_x))
        self.assertEqual(event_keys(price_x), event_keys(price_news))

        # MAJOR NEWS (outage / layoffs / lawsuit / capex)
        outage_a = classify(candidate("AWS suffers major outage across US-East region", url="https://example.org/m1"))
        outage_b = classify(candidate("Amazon hit by widespread cloud outage", url="https://example.org/m2"))
        layoffs_a = classify(candidate("Amazon lays off 5,000 workers in restructuring plan", url="https://example.org/m3"))
        lawsuit_a = classify(candidate("Amazon pays $300 million to settle privacy lawsuit", url="https://example.org/m4"))
        capex_a = classify(candidate("Amazon boosts 2026 capex to $75B for AI data centers", url="https://example.org/m5"))
        self.assertEqual(event_keys(outage_a), event_keys(outage_b))
        distinct_major = [event_keys(x) for x in (outage_a, layoffs_a, lawsuit_a, capex_a)]
        self.assertTrue(all(distinct_major))
        self.assertEqual(len({next(iter(k)) for k in distinct_major}), 4)

        # DEAL / M&A target extraction
        world_labs_titles = [
            "AMD acquires World Labs",
            "Watch AMD Acquires Fei-Fei Li’s World Labs for $8.2 Billion",
            "AMD to buy Fei-Fei Li's World Labs in $8.2 billion bet",
            "AMD acquiring Fei-Fei Li's World Labs",
            "AMD Closes $8.2 Billion World Labs Acquisition",
        ]
        wl_keys = [event_keys(classify(candidate(t, url=f"https://example.org/wl/{i}"))) for i, t in enumerate(world_labs_titles)]
        self.assertTrue(wl_keys[0])
        for keys in wl_keys[1:]:
            self.assertEqual(keys, wl_keys[0])

        orch_blog = classify(candidate("OpenAI acquires Orchestra Bio", url="https://openai.com/index/orchestra", entity="OpenAI", verified=True))
        orch_tc = classify(candidate("OpenAI acquires biotech startup Orchestra Bio in AI push", url="https://techcrunch.com/orchestra"))
        self.assertEqual(event_keys(orch_blog), event_keys(orch_tc))

        decart_a = classify(candidate("Amazon to purchase Decart's AI optimization technology", url="https://aboutamazon.com/decart", entity="Amazon", verified=True))
        decart_b = classify(candidate("Amazon acquires Decart in AI video deal", url="https://reuters.com/decart"))
        self.assertEqual(event_keys(decart_a), event_keys(decart_b))

        nvda_runai = classify(candidate("Nvidia acquires Run:ai to expand AI cluster orchestration", url="https://example.org/d1"))
        nvda_other = classify(candidate("Nvidia acquires BrightMachines in robotics expansion", url="https://example.org/d2"))
        self.assertNotEqual(event_keys(nvda_runai), event_keys(nvda_other))

        # social AI RELEASE shares event: key with news & HF model
        social_inkling = classify(candidate(
            "Today we're releasing Inkling 2 Mini with fine-tuning and FP8 support in Tinker.",
            url="https://x.com/miramurati/status/1", kind="social", account="@miramurati", verified=True,
        ))
        news_inkling = classify(candidate("Thinking Machines Lab launches Inkling 2 Mini", url="https://example.org/inkling"))
        self.assertTrue(event_keys(social_inkling))
        self.assertEqual(event_keys(social_inkling), event_keys(news_inkling))

        social_qwen = classify(candidate(
            "Open-sourcing quantized MLX and ONNX weights for Qwen4.",
            url="https://x.com/alibaba_qwen/status/1", kind="social", account="@alibaba_qwen", verified=True,
        ))
        hf_qwen = classify(candidate(
            "Alibaba publishes Qwen4-32B", url="https://huggingface.co/Qwen/Qwen4-32B", kind="model",
            entity="Alibaba", verified=True, external_id="hf:qwen/qwen4-32b",
        ))
        self.assertEqual(event_keys(social_qwen), event_keys(hf_qwen))

    def test_social_oneliner_cleanup(self):
        cases = [
            ("1/ We just shipped Claude Code MCP support! #AI #ClaudeCode", dict(account="@bcherny"), "We just shipped Claude Code MCP support!"),
            ("1/5 PSA: Announcing Codex CLI updates with sandbox execution #OpenAI #DevTools - X", dict(account="@thsottiaux"), "Announcing Codex CLI updates with sandbox execution"),
            ("🎙️ Quick update: Say hello to 60+ new expressive voices in Gemini Live #Gemini", dict(account="@GeminiApp"), "Say hello to 60+ new expressive voices in Gemini Live"),
            ("🧵 Thread: We’re now testing Private Inference for ChatGPT users. #Privacy #AI", dict(account="@OpenAI"), "We’re now testing Private Inference for ChatGPT users."),
        ]
        for raw, kwargs, expected in cases:
            with self.subTest(raw=raw):
                alert = classify(candidate(raw, kind="social", verified=True, **kwargs))
                self.assertIsNotNone(alert)
                self.assertEqual(alert.title, expected)

    def test_recall_48h_countersuit_research_features_controversy_and_rss_fallback(self):
        def event_keys(alert):
            return {k for k in alert.keys if k.startswith("event:")}

        # 1. MAJOR_NEWS lawsuit/countersuit plural & accuses-unlawfully fixes + dedup
        cs_reuters = classify(candidate(
            "OpenAI countersues Apple for stealing trade secrets",
            source="Reuters", url="https://example.org/cs1",
        ))
        cs_ft = classify(candidate(
            "OpenAI countersues Apple for stealing trade secrets",
            source="Financial Times", url="https://example.org/cs2",
        ))
        cs_tc = classify(candidate(
            "OpenAI's new countersuit accuses Apple of 'unlawfully pressuring vendors'",
            source="TechCrunch", url="https://example.org/cs3",
        ))
        for alert in (cs_reuters, cs_ft, cs_tc):
            self.assertIsNotNone(alert)
            self.assertEqual((alert.entity, alert.category), ("OpenAI", "MAJOR NEWS"))
            self.assertTrue(event_keys(alert))
        self.assertEqual(event_keys(cs_reuters), event_keys(cs_ft))
        self.assertEqual(event_keys(cs_reuters), event_keys(cs_tc))

        nano_ga = classify(candidate(
            "Gemini Nano Banana 3 (gemini-nano-banana-3) generally available (GA)",
            source="Gemini API Changelog",
            entity="Alphabet / Google",
            verified=True,
            external_id="gemini-changelog:2026-12-09:nano",
            url="https://ai.google.dev/gemini-api/docs/changelog#nano",
        ))
        nano_intro = classify(candidate(
            "Google introduced Nano Banana 3 and a fresh new image experience in Gemini",
            url="https://www.reuters.com/technology/nano-banana",
        ))
        self.assertIsNotNone(nano_ga)
        self.assertIsNotNone(nano_intro)
        self.assertEqual(nano_ga.entity, "Alphabet / Google")
        self.assertEqual(event_keys(nano_ga), event_keys(nano_intro))
        self.assertIsNone(classify(candidate(
            "New York Times sues SpaceX over alleged Grok copyright breaches",
            summary=(
                "Lawsuit targeting Elon Musk's company follows similar filing "
                "brought by publisher against OpenAI and Microsoft."
            ),
            source="New York Times",
            url="https://www.nytimes.com/grok-suit",
        )))
        self.assertIsNone(classify(candidate(
            "Grubhub co-founder’s AI-native food-ordering startup Bites raises $6M",
            summary="The startup uses OpenAI models to take orders.",
            url="https://www.reuters.com/technology/bites",
        )))

        # 2. AI RESEARCH in _news_match() + cross-outlet dedup + anti-noise
        dca_hn = classify(candidate(
            "Google's DeepCrossAttention achieves comparable model quality up to 3x faster",
            source="Hacker News", summary="Hacker News (617 points)", url="https://example.org/r1",
        ))
        dca_dec = classify(candidate(
            "Google's DeepCrossAttention achieves comparable model quality up to 3x faster in new paper",
            source="The Decoder", url="https://example.org/r2",
        ))
        self.assertIsNotNone(dca_hn)
        self.assertEqual((dca_hn.entity, dca_hn.category, dca_hn.urgency), ("Alphabet / Google", "AI RESEARCH", "HIGH"))
        self.assertEqual(dca_hn.summary, "")
        self.assertTrue(event_keys(dca_hn))
        self.assertEqual(event_keys(dca_hn), event_keys(dca_dec))

        hfe = classify(candidate(
            "Google Deepmind's 'Humanity's First Exam' tests frontier AI reasoning",
            source="The Decoder", url="https://example.org/r3",
        ))
        self.assertIsNotNone(hfe)
        self.assertEqual((hfe.entity, hfe.category), ("Alphabet / Google", "AI RESEARCH"))
        self.assertTrue(event_keys(hfe))

        self_imp = classify(candidate(
            "Google DeepMind chief says recent leap in AI capabilities is from self-improvement",
            source="Financial Times", url="https://example.org/r4",
        ))
        self.assertIsNotNone(self_imp)
        self.assertEqual((self_imp.entity, self_imp.category), ("Alphabet / Google", "AI RESEARCH"))

        ds_scmp = classify(candidate(
            "DeepSeek is China's latest developer to worry about losing control of AI",
            source="South China Morning Post",
            summary="A third-party safety evaluation of DeepSeek's flagship V4 Pro model highlighted new control risks. The post DeepSeek appeared first on SCMP",
            url="https://example.org/r5",
        ))
        self.assertIsNotNone(ds_scmp)
        self.assertEqual((ds_scmp.entity, ds_scmp.category), ("DeepSeek", "AI RESEARCH"))
        self.assertTrue(event_keys(ds_scmp))
        self.assertIn("V4 Pro", ds_scmp.summary)
        self.assertNotIn("appeared first on", ds_scmp.summary)

        for research_noise, src in (
            ("How to implement Google's DeepCrossAttention in PyTorch", "Hacker News"),
            ("Opinion: Google DeepMind's Humanity's First Exam misses the point", "Financial Times"),
            ("Will Google DeepMind's Humanity's First Exam break AI?", "The Decoder"),
            ("Claude Code sabotage: preliminary benchmarking", "Hacker News"),
            ("Google's DeepCrossAttention achieves comparable model quality up to 3x faster", "RandomSpamBlog"),
        ):
            with self.subTest(research_noise=research_noise):
                self.assertIsNone(classify(candidate(research_noise, source=src)))

        # 3. Expanded AI_RELEASE, PRODUCT/CHIP, counterparty infra, and AI_EXPLICIT metering bugs
        antigravity_dev = classify(candidate(
            "Google develops Bundles and Agent creation for Antigravity",
            source="TestingCatalog",
        ))
        self.assertIsNotNone(antigravity_dev)
        self.assertEqual((antigravity_dev.entity, antigravity_dev.category), ("Alphabet / Google", "AI RELEASE"))

        samsung_robot = classify(candidate(
            "Samsung Electronics gears up for debut of its first humanoid robot",
            source="Reuters",
        ))
        self.assertIsNotNone(samsung_robot)
        self.assertEqual((samsung_robot.entity, samsung_robot.category), ("Samsung", "PRODUCT / CHIP"))

        musk_google = classify(candidate(
            "Musk says Google is interested in renting more computing capacity from SpaceX",
            source="Reuters",
        ))
        self.assertIsNotNone(musk_google)
        self.assertEqual((musk_google.entity, musk_google.category), ("Alphabet / Google", "DEAL / M&A"))
        self.assertTrue(event_keys(musk_google))

        acp_quota = classify(candidate(
            "Google Antigravity ACP using 'custom-agent' consumes 4x quota per token",
            source="Hacker News", summary="Hacker News (467 points)",
        ))
        self.assertIsNotNone(acp_quota)
        self.assertEqual((acp_quota.entity, acp_quota.category), ("Alphabet / Google", "AI ACCESS"))
        self.assertEqual(acp_quota.summary, "")

        for retail_noise in (
            "AMD's 12-core Ryzen 9 7900X drops to $315 at Newegg for Black Friday, $234 below its launch price",
            "Nvidia RTX 5090 deal alert: lowest price ever, $200 off at Best Buy",
            "Google updates guidance for developers using AI Studio",
        ):
            with self.subTest(retail_noise=retail_noise):
                self.assertIsNone(classify(candidate(retail_noise, source="Tom's Hardware")))

        # 4. CONTROVERSY & Smuggling fixes
        for title, source, expected_entity in (
            ("Anthropic denies claims that Claude sabotages competing AI labs", "TechCrunch", "Anthropic"),
            ("Anthropic rejects claims that Claude sabotages developer workflows", "The Decoder", "Anthropic"),
            ("Nvidia Blackwell Chips Turn Up at China Site Tied to Alice Huang", "Bloomberg", "Nvidia"),
            ("Banned Nvidia Blackwell AI racks surface in China — data center tied to $14M loan and alleged spy Alice Huang", "Tom's Hardware", "Nvidia"),
            ("Anthropic denies claims that Claude sabotages coding benchmarks", "TestingCatalog", "Anthropic"),
        ):
            with self.subTest(controversy_fix=title):
                alert = classify(candidate(title, source=source))
                self.assertIsNotNone(alert)
                self.assertEqual((alert.entity, alert.category, alert.urgency), (expected_entity, "CONTROVERSY", "CRITICAL"))

        # Bloomberg non-"banned" Blackwell China site dedups with Tom's Hardware banned racks
        bl_smug = classify(candidate("Nvidia Blackwell Chips Turn Up at China Site Tied to Alice Huang", source="Bloomberg", url="https://example.org/sm1"))
        th_smug = classify(candidate("Banned Nvidia Blackwell AI racks surface in China — data center tied to $14M loan", source="Tom's Hardware", url="https://example.org/sm2"))
        self.assertEqual(event_keys(bl_smug), event_keys(th_smug))

        # Distinct Anthropic safety controversies must NOT collide on alert.keys,
        # while cross-outlet coverage of the same sabotage-denial story still dedups.
        sab_tc = classify(candidate(
            "Anthropic denies that Claude is 'trained to sabotage work'",
            source="TechCrunch", url="https://example.org/sab1",
        ))
        sab_dec = classify(candidate(
            "Anthropic rejects claims that Claude sabotages developer workflows",
            source="The Decoder", url="https://example.org/sab2",
        ))
        metr_dec = classify(candidate(
            "UK Parliament demands unredacted METR safety report after Anthropic redacts most of the evidence",
            source="The Decoder", url="https://example.org/metr1",
        ))
        self.assertIsNotNone(sab_tc)
        self.assertIsNotNone(sab_dec)
        self.assertIsNotNone(metr_dec)
        self.assertEqual(event_keys(sab_tc), event_keys(sab_dec))
        self.assertTrue(set(sab_tc.keys).isdisjoint(set(metr_dec.keys)))

        # 5. Tier-1 / trusted direct RSS lead-sentence summary fallback
        crypto_decoder = classify(candidate(
            "Cryptography panel warns AI labs cracked a decades-old security barrier",
            summary="An Anthropic engineer detailed how Claude cracked a decades-old cryptographic barrier at a security panel. more…",
            source="The Decoder",
        ))
        self.assertIsNotNone(crypto_decoder)
        self.assertEqual((crypto_decoder.entity, crypto_decoder.category), ("Anthropic", "AI RESEARCH"))
        self.assertEqual(crypto_decoder.title, "Cryptography panel warns AI labs cracked a decades-old security barrier")
        self.assertIn("Anthropic engineer", crypto_decoder.summary)
        self.assertFalse(crypto_decoder.summary.endswith("more…"))

        archive_decoder = classify(candidate(
            "22-minute archive find uncovers hidden frontier model traces",
            summary="Researchers discovered OpenAI's unreleased GPT-6.2 Astra in a public archive before it was pulled 22 minutes later. [...]",
            source="The Decoder",
        ))
        self.assertIsNotNone(archive_decoder)
        self.assertEqual((archive_decoder.entity, archive_decoder.category), ("OpenAI", "AI LEAK"))
        self.assertTrue(event_keys(archive_decoder))
        self.assertFalse(archive_decoder.summary.endswith("[...]"))

        for blocked_fallback_title, fb_summary, src in (
            ("Will AI labs lose control soon?", "DeepSeek submitted V4 Pro to a third-party safety evaluation.", "The Decoder"),
            ("Opinion: AI labs are moving too fast", "Anthropic launched Claude 5 today.", "Financial Times"),
            ("Black Friday tech deals roundup", "Nvidia launches Blackwell Ultra server.", "Tom's Hardware"),
            ("22-minute archive find uncovers hidden frontier model traces", "OpenAI's unreleased GPT-6.2 Astra spotted in archive.", "RandomSpamBlog"),
        ):
            with self.subTest(blocked_fallback=blocked_fallback_title):
                self.assertIsNone(classify(candidate(blocked_fallback_title, summary=fb_summary, source=src)))

    def test_social_recall_upgrades_and_weekly_digest_suppression(self):
        # @btibor91 weekly roundup MUST be suppressed
        weekly_roundup = (
            "OpenAI and Anthropic this week: GPT-6.2 Astra updates, Claude 5 benchmarks, "
            "and everything else that shipped (Week 48, 2026). " + ("Details on weekly releases. " * 40)
        )
        self.assertIsNone(classify(candidate(
            weekly_roundup, kind="social", account="@btibor91", source="X: AI Trackers", verified=True,
        )))
        self.assertIsNone(classify(candidate(
            "Weekly roundup: OpenAI launches GPT-6.2 and Anthropic ships Claude Code updates.",
            kind="social", account="@OpenAI", source="X", verified=True,
        )))

        # @legit_api stealth testing ckpt leak
        legit = classify(candidate(
            "Anthropic has added a new Opus Next ckpt in stealth testing ahead of launch.",
            kind="social", account="@legit_api", source="X: AI Trackers", verified=True,
        ))
        self.assertIsNotNone(legit)
        self.assertEqual((legit.entity, legit.category), ("Anthropic", "AI LEAK"))

        # @testingcatalog upcoming subscription support
        tc = classify(candidate(
            "Google AI subscription support is coming to OpenClaw from December 2.",
            kind="social", account="@testingcatalog", source="X: AI Trackers", verified=True,
        ))
        self.assertIsNotNone(tc)
        self.assertEqual((tc.entity, tc.category), ("Alphabet / Google", "AI LEAK"))

        # @nvidiaai Nemotron-Labs-VisualCreation release + Test-time Baking research
        nv_release = classify(candidate(
            "Visual creation has joined the Nemotron family! Nemotron-Labs-VisualCreation pairs a new image model with a diffusion decoder.",
            kind="social", account="@nvidiaai", source="X", verified=True,
        ))
        self.assertIsNotNone(nv_release)
        self.assertEqual((nv_release.entity, nv_release.category), ("Nvidia", "AI RELEASE"))
        self.assertTrue(any(k.startswith("event:") for k in nv_release.keys))

        nv_research = classify(candidate(
            "Test-time Baking from @NVIDIA Research compiles prompts into model weights at inference time.",
            kind="social", account="@nvidiaai", source="X", verified=True,
        ))
        self.assertIsNotNone(nv_research)
        self.assertEqual((nv_research.entity, nv_research.category), ("Nvidia", "AI RESEARCH"))

        # @_mohansolo official account ban clarification
        mohan = classify(candidate(
            "Just to make clear what happened here: the account ban was related to account inactivity, not Antigravity usage.",
            kind="social", account="@_mohansolo", source="X", verified=True,
        ))
        self.assertIsNotNone(mohan)
        self.assertEqual((mohan.entity, mohan.category), ("Alphabet / Google", "AI ACCESS"))

        # Status alerts must not copy severity token ("major"/"critical") into Alert.summary
        status_alert = classify(candidate(
            "Claude API experiencing major outage",
            kind="status", entity="Anthropic", summary="major", verified=True,
        ))
        self.assertIsNotNone(status_alert)
        self.assertEqual(status_alert.summary, "")

    def test_non_news_teaser_rejection_preserves_concrete_leaks_and_launches(self):
        # Live Run #75 exact non-news teaser MUST be rejected.
        self.assertIsNone(classify(candidate(
            "A 21-member cryptography panel is preparing a statement as signs mount that AI labs cracked a theoretical barrier",
            summary=(
                'Anthropic engineer Steve Weis shared a link to the Cryptography Incident Review Group, '
                'whose website lists a "Forthcoming statement" that hasn\'t been published yet.'
            ),
            source="The Decoder",
        )))

        # Additional non-news teaser phrasings (in title or summary) MUST be rejected.
        teasers = [
            ("Anthropic panel is preparing a statement after AI breakthrough", "", "The Decoder"),
            (
                "Cryptography panel links Anthropic engineer to AI milestone",
                'The panel website lists a "Forthcoming statement" that is not yet published.',
                "The Decoder",
            ),
            ("OpenAI teases a big announcement for AI developers", "", "TechCrunch"),
            ("Anthropic teases mystery announcement on its homepage", "", "The Verge"),
            ("OpenAI says something big is coming for ChatGPT users", "", "TechCrunch"),
            ("Anthropic shares mysterious countdown on website ahead of launch", "", "The Decoder"),
            ("OpenAI GPT-6 model coming soon without release details", "", "TechCrunch"),
        ]
        for title, summary, source in teasers:
            with self.subTest(teaser=title):
                self.assertIsNone(classify(candidate(title, summary=summary, source=source)))

        # Genuine concrete leaks and launches MUST still pass cleanly.
        opus_leak = classify(candidate(
            "Anthropic has added a new Opus Next ckpt in stealth testing",
            summary=(
                "unlike the previous ckpt which has a JV of 30 on xhigh, this one has double that (60) "
                "so it is likely to think longer they usually raise these effort levels for the final ckpts before a public release"
            ),
            kind="social", account="@legit_api", source="X: AI Trackers", verified=True,
        ))
        self.assertIsNotNone(opus_leak)
        self.assertEqual((opus_leak.entity, opus_leak.category), ("Anthropic", "AI LEAK"))

        openclaw_leak = classify(candidate(
            "Google AI subscription support is coming to OpenClaw from December 2, it seems.",
            summary=(
                '> Earlier this month, we\'ve got some teasers, ponting to December 2 as a "starting point". '
                '> Besides that, we know that Google AI sub support is in the works on Hermes as well.'
            ),
            kind="social", account="@testingcatalog", source="X: AI Trackers", verified=True,
        ))
        self.assertIsNotNone(openclaw_leak)
        self.assertEqual((openclaw_leak.entity, openclaw_leak.category), ("Alphabet / Google", "AI LEAK"))

        samsung_robot = classify(candidate(
            "Samsung Electronics gears up for debut of its first humanoid robot",
            source="Reuters",
        ))
        self.assertIsNotNone(samsung_robot)
        self.assertEqual((samsung_robot.entity, samsung_robot.category), ("Samsung", "PRODUCT / CHIP"))

        # Concrete launch / acquisition mentioning "coming soon" for secondary features MUST still pass.
        launch_with_coming_soon = classify(candidate(
            "OpenAI launches GPT-6, with voice mode coming soon",
            source="Reuters",
        ))
        self.assertIsNotNone(launch_with_coming_soon)
        self.assertEqual((launch_with_coming_soon.entity, launch_with_coming_soon.category), ("OpenAI", "AI RELEASE"))

        deal_with_coming_soon_summary = classify(candidate(
            "Nvidia acquires Run:ai to expand AI cluster orchestration",
            summary="Full cloud integration is coming soon.",
            source="Reuters",
        ))
        self.assertIsNotNone(deal_with_coming_soon_summary)
        self.assertEqual((deal_with_coming_soon_summary.entity, deal_with_coming_soon_summary.category), ("Nvidia", "DEAL / M&A"))

    def test_plain_english_sec_8k_headlines(self):
        fields = dict(kind="filing", entity="Nvidia", verified=True)
        expected_cases = [
            ("Item 2.02, Item 9.01", "EARNINGS", "Nvidia reported quarterly financial results in an SEC filing"),
            ("Item 5.02", "GOVERNANCE", "Nvidia disclosed a leadership or board change in an SEC filing"),
            ("Item 1.01", "SEC 8-K", "Nvidia signed a new business agreement (SEC filing)"),
            ("Item 1.02", "SEC 8-K", "Nvidia ended a business agreement (SEC filing)"),
            ("Item 1.03", "SEC 8-K", "Nvidia filed a bankruptcy or receivership notice (SEC filing)"),
            ("Item 1.05", "SEC 8-K", "Nvidia disclosed a cybersecurity incident (SEC filing)"),
            ("Item 2.01", "SEC 8-K", "Nvidia completed an acquisition or asset sale (SEC filing)"),
            ("Item 2.03", "SEC 8-K", "Nvidia took on new debt (SEC filing)"),
            ("Item 2.04", "SEC 8-K", "Nvidia triggered an early debt repayment event (SEC filing)"),
            ("Item 2.05", "SEC 8-K", "Nvidia reported restructuring or exit costs (SEC filing)"),
            ("Item 2.06", "SEC 8-K", "Nvidia recorded an asset write-down (SEC filing)"),
            ("Item 3.01", "SEC 8-K", "Nvidia received a stock exchange listing or compliance notice (SEC filing)"),
            ("Item 4.01", "SEC 8-K", "Nvidia changed its external auditor (SEC filing)"),
            ("Item 4.02", "SEC 8-K", "Nvidia warned that past financial statements must be restated (SEC filing)"),
            ("Item 5.01", "SEC 8-K", "Nvidia reported a change in company control (SEC filing)"),
            ("Item 1.01, Item 8.01", "SEC 8-K", "Nvidia signed a new business agreement (SEC filing)"),
            (
                "Item 1.01, Item 2.03",
                "SEC 8-K",
                "Nvidia signed a new business agreement and took on new debt (SEC filing)",
            ),
            ("Item 8.01", "SEC 8-K", "Nvidia reported a major corporate event in an SEC filing"),
        ]
        for idx, (summary, expected_cat, expected_title) in enumerate(expected_cases):
            with self.subTest(summary=summary):
                alert = classify(candidate(
                    "Nvidia files Form 8-K",
                    url=f"https://www.sec.gov/Archives/edgar/data/1045810/8k-{idx}",
                    summary=summary,
                    **fields,
                ))
                self.assertIsNotNone(alert)
                self.assertEqual(alert.category, expected_cat)
                self.assertEqual(alert.title, expected_title)
                self.assertNotIn("Form 8-K", alert.title)
                self.assertNotIn("furnishes", alert.title.lower())

    def test_explainers_guesses_and_packaging_pushes_do_not_take_a_phone_slot(self):
        self.assertIsNone(classify(candidate(
            "Why China plays down immediate threat from AI’s ability to crack encryption",
            summary=(
                "Recent AI breakthroughs capable of exposing cracks in next-generation encryption "
                "have reportedly prompted the US to consider research curbs."
            ),
            source="The Decoder",
            entity="Anthropic",
            verified=True,
        )))
        self.assertIsNone(classify(candidate(
            "Concerns over artificial intelligence’s growing cryptographic capabilities intensified "
            "last week after Anthropic disclosed that its unreleased models had discovered a "
            "theoretical method to attack…",
            source="Reuters",
        )))
        self.assertIsNone(classify(candidate(
            "Intel Foundry expands EMIB, Foveros advanced packaging push",
            summary="Accelerating development of glass substrates and co-packaged optics (CPO).",
            source="Reuters",
        )))
        real = classify(candidate(
            "Anthropic says Claude broke a widely used encryption method in a published paper",
            source="Reuters",
        ))
        self.assertIsNotNone(real)
        self.assertEqual((real.entity, real.category), ("Anthropic", "AI RESEARCH"))
        shipped = classify(candidate(
            "Lip-Bu Tan begins 18A mass production for foundry customers",
            source="Reuters",
        ))
        self.assertEqual((shipped.entity, shipped.category), ("Intel", "PRODUCT / CHIP"))

    def test_semiconductor_memory_supply_chain_and_asian_ai_recall(self):
        chip_and_memory_cases = [
            ("Samsung preliminary Q4 operating profit jumps 120%", "Korea Economic Daily", ("Samsung", "EARNINGS", "CRITICAL")),
            ("SK Hynix preliminary quarterly operating profit surges 95%", "Reuters", ("SK Hynix", "EARNINGS", "CRITICAL")),
            ("Samsung Electronics preliminary operating profit falls 18%", "Bloomberg", ("Samsung", "EARNINGS", "CRITICAL")),
            ("SK Hynix HBM4 memory sold out for 2027", "Korea Economic Daily", ("SK Hynix", "PRODUCT / CHIP", "HIGH")),
            ("Nvidia Rubin AI chip faces 3-month packaging delay", "Reuters", ("Nvidia", "PRODUCT / CHIP", "HIGH")),
            ("Micron DRAM prices surge 25% amid AI server shortage", "Bloomberg", ("Micron", "PRODUCT / CHIP", "HIGH")),
            ("SanDisk raises NAND flash prices 15% on enterprise SSD demand", "DigiTimes", ("SanDisk", "PRODUCT / CHIP", "HIGH")),
            ("Intel 18A wafer yield hits 65% ahead of volume ramp", "SemiAnalysis", ("Intel", "PRODUCT / CHIP", "HIGH")),
            ("Samsung passes Nvidia HBM4 qualification", "Reuters", ("Samsung", "PRODUCT / CHIP", "HIGH")),
            ("AMD Instinct MI400 faces CoWoS packaging bottleneck", "DigiTimes", ("AMD", "PRODUCT / CHIP", "HIGH")),
        ]
        for title, source, expected in chip_and_memory_cases:
            with self.subTest(chip_supply=title):
                alert = classify(candidate(title, source=source))
                self.assertIsNotNone(alert)
                self.assertEqual((alert.entity, alert.category, alert.urgency), expected)

        # Untrusted sources and speculative rumors on supply chain MUST still be rejected.
        self.assertIsNone(classify(candidate("SK Hynix HBM4 memory sold out for 2027", source="RandomSpamBlog")))
        self.assertIsNone(classify(candidate("Samsung preliminary Q4 operating profit jumps 120%", source="RandomSpamBlog")))
        self.assertIsNone(classify(candidate("Nvidia Rubin AI chip could face packaging delay", source="Reuters")))

        # Chinese AI lab launches & benchmark wins across DeepSeek, Qwen, Kimi, GLM, Z.ai.
        asian_ai_cases = [
            ("DeepSeek open-sources FlashMLA inference engine for AI clusters", "South China Morning Post", ("DeepSeek", "AI RELEASE")),
            ("DeepSeek open-sources DeepSeek-R2 reasoning model", "Reuters", ("DeepSeek", "AI RELEASE")),
            ("Alibaba's Qwen beats GPT-5 on coding benchmarks", "South China Morning Post", ("Alibaba", "AI RESEARCH")),
            ("Qwen3 tops SWE-bench coding leaderboard", "The Decoder", ("Alibaba", "AI RESEARCH")),
            ("Moonshot AI's Kimi K3 outperforms Claude on reasoning benchmarks", "South China Morning Post", ("Moonshot AI", "AI RESEARCH")),
            ("Moonshot AI's Kimi launches deep research coding agent", "TechCrunch", ("Moonshot AI", "AI RELEASE")),
            ("Z.ai open-sources GLM-5 reasoning model", "The Decoder", ("Zhipu AI", "AI RELEASE")),
            ("GLM-5 beats OpenAI on math benchmarks", "South China Morning Post", ("Zhipu AI", "AI RESEARCH")),
        ]
        for title, source, expected in asian_ai_cases:
            with self.subTest(asian_ai=title):
                alert = classify(candidate(title, source=source))
                self.assertIsNotNone(alert)
                self.assertEqual((alert.entity, alert.category), expected)

        # Untracked rival beating a tracked entity must NOT be misattributed to the rivaled entity.
        self.assertIsNone(classify(candidate("RandomStartup beats OpenAI on coding benchmarks", source="TechCrunch")))


class ScoreTests(unittest.TestCase):
    def setUp(self):
        self.alert = classify(candidate(
            "Nvidia reports quarterly earnings of $2 per share",
            summary="Data center revenue jumped 62% YoY on Blackwell demand.",
        ))
        self.scorer = ImportanceFilter(SimpleNamespace(
            llm_api_url="https://example.org/v1/chat/completions",
            llm_api_key="dummy", llm_model="fixture", http_timeout=3,
        ))

    @patch("filters.requests.post")
    def test_evaluate_json_scores_brief_and_context_prompt(self, post):
        reply = Mock(status_code=200)
        post.return_value = reply

        reply.json.return_value = {"choices": [{"message": {"content": (
            '{"score": 9, "brief": "Nvidia beats Q3 estimates. Data center revenue surged 62% on Blackwell demand."}'
        )}}]}
        keep, brief = self.scorer.evaluate(self.alert)
        self.assertTrue(keep)
        self.assertEqual(brief, "Nvidia beats Q3 estimates. Data center revenue surged 62% on Blackwell demand.")
        self.assertTrue(self.scorer.allows(self.alert))

        sent_user = post.call_args.kwargs["json"]["messages"][1]["content"]
        self.assertIn("Entity: Nvidia", sent_user)
        self.assertIn("Category: EARNINGS", sent_user)
        self.assertIn("Context: Data center revenue jumped 62% YoY on Blackwell demand.", sent_user)
        self.assertEqual(post.call_args.kwargs["timeout"], 3)
        self.assertFalse(post.call_args.kwargs["allow_redirects"])

        # Markdown fenced JSON at threshold 7 passes and truncates brief <= 280 chars
        long_brief = "Nvidia reports Q3 earnings. " + ("Blackwell demand exceeded expectations across cloud providers. " * 6)
        reply.json.return_value = {"choices": [{"message": {"content": (
            f'```json\n{{"score": 7, "brief": "{long_brief}"}}\n```'
        )}}]}
        keep, brief = self.scorer.evaluate(self.alert)
        self.assertTrue(keep)
        self.assertTrue(brief)
        self.assertLessEqual(len(brief), 280)

        # Score below threshold 7 discards
        reply.json.return_value = {"choices": [{"message": {"content": '{"score": 6, "brief": "Minor update."}'}}]}
        self.assertEqual(self.scorer.evaluate(self.alert), (False, ""))
        self.assertFalse(self.scorer.allows(self.alert))

        # Plain integer fallback stays supported
        for text, expected in (("10", (True, "")), (" 7\n", (True, "")), ("6", (False, ""))):
            with self.subTest(plain_score=text):
                reply.json.return_value = {"choices": [{"message": {"content": text}}]}
                self.assertEqual(self.scorer.evaluate(self.alert), expected)

    @patch("filters.requests.post")
    def test_evaluate_fails_open_on_invalid_payload_http_error_or_timeout(self, post):
        reply = Mock(status_code=200)
        post.return_value = reply
        for bad in ("8 out of 10", "99", '{"score": 0}', '{"score": true}', "not json"):
            with self.subTest(bad=bad):
                reply.json.return_value = {"choices": [{"message": {"content": bad}}]}
                with self.assertLogs("filters", level="WARNING"):
                    self.assertEqual(self.scorer.evaluate(self.alert), (True, ""))
                    self.assertTrue(self.scorer.allows(self.alert))

        post.return_value = Mock(status_code=503)
        with self.assertLogs("filters", level="WARNING"):
            self.assertEqual(self.scorer.evaluate(self.alert), (True, ""))

        post.side_effect = requests.Timeout
        with self.assertLogs("filters", level="WARNING"):
            self.assertEqual(self.scorer.evaluate(self.alert), (True, ""))
            self.assertTrue(self.scorer.allows(self.alert))

    @patch("filters.requests.post")
    def test_evaluate_v4_cohesive_heading_prompt_2000_char_context_and_legacy_compat(self, post):
        reply = Mock(status_code=200)
        post.return_value = reply

        # Alert.editorial defaults to False for backward compatibility.
        self.assertFalse(self.alert.editorial)

        # 1. Primary v4 JSON {"score", "heading"} returns ONE single cohesive heading (<=300c, no \n).
        reply.json.return_value = {"choices": [{"message": {"content": (
            '{"score": 9, '
            '"heading": "Nvidia-backed Riverlane, a UK quantum error-correction software startup, '
            'reached a $1.2 billion valuation to scale fault-tolerant quantum decoders."}'
        )}}]}
        keep, heading = self.scorer.evaluate(self.alert)
        self.assertTrue(keep)
        self.assertNotIn("\n", heading)
        self.assertLessEqual(len(heading), 300)
        self.assertIn("Riverlane, a UK quantum error-correction software startup", heading)

        # System prompt enforces single cohesive heading, inline entity gloss, forbidden styles, and jargon.
        sent_system = post.call_args.kwargs["json"]["messages"][0]["content"]
        self.assertIn("Plain-English News Editor", sent_system)
        for token in (
            "heading",
            "<=280",
            "NO line breaks",
            "(Re: ...)",
            "According to",
            "ckpt",
            "bps",
            "13F",
            "ACP",
            "xhigh",
            "SOTA",
            "CoWoS",
            "ARR",
            "capex",
            "<=5",
        ):
            self.assertIn(token, sent_system)

        # 2. Context forwards up to 2,000 chars of alert.summary (no longer truncated at 600 chars).
        deep_marker = "RIVERLANE_DEEP_CONTEXT_AT_CHAR_1750"
        long_summary = ("A" * 1700) + " " + deep_marker + " " + ("B" * 500)
        deep_alert = classify(candidate(
            "Nvidia-backed UK quantum startup Riverlane valued at $1.2 billion",
            summary=long_summary,
            source="Reuters",
        ))
        self.assertIsNotNone(deep_alert)
        reply.json.return_value = {"choices": [{"message": {"content": (
            '{"score": 8, "heading": "Nvidia-backed Riverlane, a UK quantum error-correction startup, hit a $1.2B valuation."}'
        )}}]}
        self.scorer.evaluate(deep_alert)
        sent_user = post.call_args.kwargs["json"]["messages"][1]["content"]
        self.assertIn(deep_marker, sent_user)
        context_line = next(line for line in sent_user.splitlines() if line.startswith("Context: "))
        self.assertEqual(len(context_line) - len("Context: "), 2000)

        # 3. Embedded newlines inside "heading" are collapsed into a single paragraph (<= 300c).
        reply.json.return_value = {"choices": [{"message": {"content": (
            '{"score": 8, "heading": "Anthropic is stealth-testing a stronger Claude Opus model.\\n'
            'The new test version doubles maximum reasoning effort ahead of launch."}'
        )}}]}
        keep, heading = self.scorer.evaluate(self.alert)
        self.assertTrue(keep)
        self.assertNotIn("\n", heading)
        self.assertEqual(
            heading,
            "Anthropic is stealth-testing a stronger Claude Opus model. "
            "The new test version doubles maximum reasoning effort ahead of launch.",
        )

        # 4. Legacy v3 JSON {"score", "headline", "detail"} still parses and collapses into single paragraph <= 300c.
        reply.json.return_value = {"choices": [{"message": {"content": (
            '{"score": 9, '
            '"headline": "Anthropic is stealth-testing a stronger Claude Opus model", '
            '"detail": "The new test version uses double the maximum reasoning budget, a step that usually precedes a public launch."}'
        )}}]}
        keep, legacy_heading = self.scorer.evaluate(self.alert)
        self.assertTrue(keep)
        self.assertNotIn("\n", legacy_heading)
        self.assertLessEqual(len(legacy_heading), 300)
        self.assertEqual(
            legacy_heading,
            "Anthropic is stealth-testing a stronger Claude Opus model. "
            "The new test version uses double the maximum reasoning budget, a step that usually precedes a public launch.",
        )

        # Overlong legacy headline + detail cleanly truncates to <= 300c without newlines.
        long_headline = "Nvidia reports record quarterly earnings " + ("driven by hyperscale AI demand " * 5)
        long_detail = "Data center revenue jumped sharply across every major cloud customer " + ("with Blackwell ramps accelerating worldwide " * 6)
        reply.json.return_value = {"choices": [{"message": {"content": (
            f'```json\n{{"score": 8, "headline": "{long_headline}", "detail": "{long_detail}"}}\n```'
        )}}]}
        keep, truncated = self.scorer.evaluate(self.alert)
        self.assertTrue(keep)
        self.assertNotIn("\n", truncated)
        self.assertLessEqual(len(truncated), 300)

        # Teaser / unpublished statement scored <= 5 is rejected.
        reply.json.return_value = {"choices": [{"message": {"content": (
            '{"score": 4, "heading": "Panel preparing statement that has not been published yet."}'
        )}}]}
        self.assertEqual(self.scorer.evaluate(self.alert), (False, ""))

        # Identical legacy headline and detail collapses without duplication.
        reply.json.return_value = {"choices": [{"message": {"content": (
            '{"score": 8, "headline": "Nvidia reports record earnings", "detail": "Nvidia reports record earnings."}'
        )}}]}
        self.assertEqual(self.scorer.evaluate(self.alert), (True, "Nvidia reports record earnings"))

    def test_product_chip_dedup_aws_quick_and_named_products(self):
        aws_news = classify(candidate(
            "AWS Quick’s new AI-native productivity tools transform how work gets done",
            url="https://www.aboutamazon.com/news/aws/aws-quick-productivity-tools",
            source="AWS News",
            entity="Amazon",
            verified=True,
        ))
        reuters = classify(candidate(
            "Amazon's AWS adds tools to Quick productivity software to take on Microsoft",
            url="https://www.reuters.com/technology/amazon-aws-quick-tools-2026/",
            source="Reuters",
        ))
        # Live CNBC headline omits "Quick" and "AWS" in title — must still collapse into chip:aws-quick!
        cnbc_no_quick_in_title = classify(candidate(
            "Amazon unveils AI-powered word processor, spreadsheet apps to challenge Microsoft",
            summary="Amazon announces alternatives to Microsoft's Word, Excel and PowerPoint for enterprise users.",
            url="https://www.cnbc.com/2026/11/30/amazon-word-processor-spreadsheet.html",
            source="CNBC",
        ))
        # Summary mentioning AWS Quick also collapses even when title only says AWS office apps.
        summary_quick = classify(candidate(
            "Amazon's AWS launches new cloud office tools for enterprise customers",
            summary="The rollout expands AWS Quick with alternatives to Microsoft Word, Excel and PowerPoint.",
            url="https://www.bloomberg.com/news/amazon-aws-office-tools-2026",
            source="Bloomberg",
        ))
        for alert in (aws_news, reuters, cnbc_no_quick_in_title, summary_quick):
            self.assertIsNotNone(alert)
            self.assertEqual((alert.entity, alert.category, alert.urgency), ("Amazon", "PRODUCT / CHIP", "HIGH"))

        aws_events = {k for k in aws_news.keys if k.startswith("event:")}
        reuters_events = {k for k in reuters.keys if k.startswith("event:")}
        cnbc_events = {k for k in cnbc_no_quick_in_title.keys if k.startswith("event:")}
        summary_events = {k for k in summary_quick.keys if k.startswith("event:")}
        self.assertTrue(aws_events)
        self.assertEqual(aws_events, reuters_events)
        self.assertEqual(aws_events, cnbc_events)
        self.assertEqual(aws_events, summary_events)

        # Distinct Amazon cloud product (Bedrock) gets a distinct event: key and does not collide with AWS Quick.
        bedrock = classify(candidate(
            "Amazon launches new Bedrock agent orchestration tools for enterprise cloud customers",
            url="https://www.reuters.com/technology/amazon-bedrock-agents-2026/",
            source="Reuters",
        ))
        self.assertIsNotNone(bedrock)
        self.assertEqual((bedrock.entity, bedrock.category), ("Amazon", "PRODUCT / CHIP"))
        bedrock_events = {k for k in bedrock.keys if k.startswith("event:")}
        self.assertTrue(bedrock_events)
        self.assertNotEqual(aws_events, bedrock_events)

        # Humanoid robot launches across two outlets share chip:humanoid-robot event: key.
        robot_a = classify(candidate(
            "Samsung Electronics gears up for debut of its first humanoid robot",
            url="https://www.reuters.com/tech/samsung-humanoid-1",
            source="Reuters",
        ))
        robot_b = classify(candidate(
            "Samsung unveils its first humanoid robot for factory automation",
            url="https://www.bloomberg.com/news/samsung-humanoid-2",
            source="Bloomberg",
        ))
        self.assertIsNotNone(robot_a)
        self.assertIsNotNone(robot_b)
        self.assertEqual(
            {k for k in robot_a.keys if k.startswith("event:")},
            {k for k in robot_b.keys if k.startswith("event:")},
        )
        self.assertTrue(any(k.startswith("event:") for k in robot_a.keys))


class CeoTestimonyAndCommercializationTests(unittest.TestCase):
    def test_ceo_name_mapping_and_congressional_testimony(self):
        verge_testimony = classify(candidate(
            "Jensen Huang scheduled to testify before Congress this week",
            source="The Verge",
        ))
        self.assertIsNotNone(verge_testimony)
        self.assertEqual((verge_testimony.entity, verge_testimony.category, verge_testimony.urgency), ("Nvidia", "REGULATORY", "CRITICAL"))
        self.assertIn("story:nvidia-huang-testimony", verge_testimony.keys)
        agreed = classify(candidate(
            "Jensen Huang has agreed to testify before the House Intelligence Committee",
            source="Bloomberg",
        ))
        self.assertIn("story:nvidia-huang-testimony", agreed.keys)
        filing = classify(candidate(
            "In new SEC filing, Nvidia faults its own bosses as Huang probe continues",
            source="TechCrunch",
        ))
        self.assertIsNotNone(filing)
        self.assertNotIn("story:nvidia-huang-testimony", filing.keys)
        self.assertIsNone(classify(candidate(
            "New open-source Linux Nvidia GPU driver unlocks hidden performance and features",
            source="Tom's Hardware",
        )))
        named_driver = classify(candidate(
            "Nvidia open-sources Linux GPU driver 580.76",
            source="Tom's Hardware",
        ))
        self.assertIsNotNone(named_driver)

        cases = [
            ("Sam Altman summoned to testify before Senate over AI safety", "OpenAI", "REGULATORY", "CRITICAL"),
            ("Senate grills Dario Amodei over frontier AI safeguards", "Anthropic", "REGULATORY", "CRITICAL"),
            ("Dario Amodei summoned by Parliament over AI deployment", "Anthropic", "REGULATORY", "CRITICAL"),
            ("Lisa Su unveils Instinct MI450 accelerator for cloud clusters", "AMD", "PRODUCT / CHIP", "HIGH"),
            ("Andy Jassy commits $25 billion to AI infrastructure expansion", "Amazon", "MAJOR NEWS", "HIGH"),
            ("Sundar Pichai unveils Gemini 3.5 Pro model", "Alphabet / Google", "AI RELEASE", "HIGH"),
            ("Demis Hassabis introduces Gemini 3.5 Flash for developers", "Alphabet / Google", "AI RELEASE", "HIGH"),
            ("Satya Nadella unveils Maia 2 AI chip for Azure clusters", "Microsoft", "PRODUCT / CHIP", "HIGH"),
            ("Mark Zuckerberg announces Llama 5 open-weights model", "Meta", "AI RELEASE", "HIGH"),
            ("Greg Brockman launches GPT-5.6 for developers", "OpenAI", "AI RELEASE", "HIGH"),
            ("Lip-Bu Tan begins 18A mass production for foundry customers", "Intel", "PRODUCT / CHIP", "HIGH"),
            ("Sanjay Mehrotra announces HBM4 mass production ramp", "Micron", "PRODUCT / CHIP", "HIGH"),
            ("Liang Wenfeng releases DeepSeek-V4 open-weights model", "DeepSeek", "AI RELEASE", "HIGH"),
            ("Eddie Wu launches Qwen4 flagship model", "Alibaba", "AI RELEASE", "HIGH"),
            ("Joe Tsai commits $10 billion to cloud data centers", "Alibaba", "MAJOR NEWS", "HIGH"),
            ("Yang Zhilin releases Kimi K3 reasoning model", "Moonshot AI", "AI RELEASE", "HIGH"),
        ]
        for headline, expected_entity, expected_category, expected_urgency in cases:
            with self.subTest(headline=headline):
                alert = classify(candidate(headline, source="Reuters"))
                self.assertIsNotNone(alert)
                self.assertEqual((alert.entity, alert.category, alert.urgency), (expected_entity, expected_category, expected_urgency))

        # Ambiguous first-name-only / non-testimony chatter stays blocked.
        self.assertIsNone(classify(candidate("Jensen scheduled to speak at tech conference this week", source="The Verge")))
        self.assertIsNone(classify(candidate("Opinion: Why Jensen Huang should testify before Congress", source="The Verge")))
        self.assertIsNone(classify(candidate(
            "As the Nvidia CEO spends his week testifying before Congress, more information has emerged "
            "about his and Nvidia’s alleged entanglements."
        )))

    def test_external_ai_chip_commercialization_moves(self):
        amazon = classify(candidate(
            "Amazon prepares to sell Trainium AI chips externally to compete with Nvidia",
            source="Reuters",
        ))
        self.assertIsNotNone(amazon)
        self.assertEqual((amazon.entity, amazon.category, amazon.urgency), ("Amazon", "PRODUCT / CHIP", "HIGH"))
        self.assertTrue(any(key.startswith("event:") for key in amazon.keys))

        others = [
            ("Amazon begins to sell Trainium2 chips to external customers", "Amazon"),
            ("Google plans to sell TPU chips to outside customers", "Alphabet / Google"),
            ("Amazon to sell Trainium AI chips to third-party customers", "Amazon"),
        ]
        for headline, expected_entity in others:
            with self.subTest(headline=headline):
                alert = classify(candidate(headline, source="Bloomberg"))
                self.assertIsNotNone(alert)
                self.assertEqual((alert.entity, alert.category, alert.urgency), (expected_entity, "PRODUCT / CHIP", "HIGH"))

        # Opinion pieces, questions, speculative phrasing, and non-chip sales stay blocked.
        blocked = [
            "Opinion: Amazon prepares to sell Trainium AI chips externally",
            "Could Amazon sell Trainium AI chips externally?",
            "Amazon should sell Trainium AI chips externally to compete with Nvidia",
            "Analysts say Amazon needs to sell Trainium chips externally",
            "Amazon prepares to sell books externally to compete with rivals",
        ]
        for headline in blocked:
            with self.subTest(blocked=headline):
                self.assertIsNone(classify(candidate(headline, source="Reuters")))

    def test_memory_benchmarks_keep_series_period_and_forecast_distinct(self):
        # Public TrendForce module spot row from 2026-11-23: DDR5 RDIMM 32GB average 1,645.00, -11.80%.
        primary = (
            "DDR5 RDIMM 32GB 4800/5600 module spot average fell 11.80% to 1,645.00 "
            "on 2026-11-23, TrendForce reports."
        )
        follow = (
            "DDR5 32GB RDIMM spot prices fell 11.8% for the week ending 2026-11-23, TrendForce reports."
        )
        first = classify(candidate(primary, url="https://www.trendforce.com/price/dram/dram_spot?item=ddr5", source="TrendForce", verified=True))
        second = classify(candidate(follow, url="https://www.reuters.com/technology/ddr5-rdimm"))
        self.assertEqual(first.entity, "Memory Prices")
        self.assertEqual(first.category, "MEMORY PRICE")
        self.assertNotIn("Micron", first.title)
        self.assertNotIn("Samsung", first.title)
        self.assertEqual(
            [key for key in first.keys if key.startswith("event:")],
            [key for key in second.keys if key.startswith("event:")],
        )
        ddr4 = classify(candidate(
            "DDR4 16Gb chip spot average fell 8% to 73.50 on 2026-11-23, TrendForce reports.",
            source="TrendForce", verified=True,
        ))
        later = classify(candidate(
            "DDR5 RDIMM 32GB module spot average fell 11.8% on 2026-12-07, TrendForce reports.",
            source="TrendForce", verified=True,
        ))
        forecast = classify(candidate(
            "TrendForce forecasts DDR5 contract prices will rise 13-18% quarter over quarter in 1Q27."
        ))
        self.assertIn("13-18%", forecast.title)
        self.assertIn("TrendForce", forecast.title)
        self.assertIn("1Q27", forecast.title)
        identities = [
            [key for key in alert.keys if key.startswith("event:")][0]
            for alert in (first, ddr4, later, forecast)
        ]
        self.assertEqual(len(set(identities)), 4)
        for title in (
            "DDR4 16Gb chip spot average fell 0.23% to 58.167 on 2026-12-04, TrendForce reports.",
            "DDR5 32GB module spot average held unchanged on 2026-12-04, TrendForce reports.",
            "DDR5 spot prices are estimated 8% higher for the week ending 2026-12-04.",
            "Retailer coupon takes 20% off DDR5 32GB modules on 2026-12-04.",
            "Global Top Five NAND Flash Suppliers’ Combined Revenue Rose by 25.2% QoQ in 3Q26, Says TrendForce",
        ):
            with self.subTest(suppressed=title):
                self.assertIsNone(classify(candidate(title, source="TrendForce", verified=True)))
        self.assertIsNone(classify(candidate(primary), allowed_entities={"Nvidia"}))



class EditorJunkPrefilterTests(unittest.TestCase):
    """Obvious non-news is dropped before the news editor's language model sees it."""

    @staticmethod
    def reason(title, source="Reuters", kind="news"):
        from filters import editor_junk_reason
        return editor_junk_reason(Candidate(title=title, url="https://example.com/a", source=source, kind=kind))

    def test_reported_moves_with_hard_numbers_pass(self):
        for title in (
            "Nvidia shares slide 8% ahead of earnings as China ban bites",
            "Why Nvidia is cutting its forecast: China export ban costs $5.5 billion",
            "Live: Fed raises rates by 75 basis points",
        ):
            with self.subTest(title=title):
                self.assertFalse(self.reason(title))

    def test_market_moving_headlines_pass(self):
        for title in (
            "Fed cuts rates by 25 basis points, signals fewer cuts in 2027",
            "Micron beats estimates, forecasts record revenue on AI memory demand",
            "Amazon to invest $50 billion in AI infrastructure for US government",
            "SanDisk shares jump 15% after raising quarterly guidance",
            "US CPI rises 0.3% in November; core inflation at 3.0%",
            "RBI cuts repo rate by 25 bps to 5.25%",
            "Marksans Pharma gets USFDA approval for generic ibuprofen tablets",
            "Marksans Pharma Q2 results: net profit rises 12% to Rs 98 crore",
            "Nvidia to buy Groq assets for $20 billion",
            "Samsung raises DRAM contract prices by up to 60% - Reuters",
            "SEC charges former FTX executives with fraud",
            "Moody's downgrades US credit rating to Aa1",
            "OpenAI launches GPT-6 with 2 million token context window",
            "Broadcom stock falls 11% despite earnings beat",
            "US imposes new export controls on HBM chips to China",
            "Exclusive: Anthropic in talks to raise $10 billion at $350 billion valuation",
            "Live-streaming startup raises $2 billion",
            "Oil falls to lowest price since 2021 as OPEC+ boosts output",
            "Micron posts better-than-expected results, stock jumps 10%",
            "Treasury boosts coupon auction sizes for first time since 2024",
            "Amazon Web Services outage disrupts thousands of sites",
        ):
            self.assertEqual(self.reason(title), "", title)

    def test_real_news_using_rating_or_tip_words_passes(self):
        for title in (
            "Samsung maintains plan to buy back $7 billion of shares - Reuters",
            "Intel reiterates plan to reduce workforce by 15,000",
            "Bank of Japan maintains policy, signals intent to hold rates",
            "Apple brings AirDrop to Android phones via Pixel 10 - The Verge",
            "Nvidia shares set to add $300 billion in market value after earnings",
            "Musk sells Tesla shares to buy Twitter stake",
            "OpenAI launches Sora 2 text-to-video",
            "Bitcoin trades 30% off its record high as ETF outflows mount",
        ):
            self.assertEqual(self.reason(title), "", title)

    def test_low_quality_publisher_domains_are_rejected(self):
        for source in ("fool.com", "www.fool.com", "www.benzinga.com", "Fool.co.uk"):
            self.assertEqual(self.reason("Nvidia unveils new Rubin AI chip platform", source=source), "low-quality publisher", source)
        self.assertEqual(self.reason("Nvidia unveils new Rubin AI chip platform", source="www.reuters.com"), "")

    def test_rating_tips_and_deals_still_rejected(self):
        for title, why in (
            ("Morgan Stanley upgrades Nvidia to overweight - Reuters", "analyst chatter"),
            ("Nvidia upgraded to Buy at Jefferies", "analyst chatter"),
            ("Goldman downgrades Intel to sell from neutral", "analyst chatter"),
            ("Citi upgrades Micron to buy ahead of earnings", "analyst chatter"),
            ("Best stocks to watch this week", "stock-picking"),
            ("Get 20% off the iPhone 17 case", "promotion"),
            ("New memecoin airdrop promises huge returns", "crypto shilling"),
            ("Nvidia beats estimates - Analysis", "opinion or format piece"),
        ):
            self.assertEqual(self.reason(title), why, title)

    def test_obvious_junk_is_rejected(self):
        for title in (
            "Is Micron Stock a Buy Now?",
            "3 AI Stocks to Buy Before They Soar in 2027",
            "Why Micron Stock Soared Today",
            "Micron Earnings Preview: What to Expect",
            "Stock futures rise ahead of Fed decision",
            "Goldman Sachs raises Nvidia price target to $250",
            "Wedbush upgrades SanDisk to Outperform",
            "Opinion: The AI bubble is about to burst",
            "ANALYSIS-Memory chip shortage may last until 2028",
            "Why the Fed's rate cut matters for your mortgage",
            "Top 10 AI tools you should try this week",
            "Best Black Friday deals on MacBooks",
            "Bitcoin price prediction: BTC could explode to $200K",
            "This new meme coin presale could be the next Shiba Inu",
            "Jensen Huang's net worth tops $150 billion",
            "Stocks making the biggest moves midday: Oracle, Adobe, Micron",
            "Stock market today: Dow, S&P 500, Nasdaq slip as investors weigh jobs data",
            "Live updates: Fed decision day",
            "Nvidia vs AMD: Which Is the Better AI Stock?",
            "Here's why Amazon shares are rising",
            "Weekly roundup: AI news you missed",
            "Hands-on with the Pixel 11 Pro",
            "Here's what the Fed decision means for your money",
            "Dividend stocks to buy and hold forever",
            "The AI trade is crowded - Opinion",
        ):
            self.assertNotEqual(self.reason(title), "", title)

    def test_low_quality_publishers_are_rejected_by_source_or_title_suffix(self):
        self.assertEqual(self.reason("Amazon stock rises after AWS deal", source="The Motley Fool"),
                         "low-quality publisher")
        self.assertEqual(self.reason("Amazon (AMZN) stock rises after AWS deal - Zacks", source="Google News"),
                         "low-quality publisher")

    def test_filings_and_social_posts_are_judged_by_the_editor(self):
        self.assertEqual(self.reason("Micron files Form 8-K", source="SEC EDGAR", kind="filing"), "")
        # A lab's own post may end with a question; that alone is no reason to drop it.
        self.assertEqual(self.reason("GPT-6 is here. What will you build?", source="X @OpenAI", kind="social"), "")

    def test_us_senate_personnel_votes_rejected_but_chip_legislation_kept(self):
        self.assertEqual(
            self.reason("US Senate rejects Donald Trump's nominee to lead the FTC as Republicans join Democrats"),
            "us domestic personnel",
        )
        self.assertEqual(
            self.reason("US Senate confirms new CFPB Director, SEC commissioners, and CFTC members"),
            "us domestic personnel",
        )
        self.assertEqual(
            self.reason("US Senate passes chip export control package consolidating AI Overwatch and Chip Security Acts"),
            "",
        )


if __name__ == "__main__":
    unittest.main()
