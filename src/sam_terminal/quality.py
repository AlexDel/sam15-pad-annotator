import re
from dataclasses import dataclass

from sam_terminal.domain import GoldenRule, PageItem, RatingInput


@dataclass(frozen=True)
class QualityDecision:
    speed: bool
    golden_miss: bool
    exclude_page: bool
    exclude_session: bool
    recent_misses: list[int]
    reasons: tuple[str, ...]


def parse_golden_rule(raw: str) -> GoldenRule:
    match = re.fullmatch(r"\s*p\s*(>=|<=|==)\s*([1-9])\s*", raw)
    if not match:
        raise ValueError(f"unsupported golden rule: {raw!r}")
    op, value = match.group(1), int(match.group(2))
    return GoldenRule(
        value if op in (">=", "==") else None,
        value if op in ("<=", "==") else None,
        {"p": value} if op == "==" else None,
    )


def golden_passed(rule: GoldenRule | None, rating: RatingInput) -> bool:
    if rule is None:
        return True
    if rule.p_min is not None and rating.p < rule.p_min:
        return False
    if rule.p_max is not None and rating.p > rule.p_max:
        return False
    return all(
        {"p": rating.p, "a": rating.a, "d": rating.d}[axis] == value
        for axis, value in (rule.instructed or {}).items()
    )


def assess_page(
    items: list[PageItem],
    ratings: list[RatingInput],
    elapsed_seconds: float,
    previous_misses: list[int],
) -> QualityDecision:
    by_id = {r.text_id: r for r in ratings}
    golden_items = [x for x in items if x.kind == "golden"]
    miss = int(
        any(not golden_passed(x.golden_rule, by_id[x.text_id]) for x in golden_items)
    )
    recent = (previous_misses + [miss])[-5:]
    speed = elapsed_seconds < 90
    session = sum(recent) >= 2
    reasons = tuple(
        name
        for name, active in (("speed", speed), ("golden_2_of_5", session))
        if active
    )
    return QualityDecision(speed, bool(miss), speed, session, recent, reasons)
