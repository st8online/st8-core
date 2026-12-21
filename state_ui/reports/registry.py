# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Явный белый список расчётов отчётов.

Ключ хранится в настройках страницы ``report_code``. Значение никогда не
исполняется как Python-код: по нему выбирается только функция из этого словаря.
"""

from reports.calculation import (
    calculate_empty_report,
    # calculate_dds_report,
    # calculate_balans_report,

)
from reports.calculation_PostgreSQL import (
    calculate_postgres_test_report,
    calculate_balans_report,
    calculate_dds_report,
)


REPORT_CALCULATORS = {
    "empty_report": {
        "label": "Новый отчёт (заготовка)",
        "handler": calculate_empty_report,
    },
    "report_dds": {
            "label": "Расчет для ДДС отчёт",
            "handler": calculate_dds_report,
    },
    "report_balans": {
                "label": "Расчет Балансов",
                "handler": calculate_balans_report,
        },
    "postgres_test": {
        "label": "Тест PostgreSQL (3 строки)",
        "handler": calculate_postgres_test_report,
    },
}


