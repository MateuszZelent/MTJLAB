"""Physics-grounded 1D/2D Fourier, comb, oscillation, regime, and SVD analysis.

Pure NumPy/SciPy scientific core (zero Qt imports) for analyzing non-stationary
spintronic / vortex MTJ microwave spectrograms acquired as
:class:`~app.spectrum.transient_analysis.SpectrogramCapture` objects:

1. **Frequency-axis 1D FFT (cepstrum / quefrency) & comb spacing**:
   Extracts comb periodicity via both single/mean-spectrum and shift-invariant
   frame-averaged frequency-axis FFT magnitude (quefrency :math:`\\tau = 1/\\Delta f`)
   plus energy-normalized frequency-axis autocorrelation and comb tooth detection.
2. **Time-axis 1D FFT & uneven-timestamp Lomb-Scargle oscillation analysis**:
   Quantifies AM (band-integrated power) and FM (tracked dominant ridge and
   spectral centroid) modulation frequencies under real VISA polling jitter,
   together with a 2D RF-vs-modulation-frequency waterfall.
3. **2D FFT of the spectrogram (comb delay x modulation frequency)**:
   Maps the uniformly resampled, 2D-Hann-windowed spectrogram into the dual
   ``(mod_freq_hz, delay_s)`` plane to separate stationary comb carriers,
   FM/AM modulation satellites, and directional chirps.
4. **Ridge dynamics, Shannon spectral entropy, regime change-points & SVD**:
   Tracks instantaneous spectral moments, detects abrupt regime transitions via
   a sliding-window mean+std novelty curve that averages out fast oscillations,
   and extracts exact top-k SVD spectral/temporal modes via Gram eigendecomposition.

All physical quantities carry explicit SI units (``_hz``, ``_s``, ``_dbm``,
``_db``, ``_w``), never mutate raw captures, and validate finite inputs strictly.
"""

from __future__ import annotations

import csv
import json
import math
import os
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

import numpy as np
from scipy.fft import irfft as _sp_irfft
from scipy.fft import rfft as _sp_rfft
from scipy.fft import rfft2 as _sp_rfft2
from scipy.linalg import eigh
from scipy.ndimage import maximum_filter
from scipy.signal import detrend, find_peaks, lombscargle

from .processing import frequency_grids_match
from .transient_analysis import (
    REFERENCE_SUBTRACTION_MODES,
    SpectrogramCapture,
    TransientReferenceSpectrum,
    linear_power_mean_dbm,
)

COMB_SPECTRUM_MODES: tuple[str, ...] = ("mean", "max", "frame", "best_frame")

_LN10_OVER_10 = math.log(10.0) / 10.0
_10_OVER_LN10 = 10.0 / math.log(10.0)
_MAD_TO_SIGMA = 1.4826
_MAX_CEPSTRUM_AVG_FRAMES = 64
_MAX_LOMBSCARGLE_FREQS = 768
_NOVELTY_MAX_RF_BINS = 512
_SVD_RANDOMIZED_ELEMENTS_THRESHOLD = 2_000_000


def _readonly(array: np.ndarray) -> np.ndarray:
    array.setflags(write=False)
    return array


def _validate_finite_float(
    value: object,
    *,
    name: str,
    positive: bool = False,
    non_negative: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, np.integer, np.floating)):
        raise TypeError(f"{name} must be a finite real number, got {value!r}.")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{name} must be finite, got {value!r}.")
    if positive and numeric <= 0.0:
        raise ValueError(f"{name} must be strictly positive, got {numeric}.")
    if non_negative and numeric < 0.0:
        raise ValueError(f"{name} must be non-negative, got {numeric}.")
    return numeric


def _validate_positive_int(value: object, *, name: str, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, np.integer)):
        raise TypeError(f"{name} must be an integer >= {minimum}, got {value!r}.")
    numeric = int(value)
    if numeric < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {numeric}.")
    return numeric


def _extract_reference_arrays(
    reference: TransientReferenceSpectrum | Any,
) -> tuple[np.ndarray, np.ndarray]:
    """Validate and extract ``(frequencies_hz, powers_dbm)`` from a reference object."""
    if isinstance(reference, TransientReferenceSpectrum):
        freqs = np.asarray(reference.frequencies_hz, dtype=np.float64)
        powers = np.asarray(reference.powers_dbm, dtype=np.float64)
    elif hasattr(reference, "trace") and hasattr(reference.trace, "frequencies_hz"):
        freqs = np.asarray(reference.trace.frequencies_hz, dtype=np.float64)
        powers = np.asarray(reference.trace.powers_dbm, dtype=np.float64)
    elif hasattr(reference, "frequencies_hz") and hasattr(reference, "powers_dbm"):
        freqs = np.asarray(reference.frequencies_hz, dtype=np.float64)
        powers = np.asarray(reference.powers_dbm, dtype=np.float64)
    else:
        raise TypeError(
            "reference must be a TransientReferenceSpectrum or ReferenceSpectrum, "
            f"got {type(reference).__name__}."
        )
    if freqs.ndim != 1 or freqs.size < 2 or powers.ndim != 1 or powers.shape != freqs.shape:
        raise ValueError("Reference spectrum must have matching 1D arrays with >= 2 points.")
    if not np.all(np.isfinite(freqs)) or np.any(np.diff(freqs) <= 0.0):
        raise ValueError("Reference frequency grid must be finite and strictly increasing in Hz.")
    if not np.all(np.isfinite(powers)):
        raise ValueError("Reference power values must be finite in dBm.")
    return freqs, powers


def _signed_power_residual_w(powers_dbm: np.ndarray, ref_dbm: np.ndarray) -> np.ndarray:
    """Compute signed linear power difference ``P_sig(W) - P_ref(W)`` with precision safety."""
    sig = np.asarray(powers_dbm, dtype=np.float64)
    ref = np.asarray(ref_dbm, dtype=np.float64)[None, :]
    with np.errstate(over="ignore", under="ignore", divide="ignore", invalid="ignore"):
        high = np.maximum(sig, ref)
        delta_db = np.abs(sig - ref)
        fraction = -np.expm1(-delta_db * _LN10_OVER_10)
        residual_w = np.sign(sig - ref) * np.power(10.0, (high - 30.0) / 10.0) * fraction
        residual_w = np.where(sig == ref, 0.0, residual_w)
    if not np.all(np.isfinite(residual_w)):
        raise ValueError(
            "Signed linear power subtraction exceeds representable finite float64 watts."
        )
    return residual_w


class PreparedSpectrogramRoi(NamedTuple):
    """Clean, finite, read-only ROI slice of a spectrogram capture."""

    frequencies_hz: np.ndarray
    timestamps_s: np.ndarray
    matrix: np.ndarray
    unit: str


def prepare_spectrogram_roi(
    capture: SpectrogramCapture,
    *,
    reference: TransientReferenceSpectrum | Any | None = None,
    reference_mode: str = "none",
    f_min_hz: float | None = None,
    f_max_hz: float | None = None,
    t_min_s: float | None = None,
    t_max_s: float | None = None,
) -> PreparedSpectrogramRoi:
    """Validate, apply optional reference subtraction, and crop a spectrogram ROI.

    Returns a 4-element :class:`PreparedSpectrogramRoi` named tuple
    ``(frequencies_hz, timestamps_s, matrix, unit)`` where ``matrix`` has shape
    ``(n_frames, n_freq)`` and all arrays are finite, contiguous float64, and
    read-only.
    """
    if not isinstance(capture, SpectrogramCapture):
        raise TypeError(
            f"Expected a validated SpectrogramCapture instance, got {type(capture).__name__}."
        )
    if reference_mode not in REFERENCE_SUBTRACTION_MODES:
        raise ValueError(
            f"Unsupported reference_mode {reference_mode!r}; "
            f"expected one of {REFERENCE_SUBTRACTION_MODES}."
        )

    freqs_full = np.asarray(capture.frequencies_hz, dtype=np.float64)
    times_full = np.asarray(capture.timestamps_s, dtype=np.float64)
    powers_full = np.asarray(capture.powers_dbm, dtype=np.float64)

    if not (
        np.all(np.isfinite(freqs_full))
        and np.all(np.isfinite(times_full))
        and np.all(np.isfinite(powers_full))
    ):
        raise ValueError("SpectrogramCapture contains non-finite values.")

    f_lo = None if f_min_hz is None else _validate_finite_float(f_min_hz, name="f_min_hz")
    f_hi = None if f_max_hz is None else _validate_finite_float(f_max_hz, name="f_max_hz")
    if f_lo is not None and f_hi is not None and f_lo >= f_hi:
        raise ValueError(
            f"Frequency ROI bounds must satisfy f_min_hz < f_max_hz, got [{f_lo}, {f_hi}] Hz."
        )

    t_lo = None if t_min_s is None else _validate_finite_float(t_min_s, name="t_min_s")
    t_hi = None if t_max_s is None else _validate_finite_float(t_max_s, name="t_max_s")
    if t_lo is not None and t_hi is not None and t_lo > t_hi:
        raise ValueError(
            f"Time ROI bounds must satisfy t_min_s <= t_max_s, got [{t_lo}, {t_hi}] s."
        )

    ref_dbm_full: np.ndarray | None = None
    if reference_mode != "none":
        if reference is None:
            raise ValueError(
                f"reference_mode={reference_mode!r} requires a validated reference spectrum."
            )
        ref_freqs, ref_powers = _extract_reference_arrays(reference)
        if not frequency_grids_match(freqs_full, ref_freqs):
            raise ValueError(
                "Reference frequency grid does not match the spectrogram capture grid."
            )
        ref_dbm_full = ref_powers

    f_mask = np.ones(freqs_full.size, dtype=bool)
    if f_lo is not None:
        f_mask &= freqs_full >= f_lo
    if f_hi is not None:
        f_mask &= freqs_full <= f_hi
    if int(np.count_nonzero(f_mask)) < 2:
        raise ValueError(
            "Frequency ROI must include at least 2 frequency bins "
            f"(capture span: [{freqs_full[0]:.6g}, {freqs_full[-1]:.6g}] Hz)."
        )

    t_mask = np.ones(times_full.size, dtype=bool)
    if t_lo is not None:
        t_mask &= times_full >= t_lo
    if t_hi is not None:
        t_mask &= times_full <= t_hi
    if int(np.count_nonzero(t_mask)) < 1:
        raise ValueError(
            "Time ROI must include at least 1 frame "
            f"(capture span: [{times_full[0]:.6g}, {times_full[-1]:.6g}] s)."
        )

    freqs = np.ascontiguousarray(freqs_full[f_mask], dtype=np.float64)
    times = np.ascontiguousarray(times_full[t_mask], dtype=np.float64)
    powers_roi = np.ascontiguousarray(powers_full[np.ix_(t_mask, f_mask)], dtype=np.float64)

    if reference_mode == "none":
        matrix = powers_roi
        unit = "dBm"
    elif reference_mode == "difference_db":
        assert ref_dbm_full is not None
        matrix = np.ascontiguousarray(powers_roi - ref_dbm_full[f_mask][None, :], dtype=np.float64)
        unit = "dB"
    else:
        assert ref_dbm_full is not None
        matrix = np.ascontiguousarray(
            _signed_power_residual_w(powers_roi, ref_dbm_full[f_mask]),
            dtype=np.float64,
        )
        unit = "W"

    if not np.all(np.isfinite(matrix)):
        raise ValueError("Prepared spectrogram ROI matrix contains non-finite values.")

    return PreparedSpectrogramRoi(
        frequencies_hz=_readonly(freqs),
        timestamps_s=_readonly(times),
        matrix=_readonly(matrix),
        unit=unit,
    )


# ---------------------------------------------------------------------------
# Internal numerical primitives
# ---------------------------------------------------------------------------


def _parabolic_peak_offset(left: float, center: float, right: float) -> float:
    """Return sub-bin offset in ``[-0.5, 0.5]`` from 3-point quadratic interpolation."""
    denom = left - 2.0 * center + right
    if not math.isfinite(denom) or abs(denom) < 1e-18:
        return 0.0
    delta = 0.5 * (left - right) / denom
    if not math.isfinite(delta):
        return 0.0
    return float(np.clip(delta, -0.5, 0.5))


def _ensure_uniform_freq_axis(
    frequencies_hz: np.ndarray,
    matrix: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, float]:
    """Return a uniform frequency grid, resampled matrix if non-uniform, and ``df_hz``."""
    diffs = np.diff(frequencies_hz)
    df_med = float(np.median(diffs))
    max_rel_err = float(np.max(np.abs(diffs - df_med))) / max(df_med, 1e-30)
    if max_rel_err <= 1e-3:
        return frequencies_hz, matrix, df_med
    n_f = frequencies_hz.size
    uniform_f = np.linspace(frequencies_hz[0], frequencies_hz[-1], n_f, dtype=np.float64)
    df_u = float(uniform_f[1] - uniform_f[0])
    # Vectorized linear interpolation along axis 1
    idx_hi = np.clip(np.searchsorted(frequencies_hz, uniform_f, side="right"), 1, n_f - 1)
    idx_lo = idx_hi - 1
    f_lo = frequencies_hz[idx_lo]
    f_hi = frequencies_hz[idx_hi]
    alpha = np.where(f_hi > f_lo, (uniform_f - f_lo) / np.maximum(f_hi - f_lo, 1e-30), 0.0)
    resampled = matrix[:, idx_lo] + (matrix[:, idx_hi] - matrix[:, idx_lo]) * alpha[None, :]
    return uniform_f, resampled, df_u


def _block_average_rf(
    frequencies_hz: np.ndarray,
    matrix: np.ndarray,
    max_bins: int,
    *,
    unit: str,
) -> tuple[np.ndarray, np.ndarray, float]:
    """Anti-aliased vectorized block reduction along the RF axis (axis 1)."""
    _n_frames, n_freq = matrix.shape
    if n_freq <= max_bins:
        df = float(np.median(np.diff(frequencies_hz)))
        return frequencies_hz.copy(), matrix, df

    edges = np.linspace(0, n_freq, max_bins + 1, dtype=np.int64)
    starts = edges[:-1]
    counts = np.diff(edges).astype(np.float64)
    out_freq = np.add.reduceat(frequencies_hz, starts) / counts

    if unit == "dBm":
        # Overflow-safe linear-power block average via per-frame shifted exponentials
        row_max = np.max(matrix, axis=1, keepdims=True)
        shifted_lin = np.exp((matrix - row_max) * _LN10_OVER_10)
        block_lin = np.add.reduceat(shifted_lin, starts, axis=1) / counts[None, :]
        out_mat = row_max + _10_OVER_LN10 * np.log(np.maximum(block_lin, 1e-300))
    else:
        out_mat = np.add.reduceat(matrix, starts, axis=1) / counts[None, :]

    df = float(np.median(np.diff(out_freq)))
    return out_freq, np.ascontiguousarray(out_mat, dtype=np.float64), df


def _fast_linear_detrend_rows(rows: np.ndarray) -> np.ndarray:
    """Closed-form O(N*F) linear detrend along axis 1 for uniformly spaced samples."""
    n_cols = rows.shape[1]
    if n_cols < 2:
        return np.zeros_like(rows, dtype=np.float64)
    x = np.linspace(-1.0, 1.0, n_cols, dtype=np.float64)
    denom = float(np.dot(x, x))
    mean = np.mean(rows, axis=1, keepdims=True)
    centered = rows - mean
    slope = (centered @ x) / denom
    return centered - slope[:, None] * x[None, :]


def _strictly_increasing_time_for_interp(elapsed_s: np.ndarray) -> np.ndarray:
    """Nudge duplicate consecutive timestamps slightly for interpolation only."""
    t = np.asarray(elapsed_s, dtype=np.float64)
    if t.size < 2:
        return t.copy()
    diffs = np.diff(t)
    if np.all(diffs > 0.0):
        return t
    pos = diffs[diffs > 0.0]
    eps = (float(np.median(pos)) * 1e-6) if pos.size else 1e-6
    fixed = t.copy()
    for i in range(1, fixed.size):
        if fixed[i] <= fixed[i - 1]:
            fixed[i] = fixed[i - 1] + eps
    return fixed


def _resample_uniform_time(
    elapsed_s: np.ndarray,
    data: np.ndarray,
    dt_median_s: float,
) -> tuple[np.ndarray, np.ndarray, float]:
    """Linearly resample 1D ``(N,)`` or 2D ``(N, F)`` data onto a uniform time grid."""
    t_src = _strictly_increasing_time_for_interp(elapsed_s)
    duration = float(t_src[-1] - t_src[0])
    n_src = t_src.size
    if dt_median_s > 0.0 and duration > 0.0:
        n_target = round(duration / dt_median_s) + 1
        n_target = max(n_src, min(n_target, max(n_src * 4, 2)))
    else:
        n_target = n_src
    t_uniform = np.linspace(t_src[0], t_src[-1], n_target, dtype=np.float64)
    dt_u = float(t_uniform[1] - t_uniform[0]) if n_target >= 2 else 0.0

    if data.ndim == 1:
        return t_uniform, np.interp(t_uniform, t_src, data), dt_u

    idx_hi = np.clip(np.searchsorted(t_src, t_uniform, side="right"), 1, n_src - 1)
    idx_lo = idx_hi - 1
    t_lo = t_src[idx_lo]
    t_hi = t_src[idx_hi]
    alpha = np.where(t_hi > t_lo, (t_uniform - t_lo) / np.maximum(t_hi - t_lo, 1e-30), 0.0)
    resampled = data[idx_lo, :] + (data[idx_hi, :] - data[idx_lo, :]) * alpha[:, None]
    return t_uniform, resampled, dt_u


def _linear_detrend_uneven(t_s: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Remove best-fit line ``a*t + b`` from unevenly sampled 1D series ``y(t)``."""
    n = y.size
    if n < 2:
        return np.zeros_like(y, dtype=np.float64)
    t_mean = float(np.mean(t_s))
    y_mean = float(np.mean(y))
    tc = t_s - t_mean
    yc = y - y_mean
    denom = float(np.dot(tc, tc))
    if denom <= 1e-30:
        return yc
    slope = float(np.dot(tc, yc)) / denom
    return yc - slope * tc


def _compute_band_power_and_moments(
    frequencies_hz: np.ndarray,
    matrix: np.ndarray,
    unit: str,
) -> tuple[
    np.ndarray,
    str,
    np.ndarray,
    np.ndarray,
    np.ndarray,
    np.ndarray,
    np.ndarray,
    np.ndarray,
]:
    """Compute band power, ridge freq/power, centroid, bandwidth, and Shannon entropy fast."""
    n_frames, n_freq = matrix.shape
    peak_idx = np.argmax(matrix, axis=1)
    ridge_power = matrix[np.arange(n_frames), peak_idx].astype(np.float64, copy=True)
    ridge_freq = frequencies_hz[peak_idx].astype(np.float64, copy=True)

    # 3-point parabolic sub-bin refinement for interior maxima
    interior = (peak_idx > 0) & (peak_idx < n_freq - 1)
    if np.any(interior):
        rows = np.flatnonzero(interior)
        idx = peak_idx[rows]
        y_l = matrix[rows, idx - 1]
        y_c = matrix[rows, idx]
        y_r = matrix[rows, idx + 1]
        denom = y_l - 2.0 * y_c + y_r
        valid = np.abs(denom) > 1e-15
        delta = np.zeros_like(y_c)
        delta[valid] = np.clip(0.5 * (y_l[valid] - y_r[valid]) / denom[valid], -0.5, 0.5)
        f_l = frequencies_hz[idx - 1]
        f_c = frequencies_hz[idx]
        f_r = frequencies_hz[idx + 1]
        step = np.where(delta >= 0.0, f_r - f_c, f_c - f_l)
        ridge_freq[rows] = np.clip(f_c + delta * step, frequencies_hz[0], frequencies_hz[-1])

    # Single-pass band power + non-negative excess weights (in-place to avoid large temporaries)
    if unit in {"dBm", "dB"}:
        row_max = ridge_power[:, None]
        work = np.subtract(matrix, row_max)
        work *= _LN10_OVER_10
        np.maximum(work, -700.0, out=work)
        np.exp(work, out=work)
        band_power = (
            ridge_power
            + _10_OVER_LN10 * np.log(np.maximum(np.mean(work, axis=1), 1e-300))
        )
        band_power_unit = unit

        # Fast per-frame noise floor (exact median for <=1024 bins, strided >=512-sample median above)
        if n_freq > 1024:
            floor_stride = max(1, n_freq // 512)
            frame_floor = np.median(matrix[:, ::floor_stride], axis=1, keepdims=True)
        else:
            k_med = n_freq // 2
            frame_floor = np.partition(matrix, k_med, axis=1)[:, k_med : k_med + 1]
        floor_rel_exp = np.exp(np.maximum((frame_floor - row_max) * _LN10_OVER_10, -700.0))
        work -= floor_rel_exp
        np.maximum(work, 0.0, out=work)
        weights = work
    else:
        band_power = np.mean(matrix, axis=1, dtype=np.float64)
        band_power_unit = "W"
        if n_freq > 1024:
            floor_stride = max(1, n_freq // 512)
            frame_floor = np.median(matrix[:, ::floor_stride], axis=1, keepdims=True)
        else:
            k_med = n_freq // 2
            frame_floor = np.partition(matrix, k_med, axis=1)[:, k_med : k_med + 1]
        weights = np.maximum(0.0, matrix - frame_floor)

    weight_sum = np.sum(weights, axis=1)
    has_signal = weight_sum > 1e-30
    probs = weights
    if np.any(has_signal):
        probs[has_signal] /= weight_sum[has_signal, None]
    if np.any(~has_signal):
        probs[~has_signal] = 1.0 / float(n_freq)

    # Shifted BLAS matrix-vector products avoid allocating (N, F) frequency-diff arrays
    f_mid = 0.5 * (float(frequencies_hz[0]) + float(frequencies_hz[-1]))
    f_shift = frequencies_hz - f_mid
    c_shift = probs @ f_shift
    centroid = c_shift + f_mid
    variance = np.maximum((probs @ (f_shift * f_shift)) - (c_shift * c_shift), 0.0)
    bandwidth = np.sqrt(variance)

    # Shannon spectral entropy via single natural log on positive entries
    ln2 = math.log(2.0)
    max_ln = math.log(float(n_freq))
    entropy_nats = np.zeros(n_frames, dtype=np.float64)
    # Process in modest chunks to keep temporary memory tiny and cache-hot
    chunk = 64
    for start in range(0, n_frames, chunk):
        p_blk = probs[start : start + chunk]
        nz = p_blk > 0.0
        terms = np.zeros_like(p_blk)
        p_nz = p_blk[nz]
        terms[nz] = -p_nz * np.log(p_nz)
        entropy_nats[start : start + chunk] = np.sum(terms, axis=1)

    entropy_bits = entropy_nats / ln2
    entropy_norm = (
        np.clip(entropy_nats / max_ln, 0.0, 1.0) if max_ln > 0.0 else np.zeros(n_frames)
    )

    return (
        band_power,
        band_power_unit,
        ridge_freq,
        ridge_power,
        centroid,
        bandwidth,
        entropy_norm,
        entropy_bits,
    )


def _energy_normalized_autocorr_1d(signal: np.ndarray, max_lag: int) -> np.ndarray:
    """Compute energy-normalized autocorrelation ``R[0..max_lag]`` via FFT."""
    n = signal.size
    out = np.zeros(max_lag + 1, dtype=np.float64)
    centered = signal - float(np.mean(signal))
    sq = centered * centered
    total_energy = float(np.sum(sq))
    if total_energy <= 1e-30 or n < 2:
        return out

    nfft = 1 << math.ceil(math.log2(max(2 * n, 2)))
    spec = np.fft.rfft(centered, n=nfft)
    raw = np.fft.irfft(spec.real * spec.real + spec.imag * spec.imag, n=nfft)[: max_lag + 1]
    prefix = np.concatenate(([0.0], np.cumsum(sq)))
    lags = np.arange(max_lag + 1, dtype=np.int64)
    e_left = prefix[n - lags]
    e_right = prefix[n] - prefix[lags]
    denom = np.sqrt(np.maximum(e_left * e_right, 0.0))
    valid = denom > 1e-30
    out[valid] = np.clip(raw[valid] / denom[valid], -1.0, 1.0)
    out[0] = 1.0
    return out


def _energy_normalized_autocorr_rows(rows: np.ndarray, max_lag: int) -> np.ndarray:
    """Average energy-normalized frequency-axis autocorrelation across frames (shift-invariant)."""
    n_rows, n_cols = rows.shape
    if n_rows < 1 or n_cols < 2:
        return np.zeros(max_lag + 1, dtype=np.float64)
    centered = rows - np.mean(rows, axis=1, keepdims=True)
    sq = centered * centered
    row_energy = np.sum(sq, axis=1)
    active = row_energy > 1e-30
    if not np.any(active):
        return np.zeros(max_lag + 1, dtype=np.float64)
    centered = centered[active]
    sq = sq[active]

    nfft = 1 << math.ceil(math.log2(max(2 * n_cols, 2)))
    workers = -1 if centered.size >= 200_000 else 1
    spec = _sp_rfft(centered, n=nfft, axis=1, workers=workers)
    raw = _sp_irfft(spec.real * spec.real + spec.imag * spec.imag, n=nfft, axis=1, workers=workers)[
        :, : max_lag + 1
    ]
    prefix = np.concatenate(
        (np.zeros((sq.shape[0], 1), dtype=np.float64), np.cumsum(sq, axis=1)),
        axis=1,
    )
    lags = np.arange(max_lag + 1, dtype=np.int64)
    e_left = prefix[:, n_cols - lags]
    e_right = prefix[:, n_cols : n_cols + 1] - prefix[:, lags]
    denom = np.sqrt(np.maximum(e_left * e_right, 0.0))
    with np.errstate(divide="ignore", invalid="ignore"):
        ac_rows = np.where(denom > 1e-30, np.clip(raw / np.maximum(denom, 1e-30), -1.0, 1.0), 0.0)
    ac_rows[:, 0] = 1.0
    return np.mean(ac_rows, axis=0, dtype=np.float64)


def _select_cepstrum_peak(
    quefrency_s: np.ndarray,
    magnitude: np.ndarray,
    *,
    span_hz: float,
    df_hz: float,
) -> tuple[float | None, float | None, float]:
    """Locate fundamental comb quefrency peak ``(tau_s, spacing_hz, contrast_snr)``."""
    if quefrency_s.size < 5 or span_hz <= 0.0 or df_hz <= 0.0:
        return None, None, 0.0
    # Require >= 1.8 intervals inside the span and >= 4 bins per comb period.
    tau_min = 1.8 / span_hz
    tau_max = 1.0 / (4.0 * df_hz)
    if tau_max <= tau_min:
        return None, None, 0.0

    band_mask = (quefrency_s >= tau_min) & (quefrency_s <= tau_max)
    band_idx = np.flatnonzero(band_mask)
    if band_idx.size < 3:
        return None, None, 0.0

    sub_mag = magnitude[band_idx]
    baseline = float(np.median(sub_mag))
    mad = float(np.median(np.abs(sub_mag - baseline)))
    sigma = max(_MAD_TO_SIGMA * mad, float(np.max(sub_mag)) * 1e-6, 1e-30)

    peaks, _ = find_peaks(sub_mag, prominence=max(sigma * 2.0, baseline * 0.25))
    if peaks.size == 0:
        local_best = int(np.argmax(sub_mag))
        best_val = float(sub_mag[local_best])
        snr = (best_val - baseline) / sigma
        if snr < 3.5:
            return None, None, 0.0
        global_idx = int(band_idx[local_best])
    else:
        best_peak = int(peaks[int(np.argmax(sub_mag[peaks]))])
        best_val = float(sub_mag[best_peak])
        snr = (best_val - baseline) / sigma
        if snr < 3.0:
            return None, None, 0.0
        # Prefer the earliest strong peak near the maximum if a harmonic is marginally taller
        strong = peaks[sub_mag[peaks] >= baseline + 0.80 * (best_val - baseline)]
        chosen_local = int(strong[0]) if strong.size else best_peak
        global_idx = int(band_idx[chosen_local])
        best_val = float(magnitude[global_idx])
        snr = (best_val - baseline) / sigma

    dtau = float(quefrency_s[1] - quefrency_s[0]) if quefrency_s.size >= 2 else 0.0
    offset = 0.0
    if 0 < global_idx < quefrency_s.size - 1:
        offset = _parabolic_peak_offset(
            float(magnitude[global_idx - 1]),
            float(magnitude[global_idx]),
            float(magnitude[global_idx + 1]),
        )
    tau_peak = float(quefrency_s[global_idx] + offset * dtau)
    if tau_peak <= 0.0 or not math.isfinite(tau_peak):
        return None, None, 0.0
    return tau_peak, 1.0 / tau_peak, float(snr)


def _select_autocorr_spacing(
    lag_hz: np.ndarray,
    autocorr: np.ndarray,
    *,
    df_hz: float,
) -> tuple[float | None, float]:
    """Locate fundamental comb spacing from energy-normalized autocorrelation."""
    if lag_hz.size < 6:
        return None, 0.0

    # Skip the central zero-lag peak until autocorrelation drops below 0.2 or hits first minimum
    start_idx = 2
    while start_idx < autocorr.size - 2:
        if autocorr[start_idx] <= 0.20:
            break
        if autocorr[start_idx] <= autocorr[start_idx - 1] and autocorr[start_idx] < autocorr[start_idx + 1]:
            break
        start_idx += 1
    start_idx = max(start_idx, 4)
    if start_idx >= autocorr.size - 2:
        return None, 0.0

    search = autocorr[start_idx:]
    peaks, _ = find_peaks(search, height=0.15, prominence=0.08)
    if peaks.size == 0:
        return None, 0.0

    peak_vals = search[peaks]
    max_val = float(np.max(peak_vals))
    # First strong local maximum rule avoids picking 2*Delta_f harmonic
    strong = peaks[peak_vals >= max(0.20, 0.72 * max_val)]
    chosen_rel = int(strong[0]) if strong.size else int(peaks[int(np.argmax(peak_vals))])
    global_idx = start_idx + chosen_rel
    peak_strength = float(autocorr[global_idx])

    offset = 0.0
    if 0 < global_idx < autocorr.size - 1:
        offset = _parabolic_peak_offset(
            float(autocorr[global_idx - 1]),
            float(autocorr[global_idx]),
            float(autocorr[global_idx + 1]),
        )
    spacing = float(lag_hz[global_idx] + offset * df_hz)
    if spacing <= 0.0 or not math.isfinite(spacing):
        return None, 0.0
    return spacing, peak_strength


def _estimate_noise_sigma_1d(values: np.ndarray) -> float:
    """Estimate high-frequency noise std from first differences via MAD."""
    if values.size < 3:
        return 0.0
    diffs = np.diff(values)
    mad = float(np.median(np.abs(diffs - float(np.median(diffs)))))
    return (_MAD_TO_SIGMA * mad) / math.sqrt(2.0)


# ---------------------------------------------------------------------------
# 1. Frequency-axis 1D FFT (Cepstrum) & Comb Spacing Analyzer
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FrequencyCombResult:
    """Frequency-axis cepstrum, autocorrelation, and comb-tooth analysis result."""

    frequencies_hz: np.ndarray
    spectrum_values: np.ndarray
    detrended_spectrum: np.ndarray
    spectrum_mode: str
    selected_frame_index: int | None
    unit: str
    quefrency_s: np.ndarray
    equiv_spacing_hz: np.ndarray
    cepstrum_magnitude: np.ndarray
    frame_avg_cepstrum_magnitude: np.ndarray
    dominant_quefrency_s: float | None
    cepstrum_spacing_hz: float | None
    lag_hz: np.ndarray
    autocorr: np.ndarray
    frame_avg_autocorr: np.ndarray
    autocorr_spacing_hz: float | None
    tooth_frequencies_hz: np.ndarray
    tooth_powers: np.ndarray
    estimated_spacing_hz: float | None
    spacing_std_hz: float | None
    comb_regularity_score: float


def _analyze_frequency_comb_roi(
    roi: PreparedSpectrogramRoi,
    *,
    spectrum_mode: str = "mean",
    frame_index: int | None = None,
    min_prominence: float | None = None,
) -> FrequencyCombResult:
    if spectrum_mode not in COMB_SPECTRUM_MODES:
        raise ValueError(
            f"Unsupported spectrum_mode {spectrum_mode!r}; expected one of {COMB_SPECTRUM_MODES}."
        )
    if min_prominence is not None:
        min_prominence = _validate_finite_float(
            min_prominence, name="min_prominence", non_negative=True
        )

    freqs_raw, _times, matrix_raw, unit = roi
    n_frames, n_freq = matrix_raw.shape
    selected_idx: int | None = None

    if spectrum_mode == "frame":
        if frame_index is None:
            selected_idx = n_frames // 2
        else:
            if isinstance(frame_index, bool) or not isinstance(frame_index, (int, np.integer)):
                raise ValueError(f"frame_index must be an integer, got {frame_index!r}.")
            selected_idx = int(frame_index)
            if not 0 <= selected_idx < n_frames:
                raise ValueError(
                    f"frame_index={selected_idx} is out of range for {n_frames} ROI frames."
                )
        spectrum = matrix_raw[selected_idx].copy()
    elif spectrum_mode == "best_frame":
        frame_ranges = np.max(matrix_raw, axis=1) - np.median(matrix_raw, axis=1)
        selected_idx = int(np.argmax(frame_ranges))
        spectrum = matrix_raw[selected_idx].copy()
    elif spectrum_mode == "max":
        spectrum = np.max(matrix_raw, axis=0)
    else:
        if unit == "dBm":
            spectrum = linear_power_mean_dbm(matrix_raw)
        else:
            spectrum = np.mean(matrix_raw, axis=0, dtype=np.float64)

    spectrum = np.ascontiguousarray(spectrum, dtype=np.float64)
    detrended = np.ascontiguousarray(detrend(spectrum, type="linear"), dtype=np.float64)

    # Ensure uniform frequency axis for FFT / autocorrelation
    freqs_u, matrix_u, df_hz = _ensure_uniform_freq_axis(freqs_raw, matrix_raw)
    if freqs_u is freqs_raw:
        spec_u_dt = detrended
    else:
        spec_u = np.interp(freqs_u, freqs_raw, spectrum)
        spec_u_dt = detrend(spec_u, type="linear")

    n_u = freqs_u.size
    span_hz = float(freqs_u[-1] - freqs_u[0])
    win = np.hanning(n_u)
    win_sum = float(np.sum(win))
    if win_sum <= 0.0:
        win = np.ones(n_u, dtype=np.float64)
        win_sum = float(n_u)

    pad_factor = 4 if n_u <= 2048 else 2
    nfft = 1 << math.ceil(math.log2(max(n_u * pad_factor, 256)))
    nfft = min(nfft, 65536) if n_u <= 32768 else (1 << math.ceil(math.log2(n_u)))

    quefrency_all = np.fft.rfftfreq(nfft, d=df_hz)
    quefrency_s = np.ascontiguousarray(quefrency_all[1:], dtype=np.float64)
    equiv_spacing_hz = np.ascontiguousarray(1.0 / quefrency_s, dtype=np.float64)

    flat_tol = 1e-24 if unit == "W" else 1e-9
    spec_range = float(np.max(spectrum) - np.min(spectrum))
    matrix_range = float(np.max(matrix_raw) - np.min(matrix_raw))
    max_lag = max(1, n_u // 2)
    lag_hz = np.ascontiguousarray(np.arange(max_lag + 1, dtype=np.float64) * df_hz, dtype=np.float64)

    if matrix_range <= flat_tol:
        zeros_q = np.zeros(quefrency_s.size, dtype=np.float64)
        zeros_l = np.zeros(lag_hz.size, dtype=np.float64)
        empty_1d = np.empty(0, dtype=np.float64)
        return FrequencyCombResult(
            frequencies_hz=_readonly(freqs_raw.copy()),
            spectrum_values=_readonly(spectrum),
            detrended_spectrum=_readonly(np.zeros_like(spectrum)),
            spectrum_mode=spectrum_mode,
            selected_frame_index=selected_idx,
            unit=unit,
            quefrency_s=_readonly(quefrency_s),
            equiv_spacing_hz=_readonly(equiv_spacing_hz),
            cepstrum_magnitude=_readonly(zeros_q.copy()),
            frame_avg_cepstrum_magnitude=_readonly(zeros_q.copy()),
            dominant_quefrency_s=None,
            cepstrum_spacing_hz=None,
            lag_hz=_readonly(lag_hz),
            autocorr=_readonly(zeros_l.copy()),
            frame_avg_autocorr=_readonly(zeros_l.copy()),
            autocorr_spacing_hz=None,
            tooth_frequencies_hz=_readonly(empty_1d.copy()),
            tooth_powers=_readonly(empty_1d.copy()),
            estimated_spacing_hz=None,
            spacing_std_hz=None,
            comb_regularity_score=0.0,
        )

    if spec_range <= flat_tol:
        cep_mag = np.zeros(quefrency_s.size, dtype=np.float64)
        autocorr = np.zeros(lag_hz.size, dtype=np.float64)
    else:
        cep_mag = (2.0 / win_sum) * np.abs(np.fft.rfft(spec_u_dt * win, n=nfft)[1:])
        cep_mag = np.ascontiguousarray(cep_mag, dtype=np.float64)
        autocorr = _energy_normalized_autocorr_1d(spec_u_dt, max_lag)

    # Shift-invariant frame-averaged cepstrum & autocorrelation
    if n_frames == 1:
        frame_avg_cep = cep_mag.copy()
        frame_avg_ac = autocorr.copy()
    else:
        stride = max(1, n_frames // _MAX_CEPSTRUM_AVG_FRAMES)
        sub_rows = matrix_u[::stride]
        sub_dt = _fast_linear_detrend_rows(sub_rows)
        if sub_rows.shape[0] * nfft <= 1_500_000:
            row_fft = np.abs(np.fft.rfft(sub_dt * win[None, :], n=nfft, axis=1)[:, 1:])
            frame_avg_cep = np.ascontiguousarray(
                (2.0 / win_sum) * np.mean(row_fft, axis=0, dtype=np.float64),
                dtype=np.float64,
            )
        else:
            nfft_row = 1 << math.ceil(math.log2(max(n_u, 256)))
            q_row = np.fft.rfftfreq(nfft_row, d=df_hz)[1:]
            row_fft = np.abs(np.fft.rfft(sub_dt * win[None, :], n=nfft_row, axis=1)[:, 1:])
            mean_row_cep = (2.0 / win_sum) * np.mean(row_fft, axis=0, dtype=np.float64)
            frame_avg_cep = np.ascontiguousarray(
                np.interp(quefrency_s, q_row, mean_row_cep),
                dtype=np.float64,
            )

        frame_avg_ac = _energy_normalized_autocorr_rows(sub_dt, max_lag)

    # Extract spacing from both selected-spectrum and shift-invariant frame-averaged curves
    tau_sel, df_cep_sel, snr_sel = _select_cepstrum_peak(
        quefrency_s, cep_mag, span_hz=span_hz, df_hz=df_hz
    )
    tau_avg, df_cep_avg, snr_avg = _select_cepstrum_peak(
        quefrency_s, frame_avg_cep, span_hz=span_hz, df_hz=df_hz
    )
    df_ac_sel, ac_str_sel = _select_autocorr_spacing(lag_hz, autocorr, df_hz=df_hz)
    df_ac_avg, ac_str_avg = _select_autocorr_spacing(lag_hz, frame_avg_ac, df_hz=df_hz)

    use_frame_avg = spectrum_mode == "mean" and n_frames >= 2
    if use_frame_avg and (
        df_cep_avg is not None and (df_cep_sel is None or snr_avg >= snr_sel * 0.90)
    ):
        dominant_quefrency_s = tau_avg
        cepstrum_spacing_hz = df_cep_avg
        cepstrum_snr = snr_avg
    else:
        dominant_quefrency_s = tau_sel
        cepstrum_spacing_hz = df_cep_sel
        cepstrum_snr = snr_sel

    if use_frame_avg and (
        df_ac_avg is not None and (df_ac_sel is None or ac_str_avg >= ac_str_sel * 0.90)
    ):
        autocorr_spacing_hz = df_ac_avg
        autocorr_strength = ac_str_avg
    else:
        autocorr_spacing_hz = df_ac_sel
        autocorr_strength = ac_str_sel

    # Comb tooth detection on the analyzed spectrum
    noise_sigma = _estimate_noise_sigma_1d(spectrum)
    if min_prominence is not None:
        prom_thresh = min_prominence
    else:
        min_floor = 1e-18 if unit == "W" else 0.35
        prom_thresh = max(3.5 * noise_sigma, 0.10 * spec_range, min_floor)

    min_dist_bins = max(2, round(0.015 * n_freq))
    hint_spacing = autocorr_spacing_hz or cepstrum_spacing_hz
    if hint_spacing is not None and df_hz > 0.0:
        min_dist_bins = max(2, min(min_dist_bins, round(0.40 * hint_spacing / df_hz)))

    if spec_range > flat_tol:
        tooth_idx, _props = find_peaks(spectrum, prominence=prom_thresh, distance=min_dist_bins)
    else:
        tooth_idx = np.empty(0, dtype=np.int64)

    tooth_freqs = np.empty(tooth_idx.size, dtype=np.float64)
    tooth_powers = np.empty(tooth_idx.size, dtype=np.float64)
    for k, idx in enumerate(tooth_idx):
        i = int(idx)
        tooth_powers[k] = float(spectrum[i])
        if 0 < i < n_freq - 1:
            off = _parabolic_peak_offset(
                float(spectrum[i - 1]), float(spectrum[i]), float(spectrum[i + 1])
            )
            step = (
                float(freqs_raw[i + 1] - freqs_raw[i])
                if off >= 0.0
                else float(freqs_raw[i] - freqs_raw[i - 1])
            )
            tooth_freqs[k] = float(np.clip(freqs_raw[i] + off * step, freqs_raw[0], freqs_raw[-1]))
        else:
            tooth_freqs[k] = float(freqs_raw[i])

    # Fuse cepstrum, autocorrelation, and tooth spacing evidence
    estimated_spacing_hz: float | None = None
    spacing_std_hz: float | None = None
    regularity = 0.0

    tooth_diffs = np.diff(tooth_freqs) if tooth_freqs.size >= 2 else np.empty(0, dtype=np.float64)

    if (
        cepstrum_spacing_hz is not None
        and autocorr_spacing_hz is not None
        and abs(cepstrum_spacing_hz - autocorr_spacing_hz)
        / max(cepstrum_spacing_hz, autocorr_spacing_hz)
        <= 0.18
    ):
        fused_est = 0.5 * (cepstrum_spacing_hz + autocorr_spacing_hz)
        matching = tooth_diffs[np.abs(tooth_diffs - fused_est) <= 0.25 * fused_est]
        if matching.size >= 2:
            estimated_spacing_hz = float(np.median(matching))
            spacing_std_hz = float(np.std(matching))
            tooth_reg = max(0.0, 1.0 - spacing_std_hz / max(estimated_spacing_hz, 1e-12))
            regularity = float(np.clip(0.55 * tooth_reg + 0.45 * autocorr_strength, 0.0, 1.0))
        else:
            estimated_spacing_hz = float(fused_est)
            spacing_std_hz = float(abs(cepstrum_spacing_hz - autocorr_spacing_hz) * 0.5)
            agree_score = 1.0 - abs(cepstrum_spacing_hz - autocorr_spacing_hz) / max(
                cepstrum_spacing_hz, autocorr_spacing_hz
            )
            regularity = float(np.clip(0.5 * agree_score + 0.5 * autocorr_strength, 0.0, 1.0))
    elif tooth_diffs.size >= 2:
        med_diff = float(np.median(tooth_diffs))
        close = tooth_diffs[np.abs(tooth_diffs - med_diff) <= 0.25 * med_diff]
        if close.size >= 2 and med_diff > 0.0:
            std_diff = float(np.std(close))
            cv = std_diff / med_diff
            if cv <= 0.25:
                estimated_spacing_hz = med_diff
                spacing_std_hz = std_diff
                regularity = float(np.clip(1.0 - cv, 0.0, 1.0))

    if estimated_spacing_hz is None:
        if autocorr_spacing_hz is not None and autocorr_strength >= 0.25:
            estimated_spacing_hz = float(autocorr_spacing_hz)
            spacing_std_hz = float(df_hz)
            regularity = float(np.clip(autocorr_strength, 0.0, 1.0))
        elif cepstrum_spacing_hz is not None and cepstrum_snr >= 4.0:
            estimated_spacing_hz = float(cepstrum_spacing_hz)
            spacing_std_hz = float(df_hz)
            regularity = float(np.clip(min(cepstrum_snr / 12.0, 1.0), 0.0, 1.0))

    return FrequencyCombResult(
        frequencies_hz=_readonly(freqs_raw.copy()),
        spectrum_values=_readonly(spectrum),
        detrended_spectrum=_readonly(detrended),
        spectrum_mode=spectrum_mode,
        selected_frame_index=selected_idx,
        unit=unit,
        quefrency_s=_readonly(quefrency_s),
        equiv_spacing_hz=_readonly(equiv_spacing_hz),
        cepstrum_magnitude=_readonly(cep_mag),
        frame_avg_cepstrum_magnitude=_readonly(frame_avg_cep),
        dominant_quefrency_s=dominant_quefrency_s,
        cepstrum_spacing_hz=cepstrum_spacing_hz,
        lag_hz=_readonly(lag_hz),
        autocorr=_readonly(autocorr),
        frame_avg_autocorr=_readonly(frame_avg_ac),
        autocorr_spacing_hz=autocorr_spacing_hz,
        tooth_frequencies_hz=_readonly(tooth_freqs),
        tooth_powers=_readonly(tooth_powers),
        estimated_spacing_hz=estimated_spacing_hz,
        spacing_std_hz=spacing_std_hz,
        comb_regularity_score=regularity,
    )


def analyze_frequency_comb(
    capture: SpectrogramCapture,
    *,
    reference: TransientReferenceSpectrum | Any | None = None,
    reference_mode: str = "none",
    f_min_hz: float | None = None,
    f_max_hz: float | None = None,
    t_min_s: float | None = None,
    t_max_s: float | None = None,
    spectrum_mode: str = "mean",
    frame_index: int | None = None,
    min_prominence: float | None = None,
) -> FrequencyCombResult:
    """Analyze frequency-comb periodicity via 1D frequency FFT (cepstrum) and autocorrelation."""
    roi = prepare_spectrogram_roi(
        capture,
        reference=reference,
        reference_mode=reference_mode,
        f_min_hz=f_min_hz,
        f_max_hz=f_max_hz,
        t_min_s=t_min_s,
        t_max_s=t_max_s,
    )
    return _analyze_frequency_comb_roi(
        roi,
        spectrum_mode=spectrum_mode,
        frame_index=frame_index,
        min_prominence=min_prominence,
    )


# ---------------------------------------------------------------------------
# 2. Time-axis 1D FFT & Lomb-Scargle Oscillation Analyzer
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TemporalOscillationResult:
    """AM/FM temporal modulation spectra (uniform 1D FFT + uneven Lomb-Scargle) and waterfall."""

    timestamps_s: np.ndarray
    elapsed_s: np.ndarray
    median_frame_rate_hz: float
    nyquist_hz: float
    dt_median_s: float
    dt_std_s: float
    dt_min_s: float
    dt_max_s: float
    jitter_ratio: float
    band_power: np.ndarray
    band_power_unit: str
    ridge_frequency_hz: np.ndarray
    centroid_frequency_hz: np.ndarray
    ridge_excursion_pp_hz: float
    centroid_excursion_pp_hz: float
    fft_frequencies_hz: np.ndarray
    am_fft_amplitude: np.ndarray
    fm_ridge_fft_amplitude_hz: np.ndarray
    fm_centroid_fft_amplitude_hz: np.ndarray
    ls_frequencies_hz: np.ndarray
    am_lombscargle_psd: np.ndarray
    fm_ridge_lombscargle_psd: np.ndarray
    fm_centroid_lombscargle_psd: np.ndarray
    dominant_am_freq_hz: float | None
    dominant_am_ls_power: float
    dominant_fm_freq_hz: float | None
    dominant_fm_ls_power: float
    dominant_centroid_fm_freq_hz: float | None
    dominant_centroid_fm_ls_power: float
    waterfall_rf_frequencies_hz: np.ndarray
    waterfall_mod_frequencies_hz: np.ndarray
    waterfall_amplitude: np.ndarray
    waterfall_rf_bin_width_hz: float


def _safe_lombscargle_normalized(
    t_s: np.ndarray,
    y: np.ndarray,
    freqs_hz: np.ndarray,
) -> np.ndarray:
    """Compute normalized Lomb-Scargle PSD in ``[0, 1]`` with strict finite guards."""
    if freqs_hz.size == 0 or t_s.size < 2:
        return np.zeros(freqs_hz.size, dtype=np.float64)
    y_dt = _linear_detrend_uneven(t_s, y)
    variance = float(np.var(y_dt))
    if not math.isfinite(variance) or variance <= 1e-30:
        return np.zeros(freqs_hz.size, dtype=np.float64)
    angular = 2.0 * math.pi * freqs_hz
    with np.errstate(divide="ignore", invalid="ignore"):
        psd = lombscargle(t_s, y_dt, angular, normalize=True, floating_mean=True)
    psd = np.nan_to_num(psd, nan=0.0, posinf=0.0, neginf=0.0)
    return np.clip(psd, 0.0, 1.0)


def _dominant_ls_peak(
    freqs_hz: np.ndarray,
    psd: np.ndarray,
    *,
    min_freq_hz: float,
) -> tuple[float | None, float]:
    """Locate the strongest genuine local peak in ``psd`` at ``freqs_hz >= min_freq_hz``."""
    if freqs_hz.size == 0 or psd.size == 0:
        return None, 0.0
    mask = freqs_hz >= min_freq_hz
    indices = np.flatnonzero(mask)
    if indices.size == 0:
        indices = np.arange(freqs_hz.size, dtype=np.int64)
    sub = psd[indices]
    max_val = float(np.max(sub))
    if max_val <= 1e-9 or not math.isfinite(max_val):
        return None, 0.0

    # Prefer genuine interior local maxima so a decaying 1/f step-jump skirt at min_freq_hz
    # never masks a true narrowband oscillation peak at higher frequency.
    local_peaks, _ = find_peaks(sub)
    if local_peaks.size > 0:
        best_rel = int(local_peaks[int(np.argmax(sub[local_peaks]))])
    else:
        best_rel = int(np.argmax(sub))
    idx = int(indices[best_rel])
    peak_val = float(psd[idx])
    if peak_val <= 1e-9 or not math.isfinite(peak_val):
        return None, 0.0

    freq_peak = float(freqs_hz[idx])
    if 0 < idx < freqs_hz.size - 1:
        off = _parabolic_peak_offset(float(psd[idx - 1]), float(psd[idx]), float(psd[idx + 1]))
        step = (
            float(freqs_hz[idx + 1] - freqs_hz[idx])
            if off >= 0.0
            else float(freqs_hz[idx] - freqs_hz[idx - 1])
        )
        freq_peak = float(np.clip(freq_peak + off * step, freqs_hz[0], freqs_hz[-1]))
    return freq_peak, peak_val


def _uniform_hann_rfft_amplitude(t_uniform: np.ndarray, y_uniform: np.ndarray, nfft: int) -> np.ndarray:
    """Compute one-sided Hann-windowed FFT amplitude (excluding DC)."""
    y_dt = detrend(y_uniform, type="linear")
    win = np.hanning(y_dt.size)
    win_sum = float(np.sum(win))
    if win_sum <= 0.0:
        win = np.ones(y_dt.size, dtype=np.float64)
        win_sum = float(y_dt.size)
    spec = np.abs(np.fft.rfft(y_dt * win, n=nfft))
    amp = (2.0 / win_sum) * spec[1:]
    if nfft % 2 == 0 and amp.size > 0:
        amp[-1] *= 0.5
    return np.ascontiguousarray(amp, dtype=np.float64)


def _analyze_temporal_oscillations_roi(
    roi: PreparedSpectrogramRoi,
    *,
    max_waterfall_rf_bins: int = 512,
    min_mod_freq_hz: float | None = None,
    precomputed_moments: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None,
    precomputed_wf_rf: tuple[np.ndarray, np.ndarray, float] | None = None,
) -> TemporalOscillationResult:
    max_wf = _validate_positive_int(max_waterfall_rf_bins, name="max_waterfall_rf_bins", minimum=2)
    if min_mod_freq_hz is not None:
        min_mod_freq_hz = _validate_finite_float(
            min_mod_freq_hz, name="min_mod_freq_hz", non_negative=True
        )

    freqs, times, matrix, unit = roi
    n_frames, _n_freq = matrix.shape
    elapsed = np.ascontiguousarray(times - times[0], dtype=np.float64)

    if precomputed_moments is not None:
        band_power, ridge_freq, centroid_freq = precomputed_moments
        band_power_unit = unit
    else:
        band_power, band_power_unit, ridge_freq, _rp, centroid_freq, _bw, _ent, _eb = (
            _compute_band_power_and_moments(freqs, matrix, unit)
        )

    ridge_pp = float(np.ptp(ridge_freq)) if n_frames >= 2 else 0.0
    centroid_pp = float(np.ptp(centroid_freq)) if n_frames >= 2 else 0.0

    if precomputed_wf_rf is not None:
        wf_freqs, wf_mat, wf_df = precomputed_wf_rf
    else:
        wf_freqs, wf_mat, wf_df = _block_average_rf(freqs, matrix, max_wf, unit=unit)

    duration_s = float(elapsed[-1] - elapsed[0]) if n_frames >= 2 else 0.0
    if n_frames < 2 or duration_s <= 0.0:
        empty_1d = _readonly(np.empty(0, dtype=np.float64))
        empty_2d = _readonly(np.empty((wf_freqs.size, 0), dtype=np.float64))
        return TemporalOscillationResult(
            timestamps_s=_readonly(times.copy()),
            elapsed_s=_readonly(elapsed),
            median_frame_rate_hz=0.0,
            nyquist_hz=0.0,
            dt_median_s=0.0,
            dt_std_s=0.0,
            dt_min_s=0.0,
            dt_max_s=0.0,
            jitter_ratio=0.0,
            band_power=_readonly(band_power.copy()),
            band_power_unit=band_power_unit,
            ridge_frequency_hz=_readonly(ridge_freq.copy()),
            centroid_frequency_hz=_readonly(centroid_freq.copy()),
            ridge_excursion_pp_hz=ridge_pp,
            centroid_excursion_pp_hz=centroid_pp,
            fft_frequencies_hz=empty_1d,
            am_fft_amplitude=empty_1d,
            fm_ridge_fft_amplitude_hz=empty_1d,
            fm_centroid_fft_amplitude_hz=empty_1d,
            ls_frequencies_hz=empty_1d,
            am_lombscargle_psd=empty_1d,
            fm_ridge_lombscargle_psd=empty_1d,
            fm_centroid_lombscargle_psd=empty_1d,
            dominant_am_freq_hz=None,
            dominant_am_ls_power=0.0,
            dominant_fm_freq_hz=None,
            dominant_fm_ls_power=0.0,
            dominant_centroid_fm_freq_hz=None,
            dominant_centroid_fm_ls_power=0.0,
            waterfall_rf_frequencies_hz=_readonly(wf_freqs),
            waterfall_mod_frequencies_hz=empty_1d,
            waterfall_amplitude=empty_2d,
            waterfall_rf_bin_width_hz=wf_df,
        )

    dt = np.diff(elapsed)
    dt_pos = dt[dt > 0.0]
    dt_median_s = float(np.median(dt_pos)) if dt_pos.size else duration_s / float(n_frames - 1)
    dt_std_s = float(np.std(dt))
    dt_min_s = float(np.min(dt))
    dt_max_s = float(np.max(dt))
    median_fs = 1.0 / dt_median_s
    nyquist_hz = 0.5 * median_fs
    jitter_ratio = dt_std_s / dt_median_s

    # Uniform resampling for Hann-windowed 1D FFT and RF modulation waterfall
    t_u, band_u, dt_u = _resample_uniform_time(elapsed, band_power, dt_median_s)
    _, ridge_u, _ = _resample_uniform_time(elapsed, ridge_freq, dt_median_s)
    _, centroid_u, _ = _resample_uniform_time(elapsed, centroid_freq, dt_median_s)
    n_u = t_u.size
    nfft = 1 << math.ceil(math.log2(max(n_u * 2, 16))) if n_u >= 4 else max(n_u, 2)
    fft_freqs = np.ascontiguousarray(np.fft.rfftfreq(nfft, d=dt_u)[1:], dtype=np.float64)

    am_fft = _uniform_hann_rfft_amplitude(t_u, band_u, nfft)
    fm_ridge_fft = _uniform_hann_rfft_amplitude(t_u, ridge_u, nfft)
    fm_centroid_fft = _uniform_hann_rfft_amplitude(t_u, centroid_u, nfft)

    # Uneven-timestamp Lomb-Scargle PSD (exact for real VISA polling jitter)
    f_low_grid = max(1.0 / duration_s, 1e-6)
    if nyquist_hz <= f_low_grid:
        ls_freqs = np.array([nyquist_hz], dtype=np.float64)
    else:
        oversample = 4
        n_ls = round(oversample * duration_s * (nyquist_hz - f_low_grid)) + 1
        n_ls = max(16, min(n_ls, _MAX_LOMBSCARGLE_FREQS))
        ls_freqs = np.linspace(f_low_grid, nyquist_hz, n_ls, dtype=np.float64)

    am_ls = _safe_lombscargle_normalized(elapsed, band_power, ls_freqs)
    fm_ridge_ls = _safe_lombscargle_normalized(elapsed, ridge_freq, ls_freqs)
    fm_centroid_ls = _safe_lombscargle_normalized(elapsed, centroid_freq, ls_freqs)

    # Default min search frequency avoids 1/T drift / regime-step leakage on long captures
    effective_min_f = (
        min_mod_freq_hz
        if min_mod_freq_hz is not None
        else ((2.0 / duration_s) if n_frames >= 8 else (1.0 / duration_s))
    )
    dom_am_f, dom_am_p = _dominant_ls_peak(ls_freqs, am_ls, min_freq_hz=effective_min_f)
    dom_fm_f, dom_fm_p = _dominant_ls_peak(ls_freqs, fm_ridge_ls, min_freq_hz=effective_min_f)
    dom_fc_f, dom_fc_p = _dominant_ls_peak(ls_freqs, fm_centroid_ls, min_freq_hz=effective_min_f)

    # 2D frequency-resolved modulation waterfall: shape (n_rf_wf, n_mod_fft)
    _, wf_mat_u, _ = _resample_uniform_time(elapsed, wf_mat, dt_median_s)
    wf_dt = detrend(wf_mat_u, axis=0, type="linear")
    win = np.hanning(n_u)
    win_sum = float(np.sum(win))
    if win_sum <= 0.0:
        win = np.ones(n_u, dtype=np.float64)
        win_sum = float(n_u)
    wf_spec = np.abs(np.fft.rfft(wf_dt * win[:, None], n=nfft, axis=0)[1:, :])
    wf_amp = (2.0 / win_sum) * wf_spec
    if nfft % 2 == 0 and wf_amp.shape[0] > 0:
        wf_amp[-1, :] *= 0.5
    wf_amp = np.ascontiguousarray(wf_amp.T, dtype=np.float64)

    return TemporalOscillationResult(
        timestamps_s=_readonly(times.copy()),
        elapsed_s=_readonly(elapsed),
        median_frame_rate_hz=median_fs,
        nyquist_hz=nyquist_hz,
        dt_median_s=dt_median_s,
        dt_std_s=dt_std_s,
        dt_min_s=dt_min_s,
        dt_max_s=dt_max_s,
        jitter_ratio=jitter_ratio,
        band_power=_readonly(band_power.copy()),
        band_power_unit=band_power_unit,
        ridge_frequency_hz=_readonly(ridge_freq.copy()),
        centroid_frequency_hz=_readonly(centroid_freq.copy()),
        ridge_excursion_pp_hz=ridge_pp,
        centroid_excursion_pp_hz=centroid_pp,
        fft_frequencies_hz=_readonly(fft_freqs),
        am_fft_amplitude=_readonly(am_fft),
        fm_ridge_fft_amplitude_hz=_readonly(fm_ridge_fft),
        fm_centroid_fft_amplitude_hz=_readonly(fm_centroid_fft),
        ls_frequencies_hz=_readonly(ls_freqs),
        am_lombscargle_psd=_readonly(am_ls),
        fm_ridge_lombscargle_psd=_readonly(fm_ridge_ls),
        fm_centroid_lombscargle_psd=_readonly(fm_centroid_ls),
        dominant_am_freq_hz=dom_am_f,
        dominant_am_ls_power=dom_am_p,
        dominant_fm_freq_hz=dom_fm_f,
        dominant_fm_ls_power=dom_fm_p,
        dominant_centroid_fm_freq_hz=dom_fc_f,
        dominant_centroid_fm_ls_power=dom_fc_p,
        waterfall_rf_frequencies_hz=_readonly(wf_freqs),
        waterfall_mod_frequencies_hz=_readonly(fft_freqs.copy()),
        waterfall_amplitude=_readonly(wf_amp),
        waterfall_rf_bin_width_hz=wf_df,
    )


def analyze_temporal_oscillations(
    capture: SpectrogramCapture,
    *,
    reference: TransientReferenceSpectrum | Any | None = None,
    reference_mode: str = "none",
    f_min_hz: float | None = None,
    f_max_hz: float | None = None,
    t_min_s: float | None = None,
    t_max_s: float | None = None,
    max_waterfall_rf_bins: int = 512,
    min_mod_freq_hz: float | None = None,
) -> TemporalOscillationResult:
    """Analyze AM/FM temporal oscillations via 1D FFT, uneven Lomb-Scargle, and waterfall."""
    roi = prepare_spectrogram_roi(
        capture,
        reference=reference,
        reference_mode=reference_mode,
        f_min_hz=f_min_hz,
        f_max_hz=f_max_hz,
        t_min_s=t_min_s,
        t_max_s=t_max_s,
    )
    return _analyze_temporal_oscillations_roi(
        roi,
        max_waterfall_rf_bins=max_waterfall_rf_bins,
        min_mod_freq_hz=min_mod_freq_hz,
    )


# ---------------------------------------------------------------------------
# 3. 2D FFT of Spectrogram (Comb Delay x Modulation Frequency)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Fft2dPeak:
    """Detected 2D Fourier satellite peak in the ``(mod_freq_hz, delay_s)`` plane."""

    delay_s: float
    equiv_df_hz: float | None
    mod_freq_hz: float
    power_db: float
    prominence_db: float


@dataclass(frozen=True, slots=True)
class Spectrogram2dFftResult:
    """2D Fourier transform magnitude map and detected satellite peaks."""

    delay_s: np.ndarray
    mod_frequencies_hz: np.ndarray
    magnitude_db: np.ndarray
    peaks: tuple[Fft2dPeak, ...]
    rf_bin_width_hz: float
    rf_downsampled_from: int
    rf_bins_used: int
    delay_resolution_s: float
    mod_freq_resolution_hz: float
    unit: str


def _compute_spectrogram_2d_fft_roi(
    roi: PreparedSpectrogramRoi,
    *,
    max_rf_bins: int = 2048,
    max_peaks: int = 12,
) -> Spectrogram2dFftResult:
    max_rf = _validate_positive_int(max_rf_bins, name="max_rf_bins", minimum=4)
    max_pk = _validate_positive_int(max_peaks, name="max_peaks", minimum=1)

    freqs, times, matrix, unit = roi
    n_frames, n_freq_orig = matrix.shape
    elapsed = times - times[0]
    duration_s = float(elapsed[-1] - elapsed[0]) if n_frames >= 2 else 0.0

    freqs_u, mat_u, _df_orig = _ensure_uniform_freq_axis(freqs, matrix)
    rf_freqs, mat_rf, df_eff = _block_average_rf(freqs_u, mat_u, max_rf, unit=unit)
    n_rf_used = rf_freqs.size

    if n_frames < 2 or duration_s <= 0.0:
        empty_1d = _readonly(np.empty(0, dtype=np.float64))
        empty_2d = _readonly(np.empty((0, 0), dtype=np.float64))
        return Spectrogram2dFftResult(
            delay_s=empty_1d,
            mod_frequencies_hz=empty_1d,
            magnitude_db=empty_2d,
            peaks=(),
            rf_bin_width_hz=df_eff,
            rf_downsampled_from=n_freq_orig,
            rf_bins_used=n_rf_used,
            delay_resolution_s=0.0,
            mod_freq_resolution_hz=0.0,
            unit=unit,
        )

    dt_pos = np.diff(elapsed)
    dt_pos = dt_pos[dt_pos > 0.0]
    dt_med = float(np.median(dt_pos)) if dt_pos.size else duration_s / float(n_frames - 1)
    t_u, mat_tu, dt_u = _resample_uniform_time(elapsed, mat_rf, dt_med)
    n_t = t_u.size

    # Remove 2D mean and apply separable 2D Hann window
    centered = mat_tu - float(np.mean(mat_tu))
    win_t = np.hanning(n_t)
    win_f = np.hanning(n_rf_used)
    wt_sum = float(np.sum(win_t))
    wf_sum = float(np.sum(win_f))
    if wt_sum <= 0.0:
        win_t = np.ones(n_t, dtype=np.float64)
        wt_sum = float(n_t)
    if wf_sum <= 0.0:
        win_f = np.ones(n_rf_used, dtype=np.float64)
        wf_sum = float(n_rf_used)

    windowed = centered * (win_t[:, None] * win_f[None, :])
    nfft_t = 1 << math.ceil(math.log2(max(n_t, 4)))
    nfft_f = 1 << math.ceil(math.log2(max(n_rf_used, 4)))

    spec = _sp_rfft2(windowed, s=(nfft_t, nfft_f), workers=-1 if windowed.size >= 200_000 else 1)
    spec_shifted = np.fft.fftshift(spec, axes=0)
    norm_scale = 2.0 / (wt_sum * wf_sum)
    mag = np.abs(spec_shifted) * norm_scale

    delay_s = np.ascontiguousarray(np.fft.rfftfreq(nfft_f, d=df_eff), dtype=np.float64)
    mod_freqs = np.ascontiguousarray(
        np.fft.fftshift(np.fft.fftfreq(nfft_t, d=dt_u)),
        dtype=np.float64,
    )
    delay_res = float(delay_s[1] - delay_s[0]) if delay_s.size >= 2 else 0.0
    mod_res = float(mod_freqs[1] - mod_freqs[0]) if mod_freqs.size >= 2 else 0.0

    peak_mag = float(np.max(mag)) if mag.size else 0.0
    floor_mag = max(peak_mag * 1e-6, 1e-30)
    magnitude_db = np.ascontiguousarray(
        20.0 * np.log10(np.maximum(mag, floor_mag)),
        dtype=np.float64,
    )

    # Detect local 2D maxima excluding the immediate DC neighborhood
    peaks_list: list[Fft2dPeak] = []
    if peak_mag > 1e-30 and magnitude_db.shape[0] >= 3 and magnitude_db.shape[1] >= 3:
        local_max = maximum_filter(magnitude_db, size=(5, 5), mode="nearest")
        is_peak = (magnitude_db == local_max) & (magnitude_db > float(np.median(magnitude_db)) + 6.0)

        zero_t_idx = int(np.argmin(np.abs(mod_freqs)))
        # Exclude DC core (within 2 bins of (f_mod=0, delay=0))
        t_lo_dc = max(0, zero_t_idx - 2)
        t_hi_dc = min(magnitude_db.shape[0], zero_t_idx + 3)
        is_peak[t_lo_dc:t_hi_dc, : min(3, magnitude_db.shape[1])] = False

        cand_t, cand_d = np.nonzero(is_peak)
        if cand_t.size > 0:
            cand_vals = magnitude_db[cand_t, cand_d]
            order = np.argsort(cand_vals)[::-1]
            bg_db = float(np.median(magnitude_db))
            chosen: list[tuple[int, int]] = []
            for pos in order:
                ti = int(cand_t[pos])
                di = int(cand_d[pos])
                # Non-maximum suppression radius
                if any(abs(ti - ct) <= 2 and abs(di - cd) <= 2 for ct, cd in chosen):
                    continue
                chosen.append((ti, di))
                # Sub-bin refinement along each axis
                t_off = 0.0
                if 0 < ti < magnitude_db.shape[0] - 1:
                    t_off = _parabolic_peak_offset(
                        float(mag[ti - 1, di]),
                        float(mag[ti, di]),
                        float(mag[ti + 1, di]),
                    )
                d_off = 0.0
                if 0 < di < magnitude_db.shape[1] - 1:
                    d_off = _parabolic_peak_offset(
                        float(mag[ti, di - 1]),
                        float(mag[ti, di]),
                        float(mag[ti, di + 1]),
                    )
                d_val = max(0.0, float(delay_s[di] + d_off * delay_res))
                m_val = float(mod_freqs[ti] + t_off * mod_res)
                equiv_df = (1.0 / d_val) if d_val > 1e-15 else None
                pwr_db = float(magnitude_db[ti, di])
                peaks_list.append(
                    Fft2dPeak(
                        delay_s=d_val,
                        equiv_df_hz=equiv_df,
                        mod_freq_hz=m_val,
                        power_db=pwr_db,
                        prominence_db=max(0.0, pwr_db - bg_db),
                    )
                )
                if len(peaks_list) >= max_pk:
                    break

    return Spectrogram2dFftResult(
        delay_s=_readonly(delay_s),
        mod_frequencies_hz=_readonly(mod_freqs),
        magnitude_db=_readonly(magnitude_db),
        peaks=tuple(peaks_list),
        rf_bin_width_hz=df_eff,
        rf_downsampled_from=n_freq_orig,
        rf_bins_used=n_rf_used,
        delay_resolution_s=delay_res,
        mod_freq_resolution_hz=mod_res,
        unit=unit,
    )


def compute_spectrogram_2d_fft(
    capture: SpectrogramCapture,
    *,
    reference: TransientReferenceSpectrum | Any | None = None,
    reference_mode: str = "none",
    f_min_hz: float | None = None,
    f_max_hz: float | None = None,
    t_min_s: float | None = None,
    t_max_s: float | None = None,
    max_rf_bins: int = 2048,
    max_peaks: int = 12,
) -> Spectrogram2dFftResult:
    """Compute the 2D FFT of the spectrogram in the ``(mod_freq_hz, delay_s)`` plane."""
    roi = prepare_spectrogram_roi(
        capture,
        reference=reference,
        reference_mode=reference_mode,
        f_min_hz=f_min_hz,
        f_max_hz=f_max_hz,
        t_min_s=t_min_s,
        t_max_s=t_max_s,
    )
    return _compute_spectrogram_2d_fft_roi(roi, max_rf_bins=max_rf_bins, max_peaks=max_peaks)


# ---------------------------------------------------------------------------
# 4. Ridge Dynamics, Spectral Entropy, Regime Change-Points & SVD Modes
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DynamicsAndRegimesResult:
    """Per-frame spectral moments, entropy, regime change-points, and top-k SVD modes."""

    frequencies_hz: np.ndarray
    timestamps_s: np.ndarray
    elapsed_s: np.ndarray
    unit: str
    ridge_frequency_hz: np.ndarray
    ridge_power: np.ndarray
    centroid_frequency_hz: np.ndarray
    bandwidth_hz: np.ndarray
    spectral_entropy: np.ndarray
    spectral_entropy_bits: np.ndarray
    band_power: np.ndarray
    band_power_unit: str
    spectral_flux: np.ndarray
    novelty_curve: np.ndarray
    change_point_indices: tuple[int, ...]
    change_points_s: np.ndarray
    change_points_elapsed_s: np.ndarray
    singular_values: np.ndarray
    explained_variance_ratio: np.ndarray
    mode_spectra: np.ndarray
    mode_amplitudes: np.ndarray


def _compute_sliding_novelty(
    frequencies_hz: np.ndarray,
    matrix: np.ndarray,
    *,
    unit: str,
    precomputed_reduced: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray, int]:
    """Compute frame-to-frame spectral flux and sliding-window mean+std regime novelty."""
    n_frames, n_freq = matrix.shape
    flux = np.zeros(n_frames, dtype=np.float64)
    novelty = np.zeros(n_frames, dtype=np.float64)
    if n_frames < 2:
        return flux, novelty, 0

    # Reduce very wide RF grids cleanly before sliding-window mean+std novelty so
    # 800x10,001 runs in < 20 ms while suppressing per-bin thermal noise.
    if precomputed_reduced is not None:
        work_mat = precomputed_reduced
    elif n_freq > _NOVELTY_MAX_RF_BINS:
        _, work_mat, _ = _block_average_rf(
            frequencies_hz, matrix, _NOVELTY_MAX_RF_BINS, unit=unit
        )
    else:
        work_mat = matrix

    step_diff = np.diff(work_mat, axis=0)
    flux[1:] = np.sqrt(np.mean(step_diff * step_diff, axis=1))

    if n_frames < 4:
        return flux, flux.copy(), 1

    half_win = max(2, min(32, n_frames // 16))
    if 2 * half_win >= n_frames:
        half_win = max(1, (n_frames - 1) // 2)

    n_w = work_mat.shape[1]
    cs1 = np.empty((n_frames + 1, n_w), dtype=np.float64)
    cs1[0] = 0.0
    np.cumsum(work_mat, axis=0, out=cs1[1:])

    cs2 = np.empty((n_frames + 1, n_w), dtype=np.float64)
    cs2[0] = 0.0
    np.cumsum(work_mat * work_mat, axis=0, out=cs2[1:])

    inv_w = 1.0 / float(half_win)
    idx = np.arange(half_win, n_frames - half_win, dtype=np.int64)
    if idx.size > 0:
        mean_l = (cs1[idx] - cs1[idx - half_win]) * inv_w
        mean_r = (cs1[idx + half_win] - cs1[idx]) * inv_w
        var_l = np.maximum((cs2[idx] - cs2[idx - half_win]) * inv_w - mean_l * mean_l, 0.0)
        var_r = np.maximum((cs2[idx + half_win] - cs2[idx]) * inv_w - mean_r * mean_r, 0.0)
        dm = mean_r - mean_l
        ds = np.sqrt(var_r) - np.sqrt(var_l)
        novelty[idx] = np.sqrt(np.mean(dm * dm + ds * ds, axis=1))

    return flux, novelty, half_win


def _detect_change_points(
    novelty: np.ndarray,
    *,
    half_win: int,
    max_change_points: int,
) -> tuple[int, ...]:
    n_frames = novelty.size
    if n_frames < 6 or half_win < 2:
        return ()
    interior = novelty[half_win : n_frames - half_win]
    if interior.size < 3:
        return ()
    max_nov = float(np.max(interior))
    if max_nov <= 1e-12:
        return ()

    med = float(np.median(interior))
    mad = float(np.median(np.abs(interior - med)))
    sigma = _MAD_TO_SIGMA * mad

    # Require both statistical significance over background novelty and meaningful prominence
    min_height = max(med + 3.0 * sigma, med * 1.65, max_nov * 0.40)
    min_prom = max(2.5 * sigma, 0.25 * (max_nov - med))
    if min_prom <= 1e-12:
        return ()

    peaks, _props = find_peaks(
        interior,
        height=min_height,
        prominence=min_prom,
        distance=max(half_win, 3),
    )
    if peaks.size == 0:
        return ()

    # Rank by novelty height, cap at max_change_points, and return in chronological order
    order = np.argsort(interior[peaks])[::-1][:max_change_points]
    selected = np.sort(peaks[order] + half_win)
    return tuple(int(i) for i in selected)


def _exact_top_k_svd(
    matrix: np.ndarray,
    max_modes: int,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Compute top-k SVD of time-centered spectrogram (Gram eigh or deterministic HMT)."""
    n_frames, n_freq = matrix.shape
    if n_frames < 2 or max_modes < 1:
        return (
            np.empty(0, dtype=np.float64),
            np.empty(0, dtype=np.float64),
            np.empty((0, n_freq), dtype=np.float64),
            np.empty((0, n_frames), dtype=np.float64),
        )

    centered = matrix - np.mean(matrix, axis=0, keepdims=True)
    k = min(max_modes, n_frames - 1, n_freq)
    if k < 1:
        return (
            np.empty(0, dtype=np.float64),
            np.empty(0, dtype=np.float64),
            np.empty((0, n_freq), dtype=np.float64),
            np.empty((0, n_frames), dtype=np.float64),
        )

    total_var = float(np.einsum("ij,ij->", centered, centered))
    if not math.isfinite(total_var) or total_var <= 1e-30:
        return (
            np.zeros(k, dtype=np.float64),
            np.zeros(k, dtype=np.float64),
            np.zeros((k, n_freq), dtype=np.float64),
            np.zeros((k, n_frames), dtype=np.float64),
        )

    min_dim = min(n_frames, n_freq)
    if centered.size > _SVD_RANDOMIZED_ELEMENTS_THRESHOLD and min_dim > k + 16:
        # Deterministic Halko-Martinsson-Tropp subspace iteration (1 power step, oversampling=8)
        # using C-contiguous row-major matmuls for fast top-k modes while keeping exact total_var.
        rng = np.random.default_rng(0x5A17_C0DE)
        sketch = min(min_dim, k + 8)
        omega = rng.standard_normal((n_freq, sketch))
        y = centered @ omega
        q_mat, _ = np.linalg.qr(y, mode="reduced")
        z = (q_mat.T @ centered).T
        q_z, _ = np.linalg.qr(z, mode="reduced")
        y = centered @ q_z
        q_mat, _ = np.linalg.qr(y, mode="reduced")
        b_mat = q_mat.T @ centered
        u_b, s_all, vt_all = np.linalg.svd(b_mat, full_matrices=False)
        singular_values = s_all[:k].copy()
        explained = (singular_values * singular_values) / total_var
        u_k = q_mat @ u_b[:, :k]
        mode_spectra = vt_all[:k, :].copy()
        mode_amplitudes = (u_k * singular_values[None, :]).T.copy()
    elif n_frames <= n_freq:
        gram = centered @ centered.T
        eigvals, eigvecs = eigh(gram, subset_by_index=[n_frames - k, n_frames - 1])
        eigvals = np.maximum(eigvals[::-1], 0.0)
        u_k = eigvecs[:, ::-1]
        singular_values = np.sqrt(eigvals)
        explained = eigvals / total_var
        mode_spectra = np.zeros((k, n_freq), dtype=np.float64)
        proj = u_k.T @ centered
        for j in range(k):
            if singular_values[j] > 1e-15:
                v = proj[j] / singular_values[j]
                norm = float(np.linalg.norm(v))
                if norm > 1e-15:
                    mode_spectra[j] = v / norm
        mode_amplitudes = (u_k * singular_values[None, :]).T.copy()
    else:
        gram = centered.T @ centered
        eigvals, eigvecs = eigh(gram, subset_by_index=[n_freq - k, n_freq - 1])
        eigvals = np.maximum(eigvals[::-1], 0.0)
        v_k = eigvecs[:, ::-1].T
        singular_values = np.sqrt(eigvals)
        explained = eigvals / total_var
        mode_spectra = v_k.copy()
        mode_amplitudes = (centered @ v_k.T).T.copy()

    # Deterministic sign convention: largest-magnitude spectral loading is positive
    for j in range(k):
        idx_max = int(np.argmax(np.abs(mode_spectra[j])))
        if mode_spectra[j, idx_max] < 0.0:
            mode_spectra[j] = -mode_spectra[j]
            mode_amplitudes[j] = -mode_amplitudes[j]

    return (
        np.ascontiguousarray(singular_values, dtype=np.float64),
        np.ascontiguousarray(np.clip(explained, 0.0, 1.0), dtype=np.float64),
        np.ascontiguousarray(mode_spectra, dtype=np.float64),
        np.ascontiguousarray(mode_amplitudes, dtype=np.float64),
    )


def _analyze_dynamics_and_regimes_roi(
    roi: PreparedSpectrogramRoi,
    *,
    svd_modes: int = 6,
    max_change_points: int = 8,
    precomputed_novelty_mat: np.ndarray | None = None,
) -> DynamicsAndRegimesResult:
    k_modes = _validate_positive_int(svd_modes, name="svd_modes", minimum=1)
    max_cp = _validate_positive_int(max_change_points, name="max_change_points", minimum=1)

    freqs, times, matrix, unit = roi
    elapsed = np.ascontiguousarray(times - times[0], dtype=np.float64)

    (
        band_power,
        band_power_unit,
        ridge_freq,
        ridge_power,
        centroid_freq,
        bandwidth_hz,
        entropy_norm,
        entropy_bits,
    ) = _compute_band_power_and_moments(freqs, matrix, unit)
    flux, novelty, half_win = _compute_sliding_novelty(
        freqs, matrix, unit=unit, precomputed_reduced=precomputed_novelty_mat
    )
    cp_indices = _detect_change_points(novelty, half_win=half_win, max_change_points=max_cp)
    cp_times = np.array([times[i] for i in cp_indices], dtype=np.float64)
    cp_elapsed = np.array([elapsed[i] for i in cp_indices], dtype=np.float64)

    singular_values, explained_var, mode_spectra, mode_amplitudes = _exact_top_k_svd(
        matrix, k_modes
    )

    return DynamicsAndRegimesResult(
        frequencies_hz=_readonly(freqs.copy()),
        timestamps_s=_readonly(times.copy()),
        elapsed_s=_readonly(elapsed),
        unit=unit,
        ridge_frequency_hz=_readonly(ridge_freq),
        ridge_power=_readonly(ridge_power),
        centroid_frequency_hz=_readonly(centroid_freq),
        bandwidth_hz=_readonly(bandwidth_hz),
        spectral_entropy=_readonly(entropy_norm),
        spectral_entropy_bits=_readonly(entropy_bits),
        band_power=_readonly(band_power),
        band_power_unit=band_power_unit,
        spectral_flux=_readonly(flux),
        novelty_curve=_readonly(novelty),
        change_point_indices=cp_indices,
        change_points_s=_readonly(cp_times),
        change_points_elapsed_s=_readonly(cp_elapsed),
        singular_values=_readonly(singular_values),
        explained_variance_ratio=_readonly(explained_var),
        mode_spectra=_readonly(mode_spectra),
        mode_amplitudes=_readonly(mode_amplitudes),
    )


def analyze_dynamics_and_regimes(
    capture: SpectrogramCapture,
    *,
    reference: TransientReferenceSpectrum | Any | None = None,
    reference_mode: str = "none",
    f_min_hz: float | None = None,
    f_max_hz: float | None = None,
    t_min_s: float | None = None,
    t_max_s: float | None = None,
    svd_modes: int = 6,
    max_change_points: int = 8,
) -> DynamicsAndRegimesResult:
    """Track ridge dynamics, spectral entropy, regime change-points, and top-k SVD modes."""
    roi = prepare_spectrogram_roi(
        capture,
        reference=reference,
        reference_mode=reference_mode,
        f_min_hz=f_min_hz,
        f_max_hz=f_max_hz,
        t_min_s=t_min_s,
        t_max_s=t_max_s,
    )
    return _analyze_dynamics_and_regimes_roi(
        roi,
        svd_modes=svd_modes,
        max_change_points=max_change_points,
    )


# ---------------------------------------------------------------------------
# 5. Unified Entry Point & Summary Export Helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SpectrogramAnalysisConfig:
    """Validated configuration bundle for full spectrogram physics analysis."""

    reference_mode: str = "none"
    f_min_hz: float | None = None
    f_max_hz: float | None = None
    t_min_s: float | None = None
    t_max_s: float | None = None
    comb_spectrum_mode: str = "mean"
    comb_frame_index: int | None = None
    comb_min_prominence: float | None = None
    waterfall_max_rf_bins: int = 512
    fft2d_max_rf_bins: int = 2048
    fft2d_max_peaks: int = 12
    svd_modes: int = 6
    max_change_points: int = 8

    def __post_init__(self) -> None:
        if self.reference_mode not in REFERENCE_SUBTRACTION_MODES:
            raise ValueError(
                f"Unsupported reference_mode {self.reference_mode!r}; "
                f"expected one of {REFERENCE_SUBTRACTION_MODES}."
            )
        f_lo = None if self.f_min_hz is None else _validate_finite_float(self.f_min_hz, name="f_min_hz")
        f_hi = None if self.f_max_hz is None else _validate_finite_float(self.f_max_hz, name="f_max_hz")
        if f_lo is not None and f_hi is not None and f_lo >= f_hi:
            raise ValueError(f"f_min_hz must be < f_max_hz, got [{f_lo}, {f_hi}] Hz.")
        t_lo = None if self.t_min_s is None else _validate_finite_float(self.t_min_s, name="t_min_s")
        t_hi = None if self.t_max_s is None else _validate_finite_float(self.t_max_s, name="t_max_s")
        if t_lo is not None and t_hi is not None and t_lo > t_hi:
            raise ValueError(f"t_min_s must be <= t_max_s, got [{t_lo}, {t_hi}] s.")
        if self.comb_spectrum_mode not in COMB_SPECTRUM_MODES:
            raise ValueError(
                f"Unsupported comb_spectrum_mode {self.comb_spectrum_mode!r}; "
                f"expected one of {COMB_SPECTRUM_MODES}."
            )
        if self.comb_frame_index is not None:
            _validate_positive_int(self.comb_frame_index, name="comb_frame_index", minimum=0)
        if self.comb_min_prominence is not None:
            _validate_finite_float(
                self.comb_min_prominence, name="comb_min_prominence", non_negative=True
            )
        _validate_positive_int(self.waterfall_max_rf_bins, name="waterfall_max_rf_bins", minimum=2)
        _validate_positive_int(self.fft2d_max_rf_bins, name="fft2d_max_rf_bins", minimum=4)
        _validate_positive_int(self.fft2d_max_peaks, name="fft2d_max_peaks", minimum=1)
        _validate_positive_int(self.svd_modes, name="svd_modes", minimum=1)
        _validate_positive_int(self.max_change_points, name="max_change_points", minimum=1)


@dataclass(frozen=True, slots=True)
class SpectrogramAnalysisBundle:
    """Immutable combined result of all 4 spectrogram physics analyzers."""

    config: SpectrogramAnalysisConfig
    frequencies_hz: np.ndarray
    timestamps_s: np.ndarray
    elapsed_s: np.ndarray
    unit: str
    reference_mode: str
    frame_count: int
    point_count: int
    duration_s: float
    comb: FrequencyCombResult
    temporal: TemporalOscillationResult
    fft2d: Spectrogram2dFftResult
    dynamics: DynamicsAndRegimesResult

    def summary_dict(self) -> dict[str, Any]:
        """Return a deterministic, JSON-safe summary dictionary with explicit SI units."""
        return {
            "schema": "spectrogram-analysis-summary-v1",
            "roi": {
                "frame_count": int(self.frame_count),
                "point_count": int(self.point_count),
                "f_start_hz": float(self.frequencies_hz[0]),
                "f_stop_hz": float(self.frequencies_hz[-1]),
                "t_start_s": float(self.timestamps_s[0]),
                "t_stop_s": float(self.timestamps_s[-1]),
                "duration_s": float(self.duration_s),
                "reference_mode": self.reference_mode,
                "unit": self.unit,
            },
            "comb": {
                "spectrum_mode": self.comb.spectrum_mode,
                "selected_frame_index": self.comb.selected_frame_index,
                "tooth_count": int(self.comb.tooth_frequencies_hz.size),
                "tooth_frequencies_hz": [float(v) for v in self.comb.tooth_frequencies_hz.tolist()],
                "tooth_powers": [float(v) for v in self.comb.tooth_powers.tolist()],
                "estimated_spacing_hz": self.comb.estimated_spacing_hz,
                "spacing_std_hz": self.comb.spacing_std_hz,
                "cepstrum_spacing_hz": self.comb.cepstrum_spacing_hz,
                "dominant_quefrency_s": self.comb.dominant_quefrency_s,
                "autocorr_spacing_hz": self.comb.autocorr_spacing_hz,
                "comb_regularity_score": float(self.comb.comb_regularity_score),
            },
            "temporal": {
                "median_frame_rate_hz": float(self.temporal.median_frame_rate_hz),
                "nyquist_hz": float(self.temporal.nyquist_hz),
                "dt_median_s": float(self.temporal.dt_median_s),
                "dt_std_s": float(self.temporal.dt_std_s),
                "dt_min_s": float(self.temporal.dt_min_s),
                "dt_max_s": float(self.temporal.dt_max_s),
                "jitter_ratio": float(self.temporal.jitter_ratio),
                "dominant_am_freq_hz": self.temporal.dominant_am_freq_hz,
                "dominant_am_ls_power": float(self.temporal.dominant_am_ls_power),
                "dominant_fm_freq_hz": self.temporal.dominant_fm_freq_hz,
                "dominant_fm_ls_power": float(self.temporal.dominant_fm_ls_power),
                "dominant_centroid_fm_freq_hz": self.temporal.dominant_centroid_fm_freq_hz,
                "dominant_centroid_fm_ls_power": float(self.temporal.dominant_centroid_fm_ls_power),
                "ridge_excursion_pp_hz": float(self.temporal.ridge_excursion_pp_hz),
                "centroid_excursion_pp_hz": float(self.temporal.centroid_excursion_pp_hz),
                "band_power_unit": self.temporal.band_power_unit,
            },
            "fft2d": {
                "rf_bin_width_hz": float(self.fft2d.rf_bin_width_hz),
                "rf_downsampled_from": int(self.fft2d.rf_downsampled_from),
                "rf_bins_used": int(self.fft2d.rf_bins_used),
                "delay_resolution_s": float(self.fft2d.delay_resolution_s),
                "mod_freq_resolution_hz": float(self.fft2d.mod_freq_resolution_hz),
                "peaks": [
                    {
                        "delay_s": float(p.delay_s),
                        "equiv_df_hz": p.equiv_df_hz,
                        "mod_freq_hz": float(p.mod_freq_hz),
                        "power_db": float(p.power_db),
                        "prominence_db": float(p.prominence_db),
                    }
                    for p in self.fft2d.peaks
                ],
            },
            "dynamics": {
                "change_point_indices": list(self.dynamics.change_point_indices),
                "change_points_s": [float(v) for v in self.dynamics.change_points_s.tolist()],
                "change_points_elapsed_s": [
                    float(v) for v in self.dynamics.change_points_elapsed_s.tolist()
                ],
                "mean_spectral_entropy": float(np.mean(self.dynamics.spectral_entropy)),
                "mean_bandwidth_hz": float(np.mean(self.dynamics.bandwidth_hz)),
                "svd_singular_values": [float(v) for v in self.dynamics.singular_values.tolist()],
                "svd_explained_variance_ratio": [
                    float(v) for v in self.dynamics.explained_variance_ratio.tolist()
                ],
            },
        }


def run_full_spectrogram_analysis(
    capture: SpectrogramCapture,
    config: SpectrogramAnalysisConfig | None = None,
    *,
    reference: TransientReferenceSpectrum | Any | None = None,
    reference_mode: str | None = None,
    f_min_hz: float | None = None,
    f_max_hz: float | None = None,
    t_min_s: float | None = None,
    t_max_s: float | None = None,
) -> SpectrogramAnalysisBundle:
    """Run all 4 spectrogram analyses on a shared validated ROI in a single pass."""
    base = config if config is not None else SpectrogramAnalysisConfig()
    if not isinstance(base, SpectrogramAnalysisConfig):
        raise TypeError(
            f"config must be a SpectrogramAnalysisConfig or None, got {type(base).__name__}."
        )
    effective = SpectrogramAnalysisConfig(
        reference_mode=base.reference_mode if reference_mode is None else reference_mode,
        f_min_hz=base.f_min_hz if f_min_hz is None else f_min_hz,
        f_max_hz=base.f_max_hz if f_max_hz is None else f_max_hz,
        t_min_s=base.t_min_s if t_min_s is None else t_min_s,
        t_max_s=base.t_max_s if t_max_s is None else t_max_s,
        comb_spectrum_mode=base.comb_spectrum_mode,
        comb_frame_index=base.comb_frame_index,
        comb_min_prominence=base.comb_min_prominence,
        waterfall_max_rf_bins=base.waterfall_max_rf_bins,
        fft2d_max_rf_bins=base.fft2d_max_rf_bins,
        fft2d_max_peaks=base.fft2d_max_peaks,
        svd_modes=base.svd_modes,
        max_change_points=base.max_change_points,
    )

    roi = prepare_spectrogram_roi(
        capture,
        reference=reference,
        reference_mode=effective.reference_mode,
        f_min_hz=effective.f_min_hz,
        f_max_hz=effective.f_max_hz,
        t_min_s=effective.t_min_s,
        t_max_s=effective.t_max_s,
    )

    comb = _analyze_frequency_comb_roi(
        roi,
        spectrum_mode=effective.comb_spectrum_mode,
        frame_index=effective.comb_frame_index,
        min_prominence=effective.comb_min_prominence,
    )
    shared_wf_rf: tuple[np.ndarray, np.ndarray, float] | None = None
    if effective.waterfall_max_rf_bins == _NOVELTY_MAX_RF_BINS and roi.matrix.shape[1] > _NOVELTY_MAX_RF_BINS:
        shared_wf_rf = _block_average_rf(
            roi.frequencies_hz, roi.matrix, _NOVELTY_MAX_RF_BINS, unit=roi.unit
        )

    dynamics = _analyze_dynamics_and_regimes_roi(
        roi,
        svd_modes=effective.svd_modes,
        max_change_points=effective.max_change_points,
        precomputed_novelty_mat=shared_wf_rf[1] if shared_wf_rf is not None else None,
    )
    temporal = _analyze_temporal_oscillations_roi(
        roi,
        max_waterfall_rf_bins=effective.waterfall_max_rf_bins,
        precomputed_moments=(
            dynamics.band_power,
            dynamics.ridge_frequency_hz,
            dynamics.centroid_frequency_hz,
        ),
        precomputed_wf_rf=shared_wf_rf,
    )
    fft2d = _compute_spectrogram_2d_fft_roi(
        roi,
        max_rf_bins=effective.fft2d_max_rf_bins,
        max_peaks=effective.fft2d_max_peaks,
    )

    duration_s = (
        float(roi.timestamps_s[-1] - roi.timestamps_s[0]) if roi.timestamps_s.size >= 2 else 0.0
    )
    return SpectrogramAnalysisBundle(
        config=effective,
        frequencies_hz=roi.frequencies_hz,
        timestamps_s=roi.timestamps_s,
        elapsed_s=dynamics.elapsed_s,
        unit=roi.unit,
        reference_mode=effective.reference_mode,
        frame_count=int(roi.matrix.shape[0]),
        point_count=int(roi.matrix.shape[1]),
        duration_s=duration_s,
        comb=comb,
        temporal=temporal,
        fft2d=fft2d,
        dynamics=dynamics,
    )


def _atomic_write_utf8(path: Path, text: str) -> Path:
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def export_spectrogram_analysis_json(
    bundle: SpectrogramAnalysisBundle,
    destination: str | Path,
) -> Path:
    """Atomically write the JSON-safe SI summary dictionary of ``bundle``."""
    if not isinstance(bundle, SpectrogramAnalysisBundle):
        raise TypeError("Expected a SpectrogramAnalysisBundle instance.")
    payload = bundle.summary_dict()
    payload["exported_at_utc"] = datetime.now(UTC).isoformat()
    encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2) + "\n"
    return _atomic_write_utf8(Path(destination), encoded)


def export_spectrogram_analysis_csv(
    bundle: SpectrogramAnalysisBundle,
    destination: str | Path,
) -> Path:
    """Atomically write a self-describing CSV of KPIs and per-frame dynamics."""
    if not isinstance(bundle, SpectrogramAnalysisBundle):
        raise TypeError("Expected a SpectrogramAnalysisBundle instance.")

    unit_tag = "w" if bundle.unit == "W" else ("db" if bundle.unit == "dB" else "dbm")
    header_lines = [
        "# MTJLAB Spectrogram Physics Analysis Summary v1",
        f"# exported_at_utc: {datetime.now(UTC).isoformat()}",
        f"# roi_frequency_hz: [{bundle.frequencies_hz[0]:.12g}, {bundle.frequencies_hz[-1]:.12g}]",
        f"# roi_time_s: [{bundle.timestamps_s[0]:.6f}, {bundle.timestamps_s[-1]:.6f}]",
        f"# frame_count: {bundle.frame_count}",
        f"# point_count: {bundle.point_count}",
        f"# reference_mode: {bundle.reference_mode}",
        f"# value_unit: {bundle.unit}",
        f"# comb_estimated_spacing_hz: {bundle.comb.estimated_spacing_hz}",
        f"# comb_spacing_std_hz: {bundle.comb.spacing_std_hz}",
        f"# comb_regularity_score: {bundle.comb.comb_regularity_score:.6f}",
        f"# comb_tooth_count: {bundle.comb.tooth_frequencies_hz.size}",
        f"# median_frame_rate_hz: {bundle.temporal.median_frame_rate_hz:.6f}",
        f"# nyquist_hz: {bundle.temporal.nyquist_hz:.6f}",
        f"# dominant_am_freq_hz: {bundle.temporal.dominant_am_freq_hz}",
        f"# dominant_fm_freq_hz: {bundle.temporal.dominant_fm_freq_hz}",
        f"# ridge_excursion_pp_hz: {bundle.temporal.ridge_excursion_pp_hz:.6g}",
        f"# change_points_s: {[round(float(v), 6) for v in bundle.dynamics.change_points_s.tolist()]}",
        f"# svd_explained_variance_ratio: {[round(float(v), 6) for v in bundle.dynamics.explained_variance_ratio.tolist()]}",
    ]
    for rank, peak in enumerate(bundle.fft2d.peaks, start=1):
        header_lines.append(
            f"# fft2d_peak_{rank}: delay_s={peak.delay_s:.9e}, "
            f"equiv_df_hz={peak.equiv_df_hz}, mod_freq_hz={peak.mod_freq_hz:.6f}, "
            f"power_db={peak.power_db:.3f}"
        )

    import io

    buf = io.StringIO()
    for line in header_lines:
        buf.write(line + "\n")
    n_modes = int(bundle.dynamics.mode_amplitudes.shape[0])
    writer = csv.writer(buf, lineterminator="\n")
    columns = [
        "frame_index",
        "timestamp_s",
        "elapsed_s",
        "ridge_frequency_hz",
        f"ridge_power_{unit_tag}",
        "centroid_frequency_hz",
        "bandwidth_hz",
        "spectral_entropy",
        "spectral_entropy_bits",
        f"band_power_{unit_tag}",
        f"spectral_flux_{unit_tag}",
        f"novelty_curve_{unit_tag}",
        *[f"svd_mode_{k + 1}_amplitude" for k in range(n_modes)],
    ]
    writer.writerow(columns)
    dyn = bundle.dynamics
    for i in range(bundle.frame_count):
        row = [
            i,
            f"{dyn.timestamps_s[i]:.9f}",
            f"{dyn.elapsed_s[i]:.9f}",
            f"{dyn.ridge_frequency_hz[i]:.6f}",
            f"{dyn.ridge_power[i]:.9g}",
            f"{dyn.centroid_frequency_hz[i]:.6f}",
            f"{dyn.bandwidth_hz[i]:.6f}",
            f"{dyn.spectral_entropy[i]:.6f}",
            f"{dyn.spectral_entropy_bits[i]:.6f}",
            f"{dyn.band_power[i]:.9g}",
            f"{dyn.spectral_flux[i]:.9g}",
            f"{dyn.novelty_curve[i]:.9g}",
            *[f"{dyn.mode_amplitudes[k, i]:.9g}" for k in range(n_modes)],
        ]
        writer.writerow(row)
    return _atomic_write_utf8(Path(destination), buf.getvalue())


def export_spectrogram_analysis_summary(
    bundle: SpectrogramAnalysisBundle,
    destination: str | Path,
) -> Path:
    """Export analysis summary as JSON (for ``.json``) or CSV (otherwise)."""
    target = Path(destination)
    if target.suffix.lower() == ".json":
        return export_spectrogram_analysis_json(bundle, target)
    return export_spectrogram_analysis_csv(bundle, target)


__all__ = [
    "COMB_SPECTRUM_MODES",
    "REFERENCE_SUBTRACTION_MODES",
    "DynamicsAndRegimesResult",
    "Fft2dPeak",
    "FrequencyCombResult",
    "PreparedSpectrogramRoi",
    "Spectrogram2dFftResult",
    "SpectrogramAnalysisBundle",
    "SpectrogramAnalysisConfig",
    "TemporalOscillationResult",
    "analyze_dynamics_and_regimes",
    "analyze_frequency_comb",
    "analyze_temporal_oscillations",
    "compute_spectrogram_2d_fft",
    "export_spectrogram_analysis_csv",
    "export_spectrogram_analysis_json",
    "export_spectrogram_analysis_summary",
    "prepare_spectrogram_roi",
    "run_full_spectrogram_analysis",
]
