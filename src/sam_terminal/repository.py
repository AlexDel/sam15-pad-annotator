from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from sam_terminal.domain import Campaign, PageItem, RatingInput
from sam_terminal.quality import QualityDecision


@dataclass(frozen=True)
class Session:
    campaign: Campaign
    token_hash: str
    created_at: datetime
    last_seen: datetime
    pages_submitted: int
    status: str
    recent_misses: tuple[int, ...]


@dataclass(frozen=True)
class Page:
    page_id: str
    campaign: Campaign
    items: tuple[PageItem, ...]
    issued_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class SubmissionResult:
    page_id: str
    duplicate: bool
    pages_submitted: int
    finished: bool
    quality: QualityDecision


@dataclass(frozen=True)
class Coverage:
    campaign: Campaign
    text_id: str
    raw: int
    clean: int
    reserved: int
    remaining: int


class Repository(Protocol):
    def create_session(self, campaign: Campaign, token_hash: str, now: datetime) -> Session:
        raise NotImplementedError

    def get_session(self, campaign: Campaign, token_hash: str) -> Session:
        raise NotImplementedError

    def issue_page(self, token_hash: str, now: datetime, expires_at: datetime) -> Page | None:
        raise NotImplementedError

    def submit_page(
        self, token_hash: str, page_id: str, ratings: list[RatingInput], now: datetime
    ) -> SubmissionResult:
        raise NotImplementedError

    def coverage(self, campaign: Campaign, now: datetime | None = None) -> list[Coverage]:
        raise NotImplementedError

    def export_rows(self, campaign: Campaign, clean: bool = False) -> list[dict]:
        raise NotImplementedError

    def check_integrity(self, campaign: Campaign) -> list[str]:
        raise NotImplementedError
