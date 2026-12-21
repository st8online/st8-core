# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Системная страница настроек «Пользователи»."""

from datetime import datetime

import pandas as pd
import panel as pn
import panel_material_ui as pmui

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
    build_unique_options,
    delete_user,
    get_user,
    list_groups,
    list_users,
    new_id,
    save_user,
)


USER_COLUMNS = [
    "id",
    "name",
    "username",
    "email",
    "groups",
    "active",
    "last_login_at",
    "created_at",
    "updated_at",
    "action",
    "group_ids",
]


def _format_user_date(value, *, with_time=False):
    if not isinstance(value, datetime):
        return ""
    return value.strftime("%Y-%m-%d %H:%M:%S" if with_time else "%Y-%m-%d")


def _users_dataframe():
    groups_by_id = {group["id"]: group for group in list_groups()}
    rows = []
    for user in list_users():
        group_ids = list(user.get("group_ids", user.get("roles", [])) or [])
        group_names = [
            groups_by_id[group_id].get("name", group_id)
            for group_id in group_ids
            if group_id in groups_by_id
        ]
        rows.append(
            {
                "id": user["id"],
                "name": user.get("name", ""),
                "username": user.get("username", ""),
                "email": user.get("email", ""),
                "groups": ", ".join(sorted(group_names)),
                "active": bool(user.get("active", False)),
                "last_login_at": _format_user_date(
                    user.get("last_login_at"), with_time=True
                ),
                "created_at": _format_user_date(user.get("created_at")),
                "updated_at": _format_user_date(user.get("updated_at")),
                "action": '<button title="Редактировать">✎</button>',
                "group_ids": group_ids,
            }
        )
    return pd.DataFrame(rows, columns=USER_COLUMNS)


def create_page(context=None):
    """Создаёт самостоятельную страницу управления пользователями."""
    context = context or {}
    current_user_id = context.get("user_id", "admin")
    on_access_change = context.get("on_access_change")
    state = {"mode": None, "item_id": None}

    user_id_input = pmui.TextInput(
        label="ID пользователя", variant="standard", sizing_mode="stretch_width"
    )
    user_name_input = pmui.TextInput(
        label="Имя", variant="standard", sizing_mode="stretch_width"
    )
    user_login_input = pmui.TextInput(
        label="Логин", variant="standard", sizing_mode="stretch_width"
    )
    user_email_input = pmui.TextInput(
        label="Email", variant="standard", sizing_mode="stretch_width"
    )
    user_password_input = pmui.PasswordInput(
        label="Пароль", variant="standard", sizing_mode="stretch_width"
    )
    user_groups_input = pmui.MultiChoice(
        label="Группы",
        options={},
        value=[],
        variant="standard",
        sizing_mode="stretch_width",
    )
    user_active_input = pmui.Checkbox(label="Пользователь активен", value=True)

    save_button = pmui.Button(label="Сохранить", icon="save", color="primary")
    delete_button = pmui.Button(label="Удалить", icon="delete", color="error")
    close_button = pmui.Button(label="Закрыть", variant="text")
    dialog = pmui.Dialog(
        sx={
            "& .MuiDialog-paper": {
                "width": 620,
                "maxWidth": "95vw",
                "minHeight": 360,
                "maxHeight": "85vh",
                "overflow": "hidden",
            },
            "& .MuiDialogContent-root": {"overflowY": "auto"},
        }
    )

    users_table = pn.widgets.Tabulator(
        _users_dataframe(),
        theme="materialize",
        pagination="local",
        page_size=20,
        layout="fit_data_stretch",
        show_index=True,
        disabled=True,
        hidden_columns=["group_ids"],
        widths={"index": TABLE_INDEX_WIDTH},
        titles={
            "index": TABLE_INDEX_TITLE,
            "id": "ID",
            "name": "Имя",
            "username": "Логин",
            "email": "Email",
            "groups": "Группы",
            "active": "Активен",
            "last_login_at": "Дата авторизации",
            "created_at": "Дата создания",
            "updated_at": "Дата изменения",
            "action": "✎",
        },
        formatters={
            "index": dict(TABLE_INDEX_FORMATTER),
            "active": {"type": "tickCross"},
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
    add_user_button = pmui.Button(
        label="Добавить пользователя", icon="person_add", color="primary", sizing_mode="fixed"
    )

    def show_status(message, alert_type="success"):
        notify_user(message, alert_type)

    def show_dialog_error(error):
        notify_user(error, "error", duration=8000)

    def refresh_users_table():
        users_table.value = _users_dataframe()

    def refresh_group_options():
        user_groups_input.options = build_unique_options(list_groups())

    def user_dialog_objects(title, allow_delete):
        objects = [
            pn.pane.Markdown(f"### {title}"),
            user_id_input,
            user_name_input,
            user_login_input,
            user_email_input,
            user_password_input,
            user_groups_input,
            user_active_input,
            pn.pane.Markdown(
                "После входа ID пользователя определяется автоматически "
                "и используется для проверки прав доступа."
            ),
        ]
        buttons = [save_button]
        if allow_delete:
            buttons.append(delete_button)
        buttons.append(close_button)
        objects.append(pmui.Row(*buttons))
        dialog.objects = objects

    def open_new_user(_=None):
        state.update({"mode": "new", "item_id": None})
        refresh_group_options()
        user_id_input.disabled = False
        user_id_input.value = new_id()
        user_name_input.value = ""
        user_login_input.value = ""
        user_email_input.value = ""
        user_password_input.value = ""
        user_password_input.helper_text = "Обязательное поле для нового пользователя"
        user_groups_input.value = []
        user_active_input.value = True
        user_dialog_objects("Новый пользователь", allow_delete=False)
        dialog.open = True

    def open_edit_user(user_id):
        user = get_user(user_id)
        if not user:
            refresh_users_table()
            return

        state.update({"mode": "edit", "item_id": user_id})
        refresh_group_options()
        user_id_input.disabled = True
        user_id_input.value = user["id"]
        user_name_input.value = user.get("name", "")
        user_login_input.value = user.get("username", "")
        user_email_input.value = user.get("email", "")
        user_password_input.value = ""
        user_password_input.helper_text = "Оставьте пустым, чтобы сохранить прежний пароль"
        user_groups_input.value = [
            group_id
            for group_id in user.get("group_ids", user.get("roles", [])) or []
            if group_id in set(user_groups_input.options.values())
        ]
        user_active_input.value = bool(user.get("active", False))
        user_dialog_objects("Редактирование пользователя", allow_delete=True)
        dialog.open = True

    def save_dialog(_):
        try:
            saved_id = save_user(
                user_id_input.value,
                user_name_input.value,
                user_login_input.value,
                user_email_input.value,
                user_groups_input.value,
                user_active_input.value,
                create=state["mode"] == "new",
                password=user_password_input.value,
                actor_id=current_user_id,
            )
        except Exception as error:
            show_dialog_error(error)
            return

        state.update({"mode": "edit", "item_id": saved_id})
        user_password_input.value = ""
        dialog.open = False
        refresh_users_table()
        show_status("Пользователь сохранён.", "success")
        if callable(on_access_change):
            on_access_change()

    def delete_dialog(_):
        try:
            if state["item_id"] == str(current_user_id):
                raise ValueError("Нельзя удалить пользователя текущей сессии.")
            delete_user(state["item_id"])
        except Exception as error:
            show_dialog_error(error)
            return

        dialog.open = False
        user_password_input.value = ""
        refresh_users_table()
        show_status("Пользователь удалён.", "success")
        if callable(on_access_change):
            on_access_change()

    def close_dialog(_):
        dialog.open = False
        user_password_input.value = ""

    def click_user_action(event):
        if event.row is None:
            return
        row = users_table.value.iloc[int(event.row)]
        open_edit_user(str(row["id"]))

    add_user_button.on_click(open_new_user)
    save_button.on_click(save_dialog)
    delete_button.on_click(delete_dialog)
    close_button.on_click(close_dialog)
    users_table.on_click(click_user_action, column="action")

    return pmui.Column(
        pn.pane.Markdown("## Пользователи"),
        add_user_button,
        pn.pane.Markdown(
            "Пользователь получает права через одну или несколько групп. "
            "Неактивный пользователь не может открыть приложение."
        ),
        users_table,
        dialog,
        sizing_mode="stretch_width",
    )


def main(context=None):
    return create_page(context)
