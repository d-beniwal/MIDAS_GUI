"""The detector mask must reach the integration when corrections are on.

``midas_integrate_v2.integrate_with_corrections`` has no ``mask=`` argument
(the kernel geometries do), so with polarization or solid-angle correction
enabled, Batch Integrate built no geometry, never applied the mask, and every
masked hot pixel showed up in the eta-R cake. The fix passes the mask through
the backend's ``learnable_mask`` hook, for the data cake and its count cake.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

FIXTURE = (Path(__file__).resolve().parent.parent / "test_data" / "gui_synthetic"
           / "hydra" / "ge1" / "ps_ge1.txt")


@pytest.fixture
def setup():
    if not FIXTURE.is_file():
        pytest.skip("synthetic hydra geometry fixture not present")
    torch = pytest.importorskip("torch")
    m = pytest.importorskip("midas_integrate_v2")
    from midas_gui.helpers import spec_from_geometry_file
    spec = spec_from_geometry_file(str(FIXTURE), 4.0, 10.0, r_min=10.0,
                                   r_max=120.0, eta_min=120.0, eta_max=210.0)
    shape = (int(spec.NrPixelsZ), int(spec.NrPixelsY))
    rng = np.random.default_rng(1)
    mask = (rng.random(shape) < 0.05).astype(np.uint8)       # 1 = masked
    clean = np.full(shape, 100.0)
    hot = clean.copy(); hot[mask.astype(bool)] = 1.0e6        # junk under the mask
    pol = m.PolarizationCorrection(pol_fraction=0.99, pol_plane_eta_deg=90.0)
    return torch, spec, mask, clean, hot, (pol, None)


def _cake(torch, spec, mask, img, corrections):
    from midas_gui.workers import build_integration_context, integrate_frame
    ctx = build_integration_context(spec, "subpixel2", mask, corrections, True)
    assert ctx["corr_on"]
    _p, _s, cake, _cs = integrate_frame(
        torch.from_numpy(img), ctx["bin_spec"], ctx["geom"], "subpixel2",
        corrections, None, False, corr_counts=ctx["corr_counts"],
        return_cake=True, weighted=True, cnt_cake=ctx["cnt"],
        eta_take=ctx["eta_take"], corr_mask=ctx.get("corr_mask"))
    return cake


def test_masked_pixels_do_not_reach_the_corrected_cake(setup):
    torch, spec, mask, clean, hot, corr = setup
    a = _cake(torch, spec, mask, clean, corr)
    b = _cake(torch, spec, mask, hot, corr)
    assert np.isfinite(a).any()
    assert np.allclose(np.nan_to_num(a), np.nan_to_num(b)), \
        "values under the mask changed the corrected cake"


def test_without_the_mask_the_junk_does_show(setup):
    """Proves the masked pixels actually fall inside the binned range, so the
    test above is not passing vacuously."""
    torch, spec, mask, clean, hot, corr = setup
    b = _cake(torch, spec, None, hot, corr)
    assert np.nanmax(b) > 1.0e3


def test_mask_fingerprint_tells_moved_masks_apart():
    from midas_gui.helpers import mask_fingerprint
    a = np.zeros((64, 64), np.uint8); a[10:20, 10:20] = 1
    b = np.zeros((64, 64), np.uint8); b[30:40, 30:40] = 1   # same count, moved
    assert mask_fingerprint(a) != mask_fingerprint(b)
    assert mask_fingerprint(a) == mask_fingerprint(a.astype(np.float32))
    assert mask_fingerprint(None) is None


def test_nonfinite_values_under_the_mask_are_dropped_too(setup):
    """A dead pixel a bright-field divide turned into inf: multiplying it by a
    0 weight gives NaN, which would poison its bin. Masked pixels are zeroed
    instead."""
    torch, spec, mask, clean, hot, corr = setup
    bad = hot.copy()
    idx = np.flatnonzero(mask)
    bad.flat[idx[::2]] = np.inf
    bad.flat[idx[1::2]] = np.nan
    a = _cake(torch, spec, mask, clean, corr)
    b = _cake(torch, spec, mask, bad, corr)
    assert np.array_equal(np.isnan(a), np.isnan(b))
    assert np.allclose(np.nan_to_num(a), np.nan_to_num(b))


# ── Corrections tab preview ────────────────────────────────────────────
@pytest.fixture(scope="module")
def app():
    from PyQt5 import QtWidgets
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def _preview(app, image, mask, im_trans):
    from types import SimpleNamespace
    from midas_gui.workers import _CorrectionPreviewWorkerImpl
    calib = SimpleNamespace(
        Lsd=200000.0, BC_y=20.0, BC_z=40.0, tx=0.0, ty=0.0, tz=0.0,
        distortion={}, pxY=200.0, pxZ=200.0, NrPixelsY=64, NrPixelsZ=64,
        wavelength_A=0.1729, im_trans=list(im_trans))
    cfg = {"r_bin": 2.0, "eta_bin": 10.0,
           "polarization": {"frac": 0.99, "plane": 90.0}, "solid_angle": True}
    w = _CorrectionPreviewWorkerImpl(calib, image, None, mask, cfg)
    out, err = [], []
    w.finished.connect(out.append); w.failed.connect(err.append)
    w.run()                                   # synchronously, this thread
    assert not err, err
    return out[0]


@pytest.mark.parametrize("im_trans", [(), (1, 2)])
def test_corrections_preview_excludes_masked_pixels(app, im_trans):
    pytest.importorskip("midas_integrate_v2")
    rng = np.random.default_rng(3)
    mask = (rng.random((64, 64)) < 0.1).astype(np.uint8)
    clean = np.full((64, 64), 100.0)
    hot = clean.copy(); hot[mask.astype(bool)] = np.inf
    a = _preview(app, clean, mask, im_trans)
    b = _preview(app, hot, mask, im_trans)
    for key in ("profile_unc", "profile_corr"):
        assert np.allclose(np.nan_to_num(a[key]), np.nan_to_num(b[key])), key
    # Masked pixels no longer count as zeros: on a flat 100 frame, every R bin
    # the detector covers all the way round stays 100. (Outer bins drop with
    # or without a mask: the preview's unweighted eta-mean counts off-detector
    # eta cells as 0.)
    full = _preview(app, clean, None, im_trans)["profile_unc"]
    inner = np.isclose(full, 100.0)
    assert inner.sum() >= 3
    assert np.allclose(a["profile_unc"][inner], 100.0, rtol=1e-9)
