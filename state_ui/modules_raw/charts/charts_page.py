# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Страница графика с настройками в правом Drawer."""

import asyncio
from dataclasses import asdict, replace
from datetime import date, timedelta
from decimal import Decimal
from html import escape
import logging

import pandas as pd
import panel as pn
import panel_material_ui as pmui
from psycopg import Error as PostgresError
from psycopg_pool import PoolClosed, PoolTimeout

from app_common import RussianDatePicker, create_filter_drawer, update_tabulator_configuration
from app_db import get_postgres_pool
from settings_theme_page import FILTER_INPUT_STYLESHEET
from .chart_periods import (
    DATE_KINDS, DEFAULT_GRAIN, PERIOD_MODES, YEAR_COMPARISON, ViewPeriod, YearComparison,
    configured_period, grain_options, period_units,
)
from .chart_settings_pg import (
    load_chart_configuration,
    save_chart_configuration,
    validate_chart_configuration,
)
from .chart_preview import CHARTS, MONTH_NAMES, EChartsPreview, comparison_label, make_preview
from .chart_references import distinct_rules, selected_rule
from .chart_queries import (
    AGGREGATES, NO_VALUE, OPERATORS, RESULT_LIMIT,
    ChartData, Condition, Group, Metric, metric_label,
)


LOGGER = logging.getLogger(__name__)
DB_ERRORS = (PostgresError, PoolClosed, PoolTimeout)
STRETCH = "stretch_width"
DEFAULT_END_MONTH = 0


def _select(label, options, value, **kwargs):
    return pmui.Select(label=label, options=options, value=value, size="small",
                       sizing_mode=STRETCH, **kwargs)


def _button(label, *, primary=False, **kwargs):
    return pn.widgets.Button(label=label, button_type="primary" if primary else "default", **kwargs)


def _chart_labels(settings):
    values = settings["labels"]
    if "total_labels" in settings:
        return values, settings["total_labels"]
    # У сохранённых графиков со столбцами рядом подписи располагались над столбцами.
    return values and settings["chart"] != "grouped", values


def _section(title, *content):
    return pn.Column(pn.pane.Markdown(f"### {title}", margin=(8, 4, 0, 4)),
                     *content, sizing_mode=STRETCH)


def _field_options(fields, *, numbers=False):
    options = {}
    for field in fields.values():
        if numbers and field.kind != "number":
            continue
        label = field.label if field.label not in options else f"{field.label} · {field.name}"
        options[label] = field.name
    return options


class FilterRow:
    def __init__(self, fields, item, remove, changed):
        self.fields = fields
        self.field = _select("Поле", _field_options(fields), item.field)
        self.operator = _select("Условие", {}, None)
        self.value = pn.widgets.TextInput(label="Значение", sizing_mode=STRETCH,
                                          stylesheets=[FILTER_INPUT_STYLESHEET])
        self.end = pn.widgets.TextInput(label="До", sizing_mode=STRETCH,
                                        stylesheets=[FILTER_INPUT_STYLESHEET])
        self.boolean = _select("Значение", {"Да": "да", "Нет": "нет"}, "да")
        close = _button("×", width=32, description="Удалить условие")
        close.on_click(remove)
        self.view = pn.Column(pn.Row(self.field, self.operator, close, align="end"),
                              pn.Row(self.value, self.boolean, self.end), sizing_mode=STRETCH,
                              styles={"background": "#f8f8fd", "border-radius": "9px", "padding": "3px 5px"})
        self.update_field(item.operator)
        self.value.value, self.end.value = item.value, item.end
        if item.value in {"да", "нет"}:
            self.boolean.value = item.value
        self.field.param.watch(lambda event: self.update_field(), "value")
        self.operator.param.watch(lambda event: self.update_values(), "value")
        for widget in (self.field, self.operator, self.value, self.end, self.boolean):
            widget.param.watch(changed, "value")

    def update_field(self, operation=None):
        kind = self.fields[self.field.value].kind
        options = {OPERATORS[key]: key for key in self.fields[self.field.value].operators}
        self.operator.options = options
        self.operator.value = operation if operation in options.values() else "eq"
        self.value.value = self.end.value = ""
        self.value.placeholder = self.end.placeholder = {
            "date": "ГГГГ-ММ-ДД", "timestamp": "ГГГГ-ММ-ДД или дата и время",
            "number": "Введите число",
        }.get(kind, "Введите значение")
        self.update_values()

    def update_values(self):
        needs_value = self.operator.value not in NO_VALUE
        is_boolean = self.fields[self.field.value].kind == "boolean"
        self.value.visible = needs_value and not is_boolean
        self.boolean.visible = needs_value and is_boolean
        self.end.visible = self.operator.value == "between"
        self.value.label = "От" if self.end.visible else "Значение"

    def get(self):
        value = self.boolean.value if self.fields[self.field.value].kind == "boolean" else self.value.value
        return Condition(self.field.value, self.operator.value, value, self.end.value)


class MetricRow:
    def __init__(self, fields, item, remove, changed):
        self.fields = fields
        operations = {label: key for key, label in AGGREGATES.items()
                      if key in {"count", "count_values", "distinct"} or any(f.kind == "number" for f in fields.values())}
        self.operation = _select("Агрегация", operations, item.operation)
        self.field = _select("Поле", {}, None)
        close = _button("×", width=32, description="Удалить показатель")
        close.on_click(remove)
        self.view = pn.Row(self.operation, self.field, close, align="end", sizing_mode=STRETCH)
        self.update_operation(item.field)
        self.operation.param.watch(lambda event: self.update_operation(), "value")
        for widget in (self.operation, self.field):
            widget.param.watch(changed, "value")

    def update_operation(self, field=None):
        operation = self.operation.value
        self.field.visible = operation != "count"
        fields = _field_options(self.fields, numbers=operation not in {"count_values", "distinct"})
        self.field.options = fields
        self.field.value = field if field in fields.values() else next(iter(fields.values()), None)

    def get(self):
        return Metric(self.operation.value, self.field.value if self.field.visible else None)


class GroupRow:
    def __init__(self, fields, item, remove, changed):
        self.fields = fields
        self.field = _select("Поле", _field_options(fields), item.field)
        self.grain = _select("Интервал", {}, None, visible=False)
        self.primary = False
        self.reference = _select("Справочник для подписей", {}, None, visible=False)
        close = _button("×", width=32, description="Удалить группировку")
        close.on_click(remove)
        self.view = pn.Column(pn.Row(self.field, self.grain, close, align="end"),
                              self.reference, sizing_mode=STRETCH)
        self.update_field(item.grain, item.reference)
        self.field.param.watch(lambda event: self.update_field("month"), "value")
        self.grain.param.watch(lambda event: self.update_reference(self.reference.value), "value")
        for widget in (self.field, self.grain, self.reference):
            widget.param.watch(changed, "value")

    def update_field(self, grain=None, reference=None):
        choices = grain_options(self.fields[self.field.value].kind)
        self.grain.param.update(options=choices, value=grain if grain in choices.values() else None,
                                visible=bool(choices) and not self.primary)
        self.update_reference(reference)

    def set_primary(self, primary):
        self.primary = primary
        self.field.label = "Ось X" if primary else "Разбивка по сериям"
        self.grain.visible = bool(self.grain.options) and not primary

    def update_reference(self, key):
        rules = self.fields[self.field.value].references if self.grain.value is None else ()
        choices = distinct_rules(rules)
        if len(choices) < 2:
            self.reference.param.update(options={}, value=None, visible=False)
            return
        current = selected_rule(rules, key)
        options = {"Исходные значения": None}
        value = None
        for rule in choices:
            label = rule.label if rule.label not in options else f"{rule.label} · {rule.key.removeprefix('page:')}"
            options[label] = rule.key
            if current is not None and rule.sources == current.sources:
                value = rule.key
        self.reference.param.update(options=options, value=value, visible=True)

    def get(self):
        return Group(self.field.value, self.grain.value, self.reference.value)


class Rows:
    def __init__(self, factory, default, add_label, change):
        self.factory, self.default, self.change = factory, default, change
        self.items = []
        self.fields = {}
        self.content = pn.Column(sizing_mode=STRETCH, visible=False)
        self.add = _button("+ " + add_label, align="start", disabled=True)
        self.add.on_click(lambda event: self.append(self.default(self.fields)))

    def set(self, fields, values=()):
        self.fields = fields
        self.items = [self.make_row(value) for value in values]
        self.update()

    def make_row(self, value):
        row = self.factory(self.fields, value, lambda event: self.remove(row), self.change)
        return row

    def append(self, value):
        self.items.append(self.make_row(value))
        self.update()
        self.change()

    def remove(self, row):
        self.items.remove(row)
        self.update()
        self.change()

    def update(self):
        self.content.objects = [item.view for item in self.items]
        self.content.visible = bool(self.items)
        self.add.disabled = not self.fields

    def values(self):
        return [item.get() for item in self.items]


class ChartTimeFields:
    def __init__(self):
        self.period = _select("Период", PERIOD_MODES, "all")
        self.grain = _select("Разбивка", {}, None)
        self.count = pn.widgets.IntInput(label="Количество", value=12, start=1, sizing_mode=STRETCH)
        self.unit = _select("Единица периода", period_units("date"), "month")
        self.include_current = pn.widgets.Checkbox(label="Включить текущий период", value=False)
        self.from_date = RussianDatePicker(label="С даты", sizing_mode=STRETCH)
        self.to_date = RussianDatePicker(label="По дату", sizing_mode=STRETCH)
        self.relative = pn.Column(pn.Row(self.count, self.unit), self.include_current, visible=False)
        self.dates = pn.Row(self.from_date, self.to_date, visible=False)
        self.view = pn.Column(self.period, self.relative, self.dates, self.grain,
                              visible=False, margin=0, sizing_mode=STRETCH)
        self.widgets = (self.period, self.count, self.unit, self.include_current,
                        self.from_date, self.to_date, self.grain)
        self.period.param.watch(self.update_period_fields, "value")

    def update_period_fields(self, event=None):
        self.relative.visible = self.period.value == "previous"
        self.dates.visible = self.period.value == "range"

    def configure(self, kind, grain=None, period=None, *, inherit=False):
        choices = grain_options(kind)
        self.view.visible = bool(choices)
        if not choices:
            return
        self.default_period = period or ViewPeriod("all")
        self.initial_mode = self.default_period.mode
        self.initial_grain = grain
        modes = PERIOD_MODES
        if inherit:
            label = next(name for name, value in choices.items() if value == grain)
            modes = {f"По умолчанию · {self.default_period.label()}": "default", **modes}
            choices = {f"По умолчанию · {label}": DEFAULT_GRAIN, **choices}
            self.initial_mode = "default"
            self.initial_grain = DEFAULT_GRAIN
        self.period.param.update(options=modes, value=self.initial_mode)
        self.grain.param.update(options=choices, value=self.initial_grain)
        units = period_units(kind)
        self.initial_unit = self.default_period.unit if self.default_period.unit in units.values() else "month"
        self.unit.param.update(options=units, value=self.initial_unit)
        self.reset()

    def reset(self):
        period = self.default_period
        self.period.value = self.initial_mode
        self.grain.value = self.initial_grain
        self.count.value = period.count if period.mode == "previous" else 12
        self.unit.value = self.initial_unit
        self.include_current.value = period.include_current
        self.from_date.value = period.from_date
        self.to_date.value = period.to_date
        self.update_period_fields()

    def selection(self):
        mode = self.period.value
        period = None if mode == "default" else ViewPeriod(
            mode=mode, count=self.count.value, unit=self.unit.value,
            include_current=self.include_current.value,
            from_date=self.from_date.value, to_date=self.to_date.value,
        )
        return period, self.grain.value


class ChartBuilder:
    def __init__(self, source, on_build):
        self.source = source
        self.closed = False
        self.revision = 0
        self.table_request = 0
        self.fields_table = None
        self.fields = {}
        self.table = _select("Таблица PostgreSQL", {"Выберите таблицу": None}, None, disabled=True)
        self.filters = Rows(FilterRow, lambda fields: Condition(next(iter(fields)), "eq"),
                            "Условие", self.changed)
        self.metrics = Rows(MetricRow, lambda fields: Metric("count"), "Показатель", self.changed)
        self.groups = Rows(GroupRow, lambda fields: Group(next(iter(fields)), "month"),
                           "Группировка", self.changed)
        self.match = _select("Выполнить", {"Все условия (И)": False, "Любое условие (ИЛИ)": True},
                             False, visible=False)
        self.time_axis = None
        self.time_fields = ChartTimeFields()
        self.time_hint = pn.pane.Markdown("Выберите поле с датой для оси X в разделе «Сводка».")
        self.chart = _select("Вид графика", CHARTS, "stacked")
        self.anchor_year = pn.widgets.IntInput(label="Опорный год", value=None, placeholder="Текущий год",
                                               start=2, end=9998, sizing_mode=STRETCH)
        self.previous_years = _select("Предыдущих лет", {str(count): count for count in range(1, 4)}, 1)
        self.comparison_grain = _select("Разбивка", {"Месяц": "month"}, "month", disabled=True)
        self.comparison_view = pn.Column(pn.Row(self.anchor_year, self.previous_years), self.comparison_grain,
                                         visible=False, sizing_mode=STRETCH)
        self.metric = _select("Показатель", {}, None, disabled=True)
        self.secondary = _select("Показатель для линии", {}, None, visible=False)
        self.scale = _select("Шкала Y", {"Линейная": False, "Степенная (√)": True}, True)
        self.labels = pn.widgets.Checkbox(label="Значения внутри столбцов", value=True)
        self.total_labels = pn.widgets.Checkbox(label="Итоги над столбцами", value=True)
        self.notice = pn.pane.Alert("", visible=False, sizing_mode=STRETCH)
        self.run_button = _button("Построить график", primary=True, disabled=True)
        self.run_button.on_click(on_build)
        self.time_fields.grain.param.watch(self.change_axis_grain, "value")
        for widget in (self.match, self.chart, self.metric, self.secondary, self.scale,
                       self.labels, self.total_labels, self.anchor_year, self.previous_years, self.comparison_grain,
                       *self.time_fields.widgets):
            widget.param.watch(self.changed, "value")

    def show_notice(self, message="", kind="warning"):
        self.notice.param.update(object=escape(message), alert_type=kind, visible=bool(message))

    async def load(self, saved):
        try:
            tables = await asyncio.to_thread(self.source.tables)
        except DB_ERRORS:
            LOGGER.exception("Не удалось загрузить таблицы для графика")
            if not self.closed:
                self.show_notice("Не удалось загрузить таблицы PostgreSQL.", "danger")
            return
        if self.closed:
            return
        self.table.options = {"Выберите таблицу": None, **tables}
        selected = saved["table"] if saved and saved["table"] in tables.values() else None
        if selected is not None:
            self.table.value = selected
            await self.load_fields(selected, saved)
        if not self.closed:
            self.table.param.watch(self.change_table, "value")
            self.table.disabled = not tables
            if not tables:
                self.show_notice("Нет доступных рабочих таблиц PostgreSQL.")
            elif saved and selected is None:
                self.show_notice("Сохранённый источник недоступен. Выберите таблицу.")

    async def change_table(self, event):
        await self.load_fields(event.new)

    async def load_fields(self, table, saved=None):
        self.table_request += 1
        request = self.table_request
        self.fields_table = None
        self.set_fields({})
        self.show_notice()
        if table is None:
            return
        try:
            fields = await asyncio.to_thread(self.source.fields, table)
        except ((ValueError,) + DB_ERRORS):
            LOGGER.exception("Не удалось загрузить поля графика")
            if not self.closed and table == self.table.value and request == self.table_request:
                self.show_notice("Не удалось загрузить поля таблицы.", "danger")
            return
        if self.closed or table != self.table.value or request != self.table_request:
            return
        self.fields_table = table
        self.set_fields(fields, saved if fields else None)
        if not fields:
            self.show_notice("В таблице нет поддерживаемых полей.")

    def set_fields(self, fields, saved=None):
        self.fields = fields
        filters = [Condition(**item) for item in saved["filters"]] if saved else []
        groups = [Group(**item) for item in saved["groups"]] if saved else []
        metrics = [Metric(**item) for item in saved["metrics"]] if saved else []
        valid_filters = [item for item in filters
                         if item.field in fields and item.operator in fields[item.field].operators]
        valid_groups = [
            item for item in groups if item.field in fields and (
                item.grain is None or item.grain in grain_options(fields[item.field].kind).values()
            )
        ]
        valid_metrics = [
            item for item in metrics
            if item.operation == "count" or (
                item.operation in AGGREGATES and item.field in fields and
                (item.operation in {"count_values", "distinct"} or fields[item.field].kind == "number")
            )
        ]
        self.filters.set(fields, valid_filters)
        self.groups.set(fields, valid_groups)
        self.metrics.set(fields, valid_metrics or ([Metric("count")] if fields else []))
        self.match.value = saved["match_any"] if saved else False
        self.changed()
        if saved:
            if self.time_axis and valid_groups[0] == groups[0]:
                axis = valid_groups[0]
                self.time_fields.configure(fields[axis.field].kind, axis.grain, configured_period(saved))
            preview = saved["preview"]
            if preview["chart"] in CHARTS.values():
                self.chart.value = preview["chart"]
            if preview["chart"] == YEAR_COMPARISON:
                comparison = YearComparison.from_configuration(preview["comparison"])
                self.anchor_year.value = comparison.anchor_year
                self.previous_years.value = comparison.previous_years
                if self.time_axis and valid_groups[0] == groups[0]:
                    self.comparison_grain.value = valid_groups[0].grain
            self.scale.value = preview["power"]
            self.labels.value, self.total_labels.value = _chart_labels(preview)
            for widget, key in ((self.metric, "metric"), (self.secondary, "secondary")):
                selected = metrics[preview[key]]
                if selected in valid_metrics:
                    widget.value = valid_metrics.index(selected)
            if (valid_filters, valid_groups, valid_metrics) != (filters, groups, metrics):
                self.show_notice("Поля таблицы изменились. Проверьте настройки перед построением.")

    def change_axis_grain(self, event):
        if self.time_axis is not None:
            self.time_axis[0].grain.value = event.new

    def changed(self, event=None):
        self.revision += 1
        self.match.visible = len(self.filters.items) > 1
        for index, item in enumerate(self.groups.items):
            item.set_primary(index == 0)
        first = self.groups.items[0] if self.groups.items else None
        kind = self.fields[first.field.value].kind if first else None
        axis = (first, first.field.value) if kind in DATE_KINDS else None
        if axis != self.time_axis:
            period = self.time_fields.selection()[0] if axis and self.time_axis else None
            self.time_axis = axis
            self.time_fields.configure(kind, first.grain.value if axis else None, period)
            choices = grain_options(kind)
            if choices:
                grain = self.comparison_grain.value
                self.comparison_grain.param.update(options=choices,
                                                   value=grain if grain in choices.values() else "month")
            self.comparison_grain.disabled = not choices
        comparison = self.chart.value == YEAR_COMPARISON
        self.time_fields.view.visible = axis is not None and not comparison
        self.time_hint.visible = axis is None
        self.comparison_view.visible = comparison
        self.secondary.visible = self.chart.value == "combo"
        self.scale.disabled = self.chart.value == "pie"
        self.total_labels.visible = self.chart.value not in {"pie", "line"}
        self.labels.label = {
            "pie": "Подписи значений", "line": "Подписи значений", "combo": "Значения внутри столбцов и на линии",
        }.get(self.chart.value, "Значения внутри столбцов")
        self.run_button.disabled = not self.fields or not self.metrics.items
        if event is not None and event.obj in (self.metric, self.secondary):
            return
        options = {}
        for index, item in enumerate(self.metrics.values()):
            label = metric_label(item, self.fields)
            if label in options:
                label = f"{label} ({index + 1})"
            options[label] = index
        for widget, default in ((self.metric, 0), (self.secondary, min(1, len(options) - 1))):
            if widget.options == options:
                continue
            selected = widget.value
            value = selected if selected in options.values() else (default if options else None)
            widget.param.update(options=options, value=value)
        self.metric.disabled = not options
        self.secondary.disabled = not options

    def configuration(self):
        comparison = self.chart.value == YEAR_COMPARISON
        period = self.time_fields.selection()[0] if self.time_axis and not comparison else None
        groups = self.groups.values()
        preview = {
            "chart": self.chart.value,
            "metric": self.metric.value,
            "secondary": self.secondary.value,
            "power": self.scale.value,
            "labels": self.labels.value,
            "total_labels": self.total_labels.value,
        }
        if comparison:
            preview["comparison"] = asdict(YearComparison(self.anchor_year.value, self.previous_years.value))
            if self.time_axis:
                groups[0] = replace(groups[0], grain=self.comparison_grain.value, reference=None)
        return {
            "table": self.table.value,
            "filters": [asdict(item) for item in self.filters.values()],
            "match_any": self.match.visible and self.match.value,
            "metrics": [asdict(item) for item in self.metrics.values()],
            "groups": [asdict(item) for item in groups],
            "months": 0,
            "period": period.to_configuration() if period is not None else None,
            "preview": preview,
        }

    def view(self):
        return pn.Column(
            pn.pane.Markdown("## Настроить график", margin=0),
            _section("Данные", self.table),
            _section("Фильтры", self.filters.content, self.match, self.filters.add),
            _section("Сводка", self.metrics.content, self.metrics.add,
                     self.groups.content, self.groups.add),
            _section("Период и разбивка", self.time_fields.view, self.comparison_view, self.time_hint),
            _section("Предпросмотр", self.chart, pn.Row(self.metric, self.secondary),
                     self.scale, self.labels, self.total_labels),
            self.notice, self.run_button,
            margin=12, sizing_mode=STRETCH,
        )


class ChartViewFilters:
    def __init__(self, on_apply, on_reset):
        self.time_fields = ChartTimeFields()
        months = {name: month for month, name in enumerate(MONTH_NAMES, 1)}
        self.comparison_period = _select("Период", {"По месяцам": "months", "Диапазон дат": "range"}, "months")
        self.first_month = _select("С месяца", months, 1)
        self.last_month = _select(
            "По месяц", {"По умолчанию": DEFAULT_END_MONTH, **months}, DEFAULT_END_MONTH,
        )
        self.comparison_from = RussianDatePicker(label="С даты", sizing_mode=STRETCH)
        self.comparison_to = RussianDatePicker(label="По дату", sizing_mode=STRETCH)
        self.comparison_months = pn.Row(self.first_month, self.last_month)
        self.comparison_dates = pn.Row(self.comparison_from, self.comparison_to, visible=False)
        self.comparison_grain = _select("Разбивка", {}, DEFAULT_GRAIN)
        self.comparison_view = pn.Column(self.comparison_period, self.comparison_months, self.comparison_dates,
                                         self.comparison_grain,
                                         visible=False, sizing_mode=STRETCH)
        self.comparison_period.param.watch(self.update_comparison_period, "value")
        self.apply = _button("Применить", primary=True)
        self.reset = _button("Сбросить")
        self.apply.on_click(on_apply)
        self.reset.on_click(on_reset)
        self.notice = pn.pane.Alert("Загружаются настройки графика…", alert_type="info")
        self.form = pn.Column(
            self.time_fields.view, self.comparison_view,
            pn.Row(self.apply, self.reset), visible=False, sizing_mode=STRETCH,
        )
        self.view = pn.Column(pn.pane.Markdown("## Фильтр", margin=0),
                              self.form, self.notice, margin=12, sizing_mode=STRETCH)

    def show_notice(self, message="", kind="warning"):
        self.notice.param.update(object=escape(message), alert_type=kind, visible=bool(message))

    def update_comparison_period(self, event=None):
        date_range = self.comparison_period.value == "range"
        self.comparison_months.visible = not date_range
        self.comparison_dates.visible = date_range

    def configure(self, config=None, kind=None):
        self.form.visible = kind in DATE_KINDS
        if not self.form.visible:
            self.show_notice("Выбор периода и разбивки доступен для графиков с датой по оси X.", "info")
            return
        comparison = config["preview"]["chart"] == YEAR_COMPARISON
        grain = config["groups"][0]["grain"]
        self.comparison_view.visible = comparison
        if comparison:
            self.time_fields.view.visible = False
            year_comparison = YearComparison.from_configuration(config["preview"]["comparison"])
            period = year_comparison.resolve()
            months = period.months
            anchor = period.years[-1]
            last_month = months[-1] if months else 1
            next_month = date(anchor + 1, 1, 1) if last_month == 12 else date(anchor, last_month + 1, 1)
            self.comparison_start = date(anchor, 1, 1)
            self.comparison_end = next_month - timedelta(days=1) if months else self.comparison_start
            self.comparison_period.param.update(
                options={"По месяцам": "months", f"Диапазон дат · {anchor}": "range"}, value="months",
            )
            label = MONTH_NAMES[months[-1] - 1] if months else "нет завершённых месяцев"
            self.last_month.param.update(
                options={f"По умолчанию · {label}": DEFAULT_END_MONTH, **self.first_month.options},
                value=DEFAULT_END_MONTH,
            )
            choices = grain_options(kind)
            label = next(name for name, value in choices.items() if value == grain)
            self.comparison_grain.param.update(options={f"По умолчанию · {label}": DEFAULT_GRAIN, **choices},
                                               value=DEFAULT_GRAIN)
            self.clear()
        else:
            self.time_fields.configure(kind, grain, configured_period(config), inherit=True)
        self.show_notice()

    def clear(self):
        if self.comparison_view.visible:
            self.comparison_period.value = "months"
            self.first_month.value = 1
            self.last_month.value = DEFAULT_END_MONTH
            self.comparison_from.value = self.comparison_start
            self.comparison_to.value = self.comparison_end
            self.comparison_grain.value = DEFAULT_GRAIN
        else:
            self.time_fields.reset()
        self.show_notice()

    def selection(self):
        if self.comparison_view.visible:
            if self.comparison_period.value == "range":
                return {"comparison_dates": (self.comparison_from.value, self.comparison_to.value),
                        "grain_override": self.comparison_grain.value}
            return {"comparison_months": (self.first_month.value, self.last_month.value or None),
                    "grain_override": self.comparison_grain.value}
        period, grain = self.time_fields.selection()
        return {"period": period, "grain_override": grain}

    @property
    def busy(self):
        return self.apply.loading or self.reset.loading

    def set_loading(self, button, loading):
        button.loading = loading
        for widget in (self.apply, self.reset, self.comparison_period, self.first_month, self.last_month,
                       self.comparison_from, self.comparison_to, self.comparison_grain,
                       *self.time_fields.widgets):
            widget.disabled = loading


def _calculate(source, config, *, show_sql, period=None, grain_override=DEFAULT_GRAIN,
               comparison_months=None, comparison_dates=None):
    validate_chart_configuration(config)
    settings = config["preview"]
    chart = settings["chart"]
    if chart not in CHARTS.values():
        raise ValueError("Выберите поддерживаемый вид графика.")
    if chart == "combo" and settings["metric"] == settings["secondary"]:
        raise ValueError("Для столбцов и линии выберите разные показатели из сводки.")
    groups = [Group(**item) for item in config["groups"]]
    if grain_override != DEFAULT_GRAIN:
        if not groups:
            raise ValueError("Для выбора разбивки нужна дата по оси X.")
        groups[0] = replace(groups[0], grain=grain_override)
    comparison = None
    if chart == YEAR_COMPARISON:
        comparison = YearComparison.from_configuration(settings["comparison"]).resolve(
            comparison_months, date_range=comparison_dates,
        )
        period = comparison
        groups[0] = replace(groups[0], reference=None)
    elif period is None:
        period = ViewPeriod.from_configuration(config.get("period"))
    query, sql_text, rows, reference_names = source.execute(
        config["table"], [Condition(**item) for item in config["filters"]],
        [Metric(**item) for item in config["metrics"]], groups,
        match_any=config["match_any"], months=config["months"], show_sql=show_sql, period=period,
    )
    if len(rows) > RESULT_LIMIT:
        raise ValueError(f"В сводке больше {RESULT_LIMIT} строк. Сузьте фильтр или укрупните группировку.")
    preview = None
    if rows:
        labels, total_labels = _chart_labels(settings)
        preview = make_preview(rows, query, groups, chart, settings["metric"], settings["secondary"],
                               power=settings["power"], labels=labels,
                               reference_names=reference_names, comparison=comparison)
        preview["totalLabels"] = total_labels
    headings = []
    used_headings = set()
    for label in (*query.group_labels, *query.metric_labels):
        heading, index = label, 2
        while heading in used_headings:
            heading = f"{label} ({index})"
            index += 1
        headings.append(heading)
        used_headings.add(heading)
    frame = pd.DataFrame(
        ([str(value) if isinstance(value, (date, Decimal)) else value for value in row] for row in rows),
        columns=headings,
    )
    grouped = groups[1:] if comparison is not None else groups
    for index, group in enumerate(grouped, start=2 if comparison is not None else 0):
        names = reference_names.get(group)
        if names:
            column = headings[index]
            frame[column] = [
                names.get(row[index]) or value
                for row, value in zip(rows, frame[column], strict=True)
            ]
    if comparison is not None:
        grain = groups[0].grain
        if grain == "year":
            frame = frame.drop(columns=headings[1])
        elif grain in {None, "minute", "hour", "day", "week"}:
            frame[headings[1]] = [comparison_label(row[1], grain, row[0] if grain != "week" else None) for row in rows]
    frame.attrs["metric_columns"] = headings[len(query.group_labels):]
    frame.attrs["axis_kind"] = query.axis_kind
    return preview, frame, sql_text


class ChartPage:
    def __init__(self, pool, context):
        self.pool = pool
        self.page_id = context["page"]["id"]
        self.user_id = context["user_id"]
        self.is_admin = bool(context.get("is_admin"))
        self.source = ChartData(pool, context)
        self.saved = None
        self.closed = False
        self.document = pn.state.curdoc
        self.status = pn.pane.Alert("Загружаются настройки графика…", alert_type="info")
        self.chart = EChartsPreview(sizing_mode="stretch_both", margin=0)
        self.visual = pn.Column(self.status, sizing_mode="stretch_both", margin=0)
        self.data = pn.widgets.Tabulator(pd.DataFrame(), show_index=False, pagination="local",
                                         page_size=20, sizing_mode="stretch_both", disabled=True,
                                         header_filters=True)
        # Tabulator при обновлении может потерять grid-area, заданный вкладками.
        data_view = pn.Column(self.data, sizing_mode="stretch_both", margin=0)
        tabs = [("График", self.visual), ("Данные", data_view)]
        self.editor = None
        if self.is_admin:
            self.editor = pn.widgets.CodeEditor(language="sql", value="", readonly=True,
                                                sizing_mode="stretch_both")
            copy_sql = _button("Копировать SQL", align="end")
            copy_sql.js_on_click(args={"editor": self.editor},
                                 code="if (editor.value) navigator.clipboard?.writeText(editor.value)")
            tabs.append(("SQL", pn.Column(copy_sql, self.editor, sizing_mode="stretch_both")))
        self.tabs = pn.Tabs(*tabs, sizing_mode="stretch_both", margin=0)
        self.filter_button = pmui.IconButton(
            icon="filter_alt", description="Фильтр", margin=0, width=40, height=40, sizing_mode="fixed",
        )
        self.view_filters = ChartViewFilters(self.apply_view_filters, self.reset_view_filters)
        self.drawer = create_filter_drawer(self.view_filters.view, self.filter_button, variant="persistent")
        self.builder = None
        self.settings_button = None
        if self.is_admin:
            self.settings_button = pmui.IconButton(
                icon="settings", description="Настроить график", margin=0,
                width=40, height=40, sizing_mode="fixed",
            )
            self.builder = ChartBuilder(self.source, self.build)
            create_filter_drawer(self.builder.view(), self.settings_button, size=580, drawer=self.drawer)
        self.drawer.sizing_mode = "stretch_height"
        # Содержимое прокручивается внутри панели, а не во внешнем контейнере Drawer.
        self.drawer.scroll = False
        self.drawer.stylesheets = [
            *self.drawer.stylesheets,
            ":host { position: absolute !important; top: 0; right: 0; height: 100%; max-width: 100%; }",
        ]
        self.drawer.sx = {"position": "absolute", "height": "100%", "maxWidth": "100%"}

    def close(self):
        self.closed = True
        if self.builder:
            self.builder.closed = True
        if self.document is not None:
            self.document.session_destroyed_callbacks.discard(self.on_session_destroyed)

    def on_session_destroyed(self, session_context):
        self.close()

    def show_status(self, message, kind="info"):
        self.status.param.update(object=escape(message), alert_type=kind)
        self.visual.objects = [self.status]

    def show_result(self, result):
        preview, frame, sql_text = result
        update_tabulator_configuration(self.data, {
            "columns": [{"field": column, "sorter": "number"}
                        for column in frame.attrs.get("metric_columns", ())],
        })
        self.data.value = frame
        if self.editor is not None:
            self.editor.value = sql_text.strip() + ";" if sql_text else ""
        if preview is None:
            self.show_status("По заданным условиям нет данных.")
        else:
            self.chart.data = preview
            self.visual.objects = [self.chart]

    async def load(self):
        try:
            saved = await asyncio.to_thread(load_chart_configuration, self.pool, self.page_id)
        except DB_ERRORS:
            LOGGER.exception("Не удалось загрузить настройки графика")
            if not self.closed:
                self.show_status("Не удалось загрузить настройки графика.", "danger")
                self.view_filters.configure()
            return
        if self.closed:
            return
        self.saved = saved
        form_config = saved
        if saved is None:
            message = ("Откройте «Настроить график», чтобы выбрать данные."
                       if self.is_admin else "График ещё не настроен.")
            self.show_status(message)
            self.view_filters.configure()
        else:
            try:
                validate_chart_configuration(saved)
            except ValueError:
                form_config = None
            self.show_status("Строится график…")
            try:
                result = await asyncio.to_thread(_calculate, self.source, saved, show_sql=self.is_admin)
            except ValueError as error:
                if not self.closed:
                    self.show_status(str(error), "warning")
                    self.view_filters.configure()
            except DB_ERRORS:
                LOGGER.exception("Не удалось выполнить сохранённый запрос графика")
                if not self.closed:
                    self.show_status("Не удалось построить график по сохранённым настройкам.", "danger")
                    self.view_filters.configure()
            else:
                if not self.closed:
                    self.show_result(result)
                    self.view_filters.configure(saved, result[1].attrs["axis_kind"])
        if self.builder and not self.closed:
            await self.builder.load(form_config)

    async def reset_view_filters(self, event):
        await self.apply_view_filters(event, reset=True)

    async def apply_view_filters(self, event, *, reset=False):
        filters = self.view_filters
        if (self.closed or not filters.form.visible or filters.busy
                or self.builder and self.builder.run_button.loading):
            return
        button = filters.reset if reset else filters.apply
        selection = {} if reset else filters.selection()
        filters.show_notice()
        filters.set_loading(button, True)
        try:
            result = await asyncio.to_thread(
                _calculate, self.source, self.saved, show_sql=self.is_admin,
                **selection,
            )
        except ValueError as error:
            if not self.closed:
                filters.show_notice(str(error), "danger")
            return
        except DB_ERRORS:
            LOGGER.exception("Не удалось применить фильтры графика")
            if not self.closed:
                filters.show_notice("Не удалось построить график. Попробуйте сузить период.", "danger")
            return
        finally:
            if not self.closed:
                filters.set_loading(button, False)
        if not self.closed:
            if reset:
                filters.clear()
            self.show_result(result)
            self.tabs.active = 0
            self.drawer.open = False

    async def build(self, event):
        builder = self.builder
        if (self.closed or self.view_filters.busy or builder is None
                or builder.run_button.loading or builder.run_button.disabled):
            return
        if builder.table.value != builder.fields_table:
            return
        builder.run_button.loading = True
        builder.show_notice()
        revision = builder.revision
        config = builder.configuration()
        try:
            result = await asyncio.to_thread(_calculate, self.source, config, show_sql=True)
            if self.closed:
                return
            if revision != builder.revision:
                builder.show_notice("Настройки изменились. Постройте график ещё раз.")
                return
            await asyncio.to_thread(save_chart_configuration, self.pool, self.page_id,
                                    config, self.saved, self.user_id)
        except (ValueError, PermissionError) as error:
            if not self.closed:
                builder.show_notice(str(error), "danger")
            return
        except DB_ERRORS:
            LOGGER.exception("Не удалось построить или сохранить график")
            if not self.closed:
                builder.show_notice("Не удалось построить или сохранить график. Попробуйте ещё раз.", "danger")
            return
        finally:
            if not self.closed:
                builder.run_button.loading = False
        if not self.closed:
            self.saved = config
            self.show_result(result)
            self.view_filters.configure(config, result[1].attrs["axis_kind"])
            self.tabs.active = 0
            if revision == builder.revision:
                self.drawer.open = False
            else:
                builder.show_notice("Построен график с предыдущими настройками формы.")

    def view(self):
        buttons = [self.filter_button]
        if self.settings_button is not None:
            buttons.append(self.settings_button)
        toolbar = pmui.Row(
            pn.Spacer(sizing_mode=STRETCH), *buttons,
            sizing_mode=STRETCH, height=40,
            sx={"backgroundColor": "rgba(0, 0, 0, 0.14)", "borderRadius": 1},
        )
        workspace = pmui.Row(
            self.tabs, self.drawer, sizing_mode="stretch_both",
            styles={"position": "relative", "flex": "1 1 0", "min-height": "0", "overflow": "hidden"},
        )
        return pmui.Column(toolbar, workspace, margin=(8, 12),
                           sizing_mode="stretch_both", styles={"flex": "1 1 0", "min-height": "0"})


def create_page(context=None):
    if not context or not context.get("page") or not context.get("user_id"):
        return pn.pane.Alert("Откройте страницу графика из меню СТЭЙТ.", alert_type="warning")
    page = ChartPage(get_postgres_pool(), context)
    register_cleanup = context.get("register_page_cleanup")
    if callable(register_cleanup):
        register_cleanup(page.close)
    if page.document is not None and page.document.session_context is not None:
        page.document.on_session_destroyed(page.on_session_destroyed)
    pn.state.onload(page.load)
    return page.view()
