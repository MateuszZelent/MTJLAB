"""TDD tests for multi-variant time-varying / AC-modulated spectrogram analysis."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from app.spectrum.streaming_statistics import dbm_to_w
from app.spectrum.transient_analysis import (
    SpectrogramCapture,
    TransientAnalysisConfig,
    TransientReferenceSpectrum,
    analyze_transient_spectrogram,
    w_to_dbm,
)


def _synthetic_ac_hopping_capture(
    *,
    n_frames: int = 120,
    n_points: int = 201,
    period_frames: int = 6,
    seed: int = 42,
) -> SpectrogramCapture:
    """Create a realistic AC-excited spectrum where excitations appear every X frames.

    - Most frames are pure receiver noise around -90 dBm (sigma ~ 0.8 dB).
    - Every ``period_frames`` frames (phase 0): State A peak at 2.30 GHz (+18 dB above floor).
    - Every ``period_frames`` frames (phase 3): State B peak at 2.70 GHz (+15 dB above floor).
    Naive linear-power averaging severely attenuates both peaks because each is active
    only 1/6 of the time; our clustering, template-matching, peak-grouping, periodic
    phase-folding, persistence, and exceedance algorithms must recover both cleanly.
    """
    rng = np.random.default_rng(seed)
    frequencies_hz = np.linspace(2.0e9, 3.0e9, n_points, dtype=np.float64)
    timestamps_s = np.arange(n_frames, dtype=np.float64) * 0.05
    base_utc = datetime(2026, 11, 26, 10, 0, 0, tzinfo=UTC)
    acquired_utc = tuple(base_utc + timedelta(seconds=float(t)) for t in timestamps_s)

    powers = -90.0 + rng.normal(0.0, 0.7, size=(n_frames, n_points))
    peak_a = 18.0 * np.exp(-0.5 * ((frequencies_hz - 2.30e9) / 12e6) ** 2)
    peak_b = 15.0 * np.exp(-0.5 * ((frequencies_hz - 2.70e9) / 12e6) ** 2)

    for idx in range(n_frames):
        phase = idx % period_frames
        if phase == 0:
            powers[idx] += peak_a
        elif phase == period_frames // 2:
            powers[idx] += peak_b

    return SpectrogramCapture(
        frequencies_hz=frequencies_hz,
        timestamps_s=timestamps_s,
        powers_dbm=powers,
        acquired_at_utc=acquired_utc,
        source_label="SIM_TRAC1",
    )


def test_capture_rejects_invalid_shapes_units_and_nonfinite_values() -> None:
    freqs = np.linspace(1e9, 2e9, 10)
    times = np.linspace(0.0, 1.0, 5)
    powers = np.full((5, 10), -80.0)

    # Non-increasing frequency grid rejected
    with pytest.raises(ValueError, match="strictly increasing"):
        SpectrogramCapture(frequencies_hz=freqs[::-1], timestamps_s=times, powers_dbm=powers)

    # Non-finite power rejected
    bad_powers = powers.copy()
    bad_powers[2, 3] = np.nan
    with pytest.raises(ValueError, match="finite"):
        SpectrogramCapture(frequencies_hz=freqs, timestamps_s=times, powers_dbm=bad_powers)

    # Decreasing timestamps rejected
    with pytest.raises(ValueError, match="non-decreasing"):
        SpectrogramCapture(
            frequencies_hz=freqs,
            timestamps_s=np.array([0.0, 0.2, 0.1, 0.3, 0.4]),
            powers_dbm=powers,
        )

    # Mismatched shape rejected
    with pytest.raises(ValueError, match="shape"):
        SpectrogramCapture(
            frequencies_hz=freqs,
            timestamps_s=times[:4],
            powers_dbm=powers,
        )


def test_config_rejects_invalid_parameters() -> None:
    with pytest.raises(ValueError, match="threshold_sigma"):
        TransientAnalysisConfig(threshold_sigma=0.0)
    with pytest.raises(ValueError, match="cluster_count"):
        TransientAnalysisConfig(cluster_count=1)
    with pytest.raises(ValueError, match="similarity_threshold"):
        TransientAnalysisConfig(similarity_threshold=1.5)
    with pytest.raises(ValueError, match="manual_period_frames"):
        TransientAnalysisConfig(manual_period_frames=1)
    with pytest.raises(ValueError, match="peak_tolerance_hz"):
        TransientAnalysisConfig(peak_tolerance_hz=-10.0)


def test_linear_power_averaging_preserves_physical_watts_not_dbm_mean() -> None:
    # Averaging -60 dBm and -80 dBm in linear power yields ~-62.97 dBm, NOT -70 dBm!
    freqs = np.linspace(1e9, 1.1e9, 11)
    times = np.array([0.0, 0.1, 0.2, 0.3])
    powers = np.vstack([
        np.full(11, -60.0),
        np.full(11, -80.0),
        np.full(11, -60.0),
        np.full(11, -80.0),
    ])
    capture = SpectrogramCapture(frequencies_hz=freqs, timestamps_s=times, powers_dbm=powers)
    report = analyze_transient_spectrogram(capture, TransientAnalysisConfig())

    expected_w = 0.5 * (dbm_to_w(np.array([-60.0, -60.0]))[0] + dbm_to_w(np.array([-80.0, -80.0]))[0])
    expected_dbm = float(w_to_dbm(np.array([expected_w, expected_w]))[0])
    assert np.allclose(report.envelopes.linear_mean_dbm, expected_dbm, atol=1e-9)
    assert float(report.envelopes.linear_mean_dbm[0]) > -63.5  # nowhere near naive -70 dBm


def test_similar_frame_clusters_recover_both_intermittent_states_in_linear_power() -> None:
    capture = _synthetic_ac_hopping_capture(n_frames=120, period_frames=6)
    config = TransientAnalysisConfig(cluster_count=4, threshold_sigma=3.5)
    report = analyze_transient_spectrogram(capture, config)

    # Active clusters should cleanly separate State A (~2.30 GHz) and State B (~2.70 GHz)
    active_clusters = [c for c in report.clusters if not c.is_quiet_baseline]
    assert len(active_clusters) >= 2

    peak_freqs = [c.peak_frequency_hz for c in active_clusters if c.peak_frequency_hz is not None]
    assert any(abs(f - 2.30e9) <= 20e6 for f in peak_freqs), f"Missing 2.30 GHz state in {peak_freqs}"
    assert any(abs(f - 2.70e9) <= 20e6 for f in peak_freqs), f"Missing 2.70 GHz state in {peak_freqs}"

    # Verify State A cluster recovers true amplitude (~ -72 dBm) vs naive mean (~ -79.7 dBm)
    cluster_a = min(active_clusters, key=lambda c: abs((c.peak_frequency_hz or 0.0) - 2.30e9))
    idx_a = int(np.argmin(np.abs(capture.frequencies_hz - 2.30e9)))
    assert cluster_a.frame_count == pytest.approx(20, abs=3)
    assert cluster_a.mean_power_dbm[idx_a] > -74.0
    assert cluster_a.mean_power_dbm[idx_a] > report.envelopes.linear_mean_dbm[idx_a] + 5.0

    # Quiet baseline cluster should contain ~80 noise-only frames with no spurious peak
    quiet = [c for c in report.clusters if c.is_quiet_baseline]
    assert len(quiet) == 1
    assert quiet[0].frame_count >= 70
    assert quiet[0].mean_power_dbm[idx_a] < -87.0


def test_template_matched_summing_discovers_recurring_states_without_guessing_k() -> None:
    capture = _synthetic_ac_hopping_capture(n_frames=120, period_frames=6)
    config = TransientAnalysisConfig(similarity_threshold=0.55, threshold_sigma=3.5)
    report = analyze_transient_spectrogram(capture, config)

    assert len(report.template_groups) >= 2
    peak_freqs = [g.peak_frequency_hz for g in report.template_groups if g.peak_frequency_hz is not None]
    assert any(abs(f - 2.30e9) <= 20e6 for f in peak_freqs)
    assert any(abs(f - 2.70e9) <= 20e6 for f in peak_freqs)

    # Anchor-frame matching: selecting frame 0 (State A) must pull all ~20 phase-0 frames
    anchored = analyze_transient_spectrogram(
        capture,
        TransientAnalysisConfig(similarity_threshold=0.55, anchor_frame_index=0),
    )
    assert anchored.anchored_match is not None
    assert anchored.anchored_match.frame_count == pytest.approx(20, abs=3)
    idx_a = int(np.argmin(np.abs(capture.frequencies_hz - 2.30e9)))
    assert anchored.anchored_match.mean_power_dbm[idx_a] > -74.0


def test_peak_grouped_summing_groups_frames_by_dominant_peak_frequency() -> None:
    capture = _synthetic_ac_hopping_capture(n_frames=120, period_frames=6)
    config = TransientAnalysisConfig(threshold_sigma=3.5, peak_tolerance_hz=30e6)
    report = analyze_transient_spectrogram(capture, config)

    assert len(report.peak_groups) >= 2
    centers = [g.center_frequency_hz for g in report.peak_groups]
    assert any(abs(f - 2.30e9) <= 20e6 for f in centers)
    assert any(abs(f - 2.70e9) <= 20e6 for f in centers)
    group_a = min(report.peak_groups, key=lambda g: abs(g.center_frequency_hz - 2.30e9))
    assert group_a.frame_count == pytest.approx(20, abs=2)


def test_periodic_folding_auto_detects_every_x_frames_and_sums_by_phase() -> None:
    # Single excitation recurring strictly every X = 7 frames
    rng = np.random.default_rng(7)
    n_frames, n_points = 140, 151
    freqs = np.linspace(1.0e9, 2.0e9, n_points)
    times = np.arange(n_frames, dtype=np.float64) * 0.05
    powers = -92.0 + rng.normal(0.0, 0.6, size=(n_frames, n_points))
    peak = 16.0 * np.exp(-0.5 * ((freqs - 1.45e9) / 15e6) ** 2)
    for i in range(0, n_frames, 7):
        powers[i] += peak

    capture = SpectrogramCapture(frequencies_hz=freqs, timestamps_s=times, powers_dbm=powers)
    report = analyze_transient_spectrogram(capture, TransientAnalysisConfig())

    folding = report.periodic_folding
    assert folding.detected_period_frames == 7
    assert folding.used_period_frames == 7
    assert folding.confidence > 0.5
    assert folding.phase_spectra_dbm.shape == (7, n_points)
    assert folding.best_phase_index == 0

    idx_peak = int(np.argmin(np.abs(freqs - 1.45e9)))
    assert folding.phase_spectra_dbm[0, idx_peak] > -78.0
    assert folding.phase_spectra_dbm[1, idx_peak] < -89.0

    # Manual override respected
    manual = analyze_transient_spectrogram(
        capture, TransientAnalysisConfig(manual_period_frames=14)
    )
    assert manual.periodic_folding.used_period_frames == 14
    assert manual.periodic_folding.phase_spectra_dbm.shape == (14, n_points)


def test_peak_hit_exceedance_persistence_and_robust_envelopes_detect_excitations() -> None:
    capture = _synthetic_ac_hopping_capture(n_frames=120, period_frames=6)
    report = analyze_transient_spectrogram(capture, TransientAnalysisConfig(threshold_sigma=3.5))

    idx_a = int(np.argmin(np.abs(capture.frequencies_hz - 2.30e9)))
    idx_b = int(np.argmin(np.abs(capture.frequencies_hz - 2.70e9)))
    idx_noise = int(np.argmin(np.abs(capture.frequencies_hz - 2.05e9)))

    # Exceedance rate (~16.7% at A and B, ~0% at pure noise bin)
    assert 12.0 <= report.peak_hits.exceedance_percent[idx_a] <= 22.0
    assert 12.0 <= report.peak_hits.exceedance_percent[idx_b] <= 22.0
    assert report.peak_hits.exceedance_percent[idx_noise] < 3.0

    # Local peak-hit counts concentrated near A and B
    hits_near_a = int(np.sum(report.peak_hits.local_peak_counts[idx_a - 2 : idx_a + 3]))
    hits_near_b = int(np.sum(report.peak_hits.local_peak_counts[idx_b - 2 : idx_b + 3]))
    assert hits_near_a >= 15
    assert hits_near_b >= 15

    # Persistence 2D histogram sums to N frames in every frequency column
    pers = report.persistence
    assert pers.density_percent.shape == (len(pers.power_edges_dbm) - 1, len(capture.frequencies_hz))
    col_sums = np.sum(pers.counts, axis=0)
    assert np.all(col_sums == 120)

    # Robust envelopes: P95 - Median and temporal_std highlight both peaks
    assert report.envelopes.p95_minus_median_db[idx_a] > 10.0
    assert report.envelopes.p95_minus_median_db[idx_noise] < 3.0
    assert report.envelopes.temporal_std_db[idx_a] > 3.0 * report.envelopes.temporal_std_db[idx_noise]
    assert report.envelopes.temporal_kurtosis[idx_a] > report.envelopes.temporal_kurtosis[idx_noise]


def test_pure_noise_capture_produces_no_spurious_active_groups() -> None:
    rng = np.random.default_rng(123)
    freqs = np.linspace(1.0e9, 2.0e9, 101)
    times = np.arange(60, dtype=np.float64) * 0.05
    powers = -95.0 + rng.normal(0.0, 0.5, size=(60, 101))
    capture = SpectrogramCapture(frequencies_hz=freqs, timestamps_s=times, powers_dbm=powers)

    report = analyze_transient_spectrogram(capture, TransientAnalysisConfig(threshold_sigma=4.5))
    assert report.active_frame_count <= 2
    assert len(report.peak_groups) == 0
    assert len(report.template_groups) == 0
    assert np.all(np.isfinite(report.envelopes.linear_mean_dbm))
    assert np.all(np.isfinite(report.envelopes.temporal_kurtosis))


def test_reference_subtraction_difference_db_flattens_white_noise_ripple_and_recovers_high_duty_peak() -> None:
    rng = np.random.default_rng(31)
    n_frames, n_points = 80, 151
    freqs = np.linspace(1.0e9, 2.0e9, n_points, dtype=np.float64)
    times = np.arange(n_frames, dtype=np.float64) * 0.05

    # Strong frequency-dependent amplifier/white-noise shape (+12 dB tilt + broad bump)
    white_noise_shape = (
        -92.0
        + 10.0 * (freqs - 1.0e9) / 1.0e9
        + 8.0 * np.exp(-0.5 * ((freqs - 1.25e9) / 40e6) ** 2)
    )
    ref = TransientReferenceSpectrum(
        frequencies_hz=freqs,
        powers_dbm=white_noise_shape,
        label="White noise (AC OFF)",
    )

    powers = white_noise_shape[None, :] + rng.normal(0.0, 0.5, size=(n_frames, n_points))
    # High-duty-cycle peak (present in 75% of frames -> self-median would hide it!)
    peak = 12.0 * np.exp(-0.5 * ((freqs - 1.65e9) / 15e6) ** 2)
    for i in range(n_frames):
        if i % 4 != 3:
            powers[i] += peak

    capture = SpectrogramCapture(frequencies_hz=freqs, timestamps_s=times, powers_dbm=powers)
    config = TransientAnalysisConfig(reference_mode="difference_db", threshold_sigma=3.5)
    report = analyze_transient_spectrogram(capture, config, reference=ref)

    assert report.value_unit == "dB"
    assert report.reference_mode == "difference_db"
    assert report.reference is not None
    assert report.display_matrix.shape == (n_frames, n_points)

    # Ripple bin at 1.25 GHz must be flattened near 0 dB with negligible exceedance
    idx_ripple = int(np.argmin(np.abs(freqs - 1.25e9)))
    idx_peak = int(np.argmin(np.abs(freqs - 1.65e9)))
    assert abs(float(report.envelopes.median_display[idx_ripple])) < 0.5
    assert report.peak_hits.exceedance_percent[idx_ripple] < 5.0

    # High-duty-cycle peak at 1.65 GHz must be detected (~75% exceedance) and show ~+12 dB in active cluster
    assert 65.0 <= report.peak_hits.exceedance_percent[idx_peak] <= 85.0
    active_clusters = [c for c in report.clusters if not c.is_quiet_baseline]
    assert len(active_clusters) >= 1
    assert active_clusters[0].mean_display[idx_peak] > 10.5
    # Verify honest linear-power math: linear_mean_display == linear_mean_dbm - ref_dbm
    assert np.allclose(
        report.envelopes.linear_mean_display,
        report.envelopes.linear_mean_dbm - white_noise_shape,
        atol=1e-9,
    )


def test_reference_subtraction_linear_power_watts_preserves_signed_watts() -> None:
    freqs = np.linspace(2.0e9, 2.5e9, 51, dtype=np.float64)
    times = np.arange(20, dtype=np.float64) * 0.05
    ref_dbm = np.full(51, -80.0)
    ref_w = dbm_to_w(ref_dbm)

    powers = np.full((20, 51), -80.0)
    # Add +10 dB peak on even frames at 2.25 GHz
    idx_pk = 25
    powers[::2, idx_pk] = -70.0
    powers[1::2, idx_pk] = -80.0

    capture = SpectrogramCapture(frequencies_hz=freqs, timestamps_s=times, powers_dbm=powers)
    ref = TransientReferenceSpectrum(frequencies_hz=freqs, powers_dbm=ref_dbm, label="Noise floor")
    report = analyze_transient_spectrogram(
        capture,
        TransientAnalysisConfig(reference_mode="subtract_power_signed", threshold_sigma=3.0),
        reference=ref,
    )

    assert report.value_unit == "W"
    # Even frames: 1e-10 W - 1e-11 W = 9e-11 W; odd frames: 0 W -> overall mean = 4.5e-11 W
    expected_mean_w = 0.5 * (1e-10 - 1e-11)
    assert np.isclose(report.envelopes.linear_mean_display[idx_pk], expected_mean_w, rtol=1e-6)
    assert abs(float(report.envelopes.linear_mean_display[0])) < 1e-20
    assert np.allclose(report.display_matrix[1::2, :], 0.0, atol=1e-22)
    assert np.isclose(report.display_matrix[0, idx_pk], 1e-10 - ref_w[idx_pk], rtol=1e-6)


def test_reference_subtraction_rejects_mismatched_grid_or_missing_reference() -> None:
    capture = _synthetic_ac_hopping_capture(n_frames=20, n_points=51)
    with pytest.raises(ValueError, match="reference"):
        analyze_transient_spectrogram(
            capture,
            TransientAnalysisConfig(reference_mode="difference_db"),
            reference=None,
        )

    wrong_grid_ref = TransientReferenceSpectrum(
        frequencies_hz=np.linspace(3.0e9, 4.0e9, 51),
        powers_dbm=np.full(51, -90.0),
        label="Wrong range",
    )
    with pytest.raises(ValueError, match="grid"):
        analyze_transient_spectrogram(
            capture,
            TransientAnalysisConfig(reference_mode="difference_db"),
            reference=wrong_grid_ref,
        )

    with pytest.raises(ValueError, match="reference_mode"):
        TransientAnalysisConfig(reference_mode="bogus_mode")

