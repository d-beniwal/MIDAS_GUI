"""Average calibrations (Calibrate tab): which parameters are averaged and how.

The usual input is a CeO2 calibration at ω = 0° and at ω = 180°. A calibrant
off the rotation axis along the beam moves Lsd in opposite directions in the
two exposures, so the mean is the rotation-axis distance (MIDAS manual
ff-hedm/phase-1-geometry.md §5f).
"""
import json
import math
import shutil
import tempfile
from pathlib import Path

import numpy as np
import pytest

from midas_gui.calib_average import (
    CalibrationAverageError, average_calibrations, average_calibration_files,
    average_distortion, result_namespace)

_SCRATCH: list = []


@pytest.fixture(autouse=True)
def _clean_scratch():
    yield
    while _SCRATCH:
        shutil.rmtree(_SCRATCH.pop(), ignore_errors=True)


def _geom(**kw):
    g = dict(NrPixelsY=2048, NrPixelsZ=2048, pxY=200.0, pxZ=200.0,
             Lsd=1_000_000.0, BC_y=1024.0, BC_z=1030.0, tx=0.0, ty=0.1, tz=-0.2,
             wavelength_A=0.1729, distortion={}, im_trans=[2], im_trans_in_file=True,
             panel_layout=None, panel_shifts_path=None)
    g.update(kw)
    return g


def _write_json(name, **kw):
    d = tempfile.mkdtemp(prefix="mg_calavg_"); _SCRATCH.append(d)
    g = _geom(**kw)
    g.pop("im_trans_in_file")
    if kw.get("im_trans", "absent") == "absent":
        g.pop("im_trans")
    p = Path(d) / name
    p.write_text(json.dumps(g))
    return str(p)


def test_geometry_is_averaged_with_equal_weight():
    a = _geom(Lsd=996_331.0, BC_y=1024.0004, ty=0.10, tz=-0.20)
    b = _geom(Lsd=1_003_669.0, BC_y=1023.9996, ty=0.12, tz=-0.24)
    avg = average_calibrations([a, b])
    f = avg.fields
    assert f["Lsd"] == pytest.approx(1_000_000.0)
    assert f["BC_y"] == pytest.approx(1024.0)
    assert f["ty"] == pytest.approx(0.11)
    assert f["tz"] == pytest.approx(-0.22)
    # Experiment settings are carried, not averaged.
    assert f["wavelength_A"] == a["wavelength_A"] and f["im_trans"] == [2]


def test_displacement_regime_is_named_when_lsd_splits_with_bc_fixed():
    a = _geom(Lsd=996_331.0)
    b = _geom(Lsd=1_003_669.0)
    assert "regime 2" in average_calibrations([a, b]).regime


def test_repeat_regime_for_a_small_spread():
    a = _geom(Lsd=1_000_000.0)
    b = _geom(Lsd=1_000_100.0)            # 0.01 %
    assert "regime 1" in average_calibrations([a, b]).regime


def test_tx_is_taken_from_the_first_file_not_averaged():
    avg = average_calibrations([_geom(tx=0.1), _geom(tx=0.3)])
    assert avg.fields["tx"] == pytest.approx(0.1)
    assert any("tx" in w for w in avg.warnings)


@pytest.mark.parametrize("key,val", [
    ("wavelength_A", 0.1800), ("pxY", 172.0), ("NrPixelsY", 2880),
    ("im_trans", [1]), ("panel_layout", {"n_y": 2, "n_z": 2, "sy": 1, "sz": 1})])
def test_disagreeing_settings_are_refused(key, val):
    with pytest.raises(CalibrationAverageError):
        average_calibrations([_geom(), _geom(**{key: val})])


def test_a_file_silent_on_the_transform_does_not_block():
    avg = average_calibrations([_geom(im_trans=[2]),
                                _geom(im_trans=[], im_trans_in_file=False)])
    assert avg.fields["im_trans"] == [2]
    assert avg.warnings


def test_needs_two_files():
    with pytest.raises(CalibrationAverageError):
        average_calibrations([_geom()])


def test_distortion_average_is_the_mean_distortion_field():
    """Averaging a_k and phi_k separately is wrong for harmonics; the phasor
    mean reproduces the mean of D(rho, eta) exactly."""
    midas_distortion = pytest.importorskip("midas_distortion")
    d1 = {"iso_R2": 4e-4, "a2": 2e-4, "phi2": 170.0, "a3": 1e-4, "phi3": -30.0}
    d2 = {"iso_R2": 2e-4, "a2": 2e-4, "phi2": -170.0, "a4": 5e-5, "phi4": 45.0}
    avg = average_distortion([d1, d2])
    rho = np.linspace(0.05, 1.0, 40)[:, None]
    eta = np.linspace(-180, 180, 73)[None, :]
    D = lambda d: midas_distortion.distortion_factor(
        rho, eta, midas_distortion.v2_coeffs_from_named(d))
    np.testing.assert_allclose(D(avg), 0.5 * (D(d1) + D(d2)), rtol=0, atol=1e-15)
    # The naive arithmetic phase mean (0°) would point the 2-fold term the wrong way.
    assert abs(abs(avg["phi2"]) - 180.0) < 1e-9
    rows = {r[0]: r for r in average_calibrations(
        [_geom(distortion=d1), _geom(distortion=d2)]).rows}
    assert rows["phi2"][3] == pytest.approx(20.0)     # wrapped, not 340


def test_reads_files_and_builds_a_saveable_result():
    p0 = _write_json("ceo2_0deg.json", Lsd=996_331.0, im_trans=[2])
    p1 = _write_json("ceo2_180deg.json", Lsd=1_003_669.0, im_trans=[2])
    avg = average_calibration_files([p0, p1])
    ns = result_namespace(avg, calibrant="CeO2")
    assert ns.Lsd == pytest.approx(1_000_000.0)
    assert ns.averaged_from == [p0, p1]
    # Round-trip through the shared paramstest writer.
    from midas_gui.helpers import paramstest_pairs
    pairs = dict(paramstest_pairs(ns))
    assert float(pairs["Lsd"]) == pytest.approx(1_000_000.0)


@pytest.mark.parametrize("ext", [".json", ".txt"])
def test_saved_average_loads_back(ext):
    from midas_gui.calib_average import save_averaged
    from midas_gui.helpers import geometry_fields_from_file
    p0 = _write_json("a.json", Lsd=996_331.0, im_trans=[2],
                     distortion={"iso_R2": 4e-4, "a2": 2e-4, "phi2": 10.0})
    p1 = _write_json("b.json", Lsd=1_003_669.0, im_trans=[2],
                     distortion={"iso_R2": 2e-4, "a2": 2e-4, "phi2": 30.0})
    avg = average_calibration_files([p0, p1])
    d = tempfile.mkdtemp(prefix="mg_calavg_"); _SCRATCH.append(d)
    out = str(Path(d) / f"avg{ext}")
    assert save_averaged(avg, out, calibrant="CeO2") == [out]
    g = geometry_fields_from_file(out)
    assert g["Lsd"] == pytest.approx(1_000_000.0)
    assert g["im_trans"] == [2]
    assert g["distortion"]["iso_R2"] == pytest.approx(3e-4)
    assert g["distortion"]["phi2"] == pytest.approx(20.0)
    if ext == ".json":
        assert json.loads(Path(out).read_text())["averaged_from"] == [p0, p1]
    else:
        assert "# Averaged from:" in Path(out).read_text()


def test_panel_shift_file_is_copied_beside_the_output():
    from midas_gui.calib_average import save_averaged
    from midas_gui.helpers import geometry_fields_from_file
    d = Path(tempfile.mkdtemp(prefix="mg_calavg_")); _SCRATCH.append(str(d))
    shifts = d / "orig_panelshifts.txt"
    shifts.write_text("0 0.1 0.2\n")
    layout = {"n_y": 2, "n_z": 1, "sy": 1024, "sz": 2048, "gap_y": [0], "gap_z": 0}
    p0 = _write_json("a.json", im_trans=[], panel_layout=layout,
                     panel_shifts_path=str(shifts))
    p1 = _write_json("b.json", im_trans=[], panel_layout=layout,
                     panel_shifts_path=str(shifts))
    out = d / "out" / "avg.txt"; out.parent.mkdir()
    written = save_averaged(average_calibration_files([p0, p1]), out)
    copy = out.with_name("avg_panelshifts.txt")
    assert written == [str(out), str(copy)] and copy.read_text() == shifts.read_text()
    g = geometry_fields_from_file(str(out))
    assert g["panel_shifts_path"] == str(copy)
    assert g["panel_layout"]["n_y"] == 2


def test_tools_menu_opens_the_tool_and_calibrate_tab_has_no_button():
    from PyQt5 import QtWidgets
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    from midas_gui.app import MainWindow
    from midas_gui.dialogs import AverageCalibrationsDialog
    w = MainWindow()
    tools = [a for a in w.menuBar().actions() if a.text() == "&Tools"][0].menu()
    act = [a for a in tools.actions() if a.text() == "Average Calibrations…"][0]
    act.trigger()
    dlg = w._avg_calib_dlg
    assert isinstance(dlg, AverageCalibrationsDialog) and dlg.isVisible()
    assert not dlg.isModal()
    act.trigger()
    assert w._avg_calib_dlg is dlg            # reuses the open window
    assert not hasattr(w._cal_tab, "_avg_calib_btn")
    dlg.close(); w.close()


def test_dialog_previews_and_saves(monkeypatch):
    from PyQt5 import QtWidgets
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    from midas_gui.dialogs import AverageCalibrationsDialog
    p0 = _write_json("a.json", Lsd=996_331.0, im_trans=[2])
    p1 = _write_json("b.json", Lsd=1_003_669.0, im_trans=[2])
    dlg = AverageCalibrationsDialog()
    assert not dlg._ok.isEnabled()
    dlg.add_paths([p0])
    assert not dlg._ok.isEnabled()
    dlg.add_paths([p1])
    assert dlg._ok.isEnabled() and dlg.result is not None
    assert dlg._table.rowCount() >= 6
    d = tempfile.mkdtemp(prefix="mg_calavg_"); _SCRATCH.append(d)
    out = str(Path(d) / "avg.json")
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName",
                        staticmethod(lambda *a, **k: (out, "")))
    monkeypatch.setattr(QtWidgets.QMessageBox, "information",
                        staticmethod(lambda *a, **k: None))
    dlg._ok.click()
    assert json.loads(Path(out).read_text())["Lsd"] == pytest.approx(1_000_000.0)
    bad = _write_json("c.json", wavelength_A=0.2, im_trans=[2])
    dlg.add_paths([bad])
    assert not dlg._ok.isEnabled() and "Cannot average" in dlg._status.text()
