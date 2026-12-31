# -*- coding: utf-8 -*-
"""
frosted_ui.py - 截图工具栏 & 托盘菜单 macOS 风格亮色冰晶毛玻璃组件
提供：
- FrostedBarWidget：用于截图工具栏 (SnipasteToolbar、ToolOptionsBar、CropToolbar)
- FrostedTrayMenu：用于系统托盘右键菜单的实时屏幕采样冰晶毛玻璃菜单
"""

import logging
import math
import numpy as np
import cv2
from PyQt5.QtWidgets import QWidget, QMenu, QApplication
from PyQt5.QtCore import Qt, QRect, QRectF, QPoint, QPointF
from PyQt5.QtGui import (
    QPainter, QColor, QPen, QBrush, QPixmap, QImage, QPainterPath,
    QLinearGradient, QIcon
)


def create_frosted_pixmap(source_pixmap_or_image=None, width=100, height=100, screen_x=0, screen_y=0, tint_ratio=0.38):
    """
    基于源 Pixmap 或屏幕实时采样，生成与 Pin Drawer 视觉标准一致的 macOS 亮色冰晶毛玻璃 QPixmap。
    采用 4 倍降采样 + 双道大核高斯模糊 + 双三次升采样 + 亮色冰晶基底 (RGB: 236, 241, 249) 光学混色。
    默认保留 62% 真实背景色彩透射 + 38% 冰晶磨砂柔光；暗色背景自动适度提亮磨砂层以确保文字清晰可读。
    """
    try:
        w = max(16, int(width))
        h = max(16, int(height))

        grabbed = None
        dpr = 1.0
        if source_pixmap_or_image is not None and not source_pixmap_or_image.isNull():
            if isinstance(source_pixmap_or_image, QPixmap):
                dpr = float(source_pixmap_or_image.devicePixelRatio() or 1.0)
                qimg = source_pixmap_or_image.toImage().convertToFormat(QImage.Format_RGB888)
            else:
                dpr = float(source_pixmap_or_image.devicePixelRatio() or 1.0)
                qimg = source_pixmap_or_image.convertToFormat(QImage.Format_RGB888)
        else:
            screen = QApplication.screenAt(QPoint(screen_x, screen_y)) or QApplication.primaryScreen()
            if not screen:
                return None
            s_geo = screen.geometry()
            rel_x = int(screen_x - s_geo.x())
            rel_y = int(screen_y - s_geo.y())
            grabbed = screen.grabWindow(0, rel_x, rel_y, w, h)
            if grabbed.isNull():
                return None
            dpr = float(grabbed.devicePixelRatio() or 1.0)
            qimg = grabbed.toImage().convertToFormat(QImage.Format_RGB888)

        img_w, img_h = qimg.width(), qimg.height()
        if img_w < 8 or img_h < 8:
            return None

        ptr = qimg.bits()
        ptr.setsize(qimg.byteCount())
        arr = np.frombuffer(ptr, np.uint8).reshape((img_h, qimg.bytesPerLine()))[:, :img_w * 3].reshape((img_h, img_w, 3)).copy()

        mean_val = float(arr.mean())
        # 若在特殊受限会话下截屏为全黑，降级为高明度净白磨砂底避免发灰发闷
        if mean_val < 0.8:
            arr[:, :, 0] = 244
            arr[:, :, 1] = 246
            arr[:, :, 2] = 250
            eff_tint = float(tint_ratio)
        elif mean_val < 70.0:
            # 暗色/纯黑背景适当提升柔白基底比例，保证图标和禁用态始终清晰通透
            eff_tint = max(float(tint_ratio), 0.36)
        else:
            eff_tint = float(tint_ratio)

        # 4 倍降采样 (大尺寸性能优化)
        sw = max(8, img_w // 4)
        sh = max(8, img_h // 4)
        small = cv2.resize(arr, (sw, sh), interpolation=cv2.INTER_AREA)

        # 双道大核高斯模糊
        blurred = cv2.GaussianBlur(small, (25, 25), 0)
        blurred = cv2.GaussianBlur(blurred, (15, 15), 0)

        # 双三次插值升采样还原
        up = cv2.resize(blurred, (img_w, img_h), interpolation=cv2.INTER_CUBIC)

        # 与净白通透磨砂基底 (RGB: 248, 250, 252) 光学混色
        frost_tint = np.empty_like(up, dtype=np.uint8)
        frost_tint[:, :, 0] = 248
        frost_tint[:, :, 1] = 250
        frost_tint[:, :, 2] = 252
        blended = cv2.addWeighted(up, 1.0 - eff_tint, frost_tint, eff_tint, 0)

        out_img = QImage(blended.data, img_w, img_h, img_w * 3, QImage.Format_RGB888).copy()
        out_pm = QPixmap.fromImage(out_img)
        if dpr != 1.0:
            out_pm.setDevicePixelRatio(dpr)
        return out_pm
    except Exception:
        return None


def draw_frosted_frame(painter, total_rect, radius=12.0, bg_pixmap=None, shadow_pad=12.0, is_active=True, bg_offset=None):
    """
    绘制高通透浅色毛玻璃悬浮胶囊/浮层：
    - 柔和扩散外阴影（等效 0 8px 24px rgba(0, 0, 0, 0.16)，全部落于 shadow_pad 透明留白内无直角边）
    - 高斯模糊背景折射 + rgba(255, 255, 255, 0.80~0.84) 提亮层（纯黑背景下仍清晰通透不发灰）
    - 1px 半透明白色内高光 rgba(255, 255, 255, 0.55) + 极细外轮廓 rgba(0, 0, 0, 0.08)
    """
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setRenderHint(QPainter.SmoothPixmapTransform, True)

    w = float(total_rect.width())
    h = float(total_rect.height())
    pad = float(shadow_pad)

    inner_x = pad
    inner_y = pad
    inner_w = max(4.0, w - 2 * pad)
    inner_h = max(4.0, h - 2 * pad)
    inner_rect = QRectF(inner_x, inner_y, inner_w, inner_h)

    # 1. 柔和扩散外阴影（模拟 0 8px 24px rgba(0, 0, 0, 0.16)，自然浮起）
    if pad >= 4.0:
        shadow_layers = (
            (pad * 0.92, 3.8, 4),
            (pad * 0.72, 3.0, 6),
            (pad * 0.52, 2.2, 8),
            (pad * 0.34, 1.5, 11),
            (pad * 0.18, 0.9, 13),
        )
        for spread, dy, alpha in shadow_layers:
            sp = QPainterPath()
            sr = inner_rect.adjusted(-spread * 0.75, -spread * 0.35 + dy, spread * 0.75, spread * 0.85 + dy)
            sp.addRoundedRect(sr, radius + spread * 0.45, radius + spread * 0.45)
            painter.fillPath(sp, QBrush(QColor(0, 0, 0, alpha)))

    # 2. 玻璃主体圆角路径
    body_path = QPainterPath()
    body_path.addRoundedRect(inner_rect, radius, radius)

    painter.save()
    painter.setClipPath(body_path)

    # 绘制高斯模糊采样背景
    if bg_pixmap and not bg_pixmap.isNull():
        if bg_offset is not None:
            painter.drawPixmap(int(bg_offset.x()), int(bg_offset.y()), bg_pixmap)
        else:
            painter.drawPixmap(int(inner_x), int(inner_y), int(inner_w), int(inner_h), bg_pixmap)
    else:
        painter.fillPath(body_path, QBrush(QColor(255, 255, 255, 224)))

    # 叠加高明度半透明白色提亮层 rgba(255, 255, 255, 0.80 ~ 0.84)
    glass_sheen = QLinearGradient(0, inner_y, 0, inner_y + inner_h)
    glass_sheen.setColorAt(0.0, QColor(255, 255, 255, 214))   # 0.84
    glass_sheen.setColorAt(0.5, QColor(255, 255, 255, 204))   # 0.80
    glass_sheen.setColorAt(1.0, QColor(250, 251, 253, 212))   # 0.83
    painter.fillRect(inner_rect, QBrush(glass_sheen))

    painter.restore()

    # 3. 1px 半透明白色内高光描边 rgba(255, 255, 255, 0.55) + 极细外轮廓 rgba(0, 0, 0, 0.08)
    inner_stroke_r = inner_rect.adjusted(1.0, 1.0, -1.0, -1.0)
    inner_stroke_p = QPainterPath()
    inner_stroke_p.addRoundedRect(inner_stroke_r, max(1.0, radius - 1.0), max(1.0, radius - 1.0))
    painter.setPen(QPen(QColor(255, 255, 255, 140), 1.0))
    painter.drawPath(inner_stroke_p)

    painter.setPen(QPen(QColor(0, 0, 0, 20 if is_active else 14), 1.0))
    painter.drawPath(body_path)

    painter.restore()


class FrostedBarWidget(QWidget):
    """
    浮动磨砂工具栏/菜单栏基类 (用于 SnipasteToolbar、ToolOptionsBar、CropToolbar)
    - 预留 SHADOW_PAD = 12 像素透明边缘，绘制柔和扩散外阴影，无生硬直角黑边
    - 动态自适应屏幕/选区背景坐标，拖动或位置变更时实时更新背景切片，物理透镜效果丝滑流动
    """
    SHADOW_PAD = 12
    CORNER_RADIUS = 11.0

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setMouseTracking(True)
        self._frosted_bg = None

    def update_frosted_bg(self):
        try:
            pad = self.SHADOW_PAD
            w = max(16, self.width() - 2 * pad)
            h = max(16, self.height() - 2 * pad)
            parent = self.parent()

            # 1. 优先使用 ScreenshotTool 的预模糊全屏画面 (零截屏开销，极速秒切片)
            if parent is not None and hasattr(parent, 'blurred_screen') and parent.blurred_screen and not parent.blurred_screen.isNull():
                slice_rect = QRect(self.x() + pad, self.y() + pad, w, h)
                pm_rect = parent.blurred_screen.rect()
                intersected = slice_rect.intersected(pm_rect)
                if not intersected.isNull() and intersected.width() > 10 and intersected.height() > 10:
                    self._frosted_bg = parent.blurred_screen.copy(intersected)
                    self.update()
                    return

            # 2. 次选 ScreenshotTool 的原始全屏截屏 (进行局部实时高斯模糊)
            if parent is not None and hasattr(parent, 'original_screen') and parent.original_screen and not parent.original_screen.isNull():
                slice_rect = QRect(self.x() + pad, self.y() + pad, w, h)
                pm_rect = parent.original_screen.rect()
                intersected = slice_rect.intersected(pm_rect)
                if not intersected.isNull() and intersected.width() > 10 and intersected.height() > 10:
                    slice_pm = parent.original_screen.copy(intersected)
                    self._frosted_bg = create_frosted_pixmap(source_pixmap_or_image=slice_pm, width=w, height=h)
                    self.update()
                    return

            # 3. 独立悬浮模式：按全局屏幕坐标实时采样高斯模糊
            gpos = self.mapToGlobal(QPoint(pad, pad))
            self._frosted_bg = create_frosted_pixmap(
                width=w,
                height=h,
                screen_x=gpos.x(),
                screen_y=gpos.y()
            )
            self.update()
        except Exception as e:
            logging.debug("FrostedBarWidget 刷新毛玻璃背景失败: %s", e)

    def moveEvent(self, event):
        super().moveEvent(event)
        self.update_frosted_bg()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.update_frosted_bg()

    def showEvent(self, event):
        super().showEvent(event)
        self.update_frosted_bg()

    def paintEvent(self, event):
        painter = QPainter(self)
        parent = self.parent()
        bg_pm = None
        bg_offset = None

        # 优先使用父级全屏预模糊图 (数学级精准物理对齐，极速秒刷，动态移动绝不卡顿)
        if parent is not None and hasattr(parent, 'blurred_screen') and parent.blurred_screen and not parent.blurred_screen.isNull():
            bg_pm = parent.blurred_screen
            bg_offset = QPoint(-self.x(), -self.y())
        elif self._frosted_bg and not self._frosted_bg.isNull():
            bg_pm = self._frosted_bg
            bg_offset = None

        draw_frosted_frame(
            painter=painter,
            total_rect=self.rect(),
            radius=self.CORNER_RADIUS,
            bg_pixmap=bg_pm,
            shadow_pad=self.SHADOW_PAD,
            is_active=True,
            bg_offset=bg_offset
        )


class FrostedTrayMenu(QMenu):
    """
    右下角系统托盘右键菜单专属高通透浅色毛玻璃菜单：
    - 在 setVisible(True) 窗口映射显示之前瞬间采样目标桌面坐标像素，无自摄、无 Win11 直角黑框
    - 预留 SHADOW_PAD = 12 透明边距绘制柔和扩散外阴影，与悬浮工具栏和抽屉保持一致的玻璃质感
    """
    SHADOW_PAD = 12
    CORNER_RADIUS = 12.0

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(self.windowFlags() | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self._frosted_bg = None
        self.setStyleSheet("""
            QMenu {
                background: transparent;
                border: none;
                padding: 17px 17px;
                font-family: "Segoe UI Variable Text", "Segoe UI", "Microsoft YaHei UI", "Microsoft YaHei", sans-serif;
                font-size: 12.5px;
            }
            QMenu::item {
                background: transparent;
                padding: 6px 24px 6px 10px;
                border-radius: 7px;
                color: #1F2937;
                margin: 1px 0px;
            }
            QMenu::icon {
                padding-left: 8px;
                padding-right: 4px;
            }
            QMenu::item:selected {
                background: rgba(0, 0, 0, 0.06);
                color: #111827;
                font-weight: 500;
            }
            QMenu::item:disabled {
                color: rgba(31, 41, 55, 0.34);
            }
            QMenu::separator {
                height: 1px;
                background: rgba(0, 0, 0, 0.10);
                margin: 5px 10px;
            }
        """)

    def _capture_bg_at_current_geo(self):
        try:
            pad = self.SHADOW_PAD
            geo = self.geometry()
            w = max(16, geo.width() - 2 * pad)
            h = max(16, geo.height() - 2 * pad)
            gx = geo.x() + pad
            gy = geo.y() + pad
            pm = create_frosted_pixmap(width=w, height=h, screen_x=gx, screen_y=gy, tint_ratio=0.40)
            if pm and not pm.isNull():
                self._frosted_bg = pm
        except Exception as e:
            logging.debug("FrostedTrayMenu 捕获背景失败: %s", e)

    def setVisible(self, visible):
        if visible and not self.isVisible():
            # Qt 在调用 setVisible(True) 前已计算好精确不超屏坐标 geo，且此时窗口尚未显示
            self._capture_bg_at_current_geo()
        super().setVisible(visible)

    def hideEvent(self, event):
        super().hideEvent(event)
        self._frosted_bg = None

    def paintEvent(self, event):
        painter = QPainter(self)
        draw_frosted_frame(
            painter=painter,
            total_rect=self.rect(),
            radius=self.CORNER_RADIUS,
            bg_pixmap=self._frosted_bg,
            shadow_pad=self.SHADOW_PAD,
            is_active=True,
            bg_offset=None
        )
        painter.end()
        super().paintEvent(event)


# ==========================================
# 统一极简矢量菜单图标库 (Lucide / Fluent 2 风格，24x24 坐标系 @ 2x HiDPI)
# ==========================================
_MENU_ICON_CACHE = {}

MODERN_MENU_QSS = """
    QMenu {
        background: transparent;
        border: none;
        padding: 13px;
        font-family: "Segoe UI Variable Text", "Segoe UI", "Microsoft YaHei UI", sans-serif;
        font-size: 12.5px;
        color: #18181B;
    }
    QMenu::item {
        background: transparent;
        padding: 6px 18px 6px 10px;
        border-radius: 6px;
        margin: 1px 0px;
    }
    QMenu::icon {
        padding-left: 6px;
        padding-right: 4px;
    }
    QMenu::item:selected {
        background-color: #F4F4F5;
        color: #09090B;
    }
    QMenu::item:disabled {
        color: #A1A1AA;
    }
    QMenu::separator {
        height: 1px;
        background: #ECECEF;
        margin: 4px 8px;
    }
"""


class RoundedMenu(QMenu):
    """真正圆角无直角外框、带柔和阴影的现代白底菜单（解决 Windows 原生 QMenu 圆角外露直角底边问题）。"""
    SHADOW_PAD = 8
    CORNER_RADIUS = 10.0

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setWindowFlags(self.windowFlags() | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setStyleSheet(MODERN_MENU_QSS)

    def addMenu(self, *args):
        if len(args) == 1 and isinstance(args[0], QMenu):
            return super().addMenu(args[0])
        sub = RoundedMenu(self)
        if len(args) == 1:
            sub.setTitle(args[0])
        elif len(args) >= 2:
            sub.setIcon(args[0])
            sub.setTitle(args[1])
        super().addMenu(sub)
        return sub

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        pad = float(self.SHADOW_PAD)
        r = QRectF(self.rect()).adjusted(pad, pad, -pad, -pad)
        if r.width() > 4 and r.height() > 4:
            for offset, alpha in ((4.0, 7), (2.2, 13), (1.0, 20)):
                sr = r.adjusted(-offset * 0.6, -offset * 0.25 + 1.0, offset * 0.6, offset * 0.85 + 1.0)
                sp = QPainterPath()
                sp.addRoundedRect(sr, self.CORNER_RADIUS + offset * 0.4, self.CORNER_RADIUS + offset * 0.4)
                p.fillPath(sp, QBrush(QColor(15, 23, 42, alpha)))
            body = QPainterPath()
            body.addRoundedRect(r, self.CORNER_RADIUS, self.CORNER_RADIUS)
            p.fillPath(body, QBrush(QColor("#FFFFFF")))
            p.setPen(QPen(QColor("#E4E4E7"), 1.0))
            p.drawPath(body)
        p.end()
        super().paintEvent(event)


def create_menu_icon(name: str, color: str = None, size: int = 16) -> QIcon:
    """绘制与语义一一对应的 16x16 高清矢量线框菜单图标（带 2x HiDPI 抗锯齿与缓存）。"""
    if color is None:
        if name in ("border_on", "autostart_on", "loop_on", "pin_active", "text_select_on", "check"):
            color = "#4185F1"
        elif name in ("close_all", "trash", "close"):
            color = "#52525B"
        else:
            color = "#3F3F46"

    cache_key = (name, color, int(size))
    cached = _MENU_ICON_CACHE.get(cache_key)
    if cached is not None:
        return cached

    dpr = 2.0
    px = max(16, int(round(size * dpr)))
    pm = QPixmap(px, px)
    pm.fill(Qt.transparent)
    pm.setDevicePixelRatio(dpr)

    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setRenderHint(QPainter.SmoothPixmapTransform, True)
    scale = float(size) / 24.0
    p.scale(scale, scale)

    col = QColor(color)
    pen = QPen(col, 1.75, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)

    if name == "drawer":
        # 抽屉托盘 + 向下落入箭头
        p.drawRoundedRect(QRectF(3.5, 11.5, 17.0, 9.0), 2.5, 2.5)
        p.drawLine(QPointF(9.0, 15.8), QPointF(15.0, 15.8))
        p.drawLine(QPointF(12.0, 3.0), QPointF(12.0, 9.2))
        arr = QPainterPath()
        arr.moveTo(8.8, 6.4)
        arr.lineTo(12.0, 9.5)
        arr.lineTo(15.2, 6.4)
        p.drawPath(arr)

    elif name == "drawer_all":
        # 双层堆叠托盘（全部存入抽屉）
        p.drawRoundedRect(QRectF(3.5, 12.5, 17.0, 8.0), 2.2, 2.2)
        p.drawLine(QPointF(9.2, 16.5), QPointF(14.8, 16.5))
        top_tray = QPainterPath()
        top_tray.moveTo(5.8, 12.5)
        top_tray.lineTo(5.8, 9.6)
        top_tray.quadTo(5.8, 8.0, 7.4, 8.0)
        top_tray.lineTo(16.6, 8.0)
        top_tray.quadTo(18.2, 8.0, 18.2, 9.6)
        top_tray.lineTo(18.2, 12.5)
        p.drawPath(top_tray)
        p.drawLine(QPointF(12.0, 2.6), QPointF(12.0, 6.4))
        arr = QPainterPath()
        arr.moveTo(9.6, 4.4)
        arr.lineTo(12.0, 6.6)
        arr.lineTo(14.4, 4.4)
        p.drawPath(arr)

    elif name in ("text_select", "text_select_on"):
        # 工字文本光标 + 选中高亮底条
        p.save()
        p.setPen(Qt.NoPen)
        hl = QColor(0, 95, 184, 55) if name == "text_select_on" else QColor(63, 63, 70, 32)
        p.setBrush(hl)
        p.drawRoundedRect(QRectF(11.0, 6.2, 10.2, 5.2), 1.6, 1.6)
        p.restore()
        p.drawLine(QPointF(4.8, 4.6), QPointF(9.2, 4.6))
        p.drawLine(QPointF(7.0, 4.6), QPointF(7.0, 19.4))
        p.drawLine(QPointF(4.8, 19.4), QPointF(9.2, 19.4))
        p.drawLine(QPointF(12.5, 8.8), QPointF(19.8, 8.8))
        p.drawLine(QPointF(12.5, 13.8), QPointF(19.8, 13.8))
        p.drawLine(QPointF(12.5, 18.2), QPointF(17.2, 18.2))

    elif name == "copy_text":
        # 双页文档 + 文字横线（复制文字）
        back = QPainterPath()
        back.moveTo(8.5, 7.5)
        back.lineTo(8.5, 5.2)
        back.quadTo(8.5, 3.5, 10.2, 3.5)
        back.lineTo(18.8, 3.5)
        back.quadTo(20.5, 3.5, 20.5, 5.2)
        back.lineTo(20.5, 14.8)
        back.quadTo(20.5, 16.5, 18.8, 16.5)
        back.lineTo(16.5, 16.5)
        p.drawPath(back)
        p.drawRoundedRect(QRectF(3.5, 7.5, 13.0, 13.0), 2.2, 2.2)
        p.drawLine(QPointF(6.5, 11.5), QPointF(13.5, 11.5))
        p.drawLine(QPointF(6.5, 14.5), QPointF(13.5, 14.5))
        p.drawLine(QPointF(6.5, 17.3), QPointF(11.0, 17.3))

    elif name == "ocr":
        # 四角扫描框 + 中央字母 A（文字识别）
        for pts in (
            [(3.8, 8.2), (3.8, 5.5), (5.5, 3.8), (8.2, 3.8)],
            [(15.8, 3.8), (18.5, 3.8), (20.2, 5.5), (20.2, 8.2)],
            [(3.8, 15.8), (3.8, 18.5), (5.5, 20.2), (8.2, 20.2)],
            [(15.8, 20.2), (18.5, 20.2), (20.2, 18.5), (20.2, 15.8)],
        ):
            cp = QPainterPath()
            cp.moveTo(*pts[0])
            cp.lineTo(*pts[1])
            cp.quadTo(pts[1][0] if pts[0][0] == pts[1][0] else pts[2][0],
                      pts[2][1] if pts[0][0] == pts[1][0] else pts[1][1],
                      *pts[2])
            cp.lineTo(*pts[3])
            p.drawPath(cp)
        ap = QPainterPath()
        ap.moveTo(8.2, 16.4)
        ap.lineTo(12.0, 7.6)
        ap.lineTo(15.8, 16.4)
        p.drawPath(ap)
        p.drawLine(QPointF(9.5, 13.6), QPointF(14.5, 13.6))

    elif name == "qr_scan":
        # 经典三定位块二维码图标
        p.drawRoundedRect(QRectF(3.5, 3.5, 6.5, 6.5), 1.3, 1.3)
        p.drawRoundedRect(QRectF(14.0, 3.5, 6.5, 6.5), 1.3, 1.3)
        p.drawRoundedRect(QRectF(3.5, 14.0, 6.5, 6.5), 1.3, 1.3)
        p.setBrush(QBrush(col))
        p.setPen(Qt.NoPen)
        p.drawRect(QRectF(5.8, 5.8, 2.0, 2.0))
        p.drawRect(QRectF(16.3, 5.8, 2.0, 2.0))
        p.drawRect(QRectF(5.8, 16.3, 2.0, 2.0))
        p.drawRect(QRectF(13.6, 13.6, 2.4, 2.4))
        p.drawRect(QRectF(17.8, 13.6, 2.4, 2.4))
        p.drawRect(QRectF(13.6, 17.8, 2.4, 2.4))
        p.drawRect(QRectF(17.8, 17.8, 2.4, 2.4))

    elif name == "share_phone":
        # 手机轮廓 + 向外传输箭头（扫码传图/传视频）
        p.drawRoundedRect(QRectF(5.5, 3.2, 11.2, 17.6), 2.4, 2.4)
        p.drawLine(QPointF(9.6, 17.8), QPointF(12.6, 17.8))
        p.drawLine(QPointF(13.5, 11.2), QPointF(20.6, 11.2))
        arr = QPainterPath()
        arr.moveTo(17.8, 8.2)
        arr.lineTo(20.8, 11.2)
        arr.lineTo(17.8, 14.2)
        p.drawPath(arr)

    elif name == "edit":
        # 精致斜笔书写图标（编辑标注）
        pen_path = QPainterPath()
        pen_path.moveTo(15.2, 4.4)
        pen_path.lineTo(19.6, 8.8)
        pen_path.lineTo(9.4, 19.0)
        pen_path.lineTo(4.2, 19.8)
        pen_path.lineTo(5.0, 14.6)
        pen_path.closeSubpath()
        p.drawPath(pen_path)
        p.drawLine(QPointF(12.8, 6.8), QPointF(17.2, 11.2))

    elif name == "copy_file":
        # 折角文件页（复制为文件）
        fp = QPainterPath()
        fp.moveTo(6.0, 3.5)
        fp.lineTo(14.0, 3.5)
        fp.lineTo(19.0, 8.5)
        fp.lineTo(19.0, 19.0)
        fp.quadTo(19.0, 20.5, 17.5, 20.5)
        fp.lineTo(6.5, 20.5)
        fp.quadTo(5.0, 20.5, 5.0, 19.0)
        fp.lineTo(5.0, 5.0)
        fp.quadTo(5.0, 3.5, 6.5, 3.5)
        p.drawPath(fp)
        p.drawLine(QPointF(13.8, 3.8), QPointF(13.8, 8.6))
        p.drawLine(QPointF(13.8, 8.6), QPointF(18.6, 8.6))
        p.drawLine(QPointF(8.2, 13.2), QPointF(15.8, 13.2))
        p.drawLine(QPointF(8.2, 16.4), QPointF(13.4, 16.4))

    elif name == "copy_image":
        # 风景图框（复制原图/当前帧/剪贴板贴图）
        p.drawRoundedRect(QRectF(3.5, 4.5, 17.0, 15.0), 2.5, 2.5)
        p.setBrush(QBrush(col))
        p.setPen(Qt.NoPen)
        p.drawEllipse(QRectF(7.2, 7.6, 2.6, 2.6))
        p.setBrush(Qt.NoBrush)
        p.setPen(pen)
        mt = QPainterPath()
        mt.moveTo(4.2, 16.8)
        mt.lineTo(9.4, 12.0)
        mt.lineTo(13.2, 15.4)
        mt.lineTo(15.8, 13.0)
        mt.lineTo(19.8, 16.8)
        p.drawPath(mt)

    elif name == "save":
        # 极简磁盘保存图标
        body = QPainterPath()
        body.moveTo(5.2, 3.8)
        body.lineTo(16.2, 3.8)
        body.lineTo(20.2, 7.8)
        body.lineTo(20.2, 18.8)
        body.quadTo(20.2, 20.2, 18.8, 20.2)
        body.lineTo(5.2, 20.2)
        body.quadTo(3.8, 20.2, 3.8, 18.8)
        body.lineTo(3.8, 5.2)
        body.quadTo(3.8, 3.8, 5.2, 3.8)
        p.drawPath(body)
        p.drawRoundedRect(QRectF(7.5, 3.8, 7.0, 4.8), 0.8, 0.8)
        p.drawRoundedRect(QRectF(6.8, 13.2, 10.4, 7.0), 1.4, 1.4)

    elif name == "reset":
        # 逆时针环形复位箭头（复位 1:1）
        arc = QPainterPath()
        arc.arcMoveTo(QRectF(4.4, 4.4, 15.2, 15.2), 145)
        arc.arcTo(QRectF(4.4, 4.4, 15.2, 15.2), 145, -285)
        p.drawPath(arc)
        head = QPainterPath()
        head.moveTo(4.0, 5.2)
        head.lineTo(4.8, 10.0)
        head.lineTo(9.5, 9.0)
        p.drawPath(head)

    elif name == "collapse":
        # 双角向内收折图标（折叠为紧凑标签）
        p.drawLine(QPointF(4.0, 12.0), QPointF(20.0, 12.0))
        top_c = QPainterPath()
        top_c.moveTo(8.5, 5.0)
        top_c.lineTo(12.0, 8.6)
        top_c.lineTo(15.5, 5.0)
        p.drawPath(top_c)
        bot_c = QPainterPath()
        bot_c.moveTo(8.5, 19.0)
        bot_c.lineTo(12.0, 15.4)
        bot_c.lineTo(15.5, 19.0)
        p.drawPath(bot_c)

    elif name == "expand":
        # 对角向外展开图标（展开贴图）
        p.drawLine(QPointF(14.5, 9.5), QPointF(19.5, 4.5))
        p.drawLine(QPointF(15.0, 4.5), QPointF(19.5, 4.5))
        p.drawLine(QPointF(19.5, 4.5), QPointF(19.5, 9.0))
        p.drawLine(QPointF(9.5, 14.5), QPointF(4.5, 19.5))
        p.drawLine(QPointF(4.5, 15.0), QPointF(4.5, 19.5))
        p.drawLine(QPointF(4.5, 19.5), QPointF(9.0, 19.5))

    elif name in ("border", "border_on"):
        # 方框边框图标（开启态为主题蓝双层框 + 勾选点）
        p.drawRoundedRect(QRectF(3.6, 3.6, 16.8, 16.8), 2.8, 2.8)
        if name == "border_on":
            chk = QPainterPath()
            chk.moveTo(8.0, 12.2)
            chk.lineTo(10.8, 15.0)
            chk.lineTo(16.2, 9.2)
            p.drawPath(chk)
        else:
            p.save()
            dpen = QPen(col, 1.35, Qt.DashLine, Qt.RoundCap)
            p.setPen(dpen)
            p.drawRoundedRect(QRectF(7.2, 7.2, 9.6, 9.6), 1.4, 1.4)
            p.restore()

    elif name == "click_through":
        # 鼠标指针穿透虚线平面图标（鼠标穿透）
        p.save()
        dpen = QPen(col, 1.5, Qt.DashLine, Qt.RoundCap)
        p.setPen(dpen)
        p.drawRoundedRect(QRectF(3.5, 3.5, 12.5, 12.5), 2.2, 2.2)
        p.restore()
        cur = QPainterPath()
        cur.moveTo(11.0, 10.2)
        cur.lineTo(13.8, 20.2)
        cur.lineTo(16.0, 16.4)
        cur.lineTo(20.2, 14.4)
        cur.closeSubpath()
        p.drawPath(cur)

    elif name == "close_all":
        # 叠层窗口 + 清除叉号（关闭全部贴图）
        back = QPainterPath()
        back.moveTo(8.0, 6.2)
        back.lineTo(8.0, 4.8)
        back.quadTo(8.0, 3.5, 9.3, 3.5)
        back.lineTo(19.2, 3.5)
        back.quadTo(20.5, 3.5, 20.5, 4.8)
        back.lineTo(20.5, 14.7)
        back.quadTo(20.5, 16.0, 19.2, 16.0)
        back.lineTo(17.8, 16.0)
        p.drawPath(back)
        p.drawRoundedRect(QRectF(3.5, 7.0, 13.5, 13.5), 2.4, 2.4)
        p.drawLine(QPointF(7.6, 11.1), QPointF(12.9, 16.4))
        p.drawLine(QPointF(12.9, 11.1), QPointF(7.6, 16.4))

    elif name == "trash":
        # 极简垃圾桶（删除/移出/清空）
        p.drawLine(QPointF(4.2, 6.5), QPointF(19.8, 6.5))
        p.drawLine(QPointF(9.2, 6.5), QPointF(9.2, 4.2))
        p.drawLine(QPointF(9.2, 4.2), QPointF(14.8, 4.2))
        p.drawLine(QPointF(14.8, 4.2), QPointF(14.8, 6.5))
        p.drawRoundedRect(QRectF(6.2, 6.5, 11.6, 13.5), 2.0, 2.0)
        p.drawLine(QPointF(10.0, 10.4), QPointF(10.0, 16.4))
        p.drawLine(QPointF(14.0, 10.4), QPointF(14.0, 16.4))

    elif name in ("pin", "pin_active"):
        # 精致大头针（桌面贴图/置顶）
        p.save()
        p.translate(12.0, 12.0)
        p.rotate(-42)
        p.translate(-12.0, -12.0)
        p.drawRoundedRect(QRectF(8.4, 4.2, 7.2, 3.0), 1.2, 1.2)
        p.drawRoundedRect(QRectF(10.0, 7.2, 4.0, 6.6), 0.9, 0.9)
        p.drawLine(QPointF(6.8, 13.8), QPointF(17.2, 13.8))
        p.drawLine(QPointF(12.0, 13.8), QPointF(12.0, 20.4))
        p.restore()

    elif name == "window_pin":
        # 窗口置顶（窗口框 + 向上置顶箭头）
        p.drawRoundedRect(QRectF(3.5, 4.5, 17.0, 15.0), 2.4, 2.4)
        p.drawLine(QPointF(3.5, 8.8), QPointF(20.5, 8.8))
        p.drawLine(QPointF(12.0, 17.0), QPointF(12.0, 11.2))
        arr = QPainterPath()
        arr.moveTo(9.2, 13.8)
        arr.lineTo(12.0, 11.0)
        arr.lineTo(14.8, 13.8)
        p.drawPath(arr)

    elif name == "snip":
        # 截图裁切框
        p.drawLine(QPointF(4.2, 7.6), QPointF(16.4, 7.6))
        p.drawLine(QPointF(16.4, 7.6), QPointF(16.4, 19.8))
        p.drawLine(QPointF(7.6, 4.2), QPointF(7.6, 16.4))
        p.drawLine(QPointF(7.6, 16.4), QPointF(19.8, 16.4))

    elif name == "record":
        # 摄像机（屏幕录制）
        p.drawRoundedRect(QRectF(3.5, 6.2, 11.2, 11.6), 2.4, 2.4)
        lens = QPainterPath()
        lens.moveTo(14.7, 9.6)
        lens.lineTo(20.4, 6.8)
        lens.lineTo(20.4, 17.2)
        lens.lineTo(14.7, 14.4)
        lens.closeSubpath()
        p.drawPath(lens)

    elif name == "scroll":
        # 滚动长截屏
        p.drawRoundedRect(QRectF(4.8, 3.6, 14.4, 16.8), 2.4, 2.4)
        p.drawLine(QPointF(12.0, 7.2), QPointF(12.0, 16.0))
        arr = QPainterPath()
        arr.moveTo(8.8, 13.0)
        arr.lineTo(12.0, 16.4)
        arr.lineTo(15.2, 13.0)
        p.drawPath(arr)

    elif name == "history":
        # 历史时钟
        p.drawEllipse(QRectF(4.0, 4.0, 16.0, 16.0))
        p.drawLine(QPointF(12.0, 7.4), QPointF(12.0, 12.2))
        p.drawLine(QPointF(12.0, 12.2), QPointF(15.6, 14.0))

    elif name == "settings":
        # 精致齿轮（系统设置）
        p.drawEllipse(QRectF(8.6, 8.6, 6.8, 6.8))
        for deg in range(0, 360, 45):
            rad = math.radians(deg)
            x1 = 12.0 + math.cos(rad) * 6.8
            y1 = 12.0 + math.sin(rad) * 6.8
            x2 = 12.0 + math.cos(rad) * 9.0
            y2 = 12.0 + math.sin(rad) * 9.0
            p.drawLine(QPointF(x1, y1), QPointF(x2, y2))

    elif name == "update":
        # 双弧刷新（检查更新）
        a1 = QPainterPath()
        a1.arcMoveTo(QRectF(4.5, 4.5, 15.0, 15.0), 155)
        a1.arcTo(QRectF(4.5, 4.5, 15.0, 15.0), 155, -130)
        p.drawPath(a1)
        p.drawLine(QPointF(16.6, 7.6), QPointF(19.2, 9.2))
        p.drawLine(QPointF(19.2, 9.2), QPointF(19.8, 6.2))
        a2 = QPainterPath()
        a2.arcMoveTo(QRectF(4.5, 4.5, 15.0, 15.0), -25)
        a2.arcTo(QRectF(4.5, 4.5, 15.0, 15.0), -25, -130)
        p.drawPath(a2)
        p.drawLine(QPointF(7.4, 16.4), QPointF(4.8, 14.8))
        p.drawLine(QPointF(4.8, 14.8), QPointF(4.2, 17.8))

    elif name in ("autostart", "autostart_on"):
        # 电源/开机自启图标
        arc = QPainterPath()
        arc.arcMoveTo(QRectF(4.8, 5.2, 14.4, 14.4), 52)
        arc.arcTo(QRectF(4.8, 5.2, 14.4, 14.4), 52, -284)
        p.drawPath(arc)
        p.drawLine(QPointF(12.0, 3.6), QPointF(12.0, 11.2))

    elif name == "eye_on":
        # 显示眼睛
        ep = QPainterPath()
        ep.moveTo(3.2, 12.0)
        ep.quadTo(12.0, 4.6, 20.8, 12.0)
        ep.quadTo(12.0, 19.4, 3.2, 12.0)
        p.drawPath(ep)
        p.drawEllipse(QRectF(9.4, 9.4, 5.2, 5.2))

    elif name == "eye_off":
        # 隐藏斜杠眼睛
        ep = QPainterPath()
        ep.moveTo(3.6, 12.0)
        ep.quadTo(12.0, 5.4, 20.4, 12.0)
        ep.quadTo(12.0, 18.6, 3.6, 12.0)
        p.drawPath(ep)
        p.drawLine(QPointF(4.6, 19.4), QPointF(19.4, 4.6))

    elif name == "text_drawer":
        # 文本卡片
        p.drawRoundedRect(QRectF(4.2, 3.8, 15.6, 16.4), 2.4, 2.4)
        p.drawLine(QPointF(7.6, 8.6), QPointF(16.4, 8.6))
        p.drawLine(QPointF(7.6, 12.2), QPointF(16.4, 12.2))
        p.drawLine(QPointF(7.6, 15.8), QPointF(13.2, 15.8))

    elif name == "play":
        tri = QPainterPath()
        tri.moveTo(7.5, 5.2)
        tri.lineTo(18.6, 12.0)
        tri.lineTo(7.5, 18.8)
        tri.closeSubpath()
        p.drawPath(tri)

    elif name == "pause":
        p.drawRoundedRect(QRectF(6.2, 5.2, 4.0, 13.6), 1.2, 1.2)
        p.drawRoundedRect(QRectF(13.8, 5.2, 4.0, 13.6), 1.2, 1.2)

    elif name in ("loop", "loop_on"):
        lp = QPainterPath()
        lp.moveTo(16.8, 6.8)
        lp.lineTo(7.4, 6.8)
        lp.quadTo(4.5, 6.8, 4.5, 9.7)
        lp.lineTo(4.5, 12.2)
        p.drawPath(lp)
        p.drawLine(QPointF(14.8, 4.4), QPointF(17.4, 6.8))
        p.drawLine(QPointF(14.8, 9.2), QPointF(17.4, 6.8))
        lp2 = QPainterPath()
        lp2.moveTo(7.2, 17.2)
        lp2.lineTo(16.6, 17.2)
        lp2.quadTo(19.5, 17.2, 19.5, 14.3)
        lp2.lineTo(19.5, 11.8)
        p.drawPath(lp2)
        p.drawLine(QPointF(9.2, 14.8), QPointF(6.6, 17.2))
        p.drawLine(QPointF(9.2, 19.6), QPointF(6.6, 17.2))

    elif name == "speed":
        arc = QPainterPath()
        arc.arcMoveTo(QRectF(3.8, 5.2, 16.4, 16.4), 195)
        arc.arcTo(QRectF(3.8, 5.2, 16.4, 16.4), 195, -210)
        p.drawPath(arc)
        p.drawLine(QPointF(12.0, 14.4), QPointF(16.6, 9.4))
        p.setBrush(QBrush(col))
        p.setPen(Qt.NoPen)
        p.drawEllipse(QRectF(10.6, 13.0, 2.8, 2.8))

    elif name == "translate":
        p.drawLine(QPointF(8.0, 3.6), QPointF(8.0, 5.8))
        p.drawLine(QPointF(3.6, 6.0), QPointF(12.4, 6.0))
        s1 = QPainterPath()
        s1.moveTo(10.6, 6.0)
        s1.quadTo(9.2, 11.0, 4.2, 13.6)
        p.drawPath(s1)
        s2 = QPainterPath()
        s2.moveTo(5.8, 8.0)
        s2.quadTo(8.0, 11.0, 11.8, 13.2)
        p.drawPath(s2)
        ap = QPainterPath()
        ap.moveTo(12.6, 20.2)
        ap.lineTo(16.4, 11.0)
        ap.lineTo(20.2, 20.2)
        p.drawPath(ap)
        p.drawLine(QPointF(14.0, 17.2), QPointF(18.8, 17.2))

    elif name == "table":
        p.drawRoundedRect(QRectF(3.8, 4.6, 16.4, 14.8), 2.2, 2.2)
        p.drawLine(QPointF(3.8, 9.6), QPointF(20.2, 9.6))
        p.drawLine(QPointF(3.8, 14.6), QPointF(20.2, 14.6))
        p.drawLine(QPointF(10.2, 4.6), QPointF(10.2, 19.4))

    elif name == "link":
        p.save()
        p.translate(12.0, 12.0)
        p.rotate(-45)
        p.translate(-12.0, -12.0)
        p.drawRoundedRect(QRectF(4.0, 9.0, 8.6, 6.0), 3.0, 3.0)
        p.drawRoundedRect(QRectF(11.4, 9.0, 8.6, 6.0), 3.0, 3.0)
        p.restore()

    elif name == "select_all":
        p.save()
        dpen = QPen(col, 1.5, Qt.DashLine, Qt.RoundCap)
        p.setPen(dpen)
        p.drawRoundedRect(QRectF(3.6, 3.6, 16.8, 16.8), 2.5, 2.5)
        p.restore()
        p.drawRoundedRect(QRectF(7.6, 7.6, 8.8, 8.8), 1.6, 1.6)

    elif name == "paste":
        p.drawRoundedRect(QRectF(5.0, 5.2, 14.0, 15.2), 2.2, 2.2)
        p.drawRoundedRect(QRectF(8.6, 3.4, 6.8, 3.4), 1.2, 1.2)
        p.drawLine(QPointF(12.0, 10.2), QPointF(12.0, 16.4))
        arr = QPainterPath()
        arr.moveTo(9.4, 13.8)
        arr.lineTo(12.0, 16.6)
        arr.lineTo(14.6, 13.8)
        p.drawPath(arr)

    elif name == "stitch_v":
        p.drawRoundedRect(QRectF(5.5, 3.6, 13.0, 7.0), 1.8, 1.8)
        p.drawRoundedRect(QRectF(5.5, 13.4, 13.0, 7.0), 1.8, 1.8)

    elif name == "stitch_h":
        p.drawRoundedRect(QRectF(3.6, 5.5, 7.0, 13.0), 1.8, 1.8)
        p.drawRoundedRect(QRectF(13.4, 5.5, 7.0, 13.0), 1.8, 1.8)

    elif name == "plus":
        p.drawLine(QPointF(12.0, 5.2), QPointF(12.0, 18.8))
        p.drawLine(QPointF(5.2, 12.0), QPointF(18.8, 12.0))

    elif name == "split":
        p.save()
        dpen = QPen(col, 1.6, Qt.DashLine, Qt.RoundCap)
        p.setPen(dpen)
        p.drawLine(QPointF(12.0, 3.8), QPointF(12.0, 20.2))
        p.restore()
        p.drawRoundedRect(QRectF(3.5, 7.2, 5.6, 9.6), 1.6, 1.6)
        p.drawRoundedRect(QRectF(14.9, 7.2, 5.6, 9.6), 1.6, 1.6)

    elif name == "move_left":
        p.drawLine(QPointF(18.5, 12.0), QPointF(5.8, 12.0))
        arr = QPainterPath()
        arr.moveTo(10.2, 7.4)
        arr.lineTo(5.5, 12.0)
        arr.lineTo(10.2, 16.6)
        p.drawPath(arr)

    elif name == "move_right":
        p.drawLine(QPointF(5.5, 12.0), QPointF(18.2, 12.0))
        arr = QPainterPath()
        arr.moveTo(13.8, 7.4)
        arr.lineTo(18.5, 12.0)
        arr.lineTo(13.8, 16.6)
        p.drawPath(arr)

    elif name == "check":
        chk = QPainterPath()
        chk.moveTo(5.0, 12.6)
        chk.lineTo(9.8, 17.4)
        chk.lineTo(19.0, 7.4)
        p.drawPath(chk)

    elif name == "close":
        p.drawLine(QPointF(6.5, 6.5), QPointF(17.5, 17.5))
        p.drawLine(QPointF(17.5, 6.5), QPointF(6.5, 17.5))

    elif name == "search":
        p.drawEllipse(QRectF(4.2, 4.2, 11.6, 11.6))
        p.drawLine(QPointF(14.3, 14.3), QPointF(19.6, 19.6))

    elif name == "keyboard":
        p.drawRoundedRect(QRectF(2.8, 5.5, 18.4, 13.0), 2.6, 2.6)
        p.drawLine(QPointF(6.2, 9.6), QPointF(7.6, 9.6))
        p.drawLine(QPointF(10.0, 9.6), QPointF(11.4, 9.6))
        p.drawLine(QPointF(13.8, 9.6), QPointF(15.2, 9.6))
        p.drawLine(QPointF(17.2, 9.6), QPointF(17.8, 9.6))
        p.drawLine(QPointF(6.2, 12.8), QPointF(7.6, 12.8))
        p.drawLine(QPointF(10.0, 12.8), QPointF(11.4, 12.8))
        p.drawLine(QPointF(13.8, 12.8), QPointF(15.2, 12.8))
        p.drawLine(QPointF(8.0, 15.8), QPointF(16.0, 15.8))

    elif name == "sparkle":
        sp = QPainterPath()
        sp.moveTo(10.5, 3.4)
        sp.quadTo(11.2, 9.8, 17.4, 10.5)
        sp.quadTo(11.2, 11.2, 10.5, 17.6)
        sp.quadTo(9.8, 11.2, 3.6, 10.5)
        sp.quadTo(9.8, 9.8, 10.5, 3.4)
        p.drawPath(sp)
        p.drawLine(QPointF(18.0, 14.4), QPointF(18.0, 20.2))
        p.drawLine(QPointF(15.1, 17.3), QPointF(20.9, 17.3))

    else:
        p.drawEllipse(QRectF(7.0, 7.0, 10.0, 10.0))

    p.end()
    icon = QIcon(pm)
    _MENU_ICON_CACHE[cache_key] = icon
    return icon





