# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0


# Параметры авторизации Panel (срок указан в днях)
import os
import platform


PANEL_OAUTH_EXPIRY = float(os.environ.get("PANEL_OAUTH_EXPIRY", "10"))
PANEL_COOKIE_SECRET = os.environ.get("PANEL_COOKIE_SECRET") or "pMjXMFWSDiKU388LQUnJ0u3efHB5af-Ndsx1lKO_6wtC9ZCWaZu9nxREbK7PpgUy"

# Параметры для MONGODB
# WINDOWS LOKAL TEST
MONGO_IP_WIN = "localhost"
MONGO_PORT_WIN = "27033"

# LINUX SERVER
MONGO_IP_LIN =      os.environ.get("MONGO_IP_LIN") or "mongo_db"
MONGO_PORT_LIN =    os.environ.get("MONGO_PORT_LIN") or "27017"

# DB tables UI
DATABASE_NAME = "Tables_UI_migration"
SETTINGS_COLLECTION_NAME = "_ui_filter_settings"

# Параметры для Redis
REDIS_IP_WIN =      "localhost"
REDIS_PORT_WIN =    "6381"

REDIS_IP_LIN =          os.environ.get("REDIS_IP_LIN") or 'redis'
REDIS_PORT_LIN =        os.environ.get("REDIS_PORT_LIN") or "6379"
REDIS_PASS =            os.environ.get("REDIS_PASS") or "StrongRedisPassword"
REDIS_CASH_TTL_FILTR =  os.environ.get("REDIS_CASH_TTL_FILTR") or "43200"

# REDIS_PASS = "XAaUXhz8wgjl8Eq2rNly"


# TITLE_APP = "СТЭЙТ"
TITLE_APP = ""

# Для закрытой поставки укажите файлы .pyd или .so из modules/<модуль>/.
OPTIONAL_MODULES = {
        "api": "modules_raw/api/api_server.py",
        "charts": "modules_raw/charts/charts_page.py",
    }

# plat = platform.system()

# if plat == "Windows":
#     OPTIONAL_MODULES = {
#         "api": "modules_raw/api/api_server.py",
#         "charts": "modules_raw/charts/charts_page.py",
#     }
# elif plat == "Linux":
#     OPTIONAL_MODULES = {
#         "api": "modules/api/api_server.so",
#         "charts": "modules/charts/charts_page.so"
#     }

# Параметры для PostgreSQL
# WINDOWS LOKAL TEST
POSTGRES_IP_WIN =   "localhost"
POSTGRES_PORT_WIN = "5432"

# LINUX SERVER
POSTGRES_IP_LIN =   os.environ.get("POSTGRES_IP_LIN") or "molniya_postgres"
POSTGRES_PORT_LIN = os.environ.get("POSTGRES_PORT_LIN") or "5432"

POSTGRES_USER =     os.environ.get("POSTGRES_USER") or "molniya"
POSTGRES_PASSWORD = os.environ.get("POSTGRES_PASSWORD") or "molniya_password"
POSTGRES_DB =       os.environ.get("POSTGRES_DB") or "molniya_db_migration"
# POSTGRES_DB =       os.environ.get("POSTGRES_DB") or "molniya_db_startup_test"
