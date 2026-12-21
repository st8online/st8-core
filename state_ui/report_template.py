# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Шаблон отчёта с фоновым расчётом и сохранёнными снимками."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
from html import escape
import asyncio
import json
import logging
import math

import panel as pn
import panel_material_ui as pmui
import pandas as pd
import param
from bson import json_util
from psycopg import Error as PostgresError
from psycopg_pool import PoolClosed, PoolTimeout

from app_common import (
    JSON_COLUMN_TYPE,
    TomSelectWidget,
    UI_SETTINGS_SCHEMA,
    bind_column_key_autofill,
    apply_table_formatting,
    apply_table_settings,
    build_query,
    build_table_configuration,
    collect_filter_state,
    collect_report_filter_values,
    create_filter_drawer,
    create_calculation_controls,
    create_report_filter_definitions,
    create_filter_definitions,
    create_table,
    create_table_settings_components,
    default_table_column_setting,
    discover_schema,
    empty_dataframe,
    fetch_dataframe,
    filter_control_objects,
    json_data_editor,
    normalize_row_formatting,
    normalize_name,
    normalize_reference_formats,
    normalize_report_filter_specs,
    normalize_table_page_size,
    load_ui_settings,
    load_lookup_options,
    notify_user,
    order_dataframe_columns,
    parse_amount,
    reconcile_table,
    restore_filter_state,
    set_table_header_filters,
    values_equal,
)
from app_db import get_page_by_name, get_postgres_table_resources, get_user_access, list_pages, new_id, utc_now
from report_postgres import get_report_resources
from table_edit_template import configure_lookup_edit_mutators, reference_list_editor
from report_action_columns import (
    ACTION_SCHEMA, ACTION_TYPE_BY_KIND, action_columns, action_condition_matches,
    configure_action_buttons,
    normalize_report_columns,
    parse_row_filters, resolve_target_table, target_page_url, validate_applied_filters,
    with_action_columns,
)
from reports.registry import REPORT_CALCULATORS


POSTGRES_ERRORS = (PostgresError, PoolClosed, PoolTimeout)
SYNC_PERIOD_MS = 1500


class ReportJSONEditor(pn.widgets.JSONEditor):
    """Accept the empty selection sent by Panel 1.9 in view mode."""

    selection = param.List(default=[], item_type=object)


def _error_view(error):
    return pn.Column(
        pn.pane.Alert(f"Не удалось открыть отчёт: {error}", alert_type="danger"),
        sizing_mode="stretch_width",
    )


def _report_date_string(value):
    """Keep date columns as strings while Panel synchronizes editable rows."""
    if value is None or value is pd.NA:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    converted = pd.to_datetime(value, errors="raise")
    if pd.isna(converted):
        return None
    if converted.tzinfo is not None:
        converted = converted.tz_convert("UTC").tz_localize(None)
    if not (converted.hour or converted.minute or converted.second or converted.microsecond):
        return converted.strftime("%Y-%m-%d")
    return converted.isoformat() + "Z"


def _postgres_report_date(value):
    """Convert an edited date back to the PostgreSQL timestamp type."""
    if value is None:
        return None
    converted = pd.to_datetime(value, errors="raise")
    if pd.isna(converted):
        return None
    if converted.tzinfo is not None:
        converted = converted.tz_convert("UTC").tz_localize(None)
    return converted.to_pydatetime() if isinstance(converted, pd.Timestamp) else converted


def create_page(context=None):
    context = context or {}
    page = context.get("page") or {}
    document = pn.state.curdoc
    user_id = str(context.get("user_id") or "").strip()
    page_id = str(page.get("id") or "").strip()
    page_name = str(page.get("name") or "").strip()
    collection_name = str(page.get("collection_name") or "").strip()
    report_code = str(page.get("report_code") or "").strip()
    is_admin = bool(context.get("is_admin"))
    edit_actions = set(context.get("edit_actions") or [])
    can_update = is_admin or "update" in edit_actions

    if not user_id or not page_id or not page_name or not collection_name:
        return _error_view("У страницы отчёта должны быть указаны id, name и коллекция.")
    calculator_info = REPORT_CALCULATORS.get(report_code)
    if not calculator_info:
        return _error_view(f"Расчёт «{report_code}» не зарегистрирован.")

    settings_id = f"report:{page_name}:{collection_name}"
    try:
        database, collection, settings_collection, saved_reports = get_report_resources(
            collection_name, settings_id=settings_id, actor_id=user_id,
        )
    except (*POSTGRES_ERRORS, ValueError) as error:
        return _error_view(error)

    try:
        stored = settings_collection.find_one({"_id": settings_id}) or {}
        collection.ensure_columns(stored.get("columns", []))
        schema_columns, column_types = discover_schema(collection)
        # Поле может временно отсутствовать во всех документах (например,
        # пользователь очистил формульную ячейку). Колонки и формулы страницы
        # всё равно должны оставаться доступны по сохранённой конфигурации.
        type_by_setting = {
            "число": float,
            "дата": datetime,
            "boolean": bool,
            "данные": dict,
            JSON_COLUMN_TYPE.lower(): dict,
            "список": object,
        }
        for item in stored.get("columns", []):
            if not isinstance(item, dict):
                continue
            if "action" in item:
                continue
            field = str(item.get("field") or "").strip()
            if not field or field.startswith("$") or "." in field:
                continue
            if field not in schema_columns:
                schema_columns.append(field)
                configured_type = str(item.get("type") or "").lower()
                column_types[field] = {type_by_setting.get(configured_type, str)}
        for technical, python_type in (
            ("report_user_id", str),
            ("report_run_id", str),
            ("_formula_overrides", dict),
        ):
            if technical not in schema_columns:
                schema_columns.append(technical)
                column_types[technical] = {python_type}
        table_settings = normalize_report_columns(
            stored.get("columns", []), schema_columns, column_types
        )
        # Технические поля отчёта по умолчанию скрыты.
        for item in table_settings:
            if item["field"] in {"report_user_id", "report_run_id", "_formula_overrides"}:
                item["visible"] = False
        row_formatting = normalize_row_formatting(
            stored.get("row_formatting", []), schema_columns
        )
        filter_specs = normalize_report_filter_specs(stored.get("filters", []))
        filters = create_report_filter_definitions(database, filter_specs)
    except (*POSTGRES_ERRORS, ValueError) as error:
        return _error_view(error)

    page_size = normalize_table_page_size(stored.get("page_size"))
    state = {
        "run_id": None,
        "calculation": None,
        "last_status": "Настройте фильтры и нажмите «Применить».",
        "schema_columns": schema_columns,
        "column_types": column_types,
        "table_settings": table_settings,
        "row_formatting": row_formatting,
        "filter_specs": filter_specs,
        "page_size": page_size,
        "filters": filters,
        "saved": {},
        "syncing": False,
        "closed": False,
        "editing": False,
    }

    def editable_report_frame(frame):
        """Готовит редактируемые значения для синхронизации Panel и Tabulator.

        Bokeh не может записать ``''`` в numpy int64-столбец ещё до события
        ``on_edit``. Даты передаются в браузер строками: Panel иначе пытается
        делить numpy datetime64 на 1000 при редактировании соседнего поля.
        """
        normalized = frame.copy(deep=True)
        technical = {"_id", "report_user_id", "report_run_id", "_formula_overrides"}
        for item in state["table_settings"]:
            field = item["field"]
            if field in normalized and field not in technical:
                # В строках отчёта поле может отсутствовать. Pandas
                # представляет такие значения как NaN, но в таблице и при
                # сохранении отчёта это должно быть пустое значение.
                normalized[field] = normalized[field].astype(object).where(
                    normalized[field].notna(), None
                )
                if item.get("type") == "дата":
                    normalized[field] = normalized[field].map(_report_date_string).astype(object)
        return normalized

    def is_missing_value(value):
        """Возвращает True для None, NaN, NaT и pandas.NA, но не для списков."""
        if value is None:
            return True
        try:
            missing = pd.isna(value)
            return bool(missing) if getattr(missing, "ndim", 0) == 0 else False
        except (TypeError, ValueError):
            return False

    initial_frame = with_action_columns(
        editable_report_frame(empty_dataframe(schema_columns)), table_settings,
    )

    def editable_report_editors(columns):
        return {
            item["field"]: (
                reference_list_editor() if item.get("type") == "список"
                else json_data_editor() if item.get("type") == JSON_COLUMN_TYPE
                else "input"
            )
            for item in columns
            if item["field"] not in {"_id", "report_user_id", "report_run_id", "_formula_overrides"}
            and "action" not in item
            and item.get("editable", True)
        }

    table = create_table(
        initial_frame, table_settings, database, page_size, row_formatting,
        calculations=stored.get("javascript", {"key_field": "_id", "columns": {}, "cells": {}}),
    )
    set_table_header_filters(table, False)
    initial_config = build_table_configuration(table_settings, database)
    configure_action_buttons(initial_config, table_settings)
    table.formatters = initial_config["formatters"]
    table.disabled = not can_update
    table._configuration["editTriggerEvent"] = "dblclick"
    configure_lookup_edit_mutators(table._configuration, table_settings)
    table.editors = editable_report_editors(table_settings)
    table.stylesheets = [
        *table.stylesheets,
        ":host {height: 100% !important; min-height: 0 !important;}",
        ":host .tabulator {height: 100%!important;}",
    ]

    def editable_table_configuration(columns):
        """Конфигурация Tabulator с редактированием только двойным кликом."""
        configuration = build_table_configuration(columns, database)
        configure_action_buttons(configuration, columns)
        configure_lookup_edit_mutators(configuration["configuration"], columns)
        configuration["configuration"]["editTriggerEvent"] = "dblclick"
        return configuration

    def data_column_settings(columns):
        return [item for item in columns if "action" not in item]

    filter_button = pmui.IconButton(
        icon="filter_alt",
        description="Фильтры",
        margin=(0, 0, 0, 0),
        width=40,
        height=40,
        sizing_mode="fixed",
    )
    settings = create_table_settings_components(table_settings, filter_specs, page_size=page_size)
    action_settings_schema = deepcopy(UI_SETTINGS_SCHEMA)
    action_settings_schema["properties"]["columns"]["items"]["properties"]["action"] = ACTION_SCHEMA
    action_settings_schema["properties"]["columns"]["items"]["properties"]["type"]["enum"].extend(
        ACTION_TYPE_BY_KIND.values()
    )
    settings["editor"].schema = action_settings_schema
    settings["editor"].value = {
        "columns": [dict(item) for item in table_settings],
        "filters": [dict(item) for item in filter_specs],
        "row_formatting": [dict(item) for item in row_formatting],
    }
    settings["button"].visible = is_admin
    apply_button = pmui.Button(label="Применить", color="primary", sizing_mode="stretch_width")
    reset_button = pmui.Button(label="Сбросить", sizing_mode="stretch_width")
    prefilters_enabled = False
    prefilters_button = pmui.IconButton(
        icon="search",
        description="Префильтры",
        color="default",
        margin=(0, 0, 0, 0),
        width=40,
        height=40,
        sizing_mode="fixed",
    )
    filter_controls = pn.Column(sizing_mode="stretch_width")
    report_progress = pn.pane.Markdown("Расчёт выполняется…", sizing_mode="stretch_both")
    save_report_button = pmui.IconButton(icon="save", description="Сохранить снимок отчёта", width=40, height=40, disabled=True)
    add_column_button = pmui.Button(label="Столбец", icon="add_circle", size="small", variant="text", disabled=not is_admin)
    delete_column_button = pmui.Button(label="Столбец", icon="remove_circle", size="small", variant="text", color="error", disabled=not is_admin)
    saved_select = TomSelectWidget(label="Сохранённый отчёт", data={}, value=None, width=430, sizing_mode="fixed")
    open_saved_button = pmui.IconButton(icon="folder_open", description="Открыть сохранённый отчёт", width=40, height=40, disabled=True)
    delete_saved_button = pmui.IconButton(icon="delete", description="Удалить сохранённый отчёт", width=40, height=40, color="error", disabled=True)
    save_name_input = pmui.TextInput(label="Наименование отчёта", sizing_mode="stretch_width")
    save_confirm = pmui.Button(label="Сохранить", icon="save", color="primary")
    save_cancel = pmui.Button(label="Закрыть", variant="text")
    save_dialog = pmui.Dialog(title="Сохранить отчёт", open=False, width_option="sm")
    column_title_input = pmui.TextInput(label="Наименование", sizing_mode="stretch_width")
    column_name_input = pmui.TextInput(label="Ключ столбца", placeholder="new_field", sizing_mode="stretch_width")
    bind_column_key_autofill(column_title_input, column_name_input)
    column_type_input = pmui.Select(
        label="Тип данных",
        options={
            JSON_COLUMN_TYPE: JSON_COLUMN_TYPE,
            "Строка": "строка", "Число": "число", "Дата": "дата",
            "Да / нет": "boolean", "ID": "_sid", "Список": "список",
            "Кнопка · JSON": "bt_json", "Кнопка · Таблица": "bt_tables",
        },
        value="строка", sizing_mode="stretch_width",
    )
    column_lookup_editor = ReportJSONEditor(
        value=[{"table": "", "_sid": "_sid", "name": "name"}],
        schema={
            "type": "array",
            "items": {
                "type": "object",
                "required": ["table", "_sid", "name"],
                "properties": {
                    "table": {"type": "string", "title": "Коллекция"},
                    "_sid": {"type": "string", "title": "Ключ ID"},
                    "name": {"type": "string", "title": "Ключ наименования"},
                },
            },
        },
        mode="tree", height=230, sizing_mode="stretch_width",
    )
    column_source_input = pmui.Select(label="Столбец с данными", options={}, sizing_mode="stretch_width")
    column_target_input = TomSelectWidget(
        label="Страница таблицы", placeholder="Найти страницу",
        data={}, value=None, popup_on_top=True, sizing_mode="stretch_width",
    )
    column_delete_input = pmui.Select(label="Столбец", options={}, sizing_mode="stretch_width")
    column_confirm = pmui.Button(label="Создать", color="primary")
    column_delete_confirm = pmui.Button(label="Удалить", color="error")
    column_cancel = pmui.Button(label="Закрыть", variant="text")
    column_dialog = pmui.Dialog(open=False, width_option="md")
    action_json_editor = ReportJSONEditor(value={}, mode="view", height=550, sizing_mode="stretch_width")
    action_json_mode = pmui.Select(
        label="Режим просмотра", options={"JSON": "view", "Text": "text"},
        value="view", width=150, sizing_mode="fixed",
    )
    action_json_dialog = pmui.Dialog(
        pn.Column(
            pn.Row(pn.Spacer(sizing_mode="stretch_width"), action_json_mode),
            action_json_editor, sizing_mode="stretch_width",
        ),
        title="Данные строки", open=False,
        show_close_button=True, width_option="lg",
    )

    def switch_action_json_mode(event):
        action_json_editor.mode = event.new

    action_json_mode.param.watch(switch_action_json_mode, "value")
    # Содержимое закрытого Dialog не должно занимать долю высоты страницы:
    # stretch_both передаётся модели Dialog и сжимает таблицу отчёта.
    action_table_content = pn.Column(sizing_mode="stretch_width")
    action_table_dialog = pmui.Dialog(
        action_table_content, title="Таблица", open=False,
        show_close_button=True, width_option="lg",
        sx={"& .MuiDialog-paper": {"width": "90vw", "maxWidth": "90vw", "height": "85vh"}},
    )
    action_request = {"revision": 0}
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"report-{page_name}")
    calculations = create_calculation_controls(
        table, settings_collection, collection, settings_id,
        [item["field"] for item in table_settings if "action" not in item],
        stored.get("javascript", {"key_field": "_id", "columns": {}, "cells": {}}), is_admin,
        on_saved=lambda: load_table(),
        can_persist=lambda: bool(
            state["run_id"] and state["run_id"] in state["saved"]
        ),
        # У отчёта _id создаётся заново при каждом запуске. Допускаем поле с
        # дублями как стабильный ключ: формула для уникального name останется
        # привязана к одной строке, а для повторяющегося значения — к группе.
        allow_duplicate_key_values=True,
    )

    def current_query():
        if not state["run_id"]:
            return {"_id": {"$exists": False}}
        return {"report_user_id": user_id, "report_run_id": state["run_id"]}

    def current_report_is_calculating():
        calculation = state["calculation"]
        return calculation is not None and calculation[0] == state["run_id"]

    def can_save_current_report():
        run_id = state["run_id"]
        return bool(run_id and run_id not in state["saved"] and not current_report_is_calculating())

    def load_table(message=None):
        if current_report_is_calculating():
            return False
        # reconcile_table использует stream/patch и возбуждает watcher ``value``.
        # Это загрузка данных, а не пользовательское редактирование.
        state["syncing"] = True
        try:
            frame = fetch_dataframe(collection, current_query(), state["schema_columns"], load_mode="all")
            frame = with_action_columns(editable_report_frame(frame), state["table_settings"])
            frame = order_dataframe_columns(frame, state["table_settings"])
            if table_workspace[0] is table:
                reconcile_table(table, table.value, frame)
            else:
                table.value = frame
                table_workspace[0] = table
            state["last_status"] = message or f"Строк: {len(frame)}"
            return True
        except (*POSTGRES_ERRORS, ValueError) as error:
            state["last_status"] = f"Ошибка загрузки: {error}"
            notify_user(state["last_status"], "error")
            return False
        finally:
            state["syncing"] = False

    def refresh_saved_reports():
        documents = list(saved_reports.find(
            {"user_id": user_id, "page_id": page_id, "saved": True},
            {"report_run_id": 1, "name": 1},
        ).sort("created_at", -1))
        state["saved"] = {doc["report_run_id"]: doc for doc in documents}
        saved_select.data = {"Сохранённые отчёты": [
            {"id": doc["report_run_id"], "name": doc.get("name", doc["report_run_id"])}
            for doc in documents
        ]}
        if saved_select.value not in state["saved"]:
            saved_select.value = None
        open_saved_button.disabled = saved_select.value is None
        delete_saved_button.disabled = saved_select.value is None
        save_report_button.disabled = not can_save_current_report()

    def render_filters():
        filter_controls.objects = filter_control_objects(state["filters"])

    def delete_unsaved_runs():
        runs = list(saved_reports.find(
            {"user_id": user_id, "page_id": page_id, "saved": False}, {"report_run_id": 1}
        ))
        run_ids = [item["report_run_id"] for item in runs]
        if run_ids:
            collection.delete_many({"report_user_id": user_id, "report_run_id": {"$in": run_ids}})
            saved_reports.delete_many({"user_id": user_id, "page_id": page_id, "saved": False})

    def run_calculation(filters_value, report_context):
        # Эта функция выполняется вне потока Panel. Обработчик не должен менять виджеты.
        return calculator_info["handler"](filters_value, report_context)

    def apply_report(event=None):
        if state["calculation"] is not None:
            notify_user("Расчёт уже выполняется.", "warning")
            return
        try:
            delete_unsaved_runs()
            run_id = new_id()
            filters_value = collect_report_filter_values(state["filters"])
            saved_reports.insert_one({
                "user_id": user_id, "page_id": page_id, "report_run_id": run_id,
                "saved": False, "filters": filters_value, "created_at": utc_now(),
            })
            report_context = {
                "report_user_id": user_id,
                "report_run_id": run_id,
                "collection": collection,
                "collection_name": collection_name,
                "page_id": page_id,
            }
            future = executor.submit(run_calculation, filters_value, report_context)
            state["calculation"] = (run_id, future)
            state["run_id"] = run_id
            state["last_status"] = "Расчёт выполняется…"
            report_progress.object = state["last_status"]
            table_workspace[0] = report_progress
            saved_select.value = None
            refresh_saved_reports()
        except (*POSTGRES_ERRORS, ValueError) as error:
            notify_user(str(error), "error")

    def reset_filters(event=None):
        for definition in state["filters"]:
            widgets = definition["widgets"]
            if definition["type"] == "date_range":
                widgets["start"].value = None
                widgets["end"].value = None
                continue
            if definition["type"] == "bool":
                widgets["value"].value = "all"
                continue
            widget = widgets.get("date") or widgets.get("amount") or widgets.get("text") or widgets.get("value")
            widget.value = [] if definition.get("multiple") else None if definition["type"] in {"period", "lookup"} else ""

    def toggle_prefilters(event):
        """Переключает локальные фильтры в заголовках колонок отчёта."""
        nonlocal prefilters_enabled
        prefilters_enabled = not prefilters_enabled
        prefilters_button.color = "primary" if prefilters_enabled else "default"
        set_table_header_filters(table, prefilters_enabled, data_column_settings(state["table_settings"]))

    def open_saved(event=None):
        run_id = saved_select.value
        if run_id not in state["saved"]:
            return
        state["run_id"] = run_id
        load_table(f"Открыт сохранённый отчёт. Строк: {len(table.value)}")
        refresh_saved_reports()

    def delete_saved(event=None):
        run_id = saved_select.value
        if run_id not in state["saved"]:
            return
        try:
            collection.delete_many({"report_user_id": user_id, "report_run_id": run_id})
            saved_reports.delete_one({"user_id": user_id, "page_id": page_id, "report_run_id": run_id})
            if state["run_id"] == run_id:
                state["run_id"] = None
                load_table("Сохранённый отчёт удалён.")
            refresh_saved_reports()
        except POSTGRES_ERRORS as error:
            notify_user(str(error), "error")

    def open_save_dialog(event=None):
        if can_save_current_report() and saved_select.value is None:
            save_name_input.value = ""
            save_dialog.objects = [save_name_input, pn.Row(save_confirm, save_cancel)]
            save_dialog.open = True

    def save_temporary_table_changes():
        """Записывает в PostgreSQL правки, накопленные у несохранённого отчёта."""
        technical_fields = {"_id", "report_user_id", "report_run_id", "_formula_overrides"}
        configured_fields = [
            item["field"] for item in state["table_settings"]
            if item["field"] not in technical_fields and "action" not in item
            and item["field"] in table.value.columns
        ]
        type_by_field = {item["field"]: item.get("type") for item in state["table_settings"]}

        for _, row in table.value.iterrows():
            row_id = row.get("_id")
            if row_id is None:
                continue
            update_set, update_unset = {}, {}
            for field in configured_fields:
                value = row.get(field)
                empty = is_missing_value(value) or (
                    isinstance(value, str) and not value.strip()
                )
                if empty:
                    update_unset[field] = ""
                    continue
                if type_by_field.get(field) == "число":
                    if isinstance(value, bool):
                        raise ValueError(f"Поле «{field}» имеет тип «Число». Введите число.")
                    if isinstance(value, (int, float)):
                        if not math.isfinite(value):
                            raise ValueError(f"Поле «{field}» имеет тип «Число». Введите конечное число.")
                        value = int(value) if isinstance(value, float) and value.is_integer() else value
                    else:
                        try:
                            value = parse_amount(str(value))
                        except (TypeError, ValueError) as error:
                            raise ValueError(
                                f"Поле «{field}» имеет тип «Число». Введите корректное число."
                            ) from error
                        if not math.isfinite(value):
                            raise ValueError(f"Поле «{field}» имеет тип «Число». Введите конечное число.")
                elif type_by_field.get(field) == "дата":
                    value = _postgres_report_date(value)
                update_set[field] = value

            overrides = row.get("_formula_overrides")
            if isinstance(overrides, dict) and overrides:
                update_set["_formula_overrides"] = dict(overrides)
            else:
                update_unset["_formula_overrides"] = ""
            update = {"$set": update_set} if update_set else {}
            if update_unset:
                update["$unset"] = update_unset
            result = collection.update_one(
                {"$expr": {"$eq": [{"$toString": "$_id"}, str(row_id)]}, **current_query()},
                update,
            )
            if result.matched_count != 1:
                raise ValueError("Строка временного отчёта уже удалена.")

    def save_snapshot(event=None):
        if not can_save_current_report():
            return
        name = str(save_name_input.value or "").strip()
        if not name:
            notify_user("Укажите наименование отчёта.", "warning")
            return
        try:
            save_temporary_table_changes()
            saved_reports.update_one(
                {"user_id": user_id, "page_id": page_id, "report_run_id": state["run_id"]},
                {"$set": {"saved": True, "name": name, "saved_at": utc_now()}},
            )
            save_dialog.open = False
            refresh_saved_reports()
            # Сразу выбираем только что сохранённый снимок: пользователь
            # продолжает работать уже с постоянным отчётом.
            saved_select.value = state["run_id"]
            if (
                calculations["state"]["rules"].get("columns")
                or calculations["state"]["rules"].get("cells")
            ):
                # Снимок становится постоянным: фиксируем актуальные результаты формул.
                document.add_next_tick_callback(calculations["calculate"])
        except (*POSTGRES_ERRORS, TypeError, ValueError) as error:
            notify_user(f"Не удалось сохранить отчёт: {error}", "error")

    def open_table_settings(event=None):
        """Открывает редактор с актуальными параметрами отчёта."""
        if not is_admin:
            return
        settings["editor"].value = {
            "columns": [dict(item) for item in state["table_settings"]],
            "filters": [dict(item) for item in state["filter_specs"]],
            "row_formatting": [dict(item) for item in state["row_formatting"]],
        }
        settings["mode"].value = "Просмотр"
        settings["editor"].mode = "view"
        settings["page_size"].value = state["page_size"]
        settings["dialog"].open = True

    def save_settings(event=None):
        if not is_admin:
            return
        try:
            value = settings["editor"].value or {}
            columns = normalize_report_columns(
                value.get("columns", []), state["schema_columns"],
                state["column_types"], strict=True,
            )
            previous_types = {
                item["field"]: item["type"] for item in state["table_settings"]
                if "action" not in item
            }
            for item in columns:
                if ("action" not in item and item["field"] in previous_types
                        and item["type"] != previous_types[item["field"]]):
                    raise ValueError(
                        f"Тип столбца «{item['field']}» нельзя менять в настройках. "
                        "Удалите столбец и создайте его с новым типом."
                    )
            for item in action_columns(columns):
                if item["action"]["kind"] == "table":
                    target = get_page_by_name(item["action"]["target_page"])
                    if resolve_target_table(target) is None:
                        raise ValueError(f"Страница для кнопки «{item['title']}» недоступна.")
            row_formatting = normalize_row_formatting(
                value.get("row_formatting", []), state["schema_columns"], strict=True,
            )
            specs = normalize_report_filter_specs(value.get("filters", []), strict=True)
            new_page_size = normalize_table_page_size(
                settings["page_size"].value, strict=True
            )
            old_actions = {item["field"] for item in action_columns(state["table_settings"])}
            settings_collection.update_one({"_id": settings_id}, {"$set": {
                "collection": collection_name, "columns": columns, "filters": specs,
                "row_formatting": row_formatting,
                "page_size": new_page_size, "updated_at": utc_now(),
            }}, upsert=True)
            state["table_settings"], state["row_formatting"], state["filter_specs"] = columns, row_formatting, specs
            state["page_size"] = new_page_size
            state["filters"] = create_report_filter_definitions(database, specs)
            frame = table.value.drop(columns=list(old_actions), errors="ignore")
            frame = order_dataframe_columns(with_action_columns(frame, columns), columns)
            apply_table_settings(
                table, frame, columns, database,
                editable_table_configuration(columns),
            )
            set_table_header_filters(table, prefilters_enabled, data_column_settings(columns))
            apply_table_formatting(table, columns, row_formatting)
            table.page_size = new_page_size
            table.disabled = not can_update
            table.editors = editable_report_editors(columns)
            render_filters()
            # Оставляем диалог открытым, как в остальных таблицах: можно
            # продолжать переставлять элементы и применять изменения поэтапно.
            settings["editor"].value = {
                "columns": [dict(item) for item in columns],
                "filters": [dict(item) for item in specs],
                "row_formatting": [dict(item) for item in row_formatting],
            }
            notify_user("Параметры отчёта сохранены.", "success")
        except (*POSTGRES_ERRORS, ValueError, TypeError) as error:
            notify_user(str(error), "error")

    def valid_column_name(value):
        field = str(value or "").strip()
        if not field or field in {"_id", "report_user_id", "report_run_id", "_formula_overrides"}:
            raise ValueError("Укажите уникальный ключ, не являющийся техническим полем.")
        if field.startswith("$") or "." in field or "\x00" in field:
            raise ValueError("Ключ не должен содержать точку, нулевой символ или начинаться с $.")
        return field

    def open_add_column(event=None):
        if not is_admin:
            return
        column_title_input.value = ""
        column_name_input.value = ""
        column_type_input.value = "строка"
        column_lookup_editor.value = [{"table": "", "_sid": "_sid", "name": "name"}]
        column_lookup_editor.selection = []
        source_options = {
            f"{item['title']} ({item['field']})": item["field"]
            for item in state["table_settings"] if "action" not in item
        }
        column_source_input.options = source_options
        column_source_input.value = next(iter(source_options.values()), None)
        pages = [item for item in list_pages() if resolve_target_table(item) is not None]
        column_target_input.data = {
            "Шаблоны таблиц": [
                {"id": item["name"], "name": f"{item.get('label') or item['name']} ({item['name']})"}
                for item in pages if resolve_target_table(item)["kind"] == "template"
            ],
            "Табличные страницы": [
                {"id": item["name"], "name": f"{item.get('label') or item['name']} ({item['name']})"}
                for item in pages if resolve_target_table(item)["kind"] != "template"
            ],
        }
        column_target_input.value = None
        column_dialog.title = "Новый столбец"
        update_add_column_fields()
        column_dialog.open = True

    def update_add_column_fields(event=None):
        kind = column_type_input.value
        widgets = [column_title_input, column_name_input, column_type_input]
        if kind == "список":
            widgets.append(column_lookup_editor)
        if kind in {"bt_json", "bt_tables"}:
            column_source_input.label = (
                "Столбец с JSON" if kind == "bt_json" else "Столбец с фильтрами"
            )
            widgets.append(column_source_input)
        if kind == "bt_tables":
            widgets.append(column_target_input)
            widgets.append(pn.pane.Markdown(
                'В столбце фильтров укажите JSON вида `{"поле": "значение"}` '
                'или список объектов с `field`, `type` и `value`.',
                margin=(0, 0, 4, 0),
            ))
        column_dialog.objects = [*widgets, pn.Row(column_confirm, column_cancel)]

    def add_column(event=None):
        try:
            if not is_admin:
                return
            if not str(column_name_input.value or "").strip():
                column_name_input.value = normalize_name(column_title_input.value or "")
            field = valid_column_name(column_name_input.value)
            if field in {item["field"] for item in state["table_settings"]}:
                raise ValueError(f"Столбец «{field}» уже существует.")
            title = str(column_title_input.value or field).strip()
            kind = column_type_input.value
            if kind in {"bt_json", "bt_tables"}:
                source = str(column_source_input.value or "").strip()
                if source not in state["schema_columns"]:
                    raise ValueError("Выберите существующий столбец с данными.")
                action = {"kind": "json" if kind == "bt_json" else "table",
                          "source_field": source}
                if kind == "bt_tables":
                    target = str(column_target_input.value or "").strip()
                    page = get_page_by_name(target)
                    if resolve_target_table(page) is None:
                        raise ValueError("Выберите доступную табличную страницу.")
                    action["target_page"] = target
                candidate = {
                    "field": field, "title": title, "width": 70,
                    "visible": True, "editable": False, "filter": False,
                    "text_align": "center", "header_align": "center",
                    "type": kind, "action": action,
                }
                columns = normalize_report_columns(
                    [*state["table_settings"], candidate],
                    state["schema_columns"], state["column_types"], strict=True,
                )
                settings_collection.update_one({"_id": settings_id}, {"$set": {
                    "columns": columns, "filters": state["filter_specs"],
                    "row_formatting": state["row_formatting"],
                    "page_size": state["page_size"], "updated_at": utc_now(),
                }}, upsert=True)
                state["table_settings"] = columns
                frame = with_action_columns(table.value, columns)
                table.value = order_dataframe_columns(frame, columns)
                apply_table_settings(table, table.value, columns, database,
                                     editable_table_configuration(columns))
                set_table_header_filters(table, prefilters_enabled, data_column_settings(columns))
                column_dialog.open = False
                notify_user(f"Столбец «{title}» создан.", "success")
                return
            python_type = {
                "число": float, "дата": datetime, "boolean": bool,
                "список": object, JSON_COLUMN_TYPE: dict,
            }.get(kind, str)
            column_setting = default_table_column_setting(
                field, {**state["column_types"], field: {python_type}}
            )
            column_setting["type"] = column_type_input.value
            column_setting["title"] = title
            if kind == "список":
                if not isinstance(column_lookup_editor.value, list):
                    raise ValueError("Настройки списка должны быть JSON-списком.")
                type_format = normalize_reference_formats(
                    column_lookup_editor.value, strict=True,
                )
                load_lookup_options(database, type_format)
                column_setting["type_format"] = type_format
                column_setting["width"] = 220
            new_columns = [*state["table_settings"], column_setting]
            collection.add_column(column_setting, settings_id, {
                "collection": collection_name, "columns": new_columns,
                "filters": state["filter_specs"],
                "row_formatting": state["row_formatting"],
                "page_size": state["page_size"], "updated_at": utc_now(),
            })
            state["schema_columns"].append(field)
            state["column_types"][field] = {python_type}
            state["table_settings"] = new_columns
            frame = table.value.copy(deep=True)
            frame[field] = None
            # Новая ссылка на DataFrame нужна Panel, чтобы зарегистрировать
            # колонку в Bokeh-модели до пересборки конфигурации Tabulator.
            table.value = frame
            apply_table_settings(
                table, frame, state["table_settings"], database,
                editable_table_configuration(state["table_settings"]),
            )
            table.editors = editable_report_editors(new_columns)
            column_dialog.open = False
            notify_user(f"Столбец «{field}» создан.", "success")
        except (*POSTGRES_ERRORS, ValueError) as error:
            notify_user(str(error), "error")

    def open_delete_column(event=None):
        if not is_admin:
            return
        choices = {
            f"{item['title']} ({item['field']})": item["field"]
            for item in state["table_settings"]
            if item["field"] not in {"_id", "report_user_id", "report_run_id", "_formula_overrides"}
        }
        if not choices:
            notify_user("Нет столбцов, доступных для удаления.", "warning")
            return
        column_delete_input.options = choices
        column_delete_input.value = next(iter(choices.values()))
        column_dialog.title = "Удалить столбец"
        column_dialog.objects = [
            column_delete_input,
            pn.Row(column_delete_confirm, column_cancel),
        ]
        column_dialog.open = True

    def delete_column(event=None):
        try:
            if not is_admin:
                return
            field = valid_column_name(column_delete_input.value)
            action = next((item for item in state["table_settings"]
                           if item["field"] == field and "action" in item), None)
            if action is None:
                if any(item["action"]["source_field"] == field
                       or field in item["action"].get("condition", {})
                       for item in action_columns(state["table_settings"])):
                    raise ValueError("Столбец используется кнопкой. Сначала измените или удалите кнопку.")
            new_columns = [item for item in state["table_settings"] if item["field"] != field]
            new_formatting = [
                rule for rule in state["row_formatting"]
                if field not in rule["condition"]
            ]
            settings_values = {
                "collection": collection_name, "columns": new_columns,
                "filters": state["filter_specs"], "row_formatting": new_formatting,
                "page_size": state["page_size"], "updated_at": utc_now(),
            }
            if action is None:
                collection.drop_column(field, settings_id, settings_values)
                state["schema_columns"].remove(field)
                state["column_types"].pop(field, None)
            else:
                settings_collection.update_one(
                    {"_id": settings_id}, {"$set": settings_values}, upsert=True
                )
            state["table_settings"] = new_columns
            state["row_formatting"] = new_formatting
            table.value = table.value.drop(columns=[field], errors="ignore")
            apply_table_settings(
                table, table.value, state["table_settings"], database,
                editable_table_configuration(state["table_settings"]),
            )
            table.editors = editable_report_editors(new_columns)
            set_table_header_filters(
                table, prefilters_enabled, data_column_settings(state["table_settings"])
            )
            apply_table_formatting(table, state["table_settings"], state["row_formatting"])
            column_dialog.open = False
            notify_user(f"Столбец «{field}» удалён.", "success")
        except (*POSTGRES_ERRORS, ValueError) as error:
            notify_user(str(error), "error")

    def persist_edits(event):
        if (
            not can_update
            or state["editing"]
            or state["syncing"]
            or event.new is None
        ):
            return
        old = event.old if event.old is not None else empty_dataframe(state["schema_columns"])
        if len(old) != len(event.new) or "_id" not in event.new:
            return

        # Несохранённый запуск — только предпросмотр: PostgreSQL не меняем.
        if not (state["run_id"] and state["run_id"] in state["saved"]):
            return

        def is_empty(value):
            if is_missing_value(value):
                return True
            if isinstance(value, str):
                return not value.strip()
            return False

        def has_formula(row, field):
            rules = calculations["state"]["rules"]
            key_field = rules.get("key_field", "_id")
            key = str(row.get(key_field, ""))
            return (
                field in rules.get("columns", {})
                or field in rules.get("cells", {}).get(key, {})
            )

        try:
            state["editing"] = True
            old_rows = old.set_index("_id", drop=False) if "_id" in old else old
            should_recalculate = False
            override_changed = False
            for index, row in event.new.iterrows():
                row_id = row.get("_id")
                if row_id not in old_rows.index:
                    # Новые строки появились при программной загрузке, а не через ввод.
                    continue
                before = old_rows.loc[row_id]
                changes = {
                    field: row[field]
                    for field in event.new.columns
                    if field not in {
                        "_id", "report_user_id", "report_run_id", "_formula_overrides"
                    }
                    and field not in {item["field"] for item in action_columns(state["table_settings"])}
                    and field in before.index and not values_equal(row[field], before[field])
                }
                if changes:
                    raw_overrides = row.get("_formula_overrides")
                    overrides = (
                        dict(raw_overrides)
                        if isinstance(raw_overrides, dict)
                        else {}
                    )
                    update_set = {
                        field: _postgres_report_date(value)
                        if next((item.get("type") for item in state["table_settings"]
                                 if item["field"] == field), None) == "дата"
                        and not is_empty(value) else value
                        for field, value in changes.items()
                    }
                    update_unset = {}
                    for field, value in changes.items():
                        if not has_formula(row, field):
                            continue
                        if is_empty(value):
                            overrides.pop(field, None)
                            update_unset[f"_formula_overrides.{field}"] = ""
                        else:
                            overrides[field] = True
                            update_set[f"_formula_overrides.{field}"] = True
                        override_changed = True
                    event.new.at[index, "_formula_overrides"] = overrides
                    update = {"$set": update_set}
                    if update_unset:
                        update["$unset"] = update_unset
                    collection.update_one(
                        {"$expr": {"$eq": [{"$toString": "$_id"}, str(row["_id"])]}, **current_query()},
                        update,
                    )
                    # Любое изменение может быть входом для другой формулы.
                    should_recalculate = should_recalculate or bool(
                        calculations["state"]["rules"].get("columns")
                        or calculations["state"]["rules"].get("cells")
                    )
            if override_changed:
                # Передаём новый флаг в браузер до пересчёта формул.
                table.param.trigger("value")
            if should_recalculate:
                document.add_next_tick_callback(calculations["calculate"])
        except (*POSTGRES_ERRORS, ValueError) as error:
            notify_user(f"Не удалось сохранить изменение: {error}", "error")
            load_table()
        finally:
            state["editing"] = False

    def persist_manual_edit(event):
        """Фиксирует подтверждённое Enter ручное изменение одной ячейки.

        ``on_edit`` надёжнее watcher-а DataFrame: событие содержит введённое
        значение до того, как JavaScript-форматтер перерисует формульную ячейку.
        """
        field = str(event.column)
        technical_fields = {"_id", "report_user_id", "report_run_id", "_formula_overrides"}
        if (
            not can_update
            or state["editing"]
            or state["syncing"]
            or current_report_is_calculating()
            or field in technical_fields
            or not next(
                (item.get("editable", True) for item in state["table_settings"]
                 if item["field"] == field),
                False,
            )
            or not state["run_id"]
        ):
            return
        try:
            row = table.value.iloc[event.row]
            row_id = row["_id"]
            rules = calculations["state"]["rules"]
            key = str(row.get(rules.get("key_field", "_id"), ""))
            is_formula = (
                field in rules.get("columns", {})
                or field in rules.get("cells", {}).get(key, {})
            )
            value = event.value
            scalar_value = getattr(value, "item", None)
            if callable(scalar_value):
                value = scalar_value()
            empty = is_missing_value(value) or (
                isinstance(value, str) and not value.strip()
            )
            if empty:
                # Не возвращаем NaN обратно в DataFrame после очистки ячейки:
                # Tabulator должен отобразить её пустой.
                value = None
            if not empty:
                column_setting = next(
                    (item for item in state["table_settings"] if item["field"] == field),
                    {},
                )
                if column_setting.get("type") == "число":
                    if isinstance(value, bool):
                        raise ValueError(f"Поле «{field}» имеет тип «Число». Введите число.")
                    if isinstance(value, (int, float)):
                        if not math.isfinite(value):
                            raise ValueError(f"Поле «{field}» имеет тип «Число». Введите конечное число.")
                        value = int(value) if isinstance(value, float) and value.is_integer() else value
                    else:
                        try:
                            value = parse_amount(str(value))
                        except (TypeError, ValueError) as error:
                            raise ValueError(
                                f"Поле «{field}» имеет тип «Число». Введите корректное число."
                            ) from error
                    if not math.isfinite(value):
                        raise ValueError(f"Поле «{field}» имеет тип «Число». Введите конечное число.")
                elif column_setting.get("type") == "дата":
                    value = _report_date_string(value)
            raw_overrides = row.get("_formula_overrides")
            overrides = dict(raw_overrides) if isinstance(raw_overrides, dict) else {}
            update_set, update_unset = {}, {}

            if empty:
                update_unset[field] = ""
                if is_formula:
                    overrides.pop(field, None)
                    update_unset[f"_formula_overrides.{field}"] = ""
            else:
                update_set[field] = (
                    _postgres_report_date(value)
                    if column_setting.get("type") == "дата" else value
                )
                if is_formula:
                    overrides[field] = True
                    update_set[f"_formula_overrides.{field}"] = True

            update = {"$set": update_set} if update_set else {}
            if update_unset:
                update["$unset"] = update_unset
            # До первого сохранения правка живёт в таблице. Её вместе с
            # флагом ручного переопределения запишет ``save_snapshot``.
            # У сохранённого отчёта изменения, как и прежде, пишутся сразу.
            if state["run_id"] in state["saved"]:
                result = collection.update_one(
                    {"$expr": {"$eq": [{"$toString": "$_id"}, str(row_id)]}, **current_query()},
                    update,
                )
                if result.matched_count != 1:
                    raise ValueError("Строка отчёта уже удалена.")

            # Panel Tabulator не может записать dict через ``table.patch``:
            # pandas воспринимает его как Series. Обновляем DataFrame целиком,
            # чтобы formatter сразу увидел флаг ручной правки.
            updated_frame = table.value.copy(deep=True)
            # После пустого значения Pandas может восстановить строгий
            # ``string`` dtype. В интерфейсе колонка должна принимать и int,
            # и float, хотя в PostgreSQL значение уже нормализовано выше.
            updated_frame[field] = updated_frame[field].astype(object)
            updated_frame.iat[event.row, updated_frame.columns.get_loc(field)] = value
            updated_frame.iat[
                event.row, updated_frame.columns.get_loc("_formula_overrides")
            ] = overrides
            table.value = updated_frame
            if rules.get("columns") or rules.get("cells"):
                document.add_next_tick_callback(calculations["calculate"])
        except (*POSTGRES_ERRORS, TypeError, ValueError, IndexError) as error:
            notify_user(f"Не удалось сохранить изменение: {error}", "error")
            load_table()

    def open_action(event):
        setting = next(
            (item for item in action_columns(state["table_settings"])
             if item["field"] == event.column), None,
        )
        if setting is None:
            return
        try:
            row = table.value.iloc[event.row]
            action = setting["action"]
            if not action_condition_matches(row, action.get("condition")):
                return
            value = row.get(action["source_field"])
            if is_missing_value(value) or (isinstance(value, str) and not value.strip()):
                raise ValueError("В выбранной строке нет данных для кнопки.")
            if action["kind"] == "json":
                if isinstance(value, str):
                    try:
                        value = json_util.loads(value)
                    except (TypeError, ValueError):
                        pass
                value = value if isinstance(value, (dict, list)) else {"value": value}
                action_json_mode.value = "view"
                action_json_editor.selection = []
                action_json_editor.value = json.loads(json_util.dumps(value, ensure_ascii=False))
                action_json_dialog.title = setting["title"]
                action_json_dialog.open = True
                return

            target_name = action["target_page"]
            target = get_page_by_name(target_name)
            access = get_user_access(user_id)
            target_spec = resolve_target_table(target)
            if (target_spec is None
                    or not access["user"] or not access["user"].get("active", False)
                    or not (access["is_admin"] or target["id"] in access["page_ids"])):
                raise ValueError("Нет доступа к указанной странице таблицы.")
            target_collection = target_spec["collection_name"]
            target_database, target_records, target_settings_collection = get_postgres_table_resources(target_collection)
            target_schema, target_types = discover_schema(target_records)
            if target_spec["kind"] == "registry" and "otchetnyy_period" not in target_schema:
                target_schema.append("otchetnyy_period")
                target_types["otchetnyy_period"] = {datetime}
            target_settings = load_ui_settings(
                target_settings_collection, target_schema, target_types,
                target_spec["settings_id"],
                default_load_mode=target_spec["default_load_mode"],
            )
            definitions = create_filter_definitions(
                target_records, target_database, target_settings["filters"],
            )
            filters = parse_row_filters(value, definitions)
            configured = {(item["field"], item["type"]) for item in definitions}
            if any((item["field"], item["type"]) not in configured for item in filters):
                raise ValueError("Фильтры строки не совпадают с фильтрами выбранной страницы.")
            if not restore_filter_state(definitions, filters, restore_current_date=True):
                raise ValueError("Не удалось применить фильтры из выбранной строки.")
            query = build_query(definitions)
            if not query:
                raise ValueError("Фильтры строки не задают условия отбора.")
            if target_spec["kind"] == "kassa":
                from reestr_provodok_kassa import build_kassa_query
                query = build_kassa_query(definitions)
            current_filters = collect_filter_state(definitions)
            validate_applied_filters(filters, current_filters)
            target_table = create_table(
                empty_dataframe(target_schema), target_settings["columns"],
                target_database, target_settings["page_size"],
                target_settings["row_formatting"],
                calculations=target_settings.get("javascript"),
            )
            set_table_header_filters(target_table, False)
            target_table.stylesheets = [
                *target_table.stylesheets,
                ":host {height:65vh!important;}",
                ":host .tabulator {height:100%!important;}",
            ]
            href = escape(target_page_url(target_name, current_filters), quote=True)
            tab_button = pn.pane.HTML(
                f'<a href="{href}" target="_blank" rel="noopener noreferrer" '
                'style="display:inline-block;padding:8px 16px;border-radius:4px;'
                'background:#1976d2;color:white;text-decoration:none" '
                'role="button">Вкладка</a>',
                width=120, height=42,
            )
            action_table_content.objects = [
                pn.Row(pn.pane.Markdown("Загрузка данных…"), pn.Spacer(), tab_button),
                target_table,
            ]
            action_table_dialog.title = target.get("label") or target_name
            action_table_dialog.open = True
            action_request["revision"] += 1
            revision = action_request["revision"]

            async def load_action_table():
                try:
                    frame = await asyncio.to_thread(
                        fetch_dataframe, target_records, query, target_schema,
                        load_mode=target_settings["load_mode"],
                    )
                    if revision != action_request["revision"] or state["closed"]:
                        return
                    target_table.value = order_dataframe_columns(
                        frame, target_settings["columns"],
                    )
                    action_table_content.objects[0] = pn.Row(
                        pn.pane.Markdown(f"Строк: {len(frame)}"), pn.Spacer(), tab_button,
                    )
                except (*POSTGRES_ERRORS, ValueError) as error:
                    if revision == action_request["revision"] and not state["closed"]:
                        action_table_content.objects = [
                            pn.pane.Alert(f"Не удалось загрузить таблицу: {error}", alert_type="danger"),
                            tab_button,
                        ]

            pn.state.execute(load_action_table)
        except (*POSTGRES_ERRORS, ValueError, TypeError, IndexError, KeyError) as error:
            notify_user(str(error), "error")

    def sync(event=None):
        calculation = state["calculation"]
        if calculation is None:
            return
        run_id, future = calculation
        if not future.done():
            return
        state["calculation"] = None
        try:
            result = future.result() or {}
            message = result.get("message") or "Расчёт завершён."
            if run_id == state["run_id"] and not load_table(message):
                state["run_id"] = None
                report_progress.object = "Не удалось загрузить отчёт."
                return
            notify_user(message, "success")
            refresh_saved_reports()
        except Exception as error:  # Ошибку прикладного обработчика показываем пользователю.
            if run_id == state["run_id"] and table_workspace[0] is report_progress:
                state["run_id"] = None
                report_progress.object = "Не удалось сформировать отчёт."
            state["last_status"] = f"Ошибка расчёта: {error}"
            notify_user(state["last_status"], "error")
        finally:
            save_report_button.disabled = not can_save_current_report()

    def cleanup():
        state["closed"] = True
        executor.shutdown(wait=False, cancel_futures=False)

    def stop_periodic_callback():
        """Удаляет Bokeh PeriodicCallback при уходе со страницы."""
        try:
            document.remove_periodic_callback(callback)
        except (KeyError, ValueError, RuntimeError):
            # Callback уже мог быть удалён вместе с документом сессии.
            pass

    render_filters()
    refresh_saved_reports()
    filter_scroll = pn.Column(
        filter_controls,
        scroll="y-auto",
        sizing_mode="stretch_both",
        styles={"flex": "1 1 0", "min-height": "0"},
    )
    filter_actions = pn.Column(
        pn.layout.Divider(margin=(0, 0, 8, 0)),
        pn.Row(apply_button, reset_button, sizing_mode="stretch_width"),
        sizing_mode="stretch_width",
        styles={"flex": "0 0 auto"},
    )
    filter_panel = pn.Column(
        pn.pane.Markdown("## Фильтры", margin=0),
        filter_scroll,
        filter_actions,
        sizing_mode="stretch_both",
        margin=(8, 12),
        styles={"height": "calc(100% - 16px)", "min-height": "0"},
    )
    drawer = create_filter_drawer(
        filter_panel,
        filter_button,
        variant="persistent",
        drawer=calculations["drawer"],
    )
    drawer.sx = {
        "position": "absolute",
        "top": 0,
        "right": 0,
        "bottom": 0,
        "height": "100%",
    }
    drawer.sizing_mode = "stretch_height"
    drawer.stylesheets = [
        *drawer.stylesheets,
        f"""
        :host {{
            position: relative !important;
            flex: 0 0 auto !important;
            min-width: 0 !important;
            height: 100% !important;
        }}
        """,
    ]
    apply_button.on_click(apply_report)
    reset_button.on_click(reset_filters)
    prefilters_button.on_click(toggle_prefilters)
    save_report_button.on_click(open_save_dialog)
    save_confirm.on_click(save_snapshot)
    save_cancel.on_click(lambda event: setattr(save_dialog, "open", False))
    add_column_button.on_click(open_add_column)
    column_type_input.param.watch(update_add_column_fields, "value")
    column_confirm.on_click(add_column)
    delete_column_button.on_click(open_delete_column)
    column_delete_confirm.on_click(delete_column)
    column_cancel.on_click(lambda event: setattr(column_dialog, "open", False))
    open_saved_button.on_click(open_saved)
    delete_saved_button.on_click(delete_saved)
    saved_select.param.watch(lambda event: refresh_saved_reports(), "value")
    table.on_edit(persist_manual_edit)
    table.on_click(open_action)
    settings["button"].on_click(open_table_settings)
    settings["save_button"].on_click(save_settings)
    callback = document.add_periodic_callback(sync, SYNC_PERIOD_MS)
    register_cleanup = context.get("register_page_cleanup")
    if callable(register_cleanup):
        register_cleanup(lambda: (stop_periodic_callback(), cleanup()))

    left_actions = pmui.Row(
        add_column_button, delete_column_button,
        pn.pane.HTML(
            '<div style="height:24px;border-left:1px solid #bdbdbd"></div>',
            width=13, height=28, sizing_mode="fixed",
        ),
        saved_select, save_report_button, open_saved_button, delete_saved_button,
        align="center", height=56, sizing_mode="fixed",
        sx={"display": "flex", "alignItems": "center", "flexWrap": "nowrap"},
    )
    right_actions = pmui.Row(
        prefilters_button, filter_button, settings["button"], calculations["button"],
        align="center", height=56, sizing_mode="fixed",
        sx={"display": "flex", "alignItems": "center", "flexWrap": "nowrap"},
    )
    table_toolbar = pmui.Row(
        left_actions,
        pn.Spacer(sizing_mode="stretch_width"),
        right_actions,
        sizing_mode="stretch_width",
        height=58,
        sx={
            "backgroundColor": "rgba(0, 0, 0, 0.14)",
            "borderRadius": 1,
            "display": "flex",
            "alignItems": "center",
            "flexWrap": "nowrap",
        },
    )
    table_workspace = pmui.Row(
        table,
        drawer,
        sizing_mode="stretch_both",
        styles={"flex": "1 1 0", "min-height": "0", "overflow": "hidden"},
    )
    table_panel = pmui.Column(
        table_toolbar,
        table_workspace,
        sizing_mode="stretch_both",
        margin=(8, 12),
        styles={"flex": "1 1 0", "min-height": "0", "overflow": "hidden"},
    )
    return pmui.Column(
        table_panel,
        settings["dialog"],
        calculations["bridge"],
        calculations["output"],
        save_dialog,
        column_dialog,
        action_json_dialog,
        action_table_dialog,
        sizing_mode="stretch_both",
        styles={"height": "100%", "min-height": "0"},
    )


def create_app(context=None):
    return create_page(context)
