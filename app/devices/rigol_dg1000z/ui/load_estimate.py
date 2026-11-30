"""Fluent, read-only sample estimates for the editable Rigol carrier form."""

from __future__ import annotations

import math
from collections.abc import Mapping

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import QFormLayout, QGridLayout, QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import BodyLabel, CaptionLabel, PushButton, StrongBodyLabel

from app.devices.rigol_dg1000z.load_estimate import (
    LoadEnvelope,
    SampleLoadEstimate,
    estimate_sample_load,
)
from app.devices.rigol_dg1000z.mtj_calculator import (
    ActiveMtjLoadModel,
    AmbiguousBranchError,
    ConstantResistanceModel,
    ReferenceCurvePass,
    WaveformRequest,
    solve_dc_point,
    solve_waveform,
)
from app.domain.errors import SafetyViolation
from app.domain.quantities import (
    DIMENSION_CURRENT,
    DIMENSION_RESISTANCE,
    DIMENSION_VOLTAGE,
    format_quantity_auto,
    parse_quantity,
)
from app.safety.rigol_current import rigol_display_voltage_from_open_circuit
from app.ui.common import line_edit

_RIGOL_SOURCE_OHM = 50.0


class SampleLoadEstimateWidget(QWidget):
    inputs_changed = Signal()
    unlink_requested = Signal()
    calculator_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("rigolSampleLoadEstimate")
        self.estimate: SampleLoadEstimate | None = None
        self.measured_resistance_ohm: float | None = None
        self.has_resistance_range: bool = False
        self.inverse_rigol_voltage_v: float | None = None
        self.inverse_rigol_range_v: tuple[float, float] | None = None
        self.linked_model: ActiveMtjLoadModel | None = None
        self.last_extrapolated: bool = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 12, 0, 0)
        layout.setSpacing(10)
        layout.addWidget(StrongBodyLabel("Estimated sample current and voltage", self))
        intro = CaptionLabel(
            "Prediction for the current form with output ON. Syncs automatically with Load Calculator, "
            "or enter a measured resistance manually.",
            self,
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        # Compact banner shown only when synced to a measured Keithley curve from Load Calculator.
        self.linked_model_bar = QWidget(self)
        linked_layout = QHBoxLayout(self.linked_model_bar)
        linked_layout.setContentsMargins(0, 0, 0, 0)
        linked_layout.setSpacing(8)
        self.linked_model_label = CaptionLabel("", self.linked_model_bar)
        self.linked_model_label.setWordWrap(True)
        self.open_calculator_button = PushButton("Load Calculator", self.linked_model_bar)
        self.open_calculator_button.clicked.connect(self.calculator_requested)
        self.unlink_button = PushButton("Manual R", self.linked_model_bar)
        self.unlink_button.setToolTip("Detach from the measured Load Calculator curve and enter manual R.")
        self.unlink_button.clicked.connect(self.unlink_requested)
        linked_layout.addWidget(self.linked_model_label, 1)
        linked_layout.addWidget(self.open_calculator_button)
        linked_layout.addWidget(self.unlink_button)
        self.linked_model_bar.hide()
        layout.addWidget(self.linked_model_bar)

        form = QFormLayout()
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.resistance = line_edit("")
        self.minimum = line_edit("")
        self.maximum = line_edit("")
        self.target_mtj_voltage = line_edit("")
        for label, field, placeholder in (
            ("Measured resistance", self.resistance, "e.g. 175 ohm"),
            ("Minimum resistance (optional)", self.minimum, "e.g. 150 ohm"),
            ("Maximum resistance (optional)", self.maximum, "e.g. 200 ohm"),
            ("Target MTJ voltage (optional)", self.target_mtj_voltage, "e.g. 670 mV"),
        ):
            field.setMinimumWidth(0)
            field.setPlaceholderText(placeholder)
            field.setAccessibleName(label)
            field.textChanged.connect(lambda _text: self.inputs_changed.emit())
            form.addRow(BodyLabel(label, self), field)
        self.required_rigol_setting = BodyLabel("—", self)
        self.required_rigol_setting.setMinimumWidth(0)
        self.required_rigol_setting.setWordWrap(True)
        self.required_rigol_setting.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        form.addRow(CaptionLabel("Required Rigol V_set", self), self.required_rigol_setting)
        layout.addLayout(form)

        self.status = CaptionLabel(self)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.results = QWidget(self)
        grid = QGridLayout(self.results)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(8)
        self.nominal_heading = CaptionLabel("At measured R", self.results)
        self.range_heading = CaptionLabel("Across R range", self.results)
        for col, heading in enumerate((self.nominal_heading, self.range_heading), start=1):
            heading.setWordWrap(True)
            grid.addWidget(heading, 0, col)
            grid.setColumnStretch(col, 1)
        self.values: dict[tuple[int, int], BodyLabel] = {}
        for row, title in enumerate((
            "Current range", "Peak |current|", "Sample voltage range", "Peak |voltage|",
        ), start=1):
            label = CaptionLabel(title, self.results)
            label.setWordWrap(True)
            grid.addWidget(label, row, 0)
            for col in (1, 2):
                value = BodyLabel("—", self.results)
                value.setMinimumWidth(0)
                value.setWordWrap(True)
                value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                grid.addWidget(value, row, col)
                self.values[row, col] = value
        layout.addWidget(self.results)
        note = CaptionLabel(
            "Model: direct resistive / measured I–V load + Rigol's internal 50 Ω. "
            "I = Vopen / (R + 50 Ω); Vsample = I × R. "
            "HIGHZ uses the displayed voltage as Vopen; LOAD 50 Ω doubles it. "
            "AC estimates ignore reactance and transients. Extra circuitry and nonlinear "
            "sample resistance can change the result. This is not a measurement or a current limit.", self,
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        self.clear("Enter measured resistance with a unit, e.g. 175 ohm.")

    def set_linked_model(self, active_model: ActiveMtjLoadModel | None) -> None:
        """Bind a read-only model synced from Load Calculator (measured curve or Fixed R)."""
        self.linked_model = active_model
        is_curve = active_model is not None and active_model.is_measured_curve
        self.linked_model_bar.setVisible(is_curve)
        if is_curve and active_model is not None:
            self.linked_model_label.setText(f"Synced from Load Calculator: {active_model.label}")
            for field in (self.resistance, self.minimum, self.maximum):
                field.setReadOnly(True)
            # Display curve R summary in the fields without firing manual edit loops.
            with (
                QSignalBlocker(self.resistance),
                QSignalBlocker(self.minimum),
                QSignalBlocker(self.maximum),
            ):
                if active_model.nominal_resistance_ohm is not None:
                    self.resistance.setText(
                        self._format(active_model.nominal_resistance_ohm, DIMENSION_RESISTANCE)
                    )
                if active_model.min_resistance_ohm is not None and active_model.max_resistance_ohm is not None:
                    self.minimum.setText(
                        self._format(active_model.min_resistance_ohm, DIMENSION_RESISTANCE)
                    )
                    self.maximum.setText(
                        self._format(active_model.max_resistance_ohm, DIMENSION_RESISTANCE)
                    )
        else:
            for field in (self.resistance, self.minimum, self.maximum):
                field.setReadOnly(False)
            if active_model is not None and isinstance(active_model.model, ConstantResistanceModel):
                cm = active_model.model
                with (
                    QSignalBlocker(self.resistance),
                    QSignalBlocker(self.minimum),
                    QSignalBlocker(self.maximum),
                ):
                    self.resistance.setText(self._format(cm.resistance_ohm, DIMENSION_RESISTANCE))
                    if cm.has_band and cm.minimum_ohm is not None and cm.maximum_ohm is not None:
                        self.minimum.setText(self._format(cm.minimum_ohm, DIMENSION_RESISTANCE))
                        self.maximum.setText(self._format(cm.maximum_ohm, DIMENSION_RESISTANCE))
                    else:
                        self.minimum.setText("")
                        self.maximum.setText("")

    def input_defaults(self) -> dict[str, str]:
        return {
            "estimate_resistance": self.resistance.text().strip(),
            "estimate_resistance_min": self.minimum.text().strip(),
            "estimate_resistance_max": self.maximum.text().strip(),
        }

    def load_defaults(self, defaults: Mapping[str, object]) -> None:
        for key, field in (
            ("estimate_resistance", self.resistance),
            ("estimate_resistance_min", self.minimum),
            ("estimate_resistance_max", self.maximum),
        ):
            field.setText(str(defaults.get(key, "")))
        self.inputs_changed.emit()

    def clear(self, reason: str) -> None:
        self.estimate = None
        self.measured_resistance_ohm = None
        self.has_resistance_range = False
        self.inverse_rigol_voltage_v = None
        self.inverse_rigol_range_v = None
        self.last_extrapolated = False
        self.status.setText(reason)
        self.required_rigol_setting.setText("—")
        for label in self.values.values():
            label.setText("—")

    def update_estimate(self, *, high_v: float, low_v: float, output_load: str, waveform: str) -> None:
        if self.linked_model is not None and isinstance(self.linked_model.model, ReferenceCurvePass):
            self._update_from_measured_curve(
                curve_pass=self.linked_model.model,
                label=self.linked_model.label,
                high_v=high_v,
                low_v=low_v,
                output_load=output_load,
                waveform=waveform,
            )
            return

        if not self.resistance.text().strip():
            self.clear("Enter measured resistance with a unit, e.g. 175 ohm.")
            return
        try:
            resistance = parse_quantity(self.resistance.text(), DIMENSION_RESISTANCE).si_value
            lower, upper = self.minimum.text().strip(), self.maximum.text().strip()
            if bool(lower) != bool(upper):
                raise ValueError("Enter both resistance bounds, or leave both empty.")
            minimum = parse_quantity(lower, DIMENSION_RESISTANCE).si_value if lower else resistance
            maximum = parse_quantity(upper, DIMENSION_RESISTANCE).si_value if upper else resistance
            estimate = estimate_sample_load(
                high_v=high_v, low_v=low_v, output_load=output_load, waveform=waveform,
                resistance_ohm=resistance, minimum_ohm=minimum, maximum_ohm=maximum,
            )
        except (ValueError, SafetyViolation) as exc:
            self.clear(str(exc))
            return
        self.estimate = estimate
        self.measured_resistance_ohm = resistance
        self.has_resistance_range = bool(lower)
        self.last_extrapolated = False
        self.status.setText(
            f"{waveform} · LOAD {output_load} · "
            "Cycle extrema, including offset; peak means maximum absolute value."
        )
        self.nominal_heading.setText(f"At {self._format(resistance, DIMENSION_RESISTANCE)}")
        self.range_heading.setText(
            self._range(minimum, maximum, DIMENSION_RESISTANCE) if lower else "Same R (no range entered)"
        )
        for col, envelope in enumerate((estimate.nominal, estimate.resistance_range), start=1):
            texts = (
                self._range(envelope.current_min_a, envelope.current_max_a, DIMENSION_CURRENT),
                self._format(envelope.peak_current_a, DIMENSION_CURRENT),
                self._range(envelope.voltage_min_v, envelope.voltage_max_v, DIMENSION_VOLTAGE),
                self._format(envelope.peak_voltage_v, DIMENSION_VOLTAGE),
            )
            for row, text in enumerate(texts, start=1):
                self.values[row, col].setText(text)
        self._update_inverse_setting(
            output_load=output_load,
            resistance_ohm=resistance,
            minimum_ohm=minimum,
            maximum_ohm=maximum,
            has_range=bool(lower),
        )

    def _update_from_measured_curve(
        self,
        *,
        curve_pass: ReferenceCurvePass,
        label: str,
        high_v: float,
        low_v: float,
        output_load: str,
        waveform: str,
    ) -> None:
        if waveform not in {"DC", "SIN", "SQU", "RAMP", "PULS"}:
            self.clear("Estimate available for DC, sine, square, ramp and pulse only.")
            return
        try:
            if waveform == "DC":
                dc_res = solve_dc_point(
                    curve_pass,
                    input_key="setting",
                    target_si=high_v,
                    output_load=output_load,
                    allow_extrapolation=True,
                )
                pt = dc_res.point
                env = LoadEnvelope(
                    current_min_a=pt.mtj_current_a,
                    current_max_a=pt.mtj_current_a,
                    voltage_min_v=pt.mtj_voltage_v,
                    voltage_max_v=pt.mtj_voltage_v,
                )
                extrapolated = pt.extrapolated
                eff_r = pt.static_resistance_ohm or (
                    curve_pass.resistance_stats.mean_ohm
                    if curve_pass.resistance_stats is not None
                    else None
                )
            else:
                wf_req = WaveformRequest(
                    waveform=waveform,
                    high_v=high_v,
                    low_v=low_v,
                    output_load=output_load,
                    frequency_hz=1_000.0,
                )
                wf_res = solve_waveform(curve_pass, wf_req, allow_extrapolation=True)
                nom = wf_res.nominal
                env = LoadEnvelope(
                    current_min_a=nom.mtj_current_min_a,
                    current_max_a=nom.mtj_current_max_a,
                    voltage_min_v=nom.mtj_voltage_min_v,
                    voltage_max_v=nom.mtj_voltage_max_v,
                )
                extrapolated = wf_res.extrapolated
                eff_r = wf_res.high_point.static_resistance_ohm or (
                    curve_pass.resistance_stats.mean_ohm
                    if curve_pass.resistance_stats is not None
                    else None
                )
        except (ValueError, SafetyViolation, AmbiguousBranchError) as exc:
            self.clear(str(exc))
            return

        self.estimate = SampleLoadEstimate(nominal=env, resistance_range=env)
        self.measured_resistance_ohm = eff_r
        self.has_resistance_range = False
        self.last_extrapolated = extrapolated
        ext_suffix = " · extrapolated outside sweep (boundary R)" if extrapolated else ""
        self.status.setText(f"{waveform} · LOAD {output_load} · Measured I–V ({label}){ext_suffix}")
        self.nominal_heading.setText("Measured I–V" + (" (extrap.)" if extrapolated else ""))
        stats = curve_pass.resistance_stats
        self.range_heading.setText(
            f"Curve R {stats.min_ohm:.1f}–{stats.max_ohm:.1f} Ω"
            if stats is not None
            else "Measured curve"
        )
        texts = (
            self._range(env.current_min_a, env.current_max_a, DIMENSION_CURRENT),
            self._format(env.peak_current_a, DIMENSION_CURRENT),
            self._range(env.voltage_min_v, env.voltage_max_v, DIMENSION_VOLTAGE),
            self._format(env.peak_voltage_v, DIMENSION_VOLTAGE),
        )
        for col in (1, 2):
            for row, text in enumerate(texts, start=1):
                self.values[row, col].setText(text)
        self._update_inverse_setting_from_curve(curve_pass=curve_pass, output_load=output_load)

    def _update_inverse_setting_from_curve(
        self,
        *,
        curve_pass: ReferenceCurvePass,
        output_load: str,
    ) -> None:
        target_text = self.target_mtj_voltage.text().strip()
        if not target_text:
            self.inverse_rigol_voltage_v = None
            self.inverse_rigol_range_v = None
            self.required_rigol_setting.setText("—")
            return
        try:
            target_v = parse_quantity(target_text, DIMENSION_VOLTAGE).si_value
            if not math.isfinite(target_v):
                raise ValueError("Target MTJ voltage must be finite.")
            res = solve_dc_point(
                curve_pass,
                input_key="voltage",
                target_si=target_v,
                output_load=output_load,
                allow_extrapolation=True,
            )
            pt = res.point
        except (ValueError, SafetyViolation, AmbiguousBranchError) as exc:
            self.inverse_rigol_voltage_v = None
            self.inverse_rigol_range_v = None
            self.required_rigol_setting.setText(f"Invalid target: {exc}")
            return
        self.inverse_rigol_voltage_v = pt.rigol_setpoint_v
        self.inverse_rigol_range_v = (pt.rigol_setpoint_v, pt.rigol_setpoint_v)
        ext = " · extrapolated" if pt.extrapolated else ""
        self.required_rigol_setting.setText(
            f"{self._format(pt.rigol_setpoint_v, DIMENSION_VOLTAGE)} "
            f"(LOAD {output_load} · I = {self._format(pt.mtj_current_a, DIMENSION_CURRENT)}{ext})"
        )

    def _update_inverse_setting(
        self,
        *,
        output_load: str,
        resistance_ohm: float,
        minimum_ohm: float,
        maximum_ohm: float,
        has_range: bool,
    ) -> None:
        target_text = self.target_mtj_voltage.text().strip()
        if not target_text:
            self.inverse_rigol_voltage_v = None
            self.inverse_rigol_range_v = None
            self.required_rigol_setting.setText("—")
            return
        try:
            target_v = parse_quantity(target_text, DIMENSION_VOLTAGE).si_value
            if not math.isfinite(target_v):
                raise ValueError("Target MTJ voltage must be finite.")
            v_oc = target_v * (resistance_ohm + _RIGOL_SOURCE_OHM) / resistance_ohm
            v_set = rigol_display_voltage_from_open_circuit(v_oc, output_load)
            i_mtj = target_v / resistance_ohm
            if not (math.isfinite(v_set) and math.isfinite(i_mtj)):
                raise ValueError("Required Rigol voltage exceeds finite range.")
            if has_range:
                v_set_min = rigol_display_voltage_from_open_circuit(
                    target_v * (minimum_ohm + _RIGOL_SOURCE_OHM) / minimum_ohm,
                    output_load,
                )
                v_set_max = rigol_display_voltage_from_open_circuit(
                    target_v * (maximum_ohm + _RIGOL_SOURCE_OHM) / maximum_ohm,
                    output_load,
                )
                lo_set, hi_set = min(v_set_min, v_set_max), max(v_set_min, v_set_max)
            else:
                lo_set = hi_set = v_set
        except (ValueError, SafetyViolation) as exc:
            self.inverse_rigol_voltage_v = None
            self.inverse_rigol_range_v = None
            self.required_rigol_setting.setText(f"Invalid target: {exc}")
            return
        self.inverse_rigol_voltage_v = v_set
        self.inverse_rigol_range_v = (lo_set, hi_set)
        if has_range:
            self.required_rigol_setting.setText(
                f"{self._format(v_set, DIMENSION_VOLTAGE)} "
                f"(across R: {self._range(lo_set, hi_set, DIMENSION_VOLTAGE)} · "
                f"I = {self._format(i_mtj, DIMENSION_CURRENT)})"
            )
        else:
            self.required_rigol_setting.setText(
                f"{self._format(v_set, DIMENSION_VOLTAGE)} "
                f"(LOAD {output_load} · I = {self._format(i_mtj, DIMENSION_CURRENT)})"
            )

    @staticmethod
    def _format(value: float, dimension: str) -> str:
        return format_quantity_auto(value, dimension, precision=4)

    @classmethod
    def _range(cls, low: float, high: float, dimension: str) -> str:
        if low == high:
            return cls._format(low, dimension)
        return f"{cls._format(low, dimension)} … {cls._format(high, dimension)}"
