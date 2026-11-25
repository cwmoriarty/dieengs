from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from core.ble_manager import normalize_uuid, parse_hex_payload

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)(?::([0-9]+[xX]))?\}")
_HEX_CHARS_RE = re.compile(r"^[0-9a-fA-F\s]*$")


def _validate_hex_fragment(raw: str, label: str) -> str:
    cleaned = raw.strip().replace(" ", "")
    if not cleaned:
        raise ValueError(f"{label} must not be empty.")
    try:
        bytes.fromhex(cleaned)
    except ValueError as exc:
        raise ValueError(f"{label} '{raw}' must be valid even-length hex: {exc}") from exc
    return cleaned.lower()


class YamlParamSpec(BaseModel):
    """Declarative parameter definition for Tier 2 templated hex commands."""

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
            if self.type not in {"int", "float"}:
                raise ValueError("scale_to is only valid for int or float parameters.")
            if self.min is None or self.max is None or self.max <= self.min:
                raise ValueError("scale_to requires both min and max with max > min.")
            if self.scale_to[0] < 0 or self.scale_to[1] < 0:
                raise ValueError("scale_to bounds must be non-negative.")

        if self.type == "enum":
            if not self.values:
                raise ValueError("enum parameter requires a non-empty 'values' mapping.")
            self.values = {
                str(k): _validate_hex_fragment(v, f"enum value '{k}'")
                for k, v in self.values.items()
            }
        elif self.type == "bool":
            if self.values is None:
                self.values = {"true": "01", "false": "00"}
            else:
                normalized_bool: dict[str, str] = {}
                for k, v in self.values.items():
                    key = str(k).strip().lower()
                    if key not in {"true", "false"}:
                        raise ValueError("bool 'values' keys must be 'true' and 'false'.")
                    normalized_bool[key] = _validate_hex_fragment(v, f"bool value '{k}'")
                if set(normalized_bool.keys()) != {"true", "false"}:
                    raise ValueError("bool 'values' must define both 'true' and 'false'.")
                self.values = normalized_bool

        if self.default is not None:
            self.encode_value(self.default, fmt=None)

        return self

    def sample_value(self) -> Any:
        """Return a valid representative value for startup template validation."""
        if self.default is not None:
            return self.default
        if self.type == "int":
            return int(self.min) if self.min is not None else 0
        if self.type == "float":
            return float(self.min) if self.min is not None else 0.0
        if self.type == "bool":
            return True
        if self.type == "enum":
            assert self.values
            return next(iter(self.values.keys()))
        if self.type == "hex":
            length = max(1, self.min_bytes or 1)
            return "00" * length
        raise ValueError(f"Unsupported param type: {self.type}")

    def encode_value(self, raw_value: Any, *, fmt: str | None) -> str:
        """Validate, optionally scale, and render a parameter value for hex templating."""
        if self.type in {"int", "float"}:
            if isinstance(raw_value, bool):
                raise ValueError("Expected numeric value, got boolean.")
            try:
                num = int(raw_value) if self.type == "int" else float(raw_value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Expected {self.type}, got {raw_value!r}.") from exc
            if self.type == "int" and isinstance(raw_value, float) and not raw_value.is_integer():
                raise ValueError(f"Expected integer, got {raw_value!r}.")

            if self.min is not None and num < self.min:
                raise ValueError(f"Value {num} is below minimum {self.min}.")
            if self.max is not None and num > self.max:
                raise ValueError(f"Value {num} exceeds maximum {self.max}.")

            if self.scale_to is not None:
                assert self.min is not None and self.max is not None
                ratio = (float(num) - self.min) / (self.max - self.min)
                out_min, out_max = self.scale_to
                encoded_int = round(out_min + ratio * (out_max - out_min))
            else:
                encoded_int = int(round(num))

            if encoded_int < 0:
                raise ValueError(f"Encoded integer value {encoded_int} cannot be negative.")
            effective_fmt = fmt or "02x"
            rendered = format(encoded_int, effective_fmt)
            return rendered

        if self.type == "bool":
            if isinstance(raw_value, bool):
                key = "true" if raw_value else "false"
            elif isinstance(raw_value, str) and raw_value.strip().lower() in {"true", "false", "1", "0"}:
                key = "true" if raw_value.strip().lower() in {"true", "1"} else "false"
            else:
                raise ValueError(f"Expected boolean value, got {raw_value!r}.")
            assert self.values is not None
            hex_val = self.values[key]
            return hex_val.upper() if fmt and fmt.endswith("X") else hex_val

        if self.type == "enum":
            assert self.values is not None
            key = str(raw_value)
            if key not in self.values:
                allowed = ", ".join(self.values.keys())
                raise ValueError(f"Invalid choice {raw_value!r}; expected one of: {allowed}.")
            hex_val = self.values[key]
            return hex_val.upper() if fmt and fmt.endswith("X") else hex_val

        if self.type == "hex":
            if not isinstance(raw_value, str):
                raise ValueError(f"Expected hex string, got {raw_value!r}.")
            cleaned = _validate_hex_fragment(raw_value, "hex parameter")
            byte_len = len(cleaned) // 2
            if self.min_bytes is not None and byte_len < self.min_bytes:
                raise ValueError(f"Hex value must be at least {self.min_bytes} bytes.")
            if self.max_bytes is not None and byte_len > self.max_bytes:
                raise ValueError(f"Hex value must be at most {self.max_bytes} bytes.")
            return cleaned.upper() if fmt and fmt.endswith("X") else cleaned

        raise ValueError(f"Unsupported param type: {self.type}")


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

        if self.delay_after < 0:
            raise ValueError("delay_after must be >= 0.")

        has_static = self.payload_hex is not None
        has_template = self.template_hex is not None
        if has_static == has_template:
            raise ValueError("Specify exactly one of 'payload_hex' or 'template_hex'.")

        if self.payload_hex is not None:
            if self.params:
                raise ValueError("Static 'payload_hex' commands must not declare 'params'.")
            self.payload_hex = parse_hex_payload(self.payload_hex).hex()
            return self

        assert self.template_hex is not None
        template_clean = self.template_hex.replace(" ", "")
        if not template_clean:
            raise ValueError("template_hex must not be empty.")

        tokens = list(_PLACEHOLDER_RE.finditer(template_clean))
        if not tokens:
            raise ValueError("template_hex must include at least one {param} placeholder.")

        cursor = 0
        referenced: set[str] = set()
        for match in tokens:
            literal = template_clean[cursor : match.start()]
            if "{" in literal or "}" in literal:
                raise ValueError(f"Malformed placeholder syntax in template_hex near '{literal}'.")
            if not _HEX_CHARS_RE.match(literal):
                raise ValueError(f"Non-hex characters in template_hex literal segment '{literal}'.")
            param_name = match.group(1)
            fmt = match.group(2)
            if param_name not in self.params:
                raise ValueError(
                    f"Placeholder '{{{param_name}}}' is not declared in command 'params'."
                )
            param_spec = self.params[param_name]
            if fmt and param_spec.type not in {"int", "float"}:
                raise ValueError(
                    f"Numeric format ':{fmt}' cannot be used on {param_spec.type} parameter '{param_name}'."
                )
            if not fmt and param_spec.type in {"int", "float"}:
                raise ValueError(
                    f"Numeric parameter '{param_name}' requires an explicit hex width such as '{{{param_name}:02x}}'."
                )
            referenced.add(param_name)
            cursor = match.end()

        tail = template_clean[cursor:]
        if "{" in tail or "}" in tail:
            raise ValueError(f"Malformed placeholder syntax in template_hex near '{tail}'.")
        if not _HEX_CHARS_RE.match(tail):
            raise ValueError(f"Non-hex characters in template_hex literal segment '{tail}'.")

        unused = set(self.params.keys()) - referenced
        if unused:
            raise ValueError(f"Declared params unused in template_hex: {', '.join(sorted(unused))}")

        # Dry-run render using representative sample values to verify final byte alignment.
        sample_params = {name: spec.sample_value() for name, spec in self.params.items()}
        self.render_payload(sample_params)
        return self

    def render_payload(self, provided_params: dict[str, Any] | None = None) -> bytes:
        """Render final GATT payload bytes, validating all parameters."""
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

        assert self.template_hex is not None
        template_clean = self.template_hex.replace(" ", "")

        def _replace(match: re.Match[str]) -> str:
            param_name = match.group(1)
            fmt = match.group(2)
            return self.params[param_name].encode_value(resolved[param_name], fmt=fmt)

        rendered_hex = _PLACEHOLDER_RE.sub(_replace, template_clean)
        return parse_hex_payload(rendered_hex)


class YamlDriverProfile(BaseModel):
    """Top-level schema for community-contributed Tier 2 YAML profiles."""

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
    commands: dict[str, YamlCommandSpec] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_profile(self) -> YamlDriverProfile:
        if not _ID_RE.match(self.id):
            raise ValueError(
                f"Driver id '{self.id}' must be lowercase alphanumeric with '_' or '-'."
            )
        if self.characteristic_uuid is not None:
            self.characteristic_uuid = normalize_uuid(self.characteristic_uuid)
        if self.connect_timeout is not None and self.connect_timeout <= 0:
            raise ValueError("connect_timeout must be > 0.")
        if self.retries is not None and self.retries < 0:
            raise ValueError("retries must be >= 0.")

        for cmd_name, cmd_spec in self.commands.items():
            if not _ID_RE.match(cmd_name):
                raise ValueError(
                    f"Command '{cmd_name}' must be lowercase alphanumeric with '_' or '-'."
                )
            if cmd_spec.characteristic_uuid is None and self.characteristic_uuid is None:
                raise ValueError(
                    f"Command '{cmd_name}' must specify 'characteristic_uuid' or inherit one from the profile."
                )
        return self


def export_json_schema(output_path: Path | None = None) -> dict[str, Any]:
    """Generate JSON Schema for Tier 2 YAML driver profiles."""
    schema = YamlDriverProfile.model_json_schema()
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema["title"] = "DieEngs Tier 2 YAML BLE Driver Profile"
    if output_path is not None:
        output_path.write_text(json.dumps(schema, indent=2) + "\n", encoding="utf-8")
    return schema
