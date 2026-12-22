"""The X timeline reader, and regressions taken from alerts that really went out on 21-22 December 2026."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import bot
import editor
import sources
from config import DEFAULT_ENABLED_ENTITIES, X_TIMELINES, Settings
from editor import EditorConfig, NewsMemory
from filters import official_usage_reset
from models import Candidate

NOW = datetime(2026, 12, 22, 14, 0, tzinfo=timezone.utc)


def snowflake(when, extra=0):
    return str((int(when.timestamp() * 1000) - 1288834974657 << 22) + extra)


def row(handle, text, *, hours_ago=1.0, likes=5000, extra=0, **more):
    post_id = snowflake(NOW - timedelta(hours=hours_ago), extra)
    return {"id": post_id, "text": text, "likes": likes, "author": {"screen_name": handle}, **more}


def post(handle, title, *, role="official", likes=5000, summary="", entity="", hours_ago=1.0):
    return Candidate(
        title=title, url=f"https://x.com/{handle}/status/{snowflake(NOW - timedelta(hours=hours_ago), len(title))}",
        source=f"X @{handle}", kind="social", published_at=NOW - timedelta(hours=hours_ago), summary=summary or title,
        entity=entity, account=handle.lower(), verified=role in {"official", "staff"}, role=role, likes=likes,
    )


def news(title, *, source="Reuters", summary="", hours_ago=1.0):
    return Candidate(
        title=title, url=f"https://example.com/{abs(hash(title))}", source=source, kind="news",
        published_at=NOW - timedelta(hours=hours_ago), summary=summary,
    )


def http_error(status):
    return requests.HTTPError(response=Mock(status_code=status))


class TimelineTests(unittest.TestCase):
    def setUp(self):
        pause = patch.object(sources.time, "sleep")
        pause.start()
        self.addCleanup(pause.stop)
        no_backup = patch.object(sources, "BLUESKY_BACKUPS", {})
        no_backup.start()
        self.addCleanup(no_backup.stop)

    def read(self, rows, handle="OpenAI"):
        return sources._x_timeline_posts({"results": rows}, handle, NOW, 14)

    def test_keeps_original_posts_and_drops_reposts_replies_small_talk_and_old_posts(self):
        rows = [
            row("OpenAI", "Introducing GPT-6.2 Cyber, our best model for finding exploits. https://openai.com/x", extra=1),
            row("someone", "A repost of somebody else's long enough post", extra=2),
            row("OpenAI", "A long enough reply to another person here", extra=3, replying_to={"status": "123"}),
            row("OpenAI", "ok", extra=4),
            row("OpenAI", "A long enough post that almost nobody has liked yet", likes=3, extra=5),
            row("OpenAI", "A long enough post from more than a day ago", hours_ago=30, extra=6),
        ]
        items = self.read(rows)
        self.assertEqual([i.title for i in items], ["Introducing GPT-6.2 Cyber, our best model for finding exploits."])
        self.assertEqual((items[0].role, items[0].likes, items[0].verified, items[0].entity),
                         ("official", 5000, True, "OpenAI"))
        self.assertNotIn("http", items[0].summary)

    def test_joins_a_thread_and_shows_the_quoted_post_and_community_note(self):
        root = row("OpenAI", "Meet our new model family, rolling out today to everyone.",
                   quote={"text": "Quoted words", "author": {"screen_name": "sama"}}, community_note={"text": "Not everyone."})
        second = row("OpenAI", "It costs $0.30 per million input tokens.", extra=9, replying_to={"status": root["id"]})
        items = self.read([second, root])
        self.assertEqual(len(items), 1)
        for part in ("quoting @sama: Quoted words", "$0.30", "community note disputes this: Not everyone."):
            self.assertIn(part, items[0].summary)

    def test_a_reply_loop_does_not_hang(self):
        first = row("OpenAI", "A long enough post in a broken thread loop", extra=1)
        first["replying_to"] = {"status": first["id"]}
        self.assertEqual(self.read([first]), [])

    def test_tracker_posts_are_not_verified(self):
        items = self.read([row("testingcatalog", "claude-opus-5-6 was added to Claude Code 2.1.354")], "testingcatalog")
        self.assertEqual((items[0].role, items[0].verified), ("tracker", False))

    def embed_page(self, handle, text):
        tweet = {
            "id_str": snowflake(NOW - timedelta(hours=1)), "full_text": text, "favorite_count": 9000,
            "user": {"screen_name": handle},
        }
        data = {"props": {"pageProps": {"timeline": {"entries": [{"content": {"tweet": tweet}}]}}}}
        return Mock(text=f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>')

    def test_api_outage_falls_back_to_the_embed_feed(self):
        def get(url, _timeout):
            if "fxtwitter" in url:
                raise http_error(500)
            return self.embed_page(url.rsplit("/", 1)[1], "Introducing a new model &amp; a new plan for everyone")
        with patch.object(sources, "_get", side_effect=get):
            items = sources.fetch_x_timelines(NOW, accounts=("OpenAI", "sama"), timeout=5)
        self.assertEqual({i.account for i in items}, {"openai", "sama"})
        self.assertIn("model & a new plan", items[0].title)

    def test_embed_feed_stops_at_the_first_refusal_and_reads_labs_first(self):
        calls = []

        def get(url, _timeout):
            if "fxtwitter" in url:
                raise http_error(500)
            calls.append(url.rsplit("/", 1)[1])
            if len(calls) == 2:
                raise http_error(429)
            return self.embed_page(calls[-1], "Introducing a new model and a new plan for everyone")
        with patch.object(sources, "_get", side_effect=get):
            items = sources.fetch_x_timelines(NOW, accounts=("karpathy", "sama", "OpenAI"), timeout=5)
        self.assertEqual(calls, ["OpenAI", "sama"])
        self.assertEqual(len(items), 1)

    def test_a_dead_api_is_not_asked_for_every_account(self):
        with patch.object(sources, "_get", side_effect=http_error(500)) as get, \
                self.assertRaises(requests.HTTPError):
            sources.fetch_x_timelines(NOW, accounts=tuple(X_TIMELINES), timeout=5)
        api_calls = sum("fxtwitter" in call.args[0] for call in get.call_args_list)
        self.assertEqual(api_calls, 2 * len(X_TIMELINES))  # two rounds, then the embed feed

    def test_a_flaky_api_is_retried_until_the_account_answers(self):
        tries = {}

        def get(url, _timeout):
            handle = url.split("/profile/")[1].split("/")[0]
            tries[handle] = tries.get(handle, 0) + 1
            if handle == "arena" and tries[handle] < 3:
                raise http_error(404)
            good = Mock()
            good.json.return_value = {"results": [row(handle, "A new model is rolling out to everyone today")]}
            return good
        with patch.object(sources, "_get", side_effect=get):
            items = sources.fetch_x_timelines(NOW, accounts=("OpenAI", "claudeai", "arena"), timeout=5)
        self.assertEqual(len(items), 3)
        self.assertEqual(tries["OpenAI"], 1)

    def test_source_is_wired_in_and_respects_a_narrowed_watchlist(self):
        self.assertIn("X timelines", dict(sources.get_sources(Settings())))
        feed = dict(sources.get_sources(Settings(enabled_entities=("Nvidia",))))["X timelines"]
        self.assertIn("nvidia", feed.keywords["accounts"])
        self.assertNotIn("OpenAI", feed.keywords["accounts"])
        for entity, role, likes in X_TIMELINES.values():
            self.assertIn(role, sources._X_ROLE_ORDER)
            self.assertGreater(likes, 0)
            self.assertTrue(not entity or entity in DEFAULT_ENABLED_ENTITIES or entity in {"xAI", "Mistral AI"})


class WireTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.memory = NewsMemory(Path(folder.name) / "state.sqlite3")
        self.addCleanup(self.memory.db.close)
        self.config = EditorConfig(token="t")

    def review(self, items, picks=(), model="gemini-3.8-flash"):
        with patch.object(editor, "ask_model", return_value=(model, {"picks": list(picks)})) as ask:
            result, shown = editor.review(items, self.memory, self.config, NOW)
        return result, shown, ask

    def test_posts_keep_their_seats_when_news_fills_the_slate(self):
        crowd = [news(f"Company{n} reports ${n + 1}.5 billion revenue in region{n} quarter{n}") for n in range(130)]
        item = post("MistralAI", "Introducing Voxtral 3.1, multilingual transcription and speech models")
        _result, shown, ask = self.review([*crowd, item])
        self.assertIn(item, shown)
        self.assertIn("[X @MistralAI, official, 5000 likes]", ask.call_args.args[2])

    def test_one_account_cannot_fill_the_post_seats(self):
        words = "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima".split()
        items = [post("kimmonismus", f"{w}{w} {w}one {w}two {w}three {w}four", role="tracker") for w in words]
        self.assertEqual(len(editor._x_slate(items)), editor.X_PROMPT_PER_ACCOUNT)

    def test_an_official_post_beats_a_low_tier_rewrite(self):
        text = "Introducing Claude Opus 5.6 and Claude Sonnet 5.6, two much more intelligent models"
        official = post("claudeai", text, entity="Anthropic")
        rewrite = news(text, source="Benzinga")
        _result, shown, _ask = self.review([rewrite, official])
        self.assertEqual(shown, [official])

    def test_leaks_are_always_labelled(self):
        item = post("synthwavedd", "claude-opus-5-6 has been added to Claude Code 2.1.354", role="tracker")
        result, _shown, _ask = self.review([item], [{
            "id": "N1", "score": 8, "entity": "Anthropic", "category": "Leak",
            "headline": "Claude Opus 5.6 model ID appears in Claude Code 2.1.354", "why": ""}])
        self.assertTrue(result.picks[0].headline.startswith("Leak: "))

    def test_two_different_stories_about_a_lab_can_run_a_few_hours_apart(self):
        old = post("claudeai", "Introducing Claude Opus 5.6 and Claude Sonnet 5.6", entity="Anthropic", hours_ago=4)
        row_id = self.memory.begin_send(old.title, old, "Anthropic", old.url, NOW - timedelta(hours=4))
        self.memory.finish_send(row_id, "sent")
        item = post("ClaudeDevs", "You get up to 2x usage until Jan 3 on eligible plans", entity="Anthropic")
        reply = [{"id": "N1", "score": 8, "entity": "Anthropic", "category": "Limits",
                  "headline": "Claude usage doubled until Jan 3 on paid plans", "why": ""}]
        result, _shown, _ask = self.review([item], reply)
        self.assertEqual(len(result.picks), 1)

    def test_a_lab_launch_post_still_goes_out_when_every_model_is_down(self):
        items = [
            post("claudeai", "Introducing Claude Opus 5.6 and Claude Sonnet 5.6, two models", entity="Anthropic", likes=90000),
            post("kimmonismus", "Opus 5.6 is the best model ever released, holy cow", role="tracker", likes=90000),
        ]
        with patch.object(editor, "ask_model", side_effect=editor.ModelUnavailable("HTTP 503")):
            result, _shown = editor.review(items, self.memory, self.config, NOW)
        self.assertEqual([p.candidate for p in result.picks], items[:1])

    def test_the_filler_never_sends_the_junk_it_sent_before(self):
        junk = [
            news("HMRC reprimanded for data breach affecting 8.5mn people", source="Financial Times"),
            news("Capital One to buy Cars.com for about $993 million", source="CNBC"),
            news("SEC Charges Broad Street Capital Markets, Its CEO, and Head Trader in $68 Million Fraud Scheme",
                 source="SEC Press Releases"),
            news("Anthropic and Opus 5.6 safeguards block researching your own family tree", source="Hacker News"),
            news("Renegade modder unlocks an NVIDIA A30X to double the GPU core count using a $5 Raspberry Pi",
                 source="Tom's Hardware"),
            news("Wall St closes higher for fourth straight day as Alphabet, Meta climb"),
            news("BOJ to raise rates to 2.0% next year then pause, ex-central bank policymaker says"),
            news("SpaceX Starts Trump Account Gift That May Top $20 Billion", source="Bloomberg"),
            news("The U.S. Congress has approved stricter export controls on AI chips following the Nvidia scandal",
                 source="oninvest"),
        ]
        for item in junk:
            with self.subTest(item.title):
                result, _shown, _ask = self.review([item])
                self.assertEqual(result.picks, [])

    def test_one_vote_filed_under_two_names_is_one_event(self):
        left = editor.title_tokens("House Votes 331-0 to Restrict Chip Exports After Nvidia Scandal")
        right = editor.title_tokens("The U.S. Congress has approved stricter export controls on AI chips following the Nvidia scandal")
        self.assertTrue(editor.same_event(left, right, "US Senate", "Nvidia"))
        other = editor.title_tokens("Nvidia raises its quarterly revenue forecast on strong AI chip demand")
        self.assertFalse(editor.same_event(left, other, "US Senate", "Nvidia"))

    def test_a_long_brief_ends_on_a_finished_sentence(self):
        first = "Major Chinese tech giants have pledged massive purchase commitments for Intel's AI processors, seizing an opening left by Nvidia."
        long = f"{first} " + "For global semiconductor markets, the deal shifts supply dynamics in " + "a very long way " * 20
        self.assertEqual(editor._whole_sentences(long, 320), first)
        self.assertEqual(editor._whole_sentences("A short finished brief.", 320), "A short finished brief.")
        cut = "OpenAI is letting select groups use its unreleased models as quickly as possible.With Voyager, OpenAI will…"
        self.assertEqual(editor._whole_sentences(cut, 320),
                         "OpenAI is letting select groups use its unreleased models as quickly as possible.")
        us = "The bill bars exports from the U.S. and its allies " + "without any further delay at all " * 12
        self.assertNotRegex(editor._whole_sentences(us, 320), r"U\.S\.$")

    def test_an_author_bio_is_never_the_brief(self):
        bio = ("Zak Killian is a freelance contributor to Tom's Hardware who has also written for HotHardware and Tech Report. "
               "Ever since typing in games from magazines on his family's Atari, Zak has been fascinated with computers.")
        self.assertEqual(editor._fallback_why("Modder unlocks an NVIDIA A30X", bio), "")
        self.assertEqual(editor._clean_why("Modder unlocks an NVIDIA A30X", bio), "")

    def test_a_blank_brief_for_a_post_uses_clean_sentences(self):
        item = post(
            "testingcatalog", "KIMI 🔥: K3.2 Flash is rolling out today in Kimi Work, Kimi Code, and Kimi apps.", role="tracker",
            summary=("KIMI 🔥: K3.2 Flash is rolling out today in Kimi Work, Kimi Code, and Kimi apps. > It beats DeepSeek-V4.1-Flash "
                     "on 29 of 33 benchmarks at planned API pricing of $0.30/$1.20 per 1M tokens. We love it so much, try it now! "
                     "Open weights soon 👀 [quoting @Kimi_Moonshot: Meet Kimi K3.2 Flash]"))
        pick = editor.Pick(item, 9, "Moonshot AI", "Model", "Moonshot releases Kimi K3.2 Flash", "", False)
        alert = editor.to_alert(pick, item.url)
        self.assertIn("It beats DeepSeek-V4.1-Flash on 29 of 33 benchmarks", alert.summary)
        for unwanted in ("🔥", "👀", "KIMI :", "KIMI:", "quoting", "We love"):
            self.assertNotIn(unwanted, alert.summary)

    def test_a_small_model_is_asked_last_and_keeps_its_turn(self):
        config = EditorConfig(token="k", models=("gemini-flash-lite-latest", "gemini-a", "gemini-b", "gemini-c", "gemini-d"),
                              auto_models=False)
        clock = [0.0]
        asked = []

        def slow(url, **kwargs):
            model = url.rsplit("/", 1)[1].split(":")[0]
            asked.append(model)
            if "lite" in model:
                good = Mock(status_code=200)
                good.json.return_value = {"candidates": [{"content": {"parts": [{"text": '{"picks": []}'}]}}]}
                return good
            clock[0] += kwargs["timeout"]
            raise requests.ReadTimeout()
        with patch.object(editor.time, "monotonic", side_effect=lambda: clock[0]), patch.object(editor.time, "sleep"), \
                patch.object(editor.requests, "post", side_effect=slow):
            model, _reply = editor.ask_model(config, "s", "u")
        self.assertEqual(model, "gemini-flash-lite-latest")
        self.assertGreaterEqual(len(asked), 4)
        self.assertLess(clock[0], editor.MODEL_TIME_BUDGET)

    def test_a_busy_full_model_is_asked_again_before_the_small_one(self):
        config = EditorConfig(token="k", models=("gemini-a", "gemini-b", "gemini-flash-lite-latest"), auto_models=False)
        good = Mock(status_code=200)
        good.json.return_value = {"candidates": [{"content": {"parts": [{"text": '{"picks": []}'}]}}]}
        busy = Mock(status_code=503)
        with patch.object(editor.time, "sleep"), \
                patch.object(editor.requests, "post", side_effect=[busy, busy, Mock(status_code=429), good]) as post:
            self.assertEqual(editor.ask_model(config, "s", "u")[0], "gemini-a")
        self.assertEqual(post.call_count, 4)

    def test_quota_log_names_the_limit_and_nothing_else(self):
        reply = Mock()
        reply.json.return_value = {"error": {"message": "secret text", "details": [
            {"violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier", "quotaValue": "20"}]}]}}
        self.assertEqual(editor._quota_names(reply), "GenerateRequestsPerDayPerProjectPerModel-FreeTier (limit 20)")
        reply.json.return_value = {"error": {"message": "secret text"}}
        self.assertEqual(editor._quota_names(reply), "unnamed limit")

    def test_a_spent_gemini_quota_moves_on_without_waiting(self):
        config = EditorConfig(token="k", models=("gemini-a", "gemini-b"), auto_models=False)
        good = Mock(status_code=200)
        good.json.return_value = {"candidates": [{"content": {"parts": [{"text": '{"picks": []}'}]}}]}
        with patch.object(editor.time, "sleep") as sleep, \
                patch.object(editor.requests, "post", side_effect=[Mock(status_code=429), good]):
            self.assertEqual(editor.ask_model(config, "s", "u")[0], "gemini-b")
        sleep.assert_not_called()


class ReviewFixTests(unittest.TestCase):
    def same(self, left, left_entity, right, right_entity):
        return editor.same_event(editor.title_tokens(left), editor.title_tokens(right), left_entity, right_entity)

    def test_the_same_news_at_two_companies_is_two_stories(self):
        for left, left_entity, right, right_entity in (
            ("OpenAI resets weekly usage limits for all paid plans", "OpenAI",
             "Anthropic resets weekly usage limits for all paid plans", "Anthropic"),
            ("Micron reports Q1 revenue of $13B, above estimates on AI demand", "Micron",
             "SanDisk reports Q1 revenue of $3B, above estimates on AI demand", "SanDisk"),
        ):
            self.assertFalse(self.same(left, left_entity, right, right_entity))

    def test_one_event_named_from_both_sides_is_still_one_story(self):
        self.assertTrue(self.same(
            "Nvidia agrees to buy Groq rival from Intel for $20 billion", "Nvidia",
            "Intel agrees to sell Groq rival to Nvidia for $20 billion", "Intel",
        ))

    def test_a_reset_at_one_lab_does_not_hide_a_reset_at_another(self):
        def reset(name, entity):
            return Candidate(
                title=f"We have reset {name} usage limits for all paid plans today", url=f"https://x.com/{name}/status/1",
                source=f"X @{name}", kind="social", published_at=NOW, entity=entity, verified=True, role="official",
            )
        first, second = reset("Codex", "OpenAI"), reset("Claude", "Anthropic")
        if not (editor.is_official_reset_notice(first) and editor.is_official_reset_notice(second)):
            self.fail("both posts should read as official resets")
        self.assertEqual(len(editor._carry_official_resets([first, second], [], [])), 2)

    def test_short_lab_names_count_as_the_lab(self):
        for name in ("Moonshot", "Zhipu", "Z.ai", "Mistral", "Gemini", "Codex", "Claude Code"):
            self.assertIn(editor._canonical_entity(name), editor.AI_LABS)

    def test_software_and_supply_facts_are_not_author_bios(self):
        for text in (
            "Cursor is an AI code editor for developers, and it now runs agents in the cloud.",
            "Micron and SK Hynix said they cover 80% of HBM demand through contracts signed for 2027.",
            "The company said they are covering the cost of the recall for customers.",
        ):
            self.assertIsNone(sources.AUTHOR_BIO_RE.search(text), text)
        for text in (
            "Zak Killian is a freelance contributor to Tom's Hardware.", "She covers chips for Reuters.",
            "Jane Doe is a senior technology editor at Example News.", "He has also written for HotHardware.",
        ):
            self.assertIsNotNone(sources.AUTHOR_BIO_RE.search(text), text)

    def test_an_event_post_is_not_a_launch(self):
        def post(title):
            return Candidate(
                title=title, url="https://x.com/OpenAI/status/1", source="X @OpenAI", kind="social",
                published_at=NOW, entity="OpenAI", verified=True, role="official", likes=9000,
            )
        self.assertTrue(editor.is_official_launch_post(post("Introducing GPT-6, our most capable model")))
        for title in ("Meet the team behind GPT-6", "Tickets for the Gemini 3 hackathon are now available"):
            self.assertFalse(editor.is_official_launch_post(post(title)), title)

    def test_a_slow_api_still_leaves_time_for_the_embed_feed(self):
        clock = [0.0]
        embeds = []

        def get(url, _timeout):
            if "syndication" in url:
                embeds.append(url)
                clock[0] += 0.5
                raise requests.ConnectionError("down")
            clock[0] += 10.0
            raise requests.ConnectTimeout("slow")

        def sleep(seconds):
            clock[0] += seconds

        with patch.object(sources.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(sources.time, "sleep", side_effect=sleep), patch.object(sources, "_get", side_effect=get), \
                patch.object(sources, "BLUESKY_BACKUPS", {}), \
                patch.object(sources, "X_TIMELINE_WORKERS", 1), self.assertRaises(requests.RequestException):
            sources.fetch_x_timelines(NOW, accounts=tuple(X_TIMELINES)[:8], timeout=10)
        self.assertTrue(embeds)

    def test_links_that_differ_only_by_page_id_or_changelog_anchor_are_different_pages(self):
        notes = "https://platform.claude.com/docs/en/release-notes/overview"
        self.assertNotEqual(editor.url_key(notes + "#december-21"), editor.url_key(notes + "#december-22"))
        news = "https://news.ycombinator.com/item?id="
        self.assertNotEqual(editor.url_key(news + "1"), editor.url_key(news + "2"))
        story = "https://www.wsj.com/tech/ai/story-1"
        self.assertEqual(editor.url_key(story + "?mod=rss_Technology#comments"), editor.url_key(story + "/"))

    def test_a_new_release_note_is_read_after_an_older_one_was_judged(self):
        def note(title, anchor):
            return Candidate(
                title=title, url=f"https://platform.claude.com/docs/en/release-notes/overview#{anchor}",
                source="Anthropic Release Notes", kind="official", published_at=NOW, entity="Anthropic", verified=True,
            )
        with tempfile.TemporaryDirectory() as folder, NewsMemory(Path(folder) / "s.sqlite3") as memory:
            memory.mark_screened(editor.candidate_keys(note("Claude Opus is now available on the API", "a")), NOW)
            fresh = note("Anthropic launches computer use for Claude in general availability", "b")
            self.assertEqual(editor.fresh_candidates([fresh], memory, NOW, 12), [fresh])

    def test_a_second_reset_days_later_is_sent_but_an_echo_is_not(self):
        def reset(number, posted):
            return Candidate(
                title="We have reset Codex usage limits for all paid plans",
                url=f"https://x.com/thsottiaux/status/{number}", source="X @thsottiaux", kind="social",
                published_at=posted, entity="OpenAI", verified=True, role="staff", likes=9000,
            )
        for hours, expected in ((50, 1), (6, 0)):
            sent_at = NOW - timedelta(hours=hours)
            with tempfile.TemporaryDirectory() as folder, NewsMemory(Path(folder) / "s.sqlite3") as memory:
                old = reset(1, sent_at)
                row = memory.begin_send("OpenAI resets Codex usage limits for all paid plans", old, "OpenAI", old.url, sent_at)
                memory.finish_send(row, "sent")
                memory.mark_screened(editor.candidate_keys(old), sent_at)
                new = reset(2, NOW - timedelta(minutes=20))
                self.assertEqual(len(editor.fresh_candidates([new], memory, NOW, 12)), expected)
                self.assertEqual(len(editor._carry_official_resets([new], [], memory.recent(NOW, 72))), expected)
                self.assertEqual(editor.fresh_candidates([old], memory, NOW, 72), [])

    def test_a_corrected_leak_headline_keeps_its_label(self):
        post = Candidate(
            title="TestingCatalog finds a claude-opus-6 model ID in Claude Code", url="https://x.com/t/status/1",
            source="X @t", kind="social", published_at=NOW, entity="Anthropic", role="tracker",
        )
        pick = editor.Pick(post, 8, "Anthropic", "Leak", "Leak: claude-opus-7 ID found in Claude Code 9.9", "", False, "")
        self.assertTrue(editor.to_alert(pick, post.url).title.startswith("Leak: TestingCatalog"))

    def test_common_ways_to_announce_a_reset_are_recognised(self):
        for text in (
            "I just reset everyone's Codex limits. Enjoy!", "All Gemini quotas in Antigravity have been reset",
            "Usage has been reset for all Claude Code users", "Just hit the reset button on usage limits for everyone",
            "We've reset Codex rate limits for everyone.",
        ):
            self.assertTrue(official_usage_reset(text), text)
        for text in ("Your limits reset every 5 hours.", "When do my limits reset?", "I can't reset your limits, sorry."):
            self.assertFalse(official_usage_reset(text), text)


class FeedReachTests(unittest.TestCase):
    def test_every_google_news_search_fits_the_word_limit_and_keeps_its_time_limit(self):
        groups = [(query, sources.NEWS_GROUP_TRIGGERS[name], "") for name, query in sources.NEWS_GROUPS.items()]
        groups += [(" OR ".join(q for _, q in entries), "", "reuters.com") for _, entries in sources.REUTERS_NEWS_GROUPS]
        groups += [
            (" OR ".join(q for _, q in entries), terms, "")
            for _, entries, terms in (*sources.COMPANY_CATALYST_NEWS_GROUPS, *sources.MACRO_AND_VOICE_NEWS_GROUPS)
        ]
        for query, terms, site in groups:
            searches = sources._gnews_searches(query, terms, site)
            for search in searches:
                self.assertLessEqual(sources._gnews_words(search), 32, search)
                self.assertTrue(search.startswith("when:1d "), search)
            for name in query.split(" OR "):
                self.assertTrue(any(name in search for search in searches), name)

    def test_one_failed_search_does_not_lose_the_rest_of_the_group(self):
        story = Candidate(title="Micron raises DRAM prices", url="https://a.example/1", source="Reuters", kind="news", published_at=NOW)
        query = " OR ".join(f'"Company Number {index}"' for index in range(12))
        self.assertGreater(len(sources._gnews_searches(query)), 1)
        with patch.object(sources, "_gnews_get", side_effect=[requests.Timeout("slow")] + [Mock()] * 9), \
                patch.object(sources, "_rss_candidates", return_value=[story]):
            self.assertEqual(sources.fetch_google_news(NOW, group="g", query=query, timeout=2), [story])
        with patch.object(sources, "_gnews_get", side_effect=requests.Timeout("slow")), self.assertRaises(requests.Timeout):
            sources.fetch_google_news(NOW, group="g", query=query, timeout=2)

    def test_a_date_only_launch_is_still_fresh_that_evening(self):
        evening = datetime(2026, 12, 21, 21, 0, tzinfo=timezone.utc)
        launch = Candidate(
            title="Introducing Claude Opus 5.6", url="https://a.example/opus", source="Anthropic News", kind="official",
            published_at=datetime(2026, 12, 21, tzinfo=timezone.utc),
        )
        self.assertEqual(sources._with_day_end(launch, evening).published_at, evening)
        two_days_on = sources._with_day_end(launch, evening + timedelta(days=2)).published_at
        self.assertEqual(two_days_on, datetime(2026, 12, 22, tzinfo=timezone.utc))
        timed = Candidate(title="t", url="u", source="OpenAI News", kind="official", published_at=evening - timedelta(hours=3))
        self.assertIs(sources._with_day_end(timed, evening), timed)

    def test_price_pages_sales_and_previews_cannot_fill_a_quiet_hour(self):
        def story(title, source="Reuters"):
            return Candidate(title=title, url="https://a.example/1", source=source, kind="news", published_at=NOW)
        for title in (
            "DIREXION DAILY ANTHROPIC BEAR 2X ETF (ANTD.OQ)", "SavvyLong 2X META ETF (METU.TO)",
            "Amazon is now knocking more than 80 percent off select streaming services",
            "ECB likely to raise rates again at start of the de Cos era",
            "What US chip export controls will mean for Nvidia and the world",
        ):
            self.assertFalse(editor._hourly_fill_ok(story(title), [], None), title)
        self.assertTrue(editor._hourly_fill_ok(story("Micron raises revenue guidance to $18.7 billion"), [], None))


class FreeModelTests(unittest.TestCase):
    LISTED = (
        "gemini-flash-latest", "gemini-flash-lite-latest", "gemini-2.5-flash", "gemini-3-flash-preview", "gemini-3.1-flash-lite",
        "gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.7-flash", "gemini-3.8-flash",
        "gemini-3.1-flash-image", "gemini-4-carbon", "gemini-4-hydrogen", "gemini-4-neon", "gemini-4-helium", "gemma-4-31b-it",
    )

    def ask(self, answer):
        listing = Mock(status_code=200)
        listing.json.return_value = {"models": [{"name": f"models/{name}"} for name in self.LISTED]}
        asked = []

        def post(url, **_kwargs):
            asked.append(url.rsplit("/", 1)[1].split(":")[0])
            return answer(asked[-1])

        with patch.object(editor.requests, "get", return_value=listing), patch.object(editor.requests, "post", side_effect=post), \
                patch.object(editor.time, "sleep") as sleep:
            model, _reply = editor.ask_model(EditorConfig(token="t"), "s", "u")
        return model, asked, sleep.call_count

    @staticmethod
    def good():
        reply = Mock(status_code=200)
        reply.json.return_value = {"candidates": [{"content": {"parts": [{"text": '{"picks": []}'}]}}]}
        return reply

    def test_gemini_4_models_are_asked_before_older_ones_and_the_small_ones_last(self):
        spent = Mock(status_code=429)
        spent.json.return_value = {}
        model, asked, _ = self.ask(lambda name: self.good() if "lite" in name else spent)
        self.assertEqual(asked[:3], ["gemini-4-hydrogen", "gemini-4-helium", "gemini-3.8-flash"])
        self.assertEqual(model, "gemini-3.5-flash-lite")
        for name in asked:
            self.assertFalse(name.endswith("-latest") or "2.5" in name or "carbon" in name or "image" in name, name)

    def test_an_overloaded_model_hands_over_at_once(self):
        model, asked, sleeps = self.ask(lambda name: Mock(status_code=503) if name == "gemini-4-hydrogen" else self.good())
        self.assertEqual((model, asked, sleeps), ("gemini-4-helium", ["gemini-4-hydrogen", "gemini-4-helium"], 0))


class ArticleDetailTests(unittest.TestCase):
    def pick(self, summary="", why=""):
        story = Candidate(
            title="Texas approves Amazon-Vistra nuclear deal", url="https://news.google.com/rss/articles/abc", source="Utility Dive",
            kind="news", published_at=NOW, summary=summary, entity="Amazon",
        )
        return editor.Pick(story, 8, "Amazon", "Deal", "Texas approves Amazon-Vistra nuclear deal", why, False, "")

    def test_a_bare_headline_gets_the_articles_opening(self):
        lead = "Regulators cleared Vistra to supply a new Amazon data center directly from its Comanche Peak plant."
        with patch.object(bot, "_editor_link", return_value="https://utility.example/story"), \
                patch.object(sources, "fetch_article_context", return_value=lead):
            pick = bot._with_article_detail(self.pick(), 1.0)
        self.assertIn("Comanche Peak", editor.to_alert(pick, pick.candidate.url).title)

    def test_nothing_is_fetched_when_there_is_a_brief_or_the_link_stays_closed(self):
        with patch.object(bot, "_editor_link", side_effect=lambda url: url), \
                patch.object(sources, "fetch_article_context") as fetch:
            bare = self.pick()
            self.assertIs(bot._with_article_detail(bare, 1.0), bare)
            done = self.pick(why="It powers a new data center.")
            self.assertIs(bot._with_article_detail(done, 1.0), done)
        fetch.assert_not_called()

    def test_stock_price_pages_are_not_news(self):
        def reason(title):
            return editor.editor_junk_reason(Candidate(title=title, url="https://a.example/1", source="Reuters", kind="news", published_at=NOW))
        self.assertTrue(reason("DIREXION DAILY ANTHROPIC BEAR 2X ETF (ANTD.OQ) | Stock Price & Latest News"))
        self.assertTrue(reason("SavvyLong 2X META ETF (METU.TO)"))
        self.assertFalse(reason("Micron (MU.O) raises revenue guidance to $18.7 billion"))


class BlueskyBackupTests(unittest.TestCase):
    TEXT = "Reset landing tomorrow for all paid Codex plans, thanks for the patience."

    def row(self, name, key="abc1", text=TEXT, posted=NOW - timedelta(hours=1), **extra):
        return {"post": {
            "uri": f"at://did:plc:x/app.bsky.feed.post/{key}", "author": {"handle": name},
            "indexedAt": posted.isoformat().replace("+00:00", "Z"), "record": {"text": text},
        }, **extra}

    def test_a_copy_is_read_when_x_fails_and_never_speaks_as_the_company(self):
        name = sources.BLUESKY_BACKUPS["thsottiaux"][0]

        def get(url, _timeout, params=None):
            if "bsky.app" in url:
                self.assertEqual(params["actor"], name)
                return Mock(json=Mock(return_value={"feed": [self.row(name)]}))
            raise requests.ConnectionError("down")

        with patch.object(sources.time, "sleep"), patch.object(sources, "_get", side_effect=get):
            item, = sources.fetch_x_timelines(NOW, accounts=("thsottiaux",), timeout=5)
        self.assertEqual((item.role, item.verified, item.entity), ("copy", False, "OpenAI"))
        self.assertEqual(item.url, f"https://bsky.app/profile/{name}/post/abc1")
        self.assertFalse(editor.is_official_reset_notice(item))
        self.assertFalse(editor.is_official_launch_post(item))
        self.assertIn("[Copy of X @thsottiaux, copy]", editor.build_user_prompt([item], [], NOW))

    def test_reposts_replies_old_posts_and_other_authors_are_dropped(self):
        name = sources.BLUESKY_BACKUPS["testingcatalog"][0]
        reply = self.row(name, "r1")
        reply["post"]["record"]["reply"] = {"root": {}}
        rows = [
            self.row(name, "ok"), self.row(name, "rp", reason={"by": "x"}), reply, self.row("fake.example", "fk"),
            self.row(name, "old", posted=NOW - timedelta(days=2)), self.row(name, "rt", text="RT @someone: " + self.TEXT),
        ]
        items = sources._bluesky_posts({"feed": rows}, "testingcatalog", NOW, 14)
        self.assertEqual([(item.external_id, item.role) for item in items], [("bsky:ok", "tracker")])

    def test_every_backup_belongs_to_a_followed_account(self):
        self.assertLessEqual(set(sources.BLUESKY_BACKUPS), set(X_TIMELINES))


class OldResultTests(unittest.TestCase):
    def reason(self, title, day):
        return editor.editor_junk_reason(Candidate(
            title=title, url="https://a.example/1", source="scanx.trade", kind="news", published_at=day, entity="Marksans Pharma",
        ))

    def test_a_re_dated_result_page_is_old_news_but_a_timely_one_is_not(self):
        title = "Marksans Pharma Q2FY27 Results: Revenue hits record \u20b9940 crore, EBITDA up 48%"
        self.assertEqual(self.reason(title, NOW), "old quarterly result")
        self.assertEqual(self.reason(title, datetime(2026, 11, 4, tzinfo=timezone.utc)), "")
        self.assertEqual(self.reason("Marksans Pharma Q3 FY27 results: profit rises 20%", datetime(2027, 2, 10, tzinfo=timezone.utc)), "")
        self.assertEqual(self.reason("Marksans Pharma Q4FY26 results: revenue rises 20%", datetime(2026, 5, 28, tzinfo=timezone.utc)), "")

    def test_us_companies_with_their_own_fiscal_years_are_left_alone(self):
        self.assertEqual(self.reason("Micron reports Q1 FY27 revenue of $18.7 billion, above estimates", NOW), "")


if __name__ == "__main__":
    unittest.main()
