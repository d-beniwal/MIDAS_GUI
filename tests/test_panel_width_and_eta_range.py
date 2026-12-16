"""Data panel never narrower than its content (Browse buttons stay visible);
Batch azimuthal range accepts -225..225."""
from __future__ import annotations

from PyQt5 import QtCore, QtWidgets

_APP = None


def _app():
    global _APP
    _APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    return _APP


def _pump(app, n=40):
    for _ in range(n):
        app.processEvents(); QtCore.QThread.msleep(10)


def test_data_panel_width_covers_browse_button():
    app = _app()
    from midas_gui import panel_toggle as pt

    def panel(minw):
        sa = QtWidgets.QScrollArea(); sa.setWidgetResizable(True)
        w = QtWidgets.QWidget(); l = QtWidgets.QHBoxLayout(w)
        e = QtWidgets.QLineEdit(); e.setMinimumWidth(minw - 60); l.addWidget(e)
        b = QtWidgets.QToolButton(); b.setText("⋯"); b.setFixedWidth(28); l.addWidget(b)
        sa.setWidget(w)
        return sa, b

    split = QtWidgets.QSplitter()
    d, btn = panel(640); c, _ = panel(300)
    for x in (d, c, QtWidgets.QWidget()):
        split.addWidget(x)
    split.resize(1500, 600); split.show(); _pump(app, 5)
    tg = pt.install_panel_toggles(split)       # no key: nothing persisted
    _pump(app)
    tg.reset_widths(); _pump(app, 10)
    vp = d.viewport()
    assert btn.mapTo(vp, QtCore.QPoint(btn.width(), 0)).x() <= vp.width()
    assert split.sizes()[0] >= 640


def test_batch_azimuth_range_is_225():
    app = _app()
    from midas_gui.tab_batch import BatchTab
    t = BatchTab()
    for w in (t._eta_min, t._eta_max):
        assert w.minimum() == -225.0 and w.maximum() == 225.0
    t._eta_min.setValue(-225.0); t._eta_max.setValue(225.0)
    assert (t._eta_min.value(), t._eta_max.value()) == (-225.0, 225.0)
