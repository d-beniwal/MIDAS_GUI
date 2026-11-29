"""Preserve calibration uncertainty before the backend's summary drops it.

The pinned calibrate-v2 0.24 API returns sigma but discards its LaplaceResult
and final fitted observations. The scoped adapter below observes the ORIGINAL
calls, never runs a second fit or covariance calculation, and restores the
backend functions in finally. GUI calibrations run in separate OS processes;
the lock and thread check also protect callers using this adapter in-process.
Remove the adapter when the backend exposes these objects in its public result.

Snapshots contain detached CPU numpy arrays, scalars and dictionaries only, so
they survive the calibration subprocess and can be saved as native HDF5 data.
"""
from __future__ import annotations

from contextlib import contextmanager
from functools import wraps
from importlib import import_module
from importlib.metadata import PackageNotFoundError, version
import threading

import numpy as np


_CAPTURE_LOCK = threading.RLock()


def parameter_unit(name):
    if name in {"Lsd", "pxY", "pxZ", "RhoD", "panel_delta_lsd"}:
        return "um"
    if name in {"BC_y", "BC_z", "panel_delta_yz", "panel_ring_delta_r", "delta_r_k"}:
        return "px"
    if name in {"tx", "ty", "tz", "panel_delta_theta"} or name.startswith("phi"):
        return "deg"
    if name == "Wavelength":
        return "angstrom"
    if name.startswith("iso_R") or name in {f"a{i}" for i in range(1, 7)} or name == "panel_delta_p2":
        return "dimensionless"
    return "unknown"


def _array(value):
    if hasattr(value, "detach"):
        value = value.detach().cpu().numpy()
    return np.asarray(value).copy()


def _versions():
    out = {}
    for package in ("midas-calibrate-v2", "midas-peakfit"):
        try:
            out[package] = version(package)
        except PackageNotFoundError:
            out[package] = "unknown"
    return out


def _laplace_snapshot(lap, spec, options):
    names = list(lap.refined_names)
    sizes = list(lap.refined_sizes)
    flat_names, units = [], []
    parameters = {}
    for name, prm in spec.parameters.items():
        value = lap.map_unpacked.get(name, prm.init)
        parameters[name] = {
            "value": _array(value), "refined": bool(prm.refined),
            "shape": np.asarray(getattr(prm, "shape", ()), dtype=np.int64),
            "unit": parameter_unit(name),
        }
        if prm.bounds is not None:
            parameters[name]["bounds"] = _array(prm.bounds)
    for name, size in zip(names, sizes):
        flat_names.extend([name] if size == 1 else [f"{name}[{i}]" for i in range(size)])
        units.extend([parameter_unit(name)] * size)
    return {
        "method": "laplace", "covariance_coordinates": "physical",
        "covariance": _array(lap.cov),
        "sigma_per_dim": _array(lap.sigma_per_dim),
        "parameter_values": _array(lap.map_refined),
        "parameter_names": np.asarray(flat_names, dtype=str),
        "parameter_units": np.asarray(units, dtype=str),
        "refined_names": np.asarray(names, dtype=str),
        "refined_offsets": np.asarray(lap.refined_offsets, dtype=np.int64),
        "refined_sizes": np.asarray(sizes, dtype=np.int64),
        "parameters": parameters,
        "options": {"ridge": options.get("ridge", 1e-9),
                    "fallback_span": options.get("fallback_span", 1.0)},
    }


class _OneShotCapture:
    def __init__(self):
        self.calculations = {}
        self.errors = {}
        self.fit = None
        self.panel_layout = None

    def error(self, exc):
        message = f"{type(exc).__name__}: {exc}"
        self.errors[f"error_{len(self.errors) + 1:04d}"] = message
        print(f"[calib] WARNING: uncertainty archive is incomplete: {message}", flush=True)

    def keep_laplace(self, lap, spec, options):
        snap = _laplace_snapshot(lap, spec, options)
        self.calculations[f"laplace_{len(self.calculations) + 1:04d}"] = snap
        # Save the actual E-step observations as well, allowing later work on
        # the uncertainty without needing the original image or peak search.
        fit = self.fit
        fd = getattr(fit, "fits_final", None)
        if fd is not None and fit.spec is spec:
            snap["observations"] = {
                name: _array(getattr(fd, name))
                for name in ("Y_pix", "Z_pix", "ring_idx", "ring_two_theta_deg",
                             "rho_d", "weights", "snr", "snr_baseline", "panel_idx",
                             "ring_d_spacing_A", "phase_idx")
                if getattr(fd, name, None) is not None
            }
            snap["observations"]["phase_names"] = np.asarray(
                getattr(fd, "phase_names", ()), dtype=str)
            # One inexpensive residual evaluation, NOT another E-step/fit or
            # Hessian. Match auto.py's noise-scale formula exactly, including
            # its parameter-BLOCK count and dof floor; don't silently fix it.
            from midas_calibrate_v2.loss.pseudo_strain import pseudo_strain_residual
            r = pseudo_strain_residual(
                fd.Y_pix, fd.Z_pix, fd.ring_two_theta_deg, lap.map_unpacked,
                rho_d=fd.rho_d, weights=fd.weights,
                panel_layout=self.panel_layout, panel_idx=fd.panel_idx,
                ring_idx=fd.ring_idx)
            residuals = _array(r)
            n_blocks = max(sum(bool(p.refined) for p in spec.parameters.values()), 1)
            dof = max(int(residuals.size) - n_blocks, 1)
            rss = float((r * r).sum().detach())
            snap["weighted_residuals"] = residuals
            snap["metrics"] = {
                "n_observations": int(residuals.size),
                "backend_n_parameters": n_blocks,
                "n_free_dimensions": int(sum(lap.refined_sizes)),
                "backend_dof": dof,
                "weighted_residual_sum_squares": rss,
                "residual_variance": rss / dof,
                "noise_scale_source": "empirical weighted pseudo-strain residuals",
            }


@contextmanager
def capture_one_shot_uncertainty():
    """Observe calibrate()'s existing Laplace call without changing its result.

    Only the compatibility shim used by auto.calibrate is wrapped. Other
    pipelines are not made to calculate uncertainties by this adapter.
    """
    capture = _OneShotCapture()
    with _CAPTURE_LOCK:
        single = import_module("midas_calibrate_v2.pipelines.single")
        inference = import_module("midas_calibrate_v2.inference.laplace")
        original_fit = single.autocalibrate
        original_laplace = inference.laplace_at_map
        owner = threading.get_ident()

        @wraps(original_fit)
        def fit(*args, **kwargs):
            result = original_fit(*args, **kwargs)
            if threading.get_ident() == owner:
                capture.fit = result
                capture.panel_layout = kwargs.get("panel_layout")
            return result

        @wraps(original_laplace)
        def laplace(spec, nll_fn, map_unpacked, **kwargs):
            try:
                result = original_laplace(spec, nll_fn, map_unpacked, **kwargs)
            except Exception as exc:
                if threading.get_ident() == owner:
                    capture.error(exc)
                raise  # let the backend apply its normal failure handling
            if threading.get_ident() == owner:
                try:
                    capture.keep_laplace(result, spec, kwargs)
                except Exception as exc:
                    capture.error(exc)
            return result

        single.autocalibrate = fit
        inference.laplace_at_map = laplace
        try:
            yield capture
        finally:
            single.autocalibrate = original_fit
            inference.laplace_at_map = original_laplace


def uncertainty_snapshot(result, pipeline="", capture=None):
    """Archivable data, with explicit missing/partial status for other routes.

    Preserve reported flags verbatim; availability does not certify numerical
    validity. In particular, don't turn an undetermined sigma=0 into precision.
    """
    stored = getattr(result, "_uncertainty", None)
    out = dict(stored) if isinstance(stored, dict) else {}
    out.setdefault("schema_version", 1)
    out.setdefault("pipeline", pipeline)
    out.setdefault("scope", "conditional statistical fit uncertainty")
    out.setdefault("coverage_factor", 1.0)
    if "backend_versions" not in out:
        out["backend_versions"] = _versions()
    for name in ("sigma", "sigma_vector", "sigma_alt"):
        out.setdefault(name, {})
        value = getattr(result, name, None)
        if value is not None:
            out[name] = {k: _array(v) for k, v in value.items()}
    for name in ("unconstrained", "undetermined", "at_bounds", "sigma_gauge_dependent"):
        value = getattr(result, name, None)
        if value is not None:
            out.setdefault("flags", {})[name] = np.asarray(value, dtype=str)
    for name in ("sigma_gauge", "sigma_alt_gauge"):
        if getattr(result, name, None):
            out[name] = getattr(result, name)
    diagnostics = getattr(result, "diagnostics", None)
    if diagnostics and "diagnostics" not in out:
        out["diagnostics"] = {}
        for i, diagnostic in enumerate(diagnostics):
            if isinstance(diagnostic, dict):
                fields = diagnostic
            elif hasattr(diagnostic, "__dict__"):
                fields = vars(diagnostic)
            else:
                fields = {"message": str(diagnostic)}
            out["diagnostics"][f"gate_{i:04d}"] = {
                key: fields[key] for key in ("name", "severity", "message", "metrics")
                if key in fields
            }
    if capture is not None:
        out["calculations"] = capture.calculations
        if capture.errors:
            out["capture_errors"] = capture.errors
    covariance = bool(out.get("calculations"))
    has_sigma = bool(out.get("sigma") or out.get("sigma_vector"))
    out["status"] = ("partial" if out.get("capture_errors") and (covariance or has_sigma)
                     else "failed" if out.get("capture_errors")
                     else "available" if covariance
                     else "sigma_only" if has_sigma else "unavailable")
    out["covariance_available"] = covariance
    if not covariance:
        out["note"] = "No full covariance was returned or captured for this calibration route."
    return out
