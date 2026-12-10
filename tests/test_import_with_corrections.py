"""Importing another tab's Data brings its corrections too: Dark/Bright/
Background and the mask, when the source has them."""
import numpy as np
import pytest
import tifffile


@pytest.fixture(scope="module")
def app():
    QtWidgets = pytest.importorskip("PyQt5.QtWidgets")
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def _tif(path, value=1.0, shape=(32, 40)):
    tifffile.imwrite(str(path), np.full(shape, value, dtype=np.float32))
    return str(path)


def _pair(app):
    from midas_gui.data_bridge import DataSourceRegistry
    from midas_gui.widgets import DataLoaderPanel
    reg = DataSourceRegistry()
    viewer, cal = DataLoaderPanel(), DataLoaderPanel()
    viewer.bind_registry(reg, "Data Viewer")
    cal.bind_registry(reg, "Calibrate")
    return reg, viewer, cal


def _data_desc(reg, cal, label="Data Viewer"):
    return next(d for d in reg.available(exclude=cal, field="data")
                if d["label"] == label)


def test_import_brings_dark_bright_background_and_mask(app, tmp_path):
    reg, viewer, cal = _pair(app)
    viewer.set_path(_tif(tmp_path / "ceo2.tif", 100.0))
    viewer._dark_sel.setChecked(True)
    viewer._dark_sel._apply_imported_source(
        {"kind": "path", "path": _tif(tmp_path / "dark.tif", 5.0)})
    viewer._bg_sel.setChecked(True)
    viewer._bg_sel._apply_imported_source(
        {"kind": "path", "path": _tif(tmp_path / "bg.tif", 2.0)})
    viewer._bg_sel._scale.setValue(0.5)
    m = np.zeros((32, 40), np.uint8); m[3:6, 4:9] = 1
    tifffile.imwrite(str(tmp_path / "mask.tif"), m)
    viewer.add_mask_file(str(tmp_path / "mask.tif"))
    viewer.set_tab1_mask(np.eye(32, 40, dtype=bool))

    cal._apply_imported_source(_data_desc(reg, cal))

    assert cal._raw_source() == str(tmp_path / "ceo2.tif")
    assert cal._dark_sel.isChecked()
    assert cal._dark_sel._raw_source() == str(tmp_path / "dark.tif")
    assert cal._bg_sel.isChecked()
    assert cal._bg_sel.get_scale() == pytest.approx(0.5)
    assert not cal._bright_sel.isChecked()        # the source has none
    assert np.array_equal(cal.composite_mask(), viewer.composite_mask())
    assert "Also imported: dark, background, mask" in cal._info.text()


def test_fields_the_source_lacks_keep_the_targets_own(app, tmp_path):
    reg, viewer, cal = _pair(app)
    viewer.set_path(_tif(tmp_path / "a.tif"))
    cal._dark_sel.setChecked(True)
    cal._dark_sel._apply_imported_source(
        {"kind": "path", "path": _tif(tmp_path / "mydark.tif", 3.0)})
    cal.add_mask_file(_tif(tmp_path / "mymask.tif", 1.0))

    cal._apply_imported_source(_data_desc(reg, cal))

    assert cal._dark_sel._raw_source() == str(tmp_path / "mydark.tif")
    assert cal._mask_sel.has_sources()            # no source mask: kept


def test_source_mask_replaces_the_targets_files(app, tmp_path):
    reg, viewer, cal = _pair(app)
    viewer.set_path(_tif(tmp_path / "a.tif"))
    viewer.add_mask_file(_tif(tmp_path / "theirs.tif", 1.0))
    cal.add_mask_file(_tif(tmp_path / "mine.tif", 1.0))
    cal._apply_imported_source(_data_desc(reg, cal))
    paths = [e["path"] for e in cal._mask_sel._sources]
    assert paths == [str(tmp_path / "theirs.tif")]


def test_mask_card_has_its_own_import_menu(app, tmp_path):
    reg, viewer, cal = _pair(app)
    viewer.add_mask_file(_tif(tmp_path / "theirs.tif", 1.0))
    assert cal._mask_sel._import_btn.isVisibleTo(cal) or not cal.isVisible()
    cal._mask_sel._populate_import_menu()
    acts = [a for a in cal._mask_sel._import_menu.actions() if a.isEnabled()]
    assert len(acts) == 1 and "Data Viewer" in acts[0].text()
    acts[0].trigger()
    assert [e["path"] for e in cal._mask_sel._sources] == [str(tmp_path / "theirs.tif")]
    # Its own mask is never offered back to itself.
    viewer._mask_sel._populate_import_menu()
    own = [a.text() for a in viewer._mask_sel._import_menu.actions() if a.isEnabled()]
    assert all("Data Viewer" not in t for t in own)


def test_hydra_import_brings_per_panel_masks(app, tmp_path):
    from midas_gui.data_bridge import DataSourceRegistry
    from midas_gui.hydra_widgets import HydraLoaderPanel
    reg = DataSourceRegistry()
    src, dst = HydraLoaderPanel(masks=True), HydraLoaderPanel(masks=True)
    src.bind_registry(reg, "Data Viewer (Hydra)")
    dst.bind_registry(reg, "Calibrate (Hydra)")
    src._path_ed.setText(str(tmp_path / "scan_ge1.h5"))
    src._mask_sels[2].add_file_source(_tif(tmp_path / "ge2_mask.tif", 1.0))
    desc = next(d for d in reg.available(exclude=dst, field="data"))
    dst._apply_imported_source(desc)
    assert [e["path"] for e in dst._mask_sels[2]._sources] == [str(tmp_path / "ge2_mask.tif")]
    assert not dst._mask_sels[1].has_sources()
