"""Tests for non-blocking multi-device station snapshots and sample-folder wiring."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from PySide6.QtWidgets import QApplication

from app.devices.keithley_2600 import (
    KeithleyChannelConfigurationReadback,
    KeithleyConfigurationReadback,
    KeithleyOutputOffModeResult,
)
from app.devices.keithley_2600.adapter import KeithleyMeasurement
from app.devices.keithley_2600.ui.page import KeithleyPage
from app.devices.lakeshore_475.models import (
    FieldUnit,
    GaussmeterReading,
    GaussmeterSnapshot,
    MeasurementMode,
)
from app.devices.lakeshore_475.ui.page import LakeShore475Page
from app.devices.moke_box.calibration import (
    CalibrationBranch,
    CalibrationContext,
    MokeCalibration,
)
from app.devices.moke_box.models import MokeHallVoltageReading
from app.devices.moke_box.ui.page import MokeBoxPage
from app.devices.rigol_dg1000z import (
    RigolBurstConfig,
    RigolChannelConfig,
    RigolCounterReading,
    RigolFrequencySweepConfig,
    RigolModulationConfig,
    RigolOutputConfig,
)
from app.devices.rigol_dg1000z.ui.page import RigolPage
from app.domain.manual_metadata import DeviceStateSnapshot, StationParameterSnapshot
from app.inventory.models import ActiveSampleTarget, Sample
from app.safety.moke_box import MokeControlProfile
from app.ui.shell.main_window import MainWindow
from tests.helpers import loaded_settings

pytest_plugins = ["tests.shell_test_isolation"]


def _qt_app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _mock_controller() -> Mock:
    controller = Mock()
    controller.call = Mock()
    return controller


def _sample_moke_profile(*, channel: int = 2) -> MokeControlProfile:
    return MokeControlProfile(
        channel=channel,
        binding_id="coil-main",
        minimum_v=-1.0,
        maximum_v=1.0,
        safe_v=0.0,
        maximum_step_v=0.05,
        maximum_slew_v_s=0.5,
        step_interval_s=0.1,
        ramp_timeout_s=30.0,
        qualification_reference="QUAL-MOKE-001",
        simulation=True,
        kepco_mode="current",
    )


def _sample_moke_calibration(profile: MokeControlProfile) -> MokeCalibration:
    context = CalibrationContext(
        profile_fingerprint=profile.fingerprint,
        binding_id=profile.binding_id,
        channel=profile.channel,
        simulation=profile.simulation,
        reference_idn="LSCI,MODEL475,12345,1.0",
        probe_id="HMMA-2504-VR",
        orientation="in-plane",
        geometry="center-gap",
        reference_uncertainty_t=5e-5,
    )
    ascending = CalibrationBranch(
        direction="ascending",
        voltage_v=(-0.5, 0.0, 0.5),
        field_t=(-0.050, 0.001, 0.052),
        stddev_t=(1e-5, 1e-5, 1e-5),
    )
    descending = CalibrationBranch(
        direction="descending",
        voltage_v=(-0.5, 0.0, 0.5),
        field_t=(-0.052, -0.001, 0.050),
        stddev_t=(1e-5, 1e-5, 1e-5),
    )
    return MokeCalibration(
        context=context,
        created_utc="2026-01-15T10:30:00+00:00",
        ascending=ascending,
        descending=descending,
        raw_run_id="cal-run-001",
        raw_sha256="a" * 64,
    )


def test_keithley_snapshot_captures_full_confirmed_state_and_survives_disconnect():
    app = _qt_app()
    controller = _mock_controller()
    page = KeithleyPage(controller, loaded_settings())
    try:
        idle = page.station_state_snapshot()
        assert isinstance(idle, DeviceStateSnapshot)
        assert idle.device_id == "keithley"
        assert idle.connection_state == "disconnected"
        assert idle.numeric_values == ()
        assert idle.attributes["ch_A.output_enabled"] is None
        assert idle.attributes["ch_B.output_enabled"] is None
        controller.call.assert_not_called()

        # Draft edits alone must not leak into confirmed metadata.
        page.level.setText("5 mA")
        page.compliance.setText("200 mV")
        assert page.manual_metadata_values() == ()

        page._device_state_changed("output_on")
        readback = KeithleyConfigurationReadback(
            channels=(
                KeithleyChannelConfigurationReadback(
                    channel="A",
                    output_enabled=True,
                    output_off_mode="normal",
                    source_mode="current",
                    source_level_si=1.5e-3,
                    compliance_si=0.05,
                    source_autorange=False,
                    source_range_si=10e-3,
                    nplc=2.0,
                    sense_mode="2wire",
                    measure_voltage_autorange=True,
                    measure_voltage_range_v=0.1,
                    measure_current_autorange=True,
                    measure_current_range_a=0.01,
                    source_delay_s=0.005,
                    measure_delay_s=0.01,
                    measure_delay_factor=1.5,
                ),
                KeithleyChannelConfigurationReadback(
                    channel="B",
                    output_enabled=False,
                    output_off_mode="high_impedance",
                    source_mode="voltage",
                    source_level_si=0.025,
                    compliance_si=5e-3,
                    source_autorange=True,
                    source_range_si=0.1,
                    nplc=1.0,
                    sense_mode="2wire",
                    measure_voltage_autorange=False,
                    measure_voltage_range_v=1.0,
                    measure_current_autorange=False,
                    measure_current_range_a=0.001,
                    source_delay_s=0.0,
                    measure_delay_s=None,
                    measure_delay_factor=1.0,
                ),
            )
        )
        page._last_configuration_readback = readback
        page._last_configuration_readback_at = datetime(2026, 2, 1, 12, 0, tzinfo=UTC)
        page._set_channel_output("A", True)
        page._set_channel_output("B", False)

        meas_a = KeithleyMeasurement(
            channel="A",
            voltage_v=0.03,
            current_a=1.5e-3,
            power_w=4.5e-5,
            output_enabled=True,
            measurement_path_connected=True,
            compliance_detected=False,
            source_level_si=1.5e-3,
            source_mode="current",
        )
        meas_b = KeithleyMeasurement(
            channel="B",
            voltage_v=0.0,
            current_a=0.0,
            power_w=0.0,
            output_enabled=False,
            measurement_path_connected=False,
            compliance_detected=True,
            source_level_si=0.025,
            source_mode="voltage",
        )
        page._update_channel_measurement(meas_a, recorded_at_utc="2026-02-01T12:00:05+00:00")
        page._update_channel_measurement(meas_b, recorded_at_utc="2026-02-01T12:00:06+00:00")

        controller.call.reset_mock()
        snap = page.station_state_snapshot(idn="KEITHLEY,2602A,1234,2.2.6")
        controller.call.assert_not_called()

        values = {item.key: item for item in snap.numeric_values}
        assert values["keithley.A.current_a"].value_si == pytest.approx(1.5e-3)
        assert values["keithley.A.current_a"].unit == "A"
        assert values["keithley.A.voltage_v"].value_si == pytest.approx(0.03)
        assert values["keithley.A.power_w"].value_si == pytest.approx(4.5e-5)
        assert values["keithley.A.resistance_ohm"].value_si == pytest.approx(20.0)
        assert values["keithley.A.resistance_ohm"].unit == "ohm"
        assert values["keithley.A.source_level_a"].value_si == pytest.approx(1.5e-3)
        assert values["keithley.A.compliance_v"].value_si == pytest.approx(0.05)
        assert values["keithley.A.source_range_a"].value_si == pytest.approx(10e-3)
        assert values["keithley.A.nplc"].unit == "PLC"
        # Ranges must be emitted even when autorange is enabled.
        assert values["keithley.A.measure_voltage_range_v"].value_si == pytest.approx(0.1)
        assert values["keithley.A.measure_current_range_a"].value_si == pytest.approx(0.01)
        assert values["keithley.A.source_delay_s"].value_si == pytest.approx(0.005)
        assert values["keithley.A.source_delay_s"].unit == "s"
        assert values["keithley.A.measure_delay_s"].value_si == pytest.approx(0.01)
        assert values["keithley.A.measure_delay_factor"].value_si == pytest.approx(1.5)
        assert values["keithley.A.measure_delay_factor"].unit == "1"
        assert values["keithley.A.current_a"].recorded_at_utc == datetime(
            2026, 2, 1, 12, 0, 5, tzinfo=UTC
        )

        assert values["keithley.B.source_level_v"].value_si == pytest.approx(0.025)
        assert values["keithley.B.compliance_a"].value_si == pytest.approx(5e-3)
        assert values["keithley.B.source_range_v"].value_si == pytest.approx(0.1)
        assert "keithley.B.measure_delay_s" not in values
        assert "keithley.B.resistance_ohm" not in values  # current == 0

        assert snap.attributes["ch_A.output_enabled"] is True
        assert snap.attributes["ch_A.output_off_mode"] == "normal"
        assert snap.attributes["ch_A.source_mode"] == "current"
        assert snap.attributes["ch_A.sense_mode"] == "2wire"
        assert snap.attributes["ch_A.source_autorange"] is False
        assert snap.attributes["ch_A.measure_voltage_autorange"] is True
        assert snap.attributes["ch_A.measure_current_autorange"] is True
        assert snap.attributes["ch_A.compliance_detected"] is False
        assert snap.attributes["ch_A.compliance_policy"] in {"stop", "warn_clamp", "skip"}
        assert snap.attributes["ch_A.measurement_path_connected"] is True

        assert snap.attributes["ch_B.output_enabled"] is False
        assert snap.attributes["ch_B.output_off_mode"] == "high_impedance"
        assert snap.attributes["ch_B.source_mode"] == "voltage"
        assert snap.attributes["ch_B.compliance_detected"] is True
        assert snap.attributes["ch_B.measurement_path_connected"] is False

        # Fallback source_level_si when no configuration readback has been performed yet.
        page._last_configuration_readback = None
        page._last_configuration_readback_at = None
        page._result(
            "set_dut_output_off_mode",
            KeithleyOutputOffModeResult(channel="B", mode="high_impedance", output_enabled=False),
        )
        fallback_snap = page.station_state_snapshot()
        fallback_values = {item.key: item for item in fallback_snap.numeric_values}
        assert fallback_values["keithley.A.source_level_a"].value_si == pytest.approx(1.5e-3)
        assert fallback_values["keithley.B.source_level_v"].value_si == pytest.approx(0.025)
        assert fallback_snap.attributes["ch_B.output_off_mode"] == "high_impedance"

        # Disconnect clears all confirmed data safely.
        page._device_state_changed("disconnected")
        disconnected = page.station_state_snapshot()
        assert disconnected.connection_state == "disconnected"
        assert disconnected.numeric_values == ()
        assert disconnected.attributes["ch_A.output_enabled"] is None
        assert disconnected.attributes["ch_B.output_off_mode"] is None
    finally:
        page.close()
        page.deleteLater()
        app.processEvents()


def test_moke_box_snapshot_captures_vout_calibration_hall_and_clears_on_disconnect():
    app = _qt_app()
    controller = _mock_controller()
    page = MokeBoxPage(controller, loaded_settings())
    try:
        idle = page.station_state_snapshot()
        assert idle.device_id == "moke_box"
        assert idle.connection_state == "disconnected"
        assert idle.numeric_values == ()
        assert idle.attributes["control_profile_active"] is False
        assert idle.attributes["calibration_active"] is False
        assert idle.attributes["coil_polarity"] is None
        controller.call.assert_not_called()

        profile = _sample_moke_profile(channel=2)
        calibration = _sample_moke_calibration(profile)
        page._state_changed("verified")
        page.field_workflow._connected = True
        page.field_workflow._profile = profile
        page.field_workflow._active_model = calibration
        page.field_workflow._last_voltages[3] = -0.125  # merged from workflow
        page._show_confirmed_voltage(2, 0.25)
        stamp = datetime(2026, 2, 1, 13, 0, tzinfo=UTC)
        page._show_hall_reading(MokeHallVoltageReading(0.026, 0.0004, 5, (0x812345,), stamp))

        controller.call.reset_mock()
        snap = page.station_state_snapshot()
        controller.call.assert_not_called()

        values = {item.key: item for item in snap.numeric_values}
        assert values["moke_box.vout.2_v"].value_si == pytest.approx(0.25)
        assert values["moke_box.vout.2_v"].unit == "V"
        assert values["moke_box.vout.3_v"].value_si == pytest.approx(-0.125)
        assert values["moke_box.field_ascending_estimate_t"].value_si == pytest.approx(0.0265)
        assert values["moke_box.field_ascending_estimate_t"].unit == "T"
        assert values["moke_box.field_descending_estimate_t"].value_si == pytest.approx(0.0245)
        assert values["moke_box.field_descending_estimate_t"].unit == "T"
        assert values["moke_box.hall1.voltage_v"].value_si == pytest.approx(0.026)
        assert values["moke_box.hall1.stddev_v"].value_si == pytest.approx(0.0004)
        assert values["moke_box.hall1.samples_count"].value_si == pytest.approx(5.0)
        assert values["moke_box.hall1.samples_count"].unit == "count"

        assert snap.connection_state == "verified"
        assert snap.attributes["control_profile_active"] is True
        assert snap.attributes["coil_channel"] == 2
        assert snap.attributes["kepco_mode"] == "current"
        assert snap.attributes["binding_id"] == "coil-main"
        assert snap.attributes["profile_min_v"] == pytest.approx(-1.0)
        assert snap.attributes["profile_max_v"] == pytest.approx(1.0)
        assert snap.attributes["calibration_active"] is True
        assert snap.attributes["calibration_id"] == calibration.calibration_id
        assert snap.attributes["calibration_probe_id"] == "HMMA-2504-VR"
        assert snap.attributes["calibration_created_utc"] == "2026-01-15T10:30:00+00:00"
        assert snap.attributes["coil_polarity"] == "positive"
        assert snap.attributes["hall1_raw_code_hex"] == "0x812345"
        assert snap.attributes["live_hall_active"] is False
        assert snap.attributes["simulation"] is True

        # Out-of-calibration-range voltage must gracefully skip field estimates without raising.
        page._show_confirmed_voltage(2, -0.9)
        oor_snap = page.station_state_snapshot()
        oor_keys = {item.key for item in oor_snap.numeric_values}
        assert "moke_box.field_ascending_estimate_t" not in oor_keys
        assert "moke_box.field_descending_estimate_t" not in oor_keys
        assert oor_snap.attributes["coil_polarity"] == "negative"

        page._show_confirmed_voltage(2, 0.0)
        assert page.station_state_snapshot().attributes["coil_polarity"] == "zero"

        # Disconnect clears confirmed readbacks and does not resurrect workflow voltages.
        page.field_workflow._connected = False
        page._state_changed("disconnected")
        disconnected = page.station_state_snapshot()
        assert disconnected.connection_state == "disconnected"
        assert disconnected.numeric_values == ()
        assert disconnected.attributes["coil_polarity"] is None
        assert disconnected.attributes["hall1_raw_code_hex"] is None
    finally:
        page.close()
        page.deleteLater()
        app.processEvents()


def test_rigol_snapshot_captures_carrier_output_advanced_counter_and_ignores_drafts():
    app = _qt_app()
    controller = _mock_controller()
    page = RigolPage(controller, loaded_settings())
    try:
        idle = page.station_state_snapshot()
        assert idle.device_id == "rigol"
        assert idle.connection_state == "disconnected"
        assert idle.numeric_values == ()
        assert idle.attributes["ch1.output_enabled"] is None
        assert idle.attributes["ch2.output_enabled"] is None
        controller.call.assert_not_called()

        page._device_state_changed("output_off")

        ch1_carrier = RigolChannelConfig(
            channel=1,
            waveform="PULS",
            frequency_hz=25_000.0,
            high_level_v=0.04,
            low_level_v=-0.02,
            output_load=50.0,
            phase_deg=15.0,
            pulse_width_s=10e-6,
            pulse_leading_s=20e-9,
            pulse_trailing_s=25e-9,
        )
        ch1_output = RigolOutputConfig(
            channel=1,
            output_load=50.0,
            polarity="INV",
            mode="NORM",
            gate_polarity="NORM",
            sync_enabled=True,
            sync_polarity="INV",
            sync_delay_s=5e-6,
        )
        ch1_mod = RigolModulationConfig(
            channel=1,
            enabled=True,
            modulation_type="FM",
            source="INT",
            rate_hz=250.0,
            parameter=1500.0,
            internal_shape="TRI",
        )
        ch2_carrier = RigolChannelConfig(
            channel=2,
            waveform="SQU",
            frequency_hz=5_000.0,
            high_level_v=0.01,
            low_level_v=-0.01,
            output_load="HIGHZ",
            phase_deg=90.0,
            square_duty_percent=35.0,
        )
        ch2_output = RigolOutputConfig(
            channel=2,
            output_load="HIGHZ",
            polarity="NORM",
            mode="GAT",
            gate_polarity="INV",
            sync_enabled=False,
            sync_polarity="NORM",
            sync_delay_s=0.0,
        )
        ch2_sweep = RigolFrequencySweepConfig(
            channel=2,
            enabled=True,
            start_hz=1_000.0,
            stop_hz=10_000.0,
            duration_s=2.5,
            spacing="LOG",
        )
        ch2_burst = RigolBurstConfig(
            channel=2,
            enabled=True,
            mode="TRIG",
            cycles=4,
            phase_deg=30.0,
            period_s=0.02,
            delay_s=0.001,
        )

        page._cache_applied_carrier(ch1_carrier)
        page._cache_applied_carrier(ch2_carrier)
        page._result("configure_output", ch1_output)
        page._result("configure_output", ch2_output)
        page._set_rigol_channel_output(1, True)
        page._set_rigol_channel_output(2, False)

        # Confirm modulation on CH1 and sweep + burst on CH2 through operation envelopes.
        mod_op = page._new_ui_operation("configure_modulation", ch1_mod, purpose="test")
        page._complete_advanced_configuration(mod_op, succeeded=True)
        sweep_op = page._new_ui_operation("configure_sweep", ch2_sweep, purpose="test")
        page._complete_advanced_configuration(sweep_op, succeeded=True)
        burst_op = page._new_ui_operation("configure_burst", ch2_burst, purpose="test")
        page._complete_advanced_configuration(burst_op, succeeded=True)

        page._result(
            "read_counter",
            RigolCounterReading(
                frequency_hz=12_345.0,
                period_s=1.0 / 12_345.0,
                duty_percent=49.5,
                positive_width_s=4e-5,
                negative_width_s=4.1e-5,
            ),
        )

        # Mutate unapplied UI drafts — must NOT alter confirmed snapshot.
        page.channel.setCurrentText("1")
        page.frequency.setText("999 kHz")
        page.phase.setText("180")
        page.load.setText("HIGHZ")

        controller.call.reset_mock()
        snap = page.station_state_snapshot(idn="Rigol Technologies,DG1032Z,DG1ZA0001,03.01")
        controller.call.assert_not_called()

        values = {item.key: item for item in snap.numeric_values}
        assert values["rigol.1.frequency_hz"].value_si == pytest.approx(25_000.0)
        assert values["rigol.1.high_level_v"].value_si == pytest.approx(0.04)
        assert values["rigol.1.low_level_v"].value_si == pytest.approx(-0.02)
        assert values["rigol.1.amplitude_vpp_v"].value_si == pytest.approx(0.06)
        assert values["rigol.1.amplitude_vpp_v"].unit == "V"
        assert values["rigol.1.offset_v"].value_si == pytest.approx(0.01)
        assert values["rigol.1.offset_v"].unit == "V"
        assert values["rigol.1.phase_deg"].value_si == pytest.approx(15.0)
        assert values["rigol.1.output_load_ohm"].value_si == pytest.approx(50.0)
        assert values["rigol.1.output_load_ohm"].unit == "ohm"
        assert values["rigol.1.pulse_width_s"].value_si == pytest.approx(10e-6)
        assert values["rigol.1.pulse_leading_s"].value_si == pytest.approx(20e-9)
        assert values["rigol.1.pulse_trailing_s"].value_si == pytest.approx(25e-9)
        assert values["rigol.1.sync_delay_s"].value_si == pytest.approx(5e-6)
        assert values["rigol.1.modulation.rate_hz"].value_si == pytest.approx(250.0)
        assert values["rigol.1.modulation.parameter"].value_si == pytest.approx(1500.0)
        assert values["rigol.1.modulation.parameter"].unit == "Hz"

        assert values["rigol.2.frequency_hz"].value_si == pytest.approx(5_000.0)
        assert values["rigol.2.amplitude_vpp_v"].value_si == pytest.approx(0.02)
        assert values["rigol.2.offset_v"].value_si == pytest.approx(0.0)
        assert values["rigol.2.square_duty_percent"].value_si == pytest.approx(35.0)
        assert values["rigol.2.square_duty_percent"].unit == "%"
        assert "rigol.2.output_load_ohm" not in values  # HIGHZ must not become numeric ohm
        assert values["rigol.2.sweep.start_hz"].value_si == pytest.approx(1_000.0)
        assert values["rigol.2.sweep.stop_hz"].value_si == pytest.approx(10_000.0)
        assert values["rigol.2.sweep.duration_s"].value_si == pytest.approx(2.5)
        assert values["rigol.2.burst.cycles_count"].value_si == pytest.approx(4.0)
        assert values["rigol.2.burst.cycles_count"].unit == "count"
        assert values["rigol.2.burst.period_s"].value_si == pytest.approx(0.02)
        assert values["rigol.2.burst.delay_s"].value_si == pytest.approx(0.001)
        assert values["rigol.2.burst.phase_deg"].value_si == pytest.approx(30.0)
        assert values["rigol.counter.frequency_hz"].value_si == pytest.approx(12_345.0)
        assert values["rigol.counter.frequency_hz"].recorded_at_utc is not None

        assert snap.attributes["ch1.output_enabled"] is True
        assert snap.attributes["ch1.waveform"] == "PULS"
        assert snap.attributes["ch1.output_load"] == pytest.approx(50.0)
        assert snap.attributes["ch1.output_polarity"] == "INV"
        assert snap.attributes["ch1.output_mode"] == "NORM"
        assert snap.attributes["ch1.gate_polarity"] == "NORM"
        assert snap.attributes["ch1.sync_enabled"] is True
        assert snap.attributes["ch1.sync_polarity"] == "INV"
        assert snap.attributes["ch1.modulation_enabled"] is True
        assert snap.attributes["ch1.modulation_type"] == "FM"
        assert snap.attributes["ch1.modulation_source"] == "INT"
        assert snap.attributes["ch1.modulation_shape"] == "TRI"

        assert snap.attributes["ch2.output_enabled"] is False
        assert snap.attributes["ch2.waveform"] == "SQU"
        assert snap.attributes["ch2.output_load"] == "HIGHZ"
        assert snap.attributes["ch2.output_mode"] == "GAT"
        assert snap.attributes["ch2.gate_polarity"] == "INV"
        assert snap.attributes["ch2.sweep_enabled"] is True
        assert snap.attributes["ch2.sweep_spacing"] == "LOG"
        assert snap.attributes["ch2.burst_enabled"] is True
        assert snap.attributes["ch2.burst_mode"] == "TRIG"

        # Disconnect clears every cached setting and counter reading.
        page._device_state_changed("disconnected")
        disconnected = page.station_state_snapshot()
        assert disconnected.connection_state == "disconnected"
        assert disconnected.numeric_values == ()
        assert disconnected.attributes["ch1.output_enabled"] is None
        assert disconnected.attributes["ch1.waveform"] is None
        assert disconnected.attributes["ch2.output_load"] is None
    finally:
        page.close()
        page.deleteLater()
        app.processEvents()


def test_lakeshore_snapshot_captures_all_modes_attributes_and_disconnect():
    app = _qt_app()
    controller = _mock_controller()
    page = LakeShore475Page(controller, loaded_settings())
    try:
        idle = page.station_state_snapshot()
        assert idle.device_id == "lakeshore_gaussmeter"
        assert idle.connection_state == "disconnected"
        assert idle.numeric_values == ()
        assert idle.attributes["mode"] is None
        assert idle.attributes["live_preview_active"] is False
        controller.call.assert_not_called()

        stamp = datetime(2026, 2, 1, 14, 15, tzinfo=UTC)
        page._state("verified")
        rms_snapshot = GaussmeterSnapshot(
            mode_code="2",
            mode=MeasurementMode.RMS,
            unit_code="2",
            unit=FieldUnit.TESLA,
            range_code="3",
            autorange_enabled=False,
            probe_type_code="40",
            timestamp_utc=stamp,
            dc_resolution_code="3",
            rms_filter_mode_code="2",
            peak_mode_code="1",
            peak_display_code="3",
            operation_status_code=0,
        )
        rms_reading = GaussmeterReading(
            mode=MeasurementMode.RMS,
            unit=FieldUnit.TESLA,
            snapshot=rms_snapshot,
            timestamp_utc=stamp,
            field_t=0.0425,
            frequency_hz=120.0,
            operation_event_code=4,
        )
        page._show_reading(rms_reading)

        controller.call.reset_mock()
        snap = page.station_state_snapshot(idn="LSCI,MODEL475,98765,1.4")
        controller.call.assert_not_called()

        values = {item.key: item for item in snap.numeric_values}
        assert values["lakeshore_gaussmeter.field_t"].value_si == pytest.approx(0.0425)
        assert values["lakeshore_gaussmeter.field_t"].unit == "T"
        assert values["lakeshore_gaussmeter.frequency_hz"].value_si == pytest.approx(120.0)
        assert values["lakeshore_gaussmeter.frequency_hz"].unit == "Hz"

        assert snap.connection_state == "verified"
        assert snap.attributes["mode"] == "rms"
        assert snap.attributes["mode_code"] == "2"
        assert snap.attributes["unit"] == "tesla"
        assert snap.attributes["unit_code"] == "2"
        assert snap.attributes["range_code"] == "3"
        assert snap.attributes["autorange_enabled"] is False
        assert snap.attributes["probe_type_code"] == "40"
        assert snap.attributes["dc_resolution_code"] == "3"
        assert snap.attributes["rms_filter_mode_code"] == "2"
        assert snap.attributes["peak_mode_code"] == "1"
        assert snap.attributes["peak_display_code"] == "3"
        assert snap.attributes["operation_status_code"] == 0
        assert snap.attributes["operation_event_code"] == 4
        assert snap.attributes["live_preview_active"] is False
        assert snap.attributes["reading_timestamp_utc"] == "2026-02-01T14:15:00+00:00"

        # PEAK mode exposes negative and positive peaks.
        peak_snapshot = GaussmeterSnapshot(
            mode_code="3",
            mode=MeasurementMode.PEAK,
            unit_code="1",
            unit=FieldUnit.GAUSS,
            range_code="2",
            autorange_enabled=True,
            probe_type_code="40",
            timestamp_utc=stamp,
        )
        page._show_reading(
            GaussmeterReading(
                mode=MeasurementMode.PEAK,
                unit=FieldUnit.GAUSS,
                snapshot=peak_snapshot,
                timestamp_utc=stamp,
                negative_peak_t=-0.015,
                positive_peak_t=0.018,
            )
        )
        peak_values = {item.key: item for item in page.station_state_snapshot().numeric_values}
        assert peak_values["lakeshore_gaussmeter.negative_peak_t"].value_si == pytest.approx(-0.015)
        assert peak_values["lakeshore_gaussmeter.positive_peak_t"].value_si == pytest.approx(0.018)

        page._state("DISCONNECTED")
        disconnected = page.station_state_snapshot()
        assert disconnected.connection_state == "disconnected"
        assert disconnected.numeric_values == ()
        assert disconnected.attributes["mode"] is None
        assert disconnected.attributes["reading_timestamp_utc"] is None
    finally:
        page.close()
        page.deleteLater()
        app.processEvents()


def test_main_window_aggregates_all_devices_and_wires_sample_directory(
    shell_qt_application,
):
    window = MainWindow(".config/settings.yml", simulation=True)
    try:
        # Before realizing lazy device pages, snapshot must include all 5 devices
        # without instantiating pages or issuing controller I/O.
        window._device_states["rigol"] = "verified"
        window._manual_device_idn["rigol"] = "Rigol Technologies,DG1032Z,SIM,1.0"
        initial_snap = window._station_parameter_snapshot()
        assert isinstance(initial_snap, StationParameterSnapshot)
        assert window._realized_device_pages == {}
        assert set(initial_snap.device_map()) == {
            "anritsu",
            "rigol",
            "keithley",
            "moke_box",
            "lakeshore_gaussmeter",
        }
        assert initial_snap.device_map()["rigol"].attributes["page_realized"] is False
        assert initial_snap.device_map()["rigol"].connection_state == "verified"
        assert initial_snap.device_map()["rigol"].idn == "Rigol Technologies,DG1032Z,SIM,1.0"
        assert initial_snap.simulation is True

        # Create and select an active sample + device target in inventory.
        sample = window.inventory_store.save_sample(
            Sample(
                sample_id="MTJ-Snap-01",
                name="MTJ-Snap-01",
                rows=("1", "2", "3", "4"),
                cols=("1", "2", "3", "4"),
            )
        )
        target = ActiveSampleTarget(
            sample_id=sample.sample_id,
            sample_name=sample.name,
            row="2",
            col="3",
            device_label="200nm",
        )
        window.inventory_store.set_active_target(target)
        expected_dir = window.inventory_store.measurement_directory_for(
            sample.sample_id,
            "single_measurements",
            "Anritsu_MS2830A",
            row="2",
            col="3",
        )

        # Realize all non-Anritsu pages and AnritsuPage, populate cached states.
        anritsu = window.anritsu_page
        assert getattr(anritsu, "_manual_sample_directory", None) == expected_dir
        assert getattr(anritsu, "_manual_sample_target", {}).get("sample_id") == sample.sample_id
        assert getattr(anritsu, "_manual_sample_target", {}).get("row") == "2"
        assert getattr(anritsu, "_manual_sample_target", {}).get("col") == "3"

        # Verify target change propagates updated sample folder to AnritsuPage.
        new_target = ActiveSampleTarget(
            sample_id=sample.sample_id,
            sample_name=sample.name,
            row="4",
            col="1",
            device_label="150nm",
        )
        window.inventory_store.set_active_target(new_target)
        window._on_active_sample_target_changed(new_target)
        expected_dir_2 = window.inventory_store.measurement_directory_for(
            sample.sample_id,
            "single_measurements",
            "Anritsu_MS2830A",
            row="4",
            col="1",
        )
        assert getattr(anritsu, "_manual_sample_directory", None) == expected_dir_2

        # Populate confirmed states on Keithley, MOKE, Rigol, Lake Shore.
        keithley = window.keithley_page
        keithley._device_state_changed("output_on")
        keithley._update_channel_measurement(
            KeithleyMeasurement(
                channel="B",
                voltage_v=0.05,
                current_a=1e-3,
                power_w=5e-5,
                output_enabled=True,
                source_level_si=1e-3,
                source_mode="current",
            )
        )
        moke = window.moke_box_page
        moke._state_changed("verified")
        moke._show_confirmed_voltage(2, 0.15)
        moke._show_hall_reading(
            MokeHallVoltageReading(
                voltage_v=0.012,
                stddev_v=0.0002,
                samples=3,
                raw_codes=(0x800100,),
                timestamp_utc=datetime(2026, 2, 1, 15, 0, tzinfo=UTC),
            )
        )
        rigol = window.rigol_page
        rigol._device_state_changed("output_off")
        rigol._cache_applied_carrier(
            RigolChannelConfig(
                channel=1,
                waveform="SIN",
                frequency_hz=10_000.0,
                high_level_v=0.02,
                low_level_v=-0.02,
                output_load=50.0,
            )
        )
        lakeshore = window.lakeshore_gaussmeter_page
        lakeshore._state("verified")
        ls_ts = datetime(2026, 2, 1, 15, 1, tzinfo=UTC)
        lakeshore._show_reading(
            GaussmeterReading(
                mode=MeasurementMode.DC,
                unit=FieldUnit.TESLA,
                snapshot=GaussmeterSnapshot(
                    "1", MeasurementMode.DC, "2", FieldUnit.TESLA, "1", True, "40", ls_ts
                ),
                timestamp_utc=ls_ts,
                field_t=0.033,
            )
        )

        # Snapshot aggregation must be round-trip JSON serializable and contain all 4 devices.
        full_snap = window._station_parameter_snapshot()
        restored = StationParameterSnapshot.from_json(full_snap.to_json())
        assert restored.sample_target["sample_id"] == sample.sample_id
        assert restored.sample_target["row"] == "4"
        assert restored.sample_target["col"] == "1"
        assert restored.simulation is True

        flat = restored.flat_parameters()
        assert flat["keithley.B.current_a"] == pytest.approx(1e-3)
        assert flat["keithley.B.voltage_v"] == pytest.approx(0.05)
        assert flat["keithley.B.source_level_a"] == pytest.approx(1e-3)
        assert flat["moke_box.vout.2_v"] == pytest.approx(0.15)
        assert flat["moke_box.hall1.voltage_v"] == pytest.approx(0.012)
        assert flat["moke_box.hall1.samples_count"] == pytest.approx(3.0)
        assert flat["rigol.1.frequency_hz"] == pytest.approx(10_000.0)
        assert flat["rigol.1.amplitude_vpp_v"] == pytest.approx(0.04)
        assert flat["rigol.1.output_load_ohm"] == pytest.approx(50.0)
        assert flat["lakeshore_gaussmeter.field_t"] == pytest.approx(0.033)
        assert flat["lakeshore_gaussmeter.mode"] == "dc"

        # Deactivating target clears sample directory cleanly.
        empty_target = ActiveSampleTarget()
        window.inventory_store.set_active_target(empty_target)
        window._on_active_sample_target_changed(empty_target)
        assert getattr(anritsu, "_manual_sample_directory", None) is None
    finally:
        window.close()
        shell_qt_application.processEvents()
