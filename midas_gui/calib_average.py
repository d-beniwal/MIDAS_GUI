"""Average several detector calibrations into one geometry (no Qt).

The standard use is a calibrant (CeO2) measured twice, at ω = 0° and at
ω = 180°. If the calibrant's diffracting volume sits off the rotation axis
along the beam, the 180° turn flips that offset: one exposure is nearer the
detector, the other is further away, and the two fitted ``Lsd`` values bracket
the rotation-axis-to-detector distance. The mean is the distance the
reconstruction or integration of an on-axis sample needs. An offset across the
beam does the same thing to the beam centre. If there is no offset, the two
fits are simply a repeat measurement and averaging them does no harm. This is
MIDAS manual ``ff-hedm/phase-1-geometry.md`` §5f.

Only parameters that describe the *geometry* are averaged. Each parameter
falls into one of four groups (``PARAM_POLICY``):

* **averaged**: Lsd, BC_y, BC_z, ty, tz, with equal weights. The bracketing
  argument only works with equal weights, so the fit sigmas are not used as
  weights.
* **distortion, averaged as a field**: the harmonic terms have the form
  ``a·ρⁿ·cos(kη_T + φ)``. Averaging ``a`` and ``φ`` separately is wrong
  (two equal amplitudes 180° out of phase would average to a non-zero term
  pointing nowhere). The isotropic terms are averaged as they are. Each
  harmonic is averaged as the phasor ``a·e^{iφ}``, and the result is
  converted back to amplitude and phase. The averaged coefficients then give
  exactly the mean of the input distortion factors D(ρ, η).
* **must agree**: wavelength, pixel size, detector size, image transform and
  panel layout. These are settings of the experiment, not fitted values. If
  they differ, the files are not repeat measurements of one geometry, and
  averaging them is refused.
* **taken from the first file**: tx (a calibrant cannot see it, so it is a
  carried seed, not a measurement) and the panel-shift file. A residual
  correction map is dropped, because the per-pixel maps are tied to each fit.
"""
from __future__ import annotations

import cmath
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

#: Geometry parameters averaged arithmetically with equal weight.
AVERAGED_KEYS = ("Lsd", "BC_y", "BC_z", "ty", "tz")

#: Isotropic (fold 0) distortion terms: D is linear in them, so they average directly.
ISO_DISTORTION = ("iso_R2", "iso_R4", "iso_R6")

#: Harmonic (amplitude, phase in degrees) pairs: averaged as phasors.
HARMONIC_DISTORTION = tuple((f"a{k}", f"phi{k}") for k in range(1, 7))

#: Human-readable policy, shown in the dialog and recorded in the output file.
PARAM_POLICY = {
    "averaged": "Lsd, BC_y, BC_z, ty, tz (equal-weight mean)",
    "distortion": ("iso_R2/R4/R6 averaged directly; harmonics a_k/phi_k averaged "
                   "as phasors a·e^(i·phi) (= mean of the distortion fields)"),
    "must_agree": "wavelength, pixel size, detector size, image transform, panel layout",
    "from_first_file": "tx (a powder calibrant cannot see it), panel-shift file",
    "dropped": "residual correction map",
}

_REL_TOL = 1e-6        # relative tolerance for "must agree" floats
_TX_TOL_DEG = 1e-6

#: §5f thresholds for the regime hint.
_REPEAT_LSD_REL = 5e-4     # ≤ 0.05 % Lsd spread: an ordinary repeat
_BC_AGREE_PX = 0.1         # BC agreement well below a pixel
_BC_MOVED_PX = 1.0         # BC moved by a pixel or more


class CalibrationAverageError(ValueError):
    """The calibrations cannot be averaged (settings disagree, too few files)."""


@dataclass
class AveragedCalibration:
    """The result of :func:`average_calibrations`.

    ``fields`` uses the same keys as ``helpers.geometry_fields_from_file``, so
    it can go anywhere a loaded geometry goes. ``rows`` is one entry per
    parameter, for display: ``(name, [value per file], mean, spread, policy)``.
    """
    fields: dict
    rows: list
    warnings: list = field(default_factory=list)
    regime: str = ""
    sources: list = field(default_factory=list)


def _close(a, b, rel=_REL_TOL) -> bool:
    a, b = float(a), float(b)
    return abs(a - b) <= rel * max(abs(a), abs(b), 1e-12)


def _mean(vals) -> float:
    return sum(float(v) for v in vals) / len(vals)


def average_distortion(dists: list) -> dict:
    """Average distortion dicts (v2 names) so that the result's distortion
    factor is the mean of the inputs' factors. Missing coefficients count as 0.
    Only coefficients that are non-zero in at least one input are returned."""
    n = len(dists)
    out = {}
    for k in ISO_DISTORTION:
        vals = [float((d or {}).get(k) or 0.0) for d in dists]
        if any(vals):
            out[k] = sum(vals) / n
    for a_key, p_key in HARMONIC_DISTORTION:
        z = 0j
        any_nonzero = False
        for d in dists:
            a = float((d or {}).get(a_key) or 0.0)
            phi = float((d or {}).get(p_key) or 0.0)
            if a != 0.0:
                any_nonzero = True
            z += a * cmath.exp(1j * math.radians(phi))
        if not any_nonzero:
            continue
        z /= n
        out[a_key] = abs(z)
        out[p_key] = math.degrees(cmath.phase(z)) if abs(z) > 0 else 0.0
    return out


def _require_same(name: str, vals: list, labels: list, *, exact=False) -> None:
    ref = vals[0]
    for v, lab in zip(vals[1:], labels[1:]):
        same = (v == ref) if exact else _close(v, ref)
        if not same:
            raise CalibrationAverageError(
                f"{name} differs between files ({labels[0]}: {ref}, {lab}: {v}). "
                f"Averaging is only meaningful for repeat calibrations of one "
                f"detector setup.")


def _norm_layout(pl) -> Optional[dict]:
    if not pl:
        return None
    return {k: pl.get(k) for k in ("n_y", "n_z", "sy", "sz", "gap_y", "gap_z")}


def _regime_hint(geoms: list) -> str:
    """The §5f regime reading of the Lsd and BC spread. This is a hint only:
    the full test also needs ring radii scaling uniformly and a second pair
    that reproduces the split, and the GUI cannot check either from the files."""
    lsd = [g["Lsd"] for g in geoms]
    rel = (max(lsd) - min(lsd)) / _mean(lsd)
    bc_spread = max(math.hypot(a["BC_y"] - b["BC_y"], a["BC_z"] - b["BC_z"])
                    for a in geoms for b in geoms)
    lsd_txt = f"Lsd spread {rel * 100:.3f} %, BC spread {bc_spread:.3f} px"
    if rel <= _REPEAT_LSD_REL and bc_spread < _BC_MOVED_PX:
        return (f"{lsd_txt}: small, so this looks like a repeat measurement "
                f"(manual §5f, regime 1). The spread shows reproducibility, and "
                f"averaging does no harm.")
    if bc_spread <= _BC_AGREE_PX:
        return (f"{lsd_txt}: Lsd split with BC fixed. This is the sign of a "
                f"calibrant displaced along the beam (manual §5f, regime 2). The "
                f"mean is the rotation-axis distance, so averaging is required. "
                f"To confirm, check that the ring radii scale by one ratio across "
                f"all rings.")
    if bc_spread >= _BC_MOVED_PX:
        return (f"{lsd_txt}: the beam centre moved by a pixel or more. That points "
                f"to a displacement across the beam, a moved stage, or a poor fit. "
                f"Check both fits before trusting the mean.")
    return (f"{lsd_txt}: between the repeat and displacement cases. Check both "
            f"fits before trusting the mean.")


def average_calibrations(geoms: list, labels: Optional[list] = None) -> AveragedCalibration:
    """Average geometry dicts from ``helpers.geometry_fields_from_file``.

    ``labels`` names each input in messages (default ``#1``, ``#2``, …).
    Raises :class:`CalibrationAverageError` when fewer than two geometries are
    given or when an experiment setting differs between them.
    """
    if len(geoms) < 2:
        raise CalibrationAverageError("Select at least two calibration files to average.")
    labels = list(labels or [f"#{i + 1}" for i in range(len(geoms))])
    warnings: list = []

    _require_same("Wavelength", [g["wavelength_A"] for g in geoms], labels)
    _require_same("Pixel size Y", [g["pxY"] for g in geoms], labels)
    _require_same("Pixel size Z", [g.get("pxZ") or g["pxY"] for g in geoms], labels)
    _require_same("NrPixelsY", [int(g["NrPixelsY"]) for g in geoms], labels, exact=True)
    _require_same("NrPixelsZ", [int(g["NrPixelsZ"]) for g in geoms], labels, exact=True)
    _require_same("Panel layout", [_norm_layout(g.get("panel_layout")) for g in geoms],
                  labels, exact=True)

    # Image transform: a file that records none (backend calibration.json,
    # .poni) says nothing either way, so compare only the files that do.
    recorded = [(lab, list(g.get("im_trans") or [])) for g, lab in zip(geoms, labels)
                if g.get("im_trans_in_file", True)]
    im_trans, im_trans_known = [], False
    if recorded:
        im_trans_known = True
        im_trans = recorded[0][1]
        for lab, codes in recorded[1:]:
            if codes != im_trans:
                raise CalibrationAverageError(
                    f"Image transform (ImTransOpt) differs between files "
                    f"({recorded[0][0]}: {im_trans}, {lab}: {codes}). The geometries "
                    f"were fitted in different image frames, so they cannot be "
                    f"averaged.")
        if len(recorded) < len(geoms):
            warnings.append(
                "Some files record no image transform. The transform "
                f"{im_trans or 'none'} from the files that do was used for all of them.")

    tx_vals = [float(g.get("tx") or 0.0) for g in geoms]
    if any(abs(t - tx_vals[0]) > _TX_TOL_DEG for t in tx_vals[1:]):
        warnings.append(
            f"tx differs between files ({', '.join(f'{t:.4f}°' for t in tx_vals)}). "
            f"A powder calibrant cannot see tx, so it was not averaged: "
            f"{labels[0]}'s value is kept.")

    ps = [g.get("panel_shifts_path") for g in geoms]
    if any(ps) and len({p for p in ps if p}) > 1:
        warnings.append(
            f"The files point to different panel-shift files. {labels[0]}'s "
            f"({Path(ps[0]).name if ps[0] else 'none'}) is kept, and the shifts "
            f"are not averaged.")

    rows = []
    out = dict(geoms[0])          # carries the must-agree keys from file 1
    for k in AVERAGED_KEYS:
        vals = [float(g.get(k) or 0.0) for g in geoms]
        out[k] = _mean(vals)
        rows.append((k, vals, out[k], max(vals) - min(vals), "averaged"))
    out["tx"] = tx_vals[0]
    rows.append(("tx", tx_vals, tx_vals[0], max(tx_vals) - min(tx_vals),
                 "first file"))

    dists = [dict(g.get("distortion") or {}) for g in geoms]
    out["distortion"] = average_distortion(dists)
    dist_names = [k for k in ISO_DISTORTION] + [x for pair in HARMONIC_DISTORTION for x in pair]
    for k in dist_names:
        vals = [float(d.get(k) or 0.0) for d in dists]
        if not any(vals) and k not in out["distortion"]:
            continue
        mean_v = float(out["distortion"].get(k, 0.0))
        policy = "averaged" if k in ISO_DISTORTION else "phasor mean"
        if k.startswith("phi"):
            # Phases wrap: 170° and -170° are 20° apart, not 340°.
            spread = max(abs((a - b + 180.0) % 360.0 - 180.0) for a in vals for b in vals)
        else:
            spread = max(vals) - min(vals)
        rows.append((k, vals, mean_v, spread, policy))
    for k, label in (("wavelength_A", "λ (Å)"), ("pxY", "pxY (µm)")):
        rows.append((label, [float(g[k]) for g in geoms], float(geoms[0][k]), 0.0,
                     "must agree"))

    out["im_trans"] = list(im_trans)
    out["im_trans_in_file"] = im_trans_known
    out["panel_shifts_path"] = ps[0]
    if any(g.get("residual_corr_bin_path") for g in geoms):
        warnings.append("Residual correction maps are not averaged and were dropped.")
    out["residual_corr_bin_path"] = None

    bc = [(g["BC_y"], g["BC_z"]) for g in geoms]
    rho = [math.hypot(max(y, int(g["NrPixelsY"]) - 1 - y), max(z, int(g["NrPixelsZ"]) - 1 - z))
           for g, (y, z) in zip(geoms, bc)]
    if any(dists) and (max(rho) - min(rho)) / _mean(rho) > 1e-3:
        warnings.append(
            "The beam centres differ enough that the distortion normalisation "
            "radius ρ_d changes by more than 0.1 % between files, so the averaged "
            "distortion is approximate.")

    return AveragedCalibration(fields=out, rows=rows, warnings=warnings,
                               regime=_regime_hint(geoms), sources=list(labels))


def average_calibration_files(paths: list) -> AveragedCalibration:
    """Read each path with ``helpers.geometry_fields_from_file`` and average them."""
    from midas_gui.helpers import geometry_fields_from_file
    geoms, labels = [], []
    for p in paths:
        try:
            geoms.append(geometry_fields_from_file(str(p)))
        except Exception as e:
            raise CalibrationAverageError(f"Could not read {Path(p).name}: {e}") from e
        labels.append(Path(p).name)
    res = average_calibrations(geoms, labels)
    res.sources = [str(Path(p)) for p in paths]
    return res


def result_namespace(avg: AveragedCalibration, *, calibrant: str = "CeO2",
                     d_list: Optional[list] = None):
    """A calibration-result object that the shared savers and spec builders accept.

    It has the same attributes as ``helpers.result_ns_from_geometry_file``.
    It also carries ``averaged_from`` and ``averaging_policy``, which a saved
    ``.json`` keeps as a record of where the geometry came from.
    """
    from types import SimpleNamespace
    f = avg.fields
    ns = SimpleNamespace(
        NrPixelsY=int(f["NrPixelsY"]), NrPixelsZ=int(f["NrPixelsZ"]),
        pxY=float(f["pxY"]), pxZ=float(f.get("pxZ") or f["pxY"]),
        Lsd=float(f["Lsd"]), BC_y=float(f["BC_y"]), BC_z=float(f["BC_z"]),
        tx=float(f["tx"]), ty=float(f["ty"]), tz=float(f["tz"]),
        wavelength_A=float(f["wavelength_A"]), distortion=dict(f["distortion"]),
        im_trans=list(f.get("im_trans") or []),
        residual_corr_bin_path=None,
        panel_layout=f.get("panel_layout"), panel_shifts_path=f.get("panel_shifts_path"),
        post_residual_strain_uE=None,
        averaged_from=list(avg.sources),
        averaging_policy=dict(PARAM_POLICY),
    )
    ns._calibrant_name = calibrant
    if d_list:
        ns._d_list = list(d_list)
    return ns


def save_averaged(avg: AveragedCalibration, path, *, calibrant: str = "CeO2") -> list:
    """Write the averaged geometry to ``path`` and return every file written.

    The format follows the extension: ``.json`` writes a calibration JSON
    (the same keys the Calibrate tab's Save .json writes, plus
    ``averaged_from`` and ``averaging_policy``). Anything else writes a
    standalone MIDAS paramstest. Both formats load back through
    ``helpers.geometry_fields_from_file``.

    If the inputs used a panel-shift file, it is copied next to the output as
    ``<stem>_panelshifts.txt`` and the output points to the copy, so the saved
    file still works if the originals move.
    """
    import json
    import shutil
    from midas_gui.constants import MATERIALS, is_dspacing_calibrant
    out = Path(path)
    d_list = None
    if is_dspacing_calibrant(calibrant):
        d_list = sorted(MATERIALS.get(calibrant, {}).get("d_list", []), reverse=True)
    ns = result_namespace(avg, calibrant=calibrant, d_list=d_list)
    written = []

    ps_src = ns.panel_shifts_path
    if ps_src and Path(ps_src).is_file():
        ps_dst = out.with_name(out.stem + "_panelshifts.txt")
        if Path(ps_src).resolve() != ps_dst.resolve():
            shutil.copyfile(ps_src, ps_dst)
        ns.panel_shifts_path = str(ps_dst)
        written.append(str(ps_dst))

    if out.suffix.lower() == ".json":
        d = {k: v for k, v in vars(ns).items() if not k.startswith("_")}
        d["calibrant"] = calibrant
        out.write_text(json.dumps(d, indent=2, default=str))
    else:
        from midas_gui.helpers import write_standalone_paramstest
        extra = {}
        pl = ns.panel_layout
        if pl:
            def _gaps(g, n):
                vals = g if isinstance(g, (list, tuple)) else [int(g or 0)] * max(int(n) - 1, 0)
                return " ".join(str(int(v)) for v in vals)
            extra.update({
                "NPanelsY": int(pl["n_y"]), "NPanelsZ": int(pl["n_z"]),
                "PanelSizeY": int(pl["sy"]), "PanelSizeZ": int(pl["sz"]),
                "PanelGapsY": _gaps(pl.get("gap_y", 0), pl["n_y"]),
                "PanelGapsZ": _gaps(pl.get("gap_z", 0), pl["n_z"]),
            })
        if ns.panel_shifts_path:
            extra["PanelShiftsFile"] = ns.panel_shifts_path
        write_standalone_paramstest(ns, out, extra=extra)
        with open(out, "a") as fh:
            fh.write("# Averaged from:\n")
            for src in avg.sources:
                fh.write(f"#   {src}\n")
    written.insert(0, str(out))
    return written
