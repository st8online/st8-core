# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Минимальный пример отдельной страницы для динамического меню."""

from datetime import datetime

import panel as pn
import panel_material_ui as pmui


def create_page(context=None):
    context = context or {}
    user = context.get("user") or {}
    edit_actions = set(context.get("edit_actions", []) or [])

    name_input = pmui.TextInput(
        label="Текст для приветствия",
        value=user.get("name", "Пользователь"),
        variant="standard",
        width=320,
    )
    show_button = pmui.Button(
        label="Показать", icon="play_arrow", color="primary", width=150
    )
    result = pn.pane.Alert(
        "Нажмите кнопку — обработчик обновит этот блок.",
        alert_type="info",
        width=520,
    )
    operation_status = pn.pane.Alert(
        "Кнопки ниже показывают права редактирования текущей страницы.",
        alert_type="info",
        width=620,
    )
    create_button = pmui.Button(
        label="Добавить",
        icon="add",
        color="primary",
        disabled="create" not in edit_actions,
    )
    update_button = pmui.Button(
        label="Изменить",
        icon="edit",
        color="primary",
        disabled="update" not in edit_actions,
    )
    delete_button = pmui.Button(
        label="Удалить",
        icon="delete",
        color="error",
        disabled="delete" not in edit_actions,
    )

    def show_greeting(_):
        current_time = datetime.now().strftime("%H:%M:%S")
        result.object = f"Здравствуйте, {name_input.value}! Сейчас {current_time}."
        result.alert_type = "success"

    show_button.on_click(show_greeting)

    def show_operation(action_label):
        operation_status.object = f"Разрешённое действие: {action_label}."
        operation_status.alert_type = "success"

    create_button.on_click(lambda _: show_operation("добавление"))
    update_button.on_click(lambda _: show_operation("изменение"))
    delete_button.on_click(lambda _: show_operation("удаление"))

    user_id = context.get("user_id", "не указан")
    page_data = context.get("page") or {}
    return pmui.Column(
        pn.pane.Markdown("## Пример отдельной Panel-страницы"),
        pn.pane.Markdown(
            "Этот интерфейс загружен из `example_page.py`. Файл экспортирует "
            "функцию `create_page(context)` и может содержать любые виджеты Panel."
        ),
        pmui.Row(name_input, show_button, align="end"),
        result,
        pn.pane.Markdown("### Права редактирования"),
        pmui.Row(create_button, update_button, delete_button),
        operation_status,
        pn.pane.JSON(
            {
                "user_id": user_id,
                "page_id": page_data.get("id"),
                "python_file": page_data.get("python_file"),
                "edit_actions": sorted(edit_actions),
            },
            depth=2,
            name="Контекст, переданный главной страницей",
        ),
        sizing_mode="stretch_width",
    )


def main(context=None):
    return create_page(context)
