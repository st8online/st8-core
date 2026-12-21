# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""PostgreSQL resources for report pages and saved snapshot metadata."""

import json

from bson import json_util
from psycopg.types.json import Jsonb

from app_db import (
    PostgresTableDatabase, PostgresTableSettings, ensure_table_settings_schema,
    get_postgres_pool,
)
from report_rows_postgres import ReportRows, UpdateResult, ensure_report_table


def _encode(document):
    return json.loads(json_util.dumps(document, ensure_ascii=False))


def _decode(document):
    return json_util.loads(json.dumps(document, ensure_ascii=False))


def _json(document):
    return Jsonb(_encode(document))


def create_report_snapshots_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS ui_saved_reports (
        user_id text NOT NULL,
        page_id text NOT NULL,
        report_run_id text NOT NULL,
        saved boolean NOT NULL,
        created_at timestamptz NOT NULL,
        document jsonb NOT NULL,
        PRIMARY KEY (user_id, page_id, report_run_id)
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS ui_saved_reports_list_idx
        ON ui_saved_reports (user_id, page_id, saved, created_at DESC)""")


def get_report_resources(collection_name, settings_id=None, *, actor_id=None):
    """Return the physical report table, settings and saved snapshots."""
    ensure_table_settings_schema()
    ensure_report_table(collection_name)
    with get_postgres_pool().connection() as conn:
        create_report_snapshots_schema(conn)
    return (PostgresTableDatabase(),
            ReportRows(collection_name, settings_id=settings_id, actor_id=actor_id),
            PostgresTableSettings(actor_id=actor_id), ReportSnapshots())


class _SnapshotCursor(list):
    def sort(self, field, direction):
        super().sort(key=lambda row: row.get(field), reverse=direction < 0)
        return self


class ReportSnapshots:
    @staticmethod
    def find(query, projection=None):
        if set(query) != {"user_id", "page_id", "saved"}:
            raise ValueError("Неподдерживаемый фильтр сохранённых отчётов")
        with get_postgres_pool().connection() as conn:
            rows = conn.execute("""SELECT document FROM ui_saved_reports
                WHERE user_id=%s AND page_id=%s AND saved=%s""",
                (str(query["user_id"]), str(query["page_id"]), bool(query["saved"]))).fetchall()
        return _SnapshotCursor(_decode(raw) for (raw,) in rows)

    @staticmethod
    def insert_one(document):
        with get_postgres_pool().connection() as conn:
            conn.execute("""INSERT INTO ui_saved_reports
                (user_id, page_id, report_run_id, saved, created_at, document)
                VALUES (%s, %s, %s, %s, %s, %s)""", (
                str(document["user_id"]), str(document["page_id"]),
                str(document["report_run_id"]), bool(document["saved"]),
                document["created_at"], _json(document),
            ))

    @staticmethod
    def update_one(query, update):
        with get_postgres_pool().connection() as conn:
            row = conn.execute("""SELECT document FROM ui_saved_reports
                WHERE user_id=%s AND page_id=%s AND report_run_id=%s FOR UPDATE""", (
                str(query["user_id"]), str(query["page_id"]),
                str(query["report_run_id"]),
            )).fetchone()
            if row is None:
                return UpdateResult(0)
            document = _decode(row[0])
            document.update(update["$set"])
            conn.execute("""UPDATE ui_saved_reports SET saved=%s, document=%s
                WHERE user_id=%s AND page_id=%s AND report_run_id=%s""", (
                bool(document["saved"]), _json(document), str(query["user_id"]),
                str(query["page_id"]), str(query["report_run_id"]),
            ))
        return UpdateResult(1)

    @staticmethod
    def delete_one(query):
        with get_postgres_pool().connection() as conn:
            return conn.execute("""DELETE FROM ui_saved_reports
                WHERE user_id=%s AND page_id=%s AND report_run_id=%s""", (
                str(query["user_id"]), str(query["page_id"]),
                str(query["report_run_id"]),
            )).rowcount

    @staticmethod
    def delete_many(query):
        if set(query) != {"user_id", "page_id", "saved"}:
            raise ValueError("Неподдерживаемый фильтр сохранённых отчётов")
        with get_postgres_pool().connection() as conn:
            return conn.execute("""DELETE FROM ui_saved_reports
                WHERE user_id=%s AND page_id=%s AND saved=%s""", (
                str(query["user_id"]), str(query["page_id"]), bool(query["saved"]),
            )).rowcount
