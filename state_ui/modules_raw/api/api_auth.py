# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Авторизация API-записей и проверка их групп."""

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .api_tokens import resolve_api_token
from app_db import get_group_access


bearer = HTTPBearer(auto_error=False)


def require_api_account(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
):
    """Авторизует только отдельную API-учётную запись."""
    account = resolve_api_token(credentials.credentials) if credentials else None
    if account is None:
        raise HTTPException(
            status_code=401,
            detail="Недействительный или просроченный API-токен.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return account


def require_admin_account(account=Depends(require_api_account)):
    """Разрешает управление меню группе «Администратор»."""
    if not get_group_access(account["group_ids"])["is_admin"]:
        raise HTTPException(status_code=403, detail="Недостаточно прав.")
    return account


def api_actor_id(account):
    """Отличает API-записи от пользователей интерфейса в журнале действий."""
    return f"api:{account['id']}"
