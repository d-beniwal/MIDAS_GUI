"""Calibrate tab: the "Panel Shifts" tab (present only for a module-shift fit)
and the Multi-panel card staying expanded when a project restores it ticked."""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from midas_gui.tab_calibrate import CalibrationTab


_APP = None


@pytest.fixture(scope="module")
def tab():
    from PyQt5 import QtWidgets
    global _APP
    _APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    t = CalibrationTab()
    yield t


def _tabs(t):
    b = t._bot_tabs
    return [b.tabText(i) for i in range(b.count())]


def _result():
    dyz = np.array([[0, 0], [0.3, -0.2], [-0.25, 0.1], [0.15, 0.35]], float)
    return SimpleNamespace(
        panel_layout=dict(n_y=2, n_z=2, sy=30, sz=20, gap_y=2, gap_z=2),
        _panel_unpacked={"panel_delta_yz": dyz.tolist(),
                         "panel_delta_theta": [0, 0.1, -0.2, 0.0]},
        panel_shifts_path=None, fix_panel_id=0)


def test_panel_shifts_tab_appears_and_hides(tab):
    assert "Panel Shifts" not in _tabs(tab)
    tab._refresh_panel_shifts_tab(_result())
    names = _tabs(tab)
    assert names.index("Results") < names.index("Panel Shifts") < names.index("Log")
    t = tab._ps_table
    assert t.rowCount() == 4
    assert t.item(1, 3).text() == "+0.3000" and t.item(1, 4).text() == "-0.2000"
    assert t.item(2, 6).text() == "-0.2000"
    assert t.item(3, 1).text() == "1" and t.item(3, 2).text() == "1"   # id 3 = iy1, iz1
    tab._refresh_panel_shifts_tab(SimpleNamespace(panel_layout=None))
    assert "Panel Shifts" not in _tabs(tab)


def test_multipanel_card_expanded_after_restore(tab):
    from midas_gui.helpers import apply_dict_to_widgets
    tab._panel_grp.setChecked(False)
    apply_dict_to_widgets({"panel_grp": tab._panel_grp}, {"panel_grp": True})
    assert tab._panel_grp.isChecked()
    assert not tab._pn_y.isHidden()
    apply_dict_to_widgets({"panel_grp": tab._panel_grp}, {"panel_grp": False})
    assert tab._pn_y.isHidden()


def test_bottom_tabs_shrinkable_and_collapsible(tab):
    tab.resize(1500, 900); tab.show()
    from PyQt5 import QtWidgets
    QtWidgets.QApplication.processEvents()
    b = tab._bot_tabs
    for i in range(b.count()):              # visit every page, as a user would
        b.setCurrentIndex(i); QtWidgets.QApplication.processEvents()
    assert b.minimumSizeHint().height() < 60
    sp = tab._right_split
    sp.setSizes([800, 60]); QtWidgets.QApplication.processEvents()
    assert sp.sizes()[1] <= 70                       # not stuck at ~290
    sp.setSizes([600, 300])
    tab._toggle_bottom_tabs()
    assert tab._bottom_is_collapsed() and tab._bot_toggle_btn.text() == "+"
    tab._toggle_bottom_tabs()
    assert not tab._bottom_is_collapsed() and sp.sizes()[1] > 150
    assert tab._bot_toggle_btn.text() == "—"


def test_panel_shifts_button_enabled_with_result(tab):
    tab._refresh_panel_shifts_tab(SimpleNamespace(panel_layout=None))
    assert not tab._panel_shifts_btn.isEnabled()
    tab._refresh_panel_shifts_tab(_result())
    assert tab._panel_shifts_btn.isEnabled()
    t = tab._new_panel_shift_table()
    from PyQt5 import QtWidgets
    lbl = QtWidgets.QLabel()
    assert tab._fill_panel_shift_table(t, lbl, _result()) and t.rowCount() == 4
