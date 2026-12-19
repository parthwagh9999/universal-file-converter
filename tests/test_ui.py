"""PySide6 offscreen GUI tests for redesigned UI: search, converter boxes, themes, DnD, adaptive options, and zero dead buttons."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QMetaMethod, QMimeData, QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QPushButton

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from app.config import AppConfig
from core.jobs import JobManager
from core.models import FormatCategory
from core.orchestrator import ConversionOrchestrator
from core.preferences import VALID_THEMES
from ui.icons import category_pixmap, ensure_qss_icons
from ui.main_window import MainWindow


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


@pytest.fixture()
def main_window(qapp: QApplication, tmp_path: Path):
    cfg = AppConfig(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    orch = ConversionOrchestrator(config=cfg, auto_discover=True)
    jm = JobManager(orch, max_workers=2)
    win = MainWindow(orchestrator=orch, job_manager=jm, config=cfg)
    win.show()
    qapp.processEvents()
    yield win
    win.close()
    qapp.processEvents()
    jm.shutdown(wait=True)
    from app.logging_setup import close_logging_handlers

    close_logging_handlers()


def _pump_until(qapp: QApplication, predicate, timeout_sec: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def test_all_screens_navigation_and_zero_dead_buttons(
    main_window: MainWindow,
    qapp: QApplication,
) -> None:
    expected_keys = [k for k, _, _ in MainWindow.NAV_ITEMS]
    assert len(expected_keys) == 9

    for key in expected_keys:
        main_window._nav_buttons[key].click()
        qapp.processEvents()
        assert main_window.stack.currentWidget() is main_window._pages[key]

    # Check zero dead buttons across the entire window
    dead_buttons: list[str] = []
    for btn in main_window.findChildren(QPushButton):
        if btn.menu() is not None:
            continue
        if isinstance(btn.parent(), QDialogButtonBox):
            continue
        if not btn.isSignalConnected(QMetaMethod.fromSignal(btn.clicked)):
            dead_buttons.append(f"{btn.objectName() or '<unnamed>'}: {btn.text()!r}")

    assert dead_buttons == [], f"Dead buttons without click handlers found: {dead_buttons}"


def test_all_six_themes_svg_icons_and_persistence(
    main_window: MainWindow,
    qapp: QApplication,
) -> None:
    assert set(main_window.theme_manager.theme_names) == set(VALID_THEMES)
    assert len(main_window.theme_manager.theme_names) == 6

    for theme_name in VALID_THEMES:
        main_window.set_theme(theme_name)
        qapp.processEvents()
        theme = main_window.theme_manager.current
        assert theme.name == theme_name
        assert main_window.orchestrator.preferences.get().theme == theme_name
        qss = qapp.styleSheet()
        assert len(qss) > 100
        assert "chevron.svg" in qss and "check.svg" in qss
        assert theme_name in main_window.theme_cycle_btn.text()

        icon_paths = ensure_qss_icons(theme.name, theme.text_secondary, theme.accent_text, theme.accent_text)
        for p_str in icon_paths.values():
            assert Path(p_str).is_file()

        pm = category_pixmap(FormatCategory.DOCUMENT, theme.accent, theme.accent_soft)
        assert not pm.isNull() and pm.width() > 0

    before = main_window.theme_manager.current.name
    main_window.theme_cycle_btn.click()
    qapp.processEvents()
    assert main_window.theme_manager.current.name != before


def test_global_search_category_pills_and_clickable_converter_boxes(
    main_window: MainWindow,
    qapp: QApplication,
) -> None:
    dash = main_window.dashboard_panel
    assert len(dash._converter_cards) >= 250
    assert len(dash._quick_cards) >= 8

    # Category pill filter: Images & RAW
    img_btn = next(b for b, cats in dash._cat_buttons if cats == (FormatCategory.IMAGE,))
    img_btn.click()
    qapp.processEvents()
    assert 0 < len(dash._visible_cards) < len(dash._converter_cards)
    assert all(c.spec.category == FormatCategory.IMAGE for c in dash._visible_cards)

    # Reset to All
    all_btn = next(b for b, cats in dash._cat_buttons if cats is None)
    all_btn.click()
    qapp.processEvents()
    assert len(dash._visible_cards) == len(dash._converter_cards)

    # Global search route query: "pdf to docx"
    dash.search_edit.setText("pdf to docx")
    dash._apply_search_and_category_filter()
    qapp.processEvents()
    visible_exts = {c.spec.extension for c in dash._visible_cards}
    assert "pdf" in visible_exts
    assert len(dash._visible_cards) < 20

    # Clicking a QuickRouteCard opens guided Convert flow
    pdf_docx_card = next(
        qc for qc in dash._quick_cards if qc.source_ext == "pdf" and qc.target_ext == "docx"
    )
    pdf_docx_card.route_clicked.emit(pdf_docx_card.source_ext, pdf_docx_card.target_ext)
    qapp.processEvents()
    assert main_window.stack.currentWidget() is main_window.conversion_panel
    assert not main_window.conversion_panel.guided_drop_card.isHidden()


def test_drag_and_drop_and_adaptive_options_visibility(
    main_window: MainWindow,
    qapp: QApplication,
    fixtures_manifest: dict[str, dict[str, Path]],
) -> None:
    png_path = fixtures_manifest["media"]["transparent_png"]
    pdf_path = fixtures_manifest["docs"]["pdf"]

    # Simulate dragEnterEvent + dropEvent on MainWindow with PNG
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(png_path))])
    drag_ev = QDragEnterEvent(QPoint(10, 10), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
    main_window.dragEnterEvent(drag_ev)
    assert drag_ev.isAccepted()

    drop_ev = QDropEvent(QPointF(10, 10), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
    main_window.dropEvent(drop_ev)
    assert drop_ev.isAccepted()

    loaded_ok = _pump_until(qapp, lambda: len(main_window._loaded_files) == 1)
    assert loaded_ok, "Dropped file did not finish background inspection in time"
    assert main_window._loaded_files[0] == png_path

    # Navigate to Convert & Options and verify adaptive groups for IMAGE
    main_window.navigate("convert")
    qapp.processEvents()
    cp = main_window.conversion_panel
    assert not cp.grp_image.isHidden()
    assert cp.grp_audio.isHidden()
    assert cp.grp_video.isHidden()
    assert cp.grp_3d.isHidden()

    # Clear and load PDF -> adaptive groups switch to DOCUMENT (when targeting a doc format)
    main_window.clear_loaded_files()
    main_window.add_paths([pdf_path], recursive=False)
    loaded_pdf = _pump_until(qapp, lambda: len(main_window._loaded_files) == 1)
    assert loaded_pdf
    main_window.navigate("convert")
    cp.select_target_ext("txt")
    qapp.processEvents()
    assert not cp.grp_doc.isHidden()
    assert cp.grp_image.isHidden()
    assert cp.grp_audio.isHidden()


def test_back_reset_custom_save_location_and_fresh_timestamp_save_as(
    main_window: MainWindow,
    qapp: QApplication,
    fixtures_manifest: dict[str, dict[str, Path]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timezone
    from PySide6.QtWidgets import QFileDialog, QMessageBox
    from core.models import ConversionResult, ConversionStatus

    cp = main_window.conversion_panel

    # 1. Recent timestamps by default + custom save location controls never locked
    assert cp.chk_preserve_ts.isChecked() is False
    assert cp.build_options().preserve_timestamps is False
    assert cp.output_dir_edit.isEnabled() is True
    assert cp.browse_out_btn.isEnabled() is True
    assert cp.chk_save_as.isEnabled() is True

    custom_dir = tmp_path / "custom_out"
    cp.output_dir_edit.setText(str(custom_dir))
    cp.output_dir_edit.textEdited.emit(str(custom_dir))
    qapp.processEvents()
    assert cp.same_dir_chk.isChecked() is False
    assert cp._resolve_output_dir(fixtures_manifest["docs"]["txt"]) == custom_dir

    # 2. Back button history navigation
    assert main_window.btn_back.isEnabled() is False
    main_window.navigate("explorer")
    main_window.navigate("convert")
    qapp.processEvents()
    assert main_window.stack.currentWidget() is cp
    assert main_window.btn_back.isEnabled() is True

    main_window.btn_back.click()
    qapp.processEvents()
    assert main_window.stack.currentWidget() is main_window.explorer_panel

    main_window.btn_back.click()
    qapp.processEvents()
    assert main_window.stack.currentWidget() is main_window.dashboard_panel

    # 3. Reset button clears loaded files, search text, and guided converter
    main_window.dashboard_panel.search_edit.setText("pdf")
    main_window.add_paths([fixtures_manifest["docs"]["txt"]], recursive=False)
    assert _pump_until(qapp, lambda: len(main_window._loaded_files) == 1)
    main_window.btn_reset_all.click()
    qapp.processEvents()
    assert main_window._loaded_files == []
    assert main_window.dashboard_panel.search_edit.text() == ""
    assert main_window.stack.currentWidget() is main_window.dashboard_panel

    # 4. ResultsPanel Save / Copy Converted File gives fresh current timestamp & remembers dir
    old_out = tmp_path / "old_converted.txt"
    old_out.write_text("converted payload", encoding="utf-8")
    old_epoch = datetime(2016, 1, 10, 8, 0, 0, tzinfo=timezone.utc).timestamp()
    os.utime(old_out, (old_epoch, old_epoch))

    res_obj = ConversionResult(
        success=True,
        status=ConversionStatus.COMPLETED,
        source_path=fixtures_manifest["docs"]["txt"],
        output_path=old_out,
        source_ext="txt",
        target_ext="txt",
    )
    main_window.results_panel.display_result(res_obj)
    save_dest = tmp_path / "saved_copy" / "fresh_copy.txt"
    save_dest.parent.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (str(save_dest), "")))
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))

    now_before = time.time() - 5.0
    main_window.results_panel.btn_save_converted.click()
    qapp.processEvents()
    assert save_dest.is_file()
    assert save_dest.stat().st_mtime >= now_before
    assert main_window.results_panel._last_save_dir == save_dest.parent


def test_startup_no_duplicate_engine_probes_and_batch_single_modal_guard(
    qapp: QApplication,
    fixtures_manifest: dict[str, dict[str, Path]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shutil
    from PySide6.QtWidgets import QDialog
    from core.engine_manager import EngineManager
    import ui.conversion_panel as cp_mod

    # 1. MainWindow + FormatExplorerPanel startup must NOT call engine_manager.refresh()
    EngineManager.shared()
    refresh_calls: list[bool] = []
    orig_refresh = EngineManager.refresh

    def _spy_refresh(self):
        refresh_calls.append(True)
        return orig_refresh(self)

    monkeypatch.setattr(EngineManager, "refresh", _spy_refresh)

    cfg = AppConfig(data_dir=tmp_path / "d", config_dir=tmp_path / "c")
    orch = ConversionOrchestrator(config=cfg, auto_discover=True)
    jm = JobManager(orch, max_workers=2)
    win = MainWindow(orchestrator=orch, job_manager=jm, config=cfg)
    try:
        qapp.processEvents()
        assert len(refresh_calls) == 0, f"Unexpected engine refresh() calls on startup: {len(refresh_calls)}"

        # 2. Batch conversion of 3 lossy PNG->JPG files pops PreflightWarningDialog AT MOST ONCE
        batch_in = tmp_path / "batch_png"
        batch_in.mkdir()
        files = []
        for i in range(3):
            p = batch_in / f"img_{i}.png"
            shutil.copyfile(fixtures_manifest["media"]["transparent_png"], p)
            files.append(p)

        win.add_paths(files, recursive=False)
        assert _pump_until(qapp, lambda: len(win._loaded_files) == 3)

        cp = win.conversion_panel
        cp.select_target_ext("jpg")
        cp.output_dir_edit.setText(str(tmp_path / "batch_out"))
        cp.output_dir_edit.textEdited.emit(str(tmp_path / "batch_out"))
        qapp.processEvents()

        dialog_opens = 0

        class _AcceptingPreflightDialog:
            def __init__(self, *args, **kwargs) -> None:
                nonlocal dialog_opens
                dialog_opens += 1

            def exec(self) -> int:
                return int(QDialog.DialogCode.Accepted)

        monkeypatch.setattr(cp_mod, "PreflightWarningDialog", _AcceptingPreflightDialog)

        queued_batches: list[list] = []
        cp.convert_jobs_requested.connect(lambda items: queued_batches.append(items))

        # Verify re-entrancy guard blocks when _is_executing is True
        cp._is_executing = True
        cp._execute_conversion(auto_navigate=False)
        assert len(queued_batches) == 0
        cp._is_executing = False

        # Normal batch run: 3 files -> 1 modal dialog, 3 queued jobs
        cp._execute_conversion(auto_navigate=False)
        qapp.processEvents()
        assert dialog_opens == 1, f"Expected 1 batch preflight dialog, got {dialog_opens}"
        assert len(queued_batches) == 1 and len(queued_batches[0]) == 3
    finally:
        win.close()
        qapp.processEvents()
        jm.shutdown(wait=True)
        from app.logging_setup import close_logging_handlers

        close_logging_handlers()


def test_single_top_level_window_invariant_across_filtering_and_conversion(
    main_window: MainWindow,
    qapp: QApplication,
    fixtures_manifest: dict[str, dict[str, Path]],
    tmp_path: Path,
) -> None:
    def _assert_only_main_window(stage: str) -> None:
        qapp.processEvents()
        visible_top = [w for w in qapp.topLevelWidgets() if w.isVisible()]
        assert visible_top == [main_window], (
            f"Extra top-level visible windows detected at {stage}: "
            f"{[(type(w).__name__, w.windowTitle()) for w in visible_top]}"
        )

    # 1. Startup
    _assert_only_main_window("startup")

    # 2. Dashboard search & category filtering (284+ ConverterCards & QuickRouteCards)
    dash = main_window.dashboard_panel
    dash.search_edit.setText("pdf")
    dash._apply_search_and_category_filter()
    _assert_only_main_window("dashboard search 'pdf'")

    dash.search_edit.clear()
    dash._apply_search_and_category_filter()
    _assert_only_main_window("dashboard search cleared")

    img_btn = next(b for b, cats in dash._cat_buttons if cats == (FormatCategory.IMAGE,))
    img_btn.click()
    _assert_only_main_window("dashboard category Images")

    all_btn = next(b for b, cats in dash._cat_buttons if cats is None)
    all_btn.click()
    _assert_only_main_window("dashboard category All")

    # 3. Loading a file and queueing a lossless conversion in ConversionPanel -> Queue -> Results
    png_path = fixtures_manifest["media"]["transparent_png"]
    main_window.add_paths([png_path], recursive=False)
    assert _pump_until(qapp, lambda: len(main_window._loaded_files) == 1)
    _assert_only_main_window("after loading file")

    main_window.navigate("convert")
    cp = main_window.conversion_panel
    cp.select_target_ext("tiff")
    cp.output_dir_edit.setText(str(tmp_path / "single_win_out"))
    cp.output_dir_edit.textEdited.emit(str(tmp_path / "single_win_out"))
    _assert_only_main_window("conversion panel configured")

    cp._execute_conversion(auto_navigate=True)
    assert _pump_until(
        qapp,
        lambda: any(
            j.status.value == "completed" for j in main_window.job_manager.list_jobs()
        ),
    )
    _assert_only_main_window("after conversion completed")
