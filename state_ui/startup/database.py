# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Подготовка PostgreSQL и одноразовое создание администратора."""

from datetime import datetime
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
from psycopg import sql

from app_db import (
    PAGE_SOURCE_CUSTOM,
    _pg_save_folder,
    _pg_save_group,
    _pg_save_page,
    _pg_save_user,
    get_postgres_pool,
    postgres_connection_settings,
    prepare_table_settings_schema,
    utc_now,
)
from optional_modules import load_optional_submodule
from password_utils import hash_password
from report_postgres import create_report_snapshots_schema
from settings.config import OPTIONAL_MODULES
from settings_versions import ensure_versions_schema
from settings_theme_page import ensure_theme_schema

from .tutorial import seed_tutorial, seed_tutorial_rows


SCHEMA_VERSION = 3
CORE_COLUMNS = {
    "ui_users": "id name username email password_hash active last_login_at created_at updated_at",
    "ui_groups": "id name code type is_admin created_at updated_at",
    "ui_menu": ("id type label name icon parent_id sort_order page_source python_file "
                "collection_name report_code created_at updated_at"),
    "ui_user_groups": "user_id group_id position",
    "ui_page_folders": "page_id folder_id position",
    "ui_group_pages": "group_id page_id position permission_position can_create can_update can_delete",
    "ui_log_info": "_id occurred_at user_id action object_type object_id object_name collection_name details",
}
CORE_SETTINGS_TABLES = (
    "ui_table_settings", "ui_table_columns", "ui_table_filters", "ui_table_row_formatting",
    "ui_table_javascript", "ui_work_references", "ui_saved_reports", "ui_settings_versions",
)


class StartupError(RuntimeError):
    """Причина, по которой нельзя запустить приложение."""


class SetupCompleted(StartupError):
    """Администратор уже задал пароль."""


def _connect_target(*, create=False):
    params = postgres_connection_settings()
    database = params["dbname"]
    try:
        return psycopg.connect(**params)
    except psycopg.OperationalError as target_error:
        if database == "postgres":
            raise
        # libpq может вернуть ошибку подключения без кода SQLSTATE.
        with psycopg.connect(**(params | {"dbname": "postgres"}), autocommit=True) as admin:
            exists = "SELECT EXISTS (SELECT 1 FROM pg_database WHERE datname = %s)"
            if admin.execute(exists, (database,)).fetchone()[0]:
                raise target_error
            if not create:
                return None
            try:
                admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
            except psycopg.Error:
                if not admin.execute(exists, (database,)).fetchone()[0]:
                    raise
        return psycopg.connect(**params)


def _relation_exists(conn, name):
    return conn.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{name}",)).fetchone()[0]


def _public_schema_is_empty(conn):
    return not conn.execute("""
        SELECT EXISTS (
            SELECT 1 FROM pg_class WHERE relnamespace = 'public'::regnamespace
            UNION ALL
            SELECT 1 FROM pg_proc WHERE pronamespace = 'public'::regnamespace
            UNION ALL
            SELECT 1 FROM pg_type WHERE typnamespace = 'public'::regnamespace
            UNION ALL
            SELECT 1 FROM pg_extension WHERE extnamespace = 'public'::regnamespace
        )
    """).fetchone()[0]


def _check_core_schema(conn):
    columns = {}
    for table, column in conn.execute("""
        SELECT c.relname, a.attname FROM pg_class c
        JOIN pg_attribute a ON a.attrelid = c.oid
        WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p')
          AND c.relname = ANY(%s) AND a.attnum > 0 AND NOT a.attisdropped
    """, (list(CORE_COLUMNS),)):
        columns.setdefault(table, set()).add(column)
    for table, required in CORE_COLUMNS.items():
        missing = set(required.split()) - columns.get(table, set())
        if missing:
            raise StartupError(f"Неполная схема PostgreSQL. В {table} отсутствуют поля: {', '.join(sorted(missing))}.")


def _read_installation(conn, *, lock=False):
    query = "SELECT installation_id, schema_version, completed_at FROM public.ui_installation WHERE id = 1"
    row = conn.execute(query + (" FOR UPDATE" if lock else "")).fetchone()
    if row is None:
        raise StartupError("В ui_installation отсутствует запись установки.")
    installation_id, version, completed_at = row
    if (
        not isinstance(installation_id, UUID)
        or (completed_at is not None and not isinstance(completed_at, datetime))
    ):
        raise StartupError("Повреждена запись в ui_installation.")
    if version not in (1, 2, SCHEMA_VERSION):
        raise StartupError(f"Неподдерживаемая версия схемы PostgreSQL: {version}.")
    return installation_id, version, completed_at


def _check_pending_installation(conn):
    if conn.execute("SELECT EXISTS (SELECT 1 FROM ui_users)").fetchone()[0]:
        raise StartupError("Установка не завершена, но в базе уже есть пользователи.")
    if not conn.execute("""SELECT EXISTS (
        SELECT 1 FROM ui_groups WHERE id = 'administrator' AND is_admin
    )""").fetchone()[0]:
        raise StartupError("В новой установке отсутствует системная группа администратора.")


def _seed_new_installation(conn):
    now = utc_now()
    _pg_save_group(conn, {
        "id": "administrator", "name": "Администратор", "code": "administrator",
        "type": "system", "is_admin": True, "page_ids": [], "page_edit_permissions": [],
        "created_at": now, "updated_at": None,
    })
    _pg_save_folder(conn, {
        "id": "examples", "label": "Примеры", "icon": "folder", "parent_id": None,
        "sort_order": 10, "created_at": now, "updated_at": None,
    })
    _pg_save_page(conn, {
        "id": "example_page", "label": "Пример страницы", "name": "primer_stranitsy",
        "icon": "dashboard", "page_source": PAGE_SOURCE_CUSTOM, "python_file": "example_page.py",
        "collection_name": "", "report_code": "", "folder_ids": ["examples"], "sort_order": 10,
        "created_at": now, "updated_at": None,
    })


def _adopt_or_create_installation(conn):
    is_empty = _public_schema_is_empty(conn)
    if is_empty:
        schema = Path(__file__).with_name("postgres_schema.sql").read_text(encoding="utf-8")
        conn.execute(schema)
        _seed_new_installation(conn)
    else:
        _check_core_schema(conn)
        has_admin = conn.execute("""SELECT EXISTS (
            SELECT 1 FROM ui_users u JOIN ui_user_groups ug ON ug.user_id = u.id
            JOIN ui_groups g ON g.id = ug.group_id
            WHERE u.active AND NULLIF(u.password_hash, '') IS NOT NULL
              AND (g.is_admin OR g.code = 'administrator')
        )""").fetchone()[0]
        if not has_admin:
            raise StartupError("В действующей базе отсутствует активный администратор с паролем.")

    conn.execute("""CREATE TABLE ui_installation (
        id integer PRIMARY KEY CHECK (id = 1),
        installation_id uuid NOT NULL,
        schema_version integer NOT NULL,
        completed_at timestamptz
    )""")
    installation_id = uuid4()
    completed_at = None if is_empty else utc_now()
    conn.execute("""INSERT INTO ui_installation VALUES (1, %s, %s, %s)""",
                 (installation_id, SCHEMA_VERSION, completed_at))
    return installation_id, completed_at


def prepare_installation():
    """Создаёт базу и устанавливает начальную схему до запуска Panel."""
    database = postgres_connection_settings()["dbname"]
    stage = "подключение или создание базы"
    try:
        with _connect_target(create=True) as conn:
            stage = "подготовка схемы"
            conn.execute("SELECT pg_advisory_xact_lock(872130, 3)")
            versioned = _relation_exists(conn, "ui_installation")
            if versioned:
                installation_id, version, completed_at = _read_installation(conn, lock=True)
                installation = installation_id, completed_at
                _check_core_schema(conn)
                for table in CORE_SETTINGS_TABLES:
                    if not _relation_exists(conn, table):
                        raise StartupError(f"В схеме PostgreSQL отсутствует таблица {table}.")
                if version == 1:
                    seed_tutorial_rows(conn)
                if version < SCHEMA_VERSION:
                    ensure_theme_schema(conn)
                    conn.execute("UPDATE ui_installation SET schema_version=%s WHERE id=1", (SCHEMA_VERSION,))
            else:
                installation = _adopt_or_create_installation(conn)
                prepare_table_settings_schema(conn)
                create_report_snapshots_schema(conn)
                ensure_versions_schema(conn)
                ensure_theme_schema(conn)
                if installation[1] is None:
                    seed_tutorial(conn)
            if installation[1] is None:
                _check_pending_installation(conn)
            if OPTIONAL_MODULES.get("api") and not all(
                _relation_exists(conn, table) for table in ("ui_api_accounts", "ui_api_account_groups")
            ):
                load_optional_submodule("api", "api_tokens").create_api_schema(conn)
            if OPTIONAL_MODULES.get("charts") and not _relation_exists(conn, "ui_chart_settings"):
                load_optional_submodule("charts", "chart_settings_pg").ensure_chart_settings_schema(conn)
            return installation
    except StartupError as error:
        raise StartupError(f"PostgreSQL, база «{database}», этап «{stage}»: {error}") from error
    except psycopg.Error as error:
        reason = error.diag.message_primary or str(error).partition("\n")[0] or type(error).__name__
        raise StartupError(f"PostgreSQL, база «{database}», этап «{stage}»: {reason}") from error


def setup_pending():
    with get_postgres_pool().connection() as conn:
        return _read_installation(conn)[2] is None


def session_user_is_active(user_id):
    """Проверяет, что установка завершена и пользователь сессии активен."""
    with get_postgres_pool().connection() as conn:
        return conn.execute("""SELECT EXISTS (
            SELECT 1 FROM public.ui_installation i
            WHERE i.id = 1 AND i.completed_at IS NOT NULL
              AND EXISTS (SELECT 1 FROM ui_users WHERE id = %s AND active)
        )""", (user_id,)).fetchone()[0]


def save_first_admin(password):
    if not password.strip():
        raise ValueError("Введите пароль администратора.")
    password_hash = hash_password(password)
    with get_postgres_pool().connection() as conn:
        if _read_installation(conn, lock=True)[2] is not None:
            raise SetupCompleted("Настройка уже завершена.")
        _check_pending_installation(conn)
        _pg_save_user(conn, {
            "id": "admin", "username": "admin", "name": "Администратор", "email": "",
            "password_hash": password_hash, "active": True,
            "created_at": datetime.now(), "group_ids": ["administrator"],
        }, create=True)
        conn.execute("UPDATE public.ui_installation SET completed_at = now() WHERE id = 1")


def installation_ready_for_api():
    conn = _connect_target()
    if conn is None:
        return False
    with conn:
        if not _relation_exists(conn, "ui_installation"):
            return False
        _, version, completed_at = _read_installation(conn)
        return version == SCHEMA_VERSION and completed_at is not None
