"""Tab — Solve Cell (work in progress, Phase 1).

Single detector panel, geometry supplied directly (no geometry-resolution
tiers): raw frames -> ingest -> diamond filter -> blind ab-initio index ->
free refine. See documentation/solve_cell_handoff.md for the full
specification this is Phase 1 of, and midas_gui/solve_cell/pipeline.py for
the actual computation -- this tab only builds cfg dicts, runs them on a
SolveCellWorker (one worker per stage, sequential), and renders the
JSON/CSV it gets back.

Panels: the left column is a QTabWidget of ``PanelCard``s, one per detector
panel -- each with its own calibration (loaded from a Calibrate-tab-written
file; Phase 1 takes geometry only from a loaded file, never typed in -- see
DECISIONS 2026-10-04), Data/Dark/Bright/Background/Mask (``DataLoaderPanel``),
and frame<->omega mapping. A single panel works exactly as before. When more
than one panel is configured (has its own calibration + data loaded), "Run
Ingest" pools them: each panel is ingested independently against its own
geometry (handoff §5.2), then every panel's own g-vectors are concatenated
into one combined set for Diamond Filter/Ab-initio/Refine downstream --
``solve_pipeline._stage_ingest_pooled`` does the actual work, see its
docstring for why plain concatenation is correct here. Diamond filter/
ab-initio/refine/index-remaining-spots themselves are unchanged and already
panel-agnostic -- they only ever see the combined spot table, however many
panels produced it. The rest of handoff §10 Phase 2 (geometry-resolution
tiers, self-cal) is still open future work.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd
import pyqtgraph as pg
from PyQt5 import QtCore, QtWidgets

import matplotlib
from matplotlib.colors import Normalize

from midas_gui.helpers import (
    _fspin, _twocol, _NoScrollSpinBox, widgets_to_dict, apply_dict_to_widgets,
    is_h5, list_h5_1d_datasets, detect_omega_frame_range,
)
from midas_gui.widgets import DataLoaderPanel, ImageViewer, LogPanel
from midas_gui.pyvista_views import (
    PyVistaScatter3DView, SIZE_MODE_EQUAL, SIZE_MODE_INTENSITY,
)
from midas_gui.workers import SolveCellWorker
from midas_gui.panel_toggle import install_panel_toggles
from midas_gui.dialogs import show_error
from midas_gui.solve_cell import pipeline as solve_pipeline
from midas_gui.solve_cell import geometry_adapter as geom_adapter
from midas_gui.solve_cell import viz_products
from midas_gui.solve_cell_diagnostics import DiagnosticsView
from midas_gui.solve_cell_volume import ReciprocalVolumeView, VolumeBuildWorker
from midas_gui.solve_cell_inspector import SpotInspector
from midas_gui.solve_cell_contamination import ContaminationView
from midas_gui.solve_cell_material_panel import MaterialFilterPanel
from midas_gui.solve_cell import material_filter
from midas_gui.solve_cell_compare import DomainCompareView
from midas_gui.solve_cell_cell_view import UnitCellView
from midas_gui.solve_cell_structure_view import StructureStages, StructureView
from midas_gui.solve_cell import domain_compare
from midas_gui.solve_cell import reciprocal_volume
from midas_gui import project
from midas_gui import style as S


def _tight2(lbl1, w1, lbl2, w2):
    """_twocol with a narrower (8 px) gap between the pairs, for the compact
    middle controls column."""
    h = _twocol(lbl1, w1, lbl2, w2)
    for i in range(h.count()):
        it = h.itemAt(i)
        if it.spacerItem() is not None and it.spacerItem().sizeHint().width() == 20:
            h.removeItem(it); h.insertSpacing(i, 6); break
    return h


def _left(w: QtWidgets.QWidget) -> QtWidgets.QHBoxLayout:
    """Row layout that keeps a width-capped widget flush left instead of
    letting a QFormLayout spanning row centre or stretch it."""
    h = QtWidgets.QHBoxLayout()
    h.setContentsMargins(0, 0, 0, 0)
    h.addWidget(w); h.addStretch(1)
    return h


def _calibration_differs(geom: Optional[dict], crec: Optional[dict], as_run: Optional[dict]) -> bool:
    """True when a panel's loaded geometry is not the calibration a stored analysis
    used (recorded geometry, plus the as-run tx / Wedge when the record has them)."""
    ref = dict((crec or {}).get("geometry") or {})
    if not ref or not geom:
        return False
    for k in ("tx", "wedge_deg"):
        if as_run and as_run.get(k) is not None:
            ref[k] = float(as_run[k])
    for k, v in ref.items():
        g = geom.get(k, 0.0 if k in ("tx", "wedge_deg") else None)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            if g is None or not np.isclose(float(g), float(v), rtol=1e-9, atol=1e-9):
                return True
        elif v != g:
            return True
    return False


# Detector-view preview arrays stored per panel in the project record.
_PREVIEW_ARRAYS = ("mask", "background_subtracted", "background_subtracted_max_projection")


class _VerticalTag(QtWidgets.QLabel):
    """Text rotated to read bottom-to-top, for the ribbon's "Panels" tag."""

    def sizeHint(self):
        fm = self.fontMetrics()
        return QtCore.QSize(fm.height() + 4, fm.horizontalAdvance(self.text()) + 8)

    def minimumSizeHint(self):
        return self.sizeHint()

    def paintEvent(self, _event):
        from PyQt5 import QtGui
        p = QtGui.QPainter(self)
        p.setPen(QtGui.QColor(S.MUTED))
        p.translate(0, self.height())
        p.rotate(-90)
        p.drawText(QtCore.QRect(0, 0, self.height(), self.width()), QtCore.Qt.AlignCenter, self.text())


class PanelRibbon(QtWidgets.QFrame):
    """Slim vertical ribbon at the window's left edge: a "Panels" tag over
    one numbered button per detector panel (1, 2, 3, …) and a "+" button.
    Right-click a number to remove that panel."""

    panelSelected = QtCore.pyqtSignal(int)    # zero-based index
    addRequested = QtCore.pyqtSignal()
    removeRequested = QtCore.pyqtSignal(int)  # zero-based index

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedWidth(34)
        self.setObjectName("panelRibbon")
        self.setStyleSheet(
            f"#panelRibbon {{ border-right: 1px solid {S.MUTED}; }}"
            "#panelRibbon QToolButton { min-width:24px; max-width:24px; min-height:24px; "
            "max-height:24px; border:1px solid transparent; border-radius:3px }"
            f"#panelRibbon QToolButton:checked {{ background:{S.ACCENT}; color:white }}")
        v = QtWidgets.QVBoxLayout(self)
        v.setContentsMargins(3, 6, 3, 6); v.setSpacing(4)
        tag = _VerticalTag("Panels")
        tag.setAlignment(QtCore.Qt.AlignHCenter)
        v.addWidget(tag, alignment=QtCore.Qt.AlignHCenter)
        self._btn_box = QtWidgets.QVBoxLayout(); self._btn_box.setSpacing(4)
        v.addLayout(self._btn_box)
        add = QtWidgets.QToolButton(); add.setText("+")
        add.setToolTip("Add another detector panel")
        add.clicked.connect(self.addRequested)
        v.addWidget(add, alignment=QtCore.Qt.AlignHCenter)
        v.addStretch(1)
        self._buttons: list = []
        self._group = QtWidgets.QButtonGroup(self)
        self._group.setExclusive(True)

    def set_count(self, n: int):
        while len(self._buttons) > n:
            b = self._buttons.pop()
            self._group.removeButton(b)
            self._btn_box.removeWidget(b)
            b.deleteLater()
        while len(self._buttons) < n:
            i = len(self._buttons)
            b = QtWidgets.QToolButton()
            b.setText(str(i + 1)); b.setCheckable(True)
            b.setToolTip(f"Panel {i + 1} (right-click to remove)")
            b.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
            b.clicked.connect(lambda _c=False, k=i: self.panelSelected.emit(k))
            b.customContextMenuRequested.connect(lambda _pos, k=i, btn=b: self._menu(k, btn))
            self._group.addButton(b)
            self._btn_box.addWidget(b, alignment=QtCore.Qt.AlignHCenter)
            self._buttons.append(b)

    def set_current(self, index: int):
        if 0 <= index < len(self._buttons):
            self._buttons[index].setChecked(True)

    def _menu(self, index: int, btn):
        m = QtWidgets.QMenu(self)
        act = m.addAction(f"Remove panel {index + 1}")
        if m.exec_(btn.mapToGlobal(btn.rect().bottomLeft())) is act:
            self.removeRequested.emit(index)


class PanelCard(QtWidgets.QWidget):
    """One detector panel's calibration + data + frame/omega mapping.

    ``geometry_cfg()`` returns the dict ``solve_pipeline._stage_ingest``
    expects under its ``geometry`` key; ``corrections_cfg()``/``mask_cfg()``
    pull straight from the embedded ``DataLoaderPanel``. The panel's number
    *is* its id (output folder ``panel_NN/``, ``panel_id`` column in the spot
    table); the owning tab keeps the numbers a gap-free 1, 2, 3, … sequence
    via :meth:`set_panel_id`.
    """

    # Emitted with this panel's number when its loaded-calibration link is clicked.
    calibrationClicked = QtCore.pyqtSignal(int)

    # "last frame idx" when the omega step is 0 -- no span can be derived, so
    # the range runs through the end of the stack (ingest clamps it).
    _LAST_IDX_OPEN = 1_000_000

    def __init__(self, panel_id: int, parent=None):
        super().__init__(parent)
        self.loader = DataLoaderPanel(mode="stack", hide_frame_field=True, compact_info=True)
        self.loader.setMinimumWidth(200)
        self._geometry: Optional[dict] = None
        self._calib_path: Optional[str] = None
        self._calib_info: Optional[dict] = None
        self._ome_field = ""
        self._panel_id = int(panel_id)
        # Set by SolveCellTab.set_agent_mode (control API): guard dialogs
        # become recorded errors instead of a modal nobody can click.
        self._agent_mode = False
        self._last_agent_error: Optional[str] = None
        self._build_ui()

    def _warn_or_record(self, title: str, text: str, *, critical: bool = False) -> None:
        if self._agent_mode:
            self._last_agent_error = f"{title}: {text}"
        elif critical:
            QtWidgets.QMessageBox.critical(self, title, text)
        else:
            QtWidgets.QMessageBox.warning(self, title, text)

    def _build_ui(self):
        lv = QtWidgets.QVBoxLayout(self)
        lv.setContentsMargins(0, 4, 0, 0); lv.setSpacing(6)

        grp_calib = QtWidgets.QGroupBox("Calibration")
        cv = QtWidgets.QVBoxLayout(grp_calib)
        self._load_calib_btn = QtWidgets.QPushButton("Load calibration…")
        self._load_calib_btn.setToolTip(
            "Load Lsd/BC/tilts/wavelength/pixel size/detector size from a "
            "calibration file written by the Calibrate tab (.json/.txt/.poni). "
            "Required before Ingest can run for this panel -- Phase 1 takes "
            "geometry only from a loaded calibration file, never typed in.")
        self._load_calib_btn.clicked.connect(self._load_calib_file)
        cv.addWidget(self._load_calib_btn)
        self._calib_link = QtWidgets.QPushButton("No calibration loaded")
        self._calib_link.setFlat(True)
        self._calib_link.setEnabled(False)
        self._calib_link.setCursor(QtCore.Qt.PointingHandCursor)
        self._calib_link.setStyleSheet(
            f"QPushButton {{ text-align:left; border:none; padding:0; color:{S.MUTED}; font-size:11px }}"
            f"QPushButton:enabled {{ color:{S.ACCENT}; text-decoration:underline }}")
        self._calib_link.clicked.connect(lambda: self.calibrationClicked.emit(self._panel_id))
        cv.addWidget(self._calib_link)
        lv.addWidget(grp_calib)

        lv.addWidget(self.loader)
        lv.addStretch(1)      # frame <-> omega stays pinned to the bottom

        grp_ome = QtWidgets.QGroupBox("Frame ↔ omega")
        of = QtWidgets.QFormLayout(grp_ome); of.setSpacing(4)
        # Slightly smaller type keeps the rows inside the narrow left column.
        f = grp_ome.font(); f.setPointSizeF(f.pointSizeF() * 0.9); grp_ome.setFont(f)
        self._ome_start = _fspin(-7200.0, 7200.0, 3, 0.0)
        self._ome_start.setToolTip(
            "Omega (degrees) at 'first frame idx'. Every other kept frame's "
            "omega is this value plus (frame − first idx) × omega step.")
        self._ome_end = _fspin(-7200.0, 7200.0, 3, 0.0)
        self._ome_end.setToolTip(
            "Omega (degrees) at the last frame of the scan, as run. Together "
            "with start omega and omega step it fixes the last frame idx.")
        self._ome_step = _fspin(-10.0, 10.0, 6, 0.0)
        self._ome_step.setToolTip(
            "Degrees of rotation per frame, used to extend omega away from "
            "the first frame in both directions. Default: 0.0°.")
        self._ome_first_idx = _NoScrollSpinBox(); self._ome_first_idx.setRange(0, 1_000_000)
        self._ome_first_idx.setToolTip(
            "Loaded-frame index that carries 'start omega'. Frames before it "
            "have no defined omega and are dropped, not extrapolated. "
            "Default: 0 (first loaded frame).")
        self._ome_first_btn = QtWidgets.QPushButton("first frame idx:")
        self._ome_first_btn.setFlat(True)
        self._ome_first_btn.setCursor(QtCore.Qt.PointingHandCursor)
        self._ome_first_btn.setStyleSheet(
            f"QPushButton {{ text-align:left; border:none; padding:0; color:{S.ACCENT}; "
            "text-decoration:underline }")
        self._ome_first_btn.setToolTip(
            "Click to auto-detect the first frame idx from the file's own "
            "per-frame omega values (pick the omega field in the dialog). The "
            "readback is fitted against the detector frame counter, which also "
            "sets omega step (fitted slope) and start omega (fitted value at the "
            "first frame).")
        self._ome_first_btn.clicked.connect(self._auto_detect_first_idx)
        self._ome_last_lbl = QtWidgets.QLabel()
        self._ome_last_lbl.setWordWrap(True)
        for w in (self._ome_start, self._ome_end, self._ome_step, self._ome_first_idx):
            w.setFixedWidth(78)
        of.addRow("start omega:", self._ome_start)
        of.addRow("end omega:", self._ome_end)
        of.addRow("omega step:", self._ome_step)
        of.addRow(self._ome_first_btn, self._ome_first_idx)
        of.addRow("last frame idx:", self._ome_last_lbl)
        note = QtWidgets.QLabel(
            "Angles in degrees. omega(frame) = start omega + (frame − first idx) "
            "× step. Frames outside [first, last] are excluded from ingest.")
        note.setWordWrap(True); note.setStyleSheet(f"color:{S.MUTED};font-size:11px")
        of.addRow(note)
        for w in (self._ome_start, self._ome_end, self._ome_step, self._ome_first_idx):
            w.valueChanged.connect(self._update_last_idx)
        self._update_last_idx()

        lv.addWidget(grp_ome)
        self.loader.dataChanged.connect(self._update_last_idx)

    def _last_idx(self) -> int:
        """Last frame idx implied by start/end omega, step and first idx
        (closed span, matching the auto-detect's in-range test)."""
        step = self._ome_step.value()
        first = self._ome_first_idx.value()
        if step == 0.0:
            return self._LAST_IDX_OPEN
        n = int(round((self._ome_end.value() - self._ome_start.value()) / step))
        return first + max(n, 0)

    def omega_span_without_step(self) -> bool:
        return self._ome_step.value() == 0.0 and self._ome_end.value() != self._ome_start.value()

    def _update_last_idx(self, *_args):
        step = self._ome_step.value()
        n_loaded = self.loader.n_frames()
        if step == 0.0:
            text = "end of stack (set omega step)"
        else:
            span = (self._ome_end.value() - self._ome_start.value()) / step
            last = self._last_idx()
            text = str(last)
            if span < -0.5:
                text += "  ⚠ end omega is before start omega for this step sign"
            elif n_loaded and last > n_loaded - 1:
                text += f"  (stack ends at {n_loaded - 1})"
        self._ome_last_lbl.setText(text)

    def _omega_fields(self) -> list:
        path = self.loader.data_path()
        if path and is_h5(path) and Path(path).exists():
            try:
                return [name for name, _n in list_h5_1d_datasets(path)]
            except Exception:
                pass
        return []

    def _auto_detect_first_idx(self):
        path = self.loader.data_path()
        if not path or not is_h5(path):
            self._warn_or_record("Solve Cell", "Load an HDF5 data file for this panel first.")
            return
        dlg = QtWidgets.QDialog(self)
        dlg.setWindowTitle("Auto-detect first frame idx")
        dv = QtWidgets.QVBoxLayout(dlg)
        form = QtWidgets.QFormLayout()
        combo = QtWidgets.QComboBox(); combo.setEditable(True)
        combo.setToolTip(
            "HDF5 field holding one omega value per raw frame, e.g. "
            "entry/instrument/sample_stage/omega. Omega-looking names are listed first.")
        combo.addItems(self._omega_fields())
        if self._ome_field:
            i = combo.findText(self._ome_field)
            if i >= 0:
                combo.setCurrentIndex(i)
            else:
                combo.setEditText(self._ome_field)
        form.addRow("omega field:", combo)
        dv.addLayout(form)
        info = QtWidgets.QLabel(
            "Sets first frame idx to the first loaded frame whose omega lies "
            "between start omega and end omega.")
        info.setWordWrap(True); info.setStyleSheet(f"color:{S.MUTED};font-size:11px")
        dv.addWidget(info)
        bb = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel)
        bb.accepted.connect(dlg.accept); bb.rejected.connect(dlg.reject)
        dv.addWidget(bb)
        if dlg.exec_() != QtWidgets.QDialog.Accepted:
            return
        self._ome_field = combo.currentText().strip()
        self.detect_first_idx(self._ome_field)

    def detect_first_idx(self, field: str) -> bool:
        """Fill 'first frame idx' from *field*'s per-frame omega values."""
        path = self.loader.data_path()
        if not path or not is_h5(path):
            self._warn_or_record("Solve Cell", "Load an HDF5 data file for this panel first.")
            return False
        if not field:
            self._warn_or_record("Solve Cell", "Pick an omega field first.")
            return False
        start, end = self._ome_start.value(), self._ome_end.value()
        try:
            first_idx, _last, _deg = detect_omega_frame_range(path, field, start, end)
        except Exception as e:
            self._warn_or_record("Detect failed", str(e), critical=True); return False
        # Fit the readback against the detector frame counter (omega_map): the step is the fitted
        # slope (not the readback refresh jump) and start omega the fitted value at the first frame.
        try:
            from midas_gui.solve_cell import omega_map
            arr = omega_map.read_scan_arrays(path, field)
            cnt = arr["counter"] if (arr["counter"] is not None
                                     and arr["counter"].size == arr["readback"].size) else None
            m = omega_map.omega_mapping(arr["readback"], cnt, start=start, end=end)
            first_idx = m["first_idx"]
            self._ome_step.setValue(round(m["step"], 6))
            self._ome_start.setValue(round(m["ref_deg"], 3))
            self._ome_fit = {k: m[k] for k in ("step", "ref_deg", "first_idx", "last_idx", "counter")}
        except Exception:
            self._ome_fit = None       # too few in-range frames to fit: plain in-range detection
        self._ome_field = field
        self._ome_first_idx.setValue(first_idx)
        return True

    def set_panel_id(self, panel_id: int):
        self._panel_id = int(panel_id)

    def _load_calib_file(self):
        from midas_gui.constants import DEFAULT_CALIB_FILE
        start = DEFAULT_CALIB_FILE if Path(DEFAULT_CALIB_FILE).exists() else ""
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "Load calibration file", start,
            "Calibration (*.json *.txt *.poni);;All files (*)")
        if not path:
            return
        self._load_calib_from_path(path)

    def _load_calib_from_path(self, path: str) -> bool:
        """Shared by the file-dialog handler above and :meth:`set_state`'s
        project restore -- both end up loading a calibration file the same
        way. Returns True on success (and remembers *path* so a project save
        can reload it later)."""
        from midas_gui.helpers import geometry_fields_from_file
        try:
            g = geometry_fields_from_file(path)
        except Exception as e:
            self._warn_or_record("Load failed", str(e), critical=True); return False

        nry = int(g["NrPixelsY"]) if g.get("NrPixelsY") else None
        nrz = int(g["NrPixelsZ"]) if g.get("NrPixelsZ") else None
        self._geometry = {
            "Lsd": float(g["Lsd"]), "BC_y": float(g["BC_y"]), "BC_z": float(g["BC_z"]),
            "ty": float(g.get("ty") or 0.0), "tz": float(g.get("tz") or 0.0),
            "wavelength_A": float(g["wavelength_A"]), "px_um": float(g["pxY"]),
            "nrpixels_y": nry, "nrpixels_z": nrz,
            # The calibration's BC/tilts live in the frame AFTER these codes;
            # ingest must carry them (pipeline.check_im_trans).
            "im_trans": [int(c) for c in g.get("im_trans") or []],
            "im_trans_in_file": bool(g.get("im_trans_in_file", False)),
        }
        self._calib_path = path
        # The file as loaded travels with every analysis record (calibration_record),
        # so a project still has it when the file later moves, changes or disappears.
        self._calib_text = None
        try:
            p = Path(path)
            if p.is_file() and p.stat().st_size <= self._CALIB_TEXT_MAX_BYTES:
                self._calib_text = p.read_text(errors="replace")
        except OSError:
            pass

        tx = float(g.get("tx") or 0.0)
        self._calib_info = {
            "file": Path(path).name, "source": "file", "tx": tx,
            "notes": ([] if self._geometry["im_trans"] or self._geometry["im_trans_in_file"]
                      else ["File does not declare im_trans -- assuming none."])
                     + ([f"File's tx={tx:.3f}° is not used by the Phase 1 pipeline (fixed at 0)."]
                        if tx != 0.0 else []),
        }
        self._show_calib_link()
        return True

    def _show_calib_link(self):
        info = self._calib_info or {}
        self._calib_link.setText(info.get("file") or "calibration")
        self._calib_link.setToolTip("Click to show this calibration's parameters.")
        self._calib_link.setEnabled(True)

    def calibration_summary(self) -> Optional[list]:
        """``(label, value)`` rows describing the loaded calibration, for the
        parameters popup; None when nothing is loaded."""
        g = self._geometry
        if g is None:
            return None
        info = self._calib_info or {}
        rows = [
            ("file", info.get("file") or "—"),
            ("source", "calibration file" if info.get("source", "file") == "file"
             else "project's embedded copy"),
            ("wavelength (Å)", f"{g['wavelength_A']:.5f}"),
            ("pixel size (µm)", f"{g['px_um']:.3f}"),
            ("Lsd (µm)", f"{g['Lsd']:.2f}"),
            ("BC y (px)", f"{g['BC_y']:.3f}"),
            ("BC z (px)", f"{g['BC_z']:.3f}"),
            ("ty (°)", f"{g.get('ty', 0.0):.4f}"),
            ("tz (°)", f"{g.get('tz', 0.0):.4f}"),
        ]
        if "tx" in g:
            rows.append(("tx (°, applied)", f"{float(g['tx'] or 0.0):.4f}"))
        elif info.get("tx"):
            rows.append(("tx (°, file only)", f"{info['tx']:.4f}"))
        if "wedge_deg" in g:
            rows.append(("Wedge (°, applied)", f"{float(g['wedge_deg'] or 0.0):.4f}"))
        ny, nz = g.get("nrpixels_y"), g.get("nrpixels_z")
        rows.append(("detector (px)", f"{ny} × {nz}" if ny and nz else "—"))
        rows.append(("im_trans", str(g["im_trans"]) if g.get("im_trans") else "none"))
        for n in info.get("notes", []):
            rows.append(("note", n))
        return rows

    def panel_id(self) -> int:
        return self._panel_id

    def has_calibration(self) -> bool:
        return self._geometry is not None

    def geometry_cfg(self) -> dict:
        if self._geometry is None:
            raise RuntimeError("No calibration file loaded for this panel.")
        cfg = dict(self._geometry)
        cfg.update({
            "omega_ref_frame_idx": self._ome_first_idx.value(),
            "omega_ref_deg": self._ome_start.value(),
            "omega_last_frame_idx": self._last_idx(),
            "omega_step_deg": self._ome_step.value(),
        })
        return cfg

    def corrections_cfg(self) -> dict:
        return {
            "dark": self.loader.dark(), "bright": self.loader.bright(),
            "bright_mode": self.loader.bright_mode(), "background": self.loader.background(),
        }

    # ── calibration record (project analysis provenance) ────────────

    _CALIB_TEXT_MAX_BYTES = 1_000_000

    def calibration_record(self) -> dict:
        """Everything needed to rerun this panel's geometry without the
        original calibration file: its path (hashed by the project writer),
        the parsed geometry, and the file's own text when still readable."""
        rec = {"path": self._calib_path, "geometry": dict(self._geometry) if self._geometry else None}
        text = getattr(self, "_calib_text", None)
        if text is not None:                 # the file as loaded (or as embedded in a restored project)
            rec["file_name"] = Path(self._calib_path).name if self._calib_path else \
                (self._calib_info or {}).get("file")
            rec["file_text"] = text
        return rec

    def restore_calibration_record(self, rec: dict, as_run: Optional[dict] = None,
                                   note: Optional[str] = None) -> bool:
        """Adopt a recorded calibration (the analysis's embedded copy: parsed
        geometry + the file's text), e.g. a project opened on another machine or
        a calibration file changed since the analysis ran. ``as_run`` is the
        recorded ``geometry_cfg`` (its tx / Wedge are kept). Returns False if the
        record carries no geometry."""
        geom = (rec or {}).get("geometry")
        if not geom:
            return False
        self._geometry = dict(geom)
        # as-run instrument corrections (tx, Wedge) recorded with the analysis's geometry
        for k in ("tx", "wedge_deg"):
            if as_run and as_run.get(k) is not None:
                self._geometry[k] = float(as_run[k])
        self._calib_path = rec.get("path")
        self._calib_text = rec.get("file_text")
        self._calib_info = {"file": rec.get("file_name") or "embedded calibration",
                            "source": "embedded", "tx": float(self._geometry.get("tx") or 0.0),
                            "notes": [note or "The original file was not found, so this embedded copy is used."]}
        self._show_calib_link()
        return True

    # ── GUI state (project save/restore) ───────────────────────────

    def _state_widgets(self) -> dict:
        return {
            "ome_start": self._ome_start, "ome_end": self._ome_end,
            "ome_step": self._ome_step, "ome_first_idx": self._ome_first_idx,
        }

    def get_state(self) -> dict:
        state = {"fields": widgets_to_dict(self._state_widgets()), "loader": self.loader.get_state()}
        state["fields"]["ome_field"] = self._ome_field
        if self._calib_path:
            state["calib_path"] = self._calib_path
        return state

    def set_state(self, state: dict):
        if not state:
            return
        fields = dict(state.get("fields", {}))
        # Projects saved before the start/end omega layout: "its omega" was
        # the omega at first idx, and the span was given as a last frame idx.
        if "ome_start" not in fields and "ome_first_deg" in fields:
            fields["ome_start"] = fields["ome_first_deg"]
            last = fields.get("ome_last_idx")
            step = fields.get("ome_step") or 0.0
            if last is not None and last < self._LAST_IDX_OPEN and step:
                fields["ome_end"] = (fields["ome_first_deg"]
                                     + (last - fields.get("ome_first_idx", 0)) * step)
        apply_dict_to_widgets(self._state_widgets(), fields)
        self._ome_field = str(fields.get("ome_field") or fields.get("ome_field_combo") or "")
        self._update_last_idx()
        self.loader.set_state(state.get("loader") or {})
        calib_path = state.get("calib_path")
        if calib_path and Path(calib_path).exists():
            self._load_calib_from_path(calib_path)


class SolveCellTab(QtWidgets.QWidget):
    #: (stage, outcome) when a Run action has completely finished -- after the
    #: tab's own result handler ran, and after any chained follow-up (e.g.
    #: "Index remaining spots" free mode = ab-initio then refine). ``stage`` is
    #: one of ingest/diamond/index/refine/index_remaining; ``outcome`` is
    #: ``{"ok": bool, "error": str|None, "note": str}`` (``ok`` is False only
    #: for a failure; a clean negative search result is ok=True with a note).
    stageFinished = QtCore.pyqtSignal(str, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._worker: Optional[SolveCellWorker] = None
        # Control-API support (see control_api.py): in agent mode guard
        # dialogs/confirmations/error boxes are recorded, not shown.
        self._agent_mode = False
        self._last_agent_error: Optional[str] = None
        self._agent_ack_warnings = False
        self._selected_spot_id = None
        self._spot_rows_by_id = {}
        self._lattice_rows: Optional[list] = None      # pickable lattice-point rows while "lattice points" is on
        self._lattice_key = None
        self._missing_sig = None
        self._missing_rows: list = []
        self._recip_has_data = False
        self._spots_df = None
        self._flagged_df = None
        self._candidate_df = None
        self._ab_initio_raw = None
        self._g_2pi: Optional[np.ndarray] = None
        self._sigma_g_used: Optional[float] = None
        self._panel_dir: Optional[Path] = None
        self._pooled_dir: Optional[Path] = None
        # Multi-domain bookkeeping (round 1's refine result becomes "Domain 1";
        # "Index Remaining Spots" appends further domains from whatever is
        # still unclaimed). _claimed_index is the union, across every domain,
        # of the candidate_df row labels that domain has taken -- a later
        # round's leftover pool is always candidate_df minus this, so no two
        # domains can ever claim the same spot (handoff §5.6 step 2).
        self._domains: list[dict] = []
        self._claimed_index = None
        self._round1_domain_index: Optional[int] = None
        self._leftover_pending_df = None
        self._leftover_g_2pi: Optional[np.ndarray] = None
        self._pending_leftover_ab = None
        self._panels: dict[int, PanelCard] = {}
        self._ingest_preview: Optional[dict] = None
        # Per-panel Detector-view preview (Calculated background/mask), keyed
        # by panel_id -- lets switching the active panel tab after a pooled
        # ingest show THAT panel's own preview rather than whichever panel's
        # ingest happened to run last. _ingest_preview above is kept as a
        # legacy single-value fallback (still settable directly, as existing
        # tests do).
        self._ingest_preview_by_panel: dict[int, dict] = {}
        self._det_view_framed_for = None
        self._det_view_shape = None
        self._ingest_source_panel_id = None
        self._project_ctx = None
        # Project record bookkeeping (see flush_project_record): the as-run
        # description of the last ingest (+ the user masks it ran with), each
        # later stage's parameter snapshot, which record sections still need
        # writing, and which
        # project file the in-memory results were last written to / read from.
        self._sc_ingest_meta: Optional[dict] = None
        self._sc_user_masks: dict = {}
        self._sc_stage_meta: dict = {}
        self._sc_dirty: set = set()
        self._sc_record_path: Optional[str] = None
        # Cached visualization products (viz_products.*), keyed by product
        # name; ``_viz_unsaved`` are those computed since the project last
        # stored them. Derived from ingest+index, so a new ingest drops them.
        self._viz_products: dict = {}
        self._viz_unsaved: set = set()
        self._vol_worker: Optional[VolumeBuildWorker] = None
        self._build_ui()
        self._refresh_detector_preview()

    # ── agent (control API) support ─────────────────────────────────

    def set_agent_mode(self, on: bool) -> None:
        """Enable/disable the blocking-dialog bypass used when a control API
        drives this tab (also applied to every panel card)."""
        self._agent_mode = bool(on)
        for card in self._panels.values():
            card._agent_mode = self._agent_mode

    def _warn_or_record(self, title: str, text: str, *, critical: bool = False) -> None:
        if self._agent_mode:
            self._last_agent_error = f"{title}: {text}"
        elif critical:
            QtWidgets.QMessageBox.critical(self, title, text)
        else:
            QtWidgets.QMessageBox.warning(self, title, text)

    def _finish_stage(self, stage: str, *, ok: bool = True, error: Optional[str] = None,
                      note: str = "") -> None:
        self.stageFinished.emit(stage, {"ok": ok, "error": error, "note": note})

    # ── UI ──────────────────────────────────────────────────────────

    def _build_ui(self):
        root = QtWidgets.QHBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6); root.setSpacing(0)
        split = QtWidgets.QSplitter(QtCore.Qt.Horizontal)
        split.setChildrenCollapsible(False); split.setHandleWidth(6)
        # Splitter on top, bottom ribbon (minimised Data / Controls tabs) below.
        body = QtWidgets.QWidget()
        self._body_lay = QtWidgets.QVBoxLayout(body)
        self._body_lay.setContentsMargins(0, 0, 0, 0); self._body_lay.setSpacing(2)
        self._body_lay.addWidget(split, 1)
        root.addWidget(body)

        # ── LEFT EDGE: vertical "Panels" ribbon ──
        self._panel_ribbon = PanelRibbon()
        self._panel_ribbon.panelSelected.connect(self._on_ribbon_selected)
        self._panel_ribbon.addRequested.connect(lambda: self._add_panel())
        self._panel_ribbon.removeRequested.connect(self._close_panel_tab)
        root.insertWidget(0, self._panel_ribbon)

        # ── LEFT: project folder + the selected panel's card ──
        left_scroll = QtWidgets.QScrollArea()
        left_scroll.setWidgetResizable(True); left_scroll.setMinimumWidth(208)
        left = QtWidgets.QWidget(); lv = QtWidgets.QVBoxLayout(left); lv.setSpacing(6)
        lv.setContentsMargins(4, 4, 4, 4)
        left_scroll.setWidget(left)

        grp_proj = QtWidgets.QGroupBox("Project folder")
        pf = QtWidgets.QHBoxLayout(grp_proj)
        self._proj_ed = QtWidgets.QLineEdit()
        self._proj_ed.setPlaceholderText("Where panel_NN/ and pooled/ outputs are written (optional)")
        self._proj_ed.setToolTip(
            "Folder where each panel's panel_NN/ outputs and (if pooled) the "
            "pooled/ combined outputs are written as stages run. Optional -- "
            "default is blank, meaning results stay in memory only and "
            "nothing is written to disk.")
        self._proj_ed.textChanged.connect(self._proj_ed.setToolTip)
        pf.addWidget(self._proj_ed, stretch=1)
        proj_btn = QtWidgets.QPushButton("Browse…")
        proj_btn.clicked.connect(self._browse_project_dir)
        pf.addWidget(proj_btn)
        lv.addWidget(grp_proj)

        self._panel_tabs = QtWidgets.QStackedWidget()
        self._panel_tabs.currentChanged.connect(self._panel_ribbon.set_current)
        self._add_panel()
        lv.addWidget(self._panel_tabs, stretch=1)
        split.addWidget(left_scroll)

        # ── MIDDLE: stage parameters + run buttons ──
        mid_scroll = QtWidgets.QScrollArea()
        mid_scroll.setWidgetResizable(True); mid_scroll.setMinimumWidth(345)
        mid = QtWidgets.QWidget(); mv = QtWidgets.QVBoxLayout(mid); mv.setSpacing(6)
        mid_scroll.setWidget(mid)

        grp_ing = QtWidgets.QGroupBox("1. Ingest")
        iv = QtWidgets.QFormLayout(grp_ing); iv.setSpacing(4)
        # The tuning parameters live in a dialog opened by "Parameters…" (the
        # widgets persist while it is closed, so get_state/_panel_ingest_cfg
        # read them as before); only Run + Nr. of CPUs stay on the panel.
        self._ingest_params_dlg = QtWidgets.QDialog(self)
        self._ingest_params_dlg.setWindowTitle("Ingest parameters")
        pv = QtWidgets.QFormLayout(self._ingest_params_dlg); pv.setSpacing(6)
        self._low_count = _fspin(0.0, 1e6, 2, solve_pipeline.LOW_COUNT_THRESHOLD_DEFAULT)
        self._low_count.setToolTip(
            "midas_defect's own default (20) can mask 80-99%+ of a "
            "single-crystal-in-DAC chip with no diffuse baseline -- sweep "
            "this on your own data before trusting the default of 0.")
        self._mask_grow = _NoScrollSpinBox(); self._mask_grow.setRange(0, 50)
        self._mask_grow.setValue(solve_pipeline.MASK_GROW_DEFAULT)
        self._mask_grow.setToolTip(
            "Binary-dilate the finished mask by this many pixels. Pixels "
            "bordering a module gap have anomalous response and, after "
            "background subtraction, produce spurious negative structures -- "
            "growing removes them at negligible cost to real signal. "
            f"Default: {solve_pipeline.MASK_GROW_DEFAULT} px.")
        pv.addRow(_twocol("low_count_threshold:", self._low_count, "mask grow:", self._mask_grow))
        self._blob_thresh = _fspin(0.0, 1e7, 2, solve_pipeline.BLOB_THRESHOLD_DEFAULT)
        self._blob_thresh.setToolTip(
            "Intensity cut above which a background-subtracted voxel counts "
            "as part of a candidate blob. Also used inside the sector-"
            "candidate search's own scoring pass. "
            f"Default: {solve_pipeline.BLOB_THRESHOLD_DEFAULT:g}.")
        self._blob_minvol = _NoScrollSpinBox(); self._blob_minvol.setRange(1, 100000)
        self._blob_minvol.setValue(solve_pipeline.BLOB_MIN_VOL_DEFAULT)
        self._blob_minvol.setToolTip(
            "Minimum connected voxel count (26-connectivity across row/col/"
            "frame) for a blob to survive -- smaller connected components "
            "are dropped as noise. "
            f"Default: {solve_pipeline.BLOB_MIN_VOL_DEFAULT} voxels.")
        pv.addRow(_twocol("blob threshold:", self._blob_thresh, "blob min_vol:", self._blob_minvol))
        self._blob_minframes = _NoScrollSpinBox(); self._blob_minframes.setRange(1, 1000)
        self._blob_minframes.setValue(solve_pipeline.BLOB_MIN_FRAMES_DEFAULT)
        self._blob_minframes.setToolTip(
            "Minimum number of omega frames a detected blob must span to be kept "
            "as a spot (applied after blob detection). Set to 1 to keep peaks "
            "narrower than one omega step. "
            f"Default: {solve_pipeline.BLOB_MIN_FRAMES_DEFAULT} frames.")
        pv.addRow("blob min_frames:", self._blob_minframes)
        self._split_ratio = _fspin(1.0, 100.0, 2, solve_pipeline.SPLIT_RATIO_DEFAULT)
        self._split_ratio.setToolTip(
            "Watershed sensitivity for splitting one connected blob into "
            "multiple sub-peaks: how far a local maximum must rise above its "
            "saddle, as a multiple of the saddle (scale-free, via log-"
            "intensity h-maxima). Values <=1 disable splitting (plain "
            "local-maximum seeding). "
            f"Default: {solve_pipeline.SPLIT_RATIO_DEFAULT:g}.")
        self._gap_bridge_on = QtWidgets.QCheckBox("gap_bridge:")
        self._gap_bridge_on.setChecked(True)
        self._gap_bridge_on.setToolTip(
            "Enable gap bridging. Only needed for tiled detectors with gaps "
            "between sensors; uncheck for a single-sensor detector (passes "
            "gap_bridge=0, i.e. no bridging).")
        self._gap_bridge = _NoScrollSpinBox(); self._gap_bridge.setRange(0, 1000)
        self._gap_bridge.setValue(solve_pipeline.GAP_BRIDGE_DEFAULT)
        self._gap_bridge.setToolTip(
            "Size (pixels) of a binary-closing kernel used to reconnect a "
            "real feature that a detector module gap cut in two. Only "
            "bridges where signal is masked and continuous on both sides -- "
            "nothing is invented in blank regions. <=1 disables bridging. "
            f"Default: {solve_pipeline.GAP_BRIDGE_DEFAULT} px.")
        self._gap_bridge_on.toggled.connect(self._gap_bridge.setEnabled)
        pv.addRow(_twocol("split_ratio:", self._split_ratio, self._gap_bridge_on, self._gap_bridge))
        self._sector_candidates_ed = QtWidgets.QLineEdit(
            ",".join(str(n) for n in solve_pipeline.SECTOR_CANDIDATES_DEFAULT))
        self._sector_candidates_ed.setToolTip(
            "Azimuth-sector counts choose_sectors() grid-searches to pick a "
            "background model -- each candidate is a full per-frame pass "
            "over the whole stack (the dominant cost of Ingest at full "
            "detector resolution). Once a prior run's log line "
            "('choose_sectors: n_sectors=N') tells you what a given "
            "panel/geometry wants, narrow this to just that one value to "
            "skip the other candidates on every later ingest. Blank or "
            "unparseable falls back to the default search. "
            f"Default: {', '.join(str(n) for n in solve_pipeline.SECTOR_CANDIDATES_DEFAULT)}.")
        pv.addRow("sector candidates:", self._sector_candidates_ed)
        _close = QtWidgets.QPushButton("Close")
        _close.clicked.connect(self._ingest_params_dlg.accept)
        pv.addRow(_close)
        self._ingest_params_btn = QtWidgets.QPushButton("Parameters…")
        self._ingest_params_btn.setToolTip(
            "Open the ingest parameters (mask, blob finding, gap bridging, "
            "sector candidates). Defaults are pre-filled.")
        self._ingest_params_btn.clicked.connect(self._ingest_params_dlg.exec_)
        self._ingest_btn = S.primary_btn("Run Ingest")
        self._ingest_btn.clicked.connect(self._run_ingest)
        self._ingest_max_workers = _NoScrollSpinBox()
        self._ingest_max_workers.setRange(1, max(1, os.cpu_count() or 1))
        self._ingest_max_workers.setValue(self._ingest_max_workers.maximum())
        self._ingest_max_workers.setMaximumWidth(56)
        self._ingest_max_workers.setToolTip(
            "Thread-pool width for ingest's sector-search/blob-finding hot "
            "loops (perf_solve_cell's opt-in parallelism). 1 = serial; "
            "default is every CPU detected on this machine. Output is "
            "bit-identical at every value -- "
            "higher only trades CPU for wall-clock time.")
        ingest_row = QtWidgets.QHBoxLayout()
        ingest_row.setSpacing(6)
        ingest_row.setContentsMargins(0, 0, 0, 0)
        self._ingest_btn.setMaximumWidth(100)
        ingest_row.addWidget(self._ingest_btn)
        ingest_row.addWidget(self._ingest_params_btn)
        # Compute back-end for the whole Solve Cell chain (solve_cell/accel.py): CPU thread budget
        # (the CPUs box), parallel panels / worker processes by free RAM, and a GPU where it is
        # measured faster (CUDA: background + orientation search; Apple MPS: orientation search).
        from midas_gui.solve_cell import accel as _accel
        self._compute_device = QtWidgets.QComboBox()
        self._compute_device.addItems(["auto", "cpu", "cuda", "mps"])
        _have = _accel.gpu_available()
        for i, name in enumerate(("cuda", "mps"), start=2):
            if not _have[name]:
                self._compute_device.model().item(i).setEnabled(False)
        self._compute_device.setMaximumWidth(72)
        self._compute_device.setToolTip(
            "Compute device for Solve Cell (ingest, indexing, steps 6-8).\n"
            f"auto = {_accel.resolve_device('auto')} on this machine (CUDA if present, else Apple MPS, else CPU).\n"
            "CUDA runs the background subtraction and the known-cell orientation search on the GPU;\n"
            "MPS runs only the orientation search (it was slower than CPU threads for the background).\n"
            "CPU results are identical to the serial code; GPU results agree to float32 rounding.\n"
            "Panels and steps 6-8 also run several panels at once in worker processes when RAM allows.")
        self._compute_device.currentTextChanged.connect(lambda _t: self._apply_compute())
        self._ingest_max_workers.valueChanged.connect(lambda _v: self._apply_compute())
        ingest_row.addStretch(1)
        ingest_row.addWidget(QtWidgets.QLabel("CPUs:"))
        ingest_row.addWidget(self._ingest_max_workers)
        ingest_row.addWidget(QtWidgets.QLabel("Device:"))
        ingest_row.addWidget(self._compute_device)
        iv.addRow(ingest_row)
        self._apply_compute()
        # Advisory parameter search (solve_cell/tuning.py): characterises the
        # active panel's frames and suggests the Parameters-dialog values;
        # nothing is changed until "Set suggested" is pressed.
        self._tune_result: Optional[dict] = None
        self._tune_dlg: Optional[QtWidgets.QDialog] = None
        self._tune_btn = QtWidgets.QPushButton("Suggest parameters")
        self._tune_btn.setToolTip(
            "Analyse the ACTIVE panel's frames and suggest ingest parameters "
            "(mask, azimuth sectors, blob threshold/min_vol/min_frames) from the "
            "data. Takes a few minutes on a full stack and uses the 'CPUs' value. "
            "Nothing is changed until you press 'Set suggested'.")
        self._tune_btn.clicked.connect(self._run_tune)
        self._tune_apply_btn = QtWidgets.QPushButton("Set suggested")
        self._tune_apply_btn.setEnabled(False)
        self._tune_apply_btn.setToolTip("Run 'Suggest parameters' first.")
        self._tune_apply_btn.clicked.connect(self.apply_suggested_parameters)
        tune_row = QtWidgets.QHBoxLayout()
        tune_row.setSpacing(6); tune_row.setContentsMargins(0, 0, 0, 0)
        tune_row.addWidget(self._tune_btn)
        tune_row.addWidget(self._tune_apply_btn)
        tune_row.addStretch(1)
        iv.addRow(tune_row)
        self._ingest_status = QtWidgets.QLabel("—")
        self._ingest_status.setStyleSheet(f"color:{S.MUTED};font-size:11px")
        self._ingest_status.setWordWrap(True)
        iv.addRow(self._ingest_status)
        mv.addWidget(grp_ing)

        grp_dia = QtWidgets.QGroupBox("2. Material filter")
        dv = QtWidgets.QVBoxLayout(grp_dia); dv.setSpacing(4)
        self._material_panel = MaterialFilterPanel()
        self._material_panel.enabledChanged.connect(self._on_material_filter_toggled)
        dv.addWidget(self._material_panel)
        self._diamond_btn = S.primary_btn("Run Material Filter")
        self._diamond_btn.setEnabled(False)
        self._diamond_btn.clicked.connect(self._run_diamond_filter)
        self._diamond_btn.setMaximumWidth(165)
        dv.addLayout(_left(self._diamond_btn))
        self._diamond_status = QtWidgets.QLabel("—")
        self._diamond_status.setStyleSheet(f"color:{S.MUTED};font-size:11px")
        self._diamond_status.setWordWrap(True)
        dv.addWidget(self._diamond_status)
        mv.addWidget(grp_dia)

        grp_ab = QtWidgets.QGroupBox("3. Index")
        av = QtWidgets.QFormLayout(grp_ab); av.setSpacing(4)
        self._index_method = QtWidgets.QComboBox()
        self._index_method.addItems(["Free (ab-initio)", "Known structure"])
        self._index_method.setToolTip(
            "Free: blind ab-initio indexing (no cell/space-group hint), "
            "followed by a free refinement in step 4. Known structure: "
            "search for an orientation of a lattice cell you supply among "
            "the diamond-filtered candidates -- indexing and refinement "
            "happen together in one run, so step 4 is not needed for this "
            "mode. The declared space group is used only as a post-hoc "
            "systematic-absence sanity check, never to constrain the "
            "search itself. Default: Free (ab-initio).")
        self._index_method.currentIndexChanged.connect(self._on_index_method_changed)
        self._index_method.setMaximumWidth(118)

        self._ab_free_params = QtWidgets.QWidget()
        afp = QtWidgets.QFormLayout(self._ab_free_params)
        afp.setContentsMargins(0, 0, 0, 0); afp.setSpacing(4)
        self._sigma_g = _fspin(1e-5, 1.0, 5, solve_pipeline.SIGMA_G_DEFAULT, "Å⁻¹")
        self._sigma_g.setToolTip(
            f"Estimated 1-sigma uncertainty on each g-vector component (Å⁻¹), "
            f"used to weight ab-initio candidate-vector scoring. Default: "
            f"{solve_pipeline.SIGMA_G_DEFAULT:g} Å⁻¹.")
        self._min_refl = _NoScrollSpinBox(); self._min_refl.setRange(4, 100000)
        self._min_refl.setValue(solve_pipeline.MIN_REFLECTIONS_DEFAULT)
        self._min_refl.setToolTip(
            f"Minimum number of diamond-filtered candidate reflections "
            f"required before ab-initio indexing will even attempt a search. "
            f"Default: {solve_pipeline.MIN_REFLECTIONS_DEFAULT}.")
        self._tol_override = _fspin(0.01, 1.0, 3, solve_pipeline.AB_INITIO_TOL_DEFAULT)
        self._tol_override.setToolTip(
            "Match tolerance (in fractional-HKL units) for ab-initio indexing: "
            "how close a reflection's HKL must land to an integer to count as "
            "indexed on a trial lattice, both when scoring candidate lattice "
            "vectors and when deciding final indexed/unindexed status. "
            f"Pre-filled with midas_hkls.ab_initio's own default "
            f"({solve_pipeline.AB_INITIO_TOL_DEFAULT:g}) -- adjust up to accept "
            "looser matches or down to tighten them; too tight a tolerance can "
            "make indexing fail outright.")
        for w in (self._sigma_g, self._min_refl, self._tol_override):
            w.setMaximumWidth(60)
        # Row 1: method + sigma_g (sigma_g only applies to the free mode);
        # row 2: min_reflections + tol_override.
        self._sigma_g_box = QtWidgets.QWidget()
        sgl = QtWidgets.QHBoxLayout(self._sigma_g_box)
        sgl.setContentsMargins(0, 0, 0, 0); sgl.setSpacing(4)
        sgl.addWidget(QtWidgets.QLabel("sigma_g:")); sgl.addWidget(self._sigma_g)
        mrow = QtWidgets.QHBoxLayout(); mrow.setSpacing(4); mrow.setContentsMargins(0, 0, 0, 0)
        mlbl = QtWidgets.QLabel("method:")
        mlbl.setAlignment(QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter)
        mrow.addWidget(mlbl); mrow.addWidget(self._index_method)
        mrow.addSpacing(6); mrow.addWidget(self._sigma_g_box); mrow.addStretch(1)
        av.addRow(mrow)
        afp.addRow(_tight2("min_refl:", self._min_refl, "tol_override:", self._tol_override))
        av.addRow(self._ab_free_params)

        self._ks3 = self._build_known_structure_form()
        av.addRow(self._ks3["widget"])
        self._on_index_method_changed(0)

        self._ab_btn = S.primary_btn("Run Indexing")
        self._ab_btn.setEnabled(False)
        self._ab_btn.clicked.connect(self._run_index)
        self._ab_btn.setMaximumWidth(120)
        av.addRow(_left(self._ab_btn))
        self._phase_btn = QtWidgets.QPushButton("Identify phase…")
        self._phase_btn.setToolTip(
            "Test the built-in candidate phases (corundum, spinel, quartz, metals, …) against the candidate "
            "spots: each lattice's best orientation match is compared with same-volume random lattices, so a "
            "phase is only 'supported' if it beats chance. Lattice only (no intensities). Takes a few minutes.")
        self._phase_btn.clicked.connect(self._run_phase_screen)
        self._align_btn = QtWidgets.QPushButton("Align panels…")
        self._align_btn.setToolTip(
            "Fit one omega offset per panel for a lattice hypothesis (a phase from 'Identify phase', or the "
            "selected domain), then optionally apply it to the panels' start/end omega and the spots. A pooled "
            "run indexes badly when a panel's frame-to-omega mapping is off by a degree or two.")
        self._align_btn.clicked.connect(lambda: self._run_align_panels_from_domain())
        _pa_row = QtWidgets.QHBoxLayout(); _pa_row.setSpacing(6); _pa_row.setContentsMargins(0, 0, 0, 0)
        _pa_row.addWidget(self._phase_btn); _pa_row.addWidget(self._align_btn); _pa_row.addStretch(1)
        _pa_host = QtWidgets.QWidget(); _pa_host.setLayout(_pa_row)
        av.addRow(_pa_host)
        self._phase_rows: Optional[list] = None
        self._align_result: Optional[dict] = None
        self._ab_status = QtWidgets.QLabel("—")
        self._ab_status.setStyleSheet(f"color:{S.MUTED};font-size:11px")
        self._ab_status.setWordWrap(True)
        av.addRow(self._ab_status)
        mv.addWidget(grp_ab)

        grp_ref = QtWidgets.QGroupBox("4. Refine")
        rv = QtWidgets.QVBoxLayout(grp_ref)
        self._refine_btn = S.primary_btn("Run Refine")
        self._refine_btn.setEnabled(False)
        self._refine_btn.clicked.connect(self._run_refine)
        self._refine_btn.setMaximumWidth(120)
        rv.addWidget(self._refine_btn, 0, QtCore.Qt.AlignLeft)
        self._domain_list = QtWidgets.QListWidget()
        self._domain_list.setToolTip(
            "Every solved domain so far -- round 1's refine result is "
            "'Domain 1'; each successful 'Index Remaining Spots' round below "
            "appends another. Select one to see its full cell/refine detail.")
        self._domain_list.setMaximumHeight(90)
        self._domain_list.currentRowChanged.connect(self._on_domain_selected)
        self._domain_list.setMaximumWidth(289)   # 170% of the former 170 px
        self._domain_list.itemChanged.connect(self._on_domain_item_changed)
        self._domain_list.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
        self._domain_list.customContextMenuRequested.connect(self._domain_context_menu)
        rv.addWidget(self._domain_list, 0, QtCore.Qt.AlignLeft)
        dom_btns = QtWidgets.QHBoxLayout(); dom_btns.setSpacing(6)
        self._domain_delete_btn = QtWidgets.QPushButton("Delete")
        self._domain_delete_btn.setToolTip("Delete the selected solution; its spots become unassigned again.")
        self._domain_delete_btn.clicked.connect(lambda: self._delete_domain())
        self._domain_reassign_btn = QtWidgets.QPushButton("Re-assign spots")
        self._domain_reassign_btn.setToolTip(
            "Re-test every spot not owned by another domain against this domain's refined orientation "
            "(tolerance = the 'tol' value), refit from the enlarged set, repeat until stable.")
        self._domain_reassign_btn.clicked.connect(lambda: self._reassign_domain())
        dom_btns.addWidget(self._domain_delete_btn); dom_btns.addWidget(self._domain_reassign_btn)
        dom_btns.addStretch(1)
        dom_btn_host = QtWidgets.QWidget(); dom_btn_host.setLayout(dom_btns)
        dom_btns.setContentsMargins(0, 0, 0, 0)
        rv.addWidget(dom_btn_host, 0, QtCore.Qt.AlignLeft)
        _hint = QtWidgets.QLabel("Tick = spots visible (right-click for more).")
        _hint.setStyleSheet(f"color:{S.MUTED};font-size:11px")
        rv.addWidget(_hint)
        self._param_grid = QtWidgets.QGridLayout()
        self._param_grid.setHorizontalSpacing(20); self._param_grid.setVerticalSpacing(6)
        _pg_host = QtWidgets.QWidget(); _pg_host.setLayout(self._param_grid)
        rv.addWidget(_pg_host)
        mv.addWidget(grp_ref)

        grp_leftover = QtWidgets.QGroupBox("5. Index remaining spots")
        lv2 = QtWidgets.QFormLayout(grp_leftover); lv2.setSpacing(4)
        self._leftover_status = QtWidgets.QLabel("—")
        self._leftover_status.setStyleSheet(f"color:{S.MUTED};font-size:11px")
        lv2.addRow("remaining:", self._leftover_status)
        self._leftover_method = QtWidgets.QComboBox()
        self._leftover_method.addItems(["Free (ab-initio)", "Known structure"])
        self._leftover_method.setToolTip(
            "Free: re-run blind ab-initio indexing (step 3) + refine (step 4) "
            "on whatever is still unassigned -- for a genuinely different, "
            "unknown structure. Known structure: search for an orientation "
            "of a lattice cell you supply (type it in, or click 'Fill from "
            "latest domain' to reuse the most recently solved domain's own "
            "cell) among the leftover spots -- for a second grain/domain of "
            "the same material at a different orientation (handoff "
            "§5.4.2/§5.6). A match is only accepted if it clearly beats a "
            "null test against scrambled spots; a negative result just "
            "means no further domain was found. Default: Free (ab-initio).")
        self._leftover_method.currentIndexChanged.connect(self._on_leftover_method_changed)
        self._leftover_method.setMaximumWidth(130)
        lv2.addRow("method:", self._leftover_method)
        self._ks5 = self._build_known_structure_form()
        self._ks5_fill_btn = QtWidgets.QPushButton("Fill from latest domain")
        self._ks5_fill_btn.setEnabled(False)
        self._ks5_fill_btn.setToolTip(
            "Copy the most recently solved domain's own refined cell into "
            "the fields below (space group is left as-is -- a free "
            "refinement carries no space-group information).")
        self._ks5_fill_btn.clicked.connect(self._fill_ks5_from_latest_domain)
        self._ks5["form"].insertRow(0, self._ks5_fill_btn)
        lv2.addRow(self._ks5["widget"])
        self._on_leftover_method_changed(0)
        self._leftover_btn = S.primary_btn("Index Remaining Spots")
        self._leftover_btn.setEnabled(False)
        self._leftover_btn.clicked.connect(self._run_index_remaining)
        self._leftover_btn.setMaximumWidth(190)
        lv2.addRow(_left(self._leftover_btn))
        self._leftover_run_status = QtWidgets.QLabel("—")
        self._leftover_run_status.setStyleSheet(f"color:{S.MUTED};font-size:11px")
        self._leftover_run_status.setWordWrap(True)
        lv2.addRow(self._leftover_run_status)
        mv.addWidget(grp_leftover)

        # ── 6-8: from the solved lattice to a refined structure (midas-sx) ──
        self._prog = QtWidgets.QProgressBar(); self._prog.setVisible(False); self._prog.setRange(0, 0)
        self._structure_sig = None
        self._structure = StructureStages(
            session=self._structure_session, project_path=self._project_path,
            log=self._log_line, set_busy=self._prog.setVisible, finish_stage=self._finish_stage,
            warn=lambda t, m: self._warn_or_record(t, m), worker_cls=SolveCellWorker, parent_widget=self)
        for g in self._structure.groups:
            mv.addWidget(g)
        mv.addWidget(self._prog)
        mv.addStretch(1)
        split.addWidget(mid_scroll)

        # ── RIGHT: tabbed views (3-D reciprocal-space map, Detector) + log ──
        right = QtWidgets.QSplitter(QtCore.Qt.Vertical)
        self._view_tabs = QtWidgets.QTabWidget()
        self._build_recip_map_tab()
        self._build_detector_tab()
        self._diag_view = DiagnosticsView()
        self._diag_view.spotClicked.connect(self._on_recip_spot_clicked)
        self._view_tabs.addTab(self._diag_view, "Diagnostics")
        self._volume_view = ReciprocalVolumeView()
        self._volume_view.buildRequested.connect(self._start_volume_build)
        self._volume_view.cancelRequested.connect(lambda: self._vol_worker and self._vol_worker.cancel())
        self._volume_view.spotClicked.connect(self._on_recip_spot_clicked)
        self._view_tabs.addTab(self._volume_view, "Volume")
        self._compare_view = DomainCompareView()
        self._compare_view.reviewChanged.connect(self._on_compare_review)
        self._compare_view.spotClicked.connect(self._on_recip_spot_clicked)
        self._view_tabs.addTab(self._compare_view, "Compare domains")
        self._cell_view = UnitCellView()
        self._view_tabs.addTab(self._cell_view, "Unit cell")
        self._view_tabs.currentChanged.connect(self._refresh_compare)
        self._contam_view = ContaminationView()
        self._contam_view.spotClicked.connect(self._on_recip_spot_clicked)
        self._view_tabs.addTab(self._contam_view, "Contamination")
        self._view_tabs.currentChanged.connect(self._refresh_contamination)
        self._inspector = SpotInspector()
        self._view_tabs.addTab(self._inspector, "Spot inspector")
        self._structure_view = StructureView()
        self._view_tabs.addTab(self._structure_view, "Structure")
        self._structure.recordsChanged.connect(self._on_structure_records)
        self._view_tabs.currentChanged.connect(self._refresh_diagnostics)
        right.addWidget(self._view_tabs)

        self._log = LogPanel()
        self._log.setMaximumHeight(16_777_215)
        right.addWidget(self._log)
        right.setStretchFactor(0, 2); right.setStretchFactor(1, 1)
        right.setMinimumWidth(320)
        split.addWidget(right)
        split.setStretchFactor(0, 0); split.setStretchFactor(1, 0); split.setStretchFactor(2, 1)
        split.setSizes([229, 350, 1000])
        # Data | Controls | Results — minimise Data / Controls for more Results room.
        self._hsplit = split
        self._body_lay.addWidget(install_panel_toggles(split, key="solve_cell").ribbon)

        # Connected last, once self._det_stage/_det_view etc. already exist --
        # setCurrentIndex() below fires this synchronously, and the first
        # panel tab is added (via _add_panel(), which calls setCurrentIndex)
        # earlier in this same method, before the Detector tab is built.
        self._panel_tabs.currentChanged.connect(self._refresh_detector_preview)

    def _build_recip_map_tab(self):
        """3-D qx/qy/qz reciprocal-space scatter, GPU-backed via PyVista/VTK
        (``pyvista_views.PyVistaScatter3DView``) -- replaces an earlier
        matplotlib ``Axes3D`` version (see .context/DECISIONS.md
        2026-10-23). An even earlier VisPy attempt segfaulted under this
        project's QT_QPA_PLATFORM=offscreen test convention; VTK's
        ``QtInteractor`` does not have that problem."""
        self._recip_view = PyVistaScatter3DView()
        self._recip_view.set_beam_view(
            geom_adapter.qlab_to_sample(np.array([[1.0, 0.0, 0.0]]), 0.0)[0], geom_adapter.rotation_axis_in_sample())
        self._recip_view.spotClicked.connect(self._on_recip_spot_clicked)
        self._recip_view.spotHovered.connect(self._on_recip_spot_hovered)

        tab = QtWidgets.QWidget()
        tv = QtWidgets.QVBoxLayout(tab); tv.setContentsMargins(0, 0, 0, 0); tv.setSpacing(0)

        def _vsep():
            sep = QtWidgets.QFrame()
            sep.setFrameShape(QtWidgets.QFrame.VLine)
            sep.setFrameShadow(QtWidgets.QFrame.Sunken)
            return sep
        mode_row = QtWidgets.QHBoxLayout()
        mode_row.setContentsMargins(6, 2, 6, 2)
        mode_row.addWidget(QtWidgets.QLabel("Color by:"))
        self._recip_mode = QtWidgets.QComboBox()
        self._recip_mode.addItems(["Panel", "Crystal", "Q residual"])
        self._recip_mode.setToolTip(
            "Panel: every spot colored by which detector panel it came from "
            "(useful to sanity-check a pooled multi-panel ingest). Crystal: "
            "diamond/gasket spots, each solved domain, and whatever is still "
            "unassigned each get their own color. Q residual: the magnitude "
            "of observed minus UB-fitted q (Å⁻¹, 2π/d); grey means no fit.")
        self._recip_mode.currentIndexChanged.connect(lambda _=None: self._refresh_recip_view())
        mode_row.addWidget(self._recip_mode)
        mode_row.addSpacing(8); mode_row.addWidget(_vsep()); mode_row.addSpacing(8)
        self._recip_show_unindexed = QtWidgets.QCheckBox("Show unindexed/spurious spots")
        self._recip_show_unindexed.setChecked(True)
        self._recip_show_unindexed.setToolTip(
            "Plot the grey 'unindexed/spurious' spot population alongside "
            "diamond/gasket and indexed spots. Checked (shown) by default -- "
            "uncheck to declutter the view once you only care about what's "
            "indexed.")
        self._recip_show_unindexed.stateChanged.connect(lambda _=None: self._refresh_recip_view())
        mode_row.addWidget(self._recip_show_unindexed)
        mode_row.addSpacing(8); mode_row.addWidget(_vsep()); mode_row.addSpacing(8)
        mode_row.addWidget(QtWidgets.QLabel("Spot size:"))
        self._recip_point_size = QtWidgets.QSpinBox()
        self._recip_point_size.setRange(4, 40)
        self._recip_point_size.setValue(18)
        self._recip_point_size.setToolTip("Rendered diameter (px) of each reciprocal-space spot.")
        self._recip_point_size.valueChanged.connect(lambda _=None: self._refresh_recip_view())
        mode_row.addWidget(self._recip_point_size)
        mode_row.addSpacing(8); mode_row.addWidget(_vsep()); mode_row.addSpacing(8)
        mode_row.addWidget(QtWidgets.QLabel("Size mode:"))
        self._recip_size_mode = QtWidgets.QComboBox()
        self._recip_size_mode.addItems(["Equal size", "By total intensity"])
        self._recip_size_mode.setToolTip(
            "Equal size: every spot rendered at the same size above. By "
            "total intensity: each spot's size scales with its integrated "
            "blob intensity (midas_defect's summed counts), relative to the "
            "brightest spot currently visible; faint spots still render at "
            "a reduced minimum size rather than disappearing.")
        self._recip_size_mode.currentIndexChanged.connect(lambda _=None: self._refresh_recip_view())
        mode_row.addWidget(self._recip_size_mode)
        mode_row.addStretch(1)
        tv.addLayout(mode_row)

        self._beam_btn = QtWidgets.QPushButton("Beam view")
        self._beam_btn.setToolTip("Reset the camera to look down the beam, rotation axis up (the default view).")
        self._beam_btn.clicked.connect(self._on_beam_view_clicked)
        self._recip_pin = QtWidgets.QComboBox()
        self._recip_pin.addItems(["Free (3-D)", "+X  (Y–Z plane)", "−X  (Y–Z plane)",
                                  "+Y  (X–Z plane)", "−Y  (X–Z plane)",
                                  "+Z  (X–Y plane)", "−Z  (X–Y plane)"])
        self._recip_pin.setToolTip(
            "Pin the camera to an orthogonal projection looking down a plotted q axis "
            "(qx/qy/qz, sample frame), so the screen shows the perpendicular plane. "
            "Pinned views are parallel (no perspective) and cannot rotate: drag pans, "
            "wheel zooms. Free (3-D) or 'Beam view' releases the pin.")
        self._recip_pin.currentIndexChanged.connect(self._on_recip_pin_changed)
        tv.addLayout(self._build_overlay_controls())
        tv.addWidget(self._recip_view, stretch=1)
        self._spot_details = QtWidgets.QLabel("Hover a spot for details; click to select.")
        self._spot_details.setWordWrap(True)
        self._spot_details.setTextFormat(QtCore.Qt.PlainText)
        self._spot_details.setMinimumHeight(2 * self._spot_details.fontMetrics().lineSpacing() + 4)
        tv.addWidget(self._spot_details)
        self._show_detector_btn = QtWidgets.QPushButton("Show selected spot on detector")
        self._show_detector_btn.setEnabled(False)
        self._show_detector_btn.clicked.connect(self._show_selected_on_detector)
        tv.addWidget(self._show_detector_btn)
        self._recip_stats = QtWidgets.QLabel("—")
        self._recip_stats.setStyleSheet(f"color:{S.MUTED};font-size:11px")
        self._recip_stats.setWordWrap(True)
        self._recip_stats.setContentsMargins(6, 2, 6, 4)
        self._recip_stats.setParent(tab)
        self._recip_stats.hide()      # summary now lives in the 4. Refine domain box
        self._view_tabs.addTab(tab, "Reciprocal space map")

    def _on_recip_pin_changed(self, idx: int):
        if idx <= 0:
            self._recip_view.pin_view(None)
        else:
            self._recip_view.pin_view((idx - 1) // 2, 1 if idx % 2 else -1)

    def _on_beam_view_clicked(self):
        self._recip_view.view_along_beam()
        self._recip_pin.blockSignals(True)
        self._recip_pin.setCurrentIndex(0)
        self._recip_pin.blockSignals(False)

    # ── reference overlays: Ewald cap (V01), basis/cell (V15), predictions (V08) ──
    def _build_overlay_controls(self) -> QtWidgets.QLayout:
        box = QtWidgets.QVBoxLayout()
        box.setContentsMargins(6, 0, 6, 0)
        row = QtWidgets.QHBoxLayout()
        row.addWidget(QtWidgets.QLabel("Overlays:"))

        def _ov_sep():
            f = QtWidgets.QFrame()
            f.setFrameShape(QtWidgets.QFrame.VLine)
            f.setFrameShadow(QtWidgets.QFrame.Sunken)
            return f
        self._ov_ewald = QtWidgets.QCheckBox("Ewald sphere")
        self._ov_ewald.setToolTip(
            "The Ewald sphere through q=0 at the ω below, in sample-frame q "
            "(centre −R(ω)ᵀ·kᵢ, radius 2π/λ), drawn only as a local cap. Yellow "
            "arrow: incident beam kᵢ ending at q=0; pink line: ω rotation axis. "
            "Not a resolution shell.")
        self._ov_basis = QtWidgets.QCheckBox("*cell")
        self._ov_basis.setToolTip("Reciprocal basis (red/green/blue = a*/b*/c*) and unit cell of the selected domain (2π·UB columns).")
        self._ov_pred = QtWidgets.QCheckBox("lattice points")
        self._ov_pred.setToolTip(
            "Replaces the observed-spot cloud with the selected domain's predicted "
            "lattice points that land on a panel inside the scanned ω range. Green: "
            "explained by an assigned spot (position = the observed spot); orange: no "
            "assigned spot (position = the prediction). Each point carries its panel, "
            "frame, ω, row/col; clicking one selects it and shows it on the Detector "
            "view. Uncheck to return to the indexed-spot view. Cached in the project.")
        self._ov_patch = QtWidgets.QCheckBox("panel maps")
        self._ov_patch.setToolTip(
            "Each panel's frame at the ω below painted onto its measured patch of the Ewald "
            "sphere (sample-frame q). Colour = block-max background-subtracted counts (asinh); "
            "missing cells = masked / sentinel pixels, never zero. Panels outside their ω "
            "window are skipped. Selecting a spot moves ω to that spot's own ω.")
        self._ov_patch_cmap = QtWidgets.QComboBox()
        self._ov_patch_cmap.addItems(self._PATCH_CMAPS)
        self._ov_patch_cmap.setToolTip("Colour map of the panel maps (block-max background-subtracted counts, asinh).")
        self._ov_patch_cmap.currentIndexChanged.connect(lambda _=None: self._refresh_overlays())
        for w in (self._ov_ewald, self._ov_basis, self._ov_pred, self._ov_patch):
            w.toggled.connect(lambda _=None: self._refresh_overlays())
            if w is not self._ov_ewald:
                row.addSpacing(6); row.addWidget(_ov_sep()); row.addSpacing(6)
            row.addWidget(w)
            if w is self._ov_patch:
                row.addWidget(self._ov_patch_cmap)
        row.addStretch(1)
        box.addLayout(row)
        row2 = QtWidgets.QHBoxLayout()
        row2.addWidget(QtWidgets.QLabel("ω:"))
        self._ov_omega = QtWidgets.QSlider(QtCore.Qt.Horizontal)
        self._ov_omega.setRange(-1800, 1800)       # tenths of a degree; re-ranged to the scan
        self._ov_omega.valueChanged.connect(lambda _=None: self._refresh_overlays())
        row2.addWidget(self._ov_omega, stretch=1)
        self._ov_omega_label = QtWidgets.QLabel("0.0°")
        self._ov_omega_label.setMinimumWidth(60)
        row2.addWidget(self._ov_omega_label)
        row2.addSpacing(8); row2.addWidget(_ov_sep()); row2.addSpacing(8)
        row2.addWidget(self._beam_btn)
        row2.addSpacing(8)
        row2.addWidget(QtWidgets.QLabel("Pin view:"))
        row2.addWidget(self._recip_pin)
        row2.addStretch(1)       # equal stretch with the slider: slider is half its former width
        box.addLayout(row2)
        self._ov_status = QtWidgets.QLabel("")
        self._ov_status.setStyleSheet(f"color:{S.MUTED};font-size:11px")
        self._ov_status.setWordWrap(True)
        box.addWidget(self._ov_status)
        return box

    def _current_domain_index(self) -> Optional[int]:
        if not self._domains:
            return None
        row = self._domain_list.currentRow()
        return row if 0 <= row < len(self._domains) else len(self._domains) - 1

    def _ingest_snapshots(self) -> dict:
        if not self._sc_ingest_meta or not self._sc_ingest_meta.get("panels"):
            return {}
        return geom_adapter.snapshots_from_ingest_meta(self._sc_ingest_meta)

    def _domain_viz(self, idx: int) -> Optional[dict]:
        """Prediction/residual product of domain ``idx`` -- the cached one if its
        UB fingerprint still matches, else (re)computed and queued for saving."""
        d = self._domains[idx]
        res = d["result"]
        fit = res.get("reflection_fit") or {}
        if res.get("UB") is None or fit.get("hkl") is None or self._candidate_df is None:
            return None
        name = f"domain_{idx + 1:02d}_predictions"
        fp = viz_products.ub_fingerprint(res["UB"])
        others = self._other_spot_rows(idx)
        ctx = viz_products.context_fingerprint(others)
        prod = self._viz_products.get(name)
        if prod is not None:
            inp = prod["meta"]["inputs"]
            if (inp.get("ub_fingerprint") == fp and inp.get("schema") == viz_products.PREDICTIONS_SCHEMA
                    and inp.get("context_fp") == ctx):
                return prod
        snaps = self._ingest_snapshots()
        if not snaps:
            return None
        QtWidgets.QApplication.setOverrideCursor(QtCore.Qt.WaitCursor)
        try:
            rows = viz_products.domain_rows(self._candidate_df, d["claimed_index"], fit["hkl"])
            prod = viz_products.build_domain_predictions(d["label"], res["UB"], rows, snaps, others=others)
        finally:
            QtWidgets.QApplication.restoreOverrideCursor()
        self._viz_products[name] = prod
        self._viz_unsaved.add(name)
        return prod

    def _other_spot_rows(self, idx: int) -> list:
        """Every candidate spot that domain ``idx`` has NOT claimed, tagged with its owner, plus
        the spots the material filter removed (owner ``flagged: …``)."""
        return viz_products.other_spot_rows(
            self._candidate_df, [d["claimed_index"] for d in self._domains],
            [d["label"] for d in self._domains], idx, flagged=self._flagged_df)

    def _frame_manifest(self) -> Optional[pd.DataFrame]:
        prod = self._viz_products.get("frame_manifest")
        if prod is None and self._sc_ingest_meta and self._sc_ingest_meta.get("panels"):
            prod = viz_products.build_frame_manifest(self._sc_ingest_meta)
            self._viz_products["frame_manifest"] = prod
            self._viz_unsaved.add("frame_manifest")
        return prod["tables"]["frames"] if prod else None

    def _scan_omega_span(self) -> tuple:
        snaps = self._ingest_snapshots()
        if not snaps:
            return (-180.0, 180.0)
        spans = viz_products.omega_ranges(snaps).values()
        return (min(a for a, _ in spans), max(b for _, b in spans))

    def _on_masked_pixel(self, panel_id: int, row: float, col: float) -> bool:
        """True if the raw pixel under (row, col) is masked on that panel's detector mask."""
        mask = (self._ingest_preview_by_panel.get(panel_id) or {}).get("mask")
        if mask is None:
            return False
        mask = np.asarray(mask)
        r, c = int(round(row)), int(round(col))
        return bool(0 <= r < mask.shape[0] and 0 <= c < mask.shape[1] and mask[r, c])

    def _lattice_point_rows(self, idx: int, notes: list, prefix: str = "lp") -> Optional[list]:
        """Pickable rows for the selected domain's on-panel lattice points: one per
        visible crossing, tied to its panel, loaded frame, ω and row/col. Green rows
        sit at the assigned spot's actual position, orange ones at the prediction
        (``pred_*`` always keeps the prediction). ``None`` if no prediction exists."""
        from midas_gui.solve_cell import frame_patch as fp
        prod = self._domain_viz(idx)
        if prod is None:
            notes.append("Lattice points: needs a refined domain with a UB")
            return None
        pred = prod["tables"]["predictions"]
        snaps = self._ingest_snapshots()
        spots = {r["spot_id"]: r for r in self._display_spot_rows(include_hidden=True)}
        vis = pred[pred.visibility == "visible"]
        # step 6 (recover missed spots) knows what the raw frames hold at each crossing, and the
        # structure model's space group which crossings cannot diffract
        lst = None
        srec = self._structure.records().get("recover") if getattr(self, "_structure", None) else None
        if srec is not None and len(vis):
            try:
                from midas_gui.solve_cell import structure as sc_structure
                lst = sc_structure.lattice_crossing_status(
                    srec, self._domains[idx]["label"], vis[["qx", "qy", "qz"]].to_numpy(float),
                    vis.panel_id.to_numpy(), vis.omega_deg.to_numpy())
            except Exception as exc:          # advisory overlay: never block the view
                notes.append(f"step-6 status unavailable ({type(exc).__name__}: {exc})")
        rows = []
        for n, p in enumerate(vis.itertuples()):
            if self._on_masked_pixel(int(p.panel_id), p.row, p.col):
                continue                  # dead/gap/masked area: never a measurable spot
            sid = int(p.observed_spot_id)
            obs = spots.get(sid) if sid >= 0 else None
            near_id = int(getattr(p, "nearby_spot_id", -1))
            near_owner = str(getattr(p, "nearby_owner", "") or "")
            rstat = str(lst["status"].iat[n]) if lst is not None else ""
            absent = bool(lst["absent"].iat[n]) if lst is not None else False
            if obs:
                category = "Lattice point · observed"
            elif rstat == "recovered":
                category = "Lattice point · recovered from raw frames"
            elif near_id >= 0 and near_owner.startswith(viz_products.FLAGGED_OWNER_PREFIX):
                category = "Lattice point · spot nearby, flagged by material filter"
            elif near_id >= 0 and near_owner == "unassigned":
                category = "Lattice point · spot nearby, unassigned"
            elif near_id >= 0:
                category = "Lattice point · spot nearby, other domain"
            elif absent:
                category = "Lattice point · systematically absent"
            else:
                category = "Lattice point · not observed"
            row = {"spot_id": f"{prefix}:{n}", "lattice": True, "category": category,
                   "nearby_spot_id": near_id if near_id >= 0 else None, "nearby_owner": near_owner,
                   "nearby_delta": (float(p.nearby_d_row), float(p.nearby_d_col), float(p.nearby_d_omega))
                   if near_id >= 0 else None,
                   "hkl": (int(p.h), int(p.k), int(p.l)), "panel_id": int(p.panel_id),
                   "qsample_x": float(p.qx), "qsample_y": float(p.qy), "qsample_z": float(p.qz),
                   "pred_omega": float(p.omega_deg), "pred_row": float(p.row), "pred_col": float(p.col),
                   "observed_spot_id": sid if obs else None}
            if lst is not None:
                row.update(ref_hkl=(int(lst["H"].iat[n]), int(lst["K"].iat[n]), int(lst["L"].iat[n])),
                           recover_status=rstat, recover_isig=float(lst["isig"].iat[n]), sg_absent=absent)
            src = obs or {"omega_deg": p.omega_deg, "row": p.row, "col": p.col}
            row.update(omega_deg=float(src["omega_deg"]), row=float(src["row"]), col=float(src["col"]))
            if obs is not None and "loaded_frame_idx" in obs:
                row["loaded_frame_idx"] = int(obs["loaded_frame_idx"])
            elif int(p.panel_id) in snaps:
                f = fp.loaded_frame_for_omega(snaps[int(p.panel_id)], row["omega_deg"])
                if f is not None:
                    row["loaded_frame_idx"] = int(f)
            rows.append(row)
        st = prod["meta"]["stats"]
        cnt = lambda tail: sum(r["category"].endswith(tail) for r in rows)
        n_obs = sum(r["observed_spot_id"] is not None for r in rows)
        n_rec, n_fl = cnt("recovered from raw frames"), cnt("flagged by material filter")
        n_un, n_oth = cnt("unassigned"), cnt("other domain")
        n_abs, n_none = cnt("systematically absent"), cnt("not observed")
        notes.append(f"{self._domains[idx]['label']}: {n_obs} observed / {n_rec} recovered from raw frames (step 6) / "
                     f"{n_fl} spot nearby flagged by material filter / {n_un} spot nearby but unassigned / "
                     f"{n_oth} spot nearby in another domain / {n_abs} systematically absent / {n_none} nothing there "
                     f"(on-panel lattice crossings); RMS Δrow/Δcol {st.get('rms_d_row', float('nan')):.2f}/"
                     f"{st.get('rms_d_col', float('nan')):.2f} px"
                     + ("" if lst is not None else " — run step 6 (Recover missed spots) to search the raw frames "
                        "at the 'nothing there' crossings"))
        return rows

    def _refresh_overlays(self):
        lo, hi = self._scan_omega_span()
        v = self._ov_omega
        if (v.minimum(), v.maximum()) != (int(np.floor(lo * 10)), int(np.ceil(hi * 10))):
            v.blockSignals(True)
            cur = v.value()
            v.setRange(int(np.floor(lo * 10)), int(np.ceil(hi * 10)))
            v.setValue(min(max(cur, v.minimum()), v.maximum()))
            v.blockSignals(False)
        omega = v.value() / 10.0
        self._ov_omega_label.setText(f"{omega:.1f}°")
        idx = self._current_domain_index()
        snaps = self._ingest_snapshots()
        notes = []
        view = self._recip_view
        # Ewald cap -- needs only wavelength + omega, no cell
        if self._ov_ewald.isChecked() and snaps:
            snap = next(iter(snaps.values()))
            q_cap = float(np.nanmax(self._spots_df["q_norm"])) * 1.15 if (
                self._spots_df is not None and len(self._spots_df)) else 1.5
            cap = viz_products.ewald_cap(snap.wavelength_A, omega, q_cap)
            view.set_ewald(cap["patch"], ki=cap["ki"], axis=cap["axis"], extent=q_cap)
            notes.append(f"Ewald sphere: R=2π/λ={cap['k0']:.3f} Å⁻¹ (centre {np.round(cap['center'], 2).tolist()}), cap |q|≤{q_cap:.2f}")
        else:
            view.set_ewald(None)
        domain_UB = None
        if idx is not None and self._domains[idx]["result"].get("UB") is not None:
            domain_UB = np.asarray(self._domains[idx]["result"]["UB"], float)
        view.set_basis(viz_products.basis_matrix(domain_UB) if (self._ov_basis.isChecked() and domain_UB is not None) else None)
        if self._ov_basis.isChecked() and domain_UB is None:
            notes.append("a*, b*, c*: needs a solved domain")
        # Lattice points replace the observed-spot cloud (see _refresh_recip_view).
        lattice = self._lattice_point_rows(idx, notes) if (self._ov_pred.isChecked() and idx is not None) else None
        key = None if lattice is None else (idx, len(lattice), round(sum(r["pred_row"] for r in lattice), 6),
                                            tuple(sorted(r["category"] for r in lattice)))
        if key != self._lattice_key or (lattice is None) != (self._lattice_rows is None):
            self._lattice_key, self._lattice_rows = key, lattice
            self._refresh_recip_view()
            self._refresh_detector_preview()
        view.set_predicted(None)
        if self._ov_patch.isChecked():
            notes.extend(self._refresh_frame_patches(omega))
        else:
            view.set_frame_patches(None)
        self._ov_status.setText(" · ".join(notes))
        self._refresh_diagnostics()
        if self._project_path():
            self._persist_viz()

    # ── reciprocal volume (V03/V04/V05) ─────────────────────────────
    def _volume_source_cfgs(self) -> tuple:
        """Per-panel source descriptions from the as-run ingest record, or
        ``(None, reason)``. Only plain HDF5 stacks are supported."""
        import os
        cfgs = []
        for key, prec in ((self._sc_ingest_meta or {}).get("panels") or {}).items():
            pid = int(key)
            ld = (prec.get("state") or {}).get("loader") or {}
            path = ld.get("path") or ""
            ds = (ld.get("dataset") or "").split()[0] if ld.get("dataset") else ""
            if not (path and ds and os.path.exists(path)):
                return None, f"panel {pid}: source file {path or '(none)'} is not available"
            if not is_h5(path):
                return None, f"panel {pid}: only HDF5 sources are supported"
            mask = (self._ingest_preview_by_panel.get(pid) or {}).get("mask")
            cfgs.append({"panel_id": pid, "path": path, "dataset": ds, "mask": mask})
        return (cfgs, "") if cfgs else (None, "run ingest first")

    def _start_volume_build(self, pitch: float):
        if self._vol_worker is not None and self._vol_worker.isRunning():
            return
        cfgs, why = self._volume_source_cfgs()
        if cfgs is None:
            self._volume_view.info.setText(f"Cannot build volume: {why}.")
            return
        spec = reciprocal_volume.auto_grid(
            {c["panel_id"]: s for c in cfgs for s in [self._ingest_snapshots()[c["panel_id"]]]}, pitch)
        mb = reciprocal_volume.estimate_memory_mb(spec)
        if mb > 1500:
            self._volume_view.info.setText(
                f"Grid {spec.shape} would need ~{mb:.0f} MB of accumulators; raise the voxel pitch.")
            return
        self._volume_view.info.setText(f"Building {spec.shape} grid (~{mb:.0f} MB accumulators)…")
        self._volume_view.set_building(True)
        w = VolumeBuildWorker(cfgs, self._ingest_snapshots(), pitch, self)
        w.progress.connect(self._volume_view.set_progress)
        w.finished_ok.connect(self._on_volume_built)
        w.failed.connect(lambda tb: (self._volume_view.set_building(False),
                                     self._volume_view.info.setText("Volume build failed — see log."),
                                     self._log.append(tb)))
        w.cancelled.connect(lambda: (self._volume_view.set_building(False),
                                     self._volume_view.info.setText("Volume build cancelled; previous volume kept.")))
        self._vol_worker = w
        w.start()

    def _on_volume_built(self, vol: dict, spec):
        self._volume_view.set_building(False)
        prod = viz_products.volume_product(vol, spec, self._sc_ingest_meta)
        self._viz_products["reciprocal_volume"] = prod
        self._viz_unsaved.add("reciprocal_volume")
        self._show_cached_volume()
        self._persist_viz()

    def _show_cached_volume(self):
        prod = self._viz_products.get("reciprocal_volume")
        if prod is None:
            self._volume_view.set_volume(None, None)
            return
        vol, spec = viz_products.volume_from_product(prod)
        self._volume_view.set_volume(vol, spec, prod["meta"])

    def _frame_patch_product(self) -> Optional[dict]:
        prod = self._viz_products.get("frame_patches")
        if prod is not None or not self._sc_ingest_meta or not self._sc_ingest_meta.get("panels"):
            return prod
        cfgs, why = self._volume_source_cfgs()
        if cfgs is None:
            return None
        QtWidgets.QApplication.setOverrideCursor(QtCore.Qt.WaitCursor)
        try:
            masks = {c["panel_id"]: c["mask"] for c in cfgs}
            prod = viz_products.build_frame_patches(self._sc_ingest_meta, masks)
        except Exception as exc:
            self._log.append(f"Frame patch cache could not be built: {exc}")
            return None
        finally:
            QtWidgets.QApplication.restoreOverrideCursor()
        self._viz_products["frame_patches"] = prod
        self._viz_unsaved.add("frame_patches")
        return prod

    def _refresh_frame_patches(self, omega: float) -> list:
        from midas_gui.solve_cell import frame_patch as fp
        prod = self._frame_patch_product()
        if prod is None:
            self._recip_view.set_frame_patches(None)
            return ["Frame patches: need the original frames (or a project that stores the cache)"]
        stride, snaps = int(prod["meta"]["stride"]), self._ingest_snapshots()
        geom = getattr(self, "_patch_geom", {})
        self._patch_geom = geom
        patches, notes, cof = [], [], 10.0
        for pid, snap in sorted(snaps.items()):
            f = fp.loaded_frame_for_omega(snap, omega)
            idx = prod["arrays"].get(f"loaded_idx_p{pid}")
            if f is None or idx is None:
                notes.append(f"panel {pid}: ω outside its window")
                continue
            slot = int(np.searchsorted(idx, f))
            if slot >= len(idx) or idx[slot] != f:
                continue
            if (pid, stride) not in geom:
                geom[(pid, stride)] = fp.corner_qlab(snap, stride)
            om = float(snap.omega_of_loaded_frame(f))
            lo, hi = prod["meta"]["clim"][str(pid)]
            patches.append({"corners": fp.corners_at_omega(geom[(pid, stride)], om),
                            "cells": np.arcsinh(prod["arrays"][f"cells_p{pid}"][slot] / cof)})
            notes.append(f"panel {pid}: frame {f} @ ω {om:+.2f}°")
        top = max([np.arcsinh(max(h, 200.0) / cof) for _l, h in prod["meta"]["clim"].values()] or [1.0])
        self._recip_view.set_frame_patches(patches, clim=(0.0, float(top)), cmap=self._ov_patch_cmap.currentText())
        return ["Patches: " + "; ".join(notes)]

    def _store_report(self, name: str, report: dict):
        """Keep an advisory result (phase screen, panel alignment) with the analysis in the project."""
        from midas_gui.solve_cell.headless import _json_safe
        self._viz_products[name] = {"meta": {"inputs": {"kind": "report"}, "report": _json_safe(report)}}
        self._viz_unsaved.add(name)
        self._persist_viz()

    def _restore_reports(self):
        """Advisory results stored with the analysis (see _store_report / _snapshot_ingest)."""
        rep_of = lambda n: ((self._viz_products.get(n) or {}).get("meta") or {}).get("report")
        ph = rep_of("phase_screen")
        if ph is not None:
            self._phase_rows = [dict(r, UB=np.asarray(r["UB"], float)) if r.get("UB") is not None else dict(r)
                                for r in (ph.get("rows") or [])]
        al = rep_of("panel_alignment")
        if al is not None:
            al = dict(al)
            al["offsets"] = {int(k): float(v) for k, v in (al.get("offsets") or {}).items()}
            self._align_result = al
        tune = (self._sc_ingest_meta or {}).get("tune_suggestion")
        if tune is not None:
            self._tune_result = tune
            if getattr(self, "_tune_apply_btn", None) is not None:
                self._tune_apply_btn.setEnabled(True)

    def _persist_viz(self):
        """Store newly computed products in the open project (best-effort)."""
        path = self._project_path()
        if not path or not self._viz_unsaved:
            return
        try:
            for name in sorted(self._viz_unsaved):
                prod = self._viz_products[name]
                project.write_solve_cell_viz(path, name, meta=prod["meta"],
                                             tables=prod.get("tables"), arrays=prod.get("arrays"))
            self._log.append(f"Visualization data stored in project: {', '.join(sorted(self._viz_unsaved))}.")
            self._viz_unsaved.clear()
        except Exception as exc:        # the record may not be flushed yet; retried at the next flush
            self._log.append(f"Visualization data kept in memory only ({exc}).")

    def _refresh_diagnostics(self, *_args, force: bool = False):
        # Computing predictions is the slow part; only do it while the tab is shown.
        if not force and self._view_tabs.currentWidget() is not self._diag_view:
            return
        idx = self._current_domain_index()
        frames = self._frame_manifest()
        prod = self._domain_viz(idx) if idx is not None else None
        shapes = {pid: s.raw_shape for pid, s in self._ingest_snapshots().items()}
        self._diag_view.set_data(
            residuals=prod["tables"]["residuals"] if prod else None,
            predictions=prod["tables"]["predictions"] if prod else None,
            frames=frames, spots=self._spots_df, panel_shapes=shapes,
            label=self._domains[idx]["label"] if idx is not None else "")

    # Cycled per domain once more than one exists (_update_multidomain_plot) --
    # kept well clear of the legacy "#ff3030"/"#4da3ff" diamond/indexed colors.
    _DOMAIN_COLORS = ["#4da3ff", "#ffa94d", "#69db7c", "#da77f2",
                      "#ffd43b", "#63e6be", "#ff8787", "#91a7ff"]

    # Detector-view circle terminology: observed + unassigned = orange, observed +
    # assigned to a domain = green, predicted by a domain but absent = red.
    _DET_UNASSIGNED_COLOR = "#ffa94d"
    _DET_ASSIGNED_COLOR = "#38d9a9"
    _DET_MISSING_COLOR = "#ff4d4d"
    _DET_NEARBY_COLOR = "#ffd43b"      # predicted point with a not-assigned spot close by

    # Panel-map colour maps offered in the Overlays row (matplotlib names).
    _PATCH_CMAPS = ["viridis", "magma", "inferno", "plasma", "cividis", "turbo", "gray", "reverse_gray", "hot"]

    # Index into self._recip_size_mode -> PyVistaScatter3DView size mode.
    _RECIP_SIZE_MODES = [SIZE_MODE_EQUAL, SIZE_MODE_INTENSITY]

    def _update_multidomain_plot(self):
        """Kept for existing callers/tests -- delegates to the unified
        mode-aware redraw."""
        self._refresh_recip_view()

    def _unindexed_df(self):
        """The current 'unindexed/spurious' pool for display purposes:
        ``_leftover_df()`` once a diamond filter has produced a
        ``candidate_df``, else the whole ingested ``spots_df`` (nothing has
        been classified yet)."""
        if self._candidate_df is not None:
            return self._leftover_df()
        return self._spots_df

    @staticmethod
    def _xyz_cols(df):
        if df is None or len(df) == 0:
            return (np.empty(0), np.empty(0), np.empty(0))
        return (df["qsample_x"].to_numpy(), df["qsample_y"].to_numpy(), df["qsample_z"].to_numpy())

    @staticmethod
    def _panel_label(key) -> str:
        return "(single panel)" if key is None else solve_pipeline.panel_dir_name(key)

    def _display_spot_rows(self, include_hidden: bool = False):
        """Observed rows with stable ingest identity and optional fit data. Spots of a domain the
        user has hidden are left out unless ``include_hidden`` (lookups by id need them)."""
        rows = []
        def append(df, category, fit=None):
            if df is None:
                return
            fit = fit or {}
            for i, (idx, item) in enumerate(zip(df.index, df.to_dict("records"))):
                item["spot_id"] = item.get("spot_id", idx)
                item["category"] = category
                for key, values in fit.items():
                    if i < len(values):
                        item[key] = values[i]
                rows.append(item)
        if self._flagged_df is not None:
            append(self._flagged_df[self._flagged_df["is_diamond"]], "Diamond/gasket")
        if self._candidate_df is not None:
            for d in self._domains:
                if d.get("hidden") and not include_hidden:
                    continue
                append(self._candidate_df.loc[d["claimed_index"]],
                       f"{d['label']} ({d['method']})", d["result"].get("reflection_fit"))
        unindexed = self._unindexed_df()
        # Retain picking/identity while inspecting an ab-initio seed before
        # refinement has created the first durable domain.
        if (not self._domains and self._candidate_df is not None
                and self._ab_initio_raw is not None and self._ab_initio_raw.success):
            mask = self._ab_initio_raw.indexed_mask
            append(self._candidate_df.loc[mask], "Ab-initio indexed (unrefined)")
            unindexed = self._candidate_df.loc[~mask]
        append(unindexed, "Unindexed/spurious")
        return rows

    def _refresh_recip_view(self):
        rows = self._display_spot_rows()
        if getattr(self, "_volume_view", None) is not None:
            self._volume_view.set_spots(rows)
        if self._lattice_rows is not None:
            return self._show_lattice_points()
        self._spot_rows_by_id = {r["spot_id"]: r for r in rows}
        sig = tuple((d["label"], len(d["claimed_index"])) for d in self._domains)
        if sig != getattr(self, "_det_assign_sig", sig) and hasattr(self, "_spot_scatter"):
            self._det_assign_sig = sig
            self._refresh_detector_preview()           # recolour the detector circles
        self._det_assign_sig = sig
        show = self._recip_show_unindexed.isChecked()
        n_unindexed = sum(r["category"] == "Unindexed/spurious" for r in rows)
        visible = [r for r in rows if show or r["category"] != "Unindexed/spurious"]
        mode = self._recip_mode.currentIndex()
        buckets = {}
        for row in visible:
            key = row.get("panel_id") if mode == 0 else row["category"]
            buckets.setdefault(key, []).append(row)
        finite = [r["q_residual"] for r in visible if np.isfinite(r.get("q_residual", np.nan))]
        norm = Normalize(0, max(finite) if finite and max(finite) > 0 else 1)
        cmap = matplotlib.colormaps["viridis"]
        groups = []
        keys = sorted(buckets, key=lambda k: (k is None, k)) if mode == 0 else list(buckets)
        for i, key in enumerate(keys):
            bucket = buckets[key]
            xyz = tuple(np.array([r[c] for r in bucket]) for c in ("qsample_x", "qsample_y", "qsample_z"))
            label = self._panel_label(key) if mode == 0 else key
            color = self._DOMAIN_COLORS[i % len(self._DOMAIN_COLORS)]
            if mode != 0:
                domain_colors = {f"{d['label']} ({d['method']})": self._DOMAIN_COLORS[j % len(self._DOMAIN_COLORS)]
                                 for j, d in enumerate(self._domains)}
                color = {"Diamond/gasket": "#ff3030", "Unindexed/spurious": "#969696", **domain_colors}.get(key, color)
            if mode == 2:
                color = [cmap(norm(r["q_residual"])) if np.isfinite(r.get("q_residual", np.nan))
                         else (0.59, 0.59, 0.59, 1) for r in bucket]
            groups.append((xyz, color, label, bucket))
        self._recip_view.set_groups(
            groups, point_size=self._recip_point_size.value(),
            size_mode=self._RECIP_SIZE_MODES[self._recip_size_mode.currentIndex()])
        if mode == 2 and finite:
            self._recip_view.set_scalar_bar(
                "|q observed − q fitted| (Å⁻¹; 2π/d)", 0, norm.vmax)
        else:
            self._recip_view.clear_scalar_bar()
        self._recip_view.set_fitted_overlay(None, None)
        self._update_recip_selection()
        if mode == 0:
            lines = [f"{self._panel_label(k)}: {len(buckets[k])} spots" for k in keys]
            lines.append(f"Total: {len(visible)} spots")
            if not show and n_unindexed:
                lines.append(f"({n_unindexed} unindexed hidden)")
        else:
            lines = [f"{d['label']} ({d['method']}): {len(d['claimed_index'])} spots, a={d['result']['cell'][0]:.4g} Å"
                     + (" — hidden" if d.get("hidden") else "") for d in self._domains]
            if "Ab-initio indexed (unrefined)" in buckets:
                lines.append(f"Ab-initio indexed (unrefined): {len(buckets['Ab-initio indexed (unrefined)'])} spots")
            if self._flagged_df is not None:
                lines.append(f"Diamond/gasket: {int(self._flagged_df['is_diamond'].sum())} spots")
            lines.append(f"Unindexed: {n_unindexed} spots" + (" (hidden)" if not show else ""))
            if mode == 2:
                lines.append("Grey: no refined fit available" if finite else "Run refinement to obtain per-spot residuals; grey: no fit available")
        self._recip_stats.setText("\n".join(lines))

    def _show_lattice_points(self):
        """Lattice-points mode: the reciprocal view shows only the green/orange
        lattice points (observed spots hidden); unchecking restores the spot view."""
        rows = self._lattice_rows
        self._spot_rows_by_id = {r["spot_id"]: r for r in rows}
        groups = []
        for cat, color, label in (("observed", "#38d9a9", "predicted · observed"),
                                  ("recovered from raw frames", "#4dabf7", "predicted · recovered from raw frames"),
                                  ("spot nearby, flagged by material filter", "#ff6b6b",
                                   "predicted · spot flagged by material filter"),
                                  ("spot nearby, unassigned", "#ffd43b", "predicted · spot nearby, unassigned"),
                                  ("spot nearby, other domain", "#da77f2", "predicted · spot nearby, other domain"),
                                  ("systematically absent", "#868e96", "predicted · systematically absent"),
                                  ("not observed", "#ffa94d", "predicted · nothing there")):
            sel = [r for r in rows if r["category"] == f"Lattice point · {cat}"]
            xyz = tuple(np.array([r[c] for r in sel], float) for c in ("qsample_x", "qsample_y", "qsample_z"))
            groups.append((xyz, color, label, sel))
        self._recip_view.set_groups(groups, point_size=self._recip_point_size.value(), size_mode=SIZE_MODE_EQUAL)
        self._recip_view.clear_scalar_bar()
        self._recip_view.set_fitted_overlay(None, None)
        self._update_recip_selection()
        n = [len(g[3]) for g in groups]
        self._recip_stats.setText(
            f"Lattice points: {n[0]} observed (green), {n[1]} recovered from the raw frames by step 6 (blue), "
            f"{n[2]} spot flagged by the material filter (red), {n[3]} spot nearby but unassigned (yellow), "
            f"{n[4]} spot nearby in another domain (purple), {n[5]} systematically absent in the model's space "
            f"group (grey), {n[6]} nothing there (orange) — uncheck to return to the indexed spots")

    @staticmethod
    def _spot_description(row):
        """Always two lines: identity + detector position (ends at ``col``), then the
        indexing detail (hkl and residuals / the observed-spot match)."""
        loc = [f"panel: {row['panel_id']}" if "panel_id" in row else None,
               f"frame: {row['loaded_frame_idx']}" if "loaded_frame_idx" in row else
               ("frame: not loaded" if row.get("lattice") else None)]
        loc += [f"{label}: {row[key]:.5g}" for key, label in (("omega_deg", "ω (°)"), ("row", "row"), ("col", "col"))
                if key in row]
        if row.get("lattice"):
            head = [f"Lattice point · {row['category'].split(' · ')[1]}"]
            detail = [f"hkl: {tuple(row['hkl'])}"]
            if row["observed_spot_id"] is not None:
                detail.append(f"spot {row['observed_spot_id']} (predicted ω {row['pred_omega']:.5g}, "
                              f"row {row['pred_row']:.5g}, col {row['pred_col']:.5g})")
            elif row.get("nearby_spot_id") is not None:
                dr, dc, do = row["nearby_delta"]
                detail.append(f"spot {row['nearby_spot_id']} ({row['nearby_owner']}) is nearby: "
                              f"Δrow {dr:+.1f}, Δcol {dc:+.1f} px, Δω {do:+.2f}° from the prediction")
            if row.get("ref_hkl") is not None:
                detail.append(f"model hkl {tuple(row['ref_hkl'])}" + (" (space-group absent)" if row.get("sg_absent") else ""))
            if row.get("recover_status"):
                isg = row.get("recover_isig")
                detail.append(f"step 6: {row['recover_status']}" + (f", I/σ {isg:.1f}" if isg == isg and isg is not None else ""))
        else:
            head = [f"Spot {row['spot_id']}", row["category"]]
            detail = []
            if "hkl" in row:
                detail = [f"hkl: {tuple(row['hkl'])}", f"Δq: {row['q_residual']:.5g} Å⁻¹ (2π/d)",
                          f"Δhkl: {row['hkl_residual']:.5g}"]
        return " | ".join(head + [x for x in loc if x]) + "\n" + (" | ".join(detail) if detail else "hkl: —")

    def _on_recip_spot_hovered(self, spot_id):
        row = self._spot_rows_by_id.get(spot_id) if spot_id is not None else None
        if row is None:
            row = self._spot_rows_by_id.get(self._selected_spot_id)
        self._spot_details.setText(self._spot_description(row) if row else
                                   "Hover a spot for details; click to select.")

    def _on_recip_spot_clicked(self, spot_id):
        if spot_id is not None:
            self._select_spot(spot_id)

    def _row_for(self, spot_id) -> Optional[dict]:
        """Selectable row by id: an observed spot, a lattice point, or a missing peak."""
        row = self._spot_rows_by_id.get(spot_id)
        if row is None and isinstance(spot_id, str) and spot_id.startswith("miss:"):
            row = next((r for r in self._missing_peak_rows() if r["spot_id"] == spot_id), None)
        return row

    def _update_recip_selection(self):
        """Change only the selection marker; leave the scene/camera intact."""
        row = self._row_for(self._selected_spot_id)
        if row is not None and (row["category"] == "Unindexed/spurious"
                                and not self._recip_show_unindexed.isChecked()):
            row = None
        self._recip_view.set_selected(row)

    def _cached_residual_for(self, spot_id) -> Optional[dict]:
        """Observed−predicted record of a spot from any cached domain product."""
        for name, prod in self._viz_products.items():
            if name.endswith("_predictions"):
                res = prod["tables"]["residuals"]
                hit = res[res.spot_id == spot_id] if len(res) else res
                if len(hit):
                    return hit.iloc[0].to_dict()
        return None

    # ── domain comparison (V13) ─────────────────────────────────────
    def _comparison_entries(self) -> list:
        return domain_compare.entries_from_state(self._domains, self._ab_initio_raw, self._candidate_df)

    def _comparison_product(self, entries: list) -> dict:
        """Cached comparison if every lattice's UB fingerprint still matches, else recomputed."""
        want = {e["key"]: viz_products.ub_fingerprint(e["UB"]) for e in entries}
        prod = self._viz_products.get("domain_comparison")
        if prod is not None and prod["meta"]["inputs"].get("entries") == want:
            return prod
        prod = viz_products.build_domain_comparison(self._domains, self._ab_initio_raw, self._candidate_df)
        self._viz_products["domain_comparison"] = prod
        self._viz_unsaved.add("domain_comparison")
        return prod

    def _refresh_compare(self, *_args):
        if self._view_tabs.currentWidget() is not self._compare_view:
            return
        entries = self._comparison_entries() if self._candidate_df is not None else []
        if not entries:
            self._compare_view.set_data([], None, None, lambda k: ([], None))
            return
        prod = self._comparison_product(entries)
        fps = prod["meta"]["inputs"]["entries"]
        rev = self._viz_products.get("domain_review")
        reviews = {}
        if rev is not None:
            for r in rev["tables"]["reviews"].itertuples(index=False):
                if fps.get(r.a) == r.fp_a and fps.get(r.b) == r.fp_b:      # stale reviews are ignored
                    reviews[(r.a, r.b)] = r.conclusion
        by_key = {e["key"]: e for e in entries}

        def scene(key):
            e = by_key[key]
            df = self._candidate_df.loc[e["claimed_index"]]
            groups = []
            for k, (pid, g) in enumerate(df.groupby("panel_id")):
                rows = g.to_dict("records")
                groups.append((tuple(g[c].to_numpy() for c in ("qsample_x", "qsample_y", "qsample_z")),
                               self._DOMAIN_COLORS[k % len(self._DOMAIN_COLORS)], self._panel_label(pid), rows))
            return groups, e["UB"]

        self._compare_view.set_data(entries, prod["tables"], reviews, scene)
        self._persist_viz()

    def _on_compare_review(self, a: str, b: str, conclusion: str):
        """Store the reviewer's call (never touches claims) with the fingerprints it applies to."""
        fps = self._viz_products["domain_comparison"]["meta"]["inputs"]["entries"]
        old = self._viz_products.get("domain_review")
        rows = [] if old is None else [r._asdict() for r in old["tables"]["reviews"].itertuples(index=False)
                                       if (r.a, r.b) != (a, b)]
        if conclusion:
            from datetime import datetime, timezone
            rows.append({"a": a, "b": b, "fp_a": fps[a], "fp_b": fps[b], "conclusion": conclusion,
                         "reviewed_utc": datetime.now(timezone.utc).isoformat()})
        df = pd.DataFrame(rows, columns=["a", "b", "fp_a", "fp_b", "conclusion", "reviewed_utc"])
        self._viz_products["domain_review"] = {"meta": {"inputs": {"kind": "review"},
                                                        "note": "reviewer conclusions; do not change domain claims"},
                                               "tables": {"reviews": df}}
        self._viz_unsaved.add("domain_review")
        self._persist_viz()

    def _refresh_contamination(self, *_args):
        if self._view_tabs.currentWidget() is not self._contam_view:
            return
        snaps = self._ingest_snapshots()
        summ = (self._sc_stage_meta.get("diamond") or {}).get("summary") or {}
        wl = next(iter(snaps.values())).wavelength_A if snaps else None
        mats = summ.get("materials")
        if mats is None:                       # a record saved before the multi-material filter
            fields = (self._sc_stage_meta.get("diamond") or {}).get("fields") or {}
            a = float(summ.get("diamond_a_angstrom", fields.get("diamond_a", 3.5667)))
            mats = [material_filter.preset("Diamond", cell=(a, a, a, 90.0, 90.0, 90.0),
                                           tol_deg=float(summ.get("tolerance_deg", fields.get("contam_tol", 0.07)))).to_dict()]
        self._contam_view.set_data(self._flagged_df if summ.get("enabled", True) else None, wl, materials=mats)
        self._contam_view.select_spot(self._selected_spot_id)

    def _update_inspector(self):
        row = self._row_for(self._selected_spot_id)
        if row is not None and row.get("lattice"):
            row = None                       # lattice points have no shoebox/residual record
        self._inspector.show_spot(row, self._cached_residual_for(self._selected_spot_id) if row else None)

    def _inspector_omega_of(self, panel_id, loaded_idx):
        snap = self._ingest_snapshots().get(int(panel_id))
        return snap.omega_of_loaded_frame(loaded_idx) if snap else np.asarray(loaded_idx, float)

    def _show_cached_shoeboxes(self):
        prod = self._viz_products.get("spot_shoeboxes")
        if prod is None:
            self._inspector.set_cache(None, None, self._inspector_omega_of)
        else:
            self._inspector.set_cache(prod["arrays"], prod["tables"]["index"], self._inspector_omega_of)

    def _select_spot(self, spot_id):
        self._selected_spot_id = spot_id
        row = self._row_for(spot_id)
        if row:
            self._spot_details.setText(self._spot_description(row))
        self._show_detector_btn.setEnabled(row is not None and "loaded_frame_idx" in row)
        if row and self._ov_patch.isChecked() and np.isfinite(row.get("omega_deg", np.nan)):
            self._ov_omega.setValue(int(round(row["omega_deg"] * 10)))   # patch and centroid at the spot's own omega
        self._update_recip_selection()
        self._sync_detector_to_spot(row, explain=False)   # Detector view follows the click
        self._update_inspector()
        if self._view_tabs.currentWidget() is self._contam_view and not (row or {}).get("lattice"):
            self._contam_view.select_spot(spot_id)
        self._refresh_detector_preview()

    def _sync_detector_to_spot(self, row, *, explain: bool) -> bool:
        """Point the Detector view's panel + frame at ``row``'s source. Returns
        whether the frame is loaded; ``explain`` reports why not in the details line."""
        if row is None or "loaded_frame_idx" not in row:
            return False
        pid = row.get("panel_id")
        if pid is not None:
            panel = self._panels.get(int(pid))
            if panel is None:
                if explain:
                    self._spot_details.setText("Source panel is no longer loaded.")
                return False
            self._panel_tabs.setCurrentWidget(panel)
        panel = self._active_panel()
        frame = int(row["loaded_frame_idx"])
        if panel is None or not 0 <= frame < panel.loader.n_frames():
            if explain:
                self._spot_details.setText("Source frame is not loaded; load this panel's original data to navigate.")
            return False
        if self._det_stage.currentIndex() in (0, 1) and panel.loader.frame_index() != frame:
            panel.loader.set_frame(frame)
        return True

    def _show_selected_on_detector(self):
        row = self._row_for(self._selected_spot_id)
        if row is None or "loaded_frame_idx" not in row:
            return
        if self._sync_detector_to_spot(row, explain=True):
            self._det_stage.setCurrentIndex(0)
            self._refresh_detector_preview()
            self._view_tabs.setCurrentIndex(1)

    def _on_detector_spot_clicked(self, _scatter, points, _event):
        if points:
            self._select_spot(points[0].data())

    def _build_detector_tab(self):
        """Shows the active panel's actual 2-D detector frame at a chosen
        ingest processing stage -- Raw/Corrected read live from the panel's
        ``DataLoaderPanel`` (no Ingest run needed). Calculated background/Mask
        show what Ingest captured into its ``preview`` result (see
        ``pipeline._stage_ingest``): a single frame (``preview_frame_index``,
        held because keeping the whole subtracted stack around on the GUI
        side would reintroduce the memory pressure the ingest-performance
        fixes just removed) and a max-over-rotation projection (one 2-D
        reduction over the stack ``choose_sectors`` already fully
        materializes internally, so it costs nothing extra to compute before
        that stack is discarded). The max projection is the one actually
        worth looking at to judge the background model -- a real reflection
        only satisfies the diffraction condition for a handful of frames out
        of hundreds, so the single-frame view is almost always near-empty
        even when the subtraction worked correctly (confirmed on real
        Ge-oP32 c1 data, see DECISIONS)."""
        tab = QtWidgets.QWidget()
        dv = QtWidgets.QVBoxLayout(tab); dv.setContentsMargins(4, 4, 4, 4); dv.setSpacing(4)

        toolbar = QtWidgets.QHBoxLayout()
        toolbar.addWidget(QtWidgets.QLabel("Stage:"))
        self._det_stage = QtWidgets.QComboBox()
        self._det_stage.addItems([
            "Raw", "Corrected", "Background corrected (after ingest)",
            "Max projected (after ingest)",
            "Mask",
        ])
        self._det_stage.setToolTip(
            "Raw/Corrected update live from this panel's loaded data and "
            "dark/bright/background fields, no Ingest run needed. The "
            "single-frame Background corrected view is usually near-empty "
            "-- a real reflection only satisfies the diffraction condition "
            "for a handful of frames out of hundreds -- so prefer the Max "
            "projected view to actually judge whether the background "
            "model worked. Both (and Mask) show what the last Ingest run "
            "captured; the single-frame one uses the frame index from the "
            "scrub bar below at the moment Run Ingest was clicked.")
        self._det_stage.currentIndexChanged.connect(self._refresh_detector_preview)
        toolbar.addWidget(self._det_stage)
        show_recip_btn = QtWidgets.QPushButton("Show reciprocal selection")
        show_recip_btn.clicked.connect(lambda: self._view_tabs.setCurrentIndex(0))
        toolbar.addWidget(show_recip_btn)
        toolbar.addStretch(1)
        dv.addLayout(toolbar)

        self._det_view = ImageViewer(title="")
        # Open circles (no fill) marking ingest-identified spot positions --
        # updated by _update_spot_overlay, never rebuilt (unlike
        # tab_calibrate.py's _draw_rings, there is only ever one overlay
        # item here, so setData() in place is simpler than clear/rebuild).
        self._spot_scatter = pg.ScatterPlotItem(
            pen=pg.mkPen(self._DET_UNASSIGNED_COLOR, width=2), brush=None, size=16, symbol="o")
        self._spot_scatter.sigClicked.connect(self._on_detector_spot_clicked)
        self._det_view._iv.addItem(self._spot_scatter)
        # Lattice-point markers (green observed / orange not observed) replace the
        # spot circles while "lattice points" is checked on the Reciprocal tab.
        self._lattice_scatter = pg.ScatterPlotItem(brush=None, size=16, symbol="o")
        self._lattice_scatter.sigClicked.connect(self._on_detector_spot_clicked)
        self._det_view._iv.addItem(self._lattice_scatter)
        self._det_selected = pg.ScatterPlotItem(pen=pg.mkPen("#ff00cc", width=3), brush=None, size=24)
        self._det_view._iv.addItem(self._det_selected)
        dv.addWidget(self._det_view, stretch=1)
        dv.addWidget(self._build_detector_scrub_bar())
        self._view_tabs.addTab(tab, "Detector")

    def _build_detector_scrub_bar(self) -> QtWidgets.QWidget:
        """Same ◀/▶/slider convention as ``tab_view.py``/``tab_calibrate.py``'s
        local ``_build_frame_scrub_bar`` (``objectName`` ``frameNavBtn``/
        ``frameNavSlider``, styled app-wide in ``style.py``)."""
        bar = QtWidgets.QWidget()
        hl = QtWidgets.QHBoxLayout(bar); hl.setContentsMargins(0, 0, 0, 0); hl.setSpacing(4)
        prev_btn = QtWidgets.QToolButton(); prev_btn.setObjectName("frameNavBtn")
        prev_btn.setText("◀"); prev_btn.clicked.connect(lambda: self._step_detector_frame(-1))
        self._det_slider = QtWidgets.QSlider(QtCore.Qt.Horizontal)
        self._det_slider.setObjectName("frameNavSlider")
        self._det_slider.valueChanged.connect(self._on_detector_slider_changed)
        next_btn = QtWidgets.QToolButton(); next_btn.setObjectName("frameNavBtn")
        next_btn.setText("▶"); next_btn.clicked.connect(lambda: self._step_detector_frame(1))
        self._det_frame_lbl = QtWidgets.QLabel("—")
        self._det_frame_lbl.setStyleSheet(f"color:{S.MUTED};font-size:11px")
        hl.addWidget(prev_btn); hl.addWidget(self._det_slider, stretch=1); hl.addWidget(next_btn)
        hl.addWidget(self._det_frame_lbl)
        return bar

    def _step_detector_frame(self, delta: int):
        self._det_slider.setValue(self._det_slider.value() + delta)

    def _on_detector_slider_changed(self, i: int):
        if self._det_stage.currentIndex() in (0, 1):   # Raw / Corrected
            panel = self._active_panel()
            if panel is not None:
                panel.loader.set_frame(i)
        self._refresh_detector_preview()

    def _refresh_detector_preview(self, *_args):
        panel = self._active_panel()
        if panel is None:
            return
        stage = self._det_stage.currentIndex()
        if stage in (0, 1):
            n = panel.loader.n_frames()
            self._det_slider.setEnabled(n > 1)
            self._det_slider.blockSignals(True)
            self._det_slider.setRange(0, max(n - 1, 0))
            self._det_slider.setValue(panel.loader.frame_index())
            self._det_slider.blockSignals(False)
            frame = panel.loader.current_frame()
            if frame is not None and stage == 1:
                frame = panel.loader.corrected(frame)
            self._det_frame_lbl.setText(f"frame {panel.loader.frame_index()}/{max(n - 1, 0)}"
                                        if n else "no data loaded")
            self._set_detector_image(frame, stage)
            self._update_spot_overlay(stage, panel.loader.frame_index() if n else None)
        else:
            self._det_slider.setEnabled(False)
            pid = self._active_panel_id()
            preview = self._ingest_preview_by_panel.get(pid) if pid is not None else None
            if preview is None:
                preview = self._ingest_preview   # legacy single-value fallback
            if preview is None:
                self._det_frame_lbl.setText("Run Ingest to populate")
                self._set_detector_image(None, stage)
                self._update_spot_overlay(stage, None)
                return
            # Keys fill in progressively while Ingest is still running (see
            # _on_ingest_step) -- a selected stage not computed yet just
            # leaves the previous image up with a "not available yet" label,
            # same as _set_detector_image(None, ...) already does for Raw/
            # Corrected before any data is loaded.
            if stage == 2:
                arr = preview.get("background_subtracted")
                self._det_frame_lbl.setText(
                    f"frame {preview['frame_index']} of the kept stack, from the last Ingest run "
                    "-- a single frame is usually near-empty, see the max-projection view"
                    if arr is not None else "not available yet -- Ingest still running")
            elif stage == 3:
                arr = preview.get("background_subtracted_max_projection")
                self._det_frame_lbl.setText(
                    "max over every kept/live frame, from the last Ingest run"
                    if arr is not None else "not available yet -- Ingest still running")
            else:
                mask_arr = preview.get("mask")
                arr = mask_arr.astype(np.float32) if mask_arr is not None else None
                self._det_frame_lbl.setText(
                    "detector mask, from the last Ingest run"
                    if arr is not None else "not available yet -- Ingest still running")
            self._set_detector_image(arr, stage)
            self._update_spot_overlay(stage, preview.get("loaded_frame_index"))

    def _update_spot_overlay(self, stage: int, current_loaded_idx: Optional[int]):
        """Circle ingest-identified spots (``self._spots_df``) on the frame
        closest to each spot's blob centroid -- see ``loaded_frame_idx``,
        added to ``spots_df`` by ``pipeline._stage_ingest`` precisely for
        this. Raw/Corrected/the single-frame background preview all compare
        against one ``current_loaded_idx`` (the ORIGINALLY loaded-stack frame
        index); the max-over-rotation projection shows every spot since it
        already collapses the whole rotation into one image; the mask has no
        frame to match against at all."""
        self._det_selected.setData([])
        self._lattice_scatter.setData([])
        if self._lattice_rows is not None:
            self._update_lattice_overlay(stage, current_loaded_idx, self._lattice_rows)
            self._spot_scatter.setData([])
            return
        self._update_observed_overlay(stage, current_loaded_idx)
        self._update_lattice_overlay(stage, current_loaded_idx, self._missing_peak_rows())

    def _update_observed_overlay(self, stage: int, current_loaded_idx: Optional[int]):
        df = self._spots_df
        if df is None or len(df) == 0 or "loaded_frame_idx" not in df.columns:
            self._spot_scatter.setData([])
            return
        if "panel_id" in df.columns:
            # Pooled ingest: row/col are per-panel pixel coordinates, so only
            # the ACTIVE panel's own spots belong on its detector frame.
            df = df[df["panel_id"] == self._active_panel_id()]
        hidden_ids = self._hidden_spot_ids()
        if hidden_ids and "spot_id" in df.columns:
            df = df[~df["spot_id"].isin(hidden_ids)]
        if stage == 3:
            sel = df
        elif stage in (0, 1, 2):
            if current_loaded_idx is None:
                self._spot_scatter.setData([])
                return
            sel = df[df["loaded_frame_idx"] == current_loaded_idx]
        else:
            self._spot_scatter.setData([])
            return
        if len(sel) == 0:
            self._spot_scatter.setData([])
        else:
            ids = sel["spot_id"].to_numpy() if "spot_id" in sel else sel.index.to_numpy()
            self._spot_scatter.setData(x=sel["col"].to_numpy(), y=sel["row"].to_numpy(), data=ids,
                                       pen=self._detector_spot_pens(ids))
            selected = sel[np.asarray(ids) == self._selected_spot_id]
            if len(selected):
                self._det_selected.setData(x=selected["col"].to_numpy(), y=selected["row"].to_numpy())
            if stage != 3:
                self._det_frame_lbl.setText(f"{self._det_frame_lbl.text()} — {len(sel)} spot(s)")

    def _assigned_spot_ids(self) -> set:
        """Ids of every spot claimed by a refined domain."""
        out = set()
        if self._candidate_df is not None:
            for d in self._domains:
                sub = self._candidate_df.loc[d["claimed_index"]]
                out.update(sub["spot_id"] if "spot_id" in sub else sub.index)
        return out

    def _detector_spot_pens(self, ids) -> list:
        assigned = self._assigned_spot_ids()
        return [pg.mkPen(self._DET_ASSIGNED_COLOR if sid in assigned else self._DET_UNASSIGNED_COLOR, width=2)
                for sid in ids]

    def _missing_peak_rows(self) -> list:
        """Peaks a refined domain predicts on a panel (inside the scan) with no assigned
        spot, over all domains; cached per domain set. Ids are ``miss:<domain>:<n>``."""
        sig = tuple((d["label"], len(d["claimed_index"]), viz_products.ub_fingerprint(d["result"]["UB"]))
                    for d in self._domains if d["result"].get("UB") is not None and not d.get("hidden"))
        if sig != self._missing_sig:
            rows = []
            for j, d in enumerate(self._domains):
                if d["result"].get("UB") is not None and not d.get("hidden"):
                    got = self._lattice_point_rows(j, [], prefix=f"miss:{j}")
                    rows += [r for r in (got or []) if r["observed_spot_id"] is None]
            self._missing_sig, self._missing_rows = sig, rows
        return self._missing_rows

    def _update_lattice_overlay(self, stage: int, current_loaded_idx: Optional[int], rows: list):
        """Lattice points of the active panel on the detector: at the current frame for
        Raw/Corrected/Background, every frame on the max projection (same rule as spots)."""
        pid = self._active_panel_id()
        sel = [r for r in rows if r["panel_id"] == pid and "loaded_frame_idx" in r
               and (stage == 3 or (stage in (0, 1, 2) and r["loaded_frame_idx"] == current_loaded_idx))]
        if not sel:
            return
        def _pen(r):
            if r["observed_spot_id"] is not None:
                return pg.mkPen(self._DET_ASSIGNED_COLOR, width=2)
            if r.get("nearby_spot_id") is not None:
                return pg.mkPen(self._DET_NEARBY_COLOR, width=2)
            return pg.mkPen(self._DET_MISSING_COLOR, width=2)
        pens = [_pen(r) for r in sel]
        self._lattice_scatter.setData(x=[r["col"] for r in sel], y=[r["row"] for r in sel],
                                      data=[r["spot_id"] for r in sel], pen=pens)
        chosen = [r for r in sel if r["spot_id"] == self._selected_spot_id]
        if chosen:
            self._det_selected.setData(x=[chosen[0]["col"]], y=[chosen[0]["row"]])
        if stage != 3:
            self._det_frame_lbl.setText(f"{self._det_frame_lbl.text()} — {len(sel)} "
                                        f"{'predicted' if self._lattice_rows is not None else 'missing'}")

    def _set_detector_image(self, frame, stage: int):
        """``autorange`` (pan/zoom) only resets when the frame *shape*
        changes -- switching Stage combo entries alone (e.g. Raw <-> Corrected,
        same detector, same zoom) must not reset the view the user zoomed
        into. ``reset_levels`` (color window) still resets per-stage, since
        Calculated background/Mask carry a genuinely different data range
        than Raw/Corrected and a stale color window would just look blank."""
        shape = None if frame is None else tuple(frame.shape)
        zoom_fresh = shape != self._det_view_shape
        framed_for = (shape, stage)
        levels_fresh = framed_for != self._det_view_framed_for
        if frame is not None:
            self._det_view.set_raw_frame(frame, None, autorange=zoom_fresh, reset_levels=levels_fresh)
        self._det_view_shape = shape
        self._det_view_framed_for = framed_for

    # ── panel management ───────────────────────────────────────────

    @property
    def _next_panel_id(self) -> int:
        return self._panel_tabs.count() + 1

    def _add_panel(self) -> PanelCard:
        """Append a panel. Its number is its id and is always the next one in
        the 1, 2, 3, … sequence."""
        card = PanelCard(self._panel_tabs.count() + 1)
        card._agent_mode = self._agent_mode
        # Live-refresh the Detector tab (Raw/Corrected only) as this panel's
        # data/frame-index or dark/bright/background/mask fields change --
        # same signals tab_batch.py's own Detector view refreshes from.
        card.loader.dataChanged.connect(self._refresh_detector_preview)
        card.loader.fieldsChanged.connect(self._refresh_detector_preview)
        card.calibrationClicked.connect(self._show_calibrations)
        idx = self._panel_tabs.addWidget(card)
        self._panels[idx + 1] = card
        self._panel_ribbon.set_count(self._panel_tabs.count())
        self._panel_tabs.setCurrentIndex(idx)
        self._panel_ribbon.set_current(idx)
        return card

    def _on_ribbon_selected(self, index: int):
        if 0 <= index < self._panel_tabs.count():
            self._panel_tabs.setCurrentIndex(index)

    def _close_panel_tab(self, index: int):
        """Remove panel number ``index + 1``; later panels shift down so the
        numbering stays 1, 2, 3, …. Shifting changes their ids, which the
        spot table and previews are keyed by, so an existing ingest is
        discarded in that case (after asking)."""
        n = self._panel_tabs.count()
        if n <= 1:
            self._warn_or_record("Solve Cell", "At least one panel is required.")
            return
        shifts = index < n - 1
        if shifts and self._spots_df is not None and self._agent_mode:
            self._warn_or_record(
                "Remove panel",
                f"Removing panel {index + 1} renumbers the later panels, which invalidates "
                "the current ingest results (spots, domains); remove the last panel instead, "
                "or re-run ingest after removal is not possible without discarding them.")
            return
        if shifts and self._spots_df is not None:
            resp = QtWidgets.QMessageBox.question(
                self, "Remove panel",
                f"Removing panel {index + 1} renumbers the later panels, which "
                "invalidates the current ingest results (spots, domains). "
                "Discard them and remove the panel?",
                QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No, QtWidgets.QMessageBox.No)
            if resp != QtWidgets.QMessageBox.Yes:
                return
        card = self._panel_tabs.widget(index)
        self._panel_tabs.removeWidget(card)
        card.deleteLater()
        self._panels = {}
        for i in range(self._panel_tabs.count()):
            c = self._panel_tabs.widget(i)
            c.set_panel_id(i + 1)
            self._panels[i + 1] = c
        if shifts:
            self._ingest_preview_by_panel.clear()
            self._ingest_preview = None
            self._spots_df = None
            self._reset_ingest_results()
            self._ingest_status.setText("")
            self._diamond_btn.setEnabled(False)
            self._refresh_recip_view()
        else:
            self._ingest_preview_by_panel.pop(index + 1, None)
        self._panel_ribbon.set_count(self._panel_tabs.count())
        self._panel_ribbon.set_current(self._panel_tabs.currentIndex())
        self._refresh_detector_preview()

    def _show_calibrations(self, selected_panel_id: int = 0):
        """Popup listing every panel's loaded calibration parameters."""
        cols = [(pid, c.calibration_summary()) for pid, c in sorted(self._panels.items())]
        dlg = QtWidgets.QDialog(self)
        dlg.setWindowTitle("Loaded calibrations")
        dv = QtWidgets.QVBoxLayout(dlg)
        labels = []
        for _pid, rows in cols:
            for lab, _v in rows or []:
                if lab != "note" and lab not in labels:
                    labels.append(lab)
        notes = {pid: [v for lab, v in (rows or []) if lab == "note"] for pid, rows in cols}
        table = QtWidgets.QTableWidget(len(labels), len(cols))
        table.setHorizontalHeaderLabels([f"Panel {pid}" for pid, _ in cols])
        table.setVerticalHeaderLabels(labels)
        for c, (_pid, rows) in enumerate(cols):
            vals = dict(rows or [])
            for r, lab in enumerate(labels):
                text = vals.get(lab, "—") if rows else ("no calibration loaded" if r == 0 else "")
                table.setItem(r, c, QtWidgets.QTableWidgetItem(text))
        table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        table.resizeColumnsToContents()
        dv.addWidget(table)
        lines = [f"Panel {pid}: {n}" for pid, ns in notes.items() for n in ns]
        if lines:
            nl = QtWidgets.QLabel("\n".join(lines))
            nl.setWordWrap(True); nl.setStyleSheet(f"color:{S.MUTED};font-size:11px")
            dv.addWidget(nl)
        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Close)
        bb.rejected.connect(dlg.reject)
        dv.addWidget(bb)
        if selected_panel_id and 1 <= selected_panel_id <= len(cols):
            table.selectColumn(selected_panel_id - 1)
        dlg.resize(min(900, 160 + 170 * len(cols)), 420)
        dlg.exec_()

    ABOUT_TEXT = (
        "Solve Cell determines an unknown crystal lattice from raw diffraction "
        "frames. For each detector panel you load a calibration file, the raw "
        "frames (with optional dark, bright, background and mask), and the "
        "frame-to-omega mapping. Run Ingest finds diffraction spots in every "
        "frame and converts them to reciprocal-space g-vectors using each "
        "panel's own geometry; with more than one panel ready, the panels are "
        "ingested independently and their g-vectors are pooled. The diamond "
        "filter then removes spots from the diamond anvils, ab-initio indexing "
        "searches for a lattice that explains the remaining spots, and the "
        "refinement step fits that lattice freely to the data. Index Remaining "
        "Spots repeats the search on whatever is left, so several crystal "
        "domains in one sample can be solved one after another. The Detector, "
        "Reciprocal, Diagnostics, Volume, Inspector, Contamination and Compare "
        "views help you check each stage. This tab is a work in progress.")

    def show_about(self):
        box = QtWidgets.QMessageBox(self)
        box.setWindowTitle("About Solve Cell")
        box.setIcon(QtWidgets.QMessageBox.NoIcon)
        box.setTextFormat(QtCore.Qt.PlainText)
        box.setText(self.ABOUT_TEXT)
        box.exec_()

    def _active_panel(self) -> PanelCard:
        return self._panel_tabs.currentWidget()

    def _active_panel_id(self) -> Optional[int]:
        panel = self._active_panel()
        return next((pid for pid, c in self._panels.items() if c is panel), None)

    # ── project context (FAIR provenance) ──────────────────────────

    def set_project_context(self, ctx):
        self._project_ctx = ctx

    # ── helpers ─────────────────────────────────────────────────────

    def _browse_project_dir(self):
        d = QtWidgets.QFileDialog.getExistingDirectory(self, "Solve Cell project folder")
        if d:
            self._proj_ed.setText(d)

    def _project_dir(self) -> Optional[Path]:
        text = self._proj_ed.text().strip()
        return Path(text) if text else None

    def _geometry_cfg(self) -> dict:
        return self._active_panel().geometry_cfg()

    _STAGE_KEYS = {"Ingest": "ingest", "Material filter": "diamond", "Diamond filter": "diamond", "Ab-initio index": "index",
                   "Index": "index", "Refine": "refine", "Index remaining spots": "index_remaining",
                   "Suggest parameters": "tune", "Identify phase": "phase", "Align panels": "align"}

    def _on_stage_fail(self, stage_label: str, msg: str, btn: QtWidgets.QPushButton):
        btn.setEnabled(True)
        self._prog.setVisible(False)
        if self._agent_mode:
            self._log.append("\nERROR:\n" + msg)
        else:
            show_error(self, f"Solve Cell: {stage_label} failed", msg, log=self._log, log_prefix="\nERROR:\n")
        self._finish_stage(self._STAGE_KEYS.get(stage_label, stage_label), ok=False, error=msg)

    # ── GUI state (project save/restore) ───────────────────────────

    def _stage_fields(self) -> dict:
        """Every stage parameter as a JSON-able dict: the plain widgets plus the
        material filter's dynamic state (its materials list is not a widget map)."""
        out = widgets_to_dict(self._stage_state_widgets())
        out["material_filter"] = self._material_panel.get_state()
        return out

    def _apply_stage_fields(self, fields: dict):
        apply_dict_to_widgets(self._stage_state_widgets(), fields or {})
        mf_state = (fields or {}).get("material_filter")
        if mf_state is None and ("diamond_a" in (fields or {}) or "contam_tol" in (fields or {})):
            # a project saved before the multi-material filter: its single diamond entry
            a = float(fields.get("diamond_a", 3.5667))
            mf_state = {"enabled": True, "materials": [material_filter.preset(
                "Diamond", cell=(a, a, a, 90.0, 90.0, 90.0),
                tol_deg=float(fields.get("contam_tol", solve_pipeline.CONTAM_TOL_DEG_DEFAULT))).to_dict()]}
        if mf_state is not None:
            self._material_panel.set_state(mf_state)

    def _apply_compute(self) -> None:
        """Push the Device / CPUs choice to ``solve_cell.accel`` (process-wide, read by every stage)."""
        from midas_gui.solve_cell import accel
        try:
            accel.configure({"device": self._compute_device.currentText(),
                             "workers": int(self._ingest_max_workers.value())})
        except ValueError:
            pass

    def _stage_state_widgets(self) -> dict:
        widgets = {
            "proj_dir": self._proj_ed,
            "low_count": self._low_count, "mask_grow": self._mask_grow,
            "blob_thresh": self._blob_thresh, "blob_minvol": self._blob_minvol,
            "blob_minframes": self._blob_minframes,
            "split_ratio": self._split_ratio, "gap_bridge": self._gap_bridge,
            "gap_bridge_on": self._gap_bridge_on, "ingest_max_workers": self._ingest_max_workers,
            "compute_device": self._compute_device,
            "sector_candidates": self._sector_candidates_ed,
            "sigma_g": self._sigma_g, "min_refl": self._min_refl, "tol_override": self._tol_override,
            "index_method": self._index_method, "leftover_method": self._leftover_method,
        }
        for prefix, ks in (("ks3", self._ks3), ("ks5", self._ks5)):
            for key in ("a", "b", "c", "alpha", "beta", "gamma", "sg", "n_search", "tol", "min_accept"):
                widgets[f"{prefix}_{key}"] = ks[key]
        return widgets

    def get_state(self) -> dict:
        """Panel configuration + stage parameters only. Like every other
        tab's project save (see ``MainWindow._apply_workspace_state``'s own
        docstring), Ingest/Diamond filter/Ab-initio/Refine results are not
        recomputed on restore -- their inputs are restored so a single click
        of each stage's own Run button reproduces them."""
        active_id = self._active_panel_id()
        return {
            "fields": self._stage_fields(),
            "panels": {str(pid): card.get_state() for pid, card in self._panels.items()},
            "active_panel": active_id,
            "next_panel_id": self._next_panel_id,
        }

    def set_state(self, state: dict):
        if not state:
            return
        self._apply_stage_fields(state.get("fields", {}))
        panels_state = state.get("panels") or {}
        if panels_state:
            for card in list(self._panels.values()):
                self._panel_tabs.removeWidget(card)
                card.deleteLater()
            self._panels.clear()
            # Panels are numbered 1..N in order; a project saved with gaps in
            # its ids is renumbered by rank (active_panel follows below).
            saved_ids = sorted(int(k) for k in panels_state)
            for pid in saved_ids:
                self._add_panel().set_state(panels_state[str(pid)])
        else:
            saved_ids = []
        active = state.get("active_panel")
        if active is not None and saved_ids and int(active) in saved_ids:
            self._panel_tabs.setCurrentIndex(saved_ids.index(int(active)))
        elif active is not None and not saved_ids and int(active) in self._panels:
            self._panel_tabs.setCurrentIndex(int(active) - 1)
        self._refresh_detector_preview()

    # ── stage 1: ingest ─────────────────────────────────────────────

    def _sector_candidates_cfg(self) -> tuple:
        text = self._sector_candidates_ed.text().strip()
        try:
            vals = tuple(int(x.strip()) for x in text.split(",") if x.strip())
        except ValueError:
            vals = ()
        return vals if vals else solve_pipeline.SECTOR_CANDIDATES_DEFAULT

    def _panel_ingest_cfg(self, panel: "PanelCard", panel_dir: Optional[Path]) -> dict:
        """The per-panel cfg dict ``_stage_ingest``/``_stage_ingest_pooled``
        expect -- shared by the single-panel and pooled run paths below so
        they build each panel's inputs identically."""
        return {
            "frames_loader": panel.loader.full_stack, "geometry": panel.geometry_cfg(),
            "corrections": panel.corrections_cfg(),
            "mask": {"low_count_threshold": self._low_count.value(), "grow": self._mask_grow.value(),
                     "user_mask": panel.loader.composite_mask()},
            "blobs": {"threshold": self._blob_thresh.value(), "min_vol": self._blob_minvol.value(), "min_frames": self._blob_minframes.value(),
                      "split_ratio": self._split_ratio.value(), "gap_bridge": self._gap_bridge.value() if self._gap_bridge_on.isChecked() else 0,
                      "sector_candidates": self._sector_candidates_cfg(),
                      "max_workers": self._ingest_max_workers.value()},
            "panel_dir": panel_dir,
            # Best-effort: the loader's frame index is into the ORIGINALLY
            # loaded stack, while the pipeline's preview_frame_index is into
            # the kept stack after the omega window + live-frame filtering --
            # these only coincide exactly when nothing was dropped. Harmless
            # either way: _stage_ingest clamps it into range, and the
            # returned preview["frame_index"] says which kept-stack frame was
            # actually captured, which the Detector tab labels honestly.
            "preview_frame_index": panel.loader.frame_index(),
        }

    def _sync_panel_data(self):
        """Reload any panel whose data path was edited but never loaded (the field
        only loads on Enter/Browse), so Ingest/Suggest never read a stale file."""
        for pid, card in sorted(self._panels.items()):
            if card.loader.reload_if_path_changed():
                self._log.append(f"Panel {pid}: data path changed -- reloaded "
                                 f"{card.loader.data_path()}")

    def _run_ingest(self):
        if self._worker is not None and self._worker.isRunning():
            return
        self._sync_panel_data()
        active_panel = self._active_panel()
        if not active_panel.has_calibration():
            self._warn_or_record(
                "No calibration loaded", "Load a calibration file for this panel first."); return
        # Cheap, metadata-only check -- the real read (full_stack(), ~10 GB for
        # an HDF5-backed stack at full detector resolution) happens inside the
        # worker thread below, not here on the GUI thread, so the window
        # doesn't freeze with no progress shown while it runs.
        if active_panel.loader.data_source_kind() == "none":
            self._warn_or_record("No raw data", "Load raw frames first."); return
        for sel in active_panel.loader.has_pending_fields():
            self._warn_or_record(
                "Field not computed",
                f"'{sel.title()}' is enabled but not computed. "
                "Click 'Compute field' in that box first."); return

        # Every OTHER configured panel that is itself fully ready (its own
        # calibration + data loaded, nothing pending) joins this run too --
        # handoff §5.2/§10 multi-panel pooling. A panel tab that ISN'T ready
        # yet is silently skipped (logged, not blocked) rather than forcing
        # every scratch/unconfigured extra tab to be filled in first.
        ready: list[tuple[int, PanelCard]] = []
        skipped: list[int] = []
        for pid, card in sorted(self._panels.items()):
            if (card.has_calibration() and card.loader.data_source_kind() != "none"
                    and not card.loader.has_pending_fields()):
                ready.append((pid, card))
            else:
                skipped.append(pid)
        if skipped:
            self._log.append(
                f"Ingest: panel(s) {', '.join(str(p) for p in skipped)} not ready "
                "(no calibration/data, or a pending field) -- excluded from this run.")

        # omega_step_deg == 0.0 means every kept frame gets the SAME omega
        # (pipeline.py: omega_deg_all = ref_deg + arange(n) * step) --
        # silently collapses the whole rotation to one orientation instead of
        # raising, so catch it here before Ingest runs rather than leave a
        # user to puzzle over a badly distorted reciprocal-space result (see
        # .context/DECISIONS.md). Only a panel whose start and end omega
        # differ is flagged: with step 0 the last frame idx can't be derived
        # from them, so a mapping the user actually filled in lacks its step;
        # one never touched (start == end) doesn't trip this.
        zero_step = [pid for pid, card in ready if card.omega_span_without_step()]
        if zero_step and self._agent_mode:
            if not self._agent_ack_warnings:
                self._warn_or_record(
                    "Omega step is 0°",
                    f"Panel(s) {', '.join(str(p) for p in zero_step)} have different start/end "
                    "omega but omega step 0.0° -- every frame would get the SAME omega. Set the "
                    "omega step, or pass acknowledge_warnings=True to run anyway.")
                return
        elif zero_step:
            resp = QtWidgets.QMessageBox.warning(
                self, "Omega step is 0°",
                f"Panel(s) {', '.join(str(p) for p in zero_step)} have different "
                "start and end omega but 'omega step' (Frame ↔ omega mapping) is 0.0° -- every kept "
                "frame will be assigned the SAME omega, which badly distorts the "
                "reciprocal-space result (each panel needs its own step filled in).\n\n"
                "Run ingest anyway?",
                QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No, QtWidgets.QMessageBox.No)
            if resp != QtWidgets.QMessageBox.Yes:
                return

        # The calibration's image transform (ImTransOpt) can't be verified from
        # the data alone; a calibration that doesn't declare it is the one way
        # it gets silently dropped, so make the user confirm (pipeline.py also
        # warns/records this on every ingest regardless).
        undeclared = [pid for pid, card in ready
                      if not card.geometry_cfg().get("im_trans_in_file", False)]
        if undeclared and self._agent_mode:
            if not self._agent_ack_warnings:
                self._warn_or_record(
                    "Calibration image transform not declared",
                    f"The calibration file(s) for panel(s) {', '.join(str(p) for p in undeclared)} "
                    "don't declare 'im_trans', so no flip/transpose will be applied; if they were "
                    "calibrated on a flipped image every spot position will be wrong. Pass "
                    "acknowledge_warnings=True to run anyway.")
                return
        elif undeclared:
            resp = QtWidgets.QMessageBox.warning(
                self, "Calibration image transform not declared",
                f"The calibration file(s) for panel(s) {', '.join(str(p) for p in undeclared)} "
                "don't declare 'im_trans' (flip/transpose applied to the image when "
                "calibrating), so none will be applied. If they were calibrated on a "
                "flipped image, every spot position will be wrong.\n\nRun ingest anyway?",
                QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No, QtWidgets.QMessageBox.No)
            if resp != QtWidgets.QMessageBox.Yes:
                return

        project_dir = self._project_dir()
        self._pooled_dir = project_dir / "pooled" if project_dir is not None else None

        if len(ready) <= 1:
            panel_dir = None
            if project_dir is not None:
                panel_dir = project_dir / solve_pipeline.panel_dir_name(active_panel.panel_id()) / "data"
            self._panel_dir = panel_dir
            self._ingest_source_panel_id = active_panel.panel_id()
            cfg = self._panel_ingest_cfg(active_panel, panel_dir)
            self._ingest_btn.setEnabled(False)
            self._prog.setVisible(True)
            self._log.append("─" * 40 + "\nRunning ingest…")
            self._worker = SolveCellWorker("ingest", cfg, parent=self)
            self._worker.log_line.connect(self._log.append)
            self._worker.step.connect(self._on_ingest_step)
            self._worker.finished.connect(self._on_ingest_done)
            self._worker.failed.connect(self._on_ingest_fail)
            self._worker.start()
            return

        self._panel_dir = None   # pooled: outputs live per-panel-dir + pooled_dir, no single "the" panel_dir
        panels_cfg = []
        for pid, card in ready:
            panel_dir = None
            if project_dir is not None:
                panel_dir = project_dir / solve_pipeline.panel_dir_name(pid) / "data"
            pcfg = self._panel_ingest_cfg(card, panel_dir)
            pcfg["panel_id"] = pid
            panels_cfg.append(pcfg)
        cfg = {"panels": panels_cfg, "pooled_dir": self._pooled_dir}
        self._ingest_btn.setEnabled(False)
        self._prog.setVisible(True)
        self._log.append(
            "─" * 40 + f"\nRunning pooled ingest across {len(ready)} panels "
            f"({', '.join(str(pid) for pid, _ in ready)})…")
        self._worker = SolveCellWorker("ingest_pooled", cfg, parent=self)
        self._worker.log_line.connect(self._log.append)
        self._worker.step.connect(self._on_ingest_step)
        self._worker.finished.connect(self._on_ingest_pooled_done)
        self._worker.failed.connect(self._on_ingest_fail)
        self._worker.start()

    # ── advisory ingest-parameter search ─────────────────────────────

    def _run_tune(self):
        """Start the parameter search on the active panel (see solve_cell/tuning.py)."""
        if self._worker is not None and self._worker.isRunning():
            return
        self._sync_panel_data()
        panel = self._active_panel()
        if not panel.has_calibration():
            self._warn_or_record(
                "No calibration loaded", "Load a calibration file for this panel first."); return
        if panel.loader.data_source_kind() == "none":
            self._warn_or_record("No raw data", "Load raw frames first."); return
        for sel in panel.loader.has_pending_fields():
            self._warn_or_record(
                "Field not computed",
                f"'{sel.title()}' is enabled but not computed. "
                "Click 'Compute field' in that box first."); return
        cfg = {"frames_loader": panel.loader.full_stack, "geometry": panel.geometry_cfg(),
               "corrections": panel.corrections_cfg(),
               "mask": {"user_mask": panel.loader.composite_mask()},
               "workers": self._ingest_max_workers.value()}
        self._tune_btn.setEnabled(False); self._ingest_btn.setEnabled(False)
        self._prog.setVisible(True)
        self._log.append("─" * 40 + "\nSuggesting ingest parameters (active panel only)…")
        self._worker = SolveCellWorker("tune_ingest", cfg, parent=self)
        self._worker.log_line.connect(self._log.append)
        self._worker.finished.connect(self._on_tune_done)
        self._worker.failed.connect(self._on_tune_fail)
        self._worker.start()

    def _on_tune_fail(self, msg: str):
        self._tune_btn.setEnabled(True)
        self._on_stage_fail("Suggest parameters", msg, self._ingest_btn)

    def _tune_current_values(self) -> dict:
        return {"low_count_threshold": self._low_count.value(), "mask_grow": self._mask_grow.value(),
                "sector_candidates": self._sector_candidates_ed.text().strip(),
                "blob_thresh": self._blob_thresh.value(), "blob_minvol": self._blob_minvol.value(),
                "blob_minframes": self._blob_minframes.value()}

    def _on_tune_done(self, result: dict):
        from midas_gui.solve_cell import tuning as solve_tuning
        self._tune_btn.setEnabled(True); self._ingest_btn.setEnabled(True)
        self._prog.setVisible(False)
        self._tune_result = result
        if self._sc_ingest_meta is not None:       # an analysis is open: keep it with that record too
            self._sc_ingest_meta["tune_suggestion"] = self._tune_json()
            self._mark_sc_dirty("ingest")
        sg = result["suggestion"]
        summary = (f"sectors {sg['sector_candidates']}, threshold {sg['blob_thresh']:g}, "
                   f"min_vol {sg['blob_minvol']}, min_frames {sg['blob_minframes']}, "
                   f"low_count {sg['low_count_threshold']:g} ({result['confidence']} confidence)")
        self._tune_apply_btn.setEnabled(True)
        self._tune_apply_btn.setToolTip("Set the Parameters dialog to: " + summary)
        self._ingest_status.setText("Suggested: " + summary)
        self._log.append("Suggested parameters: " + summary)
        self._log.append(solve_tuning.format_report(result))
        self._finish_stage("tune", note=summary)
        if not self._agent_mode:
            self._show_tune_dialog(result)

    def _show_tune_dialog(self, result: dict):
        from midas_gui.solve_cell import tuning as solve_tuning
        dlg = QtWidgets.QDialog(self)
        dlg.setWindowTitle("Suggested ingest parameters")
        dlg.setAttribute(QtCore.Qt.WA_DeleteOnClose)
        dlg.resize(760, 640)
        lv = QtWidgets.QVBoxLayout(dlg)
        high = result["confidence"] == "high"
        head = QtWidgets.QLabel(
            f"Confidence: <b>{result['confidence']}</b>" +
            ("" if high else " — the blob cuts below are the app defaults, not a data-derived choice."))
        head.setWordWrap(True)
        lv.addWidget(head)
        rows = [("low_count_threshold", "low_count_threshold"), ("mask grow", "mask_grow"),
                ("sector candidates", "sector_candidates"), ("blob threshold", "blob_thresh"),
                ("blob min_vol", "blob_minvol"), ("blob min_frames", "blob_minframes")]
        cur, sug = self._tune_current_values(), result["suggestion"]
        tbl = QtWidgets.QTableWidget(len(rows), 3)
        tbl.setHorizontalHeaderLabels(["Parameter", "Current", "Suggested"])
        tbl.verticalHeader().setVisible(False)
        tbl.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        for i, (label, key) in enumerate(rows):
            tbl.setItem(i, 0, QtWidgets.QTableWidgetItem(label))
            tbl.setItem(i, 1, QtWidgets.QTableWidgetItem(f"{cur[key]:g}" if not isinstance(cur[key], str) else cur[key]))
            tbl.setItem(i, 2, QtWidgets.QTableWidgetItem(f"{sug[key]:g}" if not isinstance(sug[key], str) else sug[key]))
        hh = tbl.horizontalHeader()
        hh.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(2, QtWidgets.QHeaderView.Stretch)
        tbl.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        tbl.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        tbl.resizeRowsToContents()
        tbl.setFixedHeight(hh.height() + sum(tbl.rowHeight(i) for i in range(len(rows))) + 2 * tbl.frameWidth() + 2)
        lv.addWidget(tbl)
        if result["warnings"]:
            warn = QtWidgets.QLabel("<br>".join("⚠ " + w for w in result["warnings"]))
            warn.setWordWrap(True)
            lv.addWidget(warn)
        note = QtWidgets.QLabel(
            "Suggested from the active panel only. Split ratio, gap bridging and the "
            "material filter are not changed. Pooled runs share one set of parameters.")
        note.setWordWrap(True); note.setStyleSheet(f"color:{S.MUTED};font-size:11px")
        lv.addWidget(note)
        ev = QtWidgets.QPlainTextEdit(solve_tuning.format_report(result))
        ev.setReadOnly(True)
        ev.setLineWrapMode(QtWidgets.QPlainTextEdit.NoWrap)
        from PyQt5 import QtGui
        ev.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.FixedFont))
        lv.addWidget(ev, stretch=1)
        btns = QtWidgets.QHBoxLayout()
        set_btn = S.primary_btn("Set as parameters")
        set_btn.clicked.connect(lambda: (self.apply_suggested_parameters(), dlg.accept()))
        close_btn = QtWidgets.QPushButton("Close")
        close_btn.clicked.connect(dlg.reject)
        btns.addStretch(1); btns.addWidget(set_btn); btns.addWidget(close_btn)
        lv.addLayout(btns)
        self._tune_dlg = dlg
        dlg.show()

    def apply_suggested_parameters(self) -> dict:
        """Write the last suggestion into the Parameters-dialog widgets (so it is
        saved with the project like any hand-typed value). Returns what was set;
        {} when there is no suggestion yet. Public: also the entry point for the
        control API."""
        r = self._tune_result
        if not r:
            return {}
        sg = r["suggestion"]
        self._low_count.setValue(float(sg["low_count_threshold"]))
        self._mask_grow.setValue(int(sg["mask_grow"]))
        self._sector_candidates_ed.setText(str(sg["sector_candidates"]))
        self._blob_thresh.setValue(float(sg["blob_thresh"]))
        self._blob_minvol.setValue(int(sg["blob_minvol"]))
        self._blob_minframes.setValue(int(sg["blob_minframes"]))
        self._log.append("Ingest parameters set from the suggestion: " +
                         ", ".join(f"{k}={v}" for k, v in sg.items()))
        self._ingest_status.setText("Parameters set from suggestion — run Ingest.")
        return dict(sg)

    def _on_ingest_fail(self, msg: str):
        self._ingest_status.setText("Ingest failed -- see log.")
        self._on_stage_fail("Ingest", msg, self._ingest_btn)

    def _on_ingest_step(self, name: str, payload: dict):
        """Live progress during a running Ingest -- ``payload`` is
        ``pipeline._stage_ingest``'s ``on_step`` shape (see its docstring):
        ``preview`` fills in the same keys the final result's ``preview``
        carries, just progressively, so the Detector tab can show whatever
        has been computed so far rather than only the finished result.
        ``panel_id`` is only present for a pooled run (one worker thread,
        many panels) -- routes the update to that panel's own preview slot
        instead of clobbering whichever panel's step fired last."""
        pid = payload.get("panel_id", self._active_panel_id())
        preview = payload["preview"]
        if pid is not None:
            self._ingest_preview_by_panel[pid] = preview
        self._ingest_preview = preview
        stats = ", ".join(f"{k}={v}" for k, v in payload["stats"].items())
        label = f"Ingest running — {name}" + (f" ({stats})" if stats else "") + "…"
        if pid is not None:
            label = f"panel {pid}: {label}"
        self._ingest_status.setText(label)
        if pid is None or pid == self._active_panel_id():
            self._refresh_detector_preview()

    def _reset_ingest_results(self):
        """A new ingest invalidates all assignments into the old spot table."""
        self._flagged_df = self._candidate_df = self._ab_initio_raw = None
        self._viz_products, self._viz_unsaved = {}, set()
        if getattr(self, "_volume_view", None) is not None:
            self._volume_view.set_volume(None, None)
        self._g_2pi = None
        self._domains = []
        self._claimed_index = None
        self._round1_domain_index = None
        self._domain_list.clear()
        if getattr(self, "_cell_view", None) is not None:
            self._cell_view.set_result("", None)
        self._ab_btn.setEnabled(False)
        self._refine_btn.setEnabled(False)
        self._update_leftover_status()
        self._spot_details.setText("Hover a spot for details; click to select.")

    def _on_ingest_done(self, result: dict):
        self._ingest_btn.setEnabled(True); self._prog.setVisible(False)
        self._reset_ingest_results()
        self._spots_df = result["spots_df"].copy()
        if "spot_id" not in self._spots_df:
            self._spots_df["spot_id"] = np.arange(len(self._spots_df))
        self._selected_spot_id = None
        self._show_detector_btn.setEnabled(False)
        self._recip_has_data = False
        pid = self._ingest_source_panel_id or self._active_panel_id()
        if pid is not None and "panel_id" not in self._spots_df:
            self._spots_df["panel_id"] = pid
        n = len(self._spots_df)
        self._ingest_status.setText(f"{n} spots (n_frames≥{self._blob_minframes.value()})")
        self._log.append(f"Ingest complete: {n} candidate spots.")
        for w in result.get("summary", {}).get("warnings", []):
            self._log.append(f"⚠ {w}")
        self._diamond_btn.setEnabled(n > 0)
        self._refresh_recip_view()
        self._ingest_preview = result.get("preview")
        if pid is not None:
            self._ingest_preview_by_panel[pid] = self._ingest_preview
        self._refresh_detector_preview()
        self._record_ingest(
            result, {pid: result.get("summary", {})} if pid is not None else {}, pooled=False)
        if n > 0 and not self._material_panel.filter_enabled():
            self._ensure_candidate_pool()      # filter skipped: every spot is a candidate
        self._finish_stage("ingest", note=f"{n} spots")

    def _on_ingest_pooled_done(self, result: dict):
        """Multi-panel counterpart of :meth:`_on_ingest_done` -- ``result``
        is ``solve_pipeline._stage_ingest_pooled``'s own return shape
        (``spots_df`` already tagged by ``panel_id``, plus ``per_panel``)."""
        self._ingest_btn.setEnabled(True); self._prog.setVisible(False)
        self._reset_ingest_results()
        self._spots_df = result["spots_df"].copy()
        if "spot_id" not in self._spots_df:
            self._spots_df["spot_id"] = np.arange(len(self._spots_df))
        self._selected_spot_id = None
        self._show_detector_btn.setEnabled(False)
        self._recip_has_data = False
        n = len(self._spots_df)
        summary = result["summary"]
        per_panel = result["per_panel"]
        breakdown = ", ".join(f"panel {pid}: {r['summary']['n_spots']}" for pid, r in per_panel.items())
        self._ingest_status.setText(f"{n} spots across {summary['n_panels']} panels ({breakdown})")
        self._log.append(f"Ingest complete (pooled): {n} candidate spots across "
                         f"{summary['n_panels']} panels ({breakdown}).")
        for w in summary.get("warnings", []):
            self._log.append(f"⚠ {w}")
        self._diamond_btn.setEnabled(n > 0)
        self._refresh_recip_view()
        self._ingest_preview_by_panel = {pid: r.get("preview") for pid, r in per_panel.items()}
        self._refresh_detector_preview()
        self._record_ingest(result, {pid: r["summary"] for pid, r in per_panel.items()}, pooled=True)
        if n > 0 and not self._material_panel.filter_enabled():
            self._ensure_candidate_pool()      # filter skipped: every spot is a candidate
        self._finish_stage("ingest", note=f"{n} spots across {summary['n_panels']} panels")

    # ── project record: latest analysis stored in the open project ──────
    #
    # Solve Cell keeps ONE record in the project file (``/analysis/solve_cell``,
    # see project.py) holding the latest analysis: ingest inputs as run
    # (calibrations, data references + hashes, omega mapping, parameters) and
    # every result (spots, diamond flags, ab-initio, domains), so reopening
    # the project restores the whole analysis and each stage can be rerun.
    # Re-running a stage replaces its section and everything downstream.
    # Writes happen as each stage finishes while a project is open, and again
    # on project save for results computed before one was open.

    def _project_path(self) -> Optional[str]:
        return getattr(self._project_ctx, "path", None) if self._project_ctx else None

    def _panel_record(self, panel: "PanelCard", summary: dict, preview: Optional[dict]) -> dict:
        """One panel's as-run description: its GUI state (data/dark/bright/
        background/mask references, omega fields), the geometry the ingest
        used, and the calibration itself (parsed + file text)."""
        return {
            "panel_id": panel.panel_id(), "state": panel.get_state(),
            "geometry_cfg": panel.geometry_cfg() if panel.has_calibration() else None,
            "calibration": panel.calibration_record(),
            "summary": summary,
            "preview_meta": {k: (preview or {}).get(k) for k in ("frame_index", "loaded_frame_index")},
        }

    def _record_ingest(self, result: dict, panel_summaries: dict, *, pooled: bool):
        """Snapshot a just-finished ingest as the new record's ``ingest``
        section and write it. ``panel_summaries`` maps panel_id -> that
        panel's own ingest summary."""
        try:
            self._snapshot_ingest(result, panel_summaries, pooled=pooled)
        except Exception:
            import traceback as _tb
            self._log.append("Could not snapshot Solve Cell ingest for the project record:\n"
                             + _tb.format_exc())
            return
        self._sc_stage_meta = {}
        self._sc_dirty = {"ingest"}
        self.flush_project_record()

    def _snapshot_ingest(self, result: dict, panel_summaries: dict, *, pooled: bool):
        panels = {}
        self._sc_user_masks = {}
        for pid, summary in panel_summaries.items():
            card = self._panels.get(pid)
            if card is None:
                continue
            panels[str(pid)] = self._panel_record(
                card, summary, self._ingest_preview_by_panel.get(pid))
            try:
                um = card.loader.composite_mask()
            except Exception:
                um = None
            if um is not None:
                self._sc_user_masks[pid] = np.asarray(um) != 0
        self._sc_ingest_meta = {
            "pooled": pooled, "summary": result.get("summary", {}), "panels": panels,
            "fields": self._stage_fields(),
            "active_panel": self._active_panel_id(), "next_panel_id": self._next_panel_id,
            "source_panel_id": None if pooled else self._ingest_source_panel_id,
            "panel_dir": str(self._panel_dir) if self._panel_dir else None,
            "pooled_dir": str(self._pooled_dir) if self._pooled_dir else None,
            "status_text": self._ingest_status.text(),
        }
        if self._tune_result is not None:
            self._sc_ingest_meta["tune_suggestion"] = self._tune_json()

    def _tune_json(self) -> dict:
        from midas_gui.solve_cell.headless import _json_safe
        return _json_safe(self._tune_result)

    def _mark_sc_dirty(self, stage: str):
        """A diamond/index stage changed in memory: snapshot the parameters it
        ran with and write the record if a project is open."""
        self._sc_stage_meta.setdefault(stage, {})["fields"] = self._stage_fields()
        self._sc_dirty.add(stage)
        self.flush_project_record()

    def flush_project_record(self):
        """Write whichever record sections are out of date to the open
        project (no-op without a project or results). Called as each stage
        completes and by ``MainWindow.save_project`` -- the latter covers
        results computed before a project existed, and a Save As to a new
        file (every section is rewritten whenever the target file changes).
        Never raises: a failed write is logged and retried on the next call."""
        path = self._project_path()
        if not path or self._spots_df is None or self._sc_ingest_meta is None:
            return
        if path != self._sc_record_path:
            self._sc_dirty = set(project.SOLVE_CELL_STAGES)
        if not self._sc_dirty:
            self._persist_viz()     # products computed since the last write (e.g. frame patches)
            self._structure.flush()
            return
        dirty = set(self._sc_dirty)
        try:
            if "ingest" in dirty:
                self._write_sc_ingest(path)
                dirty |= {"diamond", "index"}   # the swap replaced the whole record
                # ...including its viz/ products (Save As, or the project file
                # changed): every product still held in memory must be rewritten.
                # A genuinely new ingest already emptied _viz_products.
                self._viz_unsaved |= set(self._viz_products)
            if "diamond" in dirty:
                self._write_sc_diamond(path)
                dirty.add("index")              # built on the candidate pool
            if "index" in dirty:
                self._write_sc_index(path)
        except Exception:
            import traceback as _tb
            self._log.append("Could not write Solve Cell record to project file:\n" + _tb.format_exc())
            return
        self._sc_dirty.clear()
        self._sc_record_path = path
        self._persist_viz()
        if "index" in dirty:            # rewriting the index section dropped the structure steps
            self._structure.flush(rewrite_all=True)
        self._log.append(f"Solve Cell record updated in project ({', '.join(sorted(dirty))}).")

    def _write_sc_ingest(self, path: str):
        panels = {}
        for k in self._sc_ingest_meta["panels"]:
            pid = int(k)
            arrays = {}
            preview = self._ingest_preview_by_panel.get(pid) or {}
            for name in _PREVIEW_ARRAYS:
                if preview.get(name) is not None:
                    arrays[name] = np.asarray(preview[name])
            if pid in self._sc_user_masks:
                arrays["user_mask"] = self._sc_user_masks[pid]
            panels[solve_pipeline.panel_dir_name(pid)] = arrays
        project.write_solve_cell_ingest(
            path, meta=self._sc_ingest_meta, spots_df=self._spots_df, panels=panels)

    def _write_sc_diamond(self, path: str):
        if self._flagged_df is None:
            project.clear_solve_cell_section(path, "diamond")
            return
        meta = dict(self._sc_stage_meta.get("diamond") or {})
        meta["status_text"] = self._diamond_status.text()
        project.write_solve_cell_diamond(path, meta=meta, flagged_df=self._flagged_df)

    def _write_sc_index(self, path: str):
        if self._ab_initio_raw is None and not self._domains:
            project.clear_solve_cell_section(path, "index")
            return
        ab_meta, ab_arrays = None, None
        raw = self._ab_initio_raw
        if raw is not None:
            ab_meta = {"success": bool(raw.success), "cell": raw.cell, "cell_sigma": raw.cell_sigma,
                       "indexed_fraction": float(raw.indexed_fraction),
                       "n_indexed": int(raw.n_indexed), "n_reflections": int(raw.n_reflections),
                       "notes": list(raw.notes), "diagnostics": dict(raw.diagnostics or {})}
            ab_arrays = {name: getattr(raw, name, None) for name in ("hkl", "indexed_mask", "UB", "UBI")}
        domains_meta, domain_arrays = [], []
        for d in self._domains:
            domains_meta.append({
                "label": d["label"], "method": d["method"], "hidden": bool(d.get("hidden")),
                # the claimed rows are stored as an array; the mask is redundant
                "result": {k: v for k, v in d["result"].items() if k != "indexed_mask"}})
            arrays = {"claimed_index": np.asarray(d["claimed_index"]),
                      "xyz": np.column_stack([np.asarray(c) for c in d["xyz"]])}
            if d.get("panel_ids") is not None:
                arrays["panel_ids"] = np.asarray(d["panel_ids"])
            domain_arrays.append(arrays)
        meta = dict(self._sc_stage_meta.get("index") or {})
        meta.update({
            "ab_initio": ab_meta, "domains": domains_meta,
            "sigma_g_used": self._sigma_g_used,
            "round1_domain_index": self._round1_domain_index,
            "ab_status_text": self._ab_status.text(),
            "leftover_run_status_text": self._leftover_run_status.text(),
        })
        project.write_solve_cell_index(path, meta=meta, ab_initio=ab_arrays, domains=domain_arrays)

    def apply_project_solve_cell(self, record: dict, *, restore_config: bool = True):
        """Restore the whole recorded analysis (``project.read_solve_cell``)
        into the tab: results, domains, previews and status text, so each
        stage can be rerun from where it left off. ``restore_config`` also
        rebuilds the panel tabs and stage parameters exactly as they were
        when the analysis ran; pass False when the saved GUI workspace has
        already restored them (it then wins -- it may be newer), in which
        case only a panel with no calibration is filled in, from the
        record's embedded copy."""
        import pandas as pd
        from types import SimpleNamespace

        ing = record["ingest"]
        imeta = ing["meta"]
        dia, idx = record.get("diamond"), record.get("index")
        panels_rec = imeta.get("panels") or {}

        if restore_config:
            fields = {}
            for m in (imeta, (dia or {}).get("meta"), (idx or {}).get("meta")):
                fields.update((m or {}).get("fields") or {})
            self.set_state({
                "fields": fields,
                "panels": {k: v["state"] for k, v in panels_rec.items()},
                "active_panel": imeta.get("active_panel"),
                "next_panel_id": imeta.get("next_panel_id", 1),
            })
        # Calibration: the analysis keeps its own as-run copy (parsed geometry, file text, tx /
        # Wedge), so it never depends on the original file still existing or being unchanged.
        for k, prec in panels_rec.items():
            card = self._panels.get(int(k))
            if card is None:
                continue
            crec, as_run = prec.get("calibration"), prec.get("geometry_cfg")
            if not card.has_calibration():
                if card.restore_calibration_record(crec, as_run):
                    self._log.append(f"Panel {k}: calibration file not available -- using the copy embedded "
                                     "in the project.")
            elif _calibration_differs(card._geometry, crec, as_run):
                if restore_config:
                    only_corr = not _calibration_differs(card._geometry, crec, None)
                    why = ("The calibration file matches; the analysis also applied tx / Wedge corrections, "
                           "which are kept from the project." if only_corr else
                           "The calibration file on disk differs from the one this analysis used, so the "
                           "analysis's embedded copy is loaded.")
                    card.restore_calibration_record(crec, as_run, note=why)
                    self._log.append(f"Panel {k}: {why}")
                else:
                    self._log.append(f"⚠ Panel {k}: its current calibration differs from the one the stored "
                                     "analysis used (the analysis keeps its own copy).")

        # ── ingest ──
        self._reset_ingest_results()
        spots = ing["spots_df"].copy()
        if "spot_id" not in spots:
            spots["spot_id"] = np.arange(len(spots))
        self._spots_df = spots
        self._selected_spot_id = None
        self._show_detector_btn.setEnabled(False)
        self._recip_has_data = False
        self._ingest_source_panel_id = imeta.get("source_panel_id")
        self._panel_dir = Path(imeta["panel_dir"]) if imeta.get("panel_dir") else None
        self._pooled_dir = Path(imeta["pooled_dir"]) if imeta.get("pooled_dir") else None
        self._ingest_status.setText(imeta.get("status_text") or f"{len(spots)} spots")
        self._diamond_btn.setEnabled(len(spots) > 0)
        self._ingest_preview_by_panel = {}
        self._sc_user_masks = {}
        for k, prec in panels_rec.items():
            pid = int(k)
            arrays = ing["panels"].get(solve_pipeline.panel_dir_name(pid), {})
            preview = {name: arrays[name] for name in _PREVIEW_ARRAYS if name in arrays}
            if preview:
                preview.update(prec.get("preview_meta") or {})
                self._ingest_preview_by_panel[pid] = preview
            if "user_mask" in arrays:
                self._sc_user_masks[pid] = arrays["user_mask"].astype(bool)
        self._ingest_preview = self._ingest_preview_by_panel.get(
            self._ingest_source_panel_id,
            next(iter(self._ingest_preview_by_panel.values()), None))

        # ── diamond filter ──
        dmeta = (dia or {}).get("meta") or {}
        if dia:
            flagged = dia["flagged_df"]
            self._flagged_df = flagged
            # same derivation as pipeline._stage_diamond_filter, so the
            # restored row labels match the saved domains' claimed_index
            self._candidate_df = flagged[~flagged["is_diamond"]].reset_index(drop=True)
            self._diamond_status.setText(dmeta.get("status_text") or "")
            self._ab_btn.setEnabled(len(self._candidate_df) > 0)

        # ── indexing + domains ──
        xmeta = (idx or {}).get("meta") or {}
        if idx and self._candidate_df is not None:
            ab = xmeta.get("ab_initio")
            if ab:
                arrs = idx["ab_initio"]
                self._ab_initio_raw = SimpleNamespace(
                    **ab, candidates=[], hkl=arrs.get("hkl"), indexed_mask=arrs.get("indexed_mask"),
                    UB=arrs.get("UB"), UBI=arrs.get("UBI"))
                self._g_2pi = self._candidate_df[["qsample_x", "qsample_y", "qsample_z"]].to_numpy()
                self._refine_btn.setEnabled(bool(ab["success"]))
            self._sigma_g_used = xmeta.get("sigma_g_used")
            self._ab_status.setText(xmeta.get("ab_status_text") or "—")
            self._leftover_run_status.setText(xmeta.get("leftover_run_status_text") or "—")
            for dm, arrs in zip(xmeta.get("domains") or [], idx["domains"]):
                claimed = pd.Index(arrs["claimed_index"])
                d = {"label": dm["label"], "method": dm["method"], "result": dm["result"],
                     "xyz": tuple(arrs["xyz"][:, i] for i in range(3)),
                     "claimed_index": claimed, "panel_ids": arrs.get("panel_ids"),
                     "hidden": bool(dm.get("hidden"))}
                self._domains.append(d)
                self._claimed_index = (claimed if self._claimed_index is None
                                       else self._claimed_index.union(claimed))
                self._add_domain_item(d)
            self._round1_domain_index = xmeta.get("round1_domain_index")
            if self._domains:
                self._domain_list.setCurrentRow(len(self._domains) - 1)
            self._update_leftover_status()
            self._update_multidomain_plot()

        self._sc_ingest_meta = imeta
        self._viz_products = dict(record.get("viz") or {})
        self._viz_unsaved = set()
        self._restore_reports()
        self._show_cached_volume()
        self._show_cached_shoeboxes()
        self._refresh_recip_view()
        self._refresh_detector_preview()
        self._refresh_overlays()

        self._sc_ingest_meta = imeta
        self._sc_stage_meta = {"diamond": {k: dmeta[k] for k in ("fields", "summary") if k in dmeta},
                               "index": {k: xmeta[k] for k in ("fields",) if k in xmeta}}
        self._sc_dirty = set()
        self._sc_record_path = self._project_path()
        self._sync_structure_stages()
        self._structure.restore(record.get("structure"))
        self._sync_structure_stages()
        self._log.append(
            f"Restored Solve Cell analysis from project ({len(spots)} spots, "
            f"{len(self._domains)} domain(s), last stage: {record.get('last_stage')}).")

    # ── stage 2: diamond filter ─────────────────────────────────────

    def _on_material_filter_toggled(self, on: bool):
        self._diamond_btn.setText("Run Material Filter" if on else "Use all spots")
        if not on:
            self._diamond_status.setText("Filter off -- every ingested spot goes on to indexing "
                                         "(click 'Use all spots' to apply).")
            if self._spots_df is not None and len(self._spots_df) and not self._worker_running():
                self._ensure_candidate_pool()

    def _worker_running(self) -> bool:
        return self._worker is not None and self._worker.isRunning()

    def _filter_cfg(self) -> dict:
        """The material-filter stage config for the current panel state."""
        panel = self._material_panel
        mats = panel.materials()
        protecting = panel.filter_enabled() and any(m["enabled"] and m["protect_if_indexed"] for m in mats)
        return {
            "spots_df": self._spots_df, "materials": mats, "filter_enabled": panel.filter_enabled(),
            "n_mc": panel.n_mc_value(), "rng_seed": panel.seed_value(),
            "known_domains": list(self._domains) if (protecting and self._domains) else None,
            "panel_dir": self._panel_dir, "pooled_dir": self._pooled_dir,
        }

    def _ensure_candidate_pool(self) -> bool:
        """With the filter off, the candidate pool is simply every spot; build it
        (synchronously -- nothing to compute) so indexing is never blocked on a
        stage the user chose to skip. Returns True when a pool exists."""
        if self._candidate_df is not None:
            return True
        if self._material_panel.filter_enabled() or self._spots_df is None or len(self._spots_df) == 0:
            return False
        cfg = self._filter_cfg()
        cfg["wavelength_A"] = float("nan")
        self._on_diamond_done(solve_pipeline.run_stage("diamond_filter", cfg))
        return self._candidate_df is not None

    def _run_diamond_filter(self):
        if self._worker is not None and self._worker.isRunning():
            return
        if self._spots_df is None or len(self._spots_df) == 0:
            self._warn_or_record("No ingest output", "Run Ingest first."); return
        enabled = self._material_panel.filter_enabled()
        if enabled and not any(m["enabled"] for m in self._material_panel.materials()):
            self._warn_or_record("No materials selected",
                                 "Tick at least one material, or untick 'Filter contaminant materials' "
                                 "to skip the filter."); return
        if enabled and not self._active_panel().has_calibration():
            self._warn_or_record(
                "No calibration loaded",
                "The active panel has no calibration loaded; the material filter needs its "
                "wavelength. Select a calibrated panel."); return
        cfg = self._filter_cfg()
        cfg["wavelength_A"] = (self._active_panel().geometry_cfg()["wavelength_A"]
                               if self._active_panel().has_calibration() else float("nan"))
        self._diamond_btn.setEnabled(False)
        self._prog.setVisible(True)
        self._log.append("─" * 40 + ("\nRunning material filter…" if enabled else "\nMaterial filter off: using all spots…"))
        self._worker = SolveCellWorker("diamond_filter", cfg, parent=self)
        self._worker.log_line.connect(self._log.append)
        self._worker.finished.connect(self._on_diamond_done)
        self._worker.failed.connect(lambda msg: self._on_stage_fail("Material filter", msg, self._diamond_btn))
        self._worker.start()

    def _on_diamond_done(self, result: dict):
        self._diamond_btn.setEnabled(True); self._prog.setVisible(False)
        old_candidate, old_domains = self._candidate_df, list(self._domains)
        summary = result["summary"]
        mats_used = summary.get("materials") or []
        keep_domains = bool(old_domains) and bool(summary.get("enabled", True)) and any(
            m.get("enabled") and m.get("protect_if_indexed") for m in mats_used)
        # A new candidate_df means every domain claim so far (row labels into
        # the OLD candidate_df, which _stage_diamond_filter always rebuilds
        # with a fresh 0..N-1 index) is stale and would misapply to the new
        # one. Domains are therefore cleared -- unless a material is set to keep
        # spots that index on a solved domain, in which case each claim is
        # carried across by its stable spot_id (see _remap_domains_after_refilter).
        self._domains = []
        self._claimed_index = None
        self._round1_domain_index = None
        self._domain_list.clear()
        self._leftover_btn.setEnabled(False)
        self._ks5_fill_btn.setEnabled(False)
        self._leftover_status.setText("—")
        self._leftover_run_status.setText("—")
        self._ab_initio_raw = None
        self._g_2pi = None
        self._refine_btn.setEnabled(False)
        self._candidate_df = result["candidate_df"]
        self._flagged_df = result["flagged_df"]
        n_flagged = summary.get("n_flagged", summary.get("n_diamond_flagged", 0))
        n_prot = int(summary.get("n_protected", 0) or 0)
        note = ""
        if keep_domains:
            note = self._remap_domains_after_refilter(old_candidate, old_domains)
        if not summary.get("enabled", True):
            text = f"Filter off: all {summary['n_spots']} spots are candidates"
        else:
            text = f"{n_flagged}/{summary['n_spots']} flagged, {summary['n_kept']} candidates remain"
            if n_prot:
                text += f" ({n_prot} kept: they index on a solved domain)"
        self._diamond_status.setText(text)
        self._log.append(f"Material filter complete: {text}." + (f" {note}" if note else ""))
        self._ab_btn.setEnabled(len(self._candidate_df) > 0)
        self._refresh_recip_view()
        self._sc_stage_meta["diamond"] = {"summary": summary}
        self._mark_sc_dirty("diamond")
        self._finish_stage("diamond", note=f"{summary['n_kept']} candidates kept")

    def _remap_domains_after_refilter(self, old_candidate, old_domains: list) -> str:
        """Carry solved domains across a re-filter. Row labels are re-derived, so
        each claim is re-expressed through ``spot_id``; spots the filter now keeps
        because they index on a domain are added to it and the domain is re-fit.
        Returns a one-line note for the log."""
        new = self._candidate_df
        if old_candidate is None or new is None or "spot_id" not in new or "spot_id" not in old_candidate:
            return "Solved domains could not be carried over (no spot ids) and were cleared."
        sid_to_new = pd.Series(new.index.to_numpy(), index=new["spot_id"].to_numpy())
        prot = (self._flagged_df.set_index("spot_id")["protected_by"]
                if "protected_by" in self._flagged_df else None)
        notes = []
        for k, d in enumerate(old_domains, start=1):
            res = d["result"]
            old_ids = old_candidate.loc[d["claimed_index"], "spot_id"].to_numpy()
            old_hkl = np.asarray((res.get("reflection_fit") or {}).get("hkl", []), float)
            hkl_by_id = {int(i): h for i, h in zip(old_ids, np.rint(old_hkl))} if len(old_hkl) == len(old_ids) else {}
            keep_ids = [int(i) for i in old_ids if int(i) in sid_to_new.index]
            add_ids = [] if prot is None else [int(i) for i in prot.index[prot.to_numpy() == k]
                                               if int(i) in sid_to_new.index and int(i) not in keep_ids]
            ids = keep_ids + add_ids
            if len(ids) < 4 or len(hkl_by_id) != len(old_ids):
                notes.append(f"{d['label']} cleared (needs the original hkl assignment and >= 4 spots)")
                continue
            rows = sid_to_new.loc[ids].to_numpy()
            g = new.loc[rows, ["qsample_x", "qsample_y", "qsample_z"]].to_numpy(float)
            UB = np.asarray(res["UB"], float)
            hkl = np.array([hkl_by_id[i] if i in hkl_by_id
                            else np.rint(np.linalg.inv(UB) @ (gi / (2.0 * np.pi))) for i, gi in zip(ids, g)])
            result = res
            if len(ids) != len(old_ids) or add_ids:
                try:
                    result = solve_pipeline.refit_domain(hkl, g, self._sigma_g.value())
                except Exception as exc:        # a failed re-fit keeps the old fit, never loses the domain
                    result = res
                    notes.append(f"{d['label']}: re-fit failed ({exc}); kept the previous cell")
            claimed = pd.Index(rows)
            panel_ids = (new.loc[rows, "panel_id"].to_numpy() if "panel_id" in new.columns else None)
            xyz = (g[:, 0], g[:, 1], g[:, 2])
            self._domains.append({"label": d["label"], "method": d["method"], "result": result,
                                  "xyz": xyz, "claimed_index": claimed, "panel_ids": panel_ids,
                                  "hidden": bool(d.get("hidden"))})
            if add_ids:
                notes.append(f"{d['label']}: +{len(add_ids)} spot(s) that index on it")
        self._claimed_index = None
        for d in self._domains:
            self._claimed_index = (d["claimed_index"] if self._claimed_index is None
                                   else self._claimed_index.union(d["claimed_index"]))
        self._domain_list.clear()
        for d in self._domains:
            self._add_domain_item(d)
        if self._domains:
            self._round1_domain_index = 0
            self._domain_list.setCurrentRow(len(self._domains) - 1)
        self._update_leftover_status()
        self._update_multidomain_plot()
        self._mark_sc_dirty("index")
        return "; ".join(notes)

    # ── stage 3: index (blind ab-initio, or a user-supplied known cell) ──

    def _build_known_structure_form(self) -> dict:
        """Lattice-parameter + space-group entry, plus the known-cell
        search-tuning fields, shared by stage 3's 'Known structure' index
        mode and stage 5's 'Index remaining spots'. Each call builds a fresh
        set of spinboxes -- stage 3 and stage 5 keep fully independent
        values. Returns ``{"widget": <container>, "form": <its QFormLayout>,
        "a"/"b"/"c"/"alpha"/"beta"/"gamma": cell spinboxes, "sg": space-group
        spinbox, "n_search"/"tol"/"min_accept": search-tuning spinboxes}``."""
        host = QtWidgets.QWidget()
        f = QtWidgets.QFormLayout(host); f.setContentsMargins(0, 0, 0, 0); f.setSpacing(4)

        def _row(pairs):
            h = QtWidgets.QHBoxLayout(); h.setSpacing(4); h.setContentsMargins(0, 0, 0, 0)
            for label, w in pairs:
                lw = QtWidgets.QLabel(label)
                lw.setAlignment(QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter)
                h.addWidget(lw); h.addWidget(w)
            h.addStretch(1)
            return h

        a = _fspin(0.1, 1000.0, 4, 5.0, "Å")
        a.setToolTip("Known/candidate cell edge length a. Default: 5.0 Å.")
        b = _fspin(0.1, 1000.0, 4, 5.0, "Å")
        b.setToolTip("Known/candidate cell edge length b. Default: 5.0 Å.")
        c = _fspin(0.1, 1000.0, 4, 5.0, "Å")
        c.setToolTip("Known/candidate cell edge length c. Default: 5.0 Å.")
        f.addRow(_row([("a:", a), ("b:", b), ("c:", c)]))
        alpha = _fspin(1.0, 179.0, 2, 90.0, "°")
        alpha.setToolTip("Known/candidate cell angle α. Default: 90.0°.")
        beta = _fspin(1.0, 179.0, 2, 90.0, "°")
        beta.setToolTip("Known/candidate cell angle β. Default: 90.0°.")
        gamma = _fspin(1.0, 179.0, 2, 90.0, "°")
        gamma.setToolTip("Known/candidate cell angle γ. Default: 90.0°.")
        f.addRow(_row([("α:", alpha), ("β:", beta), ("γ:", gamma)]))

        # Capped to the same width _fspin() uses -- a bare QFormLayout field
        # widget otherwise stretches to fill the whole column, and with
        # right-aligned text (_NoScrollSpinBox's default) the value renders
        # off past the visible edge of this scrollable middle column.
        sg = _NoScrollSpinBox(); sg.setRange(1, 230); sg.setValue(1)
        sg.setMaximumWidth(104)
        sg.setToolTip(
            "International Tables space-group number. Used only as a "
            "post-hoc systematic-absence sanity check on the accepted "
            "match -- it does NOT constrain the orientation search itself, "
            "which uses the cell above only. Default: 1 (P1, no absences "
            "checked).")
        f.addRow("space group:", sg)

        n_search = _NoScrollSpinBox(); n_search.setRange(1_000, 5_000_000)
        n_search.setSingleStep(10_000)
        n_search.setValue(solve_pipeline.RANDOM_SEARCH_N_DEFAULT)
        n_search.setMaximumWidth(104)
        n_search.setToolTip(
            "Number of random trial orientations of the known cell tried "
            "against the measured g-vectors when searching for a match. "
            f"Default: {solve_pipeline.RANDOM_SEARCH_N_DEFAULT:,}.")
        tol = _fspin(0.01, 1.0, 3, solve_pipeline.RANDOM_SEARCH_TOL_DEFAULT)
        tol.setToolTip(
            "Acceptance tolerance (fractional-HKL units) for deciding "
            "whether a g-vector matches an integer HKL under a trial "
            f"orientation. Default: {solve_pipeline.RANDOM_SEARCH_TOL_DEFAULT:g}.")
        f.addRow(_twocol("search count:", n_search, "tol:", tol))
        min_accept = _NoScrollSpinBox(); min_accept.setRange(3, 100_000)
        min_accept.setValue(solve_pipeline.RANDOM_SEARCH_MIN_ACCEPT_DEFAULT)
        min_accept.setMaximumWidth(104)
        min_accept.setToolTip(
            "Minimum number of matched reflections required for a trial "
            "orientation to be accepted as a successful index/match. "
            f"Default: {solve_pipeline.RANDOM_SEARCH_MIN_ACCEPT_DEFAULT}.")
        f.addRow("min accept:", min_accept)

        return {"widget": host, "form": f, "a": a, "b": b, "c": c,
                "alpha": alpha, "beta": beta, "gamma": gamma, "sg": sg,
                "n_search": n_search, "tol": tol, "min_accept": min_accept}

    @staticmethod
    def _known_structure_cell(ks: dict) -> tuple:
        return (ks["a"].value(), ks["b"].value(), ks["c"].value(),
                ks["alpha"].value(), ks["beta"].value(), ks["gamma"].value())

    def _on_index_method_changed(self, index: int):
        self._ab_free_params.setVisible(index == 0)
        self._sigma_g_box.setVisible(index == 0)
        self._ks3["widget"].setVisible(index == 1)

    def _run_index(self):
        if self._index_method.currentIndex() == 0:
            self._run_ab_initio()
        else:
            self._run_known_structure_index()

    def _run_ab_initio(self):
        if self._worker is not None and self._worker.isRunning():
            return
        if self._candidate_df is None:
            self._ensure_candidate_pool()
        if self._candidate_df is None or len(self._candidate_df) == 0:
            self._warn_or_record("No candidates", "Run the Material Filter first (or untick it to use all spots)."); return
        cfg = {
            "candidate_df": self._candidate_df, "sigma_g": self._sigma_g.value(),
            "min_reflections": self._min_refl.value(), "pooled_dir": self._pooled_dir,
            "tol": self._tol_override.value(),
        }
        self._ab_btn.setEnabled(False)
        self._prog.setVisible(True)
        self._log.append("─" * 40 + "\nRunning ab-initio indexing…")
        self._worker = SolveCellWorker("ab_initio", cfg, parent=self)
        self._worker.log_line.connect(self._log.append)
        self._worker.finished.connect(self._on_ab_initio_done)
        self._worker.failed.connect(lambda msg: self._on_stage_fail("Ab-initio index", msg, self._ab_btn))
        self._worker.start()

    def _run_known_structure_index(self):
        if self._worker is not None and self._worker.isRunning():
            return
        if self._candidate_df is None:
            self._ensure_candidate_pool()
        if self._candidate_df is None or len(self._candidate_df) == 0:
            self._warn_or_record("No candidates", "Run the Material Filter first (or untick it to use all spots)."); return
        known_cell = self._known_structure_cell(self._ks3)
        self._known_structure_g_2pi = self._candidate_df[
            ["qsample_x", "qsample_y", "qsample_z"]].to_numpy()
        cfg = {
            "g_2pi": self._known_structure_g_2pi, "known_cell": known_cell,
            "space_group": self._ks3["sg"].value(),
            "tol": self._ks3["tol"].value(), "n_search": self._ks3["n_search"].value(),
            "min_accept": self._ks3["min_accept"].value(),
            "sigma_g": self._sigma_g.value(), "pooled_dir": self._pooled_dir,
        }
        self._ab_btn.setEnabled(False)
        self._refine_btn.setEnabled(False)
        self._prog.setVisible(True)
        self._log.append(
            "─" * 40 + f"\nIndexing (known structure, cell="
            f"{tuple(round(v, 4) for v in known_cell)})…")
        self._worker = SolveCellWorker("index_known_cell", cfg, parent=self)
        self._worker.log_line.connect(self._log.append)
        self._worker.finished.connect(self._on_index_known_structure_done)
        self._worker.failed.connect(lambda msg: self._on_stage_fail("Index", msg, self._ab_btn))
        self._worker.start()

    def _on_index_known_structure_done(self, result: dict):
        self._ab_btn.setEnabled(True); self._prog.setVisible(False)
        if not result.get("success"):
            notes = "; ".join(result.get("notes", [])) or "no notes"
            diag = result.get("diagnostics", {})
            self._ab_status.setText(f"No match found: {notes}")
            self._log.append(f"Known-structure index: negative result -- {notes}")
            if diag:
                self._log.append(
                    f"  best_n={diag.get('best_n')} null_mean={diag.get('null_mean', 0):.1f} "
                    f"z={diag.get('z_score', float('nan')):.2f}")
            self._finish_stage("index", note=f"no match: {notes}")
            return
        mask = result["indexed_mask"]
        claimed_index = self._candidate_df.index[mask]
        g_2pi = self._known_structure_g_2pi
        xyz = (g_2pi[mask, 0], g_2pi[mask, 1], g_2pi[mask, 2])
        panel_ids = (self._candidate_df.loc[claimed_index, "panel_id"].to_numpy()
                     if "panel_id" in self._candidate_df.columns else None)
        self._ab_status.setText(
            f"success=True  indexed {int(mask.sum())}/{len(self._candidate_df)}, "
            f"a={result['cell'][0]:.4g} Å, rms_drlv={result['rms_drlv']:.4g}")
        self._log.append(
            f"Known-structure index: cell={tuple(round(v, 4) for v in result['cell'])} "
            f"rms_drlv={result['rms_drlv']:.5f}")
        for note in result.get("notes", []):
            self._log.append(f"  note: {note}")
        if self._round1_domain_index is not None:
            self._replace_domain(self._round1_domain_index, "known structure (manual)",
                                  result, claimed_index, xyz, panel_ids)
        else:
            self._add_domain("known structure (manual)", result, claimed_index, xyz, panel_ids,
                             round1=True)
        self._finish_stage("index", note="known-structure match; Domain 1 refined")

    def _on_ab_initio_done(self, result: dict):
        self._ab_btn.setEnabled(True); self._prog.setVisible(False)
        res = result["ab_initio_result"]
        self._ab_initio_raw = result["ab_initio_raw"]
        self._g_2pi = result["g_2pi"]
        self._sigma_g_used = result["sigma_g"]

        self._ab_status.setText(
            f"success={res['success']}  indexed {res['n_indexed']}/{res['n_reflections']} "
            f"({res['indexed_fraction'] * 100:.1f}%)")
        self._log.append(f"Ab-initio: success={res['success']} "
                         f"indexed {res['n_indexed']}/{res['n_reflections']}")
        for note in res["notes"]:
            self._log.append(f"  note: {note}")
        self._refine_btn.setEnabled(bool(res["success"]))
        self._mark_sc_dirty("index")

        if not res["success"]:
            self._finish_stage("index", note="ab-initio did not succeed: " + "; ".join(res["notes"]))
            return

        self._refresh_recip_view()
        self._finish_stage("index", note="ab-initio succeeded; run refine next")

    # ── stage 4: refine ─────────────────────────────────────────────

    def _run_refine(self):
        if self._worker is not None and self._worker.isRunning():
            return
        if self._ab_initio_raw is None or not self._ab_initio_raw.success:
            self._warn_or_record("No ab-initio result", "Run Ab-initio Index first."); return
        cfg = {
            "ab_initio_raw": self._ab_initio_raw, "g_2pi": self._g_2pi,
            "sigma_g": self._sigma_g_used, "pooled_dir": self._pooled_dir,
        }
        self._refine_btn.setEnabled(False)
        self._prog.setVisible(True)
        self._log.append("─" * 40 + "\nRunning refinement…")
        self._worker = SolveCellWorker("refine", cfg, parent=self)
        self._worker.log_line.connect(self._log.append)
        self._worker.finished.connect(self._on_refine_done)
        self._worker.failed.connect(lambda msg: self._on_stage_fail("Refine", msg, self._refine_btn))
        self._worker.start()

    def _on_refine_done(self, result: dict):
        self._refine_btn.setEnabled(True); self._prog.setVisible(False)
        r = result["refine_result"]
        self._log.append(
            f"Refine complete: cell={tuple(round(v, 4) for v in r['cell'])} "
            f"rms_drlv={r['rms_drlv']:.5f} holohedry={r['holohedry_system']}")
        mask = self._ab_initio_raw.indexed_mask
        claimed_index = self._candidate_df.index[mask]
        xyz = (self._g_2pi[mask, 0], self._g_2pi[mask, 1], self._g_2pi[mask, 2])
        panel_ids = (self._candidate_df.loc[claimed_index, "panel_id"].to_numpy()
                     if "panel_id" in self._candidate_df.columns else None)
        if self._round1_domain_index is not None:
            self._replace_domain(self._round1_domain_index, "free (ab-initio)", r, claimed_index, xyz, panel_ids)
        else:
            self._add_domain("free (ab-initio)", r, claimed_index, xyz, panel_ids, round1=True)
        self._finish_stage("refine")

    def _populate_result_grid(self, r: dict):
        grid = self._param_grid
        while grid.count():
            item = grid.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        names = ["a", "b", "c", "α", "β", "γ"]
        pairs = []
        for name, val, sig in zip(names, r["cell"], r["cell_sigma"]):
            unit = " Å" if name in ("a", "b", "c") else "°"
            sig_text = f" ± {sig:.4g}" if sig == sig else ""
            pairs.append((name, f"{val:.5g}{unit}{sig_text}"))
        conv_lengths = ", ".join(f"{v:.5g}" for v in r["conventional_cell"][:3])
        pairs.append(("conventional", f"{r['conventional_system']} ({conv_lengths})"))
        pairs.append(("holohedry", f"{r['holohedry_system']} (order {r['holohedry_order']})"))
        pairs.append(("rms_drlv", f"{r['rms_drlv']:.5g}"))
        pairs.append(("n_reflections", str(r["n_reflections"])))
        from midas_gui.solve_cell import cell_report as cell_rep
        pairs.insert(6, ("volume", f"{cell_rep.cell_volume(r['cell']):.2f} Å³"))
        pairs.append(("more", "see the Unit cell tab: reduced cell, closest known lattices, "
                              "symmetry vs tolerance, 3D cell"))
        for row, (key, val) in enumerate(pairs):
            k = QtWidgets.QLabel(f"{key}:")
            k.setStyleSheet("font-weight:600;font-size:12px")
            v = QtWidgets.QLabel(val)
            v.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
            grid.addWidget(k, row, 0, QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter)
            grid.addWidget(v, row, 1, QtCore.Qt.AlignVCenter)
        grid.setColumnStretch(2, 1)

    # ── domain list (round 1's refine result + every "index remaining" round) ──

    def _on_domain_selected(self, row: int):
        if row < 0 or row >= len(self._domains):
            return
        self._populate_result_grid(self._domains[row]["result"])
        self._refresh_cell_view(row)
        self._refresh_overlays()

    def _refresh_cell_view(self, row: int):
        """Feed the Unit cell tab (and its phase comparison) with domain ``row``'s fit."""
        from midas_gui.solve_cell import cell_report as cell_rep
        d = self._domains[row]
        self._cell_view.set_result(
            d["label"], d["result"],
            cell_rep.extra_refs_from_materials(self._material_panel.materials()))

    def _add_domain(self, method: str, result: dict, claimed_index, xyz, panel_ids=None,
                    *, round1: bool = False) -> int:
        """Append a new solved domain and return its index in
        ``self._domains``. ``claimed_index`` is the set of ``candidate_df``
        row labels this domain claims (never overlapping an earlier domain's
        claim -- see ``_leftover_df``). ``panel_ids`` is an optional array
        parallel to ``xyz`` (``None`` when the source had no ``panel_id``
        column), used by the Panel color mode. ``round1`` marks it as the
        domain a re-run of round 1 (Refine / known-structure index) replaces;
        set here, before the project record is written, so a restored project
        replaces it too instead of appending a duplicate."""
        label = f"Domain {len(self._domains) + 1}"
        self._domains.append({"label": label, "method": method, "result": result,
                              "xyz": xyz, "claimed_index": claimed_index, "panel_ids": panel_ids})
        self._claimed_index = (claimed_index if self._claimed_index is None
                               else self._claimed_index.union(claimed_index))
        self._add_domain_item(self._domains[-1])
        self._domain_list.setCurrentRow(len(self._domains) - 1)
        if round1:
            self._round1_domain_index = len(self._domains) - 1
        self._update_leftover_status()
        self._update_multidomain_plot()
        self._mark_sc_dirty("index")
        return len(self._domains) - 1

    def _replace_domain(self, idx: int, method: str, result: dict, claimed_index, xyz, panel_ids=None):
        """Re-running Refine (round 1) re-derives the same domain rather than
        appending a duplicate -- the claimed-index union is rebuilt from
        scratch across every domain so a shrunk ``indexed_mask`` on rerun
        correctly releases rows it no longer claims."""
        label = self._domains[idx]["label"]
        self._domains[idx] = {"label": label, "method": method, "result": result,
                              "xyz": xyz, "claimed_index": claimed_index, "panel_ids": panel_ids,
                              "hidden": bool(self._domains[idx].get("hidden"))}
        self._claimed_index = None
        for d in self._domains:
            self._claimed_index = (d["claimed_index"] if self._claimed_index is None
                                   else self._claimed_index.union(d["claimed_index"]))
        self._domain_list.item(idx).setText(self._domain_text(self._domains[idx]))
        self._domain_list.setCurrentRow(idx)
        self._update_leftover_status()
        self._update_multidomain_plot()
        self._mark_sc_dirty("index")

    # ── phase identification / panel omega alignment ─────────────────

    def _ensure_pool_for_tools(self) -> bool:
        if self._candidate_df is None:
            self._ensure_candidate_pool()
        if self._candidate_df is None or len(self._candidate_df) == 0:
            self._warn_or_record("No candidates", "Run Ingest (and the Material filter, or untick it) first.")
            return False
        return True

    def _run_phase_screen(self):
        if self._worker is not None and self._worker.isRunning():
            return
        if not self._ensure_pool_for_tools():
            return
        cfg = {"g_2pi": self._candidate_df[["qsample_x", "qsample_y", "qsample_z"]].to_numpy(),
               "tol": 0.10, "n_decoys": 20}
        self._phase_btn.setEnabled(False); self._ab_btn.setEnabled(False)
        self._prog.setVisible(True)
        self._log.append("─" * 40 + "\nIdentifying phase: every candidate vs same-volume random lattices…")
        self._worker = SolveCellWorker("screen_phases", cfg, parent=self)
        self._worker.log_line.connect(self._log.append)
        self._worker.finished.connect(self._on_phase_screen_done)
        self._worker.failed.connect(lambda msg: (self._phase_btn.setEnabled(True),
                                                 self._on_stage_fail("Identify phase", msg, self._ab_btn)))
        self._worker.start()

    def _on_phase_screen_done(self, result: dict):
        self._phase_btn.setEnabled(True); self._ab_btn.setEnabled(self._candidate_df is not None)
        self._prog.setVisible(False)
        self._phase_rows = result["rows"]
        self._store_report("phase_screen", {"rows": self._phase_rows})
        top = self._phase_rows[0] if self._phase_rows else None
        note = (f"{top['name']}: {top['best_n']}/{top['n_spots']} spots vs decoys "
                f"{top['decoy_mean']:.0f}±{top['decoy_sd']:.0f} (max {top['decoy_max']}), z={top['z']:.1f} "
                f"-> {top['verdict']}") if top else "no phases"
        self._ab_status.setText("Best phase: " + note)
        self._log.append("Best phase: " + note)
        self._finish_stage("phase", note=note)
        if not self._agent_mode:
            self._show_phase_dialog(self._phase_rows)

    def _show_phase_dialog(self, rows: list):
        dlg = QtWidgets.QDialog(self)
        dlg.setWindowTitle("Identify phase")
        dlg.setAttribute(QtCore.Qt.WA_DeleteOnClose)
        dlg.resize(820, 520)
        lv = QtWidgets.QVBoxLayout(dlg)
        intro = QtWidgets.QLabel(
            "Each candidate lattice is matched against the candidate spots over random orientations. The "
            "<b>decoys</b> are random lattices of the same volume, which fit the same number of spots by "
            "luck; a phase is <b>supported</b> only if it beats every decoy and is ≥4σ above their mean. "
            "Lattice agreement only — no intensities or atoms.")
        intro.setWordWrap(True)
        lv.addWidget(intro)
        tbl = QtWidgets.QTableWidget(len(rows), 6)
        tbl.setHorizontalHeaderLabels(["Phase", "Spots matched", "Decoys mean ± sd (max)", "z", "Verdict", "Cell volume Å³"])
        tbl.verticalHeader().setVisible(False)
        tbl.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        tbl.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        tbl.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        colors = {"supported": "#38d9a9", "weak": "#ffa94d", "not distinguished": "#9a9a9a"}
        from PyQt5 import QtGui
        for r, row in enumerate(rows):
            vals = [row["name"], f"{row['best_n']} / {row['n_spots']}",
                    f"{row['decoy_mean']:.1f} ± {row['decoy_sd']:.1f} ({row['decoy_max']})",
                    f"{row['z']:.1f}", row["verdict"], f"{row['volume']:.1f}"]
            for c, v in enumerate(vals):
                it = QtWidgets.QTableWidgetItem(v)
                if c == 4:
                    it.setForeground(QtGui.QColor(colors.get(row["verdict"], "#9a9a9a")))
                tbl.setItem(r, c, it)
        tbl.resizeColumnsToContents()
        tbl.horizontalHeader().setStretchLastSection(True)
        if rows:
            tbl.selectRow(0)
        lv.addWidget(tbl, stretch=1)
        btns = QtWidgets.QHBoxLayout()
        align = S.primary_btn("Align panels with selected phase")
        known = QtWidgets.QPushButton("Use as known structure")
        close = QtWidgets.QPushButton("Close")
        sel = lambda: rows[tbl.currentRow()] if 0 <= tbl.currentRow() < len(rows) else None
        align.clicked.connect(lambda: (self._run_align_panels(sel()["primitive_cell"], sel()["UB"], sel()["name"])
                                       if sel() else None, dlg.accept()))
        known.clicked.connect(lambda: (self.use_phase_as_known_structure(sel()["name"]) if sel() else None))
        close.clicked.connect(dlg.reject)
        btns.addStretch(1); btns.addWidget(align); btns.addWidget(known); btns.addWidget(close)
        lv.addLayout(btns)
        self._phase_dlg = dlg
        dlg.show()

    def use_phase_as_known_structure(self, name: str) -> bool:
        """Fill the Known-structure form (step 3) with a screened phase's primitive cell and switch
        the index method to it."""
        row = next((r for r in (self._phase_rows or []) if r["name"] == name), None)
        if row is None:
            return False
        for key, val in zip(("a", "b", "c", "alpha", "beta", "gamma"), row["primitive_cell"]):
            self._ks3[key].setValue(float(val))
        self._index_method.setCurrentIndex(1)
        self._log.append(f"Known structure set to {name}'s primitive cell: "
                         f"{', '.join(f'{v:.4f}' for v in row['primitive_cell'])}")
        return True

    def _run_align_panels_from_domain(self, row: Optional[int] = None):
        row = self._current_domain_index() if row is None else row
        if row is None:
            self._warn_or_record("Align panels", "Solve a domain first (or use Identify phase…, which "
                                                 "offers 'Align panels with selected phase')."); return
        d = self._domains[row]
        self._run_align_panels(tuple(d["result"]["cell"]), np.asarray(d["result"]["UB"], float),
                               f"{d['label']}'s lattice")

    def _run_align_panels(self, cell, UB0, what: str):
        if self._worker is not None and self._worker.isRunning():
            return
        if not self._ensure_pool_for_tools():
            return
        df = self._candidate_df
        need = ("qlab_x", "qlab_y", "qlab_z", "omega_deg", "panel_id")
        if any(c not in df.columns for c in need):
            self._warn_or_record("Align panels", "The spot table has no lab-frame q / panel ids; re-run Ingest."); return
        if df["panel_id"].nunique() < 2:
            self._warn_or_record("Align panels", "Only one panel has spots; there is nothing to align."); return
        cfg = {"qlab": df[["qlab_x", "qlab_y", "qlab_z"]].to_numpy(), "omega_deg": df["omega_deg"].to_numpy(),
               "panel_id": df["panel_id"].to_numpy(), "cell": tuple(float(v) for v in cell), "UB0": UB0, "tol": 0.08}
        self._align_what = what
        self._align_btn.setEnabled(False)
        self._prog.setVisible(True)
        self._log.append("─" * 40 + f"\nAligning panels' omega with {what}…")
        self._worker = SolveCellWorker("align_panels", cfg, parent=self)
        self._worker.log_line.connect(self._log.append)
        self._worker.finished.connect(self._on_align_done)
        self._worker.failed.connect(lambda msg: (self._align_btn.setEnabled(True),
                                                 self._on_stage_fail("Align panels", msg, self._ab_btn)))
        self._worker.start()

    def _on_align_done(self, result: dict):
        self._align_btn.setEnabled(True)
        self._prog.setVisible(False)
        self._align_result = result
        self._store_report("panel_alignment", result)
        offs = ", ".join(f"panel {p}: {v:+.2f}°" for p, v in sorted(result["offsets"].items()))
        note = (f"matched {result['n_matched_before']} → {result['n_matched_after']} of {result['n_spots']} "
                f"(tol {result['tol']:g}); rms {result['rms_before']:.4f} → {result['rms_after']:.4f} Å⁻¹; {offs}")
        self._ab_status.setText("Panel alignment: " + note)
        self._log.append("Panel alignment: " + note)
        self._finish_stage("align", note=note)
        if not self._agent_mode:
            resp = QtWidgets.QMessageBox.question(
                self, "Align panels",
                f"With {self._align_what} the best per-panel omega offsets are:\n\n{offs}\n\n"
                f"Spots matching the lattice: {result['n_matched_before']} → {result['n_matched_after']} of "
                f"{result['n_spots']}; rms {result['rms_before']:.4f} → {result['rms_after']:.4f} Å⁻¹.\n\n"
                "Apply these offsets? Each panel's start and end omega move by its offset, the existing spots "
                "are re-expressed, and indexing results are cleared (the material filter must be re-run). "
                "This assumes the lattice hypothesis is right.",
                QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No, QtWidgets.QMessageBox.No)
            if resp == QtWidgets.QMessageBox.Yes:
                self.apply_panel_offsets()

    def apply_panel_offsets(self, offsets: Optional[dict] = None) -> dict:
        """Shift every panel's start/end omega by its offset and re-express the existing spots
        (omega, q in the sample frame, the as-run geometry record). Clears indexing results, which
        were computed at the old omegas. Returns the offsets applied ({} if none are available)."""
        from midas_gui.solve_cell import panel_align
        offsets = offsets or (self._align_result or {}).get("offsets")
        if not offsets or self._spots_df is None:
            return {}
        offsets = {int(p): float(v) for p, v in offsets.items()}
        for pid, card in self._panels.items():
            dlt = offsets.get(pid, 0.0)
            if dlt:
                card._ome_start.setValue(card._ome_start.value() + dlt)
                card._ome_end.setValue(card._ome_end.value() + dlt)
        for attr in ("_spots_df", "_flagged_df", "_candidate_df"):
            df = getattr(self, attr)
            if df is None or "qlab_x" not in df.columns:
                continue
            om, qs = panel_align.apply_omega_offsets(
                df[["qlab_x", "qlab_y", "qlab_z"]].to_numpy(), df["omega_deg"].to_numpy(),
                df["panel_id"].to_numpy(), offsets)
            df = df.copy()
            df["omega_deg"] = om
            df[["qsample_x", "qsample_y", "qsample_z"]] = qs
            setattr(self, attr, df)
        for key, prec in ((self._sc_ingest_meta or {}).get("panels") or {}).items():
            dlt = offsets.get(int(key), 0.0)
            if not dlt:
                continue
            if prec.get("geometry_cfg"):
                prec["geometry_cfg"]["omega_ref_deg"] = float(prec["geometry_cfg"]["omega_ref_deg"]) + dlt
            fields = ((prec.get("state") or {}).get("fields") or {})
            for k in ("ome_start", "ome_end"):
                if k in fields:
                    fields[k] = float(fields[k]) + dlt
        if self._sc_ingest_meta is not None:
            self._sc_ingest_meta.setdefault("applied_panel_offsets", []).append(
                {str(p): v for p, v in offsets.items()})
        # everything downstream was computed at the old omegas
        self._reset_ingest_results()
        self._viz_products = {k: v for k, v in self._viz_products.items() if k == "frame_manifest"}
        self._viz_unsaved = set()
        if self._spots_df is not None and not self._material_panel.filter_enabled():
            self._ensure_candidate_pool()
        self._refresh_recip_view()
        self._refresh_detector_preview()
        self._mark_sc_dirty("ingest")
        self._log.append("Applied panel omega offsets: " + ", ".join(
            f"panel {p}: {v:+.2f}°" for p, v in sorted(offsets.items())) +
            ". Indexing results were cleared; run the material filter and indexing again.")
        return offsets

    def _add_domain_item(self, d: dict):
        """Append a list row for domain ``d``; its checkbox is the domain's visibility."""
        item = QtWidgets.QListWidgetItem(self._domain_text(d))
        item.setFlags(item.flags() | QtCore.Qt.ItemIsUserCheckable)
        item.setCheckState(QtCore.Qt.Unchecked if d.get("hidden") else QtCore.Qt.Checked)
        self._domain_list.blockSignals(True)
        try:
            self._domain_list.addItem(item)
        finally:
            self._domain_list.blockSignals(False)

    def _on_domain_item_changed(self, item):
        row = self._domain_list.row(item)
        if not 0 <= row < len(self._domains):
            return
        hidden = item.checkState() != QtCore.Qt.Checked
        if bool(self._domains[row].get("hidden")) == hidden:
            return
        self._domains[row]["hidden"] = hidden
        self._after_visibility_change()

    def _set_domain_visibility(self, visible_rows: set):
        """Show exactly ``visible_rows`` (indices), hide the rest."""
        self._domain_list.blockSignals(True)
        try:
            for i, d in enumerate(self._domains):
                d["hidden"] = i not in visible_rows
                self._domain_list.item(i).setCheckState(
                    QtCore.Qt.Unchecked if d["hidden"] else QtCore.Qt.Checked)
        finally:
            self._domain_list.blockSignals(False)
        self._after_visibility_change()

    def _after_visibility_change(self):
        self._mark_sc_dirty("index")
        self._refresh_recip_view()
        self._refresh_detector_preview()
        self._update_multidomain_plot()

    def _hidden_spot_ids(self) -> set:
        """Spot ids of every domain the user has hidden."""
        out = set()
        if self._candidate_df is not None:
            for d in self._domains:
                if d.get("hidden"):
                    sub = self._candidate_df.loc[d["claimed_index"]]
                    out.update(sub["spot_id"] if "spot_id" in sub else sub.index)
        return out

    def _domain_context_menu(self, pos):
        row = self._domain_list.row(self._domain_list.itemAt(pos)) if self._domain_list.itemAt(pos) else -1
        menu = QtWidgets.QMenu(self)
        if row >= 0:
            menu.addAction("Re-assign spots to this domain", lambda: self._reassign_domain(row))
            menu.addAction("Align panels using this domain's lattice", lambda: self._run_align_panels_from_domain(row))
            menu.addAction("Delete this domain", lambda: self._delete_domain(row))
            menu.addSeparator()
            menu.addAction("Show only this domain", lambda: self._set_domain_visibility({row}))
        if self._domains:
            menu.addAction("Show all domains", lambda: self._set_domain_visibility(set(range(len(self._domains)))))
            menu.addAction("Hide all domains", lambda: self._set_domain_visibility(set()))
        if not menu.isEmpty():
            menu.exec_(self._domain_list.viewport().mapToGlobal(pos))

    def _rebuild_domain_list(self, select: Optional[int] = None):
        self._domain_list.blockSignals(True)
        try:
            self._domain_list.clear()
        finally:
            self._domain_list.blockSignals(False)
        for d in self._domains:
            self._add_domain_item(d)
        if self._domains:
            self._domain_list.setCurrentRow(len(self._domains) - 1 if select is None
                                            else min(max(select, 0), len(self._domains) - 1))

    def _recompute_claims(self):
        self._claimed_index = None
        for d in self._domains:
            self._claimed_index = (d["claimed_index"] if self._claimed_index is None
                                   else self._claimed_index.union(d["claimed_index"]))

    def _delete_domain(self, row: Optional[int] = None):
        """Remove an indexed solution. Its spots go back to the unassigned pool."""
        row = self._domain_list.currentRow() if row is None else row
        if not 0 <= row < len(self._domains):
            self._warn_or_record("Delete domain", "Select a domain first."); return
        d = self._domains[row]
        if not self._agent_mode:
            resp = QtWidgets.QMessageBox.question(
                self, "Delete domain",
                f"Delete '{d['label']}' ({len(d['claimed_index'])} spots)? Its spots become unassigned "
                "again. Other domains are not changed.",
                QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No, QtWidgets.QMessageBox.No)
            if resp != QtWidgets.QMessageBox.Yes:
                return
        del self._domains[row]
        if self._round1_domain_index is not None:
            if self._round1_domain_index == row:
                self._round1_domain_index = None
            elif self._round1_domain_index > row:
                self._round1_domain_index -= 1
        # per-domain products are keyed by list position: drop them, they rebuild on demand
        for name in [k for k in self._viz_products if k.startswith("domain_") and k.endswith("_predictions")]:
            self._viz_products.pop(name, None)
            self._viz_unsaved.discard(name)
        self._lattice_key, self._lattice_rows = None, None
        self._missing_sig = None
        self._recompute_claims()
        self._rebuild_domain_list(select=min(row, len(self._domains) - 1))
        if not self._domains:
            self._cell_view.set_result("", None)
            for i in reversed(range(self._param_grid.count())):
                w = self._param_grid.takeAt(i).widget()
                if w is not None:
                    w.deleteLater()
        self._log.append(f"Deleted {d['label']}; its {len(d['claimed_index'])} spots are unassigned again.")
        self._update_leftover_status()
        self._update_multidomain_plot()
        self._refresh_recip_view()
        self._refresh_detector_preview()
        self._refresh_overlays()
        self._mark_sc_dirty("index")

    def _reassign_domain(self, row: Optional[int] = None):
        """Re-test every spot this domain may own against its refined orientation, refit from the
        enlarged set, repeat until stable (spots owned by other domains are left alone)."""
        from midas_gui.solve_cell import assign
        row = self._domain_list.currentRow() if row is None else row
        if not 0 <= row < len(self._domains) or self._candidate_df is None:
            self._warn_or_record("Re-assign spots", "Select a solved domain first."); return
        d = self._domains[row]
        UB = d["result"].get("UB")
        if UB is None:
            self._warn_or_record("Re-assign spots", "This domain has no orientation matrix."); return
        cdf = self._candidate_df
        g = cdf[["qsample_x", "qsample_y", "qsample_z"]].to_numpy(float)
        others = set()
        for j, o in enumerate(self._domains):
            if j != row:
                others.update(o["claimed_index"])
        available = np.array([i not in others for i in cdf.index])
        QtWidgets.QApplication.setOverrideCursor(QtCore.Qt.WaitCursor)
        try:
            out = assign.reassign_spots(UB, g, available, tol=self._tol_override.value(),
                                        sigma_g=self._sigma_g.value())
        finally:
            QtWidgets.QApplication.restoreOverrideCursor()
        before = len(d["claimed_index"])
        if out["result"] is None:
            self._log.append(f"Re-assign {d['label']}: only {int(out['mask'].sum())} spots fit within "
                             f"{self._tol_override.value():g}; kept the current assignment.")
            return
        claimed = cdf.index[out["mask"]]
        xyz = (g[out["mask"], 0], g[out["mask"], 1], g[out["mask"], 2])
        panel_ids = cdf.loc[claimed, "panel_id"].to_numpy() if "panel_id" in cdf.columns else None
        hidden = d.get("hidden", False)
        self._replace_domain(row, d["method"], out["result"], claimed, xyz, panel_ids)
        self._domains[row]["hidden"] = hidden
        self._log.append(
            f"Re-assigned {d['label']}: {before} -> {len(claimed)} spots in {out['n_iter']} iteration(s) "
            f"({'converged' if out['converged'] else 'not converged'}); tolerance {self._tol_override.value():g}. "
            f"New cell: {', '.join(f'{v:.4g}' for v in out['result']['cell'])}")
        self._refresh_overlays()

    @staticmethod
    def _domain_text(d: dict) -> str:
        return (f"{d['label']} ({d['method']}): {len(d['claimed_index'])} spots, "
                f"a={d['result']['cell'][0]:.4g} Å")

    def _leftover_df(self):
        """``candidate_df`` rows no domain has claimed yet -- ``None`` before
        diamond filtering has even produced a candidate pool."""
        if self._candidate_df is None:
            return None
        if self._claimed_index is None:
            return self._candidate_df
        remaining = self._candidate_df.index.difference(self._claimed_index)
        return self._candidate_df.loc[remaining]

    def _update_leftover_status(self):
        df = self._leftover_df()
        n = 0 if df is None else len(df)
        self._leftover_status.setText(f"{n} spot(s) not yet assigned to a domain")
        self._leftover_btn.setEnabled(n > 0 and len(self._domains) > 0)
        self._ks5_fill_btn.setEnabled(len(self._domains) > 0)
        self._sync_structure_stages()

    # ── stages 6-8: structure (solve_cell_structure_view.StructureStages) ──

    def _log_line(self, text: str):
        self._log.append(text)

    def _structure_domains(self) -> list:
        return [d for d in self._domains if not d.get("hidden")]

    def _sync_structure_stages(self):
        """Enable steps 6-8 when a domain exists, and clear their results when the
        spots or the domains they were computed from changed."""
        st = getattr(self, "_structure", None)
        if st is None:
            return
        sig = (id(self._spots_df), id(self._candidate_df),
               tuple((d["label"], len(d["claimed_index"]),
                      round(float(np.nansum(np.asarray(d["result"].get("UB", np.nan), float))), 9))
                     for d in self._domains))
        if self._structure_sig is not None and sig != self._structure_sig:
            st.invalidate("the spots or domains changed")
        self._structure_sig = sig
        st.update_enabled(bool(self._structure_domains()) and self._sc_ingest_meta is not None)

    def _structure_session(self) -> Optional[dict]:
        """The in-memory analysis in ``project.read_solve_cell``'s shape, for
        ``structure.inputs_from_record`` (visible domains only)."""
        if self._spots_df is None or self._sc_ingest_meta is None:
            return None
        panels = {}
        for k in self._sc_ingest_meta.get("panels", {}):
            pid = int(k)
            mask = (self._ingest_preview_by_panel.get(pid) or {}).get("mask")
            panels[solve_pipeline.panel_dir_name(pid)] = {} if mask is None else {"mask": np.asarray(mask)}
        doms = self._structure_domains()
        return {
            "ingest": {"meta": self._sc_ingest_meta, "spots_df": self._spots_df, "panels": panels},
            "diamond": {"flagged_df": self._flagged_df} if self._flagged_df is not None else None,
            "index": {"meta": {"domains": [{"label": d["label"], "result": d["result"]} for d in doms]},
                      "domains": [{"claimed_index": np.asarray(d["claimed_index"])} for d in doms]},
        }

    def _on_structure_records(self, records: dict):
        self._structure_view.set_records(records)
        if getattr(self, "_ov_pred", None) is not None and self._ov_pred.isChecked():
            self._refresh_overlays()          # lattice points use step 6's raw-frame search
        if records:
            self._view_tabs.setCurrentWidget(self._structure_view)

    # ── stage 5: index remaining spots ──────────────────────────────

    def _on_leftover_method_changed(self, index: int):
        self._ks5["widget"].setVisible(index == 1)

    def _fill_ks5_from_latest_domain(self):
        if not self._domains:
            return
        cell = self._domains[-1]["result"]["cell"]
        for key, val in zip(("a", "b", "c", "alpha", "beta", "gamma"), cell):
            self._ks5[key].setValue(val)

    def _run_index_remaining(self):
        if self._worker is not None and self._worker.isRunning():
            return
        leftover = self._leftover_df()
        if leftover is None or len(leftover) == 0:
            self._warn_or_record(
                "No remaining spots", "No unassigned spots left to index."); return
        self._leftover_pending_df = leftover
        self._leftover_btn.setEnabled(False)
        self._prog.setVisible(True)

        if self._leftover_method.currentIndex() == 0:
            self._log.append("─" * 40 + "\nIndexing remaining spots (free ab-initio)…")
            cfg = {
                "candidate_df": leftover, "sigma_g": self._sigma_g.value(),
                "min_reflections": self._min_refl.value(), "pooled_dir": self._pooled_dir,
                "tol": self._tol_override.value(),
            }
            self._worker = SolveCellWorker("ab_initio", cfg, parent=self)
            self._worker.log_line.connect(self._log.append)
            self._worker.finished.connect(self._on_leftover_ab_initio_done)
        else:
            known_cell = self._known_structure_cell(self._ks5)
            self._log.append(
                "─" * 40 + f"\nIndexing remaining spots (known structure, cell="
                f"{tuple(round(v, 4) for v in known_cell)})…")
            self._leftover_g_2pi = leftover[["qsample_x", "qsample_y", "qsample_z"]].to_numpy()
            cfg = {
                "g_2pi": self._leftover_g_2pi, "known_cell": known_cell,
                "space_group": self._ks5["sg"].value(),
                "tol": self._ks5["tol"].value(), "n_search": self._ks5["n_search"].value(),
                "min_accept": self._ks5["min_accept"].value(),
                "sigma_g": self._sigma_g_used or solve_pipeline.SIGMA_G_DEFAULT,
                "pooled_dir": self._pooled_dir,
            }
            self._worker = SolveCellWorker("index_known_cell", cfg, parent=self)
            self._worker.log_line.connect(self._log.append)
            self._worker.finished.connect(self._on_leftover_known_cell_done)
        self._worker.failed.connect(
            lambda msg: self._on_stage_fail("Index remaining spots", msg, self._leftover_btn))
        self._worker.start()

    def _on_leftover_ab_initio_done(self, result: dict):
        """Free method, step 1/2: a plain ab-initio pass on the leftover pool.
        On success, chains straight into the refine stage (step 2/2) so one
        click of "Index Remaining Spots" produces one domain, same as round
        1's two-button sequence collapsed into one action."""
        res = result["ab_initio_result"]
        if not res["success"]:
            self._prog.setVisible(False)
            self._leftover_btn.setEnabled(True)
            notes = "; ".join(res["notes"]) or "no notes"
            self._leftover_run_status.setText(f"No new domain found: {notes}")
            self._log.append(f"Index remaining spots: ab-initio did not succeed ({notes}).")
            self._finish_stage("index_remaining", note=f"no new domain: {notes}")
            return
        self._pending_leftover_ab = (result["ab_initio_raw"], result["g_2pi"], self._leftover_pending_df)
        cfg = {
            "ab_initio_raw": result["ab_initio_raw"], "g_2pi": result["g_2pi"],
            "sigma_g": result["sigma_g"], "pooled_dir": self._pooled_dir,
        }
        self._worker = SolveCellWorker("refine", cfg, parent=self)
        self._worker.log_line.connect(self._log.append)
        self._worker.finished.connect(self._on_leftover_refine_done)
        self._worker.failed.connect(
            lambda msg: self._on_stage_fail("Index remaining spots", msg, self._leftover_btn))
        self._worker.start()

    def _on_leftover_refine_done(self, result: dict):
        self._leftover_btn.setEnabled(True); self._prog.setVisible(False)
        r = result["refine_result"]
        ab_raw, g_2pi, leftover_df = self._pending_leftover_ab
        mask = ab_raw.indexed_mask
        claimed_index = leftover_df.index[mask]
        xyz = (g_2pi[mask, 0], g_2pi[mask, 1], g_2pi[mask, 2])
        panel_ids = (leftover_df.loc[claimed_index, "panel_id"].to_numpy()
                     if "panel_id" in leftover_df.columns else None)
        self._leftover_run_status.setText(
            f"New domain: {int(mask.sum())} spots, a={r['cell'][0]:.4g} Å, rms_drlv={r['rms_drlv']:.4g}")
        self._log.append(f"Index remaining spots: new domain, cell={tuple(round(v, 4) for v in r['cell'])}")
        self._add_domain("free (ab-initio)", r, claimed_index, xyz, panel_ids)
        self._finish_stage("index_remaining", note="new domain")

    def _on_leftover_known_cell_done(self, result: dict):
        self._leftover_btn.setEnabled(True); self._prog.setVisible(False)
        if not result.get("success"):
            notes = "; ".join(result.get("notes", [])) or "no notes"
            diag = result.get("diagnostics", {})
            self._leftover_run_status.setText(f"No new domain found: {notes}")
            self._log.append(f"Index remaining spots (known structure): negative result -- {notes}")
            if diag:
                self._log.append(
                    f"  best_n={diag.get('best_n')} null_mean={diag.get('null_mean', 0):.1f} "
                    f"z={diag.get('z_score', float('nan')):.2f}")
            self._finish_stage("index_remaining", note=f"no new domain: {notes}")
            return
        leftover_df = self._leftover_pending_df
        mask = result["indexed_mask"]
        claimed_index = leftover_df.index[mask]
        g_2pi = self._leftover_g_2pi
        xyz = (g_2pi[mask, 0], g_2pi[mask, 1], g_2pi[mask, 2])
        panel_ids = (leftover_df.loc[claimed_index, "panel_id"].to_numpy()
                     if "panel_id" in leftover_df.columns else None)
        self._leftover_run_status.setText(
            f"New domain: {int(mask.sum())} spots, a={result['cell'][0]:.4g} Å, "
            f"rms_drlv={result['rms_drlv']:.4g}")
        self._log.append(
            f"Index remaining spots: new domain (known structure), "
            f"cell={tuple(round(v, 4) for v in result['cell'])}")
        for note in result.get("notes", []):
            self._log.append(f"  note: {note}")
        self._add_domain("known structure", result, claimed_index, xyz, panel_ids)
        self._finish_stage("index_remaining", note="new domain (known structure)")
