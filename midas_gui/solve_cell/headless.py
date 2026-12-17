"""Headless Solve Cell runner -- no Qt event loop, no GUI, no MCP.

``run_solve_cell_headless(spec)`` runs the same stage chain the Solve Cell tab
runs (ingest -> material filter -> index [ab-initio or known cell] -> refine)
through ``pipeline.run_stage`` and writes the result as a MIDAS project HDF5
that the GUI opens like one it saved itself (``project.read_solve_cell`` /
File > Open Project / the ``project_open`` control op).

The record layout (``meta`` dicts, array names, stage ``fields``) is copied
from ``SolveCellTab`` (``_snapshot_ingest``/``_panel_record``/``_write_sc_*``
and the ``_on_*_done`` handlers in ``tab_solve_cell.py``) -- that file is
deliberately NOT imported or refactored; keep the two in step by hand.

Speed (``solve_cell/accel.py``, spec key ``compute``): by default a run uses
every core -- ingest threads, several panels at once in worker processes when
free RAM allows, the strongest-N indexing trials in parallel processes, the
known-cell orientation search on threads or a GPU (CUDA / Apple MPS). CPU
results are identical to the serial code. To run several headless jobs side by
side on one machine, give each ``"compute": {"workers": k, "processes": false}``
(and ``blobs.max_workers``) so they do not oversubscribe the cores. A calling
script must guard its entry point with ``if __name__ == "__main__":`` (worker
processes are spawned); without it the run falls back to one process.
:func:`run_full_headless` chains steps 1-5 and 6-8 and builds the cached
viewer products on the side (see there).

It only writes its own ``project_path`` (built under a private temp name in the
same directory and renamed into place at the end, so a reader never sees a
half-written file). ``midas_gui.helpers`` (calibration parsing) is
imported lazily; it pulls in PyQt5 *modules* but never creates a
QApplication, so this works on a display-less host as long as PyQt5 is
installed. Pipeline ``print()`` output is captured (``log_tail`` in the
result, optional ``log`` callback) rather than left on stdout, so the CLI can
keep stdout for the JSON summary. Because that redirects ``sys.stdout``, do
not run two calls concurrently in different threads of one process -- use
processes.

Spec (all paths absolute or relative to the CWD)::

    {
      "project_path": "out/run.h5",          # required; must not exist unless overwrite
      "overwrite": false,
      "project_name": null,                   # default: file stem
      "output_dir": null,                     # optional: also write pipeline CSV/JSON (panel_NN/data, pooled/)

      # one panel inline ...
      "data_path": "...h5", "dataset": "entry/data/data",
      "frame_range": [start, stop] | null,    # stop exclusive, file frame indices
      "calibration": "...instr.json|paramstest|.poni",
      "omega": {"start": -30.0, "end": 29.0,       # commanded scan range
                "field": "entry/instrument/sample_stage/omega",
                "mode": "fit" | "nominal",   # default: "fit" when field is given and step/first_idx are not
                # fit: readback fitted against the frame counter (counter_field, default NDArrayUniqueId);
                #      step, first/last frame and per-frame omega from the fit (omega_map), clip_deg 0.5
                # nominal: omega = start + (frame - first_idx) * step
                "step": 0.1, "first_idx": 38,  # nominal only; first_idx omitted -> first in-range frame
                "ref_from_field": false},    # nominal: true -> omega at first_idx = measured field value
      # ... or several (pooled across panels, like the tab):
      "panels": [{"panel_id": 1, "data_path":..., "calibration":..., "omega": {...}, ...}, ...],

      "mask":   {"low_count_threshold": 0.0, "grow": 2,
                 "file": "bad_px_mask.tif",      # optional bad-pixel mask (non-zero = masked); .tif/.npy/.png
                 "sources": ["m1.tif", "dir/"]}, # more masks (files or folders of images); all are unioned
      "corrections": {                          # same fields as the GUI's dark / bright / background pickers
          "dark":       "dark.tif" | {"path": "dark.h5", "dataset": "exchange/data_dark", "start": 0, "end": -1},
          "bright":     {"path": "...", "dataset": "exchange/data", "start": 0, "end": -1},
          "bright_mode": "divide" | "subtract",
          "background": {"path": "...", "scale": 1.0}},   # file | folder | HDF5 dataset mean | .npy
      # `mask` and `corrections` can also be given per panel (merged key by key over the top-level ones)
      "live_frames": {"frac_of_median": 0.002},
      "blobs":  {"threshold": 15.0, "min_vol": 6, "min_frames": 2, "split_ratio": 3.0,
                 "gap_bridge": 21 (0 = off), "sector_candidates": [1,8,24,48,96],
                 "max_workers": null},           # ingest thread budget; null = compute.workers (all cores)
      "material_filter": {"enabled": true,
                          "materials": ["Diamond" | {Material fields...}],   # default Diamond
                          "n_mc": 200000, "rng_seed": 0},
      "instrument": {"apply_tx": true,           # use the calibration's tx (was always dropped before)
                     "wedge_deg": null,          # null -> calibration's Wedge (MIDAS param files), else 0
                     "omega_offsets": {"groups": {"run2": -0.6}, "panels": {"3": 0.1}}},  # known, added to omega
      "align": {"enabled": true,                 # pooled runs: omega offsets between groups of panels
                "group_by": "run" | "side" | "none",   # run = inferred from frame timestamps (fallback side)
                "groups": {"1": "A"},            # explicit overrides
                "n_domains": 3, "tol": 0.15, "ang_tol_deg": 0.25, "max_shift_deg": 2.0, "grid_step_deg": 0.02,
                "panel_test": {"enabled": true, "max_shift_deg": 0.5, "min_spots": 10, "n_sigma": 3,
                               "min_abs_deg": null}},   # gated per-panel offsets; null = half the omega step
      "index": {"method": "ab_initio" | "known_cell",
                "max_domains": 1,                # >1: index again on the leftover pool (more grains)
                "strongest_n": null,             # search the N most intense spots, then claim all; a list
                                                 # [500, 300, 200] tries each and keeps the biggest claim
                                                 # (multi-grain samples; see _index_once_strongest)
                "claim_ang_tol_deg": null,       # angular claim gate (deg); "auto" = 1.5 x median omega
                                                 # sigma of the strongest spots, >= 0.3
                "later_domains": "ab_initio",    # or "same_lattice": domains 2+ = known-cell search
                                                 # (P1) with domain 1's refined cell
                "sigma_g": 0.005, "min_reflections": 20, "tol": 0.15,
                "known_cell": {"cell": [a,b,c,alpha,beta,gamma], "space_group": 1,
                               "tol": 0.15, "n_search": 200000, "min_accept": 20}},
      "torch_threads": null,
      "compute": {"device": "auto" | "cpu" | "cuda" | "mps",   # GPU for the orientation search (and, on
                                                               # CUDA, the background); auto = best present
                  "workers": null,               # CPU threads (null = every core)
                  "panel_workers": null,         # panels at once (null = as many as fit in free RAM)
                  "processes": true}             # worker processes (panels, indexing trials, steps 6-8)
    }

Per-panel keys override the top-level ones; ``omega`` merges key by key.

Result::

    {"status": "ok" | "no_solution" | "error", "error": str | None,
     "project_path": str | None, "cell": [6] | None, "cell_sigma": [6] | None,
     "holohedry": str | None, "conventional_cell": [6] | None,
     "conventional_system": str | None, "rms_drlv": float | None,
     "indexed_fraction": float | None, "n_reflections": int | None,
     "n_spots": int, "n_candidates": int, "n_panels": int,
     "omega": {panel_id: {...resolved mapping...}}, "timings": {stage: seconds},
     "groups": {panel_id: {group, side, t_first, known_offset_deg}}, "group_source": str,
     "alignment": {group_offsets, group_sigma, panel_screen, panel_offsets, ...},
     "domains": [{label, n_indexed, cell, rms_drlv, UB, per_panel}],
     "warnings": [...], "log_tail": [...]}

``no_solution`` = the pipeline ran but indexing found no cell (the project is
still written, like the GUI would on an unsuccessful ab-initio run).
"""
from __future__ import annotations

import contextlib
import functools
import io
import json
import os
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Callable, Optional

import numpy as np

from . import pipeline as solve_pipeline
from . import omega_map
from . import frame_source, beamline_profiles

DEFAULT_DATASET = "entry/data/data"
_PREVIEW_ARRAYS = ("mask", "background_subtracted", "background_subtracted_max_projection")

# SolveCellTab's stage widgets and their defaults (``_stage_state_widgets``).
_KS_KEYS = ("a", "b", "c", "alpha", "beta", "gamma", "sg", "n_search", "tol", "min_accept")


# ═════════════════════════════════════════════════════════════════════════════
#  spec handling
# ═════════════════════════════════════════════════════════════════════════════

class SpecError(ValueError):
    """The spec is missing/inconsistent (reported as status='error')."""


def _expand_beamline(spec: dict, result: dict) -> dict:
    """Beamline-level spec -> generic spec (``beamline_profiles``); records the profile used."""
    try:
        out = beamline_profiles.expand_spec(spec)
    except (ValueError, FileNotFoundError) as exc:
        raise SpecError(f"beamline profile: {exc}") from None
    result["beamline"] = out.get("beamline") or beamline_profiles.DEFAULT_PROFILE
    if out.get("beamline_info"):
        result["beamline_info"] = out["beamline_info"]
        result["warnings"] += list(out["beamline_info"].get("warnings") or [])
    return out


def _panel_specs(spec: dict) -> list:
    """Normalised per-panel spec dicts (top-level keys are defaults)."""
    inherit = ("data_path", "dataset", "frame_range", "calibration", "omega")
    raw = spec.get("panels")
    if not raw:
        raw = [{}]
    out, used = [], set()
    for i, p in enumerate(raw):
        merged = {k: spec[k] for k in inherit if k in spec}
        merged.update({k: v for k, v in p.items() if k != "omega"})
        merged["omega"] = {**(spec.get("omega") or {}), **(p.get("omega") or {})}
        pid = int(p.get("panel_id", i + 1))
        if pid in used:
            raise SpecError(f"duplicate panel_id {pid}")
        used.add(pid)
        merged["panel_id"] = pid
        for req in ("data_path", "calibration"):
            if not merged.get(req):
                raise SpecError(f"panel {pid}: {req!r} is required")
        if not Path(merged["data_path"]).is_file():
            raise SpecError(f"panel {pid}: no such data file {merged['data_path']}")
        if not Path(merged["calibration"]).is_file():
            raise SpecError(f"panel {pid}: no such calibration file {merged['calibration']}")
        merged.setdefault("dataset", DEFAULT_DATASET)
        om = merged["omega"]
        for req in ("start", "end"):
            if om.get(req) is None:
                raise SpecError(f"panel {pid}: omega.{req} is required")
        out.append(merged)
    return out


def _load_mask_file(path: str, shape_zy: tuple) -> np.ndarray:
    """Bad-pixel mask (non-zero = masked) from a .tif/.npy file; must match (n_pix_z, n_pix_y)."""
    p = Path(path).expanduser()
    if not p.is_file():
        raise SpecError(f"mask.file: no such file {p}")
    if p.suffix.lower() == ".npy":
        m = np.load(p)
    else:
        from PIL import Image
        m = np.array(Image.open(p))
    m = np.asarray(m) != 0
    if m.shape != tuple(shape_zy):
        raise SpecError(f"mask.file {p.name} has shape {m.shape}, detector frames are {tuple(shape_zy)}")
    return m


def _mask_array(path: str, shape_zy: tuple) -> np.ndarray:
    """One mask file or a folder of mask images (union): non-zero = masked."""
    p = Path(path).expanduser()
    if p.is_dir():
        files = sorted(q for q in p.iterdir() if q.suffix.lower() in (".tif", ".tiff", ".npy", ".png"))
        if not files:
            raise SpecError(f"mask folder {p} has no .tif/.npy/.png files")
        out = None
        for q in files:
            m = _mask_array(str(q), shape_zy)
            out = m if out is None else (out | m)
        return out
    return _load_mask_file(str(p), shape_zy)


def _build_user_mask(mask_cfg: dict, shape_zy: tuple):
    """Union of ``mask.file`` and every ``mask.sources`` entry (files/folders). Returns
    (bool array | None, [GUI MaskSelector source entries])."""
    paths = ([mask_cfg["file"]] if mask_cfg.get("file") else []) + list(mask_cfg.get("sources") or [])
    out, rec = None, []
    for path in paths:
        m = _mask_array(path, shape_zy)
        out = m if out is None else (out | m)
        rec.append({"kind": "folder" if Path(path).expanduser().is_dir() else "file",
                    "path": str(Path(path).expanduser()), "enabled": True})
    return out, rec


_ARRAY_SUFFIX = (".npy",)
_H5_SUFFIX = (".h5", ".hdf5", ".nxs", ".hdf")


def _field_array(fs, frame_shape: tuple, label: str, pid) -> tuple:
    """dark/bright/background field -> (float32 (z, y) array, GUI FieldSelector state).

    ``fs`` is a path string or ``{"path", "dataset", "start", "end", "scale"}``. A single image file,
    a folder of images, an HDF5 dataset (mean over frames start..end inclusive, end -1 = last) or a
    ``.npy`` 2-D array -- the same reductions the GUI's field pickers use (``helpers.average_field``)."""
    d = {"path": fs} if isinstance(fs, (str, os.PathLike)) else dict(fs or {})
    path = d.get("path")
    if not path:
        raise SpecError(f"panel {pid}: {label}.path is required")
    path = str(Path(path).expanduser())
    if not os.path.exists(path):
        raise SpecError(f"panel {pid}: {label}: no such file/folder {path}")
    dataset = d.get("dataset") or ("exchange/data_dark" if label == "dark" else "exchange/data")
    start, end = int(d.get("start", 0)), int(d.get("end", -1))
    if os.path.isdir(path):
        kind = "folder"
    elif path.lower().endswith(_H5_SUFFIX):
        kind = "hdf5"
    else:
        kind = "file"
    if path.lower().endswith(_ARRAY_SUFFIX):
        arr = np.asarray(np.load(path), dtype=np.float32)
        arr = arr.mean(axis=0) if arr.ndim == 3 else arr
    else:
        from midas_gui.helpers import average_field
        arr = np.asarray(average_field(kind, path, dataset, start, end), dtype=np.float32)
    if arr.shape != tuple(frame_shape):
        raise SpecError(f"panel {pid}: {label} shape {arr.shape} != frame shape {tuple(frame_shape)}")
    scale = float(d.get("scale", 1.0))
    state = {"path": path, "checked": True, "dataset": dataset, "start": start, "end": end}
    return (arr * scale if label == "background" else arr), state, scale


def _build_corrections(c: dict, frame_shape: tuple, pid):
    """``corrections`` spec -> (pipeline corrections dict, loader-state records for the project)."""
    unknown = set(c) - {"dark", "bright", "bright_mode", "background"}
    if unknown:
        raise SpecError(f"corrections: unknown key(s) {sorted(unknown)}")
    mode = c.get("bright_mode", "divide")
    if mode not in ("divide", "subtract"):
        raise SpecError("corrections.bright_mode must be 'divide' or 'subtract'")
    out, rec = {}, {}
    for label in ("dark", "bright", "background"):
        if c.get(label):
            arr, state, scale = _field_array(c[label], frame_shape, label, pid)
            out[label] = arr
            if label == "bright":
                state["mode"] = 0 if mode == "divide" else 1
            if label == "background":
                state["scale"] = scale
            rec[label] = state
    if "bright" in out:
        out["bright_mode"] = mode
    return out, rec


def _load_calibration(path: str) -> dict:
    """Same parse as ``PanelCard._load_calib_from_path`` (tab_solve_cell.py)."""
    from midas_gui.helpers import geometry_fields_from_file
    g = geometry_fields_from_file(path)
    nry = int(g["NrPixelsY"]) if g.get("NrPixelsY") else None
    nrz = int(g["NrPixelsZ"]) if g.get("NrPixelsZ") else None
    geometry = {
        "Lsd": float(g["Lsd"]), "BC_y": float(g["BC_y"]), "BC_z": float(g["BC_z"]),
        "ty": float(g.get("ty") or 0.0), "tz": float(g.get("tz") or 0.0),
        "wavelength_A": float(g["wavelength_A"]), "px_um": float(g["pxY"]),
        "nrpixels_y": nry, "nrpixels_z": nrz,
        "im_trans": [int(c) for c in g.get("im_trans") or []],
        "im_trans_in_file": bool(g.get("im_trans_in_file", False)),
    }
    record = {"path": str(path), "geometry": dict(geometry)}
    try:
        p = Path(path)
        if p.stat().st_size <= 1_000_000:
            record["file_name"] = p.name
            record["file_text"] = p.read_text(errors="replace")
    except OSError:
        pass
    return geometry, record, float(g.get("tx") or 0.0)


def _calib_wedge(calib_record: dict) -> float:
    """``Wedge`` from a MIDAS parameter-file calibration (0 when absent or not a text file)."""
    import re
    m = re.search(r"^\s*Wedge\s+([-+0-9.eE]+)", calib_record.get("file_text") or "", re.M)
    return float(m.group(1)) if m else 0.0


def _scan_times(path) -> tuple:
    """(first, last) frame time (Unix s) from the areaDetector timestamps, or (None, None)."""
    import h5py
    if frame_source.is_tiff_path(path):
        return None, None
    try:
        with h5py.File(str(path), "r") as f:
            if omega_map.TS_SEC_FIELD in f and omega_map.TS_NSEC_FIELD in f:
                t = (np.asarray(f[omega_map.TS_SEC_FIELD][()], float)
                     + 1e-9 * np.asarray(f[omega_map.TS_NSEC_FIELD][()], float))
            elif omega_map.TS_FLOAT_FIELD in f:
                t = np.asarray(f[omega_map.TS_FLOAT_FIELD][()], float)
            else:
                return None, None
    except OSError:
        return None, None
    t = t.ravel()
    if not t.size or not np.isfinite(t).all() or t.max() <= 0:
        return None, None
    return float(t.min() + omega_map.EPICS_EPOCH_OFFSET_S), float(t.max() + omega_map.EPICS_EPOCH_OFFSET_S)


def resolve_groups(spec: dict, panel_info: dict) -> tuple:
    """``{panel: group}`` and how it was decided.

    ``align.group_by``: ``"run"`` (default; acquisition runs inferred from the frame timestamps --
    the 3-ID-C area-detector files carry no run id), ``"side"`` (side of the beam, from each
    calibration), ``"none"`` (one group). Runs fall back to sides when a panel has no timestamps.
    ``align.groups`` ({panel: name}) overrides any panel."""
    a = spec.get("align") or {}
    by = a.get("group_by", "run")
    if by not in ("run", "side", "none"):
        raise SpecError(f"align.group_by must be 'run', 'side' or 'none', got {by!r}")
    source = by
    if by == "run":
        times = {pid: (i["t_first"], i["t_last"]) for pid, i in panel_info.items()}
        g = omega_map.infer_run_groups(times, float(a.get("gap_factor", omega_map.RUN_GAP_FACTOR_DEFAULT)))
        if len(g) == len(panel_info):
            groups, source = g, "run (inferred from frame timestamps)"
        else:
            groups, source = {pid: i["side"] for pid, i in panel_info.items()}, "side (no timestamps)"
    elif by == "side":
        groups = {pid: i["side"] for pid, i in panel_info.items()}
    else:
        groups = {pid: "all" for pid in panel_info}
    for k, v in (a.get("groups") or {}).items():
        if int(k) in groups:
            groups[int(k)] = str(v)
            source += " + explicit"
    return groups, source


def resolve_omega(data_path: str, om: dict, frame_range, n_file_frames: int) -> dict:
    """The panel's omega mapping in FILE frame indices, valid for ``first_idx <= frame <= last_idx``.

    Two modes (``om["mode"]``):

    * ``"fit"`` -- default when ``field`` is given and neither ``step`` nor ``first_idx`` is: the
      readback is fitted against the detector frame counter (``counter_field``, default
      ``NDArrayUniqueId``; file index if absent) over the frames inside ``[start, end]``
      (:func:`omega_map.omega_mapping`). ``step`` = fitted slope, ``first_idx``/``last_idx`` = first/
      last frame whose fitted omega is inside the range, ``ref_deg`` = fitted omega at ``first_idx``,
      and every frame gets the line's value at its counter (``omega_per_frame``), so dropped frames
      are handled. ``clip_deg`` (0.5) sets the outlier clip.
    * ``"nominal"`` -- ``omega(frame) = ref_deg + (frame - first_idx) * step`` (the GUI's mapping):
      ``first_idx`` auto-detected (first frame whose ``field`` omega lies in [start, end]) when not
      given; ``step`` from a line fit of the readback when not given; ``ref_deg`` = ``start`` unless
      ``ref_from_field``.
    """
    import h5py
    from . import omega_map
    start, end = float(om["start"]), float(om["end"])
    field = om.get("field") or ""
    lo_f, hi_f = (0, n_file_frames) if frame_range is None else frame_range
    mode = om.get("mode") or ("fit" if field and om.get("step") is None and om.get("first_idx") is None
                              else "nominal")
    if mode not in ("fit", "nominal"):
        raise SpecError(f"omega.mode must be 'fit' or 'nominal', got {mode!r}")
    if mode == "fit":
        if not field:
            raise SpecError("omega.mode 'fit' needs omega.field (the per-frame readback)")
        try:
            arr = omega_map.read_scan_arrays(
                data_path, field, om.get("counter_field", omega_map.UID_FIELD_DEFAULT))
        except KeyError as exc:
            raise SpecError(str(exc)) from None
        cnt = arr["counter"]
        if cnt is not None and cnt.size != arr["readback"].size:
            cnt = None
        try:
            m = omega_map.omega_mapping(arr["readback"], cnt, start=start, end=end,
                                        frame_range=(lo_f, hi_f),
                                        clip_deg=float(om.get("clip_deg", omega_map.CLIP_DEG_DEFAULT)))
        except ValueError as exc:
            raise SpecError(f"omega fit: {exc}") from None
        m.update({"field": field, "t_first": arr["t_first"], "t_last": arr["t_last"]})
        return m

    measured = None
    omega_arr = None
    if field:
        with h5py.File(str(data_path), "r") as f:
            if field not in f:
                raise SpecError(f"omega field {field!r} not found in {data_path}")
            omega_arr = np.asarray(f[field][()], float).ravel()
    first = om.get("first_idx")
    if first is None:
        if omega_arr is None:
            first = lo_f
        else:
            lo, hi = (start, end) if start <= end else (end, start)
            idx = np.flatnonzero((omega_arr >= lo) & (omega_arr <= hi))
            idx = idx[(idx >= lo_f) & (idx < hi_f)]
            if idx.size == 0:
                raise SpecError(
                    f"no frames have {field!r} in [{lo:g}, {hi:g}] deg within frames "
                    f"[{lo_f}, {hi_f}) (field range [{omega_arr.min():g}, {omega_arr.max():g}])")
            first = int(idx[0])
    first = int(first)
    if omega_arr is not None and 0 <= first < len(omega_arr):
        measured = float(omega_arr[first])
    step = om.get("step")
    if step is None:
        if omega_arr is None:
            raise SpecError("omega.step is required when no omega.field is given")
        # slope of a line through the in-range readbacks; NOT the median readback difference,
        # which measures the readback refresh jump when it updates slower than the frame rate
        lo, hi = (start, end) if start <= end else (end, start)
        win = np.arange(first, hi_f)
        win = win[(omega_arr[win] >= lo) & (omega_arr[win] <= hi)]
        if win.size < 3:
            raise SpecError("cannot estimate omega.step from the field; pass it explicitly")
        step = omega_map.fit_omega_line(omega_arr, np.arange(omega_arr.size, dtype=float), win)["slope"]
    step = float(step)
    ref = measured if (om.get("ref_from_field") and measured is not None) else start
    if step == 0.0:
        raise SpecError("omega.step is 0 -- every frame would get the same omega")
    n = int(round((end - start) / step))
    last = first + max(n, 0)
    return {"mode": "nominal", "start": start, "end": end, "step": step, "first_idx": first,
            "last_idx": last, "ref_deg": float(ref), "field": field, "measured_first_deg": measured}


def _stage_fields(spec: dict, blobs: dict, mask: dict, index_cfg: dict, mf_state: dict,
                  output_dir: Optional[str]) -> dict:
    """The ``fields`` dict ``SolveCellTab._stage_fields`` records (keys per its
    ``_stage_state_widgets`` + ``material_filter``)."""
    ks = index_cfg.get("known_cell") or {}
    cell = list(ks.get("cell") or (5.0, 5.0, 5.0, 90.0, 90.0, 90.0))
    ks_state = {"a": cell[0], "b": cell[1], "c": cell[2], "alpha": cell[3], "beta": cell[4],
                "gamma": cell[5], "sg": int(ks.get("space_group", 1)),
                "n_search": int(ks.get("n_search", solve_pipeline.RANDOM_SEARCH_N_DEFAULT)),
                "tol": float(ks.get("tol", solve_pipeline.RANDOM_SEARCH_TOL_DEFAULT)),
                "min_accept": int(ks.get("min_accept", solve_pipeline.RANDOM_SEARCH_MIN_ACCEPT_DEFAULT))}
    ks_default = {"a": 5.0, "b": 5.0, "c": 5.0, "alpha": 90.0, "beta": 90.0, "gamma": 90.0,
                  "sg": 1, "n_search": solve_pipeline.RANDOM_SEARCH_N_DEFAULT,
                  "tol": solve_pipeline.RANDOM_SEARCH_TOL_DEFAULT,
                  "min_accept": solve_pipeline.RANDOM_SEARCH_MIN_ACCEPT_DEFAULT}
    gap = int(blobs.get("gap_bridge", solve_pipeline.GAP_BRIDGE_DEFAULT))
    known = index_cfg["method"] == "known_cell"
    fields = {
        "proj_dir": output_dir or "",
        "low_count": float(mask.get("low_count_threshold", solve_pipeline.LOW_COUNT_THRESHOLD_DEFAULT)),
        "mask_grow": int(mask.get("grow", solve_pipeline.MASK_GROW_DEFAULT)),
        "blob_thresh": float(blobs.get("threshold", solve_pipeline.BLOB_THRESHOLD_DEFAULT)),
        "blob_minvol": int(blobs.get("min_vol", solve_pipeline.BLOB_MIN_VOL_DEFAULT)),
        "blob_minframes": int(blobs.get("min_frames", solve_pipeline.BLOB_MIN_FRAMES_DEFAULT)),
        "split_ratio": float(blobs.get("split_ratio", solve_pipeline.SPLIT_RATIO_DEFAULT)),
        "gap_bridge": gap if gap > 0 else solve_pipeline.GAP_BRIDGE_DEFAULT,
        "gap_bridge_on": gap > 0,
        "ingest_max_workers": int(blobs.get("max_workers", 1)),
        "sector_candidates": ",".join(str(int(n)) for n in blobs.get(
            "sector_candidates", solve_pipeline.SECTOR_CANDIDATES_DEFAULT)),
        "sigma_g": float(index_cfg.get("sigma_g", solve_pipeline.SIGMA_G_DEFAULT)),
        "min_refl": int(index_cfg.get("min_reflections", solve_pipeline.MIN_REFLECTIONS_DEFAULT)),
        "tol_override": float(index_cfg.get("tol") if index_cfg.get("tol") is not None
                              else solve_pipeline.AB_INITIO_TOL_DEFAULT),
        "index_method": "Known structure" if known else "Free (ab-initio)",
        "leftover_method": "Free (ab-initio)",
    }
    for key in _KS_KEYS:
        fields[f"ks3_{key}"] = ks_state[key] if known else ks_default[key]
        fields[f"ks5_{key}"] = ks_default[key]
    fields["material_filter"] = mf_state
    return fields


def _material_state(spec_mf: dict) -> dict:
    from . import material_filter as mf
    mats_in = spec_mf.get("materials")
    if mats_in is None:
        mats_in = ["Diamond"]
    mats = []
    for m in mats_in:
        if isinstance(m, str):
            if m not in mf.PRESETS:
                raise SpecError(f"unknown material preset {m!r} (one of {sorted(mf.PRESETS)})")
            mats.append(mf.preset(m).to_dict())
        else:
            mats.append(mf.Material.from_dict(m).to_dict())
    return {"enabled": bool(spec_mf.get("enabled", True)), "materials": mats,
            "n_mc": int(spec_mf.get("n_mc", solve_pipeline.N_MC_DEFAULT)),
            "rng_seed": int(spec_mf.get("rng_seed", solve_pipeline.RNG_SEED_DEFAULT))}


# ═════════════════════════════════════════════════════════════════════════════
#  frame loading
# ═════════════════════════════════════════════════════════════════════════════

def _h5_shape(path: str, dataset: str) -> tuple:
    """Frame-stack shape of an HDF5 dataset or a TIFF series (``frame_source``)."""
    try:
        return frame_source.frames_shape(path, dataset)
    except (KeyError, ValueError, FileNotFoundError) as exc:
        raise SpecError(str(exc)) from None


def _load_frames(path: str, dataset: str, lo: int, hi: int) -> np.ndarray:
    with frame_source.open_frames(path, dataset) as src:
        return np.asarray(src[lo:hi])        # raw dtype: the sentinel test needs it


# ═════════════════════════════════════════════════════════════════════════════
#  the runner
# ═════════════════════════════════════════════════════════════════════════════

class _LogCapture(io.TextIOBase):
    def __init__(self, sink: list, forward: Optional[Callable[[str], None]]):
        import threading
        self._sink, self._fwd, self._buf = sink, forward, ""
        self._lock = threading.RLock()       # panels / trials print from worker threads

    def write(self, s):
        with self._lock:
            self._buf += s
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                self._sink.append(line)
                if self._fwd:
                    try:
                        self._fwd(line)
                    except Exception:
                        pass
        return len(s)

    def flush(self):
        pass


def run_solve_cell_headless(spec: dict, log: Optional[Callable[[str], None]] = None) -> dict:
    """Run the Solve Cell chain described by ``spec`` and write the project.
    Never raises for analysis/spec problems -- see the module docstring for the
    returned dict (``status`` / ``error``)."""
    from midas_gui import project

    t_all = time.time()
    log_lines: list = []
    result = {
        "status": "error", "error": None, "project_path": None, "cell": None, "cell_sigma": None,
        "holohedry": None, "conventional_cell": None, "conventional_system": None,
        "rms_drlv": None, "indexed_fraction": None, "n_reflections": None,
        "n_spots": 0, "n_candidates": 0, "n_panels": 0, "omega": {}, "timings": {},
        "warnings": [], "log_tail": log_lines,
    }
    cap = _LogCapture(log_lines, log)
    try:
        with contextlib.redirect_stdout(cap), contextlib.redirect_stderr(cap):
            _run(spec, result, project)
    except Exception as exc:
        result["status"] = "error"
        result["error"] = (f"{type(exc).__name__}: {exc}" if isinstance(exc, SpecError)
                           else traceback.format_exc())
        # a failure after ingest still leaves the partial project (written by _run)
    finally:
        del log_lines[:-200]
        result["timings"]["total"] = round(time.time() - t_all, 3)
    return result


def _build_panel(p: dict, spec: dict, mask_cfg: dict, live_cfg: dict, blobs_cfg: dict,
                 out_root, result: dict):
    """Calibration, omega mapping and the pipeline cfg of ONE panel (shared by solve-cell and tuning)."""
    pid = p["panel_id"]
    geometry, calib_record, tx = _load_calibration(p["calibration"])
    shape = _h5_shape(p["data_path"], p["dataset"])
    if len(shape) != 3:
        raise SpecError(f"panel {pid}: dataset {p['dataset']} has shape {shape}, expected 3-D")
    fr = p.get("frame_range")
    lo, hi = (0, shape[0]) if not fr else (max(int(fr[0]), 0), min(int(fr[1]), shape[0]))
    if hi <= lo:
        raise SpecError(f"panel {pid}: empty frame_range {fr} for {shape[0]} frames")
    om = resolve_omega(p["data_path"], p["omega"], None if not fr else (lo, hi), shape[0])
    if not (lo <= om["first_idx"] < hi):
        raise SpecError(f"panel {pid}: omega first_idx {om['first_idx']} lies outside the "
                        f"loaded frames [{lo}, {hi})")
    per_frame = om.pop("omega_per_frame", None)
    if per_frame is not None and om.get("step") is not None:
        om["note"] = "omega fitted against the frame counter (omega_map)"
    result["omega"][str(pid)] = om
    inst = spec.get("instrument") or {}
    wedge = inst.get("wedge_deg")
    if wedge is None:
        wedge = _calib_wedge(calib_record)
    wedge = float(wedge or 0.0)
    tx_used = float(tx) if inst.get("apply_tx", True) else 0.0
    t_first, t_last = om.get("t_first"), om.get("t_last")
    if t_first is None:
        t_first, t_last = _scan_times(p["data_path"])
    if not geometry["im_trans_in_file"]:
        result["warnings"].append(
            f"panel {pid}: calibration does not declare im_trans; none applied")
    # the pipeline sees the loaded sub-stack: shift file indices down by lo
    geometry_run = dict(geometry)
    geometry_run.update({
        "omega_ref_frame_idx": om["first_idx"] - lo, "omega_ref_deg": om["ref_deg"],
        "omega_last_frame_idx": om["last_idx"] - lo, "omega_step_deg": om["step"],
        "tx": tx_used, "wedge_deg": wedge})
    if per_frame is not None:
        geometry_run["omega_deg_per_frame"] = np.asarray(per_frame, float)[lo:hi]
    # ...but the record keeps file indices (what the GUI would show/reload)
    geometry_rec = dict(geometry)
    geometry_rec.update({
        "omega_ref_frame_idx": om["first_idx"], "omega_ref_deg": om["ref_deg"],
        "omega_last_frame_idx": om["last_idx"], "omega_step_deg": om["step"],
        "omega_mode": om.get("mode", "nominal"), "omega_offset_deg": 0.0,
        "tx": tx_used, "wedge_deg": wedge})
    pdir = (out_root / solve_pipeline.panel_dir_name(pid) / "data") if out_root else None
    cfg = {
        "geometry": geometry_run, "corrections": {},
        "mask": {"low_count_threshold": mask_cfg.get(
            "low_count_threshold", solve_pipeline.LOW_COUNT_THRESHOLD_DEFAULT),
            "grow": mask_cfg.get("grow", solve_pipeline.MASK_GROW_DEFAULT)},
        "blobs": {"threshold": blobs_cfg.get("threshold", solve_pipeline.BLOB_THRESHOLD_DEFAULT),
                  "min_vol": blobs_cfg.get("min_vol", solve_pipeline.BLOB_MIN_VOL_DEFAULT),
                  "min_frames": blobs_cfg.get("min_frames", solve_pipeline.BLOB_MIN_FRAMES_DEFAULT),
                  "split_ratio": blobs_cfg.get("split_ratio", solve_pipeline.SPLIT_RATIO_DEFAULT),
                  "gap_bridge": blobs_cfg.get("gap_bridge", solve_pipeline.GAP_BRIDGE_DEFAULT),
                  "sector_candidates": tuple(blobs_cfg.get(
                      "sector_candidates", solve_pipeline.SECTOR_CANDIDATES_DEFAULT)),
                  "max_workers": int(blobs_cfg["max_workers"])},
        "panel_dir": pdir, "preview_frame_index": 0,
    }
    # mask sources / dark / bright / background: top-level values, overridden key by key per panel
    pmask = {**mask_cfg, **(p.get("mask") or {})}
    user_mask, mask_rec = _build_user_mask(pmask, shape[1:])
    if user_mask is not None:
        cfg["mask"]["user_mask"] = user_mask
    cfg["corrections"], corr_rec = _build_corrections(
        {**(spec.get("corrections") or {}), **(p.get("corrections") or {})}, shape[1:], pid)
    loader_rec = {"mask": {"sources": mask_rec}, **corr_rec}
    if live_cfg:
        cfg["live_frames"] = live_cfg
    cfg["_load"] = (p["data_path"], p["dataset"], lo, hi)
    info = {"spec": p, "shape": shape, "lo": lo, "hi": hi, "om": om,
            "geometry_rec": geometry_rec, "calib_record": calib_record, "tx": tx,
            "geometry": geometry, "loader": loader_rec, "wedge_deg": wedge, "tx_used": tx_used,
            "side": omega_map.panel_side(geometry), "t_first": t_first, "t_last": t_last,
            "user_mask": user_mask}
    return pid, cfg, info


_CONF_RANK = {"high": 2, "medium": 1, "low": 0}


def run_tune_headless(spec: dict, log: Optional[Callable[[str], None]] = None) -> dict:
    """Suggest ingest parameters (mask threshold, sectors, blob cuts) for the panels of ``spec``.

    Same spec as :func:`run_solve_cell_headless` (data, calibration, omega, mask, corrections,
    live_frames; ``project_path`` is NOT needed and nothing is written), plus::

        "tune": {"sectors": [1, 24, 96], "workers": null, "panels": [1, 2]}   # all optional

    Runs pipeline stage ``tune_ingest`` (``tuning.suggest_ingest_params``) on each panel -- the same
    thing as Solve Cell tab -> Ingest -> Suggest parameters. Advisory: returns
    ``{"status": "ok"|"error", "error", "suggestion", "confidence", "by_panel": {pid: {suggestion,
    confidence, warnings, evidence, report, n_frames}}, "warnings", "omega", "timings", "log_tail"}``
    where ``suggestion`` is the one from the most confident panel (feed it into ``mask`` / ``blobs``
    of a solve-cell spec via :func:`suggestion_to_spec`). Never raises for analysis/spec problems."""
    t_all = time.time()
    log_lines: list = []
    result = {"status": "error", "error": None, "suggestion": None, "confidence": None, "by_panel": {},
              "n_panels": 0, "omega": {}, "timings": {}, "warnings": [], "log_tail": log_lines}
    cap = _LogCapture(log_lines, log)
    try:
        with contextlib.redirect_stdout(cap), contextlib.redirect_stderr(cap):
            _run_tune(spec, result)
    except Exception as exc:
        result["status"] = "error"
        result["error"] = (f"{type(exc).__name__}: {exc}" if isinstance(exc, SpecError)
                           else traceback.format_exc())
    finally:
        del log_lines[:-200]
        result["timings"]["total"] = round(time.time() - t_all, 3)
    return result


def _run_tune(spec: dict, result: dict) -> None:
    from .tuning import format_report
    spec = _expand_beamline(spec, result)
    panels = _panel_specs(spec)
    tune = dict(spec.get("tune") or {})
    want = {int(i) for i in tune["panels"]} if tune.get("panels") else None
    mask_cfg = dict(spec.get("mask") or {})
    live_cfg = dict(spec.get("live_frames") or {})
    blobs_cfg = dict(spec.get("blobs") or {})
    if spec.get("torch_threads"):
        import torch
        torch.set_num_threads(int(spec["torch_threads"]))
    _configure_compute(spec, blobs_cfg)
    panels = [p for p in panels if want is None or p["panel_id"] in want]
    if not panels:
        raise SpecError("tune.panels matches no panel")
    result["n_panels"] = len(panels)
    for p in panels:
        t0 = time.time()
        pid, cfg, _info = _build_panel(p, spec, mask_cfg, live_cfg, blobs_cfg, None, result)
        _attach_frames(cfg)
        if tune.get("sectors"):
            cfg["sectors"] = [int(n) for n in tune["sectors"]]
        cfg["workers"] = tune.get("workers")
        res = solve_pipeline.run_stage("tune_ingest", cfg)
        res["report"] = format_report(res)
        res["seconds"] = round(time.time() - t0, 1)
        result["by_panel"][str(pid)] = res
        result["warnings"] += [f"panel {pid}: {w}" for w in res.get("warnings", [])]
    best = max(result["by_panel"].values(), key=lambda r: _CONF_RANK.get(r.get("confidence"), -1))
    result["suggestion"], result["confidence"] = best["suggestion"], best["confidence"]
    result["status"] = "ok"


def suggestion_to_spec(suggestion: dict) -> dict:
    """Tuning ``suggestion`` (GUI field names) -> the ``mask`` / ``blobs`` parts of a solve-cell spec."""
    s = suggestion or {}
    out = {"mask": {}, "blobs": {}}
    for k, dst in (("low_count_threshold", ("mask", "low_count_threshold")), ("mask_grow", ("mask", "grow")),
                   ("blob_thresh", ("blobs", "threshold")), ("blob_threshold", ("blobs", "threshold")),
                   ("blob_minvol", ("blobs", "min_vol")), ("blob_min_vol", ("blobs", "min_vol")),
                   ("blob_minframes", ("blobs", "min_frames")), ("blob_min_frames", ("blobs", "min_frames"))):
        if s.get(k) is not None:
            out[dst[0]][dst[1]] = s[k]
    if s.get("sector_candidates") not in (None, ""):
        sc = s["sector_candidates"]
        out["blobs"]["sector_candidates"] = ([int(x) for x in str(sc).split(",") if x.strip()]
                                             if isinstance(sc, str) else [int(x) for x in sc])
    return out


def _configure_compute(spec: dict, blobs_cfg: dict) -> None:
    """Apply ``spec["compute"]`` (device / CPU threads / panel workers, see ``accel``) and default
    the ingest thread budget to it (``blobs.max_workers``; it used to default to 1 = serial)."""
    from . import accel
    try:
        accel.configure(spec.get("compute"))
    except ValueError as exc:
        raise SpecError(str(exc)) from None
    blobs_cfg.setdefault("max_workers", accel.cpu_workers())
    print(f"[solve-cell] headless: {accel.describe()}")


def _run(spec: dict, result: dict, project) -> None:
    spec = _expand_beamline(spec, result)
    import pandas as pd

    ppath = spec.get("project_path")
    if not ppath:
        raise SpecError("'project_path' is required")
    ppath = Path(ppath).expanduser().resolve()
    if ppath.exists() and not spec.get("overwrite", False):
        raise SpecError(f"{ppath} already exists (pass overwrite=true to replace it)")
    ppath.parent.mkdir(parents=True, exist_ok=True)

    panels = _panel_specs(spec)
    mask_cfg = dict(spec.get("mask") or {})
    live_cfg = dict(spec.get("live_frames") or {})
    blobs_cfg = dict(spec.get("blobs") or {})
    index_cfg = dict(spec.get("index") or {})
    index_cfg["method"] = {"ab_initio": "ab_initio", "known_cell": "known_cell"}.get(
        index_cfg.get("method", "ab_initio"))
    if index_cfg["method"] is None:
        raise SpecError("index.method must be 'ab_initio' or 'known_cell'")
    if index_cfg["method"] == "known_cell":
        kc = (index_cfg.get("known_cell") or {}).get("cell")
        if not kc or len(kc) != 6:
            raise SpecError("index.known_cell.cell needs 6 values (a b c alpha beta gamma)")
    mf_state = _material_state(spec.get("material_filter") or {})
    output_dir = spec.get("output_dir")
    out_root = Path(output_dir).expanduser().resolve() if output_dir else None
    sigma_g = float(index_cfg.get("sigma_g", solve_pipeline.SIGMA_G_DEFAULT))
    if spec.get("torch_threads"):
        import torch
        torch.set_num_threads(int(spec["torch_threads"]))
    _configure_compute(spec, blobs_cfg)
    if index_cfg.get("strongest_n") and isinstance(index_cfg["strongest_n"], (list, tuple)):
        from . import accel        # side task: start the trial workers while ingest runs
        accel.warm_process_pool(min(len(index_cfg["strongest_n"]), accel.cpu_workers()))

    timings = result["timings"]
    pooled = len(panels) > 1
    pooled_dir = (out_root / "pooled") if out_root else None
    result["n_panels"] = len(panels)

    # ── per-panel setup: calibration, omega mapping, ingest cfg ──────────
    panel_cfgs, panel_info = [], {}
    for p in panels:
        pid, cfg, info = _build_panel(p, spec, mask_cfg, live_cfg, blobs_cfg, out_root, result)
        panel_cfgs.append((pid, cfg))
        panel_info[pid] = info

    fields = _stage_fields(spec, blobs_cfg, mask_cfg, index_cfg, mf_state, str(out_root) if out_root else None)

    # ── groups of panels (acquisition runs / sides) and known omega offsets ──
    groups, group_source = resolve_groups(spec, panel_info)
    known = (spec.get("instrument") or {}).get("omega_offsets") or {}
    for pid, cfg in panel_cfgs:
        off = (known.get("panels") or {}).get(str(pid), (known.get("panels") or {}).get(pid))
        if off is None:
            off = (known.get("groups") or {}).get(groups[pid], 0.0)
        off = float(off or 0.0)
        panel_info[pid]["known_offset_deg"] = off
        if off:
            g = cfg["geometry"]
            if g.get("omega_deg_per_frame") is not None:
                g["omega_deg_per_frame"] = np.asarray(g["omega_deg_per_frame"], float) + off
            g["omega_ref_deg"] = float(g["omega_ref_deg"]) + off
            rec = panel_info[pid]["geometry_rec"]
            rec["omega_ref_deg"] = float(rec["omega_ref_deg"]) + off
            rec["omega_offset_deg"] = float(rec.get("omega_offset_deg", 0.0)) + off
    result["groups"] = {str(pid): {"group": groups[pid], "side": panel_info[pid]["side"],
                                   "t_first": panel_info[pid]["t_first"],
                                   "known_offset_deg": panel_info[pid]["known_offset_deg"]}
                        for pid in panel_info}
    result["group_source"] = group_source

    # Build the project under a private temp name beside the target, rename at the end.
    tmp_dir = tempfile.mkdtemp(prefix=f".{ppath.stem}.", suffix=".partial", dir=str(ppath.parent))
    tmp_path = os.path.join(tmp_dir, ppath.name)
    recorded = False
    try:
        project.create_project(tmp_path, spec.get("project_name") or ppath.stem)

        # ── stage 1: ingest ──────────────────────────────────────────────
        t0 = time.time()
        per_panel = {}
        if not pooled:
            pid, cfg = panel_cfgs[0]
            _attach_frames(cfg)
            ing = solve_pipeline.run_stage("ingest", cfg)
            spots = ing["spots_df"].copy()
            spots["panel_id"] = pid
            per_panel[pid] = ing
            summaries = {pid: ing["summary"]}
            ing_summary = ing.get("summary", {})
        else:
            pcfgs = []
            for pid, cfg in panel_cfgs:
                # lazy: ingest_pooled resolves one panel's stack at a time and drops it before the
                # next (a 16-BM-D scan is cut into segments that together would not fit in memory)
                path, dataset, lo, hi = cfg.pop("_load")
                # a partial of a module function (not a lambda) so a worker process can run it
                cfg["frames_loader"] = functools.partial(_load_frames, path, dataset, lo, hi)
                cfg["panel_id"] = pid
                pcfgs.append(cfg)
            ing = solve_pipeline.run_stage(
                "ingest_pooled", {"panels": pcfgs, "pooled_dir": pooled_dir})
            spots = ing["spots_df"].copy()
            per_panel = ing["per_panel"]
            summaries = {pid: r["summary"] for pid, r in per_panel.items()}
            ing_summary = ing["summary"]
        timings["ingest"] = round(time.time() - t0, 3)
        result["warnings"] += list(ing_summary.get("warnings", []))
        if "spot_id" not in spots:
            spots["spot_id"] = np.arange(len(spots))
        # loaded_frame_idx is relative to the loaded sub-stack; the record uses file indices
        for pid, r in per_panel.items():
            lo = panel_info[pid]["lo"]
            if lo and "loaded_frame_idx" in spots.columns:
                sel = spots["panel_id"] == pid
                spots.loc[sel, "loaded_frame_idx"] = spots.loc[sel, "loaded_frame_idx"] + lo
        result["n_spots"] = int(len(spots))

        ing_status = (f"{len(spots)} spots" if not pooled else
                      f"{len(spots)} spots across {len(panels)} panels ("
                      + ", ".join(f"panel {pid}: {r['summary']['n_spots']}" for pid, r in per_panel.items()) + ")")
        if not pooled:
            ing_status = f"{len(spots)} spots (n_frames≥{fields['blob_minframes']})"
        panels_meta, panel_arrays = {}, {}
        for pid in per_panel:
            info = panel_info[pid]
            preview = per_panel[pid].get("preview") or {}
            lpath = info["spec"]["data_path"]
            lrec = info["loader"]
            loader_state = {
                "path": lpath, "dataset": f"{info['spec']['dataset']}   {info['shape']}",
                "dark": lrec.get("dark") or {"checked": False, "path": "", "dataset": "exchange/data_dark",
                                             "start": 0, "end": 0},
                "bright": lrec.get("bright") or {"checked": False, "path": "", "dataset": "exchange/data",
                                                 "start": 0, "end": 0, "mode": 0},
                "background": lrec.get("background") or {"checked": False, "path": "", "dataset": "exchange/data",
                                                         "start": 0, "end": 0, "scale": 1.0},
                "mask": lrec["mask"], "frame_index": 0,
            }
            om = info["om"]
            state = {"fields": {"ome_start": om["ref_deg"], "ome_end": om["end"], "ome_step": om["step"],
                                "ome_first_idx": om["first_idx"], "ome_field": om["field"]},
                     "loader": loader_state, "calib_path": info["calib_record"]["path"]}
            lfi = preview.get("loaded_frame_index")
            panels_meta[str(pid)] = {
                "panel_id": pid, "state": state, "geometry_cfg": info["geometry_rec"],
                "calibration": info["calib_record"], "summary": summaries[pid],
                "preview_meta": {"frame_index": preview.get("frame_index"),
                                 "loaded_frame_index": None if lfi is None else int(lfi) + info["lo"]},
            }
            arrays = {n: np.asarray(preview[n]) for n in _PREVIEW_ARRAYS if preview.get(n) is not None}
            if info.get("user_mask") is not None:       # the mask file's content, as the GUI stores it
                arrays["user_mask"] = np.asarray(info["user_mask"]) != 0
            panel_arrays[solve_pipeline.panel_dir_name(pid)] = arrays
        ingest_meta = {
            "pooled": pooled, "summary": ing_summary, "panels": panels_meta, "fields": fields,
            "active_panel": panel_cfgs[0][0], "next_panel_id": max(pid for pid, _ in panel_cfgs) + 1,
            "source_panel_id": None if pooled else panel_cfgs[0][0],
            "panel_dir": str(out_root / solve_pipeline.panel_dir_name(panel_cfgs[0][0]) / "data")
            if (out_root and not pooled) else None,
            "pooled_dir": str(pooled_dir) if pooled_dir else None,
            "status_text": ing_status,
            # not read by the GUI; provenance of the headless run
            "headless": {"frame_ranges": {str(pid): [i["lo"], i["hi"]] for pid, i in panel_info.items()}},
        }
        ingest_meta["headless"]["omega"] = _json_safe(result.get("omega") or {})
        ingest_meta["headless"]["instrument"] = _json_safe(spec.get("instrument") or {})
        ingest_meta["headless"]["spec"] = _json_safe({k: v for k, v in spec.items() if k != "panels"})
        ingest_meta["headless"]["groups"] = {"source": group_source,
                                             "groups": {str(k): v for k, v in groups.items()}}
        if len(spots) == 0:
            project.write_solve_cell_ingest(tmp_path, meta=ingest_meta, spots_df=spots, panels=panel_arrays)
            recorded = True
            result["error"] = "ingest found no spots"
            result["status"] = "no_solution"
            return

        # ── stage 2: material filter ─────────────────────────────────────
        t0 = time.time()
        wavelength = panel_info[panel_cfgs[0][0]]["geometry"]["wavelength_A"]
        fcfg = {"spots_df": spots, "materials": mf_state["materials"],
                "filter_enabled": mf_state["enabled"], "n_mc": mf_state["n_mc"],
                "rng_seed": mf_state["rng_seed"], "known_domains": None,
                "panel_dir": None, "pooled_dir": pooled_dir,
                "wavelength_A": wavelength if mf_state["enabled"] else float("nan")}
        dia = solve_pipeline.run_stage("diamond_filter", fcfg)
        timings["material_filter"] = round(time.time() - t0, 3)
        candidate, flagged, dsum = dia["candidate_df"], dia["flagged_df"], dia["summary"]
        n_flagged = dsum.get("n_flagged", dsum.get("n_diamond_flagged", 0))
        if not dsum.get("enabled", True):
            dtext = f"Filter off: all {dsum['n_spots']} spots are candidates"
        else:
            dtext = f"{n_flagged}/{dsum['n_spots']} flagged, {dsum['n_kept']} candidates remain"
            n_prot = int(dsum.get("n_protected", 0) or 0)
            if n_prot:
                dtext += f" ({n_prot} kept: they index on a solved domain)"
        # ── stage 2b: omega offsets between groups of panels (+ gated per-panel screen) ──
        align_cfg = dict(spec.get("align") or {})
        align_rec = {"enabled": False}
        if pooled and align_cfg.get("enabled", True) and len(candidate):
            t0 = time.time()
            try:
                align_rec = _align_panels(candidate, groups, panel_info, index_cfg, sigma_g, fields,
                                          align_cfg)
            except Exception as exc:          # alignment is an extra; never lose the run over it
                align_rec = {"enabled": True, "error": f"{type(exc).__name__}: {exc}"}
            if align_rec.get("error"):
                result["warnings"].append(f"omega alignment: {align_rec['error']}")
            offs = {int(k): float(v) for k, v in (align_rec.get("panel_offsets") or {}).items()}
            if any(abs(v) > 0 for v in offs.values()):
                wedge_of = {pid: panel_info[pid]["wedge_deg"] for pid in panel_info}
                for df in (spots, candidate, flagged):
                    _shift_spot_omega(df, offs, wedge_of)
                for pid, v in offs.items():
                    rec = panel_info[pid]["geometry_rec"]
                    rec["omega_ref_deg"] = float(rec["omega_ref_deg"]) + v
                    rec["omega_offset_deg"] = float(rec.get("omega_offset_deg", 0.0)) + v
                    panels_meta[str(pid)]["state"]["fields"]["ome_start"] = rec["omega_ref_deg"]
            timings["align"] = round(time.time() - t0, 3)
        result["alignment"] = align_rec
        ingest_meta["headless"]["alignment"] = _json_safe(align_rec)
        project.write_solve_cell_ingest(tmp_path, meta=ingest_meta, spots_df=spots, panels=panel_arrays)
        recorded = True      # a usable record exists: publish it even if a later stage fails
        project.write_solve_cell_diamond(
            tmp_path, meta={"summary": dsum, "fields": fields, "status_text": dtext}, flagged_df=flagged)
        result["n_candidates"] = int(len(candidate))
        if len(candidate) == 0:
            result["status"] = "no_solution"
            result["error"] = "material filter left no candidate spots"
            return

        # ── stage 3/4: index + refine (repeated on the leftover pool: up to index.max_domains) ──
        t0 = time.time()
        g_all = candidate[["qsample_x", "qsample_y", "qsample_z"]].to_numpy()
        has_panel_col = "panel_id" in candidate.columns
        max_domains = max(int(index_cfg.get("max_domains", 1)), 1)
        if index_cfg.get("claim_ang_tol_deg") == "auto":
            index_cfg = {**index_cfg, "claim_ang_tol_deg": _auto_claim_deg(candidate, panel_info, index_cfg)}
            result["claim_ang_tol_deg"] = index_cfg["claim_ang_tol_deg"]
        found, first_error = _index_domains(candidate, index_cfg, sigma_g, fields, pooled_dir, max_domains)
        timings["index"] = round(time.time() - t0, 3)
        domains_meta, domain_arrays = [], []
        ab_meta = ab_arrays = None
        sigma_used = None
        ab_status = "—"
        if found:
            ab_meta, ab_arrays = found[0].get("ab_meta"), found[0].get("ab_arrays")
            sigma_used, ab_status = found[0].get("sigma_used"), found[0]["ab_status"]
        elif first_error is not None:
            ab_meta, ab_arrays = first_error.get("ab_meta"), first_error.get("ab_arrays")
            sigma_used, ab_status = first_error.get("sigma_used"), first_error.get("ab_status", "—")
            result["error"] = first_error.get("error")
            if ab_meta is not None:
                result["indexed_fraction"] = ab_meta["indexed_fraction"]
        claimed_any = np.zeros(len(candidate), bool)
        dom_summ = []
        for k, e in enumerate(found):
            r, mask = e["r"], e["mask_full"]
            claimed_any |= mask
            claimed = candidate.index[mask]
            domains_meta.append({
                "label": f"Domain {k + 1}", "method": e["method"],
                "result": {kk: v for kk, v in r.items() if kk != "indexed_mask"}})
            arrays = {"claimed_index": np.asarray(claimed),
                      "xyz": np.column_stack([g_all[mask, 0], g_all[mask, 1], g_all[mask, 2]])}
            if has_panel_col:
                arrays["panel_ids"] = candidate.loc[claimed, "panel_id"].to_numpy()
            domain_arrays.append(arrays)
            per_panel_n = ({str(int(pp)): int(n) for pp, n in zip(*np.unique(
                candidate.loc[claimed, "panel_id"].to_numpy(), return_counts=True))}
                if has_panel_col else {})
            dom_summ.append({"label": f"Domain {k + 1}", "n_indexed": int(mask.sum()),
                             "cell": [float(v) for v in r["cell"]],
                             "rms_drlv": float(r["rms_drlv"]), "UB": np.asarray(r["UB"], float).tolist(),
                             "per_panel": per_panel_n})
        result["domains"] = dom_summ
        if found:
            result["indexed_fraction"] = float(claimed_any.mean()) if len(candidate) else 0.0

        # Same writes as SolveCellTab._write_sc_index (a negative known-cell result writes nothing).
        if ab_meta is not None or domains_meta:
            index_meta = {
                "fields": fields, "ab_initio": ab_meta, "domains": domains_meta,
                "sigma_g_used": sigma_used, "round1_domain_index": 0 if domains_meta else None,
                "ab_status_text": ab_status,
                "leftover_run_status_text": (f"{len(domains_meta) - 1} further domain(s) from the leftover pool"
                                             if len(domains_meta) > 1 else "—"),
            }
            project.write_solve_cell_index(tmp_path, meta=index_meta, ab_initio=ab_arrays,
                                           domains=domain_arrays)
        if not found:
            result["status"] = "no_solution"
            return
        r = found[0]["r"]
        result.update({
            "status": "ok", "cell": [float(v) for v in r["cell"]],
            "cell_sigma": [float(v) for v in r["cell_sigma"]],
            "holohedry": r["holohedry_system"],
            "conventional_cell": [float(v) for v in r["conventional_cell"]],
            "conventional_system": r["conventional_system"],
            "rms_drlv": float(r["rms_drlv"]), "n_reflections": int(r["n_reflections"]),
        })
    finally:
        import shutil
        if recorded:
            os.replace(tmp_path, str(ppath))     # atomic: readers never see a half-written file
            result["project_path"] = str(ppath)
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _index_once(cand_df, index_cfg: dict, sigma_g: float, fields: dict, pooled_dir,
                round_k: int = 0) -> dict:
    """One indexing round on ``cand_df`` (ab-initio + refine, or known cell). Returns ``r`` (the
    domain result dict, or None), ``mask`` (claimed rows of ``cand_df``), ``method``, ``error`` and,
    for ab-initio, ``ab_meta``/``ab_arrays``/``sigma_used``/``ab_status``."""
    g = cand_df[["qsample_x", "qsample_y", "qsample_z"]].to_numpy()
    out = {"r": None, "mask": np.zeros(len(cand_df), bool), "method": None, "error": None,
           "ab_status": "—"}
    n_strong = index_cfg.get("strongest_n")
    if n_strong and "integrated" in cand_df:
        ns = [int(v) for v in (n_strong if isinstance(n_strong, (list, tuple)) else [n_strong])]
        if index_cfg["method"] == "known_cell":
            ns = [max(ns)]                       # a known cell is found in a mixture; one subset suffices
        ns = [v for v in ns if len(cand_df) > v]
        if ns:
            return _index_once_strongest_best(cand_df, index_cfg, sigma_g, fields, pooled_dir, round_k, ns)
    if index_cfg["method"] == "ab_initio":
        acfg = {"candidate_df": cand_df, "sigma_g": sigma_g,
                "min_reflections": int(index_cfg.get("min_reflections", solve_pipeline.MIN_REFLECTIONS_DEFAULT)),
                "pooled_dir": pooled_dir if round_k == 0 else None}
        acfg["tol"] = float(index_cfg["tol"]) if index_cfg.get("tol") is not None else fields["tol_override"]
        ab = solve_pipeline.run_stage("ab_initio", acfg)
        raw, abres = ab["ab_initio_raw"], ab["ab_initio_result"]
        out["sigma_used"] = ab["sigma_g"]
        out["ab_status"] = (f"success={abres['success']}  indexed {abres['n_indexed']}/"
                            f"{abres['n_reflections']} ({abres['indexed_fraction'] * 100:.1f}%)")
        out["ab_meta"] = {"success": bool(raw.success), "cell": raw.cell, "cell_sigma": raw.cell_sigma,
                          "indexed_fraction": float(raw.indexed_fraction),
                          "n_indexed": int(raw.n_indexed), "n_reflections": int(raw.n_reflections),
                          "notes": list(raw.notes), "diagnostics": dict(raw.diagnostics or {})}
        out["ab_arrays"] = {n: getattr(raw, n, None) for n in ("hkl", "indexed_mask", "UB", "UBI")}
        if raw.success:
            rr = solve_pipeline.run_stage("refine", {
                "ab_initio_raw": raw, "g_2pi": ab["g_2pi"], "sigma_g": out["sigma_used"],
                "pooled_dir": pooled_dir if round_k == 0 else None})
            out.update({"r": rr["refine_result"], "mask": np.asarray(raw.indexed_mask, bool),
                        "method": "free (ab-initio)"})
        else:
            out["error"] = "ab-initio indexing did not succeed: " + "; ".join(raw.notes)
        return out
    ks = index_cfg["known_cell"]
    kcfg = {"g_2pi": g, "known_cell": tuple(float(v) for v in ks["cell"]),
            "space_group": int(ks.get("space_group", 1)),
            "tol": float(ks.get("tol", solve_pipeline.RANDOM_SEARCH_TOL_DEFAULT)),
            "n_search": int(ks.get("n_search", solve_pipeline.RANDOM_SEARCH_N_DEFAULT)),
            "min_accept": int(ks.get("min_accept", solve_pipeline.RANDOM_SEARCH_MIN_ACCEPT_DEFAULT)),
            "sigma_g": sigma_g, "pooled_dir": pooled_dir if round_k == 0 else None}
    if ks.get("rng_seed") is not None:
        kcfg["rng_seed"] = int(ks["rng_seed"]) + round_k
    elif round_k:
        kcfg["rng_seed"] = solve_pipeline.RNG_SEED_DEFAULT + round_k
    res = solve_pipeline.run_stage("index_known_cell", kcfg)
    if res.get("success"):
        out.update({"r": res, "mask": np.asarray(res["indexed_mask"], bool),
                    "method": "known structure (manual)",
                    "ab_status": (f"success=True  indexed {int(res['indexed_mask'].sum())}/{len(cand_df)}, "
                                  f"a={res['cell'][0]:.4g} Å, rms_drlv={res['rms_drlv']:.4g}")})
    else:
        out["error"] = "known-cell index found no match: " + "; ".join(res.get("notes", []))
    return out


def _index_once_strongest_best(cand_df, index_cfg: dict, sigma_g: float, fields: dict, pooled_dir,
                               round_k: int, ns: list) -> dict:
    """:func:`_index_once_strongest` for each subset size in ``ns``; keeps the smallest-volume lattice
    among those claiming at least 90 % of the largest claim (a supercell claims as much as its cell). Grain sizes differ between samples, so the subset
    that isolates one lattice does too (16-BM-D ruby aggregate: strongest 150-200 give the rhombohedral
    reduced cell, strongest 500 a junk one; LaB6 cluster: 250-500 work)."""
    trials = _strongest_trials(cand_df, index_cfg, sigma_g, fields, pooled_dir, round_k, ns)
    for e in trials:
        if e["r"] is not None:
            c = np.asarray(e["r"]["cell"], float)
            ca, cb, cg = np.cos(np.radians(c[3:]))
            e["_vol"] = float(c[0] * c[1] * c[2] * np.sqrt(max(1 - ca * ca - cb * cb - cg * cg + 2 * ca * cb * cg, 0)))
    ok = [e for e in trials if e["r"] is not None]
    if not ok:
        return trials[0]
    # A supercell of the true lattice claims the same spots (plus a few false ones), so the biggest
    # claim alone favours supercells: keep the smallest cell among those within 10% of the best claim.
    top = max(int(e["mask"].sum()) for e in ok)
    best = min((e for e in ok if e["mask"].sum() >= 0.9 * top), key=lambda e: (round(e["_vol"], 1), -int(e["mask"].sum())))
    if len(ns) > 1:
        desc = ", ".join(f"N={e['strongest_n']}: {int(e['mask'].sum())} spots, V={e['_vol']:.1f}" for e in ok)
        print(f"[solve-cell] headless: strongest-N trials [{desc}] -> kept N={best['strongest_n']}")
        best["ab_status"] += f"; smallest cell within 10% of the best claim among strongest-N {ns}"
    for e in trials:
        e.pop("_vol", None)
    return best


def _strongest_trial_worker(cand_df, index_cfg, sigma_g, fields, pooled_dir, round_k, n):
    """One strongest-N trial in a worker process; returns (result, its log text)."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        e = _index_once_strongest(cand_df, index_cfg, sigma_g, fields, pooled_dir, round_k, n)
    return e, buf.getvalue()


def _strongest_trials(cand_df, index_cfg: dict, sigma_g: float, fields: dict, pooled_dir,
                      round_k: int, ns: list) -> list:
    """:func:`_index_once_strongest` for every N of ``ns``, in order.

    The trials are independent and their ab-initio search is GIL-bound Python, so with several
    N they run in parallel worker processes (``accel.map_processes``; ``compute.processes: false``
    or one core = serial). Each trial's log is printed afterwards in ``ns`` order, so the log reads
    as the serial run's. Only the last trial gets ``pooled_dir``, so the files left there are the
    ones the serial loop left (each trial overwrote the previous one's)."""
    from . import accel
    if len(ns) > 1:
        args = [(cand_df, index_cfg, sigma_g, fields, pooled_dir if i == len(ns) - 1 else None, round_k, n)
                for i, n in enumerate(ns)]
        out = accel.map_processes(_strongest_trial_worker, args)
        if out is not None:
            trials = []
            for e, text in out:
                sys.stdout.write(text)
                trials.append(e)
            return trials
    return [_index_once_strongest(cand_df, index_cfg, sigma_g, fields, pooled_dir, round_k, n) for n in ns]


def _index_once_strongest(cand_df, index_cfg: dict, sigma_g: float, fields: dict, pooled_dir,
                          round_k: int, n_strong: int) -> dict:
    """Ab-initio on the ``n_strong`` most intense spots of ``cand_df``, then claim ALL of ``cand_df``.

    With several grains pooled (a polycrystalline cluster, a multi-domain crystal) each lattice owns
    only a few % of the spots and the ab-initio search returns a meaningless small cell; the strongest
    spots come mostly from the largest grain, whose lattice then stands out (16-BM-D LaB6 cluster:
    all 6326 spots -> 0.96 A triclinic junk; strongest 250/500 -> a = 4.157 A cubic, 75 % of the subset).
    No cell or symmetry is supplied: the lattice is still found ab initio. The refined lattice then
    claims every candidate spot (fractional hkl within ``tol`` AND ``claim_ang_tol_deg``, default
    0.3 deg) with a refit, as the multi-domain re-claim does."""
    order = np.argsort(-cand_df["integrated"].to_numpy(float), kind="stable")
    sub_rows = np.sort(order[:n_strong])
    sub = cand_df.iloc[sub_rows]
    print(f"[solve-cell] headless: {index_cfg['method']} on the {len(sub)} strongest of {len(cand_df)} candidate spots")
    e = _index_once(sub, {**index_cfg, "strongest_n": None}, sigma_g, fields, pooled_dir, round_k)
    e["strongest_n"] = int(n_strong)
    n = len(cand_df)
    if e.get("ab_arrays") is not None:                       # subset arrays -> full candidate rows
        arr = dict(e["ab_arrays"])
        hk = arr.get("hkl")
        if hk is not None and len(hk) == len(sub):           # per-candidate hkl: spread to full rows
            full = np.zeros((n, 3), dtype=np.asarray(hk).dtype)
            full[sub_rows] = np.asarray(hk)
            arr["hkl"] = full
        # otherwise hkl holds the indexed rows only, in candidate order; sub_rows is sorted, so that
        # order is unchanged once indexed_mask is spread to the full candidate list
        im = arr.get("indexed_mask")
        if im is not None:
            full = np.zeros(n, bool)
            full[sub_rows] = np.asarray(im, bool)
            arr["indexed_mask"] = full
        e["ab_arrays"] = arr
        e["ab_meta"] = {**e["ab_meta"], "strongest_n": int(n_strong), "n_candidates_total": int(n)}
    if e["r"] is None:
        e["mask"] = np.zeros(n, bool)
        return e
    g_all = cand_df[["qsample_x", "qsample_y", "qsample_z"]].to_numpy(float)
    ang = float(index_cfg.get("claim_ang_tol_deg") or 0.3)
    tol = float(index_cfg.get("tol") or 0.15)
    mask, r2 = _reclaim(e["r"], g_all, np.ones(n, bool), ang, sigma_g, tol)
    if r2 is not None:
        e["r"] = r2
    e["mask"] = np.asarray(mask, bool)
    e["ab_status"] += f"; strongest {n_strong} of {n}, claimed {int(e['mask'].sum())} of all"
    print(f"[solve-cell] headless: lattice from the strongest spots claims {int(e['mask'].sum())}/{n} spots")
    return e


def _auto_claim_deg(cand_df, panel_info: dict, index_cfg: dict) -> float:
    """Angular claim gate from the spots themselves: 1.5 x the median omega width (sigma, degrees) of
    the strongest spots, never below 0.3 deg. Mosaic grains need a wider gate than sharp ones (16-BM-D:
    LaB6 cluster 0.035 deg -> 0.3; ruby aggregate 0.70 deg -> 1.05)."""
    n = int(max(index_cfg.get("strongest_n") or [500])
            if isinstance(index_cfg.get("strongest_n"), (list, tuple)) else index_cfg.get("strongest_n") or 500)
    if "omega_width_frames" not in cand_df or "panel_id" not in cand_df or not len(cand_df):
        return 0.3
    s = cand_df.sort_values("integrated", ascending=False).head(n) if "integrated" in cand_df else cand_df
    step = s["panel_id"].map(lambda pid: abs(float(panel_info.get(pid, {}).get("om", {}).get("step") or 0.0)))
    w = (s["omega_width_frames"].astype(float) * step).to_numpy()
    w = w[np.isfinite(w) & (w > 0)]
    ang = max(0.3, 1.5 * float(np.median(w))) if len(w) else 0.3
    print(f"[solve-cell] headless: claim gate auto = {ang:.3g} deg (median omega sigma of the "
          f"{len(s)} strongest spots {float(np.median(w)) if len(w) else float('nan'):.3g} deg)")
    return round(ang, 3)


def _index_domains(cand_df, index_cfg: dict, sigma_g: float, fields: dict, pooled_dir,
                   max_domains: int) -> tuple:
    """Index up to ``max_domains`` domains, each on the spots no earlier domain claimed.
    Returns (list of :func:`_index_once` dicts with ``mask_full`` over ``cand_df``, the failed first
    round's dict or None)."""
    avail = np.ones(len(cand_df), bool)
    found = []
    floor = int(index_cfg.get("min_reflections", solve_pipeline.MIN_REFLECTIONS_DEFAULT))
    g_all = cand_df[["qsample_x", "qsample_y", "qsample_z"]].to_numpy(float)
    # Several domains: the seed claim (fractional hkl within tol, 0.15 by default) is far too loose
    # for a small cell -- a grain 4 deg away is swallowed -- so each domain is re-claimed with its
    # refined UB under an angular gate, and a known-cell domain whose refined cell drifts from the
    # known one is rejected (it is fitting spots of several grains). Single-domain runs keep the
    # plain seed claim unless claim_ang_tol_deg is given.
    ang = index_cfg.get("claim_ang_tol_deg", 0.3 if max_domains > 1 else None)
    cell_tol = index_cfg.get("cell_tol_frac", 0.01 if max_domains > 1 else None)
    known = ((index_cfg.get("known_cell") or {}).get("cell") if index_cfg["method"] == "known_cell" else None)
    round_cfg = index_cfg
    n_rej, max_rej = 0, int(index_cfg.get("max_rejections") or 3)
    for k in range(max_domains + max_rej):
        if len(found) >= max_domains:
            break
        if k and avail.sum() < floor:
            break
        e = _index_once(cand_df[avail], round_cfg, sigma_g, fields, pooled_dir, round_k=k)
        if round_cfg is not index_cfg and e["r"] is not None:
            e["method"] = "known cell (domain 1's ab-initio lattice, P1)"
        if e["r"] is None:
            return found, (e if not found else None)
        full = np.zeros(len(cand_df), bool)
        full[np.flatnonzero(avail)[e["mask"]]] = True
        if ang is not None:
            seed_r = e["r"]
            full, r2 = _reclaim(e["r"], g_all, avail, float(ang), sigma_g,
                                float((index_cfg.get("known_cell") or {}).get("tol", 0.15)
                                      if index_cfg["method"] == "known_cell" else index_cfg.get("tol") or 0.15))
            if r2 is not None:
                e["r"] = r2
            if full.sum() < floor:
                # a rough seed (loose-tolerance refit) misses the tight gate: claim at a looser gate,
                # refit, then tighten again
                tol_c = float(index_cfg.get("tol") or 0.15)
                f_loose, r_loose = _reclaim(seed_r, g_all, avail, 3.0 * float(ang), sigma_g, tol_c)
                if r_loose is not None and f_loose.sum() >= floor:
                    f2, r3 = _reclaim(r_loose, g_all, avail, float(ang), sigma_g, tol_c)
                    if r3 is not None and f2.sum() >= floor:
                        print(f"[solve-cell] headless: domain {k + 1}: tight claim {int(full.sum())} -> "
                              f"{int(f2.sum())} spots after a {3.0 * float(ang):.2g} deg pre-claim")
                        full, e["r"] = f2, r3
        if ang is not None and full.sum() >= floor and round_cfg["method"] == "ab_initio":
            r_red = _reduce_supercell(e["r"], g_all, full, sigma_g)
            if r_red is not None:
                f_red, r_red2 = _reclaim(r_red, g_all, avail, float(ang), sigma_g,
                                         float(index_cfg.get("tol") or 0.15))
                if f_red.sum() >= floor:
                    full, e["r"] = f_red, (r_red2 if r_red2 is not None else r_red)
        if full.sum() < floor:
            print(f"[solve-cell] headless: domain {k + 1} keeps only {int(full.sum())} spots after "
                  f"re-claiming -- stopping")
            break
        if known is not None and cell_tol is not None:
            dev = _cell_dev(e["r"]["cell"], known)
            if dev > float(cell_tol):
                # a fit across several grains: set its spots aside and look again (a few times)
                n_rej += 1
                avail &= ~full
                print(f"[solve-cell] headless: domain {k + 1} rejected: refined cell deviates "
                      f"{dev * 100:.2f}% from the known cell (> {float(cell_tol) * 100:.1f}%); "
                      f"{int(full.sum())} spots set aside" + (" -- stopping" if n_rej >= max_rej else ""))
                if n_rej >= max_rej:
                    break
                continue
        n_rej = 0
        e["mask_full"] = full
        found.append(e)
        avail &= ~full
        if (not k and index_cfg["method"] == "ab_initio"
                and index_cfg.get("later_domains", "ab_initio") == "same_lattice"):
            # blind multi-grain sample: the lattice found ab initio is searched for again in the
            # leftover spots (P1, its own refined primitive cell -- no symmetry assumed), and a
            # refined cell off by more than cell_tol_frac is rejected. Repeating the ab-initio search
            # on the leftovers instead returns a different meaningless cell every round.
            known = [float(v) for v in e["r"]["cell"]]
            cell_tol = float(index_cfg.get("cell_tol_frac") or 0.01)
            round_cfg = {**index_cfg, "method": "known_cell",
                         "known_cell": {"cell": known, "space_group": 1,
                                        "tol": float(index_cfg.get("tol") or 0.15)}}
            print(f"[solve-cell] headless: later domains: known-cell search with domain 1's cell "
                  f"{np.round(known, 4).tolist()}")
        print(f"[solve-cell] headless: domain {k + 1} claimed {int(full.sum())} spots, "
              f"{int(avail.sum())} left")
    return found, None


def _cell_dev(cell, known) -> float:
    """Largest relative edge difference of two cells, setting-independent: compares the sorted
    edges of their Niggli-reduced forms (a P1 known-cell fit may come back in another basis)."""
    try:
        from midas_hkls.niggli import niggli_reduce
        a = np.sort(np.asarray(niggli_reduce(cell).cell, float)[:3])
        b = np.sort(np.asarray(niggli_reduce(known).cell, float)[:3])
    except Exception:
        a, b = np.sort(np.asarray(cell, float)[:3]), np.sort(np.asarray(known, float)[:3])
    return float(np.max(np.abs(a / b - 1.0)))


def _row_lattice_basis(H):
    """Integer basis (3 rows, Hermite form) of the lattice spanned by integer rows ``H``; None if rank < 3."""
    A = [[int(v) for v in r] for r in np.asarray(H) if any(r)]
    basis = []
    for c in range(3):
        while True:
            nz = [r for r in A if r[c] != 0]
            if len(nz) <= 1:
                break
            nz.sort(key=lambda r: abs(r[c]))
            p = nz[0]
            for r in nz[1:]:
                q = r[c] // p[c]
                for j in range(3):
                    r[j] -= q * p[j]
            A = [r for r in A if any(r)]
        nz = [r for r in A if r[c] != 0]
        if not nz:
            return None
        basis.append(nz[0])
        A = [r for r in A if r is not nz[0]]
    return np.array(basis, int)


def _reduce_supercell(r: dict, g_all, claimed, sigma_g: float, min_frac: float = 0.97) -> Optional[dict]:
    """The true cell of a supercell solution, from the claimed indices themselves.

    When the indexed cell is a supercell, the claimed integer hkl lie on a sublattice: some
    v.h = 0 (mod n) holds for (nearly) all of them (n = 2, 3). Each such condition is applied
    while >= ``min_frac`` of the claimed rows obey it; the obeying rows' lattice (Hermite basis B)
    gives the smaller cell, UB' = UB B^T, refit on the re-expressed indices. None if no reduction.
    16-BM-D cluster c3: ab initio on the strongest spots gave a 4x supercell (V 287 A^3) that claims
    every spot of the 72 A^3 cubic lattice."""
    UB = np.asarray(r["UB"], float)
    g1 = np.asarray(g_all, float)[claimed] / (2.0 * np.pi)
    if len(g1) < 20:
        return None
    H = np.rint(g1 @ np.linalg.inv(UB).T).astype(int)
    vecs = [(n, np.array(v)) for n in (2, 3) for v in np.ndindex(n, n, n) if any(v)]
    conds = [(n, v) for n, v in vecs if float(((H @ v) % n == 0).mean()) >= min_frac]
    if not conds:
        return None
    keep = np.ones(len(H), bool)
    for n, v in conds:                          # all sublattice conditions together
        keep &= (H @ v) % n == 0
    if keep.sum() < 20:
        return None
    B = _row_lattice_basis(H[keep])
    if B is None or abs(round(np.linalg.det(B))) <= 1:
        return None
    C = np.rint(H[keep] @ np.linalg.inv(B)).astype(int)
    # a short real-space basis for the reduced lattice (the Hermite basis is very oblique)
    from midas_hkls.ab_initio import reduce_basis
    A = np.linalg.inv(UB @ B.T).T                       # real-space basis vectors as columns
    P = np.rint(np.linalg.solve(A, reduce_basis(A))).astype(int)
    if abs(round(np.linalg.det(P))) == 1:
        C = C @ P
    try:
        r2 = solve_pipeline.refit_domain(C, np.asarray(g_all, float)[claimed][keep], sigma_g)
    except ValueError:
        return None
    print(f"[solve-cell] headless: supercell reduced by {abs(round(np.linalg.det(B)))}x "
          f"({int(keep.sum())}/{len(H)} claimed hkl on the sublattice): cell "
          f"{np.round(r2['cell'], 4).tolist()}")
    return r2


def _reclaim(r: dict, g_all, avail, ang_tol_deg: float, sigma_g: float, frac_tol: float,
             n_iter: int = 4) -> tuple:
    """Spots of ``avail`` on the domain's refined lattice within ``frac_tol`` (fractional hkl) AND
    ``ang_tol_deg`` (|g - UB h| / |g|); refit (cell + orientation) and repeat until stable."""
    from .panel_align import _match_multi
    UB = np.asarray(r["UB"], float)
    g1 = g_all / (2.0 * np.pi)
    prev, res = None, None
    last = None              # (hkl, g) of the fit ``res`` came from
    # Intermediate fits only feed their UB to the next match: they skip the (slow) cell
    # classification, and the fit that is returned is redone once with it -- same inputs, so the
    # same result as classifying every round.

    def _final(ok_out):
        if res is None or last is None:
            return ok_out, res
        return ok_out, solve_pipeline.refit_domain(last[0], last[1], sigma_g)

    for _ in range(n_iter):
        ok, _k, hkl, _r = _match_multi([UB], g1, frac_tol, ang_tol_deg)
        ok &= avail
        if ok.sum() < 4:
            return _final(ok)
        if prev is not None and np.array_equal(ok, prev):
            break
        try:
            args = (hkl[ok].astype(int), g_all[ok])
            res_new = solve_pipeline.refit_domain(*args, sigma_g, classify=False)
        except ValueError as exc:
            # e.g. the gated hkl are coplanar: the cell is not determined in every direction.
            # Keep the last claim that could be refit (or the seed's claim, with the seed result).
            print(f"[solve-cell] headless: re-claim refit failed ({str(exc).split(':')[0]}); "
                  "keeping the previous claim")
            return _final(prev if prev is not None else ok)
        res, last = res_new, args
        UB = np.asarray(res["UB"], float)
        prev = ok
    return _final(ok)


def _shift_spot_omega(df, offsets: dict, wedge_of: dict) -> None:
    """Add each panel's omega offset to a spot table in place and recompute its sample-frame q."""
    from .geometry_adapter import qlab_to_sample
    need = {"panel_id", "omega_deg", "qlab_x", "qlab_y", "qlab_z", "qsample_x", "qsample_y", "qsample_z"}
    if df is None or not len(df) or not need <= set(df.columns):
        return
    for pid, off in offsets.items():
        if not off:
            continue
        m = (df["panel_id"] == pid).to_numpy()
        if not m.any():
            continue
        om = df.loc[m, "omega_deg"].to_numpy(float) + off
        qs = qlab_to_sample(df.loc[m, ["qlab_x", "qlab_y", "qlab_z"]].to_numpy(float), om,
                            float(wedge_of.get(pid, 0.0)))
        df.loc[m, "omega_deg"] = om
        df.loc[m, "qsample_x"], df.loc[m, "qsample_y"], df.loc[m, "qsample_z"] = qs[:, 0], qs[:, 1], qs[:, 2]


def _json_safe(obj):
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    if isinstance(obj, (np.floating, np.integer, np.bool_)):
        return obj.item()
    if isinstance(obj, float) and not np.isfinite(obj):
        return None
    return obj


def _align_panels(candidate, groups: dict, panel_info: dict, index_cfg: dict, sigma_g: float,
                  fields: dict, acfg: dict) -> dict:
    """Omega offsets between groups of panels, then the gated per-panel screen (``panel_align``).

    The crystal orientations come from indexing the REFERENCE group alone (the group with the most
    candidate spots), up to ``align.n_domains`` domains, so spots of a mis-registered group never
    shape the UBs. ``align`` keys (all optional): ``tol`` (0.15, fractional hkl), ``ang_tol_deg``
    (0.25), ``max_shift_deg`` (2.0), ``grid_step_deg`` (0.02), ``n_domains`` (3),
    ``panel_test`` {``enabled`` (true), ``max_shift_deg`` (0.5), ``grid_step_deg`` (0.01),
    ``min_spots`` (10), ``n_sigma`` (3), ``min_abs_deg`` (null = half that panel's omega step)}.
    Returns a JSON-safe record; ``panel_offsets`` are the offsets to apply (group offset + accepted
    panel offsets)."""
    from . import panel_align as PA
    pid = candidate["panel_id"].to_numpy().astype(int)
    gname = np.array([str(groups[int(p)]) for p in pid])
    names = sorted(set(gname))
    counts = {g: int((gname == g).sum()) for g in names}
    ref = max(names, key=lambda g: counts[g])
    wedges = sorted({round(float(panel_info[p]["wedge_deg"]), 6) for p in panel_info})
    wedge = float(np.mean(wedges)) if wedges else 0.0
    rec = {"enabled": True, "groups": {str(k): v for k, v in groups.items()}, "spots_per_group": counts,
           "reference_group": ref, "wedge_deg": wedge}
    if len(wedges) > 1:
        rec["warning"] = f"panels carry different Wedge values {wedges}; alignment used their mean"
    sub = candidate[gname == ref]
    n_dom = max(int(acfg.get("n_domains", 3)), 1)
    found, err = _index_domains(sub, index_cfg, sigma_g, fields, None, n_dom)
    if not found:
        rec["error"] = "no domain indexed on the reference group" + (f" ({err['error']})" if err else "")
        return rec
    UBs = [np.asarray(e["r"]["UB"], float) for e in found]
    rec["reference_domains"] = [{"n_indexed": int(e["mask_full"].sum()),
                                 "cell": [float(v) for v in e["r"]["cell"]]} for e in found]
    pt = dict(acfg.get("panel_test") or {})
    min_abs = pt.get("min_abs_deg")
    if min_abs is None:
        min_abs = {p: abs(float(panel_info[p]["om"]["step"])) / 2.0 for p in panel_info}
    gkw = {"tol": float(acfg.get("tol", 0.15)), "ang_tol_deg": float(acfg.get("ang_tol_deg", 0.25)),
           "max_shift_deg": float(acfg.get("max_shift_deg", 2.0)),
           "grid_step_deg": float(acfg.get("grid_step_deg", 0.02))}
    pkw = {"tol": gkw["tol"], "ang_tol_deg": gkw["ang_tol_deg"],
           "max_shift_deg": float(pt.get("max_shift_deg", 0.5)),
           "grid_step_deg": float(pt.get("grid_step_deg", 0.01)),
           "min_spots": int(pt.get("min_spots", 10)), "n_sigma": float(pt.get("n_sigma", 3.0)),
           "min_abs_deg": min_abs}
    qlab = candidate[["qlab_x", "qlab_y", "qlab_z"]].to_numpy(float)
    om = candidate["omega_deg"].to_numpy(float)
    res = PA.align_omega_offsets(qlab, om, pid, {int(k): v for k, v in groups.items()}, UBs,
                                 wedge_deg=wedge, ref_group=ref, group_kw=gkw, panel_kw=pkw,
                                 screen_panels=bool(pt.get("enabled", True)))
    g = res["group"]
    rec.update({"group_offsets": g["offsets"],
                "group_sigma": {k: (None if not np.isfinite(v) else v) for k, v in g["sigma"].items()},
                "group_rows": g["groups"], "n_matched_before": g["n_matched_before"],
                "n_matched_after": g["n_matched_after"],
                "panel_screen": None if res["panel"] is None else
                {"panels": res["panel"]["panels"], "accepted": res["panel"]["accepted"],
                 "gauge_deg": res["panel"]["gauge_deg"]},
                "excluded_from_group_fit": res["excluded_from_group_fit"],
                "panel_offsets": {int(k): float(v) for k, v in res["panel_offsets"].items()}})
    return _json_safe(rec)


def _attach_frames(cfg: dict) -> None:
    path, dataset, lo, hi = cfg.pop("_load")
    print(f"[solve-cell] headless: loading frames [{lo}, {hi}) of {dataset} from {path}")
    cfg["frames"] = _load_frames(path, dataset, lo, hi)


# ═════════════════════════════════════════════════════════════════════════════
#  CLI
# ═════════════════════════════════════════════════════════════════════════════

def main(argv: Optional[list] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(
        prog="python -m midas_gui.solve_cell.headless",
        description="Run Solve Cell headlessly from a JSON spec and write a MIDAS project .h5. "
                    "The JSON result summary goes to stdout; progress goes to stderr.")
    ap.add_argument("spec", help="path to spec .json (see module docstring)")
    ap.add_argument("--summary", help="also write the result JSON to this file")
    ap.add_argument("--overwrite", action="store_true", help="replace project_path if it exists")
    ap.add_argument("-q", "--quiet", action="store_true", help="no progress on stderr")
    ap.add_argument("--tune", action="store_true",
                    help="suggest ingest parameters for the spec's panels (advisory; writes no project)")
    args = ap.parse_args(argv)
    spec = json.loads(Path(args.spec).read_text())
    if args.overwrite:
        spec["overwrite"] = True
    real_err = sys.stderr      # run_solve_cell_headless redirects sys.stderr while it runs
    run = run_tune_headless if args.tune else run_solve_cell_headless
    res = run(spec, log=None if args.quiet else (lambda s: print(s, file=real_err, flush=True)))
    text = json.dumps(res, indent=2, default=lambda o: o.tolist() if hasattr(o, "tolist") else str(o))
    if args.summary:
        Path(args.summary).write_text(text)
    print(text)
    return {"ok": 0, "no_solution": 2}.get(res["status"], 1)


if __name__ == "__main__":
    sys.exit(main())
