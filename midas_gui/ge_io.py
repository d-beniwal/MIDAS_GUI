"""Raw GE detector files (``*.ge1`` … ``*.ge5``, ``*.edf.geN``).

A GE file is a header followed by one or more uint16 frames back to back:
APS writes either an EDF text block (``.edf.geN``), a GE ADEPT binary header,
or a blanked 8192-byte header.  The frame shape, header size and frame count
come from MIDAS's own reader (``midas_calibrate_v2.io.readers``) so the GUI
and the backend can never disagree about a file's layout; if that package is
not importable a local copy of the same fallback rule (8192-byte or no
header, whole square uint16 frames) is used.

Everything here reads with seeks — a single frame of a 12 GB, 1441-frame scan
costs one frame of I/O, not twelve gigabytes.  That is the point of this
module: ``np.fromfile`` of the whole file to return frame 0 is what the viewer
did before, and over a network share it is minutes per click.
"""
from __future__ import annotations

import re
import threading
import warnings
from collections import OrderedDict
from pathlib import Path
from typing import NamedTuple, Optional

import numpy as np

_GE_NAME_RE = re.compile(r"\.ge\d*$", re.IGNORECASE)

# Same fallback rule midas_calibrate_v2 uses when a file has no usable header.
_GE_DEFAULT_HEADER_BYTES = 8192
_FALLBACK_SIDES = (4096, 2048, 1024, 512)
_ITEMSIZE = 2                                   # uint16 detector counts


class GELayout(NamedTuple):
    """Where the frames of one GE file live."""
    offset: int          # header bytes preceding frame 0
    n_frames: int
    nrows: int
    ncols: int
    note: str = ""       # non-empty when the layout is a guess (see warnings)

    @property
    def frame_bytes(self) -> int:
        return self.nrows * self.ncols * _ITEMSIZE

    @property
    def shape(self) -> tuple:
        return (self.nrows, self.ncols)


def is_ge_file(path) -> bool:
    """True for a raw GE file name: suffix ``.ge`` or ``.geN`` (also the
    ``.edf.geN`` double extension, whose last suffix is still ``.geN``)."""
    return bool(_GE_NAME_RE.search(Path(str(path)).name))


_LAYOUTS: "OrderedDict[tuple, GELayout]" = OrderedDict()
_LAYOUT_LOCK = threading.Lock()
_LAYOUT_CACHE_MAX = 64


def _fallback_layout(path: Path, size: int) -> GELayout:
    for offset in (_GE_DEFAULT_HEADER_BYTES, 0):
        payload = size - offset
        if payload <= 0:
            continue
        for side in _FALLBACK_SIDES:
            frame = side * side * _ITEMSIZE
            if payload >= frame and payload % frame == 0:
                return GELayout(offset, payload // frame, side, side,
                                "header not parsed; shape inferred from file size")
    raise ValueError(
        f"{path.name}: {size} B is not a whole number of square uint16 frames "
        f"with or without an {_GE_DEFAULT_HEADER_BYTES} B header")


def ge_layout(path) -> GELayout:
    """Resolve ``(offset, n_frames, nrows, ncols)`` for a GE file.

    Cached per (path, size, mtime) so scrubbing a frame slider does not
    re-parse the header — and a file that is still being written re-resolves
    as it grows.  Raises ``ValueError`` for a file that is not a whole number
    of frames, ``FileNotFoundError`` if it is missing.
    """
    p = Path(str(path))
    st = p.stat()
    key = (str(p), st.st_size, st.st_mtime_ns)
    with _LAYOUT_LOCK:
        hit = _LAYOUTS.get(key)
        if hit is not None:
            _LAYOUTS.move_to_end(key)
            return hit

    layout = None
    try:
        from midas_calibrate_v2.io.readers import _ge_frame_layout
    except Exception:                                  # backend absent/renamed
        _ge_frame_layout = None
    if _ge_frame_layout is not None:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            try:
                off, n, nr, nc = _ge_frame_layout(p, _ITEMSIZE)
                layout = GELayout(int(off), int(n), int(nr), int(nc),
                                  "; ".join(str(w.message) for w in caught))
            except ValueError:
                raise
            except Exception:
                layout = None                          # fall through to local rule
    if layout is None:
        layout = _fallback_layout(p, st.st_size)

    with _LAYOUT_LOCK:
        _LAYOUTS[key] = layout
        while len(_LAYOUTS) > _LAYOUT_CACHE_MAX:
            _LAYOUTS.popitem(last=False)
    return layout


def ge_frame_count(path) -> int:
    return ge_layout(path).n_frames


def read_ge_frames(path, start: int = 0, stop: Optional[int] = None) -> np.ndarray:
    """Frames ``[start, stop)`` of a GE file as a ``(k, nrows, ncols)``
    float32 array.  ``stop=None`` reads to the end; the range is clamped to
    the file.  Only the requested bytes are read."""
    lay = ge_layout(path)
    n = lay.n_frames
    lo = max(0, int(start))
    hi = n if stop is None else min(n, int(stop))
    if lo >= hi:
        raise IndexError(f"{Path(str(path)).name}: frame range [{start}, {stop}) "
                         f"is empty for a {n}-frame file")
    count = (hi - lo) * lay.nrows * lay.ncols
    arr = np.fromfile(str(path), dtype="<u2", count=count,
                      offset=lay.offset + lo * lay.frame_bytes)
    if arr.size != count:
        raise ValueError(f"{Path(str(path)).name}: short read — expected {count} "
                         f"pixels, got {arr.size} (file truncated while reading?)")
    return arr.reshape(hi - lo, lay.nrows, lay.ncols).astype(np.float32)


def read_ge_frame(path, frame: int = 0) -> np.ndarray:
    """One 2-D float32 frame.  Out-of-range ``frame`` raises ``IndexError``
    naming the file's real frame count (never silently wraps or clamps)."""
    n = ge_layout(path).n_frames
    f = int(frame)
    if not 0 <= f < n:
        raise IndexError(f"{Path(str(path)).name}: frame {f} out of range "
                         f"(file holds {n})")
    return read_ge_frames(path, f, f + 1)[0]


def mean_ge_frames(path, start: int = 0, stop: Optional[int] = None,
                   chunk: int = 16) -> np.ndarray:
    """Mean of frames ``[start, stop)`` as float64, accumulated ``chunk``
    frames at a time so a whole-file dark (1441 × 16 MB) costs a handful of
    frames of RAM, not the file's size."""
    lay = ge_layout(path)
    lo = max(0, int(start))
    hi = lay.n_frames if stop is None else min(lay.n_frames, int(stop))
    if lo >= hi:
        raise IndexError(f"{Path(str(path)).name}: frame range [{start}, {stop}) "
                         f"is empty for a {lay.n_frames}-frame file")
    acc = np.zeros(lay.shape, dtype=np.float64)
    for a in range(lo, hi, max(1, int(chunk))):
        acc += read_ge_frames(path, a, min(a + chunk, hi)).sum(axis=0, dtype=np.float64)
    return acc / (hi - lo)
