from datetime import datetime, timedelta, timezone

from sam_terminal.domain import Campaign, NotFoundError, RatingInput, ValidationError
from sam_terminal.sessions import new_token, token_hash


class TerminalService:
    def __init__(self, repository, clock=lambda: datetime.now(timezone.utc)):
        self.repository, self.clock = repository, clock

    def create_session(self, campaign: Campaign, consent: bool):
        if consent is not True:
            raise ValidationError("consent is required")
        token = new_token()
        hashed = token_hash(token)
        now = self.clock()
        self.repository.create_session(campaign, hashed, now)
        return token, self.repository.get_session(campaign, hashed)

    def session_state(self, campaign: Campaign, token: str):
        return self.repository.get_session(campaign, self._token_hash(token))

    def next_page(self, campaign: Campaign, token: str):
        hashed = self._token_hash(token)
        self.repository.get_session(campaign, hashed)
        now = self.clock()
        return self.repository.issue_page(hashed, now, now + timedelta(hours=24))

    def submit(self, campaign: Campaign, token: str, page_id: str, ratings):
        parsed = self._parse_ratings(ratings)
        hashed = self._token_hash(token)
        self.repository.get_session(campaign, hashed)
        return self.repository.submit_page(hashed, page_id, parsed, self.clock())

    def health(self):
        def select_one(session):
            with session.transaction() as tx:
                tx.execute("SELECT 1", commit_tx=True)

        self.repository.pool.retry_operation_sync(select_one)
        return {"status": "ok"}

    @staticmethod
    def _token_hash(token: str):
        if not token:
            raise NotFoundError("missing session")
        return token_hash(token)

    @staticmethod
    def _parse_ratings(ratings):
        if not isinstance(ratings, list) or len(ratings) != 5:
            raise ValidationError("ratings must contain five items")
        parsed = []
        for rating in ratings:
            if not isinstance(rating, dict) or set(rating) != {"text_id", "p", "a", "d"}:
                raise ValidationError("each rating must contain text_id, p, a and d")
            if not isinstance(rating["text_id"], str) or not rating["text_id"]:
                raise ValidationError("text_id must be a non-empty string")
            values = (rating["p"], rating["a"], rating["d"])
            if any(type(value) is not int or not 1 <= value <= 9 for value in values):
                raise ValidationError("P, A and D must be integers from 1 to 9")
            parsed.append(RatingInput(rating["text_id"], *values))
        return parsed
