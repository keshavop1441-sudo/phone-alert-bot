import unittest

import filters


def _entities(text):
    return [entity for entity, pattern in filters.ENTITY_PATTERNS.items() if pattern.search(text)]


class EntityAliasFalsePositiveTests(unittest.TestCase):
    def test_common_words_do_not_match_companies(self):
        for text in (
            "A meta-analysis of drug trials finds little benefit",
            "Meta-analysis finds little benefit",
            "The meta is changing in esports",
            "Wi-Fi 7 MU-MIMO routers get faster",
            "New intel on the merger talks",
            "Amazon rainforest fires hit record",
            "An alphabet soup of acronyms",
            "Micron-scale chips printed on film",
            "Kimi Raikkonen returns to the track",
        ):
            with self.subTest(text=text):
                self.assertEqual(_entities(text), [])

    def test_real_company_mentions_still_match(self):
        cases = {
            "Meta launches Llama 5": "Meta",
            "Meta Platforms sues regulator": "Meta",
            "meta ai launches new assistant": "Meta",
            "US MARKETS: META RISES": "Meta",
            "Intel Corp. cuts jobs": "Intel",
            "INTEL CUTS JOBS": "Intel",
            "$MU jumps after earnings": "Micron",
            "Micron Technology raises guidance": "Micron",
            "Alphabet earnings beat": "Alphabet / Google",
            "Amazon to buy startup": "Amazon",
            "Kimi K2 launches": "Moonshot AI",
        }
        for text, entity in cases.items():
            with self.subTest(text=text):
                self.assertIn(entity, _entities(text))


if __name__ == "__main__":
    unittest.main()
