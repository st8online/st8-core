# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Хранилище схемы и физических столбцов редактируемых таблиц."""

from datetime import datetime

from psycopg import sql

import app_db as db
from . import data_store


_page = data_store._page
_schema = data_store._schema
_value_type = data_store._value_type
MANAGED_FIELDS = data_store.MANAGED_FIELDS


def _schema_items(columns, document):
    configured = {
        item["field"]: item for item in document.get("columns", [])
        if isinstance(item, dict) and item.get("field") in columns
    }
    return [{
        "field": field,
        "sql_type": (column["udt_name"].removeprefix("_") + "[]"
                     if column["sql_type"] == "ARRAY" else column["sql_type"]),
        "value_type": _value_type(column),
        "nullable": column["nullable"],
        "writable": field not in MANAGED_FIELDS and _value_type(column) != "unsupported",
        "required": (field not in MANAGED_FIELDS and not column["nullable"]
                     and column["default"] is None),
        "ui_type": configured.get(field, {}).get("type"),
        "type_format": configured.get(field, {}).get("type_format"),
    } for field, column in columns.items()]


def get_schema(page_id):
    with db.get_postgres_pool().connection() as conn:
        page = _page(conn, page_id)
        _, columns = _schema(conn, page["collection_name"])
        key = f"{page['name']}:{page['collection_name']}"
        document = db.read_table_settings_document(conn, key) or {}
        return _schema_items(columns, document)


def get_column_details(page_id):
    """Читает настройки и физические типы столбцов в одной транзакции."""
    with db.get_postgres_pool().connection() as conn:
        page = _page(conn, page_id)
        _, columns = _schema(conn, page["collection_name"])
        _, document, _, settings = _column_settings(conn, page, columns)
        physical = {item["field"]: item for item in _schema_items(columns, document)}
        return [
            {**item, **{key: value for key, value in physical[item["field"]].items()
                       if key not in {"field", "ui_type", "type_format"}}}
            for item in settings
        ]


def _column_settings(conn, page, columns):
    from app_common import normalize_table_settings

    key = f"{page['name']}:{page['collection_name']}"
    document = db.read_table_settings_document(conn, key) or {}
    mapping = {
        "text": str, "numeric": float, "boolean": bool,
        "timestamp without time zone": datetime,
        "timestamp with time zone": datetime,
        "jsonb": dict, "ARRAY": list,
    }
    column_types = {
        field: {mapping.get(info["sql_type"], object)}
        for field, info in columns.items()
    }
    normalized = normalize_table_settings(
        document.get("columns", []), list(columns), column_types,
    )
    return key, document, column_types, normalized


def _check_column_name(field):
    if (not isinstance(field, str) or not field.strip() or field != field.strip()
            or field in MANAGED_FIELDS or field.startswith("$")
            or "." in field or "\x00" in field):
        raise ValueError("Недопустимое имя нового или удаляемого столбца.")


def create_column(page_id, setting, actor_id):
    from app_common import default_table_column_setting, normalize_table_settings
    from settings_versions import begin_automatic_settings_version, finish_automatic_settings_version

    field = setting["field"]
    _check_column_name(field)
    with db.get_postgres_pool().connection() as conn:
        conn.execute("SELECT 1 FROM ui_menu WHERE id=%s AND type='page' FOR UPDATE", (page_id,))
        page = _page(conn, page_id)
        table, columns = _schema(conn, page["collection_name"])
        if field in columns:
            raise ValueError(f"Столбец {field} уже существует.")
        key = f"{page['name']}:{page['collection_name']}"
        conn.execute("SELECT 1 FROM ui_table_settings WHERE settings_key=%s FOR UPDATE", (key,))
        key, _document, column_types, current = _column_settings(conn, page, columns)
        new_setting = default_table_column_setting(field, column_types)
        new_setting.update({
            "число": {"width": 120, "text_align": "right"},
            "дата": {"width": 170},
            "boolean": {"width": 100, "text_align": "center"},
            "_sid": {"width": 220},
            "список": {"width": 220},
            "мультисписок": {"width": 220},
        }.get(setting["type"], {}))
        new_setting.update(setting)
        updated = normalize_table_settings(
            [*current, new_setting], [*columns, field], column_types, strict=True,
        )
        normalized_new = next(item for item in updated if item["field"] == field)
        physical_type = db._column_sql_type(normalized_new, db.PostgresTableDatabase())
        begin_automatic_settings_version(conn, actor_id)
        conn.execute(sql.SQL("ALTER TABLE {} ADD COLUMN {} {}").format(
            sql.Identifier(table), sql.Identifier(field), sql.SQL(physical_type),
        ))
        db._upsert_table_settings(conn, key, {
            "collection": page["collection_name"], "columns": updated,
            "updated_at": datetime.now(),
        })
        finish_automatic_settings_version(
            conn, actor_id, f"Добавлен столбец {table}.{field}",
        )
    db.write_action_log(actor_id, "create", "column", field, page["label"],
                        page["collection_name"])
    return updated


def delete_column(page_id, field, actor_id):
    from settings_versions import begin_automatic_settings_version, finish_automatic_settings_version

    _check_column_name(field)
    with db.get_postgres_pool().connection() as conn:
        conn.execute("SELECT 1 FROM ui_menu WHERE id=%s AND type='page' FOR UPDATE", (page_id,))
        page = _page(conn, page_id)
        table, columns = _schema(conn, page["collection_name"])
        if field not in columns:
            raise LookupError("Столбец не найден.")
        key = f"{page['name']}:{page['collection_name']}"
        conn.execute("SELECT 1 FROM ui_table_settings WHERE settings_key=%s FOR UPDATE", (key,))
        key, document, _column_types, current = _column_settings(conn, page, columns)
        if conn.execute("""SELECT 1 FROM ui_work_references
            WHERE source_table=%s AND (source_key=%s OR source_label=%s) LIMIT 1""",
            (table, field, field)).fetchone():
            raise ValueError(f"Столбец {field} используется как поле справочника.")
        updated = [
            {key_name: value for key_name, value in item.items()
             if key_name != "tab" or value != field}
            for item in current if item["field"] != field
        ]
        filters = [item for item in document.get("filters", []) if item.get("field") != field]
        rules = [item for item in document.get("row_formatting", [])
                 if field not in item.get("condition", {})]
        values = {
            "collection": page["collection_name"], "columns": updated,
            "filters": filters, "row_formatting": rules,
            "updated_at": datetime.now(),
        }
        javascript = document.get("javascript")
        if isinstance(javascript, dict):
            if javascript.get("key_field") == field:
                raise ValueError("Столбец используется как ключ формул JavaScript.")
            javascript = {**javascript,
                          "columns": {name: code for name, code in javascript.get("columns", {}).items()
                                      if name != field},
                          "cells": {row_id: {name: code for name, code in formulas.items()
                                              if name != field}
                                    for row_id, formulas in javascript.get("cells", {}).items()}}
            values["javascript"] = javascript
        begin_automatic_settings_version(conn, actor_id)
        db._upsert_table_settings(conn, key, values)
        conn.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(
            sql.Identifier(table), sql.Identifier(field),
        ))
        finish_automatic_settings_version(
            conn, actor_id, f"Удалён столбец {table}.{field}",
        )
    db.write_action_log(actor_id, "delete", "column", field, page["label"],
                        page["collection_name"])
    return updated
