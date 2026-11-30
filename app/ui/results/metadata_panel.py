"""Metadata inspection panel with modern tabbed detail views and code highlighting."""

from __future__ import annotations

import json
from pathlib import Path

from PySide6.QtCore import QEvent, QTimer, Signal
from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import (
    QHBoxLayout,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    CaptionLabel,
    CardWidget,
    ComboBox,
    FluentIcon,
    PushButton,
    SegmentedWidget,
    StrongBodyLabel,
)

from app.domain.quantities import DIMENSION_FREQUENCY, format_quantity_auto
from app.storage import RunDetail, ThatecRun
from app.storage.pythat_reader import PyThatRunData
from app.storage.spectrogram_session_store import (
    LoadedContinuousSpectrogramLog,
    LoadedQuickSave,
)
from app.ui.widgets.fluent_code_viewer import FluentCodeViewer


class _FluentMetadataSections(QWidget):
    """Clean Fluent SegmentedWidget navigation for the immutable run-detail documents."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.navigation = SegmentedWidget(self)
        self.compact_navigation = ComboBox(self)
        self.compact_navigation.setAccessibleName("Result detail section")
        self.compact_navigation.hide()
        self.compact_navigation.currentIndexChanged.connect(self.setCurrentIndex)
        self.stack = QStackedWidget(self)
        self.stack.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Expanding,
        )
        layout.addWidget(self.navigation)
        layout.addWidget(self.compact_navigation)
        layout.addWidget(self.stack, 1)
        self._routes: list[str] = []
        self._labels: list[str] = []
        self._compact_layout: bool | None = None
        self._navigation_sync_pending = False

    def addTab(self, page: QWidget, label: str, icon: FluentIcon | None = None) -> int:
        index = self.stack.addWidget(page)
        route = f"metadata-section-{index}"
        self._routes.append(route)
        self._labels.append(label)
        blocked = self.compact_navigation.blockSignals(True)
        self.compact_navigation.addItem(label, userData=index)
        self.compact_navigation.blockSignals(blocked)
        self.navigation.addItem(
            route,
            label,
            onClick=lambda _checked=False, index=index: self.setCurrentIndex(index),
            icon=icon,
        )
        if index == 0:
            self.setCurrentIndex(index)
        return index

    def setCurrentIndex(self, index: int) -> None:
        if not 0 <= index < self.stack.count():
            return
        self.stack.setCurrentIndex(index)
        self.navigation.setCurrentItem(self._routes[index])
        if self.compact_navigation.currentIndex() != index:
            self.compact_navigation.blockSignals(True)
            self.compact_navigation.setCurrentIndex(index)
            self.compact_navigation.blockSignals(False)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._sync_navigation_mode()
        self._schedule_navigation_sync()

    def event(self, event: QEvent) -> bool:
        result = super().event(event)
        if event.type() in {QEvent.Type.Show, QEvent.Type.LayoutRequest}:
            self._schedule_navigation_sync()
        return result

    def _schedule_navigation_sync(self) -> None:
        if self._navigation_sync_pending:
            return
        self._navigation_sync_pending = True
        QTimer.singleShot(0, self, self._sync_navigation_mode)

    def _sync_navigation_mode(self) -> None:
        self._navigation_sync_pending = False
        items_width = sum(
            self.navigation.widget(r).sizeHint().width()
            for r in self._routes
            if self.navigation.widget(r) is not None
        )
        required_width = max(710, items_width + 16)
        compact = self.width() < required_width
        visibility_matches = (
            self.navigation.isHidden() == compact
            and self.compact_navigation.isHidden() == (not compact)
        )
        if compact == self._compact_layout and visibility_matches:
            return
        self._compact_layout = compact
        self.navigation.setVisible(not compact)
        self.compact_navigation.setVisible(compact)

    def tabText(self, index: int) -> str:
        return self._labels[index]


class MetadataPanel(QWidget):
    """Fluent overview KPIs and read-only detail navigation for metadata & snapshots."""

    pythat_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        # --- Compact 4-Tile Overview KPI Strip ---
        self.kpi_strip = QWidget(self)
        kpi_layout = QHBoxLayout(self.kpi_strip)
        kpi_layout.setContentsMargins(0, 0, 0, 0)
        kpi_layout.setSpacing(8)
        self._default_kpi_headings: dict[str, str] = {
            "points": "Checkpoints / Spectra",
            "status": "Run Status & Mode",
            "instruments": "Instruments",
            "provenance": "Provenance & PyThat",
        }
        self._kpi_headings: dict[str, CaptionLabel] = {}
        self._kpi_cards: dict[str, tuple[StrongBodyLabel, CaptionLabel]] = {}
        for key, title in self._default_kpi_headings.items():
            tile = CardWidget(self.kpi_strip)
            tile.setObjectName("resultsKpiTile")
            tile_layout = QVBoxLayout(tile)
            tile_layout.setContentsMargins(10, 7, 10, 7)
            tile_layout.setSpacing(2)
            heading = CaptionLabel(title, tile)
            heading.setObjectName("muted")
            value = StrongBodyLabel("—", tile)
            subtitle = CaptionLabel("", tile)
            subtitle.setObjectName("muted")
            tile_layout.addWidget(heading)
            tile_layout.addWidget(value)
            tile_layout.addWidget(subtitle)
            kpi_layout.addWidget(tile, 1)
            self._kpi_headings[key] = heading
            self._kpi_cards[key] = (value, subtitle)
        self.kpi_strip.hide()
        layout.addWidget(self.kpi_strip)

        self.tabs = _FluentMetadataSections(self)
        self.section_navigation = self.tabs.navigation

        self.metadata = FluentCodeViewer(language="yaml", parent=self)
        self.recipe_snapshot = FluentCodeViewer(language="yaml", parent=self)
        self.settings_snapshot = FluentCodeViewer(language="yaml", parent=self)
        self.pythat_data = FluentCodeViewer(language="yaml", parent=self)
        self.device_state = FluentCodeViewer(language="json", parent=self)

        for widget in (
            self.metadata,
            self.recipe_snapshot,
            self.settings_snapshot,
            self.pythat_data,
            self.device_state,
        ):
            widget.setReadOnly(True)

        self.tabs.addTab(self.metadata, "Metadata")
        self.tabs.addTab(self.recipe_snapshot, "Recipe")
        self.tabs.addTab(self.settings_snapshot, "Settings")
        pythat_page = QWidget(self)
        pythat_layout = QVBoxLayout(pythat_page)
        pythat_layout.setContentsMargins(0, 0, 0, 0)
        self.pythat_button = PushButton("Inspect with PyThat", pythat_page)
        self.pythat_button.setEnabled(False)
        self.pythat_button.clicked.connect(self.pythat_requested)
        pythat_layout.addWidget(self.pythat_button)
        pythat_layout.addWidget(self.pythat_data, 1)
        self.tabs.addTab(pythat_page, "PyThat data")
        self.tabs.addTab(self.device_state, "Device state")
        layout.addWidget(self.tabs, 1)

    def _set_kpi(self, key: str, value: str, subtitle: str, *, heading: str | None = None) -> None:
        if heading is not None:
            self._kpi_headings[key].setText(heading)
        else:
            self._kpi_headings[key].setText(self._default_kpi_headings[key])
        val_lbl, sub_lbl = self._kpi_cards[key]
        val_lbl.setText(value)
        sub_lbl.setText(subtitle)

    def show_detail(self, detail: RunDetail) -> None:
        """Populate KPI tiles and all tabs from a private HDF5 run detail."""
        summary = detail.summary
        sim = detail.simulation_metadata if isinstance(detail.simulation_metadata, dict) else {}
        exec_mode = str(sim.get("execution_mode") or ("simulated" if sim.get("enabled") else "hardware"))
        devices = sorted(detail.device_idn.keys())
        plan_short = (summary.plan_sha256 or "—")[:12]
        self._set_kpi(
            "points",
            f"{summary.point_count} / {summary.spectrum_count}",
            "Committed points / spectra",
        )
        self._set_kpi(
            "status",
            summary.status.capitalize(),
            f"Mode: {exec_mode}",
        )
        self._set_kpi(
            "instruments",
            f"{len(devices)} device(s)" if devices else "Offline / none",
            ", ".join(devices[:3]) if devices else "No hardware IDNs",
        )
        self._set_kpi(
            "provenance",
            "Read-Only HDF5",
            f"SHA-256: {plan_short}",
        )
        self.kpi_strip.show()
        lines = [
            "# --- Run Summary ---",
            f"File: {summary.path}",
            f"State: {summary.status}",
            f"Created (UTC): {summary.created_at_utc or 'missing'}",
            f"Application version: {summary.application_version or 'missing'}",
            f"Plan hash: {summary.plan_sha256 or 'missing'}",
            f"Checkpoints: {summary.point_count}",
            f"Stored spectra: {summary.spectrum_count}",
            "",
            "# --- Connected Instruments ---",
            "Instrument identities:",
        ]
        lines.extend(
            f"  {name}: {idn}" for name, idn in sorted(detail.device_idn.items())
        )
        lines.extend(
            (
                "",
                "# --- Operator Context ---",
                "Authenticated operator:",
                _format_json(detail.operator_context),
            )
        )
        lines.extend(
            (
                "",
                "# --- Hardware Capabilities ---",
                "Capabilities (snapshot):",
                _format_json(detail.capabilities),
            )
        )
        lines.extend(
            (
                "",
                "# --- Execution Provenance ---",
                "Execution provenance:",
                _format_json(detail.simulation_metadata),
            )
        )
        if detail.events:
            lines.extend(("", f"# --- Recent Events ({len(detail.events)}) ---", "Recent events:"))
            lines.extend(
                f"  - [{event.timestamp_utc}] ({event.severity}) {event.name}"
                for event in detail.events[-20:]
            )
        self.metadata.setPlainText("\n".join(lines))
        self.recipe_snapshot.setPlainText(detail.recipe_yaml)
        self.settings_snapshot.setPlainText(detail.settings_yaml)

    def show_thatec_summary(self, path: Path, run: ThatecRun) -> None:
        """Show minimal metadata for a public THATEC file without private groups."""
        self._set_kpi("points", f"{len(run.rows)} row(s)", "Public /measurement")
        self._set_kpi("status", "THATEC Public", "Read-only archive")
        self._set_kpi("instruments", f"{len(run.devices)} device(s)", "Recorded /devices")
        self._set_kpi("provenance", "THATEC HDF5", path.name)
        self.kpi_strip.show()
        self.metadata.setPlainText(
            f"# Public THATEC file\nFile: {path}\nRows: {len(run.rows)}\n"
            f"Devices: {len(run.devices)}"
        )
        self.recipe_snapshot.clear()
        self.settings_snapshot.clear()

    def show_heatmap_analysis(self, path, metadata):
        self._set_kpi("points", "Derived Map", "Heatmap snapshot")
        self._set_kpi("status", "Analysis Snapshot", "Read-only")
        self._set_kpi("instruments", "From source HDF5", metadata.get("spectrum_row", "—"))
        self._set_kpi("provenance", "heatmap-analysis.v1", path.name)
        self.kpi_strip.show()
        self.metadata.setPlainText(f"# Derived heatmap snapshot\nFile: {path}\n\n" +
                                   json.dumps(metadata, ensure_ascii=False, indent=2))
        self.recipe_snapshot.clear()
        self.settings_snapshot.clear()

    def show_spectrogram_session(
        self,
        loaded: LoadedQuickSave | LoadedContinuousSpectrogramLog,
    ) -> None:
        """Populate Overview KPIs, YAML/JSON snapshots, and disable PyThat for spectrogram sessions."""
        is_quicksave = isinstance(loaded, LoadedQuickSave)
        capture = loaded.capture
        frame_count = capture.frame_count if capture is not None else 0
        point_count = capture.point_count if capture is not None else 0
        duration_s = capture.duration_s if capture is not None else 0.0

        if is_quicksave:
            station = loaded.station
            is_sim = bool(station.simulation)
            raw_status = (loaded.status or "completed").strip().lower()
            status_display = raw_status.capitalize()
            if loaded.window_seconds is not None:
                duration_sub = f"{duration_s:.1f} s span · {loaded.window_seconds:.0f} s window"
            else:
                duration_sub = f"{duration_s:.1f} s span · QuickSave"
        else:
            station = (
                loaded.frame_snapshots[0]
                if loaded.frame_snapshots
                else (loaded.final_snapshot or loaded.initial_snapshot)
            )
            is_sim = bool(loaded.simulation or station.simulation)
            if not loaded.cleanly_closed or loaded.running or loaded.status == "running":
                status_display = "Interrupted"
            else:
                status_display = (loaded.status or "completed").strip().capitalize()
            closed_note = "cleanly closed" if loaded.cleanly_closed else "unclosed / partial"
            duration_sub = f"{duration_s:.1f} s · {loaded.acquisition_mode} ({closed_note})"

        if capture is not None and point_count >= 2:
            f_start_txt = format_quantity_auto(
                float(capture.frequencies_hz[0]), DIMENSION_FREQUENCY, precision=4
            )
            f_stop_txt = format_quantity_auto(
                float(capture.frequencies_hz[-1]), DIMENSION_FREQUENCY, precision=4
            )
            freq_sub = f"{f_start_txt} – {f_stop_txt}"
        else:
            freq_sub = "No spectrogram frames committed"

        connected_devices = [
            dev for dev in station.devices if dev.connection_state.lower() != "disconnected"
        ]
        all_numeric = station.all_numeric_values()
        dev_names = ", ".join(dev.device_id for dev in connected_devices[:3])
        if len(connected_devices) > 3:
            dev_names += f" +{len(connected_devices) - 3}"
        param_sub = f"{len(all_numeric)} param(s)" + (f" · {dev_names}" if dev_names else "")

        self._set_kpi(
            "points",
            f"{frame_count:,} fr × {point_count:,} pts",
            freq_sub,
            heading="Frames & Frequency Points",
        )
        self._set_kpi(
            "status",
            status_display,
            duration_sub,
            heading="Status & Duration",
        )
        self._set_kpi(
            "instruments",
            f"{len(connected_devices)} / {len(station.devices)} connected"
            if station.devices
            else "No devices recorded",
            param_sub,
            heading="Connected Devices",
        )
        self._set_kpi(
            "provenance",
            loaded.schema,
            f"{'Simulated' if is_sim else 'Hardware'} · v{loaded.schema_version}",
            heading="Schema",
        )
        self.kpi_strip.show()

        lines: list[str] = [
            "# --- Spectrogram Session Summary ---",
            f"file: {loaded.path}",
            f"schema: {loaded.schema}",
            f"schema_version: {loaded.schema_version}",
            f"kind: {'quicksave' if is_quicksave else 'continuous'}",
            f"status: {status_display.lower()}",
            f"created_at_utc: {loaded.created_at_utc.isoformat()}",
        ]
        if is_quicksave:
            lines.extend(
                (
                    f"source_window: {loaded.source_window}",
                    f"spectrogram_source: {loaded.spectrogram_source}",
                    f"window_seconds: {loaded.window_seconds if loaded.window_seconds is not None else 'null'}",
                    f"swap_axes: {str(loaded.swap_axes).lower()}",
                    f"has_current_trace: {str(loaded.current_trace is not None).lower()}",
                    f"has_saved_display: {str(loaded.saved_display is not None).lower()}",
                )
            )
        else:
            lines.extend(
                (
                    f"closed_at_utc: {loaded.closed_at_utc.isoformat() if loaded.closed_at_utc else 'null'}",
                    f"cleanly_closed: {str(loaded.cleanly_closed).lower()}",
                    f"running: {str(loaded.running).lower()}",
                    f"committed_frame_count: {loaded.committed_frame_count}",
                    f"source_label: {loaded.source_label}",
                    f"acquisition_mode: {loaded.acquisition_mode}",
                )
            )
        lines.extend(
            (
                f"frame_count: {frame_count}",
                f"point_count: {point_count}",
                f"duration_s: {duration_s:.6g}",
                f"frequency_range: {freq_sub}",
                f"reference_mode: {loaded.reference_mode}",
                f"has_reference: {str(loaded.reference is not None).lower()}",
                f"simulation: {str(is_sim).lower()}",
            )
        )
        lines.extend(
            (
                "",
                "# --- Operator Context ---",
                "operator_context:",
                _format_json(dict(station.operator_context)),
                "",
                "# --- Sample Target ---",
                "sample_target:",
                _format_json(dict(station.sample_target)),
            )
        )
        if capture is not None and capture.metadata:
            lines.extend(
                (
                    "",
                    "# --- Capture Metadata ---",
                    "capture_metadata:",
                    _format_json(dict(capture.metadata)),
                )
            )
        lines.extend(("", f"# --- Connected Devices ({len(station.devices)}) & Parameters ({len(all_numeric)}) ---"))
        for dev in station.devices:
            lines.append(f"- device_id: {dev.device_id}")
            lines.append(f"  label: {dev.device_label}")
            lines.append(f"  connection_state: {dev.connection_state}")
            if dev.idn:
                lines.append(f"  idn: {dev.idn}")
            if dev.numeric_values:
                lines.append("  parameters:")
                for item in dev.numeric_values:
                    lines.append(
                        f"    {item.key}: {item.display_value}  # {item.label} ({item.value_si:.9g} {item.unit}; {item.source})"
                    )
            if dev.attributes:
                lines.append("  attributes:")
                for attr_k, attr_v in sorted(dev.attributes.items()):
                    val_str = list(attr_v) if isinstance(attr_v, tuple) else attr_v
                    lines.append(f"    {attr_k}: {json.dumps(val_str, ensure_ascii=False)}")

        if not is_quicksave:
            if loaded.parameter_series:
                lines.extend(("", f"# --- Synchronized Parameter Series ({len(loaded.parameter_series)}) ---"))
                for key, series in sorted(loaded.parameter_series.items()):
                    lines.append(f"  - {key}: {series.label} ({series.unit}, {series.values_si.size} frames)")
            if loaded.events:
                lines.extend(("", f"# --- Recording Events ({len(loaded.events)}) ---"))
                for event in loaded.events[-20:]:
                    ts = event.get("timestamp_utc", "")
                    sev = event.get("severity", "info")
                    name = event.get("name", "")
                    lines.append(f"  - [{ts}] ({sev}) {name}")

        self.metadata.setPlainText("\n".join(lines))
        self.recipe_snapshot.setPlainText(
            "# Not applicable\n"
            "note: Spectrogram sessions are captured directly from the Anritsu workflow without a THATEC sweep recipe.\n"
        )
        self.settings_snapshot.setPlainText(
            loaded.settings_source
            if loaded.settings_source and loaded.settings_source.strip()
            else "# No station settings snapshot stored in this spectrogram session.\n"
        )
        self.show_device_state(station.to_dict())
        self.pythat_button.setEnabled(False)
        self.pythat_data.setPlainText(
            "# PyThat inspection not applicable\n"
            f"schema: {loaded.schema}\n"
            "note: Spectrogram QuickSave and continuous spectrogram logs are Anritsu-specific HDF5 archives "
            "rather than THATEC/PyThat sweeps.\n"
        )

    def show_pythat(self, data: PyThatRunData | None) -> None:
        """Populate the PyThat tab."""
        if data is not None:
            self._set_kpi("provenance", "PyThat Verified", f"{len(data.variables)} variable(s)")
            self.pythat_data.setPlainText(
                "# Dimensions\n"
                + _format_json(data.dimensions)
                + "\n\n# Variables\n"
                + "\n".join(f"  - {v}" for v in data.variables)
            )
        else:
            self.pythat_data.setPlainText(
                "# PyThat inspection\n"
                "message: HDF5 is ready to browse. Inspect with PyThat performs the full compatibility conversion on demand."
            )
        self.pythat_button.setEnabled(data is None)

    def show_device_state(self, device_states: dict) -> None:
        """Show device state JSON for a selected point."""
        self.device_state.setPlainText(_format_json(device_states))

    def clear(self) -> None:
        """Clear all tabs."""
        self.kpi_strip.hide()
        for key in self._kpi_cards:
            self._set_kpi(key, "—", "")
        self.metadata.clear()
        self.recipe_snapshot.clear()
        self.settings_snapshot.clear()
        self.pythat_data.clear()
        self.device_state.clear()
        self.pythat_button.setEnabled(False)


def _format_json(value: object) -> str:
    """Format a Python object as indented JSON."""
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)
