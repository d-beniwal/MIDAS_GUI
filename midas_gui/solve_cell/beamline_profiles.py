"""Beamline profiles for Solve Cell: how a beamline's raw data become Solve Cell panels.

Solve Cell's stages are detector-agnostic; what differs between beamlines is the INGEST contract:
file format, where omega comes from, how many detector panels there are, and which corrections /
alignment steps make sense. A profile captures that, so one beamline's requirements do not leak into
another's. ``expand_spec(spec)`` turns a beamline-level spec (``"beamline": NAME``) into the generic
headless spec of :mod:`midas_gui.solve_cell.headless`; a spec without ``beamline`` (or with
``"S3IDC"``) is passed through unchanged, so existing 3-ID-C scripts behave exactly as before.

Profiles
--------
``S3IDC`` (APS 3-ID-C, tiled small Eigers, DAC):
    HDF5 per panel (``entry/data/data``), omega = readback (``entry/instrument/sample_stage/omega``)
    fitted against ``NDArrayUniqueId``; several panels pooled, omega offsets between acquisition runs
    inferred from frame timestamps (``align.group_by = "run"``); diamond-anvil material filter. This
    is the generic headless spec as it already was -- nothing is added.

``16-BM-D`` (APS HPCAT 16-BM-D, Pilatus3 X CdTe 1M, one detector):
    One TIFF per frame (int32; negative = gap/dead -> sentinel, see ``frame_source``), images
    pre-rotated on disk so the calibration is used with ImTransOpt 0. Omega is NOT in the files:
    the scan log ``<stem>P1.txt`` next to the frames gives Start / End / Images / exposure / Det. Y,
    and frame i covers [Start + i*step, Start + (i+1)*step] with step = (End - Start)/Images, so its
    omega is the frame CENTRE, Start + (i + 1/2) * step (continuous rotation). One detector, one scan:
    no run alignment. A 3200-frame scan of a 1 Mpx detector is ~13 GB as uint32 and ingest makes
    several full-stack copies, so the scan is cut into contiguous omega SEGMENTS (default 400 frames
    = 40 deg at 0.1 deg) that Solve Cell pools like panels; every segment uses the same calibration
    and file series, and steps 6-7 integrate each segment as its own midas-sx run (merged with a
    per-run scale). Material filter off by default (no diamond anvils).

    Beamline-level spec::

        {"beamline": "16-BM-D", "project_path": ..., "overwrite": true, "output_dir": ...,
         "calibration": "Parameters.txt",            # MIDAS parameter file (tx, Wedge honoured)
         "scan": {"first_file": ".../Ruby_exp10_00001.tif",
                  "log": null,                        # default: the *_P1.txt log of this series
                  "omega": null,                      # {"start": -160, "end": 160} overrides the log
                  "segment_frames": 400,
                  "frame_range": null},               # [lo, hi) file frames, default all
         "mask": {...}, "blobs": {...}, "index": {...}, ...}   # passed through unchanged
"""
from __future__ import annotations

import copy
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

from . import frame_source as FS

DEFAULT_PROFILE = "S3IDC"

PROFILES = {
    "S3IDC": {
        "label": "APS 3-ID-C (tiled Eiger, HDF5, DAC)",
        "data_format": "hdf5",
        "omega_source": "hdf5 readback fitted vs NDArrayUniqueId",
        "multi_panel": True,
        "defaults": {},                    # generic headless defaults == the 3-ID-C behaviour
    },
    "16-BM-D": {
        "label": "APS 16-BM-D HPCAT (Pilatus 1M, TIFF per frame)",
        "data_format": "tiff_stack",
        "omega_source": "scan log <stem>P1.txt (Start, End, Images); frame centre",
        "multi_panel": False,
        "segment_frames": 400,
        "defaults": {
            "align": {"enabled": False, "group_by": "none"},
            "material_filter": {"enabled": False},
            "instrument": {"apply_tx": True, "wedge_deg": None},
            "mask": {"low_count_threshold": 0.0, "grow": 2},
        },
    },
}

_LOG_ROW = re.compile(
    r"^(?P<ts>\d{2} \w{3} \d{4} \d{2}:\d{2}:\d{2})\s+(?P<file>\S+)\s+(?P<cenx>\S+)\s+(?P<ceny>\S+)\s+"
    r"(?P<samz>\S+)\s+(?P<dety>\S+)\s+(?P<start>\S+)\s+(?P<end>\S+)\s+(?P<images>\d+)\s+(?P<exp>\S+)"
    r"(?:\s+(?P<cps>\S+))?\s*$")


def profile_names() -> list:
    return list(PROFILES)


def get_profile(name: Optional[str]) -> dict:
    key = name or DEFAULT_PROFILE
    if key not in PROFILES:
        raise ValueError(f"unknown Solve Cell beamline profile {name!r} (one of {list(PROFILES)})")
    return PROFILES[key]


def profile_from_settings() -> str:
    """The Solve Cell beamline of the active midas-gui settings profile (``solve_cell.beamline``),
    else the default. Used only as a GUI default -- headless specs name their beamline explicitly."""
    try:
        from midas_gui import settings
        name = (settings.load_config().get("solve_cell") or {}).get("beamline")
    except Exception:
        name = None
    return name if name in PROFILES else DEFAULT_PROFILE


# ── 16-BM-D ──────────────────────────────────────────────────────────────────
def parse_16bmd_log(path) -> dict:
    """First data row of a 16-BM-D scan log (``*_P1.txt``)."""
    for line in Path(path).read_text(errors="replace").splitlines():
        m = _LOG_ROW.match(line.strip())
        if m:
            d = m.groupdict()
            ts = datetime.strptime(d["ts"], "%d %b %Y %H:%M:%S")
            return {"log": str(path), "timestamp": d["ts"], "t_unix": ts.timestamp(), "file": d["file"],
                    "cen_x_mm": float(d["cenx"]), "cen_y_mm": float(d["ceny"]), "sam_z_mm": float(d["samz"]),
                    "det_y_mm": float(d["dety"]), "omega_start": float(d["start"]),
                    "omega_end": float(d["end"]), "images": int(d["images"]), "exposure_s": float(d["exp"])}
    raise ValueError(f"{path}: no scan row found")


def find_16bmd_log(first_file) -> Optional[Path]:
    """The ``*_P1.txt`` log whose file-name stem matches the series of ``first_file`` (the log
    writes the stem with 3 digits, the files may have 5); a lone log in the folder otherwise."""
    p = Path(first_file)
    stem = FS._NUM_RE.match(p.stem).group("stem")
    logs = [q for q in p.parent.glob("*P1.txt") if not q.name.startswith("._")]
    for q in logs:
        try:
            row = parse_16bmd_log(q)
        except ValueError:
            continue
        m = FS._NUM_RE.match(Path(row["file"]).stem)
        if m and m.group("stem") == stem:
            return q
    for q in logs:                         # macro-suffixed stems (LaB6_P1_C1_D1s_ vs log LaB6_P1.txt)
        base = q.name[:-len("P1.txt")].rstrip("_")
        if base and stem.startswith(base):
            return q
    return logs[0] if len(logs) == 1 else None


def segments(lo: int, hi: int, size: int) -> list:
    size = max(int(size), 1)
    out, a = [], lo
    while a < hi:
        b = min(a + size, hi)
        if hi - b < max(size // 2, 1):     # fold a tail shorter than half a segment into this one
            b = hi
        out.append((a, b))
        a = b
    return out


def expand_16bmd(spec: dict) -> dict:
    prof = PROFILES["16-BM-D"]
    s = copy.deepcopy(spec)
    scan = s.pop("scan", None) or {}
    first = scan.get("first_file") or s.get("data_path")
    if not first:
        raise ValueError("16-BM-D spec needs scan.first_file (any TIFF of the series)")
    calib = s.pop("calibration", None) or scan.get("calibration")
    if not calib:
        raise ValueError("16-BM-D spec needs 'calibration' (MIDAS parameter file)")
    files = FS.tiff_series(first)
    n = len(files)
    log_path = scan.get("log") or find_16bmd_log(files[0])
    log = parse_16bmd_log(log_path) if log_path else None
    om = dict(scan.get("omega") or {})
    start = om.get("start", log["omega_start"] if log else None)
    end = om.get("end", log["omega_end"] if log else None)
    n_scan = int(om.get("images", log["images"] if log else n))
    if start is None or end is None:
        raise ValueError("16-BM-D: omega start/end not given and no scan log found")
    warnings = []
    if n_scan != n:
        warnings.append(f"scan log says {n_scan} images, the folder has {n} frames of this series; "
                        f"omega step uses the log's count")
    step = (float(end) - float(start)) / n_scan
    fr = scan.get("frame_range")
    lo, hi = (0, n) if not fr else (max(int(fr[0]), 0), min(int(fr[1]), n))
    seg = segments(lo, hi, int(scan.get("segment_frames", prof["segment_frames"])))
    panels = []
    for k, (a, b) in enumerate(seg):
        panels.append({"panel_id": k + 1, "data_path": str(files[0]), "dataset": FS.TIFF_DATASET,
                       "frame_range": [a, b], "calibration": str(calib),
                       "omega": {"mode": "nominal", "step": step, "first_idx": a,
                                 "start": float(start) + (a + 0.5) * step,
                                 "end": float(start) + (b - 1 + 0.5) * step}})
    for key, val in prof["defaults"].items():
        if isinstance(val, dict):
            s[key] = {**val, **(s.get(key) or {})}
        else:
            s.setdefault(key, val)
    for k in ("data_path", "dataset", "frame_range", "omega"):
        s.pop(k, None)
    s["panels"] = panels
    s["beamline"] = "16-BM-D"
    s["beamline_info"] = {
        "profile": "16-BM-D", "label": prof["label"], "series_first": str(files[0]),
        "series_last": str(files[-1]), "n_frames_series": n, "scan_log": log,
        "omega_start": float(start), "omega_end": float(end), "omega_step": step,
        "omega_convention": "frame centre: Start + (i + 1/2) * step",
        "segments": [list(x) for x in seg], "warnings": warnings}
    return s


def expand_spec(spec: dict) -> dict:
    """Generic headless spec for ``spec`` (see module docstring)."""
    name = spec.get("beamline")
    if not name or name == "S3IDC":
        return spec
    get_profile(name)
    if name == "16-BM-D":
        return expand_16bmd(spec)
    raise ValueError(f"profile {name!r} has no spec expansion")   # pragma: no cover
