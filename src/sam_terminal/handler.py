import base64
import binascii
import json
import logging
import os
from dataclasses import asdict, is_dataclass
from datetime import datetime
from urllib.parse import unquote, urlsplit

import ydb

from sam_terminal.domain import (
    Campaign,
    DuplicateSubmissionError,
    NotFoundError,
    PageExpiredError,
    PageOwnershipError,
    PageUnavailableError,
    ValidationError,
)
from sam_terminal.service import TerminalService
from sam_terminal.sessions import read_cookie, session_cookie
from sam_terminal.ydb_repository import YdbRepository


logger = logging.getLogger(__name__)
_service = None


class HttpError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def _json_response(status, payload, cookie=None):
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if cookie is not None:
        headers["Set-Cookie"] = cookie
    return {
        "statusCode": status,
        "headers": headers,
        "body": json.dumps(payload, ensure_ascii=False),
    }


def _campaign(payload, active):
    if not isinstance(payload, dict):
        raise HttpError(400, "Bad request")
    raw = payload.get("campaign")
    if raw is None:
        return active
    try:
        campaign = Campaign(raw)
    except (TypeError, ValueError):
        raise HttpError(400, "Invalid campaign") from None
    if campaign != active:
        raise HttpError(400, "Campaign is not active")
    return campaign


def _active_campaign():
    configured = os.environ.get("SAM15_CAMPAIGN")
    if not configured:
        raise HttpError(500, "Internal server error")
    try:
        return Campaign(configured)
    except ValueError:
        raise HttpError(500, "Internal server error") from None


def _session_json(session):
    if is_dataclass(session):
        session = asdict(session)
    result = {}
    for key in ("campaign", "pages_submitted", "status"):
        if key in session:
            value = session[key]
            result[key] = value.value if isinstance(value, Campaign) else value
    return result


def _page_json(page):
    if is_dataclass(page):
        page = asdict(page)
    result = {
        "page_id": page["page_id"],
        "items": [
            {"text_id": item["text_id"], "text": item.get("text", "")}
            for item in page["items"]
        ],
    }
    expires_at = page.get("expires_at")
    if isinstance(expires_at, datetime):
        result["expires_at"] = expires_at.isoformat()
    elif expires_at is not None:
        result["expires_at"] = expires_at
    return result


def _submission_json(result):
    if is_dataclass(result):
        result = asdict(result)
    return {
        key: result[key]
        for key in ("page_id", "duplicate", "pages_submitted", "finished")
        if key in result
    }


def _submit_path(path):
    prefix = "/api/pages/"
    suffix = "/submit"
    if not path.startswith(prefix) or not path.endswith(suffix):
        return None
    page_id = path[len(prefix) : -len(suffix)]
    if not page_id or "/" in page_id:
        return None
    return unquote(page_id)


def route(method, path, payload, cookie_header, service, path_params=None):
    try:
        method = method.upper()
        active = _active_campaign()
        if method == "GET" and path == "/api/health":
            try:
                return _json_response(200, service.health())
            except Exception as exc:
                logger.error("Health check failed: %s", type(exc).__name__)
                return _json_response(503, {"error": "Health check failed"})

        if path == "/api/session" and method in ("GET", "POST"):
            campaign = _campaign(payload, active)
            token = read_cookie(cookie_header, campaign)
            if method == "POST":
                if not isinstance(payload, dict) or payload.get("consent") is not True:
                    raise HttpError(400, "Consent is required")
                if token:
                    try:
                        session = service.session_state(campaign, token)
                    except NotFoundError:
                        pass
                    else:
                        return _json_response(
                            200, _session_json(session), session_cookie(campaign, token)
                        )
                token, session = service.create_session(campaign, True)
                return _json_response(
                    201, _session_json(session), session_cookie(campaign, token)
                )
            return _json_response(200, _session_json(service.session_state(campaign, token)))

        if method == "POST" and path == "/api/pages":
            campaign = _campaign(payload, active)
            token = read_cookie(cookie_header, campaign)
            page = service.next_page(campaign, token)
            return _json_response(200, {"finished": True} if page is None else _page_json(page))

        page_id = None
        if method == "POST":
            if path_params and path_params.get("page_id"):
                page_id = path_params["page_id"]
            elif path.startswith("/api/pages/"):
                page_id = _submit_path(path)
        if page_id is not None:
            campaign = _campaign(payload, active)
            token = read_cookie(cookie_header, campaign)
            ratings = payload.get("ratings") if isinstance(payload, dict) else None
            result = service.submit(campaign, token, page_id, ratings)
            return _json_response(200, _submission_json(result))

        raise HttpError(404, "Not found")
    except HttpError as exc:
        return _json_response(exc.status, {"error": exc.message})
    except ValidationError as exc:
        return _json_response(400, {"error": str(exc)})
    except PageOwnershipError:
        return _json_response(403, {"error": "Page belongs to another session"})
    except NotFoundError:
        return _json_response(404, {"error": "Not found"})
    except PageExpiredError:
        return _json_response(410, {"error": "Page reservation has expired"})
    except DuplicateSubmissionError:
        return _json_response(409, {"error": "Duplicate submission has different content"})
    except PageUnavailableError:
        return _json_response(409, {"error": "Page is not available"})
    except Exception as exc:
        logger.error("Request failed: %s", type(exc).__name__)
        return _json_response(500, {"error": "Internal server error"})


def _get_service():
    global _service
    if _service is None:
        repository = YdbRepository.from_env(credentials=ydb.iam.MetadataUrlCredentials())
        _service = TerminalService(repository)
    return _service


def _header(headers, name):
    for key, value in (headers or {}).items():
        if key.lower() == name.lower():
            return value
    return None


def _event_path(event):
    if event.get("path"):
        return event["path"]
    return urlsplit(event.get("url", "")).path


def handler(event, context):
    try:
        method = event.get("httpMethod", "GET")
        path = _event_path(event)
        if method.upper() == "GET":
            payload = event.get("queryStringParameters") or {}
        else:
            raw_body = event.get("body") or ""
            if event.get("isBase64Encoded"):
                raw_body = base64.b64decode(raw_body, validate=True).decode("utf-8")
            payload = json.loads(raw_body) if raw_body else {}
    except (ValueError, TypeError, UnicodeError, binascii.Error):
        return _json_response(400, {"error": "Malformed JSON body"})

    try:
        service = _get_service()
    except Exception as exc:
        logger.error("Service initialization failed: %s", type(exc).__name__)
        return _json_response(500, {"error": "Internal server error"})
    path_params = event.get("pathParams") or event.get("pathParameters") or {}
    return route(method, path, payload, _header(event.get("headers"), "cookie"), service, path_params)
