"""A calibration file's sidecars (``PanelShiftsFile``, ``ResidualCorrectionMap``)
must be visible when the file is imported into Batch Integrate — named in the
calibration-values popup, and warned about when the named file is missing or
unusable, instead of being silently dropped with a console-only note.

Qt import discipline per STATE.md: import inside fixtures, never at module
level.
"""
import shutil
import tempfile
from pathlib import Path

import numpy as np
import pytest

from midas_gui.helpers import calib_sidecar_warnings, geometry_fields_from_file

NY, NZ = 8, 6
_SCRATCH: list = []


@pytest.fixture(autouse=True)
def _clean_scratch():
    """Own tempdir, not ``tmp_path`` (``--basetemp`` races ``--forked``)."""
    yield
    while _SCRATCH:
        shutil.rmtree(_SCRATCH.pop(), ignore_errors=True)


def _paramstest(*, shifts=None, resid=None, make_shifts=False, resid_values=None):
    d = Path(tempfile.mkdtemp(prefix="mg_sidecar_"))
    _SCRATCH.append(str(d))
    lines = ["Lsd 1000000", "BC 4 3", "px 172", "Wavelength 0.2",
             f"NrPixelsY {NY}", f"NrPixelsZ {NZ}"]
    if shifts:
        lines.append(f"PanelShiftsFile {shifts}")
        if make_shifts:
            (d / Path(shifts).name).write_text("0 0 0 0 0\n")
    if resid:
        lines.append(f"ResidualCorrectionMap {resid}")
        if resid_values is not None:
            np.zeros(resid_values, dtype=np.float64).tofile(d / Path(resid).name)
    p = d / "paramstest.txt"
    p.write_text("\n".join(lines) + "\n")
    return str(p)


def test_no_sidecars_named_means_no_record_and_no_warning():
    f = geometry_fields_from_file(_paramstest())
    assert f["sidecars"] == {}
    assert calib_sidecar_warnings(f) == []


def test_present_sidecars_resolve_beside_the_file():
    f = geometry_fields_from_file(_paramstest(
        shifts="/gone/x_panelshifts.txt", make_shifts=True,
        resid="x_residual_corr.bin", resid_values=NY * NZ))
    sc = f["sidecars"]
    assert sc["Panel shifts"]["named"] == "/gone/x_panelshifts.txt"
    assert sc["Panel shifts"]["path"] and sc["Panel shifts"]["problem"] is None
    assert sc["Residual map"]["path"] and sc["Residual map"]["problem"] is None
    assert calib_sidecar_warnings(f) == []


def test_missing_sidecars_are_named_and_warned():
    f = geometry_fields_from_file(_paramstest(
        shifts="/gone/x_panelshifts.txt", resid="/gone/x_residual_corr.bin"))
    sc = f["sidecars"]
    assert sc["Panel shifts"]["path"] is None and "not found" in sc["Panel shifts"]["problem"]
    assert sc["Residual map"]["path"] is None and "not found" in sc["Residual map"]["problem"]
    w = calib_sidecar_warnings(f)
    assert len(w) == 2 and "x_panelshifts.txt" in w[0] and "x_residual_corr.bin" in w[1]
    # Integration still receives the residual map as unusable (dropped).
    assert f["residual_corr_bin_path"] is None


def test_wrong_size_residual_map_is_warned():
    f = geometry_fields_from_file(_paramstest(resid="r.bin", resid_values=NY * NZ + 1))
    (w,) = calib_sidecar_warnings(f)
    assert "different detector" in w


@pytest.fixture(scope="module")
def qapp():
    from PyQt5 import QtWidgets
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def test_popup_grid_shows_sidecar_rows(qapp):
    from PyQt5 import QtWidgets
    from midas_gui.helpers import render_calib_value_grid
    f = geometry_fields_from_file(_paramstest(
        shifts="x_panelshifts.txt", make_shifts=True, resid="/gone/r.bin"))
    host = QtWidgets.QWidget()
    grid = QtWidgets.QGridLayout(host)
    note = QtWidgets.QLabel()
    render_calib_value_grid(grid, note, f, "From file: paramstest.txt")
    texts = [grid.itemAt(i).widget().text() for i in range(grid.count())]
    assert "Panel shifts:" in texts and "Residual map:" in texts
    assert any(t.startswith("✓ x_panelshifts.txt") for t in texts)
    assert any(t.startswith("⚠ r.bin") for t in texts)
    assert "⚠ Residual map" in note.text()


def test_batch_tab_warns_on_import(qapp):
    from midas_gui.tab_batch import BatchTab
    tab = BatchTab()
    tab._json_ed.setText(_paramstest(shifts="/gone/x_panelshifts.txt"))
    assert not tab._calib_warn_lbl.isHidden()
    assert "x_panelshifts.txt" in tab._calib_warn_lbl.text()
    tab._json_ed.setText(_paramstest())
    assert tab._calib_warn_lbl.isHidden()
