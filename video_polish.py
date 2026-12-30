# -*- coding: utf-8 -*-
"""
Lightweight Screen-Studio / OpenScreen-style video polish engine for Capturer.

Zero extra third-party dependencies — built purely on OpenCV, NumPy, Pillow, and PyQt5:
- Mouse position & click track recording (normalized to capture region)
- Auto-zoom camera planner with smooth cubic ease-in-out and click grouping
- Cached background / gradient / wallpaper + drop-shadow + antialiased rounded-corner compositor
- Smooth cursor overlay & expanding click ripple animation
- Trim range + playback speed resampling for both MP4 and GIF export
- Interactive TrimTimelineBar widget showing trim handles, playhead, and zoom segments
"""

import ctypes
import logging
import math
import os
import shutil
import subprocess
import tempfile
import threading
import uuid
from dataclasses import dataclass, asdict

import cv2
import numpy as np
from PIL import Image

from PyQt5.QtCore import Qt, QRectF, QPointF, pyqtSignal
from PyQt5.QtGui import QPainter, QColor, QPen, QBrush, QPainterPath
from PyQt5.QtWidgets import QWidget


# ==========================================
# Background Presets (BGR tuples for OpenCV)
# ==========================================
BG_PRESETS = [
    ("none", "原画面 (无背景)", None, None),
    ("sunset", "日落霓虹", (105, 86, 245), (168, 72, 114)),      # coral -> violet-indigo
    ("ocean", "深海极光", (184, 152, 42), (124, 62, 34)),       # teal -> deep royal blue
    ("glacier", "冰川微光", (245, 224, 206), (234, 204, 226)),  # pastel sky -> soft lavender
    ("midnight", "暗夜曜石", (48, 36, 30), (24, 20, 18)),       # deep slate -> obsidian
    ("emerald", "翡翠薄荷", (148, 196, 78), (92, 112, 34)),     # mint -> deep emerald
    ("peach", "暖杏柔光", (174, 204, 250), (144, 134, 232)),    # warm peach -> rose
    ("paper", "纯净浅灰", (242, 240, 238), (230, 227, 223)),    # studio light gray
    ("custom", "自定义图片...", None, None),
]

ASPECT_PRESETS = [
    ("auto", "自动比例"),
    ("16:9", "16:9 横屏"),
    ("1:1", "1:1 方形"),
    ("9:16", "9:16 竖屏"),
]


@dataclass
class PolishConfig:
    bg_preset: str = "none"          # one of BG_PRESETS keys
    custom_bg_path: str = ""
    aspect_ratio: str = "auto"       # "auto" | "16:9" | "1:1" | "9:16"
    padding_pct: int = 8             # 0..18 (% of max side)
    corner_radius: int = 16          # 0..32 px (relative to 1080p scale)
    shadow_enabled: bool = True
    auto_zoom: bool = False
    zoom_scale: float = 1.8          # 1.3..2.5
    click_ripple: bool = False
    show_cursor: bool = False
    trim_start: int = 0              # inclusive frame index
    trim_end: int = -1               # inclusive frame index (-1 means last frame)
    speed: float = 1.0               # 1.0 | 1.25 | 1.5 | 2.0

    def effective_trim(self, total_frames: int):
        if total_frames <= 0:
            return 0, 0
        s = max(0, min(total_frames - 1, int(self.trim_start)))
        e = (total_frames - 1) if self.trim_end < 0 else max(s, min(total_frames - 1, int(self.trim_end)))
        return s, e

    def is_passthrough(self, total_frames: int) -> bool:
        """True when no visual polish, trim, or speed change is active (original file can be copied directly)."""
        s, e = self.effective_trim(total_frames)
        trimmed = (total_frames > 0) and (s > 0 or e < total_frames - 1)
        return (
            self.bg_preset == "none"
            and self.aspect_ratio == "auto"
            and not self.auto_zoom
            and not self.click_ripple
            and not self.show_cursor
            and not trimmed
            and abs(float(self.speed) - 1.0) < 0.01
        )

    def cache_key(self, total_frames: int) -> tuple:
        s, e = self.effective_trim(total_frames)
        return (
            self.bg_preset,
            self.custom_bg_path if self.bg_preset == "custom" else "",
            self.aspect_ratio,
            int(self.padding_pct) if self.bg_preset != "none" else 0,
            int(self.corner_radius) if self.bg_preset != "none" else 0,
            bool(self.shadow_enabled) if self.bg_preset != "none" else False,
            bool(self.auto_zoom),
            round(float(self.zoom_scale), 2) if self.auto_zoom else 1.0,
            bool(self.click_ripple),
            bool(self.show_cursor),
            s,
            e,
            round(float(self.speed), 2),
        )


# ==========================================
# Mouse Track Sampling (Win32, zero-hook)
# ==========================================
class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class MouseTrackSampler:
    """Polls Win32 cursor position and left-button clicks synchronized with recorded frames."""

    VK_LBUTTON = 0x01

    def __init__(self, cap_x: int, cap_y: int, cap_w: int, cap_h: int):
        self.cap_x = int(cap_x)
        self.cap_y = int(cap_y)
        self.cap_w = max(1, int(cap_w))
        self.cap_h = max(1, int(cap_h))
        self.samples = []
        self.clicks = []
        self._prev_left_down = False
        self._user32 = getattr(ctypes, "windll", None)
        self._user32 = getattr(self._user32, "user32", None) if self._user32 else None

    def sample(self, t_sec: float):
        if self._user32 is None:
            return
        pt = _POINT()
        if not self._user32.GetCursorPos(ctypes.byref(pt)):
            return
        nx = (float(pt.x) - self.cap_x) / float(self.cap_w)
        ny = (float(pt.y) - self.cap_y) / float(self.cap_h)
        inside = (0.0 <= nx <= 1.0) and (0.0 <= ny <= 1.0)
        left_down = bool(self._user32.GetAsyncKeyState(self.VK_LBUTTON) & 0x8000)

        t_round = round(float(t_sec), 4)
        self.samples.append({
            "t": t_round,
            "x": round(max(0.0, min(1.0, nx)), 5),
            "y": round(max(0.0, min(1.0, ny)), 5),
            "in": inside,
        })
        if left_down and not self._prev_left_down and inside:
            # Debounce clicks < 0.08s apart
            if not self.clicks or (t_round - self.clicks[-1]["t"]) >= 0.08:
                self.clicks.append({
                    "t": t_round,
                    "x": round(nx, 5),
                    "y": round(ny, 5),
                })
        self._prev_left_down = left_down

    def to_dict(self) -> dict:
        return {
            "samples": self.samples,
            "clicks": self.clicks,
        }


# ==========================================
# Auto-Zoom Planner & Smooth Camera Evaluator
# ==========================================
def ease_in_out_cubic(u: float) -> float:
    u = max(0.0, min(1.0, float(u)))
    if u < 0.5:
        return 4.0 * u * u * u
    p = -2.0 * u + 2.0
    return 1.0 - (p * p * p) / 2.0


def build_zoom_segments(
    clicks: list,
    duration: float,
    zoom_scale: float = 1.8,
    zoom_in_sec: float = 0.35,
    hold_sec: float = 1.15,
    zoom_out_sec: float = 0.42,
    merge_gap_sec: float = 1.35,
) -> list:
    """Group nearby clicks into smooth continuous camera focus segments."""
    if not clicks or duration <= 0.0:
        return []
    ordered = sorted(
        [c for c in clicks if isinstance(c, dict) and "t" in c],
        key=lambda c: float(c["t"]),
    )
    if not ordered:
        return []

    groups = [[ordered[0]]]
    for c in ordered[1:]:
        if float(c["t"]) - float(groups[-1][-1]["t"]) <= merge_gap_sec:
            groups[-1].append(c)
        else:
            groups.append([c])

    segments = []
    scale = max(1.15, min(3.0, float(zoom_scale)))
    for grp in groups:
        first_t = float(grp[0]["t"])
        last_t = float(grp[-1]["t"])
        start_t = max(0.0, first_t - zoom_in_sec * 0.75)
        peak_start = first_t + zoom_in_sec * 0.25
        peak_end = min(duration, last_t + hold_sec)
        end_t = min(duration, peak_end + zoom_out_sec)
        if end_t <= start_t + 0.05:
            continue
        waypoints = [(float(c["t"]), float(c["x"]), float(c["y"])) for c in grp]
        segments.append({
            "start": start_t,
            "peak_start": min(peak_start, peak_end),
            "peak_end": peak_end,
            "end": end_t,
            "scale": scale,
            "waypoints": waypoints,
        })

    # Prevent adjacent segments from overlapping awkwardly
    for i in range(len(segments) - 1):
        if segments[i]["end"] > segments[i + 1]["start"]:
            mid = (segments[i]["peak_end"] + segments[i + 1]["peak_start"]) * 0.5
            segments[i]["end"] = max(segments[i]["peak_end"], mid)
            segments[i + 1]["start"] = min(segments[i + 1]["peak_start"], mid)
    return segments


def evaluate_camera(t_sec: float, segments: list, samples: list = None):
    """Return (scale, cx, cy) in normalized [0, 1] space at time t_sec."""
    if not segments:
        return 1.0, 0.5, 0.5

    for seg in segments:
        if seg["start"] <= t_sec <= seg["end"]:
            if t_sec < seg["peak_start"]:
                span = max(1e-4, seg["peak_start"] - seg["start"])
                alpha = ease_in_out_cubic((t_sec - seg["start"]) / span)
            elif t_sec > seg["peak_end"]:
                span = max(1e-4, seg["end"] - seg["peak_end"])
                alpha = 1.0 - ease_in_out_cubic((t_sec - seg["peak_end"]) / span)
            else:
                alpha = 1.0

            scale = 1.0 + (seg["scale"] - 1.0) * alpha
            cx, cy = _interpolate_waypoints(t_sec, seg["waypoints"])

            # Softly follow mouse movement during hold if cursor drifts inside screen
            if samples:
                mx, my, m_in = evaluate_smooth_cursor(t_sec, samples, window_sec=0.22)
                if m_in:
                    cx = cx * 0.72 + mx * 0.28
                    cy = cy * 0.72 + my * 0.28

            # Lerp center back toward 0.5 as zoom returns to 1.0
            eff_cx = 0.5 + (cx - 0.5) * alpha
            eff_cy = 0.5 + (cy - 0.5) * alpha
            return scale, max(0.0, min(1.0, eff_cx)), max(0.0, min(1.0, eff_cy))
    return 1.0, 0.5, 0.5


def _interpolate_waypoints(t_sec: float, waypoints: list):
    if len(waypoints) == 1:
        return waypoints[0][1], waypoints[0][2]
    if t_sec <= waypoints[0][0]:
        return waypoints[0][1], waypoints[0][2]
    if t_sec >= waypoints[-1][0]:
        return waypoints[-1][1], waypoints[-1][2]
    for i in range(len(waypoints) - 1):
        t0, x0, y0 = waypoints[i]
        t1, x1, y1 = waypoints[i + 1]
        if t0 <= t_sec <= t1:
            u = ease_in_out_cubic((t_sec - t0) / max(1e-4, t1 - t0))
            return x0 + (x1 - x0) * u, y0 + (y1 - y0) * u
    return waypoints[-1][1], waypoints[-1][2]


def evaluate_smooth_cursor(t_sec: float, samples: list, window_sec: float = 0.14):
    """Gaussian-weighted moving average cursor position at time t_sec -> (nx, ny, visible)."""
    if not samples:
        return 0.5, 0.5, False
    # Binary search nearest sample index
    lo, hi = 0, len(samples) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        if float(samples[mid]["t"]) < t_sec:
            lo = mid + 1
        else:
            hi = mid
    center_idx = lo
    if not samples[center_idx].get("in", True):
        # Check immediate neighbor
        prev_in = center_idx > 0 and samples[center_idx - 1].get("in", False)
        if not prev_in:
            return float(samples[center_idx]["x"]), float(samples[center_idx]["y"]), False

    sigma = max(0.02, window_sec * 0.45)
    inv_2s2 = 1.0 / (2.0 * sigma * sigma)
    wx = wy = wsum = 0.0

    # Walk outward around center_idx within window_sec
    i = center_idx
    while i >= 0 and (t_sec - float(samples[i]["t"])) <= window_sec:
        s = samples[i]
        if s.get("in", True):
            dt = t_sec - float(s["t"])
            w = math.exp(-(dt * dt) * inv_2s2)
            wx += float(s["x"]) * w
            wy += float(s["y"]) * w
            wsum += w
        i -= 1
    i = center_idx + 1
    n = len(samples)
    while i < n and (float(samples[i]["t"]) - t_sec) <= window_sec:
        s = samples[i]
        if s.get("in", True):
            dt = float(s["t"]) - t_sec
            w = math.exp(-(dt * dt) * inv_2s2)
            wx += float(s["x"]) * w
            wy += float(s["y"]) * w
            wsum += w
        i += 1

    if wsum <= 1e-6:
        return 0.5, 0.5, False
    return max(0.0, min(1.0, wx / wsum)), max(0.0, min(1.0, wy / wsum)), True


# ==========================================
# Cached Background + Shadow + Rounded Mask Compositor
# ==========================================
def _even(n: int, minimum: int = 16) -> int:
    v = max(minimum, int(round(n)))
    return v if v % 2 == 0 else v - 1


def _make_gradient_bgr(w: int, h: int, c0_bgr, c1_bgr) -> np.ndarray:
    """Fast diagonal smooth gradient with subtle radial glow."""
    xs = np.linspace(0.0, 1.0, w, dtype=np.float32)[None, :]
    ys = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
    t = np.clip(xs * 0.65 + ys * 0.55 - 0.10, 0.0, 1.0)
    # Subtle soft highlight near top-left for modern studio depth
    glow = np.exp(-(((xs - 0.22) ** 2) * 3.2 + ((ys - 0.18) ** 2) * 3.2)) * 0.12
    c0 = np.array(c0_bgr, dtype=np.float32)
    c1 = np.array(c1_bgr, dtype=np.float32)
    img = c0[None, None, :] * (1.0 - t[:, :, None]) + c1[None, None, :] * t[:, :, None]
    img = np.clip(img + glow[:, :, None] * 255.0, 0.0, 255.0).astype(np.uint8)
    return img


def _make_rounded_mask_float(w: int, h: int, radius: int) -> np.ndarray:
    """Antialiased [0, 1] float32 rounded-rect mask via 2x supersampling."""
    if radius <= 0:
        return np.ones((h, w, 1), dtype=np.float32)
    r = min(int(radius), w // 2, h // 2)
    if r <= 0:
        return np.ones((h, w, 1), dtype=np.float32)
    sw, sh, sr = w * 2, h * 2, r * 2
    mask = np.zeros((sh, sw), dtype=np.uint8)
    cv2.rectangle(mask, (sr, 0), (sw - sr, sh), 255, -1)
    cv2.rectangle(mask, (0, sr), (sw, sh - sr), 255, -1)
    cv2.circle(mask, (sr, sr), sr, 255, -1)
    cv2.circle(mask, (sw - sr, sr), sr, 255, -1)
    cv2.circle(mask, (sr, sh - sr), sr, 255, -1)
    cv2.circle(mask, (sw - sr, sh - sr), sr, 255, -1)
    down = cv2.resize(mask, (w, h), interpolation=cv2.INTER_AREA)
    return (down.astype(np.float32) / 255.0)[:, :, None]


def _draw_cursor_bgr(img: np.ndarray, x: int, y: int, scale_factor: float = 1.0):
    """Draw a crisp macOS/Screen-Studio style black arrow with white outline."""
    s = max(0.75, min(2.2, float(scale_factor)))
    pts = np.array([
        (0, 0),
        (0, 22),
        (5.5, 17.2),
        (9.6, 25.0),
        (12.8, 23.4),
        (8.8, 15.6),
        (15.8, 15.4),
    ], dtype=np.float32) * s
    pts[:, 0] += float(x)
    pts[:, 1] += float(y)
    poly = np.round(pts).astype(np.int32).reshape((-1, 1, 2))
    # Soft shadow offset
    sh_poly = poly + np.array([[[int(round(1.5 * s)), int(round(2.5 * s))]]], dtype=np.int32)
    overlay = img.copy()
    cv2.fillPoly(overlay, [sh_poly], (0, 0, 0), lineType=cv2.LINE_AA)
    cv2.addWeighted(overlay, 0.25, img, 0.75, 0.0, img)
    # White outer edge + dark core
    cv2.polylines(img, [poly], True, (255, 255, 255), max(2, int(round(3.2 * s))), lineType=cv2.LINE_AA)
    cv2.fillPoly(img, [poly], (24, 24, 28), lineType=cv2.LINE_AA)


def _draw_click_ripples_bgr(img: np.ndarray, t_sec: float, clicks: list,
                            crop_x0: float, crop_y0: float, crop_w: float, crop_h: float):
    """Draw expanding translucent click ripples for clicks within the past 0.48s."""
    if not clicks or crop_w <= 1 or crop_h <= 1:
        return
    ih, iw = img.shape[:2]
    base_dim = max(320.0, float(min(iw, ih)))
    for c in clicks:
        dt = t_sec - float(c["t"])
        if dt < 0.0 or dt > 0.48:
            continue
        p = dt / 0.48
        # Ease-out expansion
        ease = 1.0 - (1.0 - p) * (1.0 - p)
        alpha = max(0.0, (1.0 - p) * 0.78)
        if alpha <= 0.02:
            continue
        # Map normalized source coords through current camera crop rect
        sx = (float(c["x"]) - crop_x0) / crop_w
        sy = (float(c["y"]) - crop_y0) / crop_h
        if sx < -0.1 or sx > 1.1 or sy < -0.1 or sy > 1.1:
            continue
        px = int(round(sx * iw))
        py = int(round(sy * ih))
        rad_outer = max(6, int(round((10.0 + 34.0 * ease) * (base_dim / 720.0))))
        rad_inner = max(3, int(round((4.0 + 18.0 * ease) * (base_dim / 720.0))))
        thickness = max(2, int(round(3.0 * (base_dim / 720.0))))

        # Blend locally inside a small ROI for speed
        pad = rad_outer + thickness + 4
        x1 = max(0, px - pad)
        y1 = max(0, py - pad)
        x2 = min(iw, px + pad)
        y2 = min(ih, py + pad)
        if x2 <= x1 or y2 <= y1:
            continue
        roi = img[y1:y2, x1:x2]
        ov = roi.copy()
        cx_l, cy_l = px - x1, py - y1
        # Crisp white halo + Fluent accent ring so click ripples stand out on both light and dark/blue UI
        cv2.circle(ov, (cx_l, cy_l), rad_outer + 2, (255, 255, 255), max(1, thickness - 1), lineType=cv2.LINE_AA)
        cv2.circle(ov, (cx_l, cy_l), rad_outer, (220, 130, 20), thickness, lineType=cv2.LINE_AA)
        cv2.circle(ov, (cx_l, cy_l), rad_inner, (255, 255, 255), max(1, thickness - 1), lineType=cv2.LINE_AA)
        cv2.addWeighted(ov, alpha, roi, 1.0 - alpha, 0.0, roi)


class VideoPolishRenderer:
    """Fast frame-by-frame Screen-Studio style compositor with pre-baked background/shadow cache."""

    def __init__(self, src_w: int, src_h: int, duration: float, mouse_track: dict = None):
        self.src_w = max(16, int(src_w))
        self.src_h = max(16, int(src_h))
        self.duration = max(0.0, float(duration))
        mt = mouse_track if isinstance(mouse_track, dict) else {}
        self.samples = list(mt.get("samples") or [])
        self.clicks = list(mt.get("clicks") or [])
        self._canvas_cache_key = None
        self._canvas_cache = None
        self._zoom_cache_key = None
        self._zoom_segments = []

    def get_zoom_segments(self, cfg: PolishConfig) -> list:
        if not cfg.auto_zoom or not self.clicks:
            return []
        zkey = (round(float(cfg.zoom_scale), 2), len(self.clicks), round(self.duration, 2))
        if zkey != self._zoom_cache_key:
            self._zoom_segments = build_zoom_segments(self.clicks, self.duration, zoom_scale=cfg.zoom_scale)
            self._zoom_cache_key = zkey
        return self._zoom_segments

    def compute_output_layout(self, cfg: PolishConfig, max_side: int = 1920):
        """Compute (out_w, out_h, inner_x, inner_y, inner_w, inner_h) with even output dimensions."""
        has_bg = (cfg.bg_preset != "none")
        pad_ratio = (max(0, min(20, int(cfg.padding_pct))) / 100.0) if has_bg else 0.0

        # Base target dimensions before aspect lock
        base_w = float(self.src_w) * (1.0 + pad_ratio * 2.0)
        base_h = float(self.src_h) * (1.0 + pad_ratio * 2.0)

        ratio_map = {"16:9": 16.0 / 9.0, "1:1": 1.0, "9:16": 9.0 / 16.0}
        target_ratio = ratio_map.get(cfg.aspect_ratio)
        if target_ratio is not None:
            cur_ratio = base_w / max(1.0, base_h)
            if cur_ratio < target_ratio:
                base_w = base_h * target_ratio
            else:
                base_h = base_w / target_ratio

        # Cap max dimension cleanly (for fast preview or <= 1920p export)
        cap = max(240, int(max_side))
        scale_down = min(1.0, cap / max(base_w, base_h))
        out_w = _even(base_w * scale_down, 32)
        out_h = _even(base_h * scale_down, 32)

        # Fit video inside padded safe area preserving original aspect ratio
        pad_px_x = int(round(out_w * pad_ratio)) if has_bg else 0
        pad_px_y = int(round(out_h * pad_ratio)) if has_bg else 0
        avail_w = max(16, out_w - pad_px_x * 2)
        avail_h = max(16, out_h - pad_px_y * 2)
        vid_scale = min(avail_w / float(self.src_w), avail_h / float(self.src_h))
        inner_w = max(16, int(round(self.src_w * vid_scale)))
        inner_h = max(16, int(round(self.src_h * vid_scale)))
        inner_x = max(0, (out_w - inner_w) // 2)
        inner_y = max(0, (out_h - inner_h) // 2)
        return out_w, out_h, inner_x, inner_y, inner_w, inner_h

    def _get_canvas_bundle(self, cfg: PolishConfig, max_side: int):
        out_w, out_h, ix, iy, iw, ih = self.compute_output_layout(cfg, max_side=max_side)
        ckey = (
            out_w, out_h, ix, iy, iw, ih,
            cfg.bg_preset,
            cfg.custom_bg_path if cfg.bg_preset == "custom" else "",
            int(cfg.corner_radius),
            bool(cfg.shadow_enabled),
        )
        if ckey == self._canvas_cache_key and self._canvas_cache is not None:
            return self._canvas_cache

        has_bg = (cfg.bg_preset != "none")
        if not has_bg:
            bg_bgr = np.zeros((out_h, out_w, 3), dtype=np.uint8)
            mask_f = None
        else:
            bg_bgr = self._build_background_bgr(out_w, out_h, cfg.bg_preset, cfg.custom_bg_path)
            # Scale corner radius proportionally to canvas size
            ref_scale = min(out_w, out_h) / 720.0
            eff_radius = max(0, int(round(cfg.corner_radius * ref_scale)))
            mask_f = _make_rounded_mask_float(iw, ih, eff_radius)

            if cfg.shadow_enabled and (ix > 2 or iy > 2):
                # Pre-bake soft studio drop shadow onto bg_bgr once (zero per-frame blur cost!)
                sh_map = np.zeros((out_h, out_w), dtype=np.float32)
                sh_off_y = max(4, int(round(14 * ref_scale)))
                sy1 = min(out_h, iy + sh_off_y)
                sy2 = min(out_h, iy + ih + sh_off_y)
                sx1 = ix
                sx2 = min(out_w, ix + iw)
                if sy2 > sy1 and sx2 > sx1:
                    sh_map[sy1:sy2, sx1:sx2] = mask_f[:(sy2 - sy1), :(sx2 - sx1), 0]
                blur_k = max(9, int(round(36 * ref_scale)) | 1)
                sh_blur = cv2.GaussianBlur(sh_map, (blur_k, blur_k), 0)
                dark_factor = 1.0 - np.clip(sh_blur * 0.42, 0.0, 0.42)
                bg_bgr = np.clip(bg_bgr.astype(np.float32) * dark_factor[:, :, None], 0.0, 255.0).astype(np.uint8)

        # Keep clean float views for fast inner composite
        bg_inner_f = bg_bgr[iy:iy + ih, ix:ix + iw].astype(np.float32)
        bundle = (out_w, out_h, ix, iy, iw, ih, bg_bgr, mask_f, bg_inner_f)
        self._canvas_cache_key = ckey
        self._canvas_cache = bundle
        return bundle

    @staticmethod
    def _build_background_bgr(w: int, h: int, preset_key: str, custom_path: str) -> np.ndarray:
        if preset_key == "custom" and custom_path and os.path.isfile(custom_path):
            try:
                with Image.open(custom_path) as im:
                    rgb = np.array(im.convert("RGB"))
                bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
                # Cover-crop center to fill (w, h) cleanly
                bh, bw = bgr.shape[:2]
                scale = max(w / float(max(1, bw)), h / float(max(1, bh)))
                rw, rh = max(w, int(round(bw * scale))), max(h, int(round(bh * scale)))
                resized = cv2.resize(bgr, (rw, rh), interpolation=cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR)
                x0 = (rw - w) // 2
                y0 = (rh - h) // 2
                return resized[y0:y0 + h, x0:x0 + w].copy()
            except Exception as e:
                logging.debug("加载自定义背景图失败，回退默认渐变: %s", e)

        for key, _name, c0, c1 in BG_PRESETS:
            if key == preset_key and c0 is not None and c1 is not None:
                return _make_gradient_bgr(w, h, c0, c1)
        return _make_gradient_bgr(w, h, (105, 86, 245), (168, 72, 114))

    def render_frame(self, frame_bgr: np.ndarray, t_sec: float, cfg: PolishConfig,
                     max_side: int = 1920, high_quality: bool = False) -> np.ndarray:
        """Render a single polished BGR frame at recording timestamp t_sec."""
        out_w, out_h, ix, iy, iw, ih, bg_bgr, mask_f, bg_inner_f = self._get_canvas_bundle(cfg, max_side=max_side)

        # 1. Camera zoom crop in normalized coordinates
        crop_x0, crop_y0, crop_w, crop_h = 0.0, 0.0, 1.0, 1.0
        if cfg.auto_zoom:
            segs = self.get_zoom_segments(cfg)
            scale, cx, cy = evaluate_camera(t_sec, segs, self.samples)
            if scale > 1.002:
                crop_w = 1.0 / scale
                crop_h = 1.0 / scale
                crop_x0 = max(0.0, min(1.0 - crop_w, cx - crop_w * 0.5))
                crop_y0 = max(0.0, min(1.0 - crop_h, cy - crop_h * 0.5))

        fh, fw = frame_bgr.shape[:2]
        if crop_w < 0.999 or crop_h < 0.999:
            px0 = max(0, min(fw - 2, int(round(crop_x0 * fw))))
            py0 = max(0, min(fh - 2, int(round(crop_y0 * fh))))
            px1 = max(px0 + 2, min(fw, int(round((crop_x0 + crop_w) * fw))))
            py1 = max(py0 + 2, min(fh, int(round((crop_y0 + crop_h) * fh))))
            src_view = frame_bgr[py0:py1, px0:px1]
        else:
            src_view = frame_bgr

        interp = cv2.INTER_CUBIC if high_quality else cv2.INTER_LINEAR
        if src_view.shape[1] != iw or src_view.shape[0] != ih:
            inner = cv2.resize(src_view, (iw, ih), interpolation=interp)
        else:
            inner = src_view.copy()

        # 2. Click ripples + smoothed cursor overlay
        if cfg.click_ripple and self.clicks:
            _draw_click_ripples_bgr(inner, t_sec, self.clicks, crop_x0, crop_y0, crop_w, crop_h)

        if cfg.show_cursor and self.samples:
            mx, my, visible = evaluate_smooth_cursor(t_sec, self.samples)
            if visible:
                sx = (mx - crop_x0) / crop_w
                sy = (my - crop_y0) / crop_h
                if -0.05 <= sx <= 1.05 and -0.05 <= sy <= 1.05:
                    cur_scale = (min(iw, ih) / 720.0) * (1.0 / max(0.45, crop_w) ** 0.25)
                    _draw_cursor_bgr(inner, int(round(sx * iw)), int(round(sy * ih)), scale_factor=cur_scale)

        # 3. Composite inner video onto cached background + drop shadow
        if cfg.bg_preset == "none" and ix == 0 and iy == 0 and iw == out_w and ih == out_h:
            return inner

        out = bg_bgr.copy()
        if mask_f is not None:
            blended = inner.astype(np.float32) * mask_f + bg_inner_f * (1.0 - mask_f)
            out[iy:iy + ih, ix:ix + iw] = np.clip(blended, 0.0, 255.0).astype(np.uint8)
        else:
            out[iy:iy + ih, ix:ix + iw] = inner
        return out


# ==========================================
# Export Pipelines (MP4 & GIF with Trim / Speed / Polish)
# ==========================================
def export_polished_mp4(
    src_video_path: str,
    dst_mp4_path: str,
    cfg: PolishConfig,
    mouse_track: dict = None,
    progress_cb=None,
    is_cancelled_fn=None,
) -> bool:
    """Render polished/trimmed/sped-up video to a standard MP4 file atomically."""
    if not src_video_path or not os.path.isfile(src_video_path):
        return False
    cap = cv2.VideoCapture(src_video_path)
    if not cap.isOpened():
        return False

    abs_dst = os.path.abspath(dst_mp4_path)
    os.makedirs(os.path.dirname(abs_dst), exist_ok=True)
    tmp_raw = f"{abs_dst}.{os.getpid()}.{uuid.uuid4().hex[:6]}.raw.mp4"
    tmp_final = f"{abs_dst}.{os.getpid()}.{uuid.uuid4().hex[:6]}.mp4"
    writer = None
    try:
        src_fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
        if src_fps < 1.0 or src_fps > 120.0:
            src_fps = 30.0
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        src_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        src_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        if total_frames <= 0 or src_w <= 0 or src_h <= 0:
            return False

        trim_s, trim_e = cfg.effective_trim(total_frames)
        span_frames = max(1, trim_e - trim_s + 1)
        speed = max(0.5, min(4.0, float(cfg.speed or 1.0)))
        out_fps = src_fps
        out_frame_count = max(1, int(round(span_frames / speed)))

        duration = total_frames / src_fps
        renderer = VideoPolishRenderer(src_w, src_h, duration, mouse_track=mouse_track)
        out_w, out_h, _, _, _, _ = renderer.compute_output_layout(cfg, max_side=1920)

        # Prefer OpenCV mp4v writer then faststart H.264 remux if ffmpeg is installed
        writer = cv2.VideoWriter(tmp_raw, cv2.VideoWriter_fourcc(*"mp4v"), out_fps, (out_w, out_h))
        if not writer.isOpened():
            return False

        # Sequential decode from trim_s to trim_e (much faster & more reliable than random seeking)
        cap.set(cv2.CAP_PROP_POS_FRAMES, trim_s)
        cur_src_idx = trim_s - 1
        cur_frame = None

        for out_i in range(out_frame_count):
            if is_cancelled_fn and is_cancelled_fn():
                return False
            want_src = min(trim_e, trim_s + int(round(out_i * speed)))
            while cur_src_idx < want_src:
                ret, frm = cap.read()
                if not ret or frm is None:
                    break
                cur_frame = frm
                cur_src_idx += 1
            if cur_frame is None:
                break
            t_sec = cur_src_idx / src_fps
            rendered = renderer.render_frame(cur_frame, t_sec, cfg, max_side=1920, high_quality=True)
            writer.write(rendered)
            if progress_cb and (out_i % 3 == 0 or out_i == out_frame_count - 1):
                progress_cb(int(round(((out_i + 1) / float(out_frame_count)) * 90)))

        writer.release()
        writer = None

        if is_cancelled_fn and is_cancelled_fn():
            return False
        if not os.path.isfile(tmp_raw) or os.path.getsize(tmp_raw) <= 0:
            return False

        # Upgrade to H.264 + faststart via ffmpeg when available (ensures iPhone / WeChat / Chrome playback)
        ffmpeg_bin = shutil.which("ffmpeg")
        if ffmpeg_bin:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.run(
                [ffmpeg_bin, "-y", "-i", tmp_raw, "-c:v", "libx264", "-pix_fmt", "yuv420p",
                 "-preset", "fast", "-crf", "20", "-movflags", "+faststart", tmp_final],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
                timeout=180,
            )
            if proc.returncode == 0 and os.path.isfile(tmp_final) and os.path.getsize(tmp_final) > 0:
                os.replace(tmp_final, abs_dst)
                if progress_cb:
                    progress_cb(100)
                return True

        os.replace(tmp_raw, abs_dst)
        if progress_cb:
            progress_cb(100)
        return True
    except Exception as e:
        logging.error("export_polished_mp4 异常: %s", e, exc_info=True)
        return False
    finally:
        if writer is not None:
            try:
                writer.release()
            except Exception:
                pass
        cap.release()
        for p in (tmp_raw, tmp_final):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


def export_polished_gif(
    src_video_path: str,
    gif_path: str,
    cfg: PolishConfig,
    mouse_track: dict = None,
    max_fps: int = 10,
    scale: float = 0.75,
    max_frames: int = 300,
    max_memory_mb: int = 128,
    progress_cb=None,
    is_cancelled_fn=None,
) -> bool:
    """Render polished/trimmed/sped-up video directly into an adaptive-palette GIF."""
    if not src_video_path or not os.path.isfile(src_video_path):
        return False
    cap = cv2.VideoCapture(src_video_path)
    if not cap.isOpened():
        return False

    tmp_gif = f"{os.path.abspath(gif_path)}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
    try:
        src_fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
        if src_fps < 1.0 or src_fps > 120.0:
            src_fps = 30.0
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        src_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        src_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        if total_frames <= 0 or src_w <= 0 or src_h <= 0:
            return False

        trim_s, trim_e = cfg.effective_trim(total_frames)
        span_frames = max(1, trim_e - trim_s + 1)
        speed = max(0.5, min(4.0, float(cfg.speed or 1.0)))
        eff_duration = (span_frames / src_fps) / speed

        renderer = VideoPolishRenderer(src_w, src_h, total_frames / src_fps, mouse_track=mouse_track)
        full_w, full_h, _, _, _, _ = renderer.compute_output_layout(cfg, max_side=1280)
        eff_scale = min(1.0, max(0.2, float(scale)))
        target_max_side = max(160, min(1280, int(round(max(full_w, full_h) * eff_scale))))
        out_w, out_h, _, _, _, _ = renderer.compute_output_layout(cfg, max_side=target_max_side)

        mem_budget_bytes = max(8, int(max_memory_mb)) * 1024 * 1024
        per_frame_bytes = max(1, out_w * out_h * 2)
        eff_max_frames = min(max_frames, max(10, mem_budget_bytes // per_frame_bytes))

        target_fps = min(float(max_fps), max(1.0, src_fps))
        desired_frames = max(1, int(round(eff_duration * target_fps)))
        if desired_frames > eff_max_frames:
            desired_frames = eff_max_frames
            target_fps = max(1.0, desired_frames / max(0.1, eff_duration))
        duration_ms = max(20, int(round(1000.0 / target_fps)))

        cap.set(cv2.CAP_PROP_POS_FRAMES, trim_s)
        cur_src_idx = trim_s - 1
        cur_frame = None
        pil_frames = []
        used_bytes = 0

        for i in range(desired_frames):
            if is_cancelled_fn and is_cancelled_fn():
                return False
            frac = (i / float(max(1, desired_frames - 1))) if desired_frames > 1 else 0.0
            want_src = min(trim_e, trim_s + int(round(frac * (span_frames - 1))))
            while cur_src_idx < want_src:
                ret, frm = cap.read()
                if not ret or frm is None:
                    break
                cur_frame = frm
                cur_src_idx += 1
            if cur_frame is None:
                break
            rendered = renderer.render_frame(cur_frame, cur_src_idx / src_fps, cfg, max_side=target_max_side, high_quality=True)
            fbytes = int(rendered.shape[0] * rendered.shape[1] * 2)
            if used_bytes + fbytes > mem_budget_bytes and pil_frames:
                break
            rgb = cv2.cvtColor(rendered, cv2.COLOR_BGR2RGB)
            p_img = Image.fromarray(rgb).convert("P", palette=Image.ADAPTIVE, colors=128)
            pil_frames.append(p_img)
            used_bytes += fbytes
            if progress_cb:
                progress_cb(int(round(((i + 1) / float(desired_frames)) * 85)))

        if not pil_frames or (is_cancelled_fn and is_cancelled_fn()):
            return False

        os.makedirs(os.path.dirname(os.path.abspath(gif_path)), exist_ok=True)
        pil_frames[0].save(
            tmp_gif,
            format="GIF",
            save_all=True,
            append_images=pil_frames[1:],
            duration=duration_ms,
            loop=0,
            optimize=True,
        )
        if is_cancelled_fn and is_cancelled_fn():
            return False
        os.replace(tmp_gif, gif_path)
        if progress_cb:
            progress_cb(100)
        return True
    except Exception as e:
        logging.error("export_polished_gif 异常: %s", e, exc_info=True)
        return False
    finally:
        cap.release()
        if os.path.exists(tmp_gif):
            try:
                os.remove(tmp_gif)
            except OSError:
                pass


# ==========================================
# Interactive Trim & Zoom Timeline Widget
# ==========================================
class TrimTimelineBar(QWidget):
    """WinUI 3 timeline bar with draggable trim start/end handles, playhead scrubbing, and click/zoom markers."""

    seek_requested = pyqtSignal(int)
    trim_changed = pyqtSignal(int, int)

    PAD_X = 12
    HANDLE_W = 10

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(36)
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)

        self._total = 1
        self._current = 0
        self._trim_start = 0
        self._trim_end = 0
        self._zoom_ranges = []  # list of (start_frac, end_frac)
        self._click_fracs = []  # list of float in [0, 1]
        self._drag_mode = None  # None | 'playhead' | 'start' | 'end'

    def set_range(self, total_frames: int):
        self._total = max(1, int(total_frames))
        self._trim_start = 0
        self._trim_end = self._total - 1
        self._current = 0
        self.update()

    def set_current_frame(self, idx: int):
        self._current = max(0, min(self._total - 1, int(idx)))
        self.update()

    def set_trim(self, start_idx: int, end_idx: int):
        s = max(0, min(self._total - 1, int(start_idx)))
        e = max(s, min(self._total - 1, int(end_idx)))
        self._trim_start = s
        self._trim_end = e
        self.update()

    def trim_bounds(self):
        return self._trim_start, self._trim_end

    def set_markers(self, click_fracs=None, zoom_ranges=None):
        self._click_fracs = list(click_fracs or [])
        self._zoom_ranges = list(zoom_ranges or [])
        self.update()

    def _track_rect(self) -> QRectF:
        return QRectF(self.PAD_X, 9.0, max(20.0, self.width() - self.PAD_X * 2), 18.0)

    def _frame_to_x(self, idx: int) -> float:
        tr = self._track_rect()
        if self._total <= 1:
            return tr.left()
        return tr.left() + (max(0, min(self._total - 1, idx)) / float(self._total - 1)) * tr.width()

    def _x_to_frame(self, x: float) -> int:
        tr = self._track_rect()
        if self._total <= 1 or tr.width() <= 0:
            return 0
        frac = max(0.0, min(1.0, (x - tr.left()) / tr.width()))
        return int(round(frac * (self._total - 1)))

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        tr = self._track_rect()

        # Base track
        track_path = QPainterPath()
        track_path.addRoundedRect(tr, 6.0, 6.0)
        p.fillPath(track_path, QBrush(QColor("#ECECEF")))
        p.setPen(QPen(QColor("#DCDCE0"), 1.0))
        p.drawPath(track_path)

        sx = self._frame_to_x(self._trim_start)
        ex = self._frame_to_x(self._trim_end)

        # Active trim region
        active_rect = QRectF(sx, tr.top(), max(2.0, ex - sx), tr.height())
        p.save()
        p.setClipPath(track_path)
        p.fillRect(active_rect, QColor("#EBF4FF"))

        # Zoom segment bands
        for z0, z1 in self._zoom_ranges:
            zx0 = tr.left() + max(0.0, min(1.0, z0)) * tr.width()
            zx1 = tr.left() + max(0.0, min(1.0, z1)) * tr.width()
            if zx1 > zx0:
                p.fillRect(QRectF(zx0, tr.top() + 1.0, zx1 - zx0, tr.height() - 2.0), QColor(0, 95, 184, 55))

        # Click dots along bottom edge
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#005FB8"))
        for cf in self._click_fracs:
            cx = tr.left() + max(0.0, min(1.0, cf)) * tr.width()
            p.drawEllipse(QPointF(cx, tr.bottom() - 4.0), 2.1, 2.1)

        # Dim trimmed-out regions
        if sx > tr.left():
            p.fillRect(QRectF(tr.left(), tr.top(), sx - tr.left(), tr.height()), QColor(24, 24, 27, 42))
        if ex < tr.right():
            p.fillRect(QRectF(ex, tr.top(), tr.right() - ex, tr.height()), QColor(24, 24, 27, 42))
        p.restore()

        # Trim border top/bottom accent lines
        p.setPen(QPen(QColor("#005FB8"), 1.6))
        p.drawLine(QPointF(sx, tr.top()), QPointF(ex, tr.top()))
        p.drawLine(QPointF(sx, tr.bottom()), QPointF(ex, tr.bottom()))

        # Left & right trim handles
        for hx in (sx, ex):
            hr = QRectF(hx - self.HANDLE_W * 0.5, tr.top() - 2.0, self.HANDLE_W, tr.height() + 4.0)
            hp = QPainterPath()
            hp.addRoundedRect(hr, 3.5, 3.5)
            p.fillPath(hp, QBrush(QColor("#005FB8")))
            p.setPen(QPen(QColor("#FFFFFF"), 1.2))
            p.drawLine(QPointF(hx, hr.top() + 5.0), QPointF(hx, hr.bottom() - 5.0))

        # Playhead needle
        px = self._frame_to_x(self._current)
        p.setPen(QPen(QColor("#18181B"), 2.0))
        p.drawLine(QPointF(px, 3.0), QPointF(px, self.height() - 3.0))
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#18181B"))
        p.drawEllipse(QPointF(px, 5.0), 3.6, 3.6)

    def _hit_test(self, x: float):
        sx = self._frame_to_x(self._trim_start)
        ex = self._frame_to_x(self._trim_end)
        ds = abs(x - sx)
        de = abs(x - ex)
        if ds <= 9.0 and ds <= de:
            return "start"
        if de <= 9.0:
            return "end"
        return "playhead"

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            x = float(event.pos().x())
            self._drag_mode = self._hit_test(x)
            self._apply_drag(x)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        x = float(event.pos().x())
        if self._drag_mode is not None and (event.buttons() & Qt.LeftButton):
            self._apply_drag(x)
            event.accept()
            return
        hit = self._hit_test(x)
        self.setCursor(Qt.SizeHorCursor if hit in ("start", "end") else Qt.PointingHandCursor)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self._drag_mode is not None:
            self._drag_mode = None
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _apply_drag(self, x: float):
        f = self._x_to_frame(x)
        if self._drag_mode == "start":
            new_s = max(0, min(self._trim_end, f))
            if new_s != self._trim_start:
                self._trim_start = new_s
                if self._current < self._trim_start:
                    self._current = self._trim_start
                self.trim_changed.emit(self._trim_start, self._trim_end)
                self.seek_requested.emit(self._trim_start)
                self.update()
        elif self._drag_mode == "end":
            new_e = max(self._trim_start, min(self._total - 1, f))
            if new_e != self._trim_end:
                self._trim_end = new_e
                if self._current > self._trim_end:
                    self._current = self._trim_end
                self.trim_changed.emit(self._trim_start, self._trim_end)
                self.seek_requested.emit(self._trim_end)
                self.update()
        else:
            self._current = f
            self.seek_requested.emit(f)
            self.update()
