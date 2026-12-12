"""Calibration pipeline layer.

The GUI offers several calibration pipelines, but only ``calibrate()`` and
``first_time_calibrate()`` accept a raw image.  The other pipelines
(``autocalibrate_four_stage`` etc.) take a pre-built ``V1Params`` object plus an
explicit seed, and each returns a *different* result type whose geometry lives in
a different attribute.

This module hides that heterogeneity behind two functions:

* :func:`run_pipeline` — dispatch on a mode string, returning whatever the
  underlying pipeline returns.
* :func:`normalize_result` — convert any pipeline output into a real
  :class:`AutoCalibrationResult`, so the rest of the GUI (spec building, ring
  drawing, paramstest export, results display) never needs to know which
  pipeline ran.

The unpacked-dict → AutoCalibrationResult mapping mirrors the canonical wrapping
in ``midas_calibrate_v2/pipelines/auto.py`` (the body of ``calibrate()``).
"""
from __future__ import annotations

import math
import os
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Optional, Tuple

import numpy as np

import midas_gui._paths  # noqa: F401  (sys.path setup must run before MIDAS imports)
from midas_gui.constants import _SG, _LC, _LATT, _V2_TO_V1, DISTORTION_NAMES, DEFAULT_LSD_UM


def _supported_kwargs(fn, kwargs: dict) -> dict:
    """Drop kwargs the callable ``fn`` doesn't accept, so the GUI stays compatible
    across MIDAS-backend versions whose signatures differ (e.g. midas-calibrate-v2
    0.3.3 has no ``initial_BC_y`` / ``initial_BC_z`` beam-centre seed). If ``fn``
    takes ``**kwargs`` nothing is dropped. Dropped names are logged to stdout (which
    the calibration worker relays to the GUI log)."""
    import inspect
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return dict(kwargs)
    if any(p.kind == p.VAR_KEYWORD for p in params.values()):
        return dict(kwargs)
    out = {k: v for k, v in kwargs.items() if k in params}
    dropped = [k for k in kwargs if k not in params]
    if dropped:
        print(f"[calib] note: {getattr(fn, '__name__', 'callable')}() does not accept "
              f"{', '.join(dropped)} in this backend version — ignoring.")
    return out


# ── Seed ────────────────────────────────────────────────────────────────────────

def _prep_transformed(image: np.ndarray, dark, im_trans: tuple):
    """Apply ``im_trans`` to image + dark once, together, before any seeding
    or solving happens — mirrors ``midas_calibrate_v2.calibrate()``'s own
    internal transform handling (it flips image AND dark, then derives
    NrPixelsY/Z, then seeds, all from the same transformed array).

    Needed only because ``autocalibrate_four_stage`` / ``_bayesian`` /
    ``_joint`` / ``pipelines.single.autocalibrate`` have no native
    ``im_trans`` parameter (see ROADMAP P3-1) — every caller of this helper
    must use its returned ``img``/``dark``/``NY``/``NZ`` for everything
    downstream (seed AND solve), never the original ``image``, or the seed
    and the solve run in two different frames.
    """
    img = image.astype(np.float32)
    dk = dark
    if im_trans:
        from midas_gui.helpers import _apply_im_trans
        img = _apply_im_trans(img, im_trans)
        if dk is not None:
            dk = _apply_im_trans(np.asarray(dk, dtype=np.float32), im_trans)
    NZ, NY = img.shape
    return img, dk, NY, NZ


def backend_calibrant(name: str):
    """Calibrant argument for midas_calibrate_v2 (``calibrate()``/``make_seed()``).

    The backend only knows CeO2/LaB6/Si/Al2O3 by name, so a GUI-defined
    calibrant (custom name or edited lattice) raised ``KeyError: Unknown
    calibrant``. Both entry points also accept a lattice dict, so send the
    GUI's own lattice (Preferences > Calibrants) — one source of truth, custom
    names and values honoured. Unknown-to-GUI names pass through unchanged.
    """
    m = _LATT.get(name)
    if not m:
        return name
    d = {"name": name, "a": m["a"], "sg": int(m["sg"])}
    for k in ("b", "c", "alpha", "beta", "gamma"):
        if k in m:
            d[k] = m[k]
    return d


def calibrant_ring_rows(calibrant: str, *, wavelength: float, pxY: float,
                        pxZ: Optional[float], NY: int, NZ: int,
                        lsd_um: float, bc_y: float, bc_z: float) -> list:
    """The calibrant's ring table exactly as the backend builds it, for the
    "Rings…" picker. One dict per row: ``ring_nr``, ``hkl``, ``d``, ``two_theta``,
    ``radius_px``, ``mult``.

    Built with the backend's own ``build_ring_table`` (not a GUI-side hkl
    expansion) so ``ring_nr`` is the very label ``spec.rings_to_exclude``
    filters on. That label is not a row index: radius-identical reflections are
    merged (CeO2 (333)/(511)), which leaves gaps in the numbering, so a
    re-derived list would disagree with the filter.

    The set of rings depends on the geometry (rings past the detector edge are
    not generated), the labels do not.
    """
    from midas_calibrate.rings import build_ring_table
    v1 = build_v1_params(
        {"BC_y": bc_y, "BC_z": bc_z, "Lsd": lsd_um}, wavelength=wavelength,
        pxY=pxY, pxZ=pxZ, calibrant=calibrant, NY=NY, NZ=NZ, refine={},
        n_iter=1, device="cpu")
    rt = build_ring_table(v1)
    return [dict(ring_nr=int(rt.ring_nr[i]),
                 hkl=(int(rt.h[i]), int(rt.k[i]), int(rt.l[i])),
                 d=float(rt.d_spacing[i]), two_theta=float(rt.two_theta_deg[i]),
                 radius_px=float(rt.r_ideal_px[i]), mult=int(rt.multiplicity[i]))
            for i in range(len(rt))]


def _with_ring_exclusions(spec, v1, rings):
    """``spec`` with ``rings_to_exclude`` set. With no exclusions the spec is
    returned untouched (``None`` stays ``None``, so the backend builds its own
    exactly as before). With some and no spec yet, build the one the backend
    would have built from ``v1`` itself (``spec_from_v1_params``)."""
    if not rings:
        return spec
    if spec is None:
        from midas_calibrate_v2.compat.from_v1 import spec_from_v1_params
        spec = spec_from_v1_params(v1)
    spec.rings_to_exclude = sorted({int(r) for r in rings})
    return spec


def make_seed_safe(image: np.ndarray, wavelength: float, pxY: float,
                   calibrant: str):
    """Run the automatic seeder; return a Seed or None on failure.

    use_diplib=False is mandatory: diplib's median filter segfaults on macOS
    (the package's own one_shot pipeline disables it for the same reason, and a
    native segfault is not catchable by the try/except inside make_seed).
    """
    try:
        from midas_calibrate_v2.seed.auto_seed import make_seed
        return make_seed(image.astype(np.float32), wavelength_A=wavelength,
                         px_um=pxY, calibrant=backend_calibrant(calibrant),
                         use_diplib=False)
    except Exception:
        return None


def _distortion_coeffs(refine: dict) -> set:
    """Resolve which distortion coefficients (v2 names) to refine.

    Prefers the per-coefficient ``distortion_coeffs`` set; falls back to the
    legacy single ``Distortion`` bool (all-or-nothing) for callers that predate
    the per-coefficient dialog.
    """
    coeffs = refine.get("distortion_coeffs")
    if coeffs is not None:
        return set(coeffs)
    return set(DISTORTION_NAMES) if bool(refine.get("Distortion", True)) else set()


def _resolve_seed(manual: Optional[dict], image: np.ndarray, wavelength: float,
                  pxY: float, calibrant: str) -> Optional[dict]:
    """Build a full geometry seed (BC_y, BC_z, Lsd, tx, ty, tz) for the
    v1-native pipelines (``build_v1_params`` needs concrete numbers to start
    from regardless of what's actually being *refined*), mixing whichever
    fields the GUI's per-parameter seed panel enabled with an automatic seed
    for the rest.

    ``manual`` is *sparse*: only keys the user ticked "include in seed" for
    are present (BC_y and BC_z always travel together — the backend has no
    way to seed one without the other). Returns ``None`` only when an
    automatic seed is needed to fill a gap and it fails; callers already
    raise their own "auto-seed failed, enable manual seed" error in that
    case, same as before this function existed.
    """
    manual = manual or {}
    have_bc = "BC_y" in manual and "BC_z" in manual
    have_lsd = "Lsd" in manual
    auto = None
    if not (have_bc and have_lsd):
        auto = make_seed_safe(image, wavelength, pxY, calibrant)
        if auto is None:
            return None
    seed = {
        "BC_y": manual["BC_y"] if have_bc else auto.BC_y,
        "BC_z": manual["BC_z"] if have_bc else auto.BC_z,
        "Lsd":  manual["Lsd"] if have_lsd else auto.Lsd_um,
    }
    for k in ("tx", "ty", "tz"):
        if manual.get(k) is not None:
            seed[k] = float(manual[k])
    if manual.get("distortion"):
        seed["distortion"] = dict(manual["distortion"])
    return seed


#: Parameter-window ("tolerance") fields on ``CalibrationParams``, in the units
#: the dataclass stores them in. ``midas_calibrate/param_vector.py:bounds()``
#: turns each into a hard ``(value - tol, value + tol)`` box constraint on the
#: LM solve, so these are real bounds, not hints — and they apply on *every*
#: crystalline route whether or not anyone sets them, at the defaults below.
TOL_FIELDS = ("tolLsd", "tolBC", "tolTilts", "tolDistortion", "tolWavelength")


def tol_defaults() -> dict:
    """The ``tol*`` defaults actually in force, read off the installed
    ``CalibrationParams`` rather than hardcoded — a backend release that
    retunes them must not leave the GUI displaying stale windows."""
    import dataclasses as dc
    from midas_calibrate.params import CalibrationParams
    out = {}
    for f in dc.fields(CalibrationParams):
        if f.name in TOL_FIELDS:
            out[f.name] = float(f.default)
    return out


def tols_are_default(tols: Optional[dict]) -> bool:
    """True when ``tols`` asks for nothing the backend would not already do."""
    if not tols:
        return True
    defaults = tol_defaults()
    return all(abs(float(v) - defaults[k]) <= 1e-12
               for k, v in tols.items() if k in defaults)


#: How many times a pipeline re-centres its ± windows, as a function of the
#: GUI's "E-M iters". ``None`` where the count is not statically knowable and
#: ``0`` where the windows are not applied at all. See
#: :func:`limit_recentre_rounds`, which resolves these against the *installed*
#: backend rather than trusting the numbers written here.
_RECENTRE_ROUNDS_NOTE = {
    "first_time":   "takes no bounds arguments at all",
    "frozen_point": "is not yet handed the window settings",
    "frozen_point_one_shot": "uses backend windows in Frozen-point; GUI windows "
                             "apply only to the subsequent One-shot stage, "
                             "centred on its Frozen-point seed",
    "joint":        "seeds with a bounded loop and then runs an unbounded "
                    "joint optimisation, so the total is not knowable up front",
}


def _sig_default(fn, name, fallback):
    """One keyword default off an installed backend function's signature."""
    import inspect
    try:
        p = inspect.signature(fn).parameters.get(name)
        if p is not None and p.default is not inspect.Parameter.empty:
            return int(p.default)
    except (TypeError, ValueError):
        pass
    return fallback


def limit_recentre_rounds(mode: str, n_iter: int) -> Optional[int]:
    """How many times ``mode`` re-centres each ± window on the running fit.

    The windows are a per-iteration trust region, not a bound on the answer:
    ``pipelines/single.py`` rebuilds each parameter's bounds around that
    iteration's result before the next LM call ("Bounds move with the
    value"), so a fit that rails travels one full window per round and the
    run's total excursion from the seed is ``rounds × tol``. This is the
    ``rounds``.

    It is emphatically **not** always the GUI's "E-M iters" box. Only
    ``one_shot`` passes that through. ``four_stage`` and ``bayesian`` ignore
    it entirely and run counts fixed in their own signatures, which is why
    those are read off the installed functions here rather than hardcoded —
    the same reasoning as :func:`tol_defaults`.

    Returns ``0`` when the windows are not applied at all, and ``None`` when
    the count cannot be known ahead of the run. Callers must not promise a
    hard cap in either case; :data:`_RECENTRE_ROUNDS_NOTE` says why.
    """
    mode = str(mode or "")
    if mode in ("first_time", "frozen_point"):
        return 0
    if mode == "frozen_point_one_shot":
        return None  # a cap cannot bound the initial Frozen-point search
    if mode == "joint":
        return None
    if mode == "one_shot":
        return max(1, int(n_iter or 1))
    if mode == "tiled_panels":
        # The global windows are re-centred in every stage that frees the
        # globals: one per round plus the final joint stage (the module
        # stages hold the globals fixed).
        from midas_gui.constants import TILED_DEFAULT_ROUNDS
        return max(1, int(n_iter or 1)) * (TILED_DEFAULT_ROUNDS + 1)
    if mode == "four_stage":
        from midas_calibrate_v2.pipelines import autocalibrate_four_stage as f
        return (_sig_default(f, "n_iter_stage1", 2)
                + _sig_default(f, "n_iter_stage2", 3))
    if mode == "bayesian":
        from midas_calibrate_v2.pipelines import autocalibrate_bayesian as f
        return _sig_default(f, "n_iter_map", 5)
    return max(1, int(n_iter or 1))        # unknown mode: the honest guess


def _refine_dict(refine: dict) -> dict:
    """Translate the GUI refine flags into a v1 ``Refine`` dict.

    GUI flags: Lsd, BC, ty, tz, tx, Wavelength, plus distortion selection
    (``distortion_coeffs`` set of v2 harmonic names, or the legacy ``Distortion``
    bool).  Each selected v2 coefficient maps to its v1 ``p0..p14`` slot.
    """
    coeffs = _distortion_coeffs(refine)
    d = {
        "Lsd":        bool(refine.get("Lsd", True)),
        "BC":         bool(refine.get("BC", True)),
        "ty":         bool(refine.get("ty", True)),
        "tz":         bool(refine.get("tz", True)),
        "Wavelength": bool(refine.get("Wavelength", False)),
        "Parallax":   False,
    }
    for i in range(15):
        d[f"p{i}"] = False
    for name in coeffs:
        slot = _V2_TO_V1.get(name)
        if slot is not None:
            d[slot] = True
    return d


def build_v1_params(seed, *, wavelength, pxY, pxZ, calibrant, NY, NZ,
                    refine: dict, n_iter: int, device: str,
                    min_ring_px: float = 120.0, max_ring_px: Optional[float] = None,
                    tols: Optional[dict] = None, eta_bin: Optional[float] = None):
    """Build a CalibrationParams (V1Params) from a seed.

    Mirrors the construction in ``pipelines/auto.py`` — RhoD is the BC-to-farthest
    -corner distance expressed in µm.

    ``tols`` optionally overrides the parameter windows (:data:`TOL_FIELDS`, in
    the dataclass's own units: µm / px / deg / Å). Keys left out keep the
    dataclass default, and ``tols=None`` reproduces the object this built
    before tolerances were plumbed through at all.

    ``eta_bin`` sets the E-step's azimuthal bin (``EtaBinSize``, degrees; the
    cake always spans -180..180). None keeps the dataclass default (5).
    """
    from midas_calibrate.params import CalibrationParams

    bc_y, bc_z = float(seed["BC_y"]), float(seed["BC_z"])
    lsd = float(seed["Lsd"])
    pxZ = pxZ or pxY
    rho_px = math.sqrt(max(bc_y, NY - bc_y) ** 2 + max(bc_z, NZ - bc_z) ** 2)
    if max_ring_px is None:
        max_ring_px = rho_px * 0.97
    a, b, c, alpha, beta, gamma = _LC.get(calibrant, _LC["CeO2"])

    # Optional seed tilts (default 0) and distortion coefficients (v2 harmonic
    # names → v1 p-slots) carried in from a prior calibration result.
    tx = float(seed.get("tx", 0.0)); ty = float(seed.get("ty", 0.0))
    tz = float(seed.get("tz", 0.0))
    p_seed = {f"p{i}": 0.0 for i in range(15)}
    for name, val in (seed.get("distortion") or {}).items():
        slot = _V2_TO_V1.get(name)
        if slot is not None:
            p_seed[slot] = float(val)

    v1 = CalibrationParams(
        NrPixelsY=NY, NrPixelsZ=NZ, pxY=pxY, pxZ=pxZ,
        Lsd=lsd, BC_y=bc_y, BC_z=bc_z, tx=tx, ty=ty, tz=tz,
        Wavelength=wavelength,
        SpaceGroup=_SG.get(calibrant, 225),
        LatticeConstant=(a, b, c, alpha, beta, gamma),
        RhoD=rho_px * pxY, MaxRingRad=max_ring_px, MinRingRad=min_ring_px,
        nIterations=n_iter, Refine=_refine_dict(refine),
        Device=device, Dtype="fp64", **p_seed,
    )
    for name, val in (tols or {}).items():
        if name in TOL_FIELDS and val is not None:
            setattr(v1, name, float(val))
    if eta_bin is not None:
        v1.EtaBinSize = float(eta_bin)
    v1.validate()
    return v1


# ── Normalisation: any pipeline output → AutoCalibrationResult ───────────────────

_PANEL_KEYS = ("panel_delta_yz", "panel_delta_theta", "panel_delta_lsd", "panel_delta_p2")


def _extract_panel_unpacked(unpacked: dict, fix_panel_id: int = 0) -> dict:
    """Pull panel delta tensors out of an unpacked dict (empty if none present),
    with the calibration's gauge applied.

    The calibration forward model zeroes the reference panel's deltas
    (``fix_panel_id``) whatever the stored value is, but the integrator applies
    every row of a PanelShiftsFile as written (``midas_integrate_v2`` passes
    ``fix_panel_id=-1``). A gauge penalty (the expansion constraint) can move
    the stored reference row, so it is zeroed here: what reaches disk is what
    the fit actually used."""
    out = {k: v for k, v in unpacked.items() if k in _PANEL_KEYS}
    if out and fix_panel_id is not None and int(fix_panel_id) >= 0:
        k0 = int(fix_panel_id)
        for name, val in list(out.items()):
            if hasattr(val, "clone") and val.ndim >= 1 and val.shape[0] > k0:
                val = val.detach().clone()
                val[k0] = 0
                out[name] = val
    return out


def _auto_result_from_unpacked(u: dict, *, NY, NZ, pxY, pxZ, wavelength,
                               strain=None, residual_map=None,
                               residual_bin_path=None):
    from midas_calibrate_v2 import AutoCalibrationResult
    pxZ = pxZ or pxY
    distortion = {n: float(u[n]) for n in DISTORTION_NAMES if n in u}
    return AutoCalibrationResult(
        Lsd=float(u["Lsd"]),
        BC_y=float(u["BC_y"]), BC_z=float(u["BC_z"]),
        tx=float(u.get("tx", 0.0)),
        ty=float(u["ty"]), tz=float(u["tz"]),
        distortion=distortion,
        pxY=pxY, pxZ=pxZ, NrPixelsY=NY, NrPixelsZ=NZ,
        wavelength_A=wavelength,
        post_residual_strain_uE=strain,
        residual_corr_map=residual_map,
        residual_corr_bin_path=residual_bin_path,
    )


def _attach_panel_result(result, panel_u: dict, panel_layout: Optional[dict],
                         scratch: Optional[str], stem: str = "") -> None:
    """Attach panel-layout results to ``result`` in a form downstream spec
    building / paramstest export can use directly.

    ``result._panel_unpacked`` (raw tensors, private) already lets the save
    dialog write a companion panel_shifts.txt on demand. That alone isn't
    enough for in-GUI integration (Results-tab preview, Batch Integrate's
    "Use Tab 2 calibration"): those build an IntegrationSpec straight from
    ``result`` with no save step, so the shifts need to already be on disk
    and the panel *grid* (rows/cols/size/gaps — not just the deltas) needs
    to be recorded somewhere too. Writes the file unconditionally (unlike
    residual_corr.bin, which stays in-memory-only when the fit didn't build
    one) since a missing panel correction silently produces the wrong
    geometry, not just a smaller residual. Sets two plain,
    JSON-serializable attributes (``panel_layout`` dict of ints,
    ``panel_shifts_path`` str) so both survive ``_save_json``'s
    underscore-attribute filter.

    Named ``<stem>_panelshifts.txt``, matching what the save dialog already
    does (``tab_calibrate._save_paramstest``) and for the same reason: the
    generic ``panel_shifts.txt`` this used to write meant two fits sharing a
    directory silently overwrote each other's shifts, and a Hydra run with
    four panels in flight raced. The per-run scratch leaf already separates
    them; the name also makes the file self-describing to anyone who goes
    looking.
    """
    if not panel_u or not panel_layout:
        return
    from midas_calibrate_v2.compat.to_v1 import write_panel_shifts_file
    from midas_gui.helpers import session_scratch_dir
    stem = re.sub(r"[^\w.-]", "_", stem or "calib")   # free-form Exp ID upstream
    # `scratch` arrives already resolved and created by helpers.scratch_dir at
    # the caller — do not re-resolve it here, that would nest a second
    # .midas_scratch inside it. Without one, fall back to the process temp dir
    # (cleaned at exit) so "no working directory set" still produces shifts.
    base = Path(scratch) if scratch else Path(session_scratch_dir())
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"{stem}_panelshifts.txt"
    if not scratch:
        print(f"[calibrate] panel shifts written to session scratch ({path}) — "
              f"they won't survive this session. Save .json / Save paramstest, "
              f"or set a Working directory, to keep them.")
    write_panel_shifts_file(panel_u, path)
    result.panel_layout = dict(panel_layout)
    result.panel_shifts_path = str(path)


def tiled_panel_summary(panel_u: dict, panel_layout: Optional[dict],
                        settings: Optional[dict] = None) -> str:
    """Human-readable table of the fitted module shifts (for the log).

    Flags modules at the shift bound (the bound, not the data, set them) and
    modules left exactly at zero (no ring reached them, e.g. under the beam
    stop, or the reference module)."""
    if not panel_u or "panel_delta_yz" not in panel_u or not panel_layout:
        return ""
    dyz = np.asarray(panel_u["panel_delta_yz"].detach().cpu()
                     if hasattr(panel_u["panel_delta_yz"], "detach")
                     else panel_u["panel_delta_yz"], dtype=float)
    dth = panel_u.get("panel_delta_theta")
    dth = (np.asarray(dth.detach().cpu() if hasattr(dth, "detach") else dth,
                      dtype=float) if dth is not None else np.zeros(len(dyz)))
    n_z = int(panel_layout["n_z"])
    bound = float((settings or {}).get("shift_px", 0) or 0)
    ref = int((settings or {}).get("fix_panel_id", 0) or 0)
    lines = ["Module shifts (px; module id = iy*%d + iz, module %d is the "
             "reference):" % (n_z, ref),
             "   id  iy  iz       dY       dZ" + ("    dθ(°)" if np.any(dth) else "")]
    railed, untouched = [], []
    for k, (dy, dz) in enumerate(dyz):
        flag = ""
        if bound > 0 and max(abs(dy), abs(dz)) >= 0.98 * bound:
            flag = "  ← at bound"; railed.append(k)
        elif k == ref:
            flag = "  (reference)"
        elif dy == 0.0 and dz == 0.0:
            flag = "  (no fits)"; untouched.append(k)
        lines.append(f"  {k:3d}  {k // n_z:2d}  {k % n_z:2d}  {dy:+7.3f}  {dz:+7.3f}"
                     + (f"  {dth[k]:+7.4f}" if np.any(dth) else "") + flag)
    rms = float(np.sqrt(np.mean(dyz ** 2)))
    lines.append(f"rms {rms:.3f} px, max |shift| {float(np.abs(dyz).max()):.3f} px"
                 + (f"; {len(railed)} at the ±{bound:g} px bound (widen it)" if railed else "")
                 + (f"; {len(untouched)} without fits kept at 0" if untouched else ""))
    return "\n".join(lines)


def _confirm_residual_bin(result):
    """Null out ``residual_corr_bin_path`` when it names a file nothing wrote.

    ``calibrate()`` mints the path from ``output_dir`` alone
    (``midas_calibrate_v2/pipelines/auto.py:680-683``) and returns it at
    ``:976`` without ever checking the file exists — but it only *builds* the
    map when ``build_residual_corr`` is on (``:702``), and it disables map
    building outright for a multi-panel fit (``:702-703``,
    ``build_residual_corr and panel_layout is None``). The phase-2 path at
    ``:773`` can also give up on too few surviving non-outlier fits. So an
    un-ticked "Build residual map", or any panel-layout run, hands back a
    result pointing at a ``residual_corr.bin`` that was never created.

    That matters because midas_integrate_v2 treats an unreadable
    ``ResidualCorrectionMap`` as fatal rather than ignoring it, so the phantom
    path takes down every integration, cake and pseudo-strain view built from
    an otherwise complete geometry. Worse, it does not stay in memory: it is
    persisted into the project snapshot and exported into paramstest, so one
    bad fit poisons files that outlive the session.

    ``helpers._drop_missing_residual_map`` defends the spec, but by then the
    bad path is already recorded. Clearing it here fixes it at the source, for
    every branch below, and is idempotent for the reroute branch that already
    confirms its own path.

    A map that WAS written can still have been rejected:
    ``single.autocalibrate`` saves the .bin before it measures whether the map
    lowers the strain, and on "residual map did not help ... discarding it"
    returns ``residual_corr_map=None`` with the file left on disk (and
    ``calibrate()`` passes its ``bin_path`` through regardless). Keeping that
    path would apply a map the fit rejected to every integration, JSON save,
    project snapshot and reloaded geometry file, so a fresh result with no
    kept map carries no path either.
    """
    p = getattr(result, "residual_corr_bin_path", None)
    rejected = (hasattr(result, "residual_corr_map")
                and getattr(result, "residual_corr_map") is None)
    if p and (rejected or not os.path.isfile(str(p))):
        try:
            result.residual_corr_bin_path = None
        except AttributeError:      # frozen/slotted result — nothing to fix up
            pass
    return result


def normalize_result(raw, mode: str, *, NY, NZ, pxY, pxZ, wavelength,
                     panel_layout: Optional[dict] = None,
                     scratch: Optional[str] = None, stem: str = "",
                     fix_panel_id: int = 0):
    """Return an AutoCalibrationResult regardless of which pipeline produced raw.

    Every branch's result goes out through :func:`_confirm_residual_bin`; see
    there for why a returned residual-map path cannot be trusted as written.

    When panel_layout was used, the refined panel shifts (panel_delta_yz /
    panel_delta_theta) are attached as ``result._panel_unpacked`` so the save
    dialog can write a companion panel_shifts.txt, and — via
    :func:`_attach_panel_result` — as ``result.panel_layout``/
    ``result.panel_shifts_path`` so in-GUI spec building
    (``helpers._build_spec``) can feed panel corrections to
    ``midas_integrate_v2`` without requiring an explicit save first. For
    one_shot + panel_layout, run_pipeline internally routes through
    autocalibrate_four_stage (which exposes stage2.unpacked); we detect this
    by checking for a ``.stage2`` attribute on the raw result.

    ``fix_panel_id``: the reference module the run held at zero shift
    (``cfg["panel_fix_id"]``); recorded on a multi-panel result as
    ``result.fix_panel_id`` (MIDAS ``FixPanelID``).
    """
    fix = int(getattr(raw, "_fix_panel_id", fix_panel_id) or 0)
    if mode == "first_time":
        fix = 0                      # takes no reference module; always 0
    result = _confirm_residual_bin(_normalize_result_impl(
        raw, mode, NY=NY, NZ=NZ, pxY=pxY, pxZ=pxZ, wavelength=wavelength,
        panel_layout=panel_layout, scratch=scratch, stem=stem, fix_panel_id=fix))
    if getattr(result, "panel_layout", None):
        try:
            result.fix_panel_id = fix
        except AttributeError:
            pass
    return result


def _normalize_result_impl(raw, mode: str, *, NY, NZ, pxY, pxZ, wavelength,
                           panel_layout: Optional[dict] = None,
                           scratch: Optional[str] = None, stem: str = "",
                           fix_panel_id: int = 0):
    """The per-mode conversion itself; see :func:`normalize_result`."""
    if mode == "frozen_point_one_shot":
        result = _normalize_result_impl(
            raw.one_shot, "one_shot", NY=NY, NZ=NZ, pxY=pxY, pxZ=pxZ,
            wavelength=float(raw.one_shot.unpacked.get("Wavelength", raw.wavelength)),
            panel_layout=panel_layout,
            scratch=scratch, stem=stem)
        result._frozen_point_converged = raw.frozen_point.converged
        result._frozen_point_n_iter = raw.frozen_point.n_iter
        result._one_shot_seed = dict(raw.seed, wavelength_A=raw.wavelength)
        return result
    if getattr(raw, "_tiled_trace", None) is not None:
        # run_tiled_panels, reached from "tiled_panels" or One-shot with a
        # module layout ticked.
        strain = getattr(raw, "post_residual_strain_uE", None)
        if strain is None and getattr(raw, "history", None):
            strain = min(h.mean_strain_uE for h in raw.history)
        result = _auto_result_from_unpacked(
            raw.unpacked, NY=NY, NZ=NZ, pxY=pxY, pxZ=pxZ,
            wavelength=wavelength, strain=strain,
            residual_map=getattr(raw, "residual_corr_map", None),
            residual_bin_path=getattr(raw, "_residual_bin_path", None))
        result.im_trans = tuple(getattr(raw, "_im_trans", ()) or ())
        panel_u = _extract_panel_unpacked(raw.unpacked, fix_panel_id)
        if panel_u:
            result._panel_unpacked = panel_u
            _attach_panel_result(result, panel_u, panel_layout, scratch, stem)
        result.iter_history = [
            {"stage": st, "round": k, "strain_uE": v, ("Lsd" if st in ("globals", "joint")
                                                        else "shift_rms_px"): x}
            for st, k, v, x in raw._tiled_trace]
        result._tiled_settings = dict(raw._tiled_settings)
        result._tiled_summary = tiled_panel_summary(panel_u, panel_layout,
                                                    raw._tiled_settings)
        return result
    # one_shot+panel_layout was re-routed through four_stage to expose unpacked
    if mode == "one_shot" and hasattr(raw, "stage2"):
        effective_mode = "four_stage"
    else:
        effective_mode = mode

    if effective_mode == "one_shot":
        # Two different objects arrive here. calibrate() hands back a real
        # AutoCalibrationResult; the reroute through
        # pipelines.single.autocalibrate (run_pipeline takes it for non-default
        # tol*, Lsd/BC held fixed, or only one of ty/tz refined) hands back a v2
        # CalibrationResult — spec + unpacked, with no flat Lsd/BC_y/NrPixelsY
        # fields at all. Returning that unconverted crashed every downstream
        # reader of the geometry (paramstest export first). Detected the same
        # way the four_stage reroute is detected above: by the shape of raw.
        if hasattr(raw, "unpacked") and not hasattr(raw, "Lsd"):
            strain = getattr(raw, "post_residual_strain_uE", None)
            if strain is None and getattr(raw, "history", None):
                strain = raw.history[-1].mean_strain_uE
            result = _auto_result_from_unpacked(
                raw.unpacked, NY=NY, NZ=NZ, pxY=pxY, pxZ=pxZ,
                wavelength=wavelength, strain=strain,
                residual_map=getattr(raw, "residual_corr_map", None),
                residual_bin_path=getattr(raw, "_residual_bin_path", None))
            # run_pipeline pre-flipped the image for this branch, so the frame
            # the geometry was solved in is only recorded on raw._im_trans.
            # The non-rerouted one_shot path gets this natively from
            # calibrate(); without it a rerouted result would integrate in the
            # wrong frame.
            result.im_trans = tuple(getattr(raw, "_im_trans", ()) or ())
            panel_u = _extract_panel_unpacked(raw.unpacked)
            if panel_u:
                result._panel_unpacked = panel_u
                _attach_panel_result(result, panel_u, panel_layout, scratch, stem)
            return result
        return raw   # calibrate() already returns AutoCalibrationResult, no panel data

    if effective_mode == "first_time":
        pv = raw.result
        strain = (pv.history[-1].mean_strain_uE
                  if getattr(pv, "history", None) else None)
        result = _auto_result_from_unpacked(
            pv.unpacked, NY=NY, NZ=NZ, pxY=pxY, pxZ=pxZ,
            wavelength=wavelength, strain=strain)
        panel_u = _extract_panel_unpacked(pv.unpacked, fix_panel_id)
        if panel_u:
            result._panel_unpacked = panel_u
            _attach_panel_result(result, panel_u, panel_layout, scratch, stem)
        return result

    if effective_mode == "four_stage":
        pv = raw.stage2   # final geometry stage (PVCalibrationResult)
        strain = getattr(raw, "stage4_strain_uE", None)
        result = _auto_result_from_unpacked(
            pv.unpacked, NY=NY, NZ=NZ, pxY=pxY, pxZ=pxZ,
            wavelength=wavelength, strain=strain)
        panel_u = _extract_panel_unpacked(pv.unpacked, fix_panel_id)
        if panel_u:
            result._panel_unpacked = panel_u
            _attach_panel_result(result, panel_u, panel_layout, scratch, stem)
        return result

    if effective_mode == "bayesian":
        result = _auto_result_from_unpacked(
            raw.map_unpacked, NY=NY, NZ=NZ, pxY=pxY, pxZ=pxZ, wavelength=wavelength)
        panel_u = _extract_panel_unpacked(raw.map_unpacked, fix_panel_id)
        if panel_u:
            result._panel_unpacked = panel_u
            _attach_panel_result(result, panel_u, panel_layout, scratch, stem)
        lap = getattr(raw, "laplace", None)
        if lap is not None:
            names = list(getattr(lap, "refined_names", []) or [])
            sig = getattr(lap, "sigma_per_dim", None)
            if sig is not None:
                result._laplace_sigma = {n: float(s) for n, s in zip(names, sig)}
        return result

    if effective_mode == "joint":
        result = _auto_result_from_unpacked(
            raw.map_unpacked, NY=NY, NZ=NZ, pxY=pxY, pxZ=pxZ, wavelength=wavelength)
        panel_u = _extract_panel_unpacked(raw.map_unpacked, fix_panel_id)
        if panel_u:
            result._panel_unpacked = panel_u
            _attach_panel_result(result, panel_u, panel_layout, scratch, stem)
        return result

    if effective_mode == "frozen_point":
        pv = raw.res   # final PVCalibrationResult, same shape as first_time/four_stage
        strain = (pv.history[-1].mean_strain_uE
                  if getattr(pv, "history", None) else None)
        result = _auto_result_from_unpacked(
            pv.unpacked, NY=NY, NZ=NZ, pxY=pxY, pxZ=pxZ,
            wavelength=wavelength, strain=strain)
        result._frozen_point_converged = raw.converged
        result._frozen_point_n_iter = raw.n_iter
        return result

    raise ValueError(f"Unsupported pipeline mode for normalisation: {effective_mode}")


def effective_pixel_counts(image: np.ndarray, im_trans) -> tuple:
    """``(NrPixelsY, NrPixelsZ)`` in the frame the pipeline actually solved in.

    Every :func:`run_pipeline` branch fits in the *transformed* frame — either
    because it pre-transforms itself (:func:`_prep_transformed`) or because the
    backend applies ``im_trans`` internally — so the counts handed to
    :func:`normalize_result` have to come from the transformed shape too. Only
    opcode 3 (transpose) changes the shape, and it swaps Y and Z, so an odd
    number of them flips the pair; the mirrors (1, 2) leave it alone.

    Getting this wrong is silent and only bites on a **non-square** detector
    with a transpose active: the fit is fine, but the recorded
    ``NrPixelsY``/``NrPixelsZ`` describe a detector that was never fitted, and
    every downstream consumer of the result (integration spec, paramstest
    export, ring overlays) inherits the mismatch.
    """
    NZ, NY = np.asarray(image).shape
    if tuple(im_trans or ()).count(3) % 2:
        NY, NZ = NZ, NY
    return int(NY), int(NZ)


def tilt_seed_effective(mode: str, *, panel_layout=None, refine: Optional[dict] = None) -> bool:
    """Whether a manual tx/ty/tz seed will actually reach the underlying solver
    for this pipeline/config, mirroring :func:`run_pipeline`'s own branching —
    kept in sync with it deliberately rather than introspected generically,
    since the branch taken (not just the pipeline name) decides this.

    * ``four_stage`` / ``bayesian`` / ``joint`` always seed tilts via
      :func:`build_v1_params` (``CalibrationParams`` takes tx/ty/tz directly).
    * ``one_shot`` seeds tilts the same way when internally routed through
      ``autocalibrate_four_stage`` (``panel_layout`` set) — see the
      corresponding branch in :func:`run_pipeline`. Every other one_shot case
      (full, no, or partial distortion refinement) calls
      ``midas_calibrate_v2.calibrate()`` directly, whose ``initial_tx/ty/tz``
      kwargs are silently dropped by :func:`_supported_kwargs` unless the
      installed backend's signature actually exposes them — checked here at
      call time, not assumed, so this stays correct if a future backend
      release adds them (see QUESTIONS_FOR_COLLEAGUES.md item 1).
    * ``first_time`` never passes a tilt seed to ``first_time_calibrate()``
      at all, regardless of backend version.
    * ``frozen_point`` seeds tilts via :func:`build_v1_params` like the
      other advanced pipelines — ty/tz become the fit's starting point (and
      the iterative wrapper's re-centering anchor), and tx is used as a
      fixed value even though the pipeline never refines it. So a seed is
      genuinely used here, unlike ``first_time``, even though tx itself
      never moves.
    """
    if mode in ("four_stage", "bayesian", "joint", "frozen_point",
                "frozen_point_one_shot", "tiled_panels"):
        return True
    if mode == "first_time":
        return False
    if mode == "one_shot":
        if panel_layout:
            return True
        try:
            import inspect
            from midas_calibrate_v2 import calibrate
            params = inspect.signature(calibrate).parameters
            return all(f"initial_{k}" in params for k in ("tx", "ty", "tz"))
        except Exception:
            return False
    return False


# ── Dispatch ─────────────────────────────────────────────────────────────────────

def _first_time_max_ring_rad(manual: Optional[dict], NY, NZ) -> Optional[float]:
    """``max_ring_rad_px`` for ``first_time_calibrate``, or ``None`` to leave
    the backend's own default alone.

    That default is the beam-centre-to-*nearest-edge* distance
    (``pipelines/first_time.py``: ``min(bc_y, ny-bc_y, bc_z, nz-bc_z) * 0.95``),
    which silently assumes the beam lands **on** the detector. A panel offset
    from the beam — the normal arrangement when the rings of interest are
    corner arcs, and every Hydra panel — puts the centre outside the frame, so
    one of those terms is negative and ``CalibrationParams.validate()`` raises
    ``ValueError: MaxRingRad must be positive (px)`` before the fit begins.
    Measured at 1-ID: BC (2384.7, 2182.7) on a 2048x2048 frame gives
    ``2048 - 2384.7 = -336.7``.

    Substituted only when the backend's default would be unusable, so every
    on-detector geometry keeps the value it has always had. The replacement is
    the BC-to-farthest-*corner* distance, which is the only meaningful maximum
    once the centre is off-frame and is already what the integration path uses
    for an automatic RMax.

    A centre just *inside* an edge is the same hazard without the exception —
    a tiny positive window that quietly searches almost no rings — so that is
    warned about rather than overridden.
    """
    if not manual or "BC_y" not in manual or "BC_z" not in manual:
        return None          # auto-seeded: the backend picks its own BC too
    try:
        bc_y, bc_z = float(manual["BC_y"]), float(manual["BC_z"])
        ny, nz = int(NY or 0), int(NZ or 0)
    except (TypeError, ValueError):
        return None
    if ny <= 0 or nz <= 0:
        return None
    backend_default = min(bc_y, ny - bc_y, bc_z, nz - bc_z) * 0.95
    if backend_default > 0:
        if backend_default < 0.1 * max(ny, nz):
            print(f"[calib] NOTE: the beam centre is {backend_default / 0.95:.0f} px "
                  f"from the nearest detector edge, so 'First-time' will search "
                  f"rings only out to {backend_default:.0f} px. If the rings you "
                  f"need lie beyond that, use One-shot or Four-stage.")
        return None
    from midas_gui.helpers import rmax_corner_px
    rr = rmax_corner_px(bc_y, bc_z, ny, nz)
    print(f"[calib] NOTE: beam centre ({bc_y:.1f}, {bc_z:.1f}) lies outside the "
          f"{ny}x{nz} frame, so 'First-time' default MaxRingRad "
          f"(BC-to-nearest-edge) is negative. Using BC-to-farthest-corner "
          f"= {rr:.0f} px instead.")
    return rr


def run_pipeline(mode: str, image: np.ndarray, dark, cfg: dict):
    """Run the requested calibration pipeline.

    cfg keys: wavelength, pxY, pxZ, calibrant, refine (dict), n_iter,
    lm_max_iter, device, build_residual_corr, im_trans, output_dir, and an
    optional manual seed {"BC_y","BC_z","Lsd"}.

    Returns the raw pipeline result; call :func:`normalize_result` on it.
    """
    wavelength = cfg["wavelength"]
    pxY        = cfg["pxY"]
    pxZ        = cfg.get("pxZ")
    calibrant  = cfg["calibrant"]
    refine     = cfg.get("refine", {})
    n_iter     = int(cfg.get("n_iter", 4))
    lm_iter    = int(cfg.get("lm_max_iter", 200))
    device     = cfg.get("device", "cpu")
    im_trans   = tuple(cfg.get("im_trans", ()))
    manual     = cfg.get("manual_seed")   # None or {"BC_y","BC_z","Lsd"}
    tols       = cfg.get("tols")          # None or a subset of TOL_FIELDS
    eta_bin    = fit_eta_bin(cfg)         # None = backend default (5 deg)
    fix_id     = int(cfg.get("panel_fix_id", 0) or 0)
    # Ring numbers (backend ``ring_nr``) the user unticked in "Rings…". Empty =
    # every ring, which leaves every branch below byte-for-byte as it was.
    rings_excl = sorted({int(r) for r in (cfg.get("rings_to_exclude") or ())})
    NZ, NY     = image.shape
    panel_layout = _build_panel_layout(cfg.get("panel_layout"))

    if mode == "frozen_point_one_shot":
        print("[calib] Stage 1/2: Frozen-point", flush=True)
        frozen = run_pipeline("frozen_point", image, dark, cfg)
        if not frozen.converged:
            raise RuntimeError(
                "Frozen-point did not converge; One-shot stage was not started.")
        u = frozen.res.unpacked
        seed = {k: float(u[k]) for k in ("Lsd", "BC_y", "BC_z", "tx", "ty", "tz")}
        seed["distortion"] = {n: float(u[n]) for n in DISTORTION_NAMES if n in u}
        # Both stages receive the same raw frame/dark and transform codes.
        # Frozen-point's fitted values already live in transformed coordinates.
        next_cfg = dict(cfg, manual_seed=seed,
                        wavelength=float(u.get("Wavelength", wavelength)),
                        _seeded_refinement=True)
        print("[calib] Stage 2/2: One-shot seeded from Frozen-point "
              "(geometry and distortion)", flush=True)
        final = run_pipeline("one_shot", image, dark, next_cfg)
        return SimpleNamespace(frozen_point=frozen, one_shot=final,
                               wavelength=next_cfg["wavelength"], seed=seed)

    if mode == "tiled_panels":
        return run_tiled_panels(image, dark, cfg)

    if mode == "one_shot":
        if panel_layout is not None:
            # A module layout means a tiled detector, and there is exactly one
            # route that calibrates one correctly (see run_tiled_panels). This
            # used to go through autocalibrate_four_stage with +/-3 px /
            # +/-1 deg shifts, which on the 1-ID-E Pilatus 2M gave 814-846 ue
            # held-out and Lsd 0.3 mm off (DECISIONS 2026-12-10).
            print("[calib] note: Multi-panel is ticked, so One-shot runs the "
                  "Multi-panel (tiled detector) pipeline.", flush=True)
            return run_tiled_panels(image, dark, cfg)

        # Three things calibrate() structurally cannot express, all fixed the
        # same way: route through the lower-level single-pass routine that
        # four_stage / bayesian / joint already use, driven by a GUI-built
        # CalibrationParams.
        coeffs = _distortion_coeffs(refine)
        reroute = []
        if cfg.get("_seeded_refinement"):
            reroute.append("refinement from the Frozen-point solution")
        elif manual and manual.get("distortion"):
            reroute.append("distortion seed")
        # A distortion subset used to be rerouted too, on the grounds that
        # refine_distortion was an all-or-nothing bool. It is not: the kwarg is
        # Union[bool, str, Sequence[str]], so a partial selection reaches
        # calibrate() exactly as ticked (see the refine_distortion comment
        # below). Rerouting for it would cost STAGE-1 for nothing.
        if bool(refine.get("ty", True)) != bool(refine.get("tz", True)):
            # calibrate() takes one refine_tilts bool for both, which the GUI
            # has to compute as (ty or tz) — so refining exactly one of them is
            # not expressible and would silently refine both.
            reroute.append("only one of ty/tz refined")
        if not (refine.get("Lsd", True) and refine.get("BC", True)):
            # auto.py:619 hardcodes Refine={"Lsd": True, "BC": True, ...} and
            # there is no kwarg to change it, so on the plain path unchecking
            # either does nothing at all — the fit refines them regardless.
            held = [n for n in ("Lsd", "BC") if not refine.get(n, True)]
            reroute.append(f"{'/'.join(held)} held fixed")
        if not tols_are_default(tols):
            # calibrate() builds its own CalibrationParams, so its tol* windows
            # are always the dataclass defaults.
            reroute.append("non-default parameter limits")
        if rings_excl:
            # calibrate() has no rings_to_exclude kwarg; only a spec carries it.
            reroute.append("ring exclusions")
        if reroute:
            print(f"[calib] note: routing one_shot through "
                  f"pipelines.single.autocalibrate — calibrate() cannot express "
                  f"{', '.join(reroute)}. This skips its STAGE-1 "
                  f"multi-hypothesis Lsd search, so the seed is used as given.")
            img, dk, pNY, pNZ = _prep_transformed(image, dark, im_trans)
            seed = _resolve_seed(manual, img, wavelength, pxY, calibrant)
            if seed is None:
                raise RuntimeError(
                    "Auto-seed failed for one_shot with "
                    + ", ".join(reroute) + ". Enable manual seed "
                    "(Pick BC / Pick Ring + Lsd) and retry.")
            v1 = build_v1_params(
                seed, wavelength=wavelength, pxY=pxY, pxZ=pxZ, calibrant=calibrant,
                NY=pNY, NZ=pNZ, refine=refine, n_iter=n_iter, device=device,
                tols=tols, eta_bin=eta_bin)
            build_rc = bool(cfg.get("build_residual_corr", True))
            bin_path = None
            if build_rc and cfg.get("scratch_dir"):
                # Already created and writability-checked by helpers.scratch_dir
                # at the caller; just name the file inside it.
                bin_path = str(Path(cfg["scratch_dir"]) / "residual_corr.bin")
            from midas_calibrate_v2.pipelines.single import autocalibrate
            raw = autocalibrate(
                v1, img, dark=dk, n_iter=n_iter, lm_max_iter=lm_iter,
                device=device, verbose=True,
                build_residual_corr=build_rc,
                residual_corr_path=bin_path,
                spec=_with_ring_exclusions(None, v1, rings_excl))
            # bin_path is only where autocalibrate would *put* a residual map,
            # decided before it runs. It writes one only if it actually builds
            # one, and it gives up quietly on too few non-outlier fits
            # (single.py:322-345). Recording the path regardless hands
            # integration a ResidualCorrectionMap that isn't on disk, and
            # midas_integrate_v2 hard-fails on an unreadable map rather than
            # ignoring it — so confirm the file before claiming it.
            import os as _os
            raw._residual_bin_path = (        # no .bin field on CalibrationResult
                bin_path if bin_path and _os.path.isfile(bin_path) else None)
            raw._im_trans = im_trans             # ditto; see normalize_result
            return raw

        from midas_calibrate_v2 import calibrate
        kwargs = dict(
            wavelength=wavelength, pxY=pxY, dark=dark,
            calibrant=backend_calibrant(calibrant),
            # Scratch, not the working directory: calibrate() writes both
            # residual_corr.bin and a generically-named calibration.json here
            # (pipelines/auto.py:680-683, :921-955), neither of them asked for.
            output_dir=cfg.get("scratch_dir"),
            build_residual_corr=bool(cfg.get("build_residual_corr", True)),
            n_iter=n_iter, lm_max_iter=lm_iter, device=device, verbose=True,
            refine_tilts=bool(refine.get("ty", True) or refine.get("tz", True)),
            # calibrate() accepts a bool OR an explicit list of v2 coefficient
            # names (Union[bool, str, Sequence[str]] — see
            # forward.distortion.resolve_distortion_block, which it calls
            # internally): a partial selection reaches the fit exactly as
            # ticked, instead of being widened to "refine all 15" the way a
            # bare bool would. ``coeffs`` is already empty exactly when the
            # "Distortion" checkbox is off (see _distortion_coeffs).
            refine_distortion=(sorted(coeffs) if coeffs else False),
        )
        if eta_bin is not None:
            kwargs["eta_bin_size"] = eta_bin
        if pxZ:
            kwargs["pxZ"] = pxZ
        if im_trans:
            kwargs["im_trans"] = im_trans
        # BC + Lsd seed must be supplied together (see bugs_and_fixes Bug 5)
        if manual:
            have_bc = "BC_y" in manual and "BC_z" in manual
            if have_bc:
                kwargs["initial_BC_y"] = manual["BC_y"]
                kwargs["initial_BC_z"] = manual["BC_z"]
            if "Lsd" in manual:
                kwargs["initial_Lsd"] = manual["Lsd"]
            elif have_bc:
                # BC_guess (BC_y+BC_z) bypasses calibrate()'s own auto-seeder
                # entirely, Lsd included — so BC-only seeding would otherwise
                # silently start Lsd from the library's 1 m nominal. Auto-seed
                # once here just for a plausible Lsd instead.
                auto = make_seed_safe(image, wavelength, pxY, calibrant)
                if auto is not None and auto.Lsd_um:
                    kwargs["initial_Lsd"] = auto.Lsd_um
            # Seed tilts only if the installed calibrate() exposes them
            # (_supported_kwargs drops any it does not accept).
            for k in ("tx", "ty", "tz"):
                if manual.get(k) is not None:
                    kwargs[f"initial_{k}"] = float(manual[k])
        # auto.calibrate currently drops its full covariance before returning.
        # Retain the original calculation for the project's attempt archive.
        from midas_gui.calib_uncertainty import (
            capture_one_shot_uncertainty, uncertainty_snapshot,
        )
        with capture_one_shot_uncertainty() as uncertainty:
            result = calibrate(image, **_supported_kwargs(calibrate, kwargs))
        result._uncertainty = uncertainty_snapshot(result, mode, uncertainty)
        return result

    if mode == "first_time":
        from midas_calibrate_v2.pipelines import first_time_calibrate
        if not tols_are_default(tols):
            # first_time_calibrate() takes neither a CalibrationParams nor any
            # tol* kwarg — it has its own tilt_prior_deg/half_window_px knobs
            # on a different footing. Say so rather than accepting limits and
            # quietly ignoring them.
            print("[calib] WARNING: parameter limits are ignored by the "
                  "'First-time' pipeline — it takes no bounds arguments. Use "
                  "One-shot, Four-stage, Bayesian or Joint-cake for bounded "
                  "refinement.")
        if rings_excl:
            print("[calib] WARNING: ring exclusions are ignored by the "
                  "'First-time' pipeline — it builds its own ring list and "
                  "takes no spec. Use One-shot, Four-stage, Bayesian or "
                  "Joint-cake to exclude rings.")
        if eta_bin is not None:
            print(f"[calib] WARNING: the fit η bin ({eta_bin:g}°) is ignored by "
                  "the 'First-time' pipeline — it builds its own parameters "
                  "with a fixed 5° bin.")
        if panel_layout is not None and fix_id:
            print(f"[calib] WARNING: fixed panel {fix_id} is ignored by the "
                  "'First-time' pipeline — it always holds module 0.")
        a, b, c, alpha, beta, gamma = _LC.get(calibrant, _LC["CeO2"])
        kwargs = dict(
            lattice=(a, b, c, alpha, beta, gamma),
            space_group=_SG.get(calibrant, 225),
            wavelength_A=wavelength,
            pixel_size_um=pxY,
            n_pixels_y=NY, n_pixels_z=NZ,
            lsd_initial_guess_um=((manual or {}).get("Lsd", DEFAULT_LSD_UM)),
            bc_initial_guess=((manual["BC_y"], manual["BC_z"])
                              if manual and "BC_y" in manual and "BC_z" in manual
                              else None),
            dark=dark,
            # first_time_calibrate registers + refines panel shifts correctly
            # on its own (unlike four_stage/bayesian/joint below, which need
            # an explicit panel-aware spec) — it just needs the layout passed.
            panel_layout=panel_layout,
        )
        rr = _first_time_max_ring_rad(manual, NY, NZ)
        if rr is not None:
            kwargs["max_ring_rad_px"] = rr
        # Native im_trans since midas_calibrate_v2 0.15.0: the backend flips
        # image, dark and panel_mask together and re-derives n_pixels_y/z from
        # the transformed shape, so this branch hands over the RAW frame and
        # the codes — exactly like the calibrate() path above — and must NOT
        # pre-flip via _prep_transformed, which would apply the transform
        # twice (silently: a double flip looks like a valid image).
        #
        # Before 0.15.0 this branch passed no transform at all and no error
        # was raised, so a first_time calibration on a flipped detector simply
        # ran in the wrong frame and returned a confident wrong geometry.
        # Passed unguarded rather than through _supported_kwargs on purpose:
        # if the installed backend is too old to accept it, a loud TypeError
        # is the right outcome — silently dropping it is the exact bug above.
        if im_trans:
            kwargs["im_trans"] = im_trans
        return first_time_calibrate(image, **kwargs)

    if mode == "four_stage":
        from midas_calibrate_v2.pipelines import autocalibrate_four_stage
        img, dk, pNY, pNZ = _prep_transformed(image, dark, im_trans)
        seed = _resolve_seed(manual, img, wavelength, pxY, calibrant)
        if seed is None:
            raise RuntimeError(
                "Auto-seed failed for four-stage pipeline. "
                "Enable manual seed (Pick BC / Pick Ring + Lsd) and retry.")
        v1 = build_v1_params(
            seed, wavelength=wavelength, pxY=pxY, pxZ=pxZ, calibrant=calibrant,
            NY=pNY, NZ=pNZ, refine=refine, n_iter=n_iter, device=device,
            tols=tols, eta_bin=eta_bin)
        spec = _with_ring_exclusions(
            _panel_spec(v1, panel_layout, fix_id) if panel_layout is not None else None,
            v1, rings_excl)
        return autocalibrate_four_stage(v1, img, dark=dk, device=device,
                                        panel_layout=panel_layout, spec=spec,
                                        verbose=True)

    if mode in ("bayesian", "joint"):
        img, dk, pNY, pNZ = _prep_transformed(image, dark, im_trans)
        v1 = _seed_and_v1(img, wavelength, pxY, pxZ, calibrant, pNY, pNZ,
                          refine, n_iter, device, manual, tols=tols,
                          eta_bin=eta_bin)
        spec = _with_ring_exclusions(
            _panel_spec(v1, panel_layout, fix_id) if panel_layout is not None else None,
            v1, rings_excl)
        if mode == "bayesian":
            from midas_calibrate_v2.pipelines import autocalibrate_bayesian
            return autocalibrate_bayesian(v1, img, mode="laplace", dark=dk,
                                          panel_layout=panel_layout, spec=spec)
        from midas_calibrate_v2.pipelines import autocalibrate_joint
        return autocalibrate_joint(v1, img, dark=dk, panel_layout=panel_layout,
                                   spec=spec)

    if mode == "frozen_point":
        # No native panel_layout support, unlike every other advanced
        # pipeline above: autocalibrate_frozen_point's residual_fn does not
        # pass panel_layout/panel_idx through to pseudo_strain_residual, so
        # a tiled detector would silently be fitted as a single panel.
        if panel_layout is not None:
            raise RuntimeError(
                "Frozen-point (high-tilt) does not support Multi-panel "
                "detectors yet. Uncheck 'Multi-panel' or choose a "
                "different pipeline.")
        img, dk, pNY, pNZ = _prep_transformed(image, dark, im_trans)
        if dk is not None:
            # point_pick() takes no dark argument (only a boolean mask), so
            # subtract it here — every other branch above hands dark to the
            # backend natively instead.
            img = np.clip(img - dk.astype(np.float32), 0, None)
        # Distortion Refine flags reach the backend's final refit after its
        # geometry search. The iterative search replaces geometry bounds
        # with its own bounds_* windows; forwarding v1.tol* alone would not
        # make GUI windows apply. Keep this gap explicit until both are wired.
        if not tols_are_default(tols):
            print("[calib] WARNING: the parameter-window (±) settings are "
                  "not yet forwarded to the 'Frozen-point (high-tilt)' "
                  "pipeline — it runs with default bounds instead. Use "
                  "One-shot for a "
                  "bounded refinement with your chosen window.")
        if rings_excl:
            print("[calib] WARNING: ring exclusions are not forwarded to the "
                  "'Frozen-point (high-tilt)' pipeline — "
                  "iterate_frozen_point_until_stable builds its own spec each "
                  "iteration and takes none, so every ring is used. Use "
                  "One-shot to exclude rings.")
        if eta_bin is not None:
            print(f"[calib] note: the fit η bin ({eta_bin:g}°) does not apply "
                  "to 'Frozen-point (high-tilt)' — it picks ring points "
                  "directly instead of fitting an (η, R) cake.")
        v1 = _seed_and_v1(img, wavelength, pxY, pxZ, calibrant, pNY, pNZ,
                          refine, n_iter, device, manual)
        if device != "cpu":
            print(f"[calib] note: Frozen-point (high-tilt) always runs on "
                  f"CPU — ignoring device={device!r}.")
        try:
            from midas_calibrate_v2.pipelines import iterate_frozen_point_until_stable
        except ImportError as e:      # backend older than the pipeline's release
            from importlib.metadata import PackageNotFoundError, version
            try:
                have = version("midas-calibrate-v2")
            except PackageNotFoundError:
                have = "unknown"
            raise RuntimeError(
                "Frozen-point (high-tilt) needs the frozen-point pipeline from "
                f"midas-calibrate-v2, which the installed {have} does not "
                "provide. Upgrade the backend, or choose a different pipeline."
            ) from e
        return iterate_frozen_point_until_stable(v1, img, lm_max_iter=lm_iter,
                                                 verbose=True)

    raise ValueError(f"Unknown pipeline mode: {mode}")


def _transform_mask(mask, im_trans):
    """``mask`` (raw orientation) brought into the ``im_trans`` frame."""
    if mask is None:
        return None
    m = np.asarray(mask) != 0
    if im_trans:
        from midas_calibrate_v2.io.transforms import apply_im_trans
        m = np.asarray(apply_im_trans(m.astype(np.uint8), None, None, im_trans)[0]) != 0
    return m


def tiled_peak_width_um(px_um: float, shift_px: float) -> float:
    """E-step radial window (full width, um) for a tiled-detector fit: the
    ring core (+/-2.5 px) plus the module-shift bound on each side, never
    below the backend's 800 um. 1548 um for a Pilatus at +/-2 px."""
    return max(800.0, 2.0 * (float(shift_px) + 2.5) * float(px_um))


def fit_eta_bin(cfg: dict) -> Optional[float]:
    """The fit's azimuthal bin (deg) from ``cfg["eta_bin_size"]``, or None
    (= the backend default, 5) when unset or invalid."""
    v = cfg.get("eta_bin_size")
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if 0 < v <= 360 else None


def check_fix_panel_id(fix_id, n_panels: int) -> int:
    """``fix_id`` as an int, or a clear error when it names no module."""
    k = int(fix_id or 0)
    if not 0 <= k < int(n_panels):
        raise RuntimeError(
            f"Fixed panel {k} does not exist: the module grid has {n_panels} "
            f"modules (ids 0-{n_panels - 1}, id = iy*NZ + iz).")
    return k


def _swap_perm(n: int, k: int):
    perm = list(range(n))
    perm[0], perm[k] = k, 0
    return perm


def layout_with_reference(layout, k: int):
    """``layout`` with module ids 0 and ``k`` swapped (index mask and centre
    table), so a fit that always holds id 0 holds physical module ``k``.

    The swap is the only change: each pixel keeps its own module's centre and
    shift, just under the other id. ``k == 0`` returns ``layout`` itself."""
    if not k:
        return layout
    import dataclasses
    import torch
    n_y, n_z = layout.n_panels_y, layout.n_panels_z
    perm = torch.tensor(_swap_perm(n_y * n_z, k))
    idx = layout.panel_index_mask.clone()
    a, b = idx == 0, idx == k
    idx[a], idx[b] = k, 0
    return dataclasses.replace(
        layout, panel_index_mask=idx,
        panel_centers_y=layout.panel_centers_y.reshape(-1)[perm].reshape(n_y, n_z),
        panel_centers_z=layout.panel_centers_z.reshape(-1)[perm].reshape(n_y, n_z))


def relabel_panel_unpacked(unpacked: dict, k: int) -> dict:
    """Per-module arrays fitted on :func:`layout_with_reference` put back in
    physical module order (the swap is its own inverse)."""
    out = dict(unpacked)
    for key in _PANEL_KEYS:
        v = out.get(key)
        if v is not None and getattr(v, "shape", ()) and v.shape[0] > k:
            out[key] = v[_swap_perm(v.shape[0], k)]
    return out


def run_tiled_panels(image: np.ndarray, dark, cfg: dict):
    """Calibrate a tiled detector (Pilatus, EIGER): global geometry, then
    per-module rigid shifts, alternated for ``panel_rounds`` rounds, then
    (``panel_joint``, default on) one stage refining both together.

    Every round is two locked stages through
    ``midas_calibrate_v2.pipelines.single.autocalibrate``:

    1. **globals** (Lsd, BC, tilts, distortion as ticked) with the module
       shifts held at their current values (zero in round 1);
    2. **modules** (``panel_delta_yz`` per module, +/-``panel_shift_px``;
       ``panel_delta_theta`` only if ``panel_rot_deg`` > 0) with every global
       frozen.

    This is ``calibrate(panel_mode="shift")``'s scheme (the C
    AutoCalibrateZarr's locked panel stage), which ``calibrate()`` runs once
    and then discards the shifts; here they are kept and the two stages are
    alternated as a warm start for the final joint stage (alternation
    alone creeps where tilt and the module field trade off). Why not
    ``autocalibrate_four_stage``, the manual's recipe:
    its E-step (``single_pv._bake_fits_to_dataset``) un-shifts the fitted
    points by the CURRENT module shifts although the cake it fitted was built
    without them (``midas_calibrate.estep.integrate_cake`` takes no panel
    information), so every outer iteration fits the module offsets again on
    top of the previous ones. On the 1-ID-E Pilatus 2M CeO2 set that route
    made held-out strain worse than no panels at all (99-178 ue vs 93-104),
    and the GUI's earlier +/-3 px / +/-1 deg four_stage route gave 814-846 ue
    with Lsd 0.3 mm off; this one gives 32 ue (CeO2, other frames) and 55 ue
    (LaB6). ``single.autocalibrate`` bakes fit points without any panel
    inverse, which is the correct construction for a panel-unaware cake.

    The module gaps (from the layout) and the user mask are passed to the
    backend as a real mask (excluded from every cake cell), not zeroed.

    cfg: as :func:`run_pipeline`, plus ``panel_layout`` (required),
    ``panel_shift_px``, ``panel_rot_deg``, ``panel_rounds``, ``panel_joint``,
    ``panel_fix_id`` (the reference module held at zero shift), and the private
    ``_mask`` array (raw orientation) set by ``calib_cli``.
    """
    from midas_gui.constants import (
        TILED_DEFAULT_SHIFT_PX, TILED_DEFAULT_ROT_DEG, TILED_DEFAULT_ROUNDS)
    layout_cfg = cfg.get("panel_layout")
    if not layout_cfg:
        raise RuntimeError(
            "The Multi-panel (tiled detector) pipeline needs the module layout: "
            "tick 'Multi-panel detector' and set panels / size / gap (or pick a "
            "detector preset).")
    wavelength = cfg["wavelength"]
    pxY, pxZ = cfg["pxY"], cfg.get("pxZ")
    calibrant = cfg["calibrant"]
    refine = cfg.get("refine", {})
    n_iter = int(cfg.get("n_iter", 4))
    lm_iter = int(cfg.get("lm_max_iter", 200))
    device = cfg.get("device", "cpu")
    im_trans = tuple(cfg.get("im_trans", ()))
    tols = cfg.get("tols")
    rings_excl = sorted({int(r) for r in (cfg.get("rings_to_exclude") or ())})
    shift_px = float(cfg.get("panel_shift_px", TILED_DEFAULT_SHIFT_PX))
    rot_deg = float(cfg.get("panel_rot_deg", TILED_DEFAULT_ROT_DEG))
    rounds = max(1, int(cfg.get("panel_rounds", TILED_DEFAULT_ROUNDS)))
    joint = bool(cfg.get("panel_joint", True))
    eta_bin = fit_eta_bin(cfg)

    img, dk, NY, NZ = _prep_transformed(image, dark, im_trans)
    layout = _build_panel_layout(layout_cfg)
    n_panels = layout.n_panels()
    fix_id = check_fix_panel_id(cfg.get("panel_fix_id", 0), n_panels)
    # single.autocalibrate always holds module 0 (it never passes
    # spec.fix_panel_id on to the forward model), so another reference module
    # is fitted by relabelling: the fit sees module fix_id as id 0 and vice
    # versa, and the result is relabelled back below (see
    # layout_with_reference). The gaps mask comes from the real layout.
    fit_layout = layout_with_reference(layout, fix_id)
    gaps = panel_gap_mask(layout_cfg, img.shape)
    user_mask = _transform_mask(cfg.get("_mask"), im_trans)
    mask = gaps | (user_mask if user_mask is not None else False)
    # Sentinels (Pilatus -1/-2, EIGER 2^32-1) are also masked by the backend's
    # E-step from the raw image/dark; listing the negative ones here too keeps
    # them out of the seeder, which sees the dark-subtracted frame.
    mask = mask | (np.asarray(img) < 0)
    if dk is not None:
        mask = mask | (np.asarray(dk) < 0)
    print(f"[calib] tiled detector: {layout.n_panels_y} x {layout.n_panels_z} "
          f"modules of {layout.panel_size_y} x {layout.panel_size_z} px; "
          f"{int(gaps.sum())} gap px + {int(mask.sum() - gaps.sum())} other "
          f"masked px; module shift +/-{shift_px:g} px, rotation "
          f"{'+/-%g deg' % rot_deg if rot_deg > 0 else 'off'}, {rounds} round(s), "
          f"fixed (reference) module {fix_id}",
          flush=True)

    clean = np.clip(np.asarray(img, dtype=np.float32)
                    - (np.asarray(dk, dtype=np.float32) if dk is not None else 0.0),
                    0, None)
    clean[mask] = 0.0
    seed = _resolve_seed(cfg.get("manual_seed"), clean, wavelength, pxY, calibrant)
    if seed is None:
        raise RuntimeError(
            "Auto-seed failed for the tiled-detector calibration. Enable a manual "
            "seed (Pick BC / Pick Ring + Lsd) and retry.")
    v1 = build_v1_params(
        seed, wavelength=wavelength, pxY=pxY, pxZ=pxZ, calibrant=calibrant,
        NY=NY, NZ=NZ, refine=refine, n_iter=n_iter, device=device, tols=tols,
        eta_bin=eta_bin)
    print(f"[calib] E-step η bin {v1.EtaBinSize:g} deg", flush=True)
    # The E-step measures each ring in a fixed radial window centred where the
    # GLOBAL geometry puts it (the cake knows nothing of module shifts), with
    # an intensity centroid over that window. A module that sits d px off
    # moves its ring d px inside the window, the peak is truncated and the
    # centroid is pulled back toward the prediction: on a synthetic Pilatus-
    # like render with the default 800 um (+/-2.3 px at 172 um) window, the
    # TRUE parameters scored 518 ue; at +/-4.7 px they scored 69 ue. So the
    # window must hold the ring plus the largest shift the fit may use.
    width_um = cfg.get("panel_peak_width_um") or tiled_peak_width_um(pxY, shift_px)
    v1.Width = max(float(v1.Width), float(width_um))
    print(f"[calib] E-step radial window {v1.Width:.0f} um "
          f"(+/-{0.5 * v1.Width / pxY:.1f} px)", flush=True)

    import torch
    from midas_calibrate_v2.compat.from_v1 import (
        spec_from_v1_params, add_panel_parameters)
    from midas_calibrate_v2.pipelines.single import autocalibrate

    def _spec(unpacked, shifts, theta, *, globals_free, panels_free=None):
        if panels_free is None:
            panels_free = not globals_free
        sp = spec_from_v1_params(v1)          # v1 holds the latest globals
        for name, prm in sp.parameters.items():
            if unpacked is not None and name in unpacked \
                    and unpacked[name].numel() == 1:
                prm.init = float(unpacked[name].detach().reshape(-1)[0])
            if not globals_free:
                prm.refined = False
        add_panel_parameters(sp, n_panels, tol_shift_px=shift_px,
                             tol_rot_deg=max(rot_deg, 0.0))
        if shifts is not None:
            sp.parameters["panel_delta_yz"].init = shifts.clone()
        if theta is not None:
            sp.parameters["panel_delta_theta"].init = theta.clone()
        if not panels_free:
            sp.parameters["panel_delta_yz"].refined = False
            sp.parameters["panel_delta_theta"].refined = False
        elif rot_deg <= 0:
            sp.parameters["panel_delta_theta"].refined = False
        return _with_ring_exclusions(sp, v1, rings_excl)

    def _best(res):
        return min((h.mean_strain_uE for h in res.history), default=float("nan"))

    build_rc = bool(cfg.get("build_residual_corr", True))
    bin_path = (str(Path(cfg["scratch_dir"]) / "residual_corr.bin")
                if build_rc and cfg.get("scratch_dir") else None)
    common = dict(dark=dk, mask=mask, n_iter=n_iter, lm_max_iter=lm_iter,
                  device=device, verbose=True)
    trace = []
    print("[calib] round 1/%d: global geometry (no module shifts)" % rounds,
          flush=True)
    cur = autocalibrate(v1, img, spec=_with_ring_exclusions(None, v1, rings_excl),
                        build_residual_corr=False, **common)
    trace.append(("globals", 1, _best(cur), float(cur.unpacked["Lsd"])))
    shifts = theta = None
    for k in range(1, rounds + 1):
        if k > 1:
            print(f"[calib] round {k}/{rounds}: global geometry (module shifts "
                  f"held)", flush=True)
            cur = autocalibrate(v1, img, spec=_spec(cur.unpacked, shifts, theta,
                                                    globals_free=True),
                                panel_layout=fit_layout, build_residual_corr=False,
                                **common)
            trace.append(("globals", k, _best(cur), float(cur.unpacked["Lsd"])))
        last = k == rounds and not joint
        print(f"[calib] round {k}/{rounds}: module shifts (globals held)",
              flush=True)
        cur = autocalibrate(v1, img, spec=_spec(cur.unpacked, shifts, theta,
                                                globals_free=False),
                            panel_layout=fit_layout,
                            build_residual_corr=build_rc and last,
                            residual_corr_path=bin_path if last else None,
                            **common)
        shifts = cur.unpacked["panel_delta_yz"].detach().clone()
        theta = cur.unpacked["panel_delta_theta"].detach().clone()
        trace.append(("modules", k, _best(cur),
                      float(shifts.pow(2).mean().sqrt())))
        print(f"[calib]   round {k}: strain {trace[-1][2]:.1f} ue, module shift "
              f"rms {trace[-1][3]:.3f} px", flush=True)
    if joint:
        # Alternation converges slowly where the tilts and the module field
        # trade off (each locked stage absorbs part of the other's error): on
        # a synthetic 3x4 render 10 rounds still left ty at -0.07 deg vs the
        # true +0.08. One final stage that refines both together, started
        # from the alternated values, lands on the truth (ty 0.076, Lsd
        # +45 ppm). Module fix_id stays the gauge.
        #
        # midas_calibrate_v2's calibrate() warns that a joint stage
        # "diverges" with a panel-unaware E-step (pipelines/auto.py, cold
        # start, up to 5 DOF per panel). Here it starts from the alternated
        # point with 2 DOF per panel and a window wide enough for the module
        # offsets, and converged on real and synthetic data; still, if it
        # ends worse than the alternation, the alternation result is kept.
        print("[calib] final: global geometry + module shifts together",
              flush=True)
        alt, alt_shifts, alt_theta = cur, shifts, theta
        cur = autocalibrate(v1, img, spec=_spec(alt.unpacked, shifts, theta,
                                                globals_free=True,
                                                panels_free=True),
                            panel_layout=fit_layout,
                            build_residual_corr=build_rc,
                            residual_corr_path=bin_path, **common)
        shifts = cur.unpacked["panel_delta_yz"].detach().clone()
        trace.append(("joint", rounds, _best(cur), float(cur.unpacked["Lsd"])))
        print(f"[calib]   final: strain {trace[-1][2]:.1f} ue, Lsd "
              f"{trace[-1][3]:.1f} um, module shift rms "
              f"{float(shifts.pow(2).mean().sqrt()):.3f} px", flush=True)
        if not trace[-1][2] <= _best(alt):
            print(f"[calib]   the joint stage did not improve on the "
                  f"alternation ({trace[-1][2]:.1f} vs {_best(alt):.1f} ue): "
                  f"keeping the alternated geometry", flush=True)
            trace.pop()
            # Re-run the last module stage only to rebuild the residual map
            # against the kept geometry (the joint stage overwrote it).
            cur = autocalibrate(v1, img, spec=_spec(alt.unpacked, alt_shifts,
                                                    alt_theta, globals_free=False),
                                panel_layout=fit_layout,
                                build_residual_corr=build_rc,
                                residual_corr_path=bin_path, **common)
            if not build_rc:
                cur = alt
            joint = False
    if fix_id:
        cur.unpacked = relabel_panel_unpacked(cur.unpacked, fix_id)
    cur._fix_panel_id = fix_id
    cur._residual_bin_path = (bin_path if bin_path and os.path.isfile(bin_path)
                              else None)
    cur._im_trans = im_trans
    cur._tiled_trace = trace
    cur._rho_d_um = float(v1.RhoD)
    cur._tiled_settings = dict(shift_px=shift_px, rot_deg=rot_deg, rounds=rounds,
                              joint=joint, fix_panel_id=fix_id)
    return cur


def _seed_and_v1(image, wavelength, pxY, pxZ, calibrant, NY, NZ,
                 refine, n_iter, device, manual, tols=None, eta_bin=None):
    """Seed (manual or auto) → build_v1_params. Shared by advanced pipelines.

    ``image`` must already be im_trans-transformed (via ``_prep_transformed``)
    — this seeds directly from whatever array is passed in, so the caller is
    responsible for making sure it's the same array that gets solved against.
    """
    seed = _resolve_seed(manual, image, wavelength, pxY, calibrant)
    if seed is None:
        raise RuntimeError(
            "Auto-seed failed. Enable manual seed (Pick BC / Pick Ring + Lsd).")
    return build_v1_params(
        seed, wavelength=wavelength, pxY=pxY, pxZ=pxZ, calibrant=calibrant,
        NY=NY, NZ=NZ, refine=refine, n_iter=n_iter, device=device, tols=tols,
        eta_bin=eta_bin)


def _gap_arg(g):
    """A layout gap as PanelLayout.regular takes it: an int (uniform) or a
    per-gap tuple (a paramstest's ``PanelGapsY 7 7`` loads as a list)."""
    if isinstance(g, (list, tuple)):
        return tuple(int(v) for v in g)
    return int(g or 0)


def _build_panel_layout(cfg):
    """Build a PanelLayout.regular from a config dict, or None."""
    if not cfg:
        return None
    from midas_calibrate_v2.forward.panels import PanelLayout
    return PanelLayout.regular(
        int(cfg["n_y"]), int(cfg["n_z"]),
        int(cfg["sy"]), int(cfg["sz"]),
        gap_y=_gap_arg(cfg.get("gap_y", 0)), gap_z=_gap_arg(cfg.get("gap_z", 0)))


def _gaps(g, n):
    g = _gap_arg(g)
    return list(g) if isinstance(g, tuple) else [g] * max(int(n) - 1, 0)


def panel_layout_extent(layout: dict) -> tuple:
    """``(NY, NZ)`` pixels a module grid spans, gaps included."""
    n_y, n_z = int(layout["n_y"]), int(layout["n_z"])
    ny = n_y * int(layout["sy"]) + sum(_gaps(layout.get("gap_y", 0), n_y))
    nz = n_z * int(layout["sz"]) + sum(_gaps(layout.get("gap_z", 0), n_z))
    return ny, nz


def panel_module_rects(layout: dict) -> list:
    """``[(id, y0, z0, sy, sz), ...]`` for every module of a grid, with the
    backend's id (``PanelLayout.regular``: id = iy * n_z + iz) and pixel
    start/size along Y (columns) and Z (rows)."""
    n_y, n_z = int(layout["n_y"]), int(layout["n_z"])
    sy, sz = int(layout["sy"]), int(layout["sz"])
    gy, gz = _gaps(layout.get("gap_y", 0), n_y), _gaps(layout.get("gap_z", 0), n_z)
    ys = [0]
    for g in gy:
        ys.append(ys[-1] + sy + int(g))
    zs = [0]
    for g in gz:
        zs.append(zs[-1] + sz + int(g))
    return [(iy * n_z + iz, ys[iy], zs[iz], sy, sz)
            for iy in range(n_y) for iz in range(n_z)]


_TENSOR_REPR_NUM = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")


def _numeric_array(v) -> np.ndarray:
    """A tensor / array / nested list as a float array; also the printed
    ``'tensor([[...]], dtype=torch.float64)'`` text that projects saved before
    2026-12-10 hold (4 decimals) -- parsed from its numbers, dtype dropped."""
    if hasattr(v, "detach"):
        v = v.detach().cpu().numpy()
    if isinstance(v, str):
        body = v.split("dtype=")[0]
        return np.asarray([float(x) for x in _TENSOR_REPR_NUM.findall(body)],
                          dtype=float)
    return np.asarray(v, dtype=float)


def panel_shift_arrays(result):
    """``(dyz [N, 2] px, dtheta [N] deg)`` of a multi-panel result, or None.

    The result's shifts file first (``id dY dZ dθ dLsd dp2`` rows, full
    precision; a reopened project materializes one), else
    ``result._panel_unpacked`` in whatever form it arrives: tensors after a
    fit, lists or JSON text after a project reopen, or the tensor-repr text
    of older projects. Values as stored: the reference module's row is zero.
    Never raises: anything unreadable gives None."""
    import json as _json
    n = None
    pl = getattr(result, "panel_layout", None)
    try:
        if pl:
            n = int(pl["n_y"]) * int(pl["n_z"])
    except (KeyError, TypeError, ValueError):
        n = None
    path = getattr(result, "panel_shifts_path", None)
    if path and os.path.isfile(str(path)):
        try:
            rows = np.atleast_2d(np.loadtxt(str(path)))
            rows = rows[np.argsort(rows[:, 0])]
            if rows.shape[1] >= 4 and (n is None or len(rows) == n):
                return rows[:, 1:3].astype(float), rows[:, 3].astype(float)
        except (OSError, ValueError, IndexError):
            pass
    pu = getattr(result, "_panel_unpacked", None)
    if isinstance(pu, str):
        try:
            pu = _json.loads(pu)
        except ValueError:
            pu = None
    if isinstance(pu, dict) and pu.get("panel_delta_yz") is not None:
        try:
            dyz = _numeric_array(pu["panel_delta_yz"]).reshape(-1, 2)
            th = pu.get("panel_delta_theta")
            dth = (_numeric_array(th).reshape(-1) if th is not None
                   else np.zeros(len(dyz)))
            if len(dth) == len(dyz) and (n is None or len(dyz) == n):
                return dyz, dth
        except (TypeError, ValueError):
            pass
    return None


def panel_gap_mask(layout: dict, shape) -> np.ndarray:
    """Boolean ``(NZ, NY)`` mask, True on pixels no module covers (the gaps).

    ``shape`` is the image shape in the frame the layout describes, i.e. after
    any ImTransOpt. Pixels beyond the grid's extent are masked too. Raises if
    the grid is larger than the detector, which means the layout is wrong for
    this image (or a transpose swapped Y and Z)."""
    nz_img, ny_img = (int(v) for v in shape)
    ny, nz = panel_layout_extent(layout)
    if ny > ny_img or nz > nz_img:
        raise ValueError(
            f"Multi-panel layout spans {ny} x {nz} px (Y x Z) but the image is "
            f"{ny_img} x {nz_img}. Check panels/size/gap, and whether a "
            f"transpose swapped Y and Z.")
    covered = np.zeros((nz_img, ny_img), dtype=bool)
    n_y, n_z = int(layout["n_y"]), int(layout["n_z"])
    sy, sz = int(layout["sy"]), int(layout["sz"])
    gy, gz = _gaps(layout.get("gap_y", 0), n_y), _gaps(layout.get("gap_z", 0), n_z)
    y0 = 0
    for i in range(n_y):
        z0 = 0
        for j in range(n_z):
            covered[z0:z0 + sz, y0:y0 + sy] = True
            z0 += sz + (gz[j] if j < len(gz) else 0)
        y0 += sy + (gy[i] if i < len(gy) else 0)
    return ~covered


def match_tiled_preset(shape) -> Optional[str]:
    """Name of the known tiled detector whose module grid exactly fills an
    image of ``shape`` (``(NZ, NY)``, after transforms), else None."""
    from midas_gui.constants import TILED_DETECTOR_PRESETS
    nz, ny = (int(v) for v in shape)
    for name, lay in TILED_DETECTOR_PRESETS.items():
        if panel_layout_extent(lay) == (ny, nz):
            return name
    return None


def closest_tiled_preset(shape) -> Tuple[Optional[str], bool]:
    """``(name, exact)``: the known tiled detector whose module grid is
    closest in size to an image of ``shape`` (``(NZ, NY)``, after
    transforms), by the summed |ΔY| + |ΔZ| in pixels, and whether it fills
    the image exactly. ``(None, False)`` for a non-2-D shape."""
    from midas_gui.constants import TILED_DETECTOR_PRESETS
    try:
        nz, ny = (int(v) for v in shape)
    except (TypeError, ValueError):
        return None, False
    best, best_d = None, None
    for name, lay in TILED_DETECTOR_PRESETS.items():
        ey, ez = panel_layout_extent(lay)
        d = abs(ey - ny) + abs(ez - nz)
        if best_d is None or d < best_d:
            best, best_d = name, d
    return best, best_d == 0


def detect_tiled_layout(image) -> Optional[str]:
    """Preset name when ``image`` looks like a frame from a known tiled
    detector: its shape matches the module grid AND the module gaps carry no
    signal (sentinel <= 0 values on at least 90 % of gap pixels). A
    monolithic detector of the same size would fail the second test."""
    arr = np.asarray(image)
    if arr.ndim != 2:
        return None
    name = match_tiled_preset(arr.shape)
    if name is None:
        return None
    from midas_gui.constants import TILED_DETECTOR_PRESETS
    gaps = panel_gap_mask(TILED_DETECTOR_PRESETS[name], arr.shape)
    if not gaps.any():
        return None
    return name if float(np.mean(arr[gaps] <= 0)) >= 0.9 else None


def _panel_spec(v1_params, panel_layout, fix_panel_id: int = 0):
    """A CalibrationSpec with per-panel rigid-shift parameters
    (panel_delta_yz/panel_delta_theta) registered as refinable.

    autocalibrate_four_stage/_bayesian/_joint build their own spec via
    spec_from_v1_params() when none is passed, which never registers panel
    parameters — panel_layout alone only affects the FIXED forward
    projection (which panel a pixel belongs to), never what gets refined.
    Passing this spec in makes their existing freeze/thaw/refined-parameter
    logic (four_stage's own Stage 1/2 split in particular) actually include
    the panel shift. Tolerances mirror midas_calibrate_v2.calibrate()'s own
    panel_mode="shift" defaults (panel_tol_shift_px=3.0,
    panel_tol_rot_deg=1.0) — the one place in the installed package that
    already does per-panel rigid-shift refinement correctly.
    """
    from midas_calibrate_v2.compat.from_v1 import (
        spec_from_v1_params, add_panel_parameters)
    spec = spec_from_v1_params(v1_params)
    add_panel_parameters(spec, panel_layout.n_panels(),
                         tol_shift_px=3.0, tol_rot_deg=1.0)
    # The single_pv pipelines (four_stage, bayesian, joint) pass
    # spec.fix_panel_id through to the forward model.
    spec.fix_panel_id = check_fix_panel_id(fix_panel_id, panel_layout.n_panels())
    return spec
