"""Solve Cell beamline profiles (``beamline_profiles``) and raw-frame sources (``frame_source``)."""
import numpy as np
import pytest
import tifffile

from midas_gui.solve_cell import beamline_profiles as BP
from midas_gui.solve_cell import frame_source as FS

LOG = """Data collection values for: Ruby_exp10_P1

Sample stack: BMDHP, Detector: 1M

Timestamp              File Name                         Cen X    Cen Y    Sam Z   Det. Y    Start      End  Images  Exp. time        CPS

07 Jun 2026 16:38:13   {name}                0.482   -1.030    3.380  120.000  -160.00   160.00   {n}       0.999   23778469
"""


def _series(tmp_path, stem="Ruby_exp10_", n=12, shape=(5, 7), pad=5, log=True, log_name=None, start=1,
            row_name=None):
    rng = np.random.default_rng(0)
    frames = []
    for i in range(n):
        a = rng.integers(0, 50, shape).astype(np.int32)
        a[0, 0] = -1                      # gap pixel
        a[1, 2] = -2                      # dead pixel
        a[2, 3] = 100 + i                 # frame marker
        tifffile.imwrite(tmp_path / f"{stem}{start + i:0{pad}d}.tif", a)
        frames.append(a)
    if log:
        (tmp_path / (log_name or f"{stem}P1.txt")).write_text(LOG.format(name=row_name or f"{stem}001.tif", n=n))
    return frames


def test_tiff_stack_reads_like_a_dataset(tmp_path):
    frames = _series(tmp_path)
    (tmp_path / "._Ruby_exp10_00001.tif").write_bytes(b"junk")          # AppleDouble ignored
    tifffile.imwrite(tmp_path / "Other_00001.tif", np.zeros((5, 7), np.int32))
    with FS.open_frames(tmp_path / "Ruby_exp10_00003.tif", "whatever") as st:
        assert st.shape == (12, 5, 7) and st.ndim == 3 and st.dtype == np.uint32
        a = st[2:5]
        assert a.shape == (3, 5, 7)
        assert [int(f[2, 3]) for f in a] == [102, 103, 104]
        assert int(st[-1][2, 3]) == 111
        assert int(a[0, 0, 0]) == int(FS.SENTINEL_U32) and int(a[0, 1, 2]) == int(FS.SENTINEL_U32)
        good = frames[2] >= 0
        assert np.array_equal(a[0][good], frames[2][good].astype(np.uint32))
        assert st[np.array([0, 11])].shape == (2, 5, 7)


def test_tiff_series_refuses_gap(tmp_path):
    _series(tmp_path, n=5, log=False)
    (tmp_path / "Ruby_exp10_00003.tif").unlink()
    with pytest.raises(ValueError, match="not contiguous"):
        FS.tiff_series(tmp_path / "Ruby_exp10_00001.tif")


def test_h5_frames_unchanged(tmp_path):
    h5py = pytest.importorskip("h5py")
    p = tmp_path / "d.h5"
    with h5py.File(p, "w") as f:
        f["entry/data/data"] = np.arange(24, dtype=np.uint32).reshape(2, 3, 4)
    with FS.open_frames(p, "entry/data/data   (2, 3, 4)") as d:
        assert d.shape == (2, 3, 4) and int(d[1:2][0, 0, 0]) == 12
    assert FS.frames_shape(p, "entry/data/data") == (2, 3, 4)


def test_log_parse_and_lookup(tmp_path):
    _series(tmp_path, stem="LaB6_P1_C1_D1s_", n=4, log_name="LaB6_P1.txt", row_name="LaB6_001.tif")
    _series(tmp_path, stem="Ruby_exp10_", n=4)
    row = BP.parse_16bmd_log(tmp_path / "Ruby_exp10_P1.txt")
    assert row["omega_start"] == -160 and row["omega_end"] == 160 and row["images"] == 4
    assert row["exposure_s"] == pytest.approx(0.999) and row["det_y_mm"] == 120
    assert BP.find_16bmd_log(tmp_path / "Ruby_exp10_00001.tif").name == "Ruby_exp10_P1.txt"
    # the macro-suffixed series has a log named after the base stem only (LaB6_P1.txt -> 'LaB6_001.tif')
    assert BP.find_16bmd_log(tmp_path / "LaB6_P1_C1_D1s_00001.tif").name == "LaB6_P1.txt"


def test_segments_fold_short_tail():
    assert BP.segments(0, 3200, 400) == [(a, a + 400) for a in range(0, 3200, 400)]
    assert BP.segments(0, 1030, 400) == [(0, 400), (400, 800), (800, 1030)]
    assert BP.segments(0, 900, 400) == [(0, 400), (400, 900)]
    assert BP.segments(100, 1300, 400) == [(100, 500), (500, 900), (900, 1300)]


def test_expand_16bmd_omega_and_panels(tmp_path):
    _series(tmp_path, n=12)
    calib = tmp_path / "p.txt"
    calib.write_text("Lsd 1\n")
    spec = {"beamline": "16-BM-D", "project_path": "x.h5", "calibration": str(calib),
            "scan": {"first_file": str(tmp_path / "Ruby_exp10_00001.tif"), "segment_frames": 7},
            "blobs": {"threshold": 8}, "align": {"n_domains": 2}}
    s = BP.expand_spec(spec)
    assert s["beamline"] == "16-BM-D" and "scan" not in s and "calibration" not in s
    step = 320.0 / 12
    assert [p["frame_range"] for p in s["panels"]] == [[0, 7], [7, 12]]
    p1, p2 = s["panels"]
    assert p1["dataset"] == FS.TIFF_DATASET and p1["calibration"] == str(calib)
    assert p1["omega"]["mode"] == "nominal" and p1["omega"]["first_idx"] == 0
    assert p1["omega"]["start"] == pytest.approx(-160 + 0.5 * step)          # frame centre
    assert p2["omega"]["start"] == pytest.approx(-160 + 7.5 * step)
    assert p2["omega"]["end"] == pytest.approx(-160 + 11.5 * step)
    assert round((p2["omega"]["end"] - p2["omega"]["start"]) / p2["omega"]["step"]) == 4
    assert s["align"] == {"enabled": False, "group_by": "none", "n_domains": 2}   # user keys kept
    assert s["material_filter"]["enabled"] is False and s["blobs"] == {"threshold": 8}
    assert s["beamline_info"]["omega_step"] == pytest.approx(step) and not s["beamline_info"]["warnings"]


def test_expand_passthrough_for_s3idc():
    spec = {"project_path": "x.h5", "data_path": "a.h5"}
    assert BP.expand_spec(spec) is spec
    assert BP.expand_spec({**spec, "beamline": "S3IDC"})["data_path"] == "a.h5"
    with pytest.raises(ValueError, match="unknown"):
        BP.expand_spec({**spec, "beamline": "nope"})


def test_headless_panel_build_from_tiff(tmp_path):
    """The headless panel builder accepts a 16-BM-D segment: shape, omega window and sub-stack load."""
    from midas_gui.solve_cell import headless as H
    _series(tmp_path, n=12, shape=(6, 8))
    s = BP.expand_spec({"beamline": "16-BM-D", "calibration": "unused",
                        "scan": {"first_file": str(tmp_path / "Ruby_exp10_00001.tif"), "segment_frames": 6}})
    p = s["panels"][1]
    assert H._h5_shape(p["data_path"], p["dataset"]) == (12, 6, 8)
    om = H.resolve_omega(p["data_path"], p["omega"], tuple(p["frame_range"]), 12)
    assert (om["first_idx"], om["last_idx"]) == (6, 11)
    assert om["ref_deg"] == pytest.approx(-160 + 6.5 * 320 / 12)
    st = H._load_frames(p["data_path"], p["dataset"], 6, 12)
    assert st.shape == (6, 6, 8) and int(st[0][2, 3]) == 106
    assert H._scan_times(p["data_path"]) == (None, None)


# ── multi-grain ab-initio options (index.strongest_n list, claim_ang_tol_deg "auto") ──────────────

def test_auto_claim_gate_from_spot_omega_width():
    import pandas as pd
    from midas_gui.solve_cell.headless import _auto_claim_deg
    info = {1: {"om": {"step": 0.1}}}
    sharp = pd.DataFrame({"panel_id": 1, "integrated": np.arange(600.0), "omega_width_frames": 0.35})
    mosaic = sharp.assign(omega_width_frames=7.0)
    assert _auto_claim_deg(sharp, info, {"strongest_n": [500]}) == 0.3       # floor
    assert _auto_claim_deg(mosaic, info, {"strongest_n": 500}) == pytest.approx(1.05)


def test_strongest_n_list_prefers_the_smallest_cell(monkeypatch):
    """A supercell claims as many spots as its cell: the smallest cell within 10 % of the best wins."""
    import pandas as pd
    from midas_gui.solve_cell import headless as H
    fake = {500: ([4.76, 5.13, 8.25, 74.5, 89.8, 117.6], 129),       # 2x supercell (V ~ 171)
            200: ([4.77, 4.76, 5.13, 62.4, 62.3, 59.9], 125),        # V ~ 85
            100: ([4.6, 6.8, 13.1, 101.8, 80.9, 92.9], 74)}

    def one(cand_df, index_cfg, sigma_g, fields, pooled_dir, round_k, n):
        cell, k = fake[n]
        m = np.zeros(len(cand_df), bool)
        m[:k] = True
        return {"r": {"cell": cell, "rms_drlv": 0.01}, "mask": m, "ab_status": "", "strongest_n": n}

    from midas_gui.solve_cell import accel
    monkeypatch.setattr(H, "_index_once_strongest", one)
    monkeypatch.setattr(accel, "map_processes", lambda *a, **k: None)   # worker processes would not see the patch
    df = pd.DataFrame({"integrated": np.ones(3000)})
    best = H._index_once_strongest_best(df, {"method": "ab_initio"}, 0.005, {}, None, 0, [500, 200, 100])
    assert best["strongest_n"] == 200


def test_supercell_solution_is_reduced_from_its_own_indices():
    from midas_gui.solve_cell import pipeline as SP
    from midas_gui.solve_cell.headless import _reduce_supercell
    rng = np.random.default_rng(0)
    UB0 = np.linalg.qr(rng.normal(size=(3, 3)))[0] / 4.157           # true cubic cell, random orientation
    h = np.array(list(np.ndindex(9, 9, 9))) - 4
    h = h[(np.abs(h).sum(1) > 0) & (np.linalg.norm(h, axis=1) < 4.2)]
    g = (UB0 @ h.T).T * 2 * np.pi + rng.normal(scale=1e-4, size=(len(h), 3))
    UBs = UB0 @ np.linalg.inv(np.diag([1, 1, 2])).T                   # c doubled
    hs = np.rint((np.linalg.inv(UBs) @ (g.T / (2 * np.pi))).T).astype(int)
    sup = SP.refit_domain(hs, g, 0.005)
    red = _reduce_supercell(sup, g, np.ones(len(g), bool), 0.005)
    assert red is not None and np.allclose(sorted(red["cell"][:3]), [4.157] * 3, atol=1e-3)
    assert _reduce_supercell(SP.refit_domain(h, g, 0.005), g, np.ones(len(g), bool), 0.005) is None
