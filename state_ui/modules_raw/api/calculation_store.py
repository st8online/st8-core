# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Пересчёт формул JavaScript и атомарная запись результатов в PostgreSQL."""

from datetime import date, datetime
from decimal import Decimal
import json
from pathlib import Path
import shutil
import subprocess

from psycopg import sql
from psycopg.rows import dict_row

import app_db as db
from app_common import CALCULATION_RUNTIME, serializable_cell
from .data_store import _convert


MAX_CALCULATION_ROWS = 5000
WORKER = Path(__file__).with_name("calculation_worker.js")
PROTECTED_FIELDS = {
    "_id", "_index", "index", "report_user_id", "report_run_id",
    "_formula_overrides", "create_at_ui", "update_at_ui", "modified_by_ui",
}


class CalculationRuntimeUnavailable(RuntimeError):
    """Node.js с моделью разрешений недоступен серверу API."""


def _browser_value(value):
    value = serializable_cell(value)
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _browser_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_browser_value(item) for item in value]
    return value


def _run_calculations(rules, rows):
    node = shutil.which("node")
    if node is None:
        raise CalculationRuntimeUnavailable("Для пересчёта формул на сервере нужен Node.js с флагом --permission.")
    payload = json.dumps({
        "runtime": CALCULATION_RUNTIME,
        "rules": rules,
        "rows": rows,
    }, ensure_ascii=False, allow_nan=False)
    try:
        process = subprocess.run(
            [node, "--permission", f"--allow-fs-read={WORKER}",
             "--max-old-space-size=256", str(WORKER)],
            input=payload, capture_output=True, text=True, encoding="utf-8",
            timeout=35, check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise ValueError("Превышено время пересчёта формул (30 секунд).") from error
    if process.returncode != 0:
        message = process.stderr.strip()[:500]
        if "bad option" in message or "unknown option" in message:
            raise CalculationRuntimeUnavailable(
                "Node.js сервера не поддерживает флаг --permission."
            )
        raise ValueError(f"Не удалось пересчитать формулы: {message or 'ошибка JavaScript' }.")
    try:
        result = json.loads(process.stdout)
    except (TypeError, ValueError) as error:
        raise ValueError("Среда JavaScript вернула некорректный результат.") from error
    if not isinstance(result, dict) or not isinstance(result.get("rows"), list):
        raise ValueError("Среда JavaScript вернула некорректный набор строк.")
    if result.get("errors"):
        raise ValueError("Ошибки формул: " + "; ".join(result["errors"][:5]))
    return result["rows"]


def recalculate_formulas(page_id, report_run_id=None, expected_revision=None, actor_id=None):
    """Пересчитывает все строки страницы или один сохранённый снимок отчёта."""
    from settings_versions import (
        begin_automatic_settings_version,
        finish_automatic_settings_version,
    )

    with db.get_postgres_pool().connection() as conn:
        page, _, collection_name, table_name, _, _, rules = db._calculation_page_context(
            conn, page_id, lock=True,
        )
        is_report = page["page_source"] == db.PAGE_SOURCE_REPORT_TEMPLATE
        if expected_revision is not None and expected_revision != rules["revision"]:
            raise ValueError("Формулы изменились. Сначала получите актуальную версию правил.")
        if not rules["columns"] and not rules["cells"]:
            raise ValueError("На странице нет формул для пересчёта.")
        formula_fields = set(rules["columns"])
        formula_fields.update(field for cells in rules["cells"].values() for field in cells)
        if formula_fields & PROTECTED_FIELDS:
            raise ValueError("Формулы служебных полей нельзя записывать в БД.")

        params = []
        condition = sql.SQL("TRUE")
        if is_report:
            if not report_run_id:
                raise ValueError("Для отчёта укажите report_run_id сохранённого снимка.")
            if conn.execute("SELECT to_regclass('public.ui_saved_reports')").fetchone()[0] is None:
                raise LookupError("Сохранённый отчёт не найден.")
            snapshots = conn.execute("""SELECT user_id FROM ui_saved_reports
                WHERE page_id=%s AND report_run_id=%s AND saved=true FOR UPDATE""",
                (page_id, report_run_id)).fetchall()
            if len(snapshots) != 1:
                raise LookupError("Сохранённый отчёт не найден однозначно.")
            condition = sql.SQL("report_user_id=%s AND report_run_id=%s")
            params = [snapshots[0][0], report_run_id]
        elif report_run_id is not None:
            raise ValueError("report_run_id применяется только к отчётной странице.")

        schema_rows = conn.execute("""SELECT column_name, data_type, udt_name, is_nullable
            FROM information_schema.columns WHERE table_schema='public' AND table_name=%s""",
            (table_name,)).fetchall()
        schema = {
            name: {"sql_type": kind, "udt_name": udt, "nullable": nullable == "YES"}
            for name, kind, udt, nullable in schema_rows
        }
        if formula_fields - set(schema):
            raise ValueError("Поле результата формулы отсутствует в физической таблице.")
        statement = sql.SQL("SELECT * FROM {} WHERE {} ORDER BY _id LIMIT %s FOR UPDATE").format(
            sql.Identifier(table_name), condition,
        )
        with conn.cursor(row_factory=dict_row) as cursor:
            source_rows = cursor.execute(statement, [*params, MAX_CALCULATION_ROWS + 1]).fetchall()
        if len(source_rows) > MAX_CALCULATION_ROWS:
            raise ValueError(f"Превышен предел пересчёта: {MAX_CALCULATION_ROWS} строк.")
        rows = [{field: _browser_value(value) for field, value in row.items()}
                for row in source_rows]
        calculated = _run_calculations(rules, rows)
        if len(calculated) != len(rows):
            raise ValueError("Среда JavaScript вернула неполный набор строк.")

        changed = 0
        if any(item["values"] for item in calculated):
            begin_automatic_settings_version(conn, actor_id)
        for source, item in zip(rows, calculated):
            if not isinstance(item, dict) or item.get("id") != str(source["_id"]):
                raise ValueError("Среда JavaScript вернула неверный идентификатор строки.")
            values = item.get("values")
            if not isinstance(values, dict) or set(values) - formula_fields:
                raise ValueError("Среда JavaScript вернула неверный набор полей.")
            if not values:
                continue
            prepared = {}
            for field, value in values.items():
                if value is None and not schema[field]["nullable"]:
                    raise ValueError(f"Поле {field} не допускает null.")
                prepared[field] = _convert(field, value, schema[field])
            previous_ids = db._previous_reference_ids(
                conn, table_name, [str(source["_id"])], set(prepared),
            )
            assignments = sql.SQL(", ").join(
                sql.SQL("{}=%s").format(sql.Identifier(field)) for field in prepared
            )
            update = sql.SQL("UPDATE {} SET {} WHERE _id=%s").format(
                sql.Identifier(table_name), assignments,
            )
            if conn.execute(update, [*prepared.values(), str(source["_id"])]).rowcount != 1:
                raise ValueError("Строка для сохранения результата формулы не найдена.")
            db._sync_row_references(
                conn, table_name, [str(source["_id"])], set(prepared), previous_ids,
            )
            changed += 1
        if changed:
            finish_automatic_settings_version(
                conn, actor_id,
                f"Пересчитаны и сохранены формулы JavaScript: {page['label']}",
            )
    if changed:
        db.write_action_log(
            actor_id, "update", "page_calculation_results", page_id,
            page["label"], collection_name, f"Обновлено строк: {changed}",
        )
    return {"updated": changed, "calculated": len(rows), "revision": rules["revision"]}
