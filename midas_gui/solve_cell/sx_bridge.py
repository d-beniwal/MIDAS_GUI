"""Bridge from a Solve Cell result to midas-sx (single-crystal integration and structure refinement).

Solve Cell ends with a lattice and an orientation per domain, from spots pooled over several
detector panels. midas-sx (``midas_sx``) takes one crystal on one rotation scan of one detector
from frames to a merged F² table and a refined structure. This module turns the Solve Cell record
of ONE panel into the objects midas-sx works on, without re-deriving any geometry:

* :class:`PanelScan` -- one panel as Solve Cell used it: data file, calibration geometry (the
  calibration's own frame, ``im_trans`` applied), the tx and Wedge Solve Cell applied, and the
  frame -> omega line INCLUDING every known/aligned omega offset (``geometry_cfg`` of the project
  record, or ``panel_info`` of a headless run).
* :func:`panel_geometry` / :func:`panel_scan` -- the ``midas_defect.geometry.Geometry`` and the
  ``midas_sx.geometry.Scan`` of the omega window. midas-sx's frame index is the position inside
  the window, which is exactly the ``frame`` column of a Solve Cell spot table (ingest drops the
  frames outside the window before blob finding; live-frame drops are refused below).
* :func:`load_panel_stack` -- the raw frames of the window in the CALIBRATION frame (midas-sx
  indexes the array directly with the geometry, Solve Cell keeps raw frames and maps points), with
  the same mask Solve Cell's ingest builds (``midas_defect.ingest.build_mask`` + persistent
  sentinel pixels + the user mask).
* :func:`spots_to_calib` / :func:`calib_to_raw` -- point maps between the raw and calibration
  frames (``pipeline._map_index_points``; flips and transposes are self-inverse).
* :func:`domain_orientation` -- a domain's UB (1/d, Solve Cell's setting) -> midas-sx ``U``
  (``q_sample = U B h``, 1/Å, no 2π) for a REFERENCE lattice in its conventional setting
  (``midas_sx.setting.match_setting``), re-indexed against that lattice when the domain was solved
  in another setting (ab-initio primitive cell), then refined with the cell held (orthogonal
  Procrustes on the claimed g-vectors).

Conventions shared by both packages (checked in ``tests/test_solve_cell_sx_bridge.py``): the
MIDAS pixel -> lab map of ``midas_defect.geometry`` and ``qlab_to_qsample(q, omega, wedge)``.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional, Sequence, Tuple

import numpy as np

from .pipeline import (LOW_COUNT_THRESHOLD_DEFAULT, MASK_GROW_DEFAULT, SENTINEL, _codes,
                       _map_index_points)

__all__ = ["PanelScan", "panel_geometry", "panel_scan", "load_panel_stack", "spots_to_calib",
           "calib_to_raw", "domain_orientation", "OrientationFit", "omega_is_linear",
           "MIDAS_SX_AVAILABLE", "require_midas_sx"]

try:                                    # optional dependency: Solve Cell itself does not need it
    import midas_sx  # noqa: F401
    MIDAS_SX_AVAILABLE = True
except Exception:                       # pragma: no cover - depends on the environment
    MIDAS_SX_AVAILABLE = False


def require_midas_sx() -> None:
    if not MIDAS_SX_AVAILABLE:
        raise ImportError("midas-sx is not installed (pip install midas-sx==0.0.1): the integration "
                          "and structure-refinement stages need it")


@dataclass
class PanelScan:
    """One detector panel of a Solve Cell run, as the run used it.

    ``geometry`` is the calibration dict Solve Cell builds (``Lsd`` µm, ``BC_y``/``BC_z`` px,
    ``px_um``, ``wavelength_A``, ``nrpixels_y``/``nrpixels_z``, ``ty``/``tz``, ``im_trans``).
    ``first_idx`` / ``last_idx`` are FILE frame indices of the omega window (inclusive) and
    ``omega_ref_deg`` the omega of frame ``first_idx`` with every offset already added;
    ``omega_step_deg`` is signed. ``user_mask`` is in the RAW frame (non-zero = bad).
    """
    panel_id: int
    data_path: str
    geometry: dict
    first_idx: int
    last_idx: int
    omega_ref_deg: float
    omega_step_deg: float
    tx_deg: float = 0.0
    wedge_deg: float = 0.0
    dataset: str = "entry/data/data"
    user_mask: Optional[np.ndarray] = None
    low_count_threshold: float = LOW_COUNT_THRESHOLD_DEFAULT
    mask_grow: int = MASK_GROW_DEFAULT
    omega_per_frame: Optional[np.ndarray] = None     # file-indexed fitted omega (checked for linearity)
    label: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def n_frames(self) -> int:
        return int(self.last_idx) - int(self.first_idx) + 1

    @property
    def im_trans(self) -> list:
        return _codes(self.geometry)

    def omega_of_window_frame(self, k):
        """omega [deg] at the centre of window frame ``k`` (Solve Cell spot ``frame`` column)."""
        return float(self.omega_ref_deg) + np.asarray(k, float) * float(self.omega_step_deg)

    @classmethod
    def from_geometry_rec(cls, panel_id: int, data_path: str, rec: dict, *, dataset: str = "entry/data/data",
                          user_mask=None, mask_cfg: Optional[dict] = None, omega_per_frame=None) -> "PanelScan":
        """From a Solve Cell ``geometry_cfg`` record (project ``panels[pid].geometry_cfg`` or headless
        ``panel_info[pid]['geometry_rec']``): file indices, omega with offsets, tx and Wedge as applied."""
        mc = mask_cfg or {}
        return cls(panel_id=int(panel_id), data_path=str(data_path), geometry=dict(rec),
                   first_idx=int(rec["omega_ref_frame_idx"]), last_idx=int(rec["omega_last_frame_idx"]),
                   omega_ref_deg=float(rec["omega_ref_deg"]), omega_step_deg=float(rec["omega_step_deg"]),
                   tx_deg=float(rec.get("tx", 0.0) or 0.0), wedge_deg=float(rec.get("wedge_deg", 0.0) or 0.0),
                   dataset=dataset, user_mask=user_mask,
                   low_count_threshold=float(mc.get("low_count_threshold", LOW_COUNT_THRESHOLD_DEFAULT)),
                   mask_grow=int(mc.get("grow", MASK_GROW_DEFAULT)), omega_per_frame=omega_per_frame)


def omega_is_linear(ps: PanelScan, tol_frac: float = 0.1) -> Tuple[bool, float]:
    """midas-sx's ``Scan`` is linear in the frame index. With a fitted per-frame omega (dropped frames
    make it non-linear in the file index) check the window: max |omega_fit - line| / |step|."""
    if ps.omega_per_frame is None:
        return True, 0.0
    w = np.asarray(ps.omega_per_frame, float)[ps.first_idx:ps.last_idx + 1]
    w = w - (w[0] - ps.omega_ref_deg)            # offsets were added to the line, not to the array
    dev = float(np.max(np.abs(w - ps.omega_of_window_frame(np.arange(w.size))))) / abs(ps.omega_step_deg)
    return dev <= tol_frac, dev


def panel_geometry(ps: PanelScan):
    """``midas_defect.geometry.Geometry`` of the panel (calibration frame, tx and Wedge as applied)."""
    from midas_defect.geometry import Geometry
    g = ps.geometry
    return Geometry(lsd_um=float(g["Lsd"]), bcy_px=float(g["BC_y"]), bcz_px=float(g["BC_z"]),
                    px_um=float(g["px_um"]), wavelength_A=float(g["wavelength_A"]),
                    n_pix_y=int(g["nrpixels_y"]), n_pix_z=int(g["nrpixels_z"]),
                    omega_first_deg=float(ps.omega_ref_deg), omega_step_deg=float(ps.omega_step_deg),
                    n_frames=ps.n_frames, tx_deg=float(ps.tx_deg), ty_deg=float(g.get("ty", 0.0) or 0.0),
                    tz_deg=float(g.get("tz", 0.0) or 0.0), wedge_deg=float(ps.wedge_deg))


def panel_scan(ps: PanelScan):
    """``midas_sx.geometry.Scan`` of the omega window: ``omega_start`` is the START EDGE of window frame
    0, so ``Scan.omega_of(k)`` equals Solve Cell's omega of window frame ``k``."""
    from midas_sx.geometry import Scan
    step = float(ps.omega_step_deg)
    return Scan(float(ps.omega_ref_deg) - 0.5 * step, step, ps.n_frames)


def _to_calib_array(a: np.ndarray, codes) -> np.ndarray:
    """Raw-frame array (..., rows, cols) -> calibration frame (forward order of the codes)."""
    for c in codes:
        if c == 1:
            a = a[..., :, ::-1]
        elif c == 2:
            a = a[..., ::-1, :]
        elif c == 3:
            a = np.swapaxes(a, -1, -2)
    return np.ascontiguousarray(a)


def spots_to_calib(rows, cols, raw_shape, codes) -> Tuple[np.ndarray, np.ndarray]:
    """Raw (row, col) pixel-index coordinates -> calibration frame (row, col)."""
    c, r = _map_index_points(cols, rows, raw_shape, codes)
    return np.asarray(r, float), np.asarray(c, float)


def calib_to_raw(rows, cols, raw_shape, codes) -> Tuple[np.ndarray, np.ndarray]:
    """Calibration-frame (row, col) -> raw frame (the inverse map: the codes in reverse order on the
    transformed shape; each code is self-inverse)."""
    codes = list(codes)
    shapes = [tuple(int(v) for v in raw_shape)]
    for c in codes:                                     # shape before each code
        n_r, n_c = shapes[-1]
        shapes.append((n_c, n_r) if c == 3 else (n_r, n_c))
    r = np.asarray(rows, float)
    col = np.asarray(cols, float)
    for c, shp in zip(reversed(codes), reversed(shapes[1:])):
        n_r, n_c = shp                                  # shape AFTER this code = the frame the point is in
        if c == 1:
            col = (n_c - 1) - col
        elif c == 2:
            r = (n_r - 1) - r
        elif c == 3:
            r, col = col, r
    return r, col


def load_panel_stack(ps: PanelScan, *, dtype=np.float32) -> Tuple[np.ndarray, np.ndarray, dict]:
    """Frames of the omega window in the calibration frame, the ingest mask (calibration frame) and
    an info dict. Sentinel pixels (4294967295) are zeroed and, when persistent, masked -- as ingest.

    Memory: n_frames x rows x cols x 4 bytes (a 591-frame 514 x 1030 Eiger panel is 1.25 GB)."""
    from .accel import build_mask          # midas_defect's, with the per-pixel median on threads
    from .frame_source import open_frames
    lo, hi = int(ps.first_idx), int(ps.last_idx) + 1
    with open_frames(ps.data_path, ps.dataset) as d:     # HDF5 dataset or TIFF series
        if d.ndim != 3:
            raise ValueError(f"panel {ps.panel_id}: {ps.dataset} has shape {d.shape}, expected 3-D")
        if hi > d.shape[0]:
            raise ValueError(f"panel {ps.panel_id}: omega window ends at {hi - 1}, file has {d.shape[0]} frames")
        # Read and convert in frame chunks: the raw stack is never held whole next to its float
        # copy (peak ~1.1x the float stack instead of ~2.3x), so more panels fit in RAM at once.
        raw_shape = tuple(d.shape[1:])
        stack = np.empty((hi - lo,) + raw_shape, dtype=dtype)
        persistent = np.ones(raw_shape, dtype=bool)
        step = 32
        for a in range(lo, hi, step):
            raw = np.asarray(d[a:min(a + step, hi)])
            sent = raw == SENTINEL
            persistent &= sent.all(axis=0)
            blk = stack[a - lo:a - lo + raw.shape[0]]
            blk[...] = raw
            blk[sent] = 0.0
            del raw, sent
    mres = build_mask(stack, low_count_threshold=ps.low_count_threshold, grow=ps.mask_grow)
    mask = np.asarray(mres.mask, bool) | persistent
    if ps.user_mask is not None:
        um = np.asarray(ps.user_mask).astype(bool)
        if um.shape != mask.shape:
            raise ValueError(f"panel {ps.panel_id}: user mask {um.shape} vs detector {mask.shape}")
        mask |= um
    codes = ps.im_trans
    info = {"raw_shape": tuple(int(v) for v in raw_shape), "n_frames": int(stack.shape[0]),
            "n_masked": int(mask.sum()), "n_sentinel_persistent": int(persistent.sum()), "im_trans": codes}
    return _to_calib_array(stack, codes), _to_calib_array(mask, codes), info


# ─────────────────────────────────────────────────────────────────────────────
#  orientation of a domain for a reference lattice
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class OrientationFit:
    U: np.ndarray                  # q_sample (1/Å, no 2π) = U B_ref h
    n_indexed: int                 # claimed g-vectors indexed by U on the reference lattice
    n_input: int
    rms_ang_deg: float             # rms angle between g and U B h over the indexed ones
    setting_error: float           # match_setting orthogonality error (nan when re-indexed)
    method: str                    # "match_setting" | "reindexed"
    hkl: Optional[np.ndarray] = None
    indexed: Optional[np.ndarray] = None


def _procrustes(B_h: np.ndarray, g: np.ndarray) -> np.ndarray:
    """Rotation R minimising sum |R b - g|^2 (rows are vectors)."""
    H = B_h.T @ g
    u, _, vt = np.linalg.svd(H)
    d = np.sign(np.linalg.det(vt.T @ u.T))
    return vt.T @ np.diag([1.0, 1.0, d]) @ u.T


def _index_against(U, B, g1, tol_frac, ang_tol_deg):
    h_f = np.linalg.solve(U @ B, g1.T).T
    h = np.round(h_f)
    ok = (np.max(np.abs(h_f - h), axis=1) < tol_frac) & np.any(h != 0, axis=1)
    pred = (U @ B @ h.T).T
    cosang = np.sum(pred * g1, axis=1) / np.maximum(np.linalg.norm(pred, axis=1) * np.linalg.norm(g1, axis=1), 1e-12)
    ang = np.degrees(np.arccos(np.clip(cosang, -1, 1)))
    ok &= ang < ang_tol_deg
    return ok, h.astype(int), ang


def domain_orientation(UB_1d, lattice_ref, g_2pi: Optional[np.ndarray] = None, *, tol_frac: float = 0.15,
                       ang_tol_deg: float = 0.5, max_setting_error: float = 0.03, n_iter: int = 4,
                       reindex_kwargs: Optional[dict] = None) -> OrientationFit:
    """U of a domain for ``lattice_ref`` (``midas_hkls.Lattice``, conventional setting of the model).

    1. ``match_setting(UB, lattice_ref)``: works when the domain's basis is a signed permutation of
       the reference one (known-cell indexing, or an ab-initio cell already conventional).
    2. Otherwise (``ValueError``: e.g. the primitive cell of an F lattice) and when the claimed
       ``g_2pi`` are given: re-index them against the reference cell by the known-cell search
       (``pipeline._stage_index_known_cell``) and take that UB.
    3. With ``g_2pi``: refine U with the cell held (Procrustes on the indexed g), re-index, repeat.
    """
    from midas_sx.assign import reciprocal_basis
    from midas_sx.setting import match_setting
    B = reciprocal_basis(lattice_ref)
    method, err = "match_setting", float("nan")
    U = None
    try:
        U, _P, err = match_setting(np.asarray(UB_1d, float), lattice_ref, max_orthogonality_error=max_setting_error)
    except ValueError:
        if g_2pi is None:
            raise
    if U is None:
        from .pipeline import _stage_index_known_cell
        cell = lattice_ref.a, lattice_ref.b, lattice_ref.c, lattice_ref.alpha, lattice_ref.beta, lattice_ref.gamma
        kw = {"tol": tol_frac, **(reindex_kwargs or {})}
        r = _stage_index_known_cell({"g_2pi": np.asarray(g_2pi, float), "known_cell": cell, **kw})
        rr = r.get("refine_result") or r
        if not rr.get("success", True) or rr.get("UB") is None:
            raise ValueError("the domain's spots do not index on the reference cell "
                             f"({'; '.join(rr.get('notes', [])) or 'known-cell search failed'})")
        U, _P, err = match_setting(np.asarray(rr["UB"], float), lattice_ref, max_orthogonality_error=0.2)
        method, err = "reindexed", float(err)
    if g_2pi is None:
        return OrientationFit(U, 0, 0, float("nan"), err, method)
    g1 = np.asarray(g_2pi, float) / (2.0 * np.pi)
    ok = np.zeros(len(g1), bool)
    h = np.zeros((len(g1), 3), int)
    ang = np.full(len(g1), np.nan)
    for _ in range(n_iter):
        ok, h, ang = _index_against(U, B, g1, tol_frac, ang_tol_deg)
        if ok.sum() < 3:
            break
        U = _procrustes((B @ h[ok].T).T, g1[ok])
    ok, h, ang = _index_against(U, B, g1, tol_frac, ang_tol_deg)
    rms = float(np.sqrt(np.mean(ang[ok] ** 2))) if ok.any() else float("nan")
    return OrientationFit(U, int(ok.sum()), int(len(g1)), rms, err, method, hkl=h, indexed=ok)


def lattice_from_cell(cell: Sequence[float]):
    from midas_hkls import Lattice
    a, b, c, al, be, ga = (float(v) for v in cell)
    return Lattice(a, b, c, al, be, ga)


def corner_d_min(geom) -> float:
    """Smallest d on the detector (largest corner 2theta), for the reflection pool."""
    from midas_sx.geometry import spot_directions
    nz, ny = float(geom.n_pix_z), float(geom.n_pix_y)
    _, tth, _ = spot_directions(np.array([0.0, 0.0, nz - 1.0, nz - 1.0]),
                                np.array([0.0, ny - 1.0, 0.0, ny - 1.0]), geom)
    return float(geom.wavelength_A / (2.0 * math.sin(math.radians(float(np.max(tth)) / 2.0))))
