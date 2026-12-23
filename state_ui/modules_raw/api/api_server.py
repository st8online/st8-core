# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Отдельный HTTP API-сервер: python api_server.py."""

from contextlib import asynccontextmanager
import os
from typing import Literal

from fastapi import Depends, FastAPI, Response
from pydantic import BaseModel

from .api_auth import require_api_account
from .api_calculations import router as calculations_router
from .api_columns import router as columns_router
from .api_data import router as data_router
from .api_filters import router as filters_router
from .api_menu import router as menu_router
from .api_row_formatting import router as row_formatting_router
from .api_table_options import router as table_options_router
from .api_tokens import api_permissions, create_api_schema
from app_db import get_postgres_pool


@asynccontextmanager
async def lifespan(_app):
    """Проверяет схему API до приёма запросов."""
    with get_postgres_pool().connection() as conn:
        create_api_schema(conn)
    yield


app = FastAPI(title="СТЭЙТ API", version="1.0", lifespan=lifespan)
app.include_router(menu_router)
app.include_router(filters_router)
app.include_router(row_formatting_router)
app.include_router(calculations_router)
app.include_router(columns_router)
app.include_router(table_options_router)
app.include_router(data_router)


class ApiIdentity(BaseModel):
    id: str
    name: str


class PagePermission(BaseModel):
    id: str
    name: str
    label: str
    actions: list[Literal["view", "create", "update", "delete"]]


class MenuActions(BaseModel):
    folders: list[Literal["list", "read", "create", "update", "delete"]]
    pages: list[Literal["list", "read", "create", "update", "delete"]]


class PermissionsResponse(BaseModel):
    account: ApiIdentity
    groups: list[ApiIdentity]
    is_admin: bool
    can_create_pages: bool
    menu_actions: MenuActions
    pages: list[PagePermission]


@app.get("/api/v1/permissions", response_model=PermissionsResponse)
def get_permissions(response: Response, account=Depends(require_api_account)):
    """Возвращает страницы и действия, разрешённые группами API-записи."""
    response.headers["Cache-Control"] = "no-store"
    return api_permissions(account)

