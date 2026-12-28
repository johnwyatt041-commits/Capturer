# -*- coding: utf-8 -*-
"""
text_drawer.py - macOS 风格冰晶毛玻璃文本储藏柜 (Text Drawer)
与 PinDrawerWindow 组成屏幕右侧「上图下文」双独立抽屉，互斥展开。
支持：
- 纯文本、带格式富文本（粗体/斜体/下划线/颜色/高亮/字号/链接/列表）、Emoji 与内嵌图片
- 鼠标悬停卡片自动放大毛玻璃预览（清晰阅读长文本与富文本排版）
- 单击卡片一键复制（保留富文本 + 纯文本，不抢占外部对话框焦点）
- 内部拖拽弹簧排序，拖出抽屉直接 OLE 拖放到外部对话框（支持设置拖出后保留/移除、拖动时是否同步剪贴板，绝不自动模拟粘贴）
- 悬停 Ctrl+V 粘贴入柜、外部拖入文本/HTML/txt、内置富文本与 Emoji 编辑器（右键编辑 / 新建）
"""

import base64
import ctypes
from ctypes import wintypes
import html as _html_mod
import json
import logging
import math
import os
import re
import sys
import tempfile
import time
import uuid

import cv2
import numpy as np
from PyQt5.QtCore import (
    Qt, QPoint, QPointF, QRect, QRectF, QSize, QTimer,
    QPropertyAnimation, QEasingCurve, pyqtProperty, QMimeData, QEvent,
)
from PyQt5.QtGui import (
    QPainter, QColor, QPen, QBrush, QPixmap, QImage, QFont,
    QPainterPath, QLinearGradient, QCursor, QDrag, QTextDocument,
    QTextCharFormat, QTextCursor, QTextImageFormat, QAbstractTextDocumentLayout,
    QKeySequence,
)
from PyQt5.QtWidgets import (
    QWidget, QApplication, QMenu, QToolTip, QMessageBox, QDialog,
    QVBoxLayout, QHBoxLayout, QLabel, QLineEdit, QTextEdit, QPushButton,
    QToolButton, QColorDialog, QComboBox, QCheckBox, QFileDialog,
    QFrame, QGridLayout, QScrollArea, QWidgetAction,
)

# ==========================================
# Win32 常量（置顶自愈）
# ==========================================
_HWND_TOPMOST = -1
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOACTIVATE = 0x0010
_SWP_SHOWWINDOW = 0x0040
_GWL_EXSTYLE = -20
_WS_EX_TOPMOST = 0x00000008
_GW_HWNDPREV = 3
_DWMWA_CLOAKED = 14
_SW_SHOWNOACTIVATE = 4

# ==========================================
# 数据目录（与 pin_drawer.py / capture.py 保持一致）
# ==========================================
if getattr(sys, "frozen", False):
    _BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    _BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _resolve_text_drawer_data_dir(base_dir):
    env_dir = os.environ.get("CAPTURE_DATA_DIR", "").strip()
    if env_dir:
        return env_dir
    try:
        with tempfile.TemporaryFile(dir=base_dir):
            return base_dir
    except OSError:
        local_root = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(local_root, "Capture")


DATA_DIR = _resolve_text_drawer_data_dir(_BASE_DIR)
TEXT_DRAWER_DIR = os.path.join(DATA_DIR, "capture_text_drawer")
TEXT_INDEX_FILE = os.path.join(TEXT_DRAWER_DIR, "text_index.json")

_TEXT_FONT_FAMILY = None


def _text_ui_font(point_size=9, weight=QFont.Normal):
    global _TEXT_FONT_FAMILY
    if _TEXT_FONT_FAMILY is None:
        from PyQt5.QtGui import QFontDatabase
        fams = set(QFontDatabase().families())
        for name in ("Segoe UI Variable Text", "Microsoft YaHei UI", "Segoe UI", "Microsoft YaHei"):
            if name in fams:
                _TEXT_FONT_FAMILY = name
                break
        if _TEXT_FONT_FAMILY is None:
            _TEXT_FONT_FAMILY = QApplication.font().family()
    f = QFont(_TEXT_FONT_FAMILY, -1, int(weight))
    f.setPointSizeF(max(1.0, float(point_size)))
    f.setStyleStrategy(QFont.PreferAntialias | QFont.PreferQuality)
    return f


# ==========================================
# 富文本处理与检测工具
# ==========================================
_RICH_STYLE_PATTERN = re.compile(
    r"<(b|strong|i|em|u|s|strike|del|a|ul|ol|li|h[1-6]|img|table|blockquote|code|pre)\b"
    r"|font-weight\s*:\s*(bold|[6-9]00)"
    r"|font-style\s*:\s*italic"
    r"|text-decoration\s*:\s*(underline|line-through)"
    r"|background(?:-color)?\s*:\s*(?!transparent|rgba?\(\s*0\s*,\s*0\s*,\s*0\s*,\s*0\s*\)|#ffffff\b|white\b)"
    r"|(?<![a-z-])color\s*:\s*(?!#000000\b|#000\b|black\b|inherit\b|rgb\(\s*0\s*,\s*0\s*,\s*0\s*\))",
    re.IGNORECASE,
)
_IMG_TAG_PATTERN = re.compile(r"<img\b", re.IGNORECASE)
_SCRIPT_STYLE_PATTERN = re.compile(r"<(script|iframe|object|embed)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_EVENT_ATTR_PATTERN = re.compile(r"\son[a-z]+\s*=\s*(['\"]).*?\1", re.IGNORECASE | re.DOTALL)
_CF_FRAGMENT_PATTERN = re.compile(r"<!--StartFragment-->(.*?)<!--EndFragment-->", re.IGNORECASE | re.DOTALL)


def sanitize_rich_html(raw_html):
    """清洗外部粘贴/拖入的 HTML，去掉脚本与危险事件属性，保留排版格式、颜色与图片。"""
    if not raw_html:
        return ""
    frag = _CF_FRAGMENT_PATTERN.search(raw_html)
    text = frag.group(1) if frag else raw_html
    text = _SCRIPT_STYLE_PATTERN.sub("", text)
    text = _EVENT_ATTR_PATTERN.sub("", text)
    return text.strip()


def detect_rich_metadata(html_str):
    """检测 HTML 是否包含有意义的富文本样式或内嵌图片，返回 (is_rich, has_images)。"""
    if not html_str or not html_str.strip():
        return False, False
    has_img = bool(_IMG_TAG_PATTERN.search(html_str))
    is_rich = has_img or bool(_RICH_STYLE_PATTERN.search(html_str))
    return is_rich, has_img


def plain_to_basic_html(plain_text):
    escaped = _html_mod.escape(plain_text or "")
    return escaped.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")


def _image_to_data_uri(img_or_pix, max_side=480):
    """将 QImage/QPixmap 转为内嵌 PNG data URI，保证富文本自包含便携不丢图。"""
    if isinstance(img_or_pix, QPixmap):
        qimg = img_or_pix.toImage()
    else:
        qimg = img_or_pix
    if qimg is None or qimg.isNull():
        return ""
    if max(qimg.width(), qimg.height()) > max_side:
        qimg = qimg.scaled(max_side, max_side, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    from PyQt5.QtCore import QBuffer, QIODevice
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    qimg.save(buf, "PNG")
    b64 = base64.b64encode(bytes(buf.data())).decode("ascii")
    return f"data:image/png;base64,{b64}"


def _build_mime_data_for_item(item, plain_only=False):
    """为文本条目构造标准 QMimeData（同时支持纯文本与富文本 HTML）。"""
    mime = QMimeData()
    mime.setText(item.plain_text or "")
    if not plain_only and item.is_rich and item.html:
        mime.setHtml(item.html)
    return mime


def _write_item_to_clipboard(item, plain_only=False):
    """健壮写入系统剪贴板：处理 Windows OLE 剪贴板短暂占用与快速连点，确保不丢复制。"""
    cb = QApplication.clipboard()
    if cb is None or item is None:
        return False
    expected_plain = item.plain_text or ""
    for attempt in range(4):
        if attempt > 0:
            cb.clear()
            QApplication.processEvents()
            time.sleep(0.02 * attempt)
        cb.setMimeData(_build_mime_data_for_item(item, plain_only=plain_only))
        QApplication.processEvents()
        if not expected_plain or cb.text() == expected_plain:
            return True
    return bool(cb.text() == expected_plain)


_SUPPORTED_TEXT_FILE_EXTS = (".txt", ".md", ".log", ".json", ".csv", ".html", ".htm")


def _has_acceptable_text_mime(mime):
    """轻量判断拖入 MIME 是否可能包含支持的文本文件、纯文本或富文本（悬停阶段不读大文件）。"""
    if mime is None:
        return False
    if mime.hasUrls():
        for url in mime.urls():
            if url.isLocalFile():
                lp = url.toLocalFile()
                ext = os.path.splitext(lp)[1].lower()
                if ext in _SUPPORTED_TEXT_FILE_EXTS and os.path.isfile(lp):
                    return True
    if mime.hasHtml() and bool((mime.html() or "").strip()):
        return True
    if mime.hasText() and bool((mime.text() or "").strip()):
        return True
    return False


def _extract_text_payload_from_mime(mime):
    """从剪贴板或拖放 QMimeData 中提取 (plain_text, html_str, is_rich, has_images, title)。
    优先识别本地文本文件拖入（.txt/.md/.html 等读取文件正文，而不是存文件路径/URI）。
    """
    if mime is None:
        return None

    # 1. 优先处理拖入的本地文本/Markdown/HTML 文件（即使来源同时写入了 hasText() 路径也优先读正文）
    if mime.hasUrls():
        for url in mime.urls():
            if url.isLocalFile():
                lp = url.toLocalFile()
                ext = os.path.splitext(lp)[1].lower()
                if ext in _SUPPORTED_TEXT_FILE_EXTS and os.path.isfile(lp):
                    try:
                        if os.path.getsize(lp) > 2 * 1024 * 1024:
                            continue
                        with open(lp, "r", encoding="utf-8", errors="replace") as f:
                            raw = f.read()
                        title = os.path.splitext(os.path.basename(lp))[0]
                        if ext in (".html", ".htm"):
                            clean_h = sanitize_rich_html(raw)
                            doc = QTextDocument()
                            doc.setHtml(clean_h)
                            plain = doc.toPlainText()
                            is_rich, has_img = detect_rich_metadata(clean_h)
                            if plain.strip() or has_img:
                                return plain, clean_h if is_rich else "", is_rich, has_img, title
                        elif raw.strip():
                            return raw, "", False, False, title
                    except Exception as e:
                        logging.debug("读取拖入文本文件失败: %s", e)

    html_raw = mime.html() if mime.hasHtml() else ""
    plain_raw = mime.text() if mime.hasText() else ""

    clean_html = sanitize_rich_html(html_raw) if html_raw else ""
    is_rich, has_img = detect_rich_metadata(clean_html)

    if not plain_raw and clean_html:
        doc = QTextDocument()
        doc.setHtml(clean_html)
        plain_raw = doc.toPlainText()

    if not plain_raw.strip() and not has_img:
        return None

    # 若检测无实质富文本格式，则仅按纯文本存储，视觉更干净统一
    stored_html = clean_html if is_rich else ""
    return plain_raw, stored_html, is_rich, has_img, ""


# ==========================================
# 数据模型与本地持久化
# ==========================================
class TextDrawerItem:
    """文本抽屉单条内容数据模型"""
    def __init__(
        self,
        item_id=None,
        plain_text="",
        html="",
        title="",
        is_rich=False,
        has_images=False,
        pinned=False,
        timestamp=None,
    ):
        self.id = item_id or f"txt_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}"
        self.plain_text = str(plain_text or "")
        self.html = str(html or "")
        self.title = str(title or "").strip()
        if self.html and not (is_rich or has_images):
            is_rich, has_images = detect_rich_metadata(self.html)
        self.is_rich = bool(is_rich and bool(self.html.strip()))
        self.has_images = bool(has_images and bool(self.html.strip()))
        self.pinned = bool(pinned)
        self.timestamp = float(timestamp) if timestamp else time.time()

        # 弹簧物理插值坐标
        self.current_x = 0.0
        self.target_x = 0.0
        self.current_y = 0.0
        self.target_y = 0.0

        # 预渲染的富文本卡片小文档缓存
        self._card_doc_cache = None
        self._card_doc_width = -1

    def invalidate_cache(self):
        self._card_doc_cache = None
        self._card_doc_width = -1

    def summary_lines(self):
        lines = [ln.strip() for ln in (self.plain_text or "").splitlines() if ln.strip()]
        return lines

    def display_title(self):
        if self.title:
            return self.title
        lines = self.summary_lines()
        if lines:
            return lines[0][:36]
        return "[图文内容]" if self.has_images else "(空文本)"

    def char_count(self):
        return len((self.plain_text or "").strip())


class TextDrawerStorage:
    """文本抽屉本地持久化管理器"""
    @staticmethod
    def ensure_dir():
        os.makedirs(TEXT_DRAWER_DIR, exist_ok=True)

    @staticmethod
    def _txt_path(item_id):
        return os.path.join(TEXT_DRAWER_DIR, f"{item_id}.txt")

    @staticmethod
    def _html_path(item_id):
        return os.path.join(TEXT_DRAWER_DIR, f"{item_id}.html")

    @staticmethod
    def load_items():
        TextDrawerStorage.ensure_dir()
        items = []
        if not os.path.exists(TEXT_INDEX_FILE):
            return items
        try:
            with open(TEXT_INDEX_FILE, "r", encoding="utf-8") as f:
                records = json.load(f)
            if not isinstance(records, list):
                return items
            for rec in records:
                item_id = rec.get("id")
                if not item_id:
                    continue
                txt_fp = TextDrawerStorage._txt_path(item_id)
                html_fp = TextDrawerStorage._html_path(item_id)
                plain_text = ""
                html_text = ""
                if os.path.isfile(txt_fp):
                    try:
                        with open(txt_fp, "r", encoding="utf-8", errors="replace") as tf:
                            plain_text = tf.read()
                    except OSError:
                        pass
                else:
                    plain_text = str(rec.get("preview_text", "") or "")
                if os.path.isfile(html_fp):
                    try:
                        with open(html_fp, "r", encoding="utf-8", errors="replace") as hf:
                            html_text = hf.read()
                    except OSError:
                        pass
                if not plain_text.strip() and not html_text.strip():
                    continue
                item = TextDrawerItem(
                    item_id=item_id,
                    plain_text=plain_text,
                    html=html_text,
                    title=rec.get("title", ""),
                    is_rich=bool(rec.get("is_rich", False)),
                    has_images=bool(rec.get("has_images", False)),
                    pinned=bool(rec.get("pinned", False)),
                    timestamp=rec.get("timestamp", time.time()),
                )
                items.append(item)
        except Exception as e:
            logging.error("加载文本抽屉持久化数据失败: %s", e, exc_info=True)
        return items

    last_error = ""

    @staticmethod
    def _atomic_write_text(dst_path, content):
        parent = os.path.dirname(os.path.abspath(dst_path))
        os.makedirs(parent, exist_ok=True)
        tmp_path = f"{dst_path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, dst_path)
        except Exception:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            raise

    @staticmethod
    def save_items(items):
        TextDrawerStorage.last_error = ""
        try:
            TextDrawerStorage.ensure_dir()
            records = []
            for item in items:
                txt_fp = TextDrawerStorage._txt_path(item.id)
                html_fp = TextDrawerStorage._html_path(item.id)
                TextDrawerStorage._atomic_write_text(txt_fp, item.plain_text or "")
                if item.is_rich and item.html:
                    TextDrawerStorage._atomic_write_text(html_fp, item.html)
                elif os.path.exists(html_fp):
                    try:
                        os.remove(html_fp)
                    except OSError:
                        pass

                records.append({
                    "id": item.id,
                    "title": item.title,
                    "preview_text": (item.plain_text or "")[:120],
                    "is_rich": bool(item.is_rich),
                    "has_images": bool(item.has_images),
                    "pinned": bool(item.pinned),
                    "timestamp": item.timestamp,
                })

            TextDrawerStorage._atomic_write_text(
                TEXT_INDEX_FILE,
                json.dumps(records, ensure_ascii=False, indent=2),
            )
            return True
        except Exception as e:
            TextDrawerStorage.last_error = str(e)
            logging.error("保存文本抽屉持久化数据失败: %s", e, exc_info=True)
            return False

    @staticmethod
    def remove_item_files(item):
        for fp in (TextDrawerStorage._txt_path(item.id), TextDrawerStorage._html_path(item.id)):
            try:
                if os.path.exists(fp):
                    os.remove(fp)
            except OSError:
                pass


# ==========================================
# 悬停放大预览浮窗 (macOS 冰晶毛玻璃)
# ==========================================
class TextHoverPreview(QWidget):
    """鼠标悬停于文本抽屉卡片时弹出的放大富文本预览浮窗（透明无直角边，不抢焦点）"""
    SHADOW_PAD = 12
    INNER_PAD = 16
    HEADER_H = 30
    MIN_BODY_W = 300
    MAX_BODY_W = 460
    MAX_BODY_H = 420

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowTransparentForInput
            | Qt.NoDropShadowWindowHint
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self._item = None
        self._doc = None
        self._truncated = False
        self._body_w = 340
        self._body_h = 120

    def _build_document(self, item, body_w):
        doc = QTextDocument()
        base_font = _text_ui_font(11)
        doc.setDefaultFont(base_font)
        doc.setDocumentMargin(2)
        doc.setDefaultStyleSheet(
            "body { color: #18181B; line-height: 1.5; }"
            "img { max-width: 100%; }"
            "a { color: #2563EB; text-decoration: underline; }"
        )
        if item.is_rich and item.html:
            doc.setHtml(item.html)
        else:
            doc.setPlainText(item.plain_text or "")
        doc.setTextWidth(float(body_w))
        return doc

    def show_for_item(self, item, anchor_global_rect, container_global_rect, avail_rect):
        if item is None:
            self.hide()
            return
        self._item = item

        # 先按理想宽度估算文本排版高度
        max_avail_w = min(self.MAX_BODY_W, max(self.MIN_BODY_W, avail_rect.width() - 120))
        max_avail_h = min(self.MAX_BODY_H, max(160, int(avail_rect.height() * 0.62)))

        # 短文本用更紧凑的宽度，长文本放宽至 MAX_BODY_W
        text_len = item.char_count()
        if item.has_images or text_len > 90:
            body_w = max_avail_w
        elif text_len > 36:
            body_w = min(max_avail_w, 380)
        else:
            body_w = min(max_avail_w, 320)

        doc = self._build_document(item, body_w)
        ideal_w = math.ceil(doc.idealWidth()) + 8
        if not item.has_images and ideal_w < body_w:
            body_w = max(self.MIN_BODY_W, min(body_w, ideal_w))
            doc.setTextWidth(float(body_w))

        doc_h = math.ceil(doc.size().height()) + 6
        self._truncated = doc_h > max_avail_h
        body_h = max(44, min(max_avail_h, doc_h))

        self._doc = doc
        self._body_w = int(body_w)
        self._body_h = int(body_h)

        footer_h = 22 if self._truncated else 0
        total_w = self._body_w + self.INNER_PAD * 2 + self.SHADOW_PAD * 2
        total_h = self.HEADER_H + self._body_h + footer_h + self.INNER_PAD * 2 + self.SHADOW_PAD * 2

        gap = 8
        # 优先放在文本抽屉左侧，避免挡住卡片和下方区域
        pos_x = container_global_rect.left() - total_w - gap + self.SHADOW_PAD
        if pos_x < avail_rect.left():
            pos_x = max(avail_rect.left(), min(avail_rect.right() + 1 - total_w, anchor_global_rect.center().x() - total_w // 2))
            pos_y = anchor_global_rect.bottom() + gap - self.SHADOW_PAD
            if pos_y + total_h > avail_rect.bottom() + 1:
                pos_y = anchor_global_rect.top() - total_h - gap + self.SHADOW_PAD
        else:
            pos_y = anchor_global_rect.center().y() - total_h // 2

        pos_x = max(avail_rect.left(), min(avail_rect.right() + 1 - total_w, pos_x))
        pos_y = max(avail_rect.top(), min(avail_rect.bottom() + 1 - total_h, pos_y))

        self.setGeometry(int(pos_x), int(pos_y), int(total_w), int(total_h))
        if not self.isVisible():
            self.show()
        self.raise_()
        self.update()

    def paintEvent(self, event):
        if self._item is None or self._doc is None:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        painter.setRenderHint(QPainter.TextAntialiasing, True)

        pad = float(self.SHADOW_PAD)
        inner = QRectF(pad, pad, self.width() - 2 * pad, self.height() - 2 * pad)
        radius = 15.0

        # 多层柔和阴影
        for i, alpha in enumerate([5, 9, 14, 20, 28]):
            off = float(5 - i) * 1.8
            sp = QPainterPath()
            sp.addRoundedRect(inner.adjusted(-off, -off + 2.0, off, off + 2.0), radius + off, radius + off)
            painter.fillPath(sp, QBrush(QColor(15, 23, 42, alpha)))

        # 冰晶亮色面板底
        card_path = QPainterPath()
        card_path.addRoundedRect(inner, radius, radius)
        grad = QLinearGradient(0, inner.top(), 0, inner.bottom())
        grad.setColorAt(0.0, QColor(255, 255, 255, 248))
        grad.setColorAt(1.0, QColor(246, 248, 252, 244))
        painter.fillPath(card_path, QBrush(grad))
        painter.setPen(QPen(QColor(255, 255, 255, 240), 1.3))
        painter.drawPath(card_path)
        painter.setPen(QPen(QColor(148, 163, 184, 140), 1.0))
        painter.drawPath(card_path)

        # 顶部标题与标签条
        hx = inner.left() + self.INNER_PAD
        hy = inner.top() + self.INNER_PAD - 2
        hw = inner.width() - self.INNER_PAD * 2

        title_text = self._item.title or ("📌 置顶文本" if self._item.pinned else "📝 文本预览")
        if self._item.pinned and self._item.title:
            title_text = f"📌 {self._item.title}"

        tags = []
        if self._item.has_images:
            tags.append("图文")
        elif self._item.is_rich:
            tags.append("富文本")
        tags.append(f"{self._item.char_count()} 字")
        meta_text = " · ".join(tags)

        painter.setFont(_text_ui_font(9, QFont.DemiBold))
        painter.setPen(QColor(24, 24, 27))
        meta_w = 104
        title_rect = QRectF(hx, hy, max(60.0, hw - meta_w), self.HEADER_H - 4)
        elided_title = painter.fontMetrics().elidedText(title_text, Qt.ElideRight, int(title_rect.width()))
        painter.drawText(title_rect, Qt.AlignLeft | Qt.AlignVCenter, elided_title)

        painter.setFont(_text_ui_font(8))
        painter.setPen(QColor(113, 113, 122))
        meta_rect = QRectF(hx + hw - meta_w, hy, meta_w, self.HEADER_H - 4)
        painter.drawText(meta_rect, Qt.AlignRight | Qt.AlignVCenter, meta_text)

        # 分隔线
        sep_y = inner.top() + self.INNER_PAD + self.HEADER_H - 4
        painter.setPen(QPen(QColor(226, 232, 240, 210), 1.0))
        painter.drawLine(QPointF(hx, sep_y), QPointF(hx + hw, sep_y))

        # 放大富文本正文区
        body_top = sep_y + 7
        body_rect = QRectF(hx, body_top, float(self._body_w), float(self._body_h))
        painter.save()
        painter.setClipRect(body_rect)
        painter.translate(hx, body_top)
        ctx = QAbstractTextDocumentLayout.PaintContext()
        ctx.clip = QRectF(0, 0, float(self._body_w), float(self._body_h))
        self._doc.documentLayout().draw(painter, ctx)
        painter.restore()

        # 超长内容底部柔和渐隐与提示
        if self._truncated:
            fade_h = 28.0
            fade_rect = QRectF(hx, body_top + self._body_h - fade_h, float(self._body_w), fade_h)
            fade_grad = QLinearGradient(0, fade_rect.top(), 0, fade_rect.bottom())
            fade_grad.setColorAt(0.0, QColor(248, 250, 253, 0))
            fade_grad.setColorAt(1.0, QColor(248, 250, 253, 242))
            painter.fillRect(fade_rect, QBrush(fade_grad))

            painter.setFont(_text_ui_font(8))
            painter.setPen(QColor(100, 116, 139))
            foot_rect = QRectF(hx, body_top + self._body_h + 2, hw, 18)
            painter.drawText(foot_rect, Qt.AlignCenter, "内容较长已折叠 · 单击复制全文 / 右键编辑查看")


# ==========================================
# 拖拽视觉预览图生成（用于 QDrag）
# ==========================================
def _build_text_drag_pixmap(item):
    """为文本拖出生成精致的冰晶毛玻璃半透明预览卡片。"""
    w, h = 236, 78
    pm = QPixmap(w, h)
    pm.fill(Qt.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setRenderHint(QPainter.TextAntialiasing, True)

    card = QRectF(4, 4, w - 8, h - 8)
    path = QPainterPath()
    path.addRoundedRect(card, 12, 12)

    grad = QLinearGradient(0, card.top(), 0, card.bottom())
    grad.setColorAt(0.0, QColor(255, 255, 255, 236))
    grad.setColorAt(1.0, QColor(245, 242, 234, 224))
    painter.fillPath(path, QBrush(grad))
    painter.setPen(QPen(QColor(182, 134, 58, 220), 1.5))
    painter.drawPath(path)

    # 顶部标题 + 角标
    painter.setFont(_text_ui_font(8, QFont.DemiBold))
    painter.setPen(QColor(122, 81, 16))
    badge_txt = "富文本 · 拖入输入框" if item.is_rich else "文本 · 拖入输入框"
    painter.drawText(QRectF(14, 10, w - 28, 16), Qt.AlignLeft | Qt.AlignVCenter, badge_txt)

    # 正文摘要
    preview = (item.title + " — " if item.title else "") + " ".join(item.summary_lines())
    if not preview.strip():
        preview = "[图文内容]"
    painter.setFont(_text_ui_font(9))
    painter.setPen(QColor(24, 24, 27))
    painter.drawText(
        QRectF(14, 28, w - 28, 38),
        Qt.AlignLeft | Qt.AlignTop | Qt.TextWordWrap,
        preview[:90],
    )
    painter.end()
    return pm


# ==========================================
# 内置富文本 + Emoji 编辑器弹窗
# ==========================================
_EMOJI_GROUPS = [
    ("常用表情", [
        "😀", "😃", "😄", "😁", "😆", "😅", "😂", "🤣", "😊", "😇",
        "🙂", "😉", "😍", "🥰", "😘", "😋", "😎", "🤩", "🥳", "🤔",
        "🤭", "🤫", "😐", "😶", "😏", "😌", "😴", "🤯", "😳", "🥺",
        "😭", "😤", "😡", "😱", "🤗", "🫡", "🫶", "🤝", "🙏", "💪",
    ]),
    ("手势与标记", [
        "👍", "👎", "👌", "✌️", "🤞", "👏", "🙌", "👋", "👉", "👇",
        "✅", "❌", "⚠️", "❗", "❓", "💡", "🔥", "✨", "⭐", "🌟",
        "🎯", "📌", "📍", "📎", "📝", "📋", "📅", "⏰", "🔔", "📣",
        "🚀", "🎉", "🎊", "🏆", "💯", "❤️", "🧡", "💛", "💚", "💙",
    ]),
    ("序号与办公", [
        "1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟",
        "🔹", "🔸", "▪️", "▫️", "▶️", "➡️", "⬆️", "⬇️", "🔄", "⚡",
        "💻", "📱", "📧", "📞", "💬", "🗂️", "📁", "📊", "📈", "🔗",
        "🔒", "🔓", "🔑", "🛠️", "⚙️", "📦", "🚚", "💰", "🎁", "☕",
    ]),
]


class _RichTextEdit(QTextEdit):
    """支持直接 Ctrl+V 粘贴图片转为内嵌 data URI，并支持 Ctrl+Enter 快速保存。"""
    def __init__(self, on_save_shortcut=None, parent=None):
        super().__init__(parent)
        self._on_save_shortcut = on_save_shortcut

    def insertFromMimeData(self, source: QMimeData):
        if source is None:
            return
        # 若直接粘贴剪贴板位图（例如截图或表情包图片），转为内嵌 data URI <img>
        if source.hasImage() and not source.hasHtml() and not source.hasText():
            img = source.imageData()
            if isinstance(img, QPixmap):
                img = img.toImage()
            if isinstance(img, QImage) and not img.isNull():
                uri = _image_to_data_uri(img, max_side=360)
                if uri:
                    self.textCursor().insertHtml(f'<img src="{uri}" />')
                    return
        if source.hasHtml():
            clean = sanitize_rich_html(source.html())
            if clean:
                self.textCursor().insertHtml(clean)
                return
        super().insertFromMimeData(source)

    def keyPressEvent(self, event):
        if (event.modifiers() & Qt.ControlModifier) and event.key() in (Qt.Key_Return, Qt.Key_Enter):
            if callable(self._on_save_shortcut):
                self._on_save_shortcut()
                event.accept()
                return
        super().keyPressEvent(event)


class TextItemEditorDialog(QDialog):
    """Capture 灰金风格富文本 & Emoji 编辑器弹窗"""
    def __init__(self, item=None, parent=None):
        super().__init__(parent)
        self._source_item = item
        self.setWindowTitle("编辑文本内容" if item is not None else "新建文本条目")
        self.setWindowFlags(self.windowFlags() | Qt.WindowStaysOnTopHint)
        self.setMinimumSize(580, 470)
        self.resize(620, 510)
        self._apply_styles()
        self._build_ui()
        if item is not None:
            self.input_title.setText(item.title)
            self.chk_pinned.setChecked(item.pinned)
            if item.is_rich and item.html:
                self.editor.setHtml(item.html)
            else:
                self.editor.setPlainText(item.plain_text)
        self._update_char_count()
        self.editor.setFocus()

    def _apply_styles(self):
        self.setStyleSheet("""
            QDialog {
                background-color: #FAFAFA;
                font-family: "Segoe UI Variable Text", "Microsoft YaHei UI", "Segoe UI", sans-serif;
                color: #18181B;
            }
            QLineEdit {
                background: #FFFFFF;
                border: 1px solid #E4E4E7;
                border-radius: 8px;
                padding: 7px 11px;
                font-size: 13px;
                color: #18181B;
            }
            QLineEdit:focus {
                border-color: #B6863A;
            }
            QFrame#toolbarFrame {
                background: #FFFFFF;
                border: 1px solid #E4E4E7;
                border-radius: 9px;
            }
            QToolButton {
                background: transparent;
                border: 1px solid transparent;
                border-radius: 6px;
                padding: 4px 8px;
                font-size: 12.5px;
                color: #27272A;
            }
            QToolButton:hover {
                background: #F4F4F5;
                border-color: #E4E4E7;
            }
            QToolButton:checked {
                background: #FAF1DE;
                border-color: #C4984C;
                color: #7A5110;
            }
            QComboBox {
                background: #FFFFFF;
                border: 1px solid #E4E4E7;
                border-radius: 6px;
                padding: 3px 8px;
                font-size: 12px;
                color: #18181B;
            }
            QTextEdit {
                background: #FFFFFF;
                border: 1px solid #E4E4E7;
                border-radius: 10px;
                padding: 10px 12px;
                font-size: 13.5px;
                color: #18181B;
                selection-background-color: #F2DFBA;
                selection-color: #18181B;
            }
            QTextEdit:focus {
                border-color: #B6863A;
            }
            QPushButton#primaryBtn {
                background: #18181B;
                color: #FFFFFF;
                border: none;
                border-radius: 8px;
                padding: 7px 18px;
                font-size: 12.5px;
                font-weight: 600;
            }
            QPushButton#primaryBtn:hover {
                background: #27272A;
            }
            QPushButton#secondaryBtn {
                background: #FFFFFF;
                color: #27272A;
                border: 1px solid #D4D4D8;
                border-radius: 8px;
                padding: 7px 14px;
                font-size: 12.5px;
            }
            QPushButton#secondaryBtn:hover {
                background: #F4F4F5;
            }
            QCheckBox {
                font-size: 12.5px;
                color: #3F3F46;
                spacing: 6px;
            }
        """)

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        # 标题行
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        lbl_t = QLabel("标题备注")
        lbl_t.setStyleSheet("font-size: 12.5px; font-weight: 600; color: #3F3F46;")
        self.input_title = QLineEdit()
        self.input_title.setPlaceholderText("选填：例如“常用回复 / 邮箱签名 / 会议模板”（填后卡片首行高亮显示）")
        title_row.addWidget(lbl_t)
        title_row.addWidget(self.input_title, 1)
        root.addLayout(title_row)

        # 格式化工具栏
        tb_frame = QFrame()
        tb_frame.setObjectName("toolbarFrame")
        tb = QHBoxLayout(tb_frame)
        tb.setContentsMargins(8, 5, 8, 5)
        tb.setSpacing(4)

        self.btn_bold = self._make_tb_btn("B", "加粗 (Ctrl+B)", checkable=True, bold=True)
        self.btn_bold.setShortcut(QKeySequence.Bold)
        self.btn_bold.clicked.connect(self._toggle_bold)

        self.btn_italic = self._make_tb_btn("I", "斜体 (Ctrl+I)", checkable=True, italic=True)
        self.btn_italic.setShortcut(QKeySequence.Italic)
        self.btn_italic.clicked.connect(self._toggle_italic)

        self.btn_underline = self._make_tb_btn("U", "下划线 (Ctrl+U)", checkable=True, underline=True)
        self.btn_underline.setShortcut(QKeySequence.Underline)
        self.btn_underline.clicked.connect(self._toggle_underline)

        self.btn_strike = self._make_tb_btn("S", "删除线", checkable=True, strike=True)
        self.btn_strike.clicked.connect(self._toggle_strike)

        self.combo_size = QComboBox()
        self.combo_size.setFixedWidth(74)
        for sz in (9, 10, 11, 12, 14, 16, 18, 22):
            self.combo_size.addItem(f"{sz} pt", sz)
        self.combo_size.setCurrentIndex(2)  # 11pt
        self.combo_size.currentIndexChanged.connect(self._apply_font_size)

        self.btn_fg = self._make_tb_btn("A", "文字颜色")
        self.btn_fg.setStyleSheet("QToolButton { font-weight: 700; color: #DC2626; }")
        self.btn_fg.clicked.connect(self._pick_text_color)

        self.btn_bg = self._make_tb_btn("荧光", "文字背景高亮")
        self.btn_bg.clicked.connect(self._pick_bg_color)

        self.btn_clear_fmt = self._make_tb_btn("清除格式", "清除选中内容格式")
        self.btn_clear_fmt.clicked.connect(self._clear_format)

        sep = QFrame()
        sep.setFrameShape(QFrame.VLine)
        sep.setStyleSheet("color: #E4E4E7;")

        self.btn_emoji = self._make_tb_btn("😊 表情", "插入 Emoji（也可按 Win + . 打开系统表情面板）")
        self.btn_emoji.clicked.connect(self._open_emoji_menu)

        self.btn_img = self._make_tb_btn("🖼️ 插图", "插入本地图片/表情包（也支持编辑器内直接 Ctrl+V 粘贴图片）")
        self.btn_img.clicked.connect(self._insert_local_image)

        for w in (
            self.btn_bold, self.btn_italic, self.btn_underline, self.btn_strike,
            self.combo_size, self.btn_fg, self.btn_bg, self.btn_clear_fmt,
            sep, self.btn_emoji, self.btn_img,
        ):
            tb.addWidget(w)
        tb.addStretch(1)
        root.addWidget(tb_frame)

        # 富文本编辑器
        self.editor = _RichTextEdit(on_save_shortcut=self._on_save)
        self.editor.setFont(_text_ui_font(11))
        self.editor.setPlaceholderText(
            "在此输入文本或直接粘贴带格式内容 / Emoji / 表情包...\n"
            "提示：按 Win + . 可随时呼出 Windows 完整 Emoji 面板；Ctrl+Enter 快速保存"
        )
        self.editor.currentCharFormatChanged.connect(self._sync_toolbar_state)
        self.editor.textChanged.connect(self._update_char_count)
        root.addWidget(self.editor, 1)

        # 底部操作条
        foot = QHBoxLayout()
        foot.setSpacing(10)
        self.chk_pinned = QCheckBox("📌 置顶到抽屉最前")
        self.lbl_count = QLabel("0 字")
        self.lbl_count.setStyleSheet("font-size: 12px; color: #71717A;")

        btn_cancel = QPushButton("取消")
        btn_cancel.setObjectName("secondaryBtn")
        btn_cancel.setCursor(Qt.PointingHandCursor)
        btn_cancel.clicked.connect(self.reject)

        btn_save = QPushButton("保存 (Ctrl+Enter)")
        btn_save.setObjectName("primaryBtn")
        btn_save.setCursor(Qt.PointingHandCursor)
        btn_save.clicked.connect(self._on_save)

        foot.addWidget(self.chk_pinned)
        foot.addWidget(self.lbl_count)
        foot.addStretch(1)
        foot.addWidget(btn_cancel)
        foot.addWidget(btn_save)
        root.addLayout(foot)

    @staticmethod
    def _make_tb_btn(text, tip, checkable=False, bold=False, italic=False, underline=False, strike=False):
        btn = QToolButton()
        btn.setText(text)
        btn.setToolTip(tip)
        btn.setCheckable(checkable)
        btn.setCursor(Qt.PointingHandCursor)
        f = btn.font()
        f.setBold(bold)
        f.setItalic(italic)
        f.setUnderline(underline)
        f.setStrikeOut(strike)
        btn.setFont(f)
        return btn

    def _merge_format(self, fmt: QTextCharFormat):
        cursor = self.editor.textCursor()
        if not cursor.hasSelection():
            cursor.mergeCharFormat(fmt)
            self.editor.mergeCurrentCharFormat(fmt)
        else:
            cursor.mergeCharFormat(fmt)
        self.editor.setFocus()

    def _toggle_bold(self):
        fmt = QTextCharFormat()
        fmt.setFontWeight(QFont.Bold if self.btn_bold.isChecked() else QFont.Normal)
        self._merge_format(fmt)

    def _toggle_italic(self):
        fmt = QTextCharFormat()
        fmt.setFontItalic(self.btn_italic.isChecked())
        self._merge_format(fmt)

    def _toggle_underline(self):
        fmt = QTextCharFormat()
        fmt.setFontUnderline(self.btn_underline.isChecked())
        self._merge_format(fmt)

    def _toggle_strike(self):
        fmt = QTextCharFormat()
        fmt.setFontStrikeOut(self.btn_strike.isChecked())
        self._merge_format(fmt)

    def _apply_font_size(self):
        sz = self.combo_size.currentData()
        if sz:
            fmt = QTextCharFormat()
            fmt.setFontPointSize(float(sz))
            self._merge_format(fmt)

    def _pick_text_color(self):
        c = QColorDialog.getColor(self.editor.textColor(), self, "选择文字颜色")
        if c.isValid():
            fmt = QTextCharFormat()
            fmt.setForeground(QBrush(c))
            self._merge_format(fmt)

    def _pick_bg_color(self):
        c = QColorDialog.getColor(QColor("#FEF08A"), self, "选择文字高亮背景色")
        if c.isValid():
            fmt = QTextCharFormat()
            fmt.setBackground(QBrush(c))
            self._merge_format(fmt)

    def _clear_format(self):
        cursor = self.editor.textCursor()
        if not cursor.hasSelection():
            cursor.select(QTextCursor.Document)
        plain_fmt = QTextCharFormat()
        plain_fmt.setFont(_text_ui_font(11))
        plain_fmt.setForeground(QBrush(QColor("#18181B")))
        plain_fmt.clearBackground()
        cursor.setCharFormat(plain_fmt)
        self.editor.setCurrentCharFormat(plain_fmt)
        self.editor.setFocus()

    def _sync_toolbar_state(self, fmt: QTextCharFormat):
        self.btn_bold.blockSignals(True)
        self.btn_italic.blockSignals(True)
        self.btn_underline.blockSignals(True)
        self.btn_strike.blockSignals(True)
        self.btn_bold.setChecked(fmt.fontWeight() >= QFont.Bold)
        self.btn_italic.setChecked(fmt.fontItalic())
        self.btn_underline.setChecked(fmt.fontUnderline())
        self.btn_strike.setChecked(fmt.fontStrikeOut())
        self.btn_bold.blockSignals(False)
        self.btn_italic.blockSignals(False)
        self.btn_underline.blockSignals(False)
        self.btn_strike.blockSignals(False)

    def _open_emoji_menu(self):
        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu {
                background: #FFFFFF;
                border: 1px solid #E4E4E7;
                border-radius: 10px;
                padding: 6px;
            }
        """)
        panel = QWidget()
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(6, 4, 6, 6)
        lay.setSpacing(6)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setFixedSize(336, 260)

        inner = QWidget()
        inner_lay = QVBoxLayout(inner)
        inner_lay.setContentsMargins(2, 2, 4, 2)
        inner_lay.setSpacing(8)

        for group_name, emojis in _EMOJI_GROUPS:
            lbl = QLabel(group_name)
            lbl.setStyleSheet("font-size: 11px; font-weight: 600; color: #71717A;")
            inner_lay.addWidget(lbl)
            grid = QGridLayout()
            grid.setSpacing(2)
            for idx, em in enumerate(emojis):
                b = QToolButton()
                b.setText(em)
                b.setFixedSize(30, 30)
                b.setCursor(Qt.PointingHandCursor)
                b.setStyleSheet(
                    "QToolButton { font-size: 16px; border: none; border-radius: 6px; background: transparent; }"
                    "QToolButton:hover { background: #FAF1DE; }"
                )
                b.clicked.connect(lambda _checked=False, e=em, m=menu: (self.editor.insertPlainText(e), m.close(), self.editor.setFocus()))
                grid.addWidget(b, idx // 10, idx % 10)
            inner_lay.addLayout(grid)

        scroll.setWidget(inner)
        lay.addWidget(scroll)

        tip = QLabel("提示：也可在编辑器中按 Win + . 打开系统全部 Emoji")
        tip.setStyleSheet("font-size: 11px; color: #8E8EA0; padding-left: 2px;")
        lay.addWidget(tip)

        wa = QWidgetAction(menu)
        wa.setDefaultWidget(panel)
        menu.addAction(wa)
        pos = self.btn_emoji.mapToGlobal(QPoint(0, self.btn_emoji.height() + 4))
        menu.exec_(pos)

    def _insert_local_image(self):
        fn, _ = QFileDialog.getOpenFileName(
            self, "选择图片或表情包", "", "图片文件 (*.png *.jpg *.jpeg *.webp *.bmp *.gif)"
        )
        if not fn:
            return
        pix = QPixmap(fn)
        if pix.isNull():
            QMessageBox.warning(self, "无法读取图片", "所选文件不是有效的图片。")
            return
        uri = _image_to_data_uri(pix, max_side=320)
        if uri:
            self.editor.textCursor().insertHtml(f'<img src="{uri}" />')
            self.editor.setFocus()

    def _update_char_count(self):
        cnt = len((self.editor.toPlainText() or "").strip())
        self.lbl_count.setText(f"{cnt} 字")

    def _on_save(self):
        plain = self.editor.toPlainText()
        html_str = sanitize_rich_html(self.editor.toHtml())
        is_rich, has_img = detect_rich_metadata(html_str)
        if not plain.strip() and not has_img:
            QMessageBox.warning(self, "内容为空", "请输入文本内容或插入表情图片后再保存。")
            return
        self.accept()

    def get_result(self):
        plain = self.editor.toPlainText()
        html_str = sanitize_rich_html(self.editor.toHtml())
        is_rich, has_img = detect_rich_metadata(html_str)
        return {
            "title": self.input_title.text().strip(),
            "plain_text": plain,
            "html": html_str if is_rich else "",
            "is_rich": is_rich,
            "has_images": has_img,
            "pinned": self.chk_pinned.isChecked(),
        }


# ==========================================
# 文本储藏柜主窗口 (macOS 冰晶毛玻璃抽屉)
# ==========================================
class TextDrawerWindow(QWidget):
    """屏幕右侧独立文本抽屉（位于贴图抽屉下方，两者互斥展开）"""

    SHADOW_PAD = 8
    HANDLE_WIDTH = 16
    COLLAPSED_HEIGHT = 93   # 收起态侧边感应条高度（原 124 的 3/4）
    HEADER_HEIGHT = 34
    CARD_WIDTH = 204
    CARD_HEIGHT = 76
    CARD_SPACING = 10
    PADDING_LEFT = 20
    PADDING_RIGHT = 14
    TOP_OFFSET = 220        # 紧邻上方 PinDrawerWindow (72 + 132 = 204)，保留 16px 清晰间距

    def __init__(self, main_app=None):
        super().__init__()
        self.main_app = main_app
        self.peer_drawer = None  # 互斥展开的对端抽屉 (PinDrawerWindow)
        self.on_position_changed = None  # 位置变更持久化回调 fn(top_offset)
        self.top_offset = self.TOP_OFFSET
        # 手动上下拖动抽屉位置状态
        self._repositioning = False
        self._reposition_started = False
        self._reposition_start_global_y = 0
        self._reposition_start_offset = self.TOP_OFFSET

        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool | Qt.NoDropShadowWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setMouseTracking(True)
        self.setAcceptDrops(True)

        self._drawer_width = self.HANDLE_WIDTH
        self._is_expanded = False
        self._target_expanded_width = 250
        self._target_expanded_height = 176

        # 功能开关与用户配置
        self.drawer_enabled = True
        self.hover_wake_enabled = True
        self.remove_on_drop = False
        self.drag_sync_clipboard = False

        self._anchor_screen = QApplication.primaryScreen()
        self._is_external_dragging_over = False
        self._last_fg_hwnd = 0
        self._zorder_tick = 0
        self._boss_hidden = False

        self._frosted_bg_pixmap = None
        self._frosted_bg_screen_x = 0
        self._frosted_bg_screen_y = 0

        self.items = TextDrawerStorage.load_items()
        self._normalize_pin_order()

        # 交互状态
        self.dragging_internal_index = None
        self.internal_drag_start_pos = None
        self.is_internal_dragging = False
        self.drag_offset_x = 0.0
        self.drag_offset_y = 0.0
        self._external_insert_slot = None
        self._ole_dragging = False

        self.hovered_card_index = None
        self.hovered_delete_btn_index = None
        self.hovered_edit_btn_index = None
        self._hovered_header_btn = None  # "add" | "paste" | None
        self._context_menu_open = False
        self._editor_open = False
        self._paste_hotkey_registered = False
        self._paste_hotkey_id = 9413

        # 复制成功闪烁反馈
        self._copied_flash_id = None
        self._copied_flash_timer = QTimer(self)
        self._copied_flash_timer.setSingleShot(True)
        self._copied_flash_timer.setInterval(420)
        self._copied_flash_timer.timeout.connect(self._clear_copied_flash)

        # 悬停放大预览浮窗
        self.hover_preview = TextHoverPreview()
        self.hover_preview_index = None
        self.hover_preview_timer = QTimer(self)
        self.hover_preview_timer.setSingleShot(True)
        self.hover_preview_timer.setInterval(280)
        self.hover_preview_timer.timeout.connect(self._on_hover_preview_timeout)

        # 滚动偏移
        self.scroll_y = 0.0
        self.target_scroll_y = 0.0

        # 定时器体系
        self.physics_timer = QTimer(self)
        self.physics_timer.setInterval(16)
        self.physics_timer.timeout.connect(self._update_spring_physics)

        self.edge_radar_timer = QTimer(self)
        self.edge_radar_timer.setInterval(30)
        self.edge_radar_timer.timeout.connect(self._check_edge_radar)
        self.edge_radar_timer.start()

        self.auto_retract_timer = QTimer(self)
        self.auto_retract_timer.setSingleShot(True)
        self.auto_retract_timer.setInterval(180)
        self.auto_retract_timer.timeout.connect(self._on_auto_retract_timeout)

        self.slide_anim = QPropertyAnimation(self, b"drawerWidth")
        self.slide_anim.setDuration(150)
        self.slide_anim.setEasingCurve(QEasingCurve.OutCubic)

        self._recalc_expanded_size()
        self._recalc_slot_targets()
        for it in self.items:
            it.current_x = it.target_x
            it.current_y = it.target_y

        self._update_geometry()
        app = QApplication.instance()
        if app:
            for sig_name in ("screenAdded", "screenRemoved", "primaryScreenChanged"):
                sig = getattr(app, sig_name, None)
                if sig is not None:
                    sig.connect(self._on_screens_changed)

        self.show()
        self.ensure_on_top(force=True)

    # ==========================================
    # 配置同步与置顶排序规范化
    # ==========================================
    def apply_behavior_settings(self, remove_on_drop=None, drag_sync_clipboard=None):
        if remove_on_drop is not None:
            self.remove_on_drop = bool(remove_on_drop)
        if drag_sync_clipboard is not None:
            self.drag_sync_clipboard = bool(drag_sync_clipboard)

    def _normalize_pin_order(self):
        pinned = [it for it in self.items if it.pinned]
        normal = [it for it in self.items if not it.pinned]
        self.items = pinned + normal

    def _clear_copied_flash(self):
        self._copied_flash_id = None
        self.update()

    # ==========================================
    # 实时桌面背景毛玻璃采样
    # ==========================================
    def _capture_and_blur_background(self):
        try:
            avail = self._get_active_screen_rect()
            screen = self._resolve_anchor_screen()
            if not screen:
                return

            full_w = min(avail.width(), max(self._target_expanded_width + self.CARD_WIDTH + self.CARD_SPACING, 540))
            full_h = min(avail.height(), max(self._target_expanded_height + self.CARD_HEIGHT + self.CARD_SPACING, 260))
            full_x = avail.right() + 1 - full_w
            full_y = max(avail.top(), min(avail.bottom() + 1 - full_h, avail.top() + self.top_offset))

            excluded_hwnds = []
            if self.isVisible():
                try:
                    hwnd = int(self.winId())
                    if hwnd:
                        ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, 0x11)
                        excluded_hwnds.append(hwnd)
                except Exception:
                    pass

            try:
                grabbed = screen.grabWindow(0, full_x, full_y, full_w, full_h)
            finally:
                for hwnd in excluded_hwnds:
                    try:
                        ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, 0x00)
                    except Exception:
                        pass

            if grabbed.isNull():
                return

            qimg = grabbed.toImage().convertToFormat(QImage.Format_RGB888)
            w, h = qimg.width(), qimg.height()
            if w <= 20 or h <= 20:
                return

            ptr = qimg.bits()
            ptr.setsize(qimg.byteCount())
            arr = np.frombuffer(ptr, np.uint8).reshape((h, qimg.bytesPerLine()))[:, :w * 3].reshape((h, w, 3)).copy()

            if arr.mean() < 3.0:
                arr[:, :, 0] = 228
                arr[:, :, 1] = 235
                arr[:, :, 2] = 246
            elif not self._is_expanded:
                handle_px = min(w - 2, self.HANDLE_WIDTH + 6)
                strip_h = min(h, self.COLLAPSED_HEIGHT)
                if handle_px > 0 and w > handle_px + 2 and strip_h > 0:
                    arr[:strip_h, w - handle_px:] = arr[:strip_h, w - handle_px - 2:w - handle_px - 1]

            small = cv2.resize(arr, (max(8, w // 4), max(8, h // 4)), interpolation=cv2.INTER_AREA)
            blurred = cv2.GaussianBlur(small, (25, 25), 0)
            blurred = cv2.GaussianBlur(blurred, (15, 15), 0)
            up = cv2.resize(blurred, (w, h), interpolation=cv2.INTER_CUBIC)

            frost_tint = np.empty_like(up, dtype=np.uint8)
            frost_tint[:, :, 0] = 236
            frost_tint[:, :, 1] = 241
            frost_tint[:, :, 2] = 249
            blended = cv2.addWeighted(up, 0.62, frost_tint, 0.38, 0)

            out_qimg = QImage(blended.data, w, h, w * 3, QImage.Format_RGB888).copy()
            self._frosted_bg_pixmap = QPixmap.fromImage(out_qimg)
            self._frosted_bg_screen_x = full_x
            self._frosted_bg_screen_y = full_y
        except Exception as e:
            logging.debug("文本抽屉背景毛玻璃采样异常: %s", e)

    # ==========================================
    # 属性、屏幕与网格布局
    # ==========================================
    def get_drawer_width(self):
        return self._drawer_width

    def set_drawer_width(self, w):
        self._drawer_width = int(w)
        self._update_geometry()
        self.update()

    drawerWidth = pyqtProperty(int, get_drawer_width, set_drawer_width)

    def _resolve_anchor_screen(self):
        screens = QApplication.screens()
        try:
            if self._anchor_screen is not None and self._anchor_screen in screens:
                return self._anchor_screen
        except RuntimeError:
            pass
        self._anchor_screen = QApplication.primaryScreen() or (screens[0] if screens else None)
        return self._anchor_screen

    def _on_screens_changed(self, *_args):
        self._anchor_screen = self._resolve_anchor_screen()
        if self.drawer_enabled:
            self._recalc_expanded_size()
            self._recalc_slot_targets()
            self._update_geometry()
            self.ensure_on_top(force=True)
            self.update()

    def _get_active_screen_rect(self):
        screen = self._resolve_anchor_screen()
        return screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)

    @property
    def _cards_top(self):
        return self.SHADOW_PAD + self.HEADER_HEIGHT + 6

    def _get_grid_metrics(self, count=None):
        if count is None:
            count = len(self.items)
            if self._external_insert_slot is not None:
                count += 1

        avail = self._get_active_screen_rect()
        pitch_x = self.CARD_WIDTH + self.CARD_SPACING
        pitch_y = self.CARD_HEIGHT + self.CARD_SPACING
        chrome_v = self._cards_top + self.SHADOW_PAD + 12

        max_drawer_w = max(
            self.PADDING_LEFT + self.CARD_WIDTH + self.PADDING_RIGHT,
            int(avail.width() * 0.62),
        )
        cols_cap = max(
            1,
            min(3, (max_drawer_w - self.PADDING_LEFT - self.PADDING_RIGHT + self.CARD_SPACING) // pitch_x),
        )

        if count <= 0:
            target_w = self.PADDING_LEFT + self.CARD_WIDTH + self.PADDING_RIGHT + 36
            target_h = chrome_v + self.CARD_HEIGHT + 16
            return (1, 1, 1, int(target_w), int(target_h))

        # 1~3 条保持单列紧凑竖排；4~8 条用 2 列；9 条以上最多 3 列，阅读迅速不占满屏
        if count <= 3:
            cols = 1
        elif count <= 8:
            cols = min(2, cols_cap)
        else:
            cols = min(3, cols_cap)

        total_rows = max(1, math.ceil(count / cols))
        max_drawer_h = max(
            chrome_v + self.CARD_HEIGHT,
            min(max(240, avail.height() - self.top_offset - 24), int(avail.height() * 0.68)),
        )
        max_visible_rows = max(1, (max_drawer_h - chrome_v + self.CARD_SPACING) // pitch_y)
        visible_rows = min(total_rows, max_visible_rows)

        target_w = max(
            248,
            self.PADDING_LEFT + cols * self.CARD_WIDTH + max(0, cols - 1) * self.CARD_SPACING + self.PADDING_RIGHT,
        )
        target_h = max(
            self.COLLAPSED_HEIGHT + 24,
            chrome_v + visible_rows * self.CARD_HEIGHT + max(0, visible_rows - 1) * self.CARD_SPACING,
        )
        return (int(cols), int(total_rows), int(visible_rows), int(target_w), int(target_h))

    def _recalc_expanded_size(self):
        _cols, total_rows, _vis_rows, target_w, target_h = self._get_grid_metrics()
        self._target_expanded_width = target_w
        self._target_expanded_height = target_h
        chrome_v = self._cards_top + self.SHADOW_PAD + 12
        content_h = chrome_v + total_rows * self.CARD_HEIGHT + max(0, total_rows - 1) * self.CARD_SPACING
        min_scroll_y = min(0.0, float(target_h) - float(content_h))
        self.target_scroll_y = max(min_scroll_y, min(0.0, self.target_scroll_y))
        self.scroll_y = max(min_scroll_y, min(0.0, self.scroll_y))

    def _slot_pos(self, slot_idx):
        cols = self._get_grid_metrics()[0]
        row = slot_idx // max(1, cols)
        col = slot_idx % max(1, cols)
        x = float(self.PADDING_LEFT + col * (self.CARD_WIDTH + self.CARD_SPACING))
        y = float(self._cards_top + row * (self.CARD_HEIGHT + self.CARD_SPACING)) + self.scroll_y
        return x, y

    def _calc_slot_from_pos(self, local_x, local_y, for_insert=False):
        cols = self._get_grid_metrics()[0]
        pitch_x = float(self.CARD_WIDTH + self.CARD_SPACING)
        pitch_y = float(self.CARD_HEIGHT + self.CARD_SPACING)
        col = int(round((float(local_x) - self.PADDING_LEFT - self.CARD_WIDTH / 2.0) / pitch_x))
        col = max(0, min(cols - 1, col))
        row = int(round((float(local_y) - self.scroll_y - self._cards_top - self.CARD_HEIGHT / 2.0) / pitch_y))
        row = max(0, row)
        slot = row * cols + col
        max_slot = len(self.items) if for_insert else max(0, len(self.items) - 1)
        return max(0, min(max_slot, slot))

    def _recalc_slot_targets(self):
        if self.is_internal_dragging and self.dragging_internal_index is not None and 0 <= self.dragging_internal_index < len(self.items):
            drag_item = self.items[self.dragging_internal_index]
            target_slot = self._calc_slot_from_pos(
                drag_item.current_x + self.CARD_WIDTH / 2.0,
                drag_item.current_y + self.CARD_HEIGHT / 2.0,
            )
            others = [i for i in range(len(self.items)) if i != self.dragging_internal_index]
            for pos_i, item_idx in enumerate(others):
                slot_i = pos_i + 1 if pos_i >= target_slot else pos_i
                self.items[item_idx].target_x, self.items[item_idx].target_y = self._slot_pos(slot_i)
            return

        for i, it in enumerate(self.items):
            eff = i + 1 if (self._external_insert_slot is not None and i >= self._external_insert_slot) else i
            it.target_x, it.target_y = self._slot_pos(eff)

    def _sync_expanded_layout(self, animate_width=True, focus_slot=None):
        self._recalc_expanded_size()
        if focus_slot is not None:
            self._scroll_slot_into_view(focus_slot)
        self._recalc_slot_targets()
        if not self.physics_timer.isActive():
            self.physics_timer.start()
        if self._is_expanded:
            if animate_width:
                self.slide_anim.stop()
                self.slide_anim.setStartValue(self._drawer_width)
                self.slide_anim.setEndValue(self._target_expanded_width)
                self.slide_anim.start()
            else:
                self.slide_anim.stop()
                self._drawer_width = self._target_expanded_width
                self._update_geometry()
        self.update()

    def _scroll_slot_into_view(self, slot_idx, immediate=False):
        cols, total_rows, visible_rows, _tw, target_h = self._get_grid_metrics()
        if total_rows <= visible_rows:
            self.target_scroll_y = 0.0
            if immediate:
                self.scroll_y = 0.0
            return
        row = max(0, slot_idx) // max(1, cols)
        pitch_y = self.CARD_HEIGHT + self.CARD_SPACING
        row_top = self._cards_top + row * pitch_y
        row_bottom = row_top + self.CARD_HEIGHT
        view_top = self._cards_top
        view_bottom = target_h - self.SHADOW_PAD - 12
        if row_top + self.target_scroll_y < view_top:
            self.target_scroll_y = float(view_top - row_top)
        elif row_bottom + self.target_scroll_y > view_bottom:
            self.target_scroll_y = float(view_bottom - row_bottom)
        chrome_v = self._cards_top + self.SHADOW_PAD + 12
        content_h = chrome_v + total_rows * self.CARD_HEIGHT + max(0, total_rows - 1) * self.CARD_SPACING
        min_scroll_y = min(0.0, float(target_h) - float(content_h))
        self.target_scroll_y = max(min_scroll_y, min(0.0, self.target_scroll_y))
        if immediate:
            self.scroll_y = self.target_scroll_y

    def set_top_offset(self, offset, save=False):
        """设置并钳制抽屉距离屏幕顶部的垂直偏移量，可选触发持久化回调。"""
        avail = self._get_active_screen_rect()
        max_off = max(0, avail.height() - self.COLLAPSED_HEIGHT - 8)
        new_off = max(4, min(max_off, int(round(offset))))
        if new_off != self.top_offset:
            self.top_offset = new_off
            self._recalc_expanded_size()
            self._update_geometry()
            self.update()
        if save and callable(self.on_position_changed):
            try:
                self.on_position_changed(self.top_offset)
            except Exception as e:
                logging.debug("保存文本抽屉位置失败: %s", e)

    def _update_geometry(self):
        avail = self._get_active_screen_rect()
        target_right = avail.right() + 1
        w = max(self.HANDLE_WIDTH, int(self._drawer_width))
        target_h = getattr(self, "_target_expanded_height", self.COLLAPSED_HEIGHT + 24)
        if w <= self.HANDLE_WIDTH + 4 and not self._is_expanded:
            h = self.COLLAPSED_HEIGHT
        else:
            span_w = max(1, self._target_expanded_width - self.HANDLE_WIDTH)
            t = max(0.0, min(1.0, (w - self.HANDLE_WIDTH) / float(span_w)))
            h = int(round(self.COLLAPSED_HEIGHT + (target_h - self.COLLAPSED_HEIGHT) * t))
        x = target_right - w
        y = max(avail.top(), min(avail.bottom() + 1 - h, avail.top() + self.top_offset))
        target_rect = QRect(x, y, w, h)
        if self.geometry() != target_rect:
            self.setGeometry(target_rect)

    def _update_spring_physics(self):
        moving = False
        if abs(self.target_scroll_y - self.scroll_y) > 0.35:
            self.scroll_y += (self.target_scroll_y - self.scroll_y) * 0.28
            moving = True
            self._recalc_slot_targets()
        elif self.scroll_y != self.target_scroll_y:
            self.scroll_y = self.target_scroll_y
            self._recalc_slot_targets()

        for i, it in enumerate(self.items):
            if self.is_internal_dragging and self.dragging_internal_index == i:
                continue
            dx = it.target_x - it.current_x
            dy = it.target_y - it.current_y
            if abs(dx) > 0.4 or abs(dy) > 0.4:
                it.current_x += dx * 0.28
                it.current_y += dy * 0.28
                moving = True
            else:
                it.current_x = it.target_x
                it.current_y = it.target_y

        if moving:
            self.update()
        else:
            self.physics_timer.stop()

    # ==========================================
    # 置顶自愈
    # ==========================================
    def changeEvent(self, event):
        if event.type() == QEvent.WindowStateChange and self.drawer_enabled:
            if self.isMinimized():
                QTimer.singleShot(15, lambda: self.ensure_on_top(force=True))
        super().changeEvent(event)

    def ensure_on_top(self, force=False):
        if not self.drawer_enabled or self._boss_hidden:
            return
        if self.main_app is not None and self.main_app.isVisible():
            return
        if QApplication.activePopupWidget() is not None or QApplication.activeModalWidget() is not None:
            return

        self._update_geometry()

        need_show = (not self.isVisible()) or self.isMinimized()
        if self.isMinimized():
            self.setWindowState((self.windowState() & ~Qt.WindowMinimized) | Qt.WindowNoState)
        if not self.isVisible():
            self.show()

        if sys.platform != "win32":
            if force or need_show:
                self.raise_()
            return

        try:
            hwnd = int(self.winId())
            user32 = ctypes.windll.user32
            if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, _SW_SHOWNOACTIVATE)
                need_show = True

            fg_hwnd = int(user32.GetForegroundWindow() or 0)
            fg_changed = (fg_hwnd != self._last_fg_hwnd)
            if fg_changed:
                self._last_fg_hwnd = fg_hwnd

            ex_style = user32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
            lost_topmost = ((ex_style & _WS_EX_TOPMOST) == 0)

            covered_by_other = False
            if not (force or need_show or fg_changed or lost_topmost):
                class _RECT(ctypes.Structure):
                    _fields_ = [
                        ("left", ctypes.c_long), ("top", ctypes.c_long),
                        ("right", ctypes.c_long), ("bottom", ctypes.c_long),
                    ]
                self_rc = _RECT()
                if user32.GetWindowRect(hwnd, ctypes.byref(self_rc)):
                    own_pid = os.getpid()
                    dwmapi = getattr(ctypes.windll, "dwmapi", None)
                    prev_hwnd = user32.GetWindow(hwnd, _GW_HWNDPREV)
                    checked = 0
                    while prev_hwnd and checked < 16:
                        checked += 1
                        if user32.IsWindowVisible(prev_hwnd) and not user32.IsIconic(prev_hwnd):
                            pid = ctypes.c_ulong(0)
                            user32.GetWindowThreadProcessId(prev_hwnd, ctypes.byref(pid))
                            if pid.value != own_pid:
                                cloaked = ctypes.c_int(0)
                                is_cloaked = False
                                if dwmapi is not None:
                                    try:
                                        if dwmapi.DwmGetWindowAttribute(
                                            prev_hwnd, _DWMWA_CLOAKED,
                                            ctypes.byref(cloaked), ctypes.sizeof(cloaked),
                                        ) == 0 and cloaked.value != 0:
                                            is_cloaked = True
                                    except Exception:
                                        pass
                                if not is_cloaked:
                                    other_rc = _RECT()
                                    if user32.GetWindowRect(prev_hwnd, ctypes.byref(other_rc)):
                                        if (
                                            other_rc.left < self_rc.right
                                            and other_rc.right > self_rc.left
                                            and other_rc.top < self_rc.bottom
                                            and other_rc.bottom > self_rc.top
                                        ):
                                            covered_by_other = True
                                            break
                        prev_hwnd = user32.GetWindow(prev_hwnd, _GW_HWNDPREV)

            if force or need_show or fg_changed or lost_topmost or covered_by_other:
                flags = _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE
                if need_show:
                    flags |= _SWP_SHOWWINDOW
                user32.SetWindowPos(hwnd, _HWND_TOPMOST, 0, 0, 0, 0, flags)
        except Exception as e:
            logging.debug("文本抽屉置顶自愈检查异常: %s", e)

    # ==========================================
    # 展开、回缩、总开关与老板键
    # ==========================================
    def expand(self):
        if not self.drawer_enabled or self._boss_hidden:
            return
        # 与图片抽屉互斥展开
        if self.peer_drawer is not None and getattr(self.peer_drawer, "_is_expanded", False):
            try:
                self.peer_drawer.retract()
            except Exception:
                pass
        if not self.isVisible():
            self.show()
        self.ensure_on_top(force=True)
        if self._is_expanded:
            self._sync_expanded_layout(animate_width=True)
            self.auto_retract_timer.stop()
            self.update()
            return

        self._recalc_expanded_size()
        self._recalc_slot_targets()
        if self._drawer_width <= self.HANDLE_WIDTH + 6:
            for it in self.items:
                it.current_x = it.target_x
                it.current_y = it.target_y
            self._capture_and_blur_background()

        self._is_expanded = True
        self.auto_retract_timer.stop()
        self.slide_anim.stop()
        self.slide_anim.setStartValue(self._drawer_width)
        self.slide_anim.setEndValue(self._target_expanded_width)
        self.slide_anim.start()
        self._sync_clipboard_paste_hotkey()

    def retract(self):
        self._hide_hover_preview()
        self._sync_clipboard_paste_hotkey(force_off=True)
        if not self._is_expanded and self._drawer_width == self.HANDLE_WIDTH:
            return
        self._is_expanded = False
        self.auto_retract_timer.stop()
        self._is_external_dragging_over = False
        self._external_insert_slot = None
        self._recalc_slot_targets()

        self.slide_anim.stop()
        self.slide_anim.setStartValue(self._drawer_width)
        self.slide_anim.setEndValue(self.HANDLE_WIDTH)
        self.slide_anim.start()

    def toggle(self):
        self.set_feature_enabled(not self.drawer_enabled)
        return self.drawer_enabled

    def set_feature_enabled(self, enabled: bool):
        self.drawer_enabled = bool(enabled)
        if not self.drawer_enabled:
            self._hide_hover_preview()
            self._sync_clipboard_paste_hotkey(force_off=True)
            self.edge_radar_timer.stop()
            self.auto_retract_timer.stop()
            self.slide_anim.stop()
            self._is_expanded = False
            self._is_external_dragging_over = False
            self._external_insert_slot = None
            self._drawer_width = self.HANDLE_WIDTH
            self._update_geometry()
            self.hide()
        else:
            self._is_expanded = False
            self._is_external_dragging_over = False
            self._drawer_width = self.HANDLE_WIDTH
            self._anchor_screen = QApplication.primaryScreen()
            self._update_geometry()
            if not self._boss_hidden:
                self.show()
                self.ensure_on_top(force=True)
            self.edge_radar_timer.start()
        self.update()

    def set_boss_hidden(self, hidden: bool):
        self._boss_hidden = bool(hidden)
        if self._boss_hidden:
            self._hide_hover_preview()
            self._sync_clipboard_paste_hotkey(force_off=True)
            self.auto_retract_timer.stop()
            self._is_expanded = False
            self._drawer_width = self.HANDLE_WIDTH
            self._update_geometry()
            self.hide()
        else:
            if self.drawer_enabled:
                self._drawer_width = self.HANDLE_WIDTH
                self._update_geometry()
                self.show()
                self.ensure_on_top(force=True)

    # ==========================================
    # 边缘光标雷达
    # ==========================================
    def _check_edge_radar(self):
        if not self.drawer_enabled or self._boss_hidden:
            return

        self._zorder_tick = (self._zorder_tick + 1) % 10
        if self._zorder_tick == 0:
            self.ensure_on_top(force=False)

        self._sync_clipboard_paste_hotkey()

        if not self.hover_wake_enabled:
            return

        gpos = QCursor.pos()
        if not self._is_expanded:
            if self._repositioning:
                return
            # 若对端图片抽屉正处于拖拽外部贴图或调整位置状态，避免抢唤醒
            if self.peer_drawer is not None and (
                getattr(self.peer_drawer, "external_drag_pin", None) is not None
                or getattr(self.peer_drawer, "_is_file_dragging_over", False)
                or getattr(self.peer_drawer, "_repositioning", False)
            ):
                return
            cursor_screen = QApplication.screenAt(gpos) or self._resolve_anchor_screen()
            avail = cursor_screen.availableGeometry() if cursor_screen else self._get_active_screen_rect()
            target_right = avail.right() + 1
            top_y = avail.top() + self.top_offset
            bot_y = top_y + self.COLLAPSED_HEIGHT
            dist_to_right = target_right - gpos.x()
            in_hotspot_y = (top_y - 8 <= gpos.y() <= bot_y + 8)
            if in_hotspot_y and self.peer_drawer is not None and getattr(self.peer_drawer, "drawer_enabled", False):
                p_top = avail.top() + getattr(self.peer_drawer, "top_offset", 72)
                p_bot = p_top + getattr(self.peer_drawer, "DRAWER_HEIGHT", 132)
                if p_top - 8 <= gpos.y() <= p_bot + 8:
                    my_dist = abs(gpos.y() - (top_y + bot_y) / 2.0)
                    peer_dist = abs(gpos.y() - (p_top + p_bot) / 2.0)
                    if peer_dist <= my_dist:
                        in_hotspot_y = False
            if 0 <= dist_to_right <= 26 and in_hotspot_y:
                if cursor_screen is not None and cursor_screen is not self._anchor_screen:
                    self._anchor_screen = cursor_screen
                    self._update_geometry()
                self.expand()
        else:
            has_popup = (
                self._context_menu_open
                or self._editor_open
                or self._ole_dragging
                or self._repositioning
                or QApplication.activePopupWidget() is not None
                or QApplication.activeModalWidget() is not None
            )
            if has_popup:
                self.auto_retract_timer.stop()
            elif not self.is_internal_dragging and not self._is_external_dragging_over:
                if not self.geometry().adjusted(-12, -12, 12, 12).contains(gpos):
                    self._hide_hover_preview()
                    if not self.auto_retract_timer.isActive():
                        self.auto_retract_timer.start(180)
                else:
                    self.auto_retract_timer.stop()

    def _on_auto_retract_timeout(self):
        if (
            self._context_menu_open
            or self._editor_open
            or self._ole_dragging
            or self._repositioning
            or QApplication.activePopupWidget() is not None
            or QApplication.activeModalWidget() is not None
        ):
            return
        if self._is_expanded and not self.is_internal_dragging and not self._is_external_dragging_over:
            if not self.geometry().adjusted(-8, -8, 8, 8).contains(QCursor.pos()):
                self.retract()

    # ==========================================
    # 条目增删改、复制与剪贴板 Ctrl+V 接管
    # ==========================================
    def add_text_entry(self, plain_text, html="", title="", is_rich=None, has_images=None, pinned=False, insert_slot=None, keep_open_ms=900):
        """对外公开接口：直接向文本抽屉添加一条纯文本或富文本。"""
        clean_html = sanitize_rich_html(html) if html else ""
        if is_rich is None or has_images is None:
            det_rich, det_img = detect_rich_metadata(clean_html)
            is_rich = det_rich if is_rich is None else bool(is_rich)
            has_images = det_img if has_images is None else bool(has_images)
        if not (plain_text or "").strip() and not has_images:
            return None

        if not self.drawer_enabled:
            self.set_feature_enabled(True)

        item = TextDrawerItem(
            plain_text=plain_text,
            html=clean_html if is_rich else "",
            title=title,
            is_rich=is_rich,
            has_images=has_images,
            pinned=pinned,
        )

        pinned_count = sum(1 for it in self.items if it.pinned)
        if insert_slot is None:
            ins = 0 if pinned else pinned_count
        else:
            ins = max(0, min(len(self.items), int(insert_slot)))
            if pinned:
                ins = min(ins, pinned_count)
            else:
                ins = max(ins, pinned_count)

        nx, ny = self._slot_pos(ins)
        item.current_x = nx
        item.current_y = ny
        item.target_x = nx
        item.target_y = ny
        prev_items = list(self.items)
        self.items.insert(ins, item)
        self._normalize_pin_order()
        if not TextDrawerStorage.save_items(self.items):
            self.items = prev_items
            self._notify_save_error("保存文本条目")
            return None

        final_idx = self.items.index(item)
        if not self._is_expanded:
            self.expand()
        self._sync_expanded_layout(animate_width=False, focus_slot=final_idx)
        if keep_open_ms and keep_open_ms > 0:
            self.auto_retract_timer.start(int(keep_open_ms))
        self.update()
        return item

    def copy_item_to_clipboard(self, item, plain_only=False, tip_pos=None):
        """将指定条目写入系统剪贴板（保留富文本+纯文本 或 仅纯文本）。"""
        if item is None or not _write_item_to_clipboard(item, plain_only=plain_only):
            return False
        self._copied_flash_id = item.id
        self._copied_flash_timer.start()
        self.update()
        if tip_pos is None:
            tip_pos = QCursor.pos()
        if plain_only:
            msg = "📄 已复制纯文本"
        elif item.is_rich:
            msg = "📋 已复制（保留格式）"
        else:
            msg = "📋 已复制到剪贴板"
        QToolTip.showText(tip_pos, msg, None, QRect(), 1500)
        return True

    def paste_from_clipboard(self):
        if not self.drawer_enabled:
            return 0
        cb = QApplication.clipboard()
        if cb is None:
            return 0
        payload = _extract_text_payload_from_mime(cb.mimeData())
        tip_pos = self.mapToGlobal(QPoint(max(24, self.width() // 2), min(self.height() - 12, self._cards_top + 16)))
        if payload is None:
            QToolTip.showText(tip_pos, "📋 剪贴板暂无可粘贴的文本或富文本", None, QRect(), 1800)
            return 0
        plain, html_s, is_rich, has_img, title = payload
        self._hide_hover_preview()
        self.add_text_entry(
            plain_text=plain,
            html=html_s,
            title=title,
            is_rich=is_rich,
            has_images=has_img,
            keep_open_ms=0,
        )
        tag = "富文本" if is_rich else "文本"
        QToolTip.showText(tip_pos, f"📥 已将{tag}粘贴存入文本抽屉", None, QRect(), 1800)
        return 1

    def open_editor_dialog(self, index=None):
        """打开富文本 & Emoji 编辑器（index=None 为新建，否则编辑指定条目）。"""
        self._hide_hover_preview()
        self._sync_clipboard_paste_hotkey(force_off=True)
        self.auto_retract_timer.stop()
        target_item = self.items[index] if (index is not None and 0 <= index < len(self.items)) else None

        self._editor_open = True
        try:
            dlg = TextItemEditorDialog(item=target_item, parent=None)
            if dlg.exec_() == QDialog.Accepted:
                res = dlg.get_result()
                if target_item is not None:
                    old_state = (
                        target_item.title,
                        target_item.plain_text,
                        target_item.html,
                        target_item.is_rich,
                        target_item.has_images,
                        target_item.pinned,
                        target_item.timestamp,
                    )
                    prev_items = list(self.items)
                    target_item.title = res["title"]
                    target_item.plain_text = res["plain_text"]
                    target_item.html = res["html"]
                    target_item.is_rich = res["is_rich"]
                    target_item.has_images = res["has_images"]
                    target_item.pinned = res["pinned"]
                    target_item.timestamp = time.time()
                    target_item.invalidate_cache()
                    self._normalize_pin_order()
                    if not TextDrawerStorage.save_items(self.items):
                        (
                            target_item.title,
                            target_item.plain_text,
                            target_item.html,
                            target_item.is_rich,
                            target_item.has_images,
                            target_item.pinned,
                            target_item.timestamp,
                        ) = old_state
                        target_item.invalidate_cache()
                        self.items = prev_items
                        self._notify_save_error("保存文本编辑")
                    else:
                        self._sync_expanded_layout(animate_width=False, focus_slot=self.items.index(target_item))
                else:
                    self.add_text_entry(
                        plain_text=res["plain_text"],
                        html=res["html"],
                        title=res["title"],
                        is_rich=res["is_rich"],
                        has_images=res["has_images"],
                        pinned=res["pinned"],
                        keep_open_ms=0,
                    )
        finally:
            self._editor_open = False
            self._sync_clipboard_paste_hotkey()
            self.update()

    def _notify_save_error(self, action_desc):
        err = TextDrawerStorage.last_error or "目录不可写或磁盘空间不足"
        QMessageBox.warning(self, "文本抽屉保存失败", f"{action_desc}失败，原内容已保留：\n{err}")

    def _delete_item_at(self, idx):
        if idx is None or not (0 <= idx < len(self.items)):
            return
        removed = self.items.pop(idx)
        if TextDrawerStorage.save_items(self.items):
            TextDrawerStorage.remove_item_files(removed)
        else:
            self.items.insert(idx, removed)
            self._notify_save_error("删除文本条目")
        self.hovered_delete_btn_index = None
        self.hovered_edit_btn_index = None
        self.hovered_card_index = None
        self._hide_hover_preview()
        if self._is_expanded:
            self._sync_expanded_layout(animate_width=False)
        else:
            self._recalc_expanded_size()
            self._recalc_slot_targets()
        self.update()

    def _toggle_pin_at(self, idx):
        if idx is None or not (0 <= idx < len(self.items)):
            return
        prev_items = list(self.items)
        it = self.items[idx]
        it.pinned = not it.pinned
        self._normalize_pin_order()
        if not TextDrawerStorage.save_items(self.items):
            it.pinned = not it.pinned
            self.items = prev_items
            self._notify_save_error("更新置顶状态")
            return
        self._sync_expanded_layout(animate_width=False, focus_slot=self.items.index(it))

    # ==========================================
    # 悬停放大预览调度
    # ==========================================
    def _hide_hover_preview(self):
        if self.hover_preview_timer.isActive():
            self.hover_preview_timer.stop()
        self.hover_preview_index = None
        if self.hover_preview and self.hover_preview.isVisible():
            self.hover_preview.hide()

    def _schedule_hover_preview(self, index):
        if index is None or not (0 <= index < len(self.items)):
            self._hide_hover_preview()
            return
        if self.hover_preview.isVisible():
            if self.hover_preview_index != index:
                self._show_hover_preview_for(index)
            return
        if self.hover_preview_index != index or not self.hover_preview_timer.isActive():
            self.hover_preview_index = index
            self.hover_preview_timer.start()

    def _on_hover_preview_timeout(self):
        if (
            not self._is_expanded
            or self.is_internal_dragging
            or self.dragging_internal_index is not None
            or self.hovered_delete_btn_index is not None
            or self.hovered_edit_btn_index is not None
            or self._context_menu_open
            or self._editor_open
            or self._ole_dragging
            or QApplication.activePopupWidget() is not None
        ):
            return
        idx = self.hovered_card_index
        if idx is None or not (0 <= idx < len(self.items)):
            return
        self._show_hover_preview_for(idx)

    def _show_hover_preview_for(self, index):
        if not self._is_expanded or not (0 <= index < len(self.items)):
            self._hide_hover_preview()
            return
        it = self.items[index]
        self.hover_preview_index = index
        card_local = QRect(int(it.current_x), int(it.current_y), int(self.CARD_WIDTH), int(self.CARD_HEIGHT))
        card_global = QRect(self.mapToGlobal(card_local.topLeft()), card_local.size())
        screen = QApplication.screenAt(card_global.center()) or self._resolve_anchor_screen()
        avail = screen.availableGeometry() if screen else self._get_active_screen_rect()
        self.hover_preview.show_for_item(it, card_global, self.geometry(), avail)

    # ==========================================
    # 无焦点悬停 Ctrl+V 接管
    # ==========================================
    def _sync_clipboard_paste_hotkey(self, force_off=False):
        want_active = False
        if (
            not force_off
            and self.drawer_enabled
            and self.isVisible()
            and self._is_expanded
            and not self._context_menu_open
            and not self._editor_open
            and not self._ole_dragging
            and QApplication.activeModalWidget() is None
            and QApplication.activePopupWidget() is None
        ):
            want_active = self.geometry().adjusted(-2, -2, 2, 2).contains(QCursor.pos())

        if want_active == self._paste_hotkey_registered:
            return

        if sys.platform != "win32":
            self._paste_hotkey_registered = False
            return

        user32 = ctypes.windll.user32
        try:
            hwnd = int(self.winId())
        except Exception:
            hwnd = 0

        if want_active and hwnd:
            if user32.RegisterHotKey(hwnd, self._paste_hotkey_id, 0x0002 | 0x4000, 0x56):
                self._paste_hotkey_registered = True
        else:
            if hwnd:
                try:
                    user32.UnregisterHotKey(hwnd, self._paste_hotkey_id)
                except Exception:
                    pass
            self._paste_hotkey_registered = False

    def nativeEvent(self, eventType, message):
        if self._paste_hotkey_registered and eventType in (b"windows_generic_MSG", "windows_generic_MSG"):
            try:
                msg = wintypes.MSG.from_address(int(message))
                if msg.message == 0x0312 and int(msg.wParam) == self._paste_hotkey_id:
                    QTimer.singleShot(0, self.paste_from_clipboard)
                    return True, 0
            except Exception:
                pass
        return super().nativeEvent(eventType, message)

    def keyPressEvent(self, event):
        if (event.modifiers() & Qt.ControlModifier) and event.key() == Qt.Key_V:
            self.paste_from_clipboard()
            event.accept()
            return
        super().keyPressEvent(event)

    def enterEvent(self, event):
        self._sync_clipboard_paste_hotkey()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hide_hover_preview()
        self._hovered_header_btn = None
        self.hovered_card_index = None
        self.hovered_delete_btn_index = None
        self.hovered_edit_btn_index = None
        self._sync_clipboard_paste_hotkey(force_off=True)
        self.update()
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._hide_hover_preview()
        self._sync_clipboard_paste_hotkey(force_off=True)
        super().hideEvent(event)

    def closeEvent(self, event):
        self._hide_hover_preview()
        self._sync_clipboard_paste_hotkey(force_off=True)
        if self.hover_preview:
            try:
                self.hover_preview.close()
            except Exception:
                pass
        super().closeEvent(event)

    # ==========================================
    # 外部文本 / HTML / txt 拖入支持
    # ==========================================
    def dragEnterEvent(self, event):
        if not self.drawer_enabled or self._ole_dragging:
            event.ignore()
            return
        mime = event.mimeData()
        if _has_acceptable_text_mime(mime):
            self._is_external_dragging_over = True
            self.auto_retract_timer.stop()
            if not self._is_expanded:
                self.expand()
            self._external_insert_slot = self._calc_slot_from_pos(event.pos().x(), event.pos().y(), for_insert=True)
            self._sync_expanded_layout(animate_width=True, focus_slot=self._external_insert_slot)
            # 入柜以复制为默认，绝不以 MoveAction 移动/删除来源文本或文件
            event.setDropAction(Qt.CopyAction)
            event.accept()
            return
        event.ignore()

    def dragMoveEvent(self, event):
        if not self._is_external_dragging_over:
            event.ignore()
            return
        self.auto_retract_timer.stop()
        slot = self._calc_slot_from_pos(event.pos().x(), event.pos().y(), for_insert=True)
        if slot != self._external_insert_slot:
            self._external_insert_slot = slot
            self._sync_expanded_layout(animate_width=True, focus_slot=slot)
        event.setDropAction(Qt.CopyAction)
        event.accept()

    def dragLeaveEvent(self, event):
        self._is_external_dragging_over = False
        self._external_insert_slot = None
        if self._is_expanded:
            self._sync_expanded_layout(animate_width=True)
        self.update()
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        self._is_external_dragging_over = False
        ins_slot = self._external_insert_slot
        self._external_insert_slot = None
        payload = _extract_text_payload_from_mime(event.mimeData())
        if payload is not None:
            plain, html_s, is_rich, has_img, title = payload
            added = self.add_text_entry(
                plain_text=plain,
                html=html_s,
                title=title,
                is_rich=is_rich,
                has_images=has_img,
                insert_slot=ins_slot,
                keep_open_ms=650,
            )
            if added is not None:
                event.setDropAction(Qt.CopyAction)
                event.accept()
                return
        if self._is_expanded:
            self._sync_expanded_layout(animate_width=False)
        event.ignore()

    # ==========================================
    # 顶栏按钮区域计算
    # ==========================================
    def _header_button_rects(self):
        right = float(self.width()) - float(self.PADDING_RIGHT)
        top = float(self.SHADOW_PAD) + 7.0
        btn_h = 22.0
        paste_w = 50.0
        add_w = 50.0
        gap = 6.0
        add_r = QRectF(right - add_w, top, add_w, btn_h)
        paste_r = QRectF(add_r.left() - gap - paste_w, top, paste_w, btn_h)
        return add_r, paste_r

    # ==========================================
    # 鼠标事件：单击复制 / 内部排序 / 拖出投放 / 滚轮
    # ==========================================
    def wheelEvent(self, event):
        if not self._is_expanded:
            return
        delta = event.angleDelta().y()
        if delta == 0:
            return
        _, total_rows, visible_rows, _tw, target_h = self._get_grid_metrics()
        if total_rows <= visible_rows:
            return
        chrome_v = self._cards_top + self.SHADOW_PAD + 12
        content_h = chrome_v + total_rows * self.CARD_HEIGHT + max(0, total_rows - 1) * self.CARD_SPACING
        min_scroll_y = min(0.0, float(target_h) - float(content_h))
        step = (self.CARD_HEIGHT + self.CARD_SPACING) * 0.65
        self.target_scroll_y = max(min_scroll_y, min(0.0, self.target_scroll_y + (step if delta > 0 else -step)))
        self._hide_hover_preview()
        if not self.physics_timer.isActive():
            self.physics_timer.start()
        event.accept()

    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            return
        self._hide_hover_preview()
        pos = event.pos()

        if not self._is_expanded:
            self._repositioning = True
            self._reposition_started = False
            self._reposition_start_global_y = event.globalPos().y()
            self._reposition_start_offset = self.top_offset
            self.auto_retract_timer.stop()
            return

        # 1. 顶栏快捷按钮
        add_r, paste_r = self._header_button_rects()
        if add_r.contains(pos):
            self.open_editor_dialog(index=None)
            return
        if paste_r.contains(pos):
            self.paste_from_clipboard()
            return

        # 2. 实时按点击坐标命中卡片及右上角快捷按钮（防止快速移入即点漏检）
        if pos.y() >= self._cards_top:
            for i, it in enumerate(self.items):
                card_r = QRectF(it.current_x, it.current_y, self.CARD_WIDTH, self.CARD_HEIGHT)
                if card_r.contains(pos):
                    self.hovered_card_index = i
                    del_r = QRectF(it.current_x + self.CARD_WIDTH - 22, it.current_y + 5, 17, 17)
                    edit_r = QRectF(it.current_x + self.CARD_WIDTH - 42, it.current_y + 5, 17, 17)
                    if del_r.contains(pos):
                        self._delete_item_at(i)
                        return
                    if edit_r.contains(pos):
                        self.open_editor_dialog(index=i)
                        return
                    self.dragging_internal_index = i
                    self.internal_drag_start_pos = event.globalPos()
                    self.is_internal_dragging = False
                    self.drag_offset_x = float(pos.x()) - it.current_x
                    self.drag_offset_y = float(pos.y()) - it.current_y
                    return

        # 3. 点在顶栏标题区或抽屉空白边框上：按住上下拖动调整抽屉位置
        self._repositioning = True
        self._reposition_started = False
        self._reposition_start_global_y = event.globalPos().y()
        self._reposition_start_offset = self.top_offset
        self.auto_retract_timer.stop()

    def _start_ole_text_drag(self, card_index):
        """将指定文本卡片通过 Windows 原生 OLE QDrag 拖放到外部对话框（不自动模拟粘贴）。"""
        if card_index is None or not (0 <= card_index < len(self.items)):
            self._ole_dragging = False
            return
        item = self.items[card_index]

        self.is_internal_dragging = False
        self.dragging_internal_index = None
        self.internal_drag_start_pos = None
        self._hide_hover_preview()
        self._recalc_slot_targets()
        self.update()

        # 仅当用户显式开启“拖动时同步复制到剪贴板”开关时才同步写入剪贴板（默认关闭）
        if self.drag_sync_clipboard:
            _write_item_to_clipboard(item, plain_only=False)

        self._ole_dragging = True
        # 立即收起到侧边条（避免 QPropertyAnimation 在 OLE DoDragDrop 期间反复改几何干扰拖拽）
        if self._is_expanded:
            self._hide_hover_preview()
            self._sync_clipboard_paste_hotkey(force_off=True)
            self.slide_anim.stop()
            self.auto_retract_timer.stop()
            self._is_expanded = False
            self._drawer_width = self.HANDLE_WIDTH
            self._update_geometry()

        # 释放当前窗口的鼠标捕获，确保 Windows OLE DoDragDrop 正常接管全局拖放
        grabber = QWidget.mouseGrabber()
        if grabber is not None:
            try:
                grabber.releaseMouse()
            except Exception:
                pass
        try:
            self.releaseMouse()
        except Exception:
            pass

        drop_action = Qt.IgnoreAction
        try:
            drag = QDrag(self)
            drag.setMimeData(_build_mime_data_for_item(item, plain_only=False))
            drag_pm = _build_text_drag_pixmap(item)
            drag.setPixmap(drag_pm)
            drag.setHotSpot(QPoint(22, 18))
            # 同时开放 CopyAction | MoveAction，兼容要求 MoveAction 才接受文字拖入的编辑器与网页输入框
            drop_action = drag.exec_(Qt.CopyAction | Qt.MoveAction, Qt.CopyAction)
        finally:
            self._ole_dragging = False

        end_pos = QCursor.pos()
        if drop_action != Qt.IgnoreAction:
            if self.remove_on_drop and item in self.items:
                self._delete_item_at(self.items.index(item))
        else:
            # 目标窗口拒绝文本拖放（例如微信聊天框）——绝不自动模拟粘贴
            screen = QApplication.screenAt(end_pos) or self._resolve_anchor_screen()
            avail = screen.availableGeometry() if screen else self._get_active_screen_rect()
            if end_pos.x() < avail.right() - self.HANDLE_WIDTH - 6:
                if self.drag_sync_clipboard:
                    QToolTip.showText(end_pos, "📋 该窗口不支持直接拖入文本，已同步复制到剪贴板", None, QRect(), 2200)
                else:
                    QToolTip.showText(end_pos, "💡 该窗口不支持直接拖入文本，可单击卡片复制", None, QRect(), 2200)

    def mouseMoveEvent(self, event):
        pos = event.pos()
        gpos = event.globalPos()

        if self._repositioning:
            dy = gpos.y() - self._reposition_start_global_y
            if not self._reposition_started and abs(dy) > 4:
                self._reposition_started = True
                self.setCursor(Qt.SizeVerCursor)
                self._hide_hover_preview()
            if self._reposition_started:
                self.set_top_offset(self._reposition_start_offset + dy, save=False)
                self.auto_retract_timer.stop()
            return

        if self.dragging_internal_index is not None and self.dragging_internal_index < len(self.items):
            self._hide_hover_preview()
            if not self.is_internal_dragging:
                if (gpos - self.internal_drag_start_pos).manhattanLength() > 5:
                    self.is_internal_dragging = True
                    if not self.physics_timer.isActive():
                        self.physics_timer.start()

            if self.is_internal_dragging:
                # 拖出抽屉左边界/上下边界即刻切换为系统级 OLE 文本拖拽，可直接拖进任意外部输入框
                if not self.rect().adjusted(-4, -4, 4, 4).contains(pos):
                    idx = self.dragging_internal_index
                    self.is_internal_dragging = False
                    self.dragging_internal_index = None
                    self.internal_drag_start_pos = None
                    self._ole_dragging = True
                    QTimer.singleShot(0, lambda i=idx: self._start_ole_text_drag(i))
                    return

                drag_item = self.items[self.dragging_internal_index]
                min_x = float(self.SHADOW_PAD) + 4.0
                max_x = max(min_x, float(self.width()) - float(self.CARD_WIDTH) - 4.0)
                min_y = float(self._cards_top)
                max_y = max(min_y, float(self.height()) - float(self.SHADOW_PAD) - 4.0 - float(self.CARD_HEIGHT))
                drag_item.current_x = max(min_x, min(max_x, float(pos.x()) - self.drag_offset_x))
                drag_item.current_y = max(min_y, min(max_y, float(pos.y()) - self.drag_offset_y))
                self._recalc_slot_targets()
                self.update()
                return

        prev_card = self.hovered_card_index
        prev_del = self.hovered_delete_btn_index
        prev_edit = self.hovered_edit_btn_index
        prev_hdr = self._hovered_header_btn

        self.hovered_card_index = None
        self.hovered_delete_btn_index = None
        self.hovered_edit_btn_index = None
        self._hovered_header_btn = None

        if self._is_expanded:
            add_r, paste_r = self._header_button_rects()
            if add_r.contains(pos):
                self._hovered_header_btn = "add"
            elif paste_r.contains(pos):
                self._hovered_header_btn = "paste"
            elif pos.y() >= self._cards_top:
                for i, it in enumerate(self.items):
                    card_r = QRectF(it.current_x, it.current_y, self.CARD_WIDTH, self.CARD_HEIGHT)
                    if card_r.contains(pos):
                        self.hovered_card_index = i
                        del_r = QRectF(it.current_x + self.CARD_WIDTH - 22, it.current_y + 5, 17, 17)
                        edit_r = QRectF(it.current_x + self.CARD_WIDTH - 42, it.current_y + 5, 17, 17)
                        if del_r.contains(pos):
                            self.hovered_delete_btn_index = i
                        elif edit_r.contains(pos):
                            self.hovered_edit_btn_index = i
                        break

        if (
            prev_card != self.hovered_card_index
            or prev_del != self.hovered_delete_btn_index
            or prev_edit != self.hovered_edit_btn_index
            or prev_hdr != self._hovered_header_btn
        ):
            self.update()

        if self._is_expanded:
            if self.hovered_card_index is not None or self._hovered_header_btn is not None:
                self.setCursor(Qt.PointingHandCursor)
            else:
                self.setCursor(Qt.SizeVerCursor)
        else:
            self.setCursor(Qt.SizeVerCursor)

        if (
            self._is_expanded
            and self.hovered_card_index is not None
            and self.hovered_delete_btn_index is None
            and self.hovered_edit_btn_index is None
            and not self._context_menu_open
            and not self._editor_open
            and QApplication.activePopupWidget() is None
        ):
            self._schedule_hover_preview(self.hovered_card_index)
        else:
            self._hide_hover_preview()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.LeftButton:
            return

        if self._repositioning:
            was_moved = self._reposition_started
            self._repositioning = False
            self._reposition_started = False
            self.setCursor(Qt.ArrowCursor)
            if was_moved:
                self.set_top_offset(self.top_offset, save=True)
                if self._is_expanded:
                    self._capture_and_blur_background()
                    self.update()
            elif not self._is_expanded and self.drawer_enabled:
                self.expand()
            return

        if self.dragging_internal_index is not None and 0 <= self.dragging_internal_index < len(self.items):
            idx = self.dragging_internal_index
            if self.is_internal_dragging:
                # 抽屉内部拖拽排序完成
                drag_item = self.items[idx]
                target_slot = self._calc_slot_from_pos(
                    drag_item.current_x + self.CARD_WIDTH / 2.0,
                    drag_item.current_y + self.CARD_HEIGHT / 2.0,
                )
                pinned_count = sum(1 for it in self.items if it.pinned)
                if drag_item.pinned:
                    target_slot = max(0, min(max(0, pinned_count - 1), target_slot))
                else:
                    target_slot = max(pinned_count, min(len(self.items) - 1, target_slot))

                prev_items = list(self.items)
                moved = self.items.pop(idx)
                self.items.insert(target_slot, moved)
                if not TextDrawerStorage.save_items(self.items):
                    self.items = prev_items
                    self._notify_save_error("保存文本排序")
                self.dragging_internal_index = None
                self.is_internal_dragging = False
                self._recalc_slot_targets()
                if not self.physics_timer.isActive():
                    self.physics_timer.start()
                self.update()
                return
            else:
                # 位移 <= 5px：单击卡片 → 一键复制
                it = self.items[idx]
                self.dragging_internal_index = None
                self.is_internal_dragging = False
                self.copy_item_to_clipboard(it, plain_only=False, tip_pos=event.globalPos())
                return

        self.dragging_internal_index = None
        self.is_internal_dragging = False

    def contextMenuEvent(self, event):
        if self.is_internal_dragging or self.dragging_internal_index is not None or self._ole_dragging:
            event.accept()
            return
        if not self._is_expanded:
            event.ignore()
            return

        self._hide_hover_preview()
        pos = event.pos()
        gpos = event.globalPos()

        target_idx = None
        if pos.y() >= self._cards_top:
            for i, it in enumerate(self.items):
                if QRectF(it.current_x, it.current_y, self.CARD_WIDTH, self.CARD_HEIGHT).contains(pos):
                    target_idx = i
                    break

        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu {
                background-color: #FFFFFF;
                border: 1px solid #E4E4E7;
                border-radius: 10px;
                padding: 5px;
                font-family: "Segoe UI Variable Text", "Segoe UI", "Microsoft YaHei UI", sans-serif;
                font-size: 12.5px;
                color: #18181B;
            }
            QMenu::item {
                padding: 6px 14px;
                border-radius: 6px;
            }
            QMenu::item:selected {
                background-color: #F4F4F5;
                color: #09090B;
            }
            QMenu::separator {
                height: 1px;
                background: #ECECEF;
                margin: 4px 8px;
            }
        """)

        act_edit = act_copy = act_copy_plain = act_qr = act_pin = act_del = None
        if target_idx is not None and 0 <= target_idx < len(self.items):
            it = self.items[target_idx]
            act_edit = menu.addAction("✏️ 编辑内容")
            act_copy = menu.addAction("📋 复制（保留格式）" if it.is_rich else "📋 复制内容")
            if it.is_rich:
                act_copy_plain = menu.addAction("📄 仅复制纯文本")
            act_qr = menu.addAction("🔲 生成二维码")
            act_pin = menu.addAction("📌 取消置顶" if it.pinned else "📌 置顶到最前")
            act_del = menu.addAction("🗑️ 删除此条")
            menu.addSeparator()

        act_new = menu.addAction("➕ 新建文本...")
        act_paste = menu.addAction("📥 粘贴剪贴板文本 (Ctrl+V)")
        act_clear_unpinned = act_clear_all = None
        unpinned_cnt = sum(1 for it in self.items if not it.pinned)
        if unpinned_cnt > 0 and unpinned_cnt < len(self.items):
            act_clear_unpinned = menu.addAction(f"🧹 清空未置顶条目 ({unpinned_cnt})")
        if len(self.items) > 0:
            act_clear_all = menu.addAction("🗑️ 清空全部文本...")

        self._context_menu_open = True
        self.auto_retract_timer.stop()
        self._sync_clipboard_paste_hotkey(force_off=True)
        try:
            chosen = menu.exec_(gpos)
        finally:
            self._context_menu_open = False

        if chosen is None:
            return
        if target_idx is not None and 0 <= target_idx < len(self.items):
            it = self.items[target_idx]
            if chosen == act_edit:
                self.open_editor_dialog(index=target_idx)
                return
            if chosen == act_copy:
                self.copy_item_to_clipboard(it, plain_only=False, tip_pos=gpos)
                return
            if act_copy_plain is not None and chosen == act_copy_plain:
                self.copy_item_to_clipboard(it, plain_only=True, tip_pos=gpos)
                return
            if act_qr is not None and chosen == act_qr:
                txt = (it.plain_text or "").strip()
                if txt:
                    fn = (
                        getattr(sys.modules.get("__main__"), "open_text_qr_dialog", None)
                        or getattr(sys.modules.get("capture"), "open_text_qr_dialog", None)
                    )
                    if callable(fn):
                        fn(txt, parent=None, main_app_ref=self.main_app_ref)
                return
            if chosen == act_pin:
                self._toggle_pin_at(target_idx)
                return
            if chosen == act_del:
                self._delete_item_at(target_idx)
                return

        if chosen == act_new:
            self.open_editor_dialog(index=None)
        elif chosen == act_paste:
            self.paste_from_clipboard()
        elif act_clear_unpinned is not None and chosen == act_clear_unpinned:
            old_items = list(self.items)
            kept = [it for it in old_items if it.pinned]
            removed_list = [it for it in old_items if not it.pinned]
            self.items = kept
            if TextDrawerStorage.save_items(self.items):
                for it in removed_list:
                    TextDrawerStorage.remove_item_files(it)
            else:
                self.items = old_items
                self._notify_save_error("清理未置顶文本")
            self._sync_expanded_layout(animate_width=False)
        elif act_clear_all is not None and chosen == act_clear_all:
            reply = QMessageBox.question(
                self, "清空文本抽屉",
                f"确定清空文本抽屉中的全部 {len(self.items)} 条内容吗？此操作不可撤销。",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if reply == QMessageBox.Yes:
                old_items = list(self.items)
                self.items.clear()
                if TextDrawerStorage.save_items(self.items):
                    for it in old_items:
                        TextDrawerStorage.remove_item_files(it)
                else:
                    self.items = old_items
                    self._notify_save_error("清空文本抽屉")
                self._sync_expanded_layout(animate_width=False)

    # ==========================================
    # 绘制：冰晶毛玻璃外壳、微区分感应条与文本卡片
    # ==========================================
    @staticmethod
    def _build_left_rounded_path(left, top, right, bottom, radius):
        path = QPainterPath()
        r = min(radius, (bottom - top) / 2.0, (right - left) / 2.0)
        if r < 1.0:
            path.addRect(QRectF(left, top, right - left, bottom - top))
            return path
        path.moveTo(right, top)
        path.lineTo(left + r, top)
        path.quadTo(left, top, left, top + r)
        path.lineTo(left, bottom - r)
        path.quadTo(left, bottom, left + r, bottom)
        path.lineTo(right, bottom)
        path.closeSubpath()
        return path

    def _paint_collapsed_handle(self, painter, w, h):
        pill_rect = QRectF(4, 15, w - 6, max(24.0, h - 30))
        pill_path = QPainterPath()
        pill_path.addRoundedRect(pill_rect, 5, 5)

        shadow_p = QPainterPath()
        shadow_p.addRoundedRect(pill_rect.adjusted(-1.5, -1.5, 1.5, 1.5), 6, 6)
        painter.fillPath(shadow_p, QBrush(QColor(15, 23, 42, 38)))

        grad = QLinearGradient(0, pill_rect.top(), 0, pill_rect.bottom())
        grad.setColorAt(0.0, QColor(246, 249, 255, 230))
        grad.setColorAt(1.0, QColor(225, 232, 246, 228))
        painter.fillPath(pill_path, QBrush(grad))
        painter.setPen(QPen(QColor(100, 116, 139, 175), 1.0))
        painter.drawPath(pill_path)

        # 与图片抽屉一致的单条完整竖线，采用低饱和柔和浅雾灰蓝（浅色不鲜艳）
        cx = pill_rect.center().x()
        inset = min(13.0, pill_rect.height() * 0.22)
        painter.setPen(QPen(QColor(156, 170, 190, 215), 2.3, Qt.SolidLine, Qt.RoundCap))
        painter.drawLine(QPointF(cx, pill_rect.top() + inset), QPointF(cx, pill_rect.bottom() - inset))

    def _paint_drawer_glass(self, painter, left, top, right, bottom, radius):
        for i, alpha in enumerate([4, 7, 11, 16, 22]):
            offset = float(5 - i) * 1.3
            sp = self._build_left_rounded_path(left - offset, top - offset + 1.0, right, bottom + offset + 1.0, radius + offset)
            painter.fillPath(sp, QBrush(QColor(15, 23, 42, alpha)))

        drawer_path = self._build_left_rounded_path(left, top, right, bottom, radius)
        painter.save()
        painter.setClipPath(drawer_path)
        painter.fillPath(drawer_path, QBrush(QColor(235, 240, 248, 225)))

        if self._frosted_bg_pixmap and not self._frosted_bg_pixmap.isNull():
            bg_offset_x = self._frosted_bg_screen_x - self.x()
            bg_offset_y = self._frosted_bg_screen_y - self.y()
            painter.drawPixmap(int(bg_offset_x), int(bg_offset_y), self._frosted_bg_pixmap)

        glass_sheen = QLinearGradient(0, top, 0, bottom)
        glass_sheen.setColorAt(0.0, QColor(255, 255, 255, 116))
        glass_sheen.setColorAt(0.5, QColor(250, 249, 247, 56))
        glass_sheen.setColorAt(1.0, QColor(238, 236, 232, 86))
        painter.fillRect(QRectF(left, top, right - left, bottom - top), QBrush(glass_sheen))
        painter.restore()

        inner_path = self._build_left_rounded_path(left + 1.0, top + 1.0, right, bottom - 1.0, radius - 1.0)
        painter.setPen(QPen(QColor(255, 255, 255, 210), 1.4))
        painter.drawPath(inner_path)

        painter.setPen(QPen(QColor(100, 116, 139, 85), 1.0))
        painter.drawPath(drawer_path)

        # 左侧微握把提示（上下拖动顶栏或边框可调整抽屉停靠位置）
        grip_x = left + 5.5
        mid_y = (top + bottom) / 2.0
        grip_c = QColor(148, 163, 184, 210) if self._repositioning else QColor(100, 116, 139, 90)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(grip_c))
        for dy in (-6.0, 0.0, 6.0):
            painter.drawEllipse(QPointF(grip_x, mid_y + dy), 1.35, 1.35)

    def _paint_header(self, painter):
        top = float(self.SHADOW_PAD) + 6.0
        painter.setFont(_text_ui_font(9, QFont.DemiBold))
        painter.setPen(QColor(39, 39, 42))
        title_str = f"📝 文本抽屉 · {len(self.items)}" if self.items else "📝 文本抽屉"
        painter.drawText(QRectF(self.PADDING_LEFT + 2, top, 140, 24), Qt.AlignLeft | Qt.AlignVCenter, title_str)

        add_r, paste_r = self._header_button_rects()
        for key, rect, label in (("paste", paste_r, "粘贴"), ("add", add_r, "＋新建")):
            hovered = (self._hovered_header_btn == key)
            p = QPainterPath()
            p.addRoundedRect(rect, 6, 6)
            if hovered:
                painter.fillPath(p, QBrush(QColor(250, 241, 222, 235)))
                painter.setPen(QPen(QColor(182, 134, 58, 190), 1.0))
                txt_color = QColor(122, 81, 16)
            else:
                painter.fillPath(p, QBrush(QColor(255, 255, 255, 175)))
                painter.setPen(QPen(QColor(148, 163, 184, 120), 1.0))
                txt_color = QColor(63, 63, 70)
            painter.drawPath(p)
            painter.setFont(_text_ui_font(8, QFont.DemiBold if hovered else QFont.Normal))
            painter.setPen(txt_color)
            painter.drawText(rect, Qt.AlignCenter, label)

    def _get_card_rich_doc(self, it, text_w):
        if it._card_doc_cache is not None and it._card_doc_width == int(text_w):
            return it._card_doc_cache
        doc = QTextDocument()
        doc.setDefaultFont(_text_ui_font(8))
        doc.setDocumentMargin(0)
        doc.setDefaultStyleSheet(
            "body { color: #27272A; line-height: 1.25; }"
            "p, div { margin: 0px 0px 2px 0px; }"
            "img { max-height: 22px; }"
        )
        doc.setHtml(it.html)
        doc.setTextWidth(float(text_w))
        it._card_doc_cache = doc
        it._card_doc_width = int(text_w)
        return doc

    def _paint_single_card(self, painter, idx, it):
        cx, cy = it.current_x, it.current_y
        is_hover = (self.hovered_card_index == idx)
        is_drag = (self.is_internal_dragging and self.dragging_internal_index == idx)
        is_flashed = (self._copied_flash_id == it.id)
        card_rect = QRectF(cx, cy, self.CARD_WIDTH, self.CARD_HEIGHT)

        # 柔和投影
        sh = QPainterPath()
        sh.addRoundedRect(card_rect.adjusted(0, 1.5, 0, 2.0), 11, 11)
        painter.fillPath(sh, QBrush(QColor(15, 23, 42, 22)))

        card_path = QPainterPath()
        card_path.addRoundedRect(card_rect, 11, 11)
        grad = QLinearGradient(0, card_rect.top(), 0, card_rect.bottom())
        if is_drag or is_flashed:
            grad.setColorAt(0.0, QColor(253, 248, 236, 244))
            grad.setColorAt(1.0, QColor(246, 235, 210, 232))
            border_c, border_w = QColor(182, 134, 58, 235), 1.8
        elif is_hover:
            grad.setColorAt(0.0, QColor(255, 255, 255, 244))
            grad.setColorAt(1.0, QColor(249, 246, 240, 224))
            border_c, border_w = QColor(196, 152, 76, 210), 1.5
        else:
            grad.setColorAt(0.0, QColor(255, 255, 255, 212))
            grad.setColorAt(1.0, QColor(244, 247, 252, 182))
            border_c, border_w = QColor(148, 163, 184, 115), 1.0

        painter.fillPath(card_path, QBrush(grad))

        # 左侧 3px 状态色条（置顶=柔和浅香槟金 / 富文本=柔和浅雾灰蓝 / 纯文本=浅银灰）
        bar_color = (
            QColor(196, 152, 76, 200) if it.pinned
            else (QColor(156, 170, 190, 185) if it.is_rich else QColor(195, 203, 214, 170))
        )
        painter.save()
        painter.setClipPath(card_path)
        painter.fillRect(QRectF(cx, cy + 8, 3.2, self.CARD_HEIGHT - 16), QBrush(bar_color))
        painter.restore()

        inner_card = QPainterPath()
        inner_card.addRoundedRect(card_rect.adjusted(1.0, 1.0, -1.0, -1.0), 10, 10)
        painter.setPen(QPen(QColor(255, 255, 255, 230), 1.0))
        painter.drawPath(inner_card)
        painter.setPen(QPen(border_c, border_w))
        painter.drawPath(card_path)

        # 内容区绘制
        pad_l = 12.0
        pad_r = 46.0 if (is_hover and not self.is_internal_dragging) else 10.0
        content_w = max(60.0, self.CARD_WIDTH - pad_l - pad_r)

        if it.title:
            title_prefix = "📌 " if it.pinned else ""
            painter.setFont(_text_ui_font(8, QFont.DemiBold))
            painter.setPen(QColor(24, 24, 27))
            tr = QRectF(cx + pad_l, cy + 7, content_w, 17)
            elided = painter.fontMetrics().elidedText(title_prefix + it.title, Qt.ElideRight, int(content_w))
            painter.drawText(tr, Qt.AlignLeft | Qt.AlignVCenter, elided)
            body_y = cy + 25
            body_h = self.CARD_HEIGHT - 32
        else:
            body_y = cy + 8
            body_h = self.CARD_HEIGHT - 16

        body_rect = QRectF(cx + pad_l, body_y, self.CARD_WIDTH - pad_l - 10.0, body_h)

        if it.is_rich and it.html:
            painter.save()
            painter.setClipRect(body_rect)
            painter.translate(body_rect.left(), body_rect.top())
            doc = self._get_card_rich_doc(it, body_rect.width())
            ctx = QAbstractTextDocumentLayout.PaintContext()
            ctx.clip = QRectF(0, 0, body_rect.width(), body_rect.height())
            doc.documentLayout().draw(painter, ctx)
            painter.restore()
        else:
            lines = it.summary_lines()
            preview = "\n".join(lines[:3]) if lines else "(空文本)"
            if it.pinned and not it.title:
                preview = "📌 " + preview
            painter.setFont(_text_ui_font(8))
            painter.setPen(QColor(55, 65, 81) if it.title else QColor(24, 24, 27))
            painter.save()
            painter.setClipRect(body_rect)
            painter.drawText(body_rect, Qt.AlignLeft | Qt.AlignTop | Qt.TextWordWrap, preview[:120])
            painter.restore()

        # 右下角极简状态角标
        badge_txt = "已复制" if is_flashed else ("图文" if it.has_images else ("富文本" if it.is_rich else ""))
        if badge_txt:
            painter.setFont(_text_ui_font(7, QFont.DemiBold))
            bw = painter.fontMetrics().horizontalAdvance(badge_txt) + 10
            br = QRectF(cx + self.CARD_WIDTH - bw - 6, cy + self.CARD_HEIGHT - 19, bw, 14)
            bp = QPainterPath()
            bp.addRoundedRect(br, 4, 4)
            if is_flashed:
                painter.fillPath(bp, QBrush(QColor(182, 134, 58, 225)))
                painter.setPen(QColor(255, 255, 255))
            else:
                painter.fillPath(bp, QBrush(QColor(241, 245, 249, 230)))
                painter.setPen(QColor(100, 116, 139))
            painter.drawText(br, Qt.AlignCenter, badge_txt)

        # 悬停右上角快捷编辑 + 删除小圆钮
        if is_hover and not self.is_internal_dragging:
            edit_r = QRectF(cx + self.CARD_WIDTH - 42, cy + 5, 17, 17)
            ep = QPainterPath()
            ep.addEllipse(edit_r)
            is_eh = (self.hovered_edit_btn_index == idx)
            painter.fillPath(ep, QBrush(QColor(182, 134, 58, 235 if is_eh else 180)))
            painter.setFont(_text_ui_font(7, QFont.DemiBold))
            painter.setPen(QColor(255, 255, 255))
            painter.drawText(edit_r, Qt.AlignCenter, "✎")

            del_r = QRectF(cx + self.CARD_WIDTH - 22, cy + 5, 17, 17)
            dp = QPainterPath()
            dp.addEllipse(del_r)
            is_dh = (self.hovered_delete_btn_index == idx)
            painter.fillPath(dp, QBrush(QColor(239, 68, 68, 240 if is_dh else 185)))
            painter.drawText(del_r, Qt.AlignCenter, "✕")

    def _paint_scrollbar(self, painter, right):
        _, total_rows, visible_rows, _tw, target_h = self._get_grid_metrics()
        if total_rows <= visible_rows:
            return
        chrome_v = self._cards_top + self.SHADOW_PAD + 12
        content_h = float(chrome_v + total_rows * self.CARD_HEIGHT + max(0, total_rows - 1) * self.CARD_SPACING)
        track_top = float(self._cards_top)
        track_h = max(24.0, float(target_h - chrome_v))
        thumb_h = max(24.0, track_h * (float(target_h) / max(content_h, float(target_h))))
        scroll_span = max(1.0, content_h - float(target_h))
        ratio = max(0.0, min(1.0, -self.scroll_y / scroll_span))
        thumb_y = track_top + (track_h - thumb_h) * ratio
        tp = QPainterPath()
        tp.addRoundedRect(QRectF(right - 7.5, thumb_y, 3.5, thumb_h), 1.75, 1.75)
        painter.fillPath(tp, QBrush(QColor(71, 85, 105, 130)))

    def paintEvent(self, event):
        if not self.drawer_enabled:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        painter.setRenderHint(QPainter.TextAntialiasing, True)

        w, h = float(self.width()), float(self.height())
        if self._drawer_width <= self.HANDLE_WIDTH + 6:
            self._paint_collapsed_handle(painter, w, h)
            return

        pad = float(self.SHADOW_PAD)
        left, top, right, bottom, radius = pad, pad, w, h - pad, 18.0
        self._paint_drawer_glass(painter, left, top, right, bottom, radius)
        self._paint_header(painter)

        if not self.items and self._external_insert_slot is None:
            empty_r = QRectF(self.PADDING_LEFT, self._cards_top, w - self.PADDING_LEFT - self.PADDING_RIGHT, self.CARD_HEIGHT + 12)
            ep = QPainterPath()
            ep.addRoundedRect(empty_r, 11, 11)
            painter.fillPath(ep, QBrush(QColor(255, 255, 255, 118)))
            painter.setPen(QPen(QColor(100, 116, 139, 95), 1.2, Qt.DashLine))
            painter.drawPath(ep)
            painter.setFont(_text_ui_font(8))
            painter.setPen(QColor(71, 85, 105))
            painter.drawText(
                empty_r, Qt.AlignCenter,
                "拖入文字 / 悬停 Ctrl+V 粘贴\n或点击右上角「＋新建」",
            )
            return

        # 裁剪卡片区（避免滚出顶栏）
        vp_rect = QRectF(left + 2.0, float(self._cards_top) - 2.0, max(1.0, right - left - 4.0), max(1.0, bottom - float(self._cards_top) - 2.0))
        painter.save()
        painter.setClipRect(vp_rect)

        if self._external_insert_slot is not None:
            sx, sy = self._slot_pos(self._external_insert_slot)
            sp = QPainterPath()
            sp.addRoundedRect(QRectF(sx, sy, self.CARD_WIDTH, self.CARD_HEIGHT), 11, 11)
            painter.fillPath(sp, QBrush(QColor(250, 242, 224, 175)))
            painter.setPen(QPen(QColor(182, 134, 58, 220), 1.8, Qt.DashLine))
            painter.drawPath(sp)

        draw_indices = [
            i for i in range(len(self.items))
            if not (self.is_internal_dragging and self.dragging_internal_index == i)
        ]
        if self.is_internal_dragging and self.dragging_internal_index is not None and 0 <= self.dragging_internal_index < len(self.items):
            draw_indices.append(self.dragging_internal_index)

        for i in draw_indices:
            self._paint_single_card(painter, i, self.items[i])

        painter.restore()
        self._paint_scrollbar(painter, right)
