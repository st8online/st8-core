# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

import asyncio
import logging
import os
from datetime import datetime

import pandas as pd
import panel as pn
import panel_material_ui as pmui
import param
from bokeh.events import ConnectionLost
from psycopg import Error as PostgresError
from redis.exceptions import RedisError

from settings_theme_page import ThemeSession
from app_common import (
    apply_table_reconciliation,
    bind_column_key_autofill,
    JSON_COLUMN_TYPE,
    json_data_editor,
    set_sync_status,
    DEFAULT_CALENDAR_VIEWS,
    DEFAULT_DATE_FORMAT,
    LOAD_MODE_FILTERED,
    RussianDatePicker,
    TomSelectWidget,
    apply_table_settings,
    apply_table_formatting,
    normalize_row_formatting,
    build_query,
    build_table_configuration,
    collect_filter_state,
    configure_panel,
    create_filter_definitions,
    create_filter_drawer,
    create_table,
    create_table_workspace,
    create_table_settings_components,
    create_calculation_controls,
    default_table_column_setting,
    discover_schema,
    empty_dataframe,
    fetch_dataframe,
    filter_control_objects,
    load_ui_settings,
    load_lookup_options,
    normalize_filter_specs,
    normalize_name,
    normalize_calendar_views,
    normalize_date_format,
    normalize_load_mode,
    normalize_reference_formats,
    normalize_table_page_size,
    normalize_table_settings,
    notify,
    order_dataframe_columns,
    prepare_table_sync,
    query_can_load,
    reset_definition,
    restore_filter_state,
    save_ui_settings,
    session_is_connected,
    set_table_header_filters,
    status_markdown as common_status_markdown,
)
from app_db import (
    change_table_column,
    delete_user_filter_state,
    get_postgres_table_resources,
    load_user_filter_state,
    new_id,
    save_user_filter_state,
    write_action_log,
)
from filter_url import cache_url_filters, read_filter_url, write_filter_url


DEFAULT_LOAD_MODE = LOAD_MODE_FILTERED
SYNC_PERIOD_MS = int(os.getenv("SYNC_PERIOD_MS", "30000"))
COLUMN_TYPE_OPTIONS = {
    JSON_COLUMN_TYPE: JSON_COLUMN_TYPE,
    "Строка": "строка",
    "_sid": "_sid",
    "Число": "число",
    "Дата": "дата",
    "Bool": "boolean",
    "Селект": "список",
    "Мультиселект": "мультисписок",
}
COLUMN_PYTHON_TYPES = {
    JSON_COLUMN_TYPE: dict,
    "строка": str,
    "_sid": str,
    "число": float,
    "дата": datetime,
    "boolean": bool,
    "список": object,
    "мультисписок": list,
}
LOOKUP_REFERENCE_DEFAULT = [
    {"table": "", "_sid": "_sid", "name": "name"}
]

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
)


class CompatibleJSONEditor(pn.widgets.JSONEditor):
    """JSONEditor без ошибочного ограничения типа browser selection в Panel 1.9."""

    selection = param.List(default=[], item_type=object)


def create_error_view(error, collection_name=None):
    """Возвращает встраиваемое сообщение о недоступности PostgreSQL."""
    target = collection_name or "таблицу"
    return pn.Column(
        pn.pane.Alert(
            f"Не удалось открыть {target}.",
            alert_type="danger",
        ),
        pn.pane.Markdown(f"`{type(error).__name__}: {error}`"),
        sizing_mode="stretch_width",
    )


def date_calendar_editor():
    """Создаёт нативный календарный редактор для даты в Tabulator."""
    return pn.io.JSCode(
        r"""
        function(cell, onRendered, success, cancel, editorParams) {
          const input = document.createElement("input");
          input.type = "date";
          input.style.width = "100%";
          input.style.height = "100%";
          input.style.padding = "4px";
          input.style.boxSizing = "border-box";
          input.style.border = "0";

          const raw = cell.getValue();
          const pad = (value) => String(value).padStart(2, "0");
          const normalizedDate = (value) => {
            if (value === null || value === undefined || value === "") return "";
            if (typeof value === "string") {
              const match = value.match(/^(\d{4}-\d{2}-\d{2})/);
              if (match) return match[1];
            }
            const date = new Date(value);
            if (Number.isNaN(date.getTime())) return "";
            return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
          };

          input.value = normalizedDate(raw);
          let finished = false;
          const commit = () => {
            if (finished) return;
            finished = true;
            success(input.value);
          };
          const abort = () => {
            if (finished) return;
            finished = true;
            cancel();
          };

          onRendered(() => {
            input.focus({preventScroll: true});
            try {
              if (typeof input.showPicker === "function") input.showPicker();
            } catch (error) {
              // В некоторых браузерах календарь открывается по иконке поля.
            }
          });
          input.addEventListener("change", commit);
          input.addEventListener("blur", () => setTimeout(commit, 0));
          input.addEventListener("keydown", (event) => {
            if (event.key === "Enter") commit();
            if (event.key === "Escape") abort();
          });
          return input;
        }
        """
    )


def build_table_editors(settings, display_maps=None):
    """Подбирает редактор Tabulator для каждого типа пользовательской колонки."""
    display_maps = display_maps or {}
    editors = {"_id": None}
    for item in settings:
        field = item["field"]
        if field == "_id" or not item.get("editable", True):
            continue
        column_type = item.get("type")
        if column_type == "boolean":
            editors[field] = "tickCross"
        elif column_type == "число":
            editors[field] = "number"
        elif column_type == JSON_COLUMN_TYPE:
            editors[field] = json_data_editor()
        elif column_type == "текст":
            editors[field] = "textarea"
        elif column_type == "дата":
            editors[field] = date_calendar_editor()
        elif column_type in {"список", "мультисписок"}:
            params = {"values": display_maps.get(field, {})}
            if column_type == "мультисписок":
                params["multiselect"] = True
            editors[field] = {"type": "list", **params}
        else:
            editors[field] = "input"
    return editors


def normalize_editable_frame(frame, settings):
    """Приводит даты к единому браузерному формату ``YYYY-MM-DD``.

    Bokeh передаёт datetime в JavaScript как число миллисекунд, а календарный
    редактор возвращает строку. Единый строковый dtype позволяет безопасно
    редактировать и синхронизировать одну колонку без конфликтов pandas/Bokeh.
    """
    normalized = frame.copy(deep=True)
    date_fields = {
        item["field"] for item in settings if item.get("type") == "дата"
    }
    for field in date_fields:
        if field not in normalized.columns:
            continue

        def iso_date(value):
            if value is None or value is pd.NA:
                return None
            try:
                if pd.isna(value):
                    return None
            except (TypeError, ValueError):
                pass
            try:
                converted = pd.to_datetime(value, errors="raise")
            except (TypeError, ValueError):
                return str(value)
            if pd.isna(converted):
                return None
            return converted.strftime("%Y-%m-%d")

        normalized[field] = normalized[field].map(iso_date).astype(object)
    return normalized


def create_app(context=None):
    """Создаёт страницу редактирования таблицы из параметров пункта меню."""
    context = context or {}
    theme = context.get("theme") or ThemeSession()
    is_admin = bool(context.get("is_admin", False))
    configured_actions = context.get("edit_actions")
    edit_actions = set(
        ("create", "update", "delete")
        if configured_actions is None or is_admin
        else configured_actions
    )
    can_create = "create" in edit_actions
    can_update = "update" in edit_actions
    can_delete = "delete" in edit_actions
    page = context.get("page") or {}
    page_name = str(page.get("name") or "").strip()
    collection_name = str(page.get("collection_name") or "").strip()
    if not page_name:
        return create_error_view(ValueError("Для шаблонной страницы не указан name."))
    if not collection_name:
        return create_error_view(
            ValueError("Для шаблонной страницы не указана таблица PostgreSQL.")
        )

    ui_settings_document_id = f"{page_name}:{collection_name}"
    logger = logging.getLogger(f"table-edit-form.{page_name}.{collection_name}")

    def status_markdown(row_count, message=None, error=False):
        kwargs = {"error": error, "collection_name": collection_name}
        if message is not None:
            kwargs["message"] = message
        return common_status_markdown(row_count, **kwargs)

    user_id = str(context.get("user_id") or "").strip()
    configure_panel()
    document = pn.state.curdoc
    try:
        database, collection, settings_collection = get_postgres_table_resources(
            collection_name, actor_id=user_id,
        )
        schema_columns, column_types = discover_schema(collection)
        ui_settings = load_ui_settings(
            settings_collection,
            schema_columns,
            column_types,
            ui_settings_document_id,
            default_load_mode=DEFAULT_LOAD_MODE,
        )
        saved_specs = ui_settings["filters"]
        table_settings = ui_settings["columns"]
        load_mode = ui_settings["load_mode"]
        page_size = ui_settings["page_size"]
    except (PostgresError, ValueError) as error:
        logger.exception("PostgreSQL connection failed")
        return create_error_view(error, collection_name)

    configuration_error = None
    try:
        saved_filters = create_filter_definitions(collection, database, saved_specs)
    except (PostgresError, ValueError) as error:
        logger.warning("Loading saved filter configuration failed: %s", error)
        saved_filters = []
        configuration_error = str(error)

    url_filter_state = read_filter_url(page_name)
    if url_filter_state is not None:
        restore_filter_state(saved_filters, url_filter_state, restore_current_date=True)
    elif saved_filters and user_id:
        try:
            remembered_state = load_user_filter_state(
                user_id,
                page_name,
                collection_name,
            )
            if remembered_state is not None:
                restore_filter_state(saved_filters, remembered_state)
        except (RedisError, RuntimeError, TypeError, ValueError) as error:
            logger.warning("Loading remembered filters failed: %s", error)

    initial_frame = empty_dataframe(schema_columns)
    initial_query = None
    try:
        candidate_query = build_query(saved_filters)
        if query_can_load(saved_filters, candidate_query, load_mode):
            initial_query = candidate_query
    except (PostgresError, ValueError) as error:
        logger.warning("Preparing initial filtered load failed: %s", error)
        configuration_error = str(error)

    if url_filter_state is not None and initial_query is not None:
        cache_url_filters(
            user_id, page_name, collection_name, collect_filter_state(saved_filters)
        )

    initial_frame = order_dataframe_columns(initial_frame, table_settings)
    initial_frame = normalize_editable_frame(initial_frame, table_settings)
    table = create_table(initial_frame, table_settings, database, page_size, ui_settings["row_formatting"],
                         calculations=ui_settings.get("javascript", {"key_field": "_id", "columns": {}, "cells": {}}))
    table.disabled = True
    set_table_header_filters(table, False)
    table.stylesheets = [
        *table.stylesheets,
        f"""
        :host {{
            height: 100% !important;
            min-height: 0 !important;
        }}
        :host .tabulator {{
            height: 100% !important;
        }}
        """,
    ]
    if configuration_error:
        initial_status = status_markdown(
            0, f"ошибка настройки: {configuration_error}", True
        )
    elif initial_query is not None:
        initial_status = status_markdown(0, "загрузка по сохранённым фильтрам…")
    elif not saved_filters:
        initial_status = status_markdown(
            0, "данные не загружены · настройте фильтры"
        )
    else:
        initial_status = status_markdown(
            0, "данные не загружены · задайте значение фильтра"
        )
    set_sync_status(table, initial_status)
    # refresh = pn.widgets.Button(label="Обновить сейчас", color="light", width=150)
    refresh = pmui.IconButton(
                icon="autorenew",
                description="Обновить",
                margin=(0, 0, 0, 0),
                width=40,
                height=40,
                sizing_mode="fixed"
            )
    add_row_button = pmui.Button(
        label="Строка",
        icon="add",
        size="small",
        variant="text",
        disabled=not can_create,
        sizing_mode="fixed",
    )
    edit_rows_button = pmui.Button(
        label="Редактировать",
        icon="edit",
        size="small",
        variant="text",
        disabled=True,
        sizing_mode="fixed",
    )
    delete_rows_button = pmui.Button(
        label="Удалить строки",
        icon="delete",
        size="small",
        variant="text",
        color="error",
        disabled=True,
        sizing_mode="fixed",
    )
    add_column_button = pmui.Button(
        label="Столбец",
        icon="view_column",
        size="small",
        variant="text",
        disabled=not can_update,
        sizing_mode="fixed",
    )
    delete_column_button = pmui.Button(
        label="Удалить столбец",
        icon="delete_sweep",
        size="small",
        variant="text",
        color="error",
        disabled=not can_delete,
        sizing_mode="fixed",
    )
    bt_filtr = pmui.IconButton(
        icon="filter_alt",
        description="Фильтр",
        margin=(0, 0, 0, 0),
        width=40,
        height=40,
        sizing_mode="fixed"
    )
    calculations = create_calculation_controls(
        table, settings_collection, collection,
        ui_settings_document_id, [item["field"] for item in table_settings],
        ui_settings.get("javascript", {"key_field": "_id", "columns": {}, "cells": {}}), is_admin,
        on_saved=lambda: apply_filters(remember=False),
    )
    settings_components = create_table_settings_components(
        table_settings,
        saved_specs,
        load_mode,
        page_size,
    )
    table_settings_button = settings_components["button"]
    table_settings_button.visible = is_admin
    table_settings_mode = settings_components["mode"]
    table_load_mode = settings_components["load_mode"]
    table_page_size = settings_components["page_size"]
    table_json_editor = settings_components["editor"]
    save_table_settings_button = settings_components["save_button"]
    table_settings_dialog = settings_components["dialog"]
    state = {
        "specs": saved_specs,
        "filters": saved_filters,
        "table_settings": table_settings,
        "load_mode": load_mode,
        "page_size": page_size,
        "query": None,
        "frame": initial_frame.copy(deep=True),
        "syncing": False,
        "mutating": False,
        "revision": 0,
        "loading_filters": False,
        "form_mode": None,
        "form_row_ids": [],
        "form_widgets": {},
        "form_dirty": set(),
        "closed": False,
    }
    column_title_input = pmui.TextInput(
        label="Наименование",
        variant="standard",
        sizing_mode="stretch_width",
    )
    column_name_input = pmui.TextInput(
        label="Ключ столбца",
        placeholder="new_field",
        variant="standard",
        sizing_mode="stretch_width",
    )
    bind_column_key_autofill(column_title_input, column_name_input)
    column_type_input = pmui.Select(
        label="Тип данных",
        options=COLUMN_TYPE_OPTIONS,
        value="строка",
        variant="standard",
        sizing_mode="stretch_width",
    )
    lookup_editor_mode_input = pmui.Select(
        label="Режим редактирования справочника",
        options={"Редактор Json": "tree", "Редактор txt": "text"},
        value="tree",
        variant="standard",
        sizing_mode="stretch_width",
        visible=False,
    )
    date_format_input = pmui.TextInput(
        label="Формат отображения даты",
        value=DEFAULT_DATE_FORMAT,
        placeholder=DEFAULT_DATE_FORMAT,
        helper_text="Например: %d-%m-%Y или %d.%m.%Y",
        variant="standard",
        sizing_mode="stretch_width",
        visible=False,
    )
    calendar_views_input = pmui.MultiChoice(
        label="Уровни popup-календаря",
        options={"Год": "year", "Месяц": "month", "День": "day"},
        value=list(DEFAULT_CALENDAR_VIEWS),
        placeholder="Выберите уровни календаря",
        variant="standard",
        sizing_mode="stretch_width",
        visible=False,
    )
    lookup_json_editor = CompatibleJSONEditor(
        value=[],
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
        mode="tree",
        height=230,
        sizing_mode="stretch_width",
        visible=False,
    )
    add_column_confirm = pmui.Button(
        label="Создать", icon="add", color="primary"
    )
    dialog_cancel = pmui.Button(label="Отмена", variant="text")
    mutation_dialog = pmui.Dialog(
        sx={"& .MuiDialog-paper": {"width": 720, "maxWidth": 720}}
    )
    save_row_form_button = pmui.Button(
        label="Сохранить", icon="save", color="primary"
    )
    close_row_form_button = pmui.Button(label="Отмена", variant="text")
    row_form_actions = pmui.Row(save_row_form_button, close_row_form_button)
    row_form_dialog = pmui.Dialog(
        row_form_actions,
        open=False,
        show_close_button=True,
        close_on_click=False,
        width_option="md",
        sx={"& .MuiDialog-paper": {"maxHeight": "85vh"}},
    )
    delete_column_input = pmui.Select(
        label="Столбец",
        options={},
        variant="standard",
        sizing_mode="stretch_width",
    )
    filter_controls = pn.Column(sizing_mode="stretch_width")
    apply_button = pmui.Button(
        label="Применить",
        sizing_mode="stretch_width",
        margin=0,
    )
    reset_button = pmui.Button(
        label="Сбросить",
        color="secondary",
        sizing_mode="stretch_width",
        margin=0,
    )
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

    def editable_configuration(settings):
        """Возвращает конфигурацию таблицы без прямого редактирования ячеек."""
        return build_table_configuration(settings, database)

    def apply_editor_settings(frame, settings):
        """Применяет колонки, сохраняя режим редактирования таблицы."""
        frame = normalize_editable_frame(frame, settings)
        ordered = apply_table_settings(
            table,
            frame,
            settings,
            database,
            editable_configuration(settings),
        )
        table.editors = {}
        table.disabled = True
        set_table_header_filters(table, prefilters_enabled, settings)
        return ordered

    def save_current_ui_settings(columns=None, filters=None):
        """Сохраняет структуру страницы, включая пока ещё пустые колонки."""
        save_ui_settings(
            settings_collection,
            columns if columns is not None else state["table_settings"],
            filters if filters is not None else state["specs"],
            state["load_mode"],
            ui_settings_document_id,
            collection_name,
            state["page_size"],
        )

    def validate_column_name(value):
        """Проверяет ключ, который можно безопасно использовать в PostgreSQL."""
        field = str(value or "").strip()
        if not field:
            raise ValueError("Укажите ключ столбца.")
        if field == "_id":
            raise ValueError("Служебный столбец _id нельзя создать или удалить.")
        if field.startswith("$") or "." in field or "\x00" in field:
            raise ValueError("Ключ не должен начинаться с $ или содержать точку.")
        return field

    def is_empty_cell(value, field=None):
        """Определяет значения, для которых ключ документа должен отсутствовать."""
        if field is not None and any(
            item["field"] == field and item.get("type") == JSON_COLUMN_TYPE
            for item in state["table_settings"]
        ):
            return False
        if value is None or value is pd.NA:
            return True
        if isinstance(value, str):
            return not value.strip()
        if isinstance(value, (list, tuple, dict, set)):
            return not value
        try:
            return bool(pd.isna(value))
        except (TypeError, ValueError):
            return False

    def postgres_cell_value(field, value):
        """Преобразует значение согласно типу колонки перед записью в PostgreSQL."""
        if isinstance(value, pd.Timestamp):
            value = value.to_pydatetime()
        item = getattr(value, "item", None)
        if callable(item):
            try:
                value = item()
            except (TypeError, ValueError):
                pass

        setting = next(
            (
                item
                for item in state["table_settings"]
                if item["field"] == field
            ),
            {},
        )
        column_type = setting.get("type", "строка")
        if column_type in {"строка", "_sid"}:
            return str(value)
        if column_type == "число":
            if isinstance(value, bool):
                raise ValueError("Введите число.")
            if isinstance(value, str):
                normalized = value.strip().replace(" ", "").replace(",", ".")
                number = float(normalized)
                return int(number) if number.is_integer() else number
            return value
        if column_type == "дата":
            converted = pd.to_datetime(value, errors="raise")
            if pd.isna(converted):
                raise ValueError("Введите корректную дату.")
            return (
                converted.to_pydatetime()
                if isinstance(converted, pd.Timestamp)
                else converted
            )
        if column_type == "boolean":
            if isinstance(value, bool):
                return value
            if isinstance(value, str):
                normalized = value.strip().lower()
                if normalized in {"true", "1", "да"}:
                    return True
                if normalized in {"false", "0", "нет"}:
                    return False
            raise ValueError("Значение Bool должно быть true или false.")
        return value

    def selected_row_ids():
        frame = table.value
        positions = list(table.selection or [])
        if frame.empty or not positions:
            return []
        try:
            selected = frame.loc[positions]
        except KeyError:
            selected = frame.iloc[positions]
        if isinstance(selected, pd.Series):
            selected = selected.to_frame().T
        return selected["_id"].astype(str).tolist()

    def update_row_actions(event=None):
        delete_rows_button.disabled = not can_delete or not bool(table.selection)
        edit_rows_button.disabled = not can_update or not bool(table.selection)

    def close_mutation_dialog(event=None):
        mutation_dialog.open = False

    def update_column_type_fields(event=None):
        """Показывает дополнительные настройки выбранного типа столбца."""
        is_lookup = column_type_input.value in {"список", "мультисписок"}
        is_date = column_type_input.value == "дата"
        if is_lookup and not lookup_json_editor.value:
            lookup_json_editor.value = [dict(LOOKUP_REFERENCE_DEFAULT[0])]
        lookup_json_editor.selection = []
        lookup_editor_mode_input.visible = is_lookup
        lookup_json_editor.visible = is_lookup
        date_format_input.visible = is_date
        calendar_views_input.visible = is_date

    def update_lookup_editor_mode(event):
        lookup_json_editor.mode = event.new

    def create_form_widget(setting, value=None):
        """Создаёт поле формы согласно типу колонки."""
        field = setting["field"]
        title = setting.get("title", field)
        column_type = setting.get("type", "строка")
        empty = is_empty_cell(value)
        if column_type == JSON_COLUMN_TYPE:
            return pn.widgets.JSONEditor(
                name=title, value=value if isinstance(value, (dict, list, tuple, str)) or not empty else None, mode="tree",
                height=240, sizing_mode="stretch_width",
            )
        if column_type in {"список", "мультисписок"}:
            multiple = column_type == "мультисписок"
            return TomSelectWidget(
                label=title,
                placeholder="Выберите значение",
                data=load_lookup_options(database, setting.get("type_format"), prefer_first=True),
                value=([] if empty else list(value)) if multiple else (None if empty else value),
                multiple=multiple,
                margin=(4, 0),
                sizing_mode="stretch_width",
            )
        if column_type == "boolean":
            return pmui.Select(
                label=title,
                options={"— Пусто —": None, "Да": True, "Нет": False},
                value=None if empty else bool(value),
                variant="standard",
                sizing_mode="stretch_width",
            )
        if column_type == "дата":
            date_value = None
            if not empty:
                date_value = pd.to_datetime(value, errors="raise").date()
            return RussianDatePicker(
                label=title,
                value=date_value,
                date_format=setting.get("type_format", DEFAULT_DATE_FORMAT),
                views=setting.get("calendar_views", DEFAULT_CALENDAR_VIEWS),
                placeholder="Выберите дату",
                width=320,
            )
        if column_type == "текст":
            return pmui.TextAreaInput(
                label=title,
                value="" if empty else str(value),
                sizing_mode="stretch_width",
            )
        return pmui.TextInput(
            label=title,
            value="" if empty else str(value),
            variant="standard",
            sizing_mode="stretch_width",
        )

    def close_row_form(event=None):
        row_form_dialog.open = False
        state["form_mode"] = None
        state["form_row_ids"] = []
        state["form_widgets"] = {}
        state["form_dirty"] = set()

    def open_row_form(mode, row_ids=None, initial_row=None):
        """Открывает форму создания или редактирования документов."""
        widgets = {}
        state["form_dirty"] = set()
        for setting in state["table_settings"]:
            field = setting["field"]
            if field == "_id" or not setting.get("editable", True):
                continue
            value = None if initial_row is None else initial_row.get(field)
            if mode == "create" and setting.get("type") == "_sid":
                value = new_id()
            widget = create_form_widget(setting, value)
            widget.param.watch(
                lambda event, current_field=field: state["form_dirty"].add(
                    current_field
                ),
                "value",
            )
            widgets[field] = widget

        state["form_mode"] = mode
        state["form_row_ids"] = list(row_ids or [])
        state["form_widgets"] = widgets
        if mode == "create":
            title = "Создание строки"
            hint = "Заполните необходимые поля нового документа."
        elif len(state["form_row_ids"]) == 1:
            title = "Редактирование строки"
            hint = "Измените необходимые поля выбранного документа."
        else:
            title = f"Редактирование строк: {len(state['form_row_ids'])}"
            hint = (
                "Будут применены только заполненные поля. "
                "Пустые поля останутся без изменений."
            )
        row_form_dialog.title = title
        row_form_dialog.objects = [
            pn.pane.Markdown(hint),
            *widgets.values(),
            row_form_actions,
        ]
        row_form_dialog.open = True

    def open_create_row(event=None):
        if not can_create:
            notify("Недостаточно прав для создания строк", "error")
            return
        try:
            open_row_form("create")
        except (PostgresError, TypeError, ValueError) as error:
            logger.warning("Opening create form failed: %s", error)
            notify(str(error), "error")

    def open_edit_rows(event=None):
        if not can_update:
            notify("Недостаточно прав для изменения строк", "error")
            return
        row_ids = selected_row_ids()
        if not row_ids:
            notify("Выберите хотя бы одну строку.", "warning")
            return
        initial_row = None
        if len(row_ids) == 1:
            rows = table.value[table.value["_id"].astype(str) == row_ids[0]]
            if not rows.empty:
                initial_row = rows.iloc[0].to_dict()
        try:
            open_row_form("edit", row_ids, initial_row)
        except (PostgresError, TypeError, ValueError) as error:
            logger.warning("Opening edit form failed: %s", error)
            notify(str(error), "error")

    def save_row_form(event=None):
        """Создаёт документ либо применяет изменения к выбранным документам."""
        mode = state["form_mode"]
        if mode not in {"create", "edit"} or state["mutating"]:
            return
        row_ids = state["form_row_ids"]
        batch = mode == "edit" and len(row_ids) > 1
        set_values = {}
        unset_values = {}
        try:
            for setting in state["table_settings"]:
                field = setting["field"]
                if field == "_id" or field not in state["form_widgets"]:
                    continue
                widget = state["form_widgets"][field]
                value = widget.value
                if mode == "edit" and field not in state["form_dirty"]:
                    continue
                if mode == "create" and setting.get("type") == "_sid" and is_empty_cell(value):
                    value = new_id()
                if is_empty_cell(value, field):
                    if mode == "edit" and not batch:
                        unset_values[field] = ""
                    continue
                set_values[field] = postgres_cell_value(field, value)

            state["mutating"] = True
            if mode == "create":
                now = datetime.now()
                set_values.update({
                    "create_at_ui": now,
                    "update_at_ui": now,
                    "modified_by_ui": user_id,
                })
                inserted_id = collection.insert_row(set_values)
                write_action_log(user_id, "create", "row", inserted_id, page_name, collection_name)
                message = "Строка создана"
            else:
                if not set_values and not unset_values:
                    notify("Нет изменений для сохранения", "warning")
                    return
                set_values["update_at_ui"] = datetime.now()
                set_values["modified_by_ui"] = user_id
                updated_count = collection.update_rows(row_ids, set_values, unset_values)
                if updated_count:
                    write_action_log(user_id, "update", "row", ", ".join(row_ids), page_name, collection_name,
                                     f"Изменено строк: {updated_count}; поля: {', '.join([*set_values, *unset_values])}")
                message = f"Обновлено строк: {updated_count}"
            close_row_form()
            apply_filters()
            notify(message, "success")
        except (PostgresError, TypeError, ValueError) as error:
            logger.warning("Saving row form failed: %s", error)
            notify(str(error), "error")
        finally:
            state["mutating"] = False

    def delete_selected_rows(event=None):
        """Удаляет выбранные строки из таблицы и соответствующие документы."""
        if not can_delete:
            notify("Недостаточно прав для удаления строк", "error")
            return
        row_ids = selected_row_ids()
        if not row_ids or state["mutating"]:
            return
        state["mutating"] = True
        try:
            deleted_count = collection.delete_rows(row_ids)
            if deleted_count:
                write_action_log(user_id, "delete", "row", ", ".join(row_ids), page_name, collection_name,
                                 f"Удалено строк: {deleted_count}")
            frame = table.value[
                ~table.value["_id"].astype(str).isin(row_ids)
            ].reset_index(drop=True)
            table.value = frame
            table.selection = []
            state["frame"] = frame.copy(deep=True)
            set_sync_status(table, status_markdown(
                len(frame), f"удалено строк: {deleted_count}"
            ))
            mutation_dialog.open = False
            notify(f"Удалено строк: {deleted_count}", "success")
        except (PostgresError, ValueError) as error:
            logger.warning("Deleting rows failed: %s", error)
            notify(str(error), "error")
        finally:
            state["mutating"] = False

    def open_delete_rows(event=None):
        row_ids = selected_row_ids()
        if not row_ids:
            notify("Выберите хотя бы одну строку.", "warning")
            return
        confirm = pmui.Button(label="Удалить", icon="delete", color="error")
        confirm.on_click(delete_selected_rows)
        mutation_dialog.objects = [
            pn.pane.Markdown(f"### Удалить строк: {len(row_ids)}?"),
            pn.pane.Markdown("Выбранные строки будут удалены из PostgreSQL."),
            pmui.Row(confirm, dialog_cancel),
        ]
        mutation_dialog.open = True

    def open_add_column(event=None):
        column_title_input.value = ""
        column_name_input.value = ""
        column_type_input.value = "строка"
        lookup_editor_mode_input.value = "tree"
        lookup_editor_mode_input.visible = False
        lookup_json_editor.value = []
        lookup_json_editor.mode = "tree"
        lookup_json_editor.visible = False
        date_format_input.value = DEFAULT_DATE_FORMAT
        calendar_views_input.value = list(DEFAULT_CALENDAR_VIEWS)
        date_format_input.visible = False
        calendar_views_input.visible = False
        mutation_dialog.objects = [
            pn.pane.Markdown("### Новый столбец"),
            column_title_input,
            column_name_input,
            column_type_input,
            date_format_input,
            calendar_views_input,
            lookup_editor_mode_input,
            lookup_json_editor,
            pn.pane.Markdown(
                "Колонка будет сразу создана в таблице PostgreSQL."
            ),
            pmui.Row(add_column_confirm, dialog_cancel),
        ]
        mutation_dialog.open = True

    def add_column(event=None):
        """Создаёт типизированную колонку в PostgreSQL и сохраняет её настройку."""
        if not can_update:
            notify("Недостаточно прав для изменения столбцов", "error")
            return
        try:
            if not str(column_name_input.value or "").strip():
                column_name_input.value = normalize_name(column_title_input.value or "")
            field = validate_column_name(column_name_input.value)
            if field in schema_columns:
                raise ValueError(f"Столбец «{field}» уже существует.")
            column_type = column_type_input.value
            if column_type not in COLUMN_PYTHON_TYPES:
                raise ValueError("Выберите корректный тип данных.")
            column_setting = default_table_column_setting(field, column_types)
            column_setting["title"] = str(column_title_input.value or "").strip() or field
            column_setting["type"] = column_type
            if column_type in {"список", "мультисписок"}:
                if not isinstance(lookup_json_editor.value, list):
                    raise ValueError("Настройки селекта должны быть JSON-списком.")
                type_format = normalize_reference_formats(
                    lookup_json_editor.value,
                    strict=True,
                )
                # Заодно проверяем существование коллекций и корректность ключей.
                load_lookup_options(database, type_format)
                column_setting["type_format"] = type_format
            if column_type == "число":
                column_setting["width"] = 120
                column_setting["text_align"] = "right"
            elif column_type == "дата":
                column_setting["width"] = 170
                column_setting["type_format"] = normalize_date_format(
                    date_format_input.value,
                    strict=True,
                ) or DEFAULT_DATE_FORMAT
                column_setting["calendar_views"] = normalize_calendar_views(
                    calendar_views_input.value,
                    strict=True,
                )
            elif column_type == "boolean":
                column_setting["width"] = 100
                column_setting["text_align"] = "center"
            elif column_type == "_sid":
                column_setting["width"] = 220
            elif column_type in {"список", "мультисписок"}:
                column_setting["width"] = 220
            candidate_settings = [
                *state["table_settings"],
                column_setting,
            ]
            change_table_column(collection_name, column_setting, ui_settings_document_id,
                {"collection": collection_name, "columns": candidate_settings,
                 "filters": state["specs"], "load_mode": state["load_mode"],
                 "page_size": state["page_size"], "updated_at": datetime.now()},
                actor_id=user_id)
            schema_columns.append(field)
            column_types[field] = {COLUMN_PYTHON_TYPES[column_type]}
            frame = table.value.copy(deep=True)
            frame[field] = None
            frame = apply_editor_settings(frame, candidate_settings)
            state["table_settings"] = candidate_settings
            state["frame"] = frame.copy(deep=True)
            refresh_delete_column_options()
            mutation_dialog.open = False
            notify(f"Столбец «{field}» создан", "success")
        except (PostgresError, TypeError, ValueError) as error:
            logger.warning("Creating column failed: %s", error)
            notify(str(error), "error")

    def refresh_delete_column_options():
        options = {
            f"{item['title']} ({item['field']})": item["field"]
            for item in state["table_settings"]
            if item["field"] != "_id"
        }
        delete_column_input.options = options
        delete_column_input.value = next(iter(options.values()), None)
        delete_column_button.disabled = not can_delete or not bool(options)

    def delete_column(event=None):
        """Удаляет физическую колонку и её настройку."""
        if not can_delete:
            notify("Недостаточно прав для удаления столбцов", "error")
            return
        try:
            field = validate_column_name(delete_column_input.value)
            if field not in schema_columns:
                raise ValueError(f"Столбец «{field}» уже удалён.")
            candidate_settings = [
                item for item in state["table_settings"] if item["field"] != field
            ]
            candidate_specs = [
                item for item in state["specs"] if item.get("field") != field
            ]
            candidate_filters = create_filter_definitions(
                collection, database, candidate_specs
            )
            change_table_column(collection_name, {"field": field}, ui_settings_document_id,
                {"collection": collection_name, "columns": candidate_settings,
                 "filters": candidate_specs, "load_mode": state["load_mode"],
                 "page_size": state["page_size"], "updated_at": datetime.now()},
                drop=True, actor_id=user_id)
            schema_columns.remove(field)
            column_types.pop(field, None)
            state["table_settings"] = candidate_settings
            state["specs"] = candidate_specs
            state["filters"] = candidate_filters
            frame = table.value.drop(columns=[field], errors="ignore")
            frame = apply_editor_settings(frame, candidate_settings)
            state["frame"] = frame.copy(deep=True)
            table.selection = []
            render_filter_controls()
            refresh_delete_column_options()
            mutation_dialog.open = False
            apply_filters()
            notify(f"Столбец «{field}» удалён из таблицы", "success")
        except (PostgresError, TypeError, ValueError) as error:
            logger.warning("Deleting column failed: %s", error)
            notify(str(error), "error")

    def open_delete_column(event=None):
        refresh_delete_column_options()
        if not delete_column_input.options:
            notify("В таблице нет доступных для удаления столбцов.", "warning")
            return
        confirm = pmui.Button(label="Удалить", icon="delete", color="error")
        confirm.on_click(delete_column)
        mutation_dialog.objects = [
            pn.pane.Markdown("### Удалить столбец?"),
            delete_column_input,
            pn.pane.Markdown(
                "Столбец и его значения будут безвозвратно удалены из таблицы."
            ),
            pmui.Row(confirm, dialog_cancel),
        ]
        mutation_dialog.open = True

    def edit_cell(event):
        """Сохраняет отредактированную ячейку в соответствующий документ."""
        field = str(event.column)
        if field == "_id" or field not in schema_columns or state["mutating"]:
            return
        try:
            row_id = table.value.iloc[event.row]["_id"]
            setting = next(
                (item for item in state["table_settings"] if item["field"] == field),
                {},
            )
            if not setting.get("editable", field != "_id"):
                raise ValueError(f"Столбец «{field}» доступен только для чтения.")
            set_values = {"update_at_ui": datetime.now(), "modified_by_ui": user_id}
            unset_fields = [field] if is_empty_cell(event.value, field) else []
            if not unset_fields:
                set_values[field] = postgres_cell_value(field, event.value)
            updated_count = collection.update_rows([row_id], set_values, unset_fields)
            if updated_count != 1:
                raise ValueError("Документ строки уже удалён.")
            if updated_count:
                write_action_log(user_id, "update", "row", row_id, page_name, collection_name, f"Поле: {field}")
            state["frame"] = table.value.copy(deep=True)
            set_sync_status(table, status_markdown(len(table.value), f"сохранено: {field}"))
        except (PostgresError, TypeError, ValueError) as error:
            logger.warning("Saving cell failed: %s", error)
            table.patch({field: [(event.row, event.old)]}, as_index=False)
            state["frame"] = table.value.copy(deep=True)
            notify(f"Не удалось сохранить значение: {error}", "error")

    def clear_table(message, error=False):
        """Очищает таблицу и прекращает синхронизацию текущего запроса."""
        state["revision"] += 1
        state["loading_filters"] = False
        frame = order_dataframe_columns(
            empty_dataframe(schema_columns),
            state["table_settings"],
        )
        table.value = frame
        table.selection = []
        state["query"] = None
        state["frame"] = frame.copy(deep=True)
        set_sync_status(table, status_markdown(0, message, error))

    def render_filter_controls():
        """Перерисовывает Drawer согласно текущему набору фильтров."""
        filter_controls.objects = (
            filter_control_objects(state["filters"])
            if state["filters"]
            else [pn.pane.Markdown("_Фильтры не настроены._")]
        )

    def remember_current_filters():
        """Сохраняет значения фильтров текущего пользователя в Redis."""
        if not user_id:
            return
        try:
            save_user_filter_state(
                user_id,
                page_name,
                collection_name,
                collect_filter_state(state["filters"]),
            )
        except (RedisError, RuntimeError, TypeError, ValueError) as error:
            logger.warning("Saving remembered filters failed: %s", error)
            notify("Не удалось запомнить выбранные фильтры", "warning")

    def forget_current_filters():
        """Удаляет запомненные значения фильтров текущего пользователя."""
        if not user_id:
            return
        try:
            delete_user_filter_state(user_id, page_name, collection_name)
        except (RedisError, RuntimeError, ValueError) as error:
            logger.warning("Deleting remembered filters failed: %s", error)
            notify("Не удалось удалить запомненные фильтры", "warning")

    def apply_filters(event=None, remember=True):
        """Загружает строки в фоне и применяет только актуальный результат."""
        state["revision"] += 1
        revision = state["revision"]
        state["loading_filters"] = False
        try:
            query = build_query(state["filters"])
            if remember:
                remember_current_filters()
            if not query_can_load(
                state["filters"],
                query,
                state["load_mode"],
            ):
                message = (
                    "данные не загружены · задайте значение фильтра"
                    if state["filters"]
                    else "данные не загружены · настройте фильтры"
                )
                clear_table(message)
                show_table()
                return
        except (PostgresError, ValueError) as error:
            logger.warning("Applying filters failed: %s", error)
            set_sync_status(table, status_markdown(
                len(state["frame"]), "не удалось применить фильтры", True
            ))
            notify(str(error), "error")
            show_table()
            return

        settings = state["table_settings"]
        load_mode = state["load_mode"]
        filter_state = collect_filter_state(state["filters"])
        old_frame = state["frame"]
        state["loading_filters"] = True
        set_sync_status(table, status_markdown(len(old_frame), "загрузка по фильтрам…"))

        def fetch_filtered_frame():
            frame = fetch_dataframe(
                collection, query, schema_columns, load_mode=load_mode,
            )
            frame = order_dataframe_columns(frame, settings)
            return normalize_editable_frame(frame, settings)

        async def finish_loading():
            try:
                fresh_frame = await asyncio.to_thread(fetch_filtered_frame)
                if (state["closed"] or revision != state["revision"]
                        or state["table_settings"] is not settings
                        or state["load_mode"] != load_mode):
                    return
                if state["frame"] is not old_frame or state["mutating"]:
                    apply_filters(remember=False)
                    return
                table.value = fresh_frame
                table.selection = []
                state["query"] = query
                state["frame"] = fresh_frame.copy(deep=True)
                set_sync_status(table, status_markdown(len(fresh_frame), "фильтры применены"))
                write_filter_url(page_name, filter_state)
            except (PostgresError, TypeError, ValueError) as error:
                if state["closed"] or revision != state["revision"]:
                    return
                logger.warning("Applying filters failed: %s", error)
                set_sync_status(table, status_markdown(
                    len(state["frame"]), "не удалось применить фильтры", True,
                ))
                notify(str(error), "error")
            finally:
                if revision == state["revision"] and not state["closed"]:
                    state["loading_filters"] = False
                    show_table()

        pn.state.execute(finish_loading)

    def open_table_settings(event=None):
        """Открывает диалог с актуальной общей конфигурацией интерфейса."""
        if not is_admin:
            return
        table_json_editor.value = {
            "columns": [dict(item) for item in state["table_settings"]],
            "filters": [dict(item) for item in state["specs"]],
            "row_formatting": list(table._row_formatting),
        }
        table_settings_mode.value = "Просмотр"
        table_load_mode.value = state["load_mode"]
        table_page_size.value = state["page_size"]
        table_json_editor.mode = "view"
        table_settings_dialog.open = True

    def apply_saved_table_settings(event=None):
        """Проверяет, сохраняет и сразу применяет настройки колонок и фильтров."""
        if not is_admin:
            notify("Недостаточно прав для изменения параметров таблицы", "error")
            return
        try:
            settings_value = table_json_editor.value
            if not isinstance(settings_value, dict):
                raise ValueError(
                    "Общая настройка должна содержать columns и filters"
                )
            normalized_columns = normalize_table_settings(
                settings_value.get("columns"),
                schema_columns,
                column_types,
                strict=True,
            )
            normalized_row_formatting = normalize_row_formatting(
                settings_value.get("row_formatting", []), schema_columns, strict=True,
            )
            normalized_filters = normalize_filter_specs(
                settings_value.get("filters"),
                schema_columns,
                strict=True,
            )
            normalized_load_mode = normalize_load_mode(
                table_load_mode.value,
                strict=True,
            )
            normalized_page_size = normalize_table_page_size(
                table_page_size.value,
                strict=True,
            )
            definitions = create_filter_definitions(
                collection,
                database,
                normalized_filters,
            )
            save_ui_settings(
                settings_collection,
                normalized_columns,
                normalized_filters,
                normalized_load_mode,
                ui_settings_document_id,
                collection_name,
                normalized_page_size,
                row_formatting=normalized_row_formatting,
            )
            frame = apply_editor_settings(
                state["frame"],
                normalized_columns,
            )
            set_table_header_filters(
                table,
                prefilters_enabled,
                normalized_columns,
            )
            apply_table_formatting(table, normalized_columns, normalized_row_formatting)
            table.param.trigger("value")
            table.page_size = normalized_page_size
        except (PostgresError, TypeError, ValueError) as error:
            logger.warning("Saving UI settings failed: %s", error)
            notify(str(error), "error")
            return
        state["table_settings"] = normalized_columns
        state["specs"] = normalized_filters
        state["filters"] = definitions
        state["load_mode"] = normalized_load_mode
        state["page_size"] = normalized_page_size
        state["frame"] = frame.copy(deep=True)
        table_json_editor.value = {
            "columns": [dict(item) for item in normalized_columns],
            "filters": [dict(item) for item in normalized_filters],
            "row_formatting": normalized_row_formatting,
        }
        table.selection = []
        render_filter_controls()
        apply_filters()
        notify("Параметры таблицы и фильтров сохранены", "success")

    def schedule_saved_table_settings(event=None):
        """Выполняет сохранение в следующем callback под document lock."""
        if document is None:
            apply_saved_table_settings()
            return
        document.add_next_tick_callback(apply_saved_table_settings)

    def reset_filters(event=None):
        """Сбрасывает фильтры, удаляет память Redis и применяет defaults."""
        for definition in state["filters"]:
            reset_definition(definition)
        forget_current_filters()
        apply_filters(remember=False)

    def toggle_prefilters(event):
        """Переключает локальные фильтры в заголовках колонок."""
        nonlocal prefilters_enabled
        prefilters_enabled = not prefilters_enabled
        prefilters_button.color = "primary" if prefilters_enabled else "default"
        set_table_header_filters(table, prefilters_enabled, state["table_settings"])

    async def synchronize(event=None):
        """Получает актуальные данные в фоне и точечно обновляет Tabulator."""
        if (
            state["syncing"]
            or state["mutating"]
            or state["loading_filters"]
            or state["closed"]
            or state["query"] is None
            or not session_is_connected(document)
        ):
            return
        state["syncing"] = True
        try:
            query = state["query"]
            revision = state["revision"]
            old_frame = state["frame"]
            settings = state["table_settings"]
            load_mode = state["load_mode"]
            fresh_frame, plan = await asyncio.to_thread(
                prepare_table_sync,
                collection,
                query,
                schema_columns,
                load_mode,
                settings,
                old_frame,
                normalize_editable_frame,
            )
            if (state["closed"] or state["loading_filters"]
                    or state["revision"] != revision
                    or not session_is_connected(document)
                    or state["query"] is not query or state["frame"] is not old_frame
                    or state["table_settings"] is not settings
                    or state["load_mode"] != load_mode):
                return
            result = apply_table_reconciliation(table, fresh_frame, plan)
            if result["mode"] != "unchanged":
                state["frame"] = table.value.copy(deep=True)
            now = datetime.now().strftime("%H:%M:%S")
            if result["mode"] == "unchanged":
                if event is None:
                    return
                message = f"актуально на {now}"
            elif result["mode"] == "patch":
                message = (
                    f"обновлено ячеек: {result['cells']}, "
                    f"добавлено строк: {result['inserted']} · {now}"
                )
            else:
                message = f"состав строк обновлён · {now}"
            set_sync_status(table, status_markdown(len(fresh_frame), message))
        except (PostgresError, TypeError, ValueError) as error:
            if (state["closed"] or state["revision"] != revision
                    or not session_is_connected(document)):
                return
            logger.warning("Synchronization failed: %s", error)
            set_sync_status(table, status_markdown(
                len(state["frame"]),
                "ошибка синхронизации, повтор при следующем обновлении",
                True,
            ))
        finally:
            state["syncing"] = False

    def close_session(event):
        """Останавливает синхронизацию при закрытии страницы или сессии."""
        if state["closed"]:
            return
        state["closed"] = True
        if periodic is not None:
            periodic.stop()

    def start_synchronization():
        """Запускает один периодический callback синхронизации для сессии."""
        nonlocal periodic
        if state["closed"] or periodic is not None:
            return
        periodic = pn.state.add_periodic_callback(
            synchronize,
            period=SYNC_PERIOD_MS,
        )

    table_settings_button.on_click(open_table_settings)
    save_table_settings_button.on_click(schedule_saved_table_settings)
    add_row_button.on_click(open_create_row)
    edit_rows_button.on_click(open_edit_rows)
    delete_rows_button.on_click(open_delete_rows)
    add_column_button.on_click(open_add_column)
    delete_column_button.on_click(open_delete_column)
    add_column_confirm.on_click(add_column)
    dialog_cancel.on_click(close_mutation_dialog)
    save_row_form_button.on_click(save_row_form)
    close_row_form_button.on_click(close_row_form)
    column_type_input.param.watch(update_column_type_fields, "value")
    lookup_editor_mode_input.param.watch(update_lookup_editor_mode, "value")
    table.param.watch(update_row_actions, "selection")
    apply_button.on_click(apply_filters)
    reset_button.on_click(reset_filters)
    prefilters_button.on_click(toggle_prefilters)
    refresh.on_click(synchronize)
    render_filter_controls()
    refresh_delete_column_options()

    periodic = None
    register_page_cleanup = context.get("register_page_cleanup")
    if callable(register_page_cleanup):
        register_page_cleanup(lambda: close_session(None))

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
    filter_drawer = create_filter_drawer(
        filter_panel,
        bt_filtr,
        variant="persistent",
        drawer=calculations["drawer"],
    )
    filter_drawer.sx = {
        "position": "absolute",
        "top": 0,
        "right": 0,
        "bottom": 0,
        "height": "100%",
    }
    # Глобальный ``stretch_width`` не должен растягивать Drawer
    # наравне с таблицей: его ширина равна 0/size в закрытом/открытом состоянии.
    filter_drawer.sizing_mode = "stretch_height"
    filter_drawer.stylesheets = [
        *filter_drawer.stylesheets,
        f"""
        :host {{
            position: relative !important;
            flex: 0 0 auto !important;
            min-width: 0 !important;
            height: 100% !important;
        }}
        """,
    ]
    table_toolbar = pmui.Row(
        add_row_button,
        edit_rows_button,
        add_column_button,
        delete_rows_button,
        delete_column_button,
        pn.Spacer(sizing_mode="stretch_width"),
        prefilters_button,
        refresh,
        bt_filtr,
        table_settings_button,
        calculations["button"],
        sizing_mode="stretch_width",
        height=40,
        sx={
            "borderRadius": 1,
        },
    )
    table_workspace, show_table = create_table_workspace(
        table,
        filter_drawer,
        initial_loading=document is not None and initial_query is not None,
    )
    if document is not None:
        document.on_event(ConnectionLost, close_session)
        if initial_query is not None:
            pn.state.onload(lambda: apply_filters(remember=False))
        pn.state.onload(start_synchronization)
        pn.state.on_session_destroyed(close_session)
    table_panel = pmui.Column(
        table_toolbar,
        table_workspace,
        sizing_mode="stretch_both",
        margin=(8, 12),
        styles={"flex": "1 1 0", "min-height": "0", "overflow": "hidden"},
    )
    theme.bind_toolbar(table_toolbar)
    view = pmui.Column(
        table_panel,
        table_settings_dialog,
        calculations["bridge"],
        calculations["output"],
        mutation_dialog,
        row_form_dialog,
        sizing_mode="stretch_both",
        styles={"height": "100%", "min-height": "0"},
    )
    if not context.get("theme"):
        theme.start(view)
    return view


def create_page(context=None):
    """Точка входа динамической страницы основного меню."""
    return create_app(context)


def main(context=None):
    return create_page(context)


def serve_app():
    """Запускает шаблон отдельно с параметрами из переменных окружения."""
    configure_panel()
    page_name = os.getenv("TABLE_PAGE_NAME", "table_edit_form_template")
    collection_name = os.getenv("TABLE_COLLECTION_NAME", "").strip()
    context = {
        "page": {
            "name": page_name,
            "collection_name": collection_name,
        }
    }
    pn.serve(
        lambda: create_app(context),
        address=os.getenv("PANEL_ADDRESS", "127.0.0.1"),
        port=int(os.getenv("PANEL_PORT", "5006")),
        show=os.getenv("PANEL_SHOW_BROWSER", "false").lower() == "true",
        title=f"Коллекция {collection_name or 'не указана'}",
    )


if __name__ == "__main__":
    serve_app()
