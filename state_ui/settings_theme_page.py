# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Общая палитра приложения и редактор администратора."""

import asyncio
import logging
import re
from dataclasses import dataclass
from threading import Lock
from time import monotonic
from weakref import WeakSet

import pandas as pd
import panel as pn
import panel_material_ui as pmui
import param
from psycopg import Error as PostgresError
from psycopg.types.json import Jsonb
from psycopg_pool import PoolClosed, PoolTimeout

from app_db import get_postgres_pool, get_user_access, write_action_log


COLOR_LABELS = {
    "primary": "Основные кнопки",
    "secondary": "Второстепенные кнопки",
    "error": "Удаление",
    "header_background": "Фон шапки",
    "header_text": "Текст и иконки шапки",
    "toolbar_background": "Полоска действий",
    "menu_active_background": "Фон активного пункта",
    "menu_active_border": "Полоска активного пункта",
    "table_row_selected": "Выделенная строка",
    "table_row_hover": "Строка под курсором",
    "table_page_active": "Активная страница",
}
PRESETS = {
    "standard": ("Стандартная", {
        "primary": "#1976D2", "secondary": "#1976D2", "error": "#D32F2F",
        "header_background": "#8C8C8C", "header_text": "#FFFFFF",
        "toolbar_background": "#000000",
        "menu_active_background": "#EDF4FC", "menu_active_border": "#1976D2",
        "table_row_selected": "#1976D2", "table_row_hover": "#5398DD",
        "table_page_active": "#1976D2",
    }),
    "forest": ("Лесная", {
        "primary": "#00695C", "secondary": "#47675F", "error": "#B32632",
        "header_background": "#19483F", "header_text": "#FFFFFF",
        "toolbar_background": "#238772",
        "menu_active_background": "#DEF2EB", "menu_active_border": "#008272",
        "table_row_selected": "#00695C", "table_row_hover": "#B7E2D5",
        "table_page_active": "#00695C",
    }),
    "iris": ("Ирис", {
        "primary": "#5B43A5", "secondary": "#675D7B", "error": "#B02348",
        "header_background": "#392F59", "header_text": "#FFFFFF",
        "toolbar_background": "#8264BA",
        "menu_active_background": "#EEE9FC", "menu_active_border": "#7655C9",
        "table_row_selected": "#5B43A5", "table_row_hover": "#D6CBF6",
        "table_page_active": "#5B43A5",
    }),
    "st8": ("ST8", {
        "primary": "#B43296", "secondary": "#E7ABD9", "error": "#B02348",
        "header_background": "#FFC484", "header_text": "#B43296",
        "toolbar_background": "#8C8C8C",
        "menu_active_background": "#E7ABD9", "menu_active_border": "#B43296",
        "table_row_selected": "#B43296", "table_row_hover": "#E7ABD9",
        "table_page_active": "#B43296"
    }),
}
HEX_COLOR = re.compile(r"#[0-9a-fA-F]{6}")
DB_ERRORS = (PostgresError, PoolClosed, PoolTimeout)
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Palette:
    code: str
    name: str
    defaults: dict
    colors: dict


@dataclass(frozen=True)
class ThemeState:
    revision: int
    active: str
    palettes: dict

    @property
    def current(self):
        return self.palettes[self.active]


class ThemeConflict(Exception):
    """После открытия редактора другой администратор изменил палитру."""


def ensure_theme_schema(conn):
    """Начальные палитры добавляются в транзакции подготовки установки."""
    conn.execute("""CREATE TABLE IF NOT EXISTS ui_theme_palettes (
        code text PRIMARY KEY,
        name text NOT NULL,
        defaults jsonb NOT NULL,
        overrides jsonb NOT NULL DEFAULT '{}'::jsonb
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS ui_theme_settings (
        id integer PRIMARY KEY CHECK (id = 1),
        active_code text NOT NULL REFERENCES ui_theme_palettes(code),
        revision bigint NOT NULL DEFAULT 1,
        updated_at timestamptz NOT NULL DEFAULT now(),
        updated_by text
    )""")
    for code, (name, colors) in PRESETS.items():
        conn.execute("""INSERT INTO ui_theme_palettes (code, name, defaults)
            VALUES (%s, %s, %s) ON CONFLICT (code) DO NOTHING""", (code, name, Jsonb(colors)))
    conn.execute("""INSERT INTO ui_theme_settings (id, active_code)
        VALUES (1, 'standard') ON CONFLICT (id) DO NOTHING""")


def _validated_colors(colors):
    if not isinstance(colors, dict) or set(colors) != set(COLOR_LABELS):
        raise ValueError("Неверный набор цветов палитры.")
    for key, value in colors.items():
        if not isinstance(value, str) or not HEX_COLOR.fullmatch(value):
            raise ValueError(f"«{COLOR_LABELS[key]}» — укажите цвет в формате #RRGGBB.")
    return {key: value.upper() for key, value in colors.items()}


def _read_state(conn):
    # Один запрос даёт согласованный снимок ревизии и всех вариантов палитры.
    rows = conn.execute("""SELECT s.revision, s.active_code, p.code, p.name, p.defaults, p.overrides
        FROM ui_theme_settings s CROSS JOIN ui_theme_palettes p
        WHERE s.id = 1 ORDER BY p.code <> 'standard', p.name""").fetchall()
    palettes = {}
    if not rows:
        raise ValueError("Отсутствует активная палитра.")
    revision, active = rows[0][:2]
    for _, _, code, name, defaults, overrides in rows:
        if not isinstance(defaults, dict) or not isinstance(overrides, dict):
            raise ValueError("Повреждена запись палитры.")
        # Для палитр из БД требуется полный набор цветов. Встроенные палитры
        # сохраняют совместимость с ранее созданными неполными записями.
        base = _validated_colors(PRESETS.get(code, ("", {}))[1] | defaults)
        palettes[code] = Palette(code, name, base, _validated_colors(base | overrides))
    if active not in palettes:
        raise ValueError("Отсутствует активная палитра.")
    return ThemeState(revision, active, palettes)


def publish_theme(user_id, revision, code, colors, *, reset=False):
    if not get_user_access(user_id)["is_admin"]:
        raise PermissionError("Недостаточно прав для изменения палитры.")
    if not isinstance(code, str) or not code:
        raise ValueError("Неизвестная палитра.")
    colors = _validated_colors(colors)
    with get_postgres_pool().connection() as conn:
        row = conn.execute(
            "SELECT defaults FROM ui_theme_palettes WHERE code = %s", (code,)
        ).fetchone()
        if row is None:
            raise ValueError("Неизвестная палитра.")
        defaults = _validated_colors(PRESETS.get(code, ("", {}))[1] | row[0])
        updated = conn.execute("""UPDATE ui_theme_settings SET active_code = %s,
            revision = revision + 1, updated_at = now(), updated_by = %s
            WHERE id = 1 AND revision = %s RETURNING revision""", (code, user_id, revision))
        if updated.fetchone() is None:
            raise ThemeConflict("Палитра уже изменена. Загрузите актуальные цвета.")
        changes = {key: value for key, value in colors.items() if value != defaults[key]}
        conn.execute("UPDATE ui_theme_palettes SET overrides = %s WHERE code = %s",
                     (Jsonb(changes), code))
        state = _read_state(conn)
    action = "Сброс цветов палитры" if reset and not changes else "Публикация палитры"
    write_action_log(user_id, action, "Палитра", code, state.current.name,
                     details=f"Ревизия {state.revision}")
    return state


_cache_lock = Lock()
_cached_state = None
_next_check = 0.0


def load_theme(*, fresh=False):
    """При входе читаем БД, периодические проверки объединяем для всех вкладок процесса."""
    global _cached_state, _next_check
    with _cache_lock:
        if not fresh and _cached_state is not None and monotonic() < _next_check:
            return _cached_state
        try:
            with get_postgres_pool().connection() as conn:
                if fresh or _cached_state is None or conn.execute(
                    "SELECT revision, (SELECT count(*) FROM ui_theme_palettes) "
                    "FROM ui_theme_settings WHERE id = 1"
                ).fetchone() != (_cached_state.revision, len(_cached_state.palettes)):
                    _cached_state = _read_state(conn)
        except (*DB_ERRORS, ValueError):
            logger.exception("Не удалось загрузить палитру приложения")
            if _cached_state is None:
                palettes = {code: Palette(code, name, colors, colors)
                            for code, (name, colors) in PRESETS.items()}
                _cached_state = ThemeState(0, "standard", palettes)
        _next_check = monotonic() + 10
        return _cached_state


def _rgb(color):
    return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))


def _rgba(color, opacity):
    red, green, blue = _rgb(color)
    return f"rgba({red}, {green}, {blue}, {opacity})"


def _contrast(color):
    """Выбирает более контрастный цвет текста по относительной яркости фона."""
    channels = [value / 255 for value in _rgb(color)]
    linear = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in channels]
    luminance = sum(v * weight for v, weight in zip(linear, (0.2126, 0.7152, 0.0722)))
    return "#000000" if luminance > 0.179 else "#FFFFFF"


def theme_config(colors):
    return {
        "palette": {
            role: {"main": colors[role], "contrastText": _contrast(colors[role])}
            for role in ("primary", "secondary", "error")
        },
        "components": {"MuiMenuItem": {"styleOverrides": {"root": {
            "&[data-matched]:not(.Mui-disabled):hover, &[data-matched].Mui-focusVisible": {
                "backgroundColor": "color-mix(in srgb, var(--mui-palette-primary-main) 16%, transparent)",
            },
            "&[data-matched].Mui-selected, &[data-matched].Mui-selected:hover, "
            "&[data-matched].Mui-selected.Mui-focusVisible": {
                "backgroundColor": "var(--mui-palette-primary-main)",
                "color": "var(--mui-palette-primary-contrastText)",
            },
        }}}},
    }


def toolbar_sx(colors):
    return {"backgroundColor": _rgba(colors["toolbar_background"], 0.14)}


def menu_sx(colors):
    background = colors["menu_active_background"]
    text = _contrast(background)
    return {"&& [data-selected]": {
        "backgroundColor": background,
        "borderLeftColor": colors["menu_active_border"],
        "color": text,
        "& .MuiSvgIcon-root, & .MuiTypography-root": {"color": text},
    }}


# Форматирование ячеек перекрываем только на время выделения или наведения.
TABLE_STYLESHEET = """
    :host .tabulator-row.tabulator-selectable:not(.tabulator-selected):hover,
    :host .tabulator-row.tabulator-selectable:not(.tabulator-selected):hover .tabulator-cell:not(.tabulator-editing) {
        background-color: var(--row-hover) !important;
        color: var(--row-hover-text) !important;
    }
    :host .tabulator-row.tabulator-selected,
    :host .tabulator-row.tabulator-selected .tabulator-cell:not(.tabulator-editing) {
        background-color: var(--row-selected) !important;
        color: var(--row-selected-text) !important;
    }
    :host .tabulator-footer .tabulator-page.active {
        background-color: var(--page-active) !important;
        border-color: var(--page-active) !important;
        color: var(--page-active-text) !important;
    }
"""

FILTER_INPUT_STYLESHEET = """
    :host :is(input, textarea):focus {
        border-color: var(--design-primary-color, #1976d2);
        box-shadow: 0 0 0 1px var(--design-primary-color, #1976d2);
        outline: none;
    }
    :host(:focus-within) label {
        color: var(--design-primary-color, #1976d2);
    }
"""

LOGOUT_STYLESHEET = """
    :host .MuiMenu-paper {
        background: var(--design-primary-color, #1976d2);
    }
    :host .MuiMenuItem-root,
    :host .MuiMenuItem-root:is(:hover, .Mui-focusVisible, .Mui-selected) {
        background-color: var(--design-primary-color, #1976d2);
        color: var(--design-primary-text-color, #fff);
    }
    :host .MuiMenuItem-root .MuiListItemIcon-root {
        color: inherit;
    }
    :host .MuiMenuItem-root:is(:hover, .Mui-focusVisible) {
        box-shadow: inset 0 0 0 2px currentColor;
    }
"""


def table_variables(colors):
    # Переменные наследуются от контейнера. Таблица сохраняет фокус открытого редактора.
    styles = {}
    for key in ("row_hover", "row_selected", "page_active"):
        color = colors[f"table_{key}"]
        variable = "--" + key.replace("_", "-")
        styles[variable] = color
        styles[f"{variable}-text"] = _contrast(color)
    return styles


def bind_table(table):
    if TABLE_STYLESHEET not in table.stylesheets:
        table.stylesheets = [*table.stylesheets, TABLE_STYLESHEET]


class ThemeSession(param.Parameterized):
    """Обновляет существующие виджеты документа, в том числе открытые диалоги."""

    state = param.Parameter()

    def __init__(self):
        super().__init__(state=load_theme(fresh=True))
        self.toolbars = WeakSet()
        self.trees = WeakSet()
        self.root = None
        self.header = None
        self._editor_check = None

    def bind_toolbar(self, toolbar):
        self.toolbars.add(toolbar)
        toolbar.sx = (toolbar.sx or {}) | toolbar_sx(self.state.current.colors)

    def bind_menu(self, tree):
        self.trees.add(tree)
        tree.sx = (tree.sx or {}) | menu_sx(self.state.current.colors)

    def _apply_material_colors(self):
        current = self.root.theme_config or {}
        config = theme_config(self.state.current.colors)
        self.root.theme_config = current | config | {
            "components": current.get("components", {}) | config["components"],
        }

    def _apply_root(self):
        colors = self.state.current.colors
        if self._editor_check is None:
            self._apply_material_colors()
        else:
            self._editor_check.value = "pending"
        # Обычные виджеты Panel в подключаемых модулях читают палитру Material.
        self.root.styles = self.root.styles | {
            **table_variables(colors),
            "--design-primary-color": colors["primary"],
            "--design-primary-text-color": _contrast(colors["primary"]),
            "--app-secondary-hover": _rgba(colors["secondary"], 0.22),
        }
        if self.header:
            title, user_button = self.header
            foreground = colors["header_text"]
            selector = "& > .header"
            style = self.root.sx[selector] | {
                "backgroundColor": colors["header_background"], "color": foreground,
                "& .MuiIconButton-root": {"color": foreground},
            }
            self.root.sx = self.root.sx | {selector: style}
            title.styles = {"color": foreground}
            user_button.sx = (user_button.sx or {}) | {"color": foreground}

    def apply(self, state):
        global _cached_state
        if state.revision < self.state.revision or state == self.state:
            return
        with _cache_lock:
            if _cached_state is None or state.revision > _cached_state.revision or (
                state.revision == _cached_state.revision and state != _cached_state
            ):
                _cached_state = state
        colors_changed = state.current.colors != self.state.current.colors
        self.state = state
        if self.root is not None and colors_changed:
            self._apply_root()
        if colors_changed:
            for toolbar in list(self.toolbars):
                toolbar.sx = toolbar.sx | toolbar_sx(state.current.colors)
            for tree in list(self.trees):
                tree.sx = tree.sx | menu_sx(state.current.colors)

    def start(self, root, header=None):
        self.root = root
        self.header = header
        if header:
            user_button = header[1]
            user_button.stylesheets = [*user_button.stylesheets, LOGOUT_STYLESHEET]
        self._apply_root()
        document = pn.state.curdoc
        if document is None or document.session_context is None:
            return

        # Смена theme_config перерисовывает ячейки Tabulator и завершает ввод.
        # Браузер сообщает только о готовности, цвета берём из последней ревизии.
        self._editor_check = pn.widgets.TextInput(visible=False)
        self._editor_check.jscallback(value="""
            if (cb_obj.value !== "pending") return;
            function checkEditor() {
                let focus = document.activeElement;
                while (focus?.shadowRoot?.activeElement) focus = focus.shadowRoot.activeElement;
                if (focus?.closest(".tabulator-editing")) {
                    setTimeout(checkEditor, 250);
                } else {
                    cb_obj.value = "";
                }
            }
            setTimeout(checkEditor, 0);
        """)

        def editor_ready(event):
            if event.new == "":
                self._apply_material_colors()

        self._editor_check.param.watch(editor_ready, "value")
        if isinstance(root, pmui.Page):
            root.main = [*root.main, self._editor_check]
        else:
            root.append(self._editor_check)

        async def check_theme():
            state = await asyncio.to_thread(load_theme)
            if state != self.state:
                document.add_next_tick_callback(lambda: self.apply(state))

        periodic = pn.state.add_periodic_callback(check_theme, period=10000)
        pn.state.on_session_destroyed(lambda session_context: periodic.stop())


def _preview():
    """Изолированный пример с теми же виджетами и правилами цветов, что и в приложении."""
    header = pn.pane.HTML(
        "<strong>Реестр проводок</strong>", margin=0,
        styles={"padding": "14px 18px", "font-size": "18px"},
    )
    toolbar = pmui.Row(
        pmui.Button(label="Создать", icon="add", variant="text", size="small"),
        pmui.Button(label="Удалить", icon="delete", color="error", variant="text", size="small"),
        height=42, margin=(10, 12, 4, 12),
    )
    menu = pmui.Tree(
        items=[{"id": "registry", "label": "Реестр", "icon": "description"},
               {"id": "cash", "label": "Касса", "icon": "payments"}],
        active=[(0,)], width=138, height=120, sizing_mode="fixed",
    )
    table = pn.widgets.Tabulator(
        pd.DataFrame({"Контрагент": ["Альфа", "Вектор", "Север", "Орбита", "Спектр", "Восход"],
                      "Сумма": [12500, 8600, 5100, 10600, 8500, 9700]}),
        theme="materialize", disabled=True, show_index=False, selectable=1, selection=[1],
        stylesheets=[TABLE_STYLESHEET],
        layout="fit_columns", pagination="local", page_size=3, initial_page_size=3,
        height=200, min_width=260, sizing_mode="stretch_width", margin=0,
        configuration={"paginationCounter": None, "paginationButtonCount": 2},
    )
    preview = pmui.Column(
        header, toolbar,
        pn.Row(menu, table, margin=(6, 12), sizing_mode="stretch_width"),
        pmui.Row(
            pmui.Button(label="Применить"),
            pmui.Button(label="Сбросить", color="secondary"),
            pmui.Button(label="Удалить", color="error"),
            margin=(8, 12, 16, 12), sx={"gap": 1, "flexWrap": "wrap"},
        ),
        styles={"border": "1px solid #d8dce1", "border-radius": "8px", "overflow": "hidden"},
    )

    def update(colors):
        preview.theme_config = theme_config(colors)
        header.styles = header.styles | {
            "background-color": colors["header_background"], "color": colors["header_text"],
        }
        toolbar.sx = toolbar_sx(colors)
        menu.sx = menu_sx(colors)
        preview.styles = preview.styles | table_variables(colors)

    return preview, update


def create_page(context=None):
    """Редактор хранит свою исходную ревизию до публикации или явной перезагрузки."""
    context = context or {}
    user_id = context.get("user_id")
    if not context.get("is_admin") or not get_user_access(user_id)["is_admin"]:
        return pn.pane.Alert("Недостаточно прав.", alert_type="danger")
    theme = context.get("theme") or ThemeSession()
    baseline = theme.state
    selector = pmui.Select(
        label="Палитра", options={p.name: p.code for p in baseline.palettes.values()},
        value=baseline.active, size="small", margin=(6, 0),
    )
    fields = {key: pmui.ColorPicker(label=label, value=baseline.current.colors[key],
                                    format="hex", size="small", margin=(6, 0))
              for key, label in COLOR_LABELS.items()}
    preview, update_preview = _preview()
    status = pn.Column(margin=0)
    restore = pmui.Button(label="Восстановить цвета палитры", icon="restore", variant="text")
    cancel = pmui.Button(label="Отменить изменения", variant="outlined")
    save = pmui.Button(label="Сохранить для всех", icon="save", disabled=not baseline.revision)
    reload_button = pmui.Button(label="Загрузить актуальные цвета", variant="outlined",
                                visible=not baseline.revision)
    filling = False
    reset = False

    def display_status(message, level):
        status.objects = [pmui.Alert(title=message, severity=level, margin=0)]

    def values():
        return {key: field.value for key, field in fields.items()}

    def fill(colors, *, restored=False):
        nonlocal filling, reset
        filling = True
        try:
            for key, field in fields.items():
                field.value = colors[key]
                field.error_state = False
        finally:
            filling = False
        reset = restored
        status.clear()
        update_preview(colors)

    def change_color(event):
        nonlocal reset
        if filling:
            return
        reset = False
        status.clear()
        event.obj.error_state = not bool(HEX_COLOR.fullmatch(event.new or ""))
        if not any(field.error_state for field in fields.values()):
            update_preview(values())

    def select_palette(event):
        fill(baseline.palettes[event.new].colors)

    def include_added_palettes(event):
        nonlocal baseline
        if event.new.revision == baseline.revision and (
            set(event.new.palettes) > set(baseline.palettes)
        ):
            baseline = event.new
            selector.options = {p.name: p.code for p in baseline.palettes.values()}

    def undo(event):
        if selector.value == baseline.active:
            fill(baseline.current.colors)
        else:
            selector.value = baseline.active

    def accept(state):
        nonlocal baseline
        baseline = state
        theme.apply(state)
        undo(None)
        reload_button.visible = False
        save.disabled = False

    def reload_colors(event):
        try:
            with get_postgres_pool().connection() as conn:
                state = _read_state(conn)
        except (*DB_ERRORS, ValueError):
            logger.exception("Ошибка чтения палитр")
            display_status("Не удалось загрузить палитры. Повторите попытку.", "error")
            return
        accept(state)

    def publish(event):
        try:
            state = publish_theme(user_id, baseline.revision, selector.value, values(), reset=reset)
        except ThemeConflict as error:
            display_status(str(error), "warning")
            reload_button.visible = True
            save.disabled = True
            return
        except (ValueError, PermissionError) as error:
            display_status(str(error), "error")
            return
        except DB_ERRORS:
            logger.exception("Ошибка публикации палитры")
            display_status("Не удалось сохранить палитру. Повторите попытку.", "error")
            return
        accept(state)
        display_status(f"Палитра «{state.current.name}» сохранена для всех пользователей.", "success")

    for field in fields.values():
        field.param.watch(change_color, "value")
    selector.param.watch(select_palette, "value")
    theme.param.watch(include_added_palettes, "state")
    restore.on_click(lambda event: fill(baseline.palettes[selector.value].defaults, restored=True))
    cancel.on_click(undo)
    reload_button.on_click(reload_colors)
    save.on_click(publish)
    update_preview(baseline.current.colors)

    def published(state):
        if not state.revision:
            return "База данных недоступна. Показаны стандартные цвета."
        return f"Сейчас для всех пользователей действует палитра **«{state.current.name}»**."

    def group(title, *keys):
        return pn.Column(
            pn.pane.Markdown(f"#### {title}", margin=(0, 0, 6, 0)),
            *(fields[key] for key in keys), margin=0, sizing_mode="stretch_width",
        )

    controls = pn.Column(
        selector,
        pn.Row(
            pn.Column(group("Кнопки", "primary", "secondary", "error"),
                      group("Меню", "menu_active_background", "menu_active_border"), margin=0),
            pn.Column(group("Шапка и панель действий", "header_background", "header_text", "toolbar_background"),
                      group("Таблица", "table_row_selected", "table_row_hover", "table_page_active"), margin=0),
            styles={"gap": "16px"}, margin=0,
        ),
        restore, margin=0, styles={"flex": "1 1 440px", "min-width": "390px"},
    )
    example = pn.Column(
        pn.pane.Markdown("#### Предпросмотр", margin=0), preview,
        pn.pane.Markdown("Наведите курсор на строку или выберите её, чтобы проверить цвета.", margin=0),
        margin=0, styles={"flex": "1 1 540px", "min-width": "460px"},
    )
    return pn.Column(
        pn.pane.Markdown(pn.bind(published, theme.param.state), margin=0),
        pn.FlexBox(controls, example, flex_wrap="wrap", align_items="flex-start",
                   gap="28px", margin=0),
        pn.Row(save, cancel, reload_button, margin=0), status,
        sizing_mode="stretch_both", scroll=True, margin=(16, 24),
        styles={"max-width": "1350px", "gap": "14px"},
    )
