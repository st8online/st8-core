# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Страница сохранения и восстановления версий настроек."""

from datetime import date, datetime
from html import escape
from io import BytesIO
from zoneinfo import ZoneInfo

import panel as pn
import panel_material_ui as pmui
import pandas as pd

from app_common import RussianDatePicker, notify_user
from settings_versions import (
    check_settings_version,
    create_settings_version,
    get_settings_version_payload,
    import_settings_version,
    list_settings_version_days,
    list_settings_versions,
    restore_settings_version,
)


MOSCOW = ZoneInfo("Europe/Moscow")


def create_page(context=None):
    context = context or {}
    if not context.get("is_admin"):
        raise PermissionError("Версии настроек доступны только администратору.")
    user_id = context.get("user_id")
    on_access_change = context.get("on_access_change")
    available_days = list_settings_version_days()

    day_picker = RussianDatePicker(
        label="День сохранения",
        value=available_days[0] if available_days else None,
        enabled_dates=[day.isoformat() for day in available_days],
        placeholder="Выберите день",
        sizing_mode="stretch_width",
    )
    description = pmui.TextInput(
        label="Комментарий к новой версии",
        placeholder="Например, настройки перед изменением отчёта",
        variant="standard",
        sizing_mode="stretch_width",
    )
    create_button = pmui.Button(label="Сохранить текущую версию", icon="save", color="primary")
    upload_input = pn.widgets.FileInput(label="Файл версии JSON", accept=".json")
    upload_button = pmui.Button(
        label="Загрузить версию из JSON", icon="upload", color="primary", disabled=True,
    )
    versions_table = pn.widgets.Tabulator(
        pd.DataFrame(columns=["id", "time", "actor", "description", "download"]),
        theme="materialize",
        layout="fit_data_stretch",
        height=330,
        show_index=False,
        selectable=1,
        disabled=False,
        editors={
            "id": None, "time": None, "actor": None,
            "description": None, "download": None,
        },
        formatters={"download": pn.io.JSCode("""
            function() {
                const button = document.createElement('button');
                button.type = 'button';
                button.textContent = 'Скачать';
                button.title = 'Скачать JSON версии';
                button.setAttribute('aria-label', button.title);
                button.style.padding = '4px 10px';
                button.style.border = '1px solid #b8c0cc';
                button.style.borderRadius = '4px';
                button.style.background = '#ffffff';
                button.style.cursor = 'pointer';
                return button;
            }
        """)},
        titles={
            "id": "Версия", "time": "Время", "actor": "Пользователь",
            "description": "Комментарий", "download": "Файл",
        },
        widths={"id": 90, "time": 140, "actor": 170, "download": 115},
        configuration={"columnDefaults": {"headerSort": False}},
        sizing_mode="stretch_width",
    )
    file_download = pn.widgets.FileDownload(
        label="Скачать JSON", filename="settings_version.json", visible=False,
    )
    restore_button = pmui.Button(
        label="Восстановить", icon="restore", color="warning", disabled=True,
    )
    status = pn.Column(sizing_mode="stretch_width")
    versions_info = pn.pane.Markdown("", sizing_mode="stretch_width")
    state = {"selected_version": None}

    def show_errors(errors, heading="Восстановление невозможно"):
        status.objects = [
            pn.pane.Alert(heading, alert_type="danger"),
            pn.pane.Markdown("\n".join(
                f"- {escape(str(reason))}" for reason in errors
            )),
        ]

    def refresh_available_days(preferred_day=None):
        days = list_settings_version_days()
        day_picker.enabled_dates = [day.isoformat() for day in days]
        if preferred_day in days:
            day_picker.value = preferred_day
        elif day_picker.value not in days:
            day_picker.value = days[0] if days else None

    def refresh_versions(select_id=""):
        day = day_picker.value
        if not isinstance(day, date):
            versions_table.selection = []
            state["selected_version"] = None
            versions_table.value = pd.DataFrame(
                columns=["id", "time", "actor", "description", "download"]
            )
            versions_info.object = (
                "Выберите день в календаре."
                if day_picker.enabled_dates else "Сохранённых версий пока нет."
            )
            restore_button.disabled = True
            return
        versions = list_settings_versions(day)
        rows = []
        for item in versions:
            created = item["created_at"].astimezone(MOSCOW).strftime("%H:%M:%S.%f")[:-3]
            rows.append({
                "id": int(item["id"]), "time": created,
                "actor": str(item["actor_id"]), "description": item["description"],
                "download": "",
            })
        versions_table.selection = []
        state["selected_version"] = None
        restore_button.disabled = True
        versions_table.value = pd.DataFrame(
            rows, columns=["id", "time", "actor", "description", "download"]
        )
        if select_id:
            matches = [index for index, row in enumerate(rows) if row["id"] == int(select_id)]
            if matches:
                versions_table.selection = matches
        versions_info.object = (
            f"Найдено версий: **{len(versions)}**. Новые версии находятся вверху списка."
            if versions else "За выбранный день версий нет."
        )

    def on_day_change(_):
        status.objects = []
        try:
            refresh_versions()
        except Exception as error:
            show_errors([error], "Не удалось загрузить версии")

    def on_version_change(event):
        selected = list(event.new or [])
        if not selected:
            state["selected_version"] = None
        else:
            state["selected_version"] = int(versions_table.value.iloc[selected[0]]["id"])
        restore_button.disabled = state["selected_version"] is None
        status.objects = []
        if state["selected_version"] is None:
            return
        try:
            errors = check_settings_version(state["selected_version"])
        except Exception as error:
            show_errors([error], "Не удалось проверить версию")
            restore_button.disabled = True
            return
        if errors:
            show_errors(errors)
            restore_button.disabled = True
        else:
            status.objects = [pn.pane.Alert(
                "Версия совместима с текущей структурой PostgreSQL. "
                "Перед восстановлением текущее состояние будет сохранено отдельно.",
                alert_type="success",
            )]

    def on_download(event):
        if event.row is None:
            return
        try:
            version_id = int(versions_table.value.iloc[int(event.row)]["id"])
            created_at, payload = get_settings_version_payload(version_id)
            filename = (
                f"settings_version_{version_id}_"
                f"{created_at.astimezone(MOSCOW):%Y-%m-%d_%H-%M-%S}.json"
            )
            file_download.file = BytesIO(payload.encode("utf-8"))
            file_download.filename = filename
            file_download._transfer()
        except Exception as error:
            show_errors([error], "Не удалось скачать версию")

    def on_upload_file_change(event):
        upload_button.disabled = not bool(event.new)

    def on_upload(_):
        try:
            version_id, errors = import_settings_version(
                user_id, upload_input.value, upload_input.filename
            )
        except Exception as error:
            show_errors([error], "Не удалось загрузить версию из JSON")
            return
        if errors:
            show_errors(errors, "Версия из файла несовместима или повреждена")
            return
        try:
            refresh_available_days(datetime.now(MOSCOW).date())
            refresh_versions(version_id)
        except Exception as error:
            status.objects = [
                pn.pane.Alert(f"Версия №{version_id} загружена.", alert_type="success"),
                pn.pane.Alert(f"Список не обновился: {error}", alert_type="warning"),
            ]
            return
        status.objects = [pn.pane.Alert(
            f"Версия №{version_id} загружена из JSON и выбрана в списке. "
            "Для применения нажмите «Восстановить».",
            alert_type="success",
        )]

    def on_create(_):
        try:
            version_id = create_settings_version(user_id, description.value)
        except Exception as error:
            show_errors([error], "Не удалось сохранить версию")
            return
        try:
            refresh_available_days(datetime.now(MOSCOW).date())
            refresh_versions(version_id)
        except Exception as error:
            status.objects = [
                pn.pane.Alert(f"Версия №{version_id} сохранена.", alert_type="success"),
                pn.pane.Alert(f"Список не обновился: {error}", alert_type="warning"),
            ]
            return
        description.value = ""
        status.objects = [pn.pane.Alert(
            f"Версия №{version_id} сохранена.", alert_type="success",
        )]

    def on_restore(_):
        version_id = state["selected_version"]
        if version_id is None:
            return
        try:
            errors = restore_settings_version(version_id, user_id)
        except Exception as error:
            show_errors([error], "Восстановление отменено, изменения не применены")
            return
        if errors:
            show_errors(errors)
            restore_button.disabled = True
            return
        refresh_error = None
        try:
            refresh_available_days(datetime.now(MOSCOW).date())
            refresh_versions()
        except Exception as error:
            refresh_error = error
        status.objects = [pn.pane.Alert(
            f"Настройки из версии №{version_id} восстановлены. "
            "Предыдущее состояние сохранено новой версией.",
            alert_type="success",
        )]
        if refresh_error is not None:
            status.objects = [*status.objects, pn.pane.Alert(
                f"Список не обновился: {refresh_error}", alert_type="warning",
            )]
        notify_user(f"Настройки из версии №{version_id} восстановлены.", "success")
        if callable(on_access_change):
            on_access_change()

    day_picker.param.watch(on_day_change, "value")
    upload_input.param.watch(on_upload_file_change, "value")
    versions_table.param.watch(on_version_change, "selection")
    versions_table.on_click(on_download, column="download")
    create_button.on_click(on_create)
    upload_button.on_click(on_upload)
    restore_button.on_click(on_restore)
    refresh_versions()

    return pmui.Column(
        pn.pane.Markdown("## Версионирование настроек"),
        pn.pane.Markdown(
            "Сохраняются меню, права групп и настройки таблиц и отчётов PostgreSQL: "
            "колонки, фильтры, оформление и формулы. Учётные записи, членство "
            "пользователей в группах и рабочие данные в эти версии не входят. "
            "Кнопка «Сохранить текущую версию» создаёт один общий снимок "
            "настроек, меню и формул JavaScript. "
            "Файл JSON с таким снимком можно загрузить как новую версию; "
            "рабочие настройки изменятся после её восстановления. "
            "Новая версия создаётся автоматически после изменения настроек "
            "таблицы или отчёта, а также после создания, изменения или удаления "
            "страницы либо папки меню."
        ),
        pn.Row(description, create_button, sizing_mode="stretch_width"),
        pn.Row(upload_input, upload_button, sizing_mode="stretch_width"),
        day_picker,
        versions_info,
        versions_table,
        file_download,
        restore_button,
        status,
        sizing_mode="stretch_width",
    )


def main(context=None):
    return create_page(context)
