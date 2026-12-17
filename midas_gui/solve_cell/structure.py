"""Solve Cell -> structure: recover missed spots, integrate and merge F², refine the structure.

The three stages that follow a solved lattice (Solve Cell stages 6-8), Qt-free so the tab, the
headless runner and scripts share them:

6. **Recover missed spots** (:func:`run_recover`): per panel and domain, predict every reflection,
   match to the ingest blobs, search the raw frames where nothing was found (``recover.py``), and
   refit each domain with the recovered spots.
7. **Integrate & merge** (:func:`run_integrate`): midas-sx fixed-support integration with the
   corrections at the calculated Ewald crossing (``midas_sx.reduce.reduce_spots``), one RUN per
   (domain, panel) because each panel is its own detector and omega scan, then the validated
   smooth per-run scale and robust merge (``midas_sx.workflow.merge_runs``).
8. **Refine structure** (:func:`run_refine`): ``midas_sx.refine`` from a start model (CIF or atom
   list), with the gates midas-sx defines, several perturbed starts (counted as ONE result) and a
   permutation null (the refinement must fail on scrambled data).

Nothing here re-implements geometry, corrections, merging or refinement: they are midas-sx /
midas_hkls / midas_defect calls. What this module adds is the multi-panel, multi-domain
bookkeeping of a tiled detector (``sx_bridge``) and the records the GUI shows.

Statuses (from ``manuals/sx`` in the MIDAS repository): midas-sx is alpha. The smooth scale and the
robust merge are ESTABLISHED on one real data set; refinement is LOCAL (start model decides hand
and origin); formal esds are understated; ADPs are not validated; anvil absorption is untested.
The reports below carry these statements.
"""
from __future__ import annotations

import math
import time
import warnings
from dataclasses import asdict, dataclass, field, replace
from typing import Callable, Dict, List, Optional, Sequence

import numpy as np
import pandas as pd

from . import recover as RC
from . import sx_bridge as SB

__all__ = ["StructureInputs", "IntegrateConfig", "RefineConfig", "run_recover", "run_integrate",
           "run_refine", "load_model", "claim_spots", "reference_crystal", "CAVEATS"]

CAVEATS = (
    "midas-sx is alpha (0.0.1); its structure-quality claims rest on one real crystal (L-alanine).",
    "The refinement is LOCAL: the start model decides hand and origin; several starts that end at one point are ONE result.",
    "Formal esds are understated (quote sigma_rescaled = sigma x GooF); ADPs are not validated -- quote coordinates.",
    "Absorption by diamond anvils is untested in midas-sx; the DAC model is used only when given.",
    "The cell is held fixed in the refinement (midas-sx does not refine it).",
)


# ─────────────────────────────────────────────────────────────────────────────
#  inputs
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class StructureInputs:
    """What stages 6-8 need from a Solve Cell result.

    ``spots``: the ingest spot table (RAW-frame ``row``/``col``, window ``frame``, ``panel_id``,
    ``spot_id``, ``qsample_*`` in 2π/Å, with every omega offset applied). ``domains``: list of
    ``{"label", "UB" (1/d, Solve Cell's setting), "spot_ids" (claimed, or None)}``.
    ``crystal``: the reference ``midas_hkls.Crystal`` (conventional cell, space group, start atoms).
    """
    panels: List[SB.PanelScan]
    spots: pd.DataFrame
    domains: List[dict]
    crystal: object
    sigma_g: Optional[float] = None
    ingest_cuts: dict = field(default_factory=dict)   # blob_threshold / blob_min_vol / blob_min_frames ingest used

    @property
    def lattice(self):
        return self.crystal.lattice

    @property
    def space_group(self):
        return self.crystal.space_group


def load_model(spec: dict):
    """Start model: ``{"cif": path}`` or ``{"cell": [6], "space_group": n, "atoms": [{"label",
    "element", "xyz", "occ", "B" | "U"}]}``. Optional ``"cell"`` with a CIF overrides its cell."""
    from midas_hkls import Atom, Crystal, Lattice, SpaceGroup
    if spec.get("cif"):
        from midas_pdf.cif import read_cif_to_crystal
        cr = read_cif_to_crystal(spec["cif"])
        if spec.get("cell"):
            cr = Crystal(SB.lattice_from_cell(spec["cell"]), cr.space_group, list(cr.atoms), cr.name)
        return cr
    sg = SpaceGroup.from_number(int(spec["space_group"]))
    atoms = []
    for i, a in enumerate(spec.get("atoms") or []):
        B = a.get("B")
        if B is None:
            B = 8.0 * math.pi ** 2 * float(a.get("U", 0.005))
        atoms.append(Atom(str(a["element"]), tuple(float(v) for v in a["xyz"]), float(a.get("occ", 1.0)),
                          float(B), label=str(a.get("label") or f"{a['element']}{i + 1}")))
    if not atoms:
        raise ValueError("structure model needs a CIF or at least one atom")
    return Crystal(SB.lattice_from_cell(spec["cell"]), sg, atoms, spec.get("name", ""))


def _system_of(sg_number: int) -> str:
    n = int(sg_number)
    return ("triclinic" if n <= 2 else "monoclinic" if n <= 15 else "orthorhombic" if n <= 74 else
            "tetragonal" if n <= 142 else "trigonal" if n <= 167 else "hexagonal" if n <= 194 else "cubic")


def symmetrize_cell(cell: Sequence[float], sg_number: int) -> list:
    """A measured cell put on the metric of the model's crystal system (cubic: mean edge, 90°)."""
    a, b, c, al, be, ga = (float(v) for v in cell)
    s = _system_of(sg_number)
    if s == "cubic":
        m = (a + b + c) / 3.0
        return [m, m, m, 90.0, 90.0, 90.0]
    if s == "tetragonal":
        m = (a + b) / 2.0
        return [m, m, c, 90.0, 90.0, 90.0]
    if s in ("hexagonal", "trigonal"):
        m = (a + b) / 2.0
        return [m, m, c, 90.0, 90.0, 120.0]
    if s == "orthorhombic":
        return [a, b, c, 90.0, 90.0, 90.0]
    if s == "monoclinic":
        return [a, b, c, 90.0, be, 90.0]
    return [a, b, c, al, be, ga]


def reference_crystal(crystal, cell=None):
    """The model with its cell replaced (``cell`` = 6 values) -- reduction and refinement must use ONE cell."""
    from midas_hkls import Crystal
    if cell is None:
        return crystal
    return Crystal(SB.lattice_from_cell(symmetrize_cell(cell, crystal.space_group.number)),
                   crystal.space_group, list(crystal.atoms), crystal.name)


def claim_spots(g_2pi: np.ndarray, UBs: Sequence[np.ndarray], *, frac_tol: float = 0.15,
                ang_tol_deg: float = 0.3) -> np.ndarray:
    """Domain index per spot (-1 = none) for UBs in 1/d: fractional hkl within ``frac_tol`` and angle
    between g and UB h below ``ang_tol_deg``; a spot two domains explain goes to the smaller angle."""
    g1 = np.asarray(g_2pi, float) / (2.0 * np.pi)
    best = np.full(len(g1), -1)
    best_ang = np.full(len(g1), np.inf)
    for k, UB in enumerate(UBs):
        UB = np.asarray(UB, float)
        hf = np.linalg.solve(UB, g1.T).T
        h = np.round(hf)
        pred = (UB @ h.T).T
        cosang = np.sum(pred * g1, axis=1) / np.maximum(np.linalg.norm(pred, axis=1) * np.linalg.norm(g1, axis=1), 1e-12)
        ang = np.degrees(np.arccos(np.clip(cosang, -1, 1)))
        ok = (np.max(np.abs(hf - h), axis=1) < frac_tol) & (ang < ang_tol_deg) & np.any(h != 0, axis=1)
        take = ok & (ang < best_ang)
        best[take], best_ang[take] = k, ang[take]
    return best


# ─────────────────────────────────────────────────────────────────────────────
#  shared per-panel preparation
# ─────────────────────────────────────────────────────────────────────────────

def _log(log, msg):
    if log is not None:
        log(msg)


def _domain_labels(inputs: StructureInputs) -> List[str]:
    return [str(d.get("label") or f"Domain {k + 1}") for k, d in enumerate(inputs.domains)]


def orient_domains(inputs: StructureInputs, *, tol_frac: float = 0.15, ang_tol_deg: float = 0.5,
                   min_indexed: int = 10, errors: Optional[dict] = None) -> Dict[str, SB.OrientationFit]:
    """midas-sx U of every domain for the reference lattice, refined on its claimed g-vectors.

    A domain that does not index on the reference lattice (a spurious or wrong-cell domain), or
    keeps fewer than ``min_indexed`` of its spots, is left out; the reason goes to ``errors``."""
    labels = _domain_labels(inputs)
    S = inputs.spots
    g_all = S[["qsample_x", "qsample_y", "qsample_z"]].to_numpy(float)
    out = {}
    for lab, d in zip(labels, inputs.domains):
        ids = d.get("spot_ids")
        g = g_all[S.spot_id.isin(np.asarray(ids)).to_numpy()] if ids is not None else None
        try:
            of = SB.domain_orientation(d["UB"], inputs.lattice, g, tol_frac=tol_frac, ang_tol_deg=ang_tol_deg)
        except ValueError as exc:
            if errors is not None:
                errors[lab] = str(exc)
            continue
        if g is not None and of.n_indexed < min_indexed:
            if errors is not None:
                errors[lab] = f"only {of.n_indexed} of {of.n_input} claimed spots index on the reference lattice"
            continue
        out[lab] = of
    return out


def _spot_domain_column(inputs: StructureInputs) -> np.ndarray:
    """Label of the claiming domain per spot ('' = unclaimed)."""
    labels = _domain_labels(inputs)
    lab = np.full(len(inputs.spots), "", dtype=object)
    sid = inputs.spots.spot_id.to_numpy()
    for L, d in zip(labels, inputs.domains):
        ids = d.get("spot_ids")
        if ids is None:
            continue
        lab[np.isin(sid, np.asarray(ids))] = L
    return lab


def _panel_blobs_calib(inputs: StructureInputs, ps: SB.PanelScan, raw_shape, dom_col) -> pd.DataFrame:
    S = inputs.spots
    m = (S.panel_id.to_numpy() == ps.panel_id)
    sub = S.loc[m]
    r, c = SB.spots_to_calib(sub.row.to_numpy(float), sub.col.to_numpy(float), raw_shape, ps.im_trans)
    out = pd.DataFrame({"frame": sub.frame.to_numpy(float), "row": r, "col": c,
                        "spot_id": sub.spot_id.to_numpy(), "domain": dom_col[m],
                        "integrated": sub["integrated"].to_numpy(float) if "integrated" in sub else np.nan})
    return out


def panel_profile(stack, mask, geom, blobs: pd.DataFrame, *, background: str = "mean", margin=None):
    """midas-sx support model of one panel from its claimed (strong) blobs; a conservative fixed
    model when there are too few. Returns ``(ProfileModel, info)``."""
    from midas_hkls import corrections as C
    from midas_sx.geometry import spot_directions
    from midas_sx.integrate import ProfileModel, build_profile
    use = blobs[blobs.domain != ""] if "domain" in blobs else blobs
    if "integrated" in use and use["integrated"].notna().any():
        use = use.sort_values("integrated", ascending=False).head(200)
    info = {"n_spots": int(len(use))}
    if len(use) >= 12:
        s, tth, _ = spot_directions(use.row.to_numpy(float), use.col.to_numpy(float), geom)
        L = C.rotation_lorentz(s, min_abs=1e-3)
        ok = (tth > 2.0) & np.isfinite(L)
        if ok.sum() >= 12:
            try:
                with warnings.catch_warnings(record=True) as wlist:
                    warnings.simplefilter("always")
                    model, binfo = build_profile(stack, use[["frame", "row", "col"]].to_numpy(float)[ok], L[ok],
                                                 mask=mask, background=background)
                info.update({"source": "measured", "margin": int(model.margin),
                             "plateau": bool(binfo["margin"]["converged"]),
                             "ext_f0": float(model.ext_f0), "ext_f1": float(model.ext_f1), "ext_p": float(model.ext_p),
                             "warnings": [str(w.message)[:300] for w in wlist]})
                if margin is not None:
                    model = model.with_margin(int(margin))
                    info["margin"] = int(margin)
                return model, info
            except Exception as exc:          # fall back below
                info["error"] = f"{type(exc).__name__}: {exc}"
    model = _fixed_profile(background, margin)
    info.update({"source": "fixed", "ext_f0": 2.0, "ext_f1": 0.05, "ext_p": 3.0, "margin": int(model.margin)})
    return model, info


def _fixed_profile(background: str, margin):
    from midas_sx.integrate import ProfileModel
    return ProfileModel(sigma_px=1.0, sf0=0.6, sf1=0.0, ext_f0=2.0, ext_f1=0.05, ext_p=3.0,
                        margin=int(margin or 1), background=background)


# The measured support model of a panel is a ~10-15 s least-squares fit per panel, and steps 6 and
# 7 both build it from the same frames, mask and blobs (same background, the margin is applied
# afterwards): it is kept here, keyed by everything it depends on, and step 7 reuses step 6's.
_PROFILE_CACHE: "dict" = {}
_PROFILE_CACHE_MAX = 64


def _profile_key(ps: SB.PanelScan, blobs: pd.DataFrame, background: str) -> str:
    import hashlib
    import pickle
    h = hashlib.sha1()
    h.update(pickle.dumps(ps, protocol=4))
    cols = [c for c in ("frame", "row", "col", "integrated", "domain") if c in blobs]
    h.update(pd.util.hash_pandas_object(blobs[cols], index=False).to_numpy().tobytes())
    h.update(str(background).encode())
    return h.hexdigest()


def _profile_from(stack, mask, geom, blobs, *, background: str, margin, base=None):
    """``panel_profile(..., background, margin)``, reusing ``base`` = an earlier margin-free
    ``(model, info)`` of the same panel when given. Returns ``(model, info, base)``."""
    if base is None:
        base = panel_profile(stack, mask, geom, blobs, background=background, margin=None)
    model, info = base[0], dict(base[1])
    if margin is not None:
        if info.get("source") == "measured":
            model = model.with_margin(int(margin))
            info["margin"] = int(margin)
        else:
            model = _fixed_profile(background, margin)
            info["margin"] = int(model.margin)
    return model, info, base


def _cache_profile(key: str, base) -> None:
    if key is None or base is None:
        return
    _PROFILE_CACHE[key] = base
    while len(_PROFILE_CACHE) > _PROFILE_CACHE_MAX:
        _PROFILE_CACHE.pop(next(iter(_PROFILE_CACHE)))


def _panel_raw_shape(ps: SB.PanelScan) -> tuple:
    from .frame_source import frames_shape
    return tuple(int(v) for v in frames_shape(ps.data_path, ps.dataset)[1:])


def _run_panel_jobs(fn, jobs: list, panels: list, log) -> list:
    """``[fn(*job) for job in jobs]``, several panels at once in worker processes when RAM allows
    (each job holds one panel's float32 window stack: ~6 bytes per voxel at its peak; the profile fits and
    predictions are GIL-bound Python, so threads would not overlap them). Each job returns a dict
    with a ``log`` list, replayed through ``log`` as the job finishes."""
    from . import accel
    if not jobs:
        return []
    vox = max(int(p.last_idx - p.first_idx + 1) * int(np.prod(_panel_raw_shape(p))) for p in panels)
    per = 6 * vox
    n_par = accel.panel_workers(len(jobs), per)
    _log(log, f"[structure] {n_par} panel(s) at a time ({accel.available_memory() / 2**30:.1f} GiB free, "
              f"~{per / 2**30:.1f} GiB per panel)")

    def _replay(_i, r):
        for m in r.get("log", ()):
            _log(log, m)
    if n_par > 1:
        out = accel.map_processes(fn, jobs, n=n_par, max_in_flight=n_par, on_result=_replay)
        if out is not None:
            return out
    res = []
    for job in jobs:
        r = fn(*job)
        _replay(0, r)
        res.append(r)
    return res


# ─────────────────────────────────────────────────────────────────────────────
#  stage 6: recover missed spots
# ─────────────────────────────────────────────────────────────────────────────

def run_recover(inputs: StructureInputs, cfg: Optional[RC.RecoverConfig] = None, *,
                log: Optional[Callable[[str], None]] = None, orientations=None) -> dict:
    """Stage 6 over every panel. Returns ``{"predictions", "recovered_spots", "summary", "per_panel",
    "refit", "orientations", "profiles", "decoys"}`` (DataFrames + JSON-safe dicts)."""
    SB.require_midas_sx()
    cfg = cfg or RC.RecoverConfig()
    if inputs.ingest_cuts:                 # miss reasons are judged against the cuts ingest really used
        cfg = replace(cfg, **{k: v for k, v in inputs.ingest_cuts.items() if hasattr(cfg, k)})
    t0 = time.time()
    orient_err: dict = {}
    orient = orientations or orient_domains(inputs, errors=orient_err)
    if not orient:
        raise ValueError(f"no domain indexes on the reference lattice: {orient_err}")
    U = {k: v.U for k, v in orient.items()}
    dom_col = _spot_domain_column(inputs)
    preds, decs, per_panel, profiles, pgeo = [], [], {}, {}, {}
    # one job per panel (independent until the thresholds below), run in parallel when RAM allows
    jobs, keys = [], []
    for ps in inputs.panels:
        raw_shape = _panel_raw_shape(ps)
        blobs = _panel_blobs_calib(inputs, ps, raw_shape, dom_col)
        key = _profile_key(ps, blobs, "mean")
        keys.append(key)
        jobs.append((ps, inputs.lattice, inputs.space_group, U, blobs, cfg, _PROFILE_CACHE.get(key)))
    for ps, key, r in zip(inputs.panels, keys, _run_panel_jobs(_recover_panel_job, jobs, inputs.panels, log)):
        if r.get("skip"):
            per_panel[str(ps.panel_id)] = {"error": r["skip"]}
            continue
        _cache_profile(key, r["profile_base"])
        pgeo[ps.panel_id] = (ps, SB.panel_geometry(ps), r["raw_shape"])
        profiles[str(ps.panel_id)] = r["pinfo"]
        if len(r["predictions"]):
            preds.append(r["predictions"])
        if len(r["decoys"]):
            decs.append(r["decoys"])
        per_panel[str(ps.panel_id)] = r["per_panel"]
    P = pd.concat(preds, ignore_index=True) if preds else pd.DataFrame()
    D = pd.concat(decs, ignore_index=True) if decs else pd.DataFrame(columns=["panel_id", "isig", "on_edge"])
    # thresholds: per panel when it has enough decoys, else from the decoys of every panel
    thr_all, info_all = RC.calibrate_threshold(D, cfg)
    parts, recs = [], []
    for pid, (ps, geom, raw_shape) in pgeo.items():
        Pp = P[P.panel_id == pid] if len(P) else P
        if not len(Pp):
            continue
        Dp = D[D.panel_id == pid]
        if len(Dp) >= cfg.min_decoys:
            thr, info = RC.calibrate_threshold(Dp, cfg)
            info["source"] = "panel"
        else:
            thr, info = thr_all, dict(info_all, source="all panels", n_decoys_panel=int(len(Dp)))
        Pp = RC.classify(Pp, thr, cfg)
        parts.append(Pp)
        rs = RC.recovered_spot_rows(Pp, geom, raw_shape, ps.im_trans, ps.wedge_deg, ps.omega_of_window_frame)
        if len(rs):
            recs.append(rs)
        per_panel[str(pid)].update({"threshold": thr, "threshold_info": info, "summary": RC.summarize(Pp)})
        _log(log, f"[recover] panel {pid}: threshold I/sig {thr:.2f} ({info['source']}), "
                  f"{per_panel[str(pid)]['summary'].get('by_status', {}).get('recovered', 0)} recovered")
    P = pd.concat(parts, ignore_index=True) if parts else P
    R = pd.concat(recs, ignore_index=True) if recs else pd.DataFrame()
    # refit each domain with its recovered and found-but-unclaimed spots (reference setting hkl)
    refit, refit_jobs = {}, []
    S = inputs.spots
    g_all = S[["qsample_x", "qsample_y", "qsample_z"]].to_numpy(float)
    for lab, d in zip(_domain_labels(inputs), inputs.domains):
        if lab not in orient:
            continue
        of = orient[lab]
        ids = d.get("spot_ids")
        if ids is None or of.hkl is None:
            continue
        sel = S.spot_id.isin(np.asarray(ids)).to_numpy()
        g_d, h_d = g_all[sel][of.indexed], of.hkl[of.indexed]
        add_h, add_g = np.zeros((0, 3), int), np.zeros((0, 3))
        if len(R):
            rr = R[R.domain == lab]
            add_h = rr[["h", "k", "l"]].to_numpy(int)
            add_g = rr[["qsample_x", "qsample_y", "qsample_z"]].to_numpy(float)
        if len(P):
            fu = P[(P.domain == lab) & (P.status == "found_unclaimed")]
            if len(fu):
                gi = S.set_index("spot_id").loc[fu.spot_id.to_numpy(), ["qsample_x", "qsample_y", "qsample_z"]].to_numpy(float)
                add_h = np.r_[add_h, fu[["h", "k", "l"]].to_numpy(int)]
                add_g = np.r_[add_g, gi]
        if len(h_d) >= 6:
            refit_jobs.append((lab, (h_d, g_d, add_h, add_g, inputs.sigma_g), int(len(add_h))))
    # the domains' refits are independent (each ~2 cell classifications, GIL-bound): processes
    from . import accel
    out = accel.map_processes(RC.refit_with_recovered, [j[1] for j in refit_jobs]) if len(refit_jobs) > 1 else None
    if out is None:
        out = [RC.refit_with_recovered(*j[1]) for j in refit_jobs]
    for (lab, _a, n_add), r in zip(refit_jobs, out):
        refit[lab] = r
        refit[lab]["n_added"] = n_add
    summary = RC.summarize(P)
    summary["threshold_by_panel"] = {k: v.get("threshold") for k, v in per_panel.items()}
    summary["threshold_all_panels"] = {"threshold": thr_all, **info_all}
    summary["seconds"] = round(time.time() - t0, 1)
    orient_rec = {k: {"U": v.U.tolist(), "n_indexed": v.n_indexed, "n_input": v.n_input,
                      "rms_ang_deg": v.rms_ang_deg, "method": v.method, "setting_error": v.setting_error}
                  for k, v in orient.items()}
    lat = inputs.lattice
    reference = {"cell": [float(lat.a), float(lat.b), float(lat.c), float(lat.alpha), float(lat.beta), float(lat.gamma)],
                 "space_group": int(inputs.space_group.number)}
    return {"predictions": P, "recovered_spots": R, "decoys": D, "summary": summary, "per_panel": per_panel,
            "refit": refit, "orientations": orient_rec, "orientation_errors": orient_err, "profiles": profiles,
            "config": asdict(cfg), "reference": reference}


def _recover_panel_job(ps, lattice, space_group, U, blobs, cfg, profile_base) -> dict:
    """Step 6 on one panel (a worker-process job of :func:`run_recover`)."""
    tp = time.time()
    msgs = []
    ok_lin, dev = SB.omega_is_linear(ps)
    if not ok_lin:
        msgs.append(f"[recover] panel {ps.panel_id}: skipped, omega not linear ({dev:.2f} step)")
        return {"skip": f"omega is not linear in the frame index (max {dev:.2f} step): dropped frames", "log": msgs}
    stack, mask, sinfo = SB.load_panel_stack(ps)
    geom, scan = SB.panel_geometry(ps), SB.panel_scan(ps)
    prof, pinfo, base = _profile_from(stack, mask, geom, blobs, background="mean", margin=None, base=profile_base)
    res = RC.recover_panel(stack, mask, geom, scan, lattice, space_group, U, blobs, prof,
                           cfg=cfg, panel_id=ps.panel_id)
    del stack, mask
    msgs.append(f"[recover] panel {ps.panel_id}: {len(res['predictions'])} predicted, "
                f"{int((res['predictions'].get('status', pd.Series(dtype=object)) == 'searched').sum())} searched, "
                f"{len(res['decoys'])} decoys, {time.time() - tp:.0f} s")
    return {"predictions": res["predictions"], "decoys": res["decoys"], "pinfo": pinfo, "profile_base": base,
            "raw_shape": sinfo["raw_shape"], "log": msgs,
            "per_panel": {"n_predicted": int(len(res["predictions"])), "n_decoys": int(len(res["decoys"])),
                          "seconds": round(time.time() - tp, 1)}}


# ─────────────────────────────────────────────────────────────────────────────
#  stage 7: integrate and merge
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class IntegrateConfig:
    targets: str = "observed"            # observed (blobs + recovered) | predicted (every unobstructed crossing)
    include_recovered: bool = True
    include_unclaimed: bool = True       # found_unclaimed blobs at a predicted reflection
    hkl_tol: float = 0.15                # midas-sx default; 0.05 helped R_int on L-alanine
    crowd_px: float = 12.0
    min_tth_deg: float = 2.0
    max_factor_variation: float = 0.02
    pol_fraction: float = 0.99
    pol_plane: object = "auto"           # 0 | 90 | "auto": both reduced, the lower merged R_int used when it is lower
                                         # by more than pol_resolve (relative), else 90 (horizontal, every storage ring)
    pol_resolve: float = 0.02
    dac: Optional[dict] = None           # DacModel fields (mu_per_cm, t_plus_mm, t_minus_mm, axis0, half_opening_deg)
    margin: Optional[int] = None
    background: str = "mean"
    scale: Optional[str] = "smooth"      # smooth | group | None
    n_knots: int = 8
    merge: str = "per_domain"            # per_domain (one table per domain) | pooled (all domains one table)


def _dac(cfg: IntegrateConfig):
    from midas_sx.reduce import DacModel
    if not cfg.dac:
        return DacModel()
    d = dict(cfg.dac)
    if "axis0" in d:
        d["axis0"] = tuple(float(v) for v in d["axis0"])
    return DacModel(**d)


def _targets_for_domain(lab, P_panel: pd.DataFrame, blobs: pd.DataFrame, cfg: IntegrateConfig) -> pd.DataFrame:
    """Integration targets (calibration frame) of one domain on one panel and their source."""
    rows = []
    if cfg.targets == "predicted":
        Pd = P_panel[(P_panel.domain == lab) & P_panel.status.isin(
            ["found", "found_unclaimed", "recovered", "weak", "absent"])]
        return pd.DataFrame({"frame": Pd.frame.to_numpy(float), "row": Pd.row.to_numpy(float),
                             "col": Pd.col.to_numpy(float), "integrated": np.nan, "source": "predicted"})
    b = blobs[blobs.domain == lab]
    rows.append(pd.DataFrame({"frame": b.frame.to_numpy(float), "row": b.row.to_numpy(float),
                              "col": b.col.to_numpy(float), "integrated": b.integrated.to_numpy(float), "source": "blob"}))
    if len(P_panel):
        Pd = P_panel[P_panel.domain == lab]
        if cfg.include_unclaimed:
            fu = Pd[Pd.status == "found_unclaimed"]
            bb = blobs.set_index("spot_id")
            fu = fu[fu.spot_id.isin(bb.index)]
            if len(fu):
                x = bb.loc[fu.spot_id.to_numpy()]
                rows.append(pd.DataFrame({"frame": x.frame.to_numpy(float), "row": x.row.to_numpy(float),
                                          "col": x.col.to_numpy(float), "integrated": x.integrated.to_numpy(float),
                                          "source": "unclaimed"}))
        if cfg.include_recovered:
            rc = Pd[Pd.status == "recovered"]
            if len(rc):
                rows.append(pd.DataFrame({"frame": rc.frame_c.to_numpy(float), "row": rc.row_c.to_numpy(float),
                                          "col": rc.col_c.to_numpy(float), "integrated": rc.I.to_numpy(float),
                                          "source": "recovered"}))
    T = pd.concat(rows, ignore_index=True)
    return T.drop_duplicates(subset=["frame", "row", "col"]).reset_index(drop=True)


def _integrate_panel_job(ps, lat, sg, orient_U, blobs, P_panel, cfg, dac, planes, profile_base) -> dict:
    """Step 7 on one panel (a worker-process job of :func:`run_integrate`)."""
    from midas_sx.reduce import PolarizationModel, reduce_spots
    tp = time.time()
    ok_lin, dev = SB.omega_is_linear(ps)
    if not ok_lin:
        return {"skip": f"omega not linear ({dev:.2f} step)", "log": []}
    stack, mask, sinfo = SB.load_panel_stack(ps)
    geom, scan = SB.panel_geometry(ps), SB.panel_scan(ps)
    prof, pinfo, base = _profile_from(stack, mask, geom, blobs, background=cfg.background, margin=cfg.margin,
                                      base=profile_base)
    # crowding neighbours: every blob, plus predictions of reflections no blob owns (another
    # domain's weak spot still contaminates a shell); a target's own blob/prediction is excluded
    # by reduce_spots only when the coordinates are identical, so predictions owned by a blob are left out
    neigh = [blobs[["frame", "row", "col"]]]
    if len(P_panel):
        unowned = P_panel[~P_panel.status.isin(["found", "found_other", "found_unclaimed"])]
        if cfg.targets == "observed":
            rc = unowned[unowned.status == "recovered"]
            neigh.append(pd.DataFrame({"frame": rc.frame_c, "row": rc.row_c, "col": rc.col_c}))
            unowned = unowned[unowned.status != "recovered"]
        neigh.append(unowned[["frame", "row", "col"]])
    neigh = pd.concat(neigh, ignore_index=True).astype(float)
    cpan, obs_out = {}, {p: [] for p in planes}
    for lab, U in orient_U.items():
        T = _targets_for_domain(lab, P_panel, blobs, cfg)
        if not len(T):
            continue
        if cfg.targets == "predicted":
            neigh_d = neigh
        else:
            neigh_d = pd.concat([neigh, T[["frame", "row", "col"]]], ignore_index=True).drop_duplicates()
        for plane in planes:
            pol = PolarizationModel(fraction=float(cfg.pol_fraction), plane_eta_deg=float(plane))
            obs, rej, cnt = reduce_spots(T[["frame", "row", "col", "integrated"]], stack, geom, scan, lat, U, prof,
                                         dac=dac, pol=pol, mask=mask, hkl_tol=cfg.hkl_tol, crowd_px=cfg.crowd_px,
                                         min_tth_deg=cfg.min_tth_deg, max_factor_variation=cfg.max_factor_variation,
                                         neighbours=neigh_d)
            if plane == planes[0]:
                cpan[lab] = cnt
            if len(obs):
                key = ["frame", "row", "col"]
                obs = obs.merge(T[key + ["source"]], on=key, how="left")
                obs["panel_id"] = ps.panel_id
                obs["domain"] = lab
                obs["run"] = f"{lab}|P{ps.panel_id}"
                obs_out[plane].append(obs)
    del stack, mask
    n_obs = sum(c.get("kept", 0) for c in cpan.values())
    msg = (f"[integrate] panel {ps.panel_id}: {n_obs} observations kept "
           f"(profile {pinfo['source']}, margin {pinfo.get('margin')}), {time.time() - tp:.0f} s")
    return {"obs": obs_out, "counts": cpan, "pinfo": pinfo, "profile_base": base, "log": [msg]}


def run_integrate(inputs: StructureInputs, recover_result: Optional[dict] = None,
                  cfg: Optional[IntegrateConfig] = None, *, log: Optional[Callable[[str], None]] = None,
                  orientations=None) -> dict:
    """Stage 7. Returns ``{"obs", "merged" (per pol plane), "chosen_plane", "r_int", "runs", "counts",
    "profiles", "domain_tables": {label: merged}, ...}``."""
    SB.require_midas_sx()
    from midas_sx.workflow import merge_runs
    cfg = cfg or IntegrateConfig()
    t0 = time.time()
    if recover_result is not None and recover_result.get("orientations"):
        orient_U = {k: np.asarray(v["U"], float) for k, v in recover_result["orientations"].items()}
    else:
        orient_U = {k: v.U for k, v in (orientations or orient_domains(inputs)).items()}
    P_all = recover_result["predictions"] if recover_result is not None else pd.DataFrame()
    if cfg.targets == "predicted" and not len(P_all):
        raise ValueError("targets='predicted' needs the recover stage (it holds the predictions)")
    dom_col = _spot_domain_column(inputs)
    planes = (0.0, 90.0) if str(cfg.pol_plane) == "auto" else (float(cfg.pol_plane),)
    obs_parts = {p: [] for p in planes}
    counts, profiles = {}, {}
    dac = _dac(cfg)
    lat, sg = inputs.lattice, inputs.space_group
    # one job per panel, in parallel when RAM allows; the support model comes from step 6 when it
    # was built from the same inputs (_PROFILE_CACHE)
    jobs, keys = [], []
    for ps in inputs.panels:
        blobs = _panel_blobs_calib(inputs, ps, _panel_raw_shape(ps), dom_col)
        P_panel = P_all[P_all.panel_id == ps.panel_id] if len(P_all) else pd.DataFrame(columns=["domain", "status"])
        key = _profile_key(ps, blobs, cfg.background)
        keys.append(key)
        jobs.append((ps, lat, sg, orient_U, blobs, P_panel, cfg, dac, planes, _PROFILE_CACHE.get(key)))
    for ps, key, r in zip(inputs.panels, keys, _run_panel_jobs(_integrate_panel_job, jobs, inputs.panels, log)):
        if r.get("skip"):
            counts[str(ps.panel_id)] = {"error": r["skip"]}
            continue
        _cache_profile(key, r["profile_base"])
        profiles[str(ps.panel_id)] = r["pinfo"]
        for plane in planes:
            obs_parts[plane] += r["obs"][plane]
        counts[str(ps.panel_id)] = r["counts"]
    out = {"config": {**asdict(cfg), "pol_plane": str(cfg.pol_plane)}, "counts": counts, "profiles": profiles,
           "by_plane": {}, "orientations": {k: np.asarray(v).tolist() for k, v in orient_U.items()}}
    for plane in planes:
        if not obs_parts[plane]:
            out["by_plane"][str(plane)] = {"n_obs": 0}
            continue
        O = pd.concat(obs_parts[plane], ignore_index=True)
        rec = {"n_obs": int(len(O)), "obs": O, "tables": {}}
        groups = ([(lab, O[O.domain == lab]) for lab in O.domain.unique()] if cfg.merge == "per_domain"
                  else [("pooled", O)])
        for name, Og in groups:
            if len(Og) < 2:
                continue
            with warnings.catch_warnings(record=True) as wlist:
                warnings.simplefilter("always")
                mr = merge_runs(Og.reset_index(drop=True), sg, scale=cfg.scale, n_knots=cfg.n_knots)
            M = mr.merged.copy()
            M["domain"] = name
            rec["tables"][name] = {"merged": M, "obs_scaled": mr.obs, "scales": mr.scales,
                                   "r_int": float(mr.r_int), "n_unique": int(len(M)),
                                   "n_obs": int(len(Og)), "redundancy": float(len(Og) / max(len(M), 1)),
                                   "warnings": [str(w.message)[:300] for w in wlist]}
        # the figure of merit for the plane choice: R_int over every table, weighted by observations
        num = sum(t["r_int"] * t["n_obs"] for t in rec["tables"].values() if np.isfinite(t["r_int"]))
        den = sum(t["n_obs"] for t in rec["tables"].values() if np.isfinite(t["r_int"]))
        rec["r_int"] = float(num / den) if den else float("nan")
        out["by_plane"][str(plane)] = rec
    valid = {p: r for p, r in out["by_plane"].items() if r.get("n_obs") and np.isfinite(r.get("r_int", np.nan))}
    if len(planes) == 1:
        out["chosen_plane"] = str(planes[0]) if valid else None
        out["plane_rule"] = f"fixed plane {planes[0]}"
    elif valid:
        lo = min(valid, key=lambda p: valid[p]["r_int"])
        hi = max(valid, key=lambda p: valid[p]["r_int"])
        rel = (valid[hi]["r_int"] - valid[lo]["r_int"]) / max(valid[lo]["r_int"], 1e-12)
        if rel > cfg.pol_resolve:
            out["chosen_plane"] = lo
            out["plane_rule"] = (f"lower merged R_int (plane {float(lo):g}: {valid[lo]['r_int']:.4f} vs "
                                 f"{valid[hi]['r_int']:.4f}, {rel * 100:.1f} % lower; midas-sx manual rule)")
        else:
            out["chosen_plane"] = "90.0" if "90.0" in valid else lo
            out["plane_rule"] = (f"NOT resolved by the data (R_int differ by {rel * 100:.2f} % < "
                                 f"{cfg.pol_resolve * 100:.0f} %): plane 90 (horizontal, storage ring) used")
    else:
        out["chosen_plane"], out["plane_rule"] = None, "no observations"
    out["seconds"] = round(time.time() - t0, 1)
    return out


def chosen_tables(integ: dict) -> Dict[str, pd.DataFrame]:
    plane = integ.get("chosen_plane")
    if plane is None:
        return {}
    return {k: v["merged"] for k, v in integ["by_plane"][plane]["tables"].items()}


def integrate_summary(integ: dict) -> dict:
    """JSON-safe summary of :func:`run_integrate` (no DataFrames)."""
    s = {"chosen_plane": integ.get("chosen_plane"), "plane_rule": integ.get("plane_rule"),
         "seconds": integ.get("seconds"), "profiles": integ.get("profiles"), "counts": integ.get("counts"),
         "config": integ.get("config"), "by_plane": {}}
    for p, r in integ.get("by_plane", {}).items():
        s["by_plane"][p] = {"n_obs": r.get("n_obs", 0), "r_int": r.get("r_int"),
                            "tables": {k: {kk: vv for kk, vv in t.items() if kk not in ("merged", "obs_scaled", "scales")}
                                       for k, t in r.get("tables", {}).items()}}
        if "obs" in r and len(r["obs"]):
            s["by_plane"][p]["obs_by_source"] = {str(k): int(v) for k, v in r["obs"].source.value_counts().items()}
    return s


# ─────────────────────────────────────────────────────────────────────────────
#  stage 8: refine the structure
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class RefineConfig:
    outlier_sigma: Optional[float] = 5.0    # midas-sx default is None; the verified numbers used 5.0
    aniso_sites: tuple = ()
    fixed_atoms: tuple = ()
    refine_adp: bool = True
    refine_extinction: bool = False         # PROVISIONAL in midas-sx
    gate_free: tuple = ()
    joint_domains: bool = True              # several domain tables: one refinement, one scale per domain
    n_starts: int = 5                       # perturbed starts (counted as ONE result when they agree)
    start_shift_A: float = 0.05
    n_null: int = 3                         # permutation null draws (must FAIL)
    min_isig: Optional[float] = None        # drop merged reflections below this F2/sigF2 (None: keep all)
    start_agree_A: float = 0.005            # starts agree when every coordinate ends within this (or 3 sigma_rescaled)
    wavelength_A: Optional[float] = None    # needed by refine_extinction
    rng_seed: int = 0


def _result_record(res, model) -> dict:
    tab = res.table()
    return {"converged": bool(res.converged), "reason": str(res.reason), "goof": float(res.goof),
            "R1": float(res.R1), "wR2": float(res.wR2), "R_F2": float(res.R_F2), "n_obs": int(res.n_obs),
            "n_par": int(res.n_par), "at_bound": list(res.at_bound), "at_bound_harmless": list(res.at_bound_harmless),
            "null_params": list(res.null_params), "full_rank": bool(res.full_rank), "sv_ratio": float(res.sv_ratio),
            "n_rejected": int(len(res.rejected)), "params": tab.to_dict(orient="list"),
            "origin_fixed": list(getattr(model, "origin_fixed", []))}


def _refined_atoms(model, res) -> List[dict]:
    """Fractional coordinates and U of every site after the refinement (``RefinementResult.absolute``),
    with the formal and GooF-rescaled sigma of each refined coordinate shift (Å)."""
    A = res.absolute
    sig = dict(zip(res.names, res.sigma))
    sig_r = dict(zip(res.names, res.sigma_rescaled))
    out = []
    for ia, (a, row) in enumerate(zip(model.crystal.atoms, A.itertuples(index=False))):
        lab = a.label or a.element
        shifts = {n: (float(x), float(sig[n]), float(sig_r[n])) for n, x, k, j in
                  zip(res.names, res.x, res.kinds, model.atom_of) if k == "coord" and j == ia}
        out.append({"label": lab, "element": a.element, "xyz": [float(row.x), float(row.y), float(row.z)],
                    "xyz_start": [float(v) for v in a.fract], "U_iso": float(row.U_iso),
                    "coord_shifts_A": {n: {"value": v, "sigma": s, "sigma_rescaled": sr} for n, (v, s, sr) in shifts.items()}})
    return out


def _refine_fit_job(cr, mopts: dict, ropts: dict, hkl, f2, sig, domain):
    """One midas-sx refinement (a worker-process job of :func:`run_refine`)."""
    from midas_sx.refine import RefineModel, refine
    model = RefineModel(cr, **mopts)
    return model, refine(model, hkl, f2, sig, domain=domain, **ropts)


def run_refine(crystal, tables: Dict[str, pd.DataFrame], cfg: Optional[RefineConfig] = None, *,
               log: Optional[Callable[[str], None]] = None) -> dict:
    """Stage 8 on merged tables (``{domain: merged DataFrame}``, columns h k l F2 sigF2 ...)."""
    SB.require_midas_sx()
    from midas_sx.refine import perturbed_crystal
    cfg = cfg or RefineConfig()
    t0 = time.time()
    names = [k for k, v in tables.items() if v is not None and len(v)]
    if not names:
        raise ValueError("no merged reflections to refine")
    if not cfg.joint_domains:
        names = [max(names, key=lambda k: len(tables[k]))]
    parts = []
    for d, k in enumerate(names):
        M = tables[k]
        M = M[np.isfinite(M.F2) & np.isfinite(M.sigF2) & (M.sigF2 > 0)]
        if cfg.min_isig is not None:
            M = M[M.F2 / M.sigF2 >= cfg.min_isig]
        parts.append(M.assign(domain_index=d, domain_label=k))
    T = pd.concat(parts, ignore_index=True)
    hkl = T[["h", "k", "l"]].to_numpy(int)
    f2, sig = T.F2.to_numpy(float), T.sigF2.to_numpy(float)
    dom = T.domain_index.to_numpy(int) if len(names) > 1 else None
    mopts = dict(aniso_sites=tuple(cfg.aniso_sites), fixed_atoms=tuple(cfg.fixed_atoms), refine_adp=bool(cfg.refine_adp),
                 n_domains=len(names))
    if cfg.refine_extinction:
        if not cfg.wavelength_A:
            raise ValueError("refine_extinction needs RefineConfig.wavelength_A")
        mopts.update(refine_extinction=True, wavelength_A=float(cfg.wavelength_A))
    ropts = dict(outlier_sigma=cfg.outlier_sigma, gate_free=tuple(cfg.gate_free))

    # The main fit, the perturbed starts and the permutation nulls are independent once their random
    # draws are made: draw them in the order the serial loop did (starts, then nulls -- same rng,
    # same results), then run all the fits at once in worker processes (serially without them).
    rng = np.random.default_rng(cfg.rng_seed)
    start_crystals = [perturbed_crystal(crystal, rng, shift_A=cfg.start_shift_A) for _ in range(int(cfg.n_starts))]
    perms = [rng.permutation(len(f2)) for _ in range(int(cfg.n_null))]
    jobs = ([(crystal, mopts, ropts, hkl, f2, sig, dom)]
            + [(cr, mopts, ropts, hkl, f2, sig, dom) for cr in start_crystals]
            + [(crystal, mopts, ropts, hkl, f2[pm], sig[pm], dom) for pm in perms])
    from . import accel
    fits = accel.map_processes(_refine_fit_job, jobs) if len(jobs) > 1 else None
    if fits is None:
        fits = [_refine_fit_job(*j) for j in jobs]
    model, res = fits[0]
    main = _result_record(res, model)
    main["atoms"] = _refined_atoms(model, res)
    main["rejected_hkl"] = T.iloc[np.asarray(res.rejected, int)][["h", "k", "l", "domain_label"]].to_dict(orient="records") if len(res.rejected) else []
    _log(log, f"[refine] start model: converged {res.converged} GooF {res.goof:.2f} R1 {res.R1 * 100:.2f} % "
              f"(n {res.n_obs}, par {res.n_par}, rejected {len(res.rejected)})")
    starts = []
    for i, cr in enumerate(start_crystals):
        m_i, r_i = fits[1 + i]
        # res.x are shifts from EACH fit's own start model, so starts are compared on the refined
        # ABSOLUTE positions (a start that converges to the main point differs from it by ~0 Å)
        starts.append({"converged": bool(r_i.converged), "goof": float(r_i.goof), "R1": float(r_i.R1),
                       "xyz": [a["xyz"] for a in _refined_atoms(m_i, r_i)],
                       "xyz_start": [list(map(float, a.fract)) for a in cr.atoms]})
    conv = [s for s in starts if s["converged"]]
    spread = None
    if conv:
        A = crystal.lattice.cartesian_vectors()
        f_main = np.array([a["xyz"] for a in main["atoms"]], float)
        labels = [a["label"] for a in main["atoms"]]

        def _dist(f):                                   # Å from the main result, minimum image
            d = np.asarray(f, float) - f_main
            d -= np.round(d)
            return np.linalg.norm(d @ A, axis=1)
        D_end = np.array([_dist(s_["xyz"]) for s_ in conv])
        D_start = np.array([_dist(s_["xyz_start"]) for s_ in conv])
        spread = {"max_dev_A_by_atom": dict(zip(labels, D_end.max(axis=0).tolist())),
                  "max_start_offset_A_by_atom": dict(zip(labels, D_start.max(axis=0).tolist()))}
    null = []
    for i in range(len(perms)):
        m_n, r_n = fits[1 + len(start_crystals) + i]
        null.append({"converged": bool(r_n.converged), "goof": float(r_n.goof), "R1": float(r_n.R1)})
    verdict = []
    if not res.converged:
        verdict.append(f"NOT converged: {res.reason}")
    if res.goof > 3:
        verdict.append(f"GooF {res.goof:.2f} > 3 (midas-sx halt condition)")
    if res.at_bound:
        verdict.append(f"parameters at a bound: {res.at_bound}")
    if res.null_params:
        verdict.append(f"parameters not determined by the data: {res.null_params}")
    if null and any(n["converged"] and n["R1"] < res.R1 * 1.5 for n in null):
        verdict.append("a permutation-null draw converged with an R1 close to the real one: the data do not constrain the model")
    if starts and len(conv) < len(starts):
        verdict.append(f"{len(starts) - len(conv)} of {len(starts)} perturbed starts did not converge")
    if spread is not None:
        # coordinates (Å) must come back to one point: a start that stays where it was put means the
        # data do not determine that coordinate (the optimiser stops on a flat chi2)
        bad = []
        for a in main["atoms"]:
            sh = a["coord_shifts_A"]
            if not sh:                                  # fully fixed by symmetry
                continue
            tol = max(cfg.start_agree_A, 3.0 * max(float(d["sigma_rescaled"] or 0.0) for d in sh.values()))
            if spread["max_dev_A_by_atom"][a["label"]] > tol:
                bad.append(a["label"])
        spread["disagree"] = bad
        if bad:
            verdict.append(f"perturbed starts end at different points for {bad} (> max({cfg.start_agree_A} Å, 3 sigma_rescaled)): "
                           "the data do not pin these coordinates")
    out = {"main": main, "starts": starts, "start_spread": spread, "null": null, "verdict": verdict or ["passed every gate"],
           "n_reflections": int(len(T)), "domains": names, "config": asdict(cfg), "caveats": list(CAVEATS),
           "start_model": {"cell": [float(crystal.lattice.a), float(crystal.lattice.b), float(crystal.lattice.c),
                                    float(crystal.lattice.alpha), float(crystal.lattice.beta), float(crystal.lattice.gamma)],
                           "space_group": int(crystal.space_group.number),
                           "atoms": [{"label": a.label, "element": a.element, "xyz": list(map(float, a.fract)),
                                      "B_iso": float(a.B_iso)} for a in crystal.atoms]},
           "f2_table": T.assign(F2_calc=res.f2_calc) if len(res.f2_calc) == len(T) else T,
           "seconds": round(time.time() - t0, 1)}
    return out


# ─────────────────────────────────────────────────────────────────────────────
#  inputs from a Solve Cell project, outputs to files / the project
# ─────────────────────────────────────────────────────────────────────────────

def _dataset_name(s: str) -> str:
    return str(s or "entry/data/data").split()[0]


def inputs_from_record(rec: dict, crystal, *, cell="model", sigma_g=None) -> StructureInputs:
    """:class:`StructureInputs` from ``project.read_solve_cell(path)`` and a start model.

    ``cell``: ``"model"`` (the model's cell), ``"refined"`` (mean of the domains' conventional
    cells, put on the model's crystal system) or 6 values."""
    if rec is None or rec.get("ingest") is None:
        raise ValueError("the project has no Solve Cell ingest record")
    idx = rec.get("index")
    if not idx or not idx["meta"].get("domains"):
        raise ValueError("the project has no indexed domain: run Index first")
    ing = rec["ingest"]
    spots = ing["spots_df"].copy()
    if "spot_id" not in spots:
        spots["spot_id"] = np.arange(len(spots))
    meta = ing["meta"]
    fields = meta.get("fields", {})
    mask_cfg = {"low_count_threshold": float(fields.get("low_count", SB.LOW_COUNT_THRESHOLD_DEFAULT)),
                "grow": int(fields.get("mask_grow", SB.MASK_GROW_DEFAULT))}
    if sigma_g is None and fields.get("sigma_g") is not None:
        sigma_g = float(fields["sigma_g"])
    panels = []
    from .pipeline import panel_dir_name
    for key, pm in sorted(meta["panels"].items(), key=lambda kv: int(kv[0])):
        pid = int(pm["panel_id"])
        loader = pm["state"]["loader"]
        arrays = ing["panels"].get(panel_dir_name(pid), {})
        panels.append(SB.PanelScan.from_geometry_rec(pid, loader["path"], pm["geometry_cfg"],
                                                     dataset=_dataset_name(loader.get("dataset")),
                                                     user_mask=arrays.get("mask"), mask_cfg=mask_cfg))
    # candidates = spots not flagged by the material filter, in order (claimed_index is a position in it)
    dia = rec.get("diamond")
    if dia is not None and dia.get("flagged_df") is not None and "is_diamond" in dia["flagged_df"]:
        F = dia["flagged_df"]
        cand_ids = F.loc[~F["is_diamond"].astype(bool), "spot_id"].to_numpy() if "spot_id" in F else \
            spots.spot_id.to_numpy()[~F["is_diamond"].astype(bool).to_numpy()]
    else:
        cand_ids = spots.spot_id.to_numpy()
    domains = []
    for k, (dm, arr) in enumerate(zip(idx["meta"]["domains"], idx["domains"])):
        r = dm["result"]
        ci = np.asarray(arr.get("claimed_index", []), int)
        domains.append({"label": dm.get("label") or f"Domain {k + 1}", "UB": np.asarray(r["UB"], float),
                        "spot_ids": cand_ids[ci] if len(ci) else None,
                        "conventional_cell": r.get("conventional_cell"), "cell": r.get("cell")})
    if isinstance(cell, str) and cell == "refined":
        cells = [d["conventional_cell"] for d in domains if d.get("conventional_cell")]
        crystal = reference_crystal(crystal, np.mean(np.asarray(cells, float), axis=0))
    elif not isinstance(cell, str) and cell is not None:
        crystal = reference_crystal(crystal, cell)
    cuts = {"blob_threshold": float(fields.get("blob_thresh", 15.0)),
            "blob_min_vol": int(fields.get("blob_minvol", 6)),
            "blob_min_frames": int(fields.get("blob_minframes", 2))}
    return StructureInputs(panels=panels, spots=spots, domains=domains, crystal=crystal, sigma_g=sigma_g,
                           ingest_cuts=cuts)


def write_outputs(out_dir, *, recover: Optional[dict] = None, integrate: Optional[dict] = None,
                  refine: Optional[dict] = None, space_group=None) -> dict:
    """CSV / JSON / SHELX .hkl files of the three stages under ``out_dir``. Returns {name: path}."""
    import json
    from pathlib import Path
    from .headless import _json_safe
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    paths = {}

    def _w(name, obj):
        p = out / name
        if isinstance(obj, pd.DataFrame):
            obj.to_csv(p, index=False)
        else:
            p.write_text(json.dumps(_json_safe(obj), indent=1, default=str))
        paths[name] = str(p)

    if recover is not None:
        _w("recover_predictions.csv", recover["predictions"])
        _w("recover_spots.csv", recover["recovered_spots"])
        _w("recover_decoys.csv", recover["decoys"])
        _w("recover_summary.json", {k: recover.get(k) for k in ("summary", "per_panel", "refit", "orientations",
                                                                 "orientation_errors", "profiles", "config")})
    if integrate is not None:
        _w("integrate_summary.json", integrate_summary(integrate))
        plane = integrate.get("chosen_plane")
        for p, r in integrate.get("by_plane", {}).items():
            if "obs" in r:
                _w(f"integrate_obs_plane{float(p):g}.csv", r["obs"])
        if plane is not None:
            from midas_sx.merge import write_hkl
            for name, t in integrate["by_plane"][plane]["tables"].items():
                tag = str(name).replace(" ", "_").replace("|", "_")
                _w(f"merged_{tag}.csv", t["merged"])
                hp = out / f"merged_{tag}.hkl"
                write_hkl(hp, t["merged"])
                paths[hp.name] = str(hp)
    if refine is not None:
        _w("refine_result.json", {k: v for k, v in refine.items() if k != "f2_table"})
        _w("refine_f2_table.csv", refine["f2_table"])
    return paths


def lattice_crossing_status(recover_rec: Optional[dict], label: str, q_2pi: np.ndarray, panel_ids,
                            omega_deg) -> Optional[pd.DataFrame]:
    """What step 6 found at each predicted lattice crossing of one domain (the lattice-points view).

    ``recover_rec``: the recorded recover step (``{"meta", "tables"}``); ``q_2pi`` (N,3) sample-frame q of
    the crossings in 2π/Å, with their ``panel_ids`` and ``omega_deg``. Returns per crossing: the reference
    (conventional) ``H K L``, ``absent`` (systematically absent in the model's space group), ``status``
    (recover status of the same reflection on the same panel, nearest in ω; "" when step 6 has no entry)
    and ``isig``. None when step 6 has not run for this domain (or lacks its orientation / reference)."""
    if not recover_rec:
        return None
    meta = recover_rec.get("meta") or {}
    ori = (meta.get("orientations") or {}).get(label)
    ref = meta.get("reference") or ({"cell": meta.get("reference_cell"),
                                     "space_group": (meta.get("model") or {}).get("space_group")}
                                    if meta.get("reference_cell") else None)
    if not ori or not ref or not ref.get("cell"):
        return None
    from midas_sx.assign import reciprocal_basis
    from midas_hkls import SpaceGroup
    B = reciprocal_basis(SB.lattice_from_cell(ref["cell"]))           # 1/Å per conventional hkl
    U = np.asarray(ori["U"], float)
    q = np.asarray(q_2pi, float) / (2.0 * np.pi)
    H = np.rint(np.linalg.solve(B, U.T @ q.T).T).astype(int)
    out = pd.DataFrame({"H": H[:, 0], "K": H[:, 1], "L": H[:, 2]})
    sgn = ref.get("space_group")
    if sgn:
        sg = SpaceGroup.from_number(int(sgn))
        out["absent"] = [bool(sg.is_systematically_absent(int(h), int(k), int(l))) for h, k, l in H]
    else:
        out["absent"] = False
    P = (recover_rec.get("tables") or {}).get("predictions")
    out["status"], out["isig"] = "", np.nan
    if P is not None and len(P):
        P = P[P["domain"].astype(str) == str(label)]
        idx = {}
        for r in P.itertuples(index=False):
            idx.setdefault((int(r.panel_id), int(r.h), int(r.k), int(r.l)), []).append(r)
        st, isg = [], []
        for (h, k, l), pid, om in zip(H, np.asarray(panel_ids, int), np.asarray(omega_deg, float)):
            cands = idx.get((int(pid), int(h), int(k), int(l)))
            if not cands:
                st.append(""); isg.append(np.nan); continue
            r = min(cands, key=lambda c: abs(float(c.omega) - om))
            st.append(str(r.status)); isg.append(float(r.isig) if r.isig == r.isig else np.nan)
        out["status"], out["isig"] = st, isg
    return out


def export_records(out_dir, records: Dict[str, dict]) -> dict:
    """Files of recorded steps (``{step: {"meta", "tables"}}``, as ``stage_record`` /
    ``project.read_solve_cell_structure`` give): every table as CSV, every meta as JSON, and
    one SHELX ``.hkl`` per merged domain table. Returns {name: path}."""
    import json
    from pathlib import Path
    from .headless import _json_safe
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    paths = {}
    for step, rec in (records or {}).items():
        if not rec:
            continue
        p = out / f"{step}_summary.json"
        p.write_text(json.dumps(_json_safe(rec.get("meta") or {}), indent=1, default=str))
        paths[p.name] = str(p)
        for name, df in (rec.get("tables") or {}).items():
            p = out / f"{step}_{name}.csv"
            df.to_csv(p, index=False)
            paths[p.name] = str(p)
    if records.get("integrate"):
        from midas_sx.merge import write_hkl
        for name, M in tables_from_record(records).items():
            tag = str(name).replace(" ", "_").replace("|", "_")
            hp = out / f"merged_{tag}.hkl"
            write_hkl(hp, M)
            paths[hp.name] = str(hp)
    return paths


def record_stage(project_path, step: str, result: dict, *, extra_meta: Optional[dict] = None) -> str:
    """Write one stage result into the project (``project.write_solve_cell_structure``)."""
    from midas_gui import project
    rec = stage_record(step, result, extra_meta=extra_meta)
    return project.write_solve_cell_structure(project_path, step, meta=rec["meta"], tables=rec["tables"])


def stage_record(step: str, result: dict, *, extra_meta: Optional[dict] = None) -> dict:
    """``{"meta", "tables"}`` of one stage result -- the form the project stores and
    ``project.read_solve_cell_structure`` returns (JSON-safe meta, h5-safe tables)."""
    from .headless import _json_safe
    meta = dict(extra_meta or {})
    if step == "recover":
        meta.update({k: result.get(k) for k in ("summary", "per_panel", "refit", "orientations",
                                                "orientation_errors", "profiles", "config", "reference")})
        tables = {"predictions": result["predictions"], "recovered_spots": result["recovered_spots"],
                  "decoys": result["decoys"]}
    elif step == "integrate":
        meta.update(integrate_summary(result))
        plane = result.get("chosen_plane")
        tables = {}
        if plane is not None:
            r = result["by_plane"][plane]
            tables["obs"] = r["obs"]
            tables["merged"] = pd.concat([t["merged"] for t in r["tables"].values()], ignore_index=True)
            sc = [t["scales"].assign(table=k) for k, t in r["tables"].items() if len(t["scales"])]
            if sc:
                tables["scales"] = pd.concat(sc, ignore_index=True)
    elif step == "refine":
        meta.update({k: v for k, v in result.items() if k != "f2_table"})
        tables = {"f2": result["f2_table"]}
    else:
        raise ValueError(step)
    tables = {k: _table_for_h5(v) for k, v in tables.items() if v is not None and len(v)}
    return {"meta": _json_safe(meta), "tables": tables}


def _table_for_h5(df: pd.DataFrame) -> pd.DataFrame:
    """Plain columns only (bool -> int, object -> str) so the compound dataset writer accepts it."""
    out = df.copy()
    for c in out.columns:
        if out[c].dtype == bool:
            out[c] = out[c].astype(np.int8)
        elif out[c].dtype == object:
            out[c] = out[c].astype(str)
    return out


def recover_from_record(srec: dict) -> Optional[dict]:
    """The part of a recorded recover step the integrate stage needs."""
    r = (srec or {}).get("recover")
    if not r:
        return None
    P = r["tables"].get("predictions", pd.DataFrame())
    if "on_edge" in P:
        P["on_edge"] = P["on_edge"].astype(bool)
    return {"predictions": P, "orientations": r["meta"].get("orientations"),
            "recovered_spots": r["tables"].get("recovered_spots", pd.DataFrame())}


def tables_from_record(srec: dict) -> Dict[str, pd.DataFrame]:
    r = (srec or {}).get("integrate")
    if not r or "merged" not in r["tables"]:
        return {}
    M = r["tables"]["merged"]
    return {str(k): g.drop(columns=["domain"]).reset_index(drop=True) for k, g in M.groupby("domain")}


def _cfg(cls, d):
    d = dict(d or {})
    names = {f.name for f in cls.__dataclass_fields__.values()}
    unknown = sorted(set(d) - names)
    if unknown:
        raise ValueError(f"{cls.__name__}: unknown keys {unknown}")
    for k in ("decoy_shift_frames", "aniso_sites", "fixed_atoms", "gate_free"):
        if k in d and d[k] is not None:
            d[k] = tuple(d[k])
    return cls(**d)


def run_structure_headless(spec: dict, log: Optional[Callable[[str], None]] = None) -> dict:
    """Stages 6-8 on a Solve Cell project. Spec::

        {"project_path": "run.h5",                 # Solve Cell project with an index section
         "model": {"cif": "x.cif"} | {"cell": [...], "space_group": n, "atoms": [...]},
         "cell": "model" | "refined" | [a, b, c, al, be, ga],
         "domains": ["Domain 1", ...] | null,      # default: every domain that indexes on the model cell
         "panels": [1, 2] | null,
         "steps": ["recover", "integrate", "refine"],
         "recover": {RecoverConfig fields}, "integrate": {IntegrateConfig fields}, "refine": {RefineConfig fields},
         "output_dir": "dir" | null, "write_project": true,
         "compute": {"device", "workers", "panel_workers", "processes"} | null}   # see solve_cell.accel

    A step that is not run is read back from the project when a later step needs it."""
    from midas_gui import project
    from .headless import _json_safe
    t0 = time.time()
    out = {"status": "error", "error": None, "steps": {}, "files": {}}
    try:
        if spec.get("compute") is not None:          # device / threads / processes (solve_cell.accel)
            from . import accel
            accel.configure(spec["compute"])
        ppath = spec["project_path"]
        rec = project.read_solve_cell(ppath)
        crystal = load_model(spec["model"])
        inputs = inputs_from_record(rec, crystal, cell=spec.get("cell", "model"))
        if spec.get("domains"):
            want = set(spec["domains"])
            inputs.domains = [d for d in inputs.domains if d["label"] in want]
        if spec.get("panels"):
            want_p = {int(p) for p in spec["panels"]}
            inputs.panels = [p for p in inputs.panels if p.panel_id in want_p]
        out["reference_cell"] = [float(v) for v in (inputs.lattice.a, inputs.lattice.b, inputs.lattice.c,
                                                     inputs.lattice.alpha, inputs.lattice.beta, inputs.lattice.gamma)]
        steps = list(spec.get("steps") or ["recover", "integrate", "refine"])
        write = bool(spec.get("write_project", True))
        srec = rec.get("structure") or {}
        rcv = ig = rf = None
        if "recover" in steps:
            rcv = run_recover(inputs, _cfg(RC.RecoverConfig, spec.get("recover")), log=log)
            out["steps"]["recover"] = _json_safe(rcv["summary"])
            if write:
                record_stage(ppath, "recover", rcv, extra_meta={"reference_cell": out["reference_cell"],
                                                                "model": spec["model"], "cell_mode": spec.get("cell", "model")})
        else:
            rcv = recover_from_record(srec)
        if "integrate" in steps:
            ig = run_integrate(inputs, rcv, _cfg(IntegrateConfig, spec.get("integrate")), log=log)
            out["steps"]["integrate"] = _json_safe({k: v for k, v in integrate_summary(ig).items() if k != "counts"})
            if write:
                record_stage(ppath, "integrate", ig, extra_meta={"reference_cell": out["reference_cell"],
                                                                  "model": spec["model"], "cell_mode": spec.get("cell", "model")})
            tables = chosen_tables(ig)
        else:
            tables = tables_from_record(project.read_solve_cell(ppath).get("structure") if write else srec)
        if "refine" in steps:
            rcfg = _cfg(RefineConfig, spec.get("refine"))
            if rcfg.refine_extinction and not rcfg.wavelength_A:
                rcfg = replace(rcfg, wavelength_A=float(inputs.panels[0].geometry["wavelength_A"]))
            rf = run_refine(inputs.crystal, tables, rcfg, log=log)
            out["steps"]["refine"] = _json_safe({"verdict": rf["verdict"], "main": {k: rf["main"][k] for k in (
                "converged", "goof", "R1", "wR2", "n_obs", "n_par", "n_rejected", "at_bound", "null_params", "atoms")},
                "null": rf["null"], "start_spread": rf["start_spread"]})
            if write:
                record_stage(ppath, "refine", rf, extra_meta={"model": spec["model"], "cell_mode": spec.get("cell", "model")})
        if spec.get("output_dir"):
            out["files"] = write_outputs(spec["output_dir"], recover=rcv if "recover" in steps else None,
                                         integrate=ig, refine=rf)
        out["status"] = "ok"
    except Exception:
        import traceback
        out["error"] = traceback.format_exc()
    out["seconds"] = round(time.time() - t0, 1)
    return out


def main(argv=None) -> int:
    """``python -m midas_gui.solve_cell.structure SPEC.json`` -> JSON summary on stdout."""
    import argparse
    import json
    import sys
    from .headless import _json_safe
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("spec")
    a = ap.parse_args(argv)
    spec = json.loads(open(a.spec).read())
    res = run_structure_headless(spec, log=lambda s: print(s, file=sys.stderr, flush=True))
    print(json.dumps(_json_safe(res), indent=1, default=str))
    return 0 if res["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
