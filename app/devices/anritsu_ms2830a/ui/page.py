"""Manual-control UI for the Anritsu MS2830A module."""

# ruff: noqa: F401
from __future__ import annotations

import hashlib
import math
import re
import sys
import time
from collections import deque
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from itertools import pairwise
from pathlib import Path
from typing import ClassVar, Literal
from uuid import uuid4

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import (
    QEvent,
    QObject,
    QPoint,
    QRectF,
    QRunnable,
    QSignalBlocker,
    Qt,
    QThread,
    QThreadPool,
    QTimer,
    Signal,
    Slot,
)
from PySide6.QtGui import QCloseEvent, QFontMetrics, QResizeEvent
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QProgressBar,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    CardWidget,
    CheckBox,
    ComboBox,
    FlowLayout,
    FluentIcon,
    Flyout,
    FlyoutAnimationType,
    FlyoutViewBase,
    InfoBar,
    InfoBarPosition,
    LineEdit,
    PlainTextEdit,
    PrimaryPushButton,
    ProgressBar,
    PushButton,
    ScrollArea,
    SpinBox,
    StrongBodyLabel,
    SubtitleLabel,
    TitleLabel,
    ToggleButton,
    TransparentPushButton,
    TransparentToggleToolButton,
    TransparentToolButton,
    isDarkTheme,
)

from app.devices.anritsu_ms2830a import (
    ANRITSU_PREAMPLIFIER_OPTIONS,
    AdvancedSpectrumConfig,
    AdvancedSpectrumSnapshot,
    AnritsuConfigurationSnapshot,
    AnritsuFullConfigurationReadback,
    InstrumentAverageResult,
    InstrumentAverageTarget,
    ReferenceSpectrum,
    SignalGeneratorConfig,
    SignalGeneratorSnapshot,
    SpectrumConfig,
    SpectrumTrace,
    frequency_option_for,
)
from app.devices.anritsu_ms2830a.acquisition_context import spectrum_configuration_fingerprint
from app.devices.anritsu_ms2830a.sweep_timing import (
    SpectrumTimingSettings,
    SpectrumTimingSnapshot,
    timing_comparison_key,
)
from app.devices.anritsu_ms2830a.ui.manual_archive_worker import ManualArchiveWorker
from app.devices.anritsu_ms2830a.ui.readback_dialog import AnritsuReadbackDialog
from app.devices.anritsu_ms2830a.ui.sweep_timing_dialog import SweepTimingDialog
from app.domain.errors import ConfigurationError, ExecutionError, SafetyViolation
from app.domain.manual_metadata import (
    DeviceStateSnapshot,
    ManualMetadataValue,
    StationParameterSnapshot,
)
from app.domain.quantities import (
    DIMENSION_CURRENT,
    DIMENSION_DB,
    DIMENSION_DBM,
    DIMENSION_FREQUENCY,
    DIMENSION_TIME,
    DIMENSION_VOLTAGE,
    QuantityError,
    format_quantity_auto,
    parse_quantity,
)
from app.domain.spectrum_averaging import InstrumentAverageProvenance
from app.recipes.parameter_registry import SWEEPABLE_PARAMETERS, sweep_default
from app.safety.anritsu import (
    ANRITSU_REFERENCE_LEVEL_MAX_DBM,
    ANRITSU_REFERENCE_LEVEL_MIN_DBM,
    ANRITSU_SWEEP_POINT_COUNTS,
    normalize_anritsu_detector,
    validate_anritsu_spectrum,
)
from app.settings.models import StationSettings
from app.spectrum import (
    LinearPowerAverager,
    SpectrumAnalysisParameters,
    SpectrumCleanupResult,
    SpectrumDisplayState,
    SpectrumDisplayTrace,
    SpectrumPeak,
    apply_reference_operation,
    build_display_state,
    frequency_grids_match,
)
from app.spectrum.analysis import SPECTRUM_FILTER_LABELS, SPECTRUM_FILTER_ORDER
from app.spectrum.comparison_view import compare_power, convert_power_view, display_state
from app.spectrum.streaming_statistics import RollingPowerAverage, dbm_to_w
from app.spectrum.stripe_correction import (
    AutomaticStripeSettings,
    AutomaticStripeTemplate,
    StripeBands,
    apply_stripe_reference,
    build_automatic_stripe_template,
    build_stripe_offsets,
    reconstruct_stripe_bands,
    stripe_band_mask,
)
from app.spectrum.transient_analysis import SpectrogramCapture, TransientReferenceSpectrum
from app.storage import (
    ManualSpectrumArchive,
    ManualSpectrumSaveMode,
    ReferenceHdf5Store,
)
from app.storage.saved_spectrum_view import SavedSpectrumView
from app.ui.common import line_edit as _line
from app.ui.design_system import plot_theme, tokens_for
from app.ui.dialogs import StationDialog
from app.ui.dialogs import StationFileDialog as QFileDialog
from app.ui.dialogs import StationMessageBox as QMessageBox
from app.ui.widgets import FluentTabView, LimitField, NotificationBanner, SpectrumPlotWidget
from app.ui.widgets.plot_ownership import create_plot_widget, own_plot_item_menus
from app.ui.workers import DeviceController

from .analysis_settings_dialog import SpectrumAnalysisSettingsDialog
from .analysis_worker import (
    SpectrogramAnalysisOutcome,
    SpectrogramAnalysisRequest,
    SpectrumAnalysisController,
    SpectrumAnalysisOutcome,
    SpectrumAnalysisRequest,
    spectrogram_color_levels,
)
from .background_assistant import BackgroundCorrectionAssistant
from .correction_card import SpectrumCorrectionWorkspace
from .manual_save import ManualSpectrumSaveDialog, ManualSpectrumSaveOptions
from .peak_analysis import PeakTableDialog, PeakTrackingWindow
from .spectrum_controls import (
    AveragingTargetControls,
    PlotRangeController,
    PlotScaleDialog,
    SpectrumCorrectionControls,
    StripeCorrectionControls,
    StripeSwitch,
)
from .spectrum_workbench import SpectrumWorkbench
from .transient_recorder_dialog import TransientSpectrogramDialog


@dataclass(frozen=True, slots=True)
class _BackgroundReadback:
    generation: int | None
    fingerprint: str
    rbw_hz: float


class AnritsuPageState(StrEnum):
    DISCONNECTED = "disconnected"
    IDLE = "idle"
    STARTING_LIVE = "starting_live"
    LIVE = "live"
    AVERAGING_SIGNAL = "averaging_signal"
    AVERAGING_REFERENCE = "averaging_reference"
    ACQUIRING_SPECTRUM = "acquiring_spectrum"
    ACQUIRING_REFERENCE = "acquiring_reference"
    RECORDING_SPECTROGRAM = "recording_spectrogram"
    CONFIGURING = "configuring"
    STOPPING = "stopping"
    ERROR = "error"


_TRACE_FETCH_OPERATIONS = {
    "fetch_trace", "fetch_current_trace", "fetch_current_trace_fast",
    "single_sweep", "unaveraged_sweep", "acquire_fresh_trace", "poll_synchronized_live",
}
_LIVE_FRAME_OPERATIONS = {"fetch_current_trace_fast", "poll_synchronized_live"}
_INSTRUMENT_AVERAGE_OPERATIONS = {"instrument_average", "instrument_average_live"}
_SWEEP_TIMING_OPERATIONS = {"read_sweep_timing", "configure_sweep_timing"}

_CSV_UNIT_COLUMNS: dict[str, str] = {
    "dBm": "power_dbm",
    "dB": "delta_db",
    "W": "power_w",
    "ratio": "ratio_linear",
    "linear ratio": "ratio_linear",
    "mW²": "power_mw2",
    "mW^2": "power_mw2",
}


def _format_utc_hms(timestamp: datetime) -> str:
    """Format a UTC timestamp compactly for status footers."""
    if timestamp.tzinfo is None:
        return f"{timestamp:%H:%M:%S UTC}"
    return f"{timestamp.astimezone(UTC):%H:%M:%S UTC}"


def _set_dynamic_property(widget: QWidget, name: str, value: object) -> bool:
    """Set a QSS dynamic property and repolish only when the value actually changed."""
    if widget.property(name) == value:
        return False
    widget.setProperty(name, value)
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)
    return True


def _is_native_windows_qpa() -> bool:
    if sys.platform != "win32":
        return False
    app = QApplication.instance()
    return app is None or app.platformName().lower() == "windows"


def _ensure_win32_taskbar_window(widget: QWidget) -> None:
    """Ensure an unowned top-level floating window gets native Windows taskbar minimization."""
    if not _is_native_windows_qpa():
        return
    try:
        import win32con
        import win32gui

        hwnd = int(widget.winId())
        if hwnd:
            ex_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
            updated = (ex_style | win32con.WS_EX_APPWINDOW) & ~win32con.WS_EX_TOOLWINDOW
            if updated != ex_style:
                win32gui.SetWindowLong(hwnd, win32con.GWL_EXSTYLE, updated)
    except (ImportError, OSError, RuntimeError, ValueError):
        return
    except Exception as exc:
        if type(exc).__name__ != "error":
            raise
        return


def _apply_win32_topmost(widget: QWidget, *, topmost: bool) -> None:
    """Bring a top-level window cleanly to the front of its Windows Z-order band."""
    if not _is_native_windows_qpa():
        return
    try:
        import win32con
        import win32gui

        hwnd = int(widget.winId())
        if hwnd:
            insert_after = win32con.HWND_TOPMOST if topmost else win32con.HWND_NOTOPMOST
            flags = win32con.SWP_NOMOVE | win32con.SWP_NOSIZE
            win32gui.SetWindowPos(hwnd, insert_after, 0, 0, 0, 0, flags)
            if not topmost:
                win32gui.SetWindowPos(hwnd, win32con.HWND_TOP, 0, 0, 0, 0, flags)
    except (ImportError, OSError, RuntimeError, ValueError):
        return
    except Exception as exc:
        if type(exc).__name__ != "error":
            raise
        return


def _show_floating_quicksave_toast(
    window: StationDialog,
    banner: NotificationBanner,
    message: str,
    *,
    severity: str,
    bottom_clearance: int,
) -> None:
    """Present a width-constrained, middle-elided Fluent InfoBar above the footer."""
    banner.clear_message()
    normalized = severity.strip().lower()
    banner.last_message = message
    banner.last_severity = normalized
    methods = {
        "info": InfoBar.info,
        "success": InfoBar.success,
        "warning": InfoBar.warning,
        "error": InfoBar.error,
    }
    factory = methods.get(normalized, InfoBar.warning)
    title = "QuickSave" if normalized == "success" else normalized.title()

    details_line = message
    filename_line: str | None = None
    if " (" in message and message.startswith("QuickSaved ") and message.endswith(")"):
        prefix, rest = message.split(" (", 1)
        filename_line = prefix[len("QuickSaved "):].strip()
        details_line = rest[:-1].strip()

    max_w = min(560, max(300, window.width() - 48))
    max_text_w = max(180, max_w - 84)
    duration = 7000 if normalized == "success" else 10_000
    bar = factory(
        title=title,
        content=details_line,
        orient=Qt.Orientation.Vertical,
        isClosable=True,
        duration=duration,
        position=InfoBarPosition.NONE,
        parent=window,
    )
    banner._active_bar = bar
    content_label = getattr(bar, "contentLabel", None)
    if content_label is not None:
        fm = QFontMetrics(content_label.font())
        lines: list[str] = [details_line]
        if filename_line:
            lines.append(
                fm.elidedText(filename_line, Qt.TextElideMode.ElideMiddle, max_text_w)
            )
        rendered = "\n".join(lines)
        content_label.setWordWrap(True)
        content_label.setMaximumWidth(max_text_w)
        content_label.setText(rendered)
        content_label.setToolTip(message)
    bar.setMaximumWidth(max_w)
    layout = bar.layout()
    if layout is not None:
        layout.activate()
    bar.adjustSize()
    _position_floating_quicksave_toast(window, banner, bottom_clearance=bottom_clearance)
    bar.raise_()


def _position_floating_quicksave_toast(
    window: StationDialog,
    banner: NotificationBanner,
    *,
    bottom_clearance: int,
) -> None:
    bar = getattr(banner, "_active_bar", None)
    if bar is None:
        return
    try:
        if not bar.isVisible():
            return
        x = max(16, window.width() - bar.width() - 20)
        y = max(48, window.height() - bar.height() - bottom_clearance)
        bar.move(x, y)
    except RuntimeError:
        return


def _configure_floating_window(
    window: StationDialog,
    owner: QWidget | None = None,
    *,
    stay_on_top: bool = False,
) -> None:
    """Make a non-modal floating window an independent taskbar window on Windows.

    Passing a non-None parent to a top-level QDialog/QWidget sets Win32
    GWLP_HWNDPARENT (owned window), which suppresses taskbar minimization and
    shrinks the window to a tiny bottom-left desktop bar.  Using parent=None
    with explicit Qt.Window + min/max/close flags keeps native taskbar
    minimization while the owner tracks and closes the window on teardown.
    """
    flags = (
        (window.windowFlags() & ~Qt.WindowType.Dialog)
        | Qt.WindowType.Window
        | Qt.WindowType.WindowTitleHint
        | Qt.WindowType.WindowSystemMenuHint
        | Qt.WindowType.WindowMinMaxButtonsHint
        | Qt.WindowType.WindowCloseButtonHint
    )
    if stay_on_top:
        flags |= Qt.WindowType.WindowStaysOnTopHint
    else:
        flags &= ~Qt.WindowType.WindowStaysOnTopHint
    window.setWindowFlags(flags)
    window.setModal(False)
    if owner is not None:
        host = owner.window()
        if host is not None and not host.windowIcon().isNull():
            window.setWindowIcon(host.windowIcon())
        owner.destroyed.connect(window.close)


class _ReferenceIoSignals(QObject):
    finished = Signal(object, str, object, object, object)


class _ReferenceIoTask(QRunnable):
    """Run ReferenceHdf5Store save/load off the GUI thread."""

    def __init__(
        self,
        operation: Literal["save", "load"],
        path: Path,
        *,
        reference: ReferenceSpectrum | None = None,
        simulation_mode: bool | None = None,
    ) -> None:
        super().__init__()
        self.signals = _ReferenceIoSignals()
        self._operation = operation
        self._path = path
        self._reference = reference
        self._simulation_mode = simulation_mode

    def run(self) -> None:
        try:
            if self._operation == "save":
                if self._reference is None:
                    raise ValueError("There is no reference spectrum to save.")
                result = ReferenceHdf5Store.save(
                    self._path,
                    self._reference,
                    simulation_mode=self._simulation_mode,
                )
            else:
                result = ReferenceHdf5Store.load(
                    self._path,
                    expected_simulation_mode=self._simulation_mode,
                )
        except (ExecutionError, OSError, RuntimeError, TypeError, ValueError) as exc:
            try:
                self.signals.finished.emit(self, self._operation, self._path, None, exc)
            except RuntimeError:
                pass
        else:
            try:
                self.signals.finished.emit(self, self._operation, self._path, result, None)
            except RuntimeError:
                pass


class _QuickSaveSignals(QObject):
    finished = Signal(object, str, object, object)


class _QuickSaveTask(QRunnable):
    """Run non-blocking QuickSave (HDF5 + metadata JSON + PNG) off the GUI thread."""

    def __init__(self, source_window: str, request: object) -> None:
        super().__init__()
        self.signals = _QuickSaveSignals()
        self._source_window = source_window
        self._request = request

    def run(self) -> None:
        try:
            from app.storage.spectrogram_session_store import save_spectrogram_quicksave

            result = save_spectrogram_quicksave(self._request)
        except Exception as exc:  # noqa: BLE001 - worker boundary reports all I/O failures
            try:
                self.signals.finished.emit(self, self._source_window, None, str(exc))
            except RuntimeError:
                pass
        else:
            try:
                self.signals.finished.emit(self, self._source_window, result, None)
            except RuntimeError:
                pass


class _ContinuousLogWorker(QObject):
    """Serialized background writer for ContinuousSpectrogramLogger."""

    opened = Signal(int, object)
    frame_committed = Signal(int, int)
    closed = Signal(int, object)
    failed = Signal(int, str, str)

    def __init__(self) -> None:
        super().__init__()
        self._logger: object | None = None
        self._session_id: int = 0

    @Slot(int, object, object, str, str, str, object, str)
    def open_session(
        self,
        session_id: int,
        path: object,
        initial_snapshot: object,
        source_label: str,
        acquisition_mode: str,
        settings_source: str,
        reference: object,
        reference_mode: str,
    ) -> None:
        if self._logger is not None:
            self._close_internal("aborted", None, "replaced by new session", emit_error=False)
        self._session_id = int(session_id)
        try:
            from app.storage.spectrogram_session_store import ContinuousSpectrogramLogger

            self._logger = ContinuousSpectrogramLogger(
                path,
                initial_snapshot=initial_snapshot,
                source_label=source_label,
                acquisition_mode=acquisition_mode,
                settings_source=settings_source,
                reference=reference,
                reference_mode=reference_mode,
            )
            self.opened.emit(self._session_id, path)
        except Exception as exc:  # noqa: BLE001 - report all storage errors cleanly
            self._logger = None
            self.failed.emit(self._session_id, "open", str(exc))

    @Slot(int, object, float, object)
    def append_frame(
        self, session_id: int, trace: object, elapsed_s: float, station_snapshot: object
    ) -> None:
        if self._logger is None or int(session_id) != self._session_id:
            return
        try:
            frame_index = self._logger.append_frame(
                trace,
                elapsed_s=float(elapsed_s),
                station_snapshot=station_snapshot,
            )
            committed = int(getattr(self._logger, "committed_frame_count", int(frame_index) + 1))
            self.frame_committed.emit(self._session_id, committed)
        except Exception as exc:  # noqa: BLE001 - report frame persistence errors
            self.failed.emit(self._session_id, "append", str(exc))

    @Slot(int, str, object, str)
    def close_session(
        self, session_id: int, status: str, final_snapshot: object, reason: str
    ) -> None:
        if int(session_id) != self._session_id:
            return
        result = self._close_internal(status, final_snapshot, reason, emit_error=True)
        self.closed.emit(self._session_id, result)

    @Slot(str)
    def shutdown_worker(self, reason: str) -> None:
        if self._logger is not None:
            self._close_internal("aborted", None, reason, emit_error=False)
        thread = QThread.currentThread()
        if thread is not None:
            thread.quit()

    def _close_internal(
        self,
        status: str,
        final_snapshot: object,
        reason: str,
        *,
        emit_error: bool,
    ) -> object | None:
        logger = self._logger
        if logger is None:
            return None
        self._logger = None
        try:
            return logger.close(
                status=status,
                final_snapshot=final_snapshot,
                reason=reason,
            )
        except Exception as exc:  # noqa: BLE001 - never leave close errors silent
            if emit_error:
                self.failed.emit(self._session_id, "close", str(exc))
            return None


class _ContinuousLogController(QObject):
    """FIFO queued background controller for durable continuous spectrogram + device logging."""

    _open_request = Signal(int, object, object, str, str, str, object, str)
    _append_request = Signal(int, object, float, object)
    _close_request = Signal(int, str, object, str)
    _shutdown_request = Signal(str)

    opened = Signal(object)
    frame_committed = Signal(int)
    closed = Signal(object)
    failed = Signal(str, str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._thread: QThread | None = None
        self._worker: _ContinuousLogWorker | None = None
        self._session_id = 0
        self._active = False
        self._closing = False

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def is_busy(self) -> bool:
        return self._active or self._closing

    def _ensure_thread(self) -> None:
        if self._thread is not None and self._thread.isRunning():
            return
        thread = QThread(self)
        thread.setObjectName("anritsu-continuous-spectrogram-log")
        worker = _ContinuousLogWorker()
        worker.moveToThread(thread)
        thread.finished.connect(worker.deleteLater)
        self._open_request.connect(worker.open_session, Qt.ConnectionType.QueuedConnection)
        self._append_request.connect(worker.append_frame, Qt.ConnectionType.QueuedConnection)
        self._close_request.connect(worker.close_session, Qt.ConnectionType.QueuedConnection)
        self._shutdown_request.connect(worker.shutdown_worker, Qt.ConnectionType.QueuedConnection)
        worker.opened.connect(self._on_opened)
        worker.frame_committed.connect(self._on_frame_committed)
        worker.closed.connect(self._on_closed)
        worker.failed.connect(self._on_failed)
        self._thread = thread
        self._worker = worker
        thread.start()

    def open_session(
        self,
        path: Path,
        initial_snapshot: StationParameterSnapshot,
        *,
        source_label: str = "TRAC1_CONT",
        acquisition_mode: str = "continuous",
        settings_source: str = "",
        reference: ReferenceSpectrum | TransientReferenceSpectrum | None = None,
        reference_mode: str = "none",
    ) -> None:
        self._ensure_thread()
        self._session_id += 1
        self._active = True
        self._closing = False
        self._open_request.emit(
            self._session_id,
            path,
            initial_snapshot,
            source_label,
            acquisition_mode,
            settings_source,
            reference,
            reference_mode,
        )

    def append_frame(
        self,
        trace: SpectrumTrace,
        elapsed_s: float,
        station_snapshot: StationParameterSnapshot,
    ) -> None:
        if not self._active:
            return
        self._append_request.emit(self._session_id, trace, float(elapsed_s), station_snapshot)

    def close_session(
        self,
        status: Literal["completed", "aborted", "faulted"] = "completed",
        *,
        final_snapshot: StationParameterSnapshot | None = None,
        reason: str = "",
    ) -> None:
        if not self._active:
            return
        self._active = False
        self._closing = True
        self._close_request.emit(self._session_id, status, final_snapshot, reason)

    @Slot(int, object)
    def _on_opened(self, session_id: int, path: object) -> None:
        if int(session_id) != self._session_id:
            return
        self.opened.emit(path)

    @Slot(int, int)
    def _on_frame_committed(self, session_id: int, committed: int) -> None:
        if int(session_id) != self._session_id:
            return
        self.frame_committed.emit(int(committed))

    @Slot(int, object)
    def _on_closed(self, session_id: int, result: object) -> None:
        if int(session_id) != self._session_id:
            return
        self._active = False
        self._closing = False
        self.closed.emit(result)

    @Slot(int, str, str)
    def _on_failed(self, session_id: int, operation: str, message: str) -> None:
        if int(session_id) != self._session_id:
            return
        if operation == "open":
            self._active = False
            self._closing = False
        elif operation == "close":
            self._closing = False
        self.failed.emit(operation, message)

    def shutdown(self, *, timeout_ms: int = 4000) -> bool:
        if self._thread is None:
            return True
        if not self._thread.isRunning():
            self._thread = None
            self._worker = None
            self._active = False
            self._closing = False
            return True
        self._active = False
        self._closing = False
        self._shutdown_request.emit("window closed")
        stopped = self._thread.wait(timeout_ms)
        if stopped:
            self._thread = None
            self._worker = None
        return stopped


def _finish_spectrum_form(form: QFormLayout) -> None:
    """Keep Fluent editors at their natural height, including in scroll hosts."""
    form.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
    form.setVerticalSpacing(6)
    form.setHorizontalSpacing(8)
    form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
    for row in range(form.rowCount()):
        item = form.itemAt(row, QFormLayout.ItemRole.LabelRole)
        label = item.widget() if item else None
        if isinstance(label, QLabel) and not isinstance(label, BodyLabel):
            fluent_label = BodyLabel(label.text(), form.parentWidget())
            fluent_label.setMinimumWidth(fluent_label.sizeHint().width())
            form.replaceWidget(label, fluent_label)
            label.hide()
            label.deleteLater()
        field = form.itemAt(row, QFormLayout.ItemRole.FieldRole)
        if field and field.widget():
            widget = field.widget()
            widget.setMinimumHeight(widget.sizeHint().height())


class AnritsuSpectrumConfigurationPanel(QWidget):
    """Shared, hardware-neutral spectrum setup for manual and plan hosts."""

    frequency_edit_rejected = Signal(str)

    def __init__(
        self,
        settings: StationSettings,
        parent: QWidget | None = None,
        *,
        plan_mode: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("anritsuSpectrumConfigurationPanel")
        self._settings = settings
        self.plan_mode = plan_mode
        self.limit_fields: dict[str, LimitField] = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.frequency_representation = ComboBox(self)
        self.frequency_representation.setAccessibleName("Frequency view")
        self.frequency_representation.addItem("Start / Stop", userData="start_stop")
        self.frequency_representation.addItem("Center / Span", userData="center_span")
        self.start = _line("1 MHz")
        self.stop = _line("10 MHz")
        self.reference = _line("0 dBm")
        self.points = ComboBox(self)
        self.frequency_label_a = BodyLabel("Start")
        self.frequency_label_b = BodyLabel("Stop")
        self.frequency_label_a.setBuddy(self.start)
        self.frequency_label_b.setBuddy(self.stop)
        form.addRow("Frequency view", self.frequency_representation)
        form.addRow(
            self.frequency_label_a, self._bounded("frequency", self.start)
        )
        form.addRow(
            self.frequency_label_b, self._bounded("frequency", self.stop)
        )
        form.addRow(
            "Reference level", self._bounded("reference_level", self.reference)
        )
        form.addRow("Points", self.points)

        self.rbw_mode = ComboBox(self)
        self.rbw_mode.addItem("Auto", userData="auto")
        self.rbw_mode.addItem("Manual", userData="manual")
        self.rbw = _line("3 MHz")
        self.rbw.setEnabled(False)
        self.rbw_mode.currentIndexChanged.connect(
            lambda: self.rbw.setEnabled(self.rbw_mode.currentData() == "manual")
        )
        rbw_layout = QHBoxLayout()
        rbw_layout.setSpacing(6)
        rbw_layout.addWidget(self.rbw_mode)
        rbw_layout.addWidget(self.rbw, 1)
        form.addRow("RBW", rbw_layout)

        self.vbw_auto = ComboBox(self)
        self.vbw_auto.addItem("Auto", userData="auto")
        self.vbw_auto.addItem("Manual", userData="manual")
        self.vbw_mode = ComboBox(self)
        self.vbw_mode.addItem("Video", userData="VID")
        self.vbw_mode.addItem("Power", userData="POW")
        self.vbw = _line("300 kHz")
        self.vbw.setEnabled(False)
        self.vbw_auto.currentIndexChanged.connect(
            lambda: self.vbw.setEnabled(self.vbw_auto.currentData() == "manual")
        )
        vbw_layout = QGridLayout()
        vbw_layout.setSpacing(6)
        vbw_layout.addWidget(self.vbw_auto, 0, 0)
        vbw_layout.addWidget(self.vbw_mode, 0, 1)
        vbw_layout.addWidget(self.vbw, 1, 0, 1, 2)
        form.addRow("VBW", vbw_layout)

        for editor, label in (
            (self.start, "Start frequency"), (self.stop, "Stop frequency"),
            (self.reference, "Reference level"), (self.rbw, "Resolution bandwidth"),
            (self.vbw, "Video bandwidth"),
        ):
            editor.setAccessibleName(label)
            editor.setMinimumWidth(128)
            editor.setFixedHeight(32)
        self.points.setAccessibleName("Sweep points")
        self.rbw_mode.setAccessibleName("RBW mode")
        self.vbw_auto.setAccessibleName("VBW mode")
        self.vbw_mode.setAccessibleName("VBW filter type")
        _finish_spectrum_form(form)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        for row in range(form.rowCount()):
            form.itemAt(row, QFormLayout.ItemRole.LabelRole).widget().setContentsMargins(0, 6, 0, 0)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        layout.addLayout(form)
        if plan_mode:
            note = BodyLabel(
                "Plan editing is offline. The visible core spectrum snapshot is stored; "
                "no VISA command is sent to Anritsu from this window."
            )
            note.setObjectName("recipeHint")
            note.setWordWrap(True)
            layout.addWidget(note)
        self.frequency_representation.currentIndexChanged.connect(
            self._change_frequency_representation
        )
        self.set_settings(settings)
        self.load_settings_defaults()

    def _limit_values(self, key: str) -> tuple[object, object]:
        if key == "reference_level":
            return (
                f"{ANRITSU_REFERENCE_LEVEL_MIN_DBM:g} dBm",
                f"{ANRITSU_REFERENCE_LEVEL_MAX_DBM:g} dBm",
            )
        value = getattr(self._settings.anritsu.safety, key)
        return value.min, value.max

    def _bounded(self, key: str, editor: QWidget) -> LimitField:
        field = LimitField(
            editor, *self._limit_values(key), stack_range=True, clamp_on_editing_finished=False,
        )
        field.setProperty("limitKey", key)
        if self.plan_mode:
            field.edit_button.setVisible(False)
        self.limit_fields[key + str(len(self.limit_fields))] = field
        return field

    def set_settings(self, settings: StationSettings) -> None:
        self._settings = settings
        minimum, maximum = self._limit_values("sweep_points")
        current = self.points.currentData()
        self.points.clear()
        for value in ANRITSU_SWEEP_POINT_COUNTS:
            if int(minimum) <= value <= int(maximum):
                self.points.addItem(str(value), userData=value)
        index = self.points.findData(current if current is not None else 1001)
        self.points.setCurrentIndex(max(index, 0))
        for field in self.limit_fields.values():
            key = str(field.property("limitKey"))
            field.set_limits(*self._limit_values(key))

    def load_settings_defaults(self) -> None:
        """Restore the persisted acquisition snapshot into the visible form."""

        defaults = self._settings.anritsu.safety.defaults
        self._set_frequency_view("start_stop")
        self.start.setText(str(defaults["start_frequency"]))
        self.stop.setText(str(defaults["stop_frequency"]))
        self.reference.setText(str(defaults["reference_level"]))
        point_index = self.points.findData(int(defaults["sweep_points"]))
        if point_index >= 0:
            self.points.setCurrentIndex(point_index)
        if "rbw" in defaults:
            self.rbw.setText(str(defaults["rbw"]))
        if "rbw_auto" in defaults:
            idx = self.rbw_mode.findData("auto" if defaults["rbw_auto"] else "manual")
            if idx >= 0:
                self.rbw_mode.setCurrentIndex(idx)
        if defaults.get("vbw") is not None:
            self.vbw.setText(str(defaults["vbw"]))
        if "vbw_mode" in defaults:
            mode_val = str(defaults["vbw_mode"]).upper()
            if mode_val in {"AUTO", "MANUAL", "OFF"}:
                if mode_val == "OFF" and self.vbw_auto.findData("off") < 0:
                    self.vbw_auto.addItem("Off", userData="off")
                idx = self.vbw_auto.findData(mode_val.lower())
                if idx >= 0:
                    self.vbw_auto.setCurrentIndex(idx)
            else:
                idx = self.vbw_mode.findData(mode_val)
                if idx >= 0:
                    self.vbw_mode.setCurrentIndex(idx)

        if defaults.get("vbw_filter_mode") in {"VID", "POW"}:
            self.vbw_mode.setCurrentIndex(self.vbw_mode.findData(defaults["vbw_filter_mode"]))

    def frequency_bounds(self) -> tuple[float, float]:
        first = parse_quantity(self.start.text(), DIMENSION_FREQUENCY).si_value
        second = parse_quantity(self.stop.text(), DIMENSION_FREQUENCY).si_value
        if self.frequency_representation.currentData() == "center_span":
            if second <= 0:
                raise ConfigurationError("Frequency span must be positive.")
            return first - second / 2, first + second / 2
        return first, second

    def configuration_snapshot(self) -> AnritsuConfigurationSnapshot:
        start_hz, stop_hz = self.frequency_bounds()
        return AnritsuConfigurationSnapshot(
            start_hz=start_hz,
            stop_hz=stop_hz,
            reference_level_dbm=parse_quantity(
                self.reference.text(), DIMENSION_DBM
            ).si_value,
            points=int(self.points.currentData()),
            instrument_mode="PLAN_EDIT" if self.plan_mode else "MANUAL",
        )

    def load_snapshot(
        self,
        snapshot: AnritsuConfigurationSnapshot | AnritsuFullConfigurationReadback,
    ) -> None:
        self._set_frequency_view("start_stop")
        self.start.setText(
            format_quantity_auto(snapshot.start_hz, DIMENSION_FREQUENCY, precision=12)
        )
        self.stop.setText(
            format_quantity_auto(snapshot.stop_hz, DIMENSION_FREQUENCY, precision=12)
        )
        self.reference.setText(f"{snapshot.reference_level_dbm:.9g} dBm")
        index = self.points.findData(snapshot.points)
        if index >= 0:
            self.points.setCurrentIndex(index)
        if hasattr(snapshot, "rbw_auto"):
            rbw_idx = self.rbw_mode.findData("auto" if snapshot.rbw_auto else "manual")
            if rbw_idx >= 0:
                self.rbw_mode.setCurrentIndex(rbw_idx)
        if hasattr(snapshot, "rbw_hz") and snapshot.rbw_hz is not None:
            self.rbw.setText(format_quantity_auto(snapshot.rbw_hz, DIMENSION_FREQUENCY))
        if hasattr(snapshot, "vbw_auto"):
            vbw_state = "auto" if snapshot.vbw_auto else "off" if snapshot.vbw_hz is None else "manual"
            if vbw_state == "off" and self.vbw_auto.findData("off") < 0:
                self.vbw_auto.addItem("Off", userData="off")
            vbw_auto_idx = self.vbw_auto.findData(vbw_state)
            if vbw_auto_idx >= 0:
                self.vbw_auto.setCurrentIndex(vbw_auto_idx)
        if hasattr(snapshot, "vbw_mode") and snapshot.vbw_mode:
            vbw_mode_idx = self.vbw_mode.findData(snapshot.vbw_mode)
            if vbw_mode_idx >= 0:
                self.vbw_mode.setCurrentIndex(vbw_mode_idx)
        if hasattr(snapshot, "vbw_hz") and snapshot.vbw_hz is not None:
            self.vbw.setText(format_quantity_auto(snapshot.vbw_hz, DIMENSION_FREQUENCY))

    def spectrum_config(self, trace: str = "TRAC1") -> SpectrumConfig:
        start_hz, stop_hz = self.frequency_bounds()
        rbw_auto = self.rbw_mode.currentData() == "auto"
        rbw_hz = (
            parse_quantity(self.rbw.text(), DIMENSION_FREQUENCY).si_value
            if not rbw_auto
            else None
        )
        vbw_auto = self.vbw_auto.currentData() == "auto"
        vbw_mode = str(self.vbw_mode.currentData() or "VID")
        vbw_hz = (
            parse_quantity(self.vbw.text(), DIMENSION_FREQUENCY).si_value
            if self.vbw_auto.currentData() == "manual"
            else None
        )
        return SpectrumConfig(
            start_hz=start_hz,
            stop_hz=stop_hz,
            reference_level_dbm=parse_quantity(
                self.reference.text(), DIMENSION_DBM
            ).si_value,
            points=int(self.points.currentData()),
            trace=trace,
            rbw_auto=rbw_auto,
            rbw_hz=rbw_hz,
            vbw_auto=vbw_auto,
            vbw_mode=vbw_mode,
            vbw_hz=vbw_hz,
        )

    def _set_frequency_view(self, mode: str) -> None:
        with QSignalBlocker(self.frequency_representation):
            self.frequency_representation.setCurrentIndex(self.frequency_representation.findData(mode))
        center_span = mode == "center_span"
        self.frequency_label_a.setText("Center" if center_span else "Start")
        self.frequency_label_b.setText("Span" if center_span else "Stop")
        self.start.setAccessibleName("Center frequency" if center_span else "Start frequency")
        self.stop.setAccessibleName("Frequency span" if center_span else "Stop frequency")

    def _change_frequency_representation(self) -> None:
        mode = self.frequency_representation.currentData()
        center_span = mode == "center_span"
        try:
            first = parse_quantity(self.start.text(), DIMENSION_FREQUENCY).si_value
            second = parse_quantity(self.stop.text(), DIMENSION_FREQUENCY).si_value
            start_hz, stop_hz = (first, second) if center_span else (first - second / 2, first + second / 2)
            if not 0 < start_hz < stop_hz:
                raise ConfigurationError("Enter a positive range with start below stop.")
            if center_span:
                first, second = first + (second - first) / 2, second - first
            else:
                first, second = start_hz, stop_hz
            first_text = format_quantity_auto(first, DIMENSION_FREQUENCY, precision=12)
            second_text = format_quantity_auto(second, DIMENSION_FREQUENCY, precision=12)
        except (ConfigurationError, QuantityError) as exc:
            self._set_frequency_view("start_stop" if center_span else "center_span")
            self.frequency_edit_rejected.emit(f"Cannot change frequency view. {exc}")
            return
        self._set_frequency_view(mode)
        self.start.setText(first_text)
        self.stop.setText(second_text)


class AnritsuAdvancedSpectrumPanel(CardWidget):
    """Shared hardware-neutral RBW/VBW/input-path configuration panel."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        hardware_options: tuple[str, ...] = (),
    ) -> None:
        super().__init__(parent)
        self.setObjectName("anritsuAdvancedSpectrumPanel")
        form = QFormLayout(self)
        form.setContentsMargins(16, 14, 16, 14)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)

        self.rbw_mode = ComboBox(self)
        self.rbw_mode.addItem("Automatic", userData="auto")
        self.rbw_mode.addItem("Manual", userData="manual")
        self.rbw = _line("1 kHz")
        form.addRow("RBW mode", self.rbw_mode)
        form.addRow("Resolution bandwidth", self.rbw)

        self.vbw_mode = ComboBox(self)
        self.vbw_mode.addItem("Automatic", userData="auto")
        self.vbw_mode.addItem("Manual", userData="manual")
        self.vbw_mode.addItem("Off", userData="off")
        self.vbw = _line("1 kHz")
        form.addRow("VBW mode", self.vbw_mode)
        form.addRow("Video bandwidth", self.vbw)

        self.detector = ComboBox(self)
        form.addRow("Detector", self.detector)
        self.attenuation_mode = ComboBox(self)
        self.attenuation_mode.addItem("Automatic", userData="auto")
        self.attenuation_mode.addItem("Manual", userData="manual")
        self.attenuation = SpinBox(self)
        self.attenuation.setRange(0, 60)
        self.attenuation.setSingleStep(2)
        self.attenuation.setSuffix(" dB")
        form.addRow("RF attenuation mode", self.attenuation_mode)
        form.addRow("RF attenuation", self.attenuation)
        self.preamplifier = CheckBox("Enable preamplifier")
        form.addRow("Input gain", self.preamplifier)

        self.sweep_time_mode = ComboBox(self)
        self.sweep_time_mode.addItem("Automatic", userData="auto")
        self.sweep_time_mode.addItem("Manual", userData="manual")
        self.sweep_time = _line("100 ms")
        form.addRow("Sweep-time mode", self.sweep_time_mode)
        form.addRow("Sweep time", self.sweep_time)

        _finish_spectrum_form(form)

        self.refresh_detector_choices(hardware_options)
        self.set_hardware_options(hardware_options)
        for control in (
            self.rbw_mode,
            self.vbw_mode,
            self.attenuation_mode,
            self.sweep_time_mode,
        ):
            control.currentIndexChanged.connect(self.sync_editors)
        self.sync_editors()

    def refresh_detector_choices(self, options: tuple[str, ...]) -> None:
        current = self.detector.currentData()
        detectors = [
            ("Normal peak", "NORM"),
            ("Positive peak", "POS"),
            ("Sample", "SAMP"),
            ("Negative peak", "NEG"),
            ("RMS", "RMS"),
        ]
        if {"016", "116"}.intersection(options):
            detectors.extend(
                [
                    ("Quasi-peak", "QPE"),
                    ("CISPR average", "CAV"),
                    ("CISPR RMS", "CRMS"),
                ]
            )
        self.detector.clear()
        for label, value in detectors:
            self.detector.addItem(label, userData=value)
        index = self.detector.findData(current or "NORM")
        self.detector.setCurrentIndex(max(index, 0))

    def set_hardware_options(self, options: tuple[str, ...]) -> None:
        self.refresh_detector_choices(options)
        has_preamp = bool(ANRITSU_PREAMPLIFIER_OPTIONS.intersection(options))
        self.preamplifier.setEnabled(has_preamp)
        self.preamplifier.setToolTip(
            "Available because a supported preamplifier option was detected."
            if has_preamp
            else "No supported preamplifier option is currently detected."
        )

    def sync_editors(self, *_args: object) -> None:
        self.rbw.setEnabled(self.rbw_mode.currentData() == "manual")
        self.vbw.setEnabled(self.vbw_mode.currentData() == "manual")
        self.attenuation.setEnabled(
            self.attenuation_mode.currentData() == "manual"
        )
        self.sweep_time.setEnabled(
            self.sweep_time_mode.currentData() == "manual"
        )

    def configuration(self) -> AdvancedSpectrumConfig:
        return AdvancedSpectrumConfig(
            rbw_auto=self.rbw_mode.currentData() == "auto",
            rbw_hz=(
                parse_quantity(self.rbw.text(), DIMENSION_FREQUENCY).si_value
                if self.rbw_mode.currentData() == "manual"
                else None
            ),
            vbw_mode=str(self.vbw_mode.currentData()),
            vbw_hz=(
                parse_quantity(self.vbw.text(), DIMENSION_FREQUENCY).si_value
                if self.vbw_mode.currentData() == "manual"
                else None
            ),
            detector=str(self.detector.currentData()),
            attenuation_auto=self.attenuation_mode.currentData() == "auto",
            attenuation_db=(
                float(self.attenuation.value())
                if self.attenuation_mode.currentData() == "manual"
                else None
            ),
            preamplifier_enabled=self.preamplifier.isChecked(),
            sweep_time_auto=self.sweep_time_mode.currentData() == "auto",
            sweep_time_s=(
                parse_quantity(self.sweep_time.text(), DIMENSION_TIME).si_value
                if self.sweep_time_mode.currentData() == "manual"
                else None
            ),
        )

    def load_snapshot(self, snapshot: AdvancedSpectrumSnapshot) -> None:
        for combo, value in (
            (self.rbw_mode, "auto" if snapshot.rbw_auto else "manual"),
            (self.vbw_mode, snapshot.vbw_mode),
            (
                self.attenuation_mode,
                "auto" if snapshot.attenuation_auto else "manual",
            ),
            (
                self.sweep_time_mode,
                "auto" if snapshot.sweep_time_auto else "manual",
            ),
        ):
            index = combo.findData(value)
            if index >= 0:
                combo.setCurrentIndex(index)
        self.rbw.setText(format_quantity_auto(snapshot.rbw_hz, DIMENSION_FREQUENCY))
        if snapshot.vbw_hz is not None:
            self.vbw.setText(
                format_quantity_auto(snapshot.vbw_hz, DIMENSION_FREQUENCY)
            )
        detector_index = self.detector.findData(
            normalize_anritsu_detector(snapshot.detector)
        )
        if detector_index >= 0:
            self.detector.setCurrentIndex(detector_index)
        self.attenuation.setValue(round(snapshot.attenuation_db))
        self.preamplifier.setChecked(snapshot.preamplifier_enabled)
        self.sweep_time.setText(
            format_quantity_auto(snapshot.sweep_time_s, DIMENSION_TIME)
        )
        self.sync_editors()

    def settings_snapshot(self) -> AdvancedSpectrumSnapshot:
        """Capture all visible defaults, including values behind AUTO modes."""

        return AdvancedSpectrumSnapshot(
            rbw_auto=self.rbw_mode.currentData() == "auto",
            rbw_hz=parse_quantity(self.rbw.text(), DIMENSION_FREQUENCY).si_value,
            vbw_mode=str(self.vbw_mode.currentData()),
            vbw_hz=parse_quantity(self.vbw.text(), DIMENSION_FREQUENCY).si_value,
            detector=str(self.detector.currentData()),
            attenuation_auto=self.attenuation_mode.currentData() == "auto",
            attenuation_db=float(self.attenuation.value()),
            preamplifier_enabled=self.preamplifier.isChecked(),
            sweep_time_auto=self.sweep_time_mode.currentData() == "auto",
            sweep_time_s=parse_quantity(
                self.sweep_time.text(), DIMENSION_TIME
            ).si_value,
            instrument_mode="PLAN_EDIT",
        )

    def load_settings_defaults(self, settings: StationSettings) -> None:
        defaults = settings.anritsu.safety.defaults
        rbw_value = defaults.get("rbw", "1 kHz")
        rbw_hz = parse_quantity(rbw_value, DIMENSION_FREQUENCY).si_value
        vbw_value = defaults.get("vbw") or rbw_value
        vbw_hz = parse_quantity(vbw_value, DIMENSION_FREQUENCY).si_value
        sweep_time_s = parse_quantity(
            defaults.get("sweep_time", "100 ms"), DIMENSION_TIME
        ).si_value
        self.load_snapshot(
            AdvancedSpectrumSnapshot(
                rbw_auto=bool(defaults.get("rbw_auto", True)),
                rbw_hz=rbw_hz,
                vbw_mode=str(defaults.get("vbw_mode", "auto")),
                vbw_hz=vbw_hz,
                detector=str(defaults.get("detector", "NORM")),
                attenuation_auto=bool(defaults.get("attenuation_auto", True)),
                attenuation_db=parse_quantity(
                    defaults.get("attenuation", "0 dB"), DIMENSION_DB
                ).si_value,
                preamplifier_enabled=bool(
                    defaults.get("preamplifier_enabled", False)
                ),
                sweep_time_auto=bool(defaults.get("sweep_time_auto", True)),
                sweep_time_s=sweep_time_s,
                instrument_mode="PLAN_EDIT",
            )
        )


class _SpectrogramBuffer:
    """Memory-bounded rolling store for already completed passive trace frames."""

    MAX_WINDOW_S = 120.0
    MAX_CUSTOM_WINDOW_S = 86_400.0
    MIN_ROW_INTERVAL_S = 0.1
    MAX_ROWS = int(MAX_WINDOW_S / MIN_ROW_INTERVAL_S) + 2
    MEMORY_LIMIT_BYTES = 256 * 1024 * 1024

    def __init__(self) -> None:
        self._frequencies_hz: np.ndarray | None = None
        self._grid_id = 0
        self._max_window_s: float = self.MAX_WINDOW_S
        self._rows: deque[tuple[float, np.ndarray]] = deque()
        self._rows_utc: deque[datetime] = deque()
        self._processing_rows: deque[tuple[float, np.ndarray]] = deque()
        self._processing_rows_utc: deque[datetime] = deque()
        self._last_input = None
        self.configuration_generation = None

    @property
    def max_window_s(self) -> float:
        return self._max_window_s

    def set_max_window_s(self, seconds: float) -> float:
        value = float(seconds)
        if not math.isfinite(value) or not 1.0 <= value <= self.MAX_CUSTOM_WINDOW_S:
            raise ValueError(
                f"Spectrogram accumulation window must be between 1 s and {int(self.MAX_CUSTOM_WINDOW_S)} s."
            )
        self._max_window_s = max(self.MAX_WINDOW_S, value)
        return self._max_window_s

    @property
    def grid_id(self) -> int:
        return self._grid_id

    @property
    def row_count(self) -> int:
        return len(self._rows)

    def window_stats(self, window_s: float) -> tuple[int, float]:
        """Return (frame_count, buffered_span_s) available for QuickSave within ``window_s``."""
        if self._frequencies_hz is None or self._frequencies_hz.size < 2:
            return (0, 0.0)
        rows = self._processing_rows if self._processing_rows else self._rows
        if not rows:
            return (0, 0.0)
        latest = rows[-1][0]
        cutoff = latest - float(window_s)
        first_stamp: float | None = None
        count = 0
        for stamp, _row in rows:
            if stamp >= cutoff:
                if first_stamp is None:
                    first_stamp = stamp
                count += 1
        if count == 0 or first_stamp is None:
            return (0, 0.0)
        return (count, max(0.0, float(latest - first_stamp)))

    def clear(self) -> None:
        self._frequencies_hz = None
        self._grid_id += 1
        self._rows.clear()
        self._rows_utc.clear()
        self._processing_rows.clear()
        self._processing_rows_utc.clear()
        self._last_input = None
        self.configuration_generation = None

    def append(self, trace: SpectrumTrace, *, now: float | None = None) -> None:
        if trace is self._last_input:
            return
        timestamp = time.monotonic() if now is None else float(now)
        acquired_utc = trace.acquired_at_utc
        if acquired_utc.tzinfo is None or acquired_utc.utcoffset() is None:
            acquired_utc = acquired_utc.replace(tzinfo=UTC)
        else:
            acquired_utc = acquired_utc.astimezone(UTC)
        frequencies = np.asarray(trace.frequencies_hz, dtype=np.float64)
        powers = np.asarray(trace.powers_dbm, dtype=np.float64)
        if (
            frequencies.ndim != 1
            or powers.ndim != 1
            or frequencies.size == 0
            or frequencies.size != powers.size
        ):
            return
        if (
            self._frequencies_hz is None
            or self.configuration_generation != trace.configuration_generation
            or self._frequencies_hz.shape != frequencies.shape
            or not np.array_equal(self._frequencies_hz, frequencies)
        ):
            self.clear()
            immutable_freq = frequencies.copy()
            immutable_freq.setflags(write=False)
            self._frequencies_hz = immutable_freq
            self.configuration_generation = trace.configuration_generation
        powers = np.frombuffer(powers.tobytes(), dtype=np.float64)
        # Keep every received frame for temporal processing, independently of
        # heatmap display decimation. Immutable doubles preserve subtraction.
        exact = powers
        self._processing_rows.append((timestamp, exact))
        self._processing_rows_utc.append(acquired_utc)
        self._last_input = trace
        row_cap_for_window = max(self.MAX_ROWS, int(self._max_window_s / self.MIN_ROW_INTERVAL_S) + 2)
        memory_cap = max(1, self.MEMORY_LIMIT_BYTES // max(1, exact.nbytes))
        limit = max(1, min(row_cap_for_window, memory_cap))
        while len(self._processing_rows) > limit:
            self._processing_rows.popleft()
            if self._processing_rows_utc:
                self._processing_rows_utc.popleft()
        effective_interval = max(
            self.MIN_ROW_INTERVAL_S,
            self._max_window_s / max(1, memory_cap),
        )
        if self._rows and timestamp - self._rows[-1][0] < effective_interval:
            self._rows[-1] = (timestamp, powers)
            if self._rows_utc:
                self._rows_utc[-1] = acquired_utc
        else:
            self._rows.append((timestamp, powers))
            self._rows_utc.append(acquired_utc)
        cutoff = timestamp - self._max_window_s
        while self._rows and self._rows[0][0] < cutoff:
            self._rows.popleft()
            if self._rows_utc:
                self._rows_utc.popleft()
        while len(self._rows) > limit:
            self._rows.popleft()
            if self._rows_utc:
                self._rows_utc.popleft()
        while len(self._processing_rows) > 64 and self._processing_rows[0][0] < cutoff:
            self._processing_rows.popleft()
            if self._processing_rows_utc:
                self._processing_rows_utc.popleft()

    def reset_processing(self):
        self._processing_rows.clear()
        self._processing_rows_utc.clear()
        self._last_input = None

    def capture_snapshot(
        self,
        window_s: float | None = None,
        *,
        processing: bool = True,
        source_label: str = "LIVE_BUFFER",
        metadata: Mapping[str, str] | None = None,
    ) -> SpectrogramCapture | None:
        """Build an immutable SpectrogramCapture covering up to ``window_s`` of buffered frames."""
        if self._frequencies_hz is None or self._frequencies_hz.size < 2:
            return None
        if processing and self._processing_rows:
            rows = tuple(self._processing_rows)
            utcs = tuple(self._processing_rows_utc)
        elif self._rows:
            rows = tuple(self._rows)
            utcs = tuple(self._rows_utc)
        else:
            return None
        if window_s is not None:
            cutoff = rows[-1][0] - float(window_s)
            indices = [idx for idx, (stamp, _row) in enumerate(rows) if stamp >= cutoff]
            if not indices:
                return None
            selected_rows = [rows[idx] for idx in indices]
            selected_utcs = (
                tuple(utcs[idx] for idx in indices)
                if len(utcs) == len(rows)
                else ()
            )
        else:
            selected_rows = list(rows)
            selected_utcs = utcs if len(utcs) == len(rows) else ()
        t0 = selected_rows[0][0]
        timestamps = np.asarray(
            [max(0.0, float(stamp - t0)) for stamp, _row in selected_rows],
            dtype=np.float64,
        )
        if timestamps.size > 1:
            timestamps = np.maximum.accumulate(timestamps)
        matrix = np.vstack([row for _stamp, row in selected_rows]).astype(np.float64, copy=False)
        return SpectrogramCapture(
            frequencies_hz=self._frequencies_hz,
            timestamps_s=timestamps,
            powers_dbm=matrix,
            acquired_at_utc=selected_utcs,
            source_label=source_label,
            metadata=dict(metadata or {}),
        )

    def processing_tail(self, count):
        selected = tuple(self._processing_rows)[-count:]
        return tuple(stamp for stamp, _ in selected), tuple(row for _, row in selected)

    def snapshot(
        self, window_s: float, *, now: float | None = None
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
        if self._frequencies_hz is None or not self._rows:
            return None
        timestamp = self._rows[-1][0] if now is None else float(now)
        cutoff = timestamp - float(window_s)
        selected = [(stamp, row) for stamp, row in self._rows if stamp >= cutoff]
        if not selected:
            return None
        elapsed = np.asarray([stamp - timestamp for stamp, _row in selected], dtype=float)
        matrix = np.stack([row for _stamp, row in selected])
        return self._frequencies_hz.copy(), elapsed, matrix

    def recent_power_rows(self, max_rows: int = 24) -> tuple[tuple[float, ...], ...]:
        """Return a bounded temporal sample for EMI classification."""

        count = max(0, int(max_rows))
        if count == 0:
            return ()
        return tuple(
            tuple(row.tolist())
            for _stamp, row in tuple(self._rows)[-count:]
        )

    def frame_snapshot(self, window_s: float, *, processing=False, warmup_frames=0):
        """Share immutable rows and read-only frequency grid without per-frame tuple copies."""
        if self._frequencies_hz is None or not self._rows:
            return None
        cutoff = self._rows[-1][0] - float(window_s)
        source = self._processing_rows if processing else self._rows
        source = tuple(source)
        first = next((i for i, (stamp, _row) in enumerate(source) if stamp >= cutoff), len(source))
        rows = source[max(0, first - warmup_frames):]
        if not rows:
            return None
        return self._frequencies_hz, tuple(stamp for stamp, _ in rows), tuple(row for _, row in rows)


class _AnritsuSpectrogramWidget(QWidget):
    """Theme-aware rolling frequency/time heatmap with on-demand axis swap."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._swap_axes = False
        self._last_render_args: tuple[np.ndarray, np.ndarray, np.ndarray, str, tuple[float, float] | None] | None = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self.plot = create_plot_widget(self)
        self.plot.setObjectName("anritsuSpectrogramPlot")
        self.plot.setMenuEnabled(True)
        self.plot.setMouseEnabled(x=True, y=True)
        self._update_axis_labels()
        self.image = pg.ImageItem(axisOrder="row-major")
        self.plot.addItem(self.image)
        self.colormap = pg.colormap.get("viridis")
        self._amplitude_unit = None
        self.color_bar = pg.ColorBarItem(
            interactive=False,
            values=(-120.0, 0.0),
            colorMap=self.colormap,
            label=None,
        )
        self.color_bar.setImageItem(self.image, insert_in=self.plot.getPlotItem())
        self.color_bar.axis.setLabel("Amplitude", units="dBm")
        own_plot_item_menus(self.color_bar, self.plot)
        self.plot.viewport().installEventFilter(self)
        layout.addWidget(self.plot, 1)
        self._apply_theme()

    @property
    def swap_axes(self) -> bool:
        return self._swap_axes

    def _update_axis_labels(self) -> None:
        if self._swap_axes:
            self.plot.setLabel("bottom", "Relative time", units="s")
            self.plot.setLabel("left", "Frequency", units="Hz")
        else:
            self.plot.setLabel("bottom", "Frequency", units="Hz")
            self.plot.setLabel("left", "Relative time", units="s")

    def set_swap_axes(self, swapped: bool) -> None:
        target = bool(swapped)
        if target == self._swap_axes:
            return
        self._swap_axes = target
        self._update_axis_labels()
        if self._last_render_args is not None:
            freqs, elapsed, matrix, unit, levels = self._last_render_args
            self.set_data(freqs, elapsed, matrix, unit=unit, color_levels=levels)
        self.reset_view()

    def set_data(
        self,
        frequencies_hz: np.ndarray,
        elapsed_s: np.ndarray,
        matrix: np.ndarray,
        *,
        unit: str,
        color_levels: tuple[float, float] | None = None,
    ) -> None:
        levels = color_levels if color_levels is not None else spectrogram_color_levels(matrix, unit)
        if levels is None:
            self.clear()
            return
        self._last_render_args = (frequencies_hz, elapsed_s, matrix, unit, color_levels)
        low, high = levels
        if unit != self._amplitude_unit:
            self.colormap = pg.colormap.get("CET-D1" if unit == "W" else "viridis")
            self.color_bar.setColorMap(self.colormap)
            self._amplitude_unit = unit
        x_min = float(frequencies_hz[0])
        x_max = float(frequencies_hz[-1])
        x_width = max(abs(x_max - x_min), 1.0)
        y_min = float(elapsed_s[0]) if elapsed_s.size > 1 else -1.0
        y_max = max(float(elapsed_s[-1]), 0.0)
        y_height = max(y_max - y_min, 1.0)
        if self._swap_axes:
            self.image.setImage(matrix.T, autoLevels=False, levels=(float(low), float(high)))
            self.image.setRect(QRectF(y_min, min(x_min, x_max), y_height, x_width))
        else:
            self.image.setImage(matrix, autoLevels=False, levels=(float(low), float(high)))
            self.image.setRect(QRectF(min(x_min, x_max), y_min, x_width, y_height))
        self.color_bar.setLevels((float(low), float(high)))
        self.color_bar.axis.setLabel("Signed residual" if unit == "W" else "Amplitude", units=unit)

    def clear(self) -> None:
        self._last_render_args = None
        self.image.clear()

    def reset_view(self) -> None:
        view = self.plot.getViewBox()
        view.enableAutoRange(x=True, y=True)
        view.updateAutoRange()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self.plot.viewport() and event.type() == QEvent.Type.Wheel:
            modifiers = event.modifiers()
            if not (modifiers & Qt.KeyboardModifier.ControlModifier):
                delta_x = event.angleDelta().x()
                delta_y = event.angleDelta().y()
                horizontal_delta = 0
                if delta_x != 0 and abs(delta_x) >= abs(delta_y):
                    horizontal_delta = delta_x
                elif delta_y != 0 and bool(modifiers & Qt.KeyboardModifier.ShiftModifier):
                    horizontal_delta = delta_y
                if horizontal_delta != 0:
                    view = self.plot.getViewBox()
                    if view.state["mouseEnabled"][0]:
                        x_min, x_max = view.viewRange()[0]
                        span = float(x_max - x_min)
                        if math.isfinite(span) and span > 0.0:
                            view.translateBy(x=-(horizontal_delta / 120.0) * 0.12 * span, y=0.0)
                            event.accept()
                            return True
        return super().eventFilter(watched, event)

    def event(self, event: QEvent) -> bool:
        if event.type() in {
            QEvent.Type.PaletteChange,
            QEvent.Type.ApplicationPaletteChange,
            QEvent.Type.StyleChange,
        }:
            self._apply_theme()
        return super().event(event)

    def _apply_theme(self) -> None:
        palette = plot_theme(tokens_for("dark" if isDarkTheme() else "light"))
        self.plot.setBackground(palette.background)
        for name in ("left", "bottom"):
            axis = self.plot.getAxis(name)
            axis.setPen(pg.mkPen(palette.axes))
            axis.setTextPen(pg.mkPen(palette.axes))
        self.color_bar.axis.setPen(pg.mkPen(palette.axes))
        self.color_bar.axis.setTextPen(pg.mkPen(palette.axes))


class _AnritsuSpectrogramWindow(StationDialog):
    """Independent floating spectrogram window sharing the page's rolling buffer."""

    source_changed = Signal(str)
    window_changed = Signal(int)
    custom_window_requested = Signal(str)
    swap_axes_changed = Signal(bool)
    quicksave_requested = Signal()
    record_requested = Signal()
    closed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(None, resizable=True)
        _configure_floating_window(self, parent, stay_on_top=True)
        self.setWindowTitle("Anritsu MS2830A — Spectrogram")
        self.setObjectName("anritsuSpectrogramWindow")
        self.resize(840, 580)
        self.setMinimumSize(520, 380)
        self._quicksave_idle_label = "QuickSave (30 s)"
        self._quicksave_busy = False
        self._user_pinned_topmost = True
        surface = self.use_modal_shell_content().surface
        layout = self.modal_content_layout(spacing=6)
        self.banner = NotificationBanner(surface)
        layout.addWidget(self.banner)
        self.source = ComboBox(surface)
        self.source.addItem("Current correction and filters", userData="current")
        self.source.addItem("Raw input + filters", userData="raw")
        self.source.setToolTip(
            "Follow the main correction pipeline, or inspect the raw input through the selected filters."
        )
        self.window_span = ComboBox(surface)
        for seconds in (30, 60, 90, 120):
            self.window_span.addItem(f"{seconds} s", userData=seconds)
        self.window_span.setToolTip(
            "Rolling Live spectrogram buffer window captured by QuickSave (30 s – 120 s presets; "
            "use Custom below for any duration from 1 s up to 24 h)."
        )
        self.reset_view = PushButton("Reset view", surface)
        self.reset_view.setToolTip("Show the complete frequency and time range.")
        self.quicksave_button = PushButton(FluentIcon.SAVE, self._quicksave_idle_label, surface)
        self.quicksave_button.setToolTip(
            "Snapshots the last 30 s accumulated in the rolling Live spectrogram buffer "
            "(30 s / 60 s / 90 s / 120 s / Custom up to 24 h), or 1 trace if Live hasn't buffered frames yet, "
            "plus current trace, active reference, PNG preview, and all connected station device parameters."
        )
        self.custom_window = LineEdit(surface)
        self.custom_window.setPlaceholderText("Custom window, e.g. 600 s, 10 min, 1 h")
        self.custom_window.setAccessibleName("Custom spectrogram accumulation duration with unit")
        self.custom_window.setClearButtonEnabled(True)
        self.apply_custom_window = PushButton("Set", surface)
        self.apply_custom_window.setToolTip(
            "Apply a custom rolling Live buffer & QuickSave duration (1 s to 24 h)."
        )
        self.swap_axes = CheckBox("Swap axes (X ↔ Y)", surface)
        self.swap_axes.setToolTip("Swap frequency and time axes on demand.")
        self.record_spectrogram = PushButton("Record N frames && analyze…", surface)
        self.record_spectrogram.setToolTip(
            "Record N frames continuously, optionally stream synchronized all-device parameters, and analyze transient states."
        )

        header = QHBoxLayout()
        header.setSpacing(8)
        header.addWidget(StrongBodyLabel("Live spectrogram", surface))
        header.addStretch(1)
        header.addWidget(self.quicksave_button)
        header.addWidget(self.reset_view)
        layout.addLayout(header)

        controls = QGridLayout()
        controls.setHorizontalSpacing(8)
        controls.setVerticalSpacing(6)
        controls.addWidget(BodyLabel("Trace", surface), 0, 0)
        controls.addWidget(self.source, 0, 1)
        controls.addWidget(BodyLabel("Window", surface), 0, 2)
        controls.addWidget(self.window_span, 0, 3)
        controls.addWidget(BodyLabel("Custom", surface), 1, 0)
        controls.addWidget(self.custom_window, 1, 1, 1, 2)
        controls.addWidget(self.apply_custom_window, 1, 3)
        controls.setColumnStretch(1, 1)
        layout.addLayout(controls)

        action_row = QHBoxLayout()
        action_row.setSpacing(8)
        action_row.addWidget(self.swap_axes)
        action_row.addStretch(1)
        action_row.addWidget(self.record_spectrogram)
        layout.addLayout(action_row)

        self.spectrogram = _AnritsuSpectrogramWidget(surface)
        layout.addWidget(self.spectrogram, 1)

        footer = QHBoxLayout()
        footer.setSpacing(8)
        status_col = QVBoxLayout()
        status_col.setContentsMargins(0, 0, 0, 0)
        status_col.setSpacing(2)
        self.status = CaptionLabel(
            "Waiting for completed Live frames · QuickSave snapshots the active rolling window (or 1 trace).",
            surface,
        )
        self.status.setObjectName("muted")
        self.status.setWordWrap(True)
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        status_col.addWidget(self.status)
        self.quicksave_status = CaptionLabel("", surface)
        self.quicksave_status.setObjectName("muted")
        self.quicksave_status.setWordWrap(True)
        self.quicksave_status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.quicksave_status.hide()
        status_col.addWidget(self.quicksave_status)
        footer.addLayout(status_col, 1)
        self.pin_on_top = TransparentToggleToolButton(FluentIcon.PIN, surface)
        self.pin_on_top.setFixedSize(30, 30)
        self.pin_on_top.setChecked(True)
        self.pin_on_top.setAccessibleName("Keep spectrogram window always on top")
        self._sync_pin_button_tooltip()
        self.pin_on_top.toggled.connect(
            lambda checked: self.set_stay_on_top(checked, user_initiated=True)
        )
        footer.addWidget(self.pin_on_top, 0, Qt.AlignmentFlag.AlignBottom)
        self.close_button = PushButton("Close", surface)
        self.close_button.clicked.connect(self.close)
        footer.addWidget(self.close_button, 0, Qt.AlignmentFlag.AlignBottom)
        layout.addLayout(footer)
        self.source.currentIndexChanged.connect(
            lambda: self.source_changed.emit(str(self.source.currentData() or "raw"))
        )
        self.window_span.currentIndexChanged.connect(
            lambda: self.window_changed.emit(int(self.window_span.currentData() or 30))
        )
        self.apply_custom_window.clicked.connect(
            lambda: self.custom_window_requested.emit(self.custom_window.text())
        )
        self.custom_window.returnPressed.connect(
            lambda: self.custom_window_requested.emit(self.custom_window.text())
        )
        self.swap_axes.toggled.connect(self.swap_axes_changed.emit)
        self.quicksave_button.clicked.connect(self.quicksave_requested.emit)
        self.record_spectrogram.clicked.connect(self.record_requested.emit)
        self.reset_view.clicked.connect(self.spectrogram.reset_view)

    def _sync_pin_button_tooltip(self) -> None:
        self.pin_on_top.setToolTip(
            "Pinned always on top — click to unpin."
            if self.pin_on_top.isChecked()
            else "Not pinned — click to keep this window always on top."
        )

    def set_stay_on_top(self, stay_on_top: bool, *, user_initiated: bool = False) -> None:
        target = bool(stay_on_top)
        if user_initiated:
            self._user_pinned_topmost = target
        with QSignalBlocker(self.pin_on_top):
            self.pin_on_top.setChecked(target)
        self._sync_pin_button_tooltip()
        current = bool(self.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        if current != target:
            was_visible = self.isVisible()
            was_minimized = self.isMinimized()
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, target)
            if was_visible:
                if was_minimized:
                    self.showNormal()
                else:
                    self.show()
                _ensure_win32_taskbar_window(self)
                _apply_win32_topmost(self, topmost=target)
                self.raise_()
                self.activateWindow()

    def set_quicksave_summary(self, label: str, tooltip: str) -> None:
        self._quicksave_idle_label = label or "QuickSave"
        if not self._quicksave_busy and self.quicksave_button.text() != self._quicksave_idle_label:
            self.quicksave_button.setText(self._quicksave_idle_label)
        if self.quicksave_button.toolTip() != tooltip:
            self.quicksave_button.setToolTip(tooltip)

    def set_quicksave_busy(self, busy: bool) -> None:
        self._quicksave_busy = bool(busy)
        self.quicksave_button.setEnabled(not self._quicksave_busy)
        target = "QuickSaving…" if self._quicksave_busy else self._quicksave_idle_label
        if self.quicksave_button.text() != target:
            self.quicksave_button.setText(target)

    def _show_constrained_toast(self, message: str, *, severity: str) -> None:
        _show_floating_quicksave_toast(
            self,
            self.banner,
            message,
            severity=severity,
            bottom_clearance=108 if isinstance(self, _AnritsuSpectrumWindow) else 84,
        )

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        _position_floating_quicksave_toast(
            self,
            self.banner,
            bottom_clearance=108 if isinstance(self, _AnritsuSpectrumWindow) else 84,
        )

    def set_quicksave_status(
        self,
        message: str,
        *,
        error: bool = False,
        severity: str | None = None,
        tooltip: str = "",
        notify: bool = False,
    ) -> None:
        target_name = "errorText" if error else "muted"
        if self.quicksave_status.objectName() != target_name:
            self.quicksave_status.setObjectName(target_name)
            style = self.quicksave_status.style()
            if style is not None:
                style.unpolish(self.quicksave_status)
                style.polish(self.quicksave_status)
        self.quicksave_status.setText(message)
        self.quicksave_status.setToolTip(tooltip or message)
        self.quicksave_status.setVisible(bool(message))
        if notify and message:
            resolved = severity or ("error" if error else "success")
            self._show_constrained_toast(message, severity=resolved)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        _ensure_win32_taskbar_window(self)

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() in {
            QEvent.Type.ApplicationPaletteChange,
            QEvent.Type.PaletteChange,
            QEvent.Type.StyleChange,
        }:
            self.spectrogram._apply_theme()

    def closeEvent(self, event: QCloseEvent) -> None:
        self.banner.clear_message()
        super().closeEvent(event)
        self.closed.emit()


class _AnritsuSpectrumWindow(StationDialog):
    """Independent floating mirror of the current spectrum with shared Live & Spectrogram controls."""

    spectrogram_toggled = Signal(bool)
    spectrogram_source_changed = Signal(str)
    spectrogram_window_changed = Signal(int)
    spectrogram_custom_window_requested = Signal(str)
    spectrogram_swap_axes_changed = Signal(bool)
    quicksave_requested = Signal()
    record_spectrogram_requested = Signal()
    closed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(None, resizable=True)
        _configure_floating_window(self, parent, stay_on_top=True)
        self.setWindowTitle("Anritsu MS2830A — Spectrum")
        self.setObjectName("anritsuSpectrumWindow")
        self.resize(1280, 820)
        self.setMinimumSize(860, 580)
        self._quicksave_idle_label = "QuickSave (30 s)"
        self._quicksave_busy = False
        self._quicksave_window_last_index = 0
        self._user_pinned_topmost = True
        surface = self.use_modal_shell_content().surface
        layout = self.modal_content_layout(spacing=8)
        self.banner = NotificationBanner(surface)
        layout.addWidget(self.banner)
        header = QWidget(surface)
        toolbar = FlowLayout(header, needAni=False, isTight=True)
        toolbar.setContentsMargins(0, 0, 0, 0)
        toolbar.setHorizontalSpacing(8)
        toolbar.setVerticalSpacing(4)
        self.start_live = PrimaryPushButton("Start Live", header)
        self.start_live.setToolTip("Start the main Anritsu Live session from this floating view.")
        self.stop_live = PushButton("Stop Live", header)
        self.stop_live.setToolTip("Stop the active Anritsu Live session.")
        self.live_average = PushButton("Live average…", header)
        self.live_average.setToolTip("Configure rolling or instrument-side Live averaging.")
        self.show_live_frame = CheckBox("Live frame", header)
        self.show_live_frame.setEnabled(False)
        self.stripes = StripeSwitch(header)
        self.peak_table = PushButton("Add / select peaks", header)
        self.peak_table.setToolTip("Open the detected peak table and local peak tracking tools.")
        self.show_absolute = CheckBox("Abs", header)
        self.show_absolute.setAccessibleName("Show absolute spectrum difference")
        self.show_absolute.setToolTip("Show the magnitude of the signed spectrum difference.")
        self.show_absolute.setEnabled(False)
        self.show_spectrogram = CheckBox("Spectrogram", header)
        self.show_spectrogram.setToolTip("Show or hide the live time-vs-frequency spectrogram below the spectrum.")
        self.show_spectrogram.setChecked(False)
        self.quicksave_button = PushButton(FluentIcon.SAVE, self._quicksave_idle_label, header)
        self.quicksave_button.setToolTip(
            "Snapshots the last 30 s accumulated in the rolling Live spectrogram buffer "
            "(30 s / 60 s / 90 s / 120 s / Custom up to 24 h), or 1 trace if Live hasn't buffered frames yet, "
            "plus current trace, active reference, PNG preview, and all connected station device parameters."
        )
        self.quicksave_window_span = ComboBox(header)
        for label, seconds in (
            ("30 s", 30),
            ("60 s", 60),
            ("90 s", 90),
            ("120 s", 120),
            ("5 min", 300),
            ("10 min", 600),
        ):
            self.quicksave_window_span.addItem(label, userData=seconds)
        self.quicksave_window_span.addItem("Custom…", userData="custom")
        self.quicksave_window_span.setMinimumWidth(88)
        self.quicksave_window_span.setMaximumWidth(116)
        self.quicksave_window_span.setAccessibleName("QuickSave rolling spectrogram window")
        self.quicksave_window_span.setToolTip(
            "Rolling Live spectrogram history window saved by QuickSave (30 s – 24 h). "
            "Pick a preset or choose Custom… to enter any duration up to 24 h."
        )
        self.tools_toggle = CheckBox("Analysis tools", header)
        self.tools_toggle.setToolTip("Show or hide the marker, band inspection, and axis range panel.")
        self.tools_toggle.setChecked(True)
        for control in (
            self.start_live,
            self.stop_live,
            self.live_average,
            self.show_live_frame,
            self.stripes,
            self.peak_table,
            self.show_absolute,
            self.show_spectrogram,
            self.quicksave_button,
            self.quicksave_window_span,
            self.tools_toggle,
        ):
            toolbar.addWidget(control)
        layout.addWidget(header)
        self.spectrum = SpectrumWorkbench(parent=surface)
        self.spectrum.set_title("Waiting for a completed spectrum")
        self.spectrum.set_labels(
            x="Frequency", x_unit="Hz", y="Amplitude", y_unit="dBm"
        )

        # Docked time-vs-frequency spectrogram pane inside the floating Spectrum window
        self.spectrogram_panel = QWidget(surface)
        spec_layout = QVBoxLayout(self.spectrogram_panel)
        spec_layout.setContentsMargins(0, 4, 0, 0)
        spec_layout.setSpacing(4)
        spec_bar_host = QWidget(self.spectrogram_panel)
        spec_bar = FlowLayout(spec_bar_host, needAni=False, isTight=True)
        spec_bar.setContentsMargins(0, 0, 0, 0)
        spec_bar.setHorizontalSpacing(6)
        spec_bar.setVerticalSpacing(4)
        self.spectrogram_source = ComboBox(spec_bar_host)
        self.spectrogram_source.addItem("Current correction and filters", userData="current")
        self.spectrogram_source.addItem("Raw input + filters", userData="raw")
        self.spectrogram_window_span = ComboBox(spec_bar_host)
        for seconds in (30, 60, 90, 120):
            self.spectrogram_window_span.addItem(f"{seconds} s", userData=seconds)
        self.spectrogram_window_span.setToolTip(
            "Rolling Live buffer window saved by QuickSave (30 s – 120 s, or Custom up to 24 h)."
        )
        self.spectrogram_custom_window = LineEdit(spec_bar_host)
        self.spectrogram_custom_window.setPlaceholderText("e.g. 600 s, 10 min")
        self.spectrogram_custom_window.setFixedWidth(120)
        self.spectrogram_apply_window = PushButton("Set", spec_bar_host)
        self.spectrogram_swap_axes = CheckBox("Swap X ↔ Y", spec_bar_host)
        self.spectrogram_swap_axes.setToolTip("Swap horizontal and vertical spectrogram axes (Frequency ↔ Time).")
        self.spectrogram_reset_view = PushButton("Reset view", spec_bar_host)
        self.record_spectrogram = PushButton("Record N frames…", spec_bar_host)
        for widget in (
            self.spectrogram_source,
            self.spectrogram_window_span,
            self.spectrogram_custom_window,
            self.spectrogram_apply_window,
            self.spectrogram_swap_axes,
            self.spectrogram_reset_view,
            self.record_spectrogram,
        ):
            spec_bar.addWidget(widget)
        spec_layout.addWidget(spec_bar_host)
        self.spectrogram = _AnritsuSpectrogramWidget(self.spectrogram_panel)
        self.spectrogram.setMinimumHeight(180)
        spec_layout.addWidget(self.spectrogram, 1)
        self.spectrogram_status = CaptionLabel(
            "Start Live to accumulate a rolling spectrogram.", self.spectrogram_panel
        )
        self.spectrogram_status.setObjectName("muted")
        self.spectrogram_status.setWordWrap(True)
        spec_layout.addWidget(self.spectrogram_status)
        self.spectrogram_panel.hide()

        self.plot_splitter = QSplitter(Qt.Orientation.Vertical, surface)
        self.plot_splitter.setChildrenCollapsible(False)
        self.plot_splitter.addWidget(self.spectrum)
        self.plot_splitter.addWidget(self.spectrogram_panel)
        self.plot_splitter.setStretchFactor(0, 3)
        self.plot_splitter.setStretchFactor(1, 2)

        self.workspace = QSplitter(Qt.Orientation.Horizontal, surface)
        self.workspace.setChildrenCollapsible(False)
        self.workspace.addWidget(self.plot_splitter)
        self.workspace.addWidget(self.spectrum.tools)
        self.workspace.setStretchFactor(0, 1)
        self.workspace.setStretchFactor(1, 0)
        self.workspace.setSizes([880, 340])
        self.tools_toggle.toggled.connect(self.spectrum.tools.setVisible)
        self.show_spectrogram.toggled.connect(self._on_spectrogram_toggled)
        self.quicksave_window_span.currentIndexChanged.connect(self._on_quicksave_window_selected)
        self.spectrogram_source.currentIndexChanged.connect(
            lambda: self.spectrogram_source_changed.emit(str(self.spectrogram_source.currentData() or "raw"))
        )
        self.spectrogram_window_span.currentIndexChanged.connect(
            lambda: self.spectrogram_window_changed.emit(int(self.spectrogram_window_span.currentData() or 30))
        )
        self.spectrogram_apply_window.clicked.connect(
            lambda: self.spectrogram_custom_window_requested.emit(self.spectrogram_custom_window.text())
        )
        self.spectrogram_custom_window.returnPressed.connect(
            lambda: self.spectrogram_custom_window_requested.emit(self.spectrogram_custom_window.text())
        )
        self.spectrogram_swap_axes.toggled.connect(self.spectrogram_swap_axes_changed.emit)
        self.spectrogram_reset_view.clicked.connect(self.spectrogram.reset_view)
        self.quicksave_button.clicked.connect(self.quicksave_requested.emit)
        self.record_spectrogram.clicked.connect(self.record_spectrogram_requested.emit)
        layout.addWidget(self.workspace, 1)
        self.status = CaptionLabel(
            "Mirrors completed traces and shares the main Live session · QuickSave snapshots the active rolling window (or 1 trace).",
            surface,
        )
        self.status.setObjectName("muted")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.quicksave_status = CaptionLabel("", surface)
        self.quicksave_status.setObjectName("muted")
        self.quicksave_status.setWordWrap(True)
        self.quicksave_status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.quicksave_status.hide()
        layout.addWidget(self.quicksave_status)
        footer = QHBoxLayout()
        footer.setSpacing(8)
        self.pin_on_top = TransparentToggleToolButton(FluentIcon.PIN, surface)
        self.pin_on_top.setFixedSize(30, 30)
        self.pin_on_top.setChecked(True)
        self.pin_on_top.setAccessibleName("Keep spectrum window always on top")
        self._sync_pin_button_tooltip()
        self.pin_on_top.toggled.connect(
            lambda checked: self.set_stay_on_top(checked, user_initiated=True)
        )
        footer.addWidget(self.pin_on_top)
        footer.addStretch(1)
        self.close_button = PushButton("Close", surface)
        self.close_button.clicked.connect(self.close)
        footer.addWidget(self.close_button)
        layout.addLayout(footer)

    def _sync_pin_button_tooltip(self) -> None:
        self.pin_on_top.setToolTip(
            "Pinned always on top — click to unpin."
            if self.pin_on_top.isChecked()
            else "Not pinned — click to keep this window always on top."
        )

    def set_stay_on_top(self, stay_on_top: bool, *, user_initiated: bool = False) -> None:
        target = bool(stay_on_top)
        if user_initiated:
            self._user_pinned_topmost = target
        with QSignalBlocker(self.pin_on_top):
            self.pin_on_top.setChecked(target)
        self._sync_pin_button_tooltip()
        current = bool(self.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        if current != target:
            was_visible = self.isVisible()
            was_minimized = self.isMinimized()
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, target)
            if was_visible:
                if was_minimized:
                    self.showNormal()
                else:
                    self.show()
                _ensure_win32_taskbar_window(self)
                _apply_win32_topmost(self, topmost=target)
                self.raise_()
                self.activateWindow()

    def _on_quicksave_window_selected(self, index: int) -> None:
        data = self.quicksave_window_span.itemData(index)
        if data == "custom":
            with QSignalBlocker(self.quicksave_window_span):
                fallback = max(0, min(self._quicksave_window_last_index, self.quicksave_window_span.count() - 1))
                self.quicksave_window_span.setCurrentIndex(fallback)
            if not self.show_spectrogram.isChecked():
                self.show_spectrogram.setChecked(True)
            self.spectrogram_custom_window.setFocus()
            self.spectrogram_custom_window.selectAll()
            return
        self._quicksave_window_last_index = index
        if isinstance(data, int):
            if data in (30, 60, 90, 120):
                self.spectrogram_window_changed.emit(data)
            else:
                self.spectrogram_custom_window_requested.emit(f"{data} s")

    def set_rolling_window_seconds(self, seconds: float, label: str) -> None:
        combo = self.quicksave_window_span
        rounded = round(seconds)
        exact_int = rounded if math.isclose(seconds, rounded, abs_tol=1e-6) else None
        with QSignalBlocker(combo):
            active_custom_idx = combo.findData("active_custom")
            if active_custom_idx >= 0:
                combo.removeItem(active_custom_idx)
            target_idx = combo.findData(exact_int) if exact_int is not None else -1
            if target_idx < 0:
                custom_trigger_idx = combo.findData("custom")
                insert_at = custom_trigger_idx if custom_trigger_idx >= 0 else combo.count()
                combo.insertItem(insert_at, label, userData="active_custom")
                target_idx = insert_at
            combo.setCurrentIndex(target_idx)
            self._quicksave_window_last_index = target_idx

    def set_quicksave_summary(self, label: str, tooltip: str) -> None:
        self._quicksave_idle_label = label or "QuickSave"
        if not self._quicksave_busy and self.quicksave_button.text() != self._quicksave_idle_label:
            self.quicksave_button.setText(self._quicksave_idle_label)
        if self.quicksave_button.toolTip() != tooltip:
            self.quicksave_button.setToolTip(tooltip)

    def set_quicksave_busy(self, busy: bool) -> None:
        self._quicksave_busy = bool(busy)
        self.quicksave_button.setEnabled(not self._quicksave_busy)
        target = "QuickSaving…" if self._quicksave_busy else self._quicksave_idle_label
        if self.quicksave_button.text() != target:
            self.quicksave_button.setText(target)

    def _show_constrained_toast(self, message: str, *, severity: str) -> None:
        _show_floating_quicksave_toast(
            self,
            self.banner,
            message,
            severity=severity,
            bottom_clearance=108 if isinstance(self, _AnritsuSpectrumWindow) else 84,
        )

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        _position_floating_quicksave_toast(
            self,
            self.banner,
            bottom_clearance=108 if isinstance(self, _AnritsuSpectrumWindow) else 84,
        )

    def set_quicksave_status(
        self,
        message: str,
        *,
        error: bool = False,
        severity: str | None = None,
        tooltip: str = "",
        notify: bool = False,
    ) -> None:
        target_name = "errorText" if error else "muted"
        if self.quicksave_status.objectName() != target_name:
            self.quicksave_status.setObjectName(target_name)
            style = self.quicksave_status.style()
            if style is not None:
                style.unpolish(self.quicksave_status)
                style.polish(self.quicksave_status)
        self.quicksave_status.setText(message)
        self.quicksave_status.setToolTip(tooltip or message)
        self.quicksave_status.setVisible(bool(message))
        if notify and message:
            resolved = severity or ("error" if error else "success")
            self._show_constrained_toast(message, severity=resolved)

    def _on_spectrogram_toggled(self, visible: bool) -> None:
        self.spectrogram_panel.setVisible(visible)
        if visible:
            total = max(self.plot_splitter.height(), 500)
            self.plot_splitter.setSizes([int(total * 0.52), int(total * 0.48)])
        self.spectrogram_toggled.emit(visible)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        _ensure_win32_taskbar_window(self)

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() in {
            QEvent.Type.ApplicationPaletteChange,
            QEvent.Type.PaletteChange,
            QEvent.Type.StyleChange,
        }:
            self.spectrogram._apply_theme()

    def closeEvent(self, event: QCloseEvent) -> None:
        self.banner.clear_message()
        super().closeEvent(event)
        self.closed.emit()


class _AnritsuTraceDiagnosticsDialog(StationDialog):
    """Read-only view of the exact completed trace delivered to the page."""

    closed = Signal()
    preview_points = 64

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(None, resizable=True)
        _configure_floating_window(self, parent, stay_on_top=False)
        self.setWindowTitle("Anritsu MS2830A — Trace diagnostics")
        self.setObjectName("anritsuTraceDiagnosticsDialog")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.resize(780, 560)
        self.setMinimumSize(540, 400)
        surface = self.use_modal_shell_content().surface
        layout = self.modal_content_layout(spacing=8)

        title = StrongBodyLabel("Anritsu read-only diagnostics", surface)
        title.setObjectName("sectionTitle")
        layout.addWidget(title)
        description = BodyLabel(
            "This window mirrors completed TRAC1 data already returned by the "
            "instrument. Opening it never starts or configures a measurement.",
            surface,
        )
        description.setWordWrap(True)
        description.setObjectName("muted")
        layout.addWidget(description)

        self.tabs = FluentTabView(surface)
        raw_page = QWidget(self.tabs)
        raw_layout = QVBoxLayout(raw_page)
        raw_layout.setContentsMargins(0, 0, 0, 0)
        raw_layout.setSpacing(8)
        self.raw_status = CaptionLabel(
            "Waiting for the first completed current spectrum.", raw_page
        )
        self.raw_status.setObjectName("muted")
        self.raw_status.setWordWrap(True)
        raw_layout.addWidget(self.raw_status)
        self.raw_text = PlainTextEdit(raw_page)
        self.raw_text.setObjectName("anritsuRawTracePreview")
        self.raw_text.setReadOnly(True)
        self.raw_text.setLineWrapMode(PlainTextEdit.LineWrapMode.NoWrap)
        self.raw_text.setAccessibleName("Raw Anritsu TRAC1 point preview")
        self.raw_text.setAccessibleDescription(
            "The first parsed frequency and dBm values from the most recently "
            "completed unprocessed TRAC1 frame."
        )
        self.raw_text.setPlainText(
            "No completed TRAC1 frame has been received in this application session."
        )
        raw_layout.addWidget(self.raw_text, 1)
        self.tabs.addTab(raw_page, "Raw TRAC1")

        hardware_page = QWidget(self.tabs)
        hardware_layout = QVBoxLayout(hardware_page)
        hardware_layout.setContentsMargins(0, 0, 0, 0)
        self.hardware_text = PlainTextEdit(hardware_page)
        self.hardware_text.setObjectName("anritsuHardwareDiagnostics")
        self.hardware_text.setReadOnly(True)
        self.hardware_text.setLineWrapMode(PlainTextEdit.LineWrapMode.WidgetWidth)
        self.hardware_text.setAccessibleName("Detected Anritsu hardware information")
        hardware_layout.addWidget(self.hardware_text)
        self.tabs.addTab(hardware_page, "Hardware")
        layout.addWidget(self.tabs, 1)

        actions = QHBoxLayout()
        actions.addStretch(1)
        self.close_button = PushButton("Close", surface)
        self.close_button.clicked.connect(self.close)
        actions.addWidget(self.close_button)
        layout.addLayout(actions)

    def set_hardware_details(self, details: str) -> None:
        self.hardware_text.setPlainText(
            details or "Hardware information is not available yet."
        )

    def show_raw_paused(self) -> None:
        self.raw_status.setText("The selected spectrum is an Anritsu average.")
        self.raw_text.setPlainText("Switch to PyLab Live to inspect individual TRAC1 frames.")

    def set_trace(self, trace: SpectrumTrace, *, received_frame: int) -> None:
        point_count = len(trace.powers_dbm)
        shown = min(self.preview_points, point_count)
        fingerprint = hashlib.sha256(
            np.asarray(trace.powers_dbm, dtype=np.float64).tobytes()
        ).hexdigest()
        start_hz = trace.frequencies_hz[0]
        stop_hz = trace.frequencies_hz[-1]
        lines = [
            f"received_frame: {received_frame}",
            f"acquired_at_utc: {trace.acquired_at_utc.isoformat()}",
            f"trace_name: {trace.trace_name}",
            f"point_count: {point_count}",
            f"start_frequency_hz: {start_hz:.12g}",
            f"stop_frequency_hz: {stop_hz:.12g}",
            f"power_values_sha256: {fingerprint}",
            "processing: none (before cleanup, reference subtraction, and averaging)",
            "",
            f"first {shown} parsed TRAC1 points:",
            "index\tfrequency_hz\tpower_dbm",
        ]
        lines.extend(
            f"{index}\t{frequency_hz:.12g}\t{power_dbm:.12g}"
            for index, (frequency_hz, power_dbm) in enumerate(
                zip(
                    trace.frequencies_hz[:shown],
                    trace.powers_dbm[:shown],
                    strict=True,
                )
            )
        )
        self.raw_text.setPlainText("\n".join(lines))
        self.raw_status.setText(
            f"Received frame {received_frame} · {point_count} points · "
            f"SHA-256 {fingerprint[:16]}…"
        )

    def showEvent(self, event) -> None:
        super().showEvent(event)
        _ensure_win32_taskbar_window(self)

    def closeEvent(self, event: QCloseEvent) -> None:
        super().closeEvent(event)
        self.closed.emit()


class AnritsuPage(QWidget):
    owns_viewport = True
    status = Signal(str)
    settings_readback_requested = Signal(object, object)
    quick_controls_requested = Signal()

    _LAZY_DIALOG_ATTRS: ClassVar[dict[str, str]] = {
        "_advanced_dialog": "_ensure_advanced_dialog",
        "advanced_protocol_status": "_ensure_advanced_dialog",
        "advanced_configuration_panel": "_ensure_advanced_dialog",
        "advanced_rbw_mode": "_ensure_advanced_dialog",
        "advanced_rbw": "_ensure_advanced_dialog",
        "advanced_vbw_mode": "_ensure_advanced_dialog",
        "advanced_vbw": "_ensure_advanced_dialog",
        "advanced_detector": "_ensure_advanced_dialog",
        "advanced_attenuation_mode": "_ensure_advanced_dialog",
        "advanced_attenuation": "_ensure_advanced_dialog",
        "advanced_preamplifier": "_ensure_advanced_dialog",
        "advanced_sweep_mode": "_ensure_advanced_dialog",
        "advanced_sweep_time": "_ensure_advanced_dialog",
        "advanced_read_button": "_ensure_advanced_dialog",
        "advanced_apply_button": "_ensure_advanced_dialog",
        "_sweep_timing_dialog": "_ensure_sweep_timing_dialog",
        "reference_dialog": "_ensure_reference_dialog",
        "reference_status": "_ensure_reference_dialog",
        "acquire_single_reference": "_ensure_reference_dialog",
        "use_current_reference": "_ensure_reference_dialog",
        "capture_reference": "_ensure_reference_dialog",
        "clear_reference": "_ensure_reference_dialog",
        "load_reference": "_ensure_reference_dialog",
        "save_reference": "_ensure_reference_dialog",
        "reference_average_target": "_ensure_reference_dialog",
        "reference_average_count": "_ensure_reference_dialog",
        "reference_average_status": "_ensure_reference_dialog",
        "reference_average_progress": "_ensure_reference_dialog",
        "reference_cancel_average": "_ensure_reference_dialog",
        "live_average_dialog": "_ensure_live_average_dialog",
        "live_average_target": "_ensure_live_average_dialog",
        "live_average_status": "_ensure_live_average_dialog",
        "start_live_average": "_ensure_live_average_dialog",
        "cancel_live_average": "_ensure_live_average_dialog",
        "stripe_dialog": "_ensure_stripe_dialog",
        "stripe_controls": "_ensure_stripe_dialog",
        "recording_dialog": "_ensure_recording_dialog",
        "recording_tabs": "_ensure_recording_dialog",
        "manual_save_card": "_ensure_recording_dialog",
        "manual_save_status": "_ensure_recording_dialog",
        "manual_save_target": "_ensure_recording_dialog",
        "configure_manual_spectrum": "_ensure_recording_dialog",
        "save_manual_spectrum": "_ensure_recording_dialog",
        "close_manual_archive": "_ensure_recording_dialog",
    }

    def __getattr__(self, name: str):
        builder_name = self._LAZY_DIALOG_ATTRS.get(name)
        if builder_name is not None:
            getattr(self, builder_name)()
            return self.__dict__[name]
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    @property
    def correction_workspace(self) -> SpectrumCorrectionWorkspace:
        if self._correction_workspace is not None:
            return self._correction_workspace
        return self._ensure_correction_workspace()

    @correction_workspace.setter
    def correction_workspace(self, workspace: SpectrumCorrectionWorkspace) -> None:
        self._correction_workspace = workspace

    def _correction_workspace_running(self) -> bool:
        return bool(self._correction_workspace is not None and self._correction_workspace.running)

    def _correction_workspace_profile(self):
        return self._correction_workspace._profile if self._correction_workspace is not None else None

    def _correction_workspace_context(self):
        return self._correction_workspace._context if self._correction_workspace is not None else None

    def _correction_workspace_profile_io_busy(self) -> bool:
        return bool(
            self._correction_workspace is not None
            and getattr(self._correction_workspace, "_profile_io_busy", False)
        )

    def _correction_workspace_interference_model(self):
        if self._correction_workspace is None:
            return None
        return self._correction_workspace.interference_mode.currentData()

    def _set_live_average_status_text(self, text: str) -> None:
        self._live_average_status_text = text
        if self._live_average_dialog_instance is not None:
            self.live_average_status.setText(text)

    def _live_average_status_text_value(self) -> str:
        if self._live_average_dialog_instance is not None:
            return self.live_average_status.text()
        return self._live_average_status_text

    def _stripe_status_text_value(self) -> str:
        if self._stripe_dialog_instance is not None:
            return self.stripe_controls.status.text()
        return self._stripe_status_text

    def _set_manual_save_status_text(self, text: str) -> None:
        self._manual_save_status_text = text
        if self._recording_dialog_instance is not None:
            self.manual_save_status.setText(text)

    def _set_manual_save_target_text(self, text: str) -> None:
        self._manual_save_target_text = text
        if self._recording_dialog_instance is not None:
            self.manual_save_target.setText(text)

    def __init__(
        self,
        controller: DeviceController,
        settings: StationSettings,
        *,
        single_sweep_available: bool,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setProperty("stationSurface", "page")
        self._controller = controller
        self._station_settings = settings
        self._limit_fields: dict[str, LimitField] = {}
        self._single_sweep_configured = single_sweep_available
        self._trace_supported = True
        self._fetch_pending = False
        self._pending_fetch_discard: Literal["cancelled_average", "stopped"] | None = None
        self._manual_trace_deadline_monotonic: float | None = None
        self._live_transition_pending = False
        self._execution_controlled = False
        self._pending_after_spectrum_configuration: str | None = None
        self._latest_trace: SpectrumTrace | None = None
        self._averaged_trace: SpectrumTrace | None = None
        self._reference_trace: SpectrumTrace | None = None
        self._reference_spectrum: ReferenceSpectrum | None = None
        self._spectrogram_buffer = _SpectrogramBuffer()
        self._spectrogram_window_seconds: float = 30.0
        self._spectrogram_swap_axes = False
        self._spectrogram_window: _AnritsuSpectrogramWindow | None = None
        self._transient_spectrogram_dialog: TransientSpectrogramDialog | None = None
        self._transient_recording_active = False
        self._transient_recording_mode: Literal["continuous", "single_sweep"] = "continuous"
        self._transient_recording_skip_duplicates = True
        self._transient_recording_stream_owned = False
        self._transient_recording_resume_live = False
        self._transient_recording_last_powers: tuple[float, ...] | None = None
        self._transient_recording_skipped_duplicates = 0
        self._spectrum_window: _AnritsuSpectrumWindow | None = None
        self._trace_diagnostics_dialog: _AnritsuTraceDiagnosticsDialog | None = None
        self._received_trace_count = 0
        self._active_spectrum_unit = "dBm"
        self._cleanup_result: SpectrumCleanupResult | None = None
        self._analysis_error: str | None = None
        self._analysis_wait_reason: str | None = None
        self._detected_peaks: tuple[SpectrumPeak, ...] = ()
        self._analysis_generation = 0
        self._applied_analysis_generation = 0
        self._invalidated_before_generation = 0
        self._switching_trace_checkboxes = False
        self._candidate_traces: Mapping[str, SpectrumDisplayTrace] = {}
        self._display_revision = 0
        self._analysis_source_key: str | None = None
        self._analysis_source_snapshot = None
        self._analysis_raw_snapshot = None
        self._analysis_source_selection = "auto"
        self._display_state = build_display_state(
            raw=None,
            averaged=None,
            reference=None,
            reference_operation="none",
            visible={},
            frame_id=0,
        )
        self._analysis_controller = SpectrumAnalysisController(self)
        self._spectrogram_analysis_controller = SpectrumAnalysisController(self)
        self._spectrogram_analysis_controller.result.connect(self._spectrogram_filters_completed)
        self._spectrogram_analysis_controller.error.connect(self._spectrogram_filters_failed)
        self._spectrogram_filter_generation = 0
        self._spectrogram_filter_invalidated = 0
        self._spectrogram_filter_key = None
        self._spectrogram_filter_outcome = None
        self._spectrogram_filter_error = None
        self._shared_background_key = None
        self._background_config_pending = None
        self._background_config_snapshot: _BackgroundReadback | None = None
        self._background_preview_context = None
        self._background_config_error = None
        self._background_filter_enabled = False
        self._background_config_timer = QTimer(self)
        self._background_config_timer.setSingleShot(True)
        self._background_config_timer.setInterval(15_000)
        self._background_config_timer.timeout.connect(self._background_configuration_timed_out)
        self._analysis_controller.result.connect(self._analysis_completed)
        self._analysis_controller.error.connect(self._analysis_failed)
        self._analysis_parameters = settings.anritsu.preview.analysis_parameters()
        self._preview_statistics = None
        self._processing_quality_dialog = None
        self._analysis_settings_dialog: SpectrumAnalysisSettingsDialog | None = None
        self._peak_table_dialog: PeakTableDialog | None = None
        self._peak_tracking_window: PeakTrackingWindow | None = None
        self._additional_peak_trackers = {}
        self._tracked_peak_target_hz: float | None = None
        self._tracked_peak_gate_hz: float | None = None
        self._tracking_started_monotonic: float | None = None
        self._pending_reference_kind: str | None = None
        self._device_idn = ""
        self._last_configuration: AnritsuConfigurationSnapshot | None = None
        self._last_advanced_configuration: AdvancedSpectrumSnapshot | None = None
        self._last_signal_generator_snapshot: SignalGeneratorSnapshot | None = None
        self._last_configuration_recorded_at: datetime | None = None
        self._last_advanced_recorded_at: datetime | None = None
        self._last_full_readback_recorded_at: datetime | None = None
        self._last_sg_recorded_at: datetime | None = None
        self._save_readback_pending = False
        self._device_state_value: str = (
            "verified"
            if getattr(controller, "is_connected", False) is True
            else "disconnected"
        )
        self._page_state = (
            AnritsuPageState.IDLE
            if getattr(controller, "is_connected", False) is True
            else AnritsuPageState.DISCONNECTED
        )
        self._capabilities: object | None = None
        self._hardware_options: tuple[str, ...] = ()
        self._advanced_dialog_instance: StationDialog | None = None
        self._sweep_timing_dialog_instance: SweepTimingDialog | None = None
        self._reference_dialog_instance: StationDialog | None = None
        self._live_average_dialog_instance: StationDialog | None = None
        self._stripe_dialog_instance: StationDialog | None = None
        self._recording_dialog_instance: StationDialog | None = None
        self._correction_workspace: SpectrumCorrectionWorkspace | None = None
        self._live_average_status_text = "Start Live to collect an average."
        self._stripe_status_text = "Stripe correction is off."
        self._manual_save_status_text = "No completed spectrum ready to save."
        self._manual_save_target_text = "No append archive selected."
        self._reference_io_busy = False
        self._active_reference_tasks: set[_ReferenceIoTask] = set()
        self._quicksave_busy = False
        self._active_quicksave_tasks: set[_QuickSaveTask] = set()
        self._last_quicksave_result: object | None = None
        self._continuous_log_controller = _ContinuousLogController(self)
        self._continuous_log_controller.opened.connect(self._on_continuous_log_opened)
        self._continuous_log_controller.frame_committed.connect(self._on_continuous_log_frame_committed)
        self._continuous_log_controller.closed.connect(self._on_continuous_log_closed)
        self._continuous_log_controller.failed.connect(self._on_continuous_log_failed)
        self._continuous_log_active = False
        self._continuous_log_closing = False
        self._active_continuous_log_path: Path | None = None
        self._last_continuous_log_result: object | None = None
        self._continuous_log_committed_frames = 0
        self._reset_manual_archive_after_job = False
        self._narrow_workspace: bool | None = None
        self._wide_peak_count_visible: bool | None = None
        self._compact_hero: bool | None = None
        self._averager = LinearPowerAverager()
        self._averaging_source_trace: SpectrumTrace | None = None
        self._averaging_active = False
        self._averaging_destination: str | None = None
        self._instrument_reference_target: InstrumentAverageTarget | None = None
        self._averaging_start_monotonic: float | None = None
        self._averaging_target_count = 0
        self._averaging_target_seconds: int | None = None
        self._averaging_first_frame_at: float | None = None
        self._averaging_deadline_timer = QTimer(self)
        self._averaging_deadline_timer.setSingleShot(True)
        self._averaging_deadline_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._averaging_deadline_timer.timeout.connect(self._finish_timed_average)
        self._latest_average_frame: SpectrumTrace | None = None
        self._rolling_average: RollingPowerAverage | None = None
        self._instrument_live_target: InstrumentAverageTarget | None = None
        self._paused_instrument_live_target: InstrumentAverageTarget | None = None
        self._rolling_average_trace: SpectrumTrace | None = None
        self._stripe_enabled = False
        self._stripe_settings: AutomaticStripeSettings | StripeBands = AutomaticStripeSettings()
        self._stripe_template = None
        self._stripe_input_state: SpectrumDisplayState | None = None
        self._resume_live_after_averaging = False
        self._reference_stream_owned = False
        self._synchronized_live = False
        self._average_frame_deadline: float | None = None
        self._live_frame_count = 0
        self._fetch_started_monotonic: float | None = None
        self._last_frame_monotonic: float | None = None
        self._frame_intervals_s: list[float] = []
        self._transfer_durations_s: list[float] = []
        self._stale_frame_count = 0
        self._coalesced_timer_ticks = 0
        self._identical_live_frames = 0
        self._last_live_signature: int | None = None
        self._reconnect_pending = False
        self._sg_supported = False
        self._sg_output_enabled = False
        self._sg_output_known = False
        self._sg_configured = False
        self._manual_metadata_provider: Callable[[], tuple[ManualMetadataValue, ...]] | None = None
        self._station_snapshot_provider: Callable[[], StationParameterSnapshot] | None = None
        self._manual_device_idn_provider: Callable[[], dict[str, str]] | None = None
        self._manual_settings_source_provider: Callable[[], str] | None = None
        self._manual_operator_context_provider: Callable[[], dict[str, object]] | None = None
        self._manual_elab_config_provider: Callable[[], tuple[bool, bool, str]] | None = None
        self._manual_elab_upload_callback: Callable[[Path], None] | None = None
        self._manual_archive: ManualSpectrumArchive | None = None
        self._manual_archive_thread = None
        self._manual_archive_worker = None
        self._manual_archive_result = None
        self._manual_archive_job = None
        self._manual_simulation = False
        self._latest_trace_is_execution_preview = False
        self._manual_archive_last_path: Path | None = None
        self._manual_last_mode: ManualSpectrumSaveMode | None = None
        self._manual_save_options: ManualSpectrumSaveOptions | None = None
        self._last_displayed_trace_names: set[str] = set()
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self.fetch_live)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 4, 12, 4)
        layout.setSpacing(4)
        self.banner = NotificationBanner()
        layout.addWidget(self.banner)
        self.hero_card = CardWidget(self)
        self.hero_card.setObjectName("anritsuHeroCard")
        self.hero_card.setProperty("stationSurface", "card")
        hero_layout = QVBoxLayout(self.hero_card)
        self._hero_layout = hero_layout
        hero_layout.setContentsMargins(10, 4, 10, 4)
        hero_layout.setSpacing(4)
        title_row = QHBoxLayout()
        self._hero_top_row = title_row
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(8)
        self._hero_status_cluster = QWidget(self.hero_card)
        status_cluster_layout = QHBoxLayout(self._hero_status_cluster)
        status_cluster_layout.setContentsMargins(0, 0, 0, 0)
        status_cluster_layout.setSpacing(8)
        self.simulation_badge = CaptionLabel("SIMULATED", self._hero_status_cluster)
        self.simulation_badge.setObjectName("anritsuSimulationBadge")
        self.simulation_badge.setProperty("deviceState", "warning")
        self.simulation_badge.setContentsMargins(7, 2, 7, 2)
        self.simulation_badge.setToolTip(
            "Running against the built-in Anritsu simulator. No physical RF instrument is connected."
        )
        self.simulation_badge.hide()
        status_cluster_layout.addWidget(self.simulation_badge)
        self.execution_badge = CaptionLabel("SWEEP CONTROLLED", self._hero_status_cluster)
        self.execution_badge.setObjectName("executionControlBadge")
        self.execution_badge.setProperty("deviceState", "verified")
        self.execution_badge.hide()
        status_cluster_layout.addWidget(self.execution_badge)
        self.live_indicator = BodyLabel("●  LIVE OFF", self._hero_status_cluster)
        self.live_indicator.setWordWrap(False)
        self.live_indicator.setMaximumWidth(340)
        self.live_indicator.setObjectName("anritsuLiveIndicator")
        self.live_indicator.setProperty("liveState", "off")
        self.live_indicator.setToolTip(
            "Confirmed Live acquisition state. The indicator changes to ON only after the "
            "instrument accepts Live startup."
        )
        status_cluster_layout.addWidget(self.live_indicator)
        self.quick_controls_button = PushButton("Quick controls…", self._hero_status_cluster)
        self.quick_controls_button.setProperty("compact", True)
        self.quick_controls_button.setToolTip(
            "Open always-on-top Rigol and Keithley setpoint controls beside Live Spectrum."
        )
        self.quick_controls_button.clicked.connect(self.quick_controls_requested)
        status_cluster_layout.addWidget(self.quick_controls_button)
        title_row.addWidget(self._hero_status_cluster, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        hero_layout.addLayout(title_row)
        layout.addWidget(self.hero_card)
        self.workspace_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.workspace_splitter.setObjectName("anritsuWorkspaceSplitter")
        self.workspace_splitter.setProperty("stationSurface", "page")
        left_panel = QWidget()
        left_panel.setObjectName("anritsuControlPanel")
        left_panel.setProperty("stationSurface", "page")
        left_panel.setMinimumWidth(0)
        left_panel.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Preferred,
        )
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(4, 4, 4, 4)
        left_layout.setSpacing(8)
        left_layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        self.setup_card = CardWidget(left_panel)
        self.setup_card.setObjectName("anritsuSetupCard")
        self.setup_card.setProperty("stationSurface", "card")
        setup_layout = QVBoxLayout(self.setup_card)
        setup_layout.setContentsMargins(12, 10, 12, 10)
        setup_layout.setSpacing(6)
        left_layout.addWidget(self.setup_card)
        right_panel = QWidget()
        right_panel.setObjectName("anritsuPlotPanel")
        right_panel.setProperty("stationSurface", "page")
        right_layout = QVBoxLayout(right_panel)
        self._plot_controls_layout = right_layout
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(4)
        setup_header = QHBoxLayout()
        setup_title = StrongBodyLabel("Acquisition setup")
        setup_title.setObjectName("sectionTitle")
        setup_header.addWidget(setup_title)
        setup_header.addStretch(1)
        self.advanced_spectrum_button = PushButton("Advanced…")
        self.advanced_spectrum_button.setToolTip(
            "Open qualified RBW, VBW, detector, attenuation, preamplifier and sweep-time controls."
        )
        self.advanced_spectrum_button.clicked.connect(self._show_advanced_spectrum_dialog)
        setup_header.addWidget(self.advanced_spectrum_button)
        self.hardware_info_button = TransparentToolButton(FluentIcon.INFO, self.setup_card)
        self.hardware_info_button.setObjectName("infoButton")
        self.hardware_info_button.setFixedSize(28, 28)
        self.hardware_info_button.setToolTip(
            "Show the latest raw TRAC1 values, frame fingerprint, hardware options "
            "and documented operating limits."
        )
        self.hardware_info_button.setAccessibleName("Open Anritsu trace diagnostics")
        self.hardware_info_button.clicked.connect(self._show_anritsu_hardware_info)
        setup_header.addWidget(self.hardware_info_button)
        setup_layout.addLayout(setup_header)
        self.configuration_panel = AnritsuSpectrumConfigurationPanel(
            settings, self
        )
        self.configuration_panel.frequency_edit_rejected.connect(
            lambda message: self.banner.show_message(message, severity="error")
        )
        self.start = self.configuration_panel.start
        self.stop = self.configuration_panel.stop
        self.frequency_representation = (
            self.configuration_panel.frequency_representation
        )
        self.reference = self.configuration_panel.reference
        self.points = self.configuration_panel.points
        self.frequency_label_a = self.configuration_panel.frequency_label_a
        self.frequency_label_b = self.configuration_panel.frequency_label_b
        self.rbw_mode = self.configuration_panel.rbw_mode
        self.rbw = self.configuration_panel.rbw
        self.vbw_auto = self.configuration_panel.vbw_auto
        self.vbw_mode = self.configuration_panel.vbw_mode
        self.vbw = self.configuration_panel.vbw
        self._limit_fields = self.configuration_panel.limit_fields
        self._readback_dialog: AnritsuReadbackDialog | None = None
        self._last_full_readback: AnritsuFullConfigurationReadback | None = None
        setup_layout.addWidget(self.configuration_panel)
        self.sweep_timing_button = PushButton("Sweep / FFT, Trigger, Gate…", self.setup_card)
        self.sweep_timing_button.clicked.connect(self._show_sweep_timing_dialog)
        setup_layout.addWidget(self.sweep_timing_button, alignment=Qt.AlignmentFlag.AlignLeft)
        self.refresh = SpinBox(self)
        self.refresh.setRange(10, 5000)
        self.refresh.setValue(
            round(
                parse_quantity(
                    self._station_settings.anritsu.acquisition.live_refresh_interval,
                    DIMENSION_TIME,
                ).si_value
                * 1000
            )
        )
        self.refresh.setSuffix(" ms")
        self.refresh.setToolTip(
            "Requested Live polling interval: 10 ms to 5 s. The effective frame rate is "
            "limited by the analyzer sweep, VISA transfer and complete TRAC1 processing."
        )
        refresh_form = QFormLayout()
        refresh_form.addRow("Live refresh interval", self.refresh)
        _finish_spectrum_form(refresh_form)
        setup_layout.addLayout(refresh_form)
        self.hardware_option_info = BodyLabel(self)
        self.hardware_range_info = BodyLabel(self)
        self.hardware_option_info.hide()
        self.hardware_range_info.hide()
        self._hardware_details_text = ""
        self._update_anritsu_hardware_limits(())
        controls = QGridLayout()
        controls.setSpacing(6)
        self.read_configuration = PushButton("Read instrument")
        self.read_configuration.setToolTip("Read the current settings from Anritsu.")
        self.read_and_save_configuration = PushButton("Import defaults…")
        self.read_and_save_configuration.setToolTip("Read and review the current settings before saving them as defaults.")
        self.configure_button = PrimaryPushButton("Apply configuration")
        self.configure_button.setToolTip(
            "Apply the configured frequency range, reference level, points, RBW, and VBW to Anritsu and verify by readback."
        )
        self.single = PushButton("Acquire once")
        self.live = PrimaryPushButton("Start Live")
        self.live.setToolTip("Start or stop continuous Live spectrum acquisition.")
        self.abort_button = PushButton("Abort acquisition")
        self.abort_button.setObjectName("warningButton")
        self.abort_button.setToolTip(
            "Immediately abort active spectrum acquisition or Live polling on Anritsu without modifying the signal generator."
        )
        for button in (
            self.read_configuration,
            self.read_and_save_configuration,
            self.configure_button,
            self.single,
            self.live,
            self.abort_button,
        ):
            button.setProperty("compact", True)
        controls.addWidget(self.read_configuration, 0, 0)
        controls.addWidget(self.read_and_save_configuration, 0, 1)
        controls.addWidget(self.configure_button, 1, 0, 1, 2)
        controls.setColumnStretch(0, 1)
        controls.setColumnStretch(1, 1)
        setup_layout.addLayout(controls)
        # Acquisition remains reachable inside the header card while the settings drawer is closed.
        self.acquisition_commands = QWidget(self.hero_card)
        command_layout = FlowLayout(self.acquisition_commands, needAni=False, isTight=True)
        self._acquisition_command_layout = command_layout
        command_layout.setContentsMargins(0, 0, 0, 0)
        command_layout.setHorizontalSpacing(6)
        command_layout.setVerticalSpacing(4)
        self.toggle_acquisition_controls = PushButton(FluentIcon.SETTING, "Instrument settings", self.acquisition_commands)
        self.toggle_acquisition_controls.setCheckable(True)
        self.toggle_acquisition_controls.setProperty("compact", True)
        self.toggle_acquisition_controls.setAccessibleName("Show analyzer configuration and averaging")
        self.toggle_acquisition_controls.setToolTip("Configure frequency range, bandwidth, sweep and acquisition averaging.")
        for button in (self.live, self.single, self.abort_button, self.toggle_acquisition_controls):
            command_layout.addWidget(button)
        self._hero_top_row.insertWidget(0, self.acquisition_commands, 1)
        self.processing_card = CardWidget(left_panel)
        self.processing_card.setObjectName("anritsuProcessingCard")
        self.processing_card.setProperty("stationSurface", "card")
        processing_layout = QGridLayout(self.processing_card)
        processing_layout.setContentsMargins(14, 12, 14, 12)
        processing_title = StrongBodyLabel("Averaging")
        processing_title.setObjectName("sectionTitle")
        processing_layout.setHorizontalSpacing(6)
        processing_layout.setVerticalSpacing(6)
        processing_layout.addWidget(processing_title, 0, 0, 1, 2)
        self.average_count = SpinBox(self)
        self.average_count.setAccessibleName("Application average count")
        self.average_count.setRange(1, 9999)
        self.average_count.setValue(self._station_settings.anritsu.acquisition.application_average_count)
        self.acquire_average = PushButton("Acquire averaged spectrum")
        self.cancel_average = PushButton("Cancel averaging")
        self.acquire_average.setProperty("compact", True)
        self.cancel_average.setProperty("compact", True)
        self.cancel_average.setEnabled(False)
        self.average_progress = ProgressBar(self)
        initial_average_count = self.average_count.value()
        self.average_progress.setRange(0, initial_average_count)
        self.average_progress.setValue(0)
        self.average_progress.setFormat(f"0 / {initial_average_count}")
        processing_layout.addWidget(BodyLabel("Average count"), 1, 0)
        processing_layout.addWidget(self.average_count, 1, 1)
        processing_layout.addWidget(self.acquire_average, 2, 0, 1, 2)
        processing_layout.addWidget(self.cancel_average, 3, 0, 1, 2)
        processing_layout.addWidget(self.average_progress, 4, 0, 1, 2)
        self.average_stats_label = CaptionLabel("No averaging performed yet", self.processing_card)
        self.average_stats_label.setObjectName("averageStatsLabel")
        self.average_stats_label.setWordWrap(True)
        processing_layout.addWidget(self.average_stats_label, 5, 0, 1, 2)
        self._background_assistant = None
        self.correction_controls = SpectrumCorrectionControls(self)
        self.correction_controls.layout().setContentsMargins(10, 4, 10, 4)
        self.correction_controls.layout().setSpacing(2)
        self.correction_controls.strip_layout.setHorizontalSpacing(6)
        self.correction_controls.strip_layout.setVerticalSpacing(4)
        self.correction_controls.configure_background.setText("BG setup…")
        self.correction_controls.configure_background.setToolTip(
            "Record, manage, or load a background profile for linear-power subtraction."
        )
        self.correction_controls.configure_reference.setText("Ref setup…")
        self.correction_controls.configure_reference.setToolTip(
            "Capture, load, save, or configure the reference spectrum and math operation."
        )
        self.correction_controls.background_tools.setToolTip(
            "Inspect processing quality, background stability, and drift models."
        )
        self.show_live_frame = self.correction_controls.show_live_frame
        self.show_live_frame.toggled.connect(self._refresh_spectrum_display)
        self.correction_controls.live_average.clicked.connect(self._open_live_average_setup)
        self.correction_controls.stripes.toggle.checkedChanged.connect(self._set_stripes_enabled)
        self.correction_controls.stripes.settings.clicked.connect(self._open_stripe_setup)
        self.correction_controls.configure_background.clicked.connect(self._open_background_setup)
        self.reference_operation = self.correction_controls.operation
        self.reference_operation.hide()
        self._reference_operation_selection = "difference_db"
        self._changing_correction = False
        self._pending_correction = None
        self.correction_controls.configure_reference.clicked.connect(self._open_reference_setup)
        self.correction_controls.reference.toggled.connect(self._reference_enabled_changed)
        self.show_raw = CheckBox("Raw")
        self.show_raw.setChecked(True)
        self.show_average = CheckBox("Averaged")
        self.show_reference = CheckBox("Reference")
        self.show_processed = CheckBox("Processed (Ref op)")
        self.show_analysis = CheckBox("Filtered")
        self.show_analysis.setChecked(True)
        trace_toggles = QHBoxLayout()
        trace_toggles.setSpacing(10)
        for checkbox in (
            self.show_raw,
            self.show_average,
            self.show_reference,
            self.show_processed,
            self.show_analysis,
        ):
            trace_toggles.addWidget(checkbox)
        trace_toggles.addStretch(1)
        self.clear_all_spectra_button = PushButton(
            "Clear all spectra…", self.processing_card
        )
        self.clear_all_spectra_button.setObjectName("clearAllSpectraButton")
        self.clear_all_spectra_button.setProperty("compact", True)
        left_layout.addWidget(self.processing_card)
        left_layout.addStretch(1)
        self.spectrum_plot = SpectrumPlotWidget(legend=True, responsive_toolbar=True)
        self.spectrum_plot.setProperty("stationSurface", "raised")
        self.spectrum_plot.set_title("Current spectrum")
        self.spectrum_plot.set_labels(
            x="Frequency", x_unit="Hz", y="Amplitude", y_unit="dBm"
        )
        self.spectrum_plot.setMinimumHeight(240)
        self.spectrum_plot.status_changed.connect(self.status.emit)
        self.info = CaptionLabel("Live stopped. Each frame is a complete trace, not a push stream.")
        self.info.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.info.setObjectName("muted")
        self.analysis_tabs = FluentTabView(self)
        self.analysis_tabs.setObjectName("anritsuAnalysisTabs")
        # Hidden workspaces must not dictate the current plot's height.
        self.analysis_tabs.stack.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        current_spectrum_tab = QWidget(self.analysis_tabs)
        current_spectrum_layout = QVBoxLayout(current_spectrum_tab)
        current_spectrum_layout.setContentsMargins(0, 0, 0, 0)
        current_spectrum_layout.setSpacing(4)
        self.open_floating_spectrum = PushButton("Floating window", current_spectrum_tab)
        self.open_floating_spectrum.setAccessibleName("Open floating spectrum")
        self.open_floating_spectrum.setToolTip("Open an independent floating spectrum window that shares this Live session.")
        self.spectrum_plot.toolbar_layout.insertWidget(0, self.open_floating_spectrum)
        self.signal_analysis_card = CardWidget(current_spectrum_tab)
        self.signal_analysis_card.setObjectName("anritsuSignalAnalysisCard")
        self.signal_analysis_card.setProperty("stationSurface", "card")
        analysis_controls = QVBoxLayout(self.signal_analysis_card)
        analysis_controls.setContentsMargins(10, 4, 10, 4)
        analysis_controls.setSpacing(3)
        self.filter_strip = QWidget(self.signal_analysis_card)
        filter_layout = FlowLayout(self.filter_strip, needAni=False, isTight=True)
        self._filter_strip_layout = filter_layout
        filter_layout.setContentsMargins(0, 0, 0, 0)
        filter_layout.setHorizontalSpacing(6)
        filter_layout.setVerticalSpacing(4)
        filter_layout.addWidget(StrongBodyLabel("Filters", self.filter_strip))
        self.cleanup_filters: dict[str, CheckBox] = {"background": self.correction_controls.background}
        for key, short_title, tooltip in (
            ("narrow_reject", "Narrow peaks",
             "Remove narrow extrema of both signs before denoising. Protect the desired signal band in Parameters."),
            ("emi_reject", "EMI lines",
             "Reject stationary-line candidates using the displayed source history. Requires several Live frames; a desired carrier can also be stationary."),
            ("denoise", "Denoise",
             "Smooth noise after the selected rejection filters and Stripes. Masked frequencies stay empty."),
        ):
            checkbox = CheckBox(short_title, self.filter_strip)
            checkbox.setObjectName(f"spectrumFilter_{key}")
            checkbox.setAccessibleName(SPECTRUM_FILTER_LABELS[key])
            checkbox.setToolTip(tooltip)
            self.cleanup_filters[key] = checkbox
            filter_layout.addWidget(checkbox)
        self.configure_analysis = TransparentPushButton("Filter settings…", self.filter_strip)
        self.configure_analysis.setAccessibleName("Digital filter parameters")
        self.configure_analysis.setToolTip("Configure Narrow peaks, EMI lines and Denoise. Changes apply immediately.")
        filter_layout.addWidget(self.configure_analysis)
        self.quick_comparison_group = QWidget(self.filter_strip)
        comparison_layout = QHBoxLayout(self.quick_comparison_group)
        comparison_layout.setContentsMargins(0, 0, 0, 0)
        comparison_layout.setSpacing(6)
        self.quick_comparison_label = StrongBodyLabel("Compare", self.quick_comparison_group)
        comparison_layout.addWidget(self.quick_comparison_label)
        self.quick_curves = {}
        for key, label in (("raw", "Raw"), ("background", "Raw − BG"), ("reference", "Raw − Ref")):
            checkbox = CheckBox(label, self.quick_comparison_group)
            checkbox.setAccessibleName(f"Compare {label}")
            checkbox.setToolTip("Compare the same raw frame in power units. Uncheck all to return to the current filtered/averaged view.")
            checkbox.toggled.connect(lambda *_: self._refresh_spectrum_display(auto_range=True))
            self.quick_curves[key] = checkbox
            comparison_layout.addWidget(checkbox)
        self.quick_power_unit = ComboBox(self.quick_comparison_group)
        self.quick_power_unit.setAccessibleName("Spectrum power display units")
        self.quick_power_unit.setToolTip("Choose automatic, linear W, or logarithmic dBm display units for comparison traces.")
        for label, unit in (("Auto units", "auto"), ("Linear: W", "W"), ("Log: dBm", "dBm")):
            self.quick_power_unit.addItem(label, userData=unit)
        self.quick_power_unit.currentIndexChanged.connect(lambda *_: self._refresh_spectrum_display(auto_range=True))
        comparison_layout.addWidget(self.quick_power_unit)
        filter_layout.addWidget(self.quick_comparison_group)
        self.open_peak_table = PushButton("Peak table…", self.filter_strip)
        self.open_peak_table.setToolTip("Open the detected peak table and launch per-peak frequency tracking.")
        self.toggle_analysis_details = TransparentPushButton("View options…", self.filter_strip)
        self.toggle_analysis_details.setToolTip("More analysis source, trace visibility, and overlay options.")
        self.toggle_analysis_details.setAccessibleName("Show analysis source, overlays and peak options")
        analysis_controls.addWidget(self.filter_strip)
        self.analysis_summary = CaptionLabel("Waiting for a completed spectrum.", self.signal_analysis_card)
        self.analysis_summary.setObjectName("muted")
        self.analysis_summary.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        analysis_summary_row = QHBoxLayout()
        analysis_summary_row.setContentsMargins(0, 0, 0, 0)
        analysis_summary_row.setSpacing(8)
        analysis_controls.addLayout(analysis_summary_row)
        self.analysis_details = FlyoutViewBase(self)
        details_layout = QVBoxLayout(self.analysis_details)
        self._analysis_details_layout = details_layout
        details_layout.setContentsMargins(16, 16, 16, 16)
        details_layout.setSpacing(8)
        source_row = QHBoxLayout()
        source_row.addWidget(BodyLabel("Analyze trace", self.analysis_details))
        self.analysis_source = ComboBox(self.analysis_details)
        self.analysis_source.setToolTip("Automatically filter the current displayed trace, or choose one of the visible curves. The result uses the same units.")
        source_row.addWidget(self.analysis_source, 1)
        details_layout.addLayout(source_row)
        option_row = FlowLayout()
        option_row.setContentsMargins(0, 0, 0, 0)
        option_row.setHorizontalSpacing(16)
        self.overlay_analysis_source = CheckBox("Compare input", self.analysis_details)
        self.overlay_analysis_source.setAccessibleName("Compare spectrum before and after digital filters")
        self.overlay_analysis_source.setChecked(True)
        self.overlay_analysis_source.setToolTip("Show the input before digital filters alongside the filtered result, in the same units.")
        self.auto_peak_detection = CheckBox("Auto peaks", self.signal_analysis_card)
        self.auto_peak_detection.setToolTip("Continuously detect spectral peaks on each completed frame.")
        self.highlight_peaks = CheckBox("Markers", self.analysis_details)
        self.highlight_peaks.setToolTip("Highlight detected peaks on the spectrum plot.")
        self.highlight_peaks.setChecked(True)
        self.highlight_replacements = CheckBox("Show replacements", self.analysis_details)
        self.highlight_replacements.setToolTip("Mark frequency bins replaced by the narrow-peak filter.")
        self.highlight_replacements.toggled.connect(self._sync_peak_markers)
        analysis_summary_row.addWidget(self.analysis_summary, 1)
        self.analyze_peaks = TransparentPushButton("Analyze now", self.analysis_details)
        self.analyze_peaks.setToolTip("Run one-shot peak detection on the currently displayed trace.")
        self.clear_spectra_plot_button = TransparentPushButton("Clear spectra…", self.analysis_details)
        self.clear_spectra_plot_button.setObjectName("clearSpectraPlotButton")
        for widget in (self.highlight_replacements,
                       self.analyze_peaks, self.clear_spectra_plot_button):
            option_row.addWidget(widget)
        details_layout.addLayout(option_row)
        details_layout.addLayout(trace_toggles)
        details_layout.addWidget(self.clear_all_spectra_button)
        self.analysis_status = CaptionLabel("Waiting for a completed spectrum.", self.analysis_details)
        self.analysis_status.setObjectName("muted")
        self.analysis_status.setWordWrap(True)
        details_layout.addWidget(self.analysis_status)
        self.analysis_details_flyout = Flyout(self.analysis_details, self, isDeleteOnClose=False)
        self.analysis_details_flyout.hide()
        self.toggle_analysis_details.clicked.connect(self._open_analysis_details)
        self.spectrum_host = QStackedWidget(current_spectrum_tab)
        self.spectrum_host.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.spectrum_host.addWidget(self.spectrum_plot)
        self.spectrum_empty = CardWidget(self.spectrum_host)
        empty_layout = QVBoxLayout(self.spectrum_empty)
        empty_layout.setContentsMargins(24, 24, 24, 24)
        empty_layout.addStretch(1)
        self.spectrum_empty_heading = StrongBodyLabel("Ready for a spectrum", self.spectrum_empty)
        self.spectrum_empty_heading.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(self.spectrum_empty_heading)
        self.spectrum_empty_text = BodyLabel(
            "Acquire once or Start Live. Then choose a correction and configure the filters above.", self.spectrum_empty)
        self.spectrum_empty_text.setWordWrap(True)
        self.spectrum_empty_text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(self.spectrum_empty_text)
        empty_layout.addStretch(1)
        self.spectrum_host.addWidget(self.spectrum_empty)
        self.spectrum_host.setCurrentWidget(self.spectrum_empty)
        current_spectrum_layout.addWidget(self.spectrum_host, 1)
        current_spectrum_layout.addWidget(self.info)
        self.analysis_tabs.addTab(current_spectrum_tab, "Current spectrum")

        spectrogram_tab = QWidget(self.analysis_tabs)
        spectrogram_layout = QVBoxLayout(spectrogram_tab)
        spectrogram_layout.setContentsMargins(0, 0, 0, 0)
        spectrogram_layout.setSpacing(4)
        spectrogram_controls = QGridLayout()
        spectrogram_controls.setHorizontalSpacing(6)
        spectrogram_controls.setVerticalSpacing(4)
        self.spectrogram_source = ComboBox(self)
        self.spectrogram_source.addItem("Current correction and filters", userData="current")
        self.spectrogram_source.addItem(
            "Raw input + filters", userData="raw"
        )
        self.spectrogram_source.setToolTip(
            "Spectrum and Spectrogram share the same correction, reference operation and filters."
        )
        self.spectrogram_window_span = ComboBox(self)
        for seconds in (30, 60, 90, 120):
            self.spectrogram_window_span.addItem(f"{seconds} s", userData=seconds)
        self.spectrogram_window_span.setToolTip(
            "Quick rolling spectrogram presets; enter any custom duration below (e.g. 600 s, 10 min, 1 h)."
        )
        self.spectrogram_reset_view = PushButton("Reset view", self)
        self.spectrogram_reset_view.setToolTip(
            "Reset zoom and show the complete rolling spectrogram."
        )
        self.open_spectrogram_window = PushButton("Open floating window", self)
        self.open_spectrogram_window.setToolTip(
            "Open an independent floating spectrogram that shares this buffer and Live session."
        )
        self.spectrogram_custom_window = LineEdit(self)
        self.spectrogram_custom_window.setPlaceholderText("Custom, e.g. 600 s, 10 min, 1 h")
        self.spectrogram_custom_window.setAccessibleName("Custom spectrogram accumulation duration with unit")
        self.spectrogram_custom_window.setClearButtonEnabled(True)
        self.spectrogram_apply_window = PushButton("Set", self)
        self.spectrogram_apply_window.setToolTip("Apply custom rolling accumulation time (1 s to 24 h).")
        self.spectrogram_apply_window.clicked.connect(
            lambda: self._apply_custom_spectrogram_window(self.spectrogram_custom_window.text())
        )
        self.spectrogram_custom_window.returnPressed.connect(
            lambda: self._apply_custom_spectrogram_window(self.spectrogram_custom_window.text())
        )
        spectrogram_actions_host = QWidget(self)
        spectrogram_actions_flow = FlowLayout(spectrogram_actions_host, needAni=False, isTight=True)
        spectrogram_actions_flow.setContentsMargins(0, 0, 0, 0)
        spectrogram_actions_flow.setHorizontalSpacing(8)
        spectrogram_actions_flow.setVerticalSpacing(4)
        self.spectrogram_swap_axes = CheckBox("Swap axes (X ↔ Y)", spectrogram_actions_host)
        self.spectrogram_swap_axes.setToolTip("Swap horizontal and vertical axes (Frequency ↔ Time).")
        self.spectrogram_swap_axes.toggled.connect(self._set_spectrogram_swap_axes)
        self.spectrogram_quicksave_button = PushButton(
            FluentIcon.SAVE, "QuickSave (30 s)", spectrogram_actions_host
        )
        self.spectrogram_quicksave_button.setToolTip(
            "Snapshots the last 30 s accumulated in the rolling Live spectrogram buffer "
            "(30 s / 60 s / 90 s / 120 s / Custom up to 24 h), or 1 trace if Live hasn't buffered frames yet, "
            "plus current trace, active reference, PNG preview, and all connected station device parameters."
        )
        self.spectrogram_quicksave_button.clicked.connect(
            lambda: self._trigger_quicksave(source_window="spectrogram_tab")
        )
        self.record_spectrogram_button = PrimaryPushButton("Record N frames && analyze…", spectrogram_actions_host)
        self.record_spectrogram_button.setToolTip(
            "Continuously record N frames (e.g. 1000), optionally stream synchronized all-device parameters, "
            "subtract white-noise ref, cluster/sum similar frames, and export TXT + PNG."
        )
        self.record_spectrogram_button.clicked.connect(self._open_transient_spectrogram_dialog)
        spectrogram_actions_flow.addWidget(self.spectrogram_swap_axes)
        spectrogram_actions_flow.addWidget(self.spectrogram_quicksave_button)
        spectrogram_actions_flow.addWidget(self.record_spectrogram_button)

        spectrogram_controls.addWidget(BodyLabel("Trace"), 0, 0)
        spectrogram_controls.addWidget(self.spectrogram_source, 0, 1)
        spectrogram_controls.addWidget(
            self.open_spectrogram_window, 0, 2
        )
        spectrogram_controls.addWidget(BodyLabel("Window"), 1, 0)
        spectrogram_controls.addWidget(self.spectrogram_window_span, 1, 1)
        spectrogram_controls.addWidget(self.spectrogram_reset_view, 1, 2)
        spectrogram_controls.addWidget(BodyLabel("Custom"), 2, 0)
        spectrogram_controls.addWidget(self.spectrogram_custom_window, 2, 1)
        spectrogram_controls.addWidget(self.spectrogram_apply_window, 2, 2)
        spectrogram_controls.addWidget(spectrogram_actions_host, 3, 0, 1, 3)
        spectrogram_controls.setColumnStretch(1, 1)
        spectrogram_layout.addLayout(spectrogram_controls)
        self.spectrogram_plot = _AnritsuSpectrogramWidget(self)
        self.spectrogram_plot.setMinimumHeight(180)
        spectrogram_layout.addWidget(self.spectrogram_plot, 1)
        self.spectrogram_status = CaptionLabel(
            "Start Live to accumulate a rolling spectrogram.", self
        )
        self.spectrogram_status.setObjectName("muted")
        self.spectrogram_status.setWordWrap(True)
        spectrogram_layout.addWidget(self.spectrogram_status)
        self.spectrogram_quicksave_status = CaptionLabel("", self)
        self.spectrogram_quicksave_status.setObjectName("muted")
        self.spectrogram_quicksave_status.setWordWrap(True)
        self.spectrogram_quicksave_status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.spectrogram_quicksave_status.hide()
        spectrogram_layout.addWidget(self.spectrogram_quicksave_status)
        self.analysis_tabs.addTab(spectrogram_tab, "Spectrogram")
        self.record_spectra = PushButton("Save / record…", self.acquisition_commands)
        self.record_spectra.setProperty("compact", True)
        self.record_spectra.setToolTip("Open manual spectrum archive saving and quantitative series recording.")
        self.record_spectra.clicked.connect(self._open_recording_setup)
        command_layout.addWidget(self.record_spectra)
        self.presentation_controls = self._build_presentation_controls(right_panel)
        self.compact_plot_settings = PushButton("Settings…", self.acquisition_commands)
        self.compact_plot_settings.setProperty("compact", True)
        self.compact_plot_settings.setAccessibleName("Correction, filters, instrument, recording and plot settings")
        self.compact_plot_settings.setToolTip("Open Correction, Filters, and Plot controls.")
        self.compact_plot_settings.hide()
        command_layout.addWidget(self.compact_plot_settings)
        self._presentation_popup_view = FlyoutViewBase(self)
        self._presentation_popup_layout = QVBoxLayout(self._presentation_popup_view)
        self._presentation_popup_layout.setContentsMargins(8, 8, 8, 8)
        self._compact_acquisition_actions = QWidget(self._presentation_popup_view)
        self._compact_acquisition_layout = QHBoxLayout(self._compact_acquisition_actions)
        self._compact_acquisition_layout.setContentsMargins(0, 0, 0, 0)
        self._presentation_popup_layout.addWidget(self._compact_acquisition_actions)
        self._presentation_popup = Flyout(self._presentation_popup_view, self, isDeleteOnClose=False)
        self._presentation_popup.hide()
        self._presentation_in_popup = False
        self._control_height_timer = QTimer(self)
        self._control_height_timer.setSingleShot(True)
        self._control_height_timer.timeout.connect(self._update_control_card_heights)
        for card in (self.acquisition_commands, self.correction_controls, self.signal_analysis_card, self.presentation_controls):
            card.installEventFilter(self)
        self.compact_plot_settings.clicked.connect(self._open_compact_plot_settings)
        self.spectrum_ranges = PlotRangeController(self.spectrum_plot.plot.getViewBox(), self, fit=self.spectrum_plot.auto_range)
        self.spectrogram_ranges = PlotRangeController(self.spectrogram_plot.plot.getViewBox(), self,
                                                     unit="s", fit=self.spectrogram_plot.reset_view)
        self.spectrum_plot.toolbar_buttons[0].clicked.connect(self.spectrum_ranges.fit)
        self._scale_dialog = None
        right_layout.addWidget(self.correction_controls)
        right_layout.addWidget(self.signal_analysis_card)
        right_layout.addWidget(self.presentation_controls)
        right_layout.addWidget(self.analysis_tabs, 1)
        self.analysis_tabs.currentChanged.connect(self._analysis_tab_changed)
        self.control_scroll = ScrollArea()
        self.control_scroll.setObjectName("anritsuControlScroll")
        self.control_scroll.setProperty("stationSurface", "page")
        self.control_scroll.viewport().setProperty("stationSurface", "page")
        self.control_scroll.setWidgetResizable(True)
        self.control_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.control_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.control_scroll.setWidget(left_panel)
        self.control_scroll.setMinimumWidth(min(360, max(320, left_panel.minimumSizeHint().width() + 12)))
        self.workspace_splitter.addWidget(self.control_scroll)
        self.workspace_splitter.addWidget(right_panel)
        self.workspace_splitter.setCollapsible(0, False)
        self.workspace_splitter.setStretchFactor(0, 0)
        self.workspace_splitter.setStretchFactor(1, 1)
        self.workspace_splitter.setSizes([380, 1100])
        self.control_scroll.hide()
        self.toggle_acquisition_controls.toggled.connect(self._toggle_acquisition_panel)
        self._workspace_compact: bool | None = None
        self._short_workspace: bool | None = None
        self.mode_tabs = FluentTabView(self)
        self.mode_tabs.setObjectName("anritsuModeTabs")
        self.mode_tabs.stack.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.mode_tabs.setProperty("stationSurface", "page")
        spectrum_tab = QWidget()
        spectrum_tab.setProperty("stationSurface", "page")
        spectrum_tab_layout = QVBoxLayout(spectrum_tab)
        spectrum_tab_layout.setContentsMargins(0, 0, 0, 0)
        spectrum_tab_layout.addWidget(self.workspace_splitter)
        self.mode_tabs.addTab(spectrum_tab, "Spectrum analyzer")
        self.signal_generator_tab = self._build_signal_generator_tab()
        self.signal_generator_tab_index = self.mode_tabs.addTab(
            self.signal_generator_tab, "Signal generator"
        )
        self.mode_tabs.setTabVisible(self.signal_generator_tab_index, False)
        self.mode_tabs.navigation.hide()
        self.mode_tabs.currentChanged.connect(
            lambda index: self.acquisition_commands.setVisible(index == 0)
        )
        layout.addWidget(self.mode_tabs, 1)
        self.read_configuration.clicked.connect(self.read_configuration_from_instrument)
        self.read_and_save_configuration.clicked.connect(
            self.read_and_save_configuration_from_instrument
        )
        self.configure_button.clicked.connect(self.configure)
        self.single.clicked.connect(self.read_once)
        self.live.clicked.connect(self.toggle_live)
        self.refresh.valueChanged.connect(self._on_refresh_interval_changed)
        self.abort_button.clicked.connect(self._abort_spectrum_acquisition)
        self.acquire_average.clicked.connect(self.start_averaging)
        self.cancel_average.clicked.connect(self.cancel_averaging)
        self.clear_all_spectra_button.clicked.connect(
            lambda: self.clear_all_spectra(confirm=True)
        )
        self.clear_spectra_plot_button.clicked.connect(
            lambda: self.clear_all_spectra(confirm=True)
        )
        self.reference_operation.currentIndexChanged.connect(
            self._reference_operation_changed
        )
        for checkbox in (
            self.show_raw,
            self.show_average,
            self.show_reference,
            self.show_processed,
            self.show_analysis,
        ):
            checkbox.toggled.connect(
                lambda checked, cb=checkbox: self._on_trace_checkbox_toggled(cb, checked)
            )
        self.configure_analysis.clicked.connect(self._open_analysis_settings)
        self.spectrogram_source.currentIndexChanged.connect(
            self._spectrogram_source_changed
        )
        self.spectrogram_window_span.currentIndexChanged.connect(
            self._spectrogram_preset_window_changed
        )
        self.spectrogram_reset_view.clicked.connect(self.spectrogram_plot.reset_view)
        self.spectrogram_reset_view.clicked.connect(self.spectrogram_ranges.fit)
        self.open_spectrogram_window.clicked.connect(
            self._open_spectrogram_window
        )
        self.open_floating_spectrum.clicked.connect(self._open_spectrum_window)
        for checkbox in self.cleanup_filters.values():
            checkbox.toggled.connect(self._signal_analysis_controls_changed)
        self.correction_controls.power_average.currentIndexChanged.connect(self._power_average_changed)
        self.correction_controls.background_tools.clicked.connect(self._open_processing_quality)
        self.overlay_analysis_source.toggled.connect(self._display_controls_changed)
        self.analysis_source.currentIndexChanged.connect(
            self._analysis_source_changed
        )
        self.auto_peak_detection.toggled.connect(
            self._signal_analysis_controls_changed
        )
        self.highlight_peaks.toggled.connect(self._sync_peak_markers)
        self.analyze_peaks.clicked.connect(
            lambda: self._analyze_current_spectrum(force=True)
        )
        self.open_peak_table.clicked.connect(self._open_peak_table)
        self.spectrum_plot.peak_selected.connect(self._plot_peak_selected)
        controller.result.connect(self._result)
        controller.error.connect(self._error)
        controller.state_changed.connect(self._device_state_changed)
        help_items = {
            self.read_configuration: "Read Start, Stop, Reference level, and Points from the connected analyzer. This sends query commands only and never changes the instrument or configured safety limits.",
            self.read_and_save_configuration: "Read the current basic and advanced Spectrum settings using query commands, preview them, then save them as settings.yml defaults. No instrument setting or safety limit is changed.",
            self.single: "Start one fresh, qualified Anritsu sweep, wait for completion, then read TRAC1. It does not change spectrum settings or enable RF output.",
            self.average_count: "Number of complete spectra to average. 200 is common in the Thatec workflow. Averaging is performed in linear mW, not directly in dBm.",
            self.acquire_average: "Acquire N individual sweeps with instrument averaging off, then average power in linear mW.",
            self.cancel_average: "Stop temporal averaging. Already collected temporary frames are discarded; completed raw/reference data are unchanged.",
            self.clear_all_spectra_button: "Clear all captured in-memory spectra, temporal average, reference spectrum, and display curves to start a fresh acquisition. Saved HDF5 files on disk are not affected.",
            self.clear_spectra_plot_button: "Clear all in-memory traces, reference spectrum, and display plots to start from scratch. Saved HDF5 files on disk are not affected.",
            self.reference_operation: "Choose point-wise reference mathematics. Difference in dB equals a power ratio expressed logarithmically; linear operations first convert dBm to mW.",
            self.analysis_source: "Select the currently displayed Raw, Averaged, Reference, or Processed trace used by live analysis.",
            self.show_raw: "Show the latest untouched trace returned by Anritsu.",
            self.show_average: "Show the application-side linear-power average.",
            self.show_reference: "Overlay the captured reference spectrum.",
            self.show_processed: "Show the selected reference operation result. Non-dBm results use their own Y-axis unit and hide incompatible overlays.",
            self.show_analysis: "Show the background signal cleanup/analysis trace derived from the selected source.",
            self.configure_analysis: "Configure Narrow peaks, EMI lines and Denoise. Changes apply immediately.",
        }
        for widget, description in help_items.items():
            widget.setToolTip(description)
            widget.setToolTipDuration(25_000)
        self._configure_tab_order()
        self._apply_page_state()
        self._update_correction_summary()
        self.analysis_summary.hide()
        self._analysis_parameters_applied(self._analysis_parameters)

    def _configure_tab_order(self) -> None:
        """Define deterministic left-to-right, top-to-bottom keyboard focus order."""
        chain: list[QWidget] = [
            self.quick_controls_button,
            self.live,
            self.single,
            self.abort_button,
            self.toggle_acquisition_controls,
            self.record_spectra,
            self.advanced_spectrum_button,
            self.hardware_info_button,
            self.frequency_representation,
            self.start,
            self.stop,
            self.reference,
            self.points,
            self.rbw_mode,
            self.rbw,
            self.vbw_auto,
            self.vbw_mode,
            self.vbw,
            self.sweep_timing_button,
            self.refresh,
            self.read_configuration,
            self.read_and_save_configuration,
            self.configure_button,
            self.average_count,
            self.acquire_average,
            self.cancel_average,
            self.correction_controls.power_average,
            self.correction_controls.live_average,
            self.correction_controls.show_live_frame,
            self.correction_controls.stripes.toggle,
            self.correction_controls.stripes.settings,
            self.correction_controls.background,
            self.correction_controls.configure_background,
            self.correction_controls.reference,
            self.correction_controls.configure_reference,
            self.correction_controls.background_tools,
            self.cleanup_filters["narrow_reject"],
            self.cleanup_filters["emi_reject"],
            self.cleanup_filters["denoise"],
            self.configure_analysis,
            self.quick_curves["raw"],
            self.quick_curves["background"],
            self.quick_curves["reference"],
            self.quick_power_unit,
            self.auto_peak_detection,
            self.highlight_peaks,
            self.show_absolute,
            self.overlay_analysis_source,
            self.peak_count,
            self.peak_settings,
            self.open_peak_table,
            self.plot_scales,
            self.toggle_analysis_details,
            self.open_floating_spectrum,
            *self.spectrum_plot.toolbar_buttons,
        ]
        for first, second in pairwise(chain):
            QWidget.setTabOrder(first, second)

    def _has_visible_topmost_floating_window(
        self, *, exclude: QWidget | None = None
    ) -> bool:
        candidates: tuple[QWidget | None, ...] = (
            self._spectrum_window,
            self._spectrogram_window,
            self._peak_tracking_window,
            *tuple(self._additional_peak_trackers),
        )
        for candidate in candidates:
            if candidate is None or candidate is exclude:
                continue
            try:
                if (
                    candidate.isVisible()
                    and not candidate.isMinimized()
                    and bool(candidate.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
                ):
                    return True
            except RuntimeError:
                continue
        return False

    def _present_floating_window(
        self, window: QWidget, *, sync_topmost: bool = False
    ) -> None:
        """Show, unminimize, and focus an independent floating window cleanly."""
        host = self.window()
        if host is not None and not host.windowIcon().isNull() and window.windowIcon().isNull():
            window.setWindowIcon(host.windowIcon())
        current_topmost = bool(window.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        if sync_topmost:
            want_topmost = self._has_visible_topmost_floating_window(exclude=window) or bool(
                getattr(window, "_user_pinned_topmost", False)
            )
            setter = getattr(window, "set_stay_on_top", None)
            if callable(setter):
                setter(want_topmost)
            elif current_topmost != want_topmost:
                window.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, want_topmost)
            final_topmost = want_topmost
        else:
            final_topmost = current_topmost
        if window.isMinimized():
            window.showNormal()
        elif not window.isVisible():
            window.show()
        _ensure_win32_taskbar_window(window)
        _apply_win32_topmost(window, topmost=final_topmost)
        window.raise_()
        window.activateWindow()

    def _ensure_correction_workspace(self) -> SpectrumCorrectionWorkspace:
        if self._correction_workspace is not None:
            return self._correction_workspace
        workspace = SpectrumCorrectionWorkspace(
            self._station_settings,
            single_sweep_available=self._single_sweep_configured,
            parent=self,
        )
        workspace.set_simulation_mode(self._manual_simulation)
        directory = getattr(self, "_manual_sample_directory", None)
        if directory is not None:
            workspace.set_measurement_directory(directory / "baselines")
        workspace.request_device.connect(self._request_correction_device)
        workspace.busy_changed.connect(self._correction_busy_changed)
        workspace.status_changed.connect(self.status.emit)
        workspace.display_changed.connect(self._background_display_changed)
        workspace.availability_changed.connect(self._shared_background_changed)
        workspace.interference_mode.currentIndexChanged.connect(self._preview_model_changed)
        self._correction_workspace = workspace
        idle = self._page_state in {AnritsuPageState.IDLE, AnritsuPageState.ERROR} and not self._execution_controlled
        connected = self._page_state != AnritsuPageState.DISCONNECTED
        workspace.set_available(idle and connected, device_idn=self._device_idn)
        return workspace

    def _ensure_advanced_dialog(self) -> StationDialog:
        if self._advanced_dialog_instance is not None:
            return self._advanced_dialog_instance
        dialog = self._build_advanced_spectrum_dialog()
        self._advanced_dialog_instance = dialog
        self.__dict__["_advanced_dialog"] = dialog
        if self._hardware_options:
            self.advanced_configuration_panel.set_hardware_options(self._hardware_options)
        self.advanced_preamplifier.setEnabled(
            bool(ANRITSU_PREAMPLIFIER_OPTIONS.intersection(self._hardware_options))
        )
        if self._last_advanced_configuration is not None:
            self.advanced_configuration_panel.load_snapshot(self._last_advanced_configuration)
        self._update_advanced_availability()
        return dialog

    def _ensure_sweep_timing_dialog(self) -> SweepTimingDialog:
        if self._sweep_timing_dialog_instance is not None:
            return self._sweep_timing_dialog_instance
        dialog = SweepTimingDialog(None)
        _configure_floating_window(dialog, self, stay_on_top=False)
        dialog.read_requested.connect(self._read_sweep_timing)
        dialog.apply_requested.connect(self._configure_sweep_timing)
        self._sweep_timing_dialog_instance = dialog
        self.__dict__["_sweep_timing_dialog"] = dialog
        self._apply_page_state()
        return dialog

    def _ensure_reference_dialog(self) -> StationDialog:
        if self._reference_dialog_instance is not None:
            return self._reference_dialog_instance
        dialog = self._create_workflow_dialog("Configure reference", "spectrumReferenceDialog")
        self._reference_dialog_instance = dialog
        self.__dict__["reference_dialog"] = dialog
        reference_surface = dialog.use_modal_shell_content().surface
        reference_layout = dialog.modal_content_layout(spacing=10)
        reference_layout.addWidget(StrongBodyLabel("Reference spectrum", reference_surface))
        reference_hint = CaptionLabel(
            "Use a completed trace, acquire a new reference or load an HDF5 reference. Choose the operation below.",
            reference_surface,
        )
        reference_hint.setWordWrap(True)
        reference_layout.addWidget(reference_hint)
        self.reference_status = CaptionLabel("No reference", reference_surface)
        self.reference_status.setWordWrap(True)
        reference_layout.addWidget(self.reference_status)
        self.acquire_single_reference = PushButton("Acquire reference once", reference_surface)
        self.acquire_single_reference.setAccessibleName("Acquire reference once")
        operation_row = QHBoxLayout()
        operation_row.addWidget(BodyLabel("Operation", reference_surface))
        self.reference_operation.setParent(reference_surface)
        self.reference_operation.setMinimumWidth(194)
        self.reference_operation.setMaximumWidth(16777215)
        self.reference_operation.show()
        operation_row.addWidget(self.reference_operation, 1)
        operation_row.addStretch(1)
        reference_layout.addLayout(operation_row)
        self.use_current_reference = PushButton("Use current trace", reference_surface)
        self.capture_reference = PrimaryPushButton("Acquire averaged reference", reference_surface)
        self.clear_reference = PushButton("Clear reference", reference_surface)
        self.load_reference = PushButton("Load reference…", reference_surface)
        self.save_reference = PushButton("Save reference…", reference_surface)
        for button in (
            self.acquire_single_reference,
            self.use_current_reference,
            self.capture_reference,
            self.clear_reference,
            self.load_reference,
            self.save_reference,
        ):
            button.setProperty("compact", True)
        self.use_current_reference.setEnabled(False)
        self.clear_reference.setEnabled(False)
        reference_actions = QWidget(reference_surface)
        reference_flow = FlowLayout(reference_actions, needAni=False, isTight=True)
        reference_flow.setContentsMargins(0, 0, 0, 0)
        reference_flow.setHorizontalSpacing(8)
        reference_flow.setVerticalSpacing(8)
        for control in (
            self.use_current_reference,
            self.acquire_single_reference,
            self.load_reference,
            self.save_reference,
            self.clear_reference,
        ):
            reference_flow.addWidget(control)
        reference_layout.addWidget(reference_actions)
        reference_average = QHBoxLayout()
        self.reference_average_target = AveragingTargetControls(
            reference_surface,
            initial_frames=self.average_count.value(),
            allow_instrument=self._single_sweep_configured,
        )
        self.reference_average_target.setToolTip(
            "PyLab collects new Live frames. Anritsu returns a single averaged trace for the group."
        )
        self.reference_average_count = self.reference_average_target.frames
        self.reference_average_count.setAccessibleName("Reference averaging sweep count")
        reference_average.addWidget(self.reference_average_target, 1)
        reference_average.addWidget(self.capture_reference)
        reference_layout.addLayout(reference_average)
        self.reference_average_status = CaptionLabel("No reference averaging in progress.", reference_surface)
        reference_layout.addWidget(self.reference_average_status)
        self.reference_average_progress = ProgressBar(reference_surface, useAni=False)
        self.reference_average_progress.hide()
        reference_layout.addWidget(self.reference_average_progress)
        self.reference_cancel_average = PushButton("Cancel reference averaging", reference_surface)
        self.reference_cancel_average.clicked.connect(self.cancel_averaging)
        reference_layout.addWidget(self.reference_cancel_average)
        reference_layout.addStretch(1)
        footer = QHBoxLayout()
        footer.addStretch(1)
        reference_close = PushButton("Done", reference_surface)
        reference_close.clicked.connect(dialog.accept)
        footer.addWidget(reference_close)
        reference_layout.addLayout(footer)
        dialog.finished.connect(self._reference_setup_closed)
        self.acquire_single_reference.clicked.connect(self.acquire_reference_once)
        self.use_current_reference.clicked.connect(self.capture_current_reference)
        self.capture_reference.clicked.connect(self.start_reference_averaging)
        self.clear_reference.clicked.connect(self.remove_reference)
        self.load_reference.clicked.connect(self.load_reference_file)
        self.save_reference.clicked.connect(self.save_reference_file)
        for widget, description in (
            (self.acquire_single_reference, "Passively fetch one new TRAC1 frame and store that completed frame as the reference. No analyzer setting is changed."),
            (self.use_current_reference, "Use the latest already acquired trace as the reference without sending a VISA command."),
            (self.capture_reference, "Average N distinct, unaveraged Trace A frames from continuous acquisition."),
            (self.clear_reference, "Remove the in-memory reference and all derived display results. It does not delete raw measurements from HDF5."),
            (self.load_reference, "Load a Lab Control reference HDF5 artifact. The current analyzer is not queried or configured."),
            (self.save_reference, "Save the complete reference trace and provenance as a thaTEC/PyThat-compatible HDF5 artifact."),
        ):
            widget.setToolTip(description)
            widget.setToolTipDuration(25_000)
        self._update_reference_status()
        self._apply_page_state()
        return dialog

    def _ensure_live_average_dialog(self) -> StationDialog:
        if self._live_average_dialog_instance is not None:
            return self._live_average_dialog_instance
        dialog = self._create_workflow_dialog("Live spectrum average", "liveSpectrumAverageDialog")
        dialog.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        dialog.setModal(False)
        self._live_average_dialog_instance = dialog
        self.__dict__["live_average_dialog"] = dialog
        live_surface = dialog.use_modal_shell_content().surface
        live_average_layout = dialog.modal_content_layout(spacing=10)
        live_average_layout.addWidget(StrongBodyLabel("Averaging source", live_surface))
        explanation = CaptionLabel(
            "PyLab updates a rolling power average with each Live frame. Anritsu returns one power average "
            "per block. Anritsu time targets use its nominal sweep time.",
            live_surface,
        )
        explanation.setWordWrap(True)
        live_average_layout.addWidget(explanation)
        self.live_average_target = AveragingTargetControls(
            live_surface,
            initial_frames=self.average_count.value(),
            allow_instrument=self._single_sweep_configured,
        )
        self.live_average_target.backend.currentIndexChanged.connect(self._apply_page_state)
        live_average_layout.addWidget(self.live_average_target)
        self.live_average_status = CaptionLabel(self._live_average_status_text, live_surface)
        self.live_average_status.setWordWrap(True)
        live_average_layout.addWidget(self.live_average_status)
        live_average_actions = QHBoxLayout()
        live_average_actions.addStretch(1)
        self.cancel_live_average = PushButton("Stop average", live_surface)
        self.start_live_average = PrimaryPushButton("Start average", live_surface)
        live_average_actions.addWidget(self.cancel_live_average)
        live_average_actions.addWidget(self.start_live_average)
        live_average_layout.addLayout(live_average_actions)
        self.start_live_average.clicked.connect(self._start_rolling_average)
        self.cancel_live_average.clicked.connect(lambda: self._stop_rolling_average())
        self._apply_page_state()
        return dialog

    def _ensure_stripe_dialog(self) -> StationDialog:
        if self._stripe_dialog_instance is not None:
            return self._stripe_dialog_instance
        dialog = self._create_workflow_dialog("Live stripe correction", "liveStripeCorrectionDialog")
        dialog.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self._stripe_dialog_instance = dialog
        self.__dict__["stripe_dialog"] = dialog
        stripe_surface = dialog.use_modal_shell_content().surface
        self.stripe_controls = StripeCorrectionControls(stripe_surface)
        dialog.modal_content_layout(spacing=10).addWidget(self.stripe_controls)
        self.stripe_controls.apply.clicked.connect(self._apply_stripe_settings)
        self.stripe_controls.disable.clicked.connect(self._disable_stripe_correction)
        self.stripe_controls.view.currentIndexChanged.connect(self._stripe_view_changed)
        self.stripe_controls.background_setup.clicked.connect(self._open_stripe_background_setup)
        self._apply_page_state()
        return dialog

    def _ensure_recording_dialog(self) -> StationDialog:
        if self._recording_dialog_instance is not None:
            return self._recording_dialog_instance
        workspace = self._ensure_correction_workspace()
        dialog = self._create_workflow_dialog("Save and record spectra", "spectrumRecordingDialog")
        self._recording_dialog_instance = dialog
        self.__dict__["recording_dialog"] = dialog
        recording_surface = dialog.use_modal_shell_content().surface
        recording_layout = dialog.modal_content_layout(spacing=10)
        recording_tabs = FluentTabView(recording_surface)
        self.recording_tabs = recording_tabs
        save_scroll = ScrollArea(recording_tabs)
        save_scroll.setWidgetResizable(True)
        save_scroll.setFrameShape(QFrame.Shape.NoFrame)
        save_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        save_scroll.viewport().setAutoFillBackground(False)
        self.manual_save_card = CardWidget(save_scroll)
        self.manual_save_card.setObjectName("anritsuManualSaveCard")
        self.manual_save_card.setProperty("stationSurface", "card")
        manual_layout = QVBoxLayout(self.manual_save_card)
        manual_layout.setContentsMargins(18, 14, 18, 14)
        manual_layout.setSpacing(7)
        manual_title = StrongBodyLabel("Manual spectrum archive")
        manual_title.setObjectName("sectionTitle")
        manual_layout.addWidget(manual_title)
        manual_hint = CaptionLabel(
            "Save the completed trace visible above. The archive can collect several "
            "spectra and selected last-confirmed device values without another hardware query."
        )
        manual_hint.setObjectName("muted")
        manual_hint.setWordWrap(True)
        manual_layout.addWidget(manual_hint)
        self.manual_save_status = BodyLabel(self._manual_save_status_text)
        self.manual_save_status.setObjectName("anritsuManualSaveStatus")
        self.manual_save_status.setWordWrap(True)
        manual_layout.addWidget(self.manual_save_status)
        self.manual_save_target = CaptionLabel(self._manual_save_target_text)
        self.manual_save_target.setObjectName("muted")
        self.manual_save_target.setWordWrap(True)
        manual_layout.addWidget(self.manual_save_target)
        manual_buttons = QVBoxLayout()
        manual_buttons.setSpacing(6)
        self.configure_manual_spectrum = PushButton("Configure archive…")
        self.configure_manual_spectrum.setProperty("compact", True)
        self.save_manual_spectrum = PrimaryPushButton("Save current spectrum")
        self.save_manual_spectrum.setProperty("compact", True)
        self.close_manual_archive = PushButton("Close append session")
        self.close_manual_archive.setProperty("compact", True)
        self.close_manual_archive.setEnabled(False)
        self.open_transient_from_recording = PushButton("Record N-frame spectrogram && transient analysis…")
        self.open_transient_from_recording.setProperty("compact", True)
        self.open_transient_from_recording.clicked.connect(self._open_transient_spectrogram_dialog)
        manual_buttons.addWidget(self.configure_manual_spectrum)
        manual_buttons.addWidget(self.save_manual_spectrum)
        manual_buttons.addWidget(self.close_manual_archive)
        manual_buttons.addWidget(self.open_transient_from_recording)
        manual_layout.addLayout(manual_buttons)
        save_scroll.setWidget(self.manual_save_card)
        recording_tabs.addTab(save_scroll, "Save current spectrum")
        recording_tabs.addTab(workspace, "Record a series")
        recording_layout.addWidget(recording_tabs, 1)
        footer = QHBoxLayout()
        footer.addStretch(1)
        close_recording = PushButton("Close", recording_surface)
        close_recording.clicked.connect(dialog.accept)
        footer.addWidget(close_recording)
        recording_layout.addLayout(footer)
        self.configure_manual_spectrum.clicked.connect(self._show_manual_save_dialog)
        self.save_manual_spectrum.clicked.connect(self._save_configured_manual_spectrum)
        self.close_manual_archive.clicked.connect(self.close_manual_archive_session)
        for widget, description in (
            (self.configure_manual_spectrum, "Choose the manual archive destination, file policy, trace variant and confirmed metadata. This does not create a file or query the instrument."),
            (self.save_manual_spectrum, "Save the latest completed spectrum using the accepted manual archive configuration. This does not open the configuration dialog or query the instrument."),
            (self.close_manual_archive, "Close the current append session as a valid resumable HDF5 file. It does not delete data."),
        ):
            widget.setToolTip(description)
            widget.setToolTipDuration(25_000)
        self._update_manual_save_controls()
        return dialog

    def _create_workflow_dialog(self, title: str, name: str) -> StationDialog:
        # FramelessDialog creates its native window immediately. This page is
        # still standalone here; embedding it later destroys its old HWND and
        # Windows destroys dialogs owned by that HWND as well. Qt then keeps
        # a stale window ID despite reporting the dialog as visible. Give these
        # eager dialogs their real owner when opened, after shell insertion.
        dialog = StationDialog(resizable=True)
        self.destroyed.connect(dialog.deleteLater)
        dialog.setWindowTitle(title)
        dialog.setObjectName(name)
        dialog.resize(760, 600)
        return dialog

    def _build_presentation_controls(self, parent: QWidget) -> CardWidget:
        card = CardWidget(parent)
        card.setObjectName("spectrumPresentationControls")
        card.setProperty("stationSurface", "card")
        flow = FlowLayout(card, needAni=False, isTight=True)
        flow.setContentsMargins(10, 4, 10, 4)
        flow.setHorizontalSpacing(6)
        flow.setVerticalSpacing(4)
        flow.addWidget(StrongBodyLabel("Plot", card))
        flow.addWidget(self.auto_peak_detection)
        self.highlight_peaks.setText("Markers")
        self.show_absolute = CheckBox("Abs", card)
        self.show_absolute.setAccessibleName("Show absolute spectrum difference")
        self.show_absolute.setToolTip("Show the magnitude of the signed spectrum difference.")
        self.show_absolute.setEnabled(False)
        self.show_absolute.toggled.connect(self._absolute_view_changed)
        self._peak_marker_title = BodyLabel("Max", card)
        self._peak_marker_title.setToolTip("Maximum detected peak count.")
        self.peak_count = SpinBox(card)
        self.peak_count.setRange(1, 100)
        self.peak_count.setValue(self._analysis_parameters.peak_max_count)
        self.peak_count.setFixedWidth(96)
        self.peak_count.setAccessibleName("Maximum detected peak count")
        self.peak_count.setToolTip("Maximum number of detected peaks to highlight and list.")
        self.peak_count.valueChanged.connect(
            lambda value: self._analysis_parameters_applied(replace(self._analysis_parameters, peak_max_count=value)))
        self.peak_settings = TransparentPushButton("Peak settings…", card)
        self.peak_settings.setToolTip("Configure peak polarity, width, prominence, distance, and shape fitting.")
        self.peak_settings.clicked.connect(lambda: self._open_analysis_settings(focus_peaks=True))
        self.open_peak_table.setText("Peak table…")
        self.plot_scales = PushButton("Axes…", card)
        self.plot_scales.setAccessibleName("Set horizontal and vertical plot limits")
        self.plot_scales.setToolTip("Set explicit horizontal and vertical axis ranges.")
        self.plot_scales.clicked.connect(self._open_plot_scales)
        self.toggle_analysis_details.setText("View options…")
        for widget in (self.highlight_peaks, self.show_absolute, self.overlay_analysis_source,
                       self._peak_marker_title, self.peak_count, self.peak_settings,
                       self.open_peak_table, self.plot_scales, self.toggle_analysis_details):
            flow.addWidget(widget)
        return card

    def _show_workflow_dialog(self, dialog: StationDialog) -> None:
        if self._presentation_popup.isVisible():
            # Close the Qt Popup before activating another top-level window.
            # Otherwise its mouse grab/focus can hide the newly opened dialog.
            self._presentation_popup.hide()
            QTimer.singleShot(0, lambda: self._show_workflow_dialog(dialog))
            return
        host = self.window()
        flags = dialog.windowFlags()
        if self._has_visible_topmost_floating_window(exclude=dialog):
            flags |= Qt.WindowType.WindowStaysOnTopHint
        # Keep native ownership for modal/workflow dialogs (e.g. reference &
        # recording dialogs verified by native-owner regressions).
        if dialog.parentWidget() is not host or dialog.windowFlags() != flags:
            dialog.setParent(host, flags)
        if dialog is self._reference_dialog_instance:
            preferred = (720, 540)
        elif dialog is self._recording_dialog_instance:
            preferred = (1000, 700)
        elif dialog is self._stripe_dialog_instance:
            preferred = (650, 455)
        else:
            preferred = (620, 340)
        if dialog.isMinimized():
            dialog.showNormal()
        anchor: QWidget = host
        active_window = QApplication.activeWindow()
        if active_window in {self._spectrum_window, self._spectrogram_window} and active_window is not None:
            anchor = active_window
        dialog.resize(min(preferred[0], max(420, self.window().width() - 60)),
                      min(preferred[1], max(340, self.window().height() - 80)))
        screen = anchor.screen() or host.screen()
        if screen is not None:
            available = screen.availableGeometry()
            target = anchor.frameGeometry().center() - dialog.rect().center()
            dialog.move(
                max(available.left(), min(target.x(), available.right() - dialog.width() + 1)),
                max(available.top(), min(target.y(), available.bottom() - dialog.height() + 1)),
            )
        if dialog.windowHandle() is not None and host.windowHandle() is not None:
            dialog.windowHandle().setTransientParent(host.windowHandle())
        dialog.show()
        _apply_win32_topmost(
            dialog,
            topmost=bool(dialog.windowFlags() & Qt.WindowType.WindowStaysOnTopHint),
        )
        dialog.raise_()
        dialog.activateWindow()
        if dialog is self._reference_dialog_instance:
            self.status.emit("Anritsu: reference configuration window opened")

    def _open_recording_setup(self) -> None:
        self._show_workflow_dialog(self.recording_dialog)

    def _open_live_average_setup(self) -> None:
        self._apply_page_state()
        self._show_workflow_dialog(self.live_average_dialog)

    def _open_stripe_setup(self) -> None:
        self._apply_page_state()
        self._show_workflow_dialog(self.stripe_dialog)

    def _open_stripe_background_setup(self) -> None:
        self.stripe_dialog.hide()
        self._open_background_setup(for_stripes=True)

    def _apply_stripe_settings(self) -> None:
        try:
            settings = self.stripe_controls.settings()
        except ValueError as exc:
            self.stripe_controls.error.setText(str(exc))
            self.stripe_controls.error.show()
            return
        self.stripe_controls.error.hide()
        self._stripe_settings = settings
        self._stripe_template = None
        self._set_stripes_enabled(True)

    def _disable_stripe_correction(self) -> None:
        self._set_stripes_enabled(False)

    def _set_stripes_enabled(self, enabled: bool) -> None:
        if enabled and self._execution_controlled:
            self._sync_stripe_switches()
            return
        controls = self.stripe_controls
        if enabled and not self._stripe_enabled:
            with QSignalBlocker(controls.view):
                controls.view.setCurrentIndex(controls.view.findData("corrected"))
        self._stripe_enabled = enabled
        controls.disable.setEnabled(enabled)
        if not enabled:
            controls.error.hide()
            controls.status.setText("Stripe correction is off.")
            controls.set_detected_bands(())
        self._sync_stripe_switches()
        self._refresh_stripe_view()
        profile = self.correction_workspace._profile
        if (enabled and controls.background_setup.isEnabled()
                and (profile is None or self.correction_workspace._context is None
                     or (isinstance(self._stripe_settings, AutomaticStripeSettings)
                         and getattr(profile, "averaging_source", "pc") == "instrument"))):
            self._open_stripe_background_setup()

    def _sync_stripe_switches(self) -> None:
        buttons = [self.correction_controls.stripes]
        if self._spectrum_window is not None:
            buttons.append(self._spectrum_window.stripes)
        for button in buttons:
            button.toggle.setEnabled(not self._execution_controlled)
            if button.toggle.isChecked() != self._stripe_enabled:
                with QSignalBlocker(button.toggle):
                    button.toggle.setChecked(self._stripe_enabled)

    def _stripe_view_changed(self) -> None:
        if self._stripe_enabled:
            self._refresh_stripe_view()

    def _refresh_stripe_view(self) -> None:
        self._invalidate_analysis_results()
        self._display_revision += 1
        self._refresh_spectrum_display(auto_range=True)
        self._update_correction_summary()
        if self._preview_input_trace is not None:
            self._update_signal_analysis(self._preview_input_trace, allow_fast_path=False)

    def _open_reference_setup(self) -> None:
        self.status.emit("Anritsu: opening reference configuration")
        try:
            self._show_workflow_dialog(self.reference_dialog)
        except (RuntimeError, ValueError, TypeError) as exc:
            message = f"Could not open reference configuration: {exc}"
            self.status.emit(message)
            self.banner.show_message(message, severity="error")

    def _reference_setup_closed(self, _result: int) -> None:
        if self._pending_correction == "reference":
            self._pending_correction = None
        self._update_correction_summary()

    def _open_plot_scales(self) -> None:
        if self._scale_dialog is not None:
            self._scale_dialog.close()
        spectrogram = self.analysis_tabs.currentIndex() == 1
        controller = self.spectrogram_ranges if spectrogram else self.spectrum_ranges
        dialog = PlotScaleDialog(controller, self, spectrogram=spectrogram)
        self._scale_dialog = dialog
        dialog.finished.connect(self._plot_scales_closed)
        self._show_workflow_dialog(dialog)

    def _open_compact_plot_settings(self) -> None:
        self._presentation_popup_view.setFixedWidth(min(680, max(360, self.width() - 40)))
        popup = self._presentation_popup
        # The plot strip measures its wrapped rows using visible controls.
        popup.show()
        self._update_control_card_heights()
        self._presentation_popup_layout.activate()
        popup.adjustSize()
        button = self.compact_plot_settings
        popup.exec(button.mapToGlobal(QPoint(0, button.height())), FlyoutAnimationType.NONE)

    def _update_control_card_heights(self) -> None:
        """Reserve actual wrapped-row height instead of FlowLayout's one-row minimum."""
        if self.acquisition_commands.isVisible():
            hero_margins = self._hero_layout.contentsMargins()
            inner_width = max(1, self.hero_card.width() - hero_margins.left() - hero_margins.right())
            if self._compact_hero:
                cmd_width = inner_width
            else:
                status_w = self._hero_status_cluster.sizeHint().width() + self._hero_top_row.spacing()
                cmd_width = max(240, inner_width - status_w)
            cmd_layout = self.acquisition_commands.layout()
            cmd_height = cmd_layout.totalHeightForWidth(cmd_width)
            if cmd_height < 0:
                cmd_height = cmd_layout.sizeHint().height()
            cmd_height = max(cmd_height, cmd_layout.minimumSize().height())
            if self.acquisition_commands.minimumHeight() != cmd_height:
                self.acquisition_commands.setMinimumHeight(cmd_height)
        if self._presentation_in_popup:
            margins = self._presentation_popup_layout.contentsMargins()
            width = self._presentation_popup_view.width() - margins.left() - margins.right()
        else:
            parent = self._plot_controls_layout.parentWidget()
            margins = self._plot_controls_layout.contentsMargins()
            width = parent.width() - margins.left() - margins.right()
        for card in (self.correction_controls, self.signal_analysis_card, self.presentation_controls):
            layout = card.layout()
            height = layout.totalHeightForWidth(max(1, width))
            if height < 0:
                height = layout.sizeHint().height()
            height = max(height, layout.minimumSize().height())
            if card.minimumHeight() != height:
                card.setMinimumHeight(height)

    def eventFilter(self, watched, event) -> bool:
        if event.type() in {QEvent.Type.Resize, QEvent.Type.LayoutRequest, QEvent.Type.FontChange}:
            # Coalesce wrapping, font and visibility changes into one layout pass.
            self._control_height_timer.start(0)
        return super().eventFilter(watched, event)

    def _plot_scales_closed(self, _result: int) -> None:
        dialog, self._scale_dialog = self._scale_dialog, None
        if dialog is not None:
            dialog.deleteLater()

    def _reference_enabled_changed(self, enabled: bool) -> None:
        if self._changing_correction:
            return
        if enabled and self._reference_trace is None:
            self.correction_controls.reference.blockSignals(True)
            self.correction_controls.reference.setChecked(False)
            self.correction_controls.reference.blockSignals(False)
            self._pending_correction = "reference"
            self._open_reference_setup()
            self._update_correction_summary()
            return
        if enabled:
            self.cleanup_filters["background"].setChecked(False)
            if self.reference_operation.currentData() == "none":
                self.reference_operation.setCurrentIndex(self.reference_operation.findData(self._reference_operation_selection))
        else:
            self.reference_operation.setCurrentIndex(self.reference_operation.findData("none"))
        self._update_correction_summary()

    def _update_correction_summary(self) -> None:
        if self._pending_correction:
            text = f"Configure {self._pending_correction} to enable this correction."
        elif self.cleanup_filters["background"].isChecked():
            profile = self._correction_workspace_profile()
            problem = self._background_config_error or (
                self._spectrogram_filter_error if self.analysis_tabs.currentIndex() == 1 else self._analysis_error)
            active = (self._spectrogram_filter_outcome is not None and self._spectrogram_filter_outcome.unit == "W"
                      if self.analysis_tabs.currentIndex() == 1 else
                      self._cleanup_result is not None and "background" in self._cleanup_result.applied_modes)
            if problem:
                text = f"Background unavailable · {problem}"
            elif self._background_config_pending is not None:
                text = "Background pending · checking current analyzer settings…"
            elif profile is None:
                text = "Background unavailable · configure a matching background."
            else:
                text = (f"Background {'active' if active else 'configured'} · {profile.sweep_count} sweeps"
                        " · signed power [W]")
            if profile is not None and not profile.signal_free_qualified:
                text += " · unqualified background · display preview"
        elif self.reference_operation.currentData() != "none":
            reference = self._reference_spectrum
            if reference is None:
                detail = "reference unavailable"
            else:
                count_unit = "sweeps" if reference.instrument_average is not None else "frames"
                detail = f"{reference.average_count} {count_unit} · {reference.points} points"
            text = f"Reference · {self.reference_operation.currentText()} · {detail}"
        else:
            text = "No correction · power [dBm]" if self._instrument_average_preview else "No correction · raw spectrum [dBm]"
        live_average = self._live_average_active or self._instrument_average_preview
        if self._analysis_parameters.temporal_average_frames > 1 and not live_average:
            stats = self._preview_statistics
            count = stats.frame_count if stats is not None else 0
            text = f"Power average {count}/{self._analysis_parameters.temporal_average_frames} frames · {text}"
        if live_average:
            live_detail = self._live_average_status_text_value()
            if not self._instrument_average_preview:
                live_detail = f"PyLab Live average · {live_detail}"
            text = f"{live_detail} · {text}"
        model = self._correction_workspace_interference_model()
        if model is not None and self.cleanup_filters["background"].isChecked():
            text += " · static background mean" if live_average else f" · drift model {model.model_id}"
        stripes_visible = self._stripe_enabled and self.analysis_tabs.currentIndex() == 0
        if stripes_visible:
            text = self._stripe_status_text_value()
            if live_average:
                text += f" · {live_detail}"
        self.correction_controls.summary.setText(text)
        self.correction_controls.summary.setVisible(bool(self._pending_correction)
            or self.cleanup_filters["background"].isChecked() or self.reference_operation.currentData() != "none"
            or self._analysis_parameters.temporal_average_frames > 1 or live_average
            or stripes_visible)

    def _toggle_acquisition_panel(self, visible: bool) -> None:
        self.control_scroll.setVisible(visible)
        if visible:
            if self._workspace_compact:
                height = self.workspace_splitter.height()
                setup_height = min(240, max(160, round(height * 0.40)))
                sizes = [setup_height, max(180, height - setup_height)]
            else:
                width = self.workspace_splitter.width()
                setup_width = min(400, max(350, round(width * 0.34)))
                sizes = [setup_width, max(440, width - setup_width)]
            self.workspace_splitter.setSizes(sizes)
            self._control_height_timer.start(0)

    def _open_background_setup(self, *_args, for_stripes=False):
        if self._background_assistant is not None:
            self._background_assistant.show()
            self._background_assistant.raise_()
            return
        if not self.correction_controls.configure_background.isEnabled():
            return
        directory = Path(str(self._station_settings.storage.get("output_directory", "./measurements")))
        dialog = BackgroundCorrectionAssistant(
            self.correction_workspace, directory, self, record_available=self._can_collect_background(),
            for_stripes=for_stripes,
        )
        if for_stripes:
            dialog.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        dialog.resize(min(620, max(400, self.window().width() - 40)),
                      min(620, max(380, self.window().height() - 60)))
        self._background_assistant = dialog
        dialog.prepare_requested.connect(self._prepare_guided_background)
        if for_stripes:
            dialog.rejected.connect(self._stripe_background_cancelled)
        else:
            dialog.filter_ready.connect(self._guided_background_filter_ready)
        dialog.finished.connect(self._background_assistant_closed)
        dialog.show()
        if for_stripes:
            dialog.raise_()
            dialog.activateWindow()
        if not self._can_collect_background():
            dialog.background_source.setCurrentIndex(dialog.background_source.findData("load"))

    def _can_collect_background(self) -> bool:
        return (self._page_state in {AnritsuPageState.IDLE, AnritsuPageState.ERROR, AnritsuPageState.LIVE}
                and self._trace_supported and self._single_sweep_configured and not self._live_transition_pending)

    def _stripe_background_cancelled(self) -> None:
        workspace = self.correction_workspace
        if self._stripe_enabled and (workspace._profile is None or workspace._context is None):
            self._disable_stripe_correction()

    def _request_correction_device(self, operation, payload=None):
        self._controller.call(operation, payload)

    def _analysis_tab_changed(self, *_args):
        index = self.analysis_tabs.currentIndex()
        is_spectrum = index == 0
        for widget in (self.auto_peak_detection, self.highlight_peaks, self.show_absolute,
                       self._peak_marker_title, self.peak_count, self.peak_settings,
                       self.open_peak_table, self.open_floating_spectrum,
                       self.overlay_analysis_source, self.correction_controls.stripes,
                       self.show_live_frame, self.quick_comparison_group):
            widget.setVisible(is_spectrum)
        wide = is_spectrum and self.width() >= 1300
        self._wide_peak_count_visible = wide
        self._peak_marker_title.setVisible(wide)
        self.peak_count.setVisible(wide)
        if self._scale_dialog is not None:
            self._scale_dialog.close()
        if index == 1:
            self._refresh_spectrogram_display()
            self._update_correction_summary()
        elif index == 0:
            self._invalidate_analysis_results()
            self._refresh_spectrum_display()
            if self._preview_input_trace is not None:
                self._update_signal_analysis(self._preview_input_trace)
        self._control_height_timer.start(0)

    def _preview_page_active(self):
        # Unshown pages remain inspectable by local callers and tests. In the
        # visible application, inactive routes accumulate frames only.
        window = self.window()
        return not window.isVisible() or self.isVisibleTo(window)

    def _ordinary_preview_active(self):
        return ((self.analysis_tabs.currentIndex() == 0 and self._preview_page_active())
                or (self._spectrum_window is not None and self._spectrum_window.isVisible())
                or (self._peak_tracking_window is not None and self._peak_tracking_window.isVisible())
                or any(window.isVisible() for window in self._additional_peak_trackers))

    def _spectrogram_preview_active(self):
        return (
            (self.analysis_tabs.currentIndex() == 1 and self._preview_page_active())
            or (self._spectrogram_window is not None and self._spectrogram_window.isVisible())
            or (
                self._spectrum_window is not None
                and self._spectrum_window.isVisible()
                and self._spectrum_window.show_spectrogram.isChecked()
            )
        )

    def showEvent(self, event):
        super().showEvent(event)
        QTimer.singleShot(0, self, self._resume_visible_preview)

    def _resume_visible_preview(self):
        self._analysis_tab_changed()

    def _invalidate_spectrogram_filters(self):
        self._spectrogram_filter_invalidated = self._spectrogram_filter_generation
        self._spectrogram_filter_key = None
        self._spectrogram_filter_outcome = None
        self._spectrogram_filter_error = None

    def _filtered_spectrogram_matrix(self, source, window_s, *, raw_unprocessed=False):
        parameters = self._analysis_parameters
        if self._instrument_average_preview:
            parameters = replace(parameters, temporal_average_frames=1)
        snapshot = self._spectrogram_buffer.frame_snapshot(window_s, processing=not raw_unprocessed,
            warmup_frames=0 if raw_unprocessed else max(23, parameters.temporal_average_frames - 1))
        if snapshot is None:
            return None
        frequencies, timestamps, rows = snapshot
        modes = () if raw_unprocessed else tuple(mode for mode in self._selected_cleanup_modes() if source != "raw" or mode != "background")
        context, profile = None, None
        unit = "dBm"
        reference, operation = None, "none"
        if "background" in modes:
            context, profile = self._background_for_filter(frequencies)
        elif source == "current" and self.reference_operation.currentData() != "none":
            self._validate_display_reference(frequencies)
            reference = self._reference_trace.powers_dbm
            operation = str(self.reference_operation.currentData() or "none")
        model = (self._correction_workspace_interference_model()
                 if "background" in modes and not self._instrument_average_preview else None)
        cache_key = (source, modes, parameters, self._spectrogram_buffer.grid_id, window_s, raw_unprocessed,
                     self._spectrogram_buffer.configuration_generation,
                     profile.content_hash if profile is not None else None,
                     id(self._reference_trace) if reference is not None else None, operation,
                     model.content_hash if model is not None else None)
        request_key = (cache_key, timestamps)
        if request_key != self._spectrogram_filter_key:
            self._spectrogram_filter_key = request_key
            self._spectrogram_filter_error = None
            self._spectrogram_filter_generation += 1
            self._spectrogram_analysis_controller.submit(SpectrogramAnalysisRequest(
                self._spectrogram_filter_generation, frequencies, timestamps, rows, unit,
                modes, parameters, cache_key, profile, context, reference, operation, model,
                timestamps[-1] - window_s))
        outcome = self._spectrogram_filter_outcome
        if self._spectrogram_filter_error is not None:
            raise ValueError(self._spectrogram_filter_error)
        if outcome is None or outcome.cache_key != cache_key:
            return None
        elapsed = np.asarray(outcome.timestamps_s) - outcome.timestamps_s[-1]
        label = outcome.method
        if self._instrument_average_preview:
            label = "Anritsu average" if label == "Raw" else f"Anritsu average · {label}"
        return np.asarray(outcome.frequencies_hz), elapsed, outcome.matrix, outcome.unit, label

    def _spectrogram_filters_completed(self, outcome):
        if (not isinstance(outcome, SpectrogramAnalysisOutcome)
                or outcome.generation <= self._spectrogram_filter_invalidated
                or self._spectrogram_filter_key is None
                or outcome.cache_key != self._spectrogram_filter_key[0]):
            return
        self._spectrogram_filter_outcome = outcome
        self._preview_statistics = outcome.statistics
        self._spectrogram_filter_error = None
        self._refresh_spectrogram_display()
        self._update_correction_summary()

    def _spectrogram_filters_failed(self, generation, message):
        if generation <= self._spectrogram_filter_invalidated:
            return
        self._spectrogram_filter_outcome = None
        self._spectrogram_filter_error = message
        error_text = f"Filters unavailable: {message}"
        for plot, status_label in self._active_spectrogram_targets():
            plot.clear()
            status_label.setText(error_text)
        self._update_correction_summary()

    def _shared_background_changed(self):
        workspace = self.correction_workspace
        profile, context = workspace._profile, workspace._context
        key = (id(profile), context.context_id) if profile is not None and context is not None else None
        if key == self._shared_background_key:
            return
        self._shared_background_key = key
        self._stripe_template = None
        self._spectrogram_buffer.reset_processing()
        self._preview_statistics = None
        self._update_correction_summary()
        self._background_config_error = None
        self._background_config_snapshot = None
        self._invalidate_spectrogram_filters()
        if self._stripe_enabled or self.cleanup_filters["background"].isChecked():
            self._invalidate_analysis_results()
            self._refresh_spectrum_display()
            if self._preview_input_trace is not None:
                self._update_signal_analysis(self._preview_input_trace)
            self._refresh_spectrogram_display()

    def _background_for_filter(self, frequencies_hz):
        workspace = self.correction_workspace
        profile, context = workspace._profile, workspace._context
        if profile is None or context is None:
            raise ValueError("Record or load a background in Background setup.")
        if profile.context_id != context.context_id or not frequency_grids_match(frequencies_hz, context.frequencies_hz):
            raise ValueError("Background frequency grid or acquisition context differs.")
        maximum_age = self._station_settings.anritsu.spectrum_correction.processor_config().maximum_reference_age_s
        if maximum_age is not None and datetime.now(UTC).timestamp() - profile.completed_at_s > maximum_age:
            raise ValueError("Background is stale. Record a new background.")
        current_trace = self._preview_input_trace
        generation = current_trace.configuration_generation if current_trace is not None else None
        snapshot = self._background_config_snapshot
        if snapshot is None or snapshot.generation != generation:
            if self._execution_controlled:
                raise ValueError("Background preview verification is paused while the Run Engine owns acquisition.")
            if self._background_config_error is not None:
                raise ValueError(self._background_config_error)
            if self._background_config_pending is None:
                operation = f"read_background_filter_configuration:{uuid4().hex}"
                self._background_config_pending = (operation, generation)
                self._background_config_timer.start()
                self._controller.call(operation)
            raise ValueError("Checking analyzer settings for Background…")
        if snapshot.fingerprint != context.configuration_fingerprint:
            raise ValueError("Analyzer settings differ from the background. Record or load a matching background.")
        # Archives deliberately retain their original qualification evidence.
        # A matching readback verifies the current *preview* settings; it does
        # not qualify signal absence, independent samples or uncertainty.
        verified = self._background_preview_context
        if (verified is None or verified.context_id != context.context_id
                or verified.configuration_generation != generation):
            verified = replace(context, settings_verified=True,
                independent_sweeps_qualified=False,
                configuration_generation=generation if generation is not None else context.configuration_generation)
            self._background_preview_context = verified
        return verified, profile

    def _background_configuration_timed_out(self):
        pending = self._background_config_pending
        if pending is not None:
            self._error(pending[0], "Background configuration readback timed out.")

    def _background_configuration_received(self, operation, result):
        pending = self._background_config_pending
        if pending is None or operation != pending[0]:
            return
        self._background_config_timer.stop()
        self._background_config_pending = None
        try:
            full, advanced = result
            if not isinstance(full, AnritsuFullConfigurationReadback) or not isinstance(advanced, AdvancedSpectrumSnapshot):
                raise TypeError("Invalid analyzer configuration readback.")
            self._background_config_snapshot = _BackgroundReadback(
                pending[1], spectrum_configuration_fingerprint(full, advanced, self._device_idn), full.rbw_hz,
            )
            self._background_config_error = None
        except (TypeError, ValueError) as exc:
            self._background_config_error = str(exc)
        self._invalidate_analysis_results()
        self._invalidate_spectrogram_filters()
        self._refresh_spectrum_display()
        if self._preview_input_trace is not None:
            self._update_signal_analysis(self._preview_input_trace)
        self._refresh_spectrogram_display()

    def _revalidate_background_preview(self):
        if (self._analysis_controller._closed or self._correction_workspace_running()
                or self._preview_input_trace is None
                or (not self._stripe_enabled and not self.cleanup_filters["background"].isChecked())):
            return
        self._invalidate_analysis_results()
        self._refresh_spectrum_display()
        self._update_signal_analysis(self._preview_input_trace, allow_fast_path=False)
        self._refresh_spectrogram_display()

    def _prepare_guided_background(self):
        if self._timer.isActive():
            self.toggle_live()

    def _guided_background_filter_ready(self):
        self.analysis_tabs.setCurrentIndex(0)
        self._pending_correction = None
        if self.cleanup_filters["background"].isChecked():
            self._signal_analysis_controls_changed()
        else:
            self.cleanup_filters["background"].setChecked(True)
        message = "Background enabled. Restore your measurement operating point, then press Start Live."
        self.info.setText(message)
        self.status.emit(message)
        self._update_correction_summary()

    def _background_assistant_closed(self, _result):
        dialog, self._background_assistant = self._background_assistant, None
        if dialog is not None:
            dialog.deleteLater()
        if self._pending_correction == "background":
            self._pending_correction = None
        self._update_correction_summary()

    def _open_analysis_details(self) -> None:
        self.analysis_details.setFixedWidth(min(560, max(300, self.width() - 64)))
        self.analysis_details_flyout.adjustSize()
        target = self.toggle_analysis_details.mapToGlobal(QPoint(0, self.toggle_analysis_details.height()))
        window = self.window()
        bounds = window.rect().translated(window.mapToGlobal(QPoint(0, 0)))
        popup = self.analysis_details_flyout
        target.setX(max(bounds.left(), min(target.x(), bounds.right() - popup.width())))
        target.setY(max(bounds.top(), min(target.y(), bounds.bottom() - popup.height())))
        popup.exec(target, FlyoutAnimationType.NONE)

    def _set_analysis_status(self, text: str) -> None:
        self.analysis_status.setText(text)
        self.analysis_summary.setToolTip(text)
        cleanup = self._cleanup_result
        if self._analysis_error is not None or cleanup is None:
            summary = text.replace(" on the background CPU worker", "")
        else:
            source = self._candidate_traces.get(self._analysis_source_key)
            source_label = f"{source.label} [{source.unit}]" if source is not None else "Spectrum"
            if source is not None and source.unit != cleanup.unit:
                source_label += f" → signed {cleanup.unit}"
            count = sum(mode not in {"background", "power_average"} for mode in cleanup.applied_modes)
            summary = f"{source_label} · {count} filter(s) · {len(cleanup.modified_bin_indices)} bins changed"
            if cleanup.notes:
                summary += " · " + " ".join(cleanup.notes)
        self.analysis_summary.setText(summary if len(summary) <= 120 else summary[:117] + "…")
        self.analysis_summary.setVisible(any(mode != "background" for mode in self._selected_cleanup_modes())
                                        or self._analysis_error is not None)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        compact_hero = event.size().width() < 1080
        if compact_hero != self._compact_hero:
            self._compact_hero = compact_hero
            if compact_hero:
                self._hero_top_row.removeWidget(self.acquisition_commands)
                self._hero_top_row.insertStretch(0, 1)
                self._hero_layout.addWidget(self.acquisition_commands)
            else:
                if self._hero_top_row.count() > 1 and self._hero_top_row.itemAt(0).spacerItem() is not None:
                    self._hero_top_row.takeAt(0)
                self._hero_layout.removeWidget(self.acquisition_commands)
                self._hero_top_row.insertWidget(0, self.acquisition_commands, 1)
            self.acquisition_commands.show()
        narrow = event.size().width() < 1000
        if narrow != self._narrow_workspace:
            self._narrow_workspace = narrow
            self.quick_comparison_label.setVisible(not narrow)
            self._filter_strip_layout.setHorizontalSpacing(4 if narrow else 6)
            self.cleanup_filters["narrow_reject"].setText("Peaks" if narrow else "Narrow peaks")
            self.cleanup_filters["emi_reject"].setText("EMI" if narrow else "EMI lines")
            self.configure_analysis.setText("Filters…" if narrow else "Filter settings…")
            self.quick_curves["background"].setText("− BG" if narrow else "Raw − BG")
            self.quick_curves["reference"].setText("− Ref" if narrow else "Raw − Ref")
            self.correction_controls.live_average.setText("Live avg…" if narrow else "Live average…")
            self.correction_controls.background.setText("BG" if narrow else "Background")
            self.correction_controls.reference.setText("Ref" if narrow else "Reference")
            self.correction_controls.configure_background.setText("BG…" if narrow else "BG setup…")
            self.correction_controls.configure_reference.setText("Ref…" if narrow else "Ref setup…")
            self.correction_controls.strip_layout.setHorizontalSpacing(4 if narrow else 6)
            self.presentation_controls.layout().setHorizontalSpacing(4 if narrow else 6)
            self.overlay_analysis_source.setText("Compare" if narrow else "Compare input")
            self.peak_settings.setText("Peaks…" if narrow else "Peak settings…")
            self.open_peak_table.setText("Table…" if narrow else "Peak table…")
            self.toggle_analysis_details.setText("View…" if narrow else "View options…")
        short = event.size().height() < 640
        if short != self._short_workspace:
            self._short_workspace = short
            self.layout().setSpacing(3 if short else 4)
            self.layout().setContentsMargins(10 if short else 12, 3 if short else 4, 10 if short else 12, 3 if short else 4)
            self._hero_layout.setContentsMargins(8 if short else 10, 3 if short else 4, 8 if short else 10, 3 if short else 4)
            self._hero_layout.setSpacing(2 if short else 4)
        wide = event.size().width() >= 1300 and self.analysis_tabs.currentIndex() == 0
        if wide != self._wide_peak_count_visible:
            self._wide_peak_count_visible = wide
            self._peak_marker_title.setVisible(wide)
            self.peak_count.setVisible(wide)
        popup = event.size().height() < 500
        if popup != self._presentation_in_popup:
            self._presentation_in_popup = popup
            settings_cards = (self.correction_controls, self.signal_analysis_card, self.presentation_controls)
            if popup:
                for card in settings_cards:
                    self._plot_controls_layout.removeWidget(card)
                    self._presentation_popup_layout.addWidget(card)
                for widget in (self.toggle_acquisition_controls, self.record_spectra):
                    self._acquisition_command_layout.removeWidget(widget)
                    self._compact_acquisition_layout.addWidget(widget)
                    widget.show()
            else:
                self._presentation_popup.hide()
                for index, card in enumerate(settings_cards):
                    self._presentation_popup_layout.removeWidget(card)
                    self._plot_controls_layout.insertWidget(index, card)
                for index, widget in enumerate((self.toggle_acquisition_controls, self.record_spectra), 3):
                    self._compact_acquisition_layout.removeWidget(widget)
                    self._acquisition_command_layout.insertWidget(index, widget)
                    widget.show()
            for card in settings_cards:
                card.show()
            self.compact_plot_settings.setVisible(popup)
        compact = event.size().width() < 1050
        self.control_scroll.setMinimumHeight(80 if compact else 0)
        self.spectrum_plot.setMinimumHeight(100)
        self.spectrogram_plot.setMinimumHeight(100)
        if self._workspace_compact != compact:
            self._workspace_compact = compact
            self.workspace_splitter.setOrientation(
                Qt.Orientation.Vertical if compact else Qt.Orientation.Horizontal
            )
            if not self.control_scroll.isHidden():
                self._toggle_acquisition_panel(True)
        # Nested splitters receive their final width after the page resize.
        self._control_height_timer.start(0)

    def _build_signal_generator_tab(self) -> QWidget:
        tab = QWidget()
        outer = QVBoxLayout(tab)
        outer.setContentsMargins(18, 14, 18, 14)
        heading = StrongBodyLabel("Optional vector signal generator")
        heading.setObjectName("sectionTitle")
        outer.addWidget(heading)
        explanation = BodyLabel(
            "This panel is shown only when the hardware catalog reports option 020/120/021/121. "
            "Configuration explicitly enters SG mode and proves RF OUTPUT OFF. "
            "RF ON additionally requires a qualified protocol, configured limits and "
            "a successful hardware readback."
        )
        explanation.setWordWrap(True)
        explanation.setObjectName("muted")
        outer.addWidget(explanation)

        card = CardWidget(tab)
        card.setObjectName("anritsuSignalGeneratorCard")
        grid = QGridLayout(card)
        grid.setContentsMargins(20, 16, 20, 16)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(9)
        self.sg_status = BodyLabel("●  RF OUTPUT UNKNOWN")
        self.sg_status.setObjectName("anritsuSgIndicator")
        self.sg_status.setProperty("liveState", "off")
        self.sg_status.setProperty("outputState", "neutral")
        grid.addWidget(self.sg_status, 0, 0, 1, 4)
        generator = self._station_settings.anritsu.signal_generator
        default_frequency = generator.default_frequency
        default_power = generator.default_power
        self.sg_frequency = LineEdit(self)
        self.sg_frequency.setText(str(default_frequency))
        self.sg_power = LineEdit(self)
        self.sg_power.setText(str(default_power))
        grid.addWidget(BodyLabel("Frequency"), 1, 0)
        grid.addWidget(self.sg_frequency, 1, 1, 1, 3)
        grid.addWidget(BodyLabel("RF power"), 2, 0)
        grid.addWidget(self.sg_power, 2, 1, 1, 3)
        self.sg_read = PushButton("Read current SG state")
        self.sg_configure = PrimaryPushButton("Configure while RF OFF")
        self.sg_on = PushButton("RF OUTPUT ON")
        self.sg_on.setCheckable(True)
        self.sg_off = PushButton("RF OUTPUT OFF")
        self.sg_on.setObjectName("outputOnButton")
        self.sg_off.setObjectName("outputOffButton")
        for button in (
            self.sg_read,
            self.sg_configure,
            self.sg_on,
            self.sg_off,
        ):
            button.setProperty("compact", True)
        grid.addWidget(self.sg_read, 3, 0, 1, 2)
        grid.addWidget(self.sg_configure, 3, 2, 1, 2)
        grid.addWidget(self.sg_on, 4, 0, 1, 2)
        grid.addWidget(self.sg_off, 4, 2, 1, 2)
        self.sg_limits = BodyLabel()
        self.sg_limits.setWordWrap(True)
        self.sg_limits.setObjectName("muted")
        grid.addWidget(self.sg_limits, 5, 0, 1, 4)
        outer.addWidget(card)
        outer.addStretch(1)
        self.sg_read.clicked.connect(
            lambda: self._controller.call("read_signal_generator")
        )
        self.sg_configure.clicked.connect(self.configure_signal_generator)
        self.sg_on.clicked.connect(self.enable_signal_generator)
        self.sg_off.clicked.connect(
            lambda: self._controller.call("set_signal_generator_output", False)
        )
        self._update_signal_generator_limits()
        return tab

    def _build_advanced_spectrum_dialog(self) -> StationDialog:
        dialog = StationDialog(None, resizable=True)
        _configure_floating_window(dialog, self, stay_on_top=False)
        dialog.setWindowTitle("Anritsu MS2830A — Advanced spectrum settings")
        dialog.resize(720, 780)
        dialog.setMinimumSize(540, 460)
        surface = dialog.use_modal_shell_content().surface
        outer = dialog.modal_content_layout(spacing=12)
        scroll = ScrollArea(surface)
        scroll.setObjectName("anritsuAdvancedSettingsScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        scroll.viewport().setAutoFillBackground(False)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(4, 4, 12, 4)
        layout.setSpacing(12)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        scroll.setWidget(content)
        outer.addWidget(scroll, 1)
        explanation = BodyLabel(
            "These controls change bandwidth, detector and the RF input path. Readback is "
            "always available as an explicit diagnostic action. Apply remains locked until "
            "the exact firmware is qualified in the station profile."
        )
        explanation.setWordWrap(True)
        layout.addWidget(explanation)
        self.advanced_protocol_status = BodyLabel()
        self.advanced_protocol_status.setObjectName("anritsuAdvancedProtocolStatus")
        self.advanced_protocol_status.setWordWrap(True)
        layout.addWidget(self.advanced_protocol_status)

        self.advanced_configuration_panel = AnritsuAdvancedSpectrumPanel(surface)
        self.advanced_configuration_panel.load_settings_defaults(
            self._station_settings
        )
        self.advanced_rbw_mode = self.advanced_configuration_panel.rbw_mode
        self.advanced_rbw = self.advanced_configuration_panel.rbw
        self.advanced_vbw_mode = self.advanced_configuration_panel.vbw_mode
        self.advanced_vbw = self.advanced_configuration_panel.vbw
        self.advanced_detector = self.advanced_configuration_panel.detector
        self.advanced_attenuation_mode = (
            self.advanced_configuration_panel.attenuation_mode
        )
        self.advanced_attenuation = self.advanced_configuration_panel.attenuation
        self.advanced_preamplifier = self.advanced_configuration_panel.preamplifier
        self.advanced_sweep_mode = (
            self.advanced_configuration_panel.sweep_time_mode
        )
        self.advanced_sweep_time = self.advanced_configuration_panel.sweep_time
        layout.addWidget(self.advanced_configuration_panel)

        help_text = BodyLabel(
            "Documented limits: RBW 1 Hz–31.25 MHz; VBW 1 Hz–10 MHz or Off; "
            "attenuation 0–60 dB in 2 dB steps; frequency-domain sweep 1 ms–1000 s. "
            "Automatic attenuation is blocked when the safety profile defines a minimum."
        )
        help_text.setWordWrap(True)
        layout.addWidget(help_text)
        actions = QHBoxLayout()
        actions.setSpacing(8)
        actions.addStretch(1)
        self.advanced_read_button = PushButton("Read from instrument", surface)
        self.advanced_apply_button = PrimaryPushButton("Apply and verify", surface)
        close_button = PushButton("Close", surface)
        actions.addWidget(self.advanced_read_button)
        actions.addWidget(self.advanced_apply_button)
        actions.addWidget(close_button)
        outer.addLayout(actions)
        self.advanced_read_button.clicked.connect(self.read_advanced_spectrum)
        self.advanced_apply_button.clicked.connect(self.configure_advanced_spectrum)
        close_button.clicked.connect(dialog.hide)
        self._sync_advanced_editors()
        return dialog

    def _refresh_advanced_detector_choices(self, options: tuple[str, ...]) -> None:
        self._hardware_options = options
        if self._advanced_dialog_instance is not None:
            self.advanced_configuration_panel.set_hardware_options(options)

    def _sync_advanced_editors(self) -> None:
        if self._advanced_dialog_instance is not None:
            self.advanced_configuration_panel.sync_editors()

    def _advanced_firmware_qualified(self) -> bool:
        protocol = self._station_settings.anritsu.advanced_spectrum
        firmware = str(getattr(self._capabilities, "firmware", "") or "")
        return (
            protocol.control_protocol == "standard_scpi"
            and firmware in protocol.qualified_firmware
        )

    def _update_advanced_availability(self) -> None:
        if self._advanced_dialog_instance is None:
            return
        protocol = self._station_settings.anritsu.advanced_spectrum
        firmware = str(getattr(self._capabilities, "firmware", "") or "unknown")
        qualified = self._advanced_firmware_qualified()
        if qualified:
            text = f"Qualified standard SCPI control for firmware {firmware}."
            _set_dynamic_property(self.advanced_protocol_status, "deviceState", "verified")
        else:
            versions = ", ".join(protocol.qualified_firmware) or "none"
            text = (
                f"Write access locked: connected firmware ({firmware}) is not qualified for "
                f"{protocol.control_protocol} writes (qualified firmware: {versions}). "
                "Read-only queries remain available."
            )
            _set_dynamic_property(self.advanced_protocol_status, "deviceState", "warning")
        self.advanced_protocol_status.setText(text)
        connected = self._page_state != AnritsuPageState.DISCONNECTED
        idle = self._page_state in {AnritsuPageState.IDLE, AnritsuPageState.ERROR}
        self.advanced_read_button.setEnabled(connected and idle)
        self.advanced_apply_button.setEnabled(connected and idle and qualified)

    def _show_advanced_spectrum_dialog(self) -> None:
        dialog = self._ensure_advanced_dialog()
        self._update_advanced_availability()
        self._present_floating_window(dialog, sync_topmost=True)

    def _show_sweep_timing_dialog(self) -> None:
        dialog = self._ensure_sweep_timing_dialog()
        self._present_floating_window(dialog, sync_topmost=True)
        self._read_sweep_timing()

    def _read_sweep_timing(self) -> None:
        if not self.sweep_timing_button.isEnabled():
            return
        self._sweep_timing_dialog.status.setText("Reading settings from Anritsu…")
        self._set_page_state(AnritsuPageState.CONFIGURING)
        self._controller.call("read_sweep_timing")

    def _configure_sweep_timing(self, config: SpectrumTimingSettings) -> None:
        if not self._sweep_timing_dialog.apply_button.isEnabled():
            return
        self._sweep_timing_dialog.status.setText("Applying and verifying settings…")
        self._set_page_state(AnritsuPageState.CONFIGURING)
        self._controller.call("configure_sweep_timing", config)

    def read_advanced_spectrum(self) -> None:
        self._set_page_state(AnritsuPageState.CONFIGURING)
        self.status.emit("Anritsu advanced Spectrum readback requested")
        self._controller.call("read_advanced_spectrum")

    def configure_advanced_spectrum(self) -> None:
        try:
            config = self.advanced_configuration_panel.configuration()
        except (ConfigurationError, QuantityError, SafetyViolation, TypeError, ValueError) as exc:
            self.banner.show_message(f"Invalid advanced Spectrum settings: {exc}", severity="error")
            return
        if config.preamplifier_enabled:
            answer = QMessageBox.warning(
                self,
                "Enable Anritsu preamplifier",
                "The preamplifier adds gain inside the RF input path. This lowers the allowable input power. "
                "Confirm that the configured expected input and attenuation are correct.",
                QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if answer != QMessageBox.StandardButton.Ok:
                return
        self._set_page_state(AnritsuPageState.CONFIGURING)
        self._controller.call("configure_advanced_spectrum", config)

    def _show_advanced_snapshot(self, snapshot: AdvancedSpectrumSnapshot) -> None:
        self._last_advanced_configuration = snapshot
        self._last_advanced_recorded_at = datetime.now(UTC)
        if self._advanced_dialog_instance is not None:
            self.advanced_configuration_panel.load_snapshot(snapshot)
        panel = self.configuration_panel
        panel.rbw_mode.setCurrentIndex(panel.rbw_mode.findData("auto" if snapshot.rbw_auto else "manual"))
        panel.rbw.setText(format_quantity_auto(snapshot.rbw_hz, DIMENSION_FREQUENCY))
        if snapshot.vbw_mode == "off" and panel.vbw_auto.findData("off") < 0:
            panel.vbw_auto.addItem("Off", userData="off")
        panel.vbw_auto.setCurrentIndex(panel.vbw_auto.findData(snapshot.vbw_mode))
        if snapshot.vbw_hz is not None:
            panel.vbw.setText(format_quantity_auto(snapshot.vbw_hz, DIMENSION_FREQUENCY))
        if snapshot.vbw_filter_mode in {"VID", "POW"}:
            panel.vbw_mode.setCurrentIndex(panel.vbw_mode.findData(snapshot.vbw_filter_mode))

    def _anritsu_limit_values(self, key: str) -> tuple[object, object]:
        safety = self._station_settings.anritsu.safety
        value = getattr(safety, key)
        return value.min, value.max

    def _spectrum_frequency_bounds(self) -> tuple[float, float]:
        first = parse_quantity(self.start.text(), DIMENSION_FREQUENCY).si_value
        second = parse_quantity(self.stop.text(), DIMENSION_FREQUENCY).si_value
        if self.frequency_representation.currentData() == "center_span":
            center, span = first, second
            if not math.isfinite(span) or span <= 0:
                raise ValueError("Frequency span must be finite and positive.")
            return center - span / 2, center + span / 2
        return first, second

    def _set_frequency_bounds(self, start_hz: float, stop_hz: float) -> None:
        if self.frequency_representation.currentData() == "center_span":
            self.start.setText(
                format_quantity_auto((start_hz + stop_hz) / 2, DIMENSION_FREQUENCY)
            )
            self.stop.setText(
                format_quantity_auto(stop_hz - start_hz, DIMENSION_FREQUENCY)
            )
        else:
            self.start.setText(format_quantity_auto(start_hz, DIMENSION_FREQUENCY))
            self.stop.setText(format_quantity_auto(stop_hz, DIMENSION_FREQUENCY))

    def _change_frequency_representation(self) -> None:
        try:
            if self.frequency_representation.currentData() == "center_span":
                start_hz = parse_quantity(
                    self.start.text(), DIMENSION_FREQUENCY
                ).si_value
                stop_hz = parse_quantity(
                    self.stop.text(), DIMENSION_FREQUENCY
                ).si_value
                self.frequency_label_a.setText("Center")
                self.frequency_label_b.setText("Span")
                self.start.setText(
                    format_quantity_auto((start_hz + stop_hz) / 2, DIMENSION_FREQUENCY)
                )
                self.stop.setText(
                    format_quantity_auto(stop_hz - start_hz, DIMENSION_FREQUENCY)
                )
            else:
                center_hz = parse_quantity(
                    self.start.text(), DIMENSION_FREQUENCY
                ).si_value
                span_hz = parse_quantity(
                    self.stop.text(), DIMENSION_FREQUENCY
                ).si_value
                self.frequency_label_a.setText("Start")
                self.frequency_label_b.setText("Stop")
                self.start.setText(
                    format_quantity_auto(center_hz - span_hz / 2, DIMENSION_FREQUENCY)
                )
                self.stop.setText(
                    format_quantity_auto(center_hz + span_hz / 2, DIMENSION_FREQUENCY)
                )
        except (ConfigurationError, QuantityError, ValueError) as exc:
            self.banner.show_message(
                f"Cannot change frequency representation: {exc}", severity="error"
            )

    def _refresh_point_choices(self, preferred: int | None = None) -> None:
        minimum, maximum = self._anritsu_limit_values("sweep_points")
        current = preferred if preferred is not None else self.points.currentData()
        self.points.clear()
        for value in ANRITSU_SWEEP_POINT_COUNTS:
            if int(minimum) <= value <= int(maximum):
                self.points.addItem(str(value), userData=value)
        index = self.points.findData(current)
        self.points.setCurrentIndex(max(index, 0))

    def _anritsu_bounded(self, key: str, editor: QWidget) -> LimitField:
        field = LimitField(editor, *self._anritsu_limit_values(key), range_mode=True)
        self._limit_fields[key + str(len(self._limit_fields))] = field
        field.setProperty("limitKey", key)
        return field

    def set_settings(self, settings: StationSettings) -> None:
        self._station_settings = settings
        self.configuration_panel.set_settings(settings)
        saved = settings.anritsu.preview.analysis_parameters()
        preview_parameters = replace(self._analysis_parameters,
            temporal_average_frames=saved.temporal_average_frames, temporal_max_gap_s=saved.temporal_max_gap_s,
            narrow_protected_regions_hz=saved.narrow_protected_regions_hz,
            peak_measure_filtered=saved.peak_measure_filtered)
        if preview_parameters != self._analysis_parameters:
            self._analysis_parameters_applied(preview_parameters)
        self._update_signal_generator_limits()
        self._update_advanced_availability()
        self._apply_page_state()

    def set_capabilities(self, capabilities: object) -> None:
        supports = getattr(capabilities, "supports", lambda _feature: False)
        self._capabilities = capabilities
        self._trace_supported = bool(supports("spectrum_trace"))
        self._sg_supported = bool(supports("signal_generator"))
        options = tuple(getattr(capabilities, "hardware_options", ()) or ())
        self._update_anritsu_hardware_limits(options)
        self._refresh_advanced_detector_choices(options)
        if self._advanced_dialog_instance is not None:
            self.advanced_preamplifier.setEnabled(
                bool(ANRITSU_PREAMPLIFIER_OPTIONS.intersection(options))
            )
        self.mode_tabs.setTabVisible(self.signal_generator_tab_index, self._sg_supported)
        self.mode_tabs.navigation.setVisible(self._sg_supported)
        if not self._sg_supported and self.mode_tabs.currentIndex() == self.signal_generator_tab_index:
            self.mode_tabs.setCurrentIndex(0)
        self._update_advanced_availability()
        self._apply_page_state()

    def set_station_snapshot_provider(
        self,
        provider: Callable[[], StationParameterSnapshot] | None,
    ) -> None:
        """Bind a non-blocking station-wide cached parameter snapshot provider."""

        self._station_snapshot_provider = provider

    def set_manual_archive_context(
        self,
        *,
        metadata_provider: Callable[[], tuple[ManualMetadataValue, ...]] | None = None,
        device_idn_provider: Callable[[], dict[str, str]] | None = None,
        settings_source_provider: Callable[[], str] | None = None,
        operator_context_provider: Callable[[], dict[str, object]] | None = None,
        station_snapshot_provider: Callable[[], StationParameterSnapshot] | None = None,
        simulation: bool = False,
    ) -> None:
        """Bind station-wide, already-confirmed values to the manual saver."""

        previous_simulation = self._manual_simulation
        self._manual_metadata_provider = metadata_provider
        self._manual_device_idn_provider = device_idn_provider
        self._manual_settings_source_provider = settings_source_provider
        self._manual_operator_context_provider = operator_context_provider
        if station_snapshot_provider is not None:
            self._station_snapshot_provider = station_snapshot_provider
        self._manual_simulation = simulation
        self.simulation_badge.setVisible(bool(simulation))
        if self._correction_workspace is not None:
            self._correction_workspace.set_simulation_mode(simulation)
        if previous_simulation != simulation and self._manual_archive is not None:
            if self._manual_archive_thread is not None:
                self._reset_manual_archive_after_job = True
            else:
                if self._manual_archive.active_path is not None:
                    self._manual_archive.close()
                self._manual_archive = None
                self._update_manual_save_controls()

    def set_manual_elab_context(
        self,
        *,
        configuration_provider: Callable[[], tuple[bool, bool, str]] | None = None,
        upload_callback: Callable[[Path], None] | None = None,
    ) -> None:
        """Bind the optional per-save eLab action without importing eLab into storage."""

        self._manual_elab_config_provider = configuration_provider
        self._manual_elab_upload_callback = upload_callback

    def _manual_elab_context(self) -> tuple[bool, bool, str]:
        provider = self._manual_elab_config_provider
        if provider is None:
            return False, False, "Configure a template in the eLabFTW tab first."
        try:
            available, default_enabled, hint = provider()
            return bool(available), bool(default_enabled), str(hint)
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            self.status.emit(f"eLab save option unavailable: {exc}")
            return False, False, "The eLab save option is currently unavailable."

    def manual_metadata_values(self) -> tuple[ManualMetadataValue, ...]:
        """Expose confirmed Anritsu settings for the manual metadata picker and snapshots."""

        values: list[ManualMetadataValue] = []
        seen_keys: set[str] = set()

        def add(
            key: str,
            label: str,
            dimension: str | None,
            unit: str,
            value: float | None,
            *,
            source: str = "Anritsu SCPI readback",
            recorded_at_utc: datetime | None = None,
        ) -> None:
            if value is None or key in seen_keys:
                return
            numeric = float(value)
            if not math.isfinite(numeric):
                return
            seen_keys.add(key)
            values.append(
                ManualMetadataValue(
                    key=key,
                    device="Anritsu Spectrum Analyzer",
                    label=label,
                    dimension=dimension,
                    unit=unit,
                    value_si=numeric,
                    source=source,
                    recorded_at_utc=recorded_at_utc,
                )
            )

        basic = self._last_configuration
        full = self._last_full_readback
        basic_source = basic if basic is not None else full
        basic_ts = (
            self._last_configuration_recorded_at
            if basic is not None
            else self._last_full_readback_recorded_at
        )
        if basic_source is not None:
            start_hz = float(basic_source.start_hz)
            stop_hz = float(basic_source.stop_hz)
            if full is not None and basic is None:
                center_hz = float(full.center_hz)
                span_hz = float(full.span_hz)
            else:
                center_hz = 0.5 * (start_hz + stop_hz)
                span_hz = stop_hz - start_hz
            add(
                "anritsu.spectrum.start_frequency_hz",
                "Anritsu · start frequency",
                DIMENSION_FREQUENCY,
                "Hz",
                start_hz,
                recorded_at_utc=basic_ts,
            )
            add(
                "anritsu.spectrum.stop_frequency_hz",
                "Anritsu · stop frequency",
                DIMENSION_FREQUENCY,
                "Hz",
                stop_hz,
                recorded_at_utc=basic_ts,
            )
            add(
                "anritsu.spectrum.center_frequency_hz",
                "Anritsu · center frequency",
                DIMENSION_FREQUENCY,
                "Hz",
                center_hz,
                recorded_at_utc=basic_ts,
            )
            add(
                "anritsu.spectrum.span_hz",
                "Anritsu · frequency span",
                DIMENSION_FREQUENCY,
                "Hz",
                span_hz,
                recorded_at_utc=basic_ts,
            )
            add(
                "anritsu.spectrum.reference_level_dbm",
                "Anritsu · reference level",
                DIMENSION_DBM,
                "dBm",
                basic_source.reference_level_dbm,
                recorded_at_utc=basic_ts,
            )
            add(
                "anritsu.spectrum.points_count",
                "Anritsu · sweep points",
                None,
                "count",
                basic_source.points,
                recorded_at_utc=basic_ts,
            )

        advanced = self._last_advanced_configuration
        adv_source = advanced if advanced is not None else full
        adv_ts = (
            self._last_advanced_recorded_at
            if advanced is not None
            else self._last_full_readback_recorded_at
        )
        adv_label = (
            "Anritsu advanced SCPI readback"
            if advanced is not None
            else "Anritsu full SCPI readback"
        )
        if adv_source is not None:
            add(
                "anritsu.spectrum.rbw_hz",
                "Anritsu · RBW",
                DIMENSION_FREQUENCY,
                "Hz",
                adv_source.rbw_hz,
                source=adv_label,
                recorded_at_utc=adv_ts,
            )
            add(
                "anritsu.spectrum.vbw_hz",
                "Anritsu · VBW",
                DIMENSION_FREQUENCY,
                "Hz",
                adv_source.vbw_hz,
                source=adv_label,
                recorded_at_utc=adv_ts,
            )
            add(
                "anritsu.spectrum.attenuation_db",
                "Anritsu · attenuation",
                DIMENSION_DB,
                "dB",
                adv_source.attenuation_db,
                source=adv_label,
                recorded_at_utc=adv_ts,
            )
            add(
                "anritsu.spectrum.sweep_time_s",
                "Anritsu · sweep time",
                DIMENSION_TIME,
                "s",
                adv_source.sweep_time_s,
                source=adv_label,
                recorded_at_utc=adv_ts,
            )

        if full is not None and full.average_count >= 1:
            add(
                "anritsu.spectrum.average_count",
                "Anritsu · average count",
                None,
                "count",
                full.average_count,
                source="Anritsu full SCPI readback",
                recorded_at_utc=self._last_full_readback_recorded_at,
            )

        generator = self._last_signal_generator_snapshot
        if generator is not None:
            add(
                "anritsu.sg.frequency_hz",
                "Anritsu SG · frequency",
                DIMENSION_FREQUENCY,
                "Hz",
                generator.frequency_hz,
                source="Anritsu signal-generator readback",
                recorded_at_utc=self._last_sg_recorded_at,
            )
            add(
                "anritsu.sg.power_dbm",
                "Anritsu SG · power",
                DIMENSION_DBM,
                "dBm",
                generator.power_dbm,
                source="Anritsu signal-generator readback",
                recorded_at_utc=self._last_sg_recorded_at,
            )
        return tuple(values)

    def station_state_snapshot(self) -> DeviceStateSnapshot:
        """Return a non-blocking cached state & parameter snapshot for Anritsu MS2830A."""

        basic = self._last_configuration
        advanced = self._last_advanced_configuration
        full = self._last_full_readback
        adv_source = advanced if advanced is not None else full
        generator = self._last_signal_generator_snapshot

        instrument_mode = (
            (advanced.instrument_mode if advanced is not None else "")
            or (basic.instrument_mode if basic is not None else "")
            or (full.instrument_mode if full is not None else "")
            or None
        )
        if advanced is not None:
            vbw_mode: str | None = advanced.vbw_mode
            vbw_auto: bool | None = advanced.vbw_mode == "auto"
            vbw_filter_mode: str | None = advanced.vbw_filter_mode or (
                full.vbw_mode if full is not None else None
            )
        elif full is not None:
            vbw_auto = bool(full.vbw_auto)
            vbw_mode = "auto" if full.vbw_auto else ("off" if full.vbw_hz is None else "manual")
            vbw_filter_mode = full.vbw_mode or None
        else:
            vbw_auto = None
            vbw_mode = None
            vbw_filter_mode = None

        sg_output_enabled: bool | None = (
            bool(self._sg_output_enabled)
            if self._sg_output_known
            else (bool(generator.output_enabled) if generator is not None else None)
        )
        cleanup_modes = self._selected_cleanup_modes()

        attributes: dict[str, str | bool | int | float | None] = {
            "page_state": self._page_state.value,
            "instrument_mode": instrument_mode,
            "detector": str(adv_source.detector) if adv_source is not None else None,
            "rbw_auto": bool(adv_source.rbw_auto) if adv_source is not None else None,
            "vbw_auto": vbw_auto,
            "vbw_mode": vbw_mode,
            "vbw_filter_mode": vbw_filter_mode,
            "attenuation_auto": bool(adv_source.attenuation_auto) if adv_source is not None else None,
            "sweep_time_auto": bool(adv_source.sweep_time_auto) if adv_source is not None else None,
            "preamplifier_enabled": bool(adv_source.preamplifier_enabled) if adv_source is not None else None,
            "continuous_sweep": bool(full.continuous_sweep) if full is not None else None,
            "timing_context": (
                str(adv_source.timing_context)
                if adv_source is not None and adv_source.timing_context is not None
                else None
            ),
            "sg.output_enabled": sg_output_enabled,
            "sg.configured": bool(self._sg_configured),
            "sg.instrument_mode": str(generator.instrument_mode) if generator is not None else None,
            "reference_active": bool(self._reference_trace is not None),
            "reference_operation": str(self.reference_operation.currentData() or "none"),
            "spectrogram_source": str(self.spectrogram_source.currentData() or "raw"),
            "spectrogram_window_s": float(self._spectrogram_window_seconds),
            "cleanup_filters": ",".join(cleanup_modes) if cleanup_modes else "none",
        }
        return DeviceStateSnapshot(
            device_id="anritsu",
            device_label="Anritsu MS2830A",
            connection_state=self._device_state_value or self._page_state.value,
            captured_at_utc=datetime.now(UTC),
            idn=self._device_idn,
            numeric_values=self.manual_metadata_values(),
            attributes=attributes,
        )

    def _active_sample_directory(self) -> Path:
        sample_dir = getattr(self, "_manual_sample_directory", None)
        if sample_dir is not None:
            return Path(sample_dir)
        return Path(
            str(self._station_settings.storage.get("output_directory", "./measurements"))
        ).expanduser()

    def _collect_station_parameter_snapshot(self) -> StationParameterSnapshot:
        """Collect a complete non-blocking station snapshot across all connected devices."""

        provider = self._station_snapshot_provider
        if provider is not None:
            try:
                snapshot = provider()
                if isinstance(snapshot, StationParameterSnapshot):
                    return snapshot
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                self.status.emit(f"Station snapshot provider unavailable: {exc}")

        now = datetime.now(UTC)
        anritsu_snapshot = self.station_state_snapshot()
        devices: list[DeviceStateSnapshot] = [anritsu_snapshot]
        seen_devices = {anritsu_snapshot.device_id}
        seen_keys = {item.key for item in anritsu_snapshot.numeric_values}

        if self._manual_metadata_provider is not None:
            try:
                extra_values = tuple(self._manual_metadata_provider())
            except (OSError, RuntimeError, TypeError, ValueError):
                extra_values = ()
            grouped: dict[str, tuple[str, list[ManualMetadataValue]]] = {}
            for item in extra_values:
                if item.key in seen_keys:
                    continue
                seen_keys.add(item.key)
                prefix = item.key.split(".", 1)[0].strip().lower()
                raw_id = prefix or re.sub(r"[^a-z0-9_]+", "_", item.device.lower()).strip("_") or "device"
                if raw_id in seen_devices:
                    continue
                grouped.setdefault(raw_id, (item.device, []))[1].append(item)
            idns: dict[str, str] = {}
            if self._manual_device_idn_provider is not None:
                try:
                    idns = dict(self._manual_device_idn_provider())
                except (OSError, RuntimeError, TypeError, ValueError):
                    idns = {}
            for device_id, (device_label, items) in sorted(grouped.items()):
                devices.append(
                    DeviceStateSnapshot(
                        device_id=device_id,
                        device_label=device_label,
                        connection_state="cached",
                        captured_at_utc=now,
                        idn=str(idns.get(device_id, "") or ""),
                        numeric_values=tuple(items),
                    )
                )

        operator_context: dict[str, object] = {}
        if self._manual_operator_context_provider is not None:
            try:
                operator_context = deepcopy(dict(self._manual_operator_context_provider()))
            except (OSError, RuntimeError, TypeError, ValueError):
                operator_context = {}

        return StationParameterSnapshot(
            captured_at_utc=now,
            schema_version=1,
            simulation=bool(self._manual_simulation),
            sample_target=deepcopy(dict(getattr(self, "_manual_sample_target", {}) or {})),
            operator_context=operator_context,
            devices=tuple(devices),
        )

    def _device_state_changed(self, state: str) -> None:
        self._device_state_value = str(state or "unknown")
        if state == "disconnected":
            self._sg_configured = False
            self._set_sg_output_state(None)
            self._last_advanced_configuration = None
            self._last_full_readback = None
            self._last_advanced_recorded_at = None
            self._last_full_readback_recorded_at = None
            self._set_page_state(AnritsuPageState.DISCONNECTED)
        elif state in {"fault", "unknown"}:
            self._set_sg_output_state(None)
            self._set_page_state(AnritsuPageState.ERROR)
        elif state in {"verified", "output_off"}:
            # Qualified connect and explicit aggregate OUTPUT OFF both prove
            # the optional SG output is de-energised.
            self._set_sg_output_state(False)
            if self._page_state in {
                AnritsuPageState.DISCONNECTED,
                AnritsuPageState.ERROR,
            }:
                self._set_page_state(AnritsuPageState.IDLE)
        elif state == "output_on":
            self._set_sg_output_state(True)
            if self._page_state in {
                AnritsuPageState.DISCONNECTED,
                AnritsuPageState.ERROR,
            }:
                self._set_page_state(AnritsuPageState.IDLE)
        elif self._page_state in {
            AnritsuPageState.DISCONNECTED,
            AnritsuPageState.ERROR,
        }:
            self._set_page_state(AnritsuPageState.IDLE)
        self._apply_page_state()

    def _set_page_state(self, state: AnritsuPageState) -> None:
        self._page_state = state
        if state != AnritsuPageState.LIVE and self._live_average_active:
            self._stop_rolling_average()
            return
        self._apply_page_state()

    @property
    def _live_average_active(self) -> bool:
        return self._rolling_average is not None or self._instrument_live_target is not None

    @property
    def _preview_input_trace(self) -> SpectrumTrace | None:
        if self._instrument_average_preview:
            return self._rolling_average_trace
        return self._latest_trace

    @property
    def _instrument_average_preview(self) -> bool:
        return self._instrument_live_target is not None or (
            self._rolling_average_trace is not None
            and self._rolling_average_trace.instrument_average is not None
        )

    def _apply_page_state(self) -> None:
        workspace_running = self._correction_workspace_running()
        workspace_io_busy = self._correction_workspace_profile_io_busy()
        idle = self._page_state in {AnritsuPageState.IDLE, AnritsuPageState.ERROR}
        if workspace_running or self._execution_controlled:
            idle = False
        live = self._page_state == AnritsuPageState.LIVE
        averaging = self._page_state in {
            AnritsuPageState.AVERAGING_SIGNAL,
            AnritsuPageState.AVERAGING_REFERENCE,
        }
        connected = self._page_state != AnritsuPageState.DISCONNECTED
        if self._correction_workspace is not None:
            self._correction_workspace.set_available(idle and connected, device_idn=self._device_idn)
        self.read_configuration.setEnabled(idle)
        self.read_and_save_configuration.setEnabled(idle)
        self.configuration_panel.setEnabled(
            idle or (not connected and not self._execution_controlled and not workspace_running)
        )
        self.configure_button.setEnabled(idle)
        self.single.setEnabled(
            idle and self._trace_supported and self._single_sweep_configured
        )
        self.live.setEnabled(
            (live or (idle and self._pending_fetch_discard is None))
            and connected and not self._live_transition_pending and not self._execution_controlled
        )
        background_configurable = (
            not workspace_running and not workspace_io_busy and not self._live_transition_pending
        )
        self.correction_controls.configure_background.setEnabled(background_configurable)
        if self._stripe_dialog_instance is not None:
            self.stripe_controls.background_setup.setEnabled(
                background_configurable and not self._execution_controlled
            )
            self.stripe_controls.apply.setEnabled(not self._execution_controlled)
        self.abort_button.setEnabled(connected)
        self.advanced_spectrum_button.setEnabled(connected and idle)
        timing_supported = getattr(self._capabilities, "supports", lambda _name: False)("spectrum_timing")
        timing_available = bool(connected and idle and timing_supported)
        self.sweep_timing_button.setEnabled(timing_available)
        self.sweep_timing_button.setToolTip(
            "Open the confirmed sweep method and synchronization settings."
            if timing_supported else "Requires a verified MS2830A Spectrum timing connection."
        )
        if self._sweep_timing_dialog_instance is not None:
            self._sweep_timing_dialog.set_available(
                read=timing_available, apply=timing_available and self._advanced_firmware_qualified(),
            )
        self.average_count.setEnabled(idle and not averaging)
        self.acquire_average.setEnabled(idle and self._trace_supported)
        integrating_live = self._live_average_active
        self.correction_controls.power_average.setEnabled(not integrating_live and not self._execution_controlled)
        self._sync_emi_filter()
        if (
            live
            and not self._averaging_active
            and not integrating_live
            and self._live_average_status_text_value() == "Start Live to collect an average."
        ):
            self._set_live_average_status_text(
                "Choose the number of frames or seconds, then start averaging."
            )
        if self._live_average_dialog_instance is not None:
            self.live_average_target.setEnabled(
                not integrating_live and not averaging and not self._execution_controlled
            )
            self.start_live_average.setEnabled(
                live
                and not integrating_live
                and not self._averaging_active
                and not self._execution_controlled
                and self._pending_fetch_discard is None
            )
            self.cancel_live_average.setEnabled(integrating_live)
        if self._reference_dialog_instance is not None:
            self.acquire_single_reference.setEnabled(idle and self._trace_supported)
            self.use_current_reference.setEnabled(
                (idle or live)
                and self._preview_input_trace is not None
                and not self._latest_trace_is_execution_preview
            )
            self.capture_reference.setEnabled(
                (idle or live) and self._trace_supported and not self._averaging_active
            )
            self.reference_average_target.setEnabled(
                (idle or live) and not self._averaging_active
            )
            self.reference_cancel_average.setEnabled(
                self._page_state == AnritsuPageState.AVERAGING_REFERENCE
            )
            self.reference_cancel_average.setVisible(
                self._page_state == AnritsuPageState.AVERAGING_REFERENCE
            )
            self.load_reference.setEnabled((idle or live) and not self._reference_io_busy)
            self.save_reference.setEnabled(
                (idle or live)
                and self._reference_spectrum is not None
                and not self._reference_io_busy
            )
            self.clear_reference.setEnabled(
                self._reference_spectrum is not None
                and not self._reference_io_busy
                and self._page_state not in {
                    AnritsuPageState.STARTING_LIVE,
                    AnritsuPageState.STOPPING,
                    AnritsuPageState.ACQUIRING_REFERENCE,
                }
            )
        self.reference_operation.setEnabled(self._reference_trace is not None)
        self.cancel_average.setEnabled(averaging)
        has_any_spectra = (
            self._latest_trace is not None
            or self._averaged_trace is not None
            or self._reference_spectrum is not None
            or self._reference_trace is not None
            or self._spectrogram_buffer.row_count > 0
            or self._cleanup_result is not None
            or bool(self._detected_peaks)
        )
        can_clear = has_any_spectra and self._page_state not in {
            AnritsuPageState.STARTING_LIVE,
            AnritsuPageState.STOPPING,
        }
        self.clear_all_spectra_button.setEnabled(can_clear)
        self.clear_spectra_plot_button.setEnabled(can_clear)
        protocol_qualified = (
            self._station_settings.anritsu.signal_generator.control_protocol
            == "basic_scpi"
        )
        self.sg_read.setEnabled(connected and idle and self._sg_supported)
        self.sg_configure.setEnabled(
            connected and idle and self._sg_supported and protocol_qualified
        )
        self.sg_on.setEnabled(
            connected
            and idle
            and self._sg_supported
            and protocol_qualified
            and self._sg_configured
            and self._sg_output_known
            and not self._sg_output_enabled
        )
        self.sg_off.setEnabled(
            connected
            and self._sg_supported
            and (self._sg_output_enabled or not self._sg_output_known)
        )
        self.sg_on.setChecked(self._sg_output_enabled and self._sg_output_known)
        _set_dynamic_property(
            self.sg_on,
            "controlState",
            "energized"
            if self._sg_output_enabled and self._sg_output_known
            else "available",
        )
        self.sg_on.setToolTip(
            "RF OUTPUT is confirmed ON."
            if self._sg_output_enabled and self._sg_output_known
            else "Enable RF only after configuration and hardware readback."
        )
        self.sg_off.setToolTip(
            "Disable RF OUTPUT and confirm hardware readback."
            if self.sg_off.isEnabled()
            else "RF OUTPUT is already confirmed OFF."
        )
        self._update_advanced_availability()
        self._update_manual_save_controls()
        self._sync_transient_dialog_availability()

        self._sync_floating_live_controls()

    def _sync_floating_live_controls(self):
        self._sync_stripe_switches()
        if self._spectrum_window is not None:
            live = self._page_state == AnritsuPageState.LIVE
            enabled = self.live.isEnabled() and not self._execution_controlled and not self._live_transition_pending
            self._spectrum_window.start_live.setEnabled(enabled and not live)
            self._spectrum_window.stop_live.setEnabled(enabled and live)

    def _update_manual_save_controls(self) -> None:
        if self._manual_archive_thread is not None:
            if self._recording_dialog_instance is not None:
                self.configure_manual_spectrum.setEnabled(False)
                self.save_manual_spectrum.setEnabled(False)
                self.close_manual_archive.setEnabled(False)
            return
        options = self._manual_save_options
        needs_average = (options is not None and self._instrument_average_preview
                         and options.trace_variant in {"raw", "live_frame"})
        ready = (self._preview_input_trace is not None and options is not None and not needs_average
                 and not self._latest_trace_is_execution_preview and not self._execution_controlled)
        if options is None:
            self._set_manual_save_status_text(
                "Configure the archive before saving a completed spectrum."
            )
        elif self._preview_input_trace is None:
            self._set_manual_save_status_text(
                "Archive configured. Acquire a completed spectrum before saving."
            )
        elif self._latest_trace_is_execution_preview:
            self._set_manual_save_status_text(
                "Execution preview only. Full spectra are stored in the sweep archive."
            )
        elif needs_average:
            self._set_manual_save_status_text(
                "Select the Anritsu average in the archive setup before saving."
            )
        elif self._manual_archive is None:
            self._set_manual_save_status_text(
                "Completed spectrum ready — press Save current spectrum."
            )
        if self._recording_dialog_instance is not None:
            self.configure_manual_spectrum.setEnabled(not self._execution_controlled)
            self.save_manual_spectrum.setEnabled(ready)
            self.close_manual_archive.setEnabled(
                self._manual_archive is not None
                and self._manual_archive.active_path is not None
            )

    def _set_sg_output_state(self, enabled: bool | None) -> None:
        self._sg_output_known = enabled is not None
        self._sg_output_enabled = bool(enabled) if enabled is not None else False
        if enabled is True:
            text = "●  RF OUTPUT ON"
            state = "active"
        elif enabled is False:
            text = "●  RF OUTPUT OFF"
            state = "neutral"
        else:
            text = "●  RF OUTPUT UNKNOWN — use RF OFF or E-STOP"
            state = "neutral"
        self.sg_status.setText(text)
        changed = _set_dynamic_property(self.sg_status, "outputState", state)
        if _set_dynamic_property(self.sg_status, "liveState", "on" if enabled is True else "off") and not changed:
            return

    def _update_signal_generator_limits(self) -> None:
        generator = self._station_settings.anritsu.signal_generator
        protocol = generator.control_protocol
        frequency = (
            f"{generator.frequency.min} … {generator.frequency.max}"
            if generator.frequency.min is not None
            else "not defined"
        )
        power = (
            f"{generator.power.min} … {generator.power.max}"
            if generator.power.min is not None
            else "not defined"
        )
        permission = self._station_settings.anritsu.safety.signal_generator_output_allowed
        self.sg_limits.setText(
            f"Protocol: {protocol} | Configured frequency: {frequency} | Configured RF power: "
            f"{power} | RF output permission: {'enabled' if permission else 'disabled'}"
        )

    def configure_signal_generator(self) -> None:
        try:
            config = SignalGeneratorConfig(
                frequency_hz=parse_quantity(
                    self.sg_frequency.text(), DIMENSION_FREQUENCY
                ).si_value,
                power_dbm=parse_quantity(self.sg_power.text(), DIMENSION_DBM).si_value,
            )
        except (ConfigurationError, QuantityError, SafetyViolation, TypeError, ValueError) as exc:
            self.banner.show_message(f"Invalid signal-generator settings: {exc}")
            return
        self._sg_configured = False
        self._apply_page_state()
        self._controller.call("configure_signal_generator", config)

    def enable_signal_generator(self) -> None:
        answer = QMessageBox.warning(
            self,
            "Enable Anritsu RF output?",
            f"Enable RF at {self.sg_frequency.text()} and {self.sg_power.text()}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._controller.call("set_signal_generator_output", True)

    def _show_signal_generator_snapshot(self, result: SignalGeneratorSnapshot) -> None:
        self.sg_frequency.setText(
            format_quantity_auto(result.frequency_hz, DIMENSION_FREQUENCY)
        )
        self.sg_power.setText(f"{result.power_dbm:.9g} dBm")
        self._set_sg_output_state(result.output_enabled)
        self._apply_page_state()

    def signal_generator_snapshot(self) -> SignalGeneratorSnapshot:
        """Expose the manual SG form as a read-only seed for the sweep editor."""

        return SignalGeneratorSnapshot(
            frequency_hz=parse_quantity(
                self.sg_frequency.text(), DIMENSION_FREQUENCY
            ).si_value,
            power_dbm=parse_quantity(self.sg_power.text(), DIMENSION_DBM).si_value,
            output_enabled=self._sg_output_enabled,
            instrument_mode="PLAN_EDIT",
        )

    def apply_execution_event(
        self,
        event_name: str,
        event: Mapping[str, object],
        device_state: Mapping[str, object],
        output_status: Mapping[str, str],
    ) -> None:
        """Project confirmed analyser/SG state and committed spectrum previews."""
        spectrum = self._execution_actual(device_state, "spectrum")
        if spectrum:
            start = self._execution_number(spectrum.get("start_hz"))
            stop = self._execution_number(spectrum.get("stop_hz"))
            reference = self._execution_number(spectrum.get("reference_level_dbm"))
            points = spectrum.get("points")
            if (
                start is not None
                and stop is not None
                and reference is not None
                and isinstance(points, int)
            ):
                snapshot = AnritsuConfigurationSnapshot(
                    start_hz=start,
                    stop_hz=stop,
                    reference_level_dbm=reference,
                    points=points,
                    instrument_mode=str(spectrum.get("instrument_mode", "RUN ENGINE")),
                )
                self._last_configuration = snapshot
                self._last_configuration_recorded_at = datetime.now(UTC)
                self.configuration_panel.load_snapshot(snapshot)

        advanced = self._execution_actual(device_state, "advanced_spectrum")
        advanced_snapshot = self._execution_advanced_snapshot(advanced)
        if advanced_snapshot is not None:
            self._show_advanced_snapshot(advanced_snapshot)

        generator = self._execution_actual(device_state, "signal_generator")
        frequency = self._execution_number(generator.get("frequency_hz"))
        power = self._execution_number(generator.get("power_dbm"))
        sg_state = output_status.get("anritsu.sg")
        output_enabled = sg_state == "on" if sg_state in {"on", "off"} else None
        if frequency is not None and power is not None:
            self.sg_frequency.setText(
                format_quantity_auto(frequency, DIMENSION_FREQUENCY)
            )
            self.sg_power.setText(f"{power:.9g} dBm")
        self._set_sg_output_state(output_enabled)

        kind = str(event.get("kind", ""))
        if event_name == "action_started" and kind in {
            "acquire_spectrum",
            "acquire_reference",
        }:
            label = "REFERENCE" if kind == "acquire_reference" else "SPECTRUM"
            self.live_indicator.setText(f"●  SWEEP ACQUIRING {label}")
            _set_dynamic_property(self.live_indicator, "liveState", "starting")
            self.info.setText(
                "Run Engine started a synchronized single sweep and is waiting "
                "for instrument completion readback."
            )
        elif event_name in {"spectrum_preview", "reference_preview"}:
            self._show_execution_trace(event)

    @staticmethod
    def _execution_actual(
        device_state: Mapping[str, object], section: str
    ) -> Mapping[str, object]:
        record = device_state.get(section)
        actual = record.get("actual") if isinstance(record, Mapping) else None
        return actual if isinstance(actual, Mapping) else {}

    @staticmethod
    def _execution_number(value: object) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        number = float(value)
        return number if math.isfinite(number) else None

    @classmethod
    def _execution_advanced_snapshot(
        cls, actual: Mapping[str, object]
    ) -> AdvancedSpectrumSnapshot | None:
        rbw = cls._execution_number(actual.get("rbw_hz"))
        attenuation = cls._execution_number(actual.get("attenuation_db"))
        sweep_time = cls._execution_number(actual.get("sweep_time_s"))
        if rbw is None or attenuation is None or sweep_time is None:
            return None
        vbw = cls._execution_number(actual.get("vbw_hz"))
        return AdvancedSpectrumSnapshot(
            rbw_auto=bool(actual.get("rbw_auto", False)),
            rbw_hz=rbw,
            vbw_mode=str(actual.get("vbw_mode", "auto")),
            vbw_hz=vbw,
            detector=str(actual.get("detector", "NORM")),
            attenuation_auto=bool(actual.get("attenuation_auto", False)),
            attenuation_db=attenuation,
            preamplifier_enabled=bool(
                actual.get("preamplifier_enabled", False)
            ),
            sweep_time_auto=bool(actual.get("sweep_time_auto", False)),
            sweep_time_s=sweep_time,
            instrument_mode=str(actual.get("instrument_mode", "RUN ENGINE")),
            vbw_filter_mode=actual.get("vbw_filter_mode"),
            timing_context=actual.get("timing_context"),
        )

    def _show_execution_trace(self, event: Mapping[str, object]) -> None:
        frequencies = event.get("frequency_hz")
        powers = event.get("power_dbm")
        if not isinstance(frequencies, (tuple, list)) or not isinstance(
            powers, (tuple, list)
        ):
            return
        frequency_values = tuple(float(value) for value in frequencies)
        power_values = tuple(float(value) for value in powers)
        if (
            len(frequency_values) != len(power_values)
            or len(frequency_values) < 2
            or not all(math.isfinite(value) for value in (*frequency_values, *power_values))
        ):
            return
        timestamp_text = str(event.get("timestamp_utc", ""))
        try:
            acquired_at = datetime.fromisoformat(timestamp_text)
        except ValueError:
            acquired_at = datetime.now(UTC)
        evidence = None
        recorded_average = event.get("instrument_average")
        if recorded_average is not None:
            try:
                evidence = InstrumentAverageProvenance.from_metadata(recorded_average)
            except ValueError:
                return
        count = evidence.sweep_count if evidence is not None else event.get("average_count")
        average_detail = ""
        if type(count) is int and count >= 2:
            if evidence is not None or event.get("averaging_source") == "instrument":
                method = "Anritsu"
            else:
                method = {"continuous_live": "PyLab Live", "single_sweep": "PyLab triggered"}.get(
                    event.get("acquisition_mode"), "PyLab",
                )
            average_detail = f"{method} average · {count} sweeps"
        trace = SpectrumTrace(
            frequencies_hz=frequency_values,
            powers_dbm=power_values,
            acquired_at_utc=acquired_at,
            trace_name=str(event.get("trace_name", "TRAC1")),
            instrument_average=evidence,
        )
        if evidence is not None:
            self._set_live_average_status_text(f"Stored {average_detail}")
        elif self._latest_trace_is_execution_preview and self._instrument_average_preview:
            self._set_live_average_status_text("Start Live to collect an average.")
        self._show_trace(
            trace, update_controls=False, execution_preview=True,
            instrument_average_count=evidence.sweep_count if evidence is not None else None,
        )
        self._update_correction_summary()
        source_points = int(event.get("source_points", len(power_values)))
        kind = str(event.get("preview_kind", "measurement"))
        label = "REFERENCE STORED" if kind == "reference" else "SPECTRUM STORED"
        self.live_indicator.setText(f"●  {label}")
        _set_dynamic_property(self.live_indicator, "liveState", "on")
        detail = f" • {average_detail}" if average_detail else ""
        self.info.setText(
            f"Run Engine confirmed {label.lower()}{detail} • displaying "
            f"{len(power_values)} of {source_points} points • {_format_utc_hms(acquired_at)}"
        )

    def _repolish_execution_indicator(self) -> None:
        self.live_indicator.style().unpolish(self.live_indicator)
        self.live_indicator.style().polish(self.live_indicator)

    def set_execution_controlled(self, controlled: bool) -> None:
        self._execution_controlled = controlled
        if controlled:
            self._timer.stop()
            self._background_config_timer.stop()
            self._background_config_pending = None
            self._discard_pending_spectrum_for_stop()
            self._reference_stream_owned = False
            self._pending_reference_kind = None
            self._manual_trace_deadline_monotonic = None
            self._live_transition_pending = False
            if self._correction_workspace_running():
                self.correction_workspace.stop_acquisition()
            if self._live_average_active:
                self._stop_rolling_average()
            if self._averaging_active:
                self._finish_temporal_averaging(resume_live=False)
            if self._transient_recording_active:
                self._stop_transient_recording(completed=False, resume_live=False, release_stream=False)
            self._transient_recording_stream_owned = False
            self._transient_recording_resume_live = False
            self._resume_live_after_averaging = False
            self.live.setText("Start Live")
            if self._page_state not in {AnritsuPageState.DISCONNECTED, AnritsuPageState.ERROR}:
                self._set_page_state(AnritsuPageState.IDLE)
        self.execution_badge.setVisible(controlled)
        self._apply_page_state()
        if not controlled and not self._timer.isActive() and not self._latest_trace_is_execution_preview:
            self._set_live_indicator("off")

    def _update_anritsu_hardware_limits(self, options: tuple[str, ...]) -> None:
        frequency_option = frequency_option_for(options)
        if options:
            option_text = ", ".join(options)
            preamplifier = (
                "installed option detected"
                if ANRITSU_PREAMPLIFIER_OPTIONS.intersection(options)
                else "no preamplifier option reported"
            )
            self.hardware_option_info.setText(
                f"Detected in hardware catalog: {option_text} | Preamplifier: {preamplifier}."
            )
        else:
            self.hardware_option_info.setText(
                "Hardware options: waiting for connection, or the hardware catalog is unavailable."
            )
        if frequency_option is None:
            frequency_text = (
                "Frequency: option dependent (040: 3.7 GHz, 041: 6.1 GHz, "
                "043: 13.6 GHz, 044: 26.6 GHz, 045: 43.1 GHz)."
            )
            default_sweep_text = "option-dependent"
        else:
            frequency_text = (
                f"Frequency option {frequency_option.code}: documented displayed range "
                f"-100 MHz to {frequency_option.maximum_stop_hz / 1e9:g} GHz."
            )
            default_sweep_text = f"{frequency_option.default_sweep_time_s * 1e3:g} ms"
        self.hardware_range_info.setText(
            f"{frequency_text}\n"
            "Reference level: -120 to +50 dBm (0.01 dB resolution) | "
            "RF attenuation: 0 to 60 dB (2 dB steps).\n"
            "RBW: 1 Hz to 31.25 MHz | VBW: 1 Hz to 10 MHz or OFF | "
            "Input impedance: 50 or 75 ohm.\n"
            f"Sweep time: 1 ms to 1000 s in frequency mode; default for this option: "
            f"{default_sweep_text}. Zero Span: 1 us to 1000 s.\n"
            "Trace points: 11, 21, 41, 51, 101, 201, 251, 401, 501, 1001, 2001, "
            "5001, 10001 | Device averaging: 2 to 9999.\n"
            "Application polling: 10 ms to 5 s | Application averaging: 1 to 9999. "
            "Configured safety badges above may intentionally be stricter."
        )
        self._hardware_details_text = (
            "Detected hardware options\n"
            f"{self.hardware_option_info.text()}\n\n"
            "Documented instrument limits\n"
            f"{self.hardware_range_info.text()}"
        )
        if self._trace_diagnostics_dialog is not None:
            self._trace_diagnostics_dialog.set_hardware_details(
                self._hardware_details_text
            )

    def _show_anritsu_hardware_info(self) -> None:
        dialog = self._trace_diagnostics_dialog
        if dialog is None:
            dialog = _AnritsuTraceDiagnosticsDialog(self)
            dialog.closed.connect(self._trace_diagnostics_closed)
            self._trace_diagnostics_dialog = dialog
        dialog.set_hardware_details(self._hardware_details_text)
        if self._instrument_average_preview:
            dialog.show_raw_paused()
        elif self._latest_trace is not None:
            dialog.set_trace(
                self._latest_trace,
                received_frame=self._received_trace_count,
            )
        self._present_floating_window(dialog, sync_topmost=True)

    def _trace_diagnostics_closed(self) -> None:
        self._trace_diagnostics_dialog = None

    def _spectrum_config_from_form(self) -> SpectrumConfig:
        config = self.configuration_panel.spectrum_config("TRAC1")
        if self._capabilities is not None and not self._advanced_firmware_qualified():
            return replace(
                config,
                rbw_auto=None,
                rbw_hz=None,
                vbw_auto=None,
                vbw_hz=None,
                vbw_mode=None,
            )
        return config

    def _configure_from_form(self, *, then: str | None = None) -> bool:
        try:
            config = self._spectrum_config_from_form()
            validate_anritsu_spectrum(
                self._station_settings.anritsu.safety,
                start_hz=config.start_hz,
                stop_hz=config.stop_hz,
                reference_level_dbm=config.reference_level_dbm,
                points=config.points,
            )
        except (ConfigurationError, QuantityError, SafetyViolation, TypeError) as exc:
            self.banner.show_message(f"Invalid spectrum settings: {exc}", severity="error")
            return False
        self._pending_after_spectrum_configuration = then
        self._controller.call("configure", config)
        return True

    def configure(self) -> None:
        self._set_page_state(AnritsuPageState.CONFIGURING)
        if not self._configure_from_form():
            self._set_page_state(AnritsuPageState.ERROR)

    def read_configuration_from_instrument(self) -> None:
        self.status.emit("Anritsu current-configuration read requested")
        self._controller.call("read_configuration")

    def read_and_save_configuration_from_instrument(self) -> None:
        self._save_readback_pending = True
        self.status.emit("Anritsu read-only settings import requested")
        self._controller.call("read_configuration")

    def _clear_readback_dialog(self, dialog: AnritsuReadbackDialog | None = None) -> None:
        if dialog is None or self._readback_dialog is dialog:
            self._readback_dialog = None

    def _show_full_readback_dialog(
        self, readback: AnritsuFullConfigurationReadback
    ) -> None:
        previous = self._readback_dialog
        self._readback_dialog = None
        if previous is not None:
            try:
                previous.close()
            except RuntimeError:
                pass
        form_values = self._current_form_comparison_values()
        dialog = AnritsuReadbackDialog(readback, form_values, None)
        _configure_floating_window(dialog, self, stay_on_top=False)

        def apply_and_compare(callback, *args):
            try:
                callback(*args)
                actual = self._current_form_comparison_values()
            except (ConfigurationError, QuantityError, ValueError, TypeError) as exc:
                self.status.emit(f"Hardware values could not be copied to the form: {exc}")
                actual = {}
            dialog.refresh_form_values(actual)

        dialog.assign_requested.connect(
            lambda key, value: apply_and_compare(self._apply_readback_parameter, key, value)
        )
        dialog.assign_all_requested.connect(
            lambda value: apply_and_compare(self._apply_all_readback_parameters, value)
        )
        dialog.finished.connect(lambda _res, dlg=dialog: self._clear_readback_dialog(dlg))
        dialog.destroyed.connect(lambda _obj=None, dlg=dialog: self._clear_readback_dialog(dlg))
        self._readback_dialog = dialog
        self._present_floating_window(dialog, sync_topmost=True)

    def _current_form_comparison_values(self) -> dict[str, object]:
        try:
            start_hz, stop_hz = self._spectrum_frequency_bounds()
            center_hz: object = (start_hz + stop_hz) / 2.0
            span_hz: object = stop_hz - start_hz
            start_value: object = start_hz
            stop_value: object = stop_hz
        except (ConfigurationError, QuantityError, TypeError, ValueError):
            start_value = stop_value = center_hz = span_hz = "invalid"
        try:
            ref_dbm: object = parse_quantity(self.reference.text(), DIMENSION_DBM).si_value
        except (ConfigurationError, QuantityError, TypeError, ValueError):
            ref_dbm = "invalid"
        try:
            points: object = int(self.points.currentData() or 1001)
        except (TypeError, ValueError):
            points = "invalid"
        rbw_auto = self.rbw_mode.currentData() == "auto"
        rbw_hz: object = None
        if not rbw_auto:
            try:
                rbw_hz = parse_quantity(self.rbw.text(), DIMENSION_FREQUENCY).si_value
            except (ConfigurationError, QuantityError, TypeError, ValueError):
                rbw_hz = "invalid"
        vbw_auto = self.vbw_auto.currentData() == "auto"
        vbw_mode = str(self.vbw_mode.currentData() or "VID")
        vbw_hz: object = None
        if self.vbw_auto.currentData() == "manual":
            try:
                vbw_hz = parse_quantity(self.vbw.text(), DIMENSION_FREQUENCY).si_value
            except (ConfigurationError, QuantityError, TypeError, ValueError):
                vbw_hz = "invalid"
        avg_count = self.average_count.value()
        detector_raw = (
            self.advanced_detector.currentData()
            if self._advanced_dialog_instance is not None
            else None
        )
        return {
            "start_hz": start_value,
            "stop_hz": stop_value,
            "center_hz": center_hz,
            "span_hz": span_hz,
            "reference_level_dbm": ref_dbm,
            "points": points,
            "rbw_auto": rbw_auto,
            "rbw_hz": rbw_hz,
            "vbw_auto": vbw_auto,
            "vbw_mode": vbw_mode,
            "vbw_hz": vbw_hz,
            "detector": (
                normalize_anritsu_detector(str(detector_raw))
                if detector_raw
                else normalize_anritsu_detector(
                    str(self.configuration_panel._settings.anritsu.safety.defaults.get("detector", "NORM"))
                )
            ),
            "average_count": avg_count,
        }

    def _apply_readback_parameter(self, parameter: str, value: object) -> None:
        if parameter in {"start_hz", "stop_hz", "center_hz", "span_hz"}:
            start, stop = self._spectrum_frequency_bounds()
            requested = float(value)
            if parameter == "start_hz":
                start = requested
            elif parameter == "stop_hz":
                stop = requested
            elif parameter == "center_hz":
                half_span = (stop - start) / 2
                start, stop = requested - half_span, requested + half_span
            else:
                center = (start + stop) / 2
                start, stop = center - requested / 2, center + requested / 2
            if not (math.isfinite(start) and math.isfinite(stop) and 0 <= start < stop):
                raise ValueError("Copied frequency must leave finite, non-negative, increasing bounds.")
            self._set_frequency_bounds(start, stop)
        elif parameter == "reference_level_dbm":
            self.reference.setText(f"{float(value):.9g} dBm")
        elif parameter == "points":
            index = self.points.findData(int(value))
            if index >= 0:
                self.points.setCurrentIndex(index)
        elif parameter == "rbw_auto":
            idx = self.rbw_mode.findData("auto" if value else "manual")
            if idx >= 0:
                self.rbw_mode.setCurrentIndex(idx)
        elif parameter == "rbw_hz" and value is not None:
            self.rbw.setText(format_quantity_auto(float(value), DIMENSION_FREQUENCY))
        elif parameter == "vbw_auto":
            idx = self.vbw_auto.findData("auto" if value else "manual")
            if idx >= 0:
                self.vbw_auto.setCurrentIndex(idx)
        elif parameter == "vbw_mode":
            idx = self.vbw_mode.findData(str(value).upper())
            if idx >= 0:
                self.vbw_mode.setCurrentIndex(idx)
        elif parameter == "vbw_hz":
            if value is None:
                if self.vbw_auto.findData("off") < 0:
                    self.vbw_auto.addItem("Off", userData="off")
                self.vbw_auto.setCurrentIndex(self.vbw_auto.findData("off"))
            else:
                self.vbw.setText(format_quantity_auto(float(value), DIMENSION_FREQUENCY))
        elif parameter == "detector":
            if self._advanced_dialog_instance is not None:
                idx = self.advanced_detector.findData(normalize_anritsu_detector(str(value)))
                if idx >= 0:
                    self.advanced_detector.setCurrentIndex(idx)
        elif parameter == "average_count":
            self.average_count.setValue(int(value))

    def _apply_all_readback_parameters(
        self, readback: AnritsuFullConfigurationReadback
    ) -> None:
        self.configuration_panel.load_snapshot(readback)
        if self._advanced_dialog_instance is not None:
            idx = self.advanced_detector.findData(normalize_anritsu_detector(readback.detector))
            if idx >= 0:
                self.advanced_detector.setCurrentIndex(idx)
        if readback.average_count > 0:
            self.average_count.setValue(readback.average_count)
        self.banner.show_message(
            "All compatible hardware parameters copied to the form.",
            severity="success",
        )

    def _confirm_full_settings_readback(
        self, readback: AnritsuFullConfigurationReadback
    ) -> None:
        basic = AnritsuConfigurationSnapshot(
            start_hz=readback.start_hz,
            stop_hz=readback.stop_hz,
            reference_level_dbm=readback.reference_level_dbm,
            points=readback.points,
            instrument_mode=readback.instrument_mode,
        )
        advanced = AdvancedSpectrumSnapshot(
            rbw_auto=readback.rbw_auto,
            rbw_hz=readback.rbw_hz,
            vbw_mode="auto" if readback.vbw_auto else "off" if readback.vbw_hz is None else "manual",
            vbw_filter_mode=readback.vbw_mode,
            vbw_hz=readback.vbw_hz,
            detector=readback.detector,
            attenuation_auto=readback.attenuation_auto,
            attenuation_db=readback.attenuation_db,
            preamplifier_enabled=readback.preamplifier_enabled,
            sweep_time_auto=readback.sweep_time_auto,
            sweep_time_s=readback.sweep_time_s,
            instrument_mode=readback.instrument_mode,
            timing_context=readback.timing_context,
        )
        now_utc = self._last_full_readback_recorded_at or datetime.now(UTC)
        self._last_configuration = basic
        self._last_advanced_configuration = advanced
        self._last_configuration_recorded_at = now_utc
        self._last_advanced_recorded_at = now_utc
        self._confirm_settings_readback()

    def _confirm_settings_readback(self) -> None:
        basic = self._last_configuration
        if basic is None:
            return
        advanced = self._last_advanced_configuration
        lines = [
            f"Start: {format_quantity_auto(basic.start_hz, DIMENSION_FREQUENCY)}",
            f"Stop: {format_quantity_auto(basic.stop_hz, DIMENSION_FREQUENCY)}",
            f"Reference level: {basic.reference_level_dbm:.9g} dBm",
            f"Sweep points: {basic.points}",
        ]
        if advanced is not None:
            lines.extend(
                (
                    f"RBW: {'AUTO' if advanced.rbw_auto else format_quantity_auto(advanced.rbw_hz, DIMENSION_FREQUENCY)}",
                    f"VBW: {advanced.vbw_mode.upper() if advanced.vbw_hz is None else format_quantity_auto(advanced.vbw_hz, DIMENSION_FREQUENCY)}",
                    f"Detector: {advanced.detector}",
                    f"Attenuation: {'AUTO' if advanced.attenuation_auto else f'{advanced.attenuation_db:.9g} dB'}",
                    f"Preamplifier: {'ON' if advanced.preamplifier_enabled else 'OFF'}",
                    f"Sweep time: {'AUTO' if advanced.sweep_time_auto else format_quantity_auto(advanced.sweep_time_s, DIMENSION_TIME)}",
                )
            )
        answer = QMessageBox.question(
            self,
            "Save Anritsu readback",
            "The following values were read using SCPI queries only:\n\n"
            + "\n".join(lines)
            + "\n\nSave them as acquisition defaults in settings.yml? "
            "Safety limits and the instrument will not be changed.",
            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save,
        )
        if answer == QMessageBox.StandardButton.Save:
            self.settings_readback_requested.emit(basic, advanced)
        else:
            self.status.emit("Anritsu settings import canceled; settings.yml unchanged")

    def read_once(self) -> None:
        if self._execution_controlled or self._fetch_pending or self._page_state not in {AnritsuPageState.IDLE, AnritsuPageState.ERROR}:
            return
        self._set_page_state(AnritsuPageState.ACQUIRING_SPECTRUM)
        self.info.setText("Acquiring fresh spectrum…")
        self.status.emit("Anritsu fresh-spectrum acquisition started")
        self._fetch_pending = True
        self._fetch_started_monotonic = time.monotonic()
        self._manual_trace_deadline_monotonic = time.monotonic() + 5.0
        self._controller.call("single_sweep", "TRAC1")

    def _abort_spectrum_acquisition(self) -> None:
        self.prepare_acquisition_stop()
        self._controller.call("abort_acquisition")

    def prepare_acquisition_stop(self) -> None:
        """Release UI acquisition immediately while the worker confirms a stop."""

        self._timer.stop()
        self._discard_pending_spectrum_for_stop()
        self._reference_stream_owned = False
        self._pending_reference_kind = None
        self._manual_trace_deadline_monotonic = None
        self._live_transition_pending = True
        if self._averaging_active:
            self._finish_temporal_averaging(resume_live=False)
        if self._transient_recording_active:
            self._stop_transient_recording(completed=False, resume_live=False, release_stream=False)
        if self._correction_workspace_running():
            self.correction_workspace.stop_acquisition()
        if self._page_state is AnritsuPageState.DISCONNECTED:
            return
        self.live.setText("Stopping…")
        self._set_live_indicator("stopping")
        self._set_page_state(AnritsuPageState.STOPPING)

    def _discard_pending_spectrum_for_stop(self) -> None:
        if self._fetch_pending:
            self._pending_fetch_discard = "stopped"

    def _ignore_stopped_spectrum_response(self, operation: str) -> bool:
        if (self._pending_fetch_discard != "stopped"
                or operation not in _TRACE_FETCH_OPERATIONS | _INSTRUMENT_AVERAGE_OPERATIONS):
            return False
        self._pending_fetch_discard = None
        self._fetch_pending = False
        self._fetch_started_monotonic = None
        self._apply_page_state()
        if self._transient_recording_active and not self._live_transition_pending:
            QTimer.singleShot(0, self._request_next_transient_frame)
        return True

    def _retry_manual_current_trace(self) -> None:
        if self._manual_trace_deadline_monotonic is None or self._timer.isActive() or self._live_transition_pending:
            return
        self._request_trace()

    def _request_trace(self, *, fast: bool = True) -> bool:
        operation = "fetch_current_trace_fast" if fast else "fetch_current_trace"
        if fast and self._synchronized_live:
            operation = "poll_synchronized_live"
        return self._request_spectrum_operation(operation, "TRAC1")

    def _request_spectrum_operation(self, operation: str, payload: object) -> bool:
        if self._execution_controlled:
            return False
        if self._fetch_pending:
            self._coalesced_timer_ticks += 1
            return False
        self._fetch_pending = True
        self._fetch_started_monotonic = time.monotonic()
        self._controller.call(operation, payload)
        return True

    def toggle_live(self) -> None:
        if self._execution_controlled:
            return
        if self._live_transition_pending:
            return
        if self._timer.isActive():
            self._timer.stop()
            self._discard_pending_spectrum_for_stop()
            self._live_transition_pending = True
            self.live.setText("Stopping…")
            self._set_live_indicator("stopping")
            self._set_page_state(AnritsuPageState.STOPPING)
            self._controller.call("stop_live")
            return
        if self._pending_fetch_discard is not None:
            return
        self._live_transition_pending = True
        self._manual_trace_deadline_monotonic = None
        self.live.setText("Starting…")
        if not self._resume_live_after_averaging:
            self._spectrogram_buffer.reset_processing()
            self._preview_statistics = None
        self._set_live_indicator("starting")
        self._set_page_state(AnritsuPageState.STARTING_LIVE)
        self._timer.setInterval(self.refresh.value())
        # The adapter chooses Continuous reads or completed Trigger/Gate sweeps.
        self._controller.call("start_live", True)

    def _set_live_indicator(self, state: str, frame: int | None = None) -> None:
        labels = {
            "off": "●  LIVE OFF",
            "starting": "●  LIVE STARTING…",
            "on": "●  LIVE ON",
            "paused": "●  LIVE PAUSED",
            "stopping": "●  LIVE STOPPING…",
        }
        text = labels.get(state, labels["off"])
        if state == "on" and frame is not None:
            hardware = self._instrument_live_target is not None
            text += f"  •  {'BLOCK' if hardware else 'FRAME'} {frame}"
            if self._frame_intervals_s:
                mean_interval = sum(self._frame_intervals_s[-20:]) / len(
                    self._frame_intervals_s[-20:]
                )
                if mean_interval > 0:
                    text += f"  •  {1.0 / mean_interval:.2f} {'blocks/s' if hardware else 'FPS'}"
            if self._transfer_durations_s:
                text += f"  •  {self._transfer_durations_s[-1] * 1e3:.0f} ms {'capture' if hardware else 'VISA'}"
        self.live_indicator.setText(text)
        _set_dynamic_property(self.live_indicator, "liveState", state)

    def _on_refresh_interval_changed(self, value: int) -> None:
        if self._timer.isActive():
            self._timer.setInterval(value)

    def fetch_live(self) -> None:
        if self._live_transition_pending or not self._timer.isActive():
            return
        target = self._instrument_live_target
        if target is None:
            if self._request_trace() and self._timer.isActive():
                self._timer.start()  # Pace the next read from this dispatch.
        elif self._request_spectrum_operation("instrument_average_live", target):
            goal = (f"{target.frame_count} sweeps" if target.frame_count is not None
                    else f"{target.duration_s:g} s nominal")
            status_text = f"Measuring Anritsu block {self._live_frame_count + 1} · {goal}"
            self._set_live_average_status_text(status_text)
            if self._spectrum_window is not None and not self._spectrum_window.spectrum.frozen:
                self._spectrum_window.status.setText(status_text)
            self._update_correction_summary()

    def start_averaging(self) -> None:
        self._start_temporal_averaging("spectrum")

    def start_reference_averaging(self) -> None:
        if not self._confirm_reference_replacement("averaged"):
            return
        self._start_temporal_averaging("reference")

    def _selected_device_average(self, controls: AveragingTargetControls) -> InstrumentAverageTarget | None:
        if controls.backend.currentData() != "instrument":
            return None
        frames, seconds = controls.target()
        if seconds is not None:
            timeout = parse_quantity(
                self._station_settings.anritsu.acquisition.operation_complete_timeout, DIMENSION_TIME,
            ).si_value
            if seconds >= timeout:
                raise ValueError(f"Choose a target below the analyzer acquisition timeout of {timeout:g} s.")
            return InstrumentAverageTarget(duration_s=float(seconds))
        return InstrumentAverageTarget(frame_count=frames)

    def _start_rolling_average(self) -> None:
        if (self._live_average_active or self._averaging_active or self._execution_controlled
                or self._live_transition_pending or self._pending_fetch_discard is not None or not self._timer.isActive()
                or self._page_state != AnritsuPageState.LIVE):
            return
        try:
            self._instrument_live_target = self._selected_device_average(self.live_average_target)
        except ValueError as exc:
            self._set_live_average_status_text(str(exc))
            return
        if self._instrument_live_target is None:
            self._rolling_average = RollingPowerAverage(*self.live_average_target.target())
            self._set_live_average_status_text("Waiting for the next Live read…")
        else:
            self._rolling_average_trace = None
            self._reset_live_average_history()
            if self._trace_diagnostics_dialog is not None:
                self._trace_diagnostics_dialog.show_raw_paused()
            self._set_live_average_status_text("Acquiring the first Anritsu average…")
            self._refresh_spectrum_display()
            self.fetch_live()
        self._apply_page_state()
        self._update_correction_summary()

    def _stop_rolling_average(self, message: str = "Average off · showing the current spectrum.") -> None:
        if self._instrument_live_target is not None:
            self._instrument_live_target = None
            if self._fetch_pending and self._pending_fetch_discard is None:
                self._pending_fetch_discard = "cancelled_average"
            if self._rolling_average_trace is not None:
                evidence = self._rolling_average_trace.instrument_average
                message = f"Last Anritsu average · {evidence.sweep_count} sweeps."
            else:
                self._reset_live_average_history()
        elif not self._instrument_average_preview:
            self._rolling_average_trace = None
        self._rolling_average = None
        self._set_live_average_status_text(message)
        self._invalidate_analysis_results()
        self._apply_page_state()
        self._update_correction_summary()
        self._display_controls_changed(auto_range=True)

    def _reset_live_average_history(self) -> None:
        # Each spectrogram row comes from the same type of acquisition.
        self._spectrogram_buffer.clear()
        self._invalidate_spectrogram_filters()
        self._invalidate_analysis_results()
        self._frame_intervals_s.clear()
        self._transfer_durations_s.clear()
        self._last_frame_monotonic = None
        self._last_live_signature = None
        self._live_frame_count = 0
        hardware = self._instrument_average_preview
        label = "Anritsu averages + filters" if hardware else "Raw input + filters"
        self.spectrogram_source.setItemText(self.spectrogram_source.findData("raw"), label)
        if self._spectrogram_window is not None:
            source = self._spectrogram_window.source
            source.setItemText(source.findData("raw"), label)
        if self._spectrum_window is not None:
            source = self._spectrum_window.spectrogram_source
            source.setItemText(source.findData("raw"), label)
        if self._timer.isActive():
            self._set_live_indicator("on")
        self._refresh_spectrogram_display()

    def _clear_completed_instrument_preview(self) -> None:
        if self._instrument_live_target is None and self._instrument_average_preview:
            self._rolling_average_trace = None
            self._reset_live_average_history()
            if self._timer.isActive() and self._rolling_average is None:
                self._set_live_average_status_text(
                    "Choose the number of frames or seconds, then start averaging."
                )

    def _add_rolling_average_frame(self, frame: SpectrumTrace, received_at: float) -> None:
        average = self._rolling_average
        self._clear_completed_instrument_preview()
        previous = self._rolling_average_trace
        if previous is not None and (
            previous.configuration_generation != frame.configuration_generation
            or (previous.frequencies_hz is not frame.frequencies_hz
                and not frequency_grids_match(previous.frequencies_hz, frame.frequencies_hz))
        ):
            average.clear()
        try:
            mean_dbm = average.add(frame.powers_dbm, received_at)
        except ValueError as exc:
            message = f"Live average stopped · {exc}"
            self._stop_rolling_average(message)
            self.status.emit(message)
            return
        if previous is None:
            # A reference-processed single sweep and rolling mean share a
            # display key. Drop outstanding results from the old input.
            self._invalidate_analysis_results()
        window = f"{average.frames} reads" if average.seconds is None else f"{average.seconds:g} s"
        window_id = f"{average.frames}frames" if average.seconds is None else f"{average.seconds:g}s"
        self._rolling_average_trace = replace(
            frame, powers_dbm=tuple(mean_dbm), trace_name=f"{frame.trace_name}_LIVE_AVG{average.count}_rolling_{window_id}",
        )
        self._set_live_average_status_text(
            f"Last {window} · {average.count} reads in buffer · {average.span_s:.1f} s of data"
        )
        self._update_correction_summary()

    def _start_temporal_averaging(self, destination: str) -> None:
        if (self._averaging_active or self._live_transition_pending or self._reference_stream_owned
                or self._execution_controlled or self._correction_workspace_running()):
            return
        if destination == "reference":
            try:
                self._instrument_reference_target = self._selected_device_average(self.reference_average_target)
            except ValueError as exc:
                self.reference_average_status.setText(str(exc))
                return
        target, seconds = (self.reference_average_target.target() if destination == "reference"
                           else (self.average_count.value(), None))
        if destination == "reference" and self._timer.isActive():
            self._paused_instrument_live_target = self._instrument_live_target
        self._resume_live_after_averaging = self._timer.isActive() or self._resume_live_after_averaging
        if self._resume_live_after_averaging:
            self._timer.stop()
            self._set_live_indicator("paused")
        self._averager.reset()
        self._averaging_active = True
        self._averaging_source_trace = None
        self._averaging_destination = destination
        self._averaging_start_monotonic = time.monotonic()
        self._averaging_target_count = target
        self._averaging_target_seconds = seconds
        self._averaging_first_frame_at = None
        self._latest_average_frame = None
        if destination == "reference":
            self._reset_average_frame_deadline()
            self.reference_average_progress.show()
        self._set_page_state(AnritsuPageState.AVERAGING_REFERENCE if destination == "reference"
                             else AnritsuPageState.AVERAGING_SIGNAL)
        _progress, status = self._average_widgets()
        self._set_average_progress(0, f"0 / {target}" if seconds is None else f"0 / {seconds} s",
                                   maximum=target if seconds is None else seconds)
        count_unit = "sweeps" if self._instrument_reference_target is not None else "frames"
        seconds_unit = "s nominal" if self._instrument_reference_target is not None else "s"
        target_text = f"{target} {count_unit}" if seconds is None else f"{seconds} {seconds_unit}"
        label = "reference" if destination == "reference" else "spectrum"
        if self._instrument_reference_target is not None:
            status.setText(f"Anritsu reference average · {target_text} · waiting for the completed block…")
        else:
            status.setText(f"Averaging {label}: 0 / {target} spectra…" if seconds is None and destination == "spectrum"
                           else f"Averaging {label}: {target_text} · waiting for a new Trace A frame…")
        self.info.setText(status.text())
        self.status.emit(f"Anritsu temporal averaging started: {label}, {target_text}")
        if destination == "reference" and not self._resume_live_after_averaging and self._instrument_reference_target is None:
            self._reference_stream_owned = True
            self._live_transition_pending = True
            self._controller.call("start_live", True)
        else:
            self._request_next_average_frame()

    def cancel_averaging(self) -> None:
        self._finish_temporal_averaging(resume_live=True)
        self.info.setText("Averaging canceled; completed spectra were not modified.")
        self.status.emit("Anritsu temporal averaging canceled")

    def _average_widgets(self):
        if self._averaging_destination == "reference":
            return self.reference_average_progress, self.reference_average_status
        return self.average_progress, self.average_stats_label

    def _set_average_progress(self, value: int, text: str, *, maximum: int | None = None) -> None:
        primary, _status = self._average_widgets()
        bars = (primary, self.average_progress) if self._averaging_destination == "reference" else (primary,)
        for bar in bars:
            if maximum is not None:
                bar.setRange(0, maximum)
            bar.setValue(value)
            bar.setFormat(text)

    def _finish_timed_average(self) -> None:
        if not self._averaging_active or self._averaging_first_frame_at is None or self._averaging_target_seconds is None:
            return
        elapsed = time.monotonic() - self._averaging_first_frame_at
        remaining = self._averaging_target_seconds - elapsed
        if remaining > 0:
            self._averaging_deadline_timer.start(math.ceil(remaining * 1_000))
        else:
            self._complete_temporal_average(elapsed)

    def _finish_temporal_averaging(self, *, resume_live: bool, completed: bool = False) -> None:
        if self._averaging_active and self._fetch_pending and self._pending_fetch_discard is None:
            # The worker may still deliver this request after Cancel/Start.
            # Keep the fetch slot occupied until its terminal response arrives.
            self._pending_fetch_discard = "cancelled_average"
        was_live = self._resume_live_after_averaging
        should_resume_live = was_live and resume_live and not self._live_transition_pending
        reference = self._averaging_destination == "reference"
        paused_target, self._paused_instrument_live_target = self._paused_instrument_live_target, None
        if self._averaging_active and not completed:
            _progress, status = self._average_widgets()
            if self._instrument_reference_target is not None:
                status.setText("Anritsu reference average canceled.")
            else:
                count = self._averager.count
                target = f" / {self._averaging_target_count}" if self._averaging_target_seconds is None else ""
                status.setText(f"Averaging cancelled at {count}{target} spectra.")
        self._averaging_deadline_timer.stop()
        self._averaging_active = False
        self._averaging_destination = None
        self._instrument_reference_target = None
        self._averaging_start_monotonic = None
        self._averaging_target_seconds = None
        self._averaging_first_frame_at = None
        self._latest_average_frame = None
        self._resume_live_after_averaging = should_resume_live
        self._averager.reset()
        self._averaging_source_trace = None
        self._average_frame_deadline = None
        if reference and self._reference_stream_owned and not self._execution_controlled:
            self._live_transition_pending = True
            self._set_page_state(AnritsuPageState.STOPPING)
            self._controller.call("stop_live")
            return
        if reference and should_resume_live:
            self._resume_live_after_averaging = False
            self._instrument_live_target = paused_target
            if paused_target is not None:
                self._set_live_average_status_text("Waiting for the next Anritsu average…")
                self._reset_live_average_history()
            self._timer.start(self.refresh.value())
            self._set_live_indicator("on", self._live_frame_count)
            self._set_page_state(AnritsuPageState.LIVE)
            return
        if was_live:
            self.live.setText("Start Live")
            self._set_live_indicator("off")
        self._set_page_state(AnritsuPageState.IDLE)
        if should_resume_live and not self._fetch_pending:
            self.toggle_live()

    def _request_next_average_frame(self) -> None:
        if self._execution_controlled or not self._averaging_active or self._fetch_pending or self._live_transition_pending:
            return
        if self._averaging_destination == "reference":
            if self._instrument_reference_target is not None:
                self._request_spectrum_operation("instrument_average", self._instrument_reference_target)
                return
            if self._average_frame_deadline is not None and time.monotonic() >= self._average_frame_deadline:
                self._error("fetch_current_trace_fast", "No new distinct reference frame before the acquisition timeout.")
                return
            self._request_trace()
            return
        if not self._single_sweep_configured:
            self._finish_temporal_averaging(resume_live=False)
            QMessageBox.warning(
                self,
                "Temporal averaging",
                "Temporal averaging requires the qualified single-sweep protocol.",
            )
            return
        self._fetch_pending = True
        self._fetch_started_monotonic = time.monotonic()
        self._controller.call("unaveraged_sweep", "TRAC1")

    def _handle_temporal_frame(self, operation: str, frame: SpectrumTrace, now: float) -> None:
        destination = self._averaging_destination
        continuous = destination == "reference"
        expected = _LIVE_FRAME_OPERATIONS if continuous else {"unaveraged_sweep"}
        if operation not in expected:
            self._request_next_average_frame()
            return
        seconds = self._averaging_target_seconds
        first = self._averaging_first_frame_at
        if seconds is not None and first is not None and now - first >= seconds:
            self._complete_temporal_average(now - first)
            return
        try:
            anchor = self._averaging_source_trace
            frequencies = frame.frequencies_hz
            shared_grid = anchor is not None and frequencies is anchor.frequencies_hz
            if len(frequencies) != len(frame.powers_dbm) or (not shared_grid and (
                    not all(math.isfinite(value) for value in frequencies)
                    or any(right <= left for left, right in pairwise(frequencies)))):
                raise ValueError("Spectrum frequency grid is invalid.")
            if anchor is not None and (
                frame.configuration_generation != anchor.configuration_generation
                or frame.trace_name != anchor.trace_name
                or (not shared_grid and not frequency_grids_match(anchor.frequencies_hz, frequencies))
            ):
                raise ValueError("Analyzer configuration or frequency grid changed during averaging; acquire a new series.")
            if operation == "fetch_current_trace_fast" and (
                anchor is None or np.array_equal(frame.powers_dbm, anchor.powers_dbm)
            ):
                # A first buffer read establishes the baseline. Equal data
                # cannot be proven to be another sweep with this protocol.
                self._averaging_source_trace = frame
                if seconds is not None and first is not None:
                    self._update_averaging_progress(count=self._averager.count, elapsed=now - first)
                QTimer.singleShot(0, self._request_next_average_frame)
                return
            count = self._averager.add(frame.powers_dbm)
        except ValueError as exc:
            _progress, status = self._average_widgets()
            self._finish_temporal_averaging(resume_live=continuous)
            status.setText(f"Averaging stopped: {exc}")
            self.info.setText(status.text())
            self.status.emit(f"Anritsu {status.text()}")
            return

        if first is None:
            self._averaging_first_frame_at = now
            if seconds is not None:
                self._averaging_deadline_timer.start(seconds * 1_000)
        if anchor is None or continuous:
            self._averaging_source_trace = frame
        self._latest_average_frame = frame
        if continuous:
            self._reset_average_frame_deadline()
        elapsed = now - (self._averaging_first_frame_at if seconds is not None else self._averaging_start_monotonic)
        if seconds is None and count >= self._averaging_target_count:
            self._complete_temporal_average(elapsed)
            return

        self._update_averaging_progress(count=count, elapsed=elapsed)
        QTimer.singleShot(0, self._request_next_average_frame)

    def _update_averaging_progress(self, *, count: int, elapsed: float) -> None:
        _progress, status = self._average_widgets()
        seconds = self._averaging_target_seconds
        if seconds is None:
            self._set_average_progress(count, f"{count} / {self._averaging_target_count}")
            message = f"{count} / {self._averaging_target_count} spectra · {elapsed:.1f} s"
        else:
            self._set_average_progress(int(elapsed), f"{elapsed:.1f} / {seconds} s")
            message = f"{elapsed:.1f} / {seconds} s · {count} spectra"
        status.setText(f"Progress: {message} ({count / max(1e-3, elapsed):.1f}/s)")
        self.info.setText(f"Averaging {self._averaging_destination}: {message}…")

    def _integrated_trace(self, frame: SpectrumTrace, count: int) -> SpectrumTrace:
        destination = self._averaging_destination
        kind = "LIVE_REFAVG" if destination == "reference" else "AVG"
        seconds = self._averaging_target_seconds
        suffix = f"_{seconds}s" if seconds is not None else ""
        return replace(frame, powers_dbm=self._averager.result(), trace_name=f"{frame.trace_name}_{kind}{count}{suffix}")

    def _complete_temporal_average(self, elapsed: float) -> None:
        frame = self._latest_average_frame
        count = self._averager.count
        if frame is None or not count:
            return
        destination = self._averaging_destination
        trace = self._integrated_trace(frame, count)
        progress, status = self._average_widgets()
        self._set_average_progress(progress.maximum(), f"{self._averaging_target_seconds} s"
                                   if self._averaging_target_seconds is not None else f"{count} / {self._averaging_target_count}")
        stats = f"{count} spectra taken in {elapsed:.1f} s ({count / max(1e-3, elapsed):.1f}/s)"
        status.setText(f"Completed: {stats}")
        self._latest_trace = frame
        if destination == "reference":
            self._set_reference(self._build_reference(trace, kind="averaged", count=count))
        else:
            self._averaged_trace = trace
            self._display_revision += 1
            self._invalidate_analysis_results()
            self.show_average.setChecked(True)
        self._finish_temporal_averaging(resume_live=True, completed=True)
        label = "reference" if destination == "reference" else "spectrum"
        completion = f"Averaged {label} completed: {stats}"
        self.info.setText(completion)
        self.status.emit(f"Anritsu {completion.lower()}")
        self._refresh_spectrum_display()

    def _reset_average_frame_deadline(self) -> None:
        timeout_s = parse_quantity(
            self._station_settings.anritsu.acquisition.operation_complete_timeout, DIMENSION_TIME
        ).si_value
        self._average_frame_deadline = time.monotonic() + timeout_s

    def capture_current_reference(self) -> None:
        """Use the latest completed frame locally without issuing a VISA query."""

        if self._execution_controlled or self._latest_trace_is_execution_preview:
            return
        trace = self._preview_input_trace
        if trace is None:
            QMessageBox.information(self, "Reference spectrum", "Acquire a spectrum before capturing a reference.")
            return
        evidence = trace.instrument_average
        kind = "averaged" if evidence is not None else "single"
        if not self._confirm_reference_replacement(kind):
            return
        self._set_reference(self._build_reference(trace, kind=kind, count=evidence.sweep_count if evidence else 1))
        self.status.emit("Anritsu current trace stored as reference")

    def acquire_reference_once(self) -> None:
        """Acquire one new, completed sweep before storing a reference."""

        if (self._execution_controlled or self._fetch_pending
                or self._page_state not in {AnritsuPageState.IDLE, AnritsuPageState.ERROR}):
            return
        if not self._confirm_reference_replacement("single"):
            return
        if not self._single_sweep_configured:
            QMessageBox.warning(
                self,
                "Reference spectrum",
                "A fresh reference requires the qualified single-sweep protocol. "
                "Use Start Live and acquire a new frame, or use the current trace explicitly.",
            )
            return
        self._pending_reference_kind = "single"
        self._set_page_state(AnritsuPageState.ACQUIRING_REFERENCE)
        self.info.setText("Acquiring one fresh reference frame…")
        self.status.emit("Anritsu single-reference acquisition started")
        self._fetch_pending = True
        self._fetch_started_monotonic = time.monotonic()
        self._controller.call("unaveraged_sweep", "TRAC1")

    def _confirm_reference_replacement(self, new_kind: str) -> bool:
        current = self._reference_spectrum
        if current is None:
            return True
        existing = (
            f"{current.kind}, {current.average_count} frame(s), "
            f"{current.acquired_at_utc.isoformat()}, {current.points} points"
        )
        answer = QMessageBox.question(
            self,
            "Replace reference?",
            f"Existing reference: {existing}.\n\nReplace it with a new {new_kind} reference?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _build_reference(
        self,
        trace: SpectrumTrace,
        *,
        kind: str,
        count: int,
    ) -> ReferenceSpectrum:
        capabilities = self._capabilities
        firmware = str(getattr(capabilities, "firmware", "") or "")
        options = tuple(getattr(capabilities, "hardware_options", ()) or ())
        reference_level: float | None = (
            self._last_configuration.reference_level_dbm
            if self._last_configuration is not None
            else None
        )
        advanced = self._last_advanced_configuration
        return ReferenceSpectrum(
            trace=trace,
            kind=kind,
            average_count=count,
            acquired_at_utc=trace.acquired_at_utc,
            source_device_idn=self._device_idn,
            firmware=firmware,
            hardware_options=options,
            reference_level_dbm=reference_level,
            advanced_configuration_known=advanced is not None,
            rbw_auto=advanced.rbw_auto if advanced is not None else None,
            rbw_hz=advanced.rbw_hz if advanced is not None else None,
            vbw_mode=advanced.vbw_mode if advanced is not None else "",
            vbw_filter_mode=advanced.vbw_filter_mode if advanced is not None else None,
            vbw_hz=advanced.vbw_hz if advanced is not None else None,
            detector=advanced.detector if advanced is not None else "",
            attenuation_auto=advanced.attenuation_auto if advanced is not None else None,
            attenuation_db=advanced.attenuation_db if advanced is not None else None,
            preamplifier_enabled=(
                advanced.preamplifier_enabled if advanced is not None else None
            ),
            sweep_time_auto=advanced.sweep_time_auto if advanced is not None else None,
            sweep_time_s=advanced.sweep_time_s if advanced is not None else None,
            timing_context=advanced.timing_context if advanced is not None else None,
        )

    def advanced_settings_snapshot(self) -> AdvancedSpectrumSnapshot:
        return replace(
            self.advanced_configuration_panel.settings_snapshot(),
            vbw_filter_mode=str(self.vbw_mode.currentData()),
        )

    def _validate_reference_acquisition_compatibility(
        self, reference: ReferenceSpectrum
    ) -> None:
        """Reject processing when known acquisition conditions are not equivalent."""

        current = self._last_advanced_configuration
        if reference.advanced_configuration_known != (current is not None):
            raise ValueError(
                "Advanced acquisition configuration is known for only one spectrum. "
                "Read the instrument settings and acquire a new reference."
            )
        if not reference.advanced_configuration_known or current is None:
            return
        mismatches: list[str] = []
        if reference.vbw_filter_mode != current.vbw_filter_mode:
            mismatches.append("VBW filter VID/POW")
        if reference.rbw_auto != current.rbw_auto or not math.isclose(
            float(reference.rbw_hz), current.rbw_hz, rel_tol=1e-6, abs_tol=1.0
        ):
            mismatches.append("RBW")
        if reference.vbw_mode != current.vbw_mode:
            mismatches.append("VBW mode")
        elif reference.vbw_mode != "off" and (
            reference.vbw_hz is None
            or current.vbw_hz is None
            or not math.isclose(reference.vbw_hz, current.vbw_hz, rel_tol=1e-6, abs_tol=1.0)
        ):
            mismatches.append("VBW")
        if reference.detector != current.detector:
            mismatches.append("detector")
        if reference.attenuation_auto != current.attenuation_auto or not math.isclose(
            float(reference.attenuation_db),
            current.attenuation_db,
            rel_tol=0.0,
            abs_tol=0.01,
        ):
            mismatches.append("input attenuation")
        if reference.preamplifier_enabled != current.preamplifier_enabled:
            mismatches.append("preamplifier")
        if timing_comparison_key(reference.timing_context) != timing_comparison_key(current.timing_context):
            mismatches.append("Sweep / FFT, RBW filter or Trigger / Gate")
        if reference.sweep_time_auto != current.sweep_time_auto or not math.isclose(
            float(reference.sweep_time_s),
            current.sweep_time_s,
            rel_tol=1e-6,
            abs_tol=1e-6,
        ):
            mismatches.append("sweep time")
        if mismatches:
            raise ValueError(
                "Acquisition settings differ from the reference: " + ", ".join(mismatches) + "."
            )

    def _set_reference(self, reference: ReferenceSpectrum) -> None:
        self._reference_spectrum = reference
        self._reference_trace = reference.trace
        self._display_revision += 1
        self._invalidate_analysis_results()
        self.show_reference.setChecked(True)
        self._update_reference_status()
        if self._pending_correction == "reference":
            self._pending_correction = None
            self.correction_controls.reference.setChecked(True)
        self._update_correction_summary()
        self._apply_page_state()
        self._refresh_spectrum_display()
        self._refresh_spectrogram_display()

    def _update_reference_status(self) -> None:
        if self._reference_dialog_instance is None:
            return
        if self._reference_io_busy:
            self.reference_status.setText("Reference HDF5 I/O in progress…")
            return
        reference = self._reference_spectrum
        if reference is None:
            self.reference_status.setText("No reference")
            return
        hardware = reference.instrument_average is not None
        kind = "Anritsu average" if hardware else reference.kind
        count_unit = "sweeps" if hardware else "frames"
        start = format_quantity_auto(reference.start_hz, DIMENSION_FREQUENCY)
        stop = format_quantity_auto(reference.stop_hz, DIMENSION_FREQUENCY)
        stored = "saved" if reference.saved_to_file else "memory only"
        self.reference_status.setText(
            f"{kind} · {reference.average_count} {count_unit} · {reference.points} points · "
            f"{start}–{stop} · {_format_utc_hms(reference.acquired_at_utc)} · {stored}"
        )

    def remove_reference(self) -> None:
        self._display_revision += 1
        self._invalidate_analysis_results()
        self._reference_trace = None
        self._reference_spectrum = None
        self._pending_reference_kind = None
        self.spectrum_plot.clear_trace("Reference")
        self.spectrum_plot.clear_trace("Processed")
        self.show_reference.setChecked(False)
        self.show_processed.setChecked(False)
        self.reference_operation.setCurrentIndex(0)
        self._update_reference_status()
        self._apply_page_state()
        self._refresh_spectrum_display()
        self._refresh_spectrogram_display()
        self.status.emit("Anritsu reference spectrum removed")

    def clear_all_spectra(self, *, confirm: bool = True) -> None:
        """Clear all in-memory spectra, averages, reference, and display buffers."""

        if confirm:
            answer = QMessageBox.question(
                self,
                "Clear all spectra",
                "Clear all in-memory traces, averaged spectrum, reference spectrum, and display plots?\n\n"
                "Saved HDF5 files on disk will not be affected.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return

        if self._averaging_active:
            self._finish_temporal_averaging(resume_live=False)

        self._discard_pending_spectrum_for_stop()

        if self._timer.isActive():
            self._timer.stop()
            self._live_transition_pending = True
            self.live.setText("Stopping…")
            self._set_live_indicator("stopping")
            self._set_page_state(AnritsuPageState.STOPPING)
            self._controller.call("stop_live")

        self._latest_trace = None
        self._averaged_trace = None
        self._rolling_average = None
        self._rolling_average_trace = None
        self._instrument_live_target = None
        self._paused_instrument_live_target = None
        self._preview_statistics = None
        self._stripe_input_state = None
        self._set_live_average_status_text("Start Live to collect an average.")
        self._reference_trace = None
        self._reference_spectrum = None
        self._pending_reference_kind = None
        self._spectrogram_buffer.clear()
        self._invalidate_spectrogram_filters()
        self._received_trace_count = 0
        self._live_frame_count = 0
        self._identical_live_frames = 0
        self._last_live_signature = None
        self._last_frame_monotonic = None
        self._frame_intervals_s.clear()
        self._transfer_durations_s.clear()
        self._stale_frame_count = 0
        self._coalesced_timer_ticks = 0
        self._candidate_traces = {}
        self._last_displayed_trace_names.clear()

        self._analysis_generation += 1
        self._invalidated_before_generation = self._analysis_generation
        self._applied_analysis_generation = self._analysis_generation
        self._cleanup_result = None
        self._analysis_source_snapshot = None
        self._analysis_raw_snapshot = None
        self._analysis_error = None
        self._analysis_wait_reason = None
        self._detected_peaks = ()
        self._analysis_source_key = None
        self._analysis_source_selection = "auto"
        self._tracked_peak_target_hz = None
        self._tracked_peak_gate_hz = None
        self._tracking_started_monotonic = None

        self.spectrum_plot.clear()
        self.spectrum_plot.set_title("Current spectrum")
        self.spectrogram_plot.clear()

        if self._spectrum_window is not None:
            self._spectrum_window.spectrum.clear()
            self._spectrum_window.spectrum.set_title(
                "Waiting for a completed spectrum"
            )
            self._spectrum_window.status.setText(
                "Mirrors completed traces and shares the main Live session."
            )
            self._spectrum_window.spectrogram.clear()
            self._spectrum_window.spectrogram_status.setText(
                "Start Live to accumulate a rolling spectrogram."
            )
        if self._spectrogram_window is not None:
            self._spectrogram_window.spectrogram.clear()
            self._spectrogram_window.status.setText(
                "Start Live to accumulate a rolling spectrogram."
            )
        if self._trace_diagnostics_dialog is not None:
            self._trace_diagnostics_dialog.raw_text.setPlainText(
                "No completed TRAC1 frame has been received in this application session."
            )
            self._trace_diagnostics_dialog.raw_status.setText(
                "Waiting for the first completed current spectrum."
            )
        if self._peak_table_dialog is not None:
            self._peak_table_dialog.set_peaks((), method="none")
        if self._peak_tracking_window is not None:
            self._peak_tracking_window.clear()
        for window in tuple(self._additional_peak_trackers):
            window.close()

        self._switching_trace_checkboxes = True
        try:
            self.show_raw.setChecked(True)
            self.show_average.setChecked(False)
            self.show_reference.setChecked(False)
            self.show_processed.setChecked(False)
        finally:
            self._switching_trace_checkboxes = False

        self.reference_operation.setCurrentIndex(0)
        self.average_progress.setValue(0)
        self.average_progress.setFormat(f"0 / {self.average_count.value()}")

        self._display_revision += 1
        self._display_state = build_display_state(
            raw=None,
            averaged=None,
            reference=None,
            reference_operation="none",
            visible={
                "raw": True,
                "averaged": False,
                "reference": False,
                "processed": False,
            },
            frame_id=self._display_revision,
        )

        self._update_reference_status()
        self.info.setText("Spectra cleared. Waiting for acquisition.")
        self._set_analysis_status("Waiting for a completed spectrum.")
        self.spectrogram_status.setText(
            "Start Live to accumulate a rolling spectrogram."
        )
        self._set_manual_save_status_text("No completed spectrum ready to save.")

        self._apply_page_state()
        self._refresh_spectrum_display()
        self._refresh_spectrogram_display()

        self.status.emit("Anritsu in-memory spectra, reference, and buffers cleared")
        self.banner.show_message(
            "Cleared all captured spectra, reference spectrum, and display buffers.",
            severity="info",
        )

    def _start_reference_io(
        self,
        operation: Literal["save", "load"],
        path: Path,
        *,
        reference: ReferenceSpectrum | None = None,
    ) -> None:
        if self._reference_io_busy:
            return
        task = _ReferenceIoTask(
            operation,
            path,
            reference=reference,
            simulation_mode=self._manual_simulation,
        )
        task.setAutoDelete(False)
        self._active_reference_tasks.add(task)
        self._reference_io_busy = True
        self.info.setText(
            f"Saving reference to {path.name}…"
            if operation == "save"
            else f"Loading reference from {path.name}…"
        )
        self._update_reference_status()
        self._apply_page_state()
        task.signals.finished.connect(
            self._on_reference_io_finished,
            Qt.ConnectionType.QueuedConnection,
        )
        QThreadPool.globalInstance().start(task)

    @Slot(object, str, object, object, object)
    def _on_reference_io_finished(
        self,
        task: _ReferenceIoTask,
        operation: str,
        path: Path,
        result: object,
        exc: object,
    ) -> None:
        self._active_reference_tasks.discard(task)
        self._reference_io_busy = bool(self._active_reference_tasks)
        if exc is not None:
            verb = "save" if operation == "save" else "load"
            self.banner.show_message(
                f"Reference {verb} failed: {exc}", severity="error", timeout_ms=0
            )
            self.status.emit(f"Anritsu reference {verb} failed: {exc}")
            self._update_reference_status()
            self._apply_page_state()
            return
        if operation == "save" and isinstance(result, ReferenceSpectrum):
            self._apply_saved_reference(path, result)
        elif operation == "load" and isinstance(result, ReferenceSpectrum):
            self._apply_loaded_reference(path, result)
        else:
            self._update_reference_status()
            self._apply_page_state()

    def _apply_saved_reference(self, path: Path, saved: ReferenceSpectrum) -> None:
        self._set_reference(saved)
        self.banner.show_message(
            f"Reference saved to {path.name} and verified as a completed HDF5 artifact.",
            severity="success",
        )
        self.status.emit(f"Anritsu reference saved: {path}")

    def _apply_loaded_reference(self, path: Path, loaded: ReferenceSpectrum) -> None:
        if not self._confirm_reference_replacement("imported"):
            self._update_reference_status()
            self._apply_page_state()
            return
        imported = replace(loaded, kind="imported")
        self._set_reference(imported)
        self.banner.show_message(
            f"Reference loaded from {path.name}; the analyzer configuration was not changed.",
            severity="success",
        )
        self.status.emit(f"Anritsu reference loaded: {path}")

    def save_reference_file(self) -> None:
        if self._reference_io_busy:
            return
        reference = self._reference_spectrum
        if reference is None:
            self.banner.show_message("There is no reference spectrum to save.")
            return
        directory = str(getattr(self, "_manual_sample_directory", None) / "baselines"
                        if getattr(self, "_manual_sample_directory", None) is not None
                        else self._station_settings.storage.get("output_directory", "./measurements"))
        selected, _filter = QFileDialog.getSaveFileName(
            self,
            "Save Anritsu reference",
            str(Path(directory) / "anritsu_reference.h5"),
            "HDF5 measurement (*.h5)",
        )
        if not selected:
            return
        self._start_reference_io("save", Path(selected), reference=reference)

    def _save_reference_to(self, path: Path) -> None:
        reference = self._reference_spectrum
        if reference is None:
            raise ValueError("There is no reference spectrum to save.")
        try:
            saved = ReferenceHdf5Store.save(
                path,
                reference,
                simulation_mode=self._manual_simulation,
            )
        except (ExecutionError, OSError, RuntimeError, TypeError, ValueError) as exc:
            self.banner.show_message(f"Reference save failed: {exc}", severity="error", timeout_ms=0)
            self.status.emit(f"Anritsu reference save failed: {exc}")
            return
        self._apply_saved_reference(path, saved)

    def load_reference_file(self) -> None:
        if self._reference_io_busy:
            return
        directory = str(getattr(self, "_manual_sample_directory", None) / "baselines"
                        if getattr(self, "_manual_sample_directory", None) is not None
                        else self._station_settings.storage.get("output_directory", "./measurements"))
        selected, _filter = QFileDialog.getOpenFileName(
            self,
            "Load Anritsu reference",
            directory,
            "HDF5 measurement (*.h5)",
        )
        if not selected:
            return
        self._start_reference_io("load", Path(selected))

    def _load_reference_from(self, path: Path) -> None:
        try:
            loaded = ReferenceHdf5Store.load(
                path,
                expected_simulation_mode=self._manual_simulation,
            )
        except (ExecutionError, OSError, RuntimeError, TypeError, ValueError) as exc:
            self.banner.show_message(f"Reference load failed: {exc}", severity="error", timeout_ms=0)
            self.status.emit(f"Anritsu reference load failed: {exc}")
            return
        self._apply_loaded_reference(path, loaded)

    def _manual_trace_choices(self) -> tuple[tuple[str, str], ...]:
        choices = [(trace.key, f"{trace.label} [{trace.unit}]") for trace in self._display_state.traces]
        if not choices and self._instrument_average_preview:
            choices.append(("averaged", "Anritsu average [dBm]"))
        elif not choices:
            choices.append(("raw", "Latest raw trace [dBm]"))
        return tuple(choices)

    def _manual_trace_payload(
        self, variant: str
    ) -> tuple[SpectrumTrace, tuple[float, ...] | None, str | None, str]:
        if self._latest_trace_is_execution_preview:
            raise ValueError("Execution previews cannot be saved as full RAW. Use the sweep archive or acquire a full manual spectrum.")
        if variant in {"raw", "live_frame"} and self._instrument_average_preview:
            raise ValueError("Choose the Anritsu average or switch to PyLab Live to save individual spectra.")
        source = self._display_state.by_key.get(variant)
        if (source is None and variant == "averaged"
                and self._instrument_average_preview and self._rolling_average_trace is not None):
            return self._rolling_average_trace, None, None, "none"
        if source is None and variant != "raw":
            raise ValueError(f"Selected spectrum variant {variant!r} is unavailable; select an available trace.")
        if source is not None and self._preview_input_trace is not None:
            canonical_raw = self._preview_input_trace
            displayed_average = self._display_average_trace()
            snapshot = self._analysis_source_snapshot
            matches_snapshot = (snapshot is not None and self._analysis_raw_snapshot is not None
                                and source.key in {snapshot.key, f"analysis:{snapshot.key}", f"correction:{snapshot.key}"}
                                and source.frame_id == snapshot.frame_id)
            if matches_snapshot:
                canonical_raw = self._analysis_raw_snapshot
            source_trace = {
                "raw": canonical_raw,
                "averaged": canonical_raw if matches_snapshot else displayed_average,
                "reference": self._reference_trace,
                "live_frame": canonical_raw if source.provenance == ("raw",) else None,
            }.get(source.key)
            if source_trace is not None:
                if source.unit == "dBm":
                    return source_trace, None, None, "none"
                canonical_raw = source_trace
            elif "averaged" in source.provenance and not matches_snapshot and displayed_average is not None:
                canonical_raw = displayed_average
            if any(math.isnan(value) for value in source.values):
                # Undefined conversions are gaps in the saved display, while
                # the public numeric checkpoint retains its all-finite contract.
                return canonical_raw, None, None, "none"
            # HDF5 keeps the acquired dBm trace as the canonical source and
            # stores any relative/cleaned values as an explicitly unit-tagged
            # derived dataset.  This makes the archive match the exact display
            # snapshot without relabelling dB/ratio values as dBm.
            return (
                canonical_raw,
                source.values,
                source.unit,
                "display_" + "_".join(source.provenance),
            )
        if variant == "raw" and self._preview_input_trace is not None:
            return self._preview_input_trace, None, None, "none"
        raise ValueError("Acquire a completed spectrum before saving it.")

    def _manual_metadata_for_dialog(self) -> tuple[ManualMetadataValue, ...]:
        provider = self._manual_metadata_provider
        if provider is None:
            return self.manual_metadata_values()
        try:
            values = tuple(provider())
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            self.status.emit(f"Manual metadata provider unavailable: {exc}")
            return self.manual_metadata_values()
        unique: dict[str, ManualMetadataValue] = {}
        for value in values:
            unique.setdefault(value.key, value)
        return tuple(unique.values())

    def _manual_default_destination(self) -> Path:
        if self._manual_save_options is not None:
            return self._manual_save_options.destination
        if self._manual_last_mode is ManualSpectrumSaveMode.APPEND and self._manual_archive_last_path:
            return self._manual_archive_last_path
        directory = getattr(self, "_manual_sample_directory", None) or Path(
            str(self._station_settings.storage.get("output_directory", "./measurements"))
        ).expanduser()
        return directory / (f"manual_{datetime.now(UTC):%Y%m%dT%H%M%S.%fZ}.h5"
                            if getattr(self, "_manual_sample_directory", None) is not None else "manual_spectrum.h5")

    def set_sample_measurement_context(self, directory: Path | None, target: dict) -> None:
        """Detach an old append policy when the physical DUT changes."""
        if self._manual_archive_thread is not None:
            self._pending_manual_sample_context = (directory, deepcopy(target))
            return
        previous = getattr(self, "_manual_sample_target", {})
        if (directory == getattr(self, "_manual_sample_directory", None)
                and all(target.get(key) == previous.get(key) for key in ("sample_id", "row", "col"))):
            self._manual_sample_target = deepcopy(target)
            return
        self.close_manual_archive_session()
        self._manual_sample_directory = directory
        self._manual_sample_target = deepcopy(target)
        if self._correction_workspace is not None:
            self._correction_workspace.set_measurement_directory(
                directory / "baselines" if directory is not None else None
            )
        if self._transient_spectrogram_dialog is not None:
            self._transient_spectrogram_dialog.set_default_directory(
                directory
                or Path(str(self._station_settings.storage.get("output_directory", "./measurements"))).expanduser()
            )
        self._manual_save_options = None
        self._manual_archive_last_path = None
        self._manual_last_mode = None
        self._set_manual_save_status_text(
            "DUT changed. Configure a new archive for this device before saving."
        )

    def _show_manual_save_dialog(self) -> None:
        choices = self._manual_trace_choices()
        previous_options = self._manual_save_options
        elab_available, default_upload_to_elab, elab_hint = self._manual_elab_context()
        default_mode = (
            previous_options.mode
            if previous_options is not None
            else self._manual_last_mode or ManualSpectrumSaveMode.APPEND
        )
        dialog = ManualSpectrumSaveDialog(
            self,
            trace_choices=choices,
            metadata_values=self._manual_metadata_for_dialog(),
            default_destination=self._manual_default_destination(),
            default_mode=default_mode,
            default_trace_variant=(
                previous_options.trace_variant if previous_options is not None else "raw"
            ),
            default_metadata_scope=(
                previous_options.metadata_scope
                if previous_options is not None
                else "all"
            ),
            default_metadata_keys=(
                tuple(value.key for value in previous_options.metadata_values)
                if previous_options is not None
                else ()
            ),
            default_upload_to_elab=(
                previous_options.upload_to_elab
                if previous_options is not None
                else default_upload_to_elab
            ),
            elab_upload_available=elab_available,
            elab_upload_hint=elab_hint,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self._apply_manual_save_options(dialog.options())

    def _apply_manual_save_options(self, options: ManualSpectrumSaveOptions) -> None:
        """Store a validated archive policy without creating a file or writer."""

        self._manual_save_options = options
        policy = (
            "append session"
            if options.mode is ManualSpectrumSaveMode.APPEND
            else "new timestamped file"
        )
        self._set_manual_save_target_text(
            f"Configured archive: {options.destination} · {policy}"
        )
        self._update_manual_save_controls()

    def _save_configured_manual_spectrum(self) -> None:
        if self._manual_archive_thread is not None or self._execution_controlled:
            return
        options = self._manual_save_options
        if options is None:
            self._set_manual_save_status_text(
                "Configure the archive before saving a completed spectrum."
            )
            return
        if self._preview_input_trace is None:
            self._set_manual_save_status_text(
                "Acquire a completed spectrum before saving it."
            )
            return
        try:
            trace, processed, processed_unit, operation = self._manual_trace_payload(
                options.trace_variant
            )
            if options.metadata_scope == "none":
                metadata_values = ()
            else:
                provider = self._manual_metadata_provider or self.manual_metadata_values
                available = {value.key: value for value in provider()}
                if options.metadata_scope == "all":
                    metadata_values = tuple(available.values())
                else:
                    keys = tuple(value.key for value in options.metadata_values)
                    missing = set(keys) - available.keys()
                    if missing:
                        raise ValueError(f"Selected device metadata is no longer available: {', '.join(sorted(missing))}")
                    metadata_values = tuple(available[key] for key in keys)
            settings_source = (
                self._manual_settings_source_provider()
                if self._manual_settings_source_provider is not None else ""
            )
            device_idn = (
                self._manual_device_idn_provider()
                if self._manual_device_idn_provider is not None else {}
            )
            if self._device_idn:
                device_idn = {**device_idn, "anritsu": self._device_idn}
            operator_context = (
                self._manual_operator_context_provider()
                if self._manual_operator_context_provider is not None else {}
            )
            if self._manual_archive is None:
                self._manual_archive = ManualSpectrumArchive(
                    settings_source=settings_source,
                    device_idn=device_idn,
                    operator_context=operator_context,
                    simulation=self._manual_simulation,
                    isolate_validation=True,
                )
            payload = {
                "trace": trace,
                "destination": options.destination,
                "mode": options.mode,
                "metadata_values": metadata_values,
                "metadata_scope": options.metadata_scope,
                "trace_variant": options.trace_variant,
                "processed_values": processed,
                "processed_unit": processed_unit,
                "processing_operation": operation,
                "reference": self._reference_spectrum,
                "saved_display": (
                    SavedSpectrumView(self._display_state.traces, self._display_state.primary_key)
                    if self._display_state.traces else None
                ),
                "capture_context": {
                    "schema_version": 1,
                    "settings_source": settings_source,
                    "device_idn": deepcopy(device_idn),
                    "operator_context": deepcopy(operator_context),
                    "simulation": self._manual_simulation,
                    "sample_target": deepcopy(getattr(self, "_manual_sample_target", {})),
                },
            }
            self._start_manual_archive_job("save", payload, options=options, metadata_count=len(metadata_values))
        except (
            ConfigurationError,
            ExecutionError,
            OSError,
            QuantityError,
            RuntimeError,
            SafetyViolation,
            TypeError,
            ValueError,
        ) as exc:
            self.banner.show_message(
                f"Manual spectrum save failed: {exc}",
                severity="error",
                timeout_ms=0,
            )
            self.status.emit(f"Anritsu manual spectrum save failed: {exc}")
            self._update_manual_save_controls()
            self._set_manual_save_status_text(f"Manual spectrum save failed: {exc}")
            return
        return

    def _manual_save_completed(self, result, options, metadata_count):
        self._manual_archive_last_path = result.path
        self._manual_last_mode = result.mode
        self._set_manual_save_status_text(
            f"Saved spectrum #{result.point_index + 1} · {result.path.name} · "
            f"{metadata_count} device value(s)."
        )
        if result.mode is ManualSpectrumSaveMode.APPEND:
            self._set_manual_save_target_text(
                f"Append session: {result.path} · {result.point_count} spectrum(s)"
            )
        else:
            self._set_manual_save_target_text(f"Last timestamped file: {result.path}")
        self.banner.show_message(
            f"Manual spectrum saved to {result.path.name}.", severity="success"
        )
        self.status.emit(f"Anritsu manual spectrum saved: {result.path}")
        if options.upload_to_elab:
            callback = self._manual_elab_upload_callback
            if callback is None:
                self.banner.show_message(
                    "The result was saved locally, but no eLab upload service is configured.",
                    severity="warning",
                    timeout_ms=0,
                )
            elif result.mode is not ManualSpectrumSaveMode.TIMESTAMPED:
                self.banner.show_message(
                    "The result was saved locally. eLab upload requires a closed timestamped file.",
                    severity="warning",
                    timeout_ms=0,
                )
            else:
                callback(result.path)
        self._update_manual_save_controls()

    def close_manual_archive_session(self) -> None:
        if self._manual_archive_thread is not None:
            return
        archive = self._manual_archive
        if archive is None or archive.active_path is None:
            return
        self._start_manual_archive_job("close", {}, path=archive.active_path)

    def _manual_close_completed(self, path):
        self._set_manual_save_status_text("Append session closed; committed spectra remain available.")
        self._set_manual_save_target_text(
            f"Append session closed: {path.name} · it can be resumed later."
        )
        if self._recording_dialog_instance is not None:
            self.close_manual_archive.setEnabled(False)
        self.status.emit(f"Anritsu manual archive closed: {path}")

    def _start_manual_archive_job(self, operation, payload, **context):
        if self._manual_archive_thread is not None:
            raise RuntimeError("A manual archive operation is already running.")
        self._manual_archive_job = (operation, context)
        self._manual_archive_result = None
        thread = self._manual_archive_thread = QThread(self)
        thread.setObjectName("anritsu-manual-archive")
        worker = self._manual_archive_worker = ManualArchiveWorker(self._manual_archive, operation, payload)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.completed.connect(self._manual_archive_completed, Qt.ConnectionType.QueuedConnection)
        worker.finished.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        thread.finished.connect(self._manual_archive_finished, Qt.ConnectionType.QueuedConnection)
        self._set_manual_save_status_text("Saving spectrum…" if operation == "save" else "Closing append session…")
        self._update_manual_save_controls()
        thread.start()

    @Slot(object, object)
    def _manual_archive_completed(self, result, error):
        self._manual_archive_result = (result, error)

    @Slot()
    def _manual_archive_finished(self):
        thread = self._manual_archive_thread
        if thread is not None:
            thread.wait()
        self._manual_archive_thread = self._manual_archive_worker = None
        job = self._manual_archive_job
        outcome = self._manual_archive_result
        self._manual_archive_job = self._manual_archive_result = None
        if thread is not None:
            thread.deleteLater()
        if job is None:
            self._update_manual_save_controls()
            return
        operation, context = job
        result, error = (
            outcome
            if outcome is not None
            else (None, RuntimeError(f"Manual archive {operation} ended without reporting a result."))
        )
        if self._reset_manual_archive_after_job:
            self._reset_manual_archive_after_job = False
            if self._manual_archive is not None:
                if self._manual_archive.active_path is not None:
                    self._manual_archive.close()
                self._manual_archive = None
        self._update_manual_save_controls()
        if error is not None:
            message = f"Manual archive {operation} failed: {error}"
            self.banner.show_message(message, severity="error", timeout_ms=0)
            self.status.emit(message)
            self._set_manual_save_status_text(message)
        elif operation == "save":
            self._manual_save_completed(result, **context)
        else:
            self._manual_close_completed(context["path"])
        pending = getattr(self, "_pending_manual_sample_context", None)
        if pending is not None:
            self._pending_manual_sample_context = None
            self.set_sample_measurement_context(*pending)

    def prepare_manual_archive_shutdown(self) -> bool:
        if self._quicksave_busy or self._active_quicksave_tasks:
            return False
        if self._manual_archive_thread is not None:
            return False
        if self._manual_archive is not None and self._manual_archive.active_path is not None:
            self.close_manual_archive_session()
            return False
        return True

    def _correction_busy_changed(self, busy: bool) -> None:
        if busy:
            self._timer.stop()
            self._set_page_state(AnritsuPageState.ACQUIRING_SPECTRUM)
        elif self._page_state not in {AnritsuPageState.DISCONNECTED, AnritsuPageState.ERROR, AnritsuPageState.STOPPING}:
            self._set_page_state(AnritsuPageState.IDLE)
        else:
            self._apply_page_state()

    def _result(self, operation: str, result: object) -> None:
        if self._ignore_stopped_spectrum_response(operation):
            return
        if operation.startswith("read_background_filter_configuration:"):
            self._background_configuration_received(operation, result)
            return
        settings_changed = operation in _SWEEP_TIMING_OPERATIONS | {
            "configure", "configure_advanced_spectrum", "read_configuration", "read_full_configuration",
            "read_acquisition_configuration", "read_advanced_spectrum", "connect", "disconnect",
        }
        if settings_changed:
            self._background_config_snapshot = None
            self._background_config_error = None
            self._background_config_pending = None
            self._background_config_timer.stop()
            self._invalidate_spectrogram_filters()
        if self._correction_workspace is not None and self._correction_workspace.handle_result(operation, result):
            return
        if operation in _INSTRUMENT_AVERAGE_OPERATIONS:
            if isinstance(result, InstrumentAverageResult):
                self._instrument_average_returned(operation, result)
            else:
                self._error(operation, "The analyzer did not return a confirmed average.")
            return
        if settings_changed and operation != "disconnect":
            QTimer.singleShot(0, self._revalidate_background_preview)
        if operation in {"abort", "abort_acquisition", "emergency_off", "disconnect"}:
            if self._correction_workspace_running():
                self.correction_workspace.stop_acquisition()
            self._timer.stop()
            self._discard_pending_spectrum_for_stop()
            self._reference_stream_owned = False
            self._synchronized_live = False
            self._pending_reference_kind = None
            self._manual_trace_deadline_monotonic = None
            if self._averaging_active:
                self._finish_temporal_averaging(resume_live=False)
            if self._transient_recording_active:
                self._stop_transient_recording(completed=False, resume_live=False, release_stream=False)
            self._transient_recording_stream_owned = False
            self._transient_recording_resume_live = False
            self._resume_live_after_averaging = False
            self._live_transition_pending = False
            self.live.setText("Start Live")
            self._set_live_indicator("off")
            if operation == "disconnect":
                if self._sweep_timing_dialog_instance is not None:
                    self._sweep_timing_dialog.reset_readback()
                self._set_page_state(AnritsuPageState.DISCONNECTED)
            elif self._page_state in {AnritsuPageState.LIVE, AnritsuPageState.STARTING_LIVE, AnritsuPageState.STOPPING}:
                self._set_page_state(AnritsuPageState.IDLE)
        if operation == "connect":
            self._device_idn = str(getattr(result, "idn", "") or "")
            self._spectrogram_buffer.clear()
            self._refresh_spectrogram_display()
            self._set_page_state(AnritsuPageState.IDLE)
        if operation in {"read_configuration", "read_full_configuration"} and isinstance(
            result, AnritsuFullConfigurationReadback
        ):
            self._last_full_readback = result
            self._last_full_readback_recorded_at = datetime.now(UTC)
            self.status.emit("Anritsu full configuration read from instrument")
            if self._save_readback_pending:
                self._save_readback_pending = False
                self._confirm_full_settings_readback(result)
            else:
                self._show_full_readback_dialog(result)
        elif operation in {"read_configuration", "read_full_configuration"} and isinstance(
            result, AnritsuConfigurationSnapshot
        ):
            self._last_configuration = result
            self._last_configuration_recorded_at = datetime.now(UTC)
            self._set_frequency_bounds(result.start_hz, result.stop_hz)
            self.reference.setText(f"{result.reference_level_dbm:.9g} dBm")
            point_index = self.points.findData(result.points)
            custom_points = False
            if point_index < 0:
                if result.points <= 0:
                    self._save_readback_pending = False
                    self._set_page_state(AnritsuPageState.ERROR)
                    self.banner.show_message(
                        f"Instrument returned invalid sweep point count ({result.points}).",
                        severity="error",
                        timeout_ms=0,
                    )
                    self.status.emit(f"Anritsu readback rejected invalid point count: {result.points}")
                    return
                self.points.addItem(f"{result.points} (instrument)", userData=result.points)
                point_index = self.points.findData(result.points)
                custom_points = True
            self.points.setCurrentIndex(point_index)
            if custom_points:
                self.banner.show_message(
                    f"Current analyzer settings loaded into the form (mode: "
                    f"{result.instrument_mode or 'unknown'}). Instrument reported {result.points} "
                    "points outside standard UI presets; the instrument and safety limits were not changed.",
                    severity="warning",
                )
            else:
                self.banner.show_message(
                    f"Current analyzer settings loaded into the form (mode: "
                    f"{result.instrument_mode or 'unknown'}). "
                    "The instrument and safety limits were not changed.",
                    severity="success",
                )
            self.status.emit("Anritsu current configuration read from instrument")
            if self._save_readback_pending:
                self._controller.call("read_advanced_spectrum")
        elif operation in _SWEEP_TIMING_OPERATIONS:
            if not (isinstance(result, tuple) and len(result) == 2
                    and isinstance(result[0], SpectrumTimingSnapshot)
                    and isinstance(result[1], AdvancedSpectrumSnapshot)):
                self._error(operation, "Anritsu did not return verified timing settings.")
                return
            timing, advanced = result
            self._sweep_timing_dialog.load_snapshot(timing)
            self._show_advanced_snapshot(advanced)
            if operation == "configure_sweep_timing":
                self._latest_trace = None
                self._reset_live_average_history()
                self._spectrogram_buffer.clear()
                self._invalidate_analysis_results()
                self._refresh_spectrum_display()
                self._refresh_spectrogram_display()
            message = ("Settings applied and verified." if operation == "configure_sweep_timing"
                       else "Settings read from the analyzer.")
            self._sweep_timing_dialog.status.setText(message)
            self.status.emit(f"Anritsu Spectrum timing · {message}")
            self._set_page_state(AnritsuPageState.IDLE)
        elif operation in {
            "read_advanced_spectrum",
            "configure_advanced_spectrum",
        } and isinstance(result, AdvancedSpectrumSnapshot):
            if self._sweep_timing_dialog_instance is not None:
                self._sweep_timing_dialog.reset_readback()
            self._show_advanced_snapshot(result)
            self._set_page_state(AnritsuPageState.IDLE)
            verb = (
                "configured and verified"
                if operation == "configure_advanced_spectrum"
                else "read without changing the instrument"
            )
            self.banner.show_message(
                f"Advanced Spectrum settings {verb}.", severity="success"
            )
            self.status.emit(f"Anritsu advanced Spectrum settings {verb}")
            if operation == "read_advanced_spectrum" and self._save_readback_pending:
                self._save_readback_pending = False
                self._confirm_settings_readback()
        elif operation in {
            "read_signal_generator",
            "configure_signal_generator",
        } and isinstance(result, SignalGeneratorSnapshot):
            self._last_signal_generator_snapshot = result
            self._last_sg_recorded_at = datetime.now(UTC)
            self._show_signal_generator_snapshot(result)
            self._sg_configured = operation == "configure_signal_generator"
            self._apply_page_state()
            verb = "configured and verified" if operation == "configure_signal_generator" else "read"
            self.status.emit(f"Anritsu signal generator {verb}; RF state confirmed")
        elif operation == "set_signal_generator_output":
            self._set_sg_output_state(bool(result))
            self._apply_page_state()
            self.status.emit(
                "Anritsu signal generator RF OUTPUT "
                + ("ON" if self._sg_output_enabled else "OFF")
            )
        elif operation == "configure" and isinstance(result, AnritsuConfigurationSnapshot):
            self._last_advanced_configuration = None
            self._last_full_readback = None
            if self._sweep_timing_dialog_instance is not None:
                self._sweep_timing_dialog.reset_readback()
            self._pending_after_spectrum_configuration = None
            self._result("read_configuration", result)
            self.banner.show_message(
                "Spectrum settings applied to Anritsu and verified by SCPI readback.",
                severity="success",
            )
            self.status.emit("Anritsu configured and verified by SCPI readback")
            self._set_page_state(AnritsuPageState.IDLE)
        elif operation == "start_live" and isinstance(result, AnritsuConfigurationSnapshot):
            if (self._page_state is AnritsuPageState.STOPPING
                    or not self._live_transition_pending or self._execution_controlled):
                return
            self._synchronized_live = result.synchronized
            if self._reference_stream_owned:
                if self._averaging_destination == "reference":
                    self._live_transition_pending = False
                    self._request_next_average_frame()
                return
            if self._transient_recording_stream_owned:
                self._live_transition_pending = False
                if self._transient_recording_active:
                    self._request_next_transient_frame()
                return
            self._live_transition_pending = False
            resumed = self._resume_live_after_averaging
            self._resume_live_after_averaging = False
            self._result("read_configuration", result)
            if not resumed:
                self._spectrogram_buffer.clear()
                self._refresh_spectrogram_display()
                self._live_frame_count = 0
                self._identical_live_frames = 0
                self._last_live_signature = None
                self._frame_intervals_s.clear()
                self._transfer_durations_s.clear()
                self._stale_frame_count = 0
                self._coalesced_timer_ticks = 0
            self._last_frame_monotonic = None
            self._timer.start()
            self.live.setText("Stop Live")
            self._set_live_indicator("on", self._live_frame_count)
            self._set_page_state(AnritsuPageState.LIVE)
            mode = ("completed Trigger/Gate sweeps" if self._synchronized_live
                    else "binary readout of individual Trace A sweeps in continuous mode")
            self.info.setText(f"Live started; {mode}. Waiting for first frame…")
            self.status.emit(f"Anritsu Live started: {mode}")
        elif operation == "stop_live":
            requested_stop = self._live_transition_pending
            self._live_transition_pending = False
            self._fetch_pending = False
            self._fetch_started_monotonic = None
            self._pending_fetch_discard = None
            reference_stopped = self._reference_stream_owned
            self._reference_stream_owned = False
            transient_stopped = self._transient_recording_stream_owned
            self._transient_recording_stream_owned = False
            self._synchronized_live = False
            if not requested_stop:
                self._apply_page_state()
                return
            self.live.setText("Start Live")
            self._set_live_indicator("off")
            self._set_page_state(AnritsuPageState.IDLE)
            if reference_stopped or transient_stopped:
                return
            self.info.setText("Live stopped.")
            self.status.emit("Anritsu Live stopped")
        elif operation == "poll_synchronized_live" and result is None:
            self._fetch_pending = False
            self._fetch_started_monotonic = None
            self._pending_fetch_discard = None
            if self._transient_recording_active:
                if self._transient_spectrogram_dialog is not None:
                    self._transient_spectrogram_dialog.note_waiting_for_sweep(
                        "waiting for completed Trigger/Gate sweep…"
                    )
                QTimer.singleShot(self.refresh.value(), self._request_next_transient_frame)
            elif self._averaging_active:
                QTimer.singleShot(self.refresh.value(), self._request_next_average_frame)
            elif self._resume_live_after_averaging:
                self.toggle_live()
            elif self._timer.isActive() and self._live_frame_count == 0:
                self.info.setText("Waiting for the first completed Trigger/Gate sweep…")
        elif operation in _TRACE_FETCH_OPERATIONS and isinstance(result, SpectrumTrace):
            self._fetch_pending = False
            self._manual_trace_deadline_monotonic = None
            if self._pending_fetch_discard is not None:
                self._pending_fetch_discard = None
                self._fetch_started_monotonic = None
                self._apply_page_state()
                if self._transient_recording_active:
                    self._request_next_transient_frame()
                elif self._averaging_active:
                    self._request_next_average_frame()
                elif self._resume_live_after_averaging:
                    self.toggle_live()
                return
            if (
                self._instrument_live_target is not None
                and not self._averaging_active
                and not self._transient_recording_active
            ):
                self._fetch_started_monotonic = None
                return
            if self._instrument_reference_target is not None:
                self._fetch_started_monotonic = None
                self._request_next_average_frame()
                return
            finished = time.monotonic()
            read_started = self._fetch_started_monotonic
            if read_started is not None:
                self._transfer_durations_s.append(finished - read_started)
                self._transfer_durations_s = self._transfer_durations_s[-100:]
            self._fetch_started_monotonic = None
            if self._pending_reference_kind == "single" and operation == "unaveraged_sweep":
                self._pending_reference_kind = None
                self._clear_completed_instrument_preview()
                self._latest_trace = result
                self._set_reference(self._build_reference(result, kind="single", count=1))
                self._set_page_state(AnritsuPageState.IDLE)
                self.info.setText(
                    f"Single reference acquired: {len(result.powers_dbm)} points · "
                    f"{_format_utc_hms(result.acquired_at_utc)}"
                )
                self.status.emit("Anritsu single-reference acquisition completed")
                return
            if self._transient_recording_active:
                self._handle_transient_recorded_frame(operation, result, finished)
            elif self._averaging_active:
                self._handle_temporal_frame(operation, result, finished)
            else:
                if (self._rolling_average is not None and self._timer.isActive()
                        and operation in _LIVE_FRAME_OPERATIONS):
                    self._add_rolling_average_frame(result, finished)
                if not self._timer.isActive():
                    self._set_page_state(AnritsuPageState.IDLE)
                if (operation in _LIVE_FRAME_OPERATIONS and read_started is not None
                        and self._instrument_live_target is None
                        and time.monotonic() - read_started >= self._timer.interval() / 1000):
                    # Start VISA on its worker while the GUI renders this completed frame.
                    self.fetch_live()
                self._show_trace(result)

    def _instrument_average_returned(self, operation: str, result: InstrumentAverageResult) -> None:
        self._fetch_pending = False
        started, self._fetch_started_monotonic = self._fetch_started_monotonic, None
        elapsed = time.monotonic() - started if started is not None else 0.0
        if self._pending_fetch_discard is not None:
            self._pending_fetch_discard = None
            self._apply_page_state()
            if self._transient_recording_active:
                QTimer.singleShot(0, self._request_next_transient_frame)
            else:
                self._request_next_average_frame()
            return
        live = operation == "instrument_average_live"
        target = self._instrument_live_target if live else self._instrument_reference_target
        if target is None or self._execution_controlled or (live and not self._timer.isActive()):
            if self._transient_recording_active:
                QTimer.singleShot(0, self._request_next_transient_frame)
            else:
                self._request_next_average_frame()
            return
        try:
            trace = result.trace
            evidence = trace.instrument_average
            if evidence is None:
                evidence = InstrumentAverageProvenance(
                    result.count, result.nominal_sweep_time_s, target.frame_count, target.duration_s, elapsed,
                )
                trace = replace(trace, instrument_average=evidence)
        except ValueError as exc:
            self._error(operation, str(exc))
            return
        elapsed_s = evidence.elapsed_s if evidence.elapsed_s is not None else elapsed
        if live:
            self._set_live_average_status_text(
                f"Anritsu block · {result.count} sweeps · {evidence.nominal_duration_s:g} s nominal · {elapsed_s:.2f} s elapsed"
            )
            self._transfer_durations_s = (self._transfer_durations_s + [elapsed])[-100:]
            self._show_trace(trace, instrument_average_count=result.count)
            self._update_correction_summary()
            return
        if result.configuration is not None:
            full, advanced = result.configuration
            basic = AnritsuConfigurationSnapshot(
                full.start_hz, full.stop_hz, full.reference_level_dbm, full.points, full.instrument_mode,
            )
            if basic != self._last_configuration or advanced != self._last_advanced_configuration:
                # A previously displayed trace has no proof that it belongs
                # to the newly confirmed analyzer settings.
                self._latest_trace = None
                self._rolling_average_trace = None
                self._background_config_snapshot = None
                self._background_config_error = None
                self._background_config_pending = None
                self._background_config_timer.stop()
                self._reset_live_average_history()
            self._last_full_readback, self._last_configuration, self._last_advanced_configuration = full, basic, advanced
            now_utc = datetime.now(UTC)
            self._last_full_readback_recorded_at = now_utc
            self._last_configuration_recorded_at = now_utc
            self._last_advanced_recorded_at = now_utc
        self._set_reference(self._build_reference(trace, kind="averaged", count=result.count))
        self._set_average_progress(result.count, f"{result.count} sweeps", maximum=result.count)
        message = (f"Anritsu reference average · {result.count} sweeps · "
                   f"{evidence.nominal_duration_s:g} s nominal · {elapsed_s:.2f} s elapsed")
        self.reference_average_status.setText(message)
        self._finish_temporal_averaging(resume_live=True, completed=True)
        self.info.setText(message)
        self.status.emit(message)

    def _show_trace(
        self, trace: SpectrumTrace, *, update_controls: bool = True, execution_preview: bool = False,
        instrument_average_count: int | None = None,
    ) -> None:
        provenance_changed = self._latest_trace_is_execution_preview != execution_preview
        self._latest_trace_is_execution_preview = execution_preview
        if provenance_changed:
            self._spectrogram_buffer.clear()
        previous = self._rolling_average_trace if instrument_average_count is not None else self._latest_trace
        if previous is not None and (
            provenance_changed
            or previous.configuration_generation != trace.configuration_generation
            or not frequency_grids_match(previous.frequencies_hz, trace.frequencies_hz)
        ):
            self._invalidate_analysis_results()
            self._invalidate_spectrogram_filters()
        if instrument_average_count is None:
            self._clear_completed_instrument_preview()
            self._latest_trace = trace
        else:
            self._rolling_average_trace = trace
        if provenance_changed and not update_controls:
            self._update_manual_save_controls()
        self._display_revision += 1
        self._received_trace_count += 1
        if self._trace_diagnostics_dialog is not None:
            if instrument_average_count is None:
                self._trace_diagnostics_dialog.set_trace(trace, received_frame=self._received_trace_count)
            else:
                self._trace_diagnostics_dialog.show_raw_paused()
        self._spectrogram_buffer.append(trace)
        # Raw Live must repaint immediately.  CPU cleanup/peak analysis is
        # deliberately asynchronous and may coalesce frames; making repaint
        # wait for that worker can leave the visible trace frozen indefinitely
        # while newer analysis requests keep superseding older generations.
        first_trace = self._received_trace_count <= 1 or (instrument_average_count is not None and previous is None)
        self._refresh_spectrum_display(auto_range=first_trace)
        if update_controls:
            self._apply_page_state()
        self._update_signal_analysis(trace)
        self._refresh_spectrogram_display()
        live_detail = ""
        if self._timer.isActive():
            now = time.monotonic()
            if self._last_frame_monotonic is not None:
                self._frame_intervals_s.append(now - self._last_frame_monotonic)
                self._frame_intervals_s = self._frame_intervals_s[-100:]
            self._last_frame_monotonic = now
            self._live_frame_count += 1
            if instrument_average_count is not None:
                self._set_live_indicator("on", self._live_frame_count)
                self.info.setText(f"Anritsu Lin Average · {instrument_average_count} sweeps · {len(trace.powers_dbm)} points")
                return
            n_pts = len(trace.powers_dbm)
            mid = n_pts // 2
            signature = (
                n_pts,
                trace.powers_dbm[0],
                trace.powers_dbm[-1],
                trace.powers_dbm[mid],
                trace.powers_dbm[mid // 2],
                trace.powers_dbm[min(n_pts - 1, 3 * mid // 2)],
            )
            if signature == self._last_live_signature:
                self._identical_live_frames += 1
                self._stale_frame_count += 1
                live_detail = f" • unchanged ×{self._identical_live_frames}"
                # Identical numeric frames are valid for a stable input and do
                # not prove stale acquisition.  Continuous sweep is enforced
                # at Live startup, so do not raise a false warning from data
                # equality alone.
            else:
                self._identical_live_frames = 0
                self._stale_frame_count = 0
                live_detail = " • new data"
            self._last_live_signature = signature
            self._set_live_indicator("on", self._live_frame_count)
            live_detail = f" • Live frame {self._live_frame_count}{live_detail}"
            if self._frame_intervals_s:
                effective_ms = (
                    sum(self._frame_intervals_s[-20:])
                    / len(self._frame_intervals_s[-20:])
                    * 1e3
                )
                effective_fps = 1000.0 / effective_ms if effective_ms > 0 else 0
                live_detail += (
                    f" • requested {self.refresh.value()} ms"
                    f" • effective {effective_ms:.0f} ms ({effective_fps:.1f} FPS)"
                    f" • coalesced {self._coalesced_timer_ticks}"
                )
        self.info.setText(
            f"Acquired raw: {len(trace.powers_dbm)} points • {_format_utc_hms(trace.acquired_at_utc)} • "
            f"max {max(trace.powers_dbm):.4g} dBm{live_detail}"
        )

    def _on_trace_checkbox_toggled(self, sender: CheckBox, checked: bool) -> None:
        if self._switching_trace_checkboxes:
            return

        proc = self._candidate_traces.get("processed")
        has_relative_processed = proc is not None and proc.unit != "dBm"

        if has_relative_processed:
            self._switching_trace_checkboxes = True
            try:
                if sender is self.show_processed:
                    if checked:
                        self.show_raw.setChecked(False)
                        self.show_average.setChecked(False)
                        self.show_reference.setChecked(False)
                    else:
                        if not any((
                            self.show_raw.isChecked(),
                            self.show_average.isChecked(),
                            self.show_reference.isChecked(),
                            self.show_analysis.isChecked(),
                        )):
                            self.show_raw.setChecked(True)
                elif sender in (self.show_raw, self.show_average, self.show_reference):
                    if checked:
                        self.show_processed.setChecked(False)
                    else:
                        if not any((
                            self.show_raw.isChecked(),
                            self.show_average.isChecked(),
                            self.show_reference.isChecked(),
                            self.show_processed.isChecked(),
                            self.show_analysis.isChecked(),
                        )):
                            self.show_raw.setChecked(True)
            finally:
                self._switching_trace_checkboxes = False

        self._display_controls_changed(auto_range=True)

    def _invalidate_analysis_results(self) -> None:
        self._invalidated_before_generation = self._analysis_generation
        self._analysis_generation += 1
        self._cleanup_result = None
        self._analysis_source_snapshot = None
        self._analysis_raw_snapshot = None
        self._analysis_error = None
        self._analysis_wait_reason = None
        self._detected_peaks = ()
        self._sync_peak_markers()

    def _display_controls_changed(self, *_args: object, auto_range: bool = False) -> None:
        self._display_revision += 1
        self._refresh_spectrum_display(auto_range=auto_range)
        if (
            self.show_analysis.isChecked()
            and self._cleanup_result is None
            and self._preview_input_trace is not None
            and (self._selected_cleanup_modes() or self._analysis_parameters.temporal_average_frames > 1)
        ):
            self._update_signal_analysis(self._preview_input_trace)

    def _absolute_view_changed(self) -> None:
        self._refresh_spectrum_display(auto_range=True)
        self._sync_peak_markers()

    def _analysis_source_changed(self, *_args: object) -> None:
        selected = self.analysis_source.currentData()
        self._analysis_source_selection = str(selected or "auto")
        self._invalidate_analysis_results()
        self._refresh_spectrum_display()
        if self._preview_input_trace is not None:
            self._update_signal_analysis(self._preview_input_trace, allow_fast_path=False)

    def _cleanup_history(self, source_key: str = "raw") -> tuple[tuple[float, ...] | np.ndarray, ...]:
        # Use every received frame, as in the spectrogram worker. Heatmap
        # decimation must not change the evidence for stationary-line removal.
        _times, rows = self._spectrogram_buffer.processing_tail(24)
        if source_key == "raw" or (source_key == "averaged" and self._rolling_average_trace is not None):
            return rows
        source = self._candidate_traces.get(source_key)
        if source is None:
            return ()
        if source.key != "processed" or self._reference_trace is None:
            return ()
        if source.unit not in {"dBm", "dB"}:
            return ()
        return rows

    def _selected_cleanup_modes(self) -> tuple[str, ...]:
        background = self.cleanup_filters["background"].isChecked()
        has_frame_history = not (self._instrument_average_preview or self._latest_trace_is_execution_preview)
        return tuple(key for key in SPECTRUM_FILTER_ORDER if self.cleanup_filters[key].isChecked()
                     and not (key == "emi_reject" and (background or not has_frame_history)))

    def _stripe_cleanup_modes(self, source_key: str) -> tuple[str, ...]:
        if source_key not in {"stripe_corrected", "stripe_masked", "stripe_reconstructed"}:
            return ()
        # Local filters operate on the stripe result. The background and EMI
        # stages require separate calibration or uncorrected frame history.
        return tuple(key for key in ("narrow_reject", "denoise") if self.cleanup_filters[key].isChecked())

    def _sync_emi_filter(self) -> None:
        source = self._candidate_traces.get(self._analysis_source_key)
        logarithmic = (not self.cleanup_filters["background"].isChecked()
                       and getattr(source, "unit", "dBm") in {"dBm", "dB"})
        hardware = self._instrument_average_preview
        control = self.cleanup_filters["emi_reject"]
        control.setEnabled(logarithmic and not hardware and not self._execution_controlled
                           and not self._latest_trace_is_execution_preview)
        if hardware:
            control.setToolTip("EMI lines needs individual frames from PyLab Live.")
        elif self._latest_trace_is_execution_preview:
            control.setToolTip("EMI lines needs full individual frames from PyLab Live.")
        elif not logarithmic:
            control.setToolTip("EMI uses dB thresholds. Use Narrow peaks for a signed W residual.")
        else:
            control.setToolTip("Reject stationary-line candidates using recent Live frames.")

    def _signal_analysis_controls_changed(self, *_args: object) -> None:
        if self._changing_correction:
            return
        self._background_config_error = None
        enabled = self.cleanup_filters["background"].isChecked()
        if enabled and self._correction_workspace_profile() is None:
            self.cleanup_filters["background"].blockSignals(True)
            self.cleanup_filters["background"].setChecked(False)
            self.cleanup_filters["background"].blockSignals(False)
            self._pending_correction = "background"
            self._open_background_setup()
            self._update_correction_summary()
            return
        if enabled and self.reference_operation.currentData() != "none":
            self._changing_correction = True
            self.correction_controls.reference.setChecked(False)
            self.reference_operation.setCurrentIndex(self.reference_operation.findData("none"))
            self._changing_correction = False
            self.show_processed.setChecked(False)
            self.show_raw.setChecked(True)
        if enabled and not self._background_filter_enabled:
            self._background_config_snapshot = None
        self._background_filter_enabled = enabled
        self._sync_emi_filter()
        self._invalidate_spectrogram_filters()
        self._update_correction_summary()
        self._refresh_spectrogram_display()
        self.overlay_analysis_source.setToolTip(
            "Compare the corrected input with the filtered result in the same units.")
        if self._selected_cleanup_modes() and not self.show_analysis.isChecked():
            self.show_analysis.setChecked(True)
        if self._preview_input_trace is None:
            self._invalidate_analysis_results()
            self._cleanup_result = None
            self._detected_peaks = ()
            self._sync_peak_markers()
            return
        self._invalidate_analysis_results()
        self._refresh_spectrum_display()
        self._update_signal_analysis(self._preview_input_trace, allow_fast_path=False)

    def _update_signal_analysis(
        self,
        trace: SpectrumTrace,
        *,
        detect_peaks: bool | None = None,
        allow_fast_path: bool = True,
    ) -> None:
        del trace  # the immutable display snapshot below is the source of truth
        if not self._ordinary_preview_active():
            return
        source_key = self._analysis_source_key
        source = self._candidate_traces.get(source_key)
        if source is None:
            self._set_analysis_status(
                "Show a spectrum trace before starting analysis."
            )
            return
        moving_average = self._rolling_average_trace is not None
        mode = (self._stripe_cleanup_modes(source.key) if source.key.startswith("stripe_")
                else self._selected_cleanup_modes())
        context, profile = None, None
        if "background" in mode:
            try:
                context, profile = self._background_for_filter(source.frequencies_hz)
            except ValueError as exc:
                self._cleanup_result = None
                self._detected_peaks = ()
                pending = self._background_config_pending is not None
                self._analysis_wait_reason = str(exc) if pending else None
                self._analysis_error = None if pending else str(exc)
                self._set_analysis_status(str(exc) if pending else f"Background unavailable: {exc}")
                self._update_correction_summary()
                self._refresh_spectrum_display()
                return
        self._analysis_wait_reason = None
        self._analysis_generation += 1
        parameters = self._analysis_parameters
        if moving_average or source.key not in {"raw", "processed"}:
            parameters = replace(parameters, temporal_average_frames=1)
        raw_snapshot = self._latest_trace
        if moving_average and (source.key == "processed" or "averaged" in source.provenance):
            raw_snapshot = self._rolling_average_trace
        want_peaks = self.auto_peak_detection.isChecked() if detect_peaks is None else detect_peaks
        tracking_context = self._tracking_context()
        additional_tracking = tuple(
            state["context"]
            for window, state in self._additional_peak_trackers.items()
            if not window.paused.isChecked()
        )
        if (
            allow_fast_path
            and not mode
            and not want_peaks
            and parameters.temporal_average_frames <= 1
            and tracking_context is None
            and not additional_tracking
        ):
            # Raw Live fast path: no filters, temporal averaging, peak search,
            # or peak tracking requested. Record the snapshot synchronously and
            # skip both the worker round-trip and the redundant second redraw.
            self._applied_analysis_generation = self._analysis_generation
            self._analysis_error = None
            self._analysis_source_snapshot = source
            self._analysis_raw_snapshot = raw_snapshot
            if self._detected_peaks:
                self._detected_peaks = ()
                self._sync_peak_markers()
                if self._peak_table_dialog is not None:
                    self._peak_table_dialog.set_peaks((), method=self._peak_measurement_method())
            return
        times, rows = (self._spectrogram_buffer.processing_tail(parameters.temporal_average_frames)
                       if parameters.temporal_average_frames > 1 else ((), ()))
        reference_values, reference_operation = None, "none"
        values = source.values
        if parameters.temporal_average_frames > 1 and source.key == "processed" and self._latest_trace is not None:
            values = self._latest_trace.powers_dbm
            reference_values = self._reference_trace.powers_dbm if self._reference_trace is not None else None
            reference_operation = str(self.reference_operation.currentData() or "none")
        history = self._cleanup_history(source.key) if "emi_reject" in mode else ()
        history_reference = ((self._reference_trace.powers_dbm, str(self.reference_operation.currentData()))
                             if history and source.key == "processed" and self._reference_trace is not None else None)
        request = SpectrumAnalysisRequest(
            generation=self._analysis_generation,
            frequencies_hz=source.frequencies_hz,
            powers_dbm=values,
            mode=mode,
            history_dbm=history,
            detect_peaks=want_peaks,
            source_key=source.key,
            frame_id=self._display_revision,
            source_unit=source.unit,
            provenance=source.provenance,
            parameters=parameters,
            background_context=context,
            background_profile=profile,
            source_snapshot=source,
            allow_gaps=(source.key in {"processed", "stripe_masked"}
                        or (source.key.startswith("stripe_") and "reference" in source.provenance)),
            raw_snapshot=raw_snapshot,
            power_rows=rows, timestamps_s=times,
            reference_values_dbm=reference_values, reference_operation=reference_operation,
            interference_calibration=(
                self._correction_workspace_interference_model()
                if "background" in mode and not moving_average
                else None
            ),
            tracking_context=tracking_context,
            additional_tracking_contexts=additional_tracking,
            history_reference=history_reference,
        )
        if self._cleanup_result is None and self._analysis_error is None:
            self._set_analysis_status(
                f"Analyzing {source.label} ({source.unit}) on the background CPU worker…"
            )
        self._analysis_controller.submit(request)

    def _analysis_completed(self, result: object) -> None:
        if not isinstance(result, SpectrumAnalysisOutcome):
            return
        if result.generation <= self._invalidated_before_generation:
            return
        if result.generation < self._applied_analysis_generation:
            return
        if result.source_key != self._analysis_source_key:
            return
        source = self._candidate_traces.get(result.source_key)
        if source is None or source.unit != result.source_unit:
            return
        if len(result.cleanup.values) != len(source.frequencies_hz):
            return
        if result.frequencies_hz and not frequency_grids_match(result.frequencies_hz, source.frequencies_hz):
            return
        self._applied_analysis_generation = result.generation
        self._analysis_error = None
        self._analysis_wait_reason = None
        self._cleanup_result = result.cleanup
        self._preview_statistics = result.statistics
        self._analysis_source_snapshot = result.source_snapshot
        self._analysis_raw_snapshot = result.raw_snapshot
        if result.peaks is not None:
            self._detected_peaks = result.peaks
        else:
            # A one-off analysis with Auto peaks off belongs to its own frame.
            self._detected_peaks = ()
        if not self._stripe_enabled:
            needs_curve_redraw = (
                bool(result.cleanup.applied_modes)
                or bool(self._selected_cleanup_modes())
                or self._analysis_parameters.temporal_average_frames > 1
                or "Analysis" in self._last_displayed_trace_names
                or "Corrected" in self._last_displayed_trace_names
            )
            if needs_curve_redraw:
                self._refresh_spectrum_display()
        elif (self._stripe_input_state is not None and self._stripe_cleanup_modes(result.source_key)
              and self.show_analysis.isChecked() and self._ordinary_preview_active()):
            self._render_stripe_display(self._stripe_input_state, auto_range=False)
        self._sync_peak_markers()
        self._update_analysis_status()
        self._update_correction_summary()
        if self._peak_table_dialog is not None:
            self._peak_table_dialog.set_peaks(
                self._detected_peaks, method=self._peak_measurement_method()
            )
        self._update_peak_tracking(time.monotonic(), result)

    def _analysis_failed(self, generation: int, message: str) -> None:
        if generation <= self._invalidated_before_generation or generation < self._applied_analysis_generation:
            return
        self._applied_analysis_generation = generation
        self._analysis_error = message
        self._cleanup_result = None
        self._detected_peaks = ()
        self._set_analysis_status(f"Signal analysis unavailable: {message}")
        self._update_correction_summary()
        self._sync_peak_markers()
        self._refresh_spectrum_display()

    def _analysis_values(self) -> tuple[tuple[float, ...], tuple[float, ...]] | None:
        cleanup = self._cleanup_result
        if cleanup is None or self._analysis_source_key is None:
            return None
        source = self._candidate_traces.get(self._analysis_source_key)
        if (
            source is None
            or len(source.frequencies_hz) != len(cleanup.values)
        ):
            return None
        values = (cleanup.values if self._analysis_parameters.peak_measure_filtered or cleanup.input_values is None
                  else cleanup.input_values)
        return source.frequencies_hz, values

    def _analyze_current_spectrum(self, *, force: bool = False) -> None:
        trace = self._preview_input_trace
        if trace is None:
            self._set_analysis_status(
                "Acquire a completed spectrum before detecting peaks."
            )
            return
        self._update_signal_analysis(trace, detect_peaks=True if force else None)

    def _update_analysis_status(self) -> None:
        cleanup = self._cleanup_result
        if cleanup is None:
            return
        interference = len(cleanup.stationary_interference_indices)
        source = self._candidate_traces.get(self._analysis_source_key)
        source_label = f"{source.label} [{source.unit}] · " if source is not None else ""
        notes = " · " + " ".join(cleanup.notes) if cleanup.notes else ""
        notes += " · " + ("Peaks measured on filtered preview." if self._analysis_parameters.peak_measure_filtered
                            else "Peaks measured before display filters.")
        if self.cleanup_filters["narrow_reject"].isChecked():
            self._set_analysis_status(
                f"{source_label}{cleanup.method} · {len(cleanup.removed_peak_indices)} narrow extrema · "
                f"{len(cleanup.modified_bin_indices)} bins replaced · "
                f"width ≤ {format_quantity_auto(self._analysis_parameters.narrow_max_width_hz, DIMENSION_FREQUENCY)}"
                + notes
            )
            return
        self._set_analysis_status(
            f"{source_label}{cleanup.method} · heuristic noise scale {cleanup.noise_sigma_db:.3g} "
            f"{'dB' if cleanup.unit in {'dBm', 'dB'} else cleanup.unit} · "
            f"{len(self._detected_peaks)} peak(s) · "
            f"{interference} stationary-line candidate bin(s){notes}"
        )

    def _peak_measurement_method(self):
        if self._cleanup_result is None:
            return "unavailable"
        source = "filtered preview" if self._analysis_parameters.peak_measure_filtered else "before display filters"
        return f"Peak source: {source} [{self._cleanup_result.unit}] · {self._cleanup_result.method}"

    def _sync_peak_markers(self, *_args: object) -> None:
        plots = [self.spectrum_plot]
        if self._spectrum_window is not None and not self._spectrum_window.spectrum.frozen:
            plots.append(self._spectrum_window.spectrum)
        cleanup = self._cleanup_result
        replacement_source = self._candidate_traces.get(self._analysis_source_key)
        show_replacements = self.highlight_replacements.isChecked() and self.cleanup_filters["narrow_reject"].isChecked()
        for plot in plots:
            plot.clear_replacement_markers()
            absolute = bool(plot.property("absoluteDifference"))
            if absolute and (cleanup is None or cleanup.unit != self._active_spectrum_unit):
                plot.clear_peak_markers()
                continue
            if show_replacements and cleanup is not None and replacement_source is not None:
                limit = min(len(cleanup.values), len(replacement_source.frequencies_hz))
                indices = [i for i in cleanup.removed_peak_indices if 0 <= i < limit]
                amplitudes = [cleanup.values[i] for i in indices]
                plot.set_replacement_markers(
                    [replacement_source.frequencies_hz[i] for i in indices],
                    [abs(value) for value in amplitudes] if absolute else amplitudes,
                )
            if self.highlight_peaks.isChecked() and self._detected_peaks:
                amplitudes = [peak.amplitude_dbm for peak in self._detected_peaks]
                plot.set_peak_markers(
                    [peak.frequency_hz for peak in self._detected_peaks],
                    [abs(value) for value in amplitudes] if absolute else amplitudes,
                )
            else:
                plot.clear_peak_markers()

    def _open_analysis_settings(self, *, focus_peaks: bool = False) -> None:
        section = "peaks" if focus_peaks else "filters"
        if self._analysis_settings_dialog is not None and self._analysis_settings_dialog.section != section:
            self._analysis_settings_dialog.close()
        if self._analysis_settings_dialog is None:
            dialog = SpectrumAnalysisSettingsDialog(
                self, current_parameters=self._analysis_parameters,
                source_unit="W" if self.cleanup_filters["background"].isChecked()
                else getattr(self._candidate_traces.get(self._analysis_source_key), "unit", "dBm"),
                section=section,
            )
            dialog.parameters_applied.connect(self._analysis_parameters_applied)
            dialog.finished.connect(self._analysis_settings_closed)
            self._analysis_settings_dialog = dialog
        dialog = self._analysis_settings_dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        if focus_peaks:
            QTimer.singleShot(0, dialog.focus_peaks)

    def _analysis_parameters_applied(self, parameters: object) -> None:
        if isinstance(parameters, SpectrumAnalysisParameters):
            self._analysis_parameters = parameters
            average = self.correction_controls.power_average
            average.blockSignals(True)
            index = average.findData(parameters.temporal_average_frames)
            if index < 0:
                average.addItem(f"Avg: {parameters.temporal_average_frames}", userData=parameters.temporal_average_frames)
                index = average.count() - 1
            average.setCurrentIndex(index)
            average.blockSignals(False)
            if parameters.temporal_average_frames > 1:
                self.show_analysis.setChecked(True)
            self.peak_count.blockSignals(True)
            self.peak_count.setValue(parameters.peak_max_count)
            self.peak_count.blockSignals(False)
            self._invalidate_spectrogram_filters()
            self._refresh_spectrogram_display()
            self._invalidate_analysis_results()
            self._refresh_spectrum_display()
            if self._preview_input_trace is not None:
                self._update_signal_analysis(self._preview_input_trace)
            self._update_correction_summary()

    def _power_average_changed(self, *_args):
        count = self.correction_controls.power_average.currentData()
        if count is not None:
            self._analysis_parameters_applied(replace(self._analysis_parameters, temporal_average_frames=int(count)))

    def preview_settings_snapshot(self):
        parameters = self._analysis_parameters
        return {"average_frames": parameters.temporal_average_frames,
                "reset_gap": format_quantity_auto(parameters.temporal_max_gap_s, DIMENSION_TIME, precision=17),
                "protected_bands": [[format_quantity_auto(value, DIMENSION_FREQUENCY, precision=17) for value in band]
                                    for band in parameters.narrow_protected_regions_hz],
                "measure_filtered_peaks": parameters.peak_measure_filtered}

    def _reset_preview_average(self):
        self._spectrogram_buffer.reset_processing()
        self._preview_statistics = None
        if self._latest_trace is not None:
            self._spectrogram_buffer.append(self._latest_trace)
        self._analysis_parameters_applied(self._analysis_parameters)

    def _preview_model_changed(self, *_args):
        self._analysis_parameters_applied(self._analysis_parameters)

    def _open_processing_quality(self):
        if self._processing_quality_dialog is None:
            from .processing_quality_dialog import ProcessingQualityDialog

            self._processing_quality_dialog = ProcessingQualityDialog(self)
            self._processing_quality_dialog.finished.connect(self._processing_quality_closed)
        self._processing_quality_dialog.show()
        self._processing_quality_dialog.raise_()

    def _processing_quality_closed(self, *_args):
        dialog, self._processing_quality_dialog = self._processing_quality_dialog, None
        if dialog is not None:
            dialog.deleteLater()

    def _analysis_settings_closed(self, _result: int = 0) -> None:
        dialog = self._analysis_settings_dialog
        self._analysis_settings_dialog = None
        if dialog is not None:
            dialog.deleteLater()

    def _open_peak_table(self) -> None:
        self._analyze_current_spectrum(force=True)
        if self._peak_table_dialog is None:
            dialog = PeakTableDialog(self)
            dialog.peak_selected.connect(self.spectrum_plot.select_peak_marker)
            dialog.track_requested.connect(self._start_peak_tracking)
            dialog.closed.connect(self._peak_table_closed)
            self._peak_table_dialog = dialog
        dialog = self._peak_table_dialog
        dialog.set_peaks(
            self._detected_peaks,
            method=self._peak_measurement_method(),
        )
        self._present_floating_window(dialog, sync_topmost=True)

    def _plot_peak_selected(self, index: int) -> None:
        if self._peak_table_dialog is None:
            self._open_peak_table()
        dialog = self._peak_table_dialog
        if dialog is not None and 0 <= index < dialog.table.rowCount():
            dialog.table.selectRow(index)

    def _peak_table_closed(self) -> None:
        dialog = self._peak_table_dialog
        self._peak_table_dialog = None
        if dialog is not None:
            dialog.deleteLater()

    def _start_peak_tracking(self, index: int) -> None:
        if not 0 <= index < len(self._detected_peaks):
            return
        peak = self._detected_peaks[index]
        data = self._analysis_values()
        if data is None:
            return
        frequencies_hz = np.asarray(data[0], dtype=float)
        if len(frequencies_hz) < 2:
            return
        if self._peak_tracking_window is not None and self._tracked_peak_target_hz is None:
            self._peak_tracking_window.close()
        if self._peak_tracking_window is not None and self._tracked_peak_target_hz is not None:
            self._additional_peak_trackers[self._peak_tracking_window] = {
                "context": (self._tracking_session, self._tracked_peak_target_hz, self._tracked_peak_gate_hz), "revision": self._tracked_peak_revision,
                "generation": self._tracked_peak_generation, "started": self._tracking_started_monotonic,
            }
        self._peak_tracking_window = None
        self._tracking_session = getattr(self, "_tracking_session", 0) + 1
        spacing_hz = float(np.median(np.abs(np.diff(frequencies_hz))))
        width_hz = peak.fit_fwhm_hz or peak.fwhm_hz
        self._tracked_peak_target_hz = peak.frequency_hz
        self._tracked_peak_gate_hz = max(
            spacing_hz * 5.0,
            (width_hz * 2.0 if width_hz is not None else 0.0),
        )
        self._tracked_peak_generation = getattr(self, "_applied_analysis_generation", -1)
        self._tracked_peak_revision = self._display_revision
        self._tracking_started_monotonic = time.monotonic()
        if self._peak_tracking_window is None:
            window = PeakTrackingWindow(self)
            window.closed.connect(lambda current=window: self._peak_tracking_closed(current))
            window.history_cleared.connect(lambda current=window: self._peak_tracking_history_cleared(current))
            window.gate_changed.connect(lambda gate, current=window: self._peak_tracking_gate_changed(current, gate))
            window.paused.toggled.connect(lambda paused, current=window: self._peak_tracking_paused(current, paused))
            self._peak_tracking_window = window
        tracking = self._peak_tracking_window
        tracking.setWindowTitle(f"Anritsu — track {self._tracking_session}: {format_quantity_auto(peak.frequency_hz, DIMENSION_FREQUENCY)}")
        tracking.gate.setText(format_quantity_auto(self._tracked_peak_gate_hz, DIMENSION_FREQUENCY))
        tracking.gate_hz = self._tracked_peak_gate_hz
        tracking.clear()
        tracking.append(
            0.0,
            peak,
            source=self._peak_measurement_method(),
        )
        self._present_floating_window(tracking)
        self.spectrum_plot.select_peak_marker(index)
        self.status.emit(
            f"Anritsu local peak tracking started at {peak.frequency_hz:.12g} Hz"
        )

    def _tracking_context(self):
        if (self._peak_tracking_window is None or self._tracked_peak_target_hz is None
                or self._tracked_peak_gate_hz is None
                or self._peak_tracking_window.paused.isChecked()):
            return None
        return (getattr(self, "_tracking_session", 0), self._tracked_peak_target_hz,
                self._tracked_peak_gate_hz)

    def _update_peak_tracking(self, now: float, result: SpectrumAnalysisOutcome) -> None:
        for context, peak in getattr(result, "additional_tracked_peaks", ()):
            for window, state in tuple(getattr(self, "_additional_peak_trackers", {}).items()):
                if (window.paused.isChecked() or state["context"] != context
                        or result.frame_id <= state["revision"]
                        or self._applied_analysis_generation <= state["generation"]):
                    continue
                state["revision"] = result.frame_id
                state["generation"] = self._applied_analysis_generation
                elapsed = max(0., now - state["started"])
                if peak is None:
                    window.mark_lost(target_hz=context[1], gate_hz=context[2], elapsed_s=elapsed)
                else:
                    state["context"] = (context[0], peak.frequency_hz, context[2])
                    window.append(elapsed, peak, source=self._peak_measurement_method())
        target_hz = self._tracked_peak_target_hz
        gate_hz = self._tracked_peak_gate_hz
        tracking = self._peak_tracking_window
        current_gen = getattr(self, "_applied_analysis_generation", -1)
        if (
            target_hz is None
            or gate_hz is None
            or tracking is None
            or result.tracking_context is None
            or result.tracking_context != self._tracking_context()
            or result.frame_id <= getattr(self, "_tracked_peak_revision", -1)
            or current_gen <= getattr(self, "_tracked_peak_generation", -1)
        ):
            return
        self._tracked_peak_revision = result.frame_id
        self._tracked_peak_generation = current_gen
        nearest = result.tracked_peak
        if nearest is None or abs(nearest.frequency_hz - target_hz) > gate_hz:
            tracking.mark_lost(target_hz=target_hz, gate_hz=gate_hz,
                               elapsed_s=max(0., now - (self._tracking_started_monotonic or now)))
            return
        self._tracked_peak_target_hz = nearest.frequency_hz
        started = self._tracking_started_monotonic or now
        tracking.append(
            max(0.0, now - started),
            nearest,
            source=self._peak_measurement_method(),
        )

    def _peak_tracking_closed(self, window=None) -> None:
        if window is not None and window is not self._peak_tracking_window:
            self._additional_peak_trackers.pop(window, None)
            window.deleteLater()
            return
        tracking = self._peak_tracking_window
        self._peak_tracking_window = None
        self._tracked_peak_target_hz = None
        self._tracked_peak_gate_hz = None
        self._tracked_peak_generation = -1
        self._tracked_peak_revision = -1
        self._tracking_started_monotonic = None
        if tracking is not None:
            tracking.deleteLater()
        self.status.emit("Anritsu local peak tracking stopped")

    def _peak_tracking_history_cleared(self, window=None) -> None:
        self._tracking_session = getattr(self, "_tracking_session", 0) + 1
        if window is not None and window is not self._peak_tracking_window:
            state = self._additional_peak_trackers.get(window)
            if state is not None:
                _, target, gate = state["context"]
                state["context"] = (self._tracking_session, target, gate)
                state["started"] = time.monotonic()
            return
        self._tracking_started_monotonic = time.monotonic()

    def _peak_tracking_gate_changed(self, window, gate_hz):
        if window is self._peak_tracking_window:
            self._tracked_peak_gate_hz = gate_hz
            self._tracking_session = getattr(self, "_tracking_session", 0) + 1
        elif window in self._additional_peak_trackers:
            state = self._additional_peak_trackers[window]
            self._tracking_session = getattr(self, "_tracking_session", 0) + 1
            state["context"] = (self._tracking_session, state["context"][1], gate_hz)
        self._analyze_current_spectrum(force=True)

    def _peak_tracking_paused(self, window, paused):
        self._tracking_session = getattr(self, "_tracking_session", 0) + 1
        state = self._additional_peak_trackers.get(window)
        if state is not None:
            state["context"] = (self._tracking_session, state["context"][1], state["context"][2])
        if paused:
            target = state["context"][1] if state else self._tracked_peak_target_hz
            gate = state["context"][2] if state else self._tracked_peak_gate_hz
            started = state["started"] if state else self._tracking_started_monotonic
            if target is not None and started is not None:
                window.mark_lost(target_hz=target, gate_hz=gate, elapsed_s=time.monotonic() - started)
            window.status.setText("Peak tracking paused. Spectrum acquisition is unchanged.")
        self._analyze_current_spectrum(force=True)

    @staticmethod
    def _set_combo_data(combo: ComboBox, value: object) -> None:
        index = combo.findData(value)
        if index < 0 or index == combo.currentIndex():
            return
        previous = combo.blockSignals(True)
        combo.setCurrentIndex(index)
        combo.blockSignals(previous)

    @staticmethod
    def _set_checkbox_checked(checkbox: CheckBox, checked: bool) -> None:
        target = bool(checked)
        if checkbox.isChecked() == target:
            return
        previous = checkbox.blockSignals(True)
        checkbox.setChecked(target)
        checkbox.blockSignals(previous)

    @staticmethod
    def _set_line_edit_text(edit: LineEdit, text: str) -> None:
        if edit.text() == text:
            return
        previous = edit.blockSignals(True)
        edit.setText(text)
        edit.blockSignals(previous)

    @staticmethod
    def _format_spectrogram_window_label(seconds: float) -> str:
        value = float(seconds)
        if value <= 120.0:
            if math.isclose(value, round(value), abs_tol=1e-6):
                return f"{round(value)} s"
            return f"{value:.3g} s"
        if value >= 3600.0 and math.isclose(value % 3600.0, 0.0, abs_tol=1e-6):
            return f"{round(value / 3600.0)} h"
        if math.isclose(value % 60.0, 0.0, abs_tol=1e-6):
            return f"{round(value / 60.0)} min"
        if math.isclose(value, round(value), abs_tol=1e-6):
            return f"{round(value)} s"
        return f"{value:.6g} s"

    @staticmethod
    def _format_buffered_span_label(seconds: float) -> str:
        value = max(0.0, float(seconds))
        if value < 120.0:
            if math.isclose(value, round(value), abs_tol=0.05):
                return f"{round(value)} s"
            return f"{value:.1f} s"
        if value < 3600.0:
            minutes = value / 60.0
            if math.isclose(minutes, round(minutes), abs_tol=0.05):
                return f"{round(minutes)} min"
            return f"{minutes:.1f} min"
        hours = value / 3600.0
        if math.isclose(hours, round(hours), abs_tol=0.02):
            return f"{round(hours)} h"
        return f"{hours:.2g} h"

    _LONG_DURATION_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"^\s*([+-]?(?:\d+(?:[.,]\d*)?|[.,]\d+)(?:[eE][+-]?\d+)?)\s*(min|hr|h)\s*$",
        re.IGNORECASE,
    )

    @classmethod
    def _parse_custom_spectrogram_window(cls, text: str) -> float:
        cleaned = text.strip()
        if not cleaned:
            raise ValueError("Enter an accumulation time with a unit, e.g. 600 s, 10 min, or 1 h.")
        match = cls._LONG_DURATION_RE.match(cleaned)
        if match is not None:
            numeric_text, unit_text = match.groups()
            unit_lower = unit_text.lower()
            scale = 60.0 if unit_lower == "min" else 3600.0
            seconds = float(numeric_text.replace(",", ".")) * scale
        else:
            seconds = float(parse_quantity(cleaned, DIMENSION_TIME).si_value)
        max_s = _SpectrogramBuffer.MAX_CUSTOM_WINDOW_S
        if not math.isfinite(seconds) or not 1.0 <= seconds <= max_s:
            raise ValueError(
                f"Accumulation time must be between 1 s and {int(max_s // 3600)} h ({int(max_s)} s)."
            )
        return seconds

    def _active_spectrogram_targets(self) -> list[tuple[_AnritsuSpectrogramWidget, CaptionLabel]]:
        targets: list[tuple[_AnritsuSpectrogramWidget, CaptionLabel]] = [
            (self.spectrogram_plot, self.spectrogram_status)
        ]
        if self._spectrogram_window is not None:
            targets.append((self._spectrogram_window.spectrogram, self._spectrogram_window.status))
        if self._spectrum_window is not None and self._spectrum_window.show_spectrogram.isChecked():
            targets.append((self._spectrum_window.spectrogram, self._spectrum_window.spectrogram_status))
        return targets

    def _sync_spectrogram_controls(self) -> None:
        source = str(self.spectrogram_source.currentData() or "raw")
        raw_text = self.spectrogram_source.itemText(self.spectrogram_source.findData("raw"))
        window_s = float(self._spectrogram_window_seconds)
        rounded_s = round(window_s)
        preset_int = (
            rounded_s
            if math.isclose(window_s, rounded_s, abs_tol=1e-6)
            and rounded_s in (30, 60, 90, 120)
            else None
        )
        custom_text = "" if preset_int is not None else self._format_spectrogram_window_label(window_s)
        swapped = bool(self._spectrogram_swap_axes)

        if preset_int is not None:
            self._set_combo_data(self.spectrogram_window_span, preset_int)
        self._set_line_edit_text(self.spectrogram_custom_window, custom_text)
        self._set_checkbox_checked(self.spectrogram_swap_axes, swapped)
        self.spectrogram_plot.set_swap_axes(swapped)

        floating = self._spectrogram_window
        if floating is not None:
            floating.source.setItemText(floating.source.findData("raw"), raw_text)
            self._set_combo_data(floating.source, source)
            if preset_int is not None:
                self._set_combo_data(floating.window_span, preset_int)
            self._set_line_edit_text(floating.custom_window, custom_text)
            self._set_checkbox_checked(floating.swap_axes, swapped)
            floating.spectrogram.set_swap_axes(swapped)

        spectrum_win = self._spectrum_window
        if spectrum_win is not None:
            spectrum_win.spectrogram_source.setItemText(
                spectrum_win.spectrogram_source.findData("raw"), raw_text
            )
            self._set_combo_data(spectrum_win.spectrogram_source, source)
            if preset_int is not None:
                self._set_combo_data(spectrum_win.spectrogram_window_span, preset_int)
            spectrum_win.set_rolling_window_seconds(
                window_s, self._format_spectrogram_window_label(window_s)
            )
            self._set_line_edit_text(spectrum_win.spectrogram_custom_window, custom_text)
            self._set_checkbox_checked(spectrum_win.spectrogram_swap_axes, swapped)
            spectrum_win.spectrogram.set_swap_axes(swapped)

        self._sync_quicksave_button_summary()

    def _spectrogram_source_changed(self, *_args: object) -> None:
        self._sync_spectrogram_controls()
        self._refresh_spectrogram_display()

    def _spectrogram_preset_window_changed(self, *_args: object) -> None:
        window_s = int(self.spectrogram_window_span.currentData() or 30)
        self._spectrogram_window_seconds = float(window_s)
        self._spectrogram_buffer.set_max_window_s(self._spectrogram_window_seconds)
        self._sync_spectrogram_controls()
        self._refresh_spectrogram_display()

    def _spectrogram_controls_changed(self, *_args: object) -> None:
        self._spectrogram_preset_window_changed()

    def _floating_spectrogram_source_changed(self, source: str) -> None:
        self._set_combo_data(self.spectrogram_source, source)
        self._spectrogram_source_changed()

    def _floating_spectrogram_window_changed(self, window_s: int) -> None:
        self._set_combo_data(self.spectrogram_window_span, window_s)
        self._spectrogram_preset_window_changed()

    def _apply_custom_spectrogram_window(self, text: str) -> None:
        try:
            seconds = self._parse_custom_spectrogram_window(text)
        except (QuantityError, ValueError) as exc:
            message = f"Invalid spectrogram window: {exc}"
            for _plot, status_label in self._active_spectrogram_targets():
                status_label.setText(message)
            self.status.emit(message)
            return
        self._spectrogram_window_seconds = seconds
        self._spectrogram_buffer.set_max_window_s(seconds)
        self._sync_spectrogram_controls()
        self._refresh_spectrogram_display()
        self.status.emit(
            f"Anritsu spectrogram accumulation window set to {self._format_spectrogram_window_label(seconds)}"
        )

    def _set_spectrogram_swap_axes(self, swapped: bool) -> None:
        self._spectrogram_swap_axes = bool(swapped)
        self.spectrogram_ranges.set_swapped(self._spectrogram_swap_axes)
        self._sync_spectrogram_controls()
        self.spectrogram_ranges.fit()
        self._refresh_spectrogram_display()

    def _floating_spectrum_spectrogram_toggled(self, visible: bool) -> None:
        if visible:
            self._sync_spectrogram_controls()
            self._refresh_spectrogram_display()

    def _open_spectrogram_window(self) -> None:
        if self._spectrogram_window is None:
            floating = _AnritsuSpectrogramWindow(self)
            floating.source_changed.connect(
                self._floating_spectrogram_source_changed
            )
            floating.window_changed.connect(
                self._floating_spectrogram_window_changed
            )
            floating.custom_window_requested.connect(
                self._apply_custom_spectrogram_window
            )
            floating.swap_axes_changed.connect(
                self._set_spectrogram_swap_axes
            )
            floating.quicksave_requested.connect(
                lambda: self._trigger_quicksave(source_window="spectrogram_floating")
            )
            floating.record_requested.connect(
                self._open_transient_spectrogram_dialog
            )
            floating.closed.connect(self._spectrogram_window_closed)
            floating.set_quicksave_busy(self._quicksave_busy)
            self._spectrogram_window = floating
        floating = self._spectrogram_window
        self._sync_spectrogram_controls()
        self._present_floating_window(floating)
        self._refresh_spectrogram_display()

    def _spectrogram_window_closed(self) -> None:
        floating = self._spectrogram_window
        self._spectrogram_window = None
        if floating is not None:
            floating.deleteLater()

    def _open_transient_spectrogram_dialog(self) -> None:
        default_dir = self._active_sample_directory()
        if self._transient_spectrogram_dialog is None:
            dialog = TransientSpectrogramDialog(
                self,
                default_directory=default_dir,
                stay_on_top=self._has_visible_topmost_floating_window(),
            )
            dialog.set_quicksave_managed(True)
            dialog.recording_start_requested.connect(self._start_transient_recording)
            dialog.recording_stop_requested.connect(self._stop_transient_recording)
            dialog.import_live_buffer_requested.connect(self._import_live_buffer_to_transient_dialog)
            dialog.use_anritsu_reference_requested.connect(self._send_anritsu_reference_to_transient_dialog)
            dialog.quicksave_requested.connect(self._quicksave_from_transient_dialog)
            dialog.closed.connect(self._transient_spectrogram_dialog_closed)
            dialog.set_quicksave_busy(self._quicksave_busy)
            self._transient_spectrogram_dialog = dialog
        dialog = self._transient_spectrogram_dialog
        dialog.set_default_directory(default_dir)
        self._sync_transient_dialog_availability()
        self._present_floating_window(dialog, sync_topmost=True)

    def _transient_spectrogram_dialog_closed(self) -> None:
        if self._transient_recording_active:
            self._stop_transient_recording(completed=False, resume_live=True)
        dialog = self._transient_spectrogram_dialog
        self._transient_spectrogram_dialog = None
        if dialog is not None:
            dialog.deleteLater()

    def _send_anritsu_reference_to_transient_dialog(self) -> None:
        dialog = self._transient_spectrogram_dialog
        if dialog is None:
            return
        trace = self._reference_trace
        if trace is None:
            dialog.banner.show_message(
                "Capture or load a Reference spectrum on the Anritsu page first.",
                severity="warning",
            )
            return
        ref_meta = self._reference_spectrum
        if ref_meta is not None:
            label = f"Anritsu ref ({ref_meta.kind}, {ref_meta.average_count} avg)"
        else:
            label = "Anritsu page reference"
        try:
            reference = TransientReferenceSpectrum(
                frequencies_hz=np.asarray(trace.frequencies_hz, dtype=np.float64),
                powers_dbm=np.asarray(trace.powers_dbm, dtype=np.float64),
                label=label,
            )
        except ValueError as exc:
            dialog.banner.show_message(f"Could not apply Anritsu reference: {exc}", severity="error")
            return
        dialog.banner.clear_message()
        dialog.set_reference_spectrum(reference, auto_enable_mode=True)

    def _sync_transient_dialog_availability(self) -> None:
        dialog = self._transient_spectrogram_dialog
        if dialog is None:
            return
        connected = self._page_state != AnritsuPageState.DISCONNECTED
        can_start = (
            connected
            and self._trace_supported
            and not self._execution_controlled
            and not self._averaging_active
            and not self._correction_workspace_running()
            and not self._live_transition_pending
            and self._page_state in {AnritsuPageState.IDLE, AnritsuPageState.ERROR, AnritsuPageState.LIVE}
        )
        has_buffer = len(self._spectrogram_buffer._processing_rows) >= 2
        dialog.set_hardware_available(
            can_start,
            single_sweep_available=self._single_sweep_configured,
            has_live_buffer=has_buffer,
        )
        ref_meta = self._reference_spectrum
        ref_label = (
            f"{ref_meta.kind}, {ref_meta.average_count} avg, {ref_meta.points} pts"
            if ref_meta is not None
            else ("Active reference trace" if self._reference_trace is not None else "")
        )
        dialog.set_anritsu_reference_available(self._reference_trace is not None, label=ref_label)

    def _transient_metadata_snapshot(self) -> dict[str, str]:
        meta: dict[str, str] = {}
        if self._device_idn:
            meta["device_idn"] = self._device_idn
        full = self._last_full_readback
        if full is not None:
            meta["rbw_hz"] = f"{full.rbw_hz:.12g}"
            meta["detector"] = str(full.detector)
            meta["sweep_time_s"] = f"{full.sweep_time_s:.12g}"
            meta["reference_level_dbm"] = f"{full.reference_level_dbm:.6g}"
        elif self._last_configuration is not None:
            meta["reference_level_dbm"] = f"{self._last_configuration.reference_level_dbm:.6g}"
        meta["acquisition_mode"] = self._transient_recording_mode
        return meta

    def _start_transient_recording(
        self, target_frames: int, mode: str, skip_duplicates: bool
    ) -> None:
        dialog = self._transient_spectrogram_dialog
        if dialog is None or self._transient_recording_active:
            return
        if (
            self._execution_controlled
            or self._averaging_active
            or self._correction_workspace_running()
            or self._live_transition_pending
            or self._page_state not in {AnritsuPageState.IDLE, AnritsuPageState.ERROR, AnritsuPageState.LIVE}
        ):
            dialog.banner.show_message(
                "Cannot start recording while another Anritsu workflow is active or the analyzer is disconnected.",
                severity="warning",
            )
            return
        if mode == "single_sweep" and not self._single_sweep_configured:
            dialog.banner.show_message(
                "Verified single-sweep recording requires a qualified single-sweep protocol. "
                "Use Fast continuous (Live TRAC1) mode instead.",
                severity="warning",
            )
            return
        self._transient_recording_active = True
        self._transient_recording_mode = "single_sweep" if mode == "single_sweep" else "continuous"
        self._transient_recording_skip_duplicates = bool(skip_duplicates)
        self._transient_recording_last_powers = None
        self._transient_recording_skipped_duplicates = 0

        was_live = self._timer.isActive()
        self._transient_recording_resume_live = was_live
        if was_live:
            self._timer.stop()
            self._set_live_indicator("paused")

        source_label = "TRAC1_SINGLE" if self._transient_recording_mode == "single_sweep" else "TRAC1_CONT"
        dialog.set_recording_active(
            True,
            target_frames=target_frames,
            source_label=source_label,
            metadata=self._transient_metadata_snapshot(),
        )
        self._start_continuous_station_log_if_enabled(
            dialog,
            source_label=source_label,
            acquisition_mode=self._transient_recording_mode,
        )
        self._set_page_state(AnritsuPageState.RECORDING_SPECTROGRAM)
        self.status.emit(f"Anritsu transient spectrogram recording started ({target_frames} frames, {mode})")

        if self._transient_recording_mode == "continuous" and not was_live:
            self._transient_recording_stream_owned = True
            self._live_transition_pending = True
            self._controller.call("start_live", True)
        else:
            self._transient_recording_stream_owned = False
            self._request_next_transient_frame()

    @staticmethod
    def _normalize_session_reference_mode(mode: str | None) -> str:
        raw = str(mode or "none").strip()
        if raw in {"none", "difference_db", "subtract_power_signed"}:
            return raw
        if raw == "subtract_power":
            return "subtract_power_signed"
        return "none"

    def _start_continuous_station_log_if_enabled(
        self,
        dialog: TransientSpectrogramDialog,
        *,
        source_label: str,
        acquisition_mode: str,
    ) -> None:
        self._continuous_log_active = False
        self._continuous_log_closing = False
        self._active_continuous_log_path = None
        self._last_continuous_log_result = None
        self._continuous_log_committed_frames = 0
        if not dialog.continuous_station_log.isChecked():
            return
        try:
            from app.storage.spectrogram_session_store import build_spectrogram_session_path

            log_path = build_spectrogram_session_path(
                self._active_sample_directory(),
                kind="continuous",
                sample_target=getattr(self, "_manual_sample_target", None),
            )
            initial_snapshot = self._collect_station_parameter_snapshot()
            settings_source = (
                self._manual_settings_source_provider()
                if self._manual_settings_source_provider is not None
                else ""
            )
            reference: ReferenceSpectrum | TransientReferenceSpectrum | None = (
                dialog.current_reference
                if dialog.current_reference is not None
                else self._reference_spectrum
            )
            reference_mode = (
                self._normalize_session_reference_mode(
                    str(dialog.reference_mode.currentData() or "none")
                    if dialog.current_reference is not None
                    else str(self.reference_operation.currentData() or "none")
                )
                if reference is not None
                else "none"
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            dialog.set_continuous_log_status(
                f"Continuous station log unavailable: {exc}",
                severity="error",
            )
            self.status.emit(f"Continuous station log failed to start: {exc}")
            return
        self._continuous_log_active = True
        self._active_continuous_log_path = log_path
        dialog.set_continuous_log_status(f"Logging live to {log_path.name}…", path=log_path)
        self._continuous_log_controller.open_session(
            log_path,
            initial_snapshot,
            source_label=source_label,
            acquisition_mode=acquisition_mode,
            settings_source=settings_source,
            reference=reference,
            reference_mode=reference_mode,
        )

    @Slot(object)
    def _on_continuous_log_opened(self, path: object) -> None:
        log_path = path if isinstance(path, Path) else self._active_continuous_log_path
        if log_path is not None:
            self._active_continuous_log_path = log_path
            if self._transient_spectrogram_dialog is not None:
                self._transient_spectrogram_dialog.set_continuous_log_status(
                    f"Continuous log active: {log_path.name}",
                    path=log_path,
                )

    @Slot(int)
    def _on_continuous_log_frame_committed(self, count: int) -> None:
        self._continuous_log_committed_frames = int(count)
        dialog = self._transient_spectrogram_dialog
        path = self._active_continuous_log_path
        if dialog is not None and path is not None and self._continuous_log_active:
            dialog.set_continuous_log_status(
                f"Logged {count} synced frames → {path.name}",
                path=path,
            )

    @Slot(object)
    def _on_continuous_log_closed(self, result: object) -> None:
        self._continuous_log_active = False
        self._continuous_log_closing = False
        self._last_continuous_log_result = result
        if result is None:
            return
        path = (
            getattr(result, "hdf5_path", None)
            or getattr(result, "path", None)
            or self._active_continuous_log_path
        )
        frames = getattr(
            result,
            "committed_frame_count",
            getattr(result, "frame_count", self._continuous_log_committed_frames),
        )
        status = getattr(result, "status", "completed")
        if isinstance(path, Path):
            self._active_continuous_log_path = path
            summary = f"Continuous log saved ({status}, {frames} frames): {path.name}"
            if self._transient_spectrogram_dialog is not None:
                self._transient_spectrogram_dialog.set_continuous_log_status(
                    summary,
                    path=path,
                    severity="success" if status != "faulted" else "warning",
                )
            self.status.emit(summary)

    @Slot(str, str)
    def _on_continuous_log_failed(self, operation: str, message: str) -> None:
        if operation == "open":
            self._continuous_log_active = False
            self._continuous_log_closing = False
        elif operation == "close":
            self._continuous_log_closing = False
        text = f"Continuous station log {operation} failed: {message}"
        if self._transient_spectrogram_dialog is not None:
            self._transient_spectrogram_dialog.set_continuous_log_status(text, severity="error")
        self.status.emit(text)

    def _request_next_transient_frame(self) -> None:
        if (
            not self._transient_recording_active
            or self._execution_controlled
            or self._fetch_pending
            or self._live_transition_pending
        ):
            return
        if self._transient_recording_mode == "continuous":
            self._request_trace(fast=True)
        else:
            self._fetch_pending = True
            self._fetch_started_monotonic = time.monotonic()
            self._controller.call("unaveraged_sweep", "TRAC1")

    def _handle_transient_recorded_frame(
        self, operation: str, frame: SpectrumTrace, now: float
    ) -> None:
        dialog = self._transient_spectrogram_dialog
        if dialog is None or not self._transient_recording_active:
            return
        expected = _LIVE_FRAME_OPERATIONS if self._transient_recording_mode == "continuous" else {"unaveraged_sweep"}
        if operation not in expected:
            QTimer.singleShot(0, self._request_next_transient_frame)
            return
        if (
            self._transient_recording_mode == "continuous"
            and self._transient_recording_skip_duplicates
            and self._transient_recording_last_powers is not None
            and frame.powers_dbm == self._transient_recording_last_powers
        ):
            self._transient_recording_skipped_duplicates += 1
            dialog.note_skipped_duplicate(self._transient_recording_skipped_duplicates)
            QTimer.singleShot(5, self._request_next_transient_frame)
            return
        self._transient_recording_last_powers = frame.powers_dbm
        try:
            done = dialog.append_recorded_frame(
                frame,
                skipped_duplicates=self._transient_recording_skipped_duplicates,
                now=now,
            )
        except ValueError as exc:
            dialog.banner.show_message(f"Recording stopped: {exc}", severity="error")
            self._stop_transient_recording(completed=False, resume_live=False, error_text=f"Stopped: {exc}")
            return
        if self._continuous_log_active:
            snapshot = self._collect_station_parameter_snapshot()
            self._continuous_log_controller.append_frame(
                frame,
                dialog.last_recorded_elapsed_s,
                snapshot,
            )
        if done:
            self._stop_transient_recording(completed=True)
        else:
            QTimer.singleShot(0, self._request_next_transient_frame)

    def _stop_transient_recording(
        self,
        *,
        completed: bool = False,
        resume_live: bool = True,
        release_stream: bool = True,
        error_text: str = "",
    ) -> None:
        if not self._transient_recording_active:
            return
        self._transient_recording_active = False
        if self._continuous_log_active:
            terminal_status: Literal["completed", "aborted", "faulted"] = (
                "completed" if completed else ("faulted" if error_text else "aborted")
            )
            reason = error_text or ("completed" if completed else "stopped by operator")
            final_snapshot = self._collect_station_parameter_snapshot()
            self._continuous_log_active = False
            self._continuous_log_closing = True
            self._continuous_log_controller.close_session(
                terminal_status,
                final_snapshot=final_snapshot,
                reason=reason,
            )
        if self._fetch_pending and self._pending_fetch_discard is None:
            self._pending_fetch_discard = "stopped"
        dialog = self._transient_spectrogram_dialog
        if dialog is not None:
            dialog.finish_recording(completed=completed, status_text=error_text)
        stream_owned = self._transient_recording_stream_owned
        should_resume = self._transient_recording_resume_live and resume_live and not self._execution_controlled
        self._transient_recording_resume_live = False

        if not release_stream:
            self._transient_recording_stream_owned = False
            return
        if stream_owned and not self._execution_controlled:
            self._live_transition_pending = True
            self._set_page_state(AnritsuPageState.STOPPING)
            self._controller.call("stop_live")
            return
        self._transient_recording_stream_owned = False
        if should_resume:
            self._timer.start(self.refresh.value())
            self._set_live_indicator("on", self._live_frame_count)
            self._set_page_state(AnritsuPageState.LIVE)
        elif self._page_state not in {AnritsuPageState.DISCONNECTED, AnritsuPageState.ERROR}:
            self._set_page_state(AnritsuPageState.IDLE)

    def _import_live_buffer_to_transient_dialog(self) -> None:
        dialog = self._transient_spectrogram_dialog
        if dialog is None:
            return
        capture = self._spectrogram_buffer.capture_snapshot(
            self._spectrogram_window_seconds,
            processing=True,
            source_label="LIVE_BUFFER",
            metadata=self._transient_metadata_snapshot(),
        )
        if capture is None or capture.frame_count < 2:
            dialog.banner.show_message(
                "Need at least 2 frames in the Live spectrogram buffer to analyze.",
                severity="warning",
            )
            return
        dialog.load_capture(
            capture,
            status_text=f"Imported {capture.frame_count} frames from Live buffer. Analyzing variants…",
        )

    def _single_frame_quicksave_capture(self, trace: SpectrumTrace) -> SpectrogramCapture:
        freqs = np.asarray(trace.frequencies_hz, dtype=np.float64)
        powers = np.asarray(trace.powers_dbm, dtype=np.float64).reshape(1, -1)
        acquired = trace.acquired_at_utc
        if acquired.tzinfo is None or acquired.utcoffset() is None:
            acquired = acquired.replace(tzinfo=UTC)
        else:
            acquired = acquired.astimezone(UTC)
        return SpectrogramCapture(
            frequencies_hz=freqs,
            timestamps_s=np.asarray([0.0], dtype=np.float64),
            powers_dbm=powers,
            acquired_at_utc=(acquired,),
            source_label=trace.trace_name or "TRAC1",
            metadata=self._transient_metadata_snapshot(),
        )

    def _quicksave_summary(self) -> tuple[str, str]:
        window_s = float(self._spectrogram_window_seconds)
        window_label = self._format_spectrogram_window_label(window_s)
        frame_count, buffered_span_s = self._spectrogram_buffer.window_stats(window_s)
        if frame_count > 0:
            label = f"QuickSave ({window_label} · {frame_count} fr)"
            span_label = self._format_buffered_span_label(buffered_span_s)
            span_detail = (
                f"{frame_count} frame(s) spanning {span_label}"
                if frame_count > 1
                else "1 buffered frame"
            )
            tooltip = (
                f"Snapshots the last {window_label} accumulated in the rolling Live spectrogram buffer "
                f"(currently {span_detail}), plus the current trace, active reference, PNG preview, "
                "and all connected station device parameters into the active sample folder.\n"
                "Adjust the rolling window (30 s / 60 s / 90 s / 120 s / Custom up to 24 h) to change how much history QuickSave saves."
            )
        elif self._preview_input_trace is not None:
            label = f"QuickSave ({window_label})"
            tooltip = (
                f"Snapshots the last {window_label} accumulated in the rolling Live spectrogram buffer "
                "(Live buffer is empty — will save 1 trace snapshot), plus active reference, PNG preview, "
                "and all connected station device parameters into the active sample folder.\n"
                "Start Live to accumulate rolling spectrogram history (30 s / 60 s / 90 s / 120 s / Custom up to 24 h)."
            )
        else:
            label = f"QuickSave ({window_label})"
            tooltip = (
                f"Snapshots the last {window_label} accumulated in the rolling Live spectrogram buffer "
                "(30 s / 60 s / 90 s / 120 s / Custom up to 24 h), or 1 trace if Live hasn't buffered frames yet, "
                "plus current trace, active reference, PNG preview, and all connected station device parameters.\n"
                "Acquire a spectrum or start Live first."
            )
        return label, tooltip

    def _sync_quicksave_button_summary(self) -> None:
        label, tooltip = self._quicksave_summary()
        if not self._quicksave_busy and self.spectrogram_quicksave_button.text() != label:
            self.spectrogram_quicksave_button.setText(label)
        if self.spectrogram_quicksave_button.toolTip() != tooltip:
            self.spectrogram_quicksave_button.setToolTip(tooltip)
        if self._spectrum_window is not None:
            self._spectrum_window.set_quicksave_summary(label, tooltip)
        if self._spectrogram_window is not None:
            self._spectrogram_window.set_quicksave_summary(label, tooltip)

    def _sync_quicksave_busy_ui(self) -> None:
        busy = self._quicksave_busy
        label, tooltip = self._quicksave_summary()
        self.spectrogram_quicksave_button.setEnabled(not busy)
        self.spectrogram_quicksave_button.setText("QuickSaving…" if busy else label)
        self.spectrogram_quicksave_button.setToolTip(tooltip)
        if self._spectrum_window is not None:
            self._spectrum_window.set_quicksave_summary(label, tooltip)
            self._spectrum_window.set_quicksave_busy(busy)
        if self._spectrogram_window is not None:
            self._spectrogram_window.set_quicksave_summary(label, tooltip)
            self._spectrogram_window.set_quicksave_busy(busy)
        if self._transient_spectrogram_dialog is not None:
            self._transient_spectrogram_dialog.set_quicksave_busy(busy)

    def _set_quicksave_feedback_for_window(
        self,
        source_window: str,
        message: str,
        *,
        severity: str = "success",
        saved_path: Path | None = None,
    ) -> None:
        is_error = severity in {"error", "warning"}
        notify = severity in {"success", "warning", "error"}
        tooltip = str(saved_path) if saved_path is not None else message
        if source_window == "spectrum_floating" and self._spectrum_window is not None:
            self._spectrum_window.set_quicksave_status(
                message,
                error=is_error,
                severity=severity,
                tooltip=tooltip,
                notify=notify,
            )
        elif source_window == "spectrogram_floating" and self._spectrogram_window is not None:
            self._spectrogram_window.set_quicksave_status(
                message,
                error=is_error,
                severity=severity,
                tooltip=tooltip,
                notify=notify,
            )
        elif source_window == "transient_dialog" and self._transient_spectrogram_dialog is not None:
            self._transient_spectrogram_dialog.set_quicksave_feedback(
                message,
                severity=severity,
                saved_path=saved_path,
            )
        else:
            target_name = "errorText" if is_error else "muted"
            if self.spectrogram_quicksave_status.objectName() != target_name:
                self.spectrogram_quicksave_status.setObjectName(target_name)
                style = self.spectrogram_quicksave_status.style()
                if style is not None:
                    style.unpolish(self.spectrogram_quicksave_status)
                    style.polish(self.spectrogram_quicksave_status)
            self.spectrogram_quicksave_status.setText(message)
            self.spectrogram_quicksave_status.setToolTip(tooltip)
            self.spectrogram_quicksave_status.setVisible(bool(message))
            if notify and message:
                self.banner.show_message(
                    message,
                    severity=severity,
                    timeout_ms=7000 if severity == "success" else 10_000,
                )
        self.status.emit(message)

    def _quicksave_from_transient_dialog(self) -> None:
        dialog = self._transient_spectrogram_dialog
        if dialog is None:
            return
        self._trigger_quicksave(
            source_window="transient_dialog",
            capture_override=dialog.current_capture,
            reference_override=dialog.current_reference,
            reference_mode_override=str(dialog.reference_mode.currentData() or "none"),
            swap_axes_override=dialog.swap_axes.isChecked(),
        )

    def _trigger_quicksave(
        self,
        *,
        source_window: str = "spectrogram_floating",
        capture_override: SpectrogramCapture | None = None,
        reference_override: ReferenceSpectrum | TransientReferenceSpectrum | None = None,
        reference_mode_override: str | None = None,
        swap_axes_override: bool | None = None,
    ) -> None:
        if self._quicksave_busy:
            return
        capture = capture_override
        if capture is None:
            capture = self._spectrogram_buffer.capture_snapshot(
                self._spectrogram_window_seconds,
                processing=True,
                source_label="LIVE_BUFFER",
                metadata=self._transient_metadata_snapshot(),
            )
        if capture is None and self._preview_input_trace is not None:
            try:
                capture = self._single_frame_quicksave_capture(self._preview_input_trace)
            except ValueError as exc:
                self._set_quicksave_feedback_for_window(
                    source_window,
                    f"Cannot QuickSave current trace: {exc}",
                    severity="error",
                )
                return
        if capture is None:
            self._set_quicksave_feedback_for_window(
                source_window,
                "Nothing to QuickSave yet — acquire a spectrum or start Live first.",
                severity="warning",
            )
            return
        try:
            from app.storage.spectrogram_session_store import QuickSaveRequest

            station = self._collect_station_parameter_snapshot()
            reference: ReferenceSpectrum | TransientReferenceSpectrum | None = reference_override
            if reference is None:
                if self._reference_spectrum is not None:
                    reference = self._reference_spectrum
                elif self._reference_trace is not None:
                    reference = TransientReferenceSpectrum(
                        frequencies_hz=np.asarray(self._reference_trace.frequencies_hz, dtype=np.float64),
                        powers_dbm=np.asarray(self._reference_trace.powers_dbm, dtype=np.float64),
                        label="Anritsu active reference",
                    )
            reference_mode = (
                self._normalize_session_reference_mode(
                    reference_mode_override
                    if reference_mode_override is not None
                    else str(self.reference_operation.currentData() or "none")
                )
                if reference is not None
                else "none"
            )
            saved_display = (
                SavedSpectrumView(self._display_state.traces, self._display_state.primary_key)
                if self._display_state.traces
                else None
            )
            settings_source = (
                self._manual_settings_source_provider()
                if self._manual_settings_source_provider is not None
                else ""
            )
            request = QuickSaveRequest(
                capture=capture,
                station=station,
                directory=self._active_sample_directory(),
                source_window=source_window,
                current_trace=self._preview_input_trace,
                reference=reference,
                reference_mode=reference_mode,
                saved_display=saved_display,
                window_seconds=float(self._spectrogram_window_seconds),
                spectrogram_source=str(self.spectrogram_source.currentData() or "raw"),
                swap_axes=(
                    bool(swap_axes_override)
                    if swap_axes_override is not None
                    else bool(self._spectrogram_swap_axes)
                ),
                settings_source=settings_source,
                write_png=True,
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            self._set_quicksave_feedback_for_window(
                source_window,
                f"QuickSave preparation failed: {exc}",
                severity="error",
            )
            return

        self._quicksave_busy = True
        self._sync_quicksave_busy_ui()
        self._set_quicksave_feedback_for_window(
            source_window,
            f"QuickSaving {capture.frame_count} frame(s) + {len(station.devices)} device(s)…",
            severity="info",
        )
        task = _QuickSaveTask(source_window, request)
        self._active_quicksave_tasks.add(task)
        task.signals.finished.connect(self._on_quicksave_finished)
        QThreadPool.globalInstance().start(task)

    @Slot(object, str, object, object)
    def _on_quicksave_finished(
        self,
        task: object,
        source_window: str,
        result: object,
        error: object,
    ) -> None:
        if isinstance(task, _QuickSaveTask):
            self._active_quicksave_tasks.discard(task)
        self._quicksave_busy = bool(self._active_quicksave_tasks)
        self._sync_quicksave_busy_ui()
        if error:
            self._set_quicksave_feedback_for_window(
                source_window,
                f"QuickSave failed: {error}",
                severity="error",
            )
            return
        self._last_quicksave_result = result
        hdf5_path = getattr(result, "hdf5_path", None)
        frame_count = getattr(result, "frame_count", 0)
        device_count = getattr(result, "device_count", 0)
        param_count = getattr(result, "parameter_count", 0)
        name = hdf5_path.name if isinstance(hdf5_path, Path) else str(hdf5_path or "quicksave.h5")
        request = getattr(task, "_request", None)
        capture = getattr(request, "capture", None)
        duration_s = float(getattr(capture, "duration_s", 0.0) or 0.0)
        window_seconds = getattr(request, "window_seconds", None)
        if frame_count <= 1:
            span_summary = "1 trace"
        elif duration_s > 0.0 and isinstance(window_seconds, (int, float)) and window_seconds > 0:
            span_summary = (
                f"{frame_count} fr · {self._format_buffered_span_label(duration_s)} "
                f"of {self._format_spectrogram_window_label(float(window_seconds))} window"
            )
        elif duration_s > 0.0:
            span_summary = f"{frame_count} fr · {self._format_buffered_span_label(duration_s)}"
        else:
            span_summary = f"{frame_count} fr"
        self._set_quicksave_feedback_for_window(
            source_window,
            f"QuickSaved {name} ({span_summary} · {device_count} devices · {param_count} params)",
            severity="success",
            saved_path=hdf5_path if isinstance(hdf5_path, Path) else None,
        )

    def _open_spectrum_window(self) -> None:
        """Mirror completed traces with controls for the same page-owned Live session."""

        if self._spectrum_window is None:
            floating = _AnritsuSpectrumWindow(self)
            floating.closed.connect(self._spectrum_window_closed)
            floating.start_live.clicked.connect(lambda: self.toggle_live() if not self._timer.isActive() else None)
            floating.stop_live.clicked.connect(lambda: self.toggle_live() if self._timer.isActive() else None)
            floating.live_average.clicked.connect(self._open_live_average_setup)
            floating.show_live_frame.toggled.connect(self.show_live_frame.setChecked)
            floating.stripes.toggle.checkedChanged.connect(self._set_stripes_enabled)
            floating.stripes.settings.clicked.connect(self._open_stripe_setup)
            floating.peak_table.clicked.connect(self._open_peak_table)
            floating.show_absolute.toggled.connect(self.show_absolute.setChecked)
            floating.spectrogram_toggled.connect(self._floating_spectrum_spectrogram_toggled)
            floating.spectrogram_source_changed.connect(self._floating_spectrogram_source_changed)
            floating.spectrogram_window_changed.connect(self._floating_spectrogram_window_changed)
            floating.spectrogram_custom_window_requested.connect(self._apply_custom_spectrogram_window)
            floating.spectrogram_swap_axes_changed.connect(self._set_spectrogram_swap_axes)
            floating.quicksave_requested.connect(
                lambda: self._trigger_quicksave(source_window="spectrum_floating")
            )
            floating.record_spectrogram_requested.connect(self._open_transient_spectrogram_dialog)
            floating.spectrum.status_changed.connect(self.status.emit)
            floating.spectrum.display_resumed.connect(self._refresh_spectrum_display)
            floating.spectrum.display_resumed.connect(self._sync_peak_markers)
            floating.set_quicksave_busy(self._quicksave_busy)
            self._spectrum_window = floating
        floating = self._spectrum_window
        self._sync_spectrogram_controls()
        self._present_floating_window(floating)
        self._apply_page_state()
        self._refresh_spectrum_display()
        if floating.show_spectrogram.isChecked():
            self._refresh_spectrogram_display()
        if self._preview_input_trace is not None:
            self._update_signal_analysis(self._preview_input_trace)

    def _spectrum_window_closed(self) -> None:
        floating = self._spectrum_window
        self._spectrum_window = None
        if floating is not None:
            floating.spectrum.cleanup_plot()
            floating.deleteLater()

    def _spectrogram_matrix(
        self, *, source: str, window_s: float,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, str, str] | None:
        if source not in {"current", "raw"}:
            raise ValueError("Choose the current correction or the raw input for the spectrogram.")
        if (self._selected_cleanup_modes() or self._analysis_parameters.temporal_average_frames > 1
                or (source == "current" and self.reference_operation.currentData() != "none")):
            return self._filtered_spectrogram_matrix(source, window_s)
        return self._raw_spectrogram_matrix(window_s)

    def _validate_display_reference(self, frequencies) -> None:
        reference = self._reference_trace
        if reference is None:
            raise ValueError("Configure a captured or loaded reference first.")
        if not frequency_grids_match(frequencies, reference.frequencies_hz):
            raise ValueError("Reference frequency grid differs from the current spectrum.")
        if self._reference_spectrum is not None:
            level = self._reference_spectrum.reference_level_dbm
            current = self._last_configuration.reference_level_dbm if self._last_configuration is not None else None
            if level is not None and current is not None and not math.isclose(level, current, abs_tol=.005):
                raise ValueError(f"Reference level differs ({current:g} dBm current, {level:g} dBm reference).")
            self._validate_reference_acquisition_compatibility(self._reference_spectrum)

    def _raw_spectrogram_matrix(self, window_s: float):
        # Matrix assembly and contrast estimation belong to the CPU worker
        # even when no filters are selected. Share immutable display rows.
        return self._filtered_spectrogram_matrix("raw", window_s, raw_unprocessed=True)

    def _refresh_spectrogram_display(self) -> None:
        self._sync_quicksave_button_summary()
        if not self._spectrogram_preview_active():
            return
        source = str(self.spectrogram_source.currentData() or "raw")
        window_s = float(self._spectrogram_window_seconds)
        window_label = self._format_spectrogram_window_label(window_s)
        targets = self._active_spectrogram_targets()
        try:
            data = self._spectrogram_matrix(source=source, window_s=window_s)
        except ValueError as exc:
            message = str(exc)
            for plot, status_label in targets:
                plot.clear()
                status_label.setText(message)
            return
        if data is None:
            message = (
                "Filtering completed spectrogram frames…"
                if self._selected_cleanup_modes() and self._spectrogram_buffer.row_count
                else "Start Live to accumulate a rolling spectrogram."
            )
            for plot, status_label in targets:
                plot.clear()
                status_label.setText(message)
            return
        frequencies, elapsed, matrix, unit, label = data
        outcome = self._spectrogram_filter_outcome
        levels = outcome.color_levels if outcome is not None and matrix is outcome.matrix else None
        captures = "blocks" if self._instrument_average_preview else "frames"
        message = (
            f"{label} · completed {captures}: {matrix.shape[0]} · "
            f"{matrix.shape[1]} frequency point(s) · rolling {window_label}"
        )
        for plot, status_label in targets:
            plot.set_swap_axes(self._spectrogram_swap_axes)
            plot.set_data(frequencies, elapsed, matrix, unit=unit, color_levels=levels)
            status_label.setText(message)

    def _background_display_changed(self, context, result, description):
        # Recording and ordinary Live publish into the same preview pipeline.
        # The archive's quantitative/averaged result remains in its workspace.
        raw = self.correction_workspace._latest_raw
        if raw is not None and raw is not self._latest_trace:
            self._show_trace(raw, update_controls=False)
        self._update_correction_summary()

    def _reference_operation_changed(self, *_args: object) -> None:
        if self._changing_correction:
            return
        operation = str(self.reference_operation.currentData() or "none")
        should_show = operation != "none"
        if should_show:
            self._reference_operation_selection = operation
        self._changing_correction = True
        self.correction_controls.reference.setChecked(should_show)
        if should_show:
            self.cleanup_filters["background"].setChecked(False)
            self._background_filter_enabled = False
        self._changing_correction = False
        if should_show:
            self.show_processed.setChecked(True)
            self.show_raw.setChecked(False)
            self.show_average.setChecked(False)
            self.show_reference.setChecked(False)
        else:
            self.show_processed.setChecked(False)
            if not any((self.show_raw.isChecked(), self.show_average.isChecked(), self.show_reference.isChecked())):
                self.show_raw.setChecked(True)
        if should_show and self._reference_trace is None:
            self._set_analysis_status(
                "Capture or load a reference before displaying Raw − reference."
            )
        self._display_revision += 1
        self._analysis_source_selection = "auto"
        self._invalidate_analysis_results()
        self._invalidate_spectrogram_filters()
        self._refresh_spectrum_display(auto_range=True)
        self._sync_emi_filter()
        self._refresh_spectrogram_display()
        self._update_correction_summary()
        if self._preview_input_trace is not None:
            self._update_signal_analysis(self._preview_input_trace, allow_fast_path=False)

    def _sync_analysis_source_combo(
        self, candidates: SpectrumDisplayState, visible: Mapping[str, bool]
    ) -> None:
        choices = tuple(trace for trace in candidates.traces if visible.get(trace.key, False))
        if (not self._stripe_enabled and self._rolling_average_trace is None
                and self.cleanup_filters["background"].isChecked()):
            raw = candidates.by_key.get("raw")
            choices = (raw,) if raw is not None else ()
            self._analysis_source_selection = "raw"
        # With only Analysis visible, retain the source that produced it.
        if not choices and self.show_analysis.isChecked():
            retained = candidates.by_key.get(self._analysis_source_key)
            if retained is not None:
                choices = (retained,)
        keys = {trace.key for trace in choices}
        selection = self._analysis_source_selection
        if selection not in keys:
            selection = "auto"
        automatic_key = candidates.primary_key if self._stripe_enabled else next(
            (key for key in ("processed", "averaged", "reference", "raw") if key in keys), None
        )
        source_key = automatic_key if selection == "auto" else selection
        automatic_label = (
            f"Automatic · {candidates.by_key[automatic_key].label} [{candidates.by_key[automatic_key].unit}]"
            if automatic_key is not None else "Automatic · no visible spectrum"
        )
        current_items = [
            (self.analysis_source.itemData(i), self.analysis_source.itemText(i))
            for i in range(self.analysis_source.count())
        ]
        desired_items = [("auto", automatic_label)] + [
            (trace.key, f"{trace.label} [{trace.unit}]") for trace in choices
        ]
        self._analysis_source_selection = selection
        if source_key != self._analysis_source_key:
            self._invalidate_analysis_results()
            self._analysis_source_key = source_key
        if current_items != desired_items:
            blocked = self.analysis_source.blockSignals(True)
            self.analysis_source.clear()
            for key, text in desired_items:
                self.analysis_source.addItem(text, userData=key)
            index = self.analysis_source.findData(selection)
            self.analysis_source.setCurrentIndex(max(index, 0))
            self.analysis_source.blockSignals(blocked)
        else:
            idx = self.analysis_source.findData(selection)
            if idx >= 0 and self.analysis_source.currentIndex() != idx:
                blocked = self.analysis_source.blockSignals(True)
                self.analysis_source.setCurrentIndex(idx)
                self.analysis_source.blockSignals(blocked)

    def _display_average_trace(self) -> SpectrumTrace | None:
        return self._rolling_average_trace or self._averaged_trace

    def _stripe_template_for(self, context, profile, *, fit_manual_offsets: bool = True):
        settings = self._stripe_settings
        if isinstance(settings, AutomaticStripeSettings) and getattr(profile, "averaging_source", "pc") == "instrument":
            raise ValueError("Automatic Stripes needs individual background frames. Record a PyLab Live background.")
        manual_bands_only = isinstance(settings, StripeBands) and not fit_manual_offsets
        key = (profile, context.context_id, settings, manual_bands_only)
        if self._stripe_template is None or self._stripe_template[0] != key:
            problem = None
            try:
                if isinstance(settings, AutomaticStripeSettings):
                    template = build_automatic_stripe_template(
                        context.frequencies_hz, profile.mean_w, profile.sample_variance_w2,
                        rbw_hz=self._background_config_snapshot.rbw_hz, protected_hz=settings.protected_hz,
                    )
                    method = ("live_automatic_stripe_subtraction_v1", f"detected stripe bands Hz {template.bands_hz}")
                elif manual_bands_only:
                    template = None
                    method = (f"stripe bands Hz {settings.bands_hz}",)
                else:
                    template = build_stripe_offsets(context.frequencies_hz, profile.mean_w, settings)
                    method = ("live_stripe_subtraction_v1", f"stripe bands Hz {settings.bands_hz}",
                              f"shoulder Hz {settings.shoulder_hz}")
                evidence = (
                    *method, f"background profile {profile.profile_id}",
                    f"background hash {profile.content_hash}", f"background context {context.context_id}",
                    f"protected bands Hz {settings.protected_hz}", "signed power subtraction",
                )
            except ValueError as exc:
                template, evidence, problem = None, (), str(exc)
            self._stripe_template = (key, template, evidence, problem)
        _, template, evidence, problem = self._stripe_template
        if problem:
            raise ValueError(problem)
        return template, evidence

    def _live_stripe_display(
        self, trace: SpectrumTrace | None, *, averaged: bool, reference_operation: str, report_status: bool = True,
    ) -> SpectrumDisplayState:
        revision = self._display_revision
        controls = self.stripe_controls
        if trace is None:
            if report_status:
                controls.status.setText("Stripes · waiting for a spectrum.")
                controls.set_detected_bands(())
            return display_state((), revision)

        try:
            input_power_w = dbm_to_w(trace.powers_dbm)
        except ValueError as exc:
            if report_status:
                controls.status.setText(f"Stripes · spectrum unavailable · {exc}")
                controls.set_detected_bands(())
            return display_state((), revision)
        view = str(controls.view.currentData() or "corrected")
        provenance = ("averaged", "stripe_input") if averaged else ("raw", "stripe_input")
        values, unit = input_power_w, "W"
        reference_dbm, reference_problem = None, None
        if view != "removed" and reference_operation != "none":
            try:
                self._validate_display_reference(trace.frequencies_hz)
                if trace is self._reference_trace:
                    raise ValueError("Acquire a new spectrum after capturing the reference.")
                reference_dbm = self._reference_trace.powers_dbm
            except ValueError as exc:
                reference_problem = str(exc)

        bands_hz = ()
        masked = None
        reconstruction_bands_hz = None
        estimated_bands_hz = ()
        paired = False
        try:
            if self._latest_trace_is_execution_preview or self._execution_controlled:
                raise ValueError("Wait until the Run Engine releases acquisition.")
            if self._correction_workspace_running():
                raise ValueError("Wait until the new background has been collected.")
            context, profile = self._background_for_filter(trace.frequencies_hz)
            template, evidence = self._stripe_template_for(context, profile, fit_manual_offsets=view != "reconstructed")
            offsets = template
            detail = f"Stripes · Manual · {controls.view.currentText()}"
            if isinstance(template, AutomaticStripeTemplate):
                bands_hz = template.reconstruction_bands_hz if view == "reconstructed" else template.bands_hz
                if not bands_hz:
                    view = "input"
                    detail = template.notes[0] if template.notes else "No stable narrow lines found in the background."
                    detail = f"Stripes · {detail}"
                elif view == "input":
                    detail = f"Stripes · Input · {len(bands_hz)} automatic bands detected"
                elif view == "corrected" and reference_dbm is not None and reference_operation == "difference_db":
                    pair = template.balance_reference(input_power_w, dbm_to_w(reference_dbm))
                    values, unit, _ = apply_stripe_reference(pair.signal_w, pair.reference_w, reference_operation)
                    paired = True
                    unresolved = pair.unresolved_bands_hz
                    detail = f"Stripes · {len(bands_hz) - len(unresolved)}/{len(bands_hz)} bands matched to reference"
                    evidence += ("reference_band_balance_v1",)
                    if unresolved:
                        detail += f" · {len(unresolved)} unresolved bands"
                        evidence += (f"unresolved stripe bands Hz {unresolved}",)
                elif view not in {"masked", "reconstructed"}:
                    offsets, skipped = template.offsets_for(input_power_w)
                    detail = f"Stripes · {len(bands_hz) - len(skipped)}/{len(bands_hz)} bands applied to signal"
                    if skipped:
                        evidence += (f"skipped stripe bands Hz {skipped}",)
                        detail += " · current spectrum differs from background in skipped bands"
            if view in {"masked", "reconstructed"}:
                ranges = bands_hz if isinstance(template, AutomaticStripeTemplate) else self._stripe_settings.bands_hz
                if view == "masked":
                    provenance += tuple(tag for tag in evidence if tag != "signed power subtraction")
                    masked = stripe_band_mask(trace.frequencies_hz, ranges, self._stripe_settings.protected_hz)
                    detail = f"Stripes · Masked {np.count_nonzero(masked)} bins in {len(ranges)} bands"
                    provenance += (f"masked stripe bands Hz {ranges}",)
                else:
                    provenance += tuple(tag for tag in evidence
                                        if tag not in {"signed power subtraction", "live_automatic_stripe_subtraction_v1"}
                                        and not tag.startswith("detected stripe bands Hz "))
                    reconstruction_bands_hz = ranges
                    provenance += (f"background bands for reconstruction Hz {ranges}",)
                    detail = f"Stripes · Reconstructing {len(ranges)} bands"
            elif view != "input":
                if not paired:
                    values = offsets if view == "removed" else input_power_w - offsets
                provenance += (*evidence, f"stripe {view}")
            detail += f" · {profile.profile_id} ({profile.sweep_count} reads)"
            if not profile.signal_free_qualified:
                detail += " · preview from operator-selected background"
        except ValueError as exc:
            view = "input"
            detail = f"Stripes · showing input · {exc}"

        if paired:
            provenance += ("reference", reference_operation)
            detail += f" · Reference [{unit}]"
        elif view != "removed" and reference_dbm is not None:
            try:
                if view == "corrected":
                    # Apply the same template to both operands so a line in
                    # the reference alone does not appear as a dip in dB.
                    reference_w = dbm_to_w(reference_dbm)
                    if isinstance(template, AutomaticStripeTemplate):
                        reference_offsets, skipped = template.offsets_for(reference_w)
                    else:
                        reference_offsets, skipped = offsets, ()
                    values, unit, missing = apply_stripe_reference(values, reference_w - reference_offsets, reference_operation)
                    if bands_hz:
                        detail += f" · {len(bands_hz) - len(skipped)}/{len(bands_hz)} applied to reference"
                    if skipped:
                        provenance += (f"skipped reference stripe bands Hz {skipped}",)
                    if missing:
                        detail += f" · {missing} gaps from nonpositive corrected power"
                else:
                    values, unit = apply_reference_operation(trace.powers_dbm, reference_dbm, reference_operation)
                provenance += ("reference", reference_operation)
                detail += f" · Reference [{unit}]"
            except ValueError as exc:
                reference_problem = str(exc)

        if reference_problem:
            detail += f" · Reference unavailable · {reference_problem}"
        if masked is not None:
            values = np.where(masked, np.nan, values)
        if reconstruction_bands_hz is not None:
            try:
                reconstructed = reconstruct_stripe_bands(
                    trace.frequencies_hz, values, reconstruction_bands_hz, self._stripe_settings.protected_hz,
                )
            except ValueError as exc:
                view = "input"
                detail += f" · Reconstruction unavailable · {exc}"
            else:
                values = reconstructed.values
                estimated_bands_hz = reconstructed.estimated_bands_hz
                detail += f" · Shaded estimate · {reconstructed.estimated_count} bins"
                provenance += ("linear interpolation in stripe bands", f"estimated stripe bands Hz {estimated_bands_hz}")
                if reconstructed.skipped_count:
                    detail += f" · {reconstructed.skipped_count} bins without usable neighbors"

        if view == "corrected" and "reference" not in provenance:
            below_zero = np.count_nonzero(values < 0)
            if below_zero:
                detail += f" · {below_zero} bins below zero after subtraction"
        if report_status:
            if controls.status.text() != detail:
                controls.status.setText(detail)
            controls.set_detected_bands(bands_hz)
        label = {"input": "Stripe input", "corrected": "Stripe corrected", "removed": "Removed stripes",
                 "masked": "Stripe bands masked", "reconstructed": "Stripe band estimates"}[view]
        if paired:
            label = "Stripe balanced"
        if "reference" in provenance:
            label += " · Reference"
        if averaged and view != "removed":
            method = "Anritsu average" if self._instrument_average_preview else "Live average"
            label = f"{method} · {label}"
        return display_state((SpectrumDisplayTrace(
            f"stripe_{view}", label, trace.frequencies_hz, tuple(values), unit, revision, provenance, estimated_bands_hz,
        ),), revision)

    def _render_stripe_display(self, state: SpectrumDisplayState, *, auto_range: bool) -> None:
        source = state.selected
        has_filters = source is not None and bool(self._stripe_cleanup_modes(source.key))
        self.show_analysis.setEnabled(has_filters)
        self.overlay_analysis_source.setEnabled(has_filters)
        if not has_filters or not self.show_analysis.isChecked():
            self._render_spectrum_state(state, auto_range=auto_range)
            return

        cleanup = self._cleanup_result
        snapshot = self._analysis_source_snapshot
        if (cleanup is None or snapshot is None or snapshot.key != source.key or snapshot.unit != source.unit
                or (snapshot.frequencies_hz is not source.frequencies_hz
                    and not frequency_grids_match(snapshot.frequencies_hz, source.frequencies_hz))):
            self._render_spectrum_state(display_state((), state.frame_id), auto_range=auto_range, processing_pending=True)
            return
        if cleanup.applied_modes:
            filtered = replace(snapshot, key=f"analysis:{snapshot.key}", label=f"Filtered · {snapshot.label}",
                               values=cleanup.values, provenance=(*snapshot.provenance, "analysis", cleanup.method))
            comparison = (snapshot,) if self.overlay_analysis_source.isChecked() else ()
            live = tuple(trace for trace in state.traces if trace.key == "live_frame")
            state = display_state((*comparison, *live, filtered), state.frame_id)
        self._render_spectrum_state(state, auto_range=auto_range, analysis_source_key=source.key)

    def _sync_live_frame_controls(self, available: bool, *, stripes_removed: bool) -> None:
        tooltip = "Show the latest sweep beside Live average, with the same correction."
        if stripes_removed:
            tooltip = "Select a spectrum view in Stripes to compare with the latest sweep."
        elif not available:
            tooltip = "Start Live average to compare with the latest sweep."
        self.show_live_frame.setEnabled(available)
        self.show_live_frame.setToolTip(tooltip)
        if self._spectrum_window is not None:
            control = self._spectrum_window.show_live_frame
            control.setEnabled(available)
            control.setToolTip(tooltip)
            if control.isChecked() != self.show_live_frame.isChecked():
                with QSignalBlocker(control):
                    control.setChecked(self.show_live_frame.isChecked())

    def _refresh_spectrum_display(self, *_args: object, auto_range: bool = False) -> None:
        if not self._ordinary_preview_active():
            return
        operation = str(self.reference_operation.currentData() or "none")
        effective_operation = operation
        hardware = self._instrument_average_preview
        averaged = self._rolling_average_trace if hardware else self._display_average_trace()
        show_live_average = self._rolling_average_trace is not None
        latest = None if hardware else self._latest_trace
        average_label = "Anritsu average" if hardware else "Live average"
        reference_input = averaged if show_live_average else latest
        stripes_removed = self._stripe_enabled and self.stripe_controls.view.currentData() == "removed"
        can_show_live_frame = (show_live_average and latest is not None and not stripes_removed
                               and not self._execution_controlled and not self._latest_trace_is_execution_preview)
        self._sync_live_frame_controls(can_show_live_frame, stripes_removed=stripes_removed)
        show_live_frame = can_show_live_frame and self.show_live_frame.isChecked()
        if self._stripe_enabled:
            state = self._live_stripe_display(
                reference_input, averaged=show_live_average, reference_operation=operation,
            )
            self._candidate_traces = state.by_key
            self._sync_analysis_source_combo(state, dict.fromkeys(state.by_key, True))
            if (show_live_frame and averaged.configuration_generation == latest.configuration_generation
                    and (averaged.frequencies_hz is latest.frequencies_hz
                         or frequency_grids_match(averaged.frequencies_hz, latest.frequencies_hz))):
                overlay = self._live_stripe_display(
                    latest, averaged=False, reference_operation=operation, report_status=False,
                ).selected
                primary = state.selected
                if (overlay is not None and primary is not None
                        and (overlay.key, overlay.unit) == (primary.key, primary.unit)):
                    label = "Live frame"
                    if overlay.key in {"stripe_corrected", "stripe_reconstructed"}:
                        label += " · Stripes"
                    if "reference" in overlay.provenance:
                        label += " · Reference"
                    state = state.with_overlay(replace(overlay, key="live_frame", label=label))
            self._stripe_input_state = state
            self._update_correction_summary()
            self._render_stripe_display(state, auto_range=auto_range)
            return
        self._stripe_input_state = None
        if operation != "none" and reference_input is not None:
            try:
                self._validate_display_reference(reference_input.frequencies_hz)
                if reference_input is self._reference_trace:
                    raise ValueError("Reference captured: acquire the next spectrum to display the corrected result.")
            except ValueError as exc:
                message = f"Reference processing unavailable: {exc}"
                self.info.setText(message)
                self._set_analysis_status(message)
                self.correction_controls.summary.setText(message)
                effective_operation = "none"

        # Build candidate state containing all available traces regardless of visibility
        all_candidates_state = build_display_state(
            raw=latest,
            averaged=averaged,
            reference=self._reference_trace,
            reference_operation=effective_operation,
            use_average_for_reference=show_live_average,
            live_average_label=average_label,
            visible={"raw": True, "averaged": True, "reference": True, "processed": True},
            frame_id=self._display_revision,
            preferred_key=self._analysis_source_key,
        )
        self._candidate_traces = all_candidates_state.by_key

        visible = {
            "raw": self.show_raw.isChecked(),
            "averaged": self.show_average.isChecked(),
            "reference": self.show_reference.isChecked(),
            "processed": self.show_processed.isChecked(),
        }
        background_enabled = self.cleanup_filters["background"].isChecked()
        processed = all_candidates_state.by_key.get("processed")
        if show_live_average:
            visible = {"raw": False, "averaged": processed is None, "reference": False, "processed": processed is not None}
        if background_enabled:
            visible = {"raw": not show_live_average, "averaged": show_live_average, "reference": False, "processed": False}
        if processed is not None and processed.unit != "dBm" and self.show_processed.isChecked():
            # Do not put incompatible dBm overlays on a relative/linear axis.
            visible.update({"raw": False, "averaged": False, "reference": False})

        self._sync_analysis_source_combo(all_candidates_state, visible)

        has_processed = "processed" in all_candidates_state.by_key
        self.show_processed.setEnabled(has_processed)
        if not has_processed:
            self.show_processed.setToolTip(
                "Processed trace is unavailable. Capture/load a Reference and select a Reference operation (e.g. Signal − reference)."
            )
        else:
            self.show_processed.setToolTip(
                f"Show the reference operation result ({self.reference_operation.currentText()})."
            )

        modes = self._selected_cleanup_modes()
        frame_average = (not (self._live_average_active or hardware)
                         and self._analysis_parameters.temporal_average_frames > 1)
        has_analysis = bool(modes) or frame_average
        self.show_analysis.setEnabled(has_analysis and not background_enabled)
        self.overlay_analysis_source.setEnabled(any(mode != "background" for mode in modes) or frame_average)
        if not has_analysis:
            self.show_analysis.setToolTip(
                "Select one or more filters to show the cleaned trace. With all filters off, the source curve is unchanged."
            )
        elif background_enabled:
            self.show_analysis.setToolTip("The Background result is always displayed while correction is enabled.")
        else:
            self.show_analysis.setToolTip(
                "Show the background signal cleanup/analysis trace derived from the selected source."
            )

        analysis_values: tuple[float, ...] | None = None
        analysis_source_key: str | None = None
        analysis_method: str | None = None
        cleanup = self._cleanup_result
        if cleanup is not None and has_analysis:
            source_key = self._analysis_source_key or all_candidates_state.selected_key
            if source_key in all_candidates_state.by_key:
                source_trace = all_candidates_state.by_key[source_key]
                if len(cleanup.values) == len(source_trace.frequencies_hz):
                    base_is_relative = visible.get("processed", False) and processed is not None and processed.unit != "dBm"
                    analysis_is_relative = cleanup.unit != "dBm"
                    has_base_visible = any(visible.values())
                    if background_enabled or not has_base_visible or (base_is_relative == analysis_is_relative):
                        analysis_values = cleanup.values
                        analysis_source_key = source_key
                        analysis_method = cleanup.method
                        display_analysis = background_enabled or self.show_analysis.isChecked()
                        visible[f"analysis:{analysis_source_key}"] = display_analysis
                        if background_enabled:
                            visible.update({key: False for key in ("raw", "averaged", "reference", "processed")})
                            visible[f"correction:{analysis_source_key}"] = self.overlay_analysis_source.isChecked()
                        if display_analysis and not self.overlay_analysis_source.isChecked():
                            visible[source_key] = False
        processing_pending = (has_analysis and (background_enabled or self.show_analysis.isChecked())
                              and analysis_values is None and self._preview_input_trace is not None)
        if processing_pending:
            # Never substitute an uncorrected trace for a selected processing
            # result. Keep raw available for explicit raw exports and analysis.
            visible = {key: False for key in visible}
        fast_selected = (
            tuple(trace for trace in all_candidates_state.traces if visible.get(trace.key, False))
            if (
                not show_live_average
                and not background_enabled
                and not has_analysis
                and not processing_pending
                and not show_live_frame
                and analysis_values is None
            )
            else None
        )
        if fast_selected is not None and len(fast_selected) <= 1:
            state = display_state(fast_selected, self._display_revision)
        else:
            state = build_display_state(
                raw=(self._analysis_raw_snapshot if not show_live_average and analysis_values is not None
                     and self._analysis_raw_snapshot is not None else latest),
                averaged=averaged,
                reference=self._reference_trace,
                reference_operation=effective_operation,
                use_average_for_reference=show_live_average,
                live_average_label=average_label,
                show_live_frame=show_live_frame and not processing_pending,
                visible=visible,
                frame_id=(self._analysis_source_snapshot.frame_id if not show_live_average and analysis_values is not None
                          and self._analysis_source_snapshot is not None else self._display_revision),
                preferred_key=self._analysis_source_key,
                analysis_values=analysis_values,
                analysis_unit=cleanup.unit if cleanup is not None else "dBm",
                analysis_source_key=analysis_source_key,
                analysis_method=analysis_method,
                analysis_input_values=cleanup.input_values if cleanup is not None else None,
                analysis_source_snapshot=self._analysis_source_snapshot,
                analysis_input_provenance=cleanup.input_provenance if cleanup is not None else (),
                analysis_modes=cleanup.applied_modes if cleanup is not None else (),
            )
        view_notes = []
        if not (self._live_average_active or hardware) and any(checkbox.isChecked() for checkbox in self.quick_curves.values()):
            background_w, reference, background_provenance = None, None, ()
            if self._latest_trace is not None:
                if self.quick_curves["background"].isChecked():
                    try:
                        _, profile = self._background_for_filter(self._latest_trace.frequencies_hz)
                        background_w = profile.mean_w
                        background_provenance = (profile.profile_id, profile.content_hash, profile.context_id)
                    except ValueError as exc:
                        view_notes.append(f"Background unavailable: {exc}")
                if self.quick_curves["reference"].isChecked():
                    try:
                        self._validate_display_reference(self._latest_trace.frequencies_hz)
                        if self._latest_trace is self._reference_trace:
                            raise ValueError("Acquire a new spectrum after capturing the reference.")
                        reference = self._reference_trace
                    except ValueError as exc:
                        view_notes.append(f"Reference unavailable: {exc}")
            state = compare_power(self._latest_trace, frame_id=self._display_revision,
                show_raw=self.quick_curves["raw"].isChecked(), background_w=background_w,
                reference=reference, background_provenance=background_provenance)
        state, unit_note = convert_power_view(state, str(self.quick_power_unit.currentData() or "auto"))
        if unit_note:
            view_notes.append(unit_note)
        self._render_spectrum_state(
            state, auto_range=auto_range, view_notes=tuple(view_notes), processing_pending=processing_pending,
            analysis_source_key=analysis_source_key if analysis_values is not None else None,
        )

    def _render_spectrum_state(
        self, state: SpectrumDisplayState, *, auto_range: bool, view_notes: tuple[str, ...] = (),
        processing_pending: bool = False, analysis_source_key: str | None = None,
    ) -> None:
        absolute_available = any(trace.is_signed_difference for trace in state.traces)
        absolute = absolute_available and self.show_absolute.isChecked()
        self.show_absolute.setEnabled(absolute_available)
        if self._spectrum_window is not None:
            control = self._spectrum_window.show_absolute
            if control.isChecked() != self.show_absolute.isChecked():
                blocked = control.blockSignals(True)
                control.setChecked(self.show_absolute.isChecked())
                control.blockSignals(blocked)
            control.setEnabled(absolute_available)
        if absolute:
            state = state.absolute_differences()
        previous_note = getattr(self, "_comparison_view_note", "")
        self._comparison_view_note = " ".join(view_notes)
        if view_notes or (previous_note and self.info.text() == previous_note):
            self.info.setText(self._comparison_view_note)
        self._display_state = state
        traces = list(state.traces)

        plots = [self.spectrum_plot]
        floating = self._spectrum_window
        if floating is not None and floating.spectrum.frozen:
            floating = None
        if floating is not None:
            plots.append(floating.spectrum)
        names = {
            trace.key: ("Analysis" if trace.key.startswith("analysis:") else
                        "Corrected" if trace.key.startswith("correction:") else
                        "Reconstructed" if trace.key == "stripe_reconstructed" else
                        "Live frame" if trace.key == "live_frame" else trace.key.capitalize())
            for trace in traces
        }
        active_names = set(names.values())
        select_primary = (floating is not None and "live_frame" in names
                          and floating.spectrum.trace_selector.currentText() not in active_names)
        previous_names = self._last_displayed_trace_names
        traces_changed = active_names != previous_names
        self._last_displayed_trace_names = active_names
        primary = state.by_key.get(state.primary_key)
        clear_candidates = previous_names | {"Raw", "Analysis", "Averaged", "Reference", "Processed", "Corrected", "Live frame"}
        with ExitStack() as batch_stack:
            for plot in plots:
                if hasattr(plot, "batch_updates"):
                    batch_stack.enter_context(plot.batch_updates())
            for plot in plots:
                plot.set_estimated_bands(primary.estimated_bands_hz if primary is not None else ())
                if bool(plot.property("absoluteDifference")) != absolute:
                    plot.setProperty("absoluteDifference", absolute)
                    plot.clear_holds()
                    plot.delta_marker.hide()
                existing_traces = getattr(plot, "_traces", None)
                for name in clear_candidates:
                    if name not in active_names and (existing_traces is None or name in existing_traces):
                        plot.clear_trace(name)
            if not traces:
                self.spectrum_host.setCurrentWidget(self.spectrum_empty)
                if processing_pending:
                    problem = self._analysis_error or self._background_config_error
                    title = "Processing unavailable" if problem else "Preparing processed spectrum"
                    detail = problem or self._analysis_wait_reason or "Applying the selected correction and filters to the latest spectrum…"
                else:
                    title = "Ready for a spectrum"
                    detail = "Acquire once or Start Live. Then choose a correction and configure the filters above."
                if self._instrument_live_target is not None and not processing_pending:
                    title = "Waiting for an Anritsu block"
                    detail = self._live_average_status_text_value()
                if view_notes:
                    title, detail = "Comparison unavailable", " ".join(view_notes)
                if self._stripe_enabled and not processing_pending:
                    title, detail = "Stripe correction", self._stripe_status_text_value()
                self.spectrum_empty_heading.setText(title)
                self.spectrum_empty_text.setText(detail)
                for plot in plots:
                    plot.clear_holds()
                    plot.set_title(title)
                if floating is not None:
                    floating.status.setText(detail)
                return
            self.spectrum_host.setCurrentWidget(self.spectrum_plot)
            displayed = 0
            legend_order = []
            tokens = tokens_for("dark" if isDarkTheme() else "light")
            palette = plot_theme(tokens)
            input_color = palette.axes if "live_frame" in names else palette.reference
            colors = {
                "raw": palette.measurement,
                "averaged": palette.measurement if self._rolling_average_trace is not None else tokens.success,
                "reference": palette.reference,
                "processed": palette.measurement if self._rolling_average_trace is not None else tokens.accent,
                "live_frame": palette.reference,
                "background_difference": tokens.success,
                "reference_difference": palette.reference,
            }
            active_unit = traces[-1].unit
            unit_changed = active_unit != self._active_spectrum_unit
            if unit_changed:
                for plot in plots:
                    plot.clear_holds()
                    plot.delta_marker.hide()
                if active_unit in {"W", "dBm"}:
                    for plot in plots:
                        plot.plot.setLogMode(x=False, y=False)
            for trace in traces:
                name = names[trace.key]
                instant = trace.key == "live_frame"
                legend_order.append(name)
                values = trace.values
                color = (palette.measurement if trace.key.startswith("analysis:") else
                         input_color if trace.key.startswith("correction:") or
                         trace.key == analysis_source_key else
                         colors.get(trace.key, palette.measurement))
                for plot in plots:
                    if isinstance(plot, SpectrumWorkbench):
                        plot.set_trace_unit(name, trace.unit)
                    plot.set_trace(
                        name,
                        trace.frequencies_hz,
                        values,
                        color=color,
                        legend_label=f"{trace.label} [{trace.unit}]",
                        primary=trace.key == state.primary_key,
                        opacity=0.55 if instant else None,
                        z_value=-1.0 if instant else None,
                    )
                freq_array = np.asarray(trace.frequencies_hz, dtype=np.float64)
                val_array = np.asarray(values, dtype=np.float64)
                displayed += int(np.count_nonzero(np.isfinite(freq_array) & np.isfinite(val_array)))
            if displayed == 0:
                self.spectrum_empty_heading.setText("No finite spectrum points")
                self.spectrum_empty_text.setText("No finite spectrum points. A non-positive linear power difference is undefined in dBm.")
                self.spectrum_host.setCurrentWidget(self.spectrum_empty)
                self.spectrum_ranges.set_unit(active_unit)
                self._active_spectrum_unit = active_unit
                self.info.setText("No finite spectrum points are available for display.")
                if floating is not None:
                    floating.status.setText("No finite spectrum points are available.")
                return
            title = primary.label if primary is not None else "Current spectrum"
            if view_notes:
                title += " · " + " ".join(view_notes)
            self.spectrum_ranges.set_unit(active_unit)
            if absolute:
                if active_unit == "W" and "raw" in state.by_key:
                    y_label, csv_column = "Power / absolute residual", "power_w"
                elif active_unit == "W":
                    y_label, csv_column = "Absolute residual", "absolute_residual_w"
                else:
                    y_label, csv_column = "Absolute difference", "absolute_difference_db"
            elif active_unit == "W" and (analysis_source_key or state.primary_key) in {
                "stripe_input", "stripe_corrected", "stripe_masked", "stripe_reconstructed",
            }:
                y_label, csv_column = "Power", "power_w"
            elif active_unit == "W":
                y_label = "Power / residual" if "raw" in state.by_key else "Signed residual"
                csv_column = "signed_power_w"
            else:
                y_label = "Relative power" if active_unit in {"dB", "linear ratio", "ratio"} else "Amplitude"
                csv_column = _CSV_UNIT_COLUMNS.get(active_unit, "power_dbm")
            for plot in plots:
                plot.set_legend_order(legend_order)
                plot.set_title(title)
                plot.set_labels(
                    x="Frequency",
                    x_unit="Hz",
                    y=y_label,
                    y_unit=active_unit,
                )
                plot._csv_value_column = csv_column
                if unit_changed or auto_range or traces_changed:
                    plot.auto_range()
            self._active_spectrum_unit = active_unit
        if select_primary and state.primary_key is not None:
            floating.spectrum.trace_selector.setCurrentText(names[state.primary_key])
        if floating is not None:
            if self._stripe_enabled:
                detail = self._stripe_status_text_value()
                if self._live_average_active or self._instrument_average_preview:
                    detail += f" · {self._live_average_status_text_value()}"
            elif self._live_average_active or self._instrument_average_preview:
                detail = self._live_average_status_text_value()
            else:
                detail = f"Mirroring {displayed:,} finite value(s) from the completed trace."
            floating.status.setText(detail)

    def _error(self, operation: str, error: str) -> None:
        if self._ignore_stopped_spectrum_response(operation):
            return
        if operation in {"start_live", "stop_live"} and self._execution_controlled:
            return
        if operation in _SWEEP_TIMING_OPERATIONS:
            if self._sweep_timing_dialog_instance is not None:
                self._sweep_timing_dialog.reset_readback()
                self._sweep_timing_dialog.status.setText(error)
            self._set_page_state(AnritsuPageState.ERROR)
            self.status.emit(f"Anritsu Spectrum timing failed: {error}")
            return
        trace_operation = operation in _TRACE_FETCH_OPERATIONS | _INSTRUMENT_AVERAGE_OPERATIONS
        if trace_operation:
            self._pending_fetch_discard = None
        if operation.startswith("read_background_filter_configuration:"):
            pending = self._background_config_pending
            if pending is not None and operation == pending[0]:
                self._background_config_timer.stop()
                self._background_config_pending = None
                self._background_config_snapshot = None
                self._background_config_error = error
                self._invalidate_analysis_results()
                self._invalidate_spectrogram_filters()
                self._analysis_error = error
                self._set_analysis_status(f"Background unavailable: {error}")
                self._update_correction_summary()
                self._refresh_spectrum_display()
                self._refresh_spectrogram_display()
            return
        if self._correction_workspace is not None and self._correction_workspace.handle_error(operation, error):
            self._set_page_state(AnritsuPageState.ERROR)
            self.banner.show_message(f"Quantitative acquisition failed: {error}", severity="error")
            return
        if (
            operation in {
                "fetch_current_trace",
                "fetch_current_trace_fast",
                "poll_synchronized_live",
                "acquire_fresh_trace",
                "single_sweep",
                "unaveraged_sweep",
            }
            and "-999.0 unmeasured/error sentinel" in error
        ):
            # A Continuous measurement can briefly expose Anritsu's
            # documented "not measured yet" marker after reconfiguration.
            # Retry only the passive TRAC1 read; never repaint the previous
            # frame as though it were newly acquired.
            self._fetch_pending = False
            self._fetch_started_monotonic = None
            self._stale_frame_count += 1
            if self._timer.isActive():
                self.info.setText(
                    "Anritsu has not completed a valid current spectrum yet; "
                    "Live will retry on the next interval."
                )
                self.status.emit("Anritsu Live skipped an unmeasured -999 trace")
                return
            if operation == "fetch_current_trace_fast" and self._averaging_destination == "reference":
                QTimer.singleShot(self.refresh.value(), self._request_next_average_frame)
                return
            if operation in _LIVE_FRAME_OPERATIONS | {"unaveraged_sweep"} and self._transient_recording_active:
                if self._transient_spectrogram_dialog is not None:
                    self._transient_spectrogram_dialog.note_waiting_for_sweep(
                        "waiting for valid trace (-999 sentinel)…"
                    )
                QTimer.singleShot(self.refresh.value(), self._request_next_transient_frame)
                return
            deadline = self._manual_trace_deadline_monotonic
            if deadline is not None and time.monotonic() < deadline:
                self.info.setText(
                    "The new Anritsu spectrum is still being measured; "
                    "waiting for a complete current trace…"
                )
                self.status.emit(
                    "Anritsu current trace is not measured yet; retry queued"
                )
                self._set_page_state(AnritsuPageState.IDLE)
                QTimer.singleShot(
                    self.refresh.value(), self._retry_manual_current_trace
                )
                return
            self._manual_trace_deadline_monotonic = None
        if operation == "configure":
            self._pending_after_spectrum_configuration = None
            self._fetch_pending = False
            self._fetch_started_monotonic = None
        if operation in {"read_advanced_spectrum", "configure_advanced_spectrum"}:
            if operation == "read_advanced_spectrum" and self._save_readback_pending:
                self._save_readback_pending = False
                self._set_page_state(AnritsuPageState.ERROR)
                self.banner.show_message(
                    "Advanced readback was unavailable; the basic Start/Stop, "
                    "reference-level and point-count values can still be saved.",
                    severity="warning",
                )
                self._confirm_settings_readback()
                return
            self._set_page_state(AnritsuPageState.ERROR)
            self.banner.show_message(
                f"Anritsu advanced Spectrum operation failed: {error}",
                severity="error",
                timeout_ms=0,
            )
            self.status.emit(f"Anritsu {operation} failed: {error}")
            return
        if operation in {
            "read_signal_generator",
            "configure_signal_generator",
            "set_signal_generator_output",
        }:
            if operation in {"configure_signal_generator", "set_signal_generator_output"}:
                self._sg_configured = False
            if operation == "set_signal_generator_output":
                self._set_sg_output_state(None)
            self._apply_page_state()
            self.banner.show_message(
                f"Anritsu signal-generator operation {operation!r} failed: {error}",
                severity="error",
                timeout_ms=0,
            )
            self.status.emit(f"Anritsu {operation} failed: {error}")
            return
        if trace_operation or (operation == "start_live" and (self._reference_stream_owned or self._transient_recording_stream_owned)):
            release_live = self._timer.isActive() or self._resume_live_after_averaging or self._transient_recording_stream_owned or self._transient_recording_resume_live
            self._fetch_pending = False
            self._manual_trace_deadline_monotonic = None
            if self._averaging_active:
                self._finish_temporal_averaging(resume_live=False)
                self.info.setText(f"Averaging stopped: {error}")
            if self._transient_recording_active:
                self._stop_transient_recording(
                    completed=False,
                    resume_live=False,
                    release_stream=False,
                    error_text=f"Recording stopped: {error}",
                )
            self._transient_recording_stream_owned = False
            self._transient_recording_resume_live = False
            self._resume_live_after_averaging = False
            if release_live and not self._execution_controlled:
                self._controller.call("stop_live")
        if operation in {"abort", "abort_acquisition", "disconnect", "emergency_off", "stop_live"}:
            self._reference_stream_owned = False
            self._transient_recording_stream_owned = False
            self._transient_recording_resume_live = False
            if self._averaging_active:
                self._finish_temporal_averaging(resume_live=False)
            if self._transient_recording_active:
                self._stop_transient_recording(completed=False, resume_live=False, release_stream=False)
        if trace_operation or operation in {
            "read_configuration", "configure", "start_live", "stop_live", "abort", "abort_acquisition",
            "emergency_off", "disconnect",
        }:
            self._live_transition_pending = False
            self._resume_live_after_averaging = False
            self._timer.stop()
            self.live.setText("Start Live")
            self._set_live_indicator("off")
            self._pending_reference_kind = None
            self._set_page_state(AnritsuPageState.ERROR)
            self.banner.show_message(
                f"Anritsu operation {operation!r} failed: {error}. "
                "The last valid spectrum remains visible; retry when communication is stable.",
                severity="error",
                timeout_ms=0,
            )
            self.status.emit(f"Anritsu {operation} failed: {error}")

    def _close_owned_windows(self) -> None:
        """Close all floating and auxiliary windows opened by this page."""
        if self._background_assistant is not None:
            try:
                self._background_assistant.reject()
            except RuntimeError:
                pass
        windows: list[QWidget | None] = [
            self._spectrum_window,
            self._spectrogram_window,
            self._transient_spectrogram_dialog,
            self._peak_table_dialog,
            self._peak_tracking_window,
            *tuple(self._additional_peak_trackers),
            self._trace_diagnostics_dialog,
            self._readback_dialog,
            self._analysis_settings_dialog,
            self._advanced_dialog_instance,
            self._sweep_timing_dialog_instance,
            self._processing_quality_dialog,
            self._scale_dialog,
            self._reference_dialog_instance,
            self._live_average_dialog_instance,
            self._stripe_dialog_instance,
            self._recording_dialog_instance,
        ]
        for window in windows:
            if window is None:
                continue
            try:
                window.close()
            except RuntimeError:
                pass

    def shutdown_analysis(self) -> bool:
        """Keep ownership until all analysis and logging threads have actually stopped."""
        self._timer.stop()
        self._averaging_deadline_timer.stop()
        self._background_config_timer.stop()
        if self._transient_recording_active:
            self._stop_transient_recording(
                completed=False,
                resume_live=False,
                release_stream=False,
            )
        quicksave_drained = (
            QThreadPool.globalInstance().waitForDone(4000)
            if self._active_quicksave_tasks
            else True
        )
        stopped = (
            quicksave_drained,
            self._analysis_controller.close(),
            self._spectrogram_analysis_controller.close(),
            self._continuous_log_controller.shutdown(),
            self._transient_spectrogram_dialog.shutdown() if self._transient_spectrogram_dialog is not None else True,
        )
        all_stopped = all(stopped)
        if all_stopped:
            self._close_owned_windows()
        return all_stopped

    def closeEvent(self, event: QCloseEvent) -> None:
        """Two-phase teardown: verify all workers & I/O are idle before closing UI."""
        if self._reference_io_busy:
            self.status.emit("Waiting for reference HDF5 I/O to finish. Retry close when saving ends.")
            event.ignore()
            return
        if self._quicksave_busy:
            self.status.emit("Waiting for QuickSave I/O to finish. Retry close when saving ends.")
            event.ignore()
            return
        if not self.prepare_manual_archive_shutdown():
            self.status.emit("Waiting for manual spectrum archive I/O to finish. Retry close when saving ends.")
            event.ignore()
            return
        if self._correction_workspace is not None and not self._correction_workspace.shutdown():
            self.status.emit("Waiting for spectrum archives and analysis workers to finish. Retry close when processing ends.")
            event.ignore()
            return
        if not self.shutdown_analysis():
            self.status.emit("Spectrum analysis is still stopping. Retry close when processing ends.")
            event.ignore()
            return
        self._background_config_timer.stop()
        self._background_config_pending = None
        self._timer.stop()
        self._averaging_deadline_timer.stop()
        self._close_owned_windows()
        super().closeEvent(event)


_SWEEPABLE_PARAMETERS = SWEEPABLE_PARAMETERS
_sweep_default = sweep_default
