"""Merge the SAM annotation terminal's clean export into the human gold set.

The terminal contributes a third panel: a clean operator export
(``sam15_<campaign>_clean.tsv``, 1-9 SAM grid) merged into ``data/gold/`` under
``batch="sam15"`` / ``scale="sam9"``. Anchor texts keep their ``tNNN`` records;
genre texts join under their ``pk_*`` Pikabu ids.

Shared data contracts (``RatingRecord``, ``TextRecord``, ``read_jsonl``,
``write_jsonl``) come from the PAD research library in ``src/padd``.
"""

from __future__ import annotations

import csv
from pathlib import Path

from padd.io import read_jsonl, write_jsonl
from padd.schema import RatingRecord, TextRecord

GOLD_DIR = Path("data/gold")
SAM15_DIR = Path(__file__).resolve().parent.parent / "data"

_SAM15_KINDS = ("real", "golden", "repeat")
_SAM15_REQUIRED = {"campaign", "session_id", "text_id", "kind", "p", "a", "d", "excluded"}


def _sam15_bank_texts(banks_dir: Path, campaign: str) -> dict[str, str]:
    """``text_id -> text`` from the operator bank the campaign was imported from."""
    path = banks_dir / f"{campaign}_texts.tsv"
    with path.open(newline="", encoding="utf-8") as f:
        return {row["text_id"].strip(): row["text"] for row in csv.DictReader(f, delimiter="\t")}


def _sam15_value(row: dict[str, str], column: str) -> int:
    try:
        value = int(row[column] or "")
    except ValueError:
        raise ValueError(
            f"sam15 export: {column}={row[column]!r} is not an integer (text {row.get('text_id')!r})"
        ) from None
    if not 1 <= value <= 9:
        raise ValueError(
            f"sam15 export: {column}={value} is outside the 1-9 SAM grid (text {row.get('text_id')!r})"
        )
    return value


def build_sam15(
    raw_path: str | Path, out_dir: Path = GOLD_DIR, banks_dir: Path = SAM15_DIR
) -> dict[str, int]:
    """Merge a clean SAM-terminal export into the gold set.

    ``raw_path`` is the operator's ``sam15_<campaign>_clean.tsv``. Only clean
    ``kind="real"`` rows become gold ratings: golden controls and repeat
    measurements stay in the operator export (which is never modified) and are
    thereby excluded from corpus construction. Anchors keep their existing
    ``tNNN`` records untouched; genre texts join under their ``pk_*`` Pikabu ids
    as ``source="sam15"`` texts with ``source_emotion="UNKNOWN"``. Existing
    records are carried over byte-identically, and re-running the merge with an
    already-merged export adds nothing.
    """
    texts = {t["text_id"]: t for t in read_jsonl(out_dir / "texts.jsonl")}
    ratings = list(read_jsonl(out_dir / "ratings.jsonl"))
    seen = {(r["text_id"], r["rater_id"]) for r in ratings if r.get("batch") == "sam15"}

    with Path(raw_path).open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f, delimiter="\t")
        missing = _SAM15_REQUIRED - set(reader.fieldnames or ())
        if missing:
            raise ValueError(f"{raw_path}: missing columns {sorted(missing)}")
        rows = list(reader)

    banks: dict[str, dict[str, str]] = {}
    new_texts: dict[str, dict[str, object]] = {}
    new_ratings: list[RatingRecord] = []
    for row in rows:
        kind = (row["kind"] or "").strip()
        if kind not in _SAM15_KINDS:
            raise ValueError(f"sam15 export: unknown kind {kind!r} (text {row.get('text_id')!r})")
        if kind != "real" or (row["excluded"] or "").strip().lower() == "true":
            continue
        text_id = (row["text_id"] or "").strip()
        rater = (row["session_id"] or "").strip()
        if not text_id or not rater:
            raise ValueError("sam15 export: text_id and session_id must be non-empty")
        pad = {
            name: _sam15_value(row, col)
            for name, col in (("pleasure", "p"), ("arousal", "a"), ("dominance", "d"))
        }
        if (text_id, rater) in seen:
            continue
        seen.add((text_id, rater))
        if text_id not in texts:
            entry = new_texts.get(text_id)
            if entry is None:
                campaign = (row["campaign"] or "").strip()
                bank = banks.setdefault(campaign, _sam15_bank_texts(banks_dir, campaign))
                if text_id not in bank:
                    raise ValueError(
                        f"sam15 export: {text_id} is neither a gold text nor in the {campaign} bank"
                    )
                entry = new_texts[text_id] = {"text": bank[text_id], "campaign": campaign, "n_self": 0}
            entry["n_self"] += 1  # type: ignore[operator]
        new_ratings.append(
            RatingRecord(
                text_id=text_id,
                rater_id=rater,
                batch="sam15",
                view="self",
                pleasure=pad["pleasure"],
                arousal=pad["arousal"],
                dominance=pad["dominance"],
                scale="sam9",
            )
        )

    out_texts = list(texts.values())
    out_texts += [
        TextRecord(
            text_id=text_id,
            text=str(entry["text"]),
            source_emotion="UNKNOWN",
            lang="ru",
            source="sam15",
            n_self=int(entry["n_self"]),  # type: ignore[arg-type]
            n_meta=0,
            origin={"sam15": str(entry["campaign"]), "pikabu_llm": text_id},
        ).to_dict()
        for text_id, entry in new_texts.items()
    ]
    n_t = write_jsonl(out_dir / "texts.jsonl", out_texts)
    n_r = write_jsonl(out_dir / "ratings.jsonl", [*ratings, *(r.to_dict() for r in new_ratings)])
    return {
        "texts": n_t,
        "ratings": n_r,
        "sam15_texts": len(new_texts),
        "sam15_ratings": len(new_ratings),
    }
