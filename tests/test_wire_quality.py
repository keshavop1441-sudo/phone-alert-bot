"""Alerts that were wrongly sent, and stories that were missed, on 21-23 December 2026."""

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import desk
import editor
from models import Candidate

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)

SENT_BUT_OFF_TOPIC = (
    ("BOJ to raise rates to 2.0% next year then pause, ex-central bank policymaker says", "Reuters", ""),
    ("Renegade modder unlocks an NVIDIA A30X to double the GPU core count using a $5 Raspberry Pi", "Tom's Hardware", ""),
    ("Capital One to buy Cars.com for about $993 million", "CNBC", ""),
    ("SEC Charges Broad Street Capital Markets, Its CEO, and Head Trader in $68 Million Fraud Scheme", "SEC", ""),
    ("Wall St closes higher for fourth straight day as Alphabet, Meta climb", "Reuters", ""),
    ("SpaceX Starts Trump Account Gift That May Top $20 Billion", "Bloomberg", ""),
    ("Anthropic and Opus 5.6 safeguards block researching your own family tree", "Hacker News",
     "https://news.ycombinator.com/item?id=51000903"),
    ("HMRC reprimanded for data breach affecting 8.5mn people", "Financial Times", ""),
    ("SpaceX lands Starship spacecraft, completing first-ever full recovery of both rocket stages", "CNBC", ""),
    ("Ivanti takes cloud-hosted ITSM platform offline after AI-powered attack", "Techmeme", ""),
    ("Alibaba-backed AI Parkinson's drug ALC01 wins US FDA clearance for human trials", "SCMP", ""),
)

ON_TOPIC = (
    "Marksans Pharma gets USFDA approval for a generic pain drug",
    "Amazon to buy 12 small modular reactors for 960 MW in its third nuclear deal for AI data centers",
    "EU Officials Set to Review Nvidia's $13 Billion Hugging Face Deal",
    "SpaceX files for an IPO at a $1.5 trillion valuation",
    "SpaceX to spend $250 billion on Nvidia chips for its AI business",
    "Hackers breach OpenAI vendor and expose API customer names",
    "GitHub says hackers accessed private repositories",
    "SEC charges Nvidia with misleading investors on China sales",
    "Synopsys to acquire a chip software maker for $900 million",
    "S&P cuts Nvidia's credit rating as shares fall 4%",
    "Fed cuts rates by 25 bps to 3.75%",
    "SanDisk shares fall 7.5% to $84.95 following US passage of AI chip export bill",
    "Nasdaq closes down 6% in its worst day since 2020",
    "Mars to buy Kellanova for $36 billion",
    "India approves Semiconductor Mission Phase 2 with $10 billion outlay",
    "TSMC begins phase 2 of Arizona fab expansion",
    "Amazon to sell weight-loss drugs at half price through its pharmacy",
    "SanDisk shares rocket 20% after earnings beat",
    "Micron rockets after raising quarterly guidance",
    "Nvidia stock opens lower after US bans H20 sales to China",
    "China approves Synopsys-Ansys merger with conditions",
    "Arm to acquire Alphawave in push into servers",
    "Marvell to acquire Celestial in photonics push",
)


def news(title, source="Reuters", url="", hours=1.0, summary=""):
    return Candidate(title=title, url=url or f"https://example.com/{abs(hash((title, source)))}", source=source, kind="news",
                     published_at=NOW - timedelta(hours=hours), summary=summary)


class TopicTests(unittest.TestCase):
    def test_every_off_topic_alert_of_those_two_days_is_now_refused(self):
        for title, source, url in SENT_BUT_OFF_TOPIC:
            item = news(title, source, url)
            self.assertTrue(editor.off_topic(item), title)
            reply = {"picks": [{"id": "N1", "score": 8, "entity": "X", "headline": title, "why": "A reason."}]}
            self.assertEqual(editor.choose(reply, [item], [], editor.EditorConfig(token="t"), 36, NOW), [], title)
            self.assertFalse(editor._hourly_fill_ok(item, [], None), title)

    def test_stories_he_does_want_are_not_refused(self):
        for title in ON_TOPIC:
            self.assertEqual(editor.off_topic(news(title)), "", title)

    def test_a_companys_own_post_is_never_refused(self):
        post = Candidate(title="Our new model helps design cancer drugs, available today", url="https://x.com/openai/status/1",
                         source="X @openai", kind="social", role="official", published_at=NOW)
        self.assertEqual(editor.off_topic(post), "")


class RepeatTests(unittest.TestCase):
    def test_congress_passing_the_chip_bill_was_the_same_event_as_the_house_vote(self):
        self.assertTrue(editor.same_event(
            editor.title_tokens("The U.S. Congress has approved stricter export controls on AI chips following the Nvidia scandal"),
            editor.title_tokens("House Votes 331-0 to Restrict Chip Exports After Nvidia Scandal"), "Nvidia", "US Senate"))


class CoverageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.memory = editor.NewsMemory(Path(self.tmp.name) / "state.sqlite3")

    def tearDown(self):
        self.memory.db.close()
        self.tmp.cleanup()

    def fresh(self, items):
        outlets = {}
        picked = editor.fresh_candidates(items, self.memory, NOW, 12, recent_hours=3, corroboration=outlets)
        return picked, outlets

    def judged(self, *items):
        self.memory.mark_screened((key for item in items for key in editor.candidate_keys(item)), NOW)

    FIRST = [
        news("Trump leaves open whether he'll sign AI chip export control bill", "CNBC", hours=9),
        news("Trump open on whether he'll sign AI chip export control bill", "Times of India", hours=8),
        news("Trump leaves open if he'll sign AI chip export bill", "ABC News", hours=8),
    ]

    def test_a_skipped_story_comes_back_with_its_full_outlet_count_and_best_source(self):
        late = news("Trump leaves open whether he will sign the AI chip export control bill", "Local Gazette", hours=1)
        self.judged(*self.FIRST)
        self.assertEqual(self.fresh(self.FIRST)[0], [])  # nothing new was published, so nothing is judged twice
        picked, outlets = self.fresh([*self.FIRST, late])
        self.assertEqual([item.source for item in picked], ["CNBC"])
        self.assertEqual(len(outlets[picked[0]]), 4)

    def test_a_small_story_keeps_its_new_version_and_only_gains_the_count(self):
        late = news("Trump leaves open whether he will sign AI chip export control bill, warns of stock hit", "Local Gazette", hours=1)
        self.judged(self.FIRST[0])
        picked, outlets = self.fresh([self.FIRST[0], late])
        self.assertEqual(picked, [late])
        self.assertEqual(len(outlets[late]), 2)

    def test_the_same_headline_on_one_more_site_is_not_judged_again(self):
        self.judged(self.FIRST[0])
        echo = news(self.FIRST[0].title, "Local Gazette", hours=1)
        self.assertEqual(self.fresh([self.FIRST[0], echo])[0], [])

    def test_two_feeds_of_one_publisher_count_once(self):
        pair = [news("Nvidia agrees to buy Groq for $20 billion", "CNBC"),
                news("Nvidia agrees to buy Groq for $20 billion in cash", "CNBC.com")]
        picked, outlets = self.fresh(pair)
        self.assertEqual(len(picked), 1)
        self.assertEqual(outlets, {})

    def test_an_alert_that_went_out_does_not_count_as_skipped(self):
        first = self.FIRST[0]
        row = self.memory.begin_send(first.title, first, "Trump", first.url, NOW - timedelta(hours=8))
        self.memory.finish_send(row, "sent")
        late = news("Trump leaves open whether he will sign the AI chip export control bill", "Local Gazette")
        self.assertEqual(self.fresh([first, late])[0], [])

    def test_old_articles_do_not_replace_the_new_step_of_a_sent_story(self):
        title = "Samsung to buy cooling unit Modexus for $14.5 billion"
        first = news(title, "Reuters", hours=6)
        self.memory.finish_send(self.memory.begin_send(title, first, "Samsung", first.url, NOW - timedelta(hours=5)), "sent")
        siblings = [news(f"Samsung to buy cooling unit Modexus in $14.5 billion {word}", outlet, hours=5)
                    for word, outlet in (("deal", "Bloomberg"), ("takeover", "CNBC"), ("purchase", "Axios"))]
        self.judged(*siblings)
        raised = news("Samsung raises offer for cooling unit Modexus to $17 billion", "DigiTimes", hours=1)
        updates = {}
        picked = editor.fresh_candidates([first, *siblings, raised], self.memory, NOW, 12, recent_hours=3,
                                         corroboration={}, possible_updates=updates)
        self.assertEqual(picked, [raised])

    def test_several_people_posting_a_rumour_is_not_wide_coverage(self):
        posts = [Candidate(title="", url="", source=f"X @{name}", kind="social", role=role)
                 for name, role in (("a", "analyst"), ("b", "tracker"), ("c", "staff"), ("d", "copy"))]
        self.assertEqual(len({editor._outlet(post) for post in posts}), 1)

    def test_a_new_outage_with_a_reused_name_is_not_a_repeat(self):
        def outage(number, hours):
            return Candidate(title="GitHub outage: Disruption with some GitHub services", source="GitHub Status", kind="status",
                             url=f"https://www.githubstatus.com/incidents/{number}", external_id=f"github:{number}",
                             verified=True, published_at=NOW - timedelta(hours=hours))
        old = outage("one", 50)
        self.memory.finish_send(self.memory.begin_send(old.title, old, "GitHub", old.url, NOW - timedelta(hours=49)), "sent")
        self.judged(old)
        again = outage("two", 1)
        self.assertEqual(self.fresh([old, again])[0], [again])
        self.judged(again)
        self.assertEqual(self.fresh([again])[0], [])

    def test_a_widely_carried_story_wins_a_seat_over_newer_noise(self):
        noise = [news(f"Nvidia signs deal number{i} zq{i} worth ${i + 2} billion with partner{i} wx{i}", f"Outlet{i}", hours=0.5)
                 for i in range(120)]
        wide = [news("US chips powered Iranian drones that attacked American forces", name, hours=6)
                for name in ("NYT", "Fox", "Independent", "BBC", "AP", "Sky")]
        picked, outlets = self.fresh([*noise, *wide])
        self.assertTrue(any("Iranian" in item.title for item in picked))
        self.assertLessEqual(len(picked), editor.MAX_PROMPT_ITEMS)

    def test_the_prompt_explains_coverage_and_government_action(self):
        self.assertIn("[N sources: ...]", editor.SYSTEM_PROMPT)
        self.assertIn("weighing named export curbs", editor.SYSTEM_PROMPT)
        self.assertIn("two-sentence wire brief", editor.SYSTEM_PROMPT)


class BareAlertTests(unittest.TestCase):
    def test_without_a_model_a_headline_with_no_explanation_is_not_sent(self):
        item = news("Google agrees to let schools opt out of AI features in FTC settlement")
        bare = editor.Pick(item, 8, "Google", "Regulation", item.title, "", False)
        story, reason = desk.rule_on(bare, None, desk.Evidence(), NOW)
        self.assertIsNone(story)
        self.assertIn("thin", reason)

    def test_review_uses_the_outlet_count_when_the_hour_is_already_taken(self):
        with tempfile.TemporaryDirectory() as folder, editor.NewsMemory(Path(folder) / "s.sqlite3") as memory:
            for i in range(14):
                old = news(f"Alert number{i} about topic{i} zz{i}")
                memory.finish_send(memory.begin_send(old.title, old, f"Co{i}", old.url, NOW - timedelta(hours=0 if not i else i)), "sent")
            items = [news("China weighs broad rare earth export curbs after US chip bill", s) for s in ("Reuters", "WSJ", "FT", "CNBC")]
            reply = {"picks": [{"id": "N1", "score": 8, "entity": "China", "headline": items[0].title, "why": "It answers the chip bill."}]}
            with patch.object(editor, "ask_model", return_value=("gemini-4-hydrogen", reply)):
                result, _shown = editor.review(items, memory, editor.EditorConfig(token="t"), NOW + timedelta(minutes=20))
        self.assertEqual([pick.entity for pick in result.picks], ["China"])
        self.assertEqual(result.picks[0].outlets, 4)


if __name__ == "__main__":
    unittest.main()
