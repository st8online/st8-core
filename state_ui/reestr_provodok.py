# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

import asyncio
import logging
import os
from datetime import datetime

import panel as pn
import panel_material_ui as pmui
from bokeh.events import ConnectionLost
from psycopg import Error as PostgresError
from redis.exceptions import RedisError

from posting_correction_form import PostingCorrectionForm

from settings_theme_page import ThemeSession
from app_common import (
    apply_table_reconciliation,
    set_sync_status,
    LOAD_MODE_FILTERED,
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
    create_table_settings_components,
    create_calculation_controls,
    discover_schema,
    empty_dataframe,
    fetch_dataframe,
    filter_control_objects,
    load_ui_settings,
    normalize_filter_specs,
    normalize_load_mode,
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
    delete_user_filter_state,
    get_postgres_table_resources,
    load_user_filter_state,
    save_user_filter_state,
    write_action_log,
)
from filter_url import cache_url_filters, read_filter_url, write_filter_url


PAGE_NAME = "reestr_all"
COLLECTION_NAME = "reestr_provodki"
UI_SETTINGS_DOCUMENT_ID = f"{PAGE_NAME}:{COLLECTION_NAME}"
DEFAULT_LOAD_MODE = LOAD_MODE_FILTERED
SYNC_PERIOD_MS = int(os.getenv("SYNC_PERIOD_MS", "90000"))

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
)
LOGGER = logging.getLogger("reestr-provodok")


def status_markdown(row_count, message=None, error=False):
    """Formats page status while keeping the shared helper collection-agnostic."""
    kwargs = {"error": error, "collection_name": COLLECTION_NAME}
    if message is not None:
        kwargs["message"] = message
    return common_status_markdown(row_count, **kwargs)


def create_error_view(error):
    """Возвращает встраиваемое сообщение о недоступности PostgreSQL."""
    return pn.Column(
        pn.pane.Alert(
            f"Не удалось открыть {COLLECTION_NAME}.",
            alert_type="danger",
        ),
        pn.pane.Markdown(f"`{type(error).__name__}: {error}`"),
        sizing_mode="stretch_width",
    )


def create_app(context=None):
    """Создаёт страницу реестра для текущей сессии основного приложения."""
    context = context or {}
    theme = context.get("theme") or ThemeSession()
    user_id = str(context.get("user_id") or "").strip()
    is_admin = bool(context.get("is_admin", False))
    configured_actions = context.get("edit_actions")
    can_create = bool(user_id) and (
        is_admin or configured_actions is None or "create" in configured_actions
    )
    can_update = bool(user_id) and (
        is_admin or configured_actions is None or "update" in configured_actions
    )
    can_delete = bool(user_id) and (
        is_admin or configured_actions is None or "delete" in configured_actions
    )
    configure_panel()
    document = pn.state.curdoc
    url_page_name = str((context.get("page") or {}).get("name") or "").strip()
    try:
        database, collection, settings_collection = get_postgres_table_resources(
            COLLECTION_NAME,
            )
        schema_columns, column_types = discover_schema(collection)
        if "otchetnyy_period" not in schema_columns:
            raise ValueError(
                "В work_reestr_provodki нет поля otchetnyy_period. "
                "Примените db/migrations/005_reestr_provodki_reporting_period.sql."
            )
        ui_settings = load_ui_settings(
            settings_collection,
            schema_columns,
            column_types,
            UI_SETTINGS_DOCUMENT_ID,
            default_load_mode=DEFAULT_LOAD_MODE,
        )
        saved_specs = ui_settings["filters"]
        table_settings = ui_settings["columns"]
        load_mode = ui_settings["load_mode"]
        page_size = ui_settings["page_size"]
    except (PostgresError, ValueError) as error:
        LOGGER.exception("PostgreSQL connection failed")
        return create_error_view(error)

    configuration_error = None
    try:
        saved_filters = create_filter_definitions(collection, database, saved_specs)
    except (PostgresError, ValueError) as error:
        LOGGER.warning("Loading saved filter configuration failed: %s", error)
        saved_filters = []
        configuration_error = str(error)

    url_filter_state = read_filter_url(url_page_name)
    if url_filter_state is not None:
        restore_filter_state(saved_filters, url_filter_state, restore_current_date=True)
    elif saved_filters and user_id:
        try:
            remembered_state = load_user_filter_state(
                user_id,
                PAGE_NAME,
                COLLECTION_NAME,
            )
            if remembered_state is not None:
                restore_filter_state(saved_filters, remembered_state)
        except (RedisError, RuntimeError, TypeError, ValueError) as error:
            LOGGER.warning("Loading remembered filters failed: %s", error)

    initial_frame = empty_dataframe(schema_columns)
    initial_query = None
    try:
        candidate_query = build_query(saved_filters)
        if query_can_load(saved_filters, candidate_query, load_mode):
            initial_query = candidate_query
    except (PostgresError, ValueError) as error:
        LOGGER.warning("Preparing initial filtered load failed: %s", error)
        configuration_error = str(error)

    if url_filter_state is not None and initial_query is not None:
        cache_url_filters(
            user_id, PAGE_NAME, COLLECTION_NAME, collect_filter_state(saved_filters)
        )

    initial_frame = order_dataframe_columns(initial_frame, table_settings)
    table = create_table(initial_frame, table_settings, database, page_size, ui_settings["row_formatting"],
                         calculations=ui_settings.get("javascript", {"key_field": "_id", "columns": {}, "cells": {}}))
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
    delete_button = pmui.Button(
        label="Удалить выбранные", color="error", width=185, disabled=True,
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
        UI_SETTINGS_DOCUMENT_ID, [item["field"] for item in table_settings],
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
        "closed": False,
        "revision": 0,
    }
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

    def clear_table(message, error=False):
        """Очищает таблицу и прекращает синхронизацию текущего запроса."""
        state["revision"] += 1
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
                PAGE_NAME,
                COLLECTION_NAME,
                collect_filter_state(state["filters"]),
            )
        except (RedisError, RuntimeError, TypeError, ValueError) as error:
            LOGGER.warning("Saving remembered filters failed: %s", error)
            notify("Не удалось запомнить выбранные фильтры", "warning")

    def forget_current_filters():
        """Удаляет запомненные значения фильтров текущего пользователя."""
        if not user_id:
            return
        try:
            delete_user_filter_state(user_id, PAGE_NAME, COLLECTION_NAME)
        except (RedisError, RuntimeError, ValueError) as error:
            LOGGER.warning("Deleting remembered filters failed: %s", error)
            notify("Не удалось удалить запомненные фильтры", "warning")

    def apply_filters(event=None, remember=True):
        """Загружает строки в фоне и применяет только актуальный результат."""
        state["revision"] += 1
        revision = state["revision"]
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
                return
        except (PostgresError, ValueError) as error:
            LOGGER.warning("Applying filters failed: %s", error)
            set_sync_status(table, status_markdown(
                len(state["frame"]), "не удалось применить фильтры", True
            ))
            notify(str(error), "error")
            return

        settings = state["table_settings"]
        load_mode = state["load_mode"]
        filter_state = collect_filter_state(state["filters"])
        set_sync_status(table, status_markdown(len(state["frame"]), "загрузка по фильтрам…"))

        def fetch_filtered_frame():
            frame = fetch_dataframe(
                collection, query, schema_columns, load_mode=load_mode,
            )
            return order_dataframe_columns(frame, settings)

        async def finish_loading():
            try:
                fresh_frame = await asyncio.to_thread(fetch_filtered_frame)
                if (state["closed"] or revision != state["revision"]
                        or state["table_settings"] is not settings
                        or state["load_mode"] != load_mode):
                    return
                table.value = fresh_frame
                table.selection = []
                state["query"] = query
                state["frame"] = fresh_frame.copy(deep=True)
                set_sync_status(table, status_markdown(len(fresh_frame), "фильтры применены"))
                write_filter_url(url_page_name, filter_state)
            except (PostgresError, ValueError) as error:
                if state["closed"] or revision != state["revision"]:
                    return
                LOGGER.warning("Applying filters failed: %s", error)
                set_sync_status(table, status_markdown(
                    len(state["frame"]), "не удалось применить фильтры", True,
                ))
                notify(str(error), "error")

        pn.state.execute(finish_loading)

    def update_delete_button(event=None):
        delete_button.disabled = not can_delete or state["syncing"] or not table.selection

    def delete_selected_rows(event=None):
        """Удаляет выбранные строки из PostgreSQL и обновляет таблицу."""
        if not can_delete or state["syncing"] or state["closed"] or not table.selection:
            return
        selected_ids = table.value.iloc[table.selection]["_id"].astype(str).tolist()
        delete_button.disabled = True
        try:
            deleted_count = collection.delete_rows(selected_ids)
            if deleted_count:
                write_action_log(
                    user_id, "delete", "row", ", ".join(selected_ids),
                    "Проводка", COLLECTION_NAME, f"Удалено строк: {deleted_count}",
                )
            frame = table.value.loc[
                ~table.value["_id"].astype(str).isin(selected_ids)
            ].reset_index(drop=True)
            table.selection = []
            table.value = frame
            state["frame"] = frame.copy(deep=True)
            state["revision"] += 1
            set_sync_status(table, status_markdown(
                len(frame), f"удалено строк: {deleted_count}",
            ))
            notify(f"Удалено строк: {deleted_count}", "success")
        except (PostgresError, ValueError) as error:
            LOGGER.warning("Deleting selected rows failed: %s", error)
            set_sync_status(table, status_markdown(
                len(state["frame"]), "не удалось удалить выбранные строки", True,
            ))
            notify(str(error), "error")
        finally:
            update_delete_button()

    def cash_column_settings():
        return load_ui_settings(
            settings_collection, schema_columns, column_types,
            f"kassa:{COLLECTION_NAME}", default_load_mode=DEFAULT_LOAD_MODE,
        )["columns"]

    correction_form = PostingCorrectionForm(
        database, collection, context,
        lambda: state["table_settings"], cash_column_settings,
        lambda: apply_filters(remember=False),
        postgres=True,
    )
    create_posting_button = pmui.Button(
        label="Создание проводки", icon="add", size="small", variant="text",
        disabled=not can_create, sizing_mode="fixed",
    )
    correct_posting_button = pmui.Button(
        label="Корректировка проводки", icon="edit", size="small", variant="text",
        disabled=True, sizing_mode="fixed",
    )

    def selected_correction_row():
        if not can_update or state["closed"] or len(table.selection) != 1:
            return None
        try:
            row = table.value.iloc[table.selection[0]]
            if row.get("istochnik") in {"cash", "bank"} and row.get("current_posting") == True:
                return row
        except (IndexError, KeyError, TypeError, ValueError):
            pass
        return None

    def update_correction_action(event=None):
        correct_posting_button.disabled = selected_correction_row() is None

    def edit_posting(event=None):
        try:
            row = selected_correction_row()
            if row is None:
                return
            records = collection.fetch_documents({
                "_id": str(row["_id"]), "istochnik": row["istochnik"],
                "current_posting": True,
            }, limit=1)
            record = records[0] if records else None
            if record is None:
                raise ValueError("Проводка уже изменена или удалена. Обновите таблицу.")
            correction_form.open(record)
        except (PostgresError, KeyError, TypeError, ValueError) as error:
            notify(str(error), "error")

    def create_posting(event=None):
        if not can_create or state["closed"]:
            return
        try:
            correction_form.open_new()
        except (PostgresError, KeyError, TypeError, ValueError) as error:
            notify(str(error), "error")

    create_posting_button.on_click(create_posting)
    correct_posting_button.on_click(edit_posting)
    table.param.watch(update_correction_action, ["selection", "value"])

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
            configuration = build_table_configuration(
                normalized_columns,
                database,
            )
            save_ui_settings(
                settings_collection,
                normalized_columns,
                normalized_filters,
                normalized_load_mode,
                UI_SETTINGS_DOCUMENT_ID,
                COLLECTION_NAME,
                normalized_page_size,
                row_formatting=normalized_row_formatting,
            )
            frame = apply_table_settings(
                table,
                state["frame"],
                normalized_columns,
                database,
                configuration,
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
            LOGGER.warning("Saving UI settings failed: %s", error)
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
            or state["closed"]
            or state["query"] is None
            or not session_is_connected(document)
        ):
            return
        state["syncing"] = True
        revision = state["revision"]
        update_delete_button()
        try:
            query = state["query"]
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
            )
            if (state["closed"] or revision != state["revision"]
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
            if state["closed"] or not session_is_connected(document):
                return
            LOGGER.warning("Synchronization failed: %s", error)
            set_sync_status(table, status_markdown(
                len(state["frame"]), "ошибка синхронизации, повтор через секунду", True
            ))
        finally:
            state["syncing"] = False
            update_delete_button()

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
    apply_button.on_click(apply_filters)
    reset_button.on_click(reset_filters)
    prefilters_button.on_click(toggle_prefilters)
    refresh.on_click(synchronize)
    delete_button.on_click(delete_selected_rows)
    table.param.watch(update_delete_button, "selection")
    render_filter_controls()

    periodic = None
    register_page_cleanup = context.get("register_page_cleanup")
    if callable(register_page_cleanup):
        register_page_cleanup(lambda: close_session(None))
    if document is not None:
        document.on_event(ConnectionLost, close_session)
        if initial_query is not None:
            pn.state.onload(lambda: apply_filters(remember=False))
        pn.state.onload(start_synchronization)
        pn.state.on_session_destroyed(close_session)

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
    drawer_space = pn.Spacer(width=0, height=1, sizing_mode="fixed", margin=0)
    drawer_layout = {"revision": 0}

    def resize_table_after_drawer(event):
        drawer_layout["revision"] += 1
        revision = drawer_layout["revision"]
        width = filter_drawer.size if filter_drawer.open else 0

        def reserve_space():
            if not state["closed"] and revision == drawer_layout["revision"]:
                drawer_space.width = width

        if document is None:
            reserve_space()
        else:
            document.add_timeout_callback(reserve_space, 250)

    filter_drawer.param.watch(resize_table_after_drawer, "open")
    filter_drawer.sx = {
        "position": "absolute",
        "top": 0,
        "right": 0,
        "bottom": 0,
        "height": "100%",
    }
    # Show the drawer first; reserve its width after the opening animation so
    # resizing hundreds of Tabulator rows cannot delay the drawer itself.
    filter_drawer.sizing_mode = "stretch_height"
    filter_drawer.stylesheets = [
        *filter_drawer.stylesheets,
        f"""
        :host {{
            position: absolute !important;
            top: 0 !important;
            right: 0 !important;
            width: 0 !important;
            flex: 0 0 auto !important;
            overflow: visible !important;
            height: 100% !important;
        }}
        """,
    ]
    table_toolbar = pmui.Row(
        delete_button,
        create_posting_button,
        correct_posting_button,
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
    table_workspace = pmui.Row(
        table,
        drawer_space,
        filter_drawer,
        # The Tabulator scroll holder needs a constrained parent height.  With
        # stretch_width it could be measured from the previous data set after
        # ``table.value`` was replaced, leaving the native scrollbars clipped.
        sizing_mode="stretch_both",
        styles={
            "flex": "1 1 0",
            "min-height": "0",
            "overflow": "hidden",
            "position": "relative",
        },
    )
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
        correction_form.dialog,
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
    """Запускает страницу отдельно для локальной разработки."""
    configure_panel()
    pn.serve(
        create_app,
        address=os.getenv("PANEL_ADDRESS", "127.0.0.1"),
        port=int(os.getenv("PANEL_PORT", "5006")),
        show=os.getenv("PANEL_SHOW_BROWSER", "false").lower() == "true",
        title=f"Коллекция {COLLECTION_NAME}",
    )


if __name__ == "__main__":
    serve_app()
