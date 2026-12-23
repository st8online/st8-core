# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""HTTP API режима загрузки и пагинации табличных страниц."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .api_auth import api_actor_id, require_admin_account
from app_db import page_table_options


router = APIRouter(prefix="/api/v1/pages", tags=["Параметры таблицы"])
LoadMode = Literal["filtered", "all"]


class TableOptionsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    load_mode: LoadMode | None = Field(
        default=None, description="filtered — по фильтрам; all — все строки",
    )
    page_size: int | None = Field(
        default=None, gt=0, description="Число строк на странице таблицы",
    )

    @model_validator(mode="after")
    def check_values(self):
        for field in self.model_fields_set:
            if getattr(self, field) is None:
                raise ValueError(f"Свойство {field} нельзя обнулить.")
        return self


class TableOptions(BaseModel):
    page_id: str
    load_mode: LoadMode | None = None
    page_size: int


def _result(page_id, changes=None, account=None):
    try:
        options = page_table_options(
            page_id, changes,
            actor_id=api_actor_id(account) if changes is not None else None,
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return {"page_id": page_id, **options}


@router.get("/{page_id}/table-options", response_model=TableOptions,
            response_model_exclude_none=True)
def get_table_options(page_id: str, account=Depends(require_admin_account)):
    """Возвращает сохранённый режим загрузки и число строк на странице."""
    return _result(page_id, account=account)


@router.patch("/{page_id}/table-options", response_model=TableOptions,
              response_model_exclude_none=True)
def update_table_options(page_id: str, data: TableOptionsPatch,
                         account=Depends(require_admin_account)):
    """Меняет только переданные параметры таблицы."""
    changes = data.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=400, detail="Укажите свойства для изменения.")
    return _result(page_id, changes, account)
