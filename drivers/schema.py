from __future__ import annotations

import json
import math
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from core.ble_manager import normalize_uuid, parse_hex_payload
from drivers.base import DriverMatchSpec

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)(?::([0-9]+[xX]))?\}")
_HEX_CHARS_RE = re.compile(r"^[0-9a-fA-F\s]*$")
_JSON_SCHEMA_DRAFT = "https://json-schema.org/draft/2020-12/schema"


def _validate_hex_fragment(raw: str, label: str) -> str:
    cleaned = raw.strip().replace(" ", "")
    if not cleaned:
        raise ValueError(f"{label} must not be empty.")
    try:
        bytes.fromhex(cleaned)
    except ValueError as exc:
        raise ValueError(f"{label} '{raw}' must be valid even-length hex: {exc}") from exc
    return cleaned.lower()


def _validate_literal_chunk(chunk: str) -> None:
    if "{" in chunk or "}" in chunk:
        raise ValueError(f"Malformed placeholder syntax in template_hex near '{chunk}'.")
    if not _HEX_CHARS_RE.match(chunk):
        raise ValueError(f"Non-hex characters in template_hex literal segment '{chunk}'.")


class YamlParamSpec(BaseModel):
    """Parameter definition for Tier 2 templated hex commands."""

    type: Literal["int", "float", "bool", "enum", "hex"]
    description: str = ""
    required: bool = True
    default: Any | None = None
    min: float | None = None
    max: float | None = None
    scale_to: tuple[int, int] | None = None
    values: dict[str, str] | None = None
    min_bytes: int | None = None
    max_bytes: int | None = None

    @model_validator(mode="after")
    def _validate_definition(self) -> YamlParamSpec:
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("min must be less than or equal to max.")

        if self.scale_to is not None:
            self._validate_scale_bounds(self.scale_to)

        if self.type == "enum":
            self.values = self._normalize_enum_values(self.values)
        elif self.type == "bool":
            self.values = self._normalize_bool_values(self.values)

        if self.default is not None:
            self.required = False
            self.encode_value(self.default, fmt=None)
        elif not self.required:
            raise ValueError("Optional parameter (required: false) must define a 'default' value.")

        return self

    def _validate_scale_bounds(self, scale_to: tuple[int, int]) -> None:
        if self.type not in {"int", "float"}:
            raise ValueError("scale_to is only valid for int or float parameters.")
        if self.min is None or self.max is None or self.max <= self.min:
            raise ValueError("scale_to requires both min and max with max > min.")
        if scale_to[0] < 0 or scale_to[1] < 0:
            raise ValueError("scale_to bounds must be non-negative.")

    @staticmethod
    def _normalize_enum_values(raw_values: dict[str, str] | None) -> dict[str, str]:
        if not raw_values:
            raise ValueError("enum parameter requires a non-empty 'values' mapping.")
        return {
            str(k): _validate_hex_fragment(v, f"enum value '{k}'")
            for k, v in raw_values.items()
        }

    @staticmethod
    def _normalize_bool_values(raw_values: dict[str, str] | None) -> dict[str, str]:
        if raw_values is None:
            return {"true": "01", "false": "00"}
        normalized: dict[str, str] = {}
        for k, v in raw_values.items():
            key = str(k).strip().lower()
            if key not in {"true", "false"}:
                raise ValueError("bool 'values' keys must be 'true' and 'false'.")
            normalized[key] = _validate_hex_fragment(v, f"bool value '{k}'")
        if set(normalized.keys()) != {"true", "false"}:
            raise ValueError("bool 'values' must define both 'true' and 'false'.")
        return normalized

    def sample_value(self) -> Any:
        """Return a representative valid value for startup template checks."""
        if self.default is not None:
            return self.default
        if self.type == "int":
            return int(self.min) if self.min is not None else 0
        if self.type == "float":
            return float(self.min) if self.min is not None else 0.0
        if self.type == "bool":
            return True
        if self.type == "enum":
            if not self.values:
                raise ValueError("enum parameter has no values.")
            return next(iter(self.values.keys()))
        if self.type == "hex":
            return "00" * max(1, self.min_bytes or 1)
        raise ValueError(f"Unsupported param type: {self.type}")

    def encode_value(self, raw_value: Any, *, fmt: str | None) -> str:
        """Validate, optionally scale, and format a parameter value as hex."""
        if self.type in {"int", "float"}:
            return self._encode_number(raw_value, fmt=fmt)
        if self.type == "bool":
            return self._encode_bool(raw_value, fmt=fmt)
        if self.type == "enum":
            return self._encode_enum(raw_value, fmt=fmt)
        if self.type == "hex":
            return self._encode_hex(raw_value, fmt=fmt)
        raise ValueError(f"Unsupported param type: {self.type}")

    def _coerce_number(self, raw_value: Any) -> int | float:
        if isinstance(raw_value, bool):
            raise ValueError("Expected numeric value, got boolean.")
        if isinstance(raw_value, float) and not math.isfinite(raw_value):
            raise ValueError(f"Expected finite {self.type}, got {raw_value!r}.")
        try:
            num = int(raw_value) if self.type == "int" else float(raw_value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"Expected {self.type}, got {raw_value!r}.") from exc
        if not math.isfinite(num):
            raise ValueError(f"Expected finite {self.type}, got {raw_value!r}.")
        if self.type == "int" and isinstance(raw_value, float) and not raw_value.is_integer():
            raise ValueError(f"Expected integer, got {raw_value!r}.")
        if self.min is not None and num < self.min:
            raise ValueError(f"Value {num} is below minimum {self.min}.")
        if self.max is not None and num > self.max:
            raise ValueError(f"Value {num} exceeds maximum {self.max}.")
        return num

    def _encode_number(self, raw_value: Any, *, fmt: str | None) -> str:
        num = self._coerce_number(raw_value)
        if self.scale_to is not None and self.min is not None and self.max is not None:
            ratio = (float(num) - self.min) / (self.max - self.min)
            out_min, out_max = self.scale_to
            encoded_int = round(out_min + ratio * (out_max - out_min))
        else:
            encoded_int = int(round(num))

        if encoded_int < 0:
            raise ValueError(f"Encoded integer value {encoded_int} cannot be negative.")
        effective_fmt = fmt or "x"
        rendered = format(encoded_int, effective_fmt)
        if fmt:
            width_digits = "".join(ch for ch in fmt if ch.isdigit())
            if width_digits:
                width = int(width_digits)
                if len(rendered) > width:
                    raise ValueError(
                        f"Encoded value {encoded_int} (0x{rendered}) exceeds :{fmt} hex width ({width} nibbles)."
                    )
        return rendered

    def _encode_bool(self, raw_value: Any, *, fmt: str | None) -> str:
        if isinstance(raw_value, bool):
            key = "true" if raw_value else "false"
        elif isinstance(raw_value, str) and raw_value.strip().lower() in {"true", "false", "1", "0"}:
            key = "true" if raw_value.strip().lower() in {"true", "1"} else "false"
        else:
            raise ValueError(f"Expected boolean value, got {raw_value!r}.")
        values = self.values or {"true": "01", "false": "00"}
        hex_val = values[key]
        return hex_val.upper() if fmt and fmt.endswith("X") else hex_val

    def _encode_enum(self, raw_value: Any, *, fmt: str | None) -> str:
        values = self.values or {}
        key = str(raw_value)
        if key not in values:
            allowed = ", ".join(values.keys())
            raise ValueError(f"Invalid choice {raw_value!r}; expected one of: {allowed}.")
        hex_val = values[key]
        return hex_val.upper() if fmt and fmt.endswith("X") else hex_val

    def _encode_hex(self, raw_value: Any, *, fmt: str | None) -> str:
        if not isinstance(raw_value, str):
            raise ValueError(f"Expected hex string, got {raw_value!r}.")
        cleaned = _validate_hex_fragment(raw_value, "hex parameter")
        byte_len = len(cleaned) // 2
        if self.min_bytes is not None and byte_len < self.min_bytes:
            raise ValueError(f"Hex value must be at least {self.min_bytes} bytes.")
        if self.max_bytes is not None and byte_len > self.max_bytes:
            raise ValueError(f"Hex value must be at most {self.max_bytes} bytes.")
        return cleaned.upper() if fmt and fmt.endswith("X") else cleaned


class YamlCommandSpec(BaseModel):
    """Single command inside a Tier 2 YAML profile."""

    description: str = ""
    payload_hex: str | None = None
    template_hex: str | None = None
    params: dict[str, YamlParamSpec] = Field(default_factory=dict)
    characteristic_uuid: str | None = None
    response: bool | None = None
    delay_after: float = 0.0

    @model_validator(mode="before")
    @classmethod
    def _coerce_shorthand(cls, value: Any) -> Any:
        if isinstance(value, str):
            return {"payload_hex": value}
        return value

    @model_validator(mode="after")
    def _validate_command(self) -> YamlCommandSpec:
        if self.characteristic_uuid is not None:
            self.characteristic_uuid = normalize_uuid(self.characteristic_uuid)
        if not math.isfinite(self.delay_after) or self.delay_after < 0 or self.delay_after > 10.0:
            raise ValueError("delay_after must be between 0 and 10 seconds.")

        has_static = self.payload_hex is not None
        has_template = self.template_hex is not None
        if has_static == has_template:
            raise ValueError("Specify exactly one of 'payload_hex' or 'template_hex'.")

        if self.payload_hex is not None:
            if self.params:
                raise ValueError("Static 'payload_hex' commands must not declare 'params'.")
            self.payload_hex = parse_hex_payload(self.payload_hex).hex()
            return self

        template_clean = (self.template_hex or "").replace(" ", "")
        self._validate_template(template_clean, self.params)
        sample_params = {name: spec.sample_value() for name, spec in self.params.items()}
        self.render_payload(sample_params)
        upper_params: dict[str, Any] = {}
        for name, spec in self.params.items():
            if spec.type in {"int", "float"} and spec.max is not None:
                upper_params[name] = int(spec.max) if spec.type == "int" else float(spec.max)
            else:
                upper_params[name] = spec.sample_value()
        self.render_payload(upper_params)
        return self

    @staticmethod
    def _validate_template(template_clean: str, params: dict[str, YamlParamSpec]) -> None:
        if not template_clean:
            raise ValueError("template_hex must not be empty.")
        tokens = list(_PLACEHOLDER_RE.finditer(template_clean))
        if not tokens:
            raise ValueError("template_hex must include at least one {param} placeholder.")

        cursor = 0
        referenced: set[str] = set()
        for match in tokens:
            _validate_literal_chunk(template_clean[cursor : match.start()])
            param_name, fmt = match.group(1), match.group(2)
            if param_name not in params:
                raise ValueError(
                    f"Placeholder '{{{param_name}}}' is not declared in command 'params'."
                )
            param_spec = params[param_name]
            if fmt and param_spec.type not in {"int", "float"}:
                raise ValueError(
                    f"Numeric format ':{fmt}' cannot be used on {param_spec.type} parameter '{param_name}'."
                )
            if fmt:
                width_digits = "".join(ch for ch in fmt if ch.isdigit())
                if width_digits and (int(width_digits) % 2 != 0 or int(width_digits) == 0):
                    raise ValueError(
                        f"Numeric format ':{fmt}' on parameter '{param_name}' must use an even hex width (for example :02x or :04x)."
                    )
            if not fmt and param_spec.type in {"int", "float"}:
                raise ValueError(
                    f"Numeric parameter '{param_name}' needs a hex format like '{{{param_name}:02x}}'."
                )
            referenced.add(param_name)
            cursor = match.end()

        _validate_literal_chunk(template_clean[cursor:])
        unused = set(params.keys()) - referenced
        if unused:
            raise ValueError(f"Declared params unused in template_hex: {', '.join(sorted(unused))}")

    def render_payload(self, provided_params: dict[str, Any] | None = None) -> bytes:
        """Render final GATT payload bytes and validate all parameters."""
        params_in = dict(provided_params or {})

        if self.payload_hex is not None:
            if params_in:
                unknown = ", ".join(sorted(params_in.keys()))
                raise ValueError(f"Command takes no parameters; unexpected: {unknown}")
            return bytes.fromhex(self.payload_hex)

        unknown = set(params_in.keys()) - set(self.params.keys())
        if unknown:
            raise ValueError(f"Unknown parameters: {', '.join(sorted(unknown))}")

        resolved: dict[str, Any] = {}
        for name, spec in self.params.items():
            if name in params_in and params_in[name] is not None:
                resolved[name] = params_in[name]
            elif spec.default is not None:
                resolved[name] = spec.default
            elif spec.required:
                raise ValueError(f"Missing required parameter '{name}'.")
            else:
                raise ValueError(f"Optional parameter '{name}' has no default value.")

        template_clean = (self.template_hex or "").replace(" ", "")

        def _replace(match: re.Match[str]) -> str:
            param_name, fmt = match.group(1), match.group(2)
            return self.params[param_name].encode_value(resolved[param_name], fmt=fmt)

        return parse_hex_payload(_PLACEHOLDER_RE.sub(_replace, template_clean))


class YamlDriverProfile(BaseModel):
    """Top-level schema for community Tier 2 YAML profiles."""

    id: str
    name: str
    vendor: str = "Generic"
    model: str = "Unknown"
    description: str = ""
    notes: str = ""
    characteristic_uuid: str | None = None
    response: bool = False
    connect_timeout: float | None = None
    retries: int | None = None
    match: DriverMatchSpec = Field(default_factory=DriverMatchSpec)
    commands: dict[str, YamlCommandSpec] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_profile(self) -> YamlDriverProfile:
        if not _ID_RE.match(self.id):
            raise ValueError(
                f"Driver id '{self.id}' must be lowercase alphanumeric with '_' or '-'."
            )
        if self.characteristic_uuid is not None:
            self.characteristic_uuid = normalize_uuid(self.characteristic_uuid)
        if self.connect_timeout is not None and (
            not math.isfinite(self.connect_timeout) or self.connect_timeout <= 0 or self.connect_timeout > 30.0
        ):
            raise ValueError("connect_timeout must be > 0 and <= 30 seconds.")
        if self.retries is not None and (self.retries < 0 or self.retries > 5):
            raise ValueError("retries must be between 0 and 5.")

        for cmd_name, cmd_spec in self.commands.items():
            if not _ID_RE.match(cmd_name):
                raise ValueError(
                    f"Command '{cmd_name}' must be lowercase alphanumeric with '_' or '-'."
                )
            if cmd_spec.characteristic_uuid is None and self.characteristic_uuid is None:
                raise ValueError(
                    f"Command '{cmd_name}' must set 'characteristic_uuid' or inherit one from the profile."
                )
        return self


def export_json_schema(output_path: Path | None = None) -> dict[str, Any]:
    """Generate JSON Schema for Tier 2 YAML driver profiles."""
    schema = YamlDriverProfile.model_json_schema()
    schema["$schema"] = _JSON_SCHEMA_DRAFT
    schema["title"] = "DieEngs Tier 2 YAML BLE Driver Profile"
    if output_path is not None:
        payload = json.dumps(schema, indent=2) + "\n"
        output_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=output_path.parent, prefix=".schema-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(tmp_name, output_path)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise
    return schema
