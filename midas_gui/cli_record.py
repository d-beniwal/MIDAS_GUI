"""Command-line records for project attempts (no Qt).

Every calibration or integration attempt written to a project file gets a
``cli`` group (schema below) that says how to run the same job from a shell:

* **exact**: the GUI really ran this command. Calibration always runs as
  ``python -m midas_gui.calib_cli --job-dir <dir>``.
* **equivalent**: the GUI ran the job in-process (Batch Integrate, Hydra
  Batch, Batch Queue), and this is the headless ``python -m
  midas_gui.batch_cli`` command that runs the same job. Any setting that the
  command cannot carry is listed in ``notes``.
* **unavailable**: no command can run this job (for example a manual
  d-spacing fit, which only exists inside the GUI). ``notes`` says why.

A command often needs inputs that only existed in memory or in a temporary
folder: the calibration image and dark handed to ``calib_cli``, a mask drawn
in the GUI, a calibration taken from the Calibrate tab. Those are stored in the
attempt, under ``cli/files``, and the command refers to them by placeholder
paths. ``path_map`` says which argv string becomes which extracted file.
``python -m midas_gui.replay_cli`` extracts them and runs the command.

HDF5 layout (``schema_version`` 1)::

    attempt_NNNN/cli/
        attrs: schema_version, kind, exactness, created_utc, n_steps
        commands      str[n_steps]   one shell line per step (POSIX quoting)
        argv_json     str            JSON list of argv lists, exactly as run
        path_map_json str            JSON {argv string: path relative to the extraction folder}
        notes_json    str            JSON list of strings
        cwd           str            working directory the GUI ran it from
        files/<rel path with "/" replaced by "|">
            dataset = array, or utf-8 text, or a group of arrays (an .npz);
            attrs: rel (relative extraction path), format, sha256

Large arrays are stored once per project file in ``/analysis/cli_inputs``,
keyed by content hash, and each attempt holds an HDF5 hard link to it. So
re-running a calibration on the same image adds no extra data. A hard link
is a real dataset, so a copied attempt (Save As) stays self-contained.

Older project files simply have no ``cli`` group. :func:`read_cli` returns
``{}`` for them, and nothing else depends on the group being there.
"""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import numpy as np

CLI_SCHEMA = 1
#: Placeholder folder that in-memory inputs are referred to by in an argv.
FILES_TOKEN = "cli_files"
#: Project-wide store of content-addressed arrays (hard-linked from attempts).
INPUT_STORE = "analysis/cli_inputs"
#: Arrays smaller than this are stored inline instead of in the shared store.
_STORE_MIN_BYTES = 64 * 1024


@dataclass
class CliFile:
    """One input the command needs that is not otherwise on disk.

    ``rel`` is the path relative to the extraction folder. ``fmt`` decides how
    it is written back out: ``"text"`` (``data`` is a str), ``"tif"`` (an
    array written with tifffile), ``"npz"`` (``data`` is a dict of arrays).
    """
    rel: str
    fmt: str
    data: object


@dataclass
class CliRecord:
    kind: str                       # "calibrate" | "integrate"
    exactness: str                  # "exact" | "equivalent" | "unavailable"
    argvs: list = field(default_factory=list)
    path_map: dict = field(default_factory=dict)
    files: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    cwd: str = ""

    def commands(self) -> list:
        return [shell_join(a) for a in self.argvs]

    @classmethod
    def unavailable(cls, kind: str, reason: str) -> "CliRecord":
        return cls(kind=kind, exactness="unavailable", notes=[reason])


def shell_join(argv) -> str:
    """One copy-pasteable POSIX shell line."""
    return " ".join(shlex.quote(str(a)) for a in argv)


# ── sinks: where a command builder puts inputs that are not on disk ─────────

class FileSink:
    """Writes each input to ``directory`` and returns its real path.

    This is what a background job uses: the detached process reads the files.
    """

    def __init__(self, directory):
        self.directory = Path(directory)

    def array(self, name: str, arr, *, dtype="float32") -> str:
        import tifffile
        p = self.directory / name
        tifffile.imwrite(str(p), np.asarray(arr).astype(dtype))
        return str(p)

    def paramstest(self, name: str, result) -> str:
        from midas_gui.helpers import write_standalone_paramstest
        p = self.directory / name
        write_standalone_paramstest(result, p)
        return str(p)

    def reference(self, path) -> str:
        return str(path)


class RecordSink:
    """Collects each input into a :class:`CliRecord` instead of writing it.

    It returns placeholder paths (``cli_files/<name>``) for the argv. A file
    the job reads from disk (``reference``) keeps its real path in the argv,
    and a copy is stored so the attempt can be replayed after it changes.
    """

    def __init__(self, record: CliRecord):
        self.record = record

    def _add(self, name: str, fmt: str, data) -> str:
        rel = f"{FILES_TOKEN}/{name}"
        if rel not in self.record.path_map:
            self.record.files.append(CliFile(rel=rel, fmt=fmt, data=data))
            self.record.path_map[rel] = rel
        return rel

    def array(self, name: str, arr, *, dtype="float32") -> str:
        return self._add(name, "tif", np.asarray(arr).astype(dtype))

    def paramstest(self, name: str, result) -> str:
        from midas_gui.helpers import write_standalone_paramstest
        fd, tmp = tempfile.mkstemp(suffix=".txt"); os.close(fd)
        try:
            write_standalone_paramstest(result, tmp)
            text = Path(tmp).read_text()
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return self._add(name, "text", text)

    def text(self, name: str, text: str) -> str:
        return self._add(name, "text", text)

    def reference(self, path) -> str:
        """Keep ``path`` in the argv, and store a copy of a small text file
        (a calibration file) so a replay uses the content that was run."""
        p = Path(path)
        try:
            if p.is_file() and p.stat().st_size < 16 * 1024 * 1024:
                text = p.read_text()
                rel = f"{FILES_TOKEN}/{p.name}"
                if str(path) not in self.record.path_map:
                    self.record.files.append(CliFile(rel=rel, fmt="text", data=text))
                    self.record.path_map[str(path)] = rel
        except (OSError, UnicodeDecodeError):
            pass
        return str(path)


def map_output_dirs(record: CliRecord, flag: str = "--out-dir") -> None:
    """Point every ``--out-dir`` at a fresh folder under the extraction
    folder, so a replay never overwrites the original results."""
    seen = {}
    for argv in record.argvs:
        for i, a in enumerate(argv[:-1]):
            if a == flag:
                d = str(argv[i + 1])
                if d in record.path_map or d in seen:
                    continue
                base = Path(d).name or "out"
                rel = f"output/{base}"
                k = 2
                while rel in seen.values():
                    rel = f"output/{base}_{k}"; k += 1
                seen[d] = rel
    record.path_map.update(seen)


# ── calibration ──────────────────────────────────────────────────────────────

def calibration_record(argv: list, job_dir, job: dict, arrays: dict) -> CliRecord:
    """The exact command a ``CalibrationWorker`` ran, plus its job inputs.

    ``job`` is the ``calib_job.json`` content, ``arrays`` the ``calib_job.npz``
    members. The job folder itself is temporary, so its content is stored.
    """
    from midas_gui import calib_cli
    rel_dir = "calib_job"
    rec = CliRecord(kind="calibrate", exactness="exact", argvs=[[str(a) for a in argv]],
                    cwd=os.getcwd())
    rec.path_map[str(job_dir)] = rel_dir
    rec.files.append(CliFile(rel=f"{rel_dir}/{calib_cli.JOB_JSON}", fmt="text",
                             data=json.dumps(job, default=_json_default, indent=2)))
    rec.files.append(CliFile(rel=f"{rel_dir}/{calib_cli.JOB_NPZ}", fmt="npz",
                             data={k: np.asarray(v) for k, v in arrays.items()
                                   if v is not None}))
    rec.notes.append(
        f"{calib_cli.JOB_JSON} and {calib_cli.JOB_NPZ} were written to a temporary "
        f"job folder; both are stored in cli/files.")
    return rec


def _json_default(obj):
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, np.floating):
        return float(obj)
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    if isinstance(obj, (set, frozenset)):
        return sorted(obj, key=str)
    if isinstance(obj, Path):
        return str(obj)
    return str(obj)


# ── HDF5 ─────────────────────────────────────────────────────────────────────

def _key(rel: str) -> str:
    return rel.replace("/", "|")


def _sha(arr: np.ndarray) -> str:
    a = np.ascontiguousarray(arr)
    h = hashlib.sha256()
    h.update(str(a.dtype).encode()); h.update(str(a.shape).encode())
    h.update(a.tobytes())
    return h.hexdigest()


def _put_array(h5file, group, name: str, arr) -> None:
    """Write ``arr`` as ``group[name]``, sharing storage with any identical
    array already in this project file."""
    import h5py
    arr = np.asarray(arr)
    if arr.nbytes < _STORE_MIN_BYTES:
        group.create_dataset(name, data=arr)
        return
    sha = _sha(arr)
    store = h5file.require_group(INPUT_STORE)
    if sha not in store:
        ds = store.create_dataset(sha, data=arr, compression="gzip",
                                  compression_opts=4, chunks=True)
        ds.attrs["sha256"] = sha
    group[name] = store[sha]           # hard link
    if not isinstance(group[name], h5py.Dataset):   # pragma: no cover
        raise RuntimeError("could not link a cli input")


def write_cli(h5file, att, record: Optional[CliRecord]) -> None:
    """Write ``record`` as ``att/cli``. Never raises: a record that cannot be
    written becomes an ``unavailable`` one saying why, so a failure here can
    never stop the attempt itself being saved."""
    import h5py
    if record is None:
        return
    try:
        _write_cli(h5file, att, record)
    except Exception as e:
        if "cli" in att:
            del att["cli"]
        _write_cli(h5file, att, CliRecord.unavailable(
            record.kind, f"the command record could not be written: {e}"))


def _write_cli(h5file, att, record: CliRecord) -> None:
    import h5py
    str_dt = h5py.string_dtype("utf-8")
    g = att.create_group("cli")
    g.attrs["schema_version"] = CLI_SCHEMA
    g.attrs["kind"] = record.kind
    g.attrs["exactness"] = record.exactness
    g.attrs["created_utc"] = datetime.now(timezone.utc).isoformat()
    g.attrs["n_steps"] = len(record.argvs)
    cmds = record.commands()
    g.create_dataset("commands", data=np.array(cmds, dtype=object), dtype=str_dt)
    g.create_dataset("argv_json", data=json.dumps(record.argvs), dtype=str_dt)
    g.create_dataset("path_map_json", data=json.dumps(record.path_map), dtype=str_dt)
    g.create_dataset("notes_json", data=json.dumps(record.notes), dtype=str_dt)
    g.create_dataset("cwd", data=record.cwd or "", dtype=str_dt)
    files = g.create_group("files")
    for f in record.files:
        k = _key(f.rel)
        if f.fmt == "npz":
            sub = files.create_group(k)
            for name, arr in f.data.items():
                _put_array(h5file, sub, name, arr)
            obj = sub
        elif f.fmt == "text":
            obj = files.create_dataset(k, data=str(f.data), dtype=str_dt)
            obj.attrs["sha256"] = hashlib.sha256(str(f.data).encode()).hexdigest()
        else:
            _put_array(h5file, files, k, f.data)
            obj = files[k]
        # Attributes live on the object, and a hard-linked dataset is shared,
        # so keep per-attempt metadata on the group's own attrs instead.
        files.attrs[f"rel:{k}"] = f.rel
        files.attrs[f"fmt:{k}"] = f.fmt


def read_cli(group) -> dict:
    """The ``cli`` record under an attempt group, as plain Python, or ``{}``
    when the attempt has none (every project written before this existed)."""
    if group is None or "cli" not in group:
        return {}
    g = group["cli"]

    def _s(name, default=""):
        if name not in g:
            return default
        v = g[name][()]
        return v.decode() if isinstance(v, bytes) else v

    out = {k: (v.decode() if isinstance(v, bytes) else v) for k, v in g.attrs.items()}
    for k in ("schema_version", "n_steps"):
        if k in out:
            out[k] = int(out[k])
    out["commands"] = ([c.decode() if isinstance(c, bytes) else c for c in g["commands"][()]]
                       if "commands" in g else [])
    out["argvs"] = json.loads(_s("argv_json", "[]"))
    out["path_map"] = json.loads(_s("path_map_json", "{}"))
    out["notes"] = json.loads(_s("notes_json", "[]"))
    out["cwd"] = _s("cwd")
    fg = g.get("files")
    out["files"] = ([{"rel": fg.attrs.get(f"rel:{k}", k.replace("|", "/")),
                      "format": fg.attrs.get(f"fmt:{k}", "")} for k in fg.keys()]
                    if fg is not None else [])
    return out


def extract_cli(group, out_dir) -> dict:
    """Write an attempt's stored inputs under ``out_dir`` and return the
    argv lists with every mapped path rewritten to the extracted copy.

    Returns ``{"argvs": [...], "commands": [...], "notes": [...],
    "exactness": str, "kind": str}``. Raises ``ValueError`` for an attempt
    with no runnable command.
    """
    rec = read_cli(group)
    if not rec:
        raise ValueError("This attempt has no command record (it was saved by an "
                         "older midas-gui).")
    if rec.get("exactness") == "unavailable" or not rec["argvs"]:
        raise ValueError("No command can replay this attempt: "
                         + "; ".join(rec.get("notes") or []))
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    fg = group["cli"].get("files")
    if fg is not None:
        for k in fg.keys():
            rel = fg.attrs.get(f"rel:{k}", k.replace("|", "/"))
            fmt = fg.attrs.get(f"fmt:{k}", "")
            dest = out / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            obj = fg[k]
            if fmt == "npz":
                np.savez(dest, **{n: obj[n][()] for n in obj.keys()})
            elif fmt == "text":
                v = obj[()]
                dest.write_text(v.decode() if isinstance(v, bytes) else v)
            else:
                import tifffile
                tifffile.imwrite(str(dest), obj[()])
    mapping = {k: str(out / v) for k, v in rec["path_map"].items()}
    for v in rec["path_map"].values():
        if v.startswith("output/"):
            (out / v).mkdir(parents=True, exist_ok=True)
    # A calibration job JSON names its own scratch folder; point it at the
    # extracted job folder, or the replay would write into the original one.
    for p in out.rglob("*.json"):
        try:
            data = json.loads(p.read_text())
        except Exception:
            continue
        new = _rewrite(data, mapping)
        if new != data:
            p.write_text(json.dumps(new, indent=2))
    argvs = [[_rewrite_str(a, mapping) for a in argv] for argv in rec["argvs"]]
    # The interpreter that ran it may not exist on this machine.
    for argv in argvs:
        if argv and not Path(argv[0]).exists():
            argv[0] = sys.executable
    return {"argvs": argvs, "commands": [shell_join(a) for a in argvs],
            "notes": rec["notes"], "exactness": rec.get("exactness", ""),
            "kind": rec.get("kind", "")}


def _rewrite_str(s, mapping: dict):
    if not isinstance(s, str):
        return s
    if s in mapping:
        return mapping[s]
    for k, v in mapping.items():
        for sep in ("/", os.sep):
            if s.startswith(k + sep):
                return v + s[len(k):]
    return s


def _rewrite(obj, mapping: dict):
    if isinstance(obj, dict):
        return {k: _rewrite(v, mapping) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_rewrite(v, mapping) for v in obj]
    return _rewrite_str(obj, mapping)
