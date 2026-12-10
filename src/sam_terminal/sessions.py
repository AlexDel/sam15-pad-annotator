import hashlib
import secrets
from http.cookies import SimpleCookie

from sam_terminal.domain import Campaign


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def cookie_name(campaign: Campaign) -> str:
    return f"sam15_{campaign.value}"


def session_cookie(campaign: Campaign, token: str, max_age: int = 7_776_000) -> str:
    return f"{cookie_name(campaign)}={token}; Path=/; Max-Age={max_age}; Secure; HttpOnly; SameSite=Lax"


def read_cookie(header: str | None, campaign: Campaign) -> str | None:
    if not header:
        return None
    parsed = SimpleCookie()
    parsed.load(header)
    morsel = parsed.get(cookie_name(campaign))
    return morsel.value if morsel else None
