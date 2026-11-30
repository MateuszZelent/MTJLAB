"""Manual-control and recipe-editing UI for the Keithley 2600 module."""

# ruff: noqa: F401
from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pyqtgraph as pg
from PySide6.QtCore import QMimeData, QObject, QSettings, QSignalBlocker, QSize, QTimer, Qt, Signal
from PySide6.QtGui import QAction, QColor, QCloseEvent, QDrag, QIcon, QKeySequence, QPainter, QPalette, QPixmap, QResizeEvent, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog,
    QDialogButtonBox, QFormLayout, QFrame, QGridLayout,
    QBoxLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMenu, QPlainTextEdit,
    QProgressBar, QPushButton, QSplitter, QSpinBox,
    QSizePolicy, QStyledItemDelegate, QStyle,
    QTableWidgetItem, QToolButton, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel, CardWidget, CheckBox, ComboBox, PrimaryPushButton, PushButton,
    FluentIcon, ScrollArea, SimpleCardWidget, SpinBox, StrongBodyLabel, SwitchButton, TableWidget, TitleLabel,
    FlowLayout, TransparentPushButton, TransparentToolButton,
)

from app.devices.keithley_2600 import (
    KeithleyChannelConfigurationReadback, KeithleyConfigurationReadback,
    KeithleyOutputOffModeResult, KeithleyRampRequest, KeithleySourceRequest,
    build_keithley_ramp_levels,
)
from app.devices.keithley_2600.adapter import KeithleyMeasurement
from app.domain.errors import ConfigurationError, SafetyViolation
from app.domain.manual_metadata import DeviceStateSnapshot, ManualMetadataValue
from app.domain.quick_controls import (
    _QUANTITY,
    QuickConfigureCommand,
    QuickControlCommand,
    render_quantity_si_like,
)
from app.domain.quantities import (
    DIMENSION_CURRENT, DIMENSION_POWER, DIMENSION_RESISTANCE, DIMENSION_TIME,
    DIMENSION_VOLTAGE,
    format_quantity_auto, parse_quantity,
)
from app.recipes import RecipeNode, replace_recipe_node
from app.safety.quick_controls import quick_control_safety_bounds
from app.recipes.parameter_registry import SWEEP_DIMENSIONS
from app.safety.keithley import validate_keithley_source
from app.settings.models import StationSettings
from app.ui.common import line_edit as _line
from app.ui.design_system import set_dynamic_property
from app.ui.dialogs import StationDialog, StationMessageBox as QMessageBox
from app.ui.widgets import LimitField, NotificationBanner, SpectrumPlotWidget
from app.ui.widgets.fluent_tab_view import FluentTabView
from app.devices.keithley_2600.ui.characterization_card import KeithleyCharacterizationCard
from app.devices.keithley_2600.ui.twin_axis_plot import KeithleyTwinAxisPlotWidget
from app.ui.recipes.fluent_dialog import FluentRecipeDialog
from app.ui.recipes.configuration_comparison import ConfigurationComparison, ConfigurationComparisonRow, equivalent_setting
from app.ui.workers import DeviceController


DEFAULT_KEITHLEY_PLOT_HISTORY_WINDOW_S = 120.0
DEFAULT_KEITHLEY_LIVE_INTERVAL_MS = 500
KEITHLEY_MIN_VALUE_EDITOR_WIDTH = 140
KEITHLEY_FORM_STACK_THRESHOLD = 720
HARDWARE_TIMING_READBACK_PARAMETERS = frozenset(
    {
        "Hardware source delay",
        "Hardware measure delay",
        "Measure delay factor",
    }
)
PYLAB_APPLICATION_ONLY_PARAMETERS = frozenset({"Settling time"})
READBACK_DISPLAY_ONLY_PARAMETERS = (
    HARDWARE_TIMING_READBACK_PARAMETERS | PYLAB_APPLICATION_ONLY_PARAMETERS
)


@dataclass(frozen=True, slots=True)
class KeithleyConfigurationSnapshot:
    """Qt-independent configuration shared by manual and planned Keithley hosts."""

    channel: str = "B"
    source_mode: str = "current"
    source_level: str = "1 mA"
    compliance: str = "67 mV"
    nplc: str = "1"
    settling_time: str = "100 ms"
    sense_mode: str = "2wire"
    source_autorange: bool = False
    source_range: str = "Select range"
    measure_voltage_autorange: bool = True
    measure_voltage_range: str = "AUTO"
    measure_current_autorange: bool = True
    measure_current_range: str = "AUTO"
    output_policy: str = "enable_for_run"


def _keithley_roi_definition(
    snapshot: KeithleyConfigurationSnapshot,
    parameter_id: str,
) -> dict[str, str]:
    mode = snapshot.source_mode
    definitions = {
        "source.level": {
            "label": (
                f"Channel {snapshot.channel} · source "
                f"{'current' if mode == 'current' else 'voltage'}"
            ),
            "target": f"keithley.{snapshot.channel}.{mode}",
            "dimension": (
                DIMENSION_CURRENT if mode == "current" else DIMENSION_VOLTAGE
            ),
        },
        "source.compliance": {
            "label": f"Channel {snapshot.channel} · compliance",
            "target": (
                f"keithley.{snapshot.channel}.compliance_voltage"
                if mode == "current"
                else f"keithley.{snapshot.channel}.compliance_current"
            ),
            "dimension": (
                DIMENSION_VOLTAGE if mode == "current" else DIMENSION_CURRENT
            ),
        },
        "measurement.settling_time": {
            "label": f"Channel {snapshot.channel} · settling time",
            "target": f"keithley.{snapshot.channel}.settling_time",
            "dimension": DIMENSION_TIME,
        },
    }
    if parameter_id not in definitions:
        raise ConfigurationError(
            f"Keithley parameter {parameter_id!r} does not support ROI sweeps."
        )
    return {"device": "Keithley", **definitions[parameter_id]}


KEITHLEY_CURRENT_RANGES_TEXT = (
    "100 nA",
    "1 uA",
    "10 uA",
    "100 uA",
    "1 mA",
    "10 mA",
    "100 mA",
    "1 A",
    "3 A",
)
KEITHLEY_VOLTAGE_RANGES_TEXT = (
    "100 mV",
    "1 V",
    "6 V",
    "40 V",
)


class KeithleyRangeComboBox(ComboBox):
    """Dropdown selector offering discrete Keithley hardware ranges."""

    textChanged = Signal(str)
    editingFinished = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._standard_items: list[str] = []
        self.currentTextChanged.connect(self.textChanged.emit)
        self.currentTextChanged.connect(lambda _: self.editingFinished.emit())

    def set_standard_items(self, items: list[str] | tuple[str, ...]) -> None:
        """Set the standard hardware discrete range items."""
        current = self.text()
        self._standard_items = list(items)
        self.blockSignals(True)
        self.clear()
        self.addItems(self._standard_items)
        self.blockSignals(False)
        if current:
            idx = self.findText(current)
            if idx >= 0:
                self.setCurrentIndex(idx)
                super().setText(self.itemText(idx))
                return
            try:
                target = parse_quantity(current)
                for i, item_txt in enumerate(self._standard_items):
                    if item_txt == "AUTO":
                        continue
                    try:
                        item_qty = parse_quantity(item_txt)
                        if (
                            item_qty.dimension == target.dimension
                            and math.isclose(item_qty.si_value, target.si_value, rel_tol=1e-12)
                        ):
                            self.setCurrentIndex(i)
                            super().setText(self.itemText(i))
                            return
                    except Exception:
                        pass
            except Exception:
                pass
        if current:
            try:
                if parse_quantity(current).dimension != parse_quantity(self._standard_items[0]).dimension:
                    current = "Select range"
            except (ValueError, IndexError):
                pass
            self.setText(current)
            return
        if self._standard_items:
            self.setCurrentIndex(0)
            super().setText(self.itemText(0))

    def text(self) -> str:
        """Return the current text (compat with QLineEdit.text)."""
        return self.currentText()

    def setText(self, text: str) -> None:
        """Select the matching range item, or add it if non-standard (e.g. 'AUTO')."""
        if not text:
            super().setText("")
            return
        if text == self.currentText():
            super().setText(text)
            return
        idx = self.findText(text)
        if idx >= 0:
            if idx == self.currentIndex():
                super().setText(self.itemText(idx))
            else:
                self.setCurrentIndex(idx)
                super().setText(self.itemText(idx))
            return
        # Try matching by parsed quantity if text is a numeric quantity with compatible dimension
        try:
            target = parse_quantity(text)
            for i in range(self.count()):
                item_txt = self.itemText(i)
                if item_txt == "AUTO":
                    continue
                try:
                    item_qty = parse_quantity(item_txt)
                    if (
                        item_qty.dimension == target.dimension
                        and math.isclose(item_qty.si_value, target.si_value, rel_tol=1e-12)
                    ):
                        if i == self.currentIndex():
                            super().setText(self.itemText(i))
                        else:
                            self.setCurrentIndex(i)
                            super().setText(self.itemText(i))
                        return
                except Exception:
                    pass
        except Exception:
            pass
        self.addItem(text)
        self.setCurrentIndex(self.count() - 1)
        super().setText(text)


class KeithleyConfigurationPanel(CardWidget):
    """Reusable source/measurement form with no hardware side effects."""

    def __init__(
        self,
        settings: StationSettings,
        parent: QWidget | None = None,
        *,
        plan_mode: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("keithleyConfigurationPanel")
        # This panel is also hosted in a narrow splitter/scroll viewport.  Do
        # not let the form's preferred width become a hard horizontal minimum:
        # QFormLayout can wrap the label above a field and keep the value
        # editor usable instead of rendering the right-hand side off-screen.
        self.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Preferred,
        )
        self._settings = settings
        self.plan_mode = plan_mode
        self.limit_fields: dict[str, LimitField] = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        title = StrongBodyLabel("Source and measurement configuration")
        title.setObjectName("sectionTitle")
        layout.addWidget(title)
        self.form = QFormLayout()
        self.form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.form.setVerticalSpacing(4)
        self.form.setHorizontalSpacing(8)
        self.channel = ComboBox()
        self.channel.addItems(["A", "B"])
        self.channel.setCurrentText("B")
        self.channel.setToolTip(
            "Select which channel configuration draft is shown below. This does not "
            "change either channel's OUTPUT state. Use the separate OUTPUT ON/OFF "
            "controls to energize or disable a channel."
        )
        self.mode = ComboBox()
        self.mode.addItems(["current", "voltage", "measure_only"])
        self.level = _line("1 mA")
        self.compliance = _line("67 mV")
        self.nplc = _line("1")
        self.confirmed_sense = BodyLabel("Unknown", self)
        self.sense_mode = ComboBox(self)
        self.sense_mode.addItem("2wire")
        self.sense_mode.setVisible(plan_mode)
        self.sense_mode.setToolTip("Only 2-wire local sense is allowed. Remote / 4-wire sense is prohibited.")
        self.settle = _line("100 ms")
        self.settle.setToolTip(
            "Software settling time used for generated recipe point waits and ramp dwell. "
            "It does not program Keithley source.delay or measure.delay. "
            "An explicit Wait block is a separate delay; an omitted recipe field is preserved.")
        self.source_autorange = CheckBox("Source autorange (Settings)", self)
        self.source_autorange.setChecked(False)
        self.source_autorange.setEnabled(False)
        self.source_autorange.toggled.connect(self._apply_source_autorange_policy)
        self.source_range = KeithleyRangeComboBox(self)
        self.source_range.set_standard_items(KEITHLEY_CURRENT_RANGES_TEXT)
        self.source_range.setText("Select range")
        self.measure_voltage_autorange = CheckBox("Measure V autorange", self)
        self.measure_voltage_autorange.setChecked(True)
        self.measure_voltage_range = KeithleyRangeComboBox(self)
        self.measure_voltage_range.set_standard_items(KEITHLEY_VOLTAGE_RANGES_TEXT)
        self.measure_voltage_range.setText("AUTO")
        self.measure_current_autorange = CheckBox("Measure I autorange", self)
        self.measure_current_autorange.setChecked(True)
        self.measure_current_range = KeithleyRangeComboBox(self)
        self.measure_current_range.set_standard_items(KEITHLEY_CURRENT_RANGES_TEXT)
        self.measure_current_range.setText("AUTO")
        self.level_field = self._bounded("level", self.level)
        self.compliance_field = self._bounded("compliance", self.compliance)
        self.nplc_field = self._bounded("nplc", self.nplc)
        self.source_range_field = self._bounded("source_range", self.source_range)
        self.measure_voltage_range_field = self._bounded(
            "measure_voltage_range", self.measure_voltage_range
        )
        self.measure_current_range_field = self._bounded(
            "measure_current_range", self.measure_current_range
        )
        self._advanced_ranges_expanded: bool = False
        self.advanced_ranges_button = TransparentPushButton(
            "Advanced source settings…", self
        )
        self.advanced_ranges_button.setIcon(FluentIcon.SETTING)
        self.advanced_ranges_button.setObjectName("keithleyAdvancedRangesToggle")
        self.advanced_ranges_button.setProperty("executionReadOnlyNavigation", True)
        self.advanced_ranges_button.setToolTip(
            "Open source and measurement ranges without blocking the main window. Opening this "
            "window does not communicate with the instrument or change OUTPUT."
        )
        self.advanced_ranges_button.clicked.connect(self._toggle_advanced_ranges)

        self._advanced_range_widgets = (
            self.source_autorange,
            self.source_range_field,
            self.measure_voltage_autorange,
            self.measure_voltage_range_field,
            self.measure_current_autorange,
            self.measure_current_range_field,
        )
        # Build ordinary child controls now, but create the native dialog only
        # after the page has reached its final Fluent host. FramelessDialog
        # creates an HWND in its constructor; Windows can destroy that owned
        # HWND when an intermediate page window is reparented into the shell,
        # leaving Qt with a visible flag and a stale, invisible native window.
        self._advanced_ranges_dialog: StationDialog | None = None
        self._advanced_settings_content = QWidget(self)
        self._advanced_settings_content.hide()
        advanced_layout = QVBoxLayout(self._advanced_settings_content)
        advanced_layout.setContentsMargins(0, 0, 0, 0)
        advanced_layout.setSpacing(10)
        self.advanced_ranges_title = StrongBodyLabel()
        self.advanced_ranges_title.setObjectName("sectionTitle")
        self.advanced_ranges_title.setWordWrap(True)
        advanced_layout.addWidget(self.advanced_ranges_title)
        advanced_note = BodyLabel(
            "These values configure ranges and acquisition behaviour for the selected "
            "channel. Changes remain a draft until Apply settings is pressed; this "
            "window never enables OUTPUT."
        )
        advanced_note.setObjectName("muted")
        advanced_note.setWordWrap(True)
        advanced_layout.addWidget(advanced_note)
        advanced_form_host = QWidget(self._advanced_settings_content)
        self.advanced_ranges_form = QFormLayout(advanced_form_host)
        self.advanced_ranges_form.setContentsMargins(0, 0, 0, 0)
        self.advanced_ranges_form.setHorizontalSpacing(12)
        self.advanced_ranges_form.setVerticalSpacing(8)
        self.advanced_ranges_form.setRowWrapPolicy(
            QFormLayout.RowWrapPolicy.WrapLongRows
        )
        self.advanced_ranges_form.addRow("", self.source_autorange)
        self.advanced_ranges_form.addRow("Source range", self.source_range_field)
        self.advanced_ranges_form.addRow("", self.measure_voltage_autorange)
        self.advanced_ranges_form.addRow(
            "Measure V range", self.measure_voltage_range_field
        )
        self.advanced_ranges_form.addRow("", self.measure_current_autorange)
        self.advanced_ranges_form.addRow(
            "Measure I range", self.measure_current_range_field
        )
        self.coupled_range_note = BodyLabel(self._advanced_settings_content)
        self.coupled_range_note.setWordWrap(True)
        self.advanced_ranges_form.addRow(self.coupled_range_note)
        advanced_layout.addWidget(advanced_form_host)
        advanced_layout.addStretch(1)
        advanced_done = PrimaryPushButton("Done", self._advanced_settings_content)
        advanced_done.setObjectName("keithleyAdvancedSourceSettingsDone")
        advanced_done.setProperty("executionReadOnlyNavigation", True)
        advanced_done.clicked.connect(self._close_advanced_ranges)
        advanced_layout.addWidget(advanced_done, 0, Qt.AlignmentFlag.AlignRight)

        self.advanced_ranges_summary = CaptionLabel(self)
        self.advanced_ranges_summary.setObjectName("keithleyAdvancedRangesSummary")
        self.advanced_ranges_summary.setWordWrap(True)
        self._advanced_power_field: LimitField | None = None

        self.measure_only_note = CaptionLabel(
            "Channel is in measure-only mode (read-only). Change Source mode to "
            "'current' or 'voltage' to configure source levels and limits.",
            self,
        )
        self.measure_only_note.setWordWrap(True)
        self.measure_only_note.setObjectName("keithleyMeasureOnlyNote")

        for label, widget in (
            ("Configure channel (not OUTPUT)", self.channel),
            ("Source mode", self.mode),
            ("", self.measure_only_note),
            ("Source current", self.level_field),
            ("Voltage limit (compliance)", self.compliance_field),
            ("NPLC", self.nplc_field),
            ("Settling time", self._bounded("settle", self.settle)),
            ("", self.advanced_ranges_button),
            ("", self.advanced_ranges_summary),
        ):
            self.form.addRow(label, widget)
        layout.addLayout(self.form)
        if plan_mode:
            self.form.addRow("Sense mode", self.sense_mode)
            # Keep every programmed field in the main scrollable form.
            advanced_layout.removeWidget(advanced_form_host)
            layout.addWidget(advanced_form_host)
            self.form.setRowVisible(self.advanced_ranges_button, False)
            self.form.setRowVisible(self.advanced_ranges_summary, False)
        self.form.addRow("Sense (confirmed)", self.confirmed_sense)
        self.form.setRowVisible(self.confirmed_sense, False)
        self.safety_boundary_summary = CaptionLabel(self)
        self.safety_boundary_summary.setObjectName("keithleySafetyBoundarySummary")
        self.safety_boundary_summary.setWordWrap(True)
        self.safety_boundary_summary.setProperty("safetyWarning", False)
        layout.addWidget(self.safety_boundary_summary)
        if plan_mode:
            note = BodyLabel(
                "Plan editing is offline. Applying these values changes only the sweep document; "
                "it never communicates with the instrument or enables OUTPUT."
            )
            note.setObjectName("recipeHint")
            note.setWordWrap(True)
            layout.addWidget(note)
            for field in self.limit_fields.values():
                field.edit_button.setVisible(False)
        self.source_autorange.toggled.connect(lambda _: self._update_ranges_summary())
        self.measure_voltage_autorange.toggled.connect(lambda _: self._update_ranges_summary())
        self.measure_current_autorange.toggled.connect(lambda _: self._update_ranges_summary())
        self.channel.currentTextChanged.connect(self.refresh_limits)
        self.mode.currentTextChanged.connect(self._update_mode_ui)
        self.channel.currentTextChanged.connect(self._update_safety_boundary_summary)
        self.mode.currentTextChanged.connect(self._update_safety_boundary_summary)
        self.compliance.textChanged.connect(self._update_safety_boundary_summary)
        self._update_mode_ui()
        self._update_safety_boundary_summary()
        self.set_advanced_ranges_expanded(False)

    def _bounded(self, key: str, editor: QWidget) -> LimitField:
        field = LimitField(editor, *self.limit_values(key), range_mode=True)
        field.setProperty("limitKey", key)
        if isinstance(editor, QLineEdit):
            # The source value is the primary operator control. Keep it
            # readable even when the safety-range pill and edit action share
            # the same row.
            editor.setMinimumWidth(KEITHLEY_MIN_VALUE_EDITOR_WIDTH)
        for badge in (field.minimum, field.maximum):
            badge.setMinimumWidth(88)
            badge.setProperty("keithleyCompact", True)
        if key in {"source_range", "measure_voltage_range", "measure_current_range"}:
            field.edit_button.hide()
            field.setToolTip(
                "Select a hardware range from the list when autorange is OFF. "
                "The displayed maximum is the immutable 2602A hardware ceiling."
            )
            field.range_pill.setCursor(Qt.CursorShape.ArrowCursor)
            field.range_pill.setToolTip(
                "Immutable instrument range ceiling (AUTO selects range automatically up to this hardware limit)."
            )
        self.limit_fields[key] = field
        return field

    def update_form_wrap_policy(self) -> None:
        """Stack labels above value controls when this panel is narrow."""

        if not hasattr(self, "form"):
            return
        policy = (
            QFormLayout.RowWrapPolicy.WrapAllRows
            if self.width() < KEITHLEY_FORM_STACK_THRESHOLD
            else QFormLayout.RowWrapPolicy.WrapLongRows
        )
        if self.form.rowWrapPolicy() != policy:
            self.form.setRowWrapPolicy(policy)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self.update_form_wrap_policy()

    def limit_values(self, key: str) -> tuple[object, object]:
        limits = self._settings.keithley.safety.channels[
            self.channel.currentText()
        ].lab_limits
        mode = self.mode.currentText()
        if key == "nplc":
            return 0.001, 25
        if key == "settle":
            if not limits.point_settle_time.enabled:
                return "DISABLED", "DISABLED"
            return limits.point_settle_time.min, limits.point_settle_time.max
        if mode == "measure_only" and key in {"level", "compliance", "source_range"}:
            return "N/A", "N/A"
        if key == "level":
            bound = quick_control_safety_bounds(self._settings)[
                f"keithley.{self.channel.currentText()}.{mode}"
            ]
            return bound.minimum_text, bound.maximum_text
        if key == "compliance":
            value = (
                limits.voltage_compliance
                if mode == "current"
                else limits.current_compliance
            )
            if not value.enabled:
                return "HARDWARE", "HARDWARE"
            return value.min, value.max
        if key == "source_range":
            return "> 0", "3 A" if mode == "current" else "40 V"
        if key == "measure_voltage_range":
            return "> 0", "40 V"
        if key == "measure_current_range":
            return "> 0", "3 A"
        return "NOT SET", "NOT SET"

    def refresh_limits(self, *_args: object) -> None:
        for key, field in self.limit_fields.items():
            field.set_limits(*self.limit_values(key))
        self._update_safety_boundary_summary()

    def _update_safety_boundary_summary(self, *_args: object) -> None:
        """Explain the three different voltage/current boundaries in one place."""

        if not hasattr(self, "safety_boundary_summary"):
            return
        channel = self.channel.currentText()
        mode = self.mode.currentText()
        if mode == "measure_only":
            self.safety_boundary_summary.setProperty("safetyWarning", False)
            self.safety_boundary_summary.setText(
                "Measure only: no working source compliance is programmed. Emergency "
                "measured-value cutoffs from Settings still force A+B OUTPUT OFF."
            )
            self.safety_boundary_summary.style().unpolish(self.safety_boundary_summary)
            self.safety_boundary_summary.style().polish(self.safety_boundary_summary)
            return

        limits = self._settings.keithley.safety.channels[channel].lab_limits
        if mode == "current":
            quantity = "voltage"
            dimension = DIMENSION_VOLTAGE
            allowed = limits.voltage_compliance
            trip = limits.measured_voltage_trip
        else:
            quantity = "current"
            dimension = DIMENSION_CURRENT
            allowed = limits.current_compliance
            trip = limits.measured_current_trip

        warning = False
        correction = ""
        try:
            working_si = abs(parse_quantity(self.compliance.text(), dimension).si_value)
            trip_min_si = parse_quantity(trip.min, dimension).si_value
            trip_max_si = parse_quantity(trip.max, dimension).si_value
            tolerance = max(abs(trip_min_si), abs(trip_max_si), working_si, 1.0) * 1e-12
            warning = trip.enabled and (
                -working_si <= trip_min_si + tolerance
                or working_si >= trip_max_si - tolerance
            )
            if warning:
                required = format_quantity_auto(working_si, dimension)
                correction = (
                    f" To clear it, set both cutoff sides outside ±{required} "
                    f"(minimum below -{required}, maximum above +{required}) or lower "
                    "the working compliance."
                )
        except (ConfigurationError, ValueError):
            warning = True

        prefix = "WARNING — no trip headroom. " if warning else ""
        self.safety_boundary_summary.setText(
            f"{prefix}Working {quantity} compliance: {self.compliance.text().strip()} · "
            f"allowed compliance setting: {allowed.min}…{allowed.max} · "
            f"emergency measured-{quantity} cutoff: {trip.min}…{trip.max} "
            f"(forces A+B OFF).{correction}"
        )
        self.safety_boundary_summary.setProperty("safetyWarning", warning)
        self.safety_boundary_summary.style().unpolish(self.safety_boundary_summary)
        self.safety_boundary_summary.style().polish(self.safety_boundary_summary)

    def _apply_source_autorange_policy(self, *_args: object) -> None:
        if self.plan_mode:
            self.source_autorange.setEnabled(False)
            self.source_range.setEnabled(not self.source_autorange.isChecked())
            return
        enabled = self._settings.keithley.safety.channels[self.channel.currentText()].defaults.get("source_autorange", False) is True
        previous = self.source_autorange.blockSignals(True)
        self.source_autorange.setChecked(enabled)
        self.source_autorange.blockSignals(previous)
        self.source_autorange.setEnabled(False)
        self.source_range.setEnabled(not enabled)

    @property
    def advanced_ranges_dialog(self) -> StationDialog:
        if self._advanced_ranges_dialog is None:
            dialog = StationDialog(self)
            # Draft settings must keep the shell's emergency controls usable.
            dialog.setModal(False)
            dialog.setWindowModality(Qt.WindowModality.NonModal)
            dialog.setObjectName("keithleyAdvancedSourceSettings")
            dialog.setWindowTitle(
                f"Keithley Channel {self.channel.currentText()} — advanced source settings"
            )
            dialog.resize(720, 520)
            dialog.titleBar.closeBtn.setProperty("executionReadOnlyNavigation", True)
            dialog.modal_content_layout().addWidget(self._advanced_settings_content)
            self._advanced_settings_content.show()
            self._advanced_ranges_dialog = dialog
        return self._advanced_ranges_dialog

    def _close_advanced_ranges(self) -> None:
        if self._advanced_ranges_dialog is not None:
            self._advanced_ranges_dialog.accept()

    def _toggle_advanced_ranges(self) -> None:
        self.update_advanced_ranges_visibility()
        dialog = self.advanced_ranges_dialog
        if not dialog.isVisible():
            owner = self.window()
            # Resolve the current native owner without moving controls out of
            # the page's ownership tree, which execution interlocks inspect.
            handle = dialog.windowHandle()
            owner_handle = owner.windowHandle()
            if handle is not None and owner_handle is not None and handle.transientParent() is not owner_handle:
                handle.setTransientParent(owner_handle)
            screen = owner.screen()
            if screen is not None:
                available = screen.availableGeometry()
                dialog.resize(
                    min(720, available.width() - 32),
                    min(520, available.height() - 32),
                )
                position = owner.frameGeometry().center() - dialog.rect().center()
                position.setX(max(available.left(), min(position.x(), available.right() - dialog.width() + 1)))
                position.setY(max(available.top(), min(position.y(), available.bottom() - dialog.height() + 1)))
                dialog.move(position)
            dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def set_advanced_ranges_expanded(self, expanded: bool) -> None:
        # Snapshot loading still calls this legacy entry point. Advanced
        # controls remain in the modal and never expand into the main card.
        del expanded
        self._advanced_ranges_expanded = False
        self.update_advanced_ranges_visibility()

    def update_advanced_ranges_visibility(self) -> None:
        if self.plan_mode:
            for widget in self._advanced_range_widgets:
                self.advanced_ranges_form.setRowVisible(widget, True)
            self.coupled_range_note.setText(
                "The measurement range in the source dimension follows the source range. "
                "AUTO ignores the stored manual range. Source autorange follows station safety policy. "
                "Only 2-wire local sense is allowed."
            )
            self._update_ranges_summary()
            return
        mode = self.mode.currentText()
        source_visible = mode != "measure_only"
        self.advanced_ranges_form.setRowVisible(self.source_autorange, source_visible)
        self.advanced_ranges_form.setRowVisible(
            self.source_range_field,
            source_visible and not self.source_autorange.isChecked(),
        )
        self.advanced_ranges_form.setRowVisible(self.measure_voltage_autorange, True)
        self.advanced_ranges_form.setRowVisible(self.measure_voltage_range_field, self.mode.currentText() != "voltage")
        self.advanced_ranges_form.setRowVisible(self.measure_current_autorange, True)
        self.advanced_ranges_form.setRowVisible(self.measure_current_range_field, self.mode.currentText() != "current")
        mode = self.mode.currentText()
        self.coupled_range_note.setVisible(mode != "measure_only")
        self.coupled_range_note.setText(
            f"Measure {'I' if mode == 'current' else 'V'} range comes from source range. "
            "The independent range preference is retained for the other source mode."
        )
        self._update_ranges_summary()

    def add_advanced_power_field(self, field: LimitField) -> None:
        """Move the page-only power guard into the advanced modal."""

        self._advanced_power_field = field
        self.advanced_ranges_form.addRow(
            "Maximum source × compliance power", field
        )
        editor = field.editor
        if hasattr(editor, "textChanged"):
            editor.textChanged.connect(self._update_ranges_summary)
        self._update_ranges_summary()

    def _update_ranges_summary(self) -> None:
        channel = self.channel.currentText()
        self.advanced_ranges_title.setText(
            f"Channel {channel} · advanced source and measurement settings"
        )
        if self._advanced_ranges_dialog is not None:
            self._advanced_ranges_dialog.setWindowTitle(
                f"Keithley Channel {channel} — advanced source settings"
            )
        src_auto = self.source_autorange.isChecked()
        v_auto = self.measure_voltage_autorange.isChecked()
        i_auto = self.measure_current_autorange.isChecked()
        self.advanced_ranges_button.setIcon(FluentIcon.SETTING)
        self.advanced_ranges_button.setText("Advanced source settings…")
        source = "AUTO" if src_auto else self.source_range.text().strip()
        measure_v = "AUTO" if v_auto else self.measure_voltage_range.text().strip()
        measure_i = "AUTO" if i_auto else self.measure_current_range.text().strip()
        power = ""
        if self._advanced_power_field is not None:
            power = f" · power ≤ {self._advanced_power_field.editor.text().strip()}"
        self.advanced_ranges_summary.setText(
            f"Ranges: source {source} · measure V {measure_v} · "
            f"measure I {measure_i}{power}"
        )

    def _update_mode_ui(self, *_args: object) -> None:
        self._apply_source_autorange_policy()
        mode = self.mode.currentText()
        source_visible = mode != "measure_only"
        self.form.setRowVisible(self.level_field, source_visible)
        self.form.setRowVisible(self.compliance_field, source_visible)
        if hasattr(self, "measure_only_note"):
            self.form.setRowVisible(self.measure_only_note, not source_visible)
        self.update_advanced_ranges_visibility()
        if mode == "current":
            self.form.labelForField(self.level_field).setText("Source current")
            self.form.labelForField(self.compliance_field).setText(
                "Voltage limit (compliance)"
            )
            self.advanced_ranges_form.labelForField(self.source_range_field).setText(
                "Current source range"
            )
            self.source_range.set_standard_items(KEITHLEY_CURRENT_RANGES_TEXT)
        elif mode == "voltage":
            self.form.labelForField(self.level_field).setText("Source voltage")
            self.form.labelForField(self.compliance_field).setText(
                "Current limit (compliance)"
            )
            self.advanced_ranges_form.labelForField(self.source_range_field).setText(
                "Voltage source range"
            )
            self.source_range.set_standard_items(KEITHLEY_VOLTAGE_RANGES_TEXT)
        self.refresh_limits()

    def snapshot(self) -> KeithleyConfigurationSnapshot:
        ch = self.channel.currentText()
        sense_mode = "2wire"
        if self._settings and ch in self._settings.keithley.safety.channels:
            sense_mode = self._settings.keithley.safety.channels[ch].sense_mode
        if self.plan_mode:
            sense_mode = self.sense_mode.currentText()
        return KeithleyConfigurationSnapshot(
            channel=ch,
            source_mode=self.mode.currentText(),
            source_level=self.level.text().strip(),
            compliance=self.compliance.text().strip(),
            nplc=self.nplc.text().strip(),
            settling_time=self.settle.text().strip(),
            sense_mode=sense_mode,
            source_autorange=self.source_autorange.isChecked(),
            source_range=self.source_range.text().strip(),
            measure_voltage_autorange=self.measure_voltage_autorange.isChecked(),
            measure_voltage_range=self.measure_voltage_range.text().strip(),
            measure_current_autorange=self.measure_current_autorange.isChecked(),
            measure_current_range=self.measure_current_range.text().strip(),
        )

    def load_snapshot(self, snapshot: KeithleyConfigurationSnapshot) -> None:
        self.channel.blockSignals(True)
        self.mode.blockSignals(True)
        self.channel.setCurrentText(snapshot.channel)
        self.mode.setCurrentText(snapshot.source_mode)
        self.channel.blockSignals(False)
        self.mode.blockSignals(False)
        self.level.setText(snapshot.source_level)
        self.compliance.setText(snapshot.compliance)
        self.nplc.setText(snapshot.nplc)
        self.settle.setText(snapshot.settling_time)
        if self.sense_mode.findText(snapshot.sense_mode) < 0:
            # Preserve invalid authored input visibly so validation can reject
            # it; never silently turn a forbidden recipe into a different one.
            self.sense_mode.addItem(snapshot.sense_mode)
            self.sense_mode.setItemEnabled(self.sense_mode.count() - 1, False)
        self.sense_mode.setCurrentText(snapshot.sense_mode)
        if self.plan_mode:
            self.source_autorange.setChecked(snapshot.source_autorange)
        self._apply_source_autorange_policy()
        self.source_range.setText(
            snapshot.source_range if self.plan_mode else
            ("Select range" if snapshot.source_range == "AUTO" else snapshot.source_range)
        )
        self.measure_voltage_autorange.setChecked(snapshot.measure_voltage_autorange)
        self.measure_voltage_range.setText(snapshot.measure_voltage_range)
        self.measure_current_autorange.setChecked(snapshot.measure_current_autorange)
        self.measure_current_range.setText(snapshot.measure_current_range)
        all_auto = (
            snapshot.source_autorange
            and snapshot.measure_voltage_autorange
            and snapshot.measure_current_autorange
        )
        self.set_advanced_ranges_expanded(not all_auto)
        self._update_mode_ui()

    def set_settings(self, settings: StationSettings) -> None:
        self._settings = settings
        self._apply_source_autorange_policy()
        self.update_advanced_ranges_visibility()
        self.refresh_limits()
        self._update_safety_boundary_summary()


class KeithleyNodeEditorDialog(FluentRecipeDialog):
    """Offline host for the shared Keithley configuration component."""

    hardware_actions_enabled = False

    def __init__(
        self,
        settings: StationSettings,
        parent: QWidget | None = None,
        *,
        snapshot: KeithleyConfigurationSnapshot | None = None,
        snapshot_resolver: object | None = None,
        full_configuration: bool = False,
        programmed_fields: set[str] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setProperty("stationSurface", "page")
        self._settings = settings
        self._snapshot_resolver = snapshot_resolver
        self._full_configuration = full_configuration
        self._programmed_fields = programmed_fields
        self._selection_snapshots: dict[
            tuple[str, str], KeithleyConfigurationSnapshot
        ] = {}
        self._loaded_segments_by_parameter: dict[
            str, list[dict[str, object]]
        ] = {}
        self.setWindowTitle("Keithley 2600 — configure sweep node")
        self.resize(1120, 720)
        surface = self.use_modal_shell_content().surface
        layout = self.modal_content_layout(spacing=10)
        heading = BodyLabel("Keithley 2600")
        heading.setObjectName("recipePageTitle")
        layout.addWidget(heading)
        self.change_summary = StrongBodyLabel("Reviewing configuration…", surface)
        self.change_summary.setObjectName("configurationChangeSummary")
        self.change_summary.setWordWrap(True)
        layout.addWidget(self.change_summary)
        self.comparison_note = CaptionLabel(
            "Comparison with device-page settings at opening (not a fresh hardware readback). "
            "Green: same; orange: changes; grey: not programmed or unknown."
        )
        self.comparison_note.setWordWrap(True)
        layout.addWidget(self.comparison_note)
        self.comparison = ConfigurationComparison(surface)
        self.comparison.summary_changed.connect(self.change_summary.setText)
        layout.addWidget(self.comparison)
        self.configuration_panel = KeithleyConfigurationPanel(
            settings, self, plan_mode=True
        )
        workspace = QSplitter(Qt.Orientation.Horizontal, surface)
        self.workspace = workspace
        workspace.setChildrenCollapsible(False)
        configuration_scroll = ScrollArea()
        configuration_scroll.setWidgetResizable(True)
        configuration_scroll.setFrameShape(QFrame.Shape.NoFrame)
        configuration_scroll.setWidget(self.configuration_panel)
        workspace.addWidget(configuration_scroll)
        self.channel = self.configuration_panel.channel
        self.mode = self.configuration_panel.mode
        self.level = self.configuration_panel.level
        self.compliance = self.configuration_panel.compliance
        self.nplc = self.configuration_panel.nplc
        self.settle = self.configuration_panel.settle
        parameter_card = CardWidget(surface)
        parameter_card.setObjectName("recipeEditorParameters")
        parameter_layout = QGridLayout(parameter_card)
        parameter_layout.setContentsMargins(10, 10, 10, 10)
        parameter_layout.setColumnStretch(0, 1)
        parameter_layout.setColumnStretch(1, 1)
        selection_title = BodyLabel("Select what this node controls")
        selection_title.setObjectName("sectionTitle")
        parameter_layout.addWidget(selection_title, 0, 0, 1, 2)
        parameter_layout.addWidget(BodyLabel("Parameter"), 1, 0)
        parameter_layout.addWidget(BodyLabel("Action"), 1, 1)
        self.parameter_selectors: dict[str, ComboBox] = {}
        mode_label = BodyLabel("Source mode")
        parameter_layout.addWidget(mode_label, 2, 0)
        self.source_mode_action = ComboBox(parameter_card)
        self.source_mode_action.addItem(
            "Set" if full_configuration else "Require same mode",
            userData="set" if full_configuration else "unchanged",
        )
        self.source_mode_action.setEnabled(False)
        parameter_layout.addWidget(self.source_mode_action, 2, 1)
        definitions = (
            ("Source current", "source.level", True),
            ("Compliance", "source.compliance", True),
            ("NPLC", "measurement.nplc", False),
            ("Settling time", "measurement.settling_time", True),
            ("Sense mode", "measurement.sense_mode", False),
            ("Source range", "source.range", False),
            ("Voltage measurement range", "measurement.voltage_range", False),
            ("Current measurement range", "measurement.current_range", False),
        )
        self.parameter_labels: dict[str, BodyLabel] = {}
        for row, (label, parameter_id, sweepable) in enumerate(definitions, start=3):
            parameter_label = BodyLabel(label)
            parameter_label.setWordWrap(True)
            parameter_layout.addWidget(parameter_label, row, 0)
            self.parameter_labels[parameter_id] = parameter_label
            selector = ComboBox(parameter_card)
            selector.setProperty("parameterId", parameter_id)
            selector.addItem("Unchanged", userData="unchanged")
            selector.addItem("Set", userData="set")
            if sweepable:
                selector.addItem("Sweep — ROI required", userData="sweep")
            parameter_layout.addWidget(selector, row, 1)
            self.parameter_selectors[parameter_id] = selector
        output_row = 3 + len(definitions)
        parameter_layout.addWidget(BodyLabel("Output state"), output_row, 0)
        self.output_policy = ComboBox(parameter_card)
        self.output_policy.addItem(
            "Do not enable OUTPUT", userData="unchanged"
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
        parameter_layout.addWidget(self.output_policy, output_row, 1)
        self.open_roi_button = PrimaryPushButton("Go to ROI…", parameter_card)
        self.open_roi_button.setEnabled(False)
        self.open_roi_button.setToolTip(
            "Open the interval and point editor for the single parameter marked Sweep."
        )
        parameter_layout.addWidget(self.open_roi_button, output_row + 1, 0, 1, 2)
        self.roi_status = BodyLabel(
            "Mark one parameter as Sweep to define an ROI."
        )
        self.roi_status.setObjectName("muted")
        self.roi_status.setWordWrap(True)
        parameter_layout.addWidget(self.roi_status, output_row + 2, 0, 1, 2)
        parameter_note = BodyLabel(
            "Full configuration: every listed field is programmed with OUTPUT OFF."
            if full_configuration else
            "Only Set / Sweep fields are programmed. Unchanged preserves the execution-time "
            "value, including changes from earlier recipe nodes. Range actions also program "
            "their autorange switch. Configuration requires OUTPUT OFF unless continuing "
            "a previously confirmed live sweep. Editing is offline."
        )
        parameter_note.setObjectName("muted")
        parameter_note.setWordWrap(True)
        parameter_layout.addWidget(parameter_note, output_row + 3, 0, 1, 2)
        parameter_scroll = ScrollArea()
        parameter_scroll.setWidgetResizable(True)
        parameter_scroll.setFrameShape(QFrame.Shape.NoFrame)
        parameter_scroll.setWidget(parameter_card)
        for selector in (*self.parameter_selectors.values(), self.source_mode_action, self.output_policy):
            selector.setMinimumWidth(0)
            selector.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            selector.currentTextChanged.connect(selector.setToolTip)
            selector.setToolTip(selector.currentText())
        workspace.addWidget(parameter_scroll)
        if full_configuration:
            parameter_scroll.hide()
            self.comparison_note.setText(
                "Authored targets are checked against hardware; only differences are programmed with OUTPUT OFF. "
                "Editing an omitted field adds it explicitly. Compared with device-page settings "
                "at opening, not fresh hardware readback. Green: same; orange: changes; grey: preserved / unknown."
            )
        workspace.setStretchFactor(0, 3)
        workspace.setStretchFactor(1, 2)
        workspace.setSizes([550, 500])
        layout.addWidget(workspace, 1)
        footer = QHBoxLayout()
        footer.addStretch(1)
        self.cancel_button = PushButton("Cancel", surface)
        self.validate_button = PushButton("Validate", surface)
        self.apply_button = PrimaryPushButton("Apply selected actions", surface)
        footer.addWidget(self.cancel_button)
        footer.addWidget(self.validate_button)
        footer.addWidget(self.apply_button)
        layout.addLayout(footer)
        self.apply_button.clicked.connect(self.accept)
        self.cancel_button.clicked.connect(self.reject)
        self.validate_button.clicked.connect(self._validate)
        self.channel.currentTextChanged.connect(self._selection_changed)
        self.mode.currentTextChanged.connect(self._selection_changed)
        self.open_roi_button.clicked.connect(self._open_selected_roi)
        for selector in self.parameter_selectors.values():
            selector.currentIndexChanged.connect(self._update_roi_button)
        if snapshot is not None:
            self.configuration_panel.load_snapshot(snapshot)
            self._selection_snapshots[(snapshot.channel, snapshot.source_mode)] = snapshot
        self._active_selection = (self.channel.currentText(), self.mode.currentText())
        self._source_mode_changed()
        self._update_roi_button()
        self._comparison_baselines: dict[str, KeithleyConfigurationSnapshot | None] = {}
        self._initial_snapshot = self.configuration_snapshot()
        if full_configuration:
            for selector in self.parameter_selectors.values():
                selector.setCurrentIndex(selector.findData("set"))
                selector.setEnabled(False)
            self.output_policy.setEnabled(False)
            self.output_policy.setToolTip("Configuration runs with OUTPUT OFF; enabling is a separate node.")
        panel = self.configuration_panel
        for editor in (self.level, self.compliance, self.nplc, self.settle,
                       panel.source_range, panel.measure_voltage_range, panel.measure_current_range):
            editor.textChanged.connect(self._refresh_comparison)
        for editor in (self.channel, self.mode, panel.sense_mode, self.output_policy,
                       *self.parameter_selectors.values()):
            editor.currentIndexChanged.connect(self._refresh_comparison)
        for editor in (panel.source_autorange, panel.measure_voltage_autorange, panel.measure_current_autorange):
            editor.toggled.connect(self._refresh_comparison)
        self._refresh_comparison()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if hasattr(self, "comparison"):
            narrow = self.width() < 900
            self.comparison.setMinimumHeight(140 if narrow else 180)
            self.comparison.setMaximumHeight(160 if narrow else 250)

    def set_recipe_context(self, resolver, device_values=None) -> None:
        """Compare saved targets with the corresponding device tab settings."""
        self._recipe_context_resolver = resolver
        self.comparison.set_recipe_context(resolver, device_values)
        self.comparison_note.setText(
            "Compare the saved sweep targets with the current settings in the matching Keithley "
            "channel tab. Recipe context also shows values changed by earlier blocks. "
            "Preserved fields are not programmed by this block. This comparison does not read the instrument."
        )
        self._recipe_comparison_note = self.comparison_note.text()
        self._load_recipe_preserved_fields()
        if not self._full_configuration:
            for selector in self.parameter_selectors.values():
                selector.currentIndexChanged.connect(self._refresh_recipe_field_visibility)
            self._refresh_recipe_field_visibility()
        self._refresh_comparison()

    def _load_recipe_preserved_fields(self) -> None:
        panel = self.configuration_panel
        editors = {"source_level": panel.level, "compliance": panel.compliance,
                   "nplc": panel.nplc, "settling_time": panel.settle,
                   "source_range": panel.source_range, "source_autorange": panel.source_autorange,
                   "measure_voltage_range": panel.measure_voltage_range,
                   "measure_voltage_autorange": panel.measure_voltage_autorange,
                   "measure_current_range": panel.measure_current_range,
                   "measure_current_autorange": panel.measure_current_autorange,
                   "sense_mode": panel.sense_mode}
        rebased = {}
        for row in tuple(self.comparison.rows):
            if (row.action != "Preserve" or row.key not in editors or row.planned is None
                    or row.planned in ("Keep existing value", "Depends on earlier execution")):
                continue
            editor = editors[row.key]
            if isinstance(row.planned, bool):
                editor.setChecked(row.planned)
            elif row.key == "sense_mode":
                editor.setCurrentText(str(row.planned))
            else:
                editor.setText(str(row.planned))
            if self._full_configuration:
                rebased[row.key] = getattr(self.configuration_snapshot(), row.key)
        if rebased:
            # Showing an inherited/tab value must not turn omission into a write.
            self._initial_snapshot = replace(self._initial_snapshot, **rebased)

    def _refresh_recipe_field_visibility(self, *_args) -> None:
        """Inactive drafts are not controls for the effective execution value."""
        if self._full_configuration:
            return
        panel = self.configuration_panel
        fields = {
            "source.level": (panel.form, (panel.level_field,)),
            "source.compliance": (panel.form, (panel.compliance_field,)),
            "measurement.nplc": (panel.form, (panel.nplc_field,)),
            "measurement.settling_time": (panel.form, (panel.settle.parentWidget(),)),
            "measurement.sense_mode": (panel.form, (panel.sense_mode,)),
            "source.range": (panel.advanced_ranges_form, (panel.source_autorange, panel.source_range_field)),
            "measurement.voltage_range": (panel.advanced_ranges_form, (panel.measure_voltage_autorange, panel.measure_voltage_range_field)),
            "measurement.current_range": (panel.advanced_ranges_form, (panel.measure_current_autorange, panel.measure_current_range_field)),
        }
        for parameter, (form, widgets) in fields.items():
            active = self.parameter_selectors[parameter].currentData() != "unchanged"
            for widget in widgets:
                form.setRowVisible(widget, True)
                widget.setEnabled(active)
        panel.source_autorange.setEnabled(False)

    def _refresh_comparison(self, *_args: object) -> None:
        if not hasattr(self, "_comparison_baselines"):
            return
        planned = self.configuration_snapshot()
        self.apply_button.setEnabled(planned.sense_mode == "2wire")
        self.apply_button.setToolTip(
            "" if planned.sense_mode == "2wire" else
            "Blocked: 4-wire / remote sense is prohibited. Select 2wire explicitly."
        )
        channel = planned.channel
        if channel not in self._comparison_baselines:
            baseline = None
            if callable(self._snapshot_resolver):
                try:
                    try:
                        baseline = self._snapshot_resolver(channel)
                    except TypeError:
                        baseline = self._snapshot_resolver(channel, planned.source_mode)
                except Exception:
                    baseline = None
            if not isinstance(baseline, KeithleyConfigurationSnapshot):
                baseline = None
            self._comparison_baselines[channel] = baseline
        baseline = self._comparison_baselines[channel]
        fields = (
            ("source_mode", "Source mode", None),
            ("source_level", "Source level", "source.level"),
            ("compliance", "Compliance", "source.compliance"),
            ("nplc", "NPLC", "measurement.nplc"),
            ("settling_time", "Settling time (PyLab)", "measurement.settling_time"),
            ("sense_mode", "Sense mode", "measurement.sense_mode"),
            ("source_autorange", "Source autorange", "source.range"),
            ("source_range", "Source range", "source.range"),
            ("measure_voltage_autorange", "Measure V autorange", "measurement.voltage_range"),
            ("measure_voltage_range", "Measure V range", "measurement.voltage_range"),
            ("measure_current_autorange", "Measure I autorange", "measurement.current_range"),
            ("measure_current_range", "Measure I range", "measurement.current_range"),
        )
        rows = []
        for field, label, parameter in fields:
            action = "Preserve"
            if self._full_configuration:
                if field in self.programmed_configuration_fields():
                    action = "Set"
            elif field == "source_mode":
                action = "Require"
            if not self._full_configuration and parameter:
                action = {"set": "Set", "sweep": "Sweep", "unchanged": "Preserve"}[
                    str(self.parameter_selectors[parameter].currentData())
                ]
            value = getattr(planned, field)
            if field.endswith("_range") and getattr(planned, field.replace("_range", "_autorange")):
                value = "AUTO"
            current = getattr(baseline, field) if baseline is not None else None
            if baseline is not None and field.endswith("_range") and getattr(baseline, field.replace("_range", "_autorange")):
                current = "AUTO"
            if field == "settling_time" and action == "Set":
                action = "Timing"
            rows.append(ConfigurationComparisonRow(field, label, current, value, action))
        if hasattr(self, "_recipe_context_resolver") and planned.source_mode in {"current", "voltage"}:
            range_row = next(row for row in rows if row.key == "source_range")
            mode_row = next(row for row in rows if row.key == "source_mode")
            coupled = {f"measure_{planned.source_mode}_range"}
            if (range_row.action in {"Set", "Sweep"} or mode_row.action == "Set"
                    or any(row.key in coupled and row.action == "Set" for row in rows)):
                rows = [replace(row, note="Retained measurement-range preference; see the effective range below.")
                        if row.key in coupled else row for row in rows]
                rows.append(ConfigurationComparisonRow(
                    f"effective_measure_{planned.source_mode}_range",
                    f"Effective measure {'I' if planned.source_mode == 'current' else 'V'} range",
                    None, range_row.planned, "Derived",
                    note="The effective numeric measurement range follows the source range; the saved preference is listed separately.",
                ))
        policy = self.output_policy.currentData()
        selected = any(selector.currentData() != "unchanged" for selector in self.parameter_selectors.values())
        output = self.output_policy.currentText()
        if self._full_configuration or (policy == "unchanged" and selected):
            output = "OFF for configuration"
        elif policy == "unchanged":
            output = "Preserve OUTPUT (no selected writes)"
        rows.append(ConfigurationComparisonRow(
            "output", "OUTPUT", None,
            output,
            "Output policy",
        ))
        self.comparison.set_rows(rows)
        if hasattr(self, "_recipe_comparison_note"):
            source_range = next(row for row in self.comparison.rows if row.key == "source_range")
            self.comparison_note.setText(
                f"Channel {planned.channel} · source range: {source_range.planned} "
                f"({source_range.action}; {source_range.source}).\n"
                + self._recipe_comparison_note
            )

    def programmed_configuration_fields(self) -> set[str]:
        """Do not turn omitted recipe values into writes merely by opening Apply."""
        planned = self.configuration_snapshot()
        if self._programmed_fields is None:
            return set(planned.__dataclass_fields__)
        fields = set(self._programmed_fields)
        for field in planned.__dataclass_fields__:
            if not equivalent_setting(getattr(planned, field), getattr(self._initial_snapshot, field)):
                fields.add(field)
        if "source_range" in fields:
            fields.add("source_autorange")
        return fields

    def configuration_snapshot(self) -> KeithleyConfigurationSnapshot:
        return self.configuration_panel.snapshot()

    def planned_parameter_actions(self) -> list[dict[str, object]]:
        snapshot = self.configuration_snapshot()
        value_by_parameter = {
            "source.level": snapshot.source_level,
            "source.compliance": snapshot.compliance,
            "measurement.nplc": snapshot.nplc,
            "measurement.settling_time": snapshot.settling_time,
            "measurement.sense_mode": snapshot.sense_mode,
            "source.range": "AUTO" if snapshot.source_autorange else snapshot.source_range,
            "measurement.voltage_range": "AUTO" if snapshot.measure_voltage_autorange else snapshot.measure_voltage_range,
            "measurement.current_range": "AUTO" if snapshot.measure_current_autorange else snapshot.measure_current_range,
        }
        actions: list[dict[str, object]] = [
            {
                "parameter_id": parameter_id,
                "mode": str(selector.currentData()),
                "value": value_by_parameter[parameter_id],
            }
            for parameter_id, selector in self.parameter_selectors.items()
            if selector.currentData() != "unchanged"
        ]
        for action in actions:
            parameter_id = str(action["parameter_id"])
            if (
                action["mode"] == "sweep"
                and parameter_id in self._loaded_segments_by_parameter
            ):
                action["segments"] = self._loaded_segments_by_parameter[parameter_id]
        return actions

    def selected_output_policy(self) -> str:
        return str(self.output_policy.currentData())

    def _sweep_parameter_ids(self) -> list[str]:
        return [
            parameter_id
            for parameter_id, selector in self.parameter_selectors.items()
            if selector.currentData() == "sweep"
        ]

    def _update_roi_button(self, *_args: object) -> None:
        sweep_ids = self._sweep_parameter_ids()
        self.open_roi_button.setEnabled(len(sweep_ids) == 1)
        if len(sweep_ids) > 1:
            self.roi_status.setText(
                "Select exactly one Sweep axis in this node."
            )
            return
        if not sweep_ids:
            self.roi_status.setText(
                "Mark one parameter as Sweep to define an ROI."
            )
            return
        parameter_id = sweep_ids[0]
        segments = self._loaded_segments_by_parameter.get(parameter_id)
        self.roi_status.setText(
            f"ROI saved: {len(segments)} segment(s)."
            if segments
            else "No ROI has been defined yet."
        )

    def _store_roi_segments(
        self,
        parameter_id: str,
        segments: list[dict[str, object]],
    ) -> None:
        self._loaded_segments_by_parameter[parameter_id] = [
            dict(segment) for segment in segments
        ]
        self._update_roi_button()

    def _open_selected_roi(self) -> None:
        # The generic ROI dialog is still being migrated out of RecipePage.
        # This delayed import avoids a module-level cycle during compatibility.
        from app.ui.recipes.sweep_editor import SweepGeneratorDialog

        sweep_ids = self._sweep_parameter_ids()
        if len(sweep_ids) != 1:
            self._update_roi_button()
            return
        parameter_id = sweep_ids[0]
        snapshot = self.configuration_snapshot()
        definition = _keithley_roi_definition(snapshot, parameter_id)
        roi_dialog = SweepGeneratorDialog(
            definition,
            self,
            initial_segments=self._loaded_segments_by_parameter.get(parameter_id),
        )
        roi_dialog.setWindowTitle(
            f"Keithley {snapshot.channel} — ROI · {definition['label']}"
        )
        if roi_dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self._store_roi_segments(parameter_id, roi_dialog.segment_data())

    def load_plan_actions(
        self,
        actions: list[dict[str, object]],
        output_policy: str,
    ) -> None:
        fields = {
            "source.level": "source_level",
            "source.compliance": "compliance",
            "measurement.nplc": "nplc",
            "measurement.settling_time": "settling_time",
            "measurement.sense_mode": "sense_mode",
            "source.range": "source_range",
            "measurement.voltage_range": "measure_voltage_range",
            "measurement.current_range": "measure_current_range",
        }
        updates = {}
        for action in actions:
            parameter_id = str(action.get("parameter_id", ""))
            if action.get("mode") not in {"set", "sweep"} or "value" not in action:
                continue
            field = fields.get(parameter_id)
            if field is not None:
                updates[field] = str(action["value"])
                if field in {"source_range", "measure_voltage_range", "measure_current_range"}:
                    updates[field.replace("_range", "_autorange")] = (
                        str(action["value"]).strip().upper() == "AUTO"
                    )
        if updates:
            self.configuration_panel.load_snapshot(
                replace(self.configuration_snapshot(), **updates)
            )
        self._loaded_segments_by_parameter.clear()
        for selector in self.parameter_selectors.values():
            selector.setCurrentIndex(selector.findData("unchanged"))
        for action in actions:
            selector = self.parameter_selectors.get(str(action.get("parameter_id", "")))
            if selector is None:
                continue
            index = selector.findData(str(action.get("mode", "unchanged")))
            if index >= 0:
                selector.setCurrentIndex(index)
            segments = action.get("segments")
            if isinstance(segments, list):
                self._loaded_segments_by_parameter[str(action.get("parameter_id", ""))] = [
                    dict(segment) for segment in segments if isinstance(segment, dict)
                ]
        output_index = self.output_policy.findData(output_policy)
        if output_index >= 0:
            self.output_policy.setCurrentIndex(output_index)
        self._update_roi_button()

    def _source_mode_changed(self, *_args: object) -> None:
        mode = self.mode.currentText()
        measure_only = mode == "measure_only"
        self.parameter_labels["source.level"].setText(
            "Source current" if mode == "current" else "Source voltage"
        )
        self.parameter_labels["source.compliance"].setText(
            "Voltage limit (compliance)"
            if mode == "current"
            else "Current limit (compliance)"
        )
        for parameter_id in ("source.level", "source.compliance", "source.range"):
            selector = self.parameter_selectors[parameter_id]
            selector.setEnabled(not measure_only)
            if measure_only:
                selector.setCurrentIndex(0)

    def _selection_changed(self, *_args: object) -> None:
        if not hasattr(self, "_active_selection"):
            return
        previous_channel, previous_mode = self._active_selection
        previous = replace(
            self.configuration_panel.snapshot(),
            channel=previous_channel,
            source_mode=previous_mode,
        )
        self._selection_snapshots[self._active_selection] = previous
        selection = (self.channel.currentText(), self.mode.currentText())
        snapshot = self._selection_snapshots.get(selection)
        if snapshot is None and callable(self._snapshot_resolver):
            candidate = self._snapshot_resolver(*selection)
            if isinstance(candidate, KeithleyConfigurationSnapshot):
                snapshot = candidate
        if snapshot is None:
            defaults = self._settings.keithley.safety.channels[selection[0]].defaults
            if selection[1] == "current":
                level = str(defaults.get("source_current", "0 A"))
                compliance = str(defaults.get("voltage_compliance", "0 V"))
            elif selection[1] == "voltage":
                level = str(defaults.get("source_voltage", "0 V"))
                compliance = str(defaults.get("current_compliance", "0 A"))
            else:
                level, compliance = "0 V", "0 A"
            snapshot = replace(
                previous,
                channel=selection[0],
                source_mode=selection[1],
                source_level=level,
                compliance=compliance,
                source_autorange=defaults.get("source_autorange", False) is True,
                source_range=str(defaults.get("source_range", "Select range")),
            )
        self._active_selection = selection
        self.configuration_panel.load_snapshot(snapshot)
        self._source_mode_changed()
        if hasattr(self, "_recipe_context_resolver"):
            self._load_recipe_preserved_fields()
            self._refresh_recipe_field_visibility()
            self._refresh_comparison()

    def _validate(self) -> bool:
        snapshot = self.configuration_snapshot()
        mode = snapshot.source_mode
        level_dimension = DIMENSION_CURRENT if mode == "current" else DIMENSION_VOLTAGE
        compliance_dimension = (
            DIMENSION_VOLTAGE if mode == "current" else DIMENSION_CURRENT
        )
        try:
            request = KeithleySourceRequest(
                channel=snapshot.channel,  # type: ignore[arg-type]
                mode=mode,  # type: ignore[arg-type]
                level_si=(
                    0.0
                    if mode == "measure_only"
                    else parse_quantity(snapshot.source_level, level_dimension).si_value
                ),
                compliance_si=(
                    0.0
                    if mode == "measure_only"
                    else parse_quantity(snapshot.compliance, compliance_dimension).si_value
                ),
                nplc=float(snapshot.nplc.replace(",", ".")),
                settle_time_s=parse_quantity(
                    snapshot.settling_time, DIMENSION_TIME
                ).si_value,
                sense_mode=snapshot.sense_mode,  # type: ignore[arg-type]
                source_autorange=False if mode == "measure_only" else snapshot.source_autorange,
                source_range_si=None if mode == "measure_only" or snapshot.source_autorange else KeithleyPage._manual_range(
                    snapshot.source_range, level_dimension, snapshot.source_autorange
                ),
                measure_voltage_autorange=snapshot.measure_voltage_autorange,
                measure_voltage_range_si=KeithleyPage._manual_range(
                    snapshot.measure_voltage_range,
                    DIMENSION_VOLTAGE,
                    snapshot.measure_voltage_autorange,
                ),
                measure_current_autorange=snapshot.measure_current_autorange,
                measure_current_range_si=KeithleyPage._manual_range(
                    snapshot.measure_current_range,
                    DIMENSION_CURRENT,
                    snapshot.measure_current_autorange,
                ),
            )
            validate_keithley_source(
                self._settings.keithley.safety.channels[snapshot.channel], request
            )
        except Exception as exc:
            QMessageBox.warning(self, "Keithley configuration", str(exc))
            return False
        return True

    def accept(self) -> None:
        if (
            sum(
                action.get("mode") == "sweep"
                for action in self.planned_parameter_actions()
            )
            > 1
        ):
            QMessageBox.warning(
                self,
                "Keithley node",
                "One device node can define only one sweep axis. "
                "Nest another Keithley node to create the next loop.",
            )
            return
        if (
            not self.planned_parameter_actions()
            and self.selected_output_policy() == "unchanged"
        ):
            QMessageBox.information(
                self,
                "Keithley node",
                "Select Set or Sweep for at least one parameter, or choose an OUTPUT action.",
            )
            return
        if self._validate():
            super().accept()


class _KeithleyReadbackDialog(StationDialog):
    """Modeless, read-only comparison of both Keithley channel configurations."""

    assign_requested = Signal(str, str)

    def __init__(
        self,
        readback: KeithleyConfigurationReadback,
        configured: dict[str, KeithleyConfigurationSnapshot],
        parent: QWidget,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("keithleyReadbackDialog")
        self.setWindowTitle("Keithley 2600 — settings read from device")
        # This is a read-only floating comparison surface.  It must not create
        # an application-modal event loop: Quick Controls and other live
        # windows remain valid operator surfaces while the snapshot is open.
        self.setModal(False)
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setMinimumSize(QSize(980, 620))
        self.setSizeGripEnabled(True)
        screen = QApplication.primaryScreen()
        if screen is None:
            self.resize(QSize(1180, 760))
        else:
            available = screen.availableGeometry()
            self.resize(
                min(1180, max(980, available.width() - 48)),
                min(760, max(620, available.height() - 48)),
            )
        surface = self.use_modal_shell_content().surface
        layout = self.modal_content_layout(spacing=10)
        # The shared modal shell owns the outer content margins.
        layout.setSpacing(8)

        title = StrongBodyLabel("Hardware configuration snapshot", surface)
        title.setObjectName("pageTitle")
        layout.addWidget(title)
        note = BodyLabel(
            "Read-only TSP queries were used for both channels. No setting or OUTPUT "
            "state was changed. The All parameters tab shows the complete device "
            "snapshot; the Set by PyLab tab contains the form-controlled subset. "
            "The form's Settling time is an "
            "application wait, while the hardware exposes separate source/measure "
            "delays and a measure-delay factor.",
            surface,
        )
        note.setWordWrap(True)
        layout.addWidget(note)

        output_on = any(channel.output_enabled for channel in readback.channels)
        output_status = StrongBodyLabel(
            "Warning: at least one hardware OUTPUT is ON."
            if output_on
            else "Hardware readback: OUTPUT A OFF · OUTPUT B OFF",
            self,
        )
        output_status.setObjectName(
            "keithleyReadbackOutputOn" if output_on else "sectionTitle"
        )
        output_status.setParent(surface)
        layout.addWidget(output_status)

        range_title = StrongBodyLabel("Source range vs measurement range", surface)
        range_title.setObjectName("sectionTitle")
        layout.addWidget(range_title)
        self.range_guidance = BodyLabel(
            "Source autorange defaults to OFF and can be enabled only in Settings. "
            "When enabled, the SMU chooses the range used to generate the "
            "selected source (I or V). Active source range is the range currently "
            "reported by the device; with autorange ON it may change as the source "
            "level changes. These are not measurement ranges. They can indirectly "
            "affect a result through source resolution, accuracy, range changes, "
            "and settling. For the same source and measurement function, the device "
            "may couple the ranges; the active measure rows show the actual "
            "measurement range. Separate Measure V/I autorange controls apply "
            "when the functions differ.",
            self,
        )
        self.range_guidance.setObjectName("muted")
        self.range_guidance.setAccessibleName(
            "Explanation of source autorange and active source range"
        )
        self.range_guidance.setParent(surface)
        self.range_guidance.setWordWrap(True)
        layout.addWidget(self.range_guidance)

        values = {
            channel.channel: self._channel_values(channel)
            for channel in readback.channels
        }
        expected = {
            channel: self._snapshot_values(snapshot)
            for channel, snapshot in configured.items()
        }
        rows = (
            "OUTPUT state",
            "OUTPUT OFF mode",
            "Source mode",
            "Source level",
            "Compliance limit",
            "Source autorange",
            "Active source range",
            "Sense mode",
            "NPLC",
            "Hardware source delay",
            "Hardware measure delay",
            "Measure delay factor",
            "Measure V autorange",
            "Active measure V range",
            "Measure I autorange",
            "Active measure I range",
        )
        # The complete hardware snapshot and the form-controlled subset use
        # the same table renderer.  Keeping both views in one dialog makes the
        # distinction explicit without dropping read-only device diagnostics.
        pylab_rows = tuple(
            parameter
            for parameter in rows
            if any(parameter in channel_expected for channel_expected in expected.values())
        )
        pylab_rows += tuple(
            parameter
            for parameter in ("Settling time",)
            if any(parameter in channel_expected for channel_expected in expected.values())
        )
        self._status_cells: dict[
            tuple[str, str], list[QTableWidgetItem]
        ] = {}
        self.tabs = FluentTabView(surface)
        self.tabs.setObjectName("keithleyReadbackTabs")
        self.tabs.setAccessibleName("Keithley hardware readback views")

        all_parameters_page = QWidget()
        all_parameters_layout = QVBoxLayout(all_parameters_page)
        all_parameters_layout.setContentsMargins(0, 0, 0, 0)
        self.table = self._build_readback_table(
            rows=rows,
            values=values,
            expected=expected,
            parent=all_parameters_page,
            object_name="keithleyReadbackTable",
        )
        all_parameters_layout.addWidget(self.table)
        all_parameters_index = self.tabs.addTab(
            all_parameters_page, "All parameters"
        )
        self.tabs.setTabToolTip(
            all_parameters_index,
            "Complete read-only snapshot returned by the Keithley channels.",
        )

        pylab_page = QWidget()
        pylab_layout = QVBoxLayout(pylab_page)
        pylab_layout.setContentsMargins(0, 0, 0, 0)
        self.pylab_table = self._build_readback_table(
            rows=pylab_rows,
            values=values,
            expected=expected,
            parent=pylab_page,
            object_name="keithleyPylabReadbackTable",
        )
        pylab_layout.addWidget(self.pylab_table)
        pylab_index = self.tabs.addTab(pylab_page, "Set by PyLab")
        self.tabs.setTabToolTip(
            pylab_index,
            "Only parameters represented and controlled by the PyLab form.",
        )
        layout.addWidget(self.tabs, 1)

        self.comparison_legend = CaptionLabel(
            "MATCH = hardware equals form · Form: ... = value currently in the form",
            self,
        )
        self.comparison_legend.setObjectName("muted")
        self.comparison_legend.setParent(surface)
        self.comparison_legend.setWordWrap(True)
        self.comparison_legend.setAccessibleName("Readback comparison legend")
        layout.addWidget(self.comparison_legend)

        footer = QHBoxLayout()
        self.assign_all_button = PrimaryPushButton(
            "Use all compatible values", surface
        )
        self.assign_all_button.setAccessibleName(
            "Use all compatible hardware values in the form"
        )
        self.assign_all_button.setParent(surface)
        self.assign_all_button.setToolTip(
            "Copy all configurable A/B values to the form. Safety limits and OUTPUT "
            "states are not changed."
        )
        self.assign_all_button.clicked.connect(self._assign_all)
        footer.addWidget(self.assign_all_button)
        footer.addStretch(1)
        self.close_button = PushButton("Close", surface)
        self.close_button.setAccessibleName("Close Keithley hardware readback")
        self.close_button.clicked.connect(self.accept)
        footer.addWidget(self.close_button)
        layout.addLayout(footer)

        self.table.setFocus()

    def _build_readback_table(
        self,
        *,
        rows: tuple[str, ...],
        values: dict[str, dict[str, str]],
        expected: dict[str, dict[str, str]],
        parent: QWidget,
        object_name: str,
    ) -> TableWidget:
        table = TableWidget(parent)
        table.setObjectName(object_name)
        table.setAccessibleName(
            "Keithley hardware settings read from channels A and B"
        )
        table.setColumnCount(7)
        table.setHorizontalHeaderLabels(
            [
                "Parameter",
                "Hardware value\nChannel A",
                "Form comparison\nChannel A",
                "Action\nChannel A",
                "Hardware value\nChannel B",
                "Form comparison\nChannel B",
                "Action\nChannel B",
            ]
        )
        table.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        table.setMinimumHeight(320)
        table.setWordWrap(False)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setAlternatingRowColors(True)
        table.verticalHeader().setVisible(False)
        table.setRowCount(len(rows))
        for row, parameter in enumerate(rows):
            table.setItem(row, 0, QTableWidgetItem(parameter))
            for channel, value_column, status_column, button_column in (
                ("A", 1, 2, 3),
                ("B", 4, 5, 6),
            ):
                value = values[channel][parameter]
                matches = self._values_match(
                    parameter, values[channel], expected[channel]
                )
                value_item = QTableWidgetItem(value)
                configured_value = expected[channel].get(parameter)
                status_item = QTableWidgetItem(
                    self._comparison_text(matches, configured_value)
                )
                colour = (
                    self.palette().color(QPalette.ColorRole.PlaceholderText)
                    if parameter in READBACK_DISPLAY_ONLY_PARAMETERS
                    else QColor("#168a45" if matches else "#c43b3b")
                )
                value_item.setForeground(colour)
                status_item.setForeground(colour)
                value_item.setToolTip(
                    (
                        "PyLab application value; this parameter is not returned by "
                        "the Keithley hardware."
                        if parameter in PYLAB_APPLICATION_ONLY_PARAMETERS
                        else f"Read-only value returned by Keithley channel {channel}."
                    )
                )
                status_item.setToolTip(
                    "Hardware value matches the current form configuration."
                    if matches
                    else (
                        f"Current form value: {configured_value}"
                        if configured_value
                        else "This parameter is not controlled by the form."
                    )
                )
                table.setItem(row, value_column, value_item)
                table.setItem(row, status_column, status_item)
                self._status_cells.setdefault((channel, parameter), []).append(
                    status_item
                )
                if (
                    parameter in {"OUTPUT state", "OUTPUT OFF mode"}
                    or parameter in READBACK_DISPLAY_ONLY_PARAMETERS
                ):
                    action_item = QTableWidgetItem("—")
                    action_item.setForeground(
                        self.palette().color(QPalette.ColorRole.Mid)
                    )
                    action_item.setToolTip(
                        (
                            "Settling time belongs to the PyLab application and is not "
                            "stored or read from the Keithley."
                            if parameter in PYLAB_APPLICATION_ONLY_PARAMETERS
                            else (
                                "Hardware timing is read-only in this dialog; the form's "
                                "Settling time is an application-level wait."
                            )
                            if parameter in HARDWARE_TIMING_READBACK_PARAMETERS
                            else f"{parameter} is safety-controlled and cannot be copied "
                            "from the readback dialog."
                        )
                    )
                    table.setItem(row, button_column, action_item)
                else:
                    assign = PushButton("Use hardware value", table)
                    assign.setMinimumWidth(142)
                    assign.setToolTip(
                        f"Copy the hardware value for {parameter} from channel "
                        f"{channel} to the form."
                    )
                    assign.setAccessibleName(
                        f"Use hardware value for {parameter} from Keithley channel "
                        f"{channel}"
                    )
                    assign.clicked.connect(
                        lambda _checked=False, ch=channel, key=parameter: (
                            self._assign(ch, key)
                        )
                    )
                    table.setCellWidget(row, button_column, assign)
        header = table.horizontalHeader()
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignCenter)
        header.setMinimumHeight(42)
        header.setMinimumSectionSize(105)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.resizeSection(0, 145)
        for column in (1, 2, 4, 5):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        for column in (3, 6):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
            header.resizeSection(column, 154)
        table.resizeRowsToContents()
        return table

    @staticmethod
    def _comparison_text(matches: bool, configured_value: str | None) -> str:
        if matches:
            return "MATCH"
        if configured_value:
            return f"Form: {configured_value}"
        return "Not controlled by form"

    def _assign(self, channel: str, parameter: str) -> None:
        if parameter in READBACK_DISPLAY_ONLY_PARAMETERS:
            return
        self.assign_requested.emit(channel, parameter)
        if not getattr(self.parent(), "_last_assignment_succeeded", False):
            return
        dependent = {
            "Active source range": {"Active source range", "Source autorange"},
            "Source autorange": {"Source autorange", "Active source range"},
            "Active measure V range": {"Active measure V range", "Measure V autorange"},
            "Measure V autorange": {"Measure V autorange", "Active measure V range"},
            "Active measure I range": {"Active measure I range", "Measure I autorange"},
            "Measure I autorange": {"Measure I autorange", "Active measure I range"},
        }.get(parameter, {parameter})
        for assigned_parameter in dependent:
            for item in self._status_cells.get((channel, assigned_parameter), ()):
                item.setText("MATCH")
                item.setForeground(QColor("#168a45"))

    def _assign_all(self) -> None:
        self.assign_requested.emit("ALL", "ALL")
        if not getattr(self.parent(), "_last_assignment_succeeded", False):
            return
        for (channel, parameter), items in self._status_cells.items():
            if (
                parameter in {"OUTPUT state", "OUTPUT OFF mode"}
                or parameter in READBACK_DISPLAY_ONLY_PARAMETERS
            ):
                continue
            for item in items:
                item.setText("MATCH")
                item.setForeground(QColor("#168a45"))

    @classmethod
    def _snapshot_values(cls, snapshot: KeithleyConfigurationSnapshot) -> dict[str, str]:
        source_dimension = (
            DIMENSION_CURRENT if snapshot.source_mode == "current" else DIMENSION_VOLTAGE
        )
        compliance_dimension = (
            DIMENSION_VOLTAGE if snapshot.source_mode == "current" else DIMENSION_CURRENT
        )

        def quantity(text: str, dimension: str) -> str:
            if text.strip().upper() == "AUTO":
                return "AUTO"
            try:
                return format_quantity_auto(parse_quantity(text, dimension).si_value, dimension)
            except Exception:
                return text.strip()

        return {
            "Source mode": snapshot.source_mode.upper(),
            "Source level": quantity(snapshot.source_level, source_dimension),
            "Compliance limit": quantity(snapshot.compliance, compliance_dimension),
            "Settling time": quantity(snapshot.settling_time, DIMENSION_TIME),
            "Source autorange": "ON" if snapshot.source_autorange else "OFF",
            "Active source range": (
                "AUTO (device selects active range)"
                if snapshot.source_autorange
                else quantity(snapshot.source_range, source_dimension)
            ),
            "Sense mode": "2-wire" if snapshot.sense_mode == "2wire" else "4-wire",
            "NPLC": snapshot.nplc.strip(),
            "Measure V autorange": "ON" if snapshot.measure_voltage_autorange else "OFF",
            "Active measure V range": (
                "AUTO (device selects active range)"
                if snapshot.measure_voltage_autorange
                else quantity(snapshot.measure_voltage_range, DIMENSION_VOLTAGE)
            ),
            "Measure I autorange": "ON" if snapshot.measure_current_autorange else "OFF",
            "Active measure I range": (
                "AUTO (device selects active range)"
                if snapshot.measure_current_autorange
                else quantity(snapshot.measure_current_range, DIMENSION_CURRENT)
            ),
        }

    @staticmethod
    def _values_match(
        parameter: str,
        device: dict[str, str],
        configured: dict[str, str],
    ) -> bool:
        coupled = {"CURRENT": "Active measure I range", "VOLTAGE": "Active measure V range"}.get(device.get("Source mode", ""))
        if parameter == coupled:
            return device.get(parameter) == device.get("Active source range")
        range_to_autorange = {
            "Active source range": "Source autorange",
            "Active measure V range": "Measure V autorange",
            "Active measure I range": "Measure I autorange",
        }
        autorange_parameter = range_to_autorange.get(parameter)
        if autorange_parameter is not None and configured[autorange_parameter] == "ON":
            return device[autorange_parameter] == "ON"
        return configured.get(parameter) == device[parameter]

    @staticmethod
    def _channel_values(
        channel: KeithleyChannelConfigurationReadback,
    ) -> dict[str, str]:
        source_dimension = (
            DIMENSION_CURRENT
            if channel.source_mode == "current"
            else DIMENSION_VOLTAGE
        )
        compliance_dimension = (
            DIMENSION_VOLTAGE
            if channel.source_mode == "current"
            else DIMENSION_CURRENT
        )
        off_mode = {
            "normal": "NORMAL",
            "high_impedance": "HIGH-Z",
            "zero": "ZERO",
        }[channel.output_off_mode]
        return {
            "OUTPUT state": "ON" if channel.output_enabled else "OFF",
            "OUTPUT OFF mode": off_mode,
            "Source mode": channel.source_mode.upper(),
            "Source level": format_quantity_auto(
                channel.source_level_si, source_dimension
            ),
            "Compliance limit": format_quantity_auto(
                channel.compliance_si, compliance_dimension
            ),
            "Source autorange": "ON" if channel.source_autorange else "OFF",
            "Active source range": format_quantity_auto(
                channel.source_range_si, source_dimension
            ),
            "Sense mode": "2-wire" if channel.sense_mode == "2wire" else "4-wire",
            "NPLC": f"{channel.nplc:.9g}",
            "Hardware source delay": format_quantity_auto(
                channel.source_delay_s, DIMENSION_TIME
            ),
            "Hardware measure delay": (
                "AUTO (range-dependent)"
                if channel.measure_delay_s is None
                else format_quantity_auto(channel.measure_delay_s, DIMENSION_TIME)
            ),
            "Measure delay factor": f"{channel.measure_delay_factor:.9g}",
            "Settling time": "APPLICATION ONLY",
            "Measure V autorange": (
                "ON" if channel.measure_voltage_autorange else "OFF"
            ),
            "Active measure V range": format_quantity_auto(
                channel.measure_voltage_range_v, DIMENSION_VOLTAGE
            ),
            "Measure I autorange": (
                "ON" if channel.measure_current_autorange else "OFF"
            ),
            "Active measure I range": format_quantity_auto(
                channel.measure_current_range_a, DIMENSION_CURRENT
            ),
        }


class _KeithleyFloatingPanelWindow(StationDialog):
    """Non-modal host for one live Keithley panel."""

    closed = Signal()

    def __init__(self, title: str, panel: QWidget, parent: QWidget) -> None:
        super().__init__(parent, resizable=True)
        self.setWindowTitle(f"Keithley 2600 — {title}")
        self.setObjectName("keithleyFloatingPanelWindow")
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self.setModal(False)
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.setMinimumSize(460, 230)
        self.resize(760, 360 if "plot" in title.lower() else 270)
        surface = self.use_modal_shell_content().surface
        layout = self.modal_content_layout(spacing=8)
        panel.setParent(surface)
        layout.addWidget(panel)
        footer = QHBoxLayout()
        footer.addStretch(1)
        self.close_button = PushButton("Close", surface)
        self.close_button.clicked.connect(self.close)
        footer.addWidget(self.close_button)
        layout.addLayout(footer)

    def closeEvent(self, event: QCloseEvent) -> None:
        self.closed.emit()
        super().closeEvent(event)

class _CompliancePolicyToggleProxy(QObject):
    """Backward-compatible proxy providing CheckBox-like API for ComboBox."""

    toggled = Signal(bool)

    def __init__(self, combo: ComboBox, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._combo = combo
        self._combo.currentIndexChanged.connect(self._on_combo_changed)

    def _on_combo_changed(self, index: int) -> None:
        self.toggled.emit(self.isChecked())

    def isChecked(self) -> bool:
        return self._combo.currentData() == "stop"

    def setChecked(self, checked: bool) -> None:
        target = "stop" if checked else "warn_clamp"
        for i in range(self._combo.count()):
            if self._combo.itemData(i) == target:
                self._combo.setCurrentIndex(i)
                break

    def setEnabled(self, enabled: bool) -> None:
        self._combo.setEnabled(enabled)

    def isEnabled(self) -> bool:
        return self._combo.isEnabled()

    def blockSignals(self, block: bool) -> bool:
        return self._combo.blockSignals(block)

    def setToolTip(self, tip: str) -> None:
        self._combo.setToolTip(tip)

    def property(self, name: str) -> object:
        return self._combo.property(name)

    def setProperty(self, name: str, value: object) -> bool:
        return self._combo.setProperty(name, value)

    def __getattr__(self, name: str) -> object:
        return getattr(self._combo, name)


class KeithleyPlotSettingsDialog(StationDialog):
    """Modal configuration for Keithley rolling plot history window."""

    def __init__(
        self,
        current_window_s: float,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(
            parent,
            modal_shell_outer_margins=(0, 0, 0, 0),
            modal_shell_backdrop_margins=(4, 4, 4, 4),
            modal_shell_surface_margins=(20, 16, 20, 16),
        )
        self.setObjectName("keithleyPlotSettingsDialog")
        self.setWindowTitle("Plot history settings")
        self.setProperty("stationSurface", "raised")
        self.setModal(True)
        self.resize(520, 360)
        surface = self.use_modal_shell_content().surface
        layout = self.modal_content_layout(spacing=14)

        header = QHBoxLayout()
        title = StrongBodyLabel("Plot history settings", surface)
        title.setObjectName("pageTitle")
        header.addWidget(title)
        header.addStretch(1)
        layout.addLayout(header)

        note = BodyLabel(
            "Configure the rolling retention window for Keithley real-time charts "
            "(resistance, voltage, current and power). The minimum allowed duration is 10 seconds.",
            surface,
        )
        note.setWordWrap(True)
        layout.addWidget(note)

        form_card = SimpleCardWidget(surface)
        form_layout = QVBoxLayout(form_card)
        form_layout.setContentsMargins(12, 12, 12, 12)
        form_layout.setSpacing(10)

        input_row = QHBoxLayout()
        input_label = BodyLabel("Time window:", form_card)
        self.spin_box = SpinBox(form_card)
        self.spin_box.setRange(10, 3600)
        self.spin_box.setSingleStep(5)
        self.spin_box.setValue(max(10, int(round(current_window_s))))
        self.spin_box.setSuffix(" s")
        self.spin_box.setFixedWidth(130)
        input_row.addWidget(input_label)
        input_row.addStretch(1)
        input_row.addWidget(self.spin_box)
        form_layout.addLayout(input_row)

        presets_row = QHBoxLayout()
        presets_label = CaptionLabel("Quick presets:", form_card)
        presets_row.addWidget(presets_label)
        self.preset_buttons: dict[int, PushButton] = {}
        for preset_sec in (10, 30, 60, 120, 300):
            btn = PushButton(f"{preset_sec} s", form_card)
            btn.setFixedHeight(26)
            btn.setProperty("compact", True)
            btn.clicked.connect(lambda _c=False, s=preset_sec: self.spin_box.setValue(s))
            presets_row.addWidget(btn)
            self.preset_buttons[preset_sec] = btn
        presets_row.addStretch(1)
        form_layout.addLayout(presets_row)

        layout.addWidget(form_card)

        footer = QHBoxLayout()
        footer.addStretch(1)
        self.cancel_button = PushButton("Cancel", surface)
        self.cancel_button.clicked.connect(self.reject)
        self.apply_button = PrimaryPushButton("Apply", surface)
        self.apply_button.clicked.connect(self.accept)
        footer.addWidget(self.cancel_button)
        footer.addWidget(self.apply_button)
        layout.addLayout(footer)

    def window_seconds(self) -> float:
        return float(max(10, self.spin_box.value()))


class KeithleyPage(QWidget):
    status = Signal(str)
    output_state_changed = Signal(str, str)
    quick_controls_requested = Signal()
    quick_setpoint_requested = Signal(str, str)
    quick_control_draft_changed = Signal(str, str)
    settings_assignment_requested = Signal(object)
    settings_defaults_requested = Signal(object)
    characterization_requested = Signal()
    _MANUAL_RAMP_ENABLED = False

    def __init__(self, controller: DeviceController, settings: StationSettings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._controller = controller
        self._controller_reserved = False
        self._reserved_live_selection: tuple[bool, bool] = (False, False)
        self._reservation_form_enabled = True
        self._station_settings = settings
        self._limit_fields: dict[str, LimitField] = {}
        self._output_states = {"A": False, "B": False}
        self._output_state_known = {"A": False, "B": False}
        self._execution_readbacks: dict[str, dict[str, object]] = {}
        self._execution_measurement_records: dict[str, dict[str, object]] = {}
        self._last_execution_render = None
        self._pending_channels: dict[str, str] = {}
        self._deferred_compliance: dict[str, tuple[str, float]] = {}
        self._pending_compliance_mode: str | None = None
        self._pending_output_enabled: dict[str, bool] = {}
        self._deferred_channel_off: set[str] = set()
        self._pending_output_group: tuple[tuple[str, ...], bool] | None = None
        self._deferred_group_off: set[str] = set()
        self._pending_config_modes: dict[str, str] = {}
        self._configured_channels: set[str] = set()
        self._auto_enable_channel: str | None = None
        self._measure_pending = False
        self._compliance_channels: set[str] = set()
        self._compliance_recovery_pending: dict[str, bool] = {
            "A": False,
            "B": False,
        }
        self._compliance_recovery_available: set[str] = set()
        self._pending_recovery_choice: dict[str, str] = {}
        default_policy = (
            getattr(settings.keithley.safety, "compliance_policy", None)
            or ("stop" if bool(settings.keithley.safety.stop_on_compliance) else "warn_clamp")
        )
        default_stop = (default_policy == "stop")
        self._stop_on_compliance: dict[str, bool] = {
            "A": default_stop,
            "B": default_stop,
        }
        self._compliance_policy: dict[str, str] = {
            "A": default_policy,
            "B": default_policy,
        }
        self._compliance_warning_channels: set[str] = set()
        self._compliance_block_levels: dict[str, float] = {}
        self._compliance_block_modes: dict[str, str] = {}
        self._pending_compliance_policy: dict[str, str] = {}
        self._previous_compliance_policy: dict[str, str] = {}
        self._characterization_policy_requests: dict[
            str, tuple[str, bool, Callable[[str], None], Callable[[str], None]]
        ] = {}
        self._characterization_policy_runtime: dict[str, str] = {}
        self._latest_measurements: dict[str, KeithleyMeasurement] = {}
        self._latest_measurement_recorded_at: dict[str, datetime] = {}
        self._last_configuration_readback: KeithleyConfigurationReadback | None = None
        self._last_configuration_readback_at: datetime | None = None
        self._confirmed_output_off_modes: dict[str, str] = {}
        self._ramp_pending = False
        self._readback_pending = False
        self._device_state_value = "DISCONNECTED"
        self._live_next_channel = "A"
        self._history_started_at = time.monotonic()
        self._history_started_at_utc = time.time()
        history_settings = QSettings("LabControl", "LabControl")
        saved_window = history_settings.value(
            "keithley/plot_history_window_s",
            DEFAULT_KEITHLEY_PLOT_HISTORY_WINDOW_S,
        )
        try:
            self._history_window_s = max(10.0, float(saved_window))
        except (TypeError, ValueError):
            self._history_window_s = DEFAULT_KEITHLEY_PLOT_HISTORY_WINDOW_S
        self._history_notes: dict[str, BodyLabel] = {}
        self._measurement_history: dict[str, list[dict[str, float]]] = {"A": [], "B": []}
        self.history_widgets: dict[str, dict[str, object]] = {}
        self.last_update_labels: dict[str, CaptionLabel] = {}
        self._panel_slots: dict[str, QWidget] = {}
        self._panel_titles: dict[str, str] = {}
        self._panel_widgets: dict[str, QWidget] = {}
        self._panel_float_buttons: dict[str, TransparentToolButton] = {}
        self._floating_panels: dict[str, _KeithleyFloatingPanelWindow] = {}
        self._readback_dialog: _KeithleyReadbackDialog | None = None
        self._dut_isolation_channel: str | None = None
        self._dut_isolation_phase = "idle"
        self._last_assignment_succeeded = False
        self._loading_form_snapshot = False
        self._quick_control_projection = False
        self._panel_placeholders: dict[str, CardWidget] = {}
        self._level_edited_while_live: bool = False
        self._compliance_edited_while_live: bool = False
        self._return_pressed_active: bool = False
        self._live_timer = QTimer(self)
        self._live_timer.setInterval(DEFAULT_KEITHLEY_LIVE_INTERVAL_MS)
        self._live_timer.timeout.connect(self._request_live_measurement)
        self._live_level_timer = QTimer(self)
        self._live_level_timer.setSingleShot(True)
        self._live_level_timer.setInterval(400)
        self._live_level_timer.timeout.connect(self._submit_active_source_level)
        self._live_compliance_timer = QTimer(self)
        self._live_compliance_timer.setSingleShot(True)
        self._live_compliance_timer.setInterval(400)
        self._live_compliance_timer.timeout.connect(self._submit_active_compliance)
        layout = QVBoxLayout(self)
        self.banner = NotificationBanner()
        layout.addWidget(self.banner)
        layout.setContentsMargins(10, 4, 10, 4)
        layout.setSpacing(4)
        self.hero_card = CardWidget()
        hero = self.hero_card
        hero.setObjectName("keithleyHero")
        hero_container = QVBoxLayout(hero)
        hero_layout = QHBoxLayout()
        live_layout = QHBoxLayout()
        hero_container.addLayout(hero_layout)
        hero_container.addLayout(live_layout)
        title = TitleLabel("Keithley 2600")
        title.setObjectName("keithleyPageTitle")
        hero_layout.addWidget(title)
        hero_layout.addStretch(1)
        self.execution_badge = CaptionLabel("SWEEP CONTROLLED", hero)
        self.execution_badge.setObjectName("executionControlBadge")
        self.execution_badge.setProperty("deviceState", "verified")
        self.execution_badge.hide()
        hero_layout.addWidget(self.execution_badge)
        self.live_control_switch = SwitchButton(self.hero_card)
        self.live_control_switch.setObjectName("keithleyLiveControlSwitch")
        self.live_control_switch.setOnText("Live control")
        self.live_control_switch.setOffText("Live control")
        self.live_control_switch.setChecked(False)
        self.live_control_switch.setToolTip(
            "When enabled, parameter changes in the form are immediately sent to the connected Keithley."
        )
        self.live_control_switch.checkedChanged.connect(self._live_control_toggled)
        live_layout.addWidget(self.live_control_switch)
        self.quick_controls_button = PushButton("Quick controls...", self.hero_card)
        self.quick_controls_button.clicked.connect(self.quick_controls_requested)
        live_layout.addWidget(self.quick_controls_button)
        live_title = StrongBodyLabel("Live", hero)
        live_title.setObjectName("sectionTitle")
        self.live_channel_a = CheckBox("A", hero)
        self.live_channel_b = CheckBox("B", hero)
        for channel, checkbox in (
            ("A", self.live_channel_a),
            ("B", self.live_channel_b),
        ):
            checkbox.setToolTip(
                f"Continuously measure channel {channel}. This is read-only and never "
                "enables an output."
            )
        interval_label = BodyLabel("Interval", hero)
        self.live_interval = SpinBox(hero)
        self.live_interval.setRange(100, 60_000)
        self.live_interval.setSingleStep(100)
        self.live_interval.setValue(DEFAULT_KEITHLEY_LIVE_INTERVAL_MS)
        self.live_interval.setSuffix(" ms")
        self.live_interval.setFixedWidth(132)
        self.live_interval.setToolTip(
            "Time between measurement requests. When A and B are selected they are "
            "measured alternately, so each channel updates about every two intervals."
        )
        self.live_timing = CaptionLabel(hero)
        self.live_timing.setObjectName("keithleyLiveTiming")
        self.live_timing.setMinimumWidth(118)
        live_layout.addWidget(live_title)
        live_layout.addWidget(self.live_channel_a)
        live_layout.addWidget(self.live_channel_b)
        live_layout.addWidget(interval_label)
        live_layout.addWidget(self.live_interval)
        live_layout.addWidget(self.live_timing)
        live_layout.addStretch(1)
        self.plot_settings_button = PushButton("Plot settings…", self.hero_card)
        self.plot_settings_button.setIcon(FluentIcon.SETTING)
        self.plot_settings_button.setObjectName("keithleyPlotSettingsButton")
        self.plot_settings_button.setToolTip(
            "Configure rolling plot time window (minimum 10 seconds)."
        )
        self.plot_settings_button.clicked.connect(self._open_plot_settings_dialog)
        hero_layout.addWidget(self.plot_settings_button)
        self.characterization_button = PushButton("Characterization…", self.hero_card)
        self.characterization_button.setIcon(FluentIcon.DOCUMENT)
        self.characterization_button.setObjectName("keithleyCharacterizationButton")
        self.characterization_button.setToolTip(
            "Open Keithley sample IV characterization workspace and report generator."
        )
        self.characterization_button.clicked.connect(self.characterization_requested)
        hero_layout.addWidget(self.characterization_button)
        self.open_characterization_button = self.characterization_button
        hero.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        layout.addWidget(hero)
        channel_grid = QGridLayout()
        channel_grid.setSpacing(12)
        self.channel_cards: dict[str, dict[str, QLabel | QFrame]] = {}
        for column, channel_name in enumerate(("A", "B")):
            panel = self._build_channel_card(channel_name)
            channel_grid.addWidget(
                self._register_detachable_panel(
                    f"channel_{channel_name}", panel, f"Channel {channel_name}"
                ),
                0,
                column,
            )
        self.channel_grid = channel_grid
        layout.addLayout(channel_grid)
        source_tab = QWidget()
        source_layout = QVBoxLayout(source_tab)
        source_layout.setContentsMargins(8, 6, 8, 6)
        source_layout.setSpacing(6)
        # The three action labels are intentionally kept intact at normal
        # font sizes.  A plain horizontal layout made the source tab wider
        # than its splitter viewport, which clipped the configuration values.
        # FlowLayout wraps the last action when the source panel is narrow.
        buttons = FlowLayout(needAni=False, isTight=True)
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setHorizontalSpacing(6)
        buttons.setVerticalSpacing(6)
        self.apply_configuration_button = PrimaryPushButton("Apply settings")
        self.read_configuration_button = PushButton("Read device…")
        measure = PushButton("Measure channel")
        self.measure_selected_button = measure
        self.output_toggle = PushButton("OUTPUT OFF", self)
        self.output_toggle.setCheckable(True)
        self.output_toggle.setObjectName("outputOffButton")
        self.output_toggle.setVisible(False)
        buttons.addWidget(self.apply_configuration_button)
        buttons.addWidget(self.read_configuration_button)
        buttons.addWidget(measure)
        source_layout.addLayout(buttons)
        self.configuration_panel = KeithleyConfigurationPanel(settings, source_tab)
        source_layout.addWidget(self.configuration_panel)
        self.channel = self.configuration_panel.channel
        self.mode = self.configuration_panel.mode
        self.level = self.configuration_panel.level
        self.compliance = self.configuration_panel.compliance
        self.nplc = self.configuration_panel.nplc
        # NPLC is an advanced acquisition parameter. Manual control uses the
        # channel default (normally 1 PLC); recipe editors can still expose it.
        self.configuration_panel.form.setRowVisible(
            self.configuration_panel.nplc_field, False
        )
        self.settle = self.configuration_panel.settle
        self.source_autorange = self.configuration_panel.source_autorange
        self.source_range = self.configuration_panel.source_range
        self.measure_voltage_autorange = (
            self.configuration_panel.measure_voltage_autorange
        )
        self.measure_voltage_range = self.configuration_panel.measure_voltage_range
        self.measure_current_autorange = (
            self.configuration_panel.measure_current_autorange
        )
        self.measure_current_range = self.configuration_panel.measure_current_range
        self.level_field = self.configuration_panel.level_field
        self.compliance_field = self.configuration_panel.compliance_field
        self.source_range_field = self.configuration_panel.source_range_field
        self.advanced_ranges_button = self.configuration_panel.advanced_ranges_button
        self.keithley_form = self.configuration_panel.form
        self._limit_fields = self.configuration_panel.limit_fields
        self.max_abs_power = _line(
            self._station_settings.keithley.safety.channels[
                self.channel.currentText()
            ].lab_limits.max_abs_power
        )
        self.max_abs_power_field = self._keithley_bounded(
            "max_abs_power", self.max_abs_power
        )
        self.configuration_panel.add_advanced_power_field(self.max_abs_power_field)
        workflow = CardWidget()
        workflow.setObjectName("keithleyOutputWorkflow")
        workflow_layout = QVBoxLayout(workflow)
        workflow_layout.setContentsMargins(7, 5, 7, 5)
        self.output_readiness = BodyLabel(self)
        self.output_readiness.setWordWrap(True)
        self.output_readiness.setObjectName("keithleyInterlockStatus")
        self.output_readiness.setToolTip(
            "OUTPUT interlock status. All checks must pass before a channel can be enabled."
        )
        workflow_layout.addWidget(self.output_readiness)
        self.output_guidance = CaptionLabel(workflow)
        self.output_guidance.setObjectName("muted")
        self.output_guidance.setWordWrap(True)
        workflow_layout.addWidget(self.output_guidance)
        source_layout.addWidget(workflow)
        ramp_panel = CardWidget()
        ramp_panel.setObjectName("keithleyRampPanel")
        self.manual_ramp_panel = ramp_panel
        ramp_layout = QVBoxLayout(ramp_panel)
        ramp_layout.setContentsMargins(7, 5, 7, 5)
        ramp_title = StrongBodyLabel("Manual source ramp — OUTPUT must already be ON")
        ramp_title.setObjectName("sectionTitle")
        ramp_layout.addWidget(ramp_title)
        ramp_form = QGridLayout()
        self.ramp_target = _line("1 mA")
        self.ramp_step = _line("100 uA")
        self.ramp_settle = _line("100 ms")
        self.ramp_deadline = _line("10 s")
        for column, (label, widget) in enumerate(
            (
                ("Target", self.ramp_target),
                ("Maximum step", self.ramp_step),
                ("Dwell / point", self.ramp_settle),
                ("Deadline", self.ramp_deadline),
            )
        ):
            ramp_form.addWidget(BodyLabel(label), 0, column)
            ramp_form.addWidget(widget, 1, column)
        ramp_layout.addLayout(ramp_form)
        ramp_actions = QHBoxLayout()
        self.ramp_preview_button = PushButton("Preview ramp")
        self.ramp_execute_button = PrimaryPushButton("Ramp to target")
        self.ramp_preview = BodyLabel("Preview the ramp before execution.")
        self.ramp_preview.setWordWrap(True)
        self.ramp_preview.setObjectName("muted")
        ramp_actions.addWidget(self.ramp_preview_button)
        ramp_actions.addWidget(self.ramp_execute_button)
        ramp_actions.addWidget(self.ramp_preview, 1)
        ramp_layout.addLayout(ramp_actions)
        source_layout.addWidget(ramp_panel)
        ramp_panel.setVisible(self._MANUAL_RAMP_ENABLED)
        if not self._MANUAL_RAMP_ENABLED:
            ramp_panel.setSizePolicy(
                QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored
            )
        self.readout = BodyLabel(self)
        self.readout.hide()
        source_layout.addStretch(1)
        source_scroll = self._scroll_widget(source_tab)
        source_tab.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Preferred,
        )
        self.source_scroll = source_scroll
        source_scroll.setObjectName("keithleyControlPanel")
        source_scroll.setMinimumWidth(430)
        history_tab = QWidget()
        self.history_layout = QHBoxLayout(history_tab)
        self.history_layout.setContentsMargins(6, 0, 0, 0)
        self.history_layout.setSpacing(8)
        for channel_name in ("A", "B"):
            panel = self._build_keithley_history_panel(channel_name)
            self.history_layout.addWidget(
                self._register_detachable_panel(
                    f"plot_{channel_name}", panel, f"Plot for channel {channel_name}"
                ),
                1,
            )
        self.workspace_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.workspace_splitter.setObjectName("keithleyWorkspace")
        self.workspace_splitter.addWidget(source_scroll)
        self.workspace_splitter.addWidget(history_tab)
        self.workspace_splitter.setStretchFactor(0, 3)
        self.workspace_splitter.setStretchFactor(1, 7)
        self.workspace_splitter.setSizes([450, 910])
        self.workspace_splitter.setChildrenCollapsible(False)
        self._workspace_compact: bool | None = None
        layout.addWidget(self.workspace_splitter, 1)

        self.characterization_card = KeithleyCharacterizationCard(
            controller=self._controller,
            settings=self._station_settings,
            parent=self,
        )

        def _sync_card_channel(ch_text: str) -> None:
            target = f"Channel {ch_text}"
            if self.characterization_card.channel_combo.currentText() != target:
                self.characterization_card.channel_combo.blockSignals(True)
                self.characterization_card.channel_combo.setCurrentText(target)
                self.characterization_card.channel_combo.blockSignals(False)
            if self.characterization_card._draft_channel != ch_text:
                self.characterization_card._on_channel_changed()

        def _sync_page_channel(card_text: str) -> None:
            target = "B" if "B" in card_text else "A"
            if self.channel.currentText() != target:
                self.channel.setCurrentText(target)

        def _sync_card_mode(mode: str) -> None:
            target = (
                "Current Sweep (I → V)"
                if mode == "current"
                else "Voltage Sweep (V → I)"
            )
            if mode in {"current", "voltage"} and self.characterization_card.mode_combo.currentText() != target:
                self.characterization_card.mode_combo.blockSignals(True)
                self.characterization_card.mode_combo.setCurrentText(target)
                self.characterization_card.mode_combo.blockSignals(False)
                self.characterization_card._on_mode_changed()

        def _sync_page_mode(card_text: str) -> None:
            target = "current" if "Current" in card_text else "voltage"
            if self.mode.currentText() != target:
                self.mode.setCurrentText(target)

        self.channel.currentTextChanged.connect(_sync_card_channel)
        self.characterization_card.channel_combo.currentTextChanged.connect(_sync_page_channel)
        self.mode.currentTextChanged.connect(_sync_card_mode)
        self.characterization_card.mode_combo.currentTextChanged.connect(_sync_page_mode)
        _sync_card_channel(self.channel.currentText())
        _sync_card_mode(self.mode.currentText())

        self.tab_view = None
        self.apply_configuration_button.clicked.connect(self.configure)
        self.read_configuration_button.clicked.connect(
            self.read_configuration_from_device
        )
        measure.clicked.connect(self.request_measurement)
        self.output_toggle.toggled.connect(self._output_toggled)
        self.ramp_preview_button.clicked.connect(self._preview_manual_ramp)
        self.ramp_execute_button.clicked.connect(self._execute_manual_ramp)
        self.live_channel_a.toggled.connect(self._live_selection_changed)
        self.live_channel_b.toggled.connect(self._live_selection_changed)
        self.live_interval.valueChanged.connect(self._live_interval_changed)
        controller.result.connect(self._result)
        controller.error.connect(self._error)
        controller.state_changed.connect(self._device_state_changed)
        controller.reservation_changed.connect(self._field_reservation_changed)
        self.characterization_card.field_policies_changed.connect(self._project_field_policies)
        self._active_channel = self.channel.currentText()
        self._active_mode = self.mode.currentText()
        self._source_value_cache: dict[tuple[str, str], tuple[str, str, str]] = {
            (self._active_channel, self._active_mode): (
                self.level.text(), self.compliance.text(), self.source_range.text()
            )
        }
        self._channel_form_snapshots: dict[str, KeithleyConfigurationSnapshot] = {
            channel: self._default_form_snapshot(channel)
            for channel in ("A", "B")
        }
        self._load_form_snapshot(self._channel_form_snapshots[self._active_channel])
        self.characterization_card.set_source_request_provider(
            self._characterization_source_request,
            self._characterization_compliance_policy,
            self._request_characterization_policy_transition,
        )
        self.channel.currentTextChanged.connect(self._channel_changed)
        self.mode.currentTextChanged.connect(self._mode_changed)
        self.channel.currentTextChanged.connect(self._selected_channel_changed)
        self.channel.currentTextChanged.connect(
            self.characterization_card.refresh_shared_source_configuration
        )
        self.mode.currentTextChanged.connect(
            self.characterization_card.refresh_shared_source_configuration
        )
        for editor in (
            self.level,
            self.compliance,
            self.nplc,
            self.settle,
            self.source_range,
            self.measure_voltage_range,
            self.measure_current_range,
        ):
            editor.editingFinished.connect(self._persist_form_defaults)
            editor.editingFinished.connect(
                self.characterization_card.refresh_shared_source_configuration
            )
        self.level.setProperty("requiresLiveControl", True)
        self.compliance.setProperty("requiresLiveControl", True)
        self.level.textChanged.connect(self._publish_quick_control_draft)
        self.level.textEdited.connect(self._on_level_text_edited)
        self.level.returnPressed.connect(self._on_level_return_pressed)
        self.level.editingFinished.connect(self._submit_active_source_level)
        self.compliance.textEdited.connect(self._on_compliance_text_edited)
        self.compliance.returnPressed.connect(self._on_compliance_return_pressed)
        self.compliance.editingFinished.connect(self._submit_active_compliance)
        self.source_autorange.toggled.connect(
            lambda enabled: self._autorange_changed(
                enabled, self.source_range, "source range"
            )
        )
        self.measure_voltage_autorange.toggled.connect(
            lambda enabled: self._autorange_changed(
                enabled, self.measure_voltage_range, "voltage measurement range"
            )
        )
        self.measure_current_autorange.toggled.connect(
            lambda enabled: self._autorange_changed(
                enabled, self.measure_current_range, "current measurement range"
            )
        )
        for autorange in (
            self.source_autorange,
            self.measure_voltage_autorange,
            self.measure_current_autorange,
        ):
            autorange.toggled.connect(
                self.characterization_card.refresh_shared_source_configuration
            )
        self._selected_channel_changed(self.channel.currentText())
        self._update_source_mode_ui()
        self._update_output_readiness()
        self._update_ramp_defaults()
        self._update_live_controls()
        self._install_keithley_help(
            measure=measure,
            output_toggle=self.output_toggle,
        )

    @property
    def live_control_enabled(self) -> bool:
        return self.live_control_switch.isChecked()

    def set_live_control_enabled(self, enabled: bool) -> None:
        self.live_control_switch.setChecked(enabled)

    def set_inventory_store(self, store: object) -> None:
        if hasattr(self.characterization_card, "set_inventory_store"):
            self.characterization_card.set_inventory_store(store)

    def _live_control_toggled(self, enabled: bool) -> None:
        self._suppress_focus_loss_dispatch = True
        try:
            focused = QApplication.focusWidget()
            if focused is not None and hasattr(focused, "clearFocus"):
                focused.clearFocus()
            if hasattr(self, "_live_level_timer"):
                self._live_level_timer.stop()
            if hasattr(self, "_live_compliance_timer"):
                self._live_compliance_timer.stop()
            if enabled:
                if not self._is_device_connected():
                    self.status.emit("Keithley live control enabled (instrument offline).")
                else:
                    self.status.emit(
                        "Keithley live control active: parameter changes are applied immediately."
                    )
            else:
                self.status.emit(
                    "Keithley live control disabled: parameter changes apply on command."
                )
        finally:
            self._suppress_focus_loss_dispatch = False

    def _is_device_connected(self) -> bool:
        return self._device_state_value in {
            "CONNECTED",
            "VERIFIED",
            "ACTIVE",
            "OUTPUT OFF",
            "OUTPUT ON",
            "COMPLIANCE",
        }

    @staticmethod
    def _extract_unit(text: str, dimension: str) -> str | None:
        match = _QUANTITY.fullmatch(text.strip())
        if match is not None:
            unit = match.group("unit").strip()
            try:
                parse_quantity(f"1 {unit}", dimension)
                return unit
            except Exception:
                pass
        return None

    def _on_level_return_pressed(self) -> None:
        self._submit_active_source_level()

    def _on_compliance_return_pressed(self) -> None:
        self._submit_active_compliance()

    def _on_level_text_edited(self, _text: str) -> None:
        if not self.live_control_switch.isChecked():
            return
        if hasattr(self, "_live_level_timer"):
            self._live_level_timer.start(400)

    def _on_compliance_text_edited(self, _text: str) -> None:
        if not self.live_control_switch.isChecked():
            return
        if hasattr(self, "_live_compliance_timer"):
            self._live_compliance_timer.start(400)

    def _submit_active_source_level(self) -> None:
        """Apply the visible source level when live control is enabled."""

        if hasattr(self, "_live_level_timer"):
            self._live_level_timer.stop()
        if not self.live_control_switch.isChecked():
            return
        if getattr(self, "_suppress_focus_loss_dispatch", False):
            return
        if not self._is_device_connected():
            return
        if self._loading_form_snapshot or self._quick_control_projection:
            return
        if bool(self.level.property("precisionArrowStepInProgress")):
            if hasattr(self, "_live_level_timer"):
                self._live_level_timer.start(160)
            return

        channel = self.channel.currentText()
        mode = self.mode.currentText()
        if mode not in {"current", "voltage"}:
            return
        if not self._output_state_known[channel]:
            return
        dimension = DIMENSION_CURRENT if mode == "current" else DIMENSION_VOLTAGE
        try:
            value = parse_quantity(self.level.text(), dimension)
        except Exception as exc:
            if not self.level.hasFocus():
                self.banner.show_message(
                    f"Keithley CH {channel}: invalid active setpoint: {exc}",
                    severity="error",
                    timeout_ms=12_000,
                )
            return
        if self._compliance_increase_is_blocked(channel, value.si_value, mode=mode):
            self._show_compliance_increase_blocked(channel, value.si_value)
            return
        self.quick_setpoint_requested.emit(
            f"keithley.{channel}.{mode}",
            self.level.text().strip(),
        )

    def _submit_active_compliance(self) -> None:
        """Apply the visible compliance limit when live control is enabled."""

        if hasattr(self, "_live_compliance_timer"):
            self._live_compliance_timer.stop()
        if not self.live_control_switch.isChecked():
            return
        if getattr(self, "_suppress_focus_loss_dispatch", False):
            return
        if not self._is_device_connected():
            return
        if self._loading_form_snapshot or self._quick_control_projection:
            return
        if bool(self.compliance.property("precisionArrowStepInProgress")):
            if hasattr(self, "_live_compliance_timer"):
                self._live_compliance_timer.start(160)
            return
        channel = self.channel.currentText()
        mode = self.mode.currentText()
        if mode not in {"current", "voltage"}:
            return
        if not self._output_state_known[channel]:
            return
        dimension = DIMENSION_VOLTAGE if mode == "current" else DIMENSION_CURRENT
        try:
            parsed = parse_quantity(self.compliance.text(), dimension)
        except Exception as exc:
            if not self.compliance.hasFocus():
                self.banner.show_message(
                    f"Keithley CH {channel}: invalid compliance: {exc}",
                    severity="error",
                    timeout_ms=12_000,
                )
            return
        if self._output_states[channel]:
            self._queue_compliance_update(channel, mode, parsed.si_value)
        else:
            self._submit_active_source_level()

    def _queue_compliance_update(self, channel: str, mode: str, value_si: float) -> None:
        if "update_source_compliance" in self._pending_channels:
            self._deferred_compliance[channel] = (mode, value_si)
            return
        self._pending_channels["update_source_compliance"] = channel
        self._pending_compliance_mode = mode
        self.status.emit(f"Keithley CH {channel}: updating compliance")
        self._controller.call("update_source_compliance", (channel, mode, value_si))

    def _dispatch_deferred_compliance(self) -> None:
        if not self.live_control_switch.isChecked() or not self._is_device_connected():
            self._deferred_compliance.clear()
            return
        while self._deferred_compliance:
            channel = next(iter(self._deferred_compliance))
            mode, value_si = self._deferred_compliance.pop(channel)
            if self._output_state_known[channel] and self._output_states[channel]:
                self._queue_compliance_update(channel, mode, value_si)
                return

    def quick_setpoint_state_changed(self, target: str, state: str, detail: str) -> None:
        if not target.startswith("keithley."):
            return
        if state == "rejected":
            self.banner.show_message(
                f"Active Keithley change rejected: {detail}",
                severity="error",
                timeout_ms=15_000,
            )
        elif state == "draft" and self.live_control_switch.isChecked():
            self.banner.show_message(
                f"Keithley live setpoint draft: {detail}",
                severity="warning",
                timeout_ms=10_000,
            )
        elif state == "applied":
            self.status.emit(f"Keithley active setpoint verified: {detail}")

    def quick_setpoint_value_read(self, target: str, value_si: float) -> None:
        parts = target.split(".")
        if len(parts) != 3 or parts[0] != "keithley":
            return
        _device, channel, mode = parts
        if channel != self.channel.currentText() or mode != self.mode.currentText():
            return
        if (
            self.level.hasFocus()
            or bool(self.level.property("precisionArrowStepInProgress"))
            or (hasattr(self, "_live_level_timer") and self._live_level_timer.isActive())
        ):
            return
        dimension = DIMENSION_CURRENT if mode == "current" else DIMENSION_VOLTAGE
        preferred_unit = self._extract_unit(self.level.text(), dimension) or (
            "mA" if mode == "current" else "mV"
        )
        self._quick_control_projection = True
        try:
            try:
                text = render_quantity_si_like(
                    self.level.text(),
                    dimension,
                    value_si,
                    preferred_unit=preferred_unit,
                )
            except Exception:
                text = format_quantity_auto(
                    value_si,
                    dimension,
                    preferred_unit=preferred_unit,
                )
            self.level.setText(text)
            self._persist_form_defaults()
        finally:
            self._quick_control_projection = False

    def jump_to_characterization(self) -> None:
        """Emit signal to jump to the Keithley characterization workspace."""
        self.characterization_requested.emit()

    def quick_control_draft_snapshot(self) -> dict[str, str]:
        """Return current and cached source drafts with explicit units."""

        values: dict[str, str] = {}
        for channel in ("A", "B"):
            for mode in ("current", "voltage"):
                snapshot = self.configuration_snapshot_for(channel, mode)
                dimension = DIMENSION_CURRENT if mode == "current" else DIMENSION_VOLTAGE
                try:
                    parse_quantity(snapshot.source_level, dimension)
                except ValueError:
                    continue
                values[f"keithley.{channel}.{mode}"] = snapshot.source_level
        return values

    def quick_control_hardware_request(
        self, target: str, text: str, state: str
    ) -> tuple[str, object]:
        """Build the safe hardware operation for one shared quick-control draft.

        A connected channel with OUTPUT OFF receives the complete current card
        configuration, so the adapter can validate and read back the entire
        source envelope without energising the DUT.  OUTPUT ON is deliberately
        limited to a level-only update backed by a configuration already
        verified by the card.
        """

        parts = target.split(".")
        if len(parts) != 3 or parts[0] != "keithley":
            raise ValueError(f"Unsupported Keithley quick-control target {target!r}.")
        _device, channel, mode = parts
        if channel not in {"A", "B"} or mode not in {"current", "voltage"}:
            raise ValueError(f"Unsupported Keithley quick-control target {target!r}.")

        normalized_state = str(state).strip().lower()
        channel_output_on = (
            self._output_state_known[channel] and self._output_states[channel]
        )
        if normalized_state in {"output_on", "compliance"} and channel_output_on:
            self._configured_channels.add(channel)
            dimension = DIMENSION_CURRENT if mode == "current" else DIMENSION_VOLTAGE
            parse_quantity(text, dimension)
            return "quick_setpoint", QuickControlCommand(target, text)

        if (
            normalized_state in {"output_on", "compliance"}
            and not self._output_state_known[channel]
        ):
            raise SafetyViolation(
                f"Keithley channel {channel} OUTPUT is not individually confirmed."
            )
        if normalized_state not in {"output_off", "output_on", "compliance"}:
            raise SafetyViolation(
                "Keithley quick control requires a confirmed OUTPUT OFF or OUTPUT ON state."
            )

        snapshot = self.configuration_snapshot_for(channel, mode)
        request = self._source_request_from_snapshot(
            replace(snapshot, source_level=text)
        )
        if self._compliance_increase_is_blocked(
            channel, request.level_si, mode=request.mode
        ):
            raise SafetyViolation(
                f"Keithley channel {channel} source increase is blocked by compliance."
            )
        return "quick_configure", QuickConfigureCommand(target, request)

    def quick_control_configuration_verified(
        self, target: str, command: object
    ) -> None:
        """Record a successful dry-run as the next live-control prerequisite."""

        if not isinstance(command, QuickConfigureCommand):
            return
        request = command.configuration
        if not isinstance(request, KeithleySourceRequest):
            return
        if command.target != target or request.channel not in {"A", "B"}:
            return
        self._configured_channels.add(request.channel)

    def quick_control_draft_changed_from_coordinator(
        self, target: str, text: str, source: str
    ) -> None:
        """Project a Quick Controls draft into the matching card field."""

        if source == "device_card" or not target.startswith("keithley."):
            return
        parts = target.split(".")
        if len(parts) != 3 or parts[1] not in {"A", "B"}:
            return
        channel, mode = parts[1], parts[2]
        if mode not in {"current", "voltage"}:
            return
        dimension = DIMENSION_CURRENT if mode == "current" else DIMENSION_VOLTAGE
        try:
            parse_quantity(text, dimension)
        except ValueError:
            return
        if channel != self.channel.currentText() or mode != self.mode.currentText():
            snapshot = self.configuration_snapshot_for(channel, mode)
            self._source_value_cache[(channel, mode)] = (
                text,
                snapshot.compliance,
                snapshot.source_range,
            )
            return
        # A Quick Controls update must never replace a value that the
        # operator is currently editing in the device card.  The local draft
        # is authoritative until focus leaves the editor.
        if self.level.hasFocus():
            return
        self._quick_control_projection = True
        try:
            self.level.setText(text)
            self._persist_form_defaults()
        finally:
            self._quick_control_projection = False

    def _publish_quick_control_draft(self, *_args: object) -> None:
        if self._loading_form_snapshot or self._quick_control_projection:
            return
        mode = self.mode.currentText()
        if mode not in {"current", "voltage"}:
            return
        dimension = DIMENSION_CURRENT if mode == "current" else DIMENSION_VOLTAGE
        try:
            parse_quantity(self.level.text(), dimension)
        except ValueError:
            return
        self.quick_control_draft_changed.emit(
            f"keithley.{self.channel.currentText()}.{mode}",
            self.level.text().strip(),
        )

    def apply_execution_readback(
        self,
        channel: str,
        *,
        mode: str | None = None,
        source_level_si: float | None = None,
        compliance_si: float | None = None,
        output_state: str | None = None,
        compliance_detected: bool | None = None,
    ) -> None:
        """Render Run Engine-confirmed state without sending a page command.

        The execution worker owns a separate instrument session.  This method
        is deliberately display-only: it never persists defaults, changes the
        manual page connection state, or emits a controller request.
        """
        if channel not in {"A", "B"}:
            return
        if output_state == "on":
            self._set_channel_output(channel, True)
        elif output_state == "off":
            self._set_channel_output(channel, False)
        elif output_state == "unknown":
            self._set_channel_output_unknown(channel)
            self._update_output_readiness()
            self._update_live_controls()

        if compliance_detected is not None:
            compliance_label = self.channel_cards[channel]["compliance"]
            compliance_label.setText(
                (
                    "COMPLIANCE ACTIVE — OUTPUT OFF"
                    if compliance_detected and self._stop_on_compliance[channel]
                    else "COMPLIANCE ACTIVE — OUTPUT CONTINUES (LIMIT REACHED)"
                    if compliance_detected
                    else "COMPLIANCE: clear"
                )
            )
            compliance_label.setObjectName(
                "keithleyComplianceActive"
                if compliance_detected
                else "keithleyComplianceClear"
            )
            compliance_label.setProperty(
                "safetyState", "caution" if compliance_detected else "normal"
            )
            compliance_label.style().unpolish(compliance_label)
            compliance_label.style().polish(compliance_label)

        # Do not move the operator to another channel while they inspect the
        # run.  The currently visible form is nevertheless a live reflection
        # when it corresponds to this runner-controlled channel.
        if channel != self.channel.currentText():
            return
        active_mode = mode if mode in {"current", "voltage", "measure_only"} else self.mode.currentText()
        if active_mode != self.mode.currentText():
            self.mode.blockSignals(True)
            self.mode.setCurrentText(active_mode)
            self.mode.blockSignals(False)
            self._active_mode = active_mode
            self._update_source_mode_ui()
        if active_mode == "measure_only":
            return
        level_dimension = (
            DIMENSION_CURRENT if active_mode == "current" else DIMENSION_VOLTAGE
        )
        compliance_dimension = (
            DIMENSION_VOLTAGE if active_mode == "current" else DIMENSION_CURRENT
        )
        if source_level_si is not None and not self.level.hasFocus():
            preferred_level_unit = self._extract_unit(self.level.text(), level_dimension) or (
                "mA" if active_mode == "current" else "mV"
            )
            try:
                text = render_quantity_si_like(
                    self.level.text(),
                    level_dimension,
                    source_level_si,
                    preferred_unit=preferred_level_unit,
                )
            except Exception:
                text = format_quantity_auto(
                    source_level_si,
                    level_dimension,
                    preferred_unit=preferred_level_unit,
                )
            self.level.setText(text)
        if compliance_si is not None and not self.compliance.hasFocus():
            preferred_comp_unit = self._extract_unit(self.compliance.text(), compliance_dimension) or (
                "mV" if active_mode == "current" else "mA"
            )
            try:
                text = render_quantity_si_like(
                    self.compliance.text(),
                    compliance_dimension,
                    compliance_si,
                    preferred_unit=preferred_comp_unit,
                )
            except Exception:
                text = format_quantity_auto(
                    compliance_si,
                    compliance_dimension,
                    preferred_unit=preferred_comp_unit,
                )
            self.compliance.setText(text)

    def apply_execution_event(
        self,
        event_name: str,
        event: Mapping[str, object],
        device_state: Mapping[str, object],
        output_status: Mapping[str, str],
    ) -> None:
        """Project confirmed source, output and measurement state for both SMUs."""
        for channel in ("A", "B"):
            record = device_state.get(f"channel_{channel}")
            actual = record.get("actual") if isinstance(record, Mapping) else None
            if isinstance(actual, Mapping):
                self._execution_readbacks[channel] = dict(actual)
            state = output_status.get(f"keithley.{channel}")
            if state == "on" and (not self._output_state_known[channel] or not self._output_states[channel]):
                self._set_channel_output(channel, True)
            elif state == "off" and (not self._output_state_known[channel] or self._output_states[channel]):
                self._set_channel_output(channel, False)
            elif state == "unknown" and self._output_state_known[channel]:
                self._set_channel_output_unknown(channel)

        if event_name in {"action_started", "manual_stage_waiting"}:
            channel_hint = event.get("channel")
            if channel_hint in {"A", "B"}:
                self.channel.setCurrentText(str(channel_hint))
            setpoints = event.get("setpoints_si")
            if isinstance(setpoints, Mapping):
                for target in setpoints:
                    parts = str(target).split(".")
                    if len(parts) >= 3 and parts[0] == "keithley" and parts[1] in {"A", "B"}:
                        self.channel.setCurrentText(parts[1])
                        break
        self._render_execution_channel(self.channel.currentText())

        for channel in ("A", "B"):
            record = device_state.get(f"measurement_{channel}")
            actual = record.get("actual") if isinstance(record, Mapping) else None
            if not isinstance(actual, Mapping):
                continue
            if self._execution_measurement_records.get(channel) == record:
                continue
            measurement = self._execution_measurement(channel, actual)
            if measurement is not None:
                self._execution_measurement_records[channel] = deepcopy(dict(record))
                self._update_channel_measurement(measurement, recorded_at_utc=record.get("recorded_at_utc"))

    def _render_execution_channel(self, channel: str) -> None:
        actual = self._execution_readbacks.get(channel, {})
        render = (channel, actual)
        if self._last_execution_render == render:
            return
        self._last_execution_render = deepcopy(render)
        mode = actual.get("mode")
        self.apply_execution_readback(
            channel,
            mode=(
                mode
                if isinstance(mode, str)
                and mode in {"current", "voltage", "measure_only"}
                else None
            ),
            source_level_si=self._execution_number(actual.get("source_level_si")),
            compliance_si=self._execution_number(actual.get("compliance_si")),
        )
        if channel != self.channel.currentText():
            return
        source_dimension = DIMENSION_VOLTAGE if mode == "voltage" else DIMENSION_CURRENT
        controls = (self.nplc, self.settle, self.source_range, self.source_autorange,
                    self.measure_voltage_autorange, self.measure_voltage_range,
                    self.measure_current_autorange, self.measure_current_range)
        blockers = [QSignalBlocker(control) for control in controls]
        try:
            nplc = self._execution_number(actual.get("nplc"))
            if nplc is not None:
                self.nplc.setText(f"{nplc:.9g}")
            settling = self._execution_number(actual.get("settle_time_s"))
            if settling is not None:
                self.settle.setText(format_quantity_auto(settling, DIMENSION_TIME))
            sense = actual.get("sense_mode")
            self.configuration_panel.confirmed_sense.setText(str(sense) if sense is not None else "Unknown")
            ranges = {**actual, **actual.get("range_readback", {})}
            for name, dimension in (("source", source_dimension), ("measure_voltage", DIMENSION_VOLTAGE), ("measure_current", DIMENSION_CURRENT)):
                autorange = ranges.get(f"{name}_autorange")
                range_value = self._execution_number(ranges.get(f"{name}_range_si"))
                if isinstance(autorange, bool):
                    getattr(self, f"{name}_autorange").setChecked(autorange)
                if autorange is True:
                    getattr(self, f"{name}_range").setText("AUTO")
                elif range_value is not None:
                    getattr(self, f"{name}_range").setText(format_quantity_auto(range_value, dimension))
        finally:
            del blockers

    @staticmethod
    def _execution_number(value: object) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        number = float(value)
        return number if math.isfinite(number) else None

    @classmethod
    def _execution_measurement(
        cls, channel: str, actual: Mapping[str, object]
    ) -> KeithleyMeasurement | None:
        voltage = cls._execution_number(actual.get("voltage_v"))
        current = cls._execution_number(actual.get("current_a"))
        power = cls._execution_number(actual.get("power_w"))
        if voltage is None or current is None or power is None:
            return None
        return KeithleyMeasurement(
            channel=channel,  # type: ignore[arg-type]
            voltage_v=voltage,
            current_a=current,
            power_w=power,
            output_enabled=bool(actual.get("output_enabled", False)),
            measurement_path_connected=bool(
                actual.get("measurement_path_connected", True)
            ),
            compliance_detected=bool(actual.get("compliance_detected", False)),
            compliance_stop_required=bool(
                actual.get("compliance_stop_required", False)
            ),
        )

    def set_execution_controlled(self, controlled: bool) -> None:
        if controlled and not getattr(self, "_execution_controlled", False):
            self._remember_source_values()
            self._execution_readbacks.clear()
            self._execution_measurement_records.clear()
            self._last_execution_render = None
        self._execution_controlled = controlled
        self.channel.setProperty("executionReadOnlyNavigation", True)
        self.execution_badge.setVisible(controlled)
        self.configuration_panel.form.setRowVisible(self.configuration_panel.nplc_field, controlled)
        self.configuration_panel.form.setRowVisible(self.configuration_panel.confirmed_sense, controlled)

    def _field_reservation_changed(self, reserved: bool) -> None:
        if reserved == self._controller_reserved:
            return
        self._controller_reserved = reserved
        checkboxes = (self.live_channel_a, self.live_channel_b)
        if reserved:
            self._reserved_live_selection = tuple(box.isChecked() for box in checkboxes)
            self._reservation_form_enabled = self.configuration_panel.isEnabled()
            self._live_timer.stop()
            self._auto_enable_channel = None
            self._deferred_compliance.clear()
        for box, checked in zip(checkboxes, self._reserved_live_selection):
            with QSignalBlocker(box):
                box.setChecked(False if reserved else checked)
        self.configuration_panel.setEnabled(False if reserved else self._reservation_form_enabled)
        self._update_output_readiness()
        self._update_live_controls()
        if not reserved:
            self._live_selection_changed(False)

    def _project_field_policies(self, policies: object) -> None:
        if not isinstance(policies, Mapping):
            return
        for channel, policy in policies.items():
            if channel not in self.channel_cards or policy not in {"stop", "warn_clamp", "skip"}:
                continue
            self._compliance_policy[channel] = policy
            self._stop_on_compliance[channel] = policy == "stop"
        self._update_output_readiness()

    @staticmethod
    def _scroll_widget(content: QWidget) -> ScrollArea:
        content.setMinimumWidth(0)
        content.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Preferred,
        )
        scroll = ScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(content)
        return scroll

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        compact = event.size().width() < 1000
        if self._workspace_compact == compact:
            return
        self._workspace_compact = compact
        self.source_scroll.setMinimumWidth(0 if compact else 430)
        self.configuration_panel.update_form_wrap_policy()
        self.workspace_splitter.setOrientation(
            Qt.Orientation.Vertical if compact else Qt.Orientation.Horizontal
        )
        self.history_layout.setDirection(
            QBoxLayout.Direction.TopToBottom
            if compact
            else QBoxLayout.Direction.LeftToRight
        )
        self.workspace_splitter.setSizes(
            [380, 420] if compact else [450, 910]
        )

    def _register_detachable_panel(
        self, key: str, panel: QWidget, title: str
    ) -> QWidget:
        slot = QWidget(self)
        slot.setObjectName(f"keithleyPanelSlot_{key}")
        slot_layout = QVBoxLayout(slot)
        slot_layout.setContentsMargins(0, 0, 0, 0)
        slot_layout.setSpacing(0)
        slot_layout.addWidget(panel)
        self._panel_slots[key] = slot
        self._panel_titles[key] = title
        self._panel_widgets[key] = panel
        return slot

    def _panel_float_button(self, key: str, parent: QWidget) -> TransparentToolButton:
        button = TransparentToolButton(FluentIcon.FULL_SCREEN, parent)
        button.setObjectName(f"keithleyFloatButton_{key}")
        button.setFixedSize(28, 28)
        button.setToolTip("Open this panel in a separate floating window")
        button.setAccessibleName("Open panel in a floating window")
        button.clicked.connect(
            lambda _checked=False, panel_key=key: self._toggle_panel_floating(panel_key)
        )
        self._panel_float_buttons[key] = button
        return button

    def _toggle_panel_floating(self, key: str) -> None:
        if key in self._floating_panels:
            self._dock_panel(key)
        else:
            self._detach_panel(key)

    def _detach_panel(self, key: str) -> None:
        floating = self._floating_panels.get(key)
        if floating is not None:
            floating.show()
            floating.raise_()
            floating.activateWindow()
            return
        panel = self._panel_widgets[key]
        slot = self._panel_slots[key]
        slot.layout().removeWidget(panel)
        placeholder = CardWidget(slot)
        placeholder.setObjectName("keithleyFloatingPlaceholder")
        placeholder_layout = QVBoxLayout(placeholder)
        placeholder_layout.setContentsMargins(14, 12, 14, 12)
        placeholder_layout.addWidget(StrongBodyLabel(self._panel_titles[key], placeholder))
        note = BodyLabel("This panel is open in a separate window.", placeholder)
        note.setObjectName("muted")
        placeholder_layout.addWidget(note)
        restore = PushButton("Restore panel", placeholder)
        restore.clicked.connect(
            lambda _checked=False, panel_key=key: self._dock_panel(panel_key)
        )
        placeholder_layout.addWidget(restore)
        placeholder_layout.addStretch(1)
        slot.layout().addWidget(placeholder)
        self._panel_placeholders[key] = placeholder

        floating = _KeithleyFloatingPanelWindow(
            self._panel_titles[key], panel, self
        )
        floating.closed.connect(
            lambda panel_key=key: self._dock_panel(panel_key, close_window=False)
        )
        self._floating_panels[key] = floating
        button = self._panel_float_buttons[key]
        button.setIcon(FluentIcon.BACK_TO_WINDOW)
        button.setToolTip("Restore this panel to the Keithley page")
        button.setAccessibleName("Restore panel to the Keithley page")
        floating.show()
        floating.raise_()
        floating.activateWindow()

    def _dock_panel(self, key: str, *, close_window: bool = True) -> None:
        floating = self._floating_panels.pop(key, None)
        if floating is None:
            return
        panel = self._panel_widgets[key]
        if floating.layout() is not None:
            floating.layout().removeWidget(panel)
        placeholder = self._panel_placeholders.pop(key, None)
        if placeholder is not None:
            self._panel_slots[key].layout().removeWidget(placeholder)
            placeholder.deleteLater()
        self._panel_slots[key].layout().addWidget(panel)
        button = self._panel_float_buttons[key]
        button.setIcon(FluentIcon.FULL_SCREEN)
        button.setToolTip("Open this panel in a separate floating window")
        button.setAccessibleName("Open panel in a floating window")
        if close_window:
            floating.close()
        floating.deleteLater()

    def _build_keithley_history_panel(self, channel: str) -> CardWidget:
        panel = CardWidget()
        panel.setObjectName("keithleyChannelCard")
        panel_layout = QVBoxLayout(panel)
        panel_layout.setContentsMargins(7, 6, 7, 6)
        panel_layout.setSpacing(4)
        header = QHBoxLayout()
        title = StrongBodyLabel(f"Channel {channel}")
        title.setObjectName("keithleyHistoryTitle")
        last_update = CaptionLabel("No measurements yet", panel)
        last_update.setObjectName("keithleyLastUpdate")
        self.last_update_labels[channel] = last_update
        metric = ComboBox()
        metric.addItem("DC resistance |V/I|", userData=("resistance", "Resistance", "Ω"))
        metric.addItem("Voltage", userData=("voltage", "Voltage", "V"))
        metric.addItem("Current", userData=("current", "Current", "A"))
        metric.addItem("Power V×I", userData=("power", "Power", "W"))
        clear = PushButton("Clear history")
        clear.setProperty("compact", True)
        metric.setFixedHeight(28)
        clear.setFixedHeight(28)
        header.addWidget(title)
        header.addWidget(last_update)
        header.addStretch(1)
        header.addWidget(metric)
        header.addWidget(clear)
        plot_settings_btn = TransparentToolButton(FluentIcon.SETTING, panel)
        plot_settings_btn.setToolTip("Configure rolling plot time window (min 10 s)")
        plot_settings_btn.clicked.connect(self._open_plot_settings_dialog)
        header.addWidget(plot_settings_btn)
        header.addWidget(self._panel_float_button(f"plot_{channel}", panel))
        panel_layout.addLayout(header)
        note = BodyLabel(
            f"Rolling {int(round(self._history_window_s))} s history  •  DC resistance |V/I|  •  not complex impedance"
        )
        note.setObjectName("keithleyHistoryNote")
        panel_layout.addWidget(note)
        self._history_notes[channel] = note
        plot = SpectrumPlotWidget(legend=False, compact_toolbar=True, preferred_height=170)
        plot.setMinimumHeight(110)
        plot.set_title(f"Channel {channel} — DC resistance")
        plot.set_labels(x="Elapsed time", x_unit="s", y="Resistance", y_unit="Ω")
        plot.status_changed.connect(self.status.emit)
        panel_layout.addWidget(plot, 1)
        iv_plot = KeithleyTwinAxisPlotWidget(channel, parent=panel, preferred_height=140)
        iv_plot.setMinimumHeight(100)
        panel_layout.addWidget(iv_plot, 1)
        iv_plot.set_x_link(plot.plot)
        self.history_widgets[channel] = {
            "plot": plot,
            "iv_plot": iv_plot,
            "metric": metric,
            "clear": clear,
        }
        metric.currentIndexChanged.connect(
            lambda _index, selected=channel: self._refresh_keithley_history_plot(selected)
        )
        clear.clicked.connect(
            lambda _checked=False, selected=channel: self._clear_keithley_history(selected)
        )
        return panel

    def _refresh_keithley_history_plot(self, channel: str) -> None:
        controls = self.history_widgets[channel]
        plot = controls["plot"]
        metric = controls["metric"]
        iv_plot = controls.get("iv_plot")
        if not isinstance(plot, SpectrumPlotWidget) or not isinstance(metric, ComboBox):
            return
        key, caption, unit = metric.currentData()
        history = self._measurement_history[channel]
        plot.set_title(f"Channel {channel} — {caption}")
        plot.set_labels(x="Elapsed time", x_unit="s", y=caption, y_unit=unit)
        x_pts = [point["elapsed_s"] for point in history]
        y_pts = [point[key] for point in history]
        plot.set_trace(
            f"CH {channel} {caption}",
            x_pts,
            y_pts,
            color="#00a67d" if channel == "A" else "#2196f3",
            primary=True,
            show_points=(len(history) <= 80),
        )
        comp_pts_x = [
            point["elapsed_s"]
            for point in history
            if point.get("compliance", False) and math.isfinite(point[key])
        ]
        comp_pts_y = [
            point[key]
            for point in history
            if point.get("compliance", False) and math.isfinite(point[key])
        ]
        plot.set_compliance_points(comp_pts_x, comp_pts_y)

        # The history keeps elapsed seconds from the start of this page.  Move
        # the visible viewport with the rolling retention window; otherwise
        # points collected after 30 s remain in the data model but drift out of
        # the original 0–30 s view.
        latest_elapsed_s = history[-1]["elapsed_s"] if history else 0.0
        x_min = max(0.0, latest_elapsed_s - self._history_window_s)
        x_max = max(self._history_window_s, latest_elapsed_s)
        plot.plot.setXRange(
            x_min,
            x_max,
            padding=0,
        )
        if isinstance(iv_plot, KeithleyTwinAxisPlotWidget):
            voltages = [point["voltage"] for point in history]
            currents = [point["current"] for point in history]
            comp_mask = [bool(point.get("compliance", False)) for point in history]
            iv_plot.set_data(x_pts, voltages, currents, compliance_mask=comp_mask)
            iv_plot.set_x_range(x_min, x_max)

    def _clear_keithley_history(self, channel: str) -> None:
        self._measurement_history[channel].clear()
        self.last_update_labels[channel].setText("No measurements yet")
        plot = self.history_widgets[channel]["plot"]
        if isinstance(plot, SpectrumPlotWidget):
            plot.clear()
        iv_plot = self.history_widgets[channel].get("iv_plot")
        if isinstance(iv_plot, KeithleyTwinAxisPlotWidget):
            iv_plot.clear()
        self.status.emit(f"Keithley CH {channel} measurement history cleared")

    def _open_plot_settings_dialog(self) -> None:
        dialog = KeithleyPlotSettingsDialog(self._history_window_s, self)
        if dialog.exec():
            new_window = dialog.window_seconds()
            self.set_plot_history_window(new_window)

    def set_plot_history_window(self, window_s: float) -> None:
        window_s = max(10.0, float(window_s))
        self._history_window_s = window_s
        settings = QSettings("LabControl", "LabControl")
        settings.setValue("keithley/plot_history_window_s", window_s)
        for _ch, note in self._history_notes.items():
            note.setText(
                f"Rolling {int(round(window_s))} s history  •  DC resistance |V/I|  •  not complex impedance"
            )
        for channel in ("A", "B"):
            history = self._measurement_history.get(channel)
            if history:
                latest_elapsed_s = history[-1]["elapsed_s"]
                cutoff = latest_elapsed_s - window_s
                if cutoff > 0:
                    history[:] = [p for p in history if p["elapsed_s"] >= cutoff]
            self._refresh_keithley_history_plot(channel)
        self.status.emit(f"Keithley plot history window set to {int(round(window_s))} s")

    def _build_channel_card(self, channel: str) -> CardWidget:
        card = CardWidget()
        card.setObjectName("keithleyChannelCard")
        card.setProperty("selected", False)
        card.setMaximumHeight(180)
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(8, 6, 8, 6)
        card_layout.setSpacing(4)
        header = QHBoxLayout()
        name = StrongBodyLabel(f"CHANNEL {channel}")
        name.setObjectName("keithleyCardTitle")
        disabled_badge = CaptionLabel("DISABLED IN PROFILE", card)
        disabled_badge.setObjectName("keithleyChannelDisabledBadge")
        disabled_badge.setVisible(
            not self._station_settings.keithley.safety.channels[channel].enabled
        )
        led = BodyLabel("●")
        led.setObjectName("keithleyOutputLed")
        output = BodyLabel("OUTPUT UNKNOWN")
        output.setObjectName("keithleyOutputState")
        header.addWidget(name)
        header.addWidget(disabled_badge)
        header.addStretch(1)
        header.addWidget(led)
        header.addWidget(output)
        header.addWidget(self._panel_float_button(f"channel_{channel}", card))
        card_layout.addLayout(header)
        meters = QGridLayout()
        values: dict[str, QLabel] = {}
        definitions = (
            ("voltage", "VOLTAGE", "V"),
            ("current", "CURRENT", "A"),
            ("resistance", "RESISTANCE (derived V/I)", "Ω"),
            ("power", "POWER (derived V×I)", "W"),
        )
        for index, (key, caption, unit) in enumerate(definitions):
            tile = CardWidget()
            tile.setObjectName("keithleyMeterTile")
            tile_layout = QVBoxLayout(tile)
            tile_layout.setContentsMargins(7, 3, 7, 3)
            tile_layout.setSpacing(1)
            caption_label = CaptionLabel(caption)
            caption_label.setObjectName("muted")
            value = StrongBodyLabel(f"— {unit}")
            value.setObjectName("keithleyMeterValue")
            tile_layout.addWidget(caption_label)
            tile_layout.addWidget(value)
            meters.addWidget(tile, 0, index)
            values[key] = value
        card_layout.addLayout(meters)
        footer = QHBoxLayout()
        compliance = BodyLabel("COMPLIANCE: clear")
        compliance.setObjectName("keithleyComplianceClear")
        select = PushButton(f"Select CH {channel}")
        select.setProperty("compact", True)
        select.clicked.connect(lambda _checked=False, ch=channel: self.channel.setCurrentText(ch))
        measure = PushButton(f"Measure CH {channel}")
        measure.setProperty("compact", True)
        measure.clicked.connect(lambda _checked=False, ch=channel: self.request_measurement(ch))
        dut_isolation = PushButton("Disconnect / connect DUT…")
        dut_isolation.setProperty("compact", True)
        dut_isolation.setMinimumWidth(130)
        dut_isolation.clicked.connect(
            lambda _checked=False, ch=channel: self.request_dut_isolation(ch)
        )
        output_on_action = PushButton("OUTPUT ON")
        output_on_action.setCheckable(True)
        output_off_action = PushButton("OUTPUT OFF")
        for button in (output_on_action, output_off_action):
            button.setProperty("compact", True)
        output_on_action.setObjectName("keithleyOutputOnButton")
        output_off_action.setObjectName("outputOffButton")
        output_on_action.clicked.connect(
            lambda _checked=False, ch=channel: self._request_channel_output(ch, True)
        )
        output_off_action.clicked.connect(
            lambda _checked=False, ch=channel: self._request_channel_output(ch, False)
        )
        footer.addWidget(compliance)
        compliance_policy_combo = ComboBox()
        compliance_policy_combo.addItem("Stop on compliance", userData="stop")
        compliance_policy_combo.addItem("Warn & clamp (highlight red)", userData="warn_clamp")
        compliance_policy_combo.addItem("Skip compliance (legacy)", userData="skip")
        compliance_policy_combo.setFixedHeight(28)
        current_policy = self._compliance_policy.get(
            channel,
            "stop" if self._stop_on_compliance.get(channel, False) else "warn_clamp",
        )
        for i in range(compliance_policy_combo.count()):
            if compliance_policy_combo.itemData(i) == current_policy:
                compliance_policy_combo.setCurrentIndex(i)
                break
        compliance_policy_combo.currentIndexChanged.connect(
            lambda idx, ch=channel: self._set_compliance_policy(
                ch, self.channel_cards[ch]["compliance_policy_combo"].currentData()
            )
        )
        footer.addWidget(compliance_policy_combo)
        stop_compliance_toggle = _CompliancePolicyToggleProxy(compliance_policy_combo, card)
        footer.addStretch(1)
        card_layout.addLayout(footer)
        channel_actions = QHBoxLayout()
        channel_actions.setSpacing(4)
        channel_actions.addWidget(select)
        channel_actions.addWidget(measure)
        channel_actions.addWidget(dut_isolation)
        card_layout.addLayout(channel_actions)
        output_footer = QHBoxLayout()
        output_footer.setSpacing(4)
        output_footer.addStretch(1)
        output_footer.addWidget(output_on_action)
        output_footer.addWidget(output_off_action)
        for button in (
            select,
            measure,
            dut_isolation,
            output_on_action,
            output_off_action,
        ):
            button.setFixedHeight(28)
        card_layout.addLayout(output_footer)
        recovery_footer = QHBoxLayout()
        recovery_footer.setSpacing(4)
        recovery_footer.addStretch(1)
        restore_compliance = PushButton("Restore previous setpoint")
        keep_off_compliance = PushButton("Keep OFF / edit new setpoint")
        for button in (restore_compliance, keep_off_compliance):
            button.setProperty("compact", True)
            button.setFixedHeight(26)
            button.setVisible(False)
        restore_compliance.clicked.connect(
            lambda _checked=False, ch=channel: self._request_compliance_recovery(
                ch, "restore_previous"
            )
        )
        keep_off_compliance.clicked.connect(
            lambda _checked=False, ch=channel: self._request_compliance_recovery(
                ch, "keep_off"
            )
        )
        recovery_footer.addWidget(restore_compliance)
        recovery_footer.addWidget(keep_off_compliance)
        card_layout.addLayout(recovery_footer)
        self.channel_cards[channel] = {
            "card": card,
            "led": led,
            "disabled_badge": disabled_badge,
            "output": output,
            "compliance": compliance,
            "compliance_policy_combo": compliance_policy_combo,
            "stop_compliance_toggle": stop_compliance_toggle,
            "select": select,
            "measure": measure,
            "dut_isolation": dut_isolation,
            "output_on_action": output_on_action,
            "output_off_action": output_off_action,
            "restore_compliance": restore_compliance,
            "keep_off_compliance": keep_off_compliance,
            **values,
        }
        return card

    @staticmethod
    def _set_help(widget: QWidget, title: str, text: str) -> None:
        help_text = f"<b>{title}</b><br>{text}"
        widget.setToolTip(help_text)
        widget.setToolTipDuration(25_000)
        widget.setWhatsThis(help_text)
        widget.setAccessibleDescription(f"{title}. {text}")

    def _install_keithley_help(
        self,
        *,
        measure: QPushButton,
        output_toggle: QPushButton,
    ) -> None:
        help_items = {
            self.channel: ("Channel", "Selects SMU channel A or B. Both channels are electrically independent and have separate source values, measurements and safety limits."),
            self.mode: ("Source mode", "Current forces the Source current and uses Voltage limit (compliance) as its protection. Voltage forces the Source voltage and uses Current limit (compliance). Measure only does not program or enable a source."),
            self.level: ("Source value", "The quantity Keithley actively tries to force. In Current mode this is current; in Voltage mode this is voltage. MIN/MAX are the configured laboratory range for this programmed value."),
            self.compliance: ("Opposite-quantity safety limit", "The protection limit shown directly below the source setpoint. Current mode exposes Voltage limit (compliance); Voltage mode exposes Current limit (compliance). Reaching it means the requested source value cannot be maintained."),
            self.nplc: ("NPLC", "Number of power-line cycles integrated for one measurement. Higher values reduce noise but make readings slower. For 50 Hz mains, NPLC 1 integrates for approximately 20 ms."),
            self.settle: ("Software settling time", "Application wait used for generated recipe points and ramp dwell. It does not program source.delay or measure.delay. Explicit Wait blocks have their own duration."),
            self.advanced_ranges_button: ("Advanced source settings", "Opens a draft settings window without blocking the main window. Changes take effect only after Apply settings. Source autorange follows the station policy; measurement autorange is selected separately."),
            self.source_autorange: ("Source autorange", "Controlled only in Settings, separately for A and B. OFF requires a fixed source range. Actual instrument state is shown by readback."),
            self.source_range: ("Manual source range", "Maximum magnitude supported by the selected fixed source range. A fixed range is mandatory when source autorange is OFF. A manual value does not set the output; it selects instrument resolution/headroom."),
            self.measure_voltage_autorange: ("Voltage measurement autorange", "Automatically selects the voltage measurement range. Usually the safest default when the expected voltage is not precisely known."),
            self.measure_voltage_range: ("Voltage measurement range", "Fixed voltage measurement range used only when voltage autorange is disabled. It is not Voltage compliance and does not energize the output."),
            self.measure_current_autorange: ("Current measurement autorange", "Automatically selects the current measurement range. It changes measurement range, not the sourced current or compliance."),
            self.measure_current_range: ("Current measurement range", "Fixed current measurement range used only when current autorange is disabled. It is not Current compliance."),
            measure: ("Measure selected channel", "Reads voltage and current from the selected SMU channel. Power and resistance shown in the cards are calculated from those I/V readings."),
            output_toggle: ("OUTPUT ON/OFF", "ON validates the visible values against MIN/MAX, configures with OUTPUT OFF, verifies readback and then energizes the terminals. OFF disables the selected output immediately and verifies readback."),
            self.live_control_switch: ("Live control", "When enabled, parameter changes (source level, compliance) are immediately sent to the connected Keithley (whether OUTPUT is ON or OFF). When disabled, parameters can be edited safely offline without sending commands."),
            self.live_channel_a: ("Live channel A", "Continuously requests I/V readings from channel A. It never enables an output, but it does generate instrument traffic."),
            self.live_channel_b: ("Live channel B", "Continuously requests I/V readings from channel B. It never enables an output, but it does generate instrument traffic."),
            self.live_interval: ("Live request interval", "Time between read requests. With both channels selected, A and B alternate, so each channel updates approximately every two request intervals."),
            self.live_timing: ("Effective live timing", "Shows both the request interval and the effective update period for each selected channel."),
            self.ramp_target: ("Ramp target", "Final Current or Voltage source level. It is validated against the channel laboratory limits and active DUT envelope before any command is sent."),
            self.ramp_step: ("Maximum ramp step", "Largest allowed change between adjacent source points. The adapter rejects values above the configured ramp_current_step_max or ramp_voltage_step_max."),
            self.ramp_settle: ("Ramp dwell", "Time allowed after every source step before the atomic I/V safety measurement."),
            self.ramp_deadline: ("Ramp deadline", "Maximum wall-clock time for the complete operation. Timeout triggers a best-effort OFF of both SMU outputs."),
            self.ramp_preview_button: ("Preview ramp", "Calculates the finite point sequence without contacting the instrument. Execution still queries the actual starting source level."),
            self.ramp_execute_button: ("Ramp active output", "Changes an already enabled source through bounded points. It never turns an output on; every point measures I/V and trips OFF on failure."),
            self.apply_configuration_button: ("Apply and verify with OUTPUT OFF", "Validates every visible value and unit, forces the selected channel OUTPUT OFF, writes the complete source and measurement configuration, and reads every instrument-programmable parameter back. Software settling time is validated locally. This action never enables OUTPUT."),
            self.read_configuration_button: ("Read settings from device", "Queries the complete active configuration of channels A and B and opens a read-only comparison. Only print(...) TSP queries are sent; no setting or OUTPUT state is changed."),
        }
        for widget, (title, description) in help_items.items():
            self._set_help(widget, title, description)

        for channel, card in self.channel_cards.items():
            self._set_help(card["card"], f"Channel {channel} overview", "Live overview of this channel. Voltage and current are direct readings; resistance and power are derived from the latest I/V pair.")
            self._set_help(card["led"], f"Channel {channel} output LED", "The indicator is lit only for confirmed OUTPUT ON. Grey means OUTPUT OFF, unknown, or disconnected; use the adjacent text to distinguish those states.")
            self._set_help(card["disabled_badge"], f"Channel {channel} disabled state", "Indicates whether this channel is enabled or disabled in Station Settings.")
            self._set_help(card["output"], f"Channel {channel} output state", "Shows the last state confirmed by a successful connect, configure, enable, ramp-off or compliance-stop operation.")
            self._set_help(card["restore_compliance"], "Restore previous setpoint", "Reconfigures this channel with the last measured non-compliance setpoint while keeping OUTPUT OFF. You must apply and explicitly enable it again.")
            self._set_help(card["keep_off_compliance"], "Keep channel OFF", "Acknowledges this channel's compliance stop and leaves OUTPUT OFF so you can edit a new safe setpoint. It never enables an output.")
            self._set_help(card["voltage"], "Measured voltage", "Direct voltage reading returned by Keithley for this channel.")
            self._set_help(card["current"], "Measured current", "Direct current reading returned by Keithley for this channel.")
            self._set_help(card["resistance"], "Derived resistance", "Calculated as |V/I| from the latest reading. It is not a dedicated resistance measurement and becomes infinity when current is effectively zero.")
            self._set_help(card["power"], "Derived power", "Calculated as V × I from the latest reading. Sign describes source/load direction; magnitude describes electrical power.")
            self._set_help(card["compliance"], "Compliance indicator", "ACTIVE means the measured opposite quantity reached the programmed compliance threshold. The safety policy may immediately disable outputs.")
            self._set_help(card["compliance_policy_combo"], "Compliance policy", "Per-channel policy: 'Stop on compliance' turns OUTPUT OFF on compliance; 'Warn & clamp' leaves the channel energized under the hardware limit, highlights compliance points in red, and blocks setpoint increases; 'Skip compliance (legacy)' allows full legacy operation without stopping or blocking.")
            self._set_help(card["stop_compliance_toggle"], "Stop on compliance", "Per-channel policy: Stop commands OUTPUT OFF on compliance; Warn & clamp leaves output on under limit with red markers; Skip compliance allows legacy unblocked operation.")
            self._set_help(card["select"], f"Select channel {channel}", "Makes this channel active in the configuration form without changing its electrical output.")
            self._set_help(card["measure"], f"Measure channel {channel}", "Requests one voltage/current reading for this channel without enabling its output.")
            self._set_help(card["dut_isolation"], f"Disconnect or connect channel {channel} DUT", "Available only with confirmed OUTPUT OFF. It opens this channel relay in HIGH-Z, waits while you physically disconnect or connect the DUT, then restores and verifies NORMAL mode.")
            self._set_help(card["output_on_action"], f"Channel {channel} OUTPUT ON", "Validates and confirms the visible source settings, configures with OUTPUT OFF, verifies readback and only then energizes this channel.")
            self._set_help(card["output_off_action"], f"Channel {channel} OUTPUT OFF", "Disables this channel immediately and verifies the hardware readback. OUTPUT OFF is never blocked by audit health.")
        self.workspace_splitter.setToolTip(
            "Source controls and independent A/B time histories remain visible together. "
            "Resistance is derived as |V/I| and is not complex AC impedance."
        )

    def _selected_channel_changed(self, selected: str) -> None:
        for channel, widgets in self.channel_cards.items():
            card = widgets["card"]
            card.setProperty("selected", channel == selected)
            card.style().unpolish(card)
            card.style().polish(card)
        self.output_toggle.blockSignals(True)
        self.output_toggle.setChecked(self._output_states[selected])
        self.output_toggle.blockSignals(False)
        self._style_output_toggle(self._output_states[selected])
        self._update_output_readiness()
        if self.execution_badge.isVisible():
            self._render_execution_channel(selected)

    def _device_is_output_ready(self) -> bool:
        return self._device_state_value in {
            "CONNECTED",
            "VERIFIED",
            "ACTIVE",
            "OUTPUT OFF",
            "OUTPUT ON",
            "COMPLIANCE",
        }

    def _output_prerequisites(
        self, channel: str | None = None
    ) -> tuple[bool, list[str]]:
        channel = channel or self.channel.currentText()
        safety = self._station_settings.keithley.safety
        checks = [
            (not self._controller_reserved, "instrument available for manual control"),
            (safety.allow_output_enable, "Keithley output permission enabled"),
            (safety.channels[channel].enabled, f"channel {channel} enabled"),
            (self._device_is_output_ready(), "device connected and verified"),
        ]
        return all(value for value, _label in checks), [
            f"{'✓' if value else '✕'} {label}" for value, label in checks
        ]

    def _output_readiness_guidance(self, channel: str) -> str:
        steps: list[str] = []
        if not self._station_settings.keithley.connection.resource:
            steps.append(
                "configure and save the Keithley VISA resource in Discovery or Settings"
            )
        if not self._device_is_output_ready():
            steps.append(
                "use Instrument connection at the top of this page and click Connect"
            )
        if not self._station_settings.keithley.safety.channels[channel].enabled:
            steps.append(f"enable channel {channel} in station settings")
        if not self._station_settings.keithley.safety.allow_output_enable:
            steps.append("enable Keithley output permission in station settings")
        if steps:
            return "To enable OUTPUT: " + "; then ".join(steps) + "."
        return (
            "Ready. OUTPUT ON will configure with terminals OFF, enable the selected "
            "channel, and verify the instrument readback."
        )

    def _update_output_readiness(self) -> None:
        if not hasattr(self, "output_readiness"):
            return
        selected_channel = self.channel.currentText()
        ready, checks = self._output_prerequisites(selected_channel)
        selected_compliance = selected_channel in self._compliance_channels
        selected_warning = selected_channel in self._compliance_warning_channels
        selected_recovery_pending = self._compliance_recovery_pending[selected_channel]
        recovery_blocked = selected_compliance or selected_recovery_pending
        self.output_readiness.setText(
            (
                f"Safety stop: CH {selected_channel} COMPLIANCE; OUTPUT is OFF. "
                "Choose a recovery action."
                if selected_compliance
                else "Confirming channel OUTPUT OFF; no output will be enabled."
                if selected_recovery_pending
                else f"COMPLIANCE ACTIVE on CH {selected_channel}; hardware limit reached."
                if selected_warning
                else "Output readiness: " + " • ".join(checks)
            )
        )
        self.output_guidance.setText(
            (
                f"CH {selected_channel} is locked after COMPLIANCE. Restore the "
                "previous setpoint or keep it OFF and edit a new one."
                if selected_compliance
                else "Confirming channel OUTPUT OFF; no output will be enabled."
                if selected_recovery_pending
                else "Decrease the source value to clear compliance; further increases are blocked."
                if selected_warning
                else self._output_readiness_guidance(selected_channel)
            )
        )
        self.output_toggle.setEnabled(
            not self._controller_reserved and not recovery_blocked
            and (ready or self._output_states[self.channel.currentText()])
        )
        configure_pending = "configure" in self._pending_channels
        configuration_mutation_pending = (
            self._controller_reserved or self._auto_enable_channel is not None
            or any(
                operation in self._pending_channels
                for operation in (
                    "configure",
                    "set_output",
                    "ramp_to_zero",
                    "ramp_to_level",
                )
            )
        )
        configuration_busy = configuration_mutation_pending or self._readback_pending
        dut_isolation_busy = self._dut_isolation_phase != "idle"
        target_apply_text = (
            "Applying & verifying…"
            if configure_pending
            else "Apply settings"
        )
        if self.apply_configuration_button.text() != target_apply_text:
            self.apply_configuration_button.setText(target_apply_text)
        target_apply_enabled = (
            self._device_is_output_ready()
            and not configuration_busy
            and not dut_isolation_busy
        )
        if self.apply_configuration_button.isEnabled() != target_apply_enabled:
            self.apply_configuration_button.setEnabled(target_apply_enabled)

        target_read_text = (
            "Reading device…"
            if self._readback_pending
            else "Read device…"
        )
        if self.read_configuration_button.text() != target_read_text:
            self.read_configuration_button.setText(target_read_text)
        target_read_enabled = (
            self._device_is_output_ready()
            and not configuration_busy
            and not dut_isolation_busy
        )
        if self.read_configuration_button.isEnabled() != target_read_enabled:
            self.read_configuration_button.setEnabled(target_read_enabled)
        for channel, card in self.channel_cards.items():
            channel_compliance = channel in self._compliance_channels
            channel_warning = channel in self._compliance_warning_channels
            channel_recovery_pending = self._compliance_recovery_pending[channel]
            combo = card.get("compliance_policy_combo")
            if combo is not None:
                combo.setEnabled(not self._controller_reserved and channel not in self._pending_compliance_policy)
                combo.blockSignals(True)
                target_policy = self._compliance_policy.get(
                    channel,
                    "stop" if self._stop_on_compliance.get(channel, False) else "warn_clamp",
                )
                for i in range(combo.count()):
                    if combo.itemData(i) == target_policy:
                        combo.setCurrentIndex(i)
                        break
                combo.blockSignals(False)
            card["stop_compliance_toggle"].setEnabled(
                not self._controller_reserved and channel not in self._pending_compliance_policy
            )
            if channel_warning and not channel_compliance:
                card["compliance"].setText(
                    "COMPLIANCE ACTIVE — OUTPUT CONTINUES (LIMIT REACHED)"
                )
            pending_enable = (
                self._auto_enable_channel == channel
                or self._readback_pending
                or channel_recovery_pending
                or any(
                    self._pending_channels.get(operation) == channel
                    for operation in ("configure", "set_output")
                )
            )
            channel_ready, channel_checks = self._output_prerequisites(channel)
            missing = "; ".join(
                item for item in channel_checks if item.startswith("✕")
            )
            # Keep the action clickable while a connected device is blocked
            # by the software profile.  The click is still rejected by
            # _output_toggled() before dispatch, but it can now explain the
            # exact unmet condition promised by the tooltip/readiness panel.
            card["output_on_action"].setEnabled(
                self._device_is_output_ready()
                and not self._controller_reserved
                and not channel_compliance
                and not pending_enable
                and not dut_isolation_busy
            )
            card["output_on_action"].setToolTip(
                (
                    "Ready: configure OFF → enable with readback."
                    if channel_ready
                    else "Click for the blocking condition: " + missing
                )
            )
            recovery_visible = channel_compliance or channel_recovery_pending
            card["card"].setMaximumHeight(230 if recovery_visible else 180)
            for recovery_button in (
                card["restore_compliance"],
                card["keep_off_compliance"],
            ):
                recovery_button.setVisible(recovery_visible)
                recovery_button.setEnabled(
                    channel_compliance and not channel_recovery_pending
                )
            card["restore_compliance"].setText(
                "Restoring previous setpoint…"
                if channel_recovery_pending
                else "Restore previous setpoint"
            )
            # A confirmed OFF or disconnected channel has no OFF action to
            # perform. An uncertain connected state still exposes best-effort
            # OFF regardless of profile, RBAC or audit health.
            confirmed_off = (
                self._output_state_known[channel]
                and not self._output_states[channel]
            )
            disconnected = self._device_state_value == "DISCONNECTED"
            card["output_off_action"].setEnabled(
                (not confirmed_off or pending_enable or self._controller_reserved)
                and not disconnected
                and not dut_isolation_busy
            )
            isolation_pending = (
                configuration_busy
                or self._measure_pending
                or self._ramp_pending
                or dut_isolation_busy
            )
            retry_normal = (
                self._dut_isolation_phase == "restore_failed"
                and self._dut_isolation_channel == channel
            )
            isolation_ready = (
                self._device_is_output_ready()
                and self._station_settings.keithley.safety.channels[channel].enabled
                and confirmed_off
                and (not isolation_pending or retry_normal)
            )
            card["dut_isolation"].setEnabled(isolation_ready)
            card["dut_isolation"].setText(
                "Retry NORMAL"
                if retry_normal
                else "Disconnect / connect DUT…"
            )
            if not self._device_is_output_ready():
                isolation_help = "Connect and verify Keithley first."
            elif not self._output_state_known[channel]:
                isolation_help = (
                    f"Channel {channel} OUTPUT must be known and confirmed OFF."
                )
            elif self._output_states[channel]:
                isolation_help = (
                    f"Turn channel {channel} OUTPUT OFF before handling the DUT."
                )
            elif retry_normal:
                isolation_help = (
                    f"Retry restoring channel {channel} relay mode to NORMAL."
                )
            elif isolation_pending:
                isolation_help = "Wait for the current Keithley operation to finish."
            else:
                isolation_help = (
                    f"Temporarily isolate channel {channel} in HIGH-Z while you "
                    "physically disconnect or connect its DUT."
                )
            card["dut_isolation"].setToolTip(isolation_help)

    def _device_state_changed(self, state: str) -> None:
        normalized = state.upper()
        self._device_state_value = normalized.replace("_", " ")
        if normalized == "DISCONNECTED":
            self._execution_readbacks.clear()
            self._execution_measurement_records.clear()
            self._last_execution_render = None
            self._latest_measurements.clear()
            self._latest_measurement_recorded_at.clear()
            self._last_configuration_readback = None
            self._last_configuration_readback_at = None
            self._confirmed_output_off_modes.clear()
            self._live_timer.stop()
            self._compliance_channels.clear()
            self._compliance_warning_channels.clear()
            self._compliance_block_levels.clear()
            self._compliance_block_modes.clear()
            self._compliance_recovery_available.clear()
            self._pending_recovery_choice.clear()
            self._pending_compliance_policy.clear()
            self._previous_compliance_policy.clear()
            default_policy = (
                getattr(self._station_settings.keithley.safety, "compliance_policy", None)
                or ("stop" if bool(self._station_settings.keithley.safety.stop_on_compliance) else "warn_clamp")
            )
            default_stop = (default_policy == "stop")
            self._stop_on_compliance.update({"A": default_stop, "B": default_stop})
            self._compliance_policy.update({"A": default_policy, "B": default_policy})
            for channel in ("A", "B"):
                self._compliance_recovery_pending[channel] = False
            for checkbox in (self.live_channel_a, self.live_channel_b):
                checkbox.setChecked(False)
            self._configured_channels.clear()
            self._output_states = {"A": False, "B": False}
            self._output_state_known = {"A": False, "B": False}
            self.output_toggle.blockSignals(True)
            self.output_toggle.setChecked(False)
            self.output_toggle.blockSignals(False)
            self._style_output_toggle(False)
            for channel in ("A", "B"):
                self._set_channel_output_unknown(channel)
        elif normalized == "COMPLIANCE":
            # The following measurement/result or operation error identifies
            # which channel tripped. Do not mutate either card here: the other
            # channel may still be energized and must remain usable.
            self.status.emit(
                "Keithley compliance reported; identifying the affected channel"
            )
        elif normalized == "OUTPUT_OFF":
            self._output_state_known = {"A": True, "B": True}
            self._output_states = {"A": False, "B": False}
            for channel in ("A", "B"):
                self._set_channel_output(channel, False)
        elif normalized in {"FAULT", "UNKNOWN"}:
            self._compliance_channels.clear()
            self._compliance_warning_channels.clear()
            self._compliance_block_levels.clear()
            self._compliance_block_modes.clear()
            self._compliance_recovery_available.clear()
            self._pending_recovery_choice.clear()
            self._pending_compliance_policy.clear()
            self._previous_compliance_policy.clear()
            default_policy = (
                getattr(self._station_settings.keithley.safety, "compliance_policy", None)
                or ("stop" if bool(self._station_settings.keithley.safety.stop_on_compliance) else "warn_clamp")
            )
            default_stop = (default_policy == "stop")
            self._stop_on_compliance.update({"A": default_stop, "B": default_stop})
            self._compliance_policy.update({"A": default_policy, "B": default_policy})
            for channel in ("A", "B"):
                self._compliance_recovery_pending[channel] = False
            self._output_state_known = {"A": False, "B": False}
            for channel in ("A", "B"):
                self._set_channel_output_unknown(channel)
        self._update_live_controls()
        self._update_output_readiness()

    @staticmethod
    def _engineering(value: float, unit: str) -> str:
        magnitude = abs(value)
        scales = ((1e9, "G"), (1e6, "M"), (1e3, "k"), (1.0, ""), (1e-3, "m"), (1e-6, "µ"), (1e-9, "n"), (1e-12, "p"))
        for scale, prefix in scales:
            if magnitude >= scale or scale == 1e-12:
                return f"{value / scale:.7g} {prefix}{unit}"
        return f"{value:.7g} {unit}"

    def _update_channel_measurement(self, measurement: object, *, recorded_at_utc: object = None) -> None:
        channel = str(getattr(measurement, "channel"))
        recorded_dt: datetime | None = None
        if isinstance(recorded_at_utc, datetime) and recorded_at_utc.tzinfo is not None:
            recorded_dt = recorded_at_utc.astimezone(UTC)
        elif isinstance(recorded_at_utc, str):
            try:
                parsed = datetime.fromisoformat(recorded_at_utc)
                if parsed.tzinfo is not None:
                    recorded_dt = parsed.astimezone(UTC)
            except ValueError:
                recorded_dt = None
        if isinstance(measurement, KeithleyMeasurement) or hasattr(
            measurement, "measurement_path_connected"
        ):
            self._latest_measurements[channel] = measurement
            self._latest_measurement_recorded_at[channel] = (
                recorded_dt or datetime.now(UTC)
            )
        voltage = float(getattr(measurement, "voltage_v"))
        current = float(getattr(measurement, "current_a"))
        power = float(getattr(measurement, "power_w"))
        path_connected = bool(
            getattr(measurement, "measurement_path_connected", True)
        )
        # Keep the thaTEC-compatible derived V/I view available even when the
        # HIGH-Z off-mode relay is open. The UI labels that state as FLOATING;
        # it does not claim this is a physically valid connected-DUT value.
        resistance = abs(voltage / current) if abs(current) > 1e-15 else math.inf
        widgets = self.channel_cards[channel]
        widgets["voltage"].setText(self._engineering(voltage, "V"))
        widgets["current"].setText(self._engineering(current, "A"))
        widgets["power"].setText(self._engineering(power, "W"))
        widgets["resistance"].setText(
            self._engineering(resistance, "Ω")
            if math.isfinite(resistance)
            else "∞ Ω"
        )
        compliance = bool(getattr(measurement, "compliance_detected", False))
        compliance_stop = bool(
            getattr(
                measurement,
                "compliance_stop_required",
                self._stop_on_compliance.get(channel, False),
            )
        )
        widgets["compliance"].setText(
            "PATH: HIGH-Z / FLOATING"
            if not path_connected
            else (
                "COMPLIANCE ACTIVE — OUTPUT OFF"
                if compliance and compliance_stop
                else "COMPLIANCE ACTIVE — OUTPUT CONTINUES (LIMIT REACHED)"
                if compliance
                else "COMPLIANCE: clear"
            )
        )
        current_state = "caution" if compliance else "normal"
        if widgets["compliance"].property("safetyState") != current_state:
            widgets["compliance"].setObjectName(
                "keithleyComplianceActive" if compliance else "keithleyComplianceClear"
            )
            widgets["compliance"].setProperty("safetyState", current_state)
            widgets["compliance"].style().unpolish(widgets["compliance"])
            widgets["compliance"].style().polish(widgets["compliance"])
        elapsed = time.monotonic() - self._history_started_at
        timestamp = None
        if isinstance(recorded_at_utc, str):
            try:
                recorded = datetime.fromisoformat(recorded_at_utc)
                if recorded.tzinfo is not None:
                    timestamp = recorded.timestamp()
                    elapsed = timestamp - self._history_started_at_utc
            except ValueError:
                pass
        history = self._measurement_history[channel]
        history.append(
            {
                "elapsed_s": elapsed,
                "recorded_at_s": timestamp if timestamp is not None else time.time(),
                "voltage": voltage,
                "current": current,
                "resistance": resistance,
                "power": power,
                "compliance": compliance,
            }
        )
        cutoff = elapsed - self._history_window_s
        if cutoff > 0:
            history[:] = [point for point in history if point["elapsed_s"] >= cutoff]
        if len(history) > 2000:
            del history[: len(history) - 2000]
        self._refresh_keithley_history_plot(channel)
        self.last_update_labels[channel].setText(
            f"{channel}: updated {time.strftime('%H:%M:%S', time.localtime(timestamp))} • "
            f"t={elapsed:.1f} s • {len(history)} pts"
            + (" • HIGH-Z / floating" if not path_connected else "")
        )

    def _mark_channel_compliance(
        self, channel: str, measurement: object | None = None
    ) -> None:
        if channel not in self.channel_cards:
            return
        stop_required = bool(
            getattr(
                measurement,
                "compliance_stop_required",
                self._stop_on_compliance.get(channel, False),
            )
            if measurement is not None
            else self._stop_on_compliance.get(channel, False)
        )
        self._compliance_warning_channels.add(channel)
        source_mode = getattr(measurement, "source_mode", None)
        if source_mode not in {"current", "voltage"}:
            snapshot = self._channel_form_snapshots.get(channel)
            source_mode = snapshot.source_mode if snapshot is not None else None
        source_level = getattr(measurement, "source_level_si", None)
        if (
            source_mode in {"current", "voltage"}
            and isinstance(source_level, (int, float))
            and math.isfinite(float(source_level))
            and abs(float(source_level)) >= 1e-9
        ):
            current_blocked = self._compliance_block_levels.get(channel)
            if current_blocked is None or abs(float(source_level)) > abs(current_blocked):
                self._compliance_block_levels[channel] = float(source_level)
            self._compliance_block_modes[channel] = source_mode
        compliance_label = self.channel_cards[channel]["compliance"]
        compliance_label.setObjectName("keithleyComplianceActive")
        compliance_label.setProperty("safetyState", "caution")
        compliance_label.setText(
            "COMPLIANCE ACTIVE — OUTPUT OFF"
            if stop_required
            else "COMPLIANCE ACTIVE — OUTPUT CONTINUES (LIMIT REACHED)"
        )
        compliance_label.style().unpolish(compliance_label)
        compliance_label.style().polish(compliance_label)
        if stop_required:
            self._compliance_channels.add(channel)
            self._compliance_recovery_available.add(channel)
            self._set_channel_output(channel, False)
        output_label = self.channel_cards[channel]["output"]
        output_label.setText(
            ("OUTPUT ON" if self._output_states[channel] else "OUTPUT OFF")
            + " · COMPLIANCE"
        )
        self._update_output_readiness()
        self._update_live_controls()

    def _clear_channel_compliance(self, channel: str) -> None:
        self._compliance_channels.discard(channel)
        self._compliance_warning_channels.discard(channel)
        self._compliance_recovery_available.discard(channel)
        self._compliance_block_levels.pop(channel, None)
        self._compliance_block_modes.pop(channel, None)
        compliance_label = self.channel_cards[channel]["compliance"]
        latest = self._latest_measurements.get(channel)
        path_connected = (
            getattr(latest, "measurement_path_connected", True)
            if latest is not None
            else True
        )
        compliance_label.setText(
            "PATH: HIGH-Z / FLOATING" if not path_connected else "COMPLIANCE: clear"
        )
        compliance_label.setObjectName("keithleyComplianceClear")
        compliance_label.setProperty("safetyState", "normal")
        compliance_label.style().unpolish(compliance_label)
        compliance_label.style().polish(compliance_label)
        self.channel_cards[channel]["output"].setText(
            "OUTPUT UNKNOWN" if not self._output_state_known[channel]
            else "OUTPUT ON" if self._output_states[channel] else "OUTPUT OFF"
        )
        self._update_output_readiness()

    def _set_channel_output(self, channel: str, enabled: bool) -> None:
        self._output_states[channel] = enabled
        self._output_state_known[channel] = True
        widgets = self.channel_cards[channel]
        widgets["output"].setText("OUTPUT ON" if enabled else "OUTPUT OFF")
        output_state = "active" if enabled else "neutral"
        set_dynamic_property(widgets["output"], "outputState", output_state)
        set_dynamic_property(widgets["led"], "outputState", output_state)
        widgets["output_on_action"].setChecked(enabled)
        set_dynamic_property(
            widgets["output_on_action"],
            "controlState",
            "energized" if enabled else "output-neutral",
        )
        set_dynamic_property(widgets["output_off_action"], "controlState", "output-neutral")
        widgets["output_on_action"].setText("OUTPUT ON")
        widgets["output_off_action"].setText("OUTPUT OFF")
        if channel == self.channel.currentText():
            self.output_toggle.blockSignals(True)
            self.output_toggle.setChecked(enabled)
            self.output_toggle.blockSignals(False)
            self._style_output_toggle(enabled)
        self._update_ramp_defaults()
        self._update_output_readiness()
        self._update_live_controls()
        self.output_state_changed.emit(channel, "on" if enabled else "off")

    def _set_channel_output_unknown(self, channel: str) -> None:
        self._output_state_known[channel] = False
        widgets = self.channel_cards[channel]
        widgets["output"].setText("OUTPUT UNKNOWN")
        set_dynamic_property(widgets["output"], "outputState", "neutral")
        set_dynamic_property(widgets["led"], "outputState", "neutral")
        widgets["output_on_action"].setChecked(False)
        set_dynamic_property(widgets["output_on_action"], "controlState", "available")
        set_dynamic_property(widgets["output_off_action"], "controlState", "available")
        if channel == self.channel.currentText():
            self.output_toggle.blockSignals(True)
            self.output_toggle.setChecked(False)
            self.output_toggle.blockSignals(False)
            self._style_output_toggle(False)
        self.output_state_changed.emit(channel, "unknown")

    def output_state_snapshot(self) -> dict[str, str]:
        return {
            channel: (
                "unknown"
                if not self._output_state_known[channel]
                else "on"
                if self._output_states[channel]
                else "off"
            )
            for channel in ("A", "B")
        }

    def request_measurement(self, channel: str | None = None) -> None:
        selected = channel or self.channel.currentText()
        if (
            self._controller_reserved or self._measure_pending
            or self._dut_isolation_phase != "idle"
            or self._compliance_recovery_pending.get(selected, False)
        ):
            return
        self._pending_channels["measure"] = selected
        self._measure_pending = True
        self._controller.call("measure", selected)

    def request_dut_isolation(self, channel: str) -> None:
        """Open one confirmed-OFF relay for a modal physical DUT operation."""

        if channel not in self.channel_cards:
            raise ValueError(f"Unknown Keithley channel {channel!r}.")
        if (
            not self._device_is_output_ready()
            or not self._output_state_known[channel]
            or self._output_states[channel]
        ):
            QMessageBox.warning(
                self,
                "Keithley DUT connection",
                f"Channel {channel} OUTPUT must be known and confirmed OFF "
                "before the DUT relay can be switched.",
            )
            return
        if self._dut_isolation_phase == "restore_failed":
            if self._dut_isolation_channel != channel:
                return
            self._dut_isolation_phase = "restoring_normal"
            self._update_output_readiness()
            self._update_live_controls()
            self._controller.call(
                "set_dut_output_off_mode",
                (channel, "normal"),
            )
            return
        if self._dut_isolation_phase != "idle":
            return
        self._live_timer.stop()
        for checkbox in (self.live_channel_a, self.live_channel_b):
            checkbox.setChecked(False)
        self._dut_isolation_channel = channel
        self._dut_isolation_phase = "entering_high_z"
        self._update_output_readiness()
        self._update_live_controls()
        self.status.emit(
            f"Keithley CH {channel}: verifying OUTPUT OFF and opening HIGH-Z relay"
        )
        self._controller.call(
            "set_dut_output_off_mode",
            (channel, "high_impedance"),
        )

    def _request_channel_output(self, channel: str, enabled: bool) -> None:
        self.channel.setCurrentText(channel)
        if enabled and self._output_states[channel]:
            return
        action = self.channel_cards[channel][
            "output_on_action" if enabled else "output_off_action"
        ]
        action.setText("ENABLING…" if enabled else "DISABLING…")
        action.setEnabled(False)
        if enabled:
            self._output_toggled(True)
        else:
            self.request_output_off(channel)

    def request_output_off(self, channel: str | None = None) -> None:
        channel = channel or self.channel.currentText()
        if channel not in self.channel_cards:
            raise ValueError(f"Unknown Keithley channel {channel!r}.")
        self._deferred_compliance.pop(channel, None)
        if self._auto_enable_channel == channel:
            self._auto_enable_channel = None
        if "set_output" in self._pending_channels:
            self._deferred_channel_off.add(channel)
            return
        self.channel.setCurrentText(channel)
        self._pending_channels["set_output"] = channel
        self._pending_output_enabled[channel] = False
        self.output_toggle.setText("DISABLING…")
        self.output_toggle.setEnabled(False)
        self._update_output_readiness()
        self._controller.call("set_output", (channel, False))

    def _dispatch_deferred_channel_off(self) -> None:
        if self._deferred_channel_off:
            channel = sorted(self._deferred_channel_off)[0]
            self._deferred_channel_off.remove(channel)
            self.request_output_off(channel)

    def request_channel_output(self, channel: str, enabled: bool) -> None:
        """Route a floating-control request through the normal safety workflow."""

        if channel not in self.channel_cards:
            raise ValueError(f"Unknown Keithley channel {channel!r}.")
        self.channel.setCurrentText(channel)
        self._request_channel_output(channel, enabled)

    def request_output_group(
        self, channels: tuple[str, ...], enabled: bool
    ) -> None:
        """Request a verified group transition without inferring channel state."""

        normalized = tuple(channels)
        if not normalized or any(channel not in self.channel_cards for channel in normalized):
            raise ValueError(f"Unknown Keithley output group {normalized!r}.")
        if len(set(normalized)) != len(normalized):
            raise ValueError("Keithley output group cannot contain duplicate channels.")
        if not enabled and self._auto_enable_channel in normalized:
            self._auto_enable_channel = None
        if not enabled:
            for channel in normalized:
                self._deferred_compliance.pop(channel, None)
        if self._pending_output_group is not None:
            if not enabled:
                self._deferred_group_off.update(normalized)
            return
        if enabled and (self._controller_reserved or any(
            operation in self._pending_channels
            for operation in ("configure", "set_output", "ramp_to_zero", "ramp_to_level")
        )):
            self.status.emit("Keithley OUTPUT ON blocked: wait for the pending operation and request ON again")
            return
        self._pending_output_group = (normalized, bool(enabled))
        self._controller.call("set_output_group", (normalized, bool(enabled)))

    def _dispatch_deferred_group_off(self) -> None:
        if not self._deferred_group_off:
            return
        channels = tuple(sorted(self._deferred_group_off))
        self._deferred_group_off.clear()
        self.request_output_group(channels, False)

    def _selected_live_channels(self) -> list[str]:
        return [
            channel
            for channel, checkbox in (
                ("A", self.live_channel_a),
                ("B", self.live_channel_b),
            )
            if checkbox.isChecked()
            and self._station_settings.keithley.safety.channels[channel].enabled
        ]

    def _live_interval_changed(self, interval_ms: int) -> None:
        self._live_timer.setInterval(interval_ms)
        self._update_live_timing()

    def _live_selection_changed(self, _enabled: bool) -> None:
        selected = self._selected_live_channels()
        self._update_live_timing()
        if not selected:
            self._live_timer.stop()
            return
        if not self._device_is_output_ready():
            self._live_timer.stop()
            self.banner.show_message(
                "Live measurement requires a connected and verified Keithley. "
                "Use Instrument connection at the top of this page.",
                timeout_ms=12_000,
            )
            return
        if self._live_next_channel not in selected:
            self._live_next_channel = selected[0]
        self._live_timer.setInterval(self.live_interval.value())
        if not self._live_timer.isActive():
            self._request_live_measurement()
            self._live_timer.start()

    def _update_live_controls(self) -> None:
        connected = self._device_is_output_ready() and not self._controller_reserved
        dut_isolation_busy = self._dut_isolation_phase != "idle"
        high_impedance_off = (
            self._station_settings.keithley.safety.output_off_mode
            == "high_impedance"
        )
        for channel, checkbox in (
            ("A", self.live_channel_a),
            ("B", self.live_channel_b),
        ):
            channel_enabled = (
                self._station_settings.keithley.safety.channels[channel].enabled
            )
            if "disabled_badge" in self.channel_cards[channel]:
                self.channel_cards[channel]["disabled_badge"].setVisible(
                    not channel_enabled
                )
            measurement_path_available = (
                not high_impedance_off or self._output_states[channel]
            )
            checkbox.setEnabled(
                connected
                and channel_enabled
                and not dut_isolation_busy
            )
            measure_button = self.channel_cards[channel]["measure"]
            measure_button.setEnabled(
                connected and channel_enabled and not dut_isolation_busy
            )
            if not channel_enabled and checkbox.isChecked():
                checkbox.setChecked(False)
            if not connected:
                checkbox.setToolTip(
                    f"Connect and verify Keithley before starting Live channel {channel}."
                )
            elif not channel_enabled:
                checkbox.setToolTip(
                    f"Channel {channel} is disabled in the station profile."
                )
                measure_button.setToolTip(
                    f"Channel {channel} is disabled in the station profile. "
                    "Enable it in Settings to measure or energize."
                )
            elif channel in self._compliance_channels:
                checkbox.setToolTip(
                    f"Channel {channel} is latched OUTPUT OFF after COMPLIANCE. "
                    "Live measurement remains active and continues read-only sampling."
                )
            elif not measurement_path_available:
                checkbox.setToolTip(
                    f"Channel {channel} is OUTPUT OFF in HIGH-Z mode, so its relay is "
                    "open and the reading may float. Live never enables OUTPUT "
                    "automatically."
                )
                measure_button.setToolTip(
                    f"Read channel {channel} without changing OUTPUT. In HIGH-Z with "
                    "OUTPUT OFF the relay is open, so the result may float."
                )
            else:
                checkbox.setToolTip(
                    f"Continuously measure channel {channel}. This is read-only and "
                    "never enables an output."
                )
                measure_button.setToolTip(
                    f"Read channel {channel} without changing either OUTPUT state."
                )
        selected = self.channel.currentText()
        if hasattr(self, "measure_selected_button"):
            self.measure_selected_button.setEnabled(
                self.channel_cards[selected]["measure"].isEnabled()
            )
        self.live_interval.setEnabled(connected and not dut_isolation_busy)
        self._update_live_timing()

    def _update_live_timing(self) -> None:
        interval_s = self.live_interval.value() / 1000.0
        interval_text = format_quantity_auto(
            interval_s, DIMENSION_TIME, precision=4
        )
        selected = self._selected_live_channels()
        if not selected:
            if (
                self._device_is_output_ready()
                and self._station_settings.keithley.safety.output_off_mode
                == "high_impedance"
                and not any(self._output_states.values())
            ):
                self.live_timing.setText("Stopped • HIGH-Z relay open; readings may float")
                self.live_timing.setToolTip(
                    "HIGH-Z opens both output relays. Live remains available and never "
                    "changes OUTPUT, but OFF-state readings are not connected-DUT values."
                )
                return
            self.live_timing.setText(f"Stopped • {interval_text}")
            self.live_timing.setToolTip(
                f"Live measurement is stopped. Request interval: {interval_text}."
            )
            return
        channels = " + ".join(selected)
        effective_s = interval_s * len(selected)
        effective_text = format_quantity_auto(
            effective_s, DIMENSION_TIME, precision=4
        )
        self.live_timing.setText(
            f"{channels} • each ≈ {effective_text}"
        )
        self.live_timing.setToolTip(
            f"Live {channels}: one request every {interval_text}; "
            f"each selected channel updates approximately every {effective_text}."
        )

    def _request_live_measurement(self) -> None:
        if self._controller_reserved or self._measure_pending or self._ramp_pending:
            return
        selected = self._selected_live_channels()
        if not selected:
            self._live_timer.stop()
            self.status.emit("Keithley live readout stopped: no selected channels")
            return
        channel = (
            self._live_next_channel
            if self._live_next_channel in selected
            else selected[0]
        )
        next_index = (selected.index(channel) + 1) % len(selected)
        self._live_next_channel = selected[next_index]
        self.request_measurement(channel)

    def _remember_source_values(self) -> None:
        self._source_value_cache[(self._active_channel, self._active_mode)] = (
            self.level.text(),
            self.compliance.text(),
            self.source_range.text(),
        )
        if hasattr(self, "_channel_form_snapshots"):
            self._channel_form_snapshots[self._active_channel] = (
                self._capture_form_snapshot(
                    channel=self._active_channel, mode=self._active_mode
                )
            )

    def _capture_form_snapshot(
        self, *, channel: str, mode: str
    ) -> KeithleyConfigurationSnapshot:
        ch_settings = self._station_settings.keithley.safety.channels.get(channel)
        sense_mode = ch_settings.sense_mode if ch_settings else "2wire"
        return KeithleyConfigurationSnapshot(
            channel=channel,
            source_mode=mode,
            source_level=self.level.text().strip(),
            compliance=self.compliance.text().strip(),
            nplc=self.nplc.text().strip(),
            settling_time=self.settle.text().strip(),
            sense_mode=sense_mode,
            source_autorange=self.source_autorange.isChecked(),
            source_range=self.source_range.text().strip(),
            measure_voltage_autorange=self.measure_voltage_autorange.isChecked(),
            measure_voltage_range=self.measure_voltage_range.text().strip(),
            measure_current_autorange=self.measure_current_autorange.isChecked(),
            measure_current_range=self.measure_current_range.text().strip(),
        )

    def configuration_snapshot_for(
        self, channel: str | None = None, mode: str | None = None
    ) -> KeithleyConfigurationSnapshot:
        """Return the currently edited values for a channel/mode without I/O."""

        self._remember_source_values()
        channel = channel or self._active_channel
        base = self._channel_form_snapshots.get(channel, self._default_form_snapshot(channel))
        mode = mode or (self._active_mode if channel == self._active_channel else base.source_mode)
        if channel == self._active_channel and mode == self._active_mode:
            return self._capture_form_snapshot(channel=channel, mode=mode)
        level, compliance, source_range = self._source_value_cache.get(
            (channel, mode), self._default_source_values(channel, mode)
        )
        if base.source_autorange:
            source_range = "AUTO"
        elif source_range in {"AUTO", "Select range"}:
            source_range = base.source_range if base.source_range not in {"AUTO", "Select range"} else ("10 mA" if mode == "current" else "1 V")
        return replace(
            base,
            channel=channel,
            source_mode=mode,
            source_level=level,
            compliance=compliance,
            source_range=source_range,
        )

    def manual_metadata_values(self) -> tuple[ManualMetadataValue, ...]:
        """Return only Keithley values confirmed by a measurement/readback."""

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
                    device="Keithley 2600A",
                    label=label,
                    dimension=dimension,
                    unit=unit,
                    value_si=float(value),
                    source=source,
                    recorded_at_utc=recorded_at_utc,
                )
            )

        for channel, measurement in sorted(self._latest_measurements.items()):
            recorded_at = self._latest_measurement_recorded_at.get(channel)
            add(
                f"keithley.{channel}.current_a",
                f"Keithley {channel} · measured current",
                DIMENSION_CURRENT,
                "A",
                measurement.current_a,
                source="last confirmed Keithley measurement",
                recorded_at_utc=recorded_at,
            )
            add(
                f"keithley.{channel}.voltage_v",
                f"Keithley {channel} · measured voltage",
                DIMENSION_VOLTAGE,
                "V",
                measurement.voltage_v,
                source="last confirmed Keithley measurement",
                recorded_at_utc=recorded_at,
            )
            add(
                f"keithley.{channel}.power_w",
                f"Keithley {channel} · measured power",
                DIMENSION_POWER,
                "W",
                measurement.power_w,
                source="last confirmed Keithley measurement",
                recorded_at_utc=recorded_at,
            )
            if abs(measurement.current_a) > 1e-15:
                add(
                    f"keithley.{channel}.resistance_ohm",
                    f"Keithley {channel} · derived resistance",
                    DIMENSION_RESISTANCE,
                    "ohm",
                    abs(measurement.voltage_v / measurement.current_a),
                    source="derived from last confirmed Keithley measurement",
                    recorded_at_utc=recorded_at,
                )

        readback = self._last_configuration_readback
        if readback is not None:
            readback_at = self._last_configuration_readback_at
            for channel in readback.channels:
                prefix = f"keithley.{channel.channel}"
                source_dimension = (
                    DIMENSION_CURRENT
                    if channel.source_mode == "current"
                    else DIMENSION_VOLTAGE
                )
                source_unit = "A" if channel.source_mode == "current" else "V"
                source_suffix = "a" if source_unit == "A" else "v"
                compliance_dimension = (
                    DIMENSION_VOLTAGE
                    if channel.source_mode == "current"
                    else DIMENSION_CURRENT
                )
                compliance_unit = "V" if channel.source_mode == "current" else "A"
                compliance_suffix = "v" if compliance_unit == "V" else "a"
                add(
                    f"{prefix}.source_level_{source_suffix}",
                    f"Keithley {channel.channel} · source {channel.source_mode}",
                    source_dimension,
                    source_unit,
                    channel.source_level_si,
                    source="last confirmed Keithley configuration",
                    recorded_at_utc=readback_at,
                )
                add(
                    f"{prefix}.compliance_{compliance_suffix}",
                    f"Keithley {channel.channel} · compliance",
                    compliance_dimension,
                    compliance_unit,
                    channel.compliance_si,
                    source="last confirmed Keithley configuration",
                    recorded_at_utc=readback_at,
                )
                if math.isfinite(float(channel.source_range_si)) and float(channel.source_range_si) > 0:
                    add(
                        f"{prefix}.source_range_{source_suffix}",
                        f"Keithley {channel.channel} · source range",
                        source_dimension,
                        source_unit,
                        channel.source_range_si,
                        source="last confirmed Keithley configuration",
                        recorded_at_utc=readback_at,
                    )
                add(
                    f"{prefix}.nplc",
                    f"Keithley {channel.channel} · NPLC",
                    None,
                    "PLC",
                    channel.nplc,
                    source="last confirmed Keithley configuration",
                    recorded_at_utc=readback_at,
                )
                if (
                    math.isfinite(float(channel.measure_voltage_range_v))
                    and float(channel.measure_voltage_range_v) > 0
                ):
                    add(
                        f"{prefix}.measure_voltage_range_v",
                        f"Keithley {channel.channel} · voltage range",
                        DIMENSION_VOLTAGE,
                        "V",
                        channel.measure_voltage_range_v,
                        source="last confirmed Keithley configuration",
                        recorded_at_utc=readback_at,
                    )
                if (
                    math.isfinite(float(channel.measure_current_range_a))
                    and float(channel.measure_current_range_a) > 0
                ):
                    add(
                        f"{prefix}.measure_current_range_a",
                        f"Keithley {channel.channel} · current range",
                        DIMENSION_CURRENT,
                        "A",
                        channel.measure_current_range_a,
                        source="last confirmed Keithley configuration",
                        recorded_at_utc=readback_at,
                    )
                add(
                    f"{prefix}.source_delay_s",
                    f"Keithley {channel.channel} · source delay",
                    DIMENSION_TIME,
                    "s",
                    channel.source_delay_s,
                    source="last confirmed Keithley configuration",
                    recorded_at_utc=readback_at,
                )
                if channel.measure_delay_s is not None:
                    add(
                        f"{prefix}.measure_delay_s",
                        f"Keithley {channel.channel} · measure delay",
                        DIMENSION_TIME,
                        "s",
                        channel.measure_delay_s,
                        source="last confirmed Keithley configuration",
                        recorded_at_utc=readback_at,
                    )
                add(
                    f"{prefix}.measure_delay_factor",
                    f"Keithley {channel.channel} · measure delay factor",
                    None,
                    "1",
                    channel.measure_delay_factor,
                    source="last confirmed Keithley configuration",
                    recorded_at_utc=readback_at,
                )
        else:
            for channel, measurement in sorted(self._latest_measurements.items()):
                source_mode = getattr(measurement, "source_mode", None)
                source_level = getattr(measurement, "source_level_si", None)
                if source_mode not in {"current", "voltage"} or source_level is None:
                    continue
                source_dimension = (
                    DIMENSION_CURRENT if source_mode == "current" else DIMENSION_VOLTAGE
                )
                source_unit = "A" if source_mode == "current" else "V"
                source_suffix = "a" if source_unit == "A" else "v"
                add(
                    f"keithley.{channel}.source_level_{source_suffix}",
                    f"Keithley {channel} · source {source_mode}",
                    source_dimension,
                    source_unit,
                    source_level,
                    source="last confirmed Keithley measurement",
                    recorded_at_utc=self._latest_measurement_recorded_at.get(channel),
                )
        return tuple(values)

    def station_state_snapshot(
        self,
        *,
        idn: str = "",
        connection_state: str | None = None,
    ) -> DeviceStateSnapshot:
        """Return a non-blocking cached snapshot of Keithley channels without I/O."""

        state = (
            (connection_state or self._device_state_value or "disconnected")
            .strip()
            .lower()
            .replace(" ", "_")
        )
        readback = self._last_configuration_readback
        readback_by_channel = (
            {item.channel: item for item in readback.channels}
            if readback is not None
            else {}
        )
        attributes: dict[str, str | bool | int | float | None] = {}
        for channel in ("A", "B"):
            rb = readback_by_channel.get(channel)
            meas = self._latest_measurements.get(channel)
            if self._output_state_known.get(channel):
                output_enabled: bool | None = bool(self._output_states[channel])
            elif rb is not None:
                output_enabled = bool(rb.output_enabled)
            elif meas is not None and hasattr(meas, "output_enabled"):
                output_enabled = bool(meas.output_enabled)
            else:
                output_enabled = None
            output_off_mode = (
                rb.output_off_mode
                if rb is not None
                else self._confirmed_output_off_modes.get(channel)
            )
            source_mode = (
                rb.source_mode
                if rb is not None
                else (
                    getattr(meas, "source_mode", None)
                    if meas is not None
                    else None
                )
            )
            if meas is not None and hasattr(meas, "compliance_detected"):
                compliance_detected: bool | None = bool(meas.compliance_detected)
            elif (
                channel in self._compliance_channels
                or channel in self._compliance_warning_channels
            ):
                compliance_detected = True
            else:
                compliance_detected = None
            path_connected = (
                bool(getattr(meas, "measurement_path_connected", True))
                if meas is not None
                else None
            )
            prefix = f"ch_{channel}"
            attributes[f"{prefix}.output_enabled"] = output_enabled
            attributes[f"{prefix}.output_off_mode"] = output_off_mode
            attributes[f"{prefix}.source_mode"] = source_mode
            attributes[f"{prefix}.sense_mode"] = rb.sense_mode if rb is not None else None
            attributes[f"{prefix}.source_autorange"] = (
                bool(rb.source_autorange) if rb is not None else None
            )
            attributes[f"{prefix}.measure_voltage_autorange"] = (
                bool(rb.measure_voltage_autorange) if rb is not None else None
            )
            attributes[f"{prefix}.measure_current_autorange"] = (
                bool(rb.measure_current_autorange) if rb is not None else None
            )
            attributes[f"{prefix}.compliance_detected"] = compliance_detected
            attributes[f"{prefix}.compliance_policy"] = self._compliance_policy.get(channel)
            attributes[f"{prefix}.measurement_path_connected"] = path_connected

        return DeviceStateSnapshot(
            device_id="keithley",
            device_label="Keithley 2600A",
            connection_state=state,
            captured_at_utc=datetime.now(UTC),
            idn=idn,
            numeric_values=self.manual_metadata_values(),
            attributes=attributes,
        )

    def _default_form_snapshot(self, channel: str) -> KeithleyConfigurationSnapshot:
        defaults = self._station_settings.keithley.safety.channels[channel].defaults
        mode = str(defaults.get("source_mode", "measure_only"))
        source_key = "source_current" if mode == "current" else "source_voltage"
        compliance_key = (
            "voltage_compliance" if mode == "current" else "current_compliance"
        )
        fallback_level, fallback_compliance, _ = self._default_source_values(channel, mode)
        ch_settings = self._station_settings.keithley.safety.channels.get(channel)
        sense = ch_settings.sense_mode if ch_settings else str(defaults.get("sense_mode", "2wire")).replace("-", "").lower()
        return KeithleyConfigurationSnapshot(
            channel=channel,
            source_mode=mode,
            source_level=str(defaults.get(source_key, fallback_level)),
            compliance=str(defaults.get(compliance_key, fallback_compliance)),
            nplc=str(defaults.get("nplc", 1)),
            settling_time=str(defaults.get("settling_time", "100 ms")),
            sense_mode=sense,
            source_autorange=defaults.get("source_autorange", False) is True,
            source_range=str(defaults.get("source_range", "Select range")),
            measure_voltage_autorange=bool(
                defaults.get("measure_voltage_autorange", True)
            ),
            measure_voltage_range=str(defaults.get("measure_voltage_range", "AUTO")),
            measure_current_autorange=bool(
                defaults.get("measure_current_autorange", True)
            ),
            measure_current_range=str(defaults.get("measure_current_range", "AUTO")),
        )

    def _load_form_snapshot(self, snapshot: KeithleyConfigurationSnapshot) -> None:
        self._loading_form_snapshot = True
        try:
            self.mode.blockSignals(True)
            self.mode.setCurrentText(snapshot.source_mode)
            self.mode.blockSignals(False)
            self._active_mode = snapshot.source_mode
            self.level.setText(snapshot.source_level)
            self.compliance.setText(snapshot.compliance)
            self.nplc.setText(snapshot.nplc)
            self.settle.setText(snapshot.settling_time)
            self.configuration_panel._apply_source_autorange_policy()
            self.source_range.setText("Select range" if snapshot.source_range == "AUTO" else snapshot.source_range)
            self.measure_voltage_autorange.setChecked(snapshot.measure_voltage_autorange)
            self.measure_voltage_range.setText(snapshot.measure_voltage_range)
            self.measure_current_autorange.setChecked(snapshot.measure_current_autorange)
            self.measure_current_range.setText(snapshot.measure_current_range)
        finally:
            self._loading_form_snapshot = False
        all_auto = (
            snapshot.source_autorange
            and snapshot.measure_voltage_autorange
            and snapshot.measure_current_autorange
        )
        if hasattr(self.configuration_panel, "set_advanced_ranges_expanded"):
            self.configuration_panel.set_advanced_ranges_expanded(not all_auto)
        self._source_value_cache[(snapshot.channel, snapshot.source_mode)] = (
            snapshot.source_level,
            snapshot.compliance,
            snapshot.source_range,
        )
        self._refresh_keithley_limits()
        self._update_source_mode_ui()

    def _default_source_values(self, channel: str, mode: str) -> tuple[str, str, str]:
        channel_settings = self._station_settings.keithley.safety.channels[channel]
        limits = channel_settings.lab_limits
        defaults = channel_settings.defaults
        default_range = str(defaults.get("source_range", "AUTO"))
        if default_range in {"AUTO", "Select range"}:
            default_range = "10 mA" if mode == "current" else "1 V"
        if mode == "current":
            return (
                str(defaults.get("source_current", limits.source_current.min)),
                str(defaults.get("voltage_compliance", limits.voltage_compliance.max)),
                default_range,
            )
        if mode == "voltage":
            return (
                str(defaults.get("source_voltage", "0 V")),
                str(defaults.get("current_compliance", limits.current_compliance.min)),
                default_range,
            )
        return ("0 V", "0 A", default_range)

    def _load_source_values(self) -> None:
        values = self._source_value_cache.get(
            (self._active_channel, self._active_mode),
            self._default_source_values(self._active_channel, self._active_mode),
        )
        self.level.setText(values[0])
        self.compliance.setText(values[1])
        self.source_range.setText(values[2])
        if self._active_mode != "measure_only":
            self.level_field.validate_and_clamp()
            self.compliance_field.validate_and_clamp()

    def _channel_changed(self, channel: str) -> None:
        if getattr(self, "_execution_controlled", False):
            self._active_channel = channel
            self._render_execution_channel(channel)
            return
        self._remember_source_values()
        self._active_channel = channel
        self.max_abs_power.setText(
            self._station_settings.keithley.safety.channels[
                channel
            ].lab_limits.max_abs_power
        )
        snapshot = self._channel_form_snapshots.get(channel)
        if snapshot is not None:
            self._load_form_snapshot(snapshot)
        else:
            self._load_source_values()
            self._update_source_mode_ui()
        # A saved draft may predate a stricter station profile. Revalidate it
        # after loading the selected channel so every consumer, including
        # characterization, sees the same safely clamped values.
        self._refresh_keithley_limits()

    def _mode_changed(self, mode: str) -> None:
        self._remember_source_values()
        self._active_mode = mode
        self._refresh_keithley_limits()
        self._load_source_values()
        self._update_source_mode_ui()
        self._persist_form_defaults()


    def _persist_form_defaults(self, *_args: object) -> None:
        """Keep working values in the page draft without staging Settings.

        Manual setpoints, compliance and ranges describe the next operation,
        not persistent station configuration.  Only explicit readback
        assignment or a safety-limit editor may request a settings write.
        """

        if self._loading_form_snapshot:
            return
        self._remember_source_values()

    def _autorange_changed(
        self, enabled: bool, range_editor: QLineEdit, label: str
    ) -> None:
        if range_editor is self.source_range:
            self.configuration_panel._apply_source_autorange_policy()
            return
        if self._loading_form_snapshot:
            return
        range_editor.setEnabled(not enabled)
        if enabled:
            range_editor.setText("AUTO")
            if hasattr(self.configuration_panel, "_update_ranges_summary"):
                self.configuration_panel._update_ranges_summary()
            self._persist_form_defaults()
            return
        if hasattr(self.configuration_panel, "set_advanced_ranges_expanded"):
            self.configuration_panel.set_advanced_ranges_expanded(True)
        if range_editor.text() == "AUTO":
            auto_idx = range_editor.findText("AUTO")
            if auto_idx >= 0:
                range_editor.removeItem(auto_idx)
            range_editor.setText("1 V" if range_editor is self.measure_voltage_range else "10 mA")
        self.banner.show_message(
            f"Autorange disabled: enter an explicit {label} with a unit. "
            "The draft will be validated when you press SAVE SETTINGS, "
            "Apply/verify, or OUTPUT ON.",
            timeout_ms=8_000,
        )
        range_editor.setFocus()

    def _update_source_mode_ui(self) -> None:
        mode = self.mode.currentText()
        source_visible = mode != "measure_only"
        for widget in (self.level_field, self.compliance_field):
            self.keithley_form.setRowVisible(widget, source_visible)
        if hasattr(self.configuration_panel, "measure_only_note"):
            self.keithley_form.setRowVisible(
                self.configuration_panel.measure_only_note, not source_visible
            )
        if hasattr(self.configuration_panel, "update_advanced_ranges_visibility"):
            self.configuration_panel.update_advanced_ranges_visibility()
        if mode == "current":
            self.keithley_form.labelForField(self.level_field).setText("Source current")
            self.keithley_form.labelForField(self.compliance_field).setText("Voltage limit (compliance)")
            self.configuration_panel.advanced_ranges_form.labelForField(
                self.source_range_field
            ).setText("Current source range")
            self.source_range.set_standard_items(KEITHLEY_CURRENT_RANGES_TEXT)
        elif mode == "voltage":
            self.keithley_form.labelForField(self.level_field).setText("Source voltage")
            self.keithley_form.labelForField(self.compliance_field).setText("Current limit (compliance)")
            self.configuration_panel.advanced_ranges_form.labelForField(
                self.source_range_field
            ).setText("Voltage source range")
            self.source_range.set_standard_items(KEITHLEY_VOLTAGE_RANGES_TEXT)
        self.configuration_panel._apply_source_autorange_policy()
        self.measure_voltage_range.setEnabled(
            not self.measure_voltage_autorange.isChecked()
        )
        self.measure_current_range.setEnabled(
            not self.measure_current_autorange.isChecked()
        )
        self._update_output_readiness()
        self._update_ramp_defaults(reset_values=True)

    def _update_ramp_defaults(self, *, reset_values: bool = False) -> None:
        if not self._MANUAL_RAMP_ENABLED:
            self.ramp_preview_button.setEnabled(False)
            self.ramp_execute_button.setEnabled(False)
            return
        mode = self.mode.currentText()
        enabled = mode in {"current", "voltage"}
        self.ramp_preview_button.setEnabled(enabled and not self._ramp_pending)
        self.ramp_execute_button.setEnabled(
            enabled and self._output_states[self.channel.currentText()] and not self._ramp_pending
        )
        if not enabled:
            self.ramp_preview.setText("Manual ramp is unavailable in Measure only mode.")
            return
        limits = self._station_settings.keithley.safety.channels[
            self.channel.currentText()
        ].lab_limits
        if reset_values:
            self.ramp_target.setText(self.level.text())
            self.ramp_step.setText(
                limits.ramp_current_step_max
                if mode == "current"
                else limits.ramp_voltage_step_max
            )
            self.ramp_settle.setText(self.settle.text())
            self.ramp_preview.setText(
                "Preview uses the visible source level; execution reads the actual level from the SMU."
            )

    def _manual_ramp_request(self) -> tuple[KeithleyRampRequest, tuple[float, ...]]:
        mode = self.mode.currentText()
        if mode not in {"current", "voltage"}:
            raise ValueError("Select Current or Voltage source mode.")
        dimension = DIMENSION_CURRENT if mode == "current" else DIMENSION_VOLTAGE
        target = parse_quantity(self.ramp_target.text(), dimension).si_value
        step = parse_quantity(self.ramp_step.text(), dimension).si_value
        settle = parse_quantity(self.ramp_settle.text(), DIMENSION_TIME).si_value
        deadline = parse_quantity(self.ramp_deadline.text(), DIMENSION_TIME).si_value
        source_request = replace(self._source_request(), level_si=target)
        channel_settings = self._station_settings.keithley.safety.channels[
            self.channel.currentText()
        ]
        validate_keithley_source(channel_settings, source_request)
        start = parse_quantity(self.level.text(), dimension).si_value
        levels = build_keithley_ramp_levels(
            start,
            target,
            step,
            max_points=channel_settings.lab_limits.sweep_points_max,
        )
        if len(levels) * settle > deadline:
            raise ValueError("Ramp dwell time exceeds the configured deadline.")
        request = KeithleyRampRequest(
            self.channel.currentText(),  # type: ignore[arg-type]
            target,
            step,
            settle,
            deadline,
        )
        return request, levels

    def _preview_manual_ramp(self) -> None:
        if not self._MANUAL_RAMP_ENABLED:
            self.banner.show_message("Manual source ramp is disabled in the thaTEC workflow.")
            return
        try:
            request, levels = self._manual_ramp_request()
        except Exception as exc:
            self.banner.show_message(f"Invalid ramp: {exc}")
            return
        preview = ", ".join(f"{value:.6g}" for value in levels[:8])
        suffix = " …" if len(levels) > 8 else ""
        self.ramp_preview.setText(
            f"{len(levels)} point(s) • target {request.target_si:.6g} SI • "
            f"estimated dwell {len(levels) * request.settle_time_s:.3g} s • "
            f"levels: {preview}{suffix}"
        )

    def _execute_manual_ramp(self) -> None:
        if not self._MANUAL_RAMP_ENABLED:
            self.banner.show_message("Manual source ramp is disabled in the thaTEC workflow.")
            return
        channel = self.channel.currentText()
        if not self._output_states[channel]:
            self.banner.show_message("Manual ramp requires the selected OUTPUT to be ON.")
            return
        try:
            request, levels = self._manual_ramp_request()
        except Exception as exc:
            self.banner.show_message(f"Invalid ramp: {exc}")
            return
        answer = QMessageBox.warning(
            self,
            "Ramp active Keithley output",
            f"Ramp channel {channel} through {len(levels)} point(s) to "
            f"{self.ramp_target.text()}?\n\n"
            "The output remains energized. Every point performs an I/V safety check; "
            "any error attempts to disable both outputs.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._ramp_pending = True
        self._pending_channels["ramp_to_level"] = channel
        self.ramp_execute_button.setText("RAMPING…")
        self._update_ramp_defaults()
        self.status.emit(f"Keithley CH {channel}: manual ramp started ({len(levels)} points)")
        self._controller.call("ramp_to_level", request)

    def _keithley_limit_values(self, key: str) -> tuple[object, object]:
        limits = self._station_settings.keithley.safety.channels[self.channel.currentText()].lab_limits
        mode = self.mode.currentText()
        if key == "max_abs_power":
            if not limits.max_abs_power_enabled:
                return "DISABLED", "DISABLED"
            return "> 0", limits.max_abs_power
        if key == "nplc":
            return 0.001, 25
        if key == "settle":
            if not limits.point_settle_time.enabled:
                return "DISABLED", "DISABLED"
            return limits.point_settle_time.min, limits.point_settle_time.max
        if mode == "measure_only" and key in {"level", "compliance", "source_range"}:
            return "N/A", "N/A"
        if key == "level":
            bound = quick_control_safety_bounds(self._station_settings)[
                f"keithley.{self.channel.currentText()}.{mode}"
            ]
            return bound.minimum_text, bound.maximum_text
        if key == "compliance":
            value = limits.voltage_compliance if mode == "current" else limits.current_compliance
            if not value.enabled:
                return "HARDWARE", "HARDWARE"
            return value.min, value.max
        if key == "source_range":
            return "> 0", "3 A" if mode == "current" else "40 V"
        if key == "measure_voltage_range":
            return "> 0", "40 V"
        if key == "measure_current_range":
            return "> 0", "3 A"
        return "NOT SET", "NOT SET"

    def _keithley_bounded(self, key: str, editor: QWidget) -> LimitField:
        field = LimitField(editor, *self._keithley_limit_values(key), range_mode=True)
        field.setProperty("limitKey", key)
        if isinstance(editor, QLineEdit):
            editor.setMinimumWidth(KEITHLEY_MIN_VALUE_EDITOR_WIDTH)
        for badge in (field.minimum, field.maximum):
            badge.setMinimumWidth(88)
            badge.setProperty("keithleyCompact", True)
        if key in {"source_range", "measure_voltage_range", "measure_current_range"}:
            field.edit_button.hide()
            field.setToolTip(
                "Select a hardware range from the list when autorange is OFF. "
                "The displayed maximum is the immutable 2602A hardware ceiling."
            )
            field.range_pill.setCursor(Qt.CursorShape.ArrowCursor)
            field.range_pill.setToolTip(
                "Immutable instrument range ceiling (AUTO selects range automatically up to this hardware limit)."
            )
        self._limit_fields[key] = field
        return field

    def _refresh_keithley_limits(self, *_args: object) -> None:
        for key, field in self._limit_fields.items():
            field.set_limits(*self._keithley_limit_values(key))
            field.validate_and_clamp()

    def set_settings(self, settings: StationSettings) -> None:
        # Settings can be refreshed after an unrelated explicit save. The manual
        # form is an active user draft and must not be replaced by persisted
        # defaults unless the page is being constructed or the user explicitly
        # imports device values.
        previous_runtime_policies = dict(self._compliance_policy)
        previous_default_policy = (
            getattr(self._station_settings.keithley.safety, "compliance_policy", None)
            or (
                "stop"
                if bool(self._station_settings.keithley.safety.stop_on_compliance)
                else "warn_clamp"
            )
        )
        self._remember_source_values()
        snapshots = dict(self._channel_form_snapshots)
        active_channel = self.channel.currentText()
        self._station_settings = settings
        self.configuration_panel.set_settings(settings)
        if hasattr(self, "characterization_card") and self.characterization_card is not None:
            self.characterization_card.set_settings(settings)
        self.max_abs_power.setText(
            settings.keithley.safety.channels[
                active_channel
            ].lab_limits.max_abs_power
        )
        self._channel_form_snapshots = snapshots
        self._active_channel = active_channel
        self._load_form_snapshot(self._channel_form_snapshots[active_channel])
        default_policy = (
            getattr(settings.keithley.safety, "compliance_policy", None)
            or ("stop" if bool(settings.keithley.safety.stop_on_compliance) else "warn_clamp")
        )
        policy_changed_in_settings = default_policy != previous_default_policy
        for channel in ("A", "B"):
            # A characterization may be running under a temporary runtime
            # policy.  Saving unrelated station settings must not overwrite
            # that live policy in the page projection while the adapter is
            # energizing a DUT.
            if (
                channel not in self._pending_compliance_policy
                and channel not in self._characterization_policy_runtime
            ):
                target_policy = (
                    default_policy
                    if policy_changed_in_settings
                    else previous_runtime_policies.get(channel, default_policy)
                )
                self._stop_on_compliance[channel] = (target_policy == "stop")
                self._compliance_policy[channel] = target_policy
                if channel in self.channel_cards:
                    combo = self.channel_cards[channel].get("compliance_policy_combo")
                    if combo is not None:
                        combo.blockSignals(True)
                        for i in range(combo.count()):
                            if combo.itemData(i) == target_policy:
                                combo.setCurrentIndex(i)
                                break
                        combo.blockSignals(False)
        self._refresh_keithley_limits()
        self._update_output_readiness()
        self._update_ramp_defaults(reset_values=True)
        self.characterization_card.refresh_shared_source_configuration()

    def configure(self) -> None:
        if self._controller_reserved or self._readback_pending or self._auto_enable_channel is not None or any(
            operation in self._pending_channels
            for operation in (
                "configure",
                "set_output",
                "ramp_to_zero",
                "ramp_to_level",
            )
        ):
            return
        if not self._device_is_output_ready():
            self.banner.show_message(
                "Connect and verify Keithley before applying settings. No command was sent."
            )
            return
        try:
            request = self._source_request()
        except Exception as exc:
            self.banner.show_message(f"Invalid Keithley settings: {exc}")
            return
        self._compliance_block_levels.pop(request.channel, None)
        self._compliance_block_modes.pop(request.channel, None)
        self._compliance_warning_channels.discard(request.channel)
        # This is the explicit, non-energizing configuration path. It must
        # never inherit an OUTPUT-ON continuation from another UI action.
        self._auto_enable_channel = None
        self._pending_channels["configure"] = self.channel.currentText()
        self._pending_config_modes[self.channel.currentText()] = request.mode
        self._update_output_readiness()
        self.status.emit(
            f"Keithley CH {request.channel}: applying and verifying settings with OUTPUT OFF"
        )
        self._controller.call("configure", request)

    def read_configuration_from_device(self) -> None:
        mutation_pending = self._auto_enable_channel is not None or any(
            operation in self._pending_channels
            for operation in (
                "configure",
                "set_output",
                "ramp_to_zero",
                "ramp_to_level",
            )
        )
        if self._readback_pending or mutation_pending:
            return
        if not self._device_is_output_ready():
            self.banner.show_message(
                "Connect and verify Keithley before reading device settings."
            )
            return
        self._readback_pending = True
        self._update_output_readiness()
        self.status.emit(
            "Keithley: reading complete channel A/B configuration (queries only)"
        )
        self._controller.call("read_configuration")

    def _show_configuration_readback(
        self,
        readback: KeithleyConfigurationReadback,
    ) -> None:
        self._remember_source_values()
        existing = self._readback_dialog
        if existing is not None:
            existing.close()
        dialog = _KeithleyReadbackDialog(
            readback, dict(self._channel_form_snapshots), self
        )
        dialog.assign_requested.connect(
            lambda channel, parameter: self._assign_configuration_readback(
                readback, channel, parameter
            )
        )
        self._readback_dialog = dialog
        dialog.finished.connect(
            lambda _result, current=dialog: self._readback_dialog_finished(current)
        )
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _readback_dialog_finished(self, dialog: _KeithleyReadbackDialog) -> None:
        if self._readback_dialog is dialog:
            self._readback_dialog = None

    def _assign_configuration_readback(
        self,
        readback: KeithleyConfigurationReadback,
        channel: str,
        parameter: str,
    ) -> None:
        channels = {
            item.channel: item for item in readback.channels
        }
        targets = ("A", "B") if channel == "ALL" else (channel,)
        for target in targets:
            hardware = channels[target]
            snapshot = self._channel_form_snapshots[target]
            source_dimension = (
                DIMENSION_CURRENT
                if hardware.source_mode == "current"
                else DIMENSION_VOLTAGE
            )
            compliance_dimension = (
                DIMENSION_VOLTAGE
                if hardware.source_mode == "current"
                else DIMENSION_CURRENT
            )
            changes: dict[str, object] = {}
            assignments = {
                "Source mode": ("source_mode", hardware.source_mode),
                "Source level": (
                    "source_level",
                    format_quantity_auto(hardware.source_level_si, source_dimension),
                ),
                "Compliance limit": (
                    "compliance",
                    format_quantity_auto(hardware.compliance_si, compliance_dimension),
                ),
                "Source autorange": ("source_autorange", hardware.source_autorange),
                "Active source range": (
                    "source_range",
                    "AUTO" if hardware.source_autorange else format_quantity_auto(
                        hardware.source_range_si, source_dimension
                    ),
                ),
                "Sense mode": ("sense_mode", hardware.sense_mode),
                "NPLC": ("nplc", f"{hardware.nplc:.9g}"),
                "Measure V autorange": (
                    "measure_voltage_autorange",
                    hardware.measure_voltage_autorange,
                ),
                "Active measure V range": (
                    "measure_voltage_range",
                    "AUTO" if hardware.measure_voltage_autorange else format_quantity_auto(
                        hardware.measure_voltage_range_v, DIMENSION_VOLTAGE
                    ),
                ),
                "Measure I autorange": (
                    "measure_current_autorange",
                    hardware.measure_current_autorange,
                ),
                "Active measure I range": (
                    "measure_current_range",
                    "AUTO" if hardware.measure_current_autorange else format_quantity_auto(
                        hardware.measure_current_range_a, DIMENSION_CURRENT
                    ),
                ),
            }
            if parameter == "ALL":
                selected = dict(assignments)
            elif parameter in {"Source autorange", "Active source range"}:
                selected = {
                    "Source autorange": assignments["Source autorange"],
                    "Active source range": assignments["Active source range"],
                }
            elif parameter in {"Measure V autorange", "Active measure V range"}:
                selected = {
                    "Measure V autorange": assignments["Measure V autorange"],
                    "Active measure V range": assignments["Active measure V range"],
                }
            elif parameter in {"Measure I autorange", "Active measure I range"}:
                selected = {
                    "Measure I autorange": assignments["Measure I autorange"],
                    "Active measure I range": assignments["Active measure I range"],
                }
            elif parameter in assignments:
                selected = {parameter: assignments[parameter]}
                if parameter == "Source mode" and hardware.source_mode != snapshot.source_mode:
                    selected["Source level"] = assignments["Source level"]
                    selected["Compliance limit"] = assignments["Compliance limit"]
            else:
                selected = {}
            for field_name, value in selected.values():
                coupled_range_field = "measure_current_range" if hardware.source_mode == "current" else "measure_voltage_range"
                if field_name == coupled_range_field:
                    continue
                changes[field_name] = value
            self._channel_form_snapshots[target] = replace(snapshot, **changes)

        active = self.channel.currentText()
        self._active_channel = active
        self._load_form_snapshot(self._channel_form_snapshots[active])
        self._last_assignment_succeeded = False
        self.settings_assignment_requested.emit(dict(self._channel_form_snapshots))

    def readback_assignment_completed(self, succeeded: bool) -> None:
        self._last_assignment_succeeded = succeeded

    def _source_request(self) -> KeithleySourceRequest:
        return self._source_request_from_snapshot(
            self.configuration_snapshot_for(self.channel.currentText(), self.mode.currentText())
        )

    def _source_request_from_snapshot(
        self,
        snapshot: KeithleyConfigurationSnapshot,
        *,
        level_override_si: float | None = None,
    ) -> KeithleySourceRequest:
        mode = snapshot.source_mode
        source_auto = mode != "measure_only" and snapshot.source_autorange
        level_dimension = DIMENSION_CURRENT if mode == "current" else DIMENSION_VOLTAGE
        compliance_dimension = DIMENSION_VOLTAGE if mode == "current" else DIMENSION_CURRENT
        request = KeithleySourceRequest(
            channel=snapshot.channel,  # type: ignore[arg-type]
            mode=mode,  # type: ignore[arg-type]
            level_si=(
                0.0
                if mode == "measure_only"
                else level_override_si
                if level_override_si is not None
                else parse_quantity(snapshot.source_level, level_dimension).si_value
            ),
            compliance_si=0.0
            if mode == "measure_only"
            else parse_quantity(snapshot.compliance, compliance_dimension).si_value,
            nplc=float(snapshot.nplc.replace(",", ".")),
            settle_time_s=parse_quantity(snapshot.settling_time, "time").si_value,
            sense_mode=snapshot.sense_mode,  # type: ignore[arg-type]
            source_autorange=source_auto,
            source_range_si=None if mode == "measure_only" or source_auto else self._manual_range(
                snapshot.source_range, level_dimension, source_auto
            ),
            measure_voltage_autorange=snapshot.measure_voltage_autorange,
            measure_voltage_range_si=self._manual_range(
                snapshot.measure_voltage_range,
                DIMENSION_VOLTAGE,
                snapshot.measure_voltage_autorange,
            ),
            measure_current_autorange=snapshot.measure_current_autorange,
            measure_current_range_si=self._manual_range(
                snapshot.measure_current_range,
                DIMENSION_CURRENT,
                snapshot.measure_current_autorange,
            ),
        )
        # First safety layer: reject unit mistakes and out-of-profile values in
        # the UI before any request reaches the worker or VISA session. The
        # adapter repeats the same validation as the independent second layer.
        validate_keithley_source(
            self._station_settings.keithley.safety.channels[request.channel],
            request,
        )
        return request

    def _characterization_source_request(
        self,
        channel: str,
        mode: str,
        level_override_si: float | None,
    ) -> KeithleySourceRequest:
        """Build characterization requests from the normal card's current draft."""
        if channel not in {"A", "B"} or mode not in {"current", "voltage"}:
            raise SafetyViolation(
                "Characterization requires the normal Keithley card to use "
                "channel A/B and current/voltage source mode."
            )
        snapshot = self.configuration_snapshot_for(channel, mode)
        return self._source_request_from_snapshot(
            snapshot,
            level_override_si=level_override_si,
        )

    def _characterization_compliance_policy(self, channel: str) -> str:
        """Return the normal card policy, marking an unconfirmed change pending."""
        if channel in self._pending_compliance_policy:
            return f"pending_{self._pending_compliance_policy[channel]}"
        return self._compliance_policy.get(channel, "warn_clamp")

    @staticmethod
    def _manual_range(text: str, dimension: str, autorange: bool) -> float | None:
        value = text.strip()
        if not value or value.upper() in {"AUTO", "SELECT RANGE"}:
            return None
        if autorange:
            raise ValueError("Disable autorange before entering a manual range.")
        try:
            return parse_quantity(value, dimension).si_value
        except Exception:
            return None

    def _output_toggled(self, enabled: bool) -> None:
        channel = self.channel.currentText()
        if not enabled:
            self._style_output_toggle(False)
            self.request_output_off(channel)
            return
        if self._pending_output_group is not None or any(
            operation in self._pending_channels
            for operation in ("configure", "set_output", "ramp_to_zero", "ramp_to_level")
        ):
            self.status.emit("Keithley OUTPUT ON blocked: wait for the pending operation and request ON again")
            return
        ready, checks = self._output_prerequisites()
        if not ready:
            self._show_output_blocked(
                "Complete the missing readiness checks:\n"
                + "\n".join(item for item in checks if item.startswith("✕"))
            )
            self._reset_output_toggle()
            return
        try:
            request = self._source_request()
        except Exception as exc:
            self._show_output_blocked(f"Invalid Keithley settings:\n{exc}")
            self._reset_output_toggle()
            return
        if request.mode == "measure_only":
            self._show_output_blocked(
                "Select Current or Voltage source mode before enabling OUTPUT."
            )
            self._reset_output_toggle()
            return
        if self._compliance_increase_is_blocked(
            channel, request.level_si, mode=request.mode
        ):
            self._show_compliance_increase_blocked(channel, request.level_si)
            self._reset_output_toggle()
            return
        self._auto_enable_channel = channel
        self._pending_channels["configure"] = channel
        self._pending_config_modes[channel] = request.mode
        self.output_toggle.setText("ENABLING…")
        self.output_toggle.setEnabled(False)
        self._update_output_readiness()
        self.status.emit(f"Keithley CH {channel}: validating and configuring before OUTPUT ON")
        self._controller.call("configure", request)

    def _show_output_blocked(self, detail: str) -> None:
        """Explain every local OUTPUT-ON rejection before any VISA dispatch.

        The adapter remains responsible for the final device-side safety check.
        This message covers only UI-side validation/preconditions, where no
        command has yet been submitted to the worker or instrument.
        """
        message = f"{detail}\n\nNo command was sent to Keithley."
        self.banner.show_message(f"OUTPUT ON blocked: {detail}", timeout_ms=15_000)
        self.status.emit(f"Keithley OUTPUT ON blocked: {detail}")
        QMessageBox.warning(self, "Keithley OUTPUT ON blocked", message)

    def _reset_output_toggle(self) -> None:
        self.output_toggle.blockSignals(True)
        self.output_toggle.setChecked(False)
        self.output_toggle.blockSignals(False)
        self._style_output_toggle(False)
        channel = self.channel.currentText()
        if channel in self.channel_cards:
            if self._output_state_known[channel]:
                self._set_channel_output(channel, self._output_states[channel])
            else:
                self._set_channel_output_unknown(channel)
            self._update_output_readiness()

    def _set_compliance_policy(self, channel: str, policy: str | bool) -> bool:
        if channel not in self.channel_cards:
            return False
        if self._pending_compliance_policy:
            return False
        if (
            channel in self._characterization_policy_runtime
            and channel not in self._characterization_policy_requests
        ):
            # The normal policy selector is locked while characterization is
            # using its temporary stop-on-compliance transaction.
            return False
        if isinstance(policy, bool):
            policy_str = "stop" if policy else "warn_clamp"
        else:
            policy_str = str(policy)
        self._previous_compliance_policy[channel] = self._compliance_policy.get(
            channel,
            "stop" if self._stop_on_compliance.get(channel, False) else "warn_clamp",
        )
        self._compliance_policy[channel] = policy_str
        self._stop_on_compliance[channel] = (policy_str == "stop")
        self._pending_compliance_policy[channel] = policy_str
        toggle = self.channel_cards[channel].get("stop_compliance_toggle")
        if toggle is not None:
            toggle.setEnabled(False)
        combo = self.channel_cards[channel].get("compliance_policy_combo")
        if combo is not None:
            combo.setEnabled(False)
        self.status.emit(
            f"Keithley CH {channel}: compliance policy '{policy_str}' requested"
        )
        self.characterization_card.refresh_shared_source_configuration()
        self._controller.call("set_compliance_policy", (channel, policy_str))
        return True

    def _request_characterization_policy_transition(
        self,
        channel: str,
        policy: str,
        temporary: bool,
        on_applied: Callable[[str], None],
        on_failed: Callable[[str], None],
    ) -> bool:
        """Apply a characterization-only policy through the normal card path.

        The normal page owns the pending request and its result/readback.  The
        characterization card receives callbacks only after the adapter has
        confirmed the exact requested policy, which prevents it from starting
        a worker on a stale UI value.
        """

        if channel not in self.channel_cards:
            return False
        if policy not in {"stop", "warn_clamp", "skip"}:
            return False
        if channel in self._characterization_policy_requests:
            return False
        if self._pending_compliance_policy:
            return False
        self._characterization_policy_requests[channel] = (
            policy,
            bool(temporary),
            on_applied,
            on_failed,
        )
        if not self._set_compliance_policy(channel, policy):
            self._characterization_policy_requests.pop(channel, None)
            return False
        return True

    def _compliance_increase_is_blocked(
        self,
        channel: str,
        level_si: float,
        *,
        mode: str | None = None,
    ) -> bool:
        if self._compliance_policy.get(channel) == "skip":
            return False
        blocked = self._compliance_block_levels.get(channel)
        if channel not in self._compliance_warning_channels or blocked is None:
            return False
        blocked_mode = self._compliance_block_modes.get(channel)
        if (
            blocked_mode is None
            or (mode is not None and mode != blocked_mode)
            or abs(blocked) < 1e-9
        ):
            return False
        tolerance = max(abs(blocked), 1.0) * 1e-12
        return abs(float(level_si)) > abs(blocked) + tolerance

    def _show_compliance_increase_blocked(self, channel: str, level_si: float) -> None:
        blocked = self._compliance_block_levels.get(channel)
        detail = (
            f"CH {channel} is at COMPLIANCE. Increasing the source to "
            f"{level_si:.12g} SI is blocked; reduce the source or edit the "
            "compliance/limit settings first. Hardware and laboratory safety "
            "limits remain enforced."
        )
        if blocked is not None:
            detail += f" The last accepted source level was {blocked:.12g} SI."
        self.banner.last_message = detail
        self.banner.last_severity = "warning"
        self.status.emit(f"Keithley CH {channel}: source increase blocked by compliance")

    def _apply_restored_source_request(self, request: KeithleySourceRequest) -> None:
        channel = request.channel
        source_dimension = (
            DIMENSION_CURRENT if request.mode == "current" else DIMENSION_VOLTAGE
        )
        compliance_dimension = (
            DIMENSION_VOLTAGE if request.mode == "current" else DIMENSION_CURRENT
        )
        snapshot = self._channel_form_snapshots[channel]
        restored = replace(
            snapshot,
            source_mode=request.mode,
            source_level=format_quantity_auto(request.level_si, source_dimension),
            compliance=format_quantity_auto(
                request.compliance_si, compliance_dimension
            ),
            nplc=f"{request.nplc:.9g}",
            settling_time=format_quantity_auto(request.settle_time_s, DIMENSION_TIME),
            sense_mode=request.sense_mode,
            source_autorange=request.source_autorange,
            source_range=(
                "AUTO"
                if request.source_range_si is None
                else format_quantity_auto(request.source_range_si, source_dimension)
            ),
            measure_voltage_autorange=request.measure_voltage_autorange,
            measure_voltage_range=(
                "AUTO"
                if request.measure_voltage_range_si is None
                else format_quantity_auto(
                    request.measure_voltage_range_si, DIMENSION_VOLTAGE
                )
            ),
            measure_current_autorange=request.measure_current_autorange,
            measure_current_range=(
                "AUTO"
                if request.measure_current_range_si is None
                else format_quantity_auto(
                    request.measure_current_range_si, DIMENSION_CURRENT
                )
            ),
        )
        self._channel_form_snapshots[channel] = restored
        self._source_value_cache[(channel, request.mode)] = (
            restored.source_level,
            restored.compliance,
            restored.source_range,
        )
        if channel == self.channel.currentText():
            self._load_form_snapshot(restored)

    def _style_output_toggle(self, enabled: bool) -> None:
        self.output_toggle.setText("OUTPUT ON" if enabled else "OUTPUT OFF")
        self.output_toggle.setObjectName("outputOnButton" if enabled else "outputOffButton")
        self.output_toggle.style().unpolish(self.output_toggle)
        self.output_toggle.style().polish(self.output_toggle)

    def _request_compliance_recovery(self, channel: str, choice: str) -> None:
        if channel not in self.channel_cards or choice not in {
            "restore_previous",
            "keep_off",
        }:
            return
        if self._compliance_recovery_pending[channel]:
            return
        if self._device_state_value == "DISCONNECTED":
            self.banner.show_message(
                f"Connect and verify Keithley before recovering channel {channel}.",
                severity="error",
                timeout_ms=12_000,
            )
            return
        self._compliance_recovery_pending[channel] = True
        self._pending_recovery_choice[channel] = choice
        self._update_output_readiness()
        self._update_live_controls()
        self.status.emit(
            f"Keithley CH {channel}: compliance recovery {choice} requested; OUTPUT remains OFF"
        )
        self._controller.call("recover_from_compliance", (channel, choice))

    def _result(self, operation: str, result: object) -> None:
        if operation == "read_configuration" and isinstance(
            result, KeithleyConfigurationReadback
        ):
            self._last_configuration_readback = result
            self._last_configuration_readback_at = datetime.now(UTC)
            self._readback_pending = False
            for channel in result.channels:
                self._confirmed_output_off_modes[channel.channel] = channel.output_off_mode
                self._set_channel_output(channel.channel, channel.output_enabled)
            self._update_output_readiness()
            self.status.emit(
                "Keithley: channel A/B settings read using queries only"
            )
            self._show_configuration_readback(result)
        elif operation == "set_dut_output_off_mode" and isinstance(
            result, KeithleyOutputOffModeResult
        ):
            channel = result.channel
            if result.output_enabled:
                self._dut_isolation_phase = "restore_failed"
                self._dut_isolation_channel = channel
                self._update_output_readiness()
                self._update_live_controls()
                QMessageBox.critical(
                    self,
                    "Keithley DUT connection",
                    f"Channel {channel} did not remain OUTPUT OFF. Do not handle "
                    "the DUT; relay state is not confirmed.",
                )
                return
            self._confirmed_output_off_modes[channel] = result.mode
            self._set_channel_output(channel, False)
            if (
                result.mode == "high_impedance"
                and self._dut_isolation_phase == "entering_high_z"
                and self._dut_isolation_channel == channel
            ):
                self._dut_isolation_phase = "operator_modal"
                self._update_output_readiness()
                self._update_live_controls()
                QMessageBox.information(
                    self,
                    f"Channel {channel} DUT connection",
                    f"Channel {channel} is isolated (HIGH-Z).\n\n"
                    "You may now physically disconnect or connect the DUT.\n\n"
                    "Click OK when finished. The application will reconnect "
                    "the measurement path and verify NORMAL mode.",
                )
                self._dut_isolation_phase = "restoring_normal"
                self._update_output_readiness()
                self._update_live_controls()
                self.status.emit(
                    f"Keithley CH {channel}: restoring NORMAL relay mode"
                )
                self._controller.call(
                    "set_dut_output_off_mode",
                    (channel, "normal"),
                )
            elif (
                result.mode == "normal"
                and self._dut_isolation_phase
                in {"restoring_normal", "restore_failed"}
                and self._dut_isolation_channel == channel
            ):
                self._dut_isolation_phase = "idle"
                self._dut_isolation_channel = None
                self._update_output_readiness()
                self._update_live_controls()
                self.banner.show_message(
                    f"Keithley CH {channel}: DUT path reconnected and "
                    "OUTPUT_NORMAL verified. OUTPUT remains OFF.",
                    severity="success",
                    timeout_ms=10_000,
                )
                self.status.emit(
                    f"Keithley CH {channel}: NORMAL relay mode verified"
                )
        elif operation == "measure" and hasattr(result, "current_a"):
            measurement = result
            self._measure_pending = False
            if hasattr(measurement, "output_enabled"):
                self._set_channel_output(
                    str(measurement.channel), bool(measurement.output_enabled)
                )
            self._update_channel_measurement(measurement)
            channel = str(measurement.channel)
            if getattr(measurement, "compliance_detected", False):
                self._mark_channel_compliance(channel, measurement)
            else:
                self._clear_channel_compliance(channel)
            self.readout.setText(
                f"I: {measurement.current_a * 1e3:.8g} mA   "
                f"V: {measurement.voltage_v * 1e3:.8g} mV   P: {measurement.power_w * 1e6:.8g} µW"
                + ("   COMPLIANCE" if measurement.compliance_detected else "")
                + (
                    "   HIGH-Z / FLOATING — derived V/I shown for thaTEC compatibility"
                    if not getattr(measurement, "measurement_path_connected", True)
                    else ""
                )
            )
            self.status.emit("Keithley measurement completed")
        elif operation == "set_compliance_policy":
            channel = next(
                iter(self._pending_compliance_policy), self.channel.currentText()
            )
            characterization_request = self._characterization_policy_requests.pop(
                channel, None
            )
            self._pending_compliance_policy.pop(channel, None)
            self._previous_compliance_policy.pop(channel, None)
            if isinstance(result, bool):
                policy_str = "stop" if result else "warn_clamp"
            elif isinstance(result, str):
                policy_str = result
            else:
                policy_str = "stop"
            characterization_error: str | None = None
            characterization_callbacks: tuple[
                Callable[[str], None], Callable[[str], None]
            ] | None = None
            if characterization_request is not None:
                desired_policy, temporary, on_applied, on_failed = (
                    characterization_request
                )
                characterization_callbacks = (on_applied, on_failed)
                if policy_str != desired_policy:
                    characterization_error = (
                        f"Keithley returned {policy_str!r}; expected {desired_policy!r}."
                    )
                else:
                    try:
                        readback_policy = str(
                            self._controller.adapter_for_run().compliance_policy(channel)
                        )
                    except Exception as exc:
                        characterization_error = (
                            f"Keithley compliance policy readback failed: {exc}"
                        )
                    else:
                        if readback_policy != desired_policy:
                            characterization_error = (
                                "Keithley compliance policy readback returned "
                                f"{readback_policy!r}; expected {desired_policy!r}."
                            )
                if characterization_error is None:
                    if temporary:
                        self._characterization_policy_runtime[channel] = desired_policy
                    else:
                        self._characterization_policy_runtime.pop(channel, None)
            if channel in self.channel_cards:
                self._compliance_policy[channel] = policy_str
                self._stop_on_compliance[channel] = (policy_str == "stop")
                keep_locked = (
                    characterization_request is not None
                    and (
                        characterization_error is not None
                        or characterization_request[1]
                    )
                )
                combo = self.channel_cards[channel].get("compliance_policy_combo")
                if combo is not None:
                    combo.setEnabled(not keep_locked)
                    combo.blockSignals(True)
                    for i in range(combo.count()):
                        if combo.itemData(i) == policy_str:
                            combo.setCurrentIndex(i)
                            break
                    combo.blockSignals(False)
                toggle = self.channel_cards[channel].get("stop_compliance_toggle")
                if toggle is not None:
                    toggle.setEnabled(not keep_locked)
                if policy_str == "stop" and channel in self._compliance_warning_channels:
                    # The operator changed the policy after a continue-mode
                    # warning was already visible. The adapter has now
                    # disabled only this channel; mirror that transition and
                    # expose the same recovery choices as a fresh trip.
                    self._mark_channel_compliance(channel)
            self.status.emit(
                f"Keithley CH {channel}: compliance policy '{policy_str}' active"
            )
            self.characterization_card.refresh_shared_source_configuration()
            if characterization_callbacks is not None:
                on_applied, on_failed = characterization_callbacks
                if characterization_error is None:
                    on_applied(policy_str)
                else:
                    on_failed(characterization_error)
        elif operation == "recover_from_compliance" and isinstance(result, dict):
            channel = str(result.get("channel", ""))
            if channel not in self.channel_cards:
                return
            self._compliance_recovery_pending[channel] = False
            self._pending_recovery_choice.pop(channel, None)
            self._clear_channel_compliance(channel)
            self._set_channel_output(channel, False)
            restored_request = result.get("restored_request")
            if isinstance(restored_request, KeithleySourceRequest):
                self._apply_restored_source_request(restored_request)
            choice = str(result.get("choice", "keep_off"))
            self.banner.show_message(
                f"Keithley CH {channel}: compliance acknowledged ({choice}); "
                "OUTPUT remains OFF. Apply settings and enable it explicitly.",
                severity="warning",
                timeout_ms=12_000,
            )
            self.status.emit(
                f"Keithley CH {channel}: compliance recovery complete; OUTPUT remains OFF"
            )
        elif operation == "configure":
            channel = self._pending_channels.pop("configure", self.channel.currentText())
            mode = self._pending_config_modes.pop(channel, "measure_only")
            if mode == "measure_only":
                self._configured_channels.discard(channel)
            else:
                self._configured_channels.add(channel)
            self._set_channel_output(channel, False)
            self._update_output_readiness()
            if (
                self._auto_enable_channel == channel
                and "set_output" not in self._pending_channels
                and self._pending_output_group is None
            ):
                self._pending_channels["set_output"] = channel
                self._pending_output_enabled[channel] = True
                self.status.emit(f"Keithley CH {channel}: configuration verified; enabling OUTPUT")
                self._update_output_readiness()
                self._controller.call("set_output", (channel, True))
            else:
                if self._auto_enable_channel == channel:
                    self._auto_enable_channel = None
                self.banner.show_message(
                    f"Keithley CH {channel}: all instrument settings applied and "
                    "verified by readback; software settling time validated locally. "
                    "OUTPUT remains OFF.",
                    severity="success",
                    timeout_ms=8_000,
                )
                self.status.emit(f"Keithley CH {channel} configured while OUTPUT is OFF")
        elif operation == "set_output":
            channel = self._pending_channels.pop("set_output", self.channel.currentText())
            self._pending_output_enabled.pop(channel, None)
            self._auto_enable_channel = None
            if isinstance(result, bool):
                self._set_channel_output(channel, result)
                self.status.emit(f"Keithley CH {channel} OUTPUT {'ON' if result else 'OFF'}")
            else:
                self._set_channel_output_unknown(channel)
                self.status.emit(f"Keithley CH {channel} OUTPUT UNKNOWN: missing readback")
            self._dispatch_deferred_channel_off()
        elif operation == "set_output_group":
            pending = self._pending_output_group
            self._pending_output_group = None
            if isinstance(result, Mapping):
                channels = pending[0] if pending is not None else tuple(result)
                for channel in channels:
                    actual_enabled = result.get(channel)
                    if channel not in self.channel_cards:
                        continue
                    if isinstance(actual_enabled, bool):
                        self._set_channel_output(channel, actual_enabled)
                    else:
                        self._set_channel_output_unknown(channel)
                if pending is not None:
                    values = [result.get(ch) for ch in pending[0]]
                    state = (
                        "UNKNOWN" if any(not isinstance(value, bool) for value in values)
                        else "ON" if all(values)
                        else "OFF" if not any(values)
                        else "MIXED"
                    )
                    self.status.emit(
                        "Keithley CH "
                        + "+".join(pending[0])
                        + " OUTPUT "
                        + state
                    )
            elif pending is not None:
                for channel in pending[0]:
                    self._set_channel_output_unknown(channel)
            self._dispatch_deferred_group_off()
        elif operation == "ramp_to_zero":
            channel = self._pending_channels.pop("ramp_to_zero", self.channel.currentText())
            self._set_channel_output(channel, False)
            self._auto_enable_channel = None
            self.status.emit(f"Keithley CH {channel} ramped to zero; OUTPUT OFF")
        elif operation == "ramp_to_level" and hasattr(result, "final_measurement"):
            channel = self._pending_channels.pop("ramp_to_level", self.channel.currentText())
            self._ramp_pending = False
            self.ramp_execute_button.setText("Ramp to target")
            self.level.setText(self.ramp_target.text())
            self._source_value_cache[(channel, self.mode.currentText())] = (
                self.level.text(),
                self.compliance.text(),
                self.source_range.text(),
            )
            final_measurement = result.final_measurement
            self._update_channel_measurement(final_measurement)
            if getattr(final_measurement, "compliance_detected", False):
                self._mark_channel_compliance(channel, final_measurement)
                self._set_channel_output(
                    channel, bool(getattr(final_measurement, "output_enabled", True))
                )
            else:
                self._clear_channel_compliance(channel)
                self._set_channel_output(channel, True)
            self.ramp_preview.setText(
                f"Ramp completed: {len(result.levels_si)} point(s), target "
                f"{result.target_si:.6g} SI."
            )
            self.status.emit(f"Keithley CH {channel}: manual ramp completed")
        elif operation == "update_source_compliance":
            channel = self._pending_channels.pop("update_source_compliance", self.channel.currentText())
            mode, self._pending_compliance_mode = self._pending_compliance_mode, None
            if isinstance(result, (int, float)) and not isinstance(result, bool) and math.isfinite(result) and mode in {"current", "voltage"}:
                unit = DIMENSION_VOLTAGE if mode == "current" else DIMENSION_CURRENT
                self.status.emit(f"Keithley CH {channel}: compliance verified: {format_quantity_auto(result, unit)}")
                self._dispatch_deferred_compliance()
            else:
                self._deferred_compliance.clear()
                self.status.emit(f"Keithley CH {channel}: compliance readback missing")

    def _error(self, operation: str, error: str) -> None:
        if operation == "recover_from_compliance":
            channel = next(
                iter(self._pending_recovery_choice), self.channel.currentText()
            )
            if channel in self._compliance_recovery_pending:
                self._compliance_recovery_pending[channel] = False
                self._compliance_recovery_available.add(channel)
                self._compliance_channels.add(channel)
            self._update_output_readiness()
            self._update_live_controls()
            self.banner.show_message(
                f"Keithley CH {channel} compliance recovery failed; that channel "
                f"remains locked and OFF: {error}",
                severity="error",
                timeout_ms=0,
            )
            self.status.emit(
                f"Keithley CH {channel} compliance recovery failed: {error}"
            )
            return
        if operation == "set_compliance_policy":
            channel = next(
                iter(self._pending_compliance_policy), self.channel.currentText()
            )
            characterization_request = self._characterization_policy_requests.pop(
                channel, None
            )
            previous = self._previous_compliance_policy.pop(
                channel, self._compliance_policy.get(channel, "stop")
            )
            self._pending_compliance_policy.pop(channel, None)
            if isinstance(previous, bool):
                prev_policy = "stop" if previous else "warn_clamp"
            else:
                prev_policy = str(previous)
            self._compliance_policy[channel] = prev_policy
            self._stop_on_compliance[channel] = (prev_policy == "stop")
            keep_locked = (
                characterization_request is not None
                and not characterization_request[1]
            )
            if channel in self.channel_cards:
                combo = self.channel_cards[channel].get("compliance_policy_combo")
                if combo is not None:
                    combo.setEnabled(not keep_locked)
                    combo.blockSignals(True)
                    for i in range(combo.count()):
                        if combo.itemData(i) == prev_policy:
                            combo.setCurrentIndex(i)
                            break
                    combo.blockSignals(False)
                toggle = self.channel_cards[channel].get("stop_compliance_toggle")
                if toggle is not None:
                    toggle.setEnabled(not keep_locked)
            self._update_output_readiness()
            self.banner.show_message(
                f"Keithley CH {channel}: compliance policy was not applied; "
                f"the previous setting remains active. {error}",
                severity="error",
                timeout_ms=15_000,
            )
            self.status.emit(f"Keithley CH {channel}: compliance policy failed: {error}")
            self.characterization_card.refresh_shared_source_configuration()
            if characterization_request is not None:
                _desired, _temporary, _on_applied, on_failed = characterization_request
                on_failed(error)
            return
        if operation == "set_dut_output_off_mode":
            channel = self._dut_isolation_channel
            restoring = self._dut_isolation_phase in {
                "restoring_normal",
                "restore_failed",
            }
            self._dut_isolation_phase = "restore_failed" if restoring else "idle"
            if not restoring:
                self._dut_isolation_channel = None
            self._update_output_readiness()
            self._update_live_controls()
            if restoring and channel is not None:
                message = (
                    f"Channel {channel} OUTPUT remains OFF, but NORMAL relay mode "
                    f"was not confirmed: {error} Use Retry NORMAL before normal work."
                )
                self.banner.show_message(
                    message,
                    severity="error",
                    timeout_ms=0,
                )
                QMessageBox.critical(
                    self,
                    "Keithley DUT connection",
                    message,
                )
            else:
                QMessageBox.critical(
                    self,
                    "Keithley DUT connection",
                    "HIGH-Z isolation was not confirmed. Do not disconnect or "
                    f"connect the DUT. {error}",
                )
            return
        if operation == "read_configuration":
            self._readback_pending = False
            self._update_output_readiness()
        if operation == "measure":
            self._measure_pending = False
        if operation == "update_source_compliance":
            channel = self._pending_channels.pop("update_source_compliance", self.channel.currentText())
            self._pending_compliance_mode = None
            self._deferred_compliance.clear()
            self.banner.show_message(
                f"Keithley CH {channel}: failed to update compliance: {error}",
                severity="error",
                timeout_ms=12_000,
            )
        if operation == "configure":
            channel = self._pending_channels.pop("configure", self.channel.currentText())
            self._pending_config_modes.pop(channel, None)
        if operation == "set_output":
            channel = self._pending_channels.pop("set_output", self.channel.currentText())
            self._pending_output_enabled.pop(channel, None)
            self._set_channel_output_unknown(channel)
            self._dispatch_deferred_channel_off()
        if operation == "set_output_group":
            pending = self._pending_output_group
            self._pending_output_group = None
            if pending is not None:
                for channel in pending[0]:
                    self._set_channel_output_unknown(channel)
            self._dispatch_deferred_group_off()
        if operation == "ramp_to_level":
            channel = self._pending_channels.pop("ramp_to_level", self.channel.currentText())
            self._ramp_pending = False
            self.ramp_execute_button.setText("Ramp to target")
            if self._device_state_value == "COMPLIANCE":
                # A ramp may terminate because this channel reached its
                # hardware compliance. Preserve the other channel and reflect
                # the selected policy instead of applying a blanket shutdown.
                self._mark_channel_compliance(channel)
                if not self._stop_on_compliance[channel]:
                    self._set_channel_output(channel, True)
            else:
                self._set_channel_output(channel, False)
            self._update_ramp_defaults()
        if operation in {"configure", "set_output", "ramp_to_zero"}:
            self._auto_enable_channel = None
            if operation == "ramp_to_zero" and self._output_states[self.channel.currentText()]:
                self.output_toggle.blockSignals(True)
                self.output_toggle.setChecked(True)
                self.output_toggle.blockSignals(False)
                self._style_output_toggle(True)
            else:
                self._reset_output_toggle()
            self._update_output_readiness()
        if operation in {
            "configure",
            "read_configuration",
            "measure",
            "set_output",
            "set_output_group",
            "ramp_to_zero",
            "ramp_to_level",
        }:
            QMessageBox.warning(self, "Keithley", error)
