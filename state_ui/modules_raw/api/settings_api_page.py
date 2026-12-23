# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Системная страница настроек «API»."""

from datetime import datetime

import pandas as pd
import panel as pn
import panel_material_ui as pmui

from app_common import (
    COMPACT_TABULATOR_STYLESHEET,
    TABULATOR_ROW_HEIGHT,
    TABLE_INDEX_FORMATTER,
    TABLE_INDEX_TITLE,
    TABLE_INDEX_WIDTH,
    notify_user,
    table_pagination_configuration,
)
from app_db import build_unique_options, list_groups, new_id
from .api_tokens import get_api_account, list_api_accounts, save_api_account


API_COLUMNS = [
    "id", "name", "groups", "active", "validity", "expires_at",
    "created_at", "updated_at", "action", "group_ids",
]


def _format_date(value):
    if not isinstance(value, datetime):
        return ""
    return value.strftime("%Y-%m-%d %H:%M:%S %Z")


def _api_accounts_dataframe():
    groups_by_id = {group["id"]: group for group in list_groups()}
    rows = []
    for account in list_api_accounts():
        group_ids = account.get("group_ids", [])
        rows.append({
            "id": account["id"],
            "name": account["name"],
            "groups": ", ".join(groups_by_id[group_id]["name"] for group_id in group_ids
                                if group_id in groups_by_id),
            "active": bool(account["active"]),
            "validity": (f"{account['validity_days']} дней"
                         if account["validity_days"] else "Бессрочно"),
            "expires_at": _format_date(account["expires_at"]),
            "created_at": _format_date(account["created_at"]),
            "updated_at": _format_date(account["updated_at"]),
            "action": '<button title="Редактировать">✎</button>',
            "group_ids": group_ids,
        })
    return pd.DataFrame(rows, columns=API_COLUMNS)


def create_page(context=None):
    """Создаёт страницу управления отдельными API-учётными записями."""
    context = context or {}
    if not context.get("is_admin", False):
        return pn.pane.Alert("Недостаточно прав.", alert_type="danger")
    actor_id = context.get("user_id")
    state = {"mode": None, "item_id": None, "rotate": False}

    account_id_input = pmui.TextInput(label="ID", variant="standard", sizing_mode="stretch_width")
    account_name_input = pmui.TextInput(label="Имя", variant="standard", sizing_mode="stretch_width")
    account_groups_input = pmui.MultiChoice(
        label="Группы", options={}, value=[], variant="standard", sizing_mode="stretch_width"
    )
    account_active_input = pmui.Checkbox(label="API-запись активна", value=True)
    account_validity_input = pmui.Select(
        label="Срок действия токена",
        options={"30 дней": 30, "60 дней": 60, "90 дней": 90, "Бессрочно": 0},
        value=30,
        variant="standard",
        sizing_mode="stretch_width",
    )
    token_input = pmui.TextInput(
        label="Токен", value="", disabled=True,
        helper_text="Текущий токен не отображается; пустое поле сохраняет его.",
        variant="standard", sizing_mode="stretch_width",
    )
    rotate_button = pmui.Button(label="Сгенерировать новый токен", icon="refresh", variant="text")
    rotation_notice = pn.pane.Markdown("", sizing_mode="stretch_width")
    save_button = pmui.Button(label="Сохранить", icon="save", color="primary")
    close_button = pmui.Button(label="Закрыть", variant="text")
    dialog = pmui.Dialog(
        sx={
            "& .MuiDialog-paper": {
                "width": 620, "maxWidth": "95vw", "maxHeight": "85vh", "overflow": "hidden",
            },
            "& .MuiDialogContent-root": {"overflowY": "auto"},
        }
    )

    revealed_token = pn.pane.Markdown("", styles={"overflow-wrap": "anywhere"})
    reveal_close_button = pmui.Button(label="Закрыть", variant="text")
    reveal_dialog = pmui.Dialog(
        objects=[
            pn.pane.Markdown("### Новый API-токен"),
            pn.pane.Alert(
                "Скопируйте токен сейчас. После закрытия окна он больше не будет показан.",
                alert_type="warning",
            ),
            revealed_token,
            reveal_close_button,
        ],
        sx={"& .MuiDialog-paper": {"width": 620, "maxWidth": "95vw"}},
    )

    accounts_table = pn.widgets.Tabulator(
        _api_accounts_dataframe(),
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
            "groups": "Группы",
            "active": "Активна",
            "validity": "Срок токена",
            "expires_at": "Истекает",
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
    add_button = pmui.Button(
        label="Добавить API-запись", icon="add", color="primary", sizing_mode="fixed"
    )

    def refresh_table():
        accounts_table.value = _api_accounts_dataframe()

    def refresh_groups():
        account_groups_input.options = build_unique_options(list_groups())

    def show_dialog(title):
        objects = [
            pn.pane.Markdown(f"### {title}"),
            account_id_input,
            account_name_input,
            account_groups_input,
            account_active_input,
            account_validity_input,
            token_input,
        ]
        if state["mode"] == "edit":
            objects.extend([rotate_button, rotation_notice])
        objects.append(pmui.Row(save_button, close_button))
        dialog.objects = objects
        dialog.open = True

    def open_new(_=None):
        state.update({"mode": "new", "item_id": None, "rotate": False})
        refresh_groups()
        account_id_input.disabled = False
        account_id_input.value = new_id()
        account_name_input.value = ""
        account_groups_input.value = []
        account_active_input.value = True
        account_validity_input.value = 30
        token_input.value = ""
        rotation_notice.object = ""
        show_dialog("Новая API-запись")

    def open_edit(account_id):
        account = get_api_account(account_id)
        if account is None:
            refresh_table()
            return
        state.update({"mode": "edit", "item_id": account_id, "rotate": False})
        refresh_groups()
        account_id_input.disabled = True
        account_id_input.value = account["id"]
        account_name_input.value = account["name"]
        account_groups_input.value = [
            group_id for group_id in account["group_ids"]
            if group_id in set(account_groups_input.options.values())
        ]
        account_active_input.value = bool(account["active"])
        account_validity_input.value = account["validity_days"] or 0
        token_input.value = ""
        rotation_notice.object = ""
        show_dialog("Редактирование API-записи")

    def mark_rotation(_):
        state["rotate"] = True
        rotation_notice.object = "Новый токен будет создан после сохранения. Старый сразу перестанет работать."

    def save_dialog(_):
        try:
            saved_id, token = save_api_account(
                account_id_input.value,
                account_name_input.value,
                account_groups_input.value,
                account_active_input.value,
                account_validity_input.value or None,
                create=state["mode"] == "new",
                rotate=state["rotate"],
                actor_id=actor_id,
            )
        except Exception as error:
            notify_user(error, "error", duration=8000)
            return
        state.update({"mode": "edit", "item_id": saved_id, "rotate": False})
        dialog.open = False
        refresh_table()
        notify_user("API-запись сохранена.", "success")
        if token:
            revealed_token.object = f"`{token}`"
            reveal_dialog.open = True

    def close_dialog(_):
        state["rotate"] = False
        dialog.open = False

    def close_reveal(_):
        revealed_token.object = ""
        reveal_dialog.open = False

    def clear_revealed_token(event):
        if not event.new:
            revealed_token.object = ""

    def click_action(event):
        if event.row is None:
            return
        row = accounts_table.value.iloc[int(event.row)]
        open_edit(str(row["id"]))

    add_button.on_click(open_new)
    rotate_button.on_click(mark_rotation)
    save_button.on_click(save_dialog)
    close_button.on_click(close_dialog)
    reveal_close_button.on_click(close_reveal)
    reveal_dialog.param.watch(clear_revealed_token, "open")
    accounts_table.on_click(click_action, column="action")

    return pmui.Column(
        pn.pane.Markdown("## API"),
        add_button,
        pn.pane.Markdown(
            "API-записи работают только через токен. Права определяются назначенными группами."
        ),
        accounts_table,
        dialog,
        reveal_dialog,
        sizing_mode="stretch_width",
    )


def main(context=None):
    return create_page(context)
