"""Multi-variant detection and coherent summing for time-varying spectra.

Designed for rapidly oscillating or intermittent excitations (such as AC-current
driven MTJ / spintronic spectra) where naive time-averaging washes out peaks.
Supports optional reference / white-noise subtraction in dB (gain/floor
normalization) or linear power (signed watts residual). All spectral averaging
converts dBm to linear power (watts) via ``dbm_to_w`` before averaging and never
mutates raw acquired frames.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime

import numpy as np
from numpy.typing import ArrayLike
from scipy.signal import find_peaks

from .processing import frequency_grids_match
from .streaming_statistics import dbm_to_w

_MAD_TO_SIGMA = 1.4826
_MIN_NOISE_SIGMA_DB = 0.05
_MIN_NOISE_SIGMA_W = 1e-24

REFERENCE_SUBTRACTION_MODES: tuple[str, ...] = (
    "none",
    "difference_db",
    "subtract_power_signed",
)


def w_to_dbm(powers_w: ArrayLike) -> np.ndarray:
    """Convert positive finite watts to dBm with strict domain validation."""
    values = np.asarray(powers_w, dtype=np.float64)
    if values.size == 0 or not np.all(np.isfinite(values)) or np.any(values <= 0.0):
        raise ValueError("Linear power values must be finite and strictly positive in watts.")
    return 10.0 * np.log10(values) + 30.0


def _rows_dbm_to_w(powers_dbm_rows: np.ndarray) -> np.ndarray:
    rows = np.asarray(powers_dbm_rows, dtype=np.float64)
    with np.errstate(over="ignore", under="ignore", invalid="ignore"):
        powers_w = np.power(10.0, (rows - 30.0) / 10.0)
    if not np.all(np.isfinite(powers_w)) or np.any(powers_w <= 0.0):
        if rows.ndim == 2:
            for row in rows:
                dbm_to_w(row)
        else:
            dbm_to_w(rows)
        raise ValueError("dBm values cannot be represented as positive finite float64 watts.")
    return powers_w


def linear_power_mean_dbm(powers_dbm_rows: np.ndarray) -> np.ndarray:
    """Average a 2D block of spectra (N, F) in linear watts and return dBm (F,)."""
    rows = np.asarray(powers_dbm_rows, dtype=np.float64)
    if rows.ndim != 2 or rows.shape[0] < 1 or rows.shape[1] < 2:
        raise ValueError("Linear power averaging requires a non-empty (N, F) array with F >= 2.")
    powers_w = _rows_dbm_to_w(rows)
    mean_w = np.mean(powers_w, axis=0, dtype=np.float64)
    return w_to_dbm(mean_w)


@dataclass(frozen=True, slots=True)
class TransientReferenceSpectrum:
    """Immutable validated white-noise / baseline reference spectrum in dBm."""

    frequencies_hz: np.ndarray
    powers_dbm: np.ndarray
    label: str = "Reference"

    def __post_init__(self) -> None:
        freqs = np.array(self.frequencies_hz, dtype=np.float64, copy=True)
        powers = np.array(self.powers_dbm, dtype=np.float64, copy=True)
        if freqs.ndim != 1 or freqs.size < 2:
            raise ValueError("Reference frequency grid must be 1D with at least two points.")
        if not np.all(np.isfinite(freqs)) or np.any(np.diff(freqs) <= 0.0):
            raise ValueError("Reference frequency grid must be finite and strictly increasing in Hz.")
        if powers.ndim != 1 or powers.shape != freqs.shape:
            raise ValueError("Reference power array must match the reference frequency grid length.")
        if not np.all(np.isfinite(powers)):
            raise ValueError("Reference power values must be finite in dBm.")
        freqs.setflags(write=False)
        powers.setflags(write=False)
        object.__setattr__(self, "frequencies_hz", freqs)
        object.__setattr__(self, "powers_dbm", powers)
        object.__setattr__(self, "label", str(self.label or "Reference"))


@dataclass(frozen=True, slots=True)
class SpectrogramCapture:
    """Immutable validated N-frame spectrum matrix on a single frequency grid."""

    frequencies_hz: np.ndarray
    timestamps_s: np.ndarray
    powers_dbm: np.ndarray
    acquired_at_utc: tuple[datetime, ...] = ()
    source_label: str = "TRAC1"
    metadata: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        freqs = np.array(self.frequencies_hz, dtype=np.float64, copy=True)
        times = np.array(self.timestamps_s, dtype=np.float64, copy=True)
        powers = np.array(self.powers_dbm, dtype=np.float64, copy=True)

        if freqs.ndim != 1 or freqs.size < 2:
            raise ValueError("Frequency grid must be 1D with at least two points.")
        if not np.all(np.isfinite(freqs)):
            raise ValueError("Frequency grid must contain only finite values in Hz.")
        if np.any(np.diff(freqs) <= 0.0):
            raise ValueError("Frequency grid must be strictly increasing in Hz.")

        if times.ndim != 1 or times.size < 1:
            raise ValueError("Timestamps must be a non-empty 1D array in seconds.")
        if not np.all(np.isfinite(times)):
            raise ValueError("Timestamps must contain only finite values in seconds.")
        if times.size > 1 and np.any(np.diff(times) < 0.0):
            raise ValueError("Timestamps must be non-decreasing in seconds.")

        if powers.ndim != 2 or powers.shape != (times.size, freqs.size):
            raise ValueError(
                f"Spectrogram powers shape {powers.shape} does not match "
                f"(frames={times.size}, points={freqs.size})."
            )
        if not np.all(np.isfinite(powers)):
            raise ValueError("Spectrogram powers must contain only finite dBm values.")

        if self.acquired_at_utc and len(self.acquired_at_utc) != times.size:
            raise ValueError("UTC timestamp tuple length must match frame count.")

        freqs.setflags(write=False)
        times.setflags(write=False)
        powers.setflags(write=False)
        object.__setattr__(self, "frequencies_hz", freqs)
        object.__setattr__(self, "timestamps_s", times)
        object.__setattr__(self, "powers_dbm", powers)
        object.__setattr__(self, "acquired_at_utc", tuple(self.acquired_at_utc))
        object.__setattr__(self, "metadata", dict(self.metadata))

    @property
    def frame_count(self) -> int:
        return int(self.powers_dbm.shape[0])

    @property
    def point_count(self) -> int:
        return int(self.powers_dbm.shape[1])

    @property
    def duration_s(self) -> float:
        if self.frame_count < 2:
            return 0.0
        return float(self.timestamps_s[-1] - self.timestamps_s[0])

    def to_reference(self, *, label: str | None = None) -> TransientReferenceSpectrum:
        """Average all frames in linear power (W -> dBm) as a white-noise reference."""
        mean_dbm = linear_power_mean_dbm(self.powers_dbm)
        return TransientReferenceSpectrum(
            frequencies_hz=self.frequencies_hz,
            powers_dbm=mean_dbm,
            label=label or f"Captured white noise ({self.frame_count} fr)",
        )


@dataclass(frozen=True, slots=True)
class TransientAnalysisConfig:
    """Explicit validated parameters for all transient spectrogram algorithms."""

    threshold_sigma: float = 3.5
    min_peak_prominence_db: float = 2.0
    cluster_count: int = 4
    similarity_threshold: float = 0.55
    anchor_frame_index: int | None = None
    peak_tolerance_hz: float = 0.0
    manual_period_frames: int | None = None
    max_period_frames: int = 120
    persistence_power_bins: int = 80
    max_template_groups: int = 8
    max_peak_groups: int = 12
    reference_mode: str = "none"

    def __post_init__(self) -> None:
        if (
            isinstance(self.threshold_sigma, bool)
            or not math.isfinite(self.threshold_sigma)
            or self.threshold_sigma <= 0.0
        ):
            raise ValueError("threshold_sigma must be finite and positive.")
        if (
            isinstance(self.min_peak_prominence_db, bool)
            or not math.isfinite(self.min_peak_prominence_db)
            or self.min_peak_prominence_db < 0.0
        ):
            raise ValueError("min_peak_prominence_db must be finite and non-negative.")
        if type(self.cluster_count) is not int or not 2 <= self.cluster_count <= 20:
            raise ValueError("cluster_count must be an integer between 2 and 20.")
        if (
            isinstance(self.similarity_threshold, bool)
            or not math.isfinite(self.similarity_threshold)
            or not 0.05 <= self.similarity_threshold <= 1.0
        ):
            raise ValueError("similarity_threshold must be between 0.05 and 1.0.")
        if self.anchor_frame_index is not None and (
            type(self.anchor_frame_index) is not int or self.anchor_frame_index < 0
        ):
            raise ValueError("anchor_frame_index must be a non-negative integer or None.")
        if (
            isinstance(self.peak_tolerance_hz, bool)
            or not math.isfinite(self.peak_tolerance_hz)
            or self.peak_tolerance_hz < 0.0
        ):
            raise ValueError("peak_tolerance_hz must be finite and non-negative.")
        if self.manual_period_frames is not None and (
            type(self.manual_period_frames) is not int or self.manual_period_frames < 2
        ):
            raise ValueError("manual_period_frames must be an integer >= 2 or None.")
        if type(self.max_period_frames) is not int or self.max_period_frames < 2:
            raise ValueError("max_period_frames must be an integer >= 2.")
        if type(self.persistence_power_bins) is not int or not 10 <= self.persistence_power_bins <= 400:
            raise ValueError("persistence_power_bins must be between 10 and 400.")
        if type(self.max_template_groups) is not int or self.max_template_groups < 1:
            raise ValueError("max_template_groups must be >= 1.")
        if type(self.max_peak_groups) is not int or self.max_peak_groups < 1:
            raise ValueError("max_peak_groups must be >= 1.")
        if self.reference_mode not in REFERENCE_SUBTRACTION_MODES:
            raise ValueError(
                f"Unsupported reference_mode {self.reference_mode!r}; expected one of {REFERENCE_SUBTRACTION_MODES}."
            )


@dataclass(frozen=True, slots=True)
class FrameClusterSummary:
    cluster_id: int
    label: str
    is_quiet_baseline: bool
    frame_indices: tuple[int, ...]
    occupancy_fraction: float
    mean_power_dbm: np.ndarray
    mean_display: np.ndarray
    peak_frequency_hz: float | None
    peak_amplitude_dbm: float | None
    peak_display_value: float | None
    peak_excess_db: float

    @property
    def frame_count(self) -> int:
        return len(self.frame_indices)


@dataclass(frozen=True, slots=True)
class TemplateMatchGroup:
    group_id: int
    label: str
    anchor_frame_index: int
    frame_indices: tuple[int, ...]
    occupancy_fraction: float
    mean_similarity: float
    mean_power_dbm: np.ndarray
    mean_display: np.ndarray
    peak_frequency_hz: float | None
    peak_amplitude_dbm: float | None
    peak_display_value: float | None
    peak_excess_db: float

    @property
    def frame_count(self) -> int:
        return len(self.frame_indices)


@dataclass(frozen=True, slots=True)
class PeakFrequencyGroup:
    group_id: int
    label: str
    center_frequency_hz: float
    tolerance_hz: float
    frame_indices: tuple[int, ...]
    occupancy_fraction: float
    mean_power_dbm: np.ndarray
    mean_display: np.ndarray
    peak_amplitude_dbm: float
    peak_display_value: float
    peak_excess_db: float

    @property
    def frame_count(self) -> int:
        return len(self.frame_indices)


@dataclass(frozen=True, slots=True)
class PeriodicFoldingResult:
    lags: np.ndarray
    autocorrelation: np.ndarray
    detected_period_frames: int | None
    used_period_frames: int
    confidence: float
    phase_spectra_dbm: np.ndarray
    phase_spectra_display: np.ndarray
    phase_frame_counts: tuple[int, ...]
    phase_peak_excess_db: np.ndarray
    best_phase_index: int
    quietest_phase_index: int


@dataclass(frozen=True, slots=True)
class PeakHitStatistics:
    exceedance_percent: np.ndarray
    local_peak_counts: np.ndarray
    local_peak_weighted_db: np.ndarray
    frame_activity_sigma: np.ndarray
    frame_peak_frequency_hz: np.ndarray
    active_frame_mask: np.ndarray


@dataclass(frozen=True, slots=True)
class PersistenceDensityMap:
    frequency_edges_hz: np.ndarray
    power_edges_dbm: np.ndarray
    value_unit: str
    counts: np.ndarray
    density_percent: np.ndarray


@dataclass(frozen=True, slots=True)
class RobustEnvelopes:
    linear_mean_dbm: np.ndarray
    linear_mean_display: np.ndarray
    median_dbm: np.ndarray
    median_display: np.ndarray
    noise_sigma_db: np.ndarray
    max_hold_dbm: np.ndarray
    max_hold_display: np.ndarray
    min_hold_dbm: np.ndarray
    min_hold_display: np.ndarray
    p95_dbm: np.ndarray
    p95_display: np.ndarray
    p99_dbm: np.ndarray
    p99_display: np.ndarray
    p95_minus_median_db: np.ndarray
    p99_minus_median_db: np.ndarray
    p95_minus_median_display: np.ndarray
    p99_minus_median_display: np.ndarray
    temporal_std_db: np.ndarray
    temporal_std_display: np.ndarray
    temporal_kurtosis: np.ndarray
    active_mean_dbm: np.ndarray | None
    active_mean_display: np.ndarray | None
    quiet_mean_dbm: np.ndarray | None
    quiet_mean_display: np.ndarray | None


@dataclass(frozen=True, slots=True)
class TransientAnalysisReport:
    capture: SpectrogramCapture
    config: TransientAnalysisConfig
    envelopes: RobustEnvelopes
    peak_hits: PeakHitStatistics
    persistence: PersistenceDensityMap
    clusters: tuple[FrameClusterSummary, ...]
    template_groups: tuple[TemplateMatchGroup, ...]
    anchored_match: TemplateMatchGroup | None
    peak_groups: tuple[PeakFrequencyGroup, ...]
    periodic_folding: PeriodicFoldingResult
    frame_cluster_labels: np.ndarray
    reference_mode: str = "none"
    value_unit: str = "dBm"
    reference: TransientReferenceSpectrum | None = None
    display_matrix: np.ndarray = field(default_factory=lambda: np.empty((0, 0), dtype=np.float64))

    @property
    def active_frame_count(self) -> int:
        return int(np.count_nonzero(self.peak_hits.active_frame_mask))

    @property
    def active_fraction(self) -> float:
        return self.active_frame_count / max(1, self.capture.frame_count)


def _readonly(array: np.ndarray) -> np.ndarray:
    array.setflags(write=False)
    return array


def _frequency_edges(frequencies_hz: np.ndarray) -> np.ndarray:
    diffs = np.diff(frequencies_hz)
    edges = np.empty(frequencies_hz.size + 1, dtype=np.float64)
    edges[1:-1] = frequencies_hz[:-1] + 0.5 * diffs
    edges[0] = frequencies_hz[0] - 0.5 * diffs[0]
    edges[-1] = frequencies_hz[-1] + 0.5 * diffs[-1]
    return _readonly(edges)


def _apply_ref_to_spectrum(
    spectrum_dbm: np.ndarray,
    reference_mode: str,
    ref_dbm: np.ndarray | None,
    ref_w: np.ndarray | None,
) -> np.ndarray:
    if reference_mode == "none" or ref_dbm is None:
        return spectrum_dbm.copy()
    if reference_mode == "difference_db":
        return spectrum_dbm - ref_dbm
    assert ref_w is not None
    return _rows_dbm_to_w(spectrum_dbm) - ref_w


def _mean_pair_for_rows(
    raw_rows_dbm: np.ndarray,
    raw_rows_w: np.ndarray,
    reference_mode: str,
    ref_dbm: np.ndarray | None,
    ref_w: np.ndarray | None,
) -> tuple[np.ndarray, np.ndarray]:
    """Return (mean_raw_dbm, mean_display) computed strictly in linear power (watts)."""
    mean_w = np.mean(raw_rows_w, axis=0, dtype=np.float64)
    mean_dbm = w_to_dbm(mean_w)
    if reference_mode == "none" or ref_dbm is None:
        return _readonly(mean_dbm), _readonly(mean_dbm.copy())
    if reference_mode == "difference_db":
        return _readonly(mean_dbm), _readonly(mean_dbm - ref_dbm)
    assert ref_w is not None
    return _readonly(mean_dbm), _readonly(mean_w - ref_w)


def _peak_summary(
    frequencies_hz: np.ndarray,
    spectrum_dbm: np.ndarray,
    spectrum_display: np.ndarray,
    baseline_dbm: np.ndarray,
    noise_sigma_db: np.ndarray,
    *,
    is_quiet: bool = False,
) -> tuple[float | None, float | None, float | None, float]:
    excess_db = spectrum_dbm - baseline_dbm
    best_idx = int(np.argmax(excess_db / np.maximum(noise_sigma_db, _MIN_NOISE_SIGMA_DB)))
    peak_excess = float(excess_db[best_idx])
    if is_quiet:
        return None, None, None, peak_excess
    return (
        float(frequencies_hz[best_idx]),
        float(spectrum_dbm[best_idx]),
        float(spectrum_display[best_idx]),
        peak_excess,
    )


def _compute_envelopes(
    powers_dbm: np.ndarray,
    powers_w: np.ndarray,
    display_matrix: np.ndarray,
    active_mask: np.ndarray,
    median_dbm: np.ndarray,
    noise_sigma_db: np.ndarray,
    reference_mode: str,
    ref_dbm: np.ndarray | None,
    ref_w: np.ndarray | None,
) -> RobustEnvelopes:
    linear_mean_dbm, linear_mean_display = _mean_pair_for_rows(
        powers_dbm, powers_w, reference_mode, ref_dbm, ref_w
    )
    max_hold_dbm = np.max(powers_dbm, axis=0)
    min_hold_dbm = np.min(powers_dbm, axis=0)
    p95_dbm, p99_dbm = np.percentile(powers_dbm, (95.0, 99.0), axis=0)

    median_display = np.median(display_matrix, axis=0)
    max_hold_display = np.max(display_matrix, axis=0)
    min_hold_display = np.min(display_matrix, axis=0)
    p95_display, p99_display = np.percentile(display_matrix, (95.0, 99.0), axis=0)

    p95_excess_db = p95_dbm - median_dbm
    p99_excess_db = p99_dbm - median_dbm
    p95_excess_disp = p95_display - median_display
    p99_excess_disp = p99_display - median_display

    centered_db = powers_dbm - np.mean(powers_dbm, axis=0, keepdims=True)
    var_db = np.mean(centered_db * centered_db, axis=0)
    std_db = np.sqrt(np.maximum(var_db, 0.0))

    centered_disp = display_matrix - np.mean(display_matrix, axis=0, keepdims=True)
    var_disp = np.mean(centered_disp * centered_disp, axis=0)
    std_disp = np.sqrt(np.maximum(var_disp, 0.0))

    m4 = np.mean(centered_disp**4, axis=0)
    with np.errstate(divide="ignore", invalid="ignore"):
        kurtosis = np.where(var_disp > 1e-36, (m4 / np.maximum(var_disp * var_disp, 1e-72)) - 3.0, 0.0)
    kurtosis = np.nan_to_num(kurtosis, nan=0.0, posinf=0.0, neginf=0.0)

    if np.any(active_mask):
        active_mean_dbm, active_mean_disp = _mean_pair_for_rows(
            powers_dbm[active_mask], powers_w[active_mask], reference_mode, ref_dbm, ref_w
        )
    else:
        active_mean_dbm, active_mean_disp = None, None

    quiet_mask = ~active_mask
    if np.any(quiet_mask):
        quiet_mean_dbm, quiet_mean_disp = _mean_pair_for_rows(
            powers_dbm[quiet_mask], powers_w[quiet_mask], reference_mode, ref_dbm, ref_w
        )
    else:
        quiet_mean_dbm, quiet_mean_disp = None, None

    return RobustEnvelopes(
        linear_mean_dbm=linear_mean_dbm,
        linear_mean_display=linear_mean_display,
        median_dbm=_readonly(median_dbm.copy()),
        median_display=_readonly(median_display),
        noise_sigma_db=_readonly(noise_sigma_db.copy()),
        max_hold_dbm=_readonly(max_hold_dbm),
        max_hold_display=_readonly(max_hold_display),
        min_hold_dbm=_readonly(min_hold_dbm),
        min_hold_display=_readonly(min_hold_display),
        p95_dbm=_readonly(p95_dbm),
        p95_display=_readonly(p95_display),
        p99_dbm=_readonly(p99_dbm),
        p99_display=_readonly(p99_display),
        p95_minus_median_db=_readonly(p95_excess_db),
        p99_minus_median_db=_readonly(p99_excess_db),
        p95_minus_median_display=_readonly(p95_excess_disp),
        p99_minus_median_display=_readonly(p99_excess_disp),
        temporal_std_db=_readonly(std_db),
        temporal_std_display=_readonly(std_disp),
        temporal_kurtosis=_readonly(kurtosis),
        active_mean_dbm=active_mean_dbm,
        active_mean_display=active_mean_disp,
        quiet_mean_dbm=quiet_mean_dbm,
        quiet_mean_display=quiet_mean_disp,
    )


def _compute_peak_hits(
    frequencies_hz: np.ndarray,
    excess_db: np.ndarray,
    z_score: np.ndarray,
    active_mask: np.ndarray,
    config: TransientAnalysisConfig,
) -> PeakHitStatistics:
    n_frames, n_points = excess_db.shape
    exceed_mask = (z_score >= config.threshold_sigma) & (excess_db >= config.min_peak_prominence_db)
    exceedance_percent = (100.0 / n_frames) * np.sum(exceed_mask, axis=0, dtype=np.float64)

    local_counts = np.zeros(n_points, dtype=np.int64)
    local_weighted = np.zeros(n_points, dtype=np.float64)
    frame_peak_freq = np.full(n_frames, np.nan, dtype=np.float64)
    prom_z = max(1.5, config.threshold_sigma * 0.45)

    active_indices = np.flatnonzero(active_mask)
    for idx in active_indices:
        row_z = z_score[idx]
        row_excess = excess_db[idx]
        peaks, _props = find_peaks(row_z, height=config.threshold_sigma, prominence=prom_z)
        if peaks.size:
            valid = peaks[row_excess[peaks] >= config.min_peak_prominence_db]
            if valid.size:
                local_counts[valid] += 1
                local_weighted[valid] += row_excess[valid]
                best = valid[int(np.argmax(row_z[valid]))]
                frame_peak_freq[idx] = frequencies_hz[best]
                continue
        best = int(np.argmax(row_z))
        if row_z[best] >= config.threshold_sigma and row_excess[best] >= config.min_peak_prominence_db:
            local_counts[best] += 1
            local_weighted[best] += row_excess[best]
            frame_peak_freq[idx] = frequencies_hz[best]

    frame_activity = np.max(z_score, axis=1)
    return PeakHitStatistics(
        exceedance_percent=_readonly(exceedance_percent),
        local_peak_counts=_readonly(local_counts),
        local_peak_weighted_db=_readonly(local_weighted),
        frame_activity_sigma=_readonly(frame_activity),
        frame_peak_frequency_hz=_readonly(frame_peak_freq),
        active_frame_mask=_readonly(active_mask.copy()),
    )


def _compute_persistence(
    frequencies_hz: np.ndarray,
    display_matrix: np.ndarray,
    value_unit: str,
    n_bins: int,
) -> PersistenceDensityMap:
    n_frames, n_points = display_matrix.shape
    p_min = float(np.min(display_matrix))
    p_max = float(np.max(display_matrix))
    span = p_max - p_min
    if span <= 0.0:
        pad = max(abs(p_min) * 0.05, 1e-15 if value_unit == "W" else 1.0)
        p_min -= pad
        p_max += pad
    else:
        margin = 0.02 * span
        p_min -= margin
        p_max += margin

    power_edges = np.linspace(p_min, p_max, n_bins + 1, dtype=np.float64)
    step = (p_max - p_min) / n_bins
    bin_idx = np.clip(np.floor((display_matrix - p_min) / step).astype(np.int64), 0, n_bins - 1)
    counts = np.zeros((n_bins, n_points), dtype=np.int64)
    col_indices = np.broadcast_to(np.arange(n_points, dtype=np.int64), (n_frames, n_points))
    np.add.at(counts, (bin_idx.ravel(), col_indices.ravel()), 1)
    density_percent = (100.0 / n_frames) * counts.astype(np.float64)

    return PersistenceDensityMap(
        frequency_edges_hz=_frequency_edges(frequencies_hz),
        power_edges_dbm=_readonly(power_edges),
        value_unit=value_unit,
        counts=_readonly(counts),
        density_percent=_readonly(density_percent),
    )


def _cluster_similar_frames(
    frequencies_hz: np.ndarray,
    powers_dbm: np.ndarray,
    powers_w: np.ndarray,
    baseline_dbm: np.ndarray,
    noise_sigma_db: np.ndarray,
    unit_features: np.ndarray,
    frame_energy: np.ndarray,
    active_mask: np.ndarray,
    config: TransientAnalysisConfig,
    reference_mode: str,
    ref_dbm: np.ndarray | None,
    ref_w: np.ndarray | None,
) -> tuple[tuple[FrameClusterSummary, ...], np.ndarray]:
    n_frames = powers_dbm.shape[0]
    labels = np.full(n_frames, -1, dtype=np.int64)
    clusters: list[FrameClusterSummary] = []

    quiet_indices = np.flatnonzero(~active_mask)
    active_indices = np.flatnonzero(active_mask)

    if active_indices.size > 0:
        feats = unit_features[active_indices]
        energies = frame_energy[active_indices]
        k = min(config.cluster_count, active_indices.size)

        centroids = np.empty((k, feats.shape[1]), dtype=np.float64)
        first_pos = int(np.argmax(energies))
        centroids[0] = feats[first_pos]
        min_dist = np.ones(active_indices.size, dtype=np.float64)
        chosen_k = 1
        for c_idx in range(1, k):
            sims = feats @ centroids[c_idx - 1]
            dist = np.maximum(0.0, 1.0 - sims)
            min_dist = np.minimum(min_dist, dist)
            if float(np.max(min_dist)) <= 0.05:
                break
            next_pos = int(np.argmax(min_dist * np.sqrt(np.maximum(energies, 1e-6))))
            centroids[c_idx] = feats[next_pos]
            chosen_k += 1
        centroids = centroids[:chosen_k]

        assignments = np.zeros(active_indices.size, dtype=np.int64)
        for iteration in range(25):
            sims_matrix = feats @ centroids.T
            new_assignments = np.argmax(sims_matrix, axis=1)
            if np.array_equal(new_assignments, assignments) and iteration > 0:
                break
            assignments = new_assignments
            for c_idx in range(centroids.shape[0]):
                members = np.flatnonzero(assignments == c_idx)
                if members.size:
                    mean_vec = np.mean(feats[members], axis=0)
                    norm = float(np.linalg.norm(mean_vec))
                    if norm > 1e-12:
                        centroids[c_idx] = mean_vec / norm

        groups: list[tuple[np.ndarray, list[int]]] = []
        for c_idx in range(centroids.shape[0]):
            members = active_indices[assignments == c_idx]
            if members.size == 0:
                continue
            mean_vec = np.mean(unit_features[members], axis=0)
            norm = float(np.linalg.norm(mean_vec))
            unit_vec = mean_vec / norm if norm > 1e-12 else mean_vec
            merged = False
            for g_idx, (g_vec, g_members) in enumerate(groups):
                if float(np.dot(g_vec, unit_vec)) > 0.90:
                    combined = g_members + members.tolist()
                    comb_vec = np.mean(unit_features[combined], axis=0)
                    comb_norm = float(np.linalg.norm(comb_vec))
                    groups[g_idx] = (comb_vec / comb_norm if comb_norm > 1e-12 else comb_vec, combined)
                    merged = True
                    break
            if not merged:
                groups.append((unit_vec, members.tolist()))

        if active_indices.size >= 4:
            recurring = [item for item in groups if len(item[1]) >= 2]
            if recurring:
                dropped_singletons = [idx for _vec, mems in groups if len(mems) < 2 for idx in mems]
                groups = recurring
                if dropped_singletons:
                    quiet_indices = np.sort(
                        np.concatenate([quiet_indices, np.asarray(dropped_singletons, dtype=np.int64)])
                    )

        groups.sort(key=lambda item: len(item[1]), reverse=True)
        for state_num, (_vec, member_list) in enumerate(groups, start=1):
            member_arr = np.asarray(sorted(member_list), dtype=np.int64)
            mean_dbm, mean_disp = _mean_pair_for_rows(
                powers_dbm[member_arr], powers_w[member_arr], reference_mode, ref_dbm, ref_w
            )
            peak_f, peak_a, peak_d, peak_ex = _peak_summary(
                frequencies_hz, mean_dbm, mean_disp, baseline_dbm, noise_sigma_db, is_quiet=False
            )
            labels[member_arr] = state_num
            clusters.append(
                FrameClusterSummary(
                    cluster_id=state_num,
                    label=f"State {state_num}",
                    is_quiet_baseline=False,
                    frame_indices=tuple(int(i) for i in member_arr),
                    occupancy_fraction=float(member_arr.size / n_frames),
                    mean_power_dbm=mean_dbm,
                    mean_display=mean_disp,
                    peak_frequency_hz=peak_f,
                    peak_amplitude_dbm=peak_a,
                    peak_display_value=peak_d,
                    peak_excess_db=peak_ex,
                )
            )

    if quiet_indices.size > 0:
        quiet_dbm, quiet_disp = _mean_pair_for_rows(
            powers_dbm[quiet_indices], powers_w[quiet_indices], reference_mode, ref_dbm, ref_w
        )
        _pf, _pa, _pd, quiet_ex = _peak_summary(
            frequencies_hz, quiet_dbm, quiet_disp, baseline_dbm, noise_sigma_db, is_quiet=True
        )
        labels[quiet_indices] = 0
        clusters.append(
            FrameClusterSummary(
                cluster_id=0,
                label="Quiet baseline",
                is_quiet_baseline=True,
                frame_indices=tuple(int(i) for i in quiet_indices),
                occupancy_fraction=float(quiet_indices.size / n_frames),
                mean_power_dbm=quiet_dbm,
                mean_display=quiet_disp,
                peak_frequency_hz=None,
                peak_amplitude_dbm=None,
                peak_display_value=None,
                peak_excess_db=quiet_ex,
            )
        )

    return tuple(clusters), _readonly(labels)


def _discover_template_groups(
    frequencies_hz: np.ndarray,
    powers_dbm: np.ndarray,
    powers_w: np.ndarray,
    baseline_dbm: np.ndarray,
    noise_sigma_db: np.ndarray,
    unit_features: np.ndarray,
    frame_energy: np.ndarray,
    active_mask: np.ndarray,
    config: TransientAnalysisConfig,
    reference_mode: str,
    ref_dbm: np.ndarray | None,
    ref_w: np.ndarray | None,
) -> tuple[tuple[TemplateMatchGroup, ...], TemplateMatchGroup | None]:
    n_frames = powers_dbm.shape[0]
    remaining = np.flatnonzero(active_mask)
    groups: list[TemplateMatchGroup] = []

    while remaining.size >= 2 and len(groups) < config.max_template_groups:
        seed_pos = int(np.argmax(frame_energy[remaining]))
        seed_idx = int(remaining[seed_pos])
        seed_vec = unit_features[seed_idx]

        sims = unit_features[remaining] @ seed_vec
        matched_mask = sims >= config.similarity_threshold
        matched = remaining[matched_mask]
        if matched.size < 2:
            remaining = np.delete(remaining, seed_pos)
            continue

        refined = np.mean(unit_features[matched], axis=0)
        norm = float(np.linalg.norm(refined))
        if norm > 1e-12:
            refined = refined / norm
            sims_refined = unit_features[remaining] @ refined
            matched_mask = sims_refined >= config.similarity_threshold
            if np.count_nonzero(matched_mask) >= 2:
                matched = remaining[matched_mask]
                sims = sims_refined

        matched_sims = sims[matched_mask]
        mean_dbm, mean_disp = _mean_pair_for_rows(
            powers_dbm[matched], powers_w[matched], reference_mode, ref_dbm, ref_w
        )
        peak_f, peak_a, peak_d, peak_ex = _peak_summary(
            frequencies_hz, mean_dbm, mean_disp, baseline_dbm, noise_sigma_db, is_quiet=False
        )
        group_id = len(groups) + 1
        groups.append(
            TemplateMatchGroup(
                group_id=group_id,
                label=f"Template {group_id} (frame #{seed_idx})",
                anchor_frame_index=seed_idx,
                frame_indices=tuple(int(i) for i in np.sort(matched)),
                occupancy_fraction=float(matched.size / n_frames),
                mean_similarity=float(np.mean(matched_sims)),
                mean_power_dbm=mean_dbm,
                mean_display=mean_disp,
                peak_frequency_hz=peak_f,
                peak_amplitude_dbm=peak_a,
                peak_display_value=peak_d,
                peak_excess_db=peak_ex,
            )
        )
        remaining = remaining[~matched_mask]

    anchored_match: TemplateMatchGroup | None = None
    if config.anchor_frame_index is not None:
        anchor = min(config.anchor_frame_index, n_frames - 1)
        anchor_vec = unit_features[anchor]
        if float(np.linalg.norm(anchor_vec)) > 1e-12:
            sims_all = unit_features @ anchor_vec
            matched_mask = sims_all >= config.similarity_threshold
            matched_mask[anchor] = True
            matched = np.flatnonzero(matched_mask)
            mean_sim = float(np.mean(sims_all[matched]))
        else:
            matched = np.array([anchor], dtype=np.int64)
            mean_sim = 1.0
        mean_dbm, mean_disp = _mean_pair_for_rows(
            powers_dbm[matched], powers_w[matched], reference_mode, ref_dbm, ref_w
        )
        peak_f, peak_a, peak_d, peak_ex = _peak_summary(
            frequencies_hz, mean_dbm, mean_disp, baseline_dbm, noise_sigma_db, is_quiet=False
        )
        anchored_match = TemplateMatchGroup(
            group_id=0,
            label=f"Anchor match (frame #{anchor})",
            anchor_frame_index=anchor,
            frame_indices=tuple(int(i) for i in matched),
            occupancy_fraction=float(matched.size / n_frames),
            mean_similarity=mean_sim,
            mean_power_dbm=mean_dbm,
            mean_display=mean_disp,
            peak_frequency_hz=peak_f,
            peak_amplitude_dbm=peak_a,
            peak_display_value=peak_d,
            peak_excess_db=peak_ex,
        )

    return tuple(groups), anchored_match


def _group_frames_by_peak(
    frequencies_hz: np.ndarray,
    powers_dbm: np.ndarray,
    powers_w: np.ndarray,
    baseline_dbm: np.ndarray,
    noise_sigma_db: np.ndarray,
    frame_peak_freq: np.ndarray,
    config: TransientAnalysisConfig,
    reference_mode: str,
    ref_dbm: np.ndarray | None,
    ref_w: np.ndarray | None,
) -> tuple[PeakFrequencyGroup, ...]:
    n_frames = powers_dbm.shape[0]
    span_hz = float(frequencies_hz[-1] - frequencies_hz[0])
    step_hz = float(np.median(np.diff(frequencies_hz)))
    tol_hz = config.peak_tolerance_hz if config.peak_tolerance_hz > 0.0 else max(3.0 * step_hz, 0.015 * span_hz)

    valid = np.flatnonzero(np.isfinite(frame_peak_freq))
    if valid.size < 2:
        return ()

    remaining = valid.copy()
    groups: list[PeakFrequencyGroup] = []
    while remaining.size >= 2 and len(groups) < config.max_peak_groups:
        rem_freqs = frame_peak_freq[remaining]
        dist_matrix = np.abs(rem_freqs[:, None] - rem_freqs[None, :])
        counts = np.sum(dist_matrix <= tol_hz, axis=1)
        best_pos = int(np.argmax(counts))
        if int(counts[best_pos]) < 2:
            break
        center_seed = float(rem_freqs[best_pos])
        member_mask = np.abs(rem_freqs - center_seed) <= tol_hz
        members = remaining[member_mask]
        center_hz = float(np.median(frame_peak_freq[members]))
        member_mask = np.abs(rem_freqs - center_hz) <= tol_hz
        members = remaining[member_mask]
        center_hz = float(np.median(frame_peak_freq[members]))

        mean_dbm, mean_disp = _mean_pair_for_rows(
            powers_dbm[members], powers_w[members], reference_mode, ref_dbm, ref_w
        )
        _pf, peak_a, peak_d, peak_ex = _peak_summary(
            frequencies_hz, mean_dbm, mean_disp, baseline_dbm, noise_sigma_db, is_quiet=False
        )
        group_id = len(groups) + 1
        groups.append(
            PeakFrequencyGroup(
                group_id=group_id,
                label=f"Peak group {group_id}",
                center_frequency_hz=center_hz,
                tolerance_hz=tol_hz,
                frame_indices=tuple(int(i) for i in np.sort(members)),
                occupancy_fraction=float(members.size / n_frames),
                mean_power_dbm=mean_dbm,
                mean_display=mean_disp,
                peak_amplitude_dbm=float(peak_a) if peak_a is not None else float(np.max(mean_dbm)),
                peak_display_value=float(peak_d) if peak_d is not None else float(np.max(mean_disp)),
                peak_excess_db=peak_ex,
            )
        )
        remaining = remaining[~member_mask]

    return tuple(groups)


def _fold_periodic_frames(
    powers_dbm: np.ndarray,
    powers_w: np.ndarray,
    baseline_dbm: np.ndarray,
    excess_pos: np.ndarray,
    config: TransientAnalysisConfig,
    reference_mode: str,
    ref_dbm: np.ndarray | None,
    ref_w: np.ndarray | None,
) -> PeriodicFoldingResult:
    n_frames, n_points = powers_dbm.shape
    max_lag = min(config.max_period_frames, n_frames // 2)
    if max_lag < 2:
        lags = np.array([1], dtype=np.int64)
        acorr = np.array([0.0], dtype=np.float64)
        mean_dbm, mean_disp = _mean_pair_for_rows(powers_dbm, powers_w, reference_mode, ref_dbm, ref_w)
        excess = np.array([float(np.max(mean_dbm - baseline_dbm))], dtype=np.float64)
        return PeriodicFoldingResult(
            lags=_readonly(lags),
            autocorrelation=_readonly(acorr),
            detected_period_frames=None,
            used_period_frames=1,
            confidence=0.0,
            phase_spectra_dbm=_readonly(mean_dbm.reshape(1, n_points).copy()),
            phase_spectra_display=_readonly(mean_disp.reshape(1, n_points).copy()),
            phase_frame_counts=(n_frames,),
            phase_peak_excess_db=_readonly(excess),
            best_phase_index=0,
            quietest_phase_index=0,
        )

    centered = excess_pos - np.mean(excess_pos, axis=0, keepdims=True)
    row_energy = np.sum(centered * centered, axis=1)
    total_energy = float(np.sum(row_energy))

    lags = np.arange(1, max_lag + 1, dtype=np.int64)
    acorr = np.zeros(lags.size, dtype=np.float64)
    if total_energy > 1e-9:
        fft_len = 1 << math.ceil(math.log2(2 * n_frames))
        spec = np.fft.rfft(centered, n=fft_len, axis=0)
        power_spec = np.sum(spec.real * spec.real + spec.imag * spec.imag, axis=1)
        raw_corr = np.fft.irfft(power_spec, n=fft_len)[: max_lag + 1]
        prefix_energy = np.concatenate(([0.0], np.cumsum(row_energy)))
        for idx, lag in enumerate(lags):
            e_left = prefix_energy[n_frames - lag]
            e_right = prefix_energy[n_frames] - prefix_energy[lag]
            denom = math.sqrt(max(e_left * e_right, 0.0))
            if denom > 1e-12:
                acorr[idx] = float(np.clip(raw_corr[lag] / denom, -1.0, 1.0))

    candidate_acorr = acorr[1:]
    max_val = float(np.max(candidate_acorr)) if candidate_acorr.size else 0.0
    detected_period: int | None = None
    confidence = 0.0
    if max_val >= 0.15:
        threshold = 0.80 * max_val
        for offset in range(candidate_acorr.size):
            val = float(candidate_acorr[offset])
            if val < threshold:
                continue
            left_ok = offset == 0 or val >= float(candidate_acorr[offset - 1])
            right_ok = offset == candidate_acorr.size - 1 or val >= float(candidate_acorr[offset + 1])
            if left_ok and right_ok:
                detected_period = int(lags[offset + 1])
                confidence = float(np.clip(val, 0.0, 1.0))
                break
        if detected_period is None:
            best_offset = int(np.argmax(candidate_acorr))
            detected_period = int(lags[best_offset + 1])
            confidence = float(np.clip(max_val, 0.0, 1.0))

    if config.manual_period_frames is not None:
        used_period = min(config.manual_period_frames, n_frames)
    elif detected_period is not None:
        used_period = detected_period
    else:
        used_period = min(max(2, min(8, n_frames)), n_frames)

    phase_spectra_dbm = np.empty((used_period, n_points), dtype=np.float64)
    phase_spectra_disp = np.empty((used_period, n_points), dtype=np.float64)
    phase_counts: list[int] = []
    phase_excess = np.empty(used_period, dtype=np.float64)
    for phase in range(used_period):
        members = np.arange(phase, n_frames, used_period, dtype=np.int64)
        phase_counts.append(int(members.size))
        spec_dbm, spec_disp = _mean_pair_for_rows(
            powers_dbm[members], powers_w[members], reference_mode, ref_dbm, ref_w
        )
        phase_spectra_dbm[phase] = spec_dbm
        phase_spectra_disp[phase] = spec_disp
        phase_excess[phase] = float(np.max(spec_dbm - baseline_dbm))

    best_phase = int(np.argmax(phase_excess))
    quietest_phase = int(np.argmin(phase_excess))

    return PeriodicFoldingResult(
        lags=_readonly(lags),
        autocorrelation=_readonly(acorr),
        detected_period_frames=detected_period,
        used_period_frames=used_period,
        confidence=confidence,
        phase_spectra_dbm=_readonly(phase_spectra_dbm),
        phase_spectra_display=_readonly(phase_spectra_disp),
        phase_frame_counts=tuple(phase_counts),
        phase_peak_excess_db=_readonly(phase_excess),
        best_phase_index=best_phase,
        quietest_phase_index=quietest_phase,
    )


def analyze_transient_spectrogram(
    capture: SpectrogramCapture,
    config: TransientAnalysisConfig | None = None,
    *,
    reference: TransientReferenceSpectrum | None = None,
) -> TransientAnalysisReport:
    """Run all transient-excitation detection and similar-frame summing variants."""
    if not isinstance(capture, SpectrogramCapture):
        raise TypeError("Expected a validated SpectrogramCapture instance.")
    cfg = config if config is not None else TransientAnalysisConfig()

    freqs = capture.frequencies_hz
    powers = capture.powers_dbm
    powers_w = _rows_dbm_to_w(powers)

    ref_mode = cfg.reference_mode
    ref_dbm: np.ndarray | None = None
    ref_w: np.ndarray | None = None
    active_reference: TransientReferenceSpectrum | None = None

    if ref_mode != "none":
        if reference is None:
            raise ValueError("Reference subtraction is enabled, but no reference spectrum was provided.")
        if not isinstance(reference, TransientReferenceSpectrum):
            raise TypeError("Expected a validated TransientReferenceSpectrum instance.")
        if not frequency_grids_match(freqs, reference.frequencies_hz):
            raise ValueError("Reference frequency grid does not match the spectrogram capture grid.")
        active_reference = reference
        ref_dbm = reference.powers_dbm
        ref_w = _rows_dbm_to_w(ref_dbm)
        if ref_mode == "difference_db":
            value_unit = "dB"
            display_matrix = powers - ref_dbm[None, :]
        else:
            value_unit = "W"
            display_matrix = powers_w - ref_w[None, :]
    else:
        value_unit = "dBm"
        display_matrix = powers.copy()

    median_dbm = np.median(powers, axis=0)
    if ref_dbm is not None:
        # External white-noise reference defines the true zero-signal floor,
        # allowing detection even for high-duty-cycle (>50%) excitations.
        baseline_dbm = ref_dbm
        excess_db = powers - ref_dbm[None, :]
        mad = np.median(np.abs(excess_db - np.median(excess_db, axis=0)), axis=0)
        sigma_raw = _MAD_TO_SIGMA * mad
        median_sigma = float(np.median(sigma_raw))
        sigma_floor = max(median_sigma * 0.1, _MIN_NOISE_SIGMA_DB)
        # Cap inflated per-bin MAD (e.g. bins active ~50% of frames) near receiver noise scale
        sigma_cap = max(median_sigma * 2.5, _MIN_NOISE_SIGMA_DB * 4.0)
        noise_sigma_db = np.clip(sigma_raw, sigma_floor, sigma_cap)
    else:
        baseline_dbm = median_dbm
        excess_db = powers - median_dbm[None, :]
        mad = np.median(np.abs(excess_db), axis=0)
        sigma_raw = _MAD_TO_SIGMA * mad
        median_sigma = float(np.median(sigma_raw))
        sigma_floor = max(median_sigma * 0.1, _MIN_NOISE_SIGMA_DB)
        noise_sigma_db = np.maximum(sigma_raw, sigma_floor)

    z_score = excess_db / noise_sigma_db

    excess_pos = np.maximum(0.0, z_score - cfg.threshold_sigma * 0.6)
    frame_energy = np.sum(excess_pos * excess_pos, axis=1)
    norms = np.sqrt(frame_energy)[:, None]
    unit_features = np.divide(excess_pos, np.maximum(norms, 1e-12))

    active_mask = np.any(
        (z_score >= cfg.threshold_sigma) & (excess_db >= cfg.min_peak_prominence_db),
        axis=1,
    )

    envelopes = _compute_envelopes(
        powers, powers_w, display_matrix, active_mask, median_dbm, noise_sigma_db, ref_mode, ref_dbm, ref_w
    )
    peak_hits = _compute_peak_hits(freqs, excess_db, z_score, active_mask, cfg)
    persistence = _compute_persistence(freqs, display_matrix, value_unit, cfg.persistence_power_bins)
    clusters, frame_labels = _cluster_similar_frames(
        freqs, powers, powers_w, baseline_dbm, noise_sigma_db, unit_features, frame_energy, active_mask, cfg, ref_mode, ref_dbm, ref_w
    )
    template_groups, anchored_match = _discover_template_groups(
        freqs, powers, powers_w, baseline_dbm, noise_sigma_db, unit_features, frame_energy, active_mask, cfg, ref_mode, ref_dbm, ref_w
    )
    peak_groups = _group_frames_by_peak(
        freqs, powers, powers_w, baseline_dbm, noise_sigma_db, peak_hits.frame_peak_frequency_hz, cfg, ref_mode, ref_dbm, ref_w
    )
    periodic_folding = _fold_periodic_frames(
        powers, powers_w, baseline_dbm, excess_pos, cfg, ref_mode, ref_dbm, ref_w
    )

    return TransientAnalysisReport(
        capture=capture,
        config=cfg,
        envelopes=envelopes,
        peak_hits=peak_hits,
        persistence=persistence,
        clusters=clusters,
        template_groups=template_groups,
        anchored_match=anchored_match,
        peak_groups=peak_groups,
        periodic_folding=periodic_folding,
        frame_cluster_labels=frame_labels,
        reference_mode=ref_mode,
        value_unit=value_unit,
        reference=active_reference,
        display_matrix=_readonly(display_matrix),
    )
