# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Журнал действий в стандартном шаблоне чтения таблицы."""

from app_db import PostgresTable, UI_LOG_TABLE
from table_reading_template import create_app


def create_page(context=None):
    context = dict(context or {})
    if not context.get("is_admin"):
        raise PermissionError("Журнал доступен только администратору.")
    context["page"] = {
        "name": "__settings_log__",
        "collection_name": UI_LOG_TABLE,
    }
    context["data_collection"] = PostgresTable(
        UI_LOG_TABLE, table_name=UI_LOG_TABLE, order_by="occurred_at", descending=True,
        direct_reference_settings_key=f"{context['page']['name']}:{UI_LOG_TABLE}",
    )
    return create_app(context)


def main(context=None):
    return create_page(context)
