# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Подключает страницу управления API из выбранной реализации модуля."""

from settings.config import OPTIONAL_MODULES


def create_page(context=None):
    """Создаёт страницу API из того же каталога, что и HTTP-сервер."""
    if not OPTIONAL_MODULES.get("api"):
        import panel as pn

        return pn.pane.Alert("Модуль API отключён в настройках.", alert_type="info")
    from optional_modules import load_optional_submodule

    return load_optional_submodule("api", "settings_api_page").create_page(context)
