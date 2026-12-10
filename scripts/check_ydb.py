#!/usr/bin/env python3
"""Простая проверка YDB после ручных кликов в интерфейсе SAM15.

Запуск из корня репозитория:

    export SAM15_YDB_ENDPOINT=grpcs://ydb.serverless.yandexcloud.net:2135
    export SAM15_YDB_DATABASE=/ru-central1/.../...
    export SAM15_YDB_IAM_TOKEN=$(yc iam create-token)
    python scripts/check_ydb.py --campaign pilot

Скрипт только читает данные: показывает последние сессии, страницы, ответы
и сводку по качеству. Ничего не пишет и не меняет.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone

import ydb


QUERIES = {
    "last_sessions": """
        DECLARE $campaign AS Utf8;
        SELECT campaign, token_hash, created_at, last_seen,
               pages_submitted, status, recent_misses
        FROM sessions
        WHERE campaign = $campaign
        ORDER BY created_at DESC
        LIMIT 5;
    """,
    "last_pages": """
        DECLARE $campaign AS Utf8;
        SELECT page_id, campaign, token_hash, status,
               issued_at, expires_at, submitted_at,
               quality_speed, quality_golden_miss,
               quality_exclude_page, quality_exclude_session,
               quality_reasons
        FROM pages
        WHERE campaign = $campaign
        ORDER BY issued_at DESC
        LIMIT 10;
    """,
    "last_responses": """
        DECLARE $campaign AS Utf8;
        SELECT page_id, position, campaign, token_hash, text_id, kind,
               p, a, d, submitted_at, excluded, reasons
        FROM responses
        WHERE campaign = $campaign
        ORDER BY submitted_at DESC
        LIMIT 20;
    """,
    "quality_summary": """
        DECLARE $campaign AS Utf8;
        SELECT quality_speed, quality_golden_miss, quality_exclude_page,
               quality_exclude_session, COUNT(*) AS cnt
        FROM pages
        WHERE campaign = $campaign
        GROUP BY quality_speed, quality_golden_miss,
                 quality_exclude_page, quality_exclude_session;
    """,
    "counts": """
        DECLARE $campaign AS Utf8;
        SELECT
            (SELECT COUNT(*) FROM sessions WHERE campaign = $campaign) AS sessions,
            (SELECT COUNT(*) FROM pages WHERE campaign = $campaign) AS pages,
            (SELECT COUNT(*) FROM pages WHERE campaign = $campaign AND status = 'submitted') AS submitted_pages,
            (SELECT COUNT(*) FROM responses WHERE campaign = $campaign) AS responses,
            (SELECT COUNT(*) FROM quality_events WHERE campaign = $campaign) AS quality_events;
    """,
}


def _fmt(value):
    if value is None:
        return "NULL"
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, int) and value > 1_000_000_000_000_000:
        # YDB Timestamp возвращается как микросекунды от epoch
        return datetime.fromtimestamp(value / 1_000_000, tz=timezone.utc).isoformat()
    return str(value)


def _print_table(name, rows):
    print(f"\n=== {name} ===")
    if not rows:
        print("(пусто)")
        return
    headers = list(rows[0].keys())
    widths = {h: max(len(h), max(len(_fmt(r.get(h))) for r in rows)) for h in headers}
    header_line = " | ".join(h.ljust(widths[h]) for h in headers)
    print(header_line)
    print("-" * len(header_line))
    for row in rows:
        print(" | ".join(_fmt(row.get(h)).ljust(widths[h]) for h in headers))


def _rows(result_sets):
    rows = []
    for result_set in result_sets:
        columns = [column.name for column in result_set.columns]
        for row in result_set.rows:
            if isinstance(row, dict):
                rows.append(dict(row))
            else:
                rows.append({name: getattr(row, name) for name in columns})
    return rows


def _execute(session, query, params):
    prepared = session.prepare(query)
    with session.transaction(ydb.SerializableReadWrite()) as tx:
        result_sets = tx.execute(prepared, parameters=params, commit_tx=True)
    return _rows(result_sets)


def main() -> int:
    parser = argparse.ArgumentParser(description="Проверка YDB после ручных кликов")
    parser.add_argument("--campaign", choices=("pilot", "main"), required=True)
    args = parser.parse_args()

    endpoint = os.environ.get("SAM15_YDB_ENDPOINT")
    database = os.environ.get("SAM15_YDB_DATABASE")
    token = os.environ.get("SAM15_YDB_IAM_TOKEN")

    if not endpoint or not database:
        print("Ошибка: задайте SAM15_YDB_ENDPOINT и SAM15_YDB_DATABASE", file=sys.stderr)
        return 1

    credentials = ydb.credentials.AccessTokenCredentials(token) if token else None
    driver = ydb.Driver(endpoint=endpoint, database=database, credentials=credentials)
    driver.wait(timeout=10)
    pool = ydb.SessionPool(driver)

    campaign_value = args.campaign
    params = {"$campaign": campaign_value}

    def operation(session):
        return {name: _execute(session, query, params) for name, query in QUERIES.items()}

    try:
        results = pool.retry_operation_sync(operation)
        for name in QUERIES:
            _print_table(name, results[name])
    finally:
        pool.stop()
        driver.stop()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
