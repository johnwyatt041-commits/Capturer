# -*- coding: utf-8 -*-
"""P0 回归与验收测试（纯合成数据，不接触用户真实配置、截图或外部网络）。"""
import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QPoint, QRect, Qt
from PyQt5.QtGui import QColor, QFont, QImage, QPainter, QPixmap
from PyQt5.QtWidgets import QApplication, QMessageBox, QWidget

import capture
import installer
import pin_drawer
import text_drawer
import updater


_QAPP = None


def _ensure_qapp():
    global _QAPP
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    _QAPP = app
    return app


def _make_text_pixmap(text="SECRET_12345", w=360, h=110):
    import cv2
    import numpy as np
    arr = np.full((h, w, 3), 255, dtype=np.uint8)
    cv2.putText(arr, text, (16, int(h * 0.65)), cv2.FONT_HERSHEY_SIMPLEX, 1.1, (10, 10, 10), 3, cv2.LINE_AA)
    qimg = QImage(arr.data, w, h, w * 3, QImage.Format_RGB888).copy()
    return QPixmap.fromImage(qimg)


def _has_dark_text_pixels(img, rect=None):
    if rect is None:
        rect = img.rect()
    dark = 0
    for y in range(rect.top(), rect.bottom() + 1, 2):
        for x in range(rect.left(), rect.right() + 1, 2):
            c = img.pixelColor(x, y)
            if c.red() < 80 and c.green() < 80 and c.blue() < 80:
                dark += 1
    return dark


import inspect
import types


class _MethodHost:
    """将目标类方法绑定到纯 Python 对象，避免 PyQt QWidget.__new__ 未走 sip 初始化触发崩溃。"""
    def __init__(self, cls, **attrs):
        self._cls = cls
        self.__dict__.update(attrs)

    def __getattr__(self, name):
        for base in self._cls.__mro__:
            if name in base.__dict__:
                raw = base.__dict__[name]
                if isinstance(raw, staticmethod):
                    return raw.__func__
                if isinstance(raw, classmethod):
                    return raw.__get__(None, self._cls)
                if callable(raw):
                    return types.MethodType(raw, self)
                return raw
        raise AttributeError(name)


def _make_fake_tool_for_ocr(pix):
    tool = _MethodHost(
        capture.ScreenshotTool,
        parent_tool=None,
        state="EDITING",
        original_screen=pix,
        selection_rect=QRect(0, 0, pix.width(), pix.height()),
        edits=[],
        _rotated_base_pixmap=None,
        _rotation_preview_pixmap=None,
        _ocr_doc=None,
        _ocr_doc_key=None,
        _ocr_doc_image=None,
        _ocr_generation=0,
        _ocr_running=False,
        _ocr_waiters=[],
        _auto_ocr_pending=False,
        _text_ocr_hint="",
        commit_text_edit=lambda: None,
        has_pending_rotation_preview=lambda: False,
        hide_app=lambda keep_history=False: None,
        update=lambda: None,
        update_toolbar_positions=lambda: None,
        update_undo_redo_states=lambda: None,
        _schedule_auto_text_ocr=lambda: None,
        _reset_text_selection_state=lambda: None,
    )
    tool.root_tool = tool
    return tool


class TestP0Item1OcrMaskingAndNetwork(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_qapp()

    def test_masking_enters_all_ocr_paths_and_invalidates_digest(self):
        pix = _make_text_pixmap("TOKEN_9876")
        tool = _make_fake_tool_for_ocr(pix)
        base_img = tool._current_capture_image(include_annotations=False)
        base_digest = tool._image_digest(base_img)
        self.assertGreater(_has_dark_text_pixels(base_img), 50)

        # 1) 实心矩形遮挡
        tool.edits = [{
            "type": "RECT_ELLIPSE",
            "kind": "rect",
            "fillMode": "fill",
            "strokeColor": QColor(255, 255, 255),
            "fillColor": QColor(255, 255, 255),
            "strokeWidth": 2,
            "cornerRadius": 0,
            "p1": QPoint(0, 0),
            "p2": QPoint(pix.width(), pix.height()),
            "temp": False,
        }]
        solid_img = tool._current_capture_image(include_annotations=False)
        self.assertEqual(_has_dark_text_pixels(solid_img), 0)
        self.assertNotEqual(tool._image_digest(solid_img), base_digest)

        # 验证 F2 activate_ocr 传递合成图而非原图
        captured = {}
        tool.start_quick_ocr_session = lambda rect, sub_pix: captured.setdefault("pix", sub_pix)
        tool.activate_ocr()
        self.assertIn("pix", captured)
        self.assertEqual(_has_dark_text_pixels(captured["pix"].toImage()), 0)

        # 验证局部框选 OCR 也走合成图
        sub_crop = tool._crop_composited_selection(QRect(20, 15, 260, 70))
        self.assertEqual(_has_dark_text_pixels(sub_crop.toImage()), 0)

        # 2) 马赛克遮挡
        tool.edits = [{
            "type": "MOSAIC_BLUR",
            "mode": "mosaic",
            "size": 24,
            "brushSize": 60,
            "points": [QPoint(x, 50) for x in range(10, 310, 15)],
            "temp": False,
        }]
        mosaic_img = tool._current_capture_image(include_annotations=False)
        self.assertNotEqual(tool._image_digest(mosaic_img), base_digest)

        # 3) 高斯模糊遮挡
        tool.edits = [{
            "type": "BLUR_STROKE",
            "mode": "blur",
            "size": 24,
            "brushSize": 60,
            "points": [QPoint(x, 50) for x in range(10, 310, 15)],
            "temp": False,
        }]
        blur_img = tool._current_capture_image(include_annotations=False)
        self.assertNotEqual(tool._image_digest(blur_img), base_digest)

        # 4) 撤销/重做必须失效缓存
        tool._ocr_doc = object()
        tool._ocr_doc_key = base_digest
        tool._restore_state({
            "edits": [],
            "selection_rect": QRect(0, 0, pix.width(), pix.height()),
            "rotated_base_pixmap": None,
        })
        self.assertIsNone(tool._ocr_doc)
        self.assertIsNone(tool._ocr_doc_key)

    def test_local_ocr_dialog_makes_zero_network_requests(self):
        app = _ensure_qapp()
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("本地取字不允许自动联网")) as mocked_open:
            dlg = capture.OcrResultDialog("Hello Local OCR 12345", None, auto_translate=False)
            deadline = time.time() + 0.25
            while time.time() < deadline:
                app.processEvents()
                time.sleep(0.01)
            # 编辑源文本也不应自动联网
            dlg.source_edit.setPlainText("Edited local text")
            app.processEvents()
            self.assertFalse(dlg.debounce_timer.isActive())
            self.assertEqual(mocked_open.call_count, 0)
            dlg.close()

    def test_rapidocr_local_run_has_zero_network_and_respects_solid_mask(self):
        pix = _make_text_pixmap("HELLO 2026", w=360, h=110)
        tool = _make_fake_tool_for_ocr(pix)
        raw_img = tool._current_capture_image()
        tool.edits = [{
            "type": "RECT_ELLIPSE",
            "kind": "rect",
            "fillMode": "fill",
            "strokeColor": QColor(255, 255, 255),
            "fillColor": QColor(255, 255, 255),
            "strokeWidth": 2,
            "cornerRadius": 0,
            "p1": QPoint(0, 0),
            "p2": QPoint(pix.width(), pix.height()),
            "temp": False,
        }]
        masked_img = tool._current_capture_image()

        raw_out = []
        masked_out = []
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("纯本地 OCR 不允许联网")):
            w_raw = capture.OcrWorker(raw_img, use_ai=False, fast=True)
            w_raw.ocr_done.connect(raw_out.append)
            w_raw.run()

            w_masked = capture.OcrWorker(masked_img, use_ai=False, fast=True)
            w_masked.ocr_done.connect(masked_out.append)
            w_masked.run()

        self.assertTrue(raw_out and "2026" in raw_out[0], f"raw OCR output unexpected: {raw_out}")
        self.assertTrue(masked_out and "2026" not in masked_out[0], f"masked OCR leaked text: {masked_out}")


class TestP0Item2ScreenRecorderLifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_qapp()

    def test_stop_before_encoder_init_is_not_overwritten(self):
        thread = capture.ScreenRecorderThread(QRect(0, 0, 128, 128), quality_key="standard")
        thread.stop()
        self.assertTrue(thread.is_stop_requested())

        finished_events = []
        thread.recording_finished.connect(finished_events.append)
        # 在线程内直接运行 run() 模拟启动瞬间即被停止
        thread.run()
        self.assertFalse(thread.is_running)
        self.assertEqual(thread.frame_count, 0)
        self.assertEqual(finished_events, [])

    def test_cancel_during_encoder_init_releases_writer_and_cleans_temp(self):
        tmp_dir = tempfile.mkdtemp(prefix="cap_rec_test_")
        try:
            class FakeWriter:
                def __init__(self, path):
                    self.path = path
                    self.released = False
                    with open(path, "wb") as f:
                        f.write(b"fakevideo")
                def isOpened(self):
                    return True
                def write(self, _frame):
                    pass
                def release(self):
                    self.released = True

            writers = []
            thread = capture.ScreenRecorderThread(QRect(0, 0, 128, 128), quality_key="standard")

            def _fake_vw(path, *_args):
                w = FakeWriter(path)
                writers.append(w)
                # 模拟编码器刚打开时收到取消信号
                thread.cancel()
                return w

            with mock.patch.object(capture, "REC_TEMP_FOLDER", tmp_dir), \
                 mock.patch.object(capture.cv2, "VideoWriter", side_effect=_fake_vw):
                thread.run()

            self.assertEqual(len(writers), 1)
            self.assertTrue(writers[0].released)
            self.assertFalse(os.path.exists(writers[0].path))
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_esc_with_recorded_content_stops_instead_of_discarding(self):
        fake_thread = mock.MagicMock()
        fake_thread.frame_count = 42
        fake_thread.duration = 1.4
        fake_thread.isRunning.return_value = True
        stopped = []
        cancelled = []
        tool = _MethodHost(
            capture.ScreenshotTool,
            recording_thread=fake_thread,
            _on_stop_record=lambda: stopped.append(True),
            _on_cancel_record=lambda **kw: cancelled.append(kw),
        )

        tool._on_record_esc()
        self.assertEqual(stopped, [True])
        self.assertEqual(cancelled, [])


class TestP0Item3InstallerAndUpdater(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="cap_upd_test_")
        self.install_dir = os.path.join(self.tmp_dir, "install")
        os.makedirs(self.install_dir, exist_ok=True)
        # 用真实 Windows PE 可执行程序构造"原可用旧版本"
        self.good_pe = r"C:\Windows\System32\where.exe"
        self.fail_pe = r"C:\Windows\System32\findstr.exe"  # 无参数运行立即退出码 1
        self.target_exe = os.path.join(self.install_dir, "Capture.exe")
        shutil.copy2(self.good_pe, self.target_exe)
        self.marker_file = os.path.join(self.install_dir, "version_marker.txt")
        with open(self.marker_file, "w", encoding="utf-8") as f:
            f.write("old-working-version")
        self.old_exe_sha = updater.sha256_file(self.target_exe)

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _make_zip_pkg(self, name, files_map):
        zp = os.path.join(self.tmp_dir, name)
        with zipfile.ZipFile(zp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for arc, data_or_path in files_map.items():
                if isinstance(data_or_path, str) and os.path.isfile(data_or_path):
                    zf.write(data_or_path, arc)
                else:
                    zf.writestr(arc, data_or_path)
        return zp

    def test_missing_sha256_stops_without_modifying_install(self):
        zp = self._make_zip_pkg("good.zip", {"Capture.exe": self.good_pe})
        with self.assertRaises(RuntimeError) as ctx:
            updater.apply_update(zp, self.target_exe, expected_sha256="", restart=False)
        self.assertIn("SHA256", str(ctx.exception))
        self.assertEqual(updater.sha256_file(self.target_exe), self.old_exe_sha)

        with self.assertRaises(RuntimeError):
            installer.download_release_zip(
                "https://github.com/johnwyatt041-commits/Capturer/releases/download/v1.0/Capture.zip",
                os.path.join(self.tmp_dir, "dl.zip"),
                expected_sha256="",
            )

    def test_bad_package_and_extension_mismatch_rejected(self):
        # 1) 假 .zip（非 zip 内容）
        fake_zip = os.path.join(self.tmp_dir, "bad.zip")
        with open(fake_zip, "wb") as f:
            f.write(b"not a zip file" * 200)
        sha = updater.sha256_file(fake_zip)
        with self.assertRaises(RuntimeError):
            updater.apply_update(fake_zip, self.target_exe, expected_sha256=sha)

        # 2) zip 包内缺少有效 PE 的 Capture.exe
        corrupt_exe_zip = self._make_zip_pkg("corrupt_exe.zip", {"Capture.exe": b"not a PE" * 300})
        sha2 = updater.sha256_file(corrupt_exe_zip)
        with self.assertRaises(RuntimeError):
            updater.apply_update(corrupt_exe_zip, self.target_exe, expected_sha256=sha2)

        # 3) ZipSlip 越界路径
        slip_zip = self._make_zip_pkg("slip.zip", {"../evil.txt": b"evil", "Capture.exe": self.good_pe})
        sha3 = updater.sha256_file(slip_zip)
        with self.assertRaises(RuntimeError):
            updater.apply_update(slip_zip, self.target_exe, expected_sha256=sha3)

        self.assertEqual(updater.sha256_file(self.target_exe), self.old_exe_sha)
        with open(self.marker_file, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "old-working-version")

    def test_new_version_launch_failure_rolls_back_to_old_version(self):
        # 包内 Capture.exe 为真实 PE，但无参启动后立即返回退出码 1（模拟新版崩溃/缺 DLL）
        fail_zip = self._make_zip_pkg(
            "fail_launch.zip",
            {
                "Capture.exe": self.fail_pe,
                "version_marker.txt": b"broken-new-version",
                "new_only.txt": b"should-be-removed",
            },
        )
        sha = updater.sha256_file(fail_zip)
        with self.assertRaises(RuntimeError) as ctx:
            updater.apply_update(fail_zip, self.target_exe, expected_sha256=sha, restart=True, verify_seconds=1.5)
        self.assertIn("回滚", str(ctx.exception))
        # 验证旧版可执行文件与标记文件完整回滚，新增文件已清理
        self.assertEqual(updater.sha256_file(self.target_exe), self.old_exe_sha)
        with open(self.marker_file, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "old-working-version")
        self.assertFalse(os.path.exists(os.path.join(self.install_dir, "new_only.txt")))

    def test_installer_cancel_before_commit_leaves_install_dir_untouched(self):
        zp = self._make_zip_pkg("ok.zip", {"Capture.exe": self.good_pe, "version_marker.txt": b"v2"})
        sha = updater.sha256_file(zp)
        cancel = threading.Event()
        cancel.set()
        commit_called = []
        with self.assertRaises(RuntimeError) as ctx:
            installer.install_zip_to_dir(
                zp, self.install_dir, expected_sha256=sha,
                cancel_flag=cancel, on_commit_start=lambda: commit_called.append(True),
            )
        self.assertIn("取消", str(ctx.exception))
        self.assertEqual(commit_called, [])
        with open(self.marker_file, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "old-working-version")

    def test_updater_spec_does_not_exclude_urllib(self):
        spec_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "Updater.spec")
        with open(spec_path, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertNotIn("'urllib'", content)
        self.assertNotIn('"urllib"', content)

    def test_extract_updater_from_zip_prefers_new_valid_pe(self):
        good_zip = self._make_zip_pkg(
            "with_updater.zip",
            {"Capture/Capture.exe": self.good_pe, "Capture/_internal/Updater.exe": self.good_pe},
        )
        out_exe = os.path.join(self.tmp_dir, "extracted_updater.exe")
        res = capture._extract_updater_from_zip(good_zip, out_exe)
        self.assertEqual(res, out_exe)
        self.assertTrue(os.path.isfile(out_exe))
        self.assertEqual(updater.sha256_file(out_exe), updater.sha256_file(self.good_pe))

        bad_zip = self._make_zip_pkg("bad_updater.zip", {"Capture/_internal/Updater.exe": b"not-a-pe" * 200})
        bad_out = os.path.join(self.tmp_dir, "bad_extracted_updater.exe")
        self.assertIsNone(capture._extract_updater_from_zip(bad_zip, bad_out))
        self.assertFalse(os.path.exists(bad_out))


class TestP0Item4PersistenceAndF3Sync(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_qapp()

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="cap_persist_test_")

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_history_does_not_evict_old_when_new_save_fails_and_syncs_f3(self):
        hist_dir = os.path.join(self.tmp_dir, "history")
        hist_idx = os.path.join(hist_dir, "history_index.json")
        ext_file = os.path.join(self.tmp_dir, "user_saved.png")
        with open(ext_file, "wb") as f:
            f.write(b"user-important-file")

        with mock.patch.object(capture, "HISTORY_DIR", hist_dir), \
             mock.patch.object(capture, "HISTORY_INDEX_FILE", hist_idx):
            mgr = capture.CaptureHistoryManager()
            mgr.max_items = 2
            p1 = _make_text_pixmap("ONE", 80, 40)
            p2 = _make_text_pixmap("TWO", 80, 40)
            p3 = _make_text_pixmap("THREE", 80, 40)
            it1 = mgr.add_capture(p1, "first")
            it2 = mgr.add_capture(p2, "second")
            self.assertIsNotNone(it1)
            self.assertIsNotNone(it2)

            # 模拟第 3 张写盘失败：绝不能淘汰 it1
            with mock.patch.object(capture, "_atomic_save_pixmap", return_value=(False, "disk full")):
                it3 = mgr.add_capture(p3, "third")
            self.assertIsNone(it3)
            self.assertEqual(len(mgr.items), 2)
            self.assertTrue(os.path.exists(it1["filepath"]))
            self.assertTrue(os.path.exists(it2["filepath"]))

            # 边界保护：绝不删 HISTORY_DIR 外的用户另存文件
            mgr._safe_remove_history_file(ext_file)
            self.assertTrue(os.path.exists(ext_file))

            # F3 内存历史同步清理 + 活跃贴图不受删历史破坏
            fake_tool = _MethodHost(
                capture.ScreenshotTool,
                parent_tool=None,
                capture_history=[],
            )
            fake_tool.root_tool = fake_tool
            mgr.register_delete_listener(fake_tool.purge_capture_history)

            active_pin = mock.MagicMock()
            fake_tool.add_to_capture_history(p1, pos=QPoint(0, 0), is_pinned=False, history_id=it1["id"])
            fake_tool.add_to_capture_history(p2, pos=QPoint(0, 0), is_pinned=True, pin_window=active_pin, history_id=it2["id"])
            self.assertEqual(len(fake_tool.capture_history), 2)

            self.assertTrue(mgr.delete_item(it1["id"]))
            self.assertEqual(len(fake_tool.capture_history), 1)
            self.assertEqual(fake_tool.capture_history[0]["history_id"], it2["id"])

            self.assertTrue(mgr.clear_all())
            self.assertEqual(len(fake_tool.capture_history), 0)
            # 活跃贴图未被关闭
            active_pin.close.assert_not_called()

    def test_pin_drawer_bidirectional_transfer_keeps_source_on_failure(self):
        drawer_dir = os.path.join(self.tmp_dir, "drawer")
        drawer_idx = os.path.join(drawer_dir, "drawer_index.json")
        with mock.patch.object(pin_drawer, "DRAWER_DIR", drawer_dir), \
             mock.patch.object(pin_drawer, "INDEX_FILE", drawer_idx), \
             mock.patch.object(QMessageBox, "warning"):
            win = _MethodHost(
                pin_drawer.PinDrawerWindow,
                drawer_enabled=True,
                items=[],
                _is_expanded=True,
                external_drag_pin=None,
                external_insert_slot=None,
                hovered_card_index=None,
                hovered_delete_btn_index=None,
                dragging_internal_index=None,
                is_internal_dragging=False,
                update=lambda: None,
                _sync_expanded_layout=lambda **kw: None,
                _recalc_expanded_width=lambda: None,
                _recalc_slot_targets=lambda: None,
                retract=lambda: None,
                _resolve_anchor_screen=lambda: None,
            )

            # 1) Pin -> Drawer 保存失败：绝不关闭源贴图窗口
            fake_pin = mock.MagicMock()
            fake_pin.pixmap = _make_text_pixmap("PIN_SRC", 80, 40)
            fake_pin.zoom_factor = 1.0
            with mock.patch.object(pin_drawer.DrawerStorage, "save_items", return_value=False):
                pin_drawer.DrawerStorage.last_error = "read-only"
                ok = win.add_pin_directly(fake_pin)
            self.assertFalse(ok)
            fake_pin.close.assert_not_called()
            self.assertEqual(len(win.items), 0)

            # 2) Drawer -> Pin 创建贴图失败：绝不删除抽屉原件与磁盘文件
            item = pin_drawer.DrawerItem(item_id="keep1", pixmap=_make_text_pixmap("KEEP", 80, 40))
            win.items = [item]
            self.assertTrue(pin_drawer.DrawerStorage.save_items(win.items))
            self.assertTrue(os.path.isfile(item.filepath))
            win.main_app = mock.MagicMock()
            win.main_app.create_pinned_window.return_value = None
            extracted = win._extract_item_to_pin(0, QPoint(100, 100))
            self.assertFalse(extracted)
            self.assertEqual(len(win.items), 1)
            self.assertTrue(os.path.isfile(item.filepath))


class TestP0Item5ApiKeyAndEndpoints(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="cap_key_test_")
        self.settings_file = os.path.join(self.tmp_dir, "capture_settings.json")

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_dpapi_failure_refuses_plaintext_and_preserves_existing_config(self):
        with mock.patch.object(capture, "SETTINGS_FILE", self.settings_file), \
             mock.patch.object(capture, "DATA_DIR", self.tmp_dir), \
             mock.patch.object(capture, "BASE_DIR", self.tmp_dir):
            self.assertTrue(capture.save_settings({"openai_api_key": "sk-initial-ok", "save_format": "webp"}))
            with open(self.settings_file, "r", encoding="utf-8") as f:
                before_raw = f.read()
            self.assertNotIn("sk-initial-ok", before_raw)
            self.assertIn("dpapi:", before_raw)

            # 模拟 DPAPI 失败：必须返回 False，不写明文，且保留原有可用配置
            with mock.patch.object(capture, "_dpapi_transform", return_value=None):
                ok = capture.save_settings({"openai_api_key": "sk-should-never-be-plaintext"})
            self.assertFalse(ok)
            self.assertIn("DPAPI", capture.get_last_settings_save_error())
            with open(self.settings_file, "r", encoding="utf-8") as f:
                after_raw = f.read()
            self.assertEqual(after_raw, before_raw)
            self.assertNotIn("sk-should-never-be-plaintext", after_raw)

    def test_custom_url_https_policy_and_key_isolation(self):
        self.assertTrue(capture.validate_custom_api_url("")[0])
        self.assertTrue(capture.validate_custom_api_url("https://proxy.example.com/v1")[0])
        self.assertTrue(capture.validate_custom_api_url("http://localhost:11434/v1")[0])
        self.assertTrue(capture.validate_custom_api_url("http://127.0.0.1:8000/v1")[0])
        self.assertTrue(capture.validate_custom_api_url("http://[::1]:8000/v1")[0])
        self.assertFalse(capture.validate_custom_api_url("http://remote.example.com/v1")[0])
        self.assertFalse(capture.validate_custom_api_url("http://192.168.1.5:8000/v1")[0])
        self.assertFalse(capture.validate_custom_api_url("file:///C:/Windows/win.ini")[0])
        self.assertFalse(capture.validate_custom_api_url("https://user:pass@proxy.example.com/v1")[0])

        cfg = {
            "openai_api_key": "sk-official-openai",
            "ai_custom_base_urls": {"openai": "https://custom.example.com/v1"},
            "ai_custom_api_keys": {},
        }
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-env-openai"}):
            # 自定义端点绝不能自动带上官方密钥或环境变量密钥
            self.assertEqual(capture.get_ai_provider_api_key("openai", cfg), "")
            # 未填自定义 URL 时才正常读取官方密钥
            self.assertEqual(capture.get_ai_provider_api_key("openai", cfg, custom_url=""), "sk-official-openai")
            # 配置独立自定义密钥后仅返回该独立密钥
            cfg["ai_custom_api_keys"]["openai"] = "sk-custom-only"
            self.assertEqual(capture.get_ai_provider_api_key("openai", cfg), "sk-custom-only")


if __name__ == "__main__":
    unittest.main(verbosity=2)
