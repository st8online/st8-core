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
from psycopg_pool import PoolClosed, PoolTimeout
from redis.exceptions import RedisError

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
    create_table_workspace,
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
)
from filter_url import cache_url_filters, read_filter_url, write_filter_url


DEFAULT_LOAD_MODE = LOAD_MODE_FILTERED
SYNC_PERIOD_MS = int(os.getenv("SYNC_PERIOD_MS", "30000"))

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
)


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


def create_app(context=None):
    """Создаёт страницу чтения таблицы из параметров пункта меню."""
    context = context or {}
    theme = context.get("theme") or ThemeSession()
    is_admin = bool(context.get("is_admin", False))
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
    logger = logging.getLogger(f"table-reading.{page_name}.{collection_name}")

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
            collection_name, data_collection=context.get("data_collection"),
            actor_id=user_id,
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
    except (PostgresError, PoolClosed, PoolTimeout, ValueError) as error:
        logger.exception("Database connection failed")
        return create_error_view(error, collection_name)

    configuration_error = None
    try:
        saved_filters = create_filter_definitions(collection, database, saved_specs)
    except (PostgresError, PoolClosed, PoolTimeout, ValueError) as error:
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
    except (PostgresError, PoolClosed, PoolTimeout, ValueError) as error:
        logger.warning("Preparing initial filtered load failed: %s", error)
        configuration_error = str(error)

    if url_filter_state is not None and initial_query is not None:
        cache_url_filters(
            user_id, page_name, collection_name, collect_filter_state(saved_filters)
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
        "closed": False,
        "revision": 0,
        "loading_filters": False,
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
        except (PostgresError, PoolClosed, PoolTimeout, ValueError) as error:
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
                write_filter_url(page_name, filter_state)
            except (PostgresError, PoolClosed, PoolTimeout, ValueError) as error:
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
            configuration = build_table_configuration(
                normalized_columns,
                database,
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
        except (PostgresError, PoolClosed, PoolTimeout, TypeError, ValueError) as error:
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
        except (PostgresError, PoolClosed, PoolTimeout) as error:
            if (state["closed"] or state["revision"] != revision
                    or not session_is_connected(document)):
                return
            logger.warning("Synchronization failed: %s", error)
            set_sync_status(table, status_markdown(
                len(state["frame"]), "ошибка синхронизации, повтор через секунду", True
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
    apply_button.on_click(apply_filters)
    reset_button.on_click(reset_filters)
    prefilters_button.on_click(toggle_prefilters)
    refresh.on_click(synchronize)
    render_filter_controls()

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
    page_name = os.getenv("TABLE_PAGE_NAME", "table_reading_template")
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
