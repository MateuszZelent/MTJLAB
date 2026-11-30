"""Typed, unit-aware values and station parameter snapshots for spectrum persistence."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path

from app.domain.quantities import format_quantity_auto

AttributeScalar = str | bool | int | float | None
AttributeValue = AttributeScalar | tuple[AttributeScalar, ...]


def _normalize_utc_datetime(value: datetime, *, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{field_name} must be a datetime instance.")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} requires timezone evidence.")
    return value.astimezone(UTC)


def _parse_utc_datetime(raw: object, *, field_name: str) -> datetime:
    if isinstance(raw, datetime):
        return _normalize_utc_datetime(raw, field_name=field_name)
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{field_name} must be an ISO-8601 UTC timestamp string.")
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"{field_name} is not a valid ISO-8601 timestamp: {raw!r}.") from exc
    return _normalize_utc_datetime(parsed, field_name=field_name)


def _normalize_attribute_scalar(value: object, *, key: str) -> AttributeScalar:
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Device attribute {key!r} must be finite, got {value!r}.")
        return float(value)
    if isinstance(value, Enum):
        return _normalize_attribute_scalar(value.value, key=key)
    if isinstance(value, datetime):
        return _normalize_utc_datetime(value, field_name=f"Device attribute {key!r}").isoformat()
    if isinstance(value, Path):
        return str(value)
    # Handle NumPy scalar types gracefully without hard-importing numpy.
    item_method = getattr(value, "item", None)
    if callable(item_method):
        return _normalize_attribute_scalar(item_method(), key=key)
    raise TypeError(
        f"Device attribute {key!r} has unsupported type {type(value).__name__}; "
        "expected str, bool, int, float, None, or sequence thereof."
    )


def _normalize_attribute_value(value: object, *, key: str) -> AttributeValue:
    if isinstance(value, (list, tuple)):
        return tuple(_normalize_attribute_scalar(item, key=key) for item in value)
    return _normalize_attribute_scalar(value, key=key)


def _normalize_json_value(value: object, *, field_name: str) -> object:
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{field_name} contains a non-finite float: {value!r}.")
        return float(value)
    if isinstance(value, Enum):
        return _normalize_json_value(value.value, field_name=field_name)
    if isinstance(value, datetime):
        return _normalize_utc_datetime(value, field_name=field_name).isoformat()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        result: dict[str, object] = {}
        for k, v in sorted(value.items(), key=lambda pair: str(pair[0])):
            result[str(k)] = _normalize_json_value(v, field_name=f"{field_name}.{k}")
        return result
    if isinstance(value, (list, tuple)):
        return [_normalize_json_value(item, field_name=field_name) for item in value]
    item_method = getattr(value, "item", None)
    if callable(item_method):
        return _normalize_json_value(item_method(), field_name=field_name)
    raise TypeError(f"{field_name} contains unsupported JSON value type {type(value).__name__}.")


@dataclass(frozen=True, slots=True)
class ManualMetadataValue:
    """One last-confirmed device value offered by the manual HDF5 saver.

    ``value_si`` is already normalised at the device boundary.  The key is a
    stable persisted identity and deliberately carries a unit suffix where the
    value is dimensional (for example ``keithley.B.current_a``).
    """

    key: str
    device: str
    label: str
    dimension: str | None
    unit: str
    value_si: float
    source: str = "last confirmed value"
    recorded_at_utc: datetime | None = None

    def __post_init__(self) -> None:
        if self.recorded_at_utc is not None:
            normalized_ts = _normalize_utc_datetime(
                self.recorded_at_utc,
                field_name="Manual metadata timestamp",
            )
            object.__setattr__(self, "recorded_at_utc", normalized_ts)
        if not self.key.strip():
            raise ValueError("Manual metadata requires a stable key.")
        if not self.device.strip() or not self.label.strip():
            raise ValueError("Manual metadata requires a device and label.")
        if not self.unit.strip():
            raise ValueError("Manual metadata requires an explicit unit.")
        if isinstance(self.value_si, bool):
            raise TypeError(f"Manual metadata {self.key!r} value_si cannot be a boolean.")
        numeric_value = float(self.value_si)
        if not math.isfinite(numeric_value):
            raise ValueError(f"Manual metadata {self.key!r} is not finite.")
        object.__setattr__(self, "value_si", numeric_value)

    @property
    def display_value(self) -> str:
        """Format the normalised value for the selection dialog only."""

        if self.dimension:
            try:
                return format_quantity_auto(self.value_si, self.dimension)
            except (TypeError, ValueError):
                pass
        return f"{self.value_si:.9g} {self.unit}"

    def to_dict(self) -> dict[str, object]:
        """Serialize to a deterministic JSON-compatible mapping."""

        return {
            "key": self.key,
            "device": self.device,
            "label": self.label,
            "dimension": self.dimension,
            "unit": self.unit,
            "value_si": float(self.value_si),
            "source": self.source,
            "recorded_at_utc": (
                self.recorded_at_utc.isoformat()
                if self.recorded_at_utc is not None
                else None
            ),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> ManualMetadataValue:
        """Deserialize from a dictionary produced by :meth:`to_dict`."""

        if not isinstance(data, Mapping):
            raise TypeError("ManualMetadataValue.from_dict expects a mapping.")
        raw_ts = data.get("recorded_at_utc")
        recorded_at = (
            _parse_utc_datetime(raw_ts, field_name="Manual metadata timestamp")
            if raw_ts is not None
            else None
        )
        raw_dimension = data.get("dimension")
        if raw_dimension is not None and not isinstance(raw_dimension, str):
            raise TypeError("Manual metadata dimension must be a string or None.")
        raw_value = data["value_si"]
        if isinstance(raw_value, bool):
            raise TypeError("Manual metadata value_si cannot be a boolean.")
        return cls(
            key=str(data["key"]),
            device=str(data["device"]),
            label=str(data["label"]),
            dimension=raw_dimension,
            unit=str(data["unit"]),
            value_si=float(raw_value),
            source=str(data.get("source", "last confirmed value")),
            recorded_at_utc=recorded_at,
        )


@dataclass(frozen=True, slots=True)
class DeviceStateSnapshot:
    """Immutable non-blocking cached settings & readback snapshot for one device."""

    device_id: str
    device_label: str
    connection_state: str
    captured_at_utc: datetime
    idn: str = ""
    numeric_values: tuple[ManualMetadataValue, ...] = ()
    attributes: Mapping[str, AttributeValue] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.device_id, str) or not self.device_id.strip():
            raise ValueError("DeviceStateSnapshot requires a non-empty device_id.")
        if not isinstance(self.device_label, str) or not self.device_label.strip():
            raise ValueError("DeviceStateSnapshot requires a non-empty device_label.")
        if not isinstance(self.connection_state, str) or not self.connection_state.strip():
            raise ValueError("DeviceStateSnapshot requires a non-empty connection_state.")
        normalized_ts = _normalize_utc_datetime(
            self.captured_at_utc,
            field_name=f"DeviceStateSnapshot({self.device_id}).captured_at_utc",
        )
        object.__setattr__(self, "captured_at_utc", normalized_ts)
        object.__setattr__(self, "idn", str(self.idn or ""))

        if isinstance(self.numeric_values, (str, bytes)) or not isinstance(self.numeric_values, Sequence):
            raise TypeError("DeviceStateSnapshot.numeric_values must be a sequence of ManualMetadataValue.")
        values_tuple = tuple(self.numeric_values)
        seen_keys: set[str] = set()
        for item in values_tuple:
            if not isinstance(item, ManualMetadataValue):
                raise TypeError(
                    f"DeviceStateSnapshot({self.device_id}).numeric_values contains {type(item).__name__}; "
                    "expected ManualMetadataValue."
                )
            if item.key in seen_keys:
                raise ValueError(
                    f"DeviceStateSnapshot({self.device_id}) contains duplicate numeric key {item.key!r}."
                )
            seen_keys.add(item.key)
        object.__setattr__(self, "numeric_values", values_tuple)

        if not isinstance(self.attributes, Mapping):
            raise TypeError("DeviceStateSnapshot.attributes must be a mapping.")
        normalized_attrs: dict[str, AttributeValue] = {}
        for raw_key, raw_value in sorted(self.attributes.items(), key=lambda pair: str(pair[0])):
            if not isinstance(raw_key, str) or not raw_key.strip():
                raise ValueError("DeviceStateSnapshot.attributes keys must be non-empty strings.")
            normalized_attrs[raw_key] = _normalize_attribute_value(raw_value, key=raw_key)
        object.__setattr__(self, "attributes", normalized_attrs)

    def to_dict(self) -> dict[str, object]:
        """Serialize to a deterministic JSON-compatible mapping."""

        encoded_attrs: dict[str, object] = {}
        for key, value in sorted(self.attributes.items()):
            encoded_attrs[key] = list(value) if isinstance(value, tuple) else value
        return {
            "device_id": self.device_id,
            "device_label": self.device_label,
            "connection_state": self.connection_state,
            "captured_at_utc": self.captured_at_utc.isoformat(),
            "idn": self.idn,
            "numeric_values": [value.to_dict() for value in self.numeric_values],
            "attributes": encoded_attrs,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> DeviceStateSnapshot:
        """Deserialize from a dictionary produced by :meth:`to_dict`."""

        if not isinstance(data, Mapping):
            raise TypeError("DeviceStateSnapshot.from_dict expects a mapping.")
        raw_values = data.get("numeric_values", ())
        if isinstance(raw_values, (str, bytes)) or not isinstance(raw_values, Sequence):
            raise TypeError("DeviceStateSnapshot numeric_values must be a sequence.")
        raw_attrs = data.get("attributes", {})
        if not isinstance(raw_attrs, Mapping):
            raise TypeError("DeviceStateSnapshot attributes must be a mapping.")
        return cls(
            device_id=str(data["device_id"]),
            device_label=str(data["device_label"]),
            connection_state=str(data["connection_state"]),
            captured_at_utc=_parse_utc_datetime(
                data["captured_at_utc"],
                field_name="DeviceStateSnapshot.captured_at_utc",
            ),
            idn=str(data.get("idn", "") or ""),
            numeric_values=tuple(ManualMetadataValue.from_dict(item) for item in raw_values),
            attributes={str(k): v for k, v in raw_attrs.items()},
        )


@dataclass(frozen=True, slots=True)
class StationParameterSnapshot:
    """Complete multi-device station snapshot for reproducible spectrum saves & logs."""

    captured_at_utc: datetime
    schema_version: int = 1
    simulation: bool = False
    sample_target: Mapping[str, object] = field(default_factory=dict)
    operator_context: Mapping[str, object] = field(default_factory=dict)
    devices: tuple[DeviceStateSnapshot, ...] = ()

    def __post_init__(self) -> None:
        normalized_ts = _normalize_utc_datetime(
            self.captured_at_utc,
            field_name="StationParameterSnapshot.captured_at_utc",
        )
        object.__setattr__(self, "captured_at_utc", normalized_ts)
        if isinstance(self.schema_version, bool) or type(self.schema_version) is not int or self.schema_version < 1:
            raise ValueError("StationParameterSnapshot.schema_version must be a positive integer.")
        if not isinstance(self.simulation, bool):
            raise TypeError("StationParameterSnapshot.simulation must be a boolean.")
        if not isinstance(self.sample_target, Mapping):
            raise TypeError("StationParameterSnapshot.sample_target must be a mapping.")
        if not isinstance(self.operator_context, Mapping):
            raise TypeError("StationParameterSnapshot.operator_context must be a mapping.")
        object.__setattr__(
            self,
            "sample_target",
            _normalize_json_value(self.sample_target, field_name="sample_target"),
        )
        object.__setattr__(
            self,
            "operator_context",
            _normalize_json_value(self.operator_context, field_name="operator_context"),
        )

        if isinstance(self.devices, (str, bytes)) or not isinstance(self.devices, Sequence):
            raise TypeError("StationParameterSnapshot.devices must be a sequence of DeviceStateSnapshot.")
        devices_tuple = tuple(self.devices)
        seen_devices: set[str] = set()
        seen_keys: set[str] = set()
        for device in devices_tuple:
            if not isinstance(device, DeviceStateSnapshot):
                raise TypeError(
                    f"StationParameterSnapshot.devices contains {type(device).__name__}; "
                    "expected DeviceStateSnapshot."
                )
            if device.device_id in seen_devices:
                raise ValueError(
                    f"StationParameterSnapshot contains duplicate device_id {device.device_id!r}."
                )
            seen_devices.add(device.device_id)
            for item in device.numeric_values:
                if item.key in seen_keys:
                    raise ValueError(
                        f"StationParameterSnapshot contains duplicate numeric key {item.key!r}."
                    )
                seen_keys.add(item.key)
        object.__setattr__(self, "devices", devices_tuple)

    def all_numeric_values(self) -> tuple[ManualMetadataValue, ...]:
        """Return all unit-bearing numeric parameters across all devices."""

        values: list[ManualMetadataValue] = []
        for device in self.devices:
            values.extend(device.numeric_values)
        return tuple(values)

    def device_map(self) -> dict[str, DeviceStateSnapshot]:
        """Return a mapping from ``device_id`` to :class:`DeviceStateSnapshot`."""

        return {device.device_id: device for device in self.devices}

    def flat_parameters(self) -> dict[str, object]:
        """Return a flat deterministic dictionary of all station parameters and attributes."""

        flat: dict[str, object] = {}
        for device in self.devices:
            prefix = f"{device.device_id}."
            flat[f"{prefix}connection_state"] = device.connection_state
            if device.idn:
                flat[f"{prefix}idn"] = device.idn
            for attr_key, attr_val in device.attributes.items():
                qualified = attr_key if attr_key.startswith(prefix) else f"{prefix}{attr_key}"
                flat[qualified] = list(attr_val) if isinstance(attr_val, tuple) else attr_val
            for item in device.numeric_values:
                flat[item.key] = float(item.value_si)
        return dict(sorted(flat.items()))

    def to_dict(self) -> dict[str, object]:
        """Serialize to a deterministic JSON-compatible dictionary."""

        return {
            "schema_version": self.schema_version,
            "captured_at_utc": self.captured_at_utc.isoformat(),
            "simulation": self.simulation,
            "sample_target": dict(self.sample_target),
            "operator_context": dict(self.operator_context),
            "devices": [device.to_dict() for device in self.devices],
        }

    def to_json(self) -> str:
        """Serialize to deterministic UTF-8 JSON with NaN/inf rejected."""

        return json.dumps(self.to_dict(), ensure_ascii=False, allow_nan=False, sort_keys=True)

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> StationParameterSnapshot:
        """Deserialize from a dictionary produced by :meth:`to_dict`."""

        if not isinstance(data, Mapping):
            raise TypeError("StationParameterSnapshot.from_dict expects a mapping.")
        raw_devices = data.get("devices", ())
        if isinstance(raw_devices, (str, bytes)) or not isinstance(raw_devices, Sequence):
            raise TypeError("StationParameterSnapshot devices must be a sequence.")
        raw_schema = data.get("schema_version", 1)
        if isinstance(raw_schema, bool) or not isinstance(raw_schema, int):
            raise TypeError("StationParameterSnapshot schema_version must be an integer.")
        raw_simulation = data.get("simulation", False)
        if not isinstance(raw_simulation, bool):
            raise TypeError("StationParameterSnapshot simulation must be a boolean.")
        raw_sample = data.get("sample_target", {})
        raw_operator = data.get("operator_context", {})
        if not isinstance(raw_sample, Mapping) or not isinstance(raw_operator, Mapping):
            raise TypeError("StationParameterSnapshot sample_target and operator_context must be mappings.")
        return cls(
            captured_at_utc=_parse_utc_datetime(
                data["captured_at_utc"],
                field_name="StationParameterSnapshot.captured_at_utc",
            ),
            schema_version=raw_schema,
            simulation=raw_simulation,
            sample_target=dict(raw_sample),
            operator_context=dict(raw_operator),
            devices=tuple(DeviceStateSnapshot.from_dict(item) for item in raw_devices),
        )

    @classmethod
    def from_json(cls, raw: str) -> StationParameterSnapshot:
        """Deserialize from a JSON string produced by :meth:`to_json`."""

        return cls.from_dict(json.loads(raw))


