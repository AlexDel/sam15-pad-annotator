import hashlib
import hmac
import json
import os
import random
import uuid
from datetime import datetime, timezone
from pathlib import Path

import ydb

from sam_terminal.allocation import select_real_texts
from sam_terminal.domain import (
    Campaign,
    DuplicateSubmissionError,
    NotFoundError,
    PageExpiredError,
    PageItem,
    PageOwnershipError,
    PageUnavailableError,
    RatingInput,
    TextSpec,
    validate_ratings,
)
from sam_terminal.quality import QualityDecision, assess_page, parse_golden_rule
from sam_terminal.repository import Coverage, Page, Session, SubmissionResult


PAGE_LIMIT = 8
COVERAGE_TARGET = 15
REPEAT_RATE = 0.08


def _query(name, declarations, statement):
    return f"-- sam15:{name}\n{declarations}\n{statement}"


QUERIES = {
    "session.get": _query(
        "session.get",
        "DECLARE $campaign AS Utf8; DECLARE $token_hash AS Utf8;",
        "SELECT campaign, token_hash, created_at, last_seen, pages_submitted, status, recent_misses FROM sessions WHERE campaign=$campaign AND token_hash=$token_hash;",
    ),
    "session.by_token": _query(
        "session.by_token",
        "DECLARE $token_hash AS Utf8;",
        "SELECT campaign, token_hash, created_at, last_seen, pages_submitted, status, recent_misses FROM sessions WHERE token_hash=$token_hash;",
    ),
    "session.create": _query(
        "session.create",
        "DECLARE $campaign AS Utf8; DECLARE $token_hash AS Utf8; DECLARE $created_at AS Timestamp; DECLARE $last_seen AS Timestamp; DECLARE $pages_submitted AS Uint32; DECLARE $status AS Utf8; DECLARE $recent_misses AS Utf8;",
        "INSERT INTO sessions (campaign, token_hash, created_at, last_seen, pages_submitted, status, recent_misses) VALUES ($campaign, $token_hash, $created_at, $last_seen, $pages_submitted, $status, $recent_misses);",
    ),
    "session.touch": _query(
        "session.touch",
        "DECLARE $campaign AS Utf8; DECLARE $token_hash AS Utf8; DECLARE $now AS Timestamp;",
        "UPDATE sessions SET last_seen=$now WHERE campaign=$campaign AND token_hash=$token_hash;",
    ),
    "session.finish": _query(
        "session.finish",
        "DECLARE $campaign AS Utf8; DECLARE $token_hash AS Utf8; DECLARE $now AS Timestamp; DECLARE $status AS Utf8;",
        "UPDATE sessions SET last_seen=$now, status=$status WHERE campaign=$campaign AND token_hash=$token_hash;",
    ),
    "session.submit": _query(
        "session.submit",
        "DECLARE $campaign AS Utf8; DECLARE $token_hash AS Utf8; DECLARE $last_seen AS Timestamp; DECLARE $pages_submitted AS Uint32; DECLARE $status AS Utf8; DECLARE $recent_misses AS Utf8;",
        "UPDATE sessions SET last_seen=$last_seen, pages_submitted=$pages_submitted, status=$status, recent_misses=$recent_misses WHERE campaign=$campaign AND token_hash=$token_hash;",
    ),
    "text.upsert": _query(
        "text.upsert",
        "DECLARE $campaign AS Utf8; DECLARE $text_id AS Utf8; DECLARE $text AS Utf8; DECLARE $kind AS Utf8; DECLARE $quintile AS Utf8; DECLARE $golden_rule AS Utf8; DECLARE $active AS Bool;",
        "UPSERT INTO texts (campaign, text_id, text, kind, quintile, golden_rule, active) VALUES ($campaign, $text_id, $text, $kind, $quintile, $golden_rule, $active);",
    ),
    "text.list": _query(
        "text.list",
        "DECLARE $campaign AS Utf8; DECLARE $kind AS Utf8;",
        "SELECT campaign, text_id, text, kind, quintile, golden_rule, active FROM texts WHERE campaign=$campaign AND kind=$kind AND active;",
    ),
    "page.expire": _query(
        "page.expire",
        "DECLARE $campaign AS Utf8; DECLARE $now AS Timestamp;",
        "UPDATE pages SET status='expired' WHERE campaign=$campaign AND status='reserved' AND expires_at<=$now;",
    ),
    "page.active_count": _query(
        "page.active_count",
        "DECLARE $campaign AS Utf8; DECLARE $token_hash AS Utf8;",
        "SELECT COUNT(*) AS count FROM pages WHERE campaign=$campaign AND token_hash=$token_hash AND status IN ('reserved', 'submitted');",
    ),
    "page.total_count": _query(
        "page.total_count",
        "DECLARE $campaign AS Utf8; DECLARE $token_hash AS Utf8;",
        "SELECT COUNT(*) AS count FROM pages WHERE campaign=$campaign AND token_hash=$token_hash;",
    ),
    "page.insert": _query(
        "page.insert",
        "DECLARE $page_id AS Utf8; DECLARE $campaign AS Utf8; DECLARE $token_hash AS Utf8; DECLARE $status AS Utf8; DECLARE $issued_at AS Timestamp; DECLARE $expires_at AS Timestamp;",
        "INSERT INTO pages (page_id, campaign, token_hash, status, issued_at, expires_at) VALUES ($page_id, $campaign, $token_hash, $status, $issued_at, $expires_at);",
    ),
    "page.get": _query(
        "page.get",
        "DECLARE $page_id AS Utf8;",
        "SELECT page_id, campaign, token_hash, status, issued_at, expires_at, submitted_at, ratings_hash, quality_speed, quality_golden_miss, quality_exclude_page, quality_exclude_session, quality_recent_misses, quality_reasons FROM pages WHERE page_id=$page_id;",
    ),
    "page.submit": _query(
        "page.submit",
        "DECLARE $page_id AS Utf8; DECLARE $now AS Timestamp; DECLARE $ratings_hash AS Utf8; DECLARE $quality_speed AS Bool; DECLARE $quality_golden_miss AS Bool; DECLARE $quality_exclude_page AS Bool; DECLARE $quality_exclude_session AS Bool; DECLARE $quality_recent_misses AS Utf8; DECLARE $quality_reasons AS Utf8;",
        "UPDATE pages SET status='submitted', submitted_at=$now, ratings_hash=$ratings_hash, quality_speed=$quality_speed, quality_golden_miss=$quality_golden_miss, quality_exclude_page=$quality_exclude_page, quality_exclude_session=$quality_exclude_session, quality_recent_misses=$quality_recent_misses, quality_reasons=$quality_reasons WHERE page_id=$page_id;",
    ),
    "item.insert": _query(
        "item.insert",
        "DECLARE $page_id AS Utf8; DECLARE $position AS Uint32; DECLARE $text_id AS Utf8; DECLARE $kind AS Utf8; DECLARE $repeat_of AS Utf8;",
        "INSERT INTO page_items (page_id, position, text_id, kind, repeat_of) VALUES ($page_id, $position, $text_id, $kind, $repeat_of);",
    ),
    "item.list": _query(
        "item.list",
        "DECLARE $page_id AS Utf8;",
        "SELECT i.page_id AS page_id, i.position AS position, i.text_id AS text_id, i.kind AS kind, i.repeat_of AS repeat_of, t.golden_rule AS golden_rule, t.text AS text FROM page_items AS i JOIN pages AS p ON p.page_id=i.page_id JOIN texts AS t ON t.campaign=p.campaign AND t.text_id=i.text_id WHERE i.page_id=$page_id ORDER BY i.position;",
    ),
    "item.seen": _query(
        "item.seen",
        "DECLARE $campaign AS Utf8; DECLARE $token_hash AS Utf8;",
        "SELECT DISTINCT i.text_id AS text_id FROM page_items AS i JOIN pages AS p ON p.page_id=i.page_id WHERE p.campaign=$campaign AND p.token_hash=$token_hash AND i.kind='real';",
    ),
    "item.repeat_sources": _query(
        "item.repeat_sources",
        "DECLARE $campaign AS Utf8; DECLARE $token_hash AS Utf8;",
        "SELECT DISTINCT i.repeat_of AS text_id FROM page_items AS i JOIN pages AS p ON p.page_id=i.page_id WHERE p.campaign=$campaign AND p.token_hash=$token_hash AND i.kind='repeat';",
    ),
    "response.rated_real": _query(
        "response.rated_real",
        "DECLARE $campaign AS Utf8; DECLARE $token_hash AS Utf8;",
        "SELECT DISTINCT text_id FROM responses WHERE campaign=$campaign AND token_hash=$token_hash AND kind='real';",
    ),
    "response.insert": _query(
        "response.insert",
        "DECLARE $page_id AS Utf8; DECLARE $position AS Uint32; DECLARE $campaign AS Utf8; DECLARE $token_hash AS Utf8; DECLARE $text_id AS Utf8; DECLARE $kind AS Utf8; DECLARE $p AS Int32; DECLARE $a AS Int32; DECLARE $d AS Int32; DECLARE $submitted_at AS Timestamp; DECLARE $excluded AS Bool; DECLARE $reasons AS Utf8;",
        "INSERT INTO responses (page_id, position, campaign, token_hash, text_id, kind, p, a, d, submitted_at, excluded, reasons) VALUES ($page_id, $position, $campaign, $token_hash, $text_id, $kind, $p, $a, $d, $submitted_at, $excluded, $reasons);",
    ),
    "response.by_page": _query(
        "response.by_page",
        "DECLARE $page_id AS Utf8;",
        "SELECT page_id, position, campaign, token_hash, text_id, kind, p, a, d, submitted_at, excluded, reasons FROM responses WHERE page_id=$page_id ORDER BY position;",
    ),
    "response.count": _query(
        "response.count",
        "DECLARE $page_id AS Utf8;",
        "SELECT COUNT(*) AS count FROM responses WHERE page_id=$page_id;",
    ),
    "quality.insert": _query(
        "quality.insert",
        "DECLARE $campaign AS Utf8; DECLARE $token_hash AS Utf8; DECLARE $page_id AS Utf8; DECLARE $reason AS Utf8; DECLARE $created_at AS Timestamp;",
        "INSERT INTO quality_events (campaign, token_hash, page_id, reason, created_at) VALUES ($campaign, $token_hash, $page_id, $reason, $created_at);",
    ),
    "quality.count": _query(
        "quality.count",
        "",
        "SELECT COUNT(*) AS count FROM quality_events;",
    ),
    "coverage.rows": _query(
        "coverage.rows",
        "DECLARE $campaign AS Utf8; DECLARE $now AS Timestamp;",
        """SELECT t.campaign AS campaign, t.text_id AS text_id,
COALESCE(raw_counts.cnt, 0) AS raw,
COALESCE(clean_counts.cnt, 0) AS clean,
COALESCE(reserved_counts.cnt, 0) AS reserved
FROM texts AS t
LEFT JOIN (
SELECT campaign, text_id, COUNT(*) AS cnt FROM responses
WHERE campaign=$campaign AND kind='real' GROUP BY campaign, text_id
) AS raw_counts ON raw_counts.campaign=t.campaign AND raw_counts.text_id=t.text_id
LEFT JOIN (
SELECT r.campaign AS campaign, r.text_id AS text_id, COUNT(*) AS cnt
FROM responses AS r
LEFT JOIN quality_events AS q ON q.campaign=r.campaign AND q.token_hash=r.token_hash
WHERE r.campaign=$campaign AND r.kind='real' AND NOT r.excluded AND q.reason IS NULL
GROUP BY r.campaign, r.text_id
) AS clean_counts ON clean_counts.campaign=t.campaign AND clean_counts.text_id=t.text_id
LEFT JOIN (
SELECT p.campaign AS campaign, i.text_id AS text_id, COUNT(*) AS cnt
FROM page_items AS i JOIN pages AS p ON p.page_id=i.page_id
WHERE p.campaign=$campaign AND i.kind='real' AND p.status='reserved' AND p.expires_at>$now
GROUP BY p.campaign, i.text_id
) AS reserved_counts ON reserved_counts.campaign=t.campaign AND reserved_counts.text_id=t.text_id
WHERE t.campaign=$campaign AND t.kind='real' AND t.active ORDER BY t.text_id;""",
    ),
    "export.rows": _query(
        "export.rows",
        "DECLARE $campaign AS Utf8;",
        """SELECT r.campaign AS campaign, r.token_hash AS token_hash, r.page_id AS page_id, r.position AS position, r.text_id AS text_id, r.kind AS kind, i.repeat_of AS repeat_of,
r.p AS p, r.a AS a, r.d AS d, r.submitted_at AS submitted_at, r.excluded AS excluded, r.reasons AS reasons,
q.token_hash IS NOT NULL AS session_excluded
FROM responses AS r JOIN page_items AS i ON i.page_id=r.page_id AND i.position=r.position
LEFT JOIN (SELECT campaign, token_hash FROM quality_events GROUP BY campaign, token_hash) AS q ON q.campaign=r.campaign AND q.token_hash=r.token_hash
WHERE r.campaign=$campaign ORDER BY r.page_id, r.position;""",
    ),
    "integrity.duplicates": _query(
        "integrity.duplicates",
        "DECLARE $campaign AS Utf8;",
        "SELECT page_id, position, COUNT(*) AS count FROM responses WHERE campaign=$campaign GROUP BY page_id, position HAVING COUNT(*)>1;",
    ),
    "integrity.response_counts": _query(
        "integrity.response_counts",
        "DECLARE $campaign AS Utf8;",
        "SELECT p.page_id AS page_id, COUNT(r.position) AS count FROM pages AS p LEFT JOIN responses AS r ON r.page_id=p.page_id WHERE p.campaign=$campaign AND p.status='submitted' GROUP BY p.page_id HAVING COUNT(r.position)!=5;",
    ),
    "integrity.page_counts": _query(
        "integrity.page_counts",
        "DECLARE $campaign AS Utf8;",
        "SELECT s.token_hash AS token_hash, COUNT(p.page_id) AS count, s.pages_submitted AS recorded FROM sessions AS s LEFT JOIN (SELECT page_id, campaign, token_hash FROM pages WHERE status='submitted') AS p ON p.campaign=s.campaign AND p.token_hash=s.token_hash WHERE s.campaign=$campaign GROUP BY s.token_hash, s.pages_submitted HAVING COUNT(p.page_id)>8 OR s.pages_submitted>8 OR COUNT(p.page_id)!=s.pages_submitted;",
    ),
}


def _params(**values):
    return {f"${key}": value for key, value in values.items()}


def _utc(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1_000_000, tz=timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _ratings_hash(ratings):
    canonical = sorted((r.text_id, r.p, r.a, r.d) for r in ratings)
    payload = json.dumps(canonical, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(f"sam15-ratings-v1:{payload}".encode("utf-8")).hexdigest()


def _golden_rule_text(rule):
    if rule is None:
        return ""
    if rule.instructed and set(rule.instructed) == {"p"}:
        return f"p=={rule.instructed['p']}"
    if rule.p_min is not None:
        return f"p>={rule.p_min}"
    if rule.p_max is not None:
        return f"p<={rule.p_max}"
    raise ValueError("golden rule cannot be represented in YDB text storage")


def _session(row):
    return Session(
        Campaign(row["campaign"]),
        row["token_hash"],
        _utc(row["created_at"]),
        _utc(row["last_seen"]),
        int(row["pages_submitted"]),
        row["status"],
        tuple(json.loads(row["recent_misses"] or "[]")),
    )


def _text(row):
    campaign = Campaign(row["campaign"])
    raw_rule = row["golden_rule"] or ""
    quintile = int(row["quintile"]) if row["quintile"] else None
    return TextSpec(
        row["text_id"],
        row["text"],
        campaign,
        row["kind"],
        quintile,
        parse_golden_rule(raw_rule) if raw_rule else None,
    )


def _page_item(row):
    raw_rule = row.get("golden_rule") or ""
    return PageItem(
        row["text_id"],
        row["kind"],
        parse_golden_rule(raw_rule) if raw_rule else None,
        row["repeat_of"] or None,
        text=row.get("text", ""),
    )


class YdbRepository:
    def __init__(self, pool, database, rng_factory=None, driver=None):
        self.pool = pool
        self.database = database
        self.rng_factory = rng_factory or random.Random
        self.driver = driver

    @classmethod
    def from_env(cls, credentials=None):
        endpoint = os.environ.get("SAM15_YDB_ENDPOINT")
        database = os.environ.get("SAM15_YDB_DATABASE")
        if not endpoint or not database:
            raise RuntimeError("SAM15_YDB_ENDPOINT and SAM15_YDB_DATABASE are required")
        if credentials is None:
            token = os.environ.get("SAM15_YDB_IAM_TOKEN")
            if token:
                credentials = ydb.credentials.AccessTokenCredentials(token)
        if credentials is None:
            driver = ydb.Driver(endpoint=endpoint, database=database)
        else:
            driver = ydb.Driver(endpoint=endpoint, database=database, credentials=credentials)
        try:
            driver.wait(fail_fast=True)
        except Exception:
            driver.stop()
            raise
        return cls(ydb.SessionPool(driver), database, driver=driver)

    def close(self):
        if self.driver is not None:
            self.driver.stop()
            self.driver = None

    def apply_schema(self, path=None):
        schema_path = Path(path) if path else Path(__file__).with_name("schema.yql")
        statements = [x.strip() for x in schema_path.read_text().split(";") if x.strip()]

        def apply(session):
            for statement in statements:
                session.execute_scheme(statement)

        self.pool.retry_operation_sync(apply, ydb.RetrySettings(idempotent=True))

    def _rows(self, result_sets):
        rows = []
        for result_set in result_sets:
            columns = [column.name for column in result_set.columns]
            for row in result_set.rows:
                if isinstance(row, dict):
                    rows.append(dict(row))
                else:
                    rows.append({name: getattr(row, name) for name in columns})
        return rows

    def _execute(self, tx, name, **params):
        prepared = tx.session.prepare(QUERIES[name])
        return self._rows(tx.execute(prepared, _params(**params)))

    def _run(self, callback):
        def operation(session):
            with session.transaction(ydb.SerializableReadWrite()) as tx:
                result = callback(tx)
                tx.commit()
                return result

        return self.pool.retry_operation_sync(operation, ydb.RetrySettings(idempotent=True, max_retries=25))

    def create_session(self, campaign, token_hash, now):
        campaign = Campaign(campaign)
        now = _utc(now)
        if not token_hash:
            raise ValueError("token_hash must not be empty")

        def create(tx):
            existing = self._execute(tx, "session.get", campaign=campaign.value, token_hash=token_hash)
            if existing:
                return _session(existing[0])
            self._execute(
                tx,
                "session.create",
                campaign=campaign.value,
                token_hash=token_hash,
                created_at=now,
                last_seen=now,
                pages_submitted=0,
                status="active",
                recent_misses="[]",
            )
            return Session(campaign, token_hash, now, now, 0, "active", ())

        return self._run(create)

    def get_session(self, campaign, token_hash):
        campaign = Campaign(campaign)
        rows = self._run(
            lambda tx: self._execute(tx, "session.get", campaign=campaign.value, token_hash=token_hash)
        )
        if not rows:
            raise NotFoundError("missing session")
        return _session(rows[0])

    def upsert_texts(self, texts, active=True):
        texts = list(texts)

        def upsert(tx):
            for text in texts:
                self._execute(
                    tx,
                    "text.upsert",
                    campaign=text.campaign.value,
                    text_id=text.text_id,
                    text=text.text,
                    kind=text.kind,
                    quintile="" if text.quintile is None else str(text.quintile),
                    golden_rule=_golden_rule_text(text.golden_rule),
                    active=active,
                )

        self._run(upsert)

    def _coverage_rows(self, tx, campaign, now):
        return self._execute(tx, "coverage.rows", campaign=campaign.value, now=now)

    def _items(self, tx, page_id):
        return [_page_item(row) for row in self._execute(tx, "item.list", page_id=page_id)]

    def _page(self, row, items):
        return Page(
            row["page_id"],
            Campaign(row["campaign"]),
            tuple(items),
            _utc(row["issued_at"]),
            _utc(row["expires_at"]),
        )

    def issue_page(self, token_hash, now, expires_at):
        now = _utc(now)
        expires_at = _utc(expires_at)
        if expires_at <= now:
            raise ValueError("page expiry must be after issue time")

        def issue(tx):
            session_rows = self._execute(tx, "session.by_token", token_hash=token_hash)
            if not session_rows:
                raise NotFoundError("missing session")
            if len(session_rows) != 1:
                raise ValueError("ambiguous token hash across campaigns")
            session = _session(session_rows[0])
            if session.status != "active":
                return None
            self._execute(tx, "page.expire", campaign=session.campaign.value, now=now)
            active_count = int(
                self._execute(
                    tx,
                    "page.active_count",
                    campaign=session.campaign.value,
                    token_hash=token_hash,
                )[0]["count"]
            )
            if active_count >= PAGE_LIMIT:
                self._execute(
                    tx,
                    "session.finish",
                    campaign=session.campaign.value,
                    token_hash=token_hash,
                    now=now,
                    status="finished",
                )
                return None

            coverage = self._coverage_rows(tx, session.campaign, now)
            clean_counts = {x["text_id"]: int(x["clean"]) for x in coverage}
            reserved_counts = {x["text_id"]: int(x["reserved"]) for x in coverage}
            seen = {
                x["text_id"]
                for x in self._execute(
                    tx, "item.seen", campaign=session.campaign.value, token_hash=token_hash
                )
            }
            candidates = [
                _text(x)
                for x in self._execute(tx, "text.list", campaign=session.campaign.value, kind="real")
            ]
            rng = self.rng_factory()
            ordinary = select_real_texts(
                candidates, seen, clean_counts, reserved_counts, rng, target=COVERAGE_TARGET, size=4
            )
            goldens = [
                _text(x)
                for x in self._execute(tx, "text.list", campaign=session.campaign.value, kind="golden")
            ]
            if len(ordinary) < 4 or not goldens:
                self._execute(
                    tx,
                    "session.finish",
                    campaign=session.campaign.value,
                    token_hash=token_hash,
                    now=now,
                    status="finished",
                )
                return None

            items = [PageItem(x.text_id, "real", None, text=x.text) for x in ordinary]
            text_by_id = {text.text_id: text for text in candidates}
            repeat_sources = {
                x["text_id"]
                for x in self._execute(
                    tx, "item.repeat_sources", campaign=session.campaign.value, token_hash=token_hash
                )
            }
            rated = {
                x["text_id"]
                for x in self._execute(
                    tx, "response.rated_real", campaign=session.campaign.value, token_hash=token_hash
                )
            }
            total_pages = int(
                self._execute(
                    tx,
                    "page.total_count",
                    campaign=session.campaign.value,
                    token_hash=token_hash,
                )[0]["count"]
            )
            target_repeats = round((total_pages + 1) * 4 * REPEAT_RATE)
            available_repeats = sorted((rated - repeat_sources) & text_by_id.keys())
            repeat_count = min(
                4,
                len(available_repeats),
                max(0, target_repeats - len(repeat_sources)),
            )
            if repeat_count:
                for index, text_id in enumerate(rng.sample(available_repeats, repeat_count)):
                    items[-1 - index] = PageItem(
                        text_id, "repeat", None, text_id, text=text_by_id[text_id].text
                    )
            golden = rng.choice(goldens)
            items.append(PageItem(golden.text_id, "golden", golden.golden_rule, text=golden.text))
            rng.shuffle(items)
            page_id = str(uuid.uuid4())
            self._execute(
                tx,
                "page.insert",
                page_id=page_id,
                campaign=session.campaign.value,
                token_hash=token_hash,
                status="reserved",
                issued_at=now,
                expires_at=expires_at,
            )
            for position, item in enumerate(items):
                self._execute(
                    tx,
                    "item.insert",
                    page_id=page_id,
                    position=position,
                    text_id=item.text_id,
                    kind=item.kind,
                    repeat_of=item.repeat_of or "",
                )
            self._execute(
                tx, "session.touch", campaign=session.campaign.value, token_hash=token_hash, now=now
            )
            return Page(page_id, session.campaign, tuple(items), now, expires_at)

        return self._run(issue)

    def _duplicate_result(self, page_row, session):
        quality = QualityDecision(
            bool(page_row["quality_speed"]),
            bool(page_row["quality_golden_miss"]),
            bool(page_row["quality_exclude_page"]),
            bool(page_row["quality_exclude_session"]),
            list(json.loads(page_row["quality_recent_misses"])),
            tuple(json.loads(page_row["quality_reasons"])),
        )
        return SubmissionResult(
            page_row["page_id"],
            True,
            session.pages_submitted,
            session.status in ("finished", "blocked") or session.pages_submitted >= PAGE_LIMIT,
            quality,
        )

    def submit_page(self, token_hash, page_id, ratings, now):
        now = _utc(now)
        content_hash = _ratings_hash(ratings)

        def submit(tx):
            rows = self._execute(tx, "page.get", page_id=page_id)
            if not rows:
                raise NotFoundError("missing page")
            page_row = rows[0]
            if page_row["token_hash"] != token_hash:
                raise PageOwnershipError("page belongs to another session")
            session_rows = self._execute(
                tx, "session.get", campaign=page_row["campaign"], token_hash=token_hash
            )
            if not session_rows:
                raise PageOwnershipError("page belongs to another session")
            session = _session(session_rows[0])
            if page_row["status"] == "submitted":
                if not hmac.compare_digest(page_row["ratings_hash"] or "", content_hash):
                    raise DuplicateSubmissionError("duplicate submission has different content")
                return self._duplicate_result(page_row, session)
            if page_row["status"] == "expired":
                raise PageExpiredError("page reservation has expired")
            if page_row["status"] != "reserved":
                raise PageUnavailableError(f"page is {page_row['status']}")
            if now >= _utc(page_row["expires_at"]):
                raise PageExpiredError("page reservation has expired")
            items = self._items(tx, page_id)
            validated = validate_ratings(items, ratings)
            by_id = {rating.text_id: rating for rating in validated}
            quality = assess_page(
                items,
                list(validated),
                (now - _utc(page_row["issued_at"])).total_seconds(),
                list(session.recent_misses),
            )
            excluded = quality.exclude_page or quality.exclude_session
            reasons = json.dumps(list(quality.reasons), separators=(",", ":"))
            for position, item in enumerate(items):
                rating = by_id[item.text_id]
                self._execute(
                    tx,
                    "response.insert",
                    page_id=page_id,
                    position=position,
                    campaign=session.campaign.value,
                    token_hash=token_hash,
                    text_id=item.text_id,
                    kind=item.kind,
                    p=rating.p,
                    a=rating.a,
                    d=rating.d,
                    submitted_at=now,
                    excluded=excluded,
                    reasons=reasons,
                )
            if quality.exclude_session:
                self._execute(
                    tx,
                    "quality.insert",
                    campaign=session.campaign.value,
                    token_hash=token_hash,
                    page_id=page_id,
                    reason="golden_2_of_5",
                    created_at=now,
                )
            pages_submitted = session.pages_submitted + 1
            status = (
                "blocked"
                if quality.exclude_session
                else "finished"
                if session.status == "finished" or pages_submitted >= PAGE_LIMIT
                else "active"
            )
            self._execute(
                tx,
                "page.submit",
                page_id=page_id,
                now=now,
                ratings_hash=content_hash,
                quality_speed=quality.speed,
                quality_golden_miss=quality.golden_miss,
                quality_exclude_page=quality.exclude_page,
                quality_exclude_session=quality.exclude_session,
                quality_recent_misses=json.dumps(quality.recent_misses, separators=(",", ":")),
                quality_reasons=json.dumps(list(quality.reasons), separators=(",", ":")),
            )
            self._execute(
                tx,
                "session.submit",
                campaign=session.campaign.value,
                token_hash=token_hash,
                last_seen=now,
                pages_submitted=pages_submitted,
                status=status,
                recent_misses=json.dumps(quality.recent_misses, separators=(",", ":")),
            )
            return SubmissionResult(
                page_id,
                False,
                pages_submitted,
                status in ("finished", "blocked"),
                quality,
            )

        return self._run(submit)

    def count_responses(self, page_id):
        rows = self._run(lambda tx: self._execute(tx, "response.count", page_id=page_id))
        return int(rows[0]["count"])

    def count_quality_events(self):
        rows = self._run(lambda tx: self._execute(tx, "quality.count"))
        return int(rows[0]["count"])

    def coverage(self, campaign, now=None):
        campaign = Campaign(campaign)
        now = _utc(now or datetime.now(timezone.utc))
        rows = self._run(lambda tx: self._coverage_rows(tx, campaign, now))
        return [
            Coverage(
                campaign,
                row["text_id"],
                int(row["raw"]),
                int(row["clean"]),
                int(row["reserved"]),
                max(0, COVERAGE_TARGET - int(row["clean"]) - int(row["reserved"])),
            )
            for row in rows
        ]

    def export_rows(self, campaign, clean=False):
        campaign = Campaign(campaign)
        rows = self._run(lambda tx: self._execute(tx, "export.rows", campaign=campaign.value))
        exported = []
        for row in rows:
            if clean and (
                row["excluded"]
                or (row["session_excluded"] and row["kind"] in ("real", "repeat"))
            ):
                continue
            session_id = hashlib.sha256(
                f"sam15-export-v1:{campaign.value}:{row['token_hash']}".encode("utf-8")
            ).hexdigest()[:24]
            exported.append(
                {
                    "campaign": campaign.value,
                    "session_id": session_id,
                    "page_id": row["page_id"],
                    "position": int(row["position"]),
                    "text_id": row["text_id"],
                    "kind": row["kind"],
                    "repeat_of": row["repeat_of"] or None,
                    "p": int(row["p"]),
                    "a": int(row["a"]),
                    "d": int(row["d"]),
                    "submitted_at": _utc(row["submitted_at"]),
                    "excluded": bool(row["excluded"]),
                    "reasons": row["reasons"],
                    "repeat_flag": row["kind"] == "repeat",
                }
            )
        return exported

    def check_integrity(self, campaign):
        campaign = Campaign(campaign)

        def inspect(tx):
            return {
                "duplicates": self._execute(tx, "integrity.duplicates", campaign=campaign.value),
                "response_counts": self._execute(tx, "integrity.response_counts", campaign=campaign.value),
                "page_counts": self._execute(tx, "integrity.page_counts", campaign=campaign.value),
            }

        found = self._run(inspect)
        issues = [
            f"duplicate response ({row['page_id']}, {row['position']}): {int(row['count'])} rows"
            for row in found["duplicates"]
        ]
        issues.extend(
            f"wrong response count for page {row['page_id']}: expected 5, got {int(row['count'])}"
            for row in found["response_counts"]
        )
        issues.extend(
            f"more than eight pages or mismatched count for {row['token_hash']}: actual {int(row['count'])}, recorded {int(row['recorded'])}"
            for row in found["page_counts"]
        )
        issues.extend(
            f"coverage above 15 for {row.text_id}: {row.clean}"
            for row in self.coverage(campaign)
            if row.clean > COVERAGE_TARGET
        )
        return issues
