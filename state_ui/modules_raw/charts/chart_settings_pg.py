# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Хранение конфигураций страниц графиков в PostgreSQL."""

from psycopg import sql
from psycopg.types.json import Jsonb

from .chart_periods import YEAR_COMPARISON, ViewPeriod, YearComparison
from .chart_queries import ADDITIVE_METRICS


def ensure_chart_settings_schema(conn):
    if conn.execute("SELECT to_regclass('ui_chart_settings')").fetchone()[0] is None:
        conn.execute("SELECT pg_advisory_xact_lock(872130, 2)")
        conn.execute("""CREATE TABLE IF NOT EXISTS ui_chart_settings (
            page_id text PRIMARY KEY REFERENCES ui_menu(id) ON DELETE CASCADE,
            configuration jsonb NOT NULL
        )""")


def _configuration_column(conn):
    """Возвращает имя столбца конфигурации в текущей схеме PostgreSQL."""
    row = conn.execute("""SELECT attname FROM pg_catalog.pg_attribute
        WHERE attrelid = 'ui_chart_settings'::regclass
          AND attnum > 0 AND NOT attisdropped
          AND attname IN ('configuration', 'config')
        ORDER BY (attname = 'configuration') DESC
        LIMIT 1""").fetchone()
    if row is None:
        raise RuntimeError("В таблице ui_chart_settings отсутствует столбец настроек графика.")
    return sql.Identifier(row[0])


def validate_chart_configuration(config):
    if not isinstance(config, dict):
        raise ValueError("Ожидается объект настроек графика.")
    table = config.get("table")
    if not isinstance(table, str) or not table.startswith("work_") or len(table) == 5:
        raise ValueError("Выберите рабочую таблицу PostgreSQL.")
    if type(config.get("match_any")) is not bool or type(config.get("months")) is not int:
        raise ValueError("Некорректные настройки условий или периода.")
    ViewPeriod.from_configuration(config.get("period"))
    row_fields = {
        "filters": {"field": str, "operator": str, "value": str, "end": str},
        "metrics": {"operation": str, "field": (str, type(None))},
        "groups": {"field": str, "grain": (str, type(None))},
    }
    for section, fields in row_fields.items():
        rows = config.get(section)
        if not isinstance(rows, list):
            raise ValueError("Условия, показатели и группировки должны быть списками.")
        allowed = fields.keys() | {"reference"} if section == "groups" else fields.keys()
        if any(
            not isinstance(row, dict) or not fields.keys() <= row.keys() <= allowed
            or any(not isinstance(row[key], kind) for key, kind in fields.items())
            for row in rows
        ):
            raise ValueError("Некорректные настройки условия, показателя или группировки.")
        if section == "groups" and any(
            row.get("reference") is not None
            and (not isinstance(row["reference"], str) or not row["reference"])
            for row in rows
        ):
            raise ValueError("Некорректное правило справочника для группировки.")

    preview = config.get("preview")
    if not isinstance(preview, dict) or not isinstance(preview.get("chart"), str):
        raise ValueError("Выберите тип графика.")
    for key in ("metric", "secondary"):
        index = preview.get(key)
        if type(index) is not int or not 0 <= index < len(config["metrics"]):
            raise ValueError("Выберите показатели из сводки.")
    if (any(type(preview.get(key)) is not bool for key in ("power", "labels"))
            or type(preview.get("total_labels", False)) is not bool):
        raise ValueError("Некорректные настройки шкалы или подписей.")
    if preview["chart"] == YEAR_COMPARISON:
        YearComparison.from_configuration(preview.get("comparison"))
        if not config["groups"]:
            raise ValueError("Для сравнения периодов выберите поле с датой по оси X.")
        if len(config["groups"]) > 1 and config["metrics"][preview["metric"]]["operation"] not in ADDITIVE_METRICS:
            raise ValueError("Для сравнения с разбивкой по сериям выберите сумму или количество. "
                             "Для выбранного показателя уберите разбивку по сериям.")


def read_chart_configuration(conn, page_id):
    query = sql.SQL("SELECT {} FROM ui_chart_settings WHERE page_id=%s")
    row = conn.execute(query.format(_configuration_column(conn)), (page_id,)).fetchone()
    return row[0] if row else None


def list_chart_configurations(conn):
    query = sql.SQL("SELECT page_id, {} FROM ui_chart_settings ORDER BY page_id")
    return dict(conn.execute(query.format(_configuration_column(conn))).fetchall())


def write_chart_configuration(conn, page_id, config):
    query = sql.SQL("""INSERT INTO ui_chart_settings (page_id, {column})
        VALUES (%s, %s) ON CONFLICT (page_id) DO UPDATE
        SET {column}=EXCLUDED.{column}""")
    conn.execute(query.format(column=_configuration_column(conn)), (page_id, Jsonb(config)))


def load_chart_configuration(pool, page_id):
    with pool.connection() as conn:
        ensure_chart_settings_schema(conn)
        return read_chart_configuration(conn, page_id)


def save_chart_configuration(pool, page_id, config, previous, actor_id):
    from app_db import PAGE_SOURCE_CHARTS, get_user_access, write_action_log
    from settings_versions import begin_automatic_settings_version, finish_automatic_settings_version

    if not get_user_access(actor_id)["is_admin"]:
        raise PermissionError("Настройки графика доступны только администратору.")
    validate_chart_configuration(config)
    with pool.connection() as conn:
        begin_automatic_settings_version(conn, actor_id)
        row = conn.execute("""SELECT label FROM ui_menu
            WHERE id=%s AND type='page' AND page_source=%s FOR UPDATE""",
                           (page_id, PAGE_SOURCE_CHARTS)).fetchone()
        if row is None:
            raise ValueError("Страница графика больше недоступна.")
        current = read_chart_configuration(conn, page_id)
        if current == config:
            return
        if current != previous:
            raise ValueError("Настройки изменены в другой сессии. Откройте страницу заново.")
        write_chart_configuration(conn, page_id, config)
        finish_automatic_settings_version(conn, actor_id, f"Настроен график «{row[0]}»")
    write_action_log(actor_id, "update", "page", page_id, row[0], details="Настроен график")
