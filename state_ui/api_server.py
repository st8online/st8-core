# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Запуск HTTP API из OPTIONAL_MODULES: python api_server.py."""

import asyncio
from contextlib import asynccontextmanager
import logging
import os

from optional_modules import load_optional_module
from startup.database import installation_ready_for_api


app = load_optional_module("api").app
_api_lifespan = app.router.lifespan_context


@asynccontextmanager
async def _wait_for_installation(application):
    if not await asyncio.to_thread(installation_ready_for_api):
        logging.getLogger(__name__).info("API ожидает завершения первичной настройки приложения.")
        while True:
            await asyncio.sleep(2)
            if await asyncio.to_thread(installation_ready_for_api):
                break
    async with _api_lifespan(application) as state:
        yield state


app.router.lifespan_context = _wait_for_installation


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=os.environ.get("API_HOST", "127.0.0.1"),
        port=int(os.environ.get("API_PORT", "5010")),
    )
