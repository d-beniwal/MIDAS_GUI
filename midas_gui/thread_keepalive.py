"""Never let a still-running ``QThread`` be destroyed.

The bug this prevents
---------------------
Qt aborts the whole process with ``QThread: Destroyed while thread is still
running`` if a ``QThread`` object is destroyed before its thread has exited.

Nearly every worker in :mod:`midas_gui.workers` declares its own
``finished = pyqtSignal(...)``, which **shadows** ``QThread.finished``. That
custom signal is emitted from inside ``run()``. The GUI slot connected to it
typically does ``self._worker = None`` (or starts the next worker into the
same attribute). The only remaining reference is then the executing
``run()`` frame, so when ``run()`` returns the wrapper is deallocated *on the
worker thread itself* and ``~QThread`` runs while that very thread is still
running. It only fires when the GUI thread wins a very narrow race, which is
why it shows up "randomly" while a user browses frames (every browse step
starts a worker) and more often on a busy or I/O-slow machine.

The fix
-------
:func:`install` gives ``QThread`` a ``__del__`` that runs just before the
wrapper is destroyed. If the thread is still running it *parks* the wrapper
(resurrects it) in a registry, and a GUI-thread timer releases it once the
thread has really stopped -- so the destructor then runs on the GUI thread,
never on the worker. A thread that has already stopped is untouched: nothing
is retained, so object lifetimes (windows, VTK render windows, ...) are
exactly as before in the normal case.

Rejected designs: holding *every* started thread (delays destruction of whole
window graphs a worker's bound methods reference, which crashed VTK teardown
in long test runs), and releasing from a queued ``QThread.finished`` slot via
``sender()`` (a use-after-free when the sender is deleted first).
"""
from __future__ import annotations

from PyQt5 import QtCore, sip

_PARKED: list = []
_reaper = None
_installed = False

_POLL_MS = 50


class _Reaper(QtCore.QObject):
    """Lives in the GUI thread; releases parked threads once they stopped."""

    def __init__(self):
        super().__init__()
        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(_POLL_MS)
        self._timer.timeout.connect(self.sweep)

    @QtCore.pyqtSlot()
    def ensure_running(self) -> None:
        if _PARKED and not self._timer.isActive():
            self._timer.start()

    @QtCore.pyqtSlot()
    def sweep(self) -> None:
        sweep()
        if not _PARKED:
            self._timer.stop()


def is_gui_thread(thread) -> bool:
    """True when ``thread`` wraps the application's main (GUI) thread.

    PyQt hands out throw-away wrappers of the main thread's QThread (e.g.
    from ``obj.thread()``). It is always "running", so it must never be
    parked or interrupted/waited on: parking it never ends, and waiting on it
    from the GUI thread prints "Thread tried to wait on itself"."""
    try:
        app = QtCore.QCoreApplication.instance()
        if app is None or sip.isdeleted(thread):
            return False
        return sip.unwrapinstance(thread) == sip.unwrapinstance(app.thread())
    except (RuntimeError, TypeError):
        return False


def _finished(thread) -> bool:
    """True when ``thread`` can no longer be running (or no longer exists)."""
    try:
        return sip.isdeleted(thread) or not thread.isRunning()
    except RuntimeError:
        return True


def sweep() -> None:
    """Release every parked thread that has stopped (GUI thread)."""
    for t in list(_PARKED):
        if _finished(t):
            try:
                _PARKED.remove(t)
            except ValueError:
                pass


def live_threads() -> list:
    """Parked threads that are still running (for shutdown)."""
    return [t for t in list(_PARKED) if not _finished(t) and not is_gui_thread(t)]


def _qthread_del(self) -> None:
    try:
        if sip.isdeleted(self) or not self.isRunning():
            return                       # safe to destroy: nothing to do
    except RuntimeError:
        return
    if is_gui_thread(self):
        return                           # the main thread's wrapper: nothing to protect
    _PARKED.append(self)                 # resurrect; destroyed later, on the GUI thread
    if _reaper is not None:
        # May run on the worker thread: queue the timer start to the GUI thread.
        QtCore.QMetaObject.invokeMethod(_reaper, "ensure_running",
                                        QtCore.Qt.QueuedConnection)


def install() -> None:
    """Patch ``QThread.__del__`` once (call from the GUI thread)."""
    global _installed, _reaper
    if _installed:
        return
    _reaper = _Reaper()                  # created in (and living in) the GUI thread
    QtCore.QThread.__del__ = _qthread_del
    _installed = True


def uninstall() -> None:
    """Remove the patch (test-only: reproduces the original abort)."""
    global _installed
    if not _installed:
        return
    try:
        del QtCore.QThread.__del__
    except AttributeError:
        pass
    _installed = False
