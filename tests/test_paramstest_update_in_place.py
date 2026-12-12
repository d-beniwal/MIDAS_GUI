"""Saving a calibration into an existing paramstest changes only the values the
calibration owns; every other line (scan, rings, RawFolder, comments) stays."""
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace as N

import pytest

pytest.importorskip("midas_calibrate_v2")

_SCRATCH: list = []

TEMPLATE = """# my scan
RawFolder /data/scan1/
FileStem sample
StartNr 1
EndNr 100
OmegaStep 0.25
RingThresh 1 100
RingThresh 2 80
MinNrSpots 1
Lsd 1
BC 1 1
NrPixelsY 10
NrPixelsZ 10
px 100
Wavelength 0.9
SpaceGroup 225
"""


@pytest.fixture(autouse=True)
def _clean():
    yield
    while _SCRATCH:
        shutil.rmtree(_SCRATCH.pop(), ignore_errors=True)


def _result():
    return N(Lsd=1e6, BC_y=5, BC_z=5, tx=0, ty=0, tz=0, pxY=100, pxZ=100,
             NrPixelsY=10, NrPixelsZ=10, wavelength_A=0.2, distortion={},
             im_trans=[], residual_corr_bin_path=None, residual_corr_map=None,
             panel_layout=None)


def test_update_in_place_keeps_everything_but_calibration_values():
    from midas_calibrate_v2.compat.to_v1 import ff_paramstest_from_auto_result
    from midas_gui.helpers import finish_template_paramstest
    d = Path(tempfile.mkdtemp(prefix="mg_pt_")); _SCRATCH.append(str(d))
    f = d / "paramstest.txt"; f.write_text(TEMPLATE)
    r = _result()
    text = f.read_text()
    ff_paramstest_from_auto_result(r, f, f)   # template == out
    finish_template_paramstest(r, f, sidecars={}, template_text=text)
    lines = f.read_text().splitlines()
    for keep in ("# my scan", "RawFolder /data/scan1/", "FileStem sample",
                 "StartNr 1", "EndNr 100", "OmegaStep 0.25", "RingThresh 1 100",
                 "RingThresh 2 80", "MinNrSpots 1", "SpaceGroup 225"):
        assert keep in lines, keep
    assert "Lsd 1000000" in lines and "BC 5 5" in lines
    assert "Wavelength 0.2" in lines and "Wavelength 0.9" not in lines
    assert sum(ln.startswith("RawFolder") for ln in lines) == 1


def test_dialog_updates_existing_output_in_place_by_default(monkeypatch):
    from PyQt5 import QtWidgets
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    from midas_gui.dialogs import _SaveParamstestDialog
    d = Path(tempfile.mkdtemp(prefix="mg_pt_")); _SCRATCH.append(str(d))
    f = d / "paramstest.txt"; f.write_text(TEMPLATE)
    dlg = _SaveParamstestDialog(default_out=str(f))
    # Choose the first (default) button: "Update in place".
    monkeypatch.setattr(QtWidgets.QMessageBox, "exec_", lambda self: 0)
    monkeypatch.setattr(QtWidgets.QMessageBox, "clickedButton",
                        lambda self: self.defaultButton())
    dlg._on_save()
    assert dlg.result() == QtWidgets.QDialog.Accepted
    assert dlg.template_path() == str(f)
