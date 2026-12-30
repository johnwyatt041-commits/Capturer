import os
import sys
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import cv2
import numpy as np
from PIL import Image
from PyQt5.QtWidgets import QApplication

import capture
import video_polish as vp


def _make_demo_mp4(path, frames=30, w=320, h=200, fps=15.0):
    writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
    assert writer.isOpened(), f"VideoWriter failed for {path}"
    try:
        for i in range(frames):
            img = np.full((h, w, 3), (245, 246, 248), dtype=np.uint8)
            cv2.rectangle(img, (20, 20), (w - 20, 56), (184, 95, 0), -1)
            cv2.circle(img, (40 + i * 7, 120), 14, (40, 60, 220), -1)
            writer.write(img)
    finally:
        writer.release()
    return path


class TestVideoPolishSchemeA(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication(sys.argv)

    def test_auto_zoom_grouping_easing_and_cursor_smoothing(self):
        clicks = [
            {"t": 1.0, "x": 0.25, "y": 0.30},
            {"t": 1.6, "x": 0.70, "y": 0.65},  # within merge gap -> same segment
            {"t": 5.0, "x": 0.85, "y": 0.20},  # separate segment
        ]
        samples = [
            {"t": i * 0.1, "x": min(1.0, i * 0.015), "y": 0.5, "in": True}
            for i in range(70)
        ]
        segs = vp.build_zoom_segments(clicks, duration=7.0, zoom_scale=2.0)
        self.assertEqual(len(segs), 2)

        # Before any click -> unzoomed
        s0, cx0, cy0 = vp.evaluate_camera(0.05, segs, samples)
        self.assertAlmostEqual(s0, 1.0, places=3)
        self.assertAlmostEqual(cx0, 0.5, places=3)

        # During hold near first click -> full 2.0x zoom centered near click
        s1, cx1, cy1 = vp.evaluate_camera(1.15, segs, samples)
        self.assertAlmostEqual(s1, 2.0, delta=0.05)
        self.assertLess(cx1, 0.5)
        self.assertLess(cy1, 0.5)

        # Smooth cursor returns valid normalized coords inside [0, 1]
        mx, my, vis = vp.evaluate_smooth_cursor(1.5, samples)
        self.assertTrue(vis)
        self.assertTrue(0.0 <= mx <= 1.0 and 0.0 <= my <= 1.0)

    def test_renderer_backgrounds_aspect_ratios_ripples_and_custom_wallpaper(self):
        frame = np.full((200, 320, 3), (240, 240, 240), dtype=np.uint8)
        track = {
            "samples": [{"t": 0.0, "x": 0.4, "y": 0.5, "in": True}, {"t": 0.5, "x": 0.6, "y": 0.5, "in": True}],
            "clicks": [{"t": 0.4, "x": 0.55, "y": 0.5}],
        }
        renderer = vp.VideoPolishRenderer(320, 200, duration=2.0, mouse_track=track)

        # 1) Gradient + 16:9 + shadow + auto-zoom + ripple + cursor
        cfg = vp.PolishConfig(
            bg_preset="sunset",
            aspect_ratio="16:9",
            padding_pct=10,
            corner_radius=18,
            shadow_enabled=True,
            auto_zoom=True,
            zoom_scale=1.8,
            click_ripple=True,
            show_cursor=True,
        )
        out = renderer.render_frame(frame, 0.52, cfg, max_side=640)
        self.assertEqual(out.shape[2], 3)
        self.assertEqual(out.shape[1] % 2, 0)
        self.assertEqual(out.shape[0] % 2, 0)
        self.assertAlmostEqual(out.shape[1] / float(out.shape[0]), 16.0 / 9.0, delta=0.04)
        # Corner pixel should show gradient background, not white video frame
        self.assertFalse(np.allclose(out[4, 4], [240, 240, 240], atol=10))

        # 2) 1:1 square layout
        cfg_sq = vp.PolishConfig(bg_preset="ocean", aspect_ratio="1:1", padding_pct=8)
        out_sq = renderer.render_frame(frame, 0.0, cfg_sq, max_side=480)
        self.assertEqual(out_sq.shape[0], out_sq.shape[1])

        # 3) Custom wallpaper background
        with tempfile.TemporaryDirectory() as td:
            wp_path = os.path.join(td, "wall.png")
            Image.new("RGB", (200, 120), (30, 160, 90)).save(wp_path)
            cfg_wp = vp.PolishConfig(bg_preset="custom", custom_bg_path=wp_path, padding_pct=10, shadow_enabled=False)
            out_wp = renderer.render_frame(frame, 0.0, cfg_wp, max_side=480)
            # BGR of RGB(30, 160, 90) is (90, 160, 30)
            self.assertAlmostEqual(int(out_wp[2, 2, 1]), 160, delta=6)

    def test_export_polished_mp4_and_gif_respect_trim_and_speed(self):
        with tempfile.TemporaryDirectory() as td:
            src_mp4 = _make_demo_mp4(os.path.join(td, "raw.mp4"), frames=30, w=320, h=200, fps=15.0)
            dst_mp4 = os.path.join(td, "polished.mp4")
            dst_gif = os.path.join(td, "polished.gif")

            track = {
                "samples": [{"t": i / 15.0, "x": 0.2 + 0.02 * i, "y": 0.5, "in": True} for i in range(30)],
                "clicks": [{"t": 0.8, "x": 0.45, "y": 0.5}],
            }
            cfg = vp.PolishConfig(
                bg_preset="ocean",
                aspect_ratio="16:9",
                padding_pct=8,
                corner_radius=14,
                shadow_enabled=True,
                auto_zoom=True,
                zoom_scale=1.6,
                click_ripple=True,
                show_cursor=True,
                trim_start=6,
                trim_end=25,   # 20 frames trimmed
                speed=2.0,     # 2x -> ~10 output frames
            )
            progress_vals = []
            ok_mp4 = vp.export_polished_mp4(
                src_mp4, dst_mp4, cfg, mouse_track=track, progress_cb=progress_vals.append
            )
            self.assertTrue(ok_mp4)
            self.assertTrue(os.path.isfile(dst_mp4))
            self.assertEqual(capture.detect_video_container(dst_mp4), "mp4")
            self.assertTrue(progress_vals and progress_vals[-1] == 100)

            cap = cv2.VideoCapture(dst_mp4)
            try:
                out_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
                out_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
                out_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
            finally:
                cap.release()
            self.assertGreaterEqual(out_frames, 8)
            self.assertLessEqual(out_frames, 12)
            self.assertAlmostEqual(out_w / float(max(1, out_h)), 16.0 / 9.0, delta=0.05)

            ok_gif = vp.export_polished_gif(src_mp4, dst_gif, cfg, mouse_track=track, max_fps=10, scale=0.6)
            self.assertTrue(ok_gif)
            self.assertTrue(os.path.isfile(dst_gif) and os.path.getsize(dst_gif) > 0)
            with Image.open(dst_gif) as gim:
                self.assertEqual(gim.format, "GIF")
                self.assertGreaterEqual(getattr(gim, "n_frames", 1), 2)

    def test_recording_export_dialog_demo_preset_trim_and_passthrough(self):
        with tempfile.TemporaryDirectory() as td:
            src_mp4 = _make_demo_mp4(os.path.join(td, "rec.mp4"), frames=24, w=320, h=200, fps=12.0)
            track = {
                "samples": [{"t": i / 12.0, "x": 0.3 + i * 0.02, "y": 0.5, "in": True} for i in range(24)],
                "clicks": [{"t": 0.75, "x": 0.5, "y": 0.5}],
            }
            dlg = capture.RecordingExportDialog({
                "video_path": src_mp4,
                "fps": 12.0,
                "duration": 2.0,
                "width": 320,
                "height": 200,
                "frame_count": 24,
                "quality_name": "原画",
                "mouse_track": track,
            })
            try:
                # Default state is passthrough (no unnecessary re-encode)
                self.assertTrue(dlg.polish_cfg.is_passthrough(dlg.total_frames))

                # One-click demo preset activates background, auto-zoom, ripple, cursor
                dlg.btn_magic_polish.setChecked(True)
                dlg._toggle_demo_preset(True)
                self.assertFalse(dlg.polish_cfg.is_passthrough(dlg.total_frames))
                self.assertEqual(dlg.polish_cfg.bg_preset, "sunset")
                self.assertTrue(dlg.polish_cfg.auto_zoom)
                self.assertTrue(dlg.polish_cfg.click_ripple)
                self.assertTrue(dlg.polish_cfg.show_cursor)

                # Trim controls update bounds cleanly
                dlg.show_frame(5)
                dlg._set_trim_start_here()
                dlg.show_frame(18)
                dlg._set_trim_end_here()
                self.assertEqual(dlg.timeline.trim_bounds(), (5, 18))
                self.assertEqual(dlg.polish_cfg.effective_trim(dlg.total_frames), (5, 18))

                dlg._reset_trim()
                self.assertEqual(dlg.timeline.trim_bounds(), (0, 23))
            finally:
                dlg.close()


if __name__ == "__main__":
    unittest.main()
