import copy
import os
import random
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sam_terminal.domain import (
    Campaign,
    DuplicateSubmissionError,
    GoldenRule,
    NotFoundError,
    PageExpiredError,
    PageOwnershipError,
    RatingInput,
    TextSpec,
    ValidationError,
)
from sam_terminal.ydb_repository import YdbRepository


NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


class FakeAbort(Exception):
    pass


class FakeResultSet:
    def __init__(self, rows):
        self.rows = rows
        self.columns = []


class FakeTransaction:
    def __init__(self, pool, state):
        self.pool = pool
        self.state = state
        self.session = FakeSession()
        self.open = True

    def execute(self, query, parameters=None, commit_tx=False):
        self.current_query = query
        operation = query.splitlines()[0].split(":", 1)[1].strip()
        normalized = {key.lstrip("$"): value for key, value in (parameters or {}).items()}
        rows = self._dispatch(operation, normalized)
        return [FakeResultSet(rows)]

    def commit(self):
        if self.pool.abort_commits:
            self.pool.abort_commits -= 1
            raise FakeAbort("injected commit abort")
        self.open = False
        self.pool.commits += 1

    def rollback(self):
        self.open = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        if self.open:
            self.rollback()

    def _dispatch(self, operation, p):
        state = self.state
        sessions = state["sessions"]
        texts = state["texts"]
        pages = state["pages"]
        items = state["page_items"]
        responses = state["responses"]
        events = state["quality_events"]

        if operation == "session.get":
            row = sessions.get((p["campaign"], p["token_hash"]))
            return [copy.deepcopy(row)] if row else []
        if operation == "session.by_token":
            return [copy.deepcopy(x) for x in sessions.values() if x["token_hash"] == p["token_hash"]]
        if operation == "session.create":
            sessions[(p["campaign"], p["token_hash"])] = copy.deepcopy(p)
            return []
        if operation == "session.touch":
            sessions[(p["campaign"], p["token_hash"])]["last_seen"] = p["now"]
            return []
        if operation == "session.finish":
            sessions[(p["campaign"], p["token_hash"])]["status"] = p["status"]
            sessions[(p["campaign"], p["token_hash"])]["last_seen"] = p["now"]
            return []
        if operation == "session.submit":
            row = sessions[(p["campaign"], p["token_hash"])]
            row.update({k: p[k] for k in ("last_seen", "pages_submitted", "status", "recent_misses")})
            return []
        if operation == "text.upsert":
            texts[(p["campaign"], p["text_id"])] = copy.deepcopy(p)
            return []
        if operation == "text.list":
            return [
                copy.deepcopy(x)
                for x in texts.values()
                if x["campaign"] == p["campaign"] and x["kind"] == p["kind"] and x["active"]
            ]
        if operation == "page.expire":
            for row in pages.values():
                if row["campaign"] == p["campaign"] and row["status"] == "reserved" and row["expires_at"] <= p["now"]:
                    row["status"] = "expired"
            return []
        if operation == "page.active_count":
            count = sum(
                x["campaign"] == p["campaign"]
                and x["token_hash"] == p["token_hash"]
                and x["status"] in ("reserved", "submitted")
                for x in pages.values()
            )
            return [{"count": count}]
        if operation == "page.total_count":
            count = sum(
                x["campaign"] == p["campaign"] and x["token_hash"] == p["token_hash"]
                for x in pages.values()
            )
            return [{"count": count}]
        if operation == "page.insert":
            pages[p["page_id"]] = copy.deepcopy(p)
            return []
        if operation == "page.get":
            row = pages.get(p["page_id"])
            return [copy.deepcopy(row)] if row else []
        if operation == "page.submit":
            quality_fields = (
                "quality_speed",
                "quality_golden_miss",
                "quality_exclude_page",
                "quality_exclude_session",
                "quality_recent_misses",
                "quality_reasons",
            )
            pages[p["page_id"]].update(
                status="submitted",
                submitted_at=p["now"],
                ratings_hash=p["ratings_hash"],
                **{name: p[name] for name in quality_fields},
            )
            return []
        if operation == "item.insert":
            items.append(copy.deepcopy(p))
            return []
        if operation == "item.list":
            rows = sorted(
                [copy.deepcopy(x) for x in items if x["page_id"] == p["page_id"]],
                key=lambda x: x["position"],
            )
            page = pages[p["page_id"]]
            for row in rows:
                stored_text = texts[(page["campaign"], row["text_id"])]
                row["golden_rule"] = stored_text["golden_rule"]
                row["text"] = stored_text["text"]
            return rows
        if operation == "item.seen":
            owned = {
                x["page_id"]
                for x in pages.values()
                if x["campaign"] == p["campaign"] and x["token_hash"] == p["token_hash"]
            }
            ids = {x["text_id"] for x in items if x["page_id"] in owned and x["kind"] == "real"}
            return [{"text_id": x} for x in sorted(ids)]
        if operation == "item.repeat_sources":
            owned = {
                x["page_id"]
                for x in pages.values()
                if x["campaign"] == p["campaign"] and x["token_hash"] == p["token_hash"]
            }
            ids = {x["repeat_of"] for x in items if x["page_id"] in owned and x["kind"] == "repeat"}
            return [{"text_id": x} for x in sorted(ids)]
        if operation == "response.rated_real":
            ids = {
                x["text_id"]
                for x in responses
                if x["campaign"] == p["campaign"]
                and x["token_hash"] == p["token_hash"]
                and x["kind"] == "real"
            }
            return [{"text_id": x} for x in sorted(ids)]
        if operation == "response.insert":
            if any(x["page_id"] == p["page_id"] and x["position"] == p["position"] for x in responses):
                raise RuntimeError("duplicate response primary key")
            responses.append(copy.deepcopy(p))
            return []
        if operation == "response.by_page":
            return [copy.deepcopy(x) for x in responses if x["page_id"] == p["page_id"]]
        if operation == "response.count":
            return [{"count": sum(x["page_id"] == p["page_id"] for x in responses)}]
        if operation == "quality.insert":
            key = (p["campaign"], p["token_hash"], p["page_id"], p["reason"])
            if any((x["campaign"], x["token_hash"], x["page_id"], x["reason"]) == key for x in events):
                raise RuntimeError("immutable quality event already exists")
            events.append(copy.deepcopy(p))
            return []
        if operation == "quality.count":
            return [{"count": len(events)}]
        if operation == "coverage.rows":
            excluded_sessions = {(x["campaign"], x["token_hash"]) for x in events}
            rows = []
            for text in texts.values():
                if text["campaign"] != p["campaign"] or text["kind"] != "real" or not text["active"]:
                    continue
                key = (p["campaign"], text["text_id"])
                raw = sum(x["campaign"] == key[0] and x["text_id"] == key[1] and x["kind"] == "real" for x in responses)
                clean = sum(
                    x["campaign"] == key[0]
                    and x["text_id"] == key[1]
                    and x["kind"] == "real"
                    and not x["excluded"]
                    and (x["campaign"], x["token_hash"]) not in excluded_sessions
                    for x in responses
                )
                reserved = sum(
                    x["text_id"] == key[1]
                    and x["kind"] == "real"
                    and pages[x["page_id"]]["campaign"] == key[0]
                    and pages[x["page_id"]]["status"] == "reserved"
                    and pages[x["page_id"]]["expires_at"] > p["now"]
                    for x in items
                )
                rows.append({"campaign": key[0], "text_id": key[1], "raw": raw, "clean": clean, "reserved": reserved})
            return sorted(rows, key=lambda x: x["text_id"])
        if operation == "export.rows":
            by_position = {(x["page_id"], x["position"]): x for x in items}
            rows = []
            for response in responses:
                if response["campaign"] != p["campaign"]:
                    continue
                item = by_position[(response["page_id"], response["position"])]
                matching_events = [
                    x
                    for x in events
                    if x["campaign"] == response["campaign"]
                    and x["token_hash"] == response["token_hash"]
                ]
                if matching_events:
                    matching_events = matching_events[:1]
                for event in matching_events or [None]:
                    row = copy.deepcopy(response)
                    row.update(
                        repeat_of=item["repeat_of"],
                        session_excluded=event is not None,
                    )
                    rows.append(row)
            return sorted(rows, key=lambda x: (x["page_id"], x["position"]))
        if operation == "integrity.duplicates":
            counts = {}
            for x in responses:
                if x["campaign"] == p["campaign"]:
                    key = (x["page_id"], x["position"])
                    counts[key] = counts.get(key, 0) + 1
            return [{"page_id": k[0], "position": k[1], "count": v} for k, v in counts.items() if v > 1]
        if operation == "integrity.response_counts":
            return [
                {"page_id": page["page_id"], "count": sum(x["page_id"] == page["page_id"] for x in responses)}
                for page in pages.values()
                if page["campaign"] == p["campaign"]
                and page["status"] == "submitted"
                and sum(x["page_id"] == page["page_id"] for x in responses) != 5
            ]
        if operation == "integrity.page_counts":
            rows = []
            for (campaign, token), session in sessions.items():
                if campaign != p["campaign"]:
                    continue
                count = sum(
                    x["campaign"] == campaign and x["token_hash"] == token and x["status"] == "submitted"
                    for x in pages.values()
                )
                if count > 8 or session["pages_submitted"] > 8 or count != session["pages_submitted"]:
                    rows.append({"token_hash": token, "count": count, "recorded": session["pages_submitted"]})
            return rows
        raise AssertionError(f"unsupported fake YDB operation: {operation}")


class FakeSession:
    def prepare(self, query):
        return query

    def transaction(self, mode):
        return self.pool._transaction(mode)

    def execute_scheme(self, query):
        return None


class FakeSessionPool:
    def __init__(self):
        self.state = {name: {} for name in ("sessions", "texts", "pages")}
        self.state.update({name: [] for name in ("page_items", "responses", "quality_events")})
        self.lock = threading.RLock()
        self.abort_commits = 0
        self.commits = 0
        self.attempts = 0

    def _transaction(self, mode):
        self.mode = mode
        return FakeTransaction(self, self.working_state)

    def retry_operation_sync(self, callback, retry_settings=None):
        with self.lock:
            while True:
                self.attempts += 1
                committed = self.state
                self.working_state = copy.deepcopy(committed)
                try:
                    result = callback(self)
                    self.state = self.working_state
                    return result
                except FakeAbort:
                    self.state = committed
                    continue
                except Exception:
                    self.state = committed
                    raise

    def transaction(self, mode):
        return self._transaction(mode)


class RepositoryContract:
    def setUp(self):
        self.now = NOW
        self.repo = self.make_repository()
        self.counter = 0

    def make_repository(self):
        raise NotImplementedError

    def seed(self, campaign=Campaign.PILOT, real=12, prefix="t"):
        texts = [
            TextSpec(f"{prefix}{i}", f"{campaign.value}-{prefix}{i}", campaign, "real")
            for i in range(real)
        ]
        texts.append(
            TextSpec(
                f"{prefix}-golden",
                "golden",
                campaign,
                "golden",
                golden_rule=GoldenRule(6, None, None),
            )
        )
        self.repo.upsert_texts(texts)

    def token(self, label="session"):
        self.counter += 1
        return f"{label}-{self.counter}"

    def create(self, campaign=Campaign.PILOT, token=None):
        return self.repo.create_session(campaign, token or self.token(), self.now)

    def issue(self, session, at=None):
        at = at or self.now
        return self.repo.issue_page(session.token_hash, at, at + timedelta(hours=24))

    def ratings(self, page, golden_p=9):
        return [RatingInput(x.text_id, golden_p if x.kind == "golden" else 5, 5, 5) for x in page.items]

    def submit(self, session, page, at=None, golden_p=9):
        return self.repo.submit_page(
            session.token_hash,
            page.page_id,
            self.ratings(page, golden_p),
            at or self.now + timedelta(seconds=120),
        )

    def two_event_session(self):
        session = self.create()
        self.seed(real=12)
        pages = [self.issue(session) for _ in range(3)]
        self.assertTrue(all(pages))
        results = [
            self.submit(session, page, at=self.now + timedelta(seconds=120 * (index + 1)), golden_p=5)
            for index, page in enumerate(pages)
        ]
        self.assertEqual(self.repo.count_quality_events(), 2)
        return session, pages, results

    def test_create_and_get_session_are_campaign_scoped(self):
        pilot = self.create(Campaign.PILOT, "same-hash")
        main = self.create(Campaign.MAIN, "same-hash")
        self.assertEqual(self.repo.get_session(Campaign.PILOT, "same-hash"), pilot)
        self.assertEqual(self.repo.get_session(Campaign.MAIN, "same-hash"), main)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.issue(pilot)

    def test_duplicate_submission_is_idempotent_and_order_independent(self):
        session = self.create()
        self.seed()
        page = self.issue(session)
        first = self.submit(session, page)
        second = self.repo.submit_page(
            session.token_hash,
            page.page_id,
            list(reversed(self.ratings(page))),
            self.now + timedelta(seconds=121),
        )
        self.assertFalse(first.duplicate)
        self.assertTrue(second.duplicate)
        self.assertEqual(second.pages_submitted, 1)
        self.assertEqual(self.repo.count_responses(page.page_id), 5)

    def test_changed_duplicate_is_rejected_without_extra_rows(self):
        session = self.create()
        self.seed()
        page = self.issue(session)
        self.submit(session, page)
        changed = self.ratings(page)
        changed[0] = RatingInput(changed[0].text_id, 6, changed[0].a, changed[0].d)
        with self.assertRaisesRegex(DuplicateSubmissionError, "different content"):
            self.repo.submit_page(session.token_hash, page.page_id, changed, self.now + timedelta(seconds=121))
        self.assertEqual(self.repo.count_responses(page.page_id), 5)

    def test_missing_session_and_page_use_typed_not_found_errors(self):
        with self.assertRaises(NotFoundError):
            self.repo.get_session(Campaign.PILOT, "missing")
        with self.assertRaises(NotFoundError):
            self.repo.issue_page("missing", self.now, self.now + timedelta(hours=24))
        session = self.create()
        with self.assertRaises(NotFoundError):
            self.repo.submit_page(session.token_hash, "missing", [], self.now)

    def test_ownership_and_rating_validation_are_enforced(self):
        owner, other = self.create(), self.create()
        self.seed()
        page = self.issue(owner)
        with self.assertRaises(PageOwnershipError):
            self.repo.submit_page(other.token_hash, page.page_id, self.ratings(page), self.now + timedelta(seconds=120))
        bad = self.ratings(page)[:-1]
        with self.assertRaises(ValidationError):
            self.repo.submit_page(owner.token_hash, page.page_id, bad, self.now + timedelta(seconds=120))

    def test_expired_page_is_rejected_and_reservation_is_released(self):
        first, second = self.create(), self.create()
        self.seed(real=4)
        page = self.issue(first)
        self.assertEqual(page.expires_at - page.issued_at, timedelta(hours=24))
        later = self.now + timedelta(hours=24)
        with self.assertRaises(PageExpiredError):
            self.submit(first, page, at=later)
        replacement = self.issue(second, at=later)
        self.assertIsNotNone(replacement)
        self.assertEqual({x.text_id for x in replacement.items if x.kind == "real"}, {"t0", "t1", "t2", "t3"})
        self.assertEqual(self.repo.coverage(Campaign.PILOT, later)[0].reserved, 1)

    def test_eight_page_limit_counts_unsubmitted_reservations(self):
        session = self.create()
        self.seed(real=36)
        pages = [self.issue(session) for _ in range(8)]
        self.assertTrue(all(pages))
        self.assertIsNone(self.issue(session))
        self.assertEqual(self.repo.get_session(Campaign.PILOT, session.token_hash).status, "finished")

    def test_pilot_exhaustion_does_not_finish_main_campaign(self):
        pilot, main = self.create(Campaign.PILOT), self.create(Campaign.MAIN)
        self.seed(Campaign.PILOT, real=4)
        self.seed(Campaign.MAIN, real=8)
        first = self.issue(pilot)
        self.assertIsNotNone(first)
        self.assertIsNone(self.issue(pilot))
        self.assertEqual(self.repo.get_session(Campaign.PILOT, pilot.token_hash).status, "finished")
        result = self.submit(pilot, first)
        self.assertTrue(result.finished)
        self.assertEqual(self.repo.get_session(Campaign.PILOT, pilot.token_hash).status, "finished")
        self.assertIsNotNone(self.issue(main))

    def test_seen_real_texts_are_not_issued_again(self):
        session = self.create()
        self.seed(real=12)
        first = self.issue(session)
        self.submit(session, first)
        second = self.issue(session)
        first_ids = {x.text_id for x in first.items if x.kind == "real"}
        second_ids = {x.text_id for x in second.items if x.kind in ("real", "repeat")}
        repeated = {x.text_id for x in second.items if x.kind == "repeat"}
        self.assertEqual(second_ids & first_ids, repeated)
        self.assertEqual(len({x.text_id for x in second.items if x.kind == "real"} & first_ids), 0)

    def test_planned_repeat_replaces_only_after_four_unique_candidates(self):
        session = self.create()
        self.seed(real=8)
        first = self.issue(session)
        self.submit(session, first)
        second = self.issue(session)
        kinds = [x.kind for x in second.items]
        self.assertEqual(kinds.count("real"), 3)
        self.assertEqual(kinds.count("repeat"), 1)
        repeat = next(x for x in second.items if x.kind == "repeat")
        self.assertIn(repeat.repeat_of, {x.text_id for x in first.items if x.kind == "real"})
        self.assertEqual(repeat.text, f"pilot-{repeat.text_id}")
        self.assertEqual(sum(x.reserved for x in self.repo.coverage(Campaign.PILOT, self.now)), 3)

    def test_repeats_never_rescue_fewer_than_four_unique_candidates(self):
        session = self.create()
        self.seed(real=7)
        first = self.issue(session)
        self.submit(session, first)
        self.assertIsNone(self.issue(session))

    def test_concurrent_issue_caps_each_text_at_fifteen_reservations(self):
        self.seed(real=4)
        sessions = [self.create(token=f"concurrent-{i}") for i in range(20)]
        with ThreadPoolExecutor(max_workers=8) as executor:
            pages = list(executor.map(self.issue, sessions))
        self.assertEqual(sum(x is not None for x in pages), 15)
        self.assertTrue(all(x.reserved == 15 for x in self.repo.coverage(Campaign.PILOT, self.now)))

    def test_multiple_quality_events_do_not_multiply_export_rows(self):
        _, _, _ = self.two_event_session()
        rows = self.repo.export_rows(Campaign.PILOT)
        keys = [(x["page_id"], x["position"]) for x in rows]
        self.assertEqual(len(rows), 15)
        self.assertEqual(len(set(keys)), 15)

    def test_duplicate_of_older_page_returns_original_quality_after_later_exclusions(self):
        session, pages, results = self.two_event_session()
        duplicate = self.submit(
            session, pages[0], at=self.now + timedelta(seconds=480), golden_p=5
        )
        self.assertTrue(duplicate.duplicate)
        self.assertEqual(duplicate.quality, results[0].quality)
        self.assertFalse(duplicate.quality.exclude_session)
        self.assertEqual(self.repo.count_responses(pages[0].page_id), 5)

    def test_mixed_naive_and_aware_datetimes_are_normalized_to_utc(self):
        naive_now = self.now.replace(tzinfo=None)
        session = self.repo.create_session(Campaign.PILOT, self.token(), naive_now)
        self.seed(real=4)
        local_now = self.now.astimezone(timezone(timedelta(hours=7)))
        naive_expiry = (self.now + timedelta(hours=24)).replace(tzinfo=None)
        page = self.repo.issue_page(session.token_hash, local_now, naive_expiry)
        self.assertEqual(session.created_at, self.now)
        self.assertEqual(page.issued_at, self.now)
        self.assertEqual(page.expires_at, self.now + timedelta(hours=24))
        self.assertEqual(page.issued_at.tzinfo, timezone.utc)
        self.assertEqual(page.expires_at.tzinfo, timezone.utc)
        self.assertEqual(sum(x.reserved for x in self.repo.coverage(Campaign.PILOT, naive_now)), 4)
        local_submit = (self.now + timedelta(seconds=120)).astimezone(
            timezone(timedelta(hours=7))
        )
        result = self.repo.submit_page(
            session.token_hash, page.page_id, self.ratings(page), local_submit
        )
        self.assertFalse(result.duplicate)
        stored = self.repo.export_rows(Campaign.PILOT)[0]
        self.assertEqual(stored["submitted_at"], self.now + timedelta(seconds=120))
        self.assertEqual(stored["submitted_at"].tzinfo, timezone.utc)

    def test_whole_session_exclusion_is_immutable_and_retroactive(self):
        session = self.create()
        self.seed(real=12)
        first = self.issue(session)
        self.submit(session, first, golden_p=5)
        second = self.issue(session)
        result = self.submit(session, second, at=self.now + timedelta(seconds=240), golden_p=5)
        self.assertTrue(result.quality.exclude_session)
        raw = self.repo.export_rows(Campaign.PILOT)
        clean = self.repo.export_rows(Campaign.PILOT, clean=True)
        first_raw = next(x for x in raw if x["page_id"] == first.page_id and x["kind"] == "real")
        self.assertFalse(first_raw["excluded"])
        self.assertEqual(len(raw), 10)
        self.assertFalse([x for x in clean if x["kind"] in ("real", "repeat")])
        self.assertTrue(all(x.clean == 0 for x in self.repo.coverage(Campaign.PILOT, self.now)))
        self.assertEqual(self.repo.count_quality_events(), 1)
        self.submit(session, second, at=self.now + timedelta(seconds=241), golden_p=5)
        self.assertEqual(self.repo.count_quality_events(), 1)

    def test_speed_excludes_only_current_page(self):
        session = self.create()
        self.seed()
        page = self.issue(session)
        result = self.submit(session, page, at=self.now + timedelta(seconds=89))
        self.assertTrue(result.quality.exclude_page)
        self.assertFalse(result.quality.exclude_session)
        self.assertEqual(len(self.repo.export_rows(Campaign.PILOT, clean=True)), 0)
        self.assertEqual(len(self.repo.export_rows(Campaign.PILOT)), 5)

    def test_issued_page_contains_stored_story_text(self):
        session = self.create()
        self.seed(real=4)
        page = self.issue(session)
        expected = {f"t{i}": f"pilot-t{i}" for i in range(4)}
        expected["t-golden"] = "golden"
        self.assertEqual({item.text_id: item.text for item in page.items}, expected)

    def test_campaign_texts_coverage_and_exports_are_isolated(self):
        pilot, main = self.create(Campaign.PILOT), self.create(Campaign.MAIN)
        self.seed(Campaign.PILOT, real=4)
        self.seed(Campaign.MAIN, real=4)
        pilot_page, main_page = self.issue(pilot), self.issue(main)
        expected_ids = {"t0", "t1", "t2", "t3", "t-golden"}
        self.assertEqual({x.text_id for x in pilot_page.items}, expected_ids)
        self.assertEqual({x.text_id for x in main_page.items}, expected_ids)
        self.submit(pilot, pilot_page)
        self.submit(main, main_page)
        self.assertEqual(sum(x.raw for x in self.repo.coverage(Campaign.PILOT, self.now)), 4)
        self.assertEqual(sum(x.raw for x in self.repo.coverage(Campaign.MAIN)), 4)
        self.assertEqual(len(self.repo.export_rows(Campaign.PILOT)), 5)
        self.assertEqual(len(self.repo.export_rows(Campaign.MAIN)), 5)

    def test_export_pseudonyms_repeat_flags_and_integrity(self):
        session = self.create()
        self.seed(real=8)
        first = self.issue(session)
        self.submit(session, first)
        second = self.issue(session)
        self.submit(session, second, at=self.now + timedelta(seconds=240))
        rows = self.repo.export_rows(Campaign.PILOT)
        self.assertTrue(all(x["session_id"] != session.token_hash for x in rows))
        self.assertTrue(any(x["repeat_flag"] and x["repeat_of"] for x in rows))
        self.assertEqual(self.repo.check_integrity(Campaign.PILOT), [])



class LocalRepositoryContract(RepositoryContract, unittest.TestCase):
    def make_repository(self):
        return YdbRepository(
            pool=FakeSessionPool(),
            database="/local-test-only",
            rng_factory=lambda: random.Random(17),
        )

    def test_integrity_reports_coverage_above_fifteen(self):
        session = self.create()
        self.seed(real=4)
        page = self.issue(session)
        self.submit(session, page)
        state = self.repo.pool.state
        source = next(x for x in state["responses"] if x["kind"] == "real")
        for index in range(15):
            extra = copy.deepcopy(source)
            extra.update(page_id=f"extra-{index}", position=0, text_id=source["text_id"])
            state["responses"].append(extra)
        self.assertTrue(any("coverage above 15" in x for x in self.repo.check_integrity(Campaign.PILOT)))

    def test_commit_abort_is_retried_without_duplicate_writes(self):
        session = self.create()
        self.seed()
        self.repo.pool.abort_commits = 1
        before = self.repo.pool.attempts
        page = self.issue(session)
        self.assertGreater(self.repo.pool.attempts, before + 1)
        self.repo.pool.abort_commits = 1
        self.submit(session, page)
        self.assertEqual(self.repo.count_responses(page.page_id), 5)

    def test_integrity_reports_corrupt_counts_and_excess_coverage(self):
        session = self.create()
        self.seed(real=4)
        page = self.issue(session)
        self.submit(session, page)
        state = self.repo.pool.state
        duplicate = copy.deepcopy(state["responses"][0])
        duplicate["position"] = 99
        state["responses"].append(duplicate)
        state["responses"][0]["text_id"] = "missing"
        issues = self.repo.check_integrity(Campaign.PILOT)
        self.assertTrue(any("response count" in x for x in issues))
        state = self.repo.pool.state
        state["sessions"][(Campaign.PILOT.value, session.token_hash)]["pages_submitted"] = 9
        self.assertTrue(any("eight pages" in x for x in self.repo.check_integrity(Campaign.PILOT)))


@unittest.skipUnless(
    os.environ.get("SAM15_YDB_ENDPOINT") and os.environ.get("SAM15_YDB_DATABASE"),
    "disposable YDB integration environment is not configured",
)
class RealYdbRepositoryContract(RepositoryContract, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema_repo = YdbRepository.from_env()
        cls.schema_repo.apply_schema(Path(__file__).resolve().parents[1] / "src" / "sam_terminal" / "schema.yql")

    @classmethod
    def tearDownClass(cls):
        cls.schema_repo.close()

    def make_repository(self):
        repo = YdbRepository.from_env()
        self.addCleanup(repo.close)
        for table in ("responses", "quality_events", "page_items", "pages", "sessions", "texts"):
            def clear(session, table=table):
                with session.transaction() as tx:
                    tx.execute(f"DELETE FROM {table}", commit_tx=True)
            repo.pool.retry_operation_sync(clear)
        return repo


if __name__ == "__main__":
    unittest.main()
