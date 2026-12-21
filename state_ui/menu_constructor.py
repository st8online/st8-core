# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Конструктор основного меню для администраторов."""

import html
import re

import panel as pn
import panel_material_ui as pmui

from app_common import (
    build_menu_tree,
    notify_user,
    optional_page_file,
    resolve_python_page_path,
    normalize_name,
    )

from app_db import (
    PAGE_SOURCE_CHARTS,
    PAGE_SOURCE_CUSTOM,
    PAGE_SOURCE_TABLE_EDIT_FORM_TEMPLATE,
    PAGE_SOURCE_TABLE_EDIT_TEMPLATE,
    PAGE_SOURCE_REPORT_TEMPLATE,
    PAGE_SOURCE_TABLE_TEMPLATE,
    TABLE_EDIT_FORM_TEMPLATE_FILE,
    TABLE_EDIT_TEMPLATE_FILE,
    REPORT_TEMPLATE_FILE,
    TABLE_READING_TEMPLATE_FILE,
    delete_folder,
    delete_page,
    get_menu_item,
    list_folders,
    list_menu_items,
    list_page_lookup_links,
    save_folder,
    save_page,
    )
from reports.registry import REPORT_CALCULATORS

PAGE_SOURCE_OPTIONS = {
    "Шаблон чтения таблицы": PAGE_SOURCE_TABLE_TEMPLATE,
    "Шаблон редактирования таблицы": PAGE_SOURCE_TABLE_EDIT_TEMPLATE,
    "Шаблон редактирования таблицы через форму": PAGE_SOURCE_TABLE_EDIT_FORM_TEMPLATE,
    "Шаблон отчёта": PAGE_SOURCE_REPORT_TEMPLATE,
    "Шаблон графика": PAGE_SOURCE_CHARTS,
    "Свой": PAGE_SOURCE_CUSTOM,
}
TABLE_PAGE_SOURCES = {
    PAGE_SOURCE_TABLE_TEMPLATE,
    PAGE_SOURCE_TABLE_EDIT_TEMPLATE,
    PAGE_SOURCE_TABLE_EDIT_FORM_TEMPLATE,
}


def _markdown_value(value):
    escaped = html.escape(str(value), quote=False).replace("\n", " ").replace("\r", " ")
    return re.sub(r"([\\`*_{}\[\]()#+\-.!|>])", r"\\\1", escaped)


def _linked_page_names(page, menu_items, links):
    """Находит страницы, связанные с выбранной через таблицы справочников."""
    if page.get("page_source") not in TABLE_PAGE_SOURCES:
        return []
    pages = [
        item for item in menu_items
        if item.get("type") == "page"
        and item.get("page_source") in TABLE_PAGE_SOURCES
    ]
    by_collection = {}
    by_settings_key = {}
    for item in pages:
        collection = item.get("collection_name")
        if collection:
            by_collection.setdefault(collection, []).append(item)
            by_settings_key[f"{item.get('name')}:{collection}"] = item

    collection = page.get("collection_name")
    settings_key = f"{page.get('name')}:{collection}"
    related = {}
    for link in links:
        if link["settings_key"] == settings_key:
            for target in by_collection.get(link["target_collection"], []):
                related[target["id"]] = target
        if link["target_collection"] == collection:
            source = by_settings_key.get(link["settings_key"])
            if source is not None:
                related[source["id"]] = source
    related.pop(page.get("id"), None)
    return [
        item.get("label") or item.get("name") or item["id"]
        for item in sorted(
            related.values(),
            key=lambda item: ((item.get("label") or "").casefold(), item.get("name") or ""),
        )
    ]


def _info_markdown(item, menu_items, linked_names=()):
    """Формирует описание страницы или папки для информационного окна."""
    is_page = item.get("type") == "page"
    title = "странице" if is_page else "папке"
    lines = [f"### Информация о {title}", ""]

    def add(label, value):
        if value is not None and value != "":
            lines.append(f"- **{label}:** {_markdown_value(value)}")

    add("Наименование", item.get("label"))
    add("name", item.get("name"))
    add("ID", item.get("id"))
    if is_page:
        source = item.get("page_source")
        source_label = next(
            (label for label, code in PAGE_SOURCE_OPTIONS.items() if code == source),
            source,
        )
        add("Тип страницы", source_label)
        add("Таблица / коллекция", item.get("collection_name"))
        add("Python-файл", item.get("python_file"))
        add("Код отчёта", item.get("report_code"))
        folders = {entry["id"]: entry for entry in menu_items if entry.get("type") == "folder"}
        folder_names = [
            folders[folder_id].get("label") or folder_id
            for folder_id in item.get("folder_ids") or []
            if folder_id in folders
        ]
        add("Папки меню", ", ".join(folder_names) if folder_names else "Корень меню")
    else:
        add("Тип", "Папка")
        parent_id = item.get("parent_id")
        parent = next(
            (entry for entry in menu_items
             if entry.get("type") == "folder" and entry.get("id") == parent_id),
            None,
        )
        add("Родительская папка", parent.get("label") if parent else "Корень меню")
    add("Иконка", item.get("icon"))
    add("Порядок сортировки", item.get("sort_order"))
    add("Создана", item.get("created_at"))
    add("Обновлена", item.get("updated_at"))
    if is_page:
        lines.extend(["", "#### Связанные страницы", ""])
        lines.extend(f"- {_markdown_value(name)}" for name in linked_names)
        if not linked_names:
            lines.append("Связей нет.")
    return "\n".join(lines)


def _folder_labels(folders):
    by_id = {folder["id"]: folder for folder in folders}

    def label_for(folder):
        labels = [folder.get("label", "Без названия")]
        parent_id = folder.get("parent_id")
        visited = {folder["id"]}
        while parent_id and parent_id in by_id and parent_id not in visited:
            visited.add(parent_id)
            parent = by_id[parent_id]
            labels.append(parent.get("label", "Без названия"))
            parent_id = parent.get("parent_id")
        return " / ".join(reversed(labels))

    return {label_for(folder): folder["id"] for folder in folders}


def create_menu_constructor(on_open_page, on_change=None, *, user_id=None):
    """Возвращает UI конструктора и функцию его принудительного обновления."""
    state = {"mode": None, "entity": None, "item_id": None}

    tree = pmui.Tree(sizing_mode="stretch_width")

    add_folder_button = pmui.Button(
        label="Папка",
        icon="create_new_folder",
        size="small",
        variant="text",
        sizing_mode="fixed",
    )
    add_page_button = pmui.Button(
        label="Страница",
        icon="note_add",
        size="small",
        variant="text",
        sizing_mode="fixed",
    )

    name_input = pmui.TextInput(
        label="Наименование", variant="standard", sizing_mode="stretch_width"
    )
    page_name_input = pmui.TextInput(
        label="name", variant="standard", sizing_mode="stretch_width"
    )
    icon_input = pmui.TextInput(
        label="Иконка Material Icons", variant="standard", sizing_mode="stretch_width"
    )
    sort_input = pmui.IntInput(
        label="Порядок сортировки",
        value=10,
        step=10,
        variant="standard",
        sizing_mode="stretch_width",
    )
    parent_input = pmui.Select(
        label="Родительская папка",
        options={"Корень меню": ""},
        value="",
        variant="standard",
        sizing_mode="stretch_width",
    )
    file_input = pmui.TextInput(
        label="Python-файл",
        placeholder="example_page.py",
        variant="standard",
        sizing_mode="stretch_width",
    )
    page_source_input = pmui.Select(
        label="Тип страницы",
        options=PAGE_SOURCE_OPTIONS,
        value=PAGE_SOURCE_TABLE_TEMPLATE,
        variant="standard",
        sizing_mode="stretch_width",
    )
    collection_input = pmui.TextInput(
        label="Таблица PostgreSQL",
        placeholder="spr_store_iiko",
        variant="standard",
        sizing_mode="stretch_width",
    )
    report_code_input = pmui.Select(
        label="Расчёт отчёта",
        options={item["label"]: code for code, item in REPORT_CALCULATORS.items()},
        value=next(iter(REPORT_CALCULATORS), None),
        variant="standard",
        sizing_mode="stretch_width",
    )
    folders_input = pmui.MultiChoice(
        label="Папки меню",
        options={},
        value=[],
        variant="standard",
        sizing_mode="stretch_width",
    )
    save_button = pmui.Button(label="Сохранить", icon="save", color="primary")
    cancel_button = pmui.Button(label="Отмена", variant="text")
    info_close_button = pmui.Button(label="Закрыть", variant="text")
    delete_table_input = pmui.Checkbox(
        label="Удалить также таблицу PostgreSQL и все её данные",
        value=False,
    )
    dialog = pmui.Dialog(
        sx={
            "& .MuiDialog-paper": {
                "width": 620,
                "maxWidth": 620,
                "minHeight": 300,
            }
        }
    )

    def show_status(message, alert_type="success"):
        notify_user(message, alert_type)

    def show_dialog_error(message):
        notify_user(message, "error", duration=8000)

    def update_folder_options(exclude_id=None):
        folders = [
            folder for folder in list_folders() if folder.get("id") != exclude_id
        ]
        labels = _folder_labels(folders)
        parent_input.options = {"Корень меню": "", **labels}
        folders_input.options = labels

    def edit_form_objects(title, entity):
        common = [
            pn.pane.Markdown(f"### {title}"),
            name_input,
        ]
        if entity == "page":
            common.extend(
                [
                    page_name_input,
                    page_source_input,
                    collection_input,
                    report_code_input,
                    file_input,
                ]
            )
        common.extend(
            [
                icon_input,
                sort_input,
            ]
        )
        if entity == "folder":
            common.append(parent_input)
        else:
            common.extend(
                [
                    folders_input,
                    pn.pane.Markdown(
                        "Можно выбрать несколько папок. Пустой список размещает "
                        "страницу в корне меню."
                    ),
                ]
            )
        common.append(pmui.Row(save_button, cancel_button))
        dialog.objects = common

    def open_new_folder(_=None):
        state.update({"mode": "new", "entity": "folder", "item_id": None})
        update_folder_options()
        name_input.value = ""
        page_name_input.value = ""
        icon_input.value = "folder"
        sort_input.value = 10
        parent_input.value = ""
        save_button.label = "Сохранить"
        save_button.icon = "save"
        save_button.color = "primary"
        edit_form_objects("Новая папка", "folder")
        dialog.open = True

    def open_new_page(_=None):
        state.update({"mode": "new", "entity": "page", "item_id": None})
        update_folder_options()
        page_name_input.value = ""
        name_input.value = ""
        icon_input.value = "description"
        sort_input.value = 10
        page_source_input.value = PAGE_SOURCE_TABLE_TEMPLATE
        update_page_source_options()
        collection_input.value = ""
        report_code_input.value = next(iter(REPORT_CALCULATORS), None)
        file_input.value = ""
        update_page_source_fields()
        folders_input.value = []
        save_button.label = "Сохранить"
        save_button.icon = "save"
        save_button.color = "primary"
        edit_form_objects("Новая страница", "page")
        dialog.open = True

    def open_edit(item):
        item_id = item.get("item_id") or item.get("id")
        document = get_menu_item(item_id)
        if not document:
            show_status("Элемент меню уже удалён.", "warning")
            refresh()
            return

        entity = document.get("type")
        state.update({"mode": "edit", "entity": entity, "item_id": item_id})
        update_folder_options(exclude_id=item_id if entity == "folder" else None)
        page_name_input.value = str(document.get("name") or "")
        name_input.value = str(document.get("label") or "")
        icon_input.value = str(document.get("icon") or "")
        sort_order = document.get("sort_order")
        sort_input.value = int(sort_order if sort_order is not None else 10)
        if entity == "folder":
            parent_input.value = document.get("parent_id") or ""
        else:
            page_source = document.get("page_source") or PAGE_SOURCE_CUSTOM
            update_page_source_options(page_source)
            page_source_input.value = page_source
            collection_input.value = str(document.get("collection_name") or "")
            report_code_input.value = document.get("report_code") or next(iter(REPORT_CALCULATORS), None)
            file_input.value = str(document.get("python_file") or "")
            update_page_source_fields()
            folders_input.value = [
                folder_id
                for folder_id in document.get("folder_ids", []) or []
                if folder_id in set(folders_input.options.values())
            ]
        save_button.label = "Сохранить"
        save_button.icon = "save"
        save_button.color = "primary"
        edit_form_objects(
            "Редактирование папки" if entity == "folder" else "Редактирование страницы",
            entity,
        )
        dialog.open = True

    def open_delete(item):
        item_id = item.get("item_id") or item.get("id")
        document = get_menu_item(item_id)
        if not document:
            refresh()
            return

        entity = document.get("type")
        state.update({"mode": "delete", "entity": entity, "item_id": item_id})
        state["delete_table_available"] = (
            entity == "page" and document.get("page_source") in TABLE_PAGE_SOURCES
        )
        delete_table_input.value = False
        note = (
            "Страницы из папки не удалятся: они будут перенесены в корень меню. "
            "Вложенные папки также станут корневыми."
            if entity == "folder"
            else "Страница будет удалена из меню и из списков доступа всех групп."
        )
        save_button.label = "Удалить"
        save_button.icon = "delete"
        save_button.color = "error"
        delete_objects = [
            pn.pane.Markdown(f"### Удалить «{document.get('label', '')}»?"),
            pn.pane.Markdown(note),
        ]
        if state["delete_table_available"]:
            delete_objects.append(delete_table_input)
        delete_objects.append(pmui.Row(save_button, cancel_button))
        dialog.objects = delete_objects
        dialog.open = True

    def open_info(item):
        item_id = item.get("item_id") or item.get("id")
        document = get_menu_item(item_id)
        if not document:
            show_status("Элемент меню уже удалён.", "warning")
            refresh()
            return
        try:
            menu_items = list_menu_items()
            linked_names = (
                _linked_page_names(document, menu_items, list_page_lookup_links())
                if document.get("type") == "page"
                and document.get("page_source") in TABLE_PAGE_SOURCES else []
            )
        except Exception as error:
            show_dialog_error(error)
            return
        info = pn.pane.Markdown(
            _info_markdown(document, menu_items, linked_names),
            sizing_mode="stretch_width",
        )
        dialog.objects = [
            pn.Column(info, scroll="y-auto", max_height=600, sizing_mode="stretch_width"),
            pmui.Row(info_close_button),
        ]
        dialog.open = True

    def save_dialog(_):
        try:
            if state["mode"] == "delete":
                if state["entity"] == "folder":
                    delete_folder(state["item_id"], actor_id=user_id)
                    message = "Элемент меню удалён."
                else:
                    delete_table = (
                        state.get("delete_table_available", False)
                        and bool(delete_table_input.value)
                    )
                    delete_page(
                        state["item_id"],
                        actor_id=user_id,
                        delete_table=delete_table,
                    )
                    message = (
                        "Страница и таблица PostgreSQL удалены."
                        if delete_table else "Элемент меню удалён."
                    )
            elif state["entity"] == "folder":
                save_folder(
                    state["item_id"],
                    name_input.value,
                    icon_input.value,
                    parent_input.value or None,
                    sort_input.value,
                    actor_id=user_id,
                )
                message = "Папка сохранена."
            elif state["entity"] == "page":
                if not str(page_name_input.value or "").strip():
                    page_name_input.value = normalize_name(name_input.value or "")
                page_source = page_source_input.value
                template_files = {
                    PAGE_SOURCE_TABLE_TEMPLATE: TABLE_READING_TEMPLATE_FILE,
                    PAGE_SOURCE_TABLE_EDIT_TEMPLATE: TABLE_EDIT_TEMPLATE_FILE,
                    PAGE_SOURCE_TABLE_EDIT_FORM_TEMPLATE: TABLE_EDIT_FORM_TEMPLATE_FILE,
                    PAGE_SOURCE_REPORT_TEMPLATE: REPORT_TEMPLATE_FILE,
                }
                # Проверяем путь до записи в БД, чтобы ошибка была видна сразу.
                if page_source == PAGE_SOURCE_CHARTS:
                    python_file = optional_page_file(PAGE_SOURCE_CHARTS)
                    if python_file is None:
                        raise ValueError("Файл шаблона графика недоступен.")
                else:
                    python_file = template_files.get(page_source, file_input.value)
                    resolve_python_page_path(python_file)
                save_page(
                    state["item_id"],
                    name_input.value,
                    page_name_input.value,
                    python_file,
                    icon_input.value,
                    folders_input.value,
                    sort_input.value,
                    page_source=page_source,
                    collection_name=collection_input.value,
                    report_code=report_code_input.value,
                    actor_id=user_id,
                )
                message = "Страница сохранена."
            else:
                return
        except Exception as error:
            show_dialog_error(error)
            return

        dialog.open = False
        show_status(message, "success")
        refresh()
        if callable(on_change):
            on_change()

    def close_dialog(_):
        dialog.open = False

    def tree_selected(event):
        selected = event.new or []
        if selected and selected[0].get("type") == "page":
            on_open_page(selected[0].get("page_name"))

    def update_page_name_from_label(event):
        if state.get("entity") == "page" and not str(
            page_name_input.value or ""
        ).strip():
            page_name_input.value = normalize_name(event.new or "")

    def update_page_source_options(current_source=None):
        charts_available = (
            current_source == PAGE_SOURCE_CHARTS or optional_page_file(PAGE_SOURCE_CHARTS)
        )
        page_source_input.options = {
            label: source for label, source in PAGE_SOURCE_OPTIONS.items()
            if source != PAGE_SOURCE_CHARTS or charts_available
        }

    def update_page_source_fields(event=None):
        """Показывает только параметры выбранного источника страницы."""
        use_template = page_source_input.value in {
            PAGE_SOURCE_TABLE_TEMPLATE,
            PAGE_SOURCE_TABLE_EDIT_TEMPLATE,
            PAGE_SOURCE_TABLE_EDIT_FORM_TEMPLATE,
            PAGE_SOURCE_REPORT_TEMPLATE,
        }
        collection_input.visible = use_template
        collection_input.label = (
            "Таблица отчёта PostgreSQL (без report_)" if page_source_input.value == PAGE_SOURCE_REPORT_TEMPLATE
            else "Таблица PostgreSQL (без work_)"
        )
        report_code_input.visible = page_source_input.value == PAGE_SOURCE_REPORT_TEMPLATE
        file_input.visible = page_source_input.value == PAGE_SOURCE_CUSTOM

    def refresh():
        tree.items = build_menu_tree(
            list_menu_items(),
            include_empty_folders=True,
            include_actions=True,
        )

    add_folder_button.on_click(open_new_folder)
    add_page_button.on_click(open_new_page)
    save_button.on_click(save_dialog)
    cancel_button.on_click(close_dialog)
    info_close_button.on_click(close_dialog)
    name_input.param.watch(update_page_name_from_label, "value")
    page_source_input.param.watch(update_page_source_fields, "value")
    tree.param.watch(tree_selected, "value")
    tree.on_action("Информация", open_info)
    tree.on_action("Редактировать", open_edit)
    tree.on_action("Удалить", open_delete)
    refresh()

    view = pn.Column(
        pmui.Row(add_folder_button, add_page_button),
        tree,
        dialog,
        sizing_mode="stretch_width",
    )
    return {"view": view, "tree": tree, "refresh": refresh}
