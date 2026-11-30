"""TDD UI and integration tests for Anritsu continuous N-frame transient spectrogram recording."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QImage, QWheelEvent
from PySide6.QtWidgets import QApplication

from app.devices.anritsu_ms2830a import AnritsuConfigurationSnapshot, SpectrumTrace
from app.devices.anritsu_ms2830a.ui.page import AnritsuPageState
from app.devices.anritsu_ms2830a.ui.transient_recorder_dialog import TransientSpectrogramDialog
from app.spectrum.transient_analysis import SpectrogramCapture
from app.ui.shell import MainWindow
from tests.shell_test_isolation import (  # noqa: F401
    isolated_shell_persistence,
    shell_qt_application,
)
from tests.test_main_window import SETTINGS_TEMPLATE


def _process(app: QApplication, rounds: int = 8) -> None:
    for _ in range(rounds):
        app.processEvents()


def _wait_until(app: QApplication, predicate, *, timeout_s: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    return bool(predicate())


def _ac_trace(frame_idx: int, *, period: int = 4, points: int = 101) -> SpectrumTrace:
    freqs = np.linspace(1.0e9, 2.0e9, points, dtype=np.float64)
    rng = np.random.default_rng(1000 + frame_idx)
    powers = -90.0 + rng.normal(0.0, 0.5, size=points)
    if frame_idx % period == 0:
        powers += 18.0 * np.exp(-0.5 * ((freqs - 1.35e9) / 18e6) ** 2)
    elif frame_idx % period == 2:
        powers += 15.0 * np.exp(-0.5 * ((freqs - 1.70e9) / 18e6) ** 2)
    return SpectrumTrace(
        frequencies_hz=tuple(freqs.tolist()),
        powers_dbm=tuple(powers.tolist()),
        acquired_at_utc=datetime(2026, 11, 26, 11, 0, 0, tzinfo=UTC) + timedelta(milliseconds=50 * frame_idx),
        trace_name="TRAC1",
    )


def test_transient_dialog_renders_all_variants_and_exports_txt_png_at_desktop_and_narrow_sizes(
    shell_qt_application, tmp_path: Path  # noqa: F811
) -> None:
    dialog = TransientSpectrogramDialog(None)
    try:
        dialog.show()
        dialog.resize(1240, 780)
        _process(shell_qt_application, 10)
        assert dialog.isVisible()
        assert dialog.variant_tabs.width() >= 500
        assert dialog.variant_tabs.height() >= 350

        # Narrow size must remain usable with non-zero geometry
        dialog.resize(920, 640)
        _process(shell_qt_application, 8)
        assert dialog.variant_tabs.width() >= 350
        assert dialog.variant_tabs.height() >= 250

        # Feed synthetic N-frame capture and verify background analysis completes cleanly
        traces = [_ac_trace(i, period=4) for i in range(40)]
        freqs = np.asarray(traces[0].frequencies_hz, dtype=np.float64)
        times = np.arange(len(traces), dtype=np.float64) * 0.05
        powers = np.vstack([np.asarray(t.powers_dbm, dtype=np.float64) for t in traces])
        capture = SpectrogramCapture(
            frequencies_hz=freqs,
            timestamps_s=times,
            powers_dbm=powers,
            acquired_at_utc=tuple(t.acquired_at_utc for t in traces),
            source_label="SIM_TRAC1",
        )
        dialog.load_capture(capture, status_text="Loaded 40 test frames.")
        assert _wait_until(shell_qt_application, lambda: dialog.current_report is not None)

        report = dialog.current_report
        assert report is not None
        assert report.capture.frame_count == 40
        assert dialog.clusters_table.rowCount() >= 2
        assert dialog.templates_table.rowCount() >= 2
        assert dialog.peak_groups_table.rowCount() >= 2
        assert report.periodic_folding.detected_period_frames == 4

        # Switch through every variant tab and confirm visible non-zero geometry
        for tab_idx in range(dialog.variant_tabs.count()):
            dialog.variant_tabs.setCurrentIndex(tab_idx)
            _process(shell_qt_application, 4)
            current = dialog.variant_tabs.widget(tab_idx)
            assert current is not None and current.isVisible() and current.width() > 200 and current.height() > 150

        # Export TXT + PNG bundle directly from dialog
        base = tmp_path / "dialog_export"
        bundle = dialog.export_bundle_to(base)
        assert bundle.spectrogram_txt.exists()
        assert bundle.variants_txt.exists()
        assert bundle.spectrogram_png.exists()
        assert bundle.analysis_png.exists()
        assert not QImage(str(bundle.spectrogram_png)).isNull()
        assert not QImage(str(bundle.analysis_png)).isNull()

        # Reload exported TXT cleanly
        dialog.load_txt_file(bundle.spectrogram_txt)
        assert _wait_until(
            shell_qt_application,
            lambda: dialog.current_report is not None and dialog.current_report.capture.frame_count == 40,
        )

        # Use current capture as white-noise reference and switch to Subtract [dB] & Subtract power [W]
        dialog.use_capture_as_reference_button.click()
        _process(shell_qt_application, 4)
        idx_db = dialog.reference_mode.findData("difference_db")
        assert idx_db >= 0
        dialog.reference_mode.setCurrentIndex(idx_db)
        assert _wait_until(
            shell_qt_application,
            lambda: (
                dialog.current_report is not None
                and dialog.current_report.reference_mode == "difference_db"
                and dialog.current_report.value_unit == "dB"
            ),
        )
        assert dialog.clusters_plot._y_unit == "dB"

        idx_w = dialog.reference_mode.findData("subtract_power_signed")
        assert idx_w >= 0
        dialog.reference_mode.setCurrentIndex(idx_w)
        assert _wait_until(
            shell_qt_application,
            lambda: (
                dialog.current_report is not None
                and dialog.current_report.reference_mode == "subtract_power_signed"
                and dialog.current_report.value_unit == "W"
            ),
        )
        assert dialog.clusters_plot._y_unit == "W"
    finally:
        assert dialog.shutdown(timeout_ms=2000)
        dialog.close()
        _process(shell_qt_application, 6)


def test_anritsu_page_records_n_frames_deduplicates_and_auto_saves_txt_png(
    shell_qt_application, tmp_path: Path  # noqa: F811
) -> None:
    window = MainWindow(SETTINGS_TEMPLATE, simulation=True)
    try:
        window.show()
        window.resize(1360, 860)
        window._navigate_to("anritsu")
        page = window.anritsu_page
        page._device_state_changed("verified")
        _process(shell_qt_application, 8)

        # Open transient spectrogram recorder from the Spectrogram tab button
        page.analysis_tabs.setCurrentIndex(1)
        _process(shell_qt_application, 6)
        assert page.record_spectrogram_button.isVisibleTo(page)

        calls: list[tuple[str, object]] = []
        original_call = page._controller.call
        page._controller.call = lambda op, *args: calls.append((op, args[0] if args else None))

        page.record_spectrogram_button.click()
        _process(shell_qt_application, 6)
        dialog = page._transient_spectrogram_dialog
        assert dialog is not None and dialog.isVisible()

        # Configure a 12-frame recording with duplicate skipping & auto-save
        base = tmp_path / "auto_12_frames"
        dialog.target_frames.setValue(12)
        dialog.skip_duplicates.setChecked(True)
        dialog.auto_save.setChecked(True)
        dialog.destination_edit.setText(str(base))
        dialog.start_button.click()
        _process(shell_qt_application, 4)

        assert page._page_state == AnritsuPageState.RECORDING_SPECTROGRAM
        assert any(op == "start_live" for op, _ in calls)

        # Simulate start_live returning
        page._result(
            "start_live",
            AnritsuConfigurationSnapshot(1.0e9, 2.0e9, 0.0, 101, "SPECT"),
        )
        _process(shell_qt_application, 4)
        assert any(op == "fetch_current_trace_fast" for op, _ in calls)

        # Feed 1 duplicate frame + 12 distinct frames
        t0 = _ac_trace(0, period=4)
        page._result("fetch_current_trace_fast", t0)
        page._result("fetch_current_trace_fast", t0)  # identical consecutive frame -> skipped
        for i in range(1, 12):
            page._result("fetch_current_trace_fast", _ac_trace(i, period=4))
            _process(shell_qt_application, 2)

        # Wait for completion, stop_live, analysis, and auto-save
        assert any(op == "stop_live" for op, _ in calls)
        page._result("stop_live", None)
        assert _wait_until(
            shell_qt_application,
            lambda: (
                dialog.current_report is not None
                and (tmp_path / "auto_12_frames_spectrogram.txt").exists()
                and (tmp_path / "auto_12_frames_spectrogram.png").exists()
            ),
            timeout_s=10.0,
        )
        assert dialog.current_report is not None
        assert dialog.current_report.capture.frame_count == 12
        assert dialog.skipped_duplicate_count == 1
        assert page._page_state == AnritsuPageState.IDLE

        # Verify partial early stop still preserves and analyzes collected frames
        dialog.auto_save.setChecked(False)
        dialog.target_frames.setValue(50)
        dialog.start_button.click()
        _process(shell_qt_application, 3)
        page._result("start_live", AnritsuConfigurationSnapshot(1.0e9, 2.0e9, 0.0, 101, "SPECT"))
        for i in range(6):
            page._result("fetch_current_trace_fast", _ac_trace(i + 20, period=3))
        dialog.stop_button.click()
        page._result("stop_live", None)
        assert _wait_until(
            shell_qt_application,
            lambda: dialog.current_report is not None and dialog.current_report.capture.frame_count == 6,
            timeout_s=10.0,
        )
        assert page._page_state == AnritsuPageState.IDLE

        # Verify importing frames from the Live rolling spectrogram buffer
        for i in range(5):
            page._spectrogram_buffer.append(_ac_trace(i + 50, period=2), now=100.0 + i * 0.2)
        page._sync_transient_dialog_availability()
        assert dialog.import_buffer_button.isEnabled()
        dialog.import_buffer_button.click()
        assert _wait_until(
            shell_qt_application,
            lambda: dialog.current_report is not None and dialog.current_report.capture.frame_count >= 5,
            timeout_s=10.0,
        )

        # Verify pulling the active Anritsu page Reference into the transient dialog
        ref_trace = _ac_trace(99, period=999)
        page._set_reference(page._build_reference(ref_trace, kind="averaged", count=25))
        _process(shell_qt_application, 4)
        assert dialog.use_anritsu_reference_button.isEnabled()
        dialog.use_anritsu_reference_button.click()
        assert _wait_until(
            shell_qt_application,
            lambda: (
                dialog.current_report is not None
                and dialog.current_report.reference is not None
                and dialog.current_report.reference_mode == "difference_db"
                and dialog.current_report.value_unit == "dB"
            ),
            timeout_s=10.0,
        )

        page._controller.call = original_call
    finally:
        assert window.close()
        _process(shell_qt_application, 8)


def test_transient_dialog_swap_axes_flips_heatmaps_and_exports_swapped_png(
    shell_qt_application, tmp_path: Path  # noqa: F811
) -> None:
    dialog = TransientSpectrogramDialog(None)
    try:
        dialog.show()
        dialog.resize(1240, 780)
        _process(shell_qt_application, 8)

        traces = [_ac_trace(i, period=4) for i in range(24)]
        freqs = np.asarray(traces[0].frequencies_hz, dtype=np.float64)
        times = np.arange(len(traces), dtype=np.float64) * 0.05
        powers = np.vstack([np.asarray(t.powers_dbm, dtype=np.float64) for t in traces])
        capture = SpectrogramCapture(
            frequencies_hz=freqs,
            timestamps_s=times,
            powers_dbm=powers,
            acquired_at_utc=tuple(t.acquired_at_utc for t in traces),
            source_label="SIM_SWAP",
        )
        dialog.load_capture(capture, status_text="Loaded 24 frames.")
        assert _wait_until(shell_qt_application, lambda: dialog.current_report is not None)

        assert dialog.spectrogram_heatmap.swap_axes is False
        assert dialog.spectrogram_heatmap.plot.getAxis("bottom").labelText == "Frequency"
        assert dialog.spectrogram_heatmap.plot.getAxis("left").labelText == "Elapsed time"
        assert dialog.spectrogram_heatmap.image.image.shape == (24, 101)

        dialog.swap_axes.setChecked(True)
        _process(shell_qt_application, 6)

        assert dialog.spectrogram_heatmap.swap_axes is True
        assert dialog.phase_heatmap.swap_axes is True
        assert dialog.persistence_heatmap.swap_axes is True
        assert dialog.spectrogram_heatmap.plot.getAxis("bottom").labelText == "Elapsed time"
        assert dialog.spectrogram_heatmap.plot.getAxis("left").labelText == "Frequency"
        assert dialog.spectrogram_heatmap.image.image.shape == (101, 24)

        bundle = dialog.export_bundle_to(tmp_path / "swapped_export")
        assert bundle.spectrogram_png.exists()
        assert bundle.analysis_png.exists()
        assert not QImage(str(bundle.spectrogram_png)).isNull()
        assert not QImage(str(bundle.analysis_png)).isNull()
    finally:
        assert dialog.shutdown(timeout_ms=2000)
        dialog.close()
        _process(shell_qt_application, 6)


def test_floating_spectrum_spectrogram_panel_swap_axes_and_custom_accumulation_window(
    shell_qt_application,  # noqa: F811
) -> None:
    window = MainWindow(SETTINGS_TEMPLATE, simulation=True)
    try:
        window.show()
        window.resize(1360, 860)
        window._navigate_to("anritsu")
        page = window.anritsu_page
        page._device_state_changed("verified")
        page.analysis_tabs.setCurrentIndex(1)
        _process(shell_qt_application, 8)

        # 1. Custom freely typed accumulation window (> 120 s) retains frames across 500 s
        page.spectrogram_custom_window.setText("600 s")
        page.spectrogram_apply_window.click()
        _process(shell_qt_application, 4)
        assert page._spectrogram_window_seconds == 600.0
        assert page._spectrogram_buffer.max_window_s == 600.0
        assert page.spectrogram_custom_window.text() == "10 min"

        for idx in range(6):
            page._spectrogram_buffer.append(_ac_trace(idx, period=2), now=1000.0 + idx * 100.0)
        snap = page._spectrogram_buffer.snapshot(600.0)
        assert snap is not None
        _freqs, elapsed, matrix = snap
        assert matrix.shape == (6, 101)
        assert elapsed[0] == -500.0
        assert elapsed[-1] == 0.0

        # Invalid unitless text must fail closed without changing active window
        page.spectrogram_custom_window.setText("600")
        page.spectrogram_apply_window.click()
        _process(shell_qt_application, 4)
        assert page._spectrogram_window_seconds == 600.0
        assert "Invalid spectrogram window" in page.spectrogram_status.text()

        # 2. Floating Spectrum window hosts docked live time-vs-frequency spectrogram
        page._open_spectrum_window()
        _process(shell_qt_application, 6)
        floating = page._spectrum_window
        assert floating is not None and floating.isVisible()
        assert floating.spectrogram_panel.isHidden()

        floating.show_spectrogram.setChecked(True)
        assert _wait_until(
            shell_qt_application,
            lambda: (
                floating.spectrogram_panel.isVisible()
                and floating.spectrogram.image.image is not None
                and floating.spectrogram.image.image.shape == (6, 101)
            ),
            timeout_s=10.0,
        )
        assert floating.spectrogram.width() >= 300
        assert floating.spectrogram.height() >= 150
        assert floating.spectrogram_custom_window.text() == "10 min"
        assert "rolling 10 min" in floating.spectrogram_status.text()

        # 3. Updating custom window from floating Spectrum window syncs to page & dedicated spectrogram window
        page._open_spectrogram_window()
        _process(shell_qt_application, 4)
        spec_win = page._spectrogram_window
        assert spec_win is not None and spec_win.isVisible()
        assert spec_win.custom_window.text() == "10 min"

        floating.spectrogram_custom_window.setText("15 min")
        floating.spectrogram_apply_window.click()
        _process(shell_qt_application, 6)
        assert page._spectrogram_window_seconds == 900.0
        assert page._spectrogram_buffer.max_window_s == 900.0
        assert page.spectrogram_custom_window.text() == "15 min"
        assert spec_win.custom_window.text() == "15 min"

        # 4. On-demand axis swap flips labels & image orientation across all spectrogram views
        assert floating.spectrogram.plot.getAxis("bottom").labelText == "Frequency"
        assert floating.spectrogram.plot.getAxis("left").labelText == "Relative time"

        floating.spectrogram_swap_axes.setChecked(True)
        _process(shell_qt_application, 6)
        assert page.spectrogram_swap_axes.isChecked()
        assert spec_win.swap_axes.isChecked()
        assert page.spectrogram_plot.swap_axes is True
        assert floating.spectrogram.swap_axes is True
        assert spec_win.spectrogram.swap_axes is True
        assert floating.spectrogram.plot.getAxis("bottom").labelText == "Relative time"
        assert floating.spectrogram.plot.getAxis("left").labelText == "Frequency"
        assert floating.spectrogram.image.image.shape == (101, 6)

        # 5. Live horizontal rolling stays enabled after swapping axes (and after Reset view)
        vb = floating.spectrogram.plot.getViewBox()
        assert all(bool(flag) for flag in vb.autoRangeEnabled())
        initial_x_min = vb.viewRange()[0][0]
        # Append a later frame so elapsed time grows from 500 s -> 700 s
        page._spectrogram_buffer.append(_ac_trace(6, period=2), now=1700.0)
        page._refresh_spectrogram_display()
        assert _wait_until(
            shell_qt_application,
            lambda: vb.viewRange()[0][0] < initial_x_min - 100.0,
            timeout_s=10.0,
        )

        # 6. Horizontal wheel / Shift+Wheel smoothly pans ONLY the horizontal axis in swapped mode
        vp = floating.spectrogram.plot.viewport()
        center_vp = floating.spectrogram.plot.mapFromScene(vb.sceneBoundingRect().center())
        before_x, before_y = [list(vb.viewRange()[0]), list(vb.viewRange()[1])]
        h_wheel = QWheelEvent(
            QPointF(center_vp),
            QPointF(vp.mapToGlobal(center_vp)),
            QPoint(0, 0),
            QPoint(120, 0),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        QApplication.sendEvent(vp, h_wheel)
        _process(shell_qt_application, 4)
        after_x, after_y = vb.viewRange()
        assert after_x[0] < before_x[0]
        assert after_x[1] < before_x[1]
        assert np.allclose(after_y, before_y)

        shift_wheel = QWheelEvent(
            QPointF(center_vp),
            QPointF(vp.mapToGlobal(center_vp)),
            QPoint(0, 0),
            QPoint(0, -120),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.ShiftModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        QApplication.sendEvent(vp, shift_wheel)
        _process(shell_qt_application, 4)
        after_shift_x, after_shift_y = vb.viewRange()
        assert after_shift_x[0] > after_x[0]
        assert np.allclose(after_shift_y, after_y)

        # Reset view re-enables live auto-rolling on both axes
        floating.spectrogram_reset_view.click()
        _process(shell_qt_application, 4)
        assert all(bool(flag) for flag in vb.autoRangeEnabled())

        # Swap-aware PlotRangeController allows negative time limits on X and frequency on Y
        page.spectrogram_ranges.apply("x", "-60 s", "0 s")
        page.spectrogram_ranges.apply("y", "1.2 GHz", "1.8 GHz")
        assert page.spectrogram_ranges.fixed_ranges["x"] == (-60.0, 0.0)
        assert page.spectrogram_ranges.fixed_ranges["y"] == (1.2e9, 1.8e9)
        page.spectrogram_ranges.fit()

        # Toggle swap back off
        spec_win.swap_axes.setChecked(False)
        _process(shell_qt_application, 6)
        assert not page.spectrogram_swap_axes.isChecked()
        assert not floating.spectrogram_swap_axes.isChecked()
        assert floating.spectrogram.image.image.shape == (7, 101)

        # Selecting a quick preset resets window & clears custom text
        idx_120 = floating.spectrogram_window_span.findData(120)
        assert idx_120 >= 0
        floating.spectrogram_window_span.setCurrentIndex(idx_120)
        _process(shell_qt_application, 6)
        assert page._spectrogram_window_seconds == 120.0
        assert page.spectrogram_custom_window.text() == ""
        assert floating.spectrogram_custom_window.text() == ""
        assert spec_win.custom_window.text() == ""
    finally:
        assert window.close()
        _process(shell_qt_application, 8)
