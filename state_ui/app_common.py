# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Общие функции интерфейса и загрузки внешних Panel-страниц."""

import hashlib
import math
from collections import Counter
from copy import deepcopy
from uuid import uuid4

import inspect
import json
import os
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

import pandas as pd
import panel as pn
import panel_material_ui as pmui
import param
from pymongo import UpdateOne
from pymongo.errors import PyMongoError
from psycopg import Error as PostgresError
from psycopg_pool import PoolClosed, PoolTimeout
from bson.decimal128 import Decimal128
from panel.custom import JSComponent

from settings.config import OPTIONAL_MODULES
from settings_theme_page import FILTER_INPUT_STYLESHEET, TABLE_STYLESHEET, bind_table
from optional_modules import load_module_file, load_optional_module, optional_module_file, resolve_module_path


PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_DATE_FORMAT = "%d-%m-%Y"
DEFAULT_CALENDAR_VIEWS = ["year", "month", "day"]
CALENDAR_VIEW_OPTIONS = ["year", "month", "day"]
DEFAULT_UNFILTERED_ROW_LIMIT = 400
RIGHT_DRAWER_WIDTH = 450
TABLE_INDEX_TITLE = "№"
TABLE_INDEX_WIDTH = 80
TABLE_INDEX_FORMATTER = {
    "type": "money",
    "thousand": " ",
    "decimal": ",",
    "precision": 0,
}
TABULATOR_ROW_HEIGHT = 36
COMPACT_TABULATOR_STYLESHEET = f"""
    :host .tabulator-row {{
        height: {TABULATOR_ROW_HEIGHT}px !important;
        min-height: {TABULATOR_ROW_HEIGHT}px !important;
        max-height: {TABULATOR_ROW_HEIGHT}px !important;
    }}
    :host .pnx-tabulator.tabulator .tabulator-tableholder .tabulator-table
    .tabulator-row.tabulator-row-even:not(.tabulator-selected):not(:hover) {{
        background-color: #f8f8f8;
    }}
    :host .tabulator-row .tabulator-cell {{
        box-sizing: border-box;
        height: {TABULATOR_ROW_HEIGHT}px !important;
        min-height: {TABULATOR_ROW_HEIGHT}px !important;
        max-height: {TABULATOR_ROW_HEIGHT}px !important;
        overflow: hidden;
        white-space: nowrap;
        text-overflow: ellipsis;
    }}
    :host .tabulator-row .tabulator-cell > span {{
        display: inline-block;
        max-width: 100%;
        overflow: hidden;
        white-space: nowrap !important;
        text-overflow: ellipsis;
        vertical-align: top;
    }}
"""


def notify_user(message, level="info", duration=5000):
    """Показывает стандартное всплывающее уведомление Panel."""
    notification_area = pn.state.notifications
    if notification_area is None:
        return None
    normalized_level = {
        "danger": "error",
        "error": "error",
        "warning": "warning",
        "success": "success",
        "info": "info",
    }.get(level, "info")
    notifier = getattr(notification_area, normalized_level)
    return notifier(str(message), duration=duration)


def _item_sort_key(item):
    return (int(item.get("sort_order", 0)), str(item.get("label", "")).lower())


def find_tree_page_path(items, page_name):
    """Возвращает путь первого узла страницы с указанным name.

    Путь совместим с параметрами ``active`` и ``expanded`` виджета
    ``pmui.Tree``: например, ``(0, 1)`` — второй дочерний элемент первого
    корневого узла. Если страница размещена в нескольких папках, выбирается
    первое отображение в порядке дерева.
    """
    page_name = str(page_name or "").strip()
    if not page_name:
        return None

    def find(nodes, parent_path=()):
        for index, node in enumerate(nodes or []):
            if not isinstance(node, dict):
                continue
            path = parent_path + (index,)
            if node.get("type") == "page" and node.get("page_name") == page_name:
                return path
            child_path = find(node.get("items"), path)
            if child_path is not None:
                return child_path
        return None

    return find(items)


def build_menu_tree(
    menu_items,
    allowed_page_ids=None,
    include_empty_folders=False,
    include_actions=False,
):
    """Строит дерево pmui.Tree из канонических записей MongoDB.

    Страница создаётся в каждой выбранной папке, но во всех копиях хранится
    один ``item_id``. Именно он используется для открытия и разграничения прав.
    """
    folders = {
        item["id"]: dict(item)
        for item in menu_items
        if item.get("type") == "folder" and item.get("id")
    }
    pages = [
        dict(item)
        for item in menu_items
        if item.get("type") == "page" and item.get("id")
    ]
    if allowed_page_ids is not None:
        allowed = {str(page_id) for page_id in allowed_page_ids}
        pages = [page for page in pages if page["id"] in allowed]

    folder_children = {None: []}
    for folder_id in folders:
        folder_children.setdefault(folder_id, [])
    for folder in folders.values():
        parent_id = folder.get("parent_id")
        if parent_id not in folders or parent_id == folder["id"]:
            parent_id = None
        folder_children.setdefault(parent_id, []).append(folder)

    pages_by_folder = {None: []}
    for folder_id in folders:
        pages_by_folder.setdefault(folder_id, [])
    for page in pages:
        valid_folder_ids = [
            folder_id
            for folder_id in page.get("folder_ids", []) or []
            if folder_id in folders
        ]
        if not valid_folder_ids:
            pages_by_folder[None].append(page)
        else:
            for folder_id in valid_folder_ids:
                pages_by_folder[folder_id].append(page)

    actions = [
        {"label": "Информация", "icon": "info"},
        {"label": "Редактировать", "icon": "edit"},
        {"label": "Удалить", "icon": "delete"},
    ]

    def page_node(page, folder_id):
        location = folder_id or "root"
        node = {
            "id": f"page:{page['id']}:{location}",
            "item_id": page["id"],
            "page_name": page.get("name", ""),
            "type": "page",
            "label": page.get("label", "Без названия"),
            "icon": page.get("icon") or "description",
            "python_file": page.get("python_file", ""),
            "selectable": True,
        }
        if include_actions:
            node["actions"] = actions
        return node

    visited = set()

    def folder_node(folder, trail):
        folder_id = folder["id"]
        if folder_id in trail:
            return None

        children = []
        for child in sorted(folder_children.get(folder_id, []), key=_item_sort_key):
            child_node = folder_node(child, trail | {folder_id})
            if child_node is not None:
                children.append(child_node)
        for page in sorted(pages_by_folder.get(folder_id, []), key=_item_sort_key):
            children.append(page_node(page, folder_id))

        if not include_empty_folders and not children:
            return None

        visited.add(folder_id)
        node = {
            "id": f"folder:{folder_id}",
            "item_id": folder_id,
            "type": "folder",
            "label": folder.get("label", "Без названия"),
            "icon": folder.get("icon") or "folder",
            "selectable": False,
            "items": children,
        }
        if include_actions:
            node["actions"] = actions
        return node

    roots = []
    for folder in sorted(folder_children.get(None, []), key=_item_sort_key):
        node = folder_node(folder, set())
        if node is not None:
            roots.append(node)

    # Старые или вручную изменённые записи с циклом не должны ломать всё меню.
    for folder in sorted(folders.values(), key=_item_sort_key):
        if folder["id"] not in visited:
            node = folder_node(folder, set())
            if node is not None:
                roots.append(node)

    for page in sorted(pages_by_folder.get(None, []), key=_item_sort_key):
        roots.append(page_node(page, None))

    return roots


def resolve_python_page_path(python_file):
    """Разрешает исходники и скомпилированные страницы внутри проекта."""
    return resolve_module_path(python_file)


def optional_page_file(module_name):
    """Возвращает путь к доступному файлу модуля из настроек."""
    return optional_module_file(module_name)


def _call_page_factory(factory, context):
    parameters = list(inspect.signature(factory).parameters.values())
    accepts_argument = any(
        parameter.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.VAR_POSITIONAL,
        )
        for parameter in parameters
    )
    return factory(context) if accepts_argument else factory()


def load_python_page(python_file, context=None, *, allow_empty=False):
    """Загружает Panel-представление из указанного Python-файла.

    Поддерживаются функции ``create_page(context)``, ``main(context)`` или
    ``view(context)``. Для простых файлов можно экспортировать готовый объект
    ``page`` или ``app``.
    """
    file_path = resolve_python_page_path(python_file)
    optional_name = next((
        name for name, configured_path in OPTIONAL_MODULES.items()
        if configured_path and (PROJECT_ROOT / configured_path).resolve() == file_path
    ), None)
    module = (load_optional_module(optional_name) if optional_name else load_module_file(file_path))

    for factory_name in ("create_page", "main", "view"):
        factory = getattr(module, factory_name, None)
        if callable(factory):
            view = pn.panel(_call_page_factory(factory, context or {}))
            # Подключаем также таблицы, которые страницы создают в обход create_table.
            if (context or {}).get("theme") is not None:
                for table in view.select(pn.widgets.Tabulator):
                    bind_table(table)
            return view

    for object_name in ("page", "app"):
        page_object = getattr(module, object_name, None)
        if page_object is not None:
            return pn.panel(page_object)

    if allow_empty and all(name.startswith("__") for name in vars(module)):
        return pn.Column()

    raise AttributeError(
        "В файле страницы нужна функция create_page(context), main(context), "
        "view(context) или готовый объект page/app."
    )


def normalize_name(name: str) -> str:
    # Словарь для транслитерации русских букв в английские
    translit_map = {
        'а': 'a', 'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd',
        'е': 'e', 'ё': 'e', 'ж': 'zh', 'з': 'z', 'и': 'i',
        'й': 'y', 'к': 'k', 'л': 'l', 'м': 'm', 'н': 'n',
        'о': 'o', 'п': 'p', 'р': 'r', 'с': 's', 'т': 't',
        'у': 'u', 'ф': 'f', 'х': 'h', 'ц': 'ts', 'ч': 'ch',
        'ш': 'sh', 'щ': 'sch', 'ъ': '', 'ы': 'y', 'ь': '',
        'э': 'e', 'ю': 'yu', 'я': 'ya'
    }

    # 1. Убираем все символы, кроме букв, цифр и пробелов
    name = re.sub(r'[^a-zA-Zа-яА-ЯёЁ0-9\s]', '', name)

    # 2. Убираем пробелы в начале и конце
    name = name.strip()

    # 3. Пробелы между словами заменяем на _
    name = re.sub(r'\s+', '_', name)

    # 4. Приводим к нижнему регистру
    name = name.lower()

    # 5–7. Заменяем все русские буквы на английские
    name = ''.join(translit_map.get(ch, ch) for ch in name)

    return name


def bind_column_key_autofill(title_input, key_input):
    """Заполняет ключ по заголовку, пока пользователь не изменил ключ вручную."""
    def update_key(event):
        current_key = str(key_input.value or "")
        previous_key = normalize_name(event.old or "")
        if not current_key.strip() or current_key == previous_key:
            key_input.value = normalize_name(event.new or "")

    title_input.param.watch(update_key, "value")


class TomSelectWidget(JSComponent):
    data = param.Dict(
        default={},
        doc="{'Group': [{'id': ..., 'name': ...}, ...], ...}",
    )
    value = param.Parameter(
        default=None,
        doc="selected id или список id",
    )
    multiple = param.Boolean(default=False)
    label = param.String(default="")
    placeholder = param.String(default="Выберите значение")
    max_items = param.Integer(default=None, allow_None=True)
    disabled = param.Boolean(default=False)
    popup_on_top = param.Boolean(default=False)
    variant = param.Selector(
        default="standard",
        objects=["standard", "outlined", "filled"],
    )

    _importmap = {
        "imports": {
            "tom-select": "/assets/vendor/tom-select/tom-select.bundle.js"
        }
    }

    _stylesheets = [
        """
        @import url('/assets/vendor/tom-select/tom-select.css');
        :host {
            display: block;
            width: 100%;
            --ts-text-color: #1f2937;
            --ts-muted-color: #6b7280;
            --ts-line-color: #bdbdbd;
            --ts-line-hover: #7a7a7a;
            --ts-line-focus: var(--design-primary-color, #1976d2);
            --ts-bg-filled: rgba(0,0,0,0.04);
        }
        .tom-select-root {
            width: 100%;
            position: relative;
            padding-top: 12px;
        }
        .tom-select-label {
            position: absolute;
            top: 20px;
            left: 0;
            z-index: 1;
            max-width: 100%;
            overflow: hidden;
            font-size: 16px;
            line-height: 20px;
            text-overflow: ellipsis;
            white-space: nowrap;
            color: var(--ts-muted-color);
            pointer-events: none;
            transform-origin: left top;
            transition:
                top 150ms ease,
                left 150ms ease,
                font-size 150ms ease,
                line-height 150ms ease,
                color 150ms ease;
        }
        .tom-select-root.has-value .tom-select-label,
        .tom-select-root.is-focused .tom-select-label,
        .tom-select-root.has-explicit-label .tom-select-label {
            top: 0;
            font-size: 12px;
            line-height: 16px;
        }
        .tom-select-root.is-focused .tom-select-label {
            color: var(--ts-line-focus);
        }
        .tom-select-root:not(.has-field-label) .tom-select-label {
            display: none;
        }
        .ts-wrapper {
            width: 100%;
            font-family: inherit;
            color: var(--ts-text-color);
        }
        .ts-wrapper .ts-control {
            min-height: 36px;
            padding: 6px 0 6px 0;
            border-radius: 0;
            border: none;
            background: transparent;
            box-shadow: none;
        }
        .ts-wrapper .ts-control input {
            font-family: inherit;
            font-size: 16px;
        }
        .ts-wrapper .item,
        .ts-dropdown .option {
            font-size: 16px;
        }

        /* ---------------- standard ---------------- */
        .tom-select-root.variant-standard .ts-wrapper .ts-control {
            border-bottom: 1px solid var(--ts-line-color);
        }
        .tom-select-root.variant-standard .ts-wrapper:hover .ts-control {
            border-bottom-color: var(--ts-line-hover);
        }
        .tom-select-root.variant-standard .ts-wrapper.focus .ts-control,
        .tom-select-root.variant-standard .ts-wrapper.dropdown-active .ts-control {
            border-bottom: 2px solid var(--ts-line-focus);
            padding-bottom: 5px;
        }

        /* ---------------- outlined ---------------- */
        .tom-select-root.variant-outlined .ts-wrapper .ts-control {
            border: 1px solid var(--ts-line-color);
            border-radius: 4px;
            padding: 6px 10px;
            background: white;
        }
        .tom-select-root.variant-outlined .ts-wrapper:hover .ts-control {
            border-color: var(--ts-line-hover);
        }
        .tom-select-root.variant-outlined .ts-wrapper.focus .ts-control,
        .tom-select-root.variant-outlined .ts-wrapper.dropdown-active .ts-control {
            border: 2px solid var(--ts-line-focus);
            padding: 5px 9px;
        }
        .tom-select-root.variant-outlined .tom-select-label {
            left: 11px;
        }
        .tom-select-root.variant-outlined.has-value .tom-select-label,
        .tom-select-root.variant-outlined.is-focused .tom-select-label,
        .tom-select-root.variant-outlined.has-explicit-label .tom-select-label {
            left: 8px;
            padding: 0 4px;
            background: white;
        }

        /* ---------------- filled ---------------- */
        .tom-select-root.variant-filled .ts-wrapper .ts-control {
            border-bottom: 1px solid var(--ts-line-color);
            border-top-left-radius: 4px;
            border-top-right-radius: 4px;
            background: var(--ts-bg-filled);
            padding: 10px 12px 6px 12px;
        }
        .tom-select-root.variant-filled .ts-wrapper:hover .ts-control {
            background: rgba(0,0,0,0.06);
            border-bottom-color: var(--ts-line-hover);
        }
        .tom-select-root.variant-filled .ts-wrapper.focus .ts-control,
        .tom-select-root.variant-filled .ts-wrapper.dropdown-active .ts-control {
            border-bottom: 2px solid var(--ts-line-focus);
            padding-bottom: 5px;
        }
        .tom-select-root.variant-filled .tom-select-label {
            left: 12px;
        }
        .tom-select-root.variant-filled.has-value .tom-select-label,
        .tom-select-root.variant-filled.is-focused .tom-select-label,
        .tom-select-root.variant-filled.has-explicit-label .tom-select-label {
            left: 12px;
        }

        /* -------- группы -------- */
        .ts-dropdown {
            border-radius: 8px;
            overflow: hidden;
        }
        .ts-dropdown .optgroup-header {
            font-weight: 700;
            font-size: 13px;
            padding: 8px 12px 6px 12px;
            margin-top: 4px;
            background: #f3f4f6;
            border-bottom: 1px solid #d1d5db;
        }
        .ts-dropdown .optgroup .option {
            padding-left: 24px;
        }
        .ts-dropdown .optgroup + .optgroup {
            margin-top: 6px;
        }
        """
    ]

    _esm = """
    import TomSelect from "tom-select";
    function ensureGlobalTomSelectStyles() {
        const head = document.head;
        if (!head.querySelector("link[data-molniya-tom-select]")) {
            const link = document.createElement("link");
            link.rel = "stylesheet";
            link.href = "/assets/vendor/tom-select/tom-select.css";
            link.dataset.molniyaTomSelect = "true";
            head.appendChild(link);
        }
        if (!head.querySelector("style[data-molniya-tom-select-popup]")) {
            const style = document.createElement("style");
            style.dataset.molniyaTomSelectPopup = "true";
            style.textContent = `
                body > .ts-dropdown {
                    z-index: 15000 !important;
                    background: #fff;
                    border-radius: 8px;
                    overflow: hidden;
                    box-shadow: 0 6px 18px rgba(0, 0, 0, 0.2);
                }
                body > .ts-dropdown[popover] {
                    position: fixed !important;
                    right: auto !important;
                    bottom: auto !important;
                    margin: 0 !important;
                }
                body > .ts-dropdown .optgroup-header {
                    font-weight: 700;
                    font-size: 13px;
                    padding: 8px 12px 6px 12px;
                    margin-top: 4px;
                    background: #f3f4f6;
                    border-bottom: 1px solid #d1d5db;
                }
                body > .ts-dropdown .optgroup .option {
                    padding-left: 24px;
                }
                body > .ts-dropdown .option.active,
                body > .ts-dropdown .option.selected {
                    background: var(--ts-line-focus, #1976d2);
                    color: var(--ts-option-text, #fff);
                }
            `;
            head.appendChild(style);
        }
    }

    function normalizeValue(value, multiple) {
        if (multiple) {
            if (Array.isArray(value)) {
                return value.map(v => String(v));
            }
            if (value === null || value === undefined || value === "") {
                return [];
            }
            return [String(value)];
        }
        if (Array.isArray(value)) {
            return value.length ? String(value[0]) : "";
        }
        return value === null ? "" : String(value);
    }

    function buildIdMap(data) {
        const map = new Map();
        for (const items of Object.values(data)) {
            for (const item of items) {
                map.set(String(item.id), item.id);
            }
        }
        return map;
    }

    export function render({ model }) {
        ensureGlobalTomSelectStyles();
        const root = document.createElement("div");
        root.className = `tom-select-root variant-${model.variant}`;
        const label = document.createElement("div");
        label.className = "tom-select-label";
        root.appendChild(label);
        const select = document.createElement("select");
        root.appendChild(select);
        let control;
        let idMap;

        function fieldLabel() {
            return model.label || model.placeholder;
        }

        function updateLabel() {
            const text = fieldLabel();
            label.textContent = text;
            root.classList.toggle("has-field-label", Boolean(text));
            root.classList.toggle("has-explicit-label", Boolean(model.label));

            if (control) {
                control.control_input.setAttribute("aria-label", text || "Select");
            }
        }

        function updateFloatingState() {
            if (!control) return;
            const raw = control.getValue();
            const hasValue = Array.isArray(raw)
                ? raw.some(value => value !== "")
                : raw !== null && raw !== undefined && raw !== "";
            root.classList.toggle("has-value", hasValue);
        }

        function updateVariant() {
            root.classList.remove(
                "variant-standard",
                "variant-outlined",
                "variant-filled"
            );
            root.classList.add(`variant-${model.variant}`);
        }

        updateLabel();

        function fillOptions() {
            select.innerHTML = "";
            select.multiple = model.multiple;
            if (!model.multiple) {
                const empty = document.createElement("option");
                empty.value = "";
                select.appendChild(empty);
            }

            for (const [groupName, items] of Object.entries(model.data)) {
                const optgroup = document.createElement("optgroup");
                optgroup.label = groupName;
                for (const item of items) {
                    const option = document.createElement("option");
                    option.value = String(item.id);
                    option.textContent = item.name;
                    optgroup.appendChild(option);
                }
                select.appendChild(optgroup);
            }
        }

        function syncPythonToJs() {
            if (!control) return;
            control.setValue(normalizeValue(model.value, model.multiple), true);
            updateFloatingState();
        }

        function syncJsToPython() {
            const raw = control.getValue();
            if (model.multiple) {
                model.value =
                    (Array.isArray(raw) ? raw : [raw])
                    .filter(v => v !== "")
                    .map(v => idMap.get(v));
            }
            else {
                model.value = raw ? idMap.get(raw) : null;
            }
            updateFloatingState();
        }

        function build() {
            if (control) {
                control.destroy();
                control = null;
            }

            fillOptions();
            idMap = buildIdMap(model.data);

            control = new TomSelect(select, {
                create: false,
                dropdownParent: "body",
                maxItems: model.multiple ? model.max_items : 1,
                placeholder: model.label ? model.placeholder : "",
                hideSelected: model.multiple,
                closeAfterSelect: !model.multiple,
                lockOptgroupOrder: true,
                sortField: [
                    {field:'$order'},
                    {field:'$score'}
                ],
                render: {
                    optgroup_header: function(data, escape) {
                        return `<div class="optgroup-header">${escape(data.label)}</div>`;
                    }
                }
            });

            // Список вынесен в body, поэтому переносим цвета поля при открытии.
            control.on("dropdown_open", () => {
                const styles = getComputedStyle(root);
                control.dropdown.style.setProperty("--ts-line-focus",
                    styles.getPropertyValue("--ts-line-focus"));
                control.dropdown.style.setProperty("--ts-option-text",
                    styles.getPropertyValue("--design-primary-text-color"));
            });

            if (model.popup_on_top) {
                const dropdown = control.dropdown;
                dropdown.setAttribute("popover", "manual");
                control.positionDropdown = () => {
                    const rect = control.control.getBoundingClientRect();
                    const height = dropdown.getBoundingClientRect().height;
                    const spaceBelow = window.innerHeight - rect.bottom - 8;
                    const spaceAbove = rect.top - 8;
                    const above = height > spaceBelow && spaceAbove > spaceBelow;
                    dropdown.style.width = `${rect.width}px`;
                    dropdown.style.left = `${rect.left}px`;
                    dropdown.style.top = `${above ? Math.max(8, rect.top - height) : rect.bottom}px`;
                };
                control.on("dropdown_open", () => {
                    if (typeof dropdown.showPopover === "function") {
                        dropdown.showPopover();
                        control.positionDropdown();
                    }
                });
                control.on("dropdown_close", () => {
                    if (typeof dropdown.hidePopover === "function" &&
                        dropdown.matches(":popover-open")) {
                        dropdown.hidePopover();
                    }
                });
            }

            if (model.disabled) {
                control.disable();
            } else {
                control.enable();
            }

            control.on("change", syncJsToPython);
            control.on("focus", () => {
                root.classList.add("is-focused");
            });
            control.on("blur", () => {
                root.classList.remove("is-focused");
                updateFloatingState();
            });

            updateLabel();
            syncPythonToJs();
        }

        build();
        model.on("data", build);
        model.on("multiple", build);
        model.on("max_items", build);
        model.on("placeholder", build);
        model.on("variant", updateVariant);
        model.on("label", build);
        model.on("value", syncPythonToJs);
        model.on("disabled", () => {
            model.disabled
                ? control.disable()
                : control.enable();
        });
        return root;
    }
    """


LOOKUP_LIMIT = int(os.getenv("LOOKUP_LIMIT", "5000"))


# Доступные пользователю типы фильтров: подпись интерфейса -> служебный код.
FILTER_TYPES = {
    "Дата — настраиваемый период": "period",
    "Дата — интервал от и до": "date_range",
    "Сумма — точное значение": "amount",
    "Текст — точное или частичное совпадение": "text",
    "Селект — данные из коллекции": "lookup",
    "Логический — Все / Да / Нет / Пусто": "bool",
}
BOOL_FILTER_OPTIONS = {
    "Значение": [
        {"id": "all", "name": "Все"},
        {"id": "yes", "name": "✅"},
        {"id": "no", "name": "❌"},
        {"id": "empty", "name": "Пусто"},
    ],
}
BOOL_FILTER_VALUES = {"all", "yes", "no", "empty"}
REPORT_BOOL_FILTER_VALUES = {
    "all": "all",
    "yes": True,
    "no": False,
    "empty": None,
}
LOAD_MODE_FILTERED = "filtered"
LOAD_MODE_ALL = "all"
LOAD_MODE_OPTIONS = {
    f"По фильтрам (пустые — до {DEFAULT_UNFILTERED_ROW_LIMIT} строк)": LOAD_MODE_FILTERED,
    "Без фильтров (все строки без ограничений)": LOAD_MODE_ALL,
}
DEFAULT_TABLE_PAGE_SIZE = 50
# Названия месяцев и их номера для виджета выбора периода.
MONTH_OPTIONS = {
    "Январь": 1,
    "Февраль": 2,
    "Март": 3,
    "Апрель": 4,
    "Май": 5,
    "Июнь": 6,
    "Июль": 7,
    "Август": 8,
    "Сентябрь": 9,
    "Октябрь": 10,
    "Ноябрь": 11,
    "Декабрь": 12,
}
# Нулевое значение месяца обозначает явно выбранный режим без ограничения периода.
ALL_PERIODS_VALUE = 0
PERIOD_MONTH_OPTIONS = {"Все периоды": ALL_PERIODS_VALUE, **MONTH_OPTIONS}
# Поддерживаемые типы отображения колонок Tabulator.
JSON_COLUMN_TYPE = "JSON / Данные"
TABLE_COLUMN_TYPES = [
    "строка",
    "_sid",
    "текст",
    "число",
    "дата",
    "список",
    "мультисписок",
    "boolean",
    "link",
    JSON_COLUMN_TYPE,
]
# Соответствие типов агрегации MongoDB типам Python для автоматического определения схемы.
MONGO_SCHEMA_TYPES = {
    "array": list,
    "binData": bytes,
    "bool": bool,
    "date": datetime,
    "decimal": Decimal128,
    "double": float,
    "int": int,
    "long": int,
    "object": dict,
    "objectId": str,
    "string": str,
}
# Регулярное выражение для токенов, поддерживаемых форматтером даты.
SUPPORTED_DATE_TOKENS_RE = re.compile(
    r"%(?:d|m|Y|y|H|M|S|b|B|a|A|F|R|T|%)"
)
# Общие свойства оформления строк и колонок.
FORMATTING_PROPERTIES = {
    "color": {"type": "string", "pattern": "^#[0-9a-fA-F]{6}$", "description": "Цвет текста HEX"},
    "background": {"type": "string", "pattern": "^#[0-9a-fA-F]{6}$", "description": "Цвет заливки HEX"},
    "bold": {"type": "boolean", "description": "Жирное начертание"},
}
ROW_FORMATTING_SCHEMA = {
    "title": "Форматирование строк",
    "description": "Все поля condition проверяются вместе. Более поздние правила перекрывают заданные свойства.",
    "type": "array",
    "items": {
        "type": "object",
        "required": ["condition"],
        "additionalProperties": False,
        "properties": {
            "condition": {
                "type": "object", "minProperties": 1,
                "description": 'Равенство исходным значениям, например {"tip": "0"}',
                "additionalProperties": {"type": ["string", "number", "boolean", "null"]},
            },
            **FORMATTING_PROPERTIES,
        },
    },
}

# JSON Schema редактора конфигурации колонок таблицы.
TABLE_SETTINGS_SCHEMA = {
    "title": "Схема конфигурации колонок таблицы",
    "type": "array",
    "minItems": 1,
    "items": {
        "type": "object",
        "required": ["title", "field"],
        "properties": {
            **FORMATTING_PROPERTIES,
            "title": {
                "type": "string",
                "minLength": 1,
                "description": "Заголовок колонки",
            },
            "field": {
                "type": "string",
                "minLength": 1,
                "description": "Поле MongoDB",
            },
            "width": {
                "type": "integer",
                "minimum": 40,
                "description": "Ширина в пикселях",
            },
            "visible": {
                "type": "boolean",
                "description": "Показывать колонку",
            },
            "editable": {
                "type": "boolean",
                "default": True,
                "description": "Разрешить редактирование значений колонки",
            },
            "filter": {
                "type": "boolean",
                "description": "Быстрый фильтр в заголовке",
            },
            "sort": {
                "type": "string",
                "enum": ["asc", "desc", "нет"],
                "description": "Сортировка по умолчанию",
            },
            "header_align": {
                "type": "string",
                "enum": ["left", "center", "right"],
                "description": "Выравнивание заголовка",
            },
            "text_align": {
                "type": "string",
                "enum": ["left", "center", "right"],
                "description": "Выравнивание ячеек",
            },
            "tab": {
                "oneOf": [
                    {"type": "number", "minimum": 0},
                    {"type": "string", "minLength": 1},
                ],
                "description": (
                    "Отступ слева в пикселях: число или имя столбца, "
                    "из которого берётся значение для каждой строки"
                ),
            },
            "type": {
                "type": "string",
                "enum": TABLE_COLUMN_TYPES,
                "description": "Тип отображения",
            },
            "type_format": {
                "description": (
                    "Для даты — строка формата; для справочника: "
                    "table — коллекция, _sid — поле ID, name — поле наименования"
                ),
                "oneOf": [
                    {
                        "type": "string",
                        "minLength": 1,
                        "default": DEFAULT_DATE_FORMAT,
                        "description": "Формат даты, например %d-%m-%Y",
                    },
                    {
                        "type": "object",
                        "required": ["table", "_sid", "name"],
                        "properties": {
                            "table": {"type": "string"},
                            "_sid": {"type": "string"},
                            "name": {"type": "string"},
                            "filtr": {
                                "type": "object",
                                "description": "Необязательный MongoDB-запрос для отбора записей справочника",
                            },
                        },
                    },
                    {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["table", "_sid", "name"],
                            "properties": {
                                "table": {"type": "string"},
                                "_sid": {"type": "string"},
                                "name": {"type": "string"},
                                "filtr": {
                                    "type": "object",
                                    "description": "Необязательный MongoDB-запрос для отбора записей справочника",
                                },
                            },
                        },
                    },
                ],
            },
            "calendar_views": {
                "type": "array",
                "items": {
                    "type": "string",
                    "enum": CALENDAR_VIEW_OPTIONS,
                },
                "minItems": 1,
                "uniqueItems": True,
                "default": DEFAULT_CALENDAR_VIEWS,
                "description": (
                    "Доступные уровни popup-календаря для типа дата: "
                    "year, month и day"
                ),
            },
        },
    },
}
# JSON Schema редактора конфигурации фильтров.
FILTER_SETTINGS_SCHEMA = {
    "title": "Схема конфигурации фильтров",
    "type": "array",
    "items": {
        "type": "object",
        "required": ["type", "field"],
        "properties": {
            "type": {
                "type": "string",
                "enum": ["period", "date_range", "amount", "text", "lookup", "bool"],
                "description": (
                    "period — календарная дата, date_range — интервал дат, amount — сумма, "
                    "text — поиск по тексту, lookup — справочник, bool — логическое поле"
                ),
            },
            "field": {
                "type": "string",
                "minLength": 1,
                "description": "Поле основной коллекции",
            },
            "title": {
                "type": "string",
                "minLength": 1,
                "description": "Наименование фильтра в интерфейсе",
            },
            "type_format": {
                "type": "string",
                "minLength": 1,
                "default": DEFAULT_DATE_FORMAT,
                "description": "Формат даты period и date_range, например %d-%m-%Y",
            },
            "calendar_views": {
                "type": "array",
                "items": {
                    "type": "string",
                    "enum": CALENDAR_VIEW_OPTIONS,
                },
                "minItems": 1,
                "uniqueItems": True,
                "default": DEFAULT_CALENDAR_VIEWS,
                "description": (
                    "Уровни выбора даты period и date_range: "
                    "year, month и day"
                ),
            },
            "current_date": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Заполнить period текущей датой при открытии страницы"
                ),
            },
            "multiple": {
                "type": "boolean",
                "default": False,
                "description": "Разрешить выбор нескольких значений lookup",
            },
            "unique": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Показывать в lookup только одно значение для каждого ID"
                ),
            },
            "exact": {
                "type": "boolean",
                "default": False,
                "description": "Точное совпадение для текстового фильтра",
            },
            "collection": {
                "description": (
                    "Справочник lookup: table — коллекция, "
                    "_sid — поле ID, name — поле наименования"
                ),
                "oneOf": [
                    {
                        "type": "object",
                        "required": ["table", "_sid", "name"],
                        "properties": {
                            "table": {"type": "string", "minLength": 1},
                            "_sid": {"type": "string", "minLength": 1},
                            "name": {"type": "string", "minLength": 1},
                            "filtr": {
                                "type": "object",
                                "description": "Необязательный MongoDB-запрос для отбора записей справочника",
                            },
                        },
                    },
                    {
                        "type": "array",
                        "minItems": 1,
                        "items": {
                            "type": "object",
                            "required": ["table", "_sid", "name"],
                            "properties": {
                                "table": {"type": "string", "minLength": 1},
                                "_sid": {"type": "string", "minLength": 1},
                                "name": {"type": "string", "minLength": 1},
                                "filtr": {
                                    "type": "object",
                                    "description": "Необязательный MongoDB-запрос для отбора записей справочника",
                                },
                            },
                        },
                    },
                ],
            },
        },
    },
}
# Общая JSON Schema единого документа с колонками и фильтрами.
UI_SETTINGS_SCHEMA = {
    "title": "Общая конфигурация таблицы и фильтров",
    "type": "object",
    "required": ["columns", "filters"],
    "properties": {
        "row_formatting": ROW_FORMATTING_SCHEMA,
        "columns": TABLE_SETTINGS_SCHEMA,
        "filters": FILTER_SETTINGS_SCHEMA,
    },
}


def configure_panel():
    """Подключает расширения Panel и задаёт общие параметры компонентов."""
    pn.extension(
        "tabulator",
        "jsoneditor",
        "codeeditor",
        notifications=True,
        sizing_mode="stretch_width",
    )


def session_is_connected(document):
    """Проверяет, существует ли ещё клиентское соединение текущей сессии."""
    if document is None or document.session_context is None:
        return True
    session = document.session_context.session
    if session is None:
        return True
    return not session.destroyed and session.connection_count > 0


# def install_websocket_close_exception_handler():
#     """Подавляет ожидаемую ошибку Tornado при закрытии WebSocket во время записи."""
#     loop = IOLoop.current().asyncio_loop
#     if getattr(loop, "_collection_ui_ws_handler_installed", False):
#         return
#     previous_handler = loop.get_exception_handler()

#     def handle_asyncio_exception(active_loop, context):
#         """Передаёт неожиданные ошибки прежнему обработчику цикла asyncio."""
#         exception = context.get("exception")
#         future = context.get("future") or context.get("task")
#         coroutine = future.get_coro() if future is not None else None
#         coroutine_name = getattr(coroutine, "__qualname__", "")
#         expected_closed_socket = (
#             isinstance(exception, WebSocketClosedError)
#             and coroutine_name.endswith("write_message.<locals>.wrapper")
#         )
#         if expected_closed_socket:
#             LOGGER.debug("WebSocket closed while Tornado was completing a write")
#             return
#         if previous_handler is not None:
#             previous_handler(active_loop, context)
#         else:
#             active_loop.default_exception_handler(context)

#     loop.set_exception_handler(handle_asyncio_exception)
#     loop._collection_ui_ws_handler_installed = True


def current_period(today=None):
    """Возвращает год и месяц текущей либо переданной даты."""
    current = today or date.today()
    return current.year, current.month


def month_condition(year=None, month=None, today=None):
    """Строит MongoDB-условие для дат внутри выбранного календарного месяца."""
    current_year, current_month = current_period(today)
    selected_year = int(current_year if year is None else year)
    selected_month = int(current_month if month is None else month)
    if selected_month < 1 or selected_month > 12:
        raise ValueError("Месяц должен быть в диапазоне от 1 до 12")
    start = datetime(selected_year, selected_month, 1)
    if selected_month == 12:
        end = datetime(selected_year + 1, 1, 1)
    else:
        end = datetime(selected_year, selected_month + 1, 1)
    return {"$gte": start, "$lt": end}


def nested_value(document, field):
    """Извлекает значение из словаря по пути с точками, например company.id."""
    value = document
    for part in field.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def serializable_cell(value):
    """Преобразует BSON и составные значения в формат, понятный Tabulator."""
    if isinstance(value, (list, tuple)):
        return [serializable_cell(item) for item in value]
    if isinstance(value, dict):
        return {key: serializable_cell(item) for key, item in value.items()}
    if isinstance(value, Decimal128):
        return float(value.to_decimal())
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if value is not None and value.__class__.__module__ == "bson.objectid":
        return str(value)
    return value


def discover_schema(collection):
    """Находит все поля коллекции и определяет встречающиеся типы значений."""
    if callable(getattr(type(collection), "get_schema", None)):
        return collection.get_schema()
    columns = []
    column_types = {}
    for document in collection.find({}, limit=200):
        for field, value in document.items():
            if field not in columns:
                columns.append(field)
            if value is not None:
                column_types.setdefault(field, set()).add(type(value))

    pipeline = [
        {"$project": {"fields": {"$objectToArray": "$$ROOT"}}},
        {"$unwind": "$fields"},
        {
            "$group": {
                "_id": {
                    "field": "$fields.k",
                    "type": {"$type": "$fields.v"},
                }
            }
        },
    ]
    schema_items = sorted(
        collection.aggregate(pipeline),
        key=lambda item: item["_id"]["field"],
    )
    for item in schema_items:
        field = item["_id"]["field"]
        mongo_type = item["_id"]["type"]
        if field not in columns:
            columns.append(field)
        python_type = MONGO_SCHEMA_TYPES.get(mongo_type)
        if python_type is not None:
            column_types.setdefault(field, set()).add(python_type)
    if "_id" not in columns:
        columns.insert(0, "_id")
    return columns, column_types


def ordered_columns(records, schema_columns):
    """Объединяет поля схемы и документов, сохраняя `_id` первой колонкой."""
    columns = list(schema_columns)
    for record in records:
        for field in record:
            if field not in columns:
                columns.append(field)
    if "_id" in columns:
        columns.remove("_id")
    return ["_id", *columns]


def documents_to_dataframe(documents, schema_columns):
    """Преобразует список документов MongoDB в DataFrame со стабильными колонками."""
    records = []
    for document in documents:
        record = {field: serializable_cell(value) for field, value in document.items()}
        record["_id"] = str(record.get("_id", ""))
        records.append(record)
    columns = ordered_columns(records, schema_columns)
    if not records:
        return pd.DataFrame(columns=columns)
    frame = pd.DataFrame.from_records(records)
    for column in columns:
        if column not in frame:
            frame[column] = None
    return frame.reindex(columns=columns).reset_index(drop=True)


def fetch_dataframe(
    collection,
    query,
    schema_columns,
    unfiltered_limit=DEFAULT_UNFILTERED_ROW_LIMIT,
    load_mode=None,
):
    """Загружает данные с учётом режима таблицы и лимита пустого запроса."""
    if load_mode is not None and normalize_load_mode(load_mode) == LOAD_MODE_ALL:
        unfiltered_limit = None
    if callable(getattr(collection, "fetch_documents", None)):
        limit = int(unfiltered_limit) if not query and unfiltered_limit is not None else None
        return documents_to_dataframe(collection.fetch_documents(query, limit=limit), schema_columns)
    cursor = collection.find(query)
    if not query and unfiltered_limit is not None:
        cursor = cursor.limit(int(unfiltered_limit))
    return documents_to_dataframe(list(cursor), schema_columns)


def available_years(collection, field, today=None):
    """Возвращает годы, присутствующие в поле даты, включая текущий год."""
    current_year, _ = current_period(today)
    years = {
        value.year
        for value in collection.distinct(field)
        if isinstance(value, (date, datetime))
    }
    years.add(current_year)
    return sorted(years, reverse=True)


def empty_dataframe(schema_columns):
    """Создаёт пустой DataFrame с колонками обнаруженной схемы."""
    return documents_to_dataframe([], schema_columns)


def normalize_lookup_references(value):
    """Проверяет описания lookup-справочников и удаляет их дубликаты."""
    if isinstance(value, dict):
        source = [value]
        keep_as_object = True
    elif isinstance(value, list):
        source = value
        keep_as_object = False
    else:
        return None

    references = []
    used_references = set()
    for item in source:
        if not isinstance(item, dict):
            return None
        values = (item.get("table"), item.get("_sid"), item.get("name"))
        if not all(
            isinstance(item_value, str) and item_value.strip()
            for item_value in values
        ):
            return None
        reference = {
            "table": values[0].strip(),
            "_sid": values[1].strip(),
            "name": values[2].strip(),
        }
        if "filtr" in item:
            if not isinstance(item["filtr"], dict):
                return None
            reference["filtr"] = item["filtr"]
        reference_key = (
            reference["table"], reference["_sid"], reference["name"],
            json.dumps(reference.get("filtr", {}), ensure_ascii=False, sort_keys=True),
        )
        if reference_key not in used_references:
            references.append(reference)
            used_references.add(reference_key)

    if not references:
        return None
    return references[0] if keep_as_object else references


def convert_shared_lookup_fields(spec):
    """Преобразует прежний общий формат lookup в отдельные описания коллекций."""
    collections = spec.get("collection")
    if isinstance(collections, str):
        collection_names = [collections]
        keep_as_object = True
    elif isinstance(collections, list) and all(
        isinstance(item, str) for item in collections
    ):
        collection_names = collections
        keep_as_object = False
    else:
        return None

    id_field = spec.get("id_field")
    name_field = spec.get("name_field")
    if not all(
        isinstance(value, str) and value.strip()
        for value in (id_field, name_field)
    ):
        return None

    references = [
        {
            "table": collection_name.strip(),
            "_sid": id_field.strip(),
            "name": name_field.strip(),
        }
        for collection_name in collection_names
        if collection_name.strip()
    ]
    if not references:
        return None
    converted = references[0] if keep_as_object else references
    return normalize_lookup_references(converted)


def lookup_references_as_list(value):
    """Возвращает нормализованные описания lookup как список."""
    normalized = normalize_lookup_references(value)
    if isinstance(normalized, dict):
        return [normalized]
    return normalized or []


def lookup_references_label(value):
    """Формирует читаемое описание коллекций и полей lookup."""
    return ", ".join(
        f"{reference['table']} ({reference['_sid']} → {reference['name']})"
        for reference in lookup_references_as_list(value)
    )


def normalize_filter_spec(spec, schema_columns):
    """Проверяет и нормализует одну настройку фильтра."""
    if not isinstance(spec, dict):
        return None
    filter_type = spec.get("type")
    field = spec.get("field")
    if filter_type not in FILTER_TYPES.values() or field not in schema_columns:
        return None
    title = spec.get("title", field)
    if not isinstance(title, str) or not title.strip():
        return None
    normalized = {
        "type": filter_type,
        "field": field,
        "title": title.strip(),
    }
    if filter_type in {"period", "date_range"}:
        raw_date_format = spec.get("type_format")
        date_format = normalize_date_format(raw_date_format, strict=False)
        if raw_date_format not in (None, "") and date_format is None:
            return None
        normalized["type_format"] = date_format or DEFAULT_DATE_FORMAT
        raw_views = spec.get("calendar_views")
        try:
            normalized["calendar_views"] = normalize_calendar_views(
                raw_views,
                strict=raw_views is not None,
            )
        except ValueError:
            return None
        if filter_type == "period":
            current_date = spec.get("current_date", False)
            if not isinstance(current_date, bool):
                return None
            normalized["current_date"] = current_date
    elif filter_type == "text":
        exact = spec.get("exact", False)
        if not isinstance(exact, bool):
            return None
        normalized["exact"] = exact
    elif filter_type == "lookup":
        multiple = spec.get("multiple", False)
        if not isinstance(multiple, bool):
            return None
        unique = spec.get("unique", False)
        if not isinstance(unique, bool):
            return None
        references = normalize_lookup_references(spec.get("collection"))
        if not references:
            references = convert_shared_lookup_fields(spec)
        if not references:
            return None
        normalized["collection"] = references
        normalized["multiple"] = multiple
        normalized["unique"] = unique
    return normalized


def normalize_filter_specs(settings, schema_columns, strict=False):
    """Нормализует список фильтров и исключает повторяющиеся поля."""
    if not isinstance(settings, list):
        raise ValueError("Настройки filters должны быть списком")

    specs = []
    used_fields = set()
    for item in settings:
        spec = normalize_filter_spec(item, schema_columns)
        if spec is None:
            if strict:
                raise ValueError(
                    "Некорректная настройка фильтра: "
                    f"{json.dumps(item, ensure_ascii=False, default=str)}"
                )
            continue
        if spec["field"] in used_fields:
            if strict:
                raise ValueError(
                    f"Фильтр для поля {spec['field']} указан повторно"
                )
            continue
        specs.append(spec)
        used_fields.add(spec["field"])
    return specs


def normalize_reference_formats(type_format, strict=False):
    """Проверяет type_format для колонок типов «список» и «мультисписок»."""
    if isinstance(type_format, dict):
        source = [type_format]
        single = True
    elif isinstance(type_format, list):
        source = type_format
        single = False
    else:
        source = []
        single = False

    references = []
    for item in source:
        if not isinstance(item, dict):
            if strict:
                raise ValueError("Каждый type_format должен быть объектом")
            continue
        reference = {
            "table": str(item.get("table", "")).strip(),
            "_sid": str(item.get("_sid", "")).strip(),
            "name": str(item.get("name", "")).strip(),
        }
        if not all(reference.values()):
            if strict:
                raise ValueError(
                    "Для типа списка укажите type_format: table, _sid и name"
                )
            continue
        if "filtr" in item:
            if not isinstance(item["filtr"], dict):
                if strict:
                    raise ValueError("Параметр filtr справочника должен быть объектом условий")
                continue
            reference["filtr"] = item["filtr"]
        references.append(reference)

    if strict and not references:
        raise ValueError(
            "Для типа списка укажите type_format: table, _sid и name"
        )
    if single and references:
        return references[0]
    return references


def reference_formats_as_list(type_format):
    """Приводит одиночное или множественное описание справочника к списку."""
    if isinstance(type_format, dict):
        return [type_format]
    if isinstance(type_format, list):
        return type_format
    return []


def normalize_date_format(type_format, strict=False):
    """Проверяет строку type_format для колонки даты."""
    if type_format is None or type_format == "":
        return None
    if not isinstance(type_format, str) or not type_format.strip():
        if strict:
            raise ValueError("Для типа дата type_format должен быть строкой")
        return None
    return type_format


def normalize_calendar_views(views, strict=False):
    """Проверяет доступные уровни навигации popup-календаря."""
    if views is None:
        return list(DEFAULT_CALENDAR_VIEWS)
    if not isinstance(views, (list, tuple)):
        if strict:
            raise ValueError("Для типа дата calendar_views должен быть списком")
        return list(DEFAULT_CALENDAR_VIEWS)

    normalized = []
    for view in views:
        view = str(view).strip().lower()
        if view not in CALENDAR_VIEW_OPTIONS:
            if strict:
                raise ValueError(
                    "calendar_views может содержать только year, month и day"
                )
            continue
        if view not in normalized:
            normalized.append(view)

    if not normalized:
        if strict:
            raise ValueError("Выберите хотя бы один уровень popup-календаря")
        return list(DEFAULT_CALENDAR_VIEWS)
    return normalized


def reference_key(value):
    """Преобразует ID справочника в стабильный строковый ключ для JavaScript."""
    normalized = serializable_cell(value)
    if isinstance(normalized, (dict, list)):
        return json.dumps(normalized, ensure_ascii=False, default=str)
    return str(normalized)


def load_reference_display_map(database, type_format, collection_names=None):
    """Загружает соответствие ID -> наименование из настроенных справочников."""
    display_map = {"": "— Пусто —"}
    names = collection_names
    if names is None:
        names = set(database.list_collection_names())
    for reference in reference_formats_as_list(type_format):
        for key, value in _load_reference_display_map_from_mongo(
            database, reference, names,
        ).items():
            display_map.setdefault(key, value)
    return display_map


def _load_reference_display_map_from_mongo(database, reference, collection_names):
    display_map = {}
    collection_name = reference["table"]
    if collection_name not in collection_names:
        raise ValueError(f"Коллекция {collection_name} не найдена")
    id_field = reference["_sid"]
    name_field = reference["name"]
    projection = {id_field: 1, name_field: 1}
    source = database[collection_name]
    documents = (source.fetch_documents(reference.get("filtr", {}))
                 if callable(getattr(source, "fetch_documents", None))
                 else source.find(reference.get("filtr", {}), projection))
    documents = sorted(documents, key=lambda document: (
        document.get("create_at_ui", document.get("created_at")) is None,
        str(document.get("create_at_ui", document.get("created_at")) or ""),
        str(document.get("_id", document.get("id", ""))),
    ))
    for document in documents:
        identifier = nested_value(document, id_field)
        if identifier is None:
            continue
        label = nested_value(document, name_field)
        key = reference_key(identifier)
        display_map.setdefault(key, str(label if label is not None else key))
    return display_map


def build_reference_display_maps(settings, database):
    """Создаёт карты отображения для всех списочных колонок таблицы."""
    if database is None:
        return {}
    display_maps = {}
    cache = {}
    collection_names = set(database.list_collection_names())
    for item in settings:
        if item.get("type") not in {"список", "мультисписок"}:
            continue
        type_format = item.get("type_format")
        cache_key = json.dumps(type_format, ensure_ascii=False, sort_keys=True)
        if cache_key not in cache:
            cache[cache_key] = load_reference_display_map(
                database,
                type_format,
                collection_names,
            )
        display_maps[item["field"]] = cache[cache_key]
    return display_maps


def tabulator_popup(javascript_file="assets/vendor/tabulator_popup_v3.js"):
    """Загружает JavaScript обработчика контекстного меню ячейки Tabulator."""
    source = (PROJECT_ROOT / javascript_file).read_text(encoding="utf-8")
    return pn.io.JSCode(source.replace("export default ", "", 1))


def make_date_formatter(date_format):
    """Генерирует JavaScript-функцию форматирования даты по заданным токенам."""
    normalized_format = str(date_format or "")
    if not SUPPORTED_DATE_TOKENS_RE.search(normalized_format):
        return """
        function(cell) {
          const value = cell.getValue();
          return (value == null || value === "") ? "" : String(value);
        }
        """

    format_literal = json.dumps(normalized_format, ensure_ascii=False)
    return f"""
    function(cell) {{
      const value = cell.getValue();
      if (value == null || value === "") return "";

      const dateValue = new Date(value);
      if (isNaN(dateValue.getTime())) return "";

      const monthsLong = [
        "Январь", "Февраль", "Март", "Апрель",
        "Май", "Июнь", "Июль", "Август",
        "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"
      ];
      const monthsShort = [
        "Янв", "Фев", "Мар", "Апр", "Май", "Июн",
        "Июл", "Авг", "Сен", "Окт", "Ноя", "Дек"
      ];
      const weekdaysLong = [
        "Воскресенье", "Понедельник", "Вторник", "Среда",
        "Четверг", "Пятница", "Суббота"
      ];
      const weekdaysShort = ["Вс", "Пн", "Вт", "Ср", "Чт", "Пт", "Сб"];
      const pad = (item) => String(item).padStart(2, "0");

      let result = {format_literal};
      result = result.replace(/%F/g, "%Y-%m-%d");
      result = result.replace(/%R/g, "%H:%M");
      result = result.replace(/%T/g, "%H:%M:%S");
      result = result.replace(/%%/g, "__PERCENT__");
      result = result
        // BSON datetime сериализуется в браузер как UTC. Использование локальных
        // getters сдвигало 23:59:59 последнего дня на следующий месяц в UTC+.
        .replace(/%d/g, pad(dateValue.getUTCDate()))
        .replace(/%m/g, pad(dateValue.getUTCMonth() + 1))
        .replace(/%Y/g, String(dateValue.getUTCFullYear()))
        .replace(/%y/g, String(dateValue.getUTCFullYear()).slice(-2))
        .replace(/%H/g, pad(dateValue.getUTCHours()))
        .replace(/%M/g, pad(dateValue.getUTCMinutes()))
        .replace(/%S/g, pad(dateValue.getUTCSeconds()))
        .replace(/%B/g, monthsLong[dateValue.getUTCMonth()])
        .replace(/%b/g, monthsShort[dateValue.getUTCMonth()])
        .replace(/%A/g, weekdaysLong[dateValue.getUTCDay()])
        .replace(/%a/g, weekdaysShort[dateValue.getUTCDay()]);

      return result.replace(/__PERCENT__/g, "%");
    }}
    """


def date_formatter_table(date_format):
    """Оборачивает JavaScript-форматтер даты в объект Panel JSCode."""
    return pn.io.JSCode(make_date_formatter(date_format))


def list_display_formatter():
    """Создаёт форматтер, заменяющий ID списочной ячейки на наименование."""
    return pn.io.JSCode(
        """
        function(cell, formatterParams, onRendered) {
          const table = cell.getTable();
          const field = cell.getColumn().getField();
          const displayMaps = table.options.displayMaps || {};
          const fieldMap = displayMaps[field] || {};
          const rowData = cell.getRow().getData();
          const joined = rowData.__reference_labels;
          const entries = joined && Array.isArray(joined[field]) ? joined[field] : null;
          const rawValues = rowData.__lookupRawValues || {};
          const raw = Object.prototype.hasOwnProperty.call(rawValues, field)
            ? rawValues[field] : cell.getValue();
          const toLabel = (key) => {
            if (key === null || key === undefined) return "";
            if (entries) {
              const match = entries.find(item => String(item.id) === String(key));
              if (match && match.name != null) return match.name;
            }
            return Object.prototype.hasOwnProperty.call(fieldMap, key)
              ? fieldMap[key]
              : key;
          };
          if (raw === null || raw === undefined) return "";
          if (Array.isArray(raw)) {
            if (raw.length === 0) return fieldMap[""] || "— Пусто —";
            return raw.map(toLabel).join(", ");
          }
          return toLabel(raw);
        }
        """
    )


def lookup_display_mutator(field, display_map):
    """Сохраняет ID и подменяет его на название внутри Tabulator."""
    field_literal = json.dumps(field, ensure_ascii=True)
    display_map_literal = json.dumps(display_map, ensure_ascii=True)
    return pn.io.JSCode(
        """
        function(value, data, type, params, component) {
          const field = __FIELD__;
          const displayMap = __DISPLAY_MAP__;
          const joined = data.__reference_labels;
          const entries = joined && Array.isArray(joined[field]) ? joined[field] : null;
          if (!data.__lookupRawValues) {
            Object.defineProperty(data, "__lookupRawValues", {
              value: {},
              enumerable: false,
              configurable: true,
            });
          }
          data.__lookupRawValues[field] = value;

          const toLabel = (item) => {
            const key = item === null || item === undefined
              ? ""
              : String(item);
            if (entries) {
              const match = entries.find(entry => String(entry.id) === key);
              return match && match.name != null ? match.name : key;
            }
            return Object.prototype.hasOwnProperty.call(displayMap, key)
              ? displayMap[key]
              : key;
          };
          if (Array.isArray(value)) {
            const values = value.length ? value : [""];
            return values.map(toLabel).join(", ");
          }
          return toLabel(value);
        }
        """
        .replace("__FIELD__", field_literal)
        .replace("__DISPLAY_MAP__", display_map_literal)
    )


def build_header_filters(settings, display_maps, configured_only=False):
    """Формирует префильтры, включая поиск lookup-колонок по названию."""
    header_filters = {}
    for item in settings:
        field = item["field"]
        if field == "_id" or not item["visible"]:
            continue
        if configured_only and not item["filter"]:
            continue

        column_type = item["type"]
        if column_type in {"список", "мультисписок"}:
            header_filters[field] = {
                "type": "input",
                "func": "like",
                "placeholder": "Поиск по названию",
            }
        elif column_type == "число":
            header_filters[field] = "number"
        elif column_type == "boolean":
            header_filters[field] = {
                "type": "tickCross",
                "tristate": True,
                "indeterminateValue": None,
            }
        elif column_type != "дата":
            header_filters[field] = {"type": "input"}
    return header_filters


def infer_table_column_type(field, column_types):
    """Определяет тип отображения колонки по обнаруженным типам Python."""
    types = column_types.get(field, set())
    if bool in types:
        return "boolean"
    if types.intersection({int, float, Decimal, Decimal128}):
        return "число"
    if types.intersection({date, datetime}):
        return "дата"
    if types.intersection({dict, list, tuple}):
        return JSON_COLUMN_TYPE
    return "строка"


def default_table_column_setting(field, column_types):
    """Формирует настройку колонки по умолчанию для найденного поля."""
    column_type = infer_table_column_type(field, column_types)
    width = 170 if column_type == "дата" else 120 if column_type == "число" else 180
    setting = {
        "title": field,
        "field": field,
        "width": width,
        "visible": field != "_id",
        "editable": field != "_id",
        "filter": False,
        "sort": "нет",
        "header_align": "left",
        "text_align": "right" if column_type == "число" else "left",
        "type": column_type,
    }
    if column_type == "дата":
        setting["type_format"] = DEFAULT_DATE_FORMAT
        setting["calendar_views"] = list(DEFAULT_CALENDAR_VIEWS)
    return setting


def normalize_formatting(item, strict=False):
    """Сохраняет только корректные свойства оформления."""
    result = {}
    for key in FORMATTING_PROPERTIES:
        if key not in item:
            continue
        value = item[key]
        valid = isinstance(value, bool) if key == "bold" else (
            isinstance(value, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", value) is not None
        )
        if valid:
            result[key] = value
        elif strict:
            raise ValueError(f"Некорректное оформление {key}: ожидается " +
                             ("true или false" if key == "bold" else "HEX #RRGGBB"))
    return result


def normalize_tab(value, schema_columns, field, strict=False):
    """Нормализует отступ колонки: пиксели либо поле-источник."""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        pixels = float(value)
        if math.isfinite(pixels) and pixels >= 0:
            return value
    elif isinstance(value, str):
        source_field = value.strip()
        if source_field in schema_columns:
            return source_field
    if strict:
        raise ValueError(
            f"Некорректный tab поля {field}: укажите неотрицательное число "
            "либо имя существующего столбца"
        )
    return None


def normalize_row_formatting(rules, schema_columns, strict=False):
    """Проверяет правила равенства без выполнения выражений пользователя."""
    if not isinstance(rules, list):
        if strict:
            raise ValueError("row_formatting должен быть списком правил")
        return []
    result = []
    for rule in rules:
        condition = rule.get("condition") if isinstance(rule, dict) else None
        if not isinstance(condition, dict) or not condition or any(
            field not in schema_columns or
            (value is not None and not isinstance(value, (str, int, float, bool)))
            for field, value in condition.items()
        ):
            if strict:
                raise ValueError("condition должен содержать существующие поля и простые значения")
            continue
        if strict and set(rule) - {"condition", *FORMATTING_PROPERTIES}:
            raise ValueError("Неизвестный параметр форматирования строки")
        result.append({"condition": dict(condition), **normalize_formatting(rule, strict)})
    return result


def table_formatting_styles(frame, settings, row_formatting):
    """Вычисляет CSS: столбец, затем совпавшие правила строк по порядку."""
    columns = {item["field"]: normalize_formatting(item) for item in settings}
    styles = pd.DataFrame("", index=frame.index, columns=frame.columns)
    for index, row in frame.iterrows():
        row_style = {}
        for rule in row_formatting:
            if all(field in row.index and
                   (pd.api.types.is_bool(expected) == pd.api.types.is_bool(row[field])) and
                   values_equal(row[field], expected)
                   for field, expected in rule["condition"].items()):
                row_style.update(normalize_formatting(rule))
        for field in frame.columns:
            style = {**columns.get(field, {}), **row_style}
            styles.at[index, field] = "; ".join(
                ("font-weight: " + ("bold" if value else "normal")) if key == "bold"
                else f"{ 'background-color' if key == 'background' else key}: {value}"
                for key, value in style.items()
            )
    return styles


def apply_table_formatting(table, settings, row_formatting=None):
    """Регистрирует оформление для текущих и последующих данных таблицы."""
    if row_formatting is not None:
        table._row_formatting = row_formatting
    rules = getattr(table, "_row_formatting", [])
    table.style = table.value.style
    if rules or any(normalize_formatting(item) for item in settings):
        table.style.apply(table_formatting_styles, axis=None, settings=settings, row_formatting=rules)


def normalize_table_settings(
    settings,
    schema_columns,
    column_types,
    strict=False,
):
    """Проверяет конфигурацию колонок и добавляет отсутствующие поля схемы."""
    if not isinstance(settings, list):
        raise ValueError("Настройки таблицы должны быть списком колонок")

    normalized = []
    used_fields = set()
    allowed_alignments = {"left", "center", "right"}
    allowed_sorts = {"asc", "desc", "нет"}
    for item in settings:
        if not isinstance(item, dict):
            if strict:
                raise ValueError("Каждая настройка колонки должна быть объектом")
            continue
        field = str(item.get("field", "")).strip()
        if not field or field not in schema_columns or field in used_fields:
            if strict:
                raise ValueError(f"Некорректное или повторяющееся поле: {field or 'пусто'}")
            continue
        default = default_table_column_setting(field, column_types)
        title = str(item.get("title", default["title"])).strip()
        if not title:
            if strict:
                raise ValueError(f"Для поля {field} не указан заголовок")
            title = default["title"]
        setting = {
            "title": title,
            "field": field,
            "visible": bool(item.get("visible", default["visible"])),
            "editable": bool(item.get("editable", default["editable"])),
            "filter": bool(item.get("filter", default["filter"])),
        }
        try:
            width = int(item.get("width", default["width"]))
        except (TypeError, ValueError) as error:
            if strict:
                raise ValueError(f"Некорректная ширина поля {field}") from error
            width = default["width"]
        setting["width"] = max(40, width)
        sort = str(item.get("sort", default["sort"])).lower()
        setting["sort"] = sort if sort in allowed_sorts else default["sort"]
        header_align = str(item.get("header_align", default["header_align"])).lower()
        setting["header_align"] = (
            header_align if header_align in allowed_alignments else default["header_align"]
        )
        text_align = str(item.get("text_align", default["text_align"])).lower()
        setting["text_align"] = (
            text_align if text_align in allowed_alignments else default["text_align"]
        )
        column_type = str(item.get("type", default["type"])).lower()
        if column_type in {JSON_COLUMN_TYPE.lower(), "json", "данные"}:
            column_type = JSON_COLUMN_TYPE
        setting["type"] = (
            column_type if column_type in TABLE_COLUMN_TYPES else default["type"]
        )
        if setting["type"] == "дата":
            date_format = normalize_date_format(
                item.get("type_format", DEFAULT_DATE_FORMAT),
                strict=strict,
            )
            setting["type_format"] = date_format or DEFAULT_DATE_FORMAT
            setting["calendar_views"] = normalize_calendar_views(
                item.get("calendar_views"),
                strict=strict,
            )
        elif setting["type"] in {"список", "мультисписок"}:
            setting["type_format"] = normalize_reference_formats(
                item.get("type_format"),
                strict=strict,
            )
        if field == "_id":
            setting["visible"] = False
            setting["editable"] = False
            setting["filter"] = False
        tab = normalize_tab(item.get("tab"), schema_columns, field, strict)
        if tab is not None:
            setting["tab"] = tab
        setting.update(normalize_formatting(item, strict))
        normalized.append(setting)
        used_fields.add(field)

    for field in schema_columns:
        if field not in used_fields:
            normalized.append(default_table_column_setting(field, column_types))
    return normalized


def load_ui_settings(
    settings_collection,
    schema_columns,
    column_types,
    document_id,
    default_load_mode=LOAD_MODE_FILTERED,
):
    """Читает документ настроек таблицы и нормализует его секции."""
    document = settings_collection.find_one({"_id": document_id}) or {}
    columns = normalize_table_settings(
        document.get("columns", []),
        schema_columns,
        column_types,
    )
    filters = normalize_filter_specs(
        document.get("filters", []),
        schema_columns,
    )
    load_mode = normalize_load_mode(
        document.get("load_mode"),
        default=default_load_mode,
    )
    page_size = normalize_table_page_size(document.get("page_size"))
    return {
        "columns": columns,
        "javascript": normalize_calculations(
            document["javascript"] if "javascript" in document else {
                "key_field": "_id", "columns": {}, "cells": {},
            },
            [item["field"] for item in columns],
        ),
        "row_formatting": normalize_row_formatting(document.get("row_formatting", []), schema_columns),
        "filters": filters,
        "load_mode": load_mode,
        "page_size": page_size,
    }


def normalize_load_mode(value, default=LOAD_MODE_FILTERED, strict=False):
    """Нормализует режим загрузки данных таблицы."""
    fallback = (
        default
        if default in {LOAD_MODE_FILTERED, LOAD_MODE_ALL}
        else LOAD_MODE_FILTERED
    )
    if value in {LOAD_MODE_FILTERED, LOAD_MODE_ALL}:
        return value
    if strict:
        raise ValueError(f"Некорректный режим загрузки данных: {value}")
    return fallback


def normalize_table_page_size(
    value,
    default=DEFAULT_TABLE_PAGE_SIZE,
    strict=False,
):
    """Нормализует количество строк на одной странице таблицы."""
    try:
        page_size = int(value)
    except (TypeError, ValueError):
        if strict:
            raise ValueError("Количество строк на странице должно быть целым числом")
        return default
    if page_size < 1:
        if strict:
            raise ValueError("Количество строк на странице должно быть больше нуля")
        return default
    return page_size


def save_ui_settings(
    settings_collection,
    columns,
    filters,
    load_mode,
    document_id,
    collection_name,
    page_size=DEFAULT_TABLE_PAGE_SIZE,
    row_formatting=None,
):
    """Сохраняет настройки колонок и фильтров страницы."""
    settings_collection.update_one(
        {"_id": document_id},
        {
            "$set": {
                "collection": collection_name,
                **({"row_formatting": row_formatting} if row_formatting is not None else {}),
                "columns": columns,
                "filters": filters,
                "load_mode": normalize_load_mode(load_mode, strict=True),
                "page_size": normalize_table_page_size(page_size, strict=True),
                "updated_at": datetime.now(),
            }
        },
        upsert=True,
    )


def table_pagination_configuration():
    """Возвращает независимую конфигурацию русского счётчика пагинации."""
    return {
        "paginationCounter": "rows",
        "langs": {
            "default": {
                "pagination": {
                    "counter": {"showing": "Показано", "of": "из", "rows": "строк"},
                },
            },
        },
    }


def set_sync_status(table, text):
    """Показывает состояние справа от счётчика строк в нижней панели."""
    text = " · " + " ".join(str(text).split())
    selector = ":host .tabulator-page-counter::after"
    stylesheet = (
        selector + " {"
        f"content: {json.dumps(text, ensure_ascii=False)};"
        "font-weight: normal; white-space: normal; }"
    )
    table.stylesheets = [
        *(sheet for sheet in table.stylesheets if not sheet.startswith(selector)),
        stylesheet,
    ]


def json_data_formatter(json_scalars=True):
    """Отображает JSON текстом, не изменяя объекты в данных Tabulator."""
    return pn.io.JSCode("""
    function(cell) {
        const value = cell.getValue();
        const element = document.createElement('span');
        const text = JSON_SCALARS || (value !== null && typeof value === 'object')
            ? JSON.stringify(value) : String(value ?? '');
        element.textContent = text ?? '';
        element.title = text ?? '';
        element.style.whiteSpace = 'pre-wrap';
        return element;
    }
    """.replace("JSON_SCALARS", "true" if json_scalars else "false"))


def tabulator_tab_formatter():
    """Оборачивает штатный форматтер и задаёт отступ по настройке ``tab``."""
    return pn.io.JSCode("""
    function(cell, params, onRendered) {
        const applyTab = () => {
            const element = cell.getElement?.();
            if (!element) return;
            const row = cell.getRow().getData();
            const configured = params.tab;
            const raw = typeof configured === 'string' ? row[configured] : configured;
            const pixels = typeof raw === 'number' ? raw : Number(
                String(raw ?? '').trim().replace(',', '.')
            );
            element.style.paddingLeft = Number.isFinite(pixels) && pixels >= 0
                ? `${pixels}px` : '0px';
        };
        onRendered(applyTab);
        return this.lookupFormatter(params.baseFormatter).call(
            this, cell, params.baseParams || {}, onRendered);
    }
    """)


def json_data_editor():
    """Редактирует JSON с проверкой синтаксиса, сохраняя тип значения."""
    return pn.io.JSCode("""
    function(cell, onRendered, success, cancel) {
        const input = document.createElement('textarea');
        input.value = JSON.stringify(cell.getValue() ?? null, null, 2);
        input.style.width = '100%';
        input.style.height = '100%';
        input.style.boxSizing = 'border-box';
        let finished = false;
        const submit = () => {
            if (finished) return;
            try {
                const value = JSON.parse(input.value);
                input.setCustomValidity('');
                finished = true;
                success(value);
            } catch (error) {
                input.setCustomValidity('Некорректный JSON: ' + error.message);
                input.reportValidity();
            }
        };
        input.addEventListener('input', () => input.setCustomValidity(''));
        input.addEventListener('blur', submit);
        input.addEventListener('keydown', event => {
            if (event.key === 'Escape') { finished = true; cancel(); }
            else if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) {
                event.preventDefault(); submit();
            }
        });
        onRendered(() => { input.focus(); input.select(); });
        return input;
    }
    """)


def build_table_configuration(settings, database=None):
    """Собирает параметры Panel и нативную конфигурацию Tabulator."""
    titles = {"index": TABLE_INDEX_TITLE}
    widths = {"index": TABLE_INDEX_WIDTH}
    hidden_columns = ["_id", "__reference_labels"]
    sorters = []
    header_align = {}
    text_align = {}
    formatters = {"index": dict(TABLE_INDEX_FORMATTER)}
    column_overrides = []
    order = []
    display_maps = build_reference_display_maps(settings, database)
    for item in settings:
        field = item["field"]
        order.append(field)
        titles[field] = item["title"]
        widths[field] = item["width"]
        header_align[field] = item["header_align"]
        text_align[field] = item["text_align"]
        if not item["visible"] and field not in hidden_columns:
            hidden_columns.append(field)
        if item["sort"] in {"asc", "desc"}:
            sorters.append({"field": field, "dir": item["sort"]})
        if item["type"] == "boolean":
            formatters[field] = {"type": "tickCross"}
        elif item["type"] == "дата" and item.get("type_format"):
            formatters[field] = date_formatter_table(item["type_format"])
        elif item["type"] == "число":
            column_overrides.append({"field": field, "sorter": "number"})
            formatters[field] = {
                "type": "money",
                "thousand": " ",
                "decimal": ",",
            }
        elif item["type"] == JSON_COLUMN_TYPE:
            formatters[field] = json_data_formatter()
        elif item["type"] == "текст":
            formatters[field] = json_data_formatter(json_scalars=False)
        elif item["type"] == "link":
            formatters[field] = {"type": "link"}
        elif item["type"] == "строка":
            formatters[field] = json_data_formatter(json_scalars=False)
        elif item["type"] in {"список", "мультисписок"}:
            formatters[field] = list_display_formatter()
            column_overrides.append(
                {
                    "field": field,
                    "mutator": lookup_display_mutator(
                        field,
                        display_maps.get(field, {}),
                    ),
                }
            )
        if "tab" in item:
            base_formatter = formatters.get(field, "plaintext")
            if isinstance(base_formatter, dict):
                base_params = {
                    key: value for key, value in base_formatter.items() if key != "type"
                }
                base_formatter = base_formatter.get("type", "plaintext")
            else:
                base_params = {}
            override = next(
                (column for column in reversed(column_overrides)
                 if column["field"] == field),
                None,
            )
            if override is None:
                override = {"field": field}
                column_overrides.append(override)
            override.update({
                "formatter": tabulator_tab_formatter(),
                "formatterParams": {
                    "baseFormatter": base_formatter,
                    "baseParams": base_params,
                    "tab": item["tab"],
                },
            })
        if not item.get("editable", True):
            override = next(
                (column for column in reversed(column_overrides)
                 if column["field"] == field),
                None,
            )
            if override is None:
                override = {"field": field}
                column_overrides.append(override)
            override["editable"] = False
    return {
        "titles": titles,
        "widths": widths,
        "hidden_columns": hidden_columns,
        "header_filters": build_header_filters(
            settings,
            display_maps,
            configured_only=True,
        ),
        "prefilters": build_header_filters(settings, display_maps),
        "sorters": sorters,
        "header_align": header_align,
        "text_align": text_align,
        "formatters": formatters,
        "order": order,
        "configuration": {
            **table_pagination_configuration(),
            "placeholder": "Нет данных, соответствующих фильтрам",
            "rowHeight": TABULATOR_ROW_HEIGHT,
            # У виртуального рендерера после обновлений данных могут расходиться
            # расчётные отступы и фактическая высота строк при прокрутке.
            "renderVertical": "basic",
            "displayMaps": display_maps,
            "columnTypes": {
                item["field"]: item.get("type", "строка") for item in settings
            },
            "columns": column_overrides,
            "columnDefaults": {
                "headerSortTristate": True,
                "contextPopup": tabulator_popup(),
            },
        },
    }


def order_dataframe_columns(frame, settings):
    """Переставляет колонки DataFrame согласно порядку пользовательских настроек."""
    configured = [item["field"] for item in settings if item["field"] in frame.columns]
    remaining = [field for field in frame.columns if field not in configured]
    return frame.reindex(columns=[*configured, *remaining])


def parse_amount(value):
    """Преобразует введённую сумму с точкой или запятой в число."""
    normalized = (value or "").strip().replace(" ", "").replace(",", ".")
    if not normalized:
        return None
    try:
        decimal_value = Decimal(normalized)
    except InvalidOperation as error:
        raise ValueError(f"Некорректная сумма: {value}") from error
    if decimal_value == decimal_value.to_integral_value():
        return int(decimal_value)
    return float(decimal_value)


def lookup_token(value):
    """Создаёт типизированный ключ ID, не смешивающий строки и числа."""
    return f"{value.__class__.__module__}.{value.__class__.__name__}:{value}"


def load_lookup_options(database, references, unique=False, prefer_first=False):
    """Группирует записи lookup-коллекций для TomSelectWidget.

    При ``unique=True`` оставляет одну (первую в алфавитном порядке) запись
    для каждого ID, в том числе если одинаковый ID встречается в нескольких
    источниках lookup.
    ``prefer_first=True`` выбирает первый источник и самую раннюю запись
    для списочных полей рабочих таблиц.
    """
    reference_settings = lookup_references_as_list(references)
    if not reference_settings:
        raise ValueError("Для lookup укажите collection: table, _sid и name")
    existing_names = set(database.list_collection_names())
    missing_names = [
        reference["table"]
        for reference in reference_settings
        if reference["table"] not in existing_names
    ]
    if missing_names:
        raise ValueError(f"Коллекция {', '.join(missing_names)} не найдена")

    groups = {}
    unique_ids = set()
    for reference_settings_item in reference_settings:
        collection_name = reference_settings_item["table"]
        id_field = reference_settings_item["_sid"]
        name_field = reference_settings_item["name"]
        group_name = collection_name
        suffix = 2
        while group_name in groups:
            group_name = f"{collection_name} #{suffix}"
            suffix += 1
        items = _load_lookup_options_from_mongo(database, reference_settings_item)
        if prefer_first:
            selected = []
            for item in items:
                token = reference_key(item["id"])
                if token not in unique_ids:
                    unique_ids.add(token)
                    selected.append(item)
            items = selected
        items = sorted(
            items,
            key=lambda item: item["name"].casefold(),
        )
        if unique and not prefer_first:
            unique_items = []
            for item in items:
                token = lookup_token(item["id"])
                if token in unique_ids:
                    continue
                unique_ids.add(token)
                unique_items.append(item)
            items = unique_items
        if items:
            groups[group_name] = items
    return groups


def _load_lookup_options_from_mongo(database, reference_settings_item):
    id_field = reference_settings_item["_sid"]
    name_field = reference_settings_item["name"]
    projection = {id_field: 1, name_field: 1}
    reference = database[reference_settings_item["table"]]
    documents = (reference.fetch_documents(reference_settings_item.get("filtr", {}), limit=LOOKUP_LIMIT)
                 if callable(getattr(reference, "fetch_documents", None))
                 else reference.find(reference_settings_item.get("filtr", {}), projection).limit(LOOKUP_LIMIT))
    documents = sorted(documents, key=lambda document: (
        document.get("create_at_ui", document.get("created_at")) is None,
        str(document.get("create_at_ui", document.get("created_at")) or ""),
        str(document.get("_id", document.get("id", ""))),
    ))
    items = []
    for document in documents:
        identifier = nested_value(document, id_field)
        if identifier is None:
            continue
        name = nested_value(document, name_field)
        items.append(
            {
                "id": identifier,
                "name": str(name if name is not None else identifier),
            }
        )
    return items


def create_period_definition(
    collection,
    field,
    key,
    title=None,
    type_format=DEFAULT_DATE_FORMAT,
    calendar_views=None,
    current_date=False,
):
    """Создаёт фильтр даты на базе единого ``RussianDatePicker``."""
    title = title or field
    views = normalize_calendar_views(calendar_views)
    calendar = RussianDatePicker(
        label=title,
        value=date.today() if current_date else None,
        date_format=type_format or DEFAULT_DATE_FORMAT,
        views=views,
        placeholder="Выберите дату",
        sizing_mode="stretch_width",
    )
    return {
        "key": key,
        "type": "period",
        "field": field,
        "title": title,
        "type_format": type_format or DEFAULT_DATE_FORMAT,
        "calendar_views": views,
        "current_date": bool(current_date),
        "widgets": {"date": calendar},
    }


def create_date_range_definition(
    field,
    key,
    title=None,
    type_format=DEFAULT_DATE_FORMAT,
    calendar_views=None,
):
    """Создаёт два календаря для включительного интервала дат."""
    title = title or field
    views = normalize_calendar_views(calendar_views)
    widgets = {
        name: RussianDatePicker(
            label=f"{label} - {title}",
            value=None,
            date_format=type_format or DEFAULT_DATE_FORMAT,
            views=views,
            placeholder="Выберите дату",
            sizing_mode="stretch_width",
        )
        for name, label in (("start", "От"), ("end", "До"))
    }
    return {
        "key": key,
        "type": "date_range",
        "field": field,
        "title": title,
        "type_format": type_format or DEFAULT_DATE_FORMAT,
        "calendar_views": views,
        "widgets": widgets,
    }


def create_amount_definition(field, key, title=None):
    """Создаёт описание фильтра точной суммы."""
    title = title or field
    return {
        "key": key,
        "type": "amount",
        "field": field,
        "title": title,
        "widgets": {
            "amount": pn.widgets.TextInput(
                label=title,
                placeholder="Например, 1250,50",
                stylesheets=[FILTER_INPUT_STYLESHEET],
                sizing_mode="stretch_width",
            )
        },
    }


def create_text_definition(field, key, title=None, exact=False):
    """Создаёт фильтр точного или частичного поиска по тексту."""
    title = title or field
    return {
        "key": key,
        "type": "text",
        "field": field,
        "title": title,
        "exact": exact,
        "widgets": {
            "text": pn.widgets.TextInput(
                label=title,
                placeholder="Введите текст",
                stylesheets=[FILTER_INPUT_STYLESHEET],
                sizing_mode="stretch_width",
            )
        },
    }


def create_bool_definition(field, key, title=None):
    """Создаёт фильтр логического поля с четырьмя вариантами выбора."""
    title = title or field
    return {
        "key": key,
        "type": "bool",
        "field": field,
        "title": title,
        "widgets": {
            "value": TomSelectWidget(
                label=title,
                data=BOOL_FILTER_OPTIONS,
                value="all",
                margin=(8, 8, 8, 8),
                sizing_mode="stretch_width",
            )
        },
    }


def create_lookup_definition(collection, database, spec, key):
    """Создаёт lookup-фильтр и проверяет наличие совпадающих ID в данных."""
    field = spec["field"]
    title = spec.get("title", field)
    references = spec["collection"]
    multiple = spec.get("multiple", False)
    unique = spec.get("unique", False)
    data = load_lookup_options(database, references, unique=unique)
    lookup_ids = [
        item["id"]
        for items in data.values()
        for item in items
    ]
    main_tokens = {
        lookup_token(value)
        for value in collection.distinct(field)
        if value is not None
    }
    lookup_tokens = {lookup_token(identifier) for identifier in lookup_ids}
    if main_tokens and not main_tokens.intersection(lookup_tokens):
        raise ValueError(
            f"В {collection.name}.{field} нет ID, совпадающих с "
            f"{lookup_references_label(references)}"
        )
    return {
        "key": key,
        "type": "lookup",
        "field": field,
        "title": title,
        "collection": references,
        "multiple": multiple,
        "unique": unique,
        "widgets": {
            "value": TomSelectWidget(
                label=title,
                placeholder="Все",
                data=data,
                value=[] if multiple else None,
                multiple=multiple,
                margin=(8, 8, 8, 8),
                sizing_mode="stretch_width",
            )
        },
    }


def create_filter_definition(collection, database, spec, key):
    """Выбирает фабрику виджетов по типу настройки фильтра."""
    if spec["type"] == "period":
        return create_period_definition(
            collection,
            spec["field"],
            key,
            title=spec.get("title", spec["field"]),
            type_format=spec.get("type_format", DEFAULT_DATE_FORMAT),
            calendar_views=spec.get("calendar_views", DEFAULT_CALENDAR_VIEWS),
            current_date=spec.get("current_date", False),
        )
    if spec["type"] == "date_range":
        return create_date_range_definition(
            spec["field"], key,
            title=spec.get("title", spec["field"]),
            type_format=spec.get("type_format", DEFAULT_DATE_FORMAT),
            calendar_views=spec.get("calendar_views", DEFAULT_CALENDAR_VIEWS),
        )
    if spec["type"] == "amount":
        return create_amount_definition(
            spec["field"],
            key,
            title=spec.get("title", spec["field"]),
        )
    if spec["type"] == "text":
        return create_text_definition(
            spec["field"],
            key,
            title=spec.get("title", spec["field"]),
            exact=spec.get("exact", False),
        )
    if spec["type"] == "bool":
        return create_bool_definition(
            spec["field"], key, title=spec.get("title", spec["field"]),
        )
    return create_lookup_definition(collection, database, spec, key)


def create_filter_definitions(collection, database, specs):
    """Создаёт рабочие определения всех настроенных фильтров по порядку."""
    return [
        create_filter_definition(collection, database, spec, key)
        for key, spec in enumerate(specs, start=1)
    ]


def normalize_report_filter_specs(settings, strict=False):
    """Нормализует фильтры отчёта без требования к полям таблицы результата."""
    if not isinstance(settings, list):
        raise ValueError("Настройки filters должны быть списком")
    fields = [item.get("field") for item in settings if isinstance(item, dict)]
    return normalize_filter_specs(settings, fields, strict=strict)


def create_report_filter_definitions(database, specs):
    """Создаёт фильтры параметров, не проверяя их связь с коллекцией отчёта."""
    definitions = []
    for key, spec in enumerate(specs, start=1):
        filter_type = spec["type"]
        if filter_type == "period":
            definition = create_period_definition(
                None, spec["field"], key, title=spec.get("title"),
                type_format=spec.get("type_format", DEFAULT_DATE_FORMAT),
                calendar_views=spec.get("calendar_views", DEFAULT_CALENDAR_VIEWS),
                current_date=spec.get("current_date", False),
            )
        elif filter_type == "date_range":
            definition = create_date_range_definition(
                spec["field"], key, title=spec.get("title"),
                type_format=spec.get("type_format", DEFAULT_DATE_FORMAT),
                calendar_views=spec.get("calendar_views", DEFAULT_CALENDAR_VIEWS),
            )
        elif filter_type == "amount":
            definition = create_amount_definition(spec["field"], key, spec.get("title"))
        elif filter_type == "text":
            definition = create_text_definition(
                spec["field"], key, spec.get("title"), spec.get("exact", False)
            )
        elif filter_type == "bool":
            definition = create_bool_definition(
                spec["field"], key, spec.get("title"),
            )
        else:
            multiple = spec.get("multiple", False)
            unique = spec.get("unique", False)
            definition = {
                "key": key, "type": "lookup", "field": spec["field"],
                "title": spec.get("title", spec["field"]),
                "multiple": multiple, "unique": unique,
                "collection": spec["collection"],
                "widgets": {"value": TomSelectWidget(
                    label=spec.get("title", spec["field"]), placeholder="Все",
                    data=load_lookup_options(
                        database, spec["collection"], unique=unique,
                    ),
                    value=[] if multiple else None, multiple=multiple,
                    sizing_mode="stretch_width",
                )},
            }
        definitions.append(definition)
    return definitions


def collect_report_filter_values(filter_definitions):
    """Возвращает параметры отчёта по field; date_range содержит две границы дат."""
    values = {}
    for definition, state in zip(
        filter_definitions, collect_filter_state(filter_definitions)
    ):
        if definition["type"] == "date_range":
            selected_start, selected_end = date_range_values(definition)
            values[definition["field"]] = {
                "start_period": (
                    selected_start.isoformat() if selected_start is not None else None
                ),
                "end_period": (
                    selected_end.isoformat() if selected_end is not None else None
                ),
            }
        elif definition["type"] == "bool":
            values[definition["field"]] = REPORT_BOOL_FILTER_VALUES[state["value"]]
        else:
            values[definition["field"]] = state["value"]
    return values


def collect_filter_state(filter_definitions):
    """Возвращает сериализуемые значения всех фильтров интерфейса."""
    state = []
    for definition in filter_definitions:
        widgets = definition["widgets"]
        item = {
            "field": definition["field"],
            "type": definition["type"],
        }
        if definition["type"] == "period":
            value = widgets["date"].value
            item["value"] = value.isoformat() if value is not None else None
        elif definition["type"] == "date_range":
            for name in ("start", "end"):
                value = widgets[name].value
                item[name] = value.isoformat() if value is not None else None
        elif definition["type"] == "amount":
            item["value"] = widgets["amount"].value
        elif definition["type"] == "text":
            item["value"] = widgets["text"].value
        else:
            value = widgets["value"].value
            item["value"] = list(value) if isinstance(value, list) else value
        state.append(item)
    return state


def _select_option_values(widget):
    """Возвращает значения допустимых options виджета Select."""
    options = widget.options
    if isinstance(options, dict):
        return list(options.values())
    return [
        option[1]
        if isinstance(option, tuple) and len(option) == 2
        else option
        for option in options
    ]


def _lookup_values_by_token(widget):
    """Индексирует актуальные ID lookup-виджета с сохранением исходных типов."""
    return {
        lookup_token(item["id"]): item["id"]
        for items in widget.data.values()
        for item in items
        if isinstance(item, dict) and "id" in item
    }


def restore_filter_state(filter_definitions, saved_state, restore_current_date=False):
    """Восстанавливает совместимые значения фильтров из сохранённого состояния."""
    if not isinstance(saved_state, list):
        return False

    saved_by_field = {
        item["field"]: item
        for item in saved_state
        if isinstance(item, dict) and isinstance(item.get("field"), str)
    }
    restored = False
    for definition in filter_definitions:
        item = saved_by_field.get(definition["field"])
        if not item or item.get("type") != definition["type"]:
            continue

        widgets = definition["widgets"]
        if definition["type"] == "period":
            if definition.get("current_date", False) and not restore_current_date:
                continue
            saved_value = item.get("value")
            # Поддержка сохранённого состояния старого period (два Select).
            if saved_value is None and item.get("year") and item.get("month"):
                saved_value = f"{int(item['year']):04d}-{int(item['month']):02d}-01"
            if saved_value in (None, ""):
                widgets["date"].value = None
                restored = True
            elif isinstance(saved_value, str):
                try:
                    widgets["date"].value = date.fromisoformat(saved_value)
                    restored = True
                except ValueError:
                    pass
        elif definition["type"] == "date_range":
            for name in ("start", "end"):
                saved_value = item.get(name)
                if saved_value in (None, ""):
                    widgets[name].value = None
                    restored = True
                elif isinstance(saved_value, str):
                    try:
                        widgets[name].value = date.fromisoformat(saved_value)
                        restored = True
                    except ValueError:
                        pass
        elif definition["type"] in {"amount", "text"}:
            value = item.get("value")
            if isinstance(value, str):
                widget_name = (
                    "amount" if definition["type"] == "amount" else "text"
                )
                widgets[widget_name].value = value
                restored = True
        elif definition["type"] == "bool":
            value = item.get("value")
            if isinstance(value, str) and value in BOOL_FILTER_VALUES:
                widgets["value"].value = value
                restored = True
        else:
            widget = widgets["value"]
            current_values = _lookup_values_by_token(widget)
            saved_value = item.get("value")
            if definition["multiple"]:
                if not isinstance(saved_value, list):
                    continue
                values = []
                for value in saved_value:
                    current_value = current_values.get(lookup_token(value))
                    if current_value is not None and current_value not in values:
                        values.append(current_value)
                widget.value = values
                restored = True
            elif saved_value is None or saved_value == "":
                widget.value = None
                restored = True
            else:
                current_value = current_values.get(lookup_token(saved_value))
                if current_value is not None:
                    widget.value = current_value
                    restored = True
    return restored


def period_query(definition):
    """Строит MongoDB-условие по выбранным компонентам даты period."""
    selected = definition["widgets"]["date"].value
    if selected is None:
        return {}
    if isinstance(selected, datetime):
        selected = selected.date()

    field = definition["field"]
    views = set(definition.get("calendar_views", DEFAULT_CALENDAR_VIEWS))
    start = datetime(selected.year, selected.month, selected.day)

    if views == {"year", "month", "day"}:
        return {field: {"$gte": start, "$lt": start + timedelta(days=1)}}
    if views == {"year", "month"}:
        return {field: month_condition(selected.year, selected.month)}
    if views == {"year"}:
        return {
            field: {
                "$gte": datetime(selected.year, 1, 1),
                "$lt": datetime(selected.year + 1, 1, 1),
            }
        }

    operators = {
        "year": "$year",
        "month": "$month",
        "day": "$dayOfMonth",
    }
    values = {
        "year": selected.year,
        "month": selected.month,
        "day": selected.day,
    }
    expressions = [
        {"$eq": [{operators[view]: f"${field}"}, values[view]]}
        for view in CALENDAR_VIEW_OPTIONS
        if view in views
    ]
    expression = expressions[0] if len(expressions) == 1 else {"$and": expressions}
    return {"$expr": expression}


def date_range_values(definition):
    """Возвращает и проверяет выбранные границы интервала."""
    start = definition["widgets"]["start"].value
    end = definition["widgets"]["end"].value
    if isinstance(start, datetime):
        start = start.date()
    if isinstance(end, datetime):
        end = end.date()
    if start is not None and end is not None and start > end:
        raise ValueError("Дата «От» должна быть не позже даты «До»")
    return start, end


def date_range_query(definition):
    """Строит MongoDB-условие для интервала с включёнными границами."""
    start, end = date_range_values(definition)
    views = set(definition.get("calendar_views", DEFAULT_CALENDAR_VIEWS))
    condition = {}
    if start is not None:
        if "day" in views:
            first = datetime(start.year, start.month, start.day)
        elif "month" in views:
            first = datetime(start.year, start.month, 1)
        else:
            first = datetime(start.year, 1, 1)
        condition["$gte"] = first
    if end is not None:
        if "day" in views:
            next_date = end + timedelta(days=1)
            after_last = datetime(next_date.year, next_date.month, next_date.day)
        elif "month" in views:
            after_last = month_condition(end.year, end.month)["$lt"]
        else:
            after_last = datetime(end.year + 1, 1, 1)
        condition["$lt"] = after_last
    return {definition["field"]: condition} if condition else {}


def filter_condition(definition):
    """Возвращает MongoDB-значение условия из текущего состояния виджета."""
    widgets = definition["widgets"]
    if definition["type"] in {"period", "date_range"}:
        return None
    if definition["type"] == "bool":
        value = widgets["value"].value
        if value == "yes":
            return True
        if value == "no":
            return False
        if value == "empty":
            return {"$not": {"$type": "bool"}}
        return None
    if definition["type"] == "amount":
        return parse_amount(widgets["amount"].value)
    if definition["type"] == "text":
        value = widgets["text"].value.strip()
        if not value:
            return None
        if definition["exact"]:
            return value
        return {"$regex": re.escape(value), "$options": "i"}
    value = widgets["value"].value
    if value is None or value == "":
        return None
    if definition["multiple"]:
        values = value if isinstance(value, list) else [value]
        return {"$in": values} if values else None
    return value


def build_query(filter_definitions):
    """Собирает MongoDB-запрос из заполненных фильтров интерфейса."""
    query = {}
    for definition in filter_definitions:
        if definition["type"] == "date_range":
            query.update(date_range_query(definition))
            continue
        if definition["type"] == "period":
            period_clause = period_query(definition)
            if "$expr" in period_clause and "$expr" in query:
                previous = query["$expr"]
                query["$expr"] = {"$and": [previous, period_clause["$expr"]]}
            else:
                query.update(period_clause)
            continue
        condition = filter_condition(definition)
        if condition is not None:
            query[definition["field"]] = condition
    return query


def all_periods_selected(filter_definitions):
    """Проверяет, выбран ли явный режим загрузки всех периодов."""
    return False


def query_can_load(
    filter_definitions,
    query,
    load_mode=LOAD_MODE_FILTERED,
):
    """Разрешает загрузку; пустой запрос отдельно ограничивается 1000 строками."""
    return True


def reset_definition(definition):
    """Возвращает один фильтр к начальному значению."""
    if definition["type"] == "period":
        definition["widgets"]["date"].value = (
            date.today() if definition.get("current_date", False) else None
        )
    elif definition["type"] == "date_range":
        definition["widgets"]["start"].value = None
        definition["widgets"]["end"].value = None
    elif definition["type"] == "amount":
        definition["widgets"]["amount"].value = ""
    elif definition["type"] == "text":
        definition["widgets"]["text"].value = ""
    elif definition["type"] == "bool":
        definition["widgets"]["value"].value = "all"
    else:
        definition["widgets"]["value"].value = (
            [] if definition["multiple"] else None
        )


# Код выполняется только в браузере. Исходные значения остаются в DataFrame.
CALCULATION_RUNTIME = r"""
function(table) {
    if (!table._sprCalculations) {
        const runtime = {
            rules: table.options.sprCalculations || {key_field: '_id', columns: {}, cells: {}},
            compiled: new Map(), pending: null, closed: false,
        };
        runtime.codeFor = (data, field) => {
            // Ручное значение имеет приоритет над формулой для конкретной ячейки.
            if (data._formula_overrides && data._formula_overrides[field]) return undefined;
            const keyField = runtime.rules.key_field;
            const individual = runtime.rules.cells[String(data[keyField])] || {};
            return Object.prototype.hasOwnProperty.call(individual, field)
                ? individual[field] : (Object.prototype.hasOwnProperty.call(runtime.rules.columns, field)
                    ? runtime.rules.columns[field] : undefined);
        };
        runtime.compile = (code) => {
            if (!runtime.compiled.has(code)) {
                let fn;
                try {
                    fn = new Function('row', 'source', 'value', 'rows', 'computedRows',
                        'with (row) { return (' + code + '\n); }');
                } catch (error) {
                    fn = new Function('row', 'source', 'value', 'rows', 'computedRows',
                        'with (row) {\n' + code + '\n}');
                }
                runtime.compiled.set(code, fn);
            }
            return runtime.compiled.get(code);
        };
        runtime.evaluate = (data, target) => {
            const originalValues = item => Object.freeze({...item, ...item.__lookupRawValues});
            // getData() клонирует строки и теряет неперечисляемые исходные ID.
            // Компоненты строк сохраняют их, включая другие страницы пагинации.
            const contextFor = item => ({
                data: item, source: originalValues(item), memo: new Map(), visiting: new Set(),
            });
            const contexts = table.getRows().map(row => contextFor(row.getData()));
            const current = contexts.find(item => item.data === data ||
                (data._id != null && String(item.data._id) === String(data._id))) || contextFor(data);
            const rows = Object.freeze(contexts.map(item => item.source));
            // Вычисляем только запрошенное поле; один контекст на всю цепочку зависимостей.
            const computedRows = Object.freeze(contexts.map(context => new Proxy({...context.source}, {
                get: (object, key) => {
                    if (typeof key !== 'string') return Reflect.get(object, key);
                    return runtime.codeFor(context.source, key)
                        ? evaluate(context, key) : context.source[key];
                },
                set: () => { throw new Error('Используйте return для результата'); },
            })));
            const evaluate = (context, field) => {
                const {data, source, memo, visiting} = context;
                if (memo.has(field)) return memo.get(field);
                const code = runtime.codeFor(source, field);
                if (!code) return data[field];
                if (visiting.has(field)) throw new Error(
                    'Циклическая зависимость: ' + (source._sid ?? source._id) + ' / ' + field);
                visiting.add(field);
                try {
                    const row = new Proxy({...source}, {
                        has: (object, key) => typeof key === 'string' &&
                            !['row', 'source', 'value', 'rows', 'computedRows'].includes(key) &&
                            (Object.prototype.hasOwnProperty.call(object, key) ||
                             Boolean(runtime.codeFor(source, key))),
                        get: (object, key) => {
                            if (key === Symbol.unscopables) return undefined;
                            // Ссылка на само поле означает его исходное значение.
                            return key === field ? source[key] : evaluate(context, key);
                        },
                        set: () => { throw new Error('Используйте return для результата'); },
                    });
                    const result = runtime.compile(code)(row, source, source[field], rows, computedRows);
                    if (result && typeof result.then === 'function') {
                        throw new Error('Формула должна возвращать результат синхронно');
                    }
                    memo.set(field, result);
                    return result;
                } finally {
                    visiting.delete(field);
                }
            };
            return evaluate(current, target);
        };
        runtime.hasFormulas = (rules = runtime.rules) =>
            Object.values(rules.columns || {}).some(Boolean) ||
            Object.values(rules.cells || {}).some(cells =>
                Object.values(cells || {}).some(Boolean));
        runtime.refresh = (resort = false, force = false) => {
            if (!force && !runtime.hasFormulas()) return;
            runtime.needsSort = runtime.needsSort || resort;
            if (runtime.closed || runtime.pending !== null) return;
            runtime.pending = setTimeout(() => {
                runtime.pending = null;
                if (runtime.closed) return;
                if (runtime.needsSort) {
                    runtime.needsSort = false;
                    if (table.getHeaderFilters().length) table.refreshFilter();
                    const sorters = table.getSorters().map(({field, dir}) => ({column: field, dir}));
                    if (sorters.length) table.setSort(sorters);
                }
                // Обновляем содержимое, сохраняя элементы ячеек и оформление Panel.
                table.getRows('visible').forEach(row => {
                    row.getCells().forEach(cell => {
                        cell._cell.layoutElement();
                        cell._cell.cellRendered();
                    });
                    row.normalizeHeight();
                });
            }, 0);
        };
        const update = event => {
            if (event.detail.id !== table.options.sprCalculationId) return;
            const hadFormulas = runtime.hasFormulas();
            runtime.rules = event.detail.rules;
            runtime.compiled.clear();
            if (event.detail.action === 'calculate') {
                const rows = [], errors = [];
                table.getRows().forEach(row => {
                    const data = row.getData();
                    const fields = new Set([
                        ...Object.keys(runtime.rules.columns),
                        ...Object.keys(runtime.rules.cells[String(
                            data[runtime.rules.key_field])] || {}),
                    ]);
                    const values = {};
                    fields.forEach(field => {
                        try {
                            const value = runtime.evaluate(data, field);
                            if (value === undefined || typeof value === 'function' ||
                                typeof value === 'symbol' || typeof value === 'bigint') {
                                throw new Error('Результат должен быть JSON-значением');
                            }
                            values[field] = JSON.parse(JSON.stringify(value, (key, item) => {
                                if (typeof item === 'number' && !Number.isFinite(item)) {
                                    throw new Error('Результат не является конечным числом');
                                }
                                return item;
                            }));
                        } catch (error) {
                            errors.push(String(data._id) + ' / ' + field + ': ' + error.message);
                        }
                    });
                    rows.push({id: String(data._id), values});
                });
                event.detail.output.value = JSON.stringify({
                    token: event.detail.token, rows, errors,
                });
            }
            // После удаления последней формулы возвращаем исходные значения.
            runtime.refresh(true, hadFormulas);
        };
        window.addEventListener('table-calculations', update);
        table.on('dataProcessed', () => runtime.refresh());
        table.on('rowUpdated', () => runtime.refresh(true));
        table.on('cellEdited', () => runtime.refresh(true));
        table.on('tableDestroyed', () => {
            runtime.closed = true;
            if (runtime.pending !== null) clearTimeout(runtime.pending);
            window.removeEventListener('table-calculations', update);
            if (window._sprCalculationTables?.get(table.options.sprCalculationId) === table) {
                window._sprCalculationTables.delete(table.options.sprCalculationId);
            }
        });
        table._sprCalculations = runtime;
        window._sprCalculationTables ||= new Map();
        window._sprCalculationTables.set(table.options.sprCalculationId, table);
        const headerFilter = __HEADER_FILTER__;
        table.constructor.extendModule('filter', 'filters', {sprCalculation: headerFilter});
        // Panel синхронизирует фильтры с Python: JS-функции не сериализуются,
        // а Python не может вычислять формулы. Передаём стандартный фильтр по ID.
        const filterModule = table.modules.filter;
        const getFilters = filterModule.getFilters;
        filterModule.getFilters = function(...args) {
            return getFilters.apply(this, args).map(filter => {
                if (filter.type !== 'sprCalculation') return filter;
                const params = table.getColumn(filter.field).getDefinition().headerFilterFuncParams;
                const ids = table.getRows().filter(row => {
                    const data = row.getData();
                    return headerFilter(filter.value, data[filter.field], data, params);
                }).map(row => row.getData()._id);
                return {field: '_id', type: 'in', value: ids};
            });
        };
    }
    return table._sprCalculations;
}
"""


CALCULATION_FORMATTER = r"""
function(cell, params, onRendered) {
    const runtime = (__RUNTIME__)(cell.getTable());
    const field = cell.getField(), data = cell.getRow().getData();
    const applyTab = element => {
        if (!Object.prototype.hasOwnProperty.call(params, 'tab') || !element) return;
        const configured = params.tab;
        const raw = typeof configured === 'string' ? data[configured] : configured;
        const pixels = typeof raw === 'number' ? raw : Number(
            String(raw ?? '').trim().replace(',', '.')
        );
        element.style.paddingLeft = Number.isFinite(pixels) && pixels >= 0
            ? `${pixels}px` : '0px';
    };
    if (!runtime.codeFor(data, field)) {
        onRendered(() => applyTab(cell.getElement()));
        // Сохраняем штатные форматы дат, чисел и справочников без формул.
        return this.lookupFormatter(params.baseFormatter).call(
            this, cell, params.baseParams || {}, onRendered);
    }
    const output = document.createElement('span');
    try {
        const result = runtime.evaluate(data, field);
        if (params.baseFormatter === 'money' && result != null && typeof result !== 'object') {
            // Передаём форматтеру результат, не изменяя исходное значение ячейки.
            const calculatedCell = new Proxy(cell, {
                get: (object, key) => {
                    if (key === 'getValue') return () => result;
                    const member = Reflect.get(object, key);
                    return typeof member === 'function' ? member.bind(object) : member;
                },
            });
            output.innerHTML = this.lookupFormatter(params.baseFormatter).call(
                this, calculatedCell, params.baseParams || {}, onRendered);
        } else {
            output.textContent = result == null ? '' :
                (typeof result === 'object' ? JSON.stringify(result) : String(result));
        }
        output.title = 'Вычислено JavaScript';
    } catch (error) {
        output.textContent = '#Ошибка JS';
        output.title = String(error.message || error);
        output.style.color = '#d32f2f';
    }
    applyTab(output);
    return output;
}
"""



CALCULATION_SORTER = r"""
function(a, b, aRow, bRow, column, dir, params) {
    const runtime = (__RUNTIME__)(column.getTable());
    const field = column.getField();
    const aData = aRow.getData(), bData = bRow.getData();
    if (!runtime.codeFor(aData, field) && !runtime.codeFor(bData, field)) {
        // Явный тип колонки важнее автоопределения по первой строке.
        const sorter = params.baseSorter
            ? this.constructor.sorters[params.baseSorter] : this.findSorter(column._column);
        return sorter.call(this, a, b, aRow, bRow, column, dir, params.baseParams || {});
    }
    const result = data => {
        try { return runtime.evaluate(data, field); }
        catch (error) { return null; }
    };
    a = result(aData);
    b = result(bData);
    const empty = value => value == null ||
        (typeof value === 'number' && !Number.isFinite(value));
    // Ошибки и отсутствующие результаты помещаем в конец в обоих направлениях.
    if (empty(a) || empty(b)) {
        return (Number(empty(a)) - Number(empty(b))) * (dir === 'desc' ? -1 : 1);
    }
    if (typeof a === 'number' && typeof b === 'number') return a - b;
    if (typeof a === 'boolean' && typeof b === 'boolean') return Number(a) - Number(b);
    const text = value => typeof value === 'object' ? JSON.stringify(value) : String(value);
    runtime.collator ||= new Intl.Collator('ru', {numeric: true, sensitivity: 'base'});
    return runtime.collator.compare(text(a), text(b));
}
"""


CALCULATION_HEADER_FILTER = r"""
function(headerValue, rowValue, rowData, params) {
    const table = window._sprCalculationTables?.get(params.calculationId);
    const runtime = table?._sprCalculations;
    if (runtime?.codeFor(rowData, params.field)) {
        try { rowValue = runtime.evaluate(rowData, params.field); }
        catch (error) { return false; }
    }
    if (params.exact) return rowValue == headerValue;
    if (rowValue == null) return false;
    const text = typeof rowValue === 'object' ? JSON.stringify(rowValue) : String(rowValue);
    return text.toLocaleLowerCase('ru').includes(String(headerValue).toLocaleLowerCase('ru'));
}
"""

CALCULATION_RUNTIME = CALCULATION_RUNTIME.replace("__HEADER_FILTER__", CALCULATION_HEADER_FILTER)
CALCULATION_FORMATTER = CALCULATION_FORMATTER.replace("__RUNTIME__", CALCULATION_RUNTIME)
CALCULATION_SORTER = CALCULATION_SORTER.replace("__RUNTIME__", CALCULATION_RUNTIME)


def normalize_calculations(value, fields):
    """Проверяет структуру правил; синтаксис JS проверяет браузер."""
    if not isinstance(value, dict):
        raise ValueError("Вычисления должны содержать columns и cells")
    allowed = set(fields) - {"_id", "_index", "index"}
    if "key_field" not in value:
        raise ValueError("Для вычислений требуется поле-идентификатор строк")
    key_field = value["key_field"]
    if (not isinstance(key_field, str) or key_field not in fields or
            key_field in {"_index", "index"}):
        raise ValueError("Недоступное поле-идентификатор для вычислений")

    def codes(mapping):
        if not isinstance(mapping, dict):
            raise ValueError("Правила вычислений должны быть объектом поле: код")
        result = {}
        for field, code in mapping.items():
            if field not in allowed:
                raise ValueError(f"Недоступное поле для вычисления: {field}")
            if not isinstance(code, str):
                raise ValueError(f"Код поля {field} должен быть строкой")
            if code.strip():
                result[field] = code.strip()
        return result

    columns = codes(value.get("columns", {}))
    cells = value.get("cells", {})
    if not isinstance(cells, dict):
        raise ValueError("Правила ячеек должны быть объектом _id: правила")
    # Старое поле mode игнорируется: сохранённые формулы всегда вычисляются.
    result = {"key_field": key_field, "columns": columns, "cells": {
        str(row_id): rules for row_id, items in cells.items()
        if (rules := codes(items))
    }}
    result["revision"] = hashlib.sha256(json.dumps(
        {"key_field": result["key_field"], "columns": result["columns"], "cells": result["cells"]},
        sort_keys=True, ensure_ascii=False,
    ).encode("utf-8")).hexdigest()
    return result


def configure_calculations(configuration, rules, calculation_id):
    """Добавляет вычисляемое отображение, сохраняя стандартные форматтеры."""
    native = configuration["configuration"]
    native["sprCalculations"] = deepcopy(rules)
    native["sprCalculationId"] = calculation_id
    overrides = {item["field"]: dict(item) for item in native.get("columns", [])}
    for field in configuration["order"]:
        if field in {"_id", "_index", "index"}:
            continue
        # Виртуальные кнопки отчёта не содержат вычисляемых значений.
        # Обёртка формул перекрывает их собственный formatter.
        if native.get("columnTypes", {}).get(field) in {"bt_json", "bt_tables"}:
            continue
        column = overrides.setdefault(field, {"field": field})
        formatter = column.get("formatter", configuration["formatters"].get(field, "plaintext"))
        if isinstance(formatter, dict):
            base_params = {key: val for key, val in formatter.items() if key != "type"}
            formatter = formatter.get("type", "plaintext")
        else:
            base_params = column.get("formatterParams", {})
        # При включённых вычислениях разворачиваем оболочку tab: расчёт должен
        # сохранить исходный формат (например, денежный), а отступ применит сам.
        if isinstance(base_params, dict) and "tab" in base_params:
            tab = base_params["tab"]
            formatter = base_params.get("baseFormatter", formatter)
            base_params = base_params.get("baseParams", {})
        else:
            tab = column.get("tab")
        column["formatter"] = pn.io.JSCode(CALCULATION_FORMATTER)
        formatter_params = {"baseFormatter": formatter, "baseParams": base_params}
        if tab is not None:
            formatter_params["tab"] = tab
        column["formatterParams"] = formatter_params
        column["sorterParams"] = {
            "baseSorter": column.get("sorter"),
            "baseParams": column.get("sorterParams", {}),
        }
        column["sorter"] = pn.io.JSCode(CALCULATION_SORTER)
        column["headerFilterFunc"] = "sprCalculation"
        column["headerFilterFuncParams"] = {
            "calculationId": calculation_id,
            "field": field,
            "exact": native.get("columnTypes", {}).get(field) in {"число", "boolean"},
        }
    native["columns"] = list(overrides.values())
    return configuration


def save_calculated_values(collection, rows, *, version_metadata=None):
    """Записывает результаты вычислений в существующие строки."""
    if callable(getattr(type(collection), "save_calculated_values", None)):
        return collection.save_calculated_values(rows, version_metadata=version_metadata)
    changed_rows = [row for row in rows if row["values"]]
    if not changed_rows:
        return 0
    row_ids = [row["id"] for row in changed_rows]
    documents = list(collection.find(
        {"$expr": {"$in": [{"$toString": "$_id"}, row_ids]}}, {"_id": 1},
    ))
    native_ids = {str(document["_id"]): document["_id"] for document in documents}
    if len(native_ids) != len(documents) or set(native_ids) != set(row_ids):
        raise ValueError("Не все документы найдены однозначно. Обновите таблицу и повторите пересчёт.")
    operations = []
    for row in changed_rows:
        if any(field in {"_id", "_index", "index"} or "." in field or field.startswith("$")
               for field in row["values"]):
            raise ValueError("Недопустимое имя поля для сохранения результата")
        operations.append(UpdateOne(
            {"_id": native_ids[row["id"]]}, {"$set": row["values"]}, upsert=False,
        ))
    result = collection.bulk_write(operations)
    if result.matched_count != len(operations):
        raise ValueError("Часть документов изменилась или была удалена. Обновите таблицу.")
    return result.matched_count


def create_calculation_controls(table, settings_collection, collection,
                                document_id, fields, rules, is_admin, on_saved=None,
                                can_persist=None,
                                allow_duplicate_key_values=False):
    """Редактор с предпросмотром и явным сохранением рассчитанных значений."""
    editable_fields = [field for field in fields if field not in {"_id", "_index", "index"}]
    rules = normalize_calculations(rules, fields)
    state = {"rules": deepcopy(rules), "draft_rules": deepcopy(rules),
             "loading": False, "pending": None}
    button = pmui.IconButton(icon="functions", description="Вычисления JavaScript",
                             visible=is_admin, width=40, height=40,
                             margin=(0, 0, 0, 0), sizing_mode="fixed")
    scope = pn.widgets.Select(name="Правило для", options=["Колонки", "Ячейки"], width=140)
    field_input = pn.widgets.Select(name="Колонка", options=editable_fields, sizing_mode="stretch_width")
    key_fields = [field for field in fields if field not in {"_index", "index"}]
    key_field_input = pn.widgets.Select(
        name="Идентификатор строк", options=key_fields,
        value=rules["key_field"], sizing_mode="stretch_width",
    )
    row_input = pn.widgets.Select(name="Запись", options={}, visible=False, sizing_mode="stretch_width")
    editor = pn.widgets.CodeEditor(name="JavaScript", language="javascript", height=230,
                                   sizing_mode="stretch_width", disabled=not editable_fields)
    feedback = pn.pane.Markdown("Введите код и нажмите «Применить и Сохранить».")
    save = pmui.Button(label="Применить и Сохранить", icon="save")
    clear = pmui.Button(label="Очистить", icon="delete_outline")
    recalculate = pmui.Button(label="Пересчитать и сохранить в БД", icon="calculate")
    close = pmui.Button(label="Закрыть")
    bridge = pn.widgets.TextAreaInput(value="", visible=False, max_length=10_000_000)
    output = pn.widgets.TextAreaInput(value="", visible=False, max_length=10_000_000)
    bridge.jscallback(args={
        "calculation_id": table._configuration.get("sprCalculationId", ""),
        "output": output,
    }, value="""
        if (!cb_obj.value) return;
        const request = JSON.parse(cb_obj.value);
        // Таблица может появиться в документе позже поля с правилами.
        const target = cb_obj.document.roots().flatMap(root => [...root.references()])
            .find(model => model.configuration?.sprCalculationId === calculation_id);
        if (!target) return;
        target.configuration.sprCalculations = request.rules;
        window.dispatchEvent(new CustomEvent('table-calculations', {
            detail: {...request, id: calculation_id, output},
        }));
    """)

    def publish(action="preview", token=None):
        normalized = normalize_calculations(state["rules"], fields)
        state["rules"] = normalized
        table._configuration["sprCalculations"] = deepcopy(normalized)
        bridge.value = json.dumps({"rules": normalized,
                                   "action": action, "token": token, "nonce": uuid4().hex},
                                  ensure_ascii=False)

    def load_editor(event=None):
        state["loading"] = True
        try:
            row_input.visible = scope.value == "Ячейки"
            mapping = (state["draft_rules"]["cells"].get(row_input.value, {})
                       if row_input.visible else state["draft_rules"]["columns"])
            editor.value = mapping.get(field_input.value, "")
            editor.disabled = not editable_fields or (row_input.visible and not row_input.value)
        finally:
            state["loading"] = False

    def row_key(value):
        is_missing = value is None or (
            not isinstance(value, (list, tuple, dict, set)) and bool(pd.isna(value))
        )
        if is_missing or str(value).strip() == "":
            raise ValueError("Идентификатор строки не может быть пустым")
        return str(value)

    def validate_key_field(field):
        if field not in table.value:
            raise ValueError("Выбранный идентификатор отсутствует в таблице")
        keys = [row_key(value) for value in table.value[field]]
        if not allow_duplicate_key_values and len(keys) != len(set(keys)):
            raise ValueError("Значения идентификатора должны быть уникальными")

    def change_key_field(event):
        if state["loading"] or event.new == state["draft_rules"]["key_field"]:
            return
        old_field = state["draft_rules"]["key_field"]
        try:
            validate_key_field(event.new)
            converted = {}
            for _, row in table.value.iterrows():
                old_key = row_key(row[old_field])
                if old_key in state["draft_rules"]["cells"]:
                    new_key = row_key(row[event.new])
                    if new_key in converted:
                        raise ValueError("Несколько формул соответствуют одному идентификатору")
                    converted[new_key] = state["draft_rules"]["cells"][old_key]
            if len(converted) != len(state["draft_rules"]["cells"]):
                raise ValueError("Не удалось перенести формулы: часть строк не загружена")
            state["draft_rules"]["key_field"] = event.new
            state["draft_rules"]["cells"] = converted
            feedback.object = "Идентификатор изменён; привязки формул перенесены. Сохраните правила."
            reload_results()
        except ValueError as error:
            state["loading"] = True
            try:
                key_field_input.value = old_field
            finally:
                state["loading"] = False
            feedback.object = f"Не удалось сменить идентификатор: {error}"

    def edit_code(event):
        if state["loading"] or not is_admin or not field_input.value:
            return
        row_id = row_input.value
        if scope.value == "Ячейки" and not row_id:
            return
        mapping = (state["draft_rules"]["cells"].setdefault(row_id, {})
                   if scope.value == "Ячейки" else state["draft_rules"]["columns"])
        if event.new.strip():
            mapping[field_input.value] = event.new
        else:
            mapping.pop(field_input.value, None)
        feedback.object = "Код изменён. Нажмите «Применить и Сохранить», чтобы увидеть результат."

    def apply_and_save_rules(event=None):
        if not is_admin:
            return False
        try:
            if not table.value.empty:
                validate_key_field(state["draft_rules"]["key_field"])
            normalized = normalize_calculations(state["draft_rules"], fields)
            if callable(getattr(type(settings_collection), "save_calculation_rules", None)):
                settings_collection.save_calculation_rules(document_id, normalized)
            else:
                settings_collection.update_one({"_id": document_id},
                    {"$set": {"javascript": normalized}}, upsert=True)
            state["rules"] = deepcopy(normalized)
            state["draft_rules"] = deepcopy(normalized)
            publish()
            feedback.object = "Правила применены и сохранены. Ошибки JS показаны в ячейках; подробности — при наведении."
            return True
        except (PyMongoError, PostgresError, PoolClosed, PoolTimeout, ValueError) as error:
            feedback.object = f"Не удалось сохранить правила: {error}"
            return False

    def clear_formula(event=None):
        if not is_admin or not field_input.value:
            return
        row_id = row_input.value
        if scope.value == "Ячейки" and not row_id:
            return
        if scope.value == "Ячейки":
            mapping = state["draft_rules"]["cells"].get(row_id, {})
            mapping.pop(field_input.value, None)
            if not mapping:
                state["draft_rules"]["cells"].pop(row_id, None)
        else:
            state["draft_rules"]["columns"].pop(field_input.value, None)
        state["loading"] = True
        try:
            editor.value = ""
        finally:
            state["loading"] = False
        if apply_and_save_rules():
            feedback.object = "Формула удалена, сохранена и очищена в таблице."

    def reload_results(event=None):
        fields[:] = list(table.value.columns)
        editable_fields[:] = [field for field in fields if field not in {"_id", "_index", "index"}]
        for key in ("rules", "draft_rules"):
            current = state[key]
            current["columns"] = {field: code for field, code in current["columns"].items()
                                  if field in editable_fields}
            current["cells"] = {row_id: {field: code for field, code in mapping.items()
                                       if field in editable_fields}
                                for row_id, mapping in current["cells"].items()}
        field_input.options = list(editable_fields)
        key_fields[:] = [field for field in fields if field not in {"_index", "index"}]
        key_field_input.options = key_fields
        key_field = state["draft_rules"]["key_field"]
        if key_field not in key_fields:
            key_field = "_id"
            state["draft_rules"]["key_field"] = key_field
        if key_field_input.value != key_field:
            key_field_input.value = key_field
        previous = row_input.value
        display_map = table._configuration.get("displayMaps", {}).get(key_field, {})
        records = []
        for value in table.value[key_field]:
            try:
                identifier = row_key(value)
            except ValueError:
                continue
            # Таблица показывает lookup-поля по их наименованию, но DataFrame
            # хранит исходный ID. В списке записей используем то же понятное
            # представление поля, выбранного как идентификатор.
            label = str(display_map.get(identifier, identifier))
            records.append((label, identifier))
        label_counts = Counter(label for label, _ in records)
        options = {}
        for label, identifier in records:
            if label_counts[label] > 1:
                label = f"{label} · {identifier}"
            options[label] = identifier
        row_input.options = options
        row_input.value = previous if previous in options.values() else (next(iter(options.values()), None))
        recalculate.disabled = table.value.empty or not editable_fields
        load_editor()
        if state["rules"] != table._configuration.get("sprCalculations"):
            publish()

    def persistence_allowed():
        return True if can_persist is None else bool(can_persist())

    def request_calculation(event=None, automatic=False):
        if table.value.empty or (not automatic and not is_admin):
            return
        if not persistence_allowed():
            feedback.object = "Сохраните отчёт, чтобы записывать результаты формул в БД."
            return
        if not automatic and not apply_and_save_rules():
            return
        token = uuid4().hex
        state["pending"] = {"token": token, "rules": deepcopy(state["rules"]),
                            "frame": table.value.copy(deep=True),
                            "save_version": not automatic}
        feedback.object = "Вычисляем загруженные строки в браузере…"
        publish("calculate", token)

    def receive_calculation(event):
        pending = state["pending"]
        if not pending:
            return
        try:
            response = json.loads(event.new)
            if response.get("token") != pending["token"]:
                return
            state["pending"] = None
            if not persistence_allowed():
                return
            if response.get("errors"):
                raise ValueError("; ".join(response["errors"][:5]))
            if (state["rules"] != pending["rules"] or
                    not table.value.equals(pending["frame"])):
                raise ValueError("Данные или правила изменились. Повторите пересчёт.")
            expected_ids = set(pending["frame"]["_id"].astype(str))
            rows = response["rows"]
            if len(rows) != len(expected_ids) or {row["id"] for row in rows} != expected_ids:
                raise ValueError("Браузер вернул неполный набор строк")
            for row in rows:
                source = pending["frame"].loc[
                    pending["frame"]["_id"].astype(str) == row["id"]
                ].iloc[0]
                rule_key = row_key(source[state["rules"]["key_field"]])
                expected_fields = (set(state["rules"]["columns"]) |
                                   set(state["rules"]["cells"].get(rule_key, {})))
                if set(row["values"]) != expected_fields:
                    raise ValueError("Браузер вернул неверный набор вычисляемых полей")
            version_metadata = None
            if pending.get("save_version") and callable(
                    getattr(type(collection), "save_calculated_values", None)):
                version_metadata = {
                    "actor_id": getattr(settings_collection, "actor_id", None),
                    "description": f"Пересчитаны и сохранены формулы JavaScript: {document_id}",
                }
            saved_count = save_calculated_values(
                collection, rows, version_metadata=version_metadata)
            if on_saved is not None:
                on_saved()
            feedback.object = (
                f"Результаты записаны в {collection.name}: обновлено документов — {saved_count}."
                + (" Версия настроек формул сохранена." if version_metadata is not None else "")
            )
        except (PyMongoError, PostgresError, PoolClosed, PoolTimeout,
                ValueError, TypeError, KeyError) as error:
            feedback.object = f"Пересчёт не сохранён или сохранён не полностью: {error}"

    content = pn.Column(
        pn.pane.Markdown("### Вычисления JavaScript"),
        pn.Row(scope, field_input, sizing_mode="stretch_width"), key_field_input, row_input,
        pn.pane.Markdown(
            "Выражение: `type + name` или код: `return Number(type) * 2;`. "
            "Доступны `row.name`, `source.name` (исходное значение) и `value` "
            "(исходное значение текущей ячейки). `rows` — массив исходных значений "
            "всех загруженных строк, включая другие страницы пагинации. "
            "Пример: `rows.filter(r => r.gruppa === 'id группы').map(r => r._sid)`. "
            "`computedRows` — те же загруженные строки с результатами формул: "
            "`computedRows.find(r => r._sid === 'id строки')?.summ ?? 0`. "
            "Зависимости между строками вычисляются автоматически; циклические ссылки вызывают ошибку. "
            "Код ячейки важнее кода колонки. "
            "Пустой код ячейки возвращает правило колонки."
        ), editor, save, clear, feedback,
        recalculate,
        pn.pane.Markdown(
            "Версии настроек сохраняют правила JavaScript. Рассчитанные значения "
            "в строках таблицы в эти версии не входят."
        ),
        close, sizing_mode="stretch_width",
    )
    drawer = create_filter_drawer(content, button, variant="persistent")
    drawer.sizing_mode = "stretch_height"
    drawer.sx = {"position": "absolute", "top": 0, "right": 0, "bottom": 0, "height": "100%"}
    drawer.stylesheets = [
        *drawer.stylesheets,
        """:host {position: relative !important; flex: 0 0 auto !important;
            min-width: 0 !important;
            height: 100% !important;}""",
    ]
    close.on_click(lambda event: setattr(drawer, "open", False))
    key_field_input.param.watch(change_key_field, "value")
    save.on_click(apply_and_save_rules)
    clear.on_click(clear_formula)
    recalculate.on_click(request_calculation)
    scope.param.watch(load_editor, "value")
    field_input.param.watch(load_editor, "value")
    row_input.param.watch(load_editor, "value")
    editor.param.watch(edit_code, "value_input")
    output.param.watch(receive_calculation, "value")
    table.param.watch(reload_results, "value")

    def select_cell(event):
        if not is_admin or not drawer.open or not content.visible or event.column not in editable_fields:
            return
        # Tabulator передаёт позицию строки, а не её индекс pandas. Индекс
        # может отличаться после stream/reconcile, поэтому loc() выбирал
        # соседнюю запись в отчёте.
        try:
            row_position = int(event.row)
        except (TypeError, ValueError):
            return
        if 0 <= row_position < len(table.value):
            scope.value = "Ячейки"
            field_input.value = event.column
            row_input.value = row_key(table.value.iloc[
                row_position
            ][state["draft_rules"]["key_field"]])
    table.on_click(select_cell)
    reload_results()
    return {"button": button, "clear": clear, "scope": scope, "drawer": drawer, "bridge": bridge, "output": output,
            "state": state, "publish": publish,
            "calculate": lambda: request_calculation(automatic=True),
            "open": lambda: show_drawer_content(drawer, content, RIGHT_DRAWER_WIDTH)}


def create_table(
    frame,
    settings,
    database=None,
    page_size=DEFAULT_TABLE_PAGE_SIZE,
    row_formatting=None,
    calculations=None,
):
    """Создаёт отключённый для редактирования Tabulator с заданными параметрами."""
    table_configuration = build_table_configuration(settings, database)
    if calculations is not None:
        configure_calculations(table_configuration, calculations, uuid4().hex)
    ordered_frame = order_dataframe_columns(frame, settings)
    table = pn.widgets.Tabulator(
        ordered_frame,
        theme="materialize",
        disabled=True,
        show_index=True,
        hidden_columns=table_configuration["hidden_columns"],
        titles=table_configuration["titles"],
        widths=table_configuration["widths"],
        header_filters=table_configuration["header_filters"],
        sorters=table_configuration["sorters"],
        header_align=table_configuration["header_align"],
        text_align=table_configuration["text_align"],
        formatters=table_configuration["formatters"],
        selectable=True,
        pagination="local",
        page_size=normalize_table_page_size(page_size),
        initial_page_size=normalize_table_page_size(page_size),
        layout="fit_data_stretch",
        sizing_mode="stretch_both",
        min_height=420,
        configuration=table_configuration["configuration"],
        stylesheets=[
            COMPACT_TABULATOR_STYLESHEET,
            TABLE_STYLESHEET,
            ":host .tabulator {font-size: 13px; border: 0;}",
            ":host .tabulator-header {font-weight: 600;}",
            """
            :host .tabulator-tableholder {
                /* Tabulator preserves scrolling after a data refresh, but
                   overlay scrollbars may hide their tracks until the pointer
                   moves over the table. Reserve the gutter and render a
                   stable thumb so both axes stay discoverable. */
                scrollbar-gutter: stable;
                scrollbar-color: #9e9e9e #f1f1f1;
            }
            :host .tabulator-tableholder::-webkit-scrollbar {
                width: 12px;
                height: 12px;
            }
            :host .tabulator-tableholder::-webkit-scrollbar-track {
                background: #f1f1f1;
            }
            :host .tabulator-tableholder::-webkit-scrollbar-thumb {
                background: #9e9e9e;
                border: 2px solid #f1f1f1;
                border-radius: 6px;
            }
            :host .tabulator-tableholder::-webkit-scrollbar-thumb:hover {
                background: #757575;
            }
            """,
        ],
    )
    apply_table_formatting(table, settings, row_formatting)
    return table


def create_table_workspace(table, filter_drawer, initial_loading=False):
    """Добавляет таблицу в документ после подготовки первых строк и их оформления."""
    content = pn.pane.Markdown("Загрузка данных…", sizing_mode="stretch_both") if initial_loading else table
    workspace = pmui.Row(
        content,
        filter_drawer,
        sizing_mode="stretch_both",
        styles={"flex": "1 1 0", "min-height": "0", "overflow": "hidden"},
    )

    def show_table():
        if workspace[0] is not table:
            workspace[0] = table

    return workspace, show_table


def set_table_header_filters(table, enabled, settings=None):
    """Показывает или скрывает встроенные фильтры в заголовках Tabulator."""
    if enabled and settings is not None:
        display_maps = table._configuration.get("displayMaps", {})
        table.header_filters = build_header_filters(settings, display_maps)
    else:
        table.header_filters = bool(enabled)
    # header_filters не синхронизируется с Bokeh-моделью напрямую в Panel 1.9.
    # Триггер конфигурационного параметра пересобирает колонки без замены виджета.
    table.param.trigger("sortable")


def update_tabulator_configuration(table, configuration):
    """Сохраняет нативную конфигурацию для штатного обновления Tabulator."""
    table._configuration = configuration


def apply_table_settings(
    table,
    frame,
    settings,
    database=None,
    table_configuration=None,
):
    """Применяет новую конфигурацию колонок без пересоздания виджета таблицы."""
    configuration = table_configuration or build_table_configuration(
        settings,
        database,
    )
    if "sprCalculationId" in table._configuration:
        configure_calculations(
            configuration, table._configuration["sprCalculations"],
            table._configuration["sprCalculationId"],
        )
    ordered_frame = order_dataframe_columns(frame, settings)
    update_tabulator_configuration(
        table,
        configuration["configuration"],
    )
    table.param.update(
        titles=configuration["titles"],
        widths=configuration["widths"],
        hidden_columns=configuration["hidden_columns"],
        header_filters=configuration["header_filters"],
        sorters=configuration["sorters"],
        header_align=configuration["header_align"],
        text_align=configuration["text_align"],
        formatters=configuration["formatters"],
    )
    # Обновление публичного параметра заставляет Panel самостоятельно
    # пересобрать model.configuration под document lock.
    table.param.trigger("formatters")
    table.value = ordered_frame
    apply_table_formatting(table, settings)
    return ordered_frame


def values_equal(left, right):
    """Безопасно сравнивает обычные значения и пропуски pandas."""
    if left is right:
        return True
    try:
        if pd.isna(left) and pd.isna(right):
            return True
    except (TypeError, ValueError):
        pass
    try:
        return bool(left == right)
    except (TypeError, ValueError):
        return False


def dataframe_patches(old_frame, new_frame):
    """Вычисляет изменения отдельных ячеек для существующих строк по `_id`."""
    old_positions = {
        str(row_id): position for position, row_id in enumerate(old_frame["_id"])
    }
    new_positions = {
        str(row_id): position for position, row_id in enumerate(new_frame["_id"])
    }
    common_ids = [row_id for row_id in old_positions if row_id in new_positions]
    old_values = old_frame.to_numpy(dtype=object, copy=False)
    new_values = new_frame.to_numpy(dtype=object, copy=False)
    patches = {}
    for column_index, column in enumerate(old_frame.columns):
        if column == "_id":
            continue
        changes = []
        for row_id in common_ids:
            old_position = old_positions[row_id]
            new_position = new_positions[row_id]
            old_value = old_values[old_position, column_index]
            new_value = new_values[new_position, column_index]
            if not values_equal(old_value, new_value):
                changes.append((old_position, new_value))
        if changes:
            patches[column] = changes
    return patches


def plan_table_reconciliation(old_frame, new_frame):
    """Вычисляет изменения без обращения к Panel-виджету."""
    if list(old_frame.columns) != list(new_frame.columns):
        return {"mode": "replace", "cells": 0, "inserted": 0, "deleted": 0,
                "patches": {}, "inserted_frame": None}

    if old_frame.equals(new_frame):
        return {"mode": "unchanged", "cells": 0, "inserted": 0, "deleted": 0,
                "patches": {}, "inserted_frame": None}

    old_ids = set(old_frame["_id"].astype(str))
    new_ids = set(new_frame["_id"].astype(str))
    deleted_ids = old_ids - new_ids
    inserted_ids = new_ids - old_ids
    if deleted_ids:
        return {
            "mode": "replace",
            "cells": 0,
            "inserted": len(inserted_ids),
            "deleted": len(deleted_ids),
            "patches": {},
            "inserted_frame": None,
        }

    patches = dataframe_patches(old_frame, new_frame)
    # Panel Tabulator трактует словарь в патче как индексируемую Series.
    if any(isinstance(value, dict) for changes in patches.values()
           for _, value in changes):
        return {"mode": "replace", "cells": 0, "inserted": len(inserted_ids),
                "deleted": 0, "patches": {}, "inserted_frame": None}

    inserted_frame = None
    if inserted_ids:
        inserted_frame = new_frame[
            new_frame["_id"].astype(str).isin(inserted_ids)
        ].reset_index(drop=True)
    return {
        "mode": "patch" if patches or inserted_ids else "unchanged",
        "cells": sum(len(values) for values in patches.values()),
        "inserted": len(inserted_ids),
        "deleted": 0,
        "patches": patches,
        "inserted_frame": inserted_frame,
    }


def apply_table_reconciliation(table, new_frame, plan):
    """Применяет готовый план к Tabulator только в потоке документа."""
    if plan["mode"] == "replace":
        table.value = new_frame
    elif plan["mode"] == "patch":
        if plan["patches"]:
            table.patch(plan["patches"], as_index=False)
        if plan["inserted_frame"] is not None:
            table.stream(plan["inserted_frame"], reset_index=True)
    return {key: plan[key] for key in ("mode", "cells", "inserted", "deleted")}


def reconcile_table(table, old_frame, new_frame):
    """Точечно обновляет ячейки и новые строки либо заменяет таблицу при удалении."""
    plan = plan_table_reconciliation(old_frame, new_frame)
    return apply_table_reconciliation(table, new_frame, plan)


def prepare_table_sync(collection, query, schema_columns, load_mode, settings,
                       old_frame, normalize_frame=None):
    """Загружает и сравнивает данные вне основного цикла сервера."""
    new_frame = fetch_dataframe(
        collection, query, schema_columns, load_mode=load_mode,
    )
    new_frame = order_dataframe_columns(new_frame, settings)
    if normalize_frame is not None:
        new_frame = normalize_frame(new_frame, settings)
    return new_frame, plan_table_reconciliation(old_frame, new_frame)


def status_markdown(
    row_count,
    message="Синхронизация активна",
    error=False,
    collection_name="Таблица",
):
    """Формирует статус для нижней панели; строки считает сама пагинация.

    row_count и collection_name сохранены для совместимости вызовов страниц.
    """
    icon = "🔴" if error else "🟢"
    return f"{icon} {message}"


def notify(message, level="info"):
    """Показывает уведомление Panel, если менеджер уведомлений доступен."""
    notifications = pn.state.notifications
    if notifications is not None:
        getattr(notifications, level)(message, duration=4000)


def filter_control_objects(definitions):
    """Преобразует определения фильтров в упорядоченный набор компонентов Panel."""
    objects = []
    for definition in definitions:
        if definition["type"] == "period":
            objects.append(definition["widgets"]["date"])
        elif definition["type"] == "date_range":
            widgets = definition["widgets"]
            objects.append(pn.Row(
                widgets["start"], widgets["end"], sizing_mode="stretch_width"
            ))
        elif definition["type"] in {"amount", "text"}:
            widget_name = "amount" if definition["type"] == "amount" else "text"
            objects.append(definition["widgets"][widget_name])
        else:
            objects.append(definition["widgets"]["value"])
        control = objects[-1]
        margin = control.margin
        if isinstance(margin, tuple) and len(margin) == 4:
            control.margin = (6, margin[1], 6, margin[3])
        elif isinstance(margin, tuple) and len(margin) == 2:
            control.margin = (6, margin[1])
        else:
            control.margin = (6, margin)
    return objects


def spec_description(spec):
    """Возвращает краткое Markdown-описание настройки фильтра."""
    title = spec.get("title", spec["field"])
    field = f" (`{spec['field']}`)" if title != spec["field"] else ""
    if spec["type"] == "period":
        views = ", ".join(spec.get("calendar_views", DEFAULT_CALENDAR_VIEWS))
        current = "; текущая дата" if spec.get("current_date", False) else ""
        return f"**{title}**{field} — дата ({views}){current}"
    if spec["type"] == "date_range":
        views = ", ".join(spec.get("calendar_views", DEFAULT_CALENDAR_VIEWS))
        return f"**{title}**{field} — интервал дат ({views})"
    if spec["type"] == "amount":
        return f"**{title}**{field} — сумма"
    if spec["type"] == "text":
        match = (
            "точное совпадение"
            if spec.get("exact", False)
            else "частичное совпадение"
        )
        return f"**{title}**{field} — текст, {match}"
    if spec["type"] == "bool":
        return f"**{title}**{field} — логическое значение"
    selection = (
        "несколько значений" if spec.get("multiple", False) else "одно значение"
    )
    return (
        f"**{title}**{field} — `{lookup_references_label(spec['collection'])}`; "
        f"{selection}"
    )


def create_settings_row(spec, index, remove_callback):
    """Создаёт строку описания фильтра с кнопкой удаления."""
    remove = pmui.Button(label="Удалить", color="error", variant="text", width=90)

    def handle_remove(event=None):
        """Передаёт индекс удаляемого фильтра внешнему обработчику."""
        remove_callback(index)

    remove.on_click(handle_remove)
    return pn.Row(
        pn.pane.Markdown(spec_description(spec), sizing_mode="stretch_width"),
        remove,
        sizing_mode="stretch_width",
    )


def create_filter_settings_panel(builder, configured_filters, save_button, cancel_button):
    """Собирает панель визуальной настройки фильтров из готовых компонентов."""
    return pn.Column(
        pn.pane.Markdown(
            "Выберите поле основной коллекции и тип фильтра. Настройка сохраняется "
            "в MongoDB и применяется после перезагрузки страницы."
        ),
        builder["type"],
        builder["field"],
        builder["lookup_help"],
        builder["lookup_collection"],
        builder["lookup_id"],
        builder["lookup_name"],
        builder["add"],
        pn.layout.Divider(),
        pn.pane.Markdown("### Настроенные фильтры"),
        configured_filters,
        pn.Row(cancel_button, save_button, sizing_mode="stretch_width"),
        sizing_mode="stretch_width",
    )



class TableSettingsJSONEditor(pn.widgets.JSONEditor):
    """Accept the empty selection sent by Panel's JSON editor in view mode."""

    selection = param.List(default=[], item_type=(str, type(None)))


def create_table_settings_components(
    table_settings,
    filter_specs,
    load_mode=LOAD_MODE_FILTERED,
    page_size=DEFAULT_TABLE_PAGE_SIZE,
):
    """Создаёт кнопку и Dialog редактора параметров таблицы и фильтров."""
    button = pmui.IconButton(
        icon="settings",
        description="Параметры таблицы и фильтров",
        margin=(0, 0, 0, 0),
        width=40,
        height=40,
        sizing_mode="fixed",
    )
    mode = pmui.Select(
        label="Выбор режима",
        options=["Просмотр", "Редактор Json", "Редактор txt"],
        value="Просмотр",
        variant="standard",
        width=180,
    )
    load_mode_select = pmui.Select(
        label="Загрузка данных",
        options=LOAD_MODE_OPTIONS,
        value=normalize_load_mode(load_mode),
        variant="standard",
        width=260,
    )
    page_size_input = pmui.IntInput(
        label="Количество строк на странице",
        value=normalize_table_page_size(page_size),
        step=100,
        variant="standard",
        width=260,
    )
    editor = TableSettingsJSONEditor(
        value={
            "columns": [dict(item) for item in table_settings],
            "filters": [dict(item) for item in filter_specs],
            "row_formatting": [],
        },
        schema=UI_SETTINGS_SCHEMA,
        mode="view",
        height=560,
        sizing_mode="stretch_width",
    )
    save_button = pmui.Button(label="Применить")
    close_button = pmui.Button(label="Закрыть")
    dialog = pmui.Dialog(
        pn.Column(
            pn.Row(
                editor,
                pn.Column(
                    mode,
                    load_mode_select,
                    page_size_input,
                    width=280,
                    sizing_mode="fixed",
                ),
                sizing_mode="stretch_width",
            ),
            pn.Row(
                pn.Spacer(sizing_mode="stretch_width"),
                save_button,
                close_button,
                sizing_mode="stretch_width",
            ),
            sizing_mode="stretch_width",
        ),
        title="Параметры таблицы и фильтров",
        open=False,
        show_close_button=True,
        close_on_click=False,
        width_option="lg",
        sx={
            "& .MuiDialog-paper": {"height": 720, "maxHeight": 720},
            "& .MuiDialogContent-root": {"padding": 1},
        },
    )

    def close_dialog(event=None):
        dialog.open = False

    def update_mode(event):
        editor.mode = {
            "Просмотр": "view",
            "Редактор Json": "tree",
            "Редактор txt": "text",
        }[event.new]

    close_button.on_click(close_dialog)
    mode.param.watch(update_mode, "value")
    return {
        "button": button,
        "mode": mode,
        "load_mode": load_mode_select,
        "page_size": page_size_input,
        "editor": editor,
        "save_button": save_button,
        "close_button": close_button,
        "dialog": dialog,
    }


def create_filter_drawer(
    content,
    toggle_button,
    size=RIGHT_DRAWER_WIDTH,
    variant="temporary",
    inline=False,
    drawer=None,
):
    """Создаёт или использует правый Drawer для переключаемого содержимого."""
    content.visible = False
    if drawer is None:
        drawer = pmui.Drawer(
            content,
            anchor="right",
            variant=variant,
            inline=inline,
            size=size,
            open=False,
            scroll=True,
            sizing_mode="stretch_height",
        )
        def hide_drawer_contents(event):
            if not event.new:
                for item in drawer.objects:
                    item.visible = False

        drawer.param.watch(hide_drawer_contents, "open")
    elif not any(item is content for item in drawer.objects):
        drawer.objects = [*drawer.objects, content]

    if (isinstance(content, pn.Column) and content.objects
            and isinstance(content.objects[0], pn.pane.Markdown)
            and content.objects[0].object.lstrip().startswith("#")):
        heading = content.objects[0]
        close_button = pmui.IconButton(
            icon="close", description="Закрыть", width=40, height=40,
            margin=0, sizing_mode="fixed",
        )
        close_button.on_click(lambda event: setattr(drawer, "open", False))
        content[0] = pn.Row(
            heading, pn.Spacer(sizing_mode="stretch_width"), close_button,
            sizing_mode="stretch_width", align="center", margin=0,
        )

    def toggle_drawer(event=None):
        if drawer.open and content.visible:
            drawer.open = False
        else:
            show_drawer_content(drawer, content, size)

    toggle_button.on_click(toggle_drawer)
    return drawer


def show_drawer_content(drawer, content, size=RIGHT_DRAWER_WIDTH):
    """Показывает уже загруженную форму перед открытием общего Drawer."""
    for item in drawer.objects:
        item.visible = item is content
    drawer.param.update(size=size, open=True)


SUPPORTED_DATE_TOKENS_RE = re.compile(r"%(?:%|[dmyYHMSBbAaFRT])")

MONTHS_LONG = [
    "Январь", "Февраль", "Март", "Апрель",
    "Май", "Июнь", "Июль", "Август",
    "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
]
MONTHS_SHORT = [
    "Янв", "Фев", "Мар", "Апр", "Май", "Июн",
    "Июл", "Авг", "Сен", "Окт", "Ноя", "Дек",
]
WEEKDAYS_LONG = [
    "Понедельник", "Вторник", "Среда", "Четверг",
    "Пятница", "Суббота", "Воскресенье",
]
WEEKDAYS_SHORT = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]


# CalendarDate появился в Param давно, но fallback оставлен для совместимости
# со старыми окружениями, где мог использоваться только param.Date.
CalendarDateParameter = getattr(param, "CalendarDate", param.Date)


class RussianDatePicker(pn.reactive.ReactiveHTML):
    """Полностью локальный DatePicker для Panel с русской локализацией.

    Основное значение доступно через ``widget.value``:
    - datetime.date, если дата выбрана;
    - None, если дата очищена.

    ``date_format`` использует те же токены, что и ``make_date_formatter``.
    ``views`` задаёт доступные уровни навигации: year, month, day.
    ``enabled_dates`` ограничивает выбор датами в формате YYYY-MM-DD.
    Значение None оставляет доступными все даты.
    """

    value = CalendarDateParameter(default=None, allow_None=True)
    value_iso = param.String(default="", doc="Внутреннее ISO-значение YYYY-MM-DD")
    date_format = param.String(default=DEFAULT_DATE_FORMAT)
    views = param.ListSelector(
        default=DEFAULT_CALENDAR_VIEWS,
        objects=CALENDAR_VIEW_OPTIONS,
    )
    placeholder = param.String(default="Выберите дату")
    label = param.String(default="Дата")
    disabled = param.Boolean(default=False)
    enabled_dates = param.List(default=None, allow_None=True, item_type=str)

    _template = """
    <div id="picker" class="ru-date-picker">
      <div id="label_el" class="ru-date-label"></div>

      <div id="field_el" class="ru-date-field">
        <input
          id="input_el"
          class="ru-date-input"
          type="text"
          readonly
          autocomplete="off"
          onclick="${script('toggle')}"
        />

        <button
          id="clear_el"
          class="ru-date-icon-button ru-date-clear"
          type="button"
          title="Очистить дату"
          aria-label="Очистить дату"
          onclick="${script('clear')}"
        >×</button>

        <button
          id="calendar_el"
          class="ru-date-icon-button"
          type="button"
          title="Открыть календарь"
          aria-label="Открыть календарь"
          onclick="${script('toggle')}"
        >
          <svg viewBox="0 0 24 24" aria-hidden="true">
            <path d="M7 2v2H5a3 3 0 0 0-3 3v12a3 3 0 0 0 3 3h14a3 3 0 0 0 3-3V7a3 3 0 0 0-3-3h-2V2h-2v2H9V2H7Zm12 18H5a1 1 0 0 1-1-1v-9h16v9a1 1 0 0 1-1 1ZM5 6h2v2h2V6h6v2h2V6h2a1 1 0 0 1 1 1v1H4V7a1 1 0 0 1 1-1Z"/>
          </svg>
        </button>
      </div>

      <div id="popup_el" class="ru-date-popup" popover="manual">
        <div class="ru-date-nav">
          <button id="prev_el" class="ru-date-nav-button" type="button" onclick="${script('prev')}">‹</button>
          <button id="title_el" class="ru-date-title" type="button" onclick="${script('go_up')}"></button>
          <button id="next_el" class="ru-date-nav-button" type="button" onclick="${script('next')}">›</button>
        </div>

        <div id="weekdays_el" class="ru-date-weekdays"></div>
        <div id="grid_el" class="ru-date-grid"></div>

        <div class="ru-date-footer">
          <button
            id="close_popup_el"
            class="ru-date-close-popup"
            type="button"
            title="Закрыть календарь"
            aria-label="Закрыть календарь"
            onclick="${script('close_popup')}"
          >×</button>
        </div>
      </div>
    </div>
    """

    _stylesheets = ["""
    :host {
      position: relative !important;
      z-index: 10001 !important;
      overflow: visible !important;
    }

    .ru-date-picker {
      position: relative;
      width: 100%;
      box-sizing: border-box;
      font-family: Arial, Helvetica, sans-serif;
      color: #1f2937;
      overflow: visible;
    }

    .ru-date-label {
      min-height: 18px;
      margin: 0 0 5px 2px;
      font-size: 13px;
      line-height: 18px;
      font-weight: 600;
      color: #374151;
    }

    .ru-date-field {
      display: flex;
      align-items: center;
      width: 100%;
      height: 40px;
      box-sizing: border-box;
      border: 1px solid #b8c0cc;
      border-radius: 6px;
      background: #ffffff;
      transition: border-color .12s ease, box-shadow .12s ease;
    }

    .ru-date-field:focus-within {
      border-color: var(--design-primary-color, #2563eb);
      box-shadow: 0 0 0 2px color-mix(in srgb, var(--design-primary-color, #2563eb) 12%, transparent);
    }

    .ru-date-picker:focus-within .ru-date-label {
      color: var(--design-primary-color, #2563eb);
    }

    .ru-date-field.is-disabled {
      background: #f3f4f6;
      opacity: .72;
    }

    .ru-date-input {
      flex: 1 1 auto;
      min-width: 0;
      height: 100%;
      padding: 0 8px 0 12px;
      border: 0;
      outline: 0;
      background: transparent;
      color: #111827;
      font-size: 14px;
      cursor: pointer;
    }

    .ru-date-input::placeholder {
      color: #9ca3af;
    }

    .ru-date-input:disabled {
      cursor: not-allowed;
    }

    .ru-date-icon-button {
      flex: 0 0 36px;
      width: 36px;
      height: 36px;
      padding: 8px;
      border: 0;
      background: transparent;
      color: #4b5563;
      cursor: pointer;
      border-radius: 5px;
    }

    .ru-date-icon-button:hover:not(:disabled) {
      background: #f3f4f6;
    }

    .ru-date-icon-button:disabled {
      cursor: not-allowed;
    }

    .ru-date-icon-button svg {
      width: 18px;
      height: 18px;
      fill: currentColor;
    }

    .ru-date-clear {
      display: none;
      padding: 4px;
      font-size: 23px;
      line-height: 24px;
      font-weight: 300;
    }

    .ru-date-popup {
      /*
       * The picker is also used inside scrollable MUI dialogs.  An absolute
       * popup is clipped by the dialog content's overflow, regardless of its
       * z-index.  Fixed positioning makes the popup a viewport overlay while
       * its coordinates are set from the field's bounding rectangle in JS.
       */
      position: fixed;
      top: 0;
      left: 0;
      right: auto;
      bottom: auto;
      z-index: 1500;
      width: 320px;
      margin: 0;
      box-sizing: border-box;
      margin-top: 0;
      padding: 12px;
      border: 1px solid #d1d5db;
      border-radius: 8px;
      background: #ffffff;
      box-shadow: 0 8px 24px rgba(0, 0, 0, .14);
    }

    .ru-date-popup.open-upward {
      bottom: auto;
    }

    .ru-date-footer {
      display: flex;
      justify-content: center;
      align-items: center;
      margin-top: 8px;
      padding-top: 7px;
      border-top: 1px solid #eef0f3;
    }

    .ru-date-close-popup {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      width: 32px;
      height: 32px;
      padding: 0;
      border: 0;
      border-radius: 50%;
      background: transparent;
      color: #dc2626;
      font-size: 25px;
      line-height: 1;
      font-weight: 500;
      cursor: pointer;
      transition: background .12s ease, color .12s ease;
    }

    .ru-date-close-popup:hover {
      background: #fee2e2;
      color: #b91c1c;
    }

    .ru-date-close-popup:focus-visible {
      outline: 2px solid #ef4444;
      outline-offset: 2px;
    }

    .ru-date-nav {
      display: grid;
      grid-template-columns: 36px 1fr 36px;
      align-items: center;
      gap: 4px;
      margin-bottom: 8px;
    }

    .ru-date-nav-button,
    .ru-date-title {
      height: 36px;
      border: 0;
      border-radius: 6px;
      background: transparent;
      color: #1f2937;
      cursor: pointer;
    }

    .ru-date-nav-button {
      font-size: 25px;
      line-height: 30px;
    }

    .ru-date-title {
      padding: 0 6px;
      font-size: 14px;
      font-weight: 700;
    }

    .ru-date-nav-button:hover,
    .ru-date-title.can-go-up:hover {
      background: #f3f4f6;
    }

    .ru-date-title:not(.can-go-up) {
      cursor: default;
    }

    .ru-date-weekdays,
    .ru-date-grid.day-grid {
      display: grid;
      grid-template-columns: repeat(7, minmax(0, 1fr));
      gap: 3px;
    }

    .ru-date-weekdays {
      margin-bottom: 4px;
    }

    .ru-date-weekday {
      padding: 5px 0;
      text-align: center;
      font-size: 11px;
      font-weight: 700;
      color: #6b7280;
    }

    .ru-date-grid.month-grid {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 7px;
      padding: 8px 2px 4px;
    }

    .ru-date-grid.year-grid {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 7px;
      padding: 8px 2px 4px;
    }

    .ru-date-cell {
      border: 0;
      border-radius: 6px;
      background: transparent;
      color: #1f2937;
      cursor: pointer;
      transition: background .08s ease;
    }

    .ru-date-cell:hover {
      background: var(--app-secondary-hover, #eef2ff);
    }

    .ru-date-cell.day {
      height: 34px;
      min-width: 0;
      padding: 0;
      font-size: 13px;
    }

    .ru-date-cell.month,
    .ru-date-cell.year {
      min-height: 48px;
      padding: 8px 3px;
      font-size: 13px;
    }

    .ru-date-cell.weekend {
      color: #b42318;
    }

    .ru-date-cell.today {
      box-shadow: inset 0 0 0 1px var(--design-primary-color, #2563eb);
    }

    .ru-date-cell.selected {
      background: var(--design-primary-color, #2563eb);
      color: var(--design-primary-text-color, #fff);
      font-weight: 700;
    }

    .ru-date-cell.selected:hover {
      background: var(--app-secondary-hover, #eef2ff);
      color: #1f2937;
      box-shadow: inset 0 0 0 1px var(--design-primary-color, #2563eb);
    }

    .ru-date-cell:disabled,
    .ru-date-cell:disabled:hover,
    .ru-date-nav-button:disabled,
    .ru-date-nav-button:disabled:hover {
      color: #b8bec8;
      background: transparent;
      cursor: default;
      box-shadow: none;
    }

    .ru-date-empty {
      height: 34px;
    }
    """]

    _scripts = {
        "render": """
          state.monthsLong = [
            "Январь", "Февраль", "Март", "Апрель",
            "Май", "Июнь", "Июль", "Август",
            "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"
          ];
          state.monthsShort = [
            "Янв", "Фев", "Мар", "Апр", "Май", "Июн",
            "Июл", "Авг", "Сен", "Окт", "Ноя", "Дек"
          ];
          state.weekdaysLong = [
            "Воскресенье", "Понедельник", "Вторник", "Среда",
            "Четверг", "Пятница", "Суббота"
          ];
          state.weekdaysShort = ["Вс", "Пн", "Вт", "Ср", "Чт", "Пт", "Сб"];
          state.weekdaysMonday = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];

          state.isOpen = false;

          state.pad = (value) => String(value).padStart(2, "0");

          state.parseISO = (isoValue) => {
            if (!isoValue || typeof isoValue !== "string") return null;
            const match = /^(\\d{4})-(\\d{2})-(\\d{2})$/.exec(isoValue);
            if (!match) return null;

            const y = Number(match[1]);
            const m = Number(match[2]) - 1;
            const d = Number(match[3]);
            const result = new Date(y, m, d, 12, 0, 0, 0);

            if (
              result.getFullYear() !== y ||
              result.getMonth() !== m ||
              result.getDate() !== d
            ) return null;

            return result;
          };

          state.toISO = (y, m, d) => {
            return `${y}-${state.pad(m + 1)}-${state.pad(d)}`;
          };

          state.daysInMonth = (y, m) => new Date(y, m + 1, 0, 12).getDate();

          state.enabledDays = () => {
            if (data.enabled_dates === null) return null;
            return new Set(Array.isArray(data.enabled_dates) ? data.enabled_dates : []);
          };

          state.isEnabledDay = (isoValue) => {
            const enabled = state.enabledDays();
            return enabled === null || enabled.has(isoValue);
          };

          state.enabledDatesInYear = (year) => {
            const enabled = state.enabledDays();
            if (enabled === null) return null;
            return [...enabled].filter((day) => day.startsWith(`${year}-`)).sort();
          };

          state.enabledDatesInMonth = (year, month) => {
            const enabled = state.enabledDatesInYear(year);
            if (enabled === null) return null;
            const prefix = `${year}-${state.pad(month + 1)}-`;
            return enabled.filter((day) => day.startsWith(prefix));
          };

          state.adjacentPeriodOffset = (direction) => {
            const enabled = state.enabledDays();
            if (enabled === null) return direction;

            const current = state.currentView === "day"
              ? state.cursorYear * 12 + state.cursorMonth
              : state.currentView === "month" ? state.cursorYear : 0;
            const yearStart = state.cursorYear - 5;
            const offsets = [...enabled].map((day) => {
              const year = Number(day.slice(0, 4));
              if (state.currentView === "day") {
                return year * 12 + Number(day.slice(5, 7)) - 1 - current;
              }
              if (state.currentView === "month") return year - current;
              return Math.floor((year - yearStart) / 12);
            });
            const candidates = offsets.filter((offset) => direction * offset > 0);
            if (!candidates.length) return null;
            return direction < 0 ? Math.max(...candidates) : Math.min(...candidates);
          };

          state.baseDate = () => {
            const selected = state.parseISO(data.value_iso);
            if (selected) return selected;
            const enabled = state.enabledDays();
            if (enabled && enabled.size) {
              const latest = [...enabled].sort().at(-1);
              return state.parseISO(latest) || new Date();
            }
            return new Date();
          };

          state.availableViews = () => {
            const incoming = Array.isArray(data.views) ? data.views : [];
            const allowed = incoming.filter((item) => ["year", "month", "day"].includes(item));
            return allowed.length ? allowed : ["day"];
          };

          state.preferredView = () => {
            const allowed = state.availableViews();
            if (allowed.includes("day")) return "day";
            if (allowed.includes("month")) return "month";
            return "year";
          };

          state.resetCursor = () => {
            const base = state.baseDate();
            state.cursorYear = base.getFullYear();
            state.cursorMonth = base.getMonth();
            state.currentView = state.preferredView();
          };

          state.formatDate = (dateValue) => {
            if (!dateValue || isNaN(dateValue.getTime())) return "";

            let result = String(data.date_format || "");
            if (!/%(?:%|[dmyYHMSBbAaFRT])/.test(result)) {
              return state.toISO(
                dateValue.getFullYear(),
                dateValue.getMonth(),
                dateValue.getDate()
              );
            }

            result = result.replace(/%F/g, "%Y-%m-%d");
            result = result.replace(/%R/g, "%H:%M");
            result = result.replace(/%T/g, "%H:%M:%S");
            result = result.replace(/%%/g, "__PERCENT__");
            result = result
              .replace(/%d/g, state.pad(dateValue.getDate()))
              .replace(/%m/g, state.pad(dateValue.getMonth() + 1))
              .replace(/%Y/g, String(dateValue.getFullYear()))
              .replace(/%y/g, String(dateValue.getFullYear()).slice(-2))
              .replace(/%H/g, state.pad(dateValue.getHours()))
              .replace(/%M/g, state.pad(dateValue.getMinutes()))
              .replace(/%S/g, state.pad(dateValue.getSeconds()))
              .replace(/%B/g, state.monthsLong[dateValue.getMonth()])
              .replace(/%b/g, state.monthsShort[dateValue.getMonth()])
              .replace(/%A/g, state.weekdaysLong[dateValue.getDay()])
              .replace(/%a/g, state.weekdaysShort[dateValue.getDay()]);

            return result.replace(/__PERCENT__/g, "%");
          };

          state.renderField = () => {
            const selected = state.parseISO(data.value_iso);
            input_el.value = selected ? state.formatDate(selected) : "";
            input_el.placeholder = data.placeholder || "";
            label_el.textContent = data.label || "";

            clear_el.style.display = selected ? "block" : "none";

            const disabled = !!data.disabled;
            input_el.disabled = disabled;
            clear_el.disabled = disabled;
            calendar_el.disabled = disabled;
            field_el.classList.toggle("is-disabled", disabled);

            if (disabled && state.isOpen) state.closePopup();
          };

          state.canGoUp = () => {
            const allowed = state.availableViews();
            if (state.currentView === "day") {
              return allowed.includes("month") || allowed.includes("year");
            }
            if (state.currentView === "month") {
              return allowed.includes("year");
            }
            return false;
          };

          state.renderDayView = () => {
            weekdays_el.style.display = "grid";
            weekdays_el.innerHTML = state.weekdaysMonday
              .map((name) => `<div class="ru-date-weekday">${name}</div>`)
              .join("");

            grid_el.className = "ru-date-grid day-grid";
            grid_el.innerHTML = "";

            const y = state.cursorYear;
            const m = state.cursorMonth;
            const firstWeekday = (new Date(y, m, 1, 12).getDay() + 6) % 7;
            const monthDays = state.daysInMonth(y, m);
            const selected = state.parseISO(data.value_iso);
            const today = new Date();

            for (let i = 0; i < 42; i++) {
              const dayNumber = i - firstWeekday + 1;

              if (dayNumber < 1 || dayNumber > monthDays) {
                const empty = document.createElement("div");
                empty.className = "ru-date-empty";
                grid_el.appendChild(empty);
                continue;
              }

              const btn = document.createElement("button");
              btn.type = "button";
              btn.className = "ru-date-cell day";
              btn.textContent = String(dayNumber);
              const isoValue = state.toISO(y, m, dayNumber);
              btn.disabled = !state.isEnabledDay(isoValue);

              const weekday = (new Date(y, m, dayNumber, 12).getDay() + 6) % 7;
              if (weekday >= 5) btn.classList.add("weekend");

              if (
                today.getFullYear() === y &&
                today.getMonth() === m &&
                today.getDate() === dayNumber
              ) {
                btn.classList.add("today");
              }

              if (
                !btn.disabled && selected &&
                selected.getFullYear() === y &&
                selected.getMonth() === m &&
                selected.getDate() === dayNumber
              ) {
                btn.classList.add("selected");
              }

              if (!btn.disabled) {
                btn.addEventListener("click", () => {
                  data.value_iso = isoValue;
                  state.renderField();
                  state.renderCalendar();
                  state.closePopup();
                });
              }

              grid_el.appendChild(btn);
            }
          };

          state.commitYearMonth = (y, m) => {
            // Если режим day недоступен, берём первую разрешённую дату месяца.
            const enabled = state.enabledDatesInMonth(y, m);
            if (enabled !== null && !enabled.length) return;
            data.value_iso = enabled === null ? state.toISO(y, m, 1) : enabled[0];
            state.renderField();
            state.renderCalendar();
            state.closePopup();
          };

          state.commitYear = (y) => {
            // Для выбора года берём первую разрешённую дату этого года.
            const enabled = state.enabledDatesInYear(y);
            if (enabled !== null && !enabled.length) return;
            data.value_iso = enabled === null ? state.toISO(y, 0, 1) : enabled[0];
            state.renderField();
            state.renderCalendar();
            state.closePopup();
          };

          state.renderMonthView = () => {
            weekdays_el.style.display = "none";
            weekdays_el.innerHTML = "";
            grid_el.className = "ru-date-grid month-grid";
            grid_el.innerHTML = "";

            const selected = state.parseISO(data.value_iso);
            const allowed = state.availableViews();

            state.monthsShort.forEach((name, monthIndex) => {
              const btn = document.createElement("button");
              btn.type = "button";
              btn.className = "ru-date-cell month";
              btn.textContent = name;
              const enabled = state.enabledDatesInMonth(state.cursorYear, monthIndex);
              btn.disabled = enabled !== null && !enabled.length;

              if (
                !btn.disabled && selected &&
                selected.getFullYear() === state.cursorYear &&
                selected.getMonth() === monthIndex
              ) {
                btn.classList.add("selected");
              }

              if (!btn.disabled) {
                btn.addEventListener("click", () => {
                  state.cursorMonth = monthIndex;

                  if (allowed.includes("day")) {
                    state.currentView = "day";
                    state.renderCalendar();
                  } else {
                    state.commitYearMonth(state.cursorYear, monthIndex);
                  }
                });
              }

              grid_el.appendChild(btn);
            });
          };

          state.renderYearView = () => {
            weekdays_el.style.display = "none";
            weekdays_el.innerHTML = "";
            grid_el.className = "ru-date-grid year-grid";
            grid_el.innerHTML = "";

            const selected = state.parseISO(data.value_iso);
            const allowed = state.availableViews();
            state.yearStart = state.cursorYear - 5;

            for (let yearValue = state.yearStart; yearValue < state.yearStart + 12; yearValue++) {
              const btn = document.createElement("button");
              btn.type = "button";
              btn.className = "ru-date-cell year";
              btn.textContent = String(yearValue);
              const enabled = state.enabledDatesInYear(yearValue);
              btn.disabled = enabled !== null && !enabled.length;

              if (!btn.disabled && selected && selected.getFullYear() === yearValue) {
                btn.classList.add("selected");
              }

              if (!btn.disabled) {
                btn.addEventListener("click", () => {
                  state.cursorYear = yearValue;

                  if (allowed.includes("month")) {
                    state.currentView = "month";
                    state.renderCalendar();
                  } else if (allowed.includes("day")) {
                    state.currentView = "day";
                    state.renderCalendar();
                  } else {
                    state.commitYear(yearValue);
                  }
                });
              }

              grid_el.appendChild(btn);
            }
          };

          state.renderCalendar = () => {
            const allowed = state.availableViews();
            if (!allowed.includes(state.currentView)) {
              state.currentView = state.preferredView();
            }

            if (state.currentView === "day") {
              title_el.textContent = `${state.monthsLong[state.cursorMonth]} ${state.cursorYear}`;
              state.renderDayView();
            } else if (state.currentView === "month") {
              title_el.textContent = String(state.cursorYear);
              state.renderMonthView();
            } else {
              state.renderYearView();
              title_el.textContent = `${state.yearStart} – ${state.yearStart + 11}`;
            }

            title_el.classList.toggle("can-go-up", state.canGoUp());
            prev_el.disabled = state.adjacentPeriodOffset(-1) === null;
            next_el.disabled = state.adjacentPeriodOffset(1) === null;
          };

          state.openPopup = () => {
            if (data.disabled) return;
            state.resetCursor();
            state.renderCalendar();
            popup_el.classList.remove("open-upward");

            // Popover помещает календарь в top layer браузера. Поэтому
            // следующий фильтр, Drawer и другие stacking-context'ы Panel
            // не могут перекрыть открытый календарь.
            const supportsPopover = typeof popup_el.showPopover === "function";
            if (supportsPopover) popup_el.showPopover();
            else popup_el.style.display = "block";

            const pickerRect = picker.getBoundingClientRect();
            const popupHeight = popup_el.getBoundingClientRect().height;
            const spaceBelow = window.innerHeight - pickerRect.bottom - 8;
            const spaceAbove = pickerRect.top - 8;
            popup_el.style.left = `${pickerRect.left}px`;
            popup_el.style.width = `${pickerRect.width}px`;
            if (popupHeight > spaceBelow && spaceAbove > spaceBelow) {
              popup_el.classList.add("open-upward");
              popup_el.style.top = `${Math.max(8, pickerRect.top - popupHeight - 8)}px`;
            } else {
              popup_el.style.top = `${pickerRect.bottom + 8}px`;
            }

            state.isOpen = true;
          };

          state.closePopup = () => {
            if (typeof popup_el.hidePopover === "function") {
              if (popup_el.matches(":popover-open")) popup_el.hidePopover();
            } else {
              popup_el.style.display = "none";
            }
            popup_el.classList.remove("open-upward");
            state.isOpen = false;
          };

          // Закрываем календарь при щелчке вне всего виджета.
          // composedPath нужен в том числе для корректной работы внутри Shadow DOM.
          state.outsideClickHandler = (event) => {
            if (!picker.isConnected) {
              document.removeEventListener("pointerdown", state.outsideClickHandler, true);
              return;
            }
            if (!state.isOpen) return;

            const path = (typeof event.composedPath === "function")
              ? event.composedPath()
              : [];
            const clickedInside = path.includes(picker) || picker.contains(event.target);

            if (!clickedInside) state.closePopup();
          };
          document.addEventListener("pointerdown", state.outsideClickHandler, true);

          state.previous = () => {
            const offset = state.adjacentPeriodOffset(-1);
            if (offset === null) return;
            if (state.currentView === "day") {
              const nextMonth = new Date(state.cursorYear, state.cursorMonth + offset, 1, 12);
              state.cursorYear = nextMonth.getFullYear();
              state.cursorMonth = nextMonth.getMonth();
            } else if (state.currentView === "month") {
              state.cursorYear += offset;
            } else {
              state.cursorYear += offset * 12;
            }
            state.renderCalendar();
          };

          state.next = () => {
            const offset = state.adjacentPeriodOffset(1);
            if (offset === null) return;
            if (state.currentView === "day") {
              const nextMonth = new Date(state.cursorYear, state.cursorMonth + offset, 1, 12);
              state.cursorYear = nextMonth.getFullYear();
              state.cursorMonth = nextMonth.getMonth();
            } else if (state.currentView === "month") {
              state.cursorYear += offset;
            } else {
              state.cursorYear += offset * 12;
            }
            state.renderCalendar();
          };

          state.goUp = () => {
            const allowed = state.availableViews();

            if (state.currentView === "day") {
              if (allowed.includes("month")) state.currentView = "month";
              else if (allowed.includes("year")) state.currentView = "year";
            } else if (state.currentView === "month" && allowed.includes("year")) {
              state.currentView = "year";
            }

            state.renderCalendar();
          };

          state.resetCursor();
          state.renderField();
          state.renderCalendar();
          state.closePopup();
        """,

        "toggle": """
          if (state.event) {
            state.event.preventDefault();
            state.event.stopPropagation();
          }
          if (data.disabled) return;
          if (state.isOpen) state.closePopup();
          else state.openPopup();
        """,

        "clear": """
          if (state.event) {
            state.event.preventDefault();
            state.event.stopPropagation();
          }
          if (data.disabled) return;
          data.value_iso = "";
          state.renderField();
          state.renderCalendar();
          state.closePopup();
        """,

        "close_popup": """
          if (state.event) {
            state.event.preventDefault();
            state.event.stopPropagation();
          }
          state.closePopup();
        """,

        "prev": """
          if (state.event) state.event.preventDefault();
          state.previous();
        """,

        "next": """
          if (state.event) state.event.preventDefault();
          state.next();
        """,

        "go_up": """
          if (state.event) state.event.preventDefault();
          state.goUp();
        """,

        "value_iso": """
          if (state.renderField) state.renderField();
          if (state.renderCalendar) state.renderCalendar();
        """,

        "date_format": """
          if (state.renderField) state.renderField();
        """,

        "views": """
          if (state.resetCursor) state.resetCursor();
          if (state.renderCalendar) state.renderCalendar();
        """,

        "placeholder": """
          if (state.renderField) state.renderField();
        """,

        "label": """
          if (state.renderField) state.renderField();
        """,

        "disabled": """
          if (state.renderField) state.renderField();
        """,

        "enabled_dates": """
          if (state.renderCalendar) state.renderCalendar();
        """,
    }

    def __init__(self, **params):
        object.__setattr__(self, "_syncing_value", False)
        if params.get("sizing_mode") not in {"stretch_width", "stretch_both"}:
            params.setdefault("width", 320)
        params.setdefault("height", 68)
        super().__init__(**params)
        self._sync_value_to_iso()

    @param.depends("value", watch=True)
    def _sync_value_to_iso(self):
        if self._syncing_value:
            return

        self._syncing_value = True
        try:
            if self.value is None:
                iso_value = ""
            elif isinstance(self.value, datetime):
                iso_value = self.value.date().isoformat()
            else:
                iso_value = self.value.isoformat()

            if self.value_iso != iso_value:
                self.value_iso = iso_value
        finally:
            self._syncing_value = False

    @param.depends("value_iso", watch=True)
    def _sync_iso_to_value(self):
        if self._syncing_value:
            return

        self._syncing_value = True
        try:
            if not self.value_iso:
                new_value = None
            else:
                try:
                    new_value = date.fromisoformat(self.value_iso)
                except ValueError:
                    new_value = None
                    self.value_iso = ""

            if self.value != new_value:
                self.value = new_value
        finally:
            self._syncing_value = False

    def format_value(self) -> str:
        """Возвращает текущее значение в формате ``date_format``."""
        if self.value is None:
            return ""

        value = self.value.date() if isinstance(self.value, datetime) else self.value
        result = str(self.date_format or "")

        if not SUPPORTED_DATE_TOKENS_RE.search(result):
            return value.isoformat()

        # datetime.date.weekday(): Пн=0 ... Вс=6
        replacements = {
            "%d": f"{value.day:02d}",
            "%m": f"{value.month:02d}",
            "%Y": f"{value.year:04d}",
            "%y": f"{value.year % 100:02d}",
            "%H": "00",
            "%M": "00",
            "%S": "00",
            "%B": MONTHS_LONG[value.month - 1],
            "%b": MONTHS_SHORT[value.month - 1],
            "%A": WEEKDAYS_LONG[value.weekday()],
            "%a": WEEKDAYS_SHORT[value.weekday()],
        }

        result = result.replace("%F", "%Y-%m-%d")
        result = result.replace("%R", "%H:%M")
        result = result.replace("%T", "%H:%M:%S")
        result = result.replace("%%", "__PERCENT__")

        for token, replacement in replacements.items():
            result = result.replace(token, replacement)

        return result.replace("__PERCENT__", "%")
