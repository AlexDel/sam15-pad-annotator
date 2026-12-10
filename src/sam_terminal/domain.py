from dataclasses import dataclass
from enum import StrEnum

class Campaign(StrEnum):
    PILOT = "pilot"
    MAIN = "main"

class ValidationError(ValueError):
    pass


class NotFoundError(KeyError):
    pass


class PageOwnershipError(PermissionError):
    pass


class DuplicateSubmissionError(ValueError):
    pass


class PageUnavailableError(ValueError):
    pass


class PageExpiredError(TimeoutError):
    pass


@dataclass(frozen=True)
class GoldenRule:
    p_min: int | None
    p_max: int | None
    instructed: dict[str, int] | None

@dataclass(frozen=True)
class TextSpec:
    text_id: str
    text: str
    campaign: Campaign
    kind: str
    quintile: int | None = None
    golden_rule: GoldenRule | None = None

@dataclass(frozen=True)
class PageItem:
    text_id: str
    kind: str
    golden_rule: GoldenRule | None
    repeat_of: str | None = None
    text: str = ""

@dataclass(frozen=True)
class RatingInput:
    text_id: str
    p: int
    a: int
    d: int

def validate_ratings(items: list[PageItem], ratings: list[RatingInput]) -> tuple[RatingInput, ...]:
    if len(ratings) != len(items) or {r.text_id for r in ratings} != {i.text_id for i in items}:
        raise ValidationError("ratings must match every issued page item exactly once")
    for rating in ratings:
        if any(type(v) is not int or not 1 <= v <= 9 for v in (rating.p, rating.a, rating.d)):
            raise ValidationError("P, A and D must be integers from 1 to 9")
    return tuple(ratings)
