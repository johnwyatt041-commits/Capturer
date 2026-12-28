import os
import sys
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import cv2
import numpy as np
import zxingcpp
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QTextCursor
from PyQt5.QtWidgets import QApplication

import capture


class TestQrAndBarcode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication(sys.argv)

    def test_detect_qr_variants_clean_inverted_small_rotated_blurred_colored(self):
        payload = "https://github.com/johnwyatt041-commits/Capturer?lang=中文"
        pm = capture.generate_qr_pixmap(payload, target_size=260, border=3)
        rgb = capture._qimage_to_rgb_array(pm.toImage())

        # 1. Clean QPixmap & ndarray
        res_clean = capture.detect_codes_in_image(pm)
        self.assertTrue(any(r["text"] == payload for r in res_clean), res_clean)

        # 2. Dark-mode inverted QR
        res_inv = capture.detect_codes_in_image(255 - rgb)
        self.assertTrue(any(r["text"] == payload for r in res_inv), res_inv)

        # 3. Small 84x84 QR
        small = cv2.resize(rgb, (84, 84), interpolation=cv2.INTER_AREA)
        res_small = capture.detect_codes_in_image(small)
        self.assertTrue(any(r["text"] == payload for r in res_small), res_small)

        # 4. Rotated 90 degrees
        rot = cv2.rotate(rgb, cv2.ROTATE_90_CLOCKWISE)
        res_rot = capture.detect_codes_in_image(rot)
        self.assertTrue(any(r["text"] == payload for r in res_rot), res_rot)

        # 5. Low-contrast colored QR (green on pale gray)
        colored = np.full_like(rgb, (238, 240, 242))
        colored[rgb[:, :, 0] < 128] = (25, 130, 65)
        res_col = capture.detect_codes_in_image(colored)
        self.assertTrue(any(r["text"] == payload for r in res_col), res_col)

    def test_detect_1d_barcodes_code128_ean13_code39(self):
        cases = [
            (zxingcpp.BarcodeFormat.Code128, "SF1234567890123", "Code 128"),
            (zxingcpp.BarcodeFormat.EAN13, "6901234567892", "EAN-13"),
            (zxingcpp.BarcodeFormat.Code39, "ORDER-2026-AB", "Code 39"),
        ]
        for fmt, text, expected_label in cases:
            bc = zxingcpp.create_barcode(text, fmt)
            img = zxingcpp.write_barcode_to_image(bc, scale=3)
            arr = np.array(img)
            res = capture.detect_codes_in_image(arr)
            self.assertTrue(
                any(r["text"] == text and r["type"] == expected_label for r in res),
                f"Failed {expected_label}: {res}",
            )

    def test_detect_small_1d_barcode_embedded_in_large_screenshot(self):
        bc = zxingcpp.create_barcode("SF1234567890123", zxingcpp.BarcodeFormat.Code128)
        base = np.array(zxingcpp.write_barcode_to_image(bc, scale=2))
        base = cv2.resize(base, (base.shape[1], 50), interpolation=cv2.INTER_NEAREST)
        base_rgb = cv2.cvtColor(base, cv2.COLOR_GRAY2RGB)
        small_bc = cv2.resize(base_rgb, None, fx=0.7, fy=0.7, interpolation=cv2.INTER_LINEAR)
        h, w = small_bc.shape[:2]

        # Horizontal embedded barcode in 1200x800 screenshot
        big = np.full((800, 1200, 3), 250, dtype=np.uint8)
        big[300:300 + h, 450:450 + w] = small_bc
        cv2.rectangle(big, (40, 40), (350, 700), (220, 220, 220), -1)
        res_h = capture.detect_codes_in_image(big)
        self.assertTrue(any(r["text"] == "SF1234567890123" for r in res_h), res_h)

        # Vertical 90-degree rotated embedded barcode in 1200x800 screenshot
        rot_bc = cv2.rotate(small_bc, cv2.ROTATE_90_CLOCKWISE)
        rh, rw = rot_bc.shape[:2]
        big_v = np.full((800, 1200, 3), 250, dtype=np.uint8)
        big_v[200:200 + rh, 600:600 + rw] = rot_bc
        res_v = capture.detect_codes_in_image(big_v)
        self.assertTrue(any(r["text"] == "SF1234567890123" for r in res_v), res_v)

    def test_generate_qr_validation_and_dialog_ui(self):
        with self.assertRaises(ValueError):
            capture.generate_qr_pixmap("   ")
        with self.assertRaises(ValueError):
            capture.generate_qr_pixmap("A" * (capture.QR_MAX_UTF8_BYTES + 1))

        dlg = capture.QrCodeDialog("测试选中文字转二维码 12345")
        self.assertFalse(bool(dlg.windowFlags() & Qt.WindowContextHelpButtonHint))
        self.assertIsNotNone(dlg._qr_pixmap)
        self.assertFalse(dlg._qr_pixmap.isNull())
        self.assertTrue(dlg.btn_copy.isEnabled())
        decoded = capture.detect_codes_in_image(dlg._qr_pixmap)
        self.assertEqual(decoded[0]["text"], "测试选中文字转二维码 12345")

        # Empty input disables action buttons safely
        dlg.text_edit.setPlainText("")
        self.assertFalse(dlg.btn_copy.isEnabled())
        dlg.close()

    def test_ocr_dialog_selected_or_all_text_prefers_selection(self):
        dlg = capture.OcrResultDialog("第一行 ABC 123\n第二行 XYZ")
        self.assertEqual(dlg._selected_or_all_text(dlg.source_edit), "第一行 ABC 123\n第二行 XYZ")
        cur = dlg.source_edit.textCursor()
        cur.setPosition(4)
        cur.setPosition(11, QTextCursor.KeepAnchor)
        dlg.source_edit.setTextCursor(cur)
        self.assertEqual(dlg._selected_or_all_text(dlg.source_edit), "ABC 123")
        dlg.close()


if __name__ == "__main__":
    unittest.main()
