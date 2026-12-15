"""Per-panel omega offsets for a pooled multi-panel Solve Cell run (pure numpy; no Qt).

Each panel is a separate rotation scan, and each scan's frame->omega mapping can carry its own
small error (trigger latency, stage start-up, an auto-detected first frame that is off by a few
frames). Pooling treats all panels as one crystal, so a per-panel error of a degree or two moves
that panel's reciprocal-space points by far more than the indexing tolerance, and a correct lattice
indexes badly. On the real Oct-2026 ruby data the offsets were about +1.9, -4.1, -2.6, -1.0 degrees
on four of six panels.

:func:`fit_panel_omega_offsets` finds those offsets given a lattice HYPOTHESIS (a cell; its
orientation is fitted). It is a hypothesis test, not a free fit: the offsets are only meaningful
if the cell is right, and a wrong cell can also gain from them (five extra parameters), so judge a
phase by comparing against decoys that were aligned the same way (see ``phase_screen``).

Gauge: a common shift of every panel is the same as a rotation of the crystal about the omega axis,
so offsets are reported relative to the panel with the most spots (offset 0).
"""
from __future__ import annotations

from typing import Optional

import numpy as np

from .assign import fractional_misfit

TWO_PI = 2.0 * np.pi


def _g_1d(qlab, omega_deg, shift_deg):
    from .geometry_adapter import qlab_to_sample
    return qlab_to_sample(qlab, np.asarray(omega_deg, float) + shift_deg) / TWO_PI


def _fit_rotation(B0, g, tol, UB, n_iter=6):
    """Rotation-only refinement (fixed cell shape B0): best UB = R @ B0 for the spots within tol."""
    for _ in range(n_iter):
        frac, h = fractional_misfit(UB, g * TWO_PI)
        ok = frac < tol
        if ok.sum() < 3:
            break
        H = (B0 @ h[ok].T).T
        U, _s, Vt = np.linalg.svd(H.T @ g[ok])
        d = np.sign(np.linalg.det(Vt.T @ U.T)) or 1.0
        UB = Vt.T @ np.diag([1, 1, d]) @ U.T @ B0
    return UB


def _score(UB, g, tol):
    frac, _ = fractional_misfit(UB, g * TWO_PI)
    f = np.clip(frac, 0, 0.5)
    return int((frac < tol).sum()) - 0.01 * float(f.mean())


def fit_panel_omega_offsets(qlab, omega_deg, panel_id, B0, *, tol: float = 0.08,
                            max_shift_deg: float = 8.0, step_deg: float = 0.1, n_iter: int = 4,
                            n_search: int = 300_000, seed: int = 0,
                            UB0: Optional[np.ndarray] = None) -> dict:
    """Fit one omega offset per panel + the crystal orientation for the cell ``B0`` (1/d columns).

    ``qlab``/``omega_deg``/``panel_id`` are the spot table's own columns (lab-frame q in 2π/d, the
    omega each spot was ingested at). ``UB0`` skips the random orientation search when a good
    orientation is already known. Returns ``offsets`` ({panel: degrees, relative to the best-populated
    panel}), ``UB``, ``n_matched`` / ``rms`` before and after (at ``tol``), ``per_panel`` rows and
    ``reference_panel``.
    """
    qlab = np.asarray(qlab, float)
    om0 = np.asarray(omega_deg, float)
    pid = np.asarray(panel_id)
    panels = sorted(int(p) for p in set(pid))
    B0 = np.asarray(B0, float)
    shifts = {p: 0.0 for p in panels}
    grid = np.arange(-max_shift_deg, max_shift_deg + 1e-9, step_deg)

    def g_all():
        out = np.empty_like(qlab)
        for p in panels:
            m = pid == p
            out[m] = _g_1d(qlab[m], om0[m], shifts[p])
        return out

    g = g_all()
    if UB0 is None:
        from .pipeline import _random_rotation_search
        _n, UB = _random_rotation_search(B0, g, n_search, np.random.default_rng(seed), max(tol, 0.15))
    else:
        UB = np.asarray(UB0, float)
    UB = _fit_rotation(B0, g, max(tol, 0.15), UB)
    n_before, rms_before = _stats(UB, g, tol)
    per_panel_before = _per_panel(UB, g, pid, panels, tol)

    for _ in range(n_iter):
        for p in panels:
            m = pid == p
            if m.sum() < 3:
                continue
            # all candidate shifts for this panel in ONE batched geometry call
            q_rep = np.tile(qlab[m], (len(grid), 1))
            om_rep = (om0[m][None, :] + grid[:, None]).ravel()
            from .geometry_adapter import qlab_to_sample
            gg = (qlab_to_sample(q_rep, om_rep) / TWO_PI).reshape(len(grid), m.sum(), 3)
            best, best_s = None, 0.0
            for k, s in enumerate(grid):
                sc = _score(UB, gg[k], tol)
                if best is None or sc > best:
                    best, best_s = sc, float(s)
            shifts[p] = best_s
        g = g_all()
        UB = _fit_rotation(B0, g, tol, UB)

    counts = {p: int((pid == p).sum()) for p in panels}
    ref = max(panels, key=lambda p: counts[p])
    rel = {p: shifts[p] - shifts[ref] for p in panels}
    shifts = {p: rel[p] for p in panels}            # gauge fix: reference panel at 0
    g = g_all()
    UB = _fit_rotation(B0, g, tol, UB)
    n_after, rms_after = _stats(UB, g, tol)
    return {"offsets": {p: round(float(v), 3) for p, v in rel.items()}, "reference_panel": int(ref),
            "UB": UB, "tol": tol, "n_spots": int(len(g)),
            "n_matched_before": n_before, "n_matched_after": n_after,
            "rms_before": rms_before, "rms_after": rms_after,
            "per_panel": _per_panel(UB, g, pid, panels, tol, before=per_panel_before)}


def _stats(UB, g, tol):
    frac, h = fractional_misfit(UB, g * TWO_PI)
    ok = frac < tol
    if not ok.any():
        return 0, float("nan")
    d = g[ok] - (UB @ h[ok].T).T
    return int(ok.sum()), float(np.sqrt((d ** 2).sum(1).mean()))


def _per_panel(UB, g, pid, panels, tol, before=None):
    frac, h = fractional_misfit(UB, g * TWO_PI)
    rows = []
    for p in panels:
        m = pid == p
        ok = m & (frac < tol)
        d = g[ok] - (UB @ h[ok].T).T if ok.any() else np.zeros((0, 3))
        rows.append({"panel": int(p), "n_spots": int(m.sum()), "n_matched": int(ok.sum()),
                     "rms": float(np.sqrt((d ** 2).sum(1).mean())) if len(d) else float("nan")})
    if before is not None:
        for r, b in zip(rows, before):
            r["n_matched_before"], r["rms_before"] = b["n_matched"], b["rms"]
    return rows


def apply_omega_offsets(qlab, omega_deg, panel_id, offsets: dict, wedge_deg: float = 0.0) -> tuple:
    """New ``(omega_deg, qsample_2pi)`` for the spots after shifting each panel's omega."""
    from .geometry_adapter import qlab_to_sample
    qlab = np.asarray(qlab, float)
    pid = np.asarray(panel_id)
    om = np.asarray(omega_deg, float).copy()
    qs = np.empty_like(qlab)
    for p in sorted(int(x) for x in set(pid)):
        m = pid == p
        om[m] = om[m] + float(offsets.get(p, offsets.get(str(p), 0.0)))
        qs[m] = qlab_to_sample(qlab[m], om[m], wedge_deg)
    return om, qs


# ═════════════════════════════════════════════════════════════════════════════
#  Hierarchical omega offsets: groups of panels first, then a gated per-panel test
# ═════════════════════════════════════════════════════════════════════════════
#
# Each acquisition run (or, failing that, each side of the beam) can carry its own omega offset:
# the readback-to-exposure delay and the omega zero are constant within a run but not between runs
# (3-ID-C Oct 2026: inboard run -0.6 deg from the outboard run; panels inside a run agree to
# < 0.06 deg). So the offset is fitted per GROUP first (all panels of a group move together),
# against one or more crystal orientations (UBs, several grains allowed). Per-panel offsets are then
# only TESTED: a panel gets its own offset only when it is significant (|d| > n_sigma * sigma and
# > min_abs_deg, by default half an omega step) AND it improves the fit of held-out spots in both
# halves of a two-fold split. Extra free offsets can otherwise rescue a wrong lattice or chase noise.
#
# Matching: a spot belongs to the UB with the smallest fractional misfit; it counts as matched when
# that misfit is < ``tol`` AND its angular misfit |g - UB h| / |g| is < ``ang_tol_deg``. The angular
# gate is what makes a sub-degree offset visible for small cells (fractional misfit of a 0.6 deg
# rotation is only ~0.01 * |hkl|). Residuals are in 1/d units (1/Angstrom).

def _polar_B(UB):
    """Symmetric (orientation-free) factor S of UB = R @ S (polar decomposition)."""
    U, s, Vt = np.linalg.svd(np.asarray(UB, float))
    return Vt.T @ np.diag(s) @ Vt


def _match_multi(UBs, g, tol, ang_tol_deg):
    """Best UB per spot. Returns (ok mask, best UB index, hkl (N,3), residual vector (N,3))."""
    g = np.asarray(g, float)
    best_f = np.full(len(g), np.inf)
    best_k = np.zeros(len(g), int)
    best_h = np.zeros_like(g)
    for k, UB in enumerate(UBs):
        f, h = fractional_misfit(UB, g * TWO_PI)
        better = f < best_f
        best_f[better], best_k[better], best_h[better] = f[better], k, h[better]
    pred = np.zeros_like(g)
    for k, UB in enumerate(UBs):
        m = best_k == k
        pred[m] = (np.asarray(UB, float) @ best_h[m].T).T
    r = g - pred
    gn = np.linalg.norm(g, axis=1)
    ang = np.degrees(np.linalg.norm(r, axis=1) / np.maximum(gn, 1e-12))
    ok = (best_f < tol) & (ang < ang_tol_deg) & (np.abs(best_h).sum(axis=1) > 0)
    return ok, best_k, best_h, r


def _refit_rotations(UBs, g, tol, ang_tol_deg, min_spots=3):
    """Rotation-only refit of every UB (cell shape kept) on the spots it owns."""
    ok, k_best, _h, _r = _match_multi(UBs, g, tol, ang_tol_deg)
    out = []
    for k, UB in enumerate(UBs):
        m = ok & (k_best == k)
        out.append(_fit_rotation(_polar_B(UB), g[m], tol, np.asarray(UB, float))
                   if m.sum() >= min_spots else np.asarray(UB, float))
    return out


def _g_shift(qlab, om, shift, wedge_deg):
    from .geometry_adapter import qlab_to_sample
    return qlab_to_sample(qlab, np.asarray(om, float) + shift, wedge_deg) / TWO_PI


def _scan_shifts(qlab, om, UBs, grid, wedge_deg, tol, ang_tol_deg):
    """Matched count and matched SSE for every trial shift in ``grid`` (one batched geometry call)."""
    from .geometry_adapter import qlab_to_sample
    n = len(qlab)
    q_rep = np.tile(qlab, (len(grid), 1))
    om_rep = (np.asarray(om, float)[None, :] + np.asarray(grid)[:, None]).ravel()
    gg = (qlab_to_sample(q_rep, om_rep, wedge_deg) / TWO_PI).reshape(len(grid), n, 3)
    counts = np.zeros(len(grid), int)
    sse = np.zeros(len(grid))
    for i in range(len(grid)):
        ok, _k, _h, r = _match_multi(UBs, gg[i], tol, ang_tol_deg)
        counts[i] = int(ok.sum())
        sse[i] = float((r[ok] ** 2).sum())
    return counts, sse


def _sse_fixed(qlab, om, shift, UBs, k_best, hkl, wedge_deg):
    g = _g_shift(qlab, om, shift, wedge_deg)
    pred = np.zeros_like(g)
    for k, UB in enumerate(UBs):
        m = k_best == k
        pred[m] = (np.asarray(UB, float) @ hkl[m].T).T
    return float(((g - pred) ** 2).sum())


def _refine_shift(qlab, om, UBs, s0, wedge_deg, tol, ang_tol_deg, h, max_step=None):
    """Least-squares shift near ``s0`` with the matched set and hkl held fixed at ``s0``.

    SSE(s) is sampled at s0 + k*h (k = -4..4) and fitted with a parabola a + c (s - s*)^2;
    sigma = sqrt(s2 / c) with s2 = SSE_min / (3 n - 1) (3 residual components per spot, 1 parameter).
    Returns (s*, sigma, n_matched, rms residual 1/A, matched mask)."""
    g0 = _g_shift(qlab, om, s0, wedge_deg)
    ok, k_best, hkl, _r = _match_multi(UBs, g0, tol, ang_tol_deg)
    n = int(ok.sum())
    if n < 2:
        return float(s0), float("nan"), n, float("nan"), ok
    q, o, kb, hk = qlab[ok], np.asarray(om)[ok], k_best[ok], hkl[ok]
    xs = s0 + h * np.arange(-4, 5)
    ys = np.array([_sse_fixed(q, o, s, UBs, kb, hk, wedge_deg) for s in xs])
    c2, c1, c0 = np.polyfit(xs - s0, ys, 2)
    if c2 <= 0:
        s_best = float(xs[int(np.argmin(ys))])
        return s_best, float("nan"), n, float(np.sqrt(ys.min() / n)), ok
    lim = 4 * h if max_step is None else float(max_step)
    d = float(np.clip(-c1 / (2 * c2), -lim, lim))
    s_best = float(s0 + d)
    sse_min = _sse_fixed(q, o, s_best, UBs, kb, hk, wedge_deg)
    s2 = sse_min / max(3 * n - 1, 1)
    return s_best, float(np.sqrt(s2 / c2)), n, float(np.sqrt(sse_min / n)), ok


def _peak_contrast(counts):
    """(peak - median) / robust spread of the matched-count curve: how clearly the best shift stands
    out from the chance level of the other trial shifts."""
    c = np.asarray(counts, float)
    med = float(np.median(c))
    mad = float(np.median(np.abs(c - med))) * 1.4826
    return float((c.max() - med) / max(mad, 1.0))


def fit_group_offsets(qlab, omega_deg, panel_id, groups: dict, UBs, *, wedge_deg: float = 0.0,
                      ref_group=None, tol: float = 0.15, ang_tol_deg: float = 0.25,
                      max_shift_deg: float = 2.0, grid_step_deg: float = 0.02, n_iter: int = 2,
                      min_spots: int = 5) -> dict:
    """One omega offset per GROUP of panels (all panels of a group shifted together).

    ``groups``: {panel_id: group name}. ``UBs``: list of 1/d UB matrices (one per crystal/grain;
    typically indexed on the reference group). Gauge: the reference group (default: the group the
    UBs already match best, i.e. the one they were indexed on) is held at 0, because a common shift of every panel is a crystal rotation about the omega axis.
    Each other group: grid search over +-``max_shift_deg`` (matched count, then SSE), then a
    least-squares refinement with a sigma (:func:`_refine_shift`); the UBs are re-fitted (rotation
    only) on all spots after each sweep. Returns ``offsets`` {group: deg}, ``sigma`` {group: deg},
    ``panel_offsets`` {panel: deg}, per-group rows (spots, matched before/after, rms, peak contrast)
    and the final ``UBs``."""
    qlab = np.asarray(qlab, float)
    om0 = np.asarray(omega_deg, float)
    pid = np.asarray(panel_id)
    gname = np.array([str(groups[int(p)]) for p in pid])
    names = sorted(set(gname))
    counts = {g: int((gname == g).sum()) for g in names}
    UBs = [np.asarray(U, float) for U in UBs]
    if ref_group is None:
        # the gauge must be the frame the UBs live in: the group they already match best
        ok_r, *_ = _match_multi(UBs, _g_shift(qlab, om0, 0.0, wedge_deg), tol, ang_tol_deg)
        ref = max(names, key=lambda g: (ok_r[gname == g].mean(), counts[g]))
    else:
        ref = str(ref_group)
    shifts = {g: 0.0 for g in names}
    sigma = {g: 0.0 for g in names}
    grid = np.arange(-max_shift_deg, max_shift_deg + 1e-9, grid_step_deg)

    def g_all():
        out = np.empty_like(qlab)
        for g in names:
            m = gname == g
            out[m] = _g_shift(qlab[m], om0[m], shifts[g], wedge_deg)
        return out

    ok0, *_ = _match_multi(UBs, g_all(), tol, ang_tol_deg)
    before = {g: int((ok0 & (gname == g)).sum()) for g in names}
    contrast, rms, n_match = {ref: float("nan")}, {}, {}
    for _ in range(max(n_iter, 1)):
        for g in names:
            if g == ref:
                continue
            m = gname == g
            if m.sum() < min_spots:
                continue
            cnt, sse = _scan_shifts(qlab[m], om0[m], UBs, grid, wedge_deg, tol, ang_tol_deg)
            best = np.flatnonzero(cnt == cnt.max())
            s0 = float(grid[best[np.argmin(sse[best] / np.maximum(cnt[best], 1))]])
            s, sg, n, r, _ok = _refine_shift(qlab[m], om0[m], UBs, s0, wedge_deg, tol, ang_tol_deg,
                                             grid_step_deg / 2)
            shifts[g], sigma[g], contrast[g] = s, sg, _peak_contrast(cnt)
        UBs = _refit_rotations(UBs, g_all(), tol, ang_tol_deg)
    gfin = g_all()
    ok1, _k, _h, r1 = _match_multi(UBs, gfin, tol, ang_tol_deg)
    rows = []
    for g in names:
        m = gname == g
        mm = ok1 & m
        rms[g] = float(np.sqrt((r1[mm] ** 2).sum(1).mean())) if mm.any() else float("nan")
        n_match[g] = int(mm.sum())
        rows.append({"group": g, "panels": sorted(int(p) for p in set(pid[m])), "n_spots": counts[g],
                     "offset_deg": round(float(shifts[g]), 4),
                     "sigma_deg": None if not np.isfinite(sigma[g]) else round(float(sigma[g]), 4),
                     "n_matched_before": before[g], "n_matched_after": n_match[g],
                     "rms_after": rms[g], "peak_contrast": contrast.get(g, float("nan")),
                     "reference": g == ref})
    panel_offsets = {int(p): float(shifts[str(groups[int(p)])]) for p in set(pid)}
    return {"offsets": {g: float(shifts[g]) for g in names}, "sigma": sigma, "reference_group": ref,
            "panel_offsets": panel_offsets, "groups": rows, "UBs": UBs,
            "n_matched_before": int(ok0.sum()), "n_matched_after": int(ok1.sum()),
            "tol": tol, "ang_tol_deg": ang_tol_deg}


def screen_panel_offsets(qlab, omega_deg, panel_id, groups: dict, group_offsets: dict, UBs, *,
                       wedge_deg: float = 0.0, ref_group=None, tol: float = 0.15,
                       ang_tol_deg: float = 0.25, max_shift_deg: float = 0.5,
                       grid_step_deg: float = 0.01, min_spots: int = 10, n_sigma: float = 3.0,
                       min_abs_deg=0.05) -> dict:
    """Gated per-panel omega offsets on top of the group offsets.

    For each panel: fit d (relative to its group's offset) like the group fit, then a two-fold
    split of its matched spots (alternate spots): d fitted on one half must lower the SSE of the
    other half, both ways round. The d of the reference group's panels are averaged (weighted by
    matched spots) and removed from every panel first (gauge). A panel is ACCEPTED only when it has
    >= ``min_spots`` matched spots, |d| >= ``n_sigma`` * sigma, |d| >= ``min_abs_deg`` (a number,
    or {panel: deg}, e.g. half that panel's omega step) and the split test passes.

    Returns ``panels`` (one row per panel: d, sigma, n_matched, split SSE, accepted, reason),
    ``accepted`` {panel: d} and ``panel_offsets`` {panel: group offset + accepted d}."""
    qlab = np.asarray(qlab, float)
    om0 = np.asarray(omega_deg, float)
    pid = np.asarray(panel_id)
    panels = sorted(int(p) for p in set(pid))
    base = {p: float(group_offsets.get(str(groups[p]), group_offsets.get(groups[p], 0.0))) for p in panels}
    om_b = om0 + np.array([base[int(p)] for p in pid])
    grid = np.arange(-max_shift_deg, max_shift_deg + 1e-9, grid_step_deg)
    gnames = {p: str(groups[p]) for p in panels}
    if ref_group is None:
        cnt_g = {}
        for p in panels:
            cnt_g[gnames[p]] = cnt_g.get(gnames[p], 0) + int((pid == p).sum())
        ref_group = max(cnt_g, key=cnt_g.get)
    rows = {}
    for p in panels:
        m = pid == p
        row = {"panel": p, "group": gnames[p], "n_spots": int(m.sum()), "d_deg": 0.0, "sigma_deg": None,
               "n_matched": 0, "accepted": False, "reason": ""}
        rows[p] = row
        if m.sum() < 3:
            row["reason"] = "too few spots"
            continue
        q, o = qlab[m], om_b[m]
        cnt, _sse = _scan_shifts(q, o, UBs, grid, wedge_deg, tol, ang_tol_deg)
        # LOCAL fit from the group offset (d = 0): refine -> re-match -> refine. A global grid
        # maximum is not used: for small cells a different hkl assignment can win the count at a
        # spurious shift. The angular gate is widened by max_shift so a real panel offset up to
        # max_shift still keeps its spots matched at d = 0.
        gate = ang_tol_deg + max_shift_deg
        d, sg, n, r, ok = 0.0, float("nan"), 0, float("nan"), np.zeros(int(m.sum()), bool)
        for _ in range(8):
            d_new, sg, n, r, ok = _refine_shift(q, o, UBs, d, wedge_deg, tol, gate, grid_step_deg / 2,
                                                max_step=max_shift_deg)
            d_new = float(np.clip(d_new, -max_shift_deg, max_shift_deg))
            done = abs(d_new - d) < 1e-4
            d = d_new
            if done:
                break
        row.update({"d_deg": d, "sigma_deg": sg if np.isfinite(sg) else None, "n_matched": n,
                    "rms": r, "peak_contrast": _peak_contrast(cnt)})
        # two-fold split on the matched spots (set and hkl fixed at the panel's own best shift)
        idx = np.flatnonzero(ok)
        if idx.size >= 4:
            g0 = _g_shift(q, o, d, wedge_deg)
            _ok, kb, hk, _r = _match_multi(UBs, g0, tol, gate)
            folds = (idx[0::2], idx[1::2])
            gains = []
            for a, b in (folds, folds[::-1]):
                xs = d + (grid_step_deg / 2) * np.arange(-4, 5)
                ys = [_sse_fixed(q[a], o[a], s, UBs, kb[a], hk[a], wedge_deg) for s in xs]
                da = float(xs[int(np.argmin(ys))])
                gains.append(_sse_fixed(q[b], o[b], 0.0, UBs, kb[b], hk[b], wedge_deg)
                             - _sse_fixed(q[b], o[b], da, UBs, kb[b], hk[b], wedge_deg))
            row["split_sse_gain"] = [float(x) for x in gains]
    ref_rows = [r for r in rows.values() if r["group"] == str(ref_group) and r["n_matched"] > 0]
    wsum = sum(r["n_matched"] for r in ref_rows)
    gauge = sum(r["d_deg"] * r["n_matched"] for r in ref_rows) / wsum if wsum else 0.0
    accepted = {}
    for p, row in rows.items():
        if row["reason"]:
            continue
        d = row["d_deg"] - gauge
        row["d_deg"] = round(float(d), 4)
        lim = float(min_abs_deg.get(p, 0.05)) if isinstance(min_abs_deg, dict) else float(min_abs_deg or 0.0)
        sg = row["sigma_deg"]
        why = []
        if row["n_matched"] < min_spots:
            why.append(f"{row['n_matched']} matched < {min_spots}")
        if sg is None or abs(d) < n_sigma * sg:
            why.append(f"|d| < {n_sigma:g} sigma")
        if abs(d) < lim:
            why.append(f"|d| < {lim:g} deg")
        gains = row.get("split_sse_gain")
        if not gains or min(gains) <= 0:
            why.append("held-out halves not improved")
        row["accepted"] = not why
        row["reason"] = "accepted" if not why else "; ".join(why)
        if not why:
            accepted[p] = float(d)
    return {"panels": [rows[p] for p in panels], "accepted": accepted, "gauge_deg": float(gauge),
            "reference_group": str(ref_group),
            "panel_offsets": {p: base[p] + accepted.get(p, 0.0) for p in panels},
            "settings": {"n_sigma": n_sigma, "min_abs_deg": min_abs_deg, "min_spots": min_spots,
                         "max_shift_deg": max_shift_deg, "grid_step_deg": grid_step_deg,
                         "tol": tol, "ang_tol_deg": ang_tol_deg}}


def align_omega_offsets(qlab, omega_deg, panel_id, groups: dict, UBs, *, wedge_deg: float = 0.0,
                        ref_group=None, group_kw: Optional[dict] = None,
                        panel_kw: Optional[dict] = None, screen_panels: bool = True,
                        max_rounds: int = 4) -> dict:
    """Group offsets, then the gated per-panel screen, made robust to a single odd panel.

    A panel with a genuine offset of its own pulls its group's offset, which then makes its
    neighbours look offset too. So: fit groups -> screen panels -> if any panel is accepted, take the
    MOST significant one (|d| / sigma) out of the group fit, refit the groups and screen again;
    repeat while new panels are accepted (a group always keeps at least one panel). The final
    accepted set is the screen against the final group offsets.

    Returns ``{"group": fit_group_offsets(...), "panel": screen_panel_offsets(...) or None,
    "panel_offsets": {panel: total offset}, "excluded_from_group_fit": [panels], "UBs"}``."""
    group_kw = dict(group_kw or {})
    panel_kw = dict(panel_kw or {})
    qlab = np.asarray(qlab, float)
    om0 = np.asarray(omega_deg, float)
    pid = np.asarray(panel_id)
    excluded: list = []
    gres = scr = None
    for _round in range(max(max_rounds, 1)):
        keep = ~np.isin(pid, excluded)
        gres = fit_group_offsets(qlab[keep], om0[keep], pid[keep], groups, UBs, wedge_deg=wedge_deg,
                                 ref_group=ref_group, **group_kw)
        ref_group = gres["reference_group"]
        if not screen_panels:
            break
        scr = screen_panel_offsets(qlab, om0, pid, groups, gres["offsets"], gres["UBs"],
                                   wedge_deg=wedge_deg, ref_group=ref_group, **panel_kw)
        cand = [r for r in scr["panels"] if r["accepted"] and r["panel"] not in excluded]
        if not cand:
            break
        worst = max(cand, key=lambda r: abs(r["d_deg"]) / max(r["sigma_deg"] or 1e-9, 1e-9))
        g = str(groups[worst["panel"]])
        left = [p for p in set(int(x) for x in pid[keep]) if str(groups[p]) == g and p != worst["panel"]]
        if not left:
            break
        excluded.append(int(worst["panel"]))
    if scr is not None:
        panel_offsets = dict(scr["panel_offsets"])
    else:
        panel_offsets = {int(p): float(gres["offsets"].get(str(groups[int(p)]), 0.0)) for p in set(pid)}
    return {"group": gres, "panel": scr, "panel_offsets": panel_offsets,
            "excluded_from_group_fit": excluded, "UBs": gres["UBs"]}
