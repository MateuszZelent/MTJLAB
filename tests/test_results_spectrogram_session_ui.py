"""UI rendering, geometry, theming, and integration tests for SpectrogramSessionTab in ResultsPage."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication

from app.devices.anritsu_ms2830a.adapter import SpectrumTrace
from app.domain.manual_metadata import (
    DeviceStateSnapshot,
    ManualMetadataValue,
    StationParameterSnapshot,
)
from app.domain.models import MeasurementPoint
from app.spectrum.transient_analysis import SpectrogramCapture, TransientReferenceSpectrum
from app.storage import (
    CONTINUOUS_LOG_SCHEMA,
    QUICKSAVE_SCHEMA,
    ContinuousSpectrogramLogger,
    Hdf5RunWriter,
    QuickSaveRequest,
    save_spectrogram_quicksave,
)
from app.ui.design_system import apply_application_theme
from app.ui.results.page import ResultsPage
from tests.test_spectrum_correction_controller import wait_until


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    font = Path("C:/Windows/Fonts/segoeui.ttf")
    if font.is_file():
        QFontDatabase.addApplicationFont(str(font))
        app.setFont(QFont("Segoe UI", 10))
    return app


def _make_station_snapshot(
    *,
    captured_at: datetime | None = None,
    keithley_current_a: float = 2.5e-3,
    lakeshore_field_t: float = 35.0e-3,
    simulation: bool = True,
) -> StationParameterSnapshot:
    ts = captured_at or datetime(2026, 11, 27, 11, 0, 0, tzinfo=UTC)
    return StationParameterSnapshot(
        captured_at_utc=ts,
        simulation=simulation,
        sample_target={"sample_id": "INL_MTJ_02.2026_R19", "die": "R19"},
        operator_context={"username": "abbas", "roles": ["operator"]},
        devices=(
            DeviceStateSnapshot(
                device_id="keithley",
                device_label="Keithley 2600A",
                connection_state="connected",
                captured_at_utc=ts,
                idn="KEITHLEY,2602A,SIM,1.0",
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
                ),
                attributes={"ch_A.output_enabled": True},
            ),
            DeviceStateSnapshot(
                device_id="lakeshore_gaussmeter",
                device_label="Lake Shore 475",
                connection_state="connected",
                captured_at_utc=ts,
                idn="LSCI,475,SIM,1.0",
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
                attributes={"mode": "DC"},
            ),
            DeviceStateSnapshot(
                device_id="anritsu",
                device_label="Anritsu MS2830A",
                connection_state="connected",
                captured_at_utc=ts,
                idn="ANRITSU,MS2830A,SIM,7.03",
                numeric_values=(
                    ManualMetadataValue(
                        key="anritsu.spectrum.rbw_hz",
                        device="Anritsu MS2830A",
                        label="RBW",
                        dimension="frequency",
                        unit="Hz",
                        value_si=100e3,
                        recorded_at_utc=ts,
                    ),
                ),
                attributes={"detector": "RMS"},
            ),
        ),
    )


def _synthesize_comb_capture(
    *,
    n_frames: int = 120,
    n_freq: int = 801,
    f_start_hz: float = 200e6,
    f_stop_hz: float = 500e6,
    duration_s: float = 24.0,
    comb_spacing_hz: float = 15e6,
    fm_freq_hz: float = 0.5,
    fm_amp_hz: float = 4.0e6,
) -> tuple[SpectrogramCapture, TransientReferenceSpectrum]:
    """Build a synthetic oscillating vortex-MTJ frequency comb with a mid-run regime shift."""
    rng = np.random.default_rng(42)
    freqs = np.linspace(f_start_hz, f_stop_hz, n_freq, dtype=np.float64)
    # Slightly jittered timestamps to exercise Lomb-Scargle + resampling
    base_t = np.linspace(0.0, duration_s, n_frames, dtype=np.float64)
    jitter = rng.normal(0.0, 0.008, size=n_frames)
    jitter[0] = 0.0
    times = np.maximum.accumulate(base_t + jitter)

    ref_dbm = -95.0 + 1.5 * np.sin((freqs - f_start_hz) / 80e6)
    powers = np.empty((n_frames, n_freq), dtype=np.float64)
    f0_base = 340e6
    width_hz = 1.6e6
    half = n_frames // 2

    for i, t in enumerate(times):
        row = ref_dbm + rng.normal(0.0, 0.35, size=n_freq)
        if i < half:
            # Regime 1: oscillating 5-tooth frequency comb centered around 340 MHz
            center = f0_base + fm_amp_hz * np.sin(2.0 * np.pi * fm_freq_hz * t)
            am_gain = 1.0 + 0.25 * np.sin(2.0 * np.pi * fm_freq_hz * t)
            for k in (-2, -1, 0, 1, 2):
                f_tooth = center + k * comb_spacing_hz
                amp_db = (18.0 - 2.2 * abs(k)) * am_gain
                row += amp_db * np.exp(-0.5 * ((freqs - f_tooth) / width_hz) ** 2)
        else:
            # Regime 2: shifted carrier + wider comb spacing
            center = 395e6 + (0.6 * fm_amp_hz) * np.sin(2.0 * np.pi * (0.8 * fm_freq_hz) * t)
            for k in (-1, 0, 1):
                f_tooth = center + k * (comb_spacing_hz * 1.4)
                row += (16.0 - 2.0 * abs(k)) * np.exp(-0.5 * ((freqs - f_tooth) / (1.3 * width_hz)) ** 2)
        powers[i] = row

    start_utc = datetime(2026, 11, 27, 11, 0, 0, tzinfo=UTC)
    utcs = tuple(start_utc + timedelta(seconds=float(t)) for t in times)
    capture = SpectrogramCapture(
        frequencies_hz=freqs,
        timestamps_s=times,
        powers_dbm=powers,
        acquired_at_utc=utcs,
        source_label="TRAC1",
        metadata={"span_hz": str(f_stop_hz - f_start_hz), "rbw_hz": "100000"},
    )
    reference = TransientReferenceSpectrum(
        frequencies_hz=freqs,
        powers_dbm=ref_dbm,
        label="White noise floor",
    )
    return capture, reference


def _write_quicksave_file(
    directory: Path,
    *,
    name: str = "comb_quicksave.h5",
    n_frames: int = 120,
    n_freq: int = 801,
    duration_s: float = 24.0,
    swap_axes: bool = True,
) -> Path:
    capture, ref = _synthesize_comb_capture(
        n_frames=n_frames, n_freq=n_freq, duration_s=duration_s
    )
    station = _make_station_snapshot()
    current_trace = SpectrumTrace(
        frequencies_hz=tuple(float(v) for v in capture.frequencies_hz),
        powers_dbm=tuple(float(v) for v in capture.powers_dbm[-1]),
        acquired_at_utc=capture.acquired_at_utc[-1],
        trace_name="TRAC1",
    )
    req = QuickSaveRequest(
        capture=capture,
        station=station,
        directory=directory,
        destination=directory / name,
        source_window="spectrogram_floating",
        current_trace=current_trace,
        reference=ref,
        reference_mode="difference_db",
        window_seconds=120.0,
        swap_axes=swap_axes,
        settings_source="profile:\n  id: inl-vortex\n  name: INL Vortex MTJ\n",
        write_png=False,
    )
    return save_spectrogram_quicksave(req).hdf5_path


def _write_continuous_log_file(
    directory: Path,
    *,
    name: str = "continuous_log.h5",
    n_frames: int = 18,
    close_cleanly: bool = True,
) -> Path:
    capture, ref = _synthesize_comb_capture(n_frames=n_frames, n_freq=201, duration_s=6.0)
    path = directory / name
    init_snap = _make_station_snapshot(keithley_current_a=1.0e-3)
    logger = ContinuousSpectrogramLogger(
        path,
        initial_snapshot=init_snap,
        source_label="TRAC1_CONT",
        acquisition_mode="continuous",
        settings_source="profile:\n  id: cont-test\n",
        reference=ref,
        reference_mode="difference_db",
    )
    for idx in range(n_frames):
        snap = _make_station_snapshot(
            captured_at=capture.acquired_at_utc[idx],
            keithley_current_a=(1.0 + 0.5 * idx) * 1e-3,
            lakeshore_field_t=(30.0 + 0.2 * idx) * 1e-3,
        )
        trace = SpectrumTrace(
            frequencies_hz=tuple(float(v) for v in capture.frequencies_hz),
            powers_dbm=tuple(float(v) for v in capture.powers_dbm[idx]),
            acquired_at_utc=capture.acquired_at_utc[idx],
            trace_name="TRAC1",
        )
        logger.append_frame(
            trace,
            elapsed_s=float(capture.timestamps_s[idx]),
            station_snapshot=snap,
        )
    if close_cleanly:
        logger.close("completed")
    else:
        # Simulate abrupt crash / unclosed handle without writing close status
        logger.flush()
        logger._file.close()
        logger._closed = True
    return path


def _write_regular_sweep_file(directory: Path, *, name: str = "regular_sweep.h5") -> Path:
    path = directory / name
    writer = Hdf5RunWriter(
        path,
        recipe_source="name: regular-sweep\n",
        settings_source="profile:\n  id: sweep-test\n",
        plan_hash="c" * 64,
        device_idn={"keithley": "KEITHLEY,2602A"},
    )
    writer.append(
        MeasurementPoint(
            index=0,
            setpoints={"keithley.A.current_a": 0.001},
            measurements={"keithley.A.voltage_v": 0.25},
        ),
        SpectrumTrace(
            frequencies_hz=(1e8, 2e8, 3e8),
            powers_dbm=(-80.0, -60.0, -75.0),
            acquired_at_utc=datetime.now(UTC),
            trace_name="TRAC1",
        ),
        device_states={"keithley": {"ch_A": {"current_a": 0.001}}},
    )
    writer.close("completed")
    return path


def _select_file_and_wait(qt_app: QApplication, page: ResultsPage, path: Path) -> None:
    wait_until(qt_app, lambda: page.file_browser._refresh_task is None)
    assert page.select_result_path(path)
    wait_until(qt_app, lambda: page._result_task is None, timeout=10.0)
    qt_app.processEvents()


def test_quicksave_opens_in_results_page_and_runs_full_analysis(qt_app, tmp_path):
    # Fractional sub-centisecond duration (like real 119.861776 s captures) verifies no boundary frame drop
    qs_path = _write_quicksave_file(tmp_path, duration_s=119.861776)
    sweep_path = _write_regular_sweep_file(tmp_path)

    page = ResultsPage(str(tmp_path))
    try:
        page.resize(1360, 880)
        page.show()
        qt_app.processEvents()

        _select_file_and_wait(qt_app, page, qs_path)

        # Header & tab visibility
        assert "QuickSave" in page.run_status_label.text()
        assert "Completed" in page.run_status_label.text()
        assert page.result_tabs.stack.currentIndex() == page._spectrogram_index
        assert not page.result_tabs.navigation.widget(page.result_tabs._routes[page._overview_index]).isHidden()
        assert not page.result_tabs.navigation.widget(page.result_tabs._routes[page._spectrogram_index]).isHidden()
        for hidden_idx in (page._tree_index, page._scalar_index, page._spectrum_index, page._heatmap_index):
            assert page.result_tabs.navigation.widget(page.result_tabs._routes[hidden_idx]).isHidden()
        assert not page.open_sweep_button.isEnabled()
        assert not page.resume_button.isEnabled()

        # MetadataPanel KPIs, YAML/JSON, PyThat disabled
        mp = page.metadata_panel
        assert not mp.kpi_strip.isHidden()
        page.result_tabs.setCurrentIndex(page._overview_index)
        qt_app.processEvents()
        assert mp.kpi_strip.isVisible()
        assert mp.kpi_strip.width() > 300 and mp.kpi_strip.height() > 30
        page.result_tabs.setCurrentIndex(page._spectrogram_index)
        qt_app.processEvents()
        assert "120" in mp._kpi_cards["points"][0].text()
        assert "801" in mp._kpi_cards["points"][0].text()
        assert QUICKSAVE_SCHEMA in mp._kpi_cards["provenance"][0].text()
        assert "INL_MTJ_02.2026_R19" in mp.metadata.toPlainText()
        assert "keithley.A.current_a" in mp.metadata.toPlainText()
        assert "inl-vortex" in mp.settings_snapshot.toPlainText()
        assert "keithley" in mp.device_state.toPlainText()
        assert not mp.pythat_button.isEnabled()
        assert "Anritsu" in mp.pythat_data.toPlainText()

        # SpectrogramSessionTab defaults from stored attributes & initial frame label populated on load
        tab = page.spectrogram_tab
        assert tab.frame_spin.value() == 1
        assert tab.frame_position_label.text().startswith("Frame 1 / 120 · t = 0.00 s")
        assert tab.reference_mode_combo.currentData() == "difference_db"
        assert tab.swap_axes_checkbox.isChecked() is True
        assert tab.slice_plot.trace_point_count("Selected frame") == 801
        assert tab.slice_plot.trace_point_count("Time mean") == 801

        # Toggle overlays (Max hold, Stored reference, Current trace)
        tab.show_max_cb.setChecked(True)
        tab.show_ref_cb.setChecked(True)
        tab.show_current_cb.setChecked(True)
        qt_app.processEvents()
        assert tab.slice_plot.trace_point_count("Max hold") == 801
        assert tab.slice_plot.trace_point_count("Stored reference") == 801
        assert tab.slice_plot.trace_point_count("Current trace") == 801

        # Invalid ROI must fail closed with visible warning
        tab.f_min_edit.setText("250 mV")
        assert tab.apply_roi() is False
        assert tab.roi_error_label.isVisible()

        # Valid frequency-only ROI must retain ALL 120 frames (no boundary drop from 2-decimal spinbox rounding)
        tab.f_min_edit.setText("250 MHz")
        tab.f_max_edit.setText("450 MHz")
        assert tab.apply_roi() is True
        assert not tab.roi_error_label.isVisible()
        assert tab.spec_summary_label.text().startswith("120 frames")

        # Off-thread full analysis (Comb, Temporal FM/AM + Lomb-Scargle, 2D FFT, Dynamics/SVD)
        tab.run_analysis()
        wait_until(qt_app, lambda: tab._analysis_task is None, timeout=15.0)
        qt_app.processEvents()
        assert tab._analysis_bundle is not None
        assert tab._analysis_bundle.frame_count == 120
        assert tab.export_csv_button.isEnabled()

        # Verify all 5 sub-tabs populate and have visible non-zero geometry
        for sub_idx in range(tab.sub_tabs.count()):
            tab.sub_tabs.setCurrentIndex(sub_idx)
            qt_app.processEvents()
            w = tab.sub_tabs.currentWidget()
            assert w is not None and w.isVisible()
            assert w.width() > 300 and w.height() > 250

        assert tab.comb_spacing_val.text() != "—"
        assert tab.comb_teeth_table.rowCount() >= 2
        assert tab.osc_fm_val.text() != "—"
        assert tab.osc_nyquist_val.text() != "—"
        assert tab.fft2d_table.rowCount() >= 1
        assert tab.dyn_svd1_val.text() != "—"
        assert len(tab.svd_time_curves) >= 1
        assert len(tab.svd_freq_curves) >= 1

        # Switch dynamics metric selector cleanly
        for m_idx in range(tab.dynamics_metric_combo.count()):
            tab.dynamics_metric_combo.setCurrentIndex(m_idx)
            qt_app.processEvents()

        # Export PNG & Analysis CSV
        png_out = tab.export_png(tmp_path / "exported_view.png")
        csv_out = tab.export_analysis_csv(tmp_path / "exported_analysis.csv")
        assert png_out.is_file() and png_out.stat().st_size > 1024
        assert csv_out.is_file() and csv_out.stat().st_size > 50

        # Switching cleanly back to a regular THATEC/HDF5 sweep restores standard tabs
        _select_file_and_wait(qt_app, page, sweep_path)
        assert page.result_tabs.navigation.widget(page.result_tabs._routes[page._spectrogram_index]).isHidden()
        assert not page.result_tabs.navigation.widget(page.result_tabs._routes[page._tree_index]).isHidden()
        assert not page.result_tabs.navigation.widget(page.result_tabs._routes[page._scalar_index]).isHidden()
        assert not page.result_tabs.navigation.widget(page.result_tabs._routes[page._spectrum_index]).isHidden()
        assert mp.pythat_button.isEnabled()
        assert "regular-sweep" in page.recipe_snapshot.toPlainText()
    finally:
        assert page.shutdown()
        page.close()
        page.deleteLater()
        qt_app.processEvents()


def test_continuous_log_completed_and_interrupted_updates_device_state_and_params(qt_app, tmp_path):
    completed_path = _write_continuous_log_file(tmp_path, name="cont_done.h5", close_cleanly=True)
    interrupted_path = _write_continuous_log_file(tmp_path, name="cont_interrupted.h5", close_cleanly=False)

    page = ResultsPage(str(tmp_path))
    try:
        page.resize(1360, 880)
        page.show()
        qt_app.processEvents()

        _select_file_and_wait(qt_app, page, completed_path)
        assert "Spectrogram Log · Completed" in page.run_status_label.text()
        assert CONTINUOUS_LOG_SCHEMA in page.metadata_panel._kpi_cards["provenance"][0].text()

        tab = page.spectrogram_tab
        assert tab.param_panel.isVisible()
        assert tab.param_series_combo.count() >= 2

        # Stepping frames updates station Device State JSON in MetadataPanel
        tab.select_frame(0)
        qt_app.processEvents()
        state_frame_0 = page.metadata_panel.device_state.toPlainText()
        tab.select_frame(10)
        qt_app.processEvents()
        state_frame_10 = page.metadata_panel.device_state.toPlainText()
        assert state_frame_0 != state_frame_10
        assert "0.006" in state_frame_10  # (1.0 + 0.5*10) mA = 6 mA = 0.006 A

        # Interrupted continuous log opens cleanly with Interrupted status
        _select_file_and_wait(qt_app, page, interrupted_path)
        assert "Spectrogram Log · Interrupted" in page.run_status_label.text()
        assert tab.param_panel.isVisible()
    finally:
        assert page.shutdown()
        page.close()
        page.deleteLater()
        qt_app.processEvents()


def test_high_resolution_10001_bins_decimates_display_but_preserves_full_slice(qt_app, tmp_path):
    qs_path = _write_quicksave_file(tmp_path, name="wide_10001.h5", n_frames=32, n_freq=10_001, swap_axes=False)

    page = ResultsPage(str(tmp_path))
    try:
        page.resize(1280, 820)
        page.show()
        qt_app.processEvents()
        _select_file_and_wait(qt_app, page, qs_path)

        tab = page.spectrogram_tab
        assert "display decimated" in tab.spec_summary_label.text()
        assert tab.slice_plot.trace_point_count("Selected frame") == 10_001
        assert tab.spectrogram_image.image is not None
        assert tab.spectrogram_image.image.shape[0] <= 2000
    finally:
        assert page.shutdown()
        page.close()
        page.deleteLater()
        qt_app.processEvents()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("size", [(1360, 880), (960, 760)])
def test_light_dark_and_desktop_narrow_geometry(qt_app, tmp_path, theme, size):
    qs_path = _write_quicksave_file(tmp_path, name=f"geom_{theme}_{size[0]}.h5", n_frames=40, n_freq=401)
    apply_application_theme(qt_app, theme)

    page = ResultsPage(str(tmp_path))
    try:
        page.spectrogram_tab.apply_theme(theme)
        page.resize(*size)
        page.show()
        qt_app.processEvents()

        _select_file_and_wait(qt_app, page, qs_path)
        tab = page.spectrogram_tab
        tab.run_analysis()
        wait_until(qt_app, lambda: tab._analysis_task is None, timeout=15.0)
        qt_app.processEvents()

        assert page.width() == size[0] and page.height() == size[1]
        assert tab.isVisible()
        assert tab.controls_card.width() > 300 and tab.controls_card.height() > 28
        assert tab.spectrogram_plot.width() > 200 and tab.spectrogram_plot.height() >= 140
        assert tab.slice_plot.width() > 200 and tab.slice_plot.height() >= 120

        for sub_idx in range(tab.sub_tabs.count()):
            tab.sub_tabs.setCurrentIndex(sub_idx)
            qt_app.processEvents()
            current = tab.sub_tabs.currentWidget()
            assert current is not None and current.isVisible()
            assert current.width() > 250 and current.height() > 200
    finally:
        assert page.shutdown()
        page.close()
        page.deleteLater()
        qt_app.processEvents()
