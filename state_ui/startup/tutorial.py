# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Восстанавливает учебные страницы и их настройки на новой установке."""

import json
from pathlib import Path

from psycopg import sql
from psycopg.types.json import Jsonb

from app_db import (
    PAGE_SOURCE_CHARTS, _COLUMN_TYPES, _pg_save_folder, _pg_save_page, _table_columns,
    _work_table_name, create_work_table, utc_now,
)
from optional_modules import load_optional_submodule
from report_rows_postgres import REPORT_COLUMN_TYPES, create_report_table, report_table_name
from settings.config import OPTIONAL_MODULES
from table_settings_pg import upsert_document


_COLUMN_SQL_TYPES = frozenset(_COLUMN_TYPES.values()) | frozenset(REPORT_COLUMN_TYPES.values())


def _read_tutorial():
    return json.loads(Path(__file__).with_name("tutorial.json").read_text(encoding="utf-8"))


def seed_tutorial(conn):
    example = _read_tutorial()
    timestamps = {"created_at": utc_now(), "updated_at": None}
    chart_settings = (
        load_optional_submodule("charts", "chart_settings_pg") if OPTIONAL_MODULES.get("charts") else None
    )

    for collection, table in example["tables"].items():
        create_table = create_report_table if table["report"] else create_work_table
        table_name = create_table(conn, collection)
        for field, column_type in table["columns"].items():
            if column_type not in _COLUMN_SQL_TYPES:
                raise ValueError(f"Неизвестный тип учебной колонки {table_name}.{field}: {column_type}")
            conn.execute(sql.SQL("ALTER TABLE {} ADD COLUMN {} {}").format(
                sql.Identifier(table_name), sql.Identifier(field), sql.SQL(column_type),
            ))

    for folder in example["folders"]:
        _pg_save_folder(conn, {**folder, **timestamps})

    for page in example["pages"]:
        is_chart = page["page_source"] == PAGE_SOURCE_CHARTS
        if is_chart and chart_settings is None:
            continue
        python_file = OPTIONAL_MODULES["charts"] if is_chart else page["python_file"]
        _pg_save_page(conn, {**page, **timestamps, "python_file": python_file})
        if is_chart:
            config = example["chart_settings"][page["id"]]
            chart_settings.validate_chart_configuration(config)
            chart_settings.write_chart_configuration(conn, page["id"], config)

    for key, document in example["table_settings"].items():
        upsert_document(conn, key, document)

    seed_tutorial_rows(conn, example)


def _insert_rows(conn, table_name, rows):
    if not rows:
        return
    table = sql.Identifier(table_name)
    columns = sql.SQL(", ").join(map(sql.Identifier, rows[0]))
    conn.execute(sql.SQL("""
        INSERT INTO {table} ({columns})
        SELECT {columns} FROM jsonb_populate_recordset(NULL::{table}, %s)
    """).format(table=table, columns=columns), (Jsonb(rows),))


def seed_tutorial_rows(conn, example=None):
    """Заполняет пустые учебные таблицы с исходной структурой."""
    if example is None:
        example = _read_tutorial()
    for page in example["pages"]:
        collection = page["collection_name"]
        if not collection:
            continue
        definition = example["tables"][collection]
        rows = definition["rows"]
        if not rows or not conn.execute("""SELECT 1 FROM ui_menu
            WHERE id=%s AND name=%s AND collection_name=%s AND page_source=%s""",
            (page["id"], page["name"], collection, page["page_source"]),
        ).fetchone():
            continue
        is_report = definition["report"]
        table_name = report_table_name(collection) if is_report else _work_table_name(collection)
        if not conn.execute("SELECT to_regclass(%s)", (f"public.{table_name}",)).fetchone()[0]:
            continue
        table = sql.Identifier(table_name)
        conn.execute(sql.SQL("LOCK TABLE {} IN SHARE ROW EXCLUSIVE MODE").format(table))
        columns = _table_columns(conn, table_name)
        if columns.keys() != rows[0].keys() or any(
            columns[field][0] != column_type for field, column_type in definition["columns"].items()
        ):
            continue
        if conn.execute(sql.SQL("SELECT 1 FROM {} LIMIT 1").format(table)).fetchone():
            continue
        if is_report:
            conn.execute("LOCK TABLE ui_saved_reports IN SHARE ROW EXCLUSIVE MODE")
            if conn.execute("SELECT 1 FROM ui_saved_reports WHERE page_id=%s LIMIT 1", (page["id"],)).fetchone():
                continue
            _insert_rows(conn, "ui_saved_reports", example["report_snapshots"][page["id"]])
        _insert_rows(conn, table_name, rows)
