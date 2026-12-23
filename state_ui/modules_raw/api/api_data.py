# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""HTTP API данных двух редактируемых табличных шаблонов."""

from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .api_access import require_page_action, run_data_operation
from .api_auth import api_actor_id
from .calculation_store import CalculationRuntimeUnavailable
from . import data_store


router = APIRouter(prefix="/api/v1/pages", tags=["Данные таблиц"])


class CreatedRows(BaseModel):
    page_id: str
    created: int
    ids: list[str]


class UpdatedRows(BaseModel):
    page_id: str
    updated: int


class DeletedRows(BaseModel):
    page_id: str
    deleted: int


class QueriedRows(BaseModel):
    page_id: str
    total: int
    limit: int
    offset: int
    rows: list[dict[str, Any]]


class ApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class UpdateRows(ApiModel):
    where: dict[str, Any] = Field(min_length=1)
    set: dict[str, Any] = Field(default_factory=dict)
    unset: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_change(self):
        if not self.set and not self.unset:
            raise ValueError("Укажите set или unset.")
        return self


class DeleteRows(ApiModel):
    where: dict[str, Any] = Field(min_length=1)


class QueryRows(ApiModel):
    where: dict[str, Any] = Field(default_factory=dict)
    limit: int = Field(default=100, ge=1, le=1000)
    offset: int = Field(default=0, ge=0)
    include_formulas: bool = False
    report_run_id: str | None = Field(default=None, min_length=1)


@router.post("/{page_id}/data/rows/query", response_model=QueriedRows)
def query_data_rows(page_id: str, data: QueryRows,
                    account=Depends(require_page_action("view"))):
    """Возвращает строки с исходными или вычисленными значениями."""
    try:
        result = run_data_operation(
            data_store.query_rows, page_id, data.where, data.limit, data.offset,
            data.include_formulas, data.report_run_id,
        )
    except CalculationRuntimeUnavailable as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    return {"page_id": page_id, **result}


@router.post("/{page_id}/data/rows", response_model=CreatedRows, status_code=201)
def add_data_rows(page_id: str, rows: list[dict[str, Any]] = Body(min_length=1),
                  account=Depends(require_page_action("create"))):
    """Добавляет массив строк одной транзакцией, создавая ID на сервере."""
    ids = run_data_operation(data_store.insert_rows, page_id, rows, api_actor_id(account))
    return {"page_id": page_id, "created": len(ids), "ids": ids}


@router.patch("/{page_id}/data/rows", response_model=UpdatedRows)
def change_data_rows(page_id: str, data: UpdateRows,
                     account=Depends(require_page_action("update"))):
    """Меняет поля всех строк, подходящих под непустое условие."""
    count = run_data_operation(data_store.update_rows, page_id, data.where, data.set,
                               data.unset, api_actor_id(account))
    return {"page_id": page_id, "updated": count}


@router.delete("/{page_id}/data/rows", response_model=DeletedRows)
def remove_data_rows(page_id: str, data: DeleteRows,
                     account=Depends(require_page_action("delete"))):
    """Удаляет все строки, подходящие под непустое условие."""
    count = run_data_operation(data_store.delete_rows, page_id, data.where,
                               api_actor_id(account))
    return {"page_id": page_id, "deleted": count}
