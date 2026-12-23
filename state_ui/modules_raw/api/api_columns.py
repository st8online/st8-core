# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""HTTP API настройки столбцов табличных и отчётных страниц."""

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .api_access import require_page_action, run_data_operation
from .api_auth import api_actor_id, require_admin_account
from . import column_store
from app_db import page_column_settings


router = APIRouter(prefix="/api/v1/pages", tags=["Столбцы страниц"])
ColumnType = Literal[
    "строка", "_sid", "текст", "число", "дата", "список", "мультисписок",
    "boolean", "link", "JSON / Данные", "bt_json", "bt_tables",
]
Alignment = Literal["left", "center", "right"]
SortOrder = Literal["asc", "desc", "нет"]
CalendarView = Literal["year", "month", "day"]
PhysicalColumnType = Literal[
    "строка", "_sid", "число", "дата", "boolean", "список",
    "мультисписок", "JSON / Данные",
]


class ApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class LookupSource(ApiModel):
    table: str = Field(min_length=1)
    sid: str = Field(alias="_sid", min_length=1)
    name: str = Field(min_length=1)
    filtr: dict[str, Any] | None = None


class ColumnAction(ApiModel):
    kind: Literal["json", "table"]
    source_field: str = Field(min_length=1)
    target_page: str | None = None
    condition: dict[str, Any] | None = None


class ColumnSpec(ApiModel):
    field: str = Field(min_length=1)
    title: str = Field(min_length=1)
    type: ColumnType
    width: int = Field(ge=40)
    visible: bool
    editable: bool
    filter: bool
    sort: SortOrder
    header_align: Alignment
    text_align: Alignment
    type_format: str | LookupSource | list[LookupSource] | None = None
    calendar_views: list[CalendarView] | None = None
    tab: int | float | str | None = None
    color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    background: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    bold: bool | None = None
    action: ColumnAction | None = None
    sql_type: str | None = None
    value_type: str | None = None
    nullable: bool | None = None
    writable: bool | None = None
    required: bool | None = None


class ColumnPatch(ApiModel):
    title: str | None = Field(default=None, min_length=1)
    type: ColumnType | None = None
    width: int | None = Field(default=None, ge=40)
    visible: bool | None = None
    editable: bool | None = None
    filter: bool | None = None
    sort: SortOrder | None = None
    header_align: Alignment | None = None
    text_align: Alignment | None = None
    type_format: str | LookupSource | list[LookupSource] | None = None
    calendar_views: list[CalendarView] | None = None
    tab: int | float | str | None = None
    color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    background: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    bold: bool | None = None
    action: ColumnAction | None = None

    @model_validator(mode="after")
    def check_nulls(self):
        removable = {"type_format", "calendar_views", "tab", "color", "background", "bold"}
        for field in self.model_fields_set:
            if getattr(self, field) is None and field not in removable:
                raise ValueError(f"Свойство {field} нельзя обнулить.")
        return self


class ColumnOrder(ApiModel):
    fields: list[str] = Field(description="Все поля столбцов в новом порядке")


class ColumnList(BaseModel):
    page_id: str
    columns: list[ColumnSpec]


class ColumnSchema(BaseModel):
    field: str
    sql_type: str
    value_type: str
    nullable: bool
    writable: bool
    required: bool
    ui_type: str | None = None
    type_format: Any | None = None


class SchemaResponse(BaseModel):
    page_id: str
    columns: list[ColumnSchema]


class ColumnCreate(ApiModel):
    field: str = Field(min_length=1)
    type: PhysicalColumnType
    title: str | None = Field(default=None, min_length=1)
    type_format: str | LookupSource | list[LookupSource] | None = None
    calendar_views: list[CalendarView] | None = None
    width: int | None = Field(default=None, ge=40)
    visible: bool | None = None
    editable: bool | None = None
    filter: bool | None = None
    sort: SortOrder | None = None
    header_align: Alignment | None = None
    text_align: Alignment | None = None
    tab: int | float | str | None = None
    color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    background: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    bold: bool | None = None

    @model_validator(mode="after")
    def check_values(self):
        if not self.field.strip() or (self.title is not None and not self.title.strip()):
            raise ValueError("Имя и название столбца не могут быть пустыми.")
        if self.type_format is not None and self.type not in {
            "дата", "список", "мультисписок",
        }:
            raise ValueError("type_format допустим только для даты или списка.")
        if self.calendar_views is not None and self.type != "дата":
            raise ValueError("calendar_views допустим только для даты.")
        return self


def _result(page_id, mutation=None, account=None):
    try:
        columns = page_column_settings(
            page_id, mutation,
            actor_id=api_actor_id(account) if mutation is not None else None,
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return {"page_id": page_id, "columns": columns}


@router.get("/{page_id}/columns", response_model=ColumnList,
            response_model_exclude_none=True)
def list_columns(page_id: str, account=Depends(require_admin_account)):
    """Возвращает настройки столбцов в порядке отображения."""
    return _result(page_id, account=account)


@router.get("/{page_id}/columns/schema", response_model=ColumnList,
            response_model_exclude_none=True)
def get_column_schema(page_id: str, account=Depends(require_page_action("view"))):
    """Возвращает настройки столбцов вместе с их физическими типами."""
    columns = run_data_operation(column_store.get_column_details, page_id)
    return {"page_id": page_id, "columns": columns}


@router.get("/{page_id}/data/schema", response_model=SchemaResponse,
            response_model_exclude_none=True, include_in_schema=False)
def get_data_schema_compat(page_id: str, account=Depends(require_page_action("view"))):
    """Сохраняет совместимость прежнего пути схемы данных."""
    return {"page_id": page_id, "columns": run_data_operation(column_store.get_schema, page_id)}


@router.patch("/{page_id}/columns/{field}", response_model=ColumnList,
              response_model_exclude_none=True)
def edit_column(page_id: str, field: str, data: ColumnPatch,
                account=Depends(require_admin_account)):
    """Меняет свойства существующего столбца, не переименовывая поле данных."""
    changes = data.model_dump(exclude_unset=True, by_alias=True)
    if not changes:
        raise HTTPException(status_code=400, detail="Укажите свойства для изменения.")

    def mutation(columns, _schema_columns):
        index = next((i for i, item in enumerate(columns) if item["field"] == field), None)
        if index is None:
            raise LookupError("Столбец не найден.")
        result = list(columns)
        item = dict(result[index])
        if "action" in item and "type" in changes:
            if changes["type"] not in {"bt_json", "bt_tables"}:
                raise ValueError("Тип столбца-кнопки должен оставаться типом кнопки.")
        if field == "_id" and any(changes.get(name) is True for name in
                                  ("visible", "editable", "filter")):
            raise ValueError("Служебный столбец _id нельзя показывать или редактировать.")
        target_type = changes.get("type", item["type"])
        if changes.get("type_format") is not None and target_type not in {
            "дата", "список", "мультисписок",
        }:
            raise ValueError("type_format допустим только для даты или списка.")
        if changes.get("calendar_views") is not None and target_type != "дата":
            raise ValueError("calendar_views допустим только для даты.")
        if "type" in changes and changes["type"] != item["type"]:
            for property_name in ("type_format", "calendar_views"):
                if property_name not in changes:
                    item.pop(property_name, None)
        for property_name, value in changes.items():
            if value is None:
                item.pop(property_name, None)
            else:
                item[property_name] = value
        result[index] = item
        return result

    return _result(page_id, mutation, account)


@router.put("/{page_id}/columns/order", response_model=ColumnList,
            response_model_exclude_none=True)
def reorder_columns(page_id: str, data: ColumnOrder,
                    account=Depends(require_admin_account)):
    """Задаёт полный порядок столбцов по неизменным именам полей."""
    def mutation(columns, _schema_columns):
        by_field = {item["field"]: item for item in columns}
        if len(data.fields) != len(columns) or set(data.fields) != set(by_field):
            raise ValueError("Укажите каждое существующее поле столбца ровно один раз.")
        return [by_field[field] for field in data.fields]

    return _result(page_id, mutation, account)


@router.post("/{page_id}/columns", response_model=ColumnList,
             response_model_exclude_none=True, status_code=201)
@router.post("/{page_id}/data/columns", response_model=ColumnList,
             response_model_exclude_none=True, status_code=201, include_in_schema=False)
def add_column(page_id: str, data: ColumnCreate,
               account=Depends(require_page_action("create"))):
    """Создаёт физический столбец и добавляет его в настройки страницы."""
    setting = data.model_dump(exclude_none=True, by_alias=True)
    columns = run_data_operation(column_store.create_column, page_id, setting,
                                 api_actor_id(account))
    return {"page_id": page_id, "columns": columns}


@router.delete("/{page_id}/columns/{field}", response_model=ColumnList,
               response_model_exclude_none=True)
@router.delete("/{page_id}/data/columns/{field}", response_model=ColumnList,
               response_model_exclude_none=True, include_in_schema=False)
def delete_column(page_id: str, field: str,
                  account=Depends(require_page_action("delete"))):
    """Удаляет физический столбец и его настройки."""
    columns = run_data_operation(column_store.delete_column, page_id, field,
                                 api_actor_id(account))
    return {"page_id": page_id, "columns": columns}
