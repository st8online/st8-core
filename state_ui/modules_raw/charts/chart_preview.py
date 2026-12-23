# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Данные предпросмотра и компонент ECharts для страницы Panel."""

from datetime import date, datetime
from math import isfinite
from pathlib import Path

import panel as pn
import param
from panel.io.resources import get_dist_path
from panel.models.echarts import ECHARTS_VERSION

from .chart_periods import YEAR_COMPARISON


CHARTS = {
    "Столбцы с накоплением": "stacked", "Столбцы рядом": "grouped",
    "Линии": "line", "Круговая": "pie", "Столбцы и линии": "combo",
    "Сравнение периодов": YEAR_COMPARISON,
}
PALETTE = [
    "#6252CC", "#328BD0", "#19A79A", "#EA8763", "#AA70B9", "#E0AB39",
    "#59895F", "#CE587B", "#6579A9", "#915959", "#2F58B4", "#7D9E30",
    "#AC7136", "#A5558F", "#376572", "#C26725", "#74A6C5", "#A59ACB",
    "#8077AE", "#D48B92", "#747E37", "#82522D", "#479479", "#758996", "#A04870",
]
MONTHS = "янв. февр. март апр. май июнь июль авг. сент. окт. нояб. дек.".split()
MONTH_NAMES = "Январь Февраль Март Апрель Май Июнь Июль Август Сентябрь Октябрь Ноябрь Декабрь".split()
WEEKDAYS = "Понедельник Вторник Среда Четверг Пятница Суббота Воскресенье".split()


class EChartsPreview(pn.custom.JSComponent):
    data = param.Dict(default={})
    library = param.String()

    _esm = Path(__file__).with_name("echarts_view.js")

    def __init__(self, **params):
        # Библиотека доступна в статических ресурсах Panel даже при открытии модуля из меню.
        library = f"{get_dist_path(cdn=False)}bundled/echarts/echarts@{ECHARTS_VERSION}/dist/echarts.min.js"
        super().__init__(library=library, **params)


def group_value(value, grain=None, *, full_period=False):
    if value is None:
        return "(пусто)"
    if isinstance(value, date):
        if grain in {"minute", "hour"}:
            return value.strftime("%d.%m.%Y %H:%M")
        if grain == "month":
            month = MONTH_NAMES if full_period else MONTHS
            return f"{month[value.month - 1]} {value.year}"
        if grain == "quarter":
            suffix = "-й квартал" if full_period else " кв."
            return f"{(value.month - 1) // 3 + 1}{suffix} {value.year}"
        if grain == "year":
            return str(value.year)
        if isinstance(value, datetime) and not grain:
            return value.isoformat(sep=" ", timespec="auto")
        return value.strftime("%d.%m.%Y")
    if grain == "day_of_week":
        return WEEKDAYS[value - 1]
    if grain == "month_of_year":
        return (MONTH_NAMES if full_period else MONTHS)[value - 1]
    if grain == "quarter_of_year":
        return f"{value} кв."
    if grain == "hour_of_day":
        return f"{value:02d}:00"
    if grain == "minute_of_hour":
        return f"{value:02d} мин"
    if isinstance(value, bool):
        return "Да" if value else "Нет"
    if value == "":
        return "(пустая строка)"
    return str(value)


def _group_label(value, group, reference_names, *, full_period=False):
    name = reference_names.get(group, {}).get(value)
    return name or group_value(value, group.grain, full_period=full_period)


def _series_label(values, groups, reference_names):
    return " / ".join(_group_label(value, group, reference_names) for value, group in zip(values, groups))


def _unique_name(name, used):
    candidate, index = name, 2
    while candidate in used:
        candidate = f"{name} ({index})"
        index += 1
    used.add(candidate)
    return candidate


def _number(value):
    if value is None:
        return None
    value = float(value)
    if not isfinite(value):
        raise ValueError("В сводке есть значения, которые нельзя отобразить на графике.")
    return value


def _pie(rows, groups, metric, reference_names):
    values = [_number(row[len(groups) + metric]) for row in rows]
    if any(value is not None and value < 0 for value in values):
        raise ValueError("Для круговой диаграммы выберите показатель без отрицательных значений.")
    if not any(values):
        raise ValueError("У выбранного показателя нет положительных значений.")
    if sum(bool(value) for value in values) > 40:
        raise ValueError("Круговая диаграмма поддерживает до 40 секторов. Укрупните группировку или добавьте фильтр.")
    used = set()
    return [{"name": _unique_name(_series_label(row, groups, reference_names) or "Все строки", used),
             "value": value}
            for row, value in zip(rows, values) if value]


def comparison_label(value, grain, year=None):
    if grain == "year":
        return "Год" if year is None else str(year)
    if grain in {"month", "month_of_year"}:
        return MONTHS[value - 1] if year is None else f"{MONTH_NAMES[value - 1]} {year}"
    if grain in {None, "day", "hour", "minute"}:
        suffix = value[5:]
        if "." in suffix:
            suffix = suffix.rstrip("0").rstrip(".")
        day = f"{value[3:5]}.{value[:2]}"
        return f"{day}{suffix}" if year is None else f"{day}.{year:04d}{suffix}"
    if grain in {"week", "week_of_year"}:
        label = {0: "Начало января", 54: "Конец декабря"}.get(value, f"Нед. {value:02d}")
    else:
        label = group_value(value, "quarter_of_year" if grain == "quarter" else grain)
    return label if year is None else f"{label} · {year}"


def _year_comparison(rows, groups, metric, title, reference_names, period):
    grain = groups[0].grain
    if grain in {"month", "month_of_year"}:
        slots = period.months
    elif grain in {"quarter", "quarter_of_year"}:
        slots = range((period.months.start - 1) // 3 + 1, (period.months[-1] - 1) // 3 + 2)
    else:
        slots = sorted({row[1] for row in rows})
    if len(slots) > 366:
        raise ValueError("Для сравнения доступно до 366 интервалов. Сузьте период или укрупните разбивку.")

    positions = [(year, slot) for slot in slots for year in period.years]
    values_by_series = {}
    size = len(groups) + 1
    for row in rows:
        values = values_by_series.setdefault(tuple(row[2:size]), {})
        values[row[0], row[1]] = _number(row[size + metric])
    if len(values_by_series) > 50:
        raise ValueError("Для сравнения доступно до 50 серий. Сузьте фильтр или укрупните группировку.")
    if all(value is None for values in values_by_series.values() for value in values.values()):
        raise ValueError("У выбранного показателя нет значений.")

    used = set()
    series = []
    for key, values in values_by_series.items():
        name = _series_label(key, groups[1:], reference_names) or title
        series.append({"name": _unique_name(name, used), "values": [values.get(position) for position in positions]})
    return {
        "categories": [comparison_label(slot, grain) for slot in slots],
        "periods": [comparison_label(slot, grain, year) for year, slot in positions],
        "years": list(period.years),
        "groupTitle": " → ".join(map(str, period.years)),
        "series": series,
    }


def make_preview(rows, query, groups, chart, metric, secondary, *, power, labels,
                 reference_names=None, comparison=None):
    reference_names = reference_names or {}
    title = query.metric_labels[metric]
    preview = {"kind": chart, "metricTitle": title, "labels": labels, "power": power, "colors": PALETTE}
    if chart == "pie":
        return {**preview, "slices": _pie(rows, groups, metric, reference_names)}
    if chart == YEAR_COMPARISON:
        return {**preview, **_year_comparison(rows, groups, metric, title, reference_names, comparison)}

    size = len(groups)
    keys = list(dict.fromkeys(row[0] if size else None for row in rows))
    series = {}
    for row in rows:
        key = row[0] if size else None
        series.setdefault(tuple(row[1:size]), {})[key] = row[size:]
    if len(keys) > 250 or len(series) > 50:
        raise ValueError("Для графика доступно до 250 категорий по X и 50 серий. Сузьте фильтр или укрупните группировку.")
    if all(row[size + metric] is None for row in rows):
        raise ValueError("У выбранного показателя нет значений.")

    has_line = chart == "combo"
    second_title = query.metric_labels[secondary] if has_line else None
    datasets = []
    used = set()
    for series_key, data in series.items():
        label = _series_label(series_key, groups[1:], reference_names)
        entry = {
            "name": _unique_name(label or title, used),
            "values": [_number(data[key][metric]) if key in data else None for key in keys],
        }
        if has_line:
            line_name = f"{label} · {second_title}" if label else second_title
            entry["lineName"] = _unique_name(line_name, used)
            entry["lineValues"] = [_number(data[key][secondary]) if key in data else None for key in keys]
        datasets.append(entry)
    if groups:
        axis = groups[0]
        names = [_group_label(key, axis, reference_names) for key in keys]
        if reference_names.get(axis):
            used = set()
            categories = [_unique_name(name, used) for name in names]
            periods = categories
        else:
            categories = names
            periods = [_group_label(key, axis, reference_names, full_period=True) for key in keys]
    else:
        categories = periods = ["Все строки"]
    return {
        **preview, "groupTitle": query.group_labels[0] if groups else "",
        "secondaryTitle": second_title, "series": datasets,
        "categories": categories, "periods": periods,
    }
