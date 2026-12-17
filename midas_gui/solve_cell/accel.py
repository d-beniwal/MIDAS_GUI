"""Compute back-ends for the Solve Cell hot loops: CPU threads and CUDA / Apple-MPS GPUs.

Every function here is a drop-in for a slower reference implementation elsewhere (named in its
docstring) and returns the same answer:

* the **CPU path is exact** -- bit-identical to the reference, verified by
  ``tests/test_solve_cell_accel.py`` -- and only removes waste (dead work, a per-orientation 3x3
  inverse) or replaces a GIL-holding step with one that releases the GIL so threads really run in
  parallel;
* the **GPU path works in float32** (Apple MPS has no float64), so a value lying exactly on a
  tolerance edge can land on the other side. Counts can differ by a reflection or so; the tests
  bound the difference.

Why threads and not ``asyncio``: the work is numerical and CPU-bound. ``asyncio`` interleaves
coroutines on ONE thread, which helps only while code waits on I/O, and the numpy/scipy kernels
never yield to an event loop. Threads run numpy's GIL-releasing kernels on all cores at once, and
they overlap file reads (prefetching the next panel) just as an event loop would, without one.

Settings, shared by the GUI and headless (``spec["compute"]``)::

    {"device": "auto" | "cpu" | "cuda" | "mps",   # auto: cuda, then mps, else cpu
     "workers": null | int,                        # CPU threads (default: every core)
     "panel_workers": null | int}                  # panels ingested at once (default: by free RAM)
"""
from __future__ import annotations

import os
import pickle
import threading
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from typing import Optional, Sequence

import numpy as np

DEVICES = ("auto", "cpu", "cuda", "mps")

# ─────────────────────────────────────────────────────────────────────────────
#  device / worker resolution
# ─────────────────────────────────────────────────────────────────────────────

_DEFAULT = {"device": "auto", "workers": None, "panel_workers": None, "processes": True}
_state = dict(_DEFAULT)
_lock = threading.RLock()     # re-entrant: process_pool() reads settings() under it


def configure(compute: Optional[dict] = None) -> dict:
    """Set the process-wide compute settings (``None`` / missing keys = defaults). Returns them."""
    c = dict(compute or {})
    unknown = sorted(set(c) - set(_DEFAULT))
    if unknown:
        raise ValueError(f"compute: unknown keys {unknown} (known: {sorted(_DEFAULT)})")
    dev = str(c.get("device") or "auto").lower()
    if dev not in DEVICES:
        raise ValueError(f"compute.device must be one of {DEVICES}, got {dev!r}")
    with _lock:
        _state.update(_DEFAULT)
        _state.update({k: v for k, v in c.items() if v is not None})
        _state["device"] = dev
        return dict(_state)


def settings() -> dict:
    with _lock:
        return dict(_state)


def cpu_workers(n: Optional[int] = None) -> int:
    """Thread budget: ``n``, else the configured ``workers``, else every core."""
    if n is None:
        n = settings().get("workers")
    if n is None:
        n = os.cpu_count() or 1
    return max(1, int(n))


def _torch():
    try:
        import torch
        return torch
    except Exception:          # pragma: no cover - torch is a hard dependency of midas-defect
        return None


def gpu_available() -> dict:
    """``{"cuda": bool, "mps": bool}``."""
    t = _torch()
    if t is None:
        return {"cuda": False, "mps": False}
    mps = bool(getattr(t.backends, "mps", None) and t.backends.mps.is_available())
    return {"cuda": bool(t.cuda.is_available()), "mps": mps}


def resolve_device(pref: Optional[str] = None) -> str:
    """``"cpu"``, ``"cuda"`` or ``"mps"`` for a preference (``None`` = the configured device).
    An unavailable GPU falls back to the CPU rather than failing the run."""
    pref = str(pref or settings()["device"]).lower()
    have = gpu_available()
    if pref == "auto":
        return "cuda" if have["cuda"] else ("mps" if have["mps"] else "cpu")
    if pref in ("cuda", "mps") and not have[pref]:
        return "cpu"
    return pref if pref in ("cpu", "cuda", "mps") else "cpu"


# Operations an Apple-MPS GPU measurably speeds up (M3 Pro, torch 2.4, 2026-12-16): the
# orientation search (dense float32 matmuls, ~7x the threaded CPU). The sort-based background
# median NEVER runs on MPS: it was slower than 12 CPU threads, and MPS int64 bit operations gave
# wrong medians for a few pixels (the same torch code is exact on the CPU and on CUDA).
_MPS_AUTO_OPS = {"search"}
_MPS_NEVER_OPS = {"background"}


def op_device(op: str, pref: Optional[str] = None) -> str:
    """Device for one operation: an explicit preference is honoured (if available, and never MPS for
    ``_MPS_NEVER_OPS``); ``auto`` picks CUDA for everything and MPS only for ``_MPS_AUTO_OPS``."""
    pref = str(pref or settings()["device"]).lower()
    if pref != "auto":
        dev = resolve_device(pref)
        return "cpu" if (dev == "mps" and op in _MPS_NEVER_OPS) else dev
    have = gpu_available()
    if have["cuda"]:
        return "cuda"
    if have["mps"] and op in _MPS_AUTO_OPS:
        return "mps"
    return "cpu"


def describe() -> str:
    s = settings()
    dev = resolve_device()
    return (f"compute: device {dev} (asked {s['device']}), {cpu_workers()} CPU threads, "
            f"panel workers {s.get('panel_workers') or 'auto'}")


def _sync(torch, device: str) -> None:
    if device == "cuda":
        torch.cuda.synchronize()
    elif device == "mps":
        torch.mps.synchronize()


def available_memory() -> int:
    """Bytes of RAM free for new allocations (psutil; a conservative 4 GB if unknown)."""
    try:
        import psutil
        return int(psutil.virtual_memory().available)
    except Exception:          # pragma: no cover
        return 4 << 30


def panel_workers(n_panels: int, bytes_per_panel: int, requested: Optional[int] = None) -> int:
    """How many panels to ingest at once: the requested/configured count, else as many as fit in
    70 % of the free RAM (``bytes_per_panel`` = estimated peak of one panel), at most one per two
    cores (each panel also threads internally) and never more than ``n_panels``."""
    if requested is None:
        requested = settings().get("panel_workers")
    if requested is not None:
        return max(1, min(int(requested), n_panels))
    by_mem = int(0.7 * available_memory() // max(int(bytes_per_panel), 1))
    by_cpu = max(1, cpu_workers() // 2)
    return max(1, min(n_panels, by_mem, by_cpu))


# ─────────────────────────────────────────────────────────────────────────────
#  process pool (GIL-bound Python work: ab-initio indexing trials)
# ─────────────────────────────────────────────────────────────────────────────

_pool = None
_pool_n = 0


def _noop_import():
    from . import headless  # noqa: F401  (imports the indexing stack once per worker)
    import midas_hkls.ab_initio  # noqa: F401
    return os.getpid()


def process_pool(n: int):
    """A shared spawn-context process pool (``n`` workers when created on first use; kept for
    later steps so the imports are paid once). ``None`` when processes are disabled
    (``compute.processes: false``) or ``n`` < 2."""
    global _pool, _pool_n
    if n < 2 or not settings().get("processes", True):
        return None
    with _lock:
        # An existing pool is reused even when smaller than ``n``: its workers are warm (imports
        # paid), which beats spawning a wider pool for one step.
        if _pool is None:
            import multiprocessing as mp
            from concurrent.futures import ProcessPoolExecutor
            _pool = ProcessPoolExecutor(max_workers=n, mp_context=mp.get_context("spawn"))
            _pool_n = n
            # Every worker would otherwise start a BLAS / OpenMP / torch pool as wide as the
            # machine: n workers x all cores oversubscribes the CPU (5 structure panels at once ran
            # 2x slower each). The native libraries read these variables when the worker imports
            # them, so the workers are started now, with the variables set, then they are restored.
            per = str(max(1, cpu_workers() // n))
            names = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
                     "VECLIB_MAXIMUM_THREADS", "NUMEXPR_NUM_THREADS")
            old = {k: os.environ.get(k) for k in names}
            try:
                os.environ.update({k: per for k in names})
                for _ in range(n):
                    _pool.submit(os.getpid)          # spawns the worker processes now
            finally:
                for k, v in old.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
        return _pool


def warm_process_pool(n: int) -> None:
    """Start the pool's workers and their imports in the background (a side task: it overlaps
    ingest, so the indexing trials later find warm workers)."""
    try:
        pool = process_pool(n)
        if pool is not None:
            for _ in range(n):
                pool.submit(_noop_import)
    except Exception:                                  # pragma: no cover
        pass


def map_processes(fn, args: list, n: Optional[int] = None, max_in_flight: Optional[int] = None,
                  on_result=None):
    """``[fn(*a) for a in args]`` on the process pool, in order; ``None`` if the pool is unavailable
    or breaks (the caller then runs serially). ``max_in_flight`` caps how many run at once whatever
    the pool size (memory-bound work); ``on_result(i, value)`` is called as each one finishes."""
    from concurrent.futures import FIRST_COMPLETED, wait
    n = min(len(args), cpu_workers(n))
    pool = process_pool(n)
    if pool is None:
        return None
    cap = max(1, int(max_in_flight or len(args)))
    try:
        out, pending, nxt = [None] * len(args), {}, 0
        while nxt < len(args) or pending:
            while nxt < len(args) and len(pending) < cap:
                pending[pool.submit(fn, *args[nxt])] = nxt
                nxt += 1
            done, _ = wait(list(pending), return_when=FIRST_COMPLETED)
            for f in done:
                i = pending.pop(f)
                out[i] = f.result()
                if on_result is not None:
                    on_result(i, out[i])
        return out
    except (BrokenProcessPool, pickle.PicklingError) as exc:
        # the pool itself failed (a worker died, e.g. out of memory, or an argument cannot be
        # sent): the caller reruns the work in this process. An error raised BY the work is
        # re-raised as it would be serially.
        # Typical cause: the calling script lacks an ``if __name__ == "__main__":`` guard, so every
        # spawned worker re-runs it. Retrying would fail the same way at every step: processes
        # are switched off for the rest of this session (threads and GPU paths stay on).
        global _pool
        print(f"[solve-cell] accel: process pool failed ({type(exc).__name__}: {exc}); running in this "
              "process from now on (a script that starts Solve Cell needs an `if __name__ == \"__main__\":` "
              "guard for worker processes)")
        with _lock:
            _pool = None
            _state["processes"] = False
        return None


def shutdown_process_pool() -> None:
    global _pool
    with _lock:
        if _pool is not None:
            _pool.shutdown(wait=False, cancel_futures=True)
            _pool = None


# ─────────────────────────────────────────────────────────────────────────────
#  detector mask (reference: midas_defect.ingest.build_mask)
# ─────────────────────────────────────────────────────────────────────────────

def median_over_frames(frames: np.ndarray, max_workers: Optional[int] = None) -> np.ndarray:
    """``np.median(frames, axis=0)`` computed on row blocks in threads (same values: each pixel's
    median is taken over the same frame values whatever the blocking)."""
    frames = np.asarray(frames)
    n = cpu_workers(max_workers)
    rows = frames.shape[1]
    if n <= 1 or rows < 2 * n:
        return np.median(frames, axis=0)
    edges = np.linspace(0, rows, min(rows, 4 * n) + 1).astype(int)
    out = np.empty(frames.shape[1:], dtype=np.result_type(frames.dtype, np.float64)
                   if not np.issubdtype(frames.dtype, np.floating) else frames.dtype)

    def one(k):
        a, b = edges[k], edges[k + 1]
        out[a:b] = np.median(frames[:, a:b], axis=0)
    with ThreadPoolExecutor(n) as ex:
        list(ex.map(one, range(len(edges) - 1)))
    return out


def build_mask(frames: np.ndarray, *, low_count_threshold: float = 20.0, grow: int = 2,
               max_workers: Optional[int] = None):
    """``midas_defect.ingest.build_mask`` with the per-pixel median over frames on threads
    (the single-threaded median was ~2 s of every 400-frame Pilatus panel). Same ``MaskResult``."""
    from scipy import ndimage
    from midas_defect.ingest import MaskResult
    frames = np.asarray(frames)
    if frames.ndim != 3:
        raise ValueError(f"frames must be (n_frames, n_rows, n_cols), got {frames.shape}")
    if frames.shape[0] < 1:
        raise ValueError("need at least one frame")
    negative = frames[0] < 0
    median_frame = median_over_frames(frames, max_workers)
    low_count = (median_frame < low_count_threshold) & ~negative
    mask = negative | low_count
    if grow:
        mask = ndimage.binary_dilation(mask, iterations=int(grow))
    return MaskResult(mask=mask, negative=negative, low_count=low_count, median_frame=median_frame,
                      grow=int(grow), low_count_threshold=float(low_count_threshold))


# ─────────────────────────────────────────────────────────────────────────────
#  background subtraction (reference: midas_defect.ingest.subtract_background)
# ─────────────────────────────────────────────────────────────────────────────

def _f32_sort_key(x: np.ndarray) -> np.ndarray:
    """float32 -> uint32 whose unsigned order is the float order (sign-magnitude flip)."""
    b = np.ascontiguousarray(x, dtype=np.float32).view(np.uint32)
    return np.where(b & np.uint32(0x80000000), ~b, b | np.uint32(0x80000000))


def _f32_from_key(k: np.ndarray) -> np.ndarray:
    k = k.astype(np.uint32)
    b = np.where(k & np.uint32(0x80000000), k & np.uint32(0x7FFFFFFF), ~k)
    return b.view(np.float32)


class PolarBins:
    """The (2θ, sector) cell geometry of one detector + mask, shared by every frame of a series.
    Same arithmetic as ``midas_defect.ingest._polar_bins``; adds what a sort-based median needs
    (cell counts, segment starts, the cell key in the high 32 bits)."""

    def __init__(self, tth_deg, azimuth_deg, mask, n_sectors: int, tth_bin: float,
                 min_pixels_per_cell: int = 8, smooth_bins: int = 5):
        from midas_defect.ingest import _polar_bins
        self.ti, self.ai, self.good, self.cell, self.n_tth, self.n_cells = _polar_bins(
            tth_deg, azimuth_deg, mask, int(n_sectors), float(tth_bin))
        self.n_sectors = int(n_sectors)
        self.mask = ~self.good
        self.min_pixels = int(min_pixels_per_cell)
        self.smooth_bins = int(smooth_bins)
        self.counts = np.bincount(self.cell, minlength=self.n_cells)
        self.have = self.counts >= self.min_pixels
        starts = np.concatenate([[0], np.cumsum(self.counts)[:-1]])
        nz = self.counts > 0
        self.lo_idx = np.where(nz, starts + (self.counts - 1) // 2, 0)
        self.hi_idx = np.where(nz, starts + self.counts // 2, 0)
        self.cell_hi = self.cell.astype(np.uint64) << np.uint64(32)
        self.flat_bg_idx = (self.ti * self.n_sectors + self.ai).ravel()

    def cell_medians(self, value_f32: np.ndarray) -> np.ndarray:
        """Per-cell median of ``value_f32`` (the good pixels, float32), ``0.0`` where a cell has
        fewer than ``min_pixels`` values -- ``_grouped_median`` exactly (even counts average the
        two middle values in float64)."""
        key = self.cell_hi | _f32_sort_key(value_f32).astype(np.uint64)
        key.sort()                                         # releases the GIL
        low = np.uint64(0xFFFFFFFF)
        lo = _f32_from_key(key[self.lo_idx] & low).astype(np.float64)
        hi = _f32_from_key(key[self.hi_idx] & low).astype(np.float64)
        return np.where(self.have, (lo + hi) / 2.0, 0.0)

    def background_from_medians(self, med: np.ndarray) -> np.ndarray:
        """Fill / smooth the cell medians and expand them to a full frame (float64) -- the tail
        of ``_polar_median_background_from_bins``."""
        return _cell_table(self, med)[self.flat_bg_idx].reshape(self.ti.shape)


def _subtract_frame_cpu(frame: np.ndarray, bins: PolarBins) -> np.ndarray:
    """One frame of ``subtract_background`` (float32 out). The reference also fills masked pixels
    with the frame's global median first; masked pixels never enter a cell and are zeroed at the
    end, so that ~1M-element median per frame is dead work and is skipped."""
    a = frame.astype(np.float64)
    vals = frame[bins.good]
    if vals.dtype != np.float32 or not np.isfinite(vals).all():
        return None                                         # caller falls back to the reference
    bg = bins.background_from_medians(bins.cell_medians(vals))
    s = a - bg
    s[bins.mask] = 0.0
    return s.astype(np.float32)


def subtract_background(frames: np.ndarray, tth_deg, azimuth_deg, mask, *, n_sectors: int = 8,
                        tth_bin: float = 0.02, max_workers: Optional[int] = None,
                        device: Optional[str] = None) -> np.ndarray:
    """``midas_defect.ingest.subtract_background``, faster.

    CPU: the grouped median is a sort of (cell, value) keys -- numpy's sort releases the GIL, the
    pandas group-by it replaces does not, so ``max_workers`` threads now scale with the cores.
    Bit-identical for float32 frames without NaN/inf (anything else: the reference, frame by frame).
    GPU (``device`` cuda; never MPS, see ``_MPS_NEVER_OPS``): the same sort-based median on batches of frames on the device; the
    medians are the same float32 pixel values, the fill/smooth runs in float64 on the CPU and the
    subtraction on the device in float32 (differences ~1e-7 relative)."""
    frames = np.asarray(frames)
    dev = op_device("background", device)
    n = max(1, min(cpu_workers(max_workers), frames.shape[0]))
    if dev == "cpu" and n <= 2:
        # the sort-based median wins only with threads: one sort is ~2x a pandas group-by
        from midas_defect.ingest import subtract_background as ref
        return ref(frames, tth_deg, azimuth_deg, mask, n_sectors=n_sectors, tth_bin=tth_bin, max_workers=n)
    bins = PolarBins(tth_deg, azimuth_deg, mask, n_sectors, tth_bin)
    if dev != "cpu" and frames.dtype == np.float32:
        try:
            return _subtract_gpu(frames, bins, dev)
        except Exception as exc:                       # pragma: no cover - device specific
            print(f"[solve-cell] accel: GPU background failed on {dev} ({exc}); using the CPU")
    out = np.empty(frames.shape, dtype=np.float32)

    def one(k: int) -> None:
        s = _subtract_frame_cpu(frames[k], bins)
        if s is None:
            from midas_defect.ingest import subtract_background as ref
            s = ref(frames[k:k + 1], tth_deg, azimuth_deg, mask, n_sectors=n_sectors, tth_bin=tth_bin)[0]
        out[k] = s

    with ThreadPoolExecutor(n) as ex:
        list(ex.map(one, range(frames.shape[0])))
    return out


def _subtract_gpu(frames: np.ndarray, bins: PolarBins, device: str) -> np.ndarray:
    torch = _torch()
    n_f = frames.shape[0]
    n_good = int(bins.good.sum())
    out = np.empty(frames.shape, dtype=np.float32)
    good_t = torch.from_numpy(np.flatnonzero(bins.good.ravel())).to(device)
    cell_hi = torch.from_numpy(bins.cell_hi.view(np.int64)).to(device)
    lo_idx = torch.from_numpy(bins.lo_idx.astype(np.int64)).to(device)
    hi_idx = torch.from_numpy(bins.hi_idx.astype(np.int64)).to(device)
    mask_t = torch.from_numpy(bins.mask.ravel()).to(device)
    bg_idx = torch.from_numpy(bins.flat_bg_idx.astype(np.int64)).to(device)
    # batch so one batch's int64 keys stay ~256 MB
    batch = max(1, min(n_f, (256 << 20) // max(8 * n_good, 1)))
    low = 0xFFFFFFFF
    for b0 in range(0, n_f, batch):
        b1 = min(n_f, b0 + batch)
        fr = torch.from_numpy(np.ascontiguousarray(frames[b0:b1]).reshape(b1 - b0, -1)).to(device)
        vals = fr[:, good_t]
        if not bool(torch.isfinite(vals).all()):
            raise ValueError("non-finite pixel values")
        bits = vals.contiguous().view(torch.int32).to(torch.int64) & low        # raw uint32 bits
        sign = (bits & 0x80000000) != 0
        key32 = torch.where(sign, (~bits) & low, bits | 0x80000000)
        key = cell_hi.unsqueeze(0) | key32
        key, _ = torch.sort(key, dim=1)
        def pick(idx):
            k = (torch.gather(key, 1, idx.unsqueeze(0).expand(b1 - b0, -1)) & low)
            s = (k & 0x80000000) != 0
            raw = torch.where(s, k & 0x7FFFFFFF, (~k) & low)
            return raw.to(torch.int32).view(torch.float32)
        lo_v, hi_v = pick(lo_idx).cpu().numpy(), pick(hi_idx).cpu().numpy()
        meds = np.where(bins.have, (lo_v.astype(np.float64) + hi_v.astype(np.float64)) / 2.0, 0.0)
        cell_bg = np.stack([_cell_table(bins, m) for m in meds])      # (b, n_cells) float64
        cb = torch.from_numpy(cell_bg.astype(np.float32)).to(device)
        bg = cb[:, bg_idx]
        s = fr - bg
        s[:, mask_t] = 0.0
        out[b0:b1] = s.reshape((b1 - b0,) + frames.shape[1:]).cpu().numpy()
    _sync(torch, device)
    return out


def _cell_table(bins: PolarBins, med: np.ndarray) -> np.ndarray:
    """Filled + smoothed background per (2θ, sector) cell, flattened (float64)."""
    from scipy import ndimage
    m = med.reshape(bins.n_tth, bins.n_sectors).copy()
    have = bins.have.reshape(bins.n_tth, bins.n_sectors)
    ar = np.arange(bins.n_tth)
    for j in range(bins.n_sectors):
        nz = np.flatnonzero(have[:, j])
        if nz.size:
            m[:, j] = np.interp(ar, nz, m[nz, j])
    if bins.smooth_bins > 1:
        m = ndimage.uniform_filter1d(m, bins.smooth_bins, axis=0)
    return m.ravel()


def choose_sectors(frames, tth_deg, azimuth_deg, mask, *, candidates: Sequence[int] = (1, 8, 24, 48, 96),
                   threshold: float = 200.0, min_vol: int = 10, tth_bin: float = 0.02,
                   max_workers: Optional[int] = None, device: Optional[str] = None):
    """``midas_defect.ingest.choose_sectors`` with the faster :func:`subtract_background`.

    Same winner and table: candidates are reduced in their own order, ties keep the earlier one.
    A single candidate needs no comparison, so its two full-stack ``count_signed_blobs`` labelings
    (a 3-D connected-component pass each, several seconds on a 400-frame Pilatus stack) are skipped
    and the table reports them as not measured."""
    import pandas as pd
    from midas_defect.ingest import BackgroundChoice, count_signed_blobs
    candidates = [int(c) for c in candidates]
    if len(candidates) == 1:
        n = candidates[0]
        stack = subtract_background(frames, tth_deg, azimuth_deg, mask, n_sectors=n, tth_bin=tth_bin,
                                    max_workers=max_workers, device=device)
        table = pd.DataFrame([{"n_sectors": n, "positive": None, "negative": None, "neg_over_pos": float("nan")}])
        return BackgroundChoice(n_sectors=n, stack=stack, table=table)
    rows, best = [], None
    for n in candidates:
        stack = subtract_background(frames, tth_deg, azimuth_deg, mask, n_sectors=n, tth_bin=tth_bin,
                                    max_workers=max_workers, device=device)
        pos, neg = count_signed_blobs(stack, mask, threshold=threshold, min_vol=min_vol)
        ratio = neg / max(pos, 1)
        rows.append({"n_sectors": n, "positive": pos, "negative": neg, "neg_over_pos": ratio})
        if best is None or ratio < best[0]:
            best = (ratio, n, stack)
        del stack
    return BackgroundChoice(n_sectors=best[1], stack=best[2], table=pd.DataFrame(rows))


# ─────────────────────────────────────────────────────────────────────────────
#  3-D blob finding (reference: midas_defect.ingest.find_blobs_3d)
# ─────────────────────────────────────────────────────────────────────────────

#: midas-defect versions whose ``find_blobs_3d`` :func:`find_blobs_3d` reproduces (checked by
#: tests/test_solve_cell_accel.py); any other version runs the backend's own function.
FIND_BLOBS_VERSIONS = ("0.10.0",)


def _label_volumes(lab: np.ndarray, mask: np.ndarray, n_lab: int, frames_per_chunk: int = 16) -> np.ndarray:
    """``np.bincount(lab[~mask broadcast].ravel(), minlength=n_lab + 1)`` without the stack-sized
    temporaries (the boolean index copies every unmasked label, and bincount casts that copy to
    int64: ~3x the label array). Counted frame chunk by frame chunk: the same integers."""
    good = ~np.asarray(mask, bool)
    vol = np.zeros(n_lab + 1, dtype=np.int64)
    for k0 in range(0, lab.shape[0], frames_per_chunk):
        vol += np.bincount(lab[k0:k0 + frames_per_chunk][:, good].ravel(), minlength=n_lab + 1)
    return vol


def find_blobs_available() -> bool:
    try:
        import midas_defect
        return getattr(midas_defect, "__version__", None) in FIND_BLOBS_VERSIONS
    except Exception:                                  # pragma: no cover
        return False


def find_blobs_3d(stack: np.ndarray, mask: np.ndarray, *, threshold: float = 200.0, min_vol: int = 10,
                  split_ratio: float = 3.0, gap_bridge: int = 21, core_frac: float = 0.5,
                  return_counts: bool = False, max_workers: int = 1, inplace: bool = False):
    """``midas_defect.ingest.find_blobs_3d`` (same table and counts) using ~half the memory.

    The reference copies the stack before zeroing masked pixels, and counts blob volumes through a
    boolean index + int64 cast of the full label array. With ``inplace=True`` the caller's stack
    (one it no longer needs, e.g. ingest's subtracted stack) is zeroed in place; volumes are counted
    per frame chunk. That frees ~3 stack-sizes at the peak, which is what lets two Pilatus panels
    ingest side by side in 36 GB. The per-blob splitting and statistics are the backend's own
    helpers, called exactly as the reference calls them. Falls back to the backend for an untested
    midas-defect version or ``return_labels``."""
    import pandas as pd
    from scipy import ndimage
    from midas_defect import ingest as I
    if not find_blobs_available():
        return I.find_blobs_3d(stack, mask, threshold=threshold, min_vol=min_vol, split_ratio=split_ratio,
                               gap_bridge=gap_bridge, core_frac=core_frac, return_counts=return_counts,
                               max_workers=max_workers)
    stack = np.asarray(stack)
    mask = np.asarray(mask, bool)
    if stack.ndim != 3:
        raise ValueError(f"stack must be 3-D (ω, row, col), got {stack.shape}")
    if mask.shape != stack.shape[1:]:
        raise ValueError(f"mask {mask.shape} does not match frames {stack.shape[1:]}")
    if not 0.0 < core_frac < 1.0:
        raise ValueError("core_frac must be in (0, 1)")
    if not inplace:
        stack = stack.copy()
    stack[:, mask] = 0.0

    binary = I._bridge_gaps(stack > threshold, mask, int(gap_bridge), max_workers=max_workers)
    lab, n_lab = ndimage.label(binary, structure=I._CONN3)
    del binary
    vol = _label_volumes(lab, mask, n_lab)
    keep = np.zeros(n_lab + 1, bool)
    keep[1:] = vol[1:] >= min_vol
    counts = {"labelled": int(n_lab), "rejected_small": int(n_lab - keep.sum()),
              "kept": int(keep.sum()), "blobs_split": 0}

    objects = ndimage.find_objects(lab)
    rows = []
    for L in np.flatnonzero(keep):                     # --- verbatim from the reference ---
        sl = objects[L - 1]
        m = (lab[sl] == L)
        img = stack[sl] * m
        sub = I._split_blob(img, m, split_ratio, threshold)
        ids = np.unique(sub)
        ids = ids[ids > 0]
        if ids.size > 1:
            counts["blobs_split"] += 1
        full_idx = np.array(np.nonzero(m))
        full_wt = img[m]
        full_stats = I._region_shape_stats(full_idx, full_wt)
        full_stats["volume_vox"] = int(m.sum())
        full_stats["n_frames"] = int(np.unique(full_idx[0]).size)
        full_stats["peak_counts"] = float(img.max())
        full_stats["n_sub_peaks"] = int(ids.size)
        for j in ids:
            mm = (sub == j)
            w = img * mm
            total = float(w.sum())
            if total <= 0:
                continue
            idx = np.array(np.nonzero(mm))
            wt = w[mm]
            core = mm & (w > core_frac * w.max())
            if not core.any():
                core = mm
            cidx = np.array(np.nonzero(core))
            cwt = w[core]
            com = (cidx * cwt).sum(1) / cwt.sum()
            k0, r0, c0 = sl[0].start, sl[1].start, sl[2].start
            stats = I._region_shape_stats(idx, wt)
            row = dict(blob_id=int(L), sub_id=int(j),
                       frame=float(com[0] + k0), row=float(com[1] + r0), col=float(com[2] + c0),
                       integrated=total, volume_vox=int(mm.sum()),
                       n_frames=int(np.unique(idx[0]).size), peak_counts=float(w.max()))
            row.update(stats)
            row.update({f"full_{k}": v for k, v in full_stats.items()})
            rows.append(row)
    df = pd.DataFrame(rows, columns=list(I.SPOT_COLUMNS))
    counts["sub_peaks"] = len(df)
    return (df, counts) if return_counts else df


# ─────────────────────────────────────────────────────────────────────────────
#  known-cell random-orientation search (reference: pipeline._random_rotation_search)
# ─────────────────────────────────────────────────────────────────────────────

def _rotation_chunks(rng: np.random.Generator, n: int, chunk: int) -> list:
    """The rotation matrices the reference draws, in its order and chunking."""
    from scipy.spatial.transform import Rotation
    out, done = [], 0
    while done < n:
        m = min(chunk, n - done)
        out.append(Rotation.random(m, random_state=rng).as_matrix())
        done += m
    return out


def _search_cpu(B0inv: np.ndarray, g_work: np.ndarray, rot_chunks: list, tol: float):
    """Best count and (chunk, index) over pre-drawn rotations. inv(R B0) = B0^-1 R^T, so the
    reference's per-orientation ``np.linalg.inv`` is replaced by one product (same values to
    rounding; the counts agree)."""
    gT = np.ascontiguousarray(g_work.T)
    best_n, best_at = -1, None
    for ci, R in enumerate(rot_chunks):
        h = (B0inv[None] @ R.transpose(0, 2, 1)) @ gT          # (m, 3, G)
        h -= np.round(h)
        np.abs(h, out=h)
        nm = (h.max(axis=1) < tol).sum(axis=1)
        i = int(np.argmax(nm))
        if nm[i] > best_n:
            best_n, best_at = int(nm[i]), (ci, i)
    return best_n, best_at


def _search_gpu(B0inv: np.ndarray, g_work: np.ndarray, rot_chunks: list, tol: float, device: str):
    torch = _torch()
    dt = torch.float64 if device == "cuda" else torch.float32
    Bi = torch.as_tensor(B0inv, dtype=dt, device=device)
    gT = torch.as_tensor(np.ascontiguousarray(g_work.T), dtype=dt, device=device)
    R = torch.as_tensor(np.concatenate(rot_chunks), dtype=dt, device=device)
    sizes = [len(c) for c in rot_chunks]
    counts = []
    step = max(1, (64 << 20) // max(24 * gT.shape[1], 1))       # ~64 MB of hkl per slice
    for s in range(0, R.shape[0], step):
        h = (Bi @ R[s:s + step].transpose(1, 2)) @ gT
        h = (h - torch.round(h)).abs().amax(dim=1)
        counts.append((h < tol).sum(dim=1))
    nm = torch.cat(counts).cpu().numpy()
    flat = int(np.argmax(nm))                     # first maximum = the reference's tie rule
    ci = int(np.searchsorted(np.cumsum(sizes), flat, side="right"))
    i = flat - (int(np.cumsum(sizes)[ci - 1]) if ci else 0)
    return int(nm[flat]), (ci, i)


def _run_search(B0inv, g, rots, tol, dev):
    if dev != "cpu":
        try:
            return _search_gpu(B0inv, g, rots, tol, dev)
        except Exception as exc:                      # pragma: no cover - device specific
            print(f"[solve-cell] accel: GPU search failed on {dev} ({exc}); using the CPU")
    return _search_cpu(B0inv, g, rots, tol)


def rotation_search(B0: np.ndarray, g_work: np.ndarray, n: int, rng: np.random.Generator, tol: float,
                    chunk: int = 2000, device: Optional[str] = None):
    """``pipeline._random_rotation_search``: ``(best_n, best_UB)`` over ``n`` random orientations."""
    g_work = np.asarray(g_work, float)
    rots = _rotation_chunks(rng, int(n), int(chunk))
    dev = op_device("search", device) if len(g_work) else "cpu"
    best_n, at = _run_search(np.linalg.inv(B0), g_work, rots, tol, dev)
    return best_n, (None if at is None else rots[at[0]][at[1]] @ B0)


def known_cell_search(B0: np.ndarray, g_work: np.ndarray, n_search: int, rng: np.random.Generator,
                      tol: float, chunk: int, n_null_draws: int, *, workers: Optional[int] = None,
                      device: Optional[str] = None):
    """The search + null test of ``pipeline._stage_index_known_cell`` in one call.

    Returns ``(best_n, best_UB, null_best)`` -- the same random draws in the same order as the
    reference loop (rotations for the real search, then per null draw: scrambled directions, then
    its rotations), so a fixed ``rng_seed`` reproduces it. The 1 + ``n_null_draws`` searches are
    independent once drawn and run on ``workers`` threads (CPU) or on the GPU."""
    g_work = np.asarray(g_work, float)
    B0inv = np.linalg.inv(B0)
    dev = op_device("search", device)
    g_norm = np.linalg.norm(g_work, axis=1)
    jobs = [(g_work, _rotation_chunks(rng, n_search, chunk))]
    for _ in range(int(n_null_draws)):
        d = rng.normal(size=g_work.shape)
        d /= np.linalg.norm(d, axis=1, keepdims=True)
        jobs.append((d * g_norm[:, None], _rotation_chunks(rng, n_search, chunk)))

    def run(job):
        return _run_search(B0inv, job[0], job[1], tol, dev)

    nw = 1 if dev != "cpu" else max(1, min(cpu_workers(workers), len(jobs)))
    if nw == 1:
        res = [run(j) for j in jobs]
    else:
        with ThreadPoolExecutor(nw) as ex:
            res = list(ex.map(run, jobs))
    best_n, at = res[0]
    best_UB = None if at is None else jobs[0][1][at[0]][at[1]] @ B0
    null_best = np.array([r[0] for r in res[1:]], dtype=int)
    return best_n, best_UB, null_best
