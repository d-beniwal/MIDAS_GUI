"""Pytest configuration for midas-gui.

Force Qt into offscreen mode so the GUI smoke tests run headless (CI, servers,
release.sh) with no X server / display, and silence the OpenMP duplicate-lib
abort on macOS (same workaround the MIDAS packages use).
"""
import atexit
import os
import shutil
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

# Hermetic config: point the app's profile directory at a throwaway folder
# BEFORE midas_gui is imported (constants.py reads the active profile at import
# time). Otherwise a developer's own saved profile -- e.g. default data paths
# from before a folder move -- changes which tests pass. Set
# MIDAS_GUI_TEST_USE_REAL_CONFIG=1 to test against your real profiles instead.
if not os.environ.get("MIDAS_GUI_TEST_USE_REAL_CONFIG"):
    _cfg = tempfile.mkdtemp(prefix="midas_gui_test_cfg_")
    os.environ["MIDAS_GUI_CONFIG_DIR"] = _cfg
    atexit.register(shutil.rmtree, _cfg, ignore_errors=True)


def pytest_sessionfinish(session, exitstatus):
    """Guard for tests/run_suite.py's shared (single-process) group.

    That group is for files that never build widgets. If one of them pulled in
    QtWidgets anyway, it belongs in its own process: fail loudly rather than let
    the single-process run silently become the fragile kind again."""
    if os.environ.get("MIDAS_TEST_SHARED_GROUP") and "PyQt5.QtWidgets" in sys.modules:
        sys.stderr.write(
            "\nERROR: the shared test group imported PyQt5.QtWidgets. Add "
            "`pytestmark = pytest.mark.isolated` to the offending test file(s) "
            "(see tests/run_suite.py).\n")
        if session.exitstatus == 0:
            session.exitstatus = 1


def force_rmtree(path) -> None:
    """``shutil.rmtree`` that also copes with directories made read-only.

    Tests that exercise "can't write here" make a directory ``r-x`` on
    purpose. ``rmtree(ignore_errors=True)`` then quietly gives up and leaves
    it in /tmp — the tests pass and the litter accumulates, which is exactly
    what the working-directory work is about not doing. Restore write
    permission on the way down, then remove.
    """
    import shutil
    for root, dirs, _files in os.walk(path):
        for name in dirs:
            try:
                os.chmod(os.path.join(root, name), 0o700)
            except OSError:
                pass
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    shutil.rmtree(path, ignore_errors=True)
