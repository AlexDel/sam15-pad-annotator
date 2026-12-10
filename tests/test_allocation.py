import random
import unittest

from sam_terminal.allocation import repeat_consistency, repeat_deltas, select_real_texts
from sam_terminal.domain import Campaign, RatingInput, TextSpec


class AllocationTests(unittest.TestCase):
    def setUp(self):
        self.texts = [TextSpec(f"t{i}", "text", Campaign.MAIN, "real") for i in range(6)]

    def test_excludes_seen_and_full_texts_and_balances_coverage(self):
        chosen = select_real_texts(
            self.texts,
            {"t0"},
            {"t1": 15, "t2": 2, "t3": 1},
            {"t2": 13},
            random.Random(7),
        )
        self.assertEqual({x.text_id for x in chosen}, {"t3", "t4", "t5"})
        self.assertEqual(len(chosen), 3)
        self.assertNotIn("t2", {x.text_id for x in chosen})

    def test_repeat_consistency_uses_median_of_all_axis_deltas(self):
        pairs = [(RatingInput("t", 1, 5, 9), RatingInput("t", 5, 5, 1))]
        result = repeat_consistency(pairs)
        self.assertEqual(result.overall_median, 4.0)
        self.assertEqual(result.per_axis, {"p": 4.0, "a": 0.0, "d": 8.0})
        self.assertTrue(result.flagged)

    def test_repeat_deltas_rejects_different_texts(self):
        with self.assertRaisesRegex(ValueError, "same text"):
            repeat_deltas(RatingInput("t1", 1, 5, 9), RatingInput("t2", 5, 5, 1))

    def test_repeat_consistency_handles_no_pairs(self):
        result = repeat_consistency([])
        self.assertIsNone(result.overall_median)
        self.assertEqual(result.per_axis, {"p": None, "a": None, "d": None})
        self.assertFalse(result.flagged)


if __name__ == "__main__":
    unittest.main()
