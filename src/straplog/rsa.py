"""Respiratory sinus arrhythmia (RSA): how far heart rate follows a paced breath.
Format-agnostic, like `straplog.hrv`; `export.rsa` applies it to a file's pacer runs.

The same definitions as the StrapLog app (HRVKit `InstantHR`, `Cosinor`, `BreathSwing`,
`RSABlock`; StrapLogCore `RSASummary`), held together by a parity test on the
`rsa-calibration` fixture:

- instant HR: each beat `artifact_mask` keeps gives hr = 60000/rr at t = t_end - rr/2;
  dropped beats leave a hole, nothing is interpolated;
- a pacer run's block starts SETTLE_BREATHS whole breaths after the breath the pacer start
  falls in (breath k starts at t0 + k * period; the start snaps to the nearest breath boundary,
  so a millisecond of jitter between the start and t0 cannot move the block by a breath) and
  holds every whole breath up to the stop;
- per breath: max - min HR, None with < MIN_BEATS_PER_BREATH samples or a gap > MAX_HOLE_S
  (the breath's edges count);
- per window of WINDOW_BREATHS whole breaths, stride one breath, a cosinor
  hr(tau) = m + c*tau + a*cos(w*tau) + b*sin(w*tau): swing = 2*sqrt(a^2+b^2) bpm,
  sync = 1 - SS_res/SS_trend (0-1), peak = atan2(b, a)/2pi mod 1 (fraction of the breath
  from inhale start). No fit with < MIN_SAMPLES_PER_FIT_BREATH samples per breath or holes
  (gaps > MAX_HOLE_S, summed) over MAX_HOLE_FRACTION of the window;
- the block: median swing, median sync, circular mean of the peaks.
"""
from __future__ import annotations

import math

import numpy as np

from .hrv import artifact_mask

SETTLE_BREATHS = 2
WINDOW_BREATHS = 4
MIN_BEATS_PER_BREATH = 4
MAX_HOLE_S = 3.0
MIN_SAMPLES_PER_FIT_BREATH = 3
MAX_HOLE_FRACTION = 0.25
_SLACK = 1e-9


def settled_from_s(origin_s: float, start_s: float, period_s: float) -> float:
    """Where a run's block begins: SETTLE_BREATHS breaths after the breath boundary nearest
    start_s, on the pacer's own grid (breath k starts at origin_s + k * period_s)."""
    k = math.floor((start_s - origin_s) / period_s + 0.5)
    return origin_s + (k + SETTLE_BREATHS) * period_s


def instant_hr(t_end_s, rr_ms) -> tuple[np.ndarray, np.ndarray]:
    """(t_s, hr_bpm) for the beats `artifact_mask` keeps, in beat order."""
    t_end_s = np.asarray(t_end_s, dtype=float)
    rr = np.asarray(rr_ms, dtype=float)
    keep = artifact_mask(rr)
    return t_end_s[keep] - rr[keep] / 2000, 60_000 / rr[keep]


def _gaps(t: np.ndarray, from_s: float, to_s: float) -> np.ndarray:
    return np.diff(np.concatenate([[from_s], np.sort(t), [to_s]]))


def breath_swing(t, hr, start_s: float, end_s: float) -> float | None:
    """Max - min HR with start_s <= t < end_s; None when not measurable."""
    t, hr = np.asarray(t), np.asarray(hr)
    k = (t >= start_s) & (t < end_s)
    if k.sum() < MIN_BEATS_PER_BREATH or _gaps(t[k], start_s, end_s).max() > MAX_HOLE_S:
        return None
    return float(hr[k].max() - hr[k].min())


def cosinor(t, hr, period_s: float, from_s: float, breaths: int = WINDOW_BREATHS) -> dict | None:
    """The fit over from_s <= t < from_s + breaths * period_s, tau = t - from_s; None if gated."""
    t, hr = np.asarray(t), np.asarray(hr)
    to_s = from_s + breaths * period_s
    k = (t >= from_s) & (t < to_s)
    if k.sum() < MIN_SAMPLES_PER_FIT_BREATH * breaths:
        return None
    gaps = _gaps(t[k], from_s, to_s)
    if gaps[gaps > MAX_HOLE_S].sum() > MAX_HOLE_FRACTION * (to_s - from_s):
        return None
    tau, y, w = t[k] - from_s, hr[k], 2 * math.pi / period_s
    x = np.column_stack([np.ones_like(tau), tau, np.cos(w * tau), np.sin(w * tau)])
    beta, *_ = np.linalg.lstsq(x, y, rcond=None)
    trend = y - x[:, :2] @ np.linalg.lstsq(x[:, :2], y, rcond=None)[0]
    ss_trend = float(trend @ trend)
    if ss_trend <= 0:
        return None
    res = y - x @ beta
    a, b = beta[2], beta[3]
    return {"n": int(k.sum()), "mean_bpm": float(beta[0]), "slope_bpm_per_s": float(beta[1]),
            "swing_bpm": float(2 * math.hypot(a, b)), "sync": float(1 - (res @ res) / ss_trend),
            "peak_fraction": (math.atan2(b, a) / (2 * math.pi)) % 1}


def block(t, hr, period_s: float, origin_s: float, from_s: float, to_s: float) -> dict:
    """Every whole breath in [from_s, to_s) (breath k starts at origin_s + k*period_s), its
    swing, and the cosinor windows; `swing_bpm`, `sync`, `peak_fraction` summarise the fits
    (None with no fit)."""
    first = math.ceil((from_s - origin_s) / period_s - _SLACK)
    last = math.floor((to_s - origin_s) / period_s + _SLACK)
    bounds = [origin_s + k * period_s for k in range(first, last + 1)]
    swings = [breath_swing(t, hr, s, e) for s, e in zip(bounds, bounds[1:])]
    starts = bounds[:-WINDOW_BREATHS] if len(bounds) > WINDOW_BREATHS else []
    fits = [f for s in starts if (f := cosinor(t, hr, period_s, s))]
    peaks = [2 * math.pi * f["peak_fraction"] for f in fits]
    return {
        "breaths": len(swings), "breaths_valid": sum(s is not None for s in swings),
        "windows": len(starts), "windows_fitted": len(fits),
        "swing_bpm": float(np.median([f["swing_bpm"] for f in fits])) if fits else None,
        "sync": float(np.median([f["sync"] for f in fits])) if fits else None,
        "peak_fraction": (math.atan2(sum(map(math.sin, peaks)), sum(map(math.cos, peaks)))
                          / (2 * math.pi)) % 1 if fits else None,
        "breath_swings_bpm": swings, "fits": fits,
    }


def runs(t_end_ms, rr_ms, sessions: list[dict], end_ms: int) -> list[dict]:
    """One summary per pacer session (`export.pacer_sessions`) with a whole breath after
    settling: the session's fields, `stop_ms` filled (the next start, else `end_ms`, when
    unstopped), plus the `block` fields. The whole series is cleaned at once."""
    t_end_ms = np.asarray(t_end_ms, dtype=float)
    if not t_end_ms.size:
        return []
    origin = t_end_ms[0]
    s = lambda ms: (ms - origin) / 1000
    t, hr = instant_hr(s(t_end_ms), rr_ms)
    out = []
    for i, p in enumerate(sessions):
        stop = p["stop_ms"]
        if stop is None:
            stop = sessions[i + 1]["start_ms"] if i + 1 < len(sessions) else end_ms
        if stop <= p["start_ms"]:
            continue
        period = 60 / p["rate"]
        b = block(t, hr, period, s(p["t0_ms"]), settled_from_s(s(p["t0_ms"]), s(p["start_ms"]), period),
                  s(stop))
        if b["breaths"]:
            out.append(p | {"stop_ms": stop} | b)
    return out
