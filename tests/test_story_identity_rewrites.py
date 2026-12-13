import unittest

import filters
from models import Candidate
from state import keys_are_repeat


def _keys(title, url, source="Reuters"):
    alert = filters.classify(Candidate(title=title, url=url, source=source, kind="news"))
    assert alert is not None, title
    return alert.keys


class DealIdentityRewriteTests(unittest.TestCase):
    def test_nationality_descriptor_is_not_the_deal_target(self):
        pairs = [
            ("Nvidia", "Nvidia acquires Israeli startup Run:ai", "Nvidia to acquire Run:ai"),
            ("AMD", "AMD acquires Finnish AI lab Silo AI for $665 million", "AMD to buy Silo AI for $665 million"),
            ("Meta", "Meta to acquire French AI startup Mistral", "Meta acquires Mistral AI"),
            ("Microsoft", "Microsoft acquires U.S. chip startup Lightmatter", "Microsoft to acquire Lightmatter"),
        ]
        for entity, first, rewrite in pairs:
            with self.subTest(first=first):
                identity = filters._deal_identity(first, entity)
                self.assertNotIn(identity, {"deal:israeli", "deal:finnish", "deal:french", "deal:u-s", "deal"})
                self.assertEqual(identity, filters._deal_identity(rewrite, entity))

    def test_different_targets_stay_distinct(self):
        self.assertNotEqual(
            filters._deal_identity("Nvidia acquires Israeli startup Run:ai", "Nvidia"),
            filters._deal_identity("Nvidia acquires Israeli startup Deci", "Nvidia"),
        )


class MoneyFactRoundingTests(unittest.TestCase):
    def test_outlet_rounding_keeps_one_fact(self):
        self.assertEqual(filters._money_fact("$68.7 billion"), filters._money_fact("$69B"))
        self.assertEqual(filters._money_fact("$14.3 billion"), filters._money_fact("$14bn"))
        self.assertEqual(filters._money_fact("$32 billion"), "money:32-billion")
        self.assertEqual(filters._money_fact("$4.9bn"), "money:4.9-billion")
        self.assertEqual(filters._money_fact("$700 million"), "money:700-million")

    def test_real_change_in_amount_is_still_new(self):
        self.assertNotEqual(filters._money_fact("$65 billion"), filters._money_fact("$69 billion"))
        self.assertNotEqual(filters._money_fact("$1.5 billion"), filters._money_fact("$1.6 billion"))

    def test_rounded_rewrite_from_another_outlet_is_a_repeat(self):
        first = _keys(
            "Microsoft to acquire Activision Blizzard for $68.7 billion",
            "https://www.reuters.com/a",
        )
        rewrite = _keys(
            "Microsoft agrees to buy Activision Blizzard in $69B deal",
            "https://www.cnbc.com/b",
            source="CNBC",
        )
        seen = set(first)
        self.assertTrue(keys_are_repeat(rewrite, lambda subset: bool(subset) and not seen.isdisjoint(subset)))


if __name__ == "__main__":
    unittest.main()
