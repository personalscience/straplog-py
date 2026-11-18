"""straplog.rsa and export.rsa: heart rate following the breath, per pacer session."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path

import numpy as np
import pytest

from conftest import START_MS, make_v3
from straplog import export, rsa

# The app repo's fixtures: real RR from the 261115 calibration session, kept there (public by
# the owner's choice), not copied here. The parity test skips where the app repo is absent.
APP_FIXTURES = Path(os.environ.get("STRAPLOG_APP", Path.home() / "dev/iOS Projects/StrapLog")) / "Tests/fixtures"


def wave_beats(seconds: float, peak: float = 0.6, period: float = 10.0):
    """(t_end_s, rr_ms): HR 60 +- 5 bpm peaking `peak` into each `period`, the rate taken at
    each beat's midpoint, where instant HR puts it."""
    f = lambda t: 60 + 5 * math.cos(2 * math.pi * (t / period - peak))
    t, ends, rr = 0.0, [], []
    while t < seconds:
        hr = f(t + 30 / f(t))
        t += 60 / hr
        ends.append(t)
        rr.append(60_000 / hr)
    return np.array(ends), np.array(rr)


def test_block_recovers_a_sinusoid():
    t, hr = rsa.instant_hr(*wave_beats(95))
    b = rsa.block(t, hr, period_s=10, origin_s=0, from_s=3, to_s=95)
    assert b["breaths"] == b["breaths_valid"] == 8          # 10..90 s
    assert b["windows"] == b["windows_fitted"] == 5
    assert b["swing_bpm"] == pytest.approx(10, abs=0.1)
    assert b["sync"] > 0.99
    assert b["peak_fraction"] == pytest.approx(0.6, abs=0.01)


def test_peak_is_a_circular_mean():
    t, hr = rsa.instant_hr(*wave_beats(95, peak=0.0))
    p = rsa.block(t, hr, 10, 0, 0, 95)["peak_fraction"]
    assert min(p, 1 - p) < 0.01


def test_gates():
    t = np.arange(0.5, 40, 1.0)
    hr = 60 + np.sin(t)
    assert rsa.breath_swing(t, hr, 0, 10) is not None
    hole = (t < 3) | (t > 7)                                  # 3.5 -> 7.5: a 4.5 s gap
    assert rsa.breath_swing(t[hole], hr[hole], 0, 10) is None
    assert rsa.cosinor(t[:11], hr[:11], 10, 0) is None        # 11 samples < 3 per breath * 4


def test_export_rsa_per_session(tmp_path: Path):
    ends, rr = wave_beats(130)
    notes = [(START_MS + round(e * 1000), [round(r * 1024 / 1000)]) for e, r in zip(ends, rr)]
    path = make_v3(tmp_path / "p.sqlite", notes, activity="other", end_ms=START_MS + 131_000, events=[
        (START_MS, "pacer_start", f"6.0/min in5.0 out5.0 t0={START_MS}"),
        (START_MS + 70_000, "pacer_start", f"6.0/min in5.0 out5.0 t0={START_MS + 70_000}"),
        (START_MS + 125_000, "pacer_stop", None)])
    first, second = export.rsa(path)
    assert first["stop_ms"] == START_MS + 70_000, "unstopped: ends at the next start"
    assert (first["breaths"], first["windows"]) == (5, 2)
    assert first["swing_bpm"] == pytest.approx(10, abs=0.2)
    assert first["peak_fraction"] == pytest.approx(0.6, abs=0.02)
    assert second["stop_ms"] == START_MS + 125_000 and second["breaths"] == 3


@pytest.mark.skipif(not (APP_FIXTURES / "rsa-calibration-summary.json").exists(),
                    reason="needs the StrapLog app repo's fixtures (STRAPLOG_APP)")
def test_parity_with_the_app_on_rsa_calibration():
    """The app's RSASummaryTests checks the same file within 0.1 bpm / 0.01 sync."""
    fx = json.loads((APP_FIXTURES / "rsa-calibration.json").read_text())
    expected = json.loads((APP_FIXTURES / "rsa-calibration-summary.json").read_text())
    sessions = [{k: e[k] for k in ("start_ms", "stop_ms", "rate", "t0_ms")} for e in expected]
    got = rsa.runs(fx["t_end_ms"], fx["rr_ms"], sessions, end_ms=fx["t_end_ms"][-1])
    assert len(got) == len(expected)
    for g, e in zip(got, expected):
        for k in ("breaths", "breaths_valid", "windows", "windows_fitted"):
            assert g[k] == e[k], (e["label"], k)
        for k in ("swing_bpm", "sync", "peak_fraction"):
            assert g[k] == pytest.approx(e[k], abs=1e-9), (e["label"], k)


def test_settle_is_two_breaths_on_the_breath_grid():
    # 13.33 s breaths (4.5/min): a millisecond either side of t0 must not move the block
    period = 60 / 4.5
    for jitter in (0.0, 0.001, 0.003, -0.001):
        assert rsa.settled_from_s(100.0, 100.0 + jitter, period) == pytest.approx(100.0 + 2 * period)
    # a pacer started k whole breaths into a pacer begun earlier settles from that breath
    assert rsa.settled_from_s(100.0, 100.0 + 3 * period + 0.002, period) == pytest.approx(100.0 + 5 * period)
