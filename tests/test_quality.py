import unittest
from sam_terminal.domain import GoldenRule, PageItem, RatingInput
from sam_terminal.quality import assess_page, parse_golden_rule


class QualityTests(unittest.TestCase):
    def items(self):
        return [PageItem(f"t{i}", "real", None) for i in range(4)] + [
            PageItem("g", "golden", parse_golden_rule("p>=6"))
        ]

    def ratings(self, p=5):
        return [
            RatingInput(x.text_id, 9 if x.kind == "golden" else p, 5, 5)
            for x in self.items()
        ]

    def test_speed_excludes_only_current_page(self):
        result = assess_page(self.items(), self.ratings(), 89, [])
        self.assertTrue(result.exclude_page)
        self.assertFalse(result.exclude_session)
        self.assertIn("speed", result.reasons)

    def test_two_of_last_five_exclude_whole_session(self):
        result = assess_page(
            self.items(),
            [RatingInput(x.text_id, 5, 5, 5) for x in self.items()],
            120,
            [0, 1, 0, 0],
        )
        self.assertTrue(result.golden_miss)
        self.assertTrue(result.exclude_session)
        self.assertEqual(result.recent_misses, [0, 1, 0, 0, 1])

    def test_single_miss_does_not_exclude_real_ratings(self):
        result = assess_page(
            self.items(),
            [RatingInput(x.text_id, 5, 5, 5) for x in self.items()],
            120,
            [],
        )
        self.assertFalse(result.exclude_page)
        self.assertFalse(result.exclude_session)

    def test_rule_parser_accepts_all_existing_golden_rules(self):
        self.assertEqual(parse_golden_rule("p<=4"), GoldenRule(None, 4, None))
        self.assertEqual(parse_golden_rule("p==3"), GoldenRule(3, 3, {"p": 3}))


if __name__ == "__main__":
    unittest.main()
