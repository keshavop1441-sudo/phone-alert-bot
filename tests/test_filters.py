import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from filters import ImportanceFilter, classify
from models import Candidate


def candidate(title, *, url="https://example.org/news/1", kind="news", **fields):
    return Candidate(title, url, "Fixture feed", kind, **fields)


class RuleTests(unittest.TestCase):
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

    def test_social_ai_dev_team_releases_pricing_outages_research_and_noise(self):
        positive = [
            ("We just shipped Claude Code MCP support and new tool use features.", dict(account="@bcherny"), ("Anthropic", "AI RELEASE")),
            ("Today we're releasing Inkling 2 Mini with fine-tuning and FP8 support in Tinker.", dict(account="@miramurati"), ("Thinking Machines Lab", "AI RELEASE")),
            ("Announcing Codex CLI updates with sandbox execution.", dict(account="@thsottiaux"), ("OpenAI", "AI RELEASE")),
            ("Antigravity IDE is now available in Google AI Studio.", dict(account="@_mohansolo"), ("Alphabet / Google", "AI RELEASE")),
            ("We are increasing API token pricing for high-context batch jobs.", dict(account="@OpenAIDevs"), ("OpenAI", "AI PRICING")),
            ("Rate limits and free tier quotas have been doubled for DeepSeek API.", dict(account="@deepseek_ai"), ("DeepSeek", "AI ACCESS")),
            ("Investigating elevated error rates and partial outage on the Claude API.", dict(entity="Anthropic"), ("Anthropic", "AI OUTAGE")),
            ("Publishing our new technical report with SOTA SWE-bench results.", dict(account="@thinkymachines"), ("Thinking Machines Lab", "AI RESEARCH")),
            ("Excited to share I am joining OpenAI as Head of Core Product.", dict(account="@_catwu"), ("OpenAI", "GOVERNANCE")),
            ("Open-sourcing quantized MLX and ONNX weights for Qwen4.", dict(account="@alibaba_qwen"), ("Alibaba", "AI RELEASE")),
        ]
        for text, kwargs, expected in positive:
            with self.subTest(text=text):
                alert = classify(candidate(text, kind="social", verified=True, **kwargs))
                self.assertIsNotNone(alert)
                self.assertEqual((alert.entity, alert.category), expected)
                self.assertFalse(any(k.startswith("event:") for k in alert.keys))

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

    def test_allowed_entities_scopes_classification(self):
        allowed = frozenset({"Nvidia", "Amazon", "Zhipu AI", "Samsung"})
        self.assertIsNotNone(classify(candidate("Amazon reports third quarter 2026 results"), allowed_entities=allowed))
        self.assertIsNone(classify(candidate("TSMC reports third quarter 2026 results"), allowed_entities=allowed))
        self.assertIsNone(classify(candidate("Broadcom approves share buyback"), allowed_entities=allowed))
        self.assertIsNone(classify(candidate("xAI launches Grok 6"), allowed_entities=allowed))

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


class ScoreTests(unittest.TestCase):
    def setUp(self):
        self.alert = classify(candidate("Nvidia reports quarterly earnings of $2 per share"))
        self.scorer = ImportanceFilter(SimpleNamespace(
            llm_api_url="https://example.org/v1/chat/completions",
            llm_api_key="dummy", llm_model="fixture", http_timeout=3,
        ))

    @patch("filters.requests.post")
    def test_scores_and_invalid_responses(self, post):
        reply = Mock(status_code=200)
        post.return_value = reply
        for text, expected in (("10", True), (" 8\n", True), ("7", False), ("8 out of 10", False), ("99", False)):
            with self.subTest(text=text):
                reply.json.return_value = {"choices": [{"message": {"content": text}}]}
                self.assertEqual(self.scorer.allows(self.alert), expected)
        self.assertEqual(post.call_args.kwargs["timeout"], 3)
        self.assertFalse(post.call_args.kwargs["allow_redirects"])

    @patch("filters.requests.post", side_effect=requests.Timeout)
    def test_endpoint_failure_discards_unscored_alert(self, post):
        with self.assertLogs("filters", level="WARNING"):
            self.assertFalse(self.scorer.allows(self.alert))


if __name__ == "__main__":
    unittest.main()
