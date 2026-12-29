# -*- coding: utf-8 -*-
"""P1 回归与验收测试（划词/多语、线程安全/401/回退、坐标/长图/文字撤销/裁剪、视频与GIF导出）。"""
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

import cv2
import numpy as np

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QPoint, QRect, QSize, Qt
from PyQt5.QtGui import QColor, QFont, QImage, QPixmap
from PyQt5.QtWidgets import QApplication

import capture

_QAPP = None


def _ensure_qapp():
    global _QAPP
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    _QAPP = app
    return app


def _make_exact_row(text, x0=10, y0=10, char_w=20, h=24):
    """构造具备真实对齐字符框的 OcrRow（组合音标共享基字符框）。"""
    clusters = capture._split_grapheme_clusters(text)
    rects = [QRect(x0, y0, char_w, h) for _ in range(len(text))]
    cur = x0
    for s, e in clusters:
        r = QRect(cur, y0, char_w, h)
        for k in range(s, e):
            rects[k] = QRect(r)
        cur += char_w
    row_rect = QRect(x0, y0, max(1, cur - x0), h)
    return capture.OcrRow(text, row_rect, rects, word_spans=[(0, len(text), row_rect)], exact_chars=True)


class TestP1Item6OcrSelectionAndLanguages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_qapp()

    def test_caret_half_open_selection_bidirectional_and_zoom_invariant(self):
        # 1) ABC 拖选 AB（正向、反向、放大 1.5x 与缩小 0.5x 均不多选 C）
        row = _make_exact_row("ABC", x0=10, y0=10, char_w=20, h=24)
        doc = capture.OcrDoc([row], QSize(200, 60))
        for scale in (0.5, 1.0, 1.5, 2.0):
            # A: [10,30), B: [30,50), C: [50,70)
            # 在屏幕缩放后反算图像坐标
            lx_start = (12 * scale) / scale  # A 左半
            lx_end = (55 * scale) / scale    # 刚进入 C 左半（未过 C 中点 60）
            c_start = capture.ocr_doc_caret_at(doc, lx_start, 20)
            c_end = capture.ocr_doc_caret_at(doc, lx_end, 20)
            sel_fwd = capture.ocr_doc_select_between_carets(doc, c_start, c_end)
            sel_bwd = capture.ocr_doc_select_between_carets(doc, c_end, c_start)
            self.assertEqual(capture.ocr_doc_selected_text(doc, sel_fwd), "AB")
            self.assertEqual(capture.ocr_doc_selected_text(doc, sel_bwd), "AB")

        # 2) 订单号中间几位 ORD-2026-8842 -> 精确选 2026
        ord_row = _make_exact_row("ORD-2026-8842", x0=0, y0=0, char_w=10, h=20)
        ord_doc = capture.OcrDoc([ord_row], QSize(200, 40))
        # '2' 在 index 4 ([40,50)), '6' 在 index 7 ([70,80))
        c1 = capture.ocr_doc_caret_at(ord_doc, 41, 10)
        c2 = capture.ocr_doc_caret_at(ord_doc, 79, 10)
        self.assertEqual(capture.ocr_doc_selected_text(ord_doc, capture.ocr_doc_select_between_carets(ord_doc, c1, c2)), "2026")
        self.assertEqual(capture.ocr_doc_selected_text(ord_doc, capture.ocr_doc_select_between_carets(ord_doc, c2, c1)), "2026")

        # 3) 中文与泰语、越南语 NFD 组合音标不可被割开
        vn_nfd = "Tie\u0302\u0301ng"  # 'e' + 2 combining marks
        vn_row = _make_exact_row(vn_nfd, x0=0, y0=0, char_w=20, h=24)
        stops = capture.ocr_doc_row_caret_stops(vn_row)
        # 合法插入点只能落在字素簇边界：T|i|ế|n|g -> [0, 1, 2, 5, 6, 7]
        self.assertEqual(stops, [0, 1, 2, 5, 6, 7])

        th = "กิ้ด"  # ก + ิ + ้ + ด -> 2 clusters
        th_row = _make_exact_row(th, x0=0, y0=0, char_w=20, h=24)
        self.assertEqual(capture.ocr_doc_row_caret_stops(th_row), [0, 3, 4])

    def test_word_snapping_when_no_exact_char_rects_and_tesseract_alignment_gate(self):
        # 无真实字符框时按真实词框吸附，绝不把估算框当逐字坐标
        w1 = QRect(0, 0, 50, 20)
        w2 = QRect(60, 0, 60, 20)
        row = capture.OcrRow(
            "Hello World",
            QRect(0, 0, 120, 20),
            capture._estimate_char_rects(QRect(0, 0, 120, 20), "Hello World"),
            word_spans=[(0, 5, w1), (5, 6, QRect(50, 0, 10, 20)), (6, 11, w2)],
            exact_chars=False,
        )
        self.assertEqual(capture.ocr_doc_row_caret_stops(row), [0, 5, 6, 11])

        # 局部按需 Tesseract 字符框：文本不对齐时必须拒绝采用，保持词级吸附
        arr = np.full((40, 140, 3), 255, dtype=np.uint8)
        row._tess_char_checked = False
        with mock.patch.object(capture.pytesseract, "image_to_boxes", return_value="X 0 0 10 20 0\nY 10 0 20 20 0\n"):
            ok = capture.refine_ocr_row_char_rects(row, arr, lang_str="eng")
        self.assertFalse(ok)
        self.assertFalse(row.has_exact_char_rects)

        # 文本精确对齐时才启用真实字符框
        row2 = capture.OcrRow(
            "AB", QRect(10, 10, 40, 20), capture._estimate_char_rects(QRect(10, 10, 40, 20), "AB"),
            word_spans=[(0, 2, QRect(10, 10, 40, 20))], exact_chars=False,
        )
        fake_boxes = "A 16 16 36 40 0\nB 38 16 58 40 0\n"
        with mock.patch.object(capture.pytesseract, "image_to_boxes", return_value=fake_boxes):
            ok2 = capture.refine_ocr_row_char_rects(row2, arr, lang_str="eng")
        self.assertTrue(ok2)
        self.assertTrue(row2.has_exact_char_rects)
        self.assertEqual(capture.ocr_doc_row_caret_stops(row2), [0, 1, 2])

    def test_fuzzy_punct_alignment_and_ink_valley_fallback_unlock_subline_selection(self):
        # 含全角标点与混合数字的真实渲染行：即使 Tesseract 未命中，也能通过像素墨水谷底对齐选中行内子串而非只能全选
        from PIL import Image, ImageDraw, ImageFont
        txt = "订单号：SF1234567890（已发货）"
        font_path = r"C:\Windows\Fonts\msyh.ttc"
        if os.path.exists(font_path):
            pil_img = Image.new("RGB", (560, 48), (255, 255, 255))
            draw = ImageDraw.Draw(pil_img)
            draw.text((12, 10), txt, fill=(25, 25, 25), font=ImageFont.truetype(font_path, 18))
            arr = np.array(pil_img, dtype=np.uint8)
        else:
            txt = "ORD:SF1234567890(OK)"
            arr = np.full((48, 560, 3), 255, dtype=np.uint8)
            cv2.putText(arr, txt, (12, 34), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (25, 25, 25), 2, cv2.LINE_AA)
        gray = arr.mean(axis=2)
        ys, xs = np.where(gray < 245)
        rect = QRect(int(xs.min()), int(ys.min()), int(xs.max() - xs.min() + 1), int(ys.max() - ys.min() + 1))

        # 1) 真实像素回退（模拟 Tesseract 未命中或未安装）
        row = capture.OcrRow(
            txt, rect, capture._estimate_char_rects(rect, txt),
            word_spans=[(0, len(txt), rect)], exact_chars=False,
        )
        with mock.patch.object(capture.pytesseract, "image_to_boxes", return_value=""):
            ok = capture.refine_ocr_row_char_rects(row, arr)
        self.assertTrue(ok)
        self.assertTrue(row.has_exact_char_rects)
        doc = capture.OcrDoc([row], QSize(560, 48))
        idx0 = txt.index("SF1234567890")
        idx1 = idx0 + len("SF1234567890") - 1
        c0 = capture.ocr_doc_caret_at(doc, row.char_rects[idx0].left() + 1, rect.center().y())
        c1 = capture.ocr_doc_caret_at(doc, row.char_rects[idx1].right(), rect.center().y())
        got = capture.ocr_doc_selected_text(doc, capture.ocr_doc_select_between_carets(doc, c0, c1))
        self.assertEqual(got, "SF1234567890")

        # 2) 全角/半角标点差异（： vs :，（） vs ()）应通过 SequenceMatcher 锚点对齐
        row_t = capture.OcrRow(
            "A：B（C）", QRect(10, 10, 120, 24),
            capture._estimate_char_rects(QRect(10, 10, 120, 24), "A：B（C）"),
            word_spans=[(0, 6, QRect(10, 10, 120, 24))], exact_chars=False,
        )
        blank = np.full((50, 160, 3), 255, dtype=np.uint8)
        fake_half = "\n".join([
            "A 16 16 32 40 0",
            ": 34 16 44 40 0",
            "B 46 16 62 40 0",
            "( 64 16 74 40 0",
            "C 76 16 92 40 0",
            ") 94 16 104 40 0",
        ]) + "\n"
        with mock.patch.object(capture.pytesseract, "image_to_boxes", return_value=fake_half):
            ok_t = capture.refine_ocr_row_char_rects(row_t, blank, lang_str="eng")
        self.assertTrue(ok_t)
        self.assertEqual(capture.ocr_doc_row_caret_stops(row_t), [0, 1, 2, 3, 4, 5, 6])

    def test_vietnamese_support_and_manual_thai_vietnamese_no_low_conf_gate(self):
        codes = [c for c, _ in capture.SUPPORTED_LANGUAGES]
        self.assertIn("vi", codes)
        self.assertIn("vi", capture._AI_LANG_NAMES)

        # 手动选泰语或越南语时，即使 RapidOCR 高置信度误识成乱码英文，也应由 Tesseract 替换
        rapid_lines = [[[[0, 0], [120, 0], [120, 24], [0, 24]], "MISREAD_ENG", 0.96]]
        tess_words = [[[[0, 0], [120, 0], [120, 24], [0, 24]], "Tiếng Việt", 0.78]]
        fused = capture._fuse_rapid_and_tesseract(rapid_lines, tess_words, QSize(200, 50), prefer_tess=True)
        self.assertEqual(len(fused), 1)
        self.assertIn("Tiếng", fused[0][1])


class TestP1Item7WorkersFallbackAuthAndNoDefaultForward(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_qapp()

    def test_ai_ocr_empty_result_falls_back_to_local_ocr(self):
        arr = np.full((80, 240, 3), 255, dtype=np.uint8)
        cv2.putText(arr, "FALLBACK99", (15, 55), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (10, 10, 10), 2, cv2.LINE_AA)
        qimg = QImage(arr.data, 240, 80, 240 * 3, QImage.Format_RGB888).copy()
        out = []
        with mock.patch.object(capture, "ai_ocr_recognize", return_value="   "):
            w = capture.OcrWorker(qimg, use_ai=True, fast=True)
            w.ocr_done.connect(out.append)
            w.run()
        self.assertIn("回退本地", w.ocr_warning)
        self.assertTrue(out and "99" in out[0], f"unexpected fallback output: {out}")

    def test_401_auth_error_does_not_fan_out_retries(self):
        call_count = {"n": 0}

        def _fake_batch(*_args, **_kwargs):
            call_count["n"] += 1
            raise capture.TranslationAuthError("HTTP 401")

        def _fake_single(*_args, **_kwargs):
            call_count["n"] += 1
            raise capture.TranslationAuthError("HTTP 401")

        with mock.patch.object(capture, "ai_translate_batch", side_effect=_fake_batch), \
             mock.patch.object(capture, "ai_translate_single_chunk", side_effect=_fake_single):
            worker = capture.RowTranslationWorker(["Hello one", "Hello two", "Hello three"], "zh-CN", use_ai=True)
            done_flags = []
            worker.all_done.connect(done_flags.append)
            worker.run()
        self.assertEqual(call_count["n"], 1)
        self.assertEqual(done_flags, [False])

    def test_online_translate_failure_does_not_forward_to_mymemory_by_default(self):
        called_urls = []

        def _fake_urlopen(req, timeout=6):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            called_urls.append(url)
            raise OSError("network down")

        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            with self.assertRaises(RuntimeError):
                capture.translate_single_chunk("confidential text", "zh-CN")

        self.assertEqual(len(called_urls), 1)
        self.assertIn("translate.googleapis.com", called_urls[0])
        self.assertFalse(any("mymemory" in u for u in called_urls))

    def test_ocr_dialog_ignores_stale_worker_results_and_clears_ref(self):
        dlg = capture.OcrResultDialog("Hello", None, auto_translate=False)
        w1 = mock.MagicMock()
        w2 = mock.MagicMock()
        dlg.current_worker = w2
        dlg._trans_gen = 2
        # 旧 worker w1/gen=1 的结果不得覆盖 UI
        dlg._on_translation_finished("STALE_RESULT", "en", worker=w1, gen=1)
        self.assertEqual(dlg.target_edit.toPlainText(), "")
        self.assertIs(dlg.current_worker, w2)
        # 当前 worker 完成后更新 UI 并清除引用
        dlg._on_translation_finished("FRESH_RESULT", "en", worker=w2, gen=2)
        self.assertEqual(dlg.target_edit.toPlainText(), "FRESH_RESULT")
        self.assertIsNone(dlg.current_worker)
        dlg.close()


class TestP1Item8CoordinatesLongshotUndoCrop(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_qapp()

    def test_pixmap_copy_logical_handles_hidpi_dpr(self):
        # 构造 300x150 物理像素图，设置 DPR=1.5 -> 逻辑尺寸 200x100
        pm = QPixmap(300, 150)
        pm.fill(QColor(255, 255, 255))
        pm.setDevicePixelRatio(1.5)
        cropped = capture._pixmap_copy_logical(pm, QRect(20, 10, 100, 50))
        self.assertEqual(cropped.width(), 150)
        self.assertEqual(cropped.height(), 75)

    def test_text_edit_undo_restores_old_text_in_place(self):
        class _DummyInline:
            def __init__(self):
                self.visible = False
                self.active_edit_ref = None
                self.current_color = QColor(0, 0, 0)
                self.bg_enabled = False
                self.bg_color = QColor(255, 255, 255)
                self.user_width = None
                self.user_height = None
                self._rect = QRect(10, 10, 100, 30)
                self._text = ""
                self.text_edit = mock.MagicMock()
                self.text_edit.toPlainText.side_effect = lambda: self._text
                self.text_edit.font.return_value = QFont("Arial", 14)

            def isVisible(self):
                return self.visible

            def start_editing(self, rect, existing_edit=None, start_in_text_mode=True):
                self.visible = True
                self.active_edit_ref = existing_edit
                self._rect = QRect(rect)
                self._text = existing_edit["text"] if existing_edit else ""

            def set_editing_text(self, *_args, **_kwargs):
                pass

            def get_text_rect(self):
                return QRect(self._rect)

            def hide(self):
                self.visible = False

        class _Canvas(capture._CanvasEditingMixin):
            def __init__(self):
                self.edits = [
                    {"type": "TEXT", "pos": QPoint(10, 10), "rect": QRect(10, 10, 80, 24),
                     "text": "OLD_LABEL", "color": QColor(0, 0, 0), "font": QFont("Arial", 14),
                     "fontFamily": "Arial", "fontSize": 14, "bold": False, "italic": False,
                     "bgEnabled": False, "bgColor": QColor(255, 255, 255),
                     "user_width": None, "user_height": None},
                    {"type": "LINE", "start": QPoint(0, 0), "end": QPoint(50, 50)},
                ]
                self.undo_stack = []
                self.redo_stack = []
                self.inline_editor = _DummyInline()

            def _snapshot_state(self):
                return capture.clone_edits(self.edits)

            def update(self):
                pass

            def isVisible(self):
                return False

        c = _Canvas()
        c._open_existing_text_edit(0)
        c.inline_editor._text = "NEW_LABEL"
        c._commit_inline_text_edit()

        # 原位替换（仍在索引 0，未跑到索引 1）
        self.assertEqual(c.edits[0]["text"], "NEW_LABEL")
        self.assertEqual(c.edits[1]["type"], "LINE")
        # 撤销快照完整保留旧文字
        self.assertEqual(len(c.undo_stack), 1)
        restored = c.undo_stack.pop()
        self.assertEqual(restored[0]["text"], "OLD_LABEL")

    def test_crop_move_and_locked_ratio_clamped_without_deformation(self):
        class _CropHost(capture._CanvasEditingMixin):
            pass

        host = _CropHost()
        bounds = QRect(0, 0, 400, 300)
        host.crop_drag_start_rect = QRect(100, 80, 160, 90)  # 16:9
        host.crop_drag_start_pos = QPoint(150, 120)
        host.crop_ratio = (16, 9)

        # 拖动移出左上/右下边界：整体夹在图内，宽高与比例完全不变
        host.crop_drag_handle = "move"
        r_tl = host._compute_updated_crop_rect(QPoint(-500, -500), bounds)
        self.assertEqual(r_tl, QRect(0, 0, 160, 90))
        r_br = host._compute_updated_crop_rect(QPoint(999, 999), bounds)
        self.assertEqual(r_br, QRect(240, 210, 160, 90))

        # 锁定比例缩放贴边：不越界且保持 16:9 比例
        host.crop_drag_handle = "br"
        r_sz = host._compute_updated_crop_rect(QPoint(1000, 1000), bounds)
        self.assertTrue(bounds.contains(r_sz))
        self.assertAlmostEqual(r_sz.width() / r_sz.height(), 16.0 / 9.0, delta=0.05)

    def test_longshot_stitch_exact_and_flags_low_confidence(self):
        # 1) 构造 3 帧带真实纹理重叠的滚动画面：应精确拼接且低置信度数为 0
        rng = np.random.default_rng(42)
        tall = rng.integers(0, 255, size=(420, 200, 3), dtype=np.uint8)
        f1 = tall[0:200, :]
        f2 = tall[80:280, :]
        f3 = tall[160:360, :]
        stitched, stats = capture.stitch_scroll_frame_images([f1, f2, f3])
        self.assertIsNotNone(stitched)
        self.assertEqual(stats["low_confidence_frames"], 0)
        self.assertAlmostEqual(stitched.shape[0], 360, delta=4)

        # 2) 完全不相关噪声帧：必须标记 low_confidence_frames > 0，不静默当成正常拼接
        u1 = rng.integers(0, 255, size=(160, 200, 3), dtype=np.uint8)
        u2 = rng.integers(0, 255, size=(160, 200, 3), dtype=np.uint8)
        _, stats_bad = capture.stitch_scroll_frame_images([u1, u2])
        self.assertGreater(stats_bad["low_confidence_frames"], 0)

    def test_snipaste_toolbar_streamlined_buttons_and_translate_icon(self):
        tb = capture.SnipasteToolbar()
        try:
            for removed in ("btn_crop", "btn_history", "btn_win_pin", "btn_close", "btn_pin"):
                self.assertFalse(hasattr(tb, removed), f"{removed} should be removed from SnipasteToolbar")
            for kept in ("btn_rect_ellipse", "btn_rotate", "btn_ocr", "btn_ocr_translate",
                         "btn_scroll", "btn_record", "btn_save", "btn_copy"):
                self.assertTrue(hasattr(tb, kept), f"{kept} should remain on SnipasteToolbar")
            tb.refresh_tooltips({})
            pm = capture.VectorIconFactory.create_pixmap("translate", QColor("#1D1D1F"), size=44)
            self.assertFalse(pm.isNull())
            img = pm.toImage()
            non_transparent = sum(
                1 for y in range(img.height()) for x in range(img.width())
                if QColor.fromRgba(img.pixel(x, y)).alpha() > 0
            )
            self.assertGreater(non_transparent, 80)
        finally:
            tb.close()


class TestP1Item9VideoAndGifExport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_qapp()

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="cap_vid_test_")

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _make_avi(self, path, frames=12, w=120, h=80):
        writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"XVID"), 15.0, (w, h))
        self.assertTrue(writer.isOpened())
        for i in range(frames):
            img = np.full((h, w, 3), (i * 15) % 255, dtype=np.uint8)
            cv2.putText(img, str(i), (20, 50), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (255, 255, 255), 2)
            writer.write(img)
        writer.release()

    def test_container_detection_and_real_avi_to_mp4_transcode(self):
        avi_path = os.path.join(self.tmp_dir, "src.avi")
        self._make_avi(avi_path)
        self.assertEqual(capture.detect_video_container(avi_path), "avi")

        mp4_path = os.path.join(self.tmp_dir, "out.mp4")
        ok = capture.transcode_avi_to_mp4(avi_path, mp4_path)
        if ok:
            self.assertEqual(capture.detect_video_container(mp4_path), "mp4")
        else:
            # 若本机无 MP4 编码器，绝不得留下伪造后缀的 .mp4 文件
            self.assertFalse(os.path.exists(mp4_path))

    def test_gif_background_worker_memory_cap_and_clipboard_persistence_after_close(self):
        avi_path = os.path.join(self.tmp_dir, "clip.avi")
        self._make_avi(avi_path, frames=20)
        gif_path = os.path.join(self.tmp_dir, "out.gif")

        # 后台线程 + 帧数/内存上限
        results = []
        worker = capture.GifExportWorker(avi_path, gif_path, max_fps=10, scale=0.8, max_frames=5, max_memory_mb=16)
        worker.done.connect(results.append)
        worker.run()
        self.assertEqual(results, [gif_path])
        self.assertTrue(os.path.isfile(gif_path))
        self.assertGreater(os.path.getsize(gif_path), 0)

        # 复制 GIF 到剪贴板后关闭预览窗：剪贴板引用的文件必须保留，非剪贴板临时预览 GIF 可清理
        with mock.patch.object(capture, "REC_TEMP_FOLDER", self.tmp_dir), \
             mock.patch.object(capture.QMessageBox, "information"):
            dlg = capture.RecordingExportDialog(
                {"video_path": avi_path, "fps": 15.0, "duration": 1.3, "width": 120, "height": 80}
            )
            dlg.temp_gif_path = gif_path
            # 触发复制（同步走已缓存 gif_path 路径）
            clip_gif = os.path.join(self.tmp_dir, "clip_gif_test.gif")
            shutil.copyfile(gif_path, clip_gif)
            dlg._clipboard_gif_paths.add(os.path.abspath(clip_gif))
            dlg.close()
            self.assertTrue(os.path.isfile(clip_gif))
            self.assertFalse(os.path.exists(gif_path))


if __name__ == "__main__":
    unittest.main(verbosity=2)
