"""Manual-control UI for the Rigol DG1000Z module."""

from __future__ import annotations

import math
from collections import defaultdict, deque
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal, DecimalException, localcontext

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (
    QFormLayout, QFrame, QGridLayout, QHBoxLayout,
    QPushButton, QSplitter,
    QVBoxLayout, QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel, CardWidget, CheckBox, ComboBox, PrimaryPushButton,
    PushButton, ScrollArea, SpinBox, StrongBodyLabel, SwitchButton, TitleLabel,
)

from app.devices.rigol_dg1000z import (
    RigolBurstConfig, RigolChannelConfig, RigolCounterConfig, RigolCounterReading, RigolFrequencySweepConfig,
    RigolModulationConfig, RigolOutputConfig,
)
from app.devices.rigol_dg1000z.mtj_calculator import ActiveMtjLoadModel, ConstantResistanceModel
from app.devices.rigol_dg1000z.ui.load_estimate import SampleLoadEstimateWidget
from app.devices.rigol_dg1000z.ui.screen_preview import RigolScreenPreview
from app.devices.rigol_dg1000z.ui.voltage_meters import RigolMtjVoltageMetersCard
from app.domain.errors import SafetyViolation
from app.domain.manual_metadata import DeviceStateSnapshot, ManualMetadataValue
from app.domain.quick_controls import (
    _QUANTITY,
    QuickConfigureCommand,
    QuickControlCommand,
    step_quantity_text,
)
from app.domain.quantities import (
    DIMENSION_FREQUENCY, DIMENSION_RESISTANCE, DIMENSION_TIME, DIMENSION_VOLTAGE,
    format_quantity_auto, parse_quantity,
)
from app.safety.rigol_current import (
    quantize_rigol_frequency,
    quantize_rigol_level_pair,
    quantize_rigol_level_update,
    quantize_rigol_voltage,
    validate_rigol_frequency_sweep,
    validate_rigol_waveform,
)
from app.safety.quick_controls import quick_control_safety_bounds
from app.settings.models import StationSettings
from app.ui.common import line_edit as _line
from app.ui.dialogs import StationDialog, StationMessageBox as QMessageBox
from app.ui.widgets import FluentTabView, LimitField, NotificationBanner, SpectrumPlotWidget
from app.ui.widgets.quantity_editor import QuantityEditor
from app.ui.workers import DeviceController


@dataclass(frozen=True, slots=True)
class RigolConfigurationSnapshot:
    """Qt-independent carrier configuration shared by manual and plan editors."""

    channel: int = 1
    waveform: str = "SIN"
    time_mode: str = "Frequency"
    frequency: str = "1 kHz"
    level_mode: str = "Amplitude / Offset"
    high_level: str = "1 mV"
    low_level: str = "-1 mV"
    output_load: str = "HIGHZ"
    phase_deg: str = "0"
    square_duty_percent: str = "50"
    ramp_symmetry_percent: str = "50"
    pulse_width: str = "100 us"
    pulse_leading: str = "10 ns"
    pulse_trailing: str = "10 ns"
    output_polarity: str = "NORM"
    output_mode: str = "NORM"
    gate_polarity: str = "NORM"
    sync_enabled: bool = False
    sync_polarity: str = "NORM"
    sync_delay: str = "0 s"


@dataclass(frozen=True, slots=True)
class _EditorInputState:
    """Exact editable state of one QuantityEditor, including display unit and draft flags."""

    number: str
    unit: str
    is_draft: bool = False
    input_was_rejected: bool = False

    def text(self) -> str:
        return f"{self.number.strip()} {self.unit}".strip()


@dataclass(frozen=True, slots=True)
class _RigolAcState:
    """Editable AC carrier settings shared across SIN/SQU/RAMP/PULS/NOIS/USER."""

    time_mode: str = "Frequency"
    level_mode: str = "Amplitude / Offset"
    frequency: _EditorInputState = _EditorInputState("1", "kHz")
    period: _EditorInputState = _EditorInputState("1", "ms")
    vpp: _EditorInputState = _EditorInputState("2", "mV")
    offset: _EditorInputState = _EditorInputState("0", "mV")
    high_level: _EditorInputState = _EditorInputState("1", "mV")
    low_level: _EditorInputState = _EditorInputState("-1", "mV")
    phase_deg: str = "0"


@dataclass(frozen=True, slots=True)
class _RigolDcState:
    """Editable DC level kept independent from AC carrier settings."""

    offset: _EditorInputState = _EditorInputState("0", "mV")


@dataclass(frozen=True, slots=True)
class _RigolUiOperation:
    """Correlate an asynchronous controller completion with its UI request."""

    request_id: int
    operation: str
    channel: int | None
    purpose: str
    payload: object
    requested_output: bool | None = None


class _RigolFloatingControlsWindow(StationDialog):
    """Modeless host for the existing controls, with no second hardware writer."""

    closed = Signal()

    def __init__(self, panel: QWidget, parent: QWidget) -> None:
        super().__init__(parent, resizable=True)
        self.setObjectName("rigolFloatingControlsWindow")
        self.setWindowTitle("Rigol DG1032Z — control")
        self.setModal(False)
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.use_modal_shell_content()
        self.panel_layout = self.modal_content_layout(spacing=0)
        self.panel_layout.setContentsMargins(0, 0, 0, 0)
        self.panel_layout.addWidget(panel, 1)
        self.resize(1440, 960)

    def closeEvent(self, event) -> None:
        self.closed.emit()
        super().closeEvent(event)

    def reject(self) -> None:
        # Escape uses QDialog.reject() without delivering a close event.
        self.closed.emit()
        super().reject()


class RigolPage(QWidget):
    status = Signal(str)
    output_state_changed = Signal(str, str)
    quick_controls_requested = Signal()
    quick_setpoint_requested = Signal(str, str)
    quick_control_draft_changed = Signal(str, str)
    calculator_requested = Signal()
    manual_resistance_changed = Signal(int, str, str, str)

    LEVEL_MODE_AMPLITUDE_OFFSET = "Amplitude + Offset"
    LEVEL_MODE_HIGH_LOW = "High Level + Low Level (asymmetric)"
    FULL_CONFIGURATION_EFFECTS = (
        "Full waveform / shape apply: selected channel OUTPUT OFF; modulation, "
        "hardware sweep, burst, harmonics and waveform summing OFF; amplitude unit VPP. "
        "USER waveform also selects FREQ playback. Carrier, load, phase and applicable "
        "shape settings are written from this form. OUTPUT ON performs this full apply "
        "when the visible carrier has not already been confirmed."
    )
    LIVE_VOLTAGE_STEP = "1 mV"
    _SCREEN_REFRESH_OPERATIONS = frozenset({
        "configure", "quick_configure", "quick_setpoint", "configure_output", "set_output",
    })

    def __init__(self, controller: DeviceController, settings: StationSettings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._controller = controller
        self._station_settings = settings
        self._limit_fields: dict[QWidget, LimitField] = {}
        self._pending_output_enable = False
        self._pending_output_channel: int | None = None
        self._pending_output_request_id: int | None = None
        self._pending_output_stage: str | None = None
        self._pending_output_config: RigolOutputConfig | None = None
        self._next_ui_request_id = 0
        self._queued_ui_operations: dict[str, deque[_RigolUiOperation]] = defaultdict(deque)
        self._issuing_ui_operation: _RigolUiOperation | None = None
        self._issuing_ui_operation_was_queued = False
        self._confirmed_advanced_states: dict[int, dict[str, bool | None]] = {
            channel: {"modulation": None, "sweep": None, "burst": None}
            for channel in (1, 2)
        }
        self._confirmed_carrier_configs: dict[int, RigolChannelConfig | None] = {
            1: None,
            2: None,
        }
        self._confirmed_carrier_recorded_at: dict[int, datetime | None] = {
            1: None,
            2: None,
        }
        self._confirmed_output_configs: dict[int, RigolOutputConfig | None] = {
            1: None,
            2: None,
        }
        self._confirmed_output_recorded_at: dict[int, datetime | None] = {
            1: None,
            2: None,
        }
        self._confirmed_modulation_configs: dict[int, RigolModulationConfig | None] = {
            1: None,
            2: None,
        }
        self._confirmed_sweep_configs: dict[int, RigolFrequencySweepConfig | None] = {
            1: None,
            2: None,
        }
        self._confirmed_burst_configs: dict[int, RigolBurstConfig | None] = {
            1: None,
            2: None,
        }
        self._confirmed_advanced_recorded_at: dict[tuple[int, str], datetime | None] = {}
        self._pending_advanced_requests: dict[tuple[int, str], int] = {}
        self._device_state_value = "disconnected"
        self._output_states = {1: False, 2: False}
        self._output_state_known = {1: False, 2: False}
        self._last_counter_reading: RigolCounterReading | None = None
        self._last_counter_recorded_at: datetime | None = None
        self._execution_readbacks: dict[int, dict[str, object]] = {}
        self._last_execution_render = None
        self._execution_controlled = False
        self._control_window: _RigolFloatingControlsWindow | None = None
        self._control_placeholder: QWidget | None = None
        self._calculator_load_models: dict[int, ActiveMtjLoadModel] = {}
        self._syncing_from_calculator = False
        self._last_manual_r_signature: dict[int, tuple[str, str, str]] = {}
        self._page_layout = QVBoxLayout(self)
        self._page_layout.setContentsMargins(0, 0, 0, 0)
        self._control_panel = QWidget(self)
        self._page_layout.addWidget(self._control_panel)
        layout = QVBoxLayout(self._control_panel)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(14)

        self.hero_card = CardWidget()
        header = self.hero_card
        header.setObjectName("rigolHero")
        header_layout = QHBoxLayout(header)
        heading = QVBoxLayout()
        title = TitleLabel("Rigol DG1032Z")
        title.setObjectName("pageTitle")
        subtitle = CaptionLabel("Function generator · channel control and safe output activation")
        subtitle.setObjectName("muted")
        heading.addWidget(title)
        heading.addWidget(subtitle)
        header_layout.addLayout(heading, 1)
        self.execution_badge = CaptionLabel("SWEEP CONTROLLED", self.hero_card)
        self.execution_badge.setObjectName("executionControlBadge")
        self.execution_badge.setProperty("deviceState", "verified")
        self.execution_badge.hide()
        header_layout.addWidget(self.execution_badge)

        hero_actions = QGridLayout()
        hero_actions.setContentsMargins(0, 0, 0, 0)
        hero_actions.setHorizontalSpacing(8)
        hero_actions.setVerticalSpacing(6)

        self.live_control_switch = SwitchButton(self.hero_card)
        self.live_control_switch.setObjectName("rigolLiveControlSwitch")
        self.live_control_switch.setOnText("Live control")
        self.live_control_switch.setOffText("Live control")
        self.live_control_switch.setChecked(False)
        self.live_control_switch.setToolTip(
            "Enable Apply and Enter for individual changes to a verified carrier."
        )
        self.live_control_switch.checkedChanged.connect(self._live_control_toggled)
        hero_actions.addWidget(self.live_control_switch, 0, 0)

        self.quick_controls_button = PushButton("Quick controls...", self.hero_card)
        self.quick_controls_button.clicked.connect(self.quick_controls_requested)
        hero_actions.addWidget(self.quick_controls_button, 0, 1)

        self.load_calculator_button = PushButton("Load calculator", self.hero_card)
        self.load_calculator_button.setToolTip(
            "Open the read-only Rigol -> MTJ voltage and current calculator."
        )
        self.load_calculator_button.clicked.connect(self.calculator_requested)
        hero_actions.addWidget(self.load_calculator_button, 1, 0)

        self.open_floating_button = PushButton("Floating window", self.hero_card)
        self.open_floating_button.setAccessibleName("Open Rigol controls in a floating window")
        self.open_floating_button.setToolTip("Move Rigol controls to a separate window")
        self.open_floating_button.clicked.connect(self._toggle_floating_controls)
        hero_actions.addWidget(self.open_floating_button, 1, 1)
        header_layout.addLayout(hero_actions)

        self.device_led = BodyLabel("●")
        self.device_led.setObjectName("rigolLed")
        self.device_state = StrongBodyLabel("DISCONNECTED")
        self.device_state.setObjectName("rigolState")
        state_box = QVBoxLayout()
        state_line = QHBoxLayout()
        state_line.addWidget(self.device_led)
        state_line.addWidget(self.device_state)
        state_box.addLayout(state_line)
        self.capability_badge = CaptionLabel("Capabilities: awaiting identification")
        self.capability_badge.setObjectName("rigolBadge")
        state_box.addWidget(self.capability_badge)
        header_layout.addLayout(state_box)
        layout.addWidget(header)
        self.banner = NotificationBanner()
        layout.addWidget(self.banner)

        self.channel = ComboBox()
        self.channel.addItems(["1", "2"])
        self.waveform = ComboBox()
        self.waveform.addItems(["SIN", "SQU", "RAMP", "PULS", "NOIS", "USER", "DC"])
        self.waveform.setCurrentText("SIN")
        self.time_mode = ComboBox()
        self.time_mode.addItems(["Frequency", "Period"])
        self.frequency = QuantityEditor(
            "1 kHz", DIMENSION_FREQUENCY, ("Hz", "kHz", "MHz"), "Frequency", number_only=True,
        )
        self.period = QuantityEditor(
            "1 ms", DIMENSION_TIME, ("ns", "us", "ms", "s"), "Period", number_only=True,
        )
        self.level_mode = ComboBox()
        self.level_mode.addItems(
            [self.LEVEL_MODE_AMPLITUDE_OFFSET, self.LEVEL_MODE_HIGH_LOW]
        )
        self.level_mode.setCurrentText(self.LEVEL_MODE_AMPLITUDE_OFFSET)
        self.level_mode_hint = CaptionLabel(
            "Choose how voltage is entered. High/Low allows an asymmetric waveform "
            "directly; Amplitude/Offset describes the same levels as Vpp and center."
        )
        self.level_mode_hint.setWordWrap(True)
        self.level_mode_hint.setObjectName("muted")
        voltage_units = ("uV", "mV", "V")
        self.high_level = QuantityEditor("1 mV", DIMENSION_VOLTAGE, voltage_units, "High level", number_only=True)
        self.low_level = QuantityEditor("-1 mV", DIMENSION_VOLTAGE, voltage_units, "Low level", number_only=True)
        self.vpp = QuantityEditor("2 mV", DIMENSION_VOLTAGE, voltage_units, "Amplitude", number_only=True)
        self.offset = QuantityEditor("0 mV", DIMENSION_VOLTAGE, voltage_units, "Offset / DC level", number_only=True)
        self._live_editors = {
            self.frequency: "frequency", self.period: "frequency",
            self.high_level: "high_level", self.low_level: "low_level",
            self.vpp: "amplitude", self.offset: "offset",
        }
        self._channel_numeric_drafts: dict[int, dict[QuantityEditor, tuple[str, str, bool, bool]]] = {}
        self._channel_incomplete_forms: dict[int, RigolConfigurationSnapshot] = {}
        self._live_feedback: dict[int, str] = {}
        self._pending_live_setpoints: set[str] = set()
        self.combined_voltage_usage = _line("2 mV")
        self.combined_voltage_usage.setReadOnly(True)
        self.combined_voltage_usage.setObjectName("rigolCombinedVoltageUsage")
        self.combined_voltage_usage.setToolTip(
            "Current use of the shared Rigol voltage limit. For AC waveforms this "
            "is Vpp + |offset|; for DC it is |DC level|."
        )
        self.load = _line("HIGHZ")
        self.output_polarity = ComboBox()
        self.output_polarity.addItems(["NORM", "INV"])
        self.output_mode = ComboBox()
        self.output_mode.addItems(["NORM", "GAT"])
        self.gate_polarity = ComboBox()
        self.gate_polarity.addItems(["NORM", "INV"])
        self.sync_enabled = CheckBox("SYNC enabled", self)
        self.sync_polarity = ComboBox()
        self.sync_polarity.addItems(["NORM", "INV"])
        self.sync_delay = _line("0 s")
        self.phase = _line("0")
        self.duty = _line("50")
        self.ramp_symmetry = _line("50")
        self.pulse_width = _line("100 us")
        self.pulse_leading = _line("10 ns")
        self.pulse_trailing = _line("10 ns")
        self._level_syncing = False
        self._time_syncing = False
        self._switching_mode = False
        self._visible_form_channel = 1
        self._visible_form_waveform = "SIN"
        self._visible_mod_type = "AM"
        self._channel_form_snapshots: dict[int, RigolConfigurationSnapshot] = {
            1: RigolConfigurationSnapshot(channel=1),
            2: RigolConfigurationSnapshot(channel=2),
        }
        self._channel_ac_states: dict[int, _RigolAcState] = {
            1: _RigolAcState(),
            2: _RigolAcState(),
        }
        self._channel_dc_states: dict[int, _RigolDcState] = {
            1: _RigolDcState(),
            2: _RigolDcState(),
        }
        self._channel_mod_parameters: dict[tuple[int, str], str] = {}

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        self.control_tabs = FluentTabView(self)
        self.control_tabs.setObjectName("rigolControlTabs")

        configure = PrimaryPushButton("Validate and apply waveform")
        self.waveform_apply_button = configure
        self.basic_scroll = self._form_page(
            "Basic parameters",
            "Review the carrier, load and shape settings before applying the complete waveform.",
            (
                ("Channel", self.channel),
                ("Waveform", self.waveform),
                ("Time representation", self.time_mode),
                ("Frequency", self._bounded(self.frequency, "frequency")),
                ("Period", self.period),
                ("Voltage entry mode", self.level_mode),
                ("", self.level_mode_hint),
                ("High Level", self.high_level),
                ("Low Level", self.low_level),
                ("Amplitude (Vpp)", self.vpp),
                ("Offset / DC level", self.offset),
                (
                    "Shared voltage budget",
                    self._bounded(
                        self.combined_voltage_usage, "combined_voltage_limit"
                    ),
                ),
                ("Phase [deg]", self.phase),
            ),
            (configure,),
        )
        self.basic_form = self.basic_scroll.widget().findChild(QFormLayout)
        self.sample_load_estimate = SampleLoadEstimateWidget(self.basic_scroll.widget())
        basic_layout = self.basic_scroll.widget().layout()
        self.live_control_hint = CaptionLabel(
            "Press Enter or Apply to send one value. Unit changes preserve the physical value."
        )
        self.live_control_hint.setWordWrap(True)
        self.live_control_hint.setObjectName("muted")
        basic_layout.insertWidget(2, self.live_control_hint)
        basic_layout.insertWidget(basic_layout.count() - 1, self.sample_load_estimate)
        shape_apply = PrimaryPushButton("Apply shape parameters")
        self.shape_scroll = self._form_page(
            "Waveform shape",
            "Only parameters applicable to the selected waveform are shown.",
            (
                ("Duty [%] · SQU", self.duty),
                ("Symmetry [%] · RAMP", self.ramp_symmetry),
                ("Pulse width · PULS", self.pulse_width),
                ("Pulse leading edge · PULS", self.pulse_leading),
                ("Pulse trailing edge · PULS", self.pulse_trailing),
            ),
            (shape_apply,),
        )
        self.shape_form = self.shape_scroll.widget().findChild(QFormLayout)

        configure_output = PrimaryPushButton("Apply output path")
        self.sync_phases_button = PushButton("Synchronize CH1/CH2 phases")
        self.sync_phases_button.setEnabled(False)
        self.output_on = PushButton("OUTPUT ON")
        self.output_on.setCheckable(True)
        self.output_off = PushButton("OUTPUT OFF")
        self.output_on.setEnabled(False)
        self.output_off.setEnabled(False)
        self.output_action_bar = CardWidget(self)
        self.output_action_bar.setObjectName("rigolOutputActionBar")
        output_action_layout = QHBoxLayout(self.output_action_bar)
        output_action_layout.setContentsMargins(12, 8, 12, 8)
        self.output_action_context = StrongBodyLabel("Physical output · CH1")
        self.output_action_context.setObjectName("sectionTitle")
        self.output_channel_state = StrongBodyLabel("CH1 OUTPUT UNKNOWN")
        self.output_channel_state.setProperty("outputState", "neutral")
        output_action_note = CaptionLabel(
            "OFF is always available. ON validates the visible waveform first."
        )
        output_action_note.setObjectName("muted")
        output_action_layout.addWidget(self.output_action_context)
        output_action_layout.addWidget(self.output_channel_state)
        output_action_layout.addWidget(output_action_note, 1)
        output_action_layout.addWidget(self.output_on)
        output_action_layout.addWidget(self.output_off)
        # Keep de-energising controls visible independently of the selected
        # configuration tab; operators must not hunt for OUTPUT OFF.
        layout.insertWidget(2, self.output_action_bar)
        self.output_scroll = self._form_page(
            "Output path and SYNC",
            "OUTPUT ON validates and applies the visible channel settings, confirms "
            "the output is OFF, then enables the selected output.",
            (
                ("Generator load setting", self.load),
                ("Output polarity", self.output_polarity),
                ("Output mode", self.output_mode),
                ("Gate polarity", self.gate_polarity),
                ("", self.sync_enabled),
                ("SYNC polarity", self.sync_polarity),
                ("SYNC delay", self.sync_delay),
            ),
            (
                configure_output,
                self.sync_phases_button,
            ),
        )

        self.advanced = FluentTabView(self)
        self.advanced.setObjectName("rigolAdvancedTabs")
        self.advanced.addTab(self._modulation_tab(), "Modulation")
        self.advanced.addTab(self._sweep_tab(), "Sweep")
        self.advanced.addTab(self._burst_tab(), "Burst")
        self.advanced.addTab(self._counter_tab(), "Counter")
        for index in range(self.advanced.count()):
            self.advanced.setTabEnabled(index, False)

        self.control_tabs.addTab(self.basic_scroll, "Basic")
        self.control_tabs.addTab(self.shape_scroll, "Shape")
        self.control_tabs.addTab(self.output_scroll, "Output")
        self.control_tabs.addTab(self.advanced, "Advanced")
        splitter.addWidget(self.control_tabs)

        insight = QWidget()
        insight_layout = QVBoxLayout(insight)
        insight_layout.setContentsMargins(10, 0, 0, 0)
        insight_layout.setSpacing(10)
        self.voltage_meters = RigolMtjVoltageMetersCard(insight)
        self.voltage_meters.calculator_requested.connect(self.calculator_requested)
        self.voltage_meters.resistance_edited.connect(self._quick_resistance_changed)
        self.voltage_meters.unlink_requested.connect(self._unlink_calculator_curve)
        self.sample_load_estimate.unlink_requested.connect(self._unlink_calculator_curve)
        self.sample_load_estimate.calculator_requested.connect(self.calculator_requested)
        insight_layout.addWidget(self.voltage_meters)
        self.preview_title = StrongBodyLabel("Waveform preview")
        self.preview_title.setObjectName("sectionTitle")
        waveform_preview = QWidget()
        waveform_preview_layout = QVBoxLayout(waveform_preview)
        waveform_preview_layout.setContentsMargins(0, 0, 0, 0)
        waveform_preview_layout.addWidget(self.preview_title)
        self.preview_plot = SpectrumPlotWidget(legend=False)
        self.preview_plot.set_labels(x="Normalized period", x_unit="", y="Voltage", y_unit="V")
        self.preview_plot.setMinimumHeight(140)
        waveform_preview_layout.addWidget(self.preview_plot, 1)
        self.preview_tabs = FluentTabView(insight)
        self.preview_tabs.setObjectName("rigolPreviewTabs")
        self.preview_tabs.addTab(waveform_preview, "Waveform")
        self.screen_preview = RigolScreenPreview(controller, self.preview_tabs)
        self.preview_tabs.addTab(self.screen_preview, "Rigol screen")
        insight_layout.addWidget(self.preview_tabs, 1)

        self.safety_card = CardWidget()
        safety = self.safety_card
        safety.setObjectName("rigolSafetyCard")
        safety_layout = QVBoxLayout(safety)
        safety_title = StrongBodyLabel("Load safety")
        safety_title.setObjectName("sectionTitle")
        safety_layout.addWidget(safety_title)
        self.estimate = BodyLabel("Estimated current: —")
        self.estimate.setObjectName("muted")
        self.estimate.setWordWrap(True)
        safety_layout.addWidget(self.estimate)
        warning = BodyLabel(
            "⚠ Conservative hardware bound from the Rigol 50 Ω source model; "
            "it does not assume or require a fixed MTJ impedance."
        )
        warning.setObjectName("rigolWarning")
        warning.setWordWrap(True)
        safety_layout.addWidget(warning)
        insight_layout.addWidget(safety)
        splitter.addWidget(insight)
        splitter.setStretchFactor(0, 5)
        splitter.setStretchFactor(1, 4)
        splitter.setSizes([620, 500])
        self.configuration_effects = BodyLabel(self.FULL_CONFIGURATION_EFFECTS, self)
        self.configuration_effects.setObjectName("rigolConfigurationEffects")
        self.configuration_effects.setWordWrap(True)
        layout.addWidget(self.configuration_effects)
        layout.addWidget(splitter, 1)

        configure.clicked.connect(self.configure)
        shape_apply.clicked.connect(lambda: self.configure(allow_live=False))
        configure_output.clicked.connect(self.configure_output)
        self.sync_phases_button.clicked.connect(lambda: self._controller.call("synchronize_phases"))
        for editor in self._live_editors:
            editor.commit_requested.connect(
                lambda field=editor: self._commit_live_value(field)
            )
            editor.enable_explicit_arrow_steps()
            editor.step_requested.connect(
                lambda direction, repeated, field=editor: self._step_live_value(field, direction, repeated)
            )
            editor.textChanged.connect(self._refresh_live_value_controls)
        self.output_on.clicked.connect(lambda: self.request_output(True))
        self.output_off.clicked.connect(lambda: self.request_output(False))
        controller.request.connect(self._controller_request_queued)
        controller.result.connect(self._result)
        controller.error.connect(self._error)
        controller.state_changed.connect(self._device_state_changed)
        self.waveform.currentTextChanged.connect(self._waveform_changed)
        self.level_mode.currentTextChanged.connect(self._level_representation_changed)
        self.time_mode.currentTextChanged.connect(self._time_representation_changed)
        self.channel.currentTextChanged.connect(self._update_preview)
        self.channel.currentTextChanged.connect(self._selected_output_channel_changed)
        self.channel.currentTextChanged.connect(self._refresh_rigol_limits)
        for field in (self.frequency, self.period, self.high_level, self.low_level, self.vpp, self.offset, self.duty, self.ramp_symmetry, self.pulse_width):
            field.textChanged.connect(self._update_preview)
        for field in (self.high_level, self.low_level, self.vpp, self.offset):
            field.textChanged.connect(self._update_combined_voltage_usage)
        self.sample_load_estimate.inputs_changed.connect(self._update_sample_load_estimate)
        self.load.textChanged.connect(self._update_sample_load_estimate)
        self.output_mode.currentTextChanged.connect(self._update_sample_load_estimate)
        for checkbox in (self.mod_enabled, self.sweep_enabled, self.burst_enabled):
            checkbox.stateChanged.connect(self._update_sample_load_estimate)
        self.level_mode.currentTextChanged.connect(self._update_combined_voltage_usage)
        self.load_settings_defaults()
        self._update_dynamic_controls()
        self._update_combined_voltage_usage()
        self._update_preview()
        self._refresh_confirmed_advanced_controls()
        self._refresh_rigol_output_controls()
        self._install_rigol_help(
            configure=configure,
            shape_apply=shape_apply,
            configure_output=configure_output,
            output_on=self.output_on,
            output_off=self.output_off,
        )

    def _toggle_floating_controls(self) -> None:
        if self._control_window is not None:
            self._control_window.close()
            return
        self._page_layout.removeWidget(self._control_panel)
        placeholder = CardWidget(self)
        placeholder.setObjectName("rigolFloatingControlsPlaceholder")
        layout = QVBoxLayout(placeholder)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.addWidget(StrongBodyLabel("Rigol controls are open in a floating window", placeholder))
        note = BodyLabel("The same controls, output state and safety actions remain available there.", placeholder)
        note.setWordWrap(True)
        layout.addWidget(note)
        self.show_floating_button = PushButton("Show floating window", placeholder)
        self.show_floating_button.clicked.connect(self._show_floating_controls)
        layout.addWidget(self.show_floating_button)
        self.dock_controls_button = PushButton("Dock panel", placeholder)
        self.dock_controls_button.clicked.connect(self._toggle_floating_controls)
        layout.addWidget(self.dock_controls_button)
        layout.addStretch(1)
        self._page_layout.addWidget(placeholder)
        self._control_placeholder = placeholder
        window = _RigolFloatingControlsWindow(self._control_panel, self)
        self._control_window = window
        window.closed.connect(self._dock_controls)
        self.open_floating_button.setText("Dock panel")
        self.open_floating_button.setAccessibleName("Dock Rigol controls to the main page")
        self.open_floating_button.setToolTip("Return Rigol controls to the main page")
        self._control_panel.show()
        self._show_floating_controls()

    def _show_floating_controls(self) -> None:
        if self._control_window is not None:
            if self._control_window.isMinimized():
                self._control_window.showNormal()
            else:
                self._control_window.show()
            self._control_window.raise_()
            self._control_window.activateWindow()

    def _dock_controls(self) -> None:
        window, self._control_window = self._control_window, None
        if window is None:
            return
        window.panel_layout.removeWidget(self._control_panel)
        self._page_layout.addWidget(self._control_panel)
        self._control_panel.show()
        if self._control_placeholder is not None:
            self._page_layout.removeWidget(self._control_placeholder)
            self._control_placeholder.hide()
            self._control_placeholder.deleteLater()
            self._control_placeholder = None
        self.open_floating_button.setText("Floating window")
        self.open_floating_button.setAccessibleName("Open Rigol controls in a floating window")
        self.open_floating_button.setToolTip("Move Rigol controls to a separate window")
        window.deleteLater()

    def _active_output_selected(self) -> bool:
        channel = int(self.channel.currentText())
        return self._output_state_known[channel] and self._output_states[channel]

    def _is_device_connected(self) -> bool:
        return self._device_state_value in {
            "connected",
            "verified",
            "output_off",
            "output_on",
            "compliance",
        }

    @property
    def live_control_enabled(self) -> bool:
        return self.live_control_switch.isChecked()

    def set_live_control_enabled(self, enabled: bool) -> None:
        self.live_control_switch.setChecked(enabled)

    def _live_control_toggled(self, enabled: bool) -> None:
        self._stop_live_arrow_repeats()
        self._live_feedback.clear()
        self.screen_preview.set_live_control_enabled(enabled)
        self._refresh_live_value_controls()
        self.status.emit(
            "Rigol live control selected. Follow the instructions in Basic parameters."
            if enabled else "Rigol live control disabled. Full configuration is available with OUTPUT OFF."
        )

    def _refresh_live_value_controls(self) -> None:
        channel = int(self.channel.currentText())
        blocker = self._live_value_blocker(channel)
        enabled = self.live_control_enabled and not blocker
        draft_hint = ""
        invalid_draft = False
        for editor in self._live_editors:
            error = ""
            if editor.is_draft:
                try:
                    editor.value_si()
                except ValueError as exc:
                    error = str(exc)
                if self.basic_form.isRowVisible(self._row_widget(editor)) and (error or not draft_hint):
                    invalid_draft = bool(error)
                    action = "Press Enter or Apply to send it." if enabled else "Use Validate and apply waveform with OUTPUT OFF."
                    draft_hint = f"{editor.number.accessibleName()}: {error or f'Draft. {action}'}"
            editor.apply.setEnabled(enabled and not error)
        active = self._active_output_selected()
        self.waveform_apply_button.setText("Apply live value" if active else "Validate and apply waveform")
        self.waveform_apply_button.setToolTip(
            "Apply one carrier value while OUTPUT is ON. Requires Live control." if active
            else "Validate and apply the complete waveform with OUTPUT OFF."
        )
        self.live_control_hint.setVisible(self.live_control_enabled or bool(draft_hint))
        if invalid_draft or not self.live_control_enabled:
            hint = draft_hint
        else:
            hint = blocker or draft_hint or self._live_feedback.get(
                channel, "Enter or Apply sends one value. For voltage, tap or hold an arrow key for 1 mV steps.",
            )
        self.live_control_hint.setText(hint)

    def _live_value_blocker(self, channel: int) -> str:
        if self._execution_controlled:
            return "Live changes are unavailable during a sweep."
        if self._pending_output_channel is not None:
            return f"Wait for the CH{self._pending_output_channel} output operation to finish."
        if not self._is_device_connected():
            return "Connect Rigol from Instrument connection to enable live changes."
        if self._device_state_value not in {"output_off", "output_on"} or not self._output_state_known[channel]:
            return f"CH{channel} output state is unknown. Use OUTPUT OFF to request confirmation."
        if self._confirmed_carrier_configs[channel] is None:
            action = "Turn OUTPUT OFF, then click" if self._output_states[channel] else "Click"
            return f"CH{channel} waveform needs verification. {action} Validate and apply waveform."
        return ""

    def quick_control_draft_snapshot(self) -> dict[str, str]:
        """Return all visible/basic channel drafts with explicit units."""

        values: dict[str, str] = {}
        visible_channel = int(self.channel.currentText())
        for channel in (1, 2):
            snapshot = self.configuration_snapshot_for(channel)
            ac_state = self._channel_ac_states.get(channel)
            high = parse_quantity(snapshot.high_level, DIMENSION_VOLTAGE).si_value
            low = parse_quantity(snapshot.low_level, DIMENSION_VOLTAGE).si_value
            if channel == visible_channel:
                if snapshot.waveform.upper() in {"DC", "NOIS"}:
                    freq_text = (
                        ac_state.frequency.text()
                        if ac_state is not None
                        else self.frequency.text()
                    )
                else:
                    freq_text = (
                        snapshot.frequency
                        if snapshot.time_mode == "Period"
                        else self.frequency.text()
                    )
                values[f"rigol.{channel}.frequency"] = freq_text
                values[f"rigol.{channel}.high_level"] = self.high_level.text().strip()
                values[f"rigol.{channel}.low_level"] = self.low_level.text().strip()
                values[f"rigol.{channel}.amplitude"] = self.vpp.text().strip()
                values[f"rigol.{channel}.offset"] = self.offset.text().strip()
            else:
                if snapshot.waveform.upper() in {"DC", "NOIS"} and ac_state is not None:
                    values[f"rigol.{channel}.frequency"] = ac_state.frequency.text()
                else:
                    values[f"rigol.{channel}.frequency"] = snapshot.frequency
                values[f"rigol.{channel}.high_level"] = snapshot.high_level
                values[f"rigol.{channel}.low_level"] = snapshot.low_level
                values[f"rigol.{channel}.amplitude"] = format_quantity_auto(
                    high - low, DIMENSION_VOLTAGE
                )
                values[f"rigol.{channel}.offset"] = format_quantity_auto(
                    (high + low) / 2.0, DIMENSION_VOLTAGE
                )
        return values

    def quick_control_draft_changed_from_coordinator(
        self, target: str, text: str, source: str
    ) -> None:
        """Project Quick Controls/readback drafts without claiming hardware proof."""

        if source == "device_card" or not target.startswith("rigol."):
            return
        parts = target.split(".")
        if len(parts) != 3 or parts[1] not in {"1", "2"}:
            return
        channel = int(parts[1])
        field = parts[2]
        projection_source = source == "quick_controls"
        if field not in {
            "frequency",
            "high_level",
            "low_level",
            "amplitude",
            "offset",
        }:
            return
        if channel == int(self.channel.currentText()) and (
            source == "readback" or any(editor.is_draft for editor in self._related_editors(field))
        ):
            return
        if channel != int(self.channel.currentText()):
            snapshot = self.configuration_snapshot_for(channel)
            if (snapshot.waveform == "DC" and field != "offset") or (
                snapshot.waveform == "NOIS" and field == "frequency"
            ):
                return
            updated = self._snapshot_with_quick_value(snapshot, field, text)
            self._channel_form_snapshots[channel] = updated
            if snapshot.waveform.upper() == "DC":
                self._channel_dc_states[channel] = _RigolDcState(
                    offset=self._editor_state_from_text(
                        text, DIMENSION_VOLTAGE, ("uV", "mV", "V"), "mV"
                    )
                )
            else:
                try:
                    dim = DIMENSION_FREQUENCY if field == "frequency" else DIMENSION_VOLTAGE
                    self._update_cached_ac_value(
                        channel, field, parse_quantity(text, dim).si_value
                    )
                except ValueError:
                    pass
            if projection_source:
                self._publish_quick_control_snapshot(channel)
            return
        waveform = self.waveform.currentText()
        if (waveform == "DC" and field != "offset") or (waveform == "NOIS" and field == "frequency"):
            return
        if waveform == "DC":
            self.offset.setText(text)
            self._capture_dc_state(channel)
        elif field == "frequency":
            self.frequency.setText(text)
            self._sync_period_from_frequency()
            self._capture_ac_state(channel)
        elif field == "high_level":
            self.high_level.setText(text)
            self._sync_vpp_offset_from_levels()
            self._capture_ac_state(channel)
        elif field == "low_level":
            self.low_level.setText(text)
            self._sync_vpp_offset_from_levels()
            self._capture_ac_state(channel)
        elif field == "amplitude":
            self.vpp.setText(text)
            self._sync_levels_from_vpp_offset()
            self._capture_ac_state(channel)
        else:
            self.offset.setText(text)
            self._sync_levels_from_vpp_offset()
            self._capture_ac_state(channel)
        if projection_source:
            self._publish_quick_control_snapshot(channel)

    def quick_control_hardware_request(
        self, target: str, text: str, state: str, *, live_only: bool = False,
    ) -> tuple[str, object]:
        """Build the safe OFF configuration or ON live-update operation."""

        parts = target.split(".")
        if len(parts) != 3 or parts[0] != "rigol" or parts[1] not in {"1", "2"}:
            raise ValueError(f"Unsupported Rigol quick-control target {target!r}.")
        _device, channel_text, field = parts
        if field not in {"frequency", "high_level", "low_level", "amplitude", "offset"}:
            raise ValueError(f"Unsupported Rigol quick-control target {target!r}.")
        channel = int(channel_text)
        normalized_state = str(state).strip().lower()
        channel_output_on = (
            self._output_state_known[channel] and self._output_states[channel]
        )
        if live_only:
            if not self.live_control_enabled:
                raise SafetyViolation("Enable Live control before sending an individual value.")
            blocker = self._live_value_blocker(channel)
            if blocker:
                raise SafetyViolation(blocker)
        if live_only or (normalized_state == "output_on" and channel_output_on):
            if self._confirmed_carrier_configs[channel] is None:
                raise SafetyViolation(
                    f"Rigol CH{channel} has no carrier configuration verified by the card; "
                    "turn OUTPUT OFF and apply the waveform before live quick control."
                )
            dimension = DIMENSION_FREQUENCY if field == "frequency" else DIMENSION_VOLTAGE
            parse_quantity(text, dimension)
            snapshot = self.configuration_snapshot_for(channel)
            updated = self._snapshot_with_quick_value(snapshot, field, text)
            candidate = self._channel_config_from_snapshot(updated, update_baseline=self._confirmed_carrier_configs[channel])
            if not self._only_quick_field_changed(self._confirmed_carrier_configs[channel], candidate, field):
                raise SafetyViolation(
                    "The visible Rigol waveform, load, shape or other voltage control differs from the confirmed carrier. "
                    "Turn OUTPUT OFF and apply the changed settings before live control."
                )
            return "quick_setpoint", QuickControlCommand(target, text)
        if normalized_state == "output_on" and not self._output_state_known[channel]:
            raise SafetyViolation(
                f"Rigol CH{channel} OUTPUT is not individually confirmed."
            )
        if normalized_state not in {"output_off", "output_on"}:
            raise SafetyViolation(
                "Rigol quick control requires a confirmed OUTPUT OFF or OUTPUT ON state."
            )
        snapshot = self.configuration_snapshot_for(channel)
        updated = self._snapshot_with_quick_value(snapshot, field, text)
        confirmed = self._confirmed_carrier_configs[channel]
        config = self._channel_config_from_snapshot(updated, update_baseline=confirmed)
        if confirmed is not None and self._only_quick_field_changed(confirmed, config, field):
            # An OFF output does not require rebuilding an already verified
            # carrier on every slider/key step. The adapter still validates
            # the baseline, limits and actual output state before the write.
            return "quick_setpoint", QuickControlCommand(target, text)
        has_numeric_drafts = (
            any(editor.is_draft for editor in self._active_mode_live_editors())
            if channel == int(self.channel.currentText())
            else bool(self._channel_numeric_drafts.get(channel))
        )
        if has_numeric_drafts:
            raise SafetyViolation(
                f"Rigol CH{channel} has unfinished numeric edits. Review them and apply the waveform with OUTPUT OFF."
            )
        return "quick_configure", QuickConfigureCommand(target, self._channel_config_from_snapshot(updated))

    @staticmethod
    def _only_quick_field_changed(
        before: RigolChannelConfig, after: RigolChannelConfig, field: str | None,
    ) -> bool:
        ignored = {"changed_fields"}
        if before.waveform.upper() == after.waveform.upper() and before.waveform.upper() in {"DC", "NOIS"}:
            ignored.update({"frequency_hz", "phase_deg"})
        if field == "frequency":
            ignored.add("frequency_hz")
        elif field is not None:
            ignored.update({"high_level_v", "low_level_v"})
            if before.waveform.upper() != "DC":
                preserved = {
                    "high_level": (before.low_level_v, after.low_level_v),
                    "low_level": (before.high_level_v, after.high_level_v),
                    "amplitude": (before.high_level_v + before.low_level_v,
                                  after.high_level_v + after.low_level_v),
                    "offset": (before.high_level_v - before.low_level_v,
                               after.high_level_v - after.low_level_v),
                }[field]
                if not math.isclose(*preserved, rel_tol=1e-9, abs_tol=1e-12):
                    return False
        for name in RigolChannelConfig.__dataclass_fields__:
            if name in ignored:
                continue
            first, second = getattr(before, name), getattr(after, name)
            if name == 'frequency_hz':
                equal = quantize_rigol_frequency(first) == quantize_rigol_frequency(second)
            elif isinstance(first, (int, float)) and isinstance(second, (int, float)):
                equal = math.isclose(first, second, rel_tol=1e-12, abs_tol=0.)
            else:
                equal = first == second
            if not equal:
                return False
        return True

    def quick_control_configuration_verified(
        self, target: str, command: object
    ) -> None:
        """Cache the carrier configuration verified by an OUTPUT-OFF apply."""

        if not isinstance(command, QuickConfigureCommand):
            return
        config = command.configuration
        if (
            command.target != target
            or not isinstance(config, RigolChannelConfig)
            or config.channel not in {1, 2}
        ):
            return
        self._cache_applied_carrier(config)
        self._refresh_confirmed_advanced_controls()

    def _cache_applied_carrier(self, requested: RigolChannelConfig) -> None:
        """A successful apply confirms the wire representation, not raw digits."""
        high, low = quantize_rigol_level_pair(requested.high_level_v, requested.low_level_v, waveform=requested.waveform)
        applied = replace(requested, high_level_v=high, low_level_v=low,
                          frequency_hz=quantize_rigol_frequency(requested.frequency_hz))
        self._confirmed_carrier_configs[requested.channel] = applied
        timestamps = getattr(self, "_confirmed_carrier_recorded_at", None)
        if isinstance(timestamps, dict):
            timestamps[requested.channel] = datetime.now(UTC)
        waveform_upper = requested.waveform.upper()
        offset_q = quantize_rigol_voltage((high + low) / 2)
        if waveform_upper == "DC":
            self._update_cached_dc_value(requested.channel, offset_q)
        else:
            self._update_cached_ac_carrier(requested.channel, applied)
        if requested.channel != int(self.channel.currentText()):
            return
        self._refresh_live_value_controls()
        try:
            if self._visible_channel_config() != requested:
                return  # Keep a newer in-flight draft; do not label it confirmed.
        except (ValueError, SafetyViolation):
            return
        previous_sync = self._level_syncing
        self._level_syncing = True
        try:
            if waveform_upper == "DC":
                # Keep AC HighL/LowL/Vpp/Frequency untouched when confirming DC.
                self.offset.set_value_si(offset_q)
            else:
                self.high_level.set_value_si(high)
                self.low_level.set_value_si(low)
                # The applied waveform is programmed as Vpp and offset. Render
                # those wire values without float noise from the derived endpoints.
                self.offset.set_value_si(offset_q)
                self.vpp.set_value_si(quantize_rigol_voltage(high - low))
                if waveform_upper != "NOIS":
                    self.frequency.set_value_si(applied.frequency_hz)
                    self._sync_period_from_frequency()
        finally:
            self._level_syncing = previous_sync
        if waveform_upper == "DC":
            self._capture_dc_state(requested.channel)
        else:
            self._capture_ac_state(requested.channel, waveform=waveform_upper)
        self._update_preview()
        self._publish_quick_control_snapshot(requested.channel)

    def _publish_quick_control_snapshot(self, channel: int) -> None:
        try:
            values = self.quick_control_draft_snapshot()
        except (TypeError, ValueError):
            return
        prefix = f"rigol.{channel}."
        for target, text in values.items():
            if target.startswith(prefix):
                self.quick_control_draft_changed.emit(target, text)

    def _snapshot_with_quick_value(
        self,
        snapshot: RigolConfigurationSnapshot,
        field: str,
        text: str,
    ) -> RigolConfigurationSnapshot:
        if snapshot.waveform.upper() == "DC" and field != "offset":
            raise SafetyViolation("DC supports only Offset / DC level; AC controls are not DC setpoints.")
        if field == "frequency":
            if snapshot.waveform.upper() == "NOIS":
                raise SafetyViolation("Noise waveforms have no frequency setpoint.")
            return replace(snapshot, frequency=text)
        high = parse_quantity(snapshot.high_level, DIMENSION_VOLTAGE).si_value
        low = parse_quantity(snapshot.low_level, DIMENSION_VOLTAGE).si_value
        value = parse_quantity(text, DIMENSION_VOLTAGE).si_value
        if snapshot.waveform == "DC":
            high = low = value
        elif field == "high_level":
            high = value
        elif field == "low_level":
            low = value
        elif field == "amplitude":
            offset = (high + low) / 2.0
            amplitude = value
            high, low = offset + amplitude / 2.0, offset - amplitude / 2.0
        elif field == "offset":
            amplitude = high - low
            offset = value
            high, low = offset + amplitude / 2.0, offset - amplitude / 2.0
        preferred = (
            "mV"
            if ("mV" in text or "mV" in snapshot.high_level or "mV" in snapshot.low_level)
            else ("V" if ("V" in text or "V" in snapshot.high_level) else None)
        )
        return replace(
            snapshot,
            high_level=self._format_voltage(high, preferred_unit=preferred),
            low_level=self._format_voltage(low, preferred_unit=preferred),
        )

    def _stop_live_arrow_repeats(self) -> None:
        for editor in self._live_editors:
            editor.stop_arrow_repeat()

    def _step_live_value(self, editor: QuantityEditor, direction: int, repeated: bool) -> None:
        channel = int(self.channel.currentText())
        if not self.live_control_enabled or not self.basic_form.isRowVisible(self._row_widget(editor)):
            editor.stop_arrow_repeat()
            return
        blocker = self._live_value_blocker(channel)
        if blocker:
            editor.stop_arrow_repeat()
            self.banner.show_message(blocker, severity="warning")
            return
        if repeated and self._pending_live_setpoints:
            return  # Skip ticks while the worker catches up. Never enqueue missed steps.
        try:
            baseline = self._confirmed_carrier_configs[channel]
            displayed = editor.value_si()
            if editor.is_draft:
                editor.stop_arrow_repeat()
                self.banner.show_message("Press Enter or Apply to send the edited value before stepping.", severity="warning")
                return
            field = self._live_editors[editor]
            if field == "frequency":
                displayed_hz = self._frequency_from_period(displayed) if editor is self.period else displayed
                matches = quantize_rigol_frequency(displayed_hz) == quantize_rigol_frequency(baseline.frequency_hz)
                step = None
            else:
                high, low = baseline.high_level_v, baseline.low_level_v
                applied = {"high_level": high, "low_level": low, "amplitude": high - low,
                           "offset": (high + low) / 2}[field]
                matches = math.isclose(displayed, applied, rel_tol=1e-9, abs_tol=1e-12)
                step = self.LIVE_VOLTAGE_STEP
            if not matches:
                if not repeated:
                    self.banner.show_message("Wait for the previous change or press Enter to apply the displayed value.", severity="warning")
                return
            text, _ = step_quantity_text(editor.text(), editor.dimension, direction, step_text=step)
        except (ValueError, SafetyViolation) as exc:
            editor.stop_arrow_repeat()
            self.banner.show_message(str(exc), severity="warning")
            return
        self._commit_live_value(editor, explicit_value=text)

    def _commit_live_value(self, editor: QuantityEditor, *, explicit_value: str | None = None) -> None:
        field = self._live_editors[editor]
        if not self.basic_form.isRowVisible(self._row_widget(editor)):
            return
        channel = int(self.channel.currentText())
        if not self.live_control_enabled:
            return
        try:
            if explicit_value is None:
                explicit_value = editor.committed_text()
            text = explicit_value
            if editor is self.period:
                period_s = parse_quantity(explicit_value, DIMENSION_TIME).si_value
                text = f"{self._frequency_from_period(period_s):.15g} Hz"
            target = f"rigol.{channel}.{field}"
            self.quick_control_hardware_request(
                target, text, self._device_state_value, live_only=True,
            )
        except (ValueError, SafetyViolation) as exc:
            editor.stop_arrow_repeat()
            self.banner.show_message(
                f"Rigol CH{channel}: change rejected before hardware traffic. {exc}",
                severity="error",
                timeout_ms=12_000,
            )
            return
        editor.setText(explicit_value)
        self.quick_setpoint_requested.emit(target, text)

    def quick_setpoint_state_changed(self, target: str, state: str, detail: str) -> None:
        if not target.startswith("rigol."):
            return
        parts = target.split(".")
        if len(parts) == 3 and parts[1] in {"1", "2"} and state in {"pending", "applying", "applied", "draft", "rejected"}:
            if state in {"pending", "applying"}:
                self._pending_live_setpoints.add(target)
            else:
                self._pending_live_setpoints.discard(target)
                if state in {"draft", "rejected"}:
                    self._stop_live_arrow_repeats()
            channel = int(parts[1])
            self._live_feedback[channel] = detail
            if channel == int(self.channel.currentText()):
                self._refresh_live_value_controls()
        if state == "rejected":
            self.banner.show_message(
                f"Active Rigol change rejected: {detail}",
                severity="error",
                timeout_ms=15_000,
            )
        elif state == "applied":
            self.status.emit(f"Rigol: {detail}")

    def quick_setpoint_value_read(self, target: str, value_si: float) -> None:
        parts = target.split(".")
        if len(parts) != 3 or parts[0] != "rigol" or parts[1] not in {"1", "2"}:
            return
        channel = int(parts[1])
        field = parts[2]
        self._record_confirmed_quick_readback(channel, field, value_si)
        if parts[1] != self.channel.currentText():
            return
        visible_waveform = self.waveform.currentText().upper()
        confirmed_configs = getattr(self, "_confirmed_carrier_configs", None)
        confirmed = (
            confirmed_configs.get(channel)
            if isinstance(confirmed_configs, dict)
            else None
        )
        source_waveform = (
            confirmed.waveform.upper() if confirmed is not None else visible_waveform
        )
        # Never let DC placeholder readback values (e.g. 1 Hz frequency or 0 Vpp)
        # or NOIS frequency placeholders overwrite remembered AC settings, and
        # never let a late readback from the previous mode clobber a switched view.
        if source_waveform == "DC":
            if field != "offset":
                return
            self._update_cached_dc_value(channel, value_si)
            if visible_waveform != "DC":
                return
            if self.offset.is_draft:
                return
            self.offset.set_value_si(value_si)
            self._capture_dc_state(channel)
            return
        if source_waveform == "NOIS" and field == "frequency":
            return
        if visible_waveform == "DC":
            self._update_cached_ac_value(channel, field, value_si)
            return
        if visible_waveform == "NOIS" and field == "frequency":
            self._update_cached_ac_value(channel, field, value_si)
            return
        editors = self._related_editors(field)
        if not editors or any(editor.is_draft for editor in editors):
            return

        if field == "frequency":
            self.frequency.set_value_si(value_si)
            # Keep the written step size if the period already represents this
            # frequency at the instrument's programming resolution.
            if (self.time_mode.currentText() != "Period" or not self._period_matches_frequency(value_si)):
                self._sync_period_from_frequency()
        else:
            editor = next(editor for editor in editors if self._live_editors[editor] == field)
            editor.set_value_si(value_si)
            if field in {"high_level", "low_level"}:
                self._sync_vpp_offset_from_levels()
            else:
                self._sync_levels_from_vpp_offset()
        self._capture_ac_state(channel)

    def _active_mode_live_editors(self) -> tuple[QuantityEditor, ...]:
        waveform = self.waveform.currentText().upper()
        if waveform == "DC":
            return (self.offset,)
        if waveform == "NOIS":
            return (self.high_level, self.low_level, self.vpp, self.offset)
        return tuple(self._live_editors)

    def _related_editors(self, field: str) -> tuple[QuantityEditor, ...]:
        if field == "frequency":
            return self.frequency, self.period
        if field in {"high_level", "low_level", "amplitude", "offset"}:
            if self.waveform.currentText().upper() == "DC":
                return (self.offset,)
            return self.high_level, self.low_level, self.vpp, self.offset
        return ()

    def _period_matches_frequency(self, frequency_hz: float) -> bool:
        try:
            displayed_hz = self._frequency_from_period(self.period.value_si())
            return quantize_rigol_frequency(displayed_hz) == quantize_rigol_frequency(frequency_hz)
        except (ValueError, SafetyViolation):
            return False

    def apply_execution_readback(
        self,
        channel: int,
        *,
        frequency_hz: float | None = None,
        high_level_v: float | None = None,
        low_level_v: float | None = None,
        output_state: str | None = None,
    ) -> None:
        """Render runner-confirmed values without issuing a manual command.

        Recipe execution owns a separate VISA session, so this method is a
        one-way display projection.  It intentionally does not call a page
        controller, mutate station settings or re-enable any manual control.
        """

        if channel not in {1, 2}:
            return
        for field, value in (("frequency", frequency_hz), ("high_level", high_level_v), ("low_level", low_level_v)):
            if value is not None:
                self._record_confirmed_quick_readback(channel, field, value)
        if output_state == "on":
            self._set_rigol_channel_output(channel, True)
        elif output_state == "off":
            self._set_rigol_channel_output(channel, False)
        elif output_state == "unknown":
            self._set_rigol_channel_output_unknown(channel)
            self._refresh_rigol_output_controls()
        if channel != int(self.channel.currentText()):
            return
        visible_waveform = self.waveform.currentText().upper()
        if visible_waveform == "DC":
            dc_value = high_level_v if high_level_v is not None else low_level_v
            if dc_value is not None:
                self.offset.setText(
                    format_quantity_auto(quantize_rigol_voltage(dc_value), DIMENSION_VOLTAGE)
                )
                self._capture_dc_state(channel)
            return
        if frequency_hz is not None and visible_waveform != "NOIS":
            self.frequency.setText(
                format_quantity_auto(frequency_hz, DIMENSION_FREQUENCY)
            )
            self._sync_period_from_frequency()
        if high_level_v is not None:
            self.high_level.setText(
                format_quantity_auto(quantize_rigol_voltage(high_level_v), DIMENSION_VOLTAGE)
            )
        if low_level_v is not None:
            self.low_level.setText(
                format_quantity_auto(quantize_rigol_voltage(low_level_v), DIMENSION_VOLTAGE)
            )
        if high_level_v is not None or low_level_v is not None:
            self._sync_vpp_offset_from_levels()
        self._capture_ac_state(channel)

    def apply_execution_event(
        self,
        event_name: str,
        event: Mapping[str, object],
        device_state: Mapping[str, object],
        output_status: Mapping[str, str],
    ) -> None:
        """Project all confirmed Rigol channels from one runner snapshot."""
        for channel in (1, 2):
            record = device_state.get(f"channel_{channel}")
            actual = record.get("actual") if isinstance(record, Mapping) else None
            if isinstance(actual, Mapping):
                self._execution_readbacks[channel] = dict(actual)
            state = output_status.get(f"rigol.{channel}")
            if state == "on" and (not self._output_state_known[channel] or not self._output_states[channel]):
                self._set_rigol_channel_output(channel, True)
            elif state == "off" and (not self._output_state_known[channel] or self._output_states[channel]):
                self._set_rigol_channel_output(channel, False)
            elif state == "unknown" and self._output_state_known[channel]:
                self._set_rigol_channel_output_unknown(channel)

        if event_name in {"action_started", "manual_stage_waiting"}:
            channel_hint = event.get("channel")
            if channel_hint in {1, 2, "1", "2"}:
                self.channel.setCurrentText(str(channel_hint))
            setpoints = event.get("setpoints_si")
            if isinstance(setpoints, Mapping):
                for target in setpoints:
                    parts = str(target).split(".")
                    if len(parts) >= 3 and parts[0] == "rigol" and parts[1] in {"1", "2"}:
                        self.channel.setCurrentText(parts[1])
                        break
        self._render_execution_channel(int(self.channel.currentText()))

    def _render_execution_channel(self, channel: int) -> None:
        actual = self._execution_readbacks.get(channel, {})
        if channel != int(self.channel.currentText()):
            return
        render = (channel, actual)
        if self._last_execution_render == render:
            return
        self._last_execution_render = deepcopy(render)
        waveform = actual.get("waveform")
        if isinstance(waveform, str) and self.waveform.findText(waveform) >= 0:
            self.waveform.setCurrentText(waveform)
        if "output_load" in actual:
            self.load.setText(str(actual["output_load"]))
        for name, editor, dimension in (
            ("phase_deg", self.phase, None),
            ("square_duty_percent", self.duty, None),
            ("ramp_symmetry_percent", self.ramp_symmetry, None),
            ("pulse_width_s", self.pulse_width, DIMENSION_TIME),
            ("pulse_leading_s", self.pulse_leading, DIMENSION_TIME),
            ("pulse_trailing_s", self.pulse_trailing, DIMENSION_TIME),
        ):
            value = self._execution_number(actual.get(name))
            if value is not None:
                editor.setText(format_quantity_auto(value, dimension) if dimension else f"{value:.12g}")
        self.apply_execution_readback(
            channel,
            frequency_hz=self._execution_number(actual.get("frequency_hz")),
            high_level_v=self._execution_number(actual.get("high_level_v")),
            low_level_v=self._execution_number(actual.get("low_level_v")),
        )

    @staticmethod
    def _execution_number(value: object) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        number = float(value)
        return number if math.isfinite(number) else None

    def set_execution_controlled(self, controlled: bool) -> None:
        if controlled and not self._execution_controlled:
            self._stop_live_arrow_repeats()
            self._execution_readbacks.clear()
            self._last_execution_render = None
        self._execution_controlled = controlled
        self.execution_badge.setVisible(controlled)
        self.screen_preview.set_execution_controlled(controlled)
        self._refresh_live_value_controls()

    def _record_confirmed_quick_readback(self, channel: int, field: str, value: float) -> None:
        """Update only the verified field; never promote a form draft to readback."""
        config = self._confirmed_carrier_configs.get(channel)
        if config is None or not math.isfinite(value):
            return
        waveform = config.waveform.upper()
        if waveform == "DC" and field != "offset":
            return
        if waveform == "NOIS" and field == "frequency":
            return
        names = {"frequency": "frequency_hz", "high_level": "high_level_v", "low_level": "low_level_v"}
        if field in names:
            changes = {names[field]: value}
        elif field == "amplitude":
            offset = (config.high_level_v + config.low_level_v) / 2
            changes = {"high_level_v": offset + value / 2, "low_level_v": offset - value / 2}
        elif field == "offset":
            if waveform == "DC":
                changes = {"high_level_v": value, "low_level_v": value}
            else:
                half_amplitude = (config.high_level_v - config.low_level_v) / 2
                changes = {"high_level_v": value + half_amplitude, "low_level_v": value - half_amplitude}
        else:
            return
        self._confirmed_carrier_configs[channel] = replace(config, **changes)
        timestamps = getattr(self, "_confirmed_carrier_recorded_at", None)
        if isinstance(timestamps, dict):
            timestamps[channel] = datetime.now(UTC)

    @staticmethod
    def _set_help(widget: QWidget, title: str, text: str) -> None:
        help_text = f"<b>{title}</b><br>{text}"
        widget.setToolTip(help_text)
        widget.setToolTipDuration(20_000)
        widget.setWhatsThis(help_text)
        widget.setAccessibleDescription(f"{title}. {text}")

    def _install_rigol_help(
        self,
        *,
        configure: QPushButton,
        shape_apply: QPushButton,
        configure_output: QPushButton,
        output_on: QPushButton,
        output_off: QPushButton,
    ) -> None:
        help_items = {
            self.live_control_switch: (
                "Live control",
                "Press Enter or Apply to validate and send a single value to a verified carrier. Typing and switching units only edit the draft.",
            ),
            self.channel: ("Channel", "Selects physical output CH1 or CH2. Each channel has independent settings and safety limits."),
            self.waveform: ("Waveform", "SIN is sine, SQU square, RAMP triangular/ramp, PULS pulse, NOIS noise, USER selects the arbitrary waveform already stored in the generator, and DC is a constant voltage. USER is deliberately programmed in Frequency mode; sample-rate playback and sample upload are not represented by this form."),
            self.time_mode: ("Time representation", "Choose whether the same repetition rate is entered as frequency or period. The application converts one into the other."),
            self.frequency: ("Frequency", "Number of waveform cycles per second. For a standard sine wave this and Amplitude are normally the only values you change."),
            self.period: ("Period", "Duration of one complete waveform cycle. Period equals 1/frequency."),
            self.level_mode: ("Voltage entry mode", "High Level + Low Level programs asymmetric upper and lower voltages directly. Amplitude + Offset programs Vpp and vertical center. Rigol converts between these equivalent representations."),
            self.high_level: ("HighL", "Highest programmed waveform voltage. This is a generator setting/read-back, not a measured DUT voltage."),
            self.low_level: ("LowL", "Lowest programmed waveform voltage. Vpp = HighL − LowL."),
            self.vpp: ("Amplitude (Vpp)", "Peak-to-peak voltage: the difference between maximum and minimum level. A 2 mVpp sine at 0 V offset spans −1 mV to +1 mV."),
            self.offset: ("Offset / DC level", "Moves the waveform vertically around zero. In DC mode this is the constant programmed output voltage."),
            self.phase: ("Phase", "Starting angular position of the waveform in degrees. The safe default is 0°. It matters mainly when comparing or synchronizing channels."),
            self.duty: ("Square duty cycle", "Percentage of each period for which a square wave remains at HighL. 50% gives equal high and low durations."),
            self.ramp_symmetry: ("Ramp symmetry", "Percentage of the period spent on the rising part of a ramp. 50% produces a symmetric triangle."),
            self.pulse_width: ("Pulse width", "Time for which a pulse remains at its active/high level. It must fit within the selected period."),
            self.pulse_leading: ("Leading-edge time", "Programmed transition time from LowL to HighL for a pulse."),
            self.pulse_trailing: ("Trailing-edge time", "Programmed transition time from HighL to LowL for a pulse."),
            self.load: ("Load setting", "Expected external load used by the generator to calculate displayed voltage. HIGHZ means a high-impedance load. This does not measure the real DUT impedance."),
            self.output_polarity: ("Output polarity", "NORM preserves the waveform; INV inverts it around the configured offset."),
            self.output_mode: ("Output mode", "NORM continuously follows the selected waveform. GAT makes output behavior depend on an external gate signal."),
            self.gate_polarity: ("Gate polarity", "Selects which external gate level is considered active when gated output mode is used."),
            self.sync_enabled: ("SYNC output", "Enables the rear-panel synchronization signal associated with this channel. It is a timing reference, not the analog waveform output."),
            self.sync_polarity: ("SYNC polarity", "Selects normal or inverted polarity for the SYNC timing signal."),
            self.sync_delay: ("SYNC delay", "Time shift applied between the waveform timing and its SYNC output."),
            self.mod_enabled: ("Modulation", "Modulation varies a carrier parameter using another signal. Leave disabled for an ordinary sine, square, ramp or pulse."),
            self.mod_type: ("Modulation type", "AM varies amplitude, FM frequency, PM phase; ASK/FSK/PSK switch between discrete states; PWM varies pulse width."),
            self.mod_source: ("Modulation source", "INT uses the generator's internal modulating waveform. EXT uses a signal connected to the rear Mod/Trig connector."),
            self.mod_rate: ("Modulation rate", "Repetition frequency of the internal modulating signal or digital state changes."),
            self.mod_parameter: ("Modulation parameter", "Type-dependent amount, such as AM depth, FM deviation or PM deviation. Its meaning changes with Modulation type."),
            self.mod_shape: ("Internal modulation shape", "Waveform used internally to vary the carrier when Source is INT."),
            self.mod_polarity: ("Modulation polarity", "Defines the logical polarity for supported digital modulation types such as ASK/FSK/PSK."),
            self.sweep_enabled: ("Frequency sweep", "Automatically changes frequency from Start to Stop. Leave disabled for a fixed-frequency signal."),
            self.sweep_start: ("Sweep start", "Frequency at the beginning of the sweep."),
            self.sweep_stop: ("Sweep stop", "Frequency at the end of the sweep. It may be above or below Start."),
            self.sweep_duration: ("Sweep time", "Time used to traverse from the start frequency to the stop frequency."),
            self.sweep_start_hold: ("Start hold", "Time spent at the start frequency before the sweep begins."),
            self.sweep_stop_hold: ("Stop hold", "Time spent at the stop frequency after the sweep reaches it."),
            self.sweep_return_time: ("Return time", "Time used to return from Stop to Start before the next sweep cycle."),
            self.sweep_spacing: ("Sweep spacing", "LIN changes frequency linearly, LOG logarithmically, and STEP advances through discrete frequency points."),
            self.sweep_steps: ("Sweep steps", "Number of discrete points used by STEP sweep mode."),
            self.sweep_trigger: ("Sweep trigger source", "INT starts sweeps internally, EXT waits for the rear trigger input, and MAN waits for the Trigger sweep button."),
            self.sweep_trigger_slope: ("Trigger slope", "Selects rising/positive or falling/negative edge of an external trigger."),
            self.sweep_trigger_out: ("Trigger output", "Emits a timing signal so another instrument can synchronize with the sweep."),
            self.burst_enabled: ("Burst", "Outputs a limited group of cycles after a trigger, or follows an external gate. Leave disabled for continuous output."),
            self.burst_mode: ("Burst mode", "TRIG outputs the configured number of cycles, INF continues after an external or manual trigger, and GAT outputs while the external gate has the active level."),
            self.burst_cycles: ("Burst cycles", "Number of complete carrier cycles emitted for each trigger in TRIG mode."),
            self.burst_phase: ("Burst start phase", "Carrier phase at which each triggered burst begins."),
            self.burst_period: ("Burst period", "Interval between internally triggered bursts. It is not the carrier waveform period."),
            self.burst_delay: ("Burst delay", "Delay from the accepted trigger to the start of the burst."),
            self.burst_trigger: ("Burst trigger source", "INT generates triggers internally, EXT uses the rear input, and MAN uses the Trigger burst button."),
            self.burst_trigger_slope: ("Burst trigger slope", "Selects the active edge of the external burst trigger."),
            self.burst_trigger_out: ("Burst trigger output", "Provides a trigger timing signal for synchronizing other instruments."),
            self.burst_gate_polarity: ("Burst gate polarity", "Selects which level at the external gate input allows waveform output in GAT mode."),
            self.burst_idle: ("Burst idle level", "Determines the output level between bursts: first point, top, center or bottom of the waveform."),
            self.sync_phases_button: ("Synchronize phases", "Aligns the phase reference of CH1 and CH2. It does not enable either output."),
            configure: ("Apply waveform safely", self.FULL_CONFIGURATION_EFFECTS),
            shape_apply: ("Apply shape", self.FULL_CONFIGURATION_EFFECTS),
            configure_output: ("Apply output path", "Configures load, polarity, gate and SYNC settings while OUTPUT remains OFF."),
            output_on: (
                "OUTPUT ON",
                "Validates and applies the visible channel settings, confirms OUTPUT OFF "
                "and then energizes the physical BNC output.",
            ),
            output_off: ("OUTPUT OFF", "Immediately requests the selected physical output to be disabled."),
        }
        for widget, (title, description) in help_items.items():
            self._set_help(widget, title, description)

        tab_help = {
            0: "Basic waveform selection, frequency/period and voltage levels. Start here for ordinary signals.",
            1: "Parameters specific to square, ramp and pulse shapes. This tab appears only when relevant.",
            2: "Physical output path, load model, polarity, SYNC and protected OUTPUT controls.",
            3: "Optional modulation, frequency sweep and burst functions. Leave these disabled for normal continuous output.",
        }
        for index, description in tab_help.items():
            self.control_tabs.setTabToolTip(index, description)
        self.advanced.setTabToolTip(0, "Vary carrier amplitude, frequency, phase or digital state with an internal or external signal.")
        self.advanced.setTabToolTip(1, "Automatically move carrier frequency between Start and Stop.")
        self.advanced.setTabToolTip(2, "Generate finite cycle groups or externally gated waveform segments.")

    @staticmethod
    def _form_page(
        title: str,
        description: str,
        rows: tuple[tuple[str, QWidget], ...],
        actions: tuple[QPushButton, ...],
    ) -> ScrollArea:
        scroll = ScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = CardWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(18, 18, 18, 24)
        content_layout.setSpacing(12)
        heading = StrongBodyLabel(title)
        heading.setObjectName("sectionTitle")
        content_layout.addWidget(heading)
        help_text = CaptionLabel(description)
        help_text.setObjectName("muted")
        help_text.setWordWrap(True)
        content_layout.addWidget(help_text)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        form.setVerticalSpacing(12)
        for label, widget in rows:
            form.addRow(label, widget)
        content_layout.addLayout(form)
        action_grid = QGridLayout()
        for index, button in enumerate(actions):
            action_grid.addWidget(button, index // 2, index % 2)
        content_layout.addLayout(action_grid)
        content_layout.addStretch(1)
        scroll.setWidget(content)
        return scroll

    def _rigol_limit_values(self, key: str) -> tuple[object, object]:
        limits = self._station_settings.rigol.safety.channels[self.channel.currentText()].lab_limits
        if key == "combined_voltage_limit":
            limit_str = limits.combined_voltage_limit
            try:
                si_val = parse_quantity(limit_str, DIMENSION_VOLTAGE).si_value
                neg_str = format_quantity_auto(-abs(si_val), DIMENSION_VOLTAGE)
                pos_str = format_quantity_auto(abs(si_val), DIMENSION_VOLTAGE)
            except Exception:
                neg_str = f"-{limit_str}"
                pos_str = str(limit_str)
            return neg_str, pos_str
        quick_field = {
            "frequency": "frequency",
        }.get(key)
        if quick_field is not None:
            bound = quick_control_safety_bounds(self._station_settings)[
                f"rigol.{self.channel.currentText()}.{quick_field}"
            ]
            return bound.minimum_text, bound.maximum_text
        value = getattr(limits, key)
        if not value.enabled:
            return "HARDWARE", "HARDWARE"
        return value.min, value.max

    def _bounded(self, editor: QWidget, limit_key: str) -> LimitField:
        minimum, maximum = self._rigol_limit_values(limit_key)
        field = LimitField(editor, minimum, maximum, stack_range=isinstance(editor, QuantityEditor))
        field.setProperty("limitKey", limit_key)
        self._limit_fields[editor] = field
        return field

    def _row_widget(self, editor: QWidget) -> QWidget:
        return self._limit_fields.get(editor, editor)

    def _refresh_rigol_limits(self, *_args: object) -> None:
        for field in self._limit_fields.values():
            key = str(field.property("limitKey"))
            field.set_limits(*self._rigol_limit_values(key))
        self._update_combined_voltage_usage()
        self._update_sample_load_estimate()

    def _update_combined_voltage_usage(self, *_args: object) -> None:
        """Show the one voltage budget used by every Rigol entry mode."""

        try:
            high_v, low_v = self._effective_levels()
            amplitude_vpp = (
                0.0 if self.waveform.currentText() == "DC" else high_v - low_v
            )
            offset_v = (high_v + low_v) / 2.0
            used_v = amplitude_vpp + abs(offset_v)
            limit_v = parse_quantity(
                self._station_settings.rigol.safety.channels[
                    self.channel.currentText()
                ].lab_limits.combined_voltage_limit,
                DIMENSION_VOLTAGE,
            ).si_value
        except (ValueError, SafetyViolation):
            self.combined_voltage_usage.setText("—")
            self._limit_fields[self.combined_voltage_usage]._clear_validation_warning()
            return

        self.combined_voltage_usage.setText(
            format_quantity_auto(used_v, DIMENSION_VOLTAGE)
        )
        field = self._limit_fields[self.combined_voltage_usage]
        if used_v > limit_v + max(limit_v, 1.0) * 1e-12:
            field._show_validation_warning(
                "Vpp + |offset| exceeds the shared voltage limit; the change "
                "will not be sent to the instrument."
            )
        else:
            field._clear_validation_warning()

    def set_settings(self, settings: StationSettings) -> None:
        self._station_settings = settings
        # A completion queued under the previous station profile must never
        # resume an OUTPUT-ON chain after limits/permissions have changed.
        self._clear_pending_output()
        self._pending_advanced_requests.clear()
        self._confirmed_carrier_configs = {1: None, 2: None}
        self._confirmed_carrier_recorded_at = {1: None, 2: None}
        self._confirmed_output_configs = {1: None, 2: None}
        self._confirmed_output_recorded_at = {1: None, 2: None}
        self._confirmed_modulation_configs = {1: None, 2: None}
        self._confirmed_sweep_configs = {1: None, 2: None}
        self._confirmed_burst_configs = {1: None, 2: None}
        self._confirmed_advanced_recorded_at.clear()
        for channel in (1, 2):
            for mode in ("modulation", "sweep", "burst"):
                self._confirmed_advanced_states[channel][mode] = None
        self._refresh_rigol_limits()
        self._refresh_confirmed_advanced_controls()
        self._refresh_live_value_controls()

    @staticmethod
    def _snapshot_from_defaults(
        channel: int, defaults: Mapping[str, object]
    ) -> RigolConfigurationSnapshot:
        fallback = RigolConfigurationSnapshot(channel=channel)
        return RigolConfigurationSnapshot(
            channel=channel,
            waveform=str(defaults.get("waveform", fallback.waveform)),
            time_mode=str(defaults.get("time_mode", fallback.time_mode)),
            frequency=str(defaults.get("frequency", fallback.frequency)),
            level_mode=str(defaults.get("level_mode", fallback.level_mode)),
            high_level=str(defaults.get("high_level", fallback.high_level)),
            low_level=str(defaults.get("low_level", fallback.low_level)),
            output_load=str(
                defaults.get(
                    "output_load", defaults.get("output_load_setting", fallback.output_load)
                )
            ),
            phase_deg=str(defaults.get("phase_deg", fallback.phase_deg)),
            square_duty_percent=str(
                defaults.get("square_duty_percent", fallback.square_duty_percent)
            ),
            ramp_symmetry_percent=str(
                defaults.get("ramp_symmetry_percent", fallback.ramp_symmetry_percent)
            ),
            pulse_width=str(defaults.get("pulse_width", fallback.pulse_width)),
            pulse_leading=str(defaults.get("pulse_leading", fallback.pulse_leading)),
            pulse_trailing=str(defaults.get("pulse_trailing", fallback.pulse_trailing)),
            output_polarity=str(
                defaults.get("output_polarity", fallback.output_polarity)
            ),
            output_mode=str(defaults.get("output_mode", fallback.output_mode)),
            gate_polarity=str(defaults.get("gate_polarity", fallback.gate_polarity)),
            sync_enabled=bool(defaults.get("sync_enabled", fallback.sync_enabled)),
            sync_polarity=str(defaults.get("sync_polarity", fallback.sync_polarity)),
            sync_delay=str(defaults.get("sync_delay", fallback.sync_delay)),
        )

    @staticmethod
    def _compact_decimal(value: Decimal) -> str:
        if not value:
            return "0"
        with localcontext() as context:
            context.prec = max(context.prec, len(value.as_tuple().digits))
            value = value.normalize()
        return format(value, "f" if -6 <= value.adjusted() < 12 else "g")

    @staticmethod
    def _unit_scale(unit: str, dimension: str) -> Decimal:
        return Decimal(str(parse_quantity(f"1 {unit}", dimension).si_value))

    @staticmethod
    def _editor_state(editor: QuantityEditor) -> _EditorInputState:
        return _EditorInputState(
            number=editor.number.text(),
            unit=editor.unit.currentText(),
            is_draft=editor.is_draft,
            input_was_rejected=editor.input_was_rejected,
        )

    @classmethod
    def _editor_state_from_si(
        cls, value_si: float, unit: str, dimension: str
    ) -> _EditorInputState:
        if not math.isfinite(value_si):
            raise ValueError("The value must be finite.")
        if abs(value_si) < 1e-15:
            return _EditorInputState("0", unit)
        try:
            scale = cls._unit_scale(unit, dimension)
            number = cls._compact_decimal(Decimal(f"{value_si:.15g}") / scale)
        except (ValueError, DecimalException):
            number = f"{value_si:.15g}"
        return _EditorInputState(number, unit)

    @classmethod
    def _editor_state_from_text(
        cls,
        text: str,
        dimension: str,
        allowed_units: tuple[str, ...],
        default_unit: str,
    ) -> _EditorInputState:
        stripped = str(text).strip()
        units_by_scale = {cls._unit_scale(unit, dimension): unit for unit in allowed_units}
        match = _QUANTITY.fullmatch(stripped)
        if match is not None:
            raw_unit = match.group("unit").strip()
            try:
                scale = cls._unit_scale(raw_unit, dimension)
                unit = units_by_scale.get(scale, raw_unit)
                return _EditorInputState(match.group("number").strip(), unit)
            except ValueError:
                pass
        try:
            value_si = parse_quantity(stripped, dimension).si_value
            return cls._editor_state_from_si(value_si, default_unit, dimension)
        except ValueError:
            return _EditorInputState(stripped, default_unit)

    @staticmethod
    def _restore_editor_state(editor: QuantityEditor, state: _EditorInputState) -> None:
        if state.unit and editor.unit.findText(state.unit) < 0:
            with QSignalBlocker(editor.unit):
                editor.unit.addItem(state.unit)
        editor.restore_input(
            state.number,
            state.unit or editor.unit.currentText(),
            state.is_draft,
            state.input_was_rejected,
        )

    @classmethod
    def _dc_state_from_defaults(
        cls, defaults: Mapping[str, object], snapshot: RigolConfigurationSnapshot
    ) -> _RigolDcState:
        raw_dc = defaults.get("dc_level")
        if raw_dc is not None and str(raw_dc).strip():
            return _RigolDcState(
                offset=cls._editor_state_from_text(
                    str(raw_dc), DIMENSION_VOLTAGE, ("uV", "mV", "V"), "mV"
                )
            )
        if snapshot.waveform.upper() == "DC":
            return _RigolDcState(
                offset=cls._editor_state_from_text(
                    snapshot.high_level, DIMENSION_VOLTAGE, ("uV", "mV", "V"), "mV"
                )
            )
        try:
            high_v = parse_quantity(snapshot.high_level, DIMENSION_VOLTAGE).si_value
            low_v = parse_quantity(snapshot.low_level, DIMENSION_VOLTAGE).si_value
            preferred = (
                "mV"
                if ("mV" in snapshot.high_level or "mV" in snapshot.low_level)
                else ("V" if ("V" in snapshot.high_level or "V" in snapshot.low_level) else "mV")
            )
            return _RigolDcState(
                offset=cls._editor_state_from_si(
                    (high_v + low_v) / 2.0, preferred, DIMENSION_VOLTAGE
                )
            )
        except ValueError:
            return _RigolDcState()

    @classmethod
    def _ac_state_from_defaults(
        cls, defaults: Mapping[str, object], snapshot: RigolConfigurationSnapshot
    ) -> _RigolAcState:
        fallback = RigolConfigurationSnapshot(channel=snapshot.channel)
        time_mode = str(defaults.get("ac_time_mode", snapshot.time_mode))
        level_mode = str(defaults.get("ac_level_mode", snapshot.level_mode))
        freq_text = str(defaults.get("ac_frequency", snapshot.frequency))
        phase_deg = str(defaults.get("ac_phase_deg", snapshot.phase_deg))
        if "ac_high_level" in defaults and "ac_low_level" in defaults:
            high_text = str(defaults["ac_high_level"])
            low_text = str(defaults["ac_low_level"])
        elif snapshot.waveform.upper() != "DC":
            high_text = snapshot.high_level
            low_text = snapshot.low_level
        else:
            # Legacy DC-only defaults had high_level == low_level == dc_level
            # (Vpp = 0 V, invalid for AC). Seed AC with the standard safe defaults.
            high_text = fallback.high_level
            low_text = fallback.low_level
        freq_state = cls._editor_state_from_text(
            freq_text, DIMENSION_FREQUENCY, ("Hz", "kHz", "MHz"), "kHz"
        )
        try:
            freq_hz = parse_quantity(freq_state.text(), DIMENSION_FREQUENCY).si_value
            period_state = (
                cls._editor_state_from_si(1.0 / freq_hz, "ms", DIMENSION_TIME)
                if freq_hz > 0 and math.isfinite(1.0 / freq_hz)
                else _EditorInputState("1", "ms")
            )
        except ValueError:
            period_state = _EditorInputState("1", "ms")
        high_state = cls._editor_state_from_text(
            high_text, DIMENSION_VOLTAGE, ("uV", "mV", "V"), "mV"
        )
        low_state = cls._editor_state_from_text(
            low_text, DIMENSION_VOLTAGE, ("uV", "mV", "V"), "mV"
        )
        preferred_unit = (
            "mV"
            if ("mV" in high_text or "mV" in low_text)
            else ("uV" if ("uV" in high_text or "uV" in low_text) else ("V" if ("V" in high_text or "V" in low_text) else "mV"))
        )
        try:
            high_v = parse_quantity(high_state.text(), DIMENSION_VOLTAGE).si_value
            low_v = parse_quantity(low_state.text(), DIMENSION_VOLTAGE).si_value
            vpp_state = cls._editor_state_from_si(
                high_v - low_v, preferred_unit, DIMENSION_VOLTAGE
            )
            offset_state = cls._editor_state_from_si(
                (high_v + low_v) / 2.0, preferred_unit, DIMENSION_VOLTAGE
            )
        except ValueError:
            vpp_state = _EditorInputState("2", "mV")
            offset_state = _EditorInputState("0", "mV")
        return _RigolAcState(
            time_mode=time_mode,
            level_mode=level_mode,
            frequency=freq_state,
            period=period_state,
            vpp=vpp_state,
            offset=offset_state,
            high_level=high_state,
            low_level=low_state,
            phase_deg=phase_deg,
        )

    def _capture_dc_state(self, channel: int) -> _RigolDcState:
        state = _RigolDcState(offset=self._editor_state(self.offset))
        self._channel_dc_states[channel] = state
        # Preserve any programmatic edits made to hidden AC widgets while on DC,
        # without ever reading self.offset (which currently holds the DC level)
        # into AC state or letting stale inactive widgets clobber active values.
        current_ac = self._channel_ac_states.get(channel)
        if current_ac is not None:
            changes: dict[str, object] = {}
            time_mode = self.time_mode.currentText()
            if time_mode != current_ac.time_mode:
                changes["time_mode"] = time_mode
            level_mode = (
                "High Level / Low Level"
                if self.level_mode.currentText() == self.LEVEL_MODE_HIGH_LOW
                else "Amplitude / Offset"
            )
            if level_mode != current_ac.level_mode:
                changes["level_mode"] = level_mode
            phase_deg = self.phase.text().strip()
            if phase_deg != current_ac.phase_deg:
                changes["phase_deg"] = phase_deg
            if time_mode == "Period":
                period_state = self._editor_state(self.period)
                if (
                    period_state.number != current_ac.period.number
                    or period_state.unit != current_ac.period.unit
                ):
                    changes["period"] = period_state
                    try:
                        freq_hz = self._frequency_from_period(self.period.value_si())
                        changes["frequency"] = self._editor_state_from_si(
                            freq_hz,
                            current_ac.frequency.unit or "kHz",
                            DIMENSION_FREQUENCY,
                        )
                    except (ValueError, SafetyViolation):
                        pass
            else:
                freq_state = self._editor_state(self.frequency)
                if (
                    freq_state.number != current_ac.frequency.number
                    or freq_state.unit != current_ac.frequency.unit
                ):
                    changes["frequency"] = freq_state
                    try:
                        freq_hz = self.frequency.value_si()
                        if freq_hz > 0 and math.isfinite(1.0 / freq_hz):
                            changes["period"] = self._editor_state_from_si(
                                1.0 / freq_hz,
                                current_ac.period.unit or "ms",
                                DIMENSION_TIME,
                            )
                    except (ValueError, SafetyViolation):
                        pass
            if level_mode == "High Level / Low Level":
                high_state = self._editor_state(self.high_level)
                low_state = self._editor_state(self.low_level)
                high_changed = (
                    high_state.number != current_ac.high_level.number
                    or high_state.unit != current_ac.high_level.unit
                )
                low_changed = (
                    low_state.number != current_ac.low_level.number
                    or low_state.unit != current_ac.low_level.unit
                )
                if high_changed:
                    changes["high_level"] = high_state
                if low_changed:
                    changes["low_level"] = low_state
                if high_changed or low_changed:
                    try:
                        high_v = self.high_level.value_si()
                        low_v = self.low_level.value_si()
                        changes["vpp"] = self._editor_state_from_si(
                            high_v - low_v,
                            current_ac.vpp.unit or "mV",
                            DIMENSION_VOLTAGE,
                        )
                        changes["offset"] = self._editor_state_from_si(
                            (high_v + low_v) / 2.0,
                            current_ac.offset.unit or "mV",
                            DIMENSION_VOLTAGE,
                        )
                    except (ValueError, SafetyViolation):
                        pass
            else:
                vpp_state = self._editor_state(self.vpp)
                if (
                    vpp_state.number != current_ac.vpp.number
                    or vpp_state.unit != current_ac.vpp.unit
                ):
                    changes["vpp"] = vpp_state
                    try:
                        vpp_v = self.vpp.value_si()
                        ac_offset_v = parse_quantity(
                            current_ac.offset.text(), DIMENSION_VOLTAGE
                        ).si_value
                        changes["high_level"] = self._editor_state_from_si(
                            ac_offset_v + vpp_v / 2.0,
                            current_ac.high_level.unit or "mV",
                            DIMENSION_VOLTAGE,
                        )
                        changes["low_level"] = self._editor_state_from_si(
                            ac_offset_v - vpp_v / 2.0,
                            current_ac.low_level.unit or "mV",
                            DIMENSION_VOLTAGE,
                        )
                    except (ValueError, SafetyViolation):
                        pass
            if changes:
                self._channel_ac_states[channel] = replace(current_ac, **changes)
        return state

    def _capture_ac_state(
        self, channel: int, *, waveform: str | None = None
    ) -> _RigolAcState:
        active_waveform = (waveform or self._visible_form_waveform).upper()
        previous = self._channel_ac_states[channel]
        if active_waveform == "NOIS":
            time_mode = previous.time_mode
            freq_state = previous.frequency
            period_state = previous.period
            phase_deg = previous.phase_deg
        else:
            time_mode = self.time_mode.currentText()
            phase_deg = self.phase.text().strip()
            if time_mode == "Period":
                period_state = self._editor_state(self.period)
                try:
                    freq_hz = self._frequency_from_period(self.period.value_si())
                    freq_state = self._editor_state_from_si(
                        freq_hz,
                        self.frequency.unit.currentText(),
                        DIMENSION_FREQUENCY,
                    )
                except (ValueError, SafetyViolation):
                    freq_state = self._editor_state(self.frequency)
            else:
                freq_state = self._editor_state(self.frequency)
                try:
                    freq_hz = self.frequency.value_si()
                    if freq_hz > 0 and math.isfinite(1.0 / freq_hz):
                        period_state = self._editor_state_from_si(
                            1.0 / freq_hz,
                            self.period.unit.currentText(),
                            DIMENSION_TIME,
                        )
                    else:
                        period_state = self._editor_state(self.period)
                except (ValueError, SafetyViolation):
                    period_state = self._editor_state(self.period)

        level_mode = (
            "High Level / Low Level"
            if self.level_mode.currentText() == self.LEVEL_MODE_HIGH_LOW
            else "Amplitude / Offset"
        )
        if level_mode == "High Level / Low Level":
            high_state = self._editor_state(self.high_level)
            low_state = self._editor_state(self.low_level)
            try:
                high_v = self.high_level.value_si()
                low_v = self.low_level.value_si()
                vpp_state = self._editor_state_from_si(
                    high_v - low_v, self.vpp.unit.currentText(), DIMENSION_VOLTAGE
                )
                offset_state = self._editor_state_from_si(
                    (high_v + low_v) / 2.0,
                    self.offset.unit.currentText(),
                    DIMENSION_VOLTAGE,
                )
            except (ValueError, SafetyViolation):
                vpp_state = self._editor_state(self.vpp)
                offset_state = self._editor_state(self.offset)
        else:
            vpp_state = self._editor_state(self.vpp)
            offset_state = self._editor_state(self.offset)
            try:
                vpp_v = self.vpp.value_si()
                offset_v = self.offset.value_si()
                high_state = self._editor_state_from_si(
                    offset_v + vpp_v / 2.0,
                    self.high_level.unit.currentText(),
                    DIMENSION_VOLTAGE,
                )
                low_state = self._editor_state_from_si(
                    offset_v - vpp_v / 2.0,
                    self.low_level.unit.currentText(),
                    DIMENSION_VOLTAGE,
                )
            except (ValueError, SafetyViolation):
                high_state = self._editor_state(self.high_level)
                low_state = self._editor_state(self.low_level)

        state = _RigolAcState(
            time_mode=time_mode,
            level_mode=level_mode,
            frequency=freq_state,
            period=period_state,
            vpp=vpp_state,
            offset=offset_state,
            high_level=high_state,
            low_level=low_state,
            phase_deg=phase_deg,
        )
        self._channel_ac_states[channel] = state
        return state

    def _capture_active_mode_state(
        self, channel: int, *, waveform: str | None = None
    ) -> None:
        active_waveform = (waveform or self._visible_form_waveform).upper()
        if active_waveform == "DC":
            self._capture_dc_state(channel)
        else:
            self._capture_ac_state(channel, waveform=active_waveform)

    def _restore_dc_state(self, channel: int) -> None:
        dc = self._channel_dc_states[channel]
        ac = self._channel_ac_states.get(channel)
        if ac is not None:
            for hidden_editor, ac_editor_state in (
                (self.frequency, ac.frequency),
                (self.period, ac.period),
                (self.vpp, ac.vpp),
                (self.high_level, ac.high_level),
                (self.low_level, ac.low_level),
            ):
                self._restore_editor_state(
                    hidden_editor,
                    replace(ac_editor_state, is_draft=False, input_was_rejected=False),
                )
        else:
            for hidden_editor in (
                self.frequency,
                self.period,
                self.vpp,
                self.high_level,
                self.low_level,
            ):
                hidden_editor.is_draft = False
                hidden_editor.input_was_rejected = False
        self._restore_editor_state(self.offset, dc.offset)

    def _restore_ac_state(self, channel: int) -> None:
        ac = self._channel_ac_states[channel]
        with QSignalBlocker(self.time_mode):
            self.time_mode.setCurrentText(ac.time_mode)
        with QSignalBlocker(self.level_mode):
            self.level_mode.setCurrentText(
                self.LEVEL_MODE_HIGH_LOW
                if ac.level_mode == "High Level / Low Level"
                else self.LEVEL_MODE_AMPLITUDE_OFFSET
            )
        self._restore_editor_state(self.frequency, ac.frequency)
        self._restore_editor_state(self.period, ac.period)
        self._restore_editor_state(self.vpp, ac.vpp)
        self._restore_editor_state(self.offset, ac.offset)
        self._restore_editor_state(self.high_level, ac.high_level)
        self._restore_editor_state(self.low_level, ac.low_level)
        self.phase.setText(ac.phase_deg)

    def _update_cached_dc_value(self, channel: int, value_si: float) -> None:
        if not math.isfinite(value_si):
            return
        current = self._channel_dc_states.get(channel, _RigolDcState())
        unit = current.offset.unit or "mV"
        self._channel_dc_states[channel] = _RigolDcState(
            offset=self._editor_state_from_si(value_si, unit, DIMENSION_VOLTAGE)
        )

    def _update_cached_ac_carrier(
        self, channel: int, applied: RigolChannelConfig
    ) -> None:
        current = self._channel_ac_states.get(channel, _RigolAcState())
        high = applied.high_level_v
        low = applied.low_level_v
        vpp = quantize_rigol_voltage(high - low)
        offset = quantize_rigol_voltage((high + low) / 2.0)
        changes: dict[str, object] = {
            "high_level": self._editor_state_from_si(
                high, current.high_level.unit or "mV", DIMENSION_VOLTAGE
            ),
            "low_level": self._editor_state_from_si(
                low, current.low_level.unit or "mV", DIMENSION_VOLTAGE
            ),
            "vpp": self._editor_state_from_si(
                vpp, current.vpp.unit or "mV", DIMENSION_VOLTAGE
            ),
            "offset": self._editor_state_from_si(
                offset, current.offset.unit or "mV", DIMENSION_VOLTAGE
            ),
        }
        if applied.waveform.upper() != "NOIS":
            freq_hz = applied.frequency_hz
            changes["frequency"] = self._editor_state_from_si(
                freq_hz, current.frequency.unit or "kHz", DIMENSION_FREQUENCY
            )
            if freq_hz > 0 and math.isfinite(1.0 / freq_hz):
                changes["period"] = self._editor_state_from_si(
                    1.0 / freq_hz, current.period.unit or "ms", DIMENSION_TIME
                )
            changes["phase_deg"] = f"{applied.phase_deg:.12g}"
        self._channel_ac_states[channel] = replace(current, **changes)

    def _update_cached_ac_value(
        self, channel: int, field: str, value_si: float
    ) -> None:
        if not math.isfinite(value_si):
            return
        current = self._channel_ac_states.get(channel, _RigolAcState())
        if field == "frequency":
            freq_state = self._editor_state_from_si(
                value_si, current.frequency.unit or "kHz", DIMENSION_FREQUENCY
            )
            period_state = (
                self._editor_state_from_si(
                    1.0 / value_si, current.period.unit or "ms", DIMENSION_TIME
                )
                if value_si > 0 and math.isfinite(1.0 / value_si)
                else current.period
            )
            self._channel_ac_states[channel] = replace(
                current, frequency=freq_state, period=period_state
            )
            return
        try:
            high_v = parse_quantity(current.high_level.text(), DIMENSION_VOLTAGE).si_value
            low_v = parse_quantity(current.low_level.text(), DIMENSION_VOLTAGE).si_value
        except ValueError:
            high_v, low_v = 0.001, -0.001
        if field == "high_level":
            high_v = value_si
        elif field == "low_level":
            low_v = value_si
        elif field == "amplitude":
            center = (high_v + low_v) / 2.0
            high_v, low_v = center + value_si / 2.0, center - value_si / 2.0
        elif field == "offset":
            amp = high_v - low_v
            high_v, low_v = value_si + amp / 2.0, value_si - amp / 2.0
        else:
            return
        self._channel_ac_states[channel] = replace(
            current,
            high_level=self._editor_state_from_si(
                high_v, current.high_level.unit or "mV", DIMENSION_VOLTAGE
            ),
            low_level=self._editor_state_from_si(
                low_v, current.low_level.unit or "mV", DIMENSION_VOLTAGE
            ),
            vpp=self._editor_state_from_si(
                high_v - low_v, current.vpp.unit or "mV", DIMENSION_VOLTAGE
            ),
            offset=self._editor_state_from_si(
                (high_v + low_v) / 2.0, current.offset.unit or "mV", DIMENSION_VOLTAGE
            ),
        )

    def load_settings_defaults(self) -> None:
        """Restore both persisted channel forms without issuing device commands."""

        self._channel_numeric_drafts.clear()
        self._channel_incomplete_forms.clear()
        self._channel_mod_parameters.clear()
        self._channel_form_snapshots = {
            channel: self._snapshot_from_defaults(
                channel,
                self._station_settings.rigol.safety.channels[str(channel)].defaults,
            )
            for channel in (1, 2)
        }
        self._channel_dc_states = {
            channel: self._dc_state_from_defaults(
                self._station_settings.rigol.safety.channels[str(channel)].defaults,
                self._channel_form_snapshots[channel],
            )
            for channel in (1, 2)
        }
        self._channel_ac_states = {
            channel: self._ac_state_from_defaults(
                self._station_settings.rigol.safety.channels[str(channel)].defaults,
                self._channel_form_snapshots[channel],
            )
            for channel in (1, 2)
        }
        self._channel_advanced_defaults = {
            channel: dict(
                self._station_settings.rigol.safety.channels[str(channel)].defaults
            )
            for channel in (1, 2)
        }
        for channel in (1, 2):
            defaults = self._channel_advanced_defaults[channel]
            mod_kind = str(defaults.get("modulation_type", "AM"))
            if "modulation_parameter" in defaults:
                self._channel_mod_parameters[(channel, mod_kind)] = str(
                    defaults["modulation_parameter"]
                )
        self._visible_form_channel = int(self.channel.currentText())
        self._load_basic_snapshot(
            self._channel_form_snapshots[self._visible_form_channel],
            channel=self._visible_form_channel,
        )
        self._load_advanced_defaults(
            self._channel_advanced_defaults[self._visible_form_channel]
        )

    def configuration_snapshots(self) -> dict[int, RigolConfigurationSnapshot]:
        """Return complete visible/cached forms for explicit persistence."""

        snapshots = dict(self._channel_form_snapshots)
        channel = int(self.channel.currentText())
        if self._channel_incomplete_forms:
            incomplete = ", ".join(f"CH{number}" for number in sorted(self._channel_incomplete_forms))
            raise ValueError(f"Finish editing Rigol {incomplete} before saving settings.")
        snapshots[channel] = replace(self.configuration_snapshot(), channel=channel)
        return snapshots

    def settings_defaults(self) -> dict[int, dict[str, object]]:
        """Return complete per-channel forms suitable for settings.yml persistence."""

        channel = int(self.channel.currentText())
        self._capture_active_mode_state(channel)
        self._channel_mod_parameters[(channel, self.mod_type.currentText())] = (
            self.mod_parameter.text().strip()
        )
        self._channel_advanced_defaults[channel] = self._advanced_defaults_snapshot()
        snapshots = self.configuration_snapshots()
        result: dict[int, dict[str, object]] = {}
        for ch, snapshot in snapshots.items():
            payload = asdict(snapshot)
            payload.pop("channel", None)
            payload["output_load_setting"] = payload.pop("output_load")
            payload["output_enabled"] = False
            ac = self._channel_ac_states.get(ch)
            dc = self._channel_dc_states.get(ch)
            if ac is not None:
                ac_freq = ac.frequency.text()
                try:
                    parse_quantity(ac_freq, DIMENSION_FREQUENCY)
                except ValueError:
                    ac_freq = "1 kHz"
                ac_high = ac.high_level.text()
                ac_low = ac.low_level.text()
                try:
                    parse_quantity(ac_high, DIMENSION_VOLTAGE)
                    parse_quantity(ac_low, DIMENSION_VOLTAGE)
                except ValueError:
                    ac_high, ac_low = "1 mV", "-1 mV"
                if snapshot.waveform.upper() in {"DC", "NOIS"}:
                    payload["frequency"] = ac_freq
                payload["ac_time_mode"] = ac.time_mode
                payload["ac_frequency"] = ac_freq
                payload["ac_level_mode"] = ac.level_mode
                payload["ac_high_level"] = ac_high
                payload["ac_low_level"] = ac_low
                payload["ac_phase_deg"] = ac.phase_deg
            if dc is not None:
                dc_level = dc.offset.text()
                try:
                    parse_quantity(dc_level, DIMENSION_VOLTAGE)
                except ValueError:
                    dc_level = "0 mV"
                payload["dc_level"] = dc_level
            payload.update(self._channel_advanced_defaults[ch])
            result[ch] = payload
        return result

    def _advanced_defaults_snapshot(self) -> dict[str, object]:
        return {
            **self.sample_load_estimate.input_defaults(),
            "modulation_enabled": self.mod_enabled.isChecked(),
            "modulation_type": self.mod_type.currentText(),
            "modulation_source": self.mod_source.currentText(),
            "modulation_rate": self.mod_rate.text().strip(),
            "modulation_parameter": self.mod_parameter.text().strip(),
            "modulation_shape": self.mod_shape.currentText(),
            "modulation_polarity": self.mod_polarity.currentText(),
            "sweep_enabled": self.sweep_enabled.isChecked(),
            "sweep_start": self.sweep_start.text().strip(),
            "sweep_stop": self.sweep_stop.text().strip(),
            "sweep_duration": self.sweep_duration.text().strip(),
            "sweep_start_hold": self.sweep_start_hold.text().strip(),
            "sweep_stop_hold": self.sweep_stop_hold.text().strip(),
            "sweep_return_time": self.sweep_return_time.text().strip(),
            "sweep_spacing": self.sweep_spacing.currentText(),
            "sweep_steps": self.sweep_steps.value(),
            "sweep_trigger": self.sweep_trigger.currentText(),
            "sweep_trigger_slope": self.sweep_trigger_slope.currentText(),
            "sweep_trigger_out": self.sweep_trigger_out.currentText(),
            "burst_enabled": self.burst_enabled.isChecked(),
            "burst_mode": self.burst_mode.currentText(),
            "burst_cycles": self.burst_cycles.value(),
            "burst_phase": self.burst_phase.text().strip(),
            "burst_period": self.burst_period.text().strip(),
            "burst_delay": self.burst_delay.text().strip(),
            "burst_trigger": self.burst_trigger.currentText(),
            "burst_trigger_slope": self.burst_trigger_slope.currentText(),
            "burst_trigger_out": self.burst_trigger_out.currentText(),
            "burst_gate_polarity": self.burst_gate_polarity.currentText(),
            "burst_idle": self.burst_idle.currentText(),
            "counter_state": self.counter_state.currentText(),
            "counter_coupling": self.counter_coupling.currentText(),
            "counter_gate": self.counter_gate.currentText(),
            "counter_hf_rejection": self.counter_hf_rejection.isChecked(),
            "counter_level": self.counter_level.text().strip(),
            "counter_sensitivity": self.counter_sensitivity.text().strip(),
        }

    def _load_advanced_defaults(self, defaults: Mapping[str, object]) -> None:
        def text(name: str, fallback: str) -> str:
            return str(defaults.get(name, fallback))

        linked = self._calculator_load_models.get(self._visible_form_channel)
        self._syncing_from_calculator = True
        try:
            self.sample_load_estimate.set_linked_model(linked)
            if linked is None or not linked.is_measured_curve:
                if linked is None:
                    self.sample_load_estimate.load_defaults(defaults)
                else:
                    self.sample_load_estimate.inputs_changed.emit()
            else:
                self.sample_load_estimate.inputs_changed.emit()
        finally:
            self._syncing_from_calculator = False
        self.mod_enabled.setChecked(bool(defaults.get("modulation_enabled", False)))
        mod_type = text("modulation_type", "AM")
        with QSignalBlocker(self.mod_type):
            self.mod_type.setCurrentText(mod_type)
        self._visible_mod_type = mod_type
        with QSignalBlocker(self.mod_source):
            self.mod_source.setCurrentText(text("modulation_source", "INT"))
        self.mod_rate.setText(text("modulation_rate", "1 kHz"))
        self.mod_shape.setCurrentText(text("modulation_shape", "SIN"))
        self.mod_polarity.setCurrentText(text("modulation_polarity", "POS"))
        mod_param = text("modulation_parameter", "50")
        self.mod_parameter.setText(mod_param)
        self._channel_mod_parameters[(self._visible_form_channel, mod_type)] = mod_param
        self._update_modulation_parameter_ui(mod_type, preserve_current=True)
        self.sweep_enabled.setChecked(bool(defaults.get("sweep_enabled", False)))
        self.sweep_start.setText(text("sweep_start", "100 Hz"))
        self.sweep_stop.setText(text("sweep_stop", "1 kHz"))
        self.sweep_duration.setText(text("sweep_duration", "1 s"))
        self.sweep_start_hold.setText(text("sweep_start_hold", "0 s"))
        self.sweep_stop_hold.setText(text("sweep_stop_hold", "0 s"))
        self.sweep_return_time.setText(text("sweep_return_time", "0 s"))
        self.sweep_spacing.setCurrentText(text("sweep_spacing", "LIN"))
        self.sweep_steps.setValue(int(defaults.get("sweep_steps", 10)))
        self.sweep_trigger.setCurrentText(text("sweep_trigger", "INT"))
        self.sweep_trigger_slope.setCurrentText(text("sweep_trigger_slope", "POS"))
        self.sweep_trigger_out.setCurrentText(text("sweep_trigger_out", "OFF"))
        self.burst_enabled.setChecked(bool(defaults.get("burst_enabled", False)))
        self.burst_mode.setCurrentText(text("burst_mode", "TRIG"))
        self.burst_cycles.setValue(int(defaults.get("burst_cycles", 1)))
        self.burst_phase.setText(text("burst_phase", "0"))
        self.burst_period.setText(text("burst_period", "1 ms"))
        self.burst_delay.setText(text("burst_delay", "0 s"))
        self.burst_trigger.setCurrentText(text("burst_trigger", "INT"))
        self.burst_trigger_slope.setCurrentText(text("burst_trigger_slope", "POS"))
        self.burst_trigger_out.setCurrentText(text("burst_trigger_out", "OFF"))
        self.burst_gate_polarity.setCurrentText(text("burst_gate_polarity", "NORM"))
        self.burst_idle.setCurrentText(text("burst_idle", "FPT"))
        self.counter_state.setCurrentText(text("counter_state", "OFF"))
        self.counter_coupling.setCurrentText(text("counter_coupling", "AC"))
        self.counter_gate.setCurrentText(text("counter_gate", "AUTO"))
        self.counter_hf_rejection.setChecked(
            bool(defaults.get("counter_hf_rejection", False))
        )
        self.counter_level.setText(text("counter_level", "0 V"))
        self.counter_sensitivity.setText(text("counter_sensitivity", "25"))

    def voltage_entry_modes(self) -> dict[int, str]:
        """Display preferences only; incomplete numeric drafts need not parse."""
        modes = {channel: snapshot.level_mode for channel, snapshot in self._channel_form_snapshots.items()}
        modes[int(self.channel.currentText())] = (
            "High Level / Low Level" if self.level_mode.currentText() == self.LEVEL_MODE_HIGH_LOW
            else "Amplitude / Offset"
        )
        return modes

    def configuration_snapshot(self) -> RigolConfigurationSnapshot:
        """Return the visible carrier state without communicating with hardware."""
        return self._form_snapshot()

    def _form_snapshot(
        self, *, draft_fallback: RigolConfigurationSnapshot | None = None,
    ) -> RigolConfigurationSnapshot:
        # A channel switch stores editable state. Invalid numbers remain in
        # separate drafts and the fallback is never used to build a command.
        try:
            frequency = self._effective_frequency()
        except (ValueError, SafetyViolation):
            if draft_fallback is None:
                raise
            frequency = draft_fallback.frequency

        preferred = (
            "mV"
            if (
                "mV" in self.high_level.text()
                or "mV" in self.low_level.text()
                or "mV" in self.offset.text()
                or "mV" in self.vpp.text()
            )
            else (
                "V"
                if (
                    "V" in self.high_level.text()
                    or "V" in self.low_level.text()
                    or "V" in self.offset.text()
                    or "V" in self.vpp.text()
                )
                else None
            )
        )
        try:
            high, low = self._effective_levels()
            high_level = self._format_voltage(high, preferred_unit=preferred)
            low_level = self._format_voltage(low, preferred_unit=preferred)
        except (ValueError, SafetyViolation):
            if draft_fallback is None:
                raise
            high_level, low_level = draft_fallback.high_level, draft_fallback.low_level
        return RigolConfigurationSnapshot(
            channel=int(self.channel.currentText()),
            waveform=self.waveform.currentText(),
            time_mode=self.time_mode.currentText(),
            frequency=frequency,
            level_mode=(
                "High Level / Low Level"
                if self.level_mode.currentText() == self.LEVEL_MODE_HIGH_LOW
                else "Amplitude / Offset"
            ),
            high_level=high_level,
            low_level=low_level,
            output_load=self.load.text().strip(),
            phase_deg=self.phase.text().strip(),
            square_duty_percent=self.duty.text().strip(),
            ramp_symmetry_percent=self.ramp_symmetry.text().strip(),
            pulse_width=self.pulse_width.text().strip(),
            pulse_leading=self.pulse_leading.text().strip(),
            pulse_trailing=self.pulse_trailing.text().strip(),
            output_polarity=self.output_polarity.currentText(),
            output_mode=self.output_mode.currentText(),
            gate_polarity=self.gate_polarity.currentText(),
            sync_enabled=self.sync_enabled.isChecked(),
            sync_polarity=self.sync_polarity.currentText(),
            sync_delay=self.sync_delay.text().strip(),
        )

    def configuration_review_snapshot_for(self, channel: int):
        """Do not present another channel's fallback draft as known state."""
        if (channel != int(self.channel.currentText())
                and channel not in self._channel_form_snapshots
                and channel not in self._confirmed_carrier_configs):
            return None
        return self.configuration_snapshot_for(channel)

    def configuration_snapshot_for(
        self, channel: int | None = None
    ) -> RigolConfigurationSnapshot:
        """Return the best confirmed/basic form snapshot for one channel."""

        channel = channel or int(self.channel.currentText())
        if channel == int(self.channel.currentText()):
            return self.configuration_snapshot()
        cached = self._channel_form_snapshots.get(channel)
        if cached is not None:
            return cached
        carrier = self._confirmed_carrier_configs.get(channel)
        if carrier is None:
            return replace(self.configuration_snapshot(), channel=channel)
        visible = self.configuration_snapshot()
        preferred = (
            "mV"
            if ("mV" in visible.high_level or "mV" in visible.low_level)
            else ("V" if ("V" in visible.high_level or "V" in visible.low_level) else None)
        )
        return RigolConfigurationSnapshot(
            channel=channel,
            waveform=carrier.waveform,
            time_mode=visible.time_mode,
            frequency=format_quantity_auto(
                carrier.frequency_hz, DIMENSION_FREQUENCY, precision=15
            ),
            level_mode=visible.level_mode,
            high_level=self._format_voltage(carrier.high_level_v, preferred_unit=preferred),
            low_level=self._format_voltage(carrier.low_level_v, preferred_unit=preferred),
            output_load=str(carrier.output_load),
            phase_deg=f"{carrier.phase_deg:.12g}",
            square_duty_percent=f"{carrier.square_duty_percent or 50:.12g}",
            ramp_symmetry_percent=f"{carrier.ramp_symmetry_percent or 50:.12g}",
            pulse_width=(
                format_quantity_auto(carrier.pulse_width_s, DIMENSION_TIME)
                if carrier.pulse_width_s is not None
                else "100 us"
            ),
            pulse_leading=(
                format_quantity_auto(carrier.pulse_leading_s, DIMENSION_TIME)
                if carrier.pulse_leading_s is not None
                else "10 ns"
            ),
            pulse_trailing=(
                format_quantity_auto(carrier.pulse_trailing_s, DIMENSION_TIME)
                if carrier.pulse_trailing_s is not None
                else "10 ns"
            ),
            # Output settings are not confirmed/cached independently by the page.
            # Preserve the visible form values rather than inventing another
            # channel's hardware state.
            output_polarity=visible.output_polarity,
            output_mode=visible.output_mode,
            gate_polarity=visible.gate_polarity,
            sync_enabled=visible.sync_enabled,
            sync_polarity=visible.sync_polarity,
            sync_delay=visible.sync_delay,
        )

    @staticmethod
    def _numeric_output_load_ohm(raw_load: object) -> float | None:
        if raw_load is None or isinstance(raw_load, bool):
            return None
        if isinstance(raw_load, (int, float)):
            value = float(raw_load)
            return value if math.isfinite(value) and value > 0 else None
        text = str(raw_load).strip().upper()
        if not text or text in {"HIGHZ", "INF", "INFINITY"}:
            return None
        try:
            value = float(text)
            return value if math.isfinite(value) and value > 0 else None
        except ValueError:
            pass
        try:
            parsed = parse_quantity(text, DIMENSION_RESISTANCE).si_value
            return parsed if math.isfinite(parsed) and parsed > 0 else None
        except ValueError:
            return None

    @staticmethod
    def _modulation_parameter_spec(
        modulation_type: str,
    ) -> tuple[str | None, str, str]:
        specs: dict[str, tuple[str | None, str, str]] = {
            "AM": (None, "%", "AM depth"),
            "FM": (DIMENSION_FREQUENCY, "Hz", "FM deviation"),
            "PM": (None, "deg", "PM phase deviation"),
            "ASK": (DIMENSION_VOLTAGE, "V", "ASK amplitude"),
            "FSK": (DIMENSION_FREQUENCY, "Hz", "FSK hop frequency"),
            "PSK": (None, "deg", "PSK phase"),
            "PWM": (None, "%", "PWM duty deviation"),
        }
        return specs.get(modulation_type.upper(), (None, "1", "modulation parameter"))

    def manual_metadata_values(self) -> tuple[ManualMetadataValue, ...]:
        """Return confirmed Rigol carrier, output, advanced, and counter values without I/O."""

        values: list[ManualMetadataValue] = []
        seen_keys: set[str] = set()

        def add(
            key: str,
            label: str,
            dimension: str | None,
            unit: str,
            value: float | None,
            *,
            source: str,
            recorded_at_utc: datetime | None = None,
        ) -> None:
            if (
                key in seen_keys
                or value is None
                or isinstance(value, bool)
                or not math.isfinite(float(value))
            ):
                return
            seen_keys.add(key)
            values.append(
                ManualMetadataValue(
                    key=key,
                    device="Rigol DG1032Z",
                    label=label,
                    dimension=dimension,
                    unit=unit,
                    value_si=float(value),
                    source=source,
                    recorded_at_utc=recorded_at_utc,
                )
            )

        for channel in (1, 2):
            prefix = f"rigol.{channel}"
            config = self._confirmed_carrier_configs.get(channel)
            carrier_at = self._confirmed_carrier_recorded_at.get(channel)
            output_cfg = self._confirmed_output_configs.get(channel)
            output_at = self._confirmed_output_recorded_at.get(channel)
            if config is not None:
                add(
                    f"{prefix}.frequency_hz",
                    f"Rigol CH{channel} · frequency",
                    DIMENSION_FREQUENCY,
                    "Hz",
                    config.frequency_hz,
                    source="last confirmed Rigol carrier configuration",
                    recorded_at_utc=carrier_at,
                )
                add(
                    f"{prefix}.high_level_v",
                    f"Rigol CH{channel} · high level",
                    DIMENSION_VOLTAGE,
                    "V",
                    config.high_level_v,
                    source="last confirmed Rigol carrier configuration",
                    recorded_at_utc=carrier_at,
                )
                add(
                    f"{prefix}.low_level_v",
                    f"Rigol CH{channel} · low level",
                    DIMENSION_VOLTAGE,
                    "V",
                    config.low_level_v,
                    source="last confirmed Rigol carrier configuration",
                    recorded_at_utc=carrier_at,
                )
                add(
                    f"{prefix}.amplitude_vpp_v",
                    f"Rigol CH{channel} · amplitude (Vpp)",
                    DIMENSION_VOLTAGE,
                    "V",
                    config.high_level_v - config.low_level_v,
                    source="last confirmed Rigol carrier configuration",
                    recorded_at_utc=carrier_at,
                )
                add(
                    f"{prefix}.offset_v",
                    f"Rigol CH{channel} · offset",
                    DIMENSION_VOLTAGE,
                    "V",
                    0.5 * (config.high_level_v + config.low_level_v),
                    source="last confirmed Rigol carrier configuration",
                    recorded_at_utc=carrier_at,
                )
                add(
                    f"{prefix}.phase_deg",
                    f"Rigol CH{channel} · phase",
                    None,
                    "deg",
                    config.phase_deg,
                    source="last confirmed Rigol carrier configuration",
                    recorded_at_utc=carrier_at,
                )
                raw_load = (
                    output_cfg.output_load
                    if output_cfg is not None
                    else config.output_load
                )
                load_ohm = self._numeric_output_load_ohm(raw_load)
                if load_ohm is not None:
                    add(
                        f"{prefix}.output_load_ohm",
                        f"Rigol CH{channel} · output load",
                        DIMENSION_RESISTANCE,
                        "ohm",
                        load_ohm,
                        source=(
                            "last confirmed Rigol output configuration"
                            if output_cfg is not None
                            else "last confirmed Rigol carrier configuration"
                        ),
                        recorded_at_utc=output_at if output_cfg is not None else carrier_at,
                    )
                if config.square_duty_percent is not None:
                    add(
                        f"{prefix}.square_duty_percent",
                        f"Rigol CH{channel} · square duty",
                        None,
                        "%",
                        config.square_duty_percent,
                        source="last confirmed Rigol carrier configuration",
                        recorded_at_utc=carrier_at,
                    )
                if config.ramp_symmetry_percent is not None:
                    add(
                        f"{prefix}.ramp_symmetry_percent",
                        f"Rigol CH{channel} · ramp symmetry",
                        None,
                        "%",
                        config.ramp_symmetry_percent,
                        source="last confirmed Rigol carrier configuration",
                        recorded_at_utc=carrier_at,
                    )
                if config.pulse_width_s is not None:
                    add(
                        f"{prefix}.pulse_width_s",
                        f"Rigol CH{channel} · pulse width",
                        DIMENSION_TIME,
                        "s",
                        config.pulse_width_s,
                        source="last confirmed Rigol carrier configuration",
                        recorded_at_utc=carrier_at,
                    )
                if config.pulse_leading_s is not None:
                    add(
                        f"{prefix}.pulse_leading_s",
                        f"Rigol CH{channel} · pulse leading edge",
                        DIMENSION_TIME,
                        "s",
                        config.pulse_leading_s,
                        source="last confirmed Rigol carrier configuration",
                        recorded_at_utc=carrier_at,
                    )
                if config.pulse_trailing_s is not None:
                    add(
                        f"{prefix}.pulse_trailing_s",
                        f"Rigol CH{channel} · pulse trailing edge",
                        DIMENSION_TIME,
                        "s",
                        config.pulse_trailing_s,
                        source="last confirmed Rigol carrier configuration",
                        recorded_at_utc=carrier_at,
                    )

            if output_cfg is not None:
                load_ohm = self._numeric_output_load_ohm(output_cfg.output_load)
                if load_ohm is not None:
                    add(
                        f"{prefix}.output_load_ohm",
                        f"Rigol CH{channel} · output load",
                        DIMENSION_RESISTANCE,
                        "ohm",
                        load_ohm,
                        source="last confirmed Rigol output configuration",
                        recorded_at_utc=output_at,
                    )
                add(
                    f"{prefix}.sync_delay_s",
                    f"Rigol CH{channel} · SYNC delay",
                    DIMENSION_TIME,
                    "s",
                    output_cfg.sync_delay_s,
                    source="last confirmed Rigol output configuration",
                    recorded_at_utc=output_at,
                )

            adv_states = self._confirmed_advanced_states.get(channel, {})
            mod_cfg = self._confirmed_modulation_configs.get(channel)
            if (
                mod_cfg is not None
                and mod_cfg.enabled
                and adv_states.get("modulation") is True
            ):
                mod_at = self._confirmed_advanced_recorded_at.get((channel, "modulation"))
                add(
                    f"{prefix}.modulation.rate_hz",
                    f"Rigol CH{channel} · modulation rate",
                    DIMENSION_FREQUENCY,
                    "Hz",
                    mod_cfg.rate_hz,
                    source="last confirmed Rigol modulation configuration",
                    recorded_at_utc=mod_at,
                )
                param_dim, param_unit, param_desc = self._modulation_parameter_spec(
                    mod_cfg.modulation_type
                )
                add(
                    f"{prefix}.modulation.parameter",
                    f"Rigol CH{channel} · {param_desc}",
                    param_dim,
                    param_unit,
                    mod_cfg.parameter,
                    source="last confirmed Rigol modulation configuration",
                    recorded_at_utc=mod_at,
                )

            sweep_cfg = self._confirmed_sweep_configs.get(channel)
            if (
                sweep_cfg is not None
                and sweep_cfg.enabled
                and adv_states.get("sweep") is True
            ):
                sweep_at = self._confirmed_advanced_recorded_at.get((channel, "sweep"))
                add(
                    f"{prefix}.sweep.start_hz",
                    f"Rigol CH{channel} · sweep start frequency",
                    DIMENSION_FREQUENCY,
                    "Hz",
                    sweep_cfg.start_hz,
                    source="last confirmed Rigol sweep configuration",
                    recorded_at_utc=sweep_at,
                )
                add(
                    f"{prefix}.sweep.stop_hz",
                    f"Rigol CH{channel} · sweep stop frequency",
                    DIMENSION_FREQUENCY,
                    "Hz",
                    sweep_cfg.stop_hz,
                    source="last confirmed Rigol sweep configuration",
                    recorded_at_utc=sweep_at,
                )
                add(
                    f"{prefix}.sweep.duration_s",
                    f"Rigol CH{channel} · sweep duration",
                    DIMENSION_TIME,
                    "s",
                    sweep_cfg.duration_s,
                    source="last confirmed Rigol sweep configuration",
                    recorded_at_utc=sweep_at,
                )

            burst_cfg = self._confirmed_burst_configs.get(channel)
            if (
                burst_cfg is not None
                and burst_cfg.enabled
                and adv_states.get("burst") is True
            ):
                burst_at = self._confirmed_advanced_recorded_at.get((channel, "burst"))
                add(
                    f"{prefix}.burst.cycles_count",
                    f"Rigol CH{channel} · burst cycles",
                    None,
                    "count",
                    float(burst_cfg.cycles),
                    source="last confirmed Rigol burst configuration",
                    recorded_at_utc=burst_at,
                )
                add(
                    f"{prefix}.burst.period_s",
                    f"Rigol CH{channel} · burst period",
                    DIMENSION_TIME,
                    "s",
                    burst_cfg.period_s,
                    source="last confirmed Rigol burst configuration",
                    recorded_at_utc=burst_at,
                )
                add(
                    f"{prefix}.burst.delay_s",
                    f"Rigol CH{channel} · burst delay",
                    DIMENSION_TIME,
                    "s",
                    burst_cfg.delay_s,
                    source="last confirmed Rigol burst configuration",
                    recorded_at_utc=burst_at,
                )
                add(
                    f"{prefix}.burst.phase_deg",
                    f"Rigol CH{channel} · burst phase",
                    None,
                    "deg",
                    burst_cfg.phase_deg,
                    source="last confirmed Rigol burst configuration",
                    recorded_at_utc=burst_at,
                )

        counter = self._last_counter_reading
        if counter is not None:
            counter_at = self._last_counter_recorded_at
            add(
                "rigol.counter.frequency_hz",
                "Rigol counter · frequency",
                DIMENSION_FREQUENCY,
                "Hz",
                counter.frequency_hz,
                source="last confirmed Rigol counter reading",
                recorded_at_utc=counter_at,
            )
            add(
                "rigol.counter.period_s",
                "Rigol counter · period",
                DIMENSION_TIME,
                "s",
                counter.period_s,
                source="last confirmed Rigol counter reading",
                recorded_at_utc=counter_at,
            )
            add(
                "rigol.counter.duty_percent",
                "Rigol counter · duty",
                None,
                "%",
                counter.duty_percent,
                source="last confirmed Rigol counter reading",
                recorded_at_utc=counter_at,
            )
            add(
                "rigol.counter.positive_width_s",
                "Rigol counter · positive width",
                DIMENSION_TIME,
                "s",
                counter.positive_width_s,
                source="last confirmed Rigol counter reading",
                recorded_at_utc=counter_at,
            )
            add(
                "rigol.counter.negative_width_s",
                "Rigol counter · negative width",
                DIMENSION_TIME,
                "s",
                counter.negative_width_s,
                source="last confirmed Rigol counter reading",
                recorded_at_utc=counter_at,
            )
        return tuple(values)

    def station_state_snapshot(
        self,
        *,
        idn: str = "",
        connection_state: str | None = None,
    ) -> DeviceStateSnapshot:
        """Return a non-blocking cached snapshot of Rigol CH1/CH2 settings without I/O."""

        state = (
            (connection_state or self._device_state_value or "disconnected")
            .strip()
            .lower()
            .replace(" ", "_")
        )
        attributes: dict[str, str | bool | int | float | None] = {}
        for channel in (1, 2):
            prefix = f"ch{channel}"
            carrier = self._confirmed_carrier_configs.get(channel)
            output_cfg = self._confirmed_output_configs.get(channel)
            adv_states = self._confirmed_advanced_states.get(channel, {})
            mod_cfg = self._confirmed_modulation_configs.get(channel)
            sweep_cfg = self._confirmed_sweep_configs.get(channel)
            burst_cfg = self._confirmed_burst_configs.get(channel)

            raw_load = (
                output_cfg.output_load
                if output_cfg is not None
                else (carrier.output_load if carrier is not None else None)
            )
            load_attr: str | float | None
            if raw_load is None:
                load_attr = None
            elif isinstance(raw_load, str) and raw_load.strip().upper() in {
                "HIGHZ",
                "INF",
                "INFINITY",
            }:
                load_attr = "HIGHZ"
            else:
                numeric_load = self._numeric_output_load_ohm(raw_load)
                load_attr = numeric_load if numeric_load is not None else str(raw_load)

            mod_active = adv_states.get("modulation") is True and mod_cfg is not None
            sweep_active = adv_states.get("sweep") is True and sweep_cfg is not None
            burst_active = adv_states.get("burst") is True and burst_cfg is not None

            attributes[f"{prefix}.output_enabled"] = (
                bool(self._output_states[channel])
                if self._output_state_known.get(channel)
                else None
            )
            attributes[f"{prefix}.waveform"] = (
                str(carrier.waveform) if carrier is not None else None
            )
            attributes[f"{prefix}.output_load"] = load_attr
            attributes[f"{prefix}.output_polarity"] = (
                str(output_cfg.polarity) if output_cfg is not None else None
            )
            attributes[f"{prefix}.output_mode"] = (
                str(output_cfg.mode) if output_cfg is not None else None
            )
            attributes[f"{prefix}.gate_polarity"] = (
                str(output_cfg.gate_polarity) if output_cfg is not None else None
            )
            attributes[f"{prefix}.sync_enabled"] = (
                bool(output_cfg.sync_enabled) if output_cfg is not None else None
            )
            attributes[f"{prefix}.sync_polarity"] = (
                str(output_cfg.sync_polarity) if output_cfg is not None else None
            )
            attributes[f"{prefix}.modulation_enabled"] = adv_states.get("modulation")
            attributes[f"{prefix}.modulation_type"] = (
                str(mod_cfg.modulation_type) if mod_active else None
            )
            attributes[f"{prefix}.modulation_source"] = (
                str(mod_cfg.source) if mod_active else None
            )
            attributes[f"{prefix}.modulation_shape"] = (
                str(mod_cfg.internal_shape) if mod_active else None
            )
            attributes[f"{prefix}.sweep_enabled"] = adv_states.get("sweep")
            attributes[f"{prefix}.sweep_spacing"] = (
                str(sweep_cfg.spacing) if sweep_active else None
            )
            attributes[f"{prefix}.burst_enabled"] = adv_states.get("burst")
            attributes[f"{prefix}.burst_mode"] = (
                str(burst_cfg.mode) if burst_active else None
            )

        return DeviceStateSnapshot(
            device_id="rigol",
            device_label="Rigol DG1032Z",
            connection_state=state,
            captured_at_utc=datetime.now(UTC),
            idn=idn,
            numeric_values=self.manual_metadata_values(),
            attributes=attributes,
        )

    @staticmethod
    def _format_voltage(value_v: float, preferred_unit: str | None = None) -> str:
        # Formatting must preserve raw requests and derived half-step endpoints.
        if abs(value_v) < 1e-12:
            value_v = 0.0
            if preferred_unit == "mV":
                return "0 mV"
            if preferred_unit == "V":
                return "0 V"
            return "0 V"
        if preferred_unit == "mV":
            return f"{value_v * 1e3:.15g} mV"
        if preferred_unit == "V":
            return f"{value_v:.15g} V"
        if 0 < abs(value_v) < 1:
            return f"{value_v * 1e3:.15g} mV"
        return f"{value_v:.15g} V"

    def _new_ui_operation(
        self,
        operation: str,
        payload: object,
        *,
        purpose: str,
        request_id: int | None = None,
    ) -> _RigolUiOperation:
        if request_id is None:
            self._next_ui_request_id += 1
            request_id = self._next_ui_request_id
        channel: int | None = None
        requested_output: bool | None = None
        if operation == "set_output":
            try:
                raw_channel, raw_enabled = payload  # type: ignore[misc]
                channel = int(raw_channel)
                requested_output = bool(raw_enabled)
            except (TypeError, ValueError):
                pass
        else:
            raw_channel = getattr(payload, "channel", None)
            if raw_channel is not None:
                try:
                    channel = int(raw_channel)
                except (TypeError, ValueError):
                    pass
        return _RigolUiOperation(
            request_id=request_id,
            operation=operation,
            channel=channel,
            purpose=purpose,
            payload=payload,
            requested_output=requested_output,
        )

    def _dispatch_ui_operation(
        self,
        operation: str,
        payload: object,
        *,
        purpose: str,
        request_id: int | None = None,
    ) -> _RigolUiOperation:
        request = self._new_ui_operation(
            operation,
            payload,
            purpose=purpose,
            request_id=request_id,
        )
        self._issue_ui_operation(request)
        return request

    def _issue_ui_operation(self, request: _RigolUiOperation) -> None:
        self._issuing_ui_operation = request
        self._issuing_ui_operation_was_queued = False
        try:
            self._controller.call(request.operation, request.payload)
        finally:
            self._issuing_ui_operation = None
            self._issuing_ui_operation_was_queued = False

    def _controller_request_queued(self, operation: str, payload: object) -> None:
        """Record the worker FIFO position, including calls made outside this page."""

        issuing = self._issuing_ui_operation
        if issuing is not None and issuing.operation == operation:
            request = issuing
            self._issuing_ui_operation_was_queued = True
        else:
            request = self._new_ui_operation(
                operation,
                payload,
                purpose="observed_external_request",
            )
        self._queued_ui_operations[operation].append(request)
        self._sync_screen_traffic(operation)

    def _sync_screen_traffic(self, operation: str, *, succeeded: bool = False) -> None:
        if operation == "capture_screen":
            return
        self.screen_preview.set_control_activity(
            any(queue for name, queue in self._queued_ui_operations.items() if name != "capture_screen"),
            applied=succeeded and operation in self._SCREEN_REFRESH_OPERATIONS,
        )

    def _completion_request(self, operation: str) -> _RigolUiOperation | None:
        # A GUI-thread operation guard reports its error synchronously and does
        # not emit controller.request. Associate that failure with the call
        # currently being issued instead of consuming an older worker request.
        issuing = self._issuing_ui_operation
        if (
            issuing is not None
            and issuing.operation == operation
            and not self._issuing_ui_operation_was_queued
        ):
            return issuing
        queue = self._queued_ui_operations.get(operation)
        if not queue:
            return None
        request = queue.popleft()
        if not queue:
            self._queued_ui_operations.pop(operation, None)
        return request

    def _set_pending_output(
        self,
        request: _RigolUiOperation,
        *,
        enable: bool,
        stage: str,
    ) -> None:
        self._stop_live_arrow_repeats()
        self._pending_output_enable = enable
        self._pending_output_channel = request.channel
        self._pending_output_request_id = request.request_id
        self._pending_output_stage = stage
        self._refresh_rigol_output_controls()

    def _clear_pending_output(self, *, request_id: int | None = None) -> bool:
        if (
            request_id is not None
            and self._pending_output_request_id != request_id
        ):
            return False
        self._pending_output_enable = False
        self._pending_output_channel = None
        self._pending_output_request_id = None
        self._pending_output_stage = None
        self._pending_output_config = None
        self._refresh_rigol_output_controls()
        return True

    def _pending_output_matches(
        self,
        request: _RigolUiOperation | None,
        *,
        stage: str | None = None,
    ) -> bool:
        if request is None or self._pending_output_request_id is None:
            return False
        return (
            request.request_id == self._pending_output_request_id
            and request.channel == self._pending_output_channel
            and (stage is None or self._pending_output_stage == stage)
        )

    def _advanced_controls(self) -> tuple[tuple[str, CheckBox, QPushButton], ...]:
        controls: list[tuple[str, CheckBox, QPushButton]] = []
        for name, checkbox_name, button_name in (
            ("modulation", "mod_enabled", "mod_apply_button"),
            ("sweep", "sweep_enabled", "sweep_apply_button"),
            ("burst", "burst_enabled", "burst_apply_button"),
        ):
            checkbox = getattr(self, checkbox_name, None)
            button = getattr(self, button_name, None)
            if isinstance(checkbox, CheckBox) and isinstance(button, QPushButton):
                controls.append((name, checkbox, button))
        return tuple(controls)

    def _refresh_confirmed_advanced_controls(self) -> None:
        if not hasattr(self, "channel"):
            return
        channel = int(self.channel.currentText())
        states = self._confirmed_advanced_states[channel]
        for name, checkbox, apply_button in self._advanced_controls():
            confirmed = states[name]
            pending = (channel, name) in self._pending_advanced_requests
            # The checkbox is the editable requested configuration. Hardware
            # confirmation is separate session state and must never overwrite
            # a saved form value merely because this session has no readback.
            checkbox.setEnabled(not pending)
            apply_button.setEnabled(not pending)
            semantic = "pending" if pending else "unknown" if confirmed is None else "confirmed"
            checkbox.setProperty("confirmationState", semantic)
            if pending:
                checkbox.setToolTip(
                    f"CH{channel} {name}: waiting for hardware readback."
                )
            elif confirmed is None:
                checkbox.setToolTip(
                    f"CH{channel} {name}: hardware state has not been confirmed in this session."
                )
            else:
                checkbox.setToolTip(
                    f"CH{channel} {name}: hardware confirmed "
                    f"{'ON' if confirmed else 'OFF'}."
                )
            checkbox.style().unpolish(checkbox)
            checkbox.style().polish(checkbox)
        self._refresh_manual_trigger_controls()

        self._update_sample_load_estimate()

    def _refresh_manual_trigger_controls(self, *_args: object) -> None:
        if not all(
            hasattr(self, name)
            for name in (
                "channel",
                "sweep_trigger_button",
                "burst_trigger_button",
            )
        ):
            return
        channel = int(self.channel.currentText())
        output_on = (
            self._output_state_known[channel] and self._output_states[channel]
        )
        states = self._confirmed_advanced_states[channel]
        sweep_ready = (
            output_on
            and states["sweep"] is True
            and self.sweep_trigger.currentText() == "MAN"
        )
        burst_ready = (
            output_on
            and states["burst"] is True
            and self.burst_mode.currentText() in {"TRIG", "INF"}
            and self.burst_trigger.currentText() == "MAN"
        )
        self.sweep_trigger_button.setEnabled(sweep_ready)
        self.burst_trigger_button.setEnabled(burst_ready)
        self.sweep_trigger_button.setToolTip(
            "Ready: sweep is hardware-confirmed, source is MAN, and OUTPUT is ON."
            if sweep_ready
            else "Requires confirmed sweep ON, trigger source MAN, and physical OUTPUT ON."
        )
        self.burst_trigger_button.setToolTip(
            "Ready: triggered burst is hardware-confirmed, source is MAN, and OUTPUT is ON."
            if burst_ready
            else "Requires confirmed burst ON in TRIG or INF mode, source MAN, and physical OUTPUT ON."
        )

    def _queue_advanced_configuration(
        self,
        operation: str,
        mode: str,
        config: object,
    ) -> None:
        if not self._is_device_connected():
            self.banner.show_message(
                f"Rigol is disconnected. {mode.capitalize()} settings validated locally.",
                severity="info",
                timeout_ms=5_000,
            )
            return
        channel = int(getattr(config, "channel"))
        key = (channel, mode)
        if key in self._pending_advanced_requests:
            return
        request = self._new_ui_operation(
            operation,
            config,
            purpose=f"advanced_{mode}",
        )
        self._pending_advanced_requests[key] = request.request_id
        self._refresh_confirmed_advanced_controls()
        self._issue_ui_operation(request)

    def _complete_advanced_configuration(
        self,
        request: _RigolUiOperation | None,
        *,
        succeeded: bool,
    ) -> None:
        if request is None or request.channel not in (1, 2):
            return
        mode_for_operation = {
            "configure_modulation": "modulation",
            "configure_sweep": "sweep",
            "configure_burst": "burst",
        }
        mode = mode_for_operation.get(request.operation)
        if mode is None:
            return
        key = (request.channel, mode)
        if self._pending_advanced_requests.get(key) == request.request_id:
            self._pending_advanced_requests.pop(key, None)
        if succeeded and hasattr(request.payload, "enabled"):
            self._confirmed_advanced_states[request.channel][mode] = bool(
                getattr(request.payload, "enabled")
            )
            self._confirmed_advanced_recorded_at[(request.channel, mode)] = datetime.now(
                UTC
            )
            if isinstance(request.payload, RigolModulationConfig):
                self._confirmed_modulation_configs[request.channel] = request.payload
            elif isinstance(request.payload, RigolFrequencySweepConfig):
                self._confirmed_sweep_configs[request.channel] = request.payload
            elif isinstance(request.payload, RigolBurstConfig):
                self._confirmed_burst_configs[request.channel] = request.payload
        self._refresh_confirmed_advanced_controls()

    def set_capabilities(self, capabilities: object) -> None:
        supports = getattr(capabilities, "supports", lambda _feature: False)
        features = (
            ("modulation", "MOD"),
            ("frequency_sweep", "SWEEP"),
            ("burst", "BURST"),
            ("phase_sync", "PHASE SYNC"),
            ("counter", "COUNTER"),
            ("harmonics", "HARMONICS (guarded)"),
            ("waveform_sum", "SUM (guarded)"),
        )
        supported = [label for feature, label in features if supports(feature)]
        for index, feature in enumerate(("modulation", "frequency_sweep", "burst", "counter")):
            self.advanced.setTabEnabled(index, bool(supports(feature)))
        self.sync_phases_button.setEnabled(bool(supports("phase_sync")))
        self.capability_badge.setText("Capabilities: " + (" · ".join(supported) if supported else "no extensions"))

    def _device_state_changed(self, state: str) -> None:
        normalized = str(state).strip().lower()
        self._device_state_value = normalized
        self.device_state.setText(normalized.replace("_", " ").upper())
        semantic_state = {
            "verified": "verified",
            "output_off": "verified",
            "output_on": "active",
            "fault": "fault",
            "unknown": "fault",
        }.get(normalized, "neutral")
        for widget in (self.device_led, self.device_state):
            widget.setProperty("deviceState", semantic_state)
            widget.style().unpolish(widget)
            widget.style().polish(widget)
        if normalized == "output_off":
            for channel in (1, 2):
                self._output_states[channel] = False
                self._output_state_known[channel] = True
                self.output_state_changed.emit(str(channel), "off")
        elif normalized == "output_on":
            # The controller state confirms that at least one physical output
            # is active, but it does not identify CH1/CH2.  Never paint the
            # currently selected channel as OFF on the strength of that
            # aggregate state alone; wait for the channel-specific result.
            if self._pending_output_channel is not None:
                self._output_state_known[self._pending_output_channel] = False
                self.output_state_changed.emit(str(self._pending_output_channel), "unknown")
            elif not any(
                self._output_state_known[channel] and self._output_states[channel]
                for channel in (1, 2)
            ):
                for channel in (1, 2):
                    self._set_rigol_channel_output_unknown(channel)
        elif normalized in {"disconnected", "fault", "unknown"}:
            self._stop_live_arrow_repeats()
            self._pending_live_setpoints.clear()
            self._execution_readbacks.clear()
            self._last_execution_render = None
            for channel in (1, 2):
                self._set_rigol_channel_output_unknown(channel)
                self._confirmed_carrier_configs[channel] = None
                self._confirmed_carrier_recorded_at[channel] = None
                self._confirmed_output_configs[channel] = None
                self._confirmed_output_recorded_at[channel] = None
                self._confirmed_modulation_configs[channel] = None
                self._confirmed_sweep_configs[channel] = None
                self._confirmed_burst_configs[channel] = None
                for mode in ("modulation", "sweep", "burst"):
                    self._confirmed_advanced_states[channel][mode] = None
                    self._confirmed_advanced_recorded_at.pop((channel, mode), None)
            self._last_counter_reading = None
            self._last_counter_recorded_at = None
            # Never let a late configure completion resume an energising
            # transaction after a connection or fault transition.
            self._pending_output_enable = False
            self._pending_output_channel = None
            self._pending_output_request_id = None
            self._pending_output_stage = None
            self._pending_output_config = None
            self._pending_advanced_requests.clear()
            self._refresh_confirmed_advanced_controls()
        self._refresh_rigol_output_controls()

    def _selected_output_channel_changed(self, value: str) -> None:
        previous_channel = self._visible_form_channel
        next_channel = int(value)
        if previous_channel != next_channel:
            self._stop_live_arrow_repeats()
            self._capture_active_mode_state(previous_channel)
            self._channel_mod_parameters[
                (previous_channel, self.mod_type.currentText())
            ] = self.mod_parameter.text().strip()
            try:
                self._channel_form_snapshots[previous_channel] = replace(
                    self.configuration_snapshot(), channel=previous_channel,
                )
            except (ValueError, SafetyViolation):
                self._channel_incomplete_forms[previous_channel] = replace(
                    self._form_snapshot(draft_fallback=self._channel_form_snapshots[previous_channel]),
                    channel=previous_channel,
                )
            incomplete = previous_channel in self._channel_incomplete_forms
            active_editors = self._active_mode_live_editors()
            self._channel_numeric_drafts[previous_channel] = {
                editor: (editor.number.text(), editor.unit.currentText(), editor.is_draft, editor.input_was_rejected)
                for editor in active_editors if incomplete or editor.is_draft
            }
            self._channel_advanced_defaults[
                previous_channel
            ] = self._advanced_defaults_snapshot()
            self._visible_form_channel = next_channel
            self._load_basic_snapshot(
                self._channel_incomplete_forms.pop(
                    next_channel, self._channel_form_snapshots[next_channel],
                ),
                channel=next_channel,
            )
            for editor, draft in self._channel_numeric_drafts.pop(next_channel, {}).items():
                editor.restore_input(*draft)
            self._load_advanced_defaults(self._channel_advanced_defaults[next_channel])
        self.output_action_context.setText(f"Physical output · CH{value}")
        self._refresh_confirmed_advanced_controls()
        self._refresh_rigol_output_controls()
        if self.execution_badge.isVisible():
            self._render_execution_channel(int(value))

    def _load_basic_snapshot(
        self, snapshot: RigolConfigurationSnapshot, *, channel: int | None = None
    ) -> None:
        """Display one channel's cached form state without issuing device commands."""

        target_channel = channel if channel is not None else snapshot.channel
        with QSignalBlocker(self.waveform):
            self.waveform.setCurrentText(snapshot.waveform)
        self._visible_form_waveform = snapshot.waveform
        self.load.setText(snapshot.output_load)
        self.duty.setText(snapshot.square_duty_percent)
        self.ramp_symmetry.setText(snapshot.ramp_symmetry_percent)
        self.pulse_width.setText(snapshot.pulse_width)
        self.pulse_leading.setText(snapshot.pulse_leading)
        self.pulse_trailing.setText(snapshot.pulse_trailing)
        self.output_polarity.setCurrentText(snapshot.output_polarity)
        self.output_mode.setCurrentText(snapshot.output_mode)
        self.gate_polarity.setCurrentText(snapshot.gate_polarity)
        self.sync_enabled.setChecked(snapshot.sync_enabled)
        self.sync_polarity.setCurrentText(snapshot.sync_polarity)
        self.sync_delay.setText(snapshot.sync_delay)
        if target_channel in self._channel_ac_states:
            self._restore_ac_state(target_channel)
        else:
            with QSignalBlocker(self.time_mode):
                self.time_mode.setCurrentText(snapshot.time_mode)
            self.frequency.setText(snapshot.frequency)
            with QSignalBlocker(self.level_mode):
                self.level_mode.setCurrentText(
                    self.LEVEL_MODE_HIGH_LOW
                    if snapshot.level_mode == "High Level / Low Level"
                    else self.LEVEL_MODE_AMPLITUDE_OFFSET
                )
            self.high_level.setText(snapshot.high_level)
            self.low_level.setText(snapshot.low_level)
            self.phase.setText(snapshot.phase_deg)
            self._sync_period_from_frequency()
            self._sync_vpp_offset_from_levels()
        if snapshot.waveform.upper() == "DC":
            if target_channel in self._channel_dc_states:
                self._restore_dc_state(target_channel)
            else:
                self.offset.setText(snapshot.high_level)
        self._update_dynamic_controls()
        self._update_combined_voltage_usage()

    def _set_rigol_channel_output(self, channel: int, enabled: bool) -> None:
        self._output_states[channel] = enabled
        self._output_state_known[channel] = True
        self._refresh_rigol_output_controls()
        self.output_state_changed.emit(str(channel), "on" if enabled else "off")

    def _set_rigol_channel_output_unknown(self, channel: int) -> None:
        self._output_state_known[channel] = False
        self._refresh_rigol_output_controls()
        self.output_state_changed.emit(str(channel), "unknown")

    def output_state_snapshot(self) -> dict[str, str]:
        return {
            str(channel): (
                "unknown"
                if not self._output_state_known[channel]
                else "on"
                if self._output_states[channel]
                else "off"
            )
            for channel in (1, 2)
        }

    def _refresh_rigol_output_controls(self) -> None:
        channel = int(self.channel.currentText())
        known = self._output_state_known[channel]
        enabled = self._output_states[channel] if known else False
        connected = self._is_device_connected()
        can_send_off = connected or self._device_state_value in {"fault", "unknown"}
        pending = self._pending_output_channel is not None
        pending_enable = pending and self._pending_output_enable
        self.output_on.setChecked(enabled)
        self.output_on.setProperty(
            "controlState", "energized" if enabled else "available"
        )
        state_text = "ON" if enabled else "OFF" if known else "UNKNOWN"
        self.output_channel_state.setText(f"CH{channel} OUTPUT {state_text}")
        self.output_channel_state.setProperty(
            "outputState", "active" if enabled else "neutral"
        )
        # Unknown state blocks energising but retains a best-effort OFF action.
        self.output_on.setEnabled(connected and known and not pending)
        self.output_off.setEnabled(
            can_send_off
            and (enabled or not known or pending_enable)
            and not (pending and not self._pending_output_enable)
        )
        self.output_on.setToolTip(
            f"CH{channel} is confirmed OUTPUT ON."
            if enabled
            else f"Enable CH{channel} after validation and confirmed readback."
        )
        self.output_off.setToolTip(
            "Cancel the pending OUTPUT ON sequence and request a confirmed OFF."
            if pending_enable
            else f"Disable CH{channel} and confirm hardware readback."
            if self.output_off.isEnabled()
            else f"CH{channel} is already confirmed OUTPUT OFF."
        )
        for widget in (self.output_on, self.output_channel_state):
            widget.style().unpolish(widget)
            widget.style().polish(widget)
        self._refresh_manual_trigger_controls()
        self._refresh_live_value_controls()

    def _level_representation_changed(self, mode: str) -> None:
        if self.waveform.currentText() == "DC":
            self._update_dynamic_controls()
            return
        high_low = mode == self.LEVEL_MODE_HIGH_LOW
        source = (self.vpp, self.offset) if high_low else (self.high_level, self.low_level)
        dest = (self.high_level, self.low_level) if high_low else (self.vpp, self.offset)
        draft = any(editor.is_draft for editor in source)
        if high_low:
            converted = self._sync_levels_from_vpp_offset()
        else:
            converted = self._sync_vpp_offset_from_levels()
        if not converted:
            previous = self.LEVEL_MODE_AMPLITUDE_OFFSET if mode == self.LEVEL_MODE_HIGH_LOW else self.LEVEL_MODE_HIGH_LOW
            with QSignalBlocker(self.level_mode):
                self.level_mode.setCurrentText(previous)
            self.banner.show_message("Complete the voltage values before changing their representation.", severity="warning")
        else:
            for editor in source:
                editor.is_draft = False
            for editor in dest:
                editor.is_draft = draft
        self._update_dynamic_controls()

    def _time_representation_changed(self, mode: str) -> None:
        to_period = mode == "Period"
        source, dest = (self.frequency, self.period) if to_period else (self.period, self.frequency)
        converted = self._sync_period_from_frequency() if to_period else self._sync_frequency_from_period()
        if converted:
            dest.is_draft = source.is_draft
            source.is_draft = False
        else:
            with QSignalBlocker(self.time_mode):
                self.time_mode.setCurrentText("Frequency" if to_period else "Period")
            self.banner.show_message("Enter a positive time value before changing its representation.", severity="warning")
        self._update_dynamic_controls()

    def _waveform_changed(self, new_waveform: str) -> None:
        previous_waveform = self._visible_form_waveform
        channel = self._visible_form_channel
        if previous_waveform != new_waveform and not self._switching_mode:
            self._stop_live_arrow_repeats()
            self._switching_mode = True
            try:
                was_dc = previous_waveform.upper() == "DC"
                now_dc = new_waveform.upper() == "DC"
                if was_dc and not now_dc:
                    self._capture_dc_state(channel)
                    self._restore_ac_state(channel)
                elif not was_dc and now_dc:
                    self._capture_ac_state(channel, waveform=previous_waveform)
                    self._restore_dc_state(channel)
                else:
                    # AC -> AC (e.g. SIN <-> SQU <-> RAMP <-> PULS <-> NOIS <-> USER):
                    # keep all shared AC carrier settings; NOIS retains hidden frequency/phase.
                    self._capture_ac_state(channel, waveform=previous_waveform)
                    if (
                        previous_waveform.upper() == "NOIS"
                        and new_waveform.upper() != "NOIS"
                    ):
                        ac = self._channel_ac_states[channel]
                        with QSignalBlocker(self.time_mode):
                            self.time_mode.setCurrentText(ac.time_mode)
                        self._restore_editor_state(self.frequency, ac.frequency)
                        self._restore_editor_state(self.period, ac.period)
                        self.phase.setText(ac.phase_deg)
            finally:
                self._switching_mode = False
        self._visible_form_waveform = new_waveform
        self._update_dynamic_controls()
        self._update_combined_voltage_usage()
        self._refresh_live_value_controls()

    def _update_dynamic_controls(self, *_args: object) -> None:
        waveform = self.waveform.currentText()
        is_dc = waveform == "DC"
        has_time = waveform not in {"DC", "NOIS"}
        high_low_mode = self.level_mode.currentText() == self.LEVEL_MODE_HIGH_LOW

        visibility = {
            self.time_mode: has_time,
            self.frequency: has_time and self.time_mode.currentText() == "Frequency",
            self.period: has_time and self.time_mode.currentText() == "Period",
            self.level_mode: not is_dc,
            self.level_mode_hint: not is_dc,
            self.high_level: not is_dc and high_low_mode,
            self.low_level: not is_dc and high_low_mode,
            self.vpp: not is_dc and not high_low_mode,
            self.offset: is_dc or not high_low_mode,
            self.combined_voltage_usage: True,
            self.phase: waveform not in {"DC", "NOIS"},
        }
        for widget, visible in visibility.items():
            self.basic_form.setRowVisible(self._row_widget(widget), visible)

        shape_visibility = {
            self.duty: waveform == "SQU",
            self.ramp_symmetry: waveform == "RAMP",
            self.pulse_width: waveform == "PULS",
            self.pulse_leading: waveform == "PULS",
            self.pulse_trailing: waveform == "PULS",
        }
        for widget, visible in shape_visibility.items():
            self.shape_form.setRowVisible(widget, visible)
        self.control_tabs.setTabVisible(1, any(shape_visibility.values()))
        self.control_tabs.setTabVisible(3, True)
        for index in (0, 1, 2):
            self.advanced.setTabVisible(index, not is_dc)
        self.advanced.setTabVisible(3, True)
        if is_dc and self.advanced.currentIndex() in {0, 1, 2}:
            self.advanced.setCurrentIndex(3)
        if is_dc and self.control_tabs.currentIndex() == 1:
            self.control_tabs.setCurrentIndex(0)
        self._update_preview()

    def _effective_frequency(self) -> str:
        if self.waveform.currentText() in {"DC", "NOIS"}:
            return "1 Hz"  # Unused schema placeholder, never a carrier-frequency command.
        if self.time_mode.currentText() != "Period":
            self.frequency.value_si()
            return self.frequency.text().strip()
        return f"{self._frequency_from_period(self.period.value_si()):.15g} Hz"

    @staticmethod
    def _frequency_from_period(period_s: float) -> float:
        if period_s <= 0:
            raise SafetyViolation("Rigol period must be greater than zero.")
        frequency_hz = 1 / period_s
        if not math.isfinite(frequency_hz):
            raise SafetyViolation("Rigol period is too small to represent as a finite frequency.")
        return frequency_hz

    def _effective_levels(self) -> tuple[float, float]:
        if self.waveform.currentText() == "DC":
            value = self.offset.value_si()
            return value, value
        if self.level_mode.currentText() == self.LEVEL_MODE_AMPLITUDE_OFFSET:
            vpp = self.vpp.value_si()
            offset = self.offset.value_si()
            return offset + vpp / 2, offset - vpp / 2
        return self.high_level.value_si(), self.low_level.value_si()

    def active_advanced_modes_for(self, channel: int) -> tuple[str, ...]:
        """Return any enabled or confirmed advanced output modes for read-only estimators."""
        active: list[str] = []
        confirmed = self._confirmed_advanced_states.get(channel, {})
        visible_channel = int(self.channel.currentText())
        checkbox_map = {
            "modulation": self.mod_enabled,
            "sweep": self.sweep_enabled,
            "burst": self.burst_enabled,
        }
        for name, checkbox in checkbox_map.items():
            if confirmed.get(name) is True or (channel == visible_channel and checkbox.isChecked()):
                active.append(name)
        return tuple(active)

    def set_calculator_load_model(self, active_model: ActiveMtjLoadModel | None) -> None:
        """Apply the active read-only MTJ model synced from Load Calculator (zero hardware writes)."""
        visible_ch = int(self.channel.currentText())
        if active_model is None:
            self._calculator_load_models.pop(visible_ch, None)
            self._syncing_from_calculator = True
            try:
                self.sample_load_estimate.set_linked_model(None)
                self._update_sample_load_estimate()
            finally:
                self._syncing_from_calculator = False
            return

        target_ch = active_model.channel
        self._calculator_load_models[target_ch] = active_model
        if target_ch == visible_ch:
            self._syncing_from_calculator = True
            try:
                self.sample_load_estimate.set_linked_model(active_model)
                self._update_sample_load_estimate()
            finally:
                self._syncing_from_calculator = False
        elif isinstance(active_model.model, ConstantResistanceModel):
            cm = active_model.model
            ch_defaults = self._channel_advanced_defaults.get(target_ch)
            if ch_defaults is not None:
                ch_defaults["estimate_resistance"] = format_quantity_auto(
                    cm.resistance_ohm, DIMENSION_RESISTANCE, precision=4
                )
                if cm.has_band and cm.minimum_ohm is not None and cm.maximum_ohm is not None:
                    ch_defaults["estimate_resistance_min"] = format_quantity_auto(
                        cm.minimum_ohm, DIMENSION_RESISTANCE, precision=4
                    )
                    ch_defaults["estimate_resistance_max"] = format_quantity_auto(
                        cm.maximum_ohm, DIMENSION_RESISTANCE, precision=4
                    )
                else:
                    ch_defaults["estimate_resistance_min"] = ""
                    ch_defaults["estimate_resistance_max"] = ""

    def _unlink_calculator_curve(self) -> None:
        """Detach active channel from a linked Load Calculator curve so manual R can be typed."""
        channel = int(self.channel.currentText())
        linked = self._calculator_load_models.get(channel)
        if linked is not None and linked.is_measured_curve:
            # Preserve MTJ bounds if user wants manual R with same bounds, or clear curve model.
            self._calculator_load_models.pop(channel, None)
        self._syncing_from_calculator = True
        try:
            self.sample_load_estimate.set_linked_model(None)
            self._update_sample_load_estimate()
        finally:
            self._syncing_from_calculator = False

    def _quick_resistance_changed(self, text: str) -> None:
        # Read-only advisory sync: updating resistance never writes to hardware.
        if self.sample_load_estimate.resistance.text() != text:
            self.sample_load_estimate.resistance.setText(text)

    def _active_channel_voltage_limit_v(self) -> float | None:
        try:
            channel_key = self.channel.currentText()
            limit_text = self._station_settings.rigol.safety.channels[
                channel_key
            ].lab_limits.combined_voltage_limit
            return parse_quantity(limit_text, DIMENSION_VOLTAGE).si_value
        except (KeyError, ValueError, SafetyViolation):
            return None

    def _update_sample_load_estimate(self, *_args: object) -> None:
        # Advisory form preview only: never submits a command or widens a limit.
        channel = int(self.channel.currentText())
        linked = self._calculator_load_models.get(channel)
        is_linked_curve = linked is not None and linked.is_measured_curve
        mtj_min_bound = linked.mtj_min_v if linked is not None else None
        mtj_max_bound = linked.mtj_max_v if linked is not None else None
        model_label = linked.label if is_linked_curve and linked is not None else None

        meters = getattr(self, "voltage_meters", None)
        if meters is not None:
            meters.set_linked_curve_label(model_label)
            if not is_linked_curve:
                meters.set_quick_resistance_text(self.sample_load_estimate.resistance.text())

        output_load = self.load.text().strip()
        waveform = self.waveform.currentText()
        limit_v = self._active_channel_voltage_limit_v()

        if not self._syncing_from_calculator and not is_linked_curve:
            sig = (
                self.sample_load_estimate.resistance.text().strip(),
                self.sample_load_estimate.minimum.text().strip(),
                self.sample_load_estimate.maximum.text().strip(),
            )
            if sig != self._last_manual_r_signature.get(channel):
                self._last_manual_r_signature[channel] = sig
                self.manual_resistance_changed.emit(channel, sig[0], sig[1], sig[2])

        if self.output_mode.currentText() != "NORM" or self.active_advanced_modes_for(channel):
            reason = "Estimate unavailable with modulation, sweep, burst or gated output enabled."
            self.sample_load_estimate.clear(reason)
            if meters is not None:
                try:
                    high, low = self._effective_levels()
                except (ValueError, SafetyViolation):
                    meters.set_unavailable(
                        reason,
                        channel=channel,
                        output_load=output_load,
                        limit_v=limit_v,
                        mtj_min_bound_v=mtj_min_bound,
                        mtj_max_bound_v=mtj_max_bound,
                    )
                else:
                    meters.update_reading(
                        channel=channel,
                        waveform=waveform,
                        output_load=output_load,
                        rigol_low_v=low,
                        rigol_high_v=high,
                        mtj_low_v=None,
                        mtj_high_v=None,
                        limit_v=limit_v,
                        mtj_min_bound_v=mtj_min_bound,
                        mtj_max_bound_v=mtj_max_bound,
                        mtj_standby_reason=reason,
                    )
            return
        try:
            high, low = self._effective_levels()
            self.sample_load_estimate.update_estimate(
                high_v=high, low_v=low, output_load=output_load,
                waveform=waveform,
            )
        except (ValueError, SafetyViolation) as exc:
            reason = f"Estimate unavailable: {exc}"
            self.sample_load_estimate.clear(reason)
            if meters is not None:
                meters.set_unavailable(
                    reason,
                    channel=channel,
                    output_load=output_load,
                    limit_v=limit_v,
                    mtj_min_bound_v=mtj_min_bound,
                    mtj_max_bound_v=mtj_max_bound,
                )
            return

        if meters is None:
            return
        estimate = self.sample_load_estimate.estimate
        resistance_ohm = self.sample_load_estimate.measured_resistance_ohm
        if estimate is None:
            meters.update_reading(
                channel=channel,
                waveform=waveform,
                output_load=output_load,
                rigol_low_v=low,
                rigol_high_v=high,
                mtj_low_v=None,
                mtj_high_v=None,
                limit_v=limit_v,
                mtj_min_bound_v=mtj_min_bound,
                mtj_max_bound_v=mtj_max_bound,
                mtj_standby_reason=self.sample_load_estimate.status.text(),
            )
            return
        has_band = self.sample_load_estimate.has_resistance_range
        meters.update_reading(
            channel=channel,
            waveform=waveform,
            output_load=output_load,
            rigol_low_v=low,
            rigol_high_v=high,
            mtj_low_v=estimate.nominal.voltage_min_v,
            mtj_high_v=estimate.nominal.voltage_max_v,
            mtj_band_low_v=estimate.resistance_range.voltage_min_v if has_band else None,
            mtj_band_high_v=estimate.resistance_range.voltage_max_v if has_band else None,
            current_min_a=estimate.nominal.current_min_a,
            current_max_a=estimate.nominal.current_max_a,
            resistance_ohm=resistance_ohm,
            limit_v=limit_v,
            mtj_min_bound_v=mtj_min_bound,
            mtj_max_bound_v=mtj_max_bound,
            extrapolated=self.sample_load_estimate.last_extrapolated,
            model_label=model_label,
        )

    def _update_preview(self, *_args: object) -> None:
        self._update_sample_load_estimate()
        try:
            high, low = self._effective_levels()
        except Exception:
            high, low = 1e-3, -1e-3
        if high < low:
            high, low = low, high
        amplitude = (high - low) / 2
        center = (high + low) / 2
        waveform = self.waveform.currentText()
        self.preview_title.setText(
            "Waveform preview unavailable for device USER memory"
            if waveform == "USER"
            else "Waveform preview"
        )
        duty = self._bounded_number(self.duty.text(), 50.0, 0.01, 99.99) / 100
        symmetry = self._bounded_number(self.ramp_symmetry.text(), 50.0, 0.01, 99.99) / 100
        try:
            frequency = parse_quantity(self.frequency.text(), DIMENSION_FREQUENCY).si_value
            width = parse_quantity(self.pulse_width.text(), DIMENSION_TIME).si_value
            pulse_duty = min(max(frequency * width, 0.001), 0.999)
        except Exception:
            pulse_duty = 0.2
        x_values: list[float] = []
        y_values: list[float] = []
        for index in range(241):
            x = index / 240
            if waveform == "SIN":
                value = center + amplitude * math.sin(2 * math.pi * x)
            elif waveform == "SQU":
                value = high if x % 1 < duty else low
            elif waveform == "RAMP":
                if x <= symmetry:
                    value = low + (high - low) * x / symmetry
                else:
                    value = high - (high - low) * (x - symmetry) / (1 - symmetry)
            elif waveform == "PULS":
                value = high if x % 1 < pulse_duty else low
            elif waveform == "NOIS":
                noise = 0.58 * math.sin(2 * math.pi * 37 * x) + 0.28 * math.sin(2 * math.pi * 83 * x + 0.7)
                value = center + amplitude * max(-1.0, min(1.0, noise))
            elif waveform == "DC":
                value = high
            else:
                value = center
            x_values.append(x)
            y_values.append(value)
        self.preview_plot.set_trace("Waveform", x_values, y_values, color="#2196f3", primary=True)
        if waveform == "DC":
            title = f"CH{self.channel.currentText()} · DC · Offset {high:.6g} V"
        else:
            title = f"CH{self.channel.currentText()} · {waveform} · HighL {high:.6g} V · LowL {low:.6g} V"
        self.preview_plot.set_title(title)

    @staticmethod
    def _bounded_number(text: str, fallback: float, minimum: float, maximum: float) -> float:
        try:
            value = float(text.replace(",", "."))
        except ValueError:
            value = fallback
        return min(max(value, minimum), maximum)

    def _sync_vpp_offset_from_levels(self) -> bool:
        if self._level_syncing:
            return False
        try:
            high = self.high_level.value_si()
            low = self.low_level.value_si()
        except Exception:
            return False
        self._level_syncing = True
        try:
            self.vpp.set_value_si(high - low)
            self.offset.set_value_si((high + low) / 2)
        finally:
            self._level_syncing = False
        self._update_preview()
        return True

    def _sync_levels_from_vpp_offset(self) -> bool:
        if self._level_syncing:
            return False
        try:
            offset = self.offset.value_si()
            vpp = (
                0.0
                if self.waveform.currentText() == "DC"
                else self.vpp.value_si()
            )
        except Exception:
            return False
        self._level_syncing = True
        try:
            self.high_level.set_value_si(offset + vpp / 2)
            self.low_level.set_value_si(offset - vpp / 2)
        finally:
            self._level_syncing = False
        self._update_preview()
        return True

    def _sync_period_from_frequency(self) -> bool:
        return self._sync_reciprocal(self.frequency, self.period)

    def _sync_frequency_from_period(self) -> bool:
        return self._sync_reciprocal(self.period, self.frequency)

    def _sync_reciprocal(self, source: QuantityEditor, dest: QuantityEditor) -> bool:
        if self._time_syncing:
            return False
        try:
            value = source.value_si()
            if value <= 0 or not math.isfinite(1 / value):
                return False
        except ValueError:
            return False
        self._time_syncing = True
        try:
            dest.set_value_si(1 / value)
        finally:
            self._time_syncing = False
        return True

    def _modulation_tab(self) -> QWidget:
        tab = QWidget()
        form = QFormLayout(tab)
        self.mod_enabled = CheckBox("Modulation enabled", self)
        self.mod_type = ComboBox()
        self.mod_type.addItems(["AM", "FM", "PM", "ASK", "FSK", "PSK", "PWM"])
        self.mod_source = ComboBox()
        self.mod_source.addItems(["INT", "EXT"])
        self.mod_rate = _line("1 kHz")
        self.mod_parameter = _line("50")
        self.mod_shape = ComboBox()
        self.mod_shape.addItems(
            ["SIN", "SQU", "TRI", "RAMP", "NRAMP", "NOIS", "USER"]
        )
        self.mod_polarity = ComboBox()
        self.mod_polarity.addItems(["POS", "NEG"])
        apply = PrimaryPushButton("Apply modulation while OUTPUT is OFF")
        self.mod_apply_button = apply
        for label, widget in (
            ("State", self.mod_enabled),
            ("Typ", self.mod_type),
            ("Source", self.mod_source),
                ("Rate / freq.", self._bounded(self.mod_rate, "modulation_rate")),
            ("Type parameter", self.mod_parameter),
            ("Internal shape", self.mod_shape),
            ("Polarity", self.mod_polarity),
            ("", apply),
        ):
            form.addRow(label, widget)
        self.modulation_form = form
        self.mod_type.currentTextChanged.connect(self._update_modulation_parameter_ui)
        self.mod_source.currentTextChanged.connect(
            lambda _value: self._update_modulation_parameter_ui(
                self.mod_type.currentText(), preserve_current=True
            )
        )
        self._update_modulation_parameter_ui(
            self.mod_type.currentText(), preserve_current=True
        )
        apply.clicked.connect(self.configure_modulation)
        self._set_help(apply, "Apply modulation", "Validates and applies modulation settings while the physical output remains OFF.")
        return self._scroll_widget(tab)

    def _update_modulation_parameter_ui(
        self, kind: str, *, preserve_current: bool = False
    ) -> None:
        labels = {
            "AM": "Depth [%]",
            "FM": "Frequency deviation",
            "PM": "Phase deviation [deg]",
            "ASK": "Alternate amplitude (Vpp)",
            "FSK": "Alternate frequency",
            "PSK": "Alternate phase [deg]",
            "PWM": "Duty deviation [%]",
        }
        defaults = {
            "AM": "50",
            "FM": "100 Hz",
            "PM": "90",
            "ASK": "1 V",
            "FSK": "2 kHz",
            "PSK": "180",
            "PWM": "10",
        }
        channel = getattr(self, "_visible_form_channel", 1)
        previous_kind = getattr(self, "_visible_mod_type", kind)
        if not preserve_current and previous_kind != kind:
            self._channel_mod_parameters[(channel, previous_kind)] = (
                self.mod_parameter.text().strip()
            )
        self._visible_mod_type = kind
        label = self.modulation_form.labelForField(self.mod_parameter)
        if label is not None:
            label.setText(labels.get(kind, "Parameter"))
        if not preserve_current and not self.mod_parameter.hasFocus():
            remembered = self._channel_mod_parameters.get((channel, kind))
            self.mod_parameter.setText(
                remembered if remembered is not None else defaults.get(kind, "0")
            )
        internal = self.mod_source.currentText() == "INT"
        self.mod_rate.setEnabled(internal)
        self.mod_shape.setEnabled(internal and kind in {"AM", "FM", "PM", "PWM"})
        self.mod_polarity.setEnabled(kind in {"ASK", "FSK", "PSK"})

    def _sweep_tab(self) -> QWidget:
        tab = QWidget()
        form = QFormLayout(tab)
        self.sweep_enabled = CheckBox("Sweep enabled", self)
        self.sweep_start = _line("100 Hz")
        self.sweep_stop = _line("1 kHz")
        self.sweep_duration = _line("1 s")
        self.sweep_start_hold = _line("0 s")
        self.sweep_stop_hold = _line("0 s")
        self.sweep_return_time = _line("0 s")
        self.sweep_spacing = ComboBox()
        self.sweep_spacing.addItems(["LIN", "LOG", "STEP"])
        self.sweep_steps = SpinBox(self)
        self.sweep_steps.setRange(2, 1024)
        self.sweep_steps.setValue(10)
        self.sweep_trigger = ComboBox()
        self.sweep_trigger.addItems(["INT", "EXT", "MAN"])
        self.sweep_trigger_slope = ComboBox()
        self.sweep_trigger_slope.addItems(["POS", "NEG"])
        self.sweep_trigger_out = ComboBox()
        self.sweep_trigger_out.addItems(["OFF", "POS", "NEG"])
        apply = PrimaryPushButton("Apply sweep while OUTPUT is OFF")
        self.sweep_apply_button = apply
        trigger = PushButton("Trigger sweep")
        self.sweep_trigger_button = trigger
        for label, widget in (
            ("State", self.sweep_enabled),
            ("Start", self._bounded(self.sweep_start, "frequency")),
            ("Stop", self._bounded(self.sweep_stop, "frequency")),
            ("Time", self._bounded(self.sweep_duration, "sweep_duration")),
            ("Hold start", self.sweep_start_hold),
            ("Hold stop", self.sweep_stop_hold),
            ("Return time", self.sweep_return_time),
            ("Spacing", self.sweep_spacing),
            ("Steps", self._bounded(self.sweep_steps, "sweep_steps")),
            ("Trigger source", self.sweep_trigger),
            ("Trigger slope", self.sweep_trigger_slope),
            ("Trigger output", self.sweep_trigger_out),
            ("", apply),
            ("", trigger),
        ):
            form.addRow(label, widget)
        apply.clicked.connect(self.configure_sweep)
        trigger.clicked.connect(
            lambda: self._dispatch_ui_operation(
                "trigger_sweep",
                int(self.channel.currentText()),
                purpose="manual_sweep_trigger",
            )
        )
        self.sweep_trigger.currentTextChanged.connect(
            self._refresh_manual_trigger_controls
        )
        self._set_help(apply, "Apply sweep", "Validates and programs the sweep while the physical output remains OFF.")
        self._set_help(trigger, "Manual sweep trigger", "Starts one sweep when Trigger source is MAN. It does not bypass output safety interlocks.")
        return self._scroll_widget(tab)

    def _burst_tab(self) -> QWidget:
        tab = QWidget()
        form = QFormLayout(tab)
        self.burst_enabled = CheckBox("Burst enabled", self)
        self.burst_mode = ComboBox()
        self.burst_mode.addItems(["TRIG", "INF", "GAT"])
        self.burst_cycles = SpinBox(self)
        self.burst_cycles.setRange(1, 1_000_000)
        self.burst_cycles.setValue(1)
        self.burst_phase = _line("0")
        self.burst_period = _line("1 ms")
        self.burst_delay = _line("0 s")
        self.burst_trigger = ComboBox()
        self.burst_trigger.addItems(["INT", "EXT", "MAN"])
        self.burst_trigger_slope = ComboBox()
        self.burst_trigger_slope.addItems(["POS", "NEG"])
        self.burst_trigger_out = ComboBox()
        self.burst_trigger_out.addItems(["OFF", "POS", "NEG"])
        self.burst_gate_polarity = ComboBox()
        self.burst_gate_polarity.addItems(["NORM", "INV"])
        self.burst_idle = ComboBox()
        self.burst_idle.addItems(["FPT", "TOP", "CENTER", "BOTTOM"])
        apply = PrimaryPushButton("Apply burst while OUTPUT is OFF")
        self.burst_apply_button = apply
        trigger = PushButton("Trigger burst")
        self.burst_trigger_button = trigger
        for label, widget in (
            ("State", self.burst_enabled),
            ("Mode", self.burst_mode),
            ("Cycles", self._bounded(self.burst_cycles, "burst_cycles")),
            ("Phase [deg]", self.burst_phase),
            ("Period", self._bounded(self.burst_period, "burst_period")),
            ("Delay", self.burst_delay),
            ("Trigger source", self.burst_trigger),
            ("Trigger slope", self.burst_trigger_slope),
            ("Trigger output", self.burst_trigger_out),
            ("Gate polarity", self.burst_gate_polarity),
            ("Idle", self.burst_idle),
            ("", apply),
            ("", trigger),
        ):
            form.addRow(label, widget)
        apply.clicked.connect(self.configure_burst)
        trigger.clicked.connect(
            lambda: self._dispatch_ui_operation(
                "trigger_burst",
                int(self.channel.currentText()),
                purpose="manual_burst_trigger",
            )
        )
        self.burst_trigger.currentTextChanged.connect(
            self._refresh_manual_trigger_controls
        )
        self.burst_mode.currentTextChanged.connect(
            self._refresh_manual_trigger_controls
        )
        self.burst_mode.currentTextChanged.connect(
            lambda mode: self.burst_cycles.setEnabled(mode == "TRIG")
        )
        self._set_help(apply, "Apply burst", "Validates and programs burst settings while the physical output remains OFF.")
        self._set_help(trigger, "Manual burst trigger", "Emits one configured burst when Trigger source is MAN.")
        return self._scroll_widget(tab)

    def _counter_tab(self) -> QWidget:
        tab = QWidget()
        form = QFormLayout(tab)
        self.counter_state = ComboBox()
        self.counter_state.addItems(["ON", "RUN", "STOP", "SINGLE", "OFF"])
        self.counter_coupling = ComboBox()
        self.counter_coupling.addItems(["AC", "DC"])
        self.counter_gate = ComboBox()
        self.counter_gate.addItems(["AUTO", "USER1", "USER2", "USER3", "USER4", "USER5", "USER6"])
        self.counter_hf_rejection = CheckBox("High-frequency rejection", self)
        self.counter_level = _line("0 V")
        self.counter_sensitivity = _line("25")
        self.counter_readout = BodyLabel("No counter measurement yet")
        self.counter_readout.setWordWrap(True)
        apply = PrimaryPushButton("Apply counter settings")
        read = PushButton("Read counter")
        for label, widget in (
            ("State", self.counter_state),
            ("Input coupling", self.counter_coupling),
            ("Gate time", self.counter_gate),
            ("", self.counter_hf_rejection),
            ("Trigger level", self.counter_level),
            ("Sensitivity [%]", self.counter_sensitivity),
            ("", apply),
            ("", read),
            ("Measurement", self.counter_readout),
        ):
            form.addRow(label, widget)
        apply.clicked.connect(self.configure_counter)
        read.clicked.connect(lambda: self._controller.call("read_counter"))
        self._set_help(apply, "Apply counter", "Configures only the rear-panel frequency counter; analog outputs are not changed.")
        self._set_help(read, "Read counter", "Reads frequency, period, duty cycle and positive/negative pulse width.")
        return self._scroll_widget(tab)

    def configure_counter(self) -> None:
        try:
            config = RigolCounterConfig(
                state=self.counter_state.currentText(),  # type: ignore[arg-type]
                coupling=self.counter_coupling.currentText(),  # type: ignore[arg-type]
                gate_time=self.counter_gate.currentText(),  # type: ignore[arg-type]
                high_frequency_rejection=self.counter_hf_rejection.isChecked(),
                trigger_level_v=parse_quantity(self.counter_level.text(), DIMENSION_VOLTAGE).si_value,
                sensitivity_percent=float(self.counter_sensitivity.text().replace(",", ".")),
            )
        except Exception as exc:
            QMessageBox.warning(self, "Rigol counter", str(exc))
            return
        self._controller.call("configure_counter", config)

    @staticmethod
    def _scroll_widget(content: QWidget) -> ScrollArea:
        scroll = ScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(content)
        return scroll

    def _visible_channel_config(self) -> RigolChannelConfig:
        return self._channel_config_from_snapshot(self.configuration_snapshot())

    def _channel_config_from_snapshot(
        self, snapshot: RigolConfigurationSnapshot, *, update_baseline: RigolChannelConfig | None = None,
    ) -> RigolChannelConfig:
        waveform = snapshot.waveform
        high_level = parse_quantity(snapshot.high_level, DIMENSION_VOLTAGE).si_value
        low_level = parse_quantity(snapshot.low_level, DIMENSION_VOLTAGE).si_value
        frequency_hz = (
            1.0
            if waveform in {"DC", "NOIS"}
            else parse_quantity(snapshot.frequency, DIMENSION_FREQUENCY).si_value
        )
        config = RigolChannelConfig(
            channel=snapshot.channel,
            waveform=waveform,
            frequency_hz=frequency_hz,
            high_level_v=high_level,
            low_level_v=low_level,
            output_load=snapshot.output_load,
            phase_deg=float(snapshot.phase_deg.replace(",", ".")),
            square_duty_percent=(
                float(snapshot.square_duty_percent.replace(",", "."))
                if waveform == "SQU"
                else None
            ),
            ramp_symmetry_percent=(
                float(snapshot.ramp_symmetry_percent.replace(",", "."))
                if waveform == "RAMP"
                else None
            ),
            pulse_width_s=(
                parse_quantity(snapshot.pulse_width, DIMENSION_TIME).si_value
                if waveform == "PULS"
                else None
            ),
            pulse_leading_s=(
                parse_quantity(snapshot.pulse_leading, DIMENSION_TIME).si_value
                if waveform == "PULS"
                else None
            ),
            pulse_trailing_s=(
                parse_quantity(snapshot.pulse_trailing, DIMENSION_TIME).si_value
                if waveform == "PULS"
                else None
            ),
        )
        validate_rigol_waveform(
            channel=self._station_settings.rigol.safety.channels[str(config.channel)],
            safety=self._station_settings.rigol.safety,
            waveform=config.waveform,
            frequency=config.frequency_hz,
            high_level=config.high_level_v,
            low_level=config.low_level_v,
            output_load=config.output_load,
        )
        if update_baseline is None:
            high, low = quantize_rigol_level_pair(high_level, low_level, waveform=waveform)
        else:
            high, low = quantize_rigol_level_update(update_baseline.high_level_v, update_baseline.low_level_v,
                                                   high_level, low_level, waveform=waveform)
        validate_rigol_waveform(
            channel=self._station_settings.rigol.safety.channels[str(config.channel)],
            safety=self._station_settings.rigol.safety, waveform=waveform,
            frequency=quantize_rigol_frequency(config.frequency_hz), high_level=high, low_level=low,
            output_load=config.output_load,
        )
        return config

    def configure(self, _checked: bool = False, *, allow_live: bool = True) -> None:
        del _checked
        channel = int(self.channel.currentText())
        if self._active_output_selected():
            if allow_live:
                self._apply_live_form_change(channel)
            else:
                self.banner.show_message("Turn OUTPUT OFF before applying waveform shape settings.",
                                         severity="warning")
            return
        if self._pending_output_channel is not None or (
            self._device_state_value == "output_on" and not self._output_state_known[channel]
        ):
            self.banner.show_message(f"Wait for a confirmed CH{channel} output state before applying the waveform.",
                                     severity="warning")
            return
        try:
            config = self._visible_channel_config()
        except Exception as exc:
            self.banner.show_message(f"Invalid waveform settings: {exc}")
            return
        if not self._is_device_connected():
            self.banner.show_message(
                "Rigol is disconnected. Waveform parameters validated locally.",
                severity="info",
                timeout_ms=5_000,
            )
            return
        self._dispatch_ui_operation(
            "configure", config, purpose="manual_configure"
        )

    def _apply_live_form_change(self, channel: int) -> None:
        blocker = self._live_value_blocker(channel)
        if blocker or not self.live_control_enabled:
            self.banner.show_message(
                blocker or "Enable Live control to apply one value while OUTPUT is ON.",
                severity="warning")
            return
        baseline = self._confirmed_carrier_configs[channel]
        try:
            draft = self._channel_config_from_snapshot(self.configuration_snapshot(), update_baseline=baseline)
        except (ValueError, SafetyViolation) as exc:
            self.banner.show_message(f"Invalid waveform settings: {exc}", severity="error")
            return
        if self._only_quick_field_changed(baseline, draft, None):
            self.status.emit(f"Rigol CH{channel}: current waveform values are already applied.")
            return
        editors = [editor for editor, field in self._live_editors.items()
                   if self.basic_form.isRowVisible(self._row_widget(editor))
                   and self._only_quick_field_changed(baseline, draft, field)]
        if len(editors) != 1:
            self.banner.show_message(
                "Apply one live value at a time. For waveform, load or shape changes, turn OUTPUT OFF first.",
                severity="warning")
            return
        self._commit_live_value(editors[0])

    def configure_output(self) -> None:
        try:
            config = self._visible_output_config()
        except Exception as exc:
            QMessageBox.warning(self, "Output Rigol", str(exc))
            return
        if not self._is_device_connected():
            self.banner.show_message(
                "Rigol is disconnected. Output settings validated locally.",
                severity="info",
                timeout_ms=5_000,
            )
            return
        self._dispatch_ui_operation(
            "configure_output", config, purpose="configure_output_path"
        )

    def _visible_output_config(self) -> RigolOutputConfig:
        return RigolOutputConfig(
            channel=int(self.channel.currentText()),
            output_load=self.load.text().strip(),
            polarity=self.output_polarity.currentText(),  # type: ignore[arg-type]
            mode=self.output_mode.currentText(),  # type: ignore[arg-type]
            gate_polarity=self.gate_polarity.currentText(),  # type: ignore[arg-type]
            sync_enabled=self.sync_enabled.isChecked(),
            sync_polarity=self.sync_polarity.currentText(),  # type: ignore[arg-type]
            sync_delay_s=parse_quantity(
                self.sync_delay.text(), DIMENSION_TIME
            ).si_value,
        )

    def configure_modulation(self) -> None:
        if not self.mod_enabled.isChecked():
            config = RigolModulationConfig(
                channel=int(self.channel.currentText()),
                enabled=False,
                modulation_type=self.mod_type.currentText(),  # type: ignore[arg-type]
            )
            self._queue_advanced_configuration(
                "configure_modulation", "modulation", config
            )
            return
        try:
            kind = self.mod_type.currentText()
            if kind in {"FM", "FSK"}:
                parameter = parse_quantity(
                    self.mod_parameter.text(), DIMENSION_FREQUENCY
                ).si_value
            elif kind == "ASK":
                parameter = parse_quantity(
                    self.mod_parameter.text(), DIMENSION_VOLTAGE
                ).si_value
            else:
                parameter = float(self.mod_parameter.text().replace(",", "."))
            config = RigolModulationConfig(
                channel=int(self.channel.currentText()),
                enabled=self.mod_enabled.isChecked(),
                modulation_type=kind,  # type: ignore[arg-type]
                source=self.mod_source.currentText(),  # type: ignore[arg-type]
                rate_hz=(
                    parse_quantity(self.mod_rate.text(), DIMENSION_FREQUENCY).si_value
                    if self.mod_source.currentText() == "INT"
                    else 1.0
                ),
                parameter=parameter,
                internal_shape=self.mod_shape.currentText(),  # type: ignore[arg-type]
                polarity=self.mod_polarity.currentText(),  # type: ignore[arg-type]
            )
        except Exception as exc:
            self._refresh_confirmed_advanced_controls()
            QMessageBox.warning(self, "Rigol modulation", str(exc))
            return
        self._queue_advanced_configuration(
            "configure_modulation", "modulation", config
        )

    def configure_sweep(self) -> None:
        if not self.sweep_enabled.isChecked():
            config = RigolFrequencySweepConfig(
                channel=int(self.channel.currentText()),
                enabled=False,
                start_hz=1.0,
                stop_hz=2.0,
                duration_s=1.0,
                steps=2,
            )
            self._queue_advanced_configuration(
                "configure_sweep", "sweep", config
            )
            return
        try:
            config = RigolFrequencySweepConfig(
                channel=int(self.channel.currentText()),
                enabled=self.sweep_enabled.isChecked(),
                start_hz=parse_quantity(self.sweep_start.text(), DIMENSION_FREQUENCY).si_value,
                stop_hz=parse_quantity(self.sweep_stop.text(), DIMENSION_FREQUENCY).si_value,
                duration_s=parse_quantity(self.sweep_duration.text(), "time").si_value,
                spacing=self.sweep_spacing.currentText(),  # type: ignore[arg-type]
                steps=self.sweep_steps.value(),
                start_hold_s=parse_quantity(self.sweep_start_hold.text(), DIMENSION_TIME).si_value,
                stop_hold_s=parse_quantity(self.sweep_stop_hold.text(), DIMENSION_TIME).si_value,
                return_time_s=parse_quantity(self.sweep_return_time.text(), DIMENSION_TIME).si_value,
                trigger_source=self.sweep_trigger.currentText(),  # type: ignore[arg-type]
                trigger_slope=self.sweep_trigger_slope.currentText(),  # type: ignore[arg-type]
                trigger_output=self.sweep_trigger_out.currentText(),
            )
            validate_rigol_frequency_sweep(
                channel=self._station_settings.rigol.safety.channels[self.channel.currentText()],
                start_hz=config.start_hz,
                stop_hz=config.stop_hz,
                duration_s=config.duration_s,
                steps=config.steps,
                start_hold_s=config.start_hold_s,
                stop_hold_s=config.stop_hold_s,
                return_time_s=config.return_time_s,
            )
        except Exception as exc:
            self._refresh_confirmed_advanced_controls()
            QMessageBox.warning(self, "Sweep Rigol", str(exc))
            return
        self._queue_advanced_configuration("configure_sweep", "sweep", config)

    def configure_burst(self) -> None:
        if not self.burst_enabled.isChecked():
            config = RigolBurstConfig(
                channel=int(self.channel.currentText()),
                enabled=False,
            )
            self._queue_advanced_configuration(
                "configure_burst", "burst", config
            )
            return
        try:
            config = RigolBurstConfig(
                channel=int(self.channel.currentText()),
                enabled=self.burst_enabled.isChecked(),
                mode=self.burst_mode.currentText(),  # type: ignore[arg-type]
                cycles=self.burst_cycles.value(),
                phase_deg=float(self.burst_phase.text().replace(",", ".")),
                period_s=parse_quantity(self.burst_period.text(), "time").si_value,
                delay_s=parse_quantity(self.burst_delay.text(), "time").si_value,
                trigger_source=self.burst_trigger.currentText(),  # type: ignore[arg-type]
                trigger_slope=self.burst_trigger_slope.currentText(),  # type: ignore[arg-type]
                trigger_output=self.burst_trigger_out.currentText(),
                gate_polarity=self.burst_gate_polarity.currentText(),  # type: ignore[arg-type]
                idle=self.burst_idle.currentText(),  # type: ignore[arg-type]
            )
        except Exception as exc:
            self._refresh_confirmed_advanced_controls()
            QMessageBox.warning(self, "Burst Rigol", str(exc))
            return
        self._queue_advanced_configuration("configure_burst", "burst", config)

    def request_output(self, enabled: bool) -> None:
        channel = int(self.channel.currentText())
        if (
            self._output_state_known[channel]
            and self._output_states[channel] == enabled
            and not (
                not enabled
                and self._pending_output_request_id is not None
                and self._pending_output_enable
            )
        ):
            return
        if not enabled:
            # OFF cancels any not-yet-energised ON chain.  The in-flight
            # configure may still complete, but its request id can no longer
            # authorize a later OUTPUT ON.
            self._clear_pending_output()
            request = self._new_ui_operation(
                "set_output",
                (channel, False),
                purpose="output_disable",
            )
            self._set_pending_output(request, enable=False, stage="set_output")
            self._issue_ui_operation(request)
            return
        if not self._is_device_connected():
            self.banner.show_message(
                "Rigol is disconnected. Connect instrument before enabling output.",
                severity="warning",
                timeout_ms=5_000,
            )
            return
        if self._pending_output_request_id is not None:
            return
        try:
            config = self._visible_channel_config()
            output_config = self._visible_output_config()
        except Exception as exc:
            QMessageBox.warning(
                self,
                f"Rigol CH{channel} OUTPUT ON blocked",
                str(exc).strip()
                or "The visible Rigol settings could not be validated.",
            )
            return
        confirmed = self._confirmed_carrier_configs[channel]
        carrier_confirmed = confirmed is not None and self._only_quick_field_changed(confirmed, config, None)
        request = self._new_ui_operation(
            "configure_output" if carrier_confirmed else "configure",
            output_config if carrier_confirmed else config,
            purpose=(
                "output_enable_output_path"
                if carrier_confirmed
                else "output_enable_validation"
            ),
        )
        stage = "configure_output" if carrier_confirmed else "configure"
        self._set_pending_output(request, enable=True, stage=stage)
        self._pending_output_config = output_config
        self.status.emit(
            f"Rigol CH{channel}: "
            + (
                "applying and validating output path before OUTPUT ON"
                if carrier_confirmed
                else "applying and validating visible settings before OUTPUT ON"
            )
        )
        self._issue_ui_operation(request)

    def _result(self, operation: str, result: object) -> None:
        request = self._completion_request(operation)
        if request is not None:
            self._sync_screen_traffic(operation, succeeded=True)
        if operation == "configure" and hasattr(result, "peak_absolute_current_a"):
            estimate = result
            self.estimate.setText(
                "Estimated load current (not measured): "
                f"{estimate.peak_absolute_current_a * 1e3:.6g} mA; "
                f"estimated DUT power: {estimate.peak_estimated_dut_power_w * 1e3:.6g} mW; "
                f"Vth High/Low: {estimate.open_circuit_high_v:.6g} / {estimate.open_circuit_low_v:.6g} V"
            )
            channel = (
                request.channel
                if request is not None and request.channel in (1, 2)
                else int(self.channel.currentText())
            )
            if request is not None and isinstance(
                request.payload, RigolChannelConfig
            ):
                self._cache_applied_carrier(request.payload)
            self._set_rigol_channel_output(channel, False)
            for mode in ("modulation", "sweep", "burst"):
                self._confirmed_advanced_states[channel][mode] = False
                self._confirmed_advanced_recorded_at.pop((channel, mode), None)
            self._confirmed_modulation_configs[channel] = None
            self._confirmed_sweep_configs[channel] = None
            self._confirmed_burst_configs[channel] = None
            self._refresh_confirmed_advanced_controls()
            if self._pending_output_matches(request, stage="configure"):
                self.status.emit(
                    f"Rigol CH{channel}: carrier valid; validating output path"
                )
                output_request = self._new_ui_operation(
                    "configure_output",
                    self._pending_output_config,
                    purpose="output_enable_output_path",
                    request_id=request.request_id,
                )
                self._set_pending_output(
                    output_request, enable=True, stage="configure_output"
                )
                self._issue_ui_operation(output_request)
            else:
                self.status.emit("Rigol configured while OUTPUT is OFF")
        elif operation in {"configure_modulation", "configure_sweep", "configure_burst"}:
            self._complete_advanced_configuration(request, succeeded=True)
            if request is not None and request.channel in (1, 2):
                self._set_rigol_channel_output(request.channel, False)
            self.status.emit(f"Rigol: {operation} configured while OUTPUT is OFF")
        elif operation == "configure_output":
            channel = (
                request.channel
                if request is not None and request.channel in (1, 2)
                else int(self.channel.currentText())
            )
            output_cfg = (
                request.payload
                if request is not None and isinstance(request.payload, RigolOutputConfig)
                else (result if isinstance(result, RigolOutputConfig) else None)
            )
            if output_cfg is not None:
                self._confirmed_output_configs[output_cfg.channel] = output_cfg
                self._confirmed_output_recorded_at[output_cfg.channel] = datetime.now(
                    UTC
                )
            self._set_rigol_channel_output(channel, False)
            if self._pending_output_matches(request, stage="configure_output"):
                self.status.emit(
                    f"Rigol CH{channel}: output path valid; enabling OUTPUT"
                )
                output_request = self._new_ui_operation(
                    "set_output",
                    (channel, True),
                    purpose="output_enable",
                    request_id=request.request_id,
                )
                self._set_pending_output(
                    output_request, enable=True, stage="set_output"
                )
                self._issue_ui_operation(output_request)
            else:
                self.status.emit("Rigol: output path confirmed while OUTPUT is OFF")
        elif operation == "set_output":
            channel = (
                request.channel
                if request is not None and request.channel in (1, 2)
                else int(self.channel.currentText())
            )
            if self._pending_output_matches(request, stage="set_output"):
                self._clear_pending_output(request_id=request.request_id)
            elif request is None and self._pending_output_channel == channel:
                # Deterministic controller/test results can arrive without a
                # UI operation envelope; the channel-specific result still
                # conclusively closes its matching pending state.
                self._clear_pending_output()
            self._set_rigol_channel_output(channel, bool(result))
            self.status.emit(
                f"Rigol CH{channel} OUTPUT "
                f"{'ON' if bool(result) else 'OFF'}"
            )
        elif operation == "synchronize_phases":
            self.status.emit("Rigol: CH1/CH2 phases synchronized after capability confirmation")
        elif operation == "configure_counter":
            self.status.emit("Rigol frequency counter settings verified")
        elif operation == "read_counter" and isinstance(result, RigolCounterReading):
            self._last_counter_reading = result
            self._last_counter_recorded_at = datetime.now(UTC)
            self.counter_readout.setText(
                f"Frequency {format_quantity_auto(result.frequency_hz, DIMENSION_FREQUENCY)} · "
                f"Period {format_quantity_auto(result.period_s, DIMENSION_TIME)} · "
                f"Duty {result.duty_percent:.9g}% · +Width "
                f"{format_quantity_auto(result.positive_width_s, DIMENSION_TIME)} · -Width "
                f"{format_quantity_auto(result.negative_width_s, DIMENSION_TIME)}"
            )

    def _error(self, operation: str, error: str) -> None:
        request = self._completion_request(operation)
        if request is not None:
            self._sync_screen_traffic(operation)
        if operation in {
            "configure",
            "set_output",
            "configure_modulation",
            "configure_output",
            "configure_sweep",
            "configure_burst",
            "trigger_sweep",
            "trigger_burst",
            "synchronize_phases",
            "configure_counter",
            "read_counter",
        }:
            if operation in {
                "configure_modulation",
                "configure_sweep",
                "configure_burst",
            }:
                self._complete_advanced_configuration(request, succeeded=False)
            if operation in {"configure", "configure_output", "set_output"}:
                channel = (
                    request.channel
                    if request is not None and request.channel in (1, 2)
                    else int(self.channel.currentText())
                )
                if self._pending_output_matches(request):
                    self._clear_pending_output(request_id=request.request_id)
                if self._device_state_value == "output_off":
                    self._set_rigol_channel_output(channel, False)
                else:
                    self._set_rigol_channel_output_unknown(channel)
                self._refresh_rigol_output_controls()
            QMessageBox.warning(
                self,
                "Rigol",
                error.strip() or f"Rigol operation {operation} failed without details.",
            )
