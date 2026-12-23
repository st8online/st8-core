# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Получение метаданных и построение запросов конструктора графиков."""

from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from optional_modules import PROJECT_ROOT

from psycopg import ClientCursor, sql

from .chart_periods import DATE_KINDS, YearComparisonPeriod, comparison_group_expressions, time_group_expression
from .chart_references import ReferenceRule, reference_labels, reference_rules, selected_rule


RESULT_LIMIT = 5000
AGGREGATES = {
    "count": "Количество строк", "count_values": "Количество значений",
    "distinct": "Уникальные значения", "sum": "Сумма", "avg": "Среднее",
    "min": "Минимум", "max": "Максимум",
}
ADDITIVE_METRICS = {"count", "count_values", "sum"}
OPERATORS = {
    "eq": "Равно", "ne": "Не равно", "contains": "Содержит",
    "gt": "Больше", "ge": "Больше или равно", "lt": "Меньше",
    "le": "Меньше или равно", "between": "Между",
    "empty": "Пусто", "filled": "Не пусто",
}
NO_VALUE = {"empty", "filled"}
SYMBOLS = {"eq": "=", "ne": "<>", "gt": ">", "ge": ">=", "lt": "<", "le": "<="}
PERIODS = {"Всё время": 0, "Предыдущие 3 месяца": 3, "Предыдущие 6 месяцев": 6,
           "Предыдущие 12 месяцев": 12, "Предыдущие 24 месяца": 24}
FIELD_LABELS = {"create_prov": "Дата проводки", "kontragent": "Контрагент",
                "istochnik": "Источник", "summa": "Сумма"}
SOURCE_LABELS = {"work_reestr_provodki": "Реестр проводок"}


@dataclass(frozen=True)
class Field:
    name: str
    kind: str
    references: tuple[ReferenceRule, ...] = ()

    @property
    def label(self):
        return FIELD_LABELS.get(self.name, self.name)

    @property
    def operators(self):
        operators = ["eq", "ne"]
        if self.kind == "text":
            operators.append("contains")
        if self.kind in {"number", "date", "timestamp"}:
            operators.extend(("gt", "ge", "lt", "le", "between"))
        return [*operators, "empty", "filled"]


@dataclass(frozen=True)
class Condition:
    field: str
    operator: str
    value: str = ""
    end: str = ""


@dataclass(frozen=True)
class Metric:
    operation: str
    field: str | None = None


@dataclass(frozen=True)
class Group:
    field: str
    grain: str | None = None
    reference: str | None = None


@dataclass(frozen=True)
class Query:
    statement: sql.Composable
    params: tuple
    group_labels: tuple
    metric_labels: tuple
    axis_kind: str | None = None


def _kind(data_type, udt):
    if data_type in {"smallint", "integer", "bigint", "numeric", "real", "double precision"}:
        return "number"
    if data_type.startswith("timestamp"):
        return "timestamp"
    if data_type in {"date", "boolean"}:
        return data_type
    if data_type in {"text", "character varying", "character"} or udt == "citext":
        return "text"
    if data_type == "uuid" or data_type == "USER-DEFINED":
        return "scalar"
    return None


def _allowed_tables(context):
    from app_db import (
        PAGE_SOURCE_TABLE_EDIT_FORM_TEMPLATE,
        PAGE_SOURCE_TABLE_EDIT_TEMPLATE,
        PAGE_SOURCE_TABLE_TEMPLATE,
        get_user_access,
        list_pages,
    )

    access = get_user_access(context.get("user_id"))
    if access["is_admin"]:
        return None
    chart_page_id = (context.get("page") or {}).get("id")
    if chart_page_id not in access["page_ids"]:
        return set()
    project = PROJECT_ROOT
    table_sources = {
        PAGE_SOURCE_TABLE_TEMPLATE, PAGE_SOURCE_TABLE_EDIT_TEMPLATE, PAGE_SOURCE_TABLE_EDIT_FORM_TEMPLATE,
    }
    allowed = set()
    for page in list_pages():
        if page["id"] not in access["page_ids"]:
            continue
        if page.get("page_source") in table_sources and page.get("collection_name"):
            allowed.add(f"work_{page['collection_name']}")
        if (project / (page.get("python_file") or "")).resolve() == project / "reestr_provodok.py":
            allowed.add("work_reestr_provodki")
    return allowed


class ChartData:
    def __init__(self, pool, context):
        self.pool = pool
        self.context = context

    @contextmanager
    def _connection(self):
        with self.pool.connection() as conn, conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SET LOCAL statement_timeout = '20s'")
            conn.execute("SET LOCAL lock_timeout = '3s'")
            yield conn

    def tables(self):
        allowed = _allowed_tables(self.context)
        with self._connection() as conn:
            rows = conn.execute("""
                SELECT table_name FROM information_schema.tables
                WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
                  AND left(table_name, 5) = 'work_'
                  AND has_table_privilege(format('%I.%I', table_schema, table_name), 'SELECT')
                ORDER BY table_name
            """).fetchall()
        return {f"{SOURCE_LABELS[name]}  ·  {name}" if name in SOURCE_LABELS else name: name
                for (name,) in rows if allowed is None or name in allowed}

    def fields(self, table):
        fields = self._fields(table, _allowed_tables(self.context))
        with self._connection() as conn:
            rules = reference_rules(conn, table)
        return {
            name: replace(field, references=tuple(rules[name])) if name in rules else field
            for name, field in fields.items()
        }

    def _fields(self, table, allowed):
        if not table.startswith("work_") or (allowed is not None and table not in allowed):
            raise ValueError("Таблица недоступна.")
        with self._connection() as conn:
            rows = conn.execute("""
                SELECT c.column_name, c.data_type, c.udt_name
                FROM information_schema.columns c
                JOIN information_schema.tables t USING (table_schema, table_name)
                WHERE c.table_schema = 'public' AND c.table_name = %s
                  AND t.table_type = 'BASE TABLE'
                  AND has_table_privilege(format('%%I.%%I', c.table_schema, c.table_name), 'SELECT')
                ORDER BY c.ordinal_position
            """, (table,)).fetchall()
        return {name: Field(name, kind) for name, data_type, udt in rows
                if (kind := _kind(data_type, udt)) is not None}

    def execute(self, table, conditions, metrics, groups, *, match_any, months, show_sql, period=None):
        allowed = _allowed_tables(self.context)
        fields = self._fields(table, allowed)
        query = build_query(table, fields, conditions, metrics, groups,
                            match_any=match_any, months=months, period=period)
        with self._connection() as conn, ClientCursor(conn) as cursor:
            preview = cursor.mogrify(query.statement, query.params) if show_sql and allowed is None else ""
            statement = query.statement + sql.SQL("\nLIMIT {} ").format(sql.Literal(RESULT_LIMIT + 1))
            # Обычный курсор отправляет значения отдельно от SQL.
            rows = conn.execute(statement, query.params).fetchall()
            labels = {}
            if groups and 0 < len(rows) <= RESULT_LIMIT:
                rules = reference_rules(conn, table)
                comparison = isinstance(period, YearComparisonPeriod)
                for index, group in enumerate(groups[1:] if comparison else groups, start=2 if comparison else 0):
                    if group.grain is not None:
                        continue
                    rule = selected_rule(rules.get(group.field, ()), group.reference)
                    if rule is not None:
                        labels[group] = reference_labels(conn, rule, {row[index] for row in rows})
        return query, preview, rows, labels


def _filter_value(field, raw):
    if field.kind == "text":
        return raw
    try:
        if field.kind == "number":
            number = Decimal(raw.strip().replace(",", "."))
            if not number.is_finite():
                raise ValueError
            return number
        if field.kind == "date":
            return date.fromisoformat(raw.strip())
        if field.kind == "timestamp":
            return datetime.fromisoformat(raw.strip())
        if field.kind == "boolean":
            return {"да": True, "нет": False}[raw]
        if raw.strip():
            return raw.strip()
    except (KeyError, ValueError, InvalidOperation):
        pass
    raise ValueError(f"Проверьте значение фильтра для поля «{field.label}».")


def _condition(item, field):
    col = sql.Identifier(item.field)
    if item.operator not in field.operators:
        raise ValueError(f"Недоступное условие для поля «{field.label}».")
    if item.operator in NO_VALUE:
        if field.kind == "text":
            template = "NULLIF({}, '') IS NULL" if item.operator == "empty" else "NULLIF({}, '') IS NOT NULL"
        else:
            template = "{} IS NULL" if item.operator == "empty" else "{} IS NOT NULL"
        return sql.SQL(template).format(col), ()
    value = _filter_value(field, item.value)
    if item.operator == "between":
        end = _filter_value(field, item.end)
        if isinstance(value, datetime) and (value.tzinfo is None) != (end.tzinfo is None):
            raise ValueError(f"Укажите часовой пояс в обеих границах поля «{field.label}» или опустите его в обеих.")
        if value > end:
            raise ValueError(f"Начало диапазона для поля «{field.label}» должно быть раньше конца.")
        return sql.SQL("{} BETWEEN %s AND %s").format(col), (value, end)
    if item.operator == "contains":
        pattern = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return sql.SQL("{} ILIKE %s").format(col), (f"%{pattern}%",)
    return sql.SQL("{} {} %s").format(col, sql.SQL(SYMBOLS[item.operator])), (value,)


def _group(item, field):
    expr = sql.Identifier(item.field)
    label = field.label
    if item.grain:
        expr, grain_label = time_group_expression(expr, item.grain, field.kind)
        label += f" · {grain_label}"
    return expr, label


def _metric(item, fields):
    if item.operation == "count":
        return sql.SQL("COUNT(*)"), AGGREGATES[item.operation]
    field = fields.get(item.field)
    if field is None or item.operation not in AGGREGATES:
        raise ValueError("Выберите поле для показателя.")
    col = sql.Identifier(field.name)
    if item.operation == "distinct":
        expr = sql.SQL("COUNT(DISTINCT {})").format(col)
    elif item.operation == "count_values":
        expr = sql.SQL("COUNT({})").format(col)
    else:
        if field.kind != "number":
            raise ValueError(f"Показатель «{AGGREGATES[item.operation]}» требует числовое поле.")
        expr = sql.SQL(item.operation.upper() + "({})").format(col)
    return expr, metric_label(item, fields)


def metric_label(item, fields):
    name = AGGREGATES[item.operation]
    field = fields.get(item.field)
    return f"{name} · {field.label}" if field and name != field.label else name


def build_query(table, fields, conditions, metrics, groups, *, match_any=False, months=0, period=None):
    if not table.startswith("work_") or not fields:
        raise ValueError("Выберите доступную таблицу с данными.")
    if not metrics:
        raise ValueError("Добавьте хотя бы один показатель в сводку.")
    if (len(set(metrics)) != len(metrics)
            or len({(group.field, group.grain) for group in groups}) != len(groups)):
        raise ValueError("Уберите повторяющиеся показатели или группировки.")
    if any(item.field not in fields for item in (*conditions, *groups)):
        raise ValueError("Одно из полей таблицы недоступно.")
    axis_kind = fields[groups[0].field].kind if groups else None

    names = [item.field for item in groups]
    if isinstance(period, YearComparisonPeriod):
        if axis_kind not in DATE_KINDS:
            raise ValueError("Для сравнения периодов выберите поле с датой по оси X.")
        axis = groups[0]
        group_parts = [*comparison_group_expressions(sql.Identifier(axis.field), axis.grain, axis_kind),
                       *(_group(item, fields[item.field]) for item in groups[1:])]
        names.insert(0, "comparison_year")
    else:
        group_parts = [_group(item, fields[item.field]) for item in groups]
    metric_parts = [_metric(item, fields) for item in metrics]
    selections = []
    aliases = set()
    names.extend(item.operation for item in metrics)
    for (expr, _), name in zip([*group_parts, *metric_parts], names):
        alias = name
        suffix = 2
        while alias in aliases:
            alias = f"{name}_{suffix}"
            suffix += 1
        aliases.add(alias)
        selections.append(sql.SQL("{} AS {}").format(expr, sql.Identifier(alias)))

    statement = sql.SQL("SELECT\n  {}\nFROM {}").format(
        sql.SQL(",\n  ").join(selections), sql.Identifier("public", table),
    )
    predicates = []
    params = []
    if conditions:
        fragments = []
        for item in conditions:
            fragment, values = _condition(item, fields[item.field])
            fragments.append(fragment)
            params.extend(values)
        joiner = sql.SQL("\n  OR " if match_any else "\n  AND ")
        predicates.append(sql.SQL("({})").format(joiner.join(fragments)))
    if period is not None:
        if axis_kind not in DATE_KINDS:
            raise ValueError("Для выбора периода нужна дата по оси X.")
        predicate, values = period.predicate(sql.Identifier(groups[0].field), axis_kind)
        if predicate is not None:
            predicates.append(predicate)
            params.extend(values)
    elif months:
        if months not in PERIODS.values() or axis_kind not in DATE_KINDS:
            raise ValueError("Для периода выберите дату первой группировкой.")
        col = sql.Identifier(groups[0].field)
        predicates.append(sql.SQL("{} >= DATE_TRUNC('month', CURRENT_DATE) - MAKE_INTERVAL(months => %s)"
                                  "\n  AND {} < DATE_TRUNC('month', CURRENT_DATE)").format(col, col))
        params.append(months)
    if predicates:
        statement += sql.SQL("\nWHERE {}").format(sql.SQL("\n  AND ").join(predicates))
    if group_parts:
        # Позиции исключают коллизии имён физических полей с псевдонимами.
        positions = [sql.Literal(position) for position in range(1, len(group_parts) + 1)]
        statement += sql.SQL("\nGROUP BY {}\nORDER BY {}").format(
            sql.SQL(", ").join(positions),
            sql.SQL(", ").join(sql.SQL("{} ASC NULLS LAST").format(pos) for pos in positions),
        )
    return Query(statement, tuple(params), tuple(label for _, label in group_parts),
                 tuple(label for _, label in metric_parts), axis_kind)
