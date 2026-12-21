# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Запуск приложения: python app.py."""

import os
import platform
from hmac import digest
from pathlib import Path

import panel as pn
from bokeh.models import CustomJS

from app_meny import create_app
from auth import PostgresAuthProvider
from settings.config import PANEL_COOKIE_SECRET, PANEL_OAUTH_EXPIRY, POSTGRES_DB, TITLE_APP
from startup.database import StartupError, prepare_installation
from startup.setup import AdminSetupHandler, docker_gateway


ROOT = Path(__file__).resolve().parent
LOCAL_ORIGINS = ["127.0.0.1:5009", "localhost:5009"]


def enable_server_restart_recovery(document):
    """Загружает новую сессию после восстановления доступности сервера."""
    if document is None:
        return

    document.js_on_event("connection_lost", CustomJS(code="""
        const state = window.__molniaReconnectPoll ||= {active: false, timer: null};
        if (state.active) return;
        state.active = true;

        const url = new URL("liveness", window.location.href);
        const poll = async () => {
            if (!state.active) return;
            const controller = new AbortController();
            const timeout = setTimeout(() => controller.abort(), 4000);
            try {
                const response = await fetch(url, {
                    cache: "no-store",
                    credentials: "same-origin",
                    signal: controller.signal,
                });
                if (response.ok && (await response.json())[url.pathname] === true) {
                    if (state.active) window.location.reload();
                    return;
                }
            } catch (_) {
                // Сервер ещё недоступен: следующая попытка будет через пять секунд.
            } finally {
                clearTimeout(timeout);
            }
            if (state.active) state.timer = setTimeout(poll, 5000);
        };
        state.timer = setTimeout(poll, 0);
    """))


def create_page():
    user_id = pn.state.user
    if not user_id:
        # Panel прогревает приложение до HTTP-запроса при autoreload.
        # В этот момент cookie и пользователь ещё недоступны.
        return pn.Spacer()
    enable_server_restart_recovery(pn.state.curdoc)
    return create_app(user_id)


def get_server_settings(platform_name=None):
    """Выбирает адрес и разрешённые WebSocket origins для платформы."""
    current_platform = platform_name or platform.system()
    if current_platform == "Windows":
        return {
            "address": "127.0.0.1",
            "port": 5009,
            "websocket_origin": LOCAL_ORIGINS.copy(),
        }
    if current_platform == "Linux":
        # Укажите публичный домен без https:// через окружение контейнера.
        public_origin = os.environ.get("PANEL_WEBSOCKET_ORIGIN", "app.example.ru").strip()
        if not public_origin:
            raise ValueError("PANEL_WEBSOCKET_ORIGIN не может быть пустым")
        return {
            "address": "0.0.0.0",
            "port": 5009,
            "websocket_origin": [public_origin],
            "use_xheaders": public_origin not in LOCAL_ORIGINS,
        }
    raise RuntimeError(f"Неподдерживаемая платформа для Panel: {current_platform}")


def main():
    try:
        installation_id, completed_at = prepare_installation()
    except StartupError as error:
        raise SystemExit(str(error)) from error
    server_settings = get_server_settings()
    local_access = server_settings["address"] == "127.0.0.1"
    origin = server_settings["websocket_origin"][0]
    docker_host = docker_gateway() if not local_access and origin in LOCAL_ORIGINS else None
    setup_token_configured = bool(os.environ.get("APP_SETUP_TOKEN"))
    if completed_at is None and local_access and setup_token_configured:
        server_settings["use_xheaders"] = True
    if completed_at is None and not local_access and not setup_token_configured:
        print("Задайте APP_SETUP_TOKEN для первичной настройки и перезапустите приложение.", flush=True)
    auth_provider = PostgresAuthProvider()
    cookie_scope = installation_id.bytes + POSTGRES_DB.encode("utf-8")
    cookie_secret = digest(PANEL_COOKIE_SECRET.encode("utf-8"), cookie_scope, "sha256").hex()
    pn.config.autoreload = True
    pn.config.oauth_expiry = PANEL_OAUTH_EXPIRY
    pn.serve(
        {"/": create_page},
        title=TITLE_APP,
        static_dirs={"assets": str(ROOT / "assets")},
        show=False,
        liveness=True,
        auth_provider=auth_provider,
        cookie_secret=cookie_secret,
        extra_patterns=[(r"/setup", AdminSetupHandler, {
            "template": auth_provider.setup_template, "local_access": local_access,
            "docker_host": docker_host, "docker_origin": origin,
        })],
        **server_settings,
    )


if __name__ == "__main__":
    main()
