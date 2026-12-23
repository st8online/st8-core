# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""HTTP API для папок и шаблонных страниц меню."""

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .api_auth import api_actor_id, require_admin_account
from app_db import (
    PAGE_SOURCE_TABLE_EDIT_FORM_TEMPLATE,
    PAGE_SOURCE_TABLE_EDIT_TEMPLATE,
    PAGE_SOURCE_TABLE_TEMPLATE,
    delete_folder,
    delete_page,
    get_menu_item,
    list_folders,
    list_pages,
    save_folder,
    save_page,
)


router = APIRouter(prefix="/api/v1/menu", tags=["Меню"])
TablePageSource = Literal[
    "table_template", "table_edit_template", "table_edit_form_template"
]
TABLE_PAGE_SOURCES = {
    PAGE_SOURCE_TABLE_TEMPLATE,
    PAGE_SOURCE_TABLE_EDIT_TEMPLATE,
    PAGE_SOURCE_TABLE_EDIT_FORM_TEMPLATE,
}


class ApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FolderCreate(ApiModel):
    label: str = Field(min_length=1, description="Название папки в меню")
    icon: str = "folder"
    parent_id: str | None = None
    sort_order: int = 10


class FolderPatch(ApiModel):
    label: str | None = None
    icon: str | None = None
    parent_id: str | None = None
    sort_order: int | None = None

    @model_validator(mode="after")
    def check_nulls(self):
        for field in self.model_fields_set - {"parent_id"}:
            if getattr(self, field) is None:
                raise ValueError(f"Поле {field} нельзя обнулить.")
        return self


class FolderView(BaseModel):
    id: str
    label: str
    icon: str
    parent_id: str | None
    sort_order: int
    created_at: datetime | None
    updated_at: datetime | None


class FolderDeleteResult(BaseModel):
    id: str
    deleted: bool
    pages_preserved: bool
    child_folders_moved_to_root: bool


class PageCreate(ApiModel):
    label: str = Field(min_length=1, description="Название страницы в меню")
    name: str = Field(min_length=1, description="Уникальный name страницы для URL")
    page_source: TablePageSource
    collection_name: str = Field(min_length=1, description="Имя таблицы PostgreSQL без work_")
    icon: str = "description"
    folder_ids: list[str] = Field(default_factory=list)
    sort_order: int = 10


class PagePatch(ApiModel):
    label: str | None = None
    name: str | None = None
    page_source: TablePageSource | None = None
    collection_name: str | None = None
    icon: str | None = None
    folder_ids: list[str] | None = None
    sort_order: int | None = None

    @model_validator(mode="after")
    def check_nulls(self):
        for field in self.model_fields_set:
            if getattr(self, field) is None:
                raise ValueError(f"Поле {field} нельзя обнулить.")
        return self


class PageView(BaseModel):
    id: str
    label: str
    name: str
    page_source: str
    collection_name: str
    icon: str
    folder_ids: list[str]
    sort_order: int
    created_at: datetime | None
    updated_at: datetime | None


class PageDeleteResult(BaseModel):
    id: str
    deleted: bool
    table_deleted: bool


def _folder_or_404(folder_id):
    item = get_menu_item(folder_id)
    if not item or item.get("type") != "folder":
        raise HTTPException(status_code=404, detail="Папка не найдена.")
    return item


def _page_or_404(page_id):
    item = get_menu_item(page_id)
    if not item or item.get("type") != "page":
        raise HTTPException(status_code=404, detail="Страница не найдена.")
    return item


def _validate_folder_ids(folder_ids):
    if folder_ids is None:
        raise HTTPException(status_code=400, detail="Укажите список папок.")
    available = {folder["id"] for folder in list_folders()}
    unknown = set(folder_ids) - available
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=f"Папки не найдены: {', '.join(sorted(unknown))}.",
        )


def _domain_error(error):
    message = str(error)
    status = 404 if message in {"Папка не найдена.", "Страница не найдена."} else 400
    return HTTPException(status_code=status, detail=message)


@router.get("/folders", response_model=list[FolderView])
def get_folders(_account=Depends(require_admin_account)):
    """Возвращает все папки меню для администратора."""
    return list_folders()


@router.get("/folders/{folder_id}", response_model=FolderView)
def get_folder(folder_id: str, _account=Depends(require_admin_account)):
    """Возвращает папку по ID."""
    return _folder_or_404(folder_id)


@router.post("/folders", response_model=FolderView, status_code=201)
def create_folder(data: FolderCreate, account=Depends(require_admin_account)):
    """Создаёт папку меню."""
    try:
        folder_id = save_folder(
            None, data.label, data.icon, data.parent_id, data.sort_order,
            actor_id=api_actor_id(account),
        )
    except ValueError as error:
        raise _domain_error(error) from error
    return _folder_or_404(folder_id)


@router.patch("/folders/{folder_id}", response_model=FolderView)
def update_folder(folder_id: str, data: FolderPatch,
                  account=Depends(require_admin_account)):
    """Изменяет указанные поля папки."""
    current = _folder_or_404(folder_id)
    changes = data.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=400, detail="Укажите поля для изменения.")
    values = {**current, **changes}
    try:
        save_folder(
            folder_id, values["label"], values["icon"], values["parent_id"],
            values["sort_order"], actor_id=api_actor_id(account),
            require_existing=True,
        )
    except ValueError as error:
        raise _domain_error(error) from error
    return _folder_or_404(folder_id)


@router.delete("/folders/{folder_id}", response_model=FolderDeleteResult)
def remove_folder(folder_id: str, account=Depends(require_admin_account)):
    """Удаляет папку; страницы остаются, дочерние папки переходят в корень."""
    _folder_or_404(folder_id)
    if not delete_folder(folder_id, actor_id=api_actor_id(account)):
        raise HTTPException(status_code=404, detail="Папка не найдена.")
    return {
        "id": folder_id,
        "deleted": True,
        "pages_preserved": True,
        "child_folders_moved_to_root": True,
    }


@router.get("/pages", response_model=list[PageView])
def get_pages(_account=Depends(require_admin_account)):
    """Возвращает все страницы меню для администратора."""
    return list_pages()


@router.get("/pages/{page_id}", response_model=PageView)
def get_page(page_id: str, _account=Depends(require_admin_account)):
    """Возвращает страницу по ID."""
    return _page_or_404(page_id)


@router.post("/pages", response_model=PageView, status_code=201)
def create_page(data: PageCreate, account=Depends(require_admin_account)):
    """Создаёт страницу по одному из трёх табличных шаблонов."""
    _validate_folder_ids(data.folder_ids)
    try:
        page_id = save_page(
            None, data.label, data.name, "", data.icon, data.folder_ids,
            data.sort_order, page_source=data.page_source,
            collection_name=data.collection_name, actor_id=api_actor_id(account),
        )
    except ValueError as error:
        raise _domain_error(error) from error
    return _page_or_404(page_id)


@router.patch("/pages/{page_id}", response_model=PageView)
def update_page(page_id: str, data: PagePatch,
                account=Depends(require_admin_account)):
    """Изменяет страницу; источник и таблицу можно менять у трёх табличных шаблонов."""
    current = _page_or_404(page_id)
    changes = data.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=400, detail="Укажите поля для изменения.")
    if current.get("page_source") not in TABLE_PAGE_SOURCES and (
        "page_source" in changes or "collection_name" in changes
    ):
        raise HTTPException(
            status_code=400,
            detail="Источник и таблицу этой страницы нельзя менять через API.",
        )
    values = {**current, **changes}
    if current.get("page_source") in TABLE_PAGE_SOURCES and values["page_source"] not in TABLE_PAGE_SOURCES:
        raise HTTPException(status_code=400, detail="Тип страницы не поддерживается API.")
    _validate_folder_ids(values["folder_ids"])
    try:
        save_page(
            page_id, values["label"], values["name"],
            current.get("python_file") or "", values["icon"],
            values["folder_ids"], values["sort_order"],
            page_source=values["page_source"],
            collection_name=values["collection_name"],
            report_code=current.get("report_code"),
            actor_id=api_actor_id(account), require_existing=True,
        )
    except ValueError as error:
        raise _domain_error(error) from error
    return _page_or_404(page_id)


@router.delete("/pages/{page_id}", response_model=PageDeleteResult)
def remove_page(page_id: str, account=Depends(require_admin_account)):
    """Удаляет страницу из интерфейса, сохраняя физическую таблицу и данные."""
    _page_or_404(page_id)
    try:
        deleted = delete_page(
            page_id, actor_id=api_actor_id(account), delete_table=False
        )
    except ValueError as error:
        raise _domain_error(error) from error
    if not deleted:
        raise HTTPException(status_code=404, detail="Страница не найдена.")
    return {"id": page_id, "deleted": True, "table_deleted": False}
