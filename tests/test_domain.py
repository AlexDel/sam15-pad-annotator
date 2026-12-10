import unittest
from sam_terminal.domain import Campaign, GoldenRule, PageItem, RatingInput, ValidationError, validate_ratings

class DomainTests(unittest.TestCase):
    def test_rejects_missing_and_out_of_range_ratings(self):
        items = [PageItem(f"t{i}", "real", None) for i in range(4)]
        items.append(PageItem("g1", "golden", GoldenRule(p_min=6, p_max=None, instructed=None)))
        good = [RatingInput(x.text_id, 5, 5, 5) for x in items]
        self.assertEqual(validate_ratings(items, good), tuple(good))
        with self.assertRaises(ValidationError):
            validate_ratings(items, good[:-1])
        bad = good.copy()
        bad[0] = RatingInput(bad[0].text_id, 0, 5, 5)
        with self.assertRaises(ValidationError):
            validate_ratings(items, bad)

    def test_campaign_values_are_stable(self):
        self.assertEqual([x.value for x in Campaign], ["pilot", "main"])

if __name__ == "__main__":
    unittest.main()
