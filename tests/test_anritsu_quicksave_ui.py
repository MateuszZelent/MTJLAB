"""UI and end-to-end regression tests for Anritsu QuickSave and continuous synchronized recording."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from app.devices.anritsu_ms2830a import (
    AdvancedSpectrumSnapshot,
    AnritsuConfigurationSnapshot,
    AnritsuFullConfigurationReadback,
    InstrumentAverageResult,
    InstrumentAverageTarget,
    SignalGeneratorSnapshot,
    SpectrumTrace,
)
from app.devices.anritsu_ms2830a.ui.page import (
    AnritsuPageState,
    _AnritsuSpectrogramWindow,
    _AnritsuSpectrumWindow,
)
from app.devices.anritsu_ms2830a.ui.transient_recorder_dialog import TransientSpectrogramDialog
from app.domain.manual_metadata import (
    DeviceStateSnapshot,
    ManualMetadataValue,
    StationParameterSnapshot,
)
from app.domain.quantities import (
    DIMENSION_CURRENT,
    DIMENSION_FREQUENCY,
    DIMENSION_MAGNETIC_FIELD,
    DIMENSION_VOLTAGE,
)
from app.spectrum.transient_analysis import SpectrogramCapture
from app.storage.spectrogram_session_store import (
    load_continuous_spectrogram_log,
    load_spectrogram_quicksave,
)
from app.ui.design_system import apply_application_theme
from app.ui.shell import MainWindow
from tests.shell_test_isolation import (  # noqa: F401
    isolated_shell_persistence,
    shell_qt_application,
)
from tests.test_main_window import SETTINGS_TEMPLATE


def _process(app: QApplication, rounds: int = 8) -> None:
    for _ in range(rounds):
        app.processEvents()


def _wait_until(app: QApplication, predicate, *, timeout_s: float = 12.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    return bool(predicate())


def _mapped_rect(widget, root) -> QRect:
    return QRect(widget.mapTo(root, QPoint(0, 0)), widget.size())


def _assert_no_overlaps(widgets, root, *, context: str) -> None:
    rects = []
    for w in widgets:
        if not w.isVisibleTo(root):
            continue
        label_fn = getattr(w, "text", None)
        label = w.objectName() or (label_fn() if callable(label_fn) else type(w).__name__)
        rects.append((label, _mapped_rect(w, root)))
    for i in range(len(rects)):
        name_a, rect_a = rects[i]
        assert rect_a.width() > 0 and rect_a.height() > 0, f"Zero geometry for {name_a} in {context}"
        assert root.rect().contains(rect_a), f"{name_a} ({rect_a}) clipped outside {root.rect()} in {context}"
        for j in range(i + 1, len(rects)):
            name_b, rect_b = rects[j]
            inter = rect_a.intersected(rect_b)
            assert inter.width() <= 1 or inter.height() <= 1, (
                f"Overlap in {context}: {name_a} ({rect_a}) vs {name_b} ({rect_b}) -> {inter}"
            )


def _trace(frame_idx: int, *, points: int = 101, peak_hz: float = 1.45e9) -> SpectrumTrace:
    freqs = np.linspace(1.0e9, 2.0e9, points, dtype=np.float64)
    rng = np.random.default_rng(500 + frame_idx)
    powers = -88.0 + rng.normal(0.0, 0.3, size=points)
    powers += 20.0 * np.exp(-0.5 * ((freqs - peak_hz) / 15e6) ** 2)
    return SpectrumTrace(
        frequencies_hz=tuple(freqs.tolist()),
        powers_dbm=tuple(powers.tolist()),
        acquired_at_utc=datetime(2026, 11, 26, 14, 0, 0, tzinfo=UTC) + timedelta(seconds=frame_idx * 10),
        trace_name="TRAC1",
    )


def _multi_device_snapshot(
    page,
    *,
    keithley_current_a: float = 1.0e-3,
    moke_field_t: float = 10.0e-3,
    rigol_freq_hz: float = 100.0e6,
    lakeshore_field_t: float = 10.1e-3,
    sample_target: dict[str, object] | None = None,
) -> StationParameterSnapshot:
    now = datetime.now(UTC)
    anritsu_dev = page.station_state_snapshot()
    keithley_dev = DeviceStateSnapshot(
        device_id="keithley",
        device_label="Keithley 2600A",
        connection_state="verified",
        captured_at_utc=now,
        idn="Keithley Instruments Inc., Model 2602A",
        numeric_values=(
            ManualMetadataValue(
                key="keithley.A.current_a",
                device="Keithley 2600A",
                label="Keithley A · current",
                dimension=DIMENSION_CURRENT,
                unit="A",
                value_si=keithley_current_a,
                recorded_at_utc=now,
            ),
            ManualMetadataValue(
                key="keithley.A.voltage_v",
                device="Keithley 2600A",
                label="Keithley A · voltage",
                dimension=DIMENSION_VOLTAGE,
                unit="V",
                value_si=0.125,
                recorded_at_utc=now,
            ),
        ),
        attributes={"ch_A.output_enabled": True, "ch_A.source_mode": "current"},
    )
    moke_dev = DeviceStateSnapshot(
        device_id="moke_box",
        device_label="MOKE Box",
        connection_state="verified",
        captured_at_utc=now,
        numeric_values=(
            ManualMetadataValue(
                key="moke_box.field_ascending_estimate_t",
                device="MOKE Box",
                label="MOKE · field estimate (asc)",
                dimension=DIMENSION_MAGNETIC_FIELD,
                unit="T",
                value_si=moke_field_t,
                recorded_at_utc=now,
            ),
        ),
        attributes={"coil_polarity": "positive", "calibration_active": True},
    )
    rigol_dev = DeviceStateSnapshot(
        device_id="rigol",
        device_label="Rigol DG1032Z",
        connection_state="verified",
        captured_at_utc=now,
        idn="Rigol Technologies,DG1032Z",
        numeric_values=(
            ManualMetadataValue(
                key="rigol.1.frequency_hz",
                device="Rigol DG1032Z",
                label="Rigol CH1 · frequency",
                dimension=DIMENSION_FREQUENCY,
                unit="Hz",
                value_si=rigol_freq_hz,
                recorded_at_utc=now,
            ),
        ),
        attributes={"ch1.output_enabled": True, "ch1.waveform": "SIN"},
    )
    lakeshore_dev = DeviceStateSnapshot(
        device_id="lakeshore_gaussmeter",
        device_label="Lake Shore 475",
        connection_state="verified",
        captured_at_utc=now,
        idn="LSCI,MODEL475",
        numeric_values=(
            ManualMetadataValue(
                key="lakeshore.field_t",
                device="Lake Shore 475",
                label="Lake Shore · magnetic field",
                dimension=DIMENSION_MAGNETIC_FIELD,
                unit="T",
                value_si=lakeshore_field_t,
                recorded_at_utc=now,
            ),
        ),
        attributes={"mode": "DC", "autorange_enabled": True},
    )
    return StationParameterSnapshot(
        captured_at_utc=now,
        schema_version=1,
        simulation=True,
        sample_target=sample_target or {"sample_id": "MTJ-42", "row": 1, "col": 2},
        operator_context={"operator": "test-user"},
        devices=(anritsu_dev, keithley_dev, moke_dev, rigol_dev, lakeshore_dev),
    )


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_quicksave_and_continuous_log_ui_geometry_after_show(
    shell_qt_application, theme: str  # noqa: F811
) -> None:
    apply_application_theme(shell_qt_application, theme)

    # 1. Floating Spectrum window with docked spectrogram visible (desktop & narrow)
    spec_win = _AnritsuSpectrumWindow(None)
    try:
        spec_win.show()
        spec_win.show_spectrogram.setChecked(True)
        for width, height in ((1280, 820), (900, 620)):
            spec_win.resize(width, height)
            _process(shell_qt_application, 8)
            assert spec_win.isVisible()
            assert spec_win.quicksave_button.isVisibleTo(spec_win)
            assert spec_win.quicksave_button.width() >= 70
            assert spec_win.quicksave_button.height() >= 24
            toolbar_controls = [
                spec_win.start_live,
                spec_win.stop_live,
                spec_win.live_average,
                spec_win.show_live_frame,
                spec_win.stripes,
                spec_win.peak_table,
                spec_win.show_absolute,
                spec_win.show_spectrogram,
                spec_win.quicksave_button,
                spec_win.quicksave_window_span,
                spec_win.tools_toggle,
            ]
            _assert_no_overlaps(
                toolbar_controls,
                spec_win.modal_shell.surface,
                context=f"_AnritsuSpectrumWindow({theme}, {width}x{height})",
            )
            assert spec_win.pin_on_top.isVisibleTo(spec_win)
            assert spec_win.spectrogram_panel.isVisibleTo(spec_win)
            assert spec_win.spectrogram.height() >= 150
    finally:
        spec_win.spectrum.cleanup_plot()
        spec_win.close()
        _process(shell_qt_application, 6)

    # 2. Floating Spectrogram window at desktop and narrow 520x380 invariant
    sgram_win = _AnritsuSpectrogramWindow(None)
    try:
        assert sgram_win.minimumWidth() == 520
        assert sgram_win.minimumHeight() == 380
        presets = [sgram_win.window_span.itemData(i) for i in range(sgram_win.window_span.count())]
        assert presets == [30, 60, 90, 120]
        sgram_win.show()
        for width, height in ((840, 580), (520, 380)):
            sgram_win.resize(width, height)
            _process(shell_qt_application, 8)
            assert sgram_win.isVisible()
            assert sgram_win.quicksave_button.isVisibleTo(sgram_win)
            _assert_no_overlaps(
                [
                    sgram_win.source,
                    sgram_win.window_span,
                    sgram_win.custom_window,
                    sgram_win.apply_custom_window,
                    sgram_win.swap_axes,
                    sgram_win.quicksave_button,
                    sgram_win.reset_view,
                    sgram_win.record_spectrogram,
                ],
                sgram_win.modal_shell.surface,
                context=f"_AnritsuSpectrogramWindow({theme}, {width}x{height})",
            )
            min_plot_h = 200 if height >= 500 else 80
            assert sgram_win.spectrogram.height() >= min_plot_h
    finally:
        sgram_win.close()
        _process(shell_qt_application, 6)

    # 3. TransientSpectrogramDialog at desktop and narrow sizes
    dialog = TransientSpectrogramDialog(None)
    try:
        dialog.show()
        dialog.continuous_station_log.setChecked(True)
        for width, height in ((1240, 780), (920, 640)):
            dialog.resize(width, height)
            _process(shell_qt_application, 8)
            assert dialog.isVisible()
            assert dialog.quicksave_button.isVisibleTo(dialog)
            assert dialog.continuous_station_log.isVisibleTo(dialog)
            _assert_no_overlaps(
                [
                    dialog.target_frames,
                    dialog.acquisition_mode,
                    dialog.skip_duplicates,
                    dialog.swap_axes,
                    dialog.start_button,
                    dialog.stop_button,
                    dialog.import_buffer_button,
                    dialog.load_txt_button,
                    dialog.quicksave_button,
                    dialog.save_bundle_button,
                ],
                dialog.modal_shell.surface,
                context=f"TransientSpectrogramDialog toolbar({theme}, {width}x{height})",
            )
            assert dialog.variant_tabs.height() >= 250
    finally:
        assert dialog.shutdown(timeout_ms=2000)
        dialog.close()
        _process(shell_qt_application, 6)


def test_anritsu_metadata_completeness_emits_auto_advanced_and_sg_fields(
    shell_qt_application,  # noqa: F811
) -> None:
    window = MainWindow(SETTINGS_TEMPLATE, simulation=True)
    try:
        window._navigate_to("anritsu")
        page = window.anritsu_page
        page._device_state_changed("verified")
        page._device_idn = "ANRITSU,MS2830A,6200001,7.03.00"

        full = AnritsuFullConfigurationReadback(
            start_hz=1.0e9,
            stop_hz=3.0e9,
            center_hz=2.0e9,
            span_hz=2.0e9,
            reference_level_dbm=-10.0,
            points=1001,
            rbw_auto=True,
            rbw_hz=30e3,
            vbw_auto=True,
            vbw_mode="VID",
            vbw_hz=30e3,
            sweep_time_auto=True,
            sweep_time_s=0.05,
            attenuation_auto=True,
            attenuation_db=10.0,
            detector="RMS",
            continuous_sweep=True,
            average_count=8,
            instrument_mode="SPECT",
            preamplifier_enabled=True,
            timing_context="normal",
        )
        page._result("read_full_configuration", full)
        page._result(
            "read_advanced_spectrum",
            AdvancedSpectrumSnapshot(
                rbw_auto=True,
                rbw_hz=30e3,
                vbw_mode="auto",
                vbw_hz=30e3,
                detector="RMS",
                attenuation_auto=True,
                attenuation_db=10.0,
                preamplifier_enabled=True,
                sweep_time_auto=True,
                sweep_time_s=0.05,
                instrument_mode="SPECT",
                vbw_filter_mode="VID",
                timing_context="normal",
            ),
        )
        page._result(
            "read_signal_generator",
            SignalGeneratorSnapshot(
                frequency_hz=1.5e9,
                power_dbm=-15.0,
                output_enabled=True,
                instrument_mode="SG",
            ),
        )
        _process(shell_qt_application, 4)

        by_key = {item.key: item for item in page.manual_metadata_values()}
        for required_key in (
            "anritsu.spectrum.start_frequency_hz",
            "anritsu.spectrum.stop_frequency_hz",
            "anritsu.spectrum.center_frequency_hz",
            "anritsu.spectrum.span_hz",
            "anritsu.spectrum.reference_level_dbm",
            "anritsu.spectrum.points_count",
            "anritsu.spectrum.rbw_hz",
            "anritsu.spectrum.vbw_hz",
            "anritsu.spectrum.attenuation_db",
            "anritsu.spectrum.sweep_time_s",
            "anritsu.spectrum.average_count",
            "anritsu.sg.frequency_hz",
            "anritsu.sg.power_dbm",
        ):
            assert required_key in by_key, f"Missing {required_key} in manual_metadata_values()"

        assert by_key["anritsu.spectrum.center_frequency_hz"].value_si == pytest.approx(2.0e9)
        assert by_key["anritsu.spectrum.span_hz"].value_si == pytest.approx(2.0e9)
        assert by_key["anritsu.spectrum.rbw_hz"].value_si == pytest.approx(30e3)
        assert by_key["anritsu.spectrum.attenuation_db"].value_si == pytest.approx(10.0)
        assert by_key["anritsu.spectrum.sweep_time_s"].value_si == pytest.approx(0.05)
        assert by_key["anritsu.spectrum.average_count"].value_si == pytest.approx(8.0)
        assert by_key["anritsu.sg.frequency_hz"].value_si == pytest.approx(1.5e9)
        assert by_key["anritsu.sg.power_dbm"].value_si == pytest.approx(-15.0)

        snap = page.station_state_snapshot()
        assert snap.device_id == "anritsu"
        assert snap.idn == "ANRITSU,MS2830A,6200001,7.03.00"
        assert snap.attributes["detector"] == "RMS"
        assert snap.attributes["rbw_auto"] is True
        assert snap.attributes["preamplifier_enabled"] is True
        assert snap.attributes["sg.output_enabled"] is True
        assert snap.attributes["spectrogram_window_s"] == pytest.approx(page._spectrogram_window_seconds)
        roundtrip = DeviceStateSnapshot.from_dict(snap.to_dict())
        assert roundtrip.to_dict() == snap.to_dict()
    finally:
        assert window.close()
        _process(shell_qt_application, 6)


def test_quicksave_from_floating_windows_saves_full_rolling_buffer_and_all_device_metadata(
    shell_qt_application, tmp_path: Path  # noqa: F811
) -> None:
    window = MainWindow(SETTINGS_TEMPLATE, simulation=True)
    try:
        window.show()
        window.resize(1360, 860)
        window._navigate_to("anritsu")
        page = window.anritsu_page
        page._device_state_changed("verified")

        sample_dir = tmp_path / "MTJ-42" / "devices" / "R1C2" / "measurements" / "single_measurements" / "Anritsu_MS2830A"
        sample_target = {"sample_id": "MTJ-42", "row": 1, "col": 2}
        page.set_sample_measurement_context(sample_dir, sample_target)
        page.set_station_snapshot_provider(
            lambda: _multi_device_snapshot(page, sample_target=sample_target)
        )
        page._result("read_configuration", AnritsuConfigurationSnapshot(1.0e9, 2.0e9, -5.0, 101, "SPECT"))

        # Empty state handling: clicking QuickSave does NOT crash or create files
        page._open_spectrogram_window()
        page._open_spectrum_window()
        _process(shell_qt_application, 6)
        spec_win = page._spectrum_window
        sgram_win = page._spectrogram_window
        assert spec_win is not None and sgram_win is not None

        sgram_win.quicksave_button.click()
        _process(shell_qt_application, 4)
        assert "nothing to quicksave" in sgram_win.quicksave_status.text().lower()
        assert not sample_dir.exists()

        # Populate a 120 s rolling spectrogram buffer + active reference + current trace
        page._apply_custom_spectrogram_window("120 s")
        traces = [_trace(i, peak_hz=1.35e9 + i * 25e6) for i in range(10)]
        for idx, tr in enumerate(traces):
            page._spectrogram_buffer.append(tr, now=1000.0 + idx * 12.0)
        page._latest_trace = traces[-1]
        ref_trace = _trace(99, peak_hz=1.10e9)
        page._set_reference(page._build_reference(ref_trace, kind="averaged", count=16))
        page._refresh_spectrum_display()
        page._refresh_spectrogram_display()
        _process(shell_qt_application, 6)

        # 1. QuickSave from floating Spectrogram window
        sgram_win.quicksave_button.click()
        assert _wait_until(
            shell_qt_application,
            lambda: not page._quicksave_busy and page._last_quicksave_result is not None,
        ), f"QuickSave did not succeed: {sgram_win.quicksave_status.text()}"
        res1 = page._last_quicksave_result
        assert res1 is not None
        assert res1.hdf5_path.parent == sample_dir
        assert res1.hdf5_path.exists()
        assert res1.metadata_json_path.exists()
        assert res1.png_path is not None and res1.png_path.exists()
        assert not QImage(str(res1.png_path)).isNull()
        assert res1.hdf5_path.name in sgram_win.quicksave_status.text()

        # Verify Live refresh does NOT wipe QuickSave confirmation text
        page._refresh_spectrogram_display()
        _process(shell_qt_application, 4)
        assert res1.hdf5_path.name in sgram_win.quicksave_status.text()

        # Reload HDF5 and verify full rolling buffer + traces + all 5 devices
        loaded = load_spectrogram_quicksave(res1.hdf5_path)
        assert loaded.capture.frame_count == 10
        assert loaded.capture.point_count == 101
        assert len(loaded.capture.acquired_at_utc) == 10
        expected_matrix = np.vstack([np.asarray(t.powers_dbm, dtype=np.float64) for t in traces])
        assert np.allclose(loaded.capture.powers_dbm, expected_matrix)
        assert loaded.capture.timestamps_s[-1] == pytest.approx(108.0)
        assert loaded.current_trace is not None
        assert loaded.reference is not None
        dev_ids = set(loaded.station.device_map().keys())
        assert {"anritsu", "keithley", "moke_box", "rigol", "lakeshore_gaussmeter"}.issubset(dev_ids)
        flat = loaded.station.flat_parameters()
        assert flat["keithley.A.current_a"] == pytest.approx(1.0e-3)
        assert flat["moke_box.field_ascending_estimate_t"] == pytest.approx(10.0e-3)
        assert flat["rigol.1.frequency_hz"] == pytest.approx(100.0e6)
        assert flat["lakeshore.field_t"] == pytest.approx(10.1e-3)
        assert loaded.station.sample_target["sample_id"] == "MTJ-42"

        # 2. QuickSave from floating Spectrum window
        page._last_quicksave_result = None
        spec_win.quicksave_button.click()
        assert _wait_until(
            shell_qt_application,
            lambda: not page._quicksave_busy and page._last_quicksave_result is not None,
        )
        res2 = page._last_quicksave_result
        assert res2 is not None and res2.hdf5_path.parent == sample_dir
        assert res2.hdf5_path != res1.hdf5_path
        assert res2.hdf5_path.name in spec_win.quicksave_status.text()

        # 3. Safe failure handling: worker error re-enables QuickSave cleanly
        with patch(
            "app.storage.spectrogram_session_store.save_spectrogram_quicksave",
            side_effect=OSError("disk full"),
        ):
            spec_win.quicksave_button.click()
            assert _wait_until(shell_qt_application, lambda: not page._quicksave_busy)
        assert spec_win.quicksave_button.isEnabled()
        assert "failed" in spec_win.quicksave_status.text().lower()
        assert "disk full" in spec_win.quicksave_status.text().lower()

        # 4. 1-frame fallback when spectrogram buffer is empty and reference_operation is ratio_linear
        page._spectrogram_buffer.clear()
        ratio_idx = page.reference_operation.findData("ratio_linear")
        if ratio_idx >= 0:
            page.reference_operation.setCurrentIndex(ratio_idx)
        page._last_quicksave_result = None
        spec_win.quicksave_button.click()
        assert _wait_until(
            shell_qt_application,
            lambda: not page._quicksave_busy and page._last_quicksave_result is not None,
        )
        loaded_single = load_spectrogram_quicksave(page._last_quicksave_result.hdf5_path)
        assert loaded_single.capture.frame_count == 1
        assert loaded_single.reference_mode == "none"

        # 5. Fallback to output_directory when active sample target is cleared
        fallback_dir = tmp_path / "fallback_output_dir"
        page._station_settings.storage["output_directory"] = str(fallback_dir)
        page.set_sample_measurement_context(None, {})
        page._last_quicksave_result = None
        page.analysis_tabs.setCurrentIndex(1)
        _process(shell_qt_application, 6)
        assert window.navigation_routes["anritsu"].scroll_area.horizontalScrollBar().maximum() == 0
        page.spectrogram_quicksave_button.click()
        assert _wait_until(
            shell_qt_application,
            lambda: not page._quicksave_busy and page._last_quicksave_result is not None,
        )
        assert page._last_quicksave_result is not None
        assert page._last_quicksave_result.hdf5_path.parent == fallback_dir
    finally:
        assert window.close()
        _process(shell_qt_application, 8)


def test_mainwindow_default_wiring_quicksave_captures_all_five_station_devices(
    shell_qt_application, tmp_path: Path  # noqa: F811
) -> None:
    window = MainWindow(SETTINGS_TEMPLATE, simulation=True)
    try:
        window.show()
        window.resize(1360, 860)
        window._navigate_to("anritsu")
        page = window.anritsu_page
        page._device_state_changed("verified")
        sample_dir = tmp_path / "sample_default_wiring"
        page.set_sample_measurement_context(sample_dir, {"sample_id": "MTJ-LIVE", "row": 0, "col": 0})
        page._result("read_configuration", AnritsuConfigurationSnapshot(1.0e9, 2.0e9, -5.0, 101, "SPECT"))
        for idx in range(4):
            page._spectrogram_buffer.append(_trace(idx), now=2000.0 + idx * 5.0)
        page._latest_trace = _trace(3)
        page._open_spectrogram_window()
        _process(shell_qt_application, 6)

        assert page._spectrogram_window is not None
        page._spectrogram_window.quicksave_button.click()
        assert _wait_until(
            shell_qt_application,
            lambda: not page._quicksave_busy and page._last_quicksave_result is not None,
        )
        loaded = load_spectrogram_quicksave(page._last_quicksave_result.hdf5_path)
        assert loaded.capture.frame_count == 4
        device_ids = set(loaded.station.device_map().keys())
        assert {"anritsu", "keithley", "moke_box", "rigol", "lakeshore_gaussmeter"}.issubset(device_ids)
    finally:
        assert window.close()
        _process(shell_qt_application, 8)


def test_continuous_synchronized_recording_tracks_mid_run_changes_and_survives_early_stop(
    shell_qt_application, tmp_path: Path  # noqa: F811
) -> None:
    window = MainWindow(SETTINGS_TEMPLATE, simulation=True)
    try:
        window.show()
        window.resize(1360, 860)
        window._navigate_to("anritsu")
        page = window.anritsu_page
        page._device_state_changed("verified")
        page._result("read_configuration", AnritsuConfigurationSnapshot(1.0e9, 2.0e9, 0.0, 101, "SPECT"))

        sample_dir = tmp_path / "MTJ-99" / "devices" / "R2C3" / "measurements" / "single_measurements" / "Anritsu_MS2830A"
        sample_target = {"sample_id": "MTJ-99", "row": 2, "col": 3}
        page.set_sample_measurement_context(sample_dir, sample_target)

        live_state = {
            "keithley_current_a": 1.0e-3,
            "moke_field_t": 10.0e-3,
            "rigol_freq_hz": 100.0e6,
            "lakeshore_field_t": 10.1e-3,
        }
        page.set_station_snapshot_provider(
            lambda: _multi_device_snapshot(
                page,
                sample_target=sample_target,
                **live_state,
            )
        )

        calls: list[tuple[str, object]] = []
        original_call = page._controller.call
        page._controller.call = lambda op, *args: calls.append((op, args[0] if args else None))

        page._open_transient_spectrogram_dialog()
        _process(shell_qt_application, 6)
        dialog = page._transient_spectrogram_dialog
        assert dialog is not None and dialog.isVisible()

        # Enable continuous synchronized station log and start a 20-frame run
        dialog.continuous_station_log.setChecked(True)
        dialog.target_frames.setValue(20)
        dialog.skip_duplicates.setChecked(False)
        dialog.start_button.click()
        _process(shell_qt_application, 4)

        assert page._page_state == AnritsuPageState.RECORDING_SPECTROGRAM
        assert not dialog.continuous_station_log.isEnabled()
        assert page._continuous_log_active
        assert dialog.active_continuous_log_path is not None
        assert dialog.active_continuous_log_path.parent == sample_dir

        page._result("start_live", AnritsuConfigurationSnapshot(1.0e9, 2.0e9, 0.0, 101, "SPECT"))
        _process(shell_qt_application, 3)

        # Feed frames 0..3 with initial device settings
        for i in range(4):
            page._result("fetch_current_trace_fast", _trace(i, peak_hz=1.35e9))
            _process(shell_qt_application, 2)

        # Mutate ALL external device settings mid-run before frames 4..7!
        live_state["keithley_current_a"] = 2.5e-3
        live_state["moke_field_t"] = 25.0e-3
        live_state["rigol_freq_hz"] = 250.0e6
        live_state["lakeshore_field_t"] = 24.9e-3
        for i in range(4, 8):
            page._result("fetch_current_trace_fast", _trace(i, peak_hz=1.65e9))
            _process(shell_qt_application, 2)

        # Wait until live frame-committed counter reflects all 8 frames (not off-by-one 7)
        assert _wait_until(
            shell_qt_application,
            lambda: page._continuous_log_committed_frames == 8,
            timeout_s=10.0,
        ), f"Expected 8 committed frames, got {page._continuous_log_committed_frames}"
        assert "8 synced frames" in dialog.continuous_log_status.text()

        # Early stop after 8 of 20 frames
        dialog.stop_button.click()
        page._result("stop_live", None)
        assert _wait_until(
            shell_qt_application,
            lambda: (
                not page._continuous_log_controller.is_busy
                and page._last_continuous_log_result is not None
                and dialog.current_report is not None
            ),
            timeout_s=12.0,
        ), f"Continuous log failed/hung: {dialog.continuous_log_status.text()}"
        assert page._page_state == AnritsuPageState.IDLE
        assert dialog.continuous_station_log.isEnabled()

        log_path = dialog.active_continuous_log_path
        assert log_path is not None and log_path.exists()
        assert log_path.parent == sample_dir

        # Reload continuous HDF5 log and verify every frame & synchronized mid-run parameter transition!
        loaded_log = load_continuous_spectrogram_log(log_path)
        assert loaded_log.status == "aborted"
        assert loaded_log.cleanly_closed is True
        assert loaded_log.capture.frame_count == 8
        assert loaded_log.capture.point_count == 101
        assert len(loaded_log.frame_snapshots) == 8

        k_series = loaded_log.parameter_series["keithley.A.current_a"]
        m_series = loaded_log.parameter_series["moke_box.field_ascending_estimate_t"]
        r_series = loaded_log.parameter_series["rigol.1.frequency_hz"]
        l_series = loaded_log.parameter_series["lakeshore.field_t"]

        assert np.allclose(k_series.values_si[:4], 1.0e-3)
        assert np.allclose(k_series.values_si[4:], 2.5e-3)
        assert np.allclose(m_series.values_si[:4], 10.0e-3)
        assert np.allclose(m_series.values_si[4:], 25.0e-3)
        assert np.allclose(r_series.values_si[:4], 100.0e6)
        assert np.allclose(r_series.values_si[4:], 250.0e6)
        assert np.allclose(l_series.values_si[:4], 10.1e-3)
        assert np.allclose(l_series.values_si[4:], 24.9e-3)

        # QuickSave directly from TransientSpectrogramDialog also saves current capture + metadata
        page._last_quicksave_result = None
        dialog.quicksave_button.click()
        assert _wait_until(
            shell_qt_application,
            lambda: not page._quicksave_busy and page._last_quicksave_result is not None,
        )
        qs_loaded = load_spectrogram_quicksave(page._last_quicksave_result.hdf5_path)
        assert qs_loaded.capture.frame_count == 8
        assert qs_loaded.station.sample_target["sample_id"] == "MTJ-99"

        # Also test full completion -> status == "completed"
        dialog.target_frames.setValue(10)
        page._last_continuous_log_result = None
        dialog.start_button.click()
        _process(shell_qt_application, 3)
        page._result("start_live", AnritsuConfigurationSnapshot(1.0e9, 2.0e9, 0.0, 101, "SPECT"))
        for i in range(10):
            page._result("fetch_current_trace_fast", _trace(i + 20, peak_hz=1.5e9))
            _process(shell_qt_application, 2)
        page._result("stop_live", None)
        assert _wait_until(
            shell_qt_application,
            lambda: (
                not page._continuous_log_controller.is_busy
                and page._last_continuous_log_result is not None
            ),
            timeout_s=12.0,
        ), f"Completed continuous log failed: {dialog.continuous_log_status.text()}"
        completed_path = dialog.active_continuous_log_path
        assert completed_path is not None and completed_path != log_path
        completed_log = load_continuous_spectrogram_log(completed_path)
        assert completed_log.status == "completed"
        assert completed_log.cleanly_closed is True
        assert completed_log.capture.frame_count == 10

        # Also test closing MainWindow mid-recording flushes and cleanly closes the continuous log
        dialog.target_frames.setValue(25)
        page._last_continuous_log_result = None
        dialog.start_button.click()
        _process(shell_qt_application, 3)
        page._result("start_live", AnritsuConfigurationSnapshot(1.0e9, 2.0e9, 0.0, 101, "SPECT"))
        for i in range(3):
            page._result("fetch_current_trace_fast", _trace(i + 40, peak_hz=1.6e9))
            _process(shell_qt_application, 2)
        assert _wait_until(
            shell_qt_application,
            lambda: page._continuous_log_committed_frames == 3,
            timeout_s=10.0,
        )
        midrun_close_path = dialog.active_continuous_log_path
        assert midrun_close_path is not None

        page._controller.call = original_call
    finally:
        assert window.close()
        _process(shell_qt_application, 8)

    midrun_log = load_continuous_spectrogram_log(midrun_close_path)
    assert midrun_log.status == "aborted"
    assert midrun_log.cleanly_closed is True
    assert midrun_log.capture is not None
    assert midrun_log.capture.frame_count == 3


def test_standalone_transient_dialog_quicksave_works_without_anritsu_page(
    shell_qt_application, tmp_path: Path  # noqa: F811
) -> None:
    dialog = TransientSpectrogramDialog(None, default_directory=tmp_path)
    try:
        dialog.show()
        _process(shell_qt_application, 6)

        # Empty capture -> warning, no file written
        dialog.quicksave_button.click()
        _process(shell_qt_application, 4)
        assert "no spectrogram capture" in dialog.status_label.text().lower()
        assert list(tmp_path.glob("*.h5")) == []

        traces = [_trace(i) for i in range(5)]
        capture = SpectrogramCapture(
            frequencies_hz=np.asarray(traces[0].frequencies_hz, dtype=np.float64),
            timestamps_s=np.arange(len(traces), dtype=np.float64) * 0.1,
            powers_dbm=np.vstack([np.asarray(t.powers_dbm, dtype=np.float64) for t in traces]),
            acquired_at_utc=tuple(t.acquired_at_utc for t in traces),
            source_label="STANDALONE",
        )
        dialog.load_capture(capture)
        assert _wait_until(shell_qt_application, lambda: dialog.current_report is not None)

        dialog.quicksave_button.click()
        assert _wait_until(
            shell_qt_application,
            lambda: not dialog._quicksave_busy and dialog.last_quicksave_path is not None,
        )
        assert dialog.last_quicksave_path is not None
        assert dialog.last_quicksave_path.exists()
        loaded = load_spectrogram_quicksave(dialog.last_quicksave_path)
        assert loaded.capture.frame_count == 5
    finally:
        assert dialog.shutdown(timeout_ms=2000)
        dialog.close()
        _process(shell_qt_application, 6)


def test_mainwindow_close_respects_quicksave_shutdown_guard_and_escaped_button_text(
    shell_qt_application, tmp_path: Path  # noqa: F811
) -> None:
    from app.storage.spectrogram_session_store import save_spectrogram_quicksave as real_quicksave

    window = MainWindow(SETTINGS_TEMPLATE, simulation=True)
    started = threading.Event()
    release = threading.Event()

    def _blocking_quicksave(request):
        started.set()
        assert release.wait(timeout=10.0)
        return real_quicksave(request)

    try:
        window.show()
        window.resize(1360, 860)
        window._navigate_to("anritsu")
        page = window.anritsu_page
        page._device_state_changed("verified")
        page.set_sample_measurement_context(tmp_path / "quicksave_close_guard", {"sample_id": "MTJ-GUARD"})
        page._latest_trace = _trace(0)
        page._spectrogram_buffer.append(_trace(0), now=100.0)

        # Verify recording dialog button escapes literal '&' for Qt mnemonics
        _ = page.recording_dialog
        assert "&&" in page.open_transient_from_recording.text()
        assert "& " not in page.open_transient_from_recording.text().replace("&&", "")

        # While QuickSave is actively running, MainWindow.close() must defer instead of bypassing I/O
        with patch(
            "app.storage.spectrogram_session_store.save_spectrogram_quicksave",
            side_effect=_blocking_quicksave,
        ):
            page._trigger_quicksave(source_window="spectrogram_tab")
            assert started.wait(timeout=5.0)
            assert page._quicksave_busy is True
            assert page.prepare_manual_archive_shutdown() is False
            assert window.close() is False
            release.set()
            assert _wait_until(
                shell_qt_application,
                lambda: not page._quicksave_busy and page._last_quicksave_result is not None,
                timeout_s=10.0,
            )

        assert page.prepare_manual_archive_shutdown() is True
        assert page._last_quicksave_result is not None
        assert page._last_quicksave_result.hdf5_path.exists()
    finally:
        release.set()
        assert window.close()
        _process(shell_qt_application, 8)


def test_floating_window_dialogs_match_topmost_z_order_for_record_peaks_and_tools(
    shell_qt_application,  # noqa: F811
) -> None:
    window = MainWindow(SETTINGS_TEMPLATE, simulation=True)
    try:
        window.show()
        window.resize(1360, 860)
        window._navigate_to("anritsu")
        page = window.anritsu_page
        page._device_state_changed("verified")
        page._latest_trace = _trace(0)
        page._refresh_spectrum_display()
        _process(shell_qt_application, 6)

        # Opening TransientSpectrogramDialog from the main page (no topmost floating window open)
        # keeps it non-topmost unless the user pins it.
        page._open_transient_spectrogram_dialog()
        _process(shell_qt_application, 6)
        dialog = page._transient_spectrogram_dialog
        assert dialog is not None and dialog.isVisible()
        assert not bool(dialog.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        assert not dialog.pin_on_top.isChecked()

        # Open floating Spectrum window (pinned on top by default) and launch Record N frames…
        page._open_spectrum_window()
        _process(shell_qt_application, 6)
        spec_win = page._spectrum_window
        assert spec_win is not None and spec_win.isVisible()
        assert bool(spec_win.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        assert spec_win.pin_on_top.isChecked()

        spec_win.show_spectrogram.setChecked(True)
        _process(shell_qt_application, 4)
        spec_win.record_spectrogram.click()
        _process(shell_qt_application, 6)
        dialog = page._transient_spectrogram_dialog
        assert dialog is not None and dialog.isVisible()
        assert bool(dialog.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        assert dialog.pin_on_top.isChecked()

        # Peak Table, Live Average, and Stripe Setup launched from floating Spectrum also stay on top
        spec_win.peak_table.click()
        _process(shell_qt_application, 4)
        assert page._peak_table_dialog is not None and page._peak_table_dialog.isVisible()
        assert bool(page._peak_table_dialog.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)

        spec_win.live_average.click()
        _process(shell_qt_application, 4)
        assert page.live_average_dialog.isVisible()
        assert bool(page.live_average_dialog.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)

        spec_win.stripes.settings.click()
        _process(shell_qt_application, 4)
        assert page.stripe_dialog.isVisible()
        assert bool(page.stripe_dialog.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)

        # Unpinning floating Spectrum window clears its topmost flag cleanly
        spec_win.pin_on_top.click()
        _process(shell_qt_application, 4)
        assert not bool(spec_win.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        spec_win.close()
        _process(shell_qt_application, 4)

        # Launching Record N frames & analyze… from floating Spectrogram also raises dialog topmost
        page._open_spectrogram_window()
        _process(shell_qt_application, 6)
        sgram_win = page._spectrogram_window
        assert sgram_win is not None and sgram_win.isVisible()
        assert bool(sgram_win.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        dialog.close()
        _process(shell_qt_application, 4)

        sgram_win.record_spectrogram.click()
        _process(shell_qt_application, 6)
        dialog2 = page._transient_spectrogram_dialog
        assert dialog2 is not None and dialog2.isVisible()
        assert bool(dialog2.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        assert dialog2.pin_on_top.isChecked()
    finally:
        assert window.close()
        _process(shell_qt_application, 8)


def test_transient_recording_reschedules_on_synchronized_none_poll_and_completes_n_frames(
    shell_qt_application, tmp_path: Path  # noqa: F811
) -> None:
    window = MainWindow(SETTINGS_TEMPLATE, simulation=True)
    try:
        window.show()
        window.resize(1360, 860)
        window._navigate_to("anritsu")
        page = window.anritsu_page
        page._device_state_changed("verified")
        page.refresh.setValue(10)
        sample_dir = tmp_path / "sync_poll_test"
        page.set_sample_measurement_context(sample_dir, {"sample_id": "MTJ-SYNC"})
        page.set_station_snapshot_provider(
            lambda: _multi_device_snapshot(page, sample_target={"sample_id": "MTJ-SYNC"})
        )

        calls: list[tuple[str, object]] = []
        original_call = page._controller.call
        page._controller.call = lambda op, *args: calls.append((op, args[0] if args else None))

        page._open_transient_spectrogram_dialog()
        _process(shell_qt_application, 4)
        dialog = page._transient_spectrogram_dialog
        assert dialog is not None

        dialog.target_frames.setValue(10)
        dialog.skip_duplicates.setChecked(False)
        dialog.continuous_station_log.setChecked(True)
        dialog.start_button.click()
        _process(shell_qt_application, 4)

        # Simulate Trigger/Gate synchronized Live starting
        page._result(
            "start_live",
            AnritsuConfigurationSnapshot(1.0e9, 2.0e9, 0.0, 101, "SPECT", synchronized=True),
        )
        _process(shell_qt_application, 4)
        assert calls[-1][0] == "poll_synchronized_live"
        assert page._fetch_pending is True

        # Repeated None polls must NOT deadlock — each must reschedule poll_synchronized_live
        for _ in range(3):
            before = sum(1 for op, _ in calls if op == "poll_synchronized_live")
            page._result("poll_synchronized_live", None)
            assert page._fetch_pending is False
            assert _wait_until(
                shell_qt_application,
                lambda b=before: sum(1 for op, _ in calls if op == "poll_synchronized_live") > b,
                timeout_s=3.0,
            ), "poll_synchronized_live=None stalled transient recording!"
            assert "trigger/gate" in dialog.status_label.text().lower()

        # Also verify transient -999 sentinel retries cleanly instead of aborting
        before_retry = sum(1 for op, _ in calls if op == "poll_synchronized_live")
        page._error("poll_synchronized_live", "Trace contained -999.0 unmeasured/error sentinel values")
        assert _wait_until(
            shell_qt_application,
            lambda: sum(1 for op, _ in calls if op == "poll_synchronized_live") > before_retry,
            timeout_s=3.0,
        ), "-999 sentinel stalled synchronized transient recording!"

        # Feed 10 frames and verify completion + continuous log closure
        for i in range(10):
            page._result("poll_synchronized_live", _trace(i, peak_hz=1.4e9 + i * 10e6))
            _process(shell_qt_application, 2)

        assert any(op == "stop_live" for op, _ in calls)
        page._result("stop_live", None)
        assert _wait_until(
            shell_qt_application,
            lambda: (
                dialog.current_report is not None
                and not page._continuous_log_controller.is_busy
                and page._last_continuous_log_result is not None
            ),
            timeout_s=12.0,
        )
        assert dialog.current_report is not None
        assert dialog.current_report.capture.frame_count == 10
        assert dialog.active_continuous_log_path is not None
        loaded = load_continuous_spectrogram_log(dialog.active_continuous_log_path)
        assert loaded.status == "completed"
        assert loaded.capture.frame_count == 10

        page._controller.call = original_call
    finally:
        assert window.close()
        _process(shell_qt_application, 8)


def test_transient_recording_does_not_drop_frames_when_instrument_live_average_was_active(
    shell_qt_application,  # noqa: F811
) -> None:
    window = MainWindow(SETTINGS_TEMPLATE, simulation=True)
    try:
        window.show()
        window.resize(1360, 860)
        window._navigate_to("anritsu")
        page = window.anritsu_page
        page._device_state_changed("verified")
        page.refresh.setValue(10)

        calls: list[tuple[str, object]] = []
        original_call = page._controller.call
        page._controller.call = lambda op, *args: calls.append((op, args[0] if args else None))

        # 1. Start Live with hardware instrument averaging in-flight (_fetch_pending=True)
        page._set_page_state(AnritsuPageState.LIVE)
        page._timer.start(10)
        page._instrument_live_target = InstrumentAverageTarget(frame_count=8)
        page._fetch_pending = True

        page._open_transient_spectrogram_dialog()
        _process(shell_qt_application, 4)
        dialog = page._transient_spectrogram_dialog
        assert dialog is not None
        dialog.target_frames.setValue(10)
        dialog.skip_duplicates.setChecked(False)
        dialog.start_button.click()
        _process(shell_qt_application, 4)

        assert page._transient_recording_active is True
        assert page._pending_fetch_discard == "cancelled_average"

        # Returning the cancelled instrument_average_live must kick off transient frame fetches!
        page._result(
            "instrument_average_live",
            InstrumentAverageResult(trace=_trace(99), count=8, nominal_sweep_time_s=0.05),
        )
        assert _wait_until(
            shell_qt_application,
            lambda: any(op == "fetch_current_trace_fast" for op, _ in calls),
            timeout_s=3.0,
        ), "Cancelled instrument_average_live deadlocked transient recording!"

        # 2. Even if _instrument_live_target is non-None during _result, transient recording must NOT drop frames
        page._instrument_live_target = InstrumentAverageTarget(frame_count=4)
        for i in range(10):
            page._result("fetch_current_trace_fast", _trace(i, peak_hz=1.45e9))
            _process(shell_qt_application, 2)

        assert _wait_until(
            shell_qt_application,
            lambda: dialog.current_report is not None and not page._transient_recording_active,
            timeout_s=10.0,
        )
        assert dialog.current_report is not None
        assert dialog.current_report.capture.frame_count == 10
        assert page._page_state == AnritsuPageState.LIVE

        page._controller.call = original_call
    finally:
        assert window.close()
        _process(shell_qt_application, 8)


def test_quicksave_button_window_selector_tooltip_and_toast_reflect_rolling_buffer(
    shell_qt_application, tmp_path: Path  # noqa: F811
) -> None:
    window = MainWindow(SETTINGS_TEMPLATE, simulation=True)
    try:
        window.show()
        window.resize(1360, 860)
        window._navigate_to("anritsu")
        page = window.anritsu_page
        page._device_state_changed("verified")
        sample_dir = tmp_path / "quicksave_ux_clarity"
        page.set_sample_measurement_context(sample_dir, {"sample_id": "MTJ-UX"})
        page.set_station_snapshot_provider(
            lambda: _multi_device_snapshot(page, sample_target={"sample_id": "MTJ-UX"})
        )

        page._open_spectrum_window()
        page._open_spectrogram_window()
        _process(shell_qt_application, 6)
        spec_win = page._spectrum_window
        sgram_win = page._spectrogram_window
        assert spec_win is not None and sgram_win is not None

        # Before buffering frames, button & tooltip show active 30 s rolling window clearly
        assert spec_win.spectrogram_panel.isHidden()
        assert spec_win.quicksave_window_span.isVisibleTo(spec_win)
        assert spec_win.quicksave_button.text() == "QuickSave (30 s)"
        assert sgram_win.quicksave_button.text() == "QuickSave (30 s)"
        assert "rolling live spectrogram buffer" in spec_win.quicksave_button.toolTip().lower()
        assert "1 trace" in spec_win.quicksave_button.toolTip().lower()

        # Operator can change rolling window right from floating Spectrum toolbar WITHOUT opening spectrogram pane!
        idx_120 = spec_win.quicksave_window_span.findData(120)
        assert idx_120 >= 0
        spec_win.quicksave_window_span.setCurrentIndex(idx_120)
        _process(shell_qt_application, 4)
        assert page._spectrogram_window_seconds == 120.0
        assert spec_win.spectrogram_panel.isHidden()
        assert spec_win.quicksave_button.text() == "QuickSave (120 s)"
        assert sgram_win.quicksave_button.text() == "QuickSave (120 s)"

        # Populate rolling buffer -> button updates live even while docked spectrogram stays collapsed
        for idx in range(10):
            page._spectrogram_buffer.append(_trace(idx), now=1000.0 + idx * 12.0)
        page._latest_trace = _trace(9)
        page._refresh_spectrogram_display()
        _process(shell_qt_application, 4)

        assert spec_win.quicksave_button.text() == "QuickSave (120 s · 10 fr)"
        assert sgram_win.quicksave_button.text() == "QuickSave (120 s · 10 fr)"
        assert "108 s" in spec_win.quicksave_button.toolTip()
        assert "120 s" in spec_win.quicksave_button.toolTip()

        # Clicking QuickSave shows clear Fluent NotificationBanner toast + status with span & restores live label
        spec_win.quicksave_button.click()
        assert _wait_until(
            shell_qt_application,
            lambda: not page._quicksave_busy and page._last_quicksave_result is not None,
            timeout_s=10.0,
        )
        res = page._last_quicksave_result
        assert res is not None
        assert spec_win.quicksave_button.text() == "QuickSave (120 s · 10 fr)"
        assert res.hdf5_path.name in spec_win.quicksave_status.text()
        assert "108 s" in spec_win.quicksave_status.text()
        assert "120 s" in spec_win.quicksave_status.text()
        assert spec_win.banner.last_severity == "success"
        assert res.hdf5_path.name in spec_win.banner.last_message
        toast_bar = getattr(spec_win.banner, "_active_bar", None)
        assert toast_bar is not None and toast_bar.isVisible()
        assert spec_win.rect().contains(toast_bar.geometry())
        toast_content = getattr(toast_bar, "contentLabel", None)
        assert toast_content is not None
        assert toast_content.text().endswith(".h5"), f"Toast filename clipped: {toast_content.text()!r}"
        for toolbar_ctrl in (
            spec_win.peak_table,
            spec_win.show_spectrogram,
            spec_win.quicksave_button,
            spec_win.quicksave_window_span,
            spec_win.close_button,
        ):
            ctrl_rect = _mapped_rect(toolbar_ctrl, spec_win)
            assert not toast_bar.geometry().intersects(ctrl_rect), (
                f"Toast {toast_bar.geometry()} overlaps {toolbar_ctrl.text()!r} ({ctrl_rect})"
            )

        # Also check toast on failure inside floating Spectrogram window
        with patch(
            "app.storage.spectrogram_session_store.save_spectrogram_quicksave",
            side_effect=OSError("no space left"),
        ):
            sgram_win.quicksave_button.click()
            assert _wait_until(shell_qt_application, lambda: not page._quicksave_busy, timeout_s=10.0)
        assert sgram_win.banner.last_severity == "error"
        assert "no space left" in sgram_win.banner.last_message.lower()
        assert sgram_win.quicksave_button.text() == "QuickSave (120 s · 10 fr)"

        # Selecting "Custom…" in quicksave_window_span reveals the docked custom duration editor
        idx_custom = spec_win.quicksave_window_span.findData("custom")
        assert idx_custom >= 0
        spec_win.quicksave_window_span.setCurrentIndex(idx_custom)
        _process(shell_qt_application, 4)
        assert spec_win.show_spectrogram.isChecked()
        assert spec_win.spectrogram_panel.isVisibleTo(spec_win)
    finally:
        assert window.close()
        _process(shell_qt_application, 8)
