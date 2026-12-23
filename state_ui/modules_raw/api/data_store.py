# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Транзакционные операции HTTP API с данными редактируемых таблиц."""

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import json

from psycopg import sql
from psycopg.rows import dict_row

import app_db as db


EDITABLE_SOURCES = {
    db.PAGE_SOURCE_TABLE_EDIT_TEMPLATE,
    db.PAGE_SOURCE_TABLE_EDIT_FORM_TEMPLATE,
}
MANAGED_FIELDS = {"_id", "create_at_ui", "update_at_ui", "modified_by_ui"}
COMPARISONS = {
    "$eq": "IS NOT DISTINCT FROM", "$ne": "IS DISTINCT FROM",
    "$gt": ">", "$gte": ">=", "$lt": "<", "$lte": "<=",
}


def _page(conn, page_id):
    page = db._pg_get_menu(conn, page_id)
    if not page or page.get("type") != "page":
        raise LookupError("Страница не найдена.")
    if page.get("page_source") not in EDITABLE_SOURCES:
        raise ValueError("Работа с данными доступна только для редактируемых табличных шаблонов.")
    return page


def _schema(conn, collection_name):
    table = db._work_table_name(collection_name)
    rows = conn.execute("""SELECT column_name, data_type, udt_name, is_nullable, column_default
        FROM information_schema.columns WHERE table_schema='public' AND table_name=%s
        ORDER BY ordinal_position""", (table,)).fetchall()
    if not rows:
        raise ValueError(f"Таблица PostgreSQL {table} не найдена.")
    columns = {
        name: {"sql_type": data_type, "udt_name": udt_name,
               "nullable": nullable == "YES", "default": default}
        for name, data_type, udt_name, nullable, default in rows
    }
    return table, columns


def _value_type(column):
    kind = column["sql_type"]
    if kind == "text":
        return "string"
    if kind == "numeric":
        return "number"
    if kind == "boolean":
        return "boolean"
    if kind.startswith("timestamp"):
        return "datetime"
    if kind == "jsonb":
        return "json"
    if kind == "ARRAY":
        return {"_text": "array<string>", "_numeric": "array<number>"}.get(
            column["udt_name"], "unsupported",
        )
    return "unsupported"


def _convert(field, value, column):
    if value is None:
        return None
    kind = column["sql_type"]
    if kind == "text":
        if isinstance(value, str):
            return value
    elif kind == "numeric":
        if isinstance(value, (int, float, str)) and not isinstance(value, bool):
            try:
                number = Decimal(str(value))
                if number.is_finite():
                    return number
            except InvalidOperation:
                pass
    elif kind == "boolean":
        if isinstance(value, bool):
            return value
    elif kind.startswith("timestamp"):
        if isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                pass
            else:
                if ((kind == "timestamp with time zone" and parsed.tzinfo is not None)
                        or (kind == "timestamp without time zone" and parsed.tzinfo is None)):
                    return parsed
    elif kind == "jsonb":
        try:
            json.dumps(value, allow_nan=False)
        except (TypeError, ValueError):
            pass
        else:
            return db._adapt_table_value(value, (kind, column["udt_name"]))
    elif kind == "ARRAY" and isinstance(value, list):
        element = {"_text": "text", "_numeric": "numeric"}.get(column["udt_name"])
        if element:
            item_column = {"sql_type": element, "udt_name": element}
            try:
                return [_convert(field, item, item_column) for item in value]
            except ValueError:
                pass
    raise ValueError(f"Поле {field}: ожидается значение типа {_value_type(column)}.")


def _values(values, columns, *, allow_empty=False):
    if not isinstance(values, dict) or (not values and not allow_empty):
        raise ValueError("Передайте непустой объект значений полей.")
    result = {}
    for field, value in values.items():
        if field not in columns:
            raise ValueError(f"Поле {field} отсутствует в таблице.")
        if field in MANAGED_FIELDS:
            raise ValueError(f"Поле {field} устанавливается сервером.")
        if value is None and not columns[field]["nullable"]:
            raise ValueError(f"Поле {field} не допускает null.")
        result[field] = _convert(field, value, columns[field])
    return result


def _structured_condition(field, predicate, column):
    kind = column["sql_type"]
    if kind == "jsonb" and isinstance(predicate, dict):
        operators = (predicate if any(key.startswith("$") for key in predicate)
                     else {"$eq": predicate})
    elif kind == "ARRAY" and isinstance(predicate, list):
        operators = {"$eq": predicate}
    elif isinstance(predicate, dict):
        operators = predicate
    else:
        operators = {"$eq": predicate}
    allowed = {"$eq", "$ne", "$contains", "$is_null"}
    if kind == "ARRAY":
        allowed.add("$overlap")
    if not operators or set(operators) - allowed:
        raise ValueError(f"Некорректное условие для поля {field}.")

    identifier = sql.Identifier(field)
    clauses, params = [], []
    array_type = {"_text": "text[]", "_numeric": "numeric[]"}.get(column["udt_name"])
    if kind == "ARRAY" and array_type is None:
        raise ValueError(f"Условия для поля {field} этого типа не поддерживаются.")
    for operator, value in operators.items():
        if operator == "$is_null":
            if not isinstance(value, bool):
                raise ValueError(f"Для {field}.$is_null требуется true или false.")
            clauses.append(sql.SQL("{} IS " + ("NULL" if value else "NOT NULL")).format(
                identifier))
        elif operator in {"$eq", "$ne"}:
            converted = _convert(field, value, column)
            if kind == "ARRAY" and value is not None and not isinstance(value, list):
                raise ValueError(f"Для {field}.{operator} требуется массив или null.")
            sign = COMPARISONS[operator]
            cast = "::" + array_type if kind == "ARRAY" else ""
            clauses.append(sql.SQL("{} " + sign + " %s" + cast).format(identifier))
            params.append(converted)
        elif operator == "$contains" and kind == "jsonb":
            if value is None:
                raise ValueError(f"Для {field}.$contains значение null недопустимо.")
            clauses.append(sql.SQL("{} @> %s").format(identifier))
            params.append(_convert(field, value, column))
        elif operator == "$contains" and kind == "ARRAY":
            element_type = "text" if array_type == "text[]" else "numeric"
            element = {"sql_type": element_type, "udt_name": element_type}
            if value is None or isinstance(value, list):
                raise ValueError(f"Для {field}.$contains требуется один элемент массива.")
            clauses.append(sql.SQL("%s = ANY({})").format(identifier))
            params.append(_convert(field, value, element))
        elif operator == "$overlap" and kind == "ARRAY":
            if not isinstance(value, list) or not value:
                raise ValueError(f"Для {field}.$overlap нужен непустой массив.")
            clauses.append(sql.SQL("{} && %s::" + array_type).format(identifier))
            params.append(_convert(field, value, column))
        else:
            raise ValueError(f"Некорректное условие для поля {field}.")
    return clauses, params


def _condition(where, columns, depth=0):
    if not isinstance(where, dict) or not where or depth > 5:
        raise ValueError("Условие должно быть непустым объектом с глубиной не более 5.")
    clauses, params = [], []
    for field, predicate in where.items():
        if field in {"$and", "$or"}:
            if not isinstance(predicate, list) or not predicate:
                raise ValueError(f"{field} должен содержать непустой список условий.")
            parts = [_condition(item, columns, depth + 1) for item in predicate]
            separator = " AND " if field == "$and" else " OR "
            clauses.append(sql.SQL("(") + sql.SQL(separator).join(part[0] for part in parts)
                           + sql.SQL(")"))
            params.extend(value for part in parts for value in part[1])
            continue
        if field not in columns:
            raise ValueError(f"Поле {field} отсутствует в таблице.")
        column = columns[field]
        if column["sql_type"] in {"jsonb", "ARRAY"}:
            parts, values = _structured_condition(field, predicate, column)
            clauses.extend(parts)
            params.extend(values)
            continue
        operators = predicate if isinstance(predicate, dict) else {"$eq": predicate}
        if not operators or any(op not in {*COMPARISONS, "$in", "$nin", "$is_null"}
                                for op in operators):
            raise ValueError(f"Некорректное условие для поля {field}.")
        identifier = sql.Identifier(field)
        for operator, value in operators.items():
            if operator == "$is_null":
                if not isinstance(value, bool):
                    raise ValueError(f"Для {field}.$is_null требуется true или false.")
                clauses.append(sql.SQL("{} IS " + ("NULL" if value else "NOT NULL")).format(
                    identifier))
            elif operator in {"$in", "$nin"}:
                if not isinstance(value, list) or not value or any(item is None for item in value):
                    raise ValueError(f"Для {field}.{operator} нужен непустой список без null.")
                converted = [_convert(field, item, column) for item in value]
                sign = "= ANY" if operator == "$in" else "<> ALL"
                clauses.append(sql.SQL("{} " + sign + "(%s)").format(identifier))
                params.append(converted)
            else:
                if value is None and operator not in {"$eq", "$ne"}:
                    raise ValueError(f"Для {field}.{operator} значение null недопустимо.")
                converted = _convert(field, value, column)
                clauses.append(sql.SQL("{} " + COMPARISONS[operator] + " %s").format(identifier))
                params.append(converted)
    return sql.SQL(" AND ").join(clauses), params


def _row_ids(conn, table, where, columns):
    clause, params = _condition(where, columns)
    statement = sql.SQL("SELECT _id FROM {} WHERE {} FOR UPDATE").format(
        sql.Identifier(table), clause,
    )
    return [row[0] for row in conn.execute(statement, params).fetchall()]


def _json_value(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return value


def query_rows(page_id, where, limit, offset, include_formulas=False, report_run_id=None):
    """Читает строки страницы и при необходимости добавляет результаты формул."""
    from report_action_columns import resolve_target_table

    with db.get_postgres_pool().connection() as conn:
        page = db._pg_get_menu(conn, page_id)
        if not page or page.get("type") != "page":
            raise LookupError("Страница не найдена.")
        if page["page_source"] == db.PAGE_SOURCE_REPORT_TEMPLATE:
            from report_rows_postgres import report_table_name

            if not report_run_id:
                raise ValueError("Для отчёта укажите report_run_id сохранённого снимка.")
            if conn.execute("SELECT to_regclass('public.ui_saved_reports')").fetchone()[0] is None:
                raise LookupError("Сохранённый отчёт не найден.")
            snapshots = conn.execute("""SELECT user_id FROM ui_saved_reports
                WHERE page_id=%s AND report_run_id=%s AND saved=true""",
                (page_id, report_run_id)).fetchall()
            if len(snapshots) != 1:
                raise LookupError("Сохранённый отчёт не найден однозначно.")
            table = report_table_name(page["collection_name"])
            report_filter = sql.SQL("report_user_id=%s AND report_run_id=%s")
            report_params = [snapshots[0][0], report_run_id]
        else:
            if report_run_id is not None:
                raise ValueError("report_run_id применяется только к отчётной странице.")
            target = resolve_target_table(page)
            if target is None or target["kind"] not in {"template", "registry", "kassa"}:
                raise ValueError("Чтение строк через API недоступно для этой страницы.")
            table = db._work_table_name(target["collection_name"])
            report_filter, report_params = sql.SQL("TRUE"), []

        schema_rows = conn.execute("""SELECT column_name, data_type, udt_name, is_nullable,
            column_default FROM information_schema.columns
            WHERE table_schema='public' AND table_name=%s ORDER BY ordinal_position""",
            (table,)).fetchall()
        if not schema_rows:
            raise ValueError(f"Таблица PostgreSQL {table} не найдена.")
        columns = {
            name: {"sql_type": kind, "udt_name": udt, "nullable": nullable == "YES",
                   "default": default}
            for name, kind, udt, nullable, default in schema_rows
        }
        clause, params = _condition(where, columns) if where else (sql.SQL("TRUE"), [])
        clause = sql.SQL("({}) AND ({})").format(report_filter, clause)
        params = [*report_params, *params]
        if include_formulas:
            rules = db._calculation_page_context(conn, page_id)[-1]
            include_formulas = bool(rules["columns"] or rules["cells"])
        if include_formulas:
            from .calculation_store import (
                MAX_CALCULATION_ROWS, _browser_value, _run_calculations,
            )

            data_query = sql.SQL("SELECT * FROM {} WHERE {} ORDER BY _id LIMIT %s").format(
                sql.Identifier(table), clause,
            )
            with conn.cursor(row_factory=dict_row) as cursor:
                source_rows = cursor.execute(
                    data_query, [*params, MAX_CALCULATION_ROWS + 1],
                ).fetchall()
            if len(source_rows) > MAX_CALCULATION_ROWS:
                raise ValueError(f"Превышен предел пересчёта: {MAX_CALCULATION_ROWS} строк.")
            total = len(source_rows)
            page_rows = [_json_value(row) for row in source_rows[offset:offset + limit]]
            if source_rows:
                browser_rows = [
                    {field: _browser_value(value) for field, value in row.items()}
                    for row in source_rows
                ]
                calculated = _run_calculations(rules, browser_rows)
                if len(calculated) != total:
                    raise ValueError("Среда JavaScript вернула неполный набор строк.")
                for position, source in enumerate(source_rows):
                    if (not isinstance(calculated[position], dict)
                            or calculated[position].get("id") != str(source["_id"])
                            or not isinstance(calculated[position].get("values"), dict)):
                        raise ValueError("Среда JavaScript вернула некорректный результат строки.")
                for row, computed in zip(
                    page_rows, calculated[offset:offset + limit],
                ):
                    row.update(computed["values"])
            return {"total": total, "limit": limit, "offset": offset,
                    "rows": page_rows}

        count_query = sql.SQL("SELECT count(*) FROM {} WHERE {}").format(
            sql.Identifier(table), clause,
        )
        total = conn.execute(count_query, params).fetchone()[0]
        data_query = sql.SQL("SELECT * FROM {} WHERE {} ORDER BY _id LIMIT %s OFFSET %s").format(
            sql.Identifier(table), clause,
        )
        with conn.cursor(row_factory=dict_row) as cursor:
            rows = cursor.execute(data_query, [*params, limit, offset]).fetchall()
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "rows": [_json_value(row) for row in rows],
    }


def insert_rows(page_id, rows, actor_id):
    if not isinstance(rows, list) or not rows:
        raise ValueError("Передайте непустой массив строк.")
    with db.get_postgres_pool().connection() as conn:
        page = _page(conn, page_id)
        table, columns = _schema(conn, page["collection_name"])
        key = f"{page['name']}:{page['collection_name']}"
        document = db.read_table_settings_document(conn, key) or {}
        sid_fields = {
            item["field"] for item in document.get("columns", [])
            if isinstance(item, dict) and item.get("type") == "_sid"
            and item.get("field") in columns
        }
        now = datetime.now()
        prepared = []
        for row in rows:
            values = _values(row, columns, allow_empty=True)
            for field in sid_fields - values.keys():
                values[field] = db.new_id()
            values["_id"] = db.new_id()
            for field, value in (
                ("create_at_ui", now), ("update_at_ui", now), ("modified_by_ui", actor_id),
            ):
                if field in columns:
                    values[field] = value
            prepared.append(values)
        ids = []
        for values in prepared:
            fields = list(values)
            statement = sql.SQL("INSERT INTO {} ({}) VALUES ({}) RETURNING _id").format(
                sql.Identifier(table),
                sql.SQL(", ").join(map(sql.Identifier, fields)),
                sql.SQL(", ").join(sql.Placeholder() for _ in fields),
            )
            row_id = conn.execute(statement, list(values.values())).fetchone()[0]
            db._sync_row_references(conn, table, [row_id])
            ids.append(row_id)
    db.write_action_log(actor_id, "create", "rows", page_id, page["label"],
                        page["collection_name"], f"Добавлено строк: {len(ids)}")
    return ids


def update_rows(page_id, where, set_values, unset_fields, actor_id):
    with db.get_postgres_pool().connection() as conn:
        page = _page(conn, page_id)
        table, columns = _schema(conn, page["collection_name"])
        values = _values(set_values, columns, allow_empty=True)
        if len(unset_fields) != len(set(unset_fields)) or set(values) & set(unset_fields):
            raise ValueError("Поля set и unset должны быть уникальны и не пересекаться.")
        for field in unset_fields:
            if field not in columns or field in MANAGED_FIELDS or not columns[field]["nullable"]:
                raise ValueError(f"Поле {field} нельзя очистить.")
        if not values and not unset_fields:
            raise ValueError("Укажите set или unset.")
        row_ids = _row_ids(conn, table, where, columns)
        if not row_ids:
            return 0
        changed = set(values) | set(unset_fields)
        previous_ids = db._previous_reference_ids(conn, table, row_ids, changed)
        if "update_at_ui" in columns:
            values["update_at_ui"] = datetime.now()
        if "modified_by_ui" in columns:
            values["modified_by_ui"] = actor_id
        assignments = [sql.SQL("{} = %s").format(sql.Identifier(field)) for field in values]
        assignments.extend(sql.SQL("{} = NULL").format(sql.Identifier(field))
                           for field in unset_fields)
        statement = sql.SQL("UPDATE {} SET {} WHERE _id = ANY(%s) RETURNING _id").format(
            sql.Identifier(table), sql.SQL(", ").join(assignments),
        )
        updated = [row[0] for row in conn.execute(
            statement, [*values.values(), row_ids],
        ).fetchall()]
        db._sync_row_references(conn, table, updated, changed, previous_ids)
    db.write_action_log(actor_id, "update", "rows", page_id, page["label"],
                        page["collection_name"], f"Изменено строк: {len(updated)}")
    return len(updated)


def delete_rows(page_id, where, actor_id):
    with db.get_postgres_pool().connection() as conn:
        page = _page(conn, page_id)
        table, columns = _schema(conn, page["collection_name"])
        row_ids = _row_ids(conn, table, where, columns)
        if not row_ids:
            return 0
        statement = sql.SQL("DELETE FROM {} WHERE _id = ANY(%s)").format(sql.Identifier(table))
        deleted = conn.execute(statement, (row_ids,)).rowcount
    db.write_action_log(actor_id, "delete", "rows", page_id, page["label"],
                        page["collection_name"], f"Удалено строк: {deleted}")
    return deleted
