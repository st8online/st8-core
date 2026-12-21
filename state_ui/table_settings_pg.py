# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Relational PostgreSQL storage for table UI settings.

The public helpers accept a connection so settings and work-table changes can
share the caller's transaction. The old ui_filter_settings table is read only
by the explicit one-time import helper.
"""

from datetime import datetime, timezone
import json

from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


ROOT_FIELDS = {
    "collection", "columns", "filters", "row_formatting", "javascript",
    "load_mode", "page_size", "updated_at",
}

COLUMN_FIELDS = (
    "field", "title", "type", "width", "visible", "editable", "filter",
    "sort", "header_align", "text_align", "color", "background", "bold",
    "type_format_text", "type_format_json", "calendar_views", "action",
    "tab_number", "tab_field",
)
FILTER_FIELDS = (
    "field", "type", "title", "type_format", "calendar_views", "current_date",
    "exact", "multiple", "unique", "lookup_sources",
)
FORMATTING_FIELDS = ("condition", "color", "background", "bold")


def create_schema(conn):
    """Create the five settings tables without touching the legacy table."""
    conn.execute("""CREATE TABLE IF NOT EXISTS ui_table_settings (
        settings_key text PRIMARY KEY,
        page_name text,
        collection_name text,
        load_mode text CHECK (load_mode IN ('all', 'filtered')),
        page_size integer CHECK (page_size IS NULL OR page_size > 0),
        updated_at timestamp without time zone,
        javascript_present boolean NOT NULL DEFAULT false,
        javascript_key_field text,
        javascript_revision text
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS ui_table_columns (
        settings_key text NOT NULL REFERENCES ui_table_settings(settings_key)
            ON DELETE CASCADE,
        position integer NOT NULL CHECK (position >= 0),
        field text NOT NULL,
        title text,
        type text,
        width integer,
        visible boolean,
        editable boolean,
        "filter" boolean,
        sort text,
        header_align text,
        text_align text,
        color text,
        background text,
        bold boolean,
        type_format_text text,
        type_format_json jsonb,
        calendar_views text[],
        action jsonb,
        tab_number double precision,
        tab_field text,
        PRIMARY KEY (settings_key, field),
        CONSTRAINT ui_table_columns_position_unique
            UNIQUE (settings_key, position) DEFERRABLE INITIALLY DEFERRED,
        CHECK (tab_number IS NULL OR tab_field IS NULL)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS ui_table_filters (
        settings_key text NOT NULL REFERENCES ui_table_settings(settings_key)
            ON DELETE CASCADE,
        position integer NOT NULL CHECK (position >= 0),
        field text NOT NULL,
        type text NOT NULL,
        title text,
        type_format text,
        calendar_views text[],
        "current_date" boolean,
        exact boolean,
        multiple boolean,
        "unique" boolean,
        lookup_sources jsonb,
        PRIMARY KEY (settings_key, field),
        CONSTRAINT ui_table_filters_position_unique
            UNIQUE (settings_key, position) DEFERRABLE INITIALLY DEFERRED
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS ui_table_row_formatting (
        settings_key text NOT NULL REFERENCES ui_table_settings(settings_key)
            ON DELETE CASCADE,
        position integer NOT NULL CHECK (position >= 0),
        condition jsonb NOT NULL,
        color text,
        background text,
        bold boolean,
        PRIMARY KEY (settings_key, position)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS ui_table_javascript (
        settings_key text NOT NULL REFERENCES ui_table_settings(settings_key)
            ON DELETE CASCADE,
        scope text NOT NULL CHECK (scope IN ('column', 'cell')),
        row_key text NOT NULL DEFAULT '',
        field text NOT NULL,
        code text NOT NULL,
        position integer NOT NULL CHECK (position >= 0),
        PRIMARY KEY (settings_key, scope, row_key, field),
        CONSTRAINT ui_table_javascript_position_unique
            UNIQUE (settings_key, position) DEFERRABLE INITIALLY DEFERRED,
        CHECK (scope = 'cell' OR row_key = '')
    )""")


def _rows(conn, query, params=()):
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(query, params).fetchall()


def _optional(source, fields):
    return {field: source[field] for field in fields if source[field] is not None}


def read_document(conn, key):
    """Rebuild the structure expected by the existing UI from typed rows."""
    parents = _rows(conn, "SELECT * FROM ui_table_settings WHERE settings_key=%s", (key,))
    if not parents:
        return None
    parent = parents[0]
    document = _optional(parent, ("load_mode", "page_size", "updated_at"))
    if parent["collection_name"] is not None:
        document["collection"] = parent["collection_name"]

    document["columns"] = []
    for row in _rows(conn, """SELECT * FROM ui_table_columns WHERE settings_key=%s
            ORDER BY position, field""", (key,)):
        item = _optional(row, COLUMN_FIELDS[:13])
        if row["type_format_text"] is not None:
            item["type_format"] = row["type_format_text"]
        elif row["type_format_json"] is not None:
            item["type_format"] = row["type_format_json"]
        if row["calendar_views"] is not None:
            item["calendar_views"] = row["calendar_views"]
        if row["action"] is not None:
            item["action"] = row["action"]
        if row["tab_number"] is not None:
            number = row["tab_number"]
            item["tab"] = int(number) if number.is_integer() else number
        elif row["tab_field"] is not None:
            item["tab"] = row["tab_field"]
        document["columns"].append(item)

    document["filters"] = []
    for row in _rows(conn, """SELECT * FROM ui_table_filters WHERE settings_key=%s
            ORDER BY position, field""", (key,)):
        item = _optional(row, FILTER_FIELDS[:9])
        if row["lookup_sources"] is not None:
            item["collection"] = row["lookup_sources"]
        document["filters"].append(item)

    document["row_formatting"] = [
        _optional(row, FORMATTING_FIELDS)
        for row in _rows(conn, """SELECT * FROM ui_table_row_formatting
            WHERE settings_key=%s ORDER BY position""", (key,))
    ]

    if parent["javascript_present"]:
        javascript = {"columns": {}, "cells": {}}
        if parent["javascript_key_field"] is not None:
            javascript["key_field"] = parent["javascript_key_field"]
        if parent["javascript_revision"] is not None:
            javascript["revision"] = parent["javascript_revision"]
        for row in _rows(conn, """SELECT scope, row_key, field, code
                FROM ui_table_javascript WHERE settings_key=%s
                ORDER BY position""", (key,)):
            if row["scope"] == "column":
                javascript["columns"][row["field"]] = row["code"]
            else:
                javascript["cells"].setdefault(row["row_key"], {})[row["field"]] = row["code"]
        document["javascript"] = javascript
    return document


def list_documents(conn, collection_name=None):
    if collection_name is None:
        keys = conn.execute("SELECT settings_key FROM ui_table_settings ORDER BY settings_key").fetchall()
    else:
        keys = conn.execute("""SELECT settings_key FROM ui_table_settings
            WHERE collection_name=%s ORDER BY settings_key""", (collection_name,)).fetchall()
    return [(key, read_document(conn, key)) for (key,) in keys]


def _insert(conn, table, values):
    fields = tuple(values)
    query = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
        sql.Identifier(table),
        sql.SQL(", ").join(map(sql.Identifier, fields)),
        sql.SQL(", ").join(sql.Placeholder() for _ in fields),
    )
    conn.execute(query, tuple(values.values()))


def _timestamp(value):
    if value is None:
        return value
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime):
        raise ValueError("updated_at должен быть датой или ISO-строкой")
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def _jsonb(value):
    return Jsonb(value, dumps=lambda item: json.dumps(item, ensure_ascii=False, default=str))


def upsert_document(conn, key, values):
    """Apply a Mongo-style $set patch atomically to the relational rows."""
    unknown = set(values) - ROOT_FIELDS
    if unknown:
        raise ValueError(f"Неизвестные поля настроек: {', '.join(sorted(unknown))}")
    # Serialize partial updates of the same document before reading its sections.
    conn.execute("""INSERT INTO ui_table_settings (settings_key) VALUES (%s)
        ON CONFLICT (settings_key) DO NOTHING""", (key,))
    conn.execute("SELECT 1 FROM ui_table_settings WHERE settings_key=%s FOR UPDATE", (key,))
    document = {**(read_document(conn, key) or {}), **values}
    collection_name = document.get("collection")
    page_name = str(key)
    if collection_name and page_name.endswith(f":{collection_name}"):
        page_name = page_name[:-(len(collection_name) + 1)]
    javascript = document.get("javascript")
    if javascript is not None and not isinstance(javascript, dict):
        raise ValueError("javascript должен быть объектом")
    conn.execute("""INSERT INTO ui_table_settings
        (settings_key, page_name, collection_name, load_mode, page_size,
         updated_at, javascript_present, javascript_key_field, javascript_revision)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (settings_key) DO UPDATE SET
            page_name=EXCLUDED.page_name,
            collection_name=EXCLUDED.collection_name,
            load_mode=EXCLUDED.load_mode,
            page_size=EXCLUDED.page_size,
            updated_at=EXCLUDED.updated_at,
            javascript_present=EXCLUDED.javascript_present,
            javascript_key_field=EXCLUDED.javascript_key_field,
            javascript_revision=EXCLUDED.javascript_revision""", (
        key, page_name, collection_name, document.get("load_mode"),
        document.get("page_size"), _timestamp(document.get("updated_at")),
        javascript is not None,
        javascript.get("key_field") if javascript else None,
        javascript.get("revision") if javascript else None,
    ))

    for table in ("ui_table_columns", "ui_table_filters", "ui_table_row_formatting",
                  "ui_table_javascript"):
        conn.execute(sql.SQL("DELETE FROM {} WHERE settings_key=%s").format(sql.Identifier(table)),
                     (key,))

    columns = document.get("columns", [])
    filters = document.get("filters", [])
    formatting = document.get("row_formatting", [])
    if not all(isinstance(items, list) for items in (columns, filters, formatting)):
        raise ValueError("columns, filters и row_formatting должны быть списками")
    for position, item in enumerate(columns):
        if not isinstance(item, dict) or not item.get("field"):
            raise ValueError("Настройка колонки должна содержать field")
        row = {"settings_key": key, "position": position}
        row.update({field: item.get(field) for field in COLUMN_FIELDS[:13]})
        type_format = item.get("type_format")
        if type_format is not None and not isinstance(type_format, (str, dict, list)):
            raise ValueError("type_format должен быть строкой, объектом или списком")
        row["type_format_text"] = type_format if isinstance(type_format, str) else None
        row["type_format_json"] = _jsonb(type_format) if isinstance(type_format, (dict, list)) else None
        row["calendar_views"] = item.get("calendar_views")
        row["action"] = _jsonb(item["action"]) if "action" in item else None
        tab = item.get("tab")
        row["tab_number"] = tab if isinstance(tab, (int, float)) and not isinstance(tab, bool) else None
        row["tab_field"] = tab if isinstance(tab, str) else None
        _insert(conn, "ui_table_columns", row)
    for position, item in enumerate(filters):
        if not isinstance(item, dict) or not item.get("field") or not item.get("type"):
            raise ValueError("Настройка фильтра должна содержать field и type")
        row = {"settings_key": key, "position": position}
        row.update({field: item.get(field) for field in FILTER_FIELDS[:9]})
        row["lookup_sources"] = _jsonb(item["collection"]) if "collection" in item else None
        _insert(conn, "ui_table_filters", row)
    for position, item in enumerate(formatting):
        if not isinstance(item, dict) or not isinstance(item.get("condition"), dict):
            raise ValueError("Правило оформления должно содержать condition")
        row = {"settings_key": key, "position": position}
        row.update({field: _jsonb(item[field]) if field == "condition" else item.get(field)
                    for field in FORMATTING_FIELDS})
        _insert(conn, "ui_table_row_formatting", row)
    if javascript is not None:
        position = 0
        for field, code in javascript.get("columns", {}).items():
            _insert(conn, "ui_table_javascript", {
                "settings_key": key, "scope": "column", "row_key": "",
                "field": field, "code": code, "position": position,
            })
            position += 1
        for row_key, rules in javascript.get("cells", {}).items():
            for field, code in rules.items():
                _insert(conn, "ui_table_javascript", {
                    "settings_key": key, "scope": "cell", "row_key": str(row_key),
                    "field": field, "code": code, "position": position,
                })
                position += 1


def import_legacy_documents(conn):
    """Copy only missing settings from the legacy PostgreSQL table."""
    imported = []
    rows = conn.execute("SELECT key, document FROM ui_filter_settings ORDER BY key").fetchall()
    for key, document in rows:
        if read_document(conn, key) is None:
            upsert_document(conn, key, document)
            imported.append(key)
    return imported
