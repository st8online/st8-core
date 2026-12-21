# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Physical PostgreSQL tables and typed columns for report results."""

import re
from dataclasses import dataclass

from psycopg import sql
from psycopg.rows import dict_row

from app_db import (
    PostgresTable, _adapt_table_value, _column_sql_type, _direct_reference_specs,
    _table_columns, get_postgres_pool, new_id,
    upsert_table_settings_document,
)


REPORT_COLUMN_TYPES = {
    "строка": "text",
    "_sid": "text",
    "число": "numeric",
    "дата": "timestamp without time zone",
    "boolean": "boolean",
    "данные": "jsonb",
    "JSON / Данные": "jsonb",
}
TECHNICAL_FIELDS = {"_id", "report_user_id", "report_run_id", "_formula_overrides"}
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")


def report_table_name(collection_name):
    name = str(collection_name or "").strip()
    if not _NAME_RE.fullmatch(name):
        raise ValueError(f"Недопустимое имя таблицы отчёта: {name}")
    return f"report_{name}"


def ensure_report_table(collection_name):
    with get_postgres_pool().connection() as conn:
        create_report_table(conn, collection_name)


def create_report_table(conn, collection_name):
    table_name = report_table_name(collection_name)
    conn.execute(sql.SQL("""CREATE TABLE IF NOT EXISTS {} (
        _id text PRIMARY KEY,
        report_user_id text NOT NULL,
        report_run_id text NOT NULL,
        _formula_overrides jsonb
    )""").format(sql.Identifier(table_name)))
    conn.execute(sql.SQL("CREATE INDEX IF NOT EXISTS {} ON {} (report_user_id, report_run_id)").format(
        sql.Identifier(f"{table_name}_run_idx"), sql.Identifier(table_name)))
    return table_name


@dataclass
class UpdateResult:
    matched_count: int


class ReportRows(PostgresTable):
    """Report result table with the write methods used by report handlers."""

    def __init__(self, collection_name, settings_id=None, actor_id=None):
        super().__init__(
            collection_name, table_name=report_table_name(collection_name),
            direct_reference_settings_key=settings_id,
        )
        self.actor_id = actor_id

    def ensure_columns(self, settings):
        """Make existing report settings usable with a newly created physical table."""
        with get_postgres_pool().connection() as conn:
            columns = _table_columns(conn, self.table_name)
            for setting in settings:
                if not isinstance(setting, dict) or "action" in setting:
                    continue
                field = str(setting.get("field") or "").strip()
                if field in TECHNICAL_FIELDS or not field:
                    continue
                kind = setting.get("type")
                if kind not in REPORT_COLUMN_TYPES and kind != "список":
                    raise ValueError(f"Неизвестный тип столбца отчёта: {kind}")
                expected = (_column_sql_type(setting, None) if kind == "список"
                            else REPORT_COLUMN_TYPES[kind])
                if field in columns:
                    if columns[field][0] != expected:
                        raise ValueError(f"Тип столбца «{field}» не совпадает с настройками отчёта")
                    continue
                conn.execute(sql.SQL("ALTER TABLE {} ADD COLUMN {} {}").format(
                    sql.Identifier(self.table_name), sql.Identifier(field), sql.SQL(expected)))
                columns[field] = (expected, "")

    def insert_one(self, document):
        return self.insert_row(document)

    def insert_many(self, documents):
        rows = []
        for document in documents:
            row = dict(document)
            row["_id"] = str(row.get("_id") or new_id())
            if not row.get("report_user_id") or not row.get("report_run_id"):
                raise ValueError("У строки отчёта должны быть report_user_id и report_run_id")
            rows.append(row)
        if not rows:
            return []
        with get_postgres_pool().connection() as conn:
            columns = _table_columns(conn, self.table_name)
            for row in rows:
                unknown = set(row) - set(columns)
                if unknown:
                    raise ValueError(f"Создайте столбцы отчёта: {', '.join(sorted(unknown))}")
                fields = list(row)
                statement = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                    sql.Identifier(self.table_name),
                    sql.SQL(", ").join(map(sql.Identifier, fields)),
                    sql.SQL(", ").join(sql.Placeholder() for _ in fields),
                )
                conn.execute(statement, [
                    _adapt_table_value(row[field], columns[field]) for field in fields
                ])
        return [row["_id"] for row in rows]

    def _condition(self, query):
        query = dict(query)
        expression = query.pop("$expr", None)
        if expression is not None:
            try:
                if expression["$eq"][0] != {"$toString": "$_id"}:
                    raise ValueError("Неподдерживаемый фильтр строки отчёта")
                query["_id"] = expression["$eq"][1]
            except (KeyError, IndexError, TypeError) as error:
                raise ValueError("Неподдерживаемый фильтр строки отчёта") from error
        if set(query) - {"_id", "report_user_id", "report_run_id"}:
            raise ValueError("Неподдерживаемый фильтр строк отчёта")
        clauses, params = [], []
        for field, value in query.items():
            if field == "report_run_id" and isinstance(value, dict) and set(value) == {"$in"}:
                clauses.append(sql.SQL("report_run_id=ANY(%s)"))
                params.append([str(item) for item in value["$in"]])
            elif isinstance(value, dict):
                raise ValueError("Неподдерживаемый фильтр строк отчёта")
            else:
                clauses.append(sql.SQL("{}=%s").format(sql.Identifier(field)))
                params.append(str(value))
        return sql.SQL(" AND ").join(clauses) if clauses else sql.SQL("TRUE"), params

    def update_one(self, query, update):
        if set(update) - {"$set", "$unset"}:
            raise ValueError("Неподдерживаемое изменение строки отчёта")
        condition, params = self._condition(query)
        with get_postgres_pool().connection() as conn:
            columns = _table_columns(conn, self.table_name)
            statement = sql.SQL("SELECT _id, _formula_overrides FROM {} WHERE {} LIMIT 1 FOR UPDATE").format(
                sql.Identifier(self.table_name), condition)
            row = conn.execute(statement, params).fetchone()
            if row is None:
                return UpdateResult(0)
            set_values = {}
            unset_fields = []
            overrides = dict(row[1] or {})
            override_changed = False
            for field, value in update.get("$set", {}).items():
                if field.startswith("_formula_overrides."):
                    overrides[field.split(".", 1)[1]] = value
                    override_changed = True
                else:
                    set_values[field] = value
            for field in update.get("$unset", {}):
                if field.startswith("_formula_overrides."):
                    overrides.pop(field.split(".", 1)[1], None)
                    override_changed = True
                else:
                    unset_fields.append(field)
            if override_changed:
                set_values["_formula_overrides"] = overrides or None
                unset_fields = [field for field in unset_fields if field != "_formula_overrides"]
            fields = [*set_values, *unset_fields]
            if any(field not in columns or field in {"_id", "report_user_id", "report_run_id"}
                   for field in fields) or set(set_values) & set(unset_fields):
                raise ValueError("Недопустимое поле для изменения отчёта")
            if fields:
                assignments = [sql.SQL("{}=%s").format(sql.Identifier(field)) for field in set_values]
                assignments += [sql.SQL("{}=NULL").format(sql.Identifier(field)) for field in unset_fields]
                statement = sql.SQL("UPDATE {} SET {} WHERE _id=%s").format(
                    sql.Identifier(self.table_name), sql.SQL(", ").join(assignments))
                values = [_adapt_table_value(value, columns[field])
                          for field, value in set_values.items()]
                conn.execute(statement, [*values, row[0]])
        return UpdateResult(1)

    def delete_many(self, query):
        condition, params = self._condition(query)
        statement = sql.SQL("DELETE FROM {} WHERE {}").format(
            sql.Identifier(self.table_name), condition)
        with get_postgres_pool().connection() as conn:
            return conn.execute(statement, params).rowcount

    def add_column(self, setting, settings_key, settings_values):
        from settings_versions import (
            begin_automatic_settings_version,
            finish_automatic_settings_version,
        )
        field = str(setting["field"])
        kind = setting["type"]
        if field in TECHNICAL_FIELDS or not field or "\x00" in field or "." in field or field.startswith("$"):
            raise ValueError("Недопустимое имя столбца отчёта")
        if kind not in REPORT_COLUMN_TYPES and kind != "список":
            raise ValueError(f"Неизвестный тип столбца отчёта: {kind}")
        with get_postgres_pool().connection() as conn:
            if field in _table_columns(conn, self.table_name):
                raise ValueError(f"Столбец «{field}» уже существует")
            column_type = (_column_sql_type(setting, None) if kind == "список"
                           else REPORT_COLUMN_TYPES[kind])
            begin_automatic_settings_version(conn, self.actor_id)
            conn.execute(sql.SQL("ALTER TABLE {} ADD COLUMN {} {}").format(
                sql.Identifier(self.table_name), sql.Identifier(field),
                sql.SQL(column_type)))
            upsert_table_settings_document(conn, settings_key, settings_values)
            if kind == "список":
                _direct_reference_specs(conn, settings_key, _table_columns(conn, self.table_name))
            finish_automatic_settings_version(
                conn, self.actor_id, f"Добавлен столбец {self.table_name}.{field}")

    def drop_column(self, field, settings_key, settings_values):
        from settings_versions import (
            begin_automatic_settings_version,
            finish_automatic_settings_version,
        )
        if field in TECHNICAL_FIELDS:
            raise ValueError("Нельзя удалить служебный столбец отчёта")
        with get_postgres_pool().connection() as conn:
            if field not in _table_columns(conn, self.table_name):
                raise ValueError(f"Столбец «{field}» не найден")
            begin_automatic_settings_version(conn, self.actor_id)
            conn.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(
                sql.Identifier(self.table_name), sql.Identifier(field)))
            upsert_table_settings_document(conn, settings_key, settings_values)
            finish_automatic_settings_version(
                conn, self.actor_id, f"Удалён столбец {self.table_name}.{field}")
