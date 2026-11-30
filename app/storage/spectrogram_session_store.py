"""Durable QuickSave and continuous synchronized multi-device spectrogram storage.

This module provides two self-contained, scientific-grade HDF5 + JSON persistence
formats for the Anritsu spectrogram workflow without altering the public
thaTEC/PyThat sweep schema:

1. **QuickSave** (``schema="spectrogram-quicksave-v1"``, ``schema_version=1``):
   Atomically persists the complete rolling float64 spectrogram matrix,
   optional current trace / saved display view / reference spectrum, full
   multi-device ``StationParameterSnapshot``, companion ``_metadata.json``, and
   an optional thread-safe headless PNG preview.
2. **Continuous Synchronized Logger** (``schema="spectrogram-continuous-v1"``,
   ``schema_version=1``):
   Incrementally appends spectrogram frames synchronized with full multi-device
   ``StationParameterSnapshot`` records and frame-aligned numeric parameter
   series.  The ``committed_frame_count`` boundary is updated last, flushes
   occur on frame 0 / parameter changes / periodic intervals, and unclosed or
   interrupted files remain readable up to the last committed frame.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import math
import os
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Self

import numpy as np

from app.devices.anritsu_ms2830a.adapter import ReferenceSpectrum, SpectrumTrace
from app.domain.errors import ExecutionError
from app.domain.manual_metadata import (
    DeviceStateSnapshot,
    ManualMetadataValue,
    StationParameterSnapshot,
)
from app.domain.spectrum_averaging import InstrumentAverageProvenance
from app.domain.spectrum_correction import SweepEvidence
from app.spectrum.processing import frequency_grids_match
from app.spectrum.streaming_statistics import dbm_to_w
from app.spectrum.transient_analysis import (
    REFERENCE_SUBTRACTION_MODES,
    SpectrogramCapture,
    TransientReferenceSpectrum,
)
from app.storage.filesystem_paths import native_path
from app.storage.naming import automated_run_file_stem
from app.storage.reference_store import ReferenceHdf5Store
from app.storage.saved_spectrum_view import (
    SavedSpectrumView,
    read_saved_spectrum_view,
    write_saved_spectrum_view,
)
from app.version import get_full_version

QUICKSAVE_SCHEMA = "spectrogram-quicksave-v1"
CONTINUOUS_LOG_SCHEMA = "spectrogram-continuous-v1"
SPECTROGRAM_SESSION_SCHEMA_VERSION = 1

ALLOWED_CLOSE_STATUSES: tuple[str, ...] = ("completed", "aborted", "faulted")
ALLOWED_REFERENCE_MODES: tuple[str, ...] = REFERENCE_SUBTRACTION_MODES

_CLEANUP_ERRORS = (
    ExecutionError,
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
)


def _application_version() -> str:
    try:
        from importlib.metadata import PackageNotFoundError, version

        return version("lab-control")
    except (PackageNotFoundError, ImportError):
        return get_full_version()


def _ensure_hdf5_path(path: Path) -> Path:
    """Ensure an HDF5 suffix without discarding dotted stems."""
    if path.suffix.lower() in {".h5", ".hdf5"}:
        return path
    return path.with_name(f"{path.name}.h5")


def _require_utc(value: datetime, *, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise ExecutionError(f"{field_name} must be a datetime instance.")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ExecutionError(f"{field_name} requires timezone evidence.")
    return value.astimezone(UTC)


def _parse_utc(raw: object, *, field_name: str) -> datetime:
    text = _as_text(raw).strip()
    if not text:
        raise ExecutionError(f"{field_name} is missing a UTC timestamp.")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ExecutionError(f"{field_name} is not a valid ISO-8601 timestamp: {text!r}.") from exc
    return _require_utc(parsed, field_name=field_name)


def _as_text(value: object) -> str:
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    if value is None:
        return ""
    return str(value)


def _dataset_compression(point_count: int) -> dict[str, object]:
    """Use light gzip for normal traces; skip compression for >= 10k-point traces."""
    if point_count >= 10_000:
        return {}
    return {"compression": "gzip", "compression_opts": 1}


def _h5_safe_child_name(key: str, existing: set[str]) -> str:
    """Map an arbitrary key onto a single-level HDF5 child name without collisions."""
    base = key.replace("/", "__").strip() or "parameter"
    if base not in existing:
        return base
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]
    candidate = f"{base}_{digest}"
    serial = 2
    while candidate in existing:
        candidate = f"{base}_{digest}_{serial}"
        serial += 1
    return candidate


def _validate_spectrum_vectors(
    frequencies_hz: object,
    powers_dbm: object,
    *,
    label: str,
) -> tuple[np.ndarray, np.ndarray]:
    try:
        freqs = np.array(frequencies_hz, dtype=np.float64, copy=True)
        powers = np.array(powers_dbm, dtype=np.float64, copy=True)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ExecutionError(f"{label} must contain real numeric frequency and power arrays.") from exc
    if freqs.ndim != 1 or powers.ndim != 1 or freqs.size < 2 or freqs.shape != powers.shape:
        raise ExecutionError(
            f"{label} must contain matching 1D frequency and power arrays with at least two points."
        )
    if not np.all(np.isfinite(freqs)) or np.any(np.diff(freqs) <= 0.0):
        raise ExecutionError(f"{label} frequencies must be finite and strictly increasing in Hz.")
    if not np.all(np.isfinite(powers)):
        raise ExecutionError(f"{label} powers must contain only finite dBm values.")
    return freqs, powers


def _validate_trace(trace: SpectrumTrace, *, label: str) -> tuple[np.ndarray, np.ndarray, datetime]:
    if not isinstance(trace, SpectrumTrace):
        raise ExecutionError(f"{label} must be a SpectrumTrace instance.")
    freqs, powers = _validate_spectrum_vectors(
        trace.frequencies_hz,
        trace.powers_dbm,
        label=label,
    )
    acquired_utc = _require_utc(trace.acquired_at_utc, field_name=f"{label}.acquired_at_utc")
    if trace.acquisition_started_at_utc is not None:
        _require_utc(trace.acquisition_started_at_utc, field_name=f"{label}.acquisition_started_at_utc")
    if trace.acquisition_completed_at_utc is not None:
        _require_utc(trace.acquisition_completed_at_utc, field_name=f"{label}.acquisition_completed_at_utc")
    return freqs, powers, acquired_utc


def _validate_reference(
    reference: ReferenceSpectrum | TransientReferenceSpectrum,
) -> tuple[np.ndarray, np.ndarray]:
    if isinstance(reference, ReferenceSpectrum):
        freqs, powers, _ = _validate_trace(reference.trace, label="ReferenceSpectrum.trace")
        _require_utc(reference.acquired_at_utc, field_name="ReferenceSpectrum.acquired_at_utc")
        return freqs, powers
    if isinstance(reference, TransientReferenceSpectrum):
        return _validate_spectrum_vectors(
            reference.frequencies_hz,
            reference.powers_dbm,
            label="TransientReferenceSpectrum",
        )
    raise ExecutionError(
        f"Unsupported reference type {type(reference).__name__}; "
        "expected ReferenceSpectrum or TransientReferenceSpectrum."
    )


def _atomic_write_bytes(path: Path, data: bytes, *, exclusive: bool = False) -> Path:
    target = Path(path)
    native_parent = native_path(target.parent, reserved=40)
    native_parent.mkdir(parents=True, exist_ok=True)
    native_target = native_path(target)
    if exclusive and native_target.exists():
        raise ExecutionError(f"Output file already exists: {target}")
    fd, tmp_name = tempfile.mkstemp(
        prefix=".tmp-",
        suffix=".part",
        dir=str(native_parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if exclusive:
            try:
                tmp_path.rename(native_target)
            except FileExistsError as exc:
                raise ExecutionError(f"Output file already exists: {target}") from exc
        else:
            os.replace(tmp_path, native_target)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    return target


def _atomic_write_json(path: Path, payload: object, *, exclusive: bool = False) -> Path:
    encoded = (
        json.dumps(payload, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")
    return _atomic_write_bytes(path, encoded, exclusive=exclusive)


def _fsync_file(path: Path) -> None:
    try:
        with native_path(path).open("r+b") as handle:
            os.fsync(handle.fileno())
    except OSError:
        # On some virtual/network filesystems fsync on reopen may be unsupported.
        pass


def _metadata_json_path_for(hdf5_path: Path) -> Path:
    return hdf5_path.with_name(f"{hdf5_path.stem}_metadata.json")


def _png_path_for(hdf5_path: Path) -> Path:
    return hdf5_path.with_name(f"{hdf5_path.stem}.png")


def build_spectrogram_session_path(
    directory: str | Path,
    *,
    kind: Literal["quicksave", "continuous"],
    sample_target: Mapping[str, object] | object | None = None,
    file_stem_override: str | None = None,
    timestamp: datetime | None = None,
) -> Path:
    """Build a collision-free UTC-timestamped HDF5 path inside ``directory``.

    Uses :func:`app.storage.naming.automated_run_file_stem` so sample, die
    coordinates, and device identifiers match sweep naming conventions.
    """
    if kind == "quicksave":
        kind_stem = "quicksave_spectrogram"
    elif kind == "continuous":
        kind_stem = "continuous_spectrogram"
    else:
        raise ValueError(f"Unsupported session kind {kind!r}; expected 'quicksave' or 'continuous'.")

    if timestamp is None:
        moment = datetime.now(UTC)
    else:
        if not isinstance(timestamp, datetime) or timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise ValueError("Session path timestamp requires timezone evidence.")
        moment = timestamp.astimezone(UTC)

    base_dir = Path(directory).expanduser()
    stem = automated_run_file_stem(
        kind_stem,
        sample_target=sample_target,
        file_stem_override=file_stem_override,
    )
    stamp = moment.strftime("%Y%m%dT%H%M%S.%fZ")

    # Keep companion paths portable under Windows MAX_PATH (260 chars) whenever possible.
    if os.name == "nt":
        resolved_dir_len = len(str(base_dir.resolve()).encode("utf-16-le")) // 2
        # Reserve space for `\_<stamp>_metadata.json` (+ serial margin).
        suffix_budget = len(stamp) + len("__metadata.json") + 4
        available = 248 - resolved_dir_len - 1 - suffix_budget
        if available < 8:
            # Drop microseconds when parent directory is already >200 chars on Windows.
            stamp = moment.strftime("%Y%m%dT%H%M%SZ")
            suffix_budget = len(stamp) + len("__metadata.json") + 4
            available = 248 - resolved_dir_len - 1 - suffix_budget
        max_stem_len = min(120, max(8, available))
        if len(stem) > max_stem_len:
            digest = hashlib.sha256(stem.encode("utf-8")).hexdigest()[:8]
            if max_stem_len <= 9:
                stem = digest[:max_stem_len]
            else:
                prefix_len = max_stem_len - 9
                prefix = stem[:prefix_len].rstrip("_.-")
                stem = f"{prefix}_{digest}" if prefix else digest

    def _is_taken(candidate_h5: Path) -> bool:
        return (
            native_path(candidate_h5).exists()
            or native_path(_metadata_json_path_for(candidate_h5)).exists()
            or native_path(_png_path_for(candidate_h5)).exists()
        )

    candidate = base_dir / f"{stem}_{stamp}.h5"
    serial = 2
    while _is_taken(candidate):
        candidate = base_dir / f"{stem}_{stamp}_{serial}.h5"
        serial += 1
    return candidate


def _write_trace_group(group: Any, trace: SpectrumTrace) -> None:
    freqs, powers, acquired_utc = _validate_trace(trace, label="current_trace")
    comp = _dataset_compression(freqs.size)
    ds_freq = group.create_dataset("frequencies_hz", data=freqs, dtype="f8", **comp)
    ds_freq.attrs["unit"] = "Hz"
    ds_freq.attrs["dimension"] = "frequency"
    ds_pow = group.create_dataset("powers_dbm", data=powers, dtype="f8", **comp)
    ds_pow.attrs["unit"] = "dBm"
    ds_pow.attrs["dimension"] = "log_power"
    group.attrs["trace_name"] = str(trace.trace_name)
    group.attrs["acquired_at_utc"] = acquired_utc.isoformat()
    group.attrs["sweep_evidence"] = str(trace.sweep_evidence.value)
    group.attrs["sweep_id"] = str(trace.sweep_id or "")
    group.attrs["configuration_generation"] = int(trace.configuration_generation)
    group.attrs["acquisition_started_at_utc"] = (
        trace.acquisition_started_at_utc.astimezone(UTC).isoformat()
        if trace.acquisition_started_at_utc is not None
        else ""
    )
    group.attrs["acquisition_completed_at_utc"] = (
        trace.acquisition_completed_at_utc.astimezone(UTC).isoformat()
        if trace.acquisition_completed_at_utc is not None
        else ""
    )
    group.attrs["instrument_average_json"] = (
        json.dumps(trace.instrument_average.metadata(), ensure_ascii=False, allow_nan=False, sort_keys=True)
        if trace.instrument_average is not None
        else ""
    )


def _read_trace_group(group: Any) -> SpectrumTrace:
    try:
        freqs, powers = _validate_spectrum_vectors(
            group["frequencies_hz"][:],
            group["powers_dbm"][:],
            label="Stored current_trace",
        )
        acquired = _parse_utc(group.attrs.get("acquired_at_utc"), field_name="current_trace.acquired_at_utc")
        raw_evidence = _as_text(group.attrs.get("sweep_evidence", SweepEvidence.UNKNOWN.value))
        evidence = SweepEvidence(raw_evidence)
        raw_sweep_id = _as_text(group.attrs.get("sweep_id", ""))
        raw_started = _as_text(group.attrs.get("acquisition_started_at_utc", "")).strip()
        raw_completed = _as_text(group.attrs.get("acquisition_completed_at_utc", "")).strip()
        raw_avg = _as_text(group.attrs.get("instrument_average_json", "")).strip()
        instrument_avg = (
            InstrumentAverageProvenance.from_metadata(json.loads(raw_avg)) if raw_avg else None
        )
        return SpectrumTrace(
            frequencies_hz=tuple(float(v) for v in freqs.tolist()),
            powers_dbm=tuple(float(v) for v in powers.tolist()),
            acquired_at_utc=acquired,
            trace_name=_as_text(group.attrs.get("trace_name", "TRAC1")),
            sweep_evidence=evidence,
            sweep_id=raw_sweep_id or None,
            acquisition_started_at_utc=_parse_utc(raw_started, field_name="acquisition_started_at_utc")
            if raw_started
            else None,
            acquisition_completed_at_utc=_parse_utc(raw_completed, field_name="acquisition_completed_at_utc")
            if raw_completed
            else None,
            configuration_generation=int(group.attrs.get("configuration_generation", 0)),
            instrument_average=instrument_avg,
        )
    except ExecutionError:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise ExecutionError(f"Stored current_trace group is invalid: {exc}") from exc


def _write_reference_group(
    group: Any,
    reference: ReferenceSpectrum | TransientReferenceSpectrum,
    *,
    reference_mode: str,
    simulation: bool,
) -> dict[str, object]:
    freqs, powers = _validate_reference(reference)
    comp = _dataset_compression(freqs.size)
    ds_freq = group.create_dataset("frequencies_hz", data=freqs, dtype="f8", **comp)
    ds_freq.attrs["unit"] = "Hz"
    ds_freq.attrs["dimension"] = "frequency"
    ds_pow = group.create_dataset("powers_dbm", data=powers, dtype="f8", **comp)
    ds_pow.attrs["unit"] = "dBm"
    ds_pow.attrs["dimension"] = "log_power"

    if isinstance(reference, ReferenceSpectrum):
        meta = ReferenceHdf5Store.metadata(reference, simulation_mode=simulation)
        meta["source_file"] = reference.source_file
        meta["saved_to_file"] = bool(reference.saved_to_file)
        label = reference.notes or f"{reference.kind} (avg {reference.average_count})"
        group.attrs["reference_type"] = "ReferenceSpectrum"
        group.attrs["label"] = label
        group.attrs["kind"] = str(reference.kind)
        group.attrs["average_count"] = int(reference.average_count)
        group.attrs["reference_mode"] = reference_mode
        group.attrs["acquired_at_utc"] = reference.acquired_at_utc.astimezone(UTC).isoformat()
        group.attrs["trace_name"] = str(reference.trace.trace_name)
        group.attrs["metadata_json"] = json.dumps(meta, ensure_ascii=False, allow_nan=False, sort_keys=True)
        return {
            "reference_type": "ReferenceSpectrum",
            "label": label,
            "kind": str(reference.kind),
            "average_count": int(reference.average_count),
            "reference_mode": reference_mode,
            "acquired_at_utc": reference.acquired_at_utc.astimezone(UTC).isoformat(),
            "point_count": int(freqs.size),
        }

    group.attrs["reference_type"] = "TransientReferenceSpectrum"
    group.attrs["label"] = str(reference.label)
    group.attrs["kind"] = "transient_reference"
    group.attrs["average_count"] = 1
    group.attrs["reference_mode"] = reference_mode
    group.attrs["acquired_at_utc"] = ""
    group.attrs["trace_name"] = ""
    group.attrs["metadata_json"] = "{}"
    return {
        "reference_type": "TransientReferenceSpectrum",
        "label": str(reference.label),
        "kind": "transient_reference",
        "average_count": 1,
        "reference_mode": reference_mode,
        "acquired_at_utc": None,
        "point_count": int(freqs.size),
    }


def _read_reference_group(group: Any) -> ReferenceSpectrum | TransientReferenceSpectrum:
    try:
        freqs, powers = _validate_spectrum_vectors(
            group["frequencies_hz"][:],
            group["powers_dbm"][:],
            label="Stored reference spectrum",
        )
        ref_type = _as_text(group.attrs.get("reference_type", "TransientReferenceSpectrum"))
        if ref_type == "TransientReferenceSpectrum":
            return TransientReferenceSpectrum(
                frequencies_hz=freqs,
                powers_dbm=powers,
                label=_as_text(group.attrs.get("label", "Reference")) or "Reference",
            )
        if ref_type != "ReferenceSpectrum":
            raise ExecutionError(f"Unsupported stored reference_type {ref_type!r}.")
        meta = json.loads(_as_text(group.attrs.get("metadata_json", "{}")) or "{}")
        acquired = _parse_utc(
            group.attrs.get("acquired_at_utc") or meta.get("acquired_at_utc"),
            field_name="reference.acquired_at_utc",
        )
        evidence = meta.get("instrument_average")
        trace = SpectrumTrace(
            frequencies_hz=tuple(float(v) for v in freqs.tolist()),
            powers_dbm=tuple(float(v) for v in powers.tolist()),
            acquired_at_utc=acquired,
            trace_name=_as_text(group.attrs.get("trace_name", "TRAC1")) or "TRAC1",
            instrument_average=(
                InstrumentAverageProvenance.from_metadata(evidence) if evidence is not None else None
            ),
        )
        return ReferenceSpectrum(
            trace=trace,
            kind=str(meta.get("kind", _as_text(group.attrs.get("kind", "single")))),
            average_count=int(meta.get("average_count", int(group.attrs.get("average_count", 1)))),
            acquired_at_utc=acquired,
            source_device_idn=str(meta.get("source_device_idn", "")),
            firmware=str(meta.get("firmware", "")),
            hardware_options=tuple(str(item) for item in meta.get("hardware_options", ())),
            reference_level_dbm=(
                None if meta.get("reference_level_dbm") is None else float(meta["reference_level_dbm"])
            ),
            advanced_configuration_known=bool(meta.get("advanced_configuration_known", False)),
            rbw_auto=meta.get("rbw_auto"),
            rbw_hz=None if meta.get("rbw_hz") is None else float(meta["rbw_hz"]),
            vbw_mode=str(meta.get("vbw_mode", "")),
            vbw_filter_mode=meta.get("vbw_filter_mode"),
            vbw_hz=None if meta.get("vbw_hz") is None else float(meta["vbw_hz"]),
            detector=str(meta.get("detector", "")),
            attenuation_auto=meta.get("attenuation_auto"),
            attenuation_db=None if meta.get("attenuation_db") is None else float(meta["attenuation_db"]),
            preamplifier_enabled=meta.get("preamplifier_enabled"),
            sweep_time_auto=meta.get("sweep_time_auto"),
            sweep_time_s=None if meta.get("sweep_time_s") is None else float(meta["sweep_time_s"]),
            source_file=str(meta.get("source_file", "")),
            notes=str(meta.get("notes", "")),
            saved_to_file=bool(meta.get("saved_to_file", False)),
            grid_hash=str(meta.get("grid_hash", "")),
            timing_context=meta.get("timing_context"),
        )
    except ExecutionError:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise ExecutionError(f"Stored reference group is invalid: {exc}") from exc


def _write_station_device_subgroups(devices_group: Any, devices: tuple[DeviceStateSnapshot, ...]) -> None:
    """Write human/HDFView-browsable subgroups under ``/station/devices/<device_id>/``."""
    used_device_names: set[str] = set()
    for device in devices:
        group_name = _h5_safe_child_name(device.device_id, used_device_names)
        used_device_names.add(group_name)
        dev_group = devices_group.create_group(group_name)
        dev_group.attrs["device_id"] = device.device_id
        dev_group.attrs["device_label"] = device.device_label
        dev_group.attrs["connection_state"] = device.connection_state
        dev_group.attrs["captured_at_utc"] = device.captured_at_utc.isoformat()
        dev_group.attrs["idn"] = device.idn
        dev_group.attrs["attributes_json"] = json.dumps(
            {
                k: list(v) if isinstance(v, tuple) else v
                for k, v in sorted(device.attributes.items())
            },
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
        )
        attrs_group = dev_group.create_group("attributes")
        for attr_key, attr_val in sorted(device.attributes.items()):
            if attr_val is None:
                attrs_group.attrs[attr_key] = ""
            elif isinstance(attr_val, (bool, int, float, str)):
                attrs_group.attrs[attr_key] = attr_val
            else:
                attrs_group.attrs[attr_key] = json.dumps(
                    list(attr_val), ensure_ascii=False, allow_nan=False
                )
        numeric_group = dev_group.create_group("numeric_values")
        used_param_names: set[str] = set()
        for item in device.numeric_values:
            ds_name = _h5_safe_child_name(item.key, used_param_names)
            used_param_names.add(ds_name)
            dset = numeric_group.create_dataset(ds_name, data=np.float64(item.value_si), dtype="f8")
            dset.attrs["key"] = item.key
            dset.attrs["device"] = item.device
            dset.attrs["label"] = item.label
            dset.attrs["dimension"] = item.dimension or ""
            dset.attrs["unit"] = item.unit
            dset.attrs["source"] = item.source
            dset.attrs["recorded_at_utc"] = (
                item.recorded_at_utc.isoformat() if item.recorded_at_utc is not None else ""
            )


def _strictly_increasing_edges(centers: np.ndarray, *, fallback_step: float = 1.0) -> np.ndarray:
    arr = np.asarray(centers, dtype=np.float64)
    if arr.size == 1:
        half = 0.5 * fallback_step
        return np.array([arr[0] - half, arr[0] + half], dtype=np.float64)
    diffs = np.diff(arr)
    positive = diffs[diffs > 0.0]
    if positive.size == 0:
        arr = np.arange(arr.size, dtype=np.float64) * fallback_step
        diffs = np.diff(arr)
    else:
        min_step = float(np.median(positive)) * 1e-3
        if np.any(diffs <= 0.0):
            adjusted = arr.copy()
            for idx in range(1, adjusted.size):
                if adjusted[idx] <= adjusted[idx - 1]:
                    adjusted[idx] = adjusted[idx - 1] + min_step
            arr = adjusted
            diffs = np.diff(arr)
    edges = np.empty(arr.size + 1, dtype=np.float64)
    edges[1:-1] = arr[:-1] + 0.5 * diffs
    edges[0] = arr[0] - 0.5 * diffs[0]
    edges[-1] = arr[-1] + 0.5 * diffs[-1]
    return edges


def _frequency_display_scale(frequencies_hz: np.ndarray) -> tuple[float, str]:
    max_abs = float(np.max(np.abs(frequencies_hz)))
    if max_abs >= 1e9:
        return 1e-9, "GHz"
    if max_abs >= 1e6:
        return 1e-6, "MHz"
    if max_abs >= 1e3:
        return 1e-3, "kHz"
    return 1.0, "Hz"


def _render_quicksave_png_bytes(
    request: QuickSaveRequest,
    *,
    created_at_utc: datetime,
) -> bytes:
    """Render a thread-safe headless PNG preview using Matplotlib Agg OO API."""
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    capture = request.capture
    freqs_hz = capture.frequencies_hz
    display_matrix = capture.powers_dbm
    z_label = "Power"
    z_unit = "dBm"
    cmap = "viridis"
    symmetric = False

    if request.reference is not None and request.reference_mode != "none":
        if isinstance(request.reference, ReferenceSpectrum):
            ref_freqs = np.asarray(request.reference.trace.frequencies_hz, dtype=np.float64)
            ref_powers = np.asarray(request.reference.trace.powers_dbm, dtype=np.float64)
        else:
            ref_freqs = request.reference.frequencies_hz
            ref_powers = request.reference.powers_dbm
        if frequency_grids_match(freqs_hz, ref_freqs):
            if request.reference_mode == "difference_db":
                display_matrix = capture.powers_dbm - ref_powers[None, :]
                z_label = "Signal - reference"
                z_unit = "dB"
            elif request.reference_mode == "subtract_power_signed":
                sig_w = np.vstack([dbm_to_w(row) for row in capture.powers_dbm])
                ref_w = dbm_to_w(ref_powers)
                display_matrix = sig_w - ref_w[None, :]
                z_label = "Signed residual"
                z_unit = "W"
                cmap = "RdBu_r"
                symmetric = True

    freq_scale, freq_unit = _frequency_display_scale(freqs_hz)
    freqs_scaled = freqs_hz * freq_scale

    sample_id = str(request.station.sample_target.get("sample_id", "") or "").strip()
    title_prefix = f"{sample_id} | " if sample_id else ""
    stamp_short = created_at_utc.strftime("%Y-%m-%d %H:%M:%S UTC")

    fig = Figure(figsize=(6.8, 4.8), dpi=200, facecolor="white")
    canvas = FigureCanvasAgg(fig)
    ax = fig.add_subplot(111)

    if capture.frame_count == 1:
        ax.plot(freqs_scaled, display_matrix[0], color="#0072B2", linewidth=1.35)
        ax.set_xlabel(f"Frequency ({freq_unit})")
        ax.set_ylabel(f"{z_label} ({z_unit})")
        ax.grid(True, linestyle="--", alpha=0.35)
        ax.set_title(f"{title_prefix}Anritsu QuickSave (1 frame) - {stamp_short}", fontsize=10)
    else:
        use_frame_axis = capture.duration_s <= 0.0
        t_centers = (
            np.arange(capture.frame_count, dtype=np.float64)
            if use_frame_axis
            else (capture.timestamps_s - capture.timestamps_s[0])
        )
        f_edges = _strictly_increasing_edges(freqs_scaled)
        t_edges = _strictly_increasing_edges(t_centers, fallback_step=1.0)
        t_label = "Frame index" if use_frame_axis else "Elapsed time (s)"

        finite = display_matrix[np.isfinite(display_matrix)]
        if finite.size == 0:
            vmin, vmax = 0.0, 1.0
        else:
            vmin, vmax = (float(v) for v in np.percentile(finite, (2.0, 98.0)))
            if not (vmin < vmax):
                vmin, vmax = float(np.min(finite)), float(np.max(finite))
            if not (vmin < vmax):
                pad = max(abs(vmin) * 0.05, 1e-15 if z_unit == "W" else 1.0)
                vmin, vmax = vmin - pad, vmax + pad
            if symmetric:
                bound = max(abs(vmin), abs(vmax), 1e-15 if z_unit == "W" else 1.0)
                vmin, vmax = -bound, bound

        if request.swap_axes:
            mesh = ax.pcolormesh(
                t_edges,
                f_edges,
                display_matrix.T,
                cmap=cmap,
                vmin=vmin,
                vmax=vmax,
                shading="flat",
            )
            ax.set_xlabel(t_label)
            ax.set_ylabel(f"Frequency ({freq_unit})")
        else:
            mesh = ax.pcolormesh(
                f_edges,
                t_edges,
                display_matrix,
                cmap=cmap,
                vmin=vmin,
                vmax=vmax,
                shading="flat",
            )
            ax.set_xlabel(f"Frequency ({freq_unit})")
            ax.set_ylabel(t_label)

        cbar = fig.colorbar(mesh, ax=ax, pad=0.02)
        cbar.set_label(f"{z_label} ({z_unit})")
        ax.set_title(
            f"{title_prefix}Anritsu Spectrogram QuickSave "
            f"({capture.frame_count} frames, {capture.duration_s:.1f} s) - {stamp_short}",
            fontsize=9.5,
        )

    fig.tight_layout()
    buffer = io.BytesIO()
    canvas.print_png(buffer)
    return buffer.getvalue()


@dataclass(frozen=True, slots=True)
class QuickSaveRequest:
    """Validated payload for an atomic spectrogram + station-state QuickSave."""

    capture: SpectrogramCapture
    station: StationParameterSnapshot
    directory: Path | str
    destination: Path | None = None
    source_window: str = "spectrogram_floating"
    current_trace: SpectrumTrace | None = None
    reference: ReferenceSpectrum | TransientReferenceSpectrum | None = None
    reference_mode: str = "none"
    saved_display: SavedSpectrumView | None = None
    window_seconds: float | None = None
    spectrogram_source: str = "raw"
    swap_axes: bool = False
    settings_source: str = ""
    write_png: bool = True
    file_stem_override: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.capture, SpectrogramCapture):
            raise ExecutionError("QuickSaveRequest requires a SpectrogramCapture.")
        if not isinstance(self.station, StationParameterSnapshot):
            raise ExecutionError("QuickSaveRequest requires a StationParameterSnapshot.")
        object.__setattr__(self, "directory", Path(self.directory).expanduser())
        if self.destination is not None:
            object.__setattr__(self, "destination", Path(self.destination).expanduser())
        if not isinstance(self.source_window, str) or not self.source_window.strip():
            raise ExecutionError("QuickSaveRequest requires a non-empty source_window.")
        if not isinstance(self.spectrogram_source, str) or not self.spectrogram_source.strip():
            raise ExecutionError("QuickSaveRequest requires a non-empty spectrogram_source.")
        if self.reference_mode not in ALLOWED_REFERENCE_MODES:
            raise ExecutionError(
                f"Unsupported reference_mode {self.reference_mode!r}; expected one of {ALLOWED_REFERENCE_MODES}."
            )
        if not isinstance(self.swap_axes, bool) or not isinstance(self.write_png, bool):
            raise ExecutionError("QuickSaveRequest swap_axes and write_png must be booleans.")
        if self.window_seconds is not None:
            if (
                isinstance(self.window_seconds, bool)
                or not math.isfinite(float(self.window_seconds))
                or float(self.window_seconds) <= 0.0
            ):
                raise ExecutionError("QuickSaveRequest window_seconds must be finite and positive when provided.")
            object.__setattr__(self, "window_seconds", float(self.window_seconds))
        for idx, ts in enumerate(self.capture.acquired_at_utc):
            _require_utc(ts, field_name=f"capture.acquired_at_utc[{idx}]")
        if self.current_trace is not None:
            _validate_trace(self.current_trace, label="QuickSaveRequest.current_trace")
        if self.reference is not None:
            _validate_reference(self.reference)


@dataclass(frozen=True, slots=True)
class QuickSaveResult:
    """Summary returned after an atomic QuickSave succeeds."""

    hdf5_path: Path
    metadata_json_path: Path
    png_path: Path | None
    frame_count: int
    point_count: int
    device_count: int
    parameter_count: int
    created_at_utc: datetime


@dataclass(frozen=True, slots=True)
class LoadedQuickSave:
    """Round-trip decoded QuickSave artefact."""

    path: Path
    schema: str
    schema_version: int
    created_at_utc: datetime
    status: str
    source_window: str
    spectrogram_source: str
    reference_mode: str
    swap_axes: bool
    window_seconds: float | None
    capture: SpectrogramCapture
    station: StationParameterSnapshot
    current_trace: SpectrumTrace | None
    reference: ReferenceSpectrum | TransientReferenceSpectrum | None
    saved_display: SavedSpectrumView | None
    settings_source: str


def save_spectrogram_quicksave(request: QuickSaveRequest) -> QuickSaveResult:
    """Persist a full rolling spectrogram and complete station metadata atomically."""
    if not isinstance(request, QuickSaveRequest):
        raise ExecutionError("save_spectrogram_quicksave expects a QuickSaveRequest.")
    try:
        import h5py
    except ImportError as exc:
        raise ExecutionError("Saving spectrogram QuickSave requires h5py.") from exc

    created_at_utc = datetime.now(UTC)
    if request.destination is not None:
        hdf5_path = _ensure_hdf5_path(request.destination)
        if native_path(hdf5_path).exists():
            raise ExecutionError(f"QuickSave target HDF5 already exists: {hdf5_path}")
    else:
        hdf5_path = build_spectrogram_session_path(
            request.directory,
            kind="quicksave",
            sample_target=request.station.sample_target or None,
            file_stem_override=request.file_stem_override,
            timestamp=created_at_utc,
        )

    native_parent = native_path(hdf5_path.parent, reserved=40)
    native_parent.mkdir(parents=True, exist_ok=True)
    metadata_json_path = _metadata_json_path_for(hdf5_path)
    png_path = _png_path_for(hdf5_path) if request.write_png else None

    if native_path(metadata_json_path).exists():
        raise ExecutionError(f"QuickSave companion metadata already exists: {metadata_json_path}")
    if png_path is not None and native_path(png_path).exists():
        raise ExecutionError(f"QuickSave companion PNG already exists: {png_path}")

    capture = request.capture
    station = request.station
    all_numeric = station.all_numeric_values()

    # Pre-render PNG bytes before touching disk so any rendering error aborts cleanly.
    png_bytes = (
        _render_quicksave_png_bytes(request, created_at_utc=created_at_utc)
        if png_path is not None
        else None
    )

    fd, tmp_h5_name = tempfile.mkstemp(
        prefix=".qs-",
        suffix=".h5.tmp",
        dir=str(native_parent),
    )
    os.close(fd)
    tmp_h5_path = Path(tmp_h5_name)
    reference_summary: dict[str, object] | None = None

    try:
        with h5py.File(tmp_h5_path, "w", libver="latest") as h5:
            str_dtype = h5py.string_dtype("utf-8")
            h5.attrs["schema"] = QUICKSAVE_SCHEMA
            h5.attrs["schema_version"] = SPECTROGRAM_SESSION_SCHEMA_VERSION
            h5.attrs["created_at_utc"] = created_at_utc.isoformat()
            h5.attrs["status"] = "completed"
            h5.attrs["running"] = False
            h5.attrs["simulation"] = bool(station.simulation)
            h5.attrs["application_version"] = _application_version()
            h5.attrs["source_window"] = request.source_window
            h5.attrs["spectrogram_source"] = request.spectrogram_source
            h5.attrs["reference_mode"] = request.reference_mode
            h5.attrs["swap_axes"] = bool(request.swap_axes)
            h5.attrs["frame_count"] = int(capture.frame_count)
            h5.attrs["point_count"] = int(capture.point_count)
            h5.attrs["device_count"] = len(station.devices)
            h5.attrs["parameter_count"] = len(all_numeric)
            if request.window_seconds is not None:
                h5.attrs["window_seconds"] = float(request.window_seconds)

            spec_group = h5.create_group("spectrogram")
            comp = _dataset_compression(capture.point_count)
            ds_freq = spec_group.create_dataset(
                "frequencies_hz",
                data=np.asarray(capture.frequencies_hz, dtype=np.float64),
                dtype="f8",
                **comp,
            )
            ds_freq.attrs["unit"] = "Hz"
            ds_freq.attrs["dimension"] = "frequency"

            ds_time = spec_group.create_dataset(
                "timestamps_s",
                data=np.asarray(capture.timestamps_s, dtype=np.float64),
                dtype="f8",
            )
            ds_time.attrs["unit"] = "s"
            ds_time.attrs["dimension"] = "time"

            utc_strings = [ts.astimezone(UTC).isoformat() for ts in capture.acquired_at_utc]
            ds_utc = spec_group.create_dataset(
                "acquired_at_utc",
                data=np.array(utc_strings, dtype=object) if utc_strings else np.empty((0,), dtype=object),
                dtype=str_dtype,
            )
            ds_utc.attrs["timezone"] = "UTC"
            ds_utc.attrs["format"] = "ISO-8601"
            ds_utc.attrs["present"] = bool(utc_strings)

            ds_pow = spec_group.create_dataset(
                "powers_dbm",
                data=np.asarray(capture.powers_dbm, dtype=np.float64),
                dtype="f8",
                **comp,
            )
            ds_pow.attrs["unit"] = "dBm"
            ds_pow.attrs["dimension"] = "log_power"
            ds_pow.attrs["axes"] = "frame,frequency"

            spec_group.attrs["source_label"] = capture.source_label
            spec_group.attrs["spectrogram_source"] = request.spectrogram_source
            spec_group.attrs["swap_axes"] = bool(request.swap_axes)
            spec_group.attrs["frame_count"] = int(capture.frame_count)
            spec_group.attrs["point_count"] = int(capture.point_count)
            spec_group.attrs["duration_s"] = float(capture.duration_s)
            if request.window_seconds is not None:
                spec_group.attrs["window_seconds"] = float(request.window_seconds)
            spec_group.attrs["capture_metadata_json"] = json.dumps(
                {str(k): str(v) for k, v in sorted(capture.metadata.items())},
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
            )

            if request.current_trace is not None:
                _write_trace_group(h5.create_group("current_trace"), request.current_trace)

            if request.saved_display is not None:
                write_saved_spectrum_view(
                    h5.create_group("saved_display"),
                    request.saved_display,
                    _dataset_compression,
                )

            if request.reference is not None:
                reference_summary = _write_reference_group(
                    h5.create_group("reference"),
                    request.reference,
                    reference_mode=request.reference_mode,
                    simulation=station.simulation,
                )

            station_group = h5.create_group("station")
            station_group.create_dataset("snapshot_json", data=station.to_json(), dtype=str_dtype)
            station_group.create_dataset(
                "sample_target_json",
                data=json.dumps(dict(station.sample_target), ensure_ascii=False, allow_nan=False, sort_keys=True),
                dtype=str_dtype,
            )
            station_group.create_dataset(
                "operator_context_json",
                data=json.dumps(dict(station.operator_context), ensure_ascii=False, allow_nan=False, sort_keys=True),
                dtype=str_dtype,
            )
            station_group.create_dataset("settings_yaml", data=str(request.settings_source), dtype=str_dtype)
            _write_station_device_subgroups(station_group.create_group("devices"), station.devices)

            h5.flush()

        _fsync_file(tmp_h5_path)

        metadata_payload: dict[str, object] = {
            "schema": QUICKSAVE_SCHEMA,
            "schema_version": SPECTROGRAM_SESSION_SCHEMA_VERSION,
            "created_at_utc": created_at_utc.isoformat(),
            "status": "completed",
            "application_version": _application_version(),
            "hdf5_file": hdf5_path.name,
            "png_file": png_path.name if png_path is not None else None,
            "source_window": request.source_window,
            "spectrogram_source": request.spectrogram_source,
            "reference_mode": request.reference_mode,
            "swap_axes": bool(request.swap_axes),
            "window_seconds": request.window_seconds,
            "spectrogram": {
                "frame_count": int(capture.frame_count),
                "point_count": int(capture.point_count),
                "start_hz": float(capture.frequencies_hz[0]),
                "stop_hz": float(capture.frequencies_hz[-1]),
                "duration_s": float(capture.duration_s),
                "source_label": capture.source_label,
                "units": {"frequency": "Hz", "time": "s", "power": "dBm"},
                "capture_metadata": {str(k): str(v) for k, v in sorted(capture.metadata.items())},
            },
            "has_current_trace": request.current_trace is not None,
            "has_saved_display": request.saved_display is not None,
            "has_reference": request.reference is not None,
            "reference": reference_summary,
            "station": station.to_dict(),
            "flat_parameters": station.flat_parameters(),
        }

        try:
            tmp_h5_path.rename(native_path(hdf5_path))
        except FileExistsError as exc:
            raise ExecutionError(f"QuickSave target HDF5 already exists: {hdf5_path}") from exc

        _atomic_write_json(metadata_json_path, metadata_payload, exclusive=True)
        if png_path is not None and png_bytes is not None:
            _atomic_write_bytes(png_path, png_bytes, exclusive=True)
    finally:
        with contextlib.suppress(OSError):
            tmp_h5_path.unlink(missing_ok=True)

    return QuickSaveResult(
        hdf5_path=hdf5_path,
        metadata_json_path=metadata_json_path,
        png_path=png_path,
        frame_count=int(capture.frame_count),
        point_count=int(capture.point_count),
        device_count=len(station.devices),
        parameter_count=len(all_numeric),
        created_at_utc=created_at_utc,
    )


def load_spectrogram_quicksave(path: str | Path) -> LoadedQuickSave:
    """Load and validate a QuickSave HDF5 file with exact round-trip fidelity."""
    try:
        import h5py
    except ImportError as exc:
        raise ExecutionError("Loading spectrogram QuickSave requires h5py.") from exc

    target = Path(path).expanduser()
    try:
        with h5py.File(native_path(target), "r") as h5:
            schema = _as_text(h5.attrs.get("schema"))
            if schema != QUICKSAVE_SCHEMA:
                raise ExecutionError(
                    f"File {target.name} has schema {schema!r}; expected {QUICKSAVE_SCHEMA!r}."
                )
            schema_version = int(h5.attrs.get("schema_version", 0))
            if schema_version != SPECTROGRAM_SESSION_SCHEMA_VERSION:
                raise ExecutionError(
                    f"Unsupported QuickSave schema_version {schema_version!r} in {target.name}."
                )
            created_at = _parse_utc(h5.attrs.get("created_at_utc"), field_name="quicksave.created_at_utc")
            status = _as_text(h5.attrs.get("status", "completed"))
            source_window = _as_text(h5.attrs.get("source_window", "spectrogram_floating"))
            spectrogram_source = _as_text(h5.attrs.get("spectrogram_source", "raw"))
            reference_mode = _as_text(h5.attrs.get("reference_mode", "none"))
            swap_axes = bool(h5.attrs.get("swap_axes", False))
            window_seconds = (
                float(h5.attrs["window_seconds"]) if "window_seconds" in h5.attrs else None
            )

            if "spectrogram" not in h5 or "station" not in h5:
                raise ExecutionError(f"QuickSave file {target.name} is missing /spectrogram or /station.")

            spec = h5["spectrogram"]
            freqs = np.array(spec["frequencies_hz"][:], dtype=np.float64)
            timestamps = np.array(spec["timestamps_s"][:], dtype=np.float64)
            powers = np.array(spec["powers_dbm"][:], dtype=np.float64)
            raw_utcs = spec["acquired_at_utc"].asstr()[:] if "acquired_at_utc" in spec else ()
            utcs = tuple(
                _parse_utc(item, field_name=f"spectrogram.acquired_at_utc[{idx}]")
                for idx, item in enumerate(raw_utcs)
                if str(item).strip()
            )
            raw_meta = _as_text(spec.attrs.get("capture_metadata_json", "{}")) or "{}"
            capture_meta = json.loads(raw_meta)
            if not isinstance(capture_meta, dict):
                raise ExecutionError("Stored spectrogram capture_metadata_json must be a JSON object.")

            capture = SpectrogramCapture(
                frequencies_hz=freqs,
                timestamps_s=timestamps,
                powers_dbm=powers,
                acquired_at_utc=utcs,
                source_label=_as_text(spec.attrs.get("source_label", "TRAC1")),
                metadata={str(k): str(v) for k, v in capture_meta.items()},
            )

            station_group = h5["station"]
            station = StationParameterSnapshot.from_json(station_group["snapshot_json"].asstr()[()])
            settings_source = (
                station_group["settings_yaml"].asstr()[()] if "settings_yaml" in station_group else ""
            )

            current_trace = _read_trace_group(h5["current_trace"]) if "current_trace" in h5 else None
            reference = _read_reference_group(h5["reference"]) if "reference" in h5 else None
            saved_display = (
                read_saved_spectrum_view(h5["saved_display"], 0) if "saved_display" in h5 else None
            )

            return LoadedQuickSave(
                path=target,
                schema=schema,
                schema_version=schema_version,
                created_at_utc=created_at,
                status=status,
                source_window=source_window,
                spectrogram_source=spectrogram_source,
                reference_mode=reference_mode,
                swap_axes=swap_axes,
                window_seconds=window_seconds,
                capture=capture,
                station=station,
                current_trace=current_trace,
                reference=reference,
                saved_display=saved_display,
                settings_source=settings_source,
            )
    except ExecutionError:
        raise
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ExecutionError(f"Cannot load spectrogram QuickSave {target}: {exc}") from exc


@dataclass(frozen=True, slots=True)
class ContinuousParameterSeries:
    """One frame-aligned numeric device parameter timeline from a continuous log."""

    key: str
    device: str
    label: str
    dimension: str | None
    unit: str
    source: str
    values_si: np.ndarray

    def __post_init__(self) -> None:
        arr = np.array(self.values_si, dtype=np.float64, copy=True)
        if arr.ndim != 1:
            raise ValueError(f"ContinuousParameterSeries({self.key}) values_si must be 1D.")
        if np.any(np.isinf(arr)):
            raise ValueError(f"ContinuousParameterSeries({self.key}) contains infinity.")
        arr.setflags(write=False)
        object.__setattr__(self, "values_si", arr)


@dataclass(frozen=True, slots=True)
class ContinuousLogCloseResult:
    """Summary returned when :class:`ContinuousSpectrogramLogger` is closed."""

    hdf5_path: Path
    metadata_json_path: Path
    status: str
    committed_frame_count: int
    point_count: int
    created_at_utc: datetime
    closed_at_utc: datetime
    reason: str = ""


@dataclass(frozen=True, slots=True)
class LoadedContinuousSpectrogramLog:
    """Decoded continuous synchronized spectrogram + multi-device parameter log."""

    path: Path
    schema: str
    schema_version: int
    created_at_utc: datetime
    closed_at_utc: datetime | None
    status: str
    running: bool
    cleanly_closed: bool
    committed_frame_count: int
    simulation: bool
    source_label: str
    acquisition_mode: str
    reference_mode: str
    capture: SpectrogramCapture | None
    initial_snapshot: StationParameterSnapshot
    final_snapshot: StationParameterSnapshot | None
    frame_snapshots: tuple[StationParameterSnapshot, ...]
    parameter_series: dict[str, ContinuousParameterSeries]
    reference: ReferenceSpectrum | TransientReferenceSpectrum | None
    events: tuple[dict[str, object], ...]
    settings_source: str


class ContinuousSpectrogramLogger:
    """Crash-tolerant incremental HDF5 logger for synchronized spectrogram + station timelines."""

    def __init__(
        self,
        path: str | Path,
        *,
        initial_snapshot: StationParameterSnapshot,
        source_label: str = "TRAC1_CONT",
        acquisition_mode: str = "continuous",
        settings_source: str = "",
        reference: ReferenceSpectrum | TransientReferenceSpectrum | None = None,
        reference_mode: str = "none",
        flush_every_frames: int | None = None,
        flush_interval_s: float = 0.25,
    ) -> None:
        if not isinstance(initial_snapshot, StationParameterSnapshot):
            raise ExecutionError("ContinuousSpectrogramLogger requires an initial StationParameterSnapshot.")
        if not isinstance(source_label, str) or not source_label.strip():
            raise ExecutionError("ContinuousSpectrogramLogger requires a non-empty source_label.")
        if not isinstance(acquisition_mode, str) or not acquisition_mode.strip():
            raise ExecutionError("ContinuousSpectrogramLogger requires a non-empty acquisition_mode.")
        if reference_mode not in ALLOWED_REFERENCE_MODES:
            raise ExecutionError(
                f"Unsupported reference_mode {reference_mode!r}; expected one of {ALLOWED_REFERENCE_MODES}."
            )
        if flush_every_frames is not None and (
            isinstance(flush_every_frames, bool)
            or type(flush_every_frames) is not int
            or flush_every_frames < 1
        ):
            raise ExecutionError("flush_every_frames must be a positive integer or None.")
        if (
            isinstance(flush_interval_s, bool)
            or not math.isfinite(float(flush_interval_s))
            or float(flush_interval_s) < 0.0
        ):
            raise ExecutionError("flush_interval_s must be finite and non-negative.")
        if reference is not None:
            _validate_reference(reference)

        try:
            import h5py
        except ImportError as exc:
            raise ExecutionError("Continuous spectrogram logging requires h5py.") from exc

        self._h5py = h5py
        self.path = _ensure_hdf5_path(Path(path).expanduser())
        self.metadata_json_path = _metadata_json_path_for(self.path)
        native_path(self.path.parent, reserved=40).mkdir(parents=True, exist_ok=True)
        self._created_at_utc = datetime.now(UTC)
        self._initial_snapshot = initial_snapshot
        self._last_snapshot: StationParameterSnapshot | None = None
        self._last_flat_parameters: dict[str, object] | None = None
        self._simulation = bool(initial_snapshot.simulation)
        self._source_label = source_label
        self._acquisition_mode = acquisition_mode
        self._reference_mode = reference_mode
        self._settings_source = str(settings_source)
        self._flush_every_frames = flush_every_frames
        self._flush_interval_s = float(flush_interval_s)
        self._last_flush_monotonic = time.monotonic()
        self._committed_frame_count = 0
        self._point_count = 0
        self._frequency_grid: np.ndarray | None = None
        self._last_elapsed_s: float | None = None
        self._first_elapsed_s: float | None = None
        self._closed = False
        self._close_result: ContinuousLogCloseResult | None = None
        self._parameter_datasets: dict[str, Any] = {}
        self._parameter_names_used: set[str] = set()
        self._reference_summary: dict[str, object] | None = None

        native_target = native_path(self.path)
        try:
            self._file = h5py.File(native_target, "x", libver="latest")
        except (FileExistsError, OSError) as exc:
            raise ExecutionError(
                f"{'Continuous log file already exists' if native_target.exists() else 'Cannot create continuous log file'}: "
                f"{self.path}. Filesystem error: {exc}"
            ) from exc

        try:
            str_dtype = h5py.string_dtype("utf-8")
            self._str_dtype = str_dtype

            self._file.attrs["schema"] = CONTINUOUS_LOG_SCHEMA
            self._file.attrs["schema_version"] = SPECTROGRAM_SESSION_SCHEMA_VERSION
            self._file.attrs["created_at_utc"] = self._created_at_utc.isoformat()
            self._file.attrs["closed_at_utc"] = ""
            self._file.attrs["status"] = "running"
            self._file.attrs["running"] = True
            self._file.attrs["committed_frame_count"] = 0
            self._file.attrs["simulation"] = self._simulation
            self._file.attrs["source_label"] = self._source_label
            self._file.attrs["acquisition_mode"] = self._acquisition_mode
            self._file.attrs["reference_mode"] = self._reference_mode
            self._file.attrs["application_version"] = _application_version()

            self._spec_group = self._file.create_group("spectrogram")
            self._frame_index_ds = self._spec_group.create_dataset(
                "frame_index", shape=(0,), maxshape=(None,), dtype="i8", chunks=(64,)
            )
            self._timestamps_ds = self._spec_group.create_dataset(
                "timestamps_s", shape=(0,), maxshape=(None,), dtype="f8", chunks=(64,)
            )
            self._timestamps_ds.attrs["unit"] = "s"
            self._timestamps_ds.attrs["dimension"] = "time"
            self._acquired_utc_ds = self._spec_group.create_dataset(
                "acquired_at_utc", shape=(0,), maxshape=(None,), dtype=str_dtype, chunks=(64,)
            )
            self._acquired_utc_ds.attrs["timezone"] = "UTC"
            self._acquired_utc_ds.attrs["format"] = "ISO-8601"
            self._powers_ds: Any | None = None

            self._timeline_group = self._file.create_group("timeline")
            self._snapshot_utc_ds = self._timeline_group.create_dataset(
                "snapshot_utc", shape=(0,), maxshape=(None,), dtype=str_dtype, chunks=(64,)
            )
            self._snapshot_utc_ds.attrs["timezone"] = "UTC"
            self._snapshot_utc_ds.attrs["format"] = "ISO-8601"
            self._snapshot_json_ds = self._timeline_group.create_dataset(
                "station_snapshot_json", shape=(0,), maxshape=(None,), dtype=str_dtype, chunks=(64,)
            )
            self._params_group = self._timeline_group.create_group("parameters")

            self._station_group = self._file.create_group("station")
            self._station_group.create_dataset(
                "initial_snapshot_json", data=initial_snapshot.to_json(), dtype=str_dtype
            )
            self._final_snapshot_ds = self._station_group.create_dataset(
                "final_snapshot_json", data="", dtype=str_dtype
            )
            self._station_group.create_dataset(
                "sample_target_json",
                data=json.dumps(
                    dict(initial_snapshot.sample_target),
                    ensure_ascii=False,
                    allow_nan=False,
                    sort_keys=True,
                ),
                dtype=str_dtype,
            )
            self._station_group.create_dataset(
                "operator_context_json",
                data=json.dumps(
                    dict(initial_snapshot.operator_context),
                    ensure_ascii=False,
                    allow_nan=False,
                    sort_keys=True,
                ),
                dtype=str_dtype,
            )
            self._station_group.create_dataset("settings_yaml", data=self._settings_source, dtype=str_dtype)

            self._events_group = self._file.create_group("events")
            self._events_ds = self._events_group.create_dataset(
                "events_json", shape=(0,), maxshape=(None,), dtype=str_dtype, chunks=(32,)
            )
            self._events_group.attrs["committed_count"] = 0

            if reference is not None:
                self._reference_summary = _write_reference_group(
                    self._file.create_group("reference"),
                    reference,
                    reference_mode=self._reference_mode,
                    simulation=self._simulation,
                )

            # Pre-register initial numeric parameters at length 0 so metadata exists immediately.
            for item in initial_snapshot.all_numeric_values():
                self._ensure_parameter_dataset(item, existing_frame_count=0)

            self._append_event_internal(
                "recording_started",
                {
                    "source_label": self._source_label,
                    "acquisition_mode": self._acquisition_mode,
                    "simulation": self._simulation,
                    "device_count": len(initial_snapshot.devices),
                },
                severity="info",
                flush_now=True,
            )
            self._last_flush_monotonic = time.monotonic()
        except Exception as init_error:
            with contextlib.suppress(*_CLEANUP_ERRORS):
                self._file.attrs["status"] = "faulted"
                self._file.attrs["running"] = False
                self._file.flush()
            try:
                self._file.close()
            except _CLEANUP_ERRORS as close_error:
                init_error.add_note(f"Closing failed continuous log handle also failed: {close_error}")
            self._closed = True
            raise

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: BaseException | None, _tb: object) -> None:
        if self._closed:
            return
        if exc is not None:
            self.close("faulted", reason=str(exc))
        else:
            self.close("completed")

    def __del__(self) -> None:
        if getattr(self, "_closed", True):
            return
        try:
            self.close("aborted", reason="logger_garbage_collected")
        except _CLEANUP_ERRORS:
            file_handle = getattr(self, "_file", None)
            with contextlib.suppress(*_CLEANUP_ERRORS):
                if file_handle is not None and bool(file_handle.id.valid):
                    file_handle.close()

    @property
    def committed_frame_count(self) -> int:
        return self._committed_frame_count

    @property
    def point_count(self) -> int:
        return self._point_count

    @property
    def is_closed(self) -> bool:
        return self._closed

    def _ensure_parameter_dataset(
        self,
        item: ManualMetadataValue,
        *,
        existing_frame_count: int,
    ) -> Any:
        dset = self._parameter_datasets.get(item.key)
        if dset is not None:
            return dset
        child_name = _h5_safe_child_name(item.key, self._parameter_names_used)
        self._parameter_names_used.add(child_name)
        dset = self._params_group.create_dataset(
            child_name,
            shape=(existing_frame_count,),
            maxshape=(None,),
            dtype="f8",
            chunks=(64,),
        )
        if existing_frame_count > 0:
            dset[:] = np.nan
        dset.attrs["key"] = item.key
        dset.attrs["device"] = item.device
        dset.attrs["label"] = item.label
        dset.attrs["dimension"] = item.dimension or ""
        dset.attrs["unit"] = item.unit
        dset.attrs["source"] = item.source
        self._parameter_datasets[item.key] = dset
        return dset

    def _append_event_internal(
        self,
        name: str,
        payload: Mapping[str, object] | None,
        *,
        severity: str = "info",
        flush_now: bool = True,
    ) -> None:
        event_record = {
            "timestamp_utc": datetime.now(UTC).isoformat(),
            "severity": str(severity or "info"),
            "name": str(name),
            "payload": dict(payload or {}),
        }
        encoded = json.dumps(event_record, ensure_ascii=False, allow_nan=False, sort_keys=True)
        idx = int(self._events_group.attrs.get("committed_count", 0))
        self._events_ds.resize((idx + 1,))
        self._events_ds[idx] = encoded
        self._events_group.attrs["committed_count"] = idx + 1
        if flush_now:
            self._file.flush()

    def append_event(
        self,
        name: str,
        payload: Mapping[str, object] | None = None,
        *,
        severity: str = "info",
    ) -> None:
        """Append an audit/operator event and flush immediately."""
        if self._closed:
            raise ExecutionError("Cannot append an event to a closed continuous spectrogram log.")
        if not isinstance(name, str) or not name.strip():
            raise ExecutionError("Event name must be a non-empty string.")
        self._append_event_internal(name, payload, severity=severity, flush_now=True)

    def append_frame(
        self,
        trace: SpectrumTrace,
        *,
        elapsed_s: float,
        station_snapshot: StationParameterSnapshot,
    ) -> int:
        """Validate and append one synchronized spectrogram frame + station snapshot."""
        if self._closed:
            raise ExecutionError("Cannot append a frame to a closed continuous spectrogram log.")

        # 1. Validate ALL inputs before mutating any HDF5 state.
        freqs, powers, acquired_utc = _validate_trace(trace, label="Continuous frame trace")
        if isinstance(elapsed_s, bool):
            raise ExecutionError("Continuous frame elapsed_s cannot be a boolean.")
        try:
            elapsed_val = float(elapsed_s)
        except (TypeError, ValueError) as exc:
            raise ExecutionError(f"Continuous frame elapsed_s must be numeric, got {elapsed_s!r}.") from exc
        if not math.isfinite(elapsed_val) or elapsed_val < 0.0:
            raise ExecutionError(f"Continuous frame elapsed_s must be finite and >= 0, got {elapsed_val!r}.")
        if self._last_elapsed_s is not None and elapsed_val < self._last_elapsed_s:
            raise ExecutionError(
                f"Continuous frame elapsed_s ({elapsed_val}) decreased below previous ({self._last_elapsed_s})."
            )

        if not isinstance(station_snapshot, StationParameterSnapshot):
            raise ExecutionError("Continuous frame requires a StationParameterSnapshot.")
        if station_snapshot.simulation is not self._simulation:
            raise ExecutionError(
                "Continuous frame simulation provenance disagrees with session simulation mode."
            )

        if self._frequency_grid is not None and not frequency_grids_match(self._frequency_grid, freqs):
            raise ExecutionError(
                "Continuous frame frequency grid changed mid-recording; start a new session for a new grid."
            )

        snapshot_json = station_snapshot.to_json()
        flat_params = station_snapshot.flat_parameters()
        incoming_numeric = {item.key: item for item in station_snapshot.all_numeric_values()}

        # 2. Mutate datasets at index `idx` before advancing committed_frame_count.
        idx = self._committed_frame_count
        if idx == 0:
            comp = _dataset_compression(freqs.size)
            ds_freq = self._spec_group.create_dataset("frequencies_hz", data=freqs, dtype="f8", **comp)
            ds_freq.attrs["unit"] = "Hz"
            ds_freq.attrs["dimension"] = "frequency"
            self._powers_ds = self._spec_group.create_dataset(
                "powers_dbm",
                shape=(0, freqs.size),
                maxshape=(None, freqs.size),
                dtype="f8",
                chunks=(1, freqs.size),
                **comp,
            )
            self._powers_ds.attrs["unit"] = "dBm"
            self._powers_ds.attrs["dimension"] = "log_power"
            self._powers_ds.attrs["axes"] = "frame,frequency"
            self._frequency_grid = freqs
            self._point_count = int(freqs.size)
            self._first_elapsed_s = elapsed_val

        assert self._powers_ds is not None
        new_len = idx + 1
        self._frame_index_ds.resize((new_len,))
        self._frame_index_ds[idx] = idx
        self._timestamps_ds.resize((new_len,))
        self._timestamps_ds[idx] = elapsed_val
        self._acquired_utc_ds.resize((new_len,))
        self._acquired_utc_ds[idx] = acquired_utc.isoformat()
        self._powers_ds.resize((new_len, self._point_count))
        self._powers_ds[idx, :] = powers

        self._snapshot_utc_ds.resize((new_len,))
        self._snapshot_utc_ds[idx] = station_snapshot.captured_at_utc.isoformat()
        self._snapshot_json_ds.resize((new_len,))
        self._snapshot_json_ds[idx] = snapshot_json

        # Ensure any newly appearing mid-run parameters exist (backfilled with NaN for 0..idx-1).
        for item in incoming_numeric.values():
            if item.key not in self._parameter_datasets:
                self._ensure_parameter_dataset(item, existing_frame_count=idx)

        # Append one aligned entry to every tracked parameter series.
        for key, dset in self._parameter_datasets.items():
            dset.resize((new_len,))
            if key in incoming_numeric:
                dset[idx] = float(incoming_numeric[key].value_si)
            else:
                dset[idx] = np.nan

        # 3. Advance the durable commit boundary LAST.
        self._file.attrs["committed_frame_count"] = new_len
        self._committed_frame_count = new_len
        self._last_elapsed_s = elapsed_val
        self._last_snapshot = station_snapshot

        params_changed = (
            self._last_flat_parameters is not None and flat_params != self._last_flat_parameters
        )
        self._last_flat_parameters = flat_params

        now_mono = time.monotonic()
        should_flush = (
            idx == 0
            or params_changed
            or (self._flush_every_frames is not None and new_len % self._flush_every_frames == 0)
            or (now_mono - self._last_flush_monotonic) >= self._flush_interval_s
        )
        if should_flush:
            self._file.flush()
            self._last_flush_monotonic = now_mono

        return idx

    def flush(self) -> None:
        """Flush buffered HDF5 writes to disk immediately."""
        if self._closed:
            return
        self._file.flush()
        self._last_flush_monotonic = time.monotonic()

    def close(
        self,
        status: Literal["completed", "aborted", "faulted"] = "completed",
        *,
        final_snapshot: StationParameterSnapshot | None = None,
        reason: str = "",
    ) -> ContinuousLogCloseResult:
        """Record terminal status, flush/close HDF5, and atomically write companion metadata JSON."""
        if status not in ALLOWED_CLOSE_STATUSES:
            raise ExecutionError(
                f"Invalid close status {status!r}; expected one of {ALLOWED_CLOSE_STATUSES}."
            )
        if self._closed:
            assert self._close_result is not None
            return self._close_result
        if final_snapshot is not None:
            if not isinstance(final_snapshot, StationParameterSnapshot):
                raise ExecutionError("final_snapshot must be a StationParameterSnapshot or None.")
            if final_snapshot.simulation is not self._simulation:
                raise ExecutionError(
                    "final_snapshot simulation provenance disagrees with session simulation mode."
                )

        effective_final = final_snapshot or self._last_snapshot or self._initial_snapshot
        closed_at_utc = datetime.now(UTC)
        clean_reason = str(reason or "")

        try:
            self._final_snapshot_ds[()] = effective_final.to_json()
            self._append_event_internal(
                "recording_closed",
                {
                    "status": status,
                    "reason": clean_reason,
                    "committed_frame_count": self._committed_frame_count,
                },
                severity="error" if status == "faulted" else "info",
                flush_now=False,
            )
            events_count = int(self._events_group.attrs.get("committed_count", 0))
            self._file.attrs["status"] = status
            self._file.attrs["running"] = False
            self._file.attrs["closed_at_utc"] = closed_at_utc.isoformat()
            self._file.attrs["close_reason"] = clean_reason
            self._file.flush()
        finally:
            self._file.close()
            self._closed = True

        _fsync_file(self.path)

        duration_s = (
            float(self._last_elapsed_s - self._first_elapsed_s)
            if self._first_elapsed_s is not None and self._last_elapsed_s is not None
            else 0.0
        )
        metadata_payload: dict[str, object] = {
            "schema": CONTINUOUS_LOG_SCHEMA,
            "schema_version": SPECTROGRAM_SESSION_SCHEMA_VERSION,
            "created_at_utc": self._created_at_utc.isoformat(),
            "closed_at_utc": closed_at_utc.isoformat(),
            "status": status,
            "cleanly_closed": True,
            "close_reason": clean_reason,
            "application_version": _application_version(),
            "hdf5_file": self.path.name,
            "simulation": self._simulation,
            "source_label": self._source_label,
            "acquisition_mode": self._acquisition_mode,
            "reference_mode": self._reference_mode,
            "committed_frame_count": int(self._committed_frame_count),
            "point_count": int(self._point_count),
            "start_hz": float(self._frequency_grid[0]) if self._frequency_grid is not None else None,
            "stop_hz": float(self._frequency_grid[-1]) if self._frequency_grid is not None else None,
            "duration_s": duration_s,
            "units": {"frequency": "Hz", "time": "s", "power": "dBm"},
            "parameter_keys": sorted(self._parameter_datasets.keys()),
            "events_count": events_count,
            "reference": self._reference_summary,
            "initial_snapshot": self._initial_snapshot.to_dict(),
            "final_snapshot": effective_final.to_dict(),
        }
        _atomic_write_json(self.metadata_json_path, metadata_payload, exclusive=False)

        self._close_result = ContinuousLogCloseResult(
            hdf5_path=self.path,
            metadata_json_path=self.metadata_json_path,
            status=status,
            committed_frame_count=int(self._committed_frame_count),
            point_count=int(self._point_count),
            created_at_utc=self._created_at_utc,
            closed_at_utc=closed_at_utc,
            reason=clean_reason,
        )
        return self._close_result


def load_continuous_spectrogram_log(path: str | Path) -> LoadedContinuousSpectrogramLog:
    """Load a continuous spectrogram log, slicing strictly to ``committed_frame_count``.

    Interrupted or unclosed recordings (``status="running"``, ``running=True``)
    remain readable up to the last committed frame with ``cleanly_closed=False``.
    """
    try:
        import h5py
    except ImportError as exc:
        raise ExecutionError("Loading continuous spectrogram logs requires h5py.") from exc

    target = Path(path).expanduser()
    try:
        with h5py.File(native_path(target), "r") as h5:
            schema = _as_text(h5.attrs.get("schema"))
            if schema != CONTINUOUS_LOG_SCHEMA:
                raise ExecutionError(
                    f"File {target.name} has schema {schema!r}; expected {CONTINUOUS_LOG_SCHEMA!r}."
                )
            schema_version = int(h5.attrs.get("schema_version", 0))
            if schema_version != SPECTROGRAM_SESSION_SCHEMA_VERSION:
                raise ExecutionError(
                    f"Unsupported continuous log schema_version {schema_version!r} in {target.name}."
                )

            created_at = _parse_utc(h5.attrs.get("created_at_utc"), field_name="continuous.created_at_utc")
            raw_closed = _as_text(h5.attrs.get("closed_at_utc", "")).strip()
            closed_at = (
                _parse_utc(raw_closed, field_name="continuous.closed_at_utc") if raw_closed else None
            )
            status = _as_text(h5.attrs.get("status", "running"))
            running = bool(h5.attrs.get("running", True))
            cleanly_closed = (not running) and (status in ALLOWED_CLOSE_STATUSES) and (closed_at is not None)
            committed_count = int(h5.attrs.get("committed_frame_count", 0))
            if committed_count < 0:
                raise ExecutionError("Continuous log committed_frame_count cannot be negative.")

            simulation = bool(h5.attrs.get("simulation", False))
            source_label = _as_text(h5.attrs.get("source_label", "TRAC1_CONT"))
            acquisition_mode = _as_text(h5.attrs.get("acquisition_mode", "continuous"))
            reference_mode = _as_text(h5.attrs.get("reference_mode", "none"))

            for required in ("spectrogram", "timeline", "station", "events"):
                if required not in h5:
                    raise ExecutionError(f"Continuous log {target.name} is missing /{required}.")

            spec = h5["spectrogram"]
            timeline = h5["timeline"]
            station_group = h5["station"]
            events_group = h5["events"]

            initial_snapshot = StationParameterSnapshot.from_json(
                station_group["initial_snapshot_json"].asstr()[()]
            )
            raw_final = (
                station_group["final_snapshot_json"].asstr()[()]
                if "final_snapshot_json" in station_group
                else ""
            )
            final_snapshot = (
                StationParameterSnapshot.from_json(raw_final) if raw_final.strip() else None
            )
            settings_source = (
                station_group["settings_yaml"].asstr()[()] if "settings_yaml" in station_group else ""
            )

            # Verify committed boundary against every frame-indexed dataset before slicing.
            for dset_name, dset in (
                ("/spectrogram/frame_index", spec["frame_index"]),
                ("/spectrogram/timestamps_s", spec["timestamps_s"]),
                ("/spectrogram/acquired_at_utc", spec["acquired_at_utc"]),
                ("/timeline/snapshot_utc", timeline["snapshot_utc"]),
                ("/timeline/station_snapshot_json", timeline["station_snapshot_json"]),
            ):
                if dset.shape[0] < committed_count:
                    raise ExecutionError(
                        f"Continuous log dataset {dset_name} has {dset.shape[0]} rows, "
                        f"fewer than committed_frame_count={committed_count}."
                    )

            frame_indices = np.array(spec["frame_index"][:committed_count], dtype=np.int64)
            expected_indices = np.arange(committed_count, dtype=np.int64)
            if not np.array_equal(frame_indices, expected_indices):
                raise ExecutionError("Continuous log frame_index sequence is not contiguous.")

            capture: SpectrogramCapture | None = None
            if committed_count > 0:
                if "frequencies_hz" not in spec or "powers_dbm" not in spec:
                    raise ExecutionError("Continuous log is missing frequencies_hz or powers_dbm.")
                powers_ds = spec["powers_dbm"]
                if powers_ds.shape[0] < committed_count:
                    raise ExecutionError(
                        f"Continuous log /spectrogram/powers_dbm has {powers_ds.shape[0]} rows, "
                        f"fewer than committed_frame_count={committed_count}."
                    )
                freqs = np.array(spec["frequencies_hz"][:], dtype=np.float64)
                timestamps = np.array(spec["timestamps_s"][:committed_count], dtype=np.float64)
                powers = np.array(powers_ds[:committed_count, :], dtype=np.float64)
                raw_utcs = spec["acquired_at_utc"].asstr()[:committed_count]
                utcs = tuple(
                    _parse_utc(item, field_name=f"spectrogram.acquired_at_utc[{idx}]")
                    for idx, item in enumerate(raw_utcs)
                )
                capture = SpectrogramCapture(
                    frequencies_hz=freqs,
                    timestamps_s=timestamps,
                    powers_dbm=powers,
                    acquired_at_utc=utcs,
                    source_label=source_label,
                    metadata={
                        "schema": schema,
                        "acquisition_mode": acquisition_mode,
                        "status": status,
                        "cleanly_closed": str(cleanly_closed),
                    },
                )

            raw_snaps = timeline["station_snapshot_json"].asstr()[:committed_count]
            frame_snapshots = tuple(StationParameterSnapshot.from_json(item) for item in raw_snaps)

            parameter_series: dict[str, ContinuousParameterSeries] = {}
            params_group = timeline.get("parameters")
            if params_group is not None:
                for child_name in sorted(params_group.keys()):
                    dset = params_group[child_name]
                    if dset.shape[0] < committed_count:
                        raise ExecutionError(
                            f"Continuous log parameter dataset {child_name!r} has {dset.shape[0]} rows, "
                            f"fewer than committed_frame_count={committed_count}."
                        )
                    key = _as_text(dset.attrs.get("key", child_name))
                    dim_text = _as_text(dset.attrs.get("dimension", "")).strip()
                    series = ContinuousParameterSeries(
                        key=key,
                        device=_as_text(dset.attrs.get("device", "")),
                        label=_as_text(dset.attrs.get("label", key)),
                        dimension=dim_text or None,
                        unit=_as_text(dset.attrs.get("unit", "")),
                        source=_as_text(dset.attrs.get("source", "last confirmed value")),
                        values_si=np.array(dset[:committed_count], dtype=np.float64),
                    )
                    parameter_series[key] = series

            reference = _read_reference_group(h5["reference"]) if "reference" in h5 else None

            events_committed = int(events_group.attrs.get("committed_count", 0))
            events_ds = events_group["events_json"]
            if events_committed < 0 or events_ds.shape[0] < events_committed:
                raise ExecutionError("Continuous log events committed_count is inconsistent.")
            events = tuple(json.loads(item) for item in events_ds.asstr()[:events_committed])

            return LoadedContinuousSpectrogramLog(
                path=target,
                schema=schema,
                schema_version=schema_version,
                created_at_utc=created_at,
                closed_at_utc=closed_at,
                status=status,
                running=running,
                cleanly_closed=cleanly_closed,
                committed_frame_count=committed_count,
                simulation=simulation,
                source_label=source_label,
                acquisition_mode=acquisition_mode,
                reference_mode=reference_mode,
                capture=capture,
                initial_snapshot=initial_snapshot,
                final_snapshot=final_snapshot,
                frame_snapshots=frame_snapshots,
                parameter_series=parameter_series,
                reference=reference,
                events=events,
                settings_source=settings_source,
            )
    except ExecutionError:
        raise
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ExecutionError(f"Cannot load continuous spectrogram log {target}: {exc}") from exc


@dataclass(frozen=True, slots=True)
class SpectrogramSessionSummary:
    """Fast metadata-only summary for QuickSave and continuous spectrogram HDF5 files."""

    path: Path
    schema: str
    schema_version: int
    kind: Literal["quicksave", "continuous"]
    created_at_utc: str | None
    status: str
    frame_count: int
    point_count: int
    duration_s: float | None
    window_seconds: float | None
    device_count: int
    parameter_count: int
    operator: str | None
    application_version: str | None
    simulation: bool
    cleanly_closed: bool
    sample_id: str | None = None
    sample_name: str | None = None
    sample_row: str | None = None
    sample_col: str | None = None
    sample_coordinate_label: str | None = None
    sample_row_label: str | None = None
    sample_col_label: str | None = None
    sample_description: str | None = None
    sample_tags: tuple[str, ...] = ()
    sample_cell_notes: str | None = None


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = _as_text(value).strip()
    return text or None


def _optional_int(value: object) -> int | None:
    if value is None or isinstance(value, (bool, np.bool_)):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _optional_finite_float(value: object) -> float | None:
    if value is None or isinstance(value, (bool, np.bool_)):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) else None


def _read_scalar_json_dict(group: Any, name: str) -> dict[str, Any]:
    if group is None or name not in group:
        return {}
    try:
        raw = group[name][()]
        text = _as_text(raw).strip()
        if not text:
            return {}
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return {}


def _extract_operator_from_station(h5: Any, station_group: Any) -> str | None:
    ctx = _read_scalar_json_dict(station_group, "operator_context_json")
    for key in ("username", "operator", "name"):
        value = _optional_text(ctx.get(key))
        if value:
            return value
    return _optional_text(h5.attrs.get("operator"))


def _extract_sample_fields_from_station(station_group: Any) -> dict[str, Any]:
    ctx = _read_scalar_json_dict(station_group, "sample_target_json")
    raw_tags = ctx.get("tags")
    if isinstance(raw_tags, (list, tuple)):
        tags = tuple(str(item).strip() for item in raw_tags if str(item).strip())
    else:
        tags = ()
    return {
        "sample_id": _optional_text(ctx.get("sample_id")),
        "sample_name": _optional_text(ctx.get("sample_name")),
        "sample_row": _optional_text(ctx.get("row")),
        "sample_col": _optional_text(ctx.get("col")),
        "sample_coordinate_label": _optional_text(
            ctx.get("coordinate_label") or ctx.get("device_label")
        ),
        "sample_row_label": _optional_text(ctx.get("row_label")),
        "sample_col_label": _optional_text(ctx.get("col_label")),
        "sample_description": _optional_text(ctx.get("description")),
        "sample_tags": tags,
        "sample_cell_notes": _optional_text(ctx.get("notes") or ctx.get("cell_notes")),
    }


def _duration_from_timestamps_dataset(spec_group: Any, frame_count: int) -> float | None:
    if frame_count <= 0:
        return 0.0
    if "timestamps_s" not in spec_group:
        return None
    ts_ds = spec_group["timestamps_s"]
    if not hasattr(ts_ds, "ndim") or ts_ds.ndim != 1 or ts_ds.shape[0] < frame_count:
        return None
    t0 = _optional_finite_float(ts_ds[0])
    if t0 is None:
        return None
    if frame_count == 1:
        return 0.0
    t1 = _optional_finite_float(ts_ds[frame_count - 1])
    if t1 is None or t1 < t0:
        return None
    return t1 - t0


def inspect_spectrogram_session_summary(
    path: str | Path,
) -> SpectrogramSessionSummary | None:
    """Return a fast metadata-only summary for QuickSave or continuous spectrogram files.

    Returns ``None`` immediately when the file is not a valid QuickSave or
    continuous spectrogram HDF5 artefact. Never reads ``/spectrogram/powers_dbm``
    dataset values (only shape metadata).
    """
    try:
        import h5py
    except ImportError:
        return None

    target = Path(path).expanduser()
    try:
        with h5py.File(native_path(target), "r") as h5:
            schema = _as_text(h5.attrs.get("schema")).strip()
            if schema not in {QUICKSAVE_SCHEMA, CONTINUOUS_LOG_SCHEMA}:
                return None

            schema_version = _optional_int(h5.attrs.get("schema_version"))
            if schema_version != SPECTROGRAM_SESSION_SCHEMA_VERSION:
                return None

            station_group = h5.get("station")
            spec_group = h5.get("spectrogram")
            if not isinstance(station_group, h5py.Group) or not isinstance(spec_group, h5py.Group):
                return None

            created_at_utc = _optional_text(h5.attrs.get("created_at_utc"))
            application_version = _optional_text(h5.attrs.get("application_version"))
            simulation = bool(h5.attrs.get("simulation", False))
            operator = _extract_operator_from_station(h5, station_group)
            sample_fields = _extract_sample_fields_from_station(station_group)

            if schema == QUICKSAVE_SCHEMA:
                powers_ds = spec_group.get("powers_dbm")
                if not isinstance(powers_ds, h5py.Dataset) or powers_ds.ndim != 2:
                    return None
                shape_frames = int(powers_ds.shape[0])
                shape_points = int(powers_ds.shape[1])

                attr_frames = _optional_int(h5.attrs.get("frame_count"))
                if attr_frames is None:
                    attr_frames = _optional_int(spec_group.attrs.get("frame_count"))
                frame_count = shape_frames if attr_frames is None else attr_frames
                if frame_count < 0 or frame_count != shape_frames:
                    return None

                attr_points = _optional_int(h5.attrs.get("point_count"))
                if attr_points is None:
                    attr_points = _optional_int(spec_group.attrs.get("point_count"))
                point_count = shape_points if attr_points is None else attr_points
                if point_count < 0 or point_count != shape_points:
                    return None

                duration_s = _optional_finite_float(spec_group.attrs.get("duration_s"))
                if duration_s is None:
                    duration_s = _duration_from_timestamps_dataset(spec_group, frame_count)

                window_seconds = _optional_finite_float(h5.attrs.get("window_seconds"))
                if window_seconds is None:
                    window_seconds = _optional_finite_float(spec_group.attrs.get("window_seconds"))

                device_count = _optional_int(h5.attrs.get("device_count"))
                if device_count is None:
                    devices_group = station_group.get("devices")
                    device_count = len(devices_group) if isinstance(devices_group, h5py.Group) else 0

                parameter_count = _optional_int(h5.attrs.get("parameter_count"))
                if parameter_count is None:
                    parameter_count = 0

                running = bool(h5.attrs.get("running", False))
                raw_status = (_optional_text(h5.attrs.get("status")) or "completed").casefold()
                if running or raw_status not in ALLOWED_CLOSE_STATUSES:
                    status = "incomplete"
                    cleanly_closed = False
                else:
                    status = raw_status
                    cleanly_closed = True

                return SpectrogramSessionSummary(
                    path=target,
                    schema=schema,
                    schema_version=schema_version,
                    kind="quicksave",
                    created_at_utc=created_at_utc,
                    status=status,
                    frame_count=frame_count,
                    point_count=point_count,
                    duration_s=duration_s,
                    window_seconds=window_seconds,
                    device_count=max(0, device_count),
                    parameter_count=max(0, parameter_count),
                    operator=operator,
                    application_version=application_version,
                    simulation=simulation,
                    cleanly_closed=cleanly_closed,
                    **sample_fields,
                )

            timeline_group = h5.get("timeline")
            events_group = h5.get("events")
            if not isinstance(timeline_group, h5py.Group) or not isinstance(events_group, h5py.Group):
                return None

            committed_count = _optional_int(h5.attrs.get("committed_frame_count"))
            if committed_count is None or committed_count < 0:
                return None

            point_count = 0
            if committed_count > 0:
                powers_ds = spec_group.get("powers_dbm")
                if (
                    not isinstance(powers_ds, h5py.Dataset)
                    or powers_ds.ndim != 2
                    or powers_ds.shape[0] < committed_count
                ):
                    return None
                point_count = int(powers_ds.shape[1])
            else:
                freq_ds = spec_group.get("frequencies_hz")
                if isinstance(freq_ds, h5py.Dataset) and freq_ds.ndim == 1:
                    point_count = int(freq_ds.shape[0])

            duration_s = _optional_finite_float(spec_group.attrs.get("duration_s"))
            if duration_s is None:
                duration_s = _duration_from_timestamps_dataset(spec_group, committed_count)
            window_seconds = _optional_finite_float(h5.attrs.get("window_seconds"))

            device_count = _optional_int(h5.attrs.get("device_count"))
            if device_count is None:
                init_snap = _read_scalar_json_dict(station_group, "initial_snapshot_json")
                raw_devices = init_snap.get("devices")
                device_count = len(raw_devices) if isinstance(raw_devices, (list, dict)) else 0

            parameter_count = _optional_int(h5.attrs.get("parameter_count"))
            if parameter_count is None:
                params_group = timeline_group.get("parameters")
                parameter_count = len(params_group) if isinstance(params_group, h5py.Group) else 0

            running = bool(h5.attrs.get("running", True))
            raw_closed = _optional_text(h5.attrs.get("closed_at_utc"))
            raw_status = (_optional_text(h5.attrs.get("status")) or "running").casefold()
            cleanly_closed = (
                (not running)
                and (raw_status in ALLOWED_CLOSE_STATUSES)
                and (raw_closed is not None)
            )
            if (
                running
                or raw_status not in ALLOWED_CLOSE_STATUSES
                or (not cleanly_closed and raw_status != "faulted")
            ):
                status = "incomplete"
            else:
                status = raw_status

            return SpectrogramSessionSummary(
                path=target,
                schema=schema,
                schema_version=schema_version,
                kind="continuous",
                created_at_utc=created_at_utc,
                status=status,
                frame_count=committed_count,
                point_count=point_count,
                duration_s=duration_s,
                window_seconds=window_seconds,
                device_count=max(0, device_count),
                parameter_count=max(0, parameter_count),
                operator=operator,
                application_version=application_version,
                simulation=simulation,
                cleanly_closed=cleanly_closed,
                **sample_fields,
            )
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return None
