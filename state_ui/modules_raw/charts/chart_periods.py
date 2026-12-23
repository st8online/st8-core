# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Периоды выборки и временные группировки графиков."""

from dataclasses import dataclass
from datetime import date, timedelta

from psycopg import sql


DATE_KINDS = {"date", "timestamp"}
DEFAULT_GRAIN = "default"
YEAR_COMPARISON = "year_comparison"
PERIOD_UNITS = {
    "часов": "hour", "дней": "day", "недель": "week",
    "месяцев": "month", "кварталов": "quarter", "лет": "year",
}
PERIOD_MODES = {"Предыдущие периоды": "previous", "Диапазон дат": "range", "Всё время": "all"}
UNIT_FORMS = {
    "hour": ("час", "часа", "часов"), "day": ("день", "дня", "дней"),
    "week": ("неделя", "недели", "недель"), "month": ("месяц", "месяца", "месяцев"),
    "quarter": ("квартал", "квартала", "кварталов"), "year": ("год", "года", "лет"),
}
TIME_UNITS = {
    "Минута": "minute", "Час": "hour", "День": "day", "Неделя": "week",
    "Месяц": "month", "Квартал": "quarter", "Год": "year",
}
CYCLE_UNITS = {
    "Минута часа": ("minute_of_hour", "minute"),
    "Час дня": ("hour_of_day", "hour"),
    "День недели": ("day_of_week", "isodow"),
    "День месяца": ("day_of_month", "day"),
    "День года": ("day_of_year", "doy"),
    "Неделя года": ("week_of_year", "week"),
    "Месяц года": ("month_of_year", "month"),
    "Квартал года": ("quarter_of_year", "quarter"),
}
TIME_ONLY = {"minute", "hour", "minute_of_hour", "hour_of_day"}


def grain_options(kind):
    if kind not in DATE_KINDS:
        return {}
    options = {**TIME_UNITS, **{name: grain for name, (grain, _) in CYCLE_UNITS.items()},
               "Без разбивки на интервалы": None}
    return {name: grain for name, grain in options.items()
            if kind == "timestamp" or grain not in TIME_ONLY}


def period_units(kind):
    return {label: unit for label, unit in PERIOD_UNITS.items()
            if kind == "timestamp" or unit != "hour"}


def time_group_expression(column, grain, kind):
    label = next((name for name, key in grain_options(kind).items() if key == grain), None)
    if label is None:
        raise ValueError("Разбивка недоступна для поля по оси X.")
    if grain in TIME_UNITS.values():
        expression = sql.SQL("DATE_TRUNC({}, {})").format(sql.Literal(grain), column)
    else:
        part = next(part for key, part in CYCLE_UNITS.values() if key == grain)
        expression = sql.SQL("EXTRACT({} FROM {})::integer").format(sql.SQL(part), column)
    return expression, label


def comparison_group_expressions(column, grain, kind):
    choices = {value: label for label, value in grain_options(kind).items()}
    if grain not in choices:
        raise ValueError("Выберите разбивку, доступную для поля даты по оси X.")
    year = sql.SQL("EXTRACT(YEAR FROM {})::integer").format(column)
    if grain == "year":
        bucket = sql.SQL("1")
    elif grain == "week":
        # Крайние дни календарного года остаются в своих годовых выборках.
        bucket = sql.SQL("CASE WHEN EXTRACT(ISOYEAR FROM {date}) < {year} THEN 0 "
                         "WHEN EXTRACT(ISOYEAR FROM {date}) > {year} THEN 54 "
                         "ELSE EXTRACT(WEEK FROM {date})::integer END").format(date=column, year=year)
    elif grain in {None, "minute", "hour", "day"}:
        patterns = {"minute": "MM-DD HH24:MI", "hour": 'MM-DD HH24":00"', "day": "MM-DD",
                    None: "MM-DD HH24:MI:SS.US" if kind == "timestamp" else "MM-DD"}
        bucket = sql.SQL("TO_CHAR({}, {})").format(column, sql.Literal(patterns[grain]))
    else:
        cycle = {"month": "month_of_year", "quarter": "quarter_of_year"}.get(grain, grain)
        bucket, _ = time_group_expression(column, cycle, kind)
    return (year, "Год"), (bucket, "Дата" if grain is None else choices[grain])


@dataclass(frozen=True)
class YearComparison:
    anchor_year: int | None = None
    previous_years: int = 1

    @classmethod
    def from_configuration(cls, value):
        if not isinstance(value, dict) or value.keys() != {"anchor_year", "previous_years"}:
            raise ValueError("Укажите опорный год и количество предыдущих лет.")
        year, count = value["anchor_year"], value["previous_years"]
        if type(count) is not int or not 1 <= count <= 3:
            raise ValueError("Выберите от одного до трёх предыдущих лет.")
        if year is not None and (type(year) is not int or not count < year <= 9998):
            raise ValueError(f"Укажите опорный год от {count + 1} до 9998.")
        return cls(year, count)

    def resolve(self, months=None, *, date_range=None, today=None):
        today = today or date.today()
        year = self.anchor_year or today.year
        years = range(year - self.previous_years, year + 1)
        if date_range is not None:
            start, end = date_range
            if start is None or end is None or start.year != year or end.year != year or start > end:
                raise ValueError(f"Укажите даты начала и окончания в пределах опорного {year} года.")
            return YearComparisonPeriod(years, range(start.month, end.month + 1), date_range)
        first, last = months or (1, None)
        if type(first) is not int or not 1 <= first <= 12 or (
            last is not None and (type(last) is not int or not 1 <= last <= 12)
        ):
            raise ValueError("Выберите месяцы сравнения.")
        if last is None:
            last = today.month - 1 if year == today.year else 12
        if first > max(last, 1):
            raise ValueError("Выберите месяцы сравнения в порядке от начала к концу.")
        return YearComparisonPeriod(years, range(first, last + 1))


def _comparison_date(year, day, *, after=False):
    try:
        actual = day.replace(year=year)
    except ValueError:
        # В невисокосном году граница 29 февраля указывает на начало 1 марта.
        return date(year, 3, 1)
    return actual + timedelta(days=1) if after else actual


@dataclass(frozen=True)
class YearComparisonPeriod:
    years: range
    months: range
    date_range: tuple[date, date] | None = None

    def predicate(self, column, kind):
        if kind not in DATE_KINDS:
            raise ValueError("Для сравнения периодов выберите поле с датой по оси X.")
        if not self.months:
            return sql.SQL("FALSE"), ()
        ranges = []
        params = []
        for year in self.years:
            if self.date_range is None:
                first = date(year, self.months.start, 1)
                after = date(year + 1, 1, 1) if self.months.stop == 13 else date(year, self.months.stop, 1)
            else:
                start, end = self.date_range
                first, after = _comparison_date(year, start), _comparison_date(year, end, after=True)
            ranges.append(sql.SQL("({} >= %s AND {} < %s)").format(column, column))
            params.extend((first, after))
        return sql.SQL("({})").format(sql.SQL("\n  OR ").join(ranges)), tuple(params)


@dataclass(frozen=True)
class ViewPeriod:
    mode: str
    count: int = 1
    unit: str = "month"
    include_current: bool = False
    from_date: date | None = None
    to_date: date | None = None

    @classmethod
    def from_configuration(cls, value):
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ValueError("Некорректные настройки периода графика.")
        mode = value.get("mode")
        if mode == "all" and value.keys() == {"mode"}:
            return cls(mode)
        if mode == "previous" and value.keys() == {"mode", "count", "unit", "include_current"}:
            if (type(value["count"]) is int and value["count"] > 0
                    and value["unit"] in PERIOD_UNITS.values() and type(value["include_current"]) is bool):
                return cls(**value)
        if mode == "range" and value.keys() == {"mode", "from_date", "to_date"}:
            try:
                start = date.fromisoformat(value["from_date"])
                end = date.fromisoformat(value["to_date"])
            except (TypeError, ValueError):
                start = end = None
            if start is not None and start <= end:
                return cls(mode, from_date=start, to_date=end)
            raise ValueError("Укажите даты начала и окончания периода в правильном порядке.")
        raise ValueError("Некорректные настройки периода графика.")

    def to_configuration(self):
        if self.mode == "range":
            return {"mode": self.mode, "from_date": self.from_date.isoformat() if self.from_date else None,
                    "to_date": self.to_date.isoformat() if self.to_date else None}
        if self.mode == "previous":
            return {"mode": self.mode, "count": self.count, "unit": self.unit,
                    "include_current": self.include_current}
        return {"mode": self.mode}

    def label(self):
        if self.mode == "range":
            return f"{self.from_date:%d-%m-%Y} — {self.to_date:%d-%m-%Y}"
        if self.mode == "previous":
            tail = self.count % 10
            form = 0 if tail == 1 else 1 if 2 <= tail <= 4 else 2
            if 11 <= self.count % 100 <= 14:
                form = 2
            interval = f"{self.count} {UNIT_FORMS[self.unit][form]}"
            return f"{interval} и текущий период" if self.include_current else f"{interval} до текущего периода"
        return "Всё время"

    def predicate(self, column, kind):
        if kind not in DATE_KINDS:
            raise ValueError("Для выбора периода нужна дата по оси X.")
        if self.mode == "all":
            return None, ()
        if self.mode == "range":
            if self.from_date is None or self.to_date is None or self.from_date > self.to_date:
                raise ValueError("Укажите даты начала и окончания периода в правильном порядке.")
            return sql.SQL("{} >= %s::date AND {} < (%s::date + 1)").format(column, column), (
                self.from_date, self.to_date,
            )
        if self.mode != "previous" or self.unit not in period_units(kind).values():
            raise ValueError("Выберите единицу периода, доступную для поля по оси X.")
        if type(self.count) is not int or self.count < 1:
            raise ValueError("Укажите положительное количество единиц периода.")
        clock = sql.SQL("CURRENT_TIMESTAMP" if kind == "timestamp" else "CURRENT_DATE")
        boundary = sql.SQL("DATE_TRUNC({}, {})").format(sql.Literal(self.unit), clock)
        interval = sql.SQL("{}::interval").format(sql.Literal(
            "3 months" if self.unit == "quarter" else f"1 {self.unit}"
        ))
        end = sql.SQL("{} + {}").format(boundary, interval) if self.include_current else boundary
        return sql.SQL("{} >= ({} - %s * {}) AND {} < ({})").format(
            column, boundary, interval, column, end,
        ), (self.count,)


def configured_period(config):
    period = ViewPeriod.from_configuration(config.get("period"))
    if period is not None:
        return period
    months = config.get("months", 0)
    return ViewPeriod("previous", count=months) if months > 0 else ViewPeriod("all")
