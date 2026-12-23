"""Sources, backup models and the X read log added on 23 December 2026. No test here uses the network."""

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import requests

import editor
import sources
from config import X_TIMELINES, Settings
from models import Candidate
from state import AlertState

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)


def stamp(hours):
    return int((NOW - timedelta(hours=hours)).timestamp())


def reply(payload):
    return Mock(json=Mock(return_value=payload), content=json.dumps(payload).encode(), url="", headers={})


class AdapterTests(unittest.TestCase):
    def test_openrouter_lists_only_new_models_from_followed_labs(self):
        def model(slug, hours, **more):
            return {"id": slug, "name": more.pop("name", slug), "created": stamp(hours), **more}
        rows = [
            model("openai/gpt-6.2-cyber", 3, name="OpenAI: GPT-6.2 Cyber", context_length=1050000,
                  pricing={"prompt": "0.00004", "completion": "0.0002"}, description="For security research."),
            model("openai/gpt-6.2-cyber:batch", 3), model("~google/gemini-latest", 3), model("smalllab/tiny", 3),
            model("openai/gpt-5", 900), {"id": "openai/broken", "created": "soon"}, "junk",
        ]
        with patch.object(sources, "_get", return_value=reply({"data": rows})):
            item, = sources.fetch_openrouter_models(NOW)
        self.assertEqual((item.title, item.entity), ("OpenAI GPT-6.2 Cyber is now available on OpenRouter", "OpenAI"))
        self.assertIn("1,050,000-token context", item.summary)
        self.assertIn("$40 per million input tokens and $200 per million output tokens", item.summary)
        with patch.object(sources, "_get", return_value=reply({"error": "x"})), self.assertRaises(ValueError):
            sources.fetch_openrouter_models(NOW)

    def test_aws_reports_only_serious_new_incidents_in_either_encoding(self):
        def event(status, hours, **more):
            return {"date": str(stamp(hours)), "arn": f"arn{status}{hours}", "status": status, "region_name": "N. Virginia",
                    "service_name": "Amazon EC2", "summary": "Increased error rates",
                    "event_log": [{"message": "We are investigating.", "timestamp": 1}, {"message": "Power was lost.", "timestamp": 2}], **more}
        rows = [event("3", 2), event("1", 2), event("0", 2), event("3", 5000), {"status": "3"}]
        for encoding in ("utf-16", "utf-8"):
            with patch.object(sources, "_get", return_value=Mock(content=json.dumps(rows).encode(encoding))):
                item, = sources.fetch_aws_events(NOW)
            self.assertEqual(item.title, "AWS outage: Increased error rates for Amazon EC2 in N. Virginia")
            self.assertEqual((item.entity, item.summary), ("Amazon", "Power was lost."))

    def test_status_rss_skips_resolved_and_minor_and_merges_products(self):
        def entry(title, note, hours=1):
            at = (NOW - timedelta(hours=hours)).strftime("%a, %d %b %Y %H:%M:%S GMT")
            return f"<item><title>{title}</title><link>https://status.x.ai/i</link><pubDate>{at}</pubDate><description>{note}</description></item>"
        body = "<rss version='2.0'><channel>" + "".join([
            entry("[Grok API] Grok is down", "Status: INVESTIGATING Severity: outage"),
            entry("[Grok iOS] Grok is down", "Status: INVESTIGATING Severity: outage"),
            entry("[Grok] Slow replies", "Status: RESOLVED Severity: disruption"),
            entry("[Grok] Small thing", "Status: INVESTIGATING Severity: info"),
            entry("[Grok] Old outage", "Status: INVESTIGATING Severity: outage", 60),
        ]) + "</channel></rss>"
        with patch.object(sources, "_get_conditional", return_value=Mock(content=body.encode(), headers={}, text=body, url="")):
            item, = sources.fetch_status_rss(NOW, name="xAI Status", url="https://status.x.ai/feed.xml", entity="xAI", timeout=5)
        self.assertEqual(item.title, "xAI outage: Grok is down")

    def test_status_page_incidents_say_what_is_wrong(self):
        incident = {"id": "abc", "name": "Actions is down", "impact": "critical", "status": "investigating",
                    "created_at": "2026-12-23T11:00:00Z", "incident_updates": [{"body": "Jobs are not starting."}, {"body": "Old"}]}
        with patch.object(sources, "_get", return_value=reply({"incidents": [incident]})):
            item, = sources.fetch_major_incidents(NOW, name="GitHub Status", url="https://www.githubstatus.com/x", entity="", timeout=5)
        self.assertEqual(item.summary, "critical - Jobs are not starting.")
        self.assertEqual(item.title, "GitHub outage: Actions is down")

    def test_incidents_without_their_own_link_still_have_different_keys(self):
        def event(arn):
            return {"date": str(int((NOW - timedelta(hours=1)).timestamp())), "status": "3", "arn": arn, "service_name": "EC2",
                    "region_name": "Ohio", "summary": "Increased errors", "event_log": []}
        with patch.object(sources, "_get", return_value=Mock(content=json.dumps([event("arn:1"), event("arn:2")]).encode())):
            one, two = sources.fetch_aws_events(NOW)
        self.assertFalse(set(editor.candidate_keys(one)) & set(editor.candidate_keys(two)))

    def test_export_rules_come_from_the_federal_register(self):
        rows = [
            {"type": "Rule", "title": "Additions to the Entity List", "publication_date": "2026-12-22", "abstract": "Adds 12 firms.",
             "html_url": "https://www.federalregister.gov/d/1", "document_number": "1"},
            {"type": "Notice", "title": "Meeting", "publication_date": "2026-12-22", "html_url": "https://www.federalregister.gov/d/2"},
            {"type": "Rule", "title": "Tomorrow", "publication_date": "2026-12-24", "html_url": "https://www.federalregister.gov/d/3"},
        ]
        with patch.object(sources, "_get", return_value=reply({"results": rows})):
            item, = sources.fetch_bis_rules(NOW)
        self.assertIn("Additions to the Entity List", item.title)
        self.assertEqual(item.summary, "Adds 12 firms.")

    def test_all_are_wired_in_and_follow_the_watchlist(self):
        names = [name for name, _fetch in sources.get_sources(Settings())]
        self.assertEqual(len(names), len(set(names)))
        for name in ("OpenRouter models", "AWS Status", "Azure Status", "xAI Status", "GitHub Status", "Cloudflare Status",
                     "BIS export rules", "Mistral News", "Axios", "Semafor", "The Information", "DigiTimes"):
            self.assertIn(name, names)
        few = [name for name, _fetch in sources.get_sources(Settings(enabled_entities=("Nvidia",)))]
        self.assertNotIn("AWS Status", few)
        self.assertNotIn("BIS export rules", few)


class HuggingFaceTests(unittest.TestCase):
    """Z.ai opened GLM-5.4 on 23 December in a repository created on 1 December, and the bot missed it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = AlertState(Path(self.tmp.name) / "s.sqlite3")

    def tearDown(self):
        self.cache.db.close()
        self.tmp.cleanup()

    def read(self, now, *models, cache=True):
        rows = [{"id": f"zai-org/{name}", "createdAt": created, "lastModified": changed, "tags": ["safetensors"]}
                for name, created, changed in models]
        with patch.object(sources, "_get_conditional", return_value=reply(rows)):
            return sources.fetch_hugging_face(now, org="zai-org", entity="Zhipu AI", timeout=5,
                                              http_cache=self.cache if cache else None)

    OLD = ("GLM-5.3", "2026-08-25T06:42:50Z", "2026-12-23T10:00:00Z")  # its page was edited today
    LATE = ("GLM-5.4", "2026-12-01T12:44:53Z", "2026-12-23T11:21:22Z")

    def test_a_repository_opened_late_counts_from_the_day_it_opened(self):
        first, = self.read(NOW - timedelta(hours=2), self.OLD)
        self.assertEqual(first.published_at.month, 8)
        for hours in (0, 1):  # held back by the hourly cap once, it must keep its date
            late, old = self.read(NOW + timedelta(hours=hours), self.LATE, self.OLD)
            self.assertEqual(late.title, "Zhipu AI opens the weights of GLM-5.4 on Hugging Face")
            self.assertEqual((late.published_at.day, late.published_at.hour), (23, 11))
            self.assertIn("made public on 23 December", late.summary)
            self.assertEqual(old.published_at.month, 8)

    def test_nothing_is_called_new_without_an_earlier_list(self):
        for cache in (True, False):
            self.assertEqual([item.published_at.day for item in self.read(NOW, self.LATE, cache=cache)], [1])
        broken = Mock()
        broken.get_feed_cache_entry.side_effect = broken.set_feed_cache.side_effect = OSError("locked")
        self.cache, real = broken, self.cache
        self.assertEqual(len(self.read(NOW, self.LATE)), 1)
        self.cache = real


class XReadLogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = AlertState(Path(self.tmp.name) / "s.sqlite3")

    def tearDown(self):
        self.cache.db.close()
        self.tmp.cleanup()

    def read(self, now, broken=(), cache=True):
        asked = []

        def get(url, _timeout, **_more):
            if "/profile/" not in url:
                raise requests.ConnectionError("down")
            handle = url.split("/profile/")[1].split("/")[0]
            asked.append(handle)
            if handle in broken:
                raise requests.ConnectionError("down")
            return Mock(json=Mock(return_value={"results": [{"id": "1", "author": {"screen_name": handle}}]}))
        clock = [0.0]
        with patch.object(sources, "_get", side_effect=get), patch.object(sources, "X_TIMELINE_WORKERS", 1), \
                patch.object(sources.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(sources.time, "sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)):
            sources.fetch_x_timelines(now, accounts=("OpenAI", "sama", "karpathy"), timeout=5,
                                      http_cache=self.cache if cache else None)
        return asked

    def test_the_account_that_waited_longest_is_read_first_and_retried_every_round(self):
        analyst = next(h for h, (_e, role, _l) in X_TIMELINES.items() if h == "karpathy")
        self.assertEqual(self.read(NOW)[0], "OpenAI")
        first = self.read(NOW + timedelta(hours=1), broken=(analyst,))
        self.assertEqual(first.count(analyst), 2)  # low rank and read an hour ago: two tries are enough
        later = self.read(NOW + timedelta(hours=4), broken=())
        self.assertEqual(later[0], "OpenAI" if later[0] == "OpenAI" else analyst)
        self.read(NOW + timedelta(hours=5), broken=(analyst,))
        overdue = self.read(NOW + timedelta(hours=8), broken=(analyst,))
        self.assertGreater(overdue.count(analyst), 2)

    def test_an_account_never_read_also_becomes_overdue(self):
        self.read(NOW, broken=("karpathy",))
        self.assertGreater(self.read(NOW + timedelta(hours=3), broken=("karpathy",)).count("karpathy"), 2)

    def test_a_slow_api_leaves_the_embed_fallback_time_for_a_read(self):
        self.assertGreater(sources.X_EMBED_RESERVE_SECONDS, 10)  # one API read may take ten seconds

    def test_a_missing_or_damaged_log_changes_nothing(self):
        self.assertEqual(len(self.read(NOW, cache=False)), 3)
        self.cache.set_feed_cache(sources._X_READ_LOG, "log", "", NOW, body="{not json")
        self.assertEqual(len(self.read(NOW)), 3)
        broken = Mock()
        broken.get_feed_cache_entry.side_effect = OSError("locked")
        broken.set_feed_cache.side_effect = OSError("locked")
        self.assertEqual(sources._x_read_log(broken), {})
        sources._save_x_read_log(broken, {}, NOW)


class BackupModelTests(unittest.TestCase):
    KEYS = {"LLM_API_KEY": "k", "OPENROUTER_API_KEY": "test-or", "CLOUDFLARE_AI_TOKEN": "test-cf", "CLOUDFLARE_ACCOUNT_ID": "a" * 32}

    def config(self, **env):
        with patch.dict(os.environ, env, clear=True):
            return editor.EditorConfig.from_env()

    def test_off_until_a_key_exists_and_never_shown(self):
        self.assertEqual(self.config(LLM_API_KEY="k").backups, ())
        self.assertEqual(self.config(LLM_API_KEY="k", CLOUDFLARE_AI_TOKEN="t", CLOUDFLARE_ACCOUNT_ID="../x").backups, ())
        config = self.config(**self.KEYS)
        self.assertEqual([b.name for b in config.backups], ["OpenRouter", "Cloudflare"])
        self.assertNotIn("test-or", repr(config))
        self.assertNotIn("test-cf", repr(config))

    def test_a_paid_openrouter_model_is_never_used(self):
        config = self.config(OPENROUTER_API_KEY="x", OPENROUTER_MODELS="openai/gpt-6.3, z-ai/glm-5.3:free")
        self.assertEqual(config.backups[0].models, ("z-ai/glm-5.3:free",))
        self.assertEqual(self.config(OPENROUTER_API_KEY="x", OPENROUTER_MODELS="openai/gpt-6.3").backups, ())

    def ask(self, gemini, backup):
        asked, failed = [], []

        def call_gemini(_config, model, _system, _user):
            asked.append(model)
            return gemini(model)

        def call_other(config, model, _system, _user):
            asked.append(model)
            self.assertNotEqual(config.token, "k")  # Google's key must not reach another company
            return backup(model)
        with patch.object(editor, "_listed_models", return_value=["gemini-4-hydrogen", "gemini-3.6-flash-lite"]), \
                patch.object(editor, "_call_gemini", side_effect=call_gemini), patch.object(editor.time, "sleep"), \
                patch.object(editor, "_call_openai_compatible", side_effect=call_other):
            try:
                answer = editor.ask_model(self.config(**self.KEYS), "s", "u", on_failure=failed.append)
            except editor.ModelUnavailable as error:
                answer = error
        return answer, asked, failed

    def test_backups_come_after_full_gemini_and_before_the_small_model(self):
        good = (200, '{"picks": []}')
        answer, asked, _ = self.ask(lambda _m: good, lambda _m: good)
        self.assertEqual((answer[0], asked), ("gemini-4-hydrogen", ["gemini-4-hydrogen"]))
        answer, asked, failed = self.ask(lambda _m: (429, ""), lambda m: good if m.startswith("@cf") else (404, ""))
        self.assertEqual(answer[0], "Cloudflare:@cf/openai/gpt-oss-120b")
        self.assertNotIn("gemini-3.6-flash-lite", asked)
        self.assertIn("OpenRouter:z-ai/glm-5.3:free", failed)
        answer, asked, _ = self.ask(lambda m: good if "lite" in m else (429, ""), lambda _m: (500, ""))
        self.assertEqual(answer[0], "gemini-3.6-flash-lite")
        answer, _asked, _ = self.ask(lambda _m: (429, ""), lambda _m: (500, ""))
        self.assertIsInstance(answer, editor.ModelUnavailable)


    def test_blank_bytes_do_not_keep_a_slow_answer_alive(self):
        """OpenRouter sends them while it waits, and a plain timeout then never ends the call."""
        clock = [0.0]

        def drip(_size):
            while True:
                clock[0] += 5
                yield b" "
        response = MagicMock(status_code=200)
        response.__enter__.return_value = response
        response.iter_content.side_effect = drip
        with patch.object(editor.requests, "post", return_value=response), \
                patch.object(editor.time, "monotonic", side_effect=lambda: clock[0]):
            with self.assertRaises(requests.Timeout):
                editor._post_within("https://openrouter.ai/x", {}, {}, 30)
        self.assertLessEqual(clock[0], 40)

    def test_long_reasoning_is_switched_off_on_openrouter_only(self):
        answer = (200, b'{"choices": [{"message": {"content": "{}"}}]}')
        for backup in self.config(**self.KEYS).backups:
            with patch.object(editor, "_post_within", return_value=answer) as post:
                editor._call_openai_compatible(
                    editor.EditorConfig(token=backup.token, api_url=backup.api_url), "m", "s", "u")
            self.assertEqual(post.call_args.args[2].get("reasoning"), {"enabled": False} if backup.name == "OpenRouter" else None)

    def test_slow_backups_leave_the_small_model_its_time(self):
        clock, small = [0.0], []

        def slow(config, model, _system, _user):
            if "lite" in model:
                small.append(config.timeout)
                return 200, '{"picks": []}'
            clock[0] += config.timeout
            raise requests.Timeout()
        with patch.object(editor, "_listed_models", return_value=["gemini-4-hydrogen", "gemini-3.6-flash", "gemini-3.6-flash-lite"]), \
                patch.object(editor, "_call_gemini", side_effect=slow), patch.object(editor, "_call_openai_compatible", side_effect=slow), \
                patch.object(editor.time, "monotonic", side_effect=lambda: clock[0]), patch.object(editor.time, "sleep"):
            editor.ask_model(self.config(**self.KEYS), "s", "u", budget=150.0)
        self.assertGreaterEqual(small[0], 20)


class MidHourTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.memory = editor.NewsMemory(Path(self.tmp.name) / "s.sqlite3")
        self.memory.set_meta("last_review_at", (NOW + timedelta(minutes=11)).isoformat())

    def tearDown(self):
        self.memory.db.close()
        self.tmp.cleanup()

    def item(self, title, **more):
        return Candidate(**{"title": title, "url": f"https://example.com/{len(title)}", "source": "TechCrunch", "kind": "news",
                            "published_at": NOW, **more})

    def review(self, item, minutes=41):
        with patch.object(editor, "ask_model", return_value=("gemini-4-hydrogen", {"picks": []})) as ask:
            result, _ = editor.review([item], self.memory, editor.EditorConfig(token="t"), NOW + timedelta(minutes=minutes))
        return result, ask.called

    def fill_the_hour(self):
        old = self.item("Something else went out already this hour")
        self.memory.finish_send(self.memory.begin_send(old.title, old, "Co", old.url, NOW + timedelta(minutes=12)), "sent")

    def test_ordinary_news_waits_unjudged_but_a_lab_launch_does_not(self):
        self.fill_the_hour()
        ordinary = self.item("Databricks raises $5 billion in a new funding round")
        result, asked = self.review(ordinary)
        self.assertEqual((asked, result.judged, result.waiting), (False, [], True))
        launch = self.item("OpenAI releases GPT-7 for every ChatGPT user", source="OpenAI News", verified=True, entity="OpenAI")
        self.assertTrue(self.review(launch)[1])
        self.assertTrue(self.review(ordinary, minutes=58)[1])  # a normal hourly gap

    def test_an_empty_hour_is_always_judged_in_full(self):
        self.assertTrue(self.review(self.item("Databricks raises $5 billion in a new funding round"))[1])


if __name__ == "__main__":
    unittest.main()
