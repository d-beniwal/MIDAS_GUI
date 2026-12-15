"""Recover Bragg spots the automatic ingest missed, by a targeted search where a solved lattice
predicts them.

Ingest finds spots blind: it removes a polar background and keeps 3-D blobs above a count
threshold, with a minimum volume and a minimum omega extent. Real but weak, single-frame or
compact reflections fall through those cuts, and a blob can be found but left unclaimed by the
indexing tolerance. Once a domain's lattice and orientation are known, every reflection's crossing
(frame, row, col) on every panel is predicted, so the raw frames can be looked at exactly there.

For each panel and each domain (:func:`recover_panel`):

1. Predict every allowed reflection crossing inside the omega window and on the detector
   (``midas_sx.predict.predicted_crossings``, the panel's geometry and omega line).
2. Match predictions to the ingest blobs (max-norm in pixels, frames scaled to pixels):
   ``found`` (claimed by this domain), ``found_other`` (claimed by another domain: an overlap),
   ``found_unclaimed`` (a blob nobody claimed -- an indexing-tolerance loss, not an ingest loss).
3. Unmatched predictions: ``masked`` / ``edge`` when the integration box or its background shell
   touches the mask or leaves the window, otherwise SEARCH: a box sum (box = the panel's
   midas-sx support at that Lorentz factor) is evaluated at every offset within
   ``search_px`` / ``search_frames`` of the prediction, the best offset is integrated with
   ``midas_sx.integrate.integrate_box`` (shell background, honest Poisson sigma), and its
   intensity-weighted centroid is taken.
4. The best-of-window I/sigma is biased upward (look-elsewhere): the same search is run at DECOY
   positions -- every prediction shifted by ``decoy_shift_frames`` in omega, kept only where no
   blob or prediction is near -- and the threshold is the smallest I/sigma at which the decoys
   would be "recovered" (same rule, edge test included) at no more than ``false_alarm`` of the
   decoy searches; never below ``sigma_threshold``. A panel with fewer than ``min_decoys`` decoys
   uses the decoys of every panel (:func:`classify`). ``recovered`` = I/sigma >= threshold and the
   best offset is not on the window edge; ``neighbour`` = above threshold but on the edge (the
   signal is a neighbouring spot, not this reflection); ``weak`` = I/sigma at the predicted
   position >= ``weak_sigma``; ``absent`` otherwise.
5. Why ingest missed a recovered spot (``miss_reason``): the background-subtracted peak below the
   blob threshold, signal in fewer frames than ``min_frames``, or fewer voxels than ``min_vol``.

The recovered spots come back in the spot-table schema (raw and calibration pixel coordinates,
window ``frame``, ``omega_deg``, ``qlab_*``, ``qsample_*``) so they can be appended to the spot
table, re-fitted into their domain and passed to the integration stage.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, asdict
from typing import Dict, Optional, Sequence

import numpy as np
import pandas as pd

__all__ = ["RecoverConfig", "recover_panel", "calibrate_threshold", "classify", "summarize", "refit_with_recovered"]

STATUSES = ("found", "found_other", "found_unclaimed", "recovered", "neighbour", "weak", "absent", "masked", "edge")


@dataclass
class RecoverConfig:
    match_px: float = 4.0            # a blob within this many px (and match_frames) is the prediction's blob
    match_frames: float = 3.0
    search_px: int = 4               # search window half-width around the prediction
    search_frames: int = 3
    peak_kernel_frames: int = 0      # peak-location kernel half-widths (0 frames = one frame, 1 px = 3 x 3)
    peak_kernel_px: int = 1
    sigma_threshold: float = 5.0     # minimum I/sigma for "recovered" (raised by the decoy calibration)
    false_alarm: float = 0.01        # decoy false-alarm rate the threshold must not exceed
    weak_sigma: float = 2.0          # I/sigma AT the prediction for "weak"
    decoy_shift_frames: Sequence[int] = (-60, -40, -25, 25, 40, 60)   # decoys: predictions moved this many frames
    min_decoys: int = 100            # fewer on a panel: the threshold comes from the decoys of every panel
    decoy_clear_px: float = 15.0     # decoy rejected if a blob/prediction lies within this (and clear_frames)
    decoy_clear_frames: float = 8.0
    d_min: Optional[float] = None    # reflection pool; default: the detector corner
    blob_threshold: float = 15.0     # ingest cuts, for miss_reason
    blob_min_vol: int = 6
    blob_min_frames: int = 2
    max_targets: Optional[int] = None


def _box_sums(sub: np.ndarray, kf: int, kp: int) -> np.ndarray:
    """Sum of ``sub`` over a (2kf+1, 2kp+1, 2kp+1) kernel centred at every voxel (edges: 'nearest')."""
    from scipy.ndimage import uniform_filter
    size = (2 * kf + 1, 2 * kp + 1, 2 * kp + 1)
    return uniform_filter(sub.astype(np.float64), size=size, mode="nearest") * float(np.prod(size))


def _search(stack, mask, centre, half, cfg: RecoverConfig, shell):
    """Best box within the search window around ``centre`` (frame, row, col). Returns a dict or None."""
    from midas_sx.integrate import integrate_box
    nf, nr, nc = stack.shape
    hf, hp = half
    sf, sp = int(cfg.search_frames), int(cfg.search_px)
    cf, cr, cc = (int(np.rint(v)) for v in centre)
    f0, f1 = cf - sf, cf + sf + 1
    r0, r1 = cr - sp, cr + sp + 1
    c0, c1 = cc - sp, cc + sp + 1
    # the sub-volume must hold every candidate box plus its shell
    F0, F1 = f0 - hf - shell[0], f1 + hf + shell[0]
    R0, R1 = r0 - hp - shell[1], r1 + hp + shell[1]
    C0, C1 = c0 - hp - shell[1], c1 + hp + shell[1]
    if F0 < 0 or R0 < 0 or C0 < 0 or F1 > nf or R1 > nr or C1 > nc:
        return None
    sub = stack[F0:F1, R0:R1, C0:C1]
    bad = mask[R0:R1, C0:C1]
    if bad.any():
        sub = np.where(bad[None], np.median(sub[:, ~bad]) if (~bad).any() else 0.0, sub)
    # locate the peak with a SMALL kernel (one frame, 3 x 3 px): the integration box is often wider
    # than the search window, and a box sum is flat for every centre that holds the whole spot (the
    # argmax would then land anywhere, typically on the window edge)
    sums = _box_sums(sub, int(cfg.peak_kernel_frames), int(cfg.peak_kernel_px))
    # candidate centres in sub-volume coordinates
    of, orr, oc = f0 - F0, r0 - R0, c0 - C0
    cand = sums[of:of + (f1 - f0), orr:orr + (r1 - r0), oc:oc + (c1 - c0)]
    k = np.unravel_index(int(np.argmax(cand)), cand.shape)
    best = (f0 + k[0], r0 + k[1], c0 + k[2])
    on_edge = (k[0] in (0, cand.shape[0] - 1)) or (k[1] in (0, cand.shape[1] - 1)) or (k[2] in (0, cand.shape[2] - 1))
    res_best = integrate_box(stack, best, half, mask=mask, shell=shell)
    res_pred = integrate_box(stack, (cf, cr, cc), half, mask=mask, shell=shell)
    # intensity-weighted centroid of the background-subtracted box at the best offset
    bf0, br0, bc0 = best[0] - hf, best[1] - hp, best[2] - hp
    box = stack[bf0:best[0] + hf + 1, br0:best[1] + hp + 1, bc0:best[2] + hp + 1].astype(np.float64)
    w = np.clip(box - (res_best.background if np.isfinite(res_best.background) else 0.0), 0.0, None)
    if mask is not None:
        w = w * (~mask[br0:best[1] + hp + 1, bc0:best[2] + hp + 1])[None]
    if w.sum() > 0:
        ff, rr, cc_ = np.indices(w.shape)
        cen = (float((ff * w).sum() / w.sum()) + bf0, float((rr * w).sum() / w.sum()) + br0,
               float((cc_ * w).sum() / w.sum()) + bc0)
    else:
        cen = tuple(float(v) for v in best)
    # ingest-style features: background-subtracted peak, frames and voxels above the blob threshold
    above = (box - res_best.background) >= cfg.blob_threshold if np.isfinite(res_best.background) else np.zeros(box.shape, bool)
    return {
        "best": best, "on_edge": bool(on_edge), "centroid": cen,
        "I": res_best.intensity, "sigI": res_best.sigma, "bg": res_best.background,
        "isig": res_best.intensity / res_best.sigma if res_best.ok and res_best.sigma > 0 else np.nan,
        "I_pred": res_pred.intensity, "sigI_pred": res_pred.sigma,
        "isig_pred": res_pred.intensity / res_pred.sigma if res_pred.ok and res_pred.sigma > 0 else np.nan,
        "peak_above_bg": float(box.max() - res_best.background) if np.isfinite(res_best.background) else np.nan,
        "n_frames_above": int(above.any(axis=(1, 2)).sum()), "n_vox_above": int(above.sum()),
        "ok": bool(res_best.ok and res_pred.ok),
    }


def _obstructed(stack_shape, mask, centre, half, shell):
    """'masked' / 'edge' / None for a box (plus shell) around ``centre``."""
    nf, nr, nc = stack_shape
    hf, hp = half
    cf, cr, cc = (int(np.rint(v)) for v in centre)
    if cf - hf - shell[0] < 0 or cf + hf + shell[0] >= nf:
        return "edge"
    if cr - hp - shell[1] < 0 or cr + hp + shell[1] >= nr or cc - hp - shell[1] < 0 or cc + hp + shell[1] >= nc:
        return "edge"
    if mask is not None and mask[cr - hp:cr + hp + 1, cc - hp:cc + hp + 1].any():
        return "masked"
    return None


def _lorentz(rows, cols, geom):
    from midas_hkls import corrections as C
    from midas_sx.geometry import spot_directions
    s, _tth, _ = spot_directions(np.asarray(rows, float), np.asarray(cols, float), geom)
    L = C.rotation_lorentz(s, min_abs=1e-3)
    return np.where(np.isfinite(L), L, np.nan)


def recover_panel(stack: np.ndarray, mask: np.ndarray, geom, scan, lattice, space_group,
                  domains: Dict[str, np.ndarray], blobs: pd.DataFrame, profile, *,
                  cfg: Optional[RecoverConfig] = None, panel_id: int = 0) -> dict:
    """Targeted spot search on ONE panel for every domain.

    ``stack``/``mask``: calibration-frame window stack and mask (:func:`sx_bridge.load_panel_stack`).
    ``domains``: {label: U} (midas-sx U for ``lattice``). ``blobs``: this panel's ingest spots in
    the CALIBRATION frame with columns ``frame, row, col`` and ``domain`` (label of the claiming
    domain, '' when unclaimed) and ``spot_id``. ``profile``: ``midas_sx.integrate.ProfileModel``.

    Returns ``{"predictions": DataFrame (one row per predicted crossing; searched ones carry status
    "searched" until :func:`classify`), "decoys": DataFrame}``.
    """
    from scipy.spatial import cKDTree
    from midas_sx.predict import enumerate_hkl, predicted_crossings
    from .sx_bridge import corner_d_min
    cfg = cfg or RecoverConfig()
    d_min = cfg.d_min or corner_d_min(geom)
    hkl_pool = enumerate_hkl(lattice, d_min, space_group)
    shell = (int(profile.shell_frames), int(profile.shell_px))
    fs = cfg.match_px / cfg.match_frames
    rows = []
    for label, U in domains.items():
        pc = predicted_crossings(np.asarray(U, float), lattice, hkl_pool, geom, scan, margin_px=1.0)
        if len(pc):
            pc = pc.assign(domain=label)
            rows.append(pc)
    if not rows:
        return {"predictions": pd.DataFrame(), "decoys": pd.DataFrame()}
    P = pd.concat(rows, ignore_index=True)
    P["panel_id"] = panel_id
    P["L"] = _lorentz(P.row, P.col, geom)
    # ── match to blobs ──
    B = blobs.reset_index(drop=True)
    pos_b = np.c_[B.frame.to_numpy(float) * fs, B.row.to_numpy(float), B.col.to_numpy(float)] if len(B) else np.zeros((0, 3))
    pos_p = np.c_[P.frame.to_numpy(float) * fs, P.row.to_numpy(float), P.col.to_numpy(float)]
    if len(B):
        dist, j = cKDTree(pos_b).query(pos_p, p=np.inf, distance_upper_bound=cfg.match_px)
    else:
        dist, j = np.full(len(P), np.inf), np.zeros(len(P), int)
    hit = np.isfinite(dist)
    P["blob_dist"] = np.where(hit, dist, np.nan)
    P["spot_id"] = np.where(hit, B.spot_id.to_numpy()[np.minimum(j, max(len(B) - 1, 0))] if len(B) else -1, -1)
    claim = np.where(hit, B.domain.to_numpy()[np.minimum(j, max(len(B) - 1, 0))] if len(B) else "", "")
    status = np.full(len(P), "", dtype=object)
    status[hit & (claim == P.domain.to_numpy())] = "found"
    status[hit & (claim != P.domain.to_numpy()) & (claim != "")] = "found_other"
    status[hit & (claim == "")] = "found_unclaimed"
    # ── obstructed / search ──
    out_cols = ("I", "sigI", "isig", "bg", "I_pred", "sigI_pred", "isig_pred", "peak_above_bg",
                "n_frames_above", "n_vox_above", "frame_c", "row_c", "col_c", "d_frame", "d_row", "d_col",
                "on_edge", "hf", "hp")
    extra = {c: np.full(len(P), np.nan) for c in out_cols}
    extra["on_edge"] = np.zeros(len(P), bool)
    todo = np.flatnonzero(~hit)
    if cfg.max_targets is not None:
        todo = todo[:int(cfg.max_targets)]
    for i in todo:
        L = P.L.iat[i]
        if not np.isfinite(L):
            status[i] = "edge"
            continue
        half = profile.half_widths(L)
        centre = (P.frame.iat[i], P.row.iat[i], P.col.iat[i])
        ob = _obstructed(stack.shape, mask, centre, half, shell)
        if ob is not None:
            status[i] = ob
            continue
        r = _search(stack, mask, centre, half, cfg, shell)
        if r is None or not r["ok"]:
            status[i] = "edge"
            continue
        status[i] = "searched"
        for c in ("I", "sigI", "isig", "bg", "I_pred", "sigI_pred", "isig_pred", "peak_above_bg",
                  "n_frames_above", "n_vox_above", "on_edge"):
            extra[c][i] = r[c]
        extra["frame_c"][i], extra["row_c"][i], extra["col_c"][i] = r["centroid"]
        extra["d_frame"][i], extra["d_row"][i], extra["d_col"][i] = (r["best"][0] - centre[0], r["best"][1] - centre[1],
                                                                     r["best"][2] - centre[2])
        extra["hf"][i], extra["hp"][i] = half
    for c, v in extra.items():
        P[c] = v
    # ── decoys: the same search, shifted in omega, away from every blob and prediction ──
    clear = np.r_[pos_b, pos_p] if len(pos_b) else pos_p
    clr_fs = cfg.decoy_clear_px / cfg.decoy_clear_frames
    clear_s = np.c_[clear[:, 0] / fs * clr_fs, clear[:, 1], clear[:, 2]]
    tree = cKDTree(clear_s)
    dec = []
    seeds = np.flatnonzero(np.isfinite(P.L.to_numpy(float)))
    for shift in cfg.decoy_shift_frames:
        for i in seeds:
            c = (P.frame.iat[i] + shift, P.row.iat[i], P.col.iat[i])
            if tree.query([c[0] * clr_fs, c[1], c[2]], p=np.inf, distance_upper_bound=cfg.decoy_clear_px)[0] < np.inf:
                continue
            half = profile.half_widths(P.L.iat[i])
            if _obstructed(stack.shape, mask, c, half, shell) is not None:
                continue
            r = _search(stack, mask, c, half, cfg, shell)
            if r is None or not r["ok"]:
                continue
            dec.append({"panel_id": panel_id, "src": int(i), "shift": int(shift), "isig": r["isig"],
                        "isig_pred": r["isig_pred"], "on_edge": r["on_edge"]})
    D = pd.DataFrame(dec, columns=["panel_id", "src", "shift", "isig", "isig_pred", "on_edge"])
    P["status"] = status
    return {"predictions": P, "decoys": D}


def calibrate_threshold(D: pd.DataFrame, cfg: RecoverConfig) -> tuple:
    """Smallest I/sigma t (>= ``cfg.sigma_threshold``) at which at most ``cfg.false_alarm`` of the decoy
    searches would be classed "recovered" (I/sigma >= t AND best offset not on the window edge)."""
    thr = float(cfg.sigma_threshold)
    info = {"requested": thr, "false_alarm": cfg.false_alarm, "n_decoys": int(len(D))}
    if not len(D):
        info.update(note="no decoys: threshold not calibrated", used=thr)
        return thr, info
    v = D.isig.to_numpy(float)
    interior = ~D.on_edge.to_numpy(bool) & np.isfinite(v)
    vi = np.sort(v[interior])[::-1]
    info["n_decoys_interior"] = int(vi.size)
    k_max = int(math.floor(cfg.false_alarm * len(D)))          # decoys allowed above the threshold
    if vi.size > k_max:
        thr = max(thr, float(np.nextafter(vi[k_max], np.inf)))  # just above the (k_max+1)-th largest
    info["decoy_rate_at_threshold"] = float(np.sum(vi >= thr) / len(D))
    info["used"] = thr
    if len(D) < cfg.min_decoys:
        info["note"] = f"only {len(D)} decoys (< {cfg.min_decoys})"
    return thr, info


def classify(P: pd.DataFrame, thr: float, cfg: RecoverConfig) -> pd.DataFrame:
    """Final status of the searched predictions (and the miss reason of the recovered ones)."""
    status = P.status.to_numpy(object).copy()
    s = status == "searched"
    above = s & (P.isig.to_numpy(float) >= thr)
    edge = P.on_edge.to_numpy(bool)
    rec = above & ~edge
    nb = above & edge
    weak = s & ~above & (P.isig_pred.to_numpy(float) >= cfg.weak_sigma)
    status[rec], status[nb], status[weak] = "recovered", "neighbour", "weak"
    status[s & ~above & ~weak] = "absent"
    P = P.copy()
    P["status"] = status
    P["threshold"] = np.where(s, thr, np.nan)
    reason = np.full(len(P), "", dtype=object)
    for i in np.flatnonzero(rec):
        why = []
        if P.peak_above_bg.iat[i] < cfg.blob_threshold:
            why.append("below_threshold")
        if P.n_frames_above.iat[i] < cfg.blob_min_frames:
            why.append("single_frame")
        if P.n_vox_above.iat[i] < cfg.blob_min_vol:
            why.append("small_volume")
        reason[i] = "+".join(why) if why else "other"
    P["miss_reason"] = reason
    return P


def recovered_spot_rows(P: pd.DataFrame, geom, raw_shape, codes, wedge_deg: float, omega_of_frame) -> pd.DataFrame:
    """Rows of ``P`` with status 'recovered' as spot-table rows (calibration and raw pixel coordinates,
    window frame, omega, lab/sample q in 2π/Å, as ingest computes them)."""
    import torch
    from midas_defect.geometry import pixel_to_qlab, qlab_to_qsample
    from .sx_bridge import calib_to_raw
    R = P[P.status == "recovered"].copy()
    if not len(R):
        return R
    rc, cc = R.row_c.to_numpy(float), R.col_c.to_numpy(float)
    rr, cr = calib_to_raw(rc, cc, raw_shape, codes)
    om = np.asarray(omega_of_frame(R.frame_c.to_numpy(float)), float)
    ql = pixel_to_qlab(rc, cc, geom, device="cpu")
    qs = qlab_to_qsample(ql, torch.deg2rad(torch.as_tensor(om, dtype=ql.dtype)), math.radians(wedge_deg)).detach().cpu().numpy()
    ql = ql.detach().cpu().numpy()
    out = pd.DataFrame({
        "panel_id": R.panel_id.to_numpy(), "frame": R.frame_c.to_numpy(float), "row": rr, "col": cr,
        "row_calib": rc, "col_calib": cc, "omega_deg": om, "integrated": R.I.to_numpy(float),
        "qlab_x": ql[:, 0], "qlab_y": ql[:, 1], "qlab_z": ql[:, 2],
        "qsample_x": qs[:, 0], "qsample_y": qs[:, 1], "qsample_z": qs[:, 2],
        "q_norm": np.linalg.norm(qs, axis=1), "source": "recovered", "domain": R.domain.to_numpy(),
        "h": R.h.to_numpy(int), "k": R.k.to_numpy(int), "l": R.l.to_numpy(int),
        "isig": R.isig.to_numpy(float), "miss_reason": R.miss_reason.to_numpy()})
    out["two_theta_deg"] = np.degrees(2.0 * np.arcsin(np.clip(out.q_norm * geom.wavelength_A / (4.0 * math.pi), -1, 1)))
    return out


def summarize(P: pd.DataFrame) -> dict:
    """Counts per status, per domain and per panel, and the recovered spots' miss reasons."""
    if P is None or not len(P):
        return {"n_predicted": 0}
    out = {"n_predicted": int(len(P)), "by_status": {s: int((P.status == s).sum()) for s in STATUSES}}
    out["by_domain"] = {str(d): {s: int((g.status == s).sum()) for s in STATUSES} for d, g in P.groupby("domain")}
    if "panel_id" in P:
        out["by_panel"] = {str(int(p)): {s: int((g.status == s).sum()) for s in STATUSES} for p, g in P.groupby("panel_id")}
    rec = P[P.status == "recovered"]
    out["miss_reasons"] = {str(k): int(v) for k, v in rec.miss_reason.value_counts().items()}
    meas = P.status.isin(["found", "found_other", "found_unclaimed", "recovered", "neighbour", "weak", "absent"])
    found_like = P.status.isin(["found", "found_other", "found_unclaimed"])
    out["ingest_completeness"] = float(found_like.sum() / max(meas.sum(), 1))
    out["completeness_with_recovered"] = float((found_like | (P.status == "recovered")).sum() / max(meas.sum(), 1))
    return out


def refit_with_recovered(domain_hkl: np.ndarray, domain_g: np.ndarray, add_hkl: np.ndarray, add_g: np.ndarray,
                         sigma_g: Optional[float] = None) -> dict:
    """Free refit of a domain (``pipeline.refit_domain``) with and without the added spots."""
    from .pipeline import refit_domain
    before = refit_domain(np.asarray(domain_hkl, int), np.asarray(domain_g, float), sigma_g)
    if len(add_hkl):
        after = refit_domain(np.r_[np.asarray(domain_hkl, int), np.asarray(add_hkl, int)],
                             np.r_[np.asarray(domain_g, float), np.asarray(add_g, float)], sigma_g)
    else:
        after = before
    keep = ("n_reflections", "cell", "cell_sigma", "rms_drlv")
    return {"before": {k: before[k] for k in keep}, "after": {k: after[k] for k in keep}}
