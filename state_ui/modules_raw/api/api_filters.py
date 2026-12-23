# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""HTTP API настройки фильтров табличных страниц."""

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .api_auth import api_actor_id, require_admin_account
from app_db import page_filter_settings


router = APIRouter(prefix="/api/v1/pages", tags=["Фильтры страниц"])
FilterType = Literal["period", "date_range", "amount", "text", "lookup", "bool"]


class ApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LookupSource(ApiModel):
    table: str = Field(min_length=1)
    sid: str = Field(alias="_sid", min_length=1)
    name: str = Field(min_length=1)
    filtr: dict[str, Any] | None = None


class FilterSpec(ApiModel):
    type: FilterType
    field: str = Field(min_length=1, description="Поле таблицы страницы")
    title: str | None = Field(default=None, description="Название фильтра; по умолчанию имя поля")
    type_format: str | None = None
    calendar_views: list[Literal["year", "month", "day"]] | None = None
    current_date: bool | None = None
    exact: bool | None = None
    multiple: bool | None = None
    unique: bool | None = None
    collection: LookupSource | list[LookupSource] | None = None

    @model_validator(mode="after")
    def check_values(self):
        if not self.field.strip() or (self.title is not None and not self.title.strip()):
            raise ValueError("Поле и название фильтра не могут быть пустыми.")
        return self


class FilterPatch(ApiModel):
    type: FilterType | None = None
    field: str | None = None
    title: str | None = None
    type_format: str | None = None
    calendar_views: list[Literal["year", "month", "day"]] | None = None
    current_date: bool | None = None
    exact: bool | None = None
    multiple: bool | None = None
    unique: bool | None = None
    collection: LookupSource | list[LookupSource] | None = None

    @model_validator(mode="after")
    def check_values(self):
        for field in self.model_fields_set:
            if getattr(self, field) is None:
                raise ValueError(f"Поле {field} нельзя обнулить.")
        return self


class FilterOrder(ApiModel):
    fields: list[str] = Field(description="Все поля фильтров в новом порядке")


class FilterList(BaseModel):
    page_id: str
    filters: list[FilterSpec]


def _result(page_id, mutation=None, account=None):
    try:
        filters = page_filter_settings(
            page_id, mutation,
            actor_id=api_actor_id(account) if mutation is not None else None,
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return {"page_id": page_id, "filters": filters}


@router.get("/{page_id}/filters", response_model=FilterList, response_model_exclude_none=True)
def list_filters(page_id: str, account=Depends(require_admin_account)):
    """Возвращает фильтры страницы в порядке отображения."""
    return _result(page_id, account=account)


@router.post("/{page_id}/filters", response_model=FilterList,
             response_model_exclude_none=True, status_code=201)
def add_filter(page_id: str, data: FilterSpec, account=Depends(require_admin_account)):
    """Добавляет фильтр для существующего поля таблицы."""
    def mutation(filters, _schema_columns):
        if any(item["field"] == data.field for item in filters):
            raise ValueError(f"Фильтр для поля {data.field} уже существует.")
        return [*filters, data.model_dump(exclude_none=True, by_alias=True)]

    return _result(page_id, mutation, account)


@router.patch("/{page_id}/filters/{field}", response_model=FilterList,
              response_model_exclude_none=True)
def edit_filter(page_id: str, field: str, data: FilterPatch,
                account=Depends(require_admin_account)):
    """Меняет указанные свойства фильтра, сохраняя остальные."""
    changes = data.model_dump(exclude_unset=True, exclude_none=True, by_alias=True)
    if not changes:
        raise HTTPException(status_code=400, detail="Укажите свойства для изменения.")

    def mutation(filters, _schema_columns):
        index = next((i for i, item in enumerate(filters) if item["field"] == field), None)
        if index is None:
            raise LookupError("Фильтр не найден.")
        result = list(filters)
        result[index] = {**result[index], **changes}
        if "type" in changes and changes["type"] != filters[index]["type"]:
            compatible = {
                "period": {"type_format", "calendar_views", "current_date"},
                "date_range": {"type_format", "calendar_views"},
                "text": {"exact"},
                "lookup": {"collection", "multiple", "unique"},
                "amount": set(), "bool": set(),
            }[changes["type"]]
            result[index] = {
                key: value for key, value in result[index].items()
                if key in {"type", "field", "title", *compatible}
            }
        return result

    return _result(page_id, mutation, account)


@router.put("/{page_id}/filters/order", response_model=FilterList,
            response_model_exclude_none=True)
def reorder_filters(page_id: str, data: FilterOrder,
                    account=Depends(require_admin_account)):
    """Устанавливает полный порядок фильтров по полям."""
    def mutation(filters, _schema_columns):
        by_field = {item["field"]: item for item in filters}
        if len(data.fields) != len(filters) or set(data.fields) != set(by_field):
            raise ValueError("Укажите каждое существующее поле фильтра ровно один раз.")
        return [by_field[field] for field in data.fields]

    return _result(page_id, mutation, account)


@router.delete("/{page_id}/filters/{field}", response_model=FilterList,
               response_model_exclude_none=True)
def delete_filter(page_id: str, field: str, account=Depends(require_admin_account)):
    """Удаляет фильтр, сохраняя настройки таблицы и порядок остальных фильтров."""
    def mutation(filters, _schema_columns):
        if not any(item["field"] == field for item in filters):
            raise LookupError("Фильтр не найден.")
        return [item for item in filters if item["field"] != field]

    return _result(page_id, mutation, account)
