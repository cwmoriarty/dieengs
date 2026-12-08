from __future__ import annotations

import importlib
import importlib.util
import inspect
import logging
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import yaml
from pydantic import ValidationError

from core.ble_manager import BleExecutionOptions, BleExecutionResult, GattWriteStep
from drivers.base import (
    BaseDriver,
    BaseDriverPlugin,
    CommandDescriptor,
    DriverError,
    DriverLoadError,
    DriverMetadata,
    InvalidCommandParamsError,
    ParamDescriptor,
    UnknownCommandError,
    UnknownDriverError,
)
from drivers.schema import YamlDriverProfile

if TYPE_CHECKING:
    from core.ble_manager import BLEManager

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
    loader = _Yaml12SafeLoader(raw_text)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def _iter_files(
    directories: list[Path],
    suffixes: set[str],
    *,
    skip_underscore: bool = False,
) -> list[Path]:
    found: list[Path] = []
    for directory in directories:
        if not directory.exists():
            continue
        for path in sorted(directory.iterdir()):
            if not path.is_file() or path.suffix not in suffixes:
                continue
            if skip_underscore and path.name.startswith("_"):
                continue
            found.append(path)
    return found


class YamlDriver(BaseDriver):
    """Runtime Tier 2 driver backed by a validated YamlDriverProfile."""

    tier: Literal["yaml"] = "yaml"

    def __init__(self, profile: YamlDriverProfile, *, custom: bool = False) -> None:
        self.profile = profile
        self.driver_id = profile.id
        self.custom = custom

    def metadata(self) -> DriverMetadata:
        commands_meta: dict[str, CommandDescriptor] = {}
        for cmd_name, cmd_spec in self.profile.commands.items():
            params_meta = {
                param_name: ParamDescriptor(
                    type=param_spec.type,
                    description=param_spec.description,
                    required=param_spec.required,
                    default=param_spec.default,
                    min=param_spec.min,
                    max=param_spec.max,
                    choices=list(param_spec.values.keys()) if param_spec.values else None,
                )
                for param_name, param_spec in cmd_spec.params.items()
            }
            commands_meta[cmd_name] = CommandDescriptor(
                description=cmd_spec.description,
                params=params_meta,
            )

        return DriverMetadata(
            id=self.profile.id,
            tier="yaml",
            name=self.profile.name,
            vendor=self.profile.vendor,
            model=self.profile.model,
            description=self.profile.description,
            custom=self.custom,
            match=self.profile.match,
            commands=commands_meta,
        )

    def build_steps(
        self,
        command: str,
        params: dict[str, Any] | None = None,
    ) -> list[GattWriteStep]:
        cmd_spec = self.profile.commands.get(command)
        if cmd_spec is None:
            available = ", ".join(sorted(self.profile.commands.keys()))
            raise UnknownCommandError(
                f"Driver '{self.driver_id}' has no command '{command}'. Available: {available}"
            )

        try:
            payload = cmd_spec.render_payload(params)
        except ValueError as exc:
            raise InvalidCommandParamsError(str(exc)) from exc

        characteristic_uuid = cmd_spec.characteristic_uuid or self.profile.characteristic_uuid
        if characteristic_uuid is None:
            raise DriverError(
                f"Driver '{self.driver_id}' command '{command}' has no characteristic_uuid."
            )
        response = cmd_spec.response if cmd_spec.response is not None else self.profile.response
        return [
            GattWriteStep(
                characteristic_uuid=characteristic_uuid,
                payload=payload,
                response=response,
                delay_after=cmd_spec.delay_after,
            )
        ]

    async def execute(
        self,
        ble_manager: BLEManager,
        mac: str,
        command: str,
        params: dict[str, Any] | None = None,
        *,
        options: BleExecutionOptions | None = None,
    ) -> BleExecutionResult:
        opts = options or BleExecutionOptions()
        merged = BleExecutionOptions(
            adapter=opts.adapter,
            connect_timeout=opts.connect_timeout or self.profile.connect_timeout,
            retries=self.profile.retries if opts.retries is None else opts.retries,
        )
        return await super().execute(ble_manager, mac, command, params, options=merged)


class DriverRegistry:
    """Loaded Tier 2 YAML profiles and Tier 3 Python plugins."""

    def __init__(self) -> None:
        self._drivers: dict[str, BaseDriver] = {}

    def register(self, driver: BaseDriver, *, allow_replace: bool = False) -> None:
        driver_id = getattr(driver, "driver_id", "").strip()
        if not driver_id:
            raise DriverLoadError(f"Driver {driver!r} has an empty driver_id.")
        if driver_id in self._drivers and not allow_replace:
            raise DriverLoadError(f"Duplicate driver_id '{driver_id}' detected.")
        self._drivers[driver_id] = driver

    def has(self, driver_id: str) -> bool:
        return driver_id in self._drivers

    def unregister(self, driver_id: str) -> None:
        if driver_id not in self._drivers:
            raise UnknownDriverError(f"Unknown driver '{driver_id}'.")
        del self._drivers[driver_id]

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

    def list_custom_yaml_profiles(self) -> list[YamlDriverProfile]:
        return [
            drv.profile
            for k in sorted(self._drivers.keys())
            if isinstance((drv := self._drivers[k]), YamlDriver) and drv.custom
        ]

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
    """Import a Tier 3 Python plugin file and instantiate BaseDriverPlugin subclasses."""
    if path.parent.resolve() == _BUILTIN_PLUGINS_DIR:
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

    for path in _iter_files([yaml_dir], {".yaml", ".yml"}):
        registry.register(load_yaml_driver(path))

    for path in _iter_files([plugins_dir], {".py"}, skip_underscore=True):
        for plugin in load_plugin_file(path):
            registry.register(plugin)

    if extra_dir is not None:
        for path in _iter_files([extra_dir], {".yaml", ".yml"}):
            drv = load_yaml_driver(path)
            drv.custom = True
            registry.register(drv)
        extra_plugins = extra_dir / "plugins"
        if extra_plugins.is_dir():
            for path in _iter_files([extra_plugins], {".py"}, skip_underscore=True):
                for plugin in load_plugin_file(path):
                    plugin.custom = True
                    registry.register(plugin)

    logger.info("Loaded %d BLE drivers", len(registry))
    return registry


def save_custom_yaml_driver(
    custom_dir: Path,
    profile: YamlDriverProfile,
) -> tuple[YamlDriver, str]:
    """Serialize, atomically save, and instantiate a user-created Tier 2 YAML driver."""
    custom_dir.mkdir(parents=True, exist_ok=True)
    target_path = custom_dir / f"{profile.id}.yaml"
    legacy_yml = custom_dir / f"{profile.id}.yml"
    raw_dict = profile.model_dump(exclude_defaults=True, exclude_none=True)
    for cmd_key, cmd_val in list(raw_dict.get("commands", {}).items()):
        if isinstance(cmd_val, dict) and set(cmd_val.keys()) == {"payload_hex"}:
            raw_dict["commands"][cmd_key] = cmd_val["payload_hex"]
    yaml_text = yaml.safe_dump(raw_dict, sort_keys=False, allow_unicode=True)

    fd, tmp_name = tempfile.mkstemp(dir=custom_dir, prefix=f".{profile.id}-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(yaml_text)
        os.replace(tmp_name, target_path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise

    legacy_yml.unlink(missing_ok=True)
    loaded = load_yaml_driver(target_path)
    loaded.custom = True
    return loaded, yaml_text


_DRIVER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def delete_custom_yaml_driver(custom_dir: Path, driver_id: str) -> None:
    """Remove a user-created YAML driver file from custom_dir."""
    if not _DRIVER_ID_RE.match(driver_id):
        raise ValueError(f"Invalid driver id '{driver_id}'.")
    resolved_dir = custom_dir.resolve()
    removed = False
    for suffix in (".yaml", ".yml"):
        candidate = (custom_dir / f"{driver_id}{suffix}").resolve()
        if candidate.parent != resolved_dir:
            raise ValueError(f"Invalid driver path for '{driver_id}'.")
        if candidate.is_file():
            candidate.unlink()
            removed = True
    if not removed:
        raise UnknownDriverError(f"Custom YAML profile '{driver_id}' not found on disk.")
