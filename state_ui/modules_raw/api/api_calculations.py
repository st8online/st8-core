# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""HTTP API формул JavaScript на страницах таблиц."""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .api_access import run_data_operation
from .api_auth import api_actor_id, require_admin_account
from .calculation_store import CalculationRuntimeUnavailable, recalculate_formulas
from app_db import page_calculation_settings


router = APIRouter(prefix="/api/v1/pages", tags=["Формулы JavaScript"])


class ApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ColumnFormula(ApiModel):
    field: str = Field(min_length=1)
    code: str = Field(min_length=1)


class CellFormula(ColumnFormula):
    row_key: str = Field(min_length=1)


class FormulaCode(ApiModel):
    code: str = Field(min_length=1)


class FormulaList(BaseModel):
    page_id: str
    key_field: str
    columns: dict[str, str]
    cells: dict[str, dict[str, str]]
    revision: str


class RecalculateRequest(ApiModel):
    report_run_id: str | None = Field(default=None, min_length=1)
    expected_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class RecalculateResult(BaseModel):
    page_id: str
    calculated: int
    updated: int
    revision: str


def _result(page_id, mutation=None, account=None):
    try:
        rules = page_calculation_settings(
            page_id, mutation,
            actor_id=api_actor_id(account) if mutation is not None else None,
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return {"page_id": page_id, **rules}


def _check_code(code):
    if not code.strip():
        raise HTTPException(status_code=400, detail="Код формулы не может быть пустым.")


@router.get("/{page_id}/formulas", response_model=FormulaList)
def list_formulas(page_id: str, account=Depends(require_admin_account)):
    """Возвращает ключ строк и все формулы страницы."""
    return _result(page_id, account=account)


@router.post("/{page_id}/formulas/recalculate", response_model=RecalculateResult)
def recalculate_formula_results(page_id: str, data: RecalculateRequest,
                                account=Depends(require_admin_account)):
    """Пересчитывает формулы и атомарно сохраняет значения в строках БД."""
    try:
        result = run_data_operation(
            recalculate_formulas, page_id, data.report_run_id,
            data.expected_revision, api_actor_id(account),
        )
    except CalculationRuntimeUnavailable as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    return {"page_id": page_id, **result}


@router.post("/{page_id}/formulas/columns", response_model=FormulaList, status_code=201)
def add_column_formula(page_id: str, data: ColumnFormula,
                       account=Depends(require_admin_account)):
    """Создаёт формулу для всех строк столбца."""
    _check_code(data.code)

    def mutation(rules, _fields):
        if data.field in rules["columns"]:
            raise ValueError("Формула столбца уже существует.")
        rules["columns"][data.field] = data.code
        return rules

    return _result(page_id, mutation, account)


@router.patch("/{page_id}/formulas/columns/{field}", response_model=FormulaList)
def edit_column_formula(page_id: str, field: str, data: FormulaCode,
                        account=Depends(require_admin_account)):
    """Меняет код существующей формулы столбца."""
    _check_code(data.code)

    def mutation(rules, _fields):
        if field not in rules["columns"]:
            raise LookupError("Формула столбца не найдена.")
        rules["columns"][field] = data.code
        return rules

    return _result(page_id, mutation, account)


@router.delete("/{page_id}/formulas/columns/{field}", response_model=FormulaList)
def delete_column_formula(page_id: str, field: str,
                          account=Depends(require_admin_account)):
    """Удаляет формулу столбца, оставляя формулы ячеек."""
    def mutation(rules, _fields):
        if field not in rules["columns"]:
            raise LookupError("Формула столбца не найдена.")
        del rules["columns"][field]
        return rules

    return _result(page_id, mutation, account)


@router.post("/{page_id}/formulas/cells", response_model=FormulaList, status_code=201)
def add_cell_formula(page_id: str, data: CellFormula,
                     account=Depends(require_admin_account)):
    """Создаёт формулу одной ячейки по сохранённому ключу строки."""
    _check_code(data.code)
    if not data.row_key.strip():
        raise HTTPException(status_code=400, detail="Ключ строки не может быть пустым.")

    def mutation(rules, _fields):
        cells = rules["cells"].setdefault(data.row_key, {})
        if data.field in cells:
            raise ValueError("Формула ячейки уже существует.")
        cells[data.field] = data.code
        return rules

    return _result(page_id, mutation, account)


@router.patch("/{page_id}/formulas/cells/{field}", response_model=FormulaList)
def edit_cell_formula(page_id: str, field: str, row_key: str, data: FormulaCode,
                      account=Depends(require_admin_account)):
    """Меняет код существующей формулы ячейки."""
    _check_code(data.code)

    def mutation(rules, _fields):
        cells = rules["cells"].get(row_key, {})
        if field not in cells:
            raise LookupError("Формула ячейки не найдена.")
        cells[field] = data.code
        return rules

    return _result(page_id, mutation, account)


@router.delete("/{page_id}/formulas/cells/{field}", response_model=FormulaList)
def delete_cell_formula(page_id: str, field: str, row_key: str,
                        account=Depends(require_admin_account)):
    """Удаляет формулу ячейки; снова действует формула её столбца."""
    def mutation(rules, _fields):
        cells = rules["cells"].get(row_key, {})
        if field not in cells:
            raise LookupError("Формула ячейки не найдена.")
        del cells[field]
        if not cells:
            del rules["cells"][row_key]
        return rules

    return _result(page_id, mutation, account)
