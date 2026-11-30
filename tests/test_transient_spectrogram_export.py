"""TDD tests for transient spectrogram TXT + PNG bundle export and TXT reload."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from PySide6.QtGui import QImage

from app.spectrum.transient_analysis import (
    SpectrogramCapture,
    TransientAnalysisConfig,
    TransientReferenceSpectrum,
    analyze_transient_spectrogram,
)
from app.spectrum.transient_export import (
    ANALYSIS_EXPORT_VARIANTS,
    export_transient_analysis_png,
    export_transient_bundle,
    export_transient_text_files,
    load_reference_spectrum_file,
    load_spectrogram_txt,
)
from tests.shell_test_isolation import shell_qt_application  # noqa: F401


def _make_report():
    rng = np.random.default_rng(19)
    n_frames, n_points = 60, 81
    freqs = np.linspace(1.5e9, 2.5e9, n_points, dtype=np.float64)
    times = np.arange(n_frames, dtype=np.float64) * 0.04
    base = datetime(2026, 11, 26, 11, 0, 0, tzinfo=UTC)
    utcs = tuple(base + timedelta(seconds=float(t)) for t in times)
    powers = -88.0 + rng.normal(0.0, 0.6, size=(n_frames, n_points))
    peak_a = 17.0 * np.exp(-0.5 * ((freqs - 1.85e9) / 14e6) ** 2)
    peak_b = 14.0 * np.exp(-0.5 * ((freqs - 2.20e9) / 14e6) ** 2)
    for i in range(n_frames):
        if i % 5 == 0:
            powers[i] += peak_a
        elif i % 5 == 2:
            powers[i] += peak_b
    capture = SpectrogramCapture(
        frequencies_hz=freqs,
        timestamps_s=times,
        powers_dbm=powers,
        acquired_at_utc=utcs,
        source_label="TRAC1_FAST",
        metadata={"device_idn": "ANRITSU,MS2830A,SIM,7.03.00", "rbw_hz": "30000"},
    )
    return analyze_transient_spectrogram(capture, TransientAnalysisConfig(cluster_count=4))


def test_text_export_writes_self_describing_spectrogram_and_variants_and_roundtrips(tmp_path: Path) -> None:
    report = _make_report()
    base = tmp_path / "ac_run_1000"
    spec_path, var_path = export_transient_text_files(base, report)

    assert spec_path == tmp_path / "ac_run_1000_spectrogram.txt"
    assert var_path == tmp_path / "ac_run_1000_variants.txt"
    assert spec_path.exists() and spec_path.stat().st_size > 0
    assert var_path.exists() and var_path.stat().st_size > 0

    spec_text = spec_path.read_text(encoding="utf-8")
    assert "# units: frequency=Hz, elapsed=s, power=dBm" in spec_text
    assert "ANRITSU,MS2830A,SIM,7.03.00" in spec_text

    var_text = var_path.read_text(encoding="utf-8")
    assert "frequency_hz\tlinear_mean_dbm\tmedian_dbm\tmax_hold_dbm" in var_text
    assert "exceedance_percent" in var_text
    assert "local_peak_count" in var_text
    assert "cluster_1_mean_dbm" in var_text
    assert "template_1_mean_dbm" in var_text
    assert "peak_group_1_mean_dbm" in var_text
    assert "periodic_best_phase_" in var_text

    # Round-trip reload restores frequencies, timestamps, and power matrix accurately
    reloaded = load_spectrogram_txt(spec_path)
    assert reloaded.frame_count == report.capture.frame_count
    assert reloaded.point_count == report.capture.point_count
    assert np.allclose(reloaded.frequencies_hz, report.capture.frequencies_hz, rtol=1e-9, atol=1e-3)
    assert np.allclose(reloaded.timestamps_s, report.capture.timestamps_s, rtol=1e-9, atol=1e-6)
    assert np.allclose(reloaded.powers_dbm, report.capture.powers_dbm, rtol=0.0, atol=1e-5)
    assert reloaded.source_label == "TRAC1_FAST"


def test_full_bundle_exports_txt_and_valid_png_for_every_variant(
    tmp_path: Path, shell_qt_application  # noqa: F811
) -> None:
    report = _make_report()
    bundle = export_transient_bundle(
        tmp_path / "capture_test",
        report,
        variant="clusters",
        title="AC MTJ Capture",
    )

    assert bundle.spectrogram_txt.exists()
    assert bundle.variants_txt.exists()
    assert bundle.spectrogram_png.exists()
    assert bundle.analysis_png.exists()

    for png_path in (bundle.spectrogram_png, bundle.analysis_png):
        img = QImage(str(png_path))
        assert not img.isNull(), f"Invalid PNG image at {png_path}"
        assert img.width() >= 1000 and img.height() >= 1000

    # Verify every variant renders cleanly to PNG without errors
    for variant in ANALYSIS_EXPORT_VARIANTS:
        out_png = tmp_path / f"variant_{variant}.png"
        export_transient_analysis_png(out_png, report, variant=variant)
        img = QImage(str(out_png))
        assert not img.isNull(), f"Variant {variant!r} failed PNG export"

    with pytest.raises(ValueError, match="variant"):
        export_transient_analysis_png(tmp_path / "bad.png", report, variant="unknown_mode")


def test_reference_subtracted_export_preserves_units_and_loads_reference_files(
    tmp_path: Path, shell_qt_application  # noqa: F811
) -> None:
    base_report = _make_report()
    cap = base_report.capture
    ref_dbm = np.full(cap.point_count, -88.0, dtype=np.float64)
    ref = TransientReferenceSpectrum(
        frequencies_hz=cap.frequencies_hz,
        powers_dbm=ref_dbm,
        label="White noise 100fr",
    )

    for mode, expected_unit, expected_col in (
        ("difference_db", "dB", "linear_mean_db"),
        ("subtract_power_signed", "W", "linear_mean_w"),
    ):
        report = analyze_transient_spectrogram(
            cap,
            TransientAnalysisConfig(reference_mode=mode, cluster_count=4),
            reference=ref,
        )
        bundle = export_transient_bundle(
            tmp_path / f"ref_{mode}",
            report,
            variant="clusters",
        )
        var_text = bundle.variants_txt.read_text(encoding="utf-8")
        assert f"# reference_mode: {mode}" in var_text
        assert f"# value_unit: {expected_unit}" in var_text
        assert "reference_dbm" in var_text
        assert expected_col in var_text
        assert not QImage(str(bundle.spectrogram_png)).isNull()
        assert not QImage(str(bundle.analysis_png)).isNull()

    # Load reference from: (1) 2-column CSV, (2) exported _variants.txt, (3) exported _spectrogram.txt
    csv_ref = tmp_path / "white_noise.csv"
    csv_lines = ["frequency_hz,power_dbm"] + [
        f"{f:.12g},{p:.6f}" for f, p in zip(cap.frequencies_hz, ref_dbm, strict=True)
    ]
    csv_ref.write_text("\n".join(csv_lines) + "\n", encoding="utf-8")
    loaded_csv = load_reference_spectrum_file(csv_ref)
    assert np.allclose(loaded_csv.frequencies_hz, cap.frequencies_hz)
    assert np.allclose(loaded_csv.powers_dbm, ref_dbm)

    loaded_spec = load_reference_spectrum_file(tmp_path / "ref_difference_db_spectrogram.txt")
    assert np.allclose(loaded_spec.frequencies_hz, cap.frequencies_hz)
    assert loaded_spec.powers_dbm.shape == (cap.point_count,)

    loaded_var = load_reference_spectrum_file(tmp_path / "ref_difference_db_variants.txt")
    assert np.allclose(loaded_var.frequencies_hz, cap.frequencies_hz)
    assert loaded_var.powers_dbm.shape == (cap.point_count,)

