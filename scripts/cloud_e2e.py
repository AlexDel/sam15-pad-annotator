"""Cloud acceptance checks for a deployed SAM15 annotation terminal.

Runs against the public HTTPS API of a DISPOSABLE test stack only: every
check writes participant-like rows (sessions, pages, responses). Never point
it at the real pilot/main campaign stacks. Standard library only
(urllib + http.cookiejar); no third-party dependencies.

Check groups (default: all):
    smoke             health, consent, page shape (4 real + 1 golden), valid
                      submission, identical re-submission without duplication,
                      resume in the same cookie jar, fresh-jar isolation
    concurrency       independent sessions in parallel + same-page submit race
    termination       full-session termination (5 pages on the pilot bank,
                      8-page cap on main)
    golden-exclusion  golden 2-of-5 session exclusion

Usage:
    PYTHONPATH=src:sam15/src python sam15/scripts/cloud_e2e.py --base-url URL --campaign pilot
"""

import argparse
import concurrent.futures
import csv
import hashlib
import http.cookiejar
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SAM15_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = SAM15_ROOT / "data"
BANKS = {"pilot": "pilot_texts.tsv", "main": "main_texts.tsv"}
GOLDEN_BANK = "golden.tsv"
PAGE_SIZE = 5
PAGE_LIMIT = 8
REQUEST_TIMEOUT = 60


class CloudError(Exception):
    """Transport-level failure: DNS, TLS, timeout, connection reset."""


class Client:
    """Minimal JSON HTTP client with its own cookie jar (one per session)."""

    def __init__(self, base_url):
        self.base_url = base_url.rstrip("/")
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def request(self, method, path, payload=None, cookie=None):
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"}
        if cookie is not None:
            headers["Cookie"] = cookie
        request = urllib.request.Request(self.base_url + path, data=body, method=method, headers=headers)
        try:
            with self.opener.open(request, timeout=REQUEST_TIMEOUT) as response:
                return response.status, json.loads(response.read().decode("utf-8")), response.headers
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"error": raw}
            return exc.code, payload, exc.headers
        except urllib.error.URLError as exc:
            raise CloudError(f"{method} {path}: {exc.reason}") from exc
        except TimeoutError as exc:
            raise CloudError(f"{method} {path}: timed out after {REQUEST_TIMEOUT}s") from exc

    def session_cookie(self, campaign):
        for cookie in self.jar:
            if cookie.name == f"sam15_{campaign}":
                return f"{cookie.name}={cookie.value}"
        return None


class Checker:
    def __init__(self):
        self.count = 0

    def ok(self, condition, label):
        self.count += 1
        if not condition:
            raise AssertionError(label)
        print(f"ok {self.count} - {label}")


def load_banks(campaign, data_dir):
    real_ids = set()
    with (Path(data_dir) / BANKS[campaign]).open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle, delimiter="\t"):
            real_ids.add(row["text_id"].strip())
    golden_rules = {}
    with (Path(data_dir) / GOLDEN_BANK).open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle, delimiter="\t"):
            golden_rules[row["text_id"].strip()] = parse_rule(row["rule"].strip())
    if not real_ids or not golden_rules:
        raise ValueError(f"empty text banks in {data_dir}")
    return real_ids, golden_rules


def parse_rule(raw):
    match = re.fullmatch(r"p\s*(>=|<=|==)\s*([1-9])", raw)
    if not match:
        raise ValueError(f"unsupported golden rule: {raw!r}")
    return match.group(1), int(match.group(2))


def golden_value(rule, passed):
    op, value = rule
    if op == ">=":
        return min(9, value + 1) if passed else 1
    if op == "<=":
        return max(1, value - 1) if passed else 9
    return value if passed else (9 if value == 1 else 1)


def varied_value(text_id, axis, salt):
    digest = hashlib.sha256(f"sam15-e2e:{salt}:{text_id}:{axis}".encode("utf-8")).hexdigest()
    return int(digest[:8], 16) % 9 + 1


def build_ratings(items, golden_rules, passed=True, salt=""):
    ratings = []
    for item in items:
        text_id = item["text_id"]
        if text_id in golden_rules:
            p = golden_value(golden_rules[text_id], passed)
        else:
            p = varied_value(text_id, "p", salt)
        ratings.append(
            {
                "text_id": text_id,
                "p": p,
                "a": varied_value(text_id, "a", salt),
                "d": varied_value(text_id, "d", salt),
            }
        )
    return ratings


def consent(client, campaign, checker, expect=201):
    status, body, headers = client.request("POST", "/api/session", {"campaign": campaign, "consent": True})
    checker.ok(status == expect, f"consent returns {expect}")
    checker.ok(
        body.get("campaign") == campaign and body.get("status") in ("active", "finished", "blocked"),
        "session state carries campaign and status",
    )
    return body, headers


def issue_page(client, checker, label="page"):
    status, body, _ = client.request("POST", "/api/pages", {})
    checker.ok(status == 200, f"{label}: issue returns 200")
    checker.ok(not body.get("finished"), f"{label}: session is not finished")
    items = body.get("items", [])
    checker.ok(len(items) == PAGE_SIZE, f"{label}: page has {PAGE_SIZE} items")
    checker.ok(all(item.get("text") for item in items), f"{label}: every item carries its story text")
    checker.ok(bool(body.get("page_id")) and bool(body.get("expires_at")), f"{label}: page id and expiry present")
    return body


def check_composition(page, real_ids, golden_rules, checker):
    ids = [item["text_id"] for item in page["items"]]
    golden = [text_id for text_id in ids if text_id in golden_rules]
    real = [text_id for text_id in ids if text_id in real_ids]
    checker.ok(len(golden) == 1, "page contains exactly one golden control")
    checker.ok(len(real) == PAGE_SIZE - 1, "page contains four real texts")
    checker.ok(len(set(ids)) == PAGE_SIZE, "page items are distinct")
    checker.ok(all(text_id in golden_rules or text_id in real_ids for text_id in ids), "every item comes from the campaign banks")


def submit(client, page_id, ratings, checker, label="submit"):
    path = f"/api/pages/{urllib.parse.quote(page_id)}/submit"
    status, body, _ = client.request("POST", path, {"ratings": ratings})
    checker.ok(status == 200, f"{label}: submission accepted (200)")
    return body


def run_smoke(base_url, campaign, real_ids, golden_rules, checker, submit_delay=0.0):
    client = Client(base_url)
    status, body, _ = client.request("GET", "/api/health")
    checker.ok(status == 200 and body.get("status") == "ok", "health endpoint returns ok")

    body, headers = consent(client, campaign, checker)
    checker.ok(body.get("pages_submitted") == 0, "new session starts with zero pages")
    cookie = headers.get("Set-Cookie", "")
    checker.ok(
        f"sam15_{campaign}=" in cookie and "HttpOnly" in cookie and "Secure" in cookie,
        "session cookie is set with HttpOnly and Secure",
    )

    page = issue_page(client, checker)
    check_composition(page, real_ids, golden_rules, checker)

    ratings = build_ratings(page["items"], golden_rules, passed=True, salt="smoke")
    if submit_delay:
        time.sleep(submit_delay)
    result = submit(client, page["page_id"], ratings, checker)
    checker.ok(result.get("duplicate") is False, "first submission is not a duplicate")
    checker.ok(result.get("pages_submitted") == 1, "first submission increments the page count")

    repeated = submit(client, page["page_id"], ratings, checker, label="re-submit")
    checker.ok(repeated.get("duplicate") is True, "identical re-submission is flagged duplicate")
    checker.ok(
        repeated.get("pages_submitted") == result.get("pages_submitted"),
        "identical re-submission does not duplicate responses",
    )

    status, body, _ = client.request("GET", "/api/session")
    checker.ok(
        status == 200 and body.get("pages_submitted") == 1 and body.get("status") == "active",
        "session resumes in the same cookie jar",
    )
    status, body, _ = client.request("POST", "/api/session", {"campaign": campaign, "consent": True})
    checker.ok(status == 200 and body.get("pages_submitted") == 1, "repeated consent resumes instead of recreating the session")

    fresh = Client(base_url)
    status, _, _ = fresh.request("GET", "/api/session")
    checker.ok(status == 404, "a fresh cookie jar has no session")
    status, _, _ = fresh.request("POST", "/api/pages", {})
    checker.ok(status == 404, "a fresh cookie jar cannot issue pages")


def run_one_session(base_url, campaign, golden_rules, salt, submit_delay=0.0):
    client = Client(base_url)
    status, body, _ = client.request("POST", "/api/session", {"campaign": campaign, "consent": True})
    if status != 201:
        raise AssertionError(f"concurrent consent failed: {status} {body}")
    status, page, _ = client.request("POST", "/api/pages", {})
    if status != 200 or page.get("finished"):
        raise AssertionError(f"concurrent page issue failed: {status} {page}")
    if submit_delay:
        time.sleep(submit_delay)
    ratings = build_ratings(page["items"], golden_rules, passed=True, salt=salt)
    path = f"/api/pages/{urllib.parse.quote(page['page_id'])}/submit"
    status, result, _ = client.request("POST", path, {"ratings": ratings})
    if status != 200:
        raise AssertionError(f"concurrent submit failed: {status} {result}")
    return {"page_id": page["page_id"], "result": result}


def run_concurrency(base_url, campaign, golden_rules, checker, sessions):
    with concurrent.futures.ThreadPoolExecutor(max_workers=sessions) as pool:
        outcomes = list(
            pool.map(lambda index: run_one_session(base_url, campaign, golden_rules, f"conc{index}"), range(sessions))
        )
    checker.ok(len(outcomes) == sessions, f"{sessions} concurrent independent sessions completed")
    checker.ok(
        all(outcome["result"].get("pages_submitted") == 1 for outcome in outcomes),
        "every concurrent session recorded exactly one page",
    )
    page_ids = [outcome["page_id"] for outcome in outcomes]
    checker.ok(len(set(page_ids)) == sessions, "concurrent sessions received distinct pages")

    client = Client(base_url)
    consent(client, campaign, checker)
    page = issue_page(client, checker, label="race page")
    ratings = build_ratings(page["items"], golden_rules, passed=True, salt="race")
    cookie = client.session_cookie(campaign)
    path = f"/api/pages/{urllib.parse.quote(page['page_id'])}/submit"
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(client.request, "POST", path, {"ratings": ratings}, cookie)
            for _ in range(2)
        ]
        race = [future.result() for future in futures]
    checker.ok(all(status == 200 for status, _, _ in race), "same-page race: both submissions return 200")
    duplicates = sorted(body.get("duplicate") for _, body, _ in race)
    checker.ok(duplicates == [False, True], "same-page race: exactly one submission is the duplicate")


def run_termination(base_url, campaign, golden_rules, checker, expect_pages):
    client = Client(base_url)
    consent(client, campaign, checker)
    pages = 0
    while True:
        status, body, _ = client.request("POST", "/api/pages", {})
        checker.ok(status == 200, f"termination page {pages + 1}: issue returns 200")
        if body.get("finished"):
            break
        pages += 1
        checker.ok(pages <= PAGE_LIMIT, "session never exceeds the eight-page cap")
        ratings = build_ratings(body["items"], golden_rules, passed=True, salt=f"term{pages}")
        result = submit(client, body["page_id"], ratings, checker, label=f"termination page {pages}")
        checker.ok(result.get("duplicate") is False, f"termination page {pages}: not a duplicate")
        if result.get("finished"):
            break
    checker.ok(pages == expect_pages, f"session terminates after exactly {expect_pages} pages")
    status, body, _ = client.request("POST", "/api/pages", {})
    checker.ok(status == 200 and body.get("finished") is True, "finished session receives no new pages")
    status, body, _ = client.request("GET", "/api/session")
    checker.ok(
        status == 200 and body.get("status") == "finished" and body.get("pages_submitted") == expect_pages,
        "finished session state is persisted",
    )


def run_golden_exclusion(base_url, campaign, golden_rules, checker):
    client = Client(base_url)
    consent(client, campaign, checker)
    results = []
    for index in (1, 2):
        page = issue_page(client, checker, label=f"golden-miss page {index}")
        ratings = build_ratings(page["items"], golden_rules, passed=False, salt=f"gx{index}")
        results.append(submit(client, page["page_id"], ratings, checker, label=f"golden-miss page {index}"))
    checker.ok(results[0].get("finished") is False, "first golden miss keeps the session active")
    checker.ok(results[1].get("finished") is True, "second golden miss in five pages finishes the session")
    status, body, _ = client.request("GET", "/api/session")
    checker.ok(status == 200 and body.get("status") == "blocked", "two golden misses in five pages block the session")
    status, body, _ = client.request("POST", "/api/pages", {})
    checker.ok(status == 200 and body.get("finished") is True, "blocked session receives no new pages")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True, help="public HTTPS URL of the disposable test stack")
    parser.add_argument("--campaign", choices=("pilot", "main"), default="pilot")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR, help="directory with the text banks")
    parser.add_argument("--sessions", type=int, default=4, help="concurrent independent sessions")
    parser.add_argument(
        "--submit-delay",
        type=float,
        default=0.0,
        help="seconds to wait between page issue and submit in the smoke check (use >90 to pass the speed rule)",
    )
    parser.add_argument(
        "--expect-pages",
        type=int,
        default=None,
        help="pages a full session submits before termination (default: 5 for pilot, 8 for main)",
    )
    parser.add_argument(
        "--checks",
        choices=("all", "smoke", "concurrency", "termination", "golden-exclusion"),
        default="all",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    base_url = args.base_url.rstrip("/")
    real_ids, golden_rules = load_banks(args.campaign, args.data_dir)
    expect_pages = args.expect_pages if args.expect_pages is not None else (5 if args.campaign == "pilot" else 8)
    checker = Checker()
    try:
        if args.checks in ("all", "smoke"):
            run_smoke(base_url, args.campaign, real_ids, golden_rules, checker, args.submit_delay)
        if args.checks in ("all", "concurrency"):
            run_concurrency(base_url, args.campaign, golden_rules, checker, args.sessions)
        if args.checks in ("all", "termination"):
            run_termination(base_url, args.campaign, golden_rules, checker, expect_pages)
        if args.checks in ("all", "golden-exclusion"):
            run_golden_exclusion(base_url, args.campaign, golden_rules, checker)
    except CloudError as exc:
        print(f"FAIL: connection failed: {exc}", file=sys.stderr)
        return 1
    except AssertionError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    print(f"PASS: {checker.count} checks passed against {base_url} (campaign {args.campaign})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
