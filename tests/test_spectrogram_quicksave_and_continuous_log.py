"""Tests for QuickSave and continuous synchronized multi-device spectrogram storage."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import h5py
import numpy as np
import pytest

from app.devices.anritsu_ms2830a.adapter import ReferenceSpectrum, SpectrumTrace
from app.domain.errors import ExecutionError
from app.domain.manual_metadata import (
    DeviceStateSnapshot,
    ManualMetadataValue,
    StationParameterSnapshot,
)
from app.domain.spectrum_averaging import InstrumentAverageProvenance
from app.domain.spectrum_correction import SweepEvidence
from app.spectrum.display_model import SpectrumDisplayTrace
from app.spectrum.transient_analysis import SpectrogramCapture, TransientReferenceSpectrum
from app.storage import (
    CONTINUOUS_LOG_SCHEMA,
    QUICKSAVE_SCHEMA,
    SPECTROGRAM_SESSION_SCHEMA_VERSION,
    ContinuousSpectrogramLogger,
    Hdf5RunReader,
    Hdf5RunWriter,
    QuickSaveRequest,
    SpectrogramSessionSummary,
    build_spectrogram_session_path,
    inspect_spectrogram_session_summary,
    load_continuous_spectrogram_log,
    load_spectrogram_quicksave,
    save_spectrogram_quicksave,
)
from app.storage.saved_spectrum_view import SavedSpectrumView


def _make_five_device_snapshot(
    *,
    captured_at: datetime | None = None,
    keithley_current_a: float = 1.5e-3,
    moke_vout0_v: float = 2.25,
    lakeshore_field_t: float = 42.5e-3,
    anritsu_rbw_hz: float = 30_000.0,
    include_rigol: bool = True,
    rigol_freq_hz: float = 100e6,
    simulation: bool = True,
) -> StationParameterSnapshot:
    ts = captured_at or datetime(2026, 11, 26, 14, 30, 0, tzinfo=UTC)
    devices: list[DeviceStateSnapshot] = [
        DeviceStateSnapshot(
            device_id="keithley",
            device_label="Keithley 2600A",
            connection_state="connected",
            captured_at_utc=ts,
            idn="KEITHLEY INSTRUMENTS INC.,MODEL 2602A,SIM,1.0",
            numeric_values=(
                ManualMetadataValue(
                    key="keithley.A.current_a",
                    device="Keithley 2600A",
                    label="Ch A Current",
                    dimension="current",
                    unit="A",
                    value_si=keithley_current_a,
                    recorded_at_utc=ts,
                ),
                ManualMetadataValue(
                    key="keithley.A.voltage_v",
                    device="Keithley 2600A",
                    label="Ch A Voltage",
                    dimension="voltage",
                    unit="V",
                    value_si=0.45,
                    recorded_at_utc=ts,
                ),
                ManualMetadataValue(
                    key="keithley.A.compliance_v",
                    device="Keithley 2600A",
                    label="Ch A Voltage Compliance",
                    dimension="voltage",
                    unit="V",
                    value_si=2.0,
                    recorded_at_utc=ts,
                ),
            ),
            attributes={
                "ch_A.output_enabled": True,
                "ch_A.source_mode": "current",
                "ch_A.sense_mode": "4wire",
                "ch_A.compliance_detected": False,
                "ch_B.output_enabled": False,
            },
        ),
        DeviceStateSnapshot(
            device_id="moke_box",
            device_label="MOKE Box",
            connection_state="connected",
            captured_at_utc=ts,
            idn="MOKEBOX,V2,SIM",
            numeric_values=(
                ManualMetadataValue(
                    key="moke_box.vout.0_v",
                    device="MOKE Box",
                    label="VOUT 0",
                    dimension="voltage",
                    unit="V",
                    value_si=moke_vout0_v,
                    recorded_at_utc=ts,
                ),
                ManualMetadataValue(
                    key="moke_box.field_ascending_estimate_t",
                    device="MOKE Box",
                    label="Estimated Field (Ascending)",
                    dimension="magnetic_field",
                    unit="T",
                    value_si=lakeshore_field_t,
                    recorded_at_utc=ts,
                ),
            ),
            attributes={
                "coil_channel": 0,
                "coil_polarity": "positive",
                "calibration_active": True,
                "allow_vout_control": True,
            },
        ),
        DeviceStateSnapshot(
            device_id="lakeshore_gaussmeter",
            device_label="Lake Shore 475",
            connection_state="connected",
            captured_at_utc=ts,
            idn="LSCI,MODEL475,SIM,1.0",
            numeric_values=(
                ManualMetadataValue(
                    key="lakeshore.field_t",
                    device="Lake Shore 475",
                    label="Magnetic Field",
                    dimension="magnetic_field",
                    unit="T",
                    value_si=lakeshore_field_t,
                    recorded_at_utc=ts,
                ),
            ),
            attributes={
                "mode": "DC",
                "unit": "T",
                "autorange_enabled": True,
                "range_code": 2,
            },
        ),
        DeviceStateSnapshot(
            device_id="anritsu",
            device_label="Anritsu MS2830A",
            connection_state="connected",
            captured_at_utc=ts,
            idn="ANRITSU,MS2830A,SIM,7.03.00",
            numeric_values=(
                ManualMetadataValue(
                    key="anritsu.spectrum.rbw_hz",
                    device="Anritsu MS2830A",
                    label="RBW",
                    dimension="frequency",
                    unit="Hz",
                    value_si=anritsu_rbw_hz,
                    recorded_at_utc=ts,
                ),
                ManualMetadataValue(
                    key="anritsu.spectrum.reference_level_dbm",
                    device="Anritsu MS2830A",
                    label="Reference Level",
                    dimension="log_power",
                    unit="dBm",
                    value_si=-10.0,
                    recorded_at_utc=ts,
                ),
                ManualMetadataValue(
                    key="anritsu.sg.frequency_hz",
                    device="Anritsu MS2830A",
                    label="SG Frequency",
                    dimension="frequency",
                    unit="Hz",
                    value_si=2.0e9,
                    recorded_at_utc=ts,
                ),
                ManualMetadataValue(
                    key="anritsu.sg.power_dbm",
                    device="Anritsu MS2830A",
                    label="SG Power",
                    dimension="log_power",
                    unit="dBm",
                    value_si=-15.0,
                    recorded_at_utc=ts,
                ),
            ),
            attributes={
                "detector": "RMS",
                "rbw_auto": False,
                "sg.output_enabled": True,
                "cleanup_filters": ("notch_50hz", "baseline"),
                "preamplifier_enabled": True,
            },
        ),
    ]
    if include_rigol:
        devices.insert(
            2,
            DeviceStateSnapshot(
                device_id="rigol",
                device_label="Rigol DG1032Z",
                connection_state="connected",
                captured_at_utc=ts,
                idn="RIGOL TECHNOLOGIES,DG1032Z,SIM,03.01",
                numeric_values=(
                    ManualMetadataValue(
                        key="rigol.1.frequency_hz",
                        device="Rigol DG1032Z",
                        label="CH1 Frequency",
                        dimension="frequency",
                        unit="Hz",
                        value_si=rigol_freq_hz,
                        recorded_at_utc=ts,
                    ),
                    ManualMetadataValue(
                        key="rigol.1.amplitude_vpp_v",
                        device="Rigol DG1032Z",
                        label="CH1 Amplitude Vpp",
                        dimension="voltage",
                        unit="V",
                        value_si=0.25,
                        recorded_at_utc=ts,
                    ),
                ),
                attributes={
                    "ch1.output_enabled": True,
                    "ch1.waveform": "SIN",
                    "ch1.output_load": "HIGHZ",
                    "ch2.output_enabled": False,
                },
            ),
        )
    else:
        devices.insert(
            2,
            DeviceStateSnapshot(
                device_id="rigol",
                device_label="Rigol DG1032Z",
                connection_state="disconnected",
                captured_at_utc=ts,
                idn="",
                numeric_values=(),
                attributes={"page_realized": False},
            ),
        )
    return StationParameterSnapshot(
        captured_at_utc=ts,
        schema_version=1,
        simulation=simulation,
        sample_target={
            "is_active": True,
            "sample_id": "MTJ_W04",
            "sample_name": "MTJ Wafer 04",
            "row": 3,
            "col": 7,
            "device_label": "D37",
        },
        operator_context={"username": "scientist", "station": "MTJ-RF-1"},
        devices=tuple(devices),
    )


def _make_capture(
    *,
    n_frames: int = 24,
    n_points: int = 61,
    start_hz: float = 1.5e9,
    stop_hz: float = 2.5e9,
    dt_s: float = 5.0,
) -> SpectrogramCapture:
    rng = np.random.default_rng(42)
    freqs = np.linspace(start_hz, stop_hz, n_points, dtype=np.float64)
    times = np.arange(n_frames, dtype=np.float64) * dt_s
    base = datetime(2026, 11, 26, 14, 28, 0, tzinfo=UTC)
    utcs = tuple(base + timedelta(seconds=float(t)) for t in times)
    powers = -86.0 + rng.normal(0.0, 0.7, size=(n_frames, n_points))
    peak = 18.0 * np.exp(-0.5 * ((freqs - 2.05e9) / 25e6) ** 2)
    for idx in range(n_frames):
        powers[idx] += peak * (0.5 + 0.5 * np.sin(idx * 0.4))
    return SpectrogramCapture(
        frequencies_hz=freqs,
        timestamps_s=times,
        powers_dbm=powers,
        acquired_at_utc=utcs,
        source_label="LIVE_BUFFER",
        metadata={"window_s": "120", "detector": "RMS"},
    )


def _make_trace(freqs: np.ndarray, powers: np.ndarray, ts: datetime, name: str = "TRAC1") -> SpectrumTrace:
    return SpectrumTrace(
        frequencies_hz=tuple(float(v) for v in freqs.tolist()),
        powers_dbm=tuple(float(v) for v in powers.tolist()),
        acquired_at_utc=ts,
        trace_name=name,
        sweep_evidence=SweepEvidence.QUALIFIED_SINGLE_SWEEP,
        sweep_id="sw-001",
        acquisition_started_at_utc=ts - timedelta(milliseconds=20),
        acquisition_completed_at_utc=ts,
        configuration_generation=3,
    )


def test_station_parameter_snapshot_roundtrip_and_fail_closed_validation() -> None:
    non_utc = datetime(2026, 11, 26, 15, 30, 0, tzinfo=timezone(timedelta(hours=1)))
    snapshot = _make_five_device_snapshot(captured_at=non_utc)
    assert snapshot.captured_at_utc.tzinfo == UTC
    assert snapshot.captured_at_utc == datetime(2026, 11, 26, 14, 30, 0, tzinfo=UTC)

    encoded = snapshot.to_json()
    decoded = StationParameterSnapshot.from_json(encoded)
    assert decoded == snapshot
    assert set(decoded.device_map().keys()) == {
        "keithley",
        "moke_box",
        "rigol",
        "lakeshore_gaussmeter",
        "anritsu",
    }
    assert len(decoded.all_numeric_values()) == 12
    flat = decoded.flat_parameters()
    assert flat["keithley.A.current_a"] == pytest.approx(1.5e-3)
    assert flat["rigol.ch1.output_load"] == "HIGHZ"
    assert flat["anritsu.cleanup_filters"] == ["notch_50hz", "baseline"]
    assert flat["lakeshore_gaussmeter.autorange_enabled"] is True

    # Fail-closed rejections: naive timestamp, NaN, bool value_si, duplicate keys/devices
    naive_ts = datetime(2026, 11, 26, 14, 0, 0, tzinfo=UTC).replace(tzinfo=None)
    with pytest.raises(ValueError, match="timezone"):
        DeviceStateSnapshot("keithley", "Keithley", "connected", naive_ts)

    with pytest.raises(ValueError, match="finite"):
        DeviceStateSnapshot(
            "keithley",
            "Keithley",
            "connected",
            datetime(2026, 11, 26, 14, 0, 0, tzinfo=UTC),
            attributes={"bad": float("nan")},
        )

    with pytest.raises(TypeError, match="boolean"):
        ManualMetadataValue(
            key="keithley.A.current_a",
            device="Keithley",
            label="Current",
            dimension="current",
            unit="A",
            value_si=True,  # type: ignore[arg-type]
        )

    dup_val = ManualMetadataValue(
        key="keithley.A.current_a",
        device="Keithley",
        label="Current",
        dimension="current",
        unit="A",
        value_si=1e-3,
    )
    with pytest.raises(ValueError, match="duplicate numeric key"):
        DeviceStateSnapshot(
            "keithley",
            "Keithley",
            "connected",
            datetime(2026, 11, 26, 14, 0, 0, tzinfo=UTC),
            numeric_values=(dup_val, dup_val),
        )

    dev_a = snapshot.devices[0]
    with pytest.raises(ValueError, match="duplicate device_id"):
        StationParameterSnapshot(
            captured_at_utc=datetime(2026, 11, 26, 14, 0, 0, tzinfo=UTC),
            devices=(dev_a, dev_a),
        )


def test_build_spectrogram_session_path_sample_naming_and_collisions(tmp_path: Path) -> None:
    ts = datetime(2026, 11, 26, 14, 30, 5, 123456, tzinfo=UTC)
    sample = {
        "is_active": True,
        "sample_id": "MTJ_W04",
        "row": 3,
        "col": 7,
        "device_label": "D37",
    }

    p1 = build_spectrogram_session_path(tmp_path, kind="quicksave", sample_target=sample, timestamp=ts)
    assert p1.parent == tmp_path
    assert p1.name == "MTJ_W04_R3C7_D37_quicksave_spectrogram_20261126T143005.123456Z.h5"

    # Simulate collision on companion metadata JSON only -> must still bump serial!
    p1.with_name(f"{p1.stem}_metadata.json").write_text("{}", encoding="utf-8")
    p2 = build_spectrogram_session_path(tmp_path, kind="quicksave", sample_target=sample, timestamp=ts)
    assert p2.name == "MTJ_W04_R3C7_D37_quicksave_spectrogram_20261126T143005.123456Z_2.h5"

    p_cont = build_spectrogram_session_path(tmp_path, kind="continuous", sample_target=None, timestamp=ts)
    assert p_cont.name == "continuous_spectrogram_20261126T143005.123456Z.h5"

    naive_ts = datetime(2026, 11, 26, 14, 0, 0, tzinfo=UTC).replace(tzinfo=None)
    with pytest.raises(ValueError, match="timezone"):
        build_spectrogram_session_path(tmp_path, kind="quicksave", timestamp=naive_ts)

    with pytest.raises(ValueError, match="session kind"):
        build_spectrogram_session_path(tmp_path, kind="invalid")  # type: ignore[arg-type]


def test_quicksave_full_roundtrip_hdf5_metadata_and_background_thread_png(tmp_path: Path) -> None:
    capture = _make_capture(n_frames=25, n_points=51, dt_s=5.0)
    station = _make_five_device_snapshot()
    now = datetime(2026, 11, 26, 14, 30, 0, tzinfo=UTC)
    current_trace = _make_trace(capture.frequencies_hz, capture.powers_dbm[-1], now, "TRAC1")
    ref_trace = SpectrumTrace(
        frequencies_hz=tuple(float(v) for v in capture.frequencies_hz.tolist()),
        powers_dbm=tuple([-88.0] * capture.point_count),
        acquired_at_utc=now - timedelta(minutes=2),
        trace_name="TRAC1",
        instrument_average=InstrumentAverageProvenance(
            sweep_count=16,
            sweep_time_s=0.05,
            requested_sweep_count=16,
            elapsed_s=0.82,
        ),
    )
    reference = ReferenceSpectrum(
        trace=ref_trace,
        kind="averaged",
        average_count=16,
        acquired_at_utc=now - timedelta(minutes=2),
        source_device_idn="ANRITSU,MS2830A,SIM,7.03.00",
        firmware="7.03.00",
        hardware_options=("OPT008", "OPT020"),
        reference_level_dbm=-10.0,
        advanced_configuration_known=True,
        rbw_auto=False,
        rbw_hz=30_000.0,
        vbw_mode="manual",
        vbw_filter_mode="POW",
        vbw_hz=10_000.0,
        detector="RMS",
        attenuation_auto=False,
        attenuation_db=10.0,
        preamplifier_enabled=True,
        sweep_time_auto=True,
        sweep_time_s=0.05,
        notes="Zero-bias white noise",
    )
    saved_display = SavedSpectrumView(
        traces=(
            SpectrumDisplayTrace(
                key="raw",
                label="Raw live trace",
                frequencies_hz=tuple(float(v) for v in capture.frequencies_hz.tolist()),
                values=tuple(float(v) for v in capture.powers_dbm[-1].tolist()),
                unit="dBm",
                frame_id=0,
                provenance=("live", "raw"),
                estimated_bands_hz=((1.8e9, 2.2e9),),
            ),
        ),
        primary_key="raw",
    )

    sample_dir = tmp_path / "MTJ_W04" / "Anritsu_MS2830A"
    request = QuickSaveRequest(
        capture=capture,
        station=station,
        directory=sample_dir,
        source_window="spectrogram_floating",
        current_trace=current_trace,
        reference=reference,
        reference_mode="difference_db",
        saved_display=saved_display,
        window_seconds=120.0,
        spectrogram_source="raw",
        swap_axes=False,
        settings_source="storage:\n  output_directory: ./measurements\n",
        write_png=True,
    )

    # Execute QuickSave from a background worker thread (never requiring Qt GUI thread!).
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(save_spectrogram_quicksave, request).result(timeout=15.0)
    assert result.hdf5_path.parent == sample_dir
    assert "MTJ_W04_R3C7_D37_quicksave_spectrogram_" in result.hdf5_path.name
    assert result.hdf5_path.exists()
    assert result.metadata_json_path.exists()
    assert result.png_path is not None and result.png_path.exists()
    # Verify genuine PNG signature and substantial non-empty image payload.
    png_bytes = result.png_path.read_bytes()
    assert png_bytes[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(png_bytes) > 5_000
    assert result.frame_count == 25
    assert result.point_count == 51
    assert result.device_count == 5
    assert result.parameter_count == 12

    # Verify explicit HDF5 units/dimensions and browsable device subgroups.
    with h5py.File(result.hdf5_path, "r") as h5:
        assert h5.attrs["schema"] == QUICKSAVE_SCHEMA
        assert int(h5.attrs["schema_version"]) == SPECTROGRAM_SESSION_SCHEMA_VERSION
        assert h5["spectrogram/frequencies_hz"].attrs["unit"] == "Hz"
        assert h5["spectrogram/frequencies_hz"].attrs["dimension"] == "frequency"
        assert h5["spectrogram/timestamps_s"].attrs["unit"] == "s"
        assert h5["spectrogram/powers_dbm"].attrs["unit"] == "dBm"
        assert h5["spectrogram/powers_dbm"].dtype == np.float64
        assert "keithley" in h5["station/devices"]
        assert "rigol" in h5["station/devices"]
        keithley_i = h5["station/devices/keithley/numeric_values/keithley.A.current_a"]
        assert float(keithley_i[()]) == pytest.approx(1.5e-3)
        assert keithley_i.attrs["unit"] == "A"
        assert keithley_i.attrs["dimension"] == "current"

    # Verify companion metadata JSON.
    meta = json.loads(result.metadata_json_path.read_text(encoding="utf-8"))
    assert meta["schema"] == QUICKSAVE_SCHEMA
    assert meta["spectrogram"]["frame_count"] == 25
    assert meta["spectrogram"]["units"] == {"frequency": "Hz", "time": "s", "power": "dBm"}
    assert meta["flat_parameters"]["anritsu.spectrum.rbw_hz"] == pytest.approx(30_000.0)
    assert meta["flat_parameters"]["rigol.1.frequency_hz"] == pytest.approx(100e6)

    # Exact round-trip via load_spectrogram_quicksave.
    loaded = load_spectrogram_quicksave(result.hdf5_path)
    assert loaded.schema == QUICKSAVE_SCHEMA
    assert loaded.schema_version == 1
    assert loaded.source_window == "spectrogram_floating"
    assert loaded.reference_mode == "difference_db"
    assert loaded.window_seconds == pytest.approx(120.0)
    assert np.array_equal(loaded.capture.frequencies_hz, capture.frequencies_hz)
    assert np.array_equal(loaded.capture.timestamps_s, capture.timestamps_s)
    assert np.array_equal(loaded.capture.powers_dbm, capture.powers_dbm)
    assert loaded.capture.acquired_at_utc == capture.acquired_at_utc
    assert loaded.capture.metadata == dict(capture.metadata)
    assert loaded.station == station
    assert loaded.current_trace == current_trace
    assert loaded.reference == reference
    assert loaded.saved_display == saved_display
    assert "output_directory" in loaded.settings_source

    # Exclusive create: reusing explicit destination must fail closed.
    dup_req = QuickSaveRequest(
        capture=capture,
        station=station,
        directory=sample_dir,
        destination=result.hdf5_path,
        write_png=False,
    )
    with pytest.raises(ExecutionError, match="already exists"):
        save_spectrogram_quicksave(dup_req)


def test_quicksave_single_frame_transient_reference_and_signed_watts_png(tmp_path: Path) -> None:
    capture = _make_capture(n_frames=1, n_points=41, dt_s=0.0)
    station = _make_five_device_snapshot()
    transient_ref = TransientReferenceSpectrum(
        frequencies_hz=capture.frequencies_hz,
        powers_dbm=np.full(capture.point_count, -86.5, dtype=np.float64),
        label="White noise 100fr",
    )

    res = save_spectrogram_quicksave(
        QuickSaveRequest(
            capture=capture,
            station=station,
            directory=tmp_path,
            source_window="spectrum_floating",
            reference=transient_ref,
            reference_mode="subtract_power_signed",
            swap_axes=True,
            write_png=True,
        )
    )
    assert res.png_path is not None and res.png_path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    loaded = load_spectrogram_quicksave(res.hdf5_path)
    assert isinstance(loaded.reference, TransientReferenceSpectrum)
    assert loaded.reference.label == "White noise 100fr"
    assert np.array_equal(loaded.reference.powers_dbm, transient_ref.powers_dbm)
    assert loaded.capture.frame_count == 1


def test_continuous_logger_synchronized_changing_devices_and_midrun_appear_disappear(tmp_path: Path) -> None:
    base_ts = datetime(2026, 11, 26, 15, 0, 0, tzinfo=UTC)
    freqs = np.linspace(1.0e9, 2.0e9, 31, dtype=np.float64)
    initial_snap = _make_five_device_snapshot(
        captured_at=base_ts,
        keithley_current_a=1.0e-3,
        lakeshore_field_t=10.0e-3,
        include_rigol=False,
    )
    ref = TransientReferenceSpectrum(
        frequencies_hz=freqs,
        powers_dbm=np.full(freqs.size, -90.0, dtype=np.float64),
        label="Baseline",
    )
    log_path = build_spectrogram_session_path(
        tmp_path,
        kind="continuous",
        sample_target=initial_snap.sample_target,
        timestamp=base_ts,
    )

    logger = ContinuousSpectrogramLogger(
        log_path,
        initial_snapshot=initial_snap,
        source_label="TRAC1_CONT",
        acquisition_mode="continuous_fast",
        settings_source="station: test\n",
        reference=ref,
        reference_mode="difference_db",
        flush_interval_s=3600.0,  # verify parameter change still flushes immediately
    )

    # Frame 0..1: Rigol disconnected; Frame 2..3: Rigol connects + Keithley/Field change; Frame 4: Rigol disconnects again.
    expected_snaps: list[StationParameterSnapshot] = []
    expected_powers: list[np.ndarray] = []
    configs = [
        (0.0, 1.0e-3, 10.0e-3, False, 0.0),
        (0.5, 1.0e-3, 10.0e-3, False, 0.0),
        (1.0, 2.5e-3, 25.0e-3, True, 120e6),
        (1.5, 3.0e-3, 35.0e-3, True, 150e6),
        (2.0, 3.0e-3, 35.0e-3, False, 0.0),
    ]
    for idx, (elapsed, curr, field_t, has_rigol, rigol_f) in enumerate(configs):
        frame_ts = base_ts + timedelta(seconds=elapsed)
        snap = _make_five_device_snapshot(
            captured_at=frame_ts,
            keithley_current_a=curr,
            lakeshore_field_t=field_t,
            include_rigol=has_rigol,
            rigol_freq_hz=rigol_f,
        )
        powers = -85.0 + idx * 0.5 + np.linspace(0.0, 1.0, freqs.size)
        trace = _make_trace(freqs, powers, frame_ts)
        written_idx = logger.append_frame(trace, elapsed_s=elapsed, station_snapshot=snap)
        assert written_idx == idx
        expected_snaps.append(snap)
        expected_powers.append(powers)

    logger.append_event("operator_note", {"note": "ramped field"})
    close_res = logger.close("completed", final_snapshot=expected_snaps[-1], reason="user_finished")
    assert close_res.status == "completed"
    assert close_res.committed_frame_count == 5
    assert close_res.point_count == 31
    assert close_res.metadata_json_path.exists()

    # Appending after close fails closed.
    with pytest.raises(ExecutionError, match="closed"):
        logger.append_frame(_make_trace(freqs, expected_powers[-1], base_ts + timedelta(seconds=3)), elapsed_s=3.0, station_snapshot=expected_snaps[-1])

    loaded = load_continuous_spectrogram_log(log_path)
    assert loaded.schema == CONTINUOUS_LOG_SCHEMA
    assert loaded.schema_version == 1
    assert loaded.status == "completed"
    assert loaded.running is False
    assert loaded.cleanly_closed is True
    assert loaded.committed_frame_count == 5
    assert loaded.capture is not None
    assert np.array_equal(loaded.capture.frequencies_hz, freqs)
    assert np.array_equal(loaded.capture.timestamps_s, np.array([0.0, 0.5, 1.0, 1.5, 2.0]))
    assert np.array_equal(loaded.capture.powers_dbm, np.vstack(expected_powers))
    assert loaded.initial_snapshot == initial_snap
    assert loaded.final_snapshot == expected_snaps[-1]
    assert loaded.frame_snapshots == tuple(expected_snaps)
    assert isinstance(loaded.reference, TransientReferenceSpectrum)
    assert loaded.reference.label == "Baseline"
    assert [e["name"] for e in loaded.events] == ["recording_started", "operator_note", "recording_closed"]

    # Check aligned parameter series with mid-run appearance/disappearance NaN backfills.
    keithley_series = loaded.parameter_series["keithley.A.current_a"]
    assert keithley_series.unit == "A"
    assert keithley_series.dimension == "current"
    assert np.allclose(keithley_series.values_si, [1.0e-3, 1.0e-3, 2.5e-3, 3.0e-3, 3.0e-3])

    rigol_series = loaded.parameter_series["rigol.1.frequency_hz"]
    assert rigol_series.unit == "Hz"
    assert rigol_series.dimension == "frequency"
    assert np.isnan(rigol_series.values_si[0])
    assert np.isnan(rigol_series.values_si[1])
    assert rigol_series.values_si[2] == pytest.approx(120e6)
    assert rigol_series.values_si[3] == pytest.approx(150e6)
    assert np.isnan(rigol_series.values_si[4])

    meta = json.loads(close_res.metadata_json_path.read_text(encoding="utf-8"))
    assert meta["status"] == "completed"
    assert meta["committed_frame_count"] == 5
    assert "rigol.1.frequency_hz" in meta["parameter_keys"]


def test_continuous_logger_rejects_invalid_frames_without_mutating_and_supports_zero_frame_abort(tmp_path: Path) -> None:
    base_ts = datetime(2026, 11, 26, 15, 10, 0, tzinfo=UTC)
    freqs = np.linspace(1.0e9, 2.0e9, 21, dtype=np.float64)
    snap = _make_five_device_snapshot(captured_at=base_ts, simulation=True)

    # 1. Zero-frame early abort stays cleanly readable.
    zero_path = tmp_path / "zero_abort.h5"
    zero_logger = ContinuousSpectrogramLogger(zero_path, initial_snapshot=snap)
    res_zero = zero_logger.close("aborted", reason="operator_cancelled_before_frame_0")
    assert res_zero.committed_frame_count == 0
    loaded_zero = load_continuous_spectrogram_log(zero_path)
    assert loaded_zero.cleanly_closed is True
    assert loaded_zero.status == "aborted"
    assert loaded_zero.capture is None
    assert loaded_zero.frame_snapshots == ()

    # 2. Invalid frames must fail closed BEFORE mutating HDF5 state.
    path = tmp_path / "validation.h5"
    with ContinuousSpectrogramLogger(path, initial_snapshot=snap) as logger:
        good_powers = np.full(freqs.size, -80.0, dtype=np.float64)
        assert logger.append_frame(_make_trace(freqs, good_powers, base_ts), elapsed_s=1.0, station_snapshot=snap) == 0

        # NaN power
        bad_powers = good_powers.copy()
        bad_powers[5] = np.nan
        with pytest.raises(ExecutionError, match="finite"):
            logger.append_frame(_make_trace(freqs, bad_powers, base_ts), elapsed_s=2.0, station_snapshot=snap)

        # Decreasing elapsed_s
        with pytest.raises(ExecutionError, match="decreased"):
            logger.append_frame(_make_trace(freqs, good_powers, base_ts), elapsed_s=0.5, station_snapshot=snap)

        # Changed frequency grid
        shifted_freqs = freqs + 1e6
        with pytest.raises(ExecutionError, match="frequency grid"):
            logger.append_frame(_make_trace(shifted_freqs, good_powers, base_ts), elapsed_s=2.0, station_snapshot=snap)

        # Simulation provenance mismatch
        hw_snap = _make_five_device_snapshot(captured_at=base_ts, simulation=False)
        with pytest.raises(ExecutionError, match="simulation"):
            logger.append_frame(_make_trace(freqs, good_powers, base_ts), elapsed_s=2.0, station_snapshot=hw_snap)

        assert logger.committed_frame_count == 1

    loaded = load_continuous_spectrogram_log(path)
    assert loaded.committed_frame_count == 1
    assert loaded.status == "completed"


def test_continuous_logger_crash_tolerance_uncommitted_truncation_and_real_os_exit(tmp_path: Path) -> None:
    # A. Simulated mid-commit crash: extra uncommitted row present beyond committed_frame_count.
    base_ts = datetime(2026, 11, 26, 15, 20, 0, tzinfo=UTC)
    freqs = np.linspace(2.0e9, 3.0e9, 15, dtype=np.float64)
    snap = _make_five_device_snapshot(captured_at=base_ts)
    trunc_path = tmp_path / "mid_commit_crash.h5"

    logger = ContinuousSpectrogramLogger(trunc_path, initial_snapshot=snap, flush_every_frames=1)
    for i in range(3):
        ts = base_ts + timedelta(seconds=i)
        p = np.full(freqs.size, -80.0 + i, dtype=np.float64)
        logger.append_frame(_make_trace(freqs, p, ts), elapsed_s=float(i), station_snapshot=snap)

    # Inject an uncommitted 4th row while leaving committed_frame_count=3 and status="running".
    logger._frame_index_ds.resize((4,))
    logger._frame_index_ds[3] = 3
    logger._timestamps_ds.resize((4,))
    logger._timestamps_ds[3] = 999.0
    logger._acquired_utc_ds.resize((4,))
    logger._acquired_utc_ds[3] = (base_ts + timedelta(seconds=999)).isoformat()
    assert logger._powers_ds is not None
    logger._powers_ds.resize((4, freqs.size))
    logger._powers_ds[3, :] = -1.0
    logger._snapshot_utc_ds.resize((4,))
    logger._snapshot_utc_ds[3] = base_ts.isoformat()
    logger._snapshot_json_ds.resize((4,))
    logger._snapshot_json_ds[3] = snap.to_json()
    for dset in logger._parameter_datasets.values():
        dset.resize((4,))
        dset[3] = 12345.0
    logger._file.flush()
    logger._file.close()
    logger._closed = True  # simulate abrupt exit without close()

    recovered = load_continuous_spectrogram_log(trunc_path)
    assert recovered.cleanly_closed is False
    assert recovered.status == "running"
    assert recovered.running is True
    assert recovered.closed_at_utc is None
    assert recovered.final_snapshot is None
    assert recovered.committed_frame_count == 3
    assert recovered.capture is not None
    assert recovered.capture.frame_count == 3
    assert np.allclose(recovered.capture.powers_dbm[-1], -78.0)
    assert len(recovered.frame_snapshots) == 3
    assert recovered.parameter_series["keithley.A.current_a"].values_si.shape == (3,)

    # B. Real abrupt process termination via os._exit(0) without closing the HDF5 handle.
    crash_path = tmp_path / "real_os_exit_crash.h5"
    child_code = f"""
from datetime import UTC, datetime, timedelta
import os
import numpy as np
from app.devices.anritsu_ms2830a.adapter import SpectrumTrace
from app.domain.manual_metadata import DeviceStateSnapshot, ManualMetadataValue, StationParameterSnapshot
from app.storage.spectrogram_session_store import ContinuousSpectrogramLogger

base_ts = datetime(2026, 11, 26, 15, 30, 0, tzinfo=UTC)
freqs = tuple(np.linspace(1.0e9, 1.5e9, 11, dtype=np.float64).tolist())
def make_snap(ts, curr):
    return StationParameterSnapshot(
        captured_at_utc=ts,
        simulation=True,
        devices=(
            DeviceStateSnapshot(
                device_id="keithley",
                device_label="Keithley 2600A",
                connection_state="connected",
                captured_at_utc=ts,
                numeric_values=(
                    ManualMetadataValue("keithley.A.current_a", "Keithley 2600A", "Current", "current", "A", curr),
                ),
                attributes={{"ch_A.output_enabled": True}},
            ),
        ),
    )

logger = ContinuousSpectrogramLogger(
    {str(crash_path)!r},
    initial_snapshot=make_snap(base_ts, 1e-3),
    flush_every_frames=1,
)
for i, curr in enumerate((1e-3, 2e-3, 3e-3)):
    ts = base_ts + timedelta(seconds=i)
    trace = SpectrumTrace(freqs, tuple([-82.0 + i] * len(freqs)), ts, "TRAC1")
    logger.append_frame(trace, elapsed_s=float(i), station_snapshot=make_snap(ts, curr))
logger.flush()
os._exit(0)
"""
    subprocess.run([sys.executable, "-c", child_code], check=True)

    crashed = load_continuous_spectrogram_log(crash_path)
    assert crashed.cleanly_closed is False
    assert crashed.status == "running"
    assert crashed.committed_frame_count == 3
    assert crashed.capture is not None
    assert crashed.capture.frame_count == 3
    assert np.allclose(crashed.parameter_series["keithley.A.current_a"].values_si, [1e-3, 2e-3, 3e-3])


def test_cross_schema_rejection_and_faulted_context_manager(tmp_path: Path) -> None:
    base_ts = datetime(2026, 11, 26, 16, 0, 0, tzinfo=UTC)
    freqs = np.linspace(1.0e9, 2.0e9, 11, dtype=np.float64)
    snap = _make_five_device_snapshot(captured_at=base_ts)
    capture = _make_capture(n_frames=4, n_points=11, dt_s=1.0)

    qs = save_spectrogram_quicksave(
        QuickSaveRequest(capture=capture, station=snap, directory=tmp_path, write_png=False)
    )
    assert qs.png_path is None
    with pytest.raises(ExecutionError, match=CONTINUOUS_LOG_SCHEMA):
        load_continuous_spectrogram_log(qs.hdf5_path)

    fault_path = tmp_path / "faulted_ctx.h5"
    with pytest.raises(RuntimeError, match="boom"), ContinuousSpectrogramLogger(
        fault_path, initial_snapshot=snap
    ) as logger:
        logger.append_frame(_make_trace(freqs, np.full(freqs.size, -80.0), base_ts), elapsed_s=0.0, station_snapshot=snap)
        raise RuntimeError("boom")

    loaded_fault = load_continuous_spectrogram_log(fault_path)
    assert loaded_fault.status == "faulted"
    assert loaded_fault.cleanly_closed is True
    assert loaded_fault.committed_frame_count == 1
    assert loaded_fault.events[-1]["payload"]["reason"] == "boom"

    with pytest.raises(ExecutionError, match=QUICKSAVE_SCHEMA):
        load_spectrogram_quicksave(fault_path)


def test_deep_windows_sample_directory_quicksave_and_continuous_log(tmp_path: Path) -> None:
    """Deep sample directories (>195 chars) must write and reload cleanly on Windows."""
    base_ts = datetime(2026, 11, 26, 16, 5, 0, tzinfo=UTC)
    deep_dir = (
        tmp_path
        / "MTJ-42"
        / "devices"
        / "R1C2"
        / "measurements"
        / "single_measurements"
        / "Anritsu_MS2830A"
    )
    snap = _make_five_device_snapshot(captured_at=base_ts)
    capture = _make_capture(n_frames=4, n_points=15, dt_s=1.0)

    qs = save_spectrogram_quicksave(
        QuickSaveRequest(capture=capture, station=snap, directory=deep_dir, write_png=True)
    )
    assert qs.hdf5_path.exists()
    assert qs.metadata_json_path.exists()
    assert qs.png_path is not None and qs.png_path.exists()
    assert len(str(qs.metadata_json_path.resolve())) <= 255
    loaded_qs = load_spectrogram_quicksave(qs.hdf5_path)
    assert loaded_qs.station == snap

    cont_path = build_spectrogram_session_path(
        deep_dir, kind="continuous", sample_target=snap.sample_target, timestamp=base_ts
    )
    with ContinuousSpectrogramLogger(cont_path, initial_snapshot=snap) as logger:
        logger.append_frame(
            _make_trace(capture.frequencies_hz, capture.powers_dbm[0], base_ts),
            elapsed_s=0.0,
            station_snapshot=snap,
        )
    assert cont_path.exists()
    assert logger.metadata_json_path.exists()
    loaded_cont = load_continuous_spectrogram_log(cont_path)
    assert loaded_cont.committed_frame_count == 1


def _write_interrupted_continuous_log(
    path: Path,
    *,
    base_ts: datetime,
    freqs: np.ndarray,
    snap: StationParameterSnapshot,
    committed_frames: int = 2,
) -> None:
    logger = ContinuousSpectrogramLogger(path, initial_snapshot=snap, flush_every_frames=1)
    for i in range(committed_frames):
        ts = base_ts + timedelta(seconds=i)
        p = np.full(freqs.size, -80.0 + i, dtype=np.float64)
        logger.append_frame(_make_trace(freqs, p, ts), elapsed_s=float(i), station_snapshot=snap)
    # Append an uncommitted extra row beyond committed_frame_count and drop handle unclosed.
    extra = committed_frames + 1
    logger._frame_index_ds.resize((extra,))
    logger._frame_index_ds[committed_frames] = committed_frames
    logger._timestamps_ds.resize((extra,))
    logger._timestamps_ds[committed_frames] = 999.0
    logger._acquired_utc_ds.resize((extra,))
    logger._acquired_utc_ds[committed_frames] = (base_ts + timedelta(seconds=999)).isoformat()
    assert logger._powers_ds is not None
    logger._powers_ds.resize((extra, freqs.size))
    logger._powers_ds[committed_frames, :] = -1.0
    logger._snapshot_utc_ds.resize((extra,))
    logger._snapshot_utc_ds[committed_frames] = base_ts.isoformat()
    logger._snapshot_json_ds.resize((extra,))
    logger._snapshot_json_ds[committed_frames] = snap.to_json()
    for dset in logger._parameter_datasets.values():
        dset.resize((extra,))
        dset[committed_frames] = 42.0
    logger._file.flush()
    logger._file.close()
    logger._closed = True


def test_inspect_spectrogram_session_summary_metadata_only_and_all_states(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_ts = datetime(2026, 11, 27, 10, 0, 0, tzinfo=UTC)
    snap = _make_five_device_snapshot(captured_at=base_ts, simulation=True)
    capture = _make_capture(n_frames=25, n_points=51, dt_s=5.0)

    qs_res = save_spectrogram_quicksave(
        QuickSaveRequest(
            capture=capture,
            station=snap,
            directory=tmp_path,
            window_seconds=120.0,
            write_png=False,
        )
    )

    # Spy on h5py.Dataset.__getitem__ to prove /spectrogram/powers_dbm is NEVER read.
    original_getitem = h5py.Dataset.__getitem__
    accessed_datasets: list[str] = []

    def _tracking_getitem(self: h5py.Dataset, args: object) -> object:
        accessed_datasets.append(str(self.name))
        return original_getitem(self, args)

    monkeypatch.setattr(h5py.Dataset, "__getitem__", _tracking_getitem)

    t0 = time.perf_counter()
    qs_summary = inspect_spectrogram_session_summary(qs_res.hdf5_path)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert isinstance(qs_summary, SpectrogramSessionSummary)
    assert qs_summary.path == qs_res.hdf5_path
    assert qs_summary.schema == QUICKSAVE_SCHEMA
    assert qs_summary.schema_version == SPECTROGRAM_SESSION_SCHEMA_VERSION
    assert qs_summary.kind == "quicksave"
    assert qs_summary.created_at_utc is not None
    assert qs_summary.status == "completed"
    assert qs_summary.frame_count == 25
    assert qs_summary.point_count == 51
    assert qs_summary.duration_s == pytest.approx(120.0)
    assert qs_summary.window_seconds == pytest.approx(120.0)
    assert qs_summary.device_count == 5
    assert qs_summary.parameter_count == 12
    assert qs_summary.operator == "scientist"
    assert qs_summary.application_version
    assert qs_summary.simulation is True
    assert qs_summary.cleanly_closed is True
    assert qs_summary.sample_id == "MTJ_W04"
    assert qs_summary.sample_name == "MTJ Wafer 04"
    assert qs_summary.sample_row == "3"
    assert qs_summary.sample_col == "7"
    assert "/spectrogram/powers_dbm" not in accessed_datasets
    assert elapsed_ms < 50.0

    # Verify fallback when root/group frame_count attr is absent (uses shape only).
    qs_no_attr = tmp_path / "quicksave_no_frame_attr.h5"
    qs_no_attr.write_bytes(qs_res.hdf5_path.read_bytes())
    with h5py.File(qs_no_attr, "r+") as h5:
        del h5.attrs["frame_count"]
        del h5["spectrogram"].attrs["frame_count"]
        del h5["spectrogram"].attrs["duration_s"]
        # Also verify malformed operator JSON does not crash summary reading.
        del h5["station"]["operator_context_json"]
        h5["station"].create_dataset("operator_context_json", data="{invalid-json")

    accessed_datasets.clear()
    fallback_summary = inspect_spectrogram_session_summary(qs_no_attr)
    assert fallback_summary is not None
    assert fallback_summary.frame_count == 25
    assert fallback_summary.point_count == 51
    assert fallback_summary.duration_s == pytest.approx(120.0)
    assert fallback_summary.operator is None
    assert "/spectrogram/powers_dbm" not in accessed_datasets

    # Continuous logs: completed, aborted (0 frames), faulted, and unclosed/interrupted.
    freqs = np.linspace(1.0e9, 2.0e9, 31, dtype=np.float64)

    cont_completed = tmp_path / "cont_completed.h5"
    with ContinuousSpectrogramLogger(cont_completed, initial_snapshot=snap) as logger:
        for i in range(4):
            ts = base_ts + timedelta(seconds=i * 0.5)
            logger.append_frame(
                _make_trace(freqs, np.full(freqs.size, -80.0 - i), ts),
                elapsed_s=i * 0.5,
                station_snapshot=snap,
            )

    cont_aborted = tmp_path / "cont_aborted.h5"
    aborted_logger = ContinuousSpectrogramLogger(cont_aborted, initial_snapshot=snap)
    aborted_logger.close("aborted", reason="operator_stop")

    cont_faulted = tmp_path / "cont_faulted.h5"
    with pytest.raises(RuntimeError, match="instrument_error"), ContinuousSpectrogramLogger(
        cont_faulted, initial_snapshot=snap
    ) as logger:
        logger.append_frame(
            _make_trace(freqs, np.full(freqs.size, -81.0), base_ts),
            elapsed_s=0.0,
            station_snapshot=snap,
        )
        raise RuntimeError("instrument_error")

    cont_interrupted = tmp_path / "cont_interrupted.h5"
    _write_interrupted_continuous_log(
        cont_interrupted, base_ts=base_ts, freqs=freqs, snap=snap, committed_frames=3
    )

    accessed_datasets.clear()
    s_comp = inspect_spectrogram_session_summary(cont_completed)
    s_abort = inspect_spectrogram_session_summary(cont_aborted)
    s_fault = inspect_spectrogram_session_summary(cont_faulted)
    s_inter = inspect_spectrogram_session_summary(cont_interrupted)
    assert "/spectrogram/powers_dbm" not in accessed_datasets

    assert s_comp is not None
    assert s_comp.kind == "continuous"
    assert s_comp.schema == CONTINUOUS_LOG_SCHEMA
    assert s_comp.status == "completed"
    assert s_comp.cleanly_closed is True
    assert s_comp.frame_count == 4
    assert s_comp.point_count == 31
    assert s_comp.duration_s == pytest.approx(1.5)
    assert s_comp.device_count == 5
    assert s_comp.parameter_count == 12
    assert s_comp.operator == "scientist"

    assert s_abort is not None
    assert s_abort.status == "aborted"
    assert s_abort.cleanly_closed is True
    assert s_abort.frame_count == 0
    assert s_abort.point_count == 0
    assert s_abort.duration_s == pytest.approx(0.0)
    assert s_abort.operator == "scientist"

    assert s_fault is not None
    assert s_fault.status == "faulted"
    assert s_fault.cleanly_closed is True
    assert s_fault.frame_count == 1
    assert s_fault.point_count == 31
    assert s_fault.operator == "scientist"

    assert s_inter is not None
    assert s_inter.status == "incomplete"
    assert s_inter.cleanly_closed is False
    assert s_inter.frame_count == 3
    assert s_inter.point_count == 31
    assert s_inter.duration_s == pytest.approx(2.0)
    assert s_inter.operator == "scientist"

    # Non-matching / malformed files must return None.
    sweep_path = tmp_path / "regular_sweep.h5"
    writer = Hdf5RunWriter(
        sweep_path,
        recipe_source="name: sweep\n",
        settings_source="schema_version: 1\n",
        plan_hash="abc123",
        device_idn={},
        operator_context={"username": "alice"},
    )
    writer.close("completed")
    assert inspect_spectrogram_session_summary(sweep_path) is None

    corrupt_path = tmp_path / "corrupt.h5"
    corrupt_path.write_bytes(b"not-an-hdf5-file")
    assert inspect_spectrogram_session_summary(corrupt_path) is None

    bad_schema_ver = tmp_path / "bad_version.h5"
    with h5py.File(bad_schema_ver, "w") as h5:
        h5.attrs["schema"] = QUICKSAVE_SCHEMA
        h5.attrs["schema_version"] = 99
    assert inspect_spectrogram_session_summary(bad_schema_ver) is None

    missing_groups = tmp_path / "missing_groups.h5"
    with h5py.File(missing_groups, "w") as h5:
        h5.attrs["schema"] = QUICKSAVE_SCHEMA
        h5.attrs["schema_version"] = SPECTROGRAM_SESSION_SCHEMA_VERSION
    assert inspect_spectrogram_session_summary(missing_groups) is None


def test_list_runs_and_file_browser_index_spectrogram_sessions_and_resumable_filter(
    tmp_path: Path,
) -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from app.ui.results.file_browser import (
        COL_FILE,
        COL_STATE,
        FileBrowserPanel,
        _read_file_summary,
    )
    from tests.test_spectrum_correction_controller import wait_until

    base_ts = datetime(2026, 11, 27, 11, 0, 0, tzinfo=UTC)
    snap = _make_five_device_snapshot(captured_at=base_ts, simulation=True)
    capture = _make_capture(n_frames=12, n_points=41, dt_s=2.0)
    freqs = np.linspace(1.0e9, 2.0e9, 21, dtype=np.float64)

    qs_res = save_spectrogram_quicksave(
        QuickSaveRequest(capture=capture, station=snap, directory=tmp_path, write_png=False)
    )

    cont_completed = tmp_path / "cont_done.h5"
    with ContinuousSpectrogramLogger(cont_completed, initial_snapshot=snap) as logger:
        for i in range(4):
            logger.append_frame(
                _make_trace(freqs, np.full(freqs.size, -80.0), base_ts + timedelta(seconds=i)),
                elapsed_s=float(i),
                station_snapshot=snap,
            )

    cont_aborted = tmp_path / "cont_aborted.h5"
    ContinuousSpectrogramLogger(cont_aborted, initial_snapshot=snap).close("aborted")

    cont_faulted = tmp_path / "cont_faulted.h5"
    ContinuousSpectrogramLogger(cont_faulted, initial_snapshot=snap).close("faulted", reason="err")

    cont_interrupted = tmp_path / "cont_interrupted.h5"
    _write_interrupted_continuous_log(
        cont_interrupted, base_ts=base_ts, freqs=freqs, snap=snap, committed_frames=3
    )

    sweep_done = tmp_path / "sweep_done.h5"
    Hdf5RunWriter(
        sweep_done,
        recipe_source="name: done\n",
        settings_source="schema_version: 1\n",
        plan_hash="h-done",
        device_idn={},
        operator_context={"username": "alice"},
    ).close("completed")

    sweep_aborted = tmp_path / "sweep_aborted.h5"
    Hdf5RunWriter(
        sweep_aborted,
        recipe_source="name: aborted\n",
        settings_source="schema_version: 1\n",
        plan_hash="h-abort",
        device_idn={},
        operator_context={"username": "bob"},
    ).close("aborted")

    corrupt_path = tmp_path / "corrupt.h5"
    corrupt_path.write_bytes(b"corrupted-hdf5-bytes")

    # Hdf5RunReader.summary() must remain strict for /run sweep files.
    with pytest.raises(ExecutionError):
        Hdf5RunReader.summary(qs_res.hdf5_path)
    with pytest.raises(ExecutionError):
        Hdf5RunReader.summary(cont_completed)

    runs = {s.path.resolve(): s for s in Hdf5RunReader.list_runs(tmp_path)}
    assert len(runs) == 8

    expected = {
        qs_res.hdf5_path.resolve(): ("completed", 12, "scientist", QUICKSAVE_SCHEMA),
        cont_completed.resolve(): ("completed", 4, "scientist", CONTINUOUS_LOG_SCHEMA),
        cont_aborted.resolve(): ("aborted", 0, "scientist", CONTINUOUS_LOG_SCHEMA),
        cont_faulted.resolve(): ("faulted", 0, "scientist", CONTINUOUS_LOG_SCHEMA),
        cont_interrupted.resolve(): ("incomplete", 3, "scientist", CONTINUOUS_LOG_SCHEMA),
        sweep_done.resolve(): ("completed", 0, "alice", None),
        sweep_aborted.resolve(): ("aborted", 0, "bob", None),
        corrupt_path.resolve(): ("unreadable", 0, None, None),
    }

    for path, (exp_status, exp_count, exp_op, exp_schema) in expected.items():
        listed = runs[path]
        assert listed.status == exp_status, f"list_runs status mismatch for {path.name}"
        assert listed.point_count == exp_count
        assert listed.spectrum_count == exp_count
        assert listed.operator == exp_op
        assert listed.schema == exp_schema
        if exp_schema is not None:
            assert listed.created_at_utc is not None
            assert listed.application_version

        direct = _read_file_summary(path)
        assert direct.status == exp_status, f"_read_file_summary status mismatch for {path.name}"
        assert direct.point_count == exp_count
        assert direct.spectrum_count == exp_count
        assert direct.operator == exp_op
        assert direct.schema == exp_schema

    # Verify FileBrowserPanel rendering, scope tabs, tooltips, and icons.
    app = QApplication.instance() or QApplication([])
    browser = FileBrowserPanel(str(tmp_path))
    browser.refresh()
    wait_until(app, lambda: browser._refresh_task is None)
    try:
        app.processEvents()
        assert len(browser._all_summaries) == 8

        # QuickSave and Continuous items have distinct icons and informative tooltips.
        qs_item = browser._find_item_by_path(qs_res.hdf5_path)
        assert qs_item is not None
        assert not qs_item.icon(COL_FILE).isNull()
        assert "Spectrogram QuickSave" in qs_item.toolTip(COL_STATE)
        assert "Frames: 12" in qs_item.toolTip(COL_STATE)

        cont_item = browser._find_item_by_path(cont_interrupted)
        assert cont_item is not None
        assert not cont_item.icon(COL_FILE).isNull()
        assert "Continuous Spectrogram Log" in cont_item.toolTip(COL_STATE)
        assert "Committed frames: 3" in cont_item.toolTip(COL_STATE)
        assert cont_item.text(COL_STATE) == "Incomplete"

        # Resumable scope MUST show ONLY the aborted sweep (never spectrogram sessions!).
        browser._on_scope_changed("resumable")
        app.processEvents()
        assert [s.path.resolve() for s in browser._filtered_summaries] == [sweep_aborted.resolve()]

        # Sweeps scope excludes spectrogram sessions.
        browser._on_scope_changed("sweeps")
        app.processEvents()
        sweep_scope_paths = {s.path.resolve() for s in browser._filtered_summaries}
        assert sweep_done.resolve() in sweep_scope_paths
        assert sweep_aborted.resolve() in sweep_scope_paths
        assert qs_res.hdf5_path.resolve() not in sweep_scope_paths
        assert cont_completed.resolve() not in sweep_scope_paths

        # Search by schema/type label finds spectrogram sessions cleanly.
        browser.clear_filters()
        browser.search.setText("quicksave")
        app.processEvents()
        assert [s.path.resolve() for s in browser._filtered_summaries] == [qs_res.hdf5_path.resolve()]
    finally:
        browser.close()


def test_real_20261127_quicksave_files_readonly_indexing() -> None:
    """Read-only check against the real 2026-11-27 QuickSave captures when present."""
    from app.ui.results.file_browser import _read_file_summary

    root = Path(r"E:\Abbas\p26-03 Non-stationary vortex dynamics INL Portugal\PyLab")
    if not root.is_dir():
        pytest.skip("Real lab QuickSave dataset directory is not present on this machine.")

    real_files = sorted(
        p for p in root.rglob("INL_MTJ_02.2026_R19_*_20261127T*.h5") if p.is_file()
    )
    if len(real_files) != 8:
        pytest.skip(f"Expected 8 real 2026-11-27 QuickSave files, found {len(real_files)}.")

    session_dir = real_files[0].parent
    listed_by_path = {s.path.resolve(): s for s in Hdf5RunReader.list_runs(session_dir)}

    for path in real_files:
        resolved = path.resolve()
        assert resolved in listed_by_path
        listed = listed_by_path[resolved]
        assert listed.status == "completed"
        assert 800 <= listed.point_count <= 857
        assert listed.spectrum_count == listed.point_count
        assert listed.operator and "Shark" in listed.operator
        assert listed.schema == QUICKSAVE_SCHEMA
        assert listed.sample_id == "INL_MTJ_02.2026"

        direct = _read_file_summary(path)
        assert direct.status == "completed"
        assert direct.point_count == listed.point_count
        assert direct.operator == listed.operator

        t0 = time.perf_counter()
        meta = inspect_spectrogram_session_summary(path)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert meta is not None
        assert meta.kind == "quicksave"
        assert meta.status == "completed"
        assert meta.cleanly_closed is True
        assert meta.point_count == 10001
        assert meta.device_count == 5
        assert meta.parameter_count == 31
        assert meta.window_seconds == pytest.approx(120.0)
        assert meta.duration_s is not None and 115.0 <= meta.duration_s <= 125.0
        assert elapsed_ms < 50.0



