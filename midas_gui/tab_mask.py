"""Tab 1 — Mask Builder.

Threshold mask (always applied) + checkbox-gated statistical spatial-outlier
auto-mask, with TIFF save/load and a red bad-pixel overlay.  Ported from v3.
"""
from __future__ import annotations

import glob as _glob
from pathlib import Path
from typing import Optional

import numpy as np
from PyQt5 import QtCore, QtGui, QtWidgets
import pyqtgraph as pg

from midas_gui.constants import _SENTINELS, DEFAULT_CALIBRANT_TIF
from midas_gui.helpers import (_load_image, is_ge_file, _fspin, _NoScrollSpinBox, _browse, is_h5,
                               _NoScrollComboBox, list_h5_datasets,
                               widgets_to_dict, apply_dict_to_widgets,
                               new_temp_h5_path, save_stack_h5,
                               display_text_for_paths,
                               browse_start_dir, warn_if_path_missing,
                               pixel_readout_text, im_trans_map_point,
                               _apply_im_trans, map_roi_state, map_point_xy)
from midas_gui.widgets import ImageViewer
from midas_gui.dialogs import show_error
from midas_gui.workers import MaskComputeWorker
from midas_gui import project
from midas_gui import settings
from midas_gui import style as S


class _EraserFilter(QtCore.QObject):
    """Viewport event filter for the Mask Builder's eraser. While the eraser is on it
    consumes left-button press/drag/release on the image (so the view does not pan under
    the brush) and moves the brush circle on every mouse move. Wheel and the other
    buttons pass through untouched, so zoom and pan keep working."""

    def __init__(self, tab):
        super().__init__(tab)
        self._tab = tab

    def _xy(self, ev):
        iv = self._tab._viewer._iv
        sp = iv.ui.graphicsView.mapToScene(ev.pos())
        p = iv.getImageItem().mapFromScene(sp)
        return float(p.x()), float(p.y())

    def eventFilter(self, obj, ev):
        t = self._tab
        if not t._erase_active or t._image is None:
            return False
        et = ev.type()
        E = QtCore.QEvent
        if et == E.Leave:
            if t._erase_ring is not None:
                t._erase_ring.setVisible(False)
            return False
        if et not in (E.MouseButtonPress, E.MouseMove, E.MouseButtonRelease):
            return False
        x, y = self._xy(ev)
        if t._erase_ring is not None:
            t._erase_ring.setPos(x, y)
            t._erase_ring.setVisible(True)
        left = QtCore.Qt.LeftButton
        if et == E.MouseButtonPress and ev.button() == left:
            t._erase_stroke = None
            t._erase_at(x, y)
            if t._erase_stroke is None:
                t._erase_stroke = {"c": [], "d": []}
            return True
        if et == E.MouseMove and (ev.buttons() & left) and t._erase_stroke is not None:
            t._erase_at(x, y)
            return True
        if et == E.MouseButtonRelease and ev.button() == left and t._erase_stroke is not None:
            t._erase_end_stroke()
            return True
        return False


class MaskTab(QtWidgets.QWidget):
    maskReady = QtCore.pyqtSignal(object)   # np.ndarray (uint8) or None
    #: (ok, message) when a Compute Mask run ends — also for the worker-free
    #: threshold-only path. The control API's ``mask.compute`` job resolves on it.
    computeFinished = QtCore.pyqtSignal(bool, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._image: Optional[np.ndarray] = None
        self._orig_dtype: Optional[np.dtype] = None
        self._mask: Optional[np.ndarray] = None
        self._thresh_mask: Optional[np.ndarray] = None
        self._mask_worker = None
        self._calib_result = None
        # Mask composed of: computed (threshold/stat/…) OR hand-drawn shapes
        self._computed_mask: Optional[np.ndarray] = None   # bool (NZ, NY) or None
        self._drawn_mask: Optional[np.ndarray] = None       # bool (NZ, NY) or None
        self._shapes: list = []        # [{'kind':'shape'|'annulus', ...}]
        self._points: list = []        # [(col, row)] single-pixel picks
        self._point_items: list = []   # scatter markers for points
        self._point_mode = False
        self._click_proxy = None
        # ImTransOpt codes the viewer is currently *painting* under, mirrored
        # from the Data Viewer. Display only: self._image, every computed
        # mask and everything maskReady emits stay in raw detector space.
        self._disp_codes: tuple = ()
        # Freeform click-polygon state
        self._freeform_mode = False
        self._freeform_pts: list = []    # [(x, y)] image-coord vertices
        self._freeform_line = None       # pg.PlotDataItem — live edge preview
        self._freeform_vdots = None      # pg.ScatterPlotItem — vertex markers
        self._registry = None            # DataSourceRegistry, set by bind_registry()
        self._stack_snapshot_file = None  # temp .h5 from importing another tab's buffer
        self._stack_files: Optional[list] = None  # explicit multi-select stack files, or None
        # Multi-frame Image source (folder of frames / multi-page TIFF / 3-D HDF5
        # dataset / multi-frame .geN): None means the Image field is a plain 2-D
        # single image. See ``_detect_multiframe``/``_get_frame_array``.
        self._img_frames: Optional[dict] = None
        self._img_frame_idx: int = 0
        self._project_ctx = None
        # Eraser (see "Eraser" section): live state of the brush and its undo stack.
        self._erase_active = False
        self._erase_ring = None          # QGraphicsEllipseItem following the cursor
        self._erase_filter = None        # viewport event filter, built on first use
        self._erase_stroke = None        # {"c": [...], "d": [...]} while a stroke is open
        self._erase_undo: list = []      # [{"c": flat idx, "d": flat idx}] per finished stroke
        self._erase_timer = QtCore.QTimer(self)
        self._erase_timer.setSingleShot(True); self._erase_timer.setInterval(40)
        self._erase_timer.timeout.connect(self._erase_refresh)
        # Control API (agent) mode: dialogs are recorded, not shown. See set_agent_mode.
        self._agent_mode = False
        self._agent_msgs: list = []     # [(kind, title, text)] since the last clear
        self._build_ui()
        if Path(self._img_edit.text().strip() or "x").exists():
            self._load_image()

    def set_agent_mode(self, on: bool) -> None:
        """While on (the control API sets it), message boxes become entries in
        ``_agent_msgs`` instead of modal dialogs nothing could click. Interactive
        use (off, the default) is unchanged."""
        self._agent_mode = bool(on)

    def _notify(self, kind: str, title: str, text: str) -> None:
        """Show ``text`` as an info/warning/error box, or record it in agent mode."""
        if self._agent_mode:
            self._agent_msgs.append((kind, title, text))
            return
        box = {"info": QtWidgets.QMessageBox.information,
               "warning": QtWidgets.QMessageBox.warning}.get(kind, QtWidgets.QMessageBox.critical)
        box(self, title, text)

    def set_project_context(self, ctx):
        self._project_ctx = ctx

    def bind_registry(self, registry):
        """Register this tab as an importable ("path" kind only — Mask Builder
        has no in-memory buffer of its own) data source, and let its Image /
        Stack browse menus pull data loaded in other tabs."""
        self._registry = registry
        registry.register("Mask Builder", self)

    def describe_source(self):
        raw = self._img_edit.text().strip()
        if not raw:
            return None
        if self._img_frames is not None and self._img_frames["kind"] == "files":
            # A folder isn't itself loadable elsewhere — hand over the
            # specific frame file currently shown instead.
            raw = self._img_frames["paths"][self._img_frame_idx]
        return {"kind": "path", "path": raw,
                "dataset": self._h5loc_edit.currentText().strip() if is_h5(raw) else None,
                "field": "data", "label": "Mask Builder"}

    # ── Display transform (mirrored from the Data Viewer) ────────

    def _disp_shape(self) -> tuple:
        """``(n_rows, n_cols)`` of the frame *as painted*, which differs from
        ``self._image.shape`` whenever an odd number of transposes is active.

        Everything drawn over the image — ROI defaults, click bounds, shape
        rasterisation — is in this frame. The array, and every mask built
        from it, stay raw.
        """
        if self._image is None:
            return (0, 0)
        n_rows, n_cols = self._image.shape
        if sum(1 for c in self._disp_codes if c == 3) % 2:
            return (n_cols, n_rows)
        return (n_rows, n_cols)

    def set_display_transform(self, codes) -> None:
        """Paint the detector under ``codes`` — the Data Viewer's Transforms
        checkboxes, broadcast by ``app.py``.

        Display only. The mask this tab computes, saves and emits is always
        raw-frame, because Calibrate/Batch/Integrate apply the calibration's
        own ImTransOpt to it themselves (DECISIONS 2026-08-25). Changing the
        orientation here must not change a single bit of that mask.

        Shapes already drawn stay over the same detector pixels: each ROI is
        re-placed from the old painted frame into the new one, so flipping
        the view does not silently re-aim a mask you already built.
        """
        codes = tuple(codes or ())
        if codes == self._disp_codes:
            return
        old = self._disp_codes
        self._cancel_freeform()          # a half-drawn polygon has no anchor yet
        self._remap_drawn_items(old, codes)
        self._disp_codes = codes
        if self._image is not None:
            self._viewer.set_raw_frame(self._image, codes)
        self._paint_overlay()
        self._viewer._refresh_coord_bar()

    @staticmethod
    def _poly_vertices(roi) -> list:
        """A PolyLineROI's vertices in its parent's (painted-image) coordinates.
        pyqtgraph >= 0.14 returns plain points from ``getLocalHandlePositions``;
        older versions returned handle items (``.pos()``)."""
        return [roi.mapToParent(h.pos() if hasattr(h, "pos") else h)
                for _i, h in roi.getLocalHandlePositions()]

    def _remap_drawn_items(self, old: tuple, new: tuple) -> None:
        """Move ROIs and picked points from the ``old`` painted frame to the
        ``new`` one so they keep covering the same detector pixels.

        The composite map is "undo old, then apply new" — reversed old codes
        followed by the new ones — starting from the old painted extent.
        """
        if self._image is None:
            return
        combo = tuple(reversed(old)) + tuple(new)
        if not combo:
            return
        shape = self._disp_shape()       # still the OLD frame at this point

        for item in self._shapes:
            rois = ([item["roi"]] if item["kind"] == "shape"
                    else [item["outer"], item["inner"]])
            for roi in rois:
                if isinstance(roi, pg.PolyLineROI):
                    pts = self._poly_vertices(roi)
                    moved = [map_point_xy(p.x(), p.y(), shape, combo)[:2]
                             for p in pts]
                    roi.setPos((0, 0))
                    roi.setPoints(moved, closed=True)
                    continue
                pos, size, angle = map_roi_state(
                    (roi.pos().x(), roi.pos().y()),
                    (roi.size().x(), roi.size().y()),
                    roi.angle(), shape, combo)
                roi.setPos(pos[0], pos[1])
                roi.setSize(size)
                roi.setAngle(angle)

        moved_pts = []
        for (col, row), dot in zip(self._points, self._point_items):
            c2, r2 = im_trans_map_point(col, row, shape, combo)
            moved_pts.append((c2, r2))
            dot.setData([c2], [r2])
        self._points = moved_pts

    def _paint_overlay(self) -> None:
        """Repaint the bad-pixel overlay in the displayed frame.

        ``self._mask`` is raw; the picture under it may not be.
        """
        if self._mask is None:
            self._viewer.clear_overlay()
            return
        shown = (_apply_im_trans(self._mask, self._disp_codes)
                 if self._disp_codes else self._mask)
        self._viewer.set_mask_overlay(shown)
        self._viewer.set_overlay_visible(self._show_overlay_check.isChecked())

    def _radial_readout(self, col, row) -> str:
        """2θ / Q / d / η under the cursor — see
        ``widgets.ImageViewer.set_radial_readout_fn``.

        Two frames sit between the cursor and the geometry: what this tab
        *paints* (``_disp_codes``, mirrored from the Data Viewer) and what
        the calibration was *fit in* (``result.im_trans``). They are usually
        the same codes, but nothing guarantees it, so both legs are composed
        explicitly — undo the display transform back to raw, then apply the
        calibration's — rather than leaning on them matching.

        Nothing is shown unless the resulting shape matches the detector the
        calibration was fit on — a mask built against one detector and a
        calibration from another would otherwise read plausibly. Same guard,
        and the same reasoning, as the mask-overlay shape check.
        """
        r = self._calib_result
        if r is None or self._image is None:
            return ""
        combo = (tuple(reversed(self._disp_codes))
                 + tuple(getattr(r, "im_trans", ()) or ()))
        n_rows, n_cols = self._disp_shape()
        col, row = im_trans_map_point(col, row, (n_rows, n_cols), combo)
        # Each transpose swaps the frame's extent; an even number cancels.
        if sum(1 for c in combo if c == 3) % 2:
            n_rows, n_cols = n_cols, n_rows
        ny, nz = getattr(r, "NrPixelsY", None), getattr(r, "NrPixelsZ", None)
        if ny and nz and (int(ny) != n_cols or int(nz) != n_rows):
            return ""
        pxY = float(getattr(r, "pxY", 0.0) or 0.0)
        return pixel_readout_text(col, row, {
            "Lsd": getattr(r, "Lsd", None),
            "BC_y": getattr(r, "BC_y", None), "BC_z": getattr(r, "BC_z", None),
            "pxY": pxY, "pxZ": float(getattr(r, "pxZ", 0.0) or pxY),
            "tx": float(getattr(r, "tx", 0.0) or 0.0),
            "ty": float(getattr(r, "ty", 0.0) or 0.0),
            "tz": float(getattr(r, "tz", 0.0) or 0.0),
            "wavelength_A": getattr(r, "wavelength_A", None)})

    def set_calibration(self, result):
        """Receive calibration from Tab 2 — enables geometry-based mask methods."""
        self._calib_result = result
        # Geometry arriving does not move the cursor.
        if getattr(self, "_viewer", None) is not None:
            self._viewer._refresh_coord_bar()
        if result is not None:
            self._geom_group.setEnabled(True)
            self._geom_note.setText(
                f"Calibration available (Lsd={result.Lsd/1000:.2f} mm) — "
                "azimuthal & learnable masks enabled. The image is shown in the "
                "Data Viewer's orientation, but the mask is always built and "
                "saved against the raw detector image — Calibrate/Batch/Integrate "
                "apply the calibration's own ImTransOpt to it automatically.")

    def _build_ui(self):
        root = QtWidgets.QHBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6); root.setSpacing(8)

        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True); scroll.setFixedWidth(468)
        inner = QtWidgets.QWidget(); lv = QtWidgets.QVBoxLayout(inner)
        lv.setContentsMargins(2, 2, 2, 2); lv.setSpacing(8)
        scroll.setWidget(inner)

        def _br(w=30):
            b = QtWidgets.QPushButton("…"); b.setFixedWidth(w); return b

        def _frow(edit, slot):
            r = QtWidgets.QHBoxLayout(); r.setSpacing(4)
            r.addWidget(edit); b = _br(); b.clicked.connect(slot); r.addWidget(b)
            return r

        # ── Image ──
        img = S.make_card("Image")
        self._img_edit = QtWidgets.QLineEdit(DEFAULT_CALIBRANT_TIF)
        self._img_edit.setPlaceholderText("Select image file…")
        _img_browse = QtWidgets.QToolButton(); _img_browse.setText("⋯"); _img_browse.setFixedWidth(30)
        _img_browse.setPopupMode(QtWidgets.QToolButton.InstantPopup)
        self._img_menu = QtWidgets.QMenu(_img_browse)
        self._img_menu.addAction("File…", self._browse_img)
        self._img_menu.addAction("Folder…", self._browse_img_folder)
        self._img_menu.addSeparator()
        self._img_import_menu = self._img_menu.addMenu("Import from…")
        self._img_import_menu.aboutToShow.connect(self._populate_mask_image_import_menu)
        _img_browse.setMenu(self._img_menu)
        _img_row = QtWidgets.QHBoxLayout(); _img_row.setSpacing(4)
        _img_row.addWidget(self._img_edit); _img_row.addWidget(_img_browse)
        img.body.addLayout(_img_row)
        self._h5loc_edit = _NoScrollComboBox(); self._h5loc_edit.setEditable(True)
        self._h5loc_edit.setEditText("exchange/data")
        self._h5loc_lbl = S.LabelRight("Dataset:")
        self._h5loc_lbl.setVisible(False); self._h5loc_edit.setVisible(False)
        ds = QtWidgets.QHBoxLayout(); ds.setSpacing(4)
        ds.addWidget(self._h5loc_lbl); ds.addWidget(self._h5loc_edit, 1)
        img.body.addLayout(ds)
        # Frame navigator — shown only when the Image field resolves to more
        # than one frame (a folder of files, a multi-page TIFF, a 3-D HDF5
        # dataset, or a multi-frame .geN file).
        self._frame_nav_row = QtWidgets.QWidget()
        fnl = QtWidgets.QHBoxLayout(self._frame_nav_row)
        fnl.setContentsMargins(0, 0, 0, 0); fnl.setSpacing(4)
        fnl.addWidget(QtWidgets.QLabel("Frame:"))
        self._frame_prev_btn = QtWidgets.QPushButton("◀"); self._frame_prev_btn.setFixedWidth(28)
        self._frame_prev_btn.setObjectName("frameNavBtn")
        self._frame_prev_btn.clicked.connect(lambda: self._frame_spin.stepBy(-1))
        fnl.addWidget(self._frame_prev_btn)
        self._frame_spin = _NoScrollSpinBox(); self._frame_spin.setRange(1, 1)
        self._frame_spin.valueChanged.connect(self._on_frame_spin_changed)
        fnl.addWidget(self._frame_spin)
        self._frame_count_lbl = QtWidgets.QLabel("/ 1")
        fnl.addWidget(self._frame_count_lbl)
        self._frame_next_btn = QtWidgets.QPushButton("▶"); self._frame_next_btn.setFixedWidth(28)
        self._frame_next_btn.setObjectName("frameNavBtn")
        self._frame_next_btn.clicked.connect(lambda: self._frame_spin.stepBy(1))
        fnl.addWidget(self._frame_next_btn)
        fnl.addStretch(1)
        self._frame_nav_row.setVisible(False)
        img.body.addWidget(self._frame_nav_row)
        self._img_edit.textChanged.connect(self._on_img_path_changed)
        self._img_edit.returnPressed.connect(self._load_image)
        self._h5loc_edit.currentIndexChanged.connect(
            lambda _=0: self._image is not None and self._load_image())
        self._h5loc_edit.lineEdit().editingFinished.connect(
            lambda: self._image is not None and self._load_image())
        lv.addWidget(img)

        # ── 1 · Threshold ──
        thr = S.make_card("1 · Threshold mask")
        self._lower = _fspin(-1e9, 1e9, 1, 0.0)
        self._lower.setToolTip("Pixels ≤ this value are masked (dead / gap / beam-stop)")
        self._upper = _fspin(0, 5e9, 0, 1_048_575)
        self._upper.setToolTip("Pixels > this value are masked. Auto-filled from dtype on load.")
        thr.body.addLayout(S.Form().row(("pixel ≤", self._lower), ("pixel >", self._upper)))
        self._thresh_proj_combo = _NoScrollComboBox()
        self._thresh_proj_combo.addItems(["Current frame", "Average", "Sum", "Max"])
        self._thresh_proj_combo.setEnabled(False)
        self._thresh_proj_combo.setToolTip(
            "When the Image above is a folder or a multi-frame file, build the\n"
            "threshold mask from a projection across every frame instead of only\n"
            "the frame shown by the Frame navigator. 'Current frame' (the only\n"
            "choice for a plain single image) uses just that one frame.")
        self._thresh_skip = _NoScrollSpinBox(); self._thresh_skip.setRange(0, 1_000_000)
        self._thresh_skip.setValue(0)
        self._thresh_skip.setEnabled(False)
        self._thresh_skip.setToolTip(
            "Ignore this many leading frames before projecting\n"
            "(1 = skip the first frame, 4 = skip the first four).\n"
            "Only applies to Average / Sum / Max projections.")
        thr.body.addLayout(S.Form().row(("Projection:", self._thresh_proj_combo),
                                        ("Skip frames:", self._thresh_skip)))
        lv.addWidget(thr)

        # ── 2 · Statistical auto-mask (spatial + temporal, independent) ──
        auto = S.make_card("2 · Statistical auto-mask")
        self._spatial_check = QtWidgets.QCheckBox("Spatial outlier  (local robust Z-score)")
        self._spatial_check.setToolTip(
            "Flags pixels whose local Z-score exceeds K_σ AND whose intensity\n"
            "passes the hot/dead magnitude gate. Uses the single image, or the\n"
            "temporal median if a stack is given. No MIDAS geometry required.")
        self._temporal_check = QtWidgets.QCheckBox("Temporal constancy  (frozen pixels)")
        self._temporal_check.setToolTip(
            "Flags pixels whose frame-to-frame std < Frozen × Q75(std):\n"
            "constant-value regions (dead modules, stuck pixels).\n"
            "Requires a stack of ≥2 frames.")
        auto.body.addWidget(self._spatial_check)
        auto.body.addWidget(self._temporal_check)

        self._auto_widget = QtWidgets.QWidget()
        awf = QtWidgets.QVBoxLayout(self._auto_widget); awf.setContentsMargins(0, 0, 0, 0); awf.setSpacing(5)
        self._k_sigma = _fspin(0.0, 1e9, 1, 6.0)
        self._hot_factor = _fspin(0.0, 1e9, 2, 1.5)
        self._dead_factor = _fspin(0.0, 1e9, 2, 0.5)
        self._frozen_frac = _fspin(0.0, 1e9, 3, 0.05)
        self._frozen_frac.setToolTip(
            "Temporal constancy: flag pixels whose frame-to-frame std < this × Q75(std).\n"
            "Catches constant-value regions (dead modules, stuck pixels).")
        # spatial-only parameters
        self._spatial_params = QtWidgets.QWidget()
        spv = QtWidgets.QVBoxLayout(self._spatial_params); spv.setContentsMargins(0, 0, 0, 0); spv.setSpacing(4)
        self._gap_guard = _NoScrollSpinBox(); self._gap_guard.setRange(0, 10); self._gap_guard.setValue(1)
        self._gap_guard.setToolTip(
            "Pixels within this many pixels of a masked gap / dead pixel (the Threshold\n"
            "mask) are held to the stricter Edge × test below. Sensor-module edge pixels\n"
            "respond ~1.3-2× their neighbours (a physical edge effect), so the ordinary\n"
            "Hot/Dead gates would flag a dotted line along every gap. 0 = off.\n"
            "Local medians always ignore the gap pixels themselves.")
        self._gap_factor = _fspin(1.0, 1000.0, 2, 2.0)
        self._gap_factor.setToolTip(
            "Edge ×: a gap-border pixel is hot only above this × its valid neighbours,\n"
            "dead only below 1/this ×. Real defects there are far beyond the edge effect.")
        sf = S.Form(); sf.row(("K_σ:", self._k_sigma), ("Hot:", self._hot_factor)); sf.row(("Dead:", self._dead_factor))
        sf.row(("Gap border (px):", self._gap_guard), ("Edge ×:", self._gap_factor))
        spv.addLayout(sf)
        awf.addWidget(self._spatial_params)
        # temporal-only parameter
        self._temporal_params = QtWidgets.QWidget()
        tpv = QtWidgets.QVBoxLayout(self._temporal_params); tpv.setContentsMargins(0, 0, 0, 0); tpv.setSpacing(4)
        tpv.addLayout(S.Form().row(("Frozen:", self._frozen_frac)))
        awf.addWidget(self._temporal_params)
        # Shared stack source (temporal median for spatial; frame stack for temporal).
        # Accepts a folder / *.tif glob, OR a single HDF5 file whose 3-D dataset is a
        # time sequence of images.
        self._stack_ed = QtWidgets.QLineEdit()
        self._stack_ed.setPlaceholderText(
            "folder / *.tif / .h5 (3-D dataset)   (blank = single image)")
        self._stack_ed.textChanged.connect(self._on_stack_path_changed)
        warn_if_path_missing(self._stack_ed, self)
        awf.addWidget(QtWidgets.QLabel("Stack (temporal median / temporal constancy):"))
        _sbrowse = QtWidgets.QToolButton(); _sbrowse.setText("⋯"); _sbrowse.setFixedWidth(28)
        _sbrowse.setPopupMode(QtWidgets.QToolButton.InstantPopup)
        self._stack_menu = QtWidgets.QMenu(_sbrowse)
        self._stack_menu.aboutToShow.connect(self._populate_stack_menu)
        _sbrowse.setMenu(self._stack_menu)
        self._populate_stack_menu()
        _srow = QtWidgets.QHBoxLayout(); _srow.setSpacing(4)
        _srow.addWidget(self._stack_ed); _srow.addWidget(_sbrowse)
        awf.addLayout(_srow)
        # HDF5 dataset selector — shown only for a single .h5 file.
        self._stack_ds_row = QtWidgets.QWidget()
        _dsl = QtWidgets.QHBoxLayout(self._stack_ds_row)
        _dsl.setContentsMargins(0, 0, 0, 0); _dsl.setSpacing(4)
        self._stack_ds_combo = _NoScrollComboBox(); self._stack_ds_combo.setEditable(True)
        self._stack_ds_combo.setEditText("exchange/data")
        _dsl.addWidget(QtWidgets.QLabel("Dataset:")); _dsl.addWidget(self._stack_ds_combo, 1)
        self._stack_ds_row.setVisible(False)
        awf.addWidget(self._stack_ds_row)
        self._stride_spin = _NoScrollSpinBox(); self._stride_spin.setRange(1, 1_000_000); self._stride_spin.setValue(1)
        awf.addLayout(S.Form().row(("Stride:", self._stride_spin)))
        self._auto_widget.setVisible(False)

        def _update_auto_visibility(_=0):
            sp, tp = self._spatial_check.isChecked(), self._temporal_check.isChecked()
            self._spatial_params.setVisible(sp)
            self._temporal_params.setVisible(tp)
            self._auto_widget.setVisible(sp or tp)
        self._spatial_check.toggled.connect(_update_auto_visibility)
        self._temporal_check.toggled.connect(_update_auto_visibility)
        _update_auto_visibility()
        auto.body.addWidget(self._auto_widget)
        self._stat_prog = QtWidgets.QLabel("")
        self._stat_prog.setStyleSheet(f"color:{S.INFO2};font-size:10px"); self._stat_prog.setWordWrap(True)
        auto.body.addWidget(self._stat_prog)
        lv.addWidget(auto)

        # ── 3 · Spike rejection ──
        spike = S.make_card("3 · Spatial spike rejection")
        self._spike_check = QtWidgets.QCheckBox("Enable  (Laplacian spike detector)")
        self._spike_check.setToolTip(
            "Flags isolated single-pixel spikes via a Laplacian high-pass + robust σ.")
        spike.body.addWidget(self._spike_check)
        self._spike_sigma = _fspin(0.0, 1e9, 1, 5.0)
        spike.body.addLayout(S.Form().row(("n_σ:", self._spike_sigma)))
        lv.addWidget(spike)

        # ── 3b · Cosmic-ray rejection ──
        cosmic = S.make_card("3b · Cosmic-ray rejection (temporal)")
        self._cosmic_check = QtWidgets.QCheckBox(
            "Enable  (temporal σ-clip across frames)")
        self._cosmic_check.setToolTip(
            "Flags pixels that are statistical outliers in any frame compared\n"
            "to the per-pixel temporal median.\n"
            "Requires a stack of ≥3 frames in the same folder as section 2.\n"
            "Uses the stack folder specified in section 2 above.")
        cosmic.body.addWidget(self._cosmic_check)
        self._cosmic_sigma = _fspin(0.0, 1e9, 1, 5.0)
        self._cosmic_sigma.setToolTip("n_σ threshold — pixels deviating more than\n"
                                      "this many MAD-σ from the temporal median are flagged.")
        cosmic.body.addLayout(S.Form().row(("n_σ:", self._cosmic_sigma)))
        cosmic_note = QtWidgets.QLabel(
            "Uses the stack folder from section 2.  "
            "Needs ≥3 frames.  Flags cosmic-ray hits that look like isolated\n"
            "bright spikes in individual frames but are absent in other frames.")
        cosmic_note.setWordWrap(True)
        cosmic_note.setStyleSheet(f"color:{S.MUTED};font-size:10px")
        cosmic.body.addWidget(cosmic_note)
        lv.addWidget(cosmic)

        # ── 4 · Calibration-based masks ──
        self._geom_group = S.make_card("4 · Calibration-based masks")
        self._geom_group.setEnabled(False)
        self._geom_note = QtWidgets.QLabel("Run Tab 2 calibration to enable these.")
        self._geom_note.setStyleSheet(f"color:{S.ACCENT};font-size:10px"); self._geom_note.setWordWrap(True)
        self._geom_group.body.addWidget(self._geom_note)
        self._azim_check = QtWidgets.QCheckBox("Azimuthal σ-clip")
        self._azim_check.setToolTip("Per-(R,η) ring-uniformity outlier clip (needs geometry).")
        self._azim_sigma = _fspin(0.0, 1e9, 1, 5.0)
        self._geom_group.body.addLayout(S.Form().row(("Azimuthal n_σ:", self._azim_sigma)))
        self._geom_group.body.addWidget(self._azim_check)
        self._learn_check = QtWidgets.QCheckBox("Learnable mask")
        self._learn_check.setToolTip(
            "Differentiable per-pixel weights optimised against ring η-uniformity.")
        self._geom_group.body.addWidget(self._learn_check)
        self._learn_steps = _NoScrollSpinBox(); self._learn_steps.setRange(1, 1_000_000); self._learn_steps.setValue(300)
        self._learn_lr = _fspin(0.0, 1e6, 2, 0.5)
        self._learn_sparsity = _fspin(0.0, 1e6, 5, 1e-4)
        lf = S.Form()
        lf.row(("steps:", self._learn_steps), ("lr:", self._learn_lr))
        lf.row(("sparsity:", self._learn_sparsity), (None, QtWidgets.QWidget()))
        self._geom_group.body.addLayout(lf)
        lv.addWidget(self._geom_group)

        # ── 5 · Post-processing ──
        post = S.make_card("5 · Post-processing")
        self._dilation_spin = _NoScrollSpinBox()
        self._dilation_spin.setRange(0, 50)
        self._dilation_spin.setValue(0)
        self._dilation_spin.setToolTip(
            "Grow bad-pixel regions by N pixels (8-neighbor morphological dilation).\n"
            "0 = no growth. 1 = the full 3×3 block around each bad pixel becomes bad.\n"
            "2 = the full 5×5 block, etc. (N → a (2N+1)×(2N+1) square per pixel).\n"
            "Applied to the computed mask (threshold/statistical/loaded) before\n"
            "combining with hand-drawn shapes.")
        post.body.addLayout(S.Form().row(("Dilation (px):", self._dilation_spin)))
        lv.addWidget(post)

        # ── Compute + stats ──
        compute_btn = S.primary_btn("Compute Mask")
        compute_btn.clicked.connect(self._compute)
        lv.addWidget(compute_btn)
        self._stat_lbl = QtWidgets.QLabel("No mask computed.")
        self._stat_lbl.setWordWrap(True); self._stat_lbl.setStyleSheet(f"color:{S.MUTED};font-size:10px")
        lv.addWidget(self._stat_lbl)

        # ── Save / Load ──
        sl = S.make_card("Save / Load")
        self._save_edit = QtWidgets.QLineEdit(); self._save_edit.setPlaceholderText("mask.tif")
        srow = QtWidgets.QHBoxLayout(); srow.setSpacing(4)
        srow.addWidget(self._save_edit, 1)
        b2 = _br(); b2.clicked.connect(self._browse_save); srow.addWidget(b2)
        self._save_btn = QtWidgets.QPushButton("Save"); self._save_btn.setEnabled(False)
        self._save_btn.setFixedWidth(52); self._save_btn.clicked.connect(self._save); srow.addWidget(self._save_btn)
        self._log_project_btn = QtWidgets.QPushButton("Log to Project")
        self._log_project_btn.setEnabled(False)
        self._log_project_btn.setToolTip(
            "Record this mask (parameters + resulting mask) as a new FAIR-provenance "
            "attempt in the currently-open project — see File ▸ Open Project…")
        self._log_project_btn.clicked.connect(self._log_to_project)
        srow.addWidget(self._log_project_btn)
        sl.body.addLayout(srow)
        self._load_mask_edit = QtWidgets.QLineEdit(); self._load_mask_edit.setPlaceholderText("Load existing mask…")
        warn_if_path_missing(self._load_mask_edit, self)
        lrow = QtWidgets.QHBoxLayout(); lrow.setSpacing(4)
        lrow.addWidget(self._load_mask_edit, 1)
        b3 = _br(); b3.clicked.connect(self._browse_load_mask); lrow.addWidget(b3)
        sl.body.addLayout(lrow)
        lv.addWidget(sl)

        lv.addStretch(1)
        root.addWidget(scroll)

        # Right: overlay toggle + viewer
        right_panel = QtWidgets.QWidget()
        rv = QtWidgets.QVBoxLayout(right_panel)
        rv.setContentsMargins(0, 0, 0, 0); rv.setSpacing(2)
        ov_bar = QtWidgets.QHBoxLayout()
        self._show_overlay_check = QtWidgets.QCheckBox("Show bad pixels overlay")
        self._show_overlay_check.setChecked(True)
        self._show_overlay_check.toggled.connect(self._on_show_overlay)
        ov_bar.addWidget(self._show_overlay_check)
        self._draw_check = QtWidgets.QCheckBox("Draw mask")
        self._draw_check.setToolTip("Reveal tools to draw shapes that mark regions to mask out.")
        self._draw_check.toggled.connect(self._on_draw_toggled)
        ov_bar.addWidget(self._draw_check)
        self._erase_check = QtWidgets.QCheckBox("Eraser")
        self._erase_check.setToolTip(
            "Clear mask pixels by hand. Shows a circle of the chosen size on the image;\n"
            "left-click or drag to erase every mask pixel inside it. Wheel zooms as usual\n"
            "(zoom in for single-pixel work); right/middle drag still pan/zoom. Edits the\n"
            "mask itself (computed and hand-drawn parts); Undo takes the last strokes back.\n"
            "Re-running Compute Mask or Apply shapes rebuilds the mask and drops erasures.")
        self._erase_check.toggled.connect(self._on_eraser_toggled)
        ov_bar.addWidget(self._erase_check)
        self._erase_bar = QtWidgets.QWidget()
        eb = QtWidgets.QHBoxLayout(self._erase_bar)
        eb.setContentsMargins(0, 0, 0, 0); eb.setSpacing(4)
        eb.addWidget(QtWidgets.QLabel("Size:"))
        self._erase_slider = QtWidgets.QSlider(QtCore.Qt.Horizontal)
        self._erase_slider.setRange(1, 100); self._erase_slider.setValue(2)
        self._erase_slider.setFixedWidth(150)
        self._erase_slider.setToolTip("Eraser circle diameter in detector pixels (1-100).")
        self._erase_slider.valueChanged.connect(self._on_eraser_size_changed)
        eb.addWidget(self._erase_slider)
        self._erase_size_lbl = QtWidgets.QLabel("2 px")
        self._erase_size_lbl.setMinimumWidth(40)
        eb.addWidget(self._erase_size_lbl)
        self._erase_undo_btn = QtWidgets.QPushButton("Undo")
        self._erase_undo_btn.setFixedHeight(24); self._erase_undo_btn.setEnabled(False)
        self._erase_undo_btn.setToolTip("Put back the pixels of the last erase stroke.")
        self._erase_undo_btn.clicked.connect(self._undo_erase)
        eb.addWidget(self._erase_undo_btn)
        self._erase_bar.setVisible(False)
        ov_bar.addWidget(self._erase_bar)
        ov_bar.addStretch(1)
        rv.addLayout(ov_bar)

        # Shape-drawing toolbar (hidden until "Draw mask" is on)
        self._draw_bar = QtWidgets.QWidget()
        db = QtWidgets.QHBoxLayout(self._draw_bar)
        db.setContentsMargins(0, 0, 0, 0); db.setSpacing(4)
        db.addWidget(QtWidgets.QLabel("Add:"))
        for label, slot in [("Rectangle", self._add_rect), ("Oval", self._add_oval),
                            ("Circle", self._add_circle), ("Polygon", self._add_polygon),
                            ("Annulus", self._add_annulus)]:
            b = QtWidgets.QPushButton(label); b.clicked.connect(slot)
            b.setFixedHeight(24); db.addWidget(b)
        self._freeform_btn = QtWidgets.QPushButton("Freeform"); self._freeform_btn.setCheckable(True)
        self._freeform_btn.setFixedHeight(24)
        self._freeform_btn.setToolTip(
            "Click to place vertices one by one.\n"
            "Lines connect each vertex to the next.\n"
            "Double-click OR press 'Close shape' to finish and seal the polygon.\n"
            "Need ≥ 3 vertices to close.")
        self._freeform_btn.toggled.connect(self._toggle_freeform_mode)
        db.addWidget(self._freeform_btn)
        self._close_shape_btn = QtWidgets.QPushButton("Close shape")
        self._close_shape_btn.setFixedHeight(24)
        self._close_shape_btn.setToolTip("Seal the freeform polygon and add it to the shape list.")
        self._close_shape_btn.setVisible(False)
        self._close_shape_btn.clicked.connect(self._close_freeform)
        db.addWidget(self._close_shape_btn)
        self._point_btn = QtWidgets.QPushButton("Point"); self._point_btn.setCheckable(True)
        self._point_btn.setFixedHeight(24)
        self._point_btn.setToolTip("Toggle, then click pixels to mask them individually.")
        self._point_btn.toggled.connect(self._toggle_point_mode)
        db.addWidget(self._point_btn)
        db.addStretch(1)
        self._apply_shapes_btn = QtWidgets.QPushButton("Apply shapes → mask")
        self._apply_shapes_btn.clicked.connect(self._apply_shapes); self._apply_shapes_btn.setFixedHeight(24)
        db.addWidget(self._apply_shapes_btn)
        clr = QtWidgets.QPushButton("Clear shapes"); clr.clicked.connect(self._clear_shapes); clr.setFixedHeight(24)
        db.addWidget(clr)
        self._draw_bar.setVisible(False)
        rv.addWidget(self._draw_bar)

        self._viewer = ImageViewer(title="")
        self._viewer.set_radial_readout_fn(self._radial_readout)
        rv.addWidget(self._viewer, stretch=1)
        root.addWidget(right_panel, stretch=1)

    # ── Actions ──────────────────────────────────────────────────

    def _browse_img(self):
        p = _browse(self, "Open Image",
                    "Images (*.tif *.tiff *.h5 *.hdf5 *.hdf *.nxs *.ge*);;All (*)",
                    start_dir=browse_start_dir(self._img_edit.text()))
        if p: self._img_edit.setText(p); self._load_image()

    def _browse_img_folder(self):
        d = QtWidgets.QFileDialog.getExistingDirectory(
            self, "Select image folder", browse_start_dir(self._img_edit.text()))
        if d: self._img_edit.setText(d); self._load_image()

    def _browse_save(self):
        p, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, "Save Mask", self._save_edit.text().strip() or "mask.tif",
            "TIFF (*.tif);;All (*)")
        if p: self._save_edit.setText(p)

    def _browse_load_mask(self):
        p = _browse(self, "Open Mask", "TIFF (*.tif *.tiff);;All (*)",
                    start_dir=browse_start_dir(self._load_mask_edit.text()))
        if p: self._load_mask_edit.setText(p); self._load_existing_mask()

    def _browse_stack_folder(self):
        d = QtWidgets.QFileDialog.getExistingDirectory(
            self, "Select stack folder", browse_start_dir(self._stack_ed.text()))
        if d: self._stack_ed.setText(d)

    def _browse_stack_file(self):
        p = _browse(self, "Select stack file (TIFF stack or HDF5)",
                    "Stacks (*.h5 *.hdf5 *.nxs *.tif *.tiff);;All (*)",
                    start_dir=browse_start_dir(self._stack_ed.text()))
        if p: self._stack_ed.setText(p)

    def _browse_stack_files(self):
        files, _ = QtWidgets.QFileDialog.getOpenFileNames(
            self, "Select stack files (multi-select)",
            browse_start_dir(self._stack_ed.text()),
            "Stack frames (*.tif *.tiff *.h5 *.hdf5 *.ge*);;All (*)")
        if not files:
            return
        files = sorted(files)   # deterministic frame order regardless of click order
        self._stack_ed.setText(display_text_for_paths(files))
        self._stack_ed.setToolTip("\n".join(files))
        self._stack_files = files

    # ── cross-tab data sharing (data_bridge.DataSourceRegistry) ─────
    def _populate_stack_menu(self):
        menu = self._stack_menu
        menu.clear()
        menu.addAction("Folder…", self._browse_stack_folder)
        menu.addAction("File (TIFF / HDF5)…", self._browse_stack_file)
        menu.addAction("Files (multi-select)…", self._browse_stack_files)
        if self._registry is None:
            return
        buffers = self._registry.available(exclude=self, kind="buffer", field="data")
        if not buffers:
            return
        menu.addSeparator()
        for desc in buffers:
            n = len(desc["provider"]._buffer) if desc["provider"]._buffer else 0
            menu.addAction(f"Buffer: {desc['label']} ({n} frames)",
                            lambda d=desc: self._use_buffer_stack(d["provider"]))

    def _use_buffer_stack(self, provider):
        """Materialize another tab's ring buffer to a temp HDF5 file and point
        the Stack field at it — `MaskComputeWorker` only ever takes file paths
        / HDF5 tuples, never a raw array, so this reuses the existing stack
        loading path unchanged."""
        with provider._buffer_lock:
            frames = list(provider._buffer) if (provider._buffer_frozen and provider._buffer) else None
        if not frames:
            self._notify("warning", "No buffer", "Source buffer is empty.")
            return
        old = self._stack_snapshot_file
        path = new_temp_h5_path()
        save_stack_h5(path, frames, dataset="buffer/data")
        self._stack_snapshot_file = path
        self._stack_ed.setText(path)
        if old is not None:
            import os
            try:
                os.unlink(old)
            except OSError:
                pass

    def _populate_mask_image_import_menu(self):
        menu = self._img_import_menu
        menu.clear()
        if self._registry is None:
            menu.addAction("(no other tabs loaded)").setEnabled(False)
            return
        sources = self._registry.available(exclude=self, kind="path", field="data")
        if not sources:
            menu.addAction("(nothing loaded elsewhere)").setEnabled(False)
            return
        for desc in sources:
            menu.addAction(f"{desc['label']}: {desc['path']}",
                            lambda d=desc: self._apply_imported_image_source(d))

    def _apply_imported_image_source(self, desc: dict):
        self._img_edit.setText(desc["path"])
        if desc.get("dataset") and is_h5(desc["path"]):
            self._h5loc_edit.setEditText(desc["dataset"])
        self._load_image()

    def _on_img_path_changed(self, txt: str):
        """Show the dataset selector + list datasets when the image is HDF5."""
        h5 = is_h5(txt) and Path(txt).is_file()
        self._h5loc_lbl.setVisible(h5); self._h5loc_edit.setVisible(h5)
        if not h5:
            return
        try:
            items = list_h5_datasets(txt)
        except Exception:
            items = []
        if not items:
            return
        keep = self._h5loc_edit.currentText().split("   ")[0].strip()
        self._h5loc_edit.blockSignals(True)
        self._h5loc_edit.clear()
        for name, shape in items:
            self._h5loc_edit.addItem(f"{name}   {tuple(shape)}", name)
        idx = next((i for i, (n, s) in enumerate(items) if len(s) >= 2), 0)
        for i in range(self._h5loc_edit.count()):
            if self._h5loc_edit.itemData(i) == keep:
                idx = i; break
        self._h5loc_edit.setCurrentIndex(idx)
        self._h5loc_edit.blockSignals(False)

    def _on_stack_path_changed(self, txt: str):
        """Show the dataset selector + list datasets when the stack is an HDF5 file."""
        self._stack_files = None
        self._stack_ed.setToolTip("")
        h5 = is_h5(txt) and Path(txt).is_file()
        self._stack_ds_row.setVisible(h5)
        if not h5:
            return
        try:
            items = list_h5_datasets(txt)
        except Exception:
            items = []
        if not items:
            return
        keep = self._stack_ds_combo.currentText().split("   ")[0].strip()
        self._stack_ds_combo.blockSignals(True)
        self._stack_ds_combo.clear()
        for name, shape in items:
            self._stack_ds_combo.addItem(f"{name}   {tuple(shape)}", name)
        # prefer a 3-D dataset (time sequence); keep the prior choice if still present
        idx = next((i for i, (n, s) in enumerate(items) if len(s) >= 3), 0)
        for i in range(self._stack_ds_combo.count()):
            if self._stack_ds_combo.itemData(i) == keep:
                idx = i; break
        self._stack_ds_combo.setCurrentIndex(idx)
        self._stack_ds_combo.blockSignals(False)

    def _load_image(self):
        path = self._img_edit.text().strip()
        if not path or not Path(path).exists():
            self._notify("warning", "Error", "File not found."); return
        try:
            if Path(path).is_dir():
                self._load_image_folder(path)
            else:
                self._load_image_file(path)
        except Exception as e:
            self._notify("error", "Load error", str(e))

    def _load_image_folder(self, folder: str):
        """A folder of single-frame files — one frame per file, ordered like
        the section-2 Stack folder loader."""
        paths = []
        for ext in ("*.tif", "*.tiff", "*.h5", "*.hdf5", "*.ge*"):
            paths.extend(sorted(Path(folder).glob(ext)))
        paths = [str(p) for p in paths]
        if not paths:
            raise ValueError(
                "No image files (*.tif/*.tiff/*.h5/*.hdf5/*.ge*) found in folder.")
        self._img_frames = {"kind": "files", "paths": paths, "n": len(paths)}
        self._update_frame_nav(len(paths))
        self._load_frame(0)

    def _load_image_file(self, path: str):
        data_loc = self._h5loc_edit.currentText().split("   ")[0].strip() or "exchange/data"
        kind, n, extra = self._detect_multiframe(path, data_loc)
        if kind is not None and n > 1:
            if kind == "array_tiff":
                import tifffile
                self._img_frames = {"kind": "array", "data": np.asarray(tifffile.imread(path)), "n": n}
            elif kind == "h5":
                self._img_frames = {"kind": "h5", "path": path, "dataset": extra, "n": n}
            elif kind == "ge":
                self._img_frames = {"kind": "ge", "path": path, "n": n}
            self._update_frame_nav(n)
            self._load_frame(0)
            return
        self._img_frames = None
        self._update_frame_nav(1)
        import tifffile
        raw = tifffile.imread(path) if Path(path).suffix.lower() in (".tif", ".tiff") \
              else _load_image(path, data_loc=data_loc)
        self._set_loaded_image(raw)

    def _detect_multiframe(self, path: str, h5_dataset: Optional[str] = None):
        """Return ``(kind, n, extra)`` for a single file that holds more than
        one frame — a multi-page TIFF, a 3-D HDF5 dataset, or a multi-frame
        raw ``.geN`` file — or ``(None, 1, None)`` for a plain 2-D image.
        Only peeks at shape/page-count/file-size, never loads pixel data."""
        ext = Path(path).suffix.lower()
        if ext in (".tif", ".tiff"):
            import tifffile
            # tifffile may pack a small (N, H, W) stack into a single strip
            # under ONE page — len(tf.pages) then reports 1 even for N>1 — so
            # the series shape (metadata only, no pixel data read) is the
            # reliable frame count, not the page count.
            with tifffile.TiffFile(path) as tf:
                shape = tf.series[0].shape if tf.series else tf.pages[0].shape
            return ("array_tiff", int(shape[0]), None) if len(shape) >= 3 else (None, 1, None)
        if is_h5(path):
            import h5py
            dloc = h5_dataset or "exchange/data"
            try:
                with h5py.File(path, "r") as f:
                    if dloc not in f:
                        return (None, 1, None)
                    ndim, shape0 = f[dloc].ndim, f[dloc].shape[0]
            except Exception:
                return (None, 1, None)
            return ("h5", int(shape0), dloc) if ndim >= 3 else (None, 1, None)
        if is_ge_file(path):
            # Header-aware count (EDF / ADEPT header, else file-size rule) —
            # the same layout MIDAS's own GE reader uses.
            try:
                from midas_gui.ge_io import ge_frame_count
                return ("ge", int(ge_frame_count(path)), None)
            except Exception:
                return (None, 1, None)
        return (None, 1, None)

    def _get_frame_array(self, idx: int) -> np.ndarray:
        """The raw (pre-``astype(float32)``-in-``_set_loaded_image``) 2-D
        array for frame ``idx`` of the current multi-frame Image source."""
        meta = self._img_frames
        kind = meta["kind"]
        if kind == "files":
            return _load_image(meta["paths"][idx])
        if kind == "array":
            return meta["data"][idx]
        if kind == "h5":
            return _load_image(meta["path"], data_loc=meta["dataset"], frame=idx)
        if kind == "ge":
            return _load_image(meta["path"], frame=idx)
        raise ValueError(f"unknown frame source kind {kind!r}")

    def _update_frame_nav(self, n: int):
        multi = n > 1
        self._frame_nav_row.setVisible(multi)
        self._frame_prev_btn.setEnabled(multi)
        self._frame_next_btn.setEnabled(multi)
        self._frame_spin.blockSignals(True)
        self._frame_spin.setRange(1, max(1, n))
        self._frame_spin.setValue(1)
        self._frame_spin.blockSignals(False)
        self._frame_count_lbl.setText(f"/ {n}")
        # Projection only means something across >1 frame — otherwise force
        # (and lock) "Current frame" so the threshold step is unambiguous.
        self._thresh_proj_combo.setEnabled(multi)
        self._thresh_skip.setEnabled(multi)
        if not multi:
            self._thresh_proj_combo.setCurrentText("Current frame")
            self._thresh_skip.setValue(0)

    def _on_frame_spin_changed(self, val: int):
        if self._img_frames is None:
            return
        self._load_frame(val - 1)

    def _load_frame(self, idx: int):
        if self._img_frames is None:
            return
        n = self._img_frames["n"]
        idx = max(0, min(idx, n - 1))
        self._img_frame_idx = idx
        raw = self._get_frame_array(idx)
        self._frame_spin.blockSignals(True)
        self._frame_spin.setValue(idx + 1)
        self._frame_spin.blockSignals(False)
        self._set_loaded_image(raw)

    def _set_loaded_image(self, raw: np.ndarray):
        self._orig_dtype = raw.dtype
        self._image = raw.astype(np.float32)
        sentinel = _SENTINELS.get(np.dtype(raw.dtype).name)
        if sentinel is not None:
            self._upper.setValue(float(sentinel))
        self._viewer.set_raw_frame(self._image, self._disp_codes)
        n = self._img_frames["n"] if self._img_frames is not None else 1
        frame_info = f"  frame {self._img_frame_idx + 1}/{n}" if n > 1 else ""
        self._stat_lbl.setText(
            f"Loaded: {self._image.shape[1]}×{self._image.shape[0]}  dtype={raw.dtype}  "
            f"range [{raw.min():.0f}, {raw.max():.0f}]{frame_info}")

    def _threshold_source_image(self) -> np.ndarray:
        """The 2-D image the threshold step (section 1) is computed against:
        a projection across every frame of the Image source when a folder/
        multi-frame source is loaded AND a projection is selected, otherwise
        just the currently-displayed frame (``self._image``)."""
        proj = self._thresh_proj_combo.currentText()
        if self._img_frames is None or proj == "Current frame" or self._img_frames["n"] <= 1:
            return self._image
        total = self._img_frames["n"]
        # Always keep at least the last frame so a large skip can't empty the stack.
        start = min(max(0, self._thresh_skip.value()), total - 1)
        n = total - start
        skip_note = f" (skipping first {start})" if start else ""
        self._stat_prog.setText(
            f"Building {proj.lower()} projection across {n} frames{skip_note}…")
        QtWidgets.QApplication.processEvents()
        if proj == "Max":
            acc = np.asarray(self._get_frame_array(start), dtype=np.float32).copy()
            for i in range(start + 1, total):
                np.maximum(acc, self._get_frame_array(i), out=acc)
            return acc
        acc = np.zeros(self._image.shape, dtype=np.float64)
        for i in range(start, total):
            acc += self._get_frame_array(i)
        if proj == "Average":
            acc /= n
        return acc.astype(np.float32)

    def _on_show_overlay(self, visible: bool):
        self._viewer.set_overlay_visible(visible)

    def _compute(self):
        if self._image is None:
            self._notify("warning", "No image", "Load an image first."); return
        if self._mask_worker and self._mask_worker.isRunning():
            return
        lower = self._lower.value(); upper = self._upper.value()
        thresh_img = self._threshold_source_image()
        thresh_mask = np.zeros(thresh_img.shape, dtype=np.uint8)
        if lower > -1e9:
            thresh_mask |= (thresh_img <= lower).astype(np.uint8)
        if upper > 0:
            thresh_mask |= (thresh_img > upper).astype(np.uint8)
        self._thresh_mask = thresh_mask

        methods = {}
        if self._spatial_check.isChecked() or self._temporal_check.isChecked():
            methods["stat"] = {
                "spatial": self._spatial_check.isChecked(),
                "temporal": self._temporal_check.isChecked(),
                "k_sigma": self._k_sigma.value(),
                "hot_factor": self._hot_factor.value(),
                "dead_factor": self._dead_factor.value(),
                "frozen_frac": self._frozen_frac.value(),
                "gap_guard": self._gap_guard.value(),
                "gap_factor": self._gap_factor.value(),
                "overflow": upper if upper > 0 else None,
            }
        if self._spike_check.isChecked():
            methods["spike"] = {"n_sigma": self._spike_sigma.value(), "method": "laplacian"}
        if self._cosmic_check.isChecked():
            methods["cosmic_ray"] = {"n_sigma": self._cosmic_sigma.value()}
        if self._azim_check.isChecked() and self._calib_result is not None:
            methods["azimuthal"] = {"n_sigma": self._azim_sigma.value()}
        if self._learn_check.isChecked() and self._calib_result is not None:
            methods["learnable"] = {
                "n_steps": self._learn_steps.value(), "lr": self._learn_lr.value(),
                "sparsity_weight": self._learn_sparsity.value(), "init_weight": 0.9,
            }

        if not methods:
            self._set_mask(thresh_mask)
            self.computeFinished.emit(True, "threshold only")
            return

        self._stat_prog.setText("Computing mask…")
        stack_paths, stack_hdf5 = self._stack_source()
        stack_ge = None
        if len(stack_paths) == 1 and is_ge_file(stack_paths[0]):
            # One raw GE file is a frame STACK (like a 3-D HDF5 dataset), not
            # one frame; stride applies inside it.
            stack_ge = (stack_paths[0], max(1, self._stride_spin.value()))
            stack_paths = []
        self._mask_worker = MaskComputeWorker(
            self._image, thresh_mask, methods,
            stack_paths=stack_paths, stack_hdf5=stack_hdf5, stack_ge=stack_ge,
            calib_result=self._calib_result, parent=self)
        self._mask_worker.progress.connect(self._stat_prog.setText)
        self._mask_worker.finished.connect(self._on_mask_done)
        self._mask_worker.failed.connect(self._on_stat_fail)
        self._mask_worker.start()

    def _stack_source(self):
        """Resolve the stack source → (paths_list, hdf5_tuple).

        A single HDF5 file with a 3-D dataset returns ``([], (path, dataset, stride))``;
        a folder / glob / TIFF returns ``(paths_list, None)`` (each file = one frame)."""
        raw = self._stack_ed.text().strip()
        stride = max(1, self._stride_spin.value())
        if raw and is_h5(raw) and Path(raw).is_file():
            dset = self._stack_ds_combo.currentText().split("   ")[0].strip() or "exchange/data"
            return [], (raw, dset, stride)
        return self._collect_stack_paths(), None

    def _collect_stack_paths(self) -> list:
        stride = max(1, self._stride_spin.value())
        if self._stack_files:
            return self._stack_files[::stride]
        raw = self._stack_ed.text().strip()
        if not raw:
            return []
        p = Path(raw)
        if p.is_dir():
            paths = []
            for ext in ("*.tif", "*.tiff", "*.h5", "*.hdf5", "*.ge*"):
                paths.extend(sorted(p.glob(ext)))
        elif "*" in raw or "?" in raw:
            paths = sorted(Path(f) for f in _glob.glob(raw))
        elif p.is_file():
            paths = [p]
        else:
            return []
        return [str(x) for x in paths[::stride]]

    def _on_mask_done(self, mask: np.ndarray):
        self._set_mask(mask)
        self.computeFinished.emit(True, self._stat_prog.text())

    def _on_stat_fail(self, msg: str):
        self._stat_prog.setText("Failed — check parameters.")
        if self._agent_mode:
            self._agent_msgs.append(("error", "Mask error", msg))
        else:
            show_error(self, "Mask error", f"Statistical outlier mask failed:\n\n{msg}")
        self.computeFinished.emit(False, msg)

    def _set_mask(self, mask):
        """Set the *computed* mask (threshold/stat/loaded), apply pixel dilation,
        and refresh the final mask."""
        self._erase_undo.clear(); self._update_undo_btn()
        if mask is None:
            self._computed_mask = None
        else:
            m = mask.astype(bool)
            n = self._dilation_spin.value()
            if n > 0:
                from scipy.ndimage import binary_dilation
                m = binary_dilation(m, structure=np.ones((3, 3), dtype=bool), iterations=n)
            self._computed_mask = m
        self._emit_final()

    def _emit_final(self):
        """Combine computed + hand-drawn masks, update overlay/stats, emit maskReady."""
        parts = [m for m in (self._computed_mask, self._drawn_mask) if m is not None]
        if not parts:
            self._mask = None
            self._viewer.clear_overlay()
            self._stat_lbl.setText("No mask computed.")
            return
        final = parts[0].copy()
        for m in parts[1:]:
            final |= m
        final = final.astype(np.uint8)
        self._mask = final
        n_bad = int(final.sum()); n_tot = final.size; pct = 100 * n_bad / n_tot
        drawn_n = int(self._drawn_mask.sum()) if self._drawn_mask is not None else 0
        self._stat_lbl.setText(
            f"Bad pixels: {n_bad:,} / {n_tot:,} ({pct:.2f}%)"
            + (f"   (incl. {drawn_n:,} hand-drawn)" if drawn_n else "")
            + f"\nGood pixels: {n_tot - n_bad:,} ({100 - pct:.2f}%)")
        self._paint_overlay()
        self._save_btn.setEnabled(True)
        self._log_project_btn.setEnabled(True)
        self.maskReady.emit(final)

    # ── Hand-drawn shape masks ────────────────────────────────────

    _SHAPE_PEN = None  # set lazily

    def _on_draw_toggled(self, on: bool):
        if on and self._image is None:
            self._notify("warning", "No image", "Load an image first.")
            self._draw_check.setChecked(False); return
        self._draw_bar.setVisible(on)
        if not on:
            if self._point_btn.isChecked():
                self._point_btn.setChecked(False)
            if self._freeform_btn.isChecked():
                self._freeform_btn.setChecked(False)  # triggers _cancel_freeform via toggled signal

    def _pen(self):
        return pg.mkPen("#ff5a5a", width=2)

    def _ipen(self):
        return pg.mkPen("#5ab0ff", width=2, style=QtCore.Qt.DashLine)

    def _default_geom(self):
        """Reasonable starting (pos, size) for a new ROI, in image (x=Y, y=Z) coords."""
        NZ, NY = self._disp_shape()
        sx, sy = NY * 0.25, NZ * 0.25
        return (NY * 0.5 - sx / 2, NZ * 0.5 - sy / 2), (sx, sy)

    def _register(self, roi):
        roi.setZValue(20)
        roi.removable = True
        roi.sigRemoveRequested.connect(self._remove_roi)
        self._viewer._iv.addItem(roi)
        return roi

    def _add_rect(self):
        if not self._guard_draw(): return
        pos, size = self._default_geom()
        roi = pg.RectROI(pos, size, pen=self._pen(), rotatable=True)
        self._shapes.append({"kind": "shape", "roi": self._register(roi)})

    def _add_oval(self):
        if not self._guard_draw(): return
        pos, size = self._default_geom()
        roi = pg.EllipseROI(pos, size, pen=self._pen(), rotatable=True)
        self._shapes.append({"kind": "shape", "roi": self._register(roi)})

    def _add_circle(self):
        if not self._guard_draw(): return
        NZ, NY = self._disp_shape()
        d = min(NY, NZ) * 0.25
        roi = pg.CircleROI((NY * 0.5 - d / 2, NZ * 0.5 - d / 2), (d, d), pen=self._pen())
        self._shapes.append({"kind": "shape", "roi": self._register(roi)})

    def _add_polygon(self):
        if not self._guard_draw(): return
        NZ, NY = self._disp_shape()
        cx, cy, r = NY * 0.5, NZ * 0.5, min(NY, NZ) * 0.18
        pts = [[cx + r, cy], [cx, cy + r], [cx - r, cy], [cx, cy - r]]
        roi = pg.PolyLineROI(pts, closed=True, pen=self._pen())
        self._shapes.append({"kind": "shape", "roi": self._register(roi)})

    def _add_annulus(self):
        if not self._guard_draw(): return
        NZ, NY = self._disp_shape()
        do = min(NY, NZ) * 0.4; di = do * 0.5
        cx, cy = NY * 0.5, NZ * 0.5
        outer = pg.EllipseROI((cx - do / 2, cy - do / 2), (do, do), pen=self._pen(), rotatable=True)
        inner = pg.EllipseROI((cx - di / 2, cy - di / 2), (di, di), pen=self._ipen(), rotatable=True)
        self._register(outer); self._register(inner)
        self._shapes.append({"kind": "annulus", "outer": outer, "inner": inner})

    def _guard_draw(self) -> bool:
        if self._image is None:
            self._notify("warning", "No image", "Load an image first.")
            return False
        return True

    def _remove_roi(self, roi):
        for item in list(self._shapes):
            if item["kind"] == "shape" and item["roi"] is roi:
                self._viewer._iv.removeItem(roi); self._shapes.remove(item); return
            if item["kind"] == "annulus" and roi in (item["outer"], item["inner"]):
                self._viewer._iv.removeItem(item["outer"]); self._viewer._iv.removeItem(item["inner"])
                self._shapes.remove(item); return

    # ── Programmatic drawing (control API) ────────────────────────
    #
    # The same ROIs/points the toolbar buttons and mouse clicks create, placed
    # from numbers instead. Coordinates are RAW detector coordinates in
    # continuous pixel-edge units: x = column (Y), y = row (Z), and pixel
    # (c, r) covers [c, c+1] x [r, r+1]. They are carried into the painted
    # frame (the Data Viewer's Transforms) here, so a caller never has to know
    # which way up the detector is being shown. Apply with ``_apply_shapes``.

    SHAPE_KINDS = ("rectangle", "oval", "circle", "polygon", "annulus")

    def agent_add_shape(self, kind: str, center=None, size=None, angle: float = 0.0,
                        radius=None, r_outer=None, r_inner=None, points=None) -> int:
        """Add one drawn shape; returns its index in :meth:`agent_list_shapes`.

        rectangle / oval: ``center`` (x, y), ``size`` (width, height), ``angle`` in
        degrees CCW about the centre. circle: ``center``, ``radius``. annulus:
        ``center``, ``r_outer`` > ``r_inner`` >= 0 (the ring between them).
        polygon: ``points`` [(x, y), ...] (>= 3 vertices, closed)."""
        import math
        if self._image is None:
            raise ValueError("load an image first")
        if kind not in self.SHAPE_KINDS:
            raise ValueError(f"unknown shape kind {kind!r} (use one of {list(self.SHAPE_KINDS)})")
        raw_shape = self._image.shape
        codes = tuple(self._disp_codes)

        def _xy(v, what):
            try:
                x, y = float(v[0]), float(v[1])
            except Exception:
                raise ValueError(f"{what} must be [x, y]") from None
            if not (math.isfinite(x) and math.isfinite(y)):
                raise ValueError(f"{what} must be finite")
            return x, y

        def _roi(cls, cx, cy, w, h, ang, pen, **kw):
            a = math.radians(ang)
            pos = (cx - (w / 2 * math.cos(a) - h / 2 * math.sin(a)),
                   cy - (w / 2 * math.sin(a) + h / 2 * math.cos(a)))
            if codes:
                pos, sz, ang = map_roi_state(pos, (w, h), ang, raw_shape, codes)
            else:
                sz = (w, h)
            roi = cls(tuple(pos), tuple(sz), pen=pen, **kw)
            if ang:
                roi.setAngle(ang)
            return roi

        if kind in ("rectangle", "oval"):
            cx, cy = _xy(center, "center")
            w, h = _xy(size, "size")
            if w <= 0 or h <= 0:
                raise ValueError("size must be positive")
            cls = pg.RectROI if kind == "rectangle" else pg.EllipseROI
            self._shapes.append({"kind": "shape", "roi": self._register(
                _roi(cls, cx, cy, w, h, float(angle or 0.0), self._pen(), rotatable=True))})
        elif kind == "circle":
            cx, cy = _xy(center, "center")
            if radius is None or float(radius) <= 0:
                raise ValueError("radius must be positive")
            d = 2 * float(radius)
            self._shapes.append({"kind": "shape", "roi": self._register(
                _roi(pg.CircleROI, cx, cy, d, d, 0.0, self._pen()))})
        elif kind == "annulus":
            cx, cy = _xy(center, "center")
            if r_outer is None or r_inner is None or not (float(r_outer) > float(r_inner) >= 0):
                raise ValueError("annulus needs r_outer > r_inner >= 0")
            do, di = 2 * float(r_outer), 2 * float(r_inner)
            outer = self._register(_roi(pg.EllipseROI, cx, cy, do, do, 0.0, self._pen(), rotatable=True))
            inner = self._register(_roi(pg.EllipseROI, cx, cy, max(di, 1e-3), max(di, 1e-3), 0.0,
                                        self._ipen(), rotatable=True))
            self._shapes.append({"kind": "annulus", "outer": outer, "inner": inner})
        else:  # polygon
            pts = [_xy(p, "each polygon point") for p in (points or [])]
            if len(pts) < 3:
                raise ValueError("a polygon needs at least 3 points")
            if codes:
                pts = [map_point_xy(x, y, raw_shape, codes)[:2] for x, y in pts]
            self._shapes.append({"kind": "shape", "roi": self._register(
                pg.PolyLineROI([list(p) for p in pts], closed=True, pen=self._pen()))})
        self._draw_check.setChecked(True)     # show the toolbar, as if drawn by hand
        return len(self._shapes) - 1

    def agent_add_points(self, points) -> int:
        """Pick single pixels (what Point mode + clicks do). ``points`` is
        [(col, row), ...] in raw detector pixels. Returns how many were added."""
        if self._image is None:
            raise ValueError("load an image first")
        n_rows, n_cols = self._image.shape
        codes = tuple(self._disp_codes)
        added = 0
        for p in points or []:
            col, row = int(p[0]), int(p[1])
            if not (0 <= row < n_rows and 0 <= col < n_cols):
                raise ValueError(f"point ({col}, {row}) is outside the {n_cols}x{n_rows} detector")
            c2, r2 = im_trans_map_point(col, row, (n_rows, n_cols), codes) if codes else (col, row)
            self._points.append((c2, r2))
            dot = pg.ScatterPlotItem([c2], [r2], symbol="s", size=6,
                                     pen=pg.mkPen(None), brush=pg.mkBrush("#ff5a5a"))
            dot.setZValue(21)
            self._viewer._iv.addItem(dot)
            self._point_items.append(dot)
            added += 1
        if added:
            self._draw_check.setChecked(True)
        return added

    def agent_list_shapes(self) -> dict:
        """Drawn shapes (kind + geometry in the painted frame) and picked points."""
        def _roi(r):
            return {"pos": [round(r.pos().x(), 3), round(r.pos().y(), 3)],
                    "size": [round(r.size().x(), 3), round(r.size().y(), 3)],
                    "angle": round(float(r.angle()), 3)}
        out = []
        for i, item in enumerate(self._shapes):
            if item["kind"] == "annulus":
                out.append({"index": i, "kind": "annulus",
                            "outer": _roi(item["outer"]), "inner": _roi(item["inner"])})
            elif isinstance(item["roi"], pg.PolyLineROI):
                pts = self._poly_vertices(item["roi"])
                out.append({"index": i, "kind": "polygon",
                            "points": [[round(p.x(), 3), round(p.y(), 3)] for p in pts]})
            else:
                kind = ("rectangle" if isinstance(item["roi"], pg.RectROI) else
                        "circle" if isinstance(item["roi"], pg.CircleROI) else "oval")
                out.append({"index": i, "kind": kind, **_roi(item["roi"])})
        return {"shapes": out, "points": [list(p) for p in self._points],
                "frame": "painted (Data Viewer transforms applied)" if self._disp_codes else "raw"}

    def agent_remove_shape(self, index: int) -> None:
        """Remove shape ``index`` (as numbered by :meth:`agent_list_shapes`)."""
        if not (0 <= int(index) < len(self._shapes)):
            raise ValueError(f"no shape {index} (have {len(self._shapes)})")
        item = self._shapes[int(index)]
        self._remove_roi(item["roi"] if item["kind"] == "shape" else item["outer"])

    # ── Eraser ────────────────────────────────────────────────────
    #
    # Clears pixels of the mask that exists. It edits the two layers the final
    # mask is built from (computed, hand-drawn) in place, so the result survives
    # Save / Log to Project / project save exactly like any other mask. The
    # mask is raw-frame while the viewer paints the Data Viewer's orientation,
    # so the brush circle is built in the painted frame (what the user sees) and
    # carried to raw pixels with the reversed display codes.

    def _erase_diameter(self) -> float:
        return float(self._erase_slider.value())

    def _on_eraser_size_changed(self, v: int) -> None:
        self._erase_size_lbl.setText(f"{int(v)} px")
        if self._erase_ring is not None:
            r = v / 2.0
            self._erase_ring.setRect(-r, -r, 2 * r, 2 * r)

    def _on_eraser_toggled(self, on: bool) -> None:
        if on and self._image is None:
            self._notify("warning", "No image", "Load an image first.")
            self._erase_check.setChecked(False)
            return
        self._erase_active = bool(on)
        self._erase_bar.setVisible(bool(on))
        gv = self._viewer._iv.ui.graphicsView
        if on:
            # Brush and the point / freeform pickers all want the left button.
            if self._point_btn.isChecked():
                self._point_btn.setChecked(False)
            if self._freeform_btn.isChecked():
                self._freeform_btn.setChecked(False)
            if self._erase_filter is None:
                self._erase_filter = _EraserFilter(self)
                gv.viewport().installEventFilter(self._erase_filter)
            if self._erase_ring is None:
                ring = QtWidgets.QGraphicsEllipseItem()
                pen = pg.mkPen("#00e5ff", width=1.5); pen.setCosmetic(True)
                ring.setPen(pen)
                ring.setBrush(QtGui.QBrush(QtGui.QColor(0, 229, 255, 40)))
                ring.setZValue(40)
                self._viewer._iv.getView().addItem(ring, ignoreBounds=True)
                self._erase_ring = ring
            self._on_eraser_size_changed(self._erase_slider.value())
            self._erase_ring.setVisible(False)       # shown on the first mouse move
            gv.viewport().setCursor(QtCore.Qt.CrossCursor)
            gv.viewport().setMouseTracking(True)
        else:
            self._erase_end_stroke()
            if self._erase_ring is not None:
                self._erase_ring.setVisible(False)
            gv.viewport().unsetCursor()

    def _painted_to_raw(self, cols: np.ndarray, rows: np.ndarray):
        """Painted-frame pixel indices -> raw detector (rows, cols); identity when the
        viewer shows the raw orientation. Vectorised ``im_trans_map_point`` of the
        reversed display codes."""
        codes = tuple(reversed(tuple(self._disp_codes)))
        if not codes:
            return rows, cols
        n_rows, n_cols = self._disp_shape()
        cols = cols.copy(); rows = rows.copy()
        for c in codes:
            if c == 1:
                cols = n_cols - 1 - cols
            elif c == 2:
                rows = n_rows - 1 - rows
            elif c == 3:
                cols, rows = rows, cols
                n_rows, n_cols = n_cols, n_rows
        return rows, cols

    @staticmethod
    def _disc_indices(x: float, y: float, diameter: float, n_rows: int, n_cols: int):
        """Pixels (rows, cols) whose centres lie inside the circle of ``diameter`` at
        continuous position (x = column, y = row), clipped to the frame. The pixel
        under the cursor is always included, so even a 1-px brush erases something."""
        r = max(diameter, 1.0) / 2.0
        c0, c1 = int(np.floor(x - r)), int(np.ceil(x + r)) + 1
        r0, r1 = int(np.floor(y - r)), int(np.ceil(y + r)) + 1
        cc, rr = np.meshgrid(np.arange(c0, c1), np.arange(r0, r1))
        keep = ((cc + 0.5 - x) ** 2 + (rr + 0.5 - y) ** 2) < r * r
        keep |= (cc == int(np.floor(x))) & (rr == int(np.floor(y)))
        cc, rr = cc[keep], rr[keep]
        ok = (cc >= 0) & (cc < n_cols) & (rr >= 0) & (rr < n_rows)
        return rr[ok], cc[ok]

    def _erase_raw(self, rows: np.ndarray, cols: np.ndarray) -> int:
        """Clear the given RAW pixels from both mask layers; records them for undo in the
        open stroke. Returns how many mask pixels were actually cleared."""
        if self._mask is None or self._image is None or len(rows) == 0:
            return 0
        shape = self._image.shape
        if self._erase_stroke is None:
            self._erase_stroke = {"c": [], "d": []}
        flat = rows * shape[1] + cols
        cleared = 0
        for key, layer in (("c", self._computed_mask), ("d", self._drawn_mask)):
            if layer is None or layer.shape != shape:
                continue
            hit = layer[rows, cols]
            if hit.any():
                layer[rows[hit], cols[hit]] = False
                self._erase_stroke[key].append(flat[hit])
        # keep the displayed final mask in step without rebuilding it per mouse event
        if self._mask.shape == shape:
            before = int(self._mask[rows, cols].sum())
            new = np.zeros(len(rows), dtype=bool)
            for layer in (self._computed_mask, self._drawn_mask):
                if layer is not None and layer.shape == shape:
                    new |= layer[rows, cols]
            self._mask[rows, cols] = new.astype(self._mask.dtype)
            cleared = before - int(new.sum())
        return cleared

    def _erase_at(self, x: float, y: float) -> int:
        """Erase under the brush at painted-frame position (x = column, y = row)."""
        if self._image is None:
            return 0
        n_rows, n_cols = self._disp_shape()
        rr, cc = self._disc_indices(x, y, self._erase_diameter(), n_rows, n_cols)
        rows, cols = self._painted_to_raw(cc, rr)
        n = self._erase_raw(rows, cols)
        if n:
            self._erase_timer.start()          # coalesce repaints while dragging
        return n

    def _erase_refresh(self) -> None:
        """Light repaint during a drag: overlay + counts, without announcing the mask."""
        if self._mask is None:
            return
        n_bad = int(self._mask.sum()); n_tot = self._mask.size
        self._stat_lbl.setText(
            f"Bad pixels: {n_bad:,} / {n_tot:,} ({100 * n_bad / n_tot:.2f}%)   (erasing…)")
        self._paint_overlay()

    def _erase_end_stroke(self) -> None:
        """Close the open stroke: rebuild + announce the final mask once, push undo."""
        stroke, self._erase_stroke = self._erase_stroke, None
        self._erase_timer.stop()
        if not stroke:
            return
        item = {k: (np.concatenate(v) if v else np.empty(0, dtype=np.int64))
                for k, v in stroke.items()}
        if not (len(item["c"]) or len(item["d"])):
            return
        self._emit_final()
        self._erase_undo.append(item)
        del self._erase_undo[:-50]             # indices only, but bound it anyway
        self._update_undo_btn()

    def _update_undo_btn(self) -> None:
        self._erase_undo_btn.setEnabled(bool(self._erase_undo))

    def _undo_erase(self) -> bool:
        """Put back the pixels of the most recent finished erase stroke."""
        if not self._erase_undo or self._image is None:
            return False
        item = self._erase_undo.pop()
        shape = self._image.shape
        for key, layer in (("c", self._computed_mask), ("d", self._drawn_mask)):
            if layer is not None and layer.shape == shape and len(item[key]):
                np.put(layer, item[key], True)
        self._emit_final()
        self._update_undo_btn()
        return True

    def agent_erase(self, centers, diameter: Optional[float] = None) -> int:
        """Erase circles of ``diameter`` px (default: the slider) centred at each
        ``(x, y)`` in RAW detector coordinates (x = column, y = row, pixel (c, r) covers
        [c, c+1]) as ONE undoable stroke. Returns the number of mask pixels cleared."""
        if self._image is None:
            raise ValueError("load an image first")
        if self._mask is None:
            raise ValueError("there is no mask to erase")
        d = float(diameter) if diameter is not None else self._erase_diameter()
        if not d >= 1:
            raise ValueError("size must be >= 1 pixel")
        n_rows, n_cols = self._image.shape
        total = 0
        self._erase_stroke = None
        for c in centers or []:
            x, y = float(c[0]), float(c[1])
            rr, cc = self._disc_indices(x, y, d, n_rows, n_cols)
            total += self._erase_raw(rr, cc)
        self._erase_end_stroke()
        return total

    # ── Single-pixel point picking ────────────────────────────────

    def _toggle_point_mode(self, on: bool):
        if on and not self._guard_draw():
            self._point_btn.setChecked(False); return
        if on:
            self._erase_check.setChecked(False)     # both want the left mouse button
        self._point_mode = on
        self._ensure_click_proxy()

    # ── Freeform click-polygon ────────────────────────────────────

    def _toggle_freeform_mode(self, on: bool):
        if on and not self._guard_draw():
            self._freeform_btn.setChecked(False); return
        if on:
            self._erase_check.setChecked(False)
        self._freeform_mode = on
        self._close_shape_btn.setVisible(on)
        if not on:
            self._cancel_freeform()
        else:
            self._ensure_click_proxy()

    def _ensure_click_proxy(self):
        if self._click_proxy is None:
            self._click_proxy = pg.SignalProxy(
                self._viewer._iv.scene.sigMouseClicked, rateLimit=60,
                slot=self._on_scene_click)

    def _update_freeform_preview(self):
        """Redraw the live edge-lines and vertex dots from _freeform_pts."""
        pts = self._freeform_pts
        if not pts:
            return

        # Build coordinate arrays for the preview: vertices + closing segment back to start
        xs = [p[0] for p in pts] + [pts[0][0]]
        ys = [p[1] for p in pts] + [pts[0][1]]

        if self._freeform_line is None:
            self._freeform_line = pg.PlotDataItem(
                xs, ys,
                pen=pg.mkPen("#ffcc00", width=1.5),
                symbol=None)
            self._freeform_line.setZValue(22)
            self._viewer._iv.addItem(self._freeform_line)
        else:
            self._freeform_line.setData(xs, ys)

        vx = [p[0] for p in pts]
        vy = [p[1] for p in pts]
        if self._freeform_vdots is None:
            self._freeform_vdots = pg.ScatterPlotItem(
                vx, vy, symbol="o", size=7,
                pen=pg.mkPen("#ffcc00", width=1),
                brush=pg.mkBrush("#ffcc0088"))
            self._freeform_vdots.setZValue(23)
            self._viewer._iv.addItem(self._freeform_vdots)
        else:
            self._freeform_vdots.setData(vx, vy)

    def _close_freeform(self):
        """Seal the polygon: turn accumulated vertices into a PolyLineROI."""
        pts = self._freeform_pts
        if len(pts) < 3:
            self._notify("info", "Too few vertices",
                         "Place at least 3 vertices before closing the shape.")
            return
        # Remove live preview items
        self._cancel_freeform(keep_roi=True)
        # Create a proper closeable PolyLineROI from the accumulated vertices
        roi = pg.PolyLineROI(list(pts), closed=True, pen=self._pen())
        self._shapes.append({"kind": "shape", "roi": self._register(roi)})
        # Reset freeform state but leave the button toggled off
        self._freeform_mode = False
        self._freeform_btn.setChecked(False)
        self._close_shape_btn.setVisible(False)

    def _cancel_freeform(self, keep_roi=False):
        """Remove live preview graphics and reset vertex list."""
        if self._freeform_line is not None:
            self._viewer._iv.removeItem(self._freeform_line)
            self._freeform_line = None
        if self._freeform_vdots is not None:
            self._viewer._iv.removeItem(self._freeform_vdots)
            self._freeform_vdots = None
        self._freeform_pts = []

    def _on_scene_click(self, evt):
        event = evt[0]
        if event.button() != QtCore.Qt.LeftButton:
            return
        if self._image is None:
            return

        imgitem = self._viewer._iv.getImageItem()
        p = imgitem.mapFromScene(event.scenePos())
        x, y = float(p.x()), float(p.y())
        NZ, NY = self._disp_shape()

        # ── Freeform polygon mode ──
        if self._freeform_mode:
            if not (0 <= y < NZ and 0 <= x < NY):
                return
            if event.double():
                # Double-click: close without adding another vertex
                # (the preceding single-click already added the final vertex)
                if len(self._freeform_pts) >= 3:
                    self._close_freeform()
                return
            self._freeform_pts.append((x, y))
            self._update_freeform_preview()
            return

        # ── Single-pixel point mode ──
        if self._point_mode:
            col, row = int(x), int(y)
            if 0 <= row < NZ and 0 <= col < NY:
                self._points.append((col, row))
                dot = pg.ScatterPlotItem([col], [row], symbol="s", size=6,
                                         pen=pg.mkPen(None), brush=pg.mkBrush("#ff5a5a"))
                dot.setZValue(21)
                self._viewer._iv.addItem(dot); self._point_items.append(dot)

    # ── Rasterise shapes → mask ───────────────────────────────────

    def _raster_roi(self, roi) -> np.ndarray:
        """Boolean (NZ, NY) mask of pixels inside a pyqtgraph ROI (any shape)."""
        NZ, NY = self._disp_shape()
        imgitem = self._viewer._iv.getImageItem()
        path = imgitem.mapFromScene(roi.mapToScene(roi.shape()))
        qimg = QtGui.QImage(NY, NZ, QtGui.QImage.Format_Grayscale8)
        qimg.fill(0)
        painter = QtGui.QPainter(qimg)
        painter.setPen(QtCore.Qt.NoPen)
        painter.setBrush(QtGui.QColor(255, 255, 255))
        painter.drawPath(path)
        painter.end()
        bpl = qimg.bytesPerLine()
        ptr = qimg.constBits(); ptr.setsize(NZ * bpl)
        arr = np.frombuffer(ptr, np.uint8).reshape(NZ, bpl)[:, :NY]
        return arr > 127

    def _apply_shapes(self):
        if self._image is None:
            return
        if not self._shapes and not self._points:
            self._notify("info", "No shapes", "Draw a shape or pick points first.")
            return
        NZ, NY = self._disp_shape()
        drawn = np.zeros((NZ, NY), dtype=bool)
        for item in self._shapes:
            if item["kind"] == "shape":
                drawn |= self._raster_roi(item["roi"])
            else:  # annulus: region between outer and inner
                drawn |= (self._raster_roi(item["outer"]) & ~self._raster_roi(item["inner"]))
        for col, row in self._points:
            drawn[row, col] = True
        # Rasterised against what is on screen; the mask itself is raw-frame,
        # so undo the display transform. Reversing the code order inverts it
        # (each op is self-inverse) — the same idiom workers.py uses to bring
        # an azimuthal-clip mask back to raw.
        if self._disp_codes:
            drawn = _apply_im_trans(drawn.astype(np.uint8),
                                    tuple(reversed(self._disp_codes))).astype(bool)
        self._drawn_mask = drawn
        self._erase_undo.clear(); self._update_undo_btn()
        self._emit_final()

    def _clear_shapes(self):
        # Cancel any in-progress freeform polygon first
        self._cancel_freeform()
        self._freeform_mode = False
        self._freeform_btn.setChecked(False)
        self._close_shape_btn.setVisible(False)
        for item in self._shapes:
            if item["kind"] == "shape":
                self._viewer._iv.removeItem(item["roi"])
            else:
                self._viewer._iv.removeItem(item["outer"]); self._viewer._iv.removeItem(item["inner"])
        self._shapes.clear()
        for dot in self._point_items:
            self._viewer._iv.removeItem(dot)
        self._point_items.clear(); self._points.clear()
        self._drawn_mask = None
        self._erase_undo.clear(); self._update_undo_btn()
        self._emit_final()

    def _save(self):
        if self._mask is None: return
        path = self._save_edit.text().strip()
        if not path and self._agent_mode:
            self._notify("warning", "No path", "Set the Save path first.")
            return
        if not path:
            path, _ = QtWidgets.QFileDialog.getSaveFileName(
                self, "Save Mask", "mask.tif", "TIFF (*.tif)")
        if not path: return
        try:
            import tifffile
            tifffile.imwrite(str(path), self._mask)
            self._notify("info", "Saved", f"Mask saved:\n{path}")
        except Exception as e:
            self._notify("error", "Save error", str(e))

    def _log_to_project(self):
        """Append this mask (full parameters + the resulting compressed
        array) as a new FAIR-provenance attempt under a currently-open
        project's ``/analysis/mask`` — see ``project.append_mask_attempt``.
        Unlike Calibrate/Batch-Integrate there's no single "run finished"
        moment to auto-log from (a mask can come from Compute, Load, hand-
        drawn shapes, or any combination), so this is an explicit, user-
        triggered action, same click-when-ready contract as ``_save``."""
        if self._mask is None:
            return
        if not self._project_ctx or not self._project_ctx.path:
            self._notify("warning", "No project open",
                         "Open or create a project first (File ▸ Open Project…) to log this mask.")
            return
        cfg = {"fields": widgets_to_dict(self._state_widgets())}
        loader_state = {
            "path": self._img_edit.text().strip() or None,
            "h5_dataset": self._h5loc_edit.currentText().strip() if is_h5(self._img_edit.text().strip()) else None,
            "stack_files": self._stack_files,
            "img_frame_idx": self._img_frame_idx if self._img_frames is not None else None,
        }
        try:
            ref = project.append_mask_attempt(
                self._project_ctx.path, cfg=cfg, mask=self._mask, loader_state=loader_state,
                extra={"active_profile": settings.active_profile()})
            self._notify("info", "Logged to project", f"Mask attempt logged:\n{ref}")
        except Exception as e:
            self._notify("error", "Log to project failed", str(e))

    def apply_project_mask(self, meta: dict, mask_array: Optional[np.ndarray]) -> None:
        """Populate this tab from a recorded ``/analysis/mask`` attempt (see
        ``project.append_mask_attempt``) — mirrors
        ``CalibrationTab.apply_project_calibration``/
        ``BatchTab.apply_project_integration``'s "load this analysis into
        the tab, including its result" contract. Called after File ▸ Open
        Project… when the user opts to restore a mask attempt."""
        cfg = meta.get("cfg") or {}
        fields = cfg.get("fields") or {}
        loader_state = meta.get("loader_state") or {}
        img_path = loader_state.get("path")
        if img_path and Path(img_path).exists():
            self._img_edit.setText(img_path)
            self._load_image()
            frame_idx = loader_state.get("img_frame_idx")
            if frame_idx is not None and self._img_frames is not None:
                self._load_frame(int(frame_idx))
        apply_dict_to_widgets(self._state_widgets(), fields)
        self._stack_files = list(loader_state.get("stack_files") or []) or None
        if mask_array is not None:
            # The embedded array is already the final, fully-processed mask
            # (dilation etc. already applied when it was first computed) —
            # set it directly as the "computed" half rather than routing
            # through _set_mask, which would dilate it a second time.
            self._computed_mask = mask_array.astype(bool)
            self._drawn_mask = None
            self._erase_undo.clear(); self._update_undo_btn()
            self._emit_final()

    def _load_existing_mask(self):
        path = self._load_mask_edit.text().strip()
        if not path or not Path(path).exists():
            self._notify("warning", "Error", "File not found."); return
        try:
            import tifffile
            raw = tifffile.imread(path)
            self._set_mask((raw != 0).astype(np.uint8))
        except Exception as e:
            self._notify("error", "Load error", str(e))

    def get_mask(self) -> Optional[np.ndarray]:
        return self._mask

    # ── GUI state (Save/Load GUI State) ─────────────────────────────
    def _state_widgets(self) -> dict:
        return {
            "img_path": self._img_edit,
            "h5_dataset": self._h5loc_edit,
            "lower": self._lower,
            "upper": self._upper,
            "thresh_proj_combo": self._thresh_proj_combo,
            "thresh_skip": self._thresh_skip,
            "spatial_check": self._spatial_check,
            "temporal_check": self._temporal_check,
            "k_sigma": self._k_sigma,
            "hot_factor": self._hot_factor,
            "dead_factor": self._dead_factor,
            "frozen_frac": self._frozen_frac,
            "gap_guard": self._gap_guard,
            "gap_factor": self._gap_factor,
            "stack_ed": self._stack_ed,
            "stack_ds_combo": self._stack_ds_combo,
            "stride_spin": self._stride_spin,
            "spike_check": self._spike_check,
            "spike_sigma": self._spike_sigma,
            "cosmic_check": self._cosmic_check,
            "cosmic_sigma": self._cosmic_sigma,
            "azim_check": self._azim_check,
            "azim_sigma": self._azim_sigma,
            "learn_check": self._learn_check,
            "learn_steps": self._learn_steps,
            "learn_lr": self._learn_lr,
            "learn_sparsity": self._learn_sparsity,
            "dilation_spin": self._dilation_spin,
            "save_edit": self._save_edit,
            "load_mask_edit": self._load_mask_edit,
            "show_overlay_check": self._show_overlay_check,
            "draw_check": self._draw_check,
        }

    def get_state(self, sidecar_stem: Optional[str] = None) -> dict:
        """``sidecar_stem`` (if given) is the state file's path without its
        extension. A mask that's been drawn/computed but not yet exported via
        the Save button is auto-exported to ``<sidecar_stem>_mask.tif`` so it
        isn't silently lost."""
        state = {"fields": widgets_to_dict(self._state_widgets()),
                  "viewer": self._viewer.display_state()}
        if self._stack_files:
            state["stack_files"] = self._stack_files
        if self._img_frames is not None:
            state["img_frame_idx"] = self._img_frame_idx
        if self._mask is not None and sidecar_stem:
            try:
                import tifffile
                tifffile.imwrite(f"{sidecar_stem}_mask.tif", self._mask)
            except Exception:
                pass
        return state

    def set_state(self, state: dict, sidecar_stem: Optional[str] = None) -> None:
        # Load the image *before* applying the saved fields — `_load_image()`
        # auto-picks a dtype-based threshold sentinel, which must not clobber
        # an explicitly saved lower/upper threshold applied afterwards.
        fields = state.get("fields", {})
        img_path = fields.get("img_path")
        if img_path:
            self._img_edit.setText(img_path)
            if Path(img_path).exists():
                self._load_image()
                frame_idx = state.get("img_frame_idx")
                if frame_idx is not None and self._img_frames is not None:
                    self._load_frame(int(frame_idx))
        apply_dict_to_widgets(self._state_widgets(), fields)
        self._viewer.set_display_state(state.get("viewer"))
        self._stack_files = list(state["stack_files"]) if state.get("stack_files") else None
        if sidecar_stem:
            mask_path = Path(f"{sidecar_stem}_mask.tif")
            if mask_path.is_file():
                try:
                    import tifffile
                    raw = tifffile.imread(str(mask_path))
                    # The sidecar is the FINAL mask (dilation already applied when it
                    # was computed): set it directly, as apply_project_mask does --
                    # _set_mask would dilate it a second time.
                    self._computed_mask = (raw != 0)
                    self._drawn_mask = None
                    self._emit_final()
                except Exception:
                    pass
