"""The whole Solve Cell analysis in one call: steps 1-5, then 6-8, with side work off the critical path.

``run_full_headless(spec)``::

    {...every run_solve_cell_headless key (project_path, panels, index, compute, ...)...,
     "structure": {"model": {...}, "cell": "model", "steps": [...], "recover": {...}, ...} | null,
                  # run_structure_headless keys without project_path; null/absent = stop after step 5
     "side_products": ["predictions", "frame_patches", "volume", "shoeboxes"] | []}
                  # cached viewer products built while steps 6-8 run (default ["predictions"])

Critical path: ingest -> material filter -> index/refine (steps 1-5) -> recover -> integrate ->
refine structure (6-8); every step needs the one before it. The viewer products (the Solve Cell
tab's lattice-point predictions and domain comparison, frame patches, reciprocal volume, spot
shoeboxes) are needed by none of them, so once step 5 has written the project they are computed in
ONE separate low-priority worker process while steps 6-8 run, and written into the project after
step 8 (every project write happens in this process, one at a time: two processes writing one
HDF5 file corrupt it). The GUI then opens these views without recomputing them.

``python -m midas_gui.solve_cell.full_run SPEC.json`` -> JSON summary on stdout, progress on stderr.
"""
from __future__ import annotations

import json
import os
import sys
import time
from typing import Callable, Optional

SIDE_PRODUCTS = ("predictions", "frame_patches", "volume", "shoeboxes")


def _side_products_job(project_path: str, record: dict, names: list) -> dict:
    """Worker process: compute the requested viewer products from ``record`` (no file writes).
    Returns ``{name: product}`` plus ``"_seconds"`` and ``"_errors"``."""
    try:
        os.nice(10)                         # the critical path gets the CPU first
    except Exception:                       # pragma: no cover - not on every platform
        pass
    from . import viz_products as VP
    out, errors, secs = {}, {}, {}
    for name in names:
        t0 = time.time()
        try:
            if name == "predictions":
                out.update(VP.build_all_from_record(record))
            elif name == "frame_patches":
                out["frame_patches"] = VP.build_frame_patches_for_project(project_path, record=record, write=False)
            elif name == "volume":
                out["reciprocal_volume"] = VP.build_volume_for_project(project_path, record=record, write=False)
            elif name == "shoeboxes":
                out["spot_shoeboxes"] = VP.build_shoeboxes_for_project(project_path, record=record, write=False)
        except Exception as exc:
            errors[name] = f"{type(exc).__name__}: {exc}"
        secs[name] = round(time.time() - t0, 1)
    out["_seconds"], out["_errors"] = secs, errors
    return out


def run_full_headless(spec: dict, log: Optional[Callable[[str], None]] = None) -> dict:
    """Steps 1-8 (see the module docstring). Returns ``{"status", "solve_cell": <steps 1-5
    result>, "structure": <steps 6-8 result> | None, "side_products": {written, seconds, errors},
    "timings": {"steps_1_5", "steps_6_8", "side_wait", "total"}}``."""
    from midas_gui import project
    from . import accel
    from .headless import run_solve_cell_headless
    from .structure import run_structure_headless

    def _log(m):
        if log is not None:
            log(m)

    t_all = time.time()
    out = {"status": "error", "solve_cell": None, "structure": None,
           "side_products": {"written": [], "seconds": {}, "errors": {}}, "timings": {}}
    sc_spec = {k: v for k, v in spec.items() if k not in ("structure", "side_products")}
    t0 = time.time()
    r1 = run_solve_cell_headless(sc_spec, log=log)
    out["solve_cell"] = r1
    out["timings"]["steps_1_5"] = round(time.time() - t0, 1)
    if r1.get("status") != "ok":
        out["status"] = r1.get("status", "error")
        out["timings"]["total"] = round(time.time() - t_all, 1)
        return out
    ppath = r1["project_path"]

    # side work: viewer products from the finished step-5 record, in their own process
    names = [n for n in (spec.get("side_products", ["predictions"]) or []) if n in SIDE_PRODUCTS]
    side_pool = side_fut = None
    if names:
        record = project.read_solve_cell(ppath)
        try:
            import multiprocessing as mp
            from concurrent.futures import ProcessPoolExecutor
            if not accel.settings().get("processes", True):
                raise RuntimeError("worker processes are off")
            side_pool = ProcessPoolExecutor(max_workers=1, mp_context=mp.get_context("spawn"))
            side_fut = side_pool.submit(_side_products_job, ppath, record, names)
            _log(f"[full] side products {names} building in a background process")
        except Exception as exc:
            _log(f"[full] side products run after step 8 ({exc})")
            side_fut = ("inline", record)

    t0 = time.time()
    st = spec.get("structure")
    if st:
        r2 = run_structure_headless({**st, "project_path": ppath}, log=log)
        out["structure"] = r2
    out["timings"]["steps_6_8"] = round(time.time() - t0, 1)

    t0 = time.time()
    if side_fut is not None:
        try:
            prods = (_side_products_job(ppath, side_fut[1], names) if isinstance(side_fut, tuple)
                     else side_fut.result())
            sp = out["side_products"]
            sp["seconds"], sp["errors"] = prods.pop("_seconds"), prods.pop("_errors")
            for name, prod in prods.items():        # every project write in this process
                project.write_solve_cell_viz(ppath, name, meta=prod["meta"], tables=prod.get("tables"),
                                             arrays=prod.get("arrays"))
                sp["written"].append(name)
            _log(f"[full] side products written: {sp['written']}" + (f"; errors {sp['errors']}" if sp["errors"] else ""))
        except Exception as exc:
            out["side_products"]["errors"]["_all"] = f"{type(exc).__name__}: {exc}"
        finally:
            if side_pool is not None:
                side_pool.shutdown(wait=False)
    out["timings"]["side_wait"] = round(time.time() - t0, 1)
    out["status"] = "ok" if (not st or (out["structure"] or {}).get("status") == "ok") else "error"
    out["timings"]["total"] = round(time.time() - t_all, 1)
    return out


def main(argv=None) -> int:
    import argparse
    from .headless import _json_safe
    ap = argparse.ArgumentParser(prog="python -m midas_gui.solve_cell.full_run",
                                 description="Solve Cell steps 1-8 from one JSON spec (see module docstring).")
    ap.add_argument("spec")
    ap.add_argument("--summary", help="also write the result JSON to this file")
    ap.add_argument("-q", "--quiet", action="store_true")
    a = ap.parse_args(argv)
    spec = json.loads(open(a.spec).read())
    err = sys.stderr
    res = run_full_headless(spec, log=None if a.quiet else (lambda s: print(s, file=err, flush=True)))
    text = json.dumps(_json_safe(res), indent=1, default=str)
    if a.summary:
        open(a.summary, "w").write(text)
    print(text)
    return 0 if res["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
