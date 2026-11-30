"""Interactive spectrogram session inspection and comb/oscillation analysis tab.

Supports both atomic QuickSave (``spectrogram-quicksave-v1``) and incremental
continuous synchronized multi-device logs (``spectrogram-continuous-v1``) inside
``ResultsPage`` without contacting any instrument.
"""

from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import (
    QEvent,
    QRectF,
    QSignalBlocker,
    QSize,
    Qt,
    QThreadPool,
    QTimer,
    Signal,
)
from PySide6.QtGui import QResizeEvent, QShowEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    CaptionLabel,
    CardWidget,
    CheckBox,
    ComboBox,
    DoubleSpinBox,
    FlowLayout,
    FluentIcon,
    LineEdit,
    PrimaryPushButton,
    PushButton,
    SegmentedWidget,
    Slider,
    SpinBox,
    StrongBodyLabel,
    TableWidget,
    isDarkTheme,
)
from shiboken6 import isValid

from app.devices.anritsu_ms2830a.adapter import ReferenceSpectrum
from app.domain.quantities import (
    DIMENSION_FREQUENCY,
    DIMENSION_TIME,
    QuantityError,
    format_quantity_auto,
    parse_quantity,
)
from app.spectrum.processing import frequency_grids_match
from app.spectrum.streaming_statistics import dbm_to_w
from app.spectrum.transient_analysis import (
    SpectrogramCapture,
    TransientReferenceSpectrum,
    linear_power_mean_dbm,
)
from app.storage.spectrogram_session_store import (
    ContinuousParameterSeries,
    LoadedContinuousSpectrogramLog,
    LoadedQuickSave,
)
from app.ui.design_system import plot_theme, tokens_for
from app.ui.dialogs import StationFileDialog as QFileDialog
from app.ui.results.processing_overlay import ResultProcessingOverlay
from app.ui.results.workers import ResultReadTask
from app.ui.widgets.plot_ownership import (
    create_plot_widget,
    own_plot_item_menus,
    own_signal_proxy,
)
from app.ui.widgets.plot_style import apply_scientific_style
from app.ui.widgets.spectrum_plot import SpectrumPlotWidget

_MAX_DISPLAY_FREQ_BINS = 2000
_MAX_DISPLAY_TIME_BINS = 1000
_COLORMAPS: tuple[str, ...] = (
    "viridis",
    "inferno",
    "plasma",
    "magma",
    "cividis",
    "turbo",
    "CET-D1",
)
_REF_MODES: tuple[tuple[str, str], ...] = (
    ("none", "Raw [dBm]"),
    ("difference_db", "Subtract reference [dB]"),
    ("subtract_power_signed", "Subtract reference power [W]"),
)
_COMB_SPECTRUM_SOURCES: tuple[tuple[str, str], ...] = (
    ("mean", "Time mean"),
    ("best_frame", "Best active frame"),
    ("max", "Max hold"),
    ("frame", "Selected frame"),
)


@dataclass(frozen=True, slots=True)
class _DisplayMatrixResult:
    """Computed display-domain spectrogram matrix and unit metadata."""

    frequencies_hz: np.ndarray
    timestamps_s: np.ndarray
    matrix: np.ndarray
    unit: str
    z_label: str
    symmetric: bool
    use_frame_axis: bool
    reference_applied: bool


def _extract_reference_arrays(
    reference: ReferenceSpectrum | TransientReferenceSpectrum | None,
) -> tuple[np.ndarray, np.ndarray] | None:
    if reference is None:
        return None
    if isinstance(reference, ReferenceSpectrum):
        return (
            np.asarray(reference.trace.frequencies_hz, dtype=np.float64),
            np.asarray(reference.trace.powers_dbm, dtype=np.float64),
        )
    return (
        np.asarray(reference.frequencies_hz, dtype=np.float64),
        np.asarray(reference.powers_dbm, dtype=np.float64),
    )


def _rows_dbm_to_w(matrix_dbm: np.ndarray) -> np.ndarray:
    arr = np.asarray(matrix_dbm, dtype=np.float64)
    if arr.ndim == 1:
        return dbm_to_w(arr)
    return np.vstack([dbm_to_w(row) for row in arr])


def _compute_display_matrix(
    capture: SpectrogramCapture,
    *,
    reference: ReferenceSpectrum | TransientReferenceSpectrum | None,
    reference_mode: str,
) -> _DisplayMatrixResult:
    """Transform raw dBm spectrogram matrix into the requested physical display unit."""
    freqs = capture.frequencies_hz
    use_frame_axis = capture.frame_count <= 1 or capture.duration_s <= 0.0
    times = (
        np.arange(capture.frame_count, dtype=np.float64)
        if use_frame_axis
        else (capture.timestamps_s - capture.timestamps_s[0])
    )
    ref_pair = _extract_reference_arrays(reference)
    ref_matches = ref_pair is not None and frequency_grids_match(freqs, ref_pair[0])

    if reference_mode == "difference_db" and ref_matches and ref_pair is not None:
        matrix = capture.powers_dbm - ref_pair[1][None, :]
        return _DisplayMatrixResult(
            frequencies_hz=freqs,
            timestamps_s=times,
            matrix=matrix,
            unit="dB",
            z_label="Signal − reference",
            symmetric=False,
            use_frame_axis=use_frame_axis,
            reference_applied=True,
        )
    if reference_mode == "subtract_power_signed" and ref_matches and ref_pair is not None:
        sig_w = _rows_dbm_to_w(capture.powers_dbm)
        ref_w = dbm_to_w(ref_pair[1])
        matrix = sig_w - ref_w[None, :]
        return _DisplayMatrixResult(
            frequencies_hz=freqs,
            timestamps_s=times,
            matrix=matrix,
            unit="W",
            z_label="Residual power",
            symmetric=True,
            use_frame_axis=use_frame_axis,
            reference_applied=True,
        )
    return _DisplayMatrixResult(
        frequencies_hz=freqs,
        timestamps_s=times,
        matrix=capture.powers_dbm,
        unit="dBm",
        z_label="Power",
        symmetric=False,
        use_frame_axis=use_frame_axis,
        reference_applied=False,
    )


def _decimate_peak_preserving(
    matrix: np.ndarray,
    *,
    max_cols: int,
    symmetric: bool,
) -> np.ndarray:
    """Peak-preserving block decimation along frequency so narrow comb ridges stay visible."""
    n_rows, n_cols = matrix.shape
    if n_cols <= max_cols:
        return matrix
    stride = math.ceil(n_cols / max_cols)
    n_blocks = n_cols // stride
    remainder = n_cols - n_blocks * stride
    trimmed = matrix[:, : n_blocks * stride].reshape(n_rows, n_blocks, stride)
    if symmetric:
        idx = np.argmax(np.abs(trimmed), axis=2, keepdims=True)
        reduced = np.take_along_axis(trimmed, idx, axis=2)[:, :, 0]
        if remainder:
            tail = matrix[:, n_blocks * stride :]
            tail_idx = np.argmax(np.abs(tail), axis=1, keepdims=True)
            tail_col = np.take_along_axis(tail, tail_idx, axis=1)
            reduced = np.concatenate((reduced, tail_col), axis=1)
        return reduced
    reduced = np.max(trimmed, axis=2)
    if remainder:
        tail_col = np.max(matrix[:, n_blocks * stride :], axis=1, keepdims=True)
        reduced = np.concatenate((reduced, tail_col), axis=1)
    return reduced


def _resample_time_for_display(
    matrix: np.ndarray,
    timestamps: np.ndarray,
    *,
    max_rows: int,
) -> tuple[np.ndarray, float, float]:
    """Map frames onto a uniform display time grid for fast, coordinate-accurate ImageItem rendering."""
    n_rows = matrix.shape[0]
    if n_rows == 1:
        t0 = float(timestamps[0])
        return np.vstack((matrix, matrix)), t0 - 0.5, t0 + 0.5
    t_min = float(timestamps[0])
    t_max = float(timestamps[-1])
    if not (t_max > t_min):
        t_min, t_max = 0.0, float(n_rows - 1)
        return matrix, t_min, t_max
    target_rows = min(max(n_rows, 2), max_rows)
    grid = np.linspace(t_min, t_max, target_rows, dtype=np.float64)
    right = np.clip(np.searchsorted(timestamps, grid, side="left"), 0, n_rows - 1)
    left = np.clip(right - 1, 0, n_rows - 1)
    choose_left = np.abs(grid - timestamps[left]) <= np.abs(timestamps[right] - grid)
    nearest = np.where(choose_left, left, right)
    return matrix[nearest, :], t_min, t_max


def _robust_levels(matrix: np.ndarray, *, symmetric: bool, unit: str) -> tuple[float, float]:
    finite = matrix[np.isfinite(matrix)]
    if finite.size == 0:
        return (0.0, 1.0)
    low, high = (float(v) for v in np.percentile(finite, (2.0, 98.0)))
    if not (low < high):
        low, high = float(np.min(finite)), float(np.max(finite))
    if not (low < high):
        pad = max(abs(low) * 0.05, 1e-15 if unit == "W" else 1.0)
        low, high = low - pad, high + pad
    if symmetric:
        bound = max(abs(low), abs(high), 1e-15 if unit == "W" else 1.0)
        return (-bound, bound)
    return (low, high)


def _safe_colormap(name: str) -> pg.ColorMap:
    try:
        return pg.colormap.get(name)
    except (KeyError, ValueError, TypeError, FileNotFoundError):
        return pg.colormap.get("viridis")


def _format_freq_or_dash(value_hz: float | None, precision: int = 4) -> str:
    if value_hz is None or not math.isfinite(float(value_hz)):
        return "—"
    try:
        return format_quantity_auto(float(value_hz), DIMENSION_FREQUENCY, precision=precision)
    except QuantityError:
        return f"{float(value_hz):.4g} Hz"


def _format_time_or_dash(value_s: float | None, precision: int = 4) -> str:
    if value_s is None or not math.isfinite(float(value_s)):
        return "—"
    try:
        return format_quantity_auto(float(value_s), DIMENSION_TIME, precision=precision)
    except QuantityError:
        return f"{float(value_s):.4g} s"


def _make_kpi_tile(
    parent: QWidget,
    heading: str,
) -> tuple[CardWidget, StrongBodyLabel, CaptionLabel]:
    tile = CardWidget(parent)
    tile.setObjectName("resultsKpiTile")
    tile.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    tile.setMinimumWidth(0)
    vbox = QVBoxLayout(tile)
    vbox.setContentsMargins(10, 6, 10, 6)
    vbox.setSpacing(1)
    head_lbl = CaptionLabel(heading, tile)
    head_lbl.setObjectName("muted")
    head_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    val_lbl = StrongBodyLabel("—", tile)
    val_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    sub_lbl = CaptionLabel("", tile)
    sub_lbl.setObjectName("muted")
    sub_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    vbox.addWidget(head_lbl)
    vbox.addWidget(val_lbl)
    vbox.addWidget(sub_lbl)
    return tile, val_lbl, sub_lbl


def _configure_table(table: TableWidget, headers: tuple[str, ...]) -> None:
    table.setColumnCount(len(headers))
    table.setHorizontalHeaderLabels(list(headers))
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    table.verticalHeader().setVisible(False)
    table.setBorderVisible(True)
    table.setBorderRadius(6)
    header = table.horizontalHeader()
    header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    if headers:
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)


class _FluentSubSections(QWidget):
    """Responsive Fluent SegmentedWidget with automatic ComboBox collapse at narrow widths."""

    current_changed = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.navigation = SegmentedWidget(self)
        self.navigation.setMinimumWidth(0)
        self.navigation.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.compact_navigation = ComboBox(self)
        self.compact_navigation.setAccessibleName("Spectrogram analysis view")
        self.compact_navigation.hide()
        self.compact_navigation.currentIndexChanged.connect(self.setCurrentIndex)
        self.stack = QStackedWidget(self)
        self.stack.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        layout.addWidget(self.navigation)
        layout.addWidget(self.compact_navigation)
        layout.addWidget(self.stack, 1)
        self._routes: list[str] = []
        self._labels: list[str] = []
        self._compact_layout: bool | None = None
        self._sync_pending = False

    def minimumSizeHint(self) -> QSize:
        return QSize(260, 220)

    def addTab(self, page: QWidget, label: str, icon: FluentIcon | None = None) -> int:
        index = self.stack.addWidget(page)
        route = f"spectrogram-sub-{index}"
        self._routes.append(route)
        self._labels.append(label)
        with QSignalBlocker(self.compact_navigation):
            self.compact_navigation.addItem(label, userData=index)
        self.navigation.addItem(
            route,
            label.replace("&", "&&"),
            onClick=lambda _checked=False, idx=index: self.setCurrentIndex(idx),
            icon=icon,
        )
        if index == 0:
            self.setCurrentIndex(0)
        return index

    def currentIndex(self) -> int:
        return self.stack.currentIndex()

    def currentWidget(self) -> QWidget | None:
        return self.stack.currentWidget()

    def count(self) -> int:
        return self.stack.count()

    def setCurrentIndex(self, index: int) -> None:
        if not 0 <= index < self.stack.count():
            return
        self.stack.setCurrentIndex(index)
        self.navigation.setCurrentItem(self._routes[index])
        if self.compact_navigation.currentIndex() != index:
            with QSignalBlocker(self.compact_navigation):
                self.compact_navigation.setCurrentIndex(index)
        self.current_changed.emit(index)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._sync_navigation_mode()
        self._schedule_sync()

    def event(self, event: QEvent) -> bool:
        result = super().event(event)
        if event.type() in {QEvent.Type.Show, QEvent.Type.LayoutRequest}:
            self._schedule_sync()
        return result

    def _schedule_sync(self) -> None:
        if self._sync_pending:
            return
        self._sync_pending = True
        QTimer.singleShot(0, self, self._sync_navigation_mode)

    def _sync_navigation_mode(self) -> None:
        self._sync_pending = False
        items_width = sum(
            self.navigation.widget(r).sizeHint().width()
            for r in self._routes
            if self.navigation.widget(r) is not None
        )
        required_width = max(560, items_width + 16)
        available_width = self.width()
        visible_width = self.visibleRegion().boundingRect().width()
        if visible_width > 0:
            available_width = min(available_width, visible_width)
        compact = available_width < required_width
        matches = (
            self.navigation.isHidden() == compact
            and self.compact_navigation.isHidden() == (not compact)
        )
        if compact == self._compact_layout and matches:
            return
        self._compact_layout = compact
        self.navigation.setVisible(not compact)
        self.compact_navigation.setVisible(compact)


class SpectrogramSessionTab(QWidget):
    """Fluent spectrogram inspector + 1D/2D FFT, Comb, Lomb-Scargle, Regime & SVD workspace."""

    device_state_changed = Signal(dict)
    status_changed = Signal(str)
    analysis_completed = Signal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("spectrogramSessionTab")
        self._theme_name = "dark" if isDarkTheme() else "light"
        self._session: LoadedQuickSave | LoadedContinuousSpectrogramLog | None = None
        self._display: _DisplayMatrixResult | None = None
        self._selected_frame: int = 0
        self._roi_f_min_hz: float | None = None
        self._roi_f_max_hz: float | None = None
        self._roi_t_min_s: float | None = None
        self._roi_t_max_s: float | None = None
        self._full_f_min_text: str | None = None
        self._full_f_max_text: str | None = None
        self._full_t_min_spin: float | None = None
        self._full_t_max_spin: float | None = None
        self._analysis_bundle: Any = None
        self._analysis_request_id: int = 0
        self._analysis_task: ResultReadTask | None = None
        self._analysis_pool = QThreadPool(self)
        self._analysis_pool.setMaxThreadCount(1)
        self._analysis_pool.setExpiryTimeout(15_000)

        self._mean_spectrum_cache: tuple[str, np.ndarray] | None = None
        self._max_spectrum_cache: tuple[str, np.ndarray] | None = None
        self._spectrogram_change_lines: list[pg.InfiniteLine] = []
        self._dynamics_change_lines: list[pg.InfiniteLine] = []
        self._svd_time_change_lines: list[pg.InfiniteLine] = []
        self._all_plot_widgets: list[tuple[pg.PlotWidget, pg.ColorBarItem | None]] = []

        self._play_timer = QTimer(self)
        self._play_timer.setInterval(120)
        self._play_timer.timeout.connect(self._advance_playback)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        # ==================== SHARED CONTROLS BAR ====================
        self.controls_card = CardWidget(self)
        self.controls_card.setObjectName("spectrogramControlsCard")
        self.controls_card.setMinimumWidth(0)
        self.controls_card.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._controls_flow = FlowLayout(self.controls_card, needAni=False, isTight=True)
        self._controls_flow.setContentsMargins(10, 6, 10, 6)
        self._controls_flow.setHorizontalSpacing(8)
        self._controls_flow.setVerticalSpacing(6)
        self._build_controls_bar()
        root.addWidget(self.controls_card)

        self.roi_error_label = CaptionLabel("", self)
        self.roi_error_label.setObjectName("inlineValidationWarning")
        self.roi_error_label.setWordWrap(True)
        self.roi_error_label.hide()
        root.addWidget(self.roi_error_label)

        # ==================== 5 SUB-VIEWS ====================
        self.sub_tabs = _FluentSubSections(self)
        self._spectrogram_sub_index = self.sub_tabs.addTab(
            self._build_spectrogram_inspector_view(),
            "Spectrogram",
            icon=FluentIcon.TILES,
        )
        self._comb_sub_index = self.sub_tabs.addTab(
            self._build_comb_view(),
            "Frequency Comb",
            icon=FluentIcon.ALIGNMENT,
        )
        self._oscillation_sub_index = self.sub_tabs.addTab(
            self._build_temporal_oscillations_view(),
            "Time Oscillations",
            icon=FluentIcon.SPEED_HIGH,
        )
        self._fft2d_sub_index = self.sub_tabs.addTab(
            self._build_2d_fft_view(),
            "2D FFT",
            icon=FluentIcon.VIEW,
        )
        self._dynamics_sub_index = self.sub_tabs.addTab(
            self._build_dynamics_svd_view(),
            "Regimes & SVD",
            icon=FluentIcon.ROBOT,
        )
        root.addWidget(self.sub_tabs, 1)

        # Subtle status strip at bottom
        self.status_label = CaptionLabel("Load a QuickSave or Continuous Spectrogram file.", self)
        self.status_label.setObjectName("muted")
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)

        # Scoped loading overlay for off-thread analysis
        self.processing_overlay = ResultProcessingOverlay(self)

        self.apply_theme(self._theme_name)
        self.clear()

    # ------------------------------------------------------------------
    # Builders
    # ------------------------------------------------------------------

    def _labeled_control(self, label_text: str, widget: QWidget) -> QWidget:
        box = QWidget(self.controls_card)
        col = QVBoxLayout(box)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(2)
        lbl = CaptionLabel(label_text, box)
        lbl.setObjectName("muted")
        col.addWidget(lbl)
        col.addWidget(widget)
        return box

    def _build_controls_bar(self) -> None:
        flow = self._controls_flow

        self.reference_mode_combo = ComboBox(self.controls_card)
        self.reference_mode_combo.setAccessibleName("Reference subtraction mode")
        self.reference_mode_combo.setMinimumWidth(185)
        for mode_key, mode_label in _REF_MODES:
            self.reference_mode_combo.addItem(mode_label, userData=mode_key)
        self.reference_mode_combo.currentIndexChanged.connect(self._on_reference_mode_changed)
        flow.addWidget(self._labeled_control("Reference mode", self.reference_mode_combo))

        self.colormap_combo = ComboBox(self.controls_card)
        self.colormap_combo.setAccessibleName("Spectrogram palette")
        self.colormap_combo.setMinimumWidth(100)
        self.colormap_combo.addItems(list(_COLORMAPS))
        self.colormap_combo.currentTextChanged.connect(self._on_colormap_changed)
        flow.addWidget(self._labeled_control("Palette", self.colormap_combo))

        self.f_min_edit = LineEdit(self.controls_card)
        self.f_min_edit.setAccessibleName("Frequency ROI start")
        self.f_min_edit.setPlaceholderText("e.g. 200 MHz")
        self.f_min_edit.setFixedWidth(112)
        self.f_min_edit.returnPressed.connect(self.apply_roi)
        flow.addWidget(self._labeled_control("Freq min", self.f_min_edit))

        self.f_max_edit = LineEdit(self.controls_card)
        self.f_max_edit.setAccessibleName("Frequency ROI stop")
        self.f_max_edit.setPlaceholderText("e.g. 500 MHz")
        self.f_max_edit.setFixedWidth(112)
        self.f_max_edit.returnPressed.connect(self.apply_roi)
        flow.addWidget(self._labeled_control("Freq max", self.f_max_edit))

        self.t_min_spin = DoubleSpinBox(self.controls_card)
        self.t_min_spin.setAccessibleName("Time ROI start (s)")
        self.t_min_spin.setSuffix(" s")
        self.t_min_spin.setDecimals(2)
        self.t_min_spin.setRange(0.0, 1e6)
        self.t_min_spin.setFixedWidth(148)
        flow.addWidget(self._labeled_control("Time min", self.t_min_spin))

        self.t_max_spin = DoubleSpinBox(self.controls_card)
        self.t_max_spin.setAccessibleName("Time ROI stop (s)")
        self.t_max_spin.setSuffix(" s")
        self.t_max_spin.setDecimals(2)
        self.t_max_spin.setRange(0.0, 1e6)
        self.t_max_spin.setFixedWidth(148)
        flow.addWidget(self._labeled_control("Time max", self.t_max_spin))

        self.swap_axes_checkbox = CheckBox("Swap X ↔ Y", self.controls_card)
        self.swap_axes_checkbox.setToolTip("Swap frequency and time axes on the 2D spectrogram.")
        self.swap_axes_checkbox.toggled.connect(self._on_swap_axes_toggled)
        flow.addWidget(self.swap_axes_checkbox)

        self.apply_roi_button = PushButton("Apply ROI", self.controls_card)
        self.apply_roi_button.setToolTip("Crop spectrogram view and analysis to the selected frequency & time ROI.")
        self.apply_roi_button.clicked.connect(self.apply_roi)
        flow.addWidget(self.apply_roi_button)

        self.reset_roi_button = PushButton("Reset ROI", self.controls_card)
        self.reset_roi_button.setToolTip("Reset frequency and time ROI to full capture bounds.")
        self.reset_roi_button.clicked.connect(self.reset_roi)
        flow.addWidget(self.reset_roi_button)

        self.run_analysis_button = PrimaryPushButton(FluentIcon.PLAY, "Run Analysis", self.controls_card)
        self.run_analysis_button.setToolTip(
            "Run off-thread Comb, 1D/2D FFT, Lomb-Scargle, Regime Change-Point, and SVD analysis."
        )
        self.run_analysis_button.clicked.connect(self.run_analysis)
        flow.addWidget(self.run_analysis_button)

        self.export_png_button = PushButton(FluentIcon.PHOTO, "Export PNG…", self.controls_card)
        self.export_png_button.setToolTip("Save the active spectrogram or analysis view to PNG.")
        self.export_png_button.clicked.connect(self._prompt_export_png)
        flow.addWidget(self.export_png_button)

        self.export_csv_button = PushButton(FluentIcon.SAVE, "Export Analysis CSV…", self.controls_card)
        self.export_csv_button.setToolTip("Export comb teeth, oscillation spectra, 2D FFT peaks, and dynamics to CSV.")
        self.export_csv_button.clicked.connect(self._prompt_export_csv)
        flow.addWidget(self.export_csv_button)

    def _register_plot(
        self,
        plot: pg.PlotWidget,
        color_bar: pg.ColorBarItem | None = None,
    ) -> pg.PlotWidget:
        self._all_plot_widgets.append((plot, color_bar))
        return plot

    def _build_spectrogram_inspector_view(self) -> QWidget:
        page = QWidget(self)
        vbox = QVBoxLayout(page)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(4)

        self.inspector_splitter = QSplitter(Qt.Orientation.Vertical, page)
        self.inspector_splitter.setObjectName("resultsTabSplitter")
        self.inspector_splitter.setChildrenCollapsible(False)

        # ---- Top: 2D Spectrogram ----
        top_pane = QWidget(self.inspector_splitter)
        top_layout = QVBoxLayout(top_pane)
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.setSpacing(2)

        spec_telemetry = QFrame(top_pane)
        spec_telemetry.setObjectName("resultsTelemetryBar")
        st_layout = QHBoxLayout(spec_telemetry)
        st_layout.setContentsMargins(8, 3, 8, 3)
        st_layout.setSpacing(10)
        self.spec_summary_label = CaptionLabel("Spectrogram (0 frames)", spec_telemetry)
        self.spec_summary_label.setObjectName("resultsTelemetryPrimary")
        self.spec_summary_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.spec_hover_label = CaptionLabel("Click spectrogram to select frame", spec_telemetry)
        self.spec_hover_label.setObjectName("resultsTelemetryMuted")
        self.spec_hover_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.spec_hover_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        st_layout.addWidget(self.spec_summary_label, 3)
        st_layout.addWidget(self.spec_hover_label, 2)
        top_layout.addWidget(spec_telemetry)

        self.spectrogram_plot = create_plot_widget(top_pane)
        self.spectrogram_plot.setMinimumHeight(170)
        self.spectrogram_plot.getViewBox().setDefaultPadding(0)
        self.spectrogram_plot.setMenuEnabled(True)
        self.spectrogram_plot.setMouseEnabled(x=True, y=True)
        self.spectrogram_image = pg.ImageItem()
        self.spectrogram_plot.addItem(self.spectrogram_image)

        self.spectrogram_colorbar = pg.ColorBarItem(interactive=True, orientation="right", label=None)
        self.spectrogram_colorbar.setImageItem(
            self.spectrogram_image, insert_in=self.spectrogram_plot.getPlotItem()
        )
        own_plot_item_menus(self.spectrogram_colorbar, self.spectrogram_plot)
        self._register_plot(self.spectrogram_plot, self.spectrogram_colorbar)

        self.frame_cursor_line = pg.InfiniteLine(angle=0, movable=False)
        self.frame_cursor_line.setZValue(12)
        self.frame_cursor_line.hide()
        self.spectrogram_plot.addItem(self.frame_cursor_line, ignoreBounds=True)

        self._spec_mouse_proxy = pg.SignalProxy(
            self.spectrogram_plot.scene().sigMouseMoved,
            rateLimit=30,
            slot=self._on_spectrogram_hover,
        )
        own_signal_proxy(self._spec_mouse_proxy, self)
        self.spectrogram_plot.scene().sigMouseClicked.connect(self._on_spectrogram_clicked)
        top_layout.addWidget(self.spectrogram_plot, 1)

        # ---- Bottom: Linked 1D Slice + Optional Continuous Parameter Timeline ----
        bottom_pane = QWidget(self.inspector_splitter)
        bottom_layout = QVBoxLayout(bottom_pane)
        bottom_layout.setContentsMargins(0, 0, 0, 0)
        bottom_layout.setSpacing(4)

        scrubber_bar = QFrame(bottom_pane)
        scrubber_bar.setObjectName("resultsScrubberBar")
        scrubber_bar.setMinimumWidth(0)
        scrubber_bar.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        scrubber_flow = FlowLayout(scrubber_bar, needAni=False, isTight=True)
        scrubber_flow.setContentsMargins(8, 4, 8, 4)
        scrubber_flow.setHorizontalSpacing(6)
        scrubber_flow.setVerticalSpacing(4)
        self._scrubber_bar = scrubber_bar
        self._scrubber_flow = scrubber_flow

        self.prev_frame_button = PushButton(FluentIcon.LEFT_ARROW, "Prev", scrubber_bar)
        self.prev_frame_button.clicked.connect(lambda: self.select_frame(self._selected_frame - 1))
        self.play_button = PushButton(FluentIcon.PLAY, "Play", scrubber_bar)
        self.play_button.clicked.connect(self._toggle_playback)
        self.next_frame_button = PushButton("Next", scrubber_bar)
        self.next_frame_button.setIcon(FluentIcon.RIGHT_ARROW)
        self.next_frame_button.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.next_frame_button.clicked.connect(lambda: self.select_frame(self._selected_frame + 1))

        self.frame_slider = Slider(Qt.Orientation.Horizontal, scrubber_bar)
        self.frame_slider.setAccessibleName("Frame selector slider")
        self.frame_slider.setMinimumWidth(110)
        self.frame_slider.setRange(0, 0)
        self.frame_slider.valueChanged.connect(self.select_frame)

        self.frame_spin = SpinBox(scrubber_bar)
        self.frame_spin.setAccessibleName("Frame index")
        self.frame_spin.setRange(1, 1)
        self.frame_spin.setFixedWidth(124)
        self.frame_spin.valueChanged.connect(lambda val: self.select_frame(val - 1))

        self.frame_position_label = CaptionLabel("Frame 0 / 0 · t = 0.00 s", scrubber_bar)
        self.frame_position_label.setObjectName("resultsTelemetryPrimary")

        self.show_selected_cb = CheckBox("Frame", scrubber_bar)
        self.show_selected_cb.setToolTip("Show currently selected spectrogram frame at full resolution.")
        self.show_selected_cb.setChecked(True)
        self.show_mean_cb = CheckBox("Mean", scrubber_bar)
        self.show_mean_cb.setToolTip("Show linear-power time mean across all frames.")
        self.show_mean_cb.setChecked(True)
        self.show_max_cb = CheckBox("Max hold", scrubber_bar)
        self.show_max_cb.setToolTip("Show per-frequency maximum hold across all frames.")
        self.show_max_cb.setChecked(False)
        self.show_ref_cb = CheckBox("Ref", scrubber_bar)
        self.show_ref_cb.setToolTip("Show stored reference spectrum.")
        self.show_ref_cb.setChecked(False)
        self.show_current_cb = CheckBox("Current", scrubber_bar)
        self.show_current_cb.setToolTip("Show saved live current trace snapshot.")
        self.show_current_cb.setChecked(False)

        for cb in (
            self.show_selected_cb,
            self.show_mean_cb,
            self.show_max_cb,
            self.show_ref_cb,
            self.show_current_cb,
        ):
            cb.toggled.connect(lambda _checked: self._redraw_1d_slice())

        for w in (
            self.prev_frame_button,
            self.play_button,
            self.next_frame_button,
            self.frame_slider,
            self.frame_spin,
            self.frame_position_label,
            self.show_selected_cb,
            self.show_mean_cb,
            self.show_max_cb,
            self.show_ref_cb,
            self.show_current_cb,
        ):
            scrubber_flow.addWidget(w)
        bottom_layout.addWidget(scrubber_bar)

        self.bottom_slice_splitter = QSplitter(Qt.Orientation.Horizontal, bottom_pane)
        self.bottom_slice_splitter.setObjectName("resultsTabSplitter")
        self.bottom_slice_splitter.setChildrenCollapsible(False)

        self.slice_plot = SpectrumPlotWidget(
            self.bottom_slice_splitter,
            legend=True,
            compact_toolbar=True,
            responsive_toolbar=True,
            preferred_height=220,
        )
        self.slice_plot.setMinimumHeight(180)
        if self.slice_plot.plot.getPlotItem().legend is not None:
            self.slice_plot.plot.getPlotItem().legend.setColumnCount(3)

        # Synchronized parameter timeline (shown for Continuous logs with parameter_series)
        self.param_panel = QWidget(self.bottom_slice_splitter)
        param_layout = QVBoxLayout(self.param_panel)
        param_layout.setContentsMargins(4, 0, 0, 0)
        param_layout.setSpacing(4)
        param_hdr = QHBoxLayout()
        param_hdr.setContentsMargins(0, 0, 0, 0)
        param_hdr.setSpacing(6)
        p_lbl = CaptionLabel("Parameter vs time:", self.param_panel)
        p_lbl.setObjectName("muted")
        self.param_series_combo = ComboBox(self.param_panel)
        self.param_series_combo.setAccessibleName("Synchronized continuous parameter series")
        self.param_series_combo.currentIndexChanged.connect(lambda _idx: self._redraw_parameter_timeline())
        param_hdr.addWidget(p_lbl)
        param_hdr.addWidget(self.param_series_combo, 1)
        param_layout.addLayout(param_hdr)

        self.param_plot = create_plot_widget(self.param_panel)
        self.param_plot.setMinimumHeight(140)
        self.param_plot.setLabel("bottom", "Time", units="s")
        self.param_plot.setLabel("left", "Parameter")
        self._register_plot(self.param_plot, None)
        self.param_curve = pg.PlotDataItem()
        self.param_plot.addItem(self.param_curve)
        self.param_cursor = pg.InfiniteLine(angle=90, movable=False)
        self.param_cursor.hide()
        self.param_plot.addItem(self.param_cursor, ignoreBounds=True)
        self.param_plot.scene().sigMouseClicked.connect(self._on_param_plot_clicked)
        param_layout.addWidget(self.param_plot, 1)
        self.param_panel.hide()

        self.bottom_slice_splitter.setStretchFactor(0, 3)
        self.bottom_slice_splitter.setStretchFactor(1, 2)
        bottom_layout.addWidget(self.bottom_slice_splitter, 1)

        self.inspector_splitter.setStretchFactor(0, 5)
        self.inspector_splitter.setStretchFactor(1, 4)
        self.inspector_splitter.setSizes([320, 260])
        vbox.addWidget(self.inspector_splitter, 1)
        return page

    def _build_comb_view(self) -> QWidget:
        page = QWidget(self)
        vbox = QVBoxLayout(page)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(6)

        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(8)
        t1, self.comb_spacing_val, self.comb_spacing_sub = _make_kpi_tile(page, "Comb spacing Δf")
        t2, self.comb_teeth_val, self.comb_teeth_sub = _make_kpi_tile(page, "Detected teeth")
        t3, self.comb_reg_val, self.comb_reg_sub = _make_kpi_tile(page, "Comb regularity")

        src_tile = CardWidget(page)
        src_tile.setObjectName("resultsKpiTile")
        src_tile.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        src_vbox = QVBoxLayout(src_tile)
        src_vbox.setContentsMargins(10, 6, 10, 6)
        src_vbox.setSpacing(2)
        src_head = CaptionLabel("Spectrum source", src_tile)
        src_head.setObjectName("muted")
        self.comb_source_combo = ComboBox(src_tile)
        self.comb_source_combo.setAccessibleName("Comb analysis spectrum source")
        for key, lbl in _COMB_SPECTRUM_SOURCES:
            self.comb_source_combo.addItem(lbl, userData=key)
        self.comb_source_combo.currentIndexChanged.connect(lambda _idx: self._on_comb_source_changed())
        src_vbox.addWidget(src_head)
        src_vbox.addWidget(self.comb_source_combo)

        for tile in (t1, t2, t3, src_tile):
            kpi_row.addWidget(tile, 1)
        vbox.addLayout(kpi_row)

        v_split = QSplitter(Qt.Orientation.Vertical, page)
        v_split.setObjectName("resultsTabSplitter")
        v_split.setChildrenCollapsible(False)

        self.comb_spectrum_plot = create_plot_widget(v_split)
        self.comb_spectrum_plot.setMinimumHeight(140)
        self.comb_spectrum_plot.setTitle("ROI Spectrum & Detected Comb Teeth")
        self.comb_spectrum_plot.setLabel("bottom", "Frequency", units="Hz")
        self.comb_spectrum_plot.setLabel("left", "Power", units="dBm")
        self.comb_spectrum_plot.addLegend()
        self._register_plot(self.comb_spectrum_plot, None)
        self.comb_spectrum_curve = pg.PlotDataItem(name="ROI spectrum")
        self.comb_teeth_scatter = pg.ScatterPlotItem(size=9, symbol="o", pxMode=True)
        self.comb_spectrum_plot.addItem(self.comb_spectrum_curve)
        self.comb_spectrum_plot.addItem(self.comb_teeth_scatter)

        bottom_split = QSplitter(Qt.Orientation.Horizontal, v_split)
        bottom_split.setObjectName("resultsTabSplitter")
        bottom_split.setChildrenCollapsible(False)

        left_plots = QSplitter(Qt.Orientation.Vertical, bottom_split)
        left_plots.setObjectName("resultsTabSplitter")
        left_plots.setChildrenCollapsible(False)

        self.comb_cepstrum_plot = create_plot_widget(left_plots)
        self.comb_cepstrum_plot.setMinimumHeight(110)
        self.comb_cepstrum_plot.setTitle("1D Frequency FFT / Cepstrum (Delay τ = 1/Δf)")
        self.comb_cepstrum_plot.setLabel("bottom", "Delay τ", units="s")
        self.comb_cepstrum_plot.setLabel("left", "Amplitude")
        self.comb_cepstrum_plot.addLegend(colCount=2)
        self._register_plot(self.comb_cepstrum_plot, None)
        self.comb_cepstrum_avg_curve = pg.PlotDataItem(name="Frame-avg")
        self.comb_cepstrum_curve = pg.PlotDataItem(name="Selected")
        self.comb_cepstrum_peak_line = pg.InfiniteLine(angle=90, movable=False)
        self.comb_cepstrum_peak_line.hide()
        self.comb_cepstrum_plot.addItem(self.comb_cepstrum_avg_curve)
        self.comb_cepstrum_plot.addItem(self.comb_cepstrum_curve)
        self.comb_cepstrum_plot.addItem(self.comb_cepstrum_peak_line, ignoreBounds=True)

        self.comb_autocorr_plot = create_plot_widget(left_plots)
        self.comb_autocorr_plot.setMinimumHeight(110)
        self.comb_autocorr_plot.setTitle("Frequency-Axis Autocorrelation")
        self.comb_autocorr_plot.setLabel("bottom", "Frequency lag Δf", units="Hz")
        self.comb_autocorr_plot.setLabel("left", "Correlation")
        self.comb_autocorr_plot.addLegend(colCount=2)
        self._register_plot(self.comb_autocorr_plot, None)
        self.comb_autocorr_avg_curve = pg.PlotDataItem(name="Frame-avg")
        self.comb_autocorr_curve = pg.PlotDataItem(name="Selected")
        self.comb_autocorr_peak_line = pg.InfiniteLine(angle=90, movable=False)
        self.comb_autocorr_peak_line.hide()
        self.comb_autocorr_plot.addItem(self.comb_autocorr_avg_curve)
        self.comb_autocorr_plot.addItem(self.comb_autocorr_curve)
        self.comb_autocorr_plot.addItem(self.comb_autocorr_peak_line, ignoreBounds=True)

        self.comb_teeth_table = TableWidget(bottom_split)
        self.comb_teeth_table.setMinimumWidth(140)
        _configure_table(self.comb_teeth_table, ("#", "Frequency", "Power", "Δf prev"))

        bottom_split.setStretchFactor(0, 3)
        bottom_split.setStretchFactor(1, 2)
        v_split.setStretchFactor(0, 2)
        v_split.setStretchFactor(1, 3)
        vbox.addWidget(v_split, 1)
        return page

    def _build_temporal_oscillations_view(self) -> QWidget:
        page = QWidget(self)
        vbox = QVBoxLayout(page)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(6)

        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(8)
        t1, self.osc_fm_val, self.osc_fm_sub = _make_kpi_tile(page, "Dominant FM (f_FM)")
        t2, self.osc_am_val, self.osc_am_sub = _make_kpi_tile(page, "Dominant AM (f_AM)")
        t3, self.osc_excursion_val, self.osc_excursion_sub = _make_kpi_tile(page, "FM excursion Δf_pp")
        t4, self.osc_nyquist_val, self.osc_nyquist_sub = _make_kpi_tile(page, "Frame rate & Nyquist")
        for tile in (t1, t2, t3, t4):
            kpi_row.addWidget(tile, 1)
        vbox.addLayout(kpi_row)

        v_split = QSplitter(Qt.Orientation.Vertical, page)
        v_split.setObjectName("resultsTabSplitter")
        v_split.setChildrenCollapsible(False)

        top_split = QSplitter(Qt.Orientation.Horizontal, v_split)
        top_split.setObjectName("resultsTabSplitter")
        top_split.setChildrenCollapsible(False)

        # Left: FM ridge & AM band power stacked
        ts_split = QSplitter(Qt.Orientation.Vertical, top_split)
        ts_split.setObjectName("resultsTabSplitter")
        ts_split.setChildrenCollapsible(False)

        self.osc_fm_series_plot = create_plot_widget(ts_split)
        self.osc_fm_series_plot.setMinimumHeight(100)
        self.osc_fm_series_plot.setTitle("Ridge Frequency f_peak(t) & Centroid f_c(t)")
        self.osc_fm_series_plot.setLabel("bottom", "Time", units="s")
        self.osc_fm_series_plot.setLabel("left", "Frequency", units="Hz")
        self.osc_fm_series_plot.addLegend()
        self._register_plot(self.osc_fm_series_plot, None)
        self.osc_ridge_curve = pg.PlotDataItem(name="f_peak(t)")
        self.osc_centroid_curve = pg.PlotDataItem(name="f_c(t)")
        self.osc_fm_series_plot.addItem(self.osc_ridge_curve)
        self.osc_fm_series_plot.addItem(self.osc_centroid_curve)

        self.osc_am_series_plot = create_plot_widget(ts_split)
        self.osc_am_series_plot.setMinimumHeight(100)
        self.osc_am_series_plot.setTitle("Band-Integrated Power P_band(t)")
        self.osc_am_series_plot.setLabel("bottom", "Time", units="s")
        self.osc_am_series_plot.setLabel("left", "Band power")
        self._register_plot(self.osc_am_series_plot, None)
        self.osc_am_curve = pg.PlotDataItem()
        self.osc_am_series_plot.addItem(self.osc_am_curve)

        # Right: Lomb-Scargle & 1D Time FFT PSD (FM + AM stacked)
        psd_split = QSplitter(Qt.Orientation.Vertical, top_split)
        psd_split.setObjectName("resultsTabSplitter")
        psd_split.setChildrenCollapsible(False)

        self.osc_fm_psd_plot = create_plot_widget(psd_split)
        self.osc_fm_psd_plot.setMinimumHeight(100)
        self.osc_fm_psd_plot.setTitle("FM Modulation Spectrum (Lomb-Scargle & 1D FFT)")
        self.osc_fm_psd_plot.setLabel("bottom", "Modulation freq", units="Hz")
        self.osc_fm_psd_plot.setLabel("left", "Norm. PSD")
        self.osc_fm_psd_plot.addLegend()
        self._register_plot(self.osc_fm_psd_plot, None)
        self.osc_fm_ls_curve = pg.PlotDataItem(name="Lomb-Scargle")
        self.osc_fm_fft_curve = pg.PlotDataItem(name="1D Time FFT")
        self.osc_fm_peak_line = pg.InfiniteLine(angle=90, movable=False)
        self.osc_fm_peak_line.hide()
        self.osc_fm_psd_plot.addItem(self.osc_fm_ls_curve)
        self.osc_fm_psd_plot.addItem(self.osc_fm_fft_curve)
        self.osc_fm_psd_plot.addItem(self.osc_fm_peak_line, ignoreBounds=True)

        self.osc_am_psd_plot = create_plot_widget(psd_split)
        self.osc_am_psd_plot.setMinimumHeight(100)
        self.osc_am_psd_plot.setTitle("AM Modulation Spectrum (Lomb-Scargle & 1D FFT)")
        self.osc_am_psd_plot.setLabel("bottom", "Modulation freq", units="Hz")
        self.osc_am_psd_plot.setLabel("left", "Norm. PSD")
        self.osc_am_psd_plot.addLegend()
        self._register_plot(self.osc_am_psd_plot, None)
        self.osc_am_ls_curve = pg.PlotDataItem(name="Lomb-Scargle")
        self.osc_am_fft_curve = pg.PlotDataItem(name="1D Time FFT")
        self.osc_am_peak_line = pg.InfiniteLine(angle=90, movable=False)
        self.osc_am_peak_line.hide()
        self.osc_am_psd_plot.addItem(self.osc_am_ls_curve)
        self.osc_am_psd_plot.addItem(self.osc_am_fft_curve)
        self.osc_am_psd_plot.addItem(self.osc_am_peak_line, ignoreBounds=True)

        # Bottom: RF vs Modulation Frequency Waterfall
        self.osc_waterfall_plot = create_plot_widget(v_split)
        self.osc_waterfall_plot.setMinimumHeight(150)
        self.osc_waterfall_plot.setTitle("RF vs Modulation Frequency Waterfall")
        self.osc_waterfall_plot.setLabel("bottom", "RF Frequency", units="Hz")
        self.osc_waterfall_plot.setLabel("left", "Modulation freq", units="Hz")
        self.osc_waterfall_plot.getViewBox().setDefaultPadding(0)
        self.osc_waterfall_image = pg.ImageItem()
        self.osc_waterfall_plot.addItem(self.osc_waterfall_image)
        self.osc_waterfall_colorbar = pg.ColorBarItem(interactive=True, orientation="right", label=None)
        self.osc_waterfall_colorbar.setImageItem(
            self.osc_waterfall_image, insert_in=self.osc_waterfall_plot.getPlotItem()
        )
        own_plot_item_menus(self.osc_waterfall_colorbar, self.osc_waterfall_plot)
        self._register_plot(self.osc_waterfall_plot, self.osc_waterfall_colorbar)

        top_split.setStretchFactor(0, 1)
        top_split.setStretchFactor(1, 1)
        v_split.setStretchFactor(0, 3)
        v_split.setStretchFactor(1, 2)
        vbox.addWidget(v_split, 1)
        return page

    def _build_2d_fft_view(self) -> QWidget:
        page = QWidget(self)
        vbox = QVBoxLayout(page)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(6)

        info_bar = QFrame(page)
        info_bar.setObjectName("resultsTelemetryBar")
        info_layout = QHBoxLayout(info_bar)
        info_layout.setContentsMargins(8, 4, 8, 4)
        self.fft2d_info_label = CaptionLabel("Run Analysis to compute 2D Fourier map (Comb delay τ × Modulation f_mod).", info_bar)
        self.fft2d_info_label.setObjectName("resultsTelemetryPrimary")
        self.fft2d_info_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        info_layout.addWidget(self.fft2d_info_label, 1)
        vbox.addWidget(info_bar)

        h_split = QSplitter(Qt.Orientation.Horizontal, page)
        h_split.setObjectName("resultsTabSplitter")
        h_split.setChildrenCollapsible(False)

        self.fft2d_plot = create_plot_widget(h_split)
        self.fft2d_plot.setMinimumHeight(200)
        self.fft2d_plot.setTitle("2D FFT Magnitude (Delay τ × f_mod)")
        self.fft2d_plot.setLabel("bottom", "Modulation freq f_mod", units="Hz")
        self.fft2d_plot.setLabel("left", "Delay τ (1/Δf)", units="s")
        self.fft2d_plot.getViewBox().setDefaultPadding(0)
        self.fft2d_image = pg.ImageItem()
        self.fft2d_plot.addItem(self.fft2d_image)
        self.fft2d_peaks_scatter = pg.ScatterPlotItem(size=10, symbol="o", pxMode=True)
        self.fft2d_peaks_scatter.setZValue(10)
        self.fft2d_plot.addItem(self.fft2d_peaks_scatter)
        self.fft2d_selected_scatter = pg.ScatterPlotItem(size=14, symbol="star", pxMode=True)
        self.fft2d_selected_scatter.setZValue(12)
        self.fft2d_plot.addItem(self.fft2d_selected_scatter)
        self.fft2d_colorbar = pg.ColorBarItem(interactive=True, orientation="right", label=None)
        self.fft2d_colorbar.setImageItem(self.fft2d_image, insert_in=self.fft2d_plot.getPlotItem())
        own_plot_item_menus(self.fft2d_colorbar, self.fft2d_plot)
        self._register_plot(self.fft2d_plot, self.fft2d_colorbar)

        self.fft2d_table = TableWidget(h_split)
        self.fft2d_table.setMinimumWidth(160)
        self.fft2d_table.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        self.fft2d_table.sizeHint = lambda: QSize(420, 260)
        _configure_table(self.fft2d_table, ("#", "Delay τ", "Equiv Δf", "f_mod", "Power"))
        self.fft2d_table.setWordWrap(False)
        self.fft2d_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        self.fft2d_table.itemSelectionChanged.connect(self._on_fft2d_peak_selected)

        h_split.setStretchFactor(0, 3)
        h_split.setStretchFactor(1, 2)
        h_split.setSizes([560, 430])
        vbox.addWidget(h_split, 1)
        return page

    def _build_dynamics_svd_view(self) -> QWidget:
        page = QWidget(self)
        vbox = QVBoxLayout(page)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(6)

        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(8)
        t1, self.dyn_cp_val, self.dyn_cp_sub = _make_kpi_tile(page, "Regime change-points")
        t2, self.dyn_svd1_val, self.dyn_svd1_sub = _make_kpi_tile(page, "SVD Mode 1 variance")
        t3, self.dyn_svd3_val, self.dyn_svd3_sub = _make_kpi_tile(page, "Top-3 SVD variance")
        t4, self.dyn_entropy_val, self.dyn_entropy_sub = _make_kpi_tile(page, "Mean spectral entropy")
        for tile in (t1, t2, t3, t4):
            kpi_row.addWidget(tile, 1)
        vbox.addLayout(kpi_row)

        v_split = QSplitter(Qt.Orientation.Vertical, page)
        v_split.setObjectName("resultsTabSplitter")
        v_split.setChildrenCollapsible(False)

        top_split = QSplitter(Qt.Orientation.Horizontal, v_split)
        top_split.setObjectName("resultsTabSplitter")
        top_split.setChildrenCollapsible(False)

        # Top-left: selectable dynamics curve + change-points
        dyn_host = QWidget(top_split)
        dyn_layout = QVBoxLayout(dyn_host)
        dyn_layout.setContentsMargins(0, 0, 0, 0)
        dyn_layout.setSpacing(4)
        dyn_bar = QHBoxLayout()
        dyn_bar.setContentsMargins(0, 0, 0, 0)
        dyn_bar.setSpacing(6)
        d_lbl = CaptionLabel("Metric:", dyn_host)
        d_lbl.setObjectName("muted")
        self.dynamics_metric_combo = ComboBox(dyn_host)
        self.dynamics_metric_combo.setAccessibleName("Dynamics metric")
        for key, label in (
            ("novelty", "Spectral flux / novelty"),
            ("entropy", "Shannon spectral entropy"),
            ("centroid", "Spectral centroid f_c(t)"),
            ("bandwidth", "Spectral bandwidth σ_f(t)"),
        ):
            self.dynamics_metric_combo.addItem(label, userData=key)
        self.dynamics_metric_combo.currentIndexChanged.connect(lambda _idx: self._redraw_dynamics_metric())
        dyn_bar.addWidget(d_lbl)
        dyn_bar.addWidget(self.dynamics_metric_combo, 1)
        dyn_layout.addLayout(dyn_bar)

        self.dynamics_metric_plot = create_plot_widget(dyn_host)
        self.dynamics_metric_plot.setMinimumHeight(130)
        self.dynamics_metric_plot.setTitle("Non-Stationary Dynamics & Regime Change-Points")
        self.dynamics_metric_plot.setLabel("bottom", "Time", units="s")
        self.dynamics_metric_plot.setLabel("left", "Novelty")
        self._register_plot(self.dynamics_metric_plot, None)
        self.dynamics_metric_curve = pg.PlotDataItem()
        self.dynamics_metric_plot.addItem(self.dynamics_metric_curve)
        dyn_layout.addWidget(self.dynamics_metric_plot, 1)

        # Top-right: SVD temporal amplitudes u_k(t)
        self.svd_time_plot = create_plot_widget(top_split)
        self.svd_time_plot.setMinimumHeight(140)
        self.svd_time_plot.setTitle("SVD Temporal Amplitudes u_k(t)")
        self.svd_time_plot.setLabel("bottom", "Time", units="s")
        self.svd_time_plot.setLabel("left", "Amplitude")
        self.svd_time_plot.addLegend()
        self._register_plot(self.svd_time_plot, None)
        self.svd_time_curves: list[pg.PlotDataItem] = []

        # Bottom row: SVD spectral modes v_k(f) + Explained variance
        bot_split = QSplitter(Qt.Orientation.Horizontal, v_split)
        bot_split.setObjectName("resultsTabSplitter")
        bot_split.setChildrenCollapsible(False)

        self.svd_freq_plot = create_plot_widget(bot_split)
        self.svd_freq_plot.setMinimumHeight(150)
        self.svd_freq_plot.setTitle("Top SVD Spectral Modes v_k(f)")
        self.svd_freq_plot.setLabel("bottom", "Frequency", units="Hz")
        self.svd_freq_plot.setLabel("left", "Loading")
        self.svd_freq_plot.addLegend(colCount=3)
        self._register_plot(self.svd_freq_plot, None)
        self.svd_freq_curves: list[pg.PlotDataItem] = []

        self.svd_variance_plot = create_plot_widget(bot_split)
        self.svd_variance_plot.setMinimumHeight(150)
        self.svd_variance_plot.setTitle("SVD Explained Variance (%)")
        self.svd_variance_plot.setLabel("bottom", "Mode k")
        self.svd_variance_plot.setLabel("left", "Variance", units="%")
        self._register_plot(self.svd_variance_plot, None)
        self.svd_bar_item: pg.BarGraphItem | None = None
        self.svd_cum_curve = pg.PlotDataItem(symbol="o", symbolSize=6)
        self.svd_variance_plot.addItem(self.svd_cum_curve)

        top_split.setStretchFactor(0, 1)
        top_split.setStretchFactor(1, 1)
        bot_split.setStretchFactor(0, 3)
        bot_split.setStretchFactor(1, 2)
        v_split.setStretchFactor(0, 5)
        v_split.setStretchFactor(1, 4)
        v_split.setSizes([310, 240])
        vbox.addWidget(v_split, 1)
        return page

    # ------------------------------------------------------------------
    # Lifecycle, Resize & Theme
    # ------------------------------------------------------------------

    def minimumSizeHint(self) -> QSize:
        return QSize(320, 260)

    def _sync_flow_heights(self) -> None:
        w_ctrl = max(160, self.controls_card.width())
        self.controls_card.setMinimumHeight(self._controls_flow.heightForWidth(w_ctrl))
        w_scrub = max(160, self._scrubber_bar.width())
        self._scrubber_bar.setMinimumHeight(self._scrubber_flow.heightForWidth(w_scrub))

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._sync_flow_heights()
        self.sub_tabs._sync_navigation_mode()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._sync_flow_heights()
        self.sub_tabs._sync_navigation_mode()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() in {
            QEvent.Type.ApplicationPaletteChange,
            QEvent.Type.PaletteChange,
            QEvent.Type.StyleChange,
        }:
            target = "dark" if isDarkTheme() else "light"
            if target != self._theme_name:
                self.apply_theme(target)

    def apply_theme(self, theme: str) -> None:
        normalized = theme.strip().lower()
        if normalized not in {"light", "dark"}:
            normalized = "dark" if isDarkTheme() else "light"
        self._theme_name = normalized
        tokens = tokens_for(normalized)
        palette = plot_theme(tokens)

        if isValid(self.slice_plot):
            self.slice_plot.apply_theme(normalized)

        for plot, cbar in self._all_plot_widgets:
            if not isValid(plot):
                continue
            plot_item = getattr(plot, "plotItem", None)
            if plot_item is None or not isValid(plot_item):
                continue
            apply_scientific_style(plot_item, normalized, color_bar=cbar)

        cursor_pen = pg.mkPen(tokens.danger, width=1.6, style=Qt.PenStyle.DashLine)
        self.frame_cursor_line.setPen(cursor_pen)
        self.param_cursor.setPen(cursor_pen)
        self.param_curve.setPen(pg.mkPen(palette.measurement, width=1.8))

        self.comb_spectrum_curve.setPen(pg.mkPen(palette.measurement, width=1.5))
        self.comb_teeth_scatter.setPen(pg.mkPen(tokens.danger, width=1.4))
        self.comb_teeth_scatter.setBrush(pg.mkBrush(tokens.danger))
        self.comb_cepstrum_avg_curve.setPen(pg.mkPen(palette.measurement, width=1.6))
        self.comb_cepstrum_curve.setPen(pg.mkPen(palette.reference, width=1.2, style=Qt.PenStyle.DashLine))
        self.comb_cepstrum_peak_line.setPen(pg.mkPen(tokens.danger, width=1.4, style=Qt.PenStyle.DashLine))
        self.comb_autocorr_avg_curve.setPen(pg.mkPen(palette.measurement, width=1.6))
        self.comb_autocorr_curve.setPen(pg.mkPen(palette.reference, width=1.2, style=Qt.PenStyle.DashLine))
        self.comb_autocorr_peak_line.setPen(pg.mkPen(tokens.danger, width=1.4, style=Qt.PenStyle.DashLine))

        self.osc_ridge_curve.setPen(pg.mkPen(palette.measurement, width=1.6))
        self.osc_centroid_curve.setPen(pg.mkPen(palette.reference, width=1.3, style=Qt.PenStyle.DashLine))
        self.osc_am_curve.setPen(pg.mkPen(palette.success, width=1.6))
        self.osc_fm_ls_curve.setPen(pg.mkPen(palette.measurement, width=1.6))
        self.osc_fm_fft_curve.setPen(pg.mkPen(palette.reference, width=1.2, style=Qt.PenStyle.DashLine))
        self.osc_fm_peak_line.setPen(pg.mkPen(tokens.danger, width=1.4, style=Qt.PenStyle.DashLine))
        self.osc_am_ls_curve.setPen(pg.mkPen(palette.success, width=1.6))
        self.osc_am_fft_curve.setPen(pg.mkPen(palette.reference, width=1.2, style=Qt.PenStyle.DashLine))
        self.osc_am_peak_line.setPen(pg.mkPen(tokens.danger, width=1.4, style=Qt.PenStyle.DashLine))

        self.fft2d_peaks_scatter.setPen(pg.mkPen(tokens.on_accent, width=1.5))
        self.fft2d_peaks_scatter.setBrush(pg.mkBrush(tokens.danger))
        self.fft2d_selected_scatter.setPen(pg.mkPen(tokens.caution, width=2.0))
        self.fft2d_selected_scatter.setBrush(pg.mkBrush(tokens.caution))

        self.dynamics_metric_curve.setPen(pg.mkPen(palette.measurement, width=1.6))
        self.svd_cum_curve.setPen(pg.mkPen(palette.reference, width=1.6))
        self.svd_cum_curve.setSymbolBrush(pg.mkBrush(palette.reference))
        self.svd_cum_curve.setSymbolPen(pg.mkPen(palette.reference))

        cp_pen = pg.mkPen(tokens.caution, width=1.6, style=Qt.PenStyle.DashLine)
        for line in (
            *self._spectrogram_change_lines,
            *self._dynamics_change_lines,
            *self._svd_time_change_lines,
        ):
            line.setPen(cp_pen)

        mode_colors = (palette.measurement, palette.reference, palette.success, tokens.caution)
        for idx, curve in enumerate(self.svd_time_curves):
            curve.setPen(pg.mkPen(mode_colors[idx % len(mode_colors)], width=1.5))
        for idx, curve in enumerate(self.svd_freq_curves):
            curve.setPen(pg.mkPen(mode_colors[idx % len(mode_colors)], width=1.5))

        if self._session is not None:
            self._redraw_1d_slice()

    def cancel_analysis(self) -> None:
        self._analysis_request_id += 1
        if self._analysis_task is not None:
            self._analysis_task.cancel()
            self._analysis_task = None
        self._analysis_pool.clear()
        self.processing_overlay.clear()

    def shutdown(self, timeout_ms: int = 5_000) -> bool:
        self._play_timer.stop()
        self.cancel_analysis()
        return self._analysis_pool.waitForDone(timeout_ms)

    # ------------------------------------------------------------------
    # Data Loading & Clear
    # ------------------------------------------------------------------

    def clear(self) -> None:
        self._play_timer.stop()
        self.play_button.setText("Play")
        self.play_button.setIcon(FluentIcon.PLAY)
        self.cancel_analysis()
        self._session = None
        self._display = None
        self._selected_frame = 0
        self._roi_f_min_hz = None
        self._roi_f_max_hz = None
        self._roi_t_min_s = None
        self._roi_t_max_s = None
        self._full_f_min_text = None
        self._full_f_max_text = None
        self._full_t_min_spin = None
        self._full_t_max_spin = None
        self._analysis_bundle = None
        self._mean_spectrum_cache = None
        self._max_spectrum_cache = None

        self.roi_error_label.hide()
        self.spectrogram_image.clear()
        self.frame_cursor_line.hide()
        self._clear_change_point_lines()
        self.slice_plot.clear()
        self.param_curve.clear()
        self.param_cursor.hide()
        self.param_panel.hide()
        with QSignalBlocker(self.param_series_combo):
            self.param_series_combo.clear()

        self._clear_analysis_views()
        self.spec_summary_label.setText("Spectrogram (no session loaded)")
        self.spec_hover_label.setText("Click spectrogram to select frame")
        self.frame_position_label.setText("Frame 0 / 0 · t = 0.00 s")
        self.status_label.setText("Select a QuickSave or Continuous Spectrogram file to inspect and analyze.")

        for w in (
            self.reference_mode_combo,
            self.colormap_combo,
            self.f_min_edit,
            self.f_max_edit,
            self.t_min_spin,
            self.t_max_spin,
            self.swap_axes_checkbox,
            self.apply_roi_button,
            self.reset_roi_button,
            self.run_analysis_button,
            self.export_png_button,
            self.export_csv_button,
            self.prev_frame_button,
            self.play_button,
            self.next_frame_button,
            self.frame_slider,
            self.frame_spin,
            self.show_ref_cb,
            self.show_current_cb,
        ):
            w.setEnabled(False)

    def _clear_change_point_lines(self) -> None:
        for plot, lines in (
            (self.spectrogram_plot, self._spectrogram_change_lines),
            (self.dynamics_metric_plot, self._dynamics_change_lines),
            (self.svd_time_plot, self._svd_time_change_lines),
        ):
            for line in lines:
                plot.removeItem(line)
            lines.clear()

    def _clear_analysis_views(self) -> None:
        self._clear_change_point_lines()
        for val_lbl, sub_lbl in (
            (self.comb_spacing_val, self.comb_spacing_sub),
            (self.comb_teeth_val, self.comb_teeth_sub),
            (self.comb_reg_val, self.comb_reg_sub),
            (self.osc_fm_val, self.osc_fm_sub),
            (self.osc_am_val, self.osc_am_sub),
            (self.osc_excursion_val, self.osc_excursion_sub),
            (self.osc_nyquist_val, self.osc_nyquist_sub),
            (self.dyn_cp_val, self.dyn_cp_sub),
            (self.dyn_svd1_val, self.dyn_svd1_sub),
            (self.dyn_svd3_val, self.dyn_svd3_sub),
            (self.dyn_entropy_val, self.dyn_entropy_sub),
        ):
            val_lbl.setText("—")
            sub_lbl.setText("")
        self.comb_spectrum_curve.clear()
        self.comb_teeth_scatter.clear()
        self.comb_cepstrum_avg_curve.clear()
        self.comb_cepstrum_curve.clear()
        self.comb_cepstrum_peak_line.hide()
        self.comb_autocorr_avg_curve.clear()
        self.comb_autocorr_curve.clear()
        self.comb_autocorr_peak_line.hide()
        self.comb_teeth_table.setRowCount(0)

        self.osc_ridge_curve.clear()
        self.osc_centroid_curve.clear()
        self.osc_am_curve.clear()
        self.osc_fm_ls_curve.clear()
        self.osc_fm_fft_curve.clear()
        self.osc_fm_peak_line.hide()
        self.osc_am_ls_curve.clear()
        self.osc_am_fft_curve.clear()
        self.osc_am_peak_line.hide()
        self.osc_waterfall_image.clear()

        self.fft2d_image.clear()
        self.fft2d_peaks_scatter.clear()
        self.fft2d_selected_scatter.clear()
        self.fft2d_table.setRowCount(0)
        self.fft2d_info_label.setText(
            "Run Analysis to compute 2D Fourier map (Comb delay τ × Modulation f_mod)."
        )

        self.dynamics_metric_curve.clear()
        for curve in self.svd_time_curves:
            self.svd_time_plot.removeItem(curve)
        self.svd_time_curves.clear()
        for curve in self.svd_freq_curves:
            self.svd_freq_plot.removeItem(curve)
        self.svd_freq_curves.clear()
        if self.svd_bar_item is not None:
            self.svd_variance_plot.removeItem(self.svd_bar_item)
            self.svd_bar_item = None
        self.svd_cum_curve.clear()
        self.export_csv_button.setEnabled(False)

    def load_session(
        self,
        loaded: LoadedQuickSave | LoadedContinuousSpectrogramLog,
    ) -> None:
        """Load a QuickSave or Continuous Spectrogram session into the viewer."""
        self.clear()
        self._session = loaded
        capture = loaded.capture
        is_quicksave = isinstance(loaded, LoadedQuickSave)

        if capture is None or capture.frame_count == 0:
            self.spec_summary_label.setText("No committed spectrogram frames in this session.")
            self.status_label.setText(
                f"Opened {loaded.path.name}: 0 committed frames (station metadata available in Overview)."
            )
            station = (
                loaded.station
                if is_quicksave
                else (loaded.final_snapshot or loaded.initial_snapshot)
            )
            self.device_state_changed.emit(station.to_dict())
            return

        has_ref = loaded.reference is not None
        ref_matches = False
        if has_ref:
            pair = _extract_reference_arrays(loaded.reference)
            ref_matches = pair is not None and frequency_grids_match(capture.frequencies_hz, pair[0])

        initial_ref_mode = loaded.reference_mode if (has_ref and ref_matches) else "none"
        with QSignalBlocker(self.reference_mode_combo):
            for idx in range(self.reference_mode_combo.count()):
                mode_key = self.reference_mode_combo.itemData(idx)
                self.reference_mode_combo.setItemEnabled(
                    idx, True if mode_key == "none" else (has_ref and ref_matches)
                )
            target_idx = self.reference_mode_combo.findData(initial_ref_mode)
            self.reference_mode_combo.setCurrentIndex(max(0, target_idx))
        self.reference_mode_combo.setEnabled(True)

        initial_swap = bool(loaded.swap_axes) if is_quicksave else False
        with QSignalBlocker(self.swap_axes_checkbox):
            self.swap_axes_checkbox.setChecked(initial_swap)
        self.swap_axes_checkbox.setEnabled(True)

        initial_cmap = "CET-D1" if initial_ref_mode == "subtract_power_signed" else "viridis"
        with QSignalBlocker(self.colormap_combo):
            self.colormap_combo.setCurrentText(initial_cmap)
        self.colormap_combo.setEnabled(True)

        self.show_ref_cb.setEnabled(has_ref and ref_matches)
        self.show_ref_cb.setChecked(False)
        has_current = is_quicksave and loaded.current_trace is not None
        self.show_current_cb.setEnabled(has_current)
        self.show_current_cb.setChecked(False)

        for w in (
            self.f_min_edit,
            self.f_max_edit,
            self.t_min_spin,
            self.t_max_spin,
            self.apply_roi_button,
            self.reset_roi_button,
            self.run_analysis_button,
            self.export_png_button,
        ):
            w.setEnabled(True)

        # Populate continuous parameter timeline selector if available
        if not is_quicksave and loaded.parameter_series:
            with QSignalBlocker(self.param_series_combo):
                self.param_series_combo.clear()
                for key, series in sorted(loaded.parameter_series.items()):
                    label = f"{series.device}: {series.label} ({series.unit})" if series.device else f"{series.label} ({series.unit})"
                    self.param_series_combo.addItem(label, userData=key)
            self.param_panel.show()
        else:
            self.param_panel.hide()

        self._rebuild_display_matrix()
        self._reset_roi_inputs_to_full()

        n_frames = capture.frame_count
        with QSignalBlocker(self.frame_slider):
            self.frame_slider.setRange(0, max(0, n_frames - 1))
            self.frame_slider.setValue(0)
        with QSignalBlocker(self.frame_spin):
            self.frame_spin.setRange(1, max(1, n_frames))
            self.frame_spin.setValue(1)
        multi_frame = n_frames > 1
        self.frame_slider.setEnabled(multi_frame)
        self.frame_spin.setEnabled(multi_frame)
        self.prev_frame_button.setEnabled(multi_frame)
        self.next_frame_button.setEnabled(multi_frame)
        self.play_button.setEnabled(multi_frame)

        self._selected_frame = 0
        self._update_frame_position_label()
        self._redraw_spectrogram()
        self._redraw_1d_slice()
        self._redraw_parameter_timeline()
        self._emit_frame_device_state(0)
        self._sync_flow_heights()

        kind_txt = "QuickSave" if is_quicksave else "Continuous Spectrogram Log"
        self.status_label.setText(
            f"Loaded {kind_txt}: {capture.frame_count:,} frames × {capture.point_count:,} freq bins "
            f"({capture.duration_s:.1f} s). Click Run Analysis for Comb, 1D/2D FFT, Regimes & SVD."
        )
        self.status_changed.emit(self.status_label.text())

    def _rebuild_display_matrix(self) -> None:
        if self._session is None or self._session.capture is None:
            self._display = None
            return
        mode = str(self.reference_mode_combo.currentData() or "none")
        self._display = _compute_display_matrix(
            self._session.capture,
            reference=self._session.reference,
            reference_mode=mode,
        )
        self._mean_spectrum_cache = None
        self._max_spectrum_cache = None

    def _reset_roi_inputs_to_full(self) -> None:
        if self._display is None:
            return
        f0 = float(self._display.frequencies_hz[0])
        f1 = float(self._display.frequencies_hz[-1])
        t0 = float(self._display.timestamps_s[0])
        t1 = float(self._display.timestamps_s[-1])
        self._roi_f_min_hz = f0
        self._roi_f_max_hz = f1
        self._roi_t_min_s = t0
        self._roi_t_max_s = t1
        f0_text = format_quantity_auto(f0, DIMENSION_FREQUENCY, precision=6)
        f1_text = format_quantity_auto(f1, DIMENSION_FREQUENCY, precision=6)
        self._full_f_min_text = f0_text
        self._full_f_max_text = f1_text
        self.f_min_edit.setText(f0_text)
        self.f_max_edit.setText(f1_text)
        # Round outward to 2 decimals for display so spinbox clamping never truncates [t0, t1];
        # untouched full-span values map back to exact float64 [t0, t1] in _parse_and_validate_roi.
        t0_disp = math.floor(t0 * 100.0) / 100.0
        t1_disp = math.ceil(t1 * 100.0) / 100.0
        t_hi_range = max(t1_disp, t0_disp)
        with QSignalBlocker(self.t_min_spin):
            self.t_min_spin.setRange(t0_disp, t_hi_range)
            self.t_min_spin.setValue(t0_disp)
        with QSignalBlocker(self.t_max_spin):
            self.t_max_spin.setRange(t0_disp, t_hi_range)
            self.t_max_spin.setValue(t1_disp)
        self._full_t_min_spin = float(self.t_min_spin.value())
        self._full_t_max_spin = float(self.t_max_spin.value())
        self.roi_error_label.hide()

    # ------------------------------------------------------------------
    # ROI Validation & Controls Handlers
    # ------------------------------------------------------------------

    def _parse_and_validate_roi(self) -> tuple[float, float, float, float] | None:
        if self._display is None:
            return None
        f_min_text = self.f_min_edit.text().strip()
        f_max_text = self.f_max_edit.text().strip()
        try:
            q_min = parse_quantity(f_min_text, DIMENSION_FREQUENCY)
            q_max = parse_quantity(f_max_text, DIMENSION_FREQUENCY)
        except QuantityError as exc:
            self._show_roi_error(f"Invalid frequency ROI: {exc} (example: '200 MHz').")
            return None

        freqs = self._display.frequencies_hz
        f_min_hz = (
            float(freqs[0])
            if self._full_f_min_text is not None and f_min_text == self._full_f_min_text
            else float(q_min.si_value)
        )
        f_max_hz = (
            float(freqs[-1])
            if self._full_f_max_text is not None and f_max_text == self._full_f_max_text
            else float(q_max.si_value)
        )
        if not (f_min_hz < f_max_hz):
            self._show_roi_error(
                f"Frequency ROI min ({f_min_text}) must be strictly less than max ({f_max_text})."
            )
            return None

        f_mask = (freqs >= f_min_hz) & (freqs <= f_max_hz)
        if int(np.count_nonzero(f_mask)) < 2:
            self._show_roi_error(
                f"Frequency ROI contains fewer than 2 points inside "
                f"[{format_quantity_auto(float(freqs[0]), DIMENSION_FREQUENCY, precision=4)}, "
                f"{format_quantity_auto(float(freqs[-1]), DIMENSION_FREQUENCY, precision=4)}]."
            )
            return None

        times = self._display.timestamps_s
        spin_t_min = float(self.t_min_spin.value())
        spin_t_max = float(self.t_max_spin.value())
        t_min_s = (
            float(times[0])
            if self._full_t_min_spin is not None and abs(spin_t_min - self._full_t_min_spin) <= 1e-6
            else spin_t_min
        )
        t_max_s = (
            float(times[-1])
            if self._full_t_max_spin is not None and abs(spin_t_max - self._full_t_max_spin) <= 1e-6
            else spin_t_max
        )
        if times.size > 1 and not (t_min_s < t_max_s):
            self._show_roi_error(
                f"Time ROI min ({t_min_s:.2f} s) must be less than max ({t_max_s:.2f} s)."
            )
            return None
        t_mask = (times >= t_min_s - 1e-9) & (times <= t_max_s + 1e-9)
        if int(np.count_nonzero(t_mask)) < 1:
            self._show_roi_error("Time ROI contains zero spectrogram frames.")
            return None

        self.roi_error_label.hide()
        return f_min_hz, f_max_hz, t_min_s, t_max_s

    def _show_roi_error(self, message: str) -> None:
        self.roi_error_label.setText(message)
        self.roi_error_label.show()

    def apply_roi(self) -> bool:
        """Validate and apply the entered frequency/time ROI to the spectrogram and re-run analysis if active."""
        parsed = self._parse_and_validate_roi()
        if parsed is None:
            return False
        self._roi_f_min_hz, self._roi_f_max_hz, self._roi_t_min_s, self._roi_t_max_s = parsed
        self._redraw_spectrogram()
        self._redraw_1d_slice()
        if self._analysis_bundle is not None:
            self.run_analysis()
        return True

    def reset_roi(self) -> None:
        if self._display is None:
            return
        self._reset_roi_inputs_to_full()
        self._redraw_spectrogram()
        self._redraw_1d_slice()
        if self._analysis_bundle is not None:
            self.run_analysis()

    def _on_reference_mode_changed(self, _index: int) -> None:
        if self._session is None or self._session.capture is None:
            return
        mode = str(self.reference_mode_combo.currentData() or "none")
        if mode == "subtract_power_signed":
            with QSignalBlocker(self.colormap_combo):
                self.colormap_combo.setCurrentText("CET-D1")
        elif self.colormap_combo.currentText() == "CET-D1":
            with QSignalBlocker(self.colormap_combo):
                self.colormap_combo.setCurrentText("viridis")
        self._rebuild_display_matrix()
        self._redraw_spectrogram()
        self._redraw_1d_slice()
        if self._analysis_bundle is not None:
            self.run_analysis()

    def _on_swap_axes_toggled(self, _checked: bool) -> None:
        if self._display is None:
            return
        self._redraw_spectrogram()
        self._sync_spectrogram_change_points()

    def _on_colormap_changed(self, name: str) -> None:
        cmap = _safe_colormap(name)
        self.spectrogram_colorbar.setColorMap(cmap)
        self.osc_waterfall_colorbar.setColorMap(cmap)
        self.fft2d_colorbar.setColorMap(cmap)

    def _on_comb_source_changed(self) -> None:
        if self._analysis_bundle is not None:
            self.run_analysis()

    # ------------------------------------------------------------------
    # Sub-view 1: Spectrogram, Frame Cursor, 1D Slice & Parameter Series
    # ------------------------------------------------------------------

    def _roi_slices(self) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """Return (freqs_roi, times_roi, matrix_roi, frame_indices) within active ROI."""
        assert self._display is not None
        freqs = self._display.frequencies_hz
        times = self._display.timestamps_s
        f_lo = self._roi_f_min_hz if self._roi_f_min_hz is not None else float(freqs[0])
        f_hi = self._roi_f_max_hz if self._roi_f_max_hz is not None else float(freqs[-1])
        t_lo = self._roi_t_min_s if self._roi_t_min_s is not None else float(times[0])
        t_hi = self._roi_t_max_s if self._roi_t_max_s is not None else float(times[-1])
        f_idx = np.flatnonzero((freqs >= f_lo) & (freqs <= f_hi))
        if f_idx.size < 2:
            f_idx = np.arange(freqs.size)
        t_idx = np.flatnonzero((times >= t_lo - 1e-9) & (times <= t_hi + 1e-9))
        if t_idx.size < 1:
            t_idx = np.arange(times.size)
        return (
            freqs[f_idx],
            times[t_idx],
            self._display.matrix[np.ix_(t_idx, f_idx)],
            t_idx,
        )

    def _redraw_spectrogram(self) -> None:
        if self._display is None or self._session is None or self._session.capture is None:
            return
        freqs, times, mat, _frame_indices = self._roi_slices()
        swap = self.swap_axes_checkbox.isChecked()
        dec_mat = _decimate_peak_preserving(
            mat,
            max_cols=_MAX_DISPLAY_FREQ_BINS,
            symmetric=self._display.symmetric,
        )
        disp_mat, t_min, t_max = _resample_time_for_display(
            dec_mat, times, max_rows=_MAX_DISPLAY_TIME_BINS
        )
        f_min, f_max = float(freqs[0]), float(freqs[-1])
        t_label = "Frame" if self._display.use_frame_axis else "Elapsed time"
        t_unit = "" if self._display.use_frame_axis else "s"

        if swap:
            # X = Time, Y = Frequency
            self.spectrogram_image.setImage(disp_mat, autoLevels=False)
            self.spectrogram_image.setRect(QRectF(t_min, f_min, t_max - t_min, f_max - f_min))
            self.spectrogram_plot.setLabel("bottom", t_label, units=t_unit or None)
            self.spectrogram_plot.setLabel("left", "Frequency", units="Hz")
            self.frame_cursor_line.setAngle(90)
        else:
            # X = Frequency, Y = Time
            self.spectrogram_image.setImage(disp_mat.T, autoLevels=False)
            self.spectrogram_image.setRect(QRectF(f_min, t_min, f_max - f_min, t_max - t_min))
            self.spectrogram_plot.setLabel("bottom", "Frequency", units="Hz")
            self.spectrogram_plot.setLabel("left", t_label, units=t_unit or None)
            self.frame_cursor_line.setAngle(0)

        low, high = _robust_levels(
            disp_mat, symmetric=self._display.symmetric, unit=self._display.unit
        )
        short_z_label = (
            "ΔPower"
            if self._display.unit == "dB"
            else ("Residual" if self._display.unit == "W" else "Power")
        )
        self.spectrogram_colorbar.setLabel("right", text=short_z_label, units=self._display.unit)
        self.spectrogram_colorbar.setColorMap(_safe_colormap(self.colormap_combo.currentText()))
        self.spectrogram_colorbar.rounding = max(
            (high - low) / 1000.0, float(np.spacing(max(abs(low), abs(high))))
        )
        self.spectrogram_colorbar.setLevels((low, high))
        self.spectrogram_image.setLevels((low, high))
        apply_scientific_style(
            self.spectrogram_plot.plotItem,
            self._theme_name,
            color_bar=self.spectrogram_colorbar,
        )
        self.spectrogram_plot.autoRange(padding=0)
        self._update_frame_cursor()

        dec_note = (
            f" · display decimated {mat.shape[1]:,}→{dec_mat.shape[1]:,} bins (full-res slice)"
            if dec_mat.shape[1] < mat.shape[1]
            else ""
        )
        self.spec_summary_label.setText(
            f"{mat.shape[0]:,} frames × {mat.shape[1]:,} pts · "
            f"{_format_freq_or_dash(f_min, 4)}–{_format_freq_or_dash(f_max, 4)} · "
            f"{self._display.z_label} [{self._display.unit}]{dec_note}"
        )

    def _update_frame_cursor(self) -> None:
        if self._display is None:
            self.frame_cursor_line.hide()
            self.param_cursor.hide()
            return
        idx = int(np.clip(self._selected_frame, 0, self._display.timestamps_s.size - 1))
        t_val = float(self._display.timestamps_s[idx])
        self.frame_cursor_line.setPos(t_val)
        self.frame_cursor_line.show()
        if self.param_panel.isVisible():
            self.param_cursor.setPos(t_val)
            self.param_cursor.show()

    def _update_frame_position_label(self) -> None:
        if self._display is None or self._session is None or self._session.capture is None:
            self.frame_position_label.setText("Frame 0 / 0 · t = 0.00 s")
            return
        n_frames = self._session.capture.frame_count
        idx = int(np.clip(self._selected_frame, 0, max(0, n_frames - 1)))
        t_val = float(self._display.timestamps_s[idx])
        t_txt = f"fr {idx}" if self._display.use_frame_axis else f"t = {t_val:.2f} s"
        self.frame_position_label.setText(f"Frame {idx + 1} / {n_frames} · {t_txt}")

    def select_frame(self, index: int) -> None:
        if self._display is None or self._session is None or self._session.capture is None:
            return
        n_frames = self._session.capture.frame_count
        clamped = int(np.clip(index, 0, max(0, n_frames - 1)))
        self._selected_frame = clamped
        with QSignalBlocker(self.frame_slider):
            self.frame_slider.setValue(clamped)
        with QSignalBlocker(self.frame_spin):
            self.frame_spin.setValue(clamped + 1)
        self._update_frame_position_label()
        self._update_frame_cursor()
        self._redraw_1d_slice()
        self._emit_frame_device_state(clamped)

    def _emit_frame_device_state(self, frame_index: int) -> None:
        if self._session is None:
            return
        if isinstance(self._session, LoadedQuickSave):
            self.device_state_changed.emit(self._session.station.to_dict())
            return
        snaps = self._session.frame_snapshots
        if snaps and 0 <= frame_index < len(snaps):
            self.device_state_changed.emit(snaps[frame_index].to_dict())
        else:
            fallback = self._session.final_snapshot or self._session.initial_snapshot
            self.device_state_changed.emit(fallback.to_dict())

    def _toggle_playback(self) -> None:
        if self._play_timer.isActive():
            self._play_timer.stop()
            self.play_button.setText("Play")
            self.play_button.setIcon(FluentIcon.PLAY)
        else:
            self._play_timer.start()
            self.play_button.setText("Pause")
            self.play_button.setIcon(FluentIcon.PAUSE)

    def _advance_playback(self) -> None:
        if self._session is None or self._session.capture is None:
            self._play_timer.stop()
            return
        n_frames = self._session.capture.frame_count
        if n_frames <= 1:
            self._play_timer.stop()
            return
        self.select_frame((self._selected_frame + 1) % n_frames)

    def _on_spectrogram_hover(self, event: tuple[object, ...]) -> None:
        if self._display is None:
            return
        pos = event[0]
        vb = self.spectrogram_plot.getViewBox()
        if not vb.sceneBoundingRect().contains(pos):
            return
        pt = vb.mapSceneToView(pos)
        swap = self.swap_axes_checkbox.isChecked()
        f_val = float(pt.y() if swap else pt.x())
        t_val = float(pt.x() if swap else pt.y())
        freqs = self._display.frequencies_hz
        times = self._display.timestamps_s
        if not (freqs[0] <= f_val <= freqs[-1]):
            return
        f_idx = int(np.clip(np.searchsorted(freqs, f_val), 0, freqs.size - 1))
        t_idx = int(np.clip(np.argmin(np.abs(times - t_val)), 0, times.size - 1))
        z_val = float(self._display.matrix[t_idx, f_idx])
        self.spec_hover_label.setText(
            f"f = {_format_freq_or_dash(float(freqs[f_idx]), 5)} · "
            f"Frame {t_idx + 1} (t = {float(times[t_idx]):.2f} s) · "
            f"{z_val:.4g} {self._display.unit}"
        )

    def _on_spectrogram_clicked(self, event: Any) -> None:
        if self._display is None or event.button() != Qt.MouseButton.LeftButton:
            return
        pos = event.scenePos()
        vb = self.spectrogram_plot.getViewBox()
        if not vb.sceneBoundingRect().contains(pos):
            return
        pt = vb.mapSceneToView(pos)
        t_val = float(pt.x() if self.swap_axes_checkbox.isChecked() else pt.y())
        times = self._display.timestamps_s
        frame_idx = int(np.clip(np.argmin(np.abs(times - t_val)), 0, times.size - 1))
        self.select_frame(frame_idx)

    def _on_param_plot_clicked(self, event: Any) -> None:
        if self._display is None or event.button() != Qt.MouseButton.LeftButton:
            return
        pos = event.scenePos()
        vb = self.param_plot.getViewBox()
        if not vb.sceneBoundingRect().contains(pos):
            return
        pt = vb.mapSceneToView(pos)
        times = self._display.timestamps_s
        frame_idx = int(np.clip(np.argmin(np.abs(times - float(pt.x()))), 0, times.size - 1))
        self.select_frame(frame_idx)

    def _time_mean_spectrum(self) -> np.ndarray:
        """Compute full-resolution time mean strictly in linear power (watts) for dBm/dB modes."""
        assert self._session is not None and self._session.capture is not None and self._display is not None
        mode = str(self.reference_mode_combo.currentData() or "none")
        if self._mean_spectrum_cache is not None and self._mean_spectrum_cache[0] == mode:
            return self._mean_spectrum_cache[1]
        capture = self._session.capture
        if mode == "subtract_power_signed" and self._display.reference_applied:
            mean_vec = np.mean(self._display.matrix, axis=0, dtype=np.float64)
        else:
            mean_dbm = linear_power_mean_dbm(capture.powers_dbm)
            if mode == "difference_db" and self._display.reference_applied:
                ref_pair = _extract_reference_arrays(self._session.reference)
                assert ref_pair is not None
                mean_vec = mean_dbm - ref_pair[1]
            else:
                mean_vec = mean_dbm
        self._mean_spectrum_cache = (mode, mean_vec)
        return mean_vec

    def _max_hold_spectrum(self) -> np.ndarray:
        assert self._display is not None
        mode = str(self.reference_mode_combo.currentData() or "none")
        if self._max_spectrum_cache is not None and self._max_spectrum_cache[0] == mode:
            return self._max_spectrum_cache[1]
        max_vec = np.max(self._display.matrix, axis=0)
        self._max_spectrum_cache = (mode, max_vec)
        return max_vec

    def _redraw_1d_slice(self) -> None:
        if self._display is None or self._session is None or self._session.capture is None:
            return
        capture = self._session.capture
        freqs = self._display.frequencies_hz
        tokens = tokens_for(self._theme_name)
        palette = plot_theme(tokens)
        f_lo = self._roi_f_min_hz if self._roi_f_min_hz is not None else float(freqs[0])
        f_hi = self._roi_f_max_hz if self._roi_f_max_hz is not None else float(freqs[-1])
        mask = (freqs >= f_lo) & (freqs <= f_hi)
        if int(np.count_nonzero(mask)) < 2:
            mask = np.ones(freqs.size, dtype=bool)
        freqs_view = freqs[mask]
        idx = int(np.clip(self._selected_frame, 0, capture.frame_count - 1))

        short_y_label = (
            "ΔPower"
            if self._display.unit == "dB"
            else ("Residual" if self._display.unit == "W" else "Power")
        )
        with self.slice_plot.batch_updates():
            self.slice_plot.clear()
            self.slice_plot.set_labels(
                x="Frequency",
                x_unit="Hz",
                y=short_y_label,
                y_unit=self._display.unit,
            )
            t_val = float(self._display.timestamps_s[idx])
            self.slice_plot.set_title(
                f"Full-Resolution Slice · Frame {idx + 1}/{capture.frame_count} (t = {t_val:.2f} s)"
            )
            if self.show_selected_cb.isChecked():
                self.slice_plot.set_trace(
                    "Selected frame",
                    freqs_view,
                    self._display.matrix[idx, mask],
                    primary=True,
                )
            if self.show_mean_cb.isChecked():
                self.slice_plot.set_trace(
                    "Time mean",
                    freqs_view,
                    self._time_mean_spectrum()[mask],
                    color=palette.reference,
                )
            if self.show_max_cb.isChecked():
                self.slice_plot.set_trace(
                    "Max hold",
                    freqs_view,
                    self._max_hold_spectrum()[mask],
                    color=tokens.caution,
                )
            if self.show_ref_cb.isChecked() and self._session.reference is not None:
                ref_pair = _extract_reference_arrays(self._session.reference)
                if ref_pair is not None and frequency_grids_match(freqs, ref_pair[0]):
                    if self._display.unit == "W":
                        ref_y = dbm_to_w(ref_pair[1])[mask]
                    elif self._display.unit == "dB":
                        ref_y = np.zeros_like(freqs_view)
                    else:
                        ref_y = ref_pair[1][mask]
                    self.slice_plot.set_trace(
                        "Stored reference",
                        freqs_view,
                        ref_y,
                        color=tokens.neutral,
                    )
            if (
                self.show_current_cb.isChecked()
                and isinstance(self._session, LoadedQuickSave)
                and self._session.current_trace is not None
            ):
                ct = self._session.current_trace
                ct_f = np.asarray(ct.frequencies_hz, dtype=np.float64)
                ct_p = np.asarray(ct.powers_dbm, dtype=np.float64)
                if frequency_grids_match(freqs, ct_f):
                    mode = str(self.reference_mode_combo.currentData() or "none")
                    ref_pair = _extract_reference_arrays(self._session.reference)
                    if mode == "difference_db" and ref_pair is not None and self._display.reference_applied:
                        ct_y = ct_p - ref_pair[1]
                    elif mode == "subtract_power_signed" and ref_pair is not None and self._display.reference_applied:
                        ct_y = dbm_to_w(ct_p) - dbm_to_w(ref_pair[1])
                    else:
                        ct_y = ct_p
                    self.slice_plot.set_trace(
                        "Current trace",
                        freqs_view,
                        ct_y[mask],
                        color=palette.success,
                    )
        self.slice_plot.auto_range()

    def _redraw_parameter_timeline(self) -> None:
        if not isinstance(self._session, LoadedContinuousSpectrogramLog) or self._display is None:
            return
        key = self.param_series_combo.currentData()
        if not key or key not in self._session.parameter_series:
            self.param_curve.clear()
            return
        series: ContinuousParameterSeries = self._session.parameter_series[key]
        times = self._display.timestamps_s
        values = series.values_si
        n = min(times.size, values.size)
        self.param_curve.setData(times[:n], values[:n], connect="finite")
        self.param_plot.setLabel("left", series.label, units=series.unit or None)
        self.param_plot.setLabel(
            "bottom",
            "Frame" if self._display.use_frame_axis else "Elapsed time",
            units=None if self._display.use_frame_axis else "s",
        )
        apply_scientific_style(self.param_plot.plotItem, self._theme_name)
        self.param_plot.autoRange()
        self._update_frame_cursor()

    # ------------------------------------------------------------------
    # Off-Thread Full Spectrogram Analysis
    # ------------------------------------------------------------------

    def run_analysis(self) -> None:
        """Run 1D/2D FFT, Comb, Lomb-Scargle, Regime Change-Points & SVD off the GUI thread."""
        if self._session is None or self._session.capture is None:
            return
        parsed = self._parse_and_validate_roi()
        if parsed is None:
            return
        f_min_hz, f_max_hz, t_min_s, t_max_s = parsed
        self._roi_f_min_hz, self._roi_f_max_hz, self._roi_t_min_s, self._roi_t_max_s = parsed

        capture = self._session.capture
        ref = self._session.reference
        ref_mode = str(self.reference_mode_combo.currentData() or "none")
        comb_source = str(self.comb_source_combo.currentData() or "mean")
        selected_frame = self._selected_frame

        # Convert ROI bounds cleanly; full-span bounds pass None so exact float64 endpoints are retained
        f0_raw = float(capture.frequencies_hz[0])
        f1_raw = float(capture.frequencies_hz[-1])
        arg_f_min: float | None = None if f_min_hz == f0_raw else f_min_hz
        arg_f_max: float | None = None if f_max_hz == f1_raw else f_max_hz

        t0_raw = float(capture.timestamps_s[0])
        if self._display is not None and not self._display.use_frame_axis:
            raw_t_min: float | None = (
                None if t_min_s == float(self._display.timestamps_s[0]) else (t0_raw + t_min_s)
            )
            raw_t_max: float | None = (
                None if t_max_s == float(self._display.timestamps_s[-1]) else (t0_raw + t_max_s)
            )
        else:
            raw_t_min = None
            raw_t_max = None

        self.cancel_analysis()
        request_id = self._analysis_request_id
        self.run_analysis_button.setEnabled(False)
        self.processing_overlay.begin(
            request_id,
            "Analyzing Spectrogram",
            "Computing frequency comb, 1D/2D FFT, Lomb-Scargle PSD, regime change-points, and SVD modes…",
        )
        task = ResultReadTask(
            request_id,
            self._execute_analysis_worker,
            capture,
            ref,
            ref_mode,
            arg_f_min,
            arg_f_max,
            raw_t_min,
            raw_t_max,
            comb_source,
            selected_frame,
        )
        self._analysis_task = task
        task.signals.loaded.connect(self._on_analysis_loaded)
        task.signals.failed.connect(self._on_analysis_failed)
        task.signals.finished.connect(self._on_analysis_finished)
        self._analysis_pool.start(task)

    @staticmethod
    def _execute_analysis_worker(
        capture: SpectrogramCapture,
        reference: ReferenceSpectrum | TransientReferenceSpectrum | None,
        reference_mode: str,
        f_min_hz: float | None,
        f_max_hz: float | None,
        t_min_s: float | None,
        t_max_s: float | None,
        comb_source: str,
        selected_frame: int,
    ) -> object:
        """Pure-Python off-thread call into ``app.spectrum.spectrogram_analysis``."""
        from app.spectrum.spectrogram_analysis import (
            SpectrogramAnalysisConfig,
            run_full_spectrogram_analysis,
        )

        comb_frame_idx: int | None = None
        if comb_source == "frame":
            if t_min_s is not None and t_max_s is not None:
                in_roi = np.flatnonzero(
                    (capture.timestamps_s >= t_min_s - 1e-9)
                    & (capture.timestamps_s <= t_max_s + 1e-9)
                )
                if in_roi.size > 0:
                    local_pos = int(np.argmin(np.abs(in_roi - selected_frame)))
                    comb_frame_idx = local_pos
            else:
                comb_frame_idx = int(np.clip(selected_frame, 0, max(0, capture.frame_count - 1)))

        config = SpectrogramAnalysisConfig(
            reference_mode=reference_mode,
            f_min_hz=f_min_hz,
            f_max_hz=f_max_hz,
            t_min_s=t_min_s,
            t_max_s=t_max_s,
            comb_spectrum_mode=comb_source,
            comb_frame_index=comb_frame_idx,
        )
        return run_full_spectrogram_analysis(capture, config=config, reference=reference)

    def _on_analysis_finished(self, request_id: int) -> None:
        if request_id != self._analysis_request_id:
            return
        self._analysis_task = None
        self.processing_overlay.finish(request_id)
        if self._session is not None and self._session.capture is not None:
            self.run_analysis_button.setEnabled(True)

    def _on_analysis_failed(self, request_id: int, message: str) -> None:
        if request_id != self._analysis_request_id:
            return
        self.status_label.setText(f"Spectrogram analysis failed: {message}")
        self.status_changed.emit(self.status_label.text())

    def _on_analysis_loaded(self, request_id: int, bundle: object) -> None:
        if request_id != self._analysis_request_id:
            return
        self._analysis_bundle = bundle
        self._render_analysis_bundle(bundle)
        self.export_csv_button.setEnabled(True)
        self.status_label.setText(self._build_analysis_status_summary(bundle))
        self.status_changed.emit(self.status_label.text())
        self.analysis_completed.emit(bundle)

    # ------------------------------------------------------------------
    # Rendering Analysis Results (wired to SpectrogramAnalysisBundle)
    # ------------------------------------------------------------------

    def _render_analysis_bundle(self, bundle: Any) -> None:
        self._render_comb_section(bundle)
        self._render_oscillations_section(bundle)
        self._render_2d_fft_section(bundle)
        self._render_dynamics_svd_section(bundle)
        self._sync_spectrogram_change_points()
        self.apply_theme(self._theme_name)

    def _build_analysis_status_summary(self, bundle: Any) -> str:
        comb = getattr(bundle, "comb", None)
        osc = getattr(bundle, "temporal", None)
        dyn = getattr(bundle, "dynamics", None)
        parts = ["Analysis complete"]
        df = getattr(comb, "estimated_spacing_hz", None)
        if df is not None and math.isfinite(float(df)):
            parts.append(f"Δf = {_format_freq_or_dash(float(df), 4)}")
        f_fm = getattr(osc, "dominant_fm_freq_hz", None)
        if f_fm is not None and math.isfinite(float(f_fm)):
            parts.append(f"f_FM = {_format_freq_or_dash(float(f_fm), 4)}")
        f_am = getattr(osc, "dominant_am_freq_hz", None)
        if f_am is not None and math.isfinite(float(f_am)):
            parts.append(f"f_AM = {_format_freq_or_dash(float(f_am), 4)}")
        cps = getattr(dyn, "change_points_s", ()) if dyn is not None else ()
        parts.append(f"{len(cps)} regime transition(s)")
        return " · ".join(parts)

    def _render_comb_section(self, bundle: Any) -> None:
        comb = getattr(bundle, "comb", None)
        if comb is None:
            return
        unit = getattr(comb, "unit", None) or getattr(bundle, "unit", None) or (
            self._display.unit if self._display else "dBm"
        )
        est_df = getattr(comb, "estimated_spacing_hz", None)
        std_df = getattr(comb, "spacing_std_hz", None)
        reg = getattr(comb, "comb_regularity_score", None)
        teeth_f = np.asarray(getattr(comb, "tooth_frequencies_hz", ()), dtype=np.float64)
        teeth_p = np.asarray(getattr(comb, "tooth_powers", ()), dtype=np.float64)

        self.comb_spacing_val.setText(_format_freq_or_dash(est_df, 4))
        self.comb_spacing_sub.setText(
            f"± {_format_freq_or_dash(std_df, 3)}"
            if std_df is not None and math.isfinite(float(std_df))
            else "No regular comb detected"
        )
        self.comb_teeth_val.setText(f"{teeth_f.size} teeth")
        self.comb_teeth_sub.setText(
            f"{_format_freq_or_dash(float(teeth_f[0]), 4)} – {_format_freq_or_dash(float(teeth_f[-1]), 4)}"
            if teeth_f.size >= 2
            else ("Single peak" if teeth_f.size == 1 else "None above threshold")
        )
        if reg is not None and math.isfinite(float(reg)):
            self.comb_reg_val.setText(f"{float(reg) * 100.0:.1f}%")
            self.comb_reg_sub.setText("Spacing coherence")
        else:
            self.comb_reg_val.setText("—")
            self.comb_reg_sub.setText("")

        freqs = np.asarray(getattr(comb, "frequencies_hz", ()), dtype=np.float64)
        spec = np.asarray(getattr(comb, "spectrum_values", ()), dtype=np.float64)
        if freqs.size and spec.size == freqs.size:
            self.comb_spectrum_curve.setData(freqs, spec)
            self.comb_spectrum_plot.setLabel("left", "Power", units=unit)
            self.comb_spectrum_plot.autoRange()
        if teeth_f.size and teeth_p.size == teeth_f.size:
            self.comb_teeth_scatter.setData(x=teeth_f, y=teeth_p)
        else:
            self.comb_teeth_scatter.clear()

        # Cepstrum / 1D freq FFT (frame-averaged shift-invariant + selected spectrum)
        delays = np.asarray(getattr(comb, "quefrency_s", ()), dtype=np.float64)
        ceps = np.asarray(getattr(comb, "cepstrum_magnitude", ()), dtype=np.float64)
        ceps_avg = np.asarray(getattr(comb, "frame_avg_cepstrum_magnitude", ()), dtype=np.float64)
        if delays.size:
            if ceps_avg.size == delays.size:
                self.comb_cepstrum_avg_curve.setData(delays, ceps_avg)
            else:
                self.comb_cepstrum_avg_curve.clear()
            if ceps.size == delays.size:
                self.comb_cepstrum_curve.setData(delays, ceps)
            else:
                self.comb_cepstrum_curve.clear()
            self.comb_cepstrum_plot.autoRange()

        dom_tau = getattr(comb, "dominant_quefrency_s", None)
        if dom_tau is None and est_df is not None and math.isfinite(float(est_df)) and float(est_df) > 0.0:
            dom_tau = 1.0 / float(est_df)
        if dom_tau is not None and math.isfinite(float(dom_tau)) and float(dom_tau) > 0.0:
            self.comb_cepstrum_peak_line.setPos(float(dom_tau))
            self.comb_cepstrum_peak_line.show()
        else:
            self.comb_cepstrum_peak_line.hide()

        ac_spacing = getattr(comb, "autocorr_spacing_hz", None) or est_df
        if ac_spacing is not None and math.isfinite(float(ac_spacing)) and float(ac_spacing) > 0.0:
            self.comb_autocorr_peak_line.setPos(float(ac_spacing))
            self.comb_autocorr_peak_line.show()
        else:
            self.comb_autocorr_peak_line.hide()

        # Autocorrelation (frame-averaged + selected spectrum)
        lags = np.asarray(getattr(comb, "lag_hz", ()), dtype=np.float64)
        acorr = np.asarray(getattr(comb, "autocorr", ()), dtype=np.float64)
        acorr_avg = np.asarray(getattr(comb, "frame_avg_autocorr", ()), dtype=np.float64)
        if lags.size:
            if acorr_avg.size == lags.size:
                self.comb_autocorr_avg_curve.setData(lags, acorr_avg)
            else:
                self.comb_autocorr_avg_curve.clear()
            if acorr.size == lags.size:
                self.comb_autocorr_curve.setData(lags, acorr)
            else:
                self.comb_autocorr_curve.clear()
            self.comb_autocorr_plot.autoRange()

        # Comb teeth table
        self.comb_teeth_table.setRowCount(teeth_f.size)
        for row in range(teeth_f.size):
            df_prev = "—" if row == 0 else _format_freq_or_dash(float(teeth_f[row] - teeth_f[row - 1]), 4)
            vals = (
                str(row + 1),
                _format_freq_or_dash(float(teeth_f[row]), 6),
                f"{float(teeth_p[row]):.2f} {unit}" if row < teeth_p.size else "—",
                df_prev,
            )
            for col, text in enumerate(vals):
                item = QTableWidgetItem(text)
                item.setTextAlignment(
                    Qt.AlignmentFlag.AlignCenter
                    if col == 0
                    else Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                )
                self.comb_teeth_table.setItem(row, col, item)

    def _render_oscillations_section(self, bundle: Any) -> None:
        osc = getattr(bundle, "temporal", None)
        if osc is None:
            return
        f_fm = getattr(osc, "dominant_fm_freq_hz", None)
        f_am = getattr(osc, "dominant_am_freq_hz", None)
        df_pp = getattr(osc, "ridge_excursion_pp_hz", None)
        fs = getattr(osc, "median_frame_rate_hz", None)
        f_nyq = getattr(osc, "nyquist_hz", None)
        jitter = getattr(osc, "dt_std_s", None)

        self.osc_fm_val.setText(_format_freq_or_dash(f_fm, 4))
        self.osc_fm_sub.setText(
            f"Period T = {_format_time_or_dash(1.0 / float(f_fm), 4)}"
            if f_fm is not None and math.isfinite(float(f_fm)) and float(f_fm) > 0
            else "No dominant FM peak"
        )
        self.osc_am_val.setText(_format_freq_or_dash(f_am, 4))
        self.osc_am_sub.setText(
            f"Period T = {_format_time_or_dash(1.0 / float(f_am), 4)}"
            if f_am is not None and math.isfinite(float(f_am)) and float(f_am) > 0
            else "No dominant AM peak"
        )
        self.osc_excursion_val.setText(_format_freq_or_dash(df_pp, 4))
        self.osc_excursion_sub.setText("Peak-to-peak ridge swing")
        if fs is not None and f_nyq is not None and math.isfinite(float(fs)) and math.isfinite(float(f_nyq)):
            self.osc_nyquist_val.setText(f"{float(fs):.2f} Hz · Nyq {float(f_nyq):.2f} Hz")
        else:
            self.osc_nyquist_val.setText("—")
        self.osc_nyquist_sub.setText(
            f"Timestamp jitter σ = {_format_time_or_dash(jitter, 3)}"
            if jitter is not None and math.isfinite(float(jitter))
            else ""
        )

        times = np.asarray(getattr(osc, "timestamps_s", ()), dtype=np.float64)
        t0_capture = (
            float(self._session.capture.timestamps_s[0])
            if self._session is not None and self._session.capture is not None
            else (float(times[0]) if times.size else 0.0)
        )
        if times.size:
            t_rel = times - t0_capture
            ridge = np.asarray(getattr(osc, "ridge_frequency_hz", ()), dtype=np.float64)
            centroid = np.asarray(getattr(osc, "centroid_frequency_hz", ()), dtype=np.float64)
            band_p = np.asarray(getattr(osc, "band_power", ()), dtype=np.float64)
            band_unit = str(getattr(osc, "band_power_unit", "") or "")
            if ridge.size == t_rel.size:
                self.osc_ridge_curve.setData(t_rel, ridge)
            if centroid.size == t_rel.size:
                self.osc_centroid_curve.setData(t_rel, centroid)
            self.osc_fm_series_plot.autoRange()
            if band_p.size == t_rel.size:
                self.osc_am_curve.setData(t_rel, band_p)
                self.osc_am_series_plot.setLabel("left", "Band power", units=band_unit or None)
                self.osc_am_series_plot.autoRange()

        # Lomb-Scargle & 1D Time FFT PSDs
        ls_f = np.asarray(getattr(osc, "ls_frequencies_hz", ()), dtype=np.float64)
        fft_f = np.asarray(getattr(osc, "fft_frequencies_hz", ()), dtype=np.float64)
        fm_ls = np.asarray(getattr(osc, "fm_ridge_lombscargle_psd", ()), dtype=np.float64)
        fm_fft = np.asarray(getattr(osc, "fm_ridge_fft_amplitude_hz", ()), dtype=np.float64)
        am_ls = np.asarray(getattr(osc, "am_lombscargle_psd", ()), dtype=np.float64)
        am_fft = np.asarray(getattr(osc, "am_fft_amplitude", ()), dtype=np.float64)

        def _norm_psd(arr: np.ndarray) -> np.ndarray:
            if arr.size == 0:
                return arr
            m = float(np.nanmax(arr))
            return arr / m if m > 0 else arr

        if ls_f.size and fm_ls.size == ls_f.size:
            self.osc_fm_ls_curve.setData(ls_f, _norm_psd(fm_ls))
        if fft_f.size and fm_fft.size == fft_f.size:
            self.osc_fm_fft_curve.setData(fft_f, _norm_psd(fm_fft))
        if f_fm is not None and math.isfinite(float(f_fm)) and float(f_fm) > 0:
            self.osc_fm_peak_line.setPos(float(f_fm))
            self.osc_fm_peak_line.show()
        else:
            self.osc_fm_peak_line.hide()
        self.osc_fm_psd_plot.autoRange()

        if ls_f.size and am_ls.size == ls_f.size:
            self.osc_am_ls_curve.setData(ls_f, _norm_psd(am_ls))
        if fft_f.size and am_fft.size == fft_f.size:
            self.osc_am_fft_curve.setData(fft_f, _norm_psd(am_fft))
        if f_am is not None and math.isfinite(float(f_am)) and float(f_am) > 0:
            self.osc_am_peak_line.setPos(float(f_am))
            self.osc_am_peak_line.show()
        else:
            self.osc_am_peak_line.hide()
        self.osc_am_psd_plot.autoRange()

        # RF vs modulation frequency waterfall: shape (F_wf, M_fft) -> ImageItem (X=RF, Y=Mod)
        wf_rf = np.asarray(getattr(osc, "waterfall_rf_frequencies_hz", ()), dtype=np.float64)
        wf_mod = np.asarray(getattr(osc, "waterfall_mod_frequencies_hz", ()), dtype=np.float64)
        wf_mag = np.asarray(getattr(osc, "waterfall_amplitude", ()), dtype=np.float64)
        if wf_mag.ndim == 2 and wf_rf.size >= 2 and wf_mod.size >= 2:
            if wf_mag.shape == (wf_rf.size, wf_mod.size):
                img_data = wf_mag
            elif wf_mag.shape == (wf_mod.size, wf_rf.size):
                img_data = wf_mag.T
            else:
                img_data = None
            if img_data is not None:
                self.osc_waterfall_image.setImage(img_data, autoLevels=False)
                self.osc_waterfall_image.setRect(
                    QRectF(
                        float(wf_rf[0]),
                        float(wf_mod[0]),
                        float(wf_rf[-1] - wf_rf[0]),
                        float(wf_mod[-1] - wf_mod[0]),
                    )
                )
                lo, hi = _robust_levels(img_data, symmetric=False, unit="dB")
                self.osc_waterfall_colorbar.setLabel("right", text="Modulation amp")
                self.osc_waterfall_colorbar.setColorMap(_safe_colormap(self.colormap_combo.currentText()))
                self.osc_waterfall_colorbar.setLevels((lo, hi))
                self.osc_waterfall_image.setLevels((lo, hi))
                self.osc_waterfall_plot.autoRange(padding=0)

    def _render_2d_fft_section(self, bundle: Any) -> None:
        fft2d = getattr(bundle, "fft2d", None)
        if fft2d is None:
            return
        delays = np.asarray(getattr(fft2d, "delay_s", ()), dtype=np.float64)
        mods = np.asarray(getattr(fft2d, "mod_frequencies_hz", ()), dtype=np.float64)
        mag_db = np.asarray(getattr(fft2d, "magnitude_db", ()), dtype=np.float64)
        peaks = tuple(getattr(fft2d, "peaks", ()))

        if mag_db.ndim == 2 and delays.size >= 2 and mods.size >= 2:
            # magnitude_db has shape (M, D) -> X = mod_frequencies_hz, Y = delay_s
            if mag_db.shape == (mods.size, delays.size):
                img_data = mag_db
            elif mag_db.shape == (delays.size, mods.size):
                img_data = mag_db.T
            else:
                img_data = None
            if img_data is not None:
                self.fft2d_image.setImage(img_data, autoLevels=False)
                self.fft2d_image.setRect(
                    QRectF(
                        float(mods[0]),
                        float(delays[0]),
                        float(mods[-1] - mods[0]),
                        float(delays[-1] - delays[0]),
                    )
                )
                lo, hi = _robust_levels(img_data, symmetric=False, unit="dB")
                self.fft2d_colorbar.setLabel("right", text="2D FFT Magnitude", units="dB")
                self.fft2d_colorbar.setColorMap(_safe_colormap(self.colormap_combo.currentText()))
                self.fft2d_colorbar.setLevels((lo, hi))
                self.fft2d_image.setLevels((lo, hi))
                self.fft2d_plot.autoRange(padding=0)

            d_tau = getattr(fft2d, "delay_resolution_s", float(abs(delays[1] - delays[0])))
            d_fmod = getattr(fft2d, "mod_freq_resolution_hz", float(abs(mods[1] - mods[0])))
            rf_used = getattr(fft2d, "rf_bins_used", None)
            rf_from = getattr(fft2d, "rf_downsampled_from", None)
            rf_note = (
                f" · RF {rf_from:,}→{rf_used:,} bins"
                if rf_used and rf_from and rf_from > rf_used
                else ""
            )
            self.fft2d_info_label.setText(
                f"2D FFT grid: {mods.size} × {delays.size} · "
                f"Δf_mod = {_format_freq_or_dash(d_fmod, 3)} · "
                f"Δτ = {_format_time_or_dash(d_tau, 3)}{rf_note} · "
                f"Top {len(peaks)} satellite peak(s)"
            )

        self.fft2d_table.setRowCount(len(peaks))
        px_list: list[float] = []
        py_list: list[float] = []
        for row, pk in enumerate(peaks):
            delay_val = float(getattr(pk, "delay_s", 0.0))
            equiv_df = getattr(pk, "equiv_df_hz", None)
            mod_val = float(getattr(pk, "mod_freq_hz", 0.0))
            pow_db = float(getattr(pk, "power_db", 0.0))
            px_list.append(mod_val)
            py_list.append(delay_val)
            mod_text = (
                f"{mod_val:.3f} Hz"
                if abs(mod_val) < 1000.0
                else _format_freq_or_dash(mod_val, 3)
            )
            cells = (
                str(row + 1),
                _format_time_or_dash(delay_val, 3),
                _format_freq_or_dash(equiv_df, 3),
                mod_text,
                f"{pow_db:.1f} dB",
            )
            for col, text in enumerate(cells):
                item = QTableWidgetItem(text)
                item.setData(Qt.ItemDataRole.UserRole, (mod_val, delay_val))
                item.setTextAlignment(
                    Qt.AlignmentFlag.AlignCenter
                    if col == 0
                    else Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                )
                self.fft2d_table.setItem(row, col, item)
        if px_list:
            self.fft2d_peaks_scatter.setData(x=px_list, y=py_list)
        else:
            self.fft2d_peaks_scatter.clear()
        self.fft2d_selected_scatter.clear()

    def _on_fft2d_peak_selected(self) -> None:
        items = self.fft2d_table.selectedItems()
        if not items:
            self.fft2d_selected_scatter.clear()
            return
        coords = items[0].data(Qt.ItemDataRole.UserRole)
        if isinstance(coords, tuple) and len(coords) == 2:
            self.fft2d_selected_scatter.setData(x=[coords[0]], y=[coords[1]])

    def _render_dynamics_svd_section(self, bundle: Any) -> None:
        dyn = getattr(bundle, "dynamics", None)
        if dyn is None:
            return
        times = np.asarray(getattr(dyn, "timestamps_s", ()), dtype=np.float64)
        t0 = (
            float(self._session.capture.timestamps_s[0])
            if self._session is not None and self._session.capture is not None
            else (float(times[0]) if times.size else 0.0)
        )
        cps = tuple(float(t) for t in getattr(dyn, "change_points_s", ()))
        cps_rel = tuple(t - t0 for t in cps)

        self.dyn_cp_val.setText(f"{len(cps_rel)} transition(s)")
        self.dyn_cp_sub.setText(
            ", ".join(f"{t:.1f} s" for t in cps_rel[:4]) if cps_rel else "Stationary inside ROI"
        )

        var_ratio = np.asarray(getattr(dyn, "explained_variance_ratio", ()), dtype=np.float64)
        if var_ratio.size >= 1:
            self.dyn_svd1_val.setText(f"{float(var_ratio[0]) * 100.0:.1f}%")
            self.dyn_svd1_sub.setText("Dominant spectral mode")
            top3 = float(np.sum(var_ratio[:3])) * 100.0
            self.dyn_svd3_val.setText(f"{top3:.1f}%")
            self.dyn_svd3_sub.setText(f"Across {min(3, var_ratio.size)} mode(s)")
        else:
            self.dyn_svd1_val.setText("—")
            self.dyn_svd3_val.setText("—")

        entropy_bits = np.asarray(getattr(dyn, "spectral_entropy_bits", ()), dtype=np.float64)
        entropy_norm = np.asarray(getattr(dyn, "spectral_entropy", ()), dtype=np.float64)
        if entropy_norm.size:
            bits_note = (
                f" ({float(np.nanmean(entropy_bits)):.2f} bits)"
                if entropy_bits.size
                else ""
            )
            self.dyn_entropy_val.setText(f"{float(np.nanmean(entropy_norm)):.3f}{bits_note}")
            self.dyn_entropy_sub.setText(
                f"Norm. range {float(np.nanmin(entropy_norm)):.2f} – {float(np.nanmax(entropy_norm)):.2f}"
            )
        else:
            self.dyn_entropy_val.setText("—")

        self._redraw_dynamics_metric()

        # SVD temporal trajectories u_k(t)
        for c in self.svd_time_curves:
            self.svd_time_plot.removeItem(c)
        self.svd_time_curves.clear()
        for line in self._svd_time_change_lines:
            self.svd_time_plot.removeItem(line)
        self._svd_time_change_lines.clear()

        mode_amps = np.asarray(getattr(dyn, "mode_amplitudes", ()), dtype=np.float64)
        if mode_amps.ndim == 2 and times.size == mode_amps.shape[1]:
            t_rel = times - t0
            for k in range(min(3, mode_amps.shape[0])):
                pct = f" ({var_ratio[k] * 100.0:.1f}%)" if k < var_ratio.size else ""
                curve = pg.PlotDataItem(t_rel, mode_amps[k], name=f"u_{k + 1}(t){pct}")
                self.svd_time_plot.addItem(curve)
                self.svd_time_curves.append(curve)
            for cp_t in cps_rel:
                line = pg.InfiniteLine(pos=cp_t, angle=90, movable=False)
                self.svd_time_plot.addItem(line, ignoreBounds=True)
                self._svd_time_change_lines.append(line)
            self.svd_time_plot.autoRange()

        # SVD spectral modes v_k(f)
        for c in self.svd_freq_curves:
            self.svd_freq_plot.removeItem(c)
        self.svd_freq_curves.clear()
        mode_specs = np.asarray(getattr(dyn, "mode_spectra", ()), dtype=np.float64)
        freqs = np.asarray(getattr(dyn, "frequencies_hz", ()), dtype=np.float64)
        if mode_specs.ndim == 2 and freqs.size == mode_specs.shape[1]:
            for k in range(min(3, mode_specs.shape[0])):
                curve = pg.PlotDataItem(freqs, mode_specs[k], name=f"v_{k + 1}(f)")
                self.svd_freq_plot.addItem(curve)
                self.svd_freq_curves.append(curve)
            self.svd_freq_plot.autoRange()

        # Explained variance bar + cumulative curve
        if self.svd_bar_item is not None:
            self.svd_variance_plot.removeItem(self.svd_bar_item)
            self.svd_bar_item = None
        if var_ratio.size:
            xs = np.arange(1, var_ratio.size + 1, dtype=np.float64)
            pcts = var_ratio * 100.0
            tokens = tokens_for(self._theme_name)
            self.svd_bar_item = pg.BarGraphItem(
                x=xs,
                height=pcts,
                width=0.6,
                brush=pg.mkBrush(tokens.accent),
                pen=pg.mkPen(tokens.border),
            )
            self.svd_variance_plot.addItem(self.svd_bar_item)
            self.svd_cum_curve.setData(xs, np.cumsum(pcts))
            self.svd_variance_plot.autoRange()

    def _redraw_dynamics_metric(self) -> None:
        if self._analysis_bundle is None:
            return
        dyn = getattr(self._analysis_bundle, "dynamics", None)
        if dyn is None:
            return
        times = np.asarray(getattr(dyn, "timestamps_s", ()), dtype=np.float64)
        if times.size == 0:
            return
        t0 = (
            float(self._session.capture.timestamps_s[0])
            if self._session is not None and self._session.capture is not None
            else float(times[0])
        )
        t_rel = times - t0
        key = str(self.dynamics_metric_combo.currentData() or "novelty")
        mapping = {
            "novelty": (getattr(dyn, "novelty_curve", getattr(dyn, "spectral_flux", ())), "Novelty", ""),
            "entropy": (getattr(dyn, "spectral_entropy_bits", getattr(dyn, "spectral_entropy", ())), "Shannon Entropy", "bits"),
            "centroid": (getattr(dyn, "centroid_frequency_hz", ()), "Spectral Centroid", "Hz"),
            "bandwidth": (getattr(dyn, "bandwidth_hz", ()), "Spectral Bandwidth", "Hz"),
        }
        arr_raw, y_lbl, y_unit = mapping.get(key, mapping["novelty"])
        arr = np.asarray(arr_raw, dtype=np.float64)
        if arr.size == t_rel.size:
            self.dynamics_metric_curve.setData(t_rel, arr)
            self.dynamics_metric_plot.setLabel("left", y_lbl, units=y_unit or None)
            apply_scientific_style(self.dynamics_metric_plot.plotItem, self._theme_name)
            self.dynamics_metric_plot.autoRange()

        for line in self._dynamics_change_lines:
            self.dynamics_metric_plot.removeItem(line)
        self._dynamics_change_lines.clear()
        cps = tuple(float(t) - t0 for t in getattr(dyn, "change_points_s", ()))
        cp_pen = pg.mkPen(tokens_for(self._theme_name).caution, width=1.6, style=Qt.PenStyle.DashLine)
        for cp_t in cps:
            line = pg.InfiniteLine(pos=cp_t, angle=90, movable=False, pen=cp_pen)
            self.dynamics_metric_plot.addItem(line, ignoreBounds=True)
            self._dynamics_change_lines.append(line)

    def _sync_spectrogram_change_points(self) -> None:
        for line in self._spectrogram_change_lines:
            self.spectrogram_plot.removeItem(line)
        self._spectrogram_change_lines.clear()
        if self._analysis_bundle is None or self._display is None or self._session is None or self._session.capture is None:
            return
        dyn = getattr(self._analysis_bundle, "dynamics", None)
        if dyn is None:
            return
        t0 = float(self._session.capture.timestamps_s[0])
        cps_raw = tuple(float(t) for t in getattr(dyn, "change_points_s", ()))
        if not cps_raw:
            return
        angle = 90 if self.swap_axes_checkbox.isChecked() else 0
        cp_pen = pg.mkPen(tokens_for(self._theme_name).caution, width=1.8, style=Qt.PenStyle.DashLine)
        for cp_t in cps_raw:
            rel_t = cp_t - t0 if not self._display.use_frame_axis else cp_t
            line = pg.InfiniteLine(pos=rel_t, angle=angle, movable=False, pen=cp_pen)
            line.setZValue(11)
            self.spectrogram_plot.addItem(line, ignoreBounds=True)
            self._spectrogram_change_lines.append(line)

    # ------------------------------------------------------------------
    # Export PNG & Analysis CSV
    # ------------------------------------------------------------------

    def _prompt_export_png(self) -> None:
        if self._session is None:
            return
        default = self._session.path.with_name(f"{self._session.path.stem}_analysis.png")
        path, _ = QFileDialog.getSaveFileName(
            self, "Export Spectrogram View PNG", str(default), "PNG Image (*.png)"
        )
        if not path:
            return
        target = Path(path)
        if target.suffix.lower() != ".png":
            target = target.with_suffix(".png")
        try:
            self.export_png(target)
        except (OSError, ValueError, RuntimeError) as exc:
            self.status_label.setText(f"PNG export failed: {exc}")
        else:
            self.status_label.setText(f"Exported PNG: {target}")
        self.status_changed.emit(self.status_label.text())

    def export_png(self, destination: str | Path) -> Path:
        """Render the currently visible sub-tab cleanly to a PNG file."""
        target = Path(destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        widget = self.sub_tabs.currentWidget() or self
        pixmap = widget.grab()
        if pixmap.isNull() or not pixmap.save(str(target), "PNG"):
            raise OSError(f"Failed to save PNG screenshot to {target}.")
        return target

    def _prompt_export_csv(self) -> None:
        if self._session is None or self._analysis_bundle is None:
            return
        default = self._session.path.with_name(f"{self._session.path.stem}_analysis.csv")
        path, _ = QFileDialog.getSaveFileName(
            self, "Export Spectrogram Analysis CSV", str(default), "CSV (*.csv)"
        )
        if not path:
            return
        target = Path(path)
        if target.suffix.lower() != ".csv":
            target = target.with_suffix(".csv")
        try:
            self.export_analysis_csv(target)
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            self.status_label.setText(f"CSV export failed: {exc}")
        else:
            self.status_label.setText(f"Exported analysis CSV: {target}")
        self.status_changed.emit(self.status_label.text())

    def export_analysis_csv(self, destination: str | Path) -> Path:
        """Export summary metrics, comb teeth, 2D FFT peaks, and dynamics to CSV."""
        if self._analysis_bundle is None:
            raise ValueError("Run Analysis before exporting analysis CSV.")
        target = Path(destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        # Prefer analyzer's built-in CSV export helper if available
        try:
            from app.spectrum import spectrogram_analysis as sa

            helper = getattr(sa, "export_analysis_summary_csv", None) or getattr(
                sa, "export_spectrogram_analysis_csv", None
            )
            if callable(helper):
                helper(self._analysis_bundle, target)
                return target
        except ImportError:
            pass

        bundle = self._analysis_bundle
        comb = getattr(bundle, "comb", None)
        osc = getattr(bundle, "temporal", None) or getattr(bundle, "oscillations", None)
        fft2d = getattr(bundle, "fft2d", None) or getattr(bundle, "fft_2d", None)
        dyn = getattr(bundle, "dynamics", None)
        with target.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["section", "metric", "value", "unit"])
            if comb is not None:
                writer.writerow(["comb", "estimated_spacing_hz", getattr(comb, "estimated_spacing_hz", ""), "Hz"])
                writer.writerow(["comb", "spacing_std_hz", getattr(comb, "spacing_std_hz", ""), "Hz"])
                writer.writerow(["comb", "comb_regularity_score", getattr(comb, "comb_regularity_score", ""), "ratio"])
                teeth_f = getattr(comb, "tooth_frequencies_hz", ())
                teeth_p = getattr(comb, "tooth_powers", ())
                for idx, freq in enumerate(teeth_f):
                    pwr = teeth_p[idx] if idx < len(teeth_p) else ""
                    writer.writerow(["comb_tooth", f"tooth_{idx + 1}_freq_hz", float(freq), "Hz"])
                    writer.writerow(["comb_tooth", f"tooth_{idx + 1}_power", pwr, self._display.unit if self._display else ""])
            if osc is not None:
                writer.writerow(["temporal", "dominant_fm_hz", getattr(osc, "dominant_fm_hz", ""), "Hz"])
                writer.writerow(["temporal", "dominant_am_hz", getattr(osc, "dominant_am_hz", ""), "Hz"])
                writer.writerow(["temporal", "fm_excursion_pp_hz", getattr(osc, "fm_excursion_pp_hz", getattr(osc, "excursion_pp_hz", "")), "Hz"])
                writer.writerow(["temporal", "nyquist_hz", getattr(osc, "nyquist_hz", ""), "Hz"])
            if fft2d is not None:
                for idx, pk in enumerate(getattr(fft2d, "peaks", getattr(fft2d, "satellite_peaks", ())), start=1):
                    writer.writerow(["fft2d_peak", f"peak_{idx}_delay_s", getattr(pk, "delay_s", ""), "s"])
                    writer.writerow(["fft2d_peak", f"peak_{idx}_equiv_df_hz", getattr(pk, "equiv_df_hz", ""), "Hz"])
                    writer.writerow(["fft2d_peak", f"peak_{idx}_mod_freq_hz", getattr(pk, "mod_freq_hz", ""), "Hz"])
                    writer.writerow(["fft2d_peak", f"peak_{idx}_power_db", getattr(pk, "power_db", ""), "dB"])
            if dyn is not None:
                for idx, cp in enumerate(getattr(dyn, "change_points_s", ()), start=1):
                    writer.writerow(["regime", f"change_point_{idx}_s", float(cp), "s"])
                for idx, vr in enumerate(getattr(dyn, "explained_variance_ratio", ()), start=1):
                    writer.writerow(["svd", f"mode_{idx}_variance_ratio", float(vr), "ratio"])
        return target
