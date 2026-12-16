"""A worker whose ``finished`` slot drops its own reference must not abort Qt.

Workers here declare ``finished = pyqtSignal(...)``, shadowing
``QThread.finished``; it is emitted from inside ``run()``. The slot then sets
``self._worker = None`` while the thread is still running, and Qt aborts with
"QThread: Destroyed while thread is still running". ``thread_keepalive`` holds
every started QThread until the real finished() so that is harmless.

The abort kills the interpreter, so the scenario runs in a subprocess.
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = str(Path(__file__).resolve().parent.parent)

SCENARIO = textwrap.dedent('''
    import os, sys, time, gc
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    INSTALL = sys.argv[1] == "install"
    sys.path.insert(0, sys.argv[2])
    from midas_gui import thread_keepalive
    thread_keepalive.install()
    if not INSTALL:                       # undo it to reproduce the old crash
        from midas_gui import thread_keepalive as tk
        tk.uninstall()
    from PyQt5 import QtCore, QtWidgets
    app = QtWidgets.QApplication([])

    class Worker(QtCore.QThread):
        finished = QtCore.pyqtSignal(object)      # shadows QThread.finished
        def run(self):
            self.finished.emit(1)
            time.sleep(0.001)                     # thread still alive after the emit

    CYCLES = 400

    class Holder(QtCore.QObject):
        n = 0
        def go(self):
            self.w = Worker()
            self.w.finished.connect(self.on_done)
            self.w.start()
        def on_done(self, _):
            self.w = None                         # drop the last reference
            Holder.n += 1
            if Holder.n < CYCLES:
                QtCore.QTimer.singleShot(0, self.go)
            else:
                app.quit()

    h = Holder(); h.go()
    app.exec_()
    from midas_gui import thread_keepalive as tk
    assert Holder.n == CYCLES
    if INSTALL:
        t0 = time.time()
        while tk._PARKED and time.time() - t0 < 5:
            app.processEvents(); time.sleep(0.01)
        assert not tk._PARKED, "registry leaked a finished thread"
    print("OK")
''')


def _run(mode):
    return subprocess.run([sys.executable, "-c", SCENARIO, mode, ROOT],
                          capture_output=True, text=True, timeout=60)


def test_dropping_reference_in_finished_slot_does_not_abort():
    r = _run("install")
    assert r.returncode == 0 and "OK" in r.stdout, r.stdout + r.stderr


def test_scenario_really_crashes_without_keepalive():
    """Guards the guard: the scenario must reproduce the original abort."""
    r = _run("plain")
    assert r.returncode != 0
    assert "Destroyed while thread is still running" in r.stderr


def test_thread_dropped_while_running_is_parked_then_released():
    import time
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt5 import QtCore, QtWidgets
    from midas_gui import thread_keepalive as tk
    tk.install()
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    class Slow(QtCore.QThread):
        def run(self):
            time.sleep(0.3)

    th = Slow()
    th.start()
    del th                                   # last reference dropped while running
    assert any(isinstance(t, Slow) for t in tk.live_threads())
    t0 = time.time()
    while any(isinstance(t, Slow) for t in tk._PARKED) and time.time() - t0 < 5:
        app.processEvents(); time.sleep(0.01)
    assert not any(isinstance(t, Slow) for t in tk._PARKED)


def test_finished_thread_is_not_retained():
    """The normal case must keep ordinary object lifetimes (nothing parked)."""
    import time, weakref
    from PyQt5 import QtCore, QtWidgets
    from midas_gui import thread_keepalive as tk
    tk.install()
    QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    class Quick(QtCore.QThread):
        def run(self):
            pass

    th = Quick()
    th.start()
    th.wait()
    ref = weakref.ref(th)
    del th
    assert ref() is None
    assert not any(isinstance(t, Quick) for t in tk._PARKED)


def test_main_thread_wrapper_is_never_parked_or_waited_on():
    """A throw-away wrapper of the GUI thread must not be parked (it is always
    'running') and is recognised so shutdown skips it."""
    import gc
    from PyQt5 import QtCore, QtWidgets
    from midas_gui import thread_keepalive as tk
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    tk.install()
    before = len(tk._PARKED)
    obj = QtCore.QObject()
    th = obj.thread()
    assert tk.is_gui_thread(th)
    del th
    gc.collect()
    assert len(tk._PARKED) == before
    assert not tk.is_gui_thread(QtCore.QThread())
