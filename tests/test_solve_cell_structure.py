"""Solve Cell -> midas-sx bridge, spot recovery, integration and structure refinement (synthetic data).

A synthetic panel (HDF5, raw frame = calibration frame flipped in rows, i.e. ImTransOpt 2) holds Gaussian
spots of a cubic two-atom crystal whose integrated counts are k F^2 L P at the predicted Ewald crossings,
on a Poisson background. Some spots are left out of the "ingest" blob list; the recover stage must find
them, the decoys must not pass, integration + merge must give F2 proportional to the truth, and the
refinement must bring a displaced coordinate back.
"""
import math

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("midas_sx")
h5py = pytest.importorskip("h5py")

from midas_gui.solve_cell import recover as RC  # noqa: E402
from midas_gui.solve_cell import structure as ST  # noqa: E402
from midas_gui.solve_cell import sx_bridge as SB  # noqa: E402


# ── point maps and omega bookkeeping ─────────────────────────────────────────

@pytest.mark.parametrize("codes", [[], [1], [2], [3], [1, 2], [2, 3], [3, 1], [1, 2, 3]])
def test_calib_raw_roundtrip(codes):
    rng = np.random.default_rng(0)
    shape = (37, 53)
    r, c = rng.uniform(0, shape[0] - 1, 50), rng.uniform(0, shape[1] - 1, 50)
    rc, cc = SB.spots_to_calib(r, c, shape, codes)
    r2, c2 = SB.calib_to_raw(rc, cc, shape, codes)
    assert np.allclose(r, r2) and np.allclose(c, c2)
    # and the array transform agrees with the point map
    a = np.zeros(shape)
    i, j = 5, 41
    a[i, j] = 1.0
    t = SB._to_calib_array(a, codes)
    ti, tj = np.unravel_index(np.argmax(t), t.shape)
    pr, pc = SB.spots_to_calib(np.array([i]), np.array([j]), shape, codes)
    assert (ti, tj) == (int(round(pr[0])), int(round(pc[0])))


def test_scan_matches_solve_cell_omega():
    ps = SB.PanelScan(1, "x.h5", {"Lsd": 1e5, "BC_y": 10, "BC_z": 10, "px_um": 75, "wavelength_A": 0.5,
                                  "nrpixels_y": 20, "nrpixels_z": 20}, first_idx=40, last_idx=139,
                      omega_ref_deg=-30.0, omega_step_deg=0.1)
    k = np.array([0.0, 3.4, 99.0])
    assert np.allclose(SB.panel_scan(ps).omega_of(k), ps.omega_of_window_frame(k))
    assert ps.n_frames == 100


# ── synthetic panel ──────────────────────────────────────────────────────────

A_CELL = 4.16
WL = 0.4959
X_B = 0.1996


def _crystal(x_b=X_B):
    return ST.load_model({"cell": [A_CELL] * 3 + [90] * 3, "space_group": 221,
                          "atoms": [{"label": "La", "element": "La", "xyz": [0, 0, 0], "B": 0.3},
                                    {"label": "B", "element": "B", "xyz": [x_b, 0.5, 0.5], "B": 0.4}]})


def _rot(ax, ang):
    ax = np.asarray(ax, float) / np.linalg.norm(ax)
    K = np.array([[0, -ax[2], ax[1]], [ax[2], 0, -ax[0]], [-ax[1], ax[0], 0]])
    return np.eye(3) + math.sin(ang) * K + (1 - math.cos(ang)) * K @ K


@pytest.fixture(scope="module")
def synth(tmp_path_factory):
    import torch
    from midas_hkls import corrections as C
    from midas_sx.geometry import spot_directions
    from midas_sx.predict import enumerate_hkl, predicted_crossings
    from midas_sx.refine import RefineModel
    tmp = tmp_path_factory.mktemp("sx")
    n_pix, n_frames = 320, 120
    geom_cfg = {"Lsd": 28000.0, "BC_y": 160.0, "BC_z": 160.0, "px_um": 100.0, "wavelength_A": WL,
                "nrpixels_y": n_pix, "nrpixels_z": n_pix, "ty": 0.0, "tz": 0.0, "im_trans": [2]}
    ps = SB.PanelScan(1, str(tmp / "panel.h5"), geom_cfg, first_idx=0, last_idx=n_frames - 1,
                      omega_ref_deg=-60.0, omega_step_deg=1.0, tx_deg=0.0, wedge_deg=0.0)
    geom, scan = SB.panel_geometry(ps), SB.panel_scan(ps)
    cr = _crystal()
    U = _rot([0.3, -0.5, 0.8], 0.7)
    hkl = enumerate_hkl(cr.lattice, SB.corner_d_min(geom), cr.space_group)
    pc = predicted_crossings(U, cr.lattice, hkl, geom, scan, margin_px=8.0)
    pc = pc[(pc.frame > 4) & (pc.frame < n_frames - 5)].reset_index(drop=True)
    model = RefineModel(cr)
    x = model.x0()
    x[0] = 1.0
    f2 = model.make_f2(pc[["h", "k", "l"]].to_numpy(int))(torch.tensor(x)).detach().numpy()
    s, tth, eta = spot_directions(pc.row.to_numpy(), pc.col.to_numpy(), geom)
    L = C.rotation_lorentz(s, min_abs=1e-3)
    P = C.polarization_factor(tth, eta, pol_fraction=0.99, pol_plane_eta_deg=90.0)
    keep = np.isfinite(L) & (tth > 3.0)
    pc, f2, L, P = pc[keep].reset_index(drop=True), f2[keep], L[keep], P[keep]
    counts = 3e4 * f2 / f2.max() * L * P / np.median(L * P) + 200.0
    rng = np.random.default_rng(1)
    calib = rng.poisson(2.0, size=(n_frames, n_pix, n_pix)).astype(np.float32)
    ff, rr, cc = np.ogrid[:n_frames, :n_pix, :n_pix]
    for (f, r, c), A in zip(pc[["frame", "row", "col"]].to_numpy(), counts):
        sl = (slice(max(int(f) - 4, 0), int(f) + 5), slice(int(r) - 6, int(r) + 7), slice(int(c) - 6, int(c) + 7))
        g = np.exp(-0.5 * (((ff[sl[0]] - f) / 0.6) ** 2 + ((rr[:, sl[1]] - r) / 1.0) ** 2 + ((cc[:, :, sl[2]] - c) / 1.0) ** 2))
        g = g / g.sum() * A
        calib[sl] += rng.poisson(g).astype(np.float32)
    raw = calib[:, ::-1, :]                          # ImTransOpt 2: the raw frame is the calibration frame flipped in rows
    with h5py.File(ps.data_path, "w") as h:
        h.create_dataset("entry/data/data", data=raw.astype(np.uint32))
    # "ingest": every spot except every 4th one, in RAW coordinates, claimed by Domain 1
    drop = np.zeros(len(pc), bool)
    drop[::4] = True
    rr_raw, cc_raw = SB.calib_to_raw(pc.row.to_numpy(), pc.col.to_numpy(), (n_pix, n_pix), [2])
    om = ps.omega_of_window_frame(pc.frame.to_numpy())
    ql = torch.as_tensor(np.zeros((len(pc), 3)))
    from midas_defect.geometry import pixel_to_qlab, qlab_to_qsample
    ql = pixel_to_qlab(pc.row.to_numpy(), pc.col.to_numpy(), geom, device="cpu")
    qs = qlab_to_qsample(ql, torch.deg2rad(torch.as_tensor(om, dtype=ql.dtype)), 0.0).detach().cpu().numpy()
    spots = pd.DataFrame({"panel_id": 1, "spot_id": np.arange(len(pc)), "frame": pc.frame.to_numpy(),
                          "row": rr_raw, "col": cc_raw, "integrated": counts,
                          "qsample_x": qs[:, 0], "qsample_y": qs[:, 1], "qsample_z": qs[:, 2]})[~drop].reset_index(drop=True)
    from midas_sx.assign import reciprocal_basis
    UB = U @ reciprocal_basis(cr.lattice)            # 1/d, the reference setting
    inputs = ST.StructureInputs(panels=[ps], spots=spots,
                                domains=[{"label": "Domain 1", "UB": UB, "spot_ids": spots.spot_id.to_numpy()}],
                                crystal=cr)
    return {"inputs": inputs, "pc": pc, "drop": drop, "f2": f2, "U": U, "ps": ps}


def test_domain_orientation_recovers_U(synth):
    inp = synth["inputs"]
    of = ST.orient_domains(inp)["Domain 1"]
    D = of.U.T @ synth["U"]
    ang = math.degrees(math.acos(np.clip((np.trace(D) - 1) / 2, -1, 1)))
    assert ang < 0.05
    assert of.n_indexed >= 0.95 * of.n_input


def test_domain_orientation_permuted_setting(synth):
    from midas_sx.assign import reciprocal_basis
    cr = synth["inputs"].crystal
    P = np.array([[0, 1, 0], [0, 0, -1], [-1, 0, 0]], float)   # a signed permutation (det +1)
    UB = synth["U"] @ reciprocal_basis(cr.lattice) @ P
    of = SB.domain_orientation(UB, cr.lattice)
    # the found U equals the true one up to a cubic symmetry operation
    D = of.U.T @ synth["U"]
    assert np.allclose(np.abs(D), np.round(np.abs(D)), atol=1e-6)


def test_recover_finds_dropped_spots(synth):
    inp = synth["inputs"]
    res = ST.run_recover(inp)
    P = res["predictions"]
    pc, drop = synth["pc"], synth["drop"]
    key = lambda d: list(zip(d.h, d.k, d.l, np.round(d.frame, 1)))
    st = dict(zip(key(P), P.status))
    dropped = [st.get(k) for k in key(pc[drop])]
    kept = [st.get(k) for k in key(pc[~drop])]
    reachable = [x for x in dropped if x not in ("edge", "masked")]     # a box on the window edge is not searched
    assert len(reachable) >= 6 and reachable.count("recovered") >= 0.9 * len(reachable)
    assert kept.count("found") >= 0.9 * len(kept)
    # the decoys (pure background) stay below the threshold
    D = res["decoys"]
    thr = res["per_panel"]["1"]["threshold"]
    assert len(D) >= 50
    assert np.mean((D.isig >= thr) & ~D.on_edge.astype(bool)) <= 0.01
    rs = res["recovered_spots"]
    assert set(rs.miss_reason) <= {"other", "below_threshold", "single_frame", "small_volume",
                                   "single_frame+small_volume", "below_threshold+single_frame+small_volume",
                                   "below_threshold+small_volume", "below_threshold+single_frame"}
    synth["recover"] = res


def test_integrate_and_refine(synth):
    inp = synth["inputs"]
    res = synth.get("recover") or ST.run_recover(inp)
    ig = ST.run_integrate(inp, res, ST.IntegrateConfig(pol_plane=90.0, scale="group"))
    tabs = ST.chosen_tables(ig)
    M = tabs["Domain 1"]
    assert len(M) >= 10
    obs = ig["by_plane"]["90.0"]["obs"]
    assert {"blob", "recovered"} <= set(obs.source)
    # merged F2 proportional to the truth (one scale)
    from midas_sx.refine import RefineModel
    import torch
    model = RefineModel(inp.crystal)
    x = model.x0()
    x[0] = 1.0
    f2_true = model.make_f2(M[["h", "k", "l"]].to_numpy(int))(torch.tensor(x)).detach().numpy()
    ok = M.F2 / M.sigF2 > 5
    k = np.median(M.F2[ok] / f2_true[ok])
    rel = np.abs(M.F2[ok] / (k * f2_true[ok]) - 1.0)
    assert np.median(rel) < 0.05
    # refinement from a displaced boron returns to the truth
    start = _crystal(x_b=X_B + 0.01)
    rf = ST.run_refine(start, tabs, ST.RefineConfig(n_starts=2, n_null=1))
    b = [a for a in rf["main"]["atoms"] if a["label"] == "B"][0]
    assert rf["main"]["converged"]
    assert abs(b["xyz"][0] - X_B) < 0.003
    # perturbed starts are compared on absolute positions: on clean data they agree
    sp = rf["start_spread"]
    assert sp is not None and sp["disagree"] == [], sp
    assert max(sp["max_start_offset_A_by_atom"].values()) > 0.04 > sp["max_dev_A_by_atom"]["B"]
    assert rf["null"] and not rf["null"][0]["converged"] or rf["null"][0]["R1"] > 2 * rf["main"]["R1"]


def test_project_roundtrip(tmp_path, synth):
    """record_stage / read back through project.write_solve_cell_structure."""
    from midas_gui import project
    p = tmp_path / "p.h5"
    project.create_project(str(p), "p")
    project.write_solve_cell_ingest(str(p), meta={"panels": {}}, spots_df=synth["inputs"].spots)
    project.write_solve_cell_index(str(p), meta={"domains": []})
    res = synth.get("recover") or ST.run_recover(synth["inputs"])
    ST.record_stage(str(p), "recover", res)
    srec = project.read_solve_cell_structure(str(p))
    assert "recover" in srec and len(srec["recover"]["tables"]["predictions"]) == len(res["predictions"])
    back = ST.recover_from_record(srec)
    assert set(back["predictions"].status) == set(res["predictions"].status)
    # a new index drops the structure section
    project.write_solve_cell_index(str(p), meta={"domains": []})
    assert project.read_solve_cell_structure(str(p)) == {}


# ─────────────────────────────────────────────────────────────────────────────
#  GUI: steps 6-8 through the real Solve Cell tab
# ─────────────────────────────────────────────────────────────────────────────

def test_parse_atoms_and_summary():
    from midas_gui.solve_cell_structure_view import parse_atoms, summary_html
    at = parse_atoms("La1 La 0 0 0  # corner\nB1 B 0.1996 1/2 1/2 0.4\n\n")
    assert at[1]["xyz"] == [0.1996, 0.5, 0.5] and at[1]["B"] == 0.4 and "B" not in at[0]
    with pytest.raises(ValueError):
        parse_atoms("La 0 0 0")
    assert "No structure steps" in summary_html({})


def _wait(app, stages, timeout_s=600):
    import time
    t0 = time.time()
    while stages.busy() and time.time() - t0 < timeout_s:
        app.processEvents(); time.sleep(0.02)
    for _ in range(20):
        app.processEvents()
    assert not stages.busy()


@pytest.mark.forked
def test_gui_stages_6_to_8(tmp_path, synth):
    QtWidgets = pytest.importorskip("PyQt5.QtWidgets")
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    from types import SimpleNamespace
    from midas_gui import project
    from midas_gui.tab_solve_cell import SolveCellTab
    from midas_gui.solve_cell_structure_view import StructureStages
    inp, ps = synth["inputs"], synth["ps"]
    t = SolveCellTab()
    t._agent_mode = True
    st = t._structure
    assert not st._recover_btn.isEnabled()                       # nothing indexed yet
    geom_rec = dict(ps.geometry, omega_ref_frame_idx=ps.first_idx, omega_last_frame_idx=ps.last_idx,
                    omega_ref_deg=ps.omega_ref_deg, omega_step_deg=ps.omega_step_deg, tx=0.0, wedge_deg=0.0)
    t._spots_df = inp.spots.copy()
    t._sc_ingest_meta = {"panels": {"1": {"panel_id": 1, "geometry_cfg": geom_rec,
                                          "state": {"loader": {"path": ps.data_path, "dataset": "entry/data/data"}}}},
                         "fields": {"blob_minframes": 2}}
    t._candidate_df = t._spots_df.reset_index(drop=True)
    c = [A_CELL] * 3 + [90.0] * 3
    res = {"UB": inp.domains[0]["UB"], "cell": c, "cell_sigma": [0.0] * 6, "conventional_cell": c,
           "conventional_system": "cubic", "holohedry_system": "cubic", "holohedry_order": 48,
           "rms_drlv": 0.01, "n_reflections": len(t._candidate_df)}
    df = t._candidate_df
    t._add_domain("known structure", res, df.index, tuple(df[k].to_numpy() for k in ("qsample_x", "qsample_y", "qsample_z")))
    assert st._recover_btn.isEnabled() and not st._refine_btn.isEnabled()
    st._sg.setValue(221)
    st._atoms.setPlainText(f"La La 0 0 0 0.3\nB B {X_B + 0.01} 1/2 1/2 0.4")
    st._starts.setValue(1); st._nulls.setValue(1)

    st._run_recover(); _wait(app, st)
    recs = st.records()
    assert "recover" in recs, t._last_agent_error if hasattr(t, "_last_agent_error") else ""
    bs = recs["recover"]["meta"]["summary"]["by_status"]
    assert bs["recovered"] >= 1 and "recovered" in st._recover_status.text()
    assert t._view_tabs.currentWidget() is t._structure_view

    st._run_integrate(); _wait(app, st)
    assert "integrate" in st.records() and st._refine_btn.isEnabled()
    st._run_refine(); _wait(app, st)
    recs = st.records()
    assert "refine" in recs
    xb = [a for a in recs["refine"]["meta"]["main"]["atoms"] if a["label"] == "B"][0]["xyz"][0]
    assert abs(xb - X_B) < 0.005
    html = t._structure_view._summary.toHtml()
    assert "Recovered from the raw frames" in html and "R1" in html

    # project: written with an index section, read back, restored into a fresh controller
    p = tmp_path / "p.h5"
    project.create_project(str(p), "p")
    project.write_solve_cell_ingest(str(p), meta={"panels": {}}, spots_df=inp.spots)
    project.write_solve_cell_index(str(p), meta={"domains": []})
    t._project_ctx = SimpleNamespace(path=str(p))
    st.flush(rewrite_all=True)
    srec = project.read_solve_cell_structure(str(p))
    assert set(srec) == {"recover", "integrate", "refine"}
    st2 = StructureStages(session=lambda: None, project_path=lambda: None, log=lambda s: None,
                          set_busy=lambda b: None, finish_stage=lambda *a, **k: None, warn=lambda *a: None,
                          worker_cls=None, parent_widget=QtWidgets.QWidget())
    st2.restore(srec)
    assert st2._atoms.toPlainText().startswith("La La")         # model form restored from gui_state
    assert st2._refine_status.text() == st._refine_status.text()

    # a changed domain set clears the steps
    t._add_domain("known structure", res, df.index[:5], tuple(df.loc[df.index[:5], k].to_numpy()
                                                            for k in ("qsample_x", "qsample_y", "qsample_z")))
    assert st.records() == {} and not st._refine_btn.isEnabled()


def test_lattice_crossing_status_maps_step6(synth):
    """Every recover prediction, fed back as a 'lattice crossing' (its sample q), gets its own status and hkl."""
    res = synth.get("recover") or ST.run_recover(synth["inputs"])
    rec = ST.stage_record("recover", res)
    P = res["predictions"]
    U = np.asarray(res["orientations"]["Domain 1"]["U"])
    from midas_sx.assign import reciprocal_basis
    B = reciprocal_basis(synth["inputs"].crystal.lattice)
    q2pi = 2 * np.pi * (U @ B @ P[["h", "k", "l"]].to_numpy(float).T).T
    out = ST.lattice_crossing_status(rec, "Domain 1", q2pi, P.panel_id.to_numpy(), P.omega.to_numpy())
    assert (out[["H", "K", "L"]].to_numpy() == P[["h", "k", "l"]].to_numpy()).all()
    assert list(out.status) == list(P.status) and not out.absent.any()
    # a reflection the space group forbids is flagged (Pm-3m has none; use Fm-3m's h+k odd)
    rec2 = {"meta": dict(rec["meta"], reference=dict(rec["meta"]["reference"], space_group=225)), "tables": rec["tables"]}
    o2 = ST.lattice_crossing_status(rec2, "Domain 1", 2 * np.pi * (U @ B @ np.array([[1.0, 0, 0]]).T).T, [1], [0.0])
    assert bool(o2.absent.iat[0]) and o2.status.iat[0] in ("", *set(P.status))
    assert ST.lattice_crossing_status(None, "Domain 1", q2pi, P.panel_id, P.omega) is None


def test_other_spot_rows_include_material_flagged():
    from midas_gui.solve_cell import viz_products as VP
    import pandas as pd
    cand = pd.DataFrame({"spot_id": [0, 1], "panel_id": 1, "row": [1.0, 2.0], "col": 1.0, "omega_deg": 0.0})
    fl = pd.DataFrame({"spot_id": [0, 1, 7], "panel_id": 1, "row": [1.0, 2.0, 9.0], "col": 1.0, "omega_deg": 0.0,
                       "is_diamond": [False, False, True]})
    rows = VP.other_spot_rows(cand, [pd.Index([0])], ["Domain 1"], 0, flagged=fl)
    assert {r["spot_id"]: r["owner"] for r in rows} == {1: "unassigned", 7: "flagged: material filter"}
