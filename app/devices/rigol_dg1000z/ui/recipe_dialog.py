"""Rigol-specific recipe node editor."""

# ruff: noqa: F401
from __future__ import annotations

from collections.abc import Callable
import math
from typing import Any

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QFrame,
    QHBoxLayout, QLabel, QLayout, QLineEdit, QPushButton, QSplitter, QVBoxLayout, QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel, CardWidget, CheckBox, ComboBox, PrimaryPushButton, PushButton,
    ScrollArea, StrongBodyLabel, SubtitleLabel,
)
from app.ui.dialogs import StationMessageBox as QMessageBox

from app.devices.rigol_dg1000z.ui.page import RigolConfigurationSnapshot
from app.devices.rigol_dg1000z import RigolChannelConfig
from app.domain.errors import ConfigurationError
from app.domain.quantities import DIMENSION_FREQUENCY, DIMENSION_RESISTANCE, DIMENSION_TIME, DIMENSION_VOLTAGE, parse_quantity
from app.recipes import RecipeNode
from app.safety.rigol_current import quantize_rigol_level_pair, validate_rigol_waveform
from app.settings.models import StationSettings
from app.ui.common import line_edit as _line
from app.ui.recipes import SweepGeneratorDialog
from app.ui.recipes.fluent_dialog import FluentRecipeDialog
from app.ui.recipes.configuration_comparison import ConfigurationReview, ConfigurationComparisonRow
from app.ui.design_system.tokens import SPACING
from app.ui.widgets.notification_banner import show_toast


class RigolNodeEditorDialog(FluentRecipeDialog):
    """Offline carrier/output editor with one optional local sweep axis."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        settings: StationSettings | None = None,
        snapshot: RigolConfigurationSnapshot | None = None,
        snapshot_resolver: Callable[[int], RigolConfigurationSnapshot | None] | None = None,
        parameter_actions: list[dict[str, object]] | None = None,
        channel: int = 1,
        output_policy: str = "unchanged",
        carrier_only: bool = False,
        programmed_fields: set[str] | None = None,
        current_snapshot_resolver=None,
    ) -> None:
        super().__init__(parent)
        self.setProperty("stationSurface", "page")
        snapshot = snapshot or RigolConfigurationSnapshot(channel=channel)
        self._settings = settings
        self._carrier_only = carrier_only
        self._programmed_fields = None if programmed_fields is None else set(programmed_fields)
        self._review_baselines = {}
        for number in (1, 2):
            try:
                resolver = current_snapshot_resolver or snapshot_resolver
                current = resolver(number) if resolver else None
            except Exception:
                current = None
            self._review_baselines[number] = current
        self._working_segments: dict[str, list[dict[str, object]]] = {}
        self.plan_mode = True
        self.hardware_actions_enabled = False
        self.setWindowTitle("Rigol DG1032Z — initial waveform" if carrier_only
                            else "Rigol DG1032Z — sweep parameters")
        self.setMinimumSize(680 if carrier_only else 760, 620)
        self.resize(920 if carrier_only else 1120, 800)
        surface = self.use_modal_shell_content().surface
        layout = self.modal_content_layout(spacing=SPACING["md"])
        self.heading = SubtitleLabel("Initial waveform" if carrier_only else "Sweep parameters", surface)
        layout.addWidget(self.heading)
        self.review = ConfigurationReview(surface)
        description = BodyLabel(
            "Set the initial waveform and level for this channel. "
            "Polarity and SYNC have their own output settings step."
            if carrier_only else
            "Choose the parameters to set or sweep. Other values come from the "
            "earlier waveform configuration in this recipe."
            , surface
        )
        description.setWordWrap(True)
        description.setObjectName("recipeHint")
        layout.addWidget(description)
        content = QSplitter(Qt.Orientation.Horizontal)
        self.content_splitter = content
        content.setChildrenCollapsible(False)
        content.setParent(surface)
        carrier = CardWidget(surface)
        form = QFormLayout(carrier)
        form.setContentsMargins(SPACING["lg"], SPACING["lg"], SPACING["lg"], SPACING["lg"])
        form.setSpacing(SPACING["md"])
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.addRow(StrongBodyLabel("Waveform settings", carrier))
        self.channel = ComboBox(carrier)
        self.channel.addItem("Channel 1", userData=1)
        self.channel.addItem("Channel 2", userData=2)
        channel_index = self.channel.findData(snapshot.channel)
        self.channel.setCurrentIndex(channel_index if channel_index >= 0 else 0)
        form.addRow("Channel", self.channel)
        self.waveform = ComboBox(carrier)
        self.waveform.addItems(("SIN", "SQU", "RAMP", "PULS", "NOIS", "USER", "DC"))
        self.waveform.setCurrentText(snapshot.waveform)
        self.time_mode = ComboBox(carrier)
        self.time_mode.addItems(("Frequency", "Period"))
        self.time_mode.setCurrentText(snapshot.time_mode)
        self.frequency = _line(snapshot.frequency)
        try:
            frequency_hz = parse_quantity(snapshot.frequency, DIMENSION_FREQUENCY).si_value
            period_text = f"{1 / frequency_hz:.12g} s" if frequency_hz > 0 else "1 ms"
        except Exception:
            period_text = "1 ms"
        self.period = _line(period_text)
        self.level_mode = ComboBox(carrier)
        self.level_mode.addItems(("High Level / Low Level", "Amplitude / Offset"))
        self.level_mode.setCurrentText(snapshot.level_mode)
        self.high_level = _line(snapshot.high_level)
        self.low_level = _line(snapshot.low_level)
        try:
            high_v = parse_quantity(snapshot.high_level, DIMENSION_VOLTAGE).si_value
            low_v = parse_quantity(snapshot.low_level, DIMENSION_VOLTAGE).si_value
            amplitude_text = self._format_voltage(high_v - low_v)
            offset_text = self._format_voltage((high_v + low_v) / 2)
        except Exception:
            amplitude_text, offset_text = "2 mV", "0 V"
        self.vpp = _line(amplitude_text)
        self.offset = _line(offset_text)
        self._active_waveform = snapshot.waveform
        if snapshot.waveform.upper() == "DC":
            self._dc_offset_text = snapshot.high_level
            self._ac_levels: tuple[str, str, str, str] = ("2 mV", "0 V", "1 mV", "-1 mV")
        else:
            self._dc_offset_text = offset_text
            self._ac_levels = (
                amplitude_text,
                offset_text,
                snapshot.high_level,
                snapshot.low_level,
            )
        self.output_load = _line(snapshot.output_load)
        self.phase = _line(snapshot.phase_deg)
        self.duty = _line(snapshot.square_duty_percent)
        self.symmetry = _line(snapshot.ramp_symmetry_percent)
        self.pulse_width = _line(snapshot.pulse_width)
        self.pulse_leading = _line(snapshot.pulse_leading)
        self.pulse_trailing = _line(snapshot.pulse_trailing)
        self.output_polarity = ComboBox(carrier)
        self.output_polarity.addItems(("NORM", "INV"))
        self.output_polarity.setCurrentText(snapshot.output_polarity)
        self.output_mode = ComboBox(carrier)
        self.output_mode.addItems(("NORM", "GAT"))
        self.output_mode.setCurrentText(snapshot.output_mode)
        self.gate_polarity = ComboBox(carrier)
        self.gate_polarity.addItems(("NORM", "INV"))
        self.gate_polarity.setCurrentText(snapshot.gate_polarity)
        self.sync_enabled = CheckBox("SYNC enabled", carrier)
        self.sync_enabled.setChecked(snapshot.sync_enabled)
        self.sync_polarity = ComboBox(carrier)
        self.sync_polarity.addItems(("NORM", "INV"))
        self.sync_polarity.setCurrentText(snapshot.sync_polarity)
        self.sync_delay = _line(snapshot.sync_delay)
        for label, widget in (
            ("Waveform", self.waveform),
            ("Time representation", self.time_mode),
            ("Frequency", self.frequency),
            ("Period", self.period),
            ("Voltage entry mode", self.level_mode),
            ("HighL", self.high_level),
            ("LowL", self.low_level),
            ("Amplitude (Vpp)", self.vpp),
            ("Offset / DC level", self.offset),
            ("Output load", self.output_load),
            ("Phase [deg]", self.phase),
            ("Square duty [%]", self.duty),
            ("Ramp symmetry [%]", self.symmetry),
            ("Pulse width", self.pulse_width),
            ("Pulse leading edge", self.pulse_leading),
            ("Pulse trailing edge", self.pulse_trailing),
            ("Output polarity", self.output_polarity),
            ("Output mode", self.output_mode),
            ("Gate polarity", self.gate_polarity),
            ("", self.sync_enabled),
            ("SYNC polarity", self.sync_polarity),
            ("SYNC delay", self.sync_delay),
        ):
            form.addRow(label, widget)
        self.carrier_form = form
        carrier_scroll = ScrollArea(surface)
        carrier_scroll.setWidgetResizable(True)
        carrier_scroll.setFrameShape(QFrame.Shape.NoFrame)
        carrier_scroll.setWidget(carrier)
        content.addWidget(carrier_scroll)
        actions_frame = CardWidget(surface)
        actions_layout = QFormLayout(actions_frame)
        self.actions_form = actions_layout
        self.parameter_selectors: dict[str, ComboBox] = {}
        for parameter_id, label in (
            ("carrier.frequency", "Frequency"),
            ("carrier.high_level", "HighL"),
            ("carrier.low_level", "LowL"),
            ("carrier.amplitude", "Amplitude (Vpp)"),
            ("carrier.offset", "Offset"),
        ):
            selector = ComboBox(actions_frame)
            selector.addItem("Unchanged", userData="unchanged")
            selector.addItem("Set fixed", userData="set")
            selector.addItem("Sweep — ROI required", userData="sweep")
            selector.currentIndexChanged.connect(self._selection_changed)
            self.parameter_selectors[parameter_id] = selector
            actions_layout.addRow(label, selector)
        self.open_roi_button = PrimaryPushButton("Edit selected ROI…", self)
        self.open_roi_button.setParent(actions_frame)
        self.open_roi_button.setEnabled(False)
        self.open_roi_button.clicked.connect(self._open_roi)
        actions_layout.addRow(self.open_roi_button)
        self.output_policy = ComboBox(actions_frame)
        self.output_policy.addItem(
            "No OUTPUT ON after configuration" if carrier_only else "Leave OUTPUT unchanged",
            userData="unchanged",
        )
        self.output_policy.addItem(
            "OUTPUT ON for this block · OFF on exit", userData="on"
        )
        self.output_policy.addItem(
            "OUTPUT ON and keep confirmed ON", userData="on_keep"
        )
        self.output_policy.addItem(
            "Continue confirmed OUTPUT ON · live sweep", userData="continue"
        )
        self.output_policy.addItem("Force OUTPUT OFF", userData="off")
        output_index = self.output_policy.findData(output_policy)
        self.output_policy.setCurrentIndex(output_index if output_index >= 0 else 0)
        actions_layout.addRow("Output", self.output_policy)
        actions_scroll = ScrollArea(surface)
        actions_scroll.setWidgetResizable(True)
        actions_scroll.setFrameShape(QFrame.Shape.NoFrame)
        actions_scroll.setWidget(actions_frame)
        content.addWidget(actions_scroll)
        content.setStretchFactor(0, 3)
        content.setStretchFactor(1, 2)
        if carrier_only:
            # One scrolling document keeps the form and its optional comparison
            # reachable without squeezing either into a second disabled panel.
            carrier_scroll.takeWidget()
            content.hide()
            body = QWidget(surface)
            body_layout = QVBoxLayout(body)
            body_layout.setContentsMargins(0, 0, 0, 0)
            body_layout.setSpacing(SPACING["lg"])
            body_layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
            body_layout.addWidget(carrier)
            body_layout.addWidget(self.review)
            body_layout.addStretch(1)
            self.controls_scroll = ScrollArea(surface)
            self.controls_scroll.setObjectName("rigolWaveformScroll")
            self.controls_scroll.setFrameShape(QFrame.Shape.NoFrame)
            self.controls_scroll.setWidgetResizable(True)
            self.controls_scroll.setWidget(body)
            layout.addWidget(self.controls_scroll, 1)
        else:
            layout.insertWidget(1, self.review)
            layout.addWidget(content, 1)
        note = CaptionLabel(
            "Saved to the recipe only. This step leaves OUTPUT OFF; "
            "add OUTPUT ON after the waveform and output settings."
            if carrier_only else
            "Saved to the recipe only. Live updates require a waveform and confirmed "
            "OUTPUT ON from this recipe; parameters are verified by readback.", surface
        )
        note.setToolTip(
            "Basic waveform configuration requires VPP units and modulation, hardware sweep, "
            "burst, harmonics and summing OFF. Preflight and device readback verify the prerequisites."
        )
        note.setWordWrap(True)
        note.setObjectName("recipeHint")
        layout.addWidget(note)
        footer = QHBoxLayout()
        footer.addStretch(1)
        self.apply_button = PrimaryPushButton("Save waveform settings" if carrier_only else "Save sweep parameters", surface)
        self.cancel_button = PushButton("Cancel", surface)
        footer.addWidget(self.cancel_button)
        footer.addWidget(self.apply_button)
        self.apply_button.clicked.connect(self.accept)
        self.cancel_button.clicked.connect(self.reject)
        # Retargeting must preserve the authored values and ROI actions.
        # ConfigurationReview observes channel changes and compares them to
        # the destination baseline without importing its device-page draft.
        self.waveform.currentTextChanged.connect(self._waveform_changed)
        self.time_mode.currentTextChanged.connect(self._dynamic_controls_changed)
        self.level_mode.currentTextChanged.connect(self._level_representation_changed)
        self.frequency.editingFinished.connect(self._sync_period_from_frequency)
        self.period.editingFinished.connect(self._sync_frequency_from_period)
        self.high_level.editingFinished.connect(self._sync_vpp_offset_from_levels)
        self.low_level.editingFinished.connect(self._sync_vpp_offset_from_levels)
        self.vpp.editingFinished.connect(self._sync_levels_from_vpp_offset)
        self.offset.editingFinished.connect(self._sync_levels_from_vpp_offset)
        layout.addLayout(footer)
        self.load_plan_actions(parameter_actions or [])
        self._selection_changed()
        self._waveform_changed(self.waveform.currentText())
        # The compiler takes these settings from an explicit preceding baseline,
        # not from the informational snapshot stored in a parameter-update node.
        baseline_controls = (
            self.waveform, self.output_load, self.phase, self.duty, self.symmetry,
            self.pulse_width, self.pulse_leading, self.pulse_trailing,
        )
        output_controls = (
            self.output_polarity, self.output_mode, self.gate_polarity,
            self.sync_enabled, self.sync_polarity, self.sync_delay,
        )
        for widget in output_controls + (() if carrier_only else baseline_controls):
            widget.setEnabled(False)
            widget.setToolTip("Not programmed by this node. Configure explicitly in the recipe baseline.")
        if carrier_only:
            for widget in output_controls:
                form.setRowVisible(widget, False)
            for selector in self.parameter_selectors.values():
                selector.setEnabled(False)
            self.open_roi_button.setEnabled(False)
            self.output_policy.setEnabled(False)
        self._initial_configuration_values = self._configuration_values()
        self.review.bind(self, self._comparison_rows)

    def _configuration_values(self):
        def voltage(text):
            try:
                return parse_quantity(text, DIMENSION_VOLTAGE).si_value
            except (ValueError, ConfigurationError):
                return text

        high, low = voltage(self.high_level.text()), voltage(self.low_level.text())
        if self.waveform.currentText() == "DC":
            high = low = voltage(self.offset.text())
        elif self.level_mode.currentText() == "Amplitude / Offset":
            amplitude, offset = voltage(self.vpp.text()), voltage(self.offset.text())
            if isinstance(amplitude, (int, float)) and isinstance(offset, (int, float)):
                high, low = offset + amplitude / 2, offset - amplitude / 2
            else:
                high = low = (amplitude, offset)
        return {
            "channel": self.selected_channel(), "waveform": self.waveform.currentText(),
            "frequency": (self.time_mode.currentText(), self.frequency.text(), self.period.text()),
            "high_level": high, "low_level": low,
            "output_load": self.output_load.text(), "phase_deg": self.phase.text(),
            "square_duty_percent": self.duty.text(), "ramp_symmetry_percent": self.symmetry.text(),
            "pulse_width": self.pulse_width.text(), "pulse_leading": self.pulse_leading.text(),
            "pulse_trailing": self.pulse_trailing.text(),
        }

    def programmed_configuration_fields(self) -> set[str]:
        values = self._configuration_values()
        if self._programmed_fields is None:
            return set(values)
        return self._programmed_fields | {
            key for key, value in values.items()
            if value != self._initial_configuration_values[key]
        }

    def _comparison_rows(self):
        baseline = self._review_baselines.get(self.selected_channel())
        fields = {
            "waveform": self.waveform.currentText(), "frequency": self.frequency.text(),
            "high_level": self.high_level.text(), "low_level": self.low_level.text(),
            "output_load": self.output_load.text(), "phase_deg": self.phase.text(),
        }
        if self.time_mode.currentText() == "Period":
            try:
                fields["frequency"] = self._effective_frequency()
            except (ValueError, ConfigurationError):
                fields["frequency"] = "Invalid period"
        if self.waveform.currentText() == "DC":
            fields["high_level"] = fields["low_level"] = self.offset.text()
        elif self.level_mode.currentText() == "Amplitude / Offset":
            try:
                amplitude = parse_quantity(self.vpp.text(), DIMENSION_VOLTAGE).si_value
                offset = parse_quantity(self.offset.text(), DIMENSION_VOLTAGE).si_value
                fields["high_level"] = f"{offset + amplitude / 2:.12g} V"
                fields["low_level"] = f"{offset - amplitude / 2:.12g} V"
            except (ValueError, ConfigurationError):
                fields["high_level"] = fields["low_level"] = "Invalid levels"
        if self.waveform.currentText() in {"DC", "NOIS"}:
            fields.pop("frequency")
            fields.pop("phase_deg")
        if self.waveform.currentText() == "DC":
            fields.pop("low_level")  # DC has one physical offset, not two endpoints.
        if self.waveform.currentText() == "SQU":
            fields["square_duty_percent"] = self.duty.text()
        elif self.waveform.currentText() == "RAMP":
            fields["ramp_symmetry_percent"] = self.symmetry.text()
        elif self.waveform.currentText() == "PULS":
            fields.update(pulse_width=self.pulse_width.text(), pulse_leading=self.pulse_leading.text(),
                          pulse_trailing=self.pulse_trailing.text())
        if not self._carrier_only:
            fields.update(output_polarity=self.output_polarity.currentText(),
                          output_mode=self.output_mode.currentText(),
                          gate_polarity=self.gate_polarity.currentText(),
                          sync_enabled=self.sync_enabled.isChecked(),
                          sync_polarity=self.sync_polarity.currentText(), sync_delay=self.sync_delay.text())
        field_actions = {}
        for key, selector in self.parameter_selectors.items():
            if self.actions_form.isRowVisible(selector) and selector.currentData() != "unchanged":
                field = key.removeprefix("carrier.")
                for affected in (("high_level", "low_level") if field in ("amplitude", "offset") else (field,)):
                    action = "Sweep" if selector.currentData() == "sweep" else "Set"
                    if field_actions.get(affected) != "Sweep":
                        field_actions[affected] = action
        programmed = self.programmed_configuration_fields()
        rows = [ConfigurationComparisonRow(
            key, key.replace("_", " ").capitalize(), getattr(baseline, key, None), value,
            ("Set" if key in programmed else "Preserve") if self._carrier_only
            else field_actions.get(key, "Preserve"),
        ) for key, value in fields.items()]
        if not self._carrier_only and self.waveform.currentText() != "DC" and self.level_mode.currentText() == "Amplitude / Offset":
            selected = {
                name: self.parameter_selectors[f"carrier.{name}"].currentData()
                for name in ("amplitude", "offset")
            }
            active = [name for name, action in selected.items() if action != "unchanged"]
            if len(active) == 1:
                name = active[0]
                value = self.vpp.text() if name == "amplitude" else self.offset.text()
                current = None
                if baseline is not None:
                    try:
                        high = parse_quantity(baseline.high_level, DIMENSION_VOLTAGE).si_value
                        low = parse_quantity(baseline.low_level, DIMENSION_VOLTAGE).si_value
                        current = f"{high - low if name == 'amplitude' else (high + low) / 2:.12g} V"
                    except (ValueError, ConfigurationError):
                        pass
                requested = f"ROI {name}" if selected[name] == "sweep" else f"({value})"
                formulas = (
                    {"high_level": f"Previous recipe offset + {requested} / 2",
                     "low_level": f"Previous recipe offset - {requested} / 2"}
                    if name == "amplitude" else
                    {"high_level": f"{requested} + previous recipe amplitude / 2",
                     "low_level": f"{requested} - previous recipe amplitude / 2"}
                )
                rows = [ConfigurationComparisonRow(row.key, row.label, row.current, formulas[row.key], "Derived")
                        if row.key in formulas else row for row in rows]
                rows.append(ConfigurationComparisonRow(
                    name, "Amplitude (Vpp)" if name == "amplitude" else "Offset",
                    current, value, "Sweep" if selected[name] == "sweep" else "Set",
                ))
        policy = self.output_policy.currentData()
        if self._carrier_only:
            rows.append(ConfigurationComparisonRow("output_enabled", "OUTPUT during configuration", None, "OFF; no automatic ON", "Set"))
        elif policy == "continue":
            rows.append(ConfigurationComparisonRow("output_enabled", "OUTPUT before live updates (ON required)", None, True, "Require"))
        else:
            transitions = {
                "unchanged": "Preserved",
                "off": "OFF",
                "on": "ON for block → OFF on exit",
                "on_keep": "ON; remains ON",
            }
            rows.append(ConfigurationComparisonRow("output_enabled", "OUTPUT transitions", None, transitions[policy], "Preserve" if policy == "unchanged" else "Set"))
        if self._carrier_only:
            for key, label, planned in (
                ("modulation_enabled", "Modulation", False),
                ("frequency_sweep_enabled", "Hardware frequency sweep", False),
                ("burst_enabled", "Burst", False),
                ("harmonics_enabled", "Harmonics", False),
                ("waveform_sum_enabled", "Waveform summing", False),
                ("voltage_unit", "Amplitude unit", "VPP"),
            ):
                rows.append(ConfigurationComparisonRow(key, label, None, planned, "Require"))
        return rows

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if not hasattr(self, "content_splitter") or self._carrier_only:
            return
        orientation = Qt.Orientation.Vertical if self.width() < 980 else Qt.Orientation.Horizontal
        if self.content_splitter.orientation() != orientation:
            self.content_splitter.setOrientation(orientation)
            self.content_splitter.setSizes([360, 240])

    def _sync_dc_level(self) -> None:
        if self.waveform.currentText() == "DC":
            self.high_level.setText(self.offset.text())
            self.low_level.setText(self.offset.text())

    @staticmethod
    def _format_voltage(value_v: float, preferred_unit: str | None = None) -> str:
        # Presentation must not round raw requests or derived half-step endpoints.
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

    def _sync_vpp_offset_from_levels(self) -> bool:
        try:
            high = parse_quantity(self.high_level.text(), DIMENSION_VOLTAGE).si_value
            low = parse_quantity(self.low_level.text(), DIMENSION_VOLTAGE).si_value
        except Exception:
            return False
        preferred = (
            "mV"
            if (
                "mV" in self.high_level.text()
                or "mV" in self.low_level.text()
            )
            else (
                "V"
                if (
                    "V" in self.high_level.text()
                    or "V" in self.low_level.text()
                )
                else (
                    "mV"
                    if "mV" in self.offset.text()
                    else ("V" if "V" in self.offset.text() else None)
                )
            )
        )
        self.vpp.setText(self._format_voltage(high - low, preferred_unit=preferred))
        self.offset.setText(self._format_voltage((high + low) / 2, preferred_unit=preferred))
        return True

    def _sync_levels_from_vpp_offset(self, *, strict: bool = False) -> bool:
        try:
            offset = parse_quantity(self.offset.text(), DIMENSION_VOLTAGE).si_value
            amplitude = (
                0.0
                if self.waveform.currentText() == "DC"
                else parse_quantity(self.vpp.text(), DIMENSION_VOLTAGE).si_value
            )
            if amplitude < 0:
                raise ConfigurationError("Rigol amplitude must not be negative.")
        except (ConfigurationError, ValueError):
            if strict:
                raise
            return False
        preferred = (
            "mV"
            if (
                "mV" in self.offset.text()
                or "mV" in self.vpp.text()
            )
            else (
                "V"
                if (
                    "V" in self.offset.text()
                    or "V" in self.vpp.text()
                )
                else (
                    "mV"
                    if "mV" in self.high_level.text()
                    else ("V" if "V" in self.high_level.text() else None)
                )
            )
        )
        self.high_level.setText(self._format_voltage(offset + amplitude / 2, preferred_unit=preferred))
        self.low_level.setText(self._format_voltage(offset - amplitude / 2, preferred_unit=preferred))
        return True

    def _sync_period_from_frequency(self) -> None:
        try:
            frequency = parse_quantity(self.frequency.text(), DIMENSION_FREQUENCY).si_value
            if frequency > 0:
                self.period.setText(f"{1 / frequency:.15g} s")
        except Exception:
            return

    def _sync_frequency_from_period(self) -> None:
        try:
            period = parse_quantity(self.period.text(), DIMENSION_TIME).si_value
            if period > 0:
                self.frequency.setText(f"{1 / period:.15g} Hz")
        except Exception:
            return

    def _level_representation_changed(self, mode: str) -> None:
        if self.waveform.currentText() == "DC" or mode == "High Level / Low Level":
            converted = self._sync_levels_from_vpp_offset()
        else:
            converted = self._sync_vpp_offset_from_levels()
        if not converted:
            previous = "Amplitude / Offset" if mode == "High Level / Low Level" else "High Level / Low Level"
            with QSignalBlocker(self.level_mode):
                self.level_mode.setCurrentText(previous)
            show_toast(self, "Complete the voltage values before changing their representation.", severity="warning")
        self._dynamic_controls_changed()

    def _dynamic_controls_changed(self, *_args: object) -> None:
        self._waveform_changed(self.waveform.currentText())

    def _waveform_changed(self, waveform: str) -> None:
        previous = self._active_waveform
        was_dc = previous.upper() == "DC"
        is_dc = waveform.upper() == "DC"
        if previous != waveform:
            if not was_dc and is_dc:
                if self.level_mode.currentText() == "High Level / Low Level":
                    self._sync_vpp_offset_from_levels()
                else:
                    self._sync_levels_from_vpp_offset()
                self._ac_levels = (
                    self.vpp.text(),
                    self.offset.text(),
                    self.high_level.text(),
                    self.low_level.text(),
                )
                with QSignalBlocker(self.offset):
                    self.offset.setText(self._dc_offset_text)
            elif was_dc and not is_dc:
                self._dc_offset_text = self.offset.text()
                vpp_text, offset_text, high_text, low_text = self._ac_levels
                with (
                    QSignalBlocker(self.vpp),
                    QSignalBlocker(self.offset),
                    QSignalBlocker(self.high_level),
                    QSignalBlocker(self.low_level),
                ):
                    self.vpp.setText(vpp_text)
                    self.offset.setText(offset_text)
                    self.high_level.setText(high_text)
                    self.low_level.setText(low_text)
            self._active_waveform = waveform
        has_time = waveform not in {"DC", "NOIS"}
        high_low_mode = self.level_mode.currentText() == "High Level / Low Level"
        visibility = {
            self.time_mode: has_time,
            self.frequency: has_time and self.time_mode.currentText() == "Frequency",
            self.period: has_time and self.time_mode.currentText() == "Period",
            self.level_mode: not is_dc,
            self.high_level: not is_dc and high_low_mode,
            self.low_level: not is_dc and high_low_mode,
            self.vpp: not is_dc and not high_low_mode,
            self.offset: is_dc or not high_low_mode,
            self.phase: waveform not in {"DC", "NOIS"},
            self.duty: waveform == "SQU",
            self.symmetry: waveform == "RAMP",
            self.pulse_width: waveform == "PULS",
            self.pulse_leading: waveform == "PULS",
            self.pulse_trailing: waveform == "PULS",
        }
        for widget, visible in visibility.items():
            self.carrier_form.setRowVisible(widget, visible)
        high_label = self.carrier_form.labelForField(self.high_level)
        if high_label is not None:
            high_label.setText("DC level" if is_dc else "HighL")
        for selector in self.parameter_selectors.values():
            selector.setEnabled(not self._carrier_only)
        self.actions_form.setRowVisible(
            self.parameter_selectors["carrier.frequency"], has_time
        )
        self.actions_form.setRowVisible(
            self.parameter_selectors["carrier.high_level"], not is_dc and high_low_mode
        )
        self.actions_form.setRowVisible(
            self.parameter_selectors["carrier.low_level"], not is_dc and high_low_mode
        )
        self.actions_form.setRowVisible(
            self.parameter_selectors["carrier.amplitude"], not is_dc and not high_low_mode
        )
        self.actions_form.setRowVisible(
            self.parameter_selectors["carrier.offset"], is_dc or not high_low_mode
        )
        for parameter_id, selector in self.parameter_selectors.items():
            if not self.actions_form.isRowVisible(selector):
                selector.setCurrentIndex(selector.findData("unchanged"))

    def selected_channel(self) -> int:
        return int(self.channel.currentData())

    def selected_output_policy(self) -> str:
        return str(self.output_policy.currentData())

    def _effective_frequency(self) -> str:
        if self.waveform.currentText() in {"DC", "NOIS"}:
            return "1 Hz"
        if self.time_mode.currentText() != "Period":
            return self.frequency.text().strip()
        period = parse_quantity(self.period.text(), DIMENSION_TIME).si_value
        if not math.isfinite(period) or period <= 0:
            raise ConfigurationError("Rigol period must be finite and greater than zero.")
        frequency = 1 / period
        if not math.isfinite(frequency):
            raise ConfigurationError("Rigol period produces a non-finite frequency.")
        return f"{frequency:.15g} Hz"

    def configuration_snapshot(self) -> RigolConfigurationSnapshot:
        if self.waveform.currentText() == "DC":
            high_level = self.offset.text().strip()
        elif self.level_mode.currentText() == "Amplitude / Offset":
            self._sync_levels_from_vpp_offset(strict=True)
            high_level = self.high_level.text().strip()
        else:
            high_level = self.high_level.text().strip()
        low_level = (
            high_level
            if self.waveform.currentText() == "DC"
            else self.low_level.text().strip()
        )
        return RigolConfigurationSnapshot(
            channel=self.selected_channel(),
            waveform=self.waveform.currentText(),
            time_mode=self.time_mode.currentText(),
            frequency=self._effective_frequency(),
            level_mode=self.level_mode.currentText(),
            high_level=high_level,
            low_level=low_level,
            output_load=self.output_load.text().strip(),
            phase_deg=self.phase.text().strip(),
            square_duty_percent=self.duty.text().strip(),
            ramp_symmetry_percent=self.symmetry.text().strip(),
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

    def planned_parameter_actions(self) -> list[dict[str, object]]:
        if self.level_mode.currentText() == "Amplitude / Offset":
            self._sync_levels_from_vpp_offset(strict=True)
        high_level = self.high_level.text().strip()
        values = {
            "carrier.frequency": self._effective_frequency(),
            "carrier.high_level": high_level,
            "carrier.low_level": (
                high_level
                if self.waveform.currentText() == "DC"
                else self.low_level.text().strip()
            ),
            "carrier.amplitude": self.vpp.text().strip(),
            "carrier.offset": self.offset.text().strip(),
        }
        result: list[dict[str, object]] = []
        for parameter_id, selector in self.parameter_selectors.items():
            if self.actions_form.isRowVisible(selector) is False:
                continue
            if selector.currentData() == "unchanged":
                continue
            action: dict[str, object] = {
                "parameter_id": parameter_id,
                "mode": str(selector.currentData()),
                "value": values[parameter_id],
            }
            if action["mode"] == "sweep" and parameter_id in self._working_segments:
                action["segments"] = [
                    dict(segment)
                    for segment in self._working_segments[parameter_id]
                ]
            result.append(action)
        return result

    def load_plan_actions(self, actions: list[dict[str, object]]) -> None:
        editors = {
            "carrier.frequency": self.frequency,
            "carrier.high_level": self.high_level,
            "carrier.low_level": self.low_level,
            "carrier.amplitude": self.vpp,
            "carrier.offset": self.offset,
        }
        values = {
            str(action.get("parameter_id")): str(action["value"])
            for action in actions
            if action.get("mode") in {"set", "sweep"} and "value" in action
            and str(action.get("parameter_id")) in editors
        }
        endpoints = bool(values.keys() & {"carrier.high_level", "carrier.low_level"})
        amplitude_offset = bool(values.keys() & {"carrier.amplitude", "carrier.offset"})
        if endpoints and amplitude_offset:
            raise ConfigurationError("Use either High/Low or Amplitude/Offset actions in one Rigol node.")
        if endpoints:
            self.level_mode.setCurrentText("High Level / Low Level")
        elif amplitude_offset:
            self.level_mode.setCurrentText("Amplitude / Offset")
        # Restore one complete set before deriving its alternate representation.
        # Intermediate textChanged callbacks must not overwrite another authored value.
        blockers = [QSignalBlocker(editor) for editor in editors.values()]
        try:
            for parameter_id, value in values.items():
                editors[parameter_id].setText(value)
        finally:
            for blocker in blockers:
                blocker.unblock()
        if endpoints:
            self._sync_vpp_offset_from_levels()
        elif amplitude_offset:
            self._sync_levels_from_vpp_offset()
        if self.waveform.currentText().upper() == "DC":
            self._dc_offset_text = self.offset.text()
        elif endpoints or amplitude_offset:
            self._ac_levels = (
                self.vpp.text(),
                self.offset.text(),
                self.high_level.text(),
                self.low_level.text(),
            )
        self._sync_period_from_frequency()
        self._working_segments.clear()
        for selector in self.parameter_selectors.values():
            selector.setCurrentIndex(selector.findData("unchanged"))
        for action in actions:
            parameter_id = str(action.get("parameter_id", ""))
            selector = self.parameter_selectors.get(parameter_id)
            if selector is None:
                continue
            index = selector.findData(str(action.get("mode", "set")))
            if index >= 0:
                selector.setCurrentIndex(index)
            segments = action.get("segments")
            if isinstance(segments, list):
                self._working_segments[parameter_id] = [
                    dict(segment)
                    for segment in segments
                    if isinstance(segment, dict)
                ]

    def _selected_sweep_parameter(self) -> str | None:
        selected = [
            parameter_id
            for parameter_id, selector in self.parameter_selectors.items()
            if self.actions_form.isRowVisible(selector)
            and selector.currentData() == "sweep"
        ]
        return selected[0] if len(selected) == 1 else None

    def _selection_changed(self, *_args: object) -> None:
        self.open_roi_button.setEnabled(
            not self._carrier_only and self._selected_sweep_parameter() is not None
        )

    def _open_roi(self) -> None:
        parameter_id = self._selected_sweep_parameter()
        if parameter_id is None:
            return
        dimension = (
            DIMENSION_FREQUENCY
            if parameter_id == "carrier.frequency"
            else DIMENSION_VOLTAGE
        )
        labels = {
            "carrier.frequency": "Carrier frequency",
            "carrier.high_level": "High level",
            "carrier.low_level": "Low level",
            "carrier.amplitude": "Amplitude (Vpp)",
            "carrier.offset": "Offset",
        }
        dialog = SweepGeneratorDialog(
            {
                "device": "Rigol",
                "label": labels[parameter_id],
                "target": (
                    f"rigol.{self.selected_channel()}."
                    f"{parameter_id.removeprefix('carrier.')}"
                ),
                "dimension": dimension,
            },
            self,
            initial_segments=self._working_segments.get(parameter_id),
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._working_segments[parameter_id] = dialog.segment_data()

    def accept(self) -> None:
        try:
            snapshot = self.configuration_snapshot()
            actions = self.planned_parameter_actions()
        except (ConfigurationError, ValueError) as exc:
            QMessageBox.warning(self, "Rigol configuration", str(exc))
            return
        sweeps = [
            action
            for action in actions
            if action["mode"] == "sweep"
        ]
        if len(sweeps) > 1:
            QMessageBox.warning(
                self, "Rigol node", "One Rigol node supports one local sweep axis."
            )
            return
        if sweeps and "segments" not in sweeps[0]:
            QMessageBox.warning(
                self, "Rigol node", "Define ROI for the selected sweep parameter."
            )
            return
        if self._settings is not None:
            try:
                config = RigolChannelConfig(
                    channel=snapshot.channel,
                    waveform=snapshot.waveform,
                    frequency_hz=parse_quantity(
                        snapshot.frequency, DIMENSION_FREQUENCY
                    ).si_value,
                    high_level_v=parse_quantity(
                        snapshot.high_level, DIMENSION_VOLTAGE
                    ).si_value,
                    low_level_v=parse_quantity(
                        snapshot.low_level, DIMENSION_VOLTAGE
                    ).si_value,
                    output_load=snapshot.output_load,
                    phase_deg=float(snapshot.phase_deg.replace(",", ".")),
                    square_duty_percent=float(
                        snapshot.square_duty_percent.replace(",", ".")
                    ),
                    ramp_symmetry_percent=float(
                        snapshot.ramp_symmetry_percent.replace(",", ".")
                    ),
                    pulse_width_s=parse_quantity(
                        snapshot.pulse_width, DIMENSION_TIME
                    ).si_value,
                    pulse_leading_s=parse_quantity(
                        snapshot.pulse_leading, DIMENSION_TIME
                    ).si_value,
                    pulse_trailing_s=parse_quantity(
                        snapshot.pulse_trailing, DIMENSION_TIME
                    ).si_value,
                )
                validate_rigol_waveform(
                    channel=self._settings.rigol.safety.channels[
                        str(snapshot.channel)
                    ],
                    safety=self._settings.rigol.safety,
                    waveform=config.waveform,
                    frequency=config.frequency_hz,
                    high_level=config.high_level_v,
                    low_level=config.low_level_v,
                    output_load=config.output_load,
                )
                if self._carrier_only:
                    high, low = quantize_rigol_level_pair(config.high_level_v, config.low_level_v, waveform=config.waveform)
                    validate_rigol_waveform(
                        channel=self._settings.rigol.safety.channels[str(config.channel)],
                        safety=self._settings.rigol.safety, waveform=config.waveform,
                        frequency=config.frequency_hz, high_level=high, low_level=low,
                        output_load=config.output_load,
                    )
                sync_delay_s = parse_quantity(
                    snapshot.sync_delay, DIMENSION_TIME
                ).si_value
                if not 0 <= sync_delay_s <= 10:
                    raise ConfigurationError(
                        "Rigol SYNC delay must be in the range 0..10 s."
                    )
            except Exception as exc:
                QMessageBox.warning(self, "Rigol configuration", str(exc))
                return
        super().accept()
