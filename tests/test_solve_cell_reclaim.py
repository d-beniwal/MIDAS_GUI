"""headless._reclaim must survive a refit that cannot determine the cell (coplanar hkl)."""
import numpy as np

from midas_gui.solve_cell import headless as H
from midas_gui.solve_cell import pipeline as P


def _lattice_g(UB, hkl):
    return 2.0 * np.pi * (UB @ hkl.T).T


def test_reclaim_keeps_previous_claim_when_refit_fails(monkeypatch):
    UB = np.eye(3) / 4.0
    hkl = np.array([[h, k, l] for h in range(-2, 3) for k in range(-2, 3) for l in range(-2, 3)
                    if (h, k, l) != (0, 0, 0)], float)
    g = _lattice_g(UB, hkl)
    avail = np.ones(len(g), bool)
    calls = {"n": 0}
    real = P.refit_domain

    def flaky(h, gg, s, classify=True):
        # the loop's refits run with classify=False; the returned claim's fit is redone once with
        # the classification (same hkl/g as a refit that already succeeded)
        if not classify:
            calls["n"] += 1
            if calls["n"] >= 2:
                raise ValueError("the hkl are coplanar (or collinear): H is rank-deficient")
        return real(h, gg, s, classify=classify)

    monkeypatch.setattr(P, "refit_domain", flaky)
    # perturb so the first refit changes UB a little and a second iteration happens
    r = {"UB": UB * 1.002}
    ok, res = H._reclaim(r, g, avail, 0.5, 1e-3, 0.15)
    assert ok.sum() > 0 and res is not None and calls["n"] >= 1

    def always(h, gg, s, classify=True):
        raise ValueError("the hkl are coplanar (or collinear)")

    monkeypatch.setattr(P, "refit_domain", always)
    ok, res = H._reclaim(r, g, avail, 0.5, 1e-3, 0.15)
    assert res is None and ok.sum() > 0          # the seed claim, with the seed result kept by the caller
