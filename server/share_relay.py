#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Capture 极简纯内存扫码传图中转服务（零第三方依赖，仅用 Python 3 标准库）。

特点：
- 纯内存暂存，绝不落盘写入硬盘；
- 销毁策略：未访问默认 5 分钟自动清理；首次真实 GET 访问后保留 60 秒即彻底销毁（忽略 HEAD 预检，兼容微信预览 + 长按保存）；
- 支持客户端关窗或点击「立即销毁」主动调用 DELETE /i/<token> 立刻从内存清除；
- 上传与删除强制 Bearer Token 鉴权（恒定时间比对），下载链接使用 192-bit 随机 Token；
- 默认仅监听 127.0.0.1:8788，直接挂在现有 Nginx/Caddy 的 HTTPS 反代子路径后即可复用 443 端口，无需新开公网端口。
"""
import hmac
import html
import json
import os
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


def _detect_image_mime(raw: bytes):
    if len(raw) < 12:
        return None, None
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", "png"
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg", "jpg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp", "webp"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif", "gif"
    return None, None


class EphemeralImageStore:
    """线程安全的纯内存阅后即焚图片暂存池。"""

    def __init__(self, max_item_bytes=15 * 1024 * 1024, max_total_bytes=64 * 1024 * 1024,
                 idle_ttl=300.0, post_access_ttl=60.0):
        self.max_item_bytes = int(max_item_bytes)
        self.max_total_bytes = int(max_total_bytes)
        self.idle_ttl = float(idle_ttl)
        self.post_access_ttl = float(post_access_ttl)
        self._lock = threading.Lock()
        self._items = {}  # token -> dict
        self._total_bytes = 0

    def _evict_expired_locked(self, now=None):
        now = time.monotonic() if now is None else now
        expired = [tok for tok, item in self._items.items() if now >= item["expires_at"]]
        for tok in expired:
            item = self._items.pop(tok, None)
            if item is not None:
                self._total_bytes = max(0, self._total_bytes - item["size"])

    def put(self, raw: bytes, mime: str, ext: str, filename: str = ""):
        size = len(raw)
        if size <= 0 or size > self.max_item_bytes:
            raise ValueError(f"图片体积超出限制（最大 {self.max_item_bytes // (1024 * 1024)} MB）")
        now = time.monotonic()
        token = secrets.token_urlsafe(24)
        safe_name = os.path.basename(str(filename or "")).strip() or f"capture.{ext}"
        with self._lock:
            self._evict_expired_locked(now)
            # 超过总内存池上限时，按最早创建时间淘汰旧图
            while self._items and (self._total_bytes + size > self.max_total_bytes):
                oldest_tok = min(self._items.keys(), key=lambda t: self._items[t]["created_at"])
                old = self._items.pop(oldest_tok, None)
                if old is not None:
                    self._total_bytes = max(0, self._total_bytes - old["size"])
            self._items[token] = {
                "data": raw,
                "mime": mime,
                "ext": ext,
                "filename": safe_name,
                "size": size,
                "created_at": now,
                "expires_at": now + self.idle_ttl,
                "accessed": False,
            }
            self._total_bytes += size
        return token

    def peek(self, token: str):
        """只读检查（供 HEAD 预检使用），绝不触发首次访问倒计时。"""
        now = time.monotonic()
        with self._lock:
            self._evict_expired_locked(now)
            item = self._items.get(token)
            if item is None:
                return None
            return {
                "mime": item["mime"],
                "ext": item["ext"],
                "filename": item["filename"],
                "size": item["size"],
                "remaining": max(0.0, item["expires_at"] - now),
            }

    def get(self, token: str, mark_accessed: bool = True):
        """读取图片并在首次真实 GET 访问时缩短剩余存活期为 post_access_ttl（默认 60 秒）。"""
        now = time.monotonic()
        with self._lock:
            self._evict_expired_locked(now)
            item = self._items.get(token)
            if item is None:
                return None
            if mark_accessed and not item["accessed"]:
                item["accessed"] = True
                item["expires_at"] = min(item["expires_at"], now + self.post_access_ttl)
            return {
                "data": item["data"],
                "mime": item["mime"],
                "ext": item["ext"],
                "filename": item["filename"],
                "size": item["size"],
                "remaining": max(0.0, item["expires_at"] - now),
                "accessed": item["accessed"],
            }

    def delete(self, token: str) -> bool:
        with self._lock:
            item = self._items.pop(token, None)
            if item is not None:
                self._total_bytes = max(0, self._total_bytes - item["size"])
                return True
            return False

    def sweep(self):
        with self._lock:
            self._evict_expired_locked()


def render_mobile_preview_html(img_href: str, dl_href: str, size_bytes: int, remaining_sec: int) -> bytes:
    size_kb = max(1, int(round(size_bytes / 1024.0)))
    size_txt = f"{size_kb / 1024.0:.2f} MB" if size_kb >= 1024 else f"{size_kb} KB"
    safe_img = html.escape(img_href, quote=True)
    safe_dl = html.escape(dl_href, quote=True)
    doc = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=4">
<meta name="robots" content="noindex,nofollow">
<title>Capture 扫码收图</title>
<style>
  body{{margin:0;background:#f3f3f3;color:#1b1b1b;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;display:flex;flex-direction:column;align-items:center;padding:16px 14px 28px;box-sizing:border-box;}}
  .card{{width:100%;max-width:720px;background:#fff;border:1px solid #e5e5e5;border-radius:10px;padding:12px;box-sizing:border-box;text-align:center;}}
  img{{max-width:100%;height:auto;border-radius:6px;display:block;margin:0 auto;}}
  .bar{{display:flex;gap:10px;justify-content:center;align-items:center;margin-top:14px;flex-wrap:wrap;}}
  a.btn{{background:#005fb8;color:#fff;text-decoration:none;padding:10px 20px;border-radius:6px;font-size:15px;font-weight:600;}}
  .meta{{margin-top:10px;color:#5c5c5c;font-size:13px;}}
</style>
</head>
<body>
  <div class="card">
    <img src="{safe_img}" alt="Capture Image">
    <div class="bar"><a class="btn" href="{safe_dl}" download>保存原图 ({size_txt})</a></div>
    <div class="meta">微信内可长按上方图片直接保存 · 约 {max(1, int(remaining_sec))} 秒后自动从内存销毁</div>
  </div>
</body>
</html>"""
    return doc.encode("utf-8")


def make_relay_handler(store: EphemeralImageStore, upload_token: str, public_base_url: str = ""):
    expected_token = str(upload_token or "").strip()
    configured_base = str(public_base_url or "").strip().rstrip("/")

    class RelayHandler(BaseHTTPRequestHandler):
        server_version = "CaptureRelay/1.0"

        def log_message(self, fmt, *args):
            # 仅打印状态与路径前缀，绝不把完整一次性 Token 写进日志
            pass

        def _send_security_headers(self):
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("X-Robots-Tag", "noindex, nofollow")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")

        def _send_json(self, status: int, payload: dict):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self._send_security_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _check_auth(self) -> bool:
            if not expected_token:
                return False
            auth = str(self.headers.get("Authorization") or "").strip()
            if not auth.lower().startswith("bearer "):
                return False
            supplied = auth[7:].strip()
            return hmac.compare_digest(supplied, expected_token)

        def _public_base(self) -> str:
            if configured_base:
                return configured_base
            proto = str(self.headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip()
            host = str(self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "127.0.0.1").split(",")[0].strip()
            prefix = str(self.headers.get("X-Forwarded-Prefix") or "").rstrip("/")
            return f"{proto}://{host}{prefix}"

        def _extract_token(self, path: str, prefix: str):
            if not path.startswith(prefix):
                return None
            tok = path[len(prefix):].strip("/")
            if not tok or "/" in tok or len(tok) > 128:
                return None
            return tok

        def do_POST(self):
            parsed = urlparse(self.path)
            if parsed.path.rstrip("/") != "/upload":
                self._send_json(404, {"error": "not_found"})
                return
            if not self._check_auth():
                self._send_json(401, {"error": "unauthorized"})
                return
            try:
                content_len = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(400, {"error": "invalid_content_length"})
                return
            if content_len <= 0 or content_len > store.max_item_bytes:
                self._send_json(413, {"error": "payload_too_large"})
                return
            raw = self.rfile.read(content_len)
            mime, ext = _detect_image_mime(raw)
            if not mime:
                self._send_json(400, {"error": "unsupported_image_format"})
                return
            fname = str(self.headers.get("X-Filename") or f"capture.{ext}")
            try:
                token = store.put(raw, mime, ext, filename=fname)
            except ValueError as e:
                self._send_json(413, {"error": str(e)})
                return
            base = self._public_base()
            self._send_json(200, {
                "token": token,
                "url": f"{base}/v/{token}",
                "image_url": f"{base}/i/{token}",
                "expires_in": int(store.idle_ttl),
                "post_access_ttl": int(store.post_access_ttl),
            })

        def do_HEAD(self):
            parsed = urlparse(self.path)
            if parsed.path.rstrip("/") == "/health":
                self.send_response(200)
                self._send_security_headers()
                self.end_headers()
                return
            tok_i = self._extract_token(parsed.path, "/i/")
            tok_v = self._extract_token(parsed.path, "/v/")
            tok = tok_i or tok_v
            if not tok:
                self.send_response(404)
                self.end_headers()
                return
            meta = store.peek(tok)
            if meta is None:
                self.send_response(404)
                self._send_security_headers()
                self.end_headers()
                return
            self.send_response(200)
            self._send_security_headers()
            if tok_i:
                self.send_header("Content-Type", meta["mime"])
                self.send_header("Content-Length", str(meta["size"]))
            else:
                self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()

        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path.rstrip("/") == "/health":
                self._send_json(200, {"ok": True})
                return
            tok_v = self._extract_token(parsed.path, "/v/")
            if tok_v:
                item = store.get(tok_v, mark_accessed=True)
                if item is None:
                    body = "图片已过期或已销毁。".encode("utf-8")
                    self.send_response(404)
                    self._send_security_headers()
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                page = render_mobile_preview_html(
                    img_href=f"../i/{tok_v}",
                    dl_href=f"../i/{tok_v}?download=1",
                    size_bytes=item["size"],
                    remaining_sec=int(item["remaining"]),
                )
                self.send_response(200)
                self._send_security_headers()
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)
                return

            tok_i = self._extract_token(parsed.path, "/i/")
            if tok_i:
                item = store.get(tok_i, mark_accessed=True)
                if item is None:
                    self.send_response(404)
                    self._send_security_headers()
                    self.end_headers()
                    return
                qs = parse_qs(parsed.query)
                self.send_response(200)
                self._send_security_headers()
                self.send_header("Content-Type", item["mime"])
                self.send_header("Content-Length", str(item["size"]))
                if qs.get("download") == ["1"]:
                    safe_fn = item["filename"].replace('"', "")
                    self.send_header("Content-Disposition", f'attachment; filename="{safe_fn}"')
                self.end_headers()
                self.wfile.write(item["data"])
                return

            self.send_response(404)
            self._send_security_headers()
            self.end_headers()

        def do_DELETE(self):
            parsed = urlparse(self.path)
            tok = self._extract_token(parsed.path, "/i/") or self._extract_token(parsed.path, "/v/")
            if not tok:
                self._send_json(404, {"error": "not_found"})
                return
            if not self._check_auth():
                self._send_json(401, {"error": "unauthorized"})
                return
            deleted = store.delete(tok)
            self._send_json(200, {"deleted": deleted})

    return RelayHandler


def start_relay_server(host="127.0.0.1", port=8788, upload_token="", public_base_url="",
                       idle_ttl=300.0, post_access_ttl=60.0, max_item_mb=15, max_total_mb=64):
    store = EphemeralImageStore(
        max_item_bytes=max_item_mb * 1024 * 1024,
        max_total_bytes=max_total_mb * 1024 * 1024,
        idle_ttl=idle_ttl,
        post_access_ttl=post_access_ttl,
    )
    handler = make_relay_handler(store, upload_token=upload_token, public_base_url=public_base_url)
    httpd = ThreadingHTTPServer((host, int(port)), handler)
    httpd.daemon_threads = True
    stop_evt = threading.Event()

    def _sweeper():
        while not stop_evt.wait(10.0):
            store.sweep()

    t_sweep = threading.Thread(target=_sweeper, daemon=True)
    t_sweep.start()
    httpd._stop_sweeper_evt = stop_evt
    httpd._image_store = store
    return httpd


def main():
    host = os.environ.get("SHARE_HOST", "127.0.0.1")
    port = int(os.environ.get("SHARE_PORT", "8788"))
    token = os.environ.get("SHARE_UPLOAD_TOKEN", "").strip()
    if not token:
        print("错误：必须通过环境变量 SHARE_UPLOAD_TOKEN 设置上传鉴权密钥。", file=sys.stderr)
        sys.exit(2)
    public_base = os.environ.get("PUBLIC_BASE_URL", "").strip()
    idle_ttl = float(os.environ.get("SHARE_IDLE_TTL", "300"))
    post_ttl = float(os.environ.get("SHARE_POST_ACCESS_TTL", "60"))
    max_item_mb = int(os.environ.get("SHARE_MAX_ITEM_MB", "15"))
    max_total_mb = int(os.environ.get("SHARE_MAX_TOTAL_MB", "64"))

    httpd = start_relay_server(
        host=host,
        port=port,
        upload_token=token,
        public_base_url=public_base,
        idle_ttl=idle_ttl,
        post_access_ttl=post_ttl,
        max_item_mb=max_item_mb,
        max_total_mb=max_total_mb,
    )
    print(f"Capture share relay listening on http://{host}:{port} (idle_ttl={idle_ttl}s, post_access_ttl={post_ttl}s)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd._stop_sweeper_evt.set()
        httpd.server_close()


if __name__ == "__main__":
    main()
