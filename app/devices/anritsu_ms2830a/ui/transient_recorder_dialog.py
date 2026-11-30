"""Fluent multi-variant transient spectrogram recorder and analyzer for Anritsu MS2830A."""

from __future__ import annotations

import math
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import (
    QEvent,
    QObject,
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
from PySide6.QtGui import QCloseEvent, QShowEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QSizePolicy,
    QSplitter,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    CardWidget,
    CheckBox,
    ComboBox,
    DoubleSpinBox,
    FlowLayout,
    FluentIcon,
    LineEdit,
    PrimaryPushButton,
    ProgressBar,
    PushButton,
    ScrollArea,
    SpinBox,
    StrongBodyLabel,
    TableWidget,
    TransparentToggleToolButton,
    isDarkTheme,
)

from app.devices.anritsu_ms2830a.adapter import SpectrumTrace
from app.domain.manual_metadata import StationParameterSnapshot
from app.domain.quantities import DIMENSION_FREQUENCY, format_quantity_auto, parse_quantity
from app.spectrum.transient_analysis import (
    SpectrogramCapture,
    TransientAnalysisConfig,
    TransientAnalysisReport,
    TransientReferenceSpectrum,
    analyze_transient_spectrogram,
)
from app.spectrum.transient_export import (
    TransientExportBundle,
    export_transient_bundle,
    load_reference_spectrum_file,
    load_spectrogram_txt,
)
from app.ui.design_system import plot_theme, tokens_for
from app.ui.dialogs import StationDialog, StationFileDialog
from app.ui.widgets import FluentTabView, NotificationBanner, SpectrumPlotWidget
from app.ui.widgets.plot_ownership import create_plot_widget, own_plot_item_menus

_VARIANT_PALETTE: tuple[str, ...] = (
    "#0072B2",
    "#D55E00",
    "#009E73",
    "#CC79A7",
    "#E69F00",
    "#56B4E9",
    "#8C564B",
    "#332288",
)

_MAX_CAPTURE_BYTES = 512 * 1024 * 1024  # 512 MiB explicit RAM ceiling


def _is_native_windows_qpa() -> bool:
    if sys.platform != "win32":
        return False
    app = QApplication.instance()
    return app is None or app.platformName().lower() == "windows"


def _ensure_win32_taskbar_window(window: StationDialog) -> None:
    if not _is_native_windows_qpa():
        return
    try:
        import win32con
        import win32gui

        hwnd = int(window.winId())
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
    enable_controls = getattr(window, "_enable_platform_window_controls", None)
    if callable(enable_controls):
        enable_controls()


def _apply_win32_topmost(window: QWidget, *, topmost: bool) -> None:
    """Bring a top-level window cleanly to the front of its Windows Z-order band."""
    if not _is_native_windows_qpa():
        return
    try:
        import win32con
        import win32gui

        hwnd = int(window.winId())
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


def _configure_floating_window(
    window: StationDialog,
    owner: QWidget | None,
    *,
    stay_on_top: bool = False,
) -> None:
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


def _fmt_freq(value_hz: float | None) -> str:
    return "—" if value_hz is None or not math.isfinite(value_hz) else format_quantity_auto(value_hz, DIMENSION_FREQUENCY)


def _fmt_value(value: float | None, unit: str) -> str:
    if value is None or not math.isfinite(value):
        return "—"
    if unit == "W":
        return f"{value:.3e} W"
    if unit == "dB":
        return f"{value:+.2f} dB"
    return f"{value:.2f} {unit}"


def _safe_levels(
    matrix: np.ndarray,
    *,
    low_pct: float = 2.0,
    high_pct: float = 98.0,
    symmetric: bool = False,
    unit: str = "dBm",
) -> tuple[float, float]:
    flat = matrix.reshape(-1)
    sample = flat[:: max(1, flat.size // 30_000)]
    finite = sample[np.isfinite(sample)]
    if finite.size == 0:
        finite = flat[np.isfinite(flat)]
    if finite.size == 0:
        return (0.0, 1.0)
    low, high = (float(v) for v in np.percentile(finite, (low_pct, high_pct)))
    if not (low < high):
        low = float(np.min(finite))
        high = float(np.max(finite))
    if not (low < high):
        pad = max(abs(low) * 0.05, 1e-15 if unit == "W" else 1.0)
        low, high = low - pad, high + pad
    if symmetric:
        bound = max(abs(low), abs(high), 1e-15 if unit == "W" else 1.0)
        return (-bound, bound)
    return (low, high)


def _axis_label_for_unit(unit: str) -> str:
    if unit == "W":
        return "Signed residual"
    if unit == "dB":
        return "Signal − reference"
    return "Power"


class _HeatmapPanel(QWidget):
    """Reusable theme-aware 2D heatmap with ColorBarItem and on-demand axis swap."""

    def __init__(
        self,
        *,
        x_label: str,
        x_unit: str,
        y_label: str,
        y_unit: str,
        z_label: str,
        z_unit: str,
        colormap: str = "viridis",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._base_x_label = x_label
        self._base_x_unit = x_unit
        self._base_y_label = y_label
        self._base_y_unit = y_unit
        self._z_label = z_label
        self._z_unit = z_unit
        self._colormap_name = colormap
        self._swap_axes = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        self.plot = create_plot_widget(self)
        self.plot.setMenuEnabled(True)
        self.plot.setMouseEnabled(x=True, y=True)
        self.plot.setLabel("bottom", x_label, units=x_unit)
        self.plot.setLabel("left", y_label, units=y_unit)
        self.image = pg.ImageItem(axisOrder="row-major")
        self.plot.addItem(self.image)
        self.colormap = pg.colormap.get(colormap)
        self.color_bar = pg.ColorBarItem(
            interactive=False,
            values=(0.0, 1.0),
            colorMap=self.colormap,
            label=None,
        )
        self.color_bar.setImageItem(self.image, insert_in=self.plot.getPlotItem())
        self.color_bar.axis.setLabel(z_label, units=z_unit)
        own_plot_item_menus(self.color_bar, self.plot)
        self.plot.viewport().installEventFilter(self)
        layout.addWidget(self.plot, 1)
        self._apply_theme()

    @property
    def swap_axes(self) -> bool:
        return self._swap_axes

    def set_matrix(
        self,
        matrix: np.ndarray,
        *,
        x_min: float,
        x_max: float,
        y_min: float,
        y_max: float,
        levels: tuple[float, float] | None = None,
        x_label: str | None = None,
        x_unit: str | None = None,
        y_label: str | None = None,
        y_unit: str | None = None,
        z_label: str | None = None,
        z_unit: str | None = None,
        colormap: str | None = None,
        swap_axes: bool | None = None,
    ) -> None:
        if matrix.size == 0:
            self.clear()
            return
        if x_label is not None:
            self._base_x_label = x_label
        if x_unit is not None:
            self._base_x_unit = x_unit
        if y_label is not None:
            self._base_y_label = y_label
        if y_unit is not None:
            self._base_y_unit = y_unit
        if z_label is not None:
            self._z_label = z_label
        if z_unit is not None:
            self._z_unit = z_unit
        swapped_changed = False
        if swap_axes is not None:
            target_swap = bool(swap_axes)
            swapped_changed = target_swap != self._swap_axes
            self._swap_axes = target_swap
        if colormap is not None and colormap != self._colormap_name:
            self._colormap_name = colormap
            self.colormap = pg.colormap.get(colormap)
            self.color_bar.setColorMap(self.colormap)

        low, high = levels if levels is not None else _safe_levels(matrix, unit=self._z_unit)
        x_width = max(abs(x_max - x_min), 1e-15 if self._base_x_unit == "W" else 1.0)
        y_height = max(abs(y_max - y_min), 1e-15 if self._base_y_unit == "W" else 1e-6)

        if self._swap_axes:
            self.plot.setLabel("bottom", self._base_y_label, units=self._base_y_unit)
            self.plot.setLabel("left", self._base_x_label, units=self._base_x_unit)
            self.image.setImage(matrix.T, autoLevels=False, levels=(low, high))
            self.image.setRect(QRectF(min(y_min, y_max), min(x_min, x_max), y_height, x_width))
        else:
            self.plot.setLabel("bottom", self._base_x_label, units=self._base_x_unit)
            self.plot.setLabel("left", self._base_y_label, units=self._base_y_unit)
            self.image.setImage(matrix, autoLevels=False, levels=(low, high))
            self.image.setRect(QRectF(min(x_min, x_max), min(y_min, y_max), x_width, y_height))

        self.color_bar.setLevels((low, high))
        self.color_bar.axis.setLabel(self._z_label, units=self._z_unit)
        if swapped_changed:
            self.auto_range()

    def clear(self) -> None:
        self.image.clear()

    def auto_range(self) -> None:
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

    def _apply_theme(self) -> None:
        palette = plot_theme(tokens_for("dark" if isDarkTheme() else "light"))
        self.plot.setBackground(palette.background)
        for name in ("left", "bottom"):
            axis = self.plot.getAxis(name)
            axis.setPen(pg.mkPen(palette.axes))
            axis.setTextPen(pg.mkPen(palette.axes))
        self.color_bar.axis.setPen(pg.mkPen(palette.axes))
        self.color_bar.axis.setTextPen(pg.mkPen(palette.axes))


class _TransientAnalysisWorker(QObject):
    completed = Signal(int, object)
    failed = Signal(int, str)

    @Slot(int, object, object, object)
    def run(self, generation: int, capture: object, config: object, reference: object) -> None:
        try:
            if QThread.currentThread().isInterruptionRequested():
                return
            if not isinstance(capture, SpectrogramCapture) or not isinstance(config, TransientAnalysisConfig):
                raise TypeError("Invalid transient spectrogram analysis request.")
            if reference is not None and not isinstance(reference, TransientReferenceSpectrum):
                raise TypeError("Invalid reference spectrum in transient analysis request.")
            report = analyze_transient_spectrogram(capture, config, reference=reference)
            if QThread.currentThread().isInterruptionRequested():
                return
            self.completed.emit(generation, report)
        except Exception as exc:  # noqa: BLE001 - propagate cleanly to Qt UI
            self.failed.emit(generation, str(exc))


class _TransientAnalysisController(QObject):
    """Coalescing background worker thread for multi-variant transient analysis."""

    _request = Signal(int, object, object, object)
    completed = Signal(int, object)
    failed = Signal(int, str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._thread = QThread(self)
        self._thread.setObjectName("anritsu-transient-analysis")
        self._worker = _TransientAnalysisWorker()
        self._worker.moveToThread(self._thread)
        self._thread.finished.connect(self._worker.deleteLater)
        self._request.connect(self._worker.run, Qt.ConnectionType.QueuedConnection)
        self._worker.completed.connect(self._on_completed)
        self._worker.failed.connect(self._on_failed)
        self._busy = False
        self._closed = False
        self._pending: tuple[int, SpectrogramCapture, TransientAnalysisConfig, TransientReferenceSpectrum | None] | None = None
        self._thread.start()

    def submit(
        self,
        generation: int,
        capture: SpectrogramCapture,
        config: TransientAnalysisConfig,
        reference: TransientReferenceSpectrum | None = None,
    ) -> None:
        if self._closed:
            return
        if self._busy:
            self._pending = (generation, capture, config, reference)
            return
        self._busy = True
        self._request.emit(generation, capture, config, reference)

    @Slot(int, object)
    def _on_completed(self, generation: int, report: object) -> None:
        self._busy = False
        if self._closed:
            return
        self.completed.emit(generation, report)
        self._dispatch_pending()

    @Slot(int, str)
    def _on_failed(self, generation: int, message: str) -> None:
        self._busy = False
        if self._closed:
            return
        self.failed.emit(generation, message)
        self._dispatch_pending()

    def _dispatch_pending(self) -> None:
        if self._pending is None or self._closed:
            return
        generation, capture, config, reference = self._pending
        self._pending = None
        self.submit(generation, capture, config, reference)

    def shutdown(self, *, timeout_ms: int = 1500) -> bool:
        self._closed = True
        self._pending = None
        if not self._thread.isRunning():
            return True
        self._thread.requestInterruption()
        self._thread.quit()
        return self._thread.wait(timeout_ms)


def _setup_table(headers: tuple[str, ...], parent: QWidget) -> TableWidget:
    table = TableWidget(parent)
    table.setColumnCount(len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSortingEnabled(False)
    table.verticalHeader().hide()
    header = table.horizontalHeader()
    header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    header.setStretchLastSection(True)
    table.setMinimumHeight(110)
    return table


class _DialogQuickSaveSignals(QObject):
    finished = Signal(object, object, object)


class _DialogQuickSaveTask(QRunnable):
    """Run standalone QuickSave off the GUI thread when dialog is not page-hosted."""

    def __init__(self, request: object) -> None:
        super().__init__()
        self.signals = _DialogQuickSaveSignals()
        self._request = request

    def run(self) -> None:
        try:
            from app.storage.spectrogram_session_store import save_spectrogram_quicksave

            result = save_spectrogram_quicksave(self._request)
        except Exception as exc:  # noqa: BLE001 - worker boundary reports all I/O failures
            try:
                self.signals.finished.emit(self, None, str(exc))
            except RuntimeError:
                pass
        else:
            try:
                self.signals.finished.emit(self, result, None)
            except RuntimeError:
                pass


class TransientSpectrogramDialog(StationDialog):
    """Record N frames continuously, subtract white-noise reference, analyze variants, export TXT + PNG."""

    recording_start_requested = Signal(int, str, bool)
    recording_stop_requested = Signal()
    import_live_buffer_requested = Signal()
    use_anritsu_reference_requested = Signal()
    quicksave_requested = Signal()
    closed = Signal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        default_directory: Path | None = None,
        stay_on_top: bool = False,
    ) -> None:
        super().__init__(None, resizable=True)
        _configure_floating_window(self, parent, stay_on_top=stay_on_top)
        self.setWindowTitle("Anritsu MS2830A — Continuous Spectrogram & Transient Analysis")
        self.setObjectName("anritsuTransientSpectrogramDialog")
        self.resize(1280, 840)
        self.setMinimumSize(880, 620)
        self._user_pinned_topmost = False

        self._default_directory = default_directory or Path("./measurements")
        self._hardware_available = False
        self._single_sweep_available = False
        self._has_live_buffer = False
        self._anritsu_reference_available = False
        self._anritsu_reference_hint = ""
        self._reference: TransientReferenceSpectrum | None = None
        self._recording_active = False
        self._recording_target = 0
        self._recording_started_monotonic = 0.0
        self._skipped_duplicates = 0
        self._pending_auto_save = False
        self._quicksave_managed = False
        self._quicksave_busy = False
        self._last_quicksave_path: Path | None = None
        self._active_continuous_log_path: Path | None = None
        self._standalone_quicksave_tasks: set[_DialogQuickSaveTask] = set()
        self._recorded_frequencies: np.ndarray | None = None
        self._recorded_timestamps: list[float] = []
        self._recorded_utc: list[datetime] = []
        self._recorded_rows: list[np.ndarray] = []
        self._recorded_source_label = "TRAC1"
        self._recorded_metadata: dict[str, str] = {}
        self._last_live_preview_monotonic = 0.0

        self._capture: SpectrogramCapture | None = None
        self._report: TransientAnalysisReport | None = None
        self._analysis_generation = 0
        self._analysis = _TransientAnalysisController(self)
        self._analysis.completed.connect(self._analysis_completed)
        self._analysis.failed.connect(self._analysis_failed)
        self._recompute_timer = QTimer(self)
        self._recompute_timer.setSingleShot(True)
        self._recompute_timer.setInterval(200)
        self._recompute_timer.timeout.connect(self._submit_analysis)

        surface = self.use_modal_shell_content().surface
        root = self.modal_content_layout(spacing=8)

        self.banner = NotificationBanner(surface)
        root.addWidget(self.banner)

        # Top capture & export control card
        top_card = CardWidget(surface)
        top_card.setObjectName("transientRecorderTopCard")
        top_layout = QVBoxLayout(top_card)
        top_layout.setContentsMargins(12, 10, 12, 10)
        top_layout.setSpacing(6)

        row_controls = QWidget(top_card)
        controls_flow = FlowLayout(row_controls, needAni=False, isTight=True)
        controls_flow.setContentsMargins(0, 0, 0, 0)
        controls_flow.setHorizontalSpacing(6)
        controls_flow.setVerticalSpacing(6)

        self.target_frames = SpinBox(row_controls)
        self.target_frames.setRange(10, 10_000)
        self.target_frames.setSingleStep(100)
        self.target_frames.setValue(1000)
        self.target_frames.setSuffix(" frames")
        self.target_frames.setMinimumWidth(135)
        self.target_frames.setAccessibleName("Target frame count for spectrogram recording")

        self.acquisition_mode = ComboBox(row_controls)
        self.acquisition_mode.addItem("Fast continuous (Live TRAC1)", userData="continuous")
        self.acquisition_mode.addItem("Verified single sweep", userData="single_sweep")
        self.acquisition_mode.setMinimumWidth(195)

        self.skip_duplicates = CheckBox("Skip unchanged", row_controls)
        self.skip_duplicates.setChecked(True)
        self.skip_duplicates.setToolTip(
            "In fast continuous mode, ignore consecutive polls that return the identical analyzer buffer."
        )

        self.swap_axes = CheckBox("Swap X ↔ Y", row_controls)
        self.swap_axes.setChecked(False)
        self.swap_axes.setToolTip(
            "Swap horizontal and vertical axes on 2D spectrogram, persistence, and phase maps (also applied to PNG export)."
        )

        self.start_button = PrimaryPushButton("Record spectrogram", row_controls)
        self.stop_button = PushButton("Stop", row_controls)
        self.stop_button.setEnabled(False)
        self.import_buffer_button = PushButton("Use Live buffer", row_controls)
        self.load_txt_button = PushButton("Load TXT…", row_controls)
        self.quicksave_button = PushButton(FluentIcon.SAVE, "QuickSave", row_controls)
        self.quicksave_button.setToolTip(
            "One-click non-blocking QuickSave of the full spectrogram signal, traces, PNG preview, "
            "and all connected station device parameters into the active sample folder."
        )
        self.save_bundle_button = PushButton("Save TXT + PNG…", row_controls)
        self.save_bundle_button.setEnabled(False)

        for widget in (
            self.target_frames,
            self.acquisition_mode,
            self.skip_duplicates,
            self.swap_axes,
            self.start_button,
            self.stop_button,
            self.import_buffer_button,
            self.load_txt_button,
            self.quicksave_button,
            self.save_bundle_button,
        ):
            controls_flow.addWidget(widget)
        top_layout.addWidget(row_controls)

        save_row = QHBoxLayout()
        save_row.setSpacing(8)
        self.auto_save = CheckBox("Auto-save TXT + PNG on finish", top_card)
        self.destination_edit = LineEdit(top_card)
        self.destination_edit.setPlaceholderText("Base file path, e.g. measurements/ac_run_1000")
        self.destination_edit.setClearButtonEnabled(True)
        self.browse_button = PushButton("Browse…", top_card)
        save_row.addWidget(self.auto_save)
        save_row.addWidget(self.destination_edit, 1)
        save_row.addWidget(self.browse_button)
        top_layout.addLayout(save_row)

        continuous_row = QHBoxLayout()
        continuous_row.setSpacing(10)
        self.continuous_station_log = CheckBox(
            "Continuous station log (all devices + spectrogram)", top_card
        )
        self.continuous_station_log.setChecked(False)
        self.continuous_station_log.setToolTip(
            "Durably stream every recorded spectrogram frame together with synchronized parameters "
            "and readbacks of all station devices (Keithley, MOKEbox, Rigol, LakeShore, Anritsu) "
            "into the active sample folder so early stop or interruption preserves all committed data."
        )
        self.continuous_log_status = CaptionLabel("", top_card)
        self.continuous_log_status.setObjectName("muted")
        self.continuous_log_status.setWordWrap(True)
        self.continuous_log_status.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        continuous_row.addWidget(self.continuous_station_log)
        continuous_row.addWidget(self.continuous_log_status, 1)
        top_layout.addLayout(continuous_row)

        progress_row = QHBoxLayout()
        progress_row.setSpacing(10)
        self.progress = ProgressBar(top_card)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setFixedHeight(6)
        self.status_label = CaptionLabel(
            "Record N frames from Anritsu, import the Live buffer, or load a saved *_spectrogram.txt file.",
            top_card,
        )
        self.status_label.setObjectName("muted")
        self.status_label.setWordWrap(True)
        self.status_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        progress_row.addWidget(self.progress, 1)
        progress_row.addWidget(self.status_label, 2)
        top_layout.addLayout(progress_row)
        root.addWidget(top_card)

        # Main horizontal splitter: reference & parameters on left, 7 variant tabs on right
        self.main_splitter = QSplitter(Qt.Orientation.Horizontal, surface)
        self.main_splitter.setChildrenCollapsible(False)
        root.addWidget(self.main_splitter, 1)

        left_scroll = ScrollArea(self.main_splitter)
        left_scroll.setWidgetResizable(True)
        left_scroll.setFrameShape(QFrame.Shape.NoFrame)
        left_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        left_scroll.setMinimumWidth(315)
        left_scroll.setMaximumWidth(385)
        left_host = QWidget(left_scroll)
        left_layout = QVBoxLayout(left_host)
        left_layout.setContentsMargins(0, 0, 8, 0)
        left_layout.setSpacing(8)

        # Reference / white-noise subtraction card
        ref_card = CardWidget(left_host)
        ref_layout = QVBoxLayout(ref_card)
        ref_layout.setContentsMargins(12, 10, 12, 10)
        ref_layout.setSpacing(6)
        ref_layout.addWidget(StrongBodyLabel("White-noise / reference subtraction", ref_card))

        self.reference_mode = ComboBox(ref_card)
        self.reference_mode.addItem("Off (raw power [dBm])", userData="none")
        self.reference_mode.addItem("Subtract reference [dB]", userData="difference_db")
        self.reference_mode.addItem("Subtract white-noise power [W]", userData="subtract_power_signed")
        self.reference_mode.setToolTip(
            "Subtract a white-noise / baseline spectrum in dB (P_sig − P_ref) or linear power (W)."
        )
        ref_layout.addWidget(self.reference_mode)

        ref_grid = QGridLayout()
        ref_grid.setSpacing(6)
        self.use_anritsu_reference_button = PushButton("Use Anritsu ref", ref_card)
        self.use_anritsu_reference_button.setToolTip(
            "Use the active Reference spectrum captured or loaded on the main Anritsu page."
        )
        self.use_capture_as_reference_button = PushButton("Capture → ref", ref_card)
        self.use_capture_as_reference_button.setToolTip(
            "Average the current spectrogram capture in linear power and set it as the white-noise reference."
        )
        self.load_reference_button = PushButton("Load ref…", ref_card)
        self.load_reference_button.setToolTip(
            "Load a white-noise reference from HDF5 (.h5), spectrogram TXT, variants TXT, or CSV."
        )
        self.clear_reference_button = PushButton("Clear ref", ref_card)
        ref_grid.addWidget(self.use_anritsu_reference_button, 0, 0)
        ref_grid.addWidget(self.use_capture_as_reference_button, 0, 1)
        ref_grid.addWidget(self.load_reference_button, 1, 0)
        ref_grid.addWidget(self.clear_reference_button, 1, 1)
        ref_layout.addLayout(ref_grid)

        self.reference_status_label = CaptionLabel("No white-noise reference loaded.", ref_card)
        self.reference_status_label.setObjectName("muted")
        self.reference_status_label.setWordWrap(True)
        ref_layout.addWidget(self.reference_status_label)
        left_layout.addWidget(ref_card)

        # Algorithm parameters card
        params_card = CardWidget(left_host)
        params_layout = QVBoxLayout(params_card)
        params_layout.setContentsMargins(12, 10, 12, 10)
        params_layout.setSpacing(8)
        params_layout.addWidget(StrongBodyLabel("Algorithm parameters", params_card))

        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        form.setVerticalSpacing(6)
        form.setHorizontalSpacing(8)

        self.threshold_sigma = DoubleSpinBox(params_card)
        self.threshold_sigma.setRange(1.0, 15.0)
        self.threshold_sigma.setSingleStep(0.5)
        self.threshold_sigma.setDecimals(1)
        self.threshold_sigma.setValue(3.5)
        self.threshold_sigma.setSuffix(" σ")
        form.addRow(BodyLabel("Detection threshold", params_card), self.threshold_sigma)

        self.min_prominence_db = DoubleSpinBox(params_card)
        self.min_prominence_db.setRange(0.0, 30.0)
        self.min_prominence_db.setSingleStep(0.5)
        self.min_prominence_db.setDecimals(1)
        self.min_prominence_db.setValue(2.0)
        self.min_prominence_db.setSuffix(" dB")
        form.addRow(BodyLabel("Min peak excess", params_card), self.min_prominence_db)

        self.cluster_count = SpinBox(params_card)
        self.cluster_count.setRange(2, 12)
        self.cluster_count.setValue(4)
        form.addRow(BodyLabel("Max state clusters K", params_card), self.cluster_count)

        self.similarity_threshold = DoubleSpinBox(params_card)
        self.similarity_threshold.setRange(0.10, 0.99)
        self.similarity_threshold.setSingleStep(0.05)
        self.similarity_threshold.setDecimals(2)
        self.similarity_threshold.setValue(0.55)
        form.addRow(BodyLabel("Template similarity", params_card), self.similarity_threshold)

        self.peak_tolerance = LineEdit(params_card)
        self.peak_tolerance.setPlaceholderText("Auto (e.g. 500 kHz)")
        self.peak_tolerance.setClearButtonEnabled(True)
        form.addRow(BodyLabel("Peak group ±tol", params_card), self.peak_tolerance)

        self.anchor_frame_mode = CheckBox("Match specific frame #", params_card)
        self.anchor_frame = SpinBox(params_card)
        self.anchor_frame.setRange(0, 9999)
        self.anchor_frame.setEnabled(False)
        form.addRow(self.anchor_frame_mode, self.anchor_frame)

        self.manual_period_enabled = CheckBox("Manual period X", params_card)
        self.manual_period = SpinBox(params_card)
        self.manual_period.setRange(2, 200)
        self.manual_period.setValue(6)
        self.manual_period.setSuffix(" fr")
        self.manual_period.setEnabled(False)
        form.addRow(self.manual_period_enabled, self.manual_period)

        params_layout.addLayout(form)
        self.recompute_button = PrimaryPushButton("Recompute variants", params_card)
        self.recompute_button.setEnabled(False)
        params_layout.addWidget(self.recompute_button)
        left_layout.addWidget(params_card)

        summary_card = CardWidget(left_host)
        summary_layout = QVBoxLayout(summary_card)
        summary_layout.setContentsMargins(12, 10, 12, 10)
        summary_layout.setSpacing(6)
        summary_layout.addWidget(StrongBodyLabel("Detected excitation summary", summary_card))
        self.summary_label = BodyLabel("No capture analyzed yet.", summary_card)
        self.summary_label.setWordWrap(True)
        self.summary_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        summary_layout.addWidget(self.summary_label)
        left_layout.addWidget(summary_card)
        left_layout.addStretch(1)

        left_scroll.setWidget(left_host)
        left_scroll.enableTransparentBackground()
        self.main_splitter.addWidget(left_scroll)

        # Right pane: 7 analysis views in FluentTabView
        self.variant_tabs = FluentTabView(self.main_splitter)
        self.variant_tabs.setObjectName("transientVariantTabs")
        self.main_splitter.addWidget(self.variant_tabs)
        self.main_splitter.setStretchFactor(0, 0)
        self.main_splitter.setStretchFactor(1, 1)
        self.main_splitter.setSizes([335, 920])

        self._tab_export_keys: list[str] = []
        self._build_variant_tabs()

        footer = QHBoxLayout()
        footer.setSpacing(8)
        self.pin_on_top = TransparentToggleToolButton(FluentIcon.PIN, surface)
        self.pin_on_top.setFixedSize(30, 30)
        self.pin_on_top.setChecked(bool(self.windowFlags() & Qt.WindowType.WindowStaysOnTopHint))
        self.pin_on_top.setAccessibleName("Keep transient recorder window always on top")
        self._sync_pin_button_tooltip()
        self.pin_on_top.toggled.connect(
            lambda checked: self.set_stay_on_top(checked, user_initiated=True)
        )
        footer.addWidget(self.pin_on_top)
        footer.addStretch(1)
        self.close_button = PushButton("Close", surface)
        self.close_button.clicked.connect(self.close)
        footer.addWidget(self.close_button)
        root.addLayout(footer)

        # Connections
        self.start_button.clicked.connect(self._on_start_clicked)
        self.stop_button.clicked.connect(self.recording_stop_requested.emit)
        self.import_buffer_button.clicked.connect(self.import_live_buffer_requested.emit)
        self.load_txt_button.clicked.connect(self._browse_load_txt)
        self.quicksave_button.clicked.connect(self._on_quicksave_clicked)
        self.save_bundle_button.clicked.connect(self._browse_save_bundle)
        self.browse_button.clicked.connect(self._browse_destination)
        self.continuous_station_log.toggled.connect(self._on_continuous_log_toggled)
        self.recompute_button.clicked.connect(self._submit_analysis)
        self.swap_axes.toggled.connect(self._on_swap_axes_toggled)
        self.reference_mode.currentIndexChanged.connect(self._on_reference_mode_changed)
        self.use_anritsu_reference_button.clicked.connect(self.use_anritsu_reference_requested.emit)
        self.use_capture_as_reference_button.clicked.connect(self._use_current_capture_as_reference)
        self.load_reference_button.clicked.connect(self._browse_load_reference)
        self.clear_reference_button.clicked.connect(self._clear_reference)
        self.anchor_frame_mode.toggled.connect(self._on_parameter_changed)
        self.manual_period_enabled.toggled.connect(self._on_parameter_changed)
        for spin in (
            self.threshold_sigma,
            self.min_prominence_db,
            self.cluster_count,
            self.similarity_threshold,
            self.anchor_frame,
            self.manual_period,
        ):
            spin.valueChanged.connect(self._on_parameter_changed)
        self.peak_tolerance.editingFinished.connect(self._on_parameter_changed)
        self.envelopes_mode.currentIndexChanged.connect(self._refresh_envelopes_plot)
        self.clusters_show_baseline.toggled.connect(self._refresh_clusters_plot)
        self._sync_controls()
        self._apply_theme()

    def _build_variant_tabs(self) -> None:
        # 1. Spectrogram + Frame activity timeline
        tab_spec = QWidget(self.variant_tabs)
        spec_layout = QVBoxLayout(tab_spec)
        spec_layout.setContentsMargins(4, 4, 4, 4)
        spec_splitter = QSplitter(Qt.Orientation.Vertical, tab_spec)
        self.spectrogram_heatmap = _HeatmapPanel(
            x_label="Frequency",
            x_unit="Hz",
            y_label="Elapsed time",
            y_unit="s",
            z_label="Power",
            z_unit="dBm",
            colormap="viridis",
            parent=spec_splitter,
        )
        self.activity_plot = create_plot_widget(spec_splitter)
        self.activity_plot.setMinimumHeight(110)
        self.activity_plot.setLabel("bottom", "Frame index")
        self.activity_plot.setLabel("left", "Max excess", units="σ")
        self.activity_plot.showGrid(x=True, y=True, alpha=0.2)
        self.activity_curve = self.activity_plot.plot(pen=pg.mkPen("#0072B2", width=1.6))
        self.activity_threshold_line = pg.InfiniteLine(
            pos=3.5, angle=0, movable=False, pen=pg.mkPen("#D55E00", width=1.2, style=Qt.PenStyle.DashLine)
        )
        self.activity_plot.addItem(self.activity_threshold_line, ignoreBounds=True)
        spec_splitter.addWidget(self.spectrogram_heatmap)
        spec_splitter.addWidget(self.activity_plot)
        spec_splitter.setStretchFactor(0, 3)
        spec_splitter.setStretchFactor(1, 1)
        spec_layout.addWidget(spec_splitter, 1)
        self.variant_tabs.addTab(tab_spec, "Spectrogram")
        self.variant_tabs.setTabToolTip(0, "Full N-frame time × frequency spectrogram and frame activity timeline")
        self._tab_export_keys.append("clusters")

        # 2. Similar-Frame Clusters
        tab_clusters = QWidget(self.variant_tabs)
        cl_layout = QVBoxLayout(tab_clusters)
        cl_layout.setContentsMargins(4, 4, 4, 4)
        cl_bar = QHBoxLayout()
        self.clusters_show_baseline = CheckBox("Overlay naive linear mean && quiet baseline", tab_clusters)
        self.clusters_show_baseline.setChecked(True)
        cl_bar.addWidget(self.clusters_show_baseline)
        cl_bar.addStretch(1)
        cl_layout.addLayout(cl_bar)
        cl_splitter = QSplitter(Qt.Orientation.Vertical, tab_clusters)
        self.clusters_plot = SpectrumPlotWidget(cl_splitter, compact_toolbar=True)
        self.clusters_plot.set_labels(x="Frequency", x_unit="Hz", y="Power", y_unit="dBm")
        self.clusters_plot.set_title("Similar-frame clusters (linear-power averaged)")
        self.clusters_table = _setup_table(
            ("State", "Frames", "Occupancy", "Peak freq", "Peak value", "Peak excess"),
            cl_splitter,
        )
        cl_splitter.addWidget(self.clusters_plot)
        cl_splitter.addWidget(self.clusters_table)
        cl_splitter.setStretchFactor(0, 3)
        cl_splitter.setStretchFactor(1, 1)
        cl_layout.addWidget(cl_splitter, 1)
        self.variant_tabs.addTab(tab_clusters, "Clusters")
        self.variant_tabs.setTabToolTip(1, "K-means similar-frame state clusters averaged in linear power")
        self._tab_export_keys.append("clusters")

        # 3. Template Matching
        tab_templates = QWidget(self.variant_tabs)
        tm_layout = QVBoxLayout(tab_templates)
        tm_layout.setContentsMargins(4, 4, 4, 4)
        tm_splitter = QSplitter(Qt.Orientation.Vertical, tab_templates)
        self.templates_plot = SpectrumPlotWidget(tm_splitter, compact_toolbar=True)
        self.templates_plot.set_labels(x="Frequency", x_unit="Hz", y="Power", y_unit="dBm")
        self.templates_plot.set_title("Template-matched frame summing (cosine similarity)")
        self.templates_table = _setup_table(
            ("Group", "Anchor #", "Frames", "Occupancy", "Mean sim", "Peak freq", "Peak excess"),
            tm_splitter,
        )
        tm_splitter.addWidget(self.templates_plot)
        tm_splitter.addWidget(self.templates_table)
        tm_splitter.setStretchFactor(0, 3)
        tm_splitter.setStretchFactor(1, 1)
        tm_layout.addWidget(tm_splitter, 1)
        self.variant_tabs.addTab(tab_templates, "Templates")
        self.variant_tabs.setTabToolTip(2, "Cosine-similarity template matching and coherent linear-power summing")
        self._tab_export_keys.append("templates")

        # 4. Peak-Frequency Grouped Summing
        tab_peaks = QWidget(self.variant_tabs)
        pk_layout = QVBoxLayout(tab_peaks)
        pk_layout.setContentsMargins(4, 4, 4, 4)
        pk_splitter = QSplitter(Qt.Orientation.Vertical, tab_peaks)
        self.peak_groups_plot = SpectrumPlotWidget(pk_splitter, compact_toolbar=True)
        self.peak_groups_plot.set_labels(x="Frequency", x_unit="Hz", y="Power", y_unit="dBm")
        self.peak_groups_plot.set_title("Frames grouped by dominant peak frequency")
        self.peak_groups_table = _setup_table(
            ("Group", "Center freq", "Tolerance ±", "Frames", "Occupancy", "Peak value", "Peak excess"),
            pk_splitter,
        )
        pk_splitter.addWidget(self.peak_groups_plot)
        pk_splitter.addWidget(self.peak_groups_table)
        pk_splitter.setStretchFactor(0, 3)
        pk_splitter.setStretchFactor(1, 1)
        pk_layout.addWidget(pk_splitter, 1)
        self.variant_tabs.addTab(tab_peaks, "Peak groups")
        self.variant_tabs.setTabToolTip(3, "Frames grouped by dominant peak frequency and averaged in linear power")
        self._tab_export_keys.append("peak_groups")

        # 5. Periodic Folding (Every X Frames)
        tab_period = QWidget(self.variant_tabs)
        per_layout = QVBoxLayout(tab_period)
        per_layout.setContentsMargins(4, 4, 4, 4)
        self.period_info = CaptionLabel("Autocorrelation lag detection: waiting for capture.", tab_period)
        self.period_info.setObjectName("muted")
        per_layout.addWidget(self.period_info)
        per_vsplit = QSplitter(Qt.Orientation.Vertical, tab_period)
        self.acorr_plot = create_plot_widget(per_vsplit)
        self.acorr_plot.setMinimumHeight(110)
        self.acorr_plot.setLabel("bottom", "Lag Δ", units="frames")
        self.acorr_plot.setLabel("left", "Spectral autocorr")
        self.acorr_plot.showGrid(x=True, y=True, alpha=0.2)
        self.acorr_curve = self.acorr_plot.plot(pen=pg.mkPen("#0072B2", width=1.8))
        self.acorr_period_line = pg.InfiniteLine(
            pos=2, angle=90, movable=False, pen=pg.mkPen("#D55E00", width=1.6, style=Qt.PenStyle.DashLine)
        )
        self.acorr_plot.addItem(self.acorr_period_line, ignoreBounds=True)
        self.acorr_period_line.hide()

        per_bottom = QSplitter(Qt.Orientation.Horizontal, per_vsplit)
        self.phase_heatmap = _HeatmapPanel(
            x_label="Frequency",
            x_unit="Hz",
            y_label="Phase bin (mod X)",
            y_unit="",
            z_label="Phase mean",
            z_unit="dBm",
            colormap="viridis",
            parent=per_bottom,
        )
        self.phase_heatmap.setMinimumWidth(280)
        self.phase_compare_plot = SpectrumPlotWidget(per_bottom, compact_toolbar=True)
        self.phase_compare_plot.setMinimumWidth(280)
        self.phase_compare_plot.set_labels(x="Frequency", x_unit="Hz", y="Power", y_unit="dBm")
        self.phase_compare_plot.set_title("Best phase vs quietest phase vs naive mean")
        per_bottom.addWidget(self.phase_heatmap)
        per_bottom.addWidget(self.phase_compare_plot)
        per_bottom.setStretchFactor(0, 1)
        per_bottom.setStretchFactor(1, 1)
        per_bottom.setSizes([430, 450])

        per_vsplit.addWidget(self.acorr_plot)
        per_vsplit.addWidget(per_bottom)
        per_vsplit.setStretchFactor(0, 1)
        per_vsplit.setStretchFactor(1, 3)
        per_layout.addWidget(per_vsplit, 1)
        self.variant_tabs.addTab(tab_period, "Periodic (X)")
        self.variant_tabs.setTabToolTip(4, "Autocorrelation recurrence detection every X frames and phase-folded linear summing")
        self._tab_export_keys.append("periodic_folding")

        # 6. Persistence (DPX 2D density map)
        tab_pers = QWidget(self.variant_tabs)
        pers_layout = QVBoxLayout(tab_pers)
        pers_layout.setContentsMargins(4, 4, 4, 4)
        self.persistence_heatmap = _HeatmapPanel(
            x_label="Frequency",
            x_unit="Hz",
            y_label="Power",
            y_unit="dBm",
            z_label="Hit density",
            z_unit="%",
            colormap="inferno",
            parent=tab_pers,
        )
        pers_layout.addWidget(self.persistence_heatmap, 1)
        self.variant_tabs.addTab(tab_pers, "Persistence")
        self.variant_tabs.setTabToolTip(5, "2D frequency × power hit-density persistence map (DPX style)")
        self._tab_export_keys.append("persistence")

        # 7. Peak Hits & Robust Envelopes
        tab_stats = QWidget(self.variant_tabs)
        st_layout = QVBoxLayout(tab_stats)
        st_layout.setContentsMargins(4, 4, 4, 4)
        st_bar = QHBoxLayout()
        st_bar.addWidget(BodyLabel("Lower plot view:", tab_stats))
        self.envelopes_mode = ComboBox(tab_stats)
        self.envelopes_mode.addItem("Envelopes (Max / P99 / P95 / Mean / Median)", userData="envelopes")
        self.envelopes_mode.addItem("High-quantile excess (P95 − Median, P99 − Median)", userData="quantile_excess")
        self.envelopes_mode.addItem("Temporal standard deviation across frames", userData="std")
        self.envelopes_mode.addItem("Temporal excess kurtosis (intermittency)", userData="kurtosis")
        st_bar.addWidget(self.envelopes_mode, 1)
        st_layout.addLayout(st_bar)
        st_splitter = QSplitter(Qt.Orientation.Vertical, tab_stats)
        self.peak_hits_plot = SpectrumPlotWidget(st_splitter, compact_toolbar=True)
        self.peak_hits_plot.set_labels(x="Frequency", x_unit="Hz", y="Frame hit rate", y_unit="%")
        self.peak_hits_plot.set_title("Threshold exceedance & local peak-hit rate")
        self.envelopes_plot = SpectrumPlotWidget(st_splitter, compact_toolbar=True)
        self.envelopes_plot.set_labels(x="Frequency", x_unit="Hz", y="Power", y_unit="dBm")
        self.envelopes_plot.set_title("Robust envelopes vs naive linear mean")
        st_splitter.addWidget(self.peak_hits_plot)
        st_splitter.addWidget(self.envelopes_plot)
        st_splitter.setStretchFactor(0, 1)
        st_splitter.setStretchFactor(1, 1)
        st_layout.addWidget(st_splitter, 1)
        self.variant_tabs.addTab(tab_stats, "Hits && stats")
        self.variant_tabs.setTabToolTip(6, "Threshold exceedance %, local peak-hit rate, high quantiles, std & kurtosis")
        self._tab_export_keys.append("peak_hits")

    @property
    def current_report(self) -> TransientAnalysisReport | None:
        return self._report

    @property
    def current_capture(self) -> SpectrogramCapture | None:
        return self._capture

    @property
    def current_reference(self) -> TransientReferenceSpectrum | None:
        return self._reference

    @property
    def last_recorded_elapsed_s(self) -> float:
        return float(self._recorded_timestamps[-1]) if self._recorded_timestamps else 0.0

    @property
    def active_continuous_log_path(self) -> Path | None:
        return self._active_continuous_log_path

    @property
    def last_quicksave_path(self) -> Path | None:
        return self._last_quicksave_path

    @property
    def skipped_duplicate_count(self) -> int:
        return self._skipped_duplicates

    @property
    def recording_active(self) -> bool:
        return self._recording_active

    def _sync_pin_button_tooltip(self) -> None:
        pinned = self.pin_on_top.isChecked()
        self.pin_on_top.setToolTip(
            "Pinned on top of other windows — click to unpin."
            if pinned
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

    def note_skipped_duplicate(self, skipped_duplicates: int) -> None:
        """Update live progress caption when duplicate analyzer polls are skipped."""
        if not self._recording_active:
            return
        self._skipped_duplicates = int(skipped_duplicates)
        collected = len(self._recorded_rows)
        now_m = time.monotonic()
        if (
            self._skipped_duplicates == 1
            or now_m - self._last_live_preview_monotonic >= 0.25
        ):
            self._last_live_preview_monotonic = now_m
            elapsed = max(1e-3, now_m - self._recording_started_monotonic)
            fps = collected / elapsed
            self.status_label.setText(
                f"Recording {collected} / {self._recording_target} frames · {fps:.1f} FPS · "
                f"{elapsed:.1f} s · skipped {self._skipped_duplicates} dup"
            )

    def note_waiting_for_sweep(self, detail: str) -> None:
        """Show non-blocking waiting feedback during Trigger/Gate or unmeasured polls."""
        if not self._recording_active:
            return
        collected = len(self._recorded_rows)
        elapsed = max(0.0, time.monotonic() - self._recording_started_monotonic)
        self.status_label.setText(
            f"Recording {collected} / {self._recording_target} frames · {elapsed:.1f} s · {detail}"
        )

    @staticmethod
    def _compact_folder_display(directory: Path) -> str:
        full = str(directory)
        if len(full) <= 64:
            return full
        parts = directory.parts
        if len(parts) >= 3:
            return f"…/{parts[-3]}/{parts[-2]}/{parts[-1]}"
        return f"…/{directory.name}"

    def set_default_directory(self, directory: Path | None) -> None:
        if directory is not None:
            self._default_directory = directory
            if self.continuous_station_log.isChecked() and not self._recording_active and self._active_continuous_log_path is None:
                self.continuous_log_status.setText(
                    f"Target folder: {self._compact_folder_display(self._default_directory)}"
                )
                self.continuous_log_status.setToolTip(str(self._default_directory))

    def set_quicksave_managed(self, managed: bool) -> None:
        self._quicksave_managed = bool(managed)

    def set_quicksave_busy(self, busy: bool, *, status_text: str = "") -> None:
        self._quicksave_busy = bool(busy)
        self.quicksave_button.setText("QuickSaving…" if self._quicksave_busy else "QuickSave")
        if status_text:
            self.status_label.setText(status_text)
        self._sync_controls()

    def set_quicksave_feedback(
        self,
        message: str,
        *,
        severity: str = "success",
        saved_path: Path | None = None,
    ) -> None:
        if saved_path is not None:
            self._last_quicksave_path = saved_path
        self.status_label.setText(message)
        self.status_label.setToolTip(str(saved_path) if saved_path is not None else message)
        self.banner.show_message(message, severity=severity)

    def set_continuous_log_status(
        self,
        message: str,
        *,
        path: Path | None = None,
        severity: str | None = None,
    ) -> None:
        if path is not None:
            self._active_continuous_log_path = path
        self.continuous_log_status.setText(message)
        self.continuous_log_status.setToolTip(str(path) if path is not None else message)
        if severity:
            self.banner.show_message(message, severity=severity)

    def _on_continuous_log_toggled(self, checked: bool) -> None:
        if self._recording_active:
            return
        if checked:
            self.continuous_log_status.setText(
                f"Target folder: {self._compact_folder_display(self._default_directory)}"
            )
            self.continuous_log_status.setToolTip(str(self._default_directory))
        elif self._active_continuous_log_path is None:
            self.continuous_log_status.setText("")
            self.continuous_log_status.setToolTip("")

    def _on_quicksave_clicked(self) -> None:
        if self._quicksave_busy or self._recording_active:
            return
        if self._quicksave_managed:
            self.quicksave_requested.emit()
            return
        self._run_standalone_quicksave()

    def _run_standalone_quicksave(self) -> None:
        if self._capture is None:
            self.set_quicksave_feedback(
                "No spectrogram capture is available to QuickSave yet.",
                severity="warning",
            )
            return
        from app.storage.spectrogram_session_store import QuickSaveRequest

        station = StationParameterSnapshot(
            captured_at_utc=datetime.now(UTC),
            simulation=False,
        )
        request = QuickSaveRequest(
            capture=self._capture,
            station=station,
            directory=self._default_directory,
            source_window="transient_dialog",
            reference=self._reference,
            reference_mode=str(self.reference_mode.currentData() or "none"),
            swap_axes=self.swap_axes.isChecked(),
            write_png=True,
        )
        self.set_quicksave_busy(True, status_text="QuickSaving spectrogram snapshot…")
        task = _DialogQuickSaveTask(request)
        self._standalone_quicksave_tasks.add(task)
        task.signals.finished.connect(self._on_standalone_quicksave_finished)
        QThreadPool.globalInstance().start(task)

    @Slot(object, object, object)
    def _on_standalone_quicksave_finished(self, task: object, result: object, error: object) -> None:
        if isinstance(task, _DialogQuickSaveTask):
            self._standalone_quicksave_tasks.discard(task)
        self.set_quicksave_busy(False)
        if error:
            self.set_quicksave_feedback(f"QuickSave failed: {error}", severity="error")
            return
        hdf5_path = getattr(result, "hdf5_path", None)
        frame_count = getattr(result, "frame_count", self._capture.frame_count if self._capture is not None else 0)
        name = hdf5_path.name if isinstance(hdf5_path, Path) else str(hdf5_path or "quicksave.h5")
        self.set_quicksave_feedback(
            f"QuickSaved {name} ({frame_count} frames)",
            severity="success",
            saved_path=hdf5_path if isinstance(hdf5_path, Path) else None,
        )

    def set_anritsu_reference_available(self, available: bool, *, label: str = "") -> None:
        self._anritsu_reference_available = bool(available)
        self._anritsu_reference_hint = label
        self.use_anritsu_reference_button.setToolTip(
            f"Use active Anritsu reference: {label}"
            if available and label
            else (
                "Use the active Reference spectrum captured or loaded on the main Anritsu page."
                if available
                else "Capture or load a Reference on the main Anritsu page first."
            )
        )
        self._sync_controls()

    def set_reference_spectrum(
        self,
        reference: TransientReferenceSpectrum | None,
        *,
        auto_enable_mode: bool = True,
    ) -> None:
        self._reference = reference
        if reference is None:
            self.reference_status_label.setText("No white-noise reference loaded.")
            if self.reference_mode.currentData() != "none":
                self.reference_mode.blockSignals(True)
                self.reference_mode.setCurrentIndex(self.reference_mode.findData("none"))
                self.reference_mode.blockSignals(False)
        else:
            f0 = _fmt_freq(float(reference.frequencies_hz[0]))
            f1 = _fmt_freq(float(reference.frequencies_hz[-1]))
            self.reference_status_label.setText(
                f"Active ref: {reference.label} · {reference.frequencies_hz.size} pts ({f0} – {f1})"
            )
            if auto_enable_mode and self.reference_mode.currentData() == "none":
                self.reference_mode.blockSignals(True)
                self.reference_mode.setCurrentIndex(self.reference_mode.findData("difference_db"))
                self.reference_mode.blockSignals(False)
        self._sync_controls()
        if self._capture is not None and not self._recording_active:
            self._submit_analysis()

    def set_hardware_available(
        self,
        available: bool,
        *,
        single_sweep_available: bool,
        has_live_buffer: bool,
    ) -> None:
        self._hardware_available = available
        self._single_sweep_available = single_sweep_available
        self._has_live_buffer = has_live_buffer
        single_idx = self.acquisition_mode.findData("single_sweep")
        if single_idx >= 0:
            self.acquisition_mode.setItemEnabled(single_idx, single_sweep_available)
            if not single_sweep_available and self.acquisition_mode.currentData() == "single_sweep":
                self.acquisition_mode.setCurrentIndex(0)
        self._sync_controls()

    def _sync_controls(self) -> None:
        recording = self._recording_active
        self.start_button.setEnabled(self._hardware_available and not recording)
        self.stop_button.setEnabled(recording)
        self.target_frames.setEnabled(not recording)
        self.acquisition_mode.setEnabled(not recording)
        self.skip_duplicates.setEnabled(not recording)
        self.continuous_station_log.setEnabled(not recording)
        self.import_buffer_button.setEnabled(self._has_live_buffer and not recording)
        self.load_txt_button.setEnabled(not recording)
        self.quicksave_button.setEnabled(not recording and not self._quicksave_busy)
        self.save_bundle_button.setEnabled(self._report is not None and not recording)
        self.recompute_button.setEnabled(self._capture is not None and not recording)
        self.use_anritsu_reference_button.setEnabled(self._anritsu_reference_available and not recording)
        self.use_capture_as_reference_button.setEnabled(self._capture is not None and not recording)
        self.load_reference_button.setEnabled(not recording)
        self.clear_reference_button.setEnabled(self._reference is not None and not recording)
        self.reference_mode.setEnabled(not recording)
        self.anchor_frame.setEnabled(self.anchor_frame_mode.isChecked())
        self.manual_period.setEnabled(self.manual_period_enabled.isChecked())

    def _use_current_capture_as_reference(self) -> None:
        if self._capture is None:
            return
        ref = self._capture.to_reference()
        self.banner.show_message(
            f"White-noise reference created from linear-power mean of {self._capture.frame_count} frames.",
            severity="success",
        )
        self.set_reference_spectrum(ref, auto_enable_mode=True)

    def _clear_reference(self) -> None:
        self.banner.clear_message()
        self.set_reference_spectrum(None, auto_enable_mode=False)

    def _browse_load_reference(self) -> None:
        path, _ = StationFileDialog.getOpenFileName(
            self,
            "Load white-noise / reference spectrum",
            str(self._default_directory),
            "Spectrum / reference (*.h5 *.hdf5 *.txt *.csv);;All files (*.*)",
        )
        if not path:
            return
        try:
            ref = load_reference_spectrum_file(path)
        except (OSError, ValueError, RuntimeError) as exc:
            self.banner.show_message(f"Could not load reference spectrum: {exc}", severity="error")
            return
        self.banner.clear_message()
        self.set_reference_spectrum(ref, auto_enable_mode=True)

    def _on_reference_mode_changed(self, *_args: object) -> None:
        mode = str(self.reference_mode.currentData() or "none")
        if mode != "none" and self._reference is None:
            self.banner.show_message(
                "Load a white-noise reference (Use Anritsu ref, Capture → ref, or Load ref…) to enable subtraction.",
                severity="warning",
            )
            return
        self.banner.clear_message()
        if self._capture is not None and not self._recording_active:
            self._submit_analysis()

    def _on_swap_axes_toggled(self, *_args: object) -> None:
        if self._report is not None:
            self._render_heatmaps_for_report(self._report)

    def _on_start_clicked(self) -> None:
        self.banner.clear_message()
        if self.auto_save.isChecked() and not self.destination_edit.text().strip():
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            default_base = self._default_directory / f"anritsu_spectrogram_{self.target_frames.value()}fr_{stamp}"
            self.destination_edit.setText(str(default_base))
        mode = str(self.acquisition_mode.currentData() or "continuous")
        self.recording_start_requested.emit(
            int(self.target_frames.value()),
            mode,
            self.skip_duplicates.isChecked(),
        )

    def set_recording_active(
        self,
        active: bool,
        *,
        target_frames: int = 0,
        source_label: str = "TRAC1",
        metadata: dict[str, str] | None = None,
    ) -> None:
        self._recording_active = active
        if active:
            self._recording_target = max(1, int(target_frames))
            self._recording_started_monotonic = time.monotonic()
            self._skipped_duplicates = 0
            self._recorded_frequencies = None
            self._recorded_timestamps.clear()
            self._recorded_utc.clear()
            self._recorded_rows.clear()
            self._recorded_source_label = source_label
            self._recorded_metadata = dict(metadata or {})
            self._last_live_preview_monotonic = 0.0
            self._pending_auto_save = self.auto_save.isChecked()
            self.progress.setRange(0, self._recording_target)
            self.progress.setValue(0)
            self.status_label.setText(f"Recording 0 / {self._recording_target} frames…")
        self._sync_controls()

    def append_recorded_frame(
        self,
        trace: SpectrumTrace,
        *,
        skipped_duplicates: int = 0,
        now: float | None = None,
    ) -> bool:
        """Append one captured trace. Returns True when target_frames is reached."""
        if not self._recording_active:
            return False
        self._skipped_duplicates = int(skipped_duplicates)
        freqs = np.asarray(trace.frequencies_hz, dtype=np.float64)
        powers = np.asarray(trace.powers_dbm, dtype=np.float64)
        if freqs.ndim != 1 or powers.ndim != 1 or freqs.size != powers.size or freqs.size < 2:
            raise ValueError("Invalid spectrum frame dimensions during recording.")
        if self._recorded_frequencies is None:
            estimated_bytes = self._recording_target * freqs.size * 8
            if estimated_bytes > _MAX_CAPTURE_BYTES:
                raise ValueError(
                    f"Requested capture ({self._recording_target} × {freqs.size} points) exceeds the "
                    f"{_MAX_CAPTURE_BYTES // (1024 * 1024)} MiB memory limit. Choose fewer frames or points."
                )
            self._recorded_frequencies = freqs.copy()
        elif self._recorded_frequencies.shape != freqs.shape or not np.allclose(
            self._recorded_frequencies, freqs, rtol=1e-12, atol=1e-6
        ):
            raise ValueError("Analyzer frequency grid changed during spectrogram recording.")

        ts = (time.monotonic() if now is None else float(now)) - self._recording_started_monotonic
        if self._recorded_timestamps and ts < self._recorded_timestamps[-1]:
            ts = self._recorded_timestamps[-1]
        self._recorded_timestamps.append(max(0.0, ts))
        self._recorded_utc.append(trace.acquired_at_utc)
        self._recorded_rows.append(powers.copy())

        collected = len(self._recorded_rows)
        self.progress.setValue(min(collected, self._recording_target))
        elapsed = max(1e-3, time.monotonic() - self._recording_started_monotonic)
        fps = collected / elapsed
        dup_txt = f" · skipped {self._skipped_duplicates} dup" if self._skipped_duplicates else ""
        self.status_label.setText(
            f"Recording {collected} / {self._recording_target} frames · {fps:.1f} FPS · {elapsed:.1f} s{dup_txt}"
        )

        now_m = time.monotonic()
        if collected >= 2 and (now_m - self._last_live_preview_monotonic >= 0.25 or collected == self._recording_target):
            self._last_live_preview_monotonic = now_m
            matrix = np.vstack(self._recorded_rows)
            y_max = max(self._recorded_timestamps[-1], 1e-3)
            self.spectrogram_heatmap.set_matrix(
                matrix,
                x_min=float(self._recorded_frequencies[0]),
                x_max=float(self._recorded_frequencies[-1]),
                y_min=0.0,
                y_max=y_max,
                z_label="Power",
                z_unit="dBm",
                colormap="viridis",
                swap_axes=self.swap_axes.isChecked(),
            )

        return collected >= self._recording_target

    def finish_recording(self, *, completed: bool, status_text: str = "") -> None:
        self._recording_active = False
        collected = len(self._recorded_rows)
        if collected >= 2 and self._recorded_frequencies is not None:
            capture = SpectrogramCapture(
                frequencies_hz=self._recorded_frequencies,
                timestamps_s=np.asarray(self._recorded_timestamps, dtype=np.float64),
                powers_dbm=np.vstack(self._recorded_rows),
                acquired_at_utc=tuple(self._recorded_utc),
                source_label=self._recorded_source_label,
                metadata=self._recorded_metadata,
            )
            prefix = "Completed" if completed else "Stopped early (partial)"
            msg = status_text or f"{prefix}: {collected} frames captured. Analyzing variants…"
            self._capture = capture
            self._report = None
            self.anchor_frame.setRange(0, max(0, collected - 1))
            self.status_label.setText(msg)
            self._submit_analysis()
        else:
            self._pending_auto_save = False
            self.status_label.setText(
                status_text or f"Recording stopped with {collected} frame(s); at least 2 frames are needed."
            )
        self._sync_controls()

    def load_capture(self, capture: SpectrogramCapture, *, status_text: str = "") -> None:
        self._capture = capture
        self._report = None
        self._pending_auto_save = False
        self.anchor_frame.setRange(0, max(0, capture.frame_count - 1))
        self.progress.setRange(0, capture.frame_count)
        self.progress.setValue(capture.frame_count)
        self.status_label.setText(
            status_text or f"Loaded {capture.frame_count} frames ({capture.point_count} pts). Analyzing…"
        )
        self._sync_controls()
        self._submit_analysis()

    def load_txt_file(self, path: str | Path) -> None:
        try:
            capture = load_spectrogram_txt(path)
        except (OSError, ValueError) as exc:
            self.banner.show_message(f"Could not load spectrogram file: {exc}", severity="error")
            return
        self.banner.clear_message()
        self.load_capture(capture, status_text=f"Loaded {Path(path).name} ({capture.frame_count} frames). Analyzing…")

    def _build_config(self) -> TransientAnalysisConfig:
        tol_text = self.peak_tolerance.text().strip()
        if tol_text:
            tol_hz = parse_quantity(tol_text, DIMENSION_FREQUENCY).si_value
            if tol_hz < 0.0:
                raise ValueError("Peak tolerance must be non-negative.")
        else:
            tol_hz = 0.0
        ref_mode = str(self.reference_mode.currentData() or "none")
        if ref_mode != "none" and self._reference is None:
            ref_mode = "none"
        return TransientAnalysisConfig(
            threshold_sigma=float(self.threshold_sigma.value()),
            min_peak_prominence_db=float(self.min_prominence_db.value()),
            cluster_count=int(self.cluster_count.value()),
            similarity_threshold=float(self.similarity_threshold.value()),
            anchor_frame_index=int(self.anchor_frame.value()) if self.anchor_frame_mode.isChecked() else None,
            peak_tolerance_hz=tol_hz,
            manual_period_frames=int(self.manual_period.value()) if self.manual_period_enabled.isChecked() else None,
            reference_mode=ref_mode,
        )

    def _on_parameter_changed(self, *_args: object) -> None:
        self.anchor_frame.setEnabled(self.anchor_frame_mode.isChecked())
        self.manual_period.setEnabled(self.manual_period_enabled.isChecked())
        if self._capture is not None and not self._recording_active:
            self._recompute_timer.start()

    def _submit_analysis(self) -> None:
        if self._capture is None:
            return
        try:
            config = self._build_config()
        except ValueError as exc:
            self.banner.show_message(f"Invalid analysis parameter: {exc}", severity="warning")
            return
        self.banner.clear_message()
        self._analysis_generation += 1
        self.status_label.setText(
            f"Analyzing {self._capture.frame_count} frames across all transient variants…"
        )
        ref = self._reference if config.reference_mode != "none" else None
        self._analysis.submit(self._analysis_generation, self._capture, config, ref)

    @Slot(int, object)
    def _analysis_completed(self, generation: int, report: object) -> None:
        if generation != self._analysis_generation or not isinstance(report, TransientAnalysisReport):
            return
        self._report = report
        self._render_report(report)
        self._sync_controls()

        if self._pending_auto_save:
            self._pending_auto_save = False
            dest_text = self.destination_edit.text().strip()
            if dest_text:
                try:
                    bundle = self.export_bundle_to(dest_text)
                except (OSError, RuntimeError, ValueError) as exc:
                    self.banner.show_message(f"Auto-save failed: {exc}", severity="error")
                else:
                    self.banner.show_message(
                        f"Saved TXT + PNG bundle to {bundle.spectrogram_txt.parent}",
                        severity="success",
                    )

    @Slot(int, str)
    def _analysis_failed(self, generation: int, message: str) -> None:
        if generation != self._analysis_generation:
            return
        self._pending_auto_save = False
        self.banner.show_message(f"Transient analysis failed: {message}", severity="error")
        self.status_label.setText(f"Analysis failed: {message}")
        self._sync_controls()

    def _render_heatmaps_for_report(self, report: TransientAnalysisReport) -> None:
        capture = report.capture
        freqs = capture.frequencies_hz
        fold = report.periodic_folding
        unit = report.value_unit
        z_label = _axis_label_for_unit(unit)
        is_watts = unit == "W"
        cmap = "CET-D1" if is_watts else "viridis"
        swapped = self.swap_axes.isChecked()

        # 1. Spectrogram heatmap
        use_frames = capture.duration_s <= 0.0
        y_max = float(capture.frame_count - 1) if use_frames else float(capture.duration_s)
        matrix = report.display_matrix if report.display_matrix.size else capture.powers_dbm
        self.spectrogram_heatmap.set_matrix(
            matrix,
            x_min=float(freqs[0]),
            x_max=float(freqs[-1]),
            y_min=0.0,
            y_max=max(y_max, 1e-3),
            levels=_safe_levels(matrix, symmetric=is_watts, unit=unit),
            x_label="Frequency",
            x_unit="Hz",
            y_label="Frame index" if use_frames else "Elapsed time",
            y_unit="" if use_frames else "s",
            z_label=z_label,
            z_unit=unit,
            colormap=cmap,
            swap_axes=swapped,
        )
        self.spectrogram_heatmap.auto_range()

        # 5. Phase-folded heatmap
        self.phase_heatmap.set_matrix(
            fold.phase_spectra_display,
            x_min=float(freqs[0]),
            x_max=float(freqs[-1]),
            y_min=-0.5,
            y_max=float(fold.used_period_frames) - 0.5,
            levels=_safe_levels(fold.phase_spectra_display, symmetric=is_watts, unit=unit),
            x_label="Frequency",
            x_unit="Hz",
            y_label="Phase bin (mod X)",
            y_unit="",
            z_label=f"Phase mean ({z_label})",
            z_unit=unit,
            colormap=cmap,
            swap_axes=swapped,
        )
        self.phase_heatmap.auto_range()

        # 6. Persistence DPX heatmap
        pers = report.persistence
        self.persistence_heatmap.set_matrix(
            pers.density_percent,
            x_min=float(pers.frequency_edges_hz[0]),
            x_max=float(pers.frequency_edges_hz[-1]),
            y_min=float(pers.power_edges_dbm[0]),
            y_max=float(pers.power_edges_dbm[-1]),
            levels=_safe_levels(pers.density_percent, low_pct=0.0, high_pct=99.5, unit="%"),
            x_label="Frequency",
            x_unit="Hz",
            y_label=z_label,
            y_unit=unit,
            z_label="Hit density",
            z_unit="%",
            colormap="inferno",
            swap_axes=swapped,
        )
        self.persistence_heatmap.auto_range()

    def _render_report(self, report: TransientAnalysisReport) -> None:
        capture = report.capture
        freqs = capture.frequencies_hz
        fold = report.periodic_folding
        unit = report.value_unit
        y_label = _axis_label_for_unit(unit)

        self._render_heatmaps_for_report(report)

        self.activity_curve.setData(
            np.arange(capture.frame_count, dtype=np.float64),
            report.peak_hits.frame_activity_sigma,
        )
        self.activity_threshold_line.setPos(report.config.threshold_sigma)
        self.activity_plot.autoRange()

        # 2. Clusters
        self._refresh_clusters_plot()
        self.clusters_table.setRowCount(len(report.clusters))
        for row, cl in enumerate(report.clusters):
            vals = (
                cl.label,
                str(cl.frame_count),
                f"{cl.occupancy_fraction * 100.0:.1f}%",
                _fmt_freq(cl.peak_frequency_hz),
                _fmt_value(cl.peak_display_value, unit),
                f"{cl.peak_excess_db:+.2f} dB",
            )
            for col, txt in enumerate(vals):
                self.clusters_table.setItem(row, col, QTableWidgetItem(txt))

        # 3. Template matching
        self.templates_plot.clear()
        self.templates_plot.set_labels(x="Frequency", x_unit="Hz", y=y_label, y_unit=unit)
        with self.templates_plot.batch_updates():
            self.templates_plot.set_trace(
                "Naive linear mean", freqs, report.envelopes.linear_mean_display, color="#777777"
            )
            for idx, grp in enumerate(report.template_groups):
                self.templates_plot.set_trace(
                    f"{grp.label} ({grp.frame_count} fr)",
                    freqs,
                    grp.mean_display,
                    color=_VARIANT_PALETTE[idx % len(_VARIANT_PALETTE)],
                    primary=(idx == 0),
                )
            if report.anchored_match is not None:
                am = report.anchored_match
                self.templates_plot.set_trace(
                    f"{am.label} ({am.frame_count} fr)",
                    freqs,
                    am.mean_display,
                    color="#CC79A7",
                    primary=(len(report.template_groups) == 0),
                )
        self.templates_plot.auto_range()
        template_rows = list(report.template_groups)
        if report.anchored_match is not None:
            template_rows.append(report.anchored_match)
        self.templates_table.setRowCount(len(template_rows))
        for row, grp in enumerate(template_rows):
            vals = (
                grp.label,
                str(grp.anchor_frame_index),
                str(grp.frame_count),
                f"{grp.occupancy_fraction * 100.0:.1f}%",
                f"{grp.mean_similarity:.3f}",
                _fmt_freq(grp.peak_frequency_hz),
                f"{grp.peak_excess_db:+.2f} dB",
            )
            for col, txt in enumerate(vals):
                self.templates_table.setItem(row, col, QTableWidgetItem(txt))

        # 4. Peak-frequency groups
        self.peak_groups_plot.clear()
        self.peak_groups_plot.set_labels(x="Frequency", x_unit="Hz", y=y_label, y_unit=unit)
        with self.peak_groups_plot.batch_updates():
            self.peak_groups_plot.set_trace(
                "Naive linear mean", freqs, report.envelopes.linear_mean_display, color="#777777"
            )
            for idx, grp in enumerate(report.peak_groups):
                self.peak_groups_plot.set_trace(
                    f"{_fmt_freq(grp.center_frequency_hz)} ({grp.frame_count} fr)",
                    freqs,
                    grp.mean_display,
                    color=_VARIANT_PALETTE[idx % len(_VARIANT_PALETTE)],
                    primary=(idx == 0),
                )
        self.peak_groups_plot.auto_range()
        self.peak_groups_table.setRowCount(len(report.peak_groups))
        for row, grp in enumerate(report.peak_groups):
            vals = (
                grp.label,
                _fmt_freq(grp.center_frequency_hz),
                _fmt_freq(grp.tolerance_hz),
                str(grp.frame_count),
                f"{grp.occupancy_fraction * 100.0:.1f}%",
                _fmt_value(grp.peak_display_value, unit),
                f"{grp.peak_excess_db:+.2f} dB",
            )
            for col, txt in enumerate(vals):
                self.peak_groups_table.setItem(row, col, QTableWidgetItem(txt))

        # 5. Periodic folding curves
        self.acorr_curve.setData(fold.lags.astype(np.float64), fold.autocorrelation)
        self.acorr_period_line.setPos(float(fold.used_period_frames))
        self.acorr_period_line.show()
        self.acorr_plot.autoRange()
        detected_txt = (
            f"auto-detected X = {fold.detected_period_frames} frames (corr = {fold.confidence:.2f})"
            if fold.detected_period_frames is not None
            else "no strong fixed period detected"
        )
        self.period_info.setText(
            f"Recurrence period: {detected_txt} · folding with X = {fold.used_period_frames} · "
            f"strongest phase #{fold.best_phase_index} ({fold.phase_frame_counts[fold.best_phase_index]} frames)"
        )
        self.phase_compare_plot.clear()
        self.phase_compare_plot.set_labels(x="Frequency", x_unit="Hz", y=y_label, y_unit=unit)
        with self.phase_compare_plot.batch_updates():
            self.phase_compare_plot.set_trace(
                f"Best phase #{fold.best_phase_index}",
                freqs,
                fold.phase_spectra_display[fold.best_phase_index],
                color="#D55E00",
                primary=True,
            )
            if fold.quietest_phase_index != fold.best_phase_index:
                self.phase_compare_plot.set_trace(
                    f"Quietest phase #{fold.quietest_phase_index}",
                    freqs,
                    fold.phase_spectra_display[fold.quietest_phase_index],
                    color="#009E73",
                )
            self.phase_compare_plot.set_trace(
                "Naive linear mean", freqs, report.envelopes.linear_mean_display, color="#777777"
            )
        self.phase_compare_plot.auto_range()

        # 7. Peak hits & envelopes
        self.peak_hits_plot.clear()
        peak_rate = (100.0 / max(1, capture.frame_count)) * report.peak_hits.local_peak_counts.astype(np.float64)
        with self.peak_hits_plot.batch_updates():
            self.peak_hits_plot.set_trace(
                f"Exceedance > {report.config.threshold_sigma:g} σ",
                freqs,
                report.peak_hits.exceedance_percent,
                color="#0072B2",
                primary=True,
            )
            self.peak_hits_plot.set_trace(
                "Local peak-hit rate",
                freqs,
                peak_rate,
                color="#D55E00",
            )
        self.peak_hits_plot.auto_range()
        self._refresh_envelopes_plot()

        # Summary card
        active_clusters = [c for c in report.clusters if not c.is_quiet_baseline]
        top_cluster = (
            f"{active_clusters[0].label} @ {_fmt_freq(active_clusters[0].peak_frequency_hz)} "
            f"({active_clusters[0].frame_count} fr, {active_clusters[0].peak_excess_db:+.1f} dB)"
            if active_clusters
            else "none above threshold"
        )
        ref_line = (
            f"Reference: {report.reference.label} ({report.reference_mode}, {unit})"
            if report.reference is not None
            else "Reference: Off (raw dBm)"
        )
        summary_lines = [
            f"Frames: {capture.frame_count} ({capture.duration_s:.1f} s) · Points: {capture.point_count}",
            ref_line,
            f"Active frames: {report.active_frame_count} ({report.active_fraction * 100.0:.1f}%)",
            f"Excitation clusters: {len(active_clusters)} · Templates: {len(report.template_groups)} · Peak groups: {len(report.peak_groups)}",
            f"Strongest state: {top_cluster}",
            (
                f"Recurrence X: {fold.detected_period_frames if fold.detected_period_frames is not None else '—'} "
                f"(corr {fold.confidence:.2f})"
            ),
        ]
        self.summary_label.setText("\n".join(summary_lines))
        ref_badge = f" · ref {unit}" if report.reference is not None else ""
        self.status_label.setText(
            f"Ready · {capture.frame_count} frames analyzed{ref_badge} · "
            f"{report.active_frame_count} active · {len(active_clusters)} state cluster(s)"
        )

    def _refresh_clusters_plot(self) -> None:
        report = self._report
        if report is None:
            return
        freqs = report.capture.frequencies_hz
        unit = report.value_unit
        show_base = self.clusters_show_baseline.isChecked()
        self.clusters_plot.clear()
        self.clusters_plot.set_labels(x="Frequency", x_unit="Hz", y=_axis_label_for_unit(unit), y_unit=unit)
        with self.clusters_plot.batch_updates():
            if show_base:
                self.clusters_plot.set_trace(
                    "Naive linear mean (all)", freqs, report.envelopes.linear_mean_display, color="#777777"
                )
            active_idx = 0
            for cl in report.clusters:
                if cl.is_quiet_baseline and not show_base:
                    continue
                color = "#999999" if cl.is_quiet_baseline else _VARIANT_PALETTE[active_idx % len(_VARIANT_PALETTE)]
                self.clusters_plot.set_trace(
                    f"{cl.label} ({cl.frame_count} fr, {cl.occupancy_fraction * 100:.0f}%)",
                    freqs,
                    cl.mean_display,
                    color=color,
                    primary=(not cl.is_quiet_baseline and active_idx == 0),
                )
                if not cl.is_quiet_baseline:
                    active_idx += 1
        self.clusters_plot.auto_range()

    def _refresh_envelopes_plot(self) -> None:
        report = self._report
        if report is None:
            return
        freqs = report.capture.frequencies_hz
        env = report.envelopes
        unit = report.value_unit
        delta_unit = "W" if unit == "W" else "dB"
        mode = str(self.envelopes_mode.currentData() or "envelopes")
        self.envelopes_plot.clear()
        with self.envelopes_plot.batch_updates():
            if mode == "envelopes":
                self.envelopes_plot.set_labels(x="Frequency", x_unit="Hz", y=_axis_label_for_unit(unit), y_unit=unit)
                self.envelopes_plot.set_title("Robust envelopes vs naive linear mean")
                for idx, (name, arr, color) in enumerate(
                    (
                        ("Max hold", env.max_hold_display, "#D55E00"),
                        ("P99", env.p99_display, "#CC79A7"),
                        ("P95", env.p95_display, "#0072B2"),
                        ("Linear mean", env.linear_mean_display, "#009E73"),
                        ("Median (P50)", env.median_display, "#777777"),
                    )
                ):
                    self.envelopes_plot.set_trace(name, freqs, arr, color=color, primary=(idx == 0))
            elif mode == "quantile_excess":
                self.envelopes_plot.set_labels(x="Frequency", x_unit="Hz", y="Quantile excess", y_unit=delta_unit)
                self.envelopes_plot.set_title("High-quantile excess above median noise floor")
                self.envelopes_plot.set_trace("P99 − Median", freqs, env.p99_minus_median_display, color="#D55E00", primary=True)
                self.envelopes_plot.set_trace("P95 − Median", freqs, env.p95_minus_median_display, color="#0072B2")
            elif mode == "std":
                self.envelopes_plot.set_labels(x="Frequency", x_unit="Hz", y="Temporal std", y_unit=delta_unit)
                self.envelopes_plot.set_title("Per-frequency temporal standard deviation across frames")
                self.envelopes_plot.set_trace("Temporal std", freqs, env.temporal_std_display, color="#0072B2", primary=True)
            else:
                self.envelopes_plot.set_labels(x="Frequency", x_unit="Hz", y="Excess kurtosis", y_unit="")
                self.envelopes_plot.set_title("Temporal excess kurtosis (intermittent bursts)")
                self.envelopes_plot.set_trace("Excess kurtosis", freqs, env.temporal_kurtosis, color="#CC79A7", primary=True)
        self.envelopes_plot.auto_range()

    def active_export_variant(self) -> str:
        idx = self.variant_tabs.currentIndex()
        if 0 <= idx < len(self._tab_export_keys):
            key = self._tab_export_keys[idx]
            if key == "peak_hits" and str(self.envelopes_mode.currentData() or "envelopes") == "envelopes":
                return "envelopes"
            return key
        return "clusters"

    def export_bundle_to(self, base_path: str | Path) -> TransientExportBundle:
        if self._report is None:
            raise ValueError("No analyzed spectrogram capture is available to export.")
        return export_transient_bundle(
            base_path,
            self._report,
            variant=self.active_export_variant(),
            swap_axes=self.swap_axes.isChecked(),
        )

    def _browse_destination(self) -> None:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        initial = self.destination_edit.text().strip() or str(
            self._default_directory / f"anritsu_spectrogram_{self.target_frames.value()}fr_{stamp}"
        )
        path, _ = StationFileDialog.getSaveFileName(
            self,
            "Choose base filename for TXT + PNG export",
            initial,
            "Text / PNG base (*.txt);;All files (*.*)",
        )
        if path:
            self.destination_edit.setText(path)

    def _browse_save_bundle(self) -> None:
        if self._report is None:
            return
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        initial = self.destination_edit.text().strip() or str(
            self._default_directory / f"anritsu_spectrogram_{self._report.capture.frame_count}fr_{stamp}"
        )
        path, _ = StationFileDialog.getSaveFileName(
            self,
            "Save spectrogram TXT + PNG bundle",
            initial,
            "Spectrogram TXT + PNG (*.txt)",
        )
        if not path:
            return
        self.destination_edit.setText(path)
        try:
            bundle = self.export_bundle_to(path)
        except (OSError, RuntimeError, ValueError) as exc:
            self.banner.show_message(f"Export failed: {exc}", severity="error")
            return
        self.banner.show_message(
            f"Exported {bundle.spectrogram_txt.name}, {bundle.variants_txt.name}, "
            f"{bundle.spectrogram_png.name}, and {bundle.analysis_png.name}.",
            severity="success",
        )

    def _browse_load_txt(self) -> None:
        path, _ = StationFileDialog.getOpenFileName(
            self,
            "Load exported spectrogram text file",
            str(self._default_directory),
            "Spectrogram text (*_spectrogram.txt *.txt)",
        )
        if path:
            self.load_txt_file(path)

    def _apply_theme(self) -> None:
        theme = "dark" if isDarkTheme() else "light"
        palette = plot_theme(tokens_for(theme))
        for panel in (self.spectrogram_heatmap, self.phase_heatmap, self.persistence_heatmap):
            panel._apply_theme()
        for plot in (self.activity_plot, self.acorr_plot):
            plot.setBackground(palette.background)
            for name in ("left", "bottom"):
                axis = plot.getAxis(name)
                axis.setPen(pg.mkPen(palette.axes))
                axis.setTextPen(pg.mkPen(palette.axes))
        for spectrum_widget in (
            self.clusters_plot,
            self.templates_plot,
            self.peak_groups_plot,
            self.phase_compare_plot,
            self.peak_hits_plot,
            self.envelopes_plot,
        ):
            spectrum_widget.apply_theme(theme)

    def shutdown(self, *, timeout_ms: int = 1500) -> bool:
        self._recompute_timer.stop()
        analysis_stopped = self._analysis.shutdown(timeout_ms=timeout_ms)
        if self._standalone_quicksave_tasks:
            QThreadPool.globalInstance().waitForDone(timeout_ms)
        return analysis_stopped

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        _ensure_win32_taskbar_window(self)

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() in {
            QEvent.Type.ApplicationPaletteChange,
            QEvent.Type.PaletteChange,
            QEvent.Type.StyleChange,
        }:
            self._apply_theme()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._recording_active:
            self.recording_stop_requested.emit()
        self.shutdown(timeout_ms=1000)
        for spectrum_widget in (
            self.clusters_plot,
            self.templates_plot,
            self.peak_groups_plot,
            self.phase_compare_plot,
            self.peak_hits_plot,
            self.envelopes_plot,
        ):
            cleanup = getattr(spectrum_widget, "cleanup_plot", None)
            if callable(cleanup):
                cleanup()
        super().closeEvent(event)
        self.closed.emit()
