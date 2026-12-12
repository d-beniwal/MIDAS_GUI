#!/usr/bin/env python
"""Run the test suite the way it can actually be run reliably.

Why this exists
---------------
One ``pytest tests/`` process crashes intermittently (SIGSEGV / SIGBUS) in
Qt / pyqtgraph / VTK teardown once many widget-building files have run in it.
It happens on unmodified code too and moves around between runs (see
.context/ARCHITECTURE.md "Reliable Qt verification"). Each file passes when it
has its own interpreter, so:

* **isolated** files -- anything that builds widgets -- run one process per
  file (optionally ``-j N`` at a time);
* **shared** files -- pure logic, no widgets -- run together in one fast process.

Classification is automatic: ``midas_gui/`` is scanned to find modules that
import QtWidgets / pyqtgraph / pyvista / vtk (directly or through another
midas_gui module); a test file is isolated if it references any of them or
carries ``pytestmark = pytest.mark.isolated``. The shared run is guarded
(``conftest.pytest_sessionfinish``): if a "shared" file did import QtWidgets,
the run fails and says which fix to apply.

A file killed by a signal is retried once (and reported as such): native
teardown crashes are intermittent, a genuine test failure is not retried.

Usage::

    python tests/run_suite.py                 # everything, one file at a time
    python tests/run_suite.py -j 3            # three isolated files at once
    python tests/run_suite.py --list          # show the classification
    python tests/run_suite.py --only shared   # just the single-process group
    python tests/run_suite.py -k mask         # only files whose name contains "mask"
    python tests/run_suite.py -- -x --tb=long # extra args go to every pytest run
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "tests"
SCRATCH = ROOT / ".scratch"
LOGS = SCRATCH / "logs"

_ROOT_RE = re.compile(
    r"^\s*(?:from|import)\s+(?:PyQt5\.(?:QtWidgets|QtSvg|QtOpenGL)|pyqtgraph|pyvista|"
    r"pyvistaqt|vtk)|^\s*from\s+PyQt5\s+import[^\n]*\b(?:QtWidgets|QtSvg|QtOpenGL)\b",
    re.M)
_TEST_DIRECT_RE = re.compile(r"QtWidgets|pyqtgraph|pyvista|QApplication|PyQt5\.QtSvg|\bvtk")
_FROM_PKG_RE = re.compile(r"from\s+midas_gui\s+import\s+([\w, \(\)\n]+)")
_MOD_RE = re.compile(r"(?:from|import)\s+midas_gui\.(\w+)")


def _midas_refs(src: str) -> set:
    refs = set(_MOD_RE.findall(src))
    for group in _FROM_PKG_RE.findall(src):
        refs |= set(re.findall(r"\w+", group))
    return refs


def widget_modules() -> set:
    """Names of midas_gui modules that (transitively) import widget code."""
    mods = {p.stem: p.read_text(errors="ignore") for p in (ROOT / "midas_gui").glob("*.py")}
    deps = {n: _midas_refs(s) & set(mods) for n, s in mods.items()}
    widget = {n for n, s in mods.items() if _ROOT_RE.search(s)}
    changed = True
    while changed:
        changed = False
        for n, d in deps.items():
            if n not in widget and d & widget:
                widget.add(n)
                changed = True
    return widget


def classify(files):
    widget = widget_modules()
    shared, isolated = [], []
    for f in files:
        src = f.read_text(errors="ignore")
        if ("mark.isolated" in src or _TEST_DIRECT_RE.search(src)
                or (_midas_refs(src) & widget)):
            isolated.append(f)
        else:
            shared.append(f)
    return shared, isolated


def _env(extra=None):
    env = dict(os.environ)
    env.setdefault("QT_QPA_PLATFORM", "offscreen")
    env.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
    env.update(extra or {})
    return env


def _run(files, name, pytest_args, env_extra=None):
    """Run pytest on ``files``; returns (returncode, log_path, seconds)."""
    LOGS.mkdir(parents=True, exist_ok=True)
    log = LOGS / f"{name}.log"
    cmd = [sys.executable, "-m", "pytest", *map(str, files), "-p", "no:cacheprovider",
           f"--basetemp={SCRATCH / name}", *pytest_args]
    t0 = time.time()
    with open(log, "w") as fh:
        rc = subprocess.run(cmd, cwd=ROOT, env=_env(env_extra), stdout=fh,
                            stderr=subprocess.STDOUT).returncode
    return rc, log, time.time() - t0


def _summary_line(log: Path) -> str:
    try:
        for line in reversed(log.read_text(errors="ignore").splitlines()):
            if re.search(r"\b\d+ (passed|failed|error|skipped|deselected)", line):
                return line.strip("= ").strip()
    except OSError:
        pass
    return "(no summary line)"


def _signal_name(rc: int) -> str:
    sig = -rc if rc < 0 else rc - 128
    return {11: "SIGSEGV", 10: "SIGBUS", 6: "SIGABRT", 7: "SIGBUS"}.get(sig, f"signal {sig}")


def run_isolated_file(f: Path, pytest_args, retry: bool):
    name = f.stem
    rc, log, dt = _run([f], name, pytest_args)
    note = ""
    if retry and (rc < 0 or rc >= 128):
        first = _signal_name(rc)
        rc, log, dt2 = _run([f], name, pytest_args)
        dt += dt2
        note = f"crashed with {first}, retried: " + ("passed" if rc in (0, 5) else "FAILED AGAIN")
    return f, rc, log, dt, note


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-j", "--jobs", type=int, default=int(os.environ.get("MIDAS_TEST_JOBS", "1")),
                    help="isolated files to run at once (default 1, or $MIDAS_TEST_JOBS)")
    ap.add_argument("-k", "--filter", default="", help="only files whose name contains this")
    ap.add_argument("--only", choices=("shared", "isolated"), help="run just one group")
    ap.add_argument("--list", action="store_true", help="print the classification and exit")
    ap.add_argument("--no-retry", action="store_true", help="do not retry a file killed by a signal")
    ap.add_argument("pytest_args", nargs="*", help="after `--`: extra args for every pytest run")
    a = ap.parse_args(argv)
    pytest_args = a.pytest_args or ["--tb=short"]

    files = sorted(p for p in TESTS.glob("test_*.py") if a.filter in p.name)
    shared, isolated = classify(files)
    if a.list:
        print(f"shared ({len(shared)}):");   [print("  ", f.name) for f in shared]
        print(f"isolated ({len(isolated)}):"); [print("  ", f.name) for f in isolated]
        return 0
    if a.only == "shared":
        isolated = []
    elif a.only == "isolated":
        shared = []
    SCRATCH.mkdir(exist_ok=True)

    failures, notes = [], []
    t_start = time.time()

    if shared:
        print(f"[shared] {len(shared)} files, one process ...", flush=True)
        rc, log, dt = _run(shared, "shared", pytest_args, {"MIDAS_TEST_SHARED_GROUP": "1"})
        print(f"[shared] rc={rc} {dt:5.0f}s  {_summary_line(log)}", flush=True)
        if rc not in (0, 5):
            failures.append(("shared group", rc, log))

    print(f"[isolated] {len(isolated)} files, {a.jobs} at a time ...", flush=True)
    with ThreadPoolExecutor(max_workers=max(1, a.jobs)) as ex:
        for f, rc, log, dt, note in ex.map(lambda f: run_isolated_file(f, pytest_args, not a.no_retry),
                                            isolated):
            tag = "ok  " if rc in (0, 5) else "FAIL"
            print(f"[{tag}] {f.name:55s} {dt:5.0f}s  {_summary_line(log)}"
                  + (f"   <-- {note}" if note else ""), flush=True)
            if note:
                notes.append(f"{f.name}: {note}")
            if rc not in (0, 5):
                failures.append((f.name, rc, log))

    total = len(shared) + len(isolated)
    print(f"\n{total} files in {time.time() - t_start:.0f}s "
          f"({len(shared)} shared, {len(isolated)} isolated); {len(failures)} failed")
    for n in notes:
        print("  retried after a native crash:", n)
    for name, rc, log in failures:
        print(f"  FAILED {name} (rc={rc}) -> {log.relative_to(ROOT)}")
        for line in log.read_text(errors="ignore").splitlines():
            if line.startswith(("FAILED ", "ERROR ")):
                print("      ", line[:160])
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
