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

                # CapCut clip split + independent trim + reset update bounds cleanly
                dlg.show_timeline_pos(8)
                dlg._split_clip_at_playhead()
                self.assertEqual(len(dlg.polish_cfg.clips), 2)
                dlg.polish_cfg.clips[0].src_start = 3
                dlg.polish_cfg.clips[1].src_end = 18
                self.assertEqual(dlg.polish_cfg.kept_frame_ranges(dlg.total_frames), [(3, 7), (8, 18)])

                dlg._reset_clips()
                self.assertEqual(dlg.polish_cfg.kept_frame_ranges(dlg.total_frames), [(0, 23)])

                # Per-segment toggle: disable click #1 -> no zoom during click #1
                self.assertEqual(len(dlg.polish_cfg.zoom_segments), 1)
                dlg.sw_seg_enabled.setChecked(False)
                self.assertFalse(dlg.polish_cfg.zoom_segments[0].enabled)
                s_dis, _, _ = vp.evaluate_camera(0.8, dlg.polish_cfg.zoom_segments)
                self.assertAlmostEqual(s_dis, 1.0, places=3)

                # Add manual cursor-follow segment at playhead and adjust duration
                dlg.show_frame(12)
                dlg._add_follow_segment_at_playhead()
                self.assertEqual(len(dlg.polish_cfg.zoom_segments), 2)
                follow_seg = [s for s in dlg.polish_cfg.zoom_segments if s.source == "manual"][0]
                self.assertTrue(follow_seg.follow_cursor)
                self.assertTrue(follow_seg.enabled)

                dlg.spin_seg_dur.setValue(0.8)
                self.assertAlmostEqual(follow_seg.duration, 0.8, delta=0.15)
            finally:
                dlg.close()

    def test_openscreen_deadzone_follow_and_120hz_mouse_sampler(self):
        # 1) OpenScreen dead-zone camera follow: stays steady inside central 50%, pans when cursor leaves
        samples = [
            (0.0, 0.50, 0.50, True),
            (0.1, 0.52, 0.51, True),  # tiny jitter inside dead-zone -> camera barely moves
            (0.2, 0.53, 0.49, True),
            (0.5, 0.90, 0.85, True),  # far outside dead-zone -> camera pans smoothly toward right-bottom
            (0.8, 0.92, 0.88, True),
            (1.2, 0.92, 0.88, True),
        ]
        path = vp.build_follow_view_path(samples, 0.0, 1.2, scale=2.0, init_xy=(0.5, 0.5))
        cx_jitter, cy_jitter, _ = vp._sample_track_linear(path, 0.2)
        self.assertAlmostEqual(cx_jitter, 0.50, delta=0.01)
        self.assertAlmostEqual(cy_jitter, 0.50, delta=0.01)
        cx_panned, cy_panned, _ = vp._sample_track_linear(path, 1.2)
        self.assertGreater(cx_panned, 0.62)
        self.assertGreater(cy_panned, 0.60)
        # Clamped so zoomed 2.0x viewport (half_view=0.25) never exceeds [0.25, 0.75]
        self.assertLessEqual(cx_panned, 0.751)
        self.assertLessEqual(cy_panned, 0.751)

        # 2) Per-segment selective zoom: segment 1 disabled, segment 2 enabled with follow
        segs = [
            vp.ZoomSegment("s1", start=0.0, end=1.0, scale=2.0, enabled=False, follow_cursor=False, focus_x=0.2, focus_y=0.2),
            vp.ZoomSegment("s2", start=1.5, end=3.5, scale=2.0, enabled=True, follow_cursor=True, focus_x=0.5, focus_y=0.5),
        ]
        s_off, _, _ = vp.evaluate_camera(0.5, segs, samples)
        self.assertAlmostEqual(s_off, 1.0, places=3)
        s_on, _, _ = vp.evaluate_camera(2.5, segs, samples)
        self.assertAlmostEqual(s_on, 2.0, delta=0.05)

        # 3) 120Hz background MouseTrackSampler thread gathers high-frequency samples cleanly
        import time
        sampler = vp.MouseTrackSampler(0, 0, 1920, 1080, poll_hz=120.0)
        t0 = time.perf_counter()
        sampler.start(lambda: time.perf_counter() - t0)
        time.sleep(0.25)
        sampler.stop()
        data = sampler.to_dict()
        if sys.platform == "win32":
            self.assertGreaterEqual(len(data["samples"]), 12)

    def test_capcut_nle_split_trim_reorder_delete_and_combo_popup_style(self):
        # 1) Pure NLE clip operations: split -> independent trim -> reorder -> delete
        clips = vp.make_default_clips(30)
        self.assertEqual([(c.src_start, c.src_end) for c in clips], [(0, 29)])

        # Split at frame 10 -> [0..9], [10..29]
        clips, sel = vp.split_clip_at_timeline_pos(clips, 10)
        self.assertEqual(sel, 1)
        self.assertEqual([(c.src_start, c.src_end) for c in clips], [(0, 9), (10, 29)])

        # Split second clip at timeline pos 20 -> [0..9], [10..19], [20..29]
        clips, sel = vp.split_clip_at_timeline_pos(clips, 20)
        self.assertEqual(sel, 2)
        self.assertEqual([(c.src_start, c.src_end) for c in clips], [(0, 9), (10, 19), (20, 29)])

        # Delete middle clip [10..19] -> [0..9], [20..29]
        clips, sel = vp.delete_clip_at_index(clips, 1)
        self.assertEqual(sel, 1)
        self.assertEqual([(c.src_start, c.src_end) for c in clips], [(0, 9), (20, 29)])

        # Reorder: move clip 1 ([20..29]) BEFORE clip 0 ([0..9]) -> [(20, 29), (0, 9)]
        clips, sel = vp.move_clip(clips, 1, 0)
        self.assertEqual(sel, 0)
        self.assertEqual([(c.src_start, c.src_end) for c in clips], [(20, 29), (0, 9)])

        # Independently trim clip 0 shorter ([22..28]) and clip 1 ([1..7])
        clips[0].src_start = 22
        clips[0].src_end = 28
        clips[1].src_start = 1
        clips[1].src_end = 7

        cfg = vp.PolishConfig(bg_preset="none", clips=clips, speed=1.0)
        self.assertEqual(cfg.kept_frame_ranges(30), [(22, 28), (1, 7)])
        self.assertEqual(cfg.timeline_length(30), 14)
        self.assertEqual(cfg.timeline_pos_to_source(30, 0), (0, 22))
        self.assertEqual(cfg.timeline_pos_to_source(30, 7), (1, 1))
        self.assertFalse(cfg.is_passthrough(30))

        # 2) Export MP4 + GIF with reordered & deleted clips: verify actual pixel color order!
        # Frames 0..9 = BLUE (255,0,0), 10..19 = RED (0,0,255, DELETED), 20..29 = GREEN (0,255,0, MOVED FIRST!)
        with tempfile.TemporaryDirectory() as td:
            src_mp4 = os.path.join(td, "colored.mp4")
            dst_mp4 = os.path.join(td, "reordered.mp4")
            dst_gif = os.path.join(td, "reordered.gif")
            writer = cv2.VideoWriter(src_mp4, cv2.VideoWriter_fourcc(*"mp4v"), 15.0, (160, 120))
            for i in range(30):
                if i < 10:
                    col = (255, 0, 0)   # BLUE
                elif i < 20:
                    col = (0, 0, 255)   # RED (will be deleted)
                else:
                    col = (0, 255, 0)   # GREEN (will be moved first)
                writer.write(np.full((120, 160, 3), col, dtype=np.uint8))
            writer.release()

            self.assertTrue(vp.export_polished_mp4(src_mp4, dst_mp4, cfg))
            cap = cv2.VideoCapture(dst_mp4)
            out_frames = []
            try:
                while True:
                    ret, frm = cap.read()
                    if not ret:
                        break
                    out_frames.append(frm)
            finally:
                cap.release()
            self.assertEqual(len(out_frames), 14)
            # First 7 frames must be GREEN (moved before BLUE), last 7 must be BLUE, zero RED!
            for frm in out_frames[:7]:
                m = frm.mean(axis=(0, 1))
                self.assertGreater(m[1], 180.0)
                self.assertLess(m[2], 60.0)
            for frm in out_frames[7:]:
                m = frm.mean(axis=(0, 1))
                self.assertGreater(m[0], 180.0)
                self.assertLess(m[2], 60.0)

            self.assertTrue(vp.export_polished_gif(src_mp4, dst_gif, cfg, max_fps=10, scale=0.5))
            self.assertTrue(os.path.isfile(dst_gif) and os.path.getsize(dst_gif) > 0)

            # 3) Dialog UI CapCut split / delete / reorder / undo / reset + CodexComboBox white popup
            dlg = capture.RecordingExportDialog({
                "video_path": src_mp4, "fps": 15.0, "duration": 2.0,
                "width": 160, "height": 120, "frame_count": 30, "quality_name": "原画",
            })
            try:
                bg_view = dlg.combo_bg.view()
                self.assertEqual(bg_view.palette().color(bg_view.palette().Base).name().lower(), "#ffffff")
                self.assertEqual(bg_view.palette().color(bg_view.palette().Text).name().lower(), "#1b1b1b")
                self.assertIn("#FFFFFF", bg_view.styleSheet())

                # Move playhead to 10 -> split -> 2 clips; move to 20 -> split -> 3 clips
                dlg.show_timeline_pos(10)
                dlg._split_clip_at_playhead()
                self.assertEqual(len(dlg.polish_cfg.clips), 2)
                dlg.show_timeline_pos(20)
                dlg._split_clip_at_playhead()
                self.assertEqual(len(dlg.polish_cfg.clips), 3)

                # Delete middle clip (index 1) -> 2 clips left
                dlg._on_clip_selected(1)
                dlg._delete_selected_clip()
                self.assertEqual(len(dlg.polish_cfg.clips), 2)
                self.assertEqual([(c.src_start, c.src_end) for c in dlg.polish_cfg.clips], [(0, 9), (20, 29)])

                # Move clip 1 left -> swapped order [(20, 29), (0, 9)]
                dlg._on_clip_selected(1)
                dlg._move_selected_clip(-1)
                self.assertEqual([(c.src_start, c.src_end) for c in dlg.polish_cfg.clips], [(20, 29), (0, 9)])

                # Undo move -> back to [(0, 9), (20, 29)]
                dlg._undo_clip_edit()
                self.assertEqual([(c.src_start, c.src_end) for c in dlg.polish_cfg.clips], [(0, 9), (20, 29)])

                # Reset -> back to 1 full clip [(0, 29)]
                dlg._reset_clips()
                self.assertEqual([(c.src_start, c.src_end) for c in dlg.polish_cfg.clips], [(0, 29)])

                # Dragging vertical playhead line at pos=0 (even on clip lane y=30) must grab playhead & update preview live
                from PyQt5.QtCore import Qt, QPoint
                from PyQt5.QtGui import QMouseEvent
                dlg.resize(1000, 680)
                tl = dlg.timeline
                tl.resize(700, 74)
                px0 = int(tl._out_pos_to_x(0))
                tl.mousePressEvent(QMouseEvent(QMouseEvent.MouseButtonPress, QPoint(px0, 30), Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
                self.assertEqual(tl._drag_mode, "playhead")
                mid_x = int(tl._out_pos_to_x(25))
                tl.mouseMoveEvent(QMouseEvent(QMouseEvent.MouseMove, QPoint(mid_x, 30), Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
                tl.mouseReleaseEvent(QMouseEvent(QMouseEvent.MouseButtonRelease, QPoint(mid_x, 30), Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
                self.assertGreaterEqual(dlg.current_frame, 20)
                # Frame >= 20 is GREEN in our synthetic video -> preview frame must have updated to GREEN!
                self.assertGreater(dlg._current_src_bgr.mean(axis=(0, 1))[1], 180.0)
            finally:
                dlg.close()


if __name__ == "__main__":
    unittest.main()
