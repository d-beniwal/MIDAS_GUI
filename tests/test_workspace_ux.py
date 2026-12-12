"""Tests for the Workspace/Project UX additions (branch: workspace_ux):
the global recent-files list, the dirty-state indicator + autosave/
crash-recovery, and the read-only Project History viewer. See
.context/DECISIONS.md for the design rationale.

Qt MainWindow construction is expensive and, per this suite's own
documented flakiness (STATE.md), not safe to repeat many times in one
process. This file builds exactly ONE MainWindow (module-scoped fixture),
mirroring how the rest of the suite is run per-file-isolated.
"""
from types import SimpleNamespace

import h5py
import numpy as np
import pytest

from midas_gui import project, settings


@pytest.fixture(autouse=True)
def _platform_config_paths(monkeypatch):
    """These tests redirect the config dir through XDG_CONFIG_HOME / sys.platform;
    the suite-wide MIDAS_GUI_CONFIG_DIR override (conftest.py) would shadow that."""
    monkeypatch.delenv("MIDAS_GUI_CONFIG_DIR", raising=False)


# ── settings.py: recent-files store (no Qt) ──────────────────────────────────
def test_record_and_get_recent_roundtrip(tmp_path, monkeypatch):
    import sys
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    a = tmp_path / "a.h5"; a.write_bytes(b"")
    b = tmp_path / "b.h5"; b.write_bytes(b"")

    assert settings.get_recent("project") == []
    settings.record_recent(str(a), "project")
    settings.record_recent(str(b), "project")
    entries = settings.get_recent("project")
    assert [e["name"] for e in entries] == ["b.h5", "a.h5"]   # MRU order

    # Re-recording an existing path moves it to the front rather than
    # duplicating it.
    settings.record_recent(str(a), "project")
    entries = settings.get_recent("project")
    assert [e["name"] for e in entries] == ["a.h5", "b.h5"]

    with pytest.raises(ValueError):
        settings.record_recent(str(a), "bogus_kind")


def test_get_recent_prunes_deleted_files(tmp_path, monkeypatch):
    import sys
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    gone = tmp_path / "gone.json"
    gone.write_text("{}")
    settings.record_recent(str(gone), "workspace")
    gone.unlink()

    assert settings.get_recent("workspace") == []


def test_recent_files_capped_at_max(tmp_path, monkeypatch):
    import sys
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    paths = []
    for i in range(settings.RECENT_MAX + 5):
        p = tmp_path / f"f{i}.json"
        p.write_text("{}")
        paths.append(p)
        settings.record_recent(str(p), "workspace")

    entries = settings.get_recent("workspace")
    assert len(entries) == settings.RECENT_MAX
    # Most-recently-recorded survive; oldest are dropped.
    assert entries[0]["name"] == f"f{len(paths) - 1}.json"


# ── project.py fixture used by the ProjectHistoryDialog test ─────────────────
def _fake_result(**overrides):
    fields = dict(
        Lsd=200000.0, BC_y=1024.0, BC_z=1024.0, tx=0.0, ty=0.0, tz=0.0,
        distortion={}, pxY=200.0, pxZ=200.0,
        NrPixelsY=2048, NrPixelsZ=2048, wavelength_A=0.1729,
    )
    fields.update(overrides)
    return SimpleNamespace(**fields)


@pytest.fixture
def project_with_attempts(tmp_path):
    path = str(tmp_path / "proj.h5")
    project.create_project(path, name="fixture-project")
    project.append_calibration_attempt(
        path, "single", cfg={"calibrant": "CeO2"}, result=_fake_result(),
        loader_state={"path": None})
    project.append_integration_attempt(
        path, "single",
        inputs={"kernel": "subpixel4"},
        finished_payload={"n": 2, "profiles": np.zeros((2, 8), dtype=np.float32),
                           "r_axis_px": np.arange(8, dtype=np.float32),
                           "sigmas": np.ones((2, 8), dtype=np.float32),
                           "frame_ids": ["f0", "f1"], "out_paths": []})
    return path


# ── Qt-level tests: one shared MainWindow for the whole file ─────────────────
@pytest.fixture(scope="module")
def qapp():
    QtWidgets = pytest.importorskip("PyQt5.QtWidgets")
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture(scope="module")
def win(qapp):
    import midas_gui.app as app_mod
    return app_mod.MainWindow()


@pytest.fixture
def no_modal_dialogs(monkeypatch):
    """save_project/_apply_workspace_state end with an informational
    QMessageBox — fine interactively, but exec_() blocks forever with no
    user to click it under the offscreen QPA platform. Existing tests
    elsewhere in the suite avoid this by calling tab-level apply_project_*
    methods directly instead of the MainWindow wrappers that pop these
    dialogs (see test_project.py); the tests here need the MainWindow
    wrappers themselves, so stub the dialogs instead."""
    from PyQt5 import QtWidgets
    monkeypatch.setattr(QtWidgets.QMessageBox, "information",
                         staticmethod(lambda *a, **k: None))
    monkeypatch.setattr(QtWidgets.QMessageBox, "critical",
                         staticmethod(lambda *a, **k: None))
    return QtWidgets.QMessageBox


def test_fresh_window_is_not_dirty(win):
    """A just-built window must never report unsaved changes (the baseline
    hash is computed once, right after _build_ui, then re-taken once the
    startup loads have settled — see MainWindow.__init__/_arm_startup_rebaseline)."""
    import time
    from PyQt5 import QtWidgets
    t0 = time.time()
    while win._startup_settle_timer.isActive() and time.time() - t0 < 8:
        QtWidgets.QApplication.processEvents(); time.sleep(0.02)
    assert not win._startup_settle_timer.isActive()
    win._check_workspace_dirty()
    assert win._workspace_dirty is False
    assert win.isWindowModified() is False


def test_editing_a_field_marks_workspace_dirty(win, tmp_path, no_modal_dialogs):
    # Calibrate's own wavelength spinbox (self._wl) is a simple, always-present
    # field reflected by get_state() — editing it is enough to prove the
    # hash-diff dirty-check reacts to a real edit.
    win._cal_tab._wl.setValue(win._cal_tab._wl.value() + 0.01)

    win._check_workspace_dirty()
    assert win._workspace_dirty is True
    assert win.isWindowModified() is True

    # Saving clears the dirty flag and updates the baseline.
    save_path = str(tmp_path / "session.h5")
    project.create_project(save_path)
    win.save_project(save_path)
    assert win._workspace_dirty is False
    assert win.isWindowModified() is False
    win._check_workspace_dirty()
    assert win._workspace_dirty is False   # unchanged since the save

    win._close_project()   # leave a clean baseline for later tests


def test_autosave_tick_writes_and_is_cleared_by_save(win, tmp_path, monkeypatch):
    draft = tmp_path / "autosave" / "workspace_draft.json"
    monkeypatch.setattr(settings, "autosave_draft_path", lambda: draft)

    win._set_workspace_dirty(False)
    win._autosave_tick()
    assert not draft.exists(), "must not write a draft while not dirty"

    win._set_workspace_dirty(True)
    win._autosave_tick()
    assert draft.is_file()

    win._clear_autosave_draft()
    assert not draft.exists()


def test_maybe_offer_restore_autosave_decline_and_accept(
        win, tmp_path, monkeypatch, no_modal_dialogs):
    import json as _json
    MB = no_modal_dialogs   # the (stubbed) QMessageBox class
    draft = tmp_path / "draft.json"
    state, _errors = win._serialize_workspace()
    monkeypatch.setattr(settings, "autosave_draft_path", lambda: draft)

    # Decline: draft is discarded, nothing else about the window changes.
    draft.write_text(_json.dumps(state))
    monkeypatch.setattr(MB, "question", staticmethod(lambda *a, **k: MB.No))
    win._project_ctx.path = "/tmp/whatever.h5"
    win.maybe_offer_restore_autosave()
    assert not draft.exists()
    assert win._project_ctx.path == "/tmp/whatever.h5"

    # Accept: draft is loaded, and the open project is detached (so the
    # next Ctrl+S prompts for a real destination rather than silently
    # overwriting whichever project happened to be open).
    draft.write_text(_json.dumps(state))
    monkeypatch.setattr(MB, "question", staticmethod(lambda *a, **k: MB.Yes))
    win.maybe_offer_restore_autosave()
    assert win._project_ctx.path is None
    assert win._workspace_dirty is True
    assert not draft.exists()

    win._set_workspace_dirty(False)   # leave a clean baseline for later tests
    win._project_ctx.path = None


def test_restart_resume_draft_applies_silently_without_prompting(
        win, tmp_path, monkeypatch, no_modal_dialogs):
    """restart_app(resume=True)'s draft (written by
    _save_autosave_draft_for_restart, marked __auto_resume__) is applied by
    maybe_offer_restore_autosave immediately, with NO "Restore unsaved
    session?" confirmation — the user already opted in by clicking "Restart
    now" in _offer_restart — unlike the genuine crash-recovery draft path
    covered by test_maybe_offer_restore_autosave_decline_and_accept."""
    MB = no_modal_dialogs
    draft = tmp_path / "restart_draft.json"
    monkeypatch.setattr(settings, "autosave_draft_path", lambda: draft)

    asked = []
    monkeypatch.setattr(MB, "question",
                         staticmethod(lambda *a, **k: asked.append(True) or MB.No))

    save_path = str(tmp_path / "proj_for_restart.h5")
    project.create_project(save_path)
    win._set_project_path(save_path)

    win._save_autosave_draft_for_restart()
    assert draft.is_file()

    win._set_project_path(None)   # simulate the fresh relaunched instance
    win.maybe_offer_restore_autosave()

    assert asked == []                            # no confirmation prompt
    assert win._project_ctx.path == save_path     # restored, not left "Untitled"
    assert not draft.exists()

    win._set_project_path(None)
    win._set_workspace_dirty(False)   # leave a clean baseline for later tests


# ── Open-Project unsaved-changes guard (_confirm_ok_to_switch_project) ───────
def test_confirm_ok_to_switch_project_clean_state_is_ok(win):
    win._set_workspace_dirty(False)
    assert win._confirm_ok_to_switch_project() is True


def test_confirm_ok_to_switch_project_cancel_blocks(win, monkeypatch):
    from PyQt5 import QtWidgets
    win._set_workspace_dirty(True)
    monkeypatch.setattr(QtWidgets.QMessageBox, "question",
                         staticmethod(lambda *a, **k: QtWidgets.QMessageBox.Cancel))
    assert win._confirm_ok_to_switch_project() is False
    win._set_workspace_dirty(False)   # leave a clean baseline for later tests


def test_confirm_ok_to_switch_project_discard_clears_autosave(win, monkeypatch, tmp_path):
    from PyQt5 import QtWidgets
    draft = tmp_path / "draft.json"
    draft.write_text("{}")
    monkeypatch.setattr(settings, "autosave_draft_path", lambda: draft)
    win._set_workspace_dirty(True)
    monkeypatch.setattr(QtWidgets.QMessageBox, "question",
                         staticmethod(lambda *a, **k: QtWidgets.QMessageBox.Discard))
    assert win._confirm_ok_to_switch_project() is True
    assert not draft.exists()
    win._set_workspace_dirty(False)


def test_confirm_ok_to_switch_project_save_success_proceeds(win, monkeypatch):
    from PyQt5 import QtWidgets
    win._set_workspace_dirty(True)
    monkeypatch.setattr(QtWidgets.QMessageBox, "question",
                         staticmethod(lambda *a, **k: QtWidgets.QMessageBox.Save))
    monkeypatch.setattr(win, "_save_project_dialog", lambda: win._set_workspace_dirty(False))
    assert win._confirm_ok_to_switch_project() is True


def test_confirm_ok_to_switch_project_save_cancelled_blocks(win, monkeypatch):
    from PyQt5 import QtWidgets
    win._set_workspace_dirty(True)
    monkeypatch.setattr(QtWidgets.QMessageBox, "question",
                         staticmethod(lambda *a, **k: QtWidgets.QMessageBox.Save))
    # Simulate the user cancelling the Save/Save-As prompt raised from here.
    monkeypatch.setattr(win, "_save_project_dialog", lambda: None)
    assert win._confirm_ok_to_switch_project() is False
    win._set_workspace_dirty(False)   # leave a clean baseline for later tests


def test_open_project_dialog_aborts_when_guard_declines(win, monkeypatch):
    monkeypatch.setattr(win, "_confirm_ok_to_switch_project", lambda: False)
    called = []
    monkeypatch.setattr(win, "_open_project_selection", lambda *a, **k: called.append(True))
    win._open_project_dialog()
    assert called == []


def test_open_project_path_aborts_when_guard_declines(win, monkeypatch):
    monkeypatch.setattr(win, "_confirm_ok_to_switch_project", lambda: False)
    called = []
    monkeypatch.setattr(win, "_open_project_selection", lambda *a, **k: called.append(True))
    win._open_project_path("/tmp/whatever.h5")
    assert called == []


# ── Save Project As… : overwrite confirmation + history-scope copy ───────────
def test_save_as_dialog_declining_overwrite_aborts(win, tmp_path, monkeypatch):
    from PyQt5 import QtWidgets
    win._project_ctx.path = None
    win._set_workspace_dirty(False)

    existing = tmp_path / "existing.h5"
    project.create_project(str(existing), name="keep-me")

    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName",
                         staticmethod(lambda *a, **k: (str(existing), "")))
    monkeypatch.setattr(QtWidgets.QMessageBox, "question",
                         staticmethod(lambda *a, **k: QtWidgets.QMessageBox.No))

    win._save_project_as_dialog()

    with h5py.File(str(existing), "r") as f:
        assert f.attrs["project_name"] == "keep-me"   # untouched
    assert win._project_ctx.path is None


def test_save_as_dialog_appends_missing_extension(win, tmp_path, monkeypatch, no_modal_dialogs):
    """A bare filename with no ``.h5`` suffix (e.g. typed as "myproject"
    rather than picked via the dialog's own filter) must still land on a
    ``.h5`` file — the dialog's "MIDAS Project (*.h5)" filter doesn't force
    an extension on every platform."""
    from PyQt5 import QtWidgets
    win._project_ctx.path = None
    win._set_workspace_dirty(False)

    dest_no_ext = str(tmp_path / "myproject")
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName",
                         staticmethod(lambda *a, **k: (dest_no_ext, "")))

    win._save_project_as_dialog()

    assert win._project_ctx.path == dest_no_ext + ".h5"
    assert (tmp_path / "myproject.h5").is_file()

    win._close_project()   # leave a clean baseline for later tests


def test_save_as_dialog_copies_history_with_chosen_scope(win, tmp_path, monkeypatch, no_modal_dialogs):
    from PyQt5 import QtWidgets
    import midas_gui.dialogs as dialogs_mod

    src_path = str(tmp_path / "src.h5")
    project.create_project(src_path)
    project.append_calibration_attempt(
        src_path, "single", cfg={"mode": "one_shot"}, result=_fake_result(), loader_state={})
    win._project_ctx.path = src_path
    win._set_workspace_dirty(False)

    dest_path = str(tmp_path / "dest.h5")
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName",
                         staticmethod(lambda *a, **k: (dest_path, "")))

    class _FakeHistoryDialog:
        def __init__(self, summary, parent=None):
            self.summary = summary

        def exec_(self):
            return QtWidgets.QDialog.Accepted

        def selected_scope(self):
            return "all"

    monkeypatch.setattr(dialogs_mod, "SaveAsHistoryDialog", _FakeHistoryDialog)

    win._save_project_as_dialog()

    assert win._project_ctx.path == dest_path
    assert project.analysis_summary(dest_path) == {"calibrate": {"single": 1}}

    win._close_project()   # leave a clean baseline for later tests


def test_project_history_dialog_lists_attempts(qapp, project_with_attempts):
    from midas_gui.dialogs import ProjectHistoryDialog
    dlg = ProjectHistoryDialog(project_with_attempts)
    try:
        assert dlg._table.rowCount() == 2
        kinds = {dlg._table.item(r, 1).text() for r in range(dlg._table.rowCount())}
        assert kinds == {"Calibrate", "Batch Integrate"}
    finally:
        dlg.close()


def test_project_history_dialog_handles_empty_project(qapp, tmp_path):
    from midas_gui.dialogs import ProjectHistoryDialog
    path = str(tmp_path / "empty.h5")
    project.create_project(path)
    dlg = ProjectHistoryDialog(path)
    try:
        assert dlg._table.rowCount() == 0
    finally:
        dlg.close()


def test_project_history_dialog_lists_mask_attempts(qapp, project_with_attempts):
    from midas_gui.dialogs import ProjectHistoryDialog

    project.append_mask_attempt(
        project_with_attempts, cfg={"fields": {}}, mask=np.zeros((2, 2), dtype=np.uint8),
        loader_state={})

    dlg = ProjectHistoryDialog(project_with_attempts)
    try:
        assert dlg._table.rowCount() == 3
        kinds = {dlg._table.item(r, 1).text() for r in range(dlg._table.rowCount())}
        assert kinds == {"Calibrate", "Batch Integrate", "Mask"}
    finally:
        dlg.close()


# ── dialogs.py: ProjectContentsPicker / ProjectOpenDialog / ProjectSelectionDialog ──
def test_project_contents_picker_defaults_everything_checked(qapp, project_with_attempts):
    from midas_gui.dialogs import ProjectContentsPicker

    project.write_gui_workspace(project_with_attempts, tabs={"Mask Builder": {"fields": {}}},
                                 meta={"active_tab": "Mask Builder"})
    project.append_mask_attempt(
        project_with_attempts, cfg={"fields": {}}, mask=np.zeros((2, 2), dtype=np.uint8),
        loader_state={})

    picker = ProjectContentsPicker()
    assert picker.set_project(project_with_attempts) is True
    assert picker.has_content()

    sel = picker.selection()
    assert sel["workspace_tabs"] == ["Mask Builder"]
    assert sel["mask_ref"] is not None
    assert set(sel["calib_refs"]) == {"single"}
    assert set(sel["integrate_refs"]) == {"single"}


def test_project_contents_picker_unchecking_excludes_from_selection(qapp, project_with_attempts):
    from midas_gui.dialogs import ProjectContentsPicker

    project.write_gui_workspace(project_with_attempts, tabs={"Mask Builder": {"fields": {}}},
                                 meta={"active_tab": "Mask Builder"})

    picker = ProjectContentsPicker()
    picker.set_project(project_with_attempts)
    picker._workspace_checks["Mask Builder"].setChecked(False)
    picker._calib_rows["single"][0].setChecked(False)

    sel = picker.selection()
    assert sel["workspace_tabs"] == []
    assert "single" not in sel["calib_refs"]
    assert sel["integrate_refs"]   # untouched row still selected


def test_project_contents_picker_rejects_invalid_file(qapp, tmp_path):
    import h5py
    from midas_gui.dialogs import ProjectContentsPicker

    bad = tmp_path / "not_a_project.h5"
    with h5py.File(bad, "w") as f:
        f.create_dataset("x", data=[1, 2, 3])

    picker = ProjectContentsPicker()
    assert picker.set_project(str(bad)) is False
    assert not picker.has_content()
    assert picker.error_message() is not None


def test_save_as_history_dialog_defaults_to_all(qapp):
    from midas_gui.dialogs import SaveAsHistoryDialog

    dlg = SaveAsHistoryDialog({"mask": 2, "calibrate": {"single": 1}, "integrate": {"single": 3}})
    try:
        assert dlg.selected_scope() == "all"
    finally:
        dlg.close()


def test_save_as_history_dialog_scope_selection(qapp):
    from midas_gui.dialogs import SaveAsHistoryDialog

    dlg = SaveAsHistoryDialog({"mask": 1})
    try:
        for btn in dlg._group.buttons():
            if btn.property("scope") == "latest":
                btn.setChecked(True)
        assert dlg.selected_scope() == "latest"
        for btn in dlg._group.buttons():
            if btn.property("scope") == "none":
                btn.setChecked(True)
        assert dlg.selected_scope() == "none"
    finally:
        dlg.close()


def test_project_selection_dialog_wraps_picker_for_a_known_path(qapp, project_with_attempts):
    from midas_gui.dialogs import ProjectSelectionDialog

    dlg = ProjectSelectionDialog(project_with_attempts)
    try:
        assert dlg.has_content()
        assert dlg.error_message() is None
        sel = dlg.selection()
        assert "single" in sel["calib_refs"]
    finally:
        dlg.close()


# ── Solve Cell: single latest analysis record in the project ─────────────────
def _solve_cell_spots(n=6):
    import pandas as pd
    return pd.DataFrame({
        "panel_id": 1, "row": np.linspace(1, 50, n), "col": np.linspace(2, 60, n),
        "frame": np.linspace(0, 4, n), "loaded_frame_idx": np.arange(n) % 3,
        "omega_deg": np.linspace(0, 5, n), "two_theta_deg": np.linspace(3, 8, n),
        "qsample_x": np.linspace(0.1, 1.0, n), "qsample_y": np.linspace(0.2, 1.1, n),
        "qsample_z": np.linspace(0.3, 1.2, n), "spot_id": np.arange(n),
    })


def test_picker_history_and_save_as_dialogs_know_about_solve_cell(qapp, tmp_path):
    import pandas as pd
    from midas_gui.dialogs import (ProjectContentsPicker, ProjectHistoryDialog,
                                    SaveAsHistoryDialog)
    path = str(tmp_path / "sc.h5")
    project.create_project(path)
    project.write_solve_cell_ingest(path, meta={"summary": {"n_spots": 6}}, spots_df=_solve_cell_spots())

    picker = ProjectContentsPicker()
    assert picker.set_project(path) is True       # solve-cell-only project is openable
    assert picker.selection()["solve_cell"] is True
    picker._solve_cell_check.setChecked(False)
    assert picker.selection()["solve_cell"] is False

    dlg = ProjectHistoryDialog(path)
    try:
        assert [r["kind"] for r in dlg._rows] == ["Solve Cell"]
        dlg._table.selectRow(0)
        assert "n_spots" in dlg._detail.toPlainText()
    finally:
        dlg.deleteLater()

    assert project.analysis_summary(path)["solve_cell"] == 1
    sdlg = SaveAsHistoryDialog(project.analysis_summary(path))
    try:
        from PyQt5.QtWidgets import QLabel
        assert any("Solve Cell" in lbl.text() for lbl in sdlg.findChildren(QLabel))
    finally:
        sdlg.deleteLater()


def test_save_project_writes_solve_cell_results_and_open_restores_them(
        win, tmp_path, no_modal_dialogs):
    tab = win._solve_cell_tab
    spots = _solve_cell_spots()
    mask = np.zeros((4, 4), dtype=bool)
    tab._on_ingest_done({"spots_df": spots, "summary": {"n_spots": len(spots)},
                         "preview": {"mask": mask}})      # computed with no project open
    path = str(tmp_path / "e2e.h5")
    project.create_project(path)      # what the Save As dialog does before save_project
    try:
        win.save_project(path)
        assert project.has_solve_cell(path)           # flushed by save_project

        tab._reset_ingest_results()
        tab._spots_df = None
        tab._ingest_preview_by_panel.clear()
        # restore from the analysis alone (workspace tab not selected)
        win._open_project_selection(
            path, {"workspace_tabs": [], "solve_cell": True, "calib_refs": {}, "integrate_refs": {}})
        assert len(tab._spots_df) == len(spots)
        assert tab._ingest_preview_by_panel[1]["mask"].shape == (4, 4)

        # ...and alongside the saved workspace (which then owns the panel config)
        tab._spots_df = None
        win._open_project_selection(
            path, {"workspace_tabs": ["Solve Cell"], "solve_cell": True,
                   "calib_refs": {}, "integrate_refs": {}})
        assert len(tab._spots_df) == len(spots)

        # unchecked: the record is left alone
        tab._spots_df = None
        win._open_project_selection(
            path, {"workspace_tabs": [], "solve_cell": False, "calib_refs": {}, "integrate_refs": {}})
        assert tab._spots_df is None
    finally:
        win._set_project_path(None)


def test_solve_cell_tab_right_click_offers_about(win, monkeypatch):
    from PyQt5 import QtCore, QtWidgets
    from midas_gui import constants as C
    win.apply_tab_visibility(list(C.OPTIONAL_TABS))
    bar = win._tabs.tabBar()
    idx = win._tabs.indexOf(win._solve_cell_tab)
    assert idx >= 0
    shown = {}
    monkeypatch.setattr(win._solve_cell_tab, "show_about", lambda: shown.setdefault("about", True))
    monkeypatch.setattr(QtWidgets.QMenu, "exec_",
                        lambda menu, *a: next(x for x in menu.actions() if x.text() == "About"))
    win._on_tab_bar_context_menu(bar.tabRect(idx).center())
    assert shown.get("about") is True
    shown.clear()
    other = next(i for i in range(win._tabs.count()) if i != idx)
    win._on_tab_bar_context_menu(bar.tabRect(other).center())
    assert not shown
