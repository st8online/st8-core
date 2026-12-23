# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""API-учётные записи и токены для доступа к внутреннему API."""

from datetime import timedelta
import hashlib
import secrets

from psycopg import errors as pg_errors
from psycopg.rows import dict_row

from app_db import get_group_access, get_postgres_pool, list_pages, utc_now, write_action_log


API_TOKEN_LIFETIMES = (30, 60, 90, None)
_ACCOUNT_COLUMNS = "id, name, active, validity_days, issued_at, expires_at, created_at, updated_at"


def create_api_schema(conn):
    """Создаёт таблицы API-учётных записей и связей с группами."""
    conn.execute("""CREATE TABLE IF NOT EXISTS ui_api_accounts (
        id text PRIMARY KEY,
        name text NOT NULL,
        token_hash text NOT NULL UNIQUE,
        active boolean NOT NULL DEFAULT true,
        validity_days integer CHECK (validity_days IN (30, 60, 90)),
        issued_at timestamp with time zone NOT NULL,
        expires_at timestamp with time zone,
        created_at timestamp with time zone NOT NULL,
        updated_at timestamp with time zone
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS ui_api_account_groups (
        account_id text NOT NULL REFERENCES ui_api_accounts(id) ON DELETE CASCADE,
        group_id text NOT NULL REFERENCES ui_groups(id) ON DELETE CASCADE,
        position integer NOT NULL,
        PRIMARY KEY (account_id, group_id)
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS ui_api_account_groups_group_idx ON ui_api_account_groups (group_id)")


def _account_groups(conn, accounts):
    by_id = {account["id"]: account for account in accounts}
    for account in accounts:
        account["group_ids"] = []
    if by_id:
        with conn.cursor(row_factory=dict_row) as cursor:
            links = cursor.execute("""SELECT account_id, group_id
                FROM ui_api_account_groups WHERE account_id = ANY(%s)
                ORDER BY account_id, position""", (list(by_id),)).fetchall()
        for link in links:
            account = by_id.get(link["account_id"])
            if account is not None:
                account["group_ids"].append(link["group_id"])
    return accounts


def list_api_accounts():
    """Возвращает API-учётные записи без хешей токенов."""
    with get_postgres_pool().connection() as conn:
        with conn.cursor(row_factory=dict_row) as cursor:
            accounts = cursor.execute(
                f"SELECT {_ACCOUNT_COLUMNS} FROM ui_api_accounts ORDER BY name, id"
            ).fetchall()
        return _account_groups(conn, accounts)


def get_api_account(account_id):
    with get_postgres_pool().connection() as conn:
        with conn.cursor(row_factory=dict_row) as cursor:
            accounts = cursor.execute(
                f"SELECT {_ACCOUNT_COLUMNS} FROM ui_api_accounts WHERE id=%s",
                (str(account_id),),
            ).fetchall()
        return _account_groups(conn, accounts)[0] if accounts else None


def _new_token():
    token = "stapi_" + secrets.token_urlsafe(32)
    return token, hashlib.sha256(token.encode("utf-8")).hexdigest()


def save_api_account(account_id, name, group_ids, active, validity_days, *,
                     create=False, rotate=False, actor_id=None):
    """Сохраняет запись и возвращает открытый токен только при его выдаче."""
    account_id = str(account_id or "").strip()
    name = str(name or "").strip()
    if not account_id:
        raise ValueError("Укажите ID API-записи.")
    if not name:
        raise ValueError("Укажите имя API-записи.")
    if validity_days not in API_TOKEN_LIFETIMES:
        raise ValueError("Выберите срок действия токена.")
    selected_group_ids = list(dict.fromkeys(str(value) for value in group_ids or []))
    if not selected_group_ids:
        raise ValueError("Выберите хотя бы одну группу.")

    now = utc_now()
    token = None
    try:
        with get_postgres_pool().connection() as conn:
            with conn.cursor(row_factory=dict_row) as cursor:
                valid_groups = cursor.execute(
                    "SELECT id FROM ui_groups WHERE id = ANY(%s)",
                    (selected_group_ids,),
                ).fetchall()
                if {row["id"] for row in valid_groups} != set(selected_group_ids):
                    raise ValueError("Одна из выбранных групп не найдена.")

                if create:
                    token, token_hash = _new_token()
                    issued_at = now
                    expires_at = issued_at + timedelta(days=validity_days) if validity_days else None
                    cursor.execute("""INSERT INTO ui_api_accounts
                        (id, name, token_hash, active, validity_days, issued_at, expires_at, created_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                        (account_id, name, token_hash, bool(active), validity_days,
                         issued_at, expires_at, now))
                else:
                    existing = cursor.execute(
                        "SELECT issued_at FROM ui_api_accounts WHERE id=%s FOR UPDATE",
                        (account_id,),
                    ).fetchone()
                    if existing is None:
                        raise ValueError("API-запись не найдена.")
                    issued_at = existing["issued_at"]
                    if rotate:
                        token, token_hash = _new_token()
                        issued_at = now
                        cursor.execute("""UPDATE ui_api_accounts SET token_hash=%s,
                            issued_at=%s WHERE id=%s""",
                            (token_hash, issued_at, account_id))
                    expires_at = issued_at + timedelta(days=validity_days) if validity_days else None
                    cursor.execute("""UPDATE ui_api_accounts SET name=%s, active=%s,
                        validity_days=%s, expires_at=%s, updated_at=%s WHERE id=%s""",
                        (name, bool(active), validity_days, expires_at, now, account_id))

                cursor.execute("DELETE FROM ui_api_account_groups WHERE account_id=%s", (account_id,))
                for position, group_id in enumerate(selected_group_ids):
                    cursor.execute("""INSERT INTO ui_api_account_groups
                        (account_id, group_id, position) VALUES (%s, %s, %s)""",
                        (account_id, group_id, position))
    except pg_errors.UniqueViolation as error:
        raise ValueError(f"API-запись с ID «{account_id}» уже существует.") from error

    write_action_log(actor_id, "create" if create else "update", "api_account",
                     account_id, name, details="Токен перевыпущен" if rotate else "")
    return account_id, token


def resolve_api_token(token):
    """Находит активную API-запись по токену и проверяет его срок."""
    if not isinstance(token, str) or not token.startswith("stapi_") or len(token) > 128:
        return None
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with get_postgres_pool().connection() as conn:
        with conn.cursor(row_factory=dict_row) as cursor:
            accounts = cursor.execute(f"""SELECT {_ACCOUNT_COLUMNS} FROM ui_api_accounts
                WHERE token_hash=%s AND active AND (expires_at IS NULL OR expires_at > %s)""",
                (token_hash, utc_now())).fetchall()
        return _account_groups(conn, accounts)[0] if accounts else None


def api_permissions(account):
    """Составляет доступные действия API-записи по её текущим группам."""
    access = get_group_access(account["group_ids"])
    pages = []
    for page in list_pages():
        if not access["is_admin"] and page["id"] not in access["page_ids"]:
            continue
        pages.append({
            "id": page["id"],
            "name": page["name"],
            "label": page["label"],
            "actions": ["view", *sorted(access["page_permissions"].get(page["id"], set()))],
        })
    return {
        "account": {"id": account["id"], "name": account["name"]},
        "groups": [{"id": group["id"], "name": group["name"]} for group in access["groups"]],
        "is_admin": access["is_admin"],
        "can_create_pages": access["is_admin"],
        "menu_actions": {
            "folders": ["list", "read", "create", "update", "delete"] if access["is_admin"] else [],
            "pages": ["list", "read", "create", "update", "delete"] if access["is_admin"] else [],
        },
        "pages": pages,
    }
