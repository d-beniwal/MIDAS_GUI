"""Fitted frame->omega mapping, run grouping, detector side and hierarchical omega offsets.

Synthetic data only (no beamline files): the readback model reproduces the 3-ID-C pattern (readback
refreshing slower than the frame rate, so values repeat and then jump by more than one frame's
travel), and the offset tests use a three-grain cubic crystal whose spots on one group of panels
carry a known omega offset.
"""
import numpy as np
import pytest

from midas_gui.solve_cell import omega_map as OM
from midas_gui.solve_cell import panel_align as PA

TWO_PI = 2 * np.pi


# ── omega mapping ───────────────────────────────────────────────────────────

def _readback(n=650, step=0.0998, first_move=15, v_frames_per_update=1.0 / 0.947, start=-31.75):
    """Rest at ``start``, then constant speed; readback refreshes every ~1.056 frames (repeats)."""
    t = np.arange(n, dtype=float)
    true = start + np.clip(t - first_move, 0, None) * step
    upd = np.floor(t / v_frames_per_update) * v_frames_per_update     # last refresh time
    rb = start + np.clip(upd - first_move, 0, None) * step
    return true, rb


def test_fit_recovers_step_not_readback_jump():
    true, rb = _readback()
    d = np.diff(rb[(rb >= -30) & (rb <= 29)])
    jump = np.median(d[np.abs(d) > 1e-6])
    assert jump > 0.104                     # what the old median-difference estimator returned
    m = OM.omega_mapping(rb, None, start=-30.0, end=29.0)
    assert m["step"] == pytest.approx(0.0998, abs=2e-5)
    # every frame in the window within the readback quantisation of the truth (constant lag removed)
    sel = slice(m["first_idx"], m["last_idx"] + 1)
    err = m["omega_per_frame"][sel] - true[sel]
    assert np.ptp(err) < 0.02
    assert -30.0 <= m["ref_deg"] <= -30.0 + 0.0998
    assert m["omega_per_frame"][m["last_idx"]] <= 29.0


def test_fit_uses_frame_counter_for_dropped_frames():
    true, rb = _readback()
    keep = np.ones(true.size, bool)
    keep[300:310] = False                    # 10 frames dropped: gap in the counter, not in the file
    cnt = np.arange(true.size)[keep].astype(float)
    m = OM.omega_mapping(rb[keep], cnt, start=-30.0, end=29.0)
    assert m["dropped_frames"] and m["dropped_frames"][0]["missing"] == 10
    sel = slice(m["first_idx"], m["last_idx"] + 1)
    assert np.abs(m["omega_per_frame"][sel] - true[keep][sel]).max() < 0.06
    # the file-index fit would be off by ~1 deg after the gap
    m2 = OM.omega_mapping(rb[keep], None, start=-30.0, end=29.0)
    assert np.abs(m2["omega_per_frame"][sel] - true[keep][sel]).max() > 0.3


def test_fit_clips_frozen_readback():
    true, rb = _readback()
    rb = rb.copy()
    rb[200:260] = rb[200]                    # readback froze for 60 frames
    m = OM.omega_mapping(rb, None, start=-30.0, end=29.0)
    assert m["fit"]["n_clipped"] >= 40
    assert m["step"] == pytest.approx(0.0998, abs=1e-4)


def test_fit_errors_outside_range():
    _true, rb = _readback()
    with pytest.raises(ValueError):
        OM.omega_mapping(rb, None, start=100.0, end=120.0)


# ── grouping ────────────────────────────────────────────────────────────────

def test_infer_run_groups_splits_at_long_gap():
    # 6 scans 160 s apart (13 s long), 6.5 min pause, 3 more
    t0 = [0, 160, 320, 480, 640, 800, 1190, 1350, 1510]
    times = {i + 1: (t, t + 13) for i, t in enumerate(t0)}
    g = OM.infer_run_groups(times)
    assert [g[i] for i in range(1, 10)] == ["run1"] * 6 + ["run2"] * 3
    assert OM.infer_run_groups({1: (0, 13), 2: (500, 513)}) == {1: "run1", 2: "run1"}
    assert OM.infer_run_groups({1: None}) == {}


def test_panel_side_from_beam_centre():
    assert OM.panel_side({"BC_y": -268.0, "nrpixels_y": 1028}) == "lab_y-"
    assert OM.panel_side({"BC_y": 2064.0, "nrpixels_y": 1028}) == "lab_y+"


# ── hierarchical offsets ────────────────────────────────────────────────────

def _rot(rng):
    from scipy.spatial.transform import Rotation
    return Rotation.random(random_state=rng).as_matrix()


def _crystal(seed=0, n_grains=3, a=4.1569, gmax=1.3, offsets=None, noise_deg=0.02):
    """Spots of ``n_grains`` cubic grains on 6 panels; panels 4-6 (group B) recorded with omega
    MINUS ``offsets['B']`` so that adding the offset restores the truth."""
    from midas_gui.solve_cell.geometry_adapter import sample_to_qlab
    rng = np.random.default_rng(seed)
    B = np.eye(3) / a
    rng_h = np.arange(-6, 7)
    H = np.array(np.meshgrid(rng_h, rng_h, rng_h)).reshape(3, -1).T
    H = H[(np.abs(H).sum(1) > 0) & (np.linalg.norm(H / a, axis=1) < gmax)]
    UBs, q, om, pid = [], [], [], []
    offsets = offsets or {}
    for k in range(n_grains):
        UB = _rot(rng) @ B
        UBs.append(UB)
        h = H[rng.choice(len(H), 60, replace=False)]
        g = (UB @ h.T).T
        w = rng.uniform(-30, 29, len(g))
        p = rng.integers(1, 7, len(g))
        # small angular noise on the sample-frame vector
        from scipy.spatial.transform import Rotation
        g = np.stack([Rotation.from_rotvec(np.radians(noise_deg) * rng.normal(size=3)).apply(x) for x in g])
        ql = sample_to_qlab(g * TWO_PI, w)
        rec = w - np.array([offsets.get(int(x), offsets.get("B" if x >= 4 else "A", 0.0)) for x in p])
        q.append(ql); om.append(rec); pid.append(p)
    groups = {i: ("A" if i <= 3 else "B") for i in range(1, 7)}
    return np.vstack(q), np.concatenate(om), np.concatenate(pid), UBs, groups


def test_group_offset_recovered():
    q, om, pid, UBs, groups = _crystal(offsets={"B": -0.6})
    res = PA.fit_group_offsets(q, om, pid, groups, UBs)
    assert res["reference_group"] in ("A", "B")
    rel = res["offsets"]["B"] - res["offsets"]["A"]
    assert rel == pytest.approx(-0.6, abs=0.02)
    sg = res["sigma"]["B" if res["reference_group"] == "A" else "A"]
    assert 0 < sg < 0.02
    assert res["n_matched_after"] > res["n_matched_before"]


def test_panel_screen_rejects_when_no_panel_offset():
    q, om, pid, UBs, groups = _crystal(seed=1, offsets={"B": -0.6})
    gres = PA.fit_group_offsets(q, om, pid, groups, UBs)
    scr = PA.screen_panel_offsets(q, om, pid, groups, gres["offsets"], gres["UBs"])
    assert scr["accepted"] == {}
    res = PA.align_omega_offsets(q, om, pid, groups, UBs)
    assert res["panel"]["accepted"] == {} and res["excluded_from_group_fit"] == []
    assert all(abs(r["d_deg"]) < 0.05 for r in scr["panels"])


def test_panel_screen_accepts_real_panel_offset():
    q, om, pid, UBs, groups = _crystal(seed=2, offsets={"B": -0.6, 5: -0.6 + 0.3})
    res = PA.align_omega_offsets(q, om, pid, groups, UBs)
    scr = res["panel"]
    assert set(scr["accepted"]) == {5}
    assert res["excluded_from_group_fit"] == [5]
    ref = res["group"]["reference_group"]
    other = "B" if ref == "A" else "A"
    rel_b = (res["group"]["offsets"]["B"] - res["group"]["offsets"]["A"])
    assert rel_b == pytest.approx(-0.6, abs=0.03)
    assert res["panel_offsets"][5] - res["panel_offsets"][4] == pytest.approx(0.3, abs=0.06)


def test_apply_offsets_with_wedge_round_trip():
    from midas_gui.solve_cell.geometry_adapter import sample_to_qlab, qlab_to_sample
    rng = np.random.default_rng(3)
    g = rng.normal(size=(20, 3))
    w = rng.uniform(-30, 30, 20)
    ql = sample_to_qlab(g, w, wedge_deg=-0.28)
    assert np.allclose(qlab_to_sample(ql, w, wedge_deg=-0.28), g, atol=1e-10)
    om, qs = PA.apply_omega_offsets(ql, w - 0.5, np.ones(20, int), {1: 0.5}, wedge_deg=-0.28)
    assert np.allclose(qs, g, atol=1e-10) and np.allclose(om, w)


# ── headless wiring ─────────────────────────────────────────────────────────

def _scan_h5(tmp_path, name="scan.h5", t0=1.16e9, drop=None):
    import h5py
    true, rb = _readback()
    n = true.size
    keep = np.ones(n, bool)
    if drop is not None:
        keep[drop] = False
    path = tmp_path / name
    with h5py.File(path, "w") as f:
        f.create_dataset("entry/data/data", data=np.zeros((int(keep.sum()), 4, 4), np.uint32))
        f.create_dataset("entry/instrument/sample_stage/omega", data=rb[keep])
        f.create_dataset(OM.UID_FIELD_DEFAULT, data=np.arange(n)[keep].astype(np.int32))
        ts = t0 + 0.02 * np.arange(n)[keep]
        f.create_dataset(OM.TS_SEC_FIELD, data=np.floor(ts).astype(np.uint32))
        f.create_dataset(OM.TS_NSEC_FIELD, data=((ts - np.floor(ts)) * 1e9).astype(np.uint32))
    return path, true[keep]


def test_resolve_omega_fit_mode_is_default_with_field(tmp_path):
    from midas_gui.solve_cell import headless as H
    path, true = _scan_h5(tmp_path, drop=slice(300, 305))
    om = H.resolve_omega(str(path), {"start": -30.0, "end": 29.0,
                                     "field": "entry/instrument/sample_stage/omega"}, None, true.size)
    assert om["mode"] == "fit" and om["counter"] == "NDArrayUniqueId"
    assert om["step"] == pytest.approx(0.0998, abs=2e-5)
    assert om["dropped_frames"][0]["missing"] == 5
    sel = slice(om["first_idx"], om["last_idx"] + 1)
    assert np.ptp(om["omega_per_frame"][sel] - true[sel]) < 0.02
    assert om["t_first"] == pytest.approx(1.16e9 + OM.EPICS_EPOCH_OFFSET_S)
    # explicit step keeps the nominal mapping (old specs unchanged)
    nom = H.resolve_omega(str(path), {"start": -30.0, "end": 29.0, "step": 0.1,
                                      "field": "entry/instrument/sample_stage/omega"}, None, true.size)
    assert nom["mode"] == "nominal" and nom["step"] == 0.1 and nom["ref_deg"] == -30.0


def test_resolve_groups_run_side_explicit():
    from midas_gui.solve_cell import headless as H
    info = {}
    for i, t in enumerate([0, 160, 320, 480, 640, 800, 1190, 1350, 1510]):
        info[i + 1] = {"t_first": t, "t_last": t + 13, "side": "lab_y+" if i < 6 else "lab_y-"}
    g, src = H.resolve_groups({}, info)
    assert src.startswith("run") and g[1] == "run1" and g[9] == "run2"
    g, src = H.resolve_groups({"align": {"group_by": "side", "groups": {"2": "odd"}}}, info)
    assert g[1] == "lab_y+" and g[9] == "lab_y-" and g[2] == "odd" and "explicit" in src
    info[3]["t_first"] = None
    g, src = H.resolve_groups({}, info)
    assert src.startswith("side")
    with pytest.raises(H.SpecError):
        H.resolve_groups({"align": {"group_by": "bogus"}}, info)


def test_shift_spot_omega_recomputes_qsample():
    import pandas as pd
    from midas_gui.solve_cell import headless as H
    from midas_gui.solve_cell.geometry_adapter import sample_to_qlab
    rng = np.random.default_rng(4)
    g = rng.normal(size=(10, 3))
    w = rng.uniform(-30, 30, 10)
    ql = sample_to_qlab(g, w, wedge_deg=-0.28)
    df = pd.DataFrame({"panel_id": [1] * 5 + [2] * 5, "omega_deg": w - np.r_[[0.0] * 5, [0.6] * 5]})
    for i, a in enumerate("xyz"):
        df[f"qlab_{a}"] = ql[:, i]
        df[f"qsample_{a}"] = 0.0
    H._shift_spot_omega(df, {1: 0.0, 2: 0.6}, {1: -0.28, 2: -0.28})
    m = df["panel_id"] == 2
    assert np.allclose(df.loc[m, ["qsample_x", "qsample_y", "qsample_z"]].to_numpy(), g[5:], atol=1e-10)
    assert np.allclose(df.loc[m, "omega_deg"], w[5:])
