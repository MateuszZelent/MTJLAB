"""Dual graphical Rigol / MTJ voltmeters and synced model monitor for RigolPage.

Read-only advisory display using the documented fixed 50 ohm Rigol source model
or a measured Keithley I-V curve synced from Load Calculator. Never dispatches
VISA commands, never alters safety limits, and never emits live-setpoint updates.
"""

from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    CaptionLabel,
    CardWidget,
    FluentIcon,
    PushButton,
    StrongBodyLabel,
    isDarkTheme,
)

from app.domain.errors import SafetyViolation
from app.domain.quantities import (
    DIMENSION_CURRENT,
    DIMENSION_VOLTAGE,
    format_quantity_auto,
)
from app.safety.rigol_current import _open_circuit_voltage
from app.ui.common import line_edit
from app.ui.design_system.tokens import ThemeTokens, tokens_for

_NICE_STEPS: tuple[float, ...] = (1.0, 2.0, 2.5, 5.0)
_SOURCE_OHM: float = 50.0


def _active_theme_name(explicit_theme: str | None) -> str:
    if explicit_theme in {"light", "dark"}:
        return explicit_theme
    app = QApplication.instance()
    if app is not None:
        applied = app.property("stationAppliedTheme")
        if isinstance(applied, str) and applied.lower() in {"light", "dark"}:
            return applied.lower()
    return "dark" if isDarkTheme() else "light"


def nice_meter_scale_v(peak_v: float, *, limit_v: float | None = None) -> float:
    """Choose a bipolar full-scale voltage, anchoring to known bounds when available."""
    peak = abs(peak_v) if math.isfinite(peak_v) else 0.0
    valid_limit = limit_v is not None and math.isfinite(limit_v) and limit_v > 0.0
    if valid_limit:
        assert limit_v is not None
        if peak <= limit_v * (1.0 + 1e-9):
            return float(limit_v)
    if peak <= 1e-9:
        return 1.0
    target = max(peak * 1.12, 1e-4)
    exponent = math.floor(math.log10(target))
    base = 10.0**exponent
    for step in _NICE_STEPS:
        candidate = step * base
        if candidate >= target - 1e-12:
            return candidate
    return 10.0 * base


def _format_signed_voltage(value_v: float, *, precision: int = 3) -> str:
    if not math.isfinite(value_v):
        return "—"
    if abs(value_v) < 1e-12:
        return "0 V"
    formatted = format_quantity_auto(value_v, DIMENSION_VOLTAGE, precision=precision)
    if value_v > 0 and not formatted.startswith("+"):
        return f"+{formatted}"
    return formatted


def _format_scale_tick(value_v: float) -> str:
    if abs(value_v) < 1e-12:
        return "0"
    formatted = format_quantity_auto(value_v, DIMENSION_VOLTAGE, precision=3)
    if value_v > 0 and not formatted.startswith("+"):
        return f"+{formatted}"
    return formatted


class AnalogVoltmeterGauge(QWidget):
    """Compact semicircular bipolar laboratory voltmeter (-scale .. 0 .. +scale)."""

    def __init__(
        self,
        title: str,
        *,
        accent_role: str = "accent",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._title = title
        self._accent_role = accent_role  # "accent" (Rigol) | "success" (MTJ)
        self._theme: str | None = None
        self._active = False
        self._scale_v = 1.0
        self._low_v = 0.0
        self._high_v = 0.0
        self._band_low_v: float | None = None
        self._band_high_v: float | None = None
        self._limit_min_v: float | None = None
        self._limit_max_v: float | None = None
        self._severity = "normal"  # "normal" | "caution" | "danger"
        self._readout_text = "—"
        self._subtitle_text = ""

        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(144)
        self.setAccessibleName(title)

    def minimumSizeHint(self) -> QSize:
        return QSize(136, 144)

    def sizeHint(self) -> QSize:
        return QSize(205, 144)

    @property
    def active(self) -> bool:
        return self._active

    @property
    def scale_v(self) -> float:
        return self._scale_v

    @property
    def low_v(self) -> float:
        return self._low_v

    @property
    def high_v(self) -> float:
        return self._high_v

    @property
    def band_range_v(self) -> tuple[float, float] | None:
        if self._band_low_v is None or self._band_high_v is None:
            return None
        return (self._band_low_v, self._band_high_v)

    @property
    def severity(self) -> str:
        return self._severity

    @property
    def readout_text(self) -> str:
        return self._readout_text

    @property
    def subtitle_text(self) -> str:
        return self._subtitle_text

    def apply_theme(self, theme: str) -> None:
        self._theme = theme.strip().lower()
        self.update()

    def _set_limit_bounds(
        self,
        *,
        limit_v: float | None,
        limit_min_v: float | None,
        limit_max_v: float | None,
    ) -> None:
        if (
            limit_min_v is not None
            and limit_max_v is not None
            and math.isfinite(limit_min_v)
            and math.isfinite(limit_max_v)
            and limit_min_v < limit_max_v
        ):
            self._limit_min_v = float(limit_min_v)
            self._limit_max_v = float(limit_max_v)
        elif limit_v is not None and math.isfinite(limit_v) and limit_v > 0.0:
            self._limit_min_v = -float(limit_v)
            self._limit_max_v = float(limit_v)
        else:
            self._limit_min_v = None
            self._limit_max_v = None

    def set_reading(
        self,
        *,
        low_v: float,
        high_v: float,
        scale_v: float,
        subtitle: str = "",
        band_low_v: float | None = None,
        band_high_v: float | None = None,
        limit_v: float | None = None,
        limit_min_v: float | None = None,
        limit_max_v: float | None = None,
        severity: str = "normal",
    ) -> None:
        self._active = True
        self._low_v = min(low_v, high_v)
        self._high_v = max(low_v, high_v)
        self._scale_v = max(abs(scale_v), 1e-6)
        self._band_low_v = band_low_v
        self._band_high_v = band_high_v
        self._set_limit_bounds(limit_v=limit_v, limit_min_v=limit_min_v, limit_max_v=limit_max_v)
        self._severity = severity
        self._subtitle_text = subtitle
        if math.isclose(self._low_v, self._high_v, rel_tol=1e-9, abs_tol=1e-12):
            self._readout_text = _format_signed_voltage(self._high_v, precision=4)
        else:
            self._readout_text = (
                f"{_format_signed_voltage(self._low_v, precision=3)} … "
                f"{_format_signed_voltage(self._high_v, precision=3)}"
            )
        self.setToolTip(f"{self._title}: {self._readout_text}" + (f"\n{subtitle}" if subtitle else ""))
        self.update()

    def set_standby(
        self,
        subtitle: str,
        *,
        scale_v: float | None = None,
        limit_v: float | None = None,
        limit_min_v: float | None = None,
        limit_max_v: float | None = None,
    ) -> None:
        self._active = False
        self._low_v = 0.0
        self._high_v = 0.0
        self._band_low_v = None
        self._band_high_v = None
        if scale_v is not None and math.isfinite(scale_v) and scale_v > 0:
            self._scale_v = scale_v
        self._set_limit_bounds(limit_v=limit_v, limit_min_v=limit_min_v, limit_max_v=limit_max_v)
        self._severity = "normal"
        self._readout_text = "—"
        self._subtitle_text = subtitle
        self.setToolTip(f"{self._title}: {subtitle}")
        self.update()

    def _tokens(self) -> ThemeTokens:
        return tokens_for(_active_theme_name(self._theme))

    def _angle_deg(self, value_v: float) -> float:
        frac = max(-1.0, min(1.0, value_v / self._scale_v))
        return 90.0 - frac * 90.0

    def _active_color(self, tokens: ThemeTokens) -> QColor:
        if not self._active:
            return QColor(tokens.neutral)
        if self._severity == "danger":
            return QColor(tokens.danger)
        if self._severity == "caution":
            return QColor(tokens.caution)
        if self._accent_role == "success":
            return QColor(tokens.success)
        return QColor(tokens.accent)

    def paintEvent(self, _event) -> None:
        tokens = self._tokens()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        w = float(self.width())
        h = float(self.height())
        if w < 60 or h < 80:
            return

        # Subtle instrument bezel surface using project tokens.
        card_rect = QRectF(0.5, 0.5, w - 1.0, h - 1.0)
        painter.setPen(QPen(QColor(tokens.border), 1.0))
        painter.setBrush(QColor(tokens.surface))
        painter.drawRoundedRect(card_rect, 8.0, 8.0)

        # Meter title (top centered).
        title_font = QFont(self.font())
        title_font.setPointSizeF(8.5)
        title_font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(title_font)
        painter.setPen(QColor(tokens.text_muted))
        title_metrics = QFontMetrics(title_font)
        title_elided = title_metrics.elidedText(self._title, Qt.TextElideMode.ElideRight, int(w - 16))
        painter.drawText(
            QRectF(8.0, 4.0, w - 16.0, 14.0),
            Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter,
            title_elided,
        )

        # Semicircle dial geometry: 180 deg (left, -scale) -> 90 deg (top, 0) -> 0 deg (right, +scale).
        top_space = 34.0
        bottom_space = 56.0
        radius = max(24.0, min((w - 28.0) * 0.44, (h - top_space - bottom_space) * 0.96))
        cx = w / 2.0
        cy = top_space + radius + 1.0
        arc_rect = QRectF(cx - radius, cy - radius, radius * 2.0, radius * 2.0)
        track_width = 7.0

        # Background bezel arc track.
        track_color = QColor(tokens.surface_raised)
        if not self._active:
            track_color.setAlpha(180)
        track_pen = QPen(track_color, track_width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap)
        painter.setPen(track_pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawArc(arc_rect, 0, 180 * 16)

        # Subtle inner hair-ring for instrument precision feel.
        inner_ring = QColor(tokens.border)
        inner_ring.setAlpha(110)
        painter.setPen(QPen(inner_ring, 0.9))
        inner_r = radius - track_width * 0.65
        painter.drawArc(QRectF(cx - inner_r, cy - inner_r, inner_r * 2.0, inner_r * 2.0), 0, 180 * 16)

        # Optional R-uncertainty band halo (outer arc on MTJ meter when R_min/R_max set).
        active_color = self._active_color(tokens)
        if self._active and self._band_low_v is not None and self._band_high_v is not None:
            b_lo = min(self._band_low_v, self._band_high_v)
            b_hi = max(self._band_low_v, self._band_high_v)
            if not math.isclose(b_lo, b_hi, rel_tol=1e-6, abs_tol=1e-9):
                band_color = QColor(active_color)
                band_color.setAlpha(75)
                a_low = self._angle_deg(b_lo)
                a_high = self._angle_deg(b_hi)
                band_r = radius + 0.5
                band_rect = QRectF(cx - band_r, cy - band_r, band_r * 2.0, band_r * 2.0)
                painter.setPen(
                    QPen(band_color, track_width + 3.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap)
                )
                painter.drawArc(
                    band_rect,
                    round(a_high * 16),
                    round((a_low - a_high) * 16),
                )

        # Active voltage arc (DC from 0 to V, or AC/Pulse span from Low to High).
        is_dc = math.isclose(self._low_v, self._high_v, rel_tol=1e-9, abs_tol=1e-12)
        if self._active:
            if is_dc:
                angle = self._angle_deg(self._high_v)
                span = angle - 90.0
                if abs(span) >= 0.4:
                    painter.setPen(
                        QPen(active_color, track_width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap)
                    )
                    painter.drawArc(arc_rect, round(90.0 * 16), round(span * 16))
            else:
                a_low = self._angle_deg(self._low_v)
                a_high = self._angle_deg(self._high_v)
                span_color = QColor(active_color)
                span_color.setAlpha(185)
                painter.setPen(
                    QPen(span_color, track_width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap)
                )
                painter.drawArc(
                    arc_rect,
                    round(a_high * 16),
                    round((a_low - a_high) * 16),
                )
                # Crisp end-caps at Low and High excursions.
                cap_pen = QPen(active_color, 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
                painter.setPen(cap_pen)
                for bound_angle in (a_low, a_high):
                    rad = math.radians(bound_angle)
                    p0 = QPointF(cx + (radius - 5.5) * math.cos(rad), cy - (radius - 5.5) * math.sin(rad))
                    p1 = QPointF(cx + (radius + 5.0) * math.cos(rad), cy - (radius + 5.0) * math.sin(rad))
                    painter.drawLine(p0, p1)

        # Major and minor dial ticks (-100%, -75%, -50%, -25%, 0%, +25%, +50%, +75%, +100%).
        for step_idx in range(-4, 5):
            frac = step_idx * 0.25
            angle_rad = math.radians(90.0 - frac * 90.0)
            is_major = step_idx in {-4, -2, 0, 2, 4}
            t_in = radius - (6.5 if is_major else 4.5)
            t_out = radius + (4.5 if is_major else 2.5)
            tick_col = QColor(tokens.text_muted if is_major else tokens.border)
            if not self._active:
                tick_col.setAlpha(130)
            painter.setPen(QPen(tick_col, 1.3 if is_major else 0.9))
            painter.drawLine(
                QPointF(cx + t_in * math.cos(angle_rad), cy - t_in * math.sin(angle_rad)),
                QPointF(cx + t_out * math.cos(angle_rad), cy - t_out * math.sin(angle_rad)),
            )

        # Known bound tick markers (Rigol channel limit or MTJ min/max bounds).
        if self._limit_min_v is not None and self._limit_max_v is not None:
            lim_col = QColor(tokens.danger if self._severity == "danger" else tokens.caution)
            lim_col.setAlpha(215 if self._active else 120)
            painter.setPen(QPen(lim_col, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            for bound_val in (self._limit_min_v, self._limit_max_v):
                if abs(bound_val) <= self._scale_v * 1.001:
                    rad = math.radians(self._angle_deg(bound_val))
                    painter.drawLine(
                        QPointF(cx + (radius - 4.5) * math.cos(rad), cy - (radius - 4.5) * math.sin(rad)),
                        QPointF(cx + (radius + 5.5) * math.cos(rad), cy - (radius + 5.5) * math.sin(rad)),
                    )

        # Scale labels: "0" above 12 o'clock, "-scale" and "+scale" below the horizon ends.
        tick_font = QFont(self.font())
        tick_font.setPointSizeF(7.5)
        painter.setFont(tick_font)
        tick_text_col = QColor(tokens.text_muted)
        if not self._active:
            tick_text_col.setAlpha(150)
        painter.setPen(tick_text_col)
        painter.drawText(
            QRectF(cx - 18.0, 17.0, 36.0, 11.0),
            Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter,
            "0",
        )
        end_y = cy + 2.0
        painter.drawText(
            QRectF(6.0, end_y, cx - 10.0, 12.0),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            _format_scale_tick(-self._scale_v),
        )
        painter.drawText(
            QRectF(cx + 4.0, end_y, w - cx - 10.0, 12.0),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            _format_scale_tick(self._scale_v),
        )

        # Tapered needle pointer (DC value, AC dominant peak, or parked at 0 in standby).
        if self._active:
            needle_v = (
                self._high_v
                if is_dc or abs(self._high_v) >= abs(self._low_v)
                else self._low_v
            )
            needle_angle = self._angle_deg(needle_v)
            needle_color = QColor(active_color)
        else:
            needle_angle = 90.0
            needle_color = QColor(tokens.border)

        n_rad = math.radians(needle_angle)
        p_rad = n_rad + math.pi / 2.0
        tip_r = radius - 2.0
        base_half = 2.4
        tip = QPointF(cx + tip_r * math.cos(n_rad), cy - tip_r * math.sin(n_rad))
        left_b = QPointF(cx + base_half * math.cos(p_rad), cy - base_half * math.sin(p_rad))
        right_b = QPointF(cx - base_half * math.cos(p_rad), cy + base_half * math.sin(p_rad))

        needle_path = QPainterPath()
        needle_path.moveTo(tip)
        needle_path.lineTo(left_b)
        needle_path.lineTo(right_b)
        needle_path.closeSubpath()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(needle_color)
        painter.drawPath(needle_path)

        # Center pivot cap.
        painter.setBrush(QColor(tokens.surface_raised))
        painter.setPen(QPen(needle_color, 1.6))
        painter.drawEllipse(QPointF(cx, cy), 4.2, 4.2)

        # Primary digital voltage readout below scale horizon.
        readout_font = QFont(self.font())
        readout_font.setPointSizeF(11.0 if is_dc or not self._active else 9.5)
        readout_font.setWeight(QFont.Weight.Bold)
        readout_metrics = QFontMetrics(readout_font)
        max_text_w = int(w - 14)
        if readout_metrics.horizontalAdvance(self._readout_text) > max_text_w:
            readout_font.setPointSizeF(8.5)
            readout_metrics = QFontMetrics(readout_font)
        painter.setFont(readout_font)
        if not self._active:
            readout_color = QColor(tokens.text_muted)
        elif self._severity in {"caution", "danger"}:
            readout_color = QColor(active_color)
        else:
            readout_color = QColor(tokens.text_primary)
        painter.setPen(readout_color)
        readout_elided = readout_metrics.elidedText(
            self._readout_text, Qt.TextElideMode.ElideRight, max_text_w
        )
        readout_y = cy + 15.0
        painter.drawText(
            QRectF(7.0, readout_y, w - 14.0, 19.0),
            Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter,
            readout_elided,
        )

        # Sub-caption line at bottom.
        sub_font = QFont(self.font())
        sub_font.setPointSizeF(8.0)
        painter.setFont(sub_font)
        sub_metrics = QFontMetrics(sub_font)
        sub_elided = sub_metrics.elidedText(self._subtitle_text, Qt.TextElideMode.ElideRight, max_text_w)
        painter.setPen(QColor(tokens.text_muted))
        painter.drawText(
            QRectF(7.0, readout_y + 18.0, w - 14.0, 15.0),
            Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter,
            sub_elided,
        )


class RigolMtjVoltageMetersCard(CardWidget):
    """Side-by-side Rigol V_set and estimated MTJ voltmeters synced with Load Calculator."""

    resistance_edited = Signal(str)
    calculator_requested = Signal()
    unlink_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("rigolVoltageMetersCard")
        self.setMinimumWidth(0)
        self._theme: str | None = None
        self._linked_curve_label: str | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(6)

        # Header row: title, live load/ratio summary, full calculator shortcut.
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(8)
        self.title_label = StrongBodyLabel("Rigol / MTJ voltage monitor", self)
        self.title_label.setObjectName("sectionTitle")
        self.ratio_badge = CaptionLabel("Read-only 50 Ω model", self)
        self.ratio_badge.setObjectName("muted")
        self.ratio_badge.setMinimumWidth(0)
        self.open_calculator_button = PushButton(FluentIcon.UNIT, "Calculator", self)
        self.open_calculator_button.setToolTip(
            "Configure the active MTJ sweep / Fixed R model and bounds in Load Calculator."
        )
        self.open_calculator_button.clicked.connect(self.calculator_requested)
        header.addWidget(self.title_label)
        header.addWidget(self.ratio_badge, 1)
        header.addWidget(self.open_calculator_button)
        layout.addLayout(header)

        # Dual graphical voltmeters with automatic known min/max bounds.
        meters_row = QHBoxLayout()
        meters_row.setContentsMargins(0, 0, 0, 0)
        meters_row.setSpacing(10)
        self.rigol_meter = AnalogVoltmeterGauge("Rigol voltage (V_set)", accent_role="accent", parent=self)
        self.mtj_meter = AnalogVoltmeterGauge("MTJ voltage (estimated)", accent_role="success", parent=self)
        meters_row.addWidget(self.rigol_meter, 1)
        meters_row.addWidget(self.mtj_meter, 1)
        layout.addLayout(meters_row)

        # Compact footer: either inline quick R_MTJ (manual/Fixed R) or synced curve indicator.
        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(8)
        self.r_label = CaptionLabel("R_MTJ", self)
        self.quick_resistance_edit = line_edit("")
        self.quick_resistance_edit.setObjectName("rigolQuickResistanceEdit")
        self.quick_resistance_edit.setPlaceholderText("e.g. 114 ohm")
        self.quick_resistance_edit.setAccessibleName("Quick MTJ resistance")
        self.quick_resistance_edit.setMinimumWidth(72)
        self.quick_resistance_edit.setMaximumWidth(120)
        self.quick_resistance_edit.textChanged.connect(self.resistance_edited)

        self.unlink_button = PushButton("Manual R", self)
        self.unlink_button.setToolTip("Detach from the Load Calculator curve and enter a manual R_MTJ.")
        self.unlink_button.clicked.connect(self.unlink_requested)
        self.unlink_button.hide()

        self.summary_label = CaptionLabel(
            "Enter R_MTJ or select a sweep in Load Calculator to estimate MTJ voltage.",
            self,
        )
        self.summary_label.setObjectName("muted")
        self.summary_label.setWordWrap(True)
        self.summary_label.setMinimumWidth(0)
        footer.addWidget(self.r_label)
        footer.addWidget(self.quick_resistance_edit)
        footer.addWidget(self.unlink_button)
        footer.addWidget(self.summary_label, 1)
        layout.addLayout(footer)

        self.set_unavailable("Enter R_MTJ or select a sweep in Load Calculator.", channel=1, output_load="HIGHZ")

    def apply_theme(self, theme: str) -> None:
        self._theme = theme.strip().lower()
        self.rigol_meter.apply_theme(self._theme)
        self.mtj_meter.apply_theme(self._theme)
        self.update()

    def set_linked_curve_label(self, label: str | None) -> None:
        self._linked_curve_label = label
        is_curve = bool(label)
        self.r_label.setVisible(not is_curve)
        self.quick_resistance_edit.setVisible(not is_curve)
        self.unlink_button.setVisible(is_curve)

    def set_quick_resistance_text(self, text: str) -> None:
        if self.quick_resistance_edit.text() != text:
            self.quick_resistance_edit.blockSignals(True)
            try:
                self.quick_resistance_edit.setText(text)
            finally:
                self.quick_resistance_edit.blockSignals(False)

    def update_reading(
        self,
        *,
        channel: int,
        waveform: str,
        output_load: str,
        rigol_low_v: float,
        rigol_high_v: float,
        mtj_low_v: float | None,
        mtj_high_v: float | None,
        mtj_band_low_v: float | None = None,
        mtj_band_high_v: float | None = None,
        current_min_a: float | None = None,
        current_max_a: float | None = None,
        resistance_ohm: float | None = None,
        limit_v: float | None = None,
        mtj_min_bound_v: float | None = None,
        mtj_max_bound_v: float | None = None,
        extrapolated: bool = False,
        model_label: str | None = None,
        mtj_standby_reason: str | None = None,
    ) -> None:
        load_display = _format_load_label(output_load)
        rigol_peak = max(abs(rigol_low_v), abs(rigol_high_v))
        has_mtj_bounds = (
            mtj_min_bound_v is not None
            and mtj_max_bound_v is not None
            and math.isfinite(mtj_min_bound_v)
            and math.isfinite(mtj_max_bound_v)
            and mtj_min_bound_v < mtj_max_bound_v
        )

        # Rigol dial uses its real configured channel min/max bounds automatically (expanding only if exceeded).
        rigol_scale = nice_meter_scale_v(rigol_peak, limit_v=limit_v)

        if has_mtj_bounds:
            assert mtj_min_bound_v is not None and mtj_max_bound_v is not None
            mtj_bound_peak = max(abs(mtj_min_bound_v), abs(mtj_max_bound_v))
            mtj_candidates = [0.0]
            if mtj_low_v is not None and mtj_high_v is not None:
                mtj_candidates.extend((abs(mtj_low_v), abs(mtj_high_v)))
            if mtj_band_low_v is not None and mtj_band_high_v is not None:
                mtj_candidates.extend((abs(mtj_band_low_v), abs(mtj_band_high_v)))
            mtj_scale = nice_meter_scale_v(max(mtj_candidates), limit_v=mtj_bound_peak)
        else:
            # No explicit MTJ bounds: share one synchronized scale anchored to the configured Rigol bounds.
            all_peaks = [rigol_peak]
            if mtj_low_v is not None and mtj_high_v is not None:
                all_peaks.extend((abs(mtj_low_v), abs(mtj_high_v)))
            if mtj_band_low_v is not None and mtj_band_high_v is not None:
                all_peaks.extend((abs(mtj_band_low_v), abs(mtj_band_high_v)))
            shared_scale = nice_meter_scale_v(max(all_peaks), limit_v=limit_v)
            rigol_scale = shared_scale
            mtj_scale = shared_scale

        rigol_severity = _severity_for_limit(rigol_peak, limit_v)
        self.rigol_meter.set_reading(
            low_v=rigol_low_v,
            high_v=rigol_high_v,
            scale_v=rigol_scale,
            subtitle=f"CH{channel} · {waveform} · {load_display}",
            limit_v=limit_v,
            severity=rigol_severity,
        )

        if mtj_low_v is None or mtj_high_v is None:
            reason = mtj_standby_reason or "Enter R_MTJ or select a sweep in Load Calculator."
            self.mtj_meter.set_standby(
                reason,
                scale_v=mtj_scale,
                limit_v=None if has_mtj_bounds else limit_v,
                limit_min_v=mtj_min_bound_v if has_mtj_bounds else None,
                limit_max_v=mtj_max_bound_v if has_mtj_bounds else None,
            )
            self.ratio_badge.setText(f"CH{channel} · {load_display}")
            self._set_ratio_badge_severity("normal")
            self.summary_label.setText(reason)
            return

        # Compute effective transfer ratio V_MTJ / V_set and 50 ohm reflection coefficient Gamma.
        mtj_peak = max(abs(mtj_low_v), abs(mtj_high_v))
        if rigol_peak > 1e-12:
            ratio = mtj_peak / rigol_peak
        elif resistance_ohm is not None and resistance_ohm > 0.0:
            try:
                k_factor = _open_circuit_voltage(1.0, output_load, _SOURCE_OHM)
            except (ValueError, SafetyViolation):
                k_factor = 1.0
            ratio = k_factor * (resistance_ohm / (resistance_ohm + _SOURCE_OHM))
        else:
            ratio = None
        gamma = (
            (resistance_ohm - _SOURCE_OHM) / (resistance_ohm + _SOURCE_OHM)
            if resistance_ohm is not None and resistance_ohm > 0.0
            else None
        )

        if has_mtj_bounds:
            assert mtj_min_bound_v is not None and mtj_max_bound_v is not None
            tol = max(abs(mtj_min_bound_v), abs(mtj_max_bound_v), 1.0) * 1e-9
            if mtj_low_v < mtj_min_bound_v - tol or mtj_high_v > mtj_max_bound_v + tol:
                mtj_severity = "danger"
            elif (
                mtj_low_v <= mtj_min_bound_v * 0.85
                or mtj_high_v >= mtj_max_bound_v * 0.85
                or (ratio is not None and ratio > 1.005 and mtj_peak > 1e-9)
            ):
                mtj_severity = "caution"
            else:
                mtj_severity = "normal"
        elif limit_v is not None and mtj_peak > limit_v * (1.0 + 1e-9):
            mtj_severity = "danger"
        elif ratio is not None and ratio > 1.005 and mtj_peak > 1e-9:
            mtj_severity = "caution"
        else:
            mtj_severity = _severity_for_limit(mtj_peak, limit_v)

        peak_i_str = "—"
        if current_min_a is not None and current_max_a is not None:
            if math.isclose(current_min_a, current_max_a, rel_tol=1e-9, abs_tol=1e-12):
                peak_i_str = format_quantity_auto(current_max_a, DIMENSION_CURRENT, precision=3)
            else:
                peak_i_str = (
                    f"{format_quantity_auto(min(current_min_a, current_max_a), DIMENSION_CURRENT, precision=3)} … "
                    f"{format_quantity_auto(max(current_min_a, current_max_a), DIMENSION_CURRENT, precision=3)}"
                )

        ratio_pct = (ratio * 100.0) if ratio is not None else None
        gain_tag = " (> V_set)" if (ratio is not None and ratio > 1.005) else ""
        extrap_tag = " · extrap." if extrapolated else ""
        sub_parts = [f"I ≈ {peak_i_str}"]
        if ratio_pct is not None:
            sub_parts.append(f"{ratio_pct:.1f}% of V_set")
        if extrapolated:
            sub_parts.append("extrap.")
        self.mtj_meter.set_reading(
            low_v=mtj_low_v,
            high_v=mtj_high_v,
            scale_v=mtj_scale,
            subtitle=" · ".join(sub_parts),
            band_low_v=mtj_band_low_v,
            band_high_v=mtj_band_high_v,
            limit_v=None if has_mtj_bounds else limit_v,
            limit_min_v=mtj_min_bound_v if has_mtj_bounds else None,
            limit_max_v=mtj_max_bound_v if has_mtj_bounds else None,
            severity=mtj_severity,
        )

        badge_parts = [f"CH{channel}", load_display]
        if ratio_pct is not None:
            badge_parts.append(f"{ratio_pct:.1f}%{gain_tag}")
        self.ratio_badge.setText(" · ".join(badge_parts))
        self._set_ratio_badge_severity(mtj_severity)

        summary_parts: list[str] = []
        if model_label:
            summary_parts.append(f"Synced: {model_label}")
        summary_parts.append(f"I_MTJ ≈ {peak_i_str}")
        if ratio_pct is not None:
            summary_parts.append(f"V_MTJ/V_set = {ratio_pct:.1f}%{gain_tag}{extrap_tag}")
        if gamma is not None:
            summary_parts.append(f"Γ = {gamma:+.3f}")
        self.summary_label.setText(" · ".join(summary_parts))

    def set_unavailable(
        self,
        reason: str,
        *,
        channel: int,
        output_load: str,
        limit_v: float | None = None,
        mtj_min_bound_v: float | None = None,
        mtj_max_bound_v: float | None = None,
    ) -> None:
        rigol_scale = nice_meter_scale_v(0.0, limit_v=limit_v)
        has_mtj = (
            mtj_min_bound_v is not None
            and mtj_max_bound_v is not None
            and math.isfinite(mtj_min_bound_v)
            and math.isfinite(mtj_max_bound_v)
            and mtj_min_bound_v < mtj_max_bound_v
        )
        mtj_scale = (
            nice_meter_scale_v(0.0, limit_v=max(abs(mtj_min_bound_v), abs(mtj_max_bound_v)))
            if has_mtj and mtj_min_bound_v is not None and mtj_max_bound_v is not None
            else rigol_scale
        )
        load_display = _format_load_label(output_load)
        self.rigol_meter.set_standby(f"CH{channel} · {load_display}", scale_v=rigol_scale, limit_v=limit_v)
        self.mtj_meter.set_standby(
            reason,
            scale_v=mtj_scale,
            limit_v=None if has_mtj else limit_v,
            limit_min_v=mtj_min_bound_v if has_mtj else None,
            limit_max_v=mtj_max_bound_v if has_mtj else None,
        )
        self.ratio_badge.setText(f"CH{channel} · {load_display}")
        self._set_ratio_badge_severity("normal")
        self.summary_label.setText(reason)

    def _set_ratio_badge_severity(self, severity: str) -> None:
        light = tokens_for("light")
        dark = tokens_for("dark")
        if severity == "danger":
            self.ratio_badge.setTextColor(QColor(light.danger), QColor(dark.danger))
        elif severity == "caution":
            self.ratio_badge.setTextColor(QColor(light.caution), QColor(dark.caution))
        else:
            self.ratio_badge.setTextColor(QColor(light.text_muted), QColor(dark.text_muted))


def _format_load_label(output_load: str) -> str:
    cleaned = output_load.strip().upper()
    if cleaned in {"HIGHZ", "INF", "INFINITY"}:
        return "HighZ"
    if not cleaned:
        return "LOAD ?"
    return f"LOAD {cleaned} Ω"


def _severity_for_limit(peak_v: float, limit_v: float | None) -> str:
    if limit_v is None or not math.isfinite(limit_v) or limit_v <= 0:
        return "normal"
    if peak_v > limit_v * (1.0 + 1e-9):
        return "danger"
    if peak_v >= limit_v * 0.85:
        return "caution"
    return "normal"
