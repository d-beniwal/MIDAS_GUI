"""The ``cli`` tree on calibration and integration attempts.

New attempts record the command that ran (calibration: the exact
``calib_cli`` call) or the headless command that runs the same job
(integration: ``batch_cli``), plus any input that only existed in memory.
Older project files have no ``cli`` tree and must keep loading.
"""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import h5py
import numpy as np
import pytest

from midas_gui import project
from midas_gui.cli_record import (CliRecord, RecordSink, FileSink, calibration_record,
                                  map_output_dirs, INPUT_STORE)

_SCRATCH: list = []


@pytest.fixture(autouse=True)
def _clean():
    yield
    while _SCRATCH:
        shutil.rmtree(_SCRATCH.pop(), ignore_errors=True)


def _tmp() -> Path:
    d = tempfile.mkdtemp(prefix="mg_cli_"); _SCRATCH.append(d)
    return Path(d)


def _result(**kw):
    r = SimpleNamespace(Lsd=1_000_000.0, BC_y=1024.0, BC_z=1024.0, tx=0.0, ty=0.0,
                        tz=0.0, wavelength_A=0.17, pxY=200.0, pxZ=200.0,
                        NrPixelsY=64, NrPixelsZ=64, distortion={})
    for k, v in kw.items():
        setattr(r, k, v)
    return r


def _calib_record(job_dir, image):
    job = {"mode": "one_shot", "bright_mode": "divide",
           "cfg": {"wavelength": 0.17, "pxY": 200.0, "calibrant": "CeO2",
                   "scratch_dir": str(job_dir)}}
    argv = [sys.executable, "-m", "midas_gui.calib_cli", "--job-dir", str(job_dir)]
    return calibration_record(argv, job_dir, job, {"image": image, "dark": None})


def _new_project():
    p = _tmp() / "proj.h5"
    project.create_project(str(p), name="t")
    return str(p)


def _append_calib(path, result):
    return project.append_calibration_attempt(
        path, "single", cfg={"mode": "one_shot"}, result=result, loader_state={})


# ── calibration ──────────────────────────────────────────────────────────────

def test_calibration_attempt_stores_the_exact_command_and_its_inputs():
    path = _new_project()
    img = np.random.default_rng(0).random((256, 256)).astype(np.float32)
    rec = _calib_record("/tmp/midas_calib_job_x", img)
    ref = _append_calib(path, _result(_cli_record=rec))
    cli = project.read_attempt_cli(path, ref)
    assert cli["exactness"] == "exact" and cli["kind"] == "calibrate"
    assert cli["schema_version"] == 1
    assert cli["commands"][0].endswith("midas_gui.calib_cli --job-dir /tmp/midas_calib_job_x")
    assert {f["rel"] for f in cli["files"]} == {"calib_job/calib_job.json",
                                                "calib_job/calib_job.npz"}
    # The record is not duplicated into the result JSON.
    assert "_cli_record" not in project.read_attempt(path, ref)["result"]


def test_extracting_a_calibration_rewrites_the_job_folder_everywhere():
    path = _new_project()
    img = np.arange(256 * 256, dtype=np.float32).reshape(256, 256)
    ref = _append_calib(path, _result(_cli_record=_calib_record("/tmp/old_job", img)))
    out = _tmp() / "replay"
    ex = project.extract_attempt_cli(path, ref, out)
    argv = ex["argvs"][0]
    assert argv[argv.index("--job-dir") + 1] == str(out / "calib_job")
    job = json.loads((out / "calib_job" / "calib_job.json").read_text())
    assert job["cfg"]["scratch_dir"] == str(out / "calib_job")
    npz = np.load(out / "calib_job" / "calib_job.npz")
    np.testing.assert_array_equal(npz["image"], img)
    assert "dark" not in npz.files


def test_repeated_attempts_on_one_image_store_it_once():
    path = _new_project()
    img = np.random.default_rng(1).random((300, 300)).astype(np.float32)
    for _ in range(3):
        _append_calib(path, _result(_cli_record=_calib_record("/tmp/j", img)))
    with h5py.File(path, "r") as f:
        assert len(f[INPUT_STORE]) == 1


def test_a_calibration_without_a_command_says_so():
    """A manual d-spacing fit runs inside the GUI: no command can replay it."""
    path = _new_project()
    ref = _append_calib(path, _result())
    cli = project.read_attempt_cli(path, ref)
    assert cli["exactness"] == "unavailable" and cli["commands"] == []
    assert cli["notes"]
    with pytest.raises(ValueError):
        project.extract_attempt_cli(path, ref, _tmp())


def test_sanitized_result_never_carries_the_record():
    r = _result(_cli_record=CliRecord(kind="calibrate", exactness="exact"))
    assert "_cli_record" not in project.sanitize_result_dict(r)


# ── older project files ──────────────────────────────────────────────────────

def _make_old_attempt(path):
    """An attempt as written before the cli tree existed."""
    ref = _append_calib(path, _result())
    with h5py.File(path, "a") as f:
        del f[ref.lstrip("/")]["cli"]
    return ref


def test_an_older_attempt_reads_as_no_record_and_still_loads():
    path = _new_project()
    ref = _make_old_attempt(path)
    assert project.read_attempt_cli(path, ref) == {}
    assert project.read_attempt(path, ref)["result"]["Lsd"] == 1_000_000.0
    assert project.list_attempts(path, "single", "calib")[0]["ref"] == ref
    with pytest.raises(ValueError, match="older"):
        project.extract_attempt_cli(path, ref, _tmp())


def test_replay_cli_reports_an_older_attempt_cleanly(capsys):
    from midas_gui import replay_cli
    path = _new_project()
    ref = _make_old_attempt(path)
    assert replay_cli.main([path, ref]) == 1
    assert "older" in capsys.readouterr().err
    assert replay_cli.main([path, "--list"]) == 0
    assert "none (older file)" in capsys.readouterr().out


def test_save_as_copies_the_record_with_its_inputs():
    src = _new_project()
    img = np.random.default_rng(2).random((256, 256)).astype(np.float32)
    ref = _append_calib(src, _result(_cli_record=_calib_record("/tmp/j", img)))
    dest = str(_tmp() / "copy.h5")
    project.create_project(dest, name="copy")
    project.copy_analysis_history(src, dest, "all")
    ex = project.extract_attempt_cli(dest, ref, _tmp())
    assert ex["exactness"] == "exact"


def test_a_record_that_cannot_be_written_does_not_lose_the_attempt():
    path = _new_project()
    bad = CliRecord(kind="calibrate", exactness="exact", argvs=[["x"]])
    bad.files.append(SimpleNamespace(rel="a/b", fmt="tif", data=object()))
    ref = _append_calib(path, _result(_cli_record=bad))
    cli = project.read_attempt_cli(path, ref)
    assert cli["exactness"] == "unavailable"
    assert project.read_attempt(path, ref)["result"]["Lsd"] == 1_000_000.0


# ── integration ──────────────────────────────────────────────────────────────

def test_record_sink_placeholders_and_output_mapping():
    rec = CliRecord(kind="integrate", exactness="equivalent")
    sink = RecordSink(rec)
    calib = _tmp() / "calib.json"
    calib.write_text('{"Lsd": 1}')
    argv = ["python", "-m", "midas_gui.batch_cli",
            "--calib-file", sink.reference(calib),
            "--mask", sink.array("mask.tif", np.ones((4, 4)), dtype="uint8"),
            "--out-dir", "/data/out/scan1"]
    rec.argvs = [argv]
    map_output_dirs(rec)
    assert argv[4] == str(calib)                       # real path kept
    assert argv[6] == "cli_files/mask.tif"
    assert rec.path_map["/data/out/scan1"] == "output/scan1"
    path = _new_project()
    ref = project.append_integration_attempt(
        path, "single", inputs={}, finished_payload={"n": 0}, cli_record=rec)
    out = _tmp() / "x"
    ex = project.extract_attempt_cli(path, ref, out)
    a = ex["argvs"][0]
    assert a[a.index("--calib-file") + 1] == str(out / "cli_files" / "calib.json")
    assert (out / "cli_files" / "calib.json").read_text() == '{"Lsd": 1}'
    assert a[a.index("--out-dir") + 1] == str(out / "output" / "scan1")
    assert (out / "output" / "scan1").is_dir()
    import tifffile
    assert tifffile.imread(str(out / "cli_files" / "mask.tif")).dtype == np.uint8


def test_file_sink_writes_what_a_background_job_reads():
    d = _tmp()
    sink = FileSink(d)
    p = sink.array("_bg_job_mask.tif", np.ones((4, 4)), dtype="uint8")
    assert Path(p) == d / "_bg_job_mask.tif" and Path(p).is_file()
    assert sink.reference("/x/calib.json") == "/x/calib.json"


def test_integration_attempt_without_a_record_is_explicit():
    path = _new_project()
    ref = project.append_integration_attempt(path, "single", inputs={},
                                             finished_payload={"n": 0})
    assert project.read_attempt_cli(path, ref)["exactness"] == "unavailable"


# ── the GUI builders ─────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def qapp():
    pytest.importorskip("PyQt5.QtWidgets")
    from PyQt5 import QtWidgets
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def _staged_batch_tab(qapp, tmp, monkeypatch):
    from midas_gui.tab_batch import BatchTab
    tab = BatchTab()
    calib = tmp / "calib.json"
    calib.write_text("{}")
    tab._use_tab2_btn.setChecked(False)
    tab._json_ed.setText(str(calib))
    tab._out_ed.setText(str(tmp / "out"))

    class _Spec:
        TransOpt = ()
    monkeypatch.setattr(tab, "_build_spec", lambda: _Spec())
    src = {"type": "hdf5", "path": str(tmp / "scan.h5"), "dataset": "exchange/data",
           "chunk_size": 1, "combine_op": "mean"}
    monkeypatch.setattr(tab._loader, "source_cfg", lambda: dict(src))
    monkeypatch.setattr(tab._loader, "has_pending_fields", lambda: [])
    monkeypatch.setattr(tab._loader, "composite_mask", lambda: np.zeros((8, 8), bool))
    monkeypatch.setattr(tab._fmt, "checked_keys", lambda: ["zarr"])
    return tab, src


def test_in_process_record_matches_the_background_job_command(qapp, monkeypatch):
    """The equivalent command recorded for an in-process run is the command
    "Run as job" launches, apart from where the in-memory inputs live."""
    tmp = _tmp()
    tab, src = _staged_batch_tab(qapp, tmp, monkeypatch)
    seen = {}
    monkeypatch.setattr(tab._job_queue, "launch",
                        lambda argv, **kw: seen.update(argv=argv))
    tab._run_as_job()
    job_argv = [a for a in seen["argv"] if a != "--results-sidecar"]
    rec = tab._inprocess_cli_record(src, str(tmp / "out"))
    assert rec.exactness == "equivalent", rec.notes
    rec_argv = rec.argvs[0]
    assert len(rec_argv) == len(job_argv)
    for a, b in zip(job_argv, rec_argv):
        if a != b:     # only the mask sidecar differs: a file vs. a placeholder
            assert a.endswith("_bg_job_mask.tif") and b == "cli_files/_bg_job_mask.tif"
    # Background jobs still write their sidecar to the output folder.
    assert (tmp / "out" / "_bg_job_mask.tif").is_file()


# ── end to end: replay an integration from the project ───────────────────────

def test_replay_runs_a_recorded_integration(tmp_path):
    pytest.importorskip("midas_integrate_v2")
    import tifffile
    d = _tmp()
    frames = d / "frames"; frames.mkdir()
    rng = np.random.default_rng(3)
    for i in range(2):
        tifffile.imwrite(str(frames / f"f_{i:03d}.tif"),
                         rng.random((64, 64)).astype(np.float32) * 100)
    calib = {"NrPixelsY": 64, "NrPixelsZ": 64, "pxY": 200.0, "pxZ": 200.0,
             "Lsd": 500000.0, "BC_y": 32.0, "BC_z": 32.0, "tx": 0.0, "ty": 0.0,
             "tz": 0.0, "wavelength_A": 0.17, "distortion": {}, "im_trans": []}
    rec = CliRecord(kind="integrate", exactness="equivalent")
    sink = RecordSink(rec)
    rec.argvs = [[sys.executable, "-m", "midas_gui.batch_cli",
                  "--calib-file", sink.text("calibration.json", json.dumps(calib)),
                  "--r-bin", "1", "--eta-bin", "360", "--r-min", "1", "--r-max", "30",
                  "--source-type", "tiff_glob", "--source-path", str(frames / "*.tif"),
                  "--fmts", "csv", "--out-dir", str(d / "original_out")]]
    map_output_dirs(rec)
    path = _new_project()
    ref = project.append_integration_attempt(path, "single", inputs={},
                                             finished_payload={"n": 2}, cli_record=rec)
    out = d / "replay"
    proc = subprocess.run(
        [sys.executable, "-m", "midas_gui.replay_cli", path, ref, "--out", str(out), "--run"],
        capture_output=True, text=True, timeout=300,
        cwd=str(Path(__file__).resolve().parent.parent))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (out / "run.sh").is_file()
    assert list((out / "output" / "original_out").rglob("*.csv")), proc.stdout
    assert not (d / "original_out").exists()       # never wrote to the original


def test_queue_record_carries_the_items_settings():
    """Batch Queue: the record parses back to the item's settings, and the
    averaged dark/background arrays are stored rather than re-read."""
    pytest.importorskip("PyQt5.QtWidgets")
    from midas_gui import batch_cli
    from midas_gui.tab_queue import BatchQueueTab
    spec = SimpleNamespace(RBinSize=0.5, EtaBinSize=5.0, RMin=10.0, RMax=900.0,
                           EtaMin=-180.0, EtaMax=180.0)
    item = SimpleNamespace(
        spec=spec, source_cfg={"type": "hdf5", "path": "/d/s.h5", "dataset": "exchange/data",
                               "chunk_size": 4, "combine_op": "mean"},
        fmts=("zarr",), kernel="subpixel4", weighted=True, multi_azimuth=False,
        ion_csv_extras=(), dark=np.ones((4, 4)), bright=None,
        background=np.full((4, 4), 2.0), bright_mode="divide", out_dir="/o/s",
        calibration_snapshot={"Lsd": 1.0})
    cal = SimpleNamespace(using_file=lambda: False, file_path="")
    rec = BatchQueueTab._queue_cli_record(None, item, cal)
    assert rec.exactness == "equivalent", rec.notes
    a = batch_cli._build_arg_parser().parse_args(rec.argvs[0][3:])
    assert (a.r_bin, a.eta_bin, a.r_min, a.r_max) == (0.5, 5.0, 10.0, 900.0)
    assert (a.source_type, a.source_path, a.dataset, a.chunk_size) == (
        "hdf5", "/d/s.h5", "exchange/data", 4)
    assert a.dark == "cli_files/dark.tif" and a.background == "cli_files/background.tif"
    assert a.calib_file == "cli_files/calibration.json"
    assert rec.path_map["/o/s"] == "output/s"


def test_calibration_worker_records_the_command_it_launches(qapp):
    from midas_gui.workers import CalibrationWorker
    job_dir = _tmp() / "job"
    img = np.ones((32, 32), np.float32)
    w = CalibrationWorker("one_shot", img, None,
                          {"scratch_dir": str(job_dir), "wavelength": 0.17, "pxY": 200.0})
    w.start()
    try:
        rec = w.cli_record
        assert rec is not None and rec.exactness == "exact"
        assert rec.argvs[0][1:] == ["-m", "midas_gui.calib_cli", "--job-dir", str(job_dir)]
        npz = [f for f in rec.files if f.fmt == "npz"][0]
        np.testing.assert_array_equal(npz.data["image"], img)
    finally:
        w.requestInterruption()
        if w._proc is not None:
            w._proc.waitForFinished(5000)
