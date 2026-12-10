"""Show or re-run the command recorded with a project attempt.

    python -m midas_gui.replay_cli PROJECT.h5 --list
    python -m midas_gui.replay_cli PROJECT.h5 /analysis/calibrate/single/attempt_0003
    python -m midas_gui.replay_cli PROJECT.h5 REF --out DIR --run

With only a reference, the attempt's commands are printed as recorded. With
``--out``, the inputs stored in the attempt (the calibration image and job
settings, an in-memory mask, a calibration taken from the Calibrate tab, ...)
are written under DIR, and the commands are rewritten to use them. Outputs go
under ``DIR/output`` and a ``run.sh`` is written. ``--run`` then executes the
steps in order. A calibration replay also writes ``DIR/calibration.json``.

No Qt and no MIDAS backend are needed unless ``--run`` is given.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m midas_gui.replay_cli",
        description="Show or re-run the command stored with a midas-gui "
                    "project attempt.")
    p.add_argument("project", help="midas-gui project file (.h5)")
    p.add_argument("ref", nargs="?",
                   help="Attempt, e.g. /analysis/calibrate/single/attempt_0003 "
                        "(see --list)")
    p.add_argument("--list", action="store_true",
                   help="List calibration and integration attempts and whether "
                        "each has a command")
    p.add_argument("--out", default=None,
                   help="Extract the stored inputs here and rewrite the commands")
    p.add_argument("--run", action="store_true",
                   help="Run the commands (needs --out)")
    return p


def _list(project_path) -> int:
    from midas_gui import project
    for panel in project.discover_panels(project_path):
        for kind in ("calib", "integrate"):
            for a in reversed(project.list_attempts(project_path, panel, kind)):
                rec = project.read_attempt_cli(project_path, a["ref"])
                status = rec.get("exactness", "none (older file)") if rec else "none (older file)"
                print(f"{a['ref']:48s} {a['timestamp_utc'][:19]:19s} command: {status}")
    return 0


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    from midas_gui import project
    if args.list or not args.ref:
        return _list(args.project)
    if args.run and not args.out:
        print("--run needs --out (a folder for the inputs and outputs)", file=sys.stderr)
        return 2

    rec = project.read_attempt_cli(args.project, args.ref)
    if not rec:
        print("This attempt has no command record: it was saved by an older "
              "midas-gui.", file=sys.stderr)
        return 1
    print(f"# {args.ref}: {rec.get('kind')} ({rec.get('exactness')})")
    for note in rec.get("notes") or []:
        print(f"# note: {note}")
    if not args.out:
        for c in rec.get("commands") or []:
            print(c)
        return 0 if rec.get("commands") else 1

    try:
        ex = project.extract_attempt_cli(args.project, args.ref, args.out)
    except (ValueError, KeyError) as e:
        print(str(e), file=sys.stderr)
        return 1
    out = Path(args.out)
    if ex["kind"] == "calibrate":
        for a in ex["argvs"]:
            if "midas_gui.calib_cli" in a and "--write-json" not in a:
                a += ["--write-json", str(out / "calibration.json")]
    from midas_gui.cli_record import shell_join
    cmds = [shell_join(a) for a in ex["argvs"]]
    script = out / "run.sh"
    script.write_text("#!/bin/sh\nset -e\n" + "\n".join(cmds) + "\n")
    try:
        script.chmod(0o755)
    except OSError:
        pass
    for c in cmds:
        print(c)
    print(f"# wrote {script}")
    if not args.run:
        return 0
    import os
    env = dict(os.environ)
    pkg_root = str(Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = os.pathsep.join(
        [pkg_root] + [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p])
    for a in ex["argvs"]:
        rc = subprocess.call(a, cwd=str(out), env=env)
        if rc != 0:
            print(f"# step failed with exit code {rc}: {shell_join(a)}", file=sys.stderr)
            return rc
    return 0


if __name__ == "__main__":
    sys.exit(main())
