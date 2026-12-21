# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Data access for PostgreSQL UI records, remaining MongoDB data and Redis."""

from datetime import datetime, timezone
import hashlib
import json
import logging
import platform
import re
from functools import lru_cache
from urllib.parse import quote

import redis
from bson import json_util
from bson.objectid import ObjectId
from pymongo import MongoClient
from psycopg import sql
from psycopg.types.json import Jsonb
from psycopg import errors as pg_errors
from psycopg.rows import dict_row
from redis.exceptions import RedisError

from password_utils import hash_password
from settings.config import OPTIONAL_MODULES
from settings.config import REDIS_IP_WIN, REDIS_PORT_WIN
from settings.config import REDIS_IP_LIN, REDIS_PORT_LIN
from settings.config import REDIS_PASS, REDIS_CASH_TTL_FILTR

from settings.config import MONGO_IP_WIN, MONGO_PORT_WIN
from settings.config import MONGO_IP_LIN, MONGO_PORT_LIN
from settings.config import DATABASE_NAME
from settings.config import SETTINGS_COLLECTION_NAME

from settings.config import POSTGRES_IP_WIN, POSTGRES_PORT_WIN
from settings.config import POSTGRES_IP_LIN, POSTGRES_PORT_LIN
from settings.config import POSTGRES_USER, POSTGRES_PASSWORD, POSTGRES_DB
from table_settings_pg import create_schema as create_table_settings_schema
from table_settings_pg import read_document as read_table_settings_document
from table_settings_pg import list_documents as list_table_settings_documents
from table_settings_pg import upsert_document as upsert_table_settings_document


plat = platform.system()

EDIT_ACTIONS = ("create", "update", "delete")
PAGE_NAME_PATTERN = re.compile(r"^[a-z0-9]+(?:_[a-z0-9]+)*$")
FILTER_STATE_KEY_PREFIX = "tables_ui:filters"
PAGE_SOURCE_TABLE_TEMPLATE = "table_template"
PAGE_SOURCE_TABLE_EDIT_TEMPLATE = "table_edit_template"
PAGE_SOURCE_TABLE_EDIT_FORM_TEMPLATE = "table_edit_form_template"
PAGE_SOURCE_REPORT_TEMPLATE = "report_template"
PAGE_SOURCE_CHARTS = "charts"
PAGE_SOURCE_CUSTOM = "custom"
TABLE_READING_TEMPLATE_FILE = "table_reading_template.py"
TABLE_EDIT_TEMPLATE_FILE = "table_edit_template.py"
TABLE_EDIT_FORM_TEMPLATE_FILE = "table_edit_form_template.py"
REPORT_TEMPLATE_FILE = "report_template.py"
UI_LOG_TABLE = "ui_log_info"


def get_mongo_client():
    """Возвращает общий MongoClient для настроек текущей платформы."""
    if not hasattr(get_mongo_client, "_client"):
        if plat == "Windows":
            mongo_host, mongo_port = MONGO_IP_WIN, MONGO_PORT_WIN
        elif plat == "Linux":
            mongo_host, mongo_port = MONGO_IP_LIN, MONGO_PORT_LIN
        else:
            raise RuntimeError(f"Неподдерживаемая платформа для MongoDB: {plat}")

        get_mongo_client._client = MongoClient(
            host=mongo_host,
            port=int(mongo_port),
            serverSelectionTimeoutMS=5000,
            connectTimeoutMS=5000,
        )
    return get_mongo_client._client


def get_database():
    return get_mongo_client()[DATABASE_NAME]


def get_collection(collection_name):
    """Общий способ получить любую коллекцию базы Tables_UI."""
    return get_database()[collection_name]


def postgres_connection_settings():
    if plat == "Windows":
        host, port = POSTGRES_IP_WIN, POSTGRES_PORT_WIN
    elif plat == "Linux":
        host, port = POSTGRES_IP_LIN, POSTGRES_PORT_LIN
    else:
        raise RuntimeError(f"Неподдерживаемая платформа для PostgreSQL: {plat}")

    return {
        "host": host,
        "port": int(port),
        "user": POSTGRES_USER,
        "password": POSTGRES_PASSWORD,
        "dbname": POSTGRES_DB,
        "connect_timeout": 5,
        "options": "-c search_path=public",
    }


@lru_cache(maxsize=1)
def get_postgres_pool():
    """Общий пул соединений для интерфейса и журнала."""
    from psycopg_pool import ConnectionPool

    return ConnectionPool(
        kwargs=postgres_connection_settings(),
        min_size=1,
        max_size=5,
        timeout=5,
        open=True,
    )


def write_action_log(actor_id, action, object_type, object_id="", object_name="", collection_name="", details=""):
    """Записывает успешное действие пользователя в журнал интерфейса."""
    if not actor_id:
        return
    try:
        with get_postgres_pool().connection() as connection:
            connection.execute(sql.SQL("""
                INSERT INTO {}
                    (_id, occurred_at, user_id, action, object_type, object_id,
                     object_name, collection_name, details)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """).format(sql.Identifier(UI_LOG_TABLE)), (
                new_id(), datetime.now(), str(actor_id), str(action),
                str(object_type), str(object_id), str(object_name),
                str(collection_name), str(details),
            ))
    except Exception:
        logging.getLogger(__name__).exception("Не удалось записать действие в журнал")


def get_table_collections(data_collection_name):
    """Возвращает БД, коллекцию таблицы и коллекцию её UI-настроек."""
    database = get_database()
    database.command("ping")
    return (
        database,
        database[str(data_collection_name)],
        database[str(SETTINGS_COLLECTION_NAME)],
    )


_TABLE_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_COLUMN_TYPES = {
    "строка": "text", "_sid": "text", "число": "numeric",
    "дата": "timestamp without time zone", "boolean": "boolean",
    "JSON / Данные": "jsonb",
}


def _work_table_name(collection_name):
    name = str(collection_name or "").strip()
    if not _TABLE_NAME_RE.fullmatch(name):
        raise ValueError(f"Недопустимое имя таблицы: {name}")
    return "work_" + name


def ensure_table_settings_schema():
    with get_postgres_pool().connection() as conn:
        prepare_table_settings_schema(conn)


def prepare_table_settings_schema(conn):
    create_table_settings_schema(conn)
    conn.execute("""CREATE TABLE IF NOT EXISTS ui_work_references (
        work_table text NOT NULL,
        field text NOT NULL,
        source_table text NOT NULL,
        source_key text NOT NULL,
        source_label text NOT NULL,
        link_table text NOT NULL UNIQUE,
        source_order integer NOT NULL DEFAULT 0,
        source_filter jsonb NOT NULL DEFAULT '{}'::jsonb,
        kind text NOT NULL CHECK (kind IN ('список', 'мультисписок')),
        PRIMARY KEY (work_table, field, source_table))""")
    conn.execute("""ALTER TABLE ui_work_references
        ADD COLUMN IF NOT EXISTS source_order integer NOT NULL DEFAULT 0""")
    conn.execute("""ALTER TABLE ui_work_references
        ADD COLUMN IF NOT EXISTS source_filter jsonb NOT NULL DEFAULT '{}'::jsonb""")
    legacy = conn.execute("""SELECT DISTINCT work_table FROM ui_work_references r
        WHERE NOT EXISTS (SELECT 1 FROM information_schema.columns c
            WHERE c.table_schema='public' AND c.table_name=r.link_table
              AND c.column_name='source_row_id')""").fetchall()
    for (work_table,) in legacy:
        if not work_table.startswith("work_"):
            raise ValueError(f"Недопустимая рабочая таблица связи: {work_table}")
        _sync_reference_schema(conn, work_table.removeprefix("work_"))
    for source_table, source_key in conn.execute("""SELECT DISTINCT source_table,
        source_key FROM ui_work_references""").fetchall():
        old_index = _reference_link_name(source_table, source_key, "unique")
        conn.execute(sql.SQL("DROP INDEX IF EXISTS {}").format(sql.Identifier(old_index)))


def ensure_work_table(collection_name):
    """Create the physical table of a newly configured template page."""
    with get_postgres_pool().connection() as conn:
        create_work_table(conn, collection_name)


def create_work_table(conn, collection_name):
    table_name = _work_table_name(collection_name)
    conn.execute(sql.SQL("""CREATE TABLE IF NOT EXISTS {} (
        _id text PRIMARY KEY,
        create_at_ui timestamp without time zone,
        update_at_ui timestamp without time zone,
        modified_by_ui text)""").format(sql.Identifier(table_name)))
    return table_name


def _table_columns(conn, table_name):
    rows = conn.execute("""SELECT column_name, data_type, udt_name
        FROM information_schema.columns WHERE table_schema='public' AND table_name=%s
        ORDER BY ordinal_position""", (table_name,)).fetchall()
    if not rows:
        raise ValueError(f"Таблица PostgreSQL {table_name} не найдена")
    return {name: (data_type, udt_name) for name, data_type, udt_name in rows}


def _reference_table_name(name):
    return "ui_users" if name == "ui_users" else _work_table_name(name)


def _reference_link_name(work_table, field, source_table):
    digest = hashlib.sha256(f"{work_table}:{field}:{source_table}".encode()).hexdigest()[:24]
    return f"ui_work_ref_{digest}"


def _reference_specs(conn, work_table):
    return _pg_rows(conn, """SELECT field, source_table, source_key, source_label,
        link_table, source_order, source_filter, kind FROM ui_work_references
        WHERE work_table=%s ORDER BY field, source_order, source_table""", (work_table,))


def _direct_reference_specs(conn, settings_key, columns):
    """Read scalar lookup columns for a read-only table from its UI settings."""
    from app_common import reference_formats_as_list

    document = read_table_settings_document(conn, settings_key)
    if document is None:
        return []
    specs = []
    for setting in document.get("columns", []):
        if setting.get("type") != "список":
            continue
        field = str(setting.get("field") or "")
        if field not in columns:
            continue
        for source_order, reference in enumerate(reference_formats_as_list(setting.get("type_format"))):
            source_table = _reference_table_name(str(reference.get("table") or ""))
            source_key = str(reference.get("_sid") or "")
            source_label = str(reference.get("name") or "")
            source_columns = _table_columns(conn, source_table)
            if source_key not in source_columns or source_label not in source_columns:
                raise ValueError(f"В справочнике {source_table} нет поля {source_key} или {source_label}")
            if columns[field][0] != source_columns[source_key][0]:
                raise ValueError(f"Тип столбца {field} не соответствует ключу справочника {source_table}")
            specs.append({"field": field, "source_table": source_table,
                          "source_key": source_key, "source_label": source_label,
                          "source_order": source_order,
                          "source_filter": reference.get("filtr") or {}})
    return specs


def _desired_references(conn, collection_name, rows=None):
    """Собирает связи всех страниц одной рабочей таблицы."""
    from app_common import reference_formats_as_list

    desired = {}
    if rows is None:
        rows = list_table_settings_documents(conn, collection_name)
    for settings_key, document in rows:
        for setting in document.get("columns", []):
            kind = setting.get("type")
            if kind not in {"список", "мультисписок"}:
                continue
            field = str(setting.get("field") or "")
            references = reference_formats_as_list(setting.get("type_format"))
            if not field or not references:
                raise ValueError(f"Для столбца {field} укажите справочник")
            seen_sources = set()
            for source_order, reference in enumerate(references):
                source_name = str(reference.get("table") or "")
                source_table = _reference_table_name(source_name)
                if source_table in seen_sources:
                    raise ValueError(f"Справочник {source_name} указан повторно")
                seen_sources.add(source_table)
                spec = {
                    "field": field,
                    "source_table": source_table,
                    "source_key": str(reference.get("_sid") or ""),
                    "source_label": str(reference.get("name") or ""),
                    "link_table": _reference_link_name(_work_table_name(collection_name), field, source_table),
                    "source_order": source_order,
                    "source_filter": reference.get("filtr") or {},
                    "kind": kind,
                }
                key = (field, source_table)
                if key in desired and desired[key] != spec:
                    raise ValueError(f"Страницы таблицы {collection_name} по-разному задают связь {field}")
                desired[key] = spec
            kinds = {item["kind"] for key, item in desired.items() if key[0] == field}
            if len(kinds) != 1:
                raise ValueError(f"Страницы таблицы {collection_name} по-разному задают тип {field}")
    return desired


def _reference_sql_type(conn, work_table, spec):
    source_columns = _table_columns(conn, spec["source_table"])
    _sql_filter(spec.get("source_filter") or {}, source_columns)
    field = spec["source_key"]
    label = spec["source_label"]
    if field not in source_columns or label not in source_columns:
        raise ValueError(f"В справочнике {spec['source_table']} нет поля {field} или {label}")
    source_type = source_columns[field][0]
    if source_type not in {"text", "numeric"}:
        raise ValueError("Ключ справочника должен иметь тип text или numeric")
    work_columns = _table_columns(conn, work_table)
    work_type = work_columns.get(spec["field"])
    expected = ("ARRAY", "_text" if source_type == "text" else "_numeric") if spec["kind"] == "мультисписок" else (source_type, source_type)
    if work_type != expected:
        raise ValueError(f"Тип столбца {work_table}.{spec['field']} не соответствует типу справочника")
    return source_type


def _source_identity(source_table):
    return "id" if source_table == "ui_users" else "_id"


def _reference_order(conn, source_table):
    columns = _table_columns(conn, source_table)
    identity = _source_identity(source_table)
    if identity not in columns:
        raise ValueError(f"В справочнике {source_table} нет поля {identity}")
    created = "create_at_ui" if "create_at_ui" in columns else (
        "created_at" if "created_at" in columns else None)
    if created:
        return sql.SQL("{} ASC NULLS LAST, {} ASC").format(
            sql.Identifier(created), sql.Identifier(identity))
    return sql.SQL("{} ASC").format(sql.Identifier(identity))


def _reference_match(conn, spec, ref_id):
    """Find the first matching row in one configured source."""
    columns = _table_columns(conn, spec["source_table"])
    condition, values = _sql_filter(spec.get("source_filter") or {}, columns)
    query = sql.SQL("""SELECT {} FROM {} WHERE {}=%s AND ({})
        ORDER BY {} LIMIT 1""").format(
        sql.Identifier(_source_identity(spec["source_table"])),
        sql.Identifier(spec["source_table"]), sql.Identifier(spec["source_key"]),
        condition, _reference_order(conn, spec["source_table"]))
    return conn.execute(query, (ref_id, *values)).fetchone()


def _create_reference_link(conn, work_table, spec):
    source_type = _reference_sql_type(conn, work_table, spec)
    identity = _source_identity(spec["source_table"])
    if identity != spec["source_key"]:
        pair_name = _reference_link_name(spec["source_table"], spec["source_key"], "identity_key")
        conn.execute(sql.SQL("CREATE UNIQUE INDEX IF NOT EXISTS {} ON {} ({}, {})").format(
            sql.Identifier(pair_name), sql.Identifier(spec["source_table"]),
            sql.Identifier(identity), sql.Identifier(spec["source_key"])))
        source_constraint = sql.SQL("""FOREIGN KEY (source_row_id, ref_id)
            REFERENCES {} ({}, {}) ON DELETE RESTRICT ON UPDATE RESTRICT""").format(
            sql.Identifier(spec["source_table"]), sql.Identifier(identity),
            sql.Identifier(spec["source_key"]))
    else:
        source_constraint = sql.SQL("""FOREIGN KEY (source_row_id)
            REFERENCES {} ({}) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CHECK (source_row_id=ref_id)""").format(
            sql.Identifier(spec["source_table"]), sql.Identifier(identity))
    link = sql.Identifier(spec["link_table"])
    conn.execute(sql.SQL("""CREATE TABLE {} (
        row_id text NOT NULL REFERENCES {} (_id) ON DELETE CASCADE,
        position integer NOT NULL,
        ref_id {} NOT NULL,
        source_row_id text NOT NULL,
        {},
        PRIMARY KEY (row_id, position, source_row_id))""").format(
        link, sql.Identifier(work_table), sql.SQL(source_type),
        source_constraint))
    conn.execute(sql.SQL("CREATE INDEX {} ON {} (ref_id)").format(
        sql.Identifier(spec["link_table"] + "_ref_idx"), link))
    conn.execute(sql.SQL("CREATE INDEX {} ON {} (source_row_id)").format(
        sql.Identifier(spec["link_table"] + "_source_idx"), link))
    if spec["kind"] == "список":
        query = sql.SQL("""INSERT INTO {} (row_id, position, ref_id, source_row_id)
            SELECT w._id, 0, r.{}, r.{} FROM {} w JOIN {} r ON w.{}=r.{}""").format(
            link, sql.Identifier(spec["source_key"]), sql.Identifier(identity),
            sql.Identifier(work_table), sql.Identifier(spec["source_table"]),
            sql.Identifier(spec["field"]), sql.Identifier(spec["source_key"]))
    else:
        query = sql.SQL("""INSERT INTO {} (row_id, position, ref_id, source_row_id)
            SELECT w._id, x.position::integer, r.{}, r.{} FROM {} w
            CROSS JOIN LATERAL unnest(w.{}) WITH ORDINALITY AS x(ref_id, position)
            JOIN {} r ON x.ref_id=r.{}""").format(
            link, sql.Identifier(spec["source_key"]), sql.Identifier(identity),
            sql.Identifier(work_table), sql.Identifier(spec["field"]),
            sql.Identifier(spec["source_table"]), sql.Identifier(spec["source_key"]))
    conn.execute(query)


def _install_reference_backfill_trigger(conn, source_table):
    """Backfill candidate links when rows are inserted into a source table."""
    conn.execute(sql.SQL("DROP TRIGGER IF EXISTS ui_work_reference_check_key_trigger ON {}").format(
        sql.Identifier(source_table)))
    conn.execute("""
        CREATE OR REPLACE FUNCTION ui_work_reference_backfill()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            current_ref record;
            key_value text;
            source_row_id text;
            key_type text;
        BEGIN
            source_row_id := to_jsonb(NEW)->>CASE WHEN TG_TABLE_NAME='ui_users' THEN 'id' ELSE '_id' END;
            FOR current_ref IN
                SELECT work_table, field, source_key, link_table, kind
                FROM ui_work_references WHERE source_table=TG_TABLE_NAME
            LOOP
                key_value := to_jsonb(NEW)->>current_ref.source_key;
                IF key_value IS NULL THEN CONTINUE; END IF;
                SELECT data_type INTO key_type FROM information_schema.columns
                WHERE table_schema='public' AND table_name=TG_TABLE_NAME
                  AND column_name=current_ref.source_key;
                IF key_type NOT IN ('text', 'numeric') THEN
                    RAISE EXCEPTION 'Неподдерживаемый тип ключа справочника';
                END IF;
                IF current_ref.kind = 'список' THEN
                    EXECUTE format(
                        'INSERT INTO %I (row_id, position, ref_id, source_row_id) '
                        || 'SELECT w._id, 0, ($1)::%s, $2 FROM %I w '
                        || 'WHERE w.%I=($1)::%s ON CONFLICT DO NOTHING',
                        current_ref.link_table, key_type, current_ref.work_table,
                        current_ref.field, key_type)
                    USING key_value, source_row_id;
                ELSE
                    EXECUTE format(
                        'INSERT INTO %I (row_id, position, ref_id, source_row_id) '
                        || 'SELECT w._id, x.position::integer, ($1)::%s, $2 FROM %I w '
                        || 'CROSS JOIN LATERAL unnest(w.%I) WITH ORDINALITY AS x(id, position) '
                        || 'WHERE x.id=($1)::%s '
                        || 'ON CONFLICT DO NOTHING',
                        current_ref.link_table, key_type, current_ref.work_table,
                        current_ref.field, key_type)
                    USING key_value, source_row_id;
                END IF;
            END LOOP;
            RETURN NEW;
        END;
        $$
    """)
    if not conn.execute("""SELECT 1 FROM pg_trigger
        WHERE tgrelid=%s::regclass AND tgname='ui_work_reference_backfill_trigger'
        AND NOT tgisinternal""", (source_table,)).fetchone():
        conn.execute(sql.SQL("""CREATE TRIGGER ui_work_reference_backfill_trigger
            AFTER INSERT OR UPDATE ON {} FOR EACH ROW
            EXECUTE FUNCTION ui_work_reference_backfill()""").format(
            sql.Identifier(source_table)))


def _sync_reference_schema(conn, collection_name):
    work_table = _work_table_name(collection_name)
    _table_columns(conn, work_table)
    desired = _desired_references(conn, collection_name)
    old = {(item["field"], item["source_table"]): item
           for item in _reference_specs(conn, work_table)}
    for key, spec in old.items():
        current_columns = conn.execute("""SELECT column_name FROM information_schema.columns
            WHERE table_schema='public' AND table_name=%s""",
            (spec["link_table"],)).fetchall()
        legacy = "source_row_id" not in {row[0] for row in current_columns}
        if key not in desired or spec != desired[key] or legacy:
            conn.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(spec["link_table"])))
            conn.execute("""DELETE FROM ui_work_references
                WHERE work_table=%s AND field=%s AND source_table=%s""",
                (work_table, *key))
            if not conn.execute("""SELECT 1 FROM ui_work_references
                WHERE source_table=%s AND source_key=%s LIMIT 1""",
                (spec["source_table"], spec["source_key"])).fetchone():
                for suffix in ("unique", "identity_key"):
                    index_name = _reference_link_name(
                        spec["source_table"], spec["source_key"], suffix)
                    conn.execute(sql.SQL("DROP INDEX IF EXISTS {}").format(
                        sql.Identifier(index_name)))
            if not conn.execute("""SELECT 1 FROM ui_work_references
                WHERE source_table=%s LIMIT 1""", (spec["source_table"],)).fetchone():
                for trigger_name in ("ui_work_reference_check_key_trigger",
                                     "ui_work_reference_backfill_trigger"):
                    conn.execute(sql.SQL("DROP TRIGGER IF EXISTS {} ON {}").format(
                        sql.Identifier(trigger_name), sql.Identifier(spec["source_table"])))
    for key, spec in desired.items():
        _reference_sql_type(conn, work_table, spec)
    for key, spec in desired.items():
        if conn.execute("""SELECT 1 FROM ui_work_references
            WHERE work_table=%s AND field=%s AND source_table=%s""",
            (work_table, *key)).fetchone():
            continue
        _create_reference_link(conn, work_table, spec)
        conn.execute("""INSERT INTO ui_work_references
            (work_table, field, source_table, source_key, source_label,
             link_table, source_order, source_filter, kind)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (work_table, spec["field"], spec["source_table"], spec["source_key"],
             spec["source_label"], spec["link_table"], spec["source_order"],
             Jsonb(spec["source_filter"], dumps=_json_dumps), spec["kind"]))
        _install_reference_backfill_trigger(conn, spec["source_table"])


def _previous_reference_ids(conn, work_table, row_ids, changed_fields):
    result = {}
    fields = {spec["field"]: spec["kind"] for spec in _reference_specs(conn, work_table)
              if spec["field"] in changed_fields}
    for field, kind in fields.items():
        statement = sql.SQL("SELECT _id, {} FROM {} WHERE _id=ANY(%s)").format(
            sql.Identifier(field), sql.Identifier(work_table))
        for row_id, raw in conn.execute(statement, (row_ids,)):
            values = list(raw or []) if kind == "мультисписок" else [raw]
            result[(row_id, field)] = set(values)
    return result


def _sync_row_references(conn, work_table, row_ids, changed_fields=None, previous_ids=None):
    specs = _reference_specs(conn, work_table)
    groups = {}
    for spec in specs:
        if changed_fields is None or spec["field"] in changed_fields:
            groups.setdefault(spec["field"], []).append(spec)
    for row_id in row_ids:
        for field, sources in groups.items():
            row = conn.execute(sql.SQL("SELECT {} FROM {} WHERE _id=%s").format(
                sql.Identifier(field), sql.Identifier(work_table)), (row_id,)).fetchone()
            if row is None:
                continue
            raw = row[0]
            ids = list(raw or []) if sources[0]["kind"] == "мультисписок" else (
                [raw] if raw is not None and raw != "" else []
            )
            for source in sources:
                conn.execute(sql.SQL("DELETE FROM {} WHERE row_id=%s").format(
                    sql.Identifier(source["link_table"])), (row_id,))
            for position, ref_id in enumerate(ids):
                matched = False
                for source in sources:
                    if _reference_match(conn, source, ref_id):
                        matched = True
                    query = sql.SQL("SELECT {} FROM {} WHERE {}=%s").format(
                        sql.Identifier(_source_identity(source["source_table"])),
                        sql.Identifier(source["source_table"]),
                        sql.Identifier(source["source_key"]))
                    for source_row in conn.execute(query, (ref_id,)):
                        conn.execute(sql.SQL("""INSERT INTO {}
                            (row_id, position, ref_id, source_row_id)
                            VALUES (%s, %s, %s, %s)""").format(
                            sql.Identifier(source["link_table"])),
                            (row_id, position, ref_id, source_row[0]))
                if not matched and ref_id not in (previous_ids or {}).get((row_id, field), set()):
                    raise ValueError(f"ID {ref_id} не найден в справочниках столбца {field}")


def _joined_reference_labels(conn, specs):
    """Choose the first source and earliest created row for every raw ID."""
    groups = {}
    for spec in specs:
        groups.setdefault(spec["field"], []).append(spec)
    pairs, parameters = [], []
    for field, sources in groups.items():
        selects = []
        for source in sources:
            source_columns = _table_columns(conn, source["source_table"])
            condition, values = _sql_filter(source.get("source_filter") or {}, source_columns)
            parameters.extend(values)
            source_rows = sql.SQL("(SELECT * FROM {} WHERE {}) r").format(
                sql.Identifier(source["source_table"]), condition)
            created = "create_at_ui" if "create_at_ui" in source_columns else (
                "created_at" if "created_at" in source_columns else None)
            created_sql = (sql.SQL("r.{}::text").format(sql.Identifier(created))
                           if created else sql.SQL("NULL::text"))
            identity = sql.Identifier(_source_identity(source["source_table"]))
            if source.get("link_table"):
                selects.append(sql.SQL("""SELECT l.position, l.ref_id::text AS id,
                    r.{}::text AS name, {}::text AS source, {} AS source_order,
                    {} AS source_created, l.source_row_id
                    FROM {} l JOIN {} ON r.{}=l.source_row_id WHERE l.row_id=w._id""").format(
                    sql.Identifier(source["source_label"]),
                    sql.Literal(source["source_table"]),
                    sql.Literal(source.get("source_order", 0)), created_sql,
                    sql.Identifier(source["link_table"]), source_rows, identity))
            else:
                selects.append(sql.SQL("""SELECT 0 AS position, l.ref_id::text AS id,
                    r.{}::text AS name, {}::text AS source, {} AS source_order,
                    {} AS source_created, r.{}::text AS source_row_id
                    FROM (SELECT w.{} AS ref_id) l JOIN {} ON r.{}=l.ref_id""").format(
                    sql.Identifier(source["source_label"]),
                    sql.Literal(source["source_table"]),
                    sql.Literal(source.get("source_order", 0)), created_sql,
                    identity, sql.Identifier(field), source_rows,
                    sql.Identifier(source["source_key"])))
        entries = sql.SQL(" UNION ALL ").join(selects)
        labels = sql.SQL("""(SELECT COALESCE(jsonb_agg(
            jsonb_build_object('id', id, 'name', name, 'source', source)
            ORDER BY position), '[]'::jsonb) FROM (
            SELECT DISTINCT ON (position) position, id, name, source
            FROM ({}) candidates
            ORDER BY position, source_order, source_created NULLS LAST, source_row_id
            ) refs)""").format(entries)
        pairs.extend([sql.Literal(field), labels])
    return sql.SQL("jsonb_build_object({})").format(sql.SQL(", ").join(pairs)), parameters


def _sql_filter(query, columns):
    """Compile the filter definitions currently produced by the UI into SQL."""
    if not query:
        return sql.SQL("TRUE"), []
    clauses, params = [], []
    for field, condition in query.items():
        if field in {"$and", "$or"}:
            if not isinstance(condition, list) or not condition:
                raise ValueError("Пустое составное условие фильтра")
            parts = [_sql_filter(item, columns) for item in condition]
            separator = " AND " if field == "$and" else " OR "
            clauses.append(sql.SQL("(") + sql.SQL(separator).join(part[0] for part in parts) + sql.SQL(")"))
            params.extend(value for part in parts for value in part[1])
            continue
        if field == "$expr":
            expression, values = _sql_date_expression(condition, columns)
            clauses.append(expression)
            params.extend(values)
            continue
        if field not in columns:
            raise ValueError(f"Поле {field} отсутствует в таблице PostgreSQL")
        identifier = sql.Identifier(field)
        if not isinstance(condition, dict):
            if columns[field][0] == "ARRAY":
                clauses.append(sql.SQL("%s = ANY({})").format(identifier))
            else:
                clauses.append(sql.SQL("{} = %s").format(identifier))
            params.append(condition)
            continue
        if not any(str(key).startswith("$") for key in condition):
            if columns[field][0] != "jsonb":
                raise ValueError(f"Неподдерживаемое условие поля {field}")
            clauses.append(sql.SQL("{} = %s").format(identifier))
            params.append(Jsonb(condition, dumps=_json_dumps))
            continue
        supported = {"$in", "$nin", "$regex", "$options", "$not", "$exists",
                     "$gte", "$gt", "$lt", "$lte", "$eq", "$ne"}
        unknown = set(condition) - supported
        if unknown:
            raise ValueError(f"Неподдерживаемый оператор фильтра: {', '.join(sorted(unknown))}")
        if "$options" in condition and "$regex" not in condition:
            raise ValueError("Параметры regex указаны без самого условия")
        if "$in" in condition:
            if columns[field][0] == "ARRAY":
                array_type = "numeric[]" if columns[field][1] == "_numeric" else "text[]"
                clauses.append(sql.SQL("{} && %s::" + array_type).format(identifier))
            else:
                clauses.append(sql.SQL("{} = ANY(%s)").format(identifier))
            params.append(list(condition["$in"]))
        if "$nin" in condition:
            clauses.append(sql.SQL("{} <> ALL(%s)").format(identifier))
            params.append(list(condition["$nin"]))
        if "$regex" in condition:
            operator = "~*" if "i" in condition.get("$options", "") else "~"
            clauses.append(sql.SQL("{} " + operator + " %s").format(identifier))
            params.append(condition["$regex"])
        if "$not" in condition and condition["$not"] == {"$type": "bool"}:
            clauses.append(sql.SQL("{} IS NULL").format(identifier))
        elif "$not" in condition:
            raise ValueError("Неподдерживаемое отрицательное условие фильтра")
        if "$exists" in condition:
            clauses.append(sql.SQL("{} IS " + ("NOT NULL" if condition["$exists"] else "NULL")).format(identifier))
        for op, symbol in (("$gte", ">="), ("$gt", ">"), ("$lt", "<"), ("$lte", "<="), ("$eq", "IS NOT DISTINCT FROM")):
            if op in condition:
                clauses.append(sql.SQL("{} " + symbol + " %s").format(identifier))
                params.append(condition[op])
        if "$ne" in condition:
            clauses.append(sql.SQL("{} IS DISTINCT FROM %s").format(identifier))
            params.append(condition["$ne"])
    return sql.SQL(" AND ").join(clauses) if clauses else sql.SQL("TRUE"), params


def _sql_date_expression(expression, columns):
    if "$and" in expression:
        if not expression["$and"]:
            raise ValueError("Пустое условие даты")
        parts = [_sql_date_expression(item, columns) for item in expression["$and"]]
        return sql.SQL(" AND ").join(part[0] for part in parts), [value for part in parts for value in part[1]]
    pair = expression.get("$eq")
    if not isinstance(pair, list) or len(pair) != 2:
        raise ValueError("Неподдерживаемое условие даты")
    date_op, value = pair
    if not isinstance(date_op, dict) or len(date_op) != 1:
        raise ValueError("Неподдерживаемое условие даты")
    operator, field_ref = next(iter(date_op.items()))
    field = str(field_ref).removeprefix("$")
    if field not in columns:
        raise ValueError(f"Поле {field} отсутствует в таблице PostgreSQL")
    part = {"$year": "YEAR", "$month": "MONTH", "$dayOfMonth": "DAY"}.get(operator)
    if part is None:
        raise ValueError("Неподдерживаемое условие даты")
    return sql.SQL("EXTRACT(" + part + " FROM {}) = %s").format(sql.Identifier(field)), [value]


class PostgresTable:
    """Physical PostgreSQL table used by table pages."""

    def __init__(self, collection_name, *, table_name=None, order_by=None, descending=False,
                 direct_reference_settings_key=None):
        self.name = str(collection_name)
        self.table_name = str(table_name) if table_name is not None else _work_table_name(collection_name)
        if not _TABLE_NAME_RE.fullmatch(self.table_name):
            raise ValueError(f"Недопустимое имя таблицы: {self.table_name}")
        self.order_by = order_by or "_id"
        self.descending = bool(descending)
        self.direct_reference_settings_key = direct_reference_settings_key

    def get_schema(self):
        mapping = {"text": str, "numeric": float, "boolean": bool,
                   "timestamp without time zone": datetime,
                   "timestamp with time zone": datetime, "jsonb": dict, "ARRAY": list}
        with get_postgres_pool().connection() as conn:
            columns = _table_columns(conn, self.table_name)
        return list(columns), {name: {mapping.get(info[0], object)} for name, info in columns.items()}

    def fetch_documents(self, query, limit=None):
        with get_postgres_pool().connection() as conn:
            columns = _table_columns(conn, self.table_name)
            condition, params = _sql_filter(query, columns)
            references = _reference_specs(conn, self.table_name)
            if self.direct_reference_settings_key:
                references += _direct_reference_specs(conn, self.direct_reference_settings_key, columns)
            selected = sql.SQL("w.*")
            if references:
                labels, label_params = _joined_reference_labels(conn, references)
                selected += sql.SQL(", {} AS __reference_labels").format(
                    labels)
                params = [*label_params, *params]
            if self.order_by not in columns:
                raise ValueError(f"Поле {self.order_by} отсутствует в таблице PostgreSQL")
            direction = sql.SQL("DESC" if self.descending else "ASC")
            order = sql.SQL("{} {}").format(sql.Identifier(self.order_by), direction)
            if self.order_by != "_id" and "_id" in columns:
                order += sql.SQL(", _id ") + direction
            statement = sql.SQL("SELECT {} FROM {} w WHERE {} ORDER BY {}").format(
                selected, sql.Identifier(self.table_name), condition, order)
            if limit is not None:
                statement += sql.SQL(" LIMIT %s")
                params.append(int(limit))
            with conn.cursor(row_factory=dict_row) as cursor:
                return cursor.execute(statement, params).fetchall()

    def distinct(self, field):
        with get_postgres_pool().connection() as conn:
            columns = _table_columns(conn, self.table_name)
            if field not in columns:
                raise ValueError(f"Поле {field} отсутствует в таблице PostgreSQL")
            if columns[field][0] == "ARRAY":
                statement = sql.SQL("SELECT DISTINCT unnest({}) FROM {}").format(
                    sql.Identifier(field), sql.Identifier(self.table_name))
            else:
                statement = sql.SQL("SELECT DISTINCT {} FROM {}").format(
                    sql.Identifier(field), sql.Identifier(self.table_name))
            return [row[0] for row in conn.execute(statement).fetchall()]

    def insert_row(self, values):
        values = {**values, "_id": str(values.get("_id") or new_id())}
        with get_postgres_pool().connection() as conn:
            columns = _table_columns(conn, self.table_name)
            unknown = set(values) - set(columns)
            if unknown:
                raise ValueError(f"Поля отсутствуют в таблице: {', '.join(sorted(unknown))}")
            fields = list(values)
            statement = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                sql.Identifier(self.table_name),
                sql.SQL(", ").join(map(sql.Identifier, fields)),
                sql.SQL(", ").join(sql.Placeholder() for _ in fields))
            conn.execute(statement, [_adapt_table_value(values[field], columns[field]) for field in fields])
            _sync_row_references(conn, self.table_name, [values["_id"]])
        return values["_id"]

    def update_rows(self, row_ids, set_values=None, unset_fields=None):
        row_ids = [str(row_id) for row_id in row_ids]
        if not row_ids:
            return 0
        set_values = dict(set_values or {})
        unset_fields = list(unset_fields or [])
        with get_postgres_pool().connection() as conn:
            columns = _table_columns(conn, self.table_name)
            fields = [*set_values, *unset_fields]
            if "_id" in fields or set(fields) - set(columns):
                raise ValueError("Недопустимое поле для изменения")
            assignments = [sql.SQL("{} = %s").format(sql.Identifier(field)) for field in set_values]
            assignments += [sql.SQL("{} = NULL").format(sql.Identifier(field)) for field in unset_fields]
            if not assignments:
                return 0
            previous_ids = _previous_reference_ids(conn, self.table_name, row_ids, set(fields))
            statement = sql.SQL("UPDATE {} SET {} WHERE _id = ANY(%s) RETURNING _id").format(
                sql.Identifier(self.table_name), sql.SQL(", ").join(assignments))
            params = [_adapt_table_value(value, columns[field]) for field, value in set_values.items()]
            updated_ids = [row[0] for row in conn.execute(statement, [*params, row_ids])]
            _sync_row_references(conn, self.table_name, updated_ids, set(fields), previous_ids)
            return len(updated_ids)

    def delete_rows(self, row_ids):
        with get_postgres_pool().connection() as conn:
            return conn.execute(sql.SQL("DELETE FROM {} WHERE _id = ANY(%s)").format(
                sql.Identifier(self.table_name)), ([str(row_id) for row_id in row_ids],)).rowcount

    def save_calculated_values(self, rows, *, version_metadata=None):
        changed = [row for row in rows if row["values"]]
        with get_postgres_pool().connection() as conn:
            if version_metadata is not None:
                from settings_versions import begin_automatic_settings_version
                begin_automatic_settings_version(conn, version_metadata.get("actor_id"))
            columns = _table_columns(conn, self.table_name)
            for row in changed:
                values = row["values"]
                if "_id" in values or set(values) - set(columns):
                    raise ValueError("Недопустимое поле результата формулы")
                assignments = sql.SQL(", ").join(
                    sql.SQL("{} = %s").format(sql.Identifier(field)) for field in values)
                statement = sql.SQL("UPDATE {} SET {} WHERE _id=%s").format(
                    sql.Identifier(self.table_name), assignments)
                params = [_adapt_table_value(value, columns[field]) for field, value in values.items()]
                previous_ids = _previous_reference_ids(conn, self.table_name,
                                                        [str(row["id"])], set(values))
                if conn.execute(statement, [*params, str(row["id"])]).rowcount != 1:
                    raise ValueError("Строка для сохранения результата формулы не найдена")
                _sync_row_references(conn, self.table_name, [str(row["id"])], set(values), previous_ids)
            if version_metadata is not None:
                from settings_versions import finish_automatic_settings_version
                finish_automatic_settings_version(
                    conn, version_metadata.get("actor_id"),
                    version_metadata["description"],
                )
        return len(changed)


def save_postgres_posting_correction(record, values, *, source):
    """Save the cancellation and corrected posting in one PostgreSQL transaction."""
    table_name = "work_reestr_provodki"
    with get_postgres_pool().connection() as conn:
        columns = _table_columns(conn, table_name)
        required = {"_id", "istochnik", "current_posting", "summa", "tip"}
        if not required <= columns.keys():
            raise ValueError("В таблице отсутствуют обязательные поля проводки")
        unknown = set(values) - set(columns)
        if unknown:
            raise ValueError(f"Поля отсутствуют в таблице: {', '.join(sorted(unknown))}")
        with conn.cursor(row_factory=dict_row) as cursor:
            current = cursor.execute(
                sql.SQL("SELECT * FROM {} WHERE _id=%s FOR UPDATE").format(
                    sql.Identifier(table_name)), (str(record["_id"]),)
            ).fetchone()
        if (current is None or current["istochnik"] != source
                or current["current_posting"] is not True
                or current.get("update_at") != record.get("update_at")):
            raise ValueError("Проводка уже изменена. Обновите таблицу и выберите актуальную строку.")

        cancellation = {**current, "_id": new_id(), "tip": "otmena",
                        "summa": -current["summa"], "current_posting": False}
        corrected = {**current, **values, "_id": new_id(), "tip": "korr",
                     "current_posting": True}
        for field in ("create_at", "provodka_id"):
            if field in current:
                corrected[field] = current[field]

        def insert(posting):
            fields = [field for field in posting if field in columns]
            statement = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                sql.Identifier(table_name),
                sql.SQL(", ").join(map(sql.Identifier, fields)),
                sql.SQL(", ").join(sql.Placeholder() for _ in fields),
            )
            conn.execute(statement, [_adapt_table_value(posting[field], columns[field])
                                     for field in fields])
            _sync_row_references(conn, table_name, [posting["_id"]])

        conn.execute(sql.SQL("UPDATE {} SET current_posting=FALSE WHERE _id=%s").format(
            sql.Identifier(table_name)), (current["_id"],))
        insert(cancellation)
        insert(corrected)
    return corrected["_id"]


def _adapt_table_value(value, column_info):
    if value is None:
        return None
    if column_info[0] == "jsonb":
        return Jsonb(value, dumps=_json_dumps)
    return value


def _json_dumps(value):
    return json.dumps(value, ensure_ascii=False, default=str)


class PostgresTableDatabase:
    def list_collection_names(self):
        with get_postgres_pool().connection() as conn:
            work_tables = [row[0][5:] for row in conn.execute("""SELECT tablename FROM pg_tables
                WHERE schemaname='public' AND left(tablename, 5)='work_'""").fetchall()]
        return [*work_tables, "ui_users"]

    def __getitem__(self, name):
        if name == "ui_users":
            return PostgresTable(name, table_name=name, order_by="id")
        return PostgresTable(name)


class PostgresTableSettings:
    def __init__(self, actor_id=None):
        self.actor_id = actor_id

    def find_one(self, query):
        key = str(query["_id"])
        with get_postgres_pool().connection() as conn:
            document = read_table_settings_document(conn, key)
        return {"_id": key, **document} if document is not None else None

    def update_one(self, query, update, upsert=False, *, version_description=None):
        key = str(query["_id"])
        if set(update) != {"$set"}:
            raise ValueError("Поддерживается только обновление настроек через $set")
        with get_postgres_pool().connection() as conn:
            values = update["$set"]
            before = read_table_settings_document(conn, key)
            changed = before is None or any(
                field != "updated_at" and before.get(field) != value
                for field, value in values.items()
            )
            if changed:
                from settings_versions import (
                    begin_automatic_settings_version,
                    finish_automatic_settings_version,
                )
                begin_automatic_settings_version(conn, self.actor_id)
            _upsert_table_settings(conn, key, values)
            if changed:
                finish_automatic_settings_version(
                    conn, self.actor_id,
                    version_description or f"Изменены настройки {key}")

    def save_calculation_rules(self, key, rules):
        """Сохраняет формулы с понятной подписью версии настроек."""
        self.update_one(
            {"_id": key}, {"$set": {"javascript": rules}}, upsert=True,
            version_description=f"Сохранены формулы JavaScript: {key}",
        )


def page_filter_settings(page_id, mutation=None, *, actor_id=None):
    """Читает или меняет фильтры страницы в одной транзакции с версией настроек."""
    from app_common import normalize_filter_specs

    with get_postgres_pool().connection() as conn:
        if mutation is not None:
            from settings_versions import (
                begin_automatic_settings_version,
                finish_automatic_settings_version,
            )
            begin_automatic_settings_version(conn, actor_id)
            conn.execute("SELECT 1 FROM ui_menu WHERE id=%s AND type='page' FOR UPDATE", (page_id,))
        page = _pg_get_menu(conn, page_id)
        if not page or page.get("type") != "page":
            raise LookupError("Страница не найдена.")
        if page.get("page_source") not in {
            PAGE_SOURCE_TABLE_TEMPLATE,
            PAGE_SOURCE_TABLE_EDIT_TEMPLATE,
            PAGE_SOURCE_TABLE_EDIT_FORM_TEMPLATE,
        }:
            raise ValueError("Настройка фильтров через API доступна только для табличных страниц.")

        collection_name = page["collection_name"]
        key = f"{page['name']}:{collection_name}"
        schema_columns = list(_table_columns(conn, _work_table_name(collection_name)))
        document = read_table_settings_document(conn, key) or {}
        filters = normalize_filter_specs(document.get("filters", []), schema_columns, strict=True)
        if mutation is None:
            return filters

        changed_filters = mutation(filters, schema_columns)
        changed_filters = normalize_filter_specs(changed_filters, schema_columns, strict=True)
        if changed_filters != filters:
            _upsert_table_settings(conn, key, {
                "collection": collection_name,
                "filters": changed_filters,
                "updated_at": datetime.now(),
            })
            finish_automatic_settings_version(
                conn, actor_id, f"Изменены фильтры страницы «{page['label']}»",
            )
    if changed_filters != filters:
        write_action_log(actor_id, "update", "page_filters", page_id,
                         page["label"], collection_name)
    return changed_filters


def page_row_formatting_settings(page_id, mutation=None, *, actor_id=None):
    """Читает или меняет правила оформления в одной транзакции с версией настроек."""
    from app_common import normalize_row_formatting

    with get_postgres_pool().connection() as conn:
        if mutation is not None:
            from settings_versions import (
                begin_automatic_settings_version,
                finish_automatic_settings_version,
            )
            begin_automatic_settings_version(conn, actor_id)
            conn.execute("SELECT 1 FROM ui_menu WHERE id=%s AND type='page' FOR UPDATE", (page_id,))
        page = _pg_get_menu(conn, page_id)
        if not page or page.get("type") != "page":
            raise LookupError("Страница не найдена.")
        if page.get("page_source") not in {
            PAGE_SOURCE_TABLE_TEMPLATE,
            PAGE_SOURCE_TABLE_EDIT_TEMPLATE,
            PAGE_SOURCE_TABLE_EDIT_FORM_TEMPLATE,
            PAGE_SOURCE_REPORT_TEMPLATE,
        }:
            raise ValueError("Настройка оформления через API недоступна для этой страницы.")

        collection_name = page["collection_name"]
        is_report = page["page_source"] == PAGE_SOURCE_REPORT_TEMPLATE
        if is_report:
            from report_rows_postgres import report_table_name

            key = f"report:{page['name']}:{collection_name}"
            table_name = report_table_name(collection_name)
        else:
            key = f"{page['name']}:{collection_name}"
            table_name = _work_table_name(collection_name)
        schema_columns = list(_table_columns(conn, table_name))
        document = read_table_settings_document(conn, key) or {}
        if is_report:
            for item in document.get("columns", []):
                if not isinstance(item, dict) or "action" in item:
                    continue
                field = str(item.get("field") or "").strip()
                if (field and not field.startswith("$") and "." not in field
                        and field not in schema_columns):
                    schema_columns.append(field)
        rules = normalize_row_formatting(
            document.get("row_formatting", []), schema_columns, strict=True,
        )
        if mutation is None:
            return rules

        changed_rules = mutation(rules, schema_columns)
        changed_rules = normalize_row_formatting(changed_rules, schema_columns, strict=True)
        if changed_rules != rules:
            upsert_table_settings_document(conn, key, {
                "collection": collection_name,
                "row_formatting": changed_rules,
                "updated_at": datetime.now(),
            })
            finish_automatic_settings_version(
                conn, actor_id, f"Изменено оформление строк страницы «{page['label']}»",
            )
    if changed_rules != rules:
        write_action_log(actor_id, "update", "page_row_formatting", page_id,
                         page["label"], collection_name)
    return changed_rules


def _calculation_page_context(conn, page_id, *, lock=False):
    """Возвращает страницу, таблицу и формулы в рамках одной транзакции."""
    from app_common import normalize_calculations
    from report_action_columns import resolve_target_table

    if lock:
        conn.execute("SELECT 1 FROM ui_menu WHERE id=%s AND type='page' FOR UPDATE", (page_id,))
    page = _pg_get_menu(conn, page_id)
    if not page or page.get("type") != "page":
        raise LookupError("Страница не найдена.")

    is_report = page.get("page_source") == PAGE_SOURCE_REPORT_TEMPLATE
    if is_report:
        from report_rows_postgres import report_table_name

        collection_name = page["collection_name"]
        key = f"report:{page['name']}:{collection_name}"
        table_name = report_table_name(collection_name)
    else:
        target = resolve_target_table(page)
        if target is None or target["kind"] not in {"template", "registry", "kassa"}:
            raise ValueError("Настройка формул через API недоступна для этой страницы.")
        collection_name = target["collection_name"]
        key = target["settings_id"]
        table_name = _work_table_name(collection_name)

    if lock:
        conn.execute("SELECT 1 FROM ui_table_settings WHERE settings_key=%s FOR UPDATE", (key,))
    document = read_table_settings_document(conn, key) or {}
    try:
        columns = _table_columns(conn, table_name)
        fields = list(columns)
    except ValueError:
        if not is_report:
            raise
        # Таблица снимков отчёта может появиться позже первой настройки формул.
        columns, fields = {}, ["_id"]
    if is_report:
        for item in document.get("columns", []):
            if not isinstance(item, dict) or "action" in item:
                continue
            field = str(item.get("field") or "").strip()
            if field and not field.startswith("$") and "." not in field and field not in fields:
                fields.append(field)
    rules = normalize_calculations(document.get("javascript", {
        "key_field": "_id", "columns": {}, "cells": {},
    }), fields)
    return page, key, collection_name, table_name, columns, fields, rules


def page_calculation_settings(page_id, mutation=None, *, actor_id=None):
    """Читает или меняет формулы страницы вместе с версией настроек."""
    from app_common import normalize_calculations

    with get_postgres_pool().connection() as conn:
        if mutation is not None:
            from settings_versions import (
                begin_automatic_settings_version,
                finish_automatic_settings_version,
            )
            begin_automatic_settings_version(conn, actor_id)
        page, key, collection_name, _, _, fields, rules = _calculation_page_context(
            conn, page_id, lock=mutation is not None,
        )
        if mutation is None:
            return rules

        changed_rules = normalize_calculations(mutation(rules, fields), fields)
        if changed_rules != rules:
            upsert_table_settings_document(conn, key, {
                "collection": collection_name,
                "javascript": changed_rules,
                "updated_at": datetime.now(),
            })
            finish_automatic_settings_version(
                conn, actor_id, f"Изменены формулы JavaScript страницы «{page['label']}»",
            )
    if changed_rules != rules:
        write_action_log(actor_id, "update", "page_calculations", page_id,
                         page["label"], collection_name)
    return changed_rules


def page_column_settings(page_id, mutation=None, *, actor_id=None):
    """Читает или меняет настройки столбцов в транзакции с версией настроек."""
    from app_common import JSON_COLUMN_TYPE, normalize_table_settings

    with get_postgres_pool().connection() as conn:
        if mutation is not None:
            from settings_versions import (
                begin_automatic_settings_version,
                finish_automatic_settings_version,
            )
            begin_automatic_settings_version(conn, actor_id)
            conn.execute("SELECT 1 FROM ui_menu WHERE id=%s AND type='page' FOR UPDATE", (page_id,))
        page = _pg_get_menu(conn, page_id)
        if not page or page.get("type") != "page":
            raise LookupError("Страница не найдена.")
        if page.get("page_source") not in {
            PAGE_SOURCE_TABLE_TEMPLATE,
            PAGE_SOURCE_TABLE_EDIT_TEMPLATE,
            PAGE_SOURCE_TABLE_EDIT_FORM_TEMPLATE,
            PAGE_SOURCE_REPORT_TEMPLATE,
            PAGE_SOURCE_CUSTOM,
        }:
            raise ValueError("Настройка столбцов через API недоступна для этой страницы.")

        if page["page_source"] == PAGE_SOURCE_CUSTOM:
            from report_action_columns import resolve_target_table

            target = resolve_target_table(page)
            if target is None or target["kind"] not in {"registry", "kassa"}:
                raise ValueError("Настройка столбцов через API недоступна для этой страницы.")
            collection_name = target["collection_name"]
        else:
            collection_name = page["collection_name"]
        is_report = page["page_source"] == PAGE_SOURCE_REPORT_TEMPLATE
        if is_report:
            from report_action_columns import normalize_report_columns, resolve_target_table
            from report_rows_postgres import report_table_name

            key = f"report:{page['name']}:{collection_name}"
            table_name = report_table_name(collection_name)
        else:
            key = (target["settings_id"] if page["page_source"] == PAGE_SOURCE_CUSTOM
                   else f"{page['name']}:{collection_name}")
            table_name = _work_table_name(collection_name)

        if mutation is not None:
            conn.execute("SELECT 1 FROM ui_table_settings WHERE settings_key=%s FOR UPDATE", (key,))
        sql_columns = _table_columns(conn, table_name)
        schema_columns = list(sql_columns)
        type_mapping = {
            "text": str, "numeric": float, "boolean": bool,
            "timestamp without time zone": datetime,
            "timestamp with time zone": datetime,
            "jsonb": dict, "ARRAY": list,
        }
        column_types = {
            field: {type_mapping.get(info[0], object)}
            for field, info in sql_columns.items()
        }
        document = read_table_settings_document(conn, key) or {}
        if is_report:
            configured_types = {
                "число": float, "дата": datetime, "boolean": bool,
                "данные": dict, JSON_COLUMN_TYPE.lower(): dict,
                "список": object, "мультисписок": object,
            }
            for item in document.get("columns", []):
                if not isinstance(item, dict) or "action" in item:
                    continue
                field = str(item.get("field") or "").strip()
                if not field or field.startswith("$") or "." in field or field in schema_columns:
                    continue
                schema_columns.append(field)
                column_types[field] = {configured_types.get(str(item.get("type")).lower(), str)}
            normalize = normalize_report_columns
        else:
            normalize = normalize_table_settings
        columns = normalize(document.get("columns", []), schema_columns, column_types)
        if mutation is None:
            return columns

        changed_columns = mutation(columns, schema_columns)
        if not is_report:
            if any("action" in item for item in changed_columns):
                raise ValueError("Кнопки action доступны только на отчётных страницах.")
            if any(item.get("type") in {"bt_json", "bt_tables"} for item in changed_columns):
                raise ValueError("Типы кнопок доступны только на отчётных страницах.")
        else:
            for item in changed_columns:
                action = item.get("action")
                expected_kind = {"bt_json": "json", "bt_tables": "table"}.get(item.get("type"))
                if action and expected_kind and action.get("kind") != expected_kind:
                    raise ValueError("Тип столбца-кнопки и action.kind должны совпадать.")
        changed_columns = normalize(changed_columns, schema_columns, column_types, strict=True)
        if is_report:
            previous_types = {
                item["field"]: item["type"] for item in columns if "action" not in item
            }
            for item in changed_columns:
                if "action" not in item and item["field"] in previous_types:
                    if item["type"] != previous_types[item["field"]]:
                        raise ValueError(
                            f"Тип столбца «{item['field']}» нельзя менять в настройках отчёта."
                        )
                action = item.get("action")
                if action and action["kind"] == "table":
                    target = _pg_get_page_by_name(conn, action["target_page"])
                    if resolve_target_table(target) is None:
                        raise ValueError(f"Страница для кнопки «{item['title']}» недоступна.")
        if changed_columns != columns:
            values = {
                "collection": collection_name,
                "columns": changed_columns,
                "updated_at": datetime.now(),
            }
            if is_report:
                upsert_table_settings_document(conn, key, values)
            else:
                _upsert_table_settings(conn, key, values)
            finish_automatic_settings_version(
                conn, actor_id, f"Изменены столбцы страницы «{page['label']}»",
            )
    if changed_columns != columns:
        write_action_log(actor_id, "update", "page_columns", page_id,
                         page["label"], collection_name)
    return changed_columns


def page_table_options(page_id, changes=None, *, actor_id=None):
    """Читает или меняет режим загрузки и размер страницы с историей настроек."""
    from app_common import normalize_load_mode, normalize_table_page_size

    with get_postgres_pool().connection() as conn:
        if changes is not None:
            from settings_versions import (
                begin_automatic_settings_version,
                finish_automatic_settings_version,
            )
            begin_automatic_settings_version(conn, actor_id)
            conn.execute("SELECT 1 FROM ui_menu WHERE id=%s AND type='page' FOR UPDATE", (page_id,))
        page = _pg_get_menu(conn, page_id)
        if not page or page.get("type") != "page":
            raise LookupError("Страница не найдена.")

        if page.get("page_source") == PAGE_SOURCE_REPORT_TEMPLATE:
            collection_name = page["collection_name"]
            key = f"report:{page['name']}:{collection_name}"
            is_report = True
        else:
            from report_action_columns import resolve_target_table

            target = resolve_target_table(page)
            if target is None or target["kind"] not in {"template", "registry", "kassa"}:
                raise ValueError("Настройка параметров таблицы через API недоступна для страницы.")
            collection_name = target["collection_name"]
            key = target["settings_id"]
            is_report = False

        if changes is not None:
            conn.execute("SELECT 1 FROM ui_table_settings WHERE settings_key=%s FOR UPDATE", (key,))
        document = read_table_settings_document(conn, key) or {}
        current = {"page_size": normalize_table_page_size(document.get("page_size"))}
        if not is_report:
            current["load_mode"] = normalize_load_mode(document.get("load_mode"))
        if changes is None:
            return current
        if is_report and "load_mode" in changes:
            raise ValueError("Режим загрузки не применяется к отчётным страницам.")

        updated = {**current, **changes}
        updated["page_size"] = normalize_table_page_size(updated["page_size"], strict=True)
        if not is_report:
            updated["load_mode"] = normalize_load_mode(updated["load_mode"], strict=True)
        if updated != current:
            upsert_table_settings_document(conn, key, {
                "collection": collection_name,
                **changes,
                "updated_at": datetime.now(),
            })
            finish_automatic_settings_version(
                conn, actor_id, f"Изменены параметры таблицы страницы «{page['label']}»",
            )
    if updated != current:
        write_action_log(actor_id, "update", "page_table_options", page_id,
                         page["label"], collection_name)
    return updated


def _upsert_table_settings(conn, key, values):
    upsert_table_settings_document(conn, key, values)
    collection_name = values.get("collection")
    if not collection_name:
        document = read_table_settings_document(conn, key)
        collection_name = document.get("collection") if document else None
    if collection_name:
        work_table = _work_table_name(collection_name)
        if conn.execute("SELECT to_regclass(%s)", (f"public.{work_table}",)).fetchone()[0]:
            _sync_reference_schema(conn, collection_name)


def _column_sql_type(setting, database):
    kind = setting.get("type")
    if kind in _COLUMN_TYPES:
        return _COLUMN_TYPES[kind]
    if kind not in {"список", "мультисписок"}:
        raise ValueError(f"Неизвестный тип столбца: {kind}")
    from app_common import reference_formats_as_list
    references = reference_formats_as_list(setting.get("type_format"))
    types = set()
    for reference in references:
        with get_postgres_pool().connection() as conn:
            table = _reference_table_name(reference["table"])
            columns = _table_columns(conn, table)
            field = reference["_sid"]
            if field not in columns:
                raise ValueError(f"Поле справочника {field} не найдено")
            types.add(columns[field][0])
    if len(types) != 1 or next(iter(types)) not in {"text", "numeric"}:
        raise ValueError("Тип ключа справочника должен быть единым: text или numeric")
    scalar = next(iter(types))
    return scalar + "[]" if kind == "мультисписок" else scalar


def change_table_column(collection_name, setting, settings_key, settings_values, *, drop=False,
                        actor_id=None):
    """Меняет физический столбец и его настройки в одной транзакции."""
    table = _work_table_name(collection_name)
    field = str(setting["field"])
    if field in {"_id", "__reference_labels"} or not field or "\x00" in field:
        raise ValueError("Недопустимое имя столбца")
    column_type = None if drop else _column_sql_type(setting, PostgresTableDatabase())
    with get_postgres_pool().connection() as conn:
        from settings_versions import (
            begin_automatic_settings_version,
            finish_automatic_settings_version,
        )
        columns = _table_columns(conn, table)
        if drop:
            if field not in columns:
                raise ValueError(f"Столбец {field} не найден")
            if conn.execute("""SELECT 1 FROM ui_work_references
                WHERE source_table=%s AND (source_key=%s OR source_label=%s) LIMIT 1""",
                (table, field, field)).fetchone():
                raise ValueError(f"Столбец {field} используется как поле справочника")
            begin_automatic_settings_version(conn, actor_id)
            _upsert_table_settings(conn, settings_key, settings_values)
            conn.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(
                sql.Identifier(table), sql.Identifier(field)))
        else:
            if field in columns:
                raise ValueError(f"Столбец {field} уже существует")
            begin_automatic_settings_version(conn, actor_id)
            conn.execute(sql.SQL("ALTER TABLE {} ADD COLUMN {} {}").format(
                sql.Identifier(table), sql.Identifier(field), sql.SQL(column_type)))
            _upsert_table_settings(conn, settings_key, settings_values)
        finish_automatic_settings_version(
            conn, actor_id,
            f"{'Удалён' if drop else 'Добавлен'} столбец {table}.{field}",
        )


def get_postgres_table_resources(collection_name, data_collection=None, *, actor_id=None):
    """Return only PostgreSQL resources for a migrated table template."""
    ensure_table_settings_schema()
    table = data_collection if data_collection is not None else PostgresTable(collection_name)
    if data_collection is None:
        table.get_schema()  # Reject missing physical tables; never fall back to MongoDB.
    return PostgresTableDatabase(), table, PostgresTableSettings(actor_id=actor_id)


def get_redis_connect():
    """Возвращает общий Redis-клиент для настроек текущей платформы."""
    if not hasattr(get_redis_connect, "_client"):
        if plat == "Windows":
            redis_host, redis_port = REDIS_IP_WIN, REDIS_PORT_WIN
        elif plat == "Linux":
            redis_host, redis_port = REDIS_IP_LIN, REDIS_PORT_LIN
        else:
            raise RuntimeError(f"Неподдерживаемая платформа для Redis: {plat}")

        get_redis_connect._client = redis.Redis(
            host=redis_host,
            port=int(redis_port),
            password=REDIS_PASS,
            decode_responses=True,
            socket_connect_timeout=5,
            socket_timeout=5,
        )
    return get_redis_connect._client


def build_filter_state_key(user_id, page_name, collection_name):
    """Формирует Redis-ключ состояния фильтров пользователя и страницы."""
    parts = (user_id, page_name, collection_name)
    normalized = [str(part or "").strip() for part in parts]
    if not all(normalized):
        raise ValueError(
            "Для состояния фильтров нужны user_id, page_name и collection_name"
        )
    encoded = [quote(part, safe="") for part in normalized]
    return ":".join((FILTER_STATE_KEY_PREFIX, *encoded))


def save_user_filter_state(user_id, page_name, collection_name, filter_state):
    """Сохраняет значения фильтров в Redis с настроенным TTL."""
    if not isinstance(filter_state, list):
        raise TypeError("Состояние фильтров должно быть списком")
    ttl = int(REDIS_CASH_TTL_FILTR)
    if ttl <= 0:
        raise ValueError("REDIS_CASH_TTL должен быть положительным числом")
    key = build_filter_state_key(user_id, page_name, collection_name)
    payload = json_util.dumps(filter_state, ensure_ascii=False)
    get_redis_connect().set(key, payload, ex=ttl)
    return key


def load_user_filter_state(user_id, page_name, collection_name):
    """Читает сохранённые значения фильтров или возвращает None."""
    key = build_filter_state_key(user_id, page_name, collection_name)
    redis_client = get_redis_connect()
    payload = redis_client.get(key)
    if payload is None:
        return None
    try:
        filter_state = json_util.loads(payload)
    except (TypeError, ValueError):
        redis_client.delete(key)
        return None
    if not isinstance(filter_state, list):
        redis_client.delete(key)
        return None
    return filter_state


def delete_user_filter_state(user_id, page_name, collection_name):
    """Удаляет запомненные значения фильтров из Redis."""
    key = build_filter_state_key(user_id, page_name, collection_name)
    return bool(get_redis_connect().delete(key))


def new_id():
    return str(ObjectId())


def utc_now():
    return datetime.now(timezone.utc)


_PG_MENU_COLUMNS = "id, type, label, name, icon, parent_id, sort_order, page_source, python_file, collection_name, report_code, created_at, updated_at"
_PG_GROUP_COLUMNS = "id, name, code, type, is_admin, created_at, updated_at"
_PG_USER_COLUMNS = "id, name, username, email, password_hash, active, last_login_at, created_at, updated_at"


def _pg_rows(conn, query, params=()):
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(query, params).fetchall()


def _pg_attach_menu_relations(conn, items):
    pages = {item["id"]: item for item in items if item["type"] == "page"}
    for page in pages.values():
        page["folder_ids"] = []
    if pages:
        for link in _pg_rows(conn, "SELECT page_id, folder_id FROM ui_page_folders ORDER BY page_id, position"):
            if link["page_id"] in pages:
                pages[link["page_id"]]["folder_ids"].append(link["folder_id"])
    return items


def _pg_list_menu(conn, kind=None):
    where = "WHERE type = %s" if kind else ""
    params = (kind,) if kind else ()
    return _pg_attach_menu_relations(conn, _pg_rows(conn, f"SELECT {_PG_MENU_COLUMNS} FROM ui_menu {where} ORDER BY sort_order, label", params))


def _pg_get_menu(conn, item_id):
    rows = _pg_attach_menu_relations(conn, _pg_rows(conn, f"SELECT {_PG_MENU_COLUMNS} FROM ui_menu WHERE id = %s", (str(item_id),)))
    return rows[0] if rows else None


def _pg_get_page_by_name(conn, name):
    rows = _pg_attach_menu_relations(conn, _pg_rows(conn, f"SELECT {_PG_MENU_COLUMNS} FROM ui_menu WHERE type = 'page' AND name = %s", (name,)))
    return rows[0] if rows else None


def _pg_save_folder(conn, data):
    conn.execute("""INSERT INTO ui_menu (id, type, label, icon, parent_id, sort_order, created_at, updated_at)
        VALUES (%s, 'folder', %s, %s, %s, %s, %s, %s)
        ON CONFLICT (id) DO UPDATE SET label=EXCLUDED.label, icon=EXCLUDED.icon,
        parent_id=EXCLUDED.parent_id, sort_order=EXCLUDED.sort_order, updated_at=EXCLUDED.updated_at""",
        (data["id"], data["label"], data["icon"], data["parent_id"], data["sort_order"], data["created_at"], data["updated_at"]))


def _pg_save_page(conn, data):
    conn.execute("""INSERT INTO ui_menu (id, type, label, name, icon, sort_order, page_source,
        python_file, collection_name, report_code, created_at, updated_at)
        VALUES (%s, 'page', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (id) DO UPDATE SET label=EXCLUDED.label, name=EXCLUDED.name,
        icon=EXCLUDED.icon, sort_order=EXCLUDED.sort_order, page_source=EXCLUDED.page_source,
        python_file=EXCLUDED.python_file, collection_name=EXCLUDED.collection_name,
        report_code=EXCLUDED.report_code, updated_at=EXCLUDED.updated_at""",
        (data["id"], data["label"], data["name"], data["icon"], data["sort_order"],
         data["page_source"], data["python_file"], data["collection_name"], data["report_code"],
         data["created_at"], data["updated_at"]))
    conn.execute("DELETE FROM ui_page_folders WHERE page_id = %s", (data["id"],))
    for position, folder_id in enumerate(data["folder_ids"]):
        conn.execute("INSERT INTO ui_page_folders (page_id, folder_id, position) VALUES (%s, %s, %s)",
                     (data["id"], folder_id, position))


def _pg_delete_folder(conn, folder_id, updated_at):
    conn.execute("""UPDATE ui_menu SET updated_at=%s WHERE id IN
        (SELECT page_id FROM ui_page_folders WHERE folder_id=%s)""", (updated_at, folder_id))
    conn.execute("UPDATE ui_menu SET parent_id = NULL, updated_at = %s WHERE parent_id = %s", (updated_at, folder_id))
    return conn.execute("DELETE FROM ui_menu WHERE id = %s AND type = 'folder'", (folder_id,)).rowcount


def _pg_delete_page(conn, page_id, updated_at):
    conn.execute("""UPDATE ui_groups SET updated_at=%s WHERE id IN
        (SELECT group_id FROM ui_group_pages WHERE page_id=%s)""", (updated_at, page_id))
    return conn.execute("DELETE FROM ui_menu WHERE id = %s AND type = 'page'", (page_id,)).rowcount


def _assert_reference_source_not_in_use(conn, collection_name):
    if not collection_name:
        return
    source_table = _work_table_name(collection_name)
    if conn.execute("""SELECT 1 FROM ui_work_references
        WHERE source_table=%s LIMIT 1""", (source_table,)).fetchone():
        raise ValueError(
            f"Таблица {collection_name} используется как справочник. Сначала удалите связи."
        )


def _pg_attach_group_relations(conn, groups):
    by_id = {group["id"]: group for group in groups}
    for group in groups:
        group["page_ids"] = []
        group["page_edit_permissions"] = []
    if by_id:
        links = _pg_rows(conn, """SELECT group_id, page_id, permission_position, can_create, can_update, can_delete
            FROM ui_group_pages ORDER BY group_id, position""")
        for link in links:
            group = by_id.get(link["group_id"])
            if group is None:
                continue
            group["page_ids"].append(link["page_id"])
            actions = [action for action in ("create", "update", "delete") if link["can_" + action]]
            if actions:
                group["page_edit_permissions"].append((link["permission_position"], {"page_id": link["page_id"], "actions": actions}))
        for group in groups:
            group["page_edit_permissions"] = [item for _, item in sorted(group["page_edit_permissions"], key=lambda x: x[0] if x[0] is not None else 999999)]
    return groups


def _pg_list_groups(conn):
    return _pg_attach_group_relations(conn, _pg_rows(conn, f"SELECT {_PG_GROUP_COLUMNS} FROM ui_groups ORDER BY name"))


def _pg_get_group(conn, group_id):
    rows = _pg_attach_group_relations(conn, _pg_rows(conn, f"SELECT {_PG_GROUP_COLUMNS} FROM ui_groups WHERE id = %s", (str(group_id),)))
    return rows[0] if rows else None


def _pg_save_group(conn, data):
    conn.execute("""INSERT INTO ui_groups (id, name, code, type, is_admin, created_at, updated_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (id) DO UPDATE SET name=EXCLUDED.name, type=EXCLUDED.type,
        updated_at=EXCLUDED.updated_at""",
        (data["id"], data["name"], data.get("code"), data["type"], data["is_admin"], data["created_at"], data["updated_at"]))
    conn.execute("DELETE FROM ui_group_pages WHERE group_id = %s", (data["id"],))
    permissions = {p["page_id"]: (i, set(p["actions"])) for i, p in enumerate(data["page_edit_permissions"])}
    for position, page_id in enumerate(data["page_ids"]):
        permission_position, actions = permissions.get(page_id, (None, set()))
        conn.execute("""INSERT INTO ui_group_pages (group_id, page_id, position, permission_position,
            can_create, can_update, can_delete) VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (data["id"], page_id, position, permission_position,
             "create" in actions, "update" in actions, "delete" in actions))


def _pg_delete_group(conn, group_id, updated_at):
    conn.execute("""UPDATE ui_users SET updated_at=%s WHERE id IN
        (SELECT user_id FROM ui_user_groups WHERE group_id=%s)""", (updated_at, group_id))
    conn.execute("DELETE FROM ui_groups WHERE id = %s", (group_id,))


def _pg_attach_user_relations(conn, users):
    by_id = {user["id"]: user for user in users}
    for user in users:
        user["group_ids"] = []
    if by_id:
        for link in _pg_rows(conn, "SELECT user_id, group_id FROM ui_user_groups ORDER BY user_id, position"):
            if link["user_id"] in by_id:
                by_id[link["user_id"]]["group_ids"].append(link["group_id"])
    return users


def _pg_list_users(conn):
    return _pg_attach_user_relations(conn, _pg_rows(conn, f"SELECT {_PG_USER_COLUMNS} FROM ui_users ORDER BY name, username"))


def _pg_get_user(conn, user_id):
    rows = _pg_attach_user_relations(conn, _pg_rows(conn, f"SELECT {_PG_USER_COLUMNS} FROM ui_users WHERE id = %s", (str(user_id),)))
    return rows[0] if rows else None


def _pg_save_user(conn, data, create):
    if create:
        conn.execute("""INSERT INTO ui_users (id, name, username, email, password_hash, active, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (data["id"], data["name"], data["username"], data["email"], data.get("password_hash"), data["active"], data["created_at"]))
    else:
        conn.execute("""UPDATE ui_users SET name=%s, username=%s, email=%s, active=%s,
            password_hash=COALESCE(%s, password_hash), updated_at=%s WHERE id=%s""",
            (data["name"], data["username"], data["email"], data["active"],
             data.get("password_hash"), data["updated_at"], data["id"]))
    conn.execute("DELETE FROM ui_user_groups WHERE user_id = %s", (data["id"],))
    for position, group_id in enumerate(data["group_ids"]):
        conn.execute("INSERT INTO ui_user_groups (user_id, group_id, position) VALUES (%s, %s, %s)",
                     (data["id"], group_id, position))


def _pg_delete_user(conn, user_id):
    conn.execute("DELETE FROM ui_users WHERE id = %s", (user_id,))


def _pg_login_user(conn, login, by_email):
    where = "lower(email) = lower(%s)" if by_email else "username = %s"
    rows = _pg_rows(conn, f"SELECT id, password_hash FROM ui_users WHERE active AND {where} LIMIT 1", (login,))
    return rows[0] if rows else None


def _pg_mark_login(conn, user_id, at):
    return conn.execute("UPDATE ui_users SET last_login_at=%s WHERE id=%s AND active", (at, user_id)).rowcount


def find_active_user_for_login(login, by_email=False):
    """Find an active UI user in PostgreSQL for password verification."""
    with get_postgres_pool().connection() as conn:
        return _pg_login_user(conn, login, by_email)


def mark_user_login(user_id, at):
    """Store the last successful login time for an active UI user."""
    with get_postgres_pool().connection() as conn:
        return _pg_mark_login(conn, user_id, at)




def list_menu_items():
    with get_postgres_pool().connection() as conn:
        return _pg_list_menu(conn)


def get_menu_item(item_id):
    with get_postgres_pool().connection() as conn:
        return _pg_get_menu(conn, item_id)


def get_page_by_name(name):
    """Возвращает страницу по её уникальному имени для URL."""
    with get_postgres_pool().connection() as conn:
        return _pg_get_page_by_name(conn, str(name or "").strip())


def list_pages():
    with get_postgres_pool().connection() as conn:
        return _pg_list_menu(conn, "page")


def list_page_lookup_links():
    """Возвращает связи страниц по настройкам селектов и мультиселектов."""
    from app_common import reference_formats_as_list

    with get_postgres_pool().connection() as conn:
        rows = list_table_settings_documents(conn)

    links = []
    for settings_key, document in rows:
        if not isinstance(document, dict):
            continue
        source_collection = str(document.get("collection") or "").strip()
        if not source_collection:
            continue
        for column in document.get("columns") or []:
            if not isinstance(column, dict) or column.get("type") not in {
                "список", "мультисписок",
            }:
                continue
            for reference in reference_formats_as_list(column.get("type_format")):
                if not isinstance(reference, dict):
                    continue
                target_collection = str(reference.get("table") or "").strip()
                if target_collection:
                    links.append({
                        "settings_key": settings_key,
                        "source_collection": source_collection,
                        "target_collection": target_collection,
                    })
    return links


def list_folders():
    with get_postgres_pool().connection() as conn:
        return _pg_list_menu(conn, "folder")


def _validate_folder_parent(folder_id, parent_id):
    if not parent_id:
        return

    parent = get_menu_item(parent_id)
    if not parent or parent.get("type") != "folder":
        raise ValueError("Выбрана несуществующая родительская папка.")

    current_id = str(parent_id)
    visited = set()
    while current_id:
        if current_id == folder_id:
            raise ValueError("Папку нельзя вложить в саму себя или в её потомка.")
        if current_id in visited:
            raise ValueError("В структуре папок обнаружен цикл.")
        visited.add(current_id)
        current = get_menu_item(current_id)
        current_id = current.get("parent_id") if current else None


def save_folder(folder_id, label, icon="folder", parent_id=None, sort_order=10, *,
                actor_id=None, require_existing=False):
    label = str(label or "").strip()
    if not label:
        raise ValueError("Укажите наименование папки.")

    is_new = not folder_id
    folder_id = str(folder_id or new_id())
    if require_existing:
        existing = get_menu_item(folder_id)
        if not existing or existing.get("type") != "folder":
            raise ValueError("Папка не найдена.")
    parent_id = str(parent_id).strip() if parent_id else None
    _validate_folder_parent(folder_id, parent_id)

    data = {
        "id": folder_id,
        "type": "folder",
        "label": label,
        "icon": str(icon or "folder").strip() or "folder",
        "parent_id": parent_id,
        "sort_order": int(sort_order or 0),
        "updated_at": utc_now(),
    }
    data["created_at"] = utc_now()
    with get_postgres_pool().connection() as conn:
        from settings_versions import (
            begin_automatic_settings_version,
            finish_automatic_settings_version,
        )
        begin_automatic_settings_version(conn, actor_id)
        if require_existing and not conn.execute(
            "SELECT 1 FROM ui_menu WHERE id=%s AND type='folder'", (folder_id,)
        ).fetchone():
            raise ValueError("Папка не найдена.")
        _pg_save_folder(conn, data)
        finish_automatic_settings_version(
            conn, actor_id, f"{'Создана' if is_new else 'Изменена'} папка «{label}»")
    write_action_log(actor_id, "create" if is_new else "update", "folder", folder_id, label)
    return folder_id


def _validate_page_name(name):
    name = str(name or "").strip()
    if not name:
        raise ValueError("Укажите name страницы.")
    if not PAGE_NAME_PATTERN.fullmatch(name):
        raise ValueError(
            "Name может содержать только строчные латинские буквы, цифры "
            "и одиночные символы подчёркивания между словами."
        )
    return name


def save_page(
    page_id,
    label,
    name,
    python_file,
    icon="description",
    folder_ids=None,
    sort_order=10,
    page_source=PAGE_SOURCE_CUSTOM,
    collection_name=None,
    report_code=None,
    actor_id=None,
    require_existing=False,
):
    label = str(label or "").strip()
    name = _validate_page_name(name)
    page_source = str(page_source or PAGE_SOURCE_CUSTOM).strip()
    table_page_sources = {
        PAGE_SOURCE_TABLE_TEMPLATE: TABLE_READING_TEMPLATE_FILE,
        PAGE_SOURCE_TABLE_EDIT_TEMPLATE: TABLE_EDIT_TEMPLATE_FILE,
        PAGE_SOURCE_TABLE_EDIT_FORM_TEMPLATE: TABLE_EDIT_FORM_TEMPLATE_FILE,
        PAGE_SOURCE_REPORT_TEMPLATE: REPORT_TEMPLATE_FILE,
    }
    if page_source not in {*table_page_sources, PAGE_SOURCE_CHARTS, PAGE_SOURCE_CUSTOM}:
        raise ValueError("Выберите корректный тип страницы.")

    collection_name = str(collection_name or "").strip()
    if page_source in table_page_sources:
        python_file = table_page_sources[page_source]
        if not collection_name:
            raise ValueError("Укажите название таблицы PostgreSQL.")
    else:
        if page_source == PAGE_SOURCE_CHARTS:
            python_file = OPTIONAL_MODULES.get(PAGE_SOURCE_CHARTS)
        python_file = str(python_file or "").strip()
        collection_name = ""

    if not label:
        raise ValueError("Укажите наименование страницы.")
    if not python_file:
        raise ValueError("Укажите Python-файл страницы.")

    valid_folder_ids = {item["id"] for item in list_folders()}
    selected_folder_ids = []
    for folder_id in folder_ids or []:
        folder_id = str(folder_id)
        if folder_id in valid_folder_ids and folder_id not in selected_folder_ids:
            selected_folder_ids.append(folder_id)

    is_new = not page_id
    page_id = str(page_id or new_id())
    previous_page = get_menu_item(page_id) if not is_new else None
    if require_existing and (
        not previous_page or previous_page.get("type") != "page"
    ):
        raise ValueError("Страница не найдена.")
    duplicate = get_page_by_name(name)
    duplicate = duplicate if duplicate and duplicate["id"] != page_id else None
    if duplicate:
        raise ValueError(f"Страница с name «{name}» уже существует.")

    report_code = str(report_code or "").strip()
    if page_source == PAGE_SOURCE_REPORT_TEMPLATE and not report_code:
        raise ValueError("Выберите код расчёта отчёта.")
    if page_source != PAGE_SOURCE_REPORT_TEMPLATE:
        report_code = ""

    if page_source in {
        PAGE_SOURCE_TABLE_TEMPLATE,
        PAGE_SOURCE_TABLE_EDIT_TEMPLATE,
        PAGE_SOURCE_TABLE_EDIT_FORM_TEMPLATE,
    }:
        ensure_work_table(collection_name)
        ensure_table_settings_schema()
    elif page_source == PAGE_SOURCE_REPORT_TEMPLATE:
        from report_rows_postgres import ensure_report_table

        ensure_report_table(collection_name)
        ensure_table_settings_schema()

    if (previous_page and previous_page.get("page_source") in {
        PAGE_SOURCE_TABLE_TEMPLATE, PAGE_SOURCE_TABLE_EDIT_TEMPLATE,
        PAGE_SOURCE_TABLE_EDIT_FORM_TEMPLATE,
    } and previous_page.get("collection_name") != collection_name):
        ensure_table_settings_schema()
        with get_postgres_pool().connection() as conn:
            _assert_reference_source_not_in_use(conn, previous_page.get("collection_name"))

    data = {
        "id": page_id,
        "type": "page",
        "label": label,
        "name": name,
        "icon": str(icon or "description").strip() or "description",
        "page_source": page_source,
        "python_file": python_file,
        "collection_name": collection_name,
        "report_code": report_code,
        "folder_ids": selected_folder_ids,
        "sort_order": int(sort_order or 0),
        "updated_at": utc_now(),
    }
    data["created_at"] = utc_now()
    try:
        with get_postgres_pool().connection() as conn:
            from settings_versions import (
                begin_automatic_settings_version,
                finish_automatic_settings_version,
            )
            begin_automatic_settings_version(conn, actor_id)
            if require_existing and not conn.execute(
                "SELECT 1 FROM ui_menu WHERE id=%s AND type='page'", (page_id,)
            ).fetchone():
                raise ValueError("Страница не найдена.")
            _pg_save_page(conn, data)
            if not is_new and page_source != PAGE_SOURCE_CHARTS:
                conn.execute("DELETE FROM ui_chart_settings WHERE page_id=%s", (page_id,))
            if previous_page and previous_page.get("page_source") in {
                PAGE_SOURCE_TABLE_TEMPLATE, PAGE_SOURCE_TABLE_EDIT_TEMPLATE,
                PAGE_SOURCE_TABLE_EDIT_FORM_TEMPLATE,
            }:
                old_collection = previous_page.get("collection_name")
                old_key = f"{previous_page.get('name')}:{old_collection}"
                if old_key != f"{name}:{collection_name}":
                    conn.execute("DELETE FROM ui_table_settings WHERE settings_key=%s", (old_key,))
                    _sync_reference_schema(conn, old_collection)
            finish_automatic_settings_version(
                conn, actor_id, f"{'Создана' if is_new else 'Изменена'} страница «{label}»")
    except pg_errors.UniqueViolation as error:
        raise ValueError(f"Страница с name «{name}» уже существует.") from error
    write_action_log(actor_id, "create" if is_new else "update", "page", page_id, label, details=name)
    return page_id


def delete_folder(folder_id, *, actor_id=None):
    """Удаляет папку, не удаляя её страницы и вложенные папки.

    Страницы отвязываются от удаляемой папки, дочерние папки переносятся в
    корень меню. Это защищает содержимое от случайного каскадного удаления.
    """
    folder_id = str(folder_id)
    folder = get_menu_item(folder_id)
    if not folder:
        return False
    with get_postgres_pool().connection() as conn:
        from settings_versions import (
            begin_automatic_settings_version,
            finish_automatic_settings_version,
        )
        begin_automatic_settings_version(conn, actor_id)
        if not conn.execute("SELECT 1 FROM ui_menu WHERE id=%s AND type='folder'",
                            (folder_id,)).fetchone():
            conn.rollback()
            return False
        deleted = _pg_delete_folder(conn, folder_id, utc_now())
        if deleted:
            finish_automatic_settings_version(conn, actor_id, f"Удалена папка «{folder['label']}»")
    if deleted:
        write_action_log(actor_id, "delete", "folder", folder_id, folder.get("label", "") if folder else "")
    return bool(deleted)


def delete_page(page_id, *, actor_id=None, delete_table=False):
    page_id = str(page_id)
    page = get_menu_item(page_id)
    table_page_sources = {
        PAGE_SOURCE_TABLE_TEMPLATE,
        PAGE_SOURCE_TABLE_EDIT_TEMPLATE,
        PAGE_SOURCE_TABLE_EDIT_FORM_TEMPLATE,
    }
    is_table_page = bool(page and page.get("page_source") in table_page_sources)
    if not page:
        return False
    if delete_table and not is_table_page:
        raise ValueError("Удаление таблицы доступно только для шаблонной страницы таблицы.")
    ensure_table_settings_schema()
    with get_postgres_pool().connection() as conn:
        from settings_versions import (
            begin_automatic_settings_version,
            finish_automatic_settings_version,
        )
        begin_automatic_settings_version(conn, actor_id)
        if not conn.execute("SELECT 1 FROM ui_menu WHERE id=%s AND type='page'",
                            (page_id,)).fetchone():
            conn.rollback()
            return False
        if is_table_page:
            _assert_reference_source_not_in_use(conn, page.get("collection_name"))
            if delete_table:
                other_page = conn.execute("""SELECT label FROM ui_menu
                    WHERE type='page' AND id<>%s AND collection_name=%s
                    AND page_source IN (%s, %s, %s) LIMIT 1""", (
                        page_id, page["collection_name"],
                        PAGE_SOURCE_TABLE_TEMPLATE,
                        PAGE_SOURCE_TABLE_EDIT_TEMPLATE,
                        PAGE_SOURCE_TABLE_EDIT_FORM_TEMPLATE,
                    )).fetchone()
                if other_page:
                    raise ValueError(
                        f"Таблица {page['collection_name']} используется страницей "
                        f"«{other_page[0]}». Сначала удалите или перенастройте эту страницу."
                    )
        deleted = _pg_delete_page(conn, page_id, utc_now())
        if deleted and is_table_page:
            collection_name = page.get("collection_name")
            conn.execute("DELETE FROM ui_table_settings WHERE settings_key=%s",
                         (f"{page.get('name')}:{collection_name}",))
            _sync_reference_schema(conn, collection_name)
            if delete_table:
                conn.execute(sql.SQL("DROP TABLE {}").format(
                    sql.Identifier(_work_table_name(collection_name))))
        if deleted:
            finish_automatic_settings_version(conn, actor_id, f"Удалена страница «{page['label']}»")
    if deleted:
        write_action_log(
            actor_id, "delete", "page", page_id,
            page.get("label", "") if page else "",
            collection_name=page["collection_name"] if delete_table else "",
            details=(
                f"Удалена таблица PostgreSQL {_work_table_name(page['collection_name'])}"
                if delete_table else ""
            ),
        )
    return bool(deleted)


def list_groups():
    with get_postgres_pool().connection() as conn:
        return _pg_list_groups(conn)


def build_unique_options(documents, label_field="name"):
    """Строит уникальные подписи для списков выбора документов.

    При одинаковых значениях поля подписи добавляется внутренний ``id``.
    Функция не зависит от интерфейса и может использоваться страницами
    пользователей, групп и другими разделами приложения.
    """
    counts = {}
    for document in documents:
        label = str(document.get(label_field, "Без названия"))
        counts[label] = counts.get(label, 0) + 1

    options = {}
    for document in documents:
        label = str(document.get(label_field, "Без названия"))
        if counts[label] > 1:
            label = f"{label} · {document['id']}"
        options[label] = document["id"]
    return options


def get_group(group_id):
    with get_postgres_pool().connection() as conn:
        return _pg_get_group(conn, group_id)


def save_group(group_id, name, page_ids=None, page_edit_permissions=None, *, actor_id=None):
    name = str(name or "").strip()
    if not name:
        raise ValueError("Укажите наименование группы.")

    is_new = not group_id
    group_id = str(group_id or new_id())
    existing = get_group(group_id)
    if existing and existing.get("is_admin"):
        raise ValueError("Системную группу «Администратор» изменять нельзя.")

    valid_page_ids = {page["id"] for page in list_pages()}
    selected_page_ids = []
    for page_id in page_ids or []:
        page_id = str(page_id)
        if page_id in valid_page_ids and page_id not in selected_page_ids:
            selected_page_ids.append(page_id)

    selected_page_id_set = set(selected_page_ids)
    normalized_edit_permissions = []
    seen_edit_page_ids = set()
    for permission in page_edit_permissions or []:
        if not isinstance(permission, dict):
            continue
        page_id = str(permission.get("page_id", ""))
        if page_id not in selected_page_id_set or page_id in seen_edit_page_ids:
            continue
        requested_actions = set(permission.get("actions", []) or [])
        actions = [action for action in EDIT_ACTIONS if action in requested_actions]
        if actions:
            normalized_edit_permissions.append(
                {"page_id": page_id, "actions": actions}
            )
            seen_edit_page_ids.add(page_id)

    data = {
        "id": group_id,
        "name": name,
        "type": "user",
        "is_admin": False,
        "page_ids": selected_page_ids,
        "page_edit_permissions": normalized_edit_permissions,
        "updated_at": utc_now(),
    }
    data["created_at"] = utc_now()
    with get_postgres_pool().connection() as conn:
        _pg_save_group(conn, data)
    write_action_log(actor_id, "create" if is_new else "update", "group", group_id, name)
    return group_id


def delete_group(group_id):
    group_id = str(group_id)
    group = get_group(group_id)
    if not group:
        return
    if group.get("is_admin") or group.get("code") == "administrator":
        raise ValueError("Системную группу «Администратор» удалять нельзя.")

    with get_postgres_pool().connection() as conn:
        _pg_delete_group(conn, group_id, utc_now())


def list_users():
    with get_postgres_pool().connection() as conn:
        return _pg_list_users(conn)


def get_user(user_id):
    with get_postgres_pool().connection() as conn:
        return _pg_get_user(conn, user_id)


def _group_ids_from_user(user):
    if not user:
        return []
    return list(user.get("group_ids", user.get("roles", [])) or [])


def _admin_group_ids():
    return {group["id"] for group in list_groups()
            if group.get("is_admin") or group.get("code") == "administrator"}


def _user_document_is_admin(user):
    return bool(set(_group_ids_from_user(user)) & _admin_group_ids())


def _has_other_active_admin(excluded_user_id):
    admin_ids = list(_admin_group_ids())
    if not admin_ids:
        return False
    with get_postgres_pool().connection() as conn:
        return bool(conn.execute("""SELECT 1 FROM ui_users u JOIN ui_user_groups ug ON ug.user_id=u.id
            WHERE u.id<>%s AND u.active AND ug.group_id=ANY(%s) LIMIT 1""",
            (str(excluded_user_id), admin_ids)).fetchone())


def save_user(
    user_id,
    name,
    username,
    email="",
    group_ids=None,
    active=True,
    create=False,
    password=None,
    actor_id=None,
):
    user_id = str(user_id or "").strip()
    name = str(name or "").strip()
    username = str(username or "").strip()
    if not user_id:
        raise ValueError("Укажите ID пользователя.")
    if not name:
        raise ValueError("Укажите имя пользователя.")
    if not username:
        raise ValueError("Укажите логин пользователя.")

    existing = get_user(user_id)
    if create and existing:
        raise ValueError("Пользователь с таким ID уже существует.")
    if not create and not existing:
        raise ValueError("Пользователь не найден.")
    if create and not password:
        raise ValueError("Укажите пароль нового пользователя.")

    with get_postgres_pool().connection() as conn:
        duplicate = conn.execute("SELECT 1 FROM ui_users WHERE username=%s AND id<>%s",
                                 (username, user_id)).fetchone()
    if duplicate:
        raise ValueError("Пользователь с таким логином уже существует.")

    valid_group_ids = {group["id"] for group in list_groups()}
    selected_group_ids = []
    for group_id in group_ids or []:
        group_id = str(group_id)
        if group_id in valid_group_ids and group_id not in selected_group_ids:
            selected_group_ids.append(group_id)

    future_user = {
        "group_ids": selected_group_ids,
        "active": bool(active),
    }
    if (
        existing
        and existing.get("active")
        and _user_document_is_admin(existing)
        and (not future_user["active"] or not _user_document_is_admin(future_user))
        and not _has_other_active_admin(user_id)
    ):
        raise ValueError("Нельзя отключить или лишить прав последнего администратора.")

    data = {
        "id": user_id,
        "name": name,
        "username": username,
        "email": str(email or "").strip(),
        "group_ids": selected_group_ids,
        "active": bool(active),
    }
    if existing:
        previous_data = {
            "id": existing.get("id"),
            "name": existing.get("name", ""),
            "username": existing.get("username", ""),
            "email": existing.get("email", ""),
            "group_ids": list(
                existing.get("group_ids", existing.get("roles", [])) or []
            ),
            "active": bool(existing.get("active", False)),
        }
        if not password and data == previous_data:
            return user_id
        data["updated_at"] = datetime.now()
    if password:
        data["password_hash"] = hash_password(password)
    data["created_at"] = datetime.now()
    data["updated_at"] = data.get("updated_at", datetime.now())
    try:
        with get_postgres_pool().connection() as conn:
            _pg_save_user(conn, data, create)
    except pg_errors.UniqueViolation as error:
        raise ValueError("Пользователь с таким ID или логином уже существует.") from error
    write_action_log(actor_id, "create" if create else "update", "user", user_id, name)
    return user_id


def delete_user(user_id):
    user_id = str(user_id)
    existing = get_user(user_id)
    if not existing:
        return
    if (
        existing.get("active")
        and _user_document_is_admin(existing)
        and not _has_other_active_admin(user_id)
    ):
        raise ValueError("Нельзя удалить последнего активного администратора.")
    with get_postgres_pool().connection() as conn:
        _pg_delete_user(conn, user_id)


def get_user_access(user_id):
    """Возвращает пользователя и объединённые права всех его групп."""
    user = get_user(user_id)
    if not user or not user.get("active", False):
        return {
            "user": user,
            "groups": [],
            "is_admin": False,
            "page_ids": set(),
            "page_permissions": {},
        }

    return {"user": user, **get_group_access(_group_ids_from_user(user))}


def get_group_access(group_ids):
    """Возвращает объединённые права групп для интерфейса и API."""
    group_ids = set(group_ids or [])
    groups = [group for group in list_groups() if group["id"] in group_ids]
    is_admin = any(
        group.get("is_admin") or group.get("code") == "administrator"
        for group in groups
    )
    page_ids = set()
    page_permissions = {}
    if is_admin:
        page_ids = {page["id"] for page in list_pages()}
        page_permissions = {
            page_id: set(EDIT_ACTIONS) for page_id in page_ids
        }
    else:
        for group in groups:
            page_ids.update(group.get("page_ids", []) or [])
        for group in groups:
            group_page_ids = set(group.get("page_ids", []) or [])
            for permission in group.get("page_edit_permissions", []) or []:
                page_id = str(permission.get("page_id", ""))
                if page_id not in group_page_ids:
                    continue
                allowed_actions = {
                    action
                    for action in permission.get("actions", []) or []
                    if action in EDIT_ACTIONS
                }
                if allowed_actions:
                    page_permissions.setdefault(page_id, set()).update(allowed_actions)

    return {
        "groups": groups,
        "is_admin": bool(is_admin),
        "page_ids": page_ids,
        "page_permissions": page_permissions,
    }
