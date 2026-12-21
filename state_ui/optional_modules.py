# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Загрузка дополнительных модулей из исходников и закрытых библиотек."""

import hashlib
import importlib
import importlib.machinery
import importlib.util
from pathlib import Path
import sys
from threading import RLock
from types import ModuleType

from settings.config import OPTIONAL_MODULES


PROJECT_ROOT = Path(__file__).resolve().parent
MODULE_SUFFIXES = (*importlib.machinery.EXTENSION_SUFFIXES, ".py")
_LOAD_LOCK = RLock()


def module_stem(file_path):
    """Убирает расширение вместе с ABI-суффиксом скомпилированной библиотеки."""
    for suffix in MODULE_SUFFIXES:
        if file_path.name.endswith(suffix):
            return file_path.name[:-len(suffix)]
    raise ValueError("Модуль должен быть файлом .py или библиотекой для текущего Python.")


def resolve_module_path(python_file):
    """Проверяет путь к исходнику или библиотеке внутри проекта."""
    raw_path = str(python_file or "").strip()
    if not raw_path:
        raise ValueError("Не указан файл модуля.")
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = PROJECT_ROOT / candidate
    candidate = candidate.resolve()
    if not candidate.is_relative_to(PROJECT_ROOT):
        raise ValueError("Файл модуля должен находиться внутри проекта.")
    module_stem(candidate)
    if not candidate.is_file():
        raise FileNotFoundError(f"Файл модуля не найден: {candidate}")
    return candidate


def optional_module_path(module_name):
    """Возвращает настроенный путь или сообщает об отключённом модуле."""
    python_file = OPTIONAL_MODULES.get(module_name)
    if not python_file:
        raise ValueError(f"Модуль {module_name!r} отключён в OPTIONAL_MODULES.")
    return resolve_module_path(python_file)


def optional_module_file(module_name):
    """Возвращает доступный файл дополнительного модуля для интерфейса."""
    try:
        optional_module_path(module_name)
    except (FileNotFoundError, ValueError):
        return None
    return OPTIONAL_MODULES[module_name]


def _module_package(file_path, package_name=None):
    """Создаёт общее пространство импортов для файлов выбранной поставки."""
    project_path = str(PROJECT_ROOT)
    if project_path not in sys.path:
        sys.path.insert(0, project_path)
    if package_name is None:
        directory_hash = hashlib.sha256(str(file_path.parent).encode()).hexdigest()[:16]
        package_name = f"tables_ui_module_{directory_hash}"
    with _LOAD_LOCK:
        package = sys.modules.get(package_name)
        if package is None:
            package = ModuleType(package_name)
            package.__package__ = package_name
            package.__path__ = [str(file_path.parent)]
            package.__spec__ = importlib.machinery.ModuleSpec(package_name, loader=None, is_package=True)
            package.__spec__.submodule_search_locations = package.__path__
            sys.modules[package_name] = package
        elif list(package.__path__) != [str(file_path.parent)]:
            raise ImportError(f"Для смены пути модуля {package_name} перезапустите процесс.")
        return package


def load_module_file(python_file, *, package_name=None, cache=False):
    """Загружает файл с поддержкой относительных импортов соседних модулей."""
    file_path = resolve_module_path(python_file)
    with _LOAD_LOCK:
        package = _module_package(file_path, package_name)
        # Имя расширения должно совпадать с PyInit_<имя>, созданным компилятором.
        module_name = f"{package.__name__}.{module_stem(file_path)}"
        if cache and module_name in sys.modules:
            return sys.modules[module_name]
        specification = importlib.util.spec_from_file_location(module_name, file_path)
        if specification is None or specification.loader is None:
            raise ImportError(f"Не удалось загрузить модуль {file_path.name}.")
        module = importlib.util.module_from_spec(specification)
        previous = sys.modules.get(module_name)
        sys.modules[module_name] = module
        try:
            specification.loader.exec_module(module)
        except BaseException:
            if previous is None:
                sys.modules.pop(module_name, None)
            else:
                sys.modules[module_name] = previous
            raise
        setattr(package, module_stem(file_path), module)
        return module


def load_optional_module(module_name, *, package_name=None):
    """Загружает выбранную в настройках реализацию дополнительного модуля."""
    return load_module_file(optional_module_path(module_name), package_name=package_name, cache=True)


def load_optional_submodule(module_name, submodule_name):
    """Загружает вспомогательный модуль из той же поставки, что и точка входа."""
    with _LOAD_LOCK:
        package = _module_package(optional_module_path(module_name))
        return importlib.import_module(f"{package.__name__}.{submodule_name}")
