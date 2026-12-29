import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import cv2
import numpy as np
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QColor, QPixmap
from PyQt5.QtWidgets import QApplication

import capture
import pin_drawer


def _make_sample_pixmap(w=120, h=80, color="#005FB8"):
    pm = QPixmap(w, h)
    pm.fill(QColor(color))
    return pm


def _make_sample_mp4(path, frames=12, width=160, height=120, fps=10.0):
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(path, fourcc, fps, (width, height))
    assert writer.isOpened(), f"Failed to open VideoWriter for {path}"
    try:
        for i in range(frames):
            img = np.zeros((height, width, 3), dtype=np.uint8)
            img[:, :] = (30 + i * 15, 100, 200 - i * 10)
            cv2.rectangle(img, (10 + i * 5, 20), (50 + i * 5, 80), (255, 255, 255), -1)
            writer.write(img)
    finally:
        writer.release()
    assert os.path.isfile(path) and os.path.getsize(path) > 0
    return path


class TestLanMediaShareHotspotAndVideoPin(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication(sys.argv)

    def test_lan_image_share_server_preview_download_and_stop(self):
        pm = _make_sample_pixmap()
        png = capture._pixmap_to_png_bytes(pm)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))

        srv = capture.LanImageShareServer(png, filename="demo.png", bind_host="127.0.0.1")
        port = srv.start()
        try:
            self.assertGreater(port, 0)
            with urllib.request.urlopen(srv.url_for_ip("127.0.0.1"), timeout=5) as resp:
                html_body = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200)
                self.assertIn("no-store", resp.headers.get("Cache-Control", ""))
                self.assertIn("保存原图", html_body)

            dl_url = f"http://127.0.0.1:{port}/i/{srv.token}?download=1"
            with urllib.request.urlopen(dl_url, timeout=5) as resp:
                got = resp.read()
                self.assertEqual(got, png)
                self.assertIn("attachment", resp.headers.get("Content-Disposition", ""))

            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/i/wrong_token", timeout=5)
            self.assertEqual(ctx.exception.code, 404)
        finally:
            srv.stop()

        with self.assertRaises(Exception):
            urllib.request.urlopen(f"http://127.0.0.1:{port}/i/{srv.token}", timeout=1.5)

    def test_lan_video_share_server_streaming_and_range_requests(self):
        with tempfile.TemporaryDirectory() as td:
            mp4_path = _make_sample_mp4(os.path.join(td, "clip.mp4"))
            with open(mp4_path, "rb") as f:
                raw_mp4 = f.read()

            srv = capture.LanMediaShareServer(file_path=mp4_path, filename="clip.mp4", media_kind="video", bind_host="127.0.0.1")
            port = srv.start()
            try:
                # 1) HTML video preview page
                with urllib.request.urlopen(srv.url_for_ip("127.0.0.1"), timeout=5) as resp:
                    html_body = resp.read().decode("utf-8")
                    self.assertEqual(resp.status, 200)
                    self.assertIn("<video", html_body)
                    self.assertIn("playsinline", html_body)
                    self.assertIn("下载视频", html_body)

                media_url = f"http://127.0.0.1:{port}/i/{srv.token}"

                # 2) HEAD exposes Accept-Ranges & Content-Length
                req_head = urllib.request.Request(media_url, method="HEAD")
                with urllib.request.urlopen(req_head, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Accept-Ranges"), "bytes")
                    self.assertEqual(resp.headers.get("Content-Type"), "video/mp4")
                    self.assertEqual(int(resp.headers.get("Content-Length")), len(raw_mp4))

                # 3) Byte range 0-63 -> 206 Partial Content
                req_r1 = urllib.request.Request(media_url, headers={"Range": "bytes=0-63"})
                with urllib.request.urlopen(req_r1, timeout=5) as resp:
                    self.assertEqual(resp.status, 206)
                    self.assertEqual(resp.headers.get("Content-Range"), f"bytes 0-63/{len(raw_mp4)}")
                    self.assertEqual(resp.read(), raw_mp4[:64])

                # 4) Suffix range -32 -> 206 Partial Content
                req_r2 = urllib.request.Request(media_url, headers={"Range": "bytes=-32"})
                with urllib.request.urlopen(req_r2, timeout=5) as resp:
                    self.assertEqual(resp.status, 206)
                    self.assertEqual(resp.read(), raw_mp4[-32:])

                # 5) Invalid range -> 416
                req_bad = urllib.request.Request(media_url, headers={"Range": f"bytes={len(raw_mp4) + 100}-"})
                with self.assertRaises(urllib.error.HTTPError) as ctx_416:
                    urllib.request.urlopen(req_bad, timeout=5)
                self.assertEqual(ctx_416.exception.code, 416)

                # 6) Full attachment download
                with urllib.request.urlopen(media_url + "?download=1", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("attachment", resp.headers.get("Content-Disposition", ""))
                    self.assertEqual(resp.read(), raw_mp4)
            finally:
                srv.stop()

    def test_wifi_qr_payload_escaping_and_hotspot_ip_priority(self):
        self.assertEqual(
            capture.format_wifi_qr_payload("My;Hotspot:1", r"p@ss\w,ord"),
            r"WIFI:T:WPA;S:My\;Hotspot\:1;P:p@ss\\w\,ord;;",
        )
        self.assertEqual(capture.format_wifi_qr_payload("OpenNet", ""), "WIFI:T:nopass;S:OpenNet;;")
        self.assertLess(
            capture._ipv4_priority_key("192.168.137.1", prefer_hotspot=True),
            capture._ipv4_priority_key("192.168.1.50", prefer_hotspot=True),
        )

    def test_share_dialog_no_relay_tabs_and_collapsible_hotspot_qr(self):
        pm = _make_sample_pixmap()
        dlg = capture.ImageShareQrDialog(pm)
        try:
            self.assertFalse(bool(dlg.windowFlags() & Qt.WindowContextHelpButtonHint))
            self.assertFalse(hasattr(dlg, "btn_mode_relay"))
            self.assertTrue(dlg.hotspot_panel.isHidden())
            self.assertIsNotNone(dlg._lan_server)
            self.assertIsNotNone(dlg._qr_pixmap)

            decoded = capture.detect_codes_in_image(dlg._qr_pixmap)
            self.assertEqual(decoded[0]["text"], dlg._current_url)

            # Simulate hotspot enabled -> generates decodable WIFI QR code
            dlg._apply_hotspot_info({
                "supported": True,
                "on": True,
                "ssid": "TestPC-AP",
                "passphrase": "secret123",
                "reason": "",
            })
            self.assertFalse(dlg.hotspot_qr_wrap.isHidden())
            hs_pm = dlg.hotspot_qr_label.pixmap()
            self.assertIsNotNone(hs_pm)
            hs_decoded = capture.detect_codes_in_image(hs_pm)
            self.assertTrue(any(c["text"] == "WIFI:T:WPA;S:TestPC-AP;P:secret123;;" for c in hs_decoded))

            port = dlg._lan_server.port
            tok = dlg._lan_server.token
        finally:
            dlg.close()

        self.assertIsNone(dlg._lan_server)
        with self.assertRaises(Exception):
            urllib.request.urlopen(f"http://127.0.0.1:{port}/i/{tok}", timeout=1.0)

    def test_settings_dialog_has_drawer_video_limit_and_no_relay_inputs(self):
        dlg = capture.SettingsDialog()
        try:
            self.assertTrue(hasattr(dlg, "spin_drawer_video_max_mb"))
            self.assertEqual(dlg.spin_drawer_video_max_mb.minimum(), 10)
            self.assertEqual(dlg.spin_drawer_video_max_mb.maximum(), 2048)
            self.assertFalse(hasattr(dlg, "input_share_server_url"))
            self.assertFalse(hasattr(dlg, "input_share_server_token"))
        finally:
            dlg.close()

    def test_video_pin_window_playback_seek_boss_and_cleanup(self):
        os.makedirs(capture.REC_TEMP_FOLDER, exist_ok=True)
        staged = os.path.join(capture.REC_TEMP_FOLDER, f"test_vpin_{os.getpid()}.mp4")
        _make_sample_mp4(staged, frames=12, width=200, height=140, fps=12.0)

        vpin = capture.VideoPinWindow(staged, main_app_ref=None, owns_file=True)
        try:
            self.assertTrue(vpin.is_video_pin)
            self.assertEqual(vpin.video_w, 200)
            self.assertEqual(vpin.video_h, 140)
            self.assertFalse(vpin.pixmap.isNull())

            vpin.seek_to_frame(5)
            self.assertEqual(vpin.current_frame, 5)

            vpin.toggle_play()
            self.assertFalse(vpin.is_playing)
            vpin.toggle_play()
            self.assertTrue(vpin.is_playing)

            vpin.cycle_playback_speed()
            self.assertEqual(vpin.playback_speed, 1.5)

            vpin.pause_for_boss_hide()
            self.assertFalse(vpin.is_playing)
            vpin.resume_after_boss_show()
            self.assertTrue(vpin.is_playing)
        finally:
            vpin.close()

        self.assertIsNone(vpin.cap)
        self.assertFalse(os.path.exists(staged))

    def test_pin_drawer_video_persistence_and_size_limit(self):
        with tempfile.TemporaryDirectory() as td:
            drawer_dir = os.path.join(td, "drawer")
            index_file = os.path.join(drawer_dir, "drawer_index.json")
            src_mp4 = _make_sample_mp4(os.path.join(td, "source_video.mp4"), frames=10, width=180, height=120, fps=10.0)

            orig_dir, orig_idx = pin_drawer.DRAWER_DIR, pin_drawer.INDEX_FILE
            pin_drawer.DRAWER_DIR = drawer_dir
            pin_drawer.INDEX_FILE = index_file
            try:
                drawer = pin_drawer.PinDrawerWindow(main_app=None)
                try:
                    # 1) Size limit enforcement rejects oversized video without deleting source
                    with mock.patch.object(pin_drawer, "_get_drawer_video_max_mb", return_value=0):
                        ok_too_big = drawer.add_video_file(src_mp4, silent_errors=True)
                    self.assertFalse(ok_too_big)
                    self.assertEqual(len(drawer.items), 0)
                    self.assertTrue(os.path.isfile(src_mp4))

                    # 2) Valid add copies video atomically into drawer & preserves original
                    with mock.patch.object(pin_drawer, "_get_drawer_video_max_mb", return_value=100):
                        ok_added = drawer.add_video_file(src_mp4, keep_open_ms=0, silent_errors=True)
                    self.assertTrue(ok_added)
                    self.assertEqual(len(drawer.items), 1)
                    item = drawer.items[0]
                    self.assertTrue(item.is_video)
                    self.assertTrue(os.path.isfile(item.video_path))
                    self.assertTrue(os.path.isfile(item.filepath))
                    self.assertNotEqual(os.path.abspath(item.video_path), os.path.abspath(src_mp4))
                    self.assertTrue(os.path.isfile(src_mp4))

                    # 2.5) Regression: expanded paintEvent with video card & hover preview must not crash (float QFont bug)
                    drawer.edge_radar_timer.stop()
                    drawer.slide_anim.stop()
                    drawer.set_drawer_width(drawer._target_expanded_width)
                    drawer._recalc_slot_targets()
                    for it in drawer.items:
                        it.current_x, it.current_y = it.target_x, it.target_y
                    drawer.hovered_card_index = 0
                    pm_drawer = drawer.grab()
                    self.assertFalse(pm_drawer.isNull())
                    from PyQt5.QtCore import QRect
                    drawer.hover_preview.show_for_item(
                        item,
                        QRect(1700, 90, 96, 96),
                        drawer.geometry(),
                        QRect(0, 0, 1920, 1080),
                    )
                    self.assertFalse(drawer.hover_preview.grab().isNull())
                    drawer._hide_hover_preview()

                    # 3) Reload from index.json restores video card cleanly
                    reloaded = pin_drawer.DrawerStorage.load_items()
                    self.assertEqual(len(reloaded), 1)
                    self.assertTrue(reloaded[0].is_video)
                    self.assertEqual(reloaded[0].width, 180)
                    self.assertEqual(reloaded[0].height, 120)
                    self.assertFalse(reloaded[0].pixmap.isNull())

                    # 4) Removing item cleans up both video & thumb inside drawer, never touching source
                    v_stored, t_stored = item.video_path, item.filepath
                    pin_drawer.DrawerStorage.remove_item_file(item)
                    self.assertFalse(os.path.exists(v_stored))
                    self.assertFalse(os.path.exists(t_stored))
                    self.assertTrue(os.path.isfile(src_mp4))
                finally:
                    drawer.close()
            finally:
                pin_drawer.DRAWER_DIR = orig_dir
                pin_drawer.INDEX_FILE = orig_idx

    def test_video_drag_toggle_badge_and_video_pin_right_click_switch(self):
        from PyQt5.QtCore import QPoint

        # 1) Badge labels match actual file format instead of hardcoded PNG
        self.assertEqual(pin_drawer._file_drag_badge_for_path("demo.mp4"), "MP4")
        self.assertEqual(pin_drawer._file_drag_badge_for_path("clip.mov"), "MOV")
        self.assertEqual(pin_drawer._file_drag_badge_for_path("rec.webm"), "WEBM")
        self.assertEqual(pin_drawer._file_drag_badge_for_path("shot.png"), "PNG")

        pm = _make_sample_pixmap(120, 80, "#2563EB")
        drag_mp4 = pin_drawer._build_file_drag_pixmap(pm, badge_text="MP4")
        drag_mov = pin_drawer._build_file_drag_pixmap(pm, badge_text="MOV")
        self.assertFalse(drag_mp4.isNull())
        self.assertFalse(drag_mov.isNull())
        self.assertEqual(drag_mp4.size(), drag_mov.size())

        with tempfile.TemporaryDirectory() as td:
            drawer_dir = os.path.join(td, "drawer")
            index_file = os.path.join(drawer_dir, "drawer_index.json")
            src_mp4 = _make_sample_mp4(os.path.join(td, "sample_clip.mp4"), frames=10, width=180, height=120, fps=10.0)

            # 2) start_video_file_drag stages independent drag file and uses MP4 badge
            captured_calls = []
            def _fake_local_drag(src_w, fp, preview_pm, badge_text=None, copy_to_clipboard=True):
                captured_calls.append((fp, badge_text, copy_to_clipboard))
                return Qt.CopyAction

            with mock.patch.object(pin_drawer, "start_local_file_drag", side_effect=_fake_local_drag):
                res = pin_drawer.start_video_file_drag(None, src_mp4, pm, copy_to_clipboard=True)
            self.assertEqual(res, Qt.CopyAction)
            self.assertEqual(len(captured_calls), 1)
            staged_fp, badge_used, copied_flag = captured_calls[0]
            self.assertEqual(badge_used, "MP4")
            self.assertTrue(copied_flag)
            self.assertTrue(os.path.isfile(staged_fp))
            self.assertTrue(staged_fp.lower().endswith(".mp4"))

            # 3) PinDrawer video card right-click drag uses run_toggleable_drag + start_video_file_drag
            #    and toggling back to pin ("drop_pin") extracts video to desktop pin!
            orig_dir, orig_idx = pin_drawer.DRAWER_DIR, pin_drawer.INDEX_FILE
            pin_drawer.DRAWER_DIR = drawer_dir
            pin_drawer.INDEX_FILE = index_file
            try:
                drawer = pin_drawer.PinDrawerWindow(main_app=None)
                try:
                    with mock.patch.object(pin_drawer, "_get_drawer_video_max_mb", return_value=100):
                        self.assertTrue(drawer.add_video_file(src_mp4, keep_open_ms=0, silent_errors=True))
                    extracted = []
                    vid_drag_badges = []

                    def _fake_run_toggleable(widget, preview, start_mode="file", copy_to_clipboard=True, file_drag_fn=None):
                        self.assertEqual(start_mode, "file")
                        self.assertIsNotNone(file_drag_fn)
                        with mock.patch.object(pin_drawer, "start_local_file_drag", side_effect=lambda w, f, p, badge_text=None, copy_to_clipboard=True: vid_drag_badges.append((f, badge_text))):
                            file_drag_fn(widget, preview)
                        return ("drop_pin", None, QPoint(400, 400))

                    with mock.patch.object(pin_drawer, "run_toggleable_drag", side_effect=_fake_run_toggleable), \
                         mock.patch.object(drawer, "_extract_item_to_pin", side_effect=lambda i, pos: extracted.append((i, pos))):
                        drawer._trigger_internal_card_file_drag(0)

                    self.assertEqual(len(vid_drag_badges), 1)
                    self.assertEqual(vid_drag_badges[0][1], "MP4")
                    self.assertEqual(len(extracted), 1)
                    self.assertEqual(extracted[0][0], 0)
                finally:
                    drawer.close()
            finally:
                pin_drawer.DRAWER_DIR = orig_dir
                pin_drawer.INDEX_FILE = orig_idx

            # 4) VideoPinWindow supports mid-drag right-click toggle via run_toggleable_drag + start_video_file_drag
            vpin = capture.VideoPinWindow(src_mp4, main_app_ref=None, initial_pos=QPoint(120, 120), owns_file=False)
            try:
                vpin._left_dragging = True
                self.assertTrue(vpin.is_playing)
                vpin_badges = []

                def _fake_vpin_toggle(widget, preview, start_mode="file", copy_to_clipboard=True, file_drag_fn=None):
                    self.assertIs(widget, vpin)
                    self.assertEqual(start_mode, "file")
                    with mock.patch.object(pin_drawer, "start_local_file_drag", side_effect=lambda w, f, p, badge_text=None, copy_to_clipboard=True: vpin_badges.append((f, badge_text))):
                        file_drag_fn(widget, preview)
                    return ("drop_pin", None, QPoint(600, 500))

                with mock.patch.object(capture, "run_toggleable_drag", side_effect=_fake_vpin_toggle):
                    vpin._trigger_os_file_drag()

                self.assertEqual(len(vpin_badges), 1)
                self.assertEqual(vpin_badges[0][1], "MP4")
                self.assertTrue(vpin.is_playing)
                self.assertTrue(vpin.isVisible())
                self.assertEqual(vpin.pos().x(), max(0, 600 - vpin.width() // 2))
                self.assertEqual(vpin.pos().y(), max(0, 500 - vpin.height() // 2))
            finally:
                vpin.close()


if __name__ == "__main__":
    unittest.main()
