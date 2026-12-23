# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""HTTP API правил оформления строк табличных страниц."""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .api_auth import api_actor_id, require_admin_account
from app_db import page_row_formatting_settings


router = APIRouter(prefix="/api/v1/pages", tags=["Оформление строк"])


class ApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class FormattingRule(ApiModel):
    condition: dict[str, str | int | float | bool | None] = Field(
        min_length=1, description="Равенство исходным значениям существующих полей таблицы",
    )
    color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    background: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    bold: bool | None = None

    @model_validator(mode="after")
    def check_values(self):
        for field in ("color", "background", "bold"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"Свойство {field} нельзя обнулить при создании правила.")
        return self


class FormattingPatch(ApiModel):
    condition: dict[str, str | int | float | bool | None] | None = Field(
        default=None, min_length=1,
    )
    color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    background: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    bold: bool | None = None

    @model_validator(mode="after")
    def check_values(self):
        if "condition" in self.model_fields_set and self.condition is None:
            raise ValueError("Условие нельзя обнулить.")
        return self


class FormattingOrder(ApiModel):
    indices: list[int] = Field(
        description="Все текущие индексы правил с нуля в новом порядке",
    )


class FormattingList(BaseModel):
    page_id: str
    row_formatting: list[FormattingRule]


def _result(page_id, mutation=None, account=None):
    try:
        rules = page_row_formatting_settings(
            page_id, mutation,
            actor_id=api_actor_id(account) if mutation is not None else None,
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return {"page_id": page_id, "row_formatting": rules}


@router.get("/{page_id}/row-formatting", response_model=FormattingList,
            response_model_exclude_none=True)
def list_row_formatting(page_id: str, account=Depends(require_admin_account)):
    """Возвращает правила в порядке применения: последнее совпавшее имеет приоритет."""
    return _result(page_id, account=account)


@router.post("/{page_id}/row-formatting", response_model=FormattingList,
             response_model_exclude_none=True, status_code=201)
def add_row_formatting(page_id: str, data: FormattingRule,
                       account=Depends(require_admin_account)):
    """Добавляет правило в конец списка с наибольшим приоритетом."""
    def mutation(rules, _schema_columns):
        return [*rules, data.model_dump(exclude_none=True)]

    return _result(page_id, mutation, account)


@router.patch("/{page_id}/row-formatting/{index}", response_model=FormattingList,
              response_model_exclude_none=True)
def edit_row_formatting(page_id: str, index: int, data: FormattingPatch,
                        account=Depends(require_admin_account)):
    """Меняет правило по индексу; null удаляет отдельное свойство оформления."""
    changes = data.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=400, detail="Укажите свойства для изменения.")

    def mutation(rules, _schema_columns):
        if index < 0 or index >= len(rules):
            raise LookupError("Правило оформления не найдено.")
        result = list(rules)
        rule = dict(result[index])
        for field, value in changes.items():
            if value is None:
                rule.pop(field, None)
            else:
                rule[field] = value
        result[index] = rule
        return result

    return _result(page_id, mutation, account)


@router.put("/{page_id}/row-formatting/order", response_model=FormattingList,
            response_model_exclude_none=True)
def reorder_row_formatting(page_id: str, data: FormattingOrder,
                           account=Depends(require_admin_account)):
    """Применяет полный новый порядок по индексам текущего списка."""
    def mutation(rules, _schema_columns):
        if len(data.indices) != len(rules) or set(data.indices) != set(range(len(rules))):
            raise ValueError("Укажите каждый текущий индекс правила ровно один раз.")
        return [rules[index] for index in data.indices]

    return _result(page_id, mutation, account)


@router.delete("/{page_id}/row-formatting/{index}", response_model=FormattingList,
               response_model_exclude_none=True)
def delete_row_formatting(page_id: str, index: int,
                          account=Depends(require_admin_account)):
    """Удаляет правило по индексу, сохраняя порядок остальных правил."""
    def mutation(rules, _schema_columns):
        if index < 0 or index >= len(rules):
            raise LookupError("Правило оформления не найдено.")
        return [rule for position, rule in enumerate(rules) if position != index]

    return _result(page_id, mutation, account)
