# SAM Annotation Terminal Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build, deploy, and verify a public anonymous SAM annotation terminal that collects pilot and main PAD panels in serverless YDB and exports them into the existing `sphirot` research pipeline.

**Architecture:** A static HTML/CSS/JavaScript client is served from Object Storage through API Gateway. Python Cloud Functions provide session, page-issue, and idempotent submission APIs backed by transactional serverless YDB; local operator scripts import texts, report quality and coverage, and export raw and clean data.

**Tech Stack:** Python 3.12, YDB Python SDK (`ydb>=3.18,<4`), standard-library `unittest`, vanilla HTML/CSS/JavaScript, Yandex Cloud Functions, API Gateway, Object Storage, serverless YDB, Terraform.

## Global Constraints

- One common HTTPS link; no participant login, registration, names, email, personal invitation tokens, or admin web UI.
- Anonymous session tokens are random, stored in `Secure; HttpOnly; SameSite=Lax` cookies, and only their SHA-256 hashes are stored in YDB.
- `pilot` and `main` sessions, cookies, seen-text histories, quality state, and eight-page limits are independent.
- Every page has four real-text slots and one golden text in random order. Ordinary real slots are unique within a session; approximately 8% are explicitly marked planned repeats and do not count as independent coverage. Every text requires integer P/A/D values in 1–9.
- A session receives at most eight pages and stops early when four eligible unique real texts are unavailable.
- The target is 15 clean independent panels per text; repeats and excluded responses do not count toward it.
- Reservations expire after 24 hours. Submission is transactional and idempotent; a repeated submission with identical content returns the original result, and changed content is rejected.
- A page submitted in under 90 server-measured seconds is excluded and blocks further pages. Two golden misses among the last five exclude all real responses from that session.
- Repeat inconsistency is the session median of all per-axis `|ΔP|`, `|ΔA|`, `|ΔD|` values; values above three are a sensitivity-analysis flag, not an automatic exclusion.
- Raw responses are immutable. Exports include both full and clean datasets with reproducible exclusion reasons.
- Cloud resources are only Object Storage, API Gateway, Cloud Functions, serverless YDB, service accounts, logging, and their required IAM/network configuration; no VM or admin API.
- All new commit messages are English.
- Run Python commands from the repository root with `PYTHONPATH=src`; use `.venv/bin/python` and do not commit `.env`, Terraform state, deployment ZIPs, exported participant data, or credentials.

## File Structure

- `sam15/src/sam_terminal/domain.py`: campaign, text, page, rating, and validation contracts.
- `sam15/src/sam_terminal/sessions.py`: token generation, hashing, cookie serialization, and constant-time token parsing helpers.
- `sam15/src/sam_terminal/allocation.py`: deterministic pure selection and repeat-consistency calculations.
- `sam15/src/sam_terminal/quality.py`: golden-rule parsing, page/session quality decisions, and clean-export predicates.
- `sam15/src/sam_terminal/repository.py`: storage protocol and result contracts shared by HTTP and operator code.
- `sam15/src/sam_terminal/ydb_repository.py`: transactional YDB implementation and schema migration.
- `sam15/src/sam_terminal/service.py`: participant-facing application service over the storage protocol.
- `sam15/src/sam_terminal/handler.py`: Cloud Functions HTTP routing, cookies, JSON errors, and health checks.
- `sam15/web/index.html`, `styles.css`, `app.js`: responsive consent and SAM interface.
- `sam15/scripts/terminal.py`: `import-texts`, `status`, `export`, and `check` operator commands.
- `sam15/scripts/cloud_e2e.py`: real deployed-link workflow and concurrency checks.
- `src/padd/schema.py`, `src/padd/gold.py`: SAM 1–9 scale support and `sam15` gold-set integration.
- `sam15/infra/main/`: reproducible Yandex Cloud resources and API Gateway specification.
- `sam15/tests/`: standard-library unit and contract tests; no new test framework.
- `sam15/requirements.txt`: the single new runtime dependency family, YDB SDK.

---

### Task 1: Domain contracts and rating validation

**Files:**
- Create: `sam15/requirements.txt`
- Create: `sam15/src/sam_terminal/__init__.py`
- Create: `sam15/src/sam_terminal/domain.py`
- Create: `sam15/tests/__init__.py`
- Create: `sam15/tests/test_domain.py`

**Interfaces:**
- Produces: `Campaign`, `TextSpec`, `GoldenRule`, `PageItem`, `RatingInput`, `validate_ratings(items, ratings)`.
- Later tasks consume these exact dataclasses and the `ValidationError` exception.

- [ ] **Step 1: Write failing domain tests**

```python
# sam15/tests/test_domain.py
import unittest
from sam_terminal.domain import Campaign, GoldenRule, PageItem, RatingInput, ValidationError, validate_ratings

class DomainTests(unittest.TestCase):
    def test_rejects_missing_and_out_of_range_ratings(self):
        items = [PageItem(f"t{i}", "real", None) for i in range(4)]
        items.append(PageItem("g1", "golden", GoldenRule(p_min=6, p_max=None, instructed=None)))
        good = [RatingInput(x.text_id, 5, 5, 5) for x in items]
        self.assertEqual(validate_ratings(items, good), tuple(good))
        with self.assertRaises(ValidationError):
            validate_ratings(items, good[:-1])
        bad = good.copy()
        bad[0] = RatingInput(bad[0].text_id, 0, 5, 5)
        with self.assertRaises(ValidationError):
            validate_ratings(items, bad)

    def test_campaign_values_are_stable(self):
        self.assertEqual([x.value for x in Campaign], ["pilot", "main"])

if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run the test and verify the missing-module failure**

Run: `PYTHONPATH=src:sam15/src .venv/bin/python -m unittest tests.sam15.test_domain -v`  
Expected: `ModuleNotFoundError: No module named 'sam_terminal'`.

- [ ] **Step 3: Add the dependency floor and complete domain implementation**

```text
# sam15/requirements.txt
ydb>=3.18,<4
```

```python
# sam15/src/sam_terminal/domain.py
from dataclasses import dataclass
from enum import StrEnum

class Campaign(StrEnum):
    PILOT = "pilot"
    MAIN = "main"

class ValidationError(ValueError):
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
```

Keep `sam15/src/sam_terminal/__init__.py` and `sam15/tests/__init__.py` empty.

- [ ] **Step 4: Run domain tests**

Run: `PYTHONPATH=src:sam15/src .venv/bin/python -m unittest tests.sam15.test_domain -v`  
Expected: two tests pass.

- [ ] **Step 5: Commit**

```bash
git add sam15/requirements.txt sam15/src/sam_terminal sam15/tests
git commit -m "feat: add SAM terminal domain contracts"
```

### Task 2: Anonymous session tokens and campaign cookies

**Files:**
- Create: `sam15/src/sam_terminal/sessions.py`
- Create: `sam15/tests/test_sessions.py`

**Interfaces:**
- Produces: `new_token() -> str`, `token_hash(token: str) -> str`, `cookie_name(campaign)`, `session_cookie(campaign, token, max_age=7_776_000)`, `read_cookie(header, campaign)`.

- [ ] **Step 1: Write failing token and cookie tests**

```python
import unittest
from sam_terminal.domain import Campaign
from sam_terminal.sessions import cookie_name, new_token, read_cookie, session_cookie, token_hash

class SessionTests(unittest.TestCase):
    def test_tokens_are_unique_and_only_hash_is_stable(self):
        a, b = new_token(), new_token()
        self.assertNotEqual(a, b)
        self.assertGreaterEqual(len(a), 32)
        self.assertEqual(token_hash(a), token_hash(a))
        self.assertNotEqual(token_hash(a), token_hash(b))

    def test_campaign_cookies_do_not_overlap(self):
        pilot = session_cookie(Campaign.PILOT, "secret")
        self.assertIn("HttpOnly", pilot)
        self.assertIn("Secure", pilot)
        self.assertIn("SameSite=Lax", pilot)
        self.assertEqual(read_cookie(pilot.split(";", 1)[0], Campaign.PILOT), "secret")
        self.assertIsNone(read_cookie(pilot.split(";", 1)[0], Campaign.MAIN))
        self.assertNotEqual(cookie_name(Campaign.PILOT), cookie_name(Campaign.MAIN))
```

- [ ] **Step 2: Run and confirm failure**

Run: `PYTHONPATH=src:sam15/src .venv/bin/python -m unittest tests.sam15.test_sessions -v`  
Expected: missing `sam_terminal.sessions`.

- [ ] **Step 3: Implement token and cookie helpers**

```python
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
```

- [ ] **Step 4: Run tests**

Run: `PYTHONPATH=src:sam15/src .venv/bin/python -m unittest tests.sam15.test_sessions -v`  
Expected: all tests pass.

- [ ] **Step 5: Commit**

```bash
git add sam15/src/sam_terminal/sessions.py sam15/tests/test_sessions.py
git commit -m "feat: add anonymous campaign sessions"
```

### Task 3: Coverage-aware allocation and repeat metrics

**Files:**
- Create: `sam15/src/sam_terminal/allocation.py`
- Create: `sam15/tests/test_allocation.py`

**Interfaces:**
- Produces: `select_real_texts(candidates, seen_ids, clean_counts, reserved_counts, rng, target=15, size=4)`.
- Produces: `repeat_deltas(first, second)` and `repeat_consistency(pairs)`, where each pair contains two `RatingInput` objects for the same text.

- [ ] **Step 1: Write failing allocation and repeat tests**

```python
import random
import unittest
from sam_terminal.allocation import repeat_consistency, select_real_texts
from sam_terminal.domain import Campaign, RatingInput, TextSpec

class AllocationTests(unittest.TestCase):
    def setUp(self):
        self.texts = [TextSpec(f"t{i}", "text", Campaign.MAIN, "real") for i in range(6)]

    def test_excludes_seen_and_full_texts_and_balances_coverage(self):
        chosen = select_real_texts(self.texts, {"t0"}, {"t1": 15, "t2": 2, "t3": 1}, {"t2": 13}, random.Random(7))
        self.assertEqual({x.text_id for x in chosen}, {"t3", "t4", "t5"})
        self.assertEqual(len(chosen), 3)
        self.assertNotIn("t2", {x.text_id for x in chosen})

    def test_repeat_consistency_uses_median_of_all_axis_deltas(self):
        pairs = [(RatingInput("t", 1, 5, 9), RatingInput("t", 5, 5, 1))]
        result = repeat_consistency(pairs)
        self.assertEqual(result.overall_median, 4.0)
        self.assertEqual(result.per_axis["p"], 4.0)
        self.assertTrue(result.flagged)
```

- [ ] **Step 2: Run and confirm failure**

Run: `PYTHONPATH=src:sam15/src .venv/bin/python -m unittest tests.sam15.test_allocation -v`  
Expected: missing `sam_terminal.allocation`.

- [ ] **Step 3: Implement pure allocation and repeat calculations**

```python
import random
import statistics
from dataclasses import dataclass
from sam_terminal.domain import RatingInput, TextSpec

def select_real_texts(candidates, seen_ids, clean_counts, reserved_counts, rng, target=15, size=4):
    eligible = [t for t in candidates if t.text_id not in seen_ids and clean_counts.get(t.text_id, 0) + reserved_counts.get(t.text_id, 0) < target]
    ordered = sorted(eligible, key=lambda t: (clean_counts.get(t.text_id, 0) + reserved_counts.get(t.text_id, 0), rng.random(), t.text_id))
    return ordered[:size]

def repeat_deltas(first: RatingInput, second: RatingInput) -> dict[str, int]:
    if first.text_id != second.text_id:
        raise ValueError("repeat ratings must refer to the same text")
    return {"p": abs(first.p-second.p), "a": abs(first.a-second.a), "d": abs(first.d-second.d)}

@dataclass(frozen=True)
class RepeatConsistency:
    overall_median: float | None
    per_axis: dict[str, float | None]
    flagged: bool

def repeat_consistency(pairs: list[tuple[RatingInput, RatingInput]]) -> RepeatConsistency:
    deltas = [repeat_deltas(a, b) for a, b in pairs]
    values = [v for row in deltas for v in row.values()]
    per_axis = {axis: (float(statistics.median([r[axis] for r in deltas])) if deltas else None) for axis in ("p", "a", "d")}
    overall = float(statistics.median(values)) if values else None
    return RepeatConsistency(overall, per_axis, overall is not None and overall > 3)
```

- [ ] **Step 4: Run allocation tests**

Run: `PYTHONPATH=src:sam15/src .venv/bin/python -m unittest tests.sam15.test_allocation -v`  
Expected: all tests pass; the full candidate is never issued.

- [ ] **Step 5: Commit**

```bash
git add sam15/src/sam_terminal/allocation.py sam15/tests/test_allocation.py
git commit -m "feat: balance annotation coverage and repeats"
```

### Task 4: Reproducible quality decisions

**Files:**
- Create: `sam15/src/sam_terminal/quality.py`
- Create: `sam15/tests/test_quality.py`

**Interfaces:**
- Produces: `parse_golden_rule("p>=6" | "p<=4" | "p==3")`.
- Produces: `assess_page(items, ratings, elapsed_seconds, previous_misses) -> QualityDecision`.
- `QualityDecision` fields: `speed`, `golden_miss`, `exclude_page`, `exclude_session`, `recent_misses`, `reasons`.

- [ ] **Step 1: Write failing quality tests**

```python
import unittest
from sam_terminal.domain import GoldenRule, PageItem, RatingInput
from sam_terminal.quality import assess_page, parse_golden_rule

class QualityTests(unittest.TestCase):
    def items(self):
        return [PageItem(f"t{i}", "real", None) for i in range(4)] + [PageItem("g", "golden", parse_golden_rule("p>=6"))]

    def ratings(self, p=5):
        return [RatingInput(x.text_id, 9 if x.kind == "golden" else p, 5, 5) for x in self.items()]

    def test_speed_excludes_only_current_page(self):
        result = assess_page(self.items(), self.ratings(), 89, [])
        self.assertTrue(result.exclude_page)
        self.assertFalse(result.exclude_session)
        self.assertIn("speed", result.reasons)

    def test_two_of_last_five_exclude_whole_session(self):
        result = assess_page(self.items(), [RatingInput(x.text_id, 5, 5, 5) for x in self.items()], 120, [0, 1, 0, 0])
        self.assertTrue(result.golden_miss)
        self.assertTrue(result.exclude_session)
        self.assertEqual(result.recent_misses, [0, 1, 0, 0, 1])

    def test_single_miss_does_not_exclude_real_ratings(self):
        result = assess_page(self.items(), [RatingInput(x.text_id, 5, 5, 5) for x in self.items()], 120, [])
        self.assertFalse(result.exclude_page)
        self.assertFalse(result.exclude_session)

    def test_rule_parser_accepts_all_existing_golden_rules(self):
        self.assertEqual(parse_golden_rule("p<=4"), GoldenRule(None, 4, None))
        self.assertEqual(parse_golden_rule("p==3"), GoldenRule(3, 3, {"p": 3}))
```

- [ ] **Step 2: Run and confirm failure**

Run: `PYTHONPATH=src:sam15/src .venv/bin/python -m unittest tests.sam15.test_quality -v`  
Expected: missing `sam_terminal.quality`.

- [ ] **Step 3: Implement rules without `eval`**

```python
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
    return GoldenRule(value if op in (">=", "==") else None, value if op in ("<=", "==") else None, {"p": value} if op == "==" else None)

def golden_passed(rule: GoldenRule | None, rating: RatingInput) -> bool:
    if rule is None:
        return True
    if rule.p_min is not None and rating.p < rule.p_min:
        return False
    if rule.p_max is not None and rating.p > rule.p_max:
        return False
    return all({"p": rating.p, "a": rating.a, "d": rating.d}[axis] == value for axis, value in (rule.instructed or {}).items())

def assess_page(items: list[PageItem], ratings: list[RatingInput], elapsed_seconds: float, previous_misses: list[int]) -> QualityDecision:
    by_id = {r.text_id: r for r in ratings}
    golden_items = [x for x in items if x.kind == "golden"]
    miss = int(any(not golden_passed(x.golden_rule, by_id[x.text_id]) for x in golden_items))
    recent = (previous_misses + [miss])[-5:]
    speed = elapsed_seconds < 90
    session = sum(recent) >= 2
    reasons = tuple(name for name, active in (("speed", speed), ("golden_2_of_5", session)) if active)
    return QualityDecision(speed, bool(miss), speed, session, recent, reasons)
```

- [ ] **Step 4: Run quality tests**

Run: `PYTHONPATH=src:sam15/src .venv/bin/python -m unittest tests.sam15.test_quality -v`  
Expected: all tests pass.

- [ ] **Step 5: Commit**

```bash
git add sam15/src/sam_terminal/quality.py sam15/tests/test_quality.py
git commit -m "feat: implement reproducible annotation quality rules"
```

### Task 5: Transactional YDB storage

**Files:**
- Create: `sam15/src/sam_terminal/repository.py`
- Create: `sam15/src/sam_terminal/ydb_repository.py`
- Create: `sam15/src/sam_terminal/schema.yql`
- Create: `sam15/tests/test_repository_contract.py`
- Modify: `.gitignore`

**Interfaces:**
- Produces: `Repository.create_session(campaign, token_hash, now)`, `get_session`, `issue_page`, `submit_page`, `coverage`, `export_rows`, `check_integrity`.
- `submit_page` returns `SubmissionResult(page_id, duplicate, pages_submitted, finished, quality)`.
- YDB implementation uses `select_real_texts` and `assess_page`; all page issue/submission reads and writes run in one serializable transaction with SDK retry.

- [ ] **Step 1: Write a reusable repository contract test**

Use the real `YdbRepository` against a disposable test database. The contract runs only when `SAM15_YDB_ENDPOINT` and `SAM15_YDB_DATABASE` are set; otherwise it reports an explicit integration-test skip rather than pretending storage was verified.

```python
import os
import unittest
from datetime import datetime, timedelta, timezone
from sam_terminal.domain import Campaign, RatingInput
from sam_terminal.ydb_repository import YdbRepository

class RepositoryContract(unittest.TestCase):
    def setUp(self):
        if not os.environ.get("SAM15_YDB_ENDPOINT") or not os.environ.get("SAM15_YDB_DATABASE"):
            self.skipTest("disposable YDB integration environment is not configured")
        self.repo = YdbRepository.from_env()
        self.now = datetime.now(timezone.utc)

    def test_duplicate_submission_is_idempotent(self):
        session = self.repo.create_session(Campaign.PILOT, "hash", self.now)
        page = self.repo.issue_page(session.token_hash, self.now, self.now + timedelta(hours=24))
        ratings = [RatingInput(x.text_id, 5, 5, 5) for x in page.items]
        first = self.repo.submit_page(session.token_hash, page.page_id, ratings, self.now + timedelta(seconds=120))
        second = self.repo.submit_page(session.token_hash, page.page_id, ratings, self.now + timedelta(seconds=121))
        self.assertFalse(first.duplicate)
        self.assertTrue(second.duplicate)
        self.assertEqual(self.repo.count_responses(page.page_id), 5)

    def test_changed_duplicate_is_rejected(self):
        session = self.repo.create_session(Campaign.PILOT, "hash2", self.now)
        page = self.repo.issue_page(session.token_hash, self.now, self.now + timedelta(hours=24))
        ratings = [RatingInput(x.text_id, 5, 5, 5) for x in page.items]
        self.repo.submit_page(session.token_hash, page.page_id, ratings, self.now + timedelta(seconds=120))
        changed = [RatingInput(x.text_id, 6, x.a, x.d) for x in ratings]
        with self.assertRaises(ValueError):
            self.repo.submit_page(session.token_hash, page.page_id, changed, self.now + timedelta(seconds=121))
```

Add ownership, expired-page, eight-page, pilot-exhaustion, seen-text, reservation-release, planned-repeat, and concurrent-cap tests to the same contract. Expected invariant: no more than 15 clean-plus-reserved independent slots are issued per text except explicitly reported submission races.

- [ ] **Step 2: Run and confirm failure**

Run: `PYTHONPATH=src:sam15/src .venv/bin/python -m unittest tests.sam15.test_repository_contract -v`  
Expected: missing repository interfaces.

- [ ] **Step 3: Define the protocol, schema, and YDB implementation**

```python
# sam15/src/sam_terminal/repository.py
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from sam_terminal.domain import Campaign, PageItem, RatingInput
from sam_terminal.quality import QualityDecision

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

class Repository(Protocol):
    def create_session(self, campaign: Campaign, token_hash: str, now: datetime):
        raise NotImplementedError
    def get_session(self, campaign: Campaign, token_hash: str):
        raise NotImplementedError
    def issue_page(self, token_hash: str, now: datetime, expires_at: datetime) -> Page | None:
        raise NotImplementedError
    def submit_page(self, token_hash: str, page_id: str, ratings: list[RatingInput], now: datetime) -> SubmissionResult:
        raise NotImplementedError
```

Create `schema.yql` with these exact logical keys:

```sql
CREATE TABLE sessions (campaign Utf8, token_hash Utf8, created_at Timestamp, last_seen Timestamp, pages_submitted Uint32, status Utf8, recent_misses Utf8, PRIMARY KEY(campaign, token_hash));
CREATE TABLE texts (campaign Utf8, text_id Utf8, text Utf8, kind Utf8, quintile Utf8, golden_rule Utf8, active Bool, PRIMARY KEY(campaign, text_id));
CREATE TABLE pages (page_id Utf8, campaign Utf8, token_hash Utf8, status Utf8, issued_at Timestamp, expires_at Timestamp, submitted_at Timestamp, ratings_hash Utf8, PRIMARY KEY(page_id));
CREATE TABLE page_items (page_id Utf8, position Uint32, text_id Utf8, kind Utf8, repeat_of Utf8, PRIMARY KEY(page_id, position));
CREATE TABLE responses (page_id Utf8, position Uint32, campaign Utf8, token_hash Utf8, text_id Utf8, kind Utf8, p Int32, a Int32, d Int32, submitted_at Timestamp, excluded Bool, reasons Utf8, PRIMARY KEY(page_id, position));
CREATE TABLE quality_events (campaign Utf8, token_hash Utf8, page_id Utf8, reason Utf8, created_at Timestamp, PRIMARY KEY(campaign, token_hash, page_id, reason));
```

Implement `YdbRepository` with `ydb.Driver`, `ydb.SessionPool`, and `retry_operation_sync`, including `YdbRepository.from_env()` for the endpoint/database variables and `count_responses(page_id)` for integrity tests. `issue_page` must re-read the session and counts inside the transaction, expire old reservations, and first choose four ordinary texts through `select_real_texts`; if fewer than four unique real texts are eligible, return `None` so the session finishes early. After four ordinary slots are available, a session with previous real ratings may replace some of those slots with repeats drawn without replacement from its already rated real texts. Schedule approximately 8% repeats across its total issued real slots; store each as `kind="repeat"` with `repeat_of` set and never increase independent coverage. Repeats never rescue a page when fewer than four unique candidates exist. Choose one active golden, insert page/items, and commit. `submit_page` must compare `ratings_hash` for duplicates, verify ownership/status/expiry, call `validate_ratings` and `assess_page`, insert all responses once, and update the session. Store the current page's exclusion fields at insertion. When `exclude_session` is true, insert an immutable `quality_events` row that makes all real responses from that session ineligible in export and coverage queries; never update historical `responses` rows. Commit once. Never use the old `pool_setup.py` `eval` rule execution.

Install the SDK and create the schema locally against a disposable test database:

```bash
.venv/bin/python -m pip install -r sam15/requirements.txt
export PYTHONPATH=src:sam15/src
.venv/bin/python -c 'from sam_terminal.ydb_repository import YdbRepository; print("YDB repository import OK")'
```

Add `.terraform/`, `*.tfstate*`, `sam15/deploy/`, `sam15/data/results_*.tsv`, and `data/raw/sam15*.tsv` to `.gitignore`.

- [ ] **Step 4: Run unit contract and real-YDB contract**

Run: `PYTHONPATH=src:sam15/src .venv/bin/python -m unittest tests.sam15.test_repository_contract -v`  
Expected: deterministic in-memory contract passes; real-YDB tests skip only when endpoint variables are absent. With test YDB variables present, every test must pass without skips.

- [ ] **Step 5: Commit**

```bash
git add sam15/src/sam_terminal/repository.py sam15/src/sam_terminal/ydb_repository.py sam15/src/sam_terminal/schema.yql sam15/tests/test_repository_contract.py .gitignore sam15/requirements.txt
git commit -m "feat: add transactional YDB annotation storage"
```

### Task 6: Participant service and Cloud Functions HTTP API

**Files:**
- Create: `sam15/src/sam_terminal/service.py`
- Create: `sam15/src/sam_terminal/handler.py`
- Create: `sam15/tests/test_api.py`

**Interfaces:**
- Produces: `TerminalService(repository, clock).create_session`, `session_state`, `next_page`, `submit`.
- Produces: Cloud Functions entrypoint `handler(event: dict, context: object) -> dict` with routes from the approved spec.

- [ ] **Step 1: Write failing HTTP contract tests**

Use `unittest.mock.Mock` for `TerminalService`; repository behavior is covered separately by Task 5. Test JSON body parsing and `Set-Cookie` exactly:

```python
import unittest
from unittest.mock import Mock
from sam_terminal.handler import route

class ApiTests(unittest.TestCase):
    def setUp(self):
        self.service = Mock()
        self.service.health.return_value = {"status": "ok"}
        self.service.create_session.return_value = ("secret", {"pages_submitted": 0})
        self.service.session_state.side_effect = KeyError("missing session")
    def test_health_does_not_expose_configuration(self):
        response = route("GET", "/api/health", {}, None, self.service)
        self.assertEqual(response["statusCode"], 200)
        self.assertNotIn("endpoint", response["body"])

    def test_session_creation_sets_campaign_cookie(self):
        response = route("POST", "/api/session", {"campaign": "pilot", "consent": True}, None, self.service)
        self.assertEqual(response["statusCode"], 201)
        self.assertIn("sam15_pilot=", response["headers"]["Set-Cookie"])

    def test_consent_is_required(self):
        response = route("POST", "/api/session", {"campaign": "pilot", "consent": False}, None, self.service)
        self.assertEqual(response["statusCode"], 400)

    def test_missing_session_is_404_not_silent_creation(self):
        response = route("GET", "/api/session", {"campaign": "pilot"}, None, self.service)
        self.assertEqual(response["statusCode"], 404)
```

Add tests for malformed JSON, wrong page owner, 15-value validation, finished sessions, duplicate submission, no leftover eligible texts, and no tokens in response bodies or logs.

- [ ] **Step 2: Run and confirm failure**

Run: `PYTHONPATH=src:sam15/src .venv/bin/python -m unittest tests.sam15.test_api -v`  
Expected: missing service and handler modules.

- [ ] **Step 3: Implement service and routing**

```python
# sam15/src/sam_terminal/service.py
from datetime import datetime, timedelta, timezone
from sam_terminal.domain import Campaign
from sam_terminal.sessions import new_token, token_hash

class TerminalService:
    def __init__(self, repository, clock=lambda: datetime.now(timezone.utc)):
        self.repository, self.clock = repository, clock

    def create_session(self, campaign: Campaign, consent: bool):
        if not consent:
            raise ValueError("consent is required")
        token = new_token()
        now = self.clock()
        self.repository.create_session(campaign, token_hash(token), now)
        return token, self.repository.get_session(campaign, token_hash(token))

    def next_page(self, campaign: Campaign, token: str):
        now = self.clock()
        return self.repository.issue_page(token_hash(token), now, now + timedelta(hours=24))
```

`handler.py` must provide `route(method, path, payload, cookie_header, service)` and the production `handler(event, context)`. Return JSON with `Content-Type: application/json; charset=utf-8`, explicit status codes 200/201/400/403/404/409/410/500, and no stack traces. `POST /api/session` accepts only the configured active campaign and `consent: true`; `GET` never creates a session. `GET /api/health` executes a YDB `SELECT 1` through `service.health()` and returns 503 when the query fails. Build `YdbRepository` lazily from `SAM15_YDB_ENDPOINT`, `SAM15_YDB_DATABASE`, and `SAM15_CAMPAIGN`, using the function service account metadata credentials.

- [ ] **Step 4: Run all unit tests**

Run: `PYTHONPATH=src:sam15/src .venv/bin/python -m unittest discover -s sam15/tests -v`  
Expected: all non-cloud tests pass.

- [ ] **Step 5: Commit**

```bash
git add sam15/src/sam_terminal/service.py sam15/src/sam_terminal/handler.py sam15/tests/test_api.py
git commit -m "feat: expose anonymous annotation HTTP API"
```

### Task 7: Responsive static SAM client

**Files:**
- Create: `sam15/web/index.html`
- Create: `sam15/web/styles.css`
- Create: `sam15/web/app.js`
- Create: `sam15/tests/test_static_client.py`

**Interfaces:**
- Consumes: Task 6 endpoints and their JSON fields.
- Reuses the exact scale labels, instruction meaning, and SVG geometry from `sam15/scripts/template.py`.

- [ ] **Step 1: Write failing static-client checks**

```python
import unittest
from pathlib import Path

class StaticClientTests(unittest.TestCase):
    def test_required_accessible_controls_and_mobile_layout_exist(self):
        html = Path("sam15/web/index.html").read_text()
        js = Path("sam15/web/app.js").read_text()
        css = Path("sam15/web/styles.css").read_text()
        self.assertIn('id="consent"', html)
        self.assertIn('id="task"', html)
        self.assertIn("Какое состояние эта история вызвала лично у вас?", js)
        self.assertIn('name: "pl"', js)
        self.assertIn('name: "ar"', js)
        self.assertIn('name: "dm"', js)
        self.assertIn("@media", css)
        self.assertIn("/api/pages/", js)
```

- [ ] **Step 2: Run and confirm failure**

Run: `.venv/bin/python -m unittest tests.sam15.test_static_client -v`  
Expected: missing static files.

- [ ] **Step 3: Implement the complete browser flow**

`index.html` contains two semantic `<main>` sections: consent with the 18+ checkbox and task/progress/final states. `app.js` implements these exact functions:

```javascript
async function api(path, options = {}) {
  const response = await fetch(path, {credentials: "same-origin", headers: {"Content-Type": "application/json"}, ...options});
  const body = await response.json();
  if (!response.ok) throw new Error(body.error || "Request failed");
  return body;
}

function selectedRatings(items) {
  return items.map(item => {
    const value = name => document.querySelector(`input[name="${name}-${item.text_id}"]:checked`)?.value;
    return {text_id: item.text_id, p: Number(value("pl")), a: Number(value("ar")), d: Number(value("dm"))};
  });
}

async function submitPage(page) {
  const ratings = selectedRatings(page.items);
  if (ratings.some(r => [r.p, r.a, r.d].some(v => v < 1 || v > 9))) throw new Error("Заполните все три шкалы для каждого текста");
  return api(`/api/pages/${encodeURIComponent(page.page_id)}/submit`, {method: "POST", body: JSON.stringify({ratings})});
}
```

Render five stories per page, three rows per story, nine radio positions 1–9, and inline SVG figures copied from `template._manikin`. Save `{page, ratings}` to `sessionStorage` after every change and restore it on reload; remove it only after a successful or duplicate submission. Show progress `N / 8`, a next-page button, and terminal messages for finished, blocked, expired, and network-error states. Never put the session token in JavaScript, local storage, URLs, or logs.

- [ ] **Step 4: Run static checks and a real browser smoke preview**

Run: `.venv/bin/python -m unittest tests.sam15.test_static_client -v`  
Expected: PASS. Serve `sam15/web` locally, open the preview in a browser at desktop and mobile viewport sizes, and verify all nine positions, required fields, draft restoration, and Russian copy visually.

- [ ] **Step 5: Commit**

```bash
git add sam15/web sam15/tests/test_static_client.py
git commit -m "feat: build responsive SAM annotation client"
```

### Task 8: Operator import, status, export, and integrity CLI

**Files:**
- Create: `sam15/scripts/terminal.py`
- Create: `sam15/tests/test_operator_cli.py`

**Interfaces:**
- Consumes: existing `pilot_texts.tsv`, `main_texts.tsv`, `golden.tsv`, and Task 5 `YdbRepository`.
- Produces: `import-texts --campaign pilot|main`, `status --campaign`, `export --campaign --output DIR`, `check --campaign`.
- Export files: `sam15_<campaign>_raw.tsv` and `sam15_<campaign>_clean.tsv`.

- [ ] **Step 1: Write failing parser and export tests**

Use six golden rows from the current `golden.tsv` and synthetic response rows. Assert stable columns:

```python
EXPECTED = ["campaign", "session_id", "page_id", "position", "text_id", "kind", "repeat_of", "p", "a", "d", "submitted_at", "excluded", "reasons", "repeat_flag"]
```

Test that raw export retains every response, clean export removes speed and two-of-five session responses, repeat-only flags remain clean, repeat rows do not increment independent coverage, session IDs are pseudonyms rather than token hashes, and `check` reports duplicate `(page_id, position)`, wrong response counts, coverage above 15, and more than eight pages.

- [ ] **Step 2: Run and confirm failure**

Run: `PYTHONPATH=src:sam15/src .venv/bin/python -m unittest tests.sam15.test_operator_cli -v`  
Expected: missing operator module.

- [ ] **Step 3: Implement CLI and TSV serialization**

```python
def parse_args(argv=None):
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("import-texts", "status", "export", "check"):
        command = commands.add_parser(name)
        command.add_argument("--campaign", choices=("pilot", "main"), required=True)
        if name == "export":
            command.add_argument("--output", type=Path, required=True)
    return parser.parse_args(argv)
```

`import-texts` parses golden rules with `parse_golden_rule`, uses upserts for text definitions, and never deletes responses. `status` prints raw, clean, reserved, and remaining panels per text plus session quality counts. `export` writes both files atomically via a temporary file and rename. `check` exits nonzero on any integrity violation. Credentials come from the local YDB SDK credential chain; no token is printed.

- [ ] **Step 4: Run CLI tests and help smoke check**

Run: `PYTHONPATH=src:sam15/src .venv/bin/python -m unittest tests.sam15.test_operator_cli -v && PYTHONPATH=src:sam15/src .venv/bin/python sam15/scripts/terminal.py --help`  
Expected: tests pass and all four commands appear.

- [ ] **Step 5: Commit**

```bash
git add sam15/scripts/terminal.py sam15/tests/test_operator_cli.py
git commit -m "feat: add SAM annotation operator commands"
```

### Task 9: SAM scale and gold-set integration

**Files:**
- Modify: `src/padd/schema.py`
- Modify: `src/padd/gold.py`
- Create: `sam15/tests/test_gold_integration.py`

**Interfaces:**
- Adds `RatingRecord.scale: Literal["pm5", "sam9"] = "pm5"` without changing old serialized records.
- `RatingRecord.pad_norm` returns `raw/5` for `pm5` and `(k−5)/4` for `sam9`.
- Adds `build_sam15(raw_path, out_dir)` that merges clean exported rows with existing gold texts and preserves anchor `tNNN` IDs and Pikabu `pk_*` IDs.

- [ ] **Step 1: Write failing scale and merge tests**

```python
import unittest
from padd.schema import RatingRecord

class SamScaleTests(unittest.TestCase):
    def test_sam9_normalization(self):
        rating = RatingRecord("pk_1", "anon", "sam15", "self", 1, 5, 9, scale="sam9")
        self.assertEqual(rating.pad_norm, (-1.0, 0.0, 1.0))

    def test_old_default_is_unchanged(self):
        rating = RatingRecord("t000", "r", "t3", "self", -5, 0, 5)
        self.assertEqual(rating.pad_norm, (-1.0, 0.0, 1.0))
```

Add a fixture test that imports one old anchor and one Pikabu text, exports clean `sam15` ratings, runs the gold build, and checks stable text IDs, `batch="sam15"`, `view="self"`, `n_meta=0`, and expected normalized panels.

- [ ] **Step 2: Run and confirm failure**

Run: `PYTHONPATH=src:sam15/src .venv/bin/python -m unittest tests.sam15.test_gold_integration -v`  
Expected: unexpected `scale` argument.

- [ ] **Step 3: Implement scale-aware gold records and SAM merge**

```python
# Add to RatingRecord in src/padd/schema.py
scale: Literal["pm5", "sam9"] = "pm5"

@property
def pad_norm(self) -> tuple[float, float, float]:
    if self.scale == "sam9":
        return tuple((v - 5) / 4.0 for v in self.pad_raw)
    if self.scale != "pm5":
        raise ValueError(f"unknown rating scale: {self.scale}")
    return tuple(to_norm(v) for v in self.pad_raw)
```

Implement `build_sam15` in `sam15_gold` using `csv.DictReader`, existing `read_jsonl`/`write_jsonl`, and only clean export rows with `kind="real"`. Validate 1–9 before constructing records. Generate `TextRecord(lang="ru", source="sam15", n_meta=0)`; copy `source_emotion` and text from existing gold for anchors, use `source_emotion="UNKNOWN"` for genre texts, and store campaign/original source IDs in `origin`. Exclude golden and repeat rows from `toloka_self` corpus construction while retaining them in the operator raw export.

- [ ] **Step 4: Run integration and existing gold regression**

Run: `PYTHONPATH=src:sam15/src .venv/bin/python -m unittest tests.sam15.test_gold_integration -v && PYTHONPATH=src:sam15/src .venv/bin/python -m padd.gold`  
Expected: new tests pass; existing build still reports 64 texts, 564 ratings, 378 self, 186 meta, and 19 deep-panel texts before SAM rows are merged.

- [ ] **Step 5: Commit**

```bash
git add src/padd/schema.py src/padd/gold.py sam15/tests/test_gold_integration.py
git commit -m "feat: integrate SAM15 panels with gold data"
```

### Task 10: Terraform deployment and function packaging

**Files:**
- Create: `sam15/infra/main/versions.tf`
- Create: `sam15/infra/main/variables.tf`
- Create: `sam15/infra/main/main.tf`
- Create: `sam15/infra/main/api.yaml.tftpl`
- Create: `sam15/infra/main/outputs.tf`
- Create: `sam15/scripts/deploy.py`
- Create: `sam15/docs/SAM15-TERMINAL.md`
- Create: `sam15/tests/test_deployment.py`
- Modify: `.gitignore`

**Interfaces:**
- Inputs: `folder_id`, `cloud_id`, `campaign`, `bucket_name`, and optional `zone` defaulting to `ru-central1-a`.
- Outputs: `base_url`, `database`, `endpoint`, `function_id`, `bucket`.
- Produces a ZIP containing `sam15/src/sam_terminal`, `src/padd` only if imported, and YDB SDK dependencies; handler setting is `sam_terminal/handler.handler` or the packaged equivalent explicitly declared in the deploy script.

- [ ] **Step 1: Add a deployment validation test**

Create a test that reads Terraform files and the API template and asserts resources `yandex_ydb_database_serverless`, `yandex_function`, `yandex_api_gateway`, `yandex_storage_bucket`, service accounts, `HttpOnly` cookie API behavior, no public bucket ACL, and no hard-coded credentials.

- [ ] **Step 2: Run validation and formatting before implementation**

Run: `.venv/bin/python -m unittest tests.sam15.test_deployment -v && terraform -chdir=sam15/infra/main validate`  
Expected: missing files/configuration failure.

- [ ] **Step 3: Implement infrastructure and packaging**

Terraform must create least-privilege service accounts, private Object Storage, Python 3.12 function, API Gateway integrations for static objects and `/api/*`, serverless YDB, function environment variables, and HTTPS `base_url`. The gateway—not the bucket or function—is the public entrypoint. Configure a conservative explicit `rateLimit` and Cloud Logging without request bodies.

`deploy.py` commands:

```text
sam15/scripts/deploy.py package
sam15/scripts/deploy.py deploy --campaign pilot
sam15/scripts/deploy.py outputs
```

`package` creates an ignored reproducible ZIP under `sam15/deploy/`; `deploy` runs `terraform init`, `validate`, and `apply` only with an explicit `--yes`; `outputs` prints nonsecret URL and resource IDs. Add `sam15/docs/SAM15-TERMINAL.md` with local `yc` authentication, required folder permissions, import, deploy, status, export, backup, rollback-by-redeploy, and pilot-to-main runbook. Do not store account tokens in this document.

- [ ] **Step 4: Validate deliverables**

Run: `.venv/bin/python -m unittest tests.sam15.test_deployment -v && terraform -chdir=sam15/infra/main fmt -check && terraform -chdir=sam15/infra/main validate && PYTHONPATH=src:sam15/src .venv/bin/python sam15/scripts/deploy.py package`  
Expected: all checks pass and the ignored ZIP contains the handler and runtime dependencies.

- [ ] **Step 5: Commit**

```bash
git add sam15/infra/main sam15/scripts/deploy.py sam15/docs/SAM15-TERMINAL.md sam15/tests/test_deployment.py .gitignore
git commit -m "feat: deploy SAM terminal to Yandex Cloud"
```

### Task 11: Real-cloud acceptance, concurrency, and pilot readiness

**Files:**
- Create: `sam15/scripts/cloud_e2e.py`
- Create: `sam15/docs/SAM15-PILOT-CHECKLIST.md`
- Modify: `README.md`
- Modify: `README.ru.md`

**Interfaces:**
- Consumes: deployed `base_url`, test campaign, operator CLI, and real serverless YDB.
- Produces: repeatable consent/session/page/submit/resume/duplicate/concurrency/export smoke command with no production-response deletion.

- [ ] **Step 1: Write the cloud acceptance script before deployment**

Implement `cloud_e2e.py --base-url URL --campaign pilot` with a fresh cookie jar. It must POST consent, issue a page, assert four real plus one golden, submit valid ratings, repeat the identical request and assert no duplication, verify resume in the same cookie jar, verify a new jar has no session, and exercise concurrent independent sessions against test texts. It writes no participant-like data into the real pilot campaign; use a disposable cloud test campaign/database.

- [ ] **Step 2: Run against the deployed test environment and capture failures**

Run: `PYTHONPATH=src:sam15/src .venv/bin/python sam15/scripts/cloud_e2e.py --base-url "$SAM15_TEST_URL" --campaign pilot`  
Expected before deployment: connection failure; after deployment all assertions must pass.

- [ ] **Step 3: Deploy and execute full acceptance**

```bash
yc config list
terraform -chdir=sam15/infra/main init
terraform -chdir=sam15/infra/main apply
PYTHONPATH=src:sam15/src .venv/bin/python sam15/scripts/terminal.py import-texts --campaign pilot
PYTHONPATH=src:sam15/src .venv/bin/python sam15/scripts/cloud_e2e.py --base-url "$SAM15_TEST_URL" --campaign pilot
PYTHONPATH=src:sam15/src .venv/bin/python sam15/scripts/terminal.py check --campaign pilot
```

Verify the actual link in mobile and desktop browsers, including 18+ consent, all SAM positions, draft reload recovery, 24-hour reservation behavior through a short test TTL, eight-page/five-page pilot termination, quality exclusions, and raw/clean exports. Run concurrent submissions and inspect YDB counts rather than relying only on HTTP success.

- [ ] **Step 4: Run the complete regression suite and document release evidence**

Run: `PYTHONPATH=src:sam15/src .venv/bin/python -m unittest discover -s sam15/tests -v && PYTHONPATH=src:sam15/src .venv/bin/python scripts/test_heads.py`  
Expected: all terminal tests and all pre-existing head checks pass. Record deployed URL, date, test result counts, export checksums, known limits, and the exact command output summaries in `sam15/docs/SAM15-PILOT-CHECKLIST.md`; never include participant responses or credentials. Add terminal commands and the 20-text pilot/200-text main coverage calculation to both READMEs.

- [ ] **Step 5: Commit and push the verified implementation**

```bash
git add sam15/scripts/cloud_e2e.py sam15/docs/SAM15-PILOT-CHECKLIST.md README.md README.ru.md
git commit -m "test: verify cloud SAM annotation workflow"
git push origin master
```

---

## Completion Boundary

Implementation is complete only when the real Cloud Functions/API Gateway/YDB deployment passes the browser and concurrent API workflows, operator integrity checks are clean, and a disposable-cloud-test export successfully enters the gold builder. Recruiting students and obtaining the real 20 × 15 pilot or 200 × 15 main panels are subsequent research operations, not conditions for claiming the software implementation is complete.

## Coverage Reference

- Pilot: 20 unique texts (16 genre + 4 anchors) × 15 clean independent panels = 300 independent real-text ratings; baseline 75 pages and 375 text judgments including goldens.
- Main: 200 unique texts (170 genre + 30 anchors) × 15 = 3000 independent real-text ratings; baseline 750 pages and 3750 judgments including goldens.
- Pilot texts are a subset of the main 200, not 20 additional unique texts. Sessions are nevertheless independent between pilot and main.
- Planned repeats, excluded pages/sessions, abandoned reservations, and replacement panels increase the required number of submissions beyond these baseline totals.
