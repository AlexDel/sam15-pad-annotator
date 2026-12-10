"""SAM 1-9 scale and gold-set integration (Task 9).

Covers two contracts:

* ``RatingRecord.scale`` -- old ``pm5`` records keep their raw/5 normalisation and
  serialize without a ``scale`` key; ``sam9`` records normalise as ``(k-5)/4``.
* ``sam15_gold.build_sam15`` -- merges a clean operator export
  (``sam15_<campaign>_clean.tsv``) into an existing gold set: only ``kind="real"``
  rows join, anchors keep their ``tNNN`` records, genre texts join as ``pk_*``
  ``sam15`` texts, and the export file itself is never modified.
"""

import csv
import importlib.util
import tempfile
import unittest
from pathlib import Path

from padd.io import read_jsonl, write_jsonl
from padd.schema import RatingRecord, TextRecord
from sam15_gold import build_sam15
from padd.corpus import build_toloka, read_corpus

SAM15_ROOT = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location("sam15_terminal", SAM15_ROOT / "scripts" / "terminal.py")
terminal = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(terminal)

BANK_COLUMNS = ["text_id", "group", "quintile", "words", "entropy", "p_mean", "text"]

ANCHOR = TextRecord(
    text_id="t000",
    text="Старый якорный текст про тяжёлое утро.",
    source_emotion="DISTRESS",
    lang="ru",
    source="toloka_pad",
    n_self=1,
    n_meta=0,
    origin={"t3": "42"},
)
OLD_RATING = RatingRecord("t000", "w1", "t3", "self", -2, 1, 0)

GENRE_TEXT = "Жанровый текст из банка: я сижу и не знаю, что дальше."


def _export_row(session, text_id, kind, p, a, d, position=0, excluded=False, repeat_of=""):
    return {
        "campaign": "pilot",
        "session_id": session,
        "page_id": f"pg_{session}_{position}",
        "position": position,
        "text_id": text_id,
        "kind": kind,
        "repeat_of": repeat_of,
        "p": p,
        "a": a,
        "d": d,
        "submitted_at": "2026-02-03T12:00:00+00:00",
        "excluded": excluded,
        "reasons": "[]",
        "repeat_flag": kind == "repeat",
    }


class SamScaleTests(unittest.TestCase):
    def test_sam9_normalization(self):
        rating = RatingRecord("pk_1", "anon", "sam15", "self", 1, 5, 9, scale="sam9")
        self.assertEqual(rating.pad_norm, (-1.0, 0.0, 1.0))

    def test_old_default_is_unchanged(self):
        rating = RatingRecord("t000", "r", "t3", "self", -5, 0, 5)
        self.assertEqual(rating.pad_norm, (-1.0, 0.0, 1.0))

    def test_old_records_serialize_without_scale(self):
        self.assertNotIn("scale", OLD_RATING.to_dict())

    def test_sam9_records_serialize_with_scale(self):
        rating = RatingRecord("pk_1", "anon", "sam15", "self", 1, 5, 9, scale="sam9")
        self.assertEqual(rating.to_dict()["scale"], "sam9")

    def test_unknown_scale_is_rejected(self):
        rating = RatingRecord("t000", "r", "t3", "self", 0, 0, 0, scale="bogus")
        with self.assertRaises(ValueError):
            _ = rating.pad_norm


class Sam15GoldMergeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.gold_dir = root / "gold"
        self.banks_dir = root / "banks"
        self.gold_dir.mkdir()
        self.banks_dir.mkdir()
        write_jsonl(self.gold_dir / "texts.jsonl", [ANCHOR.to_dict()])
        write_jsonl(self.gold_dir / "ratings.jsonl", [OLD_RATING.to_dict()])
        # the bank's anchor surface form differs on purpose: gold must win for anchors
        with (self.banks_dir / "pilot_texts.tsv").open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f, delimiter="\t", lineterminator="\n")
            writer.writerow(BANK_COLUMNS)
            writer.writerow(["t000", "anchor_t3", "", "", "", "", "Банковская версия якоря."])
            writer.writerow(["pk_1", "genre", "1", "40", "5.9", "0.1", GENRE_TEXT])

    def _write_export(self, rows):
        return terminal.write_tsv(self.gold_dir.parent / "sam15_pilot_clean.tsv", rows)

    def _default_rows(self):
        return [
            _export_row("sess01", "t000", "real", 1, 5, 9),
            _export_row("sess02", "t000", "real", 9, 5, 1),
            _export_row("sess01", "pk_1", "real", 7, 6, 5, position=1),
            _export_row("sess03", "pk_1", "real", 3, 4, 8),
            _export_row("sess01", "ctrl_1", "golden", 5, 5, 5, position=2),
            _export_row("sess02", "t000", "repeat", 9, 5, 1, position=3, repeat_of="pg_sess02_0"),
            _export_row("sess04", "pk_1", "real", 2, 2, 2, excluded=True),
        ]

    def test_merge_preserves_ids_and_old_records(self):
        export_path = self._write_export(self._default_rows())
        before = export_path.read_bytes()

        stats = build_sam15(export_path, out_dir=self.gold_dir, banks_dir=self.banks_dir)

        self.assertEqual(stats["sam15_texts"], 1)
        self.assertEqual(stats["sam15_ratings"], 4)
        self.assertEqual(stats["texts"], 2)
        self.assertEqual(stats["ratings"], 5)

        texts = list(read_jsonl(self.gold_dir / "texts.jsonl"))
        self.assertEqual(texts[0], ANCHOR.to_dict())  # anchor record byte-for-byte intact
        genre = texts[1]
        self.assertEqual(genre["text_id"], "pk_1")  # pikabu id preserved, not renumbered
        self.assertEqual(genre["text"], GENRE_TEXT)
        self.assertEqual(genre["source"], "sam15")
        self.assertEqual(genre["lang"], "ru")
        self.assertEqual(genre["source_emotion"], "UNKNOWN")
        self.assertEqual(genre["n_self"], 2)
        self.assertEqual(genre["n_meta"], 0)
        self.assertEqual(genre["origin"]["sam15"], "pilot")
        self.assertEqual(genre["origin"]["pikabu_llm"], "pk_1")

        ratings = list(read_jsonl(self.gold_dir / "ratings.jsonl"))
        self.assertEqual(ratings[0], OLD_RATING.to_dict())  # no scale key appears
        sam = ratings[1:]
        self.assertEqual(len(sam), 4)
        for row in sam:
            self.assertEqual(row["batch"], "sam15")
            self.assertEqual(row["view"], "self")
            self.assertEqual(row["scale"], "sam9")
        by_pair = {(r["text_id"], r["rater_id"]): r for r in sam}
        self.assertEqual(
            set(by_pair), {("t000", "sess01"), ("t000", "sess02"), ("pk_1", "sess01"), ("pk_1", "sess03")}
        )
        # golden, repeat and excluded rows never reach the gold set
        self.assertNotIn("ctrl_1", {t["text_id"] for t in texts})
        self.assertNotIn(("pk_1", "sess04"), by_pair)

        expected = {
            ("t000", "sess01"): (-1.0, 0.0, 1.0),
            ("t000", "sess02"): (1.0, 0.0, -1.0),
            ("pk_1", "sess01"): (0.5, 0.25, 0.0),
            ("pk_1", "sess03"): (-0.5, -0.25, 0.75),
        }
        for key, pad in expected.items():
            self.assertEqual(RatingRecord(**by_pair[key]).pad_norm, pad)

        self.assertEqual(export_path.read_bytes(), before)  # export is never mutated

    def test_repeated_build_does_not_duplicate(self):
        export_path = self._write_export(self._default_rows())
        build_sam15(export_path, out_dir=self.gold_dir, banks_dir=self.banks_dir)
        stats = build_sam15(export_path, out_dir=self.gold_dir, banks_dir=self.banks_dir)
        self.assertEqual(stats["sam15_ratings"], 0)
        self.assertEqual(stats["texts"], 2)
        self.assertEqual(stats["ratings"], 5)

    def test_out_of_range_sam_value_is_rejected(self):
        export_path = self._write_export([_export_row("sess01", "t000", "real", 10, 5, 5)])
        with self.assertRaises(ValueError):
            build_sam15(export_path, out_dir=self.gold_dir, banks_dir=self.banks_dir)
        # a rejected export leaves the gold set untouched
        self.assertEqual(len(list(read_jsonl(self.gold_dir / "texts.jsonl"))), 1)
        self.assertEqual(len(list(read_jsonl(self.gold_dir / "ratings.jsonl"))), 1)


class BuildTolokaScaleGuardTests(unittest.TestCase):
    """build_toloka normalises raw/5 (pm5-only): merged sam9 rows must be skipped."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.gold_dir = root / "gold"
        self.out_dir = root / "corpus"
        self.gold_dir.mkdir()
        write_jsonl(self.gold_dir / "texts.jsonl", [ANCHOR.to_dict()])
        write_jsonl(
            self.gold_dir / "ratings.jsonl",
            [
                OLD_RATING.to_dict(),  # pm5, serialised without a scale key
                RatingRecord("t000", "anon", "sam15", "self", 1, 5, 9, scale="sam9").to_dict(),
            ],
        )

    def test_sam9_rows_are_excluded_and_pm5_rows_untouched(self):
        stats = build_toloka(gold_dir=self.gold_dir, out_dir=self.out_dir)
        self.assertEqual(stats, {"toloka_self": 1, "toloka_selfmeta": 1})
        records = read_corpus(self.out_dir / "toloka_self.jsonl")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].text_id, "t000")
        self.assertEqual(records[0].panel, [[-0.4, 0.2, 0.0]])


if __name__ == "__main__":
    unittest.main()
