# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Вход в Panel с проверкой пользователей базы Tables_UI."""

import base64
from datetime import datetime
from pathlib import Path

import panel as pn
from jinja2 import FileSystemLoader
from panel.auth import BasicAuthProvider, BasicLoginHandler

from app_db import find_active_user_for_login, mark_user_login, write_action_log
from password_utils import verify_password
from settings.config import TITLE_APP
from startup.database import session_user_is_active, setup_pending


class PostgresLoginHandler(BasicLoginHandler):
    """Проверяет пароль и сохраняет ID пользователя в сессии Panel."""

    def get(self):
        if setup_pending():
            self.redirect("/setup")
            return
        super().get()

    def post(self):
        if setup_pending():
            self.redirect("/setup", status=303)
            return
        super().post()

    def _validate(self, username: str, _password: str) -> bool:
        login = username.strip()
        if not login:
            return False

        user = find_active_user_for_login(login, "@" in login)

        if not user or not user.get("id") or not verify_password(
            self.get_body_argument("password", "", strip=False), user.get("password_hash")
        ):
            return False
        matched = mark_user_login(str(user["id"]), datetime.now())
        if not matched:
            return False
        self._resolved_user_id = str(user["id"])
        write_action_log(self._resolved_user_id, "login", "authorization", self._resolved_user_id, login)
        return True

    def set_current_user(self, user):
        # BasicLoginHandler.post передаёт сюда текст из формы входа.
        # В подписанной cookie сохраняем ID найденной учётной записи.
        super().set_current_user(
            getattr(self, "_resolved_user_id", user) if user else user
        )


class PostgresAuthProvider(BasicAuthProvider):
    def __init__(self):
        root = Path(__file__).resolve().parent
        templates = root / "templates"
        super().__init__()
        # Panel читает пути к шаблонам системной кодировкой Windows.
        environment = self._login_template.environment.overlay(
            loader=FileSystemLoader([templates, root / "startup" / "templates"], encoding="utf-8"),
            autoescape=True,
        )
        logo = root / "assets" / "СТЭЙТ Лого PNG (прозрачный фон).png"
        logo_data_uri = "data:image/png;base64," + base64.b64encode(
            logo.read_bytes()
        ).decode("ascii")
        self._login_template = environment.get_template("login.html")
        self._logout_template = environment.get_template("logout.html")
        self.setup_template = environment.get_template("setup.html")
        for template in (self._login_template, self._logout_template, self.setup_template):
            template.globals.update(logo_data_uri=logo_data_uri, TITLE_APP=TITLE_APP)

    @property
    def get_user(self):
        get_panel_user = super().get_user

        def get_user(request_handler):
            signed_user = request_handler.get_secure_cookie("user", max_age_days=pn.config.oauth_expiry)
            if signed_user and not session_user_is_active(signed_user.decode("utf-8")):
                # Сбрасываем сессию перед открытием формы входа или первичной настройки.
                for cookie in ("user", "id_token"):
                    request_handler.clear_cookie(cookie, path=pn.config.cookie_path)
                return None
            return get_panel_user(request_handler)

        return get_user

    @property
    def login_handler(self):
        PostgresLoginHandler._login_endpoint = self._login_endpoint
        PostgresLoginHandler._login_template = self._login_template
        return PostgresLoginHandler
