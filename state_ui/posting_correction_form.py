# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Формы корректировки кассовых и банковских проводок общего реестра."""

import math
from datetime import datetime

import panel as pn
import panel_material_ui as pmui
from pymongo.errors import PyMongoError
from psycopg import Error as PostgresError

from app_common import (
    DEFAULT_CALENDAR_VIEWS, DEFAULT_DATE_FORMAT, RussianDatePicker,
    TomSelectWidget, load_lookup_options, notify, parse_amount,
)
from app_db import get_user, new_id, save_postgres_posting_correction, write_action_log
from reestr_provodok_kassa import CASH_ACCOUNT, POSTING_FORM_FIELDS, save_posting_correction


BANK_FIELDS = (
    "create_prov", "otchetnyy_period", "stdds", "summa", "nomer_dokumenta",
    "tip_dokumenta", "description", "schetdt", "schetkt", "organizaciya", "manager",
)
BANK_ARTICLES = {
    "table": "sprstddsotchet", "_sid": "uid", "name": "name",
    "filtr": {"tip": "2", "dopstatya": False},
}
POSTGRES_BANK_ARTICLES = {**BANK_ARTICLES, "table": "spr_stdds_otchet"}
BANK_ACCOUNTS = {"table": "spr_scheta_1c", "_sid": "_sid", "name": "name"}
POSTGRES_ORGANIZATIONS = {"table": "spr_organizaciya", "_sid": "_sid", "name": "name"}
POSTGRES_COUNTERPARTIES = {"table": "spr_kontragent_man", "_sid": "_sid", "name": "name"}
DEFAULT_ORGANIZATION = "dc1a78e8-e897-11ec-8ee2-d85ed3554804"
LABELS = {
    "create_prov": "Дата проводки", "otchetnyy_period": "Отчетный период",
    "stdds": "New СтатьяДДС", "summa": "Сумма", "nomer_dokumenta": "Номер документа",
    "tip_dokumenta": "Тип документа", "description": "Описание проводки",
    "schetdt": "Дебет", "schetkt": "Кредит", "organizaciya": "Организация",
    "manager": "Менеджер", "kontragent": "Контрагент",
}


class PostingCorrectionForm:
    def __init__(self, database, collection, context, column_settings, cash_settings, on_saved,
                 *, postgres=False):
        self.database = database
        self.collection = collection
        self.context = context
        self.column_settings = column_settings
        self.cash_settings = cash_settings
        self.on_saved = on_saved
        self.postgres = postgres
        self.user_id = str(context.get("user_id") or "").strip()
        self.busy = False
        self.widgets = {}
        self.record = None
        self.dialog = pmui.Dialog(
            title="Корректировка проводки", open=False, show_close_button=True,
            close_on_click=False, width_option="md",
            sx={"& .MuiDialog-paper": {"maxHeight": "85vh"}},
        )
        self.save_button = pmui.Button(label="Сохранить", icon="save", color="primary")
        self.save_button.on_click(self.save)

    def setting(self, field):
        return next((item for item in self.column_settings() if item["field"] == field), {})

    def open(self, record):
        if record.get("istochnik") not in {"cash", "bank"} or not record.get("current_posting"):
            raise ValueError("Выберите актуальную кассовую или банковскую проводку.")
        self.record = record
        self._open_form()

    def open_new(self):
        self.record = None
        self._open_form()

    def _open_form(self):
        record = self.record or {}
        creating = self.record is None
        bank = creating or record["istochnik"] == "bank"
        self.dialog.title = "Создание проводки" if creating else "Корректировка проводки"
        user = self.context.get("user") or get_user(self.user_id) or {}
        cash_settings = self.cash_settings() if not bank else []
        widgets = {}
        for field in BANK_FIELDS if bank else POSTING_FORM_FIELDS:
            setting = self.setting(field)
            label = setting.get("title") or LABELS[field]
            if label == field:
                label = LABELS[field]
            value = record.get(field)
            if creating and field == "create_prov":
                value = datetime.now().date()
            elif creating and field == "organizaciya":
                value = DEFAULT_ORGANIZATION
            if field in {"kontragent", "organizaciya", "schetdt", "schetkt", "stdds"}:
                reference = setting.get("type_format")
                if self.postgres and field == "organizaciya" and not reference:
                    reference = POSTGRES_ORGANIZATIONS
                elif self.postgres and field == "kontragent" and not reference:
                    reference = POSTGRES_COUNTERPARTIES
                if field in {"schetdt", "schetkt"}:
                    reference = BANK_ACCOUNTS if bank else (next(
                        (item.get("type_format") for item in cash_settings if item["field"] == field), None,
                    ) or BANK_ACCOUNTS)
                elif field == "stdds":
                    reference = POSTGRES_BANK_ARTICLES if self.postgres else BANK_ARTICLES
                    label = LABELS[field]
                    value = None
                widget = TomSelectWidget(
                    label=label, data=load_lookup_options(self.database, reference),
                    value=value, multiple=False, popup_on_top=True,
                    sizing_mode="stretch_width",
                )
            elif field in {"create_prov", "otchetnyy_period"}:
                if isinstance(value, datetime):
                    value = value.date()
                widget = RussianDatePicker(
                    label=label, value=value,
                    date_format=setting.get("type_format") or DEFAULT_DATE_FORMAT,
                    views=setting.get("calendar_views") or DEFAULT_CALENDAR_VIEWS,
                    sizing_mode="stretch_width",
                )
            elif field == "description":
                widget = pmui.TextAreaInput(label=label, value=value or "", sizing_mode="stretch_width")
            else:
                if field == "manager":
                    value = user.get("name") or user.get("username") or self.user_id
                widget = pmui.TextInput(
                    label=label, value=str(value) if value is not None else "",
                    disabled=field == "manager", sizing_mode="stretch_width",
                    variant="standard" if field == "summa" else "outlined",
                )
            widget.margin = 0
            if not bank and field in {"create_prov", "summa"}:
                widget.align = ("start", "end")
            widgets[field] = widget
        self.widgets = widgets
        if not bank:
            self.credit_options = widgets["schetkt"].data
            for field in ("schetdt", "schetkt"):
                if not any(item["id"] == CASH_ACCOUNT for items in widgets[field].data.values() for item in items):
                    raise ValueError(f"В справочнике {field} отсутствует значение {CASH_ACCOUNT}.")
            widgets["schetdt"].param.watch(self.update_accounts, "value")
            self.update_accounts()
        self.initial_values = self.comparable(self.values())
        for widget in widgets.values():
            widget.param.watch(self.update_save_button, "value_input" if isinstance(widget, (pmui.TextInput, pmui.TextAreaInput)) else "value")
        cancel = pmui.Button(label="Отмена", variant="text")
        cancel.on_click(lambda event: setattr(self.dialog, "open", False))

        def row(first, second, **kwargs):
            return pn.Row(
                widgets[first], pn.Spacer(width=16), widgets[second],
                sizing_mode="stretch_width", margin=0, **kwargs,
            )

        if bank:
            rows = [row("create_prov", "otchetnyy_period")]
            if not creating:
                current_reference = self.setting("stdds").get("type_format")
                if self.postgres and (
                    not current_reference or
                    (isinstance(current_reference, dict) and
                     current_reference.get("table") == BANK_ARTICLES["table"])
                ):
                    current_reference = POSTGRES_BANK_ARTICLES
                options = load_lookup_options(self.database, current_reference)
                current_name = next((item["name"] for items in options.values() for item in items
                                     if str(item["id"]) == str(record.get("stdds"))), str(record.get("stdds") or ""))
                rows.append(pmui.TextInput(label="Текущая СтатьяДДС", value=current_name, disabled=True,
                                           sizing_mode="stretch_width"))
            rows += [widgets["stdds"], widgets["summa"],
                     row("nomer_dokumenta", "tip_dokumenta"), widgets["description"]]
        else:
            rows = [row("create_prov", "summa", align="end"), widgets["description"], widgets["kontragent"]]
        accounts_row = pn.Row(
            widgets["schetdt"], pn.Spacer(width=16), widgets["schetkt"],
            sizing_mode="stretch_width", margin=0,
        )
        self.dialog.objects = rows + [widgets["organizaciya"], accounts_row,
                                      widgets["manager"], pmui.Row(self.save_button, cancel)]
        for item in self.dialog.objects:
            item.margin = (8, 0, 4, 0)
        self.update_save_button()
        self.dialog.open = True

    def update_accounts(self, event=None):
        debit, credit = self.widgets["schetdt"], self.widgets["schetkt"]
        cash_debit = debit.value == CASH_ACCOUNT
        credit.data = {group: [item for item in items if (item["id"] != CASH_ACCOUNT) == cash_debit]
                       for group, items in self.credit_options.items()}
        credit.disabled = not cash_debit
        if not cash_debit:
            credit.value = CASH_ACCOUNT
        elif credit.value == CASH_ACCOUNT:
            credit.value = None

    def values(self):
        return {field: widget.value_input if isinstance(widget, (pmui.TextInput, pmui.TextAreaInput))
                else widget.value for field, widget in self.widgets.items()}

    def comparable(self, values):
        result = {field: value for field, value in values.items() if field != "manager"}
        result["summa"] = parse_amount(result["summa"])
        if self.record is not None and self.record["istochnik"] == "bank":
            result["stdds"] = result["stdds"] if result["stdds"] is not None else self.record.get("stdds")
        return result

    def validate(self, values):
        required = ["create_prov", "summa", "organizaciya", "schetdt", "schetkt"]
        if self.record is None:
            required.append("stdds")
        for field in required:
            value = values[field]
            if value is None or (isinstance(value, str) and not value.strip()):
                raise ValueError(f"Заполните обязательное поле «{LABELS[field]}».")
        amount = parse_amount(values["summa"])
        if amount is None or not math.isfinite(amount):
            raise ValueError("Укажите корректную сумму.")
        if self.record is not None and self.record["istochnik"] == "cash" and (
            (values["schetdt"] == CASH_ACCOUNT) == (values["schetkt"] == CASH_ACCOUNT)
        ):
            raise ValueError("Выберите счета: ровно один из них должен быть kassa.")
        for field, widget in self.widgets.items():
            if isinstance(widget, TomSelectWidget) and values[field] is not None and not any(
                item["id"] == values[field] for items in widget.data.values() for item in items
            ):
                raise ValueError(f"Выберите значение «{LABELS[field]}» из списка.")

    def update_save_button(self, event=None):
        try:
            values = self.values()
            self.validate(values)
            valid = self.record is None or self.comparable(values) != self.initial_values
        except (KeyError, TypeError, ValueError, OverflowError):
            valid = False
        self.save_button.disabled = self.busy or not valid

    def save(self, event=None):
        if self.busy or not self.dialog.open:
            return
        try:
            actions = self.context.get("edit_actions")
            action = "create" if self.record is None else "update"
            if not self.user_id or (not self.context.get("is_admin") and
                    actions is not None and action not in actions):
                raise ValueError("Недостаточно прав для изменения проводок.")
            values = self.values()
            self.validate(values)
            if self.record is not None and self.comparable(values) == self.initial_values:
                raise ValueError("Нет изменений для сохранения.")
            source = "bank" if self.record is None else self.record["istochnik"]
            values["create_prov"] = datetime.combine(values["create_prov"], datetime.min.time())
            values.update(summa=parse_amount(values["summa"]), manager=self.user_id, update_at=datetime.now())
            if source == "bank":
                if values["otchetnyy_period"] is not None:
                    values["otchetnyy_period"] = datetime.combine(values["otchetnyy_period"], datetime.min.time())
                if values["stdds"] is None and self.record is not None:
                    values["stdds"] = self.record.get("stdds")
            else:
                values.update(period=values["create_prov"], stdds=(
                    values["schetkt"] if values["schetdt"] == CASH_ACCOUNT else values["schetdt"]
                ))
            self.busy = True
            self.save_button.disabled = True
            if self.record is None:
                now = values["update_at"]
                document = {
                    **{field: value for field, value in values.items()
                       if value is not None and (not isinstance(value, str) or value.strip())},
                    "period": values["create_prov"], "create_at": now,
                    "provodka_id": new_id(), "istochnik": "bank",
                    "current_posting": True, "tip": "korr",
                }
                if self.postgres:
                    self.collection.insert_row(document)
                else:
                    self.collection.insert_one(document)
            else:
                if self.postgres:
                    save_postgres_posting_correction(self.record, values, source=source)
                else:
                    save_posting_correction(self.collection, self.record, {**self.record, **values}, source=source)
            write_action_log(
                self.user_id, action, "row",
                document["provodka_id"] if self.record is None else self.record["provodka_id"],
                "Проводка", "reestr_provodki", f"Источник: {source}",
            )
            self.dialog.open = False
            self.on_saved()
            notify("Проводка создана" if self.record is None else "Корректировка проводки сохранена", "success")
        except (PyMongoError, PostgresError, KeyError, RuntimeError, TypeError, ValueError, OverflowError) as error:
            notify(str(error), "error")
        finally:
            self.busy = False
            self.update_save_button()
