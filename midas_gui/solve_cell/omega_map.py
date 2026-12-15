"""Frame -> omega mapping, scan grouping and detector side for multi-panel rotation scans (pure numpy).

Why a fitted mapping (not ``start + i * step``)
-----------------------------------------------
The per-frame omega stored by areaDetector is the motor readback captured when the IOC builds the
frame. The readback refreshes at its own rate (at 3-ID-C about 47 Hz against 50 frames/s), so it
repeats a value every ~18 frames and then jumps by more than one frame's travel. The median of the
non-zero readback differences is therefore the size of a *readback jump* (0.1054 deg there), not
the motor travel per frame (0.0998 deg); using it as the step put the last frame of a 59 deg scan
3 deg off. Taking the commanded start for the first frame adds up to one frame of offset.

:func:`fit_omega_line` fits ``omega = slope * counter + intercept`` to the readbacks of the frames
inside the commanded range, against the detector frame counter (``NDArrayUniqueId``, the
detector's own clock: a dropped frame leaves a gap in it but not in the file index), with an
iterative outlier clip (a frozen readback). The slope is the step; omega of every frame is the line
evaluated at that frame's counter, so dropped frames are handled.

What the fit cannot see: the readback and the frame timestamp are captured at the same moment, after
the exposure, so a constant delay between exposure and capture shifts the whole line by
speed x delay. That (and any omega-zero change between scans) is one constant per scan; it is
measured from the diffraction itself by :mod:`panel_align` (group / panel omega offsets).

Groups
------
:func:`infer_run_groups` splits panels into acquisition runs from the frame timestamps the files
carry (``NDArrayEpicsTSSec``/``NDArrayEpicsTSnSec``): scans of one bluesky run follow each other at a
regular cadence, so a gap much longer than the typical one starts a new run. The 3-ID-C area-detector
files carry no run id, so this is inferred, and reported as such. :func:`panel_side` gives the side
of the beam a panel sits on from its calibration (beam centre column vs the panel centre), the
fallback grouping when timestamps are missing.
"""
from __future__ import annotations

from typing import Optional

import numpy as np

UID_FIELD_DEFAULT = "entry/instrument/detector/NDAttributes/NDArrayUniqueId"
TS_SEC_FIELD = "entry/instrument/detector/NDAttributes/NDArrayEpicsTSSec"
TS_NSEC_FIELD = "entry/instrument/detector/NDAttributes/NDArrayEpicsTSnSec"
TS_FLOAT_FIELD = "entry/instrument/detector/NDAttributes/NDArrayTimeStamp"
EPICS_EPOCH_OFFSET_S = 631152000.0       # 1990-01-01 -> 1970-01-01
CLIP_DEG_DEFAULT = 0.5
RUN_GAP_FACTOR_DEFAULT = 1.8


def fit_omega_line(readback, counter, window, clip_deg: float = CLIP_DEG_DEFAULT,
                   max_iter: int = 10) -> dict:
    """Least-squares ``omega = slope * counter + intercept`` over the frames ``window`` (index array).

    Readbacks more than ``clip_deg`` from the line are left out, iteratively. Returns slope,
    intercept and residual statistics (rms/max of the kept frames, number clipped)."""
    readback = np.asarray(readback, float)
    counter = np.asarray(counter, float)
    window = np.asarray(window, int)
    if window.size < 3:
        raise ValueError(f"omega fit needs >= 3 frames in the window, got {window.size}")
    x, y = counter[window], readback[window]
    keep = np.ones(window.size, bool)
    coef = np.polyfit(x, y, 1)
    for _ in range(max_iter):
        coef = np.polyfit(x[keep], y[keep], 1)
        r = y - np.polyval(coef, x)
        new = np.abs(r) <= clip_deg
        if new.sum() < 3 or (new == keep).all():
            break
        keep = new
    r = y - np.polyval(coef, x)
    rk = r[keep]
    # constant-speed check: slope of each half of the kept frames
    kx, ky = x[keep], y[keep]
    half = kx.size // 2
    halves = [float(np.polyfit(kx[s], ky[s], 1)[0]) if kx[s].size >= 3 else float("nan")
              for s in (slice(0, half), slice(half, None))]
    return {"slope": float(coef[0]), "intercept": float(coef[1]),
            "resid_rms_deg": float(rk.std()), "resid_max_abs_deg": float(np.abs(rk).max()),
            "n_used": int(keep.sum()), "n_window": int(window.size), "n_clipped": int((~keep).sum()),
            "slope_halves": halves}


def omega_mapping(readback, counter=None, *, start: float, end: float, frame_range=None,
                  clip_deg: float = CLIP_DEG_DEFAULT) -> dict:
    """Fitted frame -> omega mapping of one scan, in FILE frame indices.

    ``readback``: per-frame omega (deg); ``counter``: detector frame counter (``NDArrayUniqueId``);
    ``None`` uses the file index. ``[start, end]``: the commanded scan range (either order).
    ``frame_range``: optional ``(lo, hi)`` file-index limits (hi exclusive).

    Frames are first selected by readback inside the range; the line is fitted to them; the final
    window is every frame whose FITTED omega (taken as the frame centre) lies inside the range.
    Returns ``first_idx``, ``last_idx``, ``step`` (= slope per counter tick), ``ref_deg`` (fitted
    omega at ``first_idx``), ``omega_per_frame`` (fitted omega of every file frame), the fit
    diagnostics and ``dropped_frames`` (counter gaps)."""
    rb = np.asarray(readback, float).ravel()
    n = rb.size
    cnt = np.arange(n, dtype=float) if counter is None else np.asarray(counter, float).ravel()
    if cnt.size != n:
        raise ValueError(f"counter has {cnt.size} entries for {n} readbacks")
    lo_f, hi_f = (0, n) if frame_range is None else (max(int(frame_range[0]), 0),
                                                     min(int(frame_range[1]), n))
    lo, hi = (start, end) if start <= end else (end, start)
    eps = 1e-6                     # a frame sitting exactly on a range edge counts as inside
    idx = np.arange(lo_f, hi_f)
    win = idx[(rb[idx] >= lo - eps) & (rb[idx] <= hi + eps)]
    if win.size < 3:
        raise ValueError(f"only {win.size} frames have a readback in [{lo:g}, {hi:g}] deg "
                         f"(readback range [{rb.min():g}, {rb.max():g}])")
    fit = fit_omega_line(rb, cnt, win, clip_deg)
    om = fit["slope"] * cnt + fit["intercept"]
    inside = idx[(om[idx] >= lo - eps) & (om[idx] <= hi + eps)]
    if inside.size < 2:
        raise ValueError("fitted omega leaves fewer than 2 frames inside the commanded range")
    first, last = int(inside[0]), int(inside[-1])
    gaps = np.flatnonzero(np.diff(cnt[first:last + 1]) != 1)
    return {"mode": "fit", "start": float(start), "end": float(end),
            "first_idx": first, "last_idx": last, "step": fit["slope"],
            "ref_deg": float(om[first]), "omega_per_frame": om,
            "counter": "NDArrayUniqueId" if counter is not None else "file_index",
            "fit": fit, "measured_first_deg": float(rb[first]),
            "dropped_frames": [{"after_index": int(first + i),
                                "missing": int(cnt[first + i + 1] - cnt[first + i] - 1)} for i in gaps]}


def read_scan_arrays(path: str, field: str, uid_field: Optional[str] = UID_FIELD_DEFAULT) -> dict:
    """Readback, frame counter and first/last frame time (Unix s) of one areaDetector HDF5 file.
    Missing counter/timestamp datasets come back as ``None``."""
    import h5py
    out = {"readback": None, "counter": None, "t_first": None, "t_last": None}
    with h5py.File(str(path), "r") as f:
        if field not in f:
            raise KeyError(f"omega field {field!r} not found in {path}")
        out["readback"] = np.asarray(f[field][()], float).ravel()
        if uid_field and uid_field in f:
            out["counter"] = np.asarray(f[uid_field][()], float).ravel()
        t = None
        if TS_SEC_FIELD in f and TS_NSEC_FIELD in f:
            t = np.asarray(f[TS_SEC_FIELD][()], float).ravel() + 1e-9 * np.asarray(
                f[TS_NSEC_FIELD][()], float).ravel()
        elif TS_FLOAT_FIELD in f:
            t = np.asarray(f[TS_FLOAT_FIELD][()], float).ravel()
        if t is not None and t.size and np.isfinite(t).all() and t.max() > 0:
            out["t_first"] = float(t.min() + EPICS_EPOCH_OFFSET_S)
            out["t_last"] = float(t.max() + EPICS_EPOCH_OFFSET_S)
    return out


def infer_run_groups(times: dict, gap_factor: float = RUN_GAP_FACTOR_DEFAULT) -> dict:
    """``{panel: (t_first, t_last)}`` -> ``{panel: "run1", ...}`` by splitting at long gaps.

    The idle gap between consecutive scans (``t_first`` of a scan minus ``t_last`` of the previous
    one) is regular inside one run; a gap longer than ``gap_factor`` x the median gap starts a new
    run. With fewer than 3 scans there is no cadence to compare against, so all scans form one run.
    Panels with unknown times are left out (caller falls back to another grouping)."""
    known = sorted((v[0], v[1], k) for k, v in times.items()
                   if v is not None and v[0] is not None and v[1] is not None)
    if not known:
        return {}
    gaps = np.array([known[i][0] - known[i - 1][1] for i in range(1, len(known))])
    med = float(np.median(gaps)) if gaps.size else 0.0
    out, run = {}, 1
    for i, (_t0, _t1, k) in enumerate(known):
        if i and gaps.size >= 2 and gaps[i - 1] > gap_factor * max(med, 1e-6):
            run += 1
        out[k] = f"run{run}"
    return out


def panel_side(geometry: dict) -> str:
    """Side of the beam the panel sits on, from its calibration: ``"lab_y+"`` when the panel centre
    has positive MIDAS lab Y, else ``"lab_y-"``.

    MIDAS: y_lab of a pixel = (BC_y - column) * px, so the panel centre has y_lab of the sign of
    ``BC_y - (NrPixelsY - 1) / 2``. Observed at 3-ID-C (Oct 2026): detX -185 (inboard) panels have
    BC_y < 0 -> ``lab_y-``; detX -65/-10 (outboard) have BC_y > NrPixelsY -> ``lab_y+``."""
    ny = geometry.get("nrpixels_y") or 0
    centre = (float(ny) - 1.0) / 2.0 if ny else 0.0
    return "lab_y+" if float(geometry["BC_y"]) - centre > 0 else "lab_y-"
