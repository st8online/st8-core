# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Готовые правила справочников для подписей графика."""

from dataclasses import dataclass

from psycopg import sql

from app_common import normalize_reference_formats, reference_formats_as_list
from app_db import (
    _reference_order,
    _reference_specs,
    _reference_table_name,
    _sql_filter,
    _table_columns,
)


@dataclass(frozen=True)
class ReferenceRule:
    key: str
    label: str
    sources: tuple


def _source(table, key, label, filters):
    return {"source_table": table, "source_key": key, "source_label": label,
            "source_filter": filters or {}}


def reference_rules(conn, table):
    """Читает правила таблицы и страниц с той же коллекцией."""
    registered, configured = conn.execute("""SELECT
        to_regclass('ui_work_references') IS NOT NULL,
        to_regclass('ui_table_columns') IS NOT NULL""").fetchone()
    rules = {}
    if registered:
        by_field = {}
        for spec in _reference_specs(conn, table):
            if spec["kind"] == "список":
                by_field.setdefault(spec["field"], []).append(_source(
                    spec["source_table"], spec["source_key"], spec["source_label"], spec["source_filter"],
                ))
        for field, sources in by_field.items():
            rules[field] = [ReferenceRule("table", "Настройки таблицы", tuple(sources))]

    if configured:
        rows = conn.execute("""SELECT s.settings_key, COALESCE(p.label, s.page_name, s.settings_key),
                c.field, c.type_format_json
            FROM ui_table_settings s
            JOIN ui_table_columns c USING (settings_key)
            LEFT JOIN ui_menu p ON p.type='page' AND p.name=s.page_name
            WHERE s.collection_name=%s AND c.type='список'
            ORDER BY s.settings_key, c.position""", (table.removeprefix("work_"),)).fetchall()
        for settings_key, label, field, formats in rows:
            references = reference_formats_as_list(normalize_reference_formats(formats))
            try:
                sources = tuple(
                    _source(_reference_table_name(ref["table"]), ref["_sid"], ref["name"], ref.get("filtr"))
                    for ref in references
                )
            except ValueError:
                continue
            if sources:
                rules.setdefault(field, []).append(ReferenceRule(f"page:{settings_key}", label, sources))
    return rules


def distinct_rules(rules):
    """Одинаковые правила таблицы и страниц показываются одним вариантом."""
    unique = []
    for rule in rules:
        if not any(rule.sources == other.sources for other in unique):
            unique.append(rule)
    return unique


def selected_rule(rules, key):
    if key is not None:
        match = next((rule for rule in rules if rule.key == key), None)
        if match is not None:
            return match
    unique = distinct_rules(rules)
    return unique[0] if len(unique) == 1 else None


def reference_labels(conn, rule, ids):
    """Разрешает только ID из готовой сводки с приоритетом справочников из настроек."""
    labels = {}
    remaining = set(ids) - {None}
    for source in rule.sources:
        if not remaining:
            break
        table = source["source_table"]
        try:
            columns = _table_columns(conn, table)
            key, label = source["source_key"], source["source_label"]
            if key not in columns or label not in columns:
                continue
            condition, params = _sql_filter(source["source_filter"], columns)
            order = _reference_order(conn, table)
        except ValueError:
            continue
        query = sql.SQL("""SELECT DISTINCT ON ({key}) {key}, {label}::text
            FROM {table} WHERE {key} = ANY(%s) AND ({condition})
            ORDER BY {key}, {order}""").format(
                key=sql.Identifier(key), label=sql.Identifier(label),
                table=sql.Identifier("public", table), condition=condition, order=order,
            )
        for value, name in conn.execute(query, (list(remaining), *params)).fetchall():
            remaining.discard(value)
            if name is not None:
                labels[value] = name
    return labels
