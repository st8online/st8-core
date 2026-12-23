# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Общие проверки прав и ошибок методов данных страниц."""

from fastapi import Depends, HTTPException
from psycopg import DataError, IntegrityError

from .api_auth import require_api_account
from app_db import get_group_access


def require_page_action(action):
    """Проверяет действующие права API-записи при каждом запросе к странице."""
    def check(page_id: str, account=Depends(require_api_account)):
        access = get_group_access(account["group_ids"])
        if not access["is_admin"]:
            allowed = (page_id in access["page_ids"] if action == "view"
                       else action in access["page_permissions"].get(page_id, set()))
            if not allowed:
                raise HTTPException(status_code=403, detail="Недостаточно прав на страницу.")
        return account

    return check


def run_data_operation(operation, *args):
    """Преобразует ошибки хранилища в ответы HTTP API."""
    try:
        return operation(*args)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except IntegrityError as error:
        raise HTTPException(status_code=409, detail="Данные нарушают ограничения таблицы.") from error
    except DataError as error:
        raise HTTPException(status_code=400, detail="Некорректное значение для таблицы.") from error
