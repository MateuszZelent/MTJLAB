"""UI and Fluent shell rendering/regression tests for Rigol MTJ Load Calculator."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import h5py
import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from app.devices.rigol_dg1000z.ui.calculator_page import RigolLoadCalculatorPage
from app.devices.rigol_dg1000z.ui.page import RigolConfigurationSnapshot
from app.inventory.models import ActiveSampleTarget
from app.security.access import AccessPolicy
from app.ui.design_system import apply_application_theme
from app.ui.dialogs import StationMessageBox
from app.ui.shell.main_window import MainWindow
from tests.helpers import simulation_settings

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_SWEEP_CSV = REPO_ROOT / "artifacts" / "sweep-r19c7-02" / "keithley-a.csv"


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _write_hdf5_multi_slice(
    path: Path,
    slices: list[tuple[float, float, float, tuple[float, ...]]],
) -> Path:
    """Create a synthetic HDF5 sweep containing one or more (kb_a, moke_v, r_ohm, currents) slices."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with h5py.File(path, "w") as handle:
        run = handle.create_group("run")
        run.attrs["status"] = "completed"
        run.attrs["created_at_utc"] = "2026-11-25T10:00:00Z"
        run.attrs["sample_id"] = "S1"
        run.attrs["sample_name"] = "W1"
        run.attrs["sample_row"] = "19"
        run.attrs["sample_col"] = "7"
        run.attrs["sample_coordinate_label"] = "R19C7"
        pts = handle.create_group("points")
        idx = 0
        for kb_a, moke_v, r_ohm, currents in slices:
            for curr in currents:
                grp = pts.create_group(str(idx))
                grp.attrs["complete"] = True
                grp.attrs["status"] = "ok"
                grp.create_dataset(
                    "setpoints_json",
                    data=json.dumps(
                        {
                            "keithley.A.current": curr,
                            "keithley.B.current": kb_a,
                            "moke_box.vout0.voltage": moke_v,
                        }
                    ),
                )
                grp.create_dataset(
                    "measurements_json",
                    data=json.dumps(
                        {
                            "keithley.A.current_a": curr,
                            "keithley.A.voltage_v": curr * r_ohm,
                            "keithley.A.resistance_ohm": r_ohm,
                            "keithley.A.resistance_valid": float(abs(curr) > 1e-9),
                            "keithley.A.compliance_detected": 0.0,
                            "keithley.B.current_a": kb_a,
                            "moke_box.vout_voltage_v": moke_v,
                        }
                    ),
                )
                grp.create_dataset("metadata_json", data="{}")
                grp.create_dataset("device_states_json", data="{}")
                idx += 1
    return path


def _wait_idle(qapp: QApplication, page: RigolLoadCalculatorPage, timeout_steps: int = 300) -> None:
    for _ in range(timeout_steps):
        qapp.processEvents()
        if not page.is_scanning:
            break
        QTest.qWait(15)
    qapp.processEvents()


def test_calculator_page_csv_dc_waveform_fixed_r_and_export(
    qapp: QApplication, tmp_path: Path
) -> None:
    snapshots = {
        1: RigolConfigurationSnapshot(
            channel=1,
            waveform="SIN",
            frequency="10 kHz",
            level_mode="Amplitude + Offset",
            high_level="400 mV",
            low_level="-200 mV",
            output_load="HIGHZ",
        ),
        2: RigolConfigurationSnapshot(
            channel=2,
            waveform="DC",
            high_level="250 mV",
            low_level="250 mV",
            output_load="50",
        ),
    }
    page = RigolLoadCalculatorPage(
        settings=simulation_settings(),
        initial_directory=tmp_path,
        catalogue_root=tmp_path,
        rigol_snapshot_provider=lambda ch: snapshots[ch],
    )
    try:
        page.resize(1280, 820)
        page.show()
        _wait_idle(qapp, page)

        # Empty state card shown instead of blank 0..1 axes before any curve is selected
        assert page.plot_area_stack.currentWidget() is page.plot_state_card

        # 1. Load real keithley-a.csv artifact
        assert page.load_csv_file(SAMPLE_SWEEP_CSV) is True
        qapp.processEvents()
        assert page.active_curve is not None
        assert page.plot_area_stack.currentWidget() is page.plot_stack
        assert "54" in page.reference_summary_label.text()
        assert "-75" in page.reference_summary_label.text() or "−75" in page.reference_summary_label.text()

        # Enter HighZ setting 843.95 mV -> ~589.2 mV MTJ, ~5.095 mA
        page.set_load_mode("HIGHZ")
        page.set_signal_mode("dc")
        page.dc_direction_combo.setCurrentIndex(0)  # Rigol setting
        page.dc_value_edit.setText("843.95 mV")
        qapp.processEvents()
        assert page.last_dc_result is not None
        assert page.last_dc_result.point.mtj_voltage_v == pytest.approx(0.58921, abs=1e-3)
        assert page.last_dc_result.point.mtj_current_a == pytest.approx(5.0948e-3, abs=2e-5)
        assert "Calculated" in page.calc_status_label.text()

        # Out-of-range value (e.g. 5 V) calculates via linear extrapolation with inline warning (NO error toast!)
        page.dc_value_edit.setText("5 V")
        qapp.processEvents()
        assert page.last_dc_result is not None
        assert page.last_dc_result.point.extrapolated is True
        assert page.last_dc_result.point.mtj_voltage_v > 3.0
        assert page.kpi_voltage.value_label.text() != "—"
        assert page.banner.last_severity != "error"
        assert page._calc_status_kind == "warning"
        assert "extrapolated" in page.calc_status_label.text().lower()
        assert " SI)" not in page.calc_status_label.text()
        assert " SI]" not in page.calc_status_label.text()
        assert page.status_fit_button.isVisible() is True

        # Clicking Fit to curve range snaps back inside the measured curve
        page.status_fit_button.click()
        qapp.processEvents()
        assert page.last_dc_result is not None
        assert page.last_dc_result.point.extrapolated is False
        assert page.status_fit_button.isVisible() is False

        # 2. Import CH1 AC sine waveform from Rigol card
        assert page.import_from_rigol_channel(1) is True
        qapp.processEvents()
        assert page.signal_mode == "waveform"
        assert page.last_waveform_result is not None
        assert page.last_waveform_result.request.waveform == "SIN"
        assert page.last_waveform_result.nominal.mtj_voltage_max_v > 0.25
        assert page.last_waveform_result.nominal.mtj_current_rms_a > 0.0

        # 3. Switch to Fixed R mode using curve stats button
        page.use_curve_r_range_button.click()
        qapp.processEvents()
        assert page.source_mode == "resistor"
        assert page.last_waveform_result is not None
        assert page.last_waveform_result.resistance_range is not None

        # Default MTJ bounds (±670 mV) auto-populate Rigol V_set span and conservative limit
        page.r_nominal_edit.setText("114 ohm")
        page.r_min_edit.setText("108 ohm")
        page.r_max_edit.setText("120 ohm")
        page.set_load_mode("HIGHZ")
        qapp.processEvents()
        assert page.mtj_v_min_edit.text().strip() == "-670 mV"
        assert page.mtj_v_max_edit.text().strip() == "670 mV"
        assert page.last_limit_estimate is not None
        assert page.last_limit_estimate.rigol_symmetric_limit_v == pytest.approx(0.9491, abs=1e-9)
        assert "949" in page.resistor_span_max_edit.text()

        # Switching to LOAD 50 ohm halves the auto-calculated Rigol V_set span and limit
        page.set_load_mode("50")
        qapp.processEvents()
        assert page.last_limit_estimate is not None
        assert page.last_limit_estimate.rigol_symmetric_limit_v == pytest.approx(0.4745, abs=1e-9)
        assert "474" in page.resistor_span_max_edit.text()

        # 4. Export conversion CSV
        out_csv = tmp_path / "rigol_conversion.csv"
        exported = page.export_conversion_table(out_csv)
        assert exported == out_csv
        assert out_csv.is_file()

        # 5. Theme switching and narrow layout geometry (under full Fluent stylesheet)
        apply_application_theme(qapp, "dark")
        page.apply_theme("dark")
        page.resize(820, 560)
        qapp.processEvents()
        assert page.width() == 820
        assert page.voltage_plot.width() > 200
        assert page.voltage_plot.height() >= 150
        assert page.current_plot.width() > 200
        assert page.current_plot.height() >= 150
        assert page.main_splitter.orientation() == Qt.Orientation.Vertical

        apply_application_theme(qapp, "light")
        page.apply_theme("light")
        page.resize(1360, 880)
        qapp.processEvents()
        assert page.main_splitter.orientation() == Qt.Orientation.Horizontal
    finally:
        page.shutdown()
        page.close()


def test_calculator_sweep_database_one_click_load_and_unipolar_waveform_autofit(
    qapp: QApplication, tmp_path: Path
) -> None:
    dut_dir = tmp_path / "W1" / "devices" / "R19C7"
    sweep1_dir = dut_dir / "measurements" / "sweeps" / "1_20261125T100000Z_Bipolar_IV"
    _write_hdf5_multi_slice(
        sweep1_dir / "data.h5",
        slices=[
            (0.054, -0.075, 110.0, (-2e-3, -1e-3, 0.0, 1e-3, 2e-3)),
            (0.020, -0.010, 122.0, (-2e-3, -1e-3, 0.0, 1e-3, 2e-3)),
        ],
    )
    # Companion junk files MUST NEVER appear in the sweeps tree!
    (sweep1_dir / "metadata.json").write_text("{}", encoding="utf-8")
    (sweep1_dir / "events.jsonl").write_text("{}\n", encoding="utf-8")
    (sweep1_dir / "data.csv").write_text("a,b\n1,2\n", encoding="utf-8")

    # Second sweep: unipolar positive-only I-V (0 .. +0.7 V), matching the real user's screenshot!
    sweep2_dir = dut_dir / "measurements" / "sweeps" / "2_20261126T110000Z_Positive_Only"
    _write_hdf5_multi_slice(
        sweep2_dir / "data.h5",
        slices=[(-0.100, 0.0, 700.0, (1e-6, 0.25e-3, 0.5e-3, 0.75e-3, 0.95e-3))],
    )

    target = ActiveSampleTarget(sample_id="S1", sample_name="W1", row="19", col="7")
    page = RigolLoadCalculatorPage(
        settings=simulation_settings(),
        initial_directory=dut_dir,
        catalogue_root=tmp_path,
    )
    try:
        page.resize(1280, 820)
        page.show()
        page.set_sample_context(dut_dir, tmp_path, target=target, sample_directory=tmp_path / "W1")
        _wait_idle(qapp, page)

        # Clean sweep database lists ONLY the 2 logical sweeps (zero metadata.json / events.jsonl!)
        assert len(page.sweep_entries) == 2
        titles = [e.display_title for e in page.sweep_entries]
        assert "#2 · Positive Only" in titles
        assert "#1 · Bipolar IV" in titles
        assert not any("metadata" in t.lower() or "events" in t.lower() for t in titles)

        # Newest sweep (#2 Positive Only) auto-loaded in Active DUT scope;
        # switching from DC Point -> Waveform (AC / Pulse) MUST auto-fit with ZERO error!
        assert page.selected_sweep_entry is not None
        assert page.selected_sweep_entry.display_title == "#2 · Positive Only"
        page.set_signal_mode("waveform")
        qapp.processEvents()
        assert page.last_waveform_result is not None
        assert page.banner.last_severity != "error"
        assert "Calculated" in page.calc_status_label.text()

        # Manually typing an out-of-range waveform extrapolates with inline warning + Fit button (no error!)
        page.wf_offset_edit.setText("0 mV")
        page.wf_vpp_edit.setText("200 mV")
        qapp.processEvents()
        assert page.last_waveform_result is not None
        assert page.last_waveform_result.extrapolated is True
        assert page.banner.last_severity != "error"
        assert page._calc_status_kind == "warning"
        assert " SI)" not in page.calc_status_label.text()
        assert " SI]" not in page.calc_status_label.text()
        assert page.status_fit_button.isVisible() is True

        # Clicking Fit to curve range snaps back inside the measured curve
        page.status_fit_button.click()
        qapp.processEvents()
        assert page.last_waveform_result is not None
        assert page.last_waveform_result.extrapolated is False

        # Click sweep #1 (#1 Bipolar IV) -> loads ONLY sweep #1's 2 MOKE / Keithley B slices!
        entry_bipolar = next(e for e in page.sweep_entries if "Bipolar" in e.display_title)
        page.select_sweep_entry(entry_bipolar)
        _wait_idle(qapp, page)

        assert page.processing_overlay.isVisible() is False
        assert page.kb_combo.count() == 2

        target_moke_idx = next(
            i for i in range(page.moke_combo.count()) if "-75" in page.moke_combo.itemText(i)
        )
        page.moke_combo.setCurrentIndex(target_moke_idx)
        qapp.processEvents()
        assert page.kb_combo.count() == 1
        assert page.active_curve is not None
        assert page.active_curve.keithley_b_setpoint_a == pytest.approx(0.054)
        assert page.active_curve.resistance_stats is not None
        assert page.active_curve.resistance_stats.mean_ohm == pytest.approx(110.0)

        other_moke_idx = next(
            i for i in range(page.moke_combo.count()) if "-10" in page.moke_combo.itemText(i)
        )
        page.moke_combo.setCurrentIndex(other_moke_idx)
        qapp.processEvents()
        assert page.active_curve is not None
        assert page.active_curve.keithley_b_setpoint_a == pytest.approx(0.020)
        assert page.active_curve.resistance_stats is not None
        assert page.active_curve.resistance_stats.mean_ohm == pytest.approx(122.0)
    finally:
        page.shutdown()
        page.close()


def test_main_window_rigol_calculator_route_rendering_and_read_only_safety(
    qapp: QApplication,
) -> None:
    window = MainWindow(".config/settings.yml", simulation=True)
    try:
        window.resize(1360, 880)
        window.show()
        qapp.processEvents()

        assert "rigol_calculator" in window.navigation_routes
        rigol_item = window.navigationInterface.widget("rigolPageHost")
        calc_item = window.navigationInterface.widget("rigol_calculatorPageHost")
        assert rigol_item is not None
        assert calc_item is not None
        rigol_item.setExpanded(False, ani=False)
        qapp.processEvents()
        assert calc_item.isVisible() is False

        rigol_item.setExpanded(True, ani=False)
        qapp.processEvents()
        assert calc_item.isVisible() is True

        # Shortcut button on RigolPage navigates to rigol_calculator
        window._navigate_to("rigol")
        qapp.processEvents()
        window.rigol_page.load_calculator_button.click()
        qapp.processEvents()

        host = window.navigation_routes["rigol_calculator"]
        assert window.stackedWidget.currentWidget() is host
        calc_page = window.rigol_calculator_page
        assert isinstance(calc_page, RigolLoadCalculatorPage)
        assert calc_page.isVisible()
        assert calc_page.width() > 600
        assert calc_page.height() > 400
        # Switch to Fixed R so plots are realized and check rendered geometry
        calc_page.set_source_mode("resistor")
        calc_page.r_nominal_edit.setText("114 ohm")
        qapp.processEvents()
        assert calc_page.voltage_plot.width() > 250
        assert calc_page.voltage_plot.height() > 120
        # Fixed R automatically syncs to RigolPage (resistance + ±670 mV MTJ dial bounds!)
        assert "114" in window.rigol_page.sample_load_estimate.resistance.text()
        assert "114" in window.rigol_page.voltage_meters.quick_resistance_edit.text()
        assert window.rigol_page.voltage_meters.mtj_meter.scale_v == pytest.approx(0.67)

        # Loading a measured Keithley curve in Load Calculator automatically drives RigolPage!
        assert calc_page.load_csv_file(SAMPLE_SWEEP_CSV) is True
        qapp.processEvents()
        assert window.rigol_page.sample_load_estimate.linked_model is not None
        assert window.rigol_page.sample_load_estimate.linked_model.is_measured_curve is True
        assert window.rigol_page.voltage_meters.mtj_meter.active is True
        assert window.rigol_page.voltage_meters.mtj_meter.scale_v == pytest.approx(0.67)
        assert "Synced:" in window.rigol_page.voltage_meters.summary_label.text()

        # Theme switch propagates to dark plot canvas
        window._set_theme_mode("dark", persist=False)
        qapp.processEvents()
        assert calc_page._theme == "dark"

        # Importing from Rigol card works without touching controller
        assert calc_page.import_from_rigol_channel(1) is True
        qapp.processEvents()

        # Simulation mode disables Set Rigol Voltage Limit button with clear reason
        assert calc_page.set_rigol_limit_button.isEnabled() is False
        assert "simulation" in calc_page.set_rigol_limit_button.toolTip().lower()

        # Calculator remains interactive during execution read-only lock
        window._set_run_ui_locked(True)
        qapp.processEvents()
        assert calc_page.dc_value_edit.isEnabled()
        assert calc_page.load_csv_button.isEnabled()
        assert calc_page.set_rigol_limit_button.isEnabled() is False
        window._set_run_ui_locked(False)
    finally:
        window.close()


def test_main_window_rigol_calculator_stages_voltage_limit_safely(
    qapp: QApplication, tmp_path: Path
) -> None:
    cfg_path = tmp_path / "settings.yml"
    username = AccessPolicy._operating_system_username()
    template_text = (REPO_ROOT / "app" / "resources" / "settings.template.yml").read_text(
        encoding="utf-8"
    )
    template_text = template_text.replace(
        "  user_roles: {}",
        f"  user_roles:\n    {json.dumps(username)}:\n    - \"engineer\"",
        1,
    )
    cfg_path.write_text(template_text, encoding="utf-8")
    window = MainWindow(str(cfg_path), simulation=False)
    try:
        window.resize(1360, 880)
        window.show()
        window._navigate_to("rigol_calculator")
        qapp.processEvents()

        calc_page = window.rigol_calculator_page
        calc_page.set_source_mode("resistor")
        calc_page.r_nominal_edit.setText("114 ohm")
        calc_page.r_min_edit.setText("108 ohm")
        calc_page.r_max_edit.setText("120 ohm")
        calc_page.set_load_mode("HIGHZ")
        calc_page.mtj_v_min_edit.setText("-670 mV")
        calc_page.mtj_v_max_edit.setText("670 mV")
        qapp.processEvents()

        assert calc_page.set_rigol_limit_button.isEnabled() is True
        original_yaml = cfg_path.read_text(encoding="utf-8")

        # 1. Cancel leaves settings untouched
        with patch.object(
            StationMessageBox, "question", return_value=StationMessageBox.StandardButton.Cancel
        ):
            calc_page.set_rigol_limit_button.click()
            qapp.processEvents()
        assert window.settings_page._dirty is False
        assert cfg_path.read_text(encoding="utf-8") == original_yaml

        # 2. Confirm stages combined_voltage_limit=949.1 mV without writing disk silently
        with patch.object(
            StationMessageBox, "question", return_value=StationMessageBox.StandardButton.Yes
        ):
            calc_page.set_rigol_limit_button.click()
            qapp.processEvents()
        assert window.settings_page._dirty is True
        staged_val = window.settings_page._raw["devices"]["rigol"]["safety"]["channels"]["1"][
            "lab_limits"
        ]["combined_voltage_limit"]
        assert "949.1" in str(staged_val)
        assert cfg_path.read_text(encoding="utf-8") == original_yaml  # Never silently writes disk!
        assert "949.1" in calc_page.rigol_limit_summary_label.text()
    finally:
        window.close()
