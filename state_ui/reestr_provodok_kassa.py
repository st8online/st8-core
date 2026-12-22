# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

import asyncio
import logging
import os
import math
from bson import ObjectId
from datetime import datetime

import panel as pn
import panel_material_ui as pmui
from bokeh.events import ConnectionLost
from pymongo.errors import PyMongoError
from psycopg import Error as PostgresError
from redis.exceptions import RedisError

from settings_theme_page import ThemeSession
from app_common import (
    apply_table_reconciliation,
    set_sync_status,
    DEFAULT_CALENDAR_VIEWS,
    DEFAULT_DATE_FORMAT,
    RussianDatePicker,
    TomSelectWidget,
    load_lookup_options,
    lookup_references_as_list,
    parse_amount,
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
    get_user,
    new_id,
    save_postgres_posting_correction,
    load_user_filter_state,
    save_user_filter_state,
    write_action_log,
)
from filter_url import cache_url_filters, read_filter_url, write_filter_url


PAGE_NAME = "kassa"
COLLECTION_NAME = "reestr_provodki"
ISTOCHNIK = "cash"
CURRENT_POSTING = True
CASH_ACCOUNT = "kassa"
POSTING_FORM_FIELDS = (
    "create_prov", "summa", "description", "manager", "kontragent",
    "organizaciya", "schetdt", "schetkt",
)
# Only this collection and these fields may be changed from the cash form.
COUNTERPARTY_COLLECTION = "spr_kontragent_man"
COUNTERPARTY_EDITABLE_FIELDS = {"name": "Наименование"}
CASH_ACCOUNT_REFERENCES = [
    {"table": "spr_vsp_kassaktdt", "_sid": "id", "name": "name"},
    {"table": "spr_stdds_otchet", "_sid": "uid", "name": "name",
     "filtr": {"tip": "2", "dopstatya": False}},
]
FORM_REFERENCES = {
    "kontragent": {"table": COUNTERPARTY_COLLECTION, "_sid": "_sid", "name": "name"},
    "organizaciya": {"table": "spr_organizaciya", "_sid": "_sid", "name": "name"},
    "schetdt": CASH_ACCOUNT_REFERENCES,
    "schetkt": CASH_ACCOUNT_REFERENCES,
}
UI_SETTINGS_DOCUMENT_ID = f"{PAGE_NAME}:{COLLECTION_NAME}"
DEFAULT_LOAD_MODE = LOAD_MODE_FILTERED
SYNC_PERIOD_MS = int(os.getenv("SYNC_PERIOD_MS", "90000"))

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
)
LOGGER = logging.getLogger("reestr-provodok")


def build_kassa_query(filter_definitions):
    """Combines mandatory cash conditions with configured table filters."""
    fixed_query = {"istochnik": ISTOCHNIK, "current_posting": CURRENT_POSTING}
    query = build_query(filter_definitions)
    return {"$and": [fixed_query, query]} if query else fixed_query


def save_posting_correction(collection, record, values, source=ISTOCHNIK):
    """Сохраняет отмену и корректировку с откатом для старой MongoDB-формы."""
    cancellation = {
        **record, "_id": ObjectId(), "tip": "otmena",
        "summa": -record["summa"], "current_posting": False,
    }
    corrected = {
        **values, "_id": ObjectId(), "tip": "korr",
        "create_at": record["create_at"], "current_posting": True,
        "provodka_id": record["provodka_id"],
    }
    source_query = {
        "_id": record["_id"], "istochnik": source, "current_posting": True,
    }
    if "update_at" in record:
        source_query["update_at"] = record["update_at"]
    result = collection.update_one(source_query, {"$set": {"current_posting": False}})
    if not result.matched_count:
        raise ValueError("Проводка уже изменена. Обновите таблицу и выберите актуальную строку.")
    try:
        collection.insert_many([cancellation, corrected], ordered=True)
    except PyMongoError as error:
        try:
            # Удаляем только документы этой попытки, включая частично вставленные.
            collection.delete_many({"_id": {"$in": [cancellation["_id"], corrected["_id"]]}})
            restored = collection.update_one(
                {"_id": record["_id"], "current_posting": False},
                {"$set": {"current_posting": True}},
            )
            if not restored.matched_count:
                raise RuntimeError("Исходная проводка не найдена при откате.")
        except (PyMongoError, RuntimeError) as rollback_error:
            LOGGER.exception("Correction rollback failed for %s", record["_id"])
            raise RuntimeError(
                f"Не удалось завершить корректировку и откат. Проверьте проводку {record['_id']} в БД."
            ) from rollback_error
        raise error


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
    edit_actions = set(
        ("create", "update") if configured_actions is None or is_admin
        else configured_actions
    )
    can_create = "create" in edit_actions and bool(user_id)
    can_update = "update" in edit_actions and bool(user_id)
    configure_panel()
    document = pn.state.curdoc
    url_page_name = str((context.get("page") or {}).get("name") or "").strip()
    try:
        database, collection, settings_collection = get_postgres_table_resources(
            COLLECTION_NAME,
            )
        schema_columns, column_types = discover_schema(collection)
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
        candidate_query = build_kassa_query(saved_filters)
        if query_can_load(saved_filters, candidate_query, load_mode):
            initial_frame = fetch_dataframe(
                collection,
                candidate_query,
                schema_columns,
                load_mode=load_mode,
            )
            initial_frame = order_dataframe_columns(initial_frame, table_settings)
            initial_query = candidate_query
    except (PostgresError, ValueError) as error:
        LOGGER.warning("Initial filtered load failed: %s", error)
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
        initial_status = status_markdown(len(initial_frame))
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
        "query": initial_query,
        "frame": initial_frame.copy(deep=True),
        "syncing": False,
        "closed": False,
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
        """Выполняет запрос по выбранным фильтрам и заменяет показанные строки."""
        try:
            query = build_kassa_query(state["filters"])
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
            fresh_frame = fetch_dataframe(
                collection,
                query,
                schema_columns,
                load_mode=state["load_mode"],
            )
            fresh_frame = order_dataframe_columns(
                fresh_frame,
                state["table_settings"],
            )
            table.value = fresh_frame
            table.selection = []
            state["query"] = query
            state["frame"] = fresh_frame.copy(deep=True)
            set_sync_status(table, status_markdown(len(fresh_frame), "фильтры применены"))
            write_filter_url(url_page_name, collect_filter_state(state["filters"]))
        except (PostgresError, ValueError) as error:
            LOGGER.warning("Applying filters failed: %s", error)
            set_sync_status(table, status_markdown(
                len(state["frame"]), "не удалось применить фильтры", True
            ))
            notify(str(error), "error")

    posting_dialog = pmui.Dialog(
        title="Новая проводка", open=False, show_close_button=True,
        close_on_click=False, width_option="md",
        sx={"& .MuiDialog-paper": {"maxHeight": "85vh"}},
    )
    counterparty_dialog = pmui.Dialog(
        open=False, show_close_button=True, close_on_click=False,
        width_option="sm",
    )
    form = {"widgets": {}, "busy": False, "counterparty_id": None, "posting_record": None}
    add_posting_button = pmui.Button(
        label="Проводка", icon="add", size="small", variant="text",
        disabled=not can_create, sizing_mode="fixed",
    )
    correct_posting_button = pmui.Button(
        label="Корректировка проводки", icon="edit", size="small", variant="text",
        disabled=True, sizing_mode="fixed",
    )
    save_posting_button = pmui.Button(label="Сохранить", icon="save", color="primary")
    save_counterparty_button = pmui.Button(label="Сохранить", icon="save", color="primary")

    def column_setting(field):
        return next(
            (item for item in state["table_settings"] if item["field"] == field),
            {"field": field, "title": field},
        )

    def form_reference(field):
        return column_setting(field).get("type_format") or FORM_REFERENCES[field]

    def account_options(field):
        options = load_lookup_options(database, form_reference(field))
        if not any(item["id"] == CASH_ACCOUNT for items in options.values() for item in items):
            options = {"Касса": [{"id": CASH_ACCOUNT, "name": "Касса"}], **options}
        return options

    def counterparty_reference():
        references = lookup_references_as_list(form_reference("kontragent"))
        reference = next(
            (item for item in references if item["table"] == COUNTERPARTY_COLLECTION), None,
        )
        if reference is None or reference["_sid"] != "_sid":
            raise ValueError(
                f"В настройках kontragent нужен источник {COUNTERPARTY_COLLECTION} с ключом _sid."
            )
        if reference["name"] not in COUNTERPARTY_EDITABLE_FIELDS:
            raise ValueError("Поле наименования контрагента должно входить в разрешённые поля.")
        return reference

    def update_accounts(event=None):
        debit = form["widgets"]["schetdt"]
        credit = form["widgets"]["schetkt"]
        cash_debit = debit.value == CASH_ACCOUNT
        credit.data = {
            group: [item for item in items if (item["id"] != CASH_ACCOUNT) == cash_debit]
            for group, items in form["credit_options"].items()
        }
        credit.disabled = not cash_debit
        if not cash_debit:
            credit.value = CASH_ACCOUNT
        elif credit.value == CASH_ACCOUNT:
            credit.value = None

    def open_counterparty(edit=False):
        try:
            if not (can_update if edit else can_create):
                raise ValueError("Недостаточно прав для изменения справочника.")
            reference = counterparty_reference()
            record = None
            if edit:
                selected = form["widgets"]["kontragent"].value
                if selected is None:
                    raise ValueError("Выберите контрагента для редактирования.")
                records = database[COUNTERPARTY_COLLECTION].fetch_documents({
                    "$and": [{"_sid": selected}, reference.get("filtr", {})],
                }, limit=1)
                record = records[0] if records else None
                if record is None:
                    raise ValueError(f"Можно редактировать только контрагентов из {COUNTERPARTY_COLLECTION}.")
            form["counterparty_id"] = record["_id"] if record else None
            form["counterparty_widgets"] = {
                field: pmui.TextInput(
                    label=title, value=str((record or {}).get(field) or ""),
                    sizing_mode="stretch_width",
                )
                for field, title in COUNTERPARTY_EDITABLE_FIELDS.items()
                if field not in {"_id", "_sid"} and not field.startswith("$") and "." not in field
            }
            cancel = pmui.Button(label="Отмена", variant="text")
            cancel.on_click(lambda event: setattr(counterparty_dialog, "open", False))
            counterparty_dialog.title = "Редактирование контрагента" if edit else "Новый контрагент"
            counterparty_dialog.objects = [
                *form["counterparty_widgets"].values(),
                pmui.Row(save_counterparty_button, cancel),
            ]
            counterparty_dialog.open = True
        except (PostgresError, TypeError, ValueError) as error:
            notify(str(error), "error")

    def save_counterparty(event=None):
        if form["busy"] or not counterparty_dialog.open:
            return
        try:
            form["busy"] = True
            save_counterparty_button.disabled = True
            reference = counterparty_reference()
            record_id = form["counterparty_id"]
            if not (can_create if record_id is None else can_update):
                raise ValueError("Недостаточно прав для изменения справочника.")
            values = {
                field: widget.value.strip()
                for field, widget in form["counterparty_widgets"].items()
                if field in COUNTERPARTY_EDITABLE_FIELDS
            }
            if not values.get(reference["name"]):
                raise ValueError("Заполните наименование контрагента.")
            target = database[COUNTERPARTY_COLLECTION]
            if record_id is None:
                selected = new_id()
                target.insert_row({**values, "_sid": selected})
            else:
                records = target.fetch_documents({"_id": str(record_id)}, limit=1)
                record = records[0] if records else None
                if record is None:
                    raise ValueError("Контрагент уже удалён.")
                selected = record["_sid"]
                updated_count = target.update_rows([record_id], set_values=values)
                if updated_count != 1:
                    raise ValueError("Контрагент уже удалён.")
            write_action_log(
                user_id, "create" if record_id is None else "update", "row",
                selected, values[reference["name"]], COUNTERPARTY_COLLECTION,
            )
            counterparty_dialog.open = False
            # Close before refreshing so a failed lookup cannot duplicate the insert.
            widget = form["widgets"]["kontragent"]
            try:
                options = load_lookup_options(database, form_reference("kontragent"))
            except (PostgresError, ValueError):
                options = {group: list(items) for group, items in widget.data.items()}
            items = options.setdefault(COUNTERPARTY_COLLECTION, [])
            items[:] = [item for item in items if item["id"] != selected]
            items.append({"id": selected, "name": values[reference["name"]]})
            widget.data = options
            widget.value = selected
            notify("Контрагент сохранён", "success")
            state["frame"] = apply_table_settings(
                table, state["frame"], state["table_settings"], database,
            )
            set_table_header_filters(table, prefilters_enabled, state["table_settings"])
        except (PostgresError, TypeError, ValueError) as error:
            notify(str(error), "error")
        finally:
            form["busy"] = False
            save_counterparty_button.disabled = False

    def validate_required_fields(values):
        for field, title in (
            ("create_prov", "Дата"), ("summa", "Сумма"),
            ("organizaciya", "Организация"), ("schetdt", "Дебет"), ("schetkt", "Кредит"),
        ):
            value = values.get(field)
            if value is None or (isinstance(value, str) and not value.strip()):
                raise ValueError(f"Заполните обязательное поле «{title}».")
        amount = parse_amount(values["summa"])
        if amount is None or not math.isfinite(amount):
            raise ValueError("Укажите корректную сумму.")
        if (values["schetdt"] == CASH_ACCOUNT) == (values["schetkt"] == CASH_ACCOUNT):
            raise ValueError("Выберите счета: ровно один из них должен быть kassa.")

    def posting_values():
        values = {field: widget.value for field, widget in form["widgets"].items()}
        values["summa"] = form["widgets"]["summa"].value_input
        values["description"] = form["widgets"]["description"].value_input
        return values

    def comparable_posting(values):
        """Сравнивает значения полей без служебных дат и отображаемого имени."""
        values = {field: value for field, value in values.items() if field != "manager"}
        values["summa"] = parse_amount(values["summa"])
        return values

    def posting_has_changes(values):
        return form["posting_record"] is None or (
            comparable_posting(values) != form["initial_values"]
        )

    def update_save_button(event=None):
        try:
            values = posting_values()
            validate_required_fields(values)
            valid = posting_has_changes(values)
        except (KeyError, TypeError, ValueError, OverflowError):
            valid = False
        save_posting_button.disabled = form["busy"] or not valid

    def open_posting(event=None, record=None):
        if not (can_create if record is None else can_update):
            notify("Недостаточно прав для изменения проводок", "error")
            return
        try:
            manager_id = user_id
            user = (
                context.get("user") if manager_id == user_id else None
            ) or get_user(manager_id) or {}
            widgets = {}
            labels = {
                "create_prov": "Дата", "summa": "Сумма", "description": "Комментарий",
                "manager": "Менеджер", "kontragent": "Контрагент",
                "organizaciya": "Организация", "schetdt": "Дебет", "schetkt": "Кредит",
            }
            for field in POSTING_FORM_FIELDS:
                setting = column_setting(field)
                label = setting.get("title") or labels[field]
                if label == field:
                    label = labels[field]
                if field in {"kontragent", "organizaciya", "schetdt", "schetkt"}:
                    options = (account_options(field) if field in {"schetdt", "schetkt"}
                               else load_lookup_options(database, form_reference(field)))
                    widget = TomSelectWidget(
                        label=label, data=options,
                        value=record.get(field) if record else (CASH_ACCOUNT if field == "schetdt" else None),
                        multiple=False, popup_on_top=True, sizing_mode="stretch_width",
                    )
                elif field == "create_prov":
                    widget = RussianDatePicker(
                        label=label, value=record["create_prov"].date() if record else datetime.now().date(),
                        date_format=setting.get("type_format") or DEFAULT_DATE_FORMAT,
                        views=setting.get("calendar_views") or DEFAULT_CALENDAR_VIEWS,
                        sizing_mode="stretch_width",
                    )
                elif field == "description":
                    widget = pmui.TextAreaInput(
                        label=label, value=(record or {}).get(field) or "", sizing_mode="stretch_width",
                    )
                else:
                    widget = pmui.TextInput(
                        label=label, value=(user.get("name") or user.get("username") or manager_id)
                        if field == "manager" else str(record.get(field, "")) if record else "",
                        disabled=field == "manager", sizing_mode="stretch_width",
                        variant="standard" if field == "summa" else "outlined",
                    )
                widget.margin = 0
                if field in {"create_prov", "summa"}:
                    widget.align = ("start", "end")
                widgets[field] = widget
            form["widgets"] = widgets
            form["posting_record"] = record
            form["credit_options"] = widgets["schetkt"].data
            for field in ("schetdt", "schetkt"):
                if not any(item["id"] == CASH_ACCOUNT for items in widgets[field].data.values() for item in items):
                    raise ValueError(f"В справочнике {field} отсутствует значение {CASH_ACCOUNT}.")
            widgets["schetdt"].param.watch(update_accounts, "value")
            update_accounts()
            form["initial_values"] = comparable_posting(posting_values())
            for field in POSTING_FORM_FIELDS:
                widgets[field].param.watch(
                    update_save_button, "value_input" if field in {"summa", "description"} else "value",
                )
            update_save_button()
            add_counterparty = pmui.IconButton(
                icon="add", description="Новый контрагент", disabled=not can_create,
                width=40, height=40, sizing_mode="fixed", margin=0,
            )
            edit_counterparty = pmui.IconButton(
                icon="edit", description="Редактировать контрагента", disabled=not can_update,
                width=40, height=40, sizing_mode="fixed", margin=0,
            )
            add_counterparty.on_click(lambda event: open_counterparty())
            edit_counterparty.on_click(lambda event: open_counterparty(edit=True))
            cancel = pmui.Button(label="Отмена", variant="text")
            cancel.on_click(lambda event: setattr(posting_dialog, "open", False))
            posting_dialog.objects = [
                pn.Row(
                    widgets["create_prov"], pn.Spacer(width=16), widgets["summa"],
                    sizing_mode="stretch_width", margin=0, align="end",
                ),
                widgets["description"],
                pn.Row(
                    widgets["kontragent"], add_counterparty, edit_counterparty,
                    sizing_mode="stretch_width", margin=0, align="end",
                ),
                widgets["organizaciya"],
                pn.Row(
                    widgets["schetdt"], pn.Spacer(width=16), widgets["schetkt"],
                    sizing_mode="stretch_width", margin=0,
                ),
                pn.Row(
                    widgets["manager"],
                    pn.Spacer(sizing_mode="stretch_width", margin=0),
                    pn.Spacer(sizing_mode="stretch_width", margin=0),
                    sizing_mode="stretch_width", margin=0,
                ),
            ] + [pmui.Row(save_posting_button, cancel)]
            for form_row in posting_dialog.objects:
                form_row.margin = (8, 0, 4, 0)
            posting_dialog.title = "Корректировка проводки" if record else "Новая проводка"
            posting_dialog.open = True
        except (PostgresError, TypeError, ValueError) as error:
            notify(str(error), "error")

    def save_posting(event=None):
        if form["busy"] or not posting_dialog.open:
            return
        try:
            record = form["posting_record"]
            if not (can_create if record is None else can_update):
                raise ValueError("Недостаточно прав для изменения проводок.")
            values = posting_values()
            validate_required_fields(values)
            if not posting_has_changes(values):
                raise ValueError("Нет изменений для сохранения.")
            if not values["create_prov"]:
                raise ValueError("Укажите дату проводки.")
            amount = parse_amount(values["summa"])
            if amount is None or not math.isfinite(amount):
                raise ValueError("Укажите корректную сумму.")
            debit, credit = values["schetdt"], values["schetkt"]
            if not debit or not credit or (debit == CASH_ACCOUNT) == (credit == CASH_ACCOUNT):
                raise ValueError("Выберите счета: ровно один из них должен быть kassa.")
            for field in ("kontragent", "organizaciya", "schetdt", "schetkt"):
                if values[field] is not None and not any(
                    item["id"] == values[field]
                    for items in form["widgets"][field].data.values() for item in items
                ):
                    raise ValueError(f"Выберите значение {field} из списка.")
            posting_date = datetime.combine(values["create_prov"], datetime.min.time())
            now = datetime.now()
            values.update(
                create_prov=posting_date, summa=amount,
                manager=user_id,
                update_at=now, period=posting_date,
                stdds=credit if debit == CASH_ACCOUNT else debit,
                tip="prov", istochnik=ISTOCHNIK, current_posting=CURRENT_POSTING,
            )
            form["busy"] = True
            save_posting_button.disabled = True
            if record is None:
                values.update(create_at=now, provodka_id=new_id())
                collection.insert_row(values)
            else:
                save_postgres_posting_correction(record, values, source=ISTOCHNIK)
            write_action_log(
                user_id, "create" if record is None else "update", "row",
                values["provodka_id"] if record is None else record["provodka_id"],
                "Проводка", COLLECTION_NAME, f"Источник: {ISTOCHNIK}",
            )
            posting_dialog.open = False
            apply_filters(remember=False)
            notify("Проводка создана" if record is None else "Корректировка проводки сохранена", "success")
        except (PostgresError, KeyError, RuntimeError, TypeError, ValueError, OverflowError) as error:
            notify(str(error), "error")
        finally:
            form["busy"] = False
            update_save_button()

    add_posting_button.on_click(open_posting)
    save_posting_button.on_click(save_posting)
    save_counterparty_button.on_click(save_counterparty)

    def update_correction_action(event=None):
        correct_posting_button.disabled = not can_update or len(table.selection or []) != 1

    def edit_posting(event=None):
        if not can_update:
            notify("Недостаточно прав для изменения проводок", "error")
            return
        try:
            if len(table.selection or []) != 1:
                raise ValueError("Выберите одну проводку для корректировки.")
            row_id = str(table.value.iloc[table.selection[0]]["_id"])
            records = collection.fetch_documents({
                "_id": row_id, "istochnik": ISTOCHNIK,
                "current_posting": CURRENT_POSTING,
            }, limit=1)
            record = records[0] if records else None
            if record is None:
                raise ValueError("Проводка не найдена.")
            open_posting(record=record)
        except (PostgresError, IndexError, KeyError, TypeError, ValueError) as error:
            notify(str(error), "error")

    correct_posting_button.on_click(edit_posting)
    table.param.watch(update_correction_action, "selection")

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
            if (state["closed"] or not session_is_connected(document)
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
    if document is not None:
        document.on_event(ConnectionLost, close_session)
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
        add_posting_button,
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
        filter_drawer,
        # Keep a real, shrinkable viewport for Tabulator after its data is
        # replaced; otherwise its native scroll holders can be clipped.
        sizing_mode="stretch_both",
        styles={
            "flex": "1 1 0",
            "min-height": "0",
            "overflow": "hidden",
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
        posting_dialog,
        counterparty_dialog,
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
