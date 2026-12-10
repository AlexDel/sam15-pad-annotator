import csv
import hashlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from sam_terminal.domain import Campaign, GoldenRule, TextSpec
from sam_terminal.repository import Coverage

SAM15_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = SAM15_ROOT / "data"

_spec = importlib.util.spec_from_file_location("sam15_terminal", SAM15_ROOT / "scripts" / "terminal.py")
terminal = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(terminal)

EXPECTED = ["campaign", "session_id", "page_id", "position", "text_id", "kind", "repeat_of", "p", "a", "d", "submitted_at", "excluded", "reasons", "repeat_flag"]

NOW = datetime(2026, 2, 3, 12, 0, 0, tzinfo=timezone.utc)


class FakeRepository:
    """In-memory stand-in mirroring YdbRepository's operator-facing semantics."""

    def __init__(self):
        self.texts = {}
        self.pages = {}
        self.responses = []
        self.quality_events = []
        self.reserved = {}
        self.closed = False

    def close(self):
        self.closed = True

    def upsert_texts(self, texts, active=True):
        for text in texts:
            self.texts[(text.campaign.value, text.text_id)] = {
                "campaign": text.campaign.value,
                "text_id": text.text_id,
                "kind": text.kind,
                "quintile": text.quintile,
                "golden_rule": text.golden_rule,
                "active": active,
            }

    def add_page(self, page_id, token_hash, campaign="pilot", status="submitted"):
        self.pages[page_id] = {
            "page_id": page_id,
            "campaign": campaign,
            "token_hash": token_hash,
            "status": status,
        }

    def add_response(
        self,
        page_id,
        position,
        token_hash,
        text_id,
        kind="real",
        repeat_of=None,
        campaign="pilot",
        p=5,
        a=5,
        d=7,
        excluded=False,
        reasons="[]",
        submitted_at=NOW,
    ):
        self.responses.append(
            {
                "page_id": page_id,
                "position": position,
                "campaign": campaign,
                "token_hash": token_hash,
                "text_id": text_id,
                "kind": kind,
                "repeat_of": repeat_of,
                "p": p,
                "a": a,
                "d": d,
                "submitted_at": submitted_at,
                "excluded": excluded,
                "reasons": reasons,
            }
        )

    def add_quality_event(self, token_hash, page_id, campaign="pilot", reason="golden_2_of_5"):
        self.quality_events.append(
            {"campaign": campaign, "token_hash": token_hash, "page_id": page_id, "reason": reason}
        )

    def export_rows(self, campaign, clean=False):
        campaign = Campaign(campaign).value
        excluded_sessions = {(x["campaign"], x["token_hash"]) for x in self.quality_events}
        rows = []
        for response in self.responses:
            if response["campaign"] != campaign:
                continue
            session_excluded = (campaign, response["token_hash"]) in excluded_sessions
            if clean and (
                response["excluded"] or (session_excluded and response["kind"] in ("real", "repeat"))
            ):
                continue
            session_id = hashlib.sha256(
                f"sam15-export-v1:{campaign}:{response['token_hash']}".encode("utf-8")
            ).hexdigest()[:24]
            rows.append(
                {
                    "campaign": campaign,
                    "session_id": session_id,
                    "page_id": response["page_id"],
                    "position": int(response["position"]),
                    "text_id": response["text_id"],
                    "kind": response["kind"],
                    "repeat_of": response["repeat_of"] or None,
                    "p": int(response["p"]),
                    "a": int(response["a"]),
                    "d": int(response["d"]),
                    "submitted_at": response["submitted_at"],
                    "excluded": bool(response["excluded"]),
                    "reasons": response["reasons"],
                    "repeat_flag": response["kind"] == "repeat",
                }
            )
        return sorted(rows, key=lambda x: (x["page_id"], x["position"]))

    def coverage(self, campaign, now=None):
        campaign = Campaign(campaign).value
        excluded_sessions = {(x["campaign"], x["token_hash"]) for x in self.quality_events}
        rows = []
        for (text_campaign, text_id), text in self.texts.items():
            if text_campaign != campaign or text["kind"] != "real" or not text["active"]:
                continue
            raw = sum(
                x["campaign"] == campaign and x["text_id"] == text_id and x["kind"] == "real"
                for x in self.responses
            )
            clean = sum(
                x["campaign"] == campaign
                and x["text_id"] == text_id
                and x["kind"] == "real"
                and not x["excluded"]
                and (campaign, x["token_hash"]) not in excluded_sessions
                for x in self.responses
            )
            reserved = self.reserved.get((campaign, text_id), 0)
            rows.append(
                Coverage(
                    Campaign(campaign), text_id, raw, clean, reserved, max(0, 15 - clean - reserved)
                )
            )
        return sorted(rows, key=lambda x: x.text_id)

    def check_integrity(self, campaign):
        campaign = Campaign(campaign).value
        issues = []
        duplicates = {}
        for x in self.responses:
            if x["campaign"] == campaign:
                key = (x["page_id"], x["position"])
                duplicates[key] = duplicates.get(key, 0) + 1
        issues.extend(
            f"duplicate response ({page_id}, {position}): {count} rows"
            for (page_id, position), count in sorted(duplicates.items())
            if count > 1
        )
        for page in self.pages.values():
            if page["campaign"] != campaign or page["status"] != "submitted":
                continue
            count = sum(x["page_id"] == page["page_id"] for x in self.responses)
            if count != 5:
                issues.append(
                    f"wrong response count for page {page['page_id']}: expected 5, got {count}"
                )
        per_session = {}
        for page in self.pages.values():
            if page["campaign"] == campaign and page["status"] == "submitted":
                per_session[page["token_hash"]] = per_session.get(page["token_hash"], 0) + 1
        issues.extend(
            f"more than eight pages for session {token_hash}: {count} submitted pages"
            for token_hash, count in sorted(per_session.items())
            if count > 8
        )
        issues.extend(
            f"coverage above 15 for {row.text_id}: {row.clean}"
            for row in self.coverage(campaign)
            if row.clean > 15
        )
        return issues


def seeded_repo():
    repo = FakeRepository()
    repo.upsert_texts(
        [TextSpec(f"t{i}", f"story-{i}", Campaign.PILOT, "real", quintile=1) for i in range(1, 5)]
        + [TextSpec("g1", "golden story", Campaign.PILOT, "golden", golden_rule=GoldenRule(6, None, None))]
    )
    # Session A: one clean page (4 real + 1 golden).
    repo.add_page("p1", "token-a")
    for position, text_id in enumerate(["t1", "t2", "t3", "t4"]):
        repo.add_response("p1", position, "token-a", text_id)
    repo.add_response("p1", 4, "token-a", "g1", kind="golden")
    # Session B: speed-excluded page.
    repo.add_page("p2", "token-b")
    for position, text_id in enumerate(["t1", "t2", "t3", "t4"]):
        repo.add_response("p2", position, "token-b", text_id, excluded=True, reasons='["speed"]')
    repo.add_response("p2", 4, "token-b", "g1", kind="golden", excluded=True, reasons='["speed"]')
    # Session C: an early clean page, then the page whose second golden miss
    # excludes the whole session (quality event applied at read time).
    repo.add_page("p3", "token-c")
    for position, text_id in enumerate(["t1", "t2", "t3", "t4"]):
        repo.add_response("p3", position, "token-c", text_id)
    repo.add_response("p3", 4, "token-c", "g1", kind="golden")
    repo.add_page("p4", "token-c")
    for position, text_id in enumerate(["t1", "t2", "t3", "t4"]):
        repo.add_response("p4", position, "token-c", text_id, excluded=True, reasons='["golden_2_of_5"]')
    repo.add_response("p4", 4, "token-c", "g1", kind="golden", excluded=True, reasons='["golden_2_of_5"]')
    repo.add_quality_event("token-c", "p4")
    # Session D: page with one repeat row flagged only as a repeat.
    repo.add_page("p5", "token-d")
    for position, text_id in enumerate(["t2", "t3", "t4"]):
        repo.add_response("p5", position, "token-d", text_id)
    repo.add_response("p5", 3, "token-d", "t1", kind="repeat", repeat_of="t1")
    repo.add_response("p5", 4, "token-d", "g1", kind="golden")
    return repo


def read_tsv(path):
    with Path(path).open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle, delimiter="\t"))


class ParseArgsTests(unittest.TestCase):
    def test_all_commands_parse_with_campaign(self):
        for name in ("import-texts", "status", "check"):
            args = terminal.parse_args([name, "--campaign", "pilot"])
            self.assertEqual(args.command, name)
            self.assertEqual(args.campaign, "pilot")
        args = terminal.parse_args(["export", "--campaign", "main", "--output", "out"])
        self.assertEqual(args.command, "export")
        self.assertEqual(args.campaign, "main")
        self.assertEqual(args.output, Path("out"))

    def assert_parse_fails(self, argv):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            terminal.parse_args(argv)

    def test_export_requires_output(self):
        self.assert_parse_fails(["export", "--campaign", "pilot"])

    def test_invalid_campaign_is_rejected(self):
        self.assert_parse_fails(["status", "--campaign", "beta"])

    def test_command_is_required(self):
        self.assert_parse_fails([])


class ImportTextsTests(unittest.TestCase):
    def test_pilot_bank_loads_real_and_golden_specs(self):
        specs = terminal.load_text_specs("pilot", DATA_DIR)
        real = [x for x in specs if x.kind == "real"]
        golden = [x for x in specs if x.kind == "golden"]
        self.assertEqual(len(real), 20)
        self.assertEqual(len(golden), 5)
        for spec in specs:
            self.assertEqual(spec.campaign, Campaign.PILOT)
        for spec in real:
            self.assertIsNone(spec.golden_rule)
            self.assertTrue(spec.text.strip())
            if spec.quintile is None:
                self.assertTrue(spec.text_id.startswith("t"))
            else:
                self.assertTrue(1 <= spec.quintile <= 5)
        self.assertEqual(sum(x.quintile is None for x in real), 4)
        for spec in golden:
            self.assertIsNotNone(spec.golden_rule)
            self.assertIsNone(spec.quintile)

    def test_main_bank_loads_real_and_golden_specs(self):
        specs = terminal.load_text_specs("main", DATA_DIR)
        real = [x for x in specs if x.kind == "real"]
        golden = [x for x in specs if x.kind == "golden"]
        self.assertEqual(len(real), 200)
        self.assertEqual(len(golden), 5)
        for spec in specs:
            self.assertEqual(spec.campaign, Campaign.MAIN)

    def test_golden_rules_are_parsed_without_eval(self):
        specs = {x.text_id: x for x in terminal.load_text_specs("pilot", DATA_DIR)}
        self.assertEqual(specs["pk_6763165"].golden_rule, GoldenRule(6, None, None))
        self.assertEqual(specs["pk_7180845"].golden_rule, GoldenRule(6, None, None))
        self.assertEqual(specs["pk_6780032"].golden_rule, GoldenRule(None, 4, None))
        self.assertEqual(specs["pk_6888312"].golden_rule, GoldenRule(None, 4, None))
        self.assertEqual(specs["ctrl_instr_1"].golden_rule, GoldenRule(3, 3, {"p": 3}))

    def test_import_upserts_and_never_deletes_responses(self):
        repo = FakeRepository()
        repo.add_page("p1", "token-a")
        repo.add_response("p1", 0, "token-a", "t1")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(terminal.cmd_import_texts(repo, "pilot", DATA_DIR), 0)
            self.assertEqual(terminal.cmd_import_texts(repo, "pilot", DATA_DIR), 0)
        pilot_texts = [key for key in repo.texts if key[0] == "pilot"]
        self.assertEqual(len(pilot_texts), 25)
        self.assertEqual(len(repo.responses), 1)
        self.assertEqual(repo.responses[0]["text_id"], "t1")


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.repo = seeded_repo()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.output = Path(self.tmp.name)

    def export(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(terminal.cmd_export(self.repo, "pilot", self.output), 0)
        return (
            read_tsv(self.output / "sam15_pilot_raw.tsv"),
            read_tsv(self.output / "sam15_pilot_clean.tsv"),
        )

    def test_export_writes_both_files_with_expected_columns(self):
        raw, clean = self.export()
        for rows in (raw, clean):
            self.assertTrue(rows)
            self.assertEqual(list(rows[0].keys()), EXPECTED)
        raw_header = (self.output / "sam15_pilot_raw.tsv").read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(raw_header.split("\t"), EXPECTED)

    def test_raw_export_retains_every_response(self):
        raw, _ = self.export()
        self.assertEqual(len(raw), 25)
        self.assertEqual(
            {(row["page_id"], row["position"]) for row in raw},
            {(page, str(position)) for page in ("p1", "p2", "p3", "p4", "p5") for position in range(5)},
        )

    def test_clean_export_removes_speed_and_two_of_five_session_responses(self):
        _, clean = self.export()
        keys = {(row["page_id"], row["position"]) for row in clean}
        self.assertEqual(len(clean), 11)
        # Speed-excluded page is removed entirely.
        self.assertFalse(any(page == "p2" for page, _ in keys))
        # The page that triggered the 2-of-5 exclusion is removed entirely.
        self.assertFalse(any(page == "p4" for page, _ in keys))
        # Earlier real responses of the excluded session are removed retroactively...
        self.assertFalse(any(page == "p3" and position != "4" for page, position in keys))
        # ...but its golden response stays clean (only real/repeat kinds are session-filtered).
        self.assertIn(("p3", "4"), keys)
        # Untouched sessions stay complete.
        self.assertEqual(sum(page == "p1" for page, _ in keys), 5)
        self.assertEqual(sum(page == "p5" for page, _ in keys), 5)

    def test_repeat_only_rows_remain_clean(self):
        _, clean = self.export()
        repeats = [row for row in clean if row["repeat_flag"] == "true"]
        self.assertEqual(len(repeats), 1)
        self.assertEqual(repeats[0]["page_id"], "p5")
        self.assertEqual(repeats[0]["kind"], "repeat")
        self.assertEqual(repeats[0]["repeat_of"], "t1")
        self.assertEqual(repeats[0]["excluded"], "false")

    def test_repeat_rows_do_not_increment_independent_coverage(self):
        coverage = {row.text_id: row for row in self.repo.coverage("pilot")}
        # t1 has four real responses; the p5 repeat of t1 must not add a fifth.
        self.assertEqual(coverage["t1"].raw, 4)
        # Only session A's t1 response is clean: B is speed-excluded, C is
        # session-excluded, and the repeat never counts.
        self.assertEqual(coverage["t1"].clean, 1)
        self.assertEqual(coverage["t2"].raw, 5)
        self.assertEqual(coverage["t2"].clean, 2)

    def test_session_ids_are_stable_pseudonyms_not_token_hashes(self):
        raw, _ = self.export()
        by_page = {}
        for row in raw:
            by_page.setdefault(row["page_id"], row["session_id"])
        tokens = {"p1": "token-a", "p2": "token-b", "p3": "token-c", "p4": "token-c", "p5": "token-d"}
        for page, token in tokens.items():
            pseudonym = by_page[page]
            self.assertNotEqual(pseudonym, token)
            self.assertNotIn(token, pseudonym)
            self.assertRegex(pseudonym, r"^[0-9a-f]{24}$")
        self.assertEqual(by_page["p3"], by_page["p4"])
        self.assertEqual(len(set(by_page.values())), 4)
        again, _ = self.export()
        self.assertEqual([row["session_id"] for row in raw], [row["session_id"] for row in again])
        file_text = (self.output / "sam15_pilot_raw.tsv").read_text(encoding="utf-8")
        for token in set(tokens.values()):
            self.assertNotIn(token, file_text)

    def test_export_leaves_no_temporary_files_behind(self):
        self.export()
        self.assertEqual(
            sorted(x.name for x in self.output.iterdir()),
            ["sam15_pilot_clean.tsv", "sam15_pilot_raw.tsv"],
        )

    def test_export_creates_missing_output_directory(self):
        target = self.output / "nested" / "dir"
        with redirect_stdout(io.StringIO()):
            self.assertEqual(terminal.cmd_export(self.repo, "pilot", target), 0)
        self.assertTrue((target / "sam15_pilot_raw.tsv").exists())
        self.assertTrue((target / "sam15_pilot_clean.tsv").exists())


class CheckTests(unittest.TestCase):
    def run_check(self, repo):
        stream = io.StringIO()
        with redirect_stdout(stream):
            code = terminal.cmd_check(repo, "pilot")
        return code, stream.getvalue()

    def test_check_passes_on_consistent_data(self):
        code, output = self.run_check(seeded_repo())
        self.assertEqual(code, 0)
        self.assertIn("no integrity violations", output)

    def test_check_reports_duplicate_page_position(self):
        repo = seeded_repo()
        repo.add_response("p1", 0, "token-a", "t1")
        code, output = self.run_check(repo)
        self.assertEqual(code, 1)
        self.assertIn("duplicate response (p1, 0)", output)

    def test_check_reports_wrong_response_counts(self):
        repo = seeded_repo()
        repo.responses = [x for x in repo.responses if not (x["page_id"] == "p1" and x["position"] == 4)]
        code, output = self.run_check(repo)
        self.assertEqual(code, 1)
        self.assertIn("wrong response count for page p1: expected 5, got 4", output)

    def test_check_reports_coverage_above_fifteen(self):
        repo = FakeRepository()
        repo.upsert_texts(
            [TextSpec(f"t{i}", f"story-{i}", Campaign.PILOT, "real", quintile=1) for i in range(1, 6)]
        )
        for page_index in range(16):
            page_id = f"px{page_index}"
            token = f"token-{page_index % 2}"
            repo.add_page(page_id, token)
            for position, text_id in enumerate(["t1", "t2", "t3", "t4", "t5"]):
                repo.add_response(page_id, position, token, text_id)
        code, output = self.run_check(repo)
        self.assertEqual(code, 1)
        self.assertIn("coverage above 15 for t1: 16", output)

    def test_check_reports_more_than_eight_pages(self):
        repo = FakeRepository()
        repo.upsert_texts(
            [TextSpec(f"t{i}", f"story-{i}", Campaign.PILOT, "real", quintile=1) for i in range(1, 6)]
        )
        for page_index in range(9):
            page_id = f"p{page_index}"
            repo.add_page(page_id, "token-x")
            for position, text_id in enumerate(["t1", "t2", "t3", "t4", "t5"]):
                repo.add_response(page_id, position, "token-x", text_id)
        code, output = self.run_check(repo)
        self.assertEqual(code, 1)
        self.assertIn("more than eight pages", output)


class StatusTests(unittest.TestCase):
    def test_status_prints_coverage_and_session_quality_counts(self):
        repo = seeded_repo()
        repo.reserved[("pilot", "t1")] = 2
        stream = io.StringIO()
        with redirect_stdout(stream):
            self.assertEqual(terminal.cmd_status(repo, "pilot"), 0)
        lines = stream.getvalue().splitlines()
        self.assertIn("text_id\traw\tclean\treserved\tremaining", lines)
        self.assertIn("t1\t4\t1\t2\t12", lines)
        self.assertIn("t2\t5\t2\t0\t13", lines)
        self.assertIn("total\t19\t7\t2\t51", lines)
        self.assertIn("sessions_with_responses\t4", lines)
        self.assertIn("speed_excluded_responses\t5", lines)
        self.assertIn("golden_2_of_5_excluded_sessions\t1", lines)
        self.assertIn("repeat_responses\t1", lines)


class MainTests(unittest.TestCase):
    def test_main_dispatches_and_closes_repository(self):
        repo = seeded_repo()
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            with mock.patch.object(terminal, "build_repository", return_value=repo):
                self.assertEqual(terminal.main(["status", "--campaign", "pilot"]), 0)
                self.assertEqual(
                    terminal.main(["export", "--campaign", "pilot", "--output", tmp]), 0
                )
                self.assertEqual(terminal.main(["check", "--campaign", "pilot"]), 0)
        self.assertTrue(repo.closed)


@unittest.skipUnless(
    os.environ.get("SAM15_YDB_ENDPOINT") and os.environ.get("SAM15_YDB_DATABASE"),
    "disposable YDB integration environment is not configured",
)
class RealYdbOperatorCliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from sam_terminal.ydb_repository import YdbRepository

        cls.repo = YdbRepository.from_env()
        cls.repo.apply_schema()

    @classmethod
    def tearDownClass(cls):
        cls.repo.close()

    def setUp(self):
        for table in ("responses", "quality_events", "page_items", "pages", "sessions", "texts"):
            def clear(session, table=table):
                with session.transaction() as tx:
                    tx.execute(f"DELETE FROM {table}", commit_tx=True)

            self.repo.pool.retry_operation_sync(clear)

    def test_import_status_export_check_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            self.assertEqual(terminal.cmd_import_texts(self.repo, "pilot"), 0)
            self.assertEqual(terminal.cmd_status(self.repo, "pilot"), 0)
            self.assertEqual(terminal.cmd_export(self.repo, "pilot", Path(tmp)), 0)
            self.assertEqual(terminal.cmd_check(self.repo, "pilot"), 0)
            raw_path = Path(tmp) / "sam15_pilot_raw.tsv"
            clean_path = Path(tmp) / "sam15_pilot_clean.tsv"
            self.assertTrue(raw_path.exists())
            self.assertTrue(clean_path.exists())
            header = raw_path.read_text(encoding="utf-8").splitlines()[0]
            self.assertEqual(header.split("\t"), EXPECTED)


if __name__ == "__main__":
    unittest.main()
