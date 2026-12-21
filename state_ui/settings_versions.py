# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Снимки конфигурации приложения в PostgreSQL."""

from datetime import date, datetime, time, timedelta
import json
from uuid import uuid4
from zoneinfo import ZoneInfo

from bson import json_util
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app_db import (
    PAGE_SOURCE_CHARTS,
    _desired_references,
    _reference_sql_type,
    _sync_reference_schema,
    _work_table_name,
    get_postgres_pool,
    write_action_log,
)
from optional_modules import load_optional_submodule, optional_module_file
from settings.config import OPTIONAL_MODULES
from table_settings_pg import (
    ROOT_FIELDS,
    create_schema,
    list_documents,
    upsert_document,
)


MOSCOW = ZoneInfo("Europe/Moscow")
VERSION_TABLE = "ui_settings_versions"
SETTINGS_TABLES = (
    "ui_page_folders",
    "ui_groups",
    "ui_group_pages",
    "ui_table_settings",
    "ui_table_columns",
    "ui_table_filters",
    "ui_table_row_formatting",
    "ui_table_javascript",
)
PAGE_SOURCES = (
    "table_template",
    "table_edit_template",
    "table_edit_form_template",
    "report_template",
)


def ensure_chart_settings_schema(conn):
    return load_optional_submodule("charts", "chart_settings_pg").ensure_chart_settings_schema(conn)


def list_chart_configurations(conn):
    if OPTIONAL_MODULES.get("charts"):
        return load_optional_submodule("charts", "chart_settings_pg").list_chart_configurations(conn)
    if conn.execute("SELECT to_regclass('ui_chart_settings')").fetchone()[0] is None:
        return {}
    return dict(conn.execute("""SELECT page_id,
        COALESCE(to_jsonb(chart)->'configuration', to_jsonb(chart)->'config')
        FROM ui_chart_settings chart"""))


def validate_chart_configuration(config):
    if not OPTIONAL_MODULES.get("charts"):
        raise ValueError("Для импорта настроек графиков включите модуль графиков.")
    return load_optional_submodule("charts", "chart_settings_pg").validate_chart_configuration(config)


def write_chart_configuration(conn, page_id, config):
    return load_optional_submodule("charts", "chart_settings_pg").write_chart_configuration(conn, page_id, config)


def _rows(conn, query, params=()):
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(query, params).fetchall()


def _preserve_dates(value):
    if isinstance(value, datetime):
        return {"__settings_version_datetime__": value.isoformat()}
    if isinstance(value, date):
        return {"__settings_version_date__": value.isoformat()}
    if isinstance(value, dict):
        return {key: _preserve_dates(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_preserve_dates(item) for item in value]
    return value


def _restore_dates(value):
    if isinstance(value, dict):
        if set(value) == {"__settings_version_datetime__"}:
            return datetime.fromisoformat(value["__settings_version_datetime__"])
        if set(value) == {"__settings_version_date__"}:
            return date.fromisoformat(value["__settings_version_date__"])
        return {key: _restore_dates(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_restore_dates(item) for item in value]
    return value


def _json(value):
    return Jsonb(json.loads(json_util.dumps(_preserve_dates(value), ensure_ascii=False)))


def _decode(value):
    return _restore_dates(json_util.loads(json.dumps(value, ensure_ascii=False)))


def ensure_versions_schema(conn):
    create_schema(conn)
    if OPTIONAL_MODULES.get("charts"):
        ensure_chart_settings_schema(conn)
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {VERSION_TABLE} (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        actor_id text NOT NULL,
        description text NOT NULL DEFAULT '',
        source_version_id bigint,
        payload jsonb NOT NULL
    )""")
    conn.execute(f"""CREATE INDEX IF NOT EXISTS ui_settings_versions_created_idx
        ON {VERSION_TABLE} (created_at DESC, id DESC)""")


def _lock_settings(conn):
    conn.execute("SELECT pg_advisory_xact_lock(872130, 1)")
    names = sql.SQL(", ").join(sql.Identifier(name) for name in ("ui_menu", *SETTINGS_TABLES))
    conn.execute(sql.SQL("LOCK TABLE {} IN SHARE ROW EXCLUSIVE MODE").format(names))


def _page_bindings(conn):
    return [dict(row) for row in _rows(conn, """SELECT id, name, collection_name,
        page_source FROM ui_menu WHERE page_source = ANY(%s)
        ORDER BY id""", (list(PAGE_SOURCES),))]


def _physical_schema(conn):
    rows = _rows(conn, """SELECT table_name, column_name, data_type, udt_name
        FROM information_schema.columns
        WHERE table_schema='public'
          AND (table_name = ANY(%s)
               OR left(table_name, 5)='work_'
               OR left(table_name, 7)='report_')
        ORDER BY table_name, ordinal_position""", (["ui_menu", *SETTINGS_TABLES],))
    result = {}
    for row in rows:
        result.setdefault(row["table_name"], {})[row["column_name"]] = [
            row["data_type"], row["udt_name"]
        ]
    return result


def _snapshot(conn):
    return {
        "format": 2,
        "settings": {key: document for key, document in list_documents(conn)},
        "chart_settings": list_chart_configurations(conn),
        "menu": [dict(row) for row in _rows(conn, "SELECT * FROM ui_menu ORDER BY id")],
        "page_folders": [dict(row) for row in _rows(conn, """SELECT * FROM ui_page_folders
            ORDER BY page_id, position""")],
        "groups": [dict(row) for row in _rows(conn, "SELECT * FROM ui_groups ORDER BY id")],
        "group_pages": [dict(row) for row in _rows(conn, """SELECT * FROM ui_group_pages
            ORDER BY group_id, position, page_id""")],
        "page_bindings": _page_bindings(conn),
        "physical_schema": _physical_schema(conn),
    }


def _insert_snapshot(conn, actor_id, description, *, source_version_id=None):
    payload = _snapshot(conn)
    row = conn.execute(f"""INSERT INTO {VERSION_TABLE}
        (actor_id, description, source_version_id, payload)
        VALUES (%s, %s, %s, %s) RETURNING id""", (
        str(actor_id), str(description or "").strip(),
        int(source_version_id) if source_version_id is not None else None,
        _json(payload),
    )).fetchone()
    return row[0]


def begin_automatic_settings_version(conn, actor_id):
    """Подготавливает снимок и сохраняет исходное состояние при первом изменении."""
    ensure_versions_schema(conn)
    _lock_settings(conn)
    if conn.execute(f"SELECT 1 FROM {VERSION_TABLE} LIMIT 1").fetchone() is None:
        _insert_snapshot(conn, actor_id or "system", "Исходное состояние настроек")


def finish_automatic_settings_version(conn, actor_id, description):
    """Сохраняет результат изменения в той же транзакции."""
    return _insert_snapshot(conn, actor_id or "system", description)


def create_settings_version(actor_id, description=""):
    if not actor_id:
        raise ValueError("Не указан пользователь, сохраняющий версию.")
    description = str(description or "").strip() or "Ручное сохранение настроек, меню и формул"
    with get_postgres_pool().connection() as conn:
        ensure_versions_schema(conn)
        _lock_settings(conn)
        version_id = _insert_snapshot(conn, actor_id, description)
    write_action_log(actor_id, "create", "settings_version", version_id, description)
    return version_id


def list_settings_versions(day):
    if not isinstance(day, date):
        raise ValueError("Выберите день в календаре.")
    start = datetime.combine(day, time.min, MOSCOW)
    end = start + timedelta(days=1)
    with get_postgres_pool().connection() as conn:
        ensure_versions_schema(conn)
        return _rows(conn, f"""SELECT id, created_at, actor_id, description,
            source_version_id FROM {VERSION_TABLE}
            WHERE created_at >= %s AND created_at < %s
            ORDER BY created_at DESC, id DESC""", (start, end))


def get_settings_version_payload(version_id):
    with get_postgres_pool().connection() as conn:
        ensure_versions_schema(conn)
        row = conn.execute(f"""SELECT created_at, payload::text
            FROM {VERSION_TABLE} WHERE id=%s""", (int(version_id),)).fetchone()
    if row is None:
        raise ValueError(f"Версия №{version_id} не найдена.")
    return row


def _import_structure_errors(payload):
    if not isinstance(payload, dict):
        return ["Корень JSON должен быть объектом снимка настроек."]
    if payload.get("format") != 2:
        return ["Формат снимка не поддерживается: ожидается поле format со значением 2."]

    errors = []
    sections = {
        "settings": dict,
        "menu": list,
        "page_folders": list,
        "groups": list,
        "group_pages": list,
        "page_bindings": list,
        "physical_schema": dict,
    }
    for name, expected_type in sections.items():
        if name not in payload:
            errors.append(f"В снимке отсутствует раздел {name}.")
        elif not isinstance(payload[name], expected_type):
            errors.append(f"Раздел {name} имеет неверный тип данных.")
    if errors:
        return errors

    required_fields = {
        "menu": ("id", "type", "label"),
        "page_folders": ("page_id", "folder_id", "position"),
        "groups": ("id", "name", "is_admin"),
        "group_pages": ("group_id", "page_id", "position"),
        "page_bindings": ("id", "name", "collection_name", "page_source"),
    }
    for section, fields in required_fields.items():
        for index, row in enumerate(payload[section], start=1):
            if not isinstance(row, dict):
                errors.append(f"Раздел {section}, запись {index}: ожидается объект.")
                continue
            missing = set(fields) - set(row)
            if missing:
                errors.append(f"Раздел {section}, запись {index}: отсутствуют поля "
                              f"{', '.join(sorted(missing))}.")
                continue
            if section in ("menu", "groups", "page_bindings"):
                if not isinstance(row["id"], str) or not row["id"]:
                    errors.append(f"Раздел {section}, запись {index}: id должен быть текстом.")
            if section == "menu":
                if row["type"] not in ("page", "folder") or not isinstance(row["label"], str):
                    errors.append(f"Раздел menu, запись {index}: неверные type или label.")
                if row["type"] == "page" and not isinstance(row.get("python_file"), str):
                    errors.append(f"Раздел menu, запись {index}: нужен текстовый python_file.")
            elif section == "groups":
                if not isinstance(row["name"], str) or not isinstance(row["is_admin"], bool):
                    errors.append(f"Раздел groups, запись {index}: неверные name или is_admin.")
            elif section == "page_bindings":
                if (not isinstance(row["page_source"], str)
                        or row["collection_name"] is not None
                        and not isinstance(row["collection_name"], str)):
                    errors.append(f"Раздел page_bindings, запись {index}: "
                                  "неверные page_source или collection_name.")
            elif section in ("page_folders", "group_pages"):
                link_fields = ("page_id", "folder_id") if section == "page_folders" else (
                    "group_id", "page_id"
                )
                if (any(not isinstance(row[field], str) for field in link_fields)
                        or not isinstance(row["position"], int)
                        or isinstance(row["position"], bool)):
                    errors.append(f"Раздел {section}, запись {index}: неверные связи или position.")

    for key, document in payload["settings"].items():
        if not isinstance(key, str) or not isinstance(document, dict):
            errors.append("Раздел settings должен содержать объекты с текстовыми ключами.")
            continue
        unknown = set(document) - ROOT_FIELDS
        if unknown:
            errors.append(f"Настройки {key}: неизвестные поля {', '.join(sorted(unknown))}.")
        for section in ("columns", "filters", "row_formatting"):
            items = document.get(section, [])
            if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                errors.append(f"Настройки {key}: {section} должен быть списком объектов.")
                continue
            for index, item in enumerate(items, start=1):
                if section == "columns" and not isinstance(item.get("field"), str):
                    errors.append(f"Настройки {key}, columns, запись {index}: нужен field.")
                elif section == "filters" and (not isinstance(item.get("field"), str)
                        or not isinstance(item.get("type"), str)):
                    errors.append(f"Настройки {key}, filters, запись {index}: нужны field и type.")
                elif section == "row_formatting" and not isinstance(item.get("condition"), dict):
                    errors.append(f"Настройки {key}, row_formatting, запись {index}: "
                                  "condition должен быть объектом.")
        javascript = document.get("javascript")
        if javascript is not None:
            if not isinstance(javascript, dict):
                errors.append(f"Настройки {key}: javascript должен быть объектом.")
            elif (not isinstance(javascript.get("columns", {}), dict)
                  or not isinstance(javascript.get("cells", {}), dict)):
                errors.append(f"Настройки {key}: javascript.columns и cells должны быть объектами.")
            else:
                for field, code in javascript.get("columns", {}).items():
                    if not isinstance(field, str) or not isinstance(code, str):
                        errors.append(f"Настройки {key}: javascript.columns должен содержать код.")
                        break
                for row_key, fields in javascript.get("cells", {}).items():
                    if (not isinstance(row_key, str) or not isinstance(fields, dict)
                            or any(not isinstance(field, str) or not isinstance(code, str)
                                   for field, code in fields.items())):
                        errors.append(f"Настройки {key}: javascript.cells имеет неверный формат.")
                        break

    for table, columns in payload["physical_schema"].items():
        if not isinstance(table, str) or not isinstance(columns, dict):
            errors.append("Раздел physical_schema должен содержать таблицы с текстовыми именами.")
            continue
        for field, types in columns.items():
            if (not isinstance(field, str) or not isinstance(types, list)
                    or len(types) != 2 or any(not isinstance(item, str) for item in types)):
                errors.append(f"Структура таблицы {table}: неверное описание столбца {field}.")
    chart_settings = payload.get("chart_settings", {})
    if not isinstance(chart_settings, dict):
        errors.append("Раздел chart_settings должен быть объектом.")
    else:
        chart_pages = {
            row.get("id") for row in payload["menu"]
            if isinstance(row, dict) and row.get("type") == "page"
            and row.get("page_source") == PAGE_SOURCE_CHARTS
            and isinstance(row.get("id"), str)
        }
        for page_id, config in chart_settings.items():
            if page_id not in chart_pages:
                errors.append(f"Настройки графика {page_id}: страница шаблона отсутствует в меню.")
                continue
            try:
                validate_chart_configuration(config)
            except ValueError as error:
                errors.append(f"Настройки графика {page_id}: {error}")
    return errors


def _reject_non_json_constant(value):
    raise ValueError(f"JSON содержит недопустимое значение {value}.")


def import_settings_version(actor_id, content, filename):
    if not actor_id:
        raise ValueError("Не указан пользователь, загружающий версию.")
    if not isinstance(content, bytes) or not content:
        raise ValueError("Выберите непустой файл JSON.")
    filename = str(filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not filename.lower().endswith(".json"):
        raise ValueError("Выберите файл с расширением .json.")
    try:
        payload = json.loads(content.decode("utf-8-sig"), parse_constant=_reject_non_json_constant)
    except UnicodeDecodeError as error:
        raise ValueError("Файл JSON должен быть в кодировке UTF-8.") from error
    except json.JSONDecodeError as error:
        raise ValueError(f"Некорректный JSON: строка {error.lineno}, столбец {error.colno}: "
                         f"{error.msg}.") from error

    errors = _import_structure_errors(payload)
    if errors:
        return None, errors
    target = _decode(payload)
    with get_postgres_pool().connection() as conn:
        ensure_versions_schema(conn)
        _lock_settings(conn)
        current = _snapshot(conn)
        errors = _compatibility_errors(target, current)
        errors.extend(_target_page_errors(target))
        if not errors:
            errors.extend(_target_reference_errors(conn, target))
        if errors:
            return None, errors
        description = f"Импорт из файла «{filename}»"
        version_id = conn.execute(f"""INSERT INTO {VERSION_TABLE}
            (actor_id, description, payload) VALUES (%s, %s, %s)
            RETURNING id""", (str(actor_id), description, Jsonb(payload))).fetchone()[0]
    write_action_log(actor_id, "create", "settings_version", version_id, description)
    return version_id, []


def list_settings_version_days():
    with get_postgres_pool().connection() as conn:
        ensure_versions_schema(conn)
        rows = conn.execute(f"""SELECT DISTINCT
            (created_at AT TIME ZONE 'Europe/Moscow')::date AS day
            FROM {VERSION_TABLE}
            ORDER BY day DESC""").fetchall()
    return [row[0] for row in rows]


def latest_settings_version_day():
    with get_postgres_pool().connection() as conn:
        ensure_versions_schema(conn)
        row = conn.execute(f"SELECT max(created_at) FROM {VERSION_TABLE}").fetchone()
    return row[0].astimezone(MOSCOW).date() if row and row[0] else datetime.now(MOSCOW).date()


def _get_version(conn, version_id, *, lock=False):
    suffix = " FOR SHARE" if lock else ""
    row = _rows(conn, f"SELECT id, payload FROM {VERSION_TABLE} WHERE id=%s{suffix}",
                (int(version_id),))
    if not row:
        raise ValueError(f"Версия №{version_id} не найдена.")
    return _decode(row[0]["payload"])


def _compatibility_errors(snapshot, current):
    errors = []
    if snapshot.get("format") != 2:
        return ["Формат выбранной версии не поддерживается."]

    old_menu = {row["id"]: row for row in snapshot.get("menu", [])}
    new_menu = {row["id"]: row for row in current["menu"]}
    for item_id in sorted(old_menu.keys() & new_menu.keys()):
        old = old_menu[item_id]
        now = new_menu[item_id]
        if old["type"] != now["type"]:
            errors.append(f"Изменился тип пункта меню «{old['label']}».")

    old_groups = {row["id"]: row for row in snapshot.get("groups", [])}
    new_groups = {row["id"]: row for row in current["groups"]}
    for group_id in sorted(old_groups.keys() | new_groups.keys()):
        old = old_groups.get(group_id)
        now = new_groups.get(group_id)
        if old is None:
            errors.append(f"После снимка добавлена группа «{now['name']}».")
        elif now is None:
            errors.append(f"Группа «{old['name']}» из снимка больше не существует.")
    if not old_groups.get("administrator", {}).get("is_admin"):
        errors.append("В снимке отсутствует системная группа администратора.")

    old_schema = snapshot.get("physical_schema", {})
    now_schema = current["physical_schema"]
    for table in sorted(old_schema.keys() | now_schema.keys()):
        old_columns = old_schema.get(table)
        new_columns = now_schema.get(table)
        if old_columns is None:
            if not table.startswith(("work_", "report_")):
                errors.append(f"После снимка создана таблица PostgreSQL {table}.")
        elif new_columns is None:
            errors.append(f"Таблица PostgreSQL {table} из снимка отсутствует.")
        else:
            for field in sorted(old_columns.keys() | new_columns.keys()):
                if field not in old_columns:
                    errors.append(f"После снимка добавлен столбец {table}.{field}.")
                elif field not in new_columns:
                    errors.append(f"Отсутствует столбец {table}.{field} из снимка.")
                elif old_columns[field] != new_columns[field]:
                    errors.append(f"Изменился тип столбца {table}.{field}: "
                                  f"был {old_columns[field][0]}, сейчас {new_columns[field][0]}.")
    return errors


def _target_reference_errors(conn, target):
    settings = target.get("settings", {})
    collections = {row["collection_name"] for row in target.get("page_bindings", [])
                   if row["page_source"] != "report_template" and row["collection_name"]}
    errors = []
    for collection_name in sorted(collections):
        rows = [(key, document) for key, document in settings.items()
                if document.get("collection") == collection_name]
        try:
            desired = _desired_references(conn, collection_name, rows)
            for spec in desired.values():
                _reference_sql_type(conn, _work_table_name(collection_name), spec)
        except (ValueError, KeyError) as error:
            errors.append(f"Связи таблицы {collection_name}: {error}")
    return errors


def _target_page_errors(target):
    from app_common import resolve_python_page_path
    from reports.registry import REPORT_CALCULATORS

    errors = []
    for page in target.get("menu", []):
        if page["type"] != "page":
            continue
        try:
            python_file = (optional_module_file("charts")
                           if page.get("page_source") == PAGE_SOURCE_CHARTS else page.get("python_file"))
            resolve_python_page_path(python_file)
        except (ValueError, FileNotFoundError) as error:
            errors.append(f"Страница «{page['label']}»: {error}")
        if (page.get("page_source") == "report_template"
                and page.get("report_code") not in REPORT_CALCULATORS):
            errors.append(f"Страница «{page['label']}»: код расчёта отчёта "
                          f"{page.get('report_code')!r} недоступен.")
    return errors


def _restore_entity_rows(conn, table, rows, *, unique_field=None, replace=False):
    existing_ids = {row[0] for row in conn.execute(sql.SQL("SELECT id FROM {}").format(
        sql.Identifier(table))).fetchall()}
    if unique_field:
        existing_values = conn.execute(sql.SQL("SELECT id FROM {} WHERE {} IS NOT NULL").format(
            sql.Identifier(table), sql.Identifier(unique_field))).fetchall()
        for (item_id,) in existing_values:
            conn.execute(sql.SQL("UPDATE {} SET {}=%s WHERE id=%s").format(
                sql.Identifier(table), sql.Identifier(unique_field)),
                ("__settings_restore_" + uuid4().hex, item_id))
    if replace:
        extra_ids = sorted(existing_ids - {row["id"] for row in rows})
        if extra_ids:
            conn.execute(sql.SQL("DELETE FROM {} WHERE id = ANY(%s)").format(
                sql.Identifier(table)), (extra_ids,))
    for row in rows:
        if row["id"] in existing_ids:
            fields = [field for field in row if field != "id"]
            assignments = sql.SQL(", ").join(
                sql.SQL("{}=%s").format(sql.Identifier(field)) for field in fields)
            conn.execute(sql.SQL("UPDATE {} SET {} WHERE id=%s").format(
                sql.Identifier(table), assignments),
                (*[row[field] for field in fields], row["id"]))
        else:
            fields = list(row)
            conn.execute(sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                sql.Identifier(table),
                sql.SQL(", ").join(sql.Identifier(field) for field in fields),
                sql.SQL(", ").join(sql.Placeholder() for _ in fields)),
                [row[field] for field in fields])


def _replace_links(conn, table, rows):
    conn.execute(sql.SQL("DELETE FROM {}").format(sql.Identifier(table)))
    for row in rows:
        fields = list(row)
        conn.execute(sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
            sql.Identifier(table),
            sql.SQL(", ").join(sql.Identifier(field) for field in fields),
            sql.SQL(", ").join(sql.Placeholder() for _ in fields)),
            [row[field] for field in fields])


def check_settings_version(version_id):
    with get_postgres_pool().connection() as conn:
        ensure_versions_schema(conn)
        target = _get_version(conn, version_id)
        current = _snapshot(conn)
        errors = _compatibility_errors(target, current)
        errors.extend(_target_page_errors(target))
        if not errors:
            errors.extend(_target_reference_errors(conn, target))
        return errors


def restore_settings_version(version_id, actor_id):
    if not actor_id:
        raise ValueError("Не указан пользователь, восстанавливающий версию.")
    with get_postgres_pool().connection() as conn:
        ensure_versions_schema(conn)
        _lock_settings(conn)
        target = _get_version(conn, version_id, lock=True)
        current = _snapshot(conn)
        errors = _compatibility_errors(target, current)
        errors.extend(_target_page_errors(target))
        if not errors:
            errors = _target_reference_errors(conn, target)
        if errors:
            return errors

        _insert_snapshot(conn, actor_id, f"Восстановление состояния настроек из версии №{version_id}",
                         source_version_id=version_id)
        _restore_entity_rows(conn, "ui_menu", target["menu"],
                             unique_field="name", replace=True)
        _restore_entity_rows(conn, "ui_groups", target["groups"], unique_field="code")
        _replace_links(conn, "ui_page_folders", target["page_folders"])
        _replace_links(conn, "ui_group_pages", target["group_pages"])
        wanted = target["settings"]
        for key in sorted(set(current["settings"]) - set(wanted)):
            conn.execute("DELETE FROM ui_table_settings WHERE settings_key=%s", (key,))
        for key, document in wanted.items():
            upsert_document(conn, key, document)
        chart_settings = target.get("chart_settings", {})
        for page_id in sorted(set(current["chart_settings"]) - set(chart_settings)):
            conn.execute("DELETE FROM ui_chart_settings WHERE page_id=%s", (page_id,))
        for page_id, config in chart_settings.items():
            write_chart_configuration(conn, page_id, config)
        collections = {row["collection_name"] for row in [
            *current["page_bindings"], *target["page_bindings"]]
                       if row["page_source"] != "report_template" and row["collection_name"]}
        for collection_name in sorted(collections):
            _sync_reference_schema(conn, collection_name)

    write_action_log(actor_id, "restore", "settings_version", version_id)
    return []
