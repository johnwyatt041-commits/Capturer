# -*- coding: utf-8 -*-
"""
Screen-Studio / OpenScreen-inspired video polish engine for Capturer.

Inspired by getopenscreen/openscreen (MIT) cursor & camera math:
- Decoupled ~120 Hz Win32 mouse telemetry thread (never throttled by screen grab/encode)
- Editable ZoomSegment timeline model: per-segment enable/disable, per-segment cursor follow,
  per-segment duration & zoom depth, plus manual follow-segment creation
- OpenScreen adaptive exponential follow (`follow_step`) with central dead-zone (`FOLLOW_DEAD_ZONE = 0.5`)
  precomputed along the cursor track so playback and random seeking produce identical smooth camera motion
- Fast cached background + drop shadow + corner-only antialiased mask compositing (minimal per-frame CPU)
- Interactive TrimTimelineBar with draggable trim handles AND clickable/resizable zoom/follow segments
"""

import ctypes
import logging
import math
import os
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field

import cv2
import numpy as np
from PIL import Image

from PyQt5.QtCore import Qt, QRectF, QPointF, pyqtSignal
from PyQt5.QtGui import QPainter, QColor, QPen, QBrush, QPainterPath
from PyQt5.QtWidgets import QWidget


# ==========================================
# OpenScreen-aligned camera follow constants
# (from getopenscreen/openscreen crates/compositor/src/cursor.rs)
# ==========================================
AUTO_FOLLOW_MIN_FACTOR = 0.10
AUTO_FOLLOW_MAX_FACTOR = 0.25
AUTO_FOLLOW_RAMP_DISTANCE = 0.15
AUTO_FOLLOW_REFERENCE_MS = 1000.0 / 40.0
FOLLOW_DEAD_ZONE = 0.50


# ==========================================
# Background & Aspect Presets (BGR tuples for OpenCV)
# ==========================================
BG_PRESETS = [
    ("none", "原画面 (无背景)", None, None),
    ("sunset", "日落霓虹", (105, 86, 245), (168, 72, 114)),
    ("ocean", "深海极光", (184, 152, 42), (124, 62, 34)),
    ("glacier", "冰川微光", (245, 224, 206), (234, 204, 226)),
    ("midnight", "暗夜曜石", (48, 36, 30), (24, 20, 18)),
    ("emerald", "翡翠薄荷", (148, 196, 78), (92, 112, 34)),
    ("peach", "暖杏柔光", (174, 204, 250), (144, 134, 232)),
    ("paper", "纯净浅灰", (242, 240, 238), (230, 227, 223)),
    ("custom", "自定义图片...", None, None),
]

ASPECT_PRESETS = [
    ("auto", "自动比例"),
    ("16:9", "16:9 横屏"),
    ("1:1", "1:1 方形"),
    ("9:16", "9:16 竖屏"),
]


@dataclass
class ZoomSegment:
    """User-editable zoom / camera-follow segment on the video timeline."""
    seg_id: str
    start: float                 # seconds (inclusive)
    end: float                   # seconds (inclusive)
    scale: float = 1.8           # 1.2..3.0
    enabled: bool = True         # user can toggle individual clicks/segments on/off
    follow_cursor: bool = False  # True: dead-zone smooth camera follow; False: locked on (focus_x, focus_y)
    focus_x: float = 0.5         # normalized [0, 1]
    focus_y: float = 0.5         # normalized [0, 1]
    source: str = "click"        # "click" | "manual"

    @property
    def duration(self) -> float:
        return max(0.1, float(self.end) - float(self.start))

    def clone(self) -> "ZoomSegment":
        return ZoomSegment(
            seg_id=self.seg_id,
            start=float(self.start),
            end=float(self.end),
            scale=float(self.scale),
            enabled=bool(self.enabled),
            follow_cursor=bool(self.follow_cursor),
            focus_x=float(self.focus_x),
            focus_y=float(self.focus_y),
            source=str(self.source),
        )

    def sig(self) -> tuple:
        return (
            self.seg_id,
            round(float(self.start), 3),
            round(float(self.end), 3),
            round(float(self.scale), 2),
            bool(self.enabled),
            bool(self.follow_cursor),
            round(float(self.focus_x), 4),
            round(float(self.focus_y), 4),
        )


@dataclass
class VideoClip:
    """Single editable video clip on the CapCut-style magnetic NLE timeline."""
    clip_id: str
    src_start: int   # inclusive source frame [0, total_frames - 1]
    src_end: int     # inclusive source frame [src_start, total_frames - 1]

    @property
    def frame_count(self) -> int:
        return max(1, int(self.src_end) - int(self.src_start) + 1)

    def clone(self) -> "VideoClip":
        return VideoClip(
            clip_id=str(self.clip_id),
            src_start=int(self.src_start),
            src_end=int(self.src_end),
        )

    def sig(self) -> tuple:
        return (int(self.src_start), int(self.src_end))


def make_default_clips(total_frames: int) -> list:
    if total_frames <= 0:
        return []
    return [VideoClip(clip_id=f"clip_{uuid.uuid4().hex[:6]}", src_start=0, src_end=int(total_frames) - 1)]


def split_clip_at_timeline_pos(clips: list, out_pos: int):
    """Split the clip covering edited timeline frame `out_pos` into two independent clips.
    Returns (new_clips, newly_selected_idx). Returns (clips, -1) if `out_pos` is on a boundary.
    """
    if not clips:
        return clips, -1
    pos = int(out_pos)
    cursor = 0
    for idx, c in enumerate(clips):
        n = c.frame_count
        if cursor <= pos < cursor + n:
            local = pos - cursor
            # Both resulting halves must have at least 1 frame
            if local <= 0 or local >= n:
                return clips, -1
            left = VideoClip(c.clip_id, c.src_start, c.src_start + local - 1)
            right = VideoClip(f"clip_{uuid.uuid4().hex[:6]}", c.src_start + local, c.src_end)
            out = [x.clone() for x in clips[:idx]] + [left, right] + [x.clone() for x in clips[idx + 1:]]
            return out, idx + 1
        cursor += n
    return clips, -1


def delete_clip_at_index(clips: list, idx: int):
    """Delete clips[idx], keeping at least 1 clip. Returns (new_clips, new_selected_idx)."""
    if not clips or len(clips) <= 1 or not (0 <= idx < len(clips)):
        return clips, -1
    out = [x.clone() for i, x in enumerate(clips) if i != idx]
    return out, min(idx, len(out) - 1)


def move_clip(clips: list, src_idx: int, dst_idx: int):
    """Move clips[src_idx] to slot `dst_idx` (0..len-1). Returns (new_clips, final_idx)."""
    if not clips or not (0 <= src_idx < len(clips)):
        return clips, -1
    dst = max(0, min(len(clips) - 1, int(dst_idx)))
    if dst == src_idx:
        return [x.clone() for x in clips], dst
    out = [x.clone() for x in clips]
    item = out.pop(src_idx)
    out.insert(dst, item)
    return out, dst


@dataclass
class PolishConfig:
    bg_preset: str = "none"
    custom_bg_path: str = ""
    aspect_ratio: str = "auto"
    padding_pct: int = 8
    corner_radius: int = 16
    shadow_enabled: bool = True
    auto_zoom: bool = False
    zoom_scale: float = 1.8
    click_ripple: bool = False
    show_cursor: bool = False
    trim_start: int = 0
    trim_end: int = -1
    speed: float = 1.0
    zoom_segments: list = field(default_factory=list)  # list[ZoomSegment]
    cut_ranges: list = field(default_factory=list)     # legacy list[(start_frame, end_frame)]
    clips: list = field(default_factory=list)          # CapCut-style ordered list[VideoClip]

    def clone(self) -> "PolishConfig":
        return PolishConfig(
            bg_preset=self.bg_preset,
            custom_bg_path=self.custom_bg_path,
            aspect_ratio=self.aspect_ratio,
            padding_pct=int(self.padding_pct),
            corner_radius=int(self.corner_radius),
            shadow_enabled=bool(self.shadow_enabled),
            auto_zoom=bool(self.auto_zoom),
            zoom_scale=float(self.zoom_scale),
            click_ripple=bool(self.click_ripple),
            show_cursor=bool(self.show_cursor),
            trim_start=int(self.trim_start),
            trim_end=int(self.trim_end),
            speed=float(self.speed),
            zoom_segments=[s.clone() for s in (self.zoom_segments or [])],
            cut_ranges=[(int(a), int(b)) for a, b in (self.cut_ranges or [])],
            clips=[c.clone() for c in (self.clips or [])],
        )

    def effective_trim(self, total_frames: int):
        if total_frames <= 0:
            return 0, 0
        s = max(0, min(total_frames - 1, int(self.trim_start)))
        e = (total_frames - 1) if self.trim_end < 0 else max(s, min(total_frames - 1, int(self.trim_end)))
        return s, e

    def normalized_cut_ranges(self, total_frames: int) -> list:
        """Clamp and merge overlapping middle cut intervals within [trim_start, trim_end]."""
        if total_frames <= 0 or not self.cut_ranges:
            return []
        ts, te = self.effective_trim(total_frames)
        raw = []
        for item in self.cut_ranges:
            try:
                a, b = int(item[0]), int(item[1])
            except Exception:
                continue
            if a > b:
                a, b = b, a
            a = max(ts, min(te, a))
            b = max(ts, min(te, b))
            if b >= a:
                raw.append((a, b))
        if not raw:
            return []
        raw.sort()
        merged = [raw[0]]
        for a, b in raw[1:]:
            pa, pb = merged[-1]
            if a <= pb + 1:
                merged[-1] = (pa, max(pb, b))
            else:
                merged.append((a, b))
        return merged

    def effective_clips(self, total_frames: int) -> list:
        """Return ordered list[VideoClip] clamped to [0, total_frames-1].
        If `self.clips` is populated, preserves exact clip order (including reordered/split clips).
        Otherwise derives clips from legacy trim_start/trim_end/cut_ranges.
        """
        if total_frames <= 0:
            return []
        if self.clips:
            out = []
            max_f = total_frames - 1
            for i, c in enumerate(self.clips):
                a = max(0, min(max_f, int(c.src_start)))
                b = max(a, min(max_f, int(c.src_end)))
                out.append(VideoClip(c.clip_id or f"c{i + 1}", a, b))
            if out:
                return out
        ts, te = self.effective_trim(total_frames)
        cuts = self.normalized_cut_ranges(total_frames)
        if not cuts:
            return [VideoClip("c1", ts, te)]
        kept = []
        cur = ts
        for ca, cb in cuts:
            if ca > cur:
                kept.append(VideoClip(f"c{len(kept) + 1}", cur, ca - 1))
            cur = max(cur, cb + 1)
        if cur <= te:
            kept.append(VideoClip(f"c{len(kept) + 1}", cur, te))
        return kept

    def kept_frame_ranges(self, total_frames: int) -> list:
        """Return ordered inclusive source intervals [(src_start, src_end), ...] matching timeline clips."""
        return [(c.src_start, c.src_end) for c in self.effective_clips(total_frames)]

    def kept_frame_indices(self, total_frames: int) -> list:
        """Flat ordered list of source frame indices for multi-clip splice/reorder export."""
        indices = []
        for a, b in self.kept_frame_ranges(total_frames):
            indices.extend(range(a, b + 1))
        return indices

    def timeline_length(self, total_frames: int) -> int:
        return sum(c.frame_count for c in self.effective_clips(total_frames))

    def timeline_pos_to_source(self, total_frames: int, out_pos: int):
        """Map edited timeline position `out_pos` -> (clip_idx, src_frame)."""
        clips = self.effective_clips(total_frames)
        if not clips:
            return -1, 0
        total_out = sum(c.frame_count for c in clips)
        pos = max(0, min(total_out - 1, int(out_pos)))
        cursor = 0
        for idx, c in enumerate(clips):
            n = c.frame_count
            if pos < cursor + n:
                return idx, c.src_start + (pos - cursor)
            cursor += n
        last = clips[-1]
        return len(clips) - 1, last.src_end

    def has_active_zoom(self) -> bool:
        if not self.auto_zoom:
            return False
        if self.zoom_segments:
            return any(bool(getattr(s, "enabled", True)) for s in self.zoom_segments)
        return True

    def is_passthrough(self, total_frames: int) -> bool:
        ranges = self.kept_frame_ranges(total_frames)
        unedited = (total_frames <= 0) or (ranges == [(0, total_frames - 1)])
        return (
            self.bg_preset == "none"
            and self.aspect_ratio == "auto"
            and not self.has_active_zoom()
            and not self.click_ripple
            and not self.show_cursor
            and unedited
            and abs(float(self.speed) - 1.0) < 0.01
        )

    def cache_key(self, total_frames: int) -> tuple:
        ranges = tuple(self.kept_frame_ranges(total_frames))
        seg_sigs = tuple(seg.sig() for seg in (self.zoom_segments or [])) if self.auto_zoom else ()
        return (
            self.bg_preset,
            self.custom_bg_path if self.bg_preset == "custom" else "",
            self.aspect_ratio,
            int(self.padding_pct) if self.bg_preset != "none" else 0,
            int(self.corner_radius) if self.bg_preset != "none" else 0,
            bool(self.shadow_enabled) if self.bg_preset != "none" else False,
            bool(self.auto_zoom),
            round(float(self.zoom_scale), 2) if self.auto_zoom else 1.0,
            seg_sigs,
            bool(self.click_ripple),
            bool(self.show_cursor),
            ranges,
            round(float(self.speed), 2),
        )


# ==========================================
# High-Frequency (~120 Hz) Mouse Telemetry Sampler
# ==========================================
class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class MouseTrackSampler:
    """
    Decoupled ~120 Hz Win32 cursor & click recorder.
    Runs on its own lightweight daemon thread so cursor FPS is NEVER dragged down
    by mss screen grabbing or OpenCV video encoding.
    """

    VK_LBUTTON = 0x01

    def __init__(self, cap_x: int, cap_y: int, cap_w: int, cap_h: int, poll_hz: float = 120.0):
        self.cap_x = int(cap_x)
        self.cap_y = int(cap_y)
        self.cap_w = max(1, int(cap_w))
        self.cap_h = max(1, int(cap_h))
        self.poll_interval = 1.0 / max(30.0, min(240.0, float(poll_hz)))
        self.samples = []
        self.clicks = []
        self._prev_left_down = False
        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._thread = None
        self._time_fn = None
        self._is_paused_fn = None
        self._user32 = getattr(ctypes, "windll", None)
        self._user32 = getattr(self._user32, "user32", None) if self._user32 else None

    def start(self, time_fn, is_paused_fn=None):
        """Start high-frequency background sampling synced with recording clock `time_fn()`."""
        if self._user32 is None or self._thread is not None:
            return
        self._time_fn = time_fn
        self._is_paused_fn = is_paused_fn
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._run_loop, name="MouseTrack120Hz", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_evt.set()
        th = self._thread
        self._thread = None
        if th is not None and th.is_alive():
            th.join(timeout=0.5)

    def _run_loop(self):
        next_t = time.perf_counter()
        while not self._stop_evt.is_set():
            if self._is_paused_fn is None or not self._is_paused_fn():
                try:
                    rec_t = float(self._time_fn())
                    if rec_t >= 0.0:
                        self.sample(rec_t)
                except Exception:
                    pass
            next_t += self.poll_interval
            now = time.perf_counter()
            wait_s = next_t - now
            if wait_s > 0.0005:
                self._stop_evt.wait(min(0.02, wait_s))
            elif wait_s < -0.05:
                next_t = now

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
        clamped_x = round(max(0.0, min(1.0, nx)), 5)
        clamped_y = round(max(0.0, min(1.0, ny)), 5)

        with self._lock:
            if not self.samples or t_round >= self.samples[-1]["t"]:
                self.samples.append({
                    "t": t_round,
                    "x": clamped_x,
                    "y": clamped_y,
                    "in": inside,
                })
            if left_down and not self._prev_left_down and inside:
                if not self.clicks or (t_round - self.clicks[-1]["t"]) >= 0.12:
                    self.clicks.append({
                        "t": t_round,
                        "x": clamped_x,
                        "y": clamped_y,
                    })
            self._prev_left_down = left_down

    def to_dict(self) -> dict:
        with self._lock:
            return {
                "samples": list(self.samples),
                "clicks": list(self.clicks),
            }


# ==========================================
# OpenScreen Cursor Interpolation & Dead-Zone Follow Math
# ==========================================
def ease_in_out_cubic(u: float) -> float:
    u = max(0.0, min(1.0, float(u)))
    if u < 0.5:
        return 4.0 * u * u * u
    p = -2.0 * u + 2.0
    return 1.0 - (p * p * p) / 2.0


def _follow_step(from_xy, to_xy, dt_ms: float):
    """Port of OpenScreen's adaptive distance-ramped exponential follow step."""
    dx = to_xy[0] - from_xy[0]
    dy = to_xy[1] - from_xy[1]
    dist = math.hypot(dx, dy)
    ramp = min(1.0, dist / AUTO_FOLLOW_RAMP_DISTANCE)
    base = AUTO_FOLLOW_MIN_FACTOR + (AUTO_FOLLOW_MAX_FACTOR - AUTO_FOLLOW_MIN_FACTOR) * ramp
    factor = 1.0 - ((1.0 - base) ** (max(0.1, dt_ms) / AUTO_FOLLOW_REFERENCE_MS))
    return (from_xy[0] + dx * factor, from_xy[1] + dy * factor)


def _sample_track_linear(track_tuples: list, t_sec: float):
    """Fast O(log n) piecewise-linear interpolation on sorted [(t, x, y, inside), ...]."""
    if not track_tuples:
        return 0.5, 0.5, False
    n = len(track_tuples)
    if t_sec <= track_tuples[0][0]:
        s = track_tuples[0]
        return s[1], s[2], s[3]
    if t_sec >= track_tuples[-1][0]:
        s = track_tuples[-1]
        return s[1], s[2], s[3]
    lo, hi = 0, n - 1
    while lo < hi:
        mid = (lo + hi) // 2
        if track_tuples[mid][0] < t_sec:
            lo = mid + 1
        else:
            hi = mid
    b = track_tuples[lo]
    a = track_tuples[lo - 1]
    span = b[0] - a[0]
    if span <= 1e-6:
        return b[1], b[2], b[3]
    f = (t_sec - a[0]) / span
    vis = a[3] or b[3]
    return a[1] + (b[1] - a[1]) * f, a[2] + (b[2] - a[2]) * f, vis


def build_follow_view_path(
    samples_tuples: list,
    start_t: float,
    end_t: float,
    scale: float,
    init_xy: tuple,
) -> list:
    """
    OpenScreen `follow_in_view` port: precompute a deterministic dead-zone smoothed camera path
    over [start_t, end_t] so linear playback and random timeline seeks match bit-for-bit.
    """
    if not samples_tuples:
        return [(start_t, init_xy[0], init_xy[1], True)]

    half_view = 0.5 / max(1.01, float(scale))
    dead_half = half_view * FOLLOW_DEAD_ZONE

    def _clamp_cam(cx, cy):
        return (
            max(half_view, min(1.0 - half_view, cx)),
            max(half_view, min(1.0 - half_view, cy)),
        )

    cam_x, cam_y = _clamp_cam(init_xy[0], init_xy[1])
    path = [(float(start_t), cam_x, cam_y, True)]
    prev_t = float(start_t)

    # Walk samples inside [start_t, end_t]
    for (t, mx, my, vis) in samples_tuples:
        if t < start_t:
            continue
        if t > end_t:
            break
        dt_ms = (t - prev_t) * 1000.0
        if dt_ms <= 0.0:
            continue
        if vis:
            # Dead-zone pull: only nudge camera target when cursor leaves the central 50% box
            tgt_x = cam_x
            tgt_y = cam_y
            if mx < cam_x - dead_half:
                tgt_x = mx + dead_half
            elif mx > cam_x + dead_half:
                tgt_x = mx - dead_half
            if my < cam_y - dead_half:
                tgt_y = my + dead_half
            elif my > cam_y + dead_half:
                tgt_y = my - dead_half
            tgt_x, tgt_y = _clamp_cam(tgt_x, tgt_y)
            cam_x, cam_y = _follow_step((cam_x, cam_y), (tgt_x, tgt_y), dt_ms)
            cam_x, cam_y = _clamp_cam(cam_x, cam_y)
        path.append((float(t), cam_x, cam_y, True))
        prev_t = float(t)

    if path[-1][0] < end_t:
        path.append((float(end_t), cam_x, cam_y, True))
    return path


def evaluate_smooth_cursor(t_sec: float, samples: list, window_sec: float = 0.04):
    """
    Responsive cursor position at time t_sec -> (nx, ny, visible).
    Uses direct piecewise-linear interpolation on high-frequency samples (matching OpenScreen's
    responsive cursor) with minimal micro-jitter smoothing so the cursor stays crisp and lag-free.
    """
    if not samples:
        return 0.5, 0.5, False
    if isinstance(samples[0], tuple):
        return _sample_track_linear(samples, t_sec)
    tuples = [
        (float(s["t"]), float(s["x"]), float(s["y"]), bool(s.get("in", True)))
        for s in samples
    ]
    return _sample_track_linear(tuples, t_sec)


# ==========================================
# Editable Zoom Segments Builder & Camera Evaluator
# ==========================================
def build_default_zoom_segments(
    clicks: list,
    duration: float,
    zoom_scale: float = 1.8,
    default_duration: float = 1.6,
    merge_gap_sec: float = 0.45,
) -> list:
    """
    Build one editable ZoomSegment per click (merging only rapid double-clicks < 0.45s),
    so users can freely toggle which clicks zoom, toggle cursor-follow per segment,
    and customize each segment's exact duration.
    """
    if not clicks or duration <= 0.0:
        return []
    ordered = sorted(
        [c for c in clicks if isinstance(c, dict) and "t" in c],
        key=lambda c: float(c["t"]),
    )
    if not ordered:
        return []

    # Only merge rapid double-clicks (< 0.45s); separate intentional clicks stay individual!
    groups = [[ordered[0]]]
    for c in ordered[1:]:
        if float(c["t"]) - float(groups[-1][-1]["t"]) <= merge_gap_sec:
            groups[-1].append(c)
        else:
            groups.append([c])

    segs = []
    scale = max(1.2, min(3.0, float(zoom_scale)))
    dur_val = max(0.5, float(default_duration))
    for i, grp in enumerate(groups):
        c0 = grp[0]
        click_t = float(c0["t"])
        start_t = max(0.0, click_t - 0.25)
        end_t = min(duration, max(start_t + 0.5, click_t + dur_val - 0.25))
        segs.append(ZoomSegment(
            seg_id=f"seg_{i + 1}_{uuid.uuid4().hex[:4]}",
            start=round(start_t, 2),
            end=round(end_t, 2),
            scale=scale,
            enabled=True,
            follow_cursor=False,
            focus_x=float(c0["x"]),
            focus_y=float(c0["y"]),
            source="click",
        ))

    # Avoid initial overlaps between adjacent click segments
    for i in range(len(segs) - 1):
        if segs[i].end > segs[i + 1].start:
            mid = round((segs[i].start + segs[i + 1].start) * 0.5 + 0.2, 2)
            mid = max(segs[i].start + 0.35, min(segs[i + 1].end - 0.35, segs[i + 1].start))
            segs[i].end = round(max(segs[i].start + 0.3, mid), 2)
    return segs


def build_zoom_segments(
    clicks: list,
    duration: float,
    zoom_scale: float = 1.8,
    zoom_in_sec: float = 0.35,
    hold_sec: float = 1.15,
    zoom_out_sec: float = 0.42,
    merge_gap_sec: float = 1.35,
) -> list:
    """Backwards-compatible helper returning segment dicts."""
    segs = build_default_zoom_segments(
        clicks, duration, zoom_scale=zoom_scale,
        default_duration=zoom_in_sec + hold_sec + zoom_out_sec,
        merge_gap_sec=merge_gap_sec,
    )
    out = []
    for s in segs:
        ramp = min(0.32, s.duration * 0.28)
        out.append({
            "start": s.start,
            "peak_start": s.start + ramp,
            "peak_end": max(s.start + ramp, s.end - ramp),
            "end": s.end,
            "scale": s.scale,
            "waypoints": [(s.start, s.focus_x, s.focus_y)],
            "segment": s,
        })
    return out


def evaluate_camera(t_sec: float, segments: list, samples: list = None, follow_paths: dict = None):
    """
    Evaluate camera (scale, cx, cy) at t_sec for a list of ZoomSegment (or legacy dict segments).
    Smoothly eases in/out at segment edges; supports per-segment locked focus OR dead-zone follow.
    """
    if not segments:
        return 1.0, 0.5, 0.5

    # Normalize to ZoomSegment-like evaluation
    active = []
    for item in segments:
        if isinstance(item, ZoomSegment):
            if not item.enabled or item.end <= item.start + 0.02:
                continue
            active.append(item)
        elif isinstance(item, dict):
            seg_obj = item.get("segment")
            if isinstance(seg_obj, ZoomSegment):
                if seg_obj.enabled:
                    active.append(seg_obj)
            else:
                wps = item.get("waypoints") or [(item.get("start", 0.0), 0.5, 0.5)]
                active.append(ZoomSegment(
                    seg_id="legacy",
                    start=float(item["start"]),
                    end=float(item["end"]),
                    scale=float(item.get("scale", 1.8)),
                    enabled=True,
                    follow_cursor=False,
                    focus_x=float(wps[0][1]),
                    focus_y=float(wps[0][2]),
                ))

    for seg in sorted(active, key=lambda s: s.start):
        if seg.start <= t_sec <= seg.end:
            dur = max(0.05, seg.end - seg.start)
            ramp_in = min(0.32, dur * 0.28)
            ramp_out = min(0.36, dur * 0.30)
            if t_sec < seg.start + ramp_in:
                alpha = ease_in_out_cubic((t_sec - seg.start) / max(1e-4, ramp_in))
            elif t_sec > seg.end - ramp_out:
                alpha = 1.0 - ease_in_out_cubic((t_sec - (seg.end - ramp_out)) / max(1e-4, ramp_out))
            else:
                alpha = 1.0

            scale = 1.0 + (max(1.05, float(seg.scale)) - 1.0) * alpha
            if seg.follow_cursor and follow_paths and seg.seg_id in follow_paths:
                cx, cy, _ = _sample_track_linear(follow_paths[seg.seg_id], t_sec)
            elif seg.follow_cursor and samples:
                mx, my, vis = evaluate_smooth_cursor(t_sec, samples)
                cx, cy = (mx, my) if vis else (seg.focus_x, seg.focus_y)
            else:
                cx, cy = float(seg.focus_x), float(seg.focus_y)

            eff_cx = 0.5 + (cx - 0.5) * alpha
            eff_cy = 0.5 + (cy - 0.5) * alpha
            return scale, max(0.0, min(1.0, eff_cx)), max(0.0, min(1.0, eff_cy))

    return 1.0, 0.5, 0.5


# ==========================================
# Fast Cached Background + Shadow + Corner-Only Mask Compositor
# ==========================================
def _even(n: int, minimum: int = 16) -> int:
    v = max(minimum, int(round(n)))
    return v if v % 2 == 0 else v - 1


def _make_gradient_bgr(w: int, h: int, c0_bgr, c1_bgr) -> np.ndarray:
    xs = np.linspace(0.0, 1.0, w, dtype=np.float32)[None, :]
    ys = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
    t = np.clip(xs * 0.65 + ys * 0.55 - 0.10, 0.0, 1.0)
    glow = np.exp(-(((xs - 0.22) ** 2) * 3.2 + ((ys - 0.18) ** 2) * 3.2)) * 0.12
    c0 = np.array(c0_bgr, dtype=np.float32)
    c1 = np.array(c1_bgr, dtype=np.float32)
    img = c0[None, None, :] * (1.0 - t[:, :, None]) + c1[None, None, :] * t[:, :, None]
    return np.clip(img + glow[:, :, None] * 255.0, 0.0, 255.0).astype(np.uint8)


def _make_rounded_mask_u8(w: int, h: int, radius: int):
    """Return 2x-supersampled antialiased uint8 mask (h, w) in [0, 255] or None when radius == 0."""
    r = min(int(radius), w // 2, h // 2)
    if r <= 0:
        return None
    sw, sh, sr = w * 2, h * 2, r * 2
    mask = np.zeros((sh, sw), dtype=np.uint8)
    cv2.rectangle(mask, (sr, 0), (sw - sr, sh), 255, -1)
    cv2.rectangle(mask, (0, sr), (sw, sh - sr), 255, -1)
    cv2.circle(mask, (sr, sr), sr, 255, -1)
    cv2.circle(mask, (sw - sr, sr), sr, 255, -1)
    cv2.circle(mask, (sr, sh - sr), sr, 255, -1)
    cv2.circle(mask, (sw - sr, sh - sr), sr, 255, -1)
    return cv2.resize(mask, (w, h), interpolation=cv2.INTER_AREA)


def _draw_cursor_bgr(img: np.ndarray, x: int, y: int, scale_factor: float = 1.0):
    """Draw a crisp macOS/Screen-Studio style dark arrow with white border locally inside a small ROI."""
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
    ih, iw = img.shape[:2]
    pad = int(math.ceil(30 * s))
    x1 = max(0, x - 6)
    y1 = max(0, y - 6)
    x2 = min(iw, x + pad)
    y2 = min(ih, y + pad)
    if x2 <= x1 or y2 <= y1:
        return
    roi = img[y1:y2, x1:x2]
    pts[:, 0] += float(x - x1)
    pts[:, 1] += float(y - y1)
    poly = np.round(pts).astype(np.int32).reshape((-1, 1, 2))

    # Local shadow blend (only touches ~36x36 ROI instead of full frame!)
    sh_poly = poly + np.array([[[int(round(1.5 * s)), int(round(2.5 * s))]]], dtype=np.int32)
    ov = roi.copy()
    cv2.fillPoly(ov, [sh_poly], (0, 0, 0), lineType=cv2.LINE_AA)
    cv2.addWeighted(ov, 0.24, roi, 0.76, 0.0, roi)
    cv2.polylines(roi, [poly], True, (255, 255, 255), max(2, int(round(3.0 * s))), lineType=cv2.LINE_AA)
    cv2.fillPoly(roi, [poly], (24, 24, 28), lineType=cv2.LINE_AA)


def _draw_click_ripples_bgr(img: np.ndarray, t_sec: float, clicks: list,
                            crop_x0: float, crop_y0: float, crop_w: float, crop_h: float):
    """Draw expanding translucent click ripples for clicks within the past 0.48s."""
    if not clicks or crop_w <= 1e-4 or crop_h <= 1e-4:
        return
    ih, iw = img.shape[:2]
    base_dim = max(320.0, float(min(iw, ih)))
    for c in clicks:
        dt = t_sec - float(c["t"])
        if dt < 0.0 or dt > 0.48:
            continue
        p = dt / 0.48
        ease = 1.0 - (1.0 - p) * (1.0 - p)
        alpha = max(0.0, (1.0 - p) * 0.78)
        if alpha <= 0.02:
            continue
        sx = (float(c["x"]) - crop_x0) / crop_w
        sy = (float(c["y"]) - crop_y0) / crop_h
        if sx < -0.1 or sx > 1.1 or sy < -0.1 or sy > 1.1:
            continue
        px = int(round(sx * iw))
        py = int(round(sy * ih))
        rad_outer = max(6, int(round((10.0 + 34.0 * ease) * (base_dim / 720.0))))
        rad_inner = max(3, int(round((4.0 + 18.0 * ease) * (base_dim / 720.0))))
        thickness = max(2, int(round(3.0 * (base_dim / 720.0))))

        pad = rad_outer + thickness + 6
        x1 = max(0, px - pad)
        y1 = max(0, py - pad)
        x2 = min(iw, px + pad)
        y2 = min(ih, py + pad)
        if x2 <= x1 or y2 <= y1:
            continue
        roi = img[y1:y2, x1:x2]
        ov = roi.copy()
        cx_l, cy_l = px - x1, py - y1
        cv2.circle(ov, (cx_l, cy_l), rad_outer + 2, (255, 255, 255), max(1, thickness - 1), lineType=cv2.LINE_AA)
        cv2.circle(ov, (cx_l, cy_l), rad_outer, (220, 130, 20), thickness, lineType=cv2.LINE_AA)
        cv2.circle(ov, (cx_l, cy_l), rad_inner, (255, 255, 255), max(1, thickness - 1), lineType=cv2.LINE_AA)
        cv2.addWeighted(ov, alpha, roi, 1.0 - alpha, 0.0, roi)


class VideoPolishRenderer:
    """Fast Screen-Studio style compositor with pre-baked background, corner-only alpha blend, and OpenScreen follow paths."""

    def __init__(self, src_w: int, src_h: int, duration: float, mouse_track: dict = None):
        self.src_w = max(16, int(src_w))
        self.src_h = max(16, int(src_h))
        self.duration = max(0.0, float(duration))
        mt = mouse_track if isinstance(mouse_track, dict) else {}
        raw_samples = list(mt.get("samples") or [])
        self.samples = raw_samples
        self._sample_tuples = sorted(
            [(float(s["t"]), float(s["x"]), float(s["y"]), bool(s.get("in", True))) for s in raw_samples if isinstance(s, dict) and "t" in s],
            key=lambda x: x[0],
        )
        self.clicks = list(mt.get("clicks") or [])
        self._canvas_cache_key = None
        self._canvas_cache = None
        self._follow_cache_key = None
        self._follow_paths = {}

    def get_effective_segments(self, cfg: PolishConfig) -> list:
        if not cfg.auto_zoom:
            return []
        if cfg.zoom_segments:
            return [s for s in cfg.zoom_segments if isinstance(s, ZoomSegment) and s.enabled]
        if self.clicks:
            return build_default_zoom_segments(self.clicks, self.duration, zoom_scale=cfg.zoom_scale)
        return []

    def _get_follow_paths(self, segs: list) -> dict:
        key = tuple(
            (s.seg_id, round(s.start, 3), round(s.end, 3), round(s.scale, 2), s.follow_cursor, round(s.focus_x, 4), round(s.focus_y, 4))
            for s in segs if s.follow_cursor
        )
        if key == self._follow_cache_key:
            return self._follow_paths
        paths = {}
        for s in segs:
            if s.follow_cursor:
                paths[s.seg_id] = build_follow_view_path(
                    self._sample_tuples, s.start, s.end, s.scale, (s.focus_x, s.focus_y)
                )
        self._follow_cache_key = key
        self._follow_paths = paths
        return paths

    def compute_output_layout(self, cfg: PolishConfig, max_side: int = 1920):
        has_bg = (cfg.bg_preset != "none")
        pad_ratio = (max(0, min(20, int(cfg.padding_pct))) / 100.0) if has_bg else 0.0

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

        cap = max(240, int(max_side))
        scale_down = min(1.0, cap / max(base_w, base_h))
        out_w = _even(base_w * scale_down, 32)
        out_h = _even(base_h * scale_down, 32)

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
        corner_patches = None
        if not has_bg:
            bg_bgr = np.zeros((out_h, out_w, 3), dtype=np.uint8)
        else:
            bg_bgr = self._build_background_bgr(out_w, out_h, cfg.bg_preset, cfg.custom_bg_path)
            ref_scale = min(out_w, out_h) / 720.0
            eff_radius = max(0, int(round(cfg.corner_radius * ref_scale)))
            mask_u8 = _make_rounded_mask_u8(iw, ih, eff_radius)

            if cfg.shadow_enabled and (ix > 2 or iy > 2):
                sh_map = np.zeros((out_h, out_w), dtype=np.float32)
                sh_off_y = max(4, int(round(14 * ref_scale)))
                sy1 = min(out_h, iy + sh_off_y)
                sy2 = min(out_h, iy + ih + sh_off_y)
                sx1 = ix
                sx2 = min(out_w, ix + iw)
                if sy2 > sy1 and sx2 > sx1:
                    if mask_u8 is not None:
                        sh_map[sy1:sy2, sx1:sx2] = mask_u8[:(sy2 - sy1), :(sx2 - sx1)].astype(np.float32) / 255.0
                    else:
                        sh_map[sy1:sy2, sx1:sx2] = 1.0
                blur_k = max(9, int(round(36 * ref_scale)) | 1)
                sh_blur = cv2.GaussianBlur(sh_map, (blur_k, blur_k), 0)
                dark_factor = 1.0 - np.clip(sh_blur * 0.42, 0.0, 0.42)
                bg_bgr = np.clip(bg_bgr.astype(np.float32) * dark_factor[:, :, None], 0.0, 255.0).astype(np.uint8)

            # Fast corner-only blending: pre-slice just the 4 tiny r×r corners!
            # Avoids converting millions of interior pixels to float32 every frame (~6x faster!).
            if mask_u8 is not None and eff_radius > 0:
                r = min(eff_radius + 1, iw // 2, ih // 2)
                corner_patches = []
                for (cy0, cy1, cx0, cx1) in (
                    (0, r, 0, r),
                    (0, r, iw - r, iw),
                    (ih - r, ih, 0, r),
                    (ih - r, ih, iw - r, iw),
                ):
                    mf = (mask_u8[cy0:cy1, cx0:cx1].astype(np.float32) / 255.0)[:, :, None]
                    bg_c = bg_bgr[iy + cy0:iy + cy1, ix + cx0:ix + cx1].astype(np.float32) * (1.0 - mf)
                    corner_patches.append((cy0, cy1, cx0, cx1, mf, bg_c))

        bundle = (out_w, out_h, ix, iy, iw, ih, bg_bgr, corner_patches)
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
        out_w, out_h, ix, iy, iw, ih, bg_bgr, corner_patches = self._get_canvas_bundle(cfg, max_side=max_side)

        # 1. Camera zoom / follow transform
        crop_x0, crop_y0, crop_w, crop_h = 0.0, 0.0, 1.0, 1.0
        if cfg.auto_zoom:
            segs = self.get_effective_segments(cfg)
            if segs:
                fpaths = self._get_follow_paths(segs)
                scale, cx, cy = evaluate_camera(t_sec, segs, self._sample_tuples, follow_paths=fpaths)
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

        # 2. Click ripples + high-frequency cursor overlay
        if cfg.click_ripple and self.clicks:
            _draw_click_ripples_bgr(inner, t_sec, self.clicks, crop_x0, crop_y0, crop_w, crop_h)

        if cfg.show_cursor and self._sample_tuples:
            mx, my, visible = _sample_track_linear(self._sample_tuples, t_sec)
            if visible:
                sx = (mx - crop_x0) / crop_w
                sy = (my - crop_y0) / crop_h
                if -0.05 <= sx <= 1.05 and -0.05 <= sy <= 1.05:
                    cur_scale = (min(iw, ih) / 720.0) * (1.0 / max(0.45, crop_w) ** 0.25)
                    _draw_cursor_bgr(inner, int(round(sx * iw)), int(round(sy * ih)), scale_factor=cur_scale)

        # 3. Direct copy + 4 tiny corner blends (fast!)
        if cfg.bg_preset == "none" and ix == 0 and iy == 0 and iw == out_w and ih == out_h:
            return inner

        out = bg_bgr.copy()
        out[iy:iy + ih, ix:ix + iw] = inner
        if corner_patches:
            for (cy0, cy1, cx0, cx1, mf, bg_c) in corner_patches:
                patch = inner[cy0:cy1, cx0:cx1].astype(np.float32) * mf + bg_c
                out[iy + cy0:iy + cy1, ix + cx0:ix + cx1] = np.clip(patch, 0.0, 255.0).astype(np.uint8)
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

        kept_indices = cfg.kept_frame_indices(total_frames)
        if not kept_indices:
            return False
        span_frames = len(kept_indices)
        speed = max(0.5, min(4.0, float(cfg.speed or 1.0)))
        out_fps = src_fps
        out_frame_count = max(1, int(round(span_frames / speed)))

        duration = total_frames / src_fps
        renderer = VideoPolishRenderer(src_w, src_h, duration, mouse_track=mouse_track)
        out_w, out_h, _, _, _, _ = renderer.compute_output_layout(cfg, max_side=1920)

        writer = cv2.VideoWriter(tmp_raw, cv2.VideoWriter_fourcc(*"mp4v"), out_fps, (out_w, out_h))
        if not writer.isOpened():
            return False

        cap.set(cv2.CAP_PROP_POS_FRAMES, kept_indices[0])
        cur_src_idx = kept_indices[0] - 1
        cur_frame = None

        for out_i in range(out_frame_count):
            if is_cancelled_fn and is_cancelled_fn():
                return False
            # Map output index across spliced kept_indices (smoothly skipping deleted middle cuts)
            k_pos_f = min(float(span_frames - 1), out_i * speed)
            k_lo = int(math.floor(k_pos_f))
            k_hi = min(span_frames - 1, k_lo + 1)
            k_frac = k_pos_f - k_lo
            want_src = kept_indices[int(round(k_pos_f))]

            # Seek directly on backward clip jump (reordered clips) or large deleted gaps;
            # decode sequentially inside contiguous clips
            if want_src < cur_src_idx or want_src > cur_src_idx + 12:
                cap.set(cv2.CAP_PROP_POS_FRAMES, want_src)
                ret, frm = cap.read()
                if ret and frm is not None:
                    cur_frame = frm
                    cur_src_idx = want_src
            else:
                while cur_src_idx < want_src:
                    ret, frm = cap.read()
                    if not ret or frm is None:
                        break
                    cur_frame = frm
                    cur_src_idx += 1
            if cur_frame is None:
                break

            # Fractional source timestamp within contiguous clip so cursor/zoom stay silky smooth
            if kept_indices[k_hi] == kept_indices[k_lo] + 1:
                t_sec = (kept_indices[k_lo] + k_frac) / src_fps
            else:
                t_sec = want_src / src_fps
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

        kept_indices = cfg.kept_frame_indices(total_frames)
        if not kept_indices:
            return False
        span_frames = len(kept_indices)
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

        cap.set(cv2.CAP_PROP_POS_FRAMES, kept_indices[0])
        cur_src_idx = kept_indices[0] - 1
        cur_frame = None
        pil_frames = []
        used_bytes = 0

        for i in range(desired_frames):
            if is_cancelled_fn and is_cancelled_fn():
                return False
            frac = (i / float(max(1, desired_frames - 1))) if desired_frames > 1 else 0.0
            k_pos_f = frac * (span_frames - 1)
            want_src = kept_indices[int(round(k_pos_f))]
            if want_src < cur_src_idx or want_src > cur_src_idx + 12:
                cap.set(cv2.CAP_PROP_POS_FRAMES, want_src)
                ret, frm = cap.read()
                if ret and frm is not None:
                    cur_frame = frm
                    cur_src_idx = want_src
            else:
                while cur_src_idx < want_src:
                    ret, frm = cap.read()
                    if not ret or frm is None:
                        break
                    cur_frame = frm
                    cur_src_idx += 1
            if cur_frame is None:
                break
            rendered = renderer.render_frame(cur_frame, want_src / src_fps, cfg, max_side=target_max_side, high_quality=True)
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
# Interactive CapCut-Style Multi-Clip NLE + ZoomSegment Timeline Widget
# ==========================================
class TrimTimelineBar(QWidget):
    """
    CapCut / 剪映-style dual-track interactive timeline:
    - Top ruler + full-height vertical playhead line (竖线): drag freely to position split/preview point
    - Main video clip lane: independent magnetic VideoClip cards
        * Click a clip to select it and move playhead
        * Split at playhead -> 1 clip becomes 2 independent clips
        * Drag left/right edges of ANY clip to freely shorten or re-extend its duration
        * Drag a clip body left/right to reorder clips back & forth (with blue insertion bar)
        * Right-click a clip for quick context menu (split / move / delete)
    - Bottom lane: Interactive Zoom/Follow segments (blue = click zoom, teal = cursor follow, dashed = off)
    """

    seek_requested = pyqtSignal(int)                          # edited timeline position (0..total_out-1)
    preview_src_frame_requested = pyqtSignal(int)             # live source frame preview while trimming edge
    scrub_finished = pyqtSignal()                             # emitted on mouse release after scrubbing/trimming
    clip_selected = pyqtSignal(int)                           # selected clip index (-1 if none)
    clip_edit_started = pyqtSignal()                          # emitted once before a trim/reorder gesture (for undo)
    clips_changed = pyqtSignal(list, int)                     # (list[VideoClip], selected_idx)
    clip_context_requested = pyqtSignal(int, object)          # (clip_idx, QPoint global_pos)
    segment_selected = pyqtSignal(int)                        # index in zoom_segments (-1 if none)
    segment_timing_changed = pyqtSignal(int, float, float)    # index, new_start_sec, new_end_sec

    PAD_X = 12
    CLIP_GAP = 3.0
    EDGE_GRIP_W = 7.0

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(74)
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)

        self._src_total = 1
        self._fps = 30.0
        self._duration = 1.0
        self._clips = [VideoClip("c1", 0, 0)]
        self._selected_clip = 0
        self._current_pos = 0          # edited timeline frame index [0, total_out - 1]
        self._click_frames = []        # source frame indices of recorded clicks
        self._segments = []            # list[ZoomSegment]
        self._selected_seg = -1
        self._show_segments = False

        # Active drag state
        self._drag_mode = None         # None | 'playhead' | 'clip_l' | 'clip_r' | 'clip_body' | 'clip_reorder' | 'seg_l' | 'seg_r' | 'seg_move'
        self._drag_clip_idx = -1
        self._drag_seg_idx = -1
        self._drag_press_x = 0.0
        self._drag_orig_src_s = 0
        self._drag_orig_src_e = 0
        self._drag_frames_per_px = 1.0
        self._drag_edit_emitted = False
        self._reorder_mouse_x = 0.0
        self._reorder_drop_slot = -1
        self._drag_origin_sec = 0.0
        self._drag_orig_start = 0.0
        self._drag_orig_end = 0.0

    def set_range(self, total_frames: int, duration_sec: float = None, fps: float = None):
        self._src_total = max(1, int(total_frames))
        if fps and fps > 0:
            self._fps = float(fps)
        elif duration_sec and duration_sec > 0:
            self._fps = max(1.0, self._src_total / float(duration_sec))
        self._duration = max(0.05, float(duration_sec)) if duration_sec else max(0.05, self._src_total / max(1.0, self._fps))
        self._clips = make_default_clips(self._src_total)
        self._selected_clip = 0
        self._current_pos = 0
        self.update()

    def set_clips(self, clips: list, selected_idx: int = None):
        self._clips = [c.clone() for c in (clips or [])]
        if not self._clips:
            self._clips = make_default_clips(self._src_total)
        if selected_idx is not None:
            self._selected_clip = selected_idx if 0 <= selected_idx < len(self._clips) else (0 if self._clips else -1)
        elif self._selected_clip >= len(self._clips):
            self._selected_clip = len(self._clips) - 1
        elif self._selected_clip < 0 and self._clips:
            self._selected_clip = 0
        total_out = self._total_out_frames()
        self._current_pos = max(0, min(max(0, total_out - 1), self._current_pos))
        self.update()

    def selected_clip_index(self) -> int:
        return self._selected_clip if 0 <= self._selected_clip < len(self._clips) else -1

    def set_current_pos(self, out_pos: int):
        total_out = self._total_out_frames()
        self._current_pos = max(0, min(max(0, total_out - 1), int(out_pos)))
        self.update()

    def set_current_frame(self, idx: int):
        self.set_current_pos(idx)

    def set_markers(self, click_fracs=None, zoom_ranges=None):
        frames = []
        for cf in (click_fracs or []):
            frames.append(int(round(max(0.0, min(1.0, float(cf))) * max(0, self._src_total - 1))))
        self._click_frames = frames
        self.update()

    def set_segments(self, segments: list, selected_idx: int = -1, show_segments: bool = True):
        self._segments = list(segments or [])
        self._selected_seg = selected_idx if 0 <= selected_idx < len(self._segments) else -1
        self._show_segments = bool(show_segments)
        self.update()

    def _total_out_frames(self) -> int:
        return max(1, sum(c.frame_count for c in self._clips))

    def _ruler_rect(self) -> QRectF:
        return QRectF(self.PAD_X, 1.0, max(20.0, self.width() - self.PAD_X * 2), 14.0)

    def _clip_lane_rect(self) -> QRectF:
        return QRectF(self.PAD_X, 17.0, max(20.0, self.width() - self.PAD_X * 2), 28.0)

    def _seg_lane_rect(self) -> QRectF:
        return QRectF(self.PAD_X, 50.0, max(20.0, self.width() - self.PAD_X * 2), 20.0)

    def _clip_rects(self) -> list:
        """Compute visual QRectF for each clip on the magnetic timeline."""
        tr = self._clip_lane_rect()
        n = len(self._clips)
        if n == 0:
            return []
        gap = self.CLIP_GAP if n > 1 else 0.0
        avail_w = max(20.0, tr.width() - gap * (n - 1))
        total_out = float(self._total_out_frames())
        rects = []
        x = tr.left()
        for i, c in enumerate(self._clips):
            w = (c.frame_count / total_out) * avail_w
            if i == n - 1:
                w = max(6.0, tr.right() - x)
            else:
                w = max(6.0, w)
            rects.append(QRectF(x, tr.top(), w, tr.height()))
            x += w + gap
        return rects

    def _out_pos_to_x(self, out_pos: int) -> float:
        rects = self._clip_rects()
        if not rects:
            return self._clip_lane_rect().left()
        total_out = self._total_out_frames()
        pos = max(0, min(total_out - 1, int(out_pos)))
        cursor = 0
        for c, r in zip(self._clips, rects):
            cnt = c.frame_count
            if pos < cursor + cnt:
                local = pos - cursor
                frac = (local / float(cnt)) if cnt > 1 else 0.0
                return r.left() + frac * r.width()
            cursor += cnt
        return rects[-1].right()

    def _x_to_out_pos(self, x: float) -> int:
        rects = self._clip_rects()
        total_out = self._total_out_frames()
        if not rects or total_out <= 1:
            return 0
        cursor = 0
        for i, (c, r) in enumerate(zip(self._clips, rects)):
            cnt = c.frame_count
            if x <= r.right() or i == len(rects) - 1:
                if r.width() <= 0:
                    return min(total_out - 1, cursor)
                frac = max(0.0, min(1.0, (x - r.left()) / r.width()))
                local = min(cnt - 1, int(round(frac * max(0, cnt - 1))))
                return max(0, min(total_out - 1, cursor + local))
            cursor += cnt
        return total_out - 1

    def _sec_to_x(self, sec: float) -> float:
        """Map source timestamp `sec` onto visual X via the matching clip on the edited timeline."""
        tr = self._clip_lane_rect()
        src_f = int(round(float(sec) * max(1.0, self._fps)))
        rects = self._clip_rects()
        for c, r in zip(self._clips, rects):
            if c.src_start <= src_f <= c.src_end:
                frac = (src_f - c.src_start) / float(max(1, c.frame_count - 1)) if c.frame_count > 1 else 0.0
                return r.left() + frac * r.width()
        frac = max(0.0, min(1.0, float(sec) / max(0.05, self._duration)))
        return tr.left() + frac * tr.width()

    def _x_to_sec(self, x: float) -> float:
        tr = self._clip_lane_rect()
        if tr.width() <= 0:
            return 0.0
        # Prefer mapping through the clip under X so zoom edits stay synced with clip source time
        rects = self._clip_rects()
        for c, r in zip(self._clips, rects):
            if r.left() <= x <= r.right():
                frac = max(0.0, min(1.0, (x - r.left()) / max(1.0, r.width())))
                src_f = c.src_start + frac * max(0, c.frame_count - 1)
                return max(0.0, min(self._duration, src_f / max(1.0, self._fps)))
        frac = max(0.0, min(1.0, (x - tr.left()) / tr.width()))
        return frac * self._duration

    def _compute_drop_slot(self, x: float) -> int:
        rects = self._clip_rects()
        for i, r in enumerate(rects):
            if x < r.center().x():
                return i
        return len(rects)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        rr = self._ruler_rect()
        tr = self._clip_lane_rect()
        sl = self._seg_lane_rect()

        # --- Top ruler ticks ---
        p.setPen(QPen(QColor("#D4D4D8"), 1.0))
        p.drawLine(QPointF(rr.left(), rr.bottom()), QPointF(rr.right(), rr.bottom()))
        tick_n = max(4, min(12, int(rr.width() // 64)))
        for ti in range(tick_n + 1):
            tx = rr.left() + (ti / float(tick_n)) * rr.width()
            th = 5.0 if (ti % 2 == 0) else 3.0
            p.drawLine(QPointF(tx, rr.bottom() - th), QPointF(tx, rr.bottom()))

        # --- Main Video Clip Track background ---
        lane_bg = QPainterPath()
        lane_bg.addRoundedRect(tr, 6.0, 6.0)
        p.fillPath(lane_bg, QBrush(QColor("#F1F5F9")))
        p.setPen(QPen(QColor("#E2E8F0"), 1.0))
        p.drawPath(lane_bg)

        # --- Individual VideoClip cards (CapCut magnetic clips) ---
        rects = self._clip_rects()
        f_clip = p.font()
        f_clip.setPointSize(8)
        p.setFont(f_clip)
        for idx, (c, cr) in enumerate(zip(self._clips, rects)):
            is_sel = (idx == self._selected_clip)
            is_dragging_this = (self._drag_mode == "clip_reorder" and idx == self._drag_clip_idx)
            cp = QPainterPath()
            cp.addRoundedRect(cr, 5.0, 5.0)

            if is_dragging_this:
                p.fillPath(cp, QBrush(QColor(65, 133, 241, 40)))
                p.setPen(QPen(QColor("#4185F1"), 1.4, Qt.DashLine))
                p.drawPath(cp)
                continue

            if is_sel:
                p.fillPath(cp, QBrush(QColor("#DCEAFE")))
                p.setPen(QPen(QColor("#4185F1"), 2.0))
                p.drawPath(cp)
            else:
                p.fillPath(cp, QBrush(QColor("#EFF5FF")))
                p.setPen(QPen(QColor("#BBD6FC"), 1.1))
                p.drawPath(cp)

            # Click dots belonging to this clip
            p.save()
            p.setClipPath(cp)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#4185F1"))
            for cf in self._click_frames:
                if c.src_start <= cf <= c.src_end:
                    frac = (cf - c.src_start) / float(max(1, c.frame_count - 1)) if c.frame_count > 1 else 0.5
                    cx = cr.left() + frac * cr.width()
                    p.drawEllipse(QPointF(cx, cr.bottom() - 4.5), 2.0, 2.0)

            # Selected clip: crisp CapCut white-grip left/right trim ears
            if is_sel and cr.width() >= 18.0:
                gw = min(self.EDGE_GRIP_W, cr.width() * 0.25)
                l_rect = QRectF(cr.left(), cr.top(), gw, cr.height())
                r_rect = QRectF(cr.right() - gw, cr.top(), gw, cr.height())
                p.fillRect(l_rect, QColor("#4185F1"))
                p.fillRect(r_rect, QColor("#4185F1"))
                p.setPen(QPen(QColor("#FFFFFF"), 1.5, Qt.SolidLine, Qt.RoundCap))
                p.drawLine(QPointF(l_rect.center().x(), cr.top() + 7.0), QPointF(l_rect.center().x(), cr.bottom() - 7.0))
                p.drawLine(QPointF(r_rect.center().x(), cr.top() + 7.0), QPointF(r_rect.center().x(), cr.bottom() - 7.0))
            p.restore()

            # Clip title & duration label
            dur_s = c.frame_count / max(1.0, self._fps)
            inner_pad = (self.EDGE_GRIP_W + 3.0) if (is_sel and cr.width() >= 18.0) else 4.0
            text_r = cr.adjusted(inner_pad, 0, -inner_pad, 0)
            if text_r.width() >= 22.0:
                label = f"片段 {idx + 1} · {dur_s:.1f}s" if text_r.width() >= 76.0 else (f"#{idx + 1} {dur_s:.1f}s" if text_r.width() >= 46.0 else f"#{idx + 1}")
                p.setPen(QColor("#1E3A8A" if is_sel else "#2563EB"))
                p.drawText(text_r, Qt.AlignCenter, label)

        # --- Drag-reorder ghost & bright blue insertion slot bar ---
        if self._drag_mode == "clip_reorder" and 0 <= self._drag_clip_idx < len(self._clips):
            slot = max(0, min(len(rects), self._reorder_drop_slot))
            if slot == 0:
                ix = tr.left()
            elif slot >= len(rects):
                ix = tr.right()
            else:
                ix = (rects[slot - 1].right() + rects[slot].left()) * 0.5
            p.setPen(QPen(QColor("#4185F1"), 3.0, Qt.SolidLine, Qt.RoundCap))
            p.drawLine(QPointF(ix, tr.top() - 4.0), QPointF(ix, tr.bottom() + 4.0))
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#4185F1"))
            p.drawEllipse(QPointF(ix, tr.top() - 4.0), 3.5, 3.5)
            p.drawEllipse(QPointF(ix, tr.bottom() + 4.0), 3.5, 3.5)

            ghost_w = min(110.0, max(54.0, rects[self._drag_clip_idx].width() * 0.7))
            gx = max(tr.left(), min(tr.right() - ghost_w, self._reorder_mouse_x - ghost_w * 0.5))
            gr = QRectF(gx, tr.top() + 2.0, ghost_w, tr.height() - 4.0)
            gp = QPainterPath()
            gp.addRoundedRect(gr, 5.0, 5.0)
            p.fillPath(gp, QBrush(QColor(65, 133, 241, 205)))
            p.setPen(QColor("#FFFFFF"))
            p.drawText(gr, Qt.AlignCenter, f"移动 片段 {self._drag_clip_idx + 1}")

        # --- Bottom lane: Zoom & Follow Segments ---
        seg_path = QPainterPath()
        seg_path.addRoundedRect(sl, 5.0, 5.0)
        p.fillPath(seg_path, QBrush(QColor("#F4F4F6")))
        p.setPen(QPen(QColor("#E2E2E7"), 1.0))
        p.drawPath(seg_path)

        if not self._segments:
            p.setPen(QColor("#9CA3AF"))
            f = p.font()
            f.setPointSize(8)
            p.setFont(f)
            p.drawText(sl, Qt.AlignCenter, "镜头轨道：暂无缩放/跟随片段（可在右侧添加或录制点击）")
        else:
            f = p.font()
            f.setPointSize(8)
            p.setFont(f)
            for idx, seg in enumerate(self._segments):
                x0 = self._sec_to_x(seg.start)
                x1 = max(x0 + 12.0, self._sec_to_x(seg.end))
                x1 = min(sl.right(), x1)
                sr = QRectF(x0, sl.top() + 2.0, max(10.0, x1 - x0), sl.height() - 4.0)
                sp = QPainterPath()
                sp.addRoundedRect(sr, 4.0, 4.0)
                is_sel = (idx == self._selected_seg)
                active_band = self._show_segments and seg.enabled

                if not active_band:
                    p.fillPath(sp, QBrush(QColor(161, 161, 170, 55)))
                    pen = QPen(QColor("#71717A" if is_sel else "#A1A1AA"), 1.5 if is_sel else 1.0, Qt.DashLine)
                    p.setPen(pen)
                    p.drawPath(sp)
                    text_col = QColor("#52525B")
                elif seg.follow_cursor:
                    p.fillPath(sp, QBrush(QColor(13, 148, 136, 175 if is_sel else 125)))
                    p.setPen(QPen(QColor("#0F766E" if is_sel else "#14B8A6"), 2.0 if is_sel else 1.0))
                    p.drawPath(sp)
                    text_col = QColor("#FFFFFF")
                else:
                    p.fillPath(sp, QBrush(QColor(65, 133, 241, 210 if is_sel else 145)))
                    p.setPen(QPen(QColor("#2664CC" if is_sel else "#4185F1"), 2.0 if is_sel else 1.0))
                    p.drawPath(sp)
                    text_col = QColor("#FFFFFF")

                if sr.width() >= 28:
                    tag = f"#{idx + 1} 跟随" if seg.follow_cursor else f"#{idx + 1} {seg.scale:g}x"
                    if not seg.enabled:
                        tag = f"#{idx + 1} 关"
                    p.setPen(text_col)
                    p.drawText(sr.adjusted(3, 0, -3, 0), Qt.AlignCenter, tag)

                if is_sel and sr.width() >= 14:
                    p.setPen(QPen(QColor("#FFFFFF"), 1.6))
                    p.drawLine(QPointF(sr.left() + 3.0, sr.top() + 3.5), QPointF(sr.left() + 3.0, sr.bottom() - 3.5))
                    p.drawLine(QPointF(sr.right() - 3.0, sr.top() + 3.5), QPointF(sr.right() - 3.0, sr.bottom() - 3.5))

        # --- Full-height Vertical Playhead Line (竖线) + Top Grab Shield ---
        px = self._out_pos_to_x(self._current_pos)
        # White halo so playhead stands out sharply on both blue clips and gray track
        p.setPen(QPen(QColor(255, 255, 255, 210), 3.4))
        p.drawLine(QPointF(px, 11.0), QPointF(px, self.height() - 2.0))
        p.setPen(QPen(QColor("#18181B"), 1.8))
        p.drawLine(QPointF(px, 11.0), QPointF(px, self.height() - 2.0))

        # Top shield handle in ruler
        shield = QPainterPath()
        shield.moveTo(px - 5.5, 1.5)
        shield.lineTo(px + 5.5, 1.5)
        shield.lineTo(px + 5.5, 8.5)
        shield.lineTo(px, 13.5)
        shield.lineTo(px - 5.5, 8.5)
        shield.closeSubpath()
        p.fillPath(shield, QBrush(QColor("#18181B")))
        p.setPen(QPen(QColor("#FFFFFF"), 1.0))
        p.drawPath(shield)

    def _hit_test(self, pos: QPointF):
        x, y = pos.x(), pos.y()
        rr = self._ruler_rect()
        sl = self._seg_lane_rect()

        # 1) Top ruler always grabs playhead cleanly
        if y <= rr.bottom() + 2.0:
            return ("playhead", -1)

        # 2) Bottom zoom segment lane
        if y >= sl.top() - 2.0 and self._segments:
            order = []
            if 0 <= self._selected_seg < len(self._segments):
                order.append(self._selected_seg)
            order.extend(i for i in range(len(self._segments)) if i != self._selected_seg)
            for idx in order:
                seg = self._segments[idx]
                x0 = self._sec_to_x(seg.start)
                x1 = max(x0 + 12.0, self._sec_to_x(seg.end))
                if abs(x - x0) <= 7.0:
                    return ("seg_l", idx)
                if abs(x - x1) <= 7.0:
                    return ("seg_r", idx)
                if x0 <= x <= x1:
                    return ("seg_move", idx)
            return ("playhead", -1)

        # 3) Vertical playhead line directly over clips (wins even at frame 0 or right after split!)
        px = self._out_pos_to_x(self._current_pos)
        if abs(x - px) <= 5.5:
            return ("playhead", -1)

        # 4) Main video clip track: selected clip's left/right trim ears
        rects = self._clip_rects()
        if 0 <= self._selected_clip < len(rects):
            sr = rects[self._selected_clip]
            if (sr.left() - 6.0) <= x <= (sr.left() + 10.0):
                return ("clip_l", self._selected_clip)
            if (sr.right() - 10.0) <= x <= (sr.right() + 6.0):
                return ("clip_r", self._selected_clip)

        # 5) Other clips' edges or clip body
        for idx, cr in enumerate(rects):
            if abs(x - cr.left()) <= 5.0:
                return ("clip_l", idx)
            if abs(x - cr.right()) <= 5.0:
                return ("clip_r", idx)
        for idx, cr in enumerate(rects):
            if cr.left() <= x <= cr.right():
                return ("clip_body", idx)
        return ("playhead", -1)

    def mousePressEvent(self, event):
        if event.button() == Qt.RightButton:
            pos = QPointF(event.pos())
            rects = self._clip_rects()
            for idx, cr in enumerate(rects):
                if cr.contains(pos):
                    self._selected_clip = idx
                    self.clip_selected.emit(idx)
                    self.update()
                    self.clip_context_requested.emit(idx, event.globalPos())
                    event.accept()
                    return
            return

        if event.button() == Qt.LeftButton:
            pos = QPointF(event.pos())
            mode, idx = self._hit_test(pos)
            self._drag_mode = mode
            self._drag_clip_idx = -1
            self._drag_seg_idx = -1
            self._drag_press_x = pos.x()
            self._drag_edit_emitted = False

            if mode in ("seg_l", "seg_r", "seg_move") and 0 <= idx < len(self._segments):
                self._drag_seg_idx = idx
                self._selected_seg = idx
                seg = self._segments[idx]
                self._drag_origin_sec = self._x_to_sec(pos.x())
                self._drag_orig_start = float(seg.start)
                self._drag_orig_end = float(seg.end)
                self.segment_selected.emit(idx)
                self.update()
            elif mode in ("clip_l", "clip_r") and 0 <= idx < len(self._clips):
                self._drag_clip_idx = idx
                self._selected_clip = idx
                c = self._clips[idx]
                self._drag_orig_src_s = int(c.src_start)
                self._drag_orig_src_e = int(c.src_end)
                tr_w = max(20.0, self._clip_lane_rect().width())
                self._drag_frames_per_px = self._total_out_frames() / tr_w
                self.clip_selected.emit(idx)
                self.preview_src_frame_requested.emit(c.src_start if mode == "clip_l" else c.src_end)
                self.update()
            elif mode == "clip_body" and 0 <= idx < len(self._clips):
                self._drag_clip_idx = idx
                self._selected_clip = idx
                self.clip_selected.emit(idx)
                # Clicking a clip immediately moves playhead there so user can click -> split in 1 step!
                out_pos = self._x_to_out_pos(pos.x())
                self._current_pos = out_pos
                self.seek_requested.emit(out_pos)
                self.update()
            else:
                self._drag_mode = "playhead"
                self._apply_drag(pos.x())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        pos = QPointF(event.pos())
        if self._drag_mode is not None and (event.buttons() & Qt.LeftButton):
            self._apply_drag(pos.x())
            event.accept()
            return
        mode, _ = self._hit_test(pos)
        if mode in ("clip_l", "clip_r", "seg_l", "seg_r"):
            self.setCursor(Qt.SizeHorCursor)
        elif mode == "seg_move":
            self.setCursor(Qt.OpenHandCursor)
        elif mode == "clip_body" and len(self._clips) > 1:
            self.setCursor(Qt.OpenHandCursor)
        else:
            self.setCursor(Qt.PointingHandCursor)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self._drag_mode is not None:
            if self._drag_mode == "clip_reorder" and 0 <= self._drag_clip_idx < len(self._clips):
                src_idx = self._drag_clip_idx
                slot = max(0, min(len(self._clips), self._reorder_drop_slot))
                dst_idx = (slot - 1) if slot > src_idx else slot
                dst_idx = max(0, min(len(self._clips) - 1, dst_idx))
                if dst_idx != src_idx:
                    self.clip_edit_started.emit()
                    new_clips, new_sel = move_clip(self._clips, src_idx, dst_idx)
                    self._clips = new_clips
                    self._selected_clip = new_sel
                    # Place playhead at start of moved clip
                    out_start = sum(c.frame_count for c in self._clips[:new_sel])
                    self._current_pos = out_start
                    self.clips_changed.emit([c.clone() for c in self._clips], new_sel)
                    self.seek_requested.emit(out_start)
                self.setCursor(Qt.PointingHandCursor)
            was_scrub = self._drag_mode in ("playhead", "clip_l", "clip_r", "clip_body")
            self._drag_mode = None
            self._drag_clip_idx = -1
            self._drag_seg_idx = -1
            self._drag_edit_emitted = False
            self._reorder_drop_slot = -1
            self.update()
            if was_scrub:
                self.scrub_finished.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _apply_drag(self, x: float):
        if self._drag_mode == "clip_body":
            # Promote to drag-reorder once moved past 6px (when >= 2 clips exist)
            if len(self._clips) > 1 and abs(x - self._drag_press_x) >= 6.0:
                self._drag_mode = "clip_reorder"
                self.setCursor(Qt.ClosedHandCursor)
                self._reorder_mouse_x = x
                self._reorder_drop_slot = self._compute_drop_slot(x)
                self.update()
            else:
                out_pos = self._x_to_out_pos(x)
                if out_pos != self._current_pos:
                    self._current_pos = out_pos
                    self.seek_requested.emit(out_pos)
                    self.update()
            return

        if self._drag_mode == "clip_reorder":
            self._reorder_mouse_x = x
            self._reorder_drop_slot = self._compute_drop_slot(x)
            self.update()
            return

        if self._drag_mode in ("clip_l", "clip_r"):
            idx = self._drag_clip_idx
            if not (0 <= idx < len(self._clips)):
                return
            c = self._clips[idx]
            delta_f = int(round((x - self._drag_press_x) * self._drag_frames_per_px))
            max_f = max(0, self._src_total - 1)
            changed = False
            if self._drag_mode == "clip_l":
                new_s = max(0, min(c.src_end - 1, self._drag_orig_src_s + delta_f))
                if new_s != c.src_start:
                    if not self._drag_edit_emitted:
                        self._drag_edit_emitted = True
                        self.clip_edit_started.emit()
                    c.src_start = new_s
                    changed = True
                preview_f = c.src_start
            else:
                new_e = max(c.src_start + 1, min(max_f, self._drag_orig_src_e + delta_f))
                if new_e != c.src_end:
                    if not self._drag_edit_emitted:
                        self._drag_edit_emitted = True
                        self.clip_edit_started.emit()
                    c.src_end = new_e
                    changed = True
                preview_f = c.src_end
            if changed:
                total_out = self._total_out_frames()
                self._current_pos = max(0, min(total_out - 1, self._current_pos))
                self.clips_changed.emit([x_c.clone() for x_c in self._clips], idx)
                self.preview_src_frame_requested.emit(preview_f)
                self.update()
            return

        if self._drag_mode in ("seg_l", "seg_r", "seg_move"):
            idx = self._drag_seg_idx
            if not (0 <= idx < len(self._segments)):
                return
            seg = self._segments[idx]
            sec = self._x_to_sec(x)
            min_dur = min(0.3, self._duration)
            if self._drag_mode == "seg_l":
                ns = max(0.0, min(seg.end - min_dur, sec))
                seg.start = round(ns, 2)
            elif self._drag_mode == "seg_r":
                ne = min(self._duration, max(seg.start + min_dur, sec))
                seg.end = round(ne, 2)
            else:
                delta = sec - self._drag_origin_sec
                span = self._drag_orig_end - self._drag_orig_start
                ns = max(0.0, min(self._duration - span, self._drag_orig_start + delta))
                seg.start = round(ns, 2)
                seg.end = round(ns + span, 2)
            self.segment_timing_changed.emit(idx, seg.start, seg.end)
            self.update()
            return

        # Default: scrub playhead (竖线)
        out_pos = self._x_to_out_pos(x)
        if out_pos != self._current_pos:
            self._current_pos = out_pos
            self.seek_requested.emit(out_pos)
            self.update()
