import statistics
from dataclasses import dataclass

from sam_terminal.domain import RatingInput


def select_real_texts(candidates, seen_ids, clean_counts, reserved_counts, rng, target=15, size=4):
    eligible = [
        text
        for text in candidates
        if text.text_id not in seen_ids
        and clean_counts.get(text.text_id, 0) + reserved_counts.get(text.text_id, 0) < target
    ]
    ordered = sorted(
        eligible,
        key=lambda text: (
            clean_counts.get(text.text_id, 0) + reserved_counts.get(text.text_id, 0),
            rng.random(),
            text.text_id,
        ),
    )
    return ordered[:size]


def repeat_deltas(first: RatingInput, second: RatingInput) -> dict[str, int]:
    if first.text_id != second.text_id:
        raise ValueError("repeat ratings must refer to the same text")
    return {
        "p": abs(first.p - second.p),
        "a": abs(first.a - second.a),
        "d": abs(first.d - second.d),
    }


@dataclass(frozen=True)
class RepeatConsistency:
    overall_median: float | None
    per_axis: dict[str, float | None]
    flagged: bool


def repeat_consistency(pairs: list[tuple[RatingInput, RatingInput]]) -> RepeatConsistency:
    deltas = [repeat_deltas(first, second) for first, second in pairs]
    values = [value for row in deltas for value in row.values()]
    per_axis = {
        axis: (float(statistics.median([row[axis] for row in deltas])) if deltas else None)
        for axis in ("p", "a", "d")
    }
    overall = float(statistics.median(values)) if values else None
    return RepeatConsistency(overall, per_axis, overall is not None and overall > 3)
