"""Tab 2 — Calibrate.

Ports the v3 calibration tab and adds Phase-1 features:
  - pipeline dropdown (one-shot / frozen-point / frozen-point + one-shot)
  - refine-flags group (Lsd, BC, ty, tz, tx, Wavelength, Distortion)
  - read-only distortion-coefficient table
  - per-ring radial-residual bar chart (new bottom tab)
"""
from __future__ import annotations

import math
import re
import time
from pathlib import Path
from typing import Optional

import numpy as np
from PyQt5 import QtCore, QtGui, QtWidgets
import pyqtgraph as pg

from midas_gui.panel_toggle import install_panel_toggles
from midas_gui.constants import (
    TILED_DETECTOR_PRESETS, TILED_DEFAULT_SHIFT_PX, TILED_DEFAULT_ROT_DEG,
    TILED_DEFAULT_ROUNDS,
    PIPELINES, DEFAULT_PIPELINE, restored_pipeline_label,
    DEFAULT_WAVELENGTH, DEFAULT_PIXEL_UM, DEFAULT_LSD_UM, DEFAULT_BC_Y,
    DEFAULT_BC_Z, DEFAULT_CALIBRANT_TIF, DEFAULT_STEP_BC,
    DEFAULT_STEP_LSD_MM, DEFAULT_STEP_TILT, DISTORTION_NAMES, MATERIALS,
    calibrant_combo_items, is_dspacing_calibrant)
from midas_gui.helpers import (
    _fspin, _NoScrollSpinBox, _predict_ring_radii, _NoScrollComboBox,
    make_kedge_label, make_pixel_label, ring_xy_corrected, distortion_rho_d_um,
    ring_on_image_mask, refresh_combo_items, rmax_corner_px, apply_radial_threshold,
    default_radial_threshold_points, median_intensity_near_bc, _apply_im_trans,
    pixel_readout_text,
    widgets_to_dict, apply_dict_to_widgets, im_trans_codes_from_checkboxes,
    link_im_trans_checkboxes, set_im_trans_codes, set_paramstest_im_trans,
    finish_template_paramstest,
    paramstest_pairs, parse_dspacing_text, browse_start_dir, warn_if_path_missing,
    suggest_working_dir, check_output_dir_writable, scratch_dir, SCRATCH_DIRNAME)
from midas_gui.widgets import (
    PickableImageViewer, ProfileViewer, LogPanel, DataLoaderPanel, CakeViewer,
    RingResidualViewer, OriginToolButton, build_lab_frame_axes_items,
    ring_azimuth_residual, RadialThresholdEditor)
from midas_gui.workers import (CalibrationWorker, IntegrationWorker,
                               ManualDspacingCalibWorker, ProjectionWorker)
from midas_gui.dialogs import (_SaveParamstestDialog, DistortionRefineDialog,
                                DistortionSeedDialog, RingSelectDialog,
                                PARAMETER_LIMIT_ROWS, limit_window, show_error)
from midas_gui.calib_param_table import CalibrationParameterTable
from midas_gui.hydra_widgets import HydraModeRibbon
from midas_gui.hydra_calib_page import HydraCalibrationPage
from midas_gui import project
from midas_gui import settings
from midas_gui import style as S


def _shift_colour(t: float) -> tuple:
    """RGBA for a shift at fraction ``t`` of the largest: blue → cyan →
    white, which stays readable on the hot/gray detector colour maps."""
    stops = [(70, 120, 255), (0, 220, 255), (190, 255, 240), (255, 255, 255)]
    t = min(max(float(t), 0.0), 1.0) * (len(stops) - 1)
    i = min(int(t), len(stops) - 2)
    f = t - i
    c = [round(a + (b - a) * f) for a, b in zip(stops[i], stops[i + 1])]
    return (*c, 230)


def shift_arrow_polygon(cy, cz, vy, vz, size):
    """Filled arrow from (cy, cz) along (vy, vz), in pixel coordinates, as a
    list of (y, z) points; ``size`` (a module's short side) sets the shaft
    and head width. None for a zero-length arrow."""
    L = math.hypot(vy, vz)
    if L <= 0:
        return None
    uy, uz = vy / L, vz / L
    ny, nz = -uz, uy
    w = 0.05 * size
    h = min(0.45 * L, 0.16 * size)
    hw = 2.6 * w
    ty, tz = cy + vy, cz + vz
    by, bz = ty - uy * h, tz - uz * h
    return [(cy + ny * w / 2, cz + nz * w / 2), (by + ny * w / 2, bz + nz * w / 2),
            (by + ny * hw / 2, bz + nz * hw / 2), (ty, tz),
            (by - ny * hw / 2, bz - nz * hw / 2), (by - ny * w / 2, bz - nz * w / 2),
            (cy - ny * w / 2, cz - nz * w / 2)]


def rotation_arc(cy, cz, r, sweep_deg):
    """Curved arrow about (cy, cz): an arc of radius ``r`` starting at +Z and
    sweeping ``sweep_deg`` (positive = from +Y toward +Z, the direction a
    positive panel rotation turns), plus its arrowhead polygon. Returns
    ``((ys, zs), head_points)``, or None for a sweep under 4°."""
    if abs(sweep_deg) < 4.0:
        return None
    a0 = math.pi / 2
    a1 = a0 + math.radians(sweep_deg)
    n = max(8, int(abs(sweep_deg) / 6))
    ang = np.linspace(a0, a1 - math.copysign(0.18, sweep_deg) * min(1.0, abs(a1 - a0)), n)
    ys, zs = cy + r * np.cos(ang), cz + r * np.sin(ang)
    sgn = 1.0 if sweep_deg > 0 else -1.0
    ty, tz = cy + r * math.cos(a1), cz + r * math.sin(a1)       # tip
    dy, dz = -math.sin(a1) * sgn, math.cos(a1) * sgn            # tangent
    h = 0.32 * r
    by, bz = ty - dy * h, tz - dz * h
    ny, nz = -dz, dy
    head = [(ty, tz), (by + ny * h * 0.5, bz + nz * h * 0.5),
            (by - ny * h * 0.5, bz - nz * h * 0.5)]
    return (ys, zs), head


class _TitleOnlyToolTip(QtCore.QObject):
    """Show ``text`` as a checkable group box's tooltip only while the mouse is
    over its title/checkbox, not anywhere inside the box (a plain group-box
    tooltip is inherited by every child without one of its own)."""

    def __init__(self, box: QtWidgets.QGroupBox, text: str):
        super().__init__(box)
        self._box, self.text = box, text
        box.setToolTip("")
        box.installEventFilter(self)

    def title_rect(self) -> QtCore.QRect:
        opt = QtWidgets.QStyleOptionGroupBox()
        self._box.initStyleOption(opt)
        st = self._box.style()
        r = st.subControlRect(QtWidgets.QStyle.CC_GroupBox, opt,
                              QtWidgets.QStyle.SC_GroupBoxLabel, self._box)
        if self._box.isCheckable():
            r = r.united(st.subControlRect(QtWidgets.QStyle.CC_GroupBox, opt,
                                           QtWidgets.QStyle.SC_GroupBoxCheckBox,
                                           self._box))
        return r

    def eventFilter(self, obj, ev):
        if obj is self._box and ev.type() == QtCore.QEvent.ToolTip:
            if self.title_rect().contains(ev.pos()):
                QtWidgets.QToolTip.showText(ev.globalPos(), self.text, self._box)
            else:
                QtWidgets.QToolTip.hideText()
                ev.ignore()
            return True
        return False


class _BottomTabs(QtWidgets.QTabWidget):
    """The plots/Results/Log tab strip under the image viewer.

    A stock QTabWidget reports the largest minimum height of ANY page (the
    cake pages need ~250 px) as its own, so once a tall page had been shown
    the splitter handle could no longer be dragged below that. Here the
    minimum is just the tab bar plus a sliver: the pages clip instead, and
    the strip can be dragged to any height (or down to the tab bar alone)."""

    def minimumSizeHint(self):
        return QtCore.QSize(0, self.tabBar().sizeHint().height() + 4)


class CalibrationTab(QtWidgets.QWidget):
    calibrationDone = QtCore.pyqtSignal(object)   # AutoCalibrationResult
    pullGeometry = QtCore.pyqtSignal()            # request geometry from Data Viewer
    sendGeometryToViewer = QtCore.pyqtSignal(dict)  # push calibrated geometry → Data Viewer
    pullHydraFromViewer = QtCore.pyqtSignal()     # Hydra page's "← Data Viewer" clicked
    sendHydraGeometryToViewer = QtCore.pyqtSignal(int, dict)  # panel_num, geometry
    hydraPanelCalibrationDone = QtCore.pyqtSignal(int, object)  # panel_num, AutoCalibrationResult

    def __init__(self, parent=None):
        super().__init__(parent)
        self._image: Optional[np.ndarray] = None
        self._dark: Optional[np.ndarray] = None
        self._mask: Optional[np.ndarray] = None
        self._result = None
        self._worker = None
        self._int_worker = None
        self._calib_cancelled = False
        self._orphans: list = []       # aborted workers kept alive until they wind down
        self._ring_items: list = []
        self._calib_result = None
        self._dist_coeffs = set(DISTORTION_NAMES)   # distortion coeffs to refine
        self._seed_dist: dict = {}                  # {v2 coeff name: value} — from a result's feedback or typed in via _edit_seed_distortion
        self._last_dist_coeffs: Optional[set] = None  # coeffs selected for the last run
        self._last_refine_flags: Optional[dict] = None  # refine flags used for the last run
        self._last_fit_sigma: Optional[dict] = None     # per-parameter 1σ from the last manual fit
        self._last_at_limit: set = set()                # params that hit a limit last run
        # What the last crystalline run's windows were actually taken around.
        # Kept because "Feed result back to seed" rewrites the seed boxes
        # before the at-limit check reads them; see _crystalline_at_limit.
        self._last_limit_ctx: Optional[dict] = None
        # The Refine checkboxes are shared by the crystalline and manual fits,
        # but their sensible defaults are not. A crystalline CeO2 pattern fills
        # the detector and constrains Lsd and tilt well; a d-spacing calibrant
        # is fit from a handful of hand-picked points, often on a single short
        # ring arc, where floating Lsd on top of BC is badly conditioned and
        # tilt is not identifiable at all. So each mode keeps its own flags and
        # they are swapped on the calibrant transition, rather than one set of
        # defaults being wrong for one of the two.
        self._refine_state_xtal: Optional[dict] = None
        self._refine_state_dsp: dict = {"Lsd": False, "BC": True, "tx": False,
                                        "ty": False, "tz": False, "Wavelength": False}
        self._refine_mode_is_dsp: Optional[bool] = None
        # The limits column is likewise per-calibrant-kind — different rows,
        # different granularity, and "off" means unbounded for the manual fit
        # but "backend default" for the crystalline one. See _sync_limits_mode.
        self._limit_state_xtal: Optional[dict] = None
        self._limit_state_dsp: Optional[dict] = None
        self._limits_mode_is_dsp: Optional[bool] = None
        self._last_cfg: Optional[dict] = None          # cfg used for the last run (provenance)
        self._last_bright: Optional[np.ndarray] = None
        self._last_background: Optional[np.ndarray] = None
        self._project_ctx: Optional[project.ProjectContext] = None
        self._pending_log_result = None   # result awaiting _log_to_project once integration finishes
        self._expid_provider = None       # set by app.py; see set_expid_provider
        self._wd_declined = ""            # last unwritable candidate, logged once
        # Set by a control API (see control_api.py) before driving this tab
        # headlessly: the Run-time guard checks below and _on_fail's error
        # dialog would otherwise block the GUI event loop forever waiting
        # for a click nobody can give it. Off by default — purely interactive
        # use is completely unaffected.
        self._agent_mode = False
        self._last_agent_error: Optional[str] = None
        self._proj_active: bool = False               # a stack projection feeds the pipeline
        self._proj_image: Optional[np.ndarray] = None  # already dark/bright/background-corrected
        self._proj_worker: Optional[ProjectionWorker] = None
        # Set by _on_project_failed in agent mode — see that method and
        # control_api.op_calibrate_get_job, which reads this (not a dialog)
        # to report an async projection failure back to the caller.
        self._last_proj_error: Optional[str] = None
        self._blank_skip_path = None      # file whose blank opening frame was skipped
        self._tiled_detect_path = None    # file already checked for a tiled-detector grid
        self._panel_preset_applying = False
        self._build_ui()
        self._loader.set_path(DEFAULT_CALIBRANT_TIF)
        # Connected after the bundled demo image loads above, deliberately
        # unlike Batch Integrate (which connects before its own default load):
        # DEFAULT_CALIBRANT_TIF lives inside the installed package, so letting
        # it autofill would propose a working directory next to the source
        # tree on every cold start — a path nobody asked to write to.
        self._loader.dataChanged.connect(self._maybe_autofill_working_dir)

    def set_agent_mode(self, on: bool) -> None:
        """Enable/disable the blocking-dialog bypass used when a control API
        is driving this tab — see ``self._agent_mode``."""
        self._agent_mode = bool(on)

    def _warn_or_record(self, title: str, text: str, *, critical: bool = False) -> None:
        """A blocking ``QMessageBox.warning``/``.critical`` in interactive
        use; in agent mode, record the message instead so a control API can
        report it as a structured error, with no dialog to hang on."""
        if self._agent_mode:
            self._last_agent_error = f"{title}: {text}"
        elif critical:
            QtWidgets.QMessageBox.critical(self, title, text)
        else:
            QtWidgets.QMessageBox.warning(self, title, text)

    def set_mask_from_tab1(self, mask: Optional[np.ndarray]):
        self._loader.set_tab1_mask(mask)

    def set_project_context(self, ctx: "project.ProjectContext"):
        self._project_ctx = ctx
        self._hydra_page.set_project_context(ctx)

    def set_expid_provider(self, provider) -> None:
        """Wired by app.py's MainWindow: ``provider()`` returns the header's
        current Exp ID (shared app-wide, not owned by this tab). Feeds the
        saved-calibration name (``_default_save_stem``) and, as a fallback for
        layouts too shallow to read it off the path, the working-directory
        suggestion (``_suggest_working_dir``)."""
        self._expid_provider = provider
        # Forwarded the same way set_project_context is: the Hydra page is a
        # child of this tab, not separately wired by app.py.
        self._hydra_page._expid_provider = provider

    # ── Default names for saved calibrations ──────────────────────

    def _default_save_stem(self) -> str:
        """``<expid>_<calibration image stem>`` for the Save dialogs.

        Both halves are best-effort: a blank Exp ID or an empty Data path
        simply drops that half, so the suggestion degrades to the image stem,
        to the Exp ID, or — with neither — to "calibration", rather than
        offering something like ``_.instr.txt``.
        """
        parts = []
        try:
            expid = (self._expid_provider() or "").strip() if self._expid_provider else ""
        except Exception:
            expid = ""
        if expid:
            parts.append(expid)
        data_path = self._loader.data_path()
        if data_path:
            # .h5/.tif alike: one suffix off is enough, and a doubled
            # extension (".ge3.edf") keeps its first half, which is the
            # distinguishing part of the name.
            stem = Path(data_path).name.rsplit(".", 1)[0]
            if stem:
                parts.append(stem)
        return "_".join(parts) if parts else "calibration"

    def _suggest_working_dir(self):
        """The ``<expid>_bc`` folder implied by the loaded data, or None."""
        path = self._loader.data_path()
        if not path:
            return None
        try:
            expid = (self._expid_provider() or "").strip() if self._expid_provider else ""
        except Exception:
            expid = ""
        return suggest_working_dir(path, expid_fallback=expid)

    def _set_working_dir(self, d) -> None:
        self._out_ed.setText(str(d))
        reason = check_output_dir_writable(d)
        if reason:
            self._log.append(f"[calibrate] Warning: {reason}")

    def _apply_suggested_working_dir(self):
        """The Suggest button: overwrite whatever is there with the default."""
        d = self._suggest_working_dir()
        if d is None:
            self._log.append(
                "[calibrate] Can't derive a working directory from the loaded "
                "data path — pick one with the … button.")
            return
        self._set_working_dir(d)

    def _maybe_autofill_working_dir(self, *_a):
        """Fill the field on data load, but never overwrite the user's choice.

        Declines an unwritable candidate rather than pre-filling it: a path
        that looks accepted but fails at Run time is worse than an empty field
        that makes the user choose. The Suggest button still fills it — there
        the user asked, so they get the path and the warning.

        Silent when it can't derive one, unlike the Suggest button: this fires
        on every data change, and a log line per frame would be noise. The
        same reason a repeated unwritable candidate is only reported once.
        """
        if self._out_ed.text().strip():
            return
        d = self._suggest_working_dir()
        if d is None:
            return
        reason = check_output_dir_writable(d)
        if reason:
            if self._wd_declined != str(d):
                self._wd_declined = str(d)
                self._log.append(
                    f"[calibrate] No working directory filled in — {reason}")
            return
        self._set_working_dir(d)

    def _default_save_path(self, suffix: str) -> str:
        """``_default_save_stem()`` + *suffix*, under the Output dir if one is
        set (else beside the calibration image, else the process CWD).

        Returning a full path rather than a bare filename is what keeps the
        save dialog from opening on whatever directory the app happens to have
        been launched from.
        """
        out_dir = self._out_ed.text().strip()
        start = browse_start_dir(out_dir) if out_dir else browse_start_dir(self._loader.data_path())
        name = self._default_save_stem() + suffix
        return str(Path(start) / name) if start else name

    def import_hydra_from_viewer(self, data: dict):
        self._hydra_page.import_from_viewer(data)

    def get_hydra_export_for_viewer(self) -> dict:
        """Hydra page's anchor path + each present panel's best-known
        geometry — for the Data Viewer's Hydra "← Get from Calibrate"."""
        return self._hydra_page.export_for_viewer()

    def _on_mode_changed(self, mode: str):
        """Leftmost ribbon switched between "single" and "hydra" — swap the
        visible page, mirroring DataViewerTab's identical split."""
        self._mode_stack.setCurrentWidget(self._hydra_page if mode == "hydra" else self._hsplit)

    def set_hydra_available(self, enabled: bool) -> None:
        """Show/hide the Hydra option on the mode ribbon (only meaningful at
        the 1-ID-E beamline profile — see MainWindow.apply_hydra_visibility)."""
        self._mode_ribbon.set_hydra_enabled(enabled)

    def bind_hydra_registry(self, registry, label: str):
        """Same role as `widgets.DataLoaderPanel.bind_registry`, for this
        tab's Hydra loader (the Hydra page is built eagerly, unlike Batch
        Integrate's, so no deferred binding is needed)."""
        self._hydra_page._loader.bind_registry(registry, label)

    def refresh_calibrants(self) -> None:
        """Repopulate the Calibrant dropdown (single-detector view and every
        Hydra panel) from the just-activated profile's constants.CALIBRANTS /
        constants.MATERIALS."""
        refresh_combo_items(self._cal, calibrant_combo_items())
        self._hydra_page.refresh_calibrants()

    # ── UI ────────────────────────────────────────────────────────

    def _build_ui(self):
        root = QtWidgets.QHBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6); root.setSpacing(0)

        # Leftmost mode ribbon: "Single detector" (this tab's existing view)
        # vs. "Hydra" (4-panel GE detector calibration) — same pattern as
        # the Data Viewer tab's split.
        self._mode_ribbon = HydraModeRibbon()
        self._mode_ribbon.modeChanged.connect(self._on_mode_changed)
        root.addWidget(self._mode_ribbon)

        self._mode_stack = QtWidgets.QStackedWidget()
        root.addWidget(self._mode_stack, 1)

        split = QtWidgets.QSplitter(QtCore.Qt.Horizontal)
        split.setChildrenCollapsible(False); split.setHandleWidth(6)
        # Page = splitter on top + bottom ribbon holding minimised Data/Controls tabs.
        # (_hsplit is the stack page, which is what the mode switch selects.)
        _body = QtWidgets.QWidget()
        self._body_lay = QtWidgets.QVBoxLayout(_body)
        self._body_lay.setContentsMargins(0, 0, 0, 0); self._body_lay.setSpacing(2)
        self._body_lay.addWidget(split, 1)
        self._mode_stack.addWidget(_body); self._hsplit = _body

        # ── LEFT: data loader ──
        self._loader = DataLoaderPanel(mode="single", hide_frame_field=True)
        self._loader.setMinimumWidth(200)
        self._loader.dataChanged.connect(self._on_loader_data)
        self._loader.fieldsChanged.connect(self._on_fields_changed)
        self._loader.metadataDetected.connect(self._on_metadata_detected)
        split.addWidget(self._loader)

        # ── MIDDLE: parameters ──
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True); scroll.setMinimumWidth(260)
        inner = QtWidgets.QWidget()
        lv = QtWidgets.QVBoxLayout(inner); lv.setContentsMargins(2, 2, 2, 2); lv.setSpacing(8)
        scroll.setWidget(inner)
        # Cap the content width so widening the panel leaves blank space on the
        # right instead of stretching every row (incl. the footer below).
        inner.setMaximumWidth(400)

        def _br(w=30):
            b = QtWidgets.QPushButton("…"); b.setFixedWidth(w); return b

        # ── Pipeline ──
        pipe = S.make_card("Pipeline")
        self._pipeline = _NoScrollComboBox()
        self._pipeline.setMaximumWidth(280)
        for label, key, enabled in PIPELINES:
            self._pipeline.addItem(label, key)
            if not enabled:
                self._pipeline.model().item(self._pipeline.count() - 1).setEnabled(False)
        # One-shot uses E-M iters; Frozen-point has its own windows, and the
        # combined mode applies GUI windows only after its Frozen-point stage.
        self._pipeline.currentIndexChanged.connect(self._update_limits_label)
        _pi = self._pipeline.findData(DEFAULT_PIPELINE)
        if _pi >= 0 and self._pipeline.model().item(_pi).isEnabled():
            self._pipeline.setCurrentIndex(_pi)
        self._pipeline.setToolTip(
            "One-shot: default calibration.\n"
            "Frozen-point: fast / high-tilt calibration.\n"
            "Frozen-point + One-shot: use the Frozen-point solution to seed "
            "One-shot refinement. GUI ± ranges apply to the One-shot stage only.\n"
            "Multi-panel (tiled detector): Pilatus / EIGER. Global geometry, "
            "then per-module shifts with the globals held, then both together "
            "(set the module grid in 'Multi-panel detector').")
        pipe.body.addWidget(self._pipeline)
        lv.addWidget(pipe)

        # ── Detector & Calibrant ──
        det = S.make_card("Define experiment")
        self._load_calib_btn = QtWidgets.QPushButton("Load calibration file…")
        self._load_calib_btn.setToolTip(
            "Load geometry from a MIDAS paramstest (.txt), a calibration .json, "
            "or a pyFAI .poni — sets λ, pixel size, and the seed BC + Lsd.")
        self._load_calib_btn.clicked.connect(self._load_calib_file)
        self._from_view_btn = QtWidgets.QPushButton("→ Get from Data Viewer")
        self._from_view_btn.setToolTip(
            "Pull λ, pixel size, Lsd and beam centre from the Data Viewer tab "
            "into the detector + seed fields here.")
        self._from_view_btn.clicked.connect(self.pullGeometry.emit)
        _lrow = QtWidgets.QHBoxLayout(); _lrow.setSpacing(4)
        _lrow.addWidget(self._load_calib_btn); _lrow.addWidget(self._from_view_btn)
        _lrow.addStretch(1)
        det.body.addLayout(_lrow)
        self._wl = _fspin(0.001, 10.0, 5, DEFAULT_WAVELENGTH, "Å")
        self._cal = _NoScrollComboBox(); self._cal.addItems(calibrant_combo_items()); self._cal.setMaximumWidth(75)
        # A Form().row() stretches every field column equally, which spreads
        # "Calibrant:" arbitrarily far from λ as the panel widens. Build this
        # row by hand instead so the gap between the two fields stays small
        # and fixed, with the leftover width pushed past Calibrant.
        wl_row = QtWidgets.QHBoxLayout(); wl_row.setSpacing(4)
        wl_row.addWidget(make_kedge_label(self._wl, "λ:")); wl_row.addWidget(self._wl)
        wl_row.addSpacing(10)
        wl_row.addWidget(S.LabelRight("Calibrant:")); wl_row.addWidget(self._cal)
        # Ring numbers (backend ``ring_nr``) the user has unticked; empty = every
        # ring is used, which is the default and what every run did before.
        self._rings_excluded: list = []
        self._rings_btn = QtWidgets.QPushButton("Rings…")
        self._rings_btn.clicked.connect(self._edit_rings)
        wl_row.addWidget(self._rings_btn)
        # currentTextChanged, not _on_calibrant_changed: set_state restores the
        # combo with signals blocked and then calls _on_calibrant_changed itself,
        # which must not wipe the exclusions it is about to restore. Ring numbers
        # belong to one calibrant, so a real change resets them to "all".
        self._cal.currentTextChanged.connect(self._reset_rings_for_calibrant)
        self._sync_rings_btn()
        wl_row.addStretch(1)
        det.body.addLayout(wl_row)
        self._pxY = _fspin(1.0, 5000.0, 2, DEFAULT_PIXEL_UM, "µm")
        self._pxZ_check = QtWidgets.QCheckBox("pxZ")
        self._pxZ_spin = _fspin(1.0, 5000.0, 2, DEFAULT_PIXEL_UM, "µm"); self._pxZ_spin.setEnabled(False)
        self._pxZ_check.toggled.connect(self._pxZ_spin.setEnabled)
        prow = QtWidgets.QHBoxLayout(); prow.setSpacing(4)
        # No stretch on any of these: a stretched spinbox grows well past its
        # digits (up to its 104px cap), which visually reads as "far from" the
        # checkbox beside it even though it starts right after it. Pack all
        # three at their natural width and push the leftover space to a
        # trailing stretch instead.
        prow.addWidget(self._pxY); prow.addWidget(self._pxZ_check); prow.addWidget(self._pxZ_spin)
        prow.addStretch(1)
        det.body.addLayout(S.Form().row(
            (make_pixel_label(self._pxY, "Pixel:", also=self._pxZ_spin), prow)))
        self._flip_y = QtWidgets.QCheckBox("Flip Y"); self._flip_z = QtWidgets.QCheckBox("Flip Z")
        self._transp = QtWidgets.QCheckBox("Transpose")
        link_im_trans_checkboxes(self._flip_y, self._flip_z, self._transp)
        for cb in (self._flip_y, self._flip_z, self._transp):
            cb.toggled.connect(self._on_im_trans_changed)

        def _vsep():
            f = QtWidgets.QFrame()
            f.setFrameShape(QtWidgets.QFrame.VLine)
            f.setFrameShadow(QtWidgets.QFrame.Sunken)
            return f

        tb2 = QtWidgets.QHBoxLayout(); tb2.setSpacing(8)
        tb2.addWidget(QtWidgets.QLabel("Transforms:"))
        tb2.addWidget(self._flip_y); tb2.addWidget(_vsep())
        tb2.addWidget(self._flip_z); tb2.addWidget(_vsep())
        tb2.addWidget(self._transp); tb2.addStretch(1)
        det.body.addLayout(tb2)
        lv.addWidget(det)

        # ── Manual ring-picking (non-crystalline calibrants) ──
        manual = S.make_card("Manual ring-picking (non-crystalline calibrants)")
        self._manual_card = manual
        manual_hint = QtWidgets.QLabel(
            "Shown because a calibrant with no space group is selected above "
            "(e.g. AgBH, or Custom d-spacings…): pick points on the image with "
            "'Pick d-spacing pts', tag each with its Ring #, then Run fits the "
            "geometry directly from Bragg's law, refining whichever parameters "
            "are ticked under Refine parameters.\n"
            "Defaults to beam centre only. Points spread over one short ring arc "
            "cannot separate Lsd from the beam centre, and constrain tilt hardly "
            "at all — pick across more rings and a wider arc before freeing "
            "those, and check the ± uncertainty reported for each fitted value.")
        manual_hint.setStyleSheet(f"color:{S.MUTED};font-size:10px"); manual_hint.setWordWrap(True)
        manual.body.addWidget(manual_hint)
        self._dsp_custom_ed = QtWidgets.QLineEdit()
        self._dsp_custom_ed.setPlaceholderText(
            "Custom d-spacings (Å), comma/space-separated, e.g. 58.38 29.19 19.46")
        self._dsp_custom_ed.setVisible(False)
        manual.body.addWidget(self._dsp_custom_ed)
        self._cal.currentTextChanged.connect(self._on_calibrant_changed)
        self._dsp_custom_ed.textChanged.connect(self._on_dspacing_picks_changed)
        self._dsp_summary = QtWidgets.QLabel("No points picked yet.")
        self._dsp_summary.setStyleSheet(f"color:{S.MUTED};font-size:10px"); self._dsp_summary.setWordWrap(True)
        manual.body.addWidget(self._dsp_summary)
        lv.addWidget(manual)

        # ── Threshold (calibration image only) ──
        thr = S.make_card("Radially adaptive threshold (interactive curve in r from BC)")
        thr.setCheckable(True); thr.setChecked(False)
        thr.setToolTip(
            "When on, a pixel is set to 0 in the image fed to the calibration\n"
            "pipeline (and the live preview) if it is dimmer than the curve\n"
            "plotted below at its distance r (px) from the current beam centre\n"
            "(Seed card BC, as set by typing, Pick BC, or Pick Ring).")
        self._thr_check = thr
        self._thr_editor = RadialThresholdEditor()
        self._thr_editor.set_editable(False)

        self._thr_dialog = QtWidgets.QDialog(self, QtCore.Qt.Window)
        self._thr_dialog.setWindowTitle("Radially adaptive threshold curve")
        self._thr_dialog.resize(700, 480)
        dlg_layout = QtWidgets.QVBoxLayout(self._thr_dialog)
        thr_hint = QtWidgets.QLabel(
            "Drag points to reshape · double-click empty space to add · "
            "double-click a point to remove (min 2) · scroll/drag to zoom the\n"
            "Y-axis (X is fixed to the detector's radius range)")
        thr_hint.setStyleSheet(f"color:{S.MUTED};font-size:10px"); thr_hint.setWordWrap(True)
        dlg_layout.addWidget(thr_hint)
        dlg_layout.addWidget(self._thr_editor)

        thr_btn = QtWidgets.QPushButton("Adjust curve…")
        thr_btn.clicked.connect(self._open_threshold_dialog)
        thr.body.addWidget(thr_btn)
        thr.toggled.connect(self._on_threshold_toggled)
        self._thr_editor.pointsChanged.connect(self._on_threshold_points_changed)
        lv.addWidget(thr)

        # ── Projection (hdf5 / folder) ──
        # Mirrors the Data Viewer's own "Projection" card (tab_view.py) —
        # same Method/Skip/N-frames controls and "Project stack" button,
        # async via ProjectionWorker. Unlike Data Viewer (which just swaps
        # what the viewer displays), the projected image also becomes the
        # pipeline's input image — see _source_image/_run.
        projc = S.make_card("Projection")
        projc.setToolTip(
            "Project (max/sum/mean) a range of frames into one image used "
            "for calibration. Requires a multi-frame source.")
        m_row = QtWidgets.QHBoxLayout(); m_row.setSpacing(8)
        m_row.addWidget(S.LabelRight("Method:"))
        self._proj_method = {}
        for meth in ("max", "sum", "mean"):
            rb = QtWidgets.QRadioButton(meth.capitalize()); m_row.addWidget(rb)
            self._proj_method[meth] = rb
        self._proj_method["max"].setChecked(True)
        m_row.addStretch(1)
        projc.body.addLayout(m_row)
        self._proj_skip = _NoScrollSpinBox(); self._proj_skip.setRange(0, 999999)
        self._proj_nframes = _NoScrollSpinBox(); self._proj_nframes.setRange(0, 999999)
        self._proj_nframes.setToolTip("Number of frames to project. 0 = all.")
        self._proj_skip.setFixedWidth(72); self._proj_nframes.setFixedWidth(72)
        pf = S.Form()
        pf.row(("Skip frames:", self._proj_skip), ("N frames (0=all):", self._proj_nframes))
        projc.body.addLayout(pf)
        self._proj_btn = QtWidgets.QPushButton("Project stack")
        self._proj_btn.clicked.connect(self._project)
        self._proj_clear_btn = QtWidgets.QPushButton("Use current frame")
        self._proj_clear_btn.clicked.connect(self._on_project_clear)
        projc.body.addLayout(S.button_grid([self._proj_btn, self._proj_clear_btn], 2))
        self._proj_note = QtWidgets.QLabel("")
        self._proj_note.setStyleSheet(f"color:{S.MUTED};font-size:10px"); self._proj_note.setWordWrap(True)
        projc.body.addWidget(self._proj_note)
        self._proj_card = projc
        projc.setEnabled(False)
        lv.addWidget(projc)
        # An empty frame renders as a correct picture of nothing, which reads
        # as a failed load. Warned here, beside the control that fixes it.
        self._blank_note = QtWidgets.QLabel("")
        self._blank_note.setStyleSheet(
            f"color:{S.WARN};font-size:10px" if hasattr(S, "WARN")
            else "color:#e0a030;font-size:10px")
        self._blank_note.setWordWrap(True)
        self._blank_note.setVisible(False)
        lv.addWidget(self._blank_note)

        # ── Initial seed ──
        # "Manual seed…" opens a non-modal per-parameter panel (ManualSeedDialog):
        # BC (as one pair — the backend only accepts BC_y/BC_z together, see
        # calib._resolve_seed), Lsd, tx, ty, tz can each be independently
        # ticked "include in seed"; an unticked parameter behaves exactly as
        # if seeding were off for it alone (auto-seed for BC/Lsd, 0° default
        # for a tilt). `_manual_seed_check` is kept only as a derived bulk
        # on/off convenience — see `_on_seed_master_toggled`/
        # `_on_seed_enable_changed` — for project-file backward compatibility
        # and the Hydra cross-panel sync (hydra_calib_page._sync_seed_checkbox).
        self._manual_seed_check = QtWidgets.QCheckBox("Use manual seed")
        self._manual_seed_check.setTristate(True)
        self._manual_seed_check.setVisible(False)   # superseded by the dialog; kept as internal/legacy state only
        self._syncing_seed_master = False
        # Beam-centre seed accepts up to 3 decimal places — a precisely-known
        # centre (e.g. from an external optical/mechanical measurement, or
        # copied from a fit result's own sub-pixel precision) can be entered
        # exactly rather than rounded to the nearest tenth of a pixel.
        #
        # Explicit arrow steps, from the same constants (and the same user
        # preference) the Data Viewer's geometry card uses. Without them these
        # spinboxes fall back to _fspin's adaptive stepping, which scales with
        # the value's magnitude: at BC_z ~ 1340 px one click moved 100 px, and
        # at Lsd = 1000 mm one click moved 50 mm — useless for nudging a seed.
        # _sync_seed_steps() overrides these per-box from the limit windows.
        self._seed_bcy = _fspin(-99999, 99999, 3, DEFAULT_BC_Y, "px",
                                step=DEFAULT_STEP_BC)
        self._seed_bcz = _fspin(-99999, 99999, 3, DEFAULT_BC_Z, "px",
                                step=DEFAULT_STEP_BC)
        # Lsd shown/entered in mm; calculations & files use µm.
        self._seed_lsd = _fspin(0.001, 1e5, 3, DEFAULT_LSD_UM / 1000.0, " mm",
                                step=DEFAULT_STEP_LSD_MM)
        # Seed tilts (deg). Honoured by the four-stage / advanced pipelines; the
        # one-shot / first-time paths seed tilts only if the installed backend
        # exposes initial-tilt kwargs (otherwise they start at 0).
        # tx is the panel's installation azimuth about the beam, not a small
        # alignment tilt like ty/tz: real fitted Hydra geometries run the whole
        # way round (the bundled example is 27.3 / 117.8 / 207.5 / 296.885).  A
        # +/-180 range made three of those four untypable, and -- worse --
        # setValue clamps silently, so loading such a file turned 296.885 into
        # 180 with nothing said.  ty/tz stay at +/-180; they are sub-degree.
        self._seed_tx = _fspin(-360, 360, 2, 0.0, "°", step=DEFAULT_STEP_TILT)
        self._seed_ty = _fspin(-180, 180, 2, 0.0, "°", step=DEFAULT_STEP_TILT)
        self._seed_tz = _fspin(-180, 180, 2, 0.0, "°", step=DEFAULT_STEP_TILT)
        self._seed_tilts = (self._seed_tx, self._seed_ty, self._seed_tz)
        for w in self._seed_tilts:
            w.setToolTip(
                "Honoured by Four-stage / Bayesian / Joint (always), and by "
                "One-shot (with or without Multi-panel / a partial distortion "
                "selection). Plain One-shot / First-time only honour this if "
                "the installed calibrate() backend exposes initial-tilt "
                "kwargs — a warning is logged before Run if it doesn't and "
                "this value is non-zero.")
        self._seed_en_bc = QtWidgets.QCheckBox("Beam centre")
        self._seed_en_lsd = QtWidgets.QCheckBox("Lsd")
        self._seed_en_tx = QtWidgets.QCheckBox("tx")
        self._seed_en_ty = QtWidgets.QCheckBox("ty")
        self._seed_en_tz = QtWidgets.QCheckBox("tz")
        # Distortion seed: unlike BC/Lsd/tilts, its values (up to 15
        # coefficients) don't fit an inline spinbox, so they live behind
        # their own "…" dialog (DistortionSeedDialog) — self._seed_dist
        # (a plain {name: value} dict, set up in __init__) is what it edits.
        # Seeded independently of BC/Lsd/tilts (see _manual_seed_kwargs):
        # ticking only this lets a known detector distortion be fixed as a
        # starting point while BC/Lsd still auto-seed.
        self._seed_en_dist = QtWidgets.QCheckBox("Distortion")
        # n/15 button: opens DistortionSeedDialog to see/edit the starting
        # value of each coefficient and tick which ones seed the fit. Not
        # gated by the Distortion seed tick (see _seed_gated) — accepting a
        # non-empty selection ticks it.
        self._seed_dist_btn = QtWidgets.QToolButton()
        self._seed_dist_btn.setText("0/15")
        self._seed_dist_btn.clicked.connect(self._edit_seed_distortion)
        self._seed_enables = (self._seed_en_bc, self._seed_en_lsd,
                              self._seed_en_tx, self._seed_en_ty, self._seed_en_tz,
                              self._seed_en_dist)
        #: Seed tick -> the widget(s) it gates. Driven by
        #: _sync_seed_enabled() rather than by per-checkbox toggled->setEnabled
        #: connections: a signal only fires when something *changes*, and
        #: apply_dict_to_widgets restores every tick with signals BLOCKED — so
        #: a project saved with seeds on reopened with the ticks checked and
        #: every value box greyed out. Ticked, and uneditable.
        self._seed_gated = (
            (self._seed_en_bc, (self._seed_bcy, self._seed_bcz)),
            (self._seed_en_lsd, (self._seed_lsd,)),
            (self._seed_en_tx, (self._seed_tx,)),
            (self._seed_en_ty, (self._seed_ty,)),
            (self._seed_en_tz, (self._seed_tz,)),
            (self._seed_en_dist, ()),
        )

        for cb in self._seed_enables:
            cb.toggled.connect(self._on_seed_enable_changed)
        # The summary line carries the seed *values*, so it has to follow the
        # spin boxes too — they are edited in ManualSeedDialog, by Pick BC /
        # Pick Ring, by the Data Viewer's "Send →" and by the result feedback,
        # none of which touch the enable ticks that _on_seed_enable_changed
        # hangs off.
        #
        # _update_limits_label for the same reason: every ± window is centred
        # on a seed value, so the bounds it prints move when the seed does.
        # Only the limit widgets used to refresh it, so the line sat at
        # whichever seed was current when a ± box was last touched — a
        # "Send →" of Lsd 13900 mm left it still printing the window around
        # 13868, which reads as Send having been dropped or halved.
        for w in (self._seed_bcy, self._seed_bcz, self._seed_lsd, *self._seed_tilts):
            w.valueChanged.connect(self._update_seed_summary)
            # The overlay follows the geometry that is current. Without this
            # the tab kept showing rings from an older fit after the seed was
            # replaced -- see _draw_seed_rings.
            w.valueChanged.connect(self._draw_seed_rings)
            w.valueChanged.connect(self._update_limits_label)
            w.valueChanged.connect(self._refresh_pixel_readout)
        self._wl.valueChanged.connect(self._update_limits_label)
        # The pixel readout is computed from the same seed geometry, and the
        # cursor does not move when a spin box does — pyqtgraph only emits
        # sigMouseMoved on actual motion, so without this the bar keeps
        # reporting 2θ for the geometry that was current when the mouse last
        # moved. Same staleness the Limits note above had.
        self._wl.valueChanged.connect(self._refresh_pixel_readout)
        self._pxY.valueChanged.connect(self._refresh_pixel_readout)
        self._pxZ_spin.valueChanged.connect(self._refresh_pixel_readout)
        self._pxZ_check.toggled.connect(self._refresh_pixel_readout)
        self._manual_seed_check.toggled.connect(self._on_seed_master_toggled)
        # Column 2 holds only two-decimal degree fields, so it does not need the
        # default numeric width — narrowing it is most of what keeps this card
        # (and with it the whole left column) from setting the panel width.
        for w in self._seed_tilts:
            w.setMaximumWidth(76)
        self._feedback_check = QtWidgets.QCheckBox("Feed result back to seed")
        self._feedback_check.setChecked(True)
        self._feedback_check.setToolTip(
            "After a calibration, copy the optimized BC / Lsd / tilts / distortion "
            "back into these seed fields so the next run starts from them.")
        self._seed_note = QtWidgets.QLabel("")
        self._seed_note.setStyleSheet(f"color:{S.ACCENT};font-size:10px"); self._seed_note.setWordWrap(True)
        self._seed_summary_lbl = QtWidgets.QLabel("")
        self._seed_summary_lbl.setStyleSheet(f"color:{S.MUTED};font-size:10px")
        self._seed_summary_lbl.setWordWrap(True)
        # BC without Lsd is a known-bad combination — Lsd/BC/tilt are near-
        # degenerate at small 2theta (see the Refine card / DECISIONS
        # 2026-09-09), so flag it rather than let a half-seeded geometry run away.
        self._seed_bc_lsd_warn = QtWidgets.QLabel("")
        self._seed_bc_lsd_warn.setStyleSheet("color:#d7861f;font-weight:bold;font-size:10px")
        self._seed_bc_lsd_warn.setWordWrap(True)
        self._seed_bc_lsd_warn.setVisible(False)

        # ── Refine parameters ──
        refc = S.make_card("Parameters  (Pick tools on image)")
        self._refine_summary_lbl = QtWidgets.QLabel("")
        self._refine_summary_lbl.setStyleSheet(f"color:{S.ACCENT};font-size:10px")
        self._refine_summary_lbl.setWordWrap(True)
        refc.body.addWidget(self._refine_summary_lbl)
        # Distortion and Residual map keep a grid of their own below the
        # table: both need a wider "…" button column, and a single shared
        # grid would tie their column widths to the parameter rows'.
        rfl_bottom = QtWidgets.QGridLayout(); rfl_bottom.setSpacing(4)
        self._ref_lsd = QtWidgets.QCheckBox("Lsd"); self._ref_lsd.setChecked(True)
        self._ref_bc = QtWidgets.QCheckBox("BC"); self._ref_bc.setChecked(True)
        self._ref_ty = QtWidgets.QCheckBox("ty"); self._ref_ty.setChecked(True)
        self._ref_tz = QtWidgets.QCheckBox("tz"); self._ref_tz.setChecked(True)
        self._ref_tx = QtWidgets.QCheckBox("tx")
        self._ref_wl = QtWidgets.QCheckBox("Wavelength")
        self._ref_dist = QtWidgets.QCheckBox("Distortion"); self._ref_dist.setChecked(False)
        self._build_rc = QtWidgets.QCheckBox("Residual map"); self._build_rc.setChecked(False)
        for w in (self._ref_lsd, self._ref_bc, self._ref_ty, self._ref_tz,
                  self._ref_tx, self._ref_wl):
            w.toggled.connect(self._on_refine_flags_changed)
        # One card, one row per parameter. Seed value, seed tick, refine
        # tick and +/- window are four decisions about the same parameter,
        # and they used to live in two places that could not be seen at
        # once -- the values behind a non-modal "Manual seed..." dialog, the
        # rest down here. The dialog never owned its widgets (it reparented
        # these same objects), so merging is a layout change: every
        # _state_widgets() key still points at the same box.
        #
        # The pairing is the part that is not obvious, so each row says what
        # the fit will do with it. Seeding something you are NOT refining is
        # how you pin a parameter to a measured value, which is exactly what
        # tx is for -- a panel's installation azimuth is an input the powder
        # fit must not touch, and nothing else on this tab said so.
        # Distortion's companion "…" button, opening the per-coefficient
        # dialog. Held in a container widget (not a bare layout) so the whole
        # thing can be hidden as one unit for calibrants with no distortion
        # refinement. Built before the table, which places it.
        # The "Distortion" name in the table is the button that opens the
        # picker; this label is the small "n/15" line under it (the table
        # owns the widget, which keeps the name _dist_btn).
        self._dist_row = QtWidgets.QWidget()
        drow = QtWidgets.QHBoxLayout(self._dist_row)
        drow.setContentsMargins(0, 0, 0, 0); drow.setSpacing(4)
        drow.addWidget(self._ref_dist)
        drow.addStretch(1)

        self._param_table = CalibrationParameterTable(
            seed_ticks={"BC": self._seed_en_bc, "Lsd": self._seed_en_lsd,
                        "tx": self._seed_en_tx, "ty": self._seed_en_ty,
                        "tz": self._seed_en_tz, "Distortion": self._seed_en_dist},
            seed_values={"BC_y": self._seed_bcy, "BC_z": self._seed_bcz,
                         "Lsd": self._seed_lsd, "tx": self._seed_tx,
                         "ty": self._seed_ty, "tz": self._seed_tz},
            refine_ticks={"BC": self._ref_bc, "Lsd": self._ref_lsd,
                          "tx": self._ref_tx, "ty": self._ref_ty,
                          "tz": self._ref_tz, "Wavelength": self._ref_wl},
            # "Distortion" intentionally absent: its tick travels inside
            # dist_refine_row, with the selector that belongs to it.
            dist_seed_btn=self._seed_dist_btn,
            dist_refine_row=self._dist_row,
            on_distortion_clicked=self._edit_distortion_coeffs,
            on_limits_changed=self._on_limits_changed, parent=self)
        self._dist_btn = self._param_table.dist_count_lbl
        self._dist_btn.hide()   # count now shown beside the Distortion row
        self._param_table.set_refine_boxes(
            {"Wavelength": self._ref_wl, "BC": self._ref_bc, "Lsd": self._ref_lsd, "tx": self._ref_tx,
             "ty": self._ref_ty, "tz": self._ref_tz,
             "Distortion": self._ref_dist})
        # Same dict objects the table built, so the limits machinery
        # (_sync_limits_mode / _sync_seed_steps / _update_limits_label /
        # _limits / _apply_limit_state) goes on working against them
        # unchanged.
        self._limit_widgets = self._param_table.limit_widgets
        # Range widths: same precision as the Hydra panel (set before any
        # value is restored so nothing is pre-rounded).
        for _n, _d in {"Lsd": 1, "BC_y": 1, "BC_z": 1, "tx": 1, "ty": 1,
                       "tz": 1, "wavelength_A": 3, "distortion": 3}.items():
            if _n in self._limit_widgets:
                self._limit_widgets[_n][1].setDecimals(_d)
        self._limit_name_lbls = self._param_table.limit_name_lbls
        self._limit_row_sub = self._param_table.limit_row_sub
        self._limit_row_cells = self._param_table.limit_row_cells
        self._limit_row_index = self._param_table.limit_row_index
        self._limit_cells = self._param_table.limit_cells
        self._limits_hdr = self._param_table._limits_hdr
        self._hard_cap = self._param_table._hard_cap
        self._hard_cap.toggled.connect(self._update_limits_label)
        self._limits_note = self._param_table._limits_note


        # Residual map is all that is left down here: the distortion refine
        # row moved up into the table's own Distortion row.
        rfl_bottom.addWidget(self._build_rc, 0, 0)
        # Azimuthal bin of the cake the fit measures rings on (EtaBinSize).
        # Not the "η:" box above the Radial Profile, which only re-bins the
        # displayed cake after a fit.
        self._fit_eta_bin = _fspin(0.5, 90.0, 1, 5.0, "°", step=0.5)
        self._fit_eta_bin.setFixedWidth(70)
        self._fit_eta_bin.setToolTip(
            "η bin of the fit (MIDAS EtaBinSize): the azimuthal width of the "
            "(η, R) cake cells the calibration measures ring positions on. The "
            "cake always spans −180° to +180°; each bin gives at most one "
            "fitted point per ring.\n\nSmaller bins give more points (MIDAS's "
            "reference parameters use 1°) but fewer pixels per bin, so noisier "
            "ones. 5° is the backend default.\n\nNot used by First-time "
            "(fixed 5°) or Frozen-point (picks points without a cake). The "
            "η box above the Radial Profile only changes the displayed cake.")
        _eta_lab = S.LabelRight("η bin (fit):")
        _eta_lab.setToolTip(self._fit_eta_bin.toolTip())
        rfl_bottom.addWidget(_eta_lab, 0, 2)
        rfl_bottom.addWidget(self._fit_eta_bin, 0, 3)
        rfl_bottom.setColumnStretch(1, 1)
        self._refine_grid = self._param_table.grid
        self._refine_grid_bottom = rfl_bottom
        self._ref_dist.toggled.connect(lambda _=0: self._update_dist_label())
        self._ref_dist.toggled.connect(self._on_refine_flags_changed)
        refc.body.addWidget(self._param_table)
        S.add_help_button(refc, lambda: self._param_table.help_html())
        refc.body.addLayout(rfl_bottom)
        refc.body.addWidget(self._seed_summary_lbl)
        refc.body.addWidget(self._seed_bc_lsd_warn)
        refc.body.addWidget(self._feedback_check)
        refc.body.addWidget(self._seed_note)

        lv.addWidget(refc)
        self._refc_card = refc
        self._update_seed_dist_label()
        self._sync_seed_enabled()
        self._update_seed_summary()
        self._update_seed_bc_lsd_warning()
        self._update_dist_label()
        self._update_limits_label()
        self._update_refine_summary()

        # ── Advanced ──
        grp_adv = QtWidgets.QGroupBox("Advanced")
        grp_adv.setCheckable(True); grp_adv.setChecked(False)
        av = QtWidgets.QVBoxLayout(grp_adv); av.setContentsMargins(8, 6, 8, 6); av.setSpacing(5)
        self._n_iter = _NoScrollSpinBox(); self._n_iter.setRange(1, 1_000_000); self._n_iter.setValue(4)
        self._n_iter.setFixedWidth(53)    # ~50% narrower than the default sizeHint
        # The crystalline note quotes n_iter x tol as the real envelope, so it
        # is stale the moment this changes.
        self._n_iter.valueChanged.connect(self._update_limits_label)
        self._lm_iter = _NoScrollSpinBox(); self._lm_iter.setRange(1, 1_000_000); self._lm_iter.setValue(200)
        self._lm_iter.setFixedWidth(63)   # ~40% narrower than the default sizeHint
        self._device = _NoScrollComboBox(); self._device.addItems(["cpu", "cuda"])
        # 20% of the 72px sizeHint would be 14px — too narrow for a combo box
        # to show its text past the 18px drop-down arrow, so 50px is the
        # practical floor that still keeps "cuda" legible.
        self._device.setFixedWidth(50)
        iter_row = QtWidgets.QHBoxLayout(); iter_row.setSpacing(4)
        iter_row.addWidget(S.LabelRight("E-M iters:")); iter_row.addWidget(self._n_iter)
        iter_row.addSpacing(10)
        iter_row.addWidget(S.LabelRight("LM iters:")); iter_row.addWidget(self._lm_iter)
        iter_row.addStretch(1)
        av.addLayout(iter_row)
        device_row = QtWidgets.QHBoxLayout(); device_row.setSpacing(4)
        device_row.addWidget(S.LabelRight("Device:")); device_row.addWidget(self._device)
        device_row.addStretch(1)
        av.addLayout(device_row)
        lv.addWidget(grp_adv)
        self._adv_grp = grp_adv
        S.collapse_when_unchecked(grp_adv)

        # ── Multi-panel ──
        grp_panel = QtWidgets.QGroupBox("Multi-panel detector")
        grp_panel.setCheckable(True); grp_panel.setChecked(False)
        # The general explanation belongs to the checkbox title only: a group
        # box tooltip otherwise shows over every child that has none of its
        # own (see _TitleOnlyToolTip).
        self._panel_grp_tip = _TitleOnlyToolTip(
            grp_panel,
            "Tiled detector (Pilatus, EIGER): the module grid, and per-module "
            "shifts refined on top of the global geometry. Runs the "
            "'Multi-panel (tiled detector)' pipeline (One-shot switches to it "
            "while this is ticked). Module gaps are masked automatically.")
        pv = QtWidgets.QVBoxLayout(grp_panel); pv.setContentsMargins(8, 6, 8, 6); pv.setSpacing(5)
        preset_row = QtWidgets.QHBoxLayout(); preset_row.setSpacing(6)
        _det_lab = S.LabelRight("detector:")
        preset_row.addWidget(_det_lab)
        self._panel_preset = _NoScrollComboBox()
        self._panel_preset.addItem("Custom")
        for _name in TILED_DETECTOR_PRESETS:
            self._panel_preset.addItem(_name)
        self._panel_preset.setToolTip(
            "Known module grids. Picked automatically when a loaded frame's "
            "size and empty module gaps match one; editing a number below "
            "switches back to Custom.")
        _det_lab.setToolTip(self._panel_preset.toolTip())
        preset_row.addWidget(self._panel_preset)
        preset_row.addStretch(1)
        pv.addLayout(preset_row)
        # The module grid must cover the (transformed) image exactly: the
        # gap mask is built from it and the run refuses a grid larger than
        # the frame. Said here, beside the controls that fix it.
        self._panel_size_note = QtWidgets.QLabel("")
        self._panel_size_note.setObjectName("panelSizeNote")
        self._panel_size_note.setStyleSheet(
            f"color:{S.WARN};font-size:10px" if hasattr(S, "WARN")
            else "color:#e0a030;font-size:10px")
        self._panel_size_note.setWordWrap(True)
        self._panel_size_note.setVisible(False)
        pv.addWidget(self._panel_size_note)
        self._pn_y = _NoScrollSpinBox(); self._pn_y.setRange(1, 1_000_000); self._pn_y.setValue(3)
        self._pn_z = _NoScrollSpinBox(); self._pn_z.setRange(1, 1_000_000); self._pn_z.setValue(8)
        self._ps_y = _NoScrollSpinBox(); self._ps_y.setRange(1, 1_000_000); self._ps_y.setValue(487)
        self._ps_z = _NoScrollSpinBox(); self._ps_z.setRange(1, 1_000_000); self._ps_z.setValue(195)
        self._pg_y = _NoScrollSpinBox(); self._pg_y.setRange(0, 1_000_000); self._pg_y.setValue(7)
        self._pg_z = _NoScrollSpinBox(); self._pg_z.setRange(0, 1_000_000); self._pg_z.setValue(17)
        for w in (self._pn_y, self._pn_z, self._ps_y, self._ps_z, self._pg_y, self._pg_z):
            w.setFixedWidth(64)   # ~50% narrower than the default rendered width
        self._pn_y.setToolTip("Number of modules along Y (across the frame's "
                              "width, i.e. module columns).")
        self._pn_z.setToolTip("Number of modules along Z (down the frame's "
                              "height, i.e. module rows).")
        self._ps_y.setToolTip("Width of one module along Y, in pixels "
                              "(sensitive area only, gap not included).")
        self._ps_z.setToolTip("Height of one module along Z, in pixels "
                              "(sensitive area only, gap not included).")
        self._pg_y.setToolTip("Dead gap between neighbouring modules along Y, "
                              "in pixels. Masked automatically.")
        self._pg_z.setToolTip("Dead gap between neighbouring modules along Z, "
                              "in pixels. Masked automatically.")
        # One row per quantity, Y field then Z field: a plain grid (not
        # S.Form) with the stretch on a trailing empty column, so the fields
        # stay flush left instead of being spread across the card.
        pf2 = QtWidgets.QGridLayout(); pf2.setHorizontalSpacing(6); pf2.setVerticalSpacing(5)
        pf2.setContentsMargins(0, 0, 0, 0)
        for r, (lab, row_tip, w_y, w_z) in enumerate((
                ("panels Nr.:", "Module grid: number of modules along Y and Z.",
                 self._pn_y, self._pn_z),
                ("panel size:", "Size of one module along Y and Z, in pixels.",
                 self._ps_y, self._ps_z),
                ("panel gap:", "Gap between modules along Y and Z, in pixels.",
                 self._pg_y, self._pg_z))):
            row_lab = S.LabelRight(lab); row_lab.setToolTip(row_tip)
            pf2.addWidget(row_lab, r, 0)
            for c, (axis, w) in enumerate((("Y", w_y), ("Z", w_z))):
                ax = QtWidgets.QLabel(axis); ax.setToolTip(w.toolTip())
                pf2.addWidget(ax, r, 1 + 2 * c)
                pf2.addWidget(w, r, 2 + 2 * c)
        pf2.setColumnStretch(5, 1)
        pv.addLayout(pf2)
        # Fit settings of the module stage (calib.run_tiled_panels).
        self._panel_shift = _fspin(0.1, 50.0, 1, TILED_DEFAULT_SHIFT_PX, " px", step=0.5)
        self._panel_shift.setToolTip(
            "Largest module shift the fit may use (±, px). A module that ends "
            "on this bound is flagged in the log: widen it then.")
        self._panel_rot = _fspin(0.0, 5.0, 2, TILED_DEFAULT_ROT_DEG, "°", step=0.1)
        self._panel_rot.setToolTip(
            "Module in-plane rotation bound (±°); 0 = translations only (the "
            "default: rotation changed nothing on held-out data for the 1-ID "
            "Pilatus 2M).")
        self._panel_rounds = _NoScrollSpinBox(); self._panel_rounds.setRange(1, 10)
        self._panel_rounds.setValue(TILED_DEFAULT_ROUNDS)
        self._panel_rounds.setToolTip(
            "Rounds of [global geometry with modules held] → [module shifts "
            "with globals held], before a final stage that refines both "
            "together. The rounds are only its warm start: 1 and 3 gave the "
            "same answer on the 1-ID Pilatus 2M.")
        # MIDAS FixPanelID: the module whose shift is held at zero. A common
        # shift of every module is the same as moving the beam centre, so one
        # module has to be pinned; the choice moves the beam centre and every
        # shift by the same amount and leaves the geometry the same.
        self._panel_fix = _NoScrollSpinBox(); self._panel_fix.setRange(0, 23)
        self._panel_fix.setValue(0)
        self._panel_fix.setToolTip(
            "Fixed panel (MIDAS FixPanelID): the module held at zero shift, "
            "as the reference the other modules' shifts are measured from. "
            "Module id = iy × (panels Z) + iz, counted from the frame's origin "
            "corner; tick 'panelID' above the image to see the numbers.\n\n"
            "The geometry does not depend on it: picking another module moves "
            "the beam centre and every shift by the same amount. Pick a module "
            "the rings cover well (not one under the beam stop). Written to a "
            "saved paramstest as FixPanelID.")
        for w in (self._panel_shift, self._panel_rot):
            w.setFixedWidth(88)       # room for the " px" / "°" suffix
        self._panel_rounds.setFixedWidth(72)
        self._panel_fix.setFixedWidth(72)
        pf3 = QtWidgets.QGridLayout(); pf3.setHorizontalSpacing(6); pf3.setVerticalSpacing(5)
        pf3.setContentsMargins(0, 0, 0, 0)
        for r, c, lab, w in ((0, 0, "max shift ±", self._panel_shift),
                             (0, 2, "rounds:", self._panel_rounds),
                             (1, 0, "rotation ±", self._panel_rot),
                             (1, 2, "fixed panel:", self._panel_fix)):
            lw = S.LabelRight(lab); lw.setToolTip(w.toolTip())
            pf3.addWidget(lw, r, c); pf3.addWidget(w, r, c + 1)
        pf3.setColumnStretch(4, 1)
        pv.addLayout(pf3)
        _psb_row = QtWidgets.QHBoxLayout()
        self._panel_shifts_btn = QtWidgets.QPushButton("Panel shifts…")
        self._panel_shifts_btn.setEnabled(False)
        self._panel_shifts_btn.setToolTip(
            "Show each module's fitted shift and rotation (enabled once a "
            "multi-panel calibration is on screen).")
        self._panel_shifts_btn.clicked.connect(self._show_panel_shifts_popup)
        _psb_row.addWidget(self._panel_shifts_btn); _psb_row.addStretch(1)
        pv.addLayout(_psb_row)
        self._panel_preset.currentTextChanged.connect(self._apply_panel_preset)
        for w in (self._pn_y, self._pn_z, self._ps_y, self._ps_z, self._pg_y, self._pg_z):
            w.valueChanged.connect(self._sync_panel_preset_label)
            w.valueChanged.connect(self._update_panel_size_note)
            w.valueChanged.connect(self._update_panel_id_overlay)
        for w in (self._pn_y, self._pn_z):
            w.valueChanged.connect(self._sync_panel_fix_range)
        self._panel_fix.valueChanged.connect(self._update_panel_id_overlay)
        grp_panel.toggled.connect(self._on_panel_group_toggled)
        self._panel_grp = grp_panel
        S.collapse_when_unchecked(grp_panel)
        # After collapse_when_unchecked, which shows EVERY child on ticking:
        # the size note then decides for itself whether it is needed.
        grp_panel.toggled.connect(self._update_panel_size_note)
        self._sync_panel_preset_label()
        self._sync_panel_fix_range()
        lv.addWidget(grp_panel)

        lv.addStretch(1)

        # ── Output / Run / Save — a fixed footer, not part of the scrollable
        # content above, so it stays pinned to the bottom of this panel no
        # matter how many cards above it are expanded ──
        footer = QtWidgets.QWidget()
        fv = QtWidgets.QVBoxLayout(footer); fv.setContentsMargins(2, 6, 2, 0); fv.setSpacing(6)
        fv.addWidget(S.hline())

        # Labelled "Working dir", but the attribute and state key stay
        # `_out_ed` / "out_ed" so projects saved before the rename still
        # restore into it — the directory means the same thing either way.
        self._out_ed = QtWidgets.QLineEdit()
        self._out_ed.setPlaceholderText("Working directory…")
        self._out_ed.setToolTip(
            "Working directory for this calibration.\n\n"
            "Intermediate files the fit produces (residual_corr.bin, the "
            "backend's calibration.json, panel shifts) go in a "
            f"{SCRATCH_DIRNAME}/ subfolder here, never next to your raw data. "
            "Delete that subfolder whenever you like — nothing you saved "
            "through a Save button lives in it.\n\n"
            "Defaults to the <expid>_bc analysis folder derived from the "
            "loaded data path. Also the folder the Save dialogs open on.")
        warn_if_path_missing(self._out_ed, self, is_output_dir=True)
        bou = _br(); bou.clicked.connect(lambda: self._out_ed.setText(
            QtWidgets.QFileDialog.getExistingDirectory(
                self, "Working directory", browse_start_dir(self._out_ed.text())) or ""))
        # Autofill only fires into an empty field, by design, so without a
        # button there is no way back to the derived default after a project
        # restore or a typo.
        self._suggest_out_btn = QtWidgets.QPushButton("Suggest")
        self._suggest_out_btn.setToolTip(
            "Fill in the <expid>_bc analysis folder, read off the loaded data "
            "path — the _bc folder the data already sits in if there is one, "
            "otherwise derived from the <outroot>/<expid>/<detector>/<froot>/ "
            "layout. No need to type the Exp ID first.")
        self._suggest_out_btn.clicked.connect(self._apply_suggested_working_dir)
        outr = QtWidgets.QHBoxLayout(); outr.setSpacing(4)
        outr.addWidget(self._out_ed, 1); outr.addWidget(bou)
        outr.addWidget(self._suggest_out_btn)
        # A Form().row() stretches its field column to fill the footer's full
        # width, so the row grows/shrinks with the splitter instead of
        # staying pinned to the left like the Run/Save rows below it.
        out_row = QtWidgets.QHBoxLayout(); out_row.setSpacing(4)
        out_row.addWidget(S.LabelRight("Working dir:")); out_row.addLayout(outr, 1)
        fv.addLayout(out_row)

        # ── Run + Save ──
        self._run_btn = S.primary_btn("Run Calibration")
        self._run_btn.clicked.connect(self._on_run_clicked)
        self._run_btn.setToolTip("Run Calibration")
        self._abort_btn = QtWidgets.QPushButton("Abort")
        self._abort_btn.setEnabled(False)
        self._abort_btn.setToolTip("Cancel: returns control immediately and discards the "
                                   "result. The running computation finishes in the background.")
        self._abort_btn.clicked.connect(self._abort)
        # Full-width Run with Abort pinned to its right, and the two Save
        # buttons as equal halves below it — the arrangement this tab had
        # before the footer was introduced. Upstream centred all four at fixed
        # pixel widths; that leaves the block floating free of the Output field
        # it belongs with, and a fixed width cannot follow the splitter or a
        # different font scale.
        run_row = QtWidgets.QHBoxLayout(); run_row.setSpacing(6)
        run_row.addWidget(self._run_btn, 1); run_row.addWidget(self._abort_btn)
        fv.addLayout(run_row)
        self._prog = QtWidgets.QProgressBar(); self._prog.setRange(0, 0); self._prog.setVisible(False)
        fv.addWidget(self._prog)
        self._save_json_btn = QtWidgets.QPushButton("Save .json"); self._save_json_btn.setEnabled(False)
        self._save_json_btn.clicked.connect(self._save_json)
        self._save_json_btn.setToolTip("Save .json")
        self._save_ps_btn = QtWidgets.QPushButton("Save paramstest.txt"); self._save_ps_btn.setEnabled(False)
        self._save_ps_btn.clicked.connect(self._save_paramstest)
        fv.addLayout(S.button_grid([self._save_json_btn, self._save_ps_btn], 2))

        mid_col = QtWidgets.QWidget()
        mid_v = QtWidgets.QVBoxLayout(mid_col); mid_v.setContentsMargins(0, 0, 0, 0); mid_v.setSpacing(0)
        mid_v.addWidget(scroll, 1)
        footer.setMaximumWidth(400)
        mid_col.setMaximumWidth(400 + 24)   # panel never wider than its content
        frow = QtWidgets.QHBoxLayout(); frow.setContentsMargins(0, 0, 0, 0)
        frow.addWidget(footer, 1000); frow.addStretch(1)
        mid_v.addLayout(frow)
        split.addWidget(mid_col)

        # Right: image + bottom tabs
        right = QtWidgets.QSplitter(QtCore.Qt.Vertical)
        self._img_view = PickableImageViewer()
        self._img_view.set_radial_readout_fn(self._radial_readout)
        self._img_view.bcPicked.connect(self._on_bc_picked)
        self._img_view.ringFitBC.connect(self._on_ring_fit_bc)
        self._img_view.dspacingPicksChanged.connect(self._on_dspacing_picks_changed)
        tb = self._img_view._toolbar_layout
        self._origin_btn = OriginToolButton(self._img_view)
        tb.addWidget(self._origin_btn)
        self._show_rings_check = QtWidgets.QCheckBox("Show rings"); self._show_rings_check.setChecked(True)
        self._show_rings_check.setToolTip(
            "Overlay the calibrant's predicted rings, drawn through the full "
            "forward model — fitted tilts and refined distortion both applied.")
        self._show_rings_check.toggled.connect(self._on_show_rings_toggled)
        tb.addWidget(self._show_rings_check)
        self._ring_status = QtWidgets.QLabel("")
        self._ring_status.setStyleSheet(f"color:{S.ACCENT};font-size:10px")
        tb.addWidget(self._ring_status)
        # Which pixels the fit will not see. The Mask card says how many are
        # masked, but a count cannot show *where* they are — whether a ring
        # arc you are about to pick points on is half excluded, or a module
        # gap sits across the beam centre. Off by default so it never hides
        # the rings on a tab whose whole job is picking them.
        self._show_mask_check = QtWidgets.QCheckBox("Mask")
        self._show_mask_check.setToolTip(
            "Shade the pixels excluded by the Mask card, in red. These are "
            "dropped from the fit and from every integration run from this "
            "tab.")
        self._show_mask_check.toggled.connect(self._on_show_mask_toggled)
        tb.addWidget(self._show_mask_check)
        self._mask_status = QtWidgets.QLabel("")
        self._mask_status.setStyleSheet(f"color:{S.MUTED};font-size:10px")
        tb.addWidget(self._mask_status)
        self._lab_axes_on = QtWidgets.QCheckBox("Lab-frame axes")
        self._lab_axes_on.setToolTip(
            "Overlay MIDAS lab-frame axes (X_Lab/Y_Lab), the beam-direction ⊗ "
            "glyph, and an η sweep arc, anchored at the current seed beam "
            "centre — lets you verify orientation/ImTransOpt at a glance.")
        self._lab_axes_on.toggled.connect(self._on_lab_axes_toggled)
        tb.addWidget(self._lab_axes_on)
        # Module numbers and boundaries of the Multi-panel card's grid, so the
        # ids in the shift table / Fixed panel can be found on the frame.
        self._panel_id_check = QtWidgets.QCheckBox("panelID")
        self._panel_id_check.setToolTip(
            "Overlay the module grid from the Multi-panel card: each module's "
            "boundary and its id (iy × panels Z + iz, the id used by the "
            "panel shifts and Fixed panel), drawn semi-transparent. The fixed "
            "(reference) module is drawn in orange.\n\nAfter a multi-panel "
            "fit, each module also shows its refined shift (straight arrow, "
            "coloured by size) and rotation (curved violet arrow), scaled up "
            "by the factors printed beside this box, with the values in px "
            "and degrees.")
        self._panel_id_items: list = []
        self._panel_id_check.toggled.connect(self._update_panel_id_overlay)
        tb.addWidget(self._panel_id_check)
        self._panel_id_note = QtWidgets.QLabel("")
        self._panel_id_note.setStyleSheet(f"color:{S.MUTED};font-size:10px")
        tb.addWidget(self._panel_id_note)
        self._axis_items: list = []
        for sig in (self._seed_bcy.valueChanged, self._seed_bcz.valueChanged):
            sig.connect(self._redraw_lab_axes_if_on)
        # Flipping the display origin inverts the ViewBox's Y axis; the compass
        # points at the hutch, not the pixel grid, so it is re-derived rather
        # than carried along (widgets.build_lab_frame_axes_items).
        self._img_view.originChanged.connect(self._redraw_lab_axes_if_on)
        # Nothing here redraws rings. This tab overlays one geometry and one
        # only — the calibration it produced. Dialling a geometry in by eye and
        # watching rings follow is the Data Viewer's Ring simulation card; a
        # second, weaker copy of it driven by the seed fields meant ticking
        # "Use manual seed" painted rings that no calibration had endorsed.
        img_container = QtWidgets.QWidget()
        icl = QtWidgets.QVBoxLayout(img_container)
        icl.setContentsMargins(0, 0, 0, 0); icl.setSpacing(0)
        icl.addWidget(self._img_view, 1)
        icl.addWidget(self._build_frame_scrub_bar())
        right.addWidget(img_container)

        bot = _BottomTabs()
        self._prof_view = ProfileViewer()
        ptb = self._prof_view._toolbar_layout
        self._cal_r_bin = _fspin(0.1, 20.0, 2, 1.0, "px"); self._cal_r_bin.setFixedWidth(78)
        self._cal_eta_bin = _fspin(0.5, 360.0, 1, 5.0, "°"); self._cal_eta_bin.setFixedWidth(64)
        self._cal_azim = _NoScrollComboBox()
        self._cal_azim.addItem("Pixel-weighted", True)
        self._cal_azim.addItem("η-bin mean", False)
        self._cal_azim.setToolTip(
            "1-D profile from the (η, R) cake: pixel-weighted mean (robust to partial\n"
            "azimuthal coverage / off-detector beam centre) vs unweighted η-bin mean.")
        reint_btn = QtWidgets.QPushButton("Re-integrate"); reint_btn.clicked.connect(self._reintegrate)
        ptb.insertWidget(3, reint_btn)
        ptb.insertWidget(3, self._cal_azim)
        ptb.insertWidget(3, self._cal_eta_bin)
        ptb.insertWidget(3, QtWidgets.QLabel("η:"))
        ptb.insertWidget(3, self._cal_r_bin)
        ptb.insertWidget(3, QtWidgets.QLabel("  R bin:"))
        bot.addTab(self._prof_view, "Radial Profile")
        self._cake_view = CakeViewer()
        bot.addTab(self._cake_view, "Eta vs R Cake")
        self._resid_cake_view = RingResidualViewer()
        bot.addTab(self._resid_cake_view, "Ring Residual")
        # Results tab: the full parameter set exactly as written to paramstest.txt,
        # laid out across several columns (the panel is wide but short) as plain text —
        # including the distortion coefficients (no table) — plus a button to push the
        # geometry to the Data Viewer.
        res_w = QtWidgets.QWidget(); rl = QtWidgets.QVBoxLayout(res_w)
        rl.setContentsMargins(10, 8, 10, 8); rl.setSpacing(8)
        hdr = QtWidgets.QHBoxLayout()
        hdr.addWidget(QtWidgets.QLabel("<b>Calibration parameters</b> "
                                       "(as written to <code>paramstest.txt</code>)"))
        hdr.addStretch(1)
        self._to_view_btn = QtWidgets.QPushButton("→ Send to Data Viewer")
        self._to_view_btn.setEnabled(False)
        self._to_view_btn.setToolTip(
            "Replace the Data Viewer tab's geometry fields (λ, pixel size, Lsd, beam "
            "centre) with these calibrated values.")
        self._to_view_btn.clicked.connect(self._send_to_viewer)
        hdr.addWidget(self._to_view_btn)
        rl.addLayout(hdr)

        self._param_grid = QtWidgets.QGridLayout()
        self._param_grid.setHorizontalSpacing(28); self._param_grid.setVerticalSpacing(9)
        _pg_host = QtWidgets.QWidget(); _pg_host.setLayout(self._param_grid)
        rl.addWidget(_pg_host)

        self._r_diag = QtWidgets.QLabel("Run a calibration to see the parameters.")
        self._r_diag.setStyleSheet(f"color:{S.MUTED};font-size:12px")
        self._r_diag.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
        rl.addWidget(self._r_diag)
        rl.addStretch(1)
        bot.addTab(res_w, "Results")
        # Panel Shifts tab: only present while the result on screen refined
        # module shifts (see _refresh_panel_shifts_tab).
        self._ps_tab = QtWidgets.QWidget()
        _psl = QtWidgets.QVBoxLayout(self._ps_tab)
        _psl.setContentsMargins(10, 8, 10, 8); _psl.setSpacing(6)
        self._ps_summary = QtWidgets.QLabel("")
        self._ps_summary.setWordWrap(True)
        self._ps_summary.setStyleSheet(f"color:{S.MUTED};font-size:11px")
        _psl.addWidget(self._ps_summary)
        self._ps_table = self._new_panel_shift_table()
        _psl.addWidget(self._ps_table, 1)
        self._ps_shown = False
        self._log = LogPanel()
        bot.addTab(self._log, "Log")
        # Let the Log text fill its whole tab page (no small 120px cap here).
        self._log.setMaximumHeight(16_777_215)
        right.addWidget(bot)
        right.setChildrenCollapsible(False)
        right.setStretchFactor(0, 3); right.setStretchFactor(1, 1)
        right.setSizes([680, 320])
        self._bot_tabs = bot
        self._right_split = right
        # "—" / "+" in the tab bar's corner: fold the strip down to its tab
        # bar and back (the Data/Controls panels' minimise, for this strip).
        self._bot_saved_sizes = None
        self._bot_toggle_btn = QtWidgets.QToolButton()
        self._bot_toggle_btn.setText("—")
        self._bot_toggle_btn.setAutoRaise(True)
        self._bot_toggle_btn.setToolTip(
            "Minimise this panel to its tab bar (drag the divider, or click "
            "a tab, to bring it back).")
        self._bot_toggle_btn.clicked.connect(self._toggle_bottom_tabs)
        bot.setCornerWidget(self._bot_toggle_btn, QtCore.Qt.TopRightCorner)
        bot.tabBarClicked.connect(lambda _i: self._set_bottom_collapsed(False))
        right.splitterMoved.connect(lambda *_: self._sync_bottom_toggle())
        right.setMinimumWidth(320)
        split.addWidget(right)
        split.setStretchFactor(0, 0); split.setStretchFactor(1, 0); split.setStretchFactor(2, 1)
        split.setSizes([286, 361, 950])
        # Data | Controls | Results: minimise Data/Controls to the bottom ribbon.
        self._body_lay.addWidget(install_panel_toggles(split, key="calibrate").ribbon)

        # Page 1: Hydra (4-panel GE detector) calibration.
        self._hydra_page = HydraCalibrationPage()
        self._hydra_page.pullFromViewer.connect(self.pullHydraFromViewer.emit)
        self._hydra_page.sendGeometryToViewer.connect(self.sendHydraGeometryToViewer.emit)
        self._hydra_page.panelCalibrationDone.connect(self.hydraPanelCalibrationDone.emit)
        self._mode_stack.addWidget(self._hydra_page)

        self._on_calibrant_changed(self._cal.currentText())

    # ── Data (from the loader panel) ──────────────────────────────

    def _build_frame_scrub_bar(self) -> QtWidgets.QWidget:
        """Prev/slider/next scrubber shown under the image viewer once the
        loaded source (HDF5 dataset / TIFF folder) has more than one frame —
        replaces the loader panel's compact "Frame:" spin, which this tab
        keeps hidden entirely (see ``DataLoaderPanel(hide_frame_field=True)``),
        mirroring ``CakeStackViewer``'s scrub bar in the Batch "Eta-R cakes"
        tab."""
        row = QtWidgets.QHBoxLayout()
        row.setContentsMargins(4, 2, 4, 2); row.setSpacing(4)
        self._frame_prev_btn = QtWidgets.QToolButton(); self._frame_prev_btn.setText("◀")
        self._frame_prev_btn.setObjectName("frameNavBtn")
        self._frame_prev_btn.setToolTip("Previous frame")
        self._frame_prev_btn.clicked.connect(lambda: self._step_frame(-1))
        row.addWidget(self._frame_prev_btn)
        self._frame_slider = QtWidgets.QSlider(QtCore.Qt.Horizontal)
        self._frame_slider.setObjectName("frameNavSlider")
        self._frame_slider.setMinimum(0)
        self._frame_slider.setPageStep(1)
        self._frame_slider.valueChanged.connect(self._loader.set_frame)
        row.addWidget(self._frame_slider, 1)
        self._frame_next_btn = QtWidgets.QToolButton(); self._frame_next_btn.setText("▶")
        self._frame_next_btn.setObjectName("frameNavBtn")
        self._frame_next_btn.setToolTip("Next frame")
        self._frame_next_btn.clicked.connect(lambda: self._step_frame(1))
        row.addWidget(self._frame_next_btn)
        self._frame_lbl = QtWidgets.QLabel("")
        self._frame_lbl.setMinimumWidth(90)
        row.addWidget(self._frame_lbl)
        self._frame_scrub_bar = QtWidgets.QWidget()
        self._frame_scrub_bar.setLayout(row)
        self._frame_scrub_bar.setVisible(False)
        return self._frame_scrub_bar

    def _step_frame(self, delta: int):
        n = self._loader.n_frames()
        if n <= 1:
            return
        self._frame_slider.setValue(
            min(max(self._frame_slider.value() + delta, 0), n - 1))

    def _sync_frame_scrub_bar(self):
        n = self._loader.n_frames()
        self._frame_scrub_bar.setVisible(n > 1)
        if n <= 1:
            return
        idx = self._loader.frame_index()
        self._frame_slider.blockSignals(True)
        self._frame_slider.setRange(0, n - 1)
        self._frame_slider.setValue(idx)
        self._frame_slider.blockSignals(False)
        self._frame_lbl.setText(f"frame {idx + 1}/{n}")

    def _on_loader_data(self):
        """New frame / data from the loader — refresh the calibration image, the
        threshold curve's default points, and the display."""
        self._sync_frame_scrub_bar()
        self._sync_proj_controls()
        self._image = self._source_image()
        # Before the early return, so loading a frame of a different shape
        # re-checks the mask against it either way.
        self._update_mask_overlay()
        if self._image is None:
            return
        self._reset_threshold_defaults()
        self._show_calib_image(autorange=True)
        self._skip_blank_opening_frame()
        self._detect_tiled_detector()
        self._update_panel_size_note()

    # ── Multi-panel (tiled detector) layout ──────────────────────

    def _panel_layout_dict(self) -> dict:
        return {"n_y": self._pn_y.value(), "n_z": self._pn_z.value(),
                "sy": self._ps_y.value(), "sz": self._ps_z.value(),
                "gap_y": self._pg_y.value(), "gap_z": self._pg_z.value()}

    def _panel_layout_text(self) -> str:
        d = self._panel_layout_dict()
        name = self._panel_preset.currentText()
        return (f"{name + ', ' if name != 'Custom' else ''}"
                f"{d['n_y']} x {d['n_z']} modules (Y x Z) of "
                f"{d['sy']} x {d['sz']} px, gaps {d['gap_y']} / {d['gap_z']} px")

    def _apply_panel_preset(self, name: str):
        lay = TILED_DETECTOR_PRESETS.get(name)
        if not lay:
            return
        self._panel_preset_applying = True
        try:
            for w, k in ((self._pn_y, "n_y"), (self._pn_z, "n_z"),
                         (self._ps_y, "sy"), (self._ps_z, "sz"),
                         (self._pg_y, "gap_y"), (self._pg_z, "gap_z")):
                w.setValue(int(lay[k]))
        finally:
            self._panel_preset_applying = False
        self._update_panel_size_note()

    def _sync_panel_preset_label(self, *_):
        """A hand edit of the grid that no longer matches the named preset
        shows "Custom" rather than a name that would now be wrong."""
        if getattr(self, "_panel_preset_applying", False):
            return
        cur = self._panel_layout_dict()
        # The name of whichever preset the grid now equals (a hand edit back
        # to a known detector, or the startup values), else Custom.
        name = next((n for n, lay in TILED_DETECTOR_PRESETS.items()
                     if dict(lay) == cur), "Custom")
        if name != self._panel_preset.currentText():
            self._panel_preset.blockSignals(True)
            self._panel_preset.setCurrentText(name)
            self._panel_preset.blockSignals(False)

    def _on_panel_group_toggled(self, on: bool):
        """Ticking Multi-panel selects the tiled-detector pipeline (One-shot
        would be rerouted to it anyway); unticking it leaves that pipeline,
        which cannot run without a layout, for One-shot."""
        idx_t = self._pipeline.findData("tiled_panels")
        if on and self._pipeline.currentData() == "one_shot" and idx_t >= 0:
            self._pipeline.setCurrentIndex(idx_t)
        elif not on and self._pipeline.currentData() == "tiled_panels":
            self._pipeline.setCurrentIndex(max(self._pipeline.findData("one_shot"), 0))
        if on and not getattr(self, "_restoring_state", False):
            self._select_closest_panel_preset()

    def _layout_image_shape(self):
        """``(NZ, NY)`` of the loaded frame as the fit sees it (Transforms
        applied), or None with no image."""
        if self._image is None or np.ndim(self._image) < 2:
            return None
        nz, ny = np.shape(self._image)[-2:]
        shape = np.empty((nz, ny), dtype=bool)
        codes = self._im_trans_codes()
        return _apply_im_trans(shape, codes).shape if codes else (nz, ny)

    def _sync_panel_fix_range(self, *_):
        """Fixed panel can name only a module of the current grid."""
        self._panel_fix.setMaximum(max(self._pn_y.value() * self._pn_z.value() - 1, 0))

    def _panel_fit_shifts(self):
        """``(dyz, dtheta, fix_id, note)`` of the fit on screen when it
        refined module shifts on the grid the Multi-panel card shows, else
        ``(None, None, None, note)`` with why not ("" = no multi-panel fit)."""
        from midas_gui.calib import panel_shift_arrays
        res = self._calib_result or self._result
        pl = getattr(res, "panel_layout", None) if res is not None else None
        if not pl:
            return None, None, None, ""
        cur = self._panel_layout_dict()
        same = all(int(pl.get(k, -1)) == int(cur[k]) for k in ("n_y", "n_z", "sy", "sz")) \
            and all(str(pl.get(k, 0)) == str(cur[k]) for k in ("gap_y", "gap_z"))
        if not same:
            return None, None, None, ("fit's module grid differs from the "
                                      "Multi-panel card: shifts not drawn")
        arrs = panel_shift_arrays(res)
        if arrs is None:
            return None, None, None, "module shifts of this result unreadable"
        return arrs[0], arrs[1], int(getattr(res, "fix_panel_id", 0) or 0), ""

    def _bottom_is_collapsed(self) -> bool:
        sizes = self._right_split.sizes()
        return len(sizes) > 1 and sizes[1] <= self._bot_tabs.minimumSizeHint().height() + 6

    def _sync_bottom_toggle(self):
        col = self._bottom_is_collapsed()
        self._bot_toggle_btn.setText("+" if col else "—")
        self._bot_toggle_btn.setToolTip(
            "Expand this panel" if col else
            "Minimise this panel to its tab bar (drag the divider, or click "
            "a tab, to bring it back).")

    def _set_bottom_collapsed(self, collapse: bool):
        sp = self._right_split
        sizes = sp.sizes()
        if len(sizes) < 2:
            return
        total = sum(sizes)
        if collapse and not self._bottom_is_collapsed():
            self._bot_saved_sizes = list(sizes)
            h = self._bot_tabs.minimumSizeHint().height()
            sp.setSizes([max(total - h, 1), h])
        elif not collapse and self._bottom_is_collapsed():
            saved = self._bot_saved_sizes
            if not saved or saved[1] <= self._bot_tabs.minimumSizeHint().height() + 6:
                saved = [int(total * 0.68), int(total * 0.32)]
            k = total / max(sum(saved), 1)
            sp.setSizes([int(saved[0] * k), total - int(saved[0] * k)])
        self._sync_bottom_toggle()

    def _toggle_bottom_tabs(self):
        self._set_bottom_collapsed(not self._bottom_is_collapsed())

    def _fill_panel_shift_table(self, table, summary, res) -> bool:
        """Fill ``table`` / ``summary`` with the module shifts of ``res``;
        False (nothing touched) when it has none. Shared by the Panel Shifts
        tab and its pop-up. Module ids are the backend's (id = iy × n_z + iz)."""
        from midas_gui.calib import panel_shift_arrays
        pl = getattr(res, "panel_layout", None) if res is not None else None
        arrs = None
        if pl:
            try:
                arrs = panel_shift_arrays(res)
            except Exception:
                arrs = None
        if arrs is None:
            return False
        dyz, dth = arrs
        n_z = int(pl["n_z"]); fix = int(getattr(res, "fix_panel_id", 0) or 0)
        mag = np.hypot(dyz[:, 0], dyz[:, 1])
        table.setRowCount(len(dyz))
        bold = QtGui.QFont(table.font()); bold.setBold(True)
        for i in range(len(dyz)):
            cells = [str(i), str(i // n_z), str(i % n_z),
                     f"{dyz[i, 0]:+.4f}", f"{dyz[i, 1]:+.4f}",
                     f"{mag[i]:.4f}", f"{dth[i]:+.4f}"]
            for c, txt in enumerate(cells):
                it = QtWidgets.QTableWidgetItem(txt)
                it.setTextAlignment(QtCore.Qt.AlignCenter)
                if i == fix:
                    it.setFont(bold)
                    it.setToolTip("Fixed (reference) module: held at zero shift.")
                table.setItem(i, c, it)
        worst = int(np.argmax(mag))
        summary.setText(
            f"{len(dyz)} modules ({int(pl['n_y'])} × {n_z}), reference module "
            f"{fix} (bold, held at zero). Largest shift: module {worst}, "
            f"{mag[worst]:.3f} px; RMS {float(np.sqrt(np.mean(mag ** 2))):.3f} px; "
            f"largest rotation {float(np.max(np.abs(dth))):.3f}°. "
            "Positive dY/dZ move the module's pixels toward +Y/+Z.")
        return True

    def _new_panel_shift_table(self):
        t = QtWidgets.QTableWidget(0, 7)
        t.setHorizontalHeaderLabels(
            ["Module", "Col (Y)", "Row (Z)", "dY (px)", "dZ (px)",
             "|shift| (px)", "dθ (°)"])
        t.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        t.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        t.setAlternatingRowColors(True)
        t.verticalHeader().setVisible(False)
        t.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.Stretch)
        return t

    def _refresh_panel_shifts_tab(self, result=None):
        """Show/hide the "Panel Shifts" tab (and enable the Multi-panel card's
        "Panel shifts…" button) for ``result`` (default: the fit on screen).
        Present only when that result refined module shifts."""
        if not hasattr(self, "_ps_tab"):
            return
        res = result if result is not None else (self._calib_result or self._result)
        bot = self._bot_tabs
        idx = bot.indexOf(self._ps_tab)
        ok = self._fill_panel_shift_table(self._ps_table, self._ps_summary, res)
        self._panel_shifts_btn.setEnabled(ok)
        if not ok:
            self._ps_table.setRowCount(0)
            if idx >= 0:
                bot.removeTab(idx)
            return
        if idx < 0:
            bot.insertTab(bot.indexOf(self._log), self._ps_tab, "Panel Shifts")

    def _show_panel_shifts_popup(self):
        """Pop-up with the module shifts of the fit on screen."""
        res = self._calib_result or self._result
        dlg = QtWidgets.QDialog(self)
        dlg.setWindowTitle("Panel shifts")
        lay = QtWidgets.QVBoxLayout(dlg)
        summ = QtWidgets.QLabel(""); summ.setWordWrap(True)
        summ.setStyleSheet(f"color:{S.MUTED};font-size:11px")
        table = self._new_panel_shift_table()
        if not self._fill_panel_shift_table(table, summ, res):
            summ.setText("No multi-panel fit on screen: run a calibration "
                         "with the Multi-panel detector ticked.")
        lay.addWidget(summ); lay.addWidget(table, 1)
        close = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Close)
        close.rejected.connect(dlg.reject); close.clicked.connect(dlg.reject)
        lay.addWidget(close)
        dlg.resize(680, 420)
        dlg.exec_()

    def _update_panel_id_overlay(self, *_):
        """Draw (or clear) the module boundaries and ids over the image and,
        once a multi-panel fit is on screen, each module's refined shift
        (straight arrow) and rotation (curved arrow).

        Drawn in the displayed (Transforms-applied) frame, the one the module
        grid and the fit use, and carried into the lab frame with the image
        like the ring overlay. Module (iy, iz) covers pixel columns
        y0..y0+sy and rows z0..z0+sz (ImageItem pixel i spans [i, i+1)).

        Shifts are a fraction of a pixel, so the glyphs are scaled up (the
        factor is printed beside the checkbox): the longest arrow spans ~36 %
        of a module, the largest rotation ~270°. An arrow points where the
        module's pixels move (the PanelShiftsFile convention, y + dY); a
        positive rotation turns from +Y toward +Z, so it follows the display
        origin like everything else drawn in pixel coordinates."""
        if not hasattr(self, "_panel_id_check") or not hasattr(self, "_panel_fix"):
            return                      # still building the UI
        import pyqtgraph as pg
        from midas_gui.calib import panel_module_rects
        iv = self._img_view._iv
        for it in self._panel_id_items:
            iv.removeItem(it)
        self._panel_id_items.clear()
        self._panel_id_note.setText("")
        self._panel_id_note.setToolTip("")
        if not self._panel_id_check.isChecked() or self._img_view._data is None:
            return
        rects = panel_module_rects(self._panel_layout_dict())
        try:
            dyz, dth, fit_fix, note = self._panel_fit_shifts()
        except Exception as e:          # an overlay must never take the tab down
            dyz = dth = fit_fix = None
            note = f"module shifts not drawn ({type(e).__name__})"
        fix = fit_fix if dyz is not None else self._panel_fix.value()
        tf = getattr(self._img_view, "_lab_tf", None)

        def add(item, z):
            item.setZValue(z)
            iv.addItem(item)
            self._panel_id_items.append(item)

        def add_data(item, z):          # positioned in pixel coordinates
            add(item, z)
            self._img_view.apply_lab_transform(item)

        def add_text(text, y, z, colour, size, bold=False, zv=22):
            # Dark translucent backing: readable on a saturated frame too.
            t = pg.TextItem(text, color=colour, anchor=(0.5, 0.5),
                            fill=pg.mkBrush(0, 0, 0, 120))
            f = QtGui.QFont(); f.setPointSize(size); f.setBold(bold)
            t.setFont(f)
            pt = QtCore.QPointF(y, z)
            t.setPos(tf.map(pt) if tf is not None else pt)
            add(t, zv)

        def polygon(pts, colour):
            poly = QtWidgets.QGraphicsPolygonItem(
                QtGui.QPolygonF([QtCore.QPointF(float(a), float(b)) for a, b in pts]))
            poly.setBrush(pg.mkBrush(colour))
            # Thin dark outline (cosmetic: 1 screen px at any zoom), so a pale
            # glyph still reads over saturated pixels.
            pen = pg.mkPen((0, 0, 0, 200), width=1)
            pen.setCosmetic(True)
            poly.setPen(pen)
            return poly

        # Boundaries: one polyline for the modules, a thicker one for the
        # fixed (reference) module.
        xs, ys, fx, fy = [], [], [], []
        for k, y0, z0, sy, sz in rects:
            bx = [y0, y0 + sy, y0 + sy, y0, y0, np.nan]
            by = [z0, z0, z0 + sz, z0 + sz, z0, np.nan]
            (fx if k == fix else xs).extend(bx)
            (fy if k == fix else ys).extend(by)
        for px, py, pen in ((xs, ys, pg.mkPen((0, 220, 255, 170), width=1)),
                            (fx, fy, pg.mkPen((255, 150, 0, 230), width=2))):
            if px:
                add_data(pg.PlotDataItem(np.asarray(px, float), np.asarray(py, float),
                                         pen=pen, connect="finite"), 20)

        glyphs = dyz is not None and len(dyz) == len(rects)
        # Ids: centred until there are glyphs to make room for, then in the
        # module's corner.
        for k, y0, z0, sy, sz in rects:
            colour = (255, 150, 0, 220) if k == fix else (255, 255, 255, 150)
            if glyphs:
                add_text(str(k), y0 + 0.09 * sy, z0 + 0.86 * sz, colour, 10, True)
            else:
                add_text(str(k), y0 + 0.5 * sy, z0 + 0.5 * sz, colour, 13, True)
        if not glyphs:
            self._panel_id_note.setText(note)
            return

        mag = np.hypot(dyz[:, 0], dyz[:, 1])
        m_max = float(mag.max()) if len(mag) else 0.0
        t_max = float(np.abs(dth).max()) if len(dth) else 0.0
        size = float(min(rects[0][3], rects[0][4]))
        s_shift = 0.36 * size / m_max if m_max > 0 else 0.0
        k_rot = 270.0 / t_max if t_max > 0 else 0.0
        for k, y0, z0, sy, sz in rects:
            cy, cz = y0 + 0.5 * sy, z0 + 0.5 * sz
            if k == fix:
                add_text("reference", cy, z0 + 0.14 * sz, (255, 150, 0, 220), 8)
                continue
            label = f"{mag[k]:.2f} px"
            if mag[k] > 0 and s_shift > 0:
                pts = shift_arrow_polygon(cy, cz, dyz[k, 0] * s_shift,
                                          dyz[k, 1] * s_shift, size)
                if pts is not None:
                    add_data(polygon(pts, _shift_colour(mag[k] / m_max)), 23)
            elif mag[k] == 0:
                label = "no fits"
            if t_max > 0:
                label += f"   {dth[k]:+.3f}°"
                arc = rotation_arc(cy, cz, 0.3 * size, dth[k] * k_rot)
                if arc is not None:
                    (ay, az), head = arc
                    add_data(pg.PlotDataItem(ay, az, pen=pg.mkPen(
                        (0, 0, 0, 170), width=4.5)), 23)       # outline
                    add_data(pg.PlotDataItem(ay, az, pen=pg.mkPen(
                        (210, 130, 255, 230), width=2.5)), 23)
                    add_data(polygon(head, (210, 130, 255, 230)), 23)
            add_text(label, cy, z0 + 0.14 * sz, (255, 255, 255, 210), 8)
        short = [f"shift ×{s_shift:.0f}"]
        bits = [f"shift ×{s_shift:.0f} (max {m_max:.2f} px)"]
        if t_max > 0:
            short.append(f"rotation ×{k_rot:.0f}")
            bits.append(f"rotation ×{k_rot:.0f} (max {t_max:.3f}°)")
        self._panel_id_note.setText(", ".join(short))
        self._panel_id_note.setToolTip(
            "Glyphs scaled up so they can be seen: " + "; ".join(bits)
            + ". Each module's label gives the actual values.")

    def _select_closest_panel_preset(self):
        """On ticking Multi-panel: keep a layout that already covers the image
        exactly (a preset or a hand-made Custom grid), otherwise select the
        known detector closest in size to it. The size note says when even
        the closest one does not fit."""
        from midas_gui.calib import closest_tiled_preset, panel_layout_extent
        shape = self._layout_image_shape()
        if shape is None:
            return
        nz, ny = shape
        if panel_layout_extent(self._panel_layout_dict()) == (ny, nz):
            return
        name, _exact = closest_tiled_preset(shape)
        if name and name != self._panel_preset.currentText():
            self._panel_preset.setCurrentText(name)     # applies via the signal
        elif name:
            self._apply_panel_preset(name)

    def _update_panel_size_note(self, *_):
        """Orange note under the detector selector when the module grid and
        the loaded (transformed) image differ in size; hidden otherwise."""
        note = getattr(self, "_panel_size_note", None)
        if note is None:
            return
        shape = self._layout_image_shape()
        if not self._panel_grp.isChecked() or shape is None:
            note.setVisible(False)
            return
        from midas_gui.calib import panel_layout_extent
        nz, ny = shape
        ey, ez = panel_layout_extent(self._panel_layout_dict())
        if (ey, ez) == (ny, nz):
            note.setVisible(False)
            return
        how = ("larger than the image — the run will refuse it"
               if ey > ny or ez > nz else "smaller than the image")
        if (ey, ez) == (nz, ny):
            hint = " It matches with Y and Z swapped: check the Transpose box."
        else:
            hint = (" Pick the matching detector, correct the numbers, or "
                    "check the image Transforms.")
        note.setText(f"\u26a0 Module grid spans {ey} \u00d7 {ez} px (Y \u00d7 Z) "
                     f"but the image is {ny} \u00d7 {nz} px: {how}.{hint}")
        note.setVisible(True)

    def _detect_tiled_detector(self):
        """Once per loaded file: if the frame is from a known tiled detector
        (size matches a module grid AND the gaps carry no signal), fill the
        Multi-panel layout and tick it. Not while a project is restoring, so
        a saved choice is never overridden."""
        if getattr(self, "_restoring_state", False) or self._image is None:
            return
        path = self._loader.data_path()
        if not path or path == getattr(self, "_tiled_detect_path", None):
            return
        self._tiled_detect_path = path
        from midas_gui.calib import detect_tiled_layout
        img = self._image
        codes = self._im_trans_codes()
        if codes:
            img = _apply_im_trans(img, codes)
        try:
            name = detect_tiled_layout(img)
        except Exception:
            name = None
        if not name:
            return
        self._panel_preset.setCurrentText(name)
        self._apply_panel_preset(name)
        if not self._panel_grp.isChecked():
            self._panel_grp.setChecked(True)
        self._log.append(
            f"Detected a {name} frame (module gaps empty): Multi-panel layout "
            f"set and the 'Multi-panel (tiled detector)' pipeline selected. "
            f"Untick 'Multi-panel detector' to calibrate it as one panel.")

    def _skip_blank_opening_frame(self):
        """Step off a blank opening frame, once, when a file is first loaded.

        A Pixirad arms one frame before it starts counting, so frame 1 of
        every ``.pixi.h5`` is all zeros and this tab would otherwise open on
        a correct, entirely black picture of nothing. Reported twice from
        1-ID as "the file does not load" even after the warning below was
        added -- naming the problem still left the user to fix it, and an
        empty canvas is a bad first impression of a file that is fine.

        Deliberately narrow:

        * **Once per file.** Keyed on the data path, so stepping back onto
          the blank frame on purpose is respected rather than undone --
          fighting the frame control would be worse than the blank canvas.
        * **Only forward one frame.** The dud is the first readout, not an
          arbitrary run of them; scanning for the first non-empty frame
          would read an unbounded part of a large stack on every load. If
          frame 2 is blank too, the warning stands and says so.
        * **Never while a stack projection is active**, where the displayed
          image is not a single frame and the Projection card's own controls
          are what matters.

        The move is announced in the note rather than done silently: a tab
        that quietly shows frame 2 while the stepper reads 2/10 is honest
        only if it says why it is not on 1.
        """
        if self._proj_active:
            return
        path = self._loader.data_path()
        if not path or path == self._blank_skip_path:
            return
        self._blank_skip_path = path
        if (self._image is None or np.any(self._image)
                or self._loader.n_frames() <= 1
                or self._loader.frame_index() != 0):
            return
        self._loader.set_frame(1)
        if self._image is not None and np.any(self._image):
            self._blank_note.setVisible(True)
            self._blank_note.setText(
                "Frame 1 was entirely zero — showing frame 2 instead. Some "
                "detectors (Pixirad) leave their first frame blank; step back "
                "if you need it.")

    # ── Mask overlay ─────────────────────────────────────────────

    def _on_show_mask_toggled(self, *_args):
        self._update_mask_overlay()

    def _update_mask_overlay(self):
        """Paint the excluded pixels over the calibration image.

        Mask sources stay in raw detector space, matching the array handed to
        the calibration backend.  The preview image, however, is displayed
        after the current MIDAS image transforms, so the overlay must apply
        those same transforms before it is painted.  Shape-check in raw space
        first: a mask built on another detector would otherwise either throw
        inside pyqtgraph or, worse, paint a plausible-looking overlay that
        lines up with nothing. Says so in the status label instead.
        """
        if not hasattr(self, "_show_mask_check"):     # still building the UI
            return
        mask = self._loader.composite_mask()
        if mask is None:
            self._mask_status.setText("")
            self._img_view.clear_overlay()
            return
        mask = np.asarray(mask) != 0
        n = int(mask.sum())
        shape = None if self._image is None else np.asarray(self._image).shape
        if shape is not None and mask.shape != shape:
            self._mask_status.setText(
                f"mask {mask.shape} ≠ image {shape}")
            self._mask_status.setStyleSheet("color:#e0a030;font-size:10px")
            self._img_view.clear_overlay()
            return
        self._mask_status.setStyleSheet(f"color:{S.MUTED};font-size:10px")
        self._mask_status.setText(
            f"{n:,} px ({100.0 * n / mask.size:.1f}%) excluded")
        if self._show_mask_check.isChecked():
            codes = tuple(self._im_trans_codes())
            display_mask = _apply_im_trans(mask, codes) if codes else mask
            self._img_view.set_mask_overlay(display_mask)
            self._img_view.set_overlay_visible(True)
        else:
            self._img_view.clear_overlay()

    def _mask_log_line(self) -> str:
        """One line for the run log saying what the mask excluded.

        The Mask card states the mask the *tab* holds; this states the mask
        the *run* actually got (cfg["mask"] = composite_mask()), which is the
        question a log is asked afterwards. Refinement already logs its
        equivalent — see workers.py's "[refine] mask: none".
        """
        mask = self._loader.composite_mask()
        if mask is None:
            tot = "" if self._image is None else f" (all {np.asarray(self._image).size:,} px included)"
            return f"Mask: none{tot}"
        mask = np.asarray(mask) != 0
        n = int(mask.sum())
        return (f"Mask: {n:,} / {mask.size:,} px excluded "
                f"({100.0 * n / mask.size:.1f}%)")

    def _reset_threshold_defaults(self):
        """Re-derive radial-threshold default points for a newly loaded
        image: a steep drop from an outlier-resistant near-BC brightness
        reference (``helpers.median_intensity_near_bc`` — not the raw max,
        which can be a single saturated/hot pixel) to 0 by a fraction of the
        detector's corner radius from the current seed BC (see
        ``helpers.default_radial_threshold_points``). The same reference
        also sets the curve editor's default Y-axis view ceiling.

        The seed BC is in the Transforms-applied (displayed) frame (see
        ``_calib_image``), so the reference image is transformed first —
        otherwise a transpose would swap ny/nz and a flip would sample the
        brightness reference from the wrong side of the frame."""
        codes = self._im_trans_codes()
        img_ref = _apply_im_trans(self._image, codes) if codes else self._image
        nz, ny = img_ref.shape[:2]
        bc_y, bc_z = self._seed_bcy.value(), self._seed_bcz.value()
        rmax = rmax_corner_px(bc_y, bc_z, ny, nz)
        y_ref = median_intensity_near_bc(img_ref, bc_y, bc_z, r_max=10.0)
        radii, values = default_radial_threshold_points(y_ref, rmax)
        self._thr_editor.set_domain(rmax)
        self._thr_editor.set_points(radii, values)
        self._thr_editor.set_y_view(y_ref)

    def _open_threshold_dialog(self):
        self._thr_dialog.show()
        self._thr_dialog.raise_()
        self._thr_dialog.activateWindow()

    def _on_fields_changed(self):
        """Dark/bright/background changed — refresh the calibration preview
        (no autorange, matching Data Viewer's _on_fields_changed). The raw
        ``self._image`` is untouched; only the displayed, corrected render
        changes (see ``_show_calib_image``)."""
        self._update_mask_overlay()
        if self._image is None:
            return
        self._show_calib_image(autorange=False)

    def _on_metadata_detected(self, detected: dict):
        """Best-effort pxY/wavelength_A auto-detected from the just-loaded
        file (see helpers.detect_geometry_from_path) — only the fields
        actually present are applied.

        Suppressed while ``set_state()`` is restoring: that path re-loads the
        saved file, which re-fires this signal *after* the saved fields have
        been applied, so the file header would silently overwrite the
        wavelength/pixel size the user explicitly saved. A file's
        ``instrument/HEM/Energy`` is a best-effort hint for a fresh
        interactive load, and is routinely stale (e.g. an AgBH frame taken at
        72 keV whose header still reads 51 keV); an explicitly restored
        workspace value always wins over it."""
        if getattr(self, "_restoring_state", False):
            return
        if "wavelength_A" in detected:
            self._wl.setValue(float(detected["wavelength_A"]))
        if "pxY" in detected:
            self._pxY.setValue(float(detected["pxY"]))

    # ── Threshold (calibration image only) ────────────────────────

    def _calib_image(self):
        """Image fed to the calibration pipeline: radially-thresholded copy if enabled.

        ``_seed_bcy``/``_seed_bcz`` are in the Transforms-applied (displayed)
        frame — Pick BC/Pick Ring read their coordinates straight off the
        displayed array (see ``widgets.PickableImageViewer.set_raw_frame``),
        same convention as every other BC-based overlay. ``self._image``
        itself stays raw (untransformed; see ``_show_calib_image``), so the
        threshold must be computed in the transformed frame — else its
        centre lands mirrored whenever a flip is active — then transformed
        back to raw orientation, since every caller of ``_calib_image()``
        (the preview and ``CalibrationWorker``) expects a raw-oriented array
        and applies ``im_trans`` itself."""
        if self._image is None:
            return None
        if self._thr_check.isChecked():
            radii, values = self._thr_editor.points()
            codes = self._im_trans_codes()
            if codes:
                img_t = _apply_im_trans(self._image, codes)
                img_t = apply_radial_threshold(
                    img_t, self._seed_bcy.value(), self._seed_bcz.value(), radii, values)
                return _apply_im_trans(img_t, tuple(reversed(codes)))
            return apply_radial_threshold(
                self._image, self._seed_bcy.value(), self._seed_bcz.value(), radii, values)
        return self._image

    # ── Projection ──────────────────────────────────────────────────

    def _source_image(self):
        """Base image for calibration: the stack projection if active, else
        the current raw frame.

        The projection is already dark/bright/background-corrected — each
        contributing frame is corrected before being folded into the
        reduction (see ``helpers.reduce_frames_batched``). The plain
        current-frame path stays raw (uncorrected, untransformed):
        ``CalibrationWorker``/``_run_integration`` apply bright/background
        and the same transform, and the backend subtracts dark internally.
        Mixing the two — pre-correcting a raw frame here, or re-correcting
        an already-corrected projection downstream — would double-apply
        corrections, so ``_run``/``_run_integration`` gate on
        ``_proj_active`` to pass ``None`` for dark/bright/background
        whenever the projection is the source."""
        if self._proj_active and self._proj_image is not None:
            return self._proj_image
        return self._loader.current_frame()

    def _sync_proj_controls(self):
        """Enable/disable the Projection card for the current source, and
        drop a stale projection on any new data / frame-navigation event."""
        n = self._loader.n_frames()
        self._proj_card.setEnabled(n > 1)
        if self._proj_active:
            self._on_project_clear()

    def _project(self):
        if self._loader.n_frames() <= 1:
            QtWidgets.QMessageBox.warning(self, "No stack", "Projection needs a stack."); return
        if self._proj_worker and self._proj_worker.isRunning():
            return
        method = next(m for m, b in self._proj_method.items() if b.isChecked())
        skip = self._proj_skip.value()
        nframes = self._proj_nframes.value()
        self._proj_note.setText("Projecting stack (corrections applied per frame)…")
        self._proj_btn.setEnabled(False)
        self._proj_worker = ProjectionWorker(
            self._loader.iter_raw_batches, self._loader.n_frames(), method, skip, nframes,
            dark=self._loader.dark(), bright=self._loader.bright(),
            background=self._loader.background(), bright_mode=self._loader.bright_mode(),
            parent=self)
        self._proj_worker.finished.connect(self._on_project_done)
        self._proj_worker.failed.connect(self._on_project_failed)
        self._proj_worker.start()

    def _on_project_done(self, img, info):
        self._proj_btn.setEnabled(True)
        self._proj_image = img
        self._proj_active = True
        self._proj_note.setText(info)
        self._image = self._source_image()
        if self._image is not None:
            self._reset_threshold_defaults()
            self._show_calib_image(autorange=True)

    def _on_project_failed(self, msg):
        self._proj_btn.setEnabled(True)
        self._proj_note.setText("Projection failed.")
        if self._agent_mode:
            self._last_proj_error = msg
            self._log.append(f"[calibrate] Projection failed:\n{msg}")
            return
        show_error(self, "Projection error", msg)

    def _on_project_clear(self):
        self._proj_active = False
        self._proj_image = None
        self._proj_note.setText("")
        self._image = self._source_image()
        if self._image is not None:
            self._show_calib_image(autorange=False)

    # ── Distortion coefficient selection ──────────────────────────

    def _edit_distortion_coeffs(self):
        dlg = DistortionRefineDialog(self._dist_coeffs, self)
        if dlg.exec_():
            self._dist_coeffs = dlg.selected()
            if self._dist_coeffs and not self._ref_dist.isChecked():
                self._ref_dist.setChecked(True)
            self._update_dist_label()

    def _update_dist_label(self):
        """How many coefficients the fit may move, on the button that picks
        them. The count used to be the checkbox's caption, but column 0 of
        the parameter table already names the row, and a caption that long
        in the Refine column set the minimum width of every other row."""
        n = len(self._dist_coeffs) if self._ref_dist.isChecked() else 0
        self._ref_dist.setText("")
        self._dist_btn.setText(f"{n}/15")
        self._dist_btn.setToolTip(
            f"Refining {n} of 15 distortion coefficients — click "
            "\"Distortion\" to choose which (η-fold presets available).")
        if hasattr(self, "_seed_dist_btn"):
            self._seed_dist_btn.setText(f"{n}/15")
        self._update_refine_summary()

    def _on_refine_flags_changed(self, *_args):
        self._update_refine_summary()
        self._on_dspacing_picks_changed()

    # ── Manual-fit parameter limits ───────────────────────────────

    def _limit_seed_values(self) -> dict:
        """Current seed geometry keyed by ``fit_geometry_from_ring_picks`` slot
        name, in *fit* units (Lsd in µm) — the centre each ± window is taken
        around."""
        return {"Lsd": self._seed_lsd.value() * 1000.0,
                "BC_y": self._seed_bcy.value(), "BC_z": self._seed_bcz.value(),
                "tx": self._seed_tx.value(), "ty": self._seed_ty.value(),
                "tz": self._seed_tz.value(), "wavelength_A": self._wl.value()}

    def _readout_geometry(self) -> tuple:
        """``(geom_dict, is_seed)`` for the pixel readout.

        Prefers the fitted result once there is one, so the bar agrees with
        the rings drawn over it; falls back to the live seed boxes, which is
        what makes the readout useful during picking — before any fit exists,
        which is when "what 2θ is this ring?" is actually being asked.
        """
        r = self._calib_result
        if r is not None:
            pxY = float(getattr(r, "pxY", 0.0) or self._pxY.value())
            return ({"Lsd": float(r.Lsd), "BC_y": float(r.BC_y),
                     "BC_z": float(r.BC_z), "pxY": pxY,
                     "pxZ": float(getattr(r, "pxZ", 0.0) or pxY),
                     "tx": float(getattr(r, "tx", 0.0) or 0.0),
                     "ty": float(getattr(r, "ty", 0.0) or 0.0),
                     "tz": float(getattr(r, "tz", 0.0) or 0.0),
                     "wavelength_A": float(getattr(r, "wavelength_A", 0.0)
                                           or self._wl.value())}, False)
        pxY = self._pxY.value()
        geom = dict(self._limit_seed_values())
        geom["pxY"] = pxY
        geom["pxZ"] = self._pxZ_spin.value() if self._pxZ_check.isChecked() else pxY
        return geom, True

    def _radial_readout(self, col, row) -> str:
        """2θ / Q / d / η under the cursor — see
        ``widgets.ImageViewer.set_radial_readout_fn``.

        Tagged ``(seed)`` while it comes from the seed boxes rather than a
        fit, so the number never quietly changes meaning the moment a
        calibration lands.
        """
        geom, is_seed = self._readout_geometry()
        text = pixel_readout_text(col, row, geom)
        return f"{text}  (seed)" if text and is_seed else text

    def _refresh_pixel_readout(self, *_):
        """Re-render the readout against the current geometry without the
        cursor having moved. See the connections in ``_build_ui``."""
        self._img_view._refresh_coord_bar()

    @property
    def _limits(self) -> dict:
        """``{slot: {"on", "value", "unit"}}`` read straight off the inline
        limit widgets — they are the single source of truth, so there is no
        separate copy to keep in sync (and project state persists them via
        ``_state_widgets`` like any other spin box)."""
        return {name: {"on": cb.isChecked(), "value": spin.value(),
                       "unit": combo.currentText()}
                for name, (cb, spin, combo) in self._limit_widgets.items()}

    #: Limit rows each calibrant kind actually has a bound for. The manual fit
    #: bounds every free parameter individually; ``CalibrationParams`` carries
    #: one window for both centre coordinates (``tolBC``), one for both refined
    #: tilts (``tolTilts``) and one for all fifteen distortion slots
    #: (``tolDistortion``), and never refines tx at all — so the surplus rows
    #: are hidden rather than left as controls that would do nothing.
    _LIMIT_ROWS_DSP  = ("Lsd", "BC_y", "BC_z", "tx", "ty", "tz", "wavelength_A")
    _LIMIT_ROWS_XTAL = ("Lsd", "BC_y", "ty", "wavelength_A", "distortion")
    #: Crystalline row -> the ``CalibrationParams`` window it drives.
    _XTAL_TOL_FIELD = {"Lsd": "tolLsd", "BC_y": "tolBC", "ty": "tolTilts",
                       "wavelength_A": "tolWavelength", "distortion": "tolDistortion"}
    #: Crystalline sub-labels. Only ``distortion`` needs one: every other
    #: crystalline row is named by the refine checkbox in column 0, and the
    #: manual fit's "BC_y"/"BC_z" would misname a window that covers both.
    #: Crystalline captions for the ± cell. Empty because the parameter
    #: table's column 0 names every row; a second copy inside the window
    #: cell only ate width.
    _XTAL_ROW_LABEL: dict = {}

    def _limit_rows_for_mode(self, is_dsp: bool) -> tuple:
        return self._LIMIT_ROWS_DSP if is_dsp else self._LIMIT_ROWS_XTAL

    def _sync_limits_mode(self, is_dsp: bool) -> None:
        """Shape the limits column for the calibrant kind.

        The two kinds differ in more than which rows exist. For the manual fit
        a row that is off means *unbounded*, so rows are opt-in. For the
        crystalline backend the windows are **always** applied — an untouched
        fit already runs at ±15 mm / ±20 px / ±3° — so "off" there would state
        something false. Crystalline rows are therefore always on, their enable
        checkbox is hidden, and they are seeded with the values actually in
        force so the card shows the real constraint rather than an invitation
        to add one.
        """
        if self._limits_mode_is_dsp == is_dsp:
            return
        if self._limits_mode_is_dsp is not None:      # remember the outgoing mode
            snap = self._limits
            if self._limits_mode_is_dsp:
                self._limit_state_dsp = snap
            else:
                self._limit_state_xtal = snap
        want = set(self._limit_rows_for_mode(is_dsp))
        for name in self._limit_row_cells:
            self._param_table.set_limit_row_visible(name, name in want)
        for name, (cb, _spin, _combo) in self._limit_widgets.items():
            # Crystalline: the window always applies, so the opt-in box is
            # meaningless — hide it outright and hold it checked so _limits()
            # reports the row as live. The row keeps its name either way: that
            # is the QLabel next to the box, not the box's own text.
            cb.setVisible(is_dsp and name in want)
            cb.setEnabled(is_dsp)
            lbl = self._limit_name_lbls[name]
            lbl.setText(self._limit_row_sub[name] if is_dsp
                        else self._XTAL_ROW_LABEL.get(name, ""))
            lbl.setVisible(name in want and bool(lbl.text()))
        # The crystalline tilt window is one value for ty and tz (tolTilts).
        # Said in the row's caption rather than by spanning the cell: a
        # parameter owns three lines here, so a span would reach across tz's
        # own value box and draw over it.
        self._param_table.covers_following_row("ty", not is_dsp)
        incoming = self._limit_state_dsp if is_dsp else self._limit_state_xtal
        if incoming is None:
            incoming = (self._dsp_default_limit_state() if is_dsp
                        else self._xtal_default_limit_state())
        self._apply_limit_state(incoming, force_on=not is_dsp, rows=want)
        # The manual d-spacing fit is one bounded LM solve: its window really
        # does bound the answer, so there is nothing to cap.
        self._hard_cap.setVisible(not is_dsp)
        self._limits_hdr.setText(
            "Limits — bound a refined parameter to ± a window around its seed "
            "value:" if is_dsp else
            "Limits — the MIDAS backend always applies a ± window, but "
            "re-centres it on each E-M iterate rather than on the seed, so a "
            "fit that rails can walk one window per iteration. These are the "
            "widths in force; edit to tighten or loosen them.")
        self._limits_mode_is_dsp = is_dsp
        self._update_limits_label()
        self._sync_seed_steps()

    def _dsp_default_limit_state(self) -> dict:
        """Manual-fit rows start off, at the ``PARAMETER_LIMIT_ROWS`` defaults —
        an untouched card must leave the fit unbounded. Spelled out rather than
        left to whatever the other mode happened to set, so arriving from a
        crystalline calibrant does not inherit its always-on rows."""
        return {r[0]: {"on": False, "value": r[3], "unit": r[2] or r[4]}
                for r in PARAMETER_LIMIT_ROWS}

    def _xtal_default_limit_state(self) -> dict:
        """Crystalline rows prefilled from the ``tol*`` defaults actually in
        force, read off the installed backend rather than hardcoded."""
        from midas_gui.calib import tol_defaults
        d = tol_defaults()
        # tolLsd is stored in µm; the row is entered in mm.
        vals = {"Lsd": d["tolLsd"] / 1000.0, "BC_y": d["tolBC"],
                "ty": d["tolTilts"], "wavelength_A": d["tolWavelength"],
                "distortion": d["tolDistortion"]}
        units = {"Lsd": "mm", "BC_y": "px", "ty": "°",
                 "wavelength_A": "Å", "distortion": ""}
        return {n: {"on": True, "value": v, "unit": units[n]}
                for n, v in vals.items()}

    def _apply_limit_state(self, state: dict, *, force_on: bool, rows) -> None:
        for name, (cb, spin, combo) in self._limit_widgets.items():
            row = (state or {}).get(name)
            if isinstance(row, dict):
                if row.get("value") is not None:
                    spin.setValue(float(row["value"]))
                idx = combo.findText(str(row.get("unit", "")))
                if idx >= 0:
                    combo.setCurrentIndex(idx)
                cb.setChecked(bool(row.get("on", False)))
            if force_on and name in rows:
                cb.setChecked(True)
            spin.setEnabled(cb.isChecked())
            combo.setEnabled(cb.isChecked())

    def _on_limits_changed(self, *_args):
        self._update_limits_label()
        self._sync_seed_steps()

    def _n_limits_set(self) -> int:
        rows = set(self._limit_rows_for_mode(bool(self._limits_mode_is_dsp)))
        return sum(1 for n, (cb, _s, _c) in self._limit_widgets.items()
                   if n in rows and cb.isChecked())

    #: Limit row -> the seed spin box its window is centred on. Used both to
    #: report the resulting range and to size that box's arrow step.
    _LIMIT_SEED_BOX = {"Lsd": "_seed_lsd", "BC_y": "_seed_bcy", "BC_z": "_seed_bcz",
                       "tx": "_seed_tx", "ty": "_seed_ty", "tz": "_seed_tz"}
    #: Crystalline rows that drive more than one seed box (merged windows).
    _XTAL_STEP_EXTRA = {"BC_y": ("_seed_bcz",), "ty": ("_seed_tz",)}
    #: Fraction of the *full* [lo, hi] span used as the arrow step, so a ±5 mm
    #: window steps 1 mm and a ±20 px window steps 4 px.
    _STEP_FRACTION_OF_RANGE = 0.10

    def _sync_seed_steps(self, *_args):
        """Size each seed box's arrow step from its own limit window.

        A window is a statement about how far the value can sensibly move, so
        it is a better step than a fixed constant: tightening Lsd to ±2 mm
        should also stop the arrow jumping 1 mm at a time. Rows without a live
        window fall back to the configured DEFAULT_STEP_* constants.
        """
        is_dsp = bool(self._limits_mode_is_dsp)
        rows = set(self._limit_rows_for_mode(is_dsp))
        fallback = {"_seed_lsd": DEFAULT_STEP_LSD_MM,
                    "_seed_bcy": DEFAULT_STEP_BC, "_seed_bcz": DEFAULT_STEP_BC,
                    "_seed_tx": DEFAULT_STEP_TILT, "_seed_ty": DEFAULT_STEP_TILT,
                    "_seed_tz": DEFAULT_STEP_TILT}
        steps = dict(fallback)
        seed = self._limit_seed_values()
        for name, attr in self._LIMIT_SEED_BOX.items():
            if name not in rows or name not in seed:
                continue
            cb, spin, combo = self._limit_widgets[name]
            if not cb.isChecked():
                continue
            try:
                lo, hi = limit_window(name, seed[name], spin.value(),
                                      combo.currentText())
            except KeyError:
                continue
            span = abs(hi - lo) * (1e-3 if name == "Lsd" else 1.0)   # µm → mm
            step = span * self._STEP_FRACTION_OF_RANGE
            if step <= 0:
                continue
            for target in (attr,) + (self._XTAL_STEP_EXTRA.get(name, ())
                                     if not is_dsp else ()):
                steps[target] = step
        for attr, step in steps.items():
            box = getattr(self, attr, None)
            if box is not None:
                box.setStepType(QtWidgets.QAbstractSpinBox.DefaultStepType)
                box.setSingleStep(step)

    #: Crystalline window -> (label, display scale from fit units, unit, fmt).
    _XTAL_NOTE_ROWS = (("tolLsd", "Lsd", 1e-3, "mm", ".4g"),
                       ("tolBC", "BC", 1.0, "px", ".4g"),
                       ("tolTilts", "tilts", 1.0, "°", ".4g"),
                       ("tolWavelength", "λ", 1.0, "Å", ".3g"),
                       ("tolDistortion", "distortion", 1.0, "", ".3g"))

    #: Prefixes of the crystalline note, by hard-cap state. Split out because
    #: the run log strips them to re-use the window list on its own "Limits:"
    #: line.
    _XTAL_NOTE_PREFIX = "Always applied, re-centred every E-M iteration: "
    _XTAL_CAP_PREFIX = "Hard cap on the whole run: "
    #: Used where the selected pipeline never receives the windows, so
    #: "always applied" would be flatly false.
    _XTAL_UNUSED_PREFIX = "Set, but not used by this pipeline: "

    @property
    def _xtal_note_prefixes(self):
        return (self._XTAL_CAP_PREFIX, self._XTAL_UNUSED_PREFIX,
                self._XTAL_NOTE_PREFIX)

    def _update_limits_label(self, *_args):
        if self._limits_mode_is_dsp is False:
            # The crystalline windows are always applied, so the manual fit's
            # "unbounded"/"needs a manual seed" wording would both be wrong.
            #
            # They are NOT a bound on the answer. midas_calibrate_v2
            # pipelines/single.py re-centres each window on that iteration's
            # result before the next LM call ("Bounds move with the value"),
            # so a fit that rails at the window walks one full width per
            # E-M iteration. Measured at the beamline on CeO2: Lsd ±2 mm with
            # 4 iterations converged 8.000 mm below the seed, to the µm.
            # The note said "centred on the seed", which is why that read as
            # the limits being ignored.
            from midas_gui.calib import tol_defaults
            tols = self._crystalline_tols() or {}
            eff = {**tol_defaults(), **tols}
            # _build_ui calls this before the Advanced group exists.
            rounds = (self._recentre_rounds()
                      if getattr(self, "_n_iter", None) is not None else 4)
            div = self._cap_divisor()
            capped = div > 1
            # Under a cap the backend was handed tol/div, so multiply back to
            # quote the number the user typed -- the bound on the answer.
            shown = {f: v * div for f, v in eff.items()}
            bits = [f"{lbl} ±{shown[f] * sc:{fmt}}{(' ' + u) if u else ''}"
                    for f, lbl, sc, u, fmt in self._XTAL_NOTE_ROWS if f in shown]
            lsd = eff.get("tolLsd")
            if rounds == 0:
                # The pipeline never sees these at all -- saying anything
                # about an envelope would be inventing one.
                drift = "  — it " + self._recentre_note() + "."
            elif capped and lsd:
                drift = (f"  — the backend is handed 1/{div} of each, so "
                         f"this pipeline's {div} re-centring rounds cannot "
                         f"carry the answer past the cap "
                         f"(Lsd ±{lsd * 1e-3:.4g} mm per round).")
            elif self._hard_cap.isChecked() and not capped:
                drift = ("  — the cap cannot be honoured here: this "
                         "pipeline " + self._recentre_note() + ".")
            elif rounds and rounds > 1 and lsd:
                drift = (f"  — the window moves with the fit, so over this "
                         f"pipeline's {rounds} rounds the answer can drift "
                         f"{rounds}× this from the seed (Lsd ±"
                         f"{lsd * 1e-3 * rounds:.4g} mm); tick the cap below "
                         f"to bound the run instead.")
            else:
                drift = ""
            tail = ("" if tols else
                    "  — backend defaults; edit any to tighten or loosen")
            prefix = (self._XTAL_UNUSED_PREFIX if rounds == 0 else
                      self._XTAL_CAP_PREFIX if capped else
                      self._XTAL_NOTE_PREFIX)
            self._limits_note.setText(prefix + "   ".join(bits) + tail + drift)
            if self._pipeline.currentData() == "frozen_point_one_shot":
                self._limits_note.setText(
                    "One-shot stage only (around the Frozen-point result): "
                    + "   ".join(bits)
                    + ". Frozen-point uses backend search windows; the hard cap "
                    "cannot bound the combined run.")
            return
        bounds, skipped = self._limit_bounds()
        if not bounds and not skipped:
            self._limits_note.setText("No limits set — the fit is unbounded.")
            return
        bits = [f"{n} ∈ [{lo * (1e-3 if n == 'Lsd' else 1):.5g}, "
                f"{hi * (1e-3 if n == 'Lsd' else 1):.5g}]"
                for n, (lo, hi) in sorted((bounds or {}).items())]
        if skipped:
            bits.append(f"{', '.join(sorted(skipped))} ignored (needs 'Use manual seed')")
        self._limits_note.setText("   ".join(bits))

    #: tol* field -> the result attributes it bounds, the seed slot each is
    #: centred on, and the refine flag that had to be on for the value to move
    #: at all. One window covers both centre coordinates and both tilts.
    _XTAL_AT_LIMIT = {"tolLsd": (("Lsd", "Lsd", "Lsd"),),
                      "tolBC": (("BC_y", "BC_y", "BC"), ("BC_z", "BC_z", "BC")),
                      "tolTilts": (("ty", "ty", "ty"), ("tz", "tz", "tz")),
                      "tolWavelength": (("wavelength_A", "wavelength_A",
                                         "Wavelength"),)}

    def _at_limit_explanation(self) -> str:
        """Why an at-limit parameter is the limit's answer, not the data's.

        Reads differently under a hard cap, where railing on an individual
        iteration is expected and only the cap itself is a verdict.
        """
        if (self._last_limit_ctx or {}).get("cap_n", 1) > 1:
            return (" reached the hard cap — the data wanted to go further "
                    "than the geometry allows, so that value is the cap, not "
                    "a measurement.")
        return (" ended at least one full ± window away from the seed — the "
                "fit was railing against its limit, so that value was set by "
                "the limit, not measured from the data. The window is "
                "re-centred every E-M iteration, so railing lets it walk one "
                "window per iteration and the distance from the seed can be "
                "several windows; tick the hard cap to bound the run instead.")

    def _capture_limit_ctx(self, tols):
        """Freeze what this run's ± windows are taken around.

        Separate from :meth:`_crystalline_at_limit` so the ordering it exists
        to defend is testable without driving a whole calibration.
        """
        # ``cap_n`` scales the at-limit threshold. Uncapped, one window away
        # from the seed means the fit railed at least once, which is the
        # signal worth raising. Capped, the backend was handed tol/n on
        # purpose and railing a round or two is how the fit crosses the
        # allowed span -- only reaching n windows, i.e. the cap itself, says
        # the answer was set by the limit.
        self._last_limit_ctx = {
            "centre": self._limit_seed_values(),
            "tols": tols,
            "seeded": self._manual_seed_check.isChecked(),
            "cap_n": self._cap_divisor()}

    def _crystalline_at_limit(self, result) -> set:
        """Which crystalline parameters came back sitting on their window.

        A bounded fit that stops at its bound is reporting the bound, not a
        measurement — the same thing ``at_limit`` says for the manual fit, and
        the reason the windows being visible is not on its own enough.

        Only decidable when the window's centre is known, i.e. with "Use manual
        seed" on. An auto-seeded run is centred on a seed the GUI never sees,
        so this reports nothing rather than guessing.
        """
        if self._limits_mode_is_dsp is not False:
            return set()
        # Prefer the run's own snapshot over the live card, which _on_done may
        # already have overwritten with this very result. Falling back to the
        # widgets keeps the check usable before any run has happened.
        ctx = self._last_limit_ctx or {}
        if not ctx.get("seeded", self._manual_seed_check.isChecked()):
            return set()
        from midas_gui.calib import tol_defaults
        tols = ctx["tols"] if "tols" in ctx else self._crystalline_tols()
        eff = {**tol_defaults(), **(tols or {})}
        seed = ctx.get("centre") or self._limit_seed_values()
        refine = self._last_refine_flags or self._refine_flags()
        out = set()
        for field, pairs in self._XTAL_AT_LIMIT.items():
            tol = eff.get(field)
            if not tol or not math.isfinite(tol):
                continue
            for attr, slot, flag in pairs:
                # A parameter that was held fixed never moved, so it cannot
                # have been stopped by its window — saying otherwise would be
                # noise on exactly the rows the user already knows are pinned.
                if not refine.get(flag, True):
                    continue
                centre, got = seed.get(slot), getattr(result, attr, None)
                if centre is None or got is None:
                    continue
                # Lsd is seeded in µm here and returned in µm, so no scaling.
                span = tol * ctx.get("cap_n", 1)
                if abs(float(got) - float(centre)) >= span * (1.0 - 1e-6):
                    out.add(slot)
        return out

    def _recentre_note(self) -> str:
        """Why this pipeline's round count is 0 or unknown, as a clause."""
        from midas_gui.calib import _RECENTRE_ROUNDS_NOTE
        return _RECENTRE_ROUNDS_NOTE.get(
            self._pipeline.currentData(), "does not report its round count")

    def _recentre_rounds(self):
        """How many times the selected pipeline re-centres its ± windows.

        ``0`` = the windows are not applied at all, ``None`` = the count is
        not knowable before the run; in both cases a hard cap cannot be
        promised. Delegated to :func:`calib.limit_recentre_rounds` because
        only ``one_shot`` uses the GUI's own "E-M iters" box -- Four-stage
        and Bayesian ignore it and run counts fixed in the backend's
        signatures.
        """
        from midas_gui.calib import limit_recentre_rounds
        return limit_recentre_rounds(self._pipeline.currentData(),
                                      self._n_iter.value())

    def _cap_divisor(self) -> int:
        """The divisor the hard cap applies, or 1 when it cannot be honoured."""
        if not self._hard_cap.isChecked():
            return 1
        rounds = self._recentre_rounds()
        return rounds if rounds and rounds > 1 else 1

    def _crystalline_tols(self) -> Optional[dict]:
        """The ``tol*`` overrides for a crystalline run, or ``None`` when every
        row still sits at the backend default (which keeps ``run_pipeline`` on
        the plain ``calibrate()`` path — see ``calib.tols_are_default``)."""
        from midas_gui.calib import tols_are_default
        if self._limits_mode_is_dsp:
            return None
        seed = self._limit_seed_values()
        out = {}
        for name in self._LIMIT_ROWS_XTAL:
            cb, spin, combo = self._limit_widgets[name]
            if not cb.isChecked():
                continue
            field = self._XTAL_TOL_FIELD[name]
            if name == "distortion":
                # Seeds at 0 and has no seed box, so the entered value is the
                # window itself rather than something to centre on a value.
                out[field] = float(spin.value())
                continue
            centre = seed.get(name, 0.0)
            lo, hi = limit_window(name, centre, spin.value(), combo.currentText())
            out[field] = abs(hi - lo) / 2.0
        n = self._cap_divisor()
        if out and n > 1:
            # Each round re-centres the window on that round's result, so the
            # run's total excursion from the seed is at most `n` windows.
            # Handing the backend tol/n makes the number on the card a bound
            # on the ANSWER, which is what a mechanically constrained geometry
            # needs: four Hydra panels share one frame, so a panel's Lsd
            # cannot wander, and "±5 mm" has to mean 5 mm total.
            #
            # `n` is the PIPELINE's round count, not the "E-M iters" box.
            # Dividing by the box was wrong for Four-stage, which ignores it
            # and runs n_iter_stage1 + n_iter_stage2 = 5: a ±5 mm cap at 4
            # iters handed over 1.25 mm and still permitted 6.25 mm.
            out = {k: v / n for k, v in out.items()}
        return None if tols_are_default(out) else out

    #: Limit rows whose ± window is centred on a manual-seed field. Without
    #: "Use manual seed" the fit auto-seeds Lsd/BC from the picks themselves
    #: and starts the tilts at 0, so those spin boxes are not the centre the
    #: window would be taken around — only the wavelength is always live.
    _SEED_DEPENDENT_LIMITS = ("Lsd", "BC_y", "BC_z", "tx", "ty", "tz")

    def _limit_bounds(self):
        """``(bounds, skipped)`` — the enabled limit rows as the ``bounds``
        dict :func:`~midas_gui.helpers.fit_geometry_from_ring_picks` expects,
        plus the names of any dropped because their window has no defined
        centre. ``bounds`` is ``None`` when nothing is bounded, which keeps
        the fit on the unbounded Levenberg-Marquardt path it has always
        used.

        Crystalline calibrants never reach the manual fit, and their rows are
        always on and coarser (see :meth:`_crystalline_tols`), so this reports
        nothing for them rather than handing those windows to a solver that
        will not run."""
        if self._limits_mode_is_dsp is False:
            return None, []
        seed = self._limit_seed_values()
        out, skipped = {}, []
        rows = set(self._limit_rows_for_mode(True))
        for name, row in (self._limits or {}).items():
            if name not in rows:
                continue
            if not (isinstance(row, dict) and row.get("on")) or name not in seed:
                continue
            en = self._seed_enable_for_slot(name)
            if en is not None and not en.isChecked() and name in self._SEED_DEPENDENT_LIMITS:
                skipped.append(name)
                continue
            try:
                out[name] = limit_window(name, seed[name], float(row.get("value", 0.0)),
                                         str(row.get("unit", "")))
            except KeyError:
                continue                      # unknown slot in a stale project file
        return (out or None), skipped

    def _seed_enable_for_slot(self, name: str):
        """The granular "include in seed" checkbox governing limit-row
        ``name`` (``Lsd``/``BC_y``/``BC_z``/``tx``/``ty``/``tz``), or ``None``
        for a slot with no seed concept (``wavelength_A``)."""
        return {
            "Lsd": self._seed_en_lsd, "BC_y": self._seed_en_bc, "BC_z": self._seed_en_bc,
            "tx": self._seed_en_tx, "ty": self._seed_en_ty, "tz": self._seed_en_tz,
        }.get(name)

    # ── Per-parameter manual seed: enable flags, dialog, sparse dict ──

    def _couple_bc_lsd(self):
        """Beam centre and Lsd are one seed choice: BC without Lsd (or the
        reverse) is a known-bad, near-degenerate combination. Whichever tick
        the user just flipped drags the other with it; with no sender (a
        signal-blocked restore, a programmatic call) any mismatch resolves to
        both ON so a half-seeded geometry can never survive."""
        if getattr(self, "_coupling_bc_lsd", False):
            return
        bc, lsd = self._seed_en_bc, self._seed_en_lsd
        if bc.isChecked() == lsd.isChecked():
            return
        src = self.sender()
        if src is bc:
            want, dst = bc.isChecked(), lsd
        elif src is lsd:
            want, dst = lsd.isChecked(), bc
        else:
            want, dst = True, (lsd if bc.isChecked() else bc)
        self._coupling_bc_lsd = True
        try:
            dst.setChecked(want)
        finally:
            self._coupling_bc_lsd = False

    def _on_seed_enable_changed(self, *_args):
        """A granular enable flag changed — resync the derived master
        tri-state (used for legacy project state + Hydra's cross-panel sync)
        and the visible summary, without re-firing ``_on_seed_master_toggled``."""
        self._couple_bc_lsd()
        self._syncing_seed_master = True
        try:
            n_on = sum(cb.isChecked() for cb in self._seed_enables)
            if n_on == 0:
                self._manual_seed_check.setCheckState(QtCore.Qt.Unchecked)
            elif n_on == len(self._seed_enables):
                self._manual_seed_check.setCheckState(QtCore.Qt.Checked)
            else:
                self._manual_seed_check.setCheckState(QtCore.Qt.PartiallyChecked)
        finally:
            self._syncing_seed_master = False
        self._sync_seed_enabled()
        self._update_seed_summary()
        self._update_seed_bc_lsd_warning()

    def _sync_seed_enabled(self):
        """A seed value box is editable exactly when its tick is on.

        Derived from each checkbox's CURRENT state every time, so it is right
        whether the tick was clicked, set programmatically, or restored from
        a project with signals blocked."""
        for cb, widgets in self._seed_gated:
            on = cb.isChecked()
            for w in widgets:
                w.setEnabled(on)

    def _update_seed_bc_lsd_warning(self):
        bad = self._seed_en_bc.isChecked() and not self._seed_en_lsd.isChecked()
        self._seed_bc_lsd_warn.setVisible(bad)
        if bad:
            self._seed_bc_lsd_warn.setText(
                "WARNING: BC guess is provided, but Lsd guess is missing. It is "
                "recommended to either provide a good guess for both BC and Lsd, "
                "or skip the guess entirely and let MIDAS run it's own auto-seed "
                "program.")

    def _on_seed_master_toggled(self, *_args):
        """``_manual_seed_check`` set programmatically or by a test/legacy
        project restore — bulk on/off over every granular flag. Ignored while
        ``_on_seed_enable_changed`` is itself updating the master's tri-state,
        so the two don't bounce off each other."""
        if self._syncing_seed_master:
            return
        want = self._manual_seed_check.isChecked()   # PartiallyChecked reads as True
        for cb in self._seed_enables:
            cb.setChecked(want)

    #: Seed slot -> how its current value reads in the summary line. Same
    #: units as the spin boxes in ManualSeedDialog (Lsd in mm, not the µm the
    #: fit uses), so the two always agree on screen.
    @staticmethod
    def _seed_num(v: float, dec: int) -> str:
        """``v`` at the spin box's own precision, trailing zeros trimmed — a
        BC entered to three decimals must not read back rounded to one, but
        a round 1382.4 mm should not pad out to 1382.400 either."""
        return f"{v:.{dec}f}".rstrip("0").rstrip(".") or "0"

    def _seed_value_text(self, name: str) -> str:
        if name == "BC":
            return (f"{self._seed_num(self._seed_bcy.value(), 3)}, "
                    f"{self._seed_num(self._seed_bcz.value(), 3)} px")
        if name == "Lsd":
            return f"{self._seed_num(self._seed_lsd.value(), 3)} mm"
        if name == "Distortion":
            return f"{len(self._seed_dist)} coeff"
        spin = {"tx": self._seed_tx, "ty": self._seed_ty, "tz": self._seed_tz}[name]
        return f"{self._seed_num(spin.value(), 2)}°"

    _SEED_SLOTS = ("BC", "Lsd", "tx", "ty", "tz", "Distortion")

    def _update_seed_summary(self, *_args):
        """Name *and* value every seeded parameter.

        The seed spin boxes live inside ManualSeedDialog, which is non-modal
        and normally closed, so these numbers were invisible from the tab —
        yet they are the starting point of the fit and the centre every ±
        window in the Refine card is taken around ("± a window around its
        seed value" with no value anywhere on screen). Unseeded parameters
        are listed as auto rather than dropped, so a glance says what the fit
        actually starts from rather than only what was overridden.
        """
        on, off = [], []
        for cb, name in zip(self._seed_enables, self._SEED_SLOTS):
            (on if cb.isChecked() else off).append(name)
        if not on:
            self._seed_summary_lbl.setText(
                "Fully automatic (no manual seed) — BC/Lsd auto-seeded from the "
                "image, tilts start at 0°")
            return
        txt = "Seeding: " + " · ".join(f"{n} {self._seed_value_text(n)}" for n in on)
        if off:
            txt += f"   (auto: {', '.join(off)})"
        self._seed_summary_lbl.setText(txt)

    def _enable_seed(self, **flags):
        """Tick specific granular seed-enable flags by slot name, e.g.
        ``self._enable_seed(BC=True)``. Never unticks — callers that populate
        a subset of fields (Pick BC, a partial geometry dict) should not
        silently disable a parameter the user already enabled."""
        by_name = dict(zip(("BC", "Lsd", "tx", "ty", "tz", "Distortion"), self._seed_enables))
        for name, on in flags.items():
            if on:
                by_name[name].setChecked(True)

    def _manual_seed_kwargs(self) -> dict:
        """Sparse seed dict for ``calib.run_pipeline``'s ``manual_seed`` cfg
        key: only the parameters actually ticked "include in seed" are
        present. BC_y/BC_z always travel together (see
        ``calib._resolve_seed``). Distortion is seeded independently of
        BC/Lsd/tilts — ticking only "Distortion" seeds a known detector
        distortion while BC/Lsd/tilts stay on the auto-seeder, and vice
        versa — from whichever coefficients are in ``self._seed_dist``
        (typed in via ``_edit_seed_distortion``, or carried forward from a
        prior result by "Feed result back to seed")."""
        manual: dict = {}
        if self._seed_en_bc.isChecked():
            manual["BC_y"] = self._seed_bcy.value()
            manual["BC_z"] = self._seed_bcz.value()
        if self._seed_en_lsd.isChecked():
            manual["Lsd"] = self._seed_lsd.value() * 1000.0   # mm display → µm
        for en, key, w in ((self._seed_en_tx, "tx", self._seed_tx),
                           (self._seed_en_ty, "ty", self._seed_ty),
                           (self._seed_en_tz, "tz", self._seed_tz)):
            if en.isChecked():
                manual[key] = w.value()
        if self._seed_en_dist.isChecked() and self._seed_dist:
            manual["distortion"] = dict(self._seed_dist)
        return manual

    def _sync_rings_btn(self) -> None:
        """Caption/tooltip/enabled state of the "Rings…" button."""
        n = len(self._rings_excluded)
        dsp = is_dspacing_calibrant(self._cal.currentText())
        self._rings_btn.setEnabled(not dsp)
        self._rings_btn.setText(f"Rings ({n} off)…" if n else "Rings…")
        if dsp:
            self._rings_btn.setToolTip(
                "Not available for d-spacing calibrants — their rings are "
                "picked by hand ('Pick d-spacing pts').")
        elif n:
            self._rings_btn.setToolTip(
                "Excluded from the fit: ring " +
                ", ".join(str(r) for r in self._rings_excluded) + ".")
        else:
            self._rings_btn.setToolTip(
                "Choose which of the calibrant's rings the calibration uses. "
                "All rings are used by default.")

    def _reset_rings_for_calibrant(self, _text: str = "") -> None:
        self._rings_excluded = []
        self._sync_rings_btn()

    def _edit_rings(self) -> None:
        name = self._cal.currentText()
        if is_dspacing_calibrant(name):
            return
        from midas_gui.calib import calibrant_ring_rows
        img = self._image
        NZ, NY = img.shape[:2] if img is not None else (2048, 2048)
        lsd_um = self._seed_lsd.value() * 1000.0
        try:
            rows = calibrant_ring_rows(
                name, wavelength=self._wl.value(), pxY=self._pxY.value(),
                pxZ=self._pxZ_spin.value() if self._pxZ_check.isChecked() else None,
                NY=int(NY), NZ=int(NZ), lsd_um=lsd_um,
                bc_y=self._seed_bcy.value(), bc_z=self._seed_bcz.value())
        except Exception as e:
            show_error(self, "Could not build the ring list",
                       f"{type(e).__name__}: {e}", log=self._log)
            return
        note = (f"Rings that reach the detector at λ = {self._wl.value():.5g} Å, "
                f"Lsd = {self._seed_lsd.value():.1f} mm"
                + ("" if img is not None else " (no image loaded — assuming 2048×2048)")
                + ". Ring # is the backend's label, so it can skip numbers.")
        dlg = RingSelectDialog(rows, self._rings_excluded, calibrant=name,
                               note=note, parent=self)
        if dlg.exec_():
            self._rings_excluded = dlg.excluded()
            self._sync_rings_btn()

    def _edit_seed_distortion(self):
        dlg = DistortionSeedDialog(self._seed_dist, self)
        if dlg.exec_():
            self._seed_dist = dlg.values()
            if self._seed_dist and not self._seed_en_dist.isChecked():
                self._seed_en_dist.setChecked(True)
            self._update_seed_dist_label()

    def _update_seed_dist_label(self):
        """How many coefficients carry a starting value, on the button that
        edits them — the seed counterpart of _update_dist_label."""
        self._seed_en_dist.setText("")
        n = (len(self._dist_coeffs)
             if getattr(self, "_ref_dist", None) is not None
             and self._ref_dist.isChecked() else 0)
        self._seed_dist_btn.setText(f"{n}/15")
        ns = len(self._seed_dist)
        self._seed_dist_btn.setToolTip(
            f"{n} of 15 distortion coefficients selected for refinement "
            f"(\"Distortion\" button); {ns} carry a starting value. "
            "Click to view/edit the starting values and choose which seed the fit.")
        # _seed_dist has no widget of its own, so this is the one place its
        # size changes — and the summary line quotes that count.
        self._update_seed_summary()

    # ── Seed feedback from a result ───────────────────────────────

    def _seed_from_result(self, result):
        """Copy optimized geometry from a result into the seed fields — but
        only the parameters this fit actually refined. An unrefined
        parameter's value in ``result`` is just whatever was fed in as a
        fixed constant, not new information from this fit; promoting it
        would silently turn "held fixed this one time" into "locked seed
        for every future run" with no visible sign it happened (see
        DECISIONS: the connoly_oct26 Hydra calibration that locked tx at a
        different nonsense value per panel this way)."""
        refine = self._last_refine_flags or {}
        promoted = []
        if refine.get("BC"):
            self._enable_seed(BC=True)
            self._seed_bcy.setValue(float(result.BC_y))
            self._seed_bcz.setValue(float(result.BC_z))
            promoted.append(f"BC=({result.BC_y:.1f}, {result.BC_z:.1f}) px")
        if refine.get("Lsd"):
            self._enable_seed(Lsd=True)
            self._seed_lsd.setValue(float(result.Lsd) / 1000.0)   # µm → mm
            promoted.append(f"Lsd={float(result.Lsd) / 1000:.3f} mm")
        for key, spin in (("tx", self._seed_tx), ("ty", self._seed_ty), ("tz", self._seed_tz)):
            if refine.get(key):
                self._enable_seed(**{key: True})
                spin.setValue(float(getattr(result, key, 0.0) or 0.0))
                promoted.append(f"{key}={float(getattr(result, key, 0.0) or 0.0):.2f}°")
        if refine.get("Wavelength") and getattr(result, "wavelength_A", None):
            self._wl.setValue(float(result.wavelength_A))
            promoted.append(f"λ={float(result.wavelength_A):.5f} Å")
        if refine.get("Distortion"):
            self._seed_dist = dict(getattr(result, "distortion", {}) or {})
            if self._seed_dist:
                self._enable_seed(Distortion=True)
                promoted.append("Distortion")
        self._update_seed_dist_label()
        if promoted:
            self._seed_note.setText("Seed updated from the last fit: " + ", ".join(promoted) + ".")
        else:
            self._seed_note.setText(
                "Last fit refined no seedable parameters — seed left unchanged.")

    def _im_trans_codes(self) -> list:
        """Ordered MIDAS ImTransOpt codes from the Transforms checkboxes."""
        return im_trans_codes_from_checkboxes(self._flip_y, self._flip_z, self._transp)

    def _on_im_trans_changed(self, *_):
        """Transform checkbox toggled — refresh the preview to match. Beam-center
        and ring-fit picks are read straight off the displayed array, so once it's
        transformed here, picks land in transformed-pixel space automatically."""
        if self._image is not None:
            self._show_calib_image(autorange=False)
        self._update_panel_size_note()
        # The composite mask deliberately remains in raw detector space for
        # the backend.  Its display copy therefore has to be rebuilt whenever
        # the preview's transform changes, including while the overlay is on.
        self._update_mask_overlay()

    def _show_calib_image(self, autorange: bool = False):
        """Render the preview: dark/bright/background-corrected and Transforms-
        applied for display only (``self._image``/``_calib_image()`` stay raw
        when sourced from the current frame — see ``_source_image``).
        ``CalibrationWorker`` applies the same transform to the array
        actually fed to the calibration pipeline. When a projection is
        active, ``_calib_image()`` is already fully corrected, so it is NOT
        passed through ``self._loader.corrected()`` again."""
        if self._image is not None:
            base = self._calib_image()
            img = base if self._proj_active else self._loader.corrected(base)
            self._img_view.set_raw_frame(img, self._im_trans_codes(),
                                          autorange=autorange, reset_levels=autorange)
        self._update_blank_frame_note()
        self._redraw_lab_axes_if_on()
        self._update_panel_id_overlay()

    def _update_blank_frame_note(self):
        """Say so when the frame on screen is entirely empty.

        A Pixirad arms one frame before it starts counting, so frame 1 of
        every ``.pixi.h5`` is all zeros. Calibrate opens on that frame and
        renders a correct, black picture of nothing, which reads as "this
        file will not load" — reported from 1-ID, where the same file looked
        fine in the Data Viewer only because its projection was set to skip
        one frame. The file is intact; it is the first frame that is not.

        Pointed at the control that fixes it rather than just naming the
        problem, since the frame slider and the frame-mean card are at
        opposite ends of the tab.
        """
        lbl = getattr(self, "_blank_note", None)
        if lbl is None:
            return
        img = self._image
        blank = img is not None and img.size and not np.any(img)
        lbl.setVisible(bool(blank))
        if not blank:
            lbl.setText("")      # no stale message behind a hidden label
            return
        n = self._loader.n_frames()
        if getattr(self, "_proj_active", False):
            lbl.setText(
                "This projection is entirely zero — every frame in the "
                "projected range is empty. Try Skip frames=1.")
        elif n > 1:
            lbl.setText(
                f"Frame {self._loader.frame_index() + 1} of {n} is entirely "
                f"zero — nothing to calibrate against. Some detectors "
                f"(Pixirad) leave their first frame blank: step the frame "
                f"slider on, or Project stack with Skip frames=1.")
        else:
            lbl.setText("This frame is entirely zero — nothing to calibrate "
                        "against.")

    # ── Lab-frame axes overlay ───────────────────────────────────────
    # Same overlay as the Data Viewer tab (see tab_view.py / widgets.py
    # build_lab_frame_axes_items) — anchored here at the current seed BC
    # (rather than a "geometry card") since that's what's always present
    # and kept up to date (Pick BC, Load calibration file, the post-run
    # feedback loop, and typing all funnel through _seed_bcy/_seed_bcz).

    def _on_lab_axes_toggled(self, checked: bool):
        if checked:
            self._draw_lab_axes()
        else:
            self._clear_lab_axes()

    def _redraw_lab_axes_if_on(self, *_args):
        if getattr(self, "_lab_axes_on", None) is not None and self._lab_axes_on.isChecked():
            self._draw_lab_axes()

    def _clear_lab_axes(self):
        for it in self._axis_items:
            self._img_view._iv.removeItem(it)
        self._axis_items.clear()

    def _draw_lab_axes(self):
        self._clear_lab_axes()
        img = self._img_view._data
        if img is None:
            return
        items = build_lab_frame_axes_items(
            self._img_view._iv, img.shape, self._seed_bcy.value(), self._seed_bcz.value())
        for it in items:
            self._img_view._iv.addItem(it)
        self._axis_items.extend(items)

    def _on_threshold_toggled(self, on: bool):
        self._thr_editor.set_editable(on)
        self._show_calib_image(autorange=False)

    def _on_threshold_points_changed(self):
        if self._thr_check.isChecked():
            self._show_calib_image(autorange=False)

    # ── Seed from picks ───────────────────────────────────────────

    def _load_calib_file(self):
        """Load geometry from a paramstest/.json/.poni into the seed + detector fields."""
        from midas_gui.helpers import geometry_fields_from_file
        from midas_gui.constants import DEFAULT_CALIB_FILE
        start = DEFAULT_CALIB_FILE if Path(DEFAULT_CALIB_FILE).exists() else ""
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "Load calibration file", start,
            "Calibration (*.json *.txt *.poni);;All files (*)")
        if not path:
            return
        try:
            g = geometry_fields_from_file(path)
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "Load failed", str(e)); return
        self._wl.setValue(float(g["wavelength_A"]))
        self._pxY.setValue(float(g["pxY"]))
        if abs(float(g["pxZ"]) - float(g["pxY"])) > 1e-9:
            self._pxZ_check.setChecked(True); self._pxZ_spin.setValue(float(g["pxZ"]))
        else:
            self._pxZ_check.setChecked(False)
        self._enable_seed(BC=True, Lsd=True, tx=True, ty=True, tz=True)
        self._seed_bcy.setValue(float(g["BC_y"]))
        self._seed_bcz.setValue(float(g["BC_z"]))
        self._seed_lsd.setValue(float(g["Lsd"]) / 1000.0)   # µm → mm display
        self._seed_tx.setValue(float(g.get("tx") or 0.0))
        self._seed_ty.setValue(float(g.get("ty") or 0.0))
        self._seed_tz.setValue(float(g.get("tz") or 0.0))
        im_trans = g.get("im_trans") or []
        if g.get("im_trans_in_file", True):
            set_im_trans_codes(self._flip_y, self._flip_z, self._transp, im_trans)
        # else: the file is silent on the transform (a backend-written
        # calibration.json records none; a .poni has no such concept). The
        # geometry in it is only meaningful in the frame it was fitted in, so
        # unticking the boxes here would quietly re-frame it — leave whatever
        # the user has set and say so in the log.
        # The distortion coefficients are part of the geometry too: dropping
        # them on load seeds the next fit from a distortion-free detector and
        # throws away the harmonics this calibration was refined with. Zeros
        # are skipped — a zero seed is the default, so carrying all fifteen
        # would only inflate the "Distortion (n)" count with empty slots.
        dist = {k: float(v) for k, v in (g.get("distortion") or {}).items()
                if float(v) != 0.0}
        if dist:
            self._seed_dist = dist
            self._enable_seed(Distortion=True)
            self._update_seed_dist_label()
        self._seed_note.setText(
            f"Loaded {Path(path).name}: λ={g['wavelength_A']:.5f} Å, px={g['pxY']:.2f} µm, "
            f"BC=({g['BC_y']:.2f}, {g['BC_z']:.2f}), Lsd={g['Lsd']/1000:.3f} mm, "
            f"tx={g.get('tx') or 0.0:.3f}°, ty={g.get('ty') or 0.0:.3f}°, "
            f"tz={g.get('tz') or 0.0:.3f}°.")
        self._log.append(f"Calibration file loaded: {path}")
        if dist:
            self._log.append(
                f"Distortion seeded from file: {len(dist)} non-zero coefficient(s) "
                f"({', '.join(sorted(dist))}).")
        if not g.get("im_trans_in_file", True):
            self._log.append(
                "Note: this file records no image transform, so Flip Y / Flip Z / "
                "Transpose were left as they are. The loaded geometry is only valid "
                "in the frame it was fitted in — check them against that run.")
        if im_trans and (len(set(im_trans)) != len(im_trans)
                         or any(c not in (1, 2, 3) for c in im_trans)):
            self._log.append(
                f"Note: ImTransOpt in file ({im_trans}) repeats or contains a code "
                "the Transforms checkboxes can't express; each code was ticked at "
                "most once, so the composition may not exactly match the file's.")

    def apply_geometry(self, g: dict):
        """Set λ / pixel size / seed BC + Lsd from a geometry dict (Data Viewer)."""
        if not g:
            return
        if g.get("wavelength_A") is not None:
            self._wl.setValue(float(g["wavelength_A"]))
        if g.get("pxY") is not None:
            self._pxY.setValue(float(g["pxY"]))
        # Only the geometry keys this dict actually carries get enabled as
        # seed — a Data Viewer "Get" that supplies BC but not Lsd (say)
        # should not also silently seed Lsd from whatever was last typed.
        if g.get("BC_y") is not None and g.get("BC_z") is not None:
            self._seed_bcy.setValue(float(g["BC_y"]))
            self._seed_bcz.setValue(float(g["BC_z"]))
            self._enable_seed(BC=True)
        if g.get("Lsd") is not None:
            self._seed_lsd.setValue(float(g["Lsd"]) / 1000.0)   # µm → mm display
            self._enable_seed(Lsd=True)
        if g.get("tx") is not None:
            self._seed_tx.setValue(float(g["tx"]))
            self._enable_seed(tx=True)
        if g.get("ty") is not None:
            self._seed_ty.setValue(float(g["ty"]))
            self._enable_seed(ty=True)
        if g.get("im_trans") is not None and g.get("im_trans_in_file", True):
            # "im_trans_in_file" is only set by helpers.geometry_fields_from_file
            # and is False when the source file said nothing about the frame;
            # the Data Viewer builds its dict from live checkboxes, so it has
            # no such key and keeps overriding exactly as before.
            im_trans = g["im_trans"] or []
            set_im_trans_codes(self._flip_y, self._flip_z, self._transp, im_trans)
        if g.get("tz") is not None:
            self._seed_tz.setValue(float(g["tz"]))
            self._enable_seed(tz=True)
        # Distortion rides along when the sender actually has coefficients
        # (a loaded calibration file). Without this the Data Viewer could
        # hold 13 refined coefficients, show them in its summary, and hand
        # over a geometry with none -- so the fit restarted from an
        # undistorted detector and the transfer looked like it had done
        # nothing.
        if g.get("distortion"):
            self._seed_dist = dict(g["distortion"])
            self._enable_seed(Distortion=True)
            self._update_seed_dist_label()
        # Every seed tick above was set through _enable_seed, which does not
        # fire the outcome labels when the value was already in that state.
        self._param_table.sync_status()
        self._calib_result = None     # the fit on screen described the old geometry
        self._draw_seed_rings()
        n_dist = len(g.get("distortion") or {})
        self._seed_note.setText(
            f"Geometry from Data Viewer: λ={g.get('wavelength_A', 0):.5f} Å, "
            f"px={g.get('pxY', 0):.2f} µm, "
            f"BC=({g.get('BC_y', 0):.2f}, {g.get('BC_z', 0):.2f}), "
            f"Lsd={g.get('Lsd', 0)/1000:.3f} mm, "
            + (f"tx={g['tx']:.3f}°, " if g.get("tx") is not None
               else "tx not supplied, ")
            + f"ty={g.get('ty', 0):.3f}°, tz={g.get('tz', 0):.3f}°"
            + (f", distortion {n_dist} coeff." if n_dist else "."))
        self._log.append("Geometry pulled from Data Viewer tab.")

    def _on_bc_picked(self, bc_y, bc_z):
        self._seed_bcy.setValue(bc_y); self._seed_bcz.setValue(bc_z)
        self._seed_note.setText(
            "BC value set from click — tick Manual seed yourself to use it in the fit.")
        self._log.append(f"BC set by click: ({bc_y:.2f}, {bc_z:.2f}) px")

    def _on_ring_fit_bc(self, bc_y, bc_z, r_px):
        self._seed_bcy.setValue(bc_y); self._seed_bcz.setValue(bc_z)
        self._seed_note.setText(
            f"BC value from ring fit (R={r_px:.1f} px) — tick Manual seed yourself to use it.")
        self._log.append(f"Ring fit: BC=({bc_y:.2f}, {bc_z:.2f}) px  R={r_px:.1f} px")

    # ── Manual d-spacing ring-picking fit (non-crystalline calibrants) ──

    def _manual_d_list(self) -> list:
        """Current calibrant's d-spacings (Å), sorted descending — Ring #1 is
        the largest d-spacing, matching ``simulate_rings_from_dspacings``'s
        ``order`` numbering."""
        name = self._cal.currentText()
        if name == "Custom d-spacings…":
            d_list = parse_dspacing_text(self._dsp_custom_ed.text())
        else:
            d_list = list(MATERIALS.get(name, {}).get("d_list", []))
        return sorted(d_list, reverse=True)

    _REFINE_BOXES = ("Lsd", "BC", "tx", "ty", "tz", "Wavelength")

    def _refine_box(self, key):
        return {"Lsd": self._ref_lsd, "BC": self._ref_bc, "tx": self._ref_tx,
                "ty": self._ref_ty, "tz": self._ref_tz, "Wavelength": self._ref_wl}[key]

    def _refine_box_state(self) -> dict:
        return {k: self._refine_box(k).isChecked() for k in self._REFINE_BOXES}

    def _set_refine_box_state(self, state: dict) -> None:
        """Apply a saved checkbox set without firing a signal storm — the
        summary/pick-count refresh is done once by the caller instead."""
        for key in self._REFINE_BOXES:
            if key not in state:
                continue
            box = self._refine_box(key)
            box.blockSignals(True)
            box.setChecked(bool(state[key]))
            box.blockSignals(False)

    def _sync_refine_mode(self, is_dsp: bool) -> None:
        """Swap the Refine checkboxes between the crystalline and d-spacing
        parameter sets when the calibrant kind changes.

        Only the *transition* swaps: while the user stays on one kind of
        calibrant their own choices stick, so ticking Lsd for an AgBH fit
        survives until they switch to a crystalline calibrant and back. See
        ``_refine_state_dsp`` in ``__init__`` for why the two defaults differ.
        """
        if self._refine_mode_is_dsp == is_dsp:
            return
        if self._refine_mode_is_dsp is not None:      # remember the outgoing mode
            if self._refine_mode_is_dsp:
                self._refine_state_dsp = self._refine_box_state()
            else:
                self._refine_state_xtal = self._refine_box_state()
        elif not is_dsp:
            self._refine_state_xtal = self._refine_box_state()
        incoming = self._refine_state_dsp if is_dsp else self._refine_state_xtal
        if incoming:
            self._set_refine_box_state(incoming)
        self._refine_mode_is_dsp = is_dsp

    def _on_calibrant_changed(self, text: str):
        is_dsp = is_dspacing_calibrant(text)
        self._sync_refine_mode(is_dsp)
        self._dsp_custom_ed.setVisible(text == "Custom d-spacings…")
        self._sync_rings_btn()
        self._manual_card.setVisible(is_dsp)
        # "Pick d-spacing pts" + "Ring #" only mean anything for a calibrant
        # given as a d-spacing list (AgBH, Custom d-spacings…) — a crystalline
        # calibrant is fitted from the whole image, not from tagged points. Same
        # rule the Data Viewer's geometry card applies to the same two controls.
        self._img_view.set_dspacing_picking_visible(is_dsp)
        self._refc_card.setVisible(True)
        self._sync_limits_mode(is_dsp)
        self._dist_row.setVisible(not is_dsp)
        self._build_rc.setVisible(not is_dsp)
        self._refc_card.setToolTip(
            "Distortion and residual-map refinement need a full-image forward "
            "model — not available for manual point-pick fits." if is_dsp else "")
        self._panel_grp.setVisible(not is_dsp)
        self._adv_grp.setVisible(not is_dsp)
        run_label = "Fit Geometry (manual)" if is_dsp else "Run Calibration"
        self._run_btn.setText(run_label)
        self._run_btn.setToolTip(run_label)   # button is narrower than its own text
        self._on_dspacing_picks_changed()
        self._update_refine_summary()

    def _manual_min_picks(self) -> int:
        """Minimum valid picks needed for the manual fit given which
        parameters are currently selected to refine (BC counts as 2 free
        parameters — BC_y and BC_z)."""
        flags = self._refine_flags()
        n_free = ((1 if flags["Lsd"] else 0) + (2 if flags["BC"] else 0) +
                  (1 if flags["tx"] else 0) + (1 if flags["ty"] else 0) +
                  (1 if flags["tz"] else 0) + (1 if flags["Wavelength"] else 0))
        return max(3, n_free)

    def _on_dspacing_picks_changed(self, *_args):
        if not is_dspacing_calibrant(self._cal.currentText()):
            return
        picks = self._img_view.dspacing_picks()
        d_list = self._manual_d_list()
        counts: dict = {}
        invalid = 0
        for _, _, ring_idx in picks:
            if 1 <= ring_idx <= len(d_list):
                counts[ring_idx] = counts.get(ring_idx, 0) + 1
            else:
                invalid += 1
        parts = [f"Ring {i} (d={d_list[i-1]:.3f} Å): {n} pts"
                 for i, n in sorted(counts.items())]
        if invalid:
            parts.append(f"{invalid} pt(s) on a ring # beyond this material's "
                         f"{len(d_list)} d-spacings (invalid)")
        self._dsp_summary.setText("   ".join(parts) if parts else "No points picked yet.")
        self._run_btn.setEnabled(bool(d_list) and (len(picks) - invalid) >= self._manual_min_picks())

    def _run_manual_fit(self):
        if self._worker and self._worker.isRunning():
            return
        d_list = self._manual_d_list()
        if not d_list:
            show_error(self, "Manual fit",
                       "No d-spacing list — pick a Material or enter custom d-spacings.")
            return
        picks = [(x, y, d_list[ring_idx - 1])
                for x, y, ring_idx in self._img_view.dspacing_picks()
                if 1 <= ring_idx <= len(d_list)]
        min_picks = self._manual_min_picks()
        if len(picks) < min_picks:
            show_error(self, "Manual fit",
                       f"Need at least {min_picks} valid picked points to refine the "
                       f"selected parameters — have {len(picks)}.")
            return
        self._orphans = [o for o in self._orphans if o.isRunning()]
        pxY = self._pxY.value()
        pxZ = self._pxZ_spin.value() if self._pxZ_check.isChecked() else pxY
        # fit_geometry_from_ring_picks's ``seed`` is a single (Lsd, BC_y, BC_z)
        # starting point, not independently settable per this helper's own
        # API — so BC and Lsd both need to be ticked to supply it; otherwise
        # the fit self-seeds from the picked points, as before. Tilts stay
        # genuinely independent (each defaults to 0° unless its own flag is on).
        seed = None
        if self._seed_en_bc.isChecked() and self._seed_en_lsd.isChecked():
            seed = (self._seed_lsd.value() * 1000.0,   # mm display → µm
                    self._seed_bcy.value(), self._seed_bcz.value())
        tilt_seed = (
            self._seed_tx.value() if self._seed_en_tx.isChecked() else 0.0,
            self._seed_ty.value() if self._seed_en_ty.isChecked() else 0.0,
            self._seed_tz.value() if self._seed_en_tz.isChecked() else 0.0)
        img = self._img_view._data
        NZ, NY = img.shape[:2] if img is not None else (0, 0)
        material_name = self._cal.currentText()

        self._calib_cancelled = False
        self._run_btn.setEnabled(False)
        self._abort_btn.setEnabled(True)
        self._prog.setVisible(True)
        self._bot_tabs.setCurrentWidget(self._log)
        self._log.append("─" * 40 + "\nStarting manual d-spacing fit…")
        self._log.append(self._refine_summary_text())
        self._log.append(self._mask_log_line())

        refine = self._refine_flags()
        bounds, skipped_limits = self._limit_bounds()
        if bounds:
            self._log.append(
                "Limits: " + ",  ".join(
                    f"{n} ∈ [{lo * (1e-3 if n == 'Lsd' else 1):.5g}, "
                    f"{hi * (1e-3 if n == 'Lsd' else 1):.5g}]"
                    for n, (lo, hi) in sorted(bounds.items())))
        if skipped_limits:
            self._log.append(
                f"Limits on {', '.join(sorted(skipped_limits))} ignored: they are "
                f"windows around a manual seed value, but that parameter isn't "
                f"ticked to be seeded (Manual seed…), so the fit is determining "
                f"it from the picked points instead.")
        self._last_dist_coeffs = set()
        self._last_refine_flags = refine
        self._worker = ManualDspacingCalibWorker(
            picks, self._wl.value(), pxY, pxZ, seed, NY, NZ, material_name, d_list,
            parent=self, refine=refine, tilt_seed=tilt_seed, bounds=bounds)
        self._worker.log_line.connect(self._log.append)
        self._worker.finished.connect(self._on_manual_fit_done)
        self._worker.failed.connect(self._on_fail)
        self._worker.start()

    def _on_manual_fit_done(self, result):
        self._run_btn.setEnabled(True)
        self._on_done(result)

    def _on_run_clicked(self):
        if is_dspacing_calibrant(self._cal.currentText()):
            self._run_manual_fit()
        else:
            self._run()

    # ── Run ────────────────────────────────────────────────────────

    def _refine_flags(self) -> dict:
        coeffs = set(self._dist_coeffs) if self._ref_dist.isChecked() else set()
        return {
            "Lsd": self._ref_lsd.isChecked(),
            "BC": self._ref_bc.isChecked(),
            "ty": self._ref_ty.isChecked(),
            "tz": self._ref_tz.isChecked(),
            "tx": self._ref_tx.isChecked(),
            "Wavelength": self._ref_wl.isChecked(),
            "Distortion": self._ref_dist.isChecked(),   # legacy/back-compat
            "distortion_coeffs": coeffs,
        }

    def _refine_summary_text(self) -> str:
        """One-line 'Refining: ... Fixed: ...' summary, so it's always
        obvious which geometry parameters a run will actually vary — shown
        live in the Refine parameters card and logged at the start of every
        run (crystalline or manual)."""
        flags = self._refine_flags()
        is_dsp = is_dspacing_calibrant(self._cal.currentText())
        rows = [("Lsd", "Lsd"), ("BC", "BC"), ("tx", "tx"), ("ty", "ty"),
                ("tz", "tz"), ("Wavelength", "Wavelength")]
        if not is_dsp:
            dist_label = (f"Distortion ({len(flags['distortion_coeffs'])}/15)"
                          if flags["Distortion"] else "Distortion")
            rows.append(("Distortion", dist_label))
        refining = [label for key, label in rows if flags.get(key)]
        fixed = [label for key, label in rows if not flags.get(key)]
        bits = []
        if refining:
            bits.append("Refining: " + ", ".join(refining))
        if fixed:
            bits.append("Fixed: " + ", ".join(fixed))
        return "   ".join(bits) if bits else "Nothing selected to refine."

    def _update_refine_summary(self):
        self._refine_summary_lbl.setText(self._refine_summary_text())

    def _run(self):
        self._image = self._source_image()
        if self._image is None:
            self._warn_or_record("No image", "Load a calibrant image first."); return
        if self._worker and self._worker.isRunning():
            return
        self._orphans = [o for o in self._orphans if o.isRunning()]   # drop finished ones
        # Dark / bright / background fields (from the loader)
        for sel in self._loader.has_pending_fields():
            self._warn_or_record(
                "Field not computed",
                f"'{sel.title()}' is enabled but not computed. "
                "Click 'Compute field' in that box first."); return
        self._dark = self._loader.dark()
        bright = self._loader.bright()
        background = self._loader.background()
        bright_mode = self._loader.bright_mode()
        if self._proj_active:
            # Already baked into self._proj_image (see _source_image) — pass
            # none of these on, or the pipeline would double-correct.
            self._dark = bright = background = None

        mode = self._pipeline.currentData()
        if mode in ("frozen_point", "frozen_point_one_shot") and self._panel_grp.isChecked():
            self._warn_or_record(
                "Multi-panel not supported",
                "'Frozen-point (high-tilt)' does not support Multi-panel "
                "detectors yet. Uncheck 'Multi-panel' or choose a "
                "different pipeline."); return
        # Resolve scratch before anything runs. Blocking (rather than warning
        # and carrying on) matches Batch Integrate and is the right call here:
        # a fit that runs for minutes and only then finds it can't record its
        # residual map has wasted the user's time and left them with a result
        # that silently lacks the refinement they asked for.
        work_dir = self._out_ed.text().strip() or None
        stem = self._default_save_stem()
        run_id = "calib_%s_%s" % (
            time.strftime("%Y%m%d-%H%M%S"), re.sub(r"[^\w.-]", "_", stem))
        try:
            scratch = scratch_dir(work_dir, run_id)
        except OSError as e:
            self._warn_or_record("Working directory not writable", str(e), critical=True)
            return

        self._calib_cancelled = False
        self._run_btn.setEnabled(False); self._abort_btn.setEnabled(True)
        self._prog.setVisible(True)
        self._bot_tabs.setCurrentWidget(self._log)
        self._log.append("─" * 40 + f"\nStarting calibration ({mode})…")
        self._log.append(self._refine_summary_text())
        self._log.append(self._mask_log_line())
        if self._rings_excluded and not is_dspacing_calibrant(self._cal.currentText()):
            self._log.append("Rings excluded: " +
                             ", ".join(str(r) for r in self._rings_excluded))
        # The windows shape the answer, so they belong in the run's own record
        # next to what was refined — not only on the card, which shows whatever
        # is set now rather than what this run used.
        if self._limits_mode_is_dsp is False:
            line = self._limits_note.text()
            for pre in self._xtal_note_prefixes:
                line = line.replace(pre, "")
            self._log.append("Limits: " + line)
        if mode in ("frozen_point", "frozen_point_one_shot"):
            self._log.append(
                "ℹ Frozen-point uses the selected geometry seeds/refine flags "
                "and backend search windows. Selected distortion coefficients "
                "are refined after geometry convergence. tx is held fixed. "
                "The Frozen-point stage runs on CPU.")

        trans = im_trans_codes_from_checkboxes(self._flip_y, self._flip_z, self._transp)

        if work_dir:
            self._log.append(f"[calibrate] scratch: {scratch}")
        else:
            self._log.append(
                f"[calibrate] No working directory set — intermediates go to "
                f"{scratch} and are deleted when the GUI exits. Set one to keep them.")

        cfg = {
            "wavelength": self._wl.value(),
            "pxY": self._pxY.value(),
            "pxZ": self._pxZ_spin.value() if self._pxZ_check.isChecked() else None,
            "calibrant": self._cal.currentText(),
            "refine": self._refine_flags(),
            "n_iter": self._n_iter.value(),
            "lm_max_iter": self._lm_iter.value(),
            "device": self._device.currentText(),
            "build_residual_corr": self._build_rc.isChecked(),
            # The fit's azimuthal bin (EtaBinSize, deg); calib.run_pipeline
            # hands it to every route that bins a cake.
            "eta_bin_size": self._fit_eta_bin.value(),
            # Where machine-generated intermediates go. The user-facing
            # working directory is `work_dir`; `scratch_dir` is the per-run
            # leaf inside its .midas_scratch/, which keeps two fits in one
            # working directory from overwriting each other's generically
            # named output (residual_corr.bin, calibration.json, panel shifts).
            "work_dir": work_dir,
            "scratch_dir": str(scratch),
            "save_stem": stem,
            "im_trans": trans,
            "mask": self._loader.composite_mask(),
            # None while every window sits at the backend default, which keeps
            # run_pipeline on the plain calibrate() path.
            "tols": self._crystalline_tols(),
        }
        if self._rings_excluded and not is_dspacing_calibrant(cfg["calibrant"]):
            cfg["rings_to_exclude"] = list(self._rings_excluded)
        self._last_dist_coeffs = cfg["refine"]["distortion_coeffs"]
        self._last_refine_flags = cfg["refine"]
        # Freeze what the windows are being taken around, before the run can
        # disturb it. "Feed result back to seed" rewrites the seed boxes in
        # _on_done *before* _crystalline_at_limit reads them, so asking the
        # widgets afterwards compares the result against itself — the
        # difference is 0 and the at-limit warning can never fire. That is how
        # a run that walked 8 mm past a ±2 mm window reached the beamline with
        # a clean log.
        self._capture_limit_ctx(cfg["tols"])
        manual = self._manual_seed_kwargs()   # sparse: only ticked parameters
        if manual:
            cfg["manual_seed"] = manual
        if mode == "tiled_panels" and not self._panel_grp.isChecked():
            self._panel_grp.setChecked(True)
            self._log.append("Multi-panel layout ticked for the tiled-detector "
                             "pipeline: " + self._panel_layout_text())
        if self._panel_grp.isChecked():
            cfg["panel_layout"] = self._panel_layout_dict()
            cfg["panel_shift_px"] = self._panel_shift.value()
            cfg["panel_rot_deg"] = self._panel_rot.value()
            cfg["panel_rounds"] = self._panel_rounds.value()
            cfg["panel_fix_id"] = self._panel_fix.value()
            self._log.append("Multi-panel: " + self._panel_layout_text()
                             + f"; module shift ±{cfg['panel_shift_px']:g} px, "
                             + (f"rotation ±{cfg['panel_rot_deg']:g}°, "
                                if cfg["panel_rot_deg"] > 0 else "no rotation, ")
                             + f"{cfg['panel_rounds']} round(s), fixed panel "
                             + f"{cfg['panel_fix_id']}")

        if manual and any(k in manual for k in ("tx", "ty", "tz")):
            from midas_gui.calib import tilt_seed_effective
            if not tilt_seed_effective(mode, panel_layout=cfg.get("panel_layout"),
                                       refine=cfg["refine"]):
                tilt_bits = ", ".join(f"{k}={manual[k]:.3f}°" for k in ("tx", "ty", "tz")
                                      if k in manual)
                self._log.append(
                    f"⚠ Tilt seed ({tilt_bits}) will NOT be used: the "
                    f"'{self._pipeline.currentText()}' pipeline with these settings "
                    "ignores an initial tilt guess — tilts start from 0° instead. "
                    "Frozen-point and Frozen-point + One-shot honour tilt seeds.")

        self._last_cfg = dict(cfg)
        self._last_bright = bright
        self._last_background = background

        self._worker = CalibrationWorker(
            mode, self._calib_image(), self._dark, cfg, parent=self,
            bright=bright, background=background, bright_mode=bright_mode)
        self._worker.log_line.connect(self._log.append)
        self._worker.finished.connect(self._on_done)
        self._worker.failed.connect(self._on_fail)
        self._worker.start()

    def _abort(self):
        """Abort the running calibration and free the slot immediately.

        A ``CalibrationWorker`` run (see ``workers.py``) is a separate OS
        process, so ``requestInterruption()`` really kills it rather than
        merely detaching from it — unlike ``ManualDspacingCalibWorker``
        (still an in-process QThread; its own uninterruptible scipy call is
        short enough that this has never been worth a subprocess). Either
        way we disconnect the worker's signals first (its result, if any
        still arrives, is discarded) and clear ``self._worker`` so a fresh
        run can start right away."""
        w = self._worker
        if not (w and w.isRunning()):
            return
        self._calib_cancelled = True
        for sig in (w.log_line, w.finished, w.failed):
            try:
                sig.disconnect()
            except Exception:
                pass
        w.requestInterruption()
        self._orphans.append(w)
        self._worker = None           # free the slot so _run can start again now
        self._run_btn.setEnabled(True)
        self._on_dspacing_picks_changed()   # restore correct manual-fit button state
        self._abort_btn.setEnabled(False); self._abort_btn.setText("Abort")
        self._prog.setVisible(False)
        self._log.append("Calibration aborted.")

    _GEOMETRY_REFINE_KEYS = ("Lsd", "BC", "tx", "ty", "tz", "Wavelength")

    #: paramstest row key → the ``fit_geometry_from_ring_picks`` sigma slot(s)
    #: it displays. "BC" is one row holding both centre coordinates.
    _SIGMA_SLOTS_FOR_KEY = {"Lsd": ("Lsd",), "BC": ("BC_y", "BC_z"),
                            "tx": ("tx",), "ty": ("ty",), "tz": ("tz",),
                            "Wavelength": ("wavelength_A",)}

    def _sigma_suffix(self, key, sigma, at_limit) -> str:
        """`` ± σ`` (or ``(at limit)``) for a geometry row, in the row's own
        displayed units — empty for rows with no uncertainty to report."""
        slots = self._SIGMA_SLOTS_FOR_KEY.get(key)
        if not slots:
            return ""
        if any(s in (at_limit or set()) for s in slots):
            return "   (at limit)"
        vals = [sigma.get(s) for s in slots]
        if any(v is None or not v for v in vals):    # unrefined, or exactly 0
            return ""
        if any(not math.isfinite(v) for v in vals):
            return "   ± ∞ (unconstrained)"
        return "   ± " + ", ".join(f"{v:.4g}" for v in vals)

    def _populate_param_grid(self, pairs, ncols=3, refine_flags=None, sigma=None,
                             at_limit=None):
        """Lay (key, value) pairs into ``ncols`` columns as plain text, filled
        column-major so each column reads top-to-bottom in file order. The paramstest
        distortion slots p0–p14 are relabelled with their coefficient names
        (iso_R2, a1, …) so the distortion reads clearly without a separate table.

        ``refine_flags``, when given (the dict ``_refine_flags()`` produces
        for the run that generated ``pairs``), marks each geometry row
        (Lsd/BC/tx/ty/tz/Wavelength) that was held fixed with a muted
        "(fixed)" label — so it's never ambiguous which values were actually
        optimized vs. carried over from the seed.

        ``sigma``/``at_limit`` (from a manual d-spacing fit) annotate each
        *refined* geometry row with its 1σ uncertainty. A converged fit is not
        the same as a determined one — on a short ring arc the optimizer will
        happily report a beam centre it could not actually measure — so the
        uncertainty belongs next to the value, not only in the log. This is
        display-only: ``pairs`` still mirrors paramstest.txt exactly."""
        from midas_gui.widgets import _mono_font
        from midas_gui.helpers import _PARAMSTEST_DISTORTION   # p#-slot → v2 name
        grid = self._param_grid
        while grid.count():                       # clear previous run
            item = grid.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        mono = _mono_font(12)
        klbl = "font-weight:600; font-size:12px;"
        fixed_lbl = "font-weight:600; font-size:12px; color:#888;"
        fixed_keys = ({k for k in self._GEOMETRY_REFINE_KEYS if not refine_flags.get(k)}
                      if refine_flags is not None else set())
        n = len(pairs); nrows = max(1, math.ceil(n / ncols))
        for idx, (key, val) in enumerate(pairs):
            col, row = idx // nrows, idx % nrows
            label = _PARAMSTEST_DISTORTION.get(key, key)   # name distortion slots
            if key in fixed_keys:
                label += " (fixed)"
                k = QtWidgets.QLabel(f"{label}:"); k.setStyleSheet(fixed_lbl)
            else:
                k = QtWidgets.QLabel(f"{label}:"); k.setStyleSheet(klbl)
                if sigma:
                    val += self._sigma_suffix(key, sigma, at_limit)
            v = QtWidgets.QLabel(val); v.setFont(mono)
            v.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
            grid.addWidget(k, row, col * 2, QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter)
            grid.addWidget(v, row, col * 2 + 1, QtCore.Qt.AlignVCenter)
        grid.setColumnStretch(ncols * 2 + 1, 1)

    def geometry_for_viewer(self) -> Optional[dict]:
        """The calibrated geometry as a Data-Viewer geometry dict (µm internal;
        the Viewer converts Lsd to its mm display), or ``None`` if this tab has
        no result yet. Shared by this tab's "→ Send to Data Viewer" and the Data
        Viewer's own "← Get" pull."""
        r = self._result
        if r is None:
            return None
        return {
            "wavelength_A": float(r.wavelength_A), "pxY": float(r.pxY),
            "pxZ": float(getattr(r, "pxZ", r.pxY) or r.pxY),
            "Lsd": float(r.Lsd), "BC_y": float(r.BC_y), "BC_z": float(r.BC_z),
            "tx": float(getattr(r, "tx", 0.0) or 0.0),
            "ty": float(getattr(r, "ty", 0.0) or 0.0),
            "tz": float(getattr(r, "tz", 0.0) or 0.0),
            "NrPixelsY": int(getattr(r, "NrPixelsY", 0) or 0),
            "NrPixelsZ": int(getattr(r, "NrPixelsZ", 0) or 0),
            "distortion": dict(getattr(r, "distortion", {}) or {}),
            "im_trans": list(getattr(r, "im_trans", []) or [])}

    def _send_to_viewer(self):
        """Push the calibrated geometry to the Data Viewer."""
        g = self.geometry_for_viewer()
        if g is None:
            return
        self.sendGeometryToViewer.emit(g)
        self._log.append("Sent calibrated geometry (incl. tilts + distortion) "
                         "to the Data Viewer.")

    def _on_done(self, result):
        if self._calib_cancelled:
            return   # user aborted — ignore the late result
        result.im_trans = im_trans_codes_from_checkboxes(
            self._flip_y, self._flip_z, self._transp)
        self._result = result
        if getattr(result, "_one_shot_seed", None) is not None:
            # Stage 2's windows start at the intermediate solution, which
            # differs from the initial GUI seed captured before Stage 1.
            self._last_limit_ctx = dict(
                self._last_limit_ctx or {}, centre=result._one_shot_seed,
                seeded=True, cap_n=1)
        if self._feedback_check.isChecked():
            try:
                self._seed_from_result(result)
            except Exception:
                pass   # feedback is best-effort; never block the result display
        self._run_btn.setEnabled(True); self._abort_btn.setEnabled(False)
        self._prog.setVisible(False)
        # Only the manual d-spacing fit reports uncertainties (the crystalline
        # backend returns none), so sigma is absent for a crystalline run.
        self._last_fit_sigma = getattr(result, "fit_sigma", None)
        self._last_at_limit = (getattr(result, "fit_at_limit", None)
                               or self._crystalline_at_limit(result))
        if self._last_at_limit:
            self._log.append(
                "\nWARNING: " + ", ".join(sorted(self._last_at_limit)) +
                self._at_limit_explanation() +
                " Widen the limit if the true value may lie outside it, or "
                "check the seed.")
        try:
            self._populate_param_grid(
                paramstest_pairs(result, selected=self._last_dist_coeffs),
                refine_flags=self._last_refine_flags,
                sigma=self._last_fit_sigma, at_limit=self._last_at_limit)
        except Exception:
            import traceback as _tb
            self._log.append("Could not render parameter grid:\n" + _tb.format_exc())
        s = result.post_residual_strain_uE
        seed_s = getattr(result, "seed_seconds", 0.0) or 0.0
        ref_s  = getattr(result, "refine_seconds", 0.0) or 0.0
        strain_txt = f"{s:.1f} µε" if s else "n/a"
        self._r_diag.setText(f"Post-refine strain: {strain_txt}    ·    "
                             f"timing: seed={seed_s:.1f} s, refine={ref_s:.1f} s")
        self._to_view_btn.setEnabled(True)
        self._save_json_btn.setEnabled(True)
        self._save_ps_btn.setEnabled(True)
        self._refresh_panel_shifts_tab(result)
        self._log.append(f"Done — Lsd={result.Lsd/1000:.3f} mm"
                         + (f"  strain={s:.0f} µε" if s else ""))
        tiled = getattr(result, "_tiled_summary", "")
        if tiled:
            self._log.append(tiled)
            for rec in getattr(result, "iter_history", None) or []:
                if "stage" in rec:
                    extra = (f"Lsd={rec['Lsd'] / 1000:.4f} mm" if "Lsd" in rec
                             else f"shift rms={rec.get('shift_rms_px', 0):.3f} px")
                    self._log.append(f"  round {rec['round']} {rec['stage']:<7s} "
                                     f"strain={rec['strain_uE']:.1f} µε  {extra}")
        # Bayesian: report per-parameter σ if present
        lap = getattr(result, "_laplace_sigma", None)
        if lap:
            self._log.append("Laplace 1σ per parameter:")
            for name, sigma in lap.items():
                self._log.append(f"    {name:12s} ± {sigma:.4g}")
        self._draw_rings(result)
        self._bot_tabs.setCurrentWidget(self._prof_view)
        self._pending_log_result = result
        self._run_integration(result)
        if not (self._int_worker and self._int_worker.isRunning()):
            # No image loaded (or integration otherwise didn't start) — log
            # now, without cake/profile results.
            self._pending_log_result = None
            self._log_to_project(result)
        self.calibrationDone.emit(result)

    def _log_to_project(self, result, results: Optional[dict] = None):
        """Append a provenance record to the currently-open project file, if
        any — a no-op (never blocks the result display) when no project is
        open or the write fails for any reason. ``results`` (when given) is
        the last IntegrationWorker payload — cake/profile arrays get
        embedded alongside the calibration record."""
        if not self._project_ctx or not self._project_ctx.path:
            return
        try:
            mask = (self._last_cfg or {}).get("mask")
            mask_is_file_backed = mask is not None and not self._loader.has_live_mask_source()
            ref = project.append_calibration_attempt(
                self._project_ctx.path, "single",
                cfg=self._last_cfg, result=result,
                loader_state=self._loader.get_state(),
                mask_is_file_backed=mask_is_file_backed,
                results=results,
                extra={"active_profile": settings.active_profile()})
            result._project_attempt_ref = ref
            self._log.append(f"Logged to project: {ref}")
        except Exception:
            import traceback as _tb
            self._log.append("Could not log to project file:\n" + _tb.format_exc())

    def _on_fail(self, msg):
        if self._calib_cancelled:
            return   # user aborted — ignore the late failure
        self._run_btn.setEnabled(True); self._abort_btn.setEnabled(False)
        self._prog.setVisible(False)
        if self._agent_mode:
            self._last_agent_error = f"Calibration failed: {msg}"
            self._log.append(f"\nERROR:\n{msg}")
        else:
            show_error(self, "Calibration failed", msg, log=self._log, log_prefix="\nERROR:\n")

    # ── Rings ──────────────────────────────────────────────────────
    # There is one overlay and it is always the accurate one. The old
    # "Corrected" tick redrew the same rings through the fitted tilt and was
    # off by default, which put the honest overlay behind a control most users
    # never found — and it never accounted for distortion at all, so even
    # ticked it could sit visibly off the measured rings on a detector whose
    # calibration refined harmonics. Correctness is not a display preference;
    # see ``helpers.ring_xy_corrected``, which reduces exactly to a circle when
    # there is no tilt and no distortion to apply.

    def _ring_curves(self, ns, radii_px):
        """``(Y, Z)`` polylines for each predicted ring radius, projected
        through the full forward model carried by ``ns`` (a result, or the
        seed namespace) — fitted tilts *and* refined distortion.

        ``radii_px`` are ideal Bragg radii; each is turned back into the 2θ it
        came from so the projector can re-solve where that cone actually lands.
        Per-ring try/except: one unprojectable radius (a grazing 2θ against a
        steep tilt) must not cost the whole overlay.
        """
        pxY = float(ns.pxY)
        pxZ = float(getattr(ns, "pxZ", 0.0) or pxY)
        lsd = float(ns.Lsd)
        dist = dict(getattr(ns, "distortion", {}) or {})
        rho_d = distortion_rho_d_um(getattr(ns, "NrPixelsY", 0),
                                    getattr(ns, "NrPixelsZ", 0),
                                    ns.BC_y, ns.BC_z, pxY, pxZ)
        tilts = tuple(float(getattr(ns, t, 0.0) or 0.0) for t in ("tx", "ty", "tz"))
        out = []
        for r in radii_px:
            try:
                two_theta = math.degrees(math.atan(r * pxY / lsd))
                out.append(ring_xy_corrected(
                    two_theta, *tilts, lsd, ns.BC_y, ns.BC_z, pxY, pxZ,
                    distortion=dist, rho_d_um=rho_d))
            except Exception:
                import traceback
                self._log.append(f"Ring projection error:\n{traceback.format_exc()}")
        return out

    @staticmethod
    def _ring_model_note(ns) -> str:
        """What the overlay accounts for, so "these rings are bent" reads as
        the geometry rather than as a drawing bug — and so the one term that
        is *not* drawn says so instead of silently going missing."""
        bits = []
        if max(abs(float(getattr(ns, t, 0.0) or 0.0)) for t in ("tx", "ty", "tz")) > 1e-9:
            bits.append("tilt")
        if any(float(v or 0.0) for v in (getattr(ns, "distortion", None) or {}).values()):
            bits.append("distortion")
        note = f"  ({' + '.join(bits)} applied)" if bits else ""
        if (getattr(ns, "residual_corr_map", None) is not None
                or getattr(ns, "residual_corr_bin_path", None)):
            note += "  · residual map not drawn"
        return note

    def _seed_namespace(self):
        """The current seed as a ring-drawable geometry, or ``None`` if the
        detector size is not known yet (no image loaded)."""
        from types import SimpleNamespace
        img = self._image
        if img is None:
            return None
        nz, ny = img.shape[-2], img.shape[-1]
        pxY = float(self._pxY.value())
        pxZ = float(self._pxZ_spin.value()) if self._pxZ_check.isChecked() else pxY
        return SimpleNamespace(
            Lsd=self._seed_lsd.value() * 1000.0,
            BC_y=self._seed_bcy.value(), BC_z=self._seed_bcz.value(),
            tx=self._seed_tx.value(), ty=self._seed_ty.value(),
            tz=self._seed_tz.value(),
            distortion=dict(self._seed_dist or {}),
            pxY=pxY, pxZ=pxZ, NrPixelsY=ny, NrPixelsZ=nz,
            wavelength_A=self._wl.value(),
            _calibrant_name=self._cal.currentText(),
            # A d-spacing calibrant has no hkl table to fall back on, so
            # without this the preview computes zero rings and silently shows
            # nothing -- exactly the "my geometry was dropped" reading the
            # preview exists to prevent. Empty for a crystalline calibrant,
            # which _predict_ring_radii then resolves from the name instead.
            _d_list=self._manual_d_list() or None,
        )

    def _draw_seed_rings(self):
        """Preview the rings the *seed* predicts, until a fit replaces them.

        This tab used to draw fitted rings only, on the reasoning that the
        seed card is an input and rings that sit off the data should mean the
        fit is bad rather than the preview being stale. In practice the
        opposite happened: the geometry is roughed out in the Data Viewer --
        which does preview its seed -- and sent over, and the Calibrate tab
        went on showing rings from an older fit at a different Lsd and beam
        centre, with nothing saying they were stale. They read as the new
        geometry having been dropped.

        So the overlay follows whatever geometry is current, and the status
        line says which one it is. A fit still replaces this the moment it
        lands (see :meth:`_draw_rings`).
        """
        if not getattr(self, "_img_view", None):
            return          # called while the UI is still being built
        ns = self._seed_namespace()
        for item in self._ring_items:
            self._img_view._iv.removeItem(item)
        self._ring_items.clear()
        # Before any item is added, so each one is stamped with the current
        # roll as it goes in rather than needing a second pass.
        self._sync_lab_rotation(ns)
        if ns is None:
            self._ring_status.setText("")
            return
        try:
            max_r = rmax_corner_px(ns.BC_y, ns.BC_z, ns.NrPixelsY, ns.NrPixelsZ)
            radii = [r for r in _predict_ring_radii(ns) if 0 < r <= max_r]
            curves = self._ring_curves(ns, radii)
        except Exception:
            self._ring_status.setText("")
            return
        if not curves:
            # No ring of this calibrant reaches this detector at this
            # geometry — usually the placeholder frame before any data is
            # loaded. A lone beam-centre marker and "0 ring(s)" is clutter
            # that reads as a preview having failed.
            self._ring_status.setText("")
            return
        visible = self._show_rings_check.isChecked()
        pen = pg.mkPen("lime", width=1.2, style=QtCore.Qt.DashLine)
        img_shape = (ns.NrPixelsZ, ns.NrPixelsY)
        for ys, zs in curves:
            on = ring_on_image_mask(ys, zs, img_shape)
            item = pg.PlotDataItem(np.where(on, ys, np.nan),
                                   np.where(on, zs, np.nan),
                                   pen=pen, connect="finite")
            item.setVisible(visible)
            self._add_ring_item(item)
        bc = pg.ScatterPlotItem([ns.BC_y], [ns.BC_z], symbol="o", size=10,
                                pen=pg.mkPen("yellow", width=2),
                                brush=pg.mkBrush("red"))
        bc.setVisible(visible)
        self._add_ring_item(bc)
        self._ring_status.setText(
            f"{len(curves)} ring(s) from the seed — not yet fitted"
            + self._ring_model_note(ns))

    def _draw_rings(self, result):
        """Overlay ``result``'s predicted rings — the only rings this tab draws.

        Whether "Use manual seed" is ticked makes no difference: the seed card
        is an input to the fit, not a thing to preview. What is on screen is
        always the geometry a calibration actually produced (or one restored
        from a project attempt), so rings that sit off the measured ones mean
        the fit, not the drawing."""
        self._calib_result = result
        self._ring_status_is_seed = False
        # The readout switches from the seed geometry to this one (and drops
        # its "(seed)" tag) the moment it lands, with the cursor stationary.
        self._img_view._refresh_coord_bar()
        for item in self._ring_items:
            self._img_view._iv.removeItem(item)
        self._ring_items.clear()
        self._sync_lab_rotation(result)
        max_r = rmax_corner_px(result.BC_y, result.BC_z, result.NrPixelsY, result.NrPixelsZ)
        radii = [r for r in _predict_ring_radii(result) if 0 < r <= max_r]
        visible = self._show_rings_check.isChecked()
        pen = pg.mkPen("lime", width=1.2)
        curves = self._ring_curves(result, radii)
        img_shape = (result.NrPixelsZ, result.NrPixelsY)
        for ys, zs in curves:
            # Confined to the detector image, same as the Data Viewer's ring
            # overlay: a ring that swings outside the frame is not a
            # prediction the fit's own measured rings can be checked against,
            # so points off the image become NaN and connect="finite" breaks
            # the polyline there rather than drawing a chord across empty
            # canvas (see helpers.ring_on_image_mask).
            on = ring_on_image_mask(ys, zs, img_shape)
            ys_clip = np.where(on, ys, np.nan)
            zs_clip = np.where(on, zs, np.nan)
            item = pg.PlotDataItem(ys_clip, zs_clip, pen=pen, connect="finite")
            item.setVisible(visible)
            self._add_ring_item(item)
        bc = pg.ScatterPlotItem([result.BC_y], [result.BC_z], symbol="o", size=10,
                                pen=pg.mkPen("yellow", width=2), brush=pg.mkBrush("red"))
        bc.setVisible(visible)
        self._add_ring_item(bc)
        self._ring_status.setText(
            f"{len(curves)} ring(s) from the fitted geometry"
            + self._ring_model_note(result))

    def _add_ring_item(self, item):
        """Add a predicted-ring overlay, which is computed in panel pixel
        coordinates (``helpers._tilt_project_YZ`` projects onto the detector
        plane's own basis) and so must be carried into the lab frame with the
        image. The lab-frame compass is the deliberate exception -- it points
        at the hutch already."""
        self._img_view._iv.addItem(item)
        self._img_view.apply_lab_transform(item)
        self._ring_items.append(item)

    def _sync_lab_rotation(self, ns=None):
        """Point the viewer at the roll the current geometry describes.

        Prefers a landed fit over the seed card, matching which geometry the
        rings are drawn from, so the picture and the overlay never disagree
        about the mounting.
        """
        g = ns if ns is not None else (self._calib_result or self._seed_namespace())
        if g is None:
            self._img_view.set_lab_rotation(0.0, None, None)
            return
        self._img_view.set_lab_rotation(
            float(getattr(g, "tx", 0.0) or 0.0),
            float(getattr(g, "BC_y", 0.0) or 0.0),
            float(getattr(g, "BC_z", 0.0) or 0.0))
        self._update_panel_id_overlay()

    def _on_show_rings_toggled(self, visible):
        for item in self._ring_items:
            item.setVisible(visible)
        if not self._ring_items:
            # Nothing on screen to describe — a leftover "N ring(s) …" beside
            # an unticked Show rings reads as an overlay that failed to appear.
            self._ring_status.setText("")

    # ── Integration / residual chart ───────────────────────────────

    def _run_integration(self, result):
        image = self._calib_image()
        if image is None:
            return
        if self._int_worker and self._int_worker.isRunning():
            return
        im_trans = tuple(im_trans_codes_from_checkboxes(
            self._flip_y, self._flip_z, self._transp))
        # Already-corrected projection (see _source_image) must not be
        # corrected a second time here — same guard as _run()'s CalibrationWorker.
        dark = bright = background = None
        if not self._proj_active:
            dark = self._loader.dark()
            bright = self._loader.bright()
            background = self._loader.background()
        self._int_worker = IntegrationWorker(
            result, image, dark, im_trans,
            r_bin=self._cal_r_bin.value(), eta_bin=self._cal_eta_bin.value(),
            mask=self._loader.composite_mask(), parent=self,
            bright=bright, background=background,
            bright_mode=self._loader.bright_mode(),
            weighted=bool(self._cal_azim.currentData()))
        self._int_worker.log_line.connect(self._log.append)
        self._int_worker.finished.connect(self._on_int_done)
        self._int_worker.failed.connect(self._on_int_failed)
        self._int_worker.start()

    def _reintegrate(self):
        if self._result is not None:
            self._run_integration(self._result)

    def _flush_pending_log(self, results: Optional[dict]):
        if self._pending_log_result is not None:
            pending, self._pending_log_result = self._pending_log_result, None
            self._log_to_project(pending, results=results)

    def _on_int_failed(self, msg: str):
        self._log.append(f"Integration error: {msg}")
        self._flush_pending_log(None)

    def _on_int_done(self, data):
        self._prof_view.set_profile(
            data["r_axis_px"], data["profile"],
            wavelength_A=data["wavelength_A"], lsd_um=data["lsd_um"], px_um=data["px_um"])
        if data.get("cake_2d") is not None:
            self._cake_view.set_cake(data["cake_2d"], data["r_axis_px"], data["eta_axis_deg"])
        radii = _predict_ring_radii(self._result) if self._result else []
        if data.get("cake_2d") is not None and radii:
            ring_grid, kept_radii = ring_azimuth_residual(
                data["cake_2d"], data["r_axis_px"], radii)
            self._resid_cake_view.set_data(
                data.get("resid_cake"), ring_grid, kept_radii,
                data["r_axis_px"], data["eta_axis_deg"],
                profile=data["profile"], all_ring_radii_px=radii)
        else:
            self._resid_cake_view.clear()
        if self._result:
            self._prof_view.set_ring_markers(
                [{"radii": radii, "color": "#f0c060"}],
                data["lsd_um"], data["px_um"], data["wavelength_A"])
        self._flush_pending_log(data)

    # ── Save ───────────────────────────────────────────────────────

    def _save_json(self):
        if not self._result: return
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, "Save calibration.json", self._default_save_path(".instr.json"),
            "JSON (*.json)")
        if not path: return
        self._save_json_to(path)

    def _save_json_to(self, path) -> str:
        """Actual ``calibration.json`` save, factored out of ``_save_json``
        so a control API (``control_api.op_calibrate_save_json``) can drive
        it with an explicit path — no file dialog to hang on."""
        import json
        d = {k: v for k, v in vars(self._result).items()
             if not k.startswith("_") and not hasattr(v, "numpy")}
        d.pop("residual_corr_map", None); d.pop("iter_history", None)
        # Every file the geometry depends on goes beside the JSON, under its
        # stem, and the JSON names those copies (see _write_sidecars).
        side = self._write_sidecars(path)
        d.update(side)
        Path(path).write_text(json.dumps(d, indent=2, default=str))
        self._log.append(f"Saved: {path}")
        if not self._agent_mode:
            QtWidgets.QMessageBox.information(
                self, "Saved", f"calibration.json saved:\n{path}"
                + self._sidecar_note(side))
        return path

    def _write_sidecars(self, out_path) -> dict:
        """Write the files a saved calibration depends on beside ``out_path``
        and return ``{"panel_shifts_path", "residual_corr_bin_path"}`` (None
        for what the result does not have).

        * ``<stem>_panelshifts.txt`` (multi-panel results): written from the
          refined shifts in memory (``_panel_unpacked``, reference module
          already zeroed); for a result reopened from a project, whose
          ``_panel_unpacked`` came back as JSON text, the result's existing
          shifts file is copied instead. A path is returned only for a file
          that now exists, so a saved geometry never names a missing one.
        * ``<stem>_residual_corr.bin``: see :meth:`_residual_map_beside`.

        ``<stem>_`` names keep several calibrations saved into one folder
        from sharing (and overwriting) a single sidecar."""
        out = {"panel_shifts_path": None,
               "residual_corr_bin_path": self._residual_map_beside(out_path)}
        res = self._result
        if not getattr(res, "panel_layout", None):
            return out
        dst = Path(out_path).with_name(Path(out_path).stem + "_panelshifts.txt")
        panel_u = getattr(res, "_panel_unpacked", None)
        try:
            if not panel_u:
                raise ValueError("no refined shifts in memory")
            from midas_calibrate_v2.compat.to_v1 import write_panel_shifts_file
            write_panel_shifts_file(panel_u, dst)
            out["panel_shifts_path"] = str(dst)
        except Exception:
            src = getattr(res, "panel_shifts_path", None)
            try:
                if src and Path(str(src)).is_file():
                    import shutil
                    if Path(src).resolve() != dst.resolve():
                        shutil.copyfile(src, dst)
                    out["panel_shifts_path"] = str(dst)
                else:
                    # A reopened project whose shifts file is gone: write
                    # from whatever form the shifts came back in (lists, or
                    # an older project's 4-decimal tensor text).
                    from midas_gui.calib import panel_shift_arrays
                    arrs = panel_shift_arrays(res)
                    if arrs is not None:
                        from midas_calibrate_v2.compat.to_v1 import write_panel_shifts_file
                        n = len(arrs[0])
                        write_panel_shifts_file(
                            {"panel_delta_yz": arrs[0], "panel_delta_theta": arrs[1],
                             "panel_delta_lsd": np.zeros(n),
                             "panel_delta_p2": np.zeros(n)}, dst)
                        out["panel_shifts_path"] = str(dst)
            except Exception as e:
                self._log.append(f"[calibrate] Warning: couldn't write the panel "
                                 f"shifts beside {Path(out_path).name} ({e}).")
        if out["panel_shifts_path"]:
            self._log.append(f"Panel shifts saved: {out['panel_shifts_path']}")
        else:
            self._log.append(
                "[calibrate] Warning: this multi-panel calibration has no panel "
                "shifts to save (neither refined values nor a shifts file); the "
                "saved geometry carries the module grid with zero shifts.")
        if out["residual_corr_bin_path"]:
            self._log.append(f"Residual map saved: {out['residual_corr_bin_path']}")
        return out

    @staticmethod
    def _sidecar_note(side: dict) -> str:
        names = [Path(v).name for v in (side.get("panel_shifts_path"),
                                        side.get("residual_corr_bin_path")) if v]
        return ("\n\nwith, in the same folder:\n  " + "\n  ".join(names)) if names else ""

    def _save_paramstest(self):
        if not self._result:
            return
        dlg = _SaveParamstestDialog(self, default_out=self._default_save_path(".instr.txt"))
        if dlg.exec_() != QtWidgets.QDialog.Accepted:
            return
        out_path = dlg.out_path()
        if not out_path:
            QtWidgets.QMessageBox.warning(self, "No output", "Please specify an output file."); return
        self._save_paramstest_to(out_path, dlg.template_path())

    def _residual_map_beside(self, out_path) -> Optional[str]:
        """The result's residual-correction map, copied beside a saved
        geometry file as ``<stem>_residual_corr.bin``; None when the result
        has no map. A fresh result carries a path only for a map the fit KEPT
        (``calib._confirm_residual_bin``); a reopened one carries the
        project's resolved copy. The original lives in the working
        directory's scratch folder, which the user is told they may delete
        at any time, and midas_integrate_v2 treats an unreadable map as
        fatal, so a saved file must not point there."""
        rcm = getattr(self._result, "residual_corr_bin_path", None)
        if not rcm or not Path(str(rcm)).is_file():
            return None
        try:
            import shutil
            dst = Path(out_path).with_name(Path(out_path).stem + "_residual_corr.bin")
            if Path(rcm).resolve() != dst.resolve():
                shutil.copyfile(rcm, dst)
            return str(dst)
        except OSError as e:
            self._log.append(
                f"[calibrate] Warning: couldn't copy the residual map beside "
                f"{Path(out_path).name} ({e}); pointing at the scratch copy "
                f"instead, which won't survive deleting {SCRATCH_DIRNAME}/.")
            return str(rcm)

    def _save_paramstest_to(self, out_path, tmpl_path=None) -> None:
        """Actual ``paramstest.txt`` save, factored out of ``_save_paramstest``
        so a control API (``control_api.op_calibrate_save_paramstest``) can
        drive it with an explicit path/template — no dialog to hang on.
        Raises instead of popping an error dialog while in agent mode (see
        ``self._agent_mode``), so the control API's generic exception
        handling in ``GuiController.dispatch`` can report the failure."""
        try:
            # Sidecars first, beside the paramstest under its stem; the file
            # then names exactly those copies (see _write_sidecars).
            side = self._write_sidecars(out_path)
            if tmpl_path:
                if not Path(tmpl_path).exists():
                    raise FileNotFoundError(f"Template not found: {tmpl_path}")
                from midas_calibrate_v2.compat.to_v1 import ff_paramstest_from_auto_result
                tmpl_text = Path(tmpl_path).read_text()   # out_path may be tmpl_path
                ff_paramstest_from_auto_result(self._result, tmpl_path, out_path)
                # Template's grid/shifts/residual-map/ImTransOpt lines replaced
                # by the calibration's (see the helper).
                finish_template_paramstest(self._result, out_path, sidecars=side,
                                           template_text=tmpl_text)
                mode = "from template"
            else:
                from midas_gui.helpers import write_standalone_paramstest, geometry_file_keys
                write_standalone_paramstest(
                    self._result, out_path,
                    extra=geometry_file_keys(self._result, sidecars=side))
                mode = "standalone"
            self._log.append(f"paramstest.txt saved ({mode}): {out_path}")
            if not self._agent_mode:
                QtWidgets.QMessageBox.information(
                    self, "Saved",
                    f"paramstest.txt saved ({mode}):\n{out_path}" + self._sidecar_note(side))
        except Exception as e:
            import traceback
            self._log.append(f"Save paramstest error:\n{traceback.format_exc()}")
            if self._agent_mode:
                raise
            QtWidgets.QMessageBox.critical(self, "Save failed", str(e))

    def get_result(self):
        return self._result

    # ── GUI state (Save/Load GUI State) ─────────────────────────────
    def _state_widgets(self) -> dict:
        return {
            "pipeline": self._pipeline,
            "wl": self._wl,
            "cal": self._cal,
            "dsp_custom_ed": self._dsp_custom_ed,
            "pxY": self._pxY,
            "pxZ_check": self._pxZ_check,
            "pxZ_spin": self._pxZ_spin,
            "flip_y": self._flip_y,
            "flip_z": self._flip_z,
            "transp": self._transp,
            "thr_check": self._thr_check,
            "proj_skip": self._proj_skip,
            "proj_nframes": self._proj_nframes,
            "proj_method_max": self._proj_method["max"],
            "proj_method_sum": self._proj_method["sum"],
            "proj_method_mean": self._proj_method["mean"],
            "manual_seed_check": self._manual_seed_check,   # derived bulk on/off — see _on_seed_enable_changed
            "seed_en_bc": self._seed_en_bc,
            "seed_en_lsd": self._seed_en_lsd,
            "seed_en_tx": self._seed_en_tx,
            "seed_en_ty": self._seed_en_ty,
            "seed_en_tz": self._seed_en_tz,
            "seed_en_dist": self._seed_en_dist,
            "seed_bcy": self._seed_bcy,
            "seed_bcz": self._seed_bcz,
            "seed_lsd": self._seed_lsd,
            "seed_tx": self._seed_tx,
            "seed_ty": self._seed_ty,
            "seed_tz": self._seed_tz,
            "feedback_check": self._feedback_check,
            "limits_hard_cap": self._hard_cap,
            "ref_lsd": self._ref_lsd,
            "ref_bc": self._ref_bc,
            "ref_ty": self._ref_ty,
            "ref_tz": self._ref_tz,
            "ref_tx": self._ref_tx,
            "ref_wl": self._ref_wl,
            "ref_dist": self._ref_dist,
            "build_rc": self._build_rc,
            "n_iter": self._n_iter,
            "lm_iter": self._lm_iter,
            "device": self._device,
            "out_ed": self._out_ed,
            "pn_y": self._pn_y,
            "pn_z": self._pn_z,
            "ps_y": self._ps_y,
            "ps_z": self._ps_z,
            "pg_y": self._pg_y,
            "pg_z": self._pg_z,
            "panel_grp": self._panel_grp,
            "panel_preset": self._panel_preset,
            "panel_shift": self._panel_shift,
            "panel_rot": self._panel_rot,
            "panel_rounds": self._panel_rounds,
            "panel_fix_id": self._panel_fix,
            "fit_eta_bin": self._fit_eta_bin,
            "show_rings_check": self._show_rings_check,
            "cal_r_bin": self._cal_r_bin,
            "cal_eta_bin": self._cal_eta_bin,
            "cal_azim": self._cal_azim,
            **{f"limit_{n}_on": cb for n, (cb, _s, _c) in self._limit_widgets.items()},
            **{f"limit_{n}_val": sp for n, (_cb, sp, _c) in self._limit_widgets.items()},
            **{f"limit_{n}_unit": co for n, (_cb, _s, co) in self._limit_widgets.items()},
        }

    def get_state(self, sidecar_stem: Optional[str] = None) -> dict:
        """``sidecar_stem`` (if given) is the state file's path without its
        extension. A fitted result is embedded in the returned state (under
        ``"result"``, via ``project.sanitize_result_dict``) so ``set_state()``
        can restore the rings/param grid/Save-button state without
        re-running Fit — and is also, best-effort, written out to
        ``<sidecar_stem>_calibration.json`` as an external-facing record."""
        state = {"fields": widgets_to_dict(self._state_widgets()),
                 "loader": self._loader.get_state(),
                 "img_view": self._img_view.display_state(),
                 "img_picks": self._img_view.pick_state(),
                 # Threshold curve points — "thr_check" (in "fields") is only
                 # the on/off tick; the curve itself has no widget of its own.
                 "thr_points": self._thr_editor.pick_state(),
                 "cake_view": self._cake_view.display_state(),
                 "hydra": {"active_mode": self._mode_ribbon.mode(),
                           "page": self._hydra_page.get_state()},
                 # Both remembered Refine sets, not just the live checkboxes —
                 # otherwise reloading a project saved on an AgBH calibrant
                 # would lose the crystalline flags entirely (and vice versa).
                 "refine_modes": {"xtal": self._refine_state_xtal,
                                   "dsp": self._refine_state_dsp},
                 # Same reasoning for the limit rows, which are likewise
                 # remembered per calibrant kind.
                 "limit_modes": {"xtal": self._limit_state_xtal,
                                  "dsp": self._limit_state_dsp},
                 # Distortion seed *values* — "seed_en_dist" (in "fields") is
                 # just the on/off tick; this is the {coeff: value} dict it
                 # gates, which has no widget of its own. Restoring a result
                 # (below) overwrites this with the result's own distortion,
                 # so this only matters when there's no result yet.
                 "seed_dist": dict(self._seed_dist),
                 # Which of the fifteen distortion harmonics are selected.
                 # Same reasoning as "seed_dist": "ref_dist" (in "fields") is
                 # only the on/off tick, and the set it gates has no widget of
                 # its own — so without this a reopened project came back
                 # refining all 15 whatever the user had picked.
                 "dist_coeffs": sorted(self._dist_coeffs),
                 # Ring numbers unticked under "Rings…" — no widget of its own.
                 "rings_excluded": list(self._rings_excluded),
                 "result": project.sanitize_result_dict(self._result)}
        if self._result is not None and sidecar_stem:
            try:
                import json
                d = {k: v for k, v in vars(self._result).items()
                     if not k.startswith("_") and not hasattr(v, "numpy")}
                d.pop("residual_corr_map", None); d.pop("iter_history", None)
                Path(f"{sidecar_stem}_calibration.json").write_text(
                    json.dumps(d, indent=2, default=str))
            except Exception:
                pass
        return state

    def set_state(self, state: dict, sidecar_stem: Optional[str] = None) -> None:
        self._restoring_state = True
        try:
            self._set_state(state, sidecar_stem)
        finally:
            self._restoring_state = False

    def _set_state(self, state: dict, sidecar_stem: Optional[str] = None) -> None:
        fields = dict(state.get("fields", {}))
        if "pipeline" in fields:
            fields["pipeline"] = restored_pipeline_label(fields["pipeline"])
        apply_dict_to_widgets(self._state_widgets(), fields)
        # The restore re-showed every child of the Multi-panel card; the size
        # note then decides for itself whether it is needed.
        self._update_panel_size_note()
        # apply_dict_to_widgets restores "thr_check" with signals blocked, so
        # the threshold editor's editable/visual state never resyncs on its
        # own — do it explicitly (its actual points are restored below, once
        # the loader has finished re-deriving fresh-image defaults).
        self._on_threshold_toggled(self._thr_check.isChecked())
        # Signals are blocked during that too, so nothing recomputed the rows.
        self._param_table.sync_status()
        # A restored working directory is the user's stored choice, so it is
        # never silently rewritten to the current default — but it can have
        # gone stale (project opened on a host without that mount), and
        # finding that out at Run time is worse than at open time.
        restored_wd = self._out_ed.text().strip()
        if restored_wd:
            reason = check_output_dir_writable(restored_wd)
            if reason:
                self._log.append(
                    f"[calibrate] Warning: restored working directory — {reason}")
        if "seed_en_bc" not in fields and self._manual_seed_check.isChecked():
            # A project saved before the per-parameter seed panel existed:
            # "Use manual seed" meant BC+Lsd+tilts all together, so reproduce
            # that exactly rather than silently seeding nothing.
            self._enable_seed(BC=True, Lsd=True, tx=True, ty=True, tz=True)
        else:
            self._on_seed_enable_changed()   # resync the derived master tri-state
        self._update_limits_label()
        dist_coeffs = state.get("dist_coeffs")
        if dist_coeffs is not None:            # absent in pre-2026-09 projects
            self._dist_coeffs = set(dist_coeffs)
        # Unconditional, even when the key is absent: apply_dict_to_widgets
        # restores "ref_dist" with signals blocked, so the checkbox's own
        # "Distortion (n/15)" caption — which only _update_dist_label writes —
        # would otherwise keep whatever the freshly built tab defaulted to and
        # contradict the tick right next to it.
        self._update_dist_label()
        # Absent in older projects -> every ring, the old behaviour.
        self._rings_excluded = sorted(
            int(r) for r in (state.get("rings_excluded") or ()))
        modes = state.get("refine_modes") or {}
        if isinstance(modes.get("xtal"), dict):
            self._refine_state_xtal = dict(modes["xtal"])
        if isinstance(modes.get("dsp"), dict):
            self._refine_state_dsp = dict(modes["dsp"])
        # The live checkboxes were just restored from "fields" and already
        # belong to the saved calibrant, so pin the mode first — otherwise
        # _on_calibrant_changed would treat this as a transition, file them
        # under the wrong mode, and overwrite them with the other one's set.
        limits = state.get("limit_modes") or {}
        if isinstance(limits.get("xtal"), dict):
            self._limit_state_xtal = dict(limits["xtal"])
        if isinstance(limits.get("dsp"), dict):
            self._limit_state_dsp = dict(limits["dsp"])
        self._refine_mode_is_dsp = is_dspacing_calibrant(self._cal.currentText())
        # The limits column cannot be pinned the same way. _sync_limits_mode
        # *shapes* the card as well as filling it — which rows exist, the
        # header wording, whether the tilt window spans ty+tz — and pinning
        # the mode made it early-return, so a project saved on AgBH opened
        # wearing the crystalline card it was built with: no tx/tz/BC_z
        # windows to edit, a Distortion row the manual fit ignores, and a
        # footer quoting backend tolerances that fit never sees.
        #
        # Instead park the just-restored live rows in this calibrant kind's
        # bucket and leave the mode unset, so the sync below runs for its
        # layout pass and then re-applies exactly those rows. The other
        # kind's bucket keeps the stash restored from "limit_modes" above.
        if self._refine_mode_is_dsp:
            self._limit_state_dsp = self._limits
        else:
            self._limit_state_xtal = self._limits
        self._limits_mode_is_dsp = None
        self._on_calibrant_changed(self._cal.currentText())
        self._sync_seed_steps()
        self._loader.set_state(state.get("loader") or {})
        self._img_view.set_display_state(state.get("img_view"))
        self._origin_btn.sync()
        self._img_view.set_pick_state(state.get("img_picks"))
        self._thr_editor.set_pick_state(state.get("thr_points"))
        self._cake_view.set_display_state(state.get("cake_view"))
        hydra_state = state.get("hydra") or {}
        self._mode_ribbon.set_mode(hydra_state.get("active_mode", "single"))
        self._hydra_page.set_state(hydra_state.get("page") or {})
        # Restored first so it's in place even with no "result" below (a
        # project saved before a first fit, with only a manually-typed seed);
        # _display_stored_result overwrites it from the actual result when
        # one exists, which is the more authoritative source.
        seed_dist = state.get("seed_dist")
        if seed_dist:
            self._seed_dist = dict(seed_dist)
            self._update_seed_dist_label()
        result_state = state.get("result")
        if result_state:
            self._display_stored_result(project.calibration_namespace(result_state),
                                         reintegrate_if_missing=False)

    # ── File > Open Project… ─────────────────────────────────────────

    def _display_stored_result(self, result, results_arrays: Optional[dict] = None,
                                reintegrate_if_missing: bool = True) -> None:
        """Redraw rings + the radial profile/cake for a result recovered
        from a project attempt — same visual effects as a live Fit's
        ``_on_done``, without re-running Fit. When ``results_arrays`` (the
        attempt's embedded cake/profile, see
        ``project.read_calib_attempt_results``) is available, the plots are
        populated directly from it — no recompute needed. Otherwise, falls
        back to live re-integration if an image happens to be loaded, unless
        ``reintegrate_if_missing`` is False (``set_state()`` passes False —
        a generic project/session reload must not silently kick off a
        long-running background integration; see ``_apply_workspace_state``'s
        "long-running pipelines are not re-run" contract). Best-effort per
        step so a partially-available result (e.g. the source image no
        longer on disk) still shows whatever it can."""
        self._result = result
        # The seed spin boxes come back from "fields", but the distortion
        # *values* dict has no widget of its own to be restored into — so
        # without this, re-running the fit from a reloaded project would
        # seed it with no coefficients, quietly discarding the harmonics
        # the stored result was refined with. ``_enable_seed`` never
        # unticks, so this only ever turns Distortion seeding on to match,
        # never overrides an explicit off left over from "fields".
        self._seed_dist = dict(getattr(result, "distortion", {}) or {})
        if self._seed_dist:
            self._enable_seed(Distortion=True)
        self._update_seed_dist_label()
        try:
            self._populate_param_grid(paramstest_pairs(result))
            self._to_view_btn.setEnabled(True)
            self._save_json_btn.setEnabled(True)
            self._save_ps_btn.setEnabled(True)
        except Exception:
            pass
        self._refresh_panel_shifts_tab(result)
        try:
            self._draw_rings(result)
        except Exception:
            pass
        if results_arrays and results_arrays.get("profile") is not None:
            try:
                self._bot_tabs.setCurrentWidget(self._prof_view)
                self._prof_view.set_profile(
                    results_arrays["r_axis_px"], results_arrays["profile"],
                    wavelength_A=results_arrays.get("wavelength_A"),
                    lsd_um=results_arrays.get("lsd_um"), px_um=results_arrays.get("px_um"))
                if results_arrays.get("cake_2d") is not None:
                    self._cake_view.set_cake(
                        results_arrays["cake_2d"], results_arrays["r_axis_px"],
                        results_arrays["eta_axis_deg"])
                radii = _predict_ring_radii(result)
                if results_arrays.get("cake_2d") is not None and radii:
                    ring_grid, kept_radii = ring_azimuth_residual(
                        results_arrays["cake_2d"], results_arrays["r_axis_px"], radii)
                    self._resid_cake_view.set_data(
                        results_arrays.get("resid_cake"), ring_grid, kept_radii,
                        results_arrays["r_axis_px"], results_arrays["eta_axis_deg"],
                        profile=results_arrays["profile"], all_ring_radii_px=radii)
                else:
                    self._resid_cake_view.clear()
                self._prof_view.set_ring_markers(
                    [{"radii": radii, "color": "#f0c060"}],
                    results_arrays.get("lsd_um"), results_arrays.get("px_um"),
                    results_arrays.get("wavelength_A"))
            except Exception:
                pass
        elif reintegrate_if_missing and self._image is not None:
            self._bot_tabs.setCurrentWidget(self._prof_view)
            try:
                self._run_integration(result)
            except Exception:
                pass

    def apply_project_calibration(self, attempts: dict, *,
                                  restore_fields: bool = True) -> None:
        """``attempts`` maps panel key (``"single"`` or ``"ge1"``..``"ge4"``)
        to that panel's calibration-attempt metadata (``project.read_attempt``)
        — called after File > Open Project… when the user opts to populate
        this tab. Reuses ``set_state()``'s existing field-restore machinery
        (widget keys are shared across the single-detector tab, the Hydra
        page's shared recipe, and a Hydra panel card's seed fields — see
        ``project.calib_attempt_gui_fields``), and switches the mode ribbon
        to match what was found.

        ``restore_fields=False`` restores only the fitted results, leaving
        every input widget alone. File ▸ Open Project… passes it when the
        Calibrate tab's GUI Workspace was restored in the same action: the
        workspace holds all the same fields and is strictly newer (saved at
        Ctrl+S, whereas the attempt was recorded when the fit ran), so
        replaying the attempt over it only reverts the user's later edits —
        the Distortion tick being the case that surfaced it. What the
        attempt still has that the workspace doesn't is the embedded
        cake/profile arrays and the materialized panel shifts, which is why
        the result half runs either way.
        """
        if not attempts:
            return
        single_meta = attempts.get("single")
        hydra_metas = {k: v for k, v in attempts.items() if k != "single"}
        state = {}
        if single_meta is not None:
            state["fields"] = project.calib_attempt_gui_fields(single_meta)
            state["loader"] = project.calib_attempt_loader_state(single_meta)
            # The tick alone says only *that* distortion was refined; without
            # the set it gates the replay silently widened a 3-coefficient fit
            # back out to all 15.
            coeffs = project.calib_attempt_dist_coeffs(single_meta)
            if coeffs is not None:
                state["dist_coeffs"] = coeffs
        if hydra_metas:
            cards, page_fields, anchor_path = {}, {}, None
            for panel_key, meta in sorted(hydra_metas.items()):
                fields = project.calib_attempt_gui_fields(meta)
                cards[int(panel_key[2:])] = fields
                page_fields = fields   # same recipe on every panel; last one wins
                if anchor_path is None:
                    anchor_path = project.calib_attempt_loader_state(meta).get("path")
            state["hydra"] = {"active_mode": "hydra",
                               "page": {"fields": page_fields, "cards": cards,
                                        "anchor_path": anchor_path}}
        elif single_meta is not None:
            state["hydra"] = {"active_mode": "single"}
        if restore_fields:
            self.set_state(state)

        if single_meta is not None and single_meta.get("result"):
            self._display_stored_result(
                project.calibration_namespace(single_meta["result"]),
                single_meta.get("_results_arrays"))
        for panel_key, meta in hydra_metas.items():
            if meta.get("result"):
                self._hydra_page.display_stored_result(
                    int(panel_key[2:]), project.calibration_namespace(meta["result"]),
                    meta.get("_results_arrays"))
