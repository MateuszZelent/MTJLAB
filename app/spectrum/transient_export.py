"""Durable TXT/CSV and 300-dpi PNG export for transient spectrogram captures."""

from __future__ import annotations

import csv
import os
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

from app.domain.quantities import DIMENSION_FREQUENCY, format_quantity_auto
from app.spectrum.transient_analysis import (
    SpectrogramCapture,
    TransientAnalysisReport,
    TransientReferenceSpectrum,
)

ANALYSIS_EXPORT_VARIANTS: tuple[str, ...] = (
    "clusters",
    "templates",
    "peak_groups",
    "periodic_folding",
    "persistence",
    "peak_hits",
    "envelopes",
)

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


@dataclass(frozen=True, slots=True)
class TransientExportBundle:
    spectrogram_txt: Path
    variants_txt: Path
    spectrogram_png: Path
    analysis_png: Path


def _atomic_write_text(path: Path, lines: list[str]) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("\n".join(lines) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def _normalize_base_path(base_path: str | Path) -> Path:
    path = Path(base_path).expanduser()
    if path.suffix.lower() in {".txt", ".csv", ".png", ".svg"}:
        stem = path.stem
        for suffix in ("_spectrogram", "_variants", "_analysis"):
            if stem.endswith(suffix) and len(stem) > len(suffix):
                stem = stem[: -len(suffix)]
                break
        return path.with_name(stem)
    return path


def _strictly_increasing_edges(centers: np.ndarray, *, fallback_step: float = 1.0) -> np.ndarray:
    arr = np.asarray(centers, dtype=np.float64)
    if arr.size == 1:
        half = 0.5 * fallback_step
        return np.array([arr[0] - half, arr[0] + half], dtype=np.float64)
    diffs = np.diff(arr)
    positive = diffs[diffs > 0.0]
    if positive.size == 0:
        arr = np.arange(arr.size, dtype=np.float64) * fallback_step
        diffs = np.diff(arr)
    else:
        min_step = float(np.median(positive)) * 1e-3
        if np.any(diffs <= 0.0):
            adjusted = arr.copy()
            for idx in range(1, adjusted.size):
                if adjusted[idx] <= adjusted[idx - 1]:
                    adjusted[idx] = adjusted[idx - 1] + min_step
            arr = adjusted
            diffs = np.diff(arr)
    edges = np.empty(arr.size + 1, dtype=np.float64)
    edges[1:-1] = arr[:-1] + 0.5 * diffs
    edges[0] = arr[0] - 0.5 * diffs[0]
    edges[-1] = arr[-1] + 0.5 * diffs[-1]
    return edges


def _safe_levels(
    values: np.ndarray,
    *,
    percentiles: tuple[float, float] = (2.0, 98.0),
    symmetric: bool = False,
    unit: str = "dBm",
) -> tuple[float, float]:
    finite = values[np.isfinite(values)]
    if finite.size == 0:
        return (0.0, 1.0)
    low, high = (float(v) for v in np.percentile(finite, percentiles))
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


def _safe_y_range(arrays: list[np.ndarray], *, unit: str = "dBm") -> tuple[float, float]:
    finite = np.concatenate([a[np.isfinite(a)] for a in arrays if a.size])
    if finite.size == 0:
        return (-100.0, 0.0) if unit == "dBm" else (0.0, 1.0)
    low = float(np.min(finite))
    high = float(np.max(finite))
    if not (low < high):
        pad = max(abs(low) * 0.05, 1e-15 if unit == "W" else 1.0)
        return (low - pad, high + pad)
    margin = 0.06 * (high - low)
    return (low - margin, high + margin)


def _unit_suffix_and_format(unit: str) -> tuple[str, str]:
    if unit == "W":
        return "w", ".9e"
    if unit == "dB":
        return "db", ".6f"
    return "dbm", ".6f"


def _value_axis_label(unit: str, reference_mode: str) -> str:
    if unit == "W":
        return "Signed residual"
    if unit == "dB" or reference_mode == "difference_db":
        return "Signal − reference"
    return "Power"


def export_transient_text_files(
    base_path: str | Path,
    report: TransientAnalysisReport,
) -> tuple[Path, Path]:
    """Write ``<base>_spectrogram.txt`` (raw dBm) and ``<base>_variants.txt`` atomically."""
    base = _normalize_base_path(base_path)
    capture = report.capture
    now_utc = datetime.now(UTC).isoformat()

    spec_path = base.with_name(f"{base.name}_spectrogram.txt")
    var_path = base.with_name(f"{base.name}_variants.txt")

    # 1. Full N x F raw spectrogram matrix (raw data always preserved unmodified)
    spec_lines: list[str] = [
        "# MTJLAB Anritsu Transient Spectrogram Matrix v1",
        f"# exported_at_utc: {now_utc}",
        f"# source_label: {capture.source_label}",
        f"# frame_count: {capture.frame_count}",
        f"# point_count: {capture.point_count}",
        f"# start_hz: {capture.frequencies_hz[0]:.12g}",
        f"# stop_hz: {capture.frequencies_hz[-1]:.12g}",
        f"# duration_s: {capture.duration_s:.6f}",
        f"# reference_mode: {report.reference_mode}",
        "# units: frequency=Hz, elapsed=s, power=dBm",
    ]
    if report.reference is not None:
        spec_lines.append(f"# reference_label: {report.reference.label}")
    for key, val in sorted(capture.metadata.items()):
        clean_key = str(key).replace("\n", " ").strip()
        clean_val = str(val).replace("\n", " ").strip()
        spec_lines.append(f"# meta.{clean_key}: {clean_val}")

    freq_cols = "\t".join(f"{f:.12g}" for f in capture.frequencies_hz)
    spec_lines.append(f"frame_index\telapsed_s\tcluster_id\tutc_iso\t{freq_cols}")
    for idx in range(capture.frame_count):
        utc_str = (
            capture.acquired_at_utc[idx].isoformat()
            if idx < len(capture.acquired_at_utc)
            else ""
        )
        cluster_id = int(report.frame_cluster_labels[idx])
        power_cols = "\t".join(f"{val:.6f}" for val in capture.powers_dbm[idx])
        spec_lines.append(
            f"{idx}\t{capture.timestamps_s[idx]:.6f}\t{cluster_id}\t{utc_str}\t{power_cols}"
        )

    # 2. Multi-variant derived 1D spectra and statistics table
    env = report.envelopes
    hits = report.peak_hits
    fold = report.periodic_folding
    unit_suffix, val_fmt = _unit_suffix_and_format(report.value_unit)
    delta_suffix, delta_fmt = ("w", ".9e") if report.value_unit == "W" else ("db", ".6f")

    var_lines: list[str] = [
        "# MTJLAB Anritsu Transient Multi-Variant Analysis Summary v1",
        f"# exported_at_utc: {now_utc}",
        f"# source_label: {capture.source_label}",
        f"# frame_count: {capture.frame_count}",
        f"# active_frame_count: {report.active_frame_count} ({report.active_fraction * 100.0:.2f}%)",
        f"# reference_mode: {report.reference_mode}",
        f"# value_unit: {report.value_unit}",
        f"# threshold_sigma: {report.config.threshold_sigma:g}",
        f"# similarity_threshold: {report.config.similarity_threshold:g}",
        f"# detected_period_frames: {fold.detected_period_frames if fold.detected_period_frames is not None else 'none'} (confidence={fold.confidence:.3f}, used={fold.used_period_frames})",
        "# units: frequency_hz=Hz, *_dbm=dBm, *_db=dB, *_w=W, *_percent=%, *_count=count",
    ]
    if report.reference is not None:
        var_lines.append(f"# reference_label: {report.reference.label}")
    for cluster in report.clusters:
        pk = (
            format_quantity_auto(cluster.peak_frequency_hz, DIMENSION_FREQUENCY)
            if cluster.peak_frequency_hz is not None
            else "baseline"
        )
        var_lines.append(
            f"# cluster.{cluster.cluster_id}: {cluster.label} | frames={cluster.frame_count} "
            f"({cluster.occupancy_fraction * 100.0:.1f}%) | peak={pk} | excess={cluster.peak_excess_db:.2f} dB"
        )
    for group in report.template_groups:
        pk = (
            format_quantity_auto(group.peak_frequency_hz, DIMENSION_FREQUENCY)
            if group.peak_frequency_hz is not None
            else "n/a"
        )
        var_lines.append(
            f"# template.{group.group_id}: {group.label} | frames={group.frame_count} "
            f"({group.occupancy_fraction * 100.0:.1f}%) | sim={group.mean_similarity:.3f} | peak={pk}"
        )
    for group in report.peak_groups:
        var_lines.append(
            f"# peak_group.{group.group_id}: center={format_quantity_auto(group.center_frequency_hz, DIMENSION_FREQUENCY)} "
            f"| frames={group.frame_count} ({group.occupancy_fraction * 100.0:.1f}%)"
        )

    columns: list[tuple[str, np.ndarray, str]] = [
        ("frequency_hz", capture.frequencies_hz, ".12g"),
        (f"linear_mean_{unit_suffix}", env.linear_mean_display, val_fmt),
        (f"median_{unit_suffix}", env.median_display, val_fmt),
        (f"max_hold_{unit_suffix}", env.max_hold_display, val_fmt),
        (f"min_hold_{unit_suffix}", env.min_hold_display, val_fmt),
        (f"p95_{unit_suffix}", env.p95_display, val_fmt),
        (f"p99_{unit_suffix}", env.p99_display, val_fmt),
        (f"p95_minus_median_{delta_suffix}", env.p95_minus_median_display, delta_fmt),
        (f"p99_minus_median_{delta_suffix}", env.p99_minus_median_display, delta_fmt),
        (f"temporal_std_{delta_suffix}", env.temporal_std_display, delta_fmt),
        ("temporal_kurtosis", env.temporal_kurtosis, ".6f"),
        ("exceedance_percent", hits.exceedance_percent, ".4f"),
        ("local_peak_count", hits.local_peak_counts.astype(np.float64), ".0f"),
    ]
    if report.reference is not None:
        columns.append(("reference_dbm", report.reference.powers_dbm, ".6f"))
        columns.append(("raw_linear_mean_dbm", env.linear_mean_dbm, ".6f"))
    if env.active_mean_display is not None:
        columns.append((f"active_mean_{unit_suffix}", env.active_mean_display, val_fmt))
    if env.quiet_mean_display is not None:
        columns.append((f"quiet_mean_{unit_suffix}", env.quiet_mean_display, val_fmt))
    for cluster in report.clusters:
        columns.append((f"cluster_{cluster.cluster_id}_mean_{unit_suffix}", cluster.mean_display, val_fmt))
    for group in report.template_groups:
        columns.append((f"template_{group.group_id}_mean_{unit_suffix}", group.mean_display, val_fmt))
    if report.anchored_match is not None:
        columns.append(
            (
                f"anchor_{report.anchored_match.anchor_frame_index}_mean_{unit_suffix}",
                report.anchored_match.mean_display,
                val_fmt,
            )
        )
    for group in report.peak_groups:
        columns.append((f"peak_group_{group.group_id}_mean_{unit_suffix}", group.mean_display, val_fmt))
    columns.append(
        (
            f"periodic_best_phase_{fold.best_phase_index}_{unit_suffix}",
            fold.phase_spectra_display[fold.best_phase_index],
            val_fmt,
        )
    )

    var_lines.append("\t".join(name for name, _, _ in columns))
    for i in range(capture.point_count):
        row = "\t".join(format(float(arr[i]), fmt) for _, arr, fmt in columns)
        var_lines.append(row)

    _atomic_write_text(spec_path, spec_lines)
    _atomic_write_text(var_path, var_lines)
    return spec_path, var_path


def load_spectrogram_txt(path: str | Path) -> SpectrogramCapture:
    """Reload a previously exported ``*_spectrogram.txt`` file into a SpectrogramCapture."""
    file_path = Path(path)
    metadata: dict[str, str] = {}
    source_label = file_path.stem
    header_line: str | None = None
    data_lines: list[str] = []

    with file_path.open("r", encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("#"):
                content = line[1:].strip()
                if content.startswith("source_label:"):
                    source_label = content.split(":", 1)[1].strip() or source_label
                elif content.startswith("meta.") and ":" in content:
                    k, v = content[5:].split(":", 1)
                    metadata[k.strip()] = v.strip()
                continue
            if header_line is None:
                header_line = line
            else:
                data_lines.append(line)

    if header_line is None or not data_lines:
        raise ValueError(f"Spectrogram text file {file_path.name} contains no tabular spectrum data.")

    headers = header_line.split("\t")
    if len(headers) < 6 or headers[:4] != ["frame_index", "elapsed_s", "cluster_id", "utc_iso"]:
        raise ValueError(
            "Unsupported spectrogram text header; expected "
            "'frame_index\\telapsed_s\\tcluster_id\\tutc_iso\\t<frequencies_hz>'."
        )
    frequencies = np.array([float(token) for token in headers[4:]], dtype=np.float64)
    timestamps: list[float] = []
    utcs: list[datetime] = []
    rows: list[list[float]] = []

    for row_line in data_lines:
        parts = row_line.split("\t")
        if len(parts) != len(headers):
            raise ValueError("Spectrogram text file has an inconsistent column count.")
        timestamps.append(float(parts[1]))
        if parts[3]:
            utcs.append(datetime.fromisoformat(parts[3]))
        rows.append([float(val) for val in parts[4:]])

    return SpectrogramCapture(
        frequencies_hz=frequencies,
        timestamps_s=np.asarray(timestamps, dtype=np.float64),
        powers_dbm=np.asarray(rows, dtype=np.float64),
        acquired_at_utc=tuple(utcs) if len(utcs) == len(rows) else (),
        source_label=source_label,
        metadata=metadata,
    )


def load_reference_spectrum_file(path: str | Path) -> TransientReferenceSpectrum:
    """Load a white-noise / reference spectrum from HDF5, spectrogram TXT, variants TXT, or CSV/TXT."""
    file_path = Path(path)
    suffix = file_path.suffix.lower()

    if suffix in {".h5", ".hdf5"}:
        from app.storage.reference_store import ReferenceHdf5Store

        ref_spec = ReferenceHdf5Store.load(file_path, expected_simulation_mode=None)
        return TransientReferenceSpectrum(
            frequencies_hz=np.asarray(ref_spec.trace.frequencies_hz, dtype=np.float64),
            powers_dbm=np.asarray(ref_spec.trace.powers_dbm, dtype=np.float64),
            label=f"HDF5 ref ({file_path.name}, avg {ref_spec.average_count})",
        )

    # First try spectrogram matrix TXT (averages all frames in linear power)
    try:
        capture = load_spectrogram_txt(file_path)
    except ValueError:
        capture = None
    if capture is not None:
        return capture.to_reference(label=f"Mean of {file_path.name} ({capture.frame_count} fr)")

    # Parse tabular CSV / TSV / whitespace-delimited spectrum with frequency_hz and dBm column
    lines: list[str] = []
    with file_path.open("r", encoding="utf-8") as handle:
        for raw in handle:
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                continue
            lines.append(stripped)
    if len(lines) < 2:
        raise ValueError(f"Reference file {file_path.name} does not contain at least two rows.")

    delimiter = "\t" if "\t" in lines[0] else ("," if "," in lines[0] else None)
    if delimiter is not None:
        parsed_rows = list(csv.reader(lines, delimiter=delimiter))
    else:
        parsed_rows = [row.split() for row in lines]

    first = [cell.strip() for cell in parsed_rows[0]]
    freq_col = 0
    power_col = 1
    start_row = 0
    try:
        float(first[0])
        float(first[1])
    except (ValueError, IndexError):
        # Header row present
        lower = [c.lower() for c in first]
        start_row = 1
        if "frequency_hz" in lower:
            freq_col = lower.index("frequency_hz")
        for preferred in ("reference_dbm", "raw_linear_mean_dbm", "linear_mean_dbm", "power_dbm", "median_dbm"):
            if preferred in lower:
                power_col = lower.index(preferred)
                break
        else:
            dbm_cols = [i for i, col in enumerate(lower) if col.endswith("_dbm")]
            if dbm_cols:
                power_col = dbm_cols[0]
            elif len(lower) < 2:
                raise ValueError(f"Reference file {file_path.name} has fewer than two columns.")

    freqs: list[float] = []
    powers: list[float] = []
    for row in parsed_rows[start_row:]:
        if len(row) <= max(freq_col, power_col):
            continue
        freqs.append(float(row[freq_col]))
        powers.append(float(row[power_col]))

    if len(freqs) < 2:
        raise ValueError(f"Reference file {file_path.name} contains fewer than two numeric spectrum points.")

    return TransientReferenceSpectrum(
        frequencies_hz=np.asarray(freqs, dtype=np.float64),
        powers_dbm=np.asarray(powers, dtype=np.float64),
        label=file_path.name,
    )


def export_spectrogram_png(
    path: str | Path,
    report: TransientAnalysisReport,
    *,
    title: str | None = None,
    swap_axes: bool = False,
) -> dict:
    """Export the full N-frame spectrogram as a 300-dpi publication PNG."""
    from app.ui.widgets.figure_export import export_heatmap_figure

    capture = report.capture
    matrix = report.display_matrix if report.display_matrix.size else capture.powers_dbm
    f_edges = _strictly_increasing_edges(capture.frequencies_hz)
    use_frame_axis = capture.duration_s <= 0.0
    t_centers = (
        np.arange(capture.frame_count, dtype=np.float64)
        if use_frame_axis
        else (capture.timestamps_s - capture.timestamps_s[0])
    )
    t_edges = _strictly_increasing_edges(t_centers, fallback_step=1.0)
    t_label = "Frame index" if use_frame_axis else "Elapsed time"
    t_unit = "" if use_frame_axis else "s"

    is_watts = report.value_unit == "W"
    levels = _safe_levels(matrix, symmetric=is_watts, unit=report.value_unit)
    cmap = "CET-D1" if is_watts else "viridis"
    z_label = _value_axis_label(report.value_unit, report.reference_mode)

    if swap_axes:
        values = matrix.T
        x_edges, y_edges = t_edges, f_edges
        x_label, x_unit, y_label, y_unit = t_label, t_unit, "Frequency", "Hz"
    else:
        values = matrix
        x_edges, y_edges = f_edges, t_edges
        x_label, x_unit, y_label, y_unit = "Frequency", "Hz", t_label, t_unit

    ref_suffix = f" · ref subtracted ({report.value_unit})" if report.reference_mode != "none" else ""
    resolved_title = title or (
        f"Anritsu Spectrogram ({capture.frame_count} frames, {capture.duration_s:.1f} s{ref_suffix})"
    )
    return export_heatmap_figure(
        Path(path),
        values=values,
        x_edges=x_edges,
        y_edges=y_edges,
        view_ranges=((float(x_edges[0]), float(x_edges[-1])), (float(y_edges[0]), float(y_edges[-1]))),
        x_label=x_label,
        x_unit=x_unit,
        y_label=y_label,
        y_unit=y_unit,
        z_label=z_label,
        z_unit=report.value_unit,
        levels=levels,
        colormap=cmap,
        title=resolved_title,
    )


def export_transient_analysis_png(
    path: str | Path,
    report: TransientAnalysisReport,
    *,
    variant: str = "clusters",
    title: str | None = None,
    swap_axes: bool = False,
) -> dict:
    """Export the selected analysis variant as a 300-dpi publication PNG."""
    if variant not in ANALYSIS_EXPORT_VARIANTS:
        raise ValueError(
            f"Unsupported analysis export variant {variant!r}; expected one of {ANALYSIS_EXPORT_VARIANTS}."
        )
    from app.ui.widgets.figure_export import export_heatmap_figure, export_spectrum_figure

    capture = report.capture
    freqs = capture.frequencies_hz
    x_range = (float(freqs[0]), float(freqs[-1]))
    env = report.envelopes
    unit = report.value_unit
    y_axis_label = _value_axis_label(unit, report.reference_mode)
    is_watts = unit == "W"

    if variant == "persistence":
        pers = report.persistence
        levels = _safe_levels(pers.density_percent, percentiles=(0.0, 99.5), unit="%")
        if swap_axes:
            values = pers.density_percent.T
            x_edges, y_edges = pers.power_edges_dbm, pers.frequency_edges_hz
            x_label, x_unit, y_label, y_unit = y_axis_label, unit, "Frequency", "Hz"
        else:
            values = pers.density_percent
            x_edges, y_edges = pers.frequency_edges_hz, pers.power_edges_dbm
            x_label, x_unit, y_label, y_unit = "Frequency", "Hz", y_axis_label, unit
        return export_heatmap_figure(
            Path(path),
            values=values,
            x_edges=x_edges,
            y_edges=y_edges,
            view_ranges=((float(x_edges[0]), float(x_edges[-1])), (float(y_edges[0]), float(y_edges[-1]))),
            x_label=x_label,
            x_unit=x_unit,
            y_label=y_label,
            y_unit=y_unit,
            z_label="Occupancy",
            z_unit="%",
            levels=levels,
            colormap="inferno",
            title=title or f"Spectral Persistence Density ({capture.frame_count} frames)",
        )

    if variant == "periodic_folding":
        fold = report.periodic_folding
        f_edges = _strictly_increasing_edges(freqs)
        p_edges = np.arange(fold.used_period_frames + 1, dtype=np.float64) - 0.5
        levels = _safe_levels(fold.phase_spectra_display, symmetric=is_watts, unit=unit)
        cmap = "CET-D1" if is_watts else "viridis"
        if swap_axes:
            values = fold.phase_spectra_display.T
            x_edges, y_edges = p_edges, f_edges
            x_label, x_unit, y_label, y_unit = f"Recurrence phase (mod {fold.used_period_frames})", "", "Frequency", "Hz"
        else:
            values = fold.phase_spectra_display
            x_edges, y_edges = f_edges, p_edges
            x_label, x_unit, y_label, y_unit = "Frequency", "Hz", f"Recurrence phase (mod {fold.used_period_frames})", ""
        return export_heatmap_figure(
            Path(path),
            values=values,
            x_edges=x_edges,
            y_edges=y_edges,
            view_ranges=((float(x_edges[0]), float(x_edges[-1])), (float(y_edges[0]), float(y_edges[-1]))),
            x_label=x_label,
            x_unit=x_unit,
            y_label=y_label,
            y_unit=y_unit,
            z_label=f"Phase mean ({y_axis_label})",
            z_unit=unit,
            levels=levels,
            colormap=cmap,
            title=title or f"Periodic Phase Folding (X = {fold.used_period_frames} frames)",
        )

    if variant == "peak_hits":
        hits = report.peak_hits
        traces = [
            {
                "name": f"Threshold exceedance (> {report.config.threshold_sigma:g} σ)",
                "x": freqs,
                "y": hits.exceedance_percent,
                "color": "#0072B2",
                "width": 1.6,
            }
        ]
        peak_pct = (100.0 / max(1, capture.frame_count)) * hits.local_peak_counts.astype(np.float64)
        traces.append(
            {
                "name": "Local peak-hit rate",
                "x": freqs,
                "y": peak_pct,
                "color": "#D55E00",
                "width": 1.4,
            }
        )
        y_range = _safe_y_range([hits.exceedance_percent, peak_pct], unit="%")
        return export_spectrum_figure(
            Path(path),
            traces=traces,
            view_ranges=(x_range, (max(0.0, y_range[0]), max(1.0, y_range[1]))),
            x_label="Frequency",
            x_unit="Hz",
            y_label="Frame hit rate",
            y_unit="%",
            title=title or f"Peak-Hit & Threshold Exceedance ({capture.frame_count} frames)",
        )

    traces: list[dict] = []
    arrays: list[np.ndarray] = []

    if variant == "clusters":
        traces.append(
            {"name": "Naive linear mean (all)", "x": freqs, "y": env.linear_mean_display, "color": "#666666", "width": 1.2}
        )
        arrays.append(env.linear_mean_display)
        for idx, cluster in enumerate(report.clusters):
            color = "#888888" if cluster.is_quiet_baseline else _VARIANT_PALETTE[idx % len(_VARIANT_PALETTE)]
            traces.append(
                {
                    "name": f"{cluster.label} ({cluster.frame_count} fr, {cluster.occupancy_fraction * 100:.0f}%)",
                    "x": freqs,
                    "y": cluster.mean_display,
                    "color": color,
                    "width": 1.2 if cluster.is_quiet_baseline else 1.7,
                }
            )
            arrays.append(cluster.mean_display)
        default_title = f"Similar-Frame Clusters — Linear Power Sum ({capture.frame_count} frames)"
    elif variant == "templates":
        traces.append(
            {"name": "Naive linear mean", "x": freqs, "y": env.linear_mean_display, "color": "#666666", "width": 1.2}
        )
        arrays.append(env.linear_mean_display)
        for idx, group in enumerate(report.template_groups):
            traces.append(
                {
                    "name": f"{group.label} ({group.frame_count} fr, sim {group.mean_similarity:.2f})",
                    "x": freqs,
                    "y": group.mean_display,
                    "color": _VARIANT_PALETTE[idx % len(_VARIANT_PALETTE)],
                    "width": 1.7,
                }
            )
            arrays.append(group.mean_display)
        if report.anchored_match is not None:
            am = report.anchored_match
            traces.append(
                {
                    "name": f"{am.label} ({am.frame_count} fr)",
                    "x": freqs,
                    "y": am.mean_display,
                    "color": "#CC79A7",
                    "width": 1.8,
                }
            )
            arrays.append(am.mean_display)
        default_title = f"Template-Matched Frame Summing ({capture.frame_count} frames)"
    elif variant == "peak_groups":
        traces.append(
            {"name": "Naive linear mean", "x": freqs, "y": env.linear_mean_display, "color": "#666666", "width": 1.2}
        )
        arrays.append(env.linear_mean_display)
        for idx, group in enumerate(report.peak_groups):
            f_txt = format_quantity_auto(group.center_frequency_hz, DIMENSION_FREQUENCY)
            traces.append(
                {
                    "name": f"Peak @ {f_txt} ({group.frame_count} fr)",
                    "x": freqs,
                    "y": group.mean_display,
                    "color": _VARIANT_PALETTE[idx % len(_VARIANT_PALETTE)],
                    "width": 1.7,
                }
            )
            arrays.append(group.mean_display)
        default_title = f"Peak-Frequency Grouped Summing ({capture.frame_count} frames)"
    else:  # envelopes
        for name, arr, color, width in (
            ("Max hold", env.max_hold_display, "#D55E00", 1.5),
            ("P99", env.p99_display, "#CC79A7", 1.5),
            ("P95", env.p95_display, "#0072B2", 1.6),
            ("Linear mean", env.linear_mean_display, "#009E73", 1.4),
            ("Median (P50)", env.median_display, "#666666", 1.2),
        ):
            traces.append({"name": name, "x": freqs, "y": arr, "color": color, "width": width})
            arrays.append(arr)
        default_title = f"Robust Envelopes vs Naive Mean ({capture.frame_count} frames)"

    return export_spectrum_figure(
        Path(path),
        traces=traces,
        view_ranges=(x_range, _safe_y_range(arrays, unit=unit)),
        x_label="Frequency",
        x_unit="Hz",
        y_label=y_axis_label,
        y_unit=unit,
        title=title or default_title,
    )


def export_transient_bundle(
    base_path: str | Path,
    report: TransientAnalysisReport,
    *,
    variant: str = "clusters",
    title: str | None = None,
    swap_axes: bool = False,
) -> TransientExportBundle:
    """Export both TXT tables and both 300-dpi PNG figures sharing one base name."""
    if variant not in ANALYSIS_EXPORT_VARIANTS:
        raise ValueError(
            f"Unsupported analysis export variant {variant!r}; expected one of {ANALYSIS_EXPORT_VARIANTS}."
        )
    base = _normalize_base_path(base_path)
    spec_txt, var_txt = export_transient_text_files(base, report)
    spec_png = base.with_name(f"{base.name}_spectrogram.png")
    analysis_png = base.with_name(f"{base.name}_{variant}.png")
    export_spectrogram_png(spec_png, report, title=title, swap_axes=swap_axes)
    export_transient_analysis_png(analysis_png, report, variant=variant, title=title, swap_axes=swap_axes)
    return TransientExportBundle(
        spectrogram_txt=spec_txt,
        variants_txt=var_txt,
        spectrogram_png=spec_png,
        analysis_png=analysis_png,
    )
