"""Solve Cell stages 6-8: recover missed spots, integrate & merge, refine the structure.

Two pieces, both driven by :mod:`midas_gui.solve_cell.structure` (Qt-free):

* :class:`StructureStages` -- the three stage boxes for the controls column and
  the logic behind their buttons (worker threads, project writes, restore).
  The Solve Cell tab hands it a few callbacks and stays unaware of the details.
* :class:`StructureView` -- the right-side "Structure" tab: a readable summary
  of every step that has run, the recovery counts per domain, merged F2 and the
  F2(obs) vs F2(calc) agreement of the refinement, plus every table.

Every step result is kept in the form the project stores (``{"meta", "tables"}``,
see ``structure.stage_record``), so a restored project and a fresh run look the
same to the view and to the next step.
"""
from __future__ import annotations

import html
import json
from typing import Callable, Dict, Optional

import numpy as np
import pandas as pd
import pyqtgraph as pg
from PyQt5 import QtCore, QtWidgets

from midas_gui import style as S

STEPS = ("recover", "integrate", "refine")
_STAGE_LABELS = {"recover": "Recover missed spots", "integrate": "Integrate & merge",
                 "refine": "Refine structure"}
_STATUS_COLORS = {"found": "#38d9a9", "found_other": "#63e6be", "found_unclaimed": "#a9e34b",
                  "recovered": "#ffa94d", "neighbour": "#ffd43b", "weak": "#868e96",
                  "absent": "#495057", "masked": "#343a40", "edge": "#5c7cfa"}

_HINT_RECOVER = (
    "Ingest removes the background before it finds spots, and its cuts (threshold, minimum "
    "volume, minimum frames) can discard real reflections. With the lattice solved, every "
    "reflection's position is predicted, and only small windows around predictions that no "
    "spot explains are searched in the raw frames. The detection threshold is calibrated "
    "on decoy windows (the same positions shifted in ω), so the false-alarm rate is "
    "measured, not assumed. Recovered spots refit each domain and feed step 7.")
_HINT_INTEGRATE = (
    "midas-sx integrates every reflection in the raw frames (profile box, background, "
    "Lorentz-polarisation), scales the runs (one per domain and panel) and merges "
    "symmetry equivalents. Both polarisation planes are tried; the plane is only chosen "
    "by the data when R_int clearly differs, otherwise horizontal (90°) is used.")
_HINT_REFINE = (
    "Least-squares refinement of atom positions (and ADPs) against the merged F² with "
    "midas-sx, cell held fixed. The result is checked: perturbed starts must end at the "
    "same point, and permuted intensities must fail. midas-sx is alpha: quote coordinates "
    "with σ×GooF, not ADPs.")


def _muted(text: str) -> QtWidgets.QLabel:
    lab = QtWidgets.QLabel(text)
    lab.setWordWrap(True)
    lab.setStyleSheet(f"color:{S.MUTED};font-size:11px")
    return lab


def _left(w: QtWidgets.QWidget) -> QtWidgets.QHBoxLayout:
    h = QtWidgets.QHBoxLayout()
    h.setContentsMargins(0, 0, 0, 0)
    h.addWidget(w); h.addStretch(1)
    return h


def _spin(lo, hi, val, step=1.0, dec=0, width=70, tip=""):
    w = QtWidgets.QDoubleSpinBox() if dec else QtWidgets.QSpinBox()
    w.setRange(lo, hi)
    if dec:
        w.setDecimals(dec); w.setSingleStep(step)
    w.setValue(val)
    w.setMaximumWidth(width)
    if tip:
        w.setToolTip(tip)
    return w


def parse_atoms(text: str) -> list:
    """Atoms typed one per line: ``label element x y z [B_iso]`` (``#`` starts a comment)."""
    atoms = []
    for n, line in enumerate(text.splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.replace(",", " ").split()
        if len(parts) not in (5, 6):
            raise ValueError(f"atom line {n}: expected 'label element x y z [B_iso]', got {line!r}")
        a = {"label": parts[0], "element": parts[1], "xyz": [float(_frac(v)) for v in parts[2:5]]}
        if len(parts) == 6:
            a["B"] = float(parts[5])
        atoms.append(a)
    return atoms


def _frac(v: str) -> float:
    if "/" in v:
        num, den = v.split("/", 1)
        return float(num) / float(den)
    return float(v)


def _model_to_state(model: dict, cell_mode=None) -> dict:
    """GUI model-form state from a headless ``model`` spec (``{"cif"}`` or space group + atoms)."""
    if model.get("cif"):
        st = {"model_src": 1, "cif": str(model["cif"])}
        st["cell_src"] = 1 if cell_mode == "model" else 0
        return st
    lines = []
    for a in model.get("atoms") or []:
        B = a.get("B")
        if B is None and a.get("U") is not None:
            B = 8.0 * np.pi ** 2 * float(a["U"])
        lines.append(" ".join([str(a.get("label") or a["element"]), str(a["element"])]
                              + [f"{float(v):.6g}" for v in a["xyz"]] + ([f"{float(B):.4g}"] if B is not None else [])))
    return {"model_src": 0, "space_group": int(model.get("space_group", 1)), "atoms": "\n".join(lines), "cell_src": 0}


# ─────────────────────────────────────────────────────────────────────────────
#  read-only table
# ─────────────────────────────────────────────────────────────────────────────

class DataFrameModel(QtCore.QAbstractTableModel):
    def __init__(self, df: Optional[pd.DataFrame] = None, parent=None):
        super().__init__(parent)
        self._df = df if df is not None else pd.DataFrame()

    def set_frame(self, df: Optional[pd.DataFrame]):
        self.beginResetModel()
        self._df = df if df is not None else pd.DataFrame()
        self.endResetModel()

    def rowCount(self, parent=QtCore.QModelIndex()):
        return 0 if parent.isValid() else len(self._df)

    def columnCount(self, parent=QtCore.QModelIndex()):
        return 0 if parent.isValid() else len(self._df.columns)

    def data(self, index, role=QtCore.Qt.DisplayRole):
        if role != QtCore.Qt.DisplayRole or not index.isValid():
            return None
        v = self._df.iat[index.row(), index.column()]
        if isinstance(v, (float, np.floating)):
            return "" if not np.isfinite(v) else f"{v:.5g}"
        return str(v)

    def headerData(self, section, orientation, role=QtCore.Qt.DisplayRole):
        if role != QtCore.Qt.DisplayRole:
            return None
        if orientation == QtCore.Qt.Horizontal:
            return str(self._df.columns[section]) if section < len(self._df.columns) else None
        return str(section)


def _table() -> (QtWidgets.QTableView, DataFrameModel):
    model = DataFrameModel()
    proxy = QtCore.QSortFilterProxyModel()
    proxy.setSourceModel(model)
    view = QtWidgets.QTableView()
    view.setModel(proxy)
    view.setSortingEnabled(True)
    view.setAlternatingRowColors(True)
    view.verticalHeader().setDefaultSectionSize(18)
    return view, model


# ─────────────────────────────────────────────────────────────────────────────
#  the right-side view
# ─────────────────────────────────────────────────────────────────────────────

class StructureView(QtWidgets.QWidget):
    """Summary + plots + tables of the recorded structure steps."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._records: Dict[str, dict] = {}
        v = QtWidgets.QVBoxLayout(self)
        v.setContentsMargins(4, 4, 4, 4)
        split = QtWidgets.QSplitter(QtCore.Qt.Vertical)
        top = QtWidgets.QSplitter(QtCore.Qt.Horizontal)
        self._summary = QtWidgets.QTextBrowser()
        self._summary.setOpenExternalLinks(False)
        top.addWidget(self._summary)
        plots = QtWidgets.QTabWidget()
        self._status_plot = pg.PlotWidget()
        self._status_plot.setLabel("left", "predicted reflections")
        self._status_plot.addLegend(offset=(5, 5))
        plots.addTab(self._status_plot, "Recovery")
        self._f2_plot = pg.PlotWidget()
        self._f2_plot.setLabel("bottom", "log10 F²(calc)")
        self._f2_plot.setLabel("left", "log10 F²(obs)")
        plots.addTab(self._f2_plot, "F² obs vs calc")
        top.addWidget(plots)
        top.setStretchFactor(0, 3); top.setStretchFactor(1, 2)
        split.addWidget(top)
        self._tabs = QtWidgets.QTabWidget()
        self._tables = {}
        for key, title in (("predictions", "Predictions"), ("recovered_spots", "Recovered spots"),
                           ("decoys", "Decoys"), ("merged", "Merged F²"), ("obs", "Observations"),
                           ("f2", "Refinement F²")):
            view, model = _table()
            self._tables[key] = model
            self._tabs.addTab(view, title)
        split.addWidget(self._tabs)
        split.setStretchFactor(0, 3); split.setStretchFactor(1, 2)
        v.addWidget(split)
        self.set_records({})

    def set_records(self, records: Dict[str, dict]):
        self._records = {k: v for k, v in (records or {}).items() if v}
        self._summary.setHtml(summary_html(self._records))
        tabs = {}
        for step in STEPS:
            tabs.update((self._records.get(step) or {}).get("tables") or {})
        for key, model in self._tables.items():
            model.set_frame(tabs.get(key))
        self._plot_status()
        self._plot_f2()

    def _plot_status(self):
        p = self._status_plot
        p.clear()
        rec = self._records.get("recover")
        if not rec:
            return
        by_dom = (rec["meta"].get("summary") or {}).get("by_domain") or {}
        doms = list(by_dom)
        if not doms:
            return
        bottom = np.zeros(len(doms))
        x = np.arange(len(doms))
        for st, col in _STATUS_COLORS.items():
            h = np.array([by_dom[d].get(st, 0) for d in doms], float)
            if not h.any():
                continue
            p.addItem(pg.BarGraphItem(x=x, height=h, y0=bottom, width=0.7, brush=col, name=st))
            # BarGraphItem has no legend sample; add a hidden curve for it
            p.plot([np.nan], [np.nan], pen=None, symbol="s", symbolBrush=col, symbolSize=8, name=st)
            bottom += h
        p.getAxis("bottom").setTicks([[(i, d) for i, d in enumerate(doms)]])

    def _plot_f2(self):
        p = self._f2_plot
        p.clear()
        rec = self._records.get("refine")
        F = (rec or {}).get("tables", {}).get("f2")
        if F is None or "F2_calc" not in F or not len(F):
            return
        fo, fc = F.F2.to_numpy(float), F.F2_calc.to_numpy(float)
        ok = (fo > 0) & (fc > 0)
        if not ok.any():
            return
        lo, lc = np.log10(fo[ok]), np.log10(fc[ok])
        p.addItem(pg.ScatterPlotItem(x=lc, y=lo, size=6, brush=pg.mkBrush(S.ACCENT or "#5c9dff"), pen=None))
        a, b = float(min(lo.min(), lc.min())), float(max(lo.max(), lc.max()))
        p.plot([a, b], [a, b], pen=pg.mkPen("#888888", width=1, style=QtCore.Qt.DashLine))


def _fmt(v, nd=4):
    if v is None:
        return "—"
    try:
        f = float(v)
    except (TypeError, ValueError):
        return html.escape(str(v))
    return "—" if not np.isfinite(f) else f"{f:.{nd}g}"


def _cell(c):
    if not c:
        return "—"
    return (f"{c[0]:.4f} {c[1]:.4f} {c[2]:.4f} Å, "
            f"{c[3]:.2f}° {c[4]:.2f}° {c[5]:.2f}°")


def summary_html(records: Dict[str, dict]) -> str:
    """Human-readable account of the steps that have run (Qt-free, tested)."""
    if not records:
        return ("<p><b>No structure steps yet.</b></p><p>Once the lattice is indexed and refined "
                "(steps 1–5), run <b>6. Recover missed spots</b>, then <b>7. Integrate &amp; merge</b> "
                "and <b>8. Refine structure</b>. Step 6 is optional but recommended: it puts back real "
                "reflections the ingest cuts removed.</p>")
    out = []
    rec = records.get("recover")
    if rec:
        m = rec["meta"]
        s = m.get("summary") or {}
        bs = s.get("by_status") or {}
        out.append("<h3>6. Recover missed spots</h3>")
        out.append(f"<p>{s.get('n_predicted', 0)} reflections predicted on the detector. "
                   f"Found by ingest: <b>{bs.get('found', 0)}</b> (+{bs.get('found_other', 0)} on another "
                   f"domain's spot, +{bs.get('found_unclaimed', 0)} on an unassigned spot). "
                   f"<b style='color:{_STATUS_COLORS['recovered']}'>Recovered from the raw frames: "
                   f"{bs.get('recovered', 0)}</b>. Weak/absent: {bs.get('weak', 0)}/{bs.get('absent', 0)}; "
                   f"next to another spot: {bs.get('neighbour', 0)}; masked/edge: "
                   f"{bs.get('masked', 0)}/{bs.get('edge', 0)}.</p>")
        out.append(f"<p>Completeness of the ingest list: {_fmt(100 * s.get('ingest_completeness', float('nan')), 3)} % "
                   f"→ with recovered spots {_fmt(100 * s.get('completeness_with_recovered', float('nan')), 3)} %.</p>")
        mr = s.get("miss_reasons") or {}
        if mr:
            why = {"single_frame": "seen on one frame only (ingest needs ≥ min frames)",
                   "small_volume": "too few voxels (ingest minimum volume)",
                   "below_threshold": "below the ingest intensity threshold", "other": "other"}
            short = {"single_frame": "one frame only", "small_volume": "too few voxels",
                     "below_threshold": "below the intensity threshold", "other": "other"}
            out.append("<p>Why ingest missed them (ingest cuts each one failed): " + "; ".join(
                f"{v} {why[k] if k in why else ' + '.join(short.get(p, p) for p in k.split('+'))}"
                for k, v in mr.items()) + ".</p>")
        thr = s.get("threshold_all_panels") or {}
        out.append(f"<p>Detection threshold I/σ ≥ {_fmt(thr.get('threshold'))} "
                   f"(decoy false-alarm rate {_fmt(100 * (thr.get('decoy_rate_at_threshold') or 0), 2)} % "
                   f"of {thr.get('n_decoys', '—')} decoys; per panel: "
                   + ", ".join(f"P{k} {_fmt(v)}" for k, v in (s.get("threshold_by_panel") or {}).items())
                   + ").</p>")
        refit = m.get("refit") or {}
        if refit:
            out.append("<table cellspacing=4><tr><th align=left>domain</th><th>spots</th>"
                       "<th align=left>cell before</th><th>+ recovered</th><th align=left>cell after</th></tr>")
            for d, r in refit.items():
                b, a = r.get("before", {}), r.get("after", {})
                out.append(f"<tr><td>{html.escape(str(d))}</td><td align=right>{b.get('n_reflections', '—')}</td>"
                           f"<td>{_cell(b.get('cell'))}</td><td align=right>{r.get('n_added', 0)}</td>"
                           f"<td>{_cell(a.get('cell'))}</td></tr>")
            out.append("</table>")
        err = m.get("orientation_errors") or {}
        if err:
            out.append("<p style='color:#ffa94d'>Skipped domains: " + "; ".join(
                f"{html.escape(str(k))}: {html.escape(str(v))}" for k, v in err.items()) + "</p>")
    rec = records.get("integrate")
    if rec:
        m = rec["meta"]
        plane = m.get("chosen_plane")
        out.append("<h3>7. Integrate &amp; merge (midas-sx)</h3>")
        bp = (m.get("by_plane") or {}).get(str(plane)) or {}
        src = bp.get("obs_by_source") or {}
        out.append(f"<p>{bp.get('n_obs', 0)} observations integrated ("
                   + ", ".join(f"{v} {html.escape(k)}" for k, v in src.items()) + ").</p>")
        out.append(f"<p>Polarisation plane: <b>{_fmt(plane)}°</b> — {html.escape(str(m.get('plane_rule', '')))}</p>")
        tabs = bp.get("tables") or {}
        if tabs:
            out.append("<table cellspacing=4><tr><th align=left>table</th><th>observations</th><th>unique</th>"
                       "<th>redundancy</th><th>R_int</th></tr>")
            for k, t in tabs.items():
                out.append(f"<tr><td>{html.escape(str(k))}</td><td align=right>{t.get('n_obs')}</td>"
                           f"<td align=right>{t.get('n_unique')}</td><td align=right>{_fmt(t.get('redundancy'), 3)}</td>"
                           f"<td align=right>{_fmt(t.get('r_int'), 3)}</td></tr>")
            out.append("</table>")
            low = [k for k, t in tabs.items() if (t.get("redundancy") or 0) < 2]
            if low:
                out.append(f"<p style='color:{S.MUTED}'>Redundancy below 2 for {', '.join(map(str, low))}: "
                           "R_int then says little about the data quality.</p>")
    rec = records.get("refine")
    if rec:
        m = rec["meta"]
        mm = m.get("main") or {}
        out.append("<h3>8. Refine structure (midas-sx)</h3>")
        verdict = m.get("verdict") or []
        ok = verdict == ["passed every gate"]
        col = "#38d9a9" if ok else "#ffa94d"
        out.append(f"<p><b style='color:{col}'>{'Passed every check' if ok else 'Check the result'}</b>: "
                   + html.escape("; ".join(verdict)) + "</p>")
        out.append(f"<p>{m.get('n_reflections', '—')} merged reflections ({', '.join(map(str, m.get('domains') or []))}); "
                   f"R1 {_fmt(100 * mm.get('R1', float('nan')), 3)} %, wR2 {_fmt(100 * mm.get('wR2', float('nan')), 3)} %, "
                   f"GooF {_fmt(mm.get('goof'), 3)}, {mm.get('n_par', '—')} parameters, "
                   f"{mm.get('n_rejected', 0)} outliers rejected.</p>")
        atoms = mm.get("atoms") or []
        if atoms:
            out.append("<table cellspacing=4><tr><th align=left>atom</th><th align=left>x y z (start → refined)</th>"
                       "<th>U_iso</th><th align=left>shift ± σ×GooF (Å)</th></tr>")
            for a in atoms:
                xs = " ".join(f"{v:.4f}" for v in a.get("xyz_start", []))
                xr = " ".join(f"{v:.4f}" for v in a.get("xyz", []))
                sh = ", ".join(f"{html.escape(n)} {d['value']:+.4f} ± {d['sigma_rescaled']:.4f}"
                               for n, d in (a.get("coord_shifts_A") or {}).items()) or "fixed by symmetry"
                out.append(f"<tr><td>{html.escape(str(a.get('label')))}</td><td>{xs} → <b>{xr}</b></td>"
                           f"<td align=right>{_fmt(a.get('U_iso'), 3)}</td><td>{sh}</td></tr>")
            out.append("</table>")
        cav = m.get("caveats") or []
        if cav:
            out.append(f"<p style='color:{S.MUTED};font-size:11px'>" + "<br>".join(html.escape(c) for c in cav) + "</p>")
    return "\n".join(out)


# ─────────────────────────────────────────────────────────────────────────────
#  the stage boxes and their logic
# ─────────────────────────────────────────────────────────────────────────────

class StructureStages(QtCore.QObject):
    """Builds group boxes 6-8 and runs them.

    ``session()`` returns the in-memory Solve Cell record (``project.read_solve_cell``
    shape: ingest/diamond/index) or None; ``project_path()`` the open project or None;
    ``log(str)``; ``set_busy(bool)``; ``finish_stage(key, ok, error, note)``;
    ``worker_cls`` is ``SolveCellWorker``; ``warn(title, text)`` shows a message.
    """

    recordsChanged = QtCore.pyqtSignal(object)

    def __init__(self, *, session: Callable[[], Optional[dict]], project_path: Callable[[], Optional[str]],
                 log: Callable[[str], None], set_busy: Callable[[bool], None],
                 finish_stage: Callable[..., None], warn: Callable[[str, str], None], worker_cls,
                 parent_widget: QtWidgets.QWidget):
        super().__init__(parent_widget)
        self._session, self._project_path = session, project_path
        self._log, self._set_busy, self._finish, self._warn = log, set_busy, finish_stage, warn
        self._worker_cls, self._pw = worker_cls, parent_widget
        self._worker = None
        self._records: Dict[str, dict] = {}      # {step: {"meta", "tables"}}
        self._live: Dict[str, dict] = {}         # results of steps run this session (full objects)
        self._unsaved: set = set()
        self._inputs = None
        self._crystal = None
        self.groups = [self._build_recover(), self._build_integrate(), self._build_refine()]
        self.update_enabled(False)

    # ── UI ──
    def _build_recover(self):
        g = QtWidgets.QGroupBox("6. Recover missed spots")
        f = QtWidgets.QFormLayout(g); f.setSpacing(4)
        f.addRow(_muted(_HINT_RECOVER))
        # structure model (first needed here: space group + cell set which reflections exist)
        self._model_src = QtWidgets.QComboBox()
        self._model_src.addItems(["Space group + atoms", "CIF file"])
        self._model_src.setMaximumWidth(150)
        self._model_src.setToolTip("Start model for the predictions (space group + cell) and for step 8 "
                                   "(atoms). Type it in, or load a CIF.")
        f.addRow("model:", self._model_src)
        self._sg = _spin(1, 230, 225, width=70, tip="Space-group number (International Tables, standard "
                                                     "setting; origin choice 2 for centrosymmetric groups).")
        self._sg_row = QtWidgets.QWidget(); h = QtWidgets.QHBoxLayout(self._sg_row); h.setContentsMargins(0, 0, 0, 0)
        h.addWidget(QtWidgets.QLabel("space group")); h.addWidget(self._sg); h.addStretch(1)
        f.addRow(self._sg_row)
        self._atoms = QtWidgets.QPlainTextEdit()
        self._atoms.setPlaceholderText("one per line:  label element x y z [B_iso]\n"
                                       "La1 La 0 0 0\nB1 B 0.1996 1/2 1/2")
        self._atoms.setMaximumHeight(70)
        self._atoms.setToolTip("Asymmetric unit, fractional coordinates (fractions like 1/2 allowed). "
                               "B_iso in Å² (default 0.4).")
        f.addRow(self._atoms)
        self._cif = QtWidgets.QLineEdit(); self._cif.setPlaceholderText("model.cif")
        cif_btn = QtWidgets.QPushButton("…"); cif_btn.setMaximumWidth(28)
        cif_btn.clicked.connect(self._browse_cif)
        self._cif_row = QtWidgets.QWidget(); h = QtWidgets.QHBoxLayout(self._cif_row); h.setContentsMargins(0, 0, 0, 0)
        h.addWidget(self._cif, 1); h.addWidget(cif_btn)
        f.addRow(self._cif_row)
        self._cell_src = QtWidgets.QComboBox()
        self._cell_src.addItems(["Refined (domains)", "Model"])
        self._cell_src.setMaximumWidth(150)
        self._cell_src.setToolTip("Cell for predictions and refinement: the mean conventional cell of the "
                                  "indexed domains (symmetrised to the model's crystal system -- right for a "
                                  "sample under pressure), or the model's own cell (CIF only).")
        f.addRow("cell:", self._cell_src)
        self._model_src.currentIndexChanged.connect(self._on_model_src)
        self._on_model_src(0)
        self._r_px = _spin(1, 20, 4, width=60, tip="Search half-width around each prediction, pixels.")
        self._r_fr = _spin(0, 20, 3, width=60, tip="Search half-width in frames.")
        row = QtWidgets.QHBoxLayout(); row.addWidget(QtWidgets.QLabel("window ±px")); row.addWidget(self._r_px)
        row.addSpacing(6); row.addWidget(QtWidgets.QLabel("±frames")); row.addWidget(self._r_fr); row.addStretch(1)
        f.addRow(row)
        self._r_fa = _spin(0.1, 10.0, 1.0, step=0.5, dec=1, width=60,
                           tip="Accepted decoy false-alarm rate, %: the threshold is the smallest I/σ that at "
                               "most this fraction of decoy windows reach.")
        self._r_sig = _spin(1.0, 50.0, 5.0, step=0.5, dec=1, width=60, tip="Lowest I/σ threshold ever used.")
        row = QtWidgets.QHBoxLayout(); row.addWidget(QtWidgets.QLabel("false alarm %")); row.addWidget(self._r_fa)
        row.addSpacing(6); row.addWidget(QtWidgets.QLabel("I/σ ≥")); row.addWidget(self._r_sig); row.addStretch(1)
        f.addRow(row)
        self._recover_btn = S.primary_btn("Recover Missed Spots")
        self._recover_btn.setMaximumWidth(190)
        self._recover_btn.clicked.connect(self._run_recover)
        f.addRow(_left(self._recover_btn))
        self._recover_status = _muted("—")
        f.addRow(self._recover_status)
        return g

    def _build_integrate(self):
        g = QtWidgets.QGroupBox("7. Integrate & merge (midas-sx)")
        f = QtWidgets.QFormLayout(g); f.setSpacing(4)
        f.addRow(_muted(_HINT_INTEGRATE))
        self._targets = QtWidgets.QComboBox()
        self._targets.addItems(["Observed spots", "Every prediction"])
        self._targets.setMaximumWidth(150)
        self._targets.setToolTip("Observed: integrate the spots ingest found plus the recovered ones. Every "
                                 "prediction: integrate at every unobstructed predicted position, weak ones "
                                 "included (no selection by intensity).")
        f.addRow("integrate:", self._targets)
        self._use_recovered = QtWidgets.QCheckBox("include recovered spots (step 6)")
        self._use_recovered.setChecked(True)
        f.addRow(self._use_recovered)
        self._pol = QtWidgets.QComboBox()
        self._pol.addItems(["Auto (data decide)", "90° (horizontal)", "0° (vertical)"])
        self._pol.setMaximumWidth(150)
        f.addRow("polarisation:", self._pol)
        self._scale = QtWidgets.QComboBox()
        self._scale.addItems(["Smooth per run", "One per run", "None"])
        self._scale.setMaximumWidth(150)
        self._scale.setToolTip("Run scaling before the merge (midas-sx merge_runs): a smooth scale over the "
                               "frame index (default, validated), one constant per run, or none.")
        f.addRow("scale:", self._scale)
        self._integrate_btn = S.primary_btn("Integrate && Merge")
        self._integrate_btn.setMaximumWidth(190)
        self._integrate_btn.clicked.connect(self._run_integrate)
        f.addRow(_left(self._integrate_btn))
        self._integrate_status = _muted("—")
        f.addRow(self._integrate_status)
        return g

    def _build_refine(self):
        g = QtWidgets.QGroupBox("8. Refine structure (midas-sx)")
        f = QtWidgets.QFormLayout(g); f.setSpacing(4)
        f.addRow(_muted(_HINT_REFINE))
        self._adp = QtWidgets.QCheckBox("refine U_iso"); self._adp.setChecked(True)
        self._joint = QtWidgets.QCheckBox("all domains jointly"); self._joint.setChecked(True)
        self._joint.setToolTip("One refinement against every domain's merged table, one scale per domain. "
                               "Off: only the largest table.")
        row = QtWidgets.QHBoxLayout(); row.addWidget(self._adp); row.addWidget(self._joint); row.addStretch(1)
        f.addRow(row)
        self._starts = _spin(0, 20, 5, width=60, tip="Perturbed starts (0.05 Å shifts). They must all end at "
                                                      "one point; they count as one result.")
        self._nulls = _spin(0, 20, 3, width=60, tip="Permutation-null refinements (intensities shuffled). "
                                                     "They must fail.")
        row = QtWidgets.QHBoxLayout(); row.addWidget(QtWidgets.QLabel("starts")); row.addWidget(self._starts)
        row.addSpacing(6); row.addWidget(QtWidgets.QLabel("nulls")); row.addWidget(self._nulls); row.addStretch(1)
        f.addRow(row)
        self._outlier = _spin(0.0, 50.0, 5.0, step=0.5, dec=1, width=60,
                              tip="Reject reflections whose residual exceeds this many σ (0: keep all).")
        f.addRow("outliers >σ:", _left(self._outlier))
        self._refine_btn = S.primary_btn("Refine Structure")
        self._refine_btn.setMaximumWidth(190)
        self._refine_btn.clicked.connect(self._run_refine)
        f.addRow(_left(self._refine_btn))
        self._refine_status = _muted("—")
        f.addRow(self._refine_status)
        self._export_btn = QtWidgets.QPushButton("Export results…")
        self._export_btn.setMaximumWidth(150)
        self._export_btn.setToolTip("Write every step's tables (CSV), summaries (JSON) and the merged "
                                    "reflections as SHELX .hkl files to a folder.")
        self._export_btn.clicked.connect(self._export)
        f.addRow(_left(self._export_btn))
        return g

    def _on_model_src(self, i: int):
        cif = i == 1
        self._cif_row.setVisible(cif)
        self._sg_row.setVisible(not cif)
        self._atoms.setVisible(not cif)
        if not cif:
            self._cell_src.setCurrentIndex(0)
        self._cell_src.setEnabled(cif)

    def _browse_cif(self):
        p, _ = QtWidgets.QFileDialog.getOpenFileName(self._pw, "Structure model (CIF)", "", "CIF (*.cif);;All (*)")
        if p:
            self._cif.setText(p)

    # ── state ──
    def model_state(self) -> dict:
        return {"model_src": self._model_src.currentIndex(), "space_group": self._sg.value(),
                "atoms": self._atoms.toPlainText(), "cif": self._cif.text(), "cell_src": self._cell_src.currentIndex(),
                "search_px": self._r_px.value(), "search_frames": self._r_fr.value(),
                "false_alarm_pct": self._r_fa.value(), "sigma_threshold": self._r_sig.value(),
                "targets": self._targets.currentIndex(), "use_recovered": self._use_recovered.isChecked(),
                "pol": self._pol.currentIndex(), "scale": self._scale.currentIndex(),
                "refine_adp": self._adp.isChecked(), "joint": self._joint.isChecked(),
                "n_starts": self._starts.value(), "n_null": self._nulls.value(), "outlier_sigma": self._outlier.value()}

    def set_model_state(self, st: Optional[dict]):
        if not st:
            return
        setters = {"model_src": self._model_src.setCurrentIndex, "space_group": self._sg.setValue,
                   "atoms": self._atoms.setPlainText, "cif": self._cif.setText, "cell_src": self._cell_src.setCurrentIndex,
                   "search_px": self._r_px.setValue, "search_frames": self._r_fr.setValue,
                   "false_alarm_pct": self._r_fa.setValue, "sigma_threshold": self._r_sig.setValue,
                   "targets": self._targets.setCurrentIndex, "use_recovered": self._use_recovered.setChecked,
                   "pol": self._pol.setCurrentIndex, "scale": self._scale.setCurrentIndex,
                   "refine_adp": self._adp.setChecked, "joint": self._joint.setChecked,
                   "n_starts": self._starts.setValue, "n_null": self._nulls.setValue,
                   "outlier_sigma": self._outlier.setValue}
        for k, fn in setters.items():
            if k in st and st[k] is not None:
                try:
                    fn(st[k])
                except Exception:
                    pass

    def records(self) -> Dict[str, dict]:
        return dict(self._records)

    def busy(self) -> bool:
        return self._worker is not None and self._worker.isRunning()

    def update_enabled(self, have_domains: bool):
        idle = not self.busy()
        self._recover_btn.setEnabled(have_domains and idle)
        self._integrate_btn.setEnabled(have_domains and idle)
        self._refine_btn.setEnabled(have_domains and idle and "integrate" in self._records)
        self._export_btn.setEnabled(bool(self._records) and idle)

    def invalidate(self, reason: str = ""):
        """The spots or domains changed: every structure step is out of date."""
        if not self._records and not self._live:
            return
        self._records, self._live, self._unsaved = {}, {}, set()
        self._inputs = None
        for lab in (self._recover_status, self._integrate_status, self._refine_status):
            lab.setText("—" if not reason else f"cleared: {reason}")
        self.recordsChanged.emit({})

    def restore(self, srec: Optional[dict]):
        """Structure section of a reopened project (``project.read_solve_cell_structure``)."""
        self._records = {k: {"meta": v.get("meta") or {}, "tables": v.get("tables") or {}}
                         for k, v in (srec or {}).items() if k in STEPS and v}
        self._live, self._unsaved, self._inputs = {}, set(), None
        ms = None
        for step in STEPS:
            r = self._records.get(step)
            if r and (r["meta"].get("gui_state") is not None):
                ms = r["meta"]["gui_state"]
            elif r and ms is None and r["meta"].get("model"):
                ms = _model_to_state(r["meta"]["model"], r["meta"].get("cell_mode"))   # headless runs
        self.set_model_state(ms)
        self._recover_status.setText(self._status_text("recover"))
        self._integrate_status.setText(self._status_text("integrate"))
        self._refine_status.setText(self._status_text("refine"))
        self.recordsChanged.emit(self.records())

    def _status_text(self, step: str) -> str:
        r = self._records.get(step)
        if not r:
            return "—"
        m = r["meta"]
        if step == "recover":
            s = m.get("summary") or {}
            bs = s.get("by_status") or {}
            return (f"{s.get('n_predicted', 0)} predicted: {bs.get('found', 0)} found by ingest, "
                    f"{bs.get('recovered', 0)} recovered from raw frames, {bs.get('weak', 0) + bs.get('absent', 0)} "
                    f"weak/absent ({s.get('seconds', '—')} s)")
        if step == "integrate":
            p = m.get("chosen_plane")
            bp = (m.get("by_plane") or {}).get(str(p)) or {}
            return (f"{bp.get('n_obs', 0)} observations, {len(bp.get('tables') or {})} merged tables, "
                    f"R_int {_fmt(bp.get('r_int'), 3)}, polarisation plane {_fmt(p)}° ({m.get('seconds', '—')} s)")
        mm = m.get("main") or {}
        v = m.get("verdict") or []
        return (f"R1 {_fmt(100 * mm.get('R1', float('nan')), 3)} %, GooF {_fmt(mm.get('goof'), 3)} — "
                + ("passed every check" if v == ["passed every gate"] else "; ".join(v)))

    # ── inputs ──
    def _build_inputs(self):
        from midas_gui.solve_cell import structure as ST
        rec = self._session()
        if rec is None or not (rec.get("index") or {}).get("meta", {}).get("domains"):
            raise ValueError("Index at least one domain first (steps 3–5).")
        doms = rec["index"]["meta"]["domains"]
        if self._model_src.currentIndex() == 1:
            if not self._cif.text().strip():
                raise ValueError("Choose a CIF file, or switch the model to 'Space group + atoms'.")
            spec = {"cif": self._cif.text().strip()}
        else:
            cells = [d["result"].get("conventional_cell") for d in doms if d["result"].get("conventional_cell")]
            if not cells:
                raise ValueError("No domain has a conventional cell yet: refine first (step 4).")
            atoms = parse_atoms(self._atoms.toPlainText())
            for a in atoms:
                a.setdefault("B", 0.4)
            spec = {"space_group": int(self._sg.value()), "atoms": atoms,
                    "cell": list(np.mean(np.asarray(cells, float), axis=0))}
        crystal = ST.load_model(spec)
        cell = "refined" if self._cell_src.currentIndex() == 0 else "model"
        inputs = ST.inputs_from_record(rec, crystal, cell=cell)
        return inputs

    def _start(self, stage: str, cfg: dict, btn, label: str, done):
        self._set_busy(True)
        self.update_enabled(False)
        btn.setEnabled(False)
        self._log("─" * 40 + f"\nRunning {label}…")
        w = self._worker_cls(stage, cfg, parent=self._pw)
        w.log_line.connect(self._log)
        w.finished.connect(done)
        w.failed.connect(lambda msg: self._failed(stage, label, msg))
        self._worker = w
        w.start()

    def _failed(self, stage: str, label: str, msg: str):
        self._set_busy(False)
        self._worker = None
        self._warn(f"Solve Cell: {label} failed", msg)
        self._finish(stage, ok=False, error=msg)
        self.update_enabled(True)

    def _done_common(self, step: str, result: dict):
        from midas_gui.solve_cell import structure as ST
        self._set_busy(False)
        self._worker = None
        self._live[step] = result
        for later in STEPS[STEPS.index(step) + 1:]:
            self._records.pop(later, None); self._live.pop(later, None); self._unsaved.discard(later)
        self._records[step] = ST.stage_record(step, result, extra_meta={"gui_state": self.model_state()})
        self._unsaved.add(step)
        self.flush()
        self.recordsChanged.emit(self.records())
        self.update_enabled(True)

    # ── step 6 ──
    def _run_recover(self):
        if self.busy():
            return
        from midas_gui.solve_cell.recover import RecoverConfig
        try:
            self._inputs = self._build_inputs()
        except Exception as exc:
            self._warn("Recover missed spots", str(exc)); return
        cfg = RecoverConfig(search_px=int(self._r_px.value()), search_frames=int(self._r_fr.value()),
                            false_alarm=float(self._r_fa.value()) / 100.0,
                            sigma_threshold=float(self._r_sig.value()))
        self._start("structure_recover", {"inputs": self._inputs, "config": cfg}, self._recover_btn,
                    "recover missed spots", self._on_recover_done)

    def _on_recover_done(self, result: dict):
        self._done_common("recover", result)
        self._recover_status.setText(self._status_text("recover"))
        self._integrate_status.setText("—"); self._refine_status.setText("—")
        self._log("Recover complete: " + self._status_text("recover"))
        self._finish("structure_recover", ok=True, note=self._status_text("recover"))

    # ── step 7 ──
    def _recover_for_integrate(self):
        from midas_gui.solve_cell import structure as ST
        if not self._use_recovered.isChecked():
            return None
        if "recover" in self._live:
            return self._live["recover"]
        return ST.recover_from_record(self._records) if "recover" in self._records else None

    def _run_integrate(self):
        if self.busy():
            return
        from midas_gui.solve_cell import structure as ST
        try:
            self._inputs = self._build_inputs()     # cheap; picks up model / domain edits
        except Exception as exc:
            self._warn("Integrate & merge", str(exc)); return
        rr = self._recover_for_integrate()
        if self._use_recovered.isChecked() and rr is None:
            self._log("Integrate: no step-6 result, so no recovered spots are included (run Recover first to add them).")
        pol = ["auto", 90.0, 0.0][self._pol.currentIndex()]
        scale = ["smooth", "group", None][self._scale.currentIndex()]
        cfg = ST.IntegrateConfig(targets=["observed", "predicted"][self._targets.currentIndex()],
                                 include_recovered=self._use_recovered.isChecked(), pol_plane=pol, scale=scale)
        self._start("structure_integrate", {"inputs": self._inputs, "recover_result": rr, "config": cfg},
                    self._integrate_btn, "integrate & merge", self._on_integrate_done)

    def _on_integrate_done(self, result: dict):
        self._done_common("integrate", result)
        self._integrate_status.setText(self._status_text("integrate"))
        self._refine_status.setText("—")
        self._log("Integrate complete: " + self._status_text("integrate"))
        self._finish("structure_integrate", ok=True, note=self._status_text("integrate"))

    # ── step 8 ──
    def _run_refine(self):
        if self.busy():
            return
        from midas_gui.solve_cell import structure as ST
        try:
            self._inputs = self._build_inputs()     # cheap; picks up model / domain edits
        except Exception as exc:
            self._warn("Refine structure", str(exc)); return
        tables = (ST.chosen_tables(self._live["integrate"]) if "integrate" in self._live
                  else ST.tables_from_record(self._records))
        if not tables:
            self._warn("Refine structure", "No merged reflections: run step 7 first."); return
        out = float(self._outlier.value())
        cfg = ST.RefineConfig(refine_adp=self._adp.isChecked(), joint_domains=self._joint.isChecked(),
                              n_starts=int(self._starts.value()), n_null=int(self._nulls.value()),
                              outlier_sigma=out if out > 0 else None)
        self._start("structure_refine", {"crystal": self._inputs.crystal, "tables": tables, "config": cfg},
                    self._refine_btn, "structure refinement", self._on_refine_done)

    def _on_refine_done(self, result: dict):
        self._done_common("refine", result)
        self._refine_status.setText(self._status_text("refine"))
        self._log("Structure refinement complete: " + self._status_text("refine"))
        self._finish("structure_refine", ok=True, note=self._status_text("refine"))

    # ── output ──
    def flush(self, *, rewrite_all: bool = False):
        """Write unsaved steps (all of them when the record was rewritten) to the open project."""
        path = self._project_path()
        if not path:
            return
        if rewrite_all:
            self._unsaved = set(self._records)
        if not self._unsaved:
            return
        from midas_gui import project
        # each write drops the later steps, so write from the first unsaved one onward, in order
        first = min(STEPS.index(s) for s in self._unsaved)
        try:
            for step in STEPS[first:]:
                r = self._records.get(step)
                if r:
                    project.write_solve_cell_structure(path, step, meta=r["meta"], tables=r["tables"])
        except Exception as exc:
            self._log(f"Could not write the Solve Cell structure steps to the project: {exc}")
            return
        self._unsaved.clear()

    def _export(self):
        from midas_gui.solve_cell import structure as ST
        d = QtWidgets.QFileDialog.getExistingDirectory(self._pw, "Export structure results to folder")
        if not d:
            return
        try:
            paths = ST.export_records(d, self._records)
        except Exception as exc:
            self._warn("Export results", str(exc)); return
        self._log(f"Exported {len(paths)} files to {d}: " + ", ".join(sorted(paths)))
