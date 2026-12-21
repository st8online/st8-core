# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Одноразовая форма задания пароля администратора."""

from hmac import compare_digest
from ipaddress import IPv4Address
from os import environ
from pathlib import Path
from socket import ntohl

from tornado.web import Finish, RequestHandler

from .database import SetupCompleted, save_first_admin, setup_pending


def docker_gateway():
    """Возвращает адрес шлюза контейнера, через который Docker публикует порт."""
    if not Path("/.dockerenv").is_file():
        return None
    try:
        for line in Path("/proc/net/route").read_text(encoding="ascii").splitlines():
            fields = line.split()
            if (len(fields) >= 8 and fields[1] == fields[7] == "00000000"
                    and fields[2] != "00000000"):
                # В таблице маршрутов Linux адрес записан в порядке байтов хоста.
                return str(IPv4Address(ntohl(int(fields[2], 16))))
    except (OSError, ValueError, OverflowError):
        pass
    return None


class AdminSetupHandler(RequestHandler):
    def initialize(self, template, local_access, docker_host=None, docker_origin=None):
        self.template = template
        self.local_access = local_access
        self.docker_host = docker_host
        self.docker_origin = docker_origin

    def _reject(self, status, message):
        # Кириллицу передаём в теле ответа, иначе Tornado заменяет причину на Unknown.
        self.set_status(status)
        self.set_header("Content-Type", "text/plain; charset=UTF-8")
        self.set_header("Cache-Control", "no-store")
        raise Finish(message)

    def _remote_token(self):
        headers = self.request.headers
        token = environ.get("APP_SETUP_TOKEN")
        direct = not any(name in headers for name in (
            "Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto",
            "X-Forwarded-Scheme", "X-Real-IP", "Via",
        ))
        if (direct and not token and self.local_access and self.request.remote_ip == "127.0.0.1"
                and self.request.host_name in {"localhost", "127.0.0.1"}):
            return None
        local_docker = (
            direct and self.docker_host and self.request.remote_ip == self.docker_host
            and self.request.host == self.docker_origin
        )
        if not local_docker and self.request.protocol != "https":
            self._reject(403, "Для удалённой настройки откройте приложение по HTTPS.")
        if not token:
            self._reject(403, "Задайте APP_SETUP_TOKEN в окружении приложения и перезапустите его.")
        return token

    def _show_form(self, token, error=None):
        self.set_header("Cache-Control", "no-store")
        self.write(self.template.render(
            login_endpoint="/setup", setup_token_required=token is not None,
            xsrf_input=self.xsrf_form_html(), error=error,
        ))

    def get(self):
        if not setup_pending():
            self.redirect("/login")
            return
        self._show_form(self._remote_token())

    def post(self):
        if not setup_pending():
            self._reject(409, "Настройка уже завершена.")
        token = self._remote_token()
        self.check_xsrf_cookie()
        provided = self.get_body_argument("setup_token", "", strip=False)
        if token is not None and not compare_digest(provided.encode("utf-8"), token.encode("utf-8")):
            self.set_status(403)
            self._show_form(token, "Неверный ключ настройки.")
            return
        password = self.get_body_argument("password", "", strip=False)
        confirmation = self.get_body_argument("confirmation", "", strip=False)
        if not password.strip() or password != confirmation:
            self.set_status(400)
            error = "Пароли не совпадают." if password.strip() else "Введите пароль администратора."
            self._show_form(token, error)
            return
        try:
            save_first_admin(password)
        except SetupCompleted as error:
            self._reject(409, str(error))
        self.clear_cookie("user")
        self.clear_cookie("id_token")
        self.redirect("/login", status=303)
