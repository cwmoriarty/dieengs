from __future__ import annotations

import importlib
import importlib.util
import inspect
import logging
import re
import sys
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from drivers.base import BaseDriver, BaseDriverPlugin, DriverLoadError, DriverMetadata, UnknownDriverError
from drivers.schema import YamlDriverProfile
from drivers.yaml_driver import YamlDriver

logger = logging.getLogger(__name__)
_BUILTIN_PLUGINS_DIR = (Path(__file__).resolve().parent / "plugins").resolve()


class _Yaml12SafeLoader(yaml.SafeLoader):
    """YAML SafeLoader using YAML 1.2 bool rules so unquoted on/off stay strings."""

    yaml_implicit_resolvers = {
        k: list(v) for k, v in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }


for _ch in list(_Yaml12SafeLoader.yaml_implicit_resolvers):
    _Yaml12SafeLoader.yaml_implicit_resolvers[_ch] = [
        (tag, regexp)
        for tag, regexp in _Yaml12SafeLoader.yaml_implicit_resolvers[_ch]
        if tag != "tag:yaml.org,2002:bool"
    ]
for _ch in ("t", "T", "f", "F"):
    _Yaml12SafeLoader.add_implicit_resolver(
        "tag:yaml.org,2002:bool",
        re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"),
        [_ch],
    )


def _safe_load_yaml12(raw_text: str) -> Any:
    """Parse YAML using _Yaml12SafeLoader without calling yaml.load directly."""
    loader = _Yaml12SafeLoader(raw_text)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def _iter_files(directories: list[Path], suffixes: set[str], *, skip_underscore: bool = False) -> list[Path]:
    found: list[Path] = []
    for directory in directories:
        if not directory.exists():
            logger.debug("Driver directory does not exist: %s", directory)
            continue
        entries = sorted(directory.iterdir())
        for path in entries:
            if not path.is_file() or path.suffix not in suffixes:
                continue
            if skip_underscore and path.name.startswith("_"):
                continue
            found.append(path)
    return found


class DriverRegistry:
    """In-memory registry of validated Tier 2 YAML profiles and Tier 3 plugins."""

    def __init__(self) -> None:
        self._drivers: dict[str, BaseDriver] = {}

    def register(self, driver: BaseDriver) -> None:
        driver_id = getattr(driver, "driver_id", "").strip()
        if not driver_id:
            raise DriverLoadError(f"Driver {driver!r} has an empty driver_id.")
        if driver_id in self._drivers:
            raise DriverLoadError(f"Duplicate driver_id '{driver_id}' detected.")
        self._drivers[driver_id] = driver

    def has(self, driver_id: str) -> bool:
        return driver_id in self._drivers

    def get(self, driver_id: str) -> BaseDriver:
        driver = self._drivers.get(driver_id)
        if driver is None:
            available = ", ".join(sorted(self._drivers.keys())) or "<none>"
            raise UnknownDriverError(
                f"Unknown driver '{driver_id}'. Loaded drivers: {available}"
            )
        return driver

    def list_metadata(self) -> list[DriverMetadata]:
        return [self._drivers[k].metadata() for k in sorted(self._drivers.keys())]

    def __len__(self) -> int:
        return len(self._drivers)


def load_yaml_driver(path: Path) -> YamlDriver:
    """Parse and validate one Tier 2 YAML driver profile."""
    try:
        data = _safe_load_yaml12(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise DriverLoadError(f"Failed to read YAML driver '{path}': {exc}") from exc

    if not isinstance(data, dict):
        raise DriverLoadError(
            f"YAML driver '{path}' must define a top-level mapping, got {type(data).__name__}."
        )

    try:
        profile = YamlDriverProfile.model_validate(data)
    except ValidationError as exc:
        raise DriverLoadError(f"Invalid YAML driver '{path}':\n{exc}") from exc

    if profile.id != path.stem:
        raise DriverLoadError(
            f"YAML driver '{path}' has id '{profile.id}', which must match filename '{path.stem}'."
        )

    return YamlDriver(profile)


def load_plugin_file(path: Path) -> list[BaseDriverPlugin]:
    """Import one Tier 3 Python plugin file and instantiate BaseDriverPlugin subclasses."""
    resolved_dir = path.parent.resolve()
    if resolved_dir == _BUILTIN_PLUGINS_DIR:
        module_name = f"drivers.plugins.{path.stem}"
        try:
            module = importlib.import_module(module_name)
        except Exception as exc:
            raise DriverLoadError(f"Failed importing plugin '{path}': {exc}") from exc
    else:
        module_name = f"dieengs_plugins_{path.stem}"
        spec = importlib.util.spec_from_file_location(module_name, path)
        if spec is None or spec.loader is None:
            raise DriverLoadError(f"Cannot load plugin module spec from '{path}'.")

        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception as exc:
            sys.modules.pop(module_name, None)
            raise DriverLoadError(f"Failed importing plugin '{path}': {exc}") from exc

    plugins: list[BaseDriverPlugin] = []
    for _, obj in inspect.getmembers(module, inspect.isclass):
        if (
            issubclass(obj, BaseDriverPlugin)
            and obj is not BaseDriverPlugin
            and not inspect.isabstract(obj)
            and obj.__module__ == module.__name__
        ):
            try:
                plugins.append(obj())
            except Exception as exc:
                raise DriverLoadError(
                    f"Failed instantiating plugin class {obj.__name__} from '{path}': {exc}"
                ) from exc

    return plugins


def load_driver_registry(
    *,
    yaml_dir: Path,
    plugins_dir: Path,
    extra_dir: Path | None = None,
) -> DriverRegistry:
    """Load and validate all Tier 2 YAML profiles and Tier 3 Python plugins."""
    registry = DriverRegistry()

    yaml_dirs = [yaml_dir]
    plugin_dirs = [plugins_dir]
    if extra_dir is not None:
        yaml_dirs.append(extra_dir)
        extra_plugins = extra_dir / "plugins"
        if extra_plugins.is_dir():
            plugin_dirs.append(extra_plugins)

    for path in _iter_files(yaml_dirs, {".yaml", ".yml"}):
        driver = load_yaml_driver(path)
        registry.register(driver)
        logger.debug("Loaded YAML driver '%s' from %s", driver.driver_id, path)

    for path in _iter_files(plugin_dirs, {".py"}, skip_underscore=True):
        for plugin in load_plugin_file(path):
            registry.register(plugin)
            logger.debug("Loaded Python plugin '%s' from %s", plugin.driver_id, path)

    logger.info("Loaded %d BLE drivers", len(registry))
    return registry
