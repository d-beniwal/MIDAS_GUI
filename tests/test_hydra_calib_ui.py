"""Offscreen UI test for the Calibrate tab's Hydra page: mode wiring, panel
switching (incl. the Pick BC/Pick Ring cross-panel leak regression, same
shape as `eadb14d`'s fix for the Data Viewer's Hydra page), and Sequential/
Parallel run orchestration.

Each ``HydraCalibrationPage`` builds 1 ``PickableImageViewer`` (pg.ImageView)
plus 5 pg.PlotWidgets (4 ``ResidualBarChart`` + 1 ``HydraProfileViewer``) —
enough pyqtgraph instances per page that, per .context/DECISIONS.md's
pyqtgraph-teardown-crash entry, building one per test function reliably
segfaults the whole file's run (reproduced while writing this file: 2 tests
in, then a hard abort in teardown). Folded into just 2 test functions, each
building exactly ONE page and reusing it for every assertion, mirroring
that entry's fix for the Data Viewer's own Hydra UI tests.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

import h5py

FIXTURE_DIR = Path(__file__).resolve().parent.parent / "test_data" / "gui_synthetic" / "hydra"

# Run each test in this file in its own forked subprocess (pytest-forked):
# the pyqtgraph-teardown segfault documented above and in .context/STATE.md
# then aborts only that subprocess, reported as a normal FAILED with signal
# info, instead of crashing the whole pytest run.
pytestmark = pytest.mark.forked


_QT_LOADED = False

# Bound by _load_qt() at fixture time, declared here so static analysis
# (and the pyflakes diff in the review recipe) can still resolve them.
QtCore = QtWidgets = None
hydra_calib_page_mod = project = None
geometry_fields_from_file = HydraCalibrationPage = None
_FakeWorker = _FakeCalibrationWorker = _FakeIntegrationWorker = None
SCRATCH_DIRNAME = None


def _load_qt():
    """Import Qt, the GUI modules under test, and the QObject-subclass fakes,
    publishing them all as module globals.

    Deliberately NOT done at module level. pytest imports this module during
    collection, in the *parent* process, while pytest-forked runs each test
    in a forked child. Importing PyQt5 in the parent initialises macOS
    CoreFoundation, which a forked child may not use — every test then dies
    with SIGSEGV ("The process has forked and you cannot use this
    CoreFoundation functionality safely") before its body runs. Importing
    here means each child does its own first-time init, which is legal.

    The fakes below subclass ``QtCore.QObject``, so they cannot be defined at
    module scope either — that alone would force the import at collection
    time. See .context/STATE.md.
    """
    global _QT_LOADED
    if _QT_LOADED:
        return
    from PyQt5 import QtCore, QtWidgets
    import midas_gui.hydra_calib_page as hydra_calib_page_mod
    from midas_gui import project
    from midas_gui.helpers import geometry_fields_from_file, SCRATCH_DIRNAME
    from midas_gui.hydra_calib_page import HydraCalibrationPage

    class _FakeWorker(QtCore.QObject):
        """Shared no-op-thread shape for both CalibrationWorker and
        IntegrationWorker fakes: finishes on the next event-loop tick instead of
        a real background thread. The synthetic Hydra fixture wasn't built to
        produce enough calibrant rings for a real fit to converge (verified
        directly against midas_gui.calib — a pre-existing fixture/data
        characteristic, not a page bug), so these tests exercise the GUI's
        sequencing/routing logic rather than the fit numerics."""
        log_line = QtCore.pyqtSignal(str)
        finished = QtCore.pyqtSignal(object)
        failed = QtCore.pyqtSignal(str)

        def start(self):
            QtCore.QTimer.singleShot(0, self._finish)

        def isRunning(self) -> bool:
            return False

        def requestInterruption(self):
            pass


    class _FakeCalibrationWorker(_FakeWorker):
        def __init__(self, mode, image, dark, cfg, parent=None, bright=None, background=None,
                     bright_mode="divide"):
            super().__init__(parent)
            self._cfg = cfg

        def _finish(self):
            seed = self._cfg.get("manual_seed") or {}
            result = SimpleNamespace(
                BC_y=seed.get("BC_y", 128.0), BC_z=seed.get("BC_z", 128.0),
                Lsd=seed.get("Lsd", 1_000_000.0), wavelength_A=self._cfg["wavelength"],
                pxY=self._cfg["pxY"], pxZ=self._cfg["pxY"], NrPixelsY=256, NrPixelsZ=256,
                tx=0.0, ty=0.0, tz=0.0, distortion={}, post_residual_strain_uE=0.0)
            self.finished.emit(result)


    class _FakeIntegrationWorker(_FakeWorker):
        def __init__(self, result, image, dark, im_trans, r_bin, eta_bin, mask=None, parent=None,
                     bright=None, background=None, bright_mode="divide", weighted=True):
            super().__init__(parent)
            self._result = result

        def _finish(self):
            r_axis = np.linspace(0, 100, 50)
            profile = np.ones_like(r_axis)
            eta_axis = np.linspace(-180, 180, 36)
            cake = np.ones((len(eta_axis), len(r_axis)))
            self.finished.emit({"r_axis_px": r_axis, "profile": profile,
                                "wavelength_A": self._result.wavelength_A,
                                "lsd_um": self._result.Lsd, "px_um": self._result.pxY,
                                "cake_2d": cake, "eta_axis_deg": eta_axis})

    _QT_LOADED = True
    globals().update(
        QtCore=QtCore, QtWidgets=QtWidgets,
        hydra_calib_page_mod=hydra_calib_page_mod,
        project=project,
        geometry_fields_from_file=geometry_fields_from_file,
        SCRATCH_DIRNAME=SCRATCH_DIRNAME,
        HydraCalibrationPage=HydraCalibrationPage,
        _FakeWorker=_FakeWorker,
        _FakeCalibrationWorker=_FakeCalibrationWorker,
        _FakeIntegrationWorker=_FakeIntegrationWorker,
    )


@pytest.fixture(scope="module")
def app():
    _load_qt()
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture(autouse=True)
def _qt_teardown(app):
    yield
    app.processEvents()


@pytest.fixture()
def fixture_available():
    if not FIXTURE_DIR.exists():
        pytest.skip("test_data/gui_synthetic/hydra/ fixture not present — "
                    "run make_hydra_test_data.py")
    return FIXTURE_DIR


@pytest.fixture(autouse=True)
def _stub_workers(app, monkeypatch):   # `app` so _load_qt() has run first
    monkeypatch.setattr(hydra_calib_page_mod, "CalibrationWorker", _FakeCalibrationWorker)
    monkeypatch.setattr(hydra_calib_page_mod, "IntegrationWorker", _FakeIntegrationWorker)


def _load_and_seed(page: HydraCalibrationPage, fixture: Path):
    page._loader.set_path(str(fixture / "ge1" / "panel.ge1.h5"))
    last = None
    for n in (1, 2, 3, 4):
        g = geometry_fields_from_file(str(fixture / f"ge{n}" / f"ps_ge{n}.txt"))
        page._cards[n].seed_from_geometry(g)
        last = g
    page._wl.setValue(last["wavelength_A"])
    page._pxY.setValue(last["pxY"])


def _pump(app, condition, max_iters=200):
    for _ in range(max_iters):
        if condition():
            return True
        app.processEvents()
    return False


def test_hydra_calib_page_wiring_and_pick_isolation(app, fixture_available, tmp_path, monkeypatch):
    """Toolbar has no Composite button, siblings load correctly, and Pick
    BC/Pick Ring in-progress state on the shared viewer is cleared when the
    active panel switches (the eadb14d regression shape)."""
    page = HydraCalibrationPage()
    assert "composite" not in page._toolbar._buttons
    _load_and_seed(page, fixture_available)
    assert set(page._loader.siblings()) == {1, 2, 3, 4}

    page._toolbar.set_current("ge1")
    page._img_view._ring_pts.append((1.0, 2.0))
    page._toolbar.set_current("ge2")
    assert page._img_view._ring_pts == []
    assert page._active_card.panel_number == 2

    # "Use manual seed" / "Feed result back to seed" are one shared choice
    # across all 4 panels; the seed VALUES stay independent (already set
    # per-panel above by _load_and_seed via seed_from_geometry).
    for card in page._cards.values():
        assert card._manual_seed_check.isChecked()   # seed_from_geometry sets it
    page._cards[2]._manual_seed_check.setChecked(False)
    assert all(not page._cards[n]._manual_seed_check.isChecked() for n in (1, 2, 3, 4))
    page._cards[3]._manual_seed_check.setChecked(True)
    assert all(page._cards[n]._manual_seed_check.isChecked() for n in (1, 2, 3, 4))
    # The synthetic fixture's ps_ge{1..4}.txt files share one nominal BC by
    # design; give each panel a distinct seed value here to prove the shared
    # checkbox above didn't also link the VALUE fields.
    page._all_same.setChecked(False)   # default-on: would copy the active panel's seed to all
    for n in (1, 2, 3, 4):
        page._cards[n]._seed_bcy.setValue(100.0 + n)
    bcs = {n: page._cards[n]._seed_bcy.value() for n in (1, 2, 3, 4)}
    assert len(set(bcs.values())) == 4, "seed VALUES must stay independent per panel"

    page._cards[4]._feedback_check.setChecked(False)
    assert all(not page._cards[n]._feedback_check.isChecked() for n in (1, 2, 3, 4))

    # "Feed result back to seed" must only promote parameters that were
    # actually refined in that fit — an unrefined one (tx, held fixed) must
    # never get silently locked in as the next run's seed (the
    # connoly_oct26 Hydra bug: tx ended up locked at a different nonsense
    # value per panel this way — see .context/DECISIONS.md).
    for card in page._cards.values():
        card._feedback_check.setChecked(True)
    card1 = page._cards[1]
    for cb in card1._seed_enables:
        cb.setChecked(False)
    # tx is a fixed per-panel input (hydra.HYDRA_PANEL_TX): it re-ticks itself,
    # so the seed is never "fully automatic" on a Hydra panel.
    assert card1._seed_en_tx.isChecked()
    assert page._seed_status_lbl.text().split(":")[-1].strip() == "tx"
    stale_tx = card1._seed_tx.value()
    assert stale_tx == pytest.approx(300.0)
    fake_result = SimpleNamespace(
        Lsd=3_227_008.5, BC_y=2265.66, BC_z=2080.73,
        tx=180.0, ty=-5.2542, tz=24.4086, distortion={},
        wavelength_A=0.15381, pxY=200.0, pxZ=200.0,
        NrPixelsY=2048, NrPixelsZ=2048)
    refine = {"Lsd": True, "BC": True, "ty": True, "tz": True, "tx": False}
    card1.on_result(fake_result, refine=refine)
    assert card1._seed_en_tx.isChecked()           # fixed, always seeded
    assert card1._seed_tx.value() == pytest.approx(stale_tx)   # NOT the result's 180
    assert card1._seed_en_lsd.isChecked() and card1._seed_en_bc.isChecked()
    assert card1._seed_lsd.value() == pytest.approx(3227.0085, rel=1e-6)

    # The always-visible seed-status banner reflects the shared enable state
    # without anyone opening the Manual seed… dialog.
    text = page._seed_status_lbl.text()
    tokens = [t.strip() for t in text.split(":")[-1].split(",")]
    assert {"BC", "Lsd", "ty", "tz", "tx"} <= set(tokens)

    # A stored/replayed result (display_stored_result's call shape — no
    # `refine`) must never promote anything, even with feedback checked.
    for cb in card1._seed_enables:
        cb.setChecked(False)
    card1.on_result(fake_result)
    assert [cb.isChecked() for cb in card1._seed_enables] == [False, False, True, False, False]
    assert page._seed_status_lbl.text().split(":")[-1].strip() == "tx"

    # Radially-adaptive threshold: toggling enables the curve editor, and
    # _calib_image_for uses the CALLED panel's own BC, not a shared one.
    assert page._thr_editor.isEnabled() is False
    page._thr_check.setChecked(True)
    assert page._thr_editor.isEnabled() is True

    img = np.full((60, 60), 5.0, dtype=np.float32)
    page._thr_editor.set_domain(50.0)
    page._thr_editor.set_points([0.0, 5.0], [10.0, 0.0])
    page._cards[1]._seed_bcy.setValue(10.0); page._cards[1]._seed_bcz.setValue(10.0)
    page._cards[2]._seed_bcy.setValue(50.0); page._cards[2]._seed_bcz.setValue(50.0)
    out1 = page._calib_image_for(img, 1)
    out2 = page._calib_image_for(img, 2)
    assert out1[10, 10] == 0.0 and out1[50, 50] == 5.0
    assert out2[50, 50] == 0.0 and out2[10, 10] == 5.0
    page._thr_check.setChecked(False)

    # Pick BC / Pick Ring on a panel set its BC value but must not activate
    # that panel's Manual-seed "Beam centre" checkbox (the user must tick it
    # themselves — see .context/DECISIONS.md). Explicitly cleared here since
    # the bulk-checkbox exercise above left it ticked.
    card2 = page._cards[2]
    card2._seed_en_bc.setChecked(False)
    assert card2._seed_en_bc.isChecked() is False
    style_before = card2._seed_summary_lbl.styleSheet()
    card2._on_bc_picked(77.0, 88.0)
    assert card2._seed_bcy.value() == pytest.approx(77.0)
    assert card2._seed_bcz.value() == pytest.approx(88.0)
    assert card2._seed_en_bc.isChecked() is False
    assert card2._seed_summary_lbl.styleSheet() == style_before

    card2._on_ring_fit_bc(5.0, 6.0, 20.0)
    assert card2._seed_bcy.value() == pytest.approx(5.0)
    assert card2._seed_bcz.value() == pytest.approx(6.0)
    assert card2._seed_en_bc.isChecked() is False
    assert card2._seed_summary_lbl.styleSheet() == style_before

    # Refine "Limits": always-on crystalline tolerance windows, matching
    # tab_calibrate.CalibrationTab's own _LIMIT_ROWS_XTAL rows — previously
    # entirely absent from this page (see .context/DECISIONS.md).
    from midas_gui.calib import tol_defaults
    assert set(page._limit_widgets) == {"Lsd", "BC_y", "ty", "wavelength_A", "distortion"}
    d = tol_defaults()
    spin, combo = page._limit_widgets["Lsd"]
    assert spin.value() == pytest.approx(d["tolLsd"] / 1000.0)
    assert combo.currentText() == "mm"
    spin, combo = page._limit_widgets["BC_y"]
    assert spin.value() == pytest.approx(d["tolBC"]) and combo.currentText() == "px"
    # At defaults, every panel's run stays on the plain (unbounded-override)
    # path — only an actual edit should force the bounded one.
    assert page._crystalline_tols(page._cards[1]) is None
    page._limit_widgets["Lsd"][0].setValue(5.0)   # mm, half the backend default
    page._limit_widgets["Lsd"][1].setCurrentText("mm")
    tols = page._crystalline_tols(page._cards[1])
    assert tols is not None and tols["tolLsd"] == pytest.approx(5000.0)
    # Centred on the PANEL's own seed, not a page-wide one: BC_y uses a "%"
    # window here, so two panels with different seed BCs get different tols.
    page._limit_widgets["BC_y"][1].setCurrentText("%")
    page._limit_widgets["BC_y"][0].setValue(10.0)   # 10%
    page._cards[1]._seed_bcy.setValue(100.0)
    page._cards[2]._seed_bcy.setValue(200.0)
    t1 = page._crystalline_tols(page._cards[1])["tolBC"]
    t2 = page._crystalline_tols(page._cards[2])["tolBC"]
    assert t1 == pytest.approx(10.0) and t2 == pytest.approx(20.0)
    cfg = page._build_cfg(page._cards[1])
    assert cfg["tols"] == page._crystalline_tols(page._cards[1])

    # Round-trips through project get_state/set_state like any other field.
    state = page.get_state()
    assert {"limit_Lsd_val", "limit_Lsd_unit", "limit_BC_y_val"} <= set(state["fields"])
    page2 = HydraCalibrationPage()
    page2.set_state(state)
    assert page2._limit_widgets["Lsd"][0].value() == pytest.approx(5.0)
    assert page2._limit_widgets["BC_y"][1].currentText() == "%"

    # Positioning: same column order as single-detector Calibrate -- Pipeline,
    # Define experiment (Transforms live there), Threshold, Projection, then ONE
    # "Parameters" card holding the table and the per-panel seed footer stack.
    # Also confirms Working dir/Run/Save are NOT in the scrollable column at
    # all (they're in the fixed footer).
    scroll = page.findChild(QtWidgets.QScrollArea)
    widgets = [scroll.widget().layout().itemAt(i).widget()
              for i in range(scroll.widget().layout().count())]
    widgets = [w for w in widgets if w is not None]
    titles = [w.title() for w in widgets if isinstance(w, QtWidgets.QGroupBox)]
    order = [next(i for i, t in enumerate(titles) if t.startswith(k))
             for k in ("Pipeline", "Define experiment", "Radially adaptive",
                       "Projection", "Parameters", "Advanced")]
    assert order == sorted(order), titles
    assert not any(t.startswith(("Mean of frames", "Refine parameters",
                                 "Initial seed", "Transforms", "Detector &"))
                   for t in titles), titles
    params = next(w for w in widgets if isinstance(w, QtWidgets.QGroupBox)
                  and w.title().startswith("Parameters"))
    assert params.isAncestorOf(page._card_stack) and params.isAncestorOf(page._param_table)
    det = next(w for w in widgets if isinstance(w, QtWidgets.QGroupBox)
               and w.title() == "Define experiment")
    for cb in (page._tf_flip_y, page._tf_flip_z, page._tf_transp):
        assert det.isAncestorOf(cb)         # ONE Transforms row for all panels
    assert det.isAncestorOf(page._load_calib_btn) and det.isAncestorOf(page._from_view_btn)
    assert page._run_btn not in widgets and page._out_ed not in widgets

    # _calib_siblings (the Load-All naming resolver, inverse of
    # _panel_tagged_path): only matches the Save All/Save Current Panel
    # ``_ge<N>`` convention, and only returns files that actually exist.
    sib_dir = tmp_path / "calib_siblings"; sib_dir.mkdir()
    import json
    for n in (1, 2, 3, 4):
        (sib_dir / f"run_ge{n}.instr.json").write_text(json.dumps(
            {"wavelength_A": 0.17, "Lsd": 3_300_000.0 + n,
             "BC_y": 2000.0 + n, "BC_z": 2100.0 + n, "pxY": 200.0,
             "NrPixelsY": 2048, "NrPixelsZ": 2048}))
    found = hydra_calib_page_mod._calib_siblings(sib_dir / "run_ge2.instr.json")
    assert set(found) == {1, 3, 4}
    assert found[1] == sib_dir / "run_ge1.instr.json"
    (sib_dir / "run_ge4.instr.json").unlink()
    assert set(hydra_calib_page_mod._calib_siblings(sib_dir / "run_ge2.instr.json")) == {1, 3}
    assert hydra_calib_page_mod._calib_siblings(sib_dir / "unrelated_name.json") == {}

    # Picking a calibration file for ONE panel (via the existing "Load
    # calibration file…" button) cascades to seed the sibling panels too,
    # resolved the same way — mirroring how picking any one ge1-4 raw-data
    # file already auto-discovers the other 3 panels' data.
    (sib_dir / "run_ge4.instr.json").write_text(json.dumps(
        {"wavelength_A": 0.17, "Lsd": 3_300_004.0,
         "BC_y": 2004.0, "BC_z": 2104.0, "pxY": 200.0,
         "NrPixelsY": 2048, "NrPixelsZ": 2048}))
    monkeypatch.setattr(
        QtWidgets.QFileDialog, "getOpenFileName",
        staticmethod(lambda *a, **k: (str(sib_dir / "run_ge2.instr.json"), "")))
    page._cards[2]._load_calib_file()
    for n in (1, 2, 3, 4):
        assert page._cards[n]._seed_bcy.value() == pytest.approx(2000.0 + n)
        assert page._cards[n]._seed_bcz.value() == pytest.approx(2100.0 + n)

    # Picking a file that doesn't follow the _ge<N> convention only loads
    # that one panel — no error, no change to the others.
    lone = tmp_path / "lone_calibration.json"
    lone.write_text(json.dumps(
        {"wavelength_A": 0.17, "Lsd": 9_000_000.0, "BC_y": 9.0, "BC_z": 9.0, "pxY": 200.0,
         "NrPixelsY": 2048, "NrPixelsZ": 2048}))
    other_bcs_before = {n: page._cards[n]._seed_bcy.value() for n in (1, 3, 4)}
    monkeypatch.setattr(
        QtWidgets.QFileDialog, "getOpenFileName",
        staticmethod(lambda *a, **k: (str(lone), "")))
    page._cards[2]._load_calib_file()
    assert page._cards[2]._seed_bcy.value() == pytest.approx(9.0)
    for n in (1, 3, 4):
        assert page._cards[n]._seed_bcy.value() == pytest.approx(other_bcs_before[n])

    # import_from_viewer must say plainly when there was nothing to pull
    # (the Data Viewer's Hydra page not having loaded anything yet), rather
    # than unconditionally logging success.
    log_before = page._log.toPlainText()
    page.import_from_viewer({})
    new_text = page._log.toPlainText()[len(log_before):]
    assert "nothing loaded" in new_text.lower()
    assert "imported from data viewer" not in new_text.lower()


def test_hydra_calib_run_orchestration_and_results_switching(app, fixture_available, tmp_path, monkeypatch):
    """Sequential run: independent per-panel BCs. Parallel run: all 4
    workers started up-front. Results/Ring-Residuals tabs switch with the
    active panel. All against ONE page instance (see module docstring).
    Also verifies each panel's completed run is logged to a project file
    when one is open (FAIR provenance — see midas_gui/project.py)."""
    page = HydraCalibrationPage()
    proj_path = str(tmp_path / "proj.h5")
    project.create_project(proj_path)
    page.set_project_context(project.ProjectContext())
    page._project_ctx.path = proj_path
    _load_and_seed(page, fixture_available)
    # Pin the working directory rather than leaning on whatever the autofill
    # ladder derives from the fixture tree — this test is about scratch
    # separation, not about where the default comes from.
    work = tmp_path / "wd"
    work.mkdir()
    page._out_ed.setText(str(work))
    # The synthetic fixture's ps_ge{1..4}.txt files all share the same
    # nominal BC (128, 128) by design (built for geometry/composite tests,
    # not distinct panel positions) — give each panel a distinct seed BC
    # here so the fake worker's echoed-back result can actually distinguish
    # "routed to the right panel" from "coincidentally identical seed data".
    for n in (1, 2, 3, 4):
        page._cards[n]._seed_bcy.setValue(100.0 + n)
        page._cards[n]._seed_bcz.setValue(100.0 + n)

    # No fitted panels yet — Save All starts disabled.
    assert not page._save_all_json_btn.isEnabled()
    assert not page._save_all_ps_btn.isEnabled()

    page._run_mode_combo.setCurrentIndex(0)   # Sequential
    page._run_all()
    ok = _pump(app, lambda: not page._workers and not page._pending_panels)
    assert ok, "sequential run did not complete"
    results = {n: page._cards[n].result for n in (1, 2, 3, 4)}
    assert all(r is not None for r in results.values())
    bcs = {n: (r.BC_y, r.BC_z) for n, r in results.items()}
    assert len(set(bcs.values())) > 1, "panels should not all share the same fitted BC"
    assert page._run_btn.isEnabled() and not page._abort_btn.isEnabled()

    # Save All: one file per panel with a fitted result, named <stem>_ge<N>,
    # matching CalibrationTab's always-visible Save footer but producing a
    # separate file per panel rather than one combined file.
    assert page._save_all_json_btn.isEnabled() and page._save_all_ps_btn.isEnabled()
    json_dir = tmp_path / "out_json"; json_dir.mkdir()
    monkeypatch.setattr(QtWidgets.QFileDialog, "getExistingDirectory",
                        staticmethod(lambda *a, **k: str(json_dir)))
    monkeypatch.setattr(QtWidgets.QMessageBox, "information", staticmethod(lambda *a, **k: None))
    page._save_all_json()
    stem = page._default_save_stem()
    for n in (1, 2, 3, 4):
        assert (json_dir / f"{stem}_ge{n}.instr.json").is_file()

    class _FakeSaveDlg:
        def __init__(self, parent=None, default_out=""):
            self._out = default_out
        def exec_(self):
            return QtWidgets.QDialog.Accepted
        def out_path(self):
            return self._out
        def template_path(self):
            return ""

    monkeypatch.setattr(hydra_calib_page_mod, "_SaveParamstestDialog", _FakeSaveDlg)
    page._save_all_paramstest()
    base = Path(page._default_save_path(".instr.txt"))
    for n in (1, 2, 3, 4):
        assert hydra_calib_page_mod._panel_tagged_path(base, n).is_file()

    # Save Current Panel: overwrites ONLY the active panel's own file, in the
    # same _ge<N>-tagged location as the Save All runs just above, without
    # touching the other 3 panels' files on disk.
    assert page._toolbar.current() == "ge1"   # default — never changed above
    assert page._save_cur_json_btn.isEnabled() and page._save_cur_ps_btn.isEnabled()
    other_json_mtimes = {n: (json_dir / f"{stem}_ge{n}.instr.json").stat().st_mtime
                         for n in (2, 3, 4)}
    other_ps_mtimes = {n: hydra_calib_page_mod._panel_tagged_path(base, n).stat().st_mtime
                       for n in (2, 3, 4)}
    cur_json_path = json_dir / f"{stem}_ge1.instr.json"
    cur_json_path.unlink()
    save_calls = []
    monkeypatch.setattr(
        QtWidgets.QFileDialog, "getSaveFileName",
        staticmethod(lambda *a, **k: (save_calls.append(a), (str(cur_json_path), ""))[1]))
    page._save_current_json()
    assert cur_json_path.is_file()
    # The dialog's offered default matches Save All's own dir + naming.
    assert save_calls[0][2] == str(cur_json_path)
    for n in (2, 3, 4):
        assert (json_dir / f"{stem}_ge{n}.instr.json").stat().st_mtime == other_json_mtimes[n]

    cur_ps_path = hydra_calib_page_mod._panel_tagged_path(base, 1)
    cur_ps_path.unlink()
    page._save_current_paramstest()
    assert cur_ps_path.is_file()
    for n in (2, 3, 4):
        assert hydra_calib_page_mod._panel_tagged_path(base, n).stat().st_mtime == other_ps_mtimes[n]

    # Switching the active panel toggles which one "Save Current Panel"
    # targets, and disables it again for an unfitted panel.
    page._cards[1].result = None
    page._toolbar.set_current("ge2")   # leave ge1 first so the switch back is a real transition
    page._toolbar.set_current("ge1")
    assert not page._save_cur_json_btn.isEnabled()
    page._toolbar.set_current("ge3")
    assert page._save_cur_json_btn.isEnabled()

    with h5py.File(proj_path, "r") as f:
        for n in (1, 2, 3, 4):
            att = f[f"analysis/calibrate/ge{n}/attempt_0001"]
            assert att.attrs["BC_y"] == pytest.approx(bcs[n][0])
    for n in (1, 2, 3, 4):
        assert getattr(results[n], "_project_attempt_ref", None) == f"/analysis/calibrate/ge{n}/attempt_0001"

    # Each panel's completed integration (fired from _on_done, one event-loop
    # tick after the calibration itself) also populates its own Eta vs R
    # cake view (built from IntegrationWorker's return_cake=True output).
    ok = _pump(app, lambda: not page._int_workers)
    assert ok, "integration did not complete for all panels"
    for n in (1, 2, 3, 4):
        assert page._cake_views[n]._cake is not None

    page._toolbar.set_current("ge1")
    assert page._results_stack.currentWidget() is page._cards[1].results_widget
    assert page._resid_stack.currentWidget() is page._cards[1].residual_chart
    assert page._cake_stack.currentWidget() is page._cake_views[1]
    page._toolbar.set_current("ge3")
    assert page._results_stack.currentWidget() is page._cards[3].results_widget
    assert page._resid_stack.currentWidget() is page._cards[3].residual_chart
    assert page._cake_stack.currentWidget() is page._cake_views[3]

    for n in (1, 2, 3, 4):
        page._cards[n].result = None
    page._run_mode_combo.setCurrentIndex(1)   # Parallel
    page._run_all()
    assert len(page._workers) == 4, "parallel mode should start every panel at once"
    ok = _pump(app, lambda: not page._workers and not page._pending_panels)
    assert ok, "parallel run did not complete"
    assert all(page._cards[n].result is not None for n in (1, 2, 3, 4))
    # Four workers in flight against one working directory: every file the
    # backend writes there is generically named (residual_corr.bin,
    # calibration.json), so a shared scratch folder is a race. Each panel gets
    # its own leaf, and all four sit under the one run folder inside
    # .midas_scratch/ so the run is still deletable as a unit.
    scratches = {n: Path(page._last_cfgs[n]["scratch_dir"]) for n in (1, 2, 3, 4)}
    assert len(set(scratches.values())) == 4
    assert len({d.parent for d in scratches.values()}) == 1
    # "tols" rides along on every panel's cfg (None at backend defaults,
    # which this run never touched).
    assert all(page._last_cfgs[n]["tols"] is None for n in (1, 2, 3, 4))
    assert all(d.parent.parent == work / SCRATCH_DIRNAME
               for d in scratches.values())

    with h5py.File(proj_path, "r") as f:
        for n in (1, 2, 3, 4):
            grp = f[f"analysis/calibrate/ge{n}"]
            assert set(grp.keys()) == {"attempt_0001", "attempt_0002"}
            assert grp.attrs["latest"] == "attempt_0002"
