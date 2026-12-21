# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Virtual action columns used only by report tables."""

from datetime import date, datetime
import json
import math
from urllib.parse import urlencode

import panel as pn
import pandas as pd
from bson import json_util

from app_common import LOAD_MODE_FILTERED, normalize_table_settings
from app_db import (
    PAGE_SOURCE_CUSTOM, PAGE_SOURCE_TABLE_EDIT_FORM_TEMPLATE,
    PAGE_SOURCE_TABLE_EDIT_TEMPLATE, PAGE_SOURCE_TABLE_TEMPLATE,
)
from filter_url import FILTER_QUERY_KEY, FILTER_URL_VERSION


ACTION_KINDS = {"json", "table"}
ACTION_TYPE_BY_KIND = {"json": "bt_json", "table": "bt_tables"}
ACTION_KIND_BY_TYPE = {value: key for key, value in ACTION_TYPE_BY_KIND.items()}
CONDITION_OPERATORS = {"$eq", "$ne", "$in", "$nin", "$exists"}
TABLE_PAGE_SOURCES = {
    PAGE_SOURCE_TABLE_TEMPLATE, PAGE_SOURCE_TABLE_EDIT_TEMPLATE,
    PAGE_SOURCE_TABLE_EDIT_FORM_TEMPLATE,
}
ACTION_SCHEMA = {
    "type": "object",
    "required": ["source_field"],
    "description": "Действие кнопки в строке отчёта; поле кнопки не записывается в MongoDB",
    "properties": {
        "kind": {"type": "string", "enum": ["json", "table"],
                 "description": "Определяется типом столбца: bt_json или bt_tables"},
        "source_field": {"type": "string", "minLength": 1},
        "target_page": {"type": "string", "description": "Имя страницы для kind=table"},
        "condition": {
            "type": "object",
            "description": (
                "Кнопка активна, когда выполнены все условия по полям строки. "
                "Значение поля означает равенство; доступны $eq, $ne, $in, $nin, $exists. "
                'Например: {"tip":"2","summa_bank":{"$ne":0},'
                '"vhodyashchie_id":{"$exists":true,"$nin":[null,"",[]]}}'
            ),
        },
    },
}


def action_columns(settings):
    return [item for item in settings if isinstance(item.get("action"), dict)]


def _json_condition_value(value):
    if value is None or isinstance(value, (str, bool, int)):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, list):
        return all(_json_condition_value(item) for item in value)
    if isinstance(value, dict):
        return all(isinstance(key, str) and _json_condition_value(item)
                   for key, item in value.items())
    return False


def normalize_action_condition(condition, schema_columns):
    """Validate the supported, JSON-safe subset of MongoDB field predicates."""
    if not isinstance(condition, dict):
        raise ValueError("action.condition должен быть объектом с именами столбцов")
    result = {}
    for field, predicate in condition.items():
        if field not in schema_columns:
            raise ValueError(f"Неизвестный столбец в action.condition: {field}")
        if isinstance(predicate, dict):
            if not predicate or any(op not in CONDITION_OPERATORS for op in predicate):
                raise ValueError(f"Некорректный оператор условия для столбца {field}")
            for op, operand in predicate.items():
                if op == "$exists" and not isinstance(operand, bool):
                    raise ValueError(f"Для {field}.$exists требуется true или false")
                if op in {"$in", "$nin"} and not isinstance(operand, list):
                    raise ValueError(f"Для {field}.{op} требуется список")
                if not _json_condition_value(operand):
                    raise ValueError(f"Некорректное значение условия для столбца {field}")
        elif not _json_condition_value(predicate):
            raise ValueError(f"Некорректное значение условия для столбца {field}")
        result[field] = predicate
    return result


def _missing(value):
    if value is None:
        return True
    try:
        missing = pd.isna(value)
        return bool(missing) if getattr(missing, "ndim", 0) == 0 else False
    except (TypeError, ValueError):
        return False


def _same(actual, expected):
    if _missing(actual):
        return expected is None
    if isinstance(actual, bool) != isinstance(expected, bool):
        return False
    if isinstance(actual, (list, tuple)):
        if isinstance(expected, list):
            return len(actual) == len(expected) and all(
                _same(left, right) for left, right in zip(actual, expected)
            )
        return any(_same(item, expected) for item in actual)
    if isinstance(expected, (dict, list)):
        if isinstance(expected, dict) and isinstance(actual, dict):
            return actual.keys() == expected.keys() and all(
                _same(actual[key], value) for key, value in expected.items()
            )
        return False
    return bool(actual == expected)


def action_condition_matches(row, condition):
    """Evaluate a button condition against one report row."""
    for field, predicate in (condition or {}).items():
        value = row.get(field)
        exists = field in row and not _missing(value)
        operators = predicate if isinstance(predicate, dict) else {"$eq": predicate}
        for op, operand in operators.items():
            if op == "$exists":
                matched = exists == operand
            elif op == "$eq":
                matched = (exists and _same(value, operand)) if operand is not None else not exists
            elif op == "$ne":
                matched = (exists and not _same(value, operand)) if operand is None else (
                    not exists or not _same(value, operand)
                )
            elif op == "$in":
                matched = exists and any(_same(value, item) for item in operand)
            else:  # $nin
                matched = not exists or not any(_same(value, item) for item in operand)
            if not matched:
                return False
    return True


def resolve_target_table(page):
    """Return the table settings used by a supported menu page."""
    if not isinstance(page, dict):
        return None
    page_name = str(page.get("name") or "").strip()
    if not page_name:
        return None
    page_source = page.get("page_source") or PAGE_SOURCE_CUSTOM
    if page_source in TABLE_PAGE_SOURCES:
        collection = str(page.get("collection_name") or "").strip()
        if not collection:
            return None
        return {
            "collection_name": collection,
            "settings_id": f"{page_name}:{collection}",
            "default_load_mode": LOAD_MODE_FILTERED,
            "kind": "template",
        }
    if page_source != PAGE_SOURCE_CUSTOM:
        return None
    filename = str(page.get("python_file") or "").replace("\\", "/").rsplit("/", 1)[-1].lower()
    custom = {
        "reestr_provodok.py": ("reestr_provodki", "reestr_all", "filtered", "registry"),
        "reestr_provodok_kassa.py": ("reestr_provodki", "kassa", "filtered", "kassa"),
    }.get(filename)
    if custom is None:
        return None
    collection, settings_page, load_mode, kind = custom
    return {
        "collection_name": collection,
        "settings_id": f"{settings_page}:{collection}",
        "default_load_mode": load_mode,
        "kind": kind,
    }


def normalize_report_columns(settings, schema_columns, column_types, strict=False):
    """Normalize regular settings and preserve validated virtual actions."""
    if not isinstance(settings, list):
        raise ValueError("Настройки columns должны быть списком")
    physical = set(schema_columns)
    actions = {}
    for item in settings:
        if not isinstance(item, dict):
            continue
        if "action" not in item:
            if strict and isinstance(item.get("type"), str) and item["type"] in ACTION_KIND_BY_TYPE:
                raise ValueError("Для типа кнопки укажите action.source_field")
            continue
        field = str(item.get("field") or "").strip()
        action = item.get("action")
        column_type = item.get("type")
        if isinstance(column_type, str) and column_type in ACTION_KIND_BY_TYPE:
            kind = ACTION_KIND_BY_TYPE[column_type]
        elif isinstance(action, dict) and column_type in (None, "строка"):
            kind = action.get("kind")
        else:
            kind = None
        source = str(action.get("source_field") or "").strip() if isinstance(action, dict) else ""
        target = str(action.get("target_page") or "").strip() if isinstance(action, dict) else ""
        condition = None
        if isinstance(action, dict) and "condition" in action:
            try:
                condition = normalize_action_condition(action["condition"], physical)
            except ValueError:
                if strict:
                    raise
                continue
        valid = (
            field and field not in physical and field not in actions
            and kind in ACTION_KINDS and source in physical
            and (kind != "table" or target)
        )
        if not valid:
            if strict:
                raise ValueError(f"Некорректная настройка кнопки «{field or 'без имени'}»")
            continue
        actions[field] = {"kind": kind, "source_field": source}
        if kind == "table":
            actions[field]["target_page"] = target
        if condition is not None:
            actions[field]["condition"] = condition

    augmented = [*schema_columns, *actions]
    valid_settings = []
    for item in settings:
        if isinstance(item, dict) and "action" in item:
            if str(item.get("field") or "").strip() in actions:
                valid_settings.append({**item, "type": "строка"})
        else:
            valid_settings.append(item)
    normalized = normalize_table_settings(
        valid_settings, augmented, column_types, strict=strict,
    )
    for item in normalized:
        if item["field"] in actions:
            item["action"] = actions[item["field"]]
            item["type"] = ACTION_TYPE_BY_KIND[actions[item["field"]]["kind"]]
            item["editable"] = False
            item["filter"] = False
            item["sort"] = "нет"
    return normalized


def with_action_columns(frame, settings):
    """Supply display values without adding fields to MongoDB documents."""
    fields = [item["field"] for item in action_columns(settings)]
    if not fields:
        return frame
    result = frame.copy()
    for field in fields:
        result[field] = "Открыть"
    return result


def action_button_formatter(action):
    icon = "{ }" if action["kind"] == "json" else "▦"
    title = "Показать JSON" if action["kind"] == "json" else "Открыть таблицу"
    config = {
        "icon": icon, "title": title, "source": action["source_field"],
        "condition": action.get("condition", {}),
    }
    return pn.io.JSCode("""
    function(cell) {
        const data = cell.getRow().getData();
        const config = __ACTION__;
        const condition = config.condition;
        const missing = value => value === null || value === undefined ||
            (typeof value === 'number' && Number.isNaN(value));
        const same = (actual, expected) => {
            if (missing(actual)) return expected === null;
            if ((typeof actual === 'boolean') !== (typeof expected === 'boolean')) return false;
            if (Array.isArray(actual)) {
                if (Array.isArray(expected)) return actual.length === expected.length &&
                    actual.every((item, index) => same(item, expected[index]));
                return actual.some(item => same(item, expected));
            }
            if (expected && typeof expected === 'object' && !Array.isArray(expected)) {
                if (!actual || typeof actual !== 'object' || Array.isArray(actual)) return false;
                const keys = Object.keys(expected);
                return Object.keys(actual).length === keys.length &&
                    keys.every(key => Object.prototype.hasOwnProperty.call(actual, key) &&
                        same(actual[key], expected[key]));
            }
            return actual === expected;
        };
        const matches = Object.entries(condition).every(([field, predicate]) => {
            const value = data[field];
            const exists = Object.prototype.hasOwnProperty.call(data, field) && !missing(value);
            const operators = predicate && typeof predicate === 'object' &&
                !Array.isArray(predicate) ? predicate : {'$eq': predicate};
            return Object.entries(operators).every(([op, operand]) => {
                if (op === '$exists') return exists === operand;
                if (op === '$eq') return operand === null ? !exists : exists && same(value, operand);
                if (op === '$ne') return operand === null ? exists && !same(value, operand) :
                    !exists || !same(value, operand);
                if (op === '$in') return exists && operand.some(item => same(value, item));
                if (op === '$nin') return !exists || !operand.some(item => same(value, item));
                return false;
            });
        });
        const source = data[config.source];
        const enabled = matches && !missing(source) &&
            !(typeof source === 'string' && !source.trim());
        const button = document.createElement('button');
        button.type = 'button';
        button.textContent = config.icon;
        button.title = config.title;
        button.setAttribute('aria-label', config.title);
        button.disabled = !enabled;
        button.style.cursor = enabled ? 'pointer' : 'not-allowed';
        button.style.opacity = enabled ? '1' : '0.4';
        return button;
    }
    """.replace("__ACTION__", json.dumps(config, ensure_ascii=False)))


def configure_action_buttons(configuration, settings):
    for item in action_columns(settings):
        field = item["field"]
        configuration["formatters"][field] = action_button_formatter(item["action"])
        configuration["header_filters"].pop(field, None)
        configuration["prefilters"].pop(field, None)
    return configuration


def parse_row_filters(value, definitions=None):
    """Accept URL filter states or a field-to-value mapping from the row."""
    def date_text(item):
        if isinstance(item, datetime):
            return item.date().isoformat()
        if isinstance(item, date):
            return item.isoformat()
        return item

    if isinstance(value, str):
        try:
            value = json_util.loads(value)
        except (TypeError, ValueError) as error:
            raise ValueError("В столбце фильтров некорректный JSON") from error
    if isinstance(value, dict):
        if "values" in value or "filters" in value:
            value = value.get("values", value.get("filters"))
        elif definitions is not None:
            types = {item["field"]: item["type"] for item in definitions}
            converted = []
            for field, item_value in value.items():
                if field not in types:
                    raise ValueError(f"Фильтр «{field}» не настроен на выбранной странице")
                item = {"field": field, "type": types[field]}
                if types[field] == "date_range" and isinstance(item_value, dict):
                    item["start"] = date_text(item_value.get("start", item_value.get("start_period")))
                    item["end"] = date_text(item_value.get("end", item_value.get("end_period")))
                else:
                    item["value"] = date_text(item_value)
                converted.append(item)
            value = converted
    if not isinstance(value, list) or not value:
        raise ValueError("Столбец фильтров должен содержать непустой список фильтров")
    if any(not isinstance(item, dict) or not isinstance(item.get("field"), str)
           or not isinstance(item.get("type"), str) for item in value):
        raise ValueError("Каждый фильтр должен содержать field и type")
    normalized = []
    for item in value:
        item = dict(item)
        if item["type"] == "date_range":
            for key in ("start", "end"):
                item[key] = date_text(item.get(key))
        elif item["type"] == "period":
            item["value"] = date_text(item.get("value"))
        normalized.append(item)
    return normalized


def validate_applied_filters(requested, applied):
    """Reject values that the target page could not restore."""
    actual_by_field = {item["field"]: item for item in applied}

    def same(left, right):
        if isinstance(left, list) or isinstance(right, list):
            return (isinstance(left, list) and isinstance(right, list)
                    and len(left) == len(right)
                    and all(same(a, b) for a, b in zip(left, right)))
        if left is None or right is None:
            return left is right
        left = left.isoformat() if hasattr(left, "isoformat") else left
        right = right.isoformat() if hasattr(right, "isoformat") else right
        return str(left) == str(right)

    for item in requested:
        actual = actual_by_field.get(item["field"])
        if not actual or actual["type"] != item["type"]:
            raise ValueError(f"Фильтр «{item['field']}» отсутствует на выбранной странице")
        names = ("start", "end") if item["type"] == "date_range" else ("value",)
        if any(not same(item.get(name), actual.get(name)) for name in names):
            raise ValueError(f"Не удалось применить фильтр «{item['field']}»")


def target_page_url(page_name, filter_state):
    payload = json_util.dumps(
        {"version": FILTER_URL_VERSION, "page": page_name, "values": filter_state},
        ensure_ascii=False, separators=(",", ":"),
    )
    return "?" + urlencode({"page": page_name, FILTER_QUERY_KEY: payload})
