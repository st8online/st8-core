# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Приложение с динамическим меню из MongoDB для авторизованного пользователя."""

from html import escape
import traceback

import panel as pn
import panel_material_ui as pmui

from app_common import (
    build_menu_tree,
    configure_panel,
    find_tree_page_path,
    load_python_page,
    optional_page_file,
)
from app_db import (
    PAGE_SOURCE_CHARTS,
    PAGE_SOURCE_TABLE_TEMPLATE,
    TABLE_READING_TEMPLATE_FILE,
    PAGE_SOURCE_REPORT_TEMPLATE,
    REPORT_TEMPLATE_FILE,
    get_page_by_name,
    get_user_access,
    list_menu_items,
)
from filter_url import clear_filter_url
from menu_constructor import create_menu_constructor
from settings.config import TITLE_APP
from settings_theme_page import ThemeSession


# Динамические страницы не могут надёжно добавить JS-ресурсы в уже открытый
# документ, поэтому все общие расширения подключаются в точке входа.
configure_panel()

FAVICON_PATH = "assets/favicon-180.png"
LOGO_PATH = "assets/СТЭЙТ Лого PNG - УЗКИЙ (прозрачный фон).png"
HEADER_HEIGHT = "51px"

SETTINGS_PAGE_FILES = {
    "__settings_users__": "settings_users_page.py",
    "__settings_groups_pages__": "settings_groups_pages_page.py",
    "__settings_api__": "settings_api_page.py",
    "__settings_log__": "settings_log_page.py",
    "__settings_versions__": "settings_versions_page.py",
    "__settings_theme__": "settings_theme_page.py",
}


def create_app(user_id):
    """Создаёт приложение для пользователя с переданным id."""
    user_id = str(user_id or "").strip()
    if not user_id:
        raise ValueError("Для запуска приложения требуется user_id.")

    theme = ThemeSession()
    current_page = pn.widgets.TextInput(value="", visible=False)
    refresh_token = pn.widgets.IntInput(value=0, visible=False)
    browser_title_widget = pn.widgets.TextInput(value=TITLE_APP, visible=False)
    browser_title_widget.jscallback(value="document.title = cb_obj.value")
    page_title = pn.pane.HTML(
        "",
        margin=0,
        min_width=0,
        sizing_mode="stretch_width",
        stylesheets=["""
            .page-title {
                display: block;
                margin: 0 24px;
                color: inherit;
                font-size: 1.5rem;
                font-weight: 700;
                line-height: 1;
                overflow: hidden;
                text-overflow: ellipsis;
                white-space: nowrap;
                border-left: 1px solid color-mix(in srgb, currentColor 50%, transparent);
                padding-left: 24px;
            }
        """],
    )
    sidebar_root = pn.Column(
        sizing_mode="stretch_both",
        styles={
            "height": "100%",
            "display": "flex",
            "flex-direction": "column",
            "min-height": "0",
        },
    )
    navigation_tree_ref = {"tree": None}
    user_button = pmui.MenuToggle(
        label="",
        icon="account_circle",
        variant="text",
        items=[{"label": "Выход", "icon": "logout"}],
        persistent=False,
        sizing_mode=None,
        styles={"flex-shrink": "0", "max-width": "min(100%, 340px)"},
        sx={
            "display": "block",
            "maxWidth": "100%",
            "paddingInline": "32px",
            "overflow": "hidden",
            "textOverflow": "ellipsis",
            "whiteSpace": "nowrap",
            "& .MuiButton-icon": {
                "position": "absolute",
                "top": "50%",
                "transform": "translateY(-50%)",
                "margin": 0,
            },
            "& .MuiButton-startIcon": {"left": "8px"},
            "& .MuiButton-endIcon": {"right": "8px"},
        },
    )

    def on_user_menu_click(item):
        if item and item.get("label") == "Выход" and pn.state.location is not None:
            pn.state.location.pathname = "/logout"
            pn.state.location.reload = True

    user_button.on_click(on_user_menu_click)

    try:
        if pn.state.location is not None:
            pn.state.location.sync(current_page, {"value": "page"})
    except Exception:
        # При обычном ``python -m py_compile`` или повторном встраивании Page
        # серверной location может ещё не быть; навигация продолжит работать.
        pass

    def open_page(page_name):
        # Как в meny_v2.py: основное меню очищает только противоположное дерево.
        # Само дерево нельзя сбрасывать внутри его watcher — клиентский Tree
        # может затем вернуть завершившееся значение выбора обратно.
        settings_tree.value = []
        target_page = str(page_name or "")
        if target_page != current_page.value:
            clear_filter_url()
        current_page.value = target_page

    def open_settings(event):
        selected = event.new or []
        page_key = selected[0].get("page_key") if selected else None
        if page_key in SETTINGS_PAGE_FILES:
            navigation_tree = navigation_tree_ref.get("tree")
            if navigation_tree is not None:
                navigation_tree.value = []
            if page_key != current_page.value:
                clear_filter_url()
            current_page.value = page_key

    def simple_tree_selected(event, tree):
        selected = event.new or []
        if selected and selected[0].get("type") == "page":
            open_page(selected[0].get("page_name"))

    def sync_tree_selection(tree):
        """Раскрывает и выделяет в дереве страницу, указанную в URL."""
        if tree is None:
            return

        page_path = find_tree_page_path(tree.items, current_page.value)
        if page_path is None:
            tree.active = []
            return

        required_expanded_paths = [
            page_path[:level] for level in range(1, len(page_path))
        ]
        expanded_paths = list(tree.expanded or [])
        for path in required_expanded_paths:
            if path not in expanded_paths:
                expanded_paths.append(path)
        tree.expanded = expanded_paths
        tree.active = [page_path]

    def sync_navigation_selection():
        """Синхронизирует основное и системное меню с текущим URL."""
        sync_tree_selection(navigation_tree_ref.get("tree"))
        sync_tree_selection(settings_tree)

    def refresh_navigation():
        access = get_user_access(user_id)
        user = access.get("user") or {}
        user_button.label = str(user.get("name") or user.get("username") or "Пользователь")

        if not user or not user.get("active", False):
            sidebar_root.objects = [
                pn.pane.Alert(
                    "Пользователь не найден или отключён.", alert_type="danger"
                )
            ]
            current_page.value = ""
            return

        if access["is_admin"]:
            constructor = create_menu_constructor(
                on_open_page=open_page,
                on_change=refresh_all,
                user_id=user_id,
            )
            navigation_view = constructor["view"]
            navigation_tree_ref["tree"] = constructor["tree"]
        else:
            user_tree = pmui.Tree(
                items=build_menu_tree(
                    list_menu_items(),
                    allowed_page_ids=access["page_ids"],
                    include_empty_folders=False,
                    include_actions=False,
                ),
                sizing_mode="stretch_width",
            )
            user_tree.param.watch(
                lambda event: simple_tree_selected(event, user_tree), "value"
            )
            navigation_view = pn.Column(user_tree, sizing_mode="stretch_width")
            navigation_tree_ref["tree"] = user_tree

        theme.bind_menu(navigation_tree_ref["tree"])
        sidebar_top = pn.Column(
            navigation_view,
            scroll=True,
            sizing_mode="stretch_both",
            styles={
                "flex": "1 1 0",
                "min-height": "0",
                "overflow-y": "auto",
            },
        )
        sidebar_objects = [sidebar_top]

        if access["is_admin"]:
            sidebar_objects.append(
                pn.Column(
                    pmui.Divider(),
                    settings_tree,
                    margin=(0, 0, 15, 0),
                    sizing_mode="stretch_width",
                    styles={
                        "margin-top": "auto",
                        "flex": "0 0 auto",
                    },
                )
            )
        sidebar_root.objects = sidebar_objects

        selected_key = current_page.value
        if selected_key in SETTINGS_PAGE_FILES:
            if not access["is_admin"]:
                current_page.value = ""
        elif selected_key:
            page = get_page_by_name(selected_key)
            if not page or (
                not access["is_admin"] and page["id"] not in access["page_ids"]
            ):
                current_page.value = ""
        sync_navigation_selection()

    def refresh_all():
        refresh_navigation()
        refresh_token.value += 1

    settings_tree = pmui.Tree(
        items=[
            {
                "id": "settings",
                "label": "Настройки",
                "icon": "settings",
                "selectable": False,
                "items": [
                    {
                        "id": "settings-access",
                        "label": "Доступы",
                        "icon": "manage_accounts",
                        "selectable": False,
                        "items": [
                            {
                                "id": "settings-users",
                                "label": "Пользователи",
                                "icon": "people",
                                "type": "page",
                                "page_key": "__settings_users__",
                                "page_name": "__settings_users__",
                                "selectable": True,
                            },
                            {
                                "id": "settings-groups-pages",
                                "label": "Группы и страницы",
                                "icon": "groups",
                                "type": "page",
                                "page_key": "__settings_groups_pages__",
                                "page_name": "__settings_groups_pages__",
                                "selectable": True,
                            },
                            {
                                "id": "settings-api",
                                "label": "API",
                                "icon": "key",
                                "type": "page",
                                "page_key": "__settings_api__",
                                "page_name": "__settings_api__",
                                "selectable": True,
                            },
                        ],
                    },
                    {
                        "id": "settings-system",
                        "label": "Система",
                        "icon": "settings_applications",
                        "selectable": False,
                        "items": [
                            {
                                "id": "settings-theme",
                                "label": "Цвета приложения",
                                "icon": "palette",
                                "type": "page",
                                "page_key": "__settings_theme__",
                                "page_name": "__settings_theme__",
                                "selectable": True,
                            },
                            {
                                "id": "settings-versions",
                                "label": "Версионирование",
                                "icon": "restore",
                                "type": "page",
                                "page_key": "__settings_versions__",
                                "page_name": "__settings_versions__",
                                "selectable": True,
                            },
                            {
                                "id": "settings-log",
                                "label": "log",
                                "icon": "history",
                                "type": "page",
                                "page_key": "__settings_log__",
                                "page_name": "__settings_log__",
                                "selectable": True,
                            },
                        ],
                    },
                ],
            }
        ],
        sizing_mode="stretch_width",
    )
    theme.bind_menu(settings_tree)
    settings_tree.param.watch(open_settings, "value")
    current_page.param.watch(lambda event: sync_navigation_selection(), "value")

    page_cleanup_callbacks = []
    document = pn.state.curdoc
    browser_title = {"value": TITLE_APP}

    def set_page_title(label):
        page_title.object = (
            f'<span class="page-title">{escape(label)}</span>' if label else ""
        )
        browser_title["value"] = label or TITLE_APP
        if document is not None:
            document.title = browser_title["value"]
        if document is None or pn.state.loaded:
            browser_title_widget.value = browser_title["value"]

    if document is not None:
        # При первой загрузке виджет уже создан, поэтому его изменение дойдёт до браузера.
        def sync_browser_title():
            document.title = browser_title["value"]
            browser_title_widget.value = browser_title["value"]

        pn.state.onload(sync_browser_title)

    def render_current(page_key, _refresh):
        set_page_title("")
        # Замена представления не завершает сессию: останавливаем задачи страницы явно.
        while page_cleanup_callbacks:
            page_cleanup_callbacks.pop()()
        access = get_user_access(user_id)
        user = access.get("user")
        if not user:
            return pn.pane.Alert(
                f"Пользователь с ID «{user_id}» не найден.", alert_type="danger"
            )
        if not user.get("active", False):
            return pn.pane.Alert("Пользователь отключён.", alert_type="danger")

        if not page_key:
            available_count = len(access["page_ids"])
            return pmui.Column(
                pn.pane.Markdown(f"## Добро пожаловать, {user.get('name', user_id)}"),
                pn.pane.Markdown(
                    f"Доступно страниц: **{available_count}**. Выберите страницу "
                    "в меню слева."
                ),
                pn.pane.Alert(
                    "Администратор может создавать папки и страницы кнопками "
                    "над основным меню, а права назначаются в нижнем разделе "
                    "«Настройки → Доступы → Группы и страницы»."
                    if access["is_admin"]
                    else "В меню показаны только страницы, разрешённые вашими группами.",
                    alert_type="info",
                ),
                sizing_mode="stretch_width",
            )

        if page_key in SETTINGS_PAGE_FILES:
            if not access["is_admin"]:
                return pn.pane.Alert("Недостаточно прав.", alert_type="danger")
            page_path = find_tree_page_path(settings_tree.items, page_key)
            if page_path:
                items = settings_tree.items
                for index in page_path:
                    item = items[index]
                    items = item.get("items", [])
                set_page_title(str(item["label"]))
            return load_python_page(
                SETTINGS_PAGE_FILES[page_key],
                {
                    "user_id": user_id,
                    "user": user,
                    "groups": access["groups"],
                    "is_admin": access["is_admin"],
                    "on_access_change": refresh_all,
                    "theme": theme,
                    "register_page_cleanup": page_cleanup_callbacks.append,
                },
            )

        page = get_page_by_name(page_key)
        if not page:
            return pn.pane.Alert("Страница меню не найдена.", alert_type="warning")
        if not access["is_admin"] and page["id"] not in access["page_ids"]:
            return pn.pane.Alert("Недостаточно прав.", alert_type="danger")

        label = str(page.get("label", ""))
        set_page_title(label)
        context = {
            "user_id": user_id,
            "user": user,
            "groups": access["groups"],
            "is_admin": access["is_admin"],
            "page": page,
            "theme": theme,
            "register_page_cleanup": page_cleanup_callbacks.append,
            # Внешняя страница обязана проверять эти действия в обработчиках
            # изменения данных. Возможные значения: create, update, delete.
            "edit_actions": sorted(
                access["page_permissions"].get(page["id"], set())
            ),
        }
        try:
            if page.get("page_source") == PAGE_SOURCE_CHARTS:
                python_file = optional_page_file(PAGE_SOURCE_CHARTS)
                if python_file is None:
                    return pn.pane.Alert("Файл шаблона графика недоступен.", alert_type="warning")
                return load_python_page(python_file, context, allow_empty=True)
            python_file = (
                TABLE_READING_TEMPLATE_FILE
                if page.get("page_source") == PAGE_SOURCE_TABLE_TEMPLATE
                else REPORT_TEMPLATE_FILE
                if page.get("page_source") == PAGE_SOURCE_REPORT_TEMPLATE
                else page.get("python_file")
            )
            return load_python_page(python_file, context)
        except Exception as error:
            details = traceback.format_exc()
            return pn.Column(
                pn.pane.Alert(
                    f"Не удалось сформировать страницу «{page.get('label', '')}»: {error}",
                    alert_type="danger",
                ),
                pn.pane.Markdown("#### Технические детали"),
                pn.pane.Str(details, styles={"white-space": "pre-wrap"}),
                sizing_mode="stretch_width",
            )

    main_view = pn.panel(
        pn.bind(
            render_current,
            current_page.param.value,
            refresh_token.param.value,
        ),
        sizing_mode="stretch_both",
    )

    refresh_navigation()

    header = pn.FlexBox(
        page_title,
        user_button,
        justify_content="space-between",
        align_items="center",
        flex_wrap="nowrap",
        min_width=0,
        sizing_mode="stretch_width",
    )
    app_page = pmui.Page(
        title=TITLE_APP,
        favicon=FAVICON_PATH,
        logo=LOGO_PATH,
        theme_toggle=False, # переключатель темной светлой темы
        header=[header],
        sidebar=[sidebar_root],
        sidebar_width=310,
        main=[main_view, current_page, refresh_token, browser_title_widget],
        contextbar=[],
        contextbar_width=0,
        theme_config={
            "components": {
                "MuiToolbar": {
                    "styleOverrides": {
                        "root": {
                            # Резервируем высоту шапки над меню и содержимым страницы.
                            ".sidebar > &, .main > div > &": {
                                "height": HEADER_HEIGHT,
                                "minHeight": HEADER_HEIGHT,
                                "flexShrink": 0,
                                "margin": 0,
                            },
                        },
                    },
                },
            },
        },
        sx={
            "& > .header": {
                "height": HEADER_HEIGHT,
                "& > .MuiToolbar-root": {
                    "flex": "1 1 0",
                    "minHeight": 0,
                    "& > .MuiBox-root:last-child": {"minWidth": 0},
                },
                "& .logo": {"maxWidth": "35vw", "objectFit": "contain"},
            },
        },
    )
    theme.start(app_page, header=(page_title, user_button))
    return app_page


