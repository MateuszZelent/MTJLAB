"""Regression tests for preserving Rigol waveform and mode settings across switches."""

from __future__ import annotations

from unittest.mock import Mock

import pytest
from PySide6.QtWidgets import QApplication

from app.devices.rigol_dg1000z.adapter import RigolAdapter, RigolChannelConfig
from app.devices.rigol_dg1000z.module import _dispatch
from app.devices.rigol_dg1000z.ui.calculator_page import RigolLoadCalculatorPage
from app.devices.rigol_dg1000z.ui.page import RigolConfigurationSnapshot, RigolPage
from app.devices.rigol_dg1000z.ui.recipe_dialog import RigolNodeEditorDialog
from app.devices.simulators import RigolSimulator
from app.devices.visa import FakeVisaSessionFactory
from app.domain.quantities import DIMENSION_FREQUENCY, DIMENSION_VOLTAGE, parse_quantity
from app.settings.models import StationSettings
from app.settings.repository import SettingsRepository
from app.ui.design_system import apply_application_theme
from app.ui.quick_controls import QuickControlCoordinator
from app.ui.workers import DeviceController
from tests.helpers import simulation_settings
from tests.test_quick_controls import _FakeController
from tests.test_rigol_dc_firmware_offset import DcOffsetIgnoringFirmware
from tests.test_spectrum_correction_controller import wait_until


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _settings_with_high_limit(limit: str = "1 V") -> StationSettings:
    raw = simulation_settings().model_dump(mode="python")
    raw["devices"]["rigol"]["safety"]["allow_output_enable"] = True
    for ch in ("1", "2"):
        raw["devices"]["rigol"]["safety"]["channels"][ch]["enabled"] = True
        raw["devices"]["rigol"]["safety"]["channels"][ch]["lab_limits"][
            "combined_voltage_limit"
        ] = limit
    return StationSettings.model_validate(raw)


def test_switching_dc_and_ac_preserves_dc_separately_and_shares_sin_squ(qapp: QApplication) -> None:
    page = RigolPage(Mock(), _settings_with_high_limit())
    try:
        page.waveform.setCurrentText("SIN")
        page.frequency.setText("50 kHz")
        page.vpp.setText("200 mV")
        page.offset.setText("10 mV")
        page.phase.setText("30")
        page.load.setText("50")

        # Switching between SIN and SQU must preserve shared AC carrier settings.
        page.waveform.setCurrentText("SQU")
        assert parse_quantity(page.frequency.text(), DIMENSION_FREQUENCY).si_value == pytest.approx(50_000.0)
        assert parse_quantity(page.vpp.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.200)
        assert parse_quantity(page.offset.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.010)
        assert page.phase.text() == "30"
        assert page.load.text() == "50"

        page.duty.setText("35")
        page.frequency.setText("120 kHz")
        page.vpp.setText("300 mV")

        page.waveform.setCurrentText("SIN")
        assert parse_quantity(page.frequency.text(), DIMENSION_FREQUENCY).si_value == pytest.approx(120_000.0)
        assert parse_quantity(page.vpp.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.300)
        assert parse_quantity(page.offset.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.010)

        # Switching to DC must keep DC level independent from AC offset.
        page.waveform.setCurrentText("DC")
        page.offset.setText("420 mV")

        # Switching back to SIN or SQU must restore the remembered AC settings.
        page.waveform.setCurrentText("SIN")
        assert parse_quantity(page.frequency.text(), DIMENSION_FREQUENCY).si_value == pytest.approx(120_000.0)
        assert parse_quantity(page.vpp.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.300)
        assert parse_quantity(page.offset.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.010)
        assert page.phase.text() == "30"

        # Switching back to DC must restore the remembered DC voltage.
        page.waveform.setCurrentText("DC")
        assert parse_quantity(page.offset.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.420)

        # Switching DC -> SQU must restore AC carrier and SQU duty cycle.
        page.waveform.setCurrentText("SQU")
        assert parse_quantity(page.frequency.text(), DIMENSION_FREQUENCY).si_value == pytest.approx(120_000.0)
        assert parse_quantity(page.vpp.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.300)
        assert parse_quantity(page.offset.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.010)
        assert page.duty.text() == "35"
    finally:
        page.close()
        page.deleteLater()
        qapp.processEvents()


def test_high_low_mode_preserved_across_dc_configure_and_switching(qapp: QApplication) -> None:
    page = RigolPage(Mock(), _settings_with_high_limit())
    try:
        page.waveform.setCurrentText("SIN")
        page.level_mode.setCurrentText(page.LEVEL_MODE_HIGH_LOW)
        page.frequency.setText("25 kHz")
        page.high_level.setText("150 mV")
        page.low_level.setText("-50 mV")
        page._cache_applied_carrier(page._visible_channel_config())

        page.waveform.setCurrentText("DC")
        page.offset.setText("200 mV")
        page._cache_applied_carrier(page._visible_channel_config())

        page.waveform.setCurrentText("SIN")
        assert page.level_mode.currentText() == page.LEVEL_MODE_HIGH_LOW
        assert parse_quantity(page.frequency.text(), DIMENSION_FREQUENCY).si_value == pytest.approx(25_000.0)
        assert parse_quantity(page.high_level.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.150)
        assert parse_quantity(page.low_level.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(-0.050)

        page.waveform.setCurrentText("SQU")
        assert parse_quantity(page.high_level.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.150)
        assert parse_quantity(page.low_level.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(-0.050)

        page.waveform.setCurrentText("DC")
        assert parse_quantity(page.offset.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.200)
    finally:
        page.close()
        page.deleteLater()
        qapp.processEvents()


def test_dc_live_update_and_quick_readback_never_reset_ac_settings(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings_with_high_limit()
    session = DcOffsetIgnoringFirmware()
    adapter = RigolAdapter(settings, session_factory=FakeVisaSessionFactory(session))
    controller = DeviceController(adapter, dispatcher=_dispatch)
    page = RigolPage(controller, settings)
    monkeypatch.setattr("app.devices.rigol_dg1000z.ui.page.QMessageBox.warning", Mock())
    coordinator = QuickControlCoordinator(
        {"rigol": controller, "keithley": _FakeController("disconnected")},
        page,
        settings=settings,
    )
    coordinator.set_hardware_request_builder(
        "rigol",
        lambda request, state: page.quick_control_hardware_request(
            request.target, request.text, state, live_only=request.live_only
        ),
    )
    page.quick_setpoint_requested.connect(
        lambda target, text: coordinator.submit(target, text, live_only=True)
    )
    coordinator.value_read.connect(page.quick_setpoint_value_read)
    coordinator.state_changed.connect(page.quick_setpoint_state_changed)
    try:
        controller.call("connect")
        wait_until(qapp, lambda: page.output_state_snapshot()["1"] == "off")

        page.waveform.setCurrentText("SIN")
        page.frequency.setText("50 kHz")
        page.vpp.setText("200 mV")
        page.offset.setText("10 mV")
        page.phase.setText("45")
        page.configure()
        wait_until(qapp, lambda: page._confirmed_carrier_configs[1] is not None)

        page.waveform.setCurrentText("DC")
        page.offset.setText("300 mV")
        page.configure()
        wait_until(
            qapp,
            lambda: (
                page._confirmed_carrier_configs[1] is not None
                and page._confirmed_carrier_configs[1].waveform == "DC"
            ),
        )

        page.set_live_control_enabled(True)
        page.offset.setText("310 mV")
        page._commit_live_value(page.offset)
        wait_until(qapp, lambda: "310 mV" in page.live_control_hint.text())
        # Give any trailing quick_readback from coordinator time to complete.
        wait_until(qapp, lambda: coordinator._inflight["rigol"] is None)
        for _ in range(20):
            qapp.processEvents()

        page.waveform.setCurrentText("SIN")
        qapp.processEvents()
        assert parse_quantity(page.frequency.text(), DIMENSION_FREQUENCY).si_value == pytest.approx(50_000.0)
        assert parse_quantity(page.vpp.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.200)
        assert parse_quantity(page.offset.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.010)
        assert page.phase.text() == "45"

        page.waveform.setCurrentText("DC")
        qapp.processEvents()
        assert parse_quantity(page.offset.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.310)
    finally:
        page.close()
        assert controller.close()
        page.deleteLater()
        qapp.processEvents()


def test_channel_switch_while_on_dc_or_nois_preserves_ac_frequency_and_levels(qapp: QApplication) -> None:
    page = RigolPage(Mock(), _settings_with_high_limit())
    try:
        page.channel.setCurrentText("1")
        page.waveform.setCurrentText("SIN")
        page.frequency.setText("50 kHz")
        page.vpp.setText("200 mV")
        page.offset.setText("10 mV")
        page.waveform.setCurrentText("DC")
        page.offset.setText("300 mV")

        page.channel.setCurrentText("2")
        page.waveform.setCurrentText("SQU")
        page.frequency.setText("10 kHz")
        page.vpp.setText("40 mV")
        page.offset.setText("5 mV")

        page.channel.setCurrentText("1")
        assert page.waveform.currentText() == "DC"
        assert parse_quantity(page.offset.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.300)

        page.waveform.setCurrentText("SIN")
        assert parse_quantity(page.frequency.text(), DIMENSION_FREQUENCY).si_value == pytest.approx(50_000.0)
        assert parse_quantity(page.vpp.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.200)
        assert parse_quantity(page.offset.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.010)

        # NOIS hides frequency/phase but shares voltage levels and must not destroy frequency.
        page.frequency.setText("75 kHz")
        page.waveform.setCurrentText("NOIS")
        page.vpp.setText("100 mV")
        page.channel.setCurrentText("2")
        page.channel.setCurrentText("1")
        page.waveform.setCurrentText("SQU")
        assert parse_quantity(page.frequency.text(), DIMENSION_FREQUENCY).si_value == pytest.approx(75_000.0)
        assert parse_quantity(page.vpp.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.100)

        # Returning to a DC channel after editing CH2 must not leak CH2's hidden AC values.
        page.waveform.setCurrentText("DC")
        page.offset.setText("64 mV")
        page.channel.setCurrentText("2")
        page.frequency.setText("8 kHz")
        page.channel.setCurrentText("1")
        assert page.waveform.currentText() == "DC"
        assert parse_quantity(page.offset.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.064)
        assert parse_quantity(page.frequency.text(), DIMENSION_FREQUENCY).si_value == pytest.approx(75_000.0)
    finally:
        page.close()
        page.deleteLater()
        qapp.processEvents()


def test_settings_save_reload_and_legacy_dc_defaults_preserve_both_modes(
    qapp: QApplication, tmp_path
) -> None:
    settings = _settings_with_high_limit()
    page = RigolPage(Mock(), settings)
    try:
        page.channel.setCurrentText("1")
        page.waveform.setCurrentText("SIN")
        page.frequency.setText("50 kHz")
        page.vpp.setText("200 mV")
        page.offset.setText("10 mV")
        page.phase.setText("30")
        page.waveform.setCurrentText("DC")
        page.offset.setText("82 mV")

        defaults = page.settings_defaults()
        raw = settings.model_dump(mode="python")
        for ch, payload in defaults.items():
            raw["devices"]["rigol"]["safety"]["channels"][str(ch)]["defaults"] = payload
        repo = SettingsRepository(tmp_path / "settings.yml")
        repo.save_raw(raw)

        reloaded = RigolPage(Mock(), repo.load().settings)
        try:
            assert reloaded.waveform.currentText() == "DC"
            assert parse_quantity(reloaded.offset.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.082)
            reloaded.waveform.setCurrentText("SIN")
            assert parse_quantity(reloaded.frequency.text(), DIMENSION_FREQUENCY).si_value == pytest.approx(50_000.0)
            assert parse_quantity(reloaded.vpp.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.200)
            assert parse_quantity(reloaded.offset.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.010)
            assert reloaded.phase.text() == "30"
        finally:
            reloaded.close()
            reloaded.deleteLater()

        # Legacy DC-only settings file (no ac_* keys) must still offer valid non-zero AC defaults.
        legacy_raw = settings.model_dump(mode="python")
        legacy_raw["devices"]["rigol"]["safety"]["channels"]["1"]["defaults"] = {
            "waveform": "DC",
            "frequency": "1 kHz",
            "high_level": "82 mV",
            "low_level": "82 mV",
            "output_load_setting": "HIGHZ",
            "output_enabled": False,
        }
        legacy_page = RigolPage(Mock(), StationSettings.model_validate(legacy_raw))
        try:
            assert legacy_page.waveform.currentText() == "DC"
            assert parse_quantity(legacy_page.offset.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.082)
            legacy_page.waveform.setCurrentText("SIN")
            assert parse_quantity(legacy_page.vpp.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.002)
            assert parse_quantity(legacy_page.offset.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.0)
            assert parse_quantity(legacy_page.frequency.text(), DIMENSION_FREQUENCY).si_value == pytest.approx(1_000.0)
        finally:
            legacy_page.close()
            legacy_page.deleteLater()
    finally:
        page.close()
        page.deleteLater()
        qapp.processEvents()


def test_modulation_type_switch_remembers_parameter_per_type(qapp: QApplication) -> None:
    page = RigolPage(Mock(), _settings_with_high_limit())
    try:
        page.mod_type.setCurrentText("FM")
        page.mod_parameter.setText("250 Hz")
        page.mod_type.setCurrentText("AM")
        page.mod_parameter.setText("75")
        page.mod_type.setCurrentText("FM")
        assert page.mod_parameter.text() == "250 Hz"
        page.mod_type.setCurrentText("AM")
        assert page.mod_parameter.text() == "75"
    finally:
        page.close()
        page.deleteLater()
        qapp.processEvents()


def test_adapter_quick_control_snapshot_omits_inapplicable_fields_for_dc_and_nois() -> None:
    settings = _settings_with_high_limit()
    session = RigolSimulator()
    adapter = RigolAdapter(settings, session_factory=FakeVisaSessionFactory(session))
    adapter.connect()
    try:
        adapter.configure_channel(RigolChannelConfig(1, "DC", 1.0, 0.082, 0.082))
        dc_snap = adapter.quick_control_snapshot()
        assert set(dc_snap) == {"rigol.1.offset"}
        assert dc_snap["rigol.1.offset"] == pytest.approx(0.082)

        adapter.configure_channel(RigolChannelConfig(1, "NOIS", 1.0, 0.050, -0.050))
        nois_snap = adapter.quick_control_snapshot()
        assert "rigol.1.frequency" not in nois_snap
        assert set(nois_snap) == {
            "rigol.1.high_level",
            "rigol.1.low_level",
            "rigol.1.amplitude",
            "rigol.1.offset",
        }

        adapter.configure_channel(RigolChannelConfig(1, "SIN", 10_000.0, 0.050, -0.050))
        sin_snap = adapter.quick_control_snapshot()
        assert set(sin_snap) == {
            "rigol.1.frequency",
            "rigol.1.high_level",
            "rigol.1.low_level",
            "rigol.1.amplitude",
            "rigol.1.offset",
        }
    finally:
        adapter.disconnect()


def test_recipe_dialog_preserves_ac_levels_across_dc_and_sin_squ(qapp: QApplication) -> None:
    dialog = RigolNodeEditorDialog(
        settings=_settings_with_high_limit(),
        snapshot=RigolConfigurationSnapshot(
            waveform="SIN",
            level_mode="High Level / Low Level",
            frequency="10 kHz",
            high_level="50 mV",
            low_level="-50 mV",
        ),
        carrier_only=True,
    )
    try:
        dialog.waveform.setCurrentText("SQU")
        assert parse_quantity(dialog.high_level.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.050)
        assert parse_quantity(dialog.low_level.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(-0.050)
        assert parse_quantity(dialog.frequency.text(), DIMENSION_FREQUENCY).si_value == pytest.approx(10_000.0)

        dialog.waveform.setCurrentText("DC")
        dialog.offset.setText("80 mV")

        dialog.waveform.setCurrentText("SIN")
        assert parse_quantity(dialog.high_level.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.050)
        assert parse_quantity(dialog.low_level.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(-0.050)
        assert parse_quantity(dialog.frequency.text(), DIMENSION_FREQUENCY).si_value == pytest.approx(10_000.0)

        dialog.waveform.setCurrentText("DC")
        assert parse_quantity(dialog.offset.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.080)
    finally:
        dialog.close()
        dialog.deleteLater()
        qapp.processEvents()


def test_calculator_preserves_dc_direction_values_and_waveform_levels(
    qapp: QApplication, tmp_path
) -> None:
    calc = RigolLoadCalculatorPage(
        settings=_settings_with_high_limit(),
        initial_directory=tmp_path,
        catalogue_root=tmp_path,
    )
    try:
        calc.set_source_mode("resistor")
        calc.set_signal_mode("dc")
        calc.dc_direction_combo.setCurrentIndex(0)  # setting
        calc.dc_value_edit.setText("500 mV")
        calc.dc_direction_combo.setCurrentIndex(2)  # current
        calc.dc_value_edit.setText("4 mA")
        calc.dc_direction_combo.setCurrentIndex(0)  # back to setting
        assert calc.dc_value_edit.text().strip() == "500 mV"
        calc.dc_direction_combo.setCurrentIndex(2)  # back to current
        assert calc.dc_value_edit.text().strip() == "4 mA"

        calc.set_signal_mode("waveform")
        calc.waveform_combo.setCurrentText("SIN")
        calc.wf_freq_edit.setText("25 kHz")
        calc.wf_vpp_edit.setText("400 mV")
        calc.wf_offset_edit.setText("50 mV")

        calc.waveform_combo.setCurrentText("SQU")
        assert calc.wf_freq_edit.text().strip() == "25 kHz"
        assert calc.wf_vpp_edit.text().strip() == "400 mV"
        assert calc.wf_offset_edit.text().strip() == "50 mV"

        calc.waveform_combo.setCurrentText("DC")
        calc.wf_offset_edit.setText("300 mV")

        calc.waveform_combo.setCurrentText("SIN")
        assert calc.wf_freq_edit.text().strip() == "25 kHz"
        assert calc.wf_vpp_edit.text().strip() == "400 mV"
        assert calc.wf_offset_edit.text().strip() == "50 mV"
        assert parse_quantity(calc.wf_high_edit.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.250)
        assert parse_quantity(calc.wf_low_edit.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(-0.150)

        calc.waveform_combo.setCurrentText("DC")
        assert calc.wf_offset_edit.text().strip() == "300 mV"
    finally:
        calc.shutdown()
        calc.close()
        calc.deleteLater()
        qapp.processEvents()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("size", [(1360, 880), (820, 620)])
def test_rendered_rigol_page_geometry_after_dc_sin_squ_switching(
    qapp: QApplication, theme: str, size: tuple[int, int]
) -> None:
    apply_application_theme(qapp, theme)
    page = RigolPage(Mock(), _settings_with_high_limit())
    try:
        page.resize(*size)
        page.show()
        qapp.processEvents()

        page.waveform.setCurrentText("DC")
        page.offset.setText("150 mV")
        qapp.processEvents()
        assert page.offset.isVisibleTo(page)
        assert page.offset.width() > 0 and page.offset.height() > 0
        assert page.output_off.isVisibleTo(page)
        assert page.output_off.width() > 0 and page.output_off.height() > 0

        page.waveform.setCurrentText("SIN")
        page.frequency.setText("20 kHz")
        page.vpp.setText("120 mV")
        page.offset.setText("5 mV")
        qapp.processEvents()
        for control in (page.frequency, page.vpp, page.offset, page.output_off):
            assert control.isVisibleTo(page)
            assert control.width() > 0 and control.height() > 0

        page.waveform.setCurrentText("SQU")
        qapp.processEvents()
        assert parse_quantity(page.frequency.text(), DIMENSION_FREQUENCY).si_value == pytest.approx(20_000.0)
        assert parse_quantity(page.vpp.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.120)
        assert page.control_tabs.isTabVisible(1)

        page.waveform.setCurrentText("DC")
        qapp.processEvents()
        assert parse_quantity(page.offset.text(), DIMENSION_VOLTAGE).si_value == pytest.approx(0.150)
    finally:
        page.close()
        page.deleteLater()
        qapp.processEvents()
