"""Raw-frame sources for Solve Cell: one interface over HDF5 datasets and TIFF stacks.

Every Solve Cell reader of raw frames (headless ingest, ``sx_bridge.load_panel_stack`` for steps 6-7,
the cached-view builders in ``viz_products``, the reciprocal-volume worker) used to open the data
with ``h5py`` directly, so only HDF5 detectors (3-ID-C Eiger) could be analysed. They now call
:func:`open_frames`, which returns an object with the part of the ``h5py.Dataset`` interface they
use: ``shape``, ``ndim``, ``dtype``, ``[i]`` / ``[a:b]`` slicing along frames, ``close()`` and use
as a context manager.

* HDF5 (``.h5 .hdf5 .hdf .nxs``): the dataset itself, unchanged behaviour.
* TIFF stack (one frame per file, e.g. 16-BM-D Pilatus, ``Ruby_exp10_00001.tif`` ...): ``path`` is
  ANY file of the series (normally the first). The series is every file in that folder with the
  same stem and extension and an integer frame number, sorted by number; the numbers must be
  contiguous (a gap would silently shift omega, so it is refused). ``dataset`` is ignored (the
  project records ``"tiff_stack"`` there).

Signed integer TIFFs (Pilatus int32) mark detector gaps and dead pixels with negative values.
They are returned as ``uint32`` with every negative pixel set to the Solve Cell sentinel
(``4294967295``, the value a uint32 MIDAS zip stores for the same pixels), so ingest zeroes and
masks them exactly as it does for Eiger data.
"""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import List, Optional

import numpy as np

SENTINEL_U32 = np.uint32(4294967295)
H5_SUFFIXES = (".h5", ".hdf5", ".hdf", ".nxs", ".nx5")
TIFF_SUFFIXES = (".tif", ".tiff")
TIFF_DATASET = "tiff_stack"
_NUM_RE = re.compile(r"^(?P<stem>.*?)(?P<num>\d+)$")


def is_tiff_path(path) -> bool:
    return Path(str(path)).suffix.lower() in TIFF_SUFFIXES


def tiff_series(path) -> List[Path]:
    """The ordered files of the TIFF series ``path`` belongs to (see module docstring)."""
    p = Path(str(path)).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"no such TIFF file {p}")
    m = _NUM_RE.match(p.stem)
    if not m:
        raise ValueError(f"{p.name}: no frame number at the end of the file name")
    stem, ext = m.group("stem"), p.suffix
    pat = re.compile(re.escape(stem) + r"(\d+)" + re.escape(ext) + r"$", re.IGNORECASE)
    found = []
    for q in p.parent.iterdir():
        if q.name.startswith("._"):          # macOS AppleDouble side files
            continue
        mm = pat.match(q.name)
        if mm:
            found.append((int(mm.group(1)), q))
    found.sort()
    nums = [n for n, _ in found]
    if nums != list(range(nums[0], nums[0] + len(nums))):
        missing = sorted(set(range(nums[0], nums[-1] + 1)) - set(nums))[:10]
        raise ValueError(f"TIFF series {stem}*{ext} in {p.parent} is not contiguous "
                         f"(missing e.g. {missing}); a gap would shift omega")
    return [q for _, q in found]


class TiffStack:
    """A TIFF series addressed like a 3-D ``(n_frames, rows, cols)`` dataset."""

    def __init__(self, path, *, n_threads: int = 8):
        self.files = tiff_series(path)
        self.path = str(self.files[0])
        self.n_threads = max(1, int(n_threads))
        first = self._read_raw(self.files[0])
        self._raw_dtype = first.dtype
        self.dtype = np.dtype(np.uint32) if np.issubdtype(first.dtype, np.signedinteger) else first.dtype
        self.shape = (len(self.files),) + tuple(first.shape)
        self.ndim = 3

    @staticmethod
    def _read_raw(f: Path) -> np.ndarray:
        import tifffile
        a = np.asarray(tifffile.imread(str(f)))
        if a.ndim != 2:
            raise ValueError(f"{f.name}: expected one 2-D frame per file, got shape {a.shape}")
        return a

    def _read(self, f: Path) -> np.ndarray:
        a = self._read_raw(f)
        if np.issubdtype(a.dtype, np.signedinteger):
            neg = a < 0
            a = a.astype(np.uint32)
            a[neg] = SENTINEL_U32
        return a

    def _read_many(self, idx: np.ndarray) -> np.ndarray:
        out = np.empty((len(idx),) + self.shape[1:], dtype=self.dtype)
        if not len(idx):
            return out

        def one(k):
            out[k] = self._read(self.files[int(idx[k])])
        if self.n_threads == 1 or len(idx) < 4:
            for k in range(len(idx)):
                one(k)
        else:                                  # network volumes: overlap the per-file latency
            with ThreadPoolExecutor(self.n_threads) as ex:
                list(ex.map(one, range(len(idx))))
        return out

    def __len__(self):
        return self.shape[0]

    def __getitem__(self, key):
        if isinstance(key, tuple):
            first, rest = key[0], key[1:]
            return self[first][(slice(None),) + rest] if not isinstance(first, (int, np.integer)) \
                else self[first][rest]
        if isinstance(key, (int, np.integer)):
            i = int(key)
            if i < 0:
                i += self.shape[0]
            if not 0 <= i < self.shape[0]:
                raise IndexError(f"frame {key} out of range for {self.shape[0]} frames")
            return self._read(self.files[i])
        if isinstance(key, slice):
            return self._read_many(np.arange(self.shape[0])[key])
        idx = np.asarray(key)
        if idx.dtype == bool:
            idx = np.flatnonzero(idx)
        return self._read_many(idx.astype(int))

    def __array__(self, dtype=None):
        a = self[:]
        return a if dtype is None else a.astype(dtype)

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class H5Frames:
    """An open HDF5 dataset that closes its file (the dataset object itself is returned by attribute
    access, so readers keep h5py semantics)."""

    def __init__(self, path, dataset: str):
        import h5py
        try:
            import hdf5plugin  # noqa: F401  (registers compression filters)
        except Exception:     # pragma: no cover
            pass
        self.path = str(path)
        self._f = h5py.File(str(path), "r")
        key = (dataset or "").split()[0]
        if key not in self._f:
            self._f.close()
            raise KeyError(f"dataset {key!r} not found in {path}")
        self._d = self._f[key]
        self.shape, self.ndim, self.dtype = tuple(self._d.shape), self._d.ndim, self._d.dtype

    def __len__(self):
        return self.shape[0]

    def __getitem__(self, key):
        return self._d[key]

    def close(self):
        try:
            self._f.close()
        except Exception:     # pragma: no cover
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def open_frames(path, dataset: Optional[str] = None, **kw):
    """``TiffStack`` for a TIFF file of a series, else the HDF5 ``dataset`` of ``path``."""
    if is_tiff_path(path):
        return TiffStack(path, **kw)
    return H5Frames(path, dataset or "entry/data/data")


def frames_shape(path, dataset: Optional[str] = None) -> tuple:
    with open_frames(path, dataset) as src:
        return tuple(src.shape)
