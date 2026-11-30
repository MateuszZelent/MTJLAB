"""Unit, physics-recovery, edge-case, and real-data benchmark tests for spectrogram_analysis."""

from __future__ import annotations

import ast
import csv
import json
import math
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from app.spectrum.spectrogram_analysis import (
    DynamicsAndRegimesResult,
    FrequencyCombResult,
    PreparedSpectrogramRoi,
    Spectrogram2dFftResult,
    SpectrogramAnalysisBundle,
    SpectrogramAnalysisConfig,
    TemporalOscillationResult,
    analyze_dynamics_and_regimes,
    analyze_frequency_comb,
    analyze_temporal_oscillations,
    compute_spectrogram_2d_fft,
    export_spectrogram_analysis_csv,
    export_spectrogram_analysis_json,
    export_spectrogram_analysis_summary,
    prepare_spectrogram_roi,
    run_full_spectrogram_analysis,
)
from app.spectrum.transient_analysis import SpectrogramCapture, TransientReferenceSpectrum

REAL_DATA_ROOT = Path(r"E:\Abbas\p26-03 Non-stationary vortex dynamics INL Portugal\PyLab")
REAL_QUICKSAVE_NAME = "INL_MTJ_02.2026_R19_c380edb8_20261127T112447.862944Z.h5"


def _assert_all_finite_bundle(bundle: SpectrogramAnalysisBundle) -> None:
    """Verify every numeric array and scalar in a SpectrogramAnalysisBundle is strictly finite."""
    arrays = [
        bundle.frequencies_hz,
        bundle.timestamps_s,
        bundle.elapsed_s,
        bundle.comb.frequencies_hz,
        bundle.comb.spectrum_values,
        bundle.comb.detrended_spectrum,
        bundle.comb.quefrency_s,
        bundle.comb.equiv_spacing_hz,
        bundle.comb.cepstrum_magnitude,
        bundle.comb.frame_avg_cepstrum_magnitude,
        bundle.comb.lag_hz,
        bundle.comb.autocorr,
        bundle.comb.frame_avg_autocorr,
        bundle.comb.tooth_frequencies_hz,
        bundle.comb.tooth_powers,
        bundle.temporal.timestamps_s,
        bundle.temporal.elapsed_s,
        bundle.temporal.band_power,
        bundle.temporal.ridge_frequency_hz,
        bundle.temporal.centroid_frequency_hz,
        bundle.temporal.fft_frequencies_hz,
        bundle.temporal.am_fft_amplitude,
        bundle.temporal.fm_ridge_fft_amplitude_hz,
        bundle.temporal.fm_centroid_fft_amplitude_hz,
        bundle.temporal.ls_frequencies_hz,
        bundle.temporal.am_lombscargle_psd,
        bundle.temporal.fm_ridge_lombscargle_psd,
        bundle.temporal.fm_centroid_lombscargle_psd,
        bundle.temporal.waterfall_rf_frequencies_hz,
        bundle.temporal.waterfall_mod_frequencies_hz,
        bundle.temporal.waterfall_amplitude,
        bundle.fft2d.delay_s,
        bundle.fft2d.mod_frequencies_hz,
        bundle.fft2d.magnitude_db,
        bundle.dynamics.frequencies_hz,
        bundle.dynamics.timestamps_s,
        bundle.dynamics.elapsed_s,
        bundle.dynamics.ridge_frequency_hz,
        bundle.dynamics.ridge_power,
        bundle.dynamics.centroid_frequency_hz,
        bundle.dynamics.bandwidth_hz,
        bundle.dynamics.spectral_entropy,
        bundle.dynamics.spectral_entropy_bits,
        bundle.dynamics.band_power,
        bundle.dynamics.spectral_flux,
        bundle.dynamics.novelty_curve,
        bundle.dynamics.change_points_s,
        bundle.dynamics.change_points_elapsed_s,
        bundle.dynamics.singular_values,
        bundle.dynamics.explained_variance_ratio,
        bundle.dynamics.mode_spectra,
        bundle.dynamics.mode_amplitudes,
    ]
    for arr in arrays:
        assert isinstance(arr, np.ndarray)
        assert not arr.flags.writeable, "Returned analysis arrays must be read-only."
        assert np.all(np.isfinite(arr)), f"Non-finite values in array of shape {arr.shape}"

    # Verify JSON summary serializes strictly without NaN/Inf
    encoded = json.dumps(bundle.summary_dict(), allow_nan=False)
    assert encoded


def _make_synthetic_fm_comb(
    *,
    n_frames: int = 240,
    n_freq: int = 801,
    f_start_hz: float = 250e6,
    f_stop_hz: float = 450e6,
    comb_spacing_hz: float = 40e6,
    fm_freq_hz: float = 0.50,
    fm_deviation_hz: float = 6.0e6,
    am_freq_hz: float = 0.50,
    am_depth_db: float = 2.5,
    regime_switch: bool = True,
    noise_sigma_db: float = 0.25,
    seed: int = 42,
) -> tuple[SpectrogramCapture, TransientReferenceSpectrum, float]:
    """Generate a synthetic FM+AM vortex MTJ frequency comb with uneven timestamps."""
    rng = np.random.default_rng(seed)
    freqs_hz = np.linspace(f_start_hz, f_stop_hz, n_freq, dtype=np.float64)

    # Uneven VISA-like timestamps around ~6 fps with jitter + one brief polling pause
    dt_base = 1.0 / 6.0
    dt = dt_base * rng.uniform(0.75, 1.25, size=n_frames - 1)
    if n_frames > 40:
        dt[n_frames // 3] = 0.65  # realistic brief VISA stall
    times_s = np.concatenate(([0.0], np.cumsum(dt)))

    # Smooth reference floor (slightly tilted receiver noise floor)
    ref_dbm = -95.0 + 1.5 * ((freqs_hz - f_start_hz) / (f_stop_hz - f_start_hz))
    reference = TransientReferenceSpectrum(
        frequencies_hz=freqs_hz,
        powers_dbm=ref_dbm,
        label="Synthetic noise floor",
    )

    # Base comb teeth centered inside [250, 450] MHz spaced by comb_spacing_hz
    teeth_base = np.array([270e6, 310e6, 350e6, 390e6, 430e6], dtype=np.float64)
    if not math.isclose(comb_spacing_hz, 40e6, rel_tol=1e-6):
        center = 0.5 * (f_start_hz + f_stop_hz)
        teeth_base = center + np.arange(-2, 3, dtype=np.float64) * comb_spacing_hz

    tooth_weights = np.array([0.75, 0.90, 1.00, 0.88, 0.72], dtype=np.float64)
    tooth_sigma_hz = 2.6e6

    switch_idx = n_frames // 2
    switch_time_s = float(times_s[switch_idx])

    powers = np.empty((n_frames, n_freq), dtype=np.float64)
    for i, t in enumerate(times_s):
        fm_shift = fm_deviation_hz * math.sin(2.0 * math.pi * fm_freq_hz * t)
        am_mod = am_depth_db * math.sin(2.0 * math.pi * am_freq_hz * t + 0.3)

        # Regime switch at midpoint: abrupt center shift + spectral envelope change
        if regime_switch and i >= switch_idx:
            regime_shift = 14.0e6
            amp_scale = 0.72
            env_tilt = np.linspace(-1.2, 2.8, n_freq)
        else:
            regime_shift = 0.0
            amp_scale = 1.0
            env_tilt = np.zeros(n_freq)

        excess = np.zeros(n_freq, dtype=np.float64)
        for center_f, w in zip(teeth_base, tooth_weights, strict=True):
            f_tooth = center_f + fm_shift + regime_shift
            amp = (12.0 * amp_scale + am_mod) * w
            excess += amp * np.exp(-0.5 * ((freqs_hz - f_tooth) / tooth_sigma_hz) ** 2)

        noise = rng.normal(0.0, noise_sigma_db, size=n_freq)
        powers[i] = ref_dbm + excess + env_tilt + noise

    capture = SpectrogramCapture(
        frequencies_hz=freqs_hz,
        timestamps_s=times_s,
        powers_dbm=powers,
        source_label="SYNTH_COMB",
    )
    return capture, reference, switch_time_s


def test_spectrogram_analysis_module_has_zero_qt_imports() -> None:
    module_path = Path(__file__).resolve().parents[1] / "app" / "spectrum" / "spectrogram_analysis.py"
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    forbidden = {"PySide6", "PyQt5", "PyQt6", "pyqtgraph", "qfluentwidgets"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root not in forbidden, f"Forbidden GUI import {alias.name!r}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            assert root not in forbidden, f"Forbidden GUI import from {node.module!r}"


def test_prepare_spectrogram_roi_and_reference_modes() -> None:
    freqs = np.linspace(100e6, 500e6, 401, dtype=np.float64)
    times = np.linspace(10.0, 20.0, 11, dtype=np.float64)
    powers = np.full((11, 401), -50.0, dtype=np.float64)
    powers[:, 200] = -40.0
    powers[5, 200] = -60.0
    capture = SpectrogramCapture(frequencies_hz=freqs, timestamps_s=times, powers_dbm=powers)
    ref = TransientReferenceSpectrum(
        frequencies_hz=freqs,
        powers_dbm=np.full(401, -50.0, dtype=np.float64),
    )

    # Tuple unpacking and attribute access on PreparedSpectrogramRoi
    roi = prepare_spectrogram_roi(
        capture,
        f_min_hz=200e6,
        f_max_hz=400e6,
        t_min_s=12.0,
        t_max_s=18.0,
    )
    assert isinstance(roi, PreparedSpectrogramRoi)
    f_roi, t_roi, mat_raw, unit_raw = roi
    assert unit_raw == "dBm"
    assert f_roi[0] >= 200e6 and f_roi[-1] <= 400e6
    assert t_roi[0] >= 12.0 and t_roi[-1] <= 18.0
    assert mat_raw.shape == (t_roi.size, f_roi.size)
    assert not mat_raw.flags.writeable

    # Reference difference_db
    _, _, mat_db, unit_db = prepare_spectrogram_roi(
        capture, reference=ref, reference_mode="difference_db"
    )
    assert unit_db == "dB"
    assert math.isclose(float(mat_db[0, 200]), 10.0, abs_tol=1e-12)
    assert math.isclose(float(mat_db[5, 200]), -10.0, abs_tol=1e-12)
    assert math.isclose(float(mat_db[0, 0]), 0.0, abs_tol=1e-12)

    # Reference subtract_power_signed in watts (accepting duck-typed ReferenceSpectrum)
    duck_ref = SimpleNamespace(trace=SimpleNamespace(frequencies_hz=freqs, powers_dbm=ref.powers_dbm))
    _, _, mat_w, unit_w = prepare_spectrogram_roi(
        capture, reference=duck_ref, reference_mode="subtract_power_signed"
    )
    assert unit_w == "W"
    expected_pos_w = 10.0 ** ((-40.0 - 30.0) / 10.0) - 10.0 ** ((-50.0 - 30.0) / 10.0)
    expected_neg_w = 10.0 ** ((-60.0 - 30.0) / 10.0) - 10.0 ** ((-50.0 - 30.0) / 10.0)
    assert math.isclose(float(mat_w[0, 200]), expected_pos_w, rel_tol=1e-12)
    assert math.isclose(float(mat_w[5, 200]), expected_neg_w, rel_tol=1e-12)
    assert float(mat_w[0, 0]) == 0.0


def test_fail_closed_validation_and_nan_inf_rejection() -> None:
    freqs = np.linspace(100e6, 200e6, 51, dtype=np.float64)
    times = np.linspace(0.0, 5.0, 6, dtype=np.float64)
    powers = np.full((6, 51), -80.0, dtype=np.float64)
    capture = SpectrogramCapture(frequencies_hz=freqs, timestamps_s=times, powers_dbm=powers)

    with pytest.raises(TypeError):
        prepare_spectrogram_roi("not-a-capture")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="Unsupported reference_mode"):
        prepare_spectrogram_roi(capture, reference_mode="divide")

    with pytest.raises(ValueError, match="requires a validated reference"):
        prepare_spectrogram_roi(capture, reference_mode="difference_db", reference=None)

    bad_ref = TransientReferenceSpectrum(
        frequencies_hz=np.linspace(100e6, 210e6, 51, dtype=np.float64),
        powers_dbm=np.full(51, -80.0),
    )
    with pytest.raises(ValueError, match="does not match"):
        prepare_spectrogram_roi(capture, reference=bad_ref, reference_mode="difference_db")

    nan_duck_ref = SimpleNamespace(
        frequencies_hz=freqs,
        powers_dbm=np.where(np.arange(51) == 5, np.nan, -80.0),
    )
    with pytest.raises(ValueError, match="finite"):
        prepare_spectrogram_roi(capture, reference=nan_duck_ref, reference_mode="difference_db")

    for bad_val in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            prepare_spectrogram_roi(capture, f_min_hz=bad_val)
        with pytest.raises(ValueError):
            prepare_spectrogram_roi(capture, t_max_s=bad_val)

    with pytest.raises(TypeError):
        prepare_spectrogram_roi(capture, f_min_hz=True)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        prepare_spectrogram_roi(capture, t_max_s=True)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="f_min_hz < f_max_hz"):
        prepare_spectrogram_roi(capture, f_min_hz=150e6, f_max_hz=150e6)

    with pytest.raises(ValueError, match="t_min_s <= t_max_s"):
        prepare_spectrogram_roi(capture, t_min_s=3.0, t_max_s=2.0)

    with pytest.raises(ValueError, match="at least 2 frequency bins"):
        prepare_spectrogram_roi(capture, f_min_hz=199.5e6, f_max_hz=205e6)

    with pytest.raises(ValueError, match="at least 1 frame"):
        prepare_spectrogram_roi(capture, t_min_s=10.0, t_max_s=20.0)

    with pytest.raises(ValueError):
        SpectrogramCapture(
            frequencies_hz=freqs,
            timestamps_s=times,
            powers_dbm=np.where(np.arange(6)[:, None] == 2, np.nan, -80.0),
        )

    with pytest.raises(ValueError):
        SpectrogramAnalysisConfig(svd_modes=0)
    with pytest.raises(ValueError):
        SpectrogramAnalysisConfig(comb_spectrum_mode="invalid")
    with pytest.raises(ValueError):
        analyze_frequency_comb(capture, spectrum_mode="frame", frame_index=99)


def test_dbm_comb_mean_averages_in_linear_power_not_dbm() -> None:
    freqs = np.linspace(100e6, 200e6, 64, dtype=np.float64)
    times = np.array([0.0, 1.0], dtype=np.float64)
    # 0 dBm (1 mW) and -20 dBm (0.01 mW) -> linear mean is 0.505 mW -> -2.967086 dBm (NOT -10 dBm)
    powers = np.vstack([np.full(64, 0.0), np.full(64, -20.0)])
    capture = SpectrogramCapture(frequencies_hz=freqs, timestamps_s=times, powers_dbm=powers)
    res = analyze_frequency_comb(capture, spectrum_mode="mean")
    expected_dbm = 10.0 * math.log10(0.5 * (1.0 + 0.01))
    assert np.allclose(res.spectrum_values, expected_dbm, atol=1e-9)


def test_synthetic_fm_modulated_comb_full_physics_recovery() -> None:
    """Verify comb spacing, uneven-timestamp Lomb-Scargle f_mod, 2D FFT, change-point, and SVD."""
    capture, ref, switch_time_s = _make_synthetic_fm_comb(
        n_frames=240,
        n_freq=801,
        comb_spacing_hz=40e6,
        fm_freq_hz=0.50,
        fm_deviation_hz=6.0e6,
        am_freq_hz=0.50,
        am_depth_db=2.5,
        regime_switch=True,
        noise_sigma_db=0.25,
        seed=42,
    )

    bundle = run_full_spectrogram_analysis(
        capture,
        reference=ref,
        reference_mode="difference_db",
    )
    _assert_all_finite_bundle(bundle)
    assert bundle.unit == "dB"
    assert bundle.frame_count == 240
    assert bundle.point_count == 801

    # 1. Comb spacing recovery (must recover 40 MHz despite ±6 MHz FM oscillation & midpoint jump!)
    comb = bundle.comb
    assert isinstance(comb, FrequencyCombResult)
    assert comb.estimated_spacing_hz is not None
    assert abs(comb.estimated_spacing_hz - 40e6) / 40e6 < 0.03
    assert comb.cepstrum_spacing_hz is not None
    assert abs(comb.cepstrum_spacing_hz - 40e6) / 40e6 < 0.03
    assert comb.autocorr_spacing_hz is not None
    assert abs(comb.autocorr_spacing_hz - 40e6) / 40e6 < 0.03
    assert comb.comb_regularity_score >= 0.60

    # Single-frame comb analysis should find sharp teeth spaced by ~40 MHz
    comb_frame = analyze_frequency_comb(
        capture,
        reference=ref,
        reference_mode="difference_db",
        spectrum_mode="best_frame",
    )
    assert comb_frame.tooth_frequencies_hz.size >= 4
    assert comb_frame.estimated_spacing_hz is not None
    assert abs(comb_frame.estimated_spacing_hz - 40e6) / 40e6 < 0.02

    # 2. Temporal AM/FM oscillation recovery via Lomb-Scargle on uneven timestamps
    temporal = bundle.temporal
    assert isinstance(temporal, TemporalOscillationResult)
    assert temporal.median_frame_rate_hz == pytest.approx(6.0, rel=0.15)
    assert temporal.nyquist_hz == pytest.approx(0.5 * temporal.median_frame_rate_hz, rel=1e-9)
    assert temporal.jitter_ratio > 0.08
    assert temporal.dominant_fm_freq_hz is not None
    assert abs(temporal.dominant_fm_freq_hz - 0.50) < 0.03
    assert temporal.dominant_am_freq_hz is not None
    assert abs(temporal.dominant_am_freq_hz - 0.50) < 0.03
    assert temporal.ridge_excursion_pp_hz >= 10e6
    assert temporal.waterfall_amplitude.shape == (
        temporal.waterfall_rf_frequencies_hz.size,
        temporal.waterfall_mod_frequencies_hz.size,
    )
    assert temporal.waterfall_rf_frequencies_hz.size <= 512

    # 3. 2D FFT satellite peak recovery: comb delay tau = 1/40 MHz = 25 ns & mod sidebands +-0.5 Hz
    fft2d = bundle.fft2d
    assert isinstance(fft2d, Spectrogram2dFftResult)
    assert fft2d.magnitude_db.shape == (fft2d.mod_frequencies_hz.size, fft2d.delay_s.size)
    assert len(fft2d.peaks) >= 3
    target_tau = 1.0 / 40e6
    has_comb_carrier = any(
        abs(p.delay_s - target_tau) / target_tau < 0.08 and abs(p.mod_freq_hz) < 0.08
        for p in fft2d.peaks
    )
    has_fm_satellite = any(
        abs(p.delay_s - target_tau) / target_tau < 0.10 and abs(abs(p.mod_freq_hz) - 0.50) < 0.06
        for p in fft2d.peaks
    )
    assert has_comb_carrier, f"Expected 2D FFT comb carrier at tau=25ns; got {fft2d.peaks[:6]}"
    assert has_fm_satellite, f"Expected 2D FFT FM satellite at (25ns, +-0.5Hz); got {fft2d.peaks[:6]}"

    # 4. Dynamics, spectral entropy, regime change-point, and SVD modes
    dyn = bundle.dynamics
    assert isinstance(dyn, DynamicsAndRegimesResult)
    assert np.all((dyn.spectral_entropy >= 0.0) & (dyn.spectral_entropy <= 1.0))
    assert float(np.mean(dyn.spectral_entropy)) < 0.85
    assert dyn.change_points_s.size >= 1
    nearest_cp_err = float(np.min(np.abs(dyn.change_points_s - switch_time_s)))
    assert nearest_cp_err < 2.0, (
        f"Expected change-point near {switch_time_s:.2f}s, got {dyn.change_points_s.tolist()}"
    )

    assert dyn.singular_values.size == 6
    assert np.all(np.diff(dyn.singular_values) <= 1e-12)
    assert float(np.sum(dyn.explained_variance_ratio[:4])) > 0.70
    assert float(np.sum(dyn.explained_variance_ratio)) <= 1.0 + 1e-9
    assert dyn.mode_spectra.shape == (6, 801)
    assert dyn.mode_amplitudes.shape == (6, 240)
    # Orthonormality of SVD spectral basis
    gram_v = dyn.mode_spectra @ dyn.mode_spectra.T
    assert np.allclose(gram_v, np.eye(6), atol=1e-9)


def test_distinct_am_and_fm_oscillation_frequencies() -> None:
    """AM and FM channels independently resolve distinct modulation frequencies."""
    capture, ref, _ = _make_synthetic_fm_comb(
        n_frames=240,
        n_freq=401,
        comb_spacing_hz=40e6,
        fm_freq_hz=0.65,
        fm_deviation_hz=7.0e6,
        am_freq_hz=0.35,
        am_depth_db=4.0,
        regime_switch=False,
        noise_sigma_db=0.15,
        seed=7,
    )
    temporal = analyze_temporal_oscillations(
        capture, reference=ref, reference_mode="difference_db"
    )
    assert temporal.dominant_fm_freq_hz is not None
    assert temporal.dominant_am_freq_hz is not None
    assert abs(temporal.dominant_fm_freq_hz - 0.65) < 0.03
    assert abs(temporal.dominant_am_freq_hz - 0.35) < 0.03


def test_stationary_comb_and_flat_noise_controls() -> None:
    """Stationary comb has high regularity and zero false change points; flat noise degrades safely."""
    freqs = np.linspace(200e6, 400e6, 501, dtype=np.float64)
    times = np.linspace(0.0, 20.0, 80, dtype=np.float64)
    teeth = np.array([230e6, 260e6, 290e6, 320e6, 350e6, 380e6])
    row = -90.0 + sum(14.0 * np.exp(-0.5 * ((freqs - ft) / 1.8e6) ** 2) for ft in teeth)
    rng = np.random.default_rng(123)
    powers = row[None, :] + rng.normal(0.0, 0.1, size=(80, 501))
    capture = SpectrogramCapture(frequencies_hz=freqs, timestamps_s=times, powers_dbm=powers)

    bundle = run_full_spectrogram_analysis(capture)
    _assert_all_finite_bundle(bundle)
    assert bundle.comb.tooth_frequencies_hz.size == 6
    assert bundle.comb.estimated_spacing_hz is not None
    assert abs(bundle.comb.estimated_spacing_hz - 30e6) < 0.6e6
    assert bundle.comb.spacing_std_hz is not None and bundle.comb.spacing_std_hz < 0.5e6
    assert bundle.comb.comb_regularity_score > 0.85
    assert bundle.dynamics.change_points_s.size == 0

    # Completely flat capture
    flat_cap = SpectrogramCapture(
        frequencies_hz=freqs,
        timestamps_s=times,
        powers_dbm=np.full((80, 501), -90.0, dtype=np.float64),
    )
    flat_bundle = run_full_spectrogram_analysis(flat_cap)
    _assert_all_finite_bundle(flat_bundle)
    assert flat_bundle.comb.estimated_spacing_hz is None
    assert flat_bundle.comb.comb_regularity_score == 0.0
    assert flat_bundle.temporal.dominant_am_freq_hz is None
    assert flat_bundle.temporal.dominant_fm_freq_hz is None
    assert flat_bundle.fft2d.peaks == ()
    assert flat_bundle.dynamics.change_points_s.size == 0
    assert np.allclose(flat_bundle.dynamics.spectral_entropy, 1.0, atol=1e-9)


def test_single_frame_two_frame_duplicate_timestamps_and_nonuniform_freq() -> None:
    freqs = np.linspace(100e6, 300e6, 128, dtype=np.float64)
    row = -90.0 + sum(
        10.0 * np.exp(-0.5 * ((freqs - ft) / 2.0e6) ** 2)
        for ft in (130e6, 170e6, 210e6, 250e6)
    )

    # 1. Single-frame graceful degradation
    single = SpectrogramCapture(
        frequencies_hz=freqs,
        timestamps_s=np.array([5.0]),
        powers_dbm=row[None, :],
    )
    b1 = run_full_spectrogram_analysis(single)
    _assert_all_finite_bundle(b1)
    assert b1.frame_count == 1
    assert b1.comb.estimated_spacing_hz is not None
    assert abs(b1.comb.estimated_spacing_hz - 40e6) / 40e6 < 0.05
    assert b1.temporal.median_frame_rate_hz == 0.0
    assert b1.temporal.dominant_fm_freq_hz is None
    assert b1.temporal.fft_frequencies_hz.size == 0
    assert b1.fft2d.magnitude_db.size == 0
    assert b1.fft2d.peaks == ()
    assert b1.dynamics.singular_values.size == 0
    assert b1.dynamics.mode_spectra.shape == (0, 128)
    assert b1.dynamics.mode_amplitudes.shape == (0, 1)

    # 2. Tiny 2-frame capture
    two = SpectrogramCapture(
        frequencies_hz=freqs,
        timestamps_s=np.array([0.0, 0.25]),
        powers_dbm=np.vstack([row, row + 1.5]),
    )
    b2 = run_full_spectrogram_analysis(two)
    _assert_all_finite_bundle(b2)
    assert b2.frame_count == 2
    assert b2.temporal.median_frame_rate_hz == pytest.approx(4.0)
    assert b2.dynamics.singular_values.size == 1

    # 3. Duplicate consecutive timestamps + slightly non-uniform frequency grid
    nonuniform_f = np.concatenate(
        [np.linspace(100e6, 200e6, 64, endpoint=False), np.linspace(200e6, 300e6, 96)]
    )
    row_nu = -90.0 + sum(
        10.0 * np.exp(-0.5 * ((nonuniform_f - ft) / 2.0e6) ** 2)
        for ft in (130e6, 170e6, 210e6, 250e6)
    )
    dup_t = np.array([0.0, 0.0, 0.2, 0.4, 0.4, 0.6, 0.8, 1.0, 1.2, 1.4], dtype=np.float64)
    dup_p = np.tile(row_nu, (dup_t.size, 1))
    dup_cap = SpectrogramCapture(frequencies_hz=nonuniform_f, timestamps_s=dup_t, powers_dbm=dup_p)
    b_dup = run_full_spectrogram_analysis(dup_cap)
    _assert_all_finite_bundle(b_dup)
    assert b_dup.comb.estimated_spacing_hz is not None
    assert abs(b_dup.comb.estimated_spacing_hz - 40e6) / 40e6 < 0.05


def test_export_summary_csv_and_json(tmp_path: Path) -> None:
    capture, ref, _ = _make_synthetic_fm_comb(n_frames=60, n_freq=201, regime_switch=False)
    bundle = run_full_spectrogram_analysis(capture, reference=ref, reference_mode="difference_db")

    json_path = export_spectrogram_analysis_json(bundle, tmp_path / "summary.json")
    assert json_path.exists()
    decoded = json.loads(json_path.read_text(encoding="utf-8"))
    assert decoded["schema"] == "spectrogram-analysis-summary-v1"
    assert decoded["roi"]["unit"] == "dB"
    assert decoded["roi"]["frame_count"] == 60

    csv_path = export_spectrogram_analysis_csv(bundle, tmp_path / "summary.csv")
    assert csv_path.exists()
    lines = csv_path.read_text(encoding="utf-8").splitlines()
    data_lines = [ln for ln in lines if not ln.startswith("#")]
    rows = list(csv.DictReader(data_lines))
    assert len(rows) == 60
    assert "ridge_frequency_hz" in rows[0]
    assert "ridge_power_db" in rows[0]
    assert "spectral_entropy" in rows[0]

    # Dispatcher selects format by suffix
    auto_json = export_spectrogram_analysis_summary(bundle, tmp_path / "auto.json")
    auto_csv = export_spectrogram_analysis_summary(bundle, tmp_path / "auto.csv")
    assert json.loads(auto_json.read_text(encoding="utf-8"))["roi"]["frame_count"] == 60
    assert auto_csv.read_text(encoding="utf-8").startswith("# MTJLAB Spectrogram Physics Analysis")


def test_individual_entry_points_match_unified_bundle() -> None:
    capture, ref, _ = _make_synthetic_fm_comb(n_frames=80, n_freq=251, regime_switch=True)
    kwargs = {
        "reference": ref,
        "reference_mode": "difference_db",
        "f_min_hz": 260e6,
        "f_max_hz": 440e6,
    }
    bundle = run_full_spectrogram_analysis(capture, **kwargs)
    comb = analyze_frequency_comb(capture, **kwargs)
    temporal = analyze_temporal_oscillations(capture, **kwargs)
    fft2d = compute_spectrogram_2d_fft(capture, **kwargs)
    dyn = analyze_dynamics_and_regimes(capture, **kwargs)

    assert comb.estimated_spacing_hz == bundle.comb.estimated_spacing_hz
    assert temporal.dominant_fm_freq_hz == bundle.temporal.dominant_fm_freq_hz
    assert np.array_equal(fft2d.magnitude_db, bundle.fft2d.magnitude_db)
    assert np.array_equal(dyn.singular_values, bundle.dynamics.singular_values)


def test_real_quicksave_benchmark_readonly() -> None:
    """Read-only benchmark on real 800x10,001 vortex MTJ QuickSave (skips cleanly if absent)."""
    if not REAL_DATA_ROOT.exists():
        pytest.skip(f"Local real measurement archive not present: {REAL_DATA_ROOT}")

    matches = list(REAL_DATA_ROOT.rglob(REAL_QUICKSAVE_NAME))
    if not matches:
        pytest.skip(f"Real QuickSave file {REAL_QUICKSAVE_NAME} not found under {REAL_DATA_ROOT}")

    from app.storage.spectrogram_session_store import load_spectrogram_quicksave

    loaded = load_spectrogram_quicksave(matches[0])
    assert loaded.capture.frame_count >= 800
    assert loaded.capture.point_count == 10001
    assert loaded.reference is not None

    # Full 800 x 10,001 benchmark
    t0 = time.perf_counter()
    full_bundle = run_full_spectrogram_analysis(
        loaded.capture,
        reference=loaded.reference,
        reference_mode=loaded.reference_mode,
    )
    elapsed_full_s = time.perf_counter() - t0
    _assert_all_finite_bundle(full_bundle)
    assert elapsed_full_s < 2.0, f"Full 800x10001 analysis took {elapsed_full_s:.3f}s (limit 2.0s)"

    # Vortex ROI 200-500 MHz benchmark
    t1 = time.perf_counter()
    roi_bundle = run_full_spectrogram_analysis(
        loaded.capture,
        reference=loaded.reference,
        reference_mode=loaded.reference_mode,
        f_min_hz=200e6,
        f_max_hz=500e6,
    )
    elapsed_roi_s = time.perf_counter() - t1
    _assert_all_finite_bundle(roi_bundle)
    assert elapsed_roi_s < 1.5, f"ROI analysis took {elapsed_roi_s:.3f}s (limit 1.5s)"
    assert roi_bundle.dynamics.change_points_s.size >= 1
    assert len(roi_bundle.fft2d.peaks) >= 1
    assert roi_bundle.dynamics.singular_values.size == 6
