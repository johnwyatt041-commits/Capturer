import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QColor, QPixmap
from PyQt5.QtWidgets import QApplication

import capture
from server import share_relay


def _make_sample_pixmap(w=120, h=80, color="#005FB8"):
    pm = QPixmap(w, h)
    pm.fill(QColor(color))
    return pm


class TestDualModeImageShareQr(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication(sys.argv)

    def test_lan_share_server_serves_preview_and_original_and_stops(self):
        pm = _make_sample_pixmap()
        png = capture._pixmap_to_png_bytes(pm)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))

        srv = capture.LanImageShareServer(png, filename="demo.png", bind_host="127.0.0.1")
        port = srv.start()
        try:
            self.assertGreater(port, 0)
            # Preview HTML
            with urllib.request.urlopen(srv.url_for_ip("127.0.0.1"), timeout=5) as resp:
                html_body = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200)
                self.assertIn("no-store", resp.headers.get("Cache-Control", ""))
                self.assertIn("保存原图", html_body)

            # Raw PNG download
            dl_url = f"http://127.0.0.1:{port}/i/{srv.token}?download=1"
            with urllib.request.urlopen(dl_url, timeout=5) as resp:
                got = resp.read()
                self.assertEqual(got, png)
                self.assertIn("attachment", resp.headers.get("Content-Disposition", ""))

            # Wrong token -> 404
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/i/wrong_token", timeout=5)
            self.assertEqual(ctx.exception.code, 404)
        finally:
            srv.stop()

        # After stop, connection is refused
        with self.assertRaises(Exception):
            urllib.request.urlopen(f"http://127.0.0.1:{port}/i/{srv.token}", timeout=1.5)

    def test_ubuntu_relay_auth_head_post_access_ttl_and_delete(self):
        secret = "test_upload_secret_123456"
        httpd = share_relay.start_relay_server(
            host="127.0.0.1", port=0, upload_token=secret,
            idle_ttl=10.0, post_access_ttl=0.35,
        )
        port = httpd.server_address[1]
        base = f"http://127.0.0.1:{port}"
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            png = capture._pixmap_to_png_bytes(_make_sample_pixmap())

            # 1) Non-HTTPS external URL rejected by client policy
            with self.assertRaises(ValueError):
                capture.upload_image_to_share_server(png, "http://example.com/share", secret)

            # 2) Wrong token -> 401
            with self.assertRaises(RuntimeError) as ctx_auth:
                capture.upload_image_to_share_server(png, base, "wrong_secret")
            self.assertIn("401", str(ctx_auth.exception))

            # 3) Non-image bytes rejected -> 400
            req_bad = urllib.request.Request(
                f"{base}/upload", data=b"not a real image payload", method="POST",
                headers={"Authorization": f"Bearer {secret}"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_bad:
                urllib.request.urlopen(req_bad, timeout=5)
            self.assertEqual(ctx_bad.exception.code, 400)

            # 4) Valid upload -> HEAD does NOT trigger post-access TTL countdown
            res = capture.upload_image_to_share_server(png, base, secret, filename="shot.png")
            tok = res["token"]
            req_head = urllib.request.Request(f"{base}/i/{tok}", method="HEAD")
            with urllib.request.urlopen(req_head, timeout=5) as resp_h:
                self.assertEqual(resp_h.status, 200)
            time.sleep(0.45)  # Longer than post_access_ttl=0.35s, but HEAD must NOT have started it!
            # First real GET still works, AND immediate second GET (e.g. WeChat long-press save) also works!
            with urllib.request.urlopen(f"{base}/v/{tok}", timeout=5) as r1:
                self.assertEqual(r1.status, 200)
            with urllib.request.urlopen(f"{base}/i/{tok}", timeout=5) as r2:
                self.assertEqual(r2.read(), png)

            # After post_access_ttl (0.35s) elapses from first GET -> auto destroyed (404)
            time.sleep(0.45)
            with self.assertRaises(urllib.error.HTTPError) as ctx_exp:
                urllib.request.urlopen(f"{base}/i/{tok}", timeout=5)
            self.assertEqual(ctx_exp.exception.code, 404)

            # 5) Immediate DELETE destroys before expiry
            res2 = capture.upload_image_to_share_server(png, base, secret, filename="shot2.png")
            tok2 = res2["token"]
            self.assertTrue(capture.delete_from_share_server(base, tok2, secret))
            with self.assertRaises(urllib.error.HTTPError) as ctx_del:
                urllib.request.urlopen(f"{base}/i/{tok2}", timeout=5)
            self.assertEqual(ctx_del.exception.code, 404)
        finally:
            httpd._stop_sweeper_evt.set()
            httpd.shutdown()
            httpd.server_close()

    def test_dialog_defaults_to_lan_and_token_is_dpapi_protected(self):
        self.assertIn("share_server_token", capture._SECRET_SETTINGS_KEYS)
        pm = _make_sample_pixmap()
        dlg = capture.ImageShareQrDialog(pm)
        try:
            self.assertFalse(bool(dlg.windowFlags() & Qt.WindowContextHelpButtonHint))
            self.assertTrue(dlg.btn_mode_lan.isChecked())
            self.assertIsNotNone(dlg._lan_server)
            self.assertIsNotNone(dlg._qr_pixmap)
            self.assertTrue(dlg._current_url.startswith("http://"))
            decoded = capture.detect_codes_in_image(dlg._qr_pixmap)
            self.assertEqual(decoded[0]["text"], dlg._current_url)
            port = dlg._lan_server.port
            tok = dlg._lan_server.token
        finally:
            dlg.close()
        # Dialog close stops LAN server immediately
        self.assertIsNone(dlg._lan_server)
        with self.assertRaises(Exception):
            urllib.request.urlopen(f"http://127.0.0.1:{port}/i/{tok}", timeout=1.0)


if __name__ == "__main__":
    unittest.main()
