"""Операторские команды SAM-терминала: импорт банков текстов в YDB, сводка
покрытия и качества, экспорт сырых/очищенных TSV и проверка целостности.

Учётные данные YDB берутся из стандартной цепочки SDK (переменные окружения,
metadata-сервис); токены не печатаются.
"""

import argparse
import csv
import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from sam_terminal.domain import Campaign, TextSpec
from sam_terminal.quality import parse_golden_rule

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
BANKS = {"pilot": "pilot_texts.tsv", "main": "main_texts.tsv"}
GOLDEN_BANK = "golden.tsv"
BANK_COLUMNS = ["text_id", "group", "quintile", "words", "entropy", "p_mean", "text"]
GOLDEN_COLUMNS = ["text_id", "rule", "text"]
EXPORT_COLUMNS = ["campaign", "session_id", "page_id", "position", "text_id", "kind", "repeat_of", "p", "a", "d", "submitted_at", "excluded", "reasons", "repeat_flag"]


def parse_args(argv=None):
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("import-texts", "status", "export", "check"):
        command = commands.add_parser(name)
        command.add_argument("--campaign", choices=("pilot", "main"), required=True)
        if name == "export":
            command.add_argument("--output", type=Path, required=True)
    return parser.parse_args(argv)


def _read_tsv(path, expected_columns):
    with Path(path).open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        if reader.fieldnames != expected_columns:
            raise ValueError(f"{path}: expected columns {expected_columns}, got {reader.fieldnames}")
        return list(reader)


def load_text_specs(campaign, data_dir=DATA_DIR):
    campaign = Campaign(campaign)
    data_dir = Path(data_dir)
    specs = []
    seen = set()
    for row in _read_tsv(data_dir / BANKS[campaign.value], BANK_COLUMNS):
        text_id = row["text_id"].strip()
        if not text_id or not row["text"].strip():
            raise ValueError(f"{BANKS[campaign.value]}: text_id and text must be non-empty")
        if text_id in seen:
            raise ValueError(f"{BANKS[campaign.value]}: duplicate text_id {text_id}")
        seen.add(text_id)
        quintile = row["quintile"].strip()
        specs.append(
            TextSpec(
                text_id,
                row["text"],
                campaign,
                "real",
                quintile=int(quintile) if quintile else None,
            )
        )
    for row in _read_tsv(data_dir / GOLDEN_BANK, GOLDEN_COLUMNS):
        text_id = row["text_id"].strip()
        if not text_id or not row["text"].strip():
            raise ValueError(f"{GOLDEN_BANK}: text_id and text must be non-empty")
        if text_id in seen:
            raise ValueError(f"{GOLDEN_BANK}: duplicate text_id {text_id}")
        seen.add(text_id)
        specs.append(
            TextSpec(
                text_id,
                row["text"],
                campaign,
                "golden",
                golden_rule=parse_golden_rule(row["rule"]),
            )
        )
    return specs


def _serialize(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def write_tsv(path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
            writer.writerow(EXPORT_COLUMNS)
            for row in rows:
                writer.writerow([_serialize(row[column]) for column in EXPORT_COLUMNS])
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def cmd_import_texts(repo, campaign, data_dir=DATA_DIR):
    specs = load_text_specs(campaign, data_dir)
    repo.upsert_texts(specs)
    real = sum(1 for spec in specs if spec.kind == "real")
    print(f"campaign {Campaign(campaign).value}: upserted {real} real and {len(specs) - real} golden texts")
    return 0


def _reasons(row):
    try:
        return set(json.loads(row["reasons"] or "[]"))
    except (TypeError, json.JSONDecodeError):
        return set()


def cmd_status(repo, campaign):
    campaign = Campaign(campaign).value
    print(f"campaign\t{campaign}")
    print("text_id\traw\tclean\treserved\tremaining")
    totals = [0, 0, 0, 0]
    for row in repo.coverage(campaign):
        print(f"{row.text_id}\t{row.raw}\t{row.clean}\t{row.reserved}\t{row.remaining}")
        totals[0] += row.raw
        totals[1] += row.clean
        totals[2] += row.reserved
        totals[3] += row.remaining
    print(f"total\t{totals[0]}\t{totals[1]}\t{totals[2]}\t{totals[3]}")
    rows = repo.export_rows(campaign)
    speed = sum(1 for row in rows if row["excluded"] and "speed" in _reasons(row))
    golden_sessions = {row["session_id"] for row in rows if "golden_2_of_5" in _reasons(row)}
    repeats = sum(1 for row in rows if row["repeat_flag"])
    print(f"sessions_with_responses\t{len({row['session_id'] for row in rows})}")
    print(f"speed_excluded_responses\t{speed}")
    print(f"golden_2_of_5_excluded_sessions\t{len(golden_sessions)}")
    print(f"repeat_responses\t{repeats}")
    return 0


def cmd_export(repo, campaign, output):
    campaign = Campaign(campaign).value
    output = Path(output)
    raw = repo.export_rows(campaign, clean=False)
    clean = repo.export_rows(campaign, clean=True)
    raw_path = write_tsv(output / f"sam15_{campaign}_raw.tsv", raw)
    clean_path = write_tsv(output / f"sam15_{campaign}_clean.tsv", clean)
    print(f"wrote {raw_path} ({len(raw)} rows)")
    print(f"wrote {clean_path} ({len(clean)} rows)")
    return 0


def cmd_check(repo, campaign):
    campaign = Campaign(campaign).value
    issues = repo.check_integrity(campaign)
    for issue in issues:
        print(issue)
    if issues:
        print(f"check {campaign}: {len(issues)} integrity violation(s)")
        return 1
    print(f"check {campaign}: no integrity violations")
    return 0


def build_repository():
    from sam_terminal.ydb_repository import YdbRepository

    return YdbRepository.from_env()


def main(argv=None):
    args = parse_args(argv)
    repo = build_repository()
    try:
        if args.command == "import-texts":
            return cmd_import_texts(repo, args.campaign)
        if args.command == "status":
            return cmd_status(repo, args.campaign)
        if args.command == "export":
            return cmd_export(repo, args.campaign, args.output)
        return cmd_check(repo, args.campaign)
    finally:
        repo.close()


if __name__ == "__main__":
    sys.exit(main())
