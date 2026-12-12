"""Multi-panel (tiled detector) calibration: layout helpers, filename
detection, routing, gauge handling, and a synthetic ground-truth run.

The ground-truth test renders a 3 x 4-module detector with KNOWN module
shifts, calibrates it with ``calib.run_tiled_panels``, and checks two things:
the fit recovers the shifts, and the shifts survive the hand-off the GUI
really uses (``_attach_panel_result`` -> PanelShiftsFile ->
``helpers._apply_panel_fields`` -> midas_integrate_v2's pixel map), i.e. the
integrator places every pixel where the truth puts it.
"""
from __future__ import annotations

import math

import numpy as np
import pytest

from midas_gui import calib
from midas_gui.constants import TILED_DETECTOR_PRESETS, HC_KEV_A


# ── filename detection ──────────────────────────────────────────────────────

@pytest.mark.parametrize("name,kev", [
    ("CeO2_Pil_100x100_att000_800mm_51p996keV_160762.tiff", 51.996),
    ("LaB6_Pil_5s_100x100_att000_800mm_52keV_160792.tiff", 52.0),
    ("AgBeh_80p725keV_3s_003510.pixi.h5", 80.725),
    ("scan_80.725keV_001.tif", 80.725),
    ("scan_1kev2.tif", None),             # "kev" glued to more characters
    ("x_51p996keV_52keV.tif", None),      # two different energies: ambiguous
    ("scan.tif", None),
])
def test_energy_from_filename(name, kev):
    from midas_gui.helpers import detect_energy_kev_from_filename
    got = detect_energy_kev_from_filename(name)
    assert got == (pytest.approx(kev) if kev is not None else None)


def test_pilatus_filename_gives_pixel_and_wavelength():
    from midas_gui.helpers import detect_geometry_from_path
    got = detect_geometry_from_path(
        "CeO2_Pil_100x100_att000_800mm_51p996keV_160762.tiff", profile="1-ID-E")
    assert got == pytest.approx({"pxY": 172.0, "wavelength_A": HC_KEV_A / 51.996})
    # Still gated to the beamline profiles, like the rest of the detection.
    assert detect_geometry_from_path(
        "CeO2_Pil_x_51p996keV_1.tiff", profile="Default") == {}


def test_filename_energy_beats_stale_h5_header(tmp_path):
    h5py = pytest.importorskip("h5py")
    from midas_gui.helpers import detect_geometry_from_path
    path = tmp_path / "silver_behenate_72keV_001027.pmg.h5"
    with h5py.File(path, "w") as f:
        f.create_dataset("instrument/HEM/Energy", data=[51.0])
    got = detect_geometry_from_path(str(path), profile="1-ID-E")
    assert got["wavelength_A"] == pytest.approx(HC_KEV_A / 72.0)


# ── layout helpers ──────────────────────────────────────────────────────────

def test_preset_extents_match_detector_sizes():
    sizes = {name: calib.panel_layout_extent(lay)
             for name, lay in TILED_DETECTOR_PRESETS.items()}
    assert sizes["Pilatus 2M"] == (1475, 1679)
    assert sizes["Pilatus 1M"] == (981, 1043)
    assert sizes["Pilatus 6M"] == (2463, 2527)
    assert sizes["EIGER 4M"] == (2070, 2167)
    assert sizes["EIGER 16M"] == (4150, 4371)


def test_gap_mask_and_detection():
    lay = TILED_DETECTOR_PRESETS["Pilatus 2M"]
    shape = (1679, 1475)                       # (NZ, NY)
    gaps = calib.panel_gap_mask(lay, shape)
    assert gaps.shape == shape
    # Rows 195..211 and columns 487..493 are the first Z / Y gaps.
    assert gaps[195:212, 10].all() and not gaps[194, 10] and not gaps[212, 10]
    assert gaps[10, 487:494].all() and not gaps[10, 486] and not gaps[10, 494]
    assert int(gaps.sum()) == 1475 * 1679 - 24 * 487 * 195

    frame = np.full(shape, 100.0)
    frame[gaps] = -2                           # Pilatus gap sentinel
    assert calib.detect_tiled_layout(frame) == "Pilatus 2M"
    # Same size but signal in the gaps: a monolithic detector, not a Pilatus.
    assert calib.detect_tiled_layout(np.full(shape, 100.0)) is None
    assert calib.detect_tiled_layout(np.zeros((100, 120))) is None


def test_gap_mask_rejects_a_layout_larger_than_the_image():
    with pytest.raises(ValueError, match="layout spans"):
        calib.panel_gap_mask(TILED_DETECTOR_PRESETS["Pilatus 2M"], (1475, 1679))


def test_list_gaps_from_a_paramstest_are_accepted():
    lay = dict(n_y=3, n_z=2, sy=10, sz=20, gap_y=[1, 3], gap_z=[5])
    assert calib.panel_layout_extent(lay) == (34, 45)
    assert calib._build_panel_layout(lay).panel_index_mask.shape == (34, 45)


# ── gauge ───────────────────────────────────────────────────────────────────

def test_reference_module_is_zeroed_on_export():
    torch = pytest.importorskip("torch")
    u = {"panel_delta_yz": torch.tensor([[0.01, -0.02], [0.3, 0.4]], dtype=torch.float64),
         "panel_delta_theta": torch.tensor([0.001, 0.2], dtype=torch.float64),
         "Lsd": torch.tensor(1.0)}
    out = calib._extract_panel_unpacked(u, fix_panel_id=0)
    assert set(out) == {"panel_delta_yz", "panel_delta_theta"}
    assert out["panel_delta_yz"][0].tolist() == [0.0, 0.0]
    assert out["panel_delta_yz"][1].tolist() == pytest.approx([0.3, 0.4])
    assert float(out["panel_delta_theta"][0]) == 0.0
    assert float(u["panel_delta_yz"][0, 0]) == pytest.approx(0.01)   # input untouched


# ── routing ─────────────────────────────────────────────────────────────────

def test_one_shot_with_layout_and_tiled_mode_route_to_run_tiled_panels(monkeypatch):
    seen = []
    monkeypatch.setattr(calib, "run_tiled_panels",
                        lambda image, dark, cfg: seen.append(cfg) or "tiled")
    cfg = dict(wavelength=0.2, pxY=172.0, calibrant="CeO2",
               panel_layout=dict(n_y=1, n_z=2, sy=10, sz=10))
    img = np.zeros((20, 10))
    assert calib.run_pipeline("one_shot", img, None, cfg) == "tiled"
    assert calib.run_pipeline("tiled_panels", img, None, cfg) == "tiled"
    assert len(seen) == 2


def test_tiled_mode_without_layout_says_what_to_do():
    cfg = dict(wavelength=0.2, pxY=172.0, calibrant="CeO2")
    with pytest.raises(RuntimeError, match="module layout"):
        calib.run_tiled_panels(np.zeros((20, 10)), None, cfg)


def test_a_joint_stage_that_does_worse_is_rolled_back(monkeypatch):
    """midas_calibrate_v2 warns that refining globals and module shifts
    together can diverge with its panel-unaware E-step; the final joint
    stage must then give way to the alternated geometry."""
    torch = pytest.importorskip("torch")
    import types
    import midas_calibrate_v2.pipelines.single as single
    strains = iter([100.0, 50.0, 80.0, 49.0])      # globals, modules, joint, redo
    calls = []

    def fake(v1, img, *, spec=None, panel_layout=None, build_residual_corr=False,
             residual_corr_path=None, **kw):
        tag = "joint" if spec is not None and spec.parameters["Lsd"].refined \
            and spec.parameters["panel_delta_yz"].refined else "other"
        calls.append((tag, build_residual_corr))
        n = 4
        return types.SimpleNamespace(
            history=[types.SimpleNamespace(mean_strain_uE=next(strains))],
            unpacked={"Lsd": torch.tensor(1e5 + len(calls)),
                      "panel_delta_yz": torch.full((n, 2), 0.1 * len(calls)),
                      "panel_delta_theta": torch.zeros(n)})
    monkeypatch.setattr(single, "autocalibrate", fake)
    monkeypatch.setattr(calib, "_resolve_seed",
                        lambda *a, **k: {"BC_y": 20.0, "BC_z": 20.0, "Lsd": 1e5})
    lay = dict(n_y=2, n_z=2, sy=20, sz=20, gap_y=2, gap_z=2)
    cfg = dict(wavelength=0.2, pxY=172.0, pxZ=None, calibrant="CeO2", refine={},
               n_iter=1, panel_layout=lay, panel_rounds=1, build_residual_corr=True)
    out = calib.run_tiled_panels(np.ones((42, 42), np.float32), None, cfg)
    assert [c[0] for c in calls] == ["other", "other", "joint", "other"]
    assert calls[-1][1] is True            # the residual map is rebuilt
    assert [t[0] for t in out._tiled_trace] == ["globals", "modules"]
    assert out._tiled_settings["joint"] is False
    assert float(out.unpacked["Lsd"]) == 1e5 + 4


def test_closest_preset_by_size():
    assert calib.closest_tiled_preset((1679, 1475)) == ("Pilatus 2M", True)
    assert calib.closest_tiled_preset((1700, 1480)) == ("Pilatus 2M", False)
    assert calib.closest_tiled_preset((2167, 2070)) == ("EIGER 4M", True)
    assert calib.closest_tiled_preset((10, 10))[1] is False
    assert calib.closest_tiled_preset((5,)) == (None, False)


@pytest.fixture
def cal_tab(shared_tab):
    """The module's one CalibrationTab, handed back in the state it was found.

    These tests used to build a fresh tab each (four in a row), which segfaults
    intermittently under pyqtgraph on macOS (see ``shared_tab``). They mutate the
    panel-layout widgets and the image, so put those back afterwards rather than
    leaving them for the next test."""
    tab = shared_tab
    spins = ("_pn_y", "_pn_z", "_ps_y", "_ps_z", "_pg_y", "_pg_z")
    saved = {n: getattr(tab, n).value() for n in spins}
    preset = tab._panel_preset.currentText()
    grp, transp, image = tab._panel_grp.isChecked(), tab._transp.isChecked(), tab._image
    yield tab
    tab._panel_grp.setChecked(False)
    tab._transp.setChecked(transp)
    for n, v in saved.items():
        getattr(tab, n).setValue(v)
    tab._panel_preset.setCurrentText(preset)      # after the spins: editing them flips it to Custom
    tab._image = image
    tab._panel_grp.setChecked(grp)
    tab._update_panel_size_note()


@pytest.fixture(scope="module")
def shared_tab():
    """One CalibrationTab for the overlay/tooltip tests: building many tabs in
    one process trips a pyqtgraph bus error (ColorMapMenu) on macOS."""
    QtWidgets = pytest.importorskip("PyQt5.QtWidgets")
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    from midas_gui.tab_calibrate import CalibrationTab
    tab = CalibrationTab()
    yield tab
    QtWidgets.QToolTip.hideText()
    tab.close()
    tab.deleteLater()
    app.processEvents()


def _note(tab):
    n = tab._panel_size_note
    return "" if n.isHidden() else n.text()


def test_ticking_multi_panel_selects_the_closest_detector(cal_tab):
    tab = cal_tab
    tab._image = np.zeros((1679, 1475), np.float32)     # a Pilatus 2M frame
    tab._panel_preset.setCurrentText("EIGER 16M")
    tab._panel_grp.setChecked(True)
    assert tab._panel_preset.currentText() == "Pilatus 2M"
    assert _note(tab) == ""
    tab._panel_grp.setChecked(False)
    assert _note(tab) == ""


def test_a_size_mismatch_is_flagged_in_orange(cal_tab):
    tab = cal_tab
    tab._image = np.zeros((1700, 1480), np.float32)     # no detector is this size
    tab._panel_preset.setCurrentText("EIGER 16M")
    tab._panel_grp.setChecked(True)
    assert tab._panel_preset.currentText() == "Pilatus 2M"   # still the closest
    text = _note(tab)
    assert "1475 \u00d7 1679" in text and "1480 \u00d7 1700" in text
    assert "smaller than the image" in text
    assert "e0a030" in tab._panel_size_note.styleSheet() or "WARN" in tab._panel_size_note.styleSheet()
    tab._pn_y.setValue(4)                                     # now larger
    assert "refuse" in _note(tab)
    assert tab._panel_preset.currentText() == "Custom"


def test_a_transposed_frame_points_at_the_transpose_box(cal_tab):
    tab = cal_tab
    tab._transp.setChecked(False)                       # not whatever the saved profile has
    # Ticking Multi-panel picks the detector closest to the loaded image, so give
    # it the Pilatus 2M-shaped frame first (a profile that auto-loads a demo image
    # would otherwise pick a different detector).
    tab._image = np.zeros((1679, 1475), np.float32)
    tab._panel_preset.setCurrentText("Pilatus 2M")
    tab._panel_grp.setChecked(True)
    assert tab._panel_preset.currentText() == "Pilatus 2M"
    tab._image = np.zeros((1475, 1679), np.float32)     # Y and Z swapped
    tab._update_panel_size_note()
    assert "Transpose" in _note(tab)
    tab._transp.setChecked(True)                        # transforms fix it
    assert _note(tab) == ""


def test_a_custom_grid_that_fits_is_kept_on_ticking(cal_tab):
    tab = cal_tab
    tab._image = np.zeros((430, 492), np.float32)
    for w, v in ((tab._pn_y, 3), (tab._pn_z, 4), (tab._ps_y, 160), (tab._ps_z, 100),
                 (tab._pg_y, 6), (tab._pg_z, 10)):
        w.setValue(v)
    tab._panel_grp.setChecked(True)
    assert tab._panel_preset.currentText() == "Custom"
    assert tab._pn_z.value() == 4 and _note(tab) == ""


def test_tiled_is_in_the_dropdown_but_not_on_the_hydra_page():
    from midas_gui.constants import PIPELINES, SINGLE_DETECTOR_ONLY_PIPELINES
    assert "tiled_panels" in {k for _l, k, _e in PIPELINES}
    assert "tiled_panels" in SINGLE_DETECTOR_ONLY_PIPELINES
    assert calib.tilt_seed_effective("tiled_panels") is True


# ── synthetic ground truth ──────────────────────────────────────────────────

# Pilatus-like: 3 x 4 modules with gaps, beam centre inside module 5
# (iy=1, iz=1), module 0 the reference. Shifts ~0.3 px rms, larger than the
# real 1-ID Pilatus 2M's 0.15 px so that a biased fit cannot hide.
_LAYOUT = dict(n_y=3, n_z=4, sy=160, sz=100, gap_y=6, gap_z=10)
_TRUE_SHIFTS = np.array([[0.0, 0.0], [0.35, -0.2], [-0.3, 0.25], [0.2, 0.4],
                         [-0.25, -0.3], [0.15, 0.1], [0.4, -0.15], [-0.2, 0.3],
                         [0.3, 0.3], [-0.35, 0.05], [0.1, -0.4], [0.25, 0.2]])
_GEOM = dict(Lsd=300_000.0, BC_y=250.4, BC_z=160.7, ty=0.08, tz=-0.12)
_PX, _WL = 172.0, HC_KEV_A / 52.0
# Module 5 holds the beam centre and lies inside the first CeO2 ring
# (R(111) ~ 133 px, module corners <= 100 px from the BC): it has no rings,
# so its shift is unobservable and the fit must leave it at zero.
_NO_RING_MODULE = 5


def _forward_R_eta(Y, Z, shifts, torch):
    """(R px, eta deg) of pixel centres through the calibration forward model
    with the given module shifts (the convention a PanelShiftsFile stores)."""
    from midas_calibrate_v2.forward.geometry import pixel_to_REta
    from midas_calibrate_v2.forward.panels import panel_idx_for_points
    lay = calib._build_panel_layout(_LAYOUT)
    t = lambda v: torch.as_tensor(float(v), dtype=torch.float64)
    Yt = torch.as_tensor(Y, dtype=torch.float64)
    Zt = torch.as_tensor(Z, dtype=torch.float64)
    pidx = panel_idx_for_points(lay, Yt, Zt)
    out = pixel_to_REta(
        Yt, Zt, Lsd=t(_GEOM["Lsd"]), BC_y=t(_GEOM["BC_y"]), BC_z=t(_GEOM["BC_z"]),
        tx=t(0), ty=t(_GEOM["ty"]), tz=t(_GEOM["tz"]),
        p_coeffs=torch.zeros(15, dtype=torch.float64), parallax=t(0),
        pxY=t(_PX), pxZ=t(_PX), rho_d=t(200_000.0),
        panel_layout=lay, panel_idx=pidx,
        delta_yz=torch.as_tensor(shifts, dtype=torch.float64),
        delta_theta=torch.zeros(len(shifts), dtype=torch.float64),
        fix_panel_id=-1)
    return out.R_px.numpy(), out.eta_deg.numpy()


def _ceo2_ring_radii_px():
    a = 5.4116
    hkls = [(1, 1, 1), (2, 0, 0), (2, 2, 0), (3, 1, 1), (2, 2, 2), (4, 0, 0),
            (3, 3, 1), (4, 2, 0), (4, 2, 2), (5, 1, 1), (4, 4, 0), (5, 3, 1)]
    out = []
    for h, k, l in hkls:
        d = a / math.sqrt(h * h + k * k + l * l)
        tth = 2 * math.asin(_WL / (2 * d))
        out.append(_GEOM["Lsd"] * math.tan(tth) / _PX)
    return np.array(out)


def _render(torch):
    ny, nz = calib.panel_layout_extent(_LAYOUT)
    rng = np.random.default_rng(7)
    img = np.zeros((nz, ny))
    radii = _ceo2_ring_radii_px()
    # 3 x 3 sub-pixel samples per pixel, so a ring's profile is integrated
    # over the pixel the way a detector records it.
    for oy in (-1 / 3, 0.0, 1 / 3):
        for oz in (-1 / 3, 0.0, 1 / 3):
            Z, Y = np.meshgrid(np.arange(nz) + oz, np.arange(ny) + oy, indexing="ij")
            R, _eta = _forward_R_eta(Y.ravel(), Z.ravel(), _TRUE_SHIFTS, torch)
            R = R.reshape(nz, ny)
            for r in radii:
                img += 2000.0 * np.exp(-0.5 * ((R - r) / 1.3) ** 2) / 9.0
    img = rng.poisson(img + 40.0).astype(np.float32)
    img[calib.panel_gap_mask(_LAYOUT, img.shape)] = -2.0     # gap sentinel
    return img


@pytest.fixture(scope="module")
def tiled_fit(tmp_path_factory):
    torch = pytest.importorskip("torch")
    pytest.importorskip("midas_calibrate_v2")
    img = _render(torch)
    scratch = tmp_path_factory.mktemp("tiled")
    cfg = dict(wavelength=_WL, pxY=_PX, pxZ=None, calibrant="CeO2",
               refine={"Lsd": True, "BC": True, "ty": True, "tz": True,
                       "Distortion": False},
               n_iter=3, lm_max_iter=200, device="cpu",
               build_residual_corr=False, scratch_dir=str(scratch),
               save_stem="synthetic", im_trans=[], panel_layout=dict(_LAYOUT),
               panel_shift_px=2.0, panel_rot_deg=0.0, panel_rounds=1)
    raw = calib.run_pipeline("tiled_panels", img, None, cfg)
    ny, nz = calib.panel_layout_extent(_LAYOUT)
    res = calib.normalize_result(raw, "tiled_panels", NY=ny, NZ=nz, pxY=_PX,
                                 pxZ=None, wavelength=_WL,
                                 panel_layout=cfg["panel_layout"],
                                 scratch=str(scratch), stem="synthetic")
    return torch, res


def test_synthetic_tiled_fit_recovers_geometry_and_module_shifts(tiled_fit):
    torch, res = tiled_fit
    assert res.Lsd == pytest.approx(_GEOM["Lsd"], rel=2e-4)
    # Rings fix each module's RADIAL position only, so with module 0 as the
    # gauge the beam centre is soft along the direction tangential to module
    # 0 (here ~0.3 px off along it, ~0.01 px across it). The integrator
    # handoff test below checks what that does to the pixel radii.
    bc_err = np.array([res.BC_y - _GEOM["BC_y"], res.BC_z - _GEOM["BC_z"]])
    lay0 = calib._build_panel_layout(_LAYOUT)
    c0 = np.array([float(lay0.panel_centers_y.reshape(-1)[0]),
                   float(lay0.panel_centers_z.reshape(-1)[0])])
    r0 = c0 - np.array([_GEOM["BC_y"], _GEOM["BC_z"]])
    r0 /= np.linalg.norm(r0)
    assert abs(float(bc_err @ r0)) < 0.1, bc_err
    assert np.linalg.norm(bc_err) < 0.5, bc_err
    got = np.asarray(res._panel_unpacked["panel_delta_yz"])
    assert got[0].tolist() == [0.0, 0.0]                       # reference module
    # The soft mode above is a rigid move of the beam centre together with
    # every module except the pinned reference: (BC + d, shift_k + d) for
    # k != 0. So once the BC error is taken off, each fitted module must
    # land on its true shift.
    fitted = [k for k in range(len(got)) if k not in (0, _NO_RING_MODULE)]
    off = got[fitted] - _TRUE_SHIFTS[fitted] - bc_err
    assert np.abs(off).max() < 0.06, (got, _TRUE_SHIFTS, bc_err)
    assert got[_NO_RING_MODULE].tolist() == [0.0, 0.0]          # never moved
    assert "Module shifts" in res._tiled_summary
    stages = [r["stage"] for r in res.iter_history]
    assert stages[:2] == ["globals", "modules"] and stages[-1] == "joint"


def test_synthetic_tiled_fit_survives_the_integrator_handoff(tiled_fit):
    """Calibration -> PanelShiftsFile -> IntegrationSpec -> pixel map: the
    integrator must put every module pixel where the truth puts it."""
    torch, res = tiled_fit
    from midas_gui.helpers import _build_spec
    from midas_integrate_v2.forward.pixels import eval_pixel_REta
    assert res.panel_shifts_path and res.panel_layout
    spec = _build_spec(res, r_bin=1.0, eta_bin=5.0)
    R_int, _eta = eval_pixel_REta(spec)
    R_int = R_int.numpy()
    ny, nz = calib.panel_layout_extent(_LAYOUT)
    Z, Y = np.meshgrid(np.arange(nz), np.arange(ny), indexing="ij")
    R_true, _ = _forward_R_eta(Y.ravel(), Z.ravel(), _TRUE_SHIFTS, torch)
    R_true = R_true.reshape(nz, ny)
    ok = ~calib.panel_gap_mask(_LAYOUT, (nz, ny))
    lay = calib._build_panel_layout(_LAYOUT)
    from midas_calibrate_v2.forward.panels import panel_idx_for_points
    pidx = panel_idx_for_points(lay, torch.as_tensor(Y.ravel(), dtype=torch.float64),
                                torch.as_tensor(Z.ravel(), dtype=torch.float64))
    ok &= pidx.numpy().reshape(nz, ny) != _NO_RING_MODULE
    err = np.abs(R_int - R_true)[ok]
    assert float(np.percentile(err, 99)) < 0.12, float(err.max())


def test_panel_group_tooltips_are_per_field(shared_tab):
    """Each grid field says what it is; the general multi-panel explanation
    shows only over the group's checkbox title, not inside the box."""
    from PyQt5 import QtCore, QtGui, QtWidgets
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    tab = shared_tab
    tab.show()
    g = tab._panel_grp
    g.setChecked(True)
    app.processEvents()

    tips = {w.toolTip() for w in (tab._pn_y, tab._pn_z, tab._ps_y,
                                  tab._ps_z, tab._pg_y, tab._pg_z)}
    assert len(tips) == 6 and all(tips)
    assert "Tiled detector" not in "".join(tips)
    assert g.toolTip() == ""

    def help_at(pos):
        ev = QtGui.QHelpEvent(QtCore.QEvent.ToolTip, pos, g.mapToGlobal(pos))
        QtWidgets.QApplication.sendEvent(g, ev)
        return ev.isAccepted()

    assert help_at(tab._panel_grp_tip.title_rect().center())
    assert not help_at(QtCore.QPoint(g.width() - 3, g.height() - 3))
    QtWidgets.QToolTip.hideText()


# ── FixPanelID (reference module) ───────────────────────────────────────────

def test_relabelled_layout_holds_the_chosen_module_exactly():
    """single.autocalibrate always holds id 0, so a reference module k is
    fitted on a layout with ids 0 and k swapped. The forward model on that
    layout, with id 0 held, must equal the real layout with module k's shift
    at zero, for every pixel (rotation included)."""
    torch = pytest.importorskip("torch")
    pytest.importorskip("midas_calibrate_v2")
    from midas_calibrate_v2.forward.panels import apply_panel_shifts, panel_idx_for_points
    lay = calib._build_panel_layout(_LAYOUT)
    k = 7
    fit_lay = calib.layout_with_reference(lay, k)
    rng = np.random.default_rng(1)
    shifts = torch.as_tensor(rng.normal(0, 0.4, (12, 2)))
    theta = torch.as_tensor(rng.normal(0, 0.05, 12))
    ny, nz = calib.panel_layout_extent(_LAYOUT)
    Y = torch.as_tensor(rng.uniform(0, ny - 1, 4000))
    Z = torch.as_tensor(rng.uniform(0, nz - 1, 4000))

    # Fit side: relabelled layout, values in fit order, id 0 held.
    fit_vals = calib.relabel_panel_unpacked(
        {"panel_delta_yz": shifts, "panel_delta_theta": theta}, k)
    y1, z1 = apply_panel_shifts(Y, Z, panel_idx_for_points(fit_lay, Y, Z), fit_lay,
                                fit_vals["panel_delta_yz"],
                                fit_vals["panel_delta_theta"], fix_panel_id=0)
    # Physical side: real layout, module k held.
    y2, z2 = apply_panel_shifts(Y, Z, panel_idx_for_points(lay, Y, Z), lay,
                                shifts, theta, fix_panel_id=k)
    assert torch.allclose(y1, y2, atol=1e-12) and torch.allclose(z1, z2, atol=1e-12)
    # And the swap is its own inverse.
    back = calib.relabel_panel_unpacked(fit_vals, k)
    assert torch.equal(back["panel_delta_yz"], shifts)
    assert calib.layout_with_reference(lay, 0) is lay


def test_fixed_panel_id_must_exist():
    with pytest.raises(RuntimeError, match="does not exist"):
        calib.check_fix_panel_id(12, 12)
    assert calib.check_fix_panel_id(11, 12) == 11


def test_module_rects_follow_the_backend_ids():
    pytest.importorskip("midas_calibrate_v2")
    lay = calib._build_panel_layout(_LAYOUT)
    mask = lay.panel_index_mask.numpy()          # [Y, Z]
    for k, y0, z0, sy, sz in calib.panel_module_rects(_LAYOUT):
        assert (mask[y0:y0 + sy, z0:z0 + sz] == k).all()


def _integrator_R_error(res, torch):
    from midas_gui.helpers import _build_spec
    from midas_integrate_v2.forward.pixels import eval_pixel_REta
    from midas_calibrate_v2.forward.panels import panel_idx_for_points
    R_int = eval_pixel_REta(_build_spec(res, r_bin=1.0, eta_bin=5.0))[0].numpy()
    ny, nz = calib.panel_layout_extent(_LAYOUT)
    Z, Y = np.meshgrid(np.arange(nz), np.arange(ny), indexing="ij")
    R_true = _forward_R_eta(Y.ravel(), Z.ravel(), _TRUE_SHIFTS, torch)[0].reshape(nz, ny)
    ok = ~calib.panel_gap_mask(_LAYOUT, (nz, ny))
    pidx = panel_idx_for_points(calib._build_panel_layout(_LAYOUT),
                                torch.as_tensor(Y.ravel(), dtype=torch.float64),
                                torch.as_tensor(Z.ravel(), dtype=torch.float64))
    ok &= pidx.numpy().reshape(nz, ny) != _NO_RING_MODULE
    return np.abs(R_int - R_true)[ok]


def test_synthetic_tiled_fit_with_another_reference_module(tmp_path):
    """Fixed panel 3: module 3 exported at exactly zero, the summary and the
    paramstest name it, and the calibration puts every pixel where the truth
    does (the reference only re-gauges BC and the shifts)."""
    torch = pytest.importorskip("torch")
    pytest.importorskip("midas_calibrate_v2")
    from midas_gui.helpers import geometry_file_keys
    img = _render(torch)
    cfg = dict(wavelength=_WL, pxY=_PX, pxZ=None, calibrant="CeO2",
               refine={"Lsd": True, "BC": True, "ty": True, "tz": True,
                       "Distortion": False},
               n_iter=3, lm_max_iter=200, device="cpu",
               build_residual_corr=False, scratch_dir=str(tmp_path),
               save_stem="fix3", im_trans=[], panel_layout=dict(_LAYOUT),
               panel_shift_px=2.0, panel_rot_deg=0.0, panel_rounds=1,
               panel_fix_id=3)
    raw = calib.run_pipeline("tiled_panels", img, None, cfg)
    ny, nz = calib.panel_layout_extent(_LAYOUT)
    res = calib.normalize_result(raw, "tiled_panels", NY=ny, NZ=nz, pxY=_PX,
                                 pxZ=None, wavelength=_WL,
                                 panel_layout=cfg["panel_layout"],
                                 scratch=str(tmp_path), stem="fix3",
                                 fix_panel_id=3)
    got = np.asarray(res._panel_unpacked["panel_delta_yz"])
    assert got[3].tolist() == [0.0, 0.0]
    assert np.abs(got[0]).max() > 0.05          # module 0 is free now
    assert res.fix_panel_id == 3
    assert "module 3 is the reference" in res._tiled_summary
    assert geometry_file_keys(res)["FixPanelID"] == 3
    rows = np.loadtxt(res.panel_shifts_path)
    assert rows[3, 1:3].tolist() == [0.0, 0.0]
    err = _integrator_R_error(res, torch)
    assert float(np.percentile(err, 99)) < 0.12, float(err.max())


def test_panel_fix_spin_and_overlay(shared_tab):
    from PyQt5 import QtWidgets
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    tab = shared_tab
    tab._panel_grp.setChecked(True)
    tab._apply_panel_preset("Pilatus 2M")
    assert tab._panel_fix.maximum() == 3 * 8 - 1
    tab._pn_z.setValue(2)
    assert tab._panel_fix.maximum() == 5
    tab._image = np.zeros((1679, 1475), dtype=np.float32)
    tab._show_calib_image(autorange=True)
    tab._panel_id_check.setChecked(True)
    app.processEvents()
    # Two boundary polylines (others + fixed module) and one id per module.
    texts = [it for it in tab._panel_id_items if hasattr(it, "textItem")]
    assert len(texts) == 6
    assert sorted(int(t.textItem.toPlainText()) for t in texts) == list(range(6))
    tab._panel_id_check.setChecked(False)
    assert tab._panel_id_items == []


# ── panelID overlay: shift / rotation glyphs ────────────────────────────────

def test_shift_arrow_points_along_the_shift():
    from midas_gui.tab_calibrate import shift_arrow_polygon
    pts = shift_arrow_polygon(100.0, 50.0, 30.0, -40.0, 195.0)
    tip = max(pts, key=lambda p: (p[0] - 100) * 0.6 + (p[1] - 50) * -0.8)
    assert tip == pytest.approx((130.0, 10.0))
    assert shift_arrow_polygon(0, 0, 0, 0, 195) is None


def test_rotation_arc_turns_with_the_sign():
    from midas_gui.tab_calibrate import rotation_arc
    (ys, zs), head = rotation_arc(0.0, 0.0, 10.0, 90.0)
    assert (ys[0], zs[0]) == pytest.approx((0.0, 10.0))      # starts at +Z
    assert head[0] == pytest.approx((-10.0, 0.0))            # +90°: toward -Y
    (_ys, _zs), head = rotation_arc(0.0, 0.0, 10.0, -90.0)
    assert head[0] == pytest.approx((10.0, 0.0))
    assert rotation_arc(0, 0, 10, 2.0) is None


def test_panel_id_overlay_draws_fit_glyphs(shared_tab):
    from types import SimpleNamespace
    from PyQt5 import QtWidgets
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    tab = shared_tab
    tab._panel_grp.setChecked(True)
    tab._apply_panel_preset("Pilatus 2M")
    tab._image = np.zeros((1679, 1475), dtype=np.float32)
    tab._show_calib_image(autorange=True)
    dyz = np.zeros((24, 2)); dyz[5] = [0.3, -0.4]; dyz[9] = [0.1, 0.0]
    dth = np.zeros(24); dth[5] = 0.02
    # As a reopened project hands it back: JSON text.
    import json
    tab._calib_result = SimpleNamespace(
        panel_layout=tab._panel_layout_dict(), fix_panel_id=0, tx=0.0,
        BC_y=700.0, BC_z=800.0,
        _panel_unpacked=json.dumps({"panel_delta_yz": dyz.tolist(),
                                    "panel_delta_theta": dth.tolist()}))
    tab._panel_id_check.setChecked(True)
    app.processEvents()
    polys = [it for it in tab._panel_id_items
             if isinstance(it, QtWidgets.QGraphicsPolygonItem)]
    assert len(polys) == 3          # two shift arrows + one rotation head
    texts = [it.textItem.toPlainText() for it in tab._panel_id_items
             if hasattr(it, "textItem")]
    assert "0.50 px   +0.020°" in texts and "reference" in texts
    assert tab._panel_id_note.text().startswith("shift ×")
    # A grid that no longer matches the fit draws boundaries and ids only.
    tab._pn_z.setValue(4)
    assert not [it for it in tab._panel_id_items
                if isinstance(it, QtWidgets.QGraphicsPolygonItem)]
    assert "differs" in tab._panel_id_note.text()


def test_panel_shifts_from_an_older_projects_tensor_text(tmp_path):
    """Projects saved before 2026-12-10 hold _panel_unpacked values as the
    printed tensor ('tensor([[...]], dtype=torch.float64)'); the overlay
    crashed on it. The shifts file wins when present; the text parses
    otherwise; junk gives None instead of raising."""
    from types import SimpleNamespace
    torch = pytest.importorskip("torch")
    dyz = torch.tensor([[0.0, 0.0], [0.0566, 0.0702], [-0.0281, 0.0817]],
                       dtype=torch.float64)
    th = torch.zeros(3, dtype=torch.float64)
    lay = dict(n_y=3, n_z=1, sy=10, sz=10, gap_y=0, gap_z=0)
    res = SimpleNamespace(panel_layout=lay, panel_shifts_path=None,
                          _panel_unpacked={"panel_delta_yz": str(dyz),
                                           "panel_delta_theta": str(th)})
    got = calib.panel_shift_arrays(res)
    assert np.allclose(got[0], dyz.numpy()) and np.allclose(got[1], 0)

    f = tmp_path / "s.txt"
    f.write_text("0 0 0 0 0 0\n1 0.056612 0.070234 0.001 0 0\n2 -0.02 0.08 0 0 0\n")
    res.panel_shifts_path = str(f)
    got = calib.panel_shift_arrays(res)
    assert got[0][1].tolist() == [0.056612, 0.070234]      # file, full precision

    res.panel_shifts_path = None
    res._panel_unpacked = {"panel_delta_yz": "garbage", "panel_delta_theta": "x"}
    assert calib.panel_shift_arrays(res) is None


def test_project_state_stores_nested_tensors_as_numbers():
    torch = pytest.importorskip("torch")
    from types import SimpleNamespace
    from midas_gui.project import sanitize_result_dict
    import json
    res = SimpleNamespace(Lsd=1.0, _panel_unpacked={
        "panel_delta_yz": torch.tensor([[0.123456789, -0.5]], dtype=torch.float64)})
    d = json.loads(json.dumps(sanitize_result_dict(res)))
    assert d["_panel_unpacked"]["panel_delta_yz"] == [[0.123456789, -0.5]]
