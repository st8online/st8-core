# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Системная страница настроек «Группы и страницы»."""

import pandas as pd
import panel as pn
import panel_material_ui as pmui
from settings_theme_page import TABLE_STYLESHEET

from app_common import (
    COMPACT_TABULATOR_STYLESHEET,
    TABULATOR_ROW_HEIGHT,
    table_pagination_configuration,
    TABLE_INDEX_FORMATTER,
    TABLE_INDEX_TITLE,
    TABLE_INDEX_WIDTH,
    notify_user,
)
from app_db import (
    delete_group,
    get_group,
    list_folders,
    list_groups,
    list_pages,
    save_group,
)


GROUP_COLUMNS = [
    "id",
    "name",
    "type",
    "pages",
    "edit_pages",
    "action",
    "page_ids",
    "page_edit_permissions",
    "is_admin",
]
PAGE_PERMISSION_COLUMNS = [
    "page_id",
    "page",
    "folders",
    "can_view",
    "can_create",
    "can_update",
    "can_delete",
]


def _groups_dataframe():
    rows = []
    for group in list_groups():
        is_admin = bool(group.get("is_admin"))
        rows.append(
            {
                "id": group["id"],
                "name": group.get("name", ""),
                "type": "Системная" if is_admin else "Пользовательская",
                "pages": "Все" if is_admin else len(group.get("page_ids", []) or []),
                "edit_pages": (
                    "Все"
                    if is_admin
                    else len(group.get("page_edit_permissions", []) or [])
                ),
                "action": (
                    '<button title="Системная группа">🔒</button>'
                    if is_admin
                    else '<button title="Редактировать">✎</button>'
                ),
                "page_ids": list(group.get("page_ids", []) or []),
                "page_edit_permissions": list(
                    group.get("page_edit_permissions", []) or []
                ),
                "is_admin": is_admin,
            }
        )
    return pd.DataFrame(rows, columns=GROUP_COLUMNS)


def _page_permissions_dataframe(group=None):
    group = group or {}
    selected_page_ids = set(group.get("page_ids", []) or [])
    edit_by_page = {
        str(permission.get("page_id")): set(permission.get("actions", []) or [])
        for permission in group.get("page_edit_permissions", []) or []
        if permission.get("page_id")
    }
    folder_names = {
        folder["id"]: folder.get("label", folder["id"])
        for folder in list_folders()
    }

    rows = []
    for page in list_pages():
        page_id = page["id"]
        actions = edit_by_page.get(page_id, set())
        page_folders = [
            folder_names[folder_id]
            for folder_id in page.get("folder_ids", []) or []
            if folder_id in folder_names
        ]
        rows.append(
            {
                "page_id": page_id,
                "page": page.get("label", "Без названия"),
                "folders": ", ".join(page_folders) or "Корень меню",
                "can_view": page_id in selected_page_ids,
                "can_create": "create" in actions,
                "can_update": "update" in actions,
                "can_delete": "delete" in actions,
            }
        )
    return pd.DataFrame(rows, columns=PAGE_PERMISSION_COLUMNS)


def create_page(context=None):
    """Создаёт самостоятельную страницу управления группами и правами."""
    context = context or {}
    current_user_id = context.get("user_id")
    on_access_change = context.get("on_access_change")
    state = {"mode": None, "item_id": None}

    group_name_input = pmui.TextInput(
        label="Наименование группы", variant="standard", sizing_mode="stretch_width"
    )
    permission_editor = {
        "type": "tickCross",
        "tristate": False,
        "indeterminateValue": False,
    }
    permission_formatter = {"type": "tickCross", "allowEmpty": False}
    group_permissions_table = pn.widgets.Tabulator(
        _page_permissions_dataframe(),
        theme="materialize",
        pagination="local",
        page_size=15,
        layout="fit_data_stretch",
        height=440,
        show_index=True,
        selectable=False,
        disabled=False,
        hidden_columns=["page_id"],
        widths={"index": TABLE_INDEX_WIDTH},
        header_filters={"page": {"type": "input"}, "folders": {"type": "input"}},
        titles={
            "index": TABLE_INDEX_TITLE,
            "page": "Страница",
            "folders": "Папки",
            "can_view": "Просмотр",
            "can_create": "Добавление",
            "can_update": "Изменение",
            "can_delete": "Удаление",
        },
        editors={
            "page": None,
            "folders": None,
            "can_view": permission_editor,
            "can_create": permission_editor,
            "can_update": permission_editor,
            "can_delete": permission_editor,
        },
        formatters={
            "index": dict(TABLE_INDEX_FORMATTER),
            "can_view": permission_formatter,
            "can_create": permission_formatter,
            "can_update": permission_formatter,
            "can_delete": permission_formatter,
        },
        configuration={
            **table_pagination_configuration(),
            "rowHeight": TABULATOR_ROW_HEIGHT,
            "editTriggerEvent": "click",
            "columns": [
                {"field": "page", "minWidth": 180, "frozen": True},
                {"field": "folders", "minWidth": 160},
                {"field": "can_view", "width": 105, "hozAlign": "center"},
                {"field": "can_create", "width": 115, "hozAlign": "center"},
                {"field": "can_update", "width": 105, "hozAlign": "center"},
                {"field": "can_delete", "width": 95, "hozAlign": "center"},
            ],
        },
        stylesheets=[COMPACT_TABULATOR_STYLESHEET, TABLE_STYLESHEET],
        sizing_mode="stretch_width",
    )

    save_button = pmui.Button(label="Сохранить", icon="save", color="primary")
    delete_button = pmui.Button(label="Удалить", icon="delete", color="error")
    close_button = pmui.Button(label="Закрыть", variant="text")
    dialog = pmui.Dialog(
        sx={
            "& .MuiDialog-paper": {
                "width": 1040,
                "maxWidth": "95vw",
                "minHeight": 360,
                "maxHeight": "85vh",
                "overflow": "hidden",
            },
            "& .MuiDialogContent-root": {"overflowY": "auto"},
        }
    )

    groups_table = pn.widgets.Tabulator(
        _groups_dataframe(),
        theme="materialize",
        pagination="local",
        page_size=20,
        layout="fit_data_stretch",
        show_index=True,
        disabled=True,
        hidden_columns=["page_ids", "page_edit_permissions", "is_admin"],
        widths={"index": TABLE_INDEX_WIDTH},
        titles={
            "index": TABLE_INDEX_TITLE,
            "id": "ID",
            "name": "Наименование",
            "type": "Тип",
            "pages": "Просмотр",
            "edit_pages": "Редактирование",
            "action": "✎",
        },
        formatters={
            "index": dict(TABLE_INDEX_FORMATTER),
            "action": "html",
        },
        configuration={
            **table_pagination_configuration(),
            "rowHeight": TABULATOR_ROW_HEIGHT,
            "columns": [{"field": "action", "width": 65}],
        },
        stylesheets=[COMPACT_TABULATOR_STYLESHEET],
        sizing_mode="stretch_width",
    )
    add_group_button = pmui.Button(
        label="Добавить группу", icon="group_add", color="primary", sizing_mode="fixed"
    )

    def show_status(message, alert_type="success"):
        notify_user(message, alert_type)

    def show_dialog_error(error):
        notify_user(error, "error", duration=8000)

    def refresh_groups_table():
        groups_table.value = _groups_dataframe()

    def normalize_permission_row(event):
        """Поддерживает правило: редактирование возможно только с просмотром."""
        if event.row is None or event.column not in {
            "can_view",
            "can_create",
            "can_update",
            "can_delete",
        }:
            return

        frame = group_permissions_table.value.copy()
        row_position = int(event.row)
        if row_position < 0 or row_position >= len(frame):
            return

        row_index = frame.index[row_position]
        if event.column == "can_view" and not bool(event.value):
            frame.loc[row_index, ["can_create", "can_update", "can_delete"]] = False
        elif event.column != "can_view" and bool(event.value):
            frame.loc[row_index, "can_view"] = True
        group_permissions_table.value = frame

    def collect_group_permissions():
        page_ids = []
        edit_permissions = []
        for _, row in group_permissions_table.value.iterrows():
            page_id = str(row["page_id"])
            if not bool(row["can_view"]):
                continue
            page_ids.append(page_id)
            actions = [
                action
                for action, column in (
                    ("create", "can_create"),
                    ("update", "can_update"),
                    ("delete", "can_delete"),
                )
                if bool(row[column])
            ]
            if actions:
                edit_permissions.append({"page_id": page_id, "actions": actions})
        return page_ids, edit_permissions

    def group_dialog_objects(title, allow_delete):
        objects = [
            pn.pane.Markdown(f"### {title}"),
            group_name_input,
            pn.pane.Markdown(
                "#### Права на страницы\n"
                "Переключайте права в таблице. Для поиска используйте фильтры "
                "в заголовках «Страница» и «Папки»."
            ),
            group_permissions_table,
            pn.pane.Markdown(
                "Пользователь получает объединение страниц всех своих групп. "
                "Редактирование автоматически включает просмотр. Системная "
                "группа «Администратор» всегда имеет полный доступ."
            ),
        ]
        buttons = [save_button]
        if allow_delete:
            buttons.append(delete_button)
        buttons.append(close_button)
        objects.append(pmui.Row(*buttons))
        dialog.objects = objects

    def open_new_group(_=None):
        state.update({"mode": "new", "item_id": None})
        group_name_input.value = ""
        group_permissions_table.value = _page_permissions_dataframe()
        group_dialog_objects("Новая группа", allow_delete=False)
        dialog.open = True

    def open_edit_group(group_id):
        group = get_group(group_id)
        if not group:
            refresh_groups_table()
            return
        if group.get("is_admin") or group.get("code") == "administrator":
            show_status("Системная группа «Администратор» имеет полный доступ.", "info")
            return

        state.update({"mode": "edit", "item_id": group_id})
        group_name_input.value = group.get("name", "")
        group_permissions_table.value = _page_permissions_dataframe(group)
        group_dialog_objects("Редактирование группы", allow_delete=True)
        dialog.open = True

    def save_dialog(_):
        try:
            page_ids, edit_permissions = collect_group_permissions()
            saved_id = save_group(
                state["item_id"],
                group_name_input.value,
                page_ids,
                edit_permissions,
                actor_id=current_user_id,
            )
        except Exception as error:
            show_dialog_error(error)
            return

        state.update({"mode": "edit", "item_id": saved_id})
        dialog.open = False
        refresh_groups_table()
        show_status("Группа сохранена.", "success")
        if callable(on_access_change):
            on_access_change()

    def delete_dialog(_):
        try:
            delete_group(state["item_id"])
        except Exception as error:
            show_dialog_error(error)
            return

        dialog.open = False
        refresh_groups_table()
        show_status("Группа удалена.", "success")
        if callable(on_access_change):
            on_access_change()

    def close_dialog(_):
        dialog.open = False

    def click_group_action(event):
        if event.row is None:
            return
        row = groups_table.value.iloc[int(event.row)]
        open_edit_group(str(row["id"]))

    add_group_button.on_click(open_new_group)
    group_permissions_table.on_edit(normalize_permission_row)
    save_button.on_click(save_dialog)
    delete_button.on_click(delete_dialog)
    close_button.on_click(close_dialog)
    groups_table.on_click(click_group_action, column="action")

    return pmui.Column(
        pn.pane.Markdown("## Группы и страницы"),
        add_group_button,
        pn.pane.Markdown(
            "В обычной группе отметьте страницы, доступные её пользователям."
        ),
        groups_table,
        dialog,
        sizing_mode="stretch_width",
    )


def main(context=None):
    return create_page(context)
