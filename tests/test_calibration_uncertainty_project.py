"""The original backend uncertainty must survive process and HDF5 boundaries."""
import math
import pickle
from types import SimpleNamespace
from unittest.mock import Mock

import h5py
import numpy as np
import pytest

from midas_gui import project
from midas_gui.calib_uncertainty import (
    capture_one_shot_uncertainty, uncertainty_snapshot,
)


def _spec_and_laplace():
    spec = SimpleNamespace(parameters={
        "Lsd": SimpleNamespace(init=1e6, refined=True, bounds=(9e5, 1.1e6), shape=()),
        "panel_delta_yz": SimpleNamespace(init=[[0., 1.]], refined=True,
                                          bounds=(-5., 5.), shape=(1, 2)),
        "tx": SimpleNamespace(init=0., refined=False, bounds=None, shape=()),
    })
    cov = np.array([[4., .2, -.1], [.2, .09, .01], [-.1, .01, .16]])
    lap = SimpleNamespace(
        refined_names=["Lsd", "panel_delta_yz"], refined_offsets=[0, 1],
        refined_sizes=[1, 2], map_refined=np.array([1e6, 0., 1.]),
        map_unpacked={"Lsd": np.array(1e6), "panel_delta_yz": np.array([[0., 1.]]),
                      "tx": np.array(0.)},
        cov=cov, sigma_per_dim=np.sqrt(np.diag(cov)))
    return spec, lap


def _captured_result(monkeypatch):
    import midas_calibrate_v2.inference.laplace as inference
    spec, lap = _spec_and_laplace()
    calculate = Mock(return_value=lap)
    monkeypatch.setattr(inference, "laplace_at_map", calculate)
    with capture_one_shot_uncertainty() as capture:
        assert inference.laplace_at_map(spec, None, lap.map_unpacked) is lap
    assert inference.laplace_at_map is calculate
    calculate.assert_called_once()  # no covariance reconstruction or second fit
    result = SimpleNamespace(
        Lsd=1e6, BC_y=100., BC_z=100., sigma={"Lsd": 2.},
        sigma_vector={"panel_delta_yz": np.array([.3, .4])},
        sigma_alt={"Lsd": 4.}, sigma_gauge="mean panel", sigma_alt_gauge="best panel",
        sigma_gauge_dependent=["Lsd"], unconstrained=["panel_delta_yz[0]"],
        undetermined=[], at_bounds=[],
        diagnostics=[SimpleNamespace(name="coverage", severity="warn", message="partial arc",
                                     metrics={"coverage_deg": 123.})])
    result._uncertainty = uncertainty_snapshot(result, "one_shot", capture)
    return result, lap


def test_original_covariance_roundtrips_as_numeric_hdf5(monkeypatch, tmp_path):
    result, lap = _captured_result(monkeypatch)
    # The worker's pickle boundary cannot leave torch graphs/GPU tensors behind.
    result = pickle.loads(pickle.dumps(result))
    path = tmp_path / "project.h5"
    project.create_project(path)
    ref = project.append_calibration_attempt(
        path, "single", cfg={"mode": "one_shot"}, result=result, loader_state={})
    got = project.read_calib_attempt_uncertainty(path, ref)
    assert got["status"] == "available"
    assert got["sigma"]["Lsd"] == 2.
    assert got["sigma_alt"]["Lsd"] == 4.
    np.testing.assert_array_equal(got["sigma_vector"]["panel_delta_yz"], [.3, .4])
    np.testing.assert_array_equal(got["flags"]["sigma_gauge_dependent"], ["Lsd"])
    assert got["diagnostics"]["gate_0000"]["metrics"]["coverage_deg"] == 123.
    calculation = got["calculations"]["laplace_0001"]
    np.testing.assert_array_equal(calculation["covariance"], lap.cov)
    np.testing.assert_array_equal(calculation["parameter_names"],
                                  ["Lsd", "panel_delta_yz[0]", "panel_delta_yz[1]"])
    np.testing.assert_array_equal(calculation["parameter_units"], ["um", "px", "px"])
    np.testing.assert_array_equal(calculation["refined_offsets"], [0, 1])
    np.testing.assert_array_equal(calculation["parameters"]["panel_delta_yz"]["shape"], [1, 2])
    assert not calculation["parameters"]["tx"]["refined"]
    assert "tx" not in got["sigma"]
    with h5py.File(path, "r") as f:
        group = f[ref + "/uncertainty"]
        assert group.attrs["schema_version"] == 1
        assert group["calculations/laplace_0001/covariance"].dtype.kind == "f"
        assert group["sigma/Lsd"].attrs["unit"] == "um"
        assert group["sigma_vector/panel_delta_yz"].attrs["unit"] == "px"
        assert group["calculations/laplace_0001/covariance"].compression == "gzip"
    assert "_uncertainty" not in project.read_attempt(path, ref)["result"]


@pytest.mark.parametrize("scope", ["all", "latest"])
def test_save_as_and_reopen_preserve_uncertainty(monkeypatch, tmp_path, scope):
    result, lap = _captured_result(monkeypatch)
    source, dest = tmp_path / "source.h5", tmp_path / "dest.h5"
    project.create_project(source)
    ref = project.append_calibration_attempt(
        source, "single", cfg={"mode": "one_shot"}, result=result, loader_state={})
    project.create_project(dest)
    project.copy_analysis_history(source, dest, scope)
    got = project.read_calib_attempt_uncertainty(dest, ref)
    np.testing.assert_array_equal(got["calculations"]["laplace_0001"]["covariance"], lap.cov)
    # Same restoration performed by app._open_project_selection; saving the
    # restored result must neither stringify matrices nor lose flag arrays.
    stored = project.read_attempt(dest, ref)["result"]
    restored = project.calibration_namespace(stored)
    restored._uncertainty = got
    second = project.append_calibration_attempt(
        dest, "single", cfg={"mode": "one_shot"}, result=restored, loader_state={})
    reread = project.read_calib_attempt_uncertainty(dest, second)
    np.testing.assert_array_equal(reread["calculations"]["laplace_0001"]["covariance"], lap.cov)
    assert reread["diagnostics"]["gate_0000"]["metrics"]["coverage_deg"] == 123.


def test_unavailable_and_old_attempts_are_distinguishable(tmp_path):
    path = tmp_path / "project.h5"
    project.create_project(path)
    ref = project.append_calibration_attempt(
        path, "single", cfg={"mode": "frozen_point"},
        result=SimpleNamespace(Lsd=1e6), loader_state={})
    got = project.read_calib_attempt_uncertainty(path, ref)
    assert got["status"] == "unavailable"
    assert not got["covariance_available"]
    assert got["sigma"] == {}
    with h5py.File(path, "a") as f:
        del f[ref + "/uncertainty"]
    assert project.read_calib_attempt_uncertainty(path, ref) == {}


def test_sigma_only_and_nonfinite_values_are_preserved(tmp_path):
    path = tmp_path / "project.h5"
    project.create_project(path)
    result = SimpleNamespace(sigma={"Lsd": float("nan"), "ty": 0., "tz": float("inf")},
                             undetermined=["Lsd", "ty", "tz"], at_bounds=["ty"])
    ref = project.append_calibration_attempt(
        path, "single", cfg={"mode": "one_shot"}, result=result, loader_state={})
    got = project.read_calib_attempt_uncertainty(path, ref)
    assert got["status"] == "sigma_only"
    assert np.isnan(got["sigma"]["Lsd"])
    assert got["sigma"]["ty"] == 0.
    assert np.isinf(got["sigma"]["tz"])
    np.testing.assert_array_equal(got["flags"]["at_bounds"], ["ty"])


def test_capture_restores_backend_on_failure():
    import midas_calibrate_v2.inference.laplace as inference
    import midas_calibrate_v2.pipelines.single as single
    original_laplace, original_fit = inference.laplace_at_map, single.autocalibrate
    with pytest.raises(RuntimeError, match="failed fit"):
        with capture_one_shot_uncertainty():
            raise RuntimeError("failed fit")
    assert inference.laplace_at_map is original_laplace
    assert single.autocalibrate is original_fit


def test_archive_reader_does_not_need_midas_or_qt(monkeypatch, tmp_path):
    import subprocess
    import sys

    result, _ = _captured_result(monkeypatch)
    path = tmp_path / "offline.h5"
    project.create_project(path)
    ref = project.append_calibration_attempt(
        path, "single", cfg={"mode": "one_shot"}, result=result, loader_state={})
    code = """
import importlib.abc
import sys
class BlockBackend(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.startswith(('midas_calibrate', 'midas_peakfit', 'torch', 'PyQt')):
            raise ImportError('backend deliberately unavailable: ' + fullname)
sys.meta_path.insert(0, BlockBackend())
from midas_gui.project import read_calib_attempt_uncertainty
data = read_calib_attempt_uncertainty(sys.argv[1], sys.argv[2])
assert data['status'] == 'available'
assert data['calculations']['laplace_0001']['covariance'][0, 1] == 0.2
"""
    done = subprocess.run([sys.executable, "-c", code, str(path), ref],
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_covariance_failure_is_archived_without_changing_backend_handling(monkeypatch):
    import midas_calibrate_v2.inference.laplace as inference
    spec, lap = _spec_and_laplace()
    calculate = Mock(side_effect=RuntimeError("singular curvature"))
    monkeypatch.setattr(inference, "laplace_at_map", calculate)
    with capture_one_shot_uncertainty() as capture:
        # auto.calibrate catches this exception and returns a result without
        # sigma; the adapter must preserve that existing behavior.
        with pytest.raises(RuntimeError, match="singular curvature"):
            inference.laplace_at_map(spec, None, lap.map_unpacked)
    got = uncertainty_snapshot(SimpleNamespace(sigma={}), "one_shot", capture)
    assert got["status"] == "failed"
    assert "singular curvature" in got["capture_errors"]["error_0001"]
    assert inference.laplace_at_map is calculate


def _ceria_image():
    n, pixel_um, lsd_um, wavelength, lattice_a = 256, 200., 200_000., .172973, 5.4116
    y, z = np.meshgrid(np.arange(n, dtype=float), np.arange(n, dtype=float))
    radius = np.hypot(y - n / 2, z - n / 2)
    image = np.full_like(radius, 25.)
    seen = set()
    for h in range(8):
        for k in range(8):
            for l in range(8):
                if h == k == l == 0 or not (h % 2 == k % 2 == l % 2):
                    continue
                squared = h * h + k * k + l * l
                if squared in seen:
                    continue
                seen.add(squared)
                ratio = wavelength * math.sqrt(squared) / (2 * lattice_a)
                if ratio >= 1:
                    continue
                ring = lsd_um * math.tan(2 * math.asin(ratio)) / pixel_um
                if 25 < ring < .7 * n:
                    image += 4000 * np.exp(-((radius - ring) ** 2) / (2 * 1.6 ** 2))
    return np.random.default_rng(4).poisson(image).astype(float)


def test_real_oneshot_calculation_survives_cli_and_project(tmp_path, monkeypatch):
    """Exercise actual backend, original Laplace, CLI pickle and HDF5 writer.

    Also spy on the unwrapped backend: the archived covariance must be bit
    identical to its output, and it must be called exactly once.
    """
    import midas_calibrate_v2.inference.laplace as inference
    from midas_gui import calib_cli
    original = inference.laplace_at_map
    matrices = []

    def spy(*args, **kwargs):
        out = original(*args, **kwargs)
        matrices.append(out.cov.detach().cpu().numpy().copy())
        return out

    monkeypatch.setattr(inference, "laplace_at_map", spy)
    cfg = dict(wavelength=.172973, pxY=200., calibrant="CeO2",
               manual_seed=dict(Lsd=200_000., BC_y=128., BC_z=128.),
               refine=dict(Lsd=True, BC=True, ty=False, tz=False, Distortion=False),
               n_iter=1, lm_max_iter=20, build_residual_corr=False)
    # The CLI runs real code in-process here to keep its result observable;
    # existing worker tests separately exercise spawning the OS process.
    import json
    (tmp_path / calib_cli.JOB_JSON).write_text(json.dumps({"mode": "one_shot", "cfg": cfg}))
    np.savez(tmp_path / calib_cli.JOB_NPZ, image=_ceria_image())
    assert calib_cli.main(["--job-dir", str(tmp_path)]) == 0
    with open(tmp_path / calib_cli.RESULT_PKL, "rb") as fh:
        result = pickle.load(fh)
    assert len(matrices) == 1
    assert inference.laplace_at_map is spy
    path = tmp_path / "real.h5"
    project.create_project(path)
    ref = project.append_calibration_attempt(
        path, "single", cfg=dict(cfg, mode="one_shot"), result=result, loader_state={})
    got = project.read_calib_attempt_uncertainty(path, ref)
    assert got["status"] == "available"
    calculation = got["calculations"]["laplace_0001"]
    np.testing.assert_array_equal(calculation["covariance"], matrices[0])
    for name, sigma in result.sigma.items():
        assert got["sigma"][name] == sigma
    names = calculation["parameter_names"].tolist()
    assert names == ["Lsd", "BC_y", "BC_z"]
    np.testing.assert_allclose(np.diag(calculation["covariance"]),
                               [result.sigma[name] ** 2 for name in names])
    metrics = calculation["metrics"]
    assert metrics["n_observations"] == calculation["observations"]["Y_pix"].size
    assert metrics["backend_dof"] == metrics["n_observations"] - 3
    assert metrics["residual_variance"] == pytest.approx(
        np.sum(calculation["weighted_residuals"] ** 2) / metrics["backend_dof"])
