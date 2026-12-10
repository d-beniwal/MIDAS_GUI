"""A calibration's residual-correction map (and, on a tiled detector, its
module shifts) must survive every save -> reload route, for single-panel and
multi-panel detectors alike:

* paramstest (standalone, template) and calibration.json written by the GUI,
  read back by ``helpers.spec_from_geometry_file`` / ``result_ns_from_
  geometry_file`` -- from another working directory, and after the whole
  folder was moved;
* a project attempt, reopened after the scratch folder holding the original
  map is gone.

"Survives" is checked where it matters: the integrator's per-pixel radius
map (``midas_integrate_v2.forward.pixels.eval_pixel_REta``) from the
reloaded file equals the one from the live result.
"""
from __future__ import annotations

import json
import shutil
from types import SimpleNamespace

import numpy as np
import pytest

pytest.importorskip("midas_integrate_v2")
pytest.importorskip("midas_calibrate_v2")

from midas_gui import helpers  # noqa: E402

_TILED = dict(n_y=2, n_z=2, sy=30, sz=20, gap_y=2, gap_z=2)    # 62 x 42 px
NY, NZ = 62, 42


def _result(tmp_path, *, tiled: bool, with_map: bool = True):
    scratch = tmp_path / "work" / ".midas_scratch"
    scratch.mkdir(parents=True)
    rng = np.random.default_rng(3)
    rcm = None
    if with_map:
        z, y = np.mgrid[0:NZ, 0:NY]
        m = 0.2 * np.sin(y / 9.0) * np.cos(z / 7.0) + 0.01 * rng.standard_normal((NZ, NY))
        rcm = scratch / "residual_corr.bin"
        m.astype(np.float64).tofile(rcm)
    ns = SimpleNamespace(
        NrPixelsY=NY, NrPixelsZ=NZ, pxY=172.0, pxZ=172.0, Lsd=300_000.0,
        BC_y=30.3, BC_z=20.6, tx=0.0, ty=0.05, tz=-0.08,
        wavelength_A=0.2384495, distortion={"iso_R2": 1e-4, "a2": 5e-5, "phi2": 10.0},
        im_trans=[], residual_corr_bin_path=str(rcm) if rcm else None,
        residual_corr_map=object() if rcm else None,
        panel_layout=None, panel_shifts_path=None)
    ns._calibrant_name = "CeO2"
    if tiled:
        from midas_calibrate_v2.compat.to_v1 import write_panel_shifts_file
        torch = pytest.importorskip("torch")
        shifts = torch.tensor([[0.0, 0.0], [0.3, -0.2], [-0.25, 0.1], [0.15, 0.35]],
                              dtype=torch.float64)
        ps = scratch / "tmp_panelshifts.txt"
        write_panel_shifts_file({"panel_delta_yz": shifts,
                                 "panel_delta_theta": torch.zeros(4, dtype=torch.float64)}, ps)
        ns._panel_unpacked = {"panel_delta_yz": shifts,
                              "panel_delta_theta": torch.zeros(4, dtype=torch.float64)}
        ns.panel_layout = dict(_TILED)
        ns.panel_shifts_path = str(ps)
    return ns


def _R(spec):
    from midas_integrate_v2.forward.pixels import eval_pixel_REta
    return eval_pixel_REta(spec)[0].numpy()


def _assert_same_geometry(spec, b):
    """``b``: the live result's R map, taken while its scratch map existed."""
    a = _R(spec)
    ok = np.isfinite(a) & np.isfinite(b)
    assert ok.sum() > 0.5 * a.size
    assert np.abs(a - b)[ok].max() < 1e-6


def _save_json(res, path):
    """What CalibrationTab._save_json_to / Export / Hydra write."""
    d = {k: v for k, v in vars(res).items()
         if not k.startswith("_") and k != "residual_corr_map"}
    d.update(helpers.copy_geometry_sidecars(res, path))
    path.write_text(json.dumps(d, indent=2, default=str))


@pytest.mark.parametrize("tiled", [False, True], ids=["single", "tiled"])
@pytest.mark.parametrize("fmt", ["paramstest", "template", "json"])
def test_saved_geometry_reloads_with_its_residual_map(tmp_path, monkeypatch, tiled, fmt):
    res = _result(tmp_path, tiled=tiled)
    # The map really changes the geometry, so "equal" below is meaningful.
    no_map = SimpleNamespace(**{**vars(res), "residual_corr_bin_path": None})
    R_live = _R(helpers._build_spec(res, r_bin=1.0, eta_bin=5.0))
    assert np.nanmax(np.abs(R_live
                            - _R(helpers._build_spec(no_map, r_bin=1.0, eta_bin=5.0)))) > 0.05

    out_dir = tmp_path / "saved"
    out_dir.mkdir()
    if fmt == "json":
        out = out_dir / "geom.json"
        _save_json(res, out)
    else:
        out = out_dir / "geom.txt"
        if fmt == "paramstest":
            helpers.write_standalone_paramstest(res, out, copy_sidecars=True)
        else:
            from midas_calibrate_v2.compat.to_v1 import ff_paramstest_from_auto_result
            tpl = tmp_path / "template.txt"
            tpl.write_text("RingThresh 1 80\nWavelength 0.2384495\n"
                           "ResidualCorrectionMap /gone/old.bin\n"
                           "PanelShiftsFile old_panelshifts.txt\n")
            ff_paramstest_from_auto_result(res, tpl, out)
            helpers.finish_template_paramstest(res, out)
        keys = [ln.split()[0] for ln in out.read_text().splitlines() if ln.split()]
        assert keys.count("ResidualCorrectionMap") == 1
        assert keys.count("PanelShiftsFile") == (1 if tiled else 0)
    assert out.with_name(out.stem + "_residual_corr.bin").is_file()

    # The scratch originals go away, as the GUI says they may.
    shutil.rmtree(tmp_path / "work")
    monkeypatch.chdir(tmp_path)              # not the folder holding the file
    spec = helpers.spec_from_geometry_file(str(out), r_bin=1.0, eta_bin=5.0)
    assert spec.ResidualCorrectionMap == str(out.with_name(out.stem + "_residual_corr.bin"))
    if tiled:
        assert int(spec.NPanelsY) == 2 and spec.PanelShiftsFile
    _assert_same_geometry(spec, R_live)

    # Move the whole folder: the stored absolute paths go stale and the
    # sidecars must be found beside the file instead.
    moved = tmp_path / "elsewhere"
    shutil.move(str(out_dir), str(moved))
    spec2 = helpers.spec_from_geometry_file(str(moved / out.name), r_bin=1.0, eta_bin=5.0)
    assert spec2.ResidualCorrectionMap.startswith(str(moved))
    _assert_same_geometry(spec2, R_live)
    ns = helpers.result_ns_from_geometry_file(str(moved / out.name))
    assert ns.residual_corr_bin_path == spec2.ResidualCorrectionMap


@pytest.mark.parametrize("tiled", [False, True], ids=["single", "tiled"])
def test_a_map_for_another_detector_or_a_missing_one_is_ignored(tmp_path, tiled, capsys):
    res = _result(tmp_path, tiled=tiled)
    out = tmp_path / "geom.txt"
    helpers.write_standalone_paramstest(res, out, copy_sidecars=True)
    side = out.with_name("geom_residual_corr.bin")
    np.zeros(10).tofile(side)                         # wrong size
    spec = helpers.spec_from_geometry_file(str(out), r_bin=1.0, eta_bin=5.0)
    assert not spec.ResidualCorrectionMap
    assert "different detector" in capsys.readouterr().out
    _R(spec)                                          # integrates, no raise
    side.unlink()                                     # missing
    spec = helpers.spec_from_geometry_file(str(out), r_bin=1.0, eta_bin=5.0)
    assert not spec.ResidualCorrectionMap
    _R(spec)


def test_a_result_without_a_map_writes_none():
    res = SimpleNamespace(panel_layout=None, panel_shifts_path=None,
                          residual_corr_bin_path=None)
    assert helpers.geometry_file_keys(res) == {}


def test_a_rejected_map_left_on_disk_is_not_claimed(tmp_path):
    """single.autocalibrate writes the .bin before it decides the map did
    not help, then returns residual_corr_map=None; the path must not stay."""
    from midas_gui import calib
    f = tmp_path / "residual_corr.bin"
    f.write_bytes(b"\0" * 8)
    rejected = SimpleNamespace(residual_corr_bin_path=str(f), residual_corr_map=None)
    assert calib._confirm_residual_bin(rejected).residual_corr_bin_path is None
    kept = SimpleNamespace(residual_corr_bin_path=str(f), residual_corr_map=object())
    assert calib._confirm_residual_bin(kept).residual_corr_bin_path == str(f)


@pytest.mark.parametrize("tiled", [False, True], ids=["single", "tiled"])
def test_project_attempt_keeps_its_map_after_scratch_is_gone(tmp_path, tiled):
    from midas_gui import project
    res = _result(tmp_path, tiled=tiled)
    R_live = _R(helpers._build_spec(res, r_bin=1.0, eta_bin=5.0))
    want = np.fromfile(res.residual_corr_bin_path, dtype=np.float64).reshape(NZ, NY)
    arr = project._residual_map_array(res)
    assert arr is not None and arr.shape == (NZ, NY)
    assert np.abs(arr - want).max() < 1e-7

    path = str(tmp_path / "proj.h5")
    project.create_project(path)
    ref = project.append_calibration_attempt(
        path, "single", cfg={"mode": "tiled_panels" if tiled else "one_shot",
                             "calibrant": "CeO2"},
        result=res, loader_state={})
    assert project.read_attempt(path, ref)["residual_map_embedded"] is True
    shutil.rmtree(tmp_path / "work")                  # scratch is gone
    stored = project.read_calib_attempt_residual_map(path, ref)
    out = project.materialize_residual_map(path, ref, stored)
    assert out.endswith("attempt_0001_residual_corr.bin")
    back = np.fromfile(out, dtype=np.float64)
    assert back.size == NY * NZ and np.abs(back.reshape(NZ, NY) - want).max() < 1e-7
    # ...and the reopened result integrates exactly as the live one did.
    # Same steps as MainWindow's project open (app.py).
    reopened = SimpleNamespace(**{**vars(res), "residual_corr_bin_path": out})
    if tiled:
        reopened.panel_shifts_path = project.materialize_panel_shifts(
            path, ref, project.read_calib_attempt_panel_shifts(path, ref))
    _assert_same_geometry(helpers._build_spec(reopened, r_bin=1.0, eta_bin=5.0), R_live)
    assert project.materialize_residual_map(path, "x/attempt_0002", None) is None


def test_project_attempt_without_a_map_embeds_nothing(tmp_path):
    from midas_gui import project
    res = _result(tmp_path, tiled=False, with_map=False)
    path = str(tmp_path / "proj.h5")
    project.create_project(path)
    ref = project.append_calibration_attempt(
        path, "single", cfg={"mode": "one_shot", "calibrant": "CeO2"},
        result=res, loader_state={})
    assert project.read_attempt(path, ref)["residual_map_embedded"] is False
    assert project.read_calib_attempt_residual_map(path, ref) is None
