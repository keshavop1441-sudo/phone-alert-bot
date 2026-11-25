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
        self.assertIsNone(classify(candidate("We updated our free tier quotas.", kind="social", account="@AnthropicAI", verified=True)))
        trump_fields = dict(kind="social", account="realDonaldTrump", verified=True)
        self.assertEqual(classify(candidate("New semiconductor tariffs go into effect.", **trump_fields)).category, "TRUMP POST")
        self.assertIsNone(classify(candidate("Great visit with the team today.", **trump_fields)))
        self.assertIsNone(classify(candidate("AI is changing markets.", kind="social", account="POTUS", verified=True)))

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
            "NVIDIA Tumbles 9% as Jensen Huang Rally Fades and Michael Burry Eyes a Fresh Short Near $200": ("Michael Burry", "MICHAEL BURRY", "CRITICAL"),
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
            "Seth Meyers responds to Trump's AI meme of Jensen Huang",
            "Jim Cramer vs. Robert Kiyosaki: Whose 5 picks made more money in 2026?",
            "Jim Cramer picks Best Buy, Abercrombie after retail earnings rally",
            "Bitcoin Price Falls Below $60,000 Again – Will US Inflation Data Trigger Another Sell-off?",
        ):
            with self.subTest(noise_title=noise_title):
                self.assertIsNone(classify(candidate(noise_title)))
        trump_a = classify(candidate("Donald Trump announces 25% tariffs on imported semiconductors"))
        trump_b = classify(candidate("President Trump imposes new tariffs on foreign chipmakers"))
        self.assertIsNotNone(trump_a)
        self.assertIsNotNone(trump_b)
        self.assertTrue(any(k.startswith("event:") for k in set(trump_a.keys) & set(trump_b.keys)))
        burry_a = classify(candidate("Michael Burry reveals new short bets against Nvidia"))
        burry_b = classify(candidate("Scion Asset Management warns of AI bubble as Michael Burry shorts chip stocks"))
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
