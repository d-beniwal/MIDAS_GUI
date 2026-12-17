"""Phase-1 solve-cell pipeline: single detector panel, geometry supplied
directly (no geometry-resolution tiers), blind ab-initio indexing + free
refinement. See documentation/solve_cell_handoff.md for the full
specification this is Phase 1 of.

No ``midas_gui``/PyQt5 imports anywhere in this module -- only numpy/pandas/
torch/midas_defect/midas_hkls/stdlib -- so it can be lifted into a standalone
``midas_solve_cell`` package later with a plain directory move. Progress is
reported via plain ``print()`` (no logging framework): the GUI worker
redirects stdout/stderr into its log signal, exactly like every other
long-running operation in this app.

g-vector convention (the single most common bug class per the handoff --
read this before touching any function below):
    * ``midas_defect.geometry.pixel_to_qlab``/``qlab_to_qsample`` natively
      produce ``q = 2*pi/d``.
    * ``midas_hkls.ab_initio.index_ab_initio`` accepts that via
      ``two_pi=True``, but its ``.UB``/``.cell`` output is ALWAYS in ``1/d``
      convention regardless of the flag.
    * ``midas_hkls.ub_refine.refine_ub_from_gvectors`` has NO ``two_pi``
      parameter at all -- it returns whatever convention its input ``g`` was
      in.
Rule followed throughout this file: ingest and diamond-filtering work in
``2*pi/d`` throughout (matching ``midas_defect``'s native convention);
immediately before calling ``refine_ub_from_gvectors``, both ``g`` and
``sigma_g`` are converted to ``1/d`` by ``_to_inverse_d`` below.
"""
from __future__ import annotations

import json
import math
import sys
import warnings
from pathlib import Path

import numpy as np

SENTINEL = 4294967295
TWO_PI = 2.0 * math.pi

# Defaults mirror the validated reference analyses (handoff §5.0's threshold
# table) -- every one of these is also an exposed, overridable GUI field.
SECTOR_CANDIDATES_DEFAULT = (1, 8, 24, 48, 96)   # matches midas_defect.ingest.choose_sectors's own default
LIVE_FRAMES_FRAC_DEFAULT = 0.002
LOW_COUNT_THRESHOLD_DEFAULT = 0.0   # NOT midas_defect's own default of 20 --
                                     # see _stage_ingest docstring.
MASK_GROW_DEFAULT = 2
BLOB_THRESHOLD_DEFAULT = 15.0
BLOB_MIN_VOL_DEFAULT = 6
BLOB_MIN_FRAMES_DEFAULT = 2   # post-filter on detected blobs' omega extent (n_frames)
SPLIT_RATIO_DEFAULT = 3.0
GAP_BRIDGE_DEFAULT = 21
CORE_FRAC_DEFAULT = 0.5
DIAMOND_A_ANGSTROM_DEFAULT = 3.5667
CONTAM_TOL_DEG_DEFAULT = 0.07
N_MC_DEFAULT = 200_000
RNG_SEED_DEFAULT = 0
SIGMA_G_DEFAULT = 5e-3
MIN_REFLECTIONS_DEFAULT = 20
AB_INITIO_TOL_DEFAULT = 0.15   # mirrors midas_hkls.ab_initio.index_ab_initio's
                                 # own default; GUI-side only, for display --
                                 # omitting the kwarg entirely (see
                                 # _stage_ab_initio) would fall back to the
                                 # same library value.

# Stage "index_known_cell" (handoff §5.4.2/§5.6: re-index a leftover g-vector
# pool against an already-known cell at an unknown orientation).
RANDOM_SEARCH_N_DEFAULT = 200_000
RANDOM_SEARCH_CHUNK_DEFAULT = 2_000
RANDOM_SEARCH_TOL_DEFAULT = 0.15
RANDOM_SEARCH_MIN_ACCEPT_DEFAULT = 20
RANDOM_SEARCH_N_NULL_DEFAULT = 20
RANDOM_SEARCH_Z_THRESH_DEFAULT = 5.0


# ═════════════════════════════════════════════════════════════════════════════
#  Calibration image transform (``im_trans`` / MIDAS ``ImTransOpt``)
# ═════════════════════════════════════════════════════════════════════════════
#
# A calibration's BC_y/BC_z/ty/tz live in the frame AFTER its ``im_trans``
# codes (1=flipY, 2=flipZ, 3=transpose, applied in order) were applied to the
# raw detector image. Ingest keeps every frame/mask/spot in the RAW frame (the
# GUI's Detector view shows raw frames), so the geometry has to be carried into
# the raw frame instead: spot pixel coordinates are mapped INTO the calibration
# frame before ``pixel_to_qlab``, and the (2theta, eta) maps are mapped back OUT
# to the raw frame before they drive background subtraction. Ignoring this
# mirrors every spot about the detector's flipped axis relative to the beam
# centre -- a different, panel-dependent error on every panel (see DECISIONS
# 2026-10-23, "ignored calibration im_trans").

class ImTransWarning(UserWarning):
    """Calibration image-transform (``im_trans``) was not declared/consistent."""


def _codes(geom_cfg: dict) -> list:
    return [int(c) for c in (geom_cfg.get("im_trans") or [])]


def _transformed_shape(shape, codes) -> tuple:
    n_rows, n_cols = int(shape[0]), int(shape[1])
    for c in codes:
        if c == 3:
            n_rows, n_cols = n_cols, n_rows
    return n_rows, n_cols


def _map_index_points(col, row, shape, codes):
    """Raw ``(col, row)`` pixel-INDEX coordinates (centroids; pixel centres at
    integers, so a flip is ``n - 1 - x``) -> the calibration frame, vectorized.
    Mirrors ``helpers.im_trans_map_point`` (kept separate: this module is
    Qt-free/liftable)."""
    n_rows, n_cols = int(shape[0]), int(shape[1])
    col = np.asarray(col, dtype=float)
    row = np.asarray(row, dtype=float)
    for c in codes:
        if c == 1:
            col = (n_cols - 1) - col
        elif c == 2:
            row = (n_rows - 1) - row
        elif c == 3:
            col, row = row, col
            n_rows, n_cols = n_cols, n_rows
    return col, row


def _calib_map_to_raw(img: np.ndarray, codes) -> np.ndarray:
    """A per-pixel map defined in the calibration frame -> the raw frame
    (flips and transpose are self-inverse, so undo = same ops in reverse)."""
    for c in reversed(list(codes)):
        if c == 1:
            img = img[:, ::-1]
        elif c == 2:
            img = img[::-1, :]
        elif c == 3:
            img = img.T
    return np.ascontiguousarray(img)


def check_im_trans(geom_cfg: dict, raw_shape=None) -> list:
    """Every ingest runs this. Returns human-readable warning strings (empty if
    the calibration's image transform is declared and consistent) and raises on
    an outright contradiction.

    * no ``im_trans`` key in the geometry at all -> the transform may have been
      dropped on the way here (old project, hand-built cfg): identity assumed.
    * ``im_trans_in_file`` is False -> the calibration file itself does not say
      (backend-written calibration.json, .poni): identity assumed.
    * ``raw_shape`` transformed by the codes must equal the calibration's
      ``(nrpixels_z, nrpixels_y)`` -- otherwise the codes (or the frames) are
      wrong, and nothing downstream can be trusted -> ``ValueError``.
    """
    out = []
    if "im_trans" not in geom_cfg:
        out.append("geometry carries no 'im_trans' entry -- the calibration's image "
                   "transform (ImTransOpt) may have been dropped; assuming none. If the "
                   "calibration was made on a flipped/transposed image, every spot's "
                   "position is wrong.")
    elif geom_cfg.get("im_trans_in_file") is False:
        out.append("calibration file does not declare 'im_trans'; assuming none. If it "
                   "was calibrated on a flipped/transposed image, set the transform in the "
                   "calibration file -- otherwise every spot's position is wrong.")
    nz, ny = geom_cfg.get("nrpixels_z"), geom_cfg.get("nrpixels_y")
    if raw_shape is not None and nz and ny:
        got = _transformed_shape(raw_shape, _codes(geom_cfg))
        if got != (int(nz), int(ny)):
            raise ValueError(
                f"im_trans {_codes(geom_cfg)} maps the raw frame shape {tuple(raw_shape)} to "
                f"{got}, but the calibration is for {int(nz)}x{int(ny)} (rows x cols) -- "
                "the calibration's image transform does not match these frames.")
    return out


def _warn_all(msgs):
    # Not an on_step event: the checkpoint sequence is a contract with the GUI
    # (locked by a test). Warnings reach the user via the worker's log
    # (stdout), summary["warnings"], and warnings.warn.
    for m in msgs:
        print(f"[solve-cell] WARNING: {m}")
        warnings.warn(m, ImTransWarning, stacklevel=3)


def panel_dir_name(panel_id: int) -> str:
    """Canonical per-panel output folder name.

    Phase 1 drops the handoff §6 data contract's stage-position suffix
    (``det_x``/``eiger_y``/``eiger_z``) -- those motor positions only matter
    for the Phase 2+ geometry-resolution tiers (handoff §5.1: exact-anchor
    lookup / regression against a calibration sweep table keyed by stage
    position), which this phase does not implement. Every panel here carries
    its own full calibration file, so the stage position that produced that
    calibration is not needed to identify or use it.
    """
    return f"panel_{int(panel_id):02d}"


def _apply_stack_corrections(frames: np.ndarray, corr: dict) -> np.ndarray:
    """Dark-subtract / bright-correct / background-subtract a whole
    ``(n_frames, nz, ny)`` stack against one shared per-pixel field each
    (``corr`` keys: ``dark``, ``bright``, ``bright_mode`` ("divide"|
    "subtract"), ``background`` -- any may be ``None``). Called from
    ``_stage_ingest`` AFTER sentinel-pixel zeroing so a raw sentinel value is
    never arithmetically altered before being recognized as one.

    Mirrors ``midas_gui.helpers.apply_field_corrections`` (same order: dark
    -> bright -> background -> clip>=0) but is duplicated here, vectorized
    over the frame axis instead of per-2D-frame, rather than imported --
    this module must stay free of ``midas_gui`` imports (see module
    docstring) to stay liftable into a standalone package.

    Operates in-place on ``frames`` (returned, not copied) and keeps
    everything in ``float32`` -- at full detector resolution and a few
    hundred frames, each `out = out - x`-style reassignment used to allocate
    a brand-new full-stack-sized array; with dark+bright+background all
    configured that was 3-4 extra multi-GB allocations per ingest run for no
    reason, on top of doubling the footprint via float64. See
    DECISIONS 2026-10-04 (ingest performance).
    """
    dark, bright, background = corr.get("dark"), corr.get("bright"), corr.get("background")
    if dark is None and bright is None and background is None:
        return frames
    frame_shape = frames.shape[1:]

    def _checked(field, label):
        if field is None:
            return None
        arr = np.asarray(field, dtype=np.float32)
        if arr.shape != frame_shape:
            print(f"[solve-cell] ingest: {label} shape {arr.shape} != frame shape "
                  f"{frame_shape} -- skipped")
            return None
        return arr

    out = frames
    d = _checked(dark, "dark")
    if d is not None:
        out -= d[None, :, :]
    b = _checked(bright, "bright")
    if b is not None:
        if d is not None:
            b = b - d
        if corr.get("bright_mode", "divide") == "subtract":
            out -= b[None, :, :]
        else:
            b = np.clip(b, 1e-9, None)
            out /= b[None, :, :]
            out *= float(np.mean(b))
    g = _checked(background, "background")
    if g is not None:
        out -= g[None, :, :]
    np.clip(out, 0.0, None, out=out)
    return out


def _stage_tune_ingest(cfg: dict) -> dict:
    """Suggest ingest parameters for ONE panel (advisory; see ``tuning.py`` and
    ``.context/reference/solve_cell_ingest_tuning.md``).

    ``cfg``: ``frames`` (raw loaded stack, resolved from ``frames_loader`` by the
    worker), ``geometry`` (same dict ``_stage_ingest`` takes), optional
    ``corrections`` / ``mask.user_mask`` (same meaning as in ingest), optional
    ``workers`` (None = auto). The omega window is applied exactly as ingest
    applies it, so the tuning sees the frames ingest will see. Returns
    ``tuning.suggest_ingest_params``'s dict plus ``n_frames``.
    """
    from .tuning import suggest_ingest_params
    geom_cfg = cfg["geometry"]
    frames_loaded = np.asarray(cfg["frames"])
    n_loaded = frames_loaded.shape[0]
    ref_idx = max(int(geom_cfg.get("omega_ref_frame_idx", 0)), 0)
    last_idx = min(int(geom_cfg.get("omega_last_frame_idx", n_loaded - 1)), n_loaded - 1)
    if ref_idx > last_idx:
        raise ValueError(f"omega window invalid: first frame idx {ref_idx} > last frame idx {last_idx}")
    window = frames_loaded[ref_idx:last_idx + 1]
    print(f"[solve-cell] tune: {window.shape[0]}/{n_loaded} frames in omega window "
          f"[{ref_idx}, {last_idx}]; sectors/thresholds are searched on this panel only", flush=True)
    from .tuning import SECTORS_DEFAULT
    res = suggest_ingest_params(
        window, geom_cfg, sentinel=cfg.get("sentinel", SENTINEL),
        sectors=tuple(cfg.get("sectors") or SECTORS_DEFAULT),
        user_mask=(cfg.get("mask") or {}).get("user_mask"),
        corrections=cfg.get("corrections") or None,
        workers=cfg.get("workers"),
        on_progress=lambda k, v: print(
            f"[solve-cell] tune: {k} "
            f"{ {kk: vv for kk, vv in v.items() if kk != 'cuts'} }", flush=True))
    res["n_frames"] = int(window.shape[0])
    return res


def _stage_screen_phases(cfg: dict) -> dict:
    """Rank candidate phases against the candidate pool with same-volume decoys (``phase_screen``).

    ``cfg``: ``g_2pi`` (N, 3), optional ``phases`` (``cell_report.REFERENCE_PHASES``-style rows;
    default: the built-in table), ``tol`` (0.10), ``n_search`` (100000), ``n_decoys`` (20).
    Returns ``{"rows": [...]}`` best first; each row carries its fitted ``UB``."""
    from .phase_screen import screen_phases
    g = np.asarray(cfg["g_2pi"], float)
    print(f"[solve-cell] screen_phases: {len(g)} spots, tol {cfg.get('tol', 0.10)}, "
          f"{cfg.get('n_decoys', 20)} same-volume decoys per phase", flush=True)
    rows = screen_phases(
        g, cfg.get("phases") or (), tol=cfg.get("tol", 0.10), n_search=cfg.get("n_search", 100_000),
        n_decoys=cfg.get("n_decoys", 20), seed=cfg.get("rng_seed", RNG_SEED_DEFAULT),
        on_progress=lambda k, v: print(
            f"[solve-cell] screen_phases: {v['name']}: matched {v['best_n']}/{v['n_spots']}, decoys "
            f"{v['decoy_mean']:.1f}+-{v['decoy_sd']:.1f} (max {v['decoy_max']}), z={v['z']:.1f} -> {v['verdict']}",
            flush=True))
    return {"rows": rows}


def _stage_align_panels(cfg: dict) -> dict:
    """Per-panel omega offsets for a lattice hypothesis (``panel_align``).

    ``cfg``: ``qlab`` (N, 3), ``omega_deg`` (N,), ``panel_id`` (N,), ``cell`` (primitive cell),
    optional ``UB0`` (known orientation), ``tol`` (0.08). Returns the ``fit_panel_omega_offsets`` dict."""
    from .panel_align import fit_panel_omega_offsets
    B0 = _bmatrix_from_cell(cfg["cell"])
    print(f"[solve-cell] align_panels: cell {tuple(round(float(v), 4) for v in cfg['cell'])}, "
          f"{len(cfg['omega_deg'])} spots on {len(set(np.asarray(cfg['panel_id']).tolist()))} panels", flush=True)
    res = fit_panel_omega_offsets(cfg["qlab"], cfg["omega_deg"], cfg["panel_id"], B0,
                                  tol=cfg.get("tol", 0.08), UB0=cfg.get("UB0"),
                                  seed=cfg.get("rng_seed", RNG_SEED_DEFAULT))
    print(f"[solve-cell] align_panels: offsets {res['offsets']}; matched {res['n_matched_before']} -> "
          f"{res['n_matched_after']} of {res['n_spots']}; rms {res['rms_before']:.4f} -> {res['rms_after']:.4f}",
          flush=True)
    return res


def _stage_structure_recover(cfg: dict) -> dict:
    """Stage 6 (``structure.run_recover``). ``cfg``: ``inputs`` (StructureInputs), optional ``config``
    (RecoverConfig)."""
    from . import structure
    return structure.run_recover(cfg["inputs"], cfg.get("config"), log=print)


def _stage_structure_integrate(cfg: dict) -> dict:
    """Stage 7 (``structure.run_integrate``). ``cfg``: ``inputs``, optional ``recover_result``, ``config``."""
    from . import structure
    return structure.run_integrate(cfg["inputs"], cfg.get("recover_result"), cfg.get("config"), log=print)


def _stage_structure_refine(cfg: dict) -> dict:
    """Stage 8 (``structure.run_refine``). ``cfg``: ``crystal``, ``tables`` ({domain: merged}), optional ``config``."""
    from . import structure
    return structure.run_refine(cfg["crystal"], cfg["tables"], cfg.get("config"), log=print)


def run_stage(stage: str, cfg: dict, on_step=None) -> dict:
    """Dispatch to one pipeline stage -- the sole entry point a worker thread
    calls (handoff §4.3's ``SolveCellWorker`` template). ``on_step`` is only
    meaningful for (and only forwarded to) ``ingest``/``ingest_pooled`` --
    see ``_stage_ingest``'s docstring; other stages ignore it, nothing in
    this dispatcher hardcodes which stages support it beyond this one set
    check."""
    stages = {
        "ingest": _stage_ingest,
        "ingest_pooled": _stage_ingest_pooled,
        "diamond_filter": _stage_diamond_filter,
        "material_filter": _stage_diamond_filter,
        "ab_initio": _stage_ab_initio,
        "refine": _stage_refine,
        "index_known_cell": _stage_index_known_cell,
        "tune_ingest": _stage_tune_ingest,
        "screen_phases": _stage_screen_phases,
        "align_panels": _stage_align_panels,
        "structure_recover": _stage_structure_recover,
        "structure_integrate": _stage_structure_integrate,
        "structure_refine": _stage_structure_refine,
    }
    if stage not in stages:
        raise ValueError(f"unknown solve-cell stage {stage!r}")
    if stage in ("ingest", "ingest_pooled"):
        return stages[stage](cfg, on_step=on_step)
    return stages[stage](cfg)


# ═════════════════════════════════════════════════════════════════════════════
#  Stage 1: ingest -- raw frames -> background-subtracted 3-D blobs -> g-vectors
# ═════════════════════════════════════════════════════════════════════════════

def _stage_ingest(cfg: dict, on_step=None) -> dict:
    """``cfg`` keys: ``frames`` (raw (n_loaded_frames, n_pix_z, n_pix_y)
    array), ``geometry`` (dict: Lsd, BC_y, BC_z, ty, tz, wavelength_A, px_um,
    nrpixels_y, nrpixels_z, omega_ref_frame_idx, omega_ref_deg,
    omega_last_frame_idx, omega_step_deg), ``mask`` ({low_count_threshold,
    grow, optional user_mask}), ``blobs`` ({threshold, min_vol, min_frames, split_ratio,
    gap_bridge, core_frac, optional sector_candidates -- passed to
    ``choose_sectors`` as its azimuth-sector grid search, defaults to its own
    ``SECTOR_CANDIDATES_DEFAULT``; narrowing this once a panel/geometry's
    winning ``n_sectors`` is known skips the other candidates' full-stack
    passes on later runs, optional max_workers (default 1, serial -- forwarded
    to ``choose_sectors``'s candidate loop and ``find_blobs_3d``'s
    gap-bridging chunk loop; midas_defect.ingest guarantees bit-identical
    output for any value, see that module's "Why max_workers means threads,
    not processes")}), optional ``live_frames`` ({frac_of_median}),
    optional ``sentinel``, optional ``panel_dir`` (Path -- if given, writes
    ``spots_g.csv``/``ingest_summary.json`` there), optional
    ``preview_frame_index`` (int, default 0, clamped to the live/kept stack --
    which single frame's background-subtracted image + the detector mask are
    captured into the returned ``preview`` key, for a GUI's Detector view;
    only one frame is kept, not the whole subtracted stack, to avoid holding
    a second full-size copy in memory).

    Frame/omega pairing: frame index ``omega_ref_frame_idx`` is defined to be
    at ``omega_ref_deg``, with every frame stepping by ``omega_step_deg``.
    Frames outside ``[omega_ref_frame_idx, omega_last_frame_idx]`` have no
    defined omega and are dropped before any other processing (not
    extrapolated) -- this is the frame/omega window a GUI panel configures.

    Returned ``spots_df`` carries a ``loaded_frame_idx`` column (each spot's
    blob-centroid frame, rounded and mapped back to the ORIGINALLY loaded
    stack's indexing, i.e. ``cfg["frames"]``'s own axis-0 index before the
    omega window/``live_frames`` filtering above) and the returned
    ``preview`` dict carries the matching ``loaded_frame_index`` for
    ``preview_frame_index`` -- together these let a GUI compare "which spot
    is closest to the frame I'm currently showing" on one consistent basis,
    since the kept/live stack ``spots_df["frame"]`` otherwise indexes into is
    a different, shorter axis than what a frame-nav scrub bar shows.

    ``mask.user_mask``, when given, is a (n_pix_z, n_pix_y) boolean/0-1 array
    (1 = masked) from the panel's own mask sources (e.g. a GUI
    ``DataLoaderPanel``'s ``composite_mask()``) -- unioned into the mask this
    stage builds internally, same as the sentinel-pixel mask already is.

    Optional ``corrections`` ({dark, bright, bright_mode, background}, any
    may be absent/None) -- the panel's own dark/bright/background fields
    (e.g. a GUI ``DataLoaderPanel``'s ``dark()``/``bright()``/
    ``bright_mode()``/``background()``), applied via
    ``_apply_stack_corrections`` right after sentinel zeroing -- frames must
    stay in their genuinely raw form up to that point so the sentinel
    equality check isn't broken by correction arithmetic or a float32 cast.

    Deliberate deviation from midas_defect's own ``build_mask`` default
    (``low_count_threshold=20``): the reference analysis found that default
    masks 80-99%+ of a single-crystal-in-DAC chip with no diffuse baseline to
    set a "low" plateau against, so this stage defaults to 0.0 instead --
    exposed, not silently hardcoded either way.

    Optional ``on_step(name, {"preview": ..., "stats": ...})`` is called after
    each major checkpoint (``omega_window``, ``live_frames``, ``mask``,
    ``background_start``, ``background``, ``blobs``) so a caller can show
    progress mid-run instead of only once this function returns -- ``preview``
    is always this stage's full ``preview`` return shape (fields fill in as
    they become available, the rest stay ``None``), ``stats`` a few plain
    numbers specific to that step. Never raises and never required: a plain
    callable is all this module -- Qt-free by design -- commits to.
    """
    import torch
    from midas_defect.ingest import find_blobs_3d, live_frames
    from . import accel
    from midas_defect.geometry import Geometry, detector_angle_maps, pixel_to_qlab, qlab_to_qsample

    # Filled in below as each step completes; handed to on_step as a shallow
    # copy each time and returned verbatim (fully populated) at the end.
    preview: dict = {
        "frame_index": None, "loaded_frame_index": None,
        "background_subtracted": None, "background_subtracted_max_projection": None,
        "mask": None,
    }

    def _emit(name: str, **stats):
        if on_step is not None:
            on_step(name, {"preview": dict(preview), "stats": stats})

    import time as _time
    tick = [_time.perf_counter()]
    step_s: dict = {}

    def _lap(name):
        now = _time.perf_counter()
        step_s[name] = round(now - tick[0], 2)
        tick[0] = now

    geom_cfg = cfg["geometry"]
    im_trans = _codes(geom_cfg)
    frames_loaded = np.asarray(cfg["frames"])
    sentinel = cfg.get("sentinel", SENTINEL)
    n_frames_loaded = frames_loaded.shape[0]

    ref_idx = int(geom_cfg.get("omega_ref_frame_idx", 0))
    ref_deg = geom_cfg.get("omega_ref_deg", 0.0)
    last_idx = int(geom_cfg.get("omega_last_frame_idx", n_frames_loaded - 1))
    step = geom_cfg.get("omega_step_deg", 0.0)
    last_idx = min(last_idx, n_frames_loaded - 1)
    ref_idx = max(ref_idx, 0)
    if ref_idx > last_idx:
        raise ValueError(
            f"omega window invalid: first frame idx {ref_idx} > last frame idx {last_idx}")
    idx_loaded = np.arange(n_frames_loaded)
    omega_window_mask = (idx_loaded >= ref_idx) & (idx_loaded <= last_idx)
    n_outside_omega_window = int((~omega_window_mask).sum())
    # the window is contiguous: a slice is a view (boolean indexing copied the whole raw stack)
    frames_raw = frames_loaded[ref_idx:last_idx + 1]
    n_frames_total = frames_raw.shape[0]

    print(f"[solve-cell] ingest: {n_frames_total}/{n_frames_loaded} frames in omega window "
          f"[{ref_idx}, {last_idx}] ({n_outside_omega_window} excluded), "
          f"Lsd={geom_cfg['Lsd']:.2f} um, wavelength={geom_cfg['wavelength_A']:.6f} A")
    _emit("omega_window", n_frames_loaded=n_frames_loaded, n_frames=n_frames_total,
          n_outside_omega_window=n_outside_omega_window)

    frames = frames_raw.astype(np.float32)
    is_sentinel = frames_raw == sentinel
    is_sentinel_persistent = is_sentinel.all(axis=0)
    frames[is_sentinel] = 0.0
    # The raw stack is not needed past this point. When this stage loaded it itself
    # (``release_frames``: ingest_pooled / a frames_loader), drop the last reference so its
    # memory is free for the next steps -- and for a panel ingesting in parallel.
    del frames_raw
    if cfg.get("release_frames"):
        cfg.pop("frames", None)
        del frames_loaded
    frames = _apply_stack_corrections(frames, cfg.get("corrections", {}))

    per_frame = geom_cfg.get("omega_deg_per_frame")
    if per_frame is not None:
        # fitted mapping (omega_map): omega of every loaded frame, dropped frames included
        per_frame = np.asarray(per_frame, float).ravel()
        if per_frame.size != n_frames_loaded:
            raise ValueError(f"omega_deg_per_frame has {per_frame.size} entries for "
                             f"{n_frames_loaded} loaded frames")
        omega_deg_all = per_frame[idx_loaded[omega_window_mask]]
    else:
        omega_deg_all = ref_deg + np.arange(n_frames_total) * step
    wedge_deg = float(geom_cfg.get("wedge_deg", 0.0) or 0.0)

    live_cfg = cfg.get("live_frames", {})
    live_mask, _maxima = live_frames(frames, frac_of_median=live_cfg.get(
        "frac_of_median", LIVE_FRAMES_FRAC_DEFAULT))
    n_live = int(live_mask.sum())
    print(f"[solve-cell] live_frames: {n_live}/{n_frames_total} frames kept")
    all_live = n_live == n_frames_total
    if not all_live:                     # a boolean index copies the stack; skip it when nothing drops
        frames = frames[live_mask]
    omega_deg = omega_deg_all[live_mask]
    is_sentinel_persistent_live = (is_sentinel_persistent if all_live else
                                   is_sentinel[live_mask].all(axis=0) if n_live else is_sentinel_persistent)
    del is_sentinel
    # Maps a kept-stack position (what spots["frame"] and preview_idx index
    # into, after the omega-window + live_frames filtering above) back to its
    # ORIGINALLY loaded-stack frame index (what a GUI's DataLoaderPanel/
    # frame-nav scrub bar indexes into) -- needed so a Detector view can tell
    # which loaded frame a given spot is closest to.
    kept_loaded_idx = idx_loaded[omega_window_mask][live_mask]
    _emit("live_frames", n_live=n_live, n_frames=n_frames_total)

    mask_cfg = cfg.get("mask", {})
    blob_cfg = cfg.get("blobs", {})
    max_workers = int(blob_cfg.get("max_workers", 1))
    mres = accel.build_mask(frames, low_count_threshold=mask_cfg.get(
        "low_count_threshold", LOW_COUNT_THRESHOLD_DEFAULT), grow=mask_cfg.get("grow", MASK_GROW_DEFAULT),
        max_workers=max_workers)
    mask = mres.mask | is_sentinel_persistent_live
    user_mask = mask_cfg.get("user_mask")
    if user_mask is not None:
        user_mask = np.asarray(user_mask).astype(bool)
        if user_mask.shape != mask.shape:
            raise ValueError(
                f"mask.user_mask shape {user_mask.shape} does not match detector shape {mask.shape}")
        mask = mask | user_mask
    n_masked = int(mask.sum())
    _lap("prepare_and_mask")
    print(f"[solve-cell] build_mask: {n_masked}/{mask.size} px masked "
          f"({100.0 * n_masked / mask.size:.3f}%)")
    preview["mask"] = np.array(mask)
    _emit("mask", n_masked=n_masked, n_masked_px_total=int(mask.size))

    geom = Geometry(
        lsd_um=geom_cfg["Lsd"], bcy_px=geom_cfg["BC_y"], bcz_px=geom_cfg["BC_z"],
        px_um=geom_cfg["px_um"], wavelength_A=geom_cfg["wavelength_A"],
        n_pix_y=geom_cfg["nrpixels_y"], n_pix_z=geom_cfg["nrpixels_z"],
        omega_first_deg=ref_deg, omega_step_deg=step,
        n_frames=len(frames), tx_deg=float(geom_cfg.get("tx", 0.0) or 0.0),
        ty_deg=geom_cfg.get("ty", 0.0), tz_deg=geom_cfg.get("tz", 0.0), wedge_deg=wedge_deg,
    )
    # Geometry is in the calibration's (im_trans-transformed) frame; frames,
    # mask and blobs are raw. Bring the angle maps into the raw frame.
    ingest_warnings = check_im_trans(geom_cfg, raw_shape=frames.shape[1:])
    _warn_all(ingest_warnings)
    tth_deg, az_deg = detector_angle_maps(geom)
    tth_deg = _calib_map_to_raw(tth_deg, im_trans)
    az_deg = _calib_map_to_raw(az_deg, im_trans)

    threshold = blob_cfg.get("threshold", BLOB_THRESHOLD_DEFAULT)
    min_vol = blob_cfg.get("min_vol", BLOB_MIN_VOL_DEFAULT)
    min_frames = int(blob_cfg.get("min_frames", BLOB_MIN_FRAMES_DEFAULT))
    sector_candidates = tuple(blob_cfg.get("sector_candidates", SECTOR_CANDIDATES_DEFAULT))
    # Thread-based parallelism for choose_sectors' candidate loop and
    # find_blobs_3d's gap-bridging chunk loop (midas_defect.ingest's own
    # max_workers kwarg, default 1 = today's serial behaviour, bit-identical
    # output for any value -- see that module's "Why max_workers means
    # threads, not processes"). choose_sectors never forwards this down into
    # its own internal subtract_background calls, so no pool nests inside
    # another.
    # max_workers is in MIDAS master's midas-defect (PR #76) but not in the
    # PyPI 0.9.x/0.10.0 wheels -- forward it only when supported, so a
    # PyPI install runs serially instead of raising TypeError.
    import inspect
    def _mw(fn):
        return {"max_workers": max_workers} if "max_workers" in inspect.signature(fn).parameters else {}
    _emit("background_start", sector_candidates=sector_candidates)

    # choose_sectors grid-searches `sector_candidates`, each a full per-frame
    # subtract_background + count_signed_blobs pass -- the dominant ingest
    # cost at full detector resolution (measured: minutes per candidate).
    # Its winning BackgroundChoice.stack IS subtract_background's output at
    # that n_sectors (verified bit-identical) -- previously this stage threw
    # that away and reran subtract_background a 6th time "to match the
    # reference scripts verbatim"; that rerun is redundant, not a behavior
    # difference, so it's gone. See DECISIONS 2026-10-04 (ingest performance).
    # accel.choose_sectors: same winner and stack (bit-identical on the CPU), with a GIL-free
    # sort-based median so the frame threads scale, no comparison pass for a single candidate,
    # and an optional CUDA/MPS path (``compute.device``) -- see accel.py.
    bg_choice = accel.choose_sectors(frames, tth_deg, az_deg, mask, threshold=threshold, min_vol=min_vol,
                                     candidates=sector_candidates, max_workers=max_workers)
    _lap("background")
    print(f"[solve-cell] choose_sectors: n_sectors={bg_choice.n_sectors} "
          f"(candidates={sector_candidates})")
    sub = bg_choice.stack
    sub_n_sectors = bg_choice.n_sectors

    preview_idx = int(cfg.get("preview_frame_index", 0))
    preview_idx = min(max(preview_idx, 0), len(sub) - 1) if len(sub) else 0
    preview.update({
        "frame_index": preview_idx,
        # The ORIGINALLY loaded-stack index this kept-stack frame corresponds
        # to -- lets a GUI compare against panel.loader.frame_index() on one
        # consistent basis. None when there is no kept stack at all.
        "loaded_frame_index": int(kept_loaded_idx[preview_idx]) if len(kept_loaded_idx) else None,
        "background_subtracted": np.array(sub[preview_idx]) if len(sub) else None,
        # A single frame is a poor background-subtraction diagnostic for a
        # rotation series: a real Bragg reflection only satisfies the
        # diffraction condition for a handful of frames out of hundreds, so
        # an arbitrary single frame is, more often than not, almost entirely
        # at the background floor even when the subtraction worked
        # correctly -- confirmed on real data (Ge-oP32 c1 panel 06): a
        # prominent spot's frame still has a 90th-percentile unmasked value
        # of ~3 counts, reading as "no background" to the eye even though a
        # ~1800-count spot is present a few pixels wide. The max projection
        # collapses every kept/live frame's spots (and any residual
        # structure) into one image. `sub` is already the full subtracted
        # stack fully materialized by `choose_sectors` above -- this is one
        # extra reduction over an array already in memory, not a new
        # full-stack copy.
        "background_subtracted_max_projection": np.asarray(sub.max(axis=0)) if len(sub) else None,
    })
    _emit("background", n_sectors=int(bg_choice.n_sectors))
    # Only the subtracted stack is needed from here on: drop the float frame stack (and the
    # background choice's reference) before blob finding, the memory peak of a panel.
    frame_shape = frames.shape[1:]
    del frames, bg_choice

    # accel.find_blobs_3d: the backend's table and counts with ~half its peak memory (in place
    # on `sub`, which nothing reads afterwards; volumes counted per frame chunk) -- the backend's
    # own function for an untested midas-defect version.
    spots, counts = accel.find_blobs_3d(
        sub, mask, threshold=threshold, min_vol=min_vol,
        split_ratio=blob_cfg.get("split_ratio", SPLIT_RATIO_DEFAULT),
        gap_bridge=blob_cfg.get("gap_bridge", GAP_BRIDGE_DEFAULT),
        core_frac=blob_cfg.get("core_frac", CORE_FRAC_DEFAULT),
        return_counts=True, inplace=True, **_mw(find_blobs_3d))
    n_sectors_used = int(sub_n_sectors)
    del sub
    _lap("blobs")
    print(f"[solve-cell] find_blobs_3d counts: {counts}")
    spots = spots[spots["n_frames"] >= min_frames].reset_index(drop=True)
    print(f"[solve-cell] {len(spots)} spots with n_frames>={min_frames}")
    _emit("blobs", n_spots=len(spots), counts=counts)

    if len(spots):
        rows = spots["row"].to_numpy()
        cols = spots["col"].to_numpy()
        spot_frame = spots["frame"].to_numpy()
        spot_omega_deg = np.interp(spot_frame, np.arange(len(omega_deg)), omega_deg)
        # Nearest ORIGINALLY loaded-stack frame index for each spot (its
        # blob centroid, rounded, mapped through kept_loaded_idx) -- lets a
        # GUI's Detector view show a spot's circle on the one loaded frame
        # closest to it.
        spot_frame_round = np.clip(
            np.round(spot_frame).astype(int), 0, len(kept_loaded_idx) - 1)
        spots["loaded_frame_idx"] = kept_loaded_idx[spot_frame_round]

        # raw blob centroid -> calibration frame (see "Calibration image transform")
        cols_c, rows_c = _map_index_points(cols, rows, frame_shape, im_trans)
        qlab = pixel_to_qlab(rows_c, cols_c, geom, device="cpu")
        omega_rad = torch.deg2rad(torch.as_tensor(spot_omega_deg, dtype=qlab.dtype))
        qsample = qlab_to_qsample(qlab, omega_rad, math.radians(wedge_deg)).detach().cpu().numpy()
        qlab_np = qlab.detach().cpu().numpy()

        q_norm = np.linalg.norm(qsample, axis=1)
        spots["omega_deg"] = spot_omega_deg
        spots["qlab_x"], spots["qlab_y"], spots["qlab_z"] = qlab_np[:, 0], qlab_np[:, 1], qlab_np[:, 2]
        spots["qsample_x"], spots["qsample_y"], spots["qsample_z"] = (
            qsample[:, 0], qsample[:, 1], qsample[:, 2])
        spots["q_norm"] = q_norm
        spots["two_theta_deg"] = np.degrees(2.0 * np.arcsin(
            np.clip(q_norm * geom_cfg["wavelength_A"] / (4.0 * math.pi), -1.0, 1.0)))
    else:
        spots["loaded_frame_idx"] = np.array([], dtype=np.int64)
        for col in ("omega_deg", "qlab_x", "qlab_y", "qlab_z",
                    "qsample_x", "qsample_y", "qsample_z", "q_norm", "two_theta_deg"):
            spots[col] = np.array([], dtype=np.float64)

    spots["spot_id"] = np.arange(len(spots))
    summary = {
        "n_frames_loaded": n_frames_loaded, "n_outside_omega_window": n_outside_omega_window,
        "n_frames": n_frames_total, "n_live": n_live,
        "n_masked_px": n_masked, "n_masked_px_total": int(mask.size),
        "n_sectors": n_sectors_used, "counts": counts, "n_spots": len(spots),
        "im_trans": im_trans, "warnings": list(ingest_warnings),
        "tx_deg": float(geom_cfg.get("tx", 0.0) or 0.0), "wedge_deg": wedge_deg,
        "omega_mapping": "per_frame" if per_frame is not None else "ref_step",
    }
    _lap("spots_to_q")
    if cfg.get("_load_s") is not None:
        step_s = {"load": cfg["_load_s"], **step_s}
    summary["seconds"] = step_s
    print(f"[solve-cell] ingest timings (s): {step_s}")

    panel_dir = cfg.get("panel_dir")
    if panel_dir is not None:
        panel_dir = Path(panel_dir)
        panel_dir.mkdir(parents=True, exist_ok=True)
        spots.to_csv(panel_dir / "spots_g.csv", index=False)
        (panel_dir / "ingest_summary.json").write_text(json.dumps(summary, indent=2))
        print(f"[solve-cell] wrote {panel_dir / 'spots_g.csv'}")

    return {"spots_df": spots, "summary": summary, "panel_dir": panel_dir, "preview": preview}


def _panel_voxels(pcfg: dict) -> int:
    """Voxels of one panel's omega window (frames x detector pixels), from its cfg, for the memory
    estimate of parallel ingest; a loaded stack's own shape when it is already there."""
    fr = pcfg.get("frames")
    if fr is not None and hasattr(fr, "shape") and len(fr.shape) == 3:
        return int(np.prod(fr.shape))
    g = pcfg.get("geometry") or {}
    n_pix = int(g.get("nrpixels_y", 2048) or 2048) * int(g.get("nrpixels_z", 2048) or 2048)
    lo, hi = g.get("omega_ref_frame_idx", 0), g.get("omega_last_frame_idx")
    n_fr = (int(hi) - int(lo) + 1) if hi is not None else 1440
    return max(n_fr, 1) * n_pix


def _picklable(obj) -> bool:
    import pickle
    try:
        pickle.dumps(obj)
        return True
    except Exception:
        return False


def _ingest_one(pcfg: dict, panel_id, on_step=None) -> dict:
    """One panel of :func:`_stage_ingest_pooled` (resolve the loader, ingest, tag panel_id)."""
    if "frames_loader" in pcfg and "frames" not in pcfg:
        import time as _time
        loader = pcfg.pop("frames_loader")
        print(f"[solve-cell] ingest_pooled: panel {panel_id} loading raw frames…")
        t0 = _time.perf_counter()
        pcfg["frames"] = loader()
        pcfg["_load_s"] = round(_time.perf_counter() - t0, 2)
        pcfg["release_frames"] = True      # ingest may drop the raw stack once converted
    print(f"[solve-cell] ingest_pooled: panel {panel_id} ingest starting")

    def _panel_on_step(name, payload, _pid=panel_id):
        if on_step is not None:
            on_step(name, {**payload, "panel_id": _pid})

    result = dict(_stage_ingest(pcfg, on_step=_panel_on_step))
    pcfg.clear()   # drop the resolved frame-stack reference ASAP, before the next panel loads
    spots = result["spots_df"].copy()
    spots.insert(0, "panel_id", panel_id)
    result["spots_df"] = spots
    print(f"[solve-cell] ingest_pooled: panel {panel_id} done, {len(spots)} spots")
    return result


def _ingest_panel_proc(pcfg: dict, panel_id, compute: dict):
    """:func:`_ingest_one` in a worker process; returns (result, its log text)."""
    import contextlib
    import io
    from . import accel
    accel.configure({k: v for k, v in compute.items() if k in ("device", "workers", "panel_workers")})
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        result = _ingest_one(pcfg, panel_id)
    return result, buf.getvalue()


def _stage_ingest_pooled(cfg: dict, on_step=None) -> dict:
    """Multi-panel counterpart of :func:`_stage_ingest` (handoff §5.2/§10
    "multi-panel pooling"): run ingest independently on each configured
    panel, then concatenate every panel's own ``spots_df`` into one pooled
    g-vector set tagged by ``panel_id``.

    This is sound, not just convenient: each panel's ``_stage_ingest`` already
    converts its blobs to ``qsample`` via ``qlab_to_qsample`` at the panel's
    own geometry and the shared omega axis -- i.e. into the ONE sample-frame
    coordinate system every panel of the same rotation series shares,
    regardless of where that panel physically sits. So panels combine by
    plain concatenation once each is independently ingested; nothing about
    diamond filtering/ab-initio/refinement downstream needs to know how many
    panels contributed a given row. (This is exactly what the two-panel
    spinel regression test already demonstrates, one stage later, by
    concatenating two panels' own post-ingest ``spots_g_candidate.csv``
    files and recovering a cell closer to the known 6-panel pooled result
    than either panel alone.)

    ``cfg`` keys: ``panels`` (list of per-panel cfg dicts -- each exactly
    what :func:`_stage_ingest` itself expects, PLUS its own ``panel_id``),
    optional ``pooled_dir`` (Path -- if given, writes ``spots_g_pooled.csv``
    and ``ingest_summary.json`` there, alongside each panel's own
    ``panel_dir`` outputs, which :func:`_stage_ingest` still writes itself).

    Panels run several at a time when free RAM allows (``accel.panel_workers``; optional
    ``cfg["panel_workers"]`` / ``compute.panel_workers`` fixes the count, 1 = the serial path
    below). Within that bound, panels are processed ONE AT A TIME, and each panel's own resolved raw
    frame stack (``frames_loader()`` or an already-resolved ``frames``
    array) is dropped before the next panel starts. Holding every
    configured panel's full raw stack in memory at once would multiply the
    exact memory pressure the single-panel ingest performance fix already
    had to solve (see DECISIONS 2026-10-04) by the panel count -- this is
    why ``frames_loader`` resolution happens HERE, per panel, rather than
    once up front by the caller the way the single-panel ``ingest`` stage's
    GUI worker does it before calling ``run_stage``.

    ``on_step``, if given, is forwarded to each panel's own ``_stage_ingest``
    call with ``panel_id`` tagged onto every payload (``{"preview": ...,
    "stats": ..., "panel_id": ...}``) so a GUI can route each panel's live
    preview to that panel's own view instead of whichever panel ran last.
    """
    import pandas as pd

    panels_cfg = cfg["panels"]
    if not panels_cfg:
        raise ValueError("ingest_pooled: no panels given")

    from . import accel

    ids = [pcfg.pop("panel_id") for pcfg in panels_cfg]
    # Panels are independent until the concatenation below, so several can ingest at once
    # (threads: the heavy kernels release the GIL; file reads overlap computation). How many is
    # bounded by free RAM (one panel's peak ~15 bytes per voxel, measured 2026-12-16: raw + float stack +
    # subtracted stack + blob labels and temporaries) and by the cores -- see accel.panel_workers; ``compute.panel_workers``
    # overrides. Each panel's own thread budget is divided among the panels running together.
    n_par = accel.panel_workers(len(panels_cfg), max(_panel_voxels(p) for p in panels_cfg) * 15,
                                cfg.get("panel_workers"))
    if n_par > 1:
        for pcfg in panels_cfg:
            b = pcfg.setdefault("blobs", {})
            b["max_workers"] = max(1, int(b.get("max_workers", 1)) // n_par)
        print(f"[solve-cell] ingest_pooled: {n_par} panels at a time "
              f"({panels_cfg[0]['blobs']['max_workers']} threads each)")

    use_proc = (n_par > 1 and on_step is None and accel.settings().get("processes", True)
                and all("frames" not in p and _picklable(p.get("frames_loader")) for p in panels_cfg))
    results = None
    if use_proc:
        # Headless: each panel in its own process -- find_blobs_3d's labelling is GIL-bound, so
        # threads overlap only part of it. Needs a picklable frames_loader (a GUI loader is a
        # widget method: threads) and no on_step (live previews cannot cross processes).
        # A panel's log is printed when it finishes.
        def _done(_i, value):
            sys.stdout.write(value[1])
        out = accel.map_processes(_ingest_panel_proc, [(panels_cfg[k], ids[k], accel.settings())
                                                       for k in range(len(panels_cfg))],
                                  n=n_par, max_in_flight=n_par, on_result=_done)
        if out is not None:
            results = [r for r, _text in out]
    if results is None and n_par <= 1:
        results = [_ingest_one(panels_cfg[k], ids[k], on_step) for k in range(len(panels_cfg))]
    elif results is None:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(n_par) as ex:
            results = list(ex.map(lambda k: _ingest_one(panels_cfg[k], ids[k], on_step), range(len(panels_cfg))))
    per_panel: dict = {}
    combined_frames = []
    for panel_id, result in zip(ids, results):          # configured order, whatever finished first
        per_panel[panel_id] = result
        combined_frames.append(result["spots_df"])

    spots_df = pd.concat(combined_frames, ignore_index=True)
    spots_df["spot_id"] = np.arange(len(spots_df))
    n_total = len(spots_df)
    pooled_warnings = []
    trans_by_panel = {pid: tuple(r["summary"].get("im_trans", ())) for pid, r in per_panel.items()}
    if len(set(trans_by_panel.values())) > 1:
        m = ("panels use DIFFERENT calibration im_trans codes "
             f"({ {pid: list(t) for pid, t in trans_by_panel.items()} }) -- panels of one "
             "detector normally share the same image transform; check that none was missed.")
        pooled_warnings.append(m)
        _warn_all([m])
    for pid, r in per_panel.items():
        pooled_warnings += [f"panel {pid}: {w}" for w in r["summary"].get("warnings", [])]
    summary = {
        "warnings": pooled_warnings,
        "n_panels": len(panels_cfg),
        "panel_ids": list(per_panel.keys()),
        "n_spots_total": n_total,
        "per_panel": {str(pid): r["summary"] for pid, r in per_panel.items()},
    }
    print(f"[solve-cell] ingest_pooled: {n_total} spots total across {len(per_panel)} panels")

    pooled_dir = cfg.get("pooled_dir")
    if pooled_dir is not None:
        pooled_dir = Path(pooled_dir)
        pooled_dir.mkdir(parents=True, exist_ok=True)
        spots_df.to_csv(pooled_dir / "spots_g_pooled.csv", index=False)
        (pooled_dir / "ingest_summary.json").write_text(json.dumps(summary, indent=2))
        print(f"[solve-cell] wrote {pooled_dir / 'spots_g_pooled.csv'}")

    return {"spots_df": spots_df, "summary": summary, "per_panel": per_panel, "pooled_dir": pooled_dir}


# ═════════════════════════════════════════════════════════════════════════════
#  Stage 2: diamond/anvil filter -- pure 2-theta proximity test
# ═════════════════════════════════════════════════════════════════════════════

def _diamond_tth_lines_deg(wavelength_A: float, a_angstrom: float = DIAMOND_A_ANGSTROM_DEFAULT,
                            hkl_max: int = 8) -> np.ndarray:
    """2-theta positions of diamond-allowed reflections at this wavelength.

    Computed from diamond's own well-known cubic cell + Fd-3m selection rule
    (h,k,l all odd, or all even with h+k+l == 0 mod 4 -- e.g. (111)/(220)/
    (311)/(400) allowed, (200)/(222) forbidden), rather than reusing a
    different experiment's precomputed line-table CSV as the reference
    scripts did -- a deliberate, physics-only, wavelength-correct
    substitution (handoff §5.3 calls this "physics only, reusable across
    every dataset at this facility that uses the same anvil type", which only
    holds if the wavelength matches; computing it here makes that true for
    any wavelength).
    """
    lines = set()
    for h in range(0, hkl_max + 1):
        for k in range(0, hkl_max + 1):
            for l in range(0, hkl_max + 1):
                if h == k == l == 0:
                    continue
                all_odd = (h % 2) and (k % 2) and (l % 2)
                all_even = not (h % 2) and not (k % 2) and not (l % 2)
                if not (all_odd or (all_even and (h + k + l) % 4 == 0)):
                    continue
                d = a_angstrom / math.sqrt(h * h + k * k + l * l)
                sin_theta = wavelength_A / (2.0 * d)
                if sin_theta >= 1.0:
                    continue
                tth = math.degrees(2.0 * math.asin(sin_theta))
                lines.add(round(tth, 6))
    return np.array(sorted(lines))


def _nearest_line_distance(values: np.ndarray, lines: np.ndarray) -> np.ndarray:
    """``min(|values - lines|)`` per value, via searchsorted (avoids an
    O(n_values * n_lines) broadcast -- needed since the Monte-Carlo null test
    below calls this on arrays with ~1e7 entries)."""
    if len(lines) == 0 or len(values) == 0:
        return np.full(values.shape, np.inf)
    idx = np.clip(np.searchsorted(lines, values), 1, len(lines) - 1)
    left, right = lines[idx - 1], lines[idx]
    return np.minimum(np.abs(values - left), np.abs(values - right))


def _stage_diamond_filter(cfg: dict) -> dict:
    """Contaminant-material filter (stage 2; the historical name stays because
    saved projects, the worker and the control API all key on it).

    ``cfg`` keys: ``spots_df``, ``wavelength_A``; the materials to filter as
    ``materials`` (list of ``material_filter.Material`` dicts) -- or, for older
    callers, ``diamond_a_angstrom`` / ``contam_tol_deg`` describing the single
    default diamond; ``filter_enabled`` (False = pass every spot through);
    optional ``n_mc``, ``rng_seed``, ``known_domains`` (solved domains, used by a
    material's ``protect_if_indexed``), ``panel_dir`` / ``pooled_dir``."""
    from . import material_filter as mf

    spots_in = cfg["spots_df"]
    wavelength_A = cfg["wavelength_A"]
    if "materials" in cfg:
        materials = cfg["materials"]
    else:
        materials = [mf.preset(
            "Diamond", cell=(cfg.get("diamond_a_angstrom", DIAMOND_A_ANGSTROM_DEFAULT),) * 3 + (90.0,) * 3,
            tol_deg=cfg.get("contam_tol_deg", CONTAM_TOL_DEG_DEFAULT))]
    spots, summary = mf.apply_material_filter(
        spots_in, wavelength_A, materials, enabled=cfg.get("filter_enabled", True),
        n_mc=cfg.get("n_mc", N_MC_DEFAULT), rng_seed=cfg.get("rng_seed", RNG_SEED_DEFAULT),
        known_domains=cfg.get("known_domains"))
    # Keep ingest-row identity across candidate reindexing and later domain
    # subsets. This ID is global within a pooled ingest, not a panel blob ID.
    candidate = spots[~spots["is_diamond"]].reset_index(drop=True)

    if not summary["enabled"]:
        print(f"[solve-cell] material filter: off -- all {len(spots)} spots are candidates")
    else:
        z = summary["z_score"]
        z_text = f"{z:.1f}" if z == z else "n/a"
        names = ", ".join(m["name"] for m in summary["materials"] if m["enabled"]) or "none enabled"
        print(f"[solve-cell] material filter ({names}): {summary['n_flagged']}/{summary['n_spots']} flagged "
              f"(z={z_text}, {summary['n_protected']} kept because they index on a solved domain)")

    panel_dir = cfg.get("panel_dir")
    if panel_dir is not None:
        panel_dir = Path(panel_dir)
        spots.to_csv(panel_dir / "spots_g_diamond_flagged.csv", index=False)
        candidate.to_csv(panel_dir / "spots_g_candidate.csv", index=False)
    pooled_dir = cfg.get("pooled_dir")
    if pooled_dir is not None:
        pooled_dir = Path(pooled_dir)
        pooled_dir.mkdir(parents=True, exist_ok=True)
        (pooled_dir / "diamond_filter_summary.json").write_text(json.dumps(summary, indent=2, default=float))

    summary = dict(summary, n_kept=len(candidate))
    return {"flagged_df": spots, "candidate_df": candidate, "summary": summary}


# ═════════════════════════════════════════════════════════════════════════════
#  Stage 3: blind ab-initio indexing
# ═════════════════════════════════════════════════════════════════════════════

def _stage_ab_initio(cfg: dict) -> dict:
    """``cfg`` keys: ``candidate_df``, optional ``sigma_g``,
    ``min_reflections``, ``tol``, optional ``pooled_dir``."""
    from midas_hkls.ab_initio import index_ab_initio

    candidate = cfg["candidate_df"]
    g = candidate[["qsample_x", "qsample_y", "qsample_z"]].to_numpy()
    sigma_g = cfg.get("sigma_g", SIGMA_G_DEFAULT)
    min_reflections = cfg.get("min_reflections", MIN_REFLECTIONS_DEFAULT)
    kwargs = {}
    if cfg.get("tol") is not None:
        kwargs["tol"] = cfg["tol"]

    print(f"[solve-cell] ab_initio: indexing {len(g)} candidate reflections "
          f"(sigma_g={sigma_g:g}, min_reflections={min_reflections})")
    res = index_ab_initio(g, two_pi=True, sigma_g=sigma_g, min_reflections=min_reflections, **kwargs)

    result = {
        "success": bool(res.success),
        "n_reflections": int(res.n_reflections),
        "n_indexed": int(res.n_indexed),
        "indexed_fraction": float(res.indexed_fraction),
        "notes": list(res.notes),
        "cell": list(res.cell) if res.cell is not None else None,
    }
    print(f"[solve-cell] ab_initio: success={result['success']} "
          f"indexed={result['n_indexed']}/{result['n_reflections']} "
          f"({result['indexed_fraction'] * 100:.1f}%)")

    pooled_dir = cfg.get("pooled_dir")
    if pooled_dir is not None:
        pooled_dir = Path(pooled_dir)
        pooled_dir.mkdir(parents=True, exist_ok=True)
        (pooled_dir / "ab_initio_result.json").write_text(json.dumps(result, indent=2))

    return {"ab_initio_result": result, "ab_initio_raw": res, "g_2pi": g, "sigma_g": sigma_g}


# ═════════════════════════════════════════════════════════════════════════════
#  Stage 4: free UB/cell refinement
# ═════════════════════════════════════════════════════════════════════════════

def _to_inverse_d(g_2pi: np.ndarray, sigma_g_2pi: float):
    """Boundary helper: ``midas_defect``/``index_ab_initio``'s ``2*pi/d``
    convention -> the plain ``1/d`` convention ``refine_ub_from_gvectors``
    expects (it has no ``two_pi`` flag and returns whatever convention its
    input carries -- see module docstring)."""
    return g_2pi / TWO_PI, sigma_g_2pi / TWO_PI


def _reflection_fit_data(UB, hkl, g_2pi):
    """JSON-safe fit data, parallel to the indexed subset (input order).

    UB uses 1/d; plotted q and its residual use 2π/d. Keep the assigned
    HKLs rather than rounding again after refinement, which could silently
    relabel a poor fit. These are fitted positions of observed reflections,
    not an Ewald/coverage prediction of every allowed reflection.
    """
    UB = np.asarray(UB, dtype=float)
    hkl = np.asarray(hkl, dtype=float)
    predicted = TWO_PI * (hkl @ UB.T)
    fractional = np.linalg.solve(UB, (np.asarray(g_2pi) / TWO_PI).T).T
    return {
        "UB": UB.tolist(), "UB_convention": "1/d; g = UB @ hkl",
        "reflection_fit": {
            "hkl": hkl.astype(int).tolist(),
            "q_predicted": predicted.tolist(),
            "q_residual": np.linalg.norm(g_2pi - predicted, axis=1).tolist(),
            "hkl_residual": np.linalg.norm(fractional - hkl, axis=1).tolist(),
        },
    }


def refit_domain(hkl, g_2pi, sigma_g_2pi: float = None, classify: bool = True) -> dict:
    """Free-refine a UB from assigned reflections and classify the cell: the
    ``refine_result`` dict (cell, sigma, symmetry, UB + per-reflection residuals)
    for ``hkl`` (N, 3) integer indices against ``g_2pi`` (N, 3) sample-frame
    vectors. Shared by the Refine stage and by a re-filter that adds rescued
    spots to an already-solved domain.

    ``classify=False`` skips the holohedry / conventional-cell search (``to_conventional`` takes
    ~2 s per call) for an intermediate fit whose UB alone is used -- the symmetry keys are then
    absent; refit the final assignment with ``classify=True``."""
    from midas_hkls.ub_refine import refine_ub_from_gvectors
    from midas_hkls.lattice_symmetry import holohedry_from_fit
    from midas_hkls.conventional import to_conventional

    if sigma_g_2pi is None:
        sigma_g_2pi = SIGMA_G_DEFAULT
    g_1d, sigma_g_1d = _to_inverse_d(np.asarray(g_2pi, float), sigma_g_2pi)
    fit = refine_ub_from_gvectors(hkl, g_1d, sigma_g=sigma_g_1d)
    if not classify:
        result = {"n_reflections": int(fit.n_reflections), "cell": [float(v) for v in fit.cell],
                  "cell_sigma": [float(v) for v in fit.cell_sigma], "rms_drlv": float(fit.rms_drlv),
                  "determined": dict(fit.determined)}
        result.update(_reflection_fit_data(fit.UB, hkl, np.asarray(g_2pi, float)))
        return result
    holo = holohedry_from_fit(fit)
    # Matches the validated reference scripts' own call exactly
    # (to_conventional(fit.cell), not the fit-covariance-aware
    # to_conventional_from_fit) -- the covariance-derived tolerance was found
    # during implementation to be tighter than the data can actually support
    # here, missing the cubic symmetry the plain default-window search
    # correctly detects.
    conv = to_conventional(fit.cell)
    result = {
        "n_reflections": int(fit.n_reflections),
        "cell": [float(v) for v in fit.cell],
        "cell_sigma": [float(v) for v in fit.cell_sigma],
        "rms_drlv": float(fit.rms_drlv),
        "determined": dict(fit.determined),
        "holohedry_system": holo.system, "holohedry_order": int(holo.order),
        "conventional_cell": [float(v) for v in conv.cell],
        "conventional_system": conv.system,
        "conventional_is_standard": bool(conv.is_standard),
        "conventional_centring_index": int(conv.centring_index),
    }
    result.update(_reflection_fit_data(fit.UB, hkl, np.asarray(g_2pi, float)))
    return result


def _stage_refine(cfg: dict) -> dict:
    """``cfg`` keys: ``ab_initio_raw`` (the ``AbInitioResult`` from
    ``_stage_ab_initio``), ``g_2pi`` (that stage's full candidate g array),
    optional ``sigma_g``, optional ``pooled_dir``."""
    ab = cfg["ab_initio_raw"]
    if not ab.success:
        notes = "; ".join(ab.notes) if ab.notes else "no notes"
        raise ValueError(f"Cannot refine: ab-initio indexing did not succeed ({notes})")

    g_2pi = cfg["g_2pi"][ab.indexed_mask]
    print(f"[solve-cell] refine: free-refining UB from {len(ab.hkl)} indexed reflections")
    result = refit_domain(ab.hkl, g_2pi, cfg.get("sigma_g", SIGMA_G_DEFAULT))
    print(f"[solve-cell] refine: cell={tuple(round(v, 4) for v in result['cell'])} "
          f"rms_drlv={result['rms_drlv']:.5f} holohedry={result['holohedry_system']}")

    pooled_dir = cfg.get("pooled_dir")
    if pooled_dir is not None:
        pooled_dir = Path(pooled_dir)
        pooled_dir.mkdir(parents=True, exist_ok=True)
        (pooled_dir / "refine_result.json").write_text(json.dumps(result, indent=2))

    return {"refine_result": result}


# ═════════════════════════════════════════════════════════════════════════════
#  Stage 5: index a leftover g-vector pool against a KNOWN cell, unknown
#  orientation -- a second domain/grain of an already-solved material, not a
#  fresh ab-initio search. See handoff §5.4.2 (method) / §5.6 (when this is
#  used, iteratively, to find successive domains in a leftover pool).
# ═════════════════════════════════════════════════════════════════════════════

def _bmatrix_from_cell(cell, two_pi: bool = False) -> np.ndarray:
    """Columns-convention reciprocal-lattice B-matrix (``g = B @ hkl``) from
    ``(a, b, c, alpha, beta, gamma)``. Built from ``midas_hkls``'s own public
    ``Lattice.reciprocal_cartesian_vectors()`` -- the same construction
    ``midas_hkls.cell_constrained``'s private ``_B_of`` uses internally --
    rather than re-deriving the triclinic formula locally, so this module
    doesn't carry a second, unvalidated copy of that crystallography."""
    from midas_hkls import Lattice

    lat = Lattice(a=cell[0], b=cell[1], c=cell[2], alpha=cell[3], beta=cell[4], gamma=cell[5])
    B = np.asarray(lat.reciprocal_cartesian_vectors(), float).T
    return B * TWO_PI if two_pi else B


def _random_rotation_search(B0: np.ndarray, g_work: np.ndarray, n: int,
                             rng: np.random.Generator, tol: float,
                             chunk: int = RANDOM_SEARCH_CHUNK_DEFAULT):
    """Handoff §5.4.2: try ``n`` random orientations of the fixed basis
    ``B0`` (chunked so the whole search is never materialized at once) and
    keep whichever puts the most ``g_work`` rows within ``tol`` of an integer
    hkl. Returns ``(best_n, best_UB)`` -- ``best_UB`` is ``None`` only when
    ``g_work`` has no rows at all."""
    # accel.rotation_search: the same rotations drawn in the same order and chunking, no
    # per-orientation 3x3 inverse (inv(R B0) = B0^-1 R^T), optional GPU -- ~5x faster on one
    # CPU core with the same counts (was the dominant cost of every known-cell domain search).
    from . import accel
    return accel.rotation_search(B0, g_work, n, rng, tol, chunk)


def _systematic_absence_diagnostics(hkl_int: np.ndarray, space_group: int) -> dict:
    """Post-hoc, diagnostic-only check: of the reflections a known-cell
    search accepted, how many have an ``hkl`` that is systematically absent
    for the user-declared space group? This does NOT feed back into the
    search or the refinement -- the search stays the validated, cell-only
    random-orientation search (see ``_stage_index_known_cell``'s own
    docstring); a high violation fraction is only ever reported as a note so
    the user can judge whether the declared space group is actually
    consistent with the data. Returns a dict with ``space_group_number``,
    ``space_group_hm_symbol`` (``None`` if the number could not be resolved),
    ``space_group_n_absent_violations``, ``space_group_violation_fraction``,
    and ``notes`` (a list, usually empty)."""
    from midas_hkls.space_group import SpaceGroup

    notes = []
    try:
        sg = SpaceGroup.from_number(int(space_group))
    except Exception as exc:
        notes.append(f"space group {space_group} could not be resolved ({exc}) -- "
                     "skipping systematic-absence check.")
        return {"space_group_number": int(space_group), "space_group_hm_symbol": None,
                "space_group_n_absent_violations": None,
                "space_group_violation_fraction": None, "notes": notes}

    n_total = len(hkl_int)
    n_absent = sum(
        1 for h, k, l in hkl_int.astype(int)
        if sg.is_systematically_absent(int(h), int(k), int(l))
    )
    fraction = n_absent / n_total if n_total else 0.0
    if fraction > 0.05:
        notes.append(
            f"{fraction * 100:.0f}% of matched reflections are systematically absent "
            f"for space group {sg.number} ({sg.hm_symbol}) -- the declared space group "
            "may not match this data.")
    return {"space_group_number": sg.number, "space_group_hm_symbol": sg.hm_symbol,
            "space_group_n_absent_violations": n_absent,
            "space_group_violation_fraction": fraction, "notes": notes}


def _stage_index_known_cell(cfg: dict) -> dict:
    """``cfg`` keys: ``g_2pi`` (the candidate pool to index -- either a fresh
    diamond-filtered candidate pool, for a first known-structure solve, or a
    leftover pool once other domains have been removed; Nx3, 2*pi/d
    convention -- same as every other stage's ``g_2pi``), ``known_cell``
    (a, b, c, alpha, beta, gamma -- typically a literature/expected cell, or
    a previously solved domain's own refined cell), optional ``space_group``
    (an International Tables space-group number, 1-230 -- used ONLY as a
    post-hoc systematic-absence sanity check on the accepted match, never to
    constrain the search itself; see ``_systematic_absence_diagnostics``),
    optional ``tol``, ``n_search``, ``chunk``, ``min_accept``,
    ``n_null_draws``, ``z_thresh``, ``rng_seed``, optional ``sigma_g``,
    optional ``pooled_dir``.

    No ``midas_hkls`` function does this already (confirmed:
    ``cell_constrained``/``cell_series`` both require ``hkl`` already
    assigned to each g-vector) -- this is a from-scratch random-orientation
    search against the fixed, known cell, accepted only if it clearly beats
    a null test run against the same search on direction-scrambled g-vectors
    (same magnitudes, randomized directions), then free-refined (cell AND
    orientation both open -- the seed is a hypothesis, never a constraint).
    A negative result (``success=False``) is a normal, expected outcome, not
    an exception -- handoff §5.6 step 4 insists a domain search ending
    without a match be reported plainly, not silently swallowed.
    """
    from midas_hkls.ub_refine import refine_ub_from_gvectors
    from midas_hkls.lattice_symmetry import holohedry_from_fit
    from midas_hkls.conventional import to_conventional

    g_2pi = np.asarray(cfg["g_2pi"], float)
    known_cell = tuple(float(v) for v in cfg["known_cell"])
    tol = cfg.get("tol", RANDOM_SEARCH_TOL_DEFAULT)
    n_search = cfg.get("n_search", RANDOM_SEARCH_N_DEFAULT)
    chunk = cfg.get("chunk", RANDOM_SEARCH_CHUNK_DEFAULT)
    min_accept = cfg.get("min_accept", RANDOM_SEARCH_MIN_ACCEPT_DEFAULT)
    n_null_draws = cfg.get("n_null_draws", RANDOM_SEARCH_N_NULL_DEFAULT)
    z_thresh = cfg.get("z_thresh", RANDOM_SEARCH_Z_THRESH_DEFAULT)
    sigma_g_2pi = cfg.get("sigma_g", SIGMA_G_DEFAULT)
    rng = np.random.default_rng(cfg.get("rng_seed", RNG_SEED_DEFAULT))

    n_candidates = len(g_2pi)
    print(f"[solve-cell] index_known_cell: {n_candidates} leftover reflections vs. cell "
          f"{tuple(round(v, 4) for v in known_cell)} ({n_search} orientations searched)")

    if n_candidates < min_accept:
        note = (f"{n_candidates} leftover reflections is below the floor of {min_accept} -- "
                "refusing rather than searching.")
        print(f"[solve-cell] index_known_cell: {note}")
        return {"success": False, "n_reflections": n_candidates, "notes": [note],
                "indexed_mask": np.zeros(n_candidates, dtype=bool)}

    g_work = g_2pi / TWO_PI
    B0 = _bmatrix_from_cell(known_cell, two_pi=False)
    # Search + null test: identical search against direction-scrambled g-vectors (same |g| per
    # row, randomized direction) -- a real lattice match must clear what chance alone achieves
    # against the same vector count/magnitudes. accel.known_cell_search draws every random number
    # in the order this loop used to (search rotations, then per null draw its directions and
    # rotations) and runs the 1 + n_null_draws independent searches on CPU threads or the GPU.
    from . import accel
    best_n, best_UB, null_best = accel.known_cell_search(B0, g_work, n_search, rng, tol, chunk, n_null_draws)
    null_mean, null_std = float(null_best.mean()), float(null_best.std())
    z_score = (best_n - null_mean) / null_std if null_std > 0 else float("inf")
    diagnostics = {"best_n": best_n, "null_mean": null_mean, "null_std": null_std,
                   "z_score": z_score, "n_null_draws": n_null_draws}
    print(f"[solve-cell] index_known_cell: best_n={best_n} null_mean={null_mean:.1f} "
          f"null_std={null_std:.2f} z={z_score:.1f}")

    if best_n < min_accept or not (z_score > z_thresh):
        note = (f"best match {best_n}/{n_candidates} did not clear both the floor of "
                f"{min_accept} and a z-score of {z_thresh} over the null (z={z_score:.1f}) -- "
                "no second domain found in this pool.")
        print(f"[solve-cell] index_known_cell: {note}")
        return {"success": False, "n_reflections": n_candidates, "notes": [note],
                "indexed_mask": np.zeros(n_candidates, dtype=bool), "diagnostics": diagnostics}

    UBI_seed = np.linalg.inv(best_UB)
    hkl_float = (UBI_seed @ g_work.T).T
    hkl_round = np.round(hkl_float)
    indexed_mask = np.max(np.abs(hkl_float - hkl_round), axis=1) < tol
    hkl_int = hkl_round[indexed_mask]
    n_indexed = int(indexed_mask.sum())
    print(f"[solve-cell] index_known_cell: seed accepted, {n_indexed}/{n_candidates} "
          f"reflections assigned -- free-refining")

    sigma_g_1d = sigma_g_2pi / TWO_PI
    fit = refine_ub_from_gvectors(hkl_int, g_work[indexed_mask], sigma_g=sigma_g_1d)
    holo = holohedry_from_fit(fit)
    conv = to_conventional(fit.cell)

    result = {
        "success": True,
        "n_reflections": n_candidates,
        "n_indexed": n_indexed,
        "indexed_fraction": n_indexed / n_candidates if n_candidates else 0.0,
        "indexed_mask": indexed_mask,
        "cell": [float(v) for v in fit.cell],
        "cell_sigma": [float(v) for v in fit.cell_sigma],
        "rms_drlv": float(fit.rms_drlv),
        "determined": dict(fit.determined),
        "holohedry_system": holo.system, "holohedry_order": int(holo.order),
        "conventional_cell": [float(v) for v in conv.cell],
        "conventional_system": conv.system,
        "conventional_is_standard": bool(conv.is_standard),
        "conventional_centring_index": int(conv.centring_index),
        "diagnostics": diagnostics, "notes": [],
    }
    result.update(_reflection_fit_data(fit.UB, hkl_int, g_2pi[indexed_mask]))
    space_group = cfg.get("space_group")
    if space_group is not None:
        sg_diag = _systematic_absence_diagnostics(hkl_int, space_group)
        result["notes"].extend(sg_diag.pop("notes"))
        result.update(sg_diag)
    print(f"[solve-cell] index_known_cell: cell={tuple(round(v, 4) for v in result['cell'])} "
          f"rms_drlv={result['rms_drlv']:.5f} holohedry={holo.system}")

    pooled_dir = cfg.get("pooled_dir")
    if pooled_dir is not None:
        pooled_dir = Path(pooled_dir)
        pooled_dir.mkdir(parents=True, exist_ok=True)
        (pooled_dir / "index_known_cell_result.json").write_text(
            json.dumps({k: v for k, v in result.items() if k != "indexed_mask"}, indent=2))

    return result
