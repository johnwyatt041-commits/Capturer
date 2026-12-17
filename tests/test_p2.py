# -*- coding: utf-8 -*-
"""P2 回归与验收测试（文本抽屉拖入/复制默认、老板键隐藏与 F3 区分、依赖自检、更新状态区分）。"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QMimeData, QPoint, QRect, QUrl, Qt
from PyQt5.QtGui import QColor, QPixmap
from PyQt5.QtWidgets import QApplication

import capture
import text_drawer

_QAPP = None


def _ensure_qapp():
    global _QAPP
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    _QAPP = app
    return app


class TestP2Item10TextDrawerAndBossKeyF3(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_qapp()

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="cap_p2_test_")

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_text_drawer_prioritizes_txt_md_file_content_over_path_and_forces_copy_action(self):
        md_file = os.path.join(self.tmp_dir, "release_notes.md")
        with open(md_file, "w", encoding="utf-8") as f:
            f.write("# Hello Markdown\nBody line 1")

        txt_file = os.path.join(self.tmp_dir, "memo.txt")
        with open(txt_file, "w", encoding="utf-8") as f:
            f.write("Plain text body content")

        # 同时设置 URLs 与 text（模拟 VS Code/资源管理器拖放同时写入路径文本）
        for fp, expected_body, expected_title in (
            (md_file, "# Hello Markdown\nBody line 1", "release_notes"),
            (txt_file, "Plain text body content", "memo"),
        ):
            mime = QMimeData()
            mime.setUrls([QUrl.fromLocalFile(fp)])
            mime.setText(fp)  # 拖放源附带路径文本，绝不能存路径！
            payload = text_drawer._extract_text_payload_from_mime(mime)
            self.assertIsNotNone(payload)
            plain, _html, _rich, _img, title = payload
            self.assertEqual(plain, expected_body)
            self.assertEqual(title, expected_title)
            self.assertNotEqual(plain, fp)

        # 验证 dragEnterEvent / dragMoveEvent / dropEvent 均强制 Qt.CopyAction（不接受 MoveAction）
        class _FakeDragEvent:
            def __init__(self, mime_data):
                self._mime = mime_data
                self.chosen_action = None
                self.accepted = False

            def mimeData(self):
                return self._mime

            def pos(self):
                return QPoint(20, 20)

            def setDropAction(self, act):
                self.chosen_action = act

            def accept(self):
                self.accepted = True

            def acceptProposedAction(self):
                raise AssertionError("不得调用 acceptProposedAction() 接受 MoveAction")

            def ignore(self):
                self.accepted = False

        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(md_file)])
        mime.setText(md_file)

        fake_win = mock.MagicMock()
        fake_win.drawer_enabled = True
        fake_win._ole_dragging = False
        fake_win._is_expanded = True
        fake_win._external_insert_slot = 0
        fake_win._calc_slot_from_pos.return_value = 0
        fake_win.add_text_entry.return_value = object()

        ev_enter = _FakeDragEvent(mime)
        text_drawer.TextDrawerWindow.dragEnterEvent(fake_win, ev_enter)
        self.assertTrue(ev_enter.accepted)
        self.assertEqual(ev_enter.chosen_action, Qt.CopyAction)

        ev_drop = _FakeDragEvent(mime)
        text_drawer.TextDrawerWindow.dropEvent(fake_win, ev_drop)
        self.assertTrue(ev_drop.accepted)
        self.assertEqual(ev_drop.chosen_action, Qt.CopyAction)
        self.assertTrue(os.path.isfile(md_file))  # 源文件完好未移动

    def test_boss_hidden_pin_is_not_recreated_by_f3(self):
        pix = QPixmap(60, 40)
        pix.fill(QColor(100, 150, 200))

        boss_hidden_pin = mock.MagicMock()
        boss_hidden_pin._pin_closed = False
        boss_hidden_pin._boss_hidden = True
        boss_hidden_pin._temp_hidden = False
        boss_hidden_pin.isVisible.return_value = False

        tool = mock.MagicMock()
        tool.parent_tool = None
        tool._secondary_capture = None
        tool.isVisible.return_value = False
        tool.pinned_windows = [boss_hidden_pin]
        tool.capture_history = [{
            "pixmap": pix,
            "pos": QPoint(10, 10),
            "zoom_factor": 1.0,
            "is_pinned": True,
            "pin_window": boss_hidden_pin,
        }]
        tool._is_pin_active_or_temp_hidden = capture.ScreenshotTool._is_pin_active_or_temp_hidden

        fake_cb = mock.MagicMock()
        fake_cb.pixmap.return_value = QPixmap()
        with mock.patch.object(capture, "PinnedWindow", side_effect=AssertionError("老板键隐藏的贴图不应被 F3 重建")), \
             mock.patch.object(capture.QApplication, "clipboard", return_value=fake_cb), \
             mock.patch.object(capture.QToolTip, "showText"):
            capture.ScreenshotTool.hotkey_pin(tool)

        # 老板键隐藏的贴图必须保留在 pinned_windows 中，不被误踢除
        self.assertEqual(tool.pinned_windows, [boss_hidden_pin])


class TestP2Item11DependenciesUpdateStatesAndDocs(unittest.TestCase):
    def test_check_deps_cli_and_report_structure(self):
        proc = subprocess.run(
            [sys.executable, os.path.join(REPO_ROOT, "capture.py"), "--check-deps"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        for key in ("rapidocr", "windows_ocr", "tesseract", "updater_exe"):
            self.assertIn(key, data)
        self.assertIn("missing_recommended", data["tesseract"])
        self.assertTrue(data["rapidocr"]["available"])

    def test_update_status_distinguishes_up_to_date_timeout_and_asset_missing(self):
        # 1) 实际已是最新版
        same_ver = {
            "tag_name": f"v{capture.APP_VERSION}",
            "assets": [{"name": f"Capture-v{capture.APP_VERSION}-Windows.zip", "browser_download_url": "https://github.com/x/y.zip"}],
        }
        with mock.patch.object(capture, "_http_get_json", return_value=same_ver):
            res = capture.fetch_latest_update_status()
        self.assertEqual(res["status"], "up_to_date")

        # 2) 新版本存在但发布附件缺失
        missing_asset = {"tag_name": "v99.0.0", "assets": []}
        with mock.patch.object(capture, "_http_get_json", return_value=missing_asset):
            res_missing = capture.fetch_latest_update_status()
        self.assertEqual(res_missing["status"], "asset_missing")

        # 3) 检查超时
        with mock.patch.object(capture, "_http_get_json", side_effect=TimeoutError("timed out")):
            res_timeout = capture.fetch_latest_update_status()
        self.assertEqual(res_timeout["status"], "timeout")

        # 4) 手动检查触发 15 秒看门狗超时必须弹出超时提示
        fake_app = mock.MagicMock()
        fake_thread = mock.MagicMock()
        fake_app._update_thread = fake_thread
        fake_app._retired_update_threads = []
        fake_app._current_check_manual = True
        fake_app._manual_check_pending = False
        with mock.patch.object(capture.QMessageBox, "warning") as warn_mock:
            capture.ScreenshotTool._on_update_timeout(fake_app)
        warn_mock.assert_called_once()
        self.assertIn("超时", warn_mock.call_args[0][1])

    def test_readme_documents_build_order_deps_and_drops_unimplemented_camera_claim(self):
        with open(os.path.join(REPO_ROOT, "README.md"), "r", encoding="utf-8") as f:
            readme = f.read()
        self.assertNotIn("摄像头画中画", readme)
        self.assertIn("Updater.spec", readme)
        self.assertIn("--check-deps", readme)
        self.assertIn("vie", readme)


if __name__ == "__main__":
    unittest.main(verbosity=2)
