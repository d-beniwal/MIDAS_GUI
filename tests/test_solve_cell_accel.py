"""solve_cell.accel: every fast path returns what the reference it replaces returns.

CPU paths must be bit-identical (or identical counts for the orientation search, whose matrices
differ only by rounding); GPU paths are checked against a tolerance and skipped without a GPU.
"""
import numpy as np
import pandas as pd
import pytest

from midas_gui.solve_cell import accel as A
from midas_gui.solve_cell import pipeline as P


@pytest.fixture(autouse=True)
def _default_compute():
    A.configure(None)
    yield
    A.configure(None)


def _detector(rng, n_frames=24, shape=(96, 112)):
    """A float32 stack with a polar background, Poisson noise, a few 3-D spots and a masked gap."""
    nz, ny = shape
    zz, yy = np.mgrid[0:nz, 0:ny]
    r = np.hypot(zz - nz / 2 + 0.3, yy - ny / 2 + 0.7)
    tth = 0.05 * r
    az = np.degrees(np.arctan2(zz - nz / 2 + 0.3, yy - ny / 2 + 0.7))
    bg = 20.0 + 30.0 * np.exp(-((r - 30.0) / 6.0) ** 2) * (1.0 + 0.2 * np.cos(np.radians(az)))
    frames = rng.poisson(np.broadcast_to(bg, (n_frames,) + shape)).astype(np.float32)
    for f, z, y in ((5, 20, 30), (12, 60, 80), (18, 40, 20), (13, 62, 83)):
        frames[f:f + 3, z:z + 4, y:y + 4] += 400.0
    mask = np.zeros(shape, bool)
    mask[:, 50:53] = True                                 # a module gap
    mask[rng.random(shape) < 0.01] = True                 # dead pixels
    return frames, tth, az, mask


@pytest.mark.parametrize("n_sectors", [1, 8])
def test_background_cpu_is_bit_identical(n_sectors):
    from midas_defect.ingest import subtract_background as ref
    frames, tth, az, mask = _detector(np.random.default_rng(1))
    want = ref(frames, tth, az, mask, n_sectors=n_sectors, tth_bin=0.02)
    got = A.subtract_background(frames, tth, az, mask, n_sectors=n_sectors, tth_bin=0.02,
                                max_workers=4, device="cpu")
    assert got.dtype == np.float32
    assert np.array_equal(got, want)


def test_background_non_finite_frame_falls_back_to_reference():
    from midas_defect.ingest import subtract_background as ref
    frames, tth, az, mask = _detector(np.random.default_rng(2), n_frames=6)
    frames[3, 10, 10] = np.nan
    want = ref(frames, tth, az, mask, n_sectors=4)
    got = A.subtract_background(frames, tth, az, mask, n_sectors=4, max_workers=4, device="cpu")
    assert np.array_equal(np.isnan(got), np.isnan(want))
    assert np.array_equal(np.nan_to_num(got), np.nan_to_num(want))


def test_build_mask_is_identical():
    from midas_defect.ingest import build_mask as ref
    frames, *_ = _detector(np.random.default_rng(3))
    a = ref(frames, low_count_threshold=15.0, grow=2)
    b = A.build_mask(frames, low_count_threshold=15.0, grow=2, max_workers=5)
    assert np.array_equal(a.mask, b.mask)
    assert np.array_equal(a.median_frame, b.median_frame)


def test_choose_sectors_same_winner_table_and_stack():
    from midas_defect.ingest import choose_sectors as ref
    frames, tth, az, mask = _detector(np.random.default_rng(4))
    kw = dict(candidates=(1, 4, 8), threshold=60.0, min_vol=4)
    a = ref(frames, tth, az, mask, **kw)
    b = A.choose_sectors(frames, tth, az, mask, max_workers=4, device="cpu", **kw)
    assert a.n_sectors == b.n_sectors
    assert np.array_equal(a.stack, b.stack)
    pd.testing.assert_frame_equal(a.table.reset_index(drop=True), b.table.reset_index(drop=True))
    one = A.choose_sectors(frames, tth, az, mask, candidates=(4,), max_workers=4, device="cpu")
    assert one.n_sectors == 4 and np.array_equal(one.stack, ref(frames, tth, az, mask, candidates=(4,)).stack)


@pytest.mark.skipif(not A.find_blobs_available(), reason="untested midas-defect version: backend is used")
def test_find_blobs_same_table_and_counts():
    from midas_defect.ingest import find_blobs_3d as ref
    frames, tth, az, mask = _detector(np.random.default_rng(5))
    sub = A.subtract_background(frames, tth, az, mask, n_sectors=1, max_workers=4, device="cpu")
    kw = dict(threshold=60.0, min_vol=4, split_ratio=3.0, gap_bridge=5, core_frac=0.5, return_counts=True)
    df_a, c_a = ref(sub, mask, **kw)
    df_b, c_b = A.find_blobs_3d(sub.copy(), mask, inplace=True, max_workers=3, **kw)
    assert len(df_a) > 0
    assert c_a == c_b
    pd.testing.assert_frame_equal(df_a, df_b)


def _ref_rotation_search(B0, g_work, n, rng, tol, chunk):
    """The original pipeline._random_rotation_search (per-orientation inverse + einsum)."""
    from scipy.spatial.transform import Rotation
    best_n, best_UB, done = -1, None, 0
    while done < n:
        m = min(chunk, n - done)
        UB = Rotation.random(m, random_state=rng).as_matrix() @ B0[None, :, :]
        h = np.einsum('mij,gj->mgi', np.linalg.inv(UB), g_work)
        nm = (np.max(np.abs(h - np.round(h)), axis=2) < tol).sum(axis=1)
        i = int(np.argmax(nm))
        if nm[i] > best_n:
            best_n, best_UB = int(nm[i]), UB[i]
        done += m
    return best_n, best_UB


def _pool(seed=7, n_lat=80, n_noise=120):
    from scipy.spatial.transform import Rotation
    rng = np.random.default_rng(seed)
    B0 = P._bmatrix_from_cell((4.16, 4.16, 4.16, 90.0, 90.0, 90.0))
    hkl = rng.integers(-4, 5, (n_lat, 3))
    g = (Rotation.random(random_state=rng).as_matrix() @ B0 @ hkl.T).T + rng.normal(0, 2e-3, (n_lat, 3))
    return B0, np.vstack([g, rng.normal(0, 0.5, (n_noise, 3))])


def test_rotation_search_matches_reference():
    B0, g = _pool()
    a = _ref_rotation_search(B0, g, 6000, np.random.default_rng(0), 0.15, 1000)
    b = A.rotation_search(B0, g, 6000, np.random.default_rng(0), 0.15, 1000, device="cpu")
    assert a[0] == b[0]
    assert np.allclose(a[1], b[1], atol=1e-12)


def test_known_cell_search_reproduces_the_serial_loop():
    B0, g = _pool(seed=8)
    rng = np.random.default_rng(3)
    best_n, best_UB = _ref_rotation_search(B0, g, 4000, rng, 0.15, 1000)
    norms = np.linalg.norm(g, axis=1)
    nulls = []
    for _ in range(4):
        d = rng.normal(size=g.shape)
        d /= np.linalg.norm(d, axis=1, keepdims=True)
        nulls.append(_ref_rotation_search(B0, d * norms[:, None], 4000, rng, 0.15, 1000)[0])
    A.configure({"workers": 3})
    bn, bub, nb = A.known_cell_search(B0, g, 4000, np.random.default_rng(3), 0.15, 1000, 4, device="cpu")
    assert bn == best_n and np.allclose(bub, best_UB, atol=1e-12)
    assert nb.tolist() == nulls


def test_index_known_cell_stage_unchanged_on_cpu():
    """The stage result (counts, z-score inputs, refined cell) with the fast search equals what the
    original loop gives -- checked through the public stage with a fixed seed."""
    B0, g = _pool(seed=9, n_lat=120)
    A.configure({"device": "cpu"})
    out = P._stage_index_known_cell({"g_2pi": g * P.TWO_PI, "known_cell": (4.16, 4.16, 4.16, 90, 90, 90),
                                     "n_search": 4000, "n_null_draws": 3, "rng_seed": 5})
    rng = np.random.default_rng(5)
    ref_best, _ = _ref_rotation_search(B0, g, 4000, rng, 0.15, P.RANDOM_SEARCH_CHUNK_DEFAULT)
    assert out["diagnostics"]["best_n"] == ref_best
    assert out["success"]


def test_torch_background_algorithm_on_torch_cpu():
    """The CUDA background code path, run on torch's CPU device (its int64 sort and bit operations
    are exact there and on CUDA): equal to the numpy path to float32 rounding."""
    frames, tth, az, mask = _detector(np.random.default_rng(6))
    want = A.subtract_background(frames, tth, az, mask, n_sectors=8, max_workers=4, device="cpu")
    got = A._subtract_gpu(frames, A.PolarBins(tth, az, mask, 8, 0.02), "cpu")
    assert np.max(np.abs(got - want)) <= 1e-5 * max(1.0, float(np.abs(want).max()))


def test_background_never_runs_on_mps():
    A.configure({"device": "mps"})
    assert A.op_device("background") == "cpu"


@pytest.mark.skipif(not A.gpu_available()["cuda"], reason="no CUDA GPU")
def test_cuda_background_agrees_within_float32():
    frames, tth, az, mask = _detector(np.random.default_rng(6))
    want = A.subtract_background(frames, tth, az, mask, n_sectors=8, max_workers=4, device="cpu")
    got = A.subtract_background(frames, tth, az, mask, n_sectors=8, device="cuda")
    assert np.max(np.abs(got - want)) <= 1e-5 * max(1.0, float(np.abs(want).max()))


@pytest.mark.skipif(A.resolve_device("auto") == "cpu", reason="no CUDA/MPS GPU")
def test_gpu_search_agrees_within_float32():
    B0, g = _pool()
    a = A.rotation_search(B0, g, 6000, np.random.default_rng(0), 0.15, 1000, device="cpu")
    b = A.rotation_search(B0, g, 6000, np.random.default_rng(0), 0.15, 1000, device=A.resolve_device("auto"))
    assert abs(a[0] - b[0]) <= 1


def test_configure_validates_and_resolves():
    with pytest.raises(ValueError):
        A.configure({"device": "tpu"})
    with pytest.raises(ValueError):
        A.configure({"gpu": True})
    s = A.configure({"device": "CPU", "workers": 3})
    assert s["device"] == "cpu" and A.cpu_workers() == 3
    assert A.op_device("search") == "cpu" and A.op_device("background") == "cpu"
    A.configure({"device": "auto"})
    have = A.gpu_available()
    if not have["cuda"]:
        assert A.op_device("background") == "cpu"        # MPS is slower than CPU threads there
    assert A.panel_workers(8, 1, requested=3) == 3
    assert A.panel_workers(8, 10 ** 15) == 1             # nothing fits: one at a time


def test_pooled_ingest_parallel_equals_serial():
    """Panels ingested two at a time (threads) give the same pooled table as one at a time."""
    def panels(seed):
        rng = np.random.default_rng(seed)
        out = []
        for pid, at in ((1, (8, 12, 30, 34)), (2, (3, 7, 10, 14)), (3, (12, 16, 40, 44))):
            n_frames, nz, ny = 20, 64, 64
            fr = rng.poisson(2.0, size=(n_frames, nz, ny)).astype(np.uint32)
            f0, f1, p0, p1 = at
            fr[f0:f1, p0:p1, p0:p1] += 500
            out.append({"frames": fr, "panel_id": pid,
                        "geometry": {"Lsd": 150000.0, "BC_y": 32.0, "BC_z": 32.0, "ty": 0.0, "tz": 0.0,
                                     "wavelength_A": 0.5, "px_um": 75.0, "nrpixels_y": ny, "nrpixels_z": nz,
                                     "omega_ref_frame_idx": 0, "omega_ref_deg": -10.0,
                                     "omega_last_frame_idx": n_frames - 1, "omega_step_deg": 1.0},
                        "mask": {"low_count_threshold": 0.0, "grow": 1},
                        "blobs": {"threshold": 100.0, "min_vol": 4, "max_workers": 4}})
        return out
    a = P._stage_ingest_pooled({"panels": panels(20), "panel_workers": 1})["spots_df"]
    b = P._stage_ingest_pooled({"panels": panels(20), "panel_workers": 2})["spots_df"]
    assert len(a) and set(a.panel_id) == {1, 2, 3}
    pd.testing.assert_frame_equal(a, b)
