"""A project written by the headless Solve Cell runner opens in the live GUI
through the same control-API op an agent/TRACE uses (``project.open``) and
restores the Solve Cell tab (Qt/offscreen; the headless run itself is Qt-free,
see test_solve_cell_headless.py)."""
import pytest

pytest.importorskip("midas_defect")
pytest.importorskip("midas_hkls")

from midas_gui.solve_cell import headless as H
from test_solve_cell_headless import CELL_A, _spec, synth  # noqa: F401  (synth is a fixture)


@pytest.fixture(scope="module")
def qapp():
    QtWidgets = pytest.importorskip("PyQt5.QtWidgets")
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture(scope="module")
def win(qapp):
    import midas_gui.app as app_mod
    return app_mod.MainWindow()


@pytest.fixture
def ctrl(win, monkeypatch):
    from PyQt5 import QtWidgets
    from midas_gui.control_api import GuiController

    def _boom(*a, **k):
        raise AssertionError("a modal QMessageBox was opened")
    for name in ("information", "critical", "warning", "question"):
        monkeypatch.setattr(QtWidgets.QMessageBox, name, staticmethod(_boom))
    c = GuiController(win)
    yield c
    win._set_project_path(None)
    win._set_workspace_dirty(False)


def test_project_open_restores_headless_solve_cell(ctrl, win, tmp_path, synth):  # noqa: F811
    out = tmp_path / "headless.h5"
    res = H.run_solve_cell_headless(_spec(synth, out))
    assert res["status"] == "ok", res["error"]

    reply = ctrl.dispatch("project.open", {"path": str(out)})
    assert reply["ok"] is True, reply
    assert reply["result"]["selection"]["solve_cell"] is True
    assert win._project_ctx.path == str(out)

    tab = win._solve_cell_tab
    assert tab._spots_df is not None and len(tab._spots_df) == res["n_spots"]
    assert len(tab._domains) == 1
    assert tab._domains[0]["result"]["cell"] == pytest.approx(res["cell"])
    assert sorted(tab._domains[0]["result"]["conventional_cell"][:3])[0] == pytest.approx(CELL_A, rel=0.01)
    assert tab._candidate_df is not None and tab._ab_initio_raw is not None
    assert tab._panels[1].geometry_cfg()["omega_step_deg"] == res["omega"]["1"]["step"]


def test_project_keeps_its_calibration_when_file_moves_or_changes(ctrl, win, tmp_path, synth):  # noqa: F811
    """The analysis carries its own calibration: opening works with the calibration file gone
    (embedded copy used, tx/Wedge as run) or edited (the analysis's copy wins), and a re-save
    still carries the file text."""
    import json
    import shutil
    from midas_gui import project
    calib = tmp_path / "moved.instr.json"
    shutil.copy(synth["calib"], calib)
    out = tmp_path / "calib_embedded.h5"
    res = H.run_solve_cell_headless(_spec(synth, out, calibration=str(calib),
                                          instrument={"apply_tx": True, "wedge_deg": 0.25}))
    assert res["status"] == "ok", res["error"]
    rec = project.read_solve_cell(str(out))
    p1 = rec["ingest"]["meta"]["panels"]["1"]
    assert p1["calibration"]["file_text"] and p1["geometry_cfg"]["wedge_deg"] == 0.25
    assert "omega" in rec["ingest"]["meta"]["headless"]

    # 1) the calibration file is gone
    calib.unlink()
    assert ctrl.dispatch("project.open", {"path": str(out)})["ok"]
    card = win._solve_cell_tab._panels[1]
    assert card.has_calibration()
    g = card.geometry_cfg()
    assert g["Lsd"] == pytest.approx(60000.0) and g["wedge_deg"] == pytest.approx(0.25)
    crec = card.calibration_record()
    assert crec["file_text"] == p1["calibration"]["file_text"]       # survives the next save
    assert any("embedded" in r[1] for r in card.calibration_summary() if r[0] == "source")

    # 2) the file is back but edited: the analysis's own copy is loaded
    d = json.loads(p1["calibration"]["file_text"])
    d["Lsd"] = 61234.0
    calib.write_text(json.dumps(d))
    win._set_project_path(None)
    assert ctrl.dispatch("project.open", {"path": str(out)})["ok"]
    card = win._solve_cell_tab._panels[1]
    assert card.geometry_cfg()["Lsd"] == pytest.approx(60000.0)


def test_calibration_differs_rule():
    from midas_gui.tab_solve_cell import _calibration_differs
    rec = {"geometry": {"Lsd": 1.0, "BC_y": 2.0, "im_trans": [2]}}
    assert not _calibration_differs({"Lsd": 1.0, "BC_y": 2.0, "im_trans": [2]}, rec, None)
    assert _calibration_differs({"Lsd": 1.1, "BC_y": 2.0, "im_trans": [2]}, rec, None)
    assert _calibration_differs({"Lsd": 1.0, "BC_y": 2.0, "im_trans": []}, rec, None)
    # as-run tx / Wedge count: a file-loaded geometry without them differs from a run that applied them
    assert _calibration_differs({"Lsd": 1.0, "BC_y": 2.0, "im_trans": [2]}, rec, {"tx": 0.3})
    assert not _calibration_differs({"Lsd": 1.0, "BC_y": 2.0, "im_trans": [2]}, rec, {"tx": 0.0, "wedge_deg": 0.0})
