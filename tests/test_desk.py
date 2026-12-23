"""The desk check, tested on stories that were wrongly sent on 22-23 December 2026."""

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import desk
import editor
from desk import Evidence, Report
from models import Candidate

NOW = datetime(2026, 12, 23, 6, 12, tzinfo=timezone.utc)


def pick(headline, *, source="Reuters", why="", category="AI", entity="OpenAI", role="", summary="", update=False):
    item = Candidate(title=headline, url="https://example.com/a", source=source, summary=summary,
                     published_at=NOW - timedelta(hours=1), kind="social" if role else "news", role=role, entity=entity)
    return editor.Pick(item, 8, entity, category, headline, why, update)


def seen(days, title, source="Reuters"):
    return Report(NOW - timedelta(days=days), source, title)


def ruling(**more):
    return {"id": "P1", "keep": True, "first_reported": "2026-12-23", "headline": "", "why": "", **more}


class DeskRulesTests(unittest.TestCase):
    CODEX = "OpenAI doubles ChatGPT Pro Work and Codex usage limits for Pro 100 and Pro 500 plans"

    def test_a_rerun_of_an_old_story_is_dropped_even_without_a_model(self):
        for headline, old in (
            (self.CODEX, "OpenAI doubles ChatGPT Pro usage limits and brings Work features to Chat"),
            ("Marksans Pharma Q2FY27 revenue hits a record ₹940 crore as EBITDA jumps 48%",
             "Marksans Pharma Q2FY27 Results: Revenue hits record ₹940 crore, EBITDA up 48%"),
            ("Google launches Antigravity app on Android, iPhone, and iPad", "Google releases Antigravity app on Android and iPhone"),
        ):
            story, reason = desk.rule_on(pick(headline), None, Evidence([seen(2, old)]), NOW)
            self.assertIsNone(story, headline)
            self.assertIn("stale", reason)

    def test_same_day_coverage_and_other_figures_are_not_old(self):
        sandisk = pick("SanDisk shares fall 7.5% to $84.95 after chip export bill", entity="SanDisk")
        self.assertFalse(desk.already_old(sandisk, Evidence([seen(0.5, "SanDisk shares fall 7.5% to $84.95 on chip export bill")]), NOW))
        self.assertFalse(desk.already_old(sandisk, Evidence([seen(9, "SanDisk shares fall 11% after chip export bill")]), NOW))
        plan = [seen(9, "SanDisk shares could fall to $84.95 after chip export bill")]
        self.assertFalse(desk.already_old(sandisk, Evidence(plan), NOW))

    def test_the_models_date_decides_when_the_wording_differs(self):
        hynix = pick("SK Hynix drops $45 billion US NAND fab plan amid market and trade uncertainty", source="EE Times Asia")
        facts = Evidence([seen(19, "SK Hynix drops plans for $45 billion chip factory in New York")])
        story, reason = desk.rule_on(hynix, ruling(first_reported="2026-12-04"), facts, NOW)
        self.assertIsNone(story)
        self.assertIn("2026-12-04", reason)

    def test_yesterday_is_fresh_and_the_day_before_is_not(self):
        story = pick("Nvidia launches a new chip", why="It ships in March.")
        late = NOW.replace(hour=20)
        self.assertIsNotNone(desk.rule_on(story, ruling(first_reported="2026-12-22"), Evidence(), late)[0])
        self.assertIsNone(desk.rule_on(story, ruling(first_reported="2026-12-21"), Evidence(), late)[0])

    def test_a_small_site_alone_is_not_enough(self):
        story = pick("OpenAI mandates safety approvals for inference jobs", source="Some Crypto Blogger", why="A reason.")
        self.assertIsNone(desk.rule_on(story, ruling(), Evidence(), NOW)[0])
        backed = Evidence([seen(0.2, "OpenAI mandates safety approvals for jobs", "Bloomberg.com")])
        self.assertIsNotNone(desk.rule_on(story, ruling(), backed, NOW)[0])
        old = Evidence([seen(9, "OpenAI mandates safety approvals for jobs", "Bloomberg.com")])
        self.assertFalse(desk.trusted(story, old, NOW))

    def test_a_name_that_only_contains_blog_or_official_is_not_a_wire(self):
        self.assertFalse(editor.TIER1.search("Crypto Bloggers Daily"))
        self.assertTrue(editor.TIER1.search("OpenAI Blog"))

    def test_off_topic_is_dropped_but_an_official_reset_is_not(self):
        self.assertIsNone(desk.rule_on(pick("SpaceX lands Starship"), ruling(keep=False, reason="off-topic"), Evidence(), NOW)[0])
        self.assertIsNone(desk.rule_on(pick("SpaceX lands Starship"), ruling(keep="false"), Evidence(), NOW)[0])
        reset = pick("We have reset Codex usage limits for all plans", role="official", why="All plans.")
        with patch.object(editor, "is_official_reset_notice", return_value=True):
            self.assertIsNotNone(desk.rule_on(reset, ruling(keep=False), Evidence(), NOW)[0])

    def test_the_rewrite_is_used_only_when_its_numbers_are_in_the_material(self):
        story = pick("S&P cuts Nvidia's credit rating as shares fall 4%", why="Old brief.", category="Earnings")
        facts = Evidence(article="S&P Global lowered Nvidia to AA- from AA, citing export controls. The outlook is negative. Shares fell 4%.")
        good = ruling(headline="S&P cuts Nvidia's credit rating to AA- from AA", category="Markets",
                      why="It cited export controls and kept a negative outlook; the shares fell 4%.")
        final = desk.rule_on(story, good, facts, NOW)[0]
        alert = editor.to_alert(final, "https://example.com/a")
        self.assertEqual(alert.title, "S&P cuts Nvidia's credit rating to AA- from AA. "
                                      "It cited export controls and kept a negative outlook; the shares fell 4%.")
        self.assertEqual(alert.category, "MARKETS")
        bad = desk.rule_on(story, {**good, "why": "The shares fell 9%."}, facts, NOW)[0]
        self.assertEqual((bad.why, bad.checked), ("Old brief.", False))

    def test_a_story_nobody_can_explain_is_not_sent(self):
        story, reason = desk.rule_on(pick("OpenAI changes something big today"), ruling(), Evidence(), NOW)
        self.assertIsNone(story)
        self.assertIn("thin", reason)

    def test_leak_label_stays_until_a_reliable_source_confirms(self):
        leak = pick("Leak: unreleased Claude model appears in a METR report", role="tracker", category="Leak", why="A reason.")
        plain = ruling(headline="Unreleased Claude model appears in a METR report", category="AI", why="METR tested it.")
        self.assertTrue(desk.rule_on(leak, plain, Evidence(), NOW)[0].headline.startswith("Leak: "))
        backed = Evidence([seen(0.3, "METR report covers unreleased Claude model", "METR")])
        self.assertFalse(desk.rule_on(leak, plain, backed, NOW)[0].headline.startswith("Leak"))


class DeskCheckTests(unittest.TestCase):
    def run_check(self, picks, reserves, checks, reports=()):
        config = editor.EditorConfig(token="t")
        with patch.object(editor, "ask_model", return_value=("m", {"checks": checks})) as ask:
            result = desk.check(picks, reserves, [], config, NOW, search=lambda _q: list(reports), read=lambda _u: "", seconds_left=200)
        return result, ask

    def test_the_next_best_story_takes_a_dropped_ones_place(self):
        first, second, third = (pick(f"{name} releases a new open model", why="It is free.") for name in ("Mistral", "Qwen", "Zhipu"))
        (kept, dropped, model), ask = self.run_check(
            [first], [second, third],
            [ruling(keep=False, reason="stale"), ruling(id="P2"), ruling(id="P3")])
        self.assertEqual([p.candidate.title for p in kept], [second.candidate.title])
        self.assertEqual([(p.candidate.title, why) for p, why in dropped], [(first.candidate.title, "stale")])
        self.assertEqual((model, ask.call_count), ("m", 1))

    def test_no_time_left_uses_the_rules_and_never_waits_for_a_model(self):
        config = editor.EditorConfig(token="t")
        with patch.object(editor, "ask_model") as ask:
            kept, _dropped, model = desk.check([pick("Nvidia launches a chip", why="It ships in May.")], [], [], config, NOW,
                                               search=lambda _q: [], read=lambda _u: "", seconds_left=5)
        ask.assert_not_called()
        self.assertEqual((len(kept), model), (1, ""))

    def test_the_small_model_must_back_up_a_stale_verdict(self):
        """In the replay of 23 December it dropped S&P's Nvidia cut and Mistral's new plan as stale on the same day."""
        rating = pick("S&P cuts Nvidia's credit rating as shares fall 4%", entity="Nvidia", why="It cited governance risk.")
        rumours = Evidence([seen(28, "Nvidia May Get A Credit Rating Cut Amid Governance Issues"),
                            seen(14, "Nvidia's credit default swaps rise over 290% as S&P weighs AA rating cut")])
        stale = ruling(keep=False, reason="stale", first_reported="2026-12-09")
        nothing = Evidence([])
        self.assertIsNone(desk.rule_on(rating, stale, nothing, NOW)[0])  # a full model is believed
        self.assertIsNotNone(desk.rule_on(rating, stale, nothing, NOW, small_model=True)[0])
        self.assertIsNotNone(desk.rule_on(rating, stale, rumours, NOW, small_model=True)[0])
        plant = pick("SK Hynix drops $45 billion US NAND fab plan amid market uncertainty", entity="SK Hynix", why="It cited demand.")
        old = Evidence([seen(19, "SK Hynix Drops $45 Billion NAND Factory Plan in Upstate New York")])
        self.assertIsNone(desk.rule_on(plant, stale, old, NOW, small_model=True)[0])
        off = ruling(keep=False, reason="off-topic")
        self.assertIsNone(desk.rule_on(rating, off, rumours, NOW, small_model=True)[0])

    def test_a_rumour_that_came_true_is_news_whichever_model_judges(self):
        rating = pick("S&P cuts Nvidia's credit rating as shares fall 4%", entity="Nvidia", why="It cited governance risk.")
        rumour = seen(14, "Nvidia's credit default swaps rise over 290% as S&P weighs AA rating cut")
        stale = ruling(keep=False, reason="stale", first_reported="2026-12-09")
        self.assertIsNotNone(desk.rule_on(rating, stale, Evidence([rumour]), NOW)[0])
        done = seen(5, "S&P cuts Nvidia credit rating to AA-")
        self.assertIsNone(desk.rule_on(rating, stale, Evidence([rumour, done]), NOW)[0])
        again = pick("Nvidia may get a credit rating cut from S&P", entity="Nvidia", why="It cited governance risk.")
        self.assertIsNone(desk.rule_on(again, stale, Evidence([rumour]), NOW)[0])  # the same rumour, rerun

    def test_what_only_a_leak_watcher_saw_is_labelled_a_leak(self):
        """Sent on 23 December as plain fact, from TestingCatalog alone."""
        title = "xAI offers Grok Bot usage limit resets in exchange for training data sharing"
        story = pick(title, source="X @testingcatalog", entity="xAI", role="tracker", category="Limits", why="A notice in the app says so.")
        unrelated = seen(0.5, "xAI raises $20 billion from investors")
        for verdict in (ruling(category="Limits", why="A notice in the app says so."), None):
            sent, _ = desk.rule_on(story, verdict, Evidence([unrelated]), NOW)
            self.assertEqual((sent.category, sent.headline), ("Leak", "Leak: " + title))
            confirmed, _ = desk.rule_on(story, verdict, Evidence([seen(0.2, "xAI gives Grok Bot limit resets for data sharing")]), NOW)
            self.assertEqual((confirmed.category, confirmed.headline), ("Limits", title))

    def test_the_small_models_other_refusals_stand_whatever_date_it_gives(self):
        story = pick("Nvidia signs a supply deal with Samsung", entity="Nvidia", why="It covers memory.")
        for reason in ("off-topic", "unconfirmed", "thin"):
            verdict = ruling(keep="false", reason=reason, first_reported="2026-12-10")
            self.assertIsNone(desk.rule_on(story, verdict, Evidence([]), NOW, small_model=True)[0], reason)

    def test_a_date_written_in_the_article_backs_a_stale_verdict(self):
        story = pick("OpenAI requires safety approval for inference jobs", why="It follows several pauses.")
        verdict = ruling(keep=False, reason="stale", first_reported="2026-11-29")
        for text in ("Adopted on November 29, 2026.", "Adopted on 29 Nov.", "Dated 2026-11-29."):
            self.assertIsNone(desk.rule_on(story, verdict, Evidence([], text), NOW, small_model=True)[0], text)
        for text in ("Adopted on November 2, 2026.", "Adopted on 29 March.", ""):
            self.assertIsNotNone(desk.rule_on(story, verdict, Evidence([], text), NOW, small_model=True)[0], text)

    def test_an_ordinary_reserve_does_not_become_a_second_alert_in_the_hour(self):
        config = editor.EditorConfig(token="t")
        strong, ordinary = pick("Mistral releases a new open model", why="Free."), pick("Qwen releases a new open model", why="Free.")
        checks = [ruling(keep=False, reason="stale"), ruling(id="P2")]
        for taken, expected in ((1, 0), (0, 1)):
            with patch.object(editor, "ask_model", return_value=("m", {"checks": checks})):
                kept, _, _ = desk.check(
                    [strong], [ordinary], [], config, NOW, search=lambda _q: [], read=lambda _u: "", seconds_left=200,
                    fits=lambda story, kept, taken=taken: editor.reserve_fits(story, taken + kept, config, 15))
            self.assertEqual(len(kept), expected)

    def test_a_failed_lookup_does_not_lose_the_story(self):
        def broken(_query):
            raise RuntimeError("search down")
        facts = desk.gather([pick("Nvidia launches a chip in March")], NOW, broken, lambda _u: "text")
        self.assertEqual((facts[0].reports, facts[0].article), ([], "text"))

    def test_the_prompt_shows_dated_earlier_reports(self):
        found = [Candidate(title="SK Hynix drops plans for $45 billion chip factory", url="https://e.com", source="Reuters", kind="news",
                           published_at=datetime(2026, 12, 4, tzinfo=timezone.utc))]
        _result, ask = self.run_check([pick("SK Hynix drops $45 billion US NAND fab plan")], [], [], found)
        self.assertIn("- 2026-12-04 00:00 Reuters: SK Hynix drops plans", ask.call_args.args[2])


if __name__ == "__main__":
    unittest.main()
