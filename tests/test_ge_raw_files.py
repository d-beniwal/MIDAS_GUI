"""Raw GE detector files (``*.geN`` / ``*.edf.geN``) across the GUI's loaders.

Synthetic files only (plus one test against a real beamline file that skips
when the share is not mounted).  Frame ``k`` of every file is filled with the
value ``base + k`` so a wrong frame index, header offset or axis order shows
up as a wrong number rather than a plausible-looking image.
"""
import os
from pathlib import Path

import numpy as np
import pytest

from midas_gui import ge_io
from midas_gui import helpers as H

REAL_FILE = ("/Volumes/ichi-db-aps/aps_beamline/1ide/park_mar22/data/"
             "park_ss_ff_270MPa_000509.edf.ge5")


def _edf_header(nrows, ncols, n, size=8192):
    text = ("{\nEDF_DataBlockID = 1.Image.Psd ;\n"
            f"EDF_HeaderSize = {size} ;\nByteOrder = LowByteFirst ;\n"
            f"Num_Images = {n} ;\nDataType = UnsignedShort ;\n"
            f"Dim_1 = {ncols} ;\nDim_2 = {nrows} ;\n}}\n")
    return text.encode("ascii").ljust(size, b" ")


def _frames(nrows, ncols, n, base):
    return np.stack([np.full((nrows, ncols), base + k, dtype="<u2")
                     for k in range(n)])


def make_ge(path, nrows=32, ncols=64, n=4, base=100, header="edf"):
    """Write a synthetic GE file and return its path."""
    if header == "edf":
        head = _edf_header(nrows, ncols, n)
    elif header == "blank":
        head = bytes(8192)
    else:                                   # headerless
        head = b""
    with open(path, "wb") as f:
        f.write(head)
        f.write(_frames(nrows, ncols, n, base).tobytes())
    return str(path)


# ── ge_io ────────────────────────────────────────────────────────────────

def test_is_ge_file_names():
    assert ge_io.is_ge_file("a/b/scan_000509.edf.ge5")
    assert ge_io.is_ge_file("x.GE1") and ge_io.is_ge_file("x.ge")
    for bad in ("x.tif", "x.h5", "x.ge5.h5", "x.gen", "age5"):
        assert not ge_io.is_ge_file(bad), bad


def test_edf_header_gives_nonsquare_shape_and_frame_order(tmp_path):
    p = make_ge(tmp_path / "s_000001.edf.ge3", nrows=32, ncols=64, n=4, base=100)
    lay = ge_io.ge_layout(p)
    assert (lay.n_frames, lay.nrows, lay.ncols) == (4, 32, 64)
    for k in range(4):
        fr = ge_io.read_ge_frame(p, k)
        assert fr.shape == (32, 64) and fr.dtype == np.float32
        assert np.all(fr == 100 + k)


def test_blank_header_and_headerless_files_use_size_rule(tmp_path):
    for hdr, off in (("blank", 8192), ("none", 0)):
        p = make_ge(tmp_path / f"{hdr}.ge2", nrows=512, ncols=512, n=3,
                    base=7, header=hdr)
        lay = ge_io.ge_layout(p)
        assert (lay.offset, lay.n_frames, lay.shape) == (off, 3, (512, 512))
        assert np.all(ge_io.read_ge_frame(p, 2) == 9)


def test_range_reads_and_mean_do_not_need_whole_file(tmp_path):
    p = make_ge(tmp_path / "r.ge1", n=6, base=10)
    stack = ge_io.read_ge_frames(p, 1, 4)
    assert stack.shape == (3, 32, 64)
    assert [float(f[0, 0]) for f in stack] == [11, 12, 13]
    assert np.allclose(ge_io.mean_ge_frames(p, 0, 6, chunk=4), 12.5)
    # stop is clamped, start beyond the end is an error rather than empty data
    assert ge_io.read_ge_frames(p, 4, 99).shape[0] == 2
    with pytest.raises(IndexError):
        ge_io.read_ge_frames(p, 6, 9)


def test_out_of_range_frame_raises_with_real_count(tmp_path):
    p = make_ge(tmp_path / "o.ge1", n=3)
    for bad in (3, -1):
        with pytest.raises(IndexError, match="holds 3"):
            ge_io.read_ge_frame(p, bad)


def test_file_that_is_not_whole_frames_is_rejected(tmp_path):
    p = tmp_path / "bad.ge1"
    p.write_bytes(bytes(8192) + bytes(1000))
    with pytest.raises(ValueError):
        ge_io.ge_layout(str(p))


def test_layout_refreshes_when_file_grows(tmp_path):
    p = tmp_path / "grow.ge1"
    make_ge(p, nrows=512, ncols=512, n=1, header="blank")
    assert ge_io.ge_frame_count(str(p)) == 1
    make_ge(p, nrows=512, ncols=512, n=2, header="blank")
    assert ge_io.ge_frame_count(str(p)) == 2


# ── helpers ──────────────────────────────────────────────────────────────

def test_load_image_takes_frame_index(tmp_path):
    p = make_ge(tmp_path / "l.edf.ge4", n=5, base=50)
    assert np.all(H._load_image(p) == 50)
    assert np.all(H._load_image(p, frame=3) == 53)


def test_source_kind_and_average_field(tmp_path):
    p = make_ge(tmp_path / "a.edf.ge1", n=5, base=0)          # frames 0..4
    assert H.source_kind(p) == "ge"
    assert np.allclose(H.average_field("ge", p), 2.0)
    assert np.allclose(H.average_field("ge", p, idx_start=1, idx_end=3), 2.0)
    assert np.allclose(H.average_field("ge", p, idx_start=3, idx_end=-1), 3.5)
    stack = H.read_frame_range("ge", p, idx_start=1, idx_end=2)
    assert stack.shape == (2, 32, 64) and float(stack[1, 0, 0]) == 2


def test_stack_chunk_matches_hdf5_chunking(tmp_path):
    p = make_ge(tmp_path / "c.edf.ge1", n=7, base=0)
    got = [H.read_ge_stack_chunk(p, k, chunk_size=3, op="mean") for k in range(4)]
    assert [None if g is None else float(g[0, 0]) for g in got] == [1.0, 4.0, 6.0, None]
    whole = H.read_ge_stack_chunk(p, 0, chunk_size=None, op="sum")
    assert float(whole[0, 0]) == sum(range(7))
    sub = H.read_ge_stack_chunk(p, 0, chunk_size=None, op="max", raw_start=2, raw_end=4)
    assert float(sub[0, 0]) == 4


# ── batch source ─────────────────────────────────────────────────────────

def test_ge_source_counts_ids_and_random_access_agree(tmp_path):
    from midas_gui.workers import _GEStackGlobSource
    a = make_ge(tmp_path / "scan_000010.edf.ge1", n=5, base=0)
    b = make_ge(tmp_path / "scan_000011.edf.ge1", n=5, base=100)
    src = _GEStackGlobSource([a, b], chunk_size=2)
    assert src.n_frames == 6                      # ceil(5/2) per file
    items = list(src)
    assert len(items) == src.n_frames
    assert items[0][0] == "scan_000010.edf.frame_0_1"
    assert items[2][0] == "scan_000010.edf.frame_4_4"
    for i, (fid, img) in enumerate(items):
        gid, gimg = src.get(i)
        assert gid == fid and np.array_equal(gimg, img) and img.dtype == np.float64
    assert float(items[3][1][0, 0]) == 100.5      # mean of frames 0,1 of file b
    assert src.raw_window_for_index(3) == (0, 1)  # file-local, restarts per file
    with pytest.raises(IndexError):
        src.get(6)


def test_ge_source_whole_file_and_raw_filter(tmp_path):
    from midas_gui.workers import _GEStackGlobSource
    a = make_ge(tmp_path / "w.edf.ge1", n=5, base=0)
    one = _GEStackGlobSource([a])
    assert one.n_frames == 1
    fid, img = one.get(0)
    assert fid == "w.edf" and np.allclose(img, 2.0)
    part = _GEStackGlobSource([a], raw_start=1, raw_end=3)
    assert np.allclose(part.get(0)[1], 2.0)
    assert part.raw_window_for_index(0) == (1, 3)


def test_open_source_cfg_handles_ge_types(tmp_path):
    from midas_gui.workers import _open_source_cfg, frame_unit_for_cfg
    a = make_ge(tmp_path / "x_000001.edf.ge1", n=4)
    b = make_ge(tmp_path / "x_000002.edf.ge1", n=4)
    s1 = _open_source_cfg({"type": "ge", "path": a, "chunk_size": 2, "combine_op": "mean"})
    assert s1.n_frames == 2
    s2 = _open_source_cfg({"type": "ge_stack_glob", "paths": [a, b],
                           "frame_start": 2, "frame_end": 2})
    assert [Path(p).name for p in s2._paths] == ["x_000002.edf.ge1"]
    assert frame_unit_for_cfg({"type": "ge"}).startswith("frame")
    assert frame_unit_for_cfg({"type": "ge_stack_glob"}).startswith("file")


def test_batch_cli_builds_ge_source_cfg(tmp_path):
    import argparse
    from midas_gui import batch_cli
    p = make_ge(tmp_path / "c.edf.ge1", n=3)
    build = batch_cli._source_cfg
    ns = argparse.Namespace(source_type="ge", source_path=p, source_paths=None,
                            dataset="frames", chunk_size=2, combine_op="mean",
                            frame_start=None, frame_end=None)
    cfg = build(ns)
    assert cfg["type"] == "ge" and cfg["path"] == p and cfg["chunk_size"] == 2
    ns.source_type, ns.source_paths = "ge_stack_glob", [p]
    assert build(ns)["type"] == "ge_stack_glob"


# ── Data Viewer / Batch Integrate loader panel ───────────────────────────

def _app():
    QtWidgets = pytest.importorskip("PyQt5.QtWidgets")
    import midas_gui.widgets as W
    return W, (QtWidgets.QApplication.instance() or QtWidgets.QApplication([]))


def test_viewer_loads_single_ge_file_as_a_frame_stack(tmp_path):
    W, _ = _app()
    p = make_ge(tmp_path / "v.edf.ge2", n=5, base=20)
    panel = W.DataLoaderPanel()
    panel.set_path(p)
    assert panel.n_frames() == 5
    assert panel.data_source_kind() == "loaded"
    panel._set_frame(3)
    assert np.all(panel.current_frame() == 23)
    full = panel.full_stack()
    assert full.shape == (5, 32, 64) and float(full[4, 0, 0]) == 24
    batches = list(panel.iter_raw_batches(1, 5, batch_size=2))
    assert [b.shape[0] for b in batches] == [2, 2] and float(batches[1][0, 0, 0]) == 23


def test_batch_panel_source_cfg_for_ge(tmp_path):
    W, _ = _app()
    a = make_ge(tmp_path / "s_000001.edf.ge1", n=4)
    b = make_ge(tmp_path / "s_000002.edf.ge1", n=4)
    panel = W.DataLoaderPanel(mode="stream")
    panel._path_ed.setText(a)
    cfg = panel.source_cfg()
    assert cfg["type"] == "ge" and cfg["path"] == a
    panel._set_explicit_paths([a, b])
    cfg = panel.source_cfg()
    assert cfg["type"] == "ge_stack_glob" and cfg["paths"] == [a, b]


# ── real beamline file ───────────────────────────────────────────────────

@pytest.mark.skipif(not os.path.exists(REAL_FILE), reason="beamline share not mounted")
def test_real_ge5_scan_file():
    lay = ge_io.ge_layout(REAL_FILE)
    assert (lay.offset, lay.n_frames, lay.shape) == (8192, 1441, (2048, 2048))
    first, last = ge_io.read_ge_frame(REAL_FILE, 0), ge_io.read_ge_frame(REAL_FILE, 1440)
    assert first.shape == (2048, 2048) and 0 < first.mean() < 65535
    assert not np.array_equal(first, last)
