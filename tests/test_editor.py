from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

import editor
from editor import EditorConfig, NewsMemory, choose, fresh_candidates, similar, title_tokens
from models import Candidate


NOW = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)


def news(title, url=None, minutes_ago=20, source="Reuters", summary=""):
    return Candidate(
        title=title,
        url=url or f"https://example.com/{abs(hash(title))}",
        source=source,
        kind="news",
        published_at=NOW - timedelta(minutes=minutes_ago),
        summary=summary,
    )


class MemoryCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "state.sqlite3"
        self.memory = NewsMemory(self.path)

    def tearDown(self):
        self.memory.db.close()
        self.tmp.cleanup()

    def send(self, title, hours_ago=1, headline=None):
        candidate = news(title)
        row = self.memory.begin_send(headline or title, candidate, "Co", candidate.url, NOW - timedelta(hours=hours_ago))
        self.memory.finish_send(row, "sent")
        return candidate


class TextTests(unittest.TestCase):
    def test_same_story_from_two_outlets_is_similar(self):
        self.assertTrue(similar(
            title_tokens("Samsung to Buy Modexus for $14.5 Billion in AI Infrastructure Push - WSJ"),
            title_tokens("Samsung agrees to buy Modexus for $14.5 billion in AI data center push"),
        ))

    def test_different_stories_about_one_company_are_not_similar(self):
        self.assertFalse(similar(
            title_tokens("Nvidia unveils Rubin Ultra GPU at GTC"),
            title_tokens("US indicts Chinese CEO over Nvidia chip diversion"),
        ))


class FreshCandidateTests(MemoryCase):
    def test_keeps_only_new_unjudged_headlines_inside_window(self):
        old = news("Old story about chip export rules from yesterday", minutes_ago=600)
        judged = news("Meta loses EU court fight over ad data")
        fresh = news("Micron raises guidance on record HBM demand")
        self.memory.mark_screened(editor.candidate_keys(judged), NOW)
        result = fresh_candidates([old, judged, fresh], self.memory, NOW, 3)
        self.assertEqual(result, [fresh])

    def test_rewrite_of_already_sent_story_is_dropped(self):
        self.send("Samsung to Buy Modexus for $14.5 Billion in AI Infrastructure Push")
        rewrite = news("Samsung agrees to buy Modexus for $14.5 billion in AI infrastructure push", source="CNBC")
        self.assertEqual(fresh_candidates([rewrite], self.memory, NOW, 3), [])

    def test_sent_memory_lasts_beyond_old_36_hour_window(self):
        self.send("Samsung to Buy Modexus for $14.5 Billion in AI Infrastructure Push", hours_ago=60)
        rewrite = news("Samsung to buy Modexus for $14.5 billion in AI infrastructure push")
        self.assertEqual(fresh_candidates([rewrite], self.memory, NOW, 3), [])

    def test_near_identical_titles_in_one_batch_collapse(self):
        a = news("Google introduces Nano Banana 3 image model with 8K output", minutes_ago=10)
        b = news("Google introduces Nano Banana 3 image model, adds 8K output", minutes_ago=30)
        self.assertEqual(len(fresh_candidates([a, b], self.memory, NOW, 3)), 1)


class ChooseTests(MemoryCase):
    config = EditorConfig(token="x", min_score=8, max_per_run=3, max_per_day=12)

    def test_threshold_and_ordering(self):
        items = [news("Fed raises rates by 25 basis points"), news("Analyst says stocks could rise")]
        reply = {"picks": [
            {"id": "N2", "score": 6, "headline": "Analyst view", "why": "", "category": "Markets"},
            {"id": "N1", "score": 10, "entity": "Fed", "category": "macro",
             "headline": "Fed raises rates by 0.25 points to 4.75%", "why": "Higher borrowing costs for markets."},
        ]}
        picks = choose(reply, items, [], self.config, room_today=12)
        self.assertEqual([p.entity for p in picks], ["Fed"])
        self.assertEqual(picks[0].category, "Macro")
        alert = editor.to_alert(picks[0], items[0].url)
        self.assertEqual(alert.urgency, "CRITICAL")
        self.assertIn("Higher borrowing costs", alert.title)

    def test_repeat_of_sent_event_is_dropped_but_real_update_passes(self):
        self.send("Samsung to Buy Modexus for $14.5 Billion", headline="Samsung agrees to buy Modexus for $14.5B")
        sent = self.memory.recent(NOW, 72)
        sid = f"S{sent[0].row_id}"
        items = [news("Samsung Modexus deal analysis: what it means"), news("Regulators clear Samsung's Modexus takeover")]
        reply = {"picks": [
            {"id": "N1", "score": 8, "headline": "Samsung Modexus deal explained", "sent_id": sid, "update": False},
            {"id": "N2", "score": 8, "headline": "EU clears Samsung's $14.5B Modexus takeover", "sent_id": sid,
             "update": True, "entity": "Samsung", "category": "Deal"},
        ]}
        picks = choose(reply, items, sent, self.config, room_today=12)
        self.assertEqual(len(picks), 1)
        self.assertTrue(picks[0].headline.startswith("Update: EU clears"))

    def test_daily_room_and_per_run_caps(self):
        items = [news(t) for t in (
            "Micron raises guidance on HBM demand", "JPMorgan settles probe for $2 billion",
            "OPEC agrees deeper output cuts", "OpenAI releases GPT model for agents", "Apple delays foldable iPhone")]
        reply = {"picks": [{"id": f"N{i}", "score": 9, "headline": items[i - 1].title} for i in range(1, 6)]}
        self.assertEqual(len(choose(reply, items, [], self.config, room_today=36)), 3)
        self.assertEqual(len(choose(reply, items, [], self.config, room_today=1)), 1)
        self.assertEqual(len(choose(reply, items, [], self.config, room_today=0)), 0)

    def test_score_ten_still_goes_out_when_day_is_full(self):
        items = [news("US CPI rises 3.1% in November")]
        reply = {"picks": [{"id": "N1", "score": 10, "headline": "US CPI rose 3.1% in November"}]}
        self.assertEqual(len(choose(reply, items, [], self.config, room_today=0)), 1)

    def test_model_cannot_change_a_number(self):
        item = news("Samsung to Buy Modexus for $14.5 Billion in AI Infrastructure Push")
        reply = {"picks": [{"id": "N1", "score": 10, "entity": "Samsung", "category": "Deal",
                            "headline": "Samsung buys Modexus for $15B", "why": "Its largest deal since 2017."}]}
        alert = editor.to_alert(choose(reply, [item], [], self.config, room_today=12)[0], item.url)
        self.assertEqual(alert.title, "Samsung to Buy Modexus for $14.5 Billion in AI Infrastructure Push")
        ok = {"picks": [{"id": "N1", "score": 10, "headline": "Samsung agrees to buy Modexus for $14.5 billion",
                         "why": "Pushes the chipmaker into AI data-center cooling."}]}
        alert = editor.to_alert(choose(ok, [item], [], self.config, room_today=12)[0], item.url)
        self.assertEqual(alert.title, "Samsung agrees to buy Modexus for $14.5 billion. Pushes the chipmaker into AI data-center cooling.")

    def test_rounded_numbers_are_allowed(self):
        self.assertTrue(editor.numbers_grounded("Melrose gets $11.4B offer", "Melrose Gets $11.44 Billion Offer"))
        self.assertFalse(editor.numbers_grounded("Melrose gets $12B offer", "Melrose Gets $11.44 Billion Offer"))

    def test_ignores_unknown_ids_and_garbage(self):
        items = [news("Real headline about a chip deal worth $2B")]
        reply = {"picks": [{"id": "N9", "score": 10}, "junk", {"id": "N1", "score": "high"}]}
        self.assertEqual(choose(reply, items, [], self.config, room_today=12), [])


class RepeatGuardTests(MemoryCase):
    """Repeats seen in live logs: one company alerted again within hours under new wording."""

    config = EditorConfig(token="x", min_score=8, max_per_run=3, max_per_day=12)

    def sent_story(self, title, entity, hours_ago=5):
        candidate = news(title)
        row = self.memory.begin_send(title, candidate, entity, candidate.url, NOW - timedelta(hours=hours_ago))
        self.memory.finish_send(row, "sent")
        return self.memory.recent(NOW, 72)

    def pick(self, score=8, entity="OpenAI", **extra):
        return {"id": "N1", "score": score, "entity": entity, "category": "AI",
                "headline": "OpenAI opens its agent platform to all business customers", **extra}

    def test_model_sent_id_without_s_prefix_still_blocks_a_repeat(self):
        sent = self.sent_story("OpenAI launches agent platform for enterprises", "OpenAI", hours_ago=30)
        items = [news("OpenAI opens its agent platform to all business customers")]
        for ref in (str(sent[0].row_id), sent[0].row_id, f"s{sent[0].row_id}"):
            reply = {"picks": [self.pick(sent_id=ref, update=False)]}
            self.assertEqual(choose(reply, items, sent, self.config, room_today=12, now=NOW), [], ref)

    def test_unresolvable_sent_id_is_treated_as_a_repeat(self):
        items = [news("OpenAI opens its agent platform to all business customers")]
        reply = {"picks": [self.pick(sent_id="S999", update=True)]}
        self.assertEqual(choose(reply, items, [], self.config, room_today=12, now=NOW), [])
        reply = {"picks": [self.pick(sent_id=None)]}
        self.assertEqual(len(choose(reply, items, [], self.config, room_today=12, now=NOW)), 1)

    def test_same_entity_inside_cooldown_needs_a_higher_score(self):
        sent = self.sent_story("OpenAI launches agent platform for enterprises", "OpenAI", hours_ago=7)
        items = [news("OpenAI opens its agent platform to all business customers")]
        self.assertEqual(choose({"picks": [self.pick(score=8)]}, items, sent, self.config, 12, NOW), [])
        self.assertEqual(len(choose({"picks": [self.pick(score=9)]}, items, sent, self.config, 12, NOW)), 1)

    def test_entity_cooldown_ends_and_can_be_switched_off(self):
        sent = self.sent_story("OpenAI launches agent platform for enterprises", "OpenAI", hours_ago=30)
        items = [news("OpenAI opens its agent platform to all business customers")]
        self.assertEqual(len(choose({"picks": [self.pick()]}, items, sent, self.config, 12, NOW)), 1)
        recent = self.sent_story("OpenAI raises prices for API", "OpenAI", hours_ago=2)
        off = editor.replace(self.config, entity_cooldown_hours=0)
        self.assertEqual(len(choose({"picks": [self.pick()]}, items, recent, off, 12, NOW)), 1)

    def test_real_update_of_the_same_entity_passes_the_cooldown(self):
        sent = self.sent_story("Samsung to buy Modexus for $14.5 billion", "Samsung", hours_ago=3)
        items = [news("Regulators clear Samsung's Modexus takeover")]
        reply = {"picks": [{"id": "N1", "score": 8, "entity": "Samsung", "category": "Deal",
                            "headline": "EU clears Samsung's Modexus takeover", "sent_id": f"S{sent[0].row_id}",
                            "update": True}]}
        picks = choose(reply, items, sent, self.config, 12, NOW)
        self.assertEqual(len(picks), 1)
        self.assertTrue(picks[0].headline.startswith("Update: "))

    def test_one_alert_per_entity_per_run(self):
        items = [news("Meta loses EU court fight over ad data"), news("Meta cuts 3,000 jobs in Reality Labs")]
        reply = {"picks": [
            {"id": "N1", "score": 8, "entity": "Meta", "headline": "Meta loses EU court fight over ad data"},
            {"id": "N2", "score": 8, "entity": "Meta", "headline": "Meta cuts 3,000 jobs in Reality Labs"},
        ]}
        self.assertEqual(len(choose(reply, items, [], self.config, 12, NOW)), 1)

    def test_cooldown_settings_come_from_the_environment(self):
        with patch.dict(os.environ, {"EDITOR_ENTITY_COOLDOWN_HOURS": "12", "EDITOR_ENTITY_REPEAT_SCORE": "10"}):
            config = EditorConfig.from_env()
        self.assertEqual((config.entity_cooldown_hours, config.entity_repeat_score), (12.0, 10))
        with patch.dict(os.environ, {"EDITOR_ENTITY_COOLDOWN_HOURS": "", "EDITOR_ENTITY_REPEAT_SCORE": ""}):
            config = EditorConfig.from_env()
        self.assertEqual((config.entity_cooldown_hours, config.entity_repeat_score), (8.0, 9))


class RuleScoreTests(unittest.TestCase):
    def score(self, title, source="Reuters"):
        return editor.rule_score(news(title, source=source))[0]

    def test_concrete_big_news_clears_the_bar(self):
        self.assertGreaterEqual(self.score("Meta Loses EU Court Fight Over Facebook, Instagram Ad Data", "Bloomberg"), 9)
        self.assertGreaterEqual(self.score("Fed raises interest rates by a quarter point to 4.75%"), 9)

    def test_previews_commentary_and_junk_do_not(self):
        for title in (
            "US tech stocks under pressure ahead of Fed decision",
            "KKR's Wood: We're Looking for Lots of Public-to-Privates",
            "Today's Android app deals and freebies: GTA Vice City and more",
            "Grubhub co-founder's AI-native food-ordering startup Bites raises $6M",
            "Volkswagen Offers Cash Bonuses to Tempt Workers to Quit",
        ):
            self.assertLess(self.score(title, "TechCrunch"), 9, title)


class NtfySeedTests(MemoryCase):
    def test_reads_back_recent_alerts_with_encoded_titles(self):
        from email.header import Header
        import json as _json
        encoded = Header("Alphabet / Google · AI RELEASE", "utf-8").encode()
        lines = [
            _json.dumps({"event": "open"}),
            _json.dumps({"event": "message", "time": int(NOW.timestamp()) - 3600, "title": encoded,
                         "message": "Google launched Nano Banana 3 with layered image editing", "click": "https://x.com/a"}),
        ]
        response = Mock(status_code=200, text="\n".join(lines))
        with patch.object(editor.requests, "get", return_value=response):
            self.assertEqual(editor.seed_from_ntfy(self.memory, "https://ntfy.sh/topic", "", NOW), 1)
        story = self.memory.recent(NOW, 72)[0]
        self.assertEqual(story.entity, "Alphabet / Google")
        # The built-in scorer then treats Google as already covered today.
        item = news("Google launches Gemini 4 Ultra model for all paying users", source="Reuters")
        picks = editor.rule_picks([item], self.memory.recent(NOW, 72), EditorConfig(), 5, NOW)
        self.assertEqual(picks, [])


class ModelTests(unittest.TestCase):
    def test_falls_through_models_until_one_answers(self):
        config = EditorConfig(token="t", models=("a/big", "a/small"),
                              api_url="https://api.groq.com/openai/v1/chat/completions")
        bad = Mock(status_code=429)
        good = Mock(status_code=200)
        good.json.return_value = {"choices": [{"message": {"content": '```json\n{"picks": []}\n```'}}]}
        with patch.object(editor, "_listed_models", return_value=[]), patch.object(editor.time, "sleep"), \
                patch.object(editor.requests, "post", side_effect=[bad, bad, good]) as post:
            model, reply = editor.ask_model(config, "s", "u")
        self.assertEqual((model, reply), ("a/small", {"picks": []}))
        self.assertEqual(post.call_count, 3)

    def test_gemini_uses_native_endpoint_header_and_skips_thoughts(self):
        config = EditorConfig(token="AQ.key", models=("gemini-flash-latest",), auto_models=False)
        rejected = Mock(status_code=400)
        good = Mock(status_code=200)
        good.json.return_value = {"candidates": [{"content": {"parts": [
            {"text": "thinking...", "thought": True}, {"text": '{"picks": []}'}]}}]}
        with patch.object(editor.requests, "post", side_effect=[rejected, good]) as post:
            model, reply = editor.ask_model(config, "s", "u")
        self.assertEqual((model, reply), ("gemini-flash-latest", {"picks": []}))
        first, second = post.call_args_list
        self.assertIn("models/gemini-flash-latest:generateContent", first.args[0])
        self.assertEqual(first.kwargs["headers"]["x-goog-api-key"], "AQ.key")
        self.assertNotIn("Authorization", first.kwargs["headers"])
        self.assertIn("thinkingConfig", first.kwargs["json"]["generationConfig"])
        self.assertNotIn("thinkingConfig", second.kwargs["json"]["generationConfig"])

    def test_recently_failed_model_is_tried_last_and_failures_are_reported(self):
        config = EditorConfig(token="k", models=("gemini-slow", "gemini-ok"), auto_models=False)
        good = Mock(status_code=200)
        good.json.return_value = {"candidates": [{"content": {"parts": [{"text": '{"picks": []}'}]}}]}
        failed = []
        with patch.object(editor.time, "sleep"), \
                patch.object(editor.requests, "post", side_effect=[Mock(status_code=503), Mock(status_code=503), good]) as post:
            model, _ = editor.ask_model(config, "s", "u", skip=frozenset({"gemini-slow"}), on_failure=failed.append)
        self.assertIn("gemini-ok", post.call_args_list[0].args[0])
        self.assertEqual(failed, ["gemini-ok"])
        self.assertEqual(model, "gemini-slow")

    def test_refused_key_stops_after_one_model(self):
        config = EditorConfig(token="bad", models=("gemini-a", "gemini-b"), auto_models=False)
        with patch.object(editor.requests, "post", return_value=Mock(status_code=401)) as post:
            with self.assertRaises(editor.ModelUnavailable):
                editor.ask_model(config, "s", "u")
        self.assertEqual(post.call_count, 1)

    def test_no_token_is_unavailable(self):
        with self.assertRaises(editor.ModelUnavailable):
            editor.ask_model(EditorConfig(token=""), "s", "u")

    def test_config_defaults_to_gemini_with_the_existing_secret(self):
        with patch.dict(os.environ, {"LLM_API_KEY": "abc", "EDITOR_MIN_SCORE": "99", "LLM_API_URL": "",
                                     "LLM_MODEL": "", "EDITOR_MODELS": ""}):
            config = EditorConfig.from_env()
        self.assertEqual(config.token, "abc")
        self.assertEqual(config.min_score, 10)
        self.assertIn("generativelanguage.googleapis.com", config.api_url)
        self.assertTrue(config.auto_models)

    def test_newest_flash_model_is_tried_first(self):
        listing = Mock(status_code=200)
        listing.json.return_value = {"models": [
            {"name": "models/gemini-2.5-flash"}, {"name": "models/gemini-3.6-flash"},
            {"name": "models/gemini-3.6-flash-lite"}, {"name": "models/gemini-3.6-flash-image"},
            {"name": "models/gemini-3.1-pro"},
        ]}
        with patch.object(editor.requests, "get", return_value=listing):
            self.assertEqual(editor._listed_models(EditorConfig(token="t")),
                             ["gemini-3.6-flash", "gemini-3.6-flash-lite"])  # 2.5 is retired


class RunEditorTests(unittest.TestCase):
    def setUp(self):
        import bot
        self.bot = bot
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = Mock()
        self.settings.state_path = Path(self.tmp.name) / "state.sqlite3"
        self.settings.notification_channels = ("ntfy",)
        self.settings.enabled_entities = ("Nvidia",)
        self.settings.ntfy_url = ""
        self.env = patch.dict(os.environ, {"LLM_API_KEY": "t", "EDITOR_ENABLED": "true"})
        self.env.start()
        # The desk check looks stories up on the web; here it finds nothing and falls back to its rules.
        self.lookup = patch.object(bot._desk, "gather", side_effect=lambda picks, *_a: [bot._desk.Evidence() for _ in picks])
        self.lookup.start()

    def tearDown(self):
        self.lookup.stop()
        self.env.stop()
        self.tmp.cleanup()

    def run_with(self, records, reply, now=NOW, model="m"):
        sent = []
        notifier = Mock()
        notifier.channels.return_value = ("ntfy",)
        notifier.send.side_effect = lambda channel, alert: sent.append(alert)
        with patch.object(self.bot, "Notifier", return_value=notifier), \
                patch.object(editor, "ask_model", return_value=(model, reply)) as ask:
            code = self.bot.run_editor(self.settings, records, 1, 1, now, dry_run=False)
        return code, sent, ask

    def test_sends_once_and_never_repeats(self):
        item = news("Nvidia files delayed 10-Q, reports $80B quarterly revenue")
        reply = {"picks": [{"id": "N1", "score": 9, "entity": "Nvidia", "category": "Earnings",
                            "headline": "Nvidia files delayed 10-Q with $80B revenue", "why": "Clears a filing risk."}]}
        code, sent, _ = self.run_with([item], reply)
        self.assertEqual((code, len(sent)), (0, 1))
        self.assertEqual(sent[0].title, "Nvidia files delayed 10-Q with $80B revenue. Clears a filing risk.")
        # Same article next hour, and a rewrite from another outlet: neither reaches the model again.
        rewrite = news("Nvidia files its delayed 10-Q and reports $80B in quarterly revenue", source="CNBC")
        code, sent, ask = self.run_with([item, rewrite], reply, NOW + timedelta(hours=1))
        self.assertEqual(sent, [])
        ask.assert_not_called()

    def test_lite_fallback_model_needs_one_point_more_and_does_not_screen_held_8s(self):
        item = news("Spotify to cut 5% of its workforce")
        reply = {"picks": [{"id": "N1", "score": 8, "headline": "Spotify to cut 5% of its workforce", "why": "Ads slowed."}]}
        _code, sent, _ = self.run_with([item], reply, model="gemini-flash-lite-latest")
        self.assertEqual(len(sent), 1)
        self.assertIn("Spotify", sent[0].title)

    def test_transient_model_failure_cooldown_expires_after_one_hour(self):
        item = news("Nvidia agrees to buy Groq for $20 billion")
        reply = {"picks": [{"id": "N1", "score": 9, "entity": "Nvidia", "why": "It explains the cause.", "headline": "Nvidia buys Groq for $20B"}]}
        with NewsMemory(self.settings.state_path) as memory:
            memory.set_meta("model_failed:gemini-3.7-flash", (NOW - timedelta(minutes=30)).isoformat())
            with patch.object(editor, "ask_model", return_value=("gemini-3.7-flash", reply)) as ask:
                editor.review([item], memory, EditorConfig(token="t", models=("gemini-3.7-flash",)), NOW)
            self.assertIn("gemini-3.7-flash", ask.call_args.kwargs["skip"])
            # Successful call clears stale failure marker.
            self.assertIsNone(memory.get_meta("model_failed:gemini-3.7-flash"))

            # After 65 minutes, a previous failure no longer skips the model.
            memory.set_meta("model_failed:gemini-3.7-flash", (NOW - timedelta(minutes=65)).isoformat())
            with patch.object(editor, "ask_model", return_value=("gemini-3.7-flash", reply)) as ask2:
                editor.review([item], memory, EditorConfig(token="t", models=("gemini-3.7-flash",)), NOW)
            self.assertNotIn("gemini-3.7-flash", ask2.call_args.kwargs["skip"])

    def test_full_gemini_model_keeps_the_normal_bar(self):
        item = news("Meta loses EU court fight over Facebook and Instagram ad data")
        reply = {"picks": [{"id": "N1", "score": 8, "headline": "Meta loses EU court fight over ad data", "why": "It ends a 2023 case."}]}
        _code, sent, _ = self.run_with([item], reply, model="gemini-3.6-flash")
        self.assertEqual(len(sent), 1)

    def test_without_a_key_the_built_in_scorer_sends_only_big_news(self):
        os.environ.pop("LLM_API_KEY")
        big = news("Samsung to Buy Modexus for $14.5 Billion in AI Infrastructure Push", source="Wall Street Journal")
        weak = news("Nasdaq futures fall as investors await Nvidia's delayed quarterly report", source="Financial Times")
        code, sent, ask = self.run_with([big, weak], {})
        ask.assert_not_called()
        self.assertEqual([a.entity for a in sent], ["Samsung"])
        self.assertEqual(sent[0].category, "DEAL")

    def test_model_outage_uses_strict_fallback_and_keeps_items_for_later(self):
        item = news("Some ordinary company news about a product refresh")
        notifier = Mock()
        notifier.channels.return_value = ("ntfy",)
        with patch.object(self.bot, "Notifier", return_value=notifier), \
                patch.object(editor, "ask_model", side_effect=editor.ModelUnavailable("HTTP 429")):
            code = self.bot.run_editor(self.settings, [item], 1, 1, NOW, dry_run=False)
        self.assertEqual(code, 0)
        notifier.send.assert_not_called()
        with NewsMemory(self.settings.state_path) as memory:
            self.assertFalse(memory.knows(*editor.candidate_keys(item)))

    def test_failed_send_is_not_screened_and_channel_filtered_is_not_an_error(self):
        from notifier import DeliveryError
        item = news("Nvidia files delayed 10-Q, reports $80B quarterly revenue")
        reply = {"picks": [{"id": "N1", "score": 9, "entity": "Nvidia", "why": "It explains the cause.", "category": "Earnings",
                            "headline": "Nvidia files delayed 10-Q with $80B revenue"}]}
        # Channel-filtered alert (e.g. NTFY_MIN_URGENCY=critical) returns exit 0 and sends nothing.
        filtered_notifier = Mock()
        filtered_notifier.channels.return_value = ()
        with patch.object(self.bot, "Notifier", return_value=filtered_notifier), \
                patch.object(editor, "ask_model", return_value=("m", reply)):
            code = self.bot.run_editor(self.settings, [item], 1, 1, NOW, dry_run=False)
        self.assertEqual(code, 0)
        filtered_notifier.send.assert_not_called()

        # Transient delivery failure returns exit 1 and keeps the item eligible for retry.
        self.settings.state_path = Path(self.tmp.name) / "retry-state.sqlite3"
        failing_notifier = Mock()
        failing_notifier.channels.return_value = ("ntfy",)
        failing_notifier.send.side_effect = DeliveryError("temporary 503", uncertain=False)
        with patch.object(self.bot, "Notifier", return_value=failing_notifier), \
                patch.object(editor, "ask_model", return_value=("m", reply)):
            code = self.bot.run_editor(self.settings, [item], 1, 1, NOW, dry_run=False)
        self.assertEqual(code, 1)
        # Next poll still sees the item as fresh because it was not marked screened.
        code2, sent2, _ = self.run_with([item], reply, NOW + timedelta(minutes=10))
        self.assertEqual((code2, len(sent2)), (0, 1))

    def test_numbers_grounded_rejects_zero_stripped_hallucinations_and_survives_versions(self):
        self.assertFalse(editor.numbers_grounded("Nvidia raises $10B", "Nvidia raises $1B"))
        self.assertFalse(editor.numbers_grounded("Nvidia raises $100B", "Nvidia raises $1B"))
        self.assertTrue(editor.numbers_grounded("Revenue rose 11.4%", "iOS 18.4.1 release; revenue rose 11.44%"))

    def test_fresh_candidates_skips_naive_datetimes_and_non_ascii_titles_do_not_collide(self):
        from dataclasses import replace
        naive = replace(news("Nvidia launches Rubin Ultra rack"), published_at=datetime(2026, 12, 11, 10, 0))
        aware = news("Nvidia launches Blackwell Ultra rack")
        with editor.NewsMemory(self.settings.state_path) as memory:
            picked = editor.fresh_candidates([naive, aware], memory, NOW, 12.0)
        self.assertEqual([c.title for c in picked], [aware.title])
        self.assertNotEqual(editor.title_key("英伟达发布新款芯片"), editor.title_key("阿里巴巴发布新款模型"))


    def test_local_send_limit_defers_without_failing_the_job(self):
        from notifier import DeliveryDeferred
        item = news("Nvidia files delayed 10-Q, reports $80B quarterly revenue")
        reply = {"picks": [{"id": "N1", "score": 9, "entity": "Nvidia", "category": "Earnings",
                            "headline": "Nvidia files delayed 10-Q with $80B revenue", "why": "Clears a filing risk."}]}
        notifier = Mock()
        notifier.channels.return_value = ("ntfy",)
        notifier.send.side_effect = DeliveryDeferred("ntfy spacing", uncertain=False)
        with patch.object(self.bot, "Notifier", return_value=notifier), \
                patch.object(editor, "ask_model", return_value=("m", reply)):
            code = self.bot.run_editor(self.settings, [item], 1, 1, NOW, dry_run=False)
        self.assertEqual(code, 0)
        # The deferred story is neither remembered as sent nor as judged, so the next poll can send it.
        with NewsMemory(self.settings.state_path) as memory:
            self.assertFalse(memory.knows(*editor.candidate_keys(item)))
        code, sent, _ = self.run_with([item], reply, NOW + timedelta(hours=1))
        self.assertEqual((code, len(sent)), (0, 1))


    def test_follow_up_with_new_decision_is_flagged_to_the_model_and_sent_as_update(self):
        first = news("OpenAI raises $40 billion in funding round led by SoftBank")
        reply = {"picks": [{"id": "N1", "score": 9, "entity": "OpenAI", "why": "It explains the cause.", "category": "Funding",
                            "headline": "OpenAI raises $40 billion in funding round led by SoftBank"}]}
        _code, sent, _ = self.run_with([first], reply)
        self.assertEqual(len(sent), 1)
        later = NOW + timedelta(hours=3)
        with NewsMemory(self.settings.state_path) as memory:
            sid = f"S{memory.recent(later, 72)[0].row_id}"
        valued = news("OpenAI raises $40 billion at $300 billion value in round led by SoftBank", source="CNBC")
        valued = editor.replace(valued, published_at=later - timedelta(minutes=10))
        rewrite = {"id": "N1", "score": 8, "entity": "OpenAI", "why": "It explains the cause.", "category": "Funding", "sent_id": sid, "update": False,
                   "headline": "OpenAI raises $40 billion at $300 billion value in round led by SoftBank"}
        # The model calls the flagged follow-up a rewrite: nothing goes out.
        _code, sent, ask = self.run_with([valued], {"picks": [rewrite]}, later)
        self.assertIn(f"(possible update of {sid}; new: 300)", ask.call_args_list[0].args[2])
        self.assertEqual(sent, [])
        # A real new event (the round closed), confirmed as an update, passes the OpenAI cooldown.
        closed = news("OpenAI closes $40 billion funding round led by SoftBank", source="Reuters")
        closed = editor.replace(closed, published_at=later + timedelta(minutes=50))
        update = dict(rewrite, update=True, headline="OpenAI closes $40 billion funding round led by SoftBank")
        _code, sent, ask = self.run_with([closed], {"picks": [update]}, later + timedelta(hours=1))
        self.assertIn(f"(possible update of {sid}; new: clos)", ask.call_args_list[0].args[2])
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].title.startswith("Update: OpenAI closes"))


class EditorQualityTests(MemoryCase):
    def test_obvious_junk_never_reaches_the_model_and_is_remembered_as_judged(self):
        real = news("Micron forecasts record quarterly revenue on AI memory demand")
        junk = [
            news("3 AI Stocks to Buy Before They Soar in 2027"),
            news("Goldman Sachs raises Micron price target to $250"),
            news("Micron Earnings Preview: What to Expect"),
            news("Amazon stock rises after AWS deal", source="The Motley Fool"),
        ]
        rejected = []
        result = fresh_candidates([real, *junk], self.memory, NOW, 3, rejected=rejected)
        self.assertEqual(result, [real])
        self.assertEqual(len(rejected), 4)
        with patch.object(editor, "ask_model", return_value=("gemini-x", {"picks": []})) as ask:
            outcome, items = editor.review([real, *junk], self.memory, EditorConfig(token="t"), NOW)
        self.assertEqual(items, [real])
        self.assertEqual(len(outcome.judged), 5)
        self.assertNotIn("Price Target", ask.call_args.args[2])

    def test_prompt_states_the_reject_list_and_number_guarantee(self):
        prompt = editor.SYSTEM_PROMPT
        for phrase in ("REJECT", "ACCEPT", "CONCRETE NEW FACT", "price targets", "Marksans", "SanDisk",
                       "Follow-ups are repeats", "Copy every number exactly", "primary source"):
            self.assertIn(phrase, prompt)
        self.assertIn("two-sentence wire brief", prompt)
        self.assertNotIn("3-8 high-signal", prompt)
        self.assertNotIn("phone lock screen", prompt)

    def test_default_daily_caps(self):
        with patch.dict(os.environ, {"EDITOR_MAX_PER_DAY": "", "EDITOR_FALLBACK_MAX_PER_DAY": ""}):
            config = EditorConfig.from_env()
        self.assertEqual((config.max_per_day, config.fallback_max_per_day), (36, 3))
        with patch.dict(os.environ, {"EDITOR_FALLBACK_MAX_PER_DAY": "0"}):
            self.assertEqual(EditorConfig.from_env().fallback_max_per_day, 0)


class FallbackTests(MemoryCase):
    BIG = (
        ("Samsung to Buy Modexus for $14.5 Billion in AI Infrastructure Push", "Wall Street Journal"),
        ("Fed raises interest rates by a quarter point to 4.75%", "Reuters"),
        ("Meta Loses EU Court Fight Over Facebook, Instagram Ad Data", "Bloomberg"),
        ("Micron agrees to buy Kioxia for $30 billion", "Reuters"),
        ("Oracle to acquire Databricks for $90 billion", "Reuters"),
    )

    def outage(self, items, now=NOW, config=None):
        config = config or EditorConfig(token="t")
        with patch.object(editor, "ask_model", side_effect=editor.ModelUnavailable("HTTP 503")):
            result, _ = editor.review(items, self.memory, config, now)
        self.assertTrue(result.fallback)
        return result.picks

    def test_outage_sends_at_most_one_per_run(self):
        items = [news(t, source=s) for t, s in self.BIG]
        self.assertEqual(len(self.outage(items)), 1)

    def test_outage_has_its_own_small_daily_cap(self):
        sent = 0
        for hour, (title, source) in enumerate(self.BIG):
            when = NOW + timedelta(hours=hour)
            item = Candidate(title=title, url=f"https://example.com/big{hour}", source=source, kind="news",
                             published_at=when - timedelta(minutes=10))
            sent += len(self.outage([item], now=when))
        self.assertEqual(sent, 3)
        # The cap frees up a day later.
        later = NOW + timedelta(hours=30)
        item = Candidate(title="Intel agrees to buy Tower Semiconductor for $5.4 billion", url="https://example.com/x",
                         source="Reuters", kind="news", published_at=later - timedelta(minutes=5))
        self.assertEqual(len(self.outage([item], now=later)), 1)

    def test_outage_never_sends_minor_launches_or_junk(self):
        items = [
            news("Apple launches new iPhone case lineup with MagSafe", source="Reuters"),
            news("Amazon launches new Alexa feature for Echo devices", source="Reuters"),
            news("Google rolls out new Gmail layout to all users", source="Reuters"),
            news("Goldman raises Nvidia price target to $250 after earnings beat", source="Reuters"),
        ]
        self.assertEqual(self.outage(items), [])

    def test_outage_still_sends_a_flagship_lab_launch_from_a_top_source(self):
        item = news("OpenAI launches GPT-6, its most capable model, for all ChatGPT users", source="Reuters")
        picks = self.outage([item])
        self.assertEqual([p.entity for p in picks], ["OpenAI"])

    def test_fallback_company_cooldown_follows_the_setting_with_a_20_hour_floor(self):
        row = self.memory.begin_send("Nvidia agrees to buy Groq for $20 billion", news("Nvidia agrees to buy Groq"),
                                     "Nvidia", "https://example.com/groq", NOW - timedelta(hours=22))
        self.memory.finish_send(row, "sent")
        sent = self.memory.recent(NOW, 72)
        other = [news("US sues Nvidia over antitrust violations in AI chip market", source="Reuters")]
        self.assertEqual(editor.rule_score(other[0]), (9, "Nvidia"))
        long_cd = EditorConfig(token="t", entity_cooldown_hours=24)  # 24 h cooldown: a sale 22 h ago still blocks
        self.assertEqual(editor.rule_picks(other, sent, long_cd, 3, NOW), [])
        short = EditorConfig(token="t", entity_cooldown_hours=6)  # floored at 20 h, so 22 h ago no longer blocks
        self.assertEqual([p.entity for p in editor.rule_picks(other, sent, short, 3, NOW)], ["Nvidia"])
        self.assertEqual([p.entity for p in editor.rule_picks(other, sent, editor.replace(short, entity_cooldown_hours=0),
                                                              3, NOW)], ["Nvidia"])
        recent = self.memory.recent(NOW + timedelta(hours=-3), 72)  # seen from 19 h after the send
        self.assertEqual(editor.rule_picks(other, recent, short, 3, NOW - timedelta(hours=3)), [])

    def test_zero_fallback_cap_sends_nothing(self):
        items = [news(t, source=s) for t, s in self.BIG]
        self.assertEqual(self.outage(items, config=EditorConfig(token="t", fallback_max_per_day=0)), [])



class FollowUpTests(MemoryCase):
    """Material follow-ups to a sent story reach the model flagged; pure rewrites still do not."""

    config = EditorConfig(token="x", min_score=8, max_per_run=3, max_per_day=12)

    def test_overlapping_headline_with_new_number_or_decision_is_flagged(self):
        self.send("OpenAI raises $40 billion in funding round led by SoftBank", hours_ago=5)
        self.send("SanDisk shares fall after company cuts full-year guidance", hours_ago=5)
        sent = {s.headline: s.row_id for s in self.memory.recent(NOW, 72)}
        closed = news("OpenAI closes $40 billion funding round led by SoftBank")
        number = news("SanDisk shares fall 15% after company cuts full-year guidance")
        flagged = {}
        result = fresh_candidates([closed, number], self.memory, NOW, 3, possible_updates=flagged)
        self.assertEqual(set(result), {closed, number})
        self.assertEqual(flagged[closed], (sent["OpenAI raises $40 billion in funding round led by SoftBank"], ["clos"]))
        self.assertEqual(flagged[number][1], ["15"])
        prompt = editor.build_user_prompt(result, self.memory.recent(NOW, 72), NOW, flagged)
        self.assertIn(f"(possible update of S{flagged[closed][0]}; new: clos)", prompt)

    def test_pure_rewrites_years_and_old_numbers_stay_dropped(self):
        self.send("Samsung to Buy Modexus for $14.5 Billion in AI Infrastructure Push")
        flagged = {}
        rewrites = [
            news("Samsung agrees to buy Modexus for $14.5 billion in AI infrastructure push", source="CNBC"),
            news("Samsung to buy Modexus for $14.5 billion in 2026 AI infrastructure push", source="FT"),
        ]
        self.assertEqual(fresh_candidates(rewrites, self.memory, NOW, 3, possible_updates=flagged), [])
        self.assertEqual(flagged, {})
        # Callers that do not ask for possible updates keep the old behaviour.
        self.send("SanDisk shares fall after company cuts full-year guidance")
        follow = news("SanDisk shares fall 15% after company cuts full-year guidance")
        self.assertEqual(fresh_candidates([follow], self.memory, NOW, 3), [])

    def test_new_hard_facts(self):
        self.send("Micron forecasts Q2 revenue above estimates", headline="Micron forecasts Q2 revenue above estimates")
        story = self.memory.recent(NOW, 72)[0]
        self.assertEqual(editor.new_hard_facts("Micron forecasts Q2 revenue of $18.7 billion above estimates", story),
                         ["18.7"])
        self.assertEqual(editor.new_hard_facts("Micron raises full-year guidance after Q2 revenue beat", story),
                         ["rais"])
        self.assertEqual(editor.new_hard_facts("Micron forecasts Q2 revenue above estimates in 2026", story), [])

    def test_numbers_are_not_confused_by_trailing_zeros(self):
        self.assertEqual(editor._numbers("$50B, 10%, 100 jobs, 1,000, 2.50, 0.5"),
                         {"50", "10", "100", "1000", "2.5", ".5"})
        self.assertFalse(editor.numbers_grounded("Deal worth $50B", "Deal worth $5B"))
        self.assertTrue(editor.numbers_grounded("Shares up 11.4%", "Shares up 11.44%"))

    def test_model_confirms_flagged_follow_up_as_update_and_cooldown_lets_it_through(self):
        self.send("OpenAI raises $40 billion in funding round led by SoftBank", hours_ago=3)
        sent = self.memory.recent(NOW, 72)
        items = [news("OpenAI closes $40 billion funding round led by SoftBank")]
        sid = f"S{sent[0].row_id}"
        base = {"id": "N1", "score": 8, "entity": "Co", "category": "Funding",
                "headline": "OpenAI closes $40 billion funding round led by SoftBank"}
        # Not confirmed by the model: still a repeat, dropped.
        self.assertEqual(choose({"picks": [dict(base)]}, items, sent, self.config, 12, NOW), [])
        self.assertEqual(choose({"picks": [dict(base, sent_id=sid, update=False)]}, items, sent, self.config, 12, NOW), [])
        picks = choose({"picks": [dict(base, sent_id=sid, update=True)]}, items, sent, self.config, 12, NOW)
        self.assertEqual(len(picks), 1)
        self.assertTrue(picks[0].headline.startswith("Update: OpenAI closes"))

    def test_fallback_scorer_never_sends_a_flagged_follow_up(self):
        self.send("Nvidia agrees to buy Groq for $20 billion in cash deal", hours_ago=2)
        sent = self.memory.recent(NOW, 72)
        item = news("Nvidia completes $20 billion Groq cash deal after approval")
        flagged = {}
        items = fresh_candidates([item], self.memory, NOW, 3, possible_updates=flagged)
        self.assertEqual(items, [item])
        self.assertEqual(editor.rule_picks(items, sent, self.config, 3, NOW), [])


class RecheckEditorTests(MemoryCase):
    """Same-link updates, bounded model time, cut-off replies, string flags and version numbers."""

    def test_same_link_with_new_hard_fact_is_a_possible_update(self):
        url = "https://example.com/fed-live"
        first = news("Fed meets as markets watch for interest rate decision", url=url)
        row = self.memory.begin_send(first.title, first, "Fed", url, NOW - timedelta(hours=2))
        self.memory.finish_send(row, "sent")
        self.memory.mark_screened(editor.candidate_keys(first), NOW - timedelta(hours=2))
        updated = news("Federal Reserve cuts interest rates by 25 bps to 3.75%", url=url)
        reworded = news("Markets watch as the Federal Reserve meeting gets under way", url=url)
        flagged = {}
        result = fresh_candidates([updated, reworded], self.memory, NOW, 3, possible_updates=flagged)
        self.assertEqual(result, [updated])
        self.assertEqual(flagged[updated][0], row)
        self.assertIn("25", flagged[updated][1])

    def test_judged_link_with_new_wording_needs_a_hard_fact(self):
        url = "https://example.com/story"
        self.memory.mark_screened(editor.candidate_keys(news("Chipmaker board meets to weigh options", url=url)), NOW)
        plain = news("Chipmaker board meeting continues into the evening hours", url=url)
        self.assertEqual(fresh_candidates([plain], self.memory, NOW, 3), [])
        hard = news("Chipmaker agrees to $12 billion sale to private equity group", url=url)
        self.assertEqual(fresh_candidates([hard], self.memory, NOW, 3), [hard])

    def test_model_calls_stop_at_the_time_budget(self):
        config = EditorConfig(token="k", models=("gemini-a", "gemini-b", "gemini-c"), auto_models=False)
        clock = iter([0, 0, 0, 0, 0] + [200] * 5)
        with patch.object(editor.time, "monotonic", side_effect=lambda: next(clock)), \
                patch.object(editor.time, "sleep") as sleep, \
                patch.object(editor.requests, "post", return_value=Mock(status_code=503)) as post:
            with self.assertRaises(editor.ModelUnavailable) as caught:
                editor.ask_model(config, "s", "u")
        self.assertEqual(post.call_count, 2)  # an overloaded model hands over to the next, then out of time
        self.assertLessEqual(post.call_args_list[0].kwargs["timeout"], editor.MODEL_TIME_BUDGET / 2)
        self.assertEqual(sleep.call_count, 0)
        self.assertIn("out of time", str(caught.exception))

    def test_cut_off_reply_keeps_complete_picks(self):
        cut = '```json\n{"picks": [{"id": "N1", "score": 9, "headline": "A {b}"}, {"id": "N2", "sco'
        self.assertEqual(editor.parse_json(cut), {"picks": [{"id": "N1", "score": 9, "headline": "A {b}"}]})
        self.assertEqual(editor.parse_json('{"picks": []'), {"picks": []})
        with self.assertRaises(ValueError):
            editor.parse_json('{"picks": [{"id": "N1", "sc')
        with self.assertRaises(ValueError):
            editor.parse_json("no json here")

    def test_string_false_update_flag_is_not_an_update(self):
        self.send("OpenAI raises $40 billion in funding round led by SoftBank", hours_ago=3)
        sent = self.memory.recent(NOW, 72)
        items = [news("OpenAI closes $40 billion funding round led by SoftBank")]
        entry = {"id": "N1", "score": 9, "entity": "OpenAI", "category": "Funding",
                 "headline": "OpenAI closes $40 billion funding round", "sent_id": f"S{sent[0].row_id}"}
        config = EditorConfig(token="x")
        self.assertEqual(choose({"picks": [dict(entry, update="false")]}, items, sent, config, 10, NOW), [])
        self.assertEqual(len(choose({"picks": [dict(entry, update="true")]}, items, sent, config, 10, NOW)), 1)

    def test_version_number_in_source_does_not_break_rounding_check(self):
        source = "Apple ships iOS 26.1.2 as revenue hits $5.3 billion"
        self.assertTrue(editor.numbers_grounded("Apple revenue hits $5 billion", source))
        self.assertFalse(editor.numbers_grounded("Apple revenue hits $7 billion", source))


class WirePaceTests(MemoryCase):
    config = EditorConfig(token="x", min_score=8, max_per_run=3, max_per_day=36)

    def test_breaking_hour_sends_three_and_skips_a_seven(self):
        items = [
            news("Micron forecasts Q2 revenue of $18.7 billion"),
            news("Fed raises interest rates by 25 basis points"),
            news("Samsung raises DRAM contract prices 60 percent"),
            news("ASML posts quarterly bookings of 7.2 billion euros"),
        ]
        reply = {"picks": [
            {"id": "N1", "score": 9, "entity": "Micron", "headline": items[0].title, "category": "Memory"},
            {"id": "N2", "score": 10, "entity": "Fed", "headline": items[1].title, "category": "Macro"},
            {"id": "N3", "score": 8, "entity": "Samsung", "headline": items[2].title, "category": "Memory"},
            {"id": "N4", "score": 7, "entity": "ASML", "headline": items[3].title, "category": "Chips"},
        ]}
        picks = choose(reply, items, [], self.config, 36, NOW)
        self.assertEqual([p.entity for p in picks], ["Fed", "Micron", "Samsung"])

    def test_quiet_hour_sends_one_concrete_seven(self):
        items = [
            news("ASML posts quarterly bookings of 7.2 billion euros"),
            news("Arm reports quarterly revenue of $1.2 billion"),
            news("Analyst says chip stocks could rise this week"),
        ]
        reply = {"picks": [
            {"id": "N1", "score": 7, "entity": "ASML", "category": "Chips",
             "headline": "ASML posts quarterly bookings of 7.2 billion euros",
             "why": "Chip-tool demand is the cleanest read on factory spending."},
            {"id": "N2", "score": 7, "entity": "Arm", "headline": items[1].title},
            {"id": "N3", "score": 5, "entity": "Markets", "headline": items[2].title},
        ]}
        picks = choose(reply, items, [], self.config, 36, NOW)
        self.assertEqual([p.entity for p in picks], ["ASML"])
        alert = editor.to_alert(picks[0], items[0].url)
        self.assertRegex(
            alert.title,
            r"^(.{24,}?[.!?])(?:\s+([A-Z][A-Za-z].+))$",
        )
        self.assertEqual(choose(reply, items, [], self.config, 36, NOW, sent_this_hour=1), [])

    def test_later_poll_in_the_hour_can_add_a_breaking_story_until_three(self):
        item = news("Nvidia agrees to buy Groq for $20 billion")
        reply = {"picks": [{"id": "N1", "score": 9, "entity": "Nvidia", "headline": item.title}]}
        self.assertEqual(len(choose(reply, [item], [], self.config, 36, NOW, sent_this_hour=1)), 1)
        self.assertEqual(choose(reply, [item], [], self.config, 36, NOW, sent_this_hour=3), [])

    def test_score_ten_still_lands_when_the_hour_or_the_day_is_full(self):
        item = news("US CPI rises 0.3 percent in November")
        reply = {"picks": [{"id": "N1", "score": 10, "entity": "US Inflation", "headline": item.title}]}
        self.assertEqual(choose(reply, [item], [], self.config, 36, NOW, sent_this_hour=3), [])
        self.assertEqual(len(choose(reply, [item], [], self.config, 0, NOW)), 1)
        self.assertEqual(choose(reply, [item], [], self.config, 0, NOW, sent_this_hour=1), [])
        ordinary = {"picks": [{"id": "N1", "score": 9, "entity": "Fed", "headline": item.title}]}
        self.assertEqual(choose(ordinary, [item], [], self.config, 36, NOW, sent_this_hour=3), [])

    def test_older_hard_fact_survives_a_flood_of_newer_chatter(self):
        chatter = [
            news(
                f"Blurb{i} xyz{i} qqq{i} mmm{i} notes a routine desk change",
                url=f"https://example.com/c{i}",
                minutes_ago=20,
            )
            for i in range(100)
        ]
        cpi = news(
            "US CPI rises 0.3% in November, above the 0.2% forecast",
            url="https://example.com/cpi",
            minutes_ago=400,
        )
        picked = fresh_candidates([*chatter, cpi], self.memory, NOW, 12, recent_hours=3)
        self.assertIn(cpi, picked)
        self.assertLessEqual(len(picked), editor.MAX_PROMPT_ITEMS)
        self.assertEqual(fresh_candidates([cpi], self.memory, NOW, 3), [])

    def test_story_that_loses_the_hourly_cap_is_not_screened(self):
        items = [
            news("Micron forecasts Q2 revenue of $18.7 billion", url="https://example.com/micron"),
            news("Fed raises interest rates by 25 basis points", url="https://example.com/fed"),
            news("Samsung raises DRAM contract prices 60 percent", url="https://example.com/samsung"),
            news("OpenAI releases GPT-6 for every ChatGPT user", url="https://example.com/openai"),
        ]
        reply = {"picks": [
            {"id": f"N{i}", "score": 9, "entity": items[i - 1].title.split()[0], "headline": items[i - 1].title}
            for i in range(1, 5)
        ]}
        with patch.object(editor, "ask_model", return_value=("gemini-3.6-flash", reply)):
            result, _shown = editor.review(items, self.memory, EditorConfig(token="t", max_per_run=3), NOW)
        self.assertEqual(len(result.picks), 3)
        self.assertNotIn(items[3], result.judged)
        self.assertIn(items[0], result.judged)

    def test_fallback_hour_blocks_a_nine_and_stays_on_the_small_cap(self):
        config = EditorConfig(token="t")
        sent_at = NOW + timedelta(minutes=1)
        row = self.memory.begin_send(
            "Fed raises interest rates", news("Fed raises interest rates by a quarter point"),
            "Fed", "https://example.com/fed", sent_at,
        )
        self.memory.finish_send(row, "sent")
        nine = news("Meta loses EU court fight over Facebook and Instagram ad data", source="Bloomberg")
        with patch.object(editor, "ask_model", side_effect=editor.ModelUnavailable("down")):
            blocked, _shown = editor.review([nine], self.memory, config, sent_at + timedelta(minutes=5))
        self.assertEqual(blocked.picks, [])
        self.assertEqual(config.fallback_max_per_day, 3)

    def test_later_hours_carry_one_ordinary_story_and_a_second_only_when_it_is_strong(self):
        items = [
            news("Micron forecasts Q2 revenue of $18.7 billion"),
            news("Fed raises interest rates by 25 basis points"),
            news("Samsung raises DRAM contract prices 60 percent"),
        ]
        reply = {"picks": [
            {"id": f"N{i}", "score": 9, "entity": items[i - 1].title.split()[0], "headline": items[i - 1].title}
            for i in range(1, 4)
        ]}
        self.assertEqual(len(choose(reply, items, [], self.config, 36, NOW)), 3)
        # On 22-23 December 23 hours in a row sent exactly one alert, while bigger stories waited up to ten hours.
        self.assertEqual(len(choose(reply, items, [], self.config, 23, NOW)), 2)
        self.assertEqual(len(choose(reply, items, [], self.config, 23, NOW, sent_this_hour=1)), 1)
        self.assertEqual(choose(reply, items, [], self.config, 23, NOW, sent_this_hour=2), [])
        for pick in reply["picks"]:
            pick["score"] = 8
        self.assertEqual(len(choose(reply, items, [], self.config, 23, NOW)), 1)
        self.assertEqual(choose(reply, items, [], self.config, 23, NOW, sent_this_hour=1), [])
        wide = {items[2]: ["Reuters", "CNBC", "Bloomberg", "Nikkei"]}
        first, = choose(reply, items, [], self.config, 23, NOW, sent_this_hour=1, corroboration=wide)
        self.assertEqual(first.entity, "Samsung")

    def test_empty_model_hour_still_sends_one_concrete_story(self):
        item = news("ASML posts quarterly bookings of 7.2 billion euros")
        with patch.object(editor, "ask_model", return_value=("gemini-3.6-flash", {"picks": []})):
            result, shown = editor.review([item], self.memory, self.config, NOW)
        self.assertEqual(shown, [item])
        self.assertEqual(len(result.picks), 1)
        self.assertEqual(result.picks[0].candidate, item)
        self.assertIn("7.2 billion", result.picks[0].headline)

    def test_empty_hour_can_reuse_a_screened_concrete_story_still_in_the_feed(self):
        item = news("Micron forecasts Q2 revenue of $18.7 billion")
        self.memory.mark_screened(editor.candidate_keys(item), NOW - timedelta(hours=1))
        with patch.object(editor, "ask_model", return_value=("gemini-3.6-flash", {"picks": []})):
            result, shown = editor.review([item], self.memory, self.config, NOW)
        self.assertEqual(shown, [])
        self.assertEqual(len(result.picks), 1)
        self.assertEqual(result.picks[0].candidate, item)

    def test_empty_hour_does_not_fill_with_junk_or_a_repeat(self):
        junk = news("3 AI Stocks to Buy Before They Soar in 2027")
        preview = news("Micron Earnings Preview: What to Expect")
        with patch.object(editor, "ask_model", return_value=("gemini-3.6-flash", {"picks": []})):
            result, _shown = editor.review([junk, preview], self.memory, self.config, NOW)
        self.assertEqual(result.picks, [])
        sent = news("Nvidia files delayed 10-Q, reports $80B quarterly revenue")
        self.send(sent.title)
        rewrite = news("Nvidia files its delayed 10-Q and reports $80B in quarterly revenue", source="CNBC")
        with patch.object(editor, "ask_model", return_value=("gemini-3.6-flash", {"picks": []})):
            again, _shown = editor.review([rewrite], self.memory, self.config, NOW)
        self.assertEqual(again.picks, [])

    def test_quiet_seven_without_a_concrete_fact_does_not_send(self):
        item = news("OpenAI executives discuss how the industry could evolve this year")
        reply = {"picks": [{"id": "N1", "score": 7, "entity": "OpenAI", "headline": item.title}]}
        self.assertEqual(choose(reply, [item], [], self.config, 36, NOW), [])

    def test_official_reset_post_sends_even_when_the_model_skips_it(self):
        item = Candidate(
            title="OK fine. Reset landing tomorrow by 4pm PST. Merry GPT-6.3 Astra.",
            url="https://x.com/thsottiaux/status/2134162240869916889",
            source="X: OpenAI",
            kind="social",
            published_at=NOW - timedelta(minutes=20),
            summary="OK fine. Reset landing tomorrow by 4pm PST. Merry GPT-6.3 Astra.",
            entity="OpenAI",
            account="thsottiaux",
            verified=True,
        )
        with patch.object(editor, "ask_model", return_value=("gemini-3.6-flash", {"picks": []})):
            result, shown = editor.review([item], self.memory, self.config, NOW)
        self.assertIn(item, shown)
        self.assertEqual(len(result.picks), 1)
        self.assertEqual(result.picks[0].score, 9)
        self.assertIn("Reset landing tomorrow by 4pm PST", result.picks[0].headline)

    def test_non_concrete_seven_is_screened_not_held_in_loop(self):
        item = news("OpenAI executives discuss how the industry could evolve this year")
        reply = {"picks": [{"id": "N1", "score": 7, "entity": "OpenAI", "headline": item.title}]}
        with patch.object(editor, "ask_model", return_value=("gemini-3.6-flash", reply)):
            result, _shown = editor.review([item], self.memory, self.config, NOW)
        self.assertEqual(result.picks, [])
        self.assertIn(item, result.judged)

    def test_primary_wire_wins_cluster_over_newer_low_tier_blog_and_corroborates(self):
        reuters = news(
            "Fed raises benchmark interest rate by 25 bps to 4.25 percent",
            source="Reuters",
            url="https://reuters.com/fed-rate",
            minutes_ago=25,
            summary="Fed raises benchmark interest rate by 25 bps to 4.25 percent. Two governors dissented in favor of holding steady.",
        )
        blog = news(
            "Fed raises benchmark interest rate by 25 bps to 4.25 percent",
            source="RandomBlog",
            url="https://randomblog.example/fed-rate",
            minutes_ago=5,
        )
        collapsed = []
        corr = {}
        picked = fresh_candidates([blog, reuters], self.memory, NOW, 3, collapsed=collapsed, corroboration=corr)
        self.assertEqual(picked, [reuters])
        self.assertEqual(collapsed, [blog])
        self.assertIn("Reuters", corr[reuters])
        prompt = editor.build_user_prompt(picked, [], NOW, corroboration=corr)
        self.assertIn("Two governors dissented", prompt)
        self.assertIn("2 sources:", prompt)

    def test_textbook_filler_why_is_cleared_and_entity_aliases_match(self):
        item = news("Bank of England holds interest rates at 4% in a close decision")
        pick = editor.Pick(
            item, 8, "Bank of England", "Macro", item.title,
            "Central bank policy adjustments alter borrowing costs across the economy.", False,
        )
        alert = editor.to_alert(pick, item.url)
        self.assertEqual(alert.summary, "")
        self.assertTrue(editor._same_entity("Alphabet", "Google DeepMind"))

    def test_empty_why_keeps_a_distinct_sentence_from_the_source(self):
        item = news(
            "Google launches Gemini Helium AI model that can cut coding costs",
            summary=(
                "Google launches Gemini Helium AI model that can cut coding costs. "
                "The model posts a 40% lower token price than Gemini Pro on the same coding benchmark."
            ),
            source="CNBC",
        )
        pick = editor.Pick(item, 8, "Google", "AI", item.title, "", False)
        alert = editor.to_alert(pick, item.url)
        self.assertIn("40%", alert.title)
        self.assertIn("40%", alert.summary)
        self.assertRegex(alert.title, r"^(.{24,}?[.!?])(?:\s+([A-Z][A-Za-z].+))$")

    def test_empty_why_does_not_repeat_the_headline(self):
        item = news(
            "Google launches Gemini Helium AI model that can cut coding costs",
            summary="Google launches Gemini Helium AI model that can cut coding costs.",
        )
        pick = editor.Pick(item, 8, "Google", "AI", item.title, "", False)
        alert = editor.to_alert(pick, item.url)
        self.assertEqual(alert.summary, "")
        self.assertTrue(editor._same_entity("Federal Reserve", "Fed"))
        self.assertTrue(editor._same_entity("AWS", "Amazon"))

    def test_reworded_same_event_and_same_poll_entity_duplicate_are_blocked(self):
        reuters = news(
            "OpenAI halts AI experiment after agents begin pursuing own goals",
            source="Reuters",
            url="https://reuters.com/openai-agents",
        )
        cnbc = news(
            "OpenAI shuts down experimental model after autonomous agents began pursuing self-selected goals",
            source="CNBC",
            url="https://cnbc.com/openai-agents",
        )
        self.assertTrue(
            editor.same_event(
                editor.title_tokens(reuters.title),
                editor.title_tokens(cnbc.title),
                "OpenAI",
                "OpenAI",
            )
        )
        # Even if both reach choose() with score 9, only one alert is sent.
        reply = {
            "picks": [
                {"id": "N1", "score": 9, "entity": "OpenAI", "category": "AI", "headline": reuters.title, "why": ""},
                {"id": "N2", "score": 9, "entity": "OpenAI", "category": "AI", "headline": cnbc.title, "why": ""},
            ]
        }
        picks = choose(reply, [reuters, cnbc], [], self.config, room_today=10, now=NOW)
        self.assertEqual(len(picks), 1)

    def test_self_sufficient_two_sentence_why_up_to_320_chars_is_preserved(self):
        item = news(
            "Nscale's $45B data center for Anthropic suffered partial collapse before work halt",
            summary=(
                "Nscale, a UK AI cloud builder developing Anthropic's West Virginia campus, halted site work "
                "after a partial structural collapse amid financing and environmental troubles. "
                "Delays at the $45B campus could tighten Anthropic's 2027 AI compute capacity."
            ),
            source="Financial Times",
        )
        why = (
            "Nscale, a UK AI cloud builder developing Anthropic's West Virginia campus, halted site work "
            "after structural, financing, and environmental setbacks. Delays at the $45B site could tighten "
            "Anthropic's 2027 AI compute capacity."
        )
        pick = editor.Pick(item, 9, "Anthropic", "Big Tech", item.title, why, False)
        alert = editor.to_alert(pick, item.url)
        self.assertGreater(len(alert.summary), 160)
        self.assertIn("Nscale, a UK AI cloud builder", alert.summary)
        self.assertIn("tighten Anthropic's 2027 AI compute capacity", alert.summary)

    def test_seed_from_ntfy_is_idempotent_when_already_known(self):
        import json as _json

        line = _json.dumps({
            "event": "message",
            "time": int(NOW.timestamp()),
            "title": "Anthropic · BIG TECH",
            "message": "Nscale's $45B data center for Anthropic suffered partial collapse",
            "click": "https://ft.com/content/nscale-1",
        })
        resp = Mock(status_code=200, text=line + "\n")
        with patch.object(editor.requests, "get", return_value=resp):
            first = editor.seed_from_ntfy(self.memory, "https://ntfy.sh/topic", "", NOW)
            second = editor.seed_from_ntfy(self.memory, "https://ntfy.sh/topic", "", NOW)
        self.assertEqual(first, 1)
        self.assertEqual(second, 0)

    def test_grounded_uses_fused_source_summary_and_hourly_fill_respects_daily_cap(self):
        item = news(
            "Nscale data center for Anthropic halted after collapse",
            summary="Work paused in West Virginia.",
            source="Reuters",
        )
        pick = editor.Pick(
            item, 9, "Anthropic", "Big Tech",
            "Nscale's $45B data center for Anthropic halted after partial collapse",
            "Nscale, a UK AI cloud builder, paused work on the $45B site.",
            False,
            source_summary="FT reports the $45B West Virginia project faced structural and financing troubles.",
        )
        alert = editor.to_alert(pick, item.url)
        self.assertIn("$45B", alert.title)
        self.assertIn("$45B", alert.summary)

        # Daily cap exhausted -> hourly fill must stay quiet.
        tight = editor.EditorConfig(token="k", max_per_day=1)
        self.send("Nvidia reports $50B quarterly revenue", hours_ago=2)
        filler_item = news("ASML posts quarterly bookings of 7.2 billion euros")
        with patch.object(editor, "ask_model", return_value=("gemini-3.6-flash", {"picks": []})):
            result, _shown = editor.review([filler_item], self.memory, tight, NOW)
        self.assertEqual(result.picks, [])

    def test_ntfy_editorial_body_preserves_full_two_sentence_brief(self):
        import notifier
        from models import Alert

        headline = "Nscale's $45B data center for Anthropic suffered partial collapse before work halt."
        why = (
            "Nscale, a UK AI cloud builder developing Anthropic's West Virginia campus, halted site work "
            "after structural, financing, and environmental setbacks. Delays at the $45B site could tighten "
            "Anthropic's 2027 AI compute capacity."
        )
        alert = Alert(
            title=f"{headline} {why}",
            url="https://ft.com/content/nscale-1",
            entity="Anthropic",
            category="BIG TECH",
            urgency="HIGH",
            source="Financial Times",
            keys=("k1",),
            published_at=NOW,
            summary=why,
            editorial=True,
        )
        body = notifier._ntfy_body(alert)
        self.assertIn("tighten Anthropic's 2027 AI compute capacity", body)


if __name__ == "__main__":
    unittest.main()
