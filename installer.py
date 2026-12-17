# -*- coding: utf-8 -*-
"""Capture 在线安装器：从 GitHub Releases 自动下载、校验并安装最新版目录版程序。"""
import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import urllib.error
import urllib.parse
import urllib.request

from updater import (
    _commit_cleanup,
    _extract_update_zip,
    _replace_with_retry,
    _rollback_update,
    _safe_remove,
    detect_package_type,
    is_valid_sha256,
    sha256_file,
    verify_and_launch_target,
)

APP_NAME = "Capture"
GITHUB_REPO = "johnwyatt041-commits/Capturer"
GITHUB_API_LATEST = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
GITHUB_LATEST_JSON = f"https://github.com/{GITHUB_REPO}/releases/latest/download/latest.json"
ALLOWED_ASSET_HOSTS = {
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "github-releases.githubusercontent.com",
}


def _enable_dpi_awareness():
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass


def _get_resource_path(rel_path):
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        p = os.path.join(sys._MEIPASS, rel_path)
        if os.path.exists(p):
            return p
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), rel_path)


def _is_github_asset_url(url):
    try:
        parsed = urllib.parse.urlparse(url)
        return parsed.scheme == "https" and parsed.hostname in ALLOWED_ASSET_HOSTS
    except Exception:
        return False


def _default_install_dir():
    local_app = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(local_app, "Programs", APP_NAME)


def fetch_latest_release_asset():
    """获取最新版目录版压缩包信息，返回 (version, url, sha256, size)。"""
    headers = {"User-Agent": f"{APP_NAME}-Installer/1.0", "Accept": "application/vnd.github+json"}

    # 1. 优先读取 latest.json（无 GitHub API 匿名限流问题）
    try:
        req = urllib.request.Request(GITHUB_LATEST_JSON, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        version = str(data.get("version") or data.get("tag") or "").lstrip("vV")
        zip_obj = data.get("zip") or {}
        url = data.get("zip_url") or zip_obj.get("url") or ""
        if not url:
            cand = data.get("asset_url") or ""
            if str(cand).lower().split("?")[0].endswith(".zip"):
                url = cand
        if version and url and _is_github_asset_url(url):
            sha = str(data.get("zip_sha256") or zip_obj.get("sha256") or data.get("sha256") or "").lower().replace("sha256:", "").strip()
            size = int(data.get("zip_size") or zip_obj.get("size") or data.get("size") or 0)
            return version, url, sha, size
    except Exception:
        pass

    # 2. 回退 GitHub Releases API
    try:
        req = urllib.request.Request(GITHUB_API_LATEST, headers=headers)
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise RuntimeError("未找到可用的公开发行版本（若仓库尚未设为公开或网络受限，请检查后重试）。")
        raise RuntimeError(f"获取版本信息失败 (HTTP {e.code})。")
    except Exception as e:
        raise RuntimeError(f"无法连接 GitHub 获取最新版本：{e}")

    version = str(data.get("tag_name") or "").lstrip("vV")
    for asset in data.get("assets") or []:
        name_l = str(asset.get("name", "")).lower()
        if name_l.endswith(".zip") and "capture" in name_l:
            url = asset.get("browser_download_url") or ""
            if _is_github_asset_url(url):
                sha = str(asset.get("digest") or "").lower().replace("sha256:", "").strip()
                size = int(asset.get("size") or 0)
                return version, url, sha, size
    raise RuntimeError("最新发布页中未找到目录版安装压缩包 (.zip)。")


def download_release_zip(url, dest_zip, expected_sha256="", expected_size=0, progress_cb=None, cancel_flag=None):
    """流式下载安装包到 dest_zip 并执行强制 SHA256、大小与压缩包类型校验。"""
    if not _is_github_asset_url(url):
        raise RuntimeError("下载地址不是有效的 GitHub 官方地址，已拒绝。")
    clean_url_path = urllib.parse.urlparse(url).path.lower()
    if not clean_url_path.endswith(".zip"):
        raise RuntimeError("在线安装器仅支持目录版 .zip 安装包，当前发布地址格式不匹配。")
    expected_sha = str(expected_sha256 or "").lower().replace("sha256:", "").strip()
    if not is_valid_sha256(expected_sha):
        raise RuntimeError("发布信息缺少有效的 SHA256 校验摘要，为确保安全已停止安装。")
    if cancel_flag and cancel_flag.is_set():
        raise RuntimeError("已取消安装。")
    part_path = dest_zip + ".part"
    _safe_remove(part_path)
    req = urllib.request.Request(url, headers={"User-Agent": f"{APP_NAME}-Installer/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            if not _is_github_asset_url(resp.geturl()):
                raise RuntimeError("下载重定向到非 GitHub 地址，已拒绝。")
            total = int(resp.headers.get("Content-Length") or expected_size or 0)
            downloaded = 0
            start = time.time()
            last_ui = 0.0
            with open(part_path, "wb") as f:
                while True:
                    if cancel_flag and cancel_flag.is_set():
                        raise RuntimeError("已取消安装。")
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    downloaded += len(chunk)
                    now = time.time()
                    if progress_cb and now - last_ui >= 0.12:
                        last_ui = now
                        pct = min(99, int(downloaded * 100 / total)) if total > 0 else 0
                        speed = downloaded / max(0.2, now - start) / 1024 / 1024
                        if total > 0:
                            msg = f"正在下载 ({downloaded / 1024 / 1024:.1f} / {total / 1024 / 1024:.1f} MB · {speed:.1f} MB/s)"
                        else:
                            msg = f"正在下载 ({downloaded / 1024 / 1024:.1f} MB · {speed:.1f} MB/s)"
                        progress_cb(pct, msg)

        if cancel_flag and cancel_flag.is_set():
            raise RuntimeError("已取消安装。")
        if expected_size and os.path.getsize(part_path) != expected_size:
            raise RuntimeError("安装包大小校验失败，请重试。")
        if progress_cb:
            progress_cb(99, "正在校验安装包 SHA256...")
        actual_sha = sha256_file(part_path)
        if actual_sha != expected_sha:
            raise RuntimeError("安装包 SHA256 校验失败，文件可能已损坏。")
        if cancel_flag and cancel_flag.is_set():
            raise RuntimeError("已取消安装。")
        os.replace(part_path, dest_zip)
        detect_package_type(dest_zip)
    except Exception:
        _safe_remove(part_path)
        _safe_remove(dest_zip)
        raise


def install_zip_to_dir(
    zip_path,
    install_dir,
    expected_sha256=None,
    cancel_flag=None,
    on_commit_start=None,
    verify_launch=False,
    verify_seconds=2.5,
    min_exe_size=1024,
):
    """将目录版压缩包安全安装到 install_dir，保留现有用户配置与截图数据；失败自动回滚旧版。"""
    if expected_sha256 is not None:
        expected_sha = str(expected_sha256 or "").lower().replace("sha256:", "").strip()
        if not is_valid_sha256(expected_sha):
            raise RuntimeError("缺少有效的安装包 SHA256 摘要，已停止安装。")
        if sha256_file(zip_path) != expected_sha:
            raise RuntimeError("安装包 SHA256 校验失败，文件可能已损坏。")

    pkg_type = detect_package_type(zip_path, min_exe_size=min_exe_size)
    if pkg_type != "zip":
        raise RuntimeError("安装包不是有效的目录版 .zip 压缩包。")

    install_dir = os.path.abspath(install_dir)
    os.makedirs(install_dir, exist_ok=True)
    target_exe = os.path.join(install_dir, "Capture.exe")
    if os.path.exists(target_exe):
        try:
            with open(target_exe, "rb+"):
                pass
        except OSError:
            raise RuntimeError("检测到 Capture 正在运行，请先退出后再安装。")

    staging_dir = os.path.join(install_dir, "_install_staging")
    backup_dir = os.path.join(install_dir, "_install_backup_old")
    package_root = _extract_update_zip(
        zip_path, staging_dir, "Capture.exe", cancel_flag=cancel_flag, min_exe_size=min_exe_size
    )

    # 提交写盘前的最后一次取消检查；进入写盘后不再允许中断，确保目录一致性
    if cancel_flag and cancel_flag.is_set():
        _safe_remove(staging_dir)
        raise RuntimeError("已取消安装。")
    if on_commit_start:
        on_commit_start()

    _safe_remove(backup_dir)
    os.makedirs(backup_dir, exist_ok=True)
    backed_up = []
    installed = []
    state = {
        "kind": "zip",
        "target": target_exe,
        "target_dir": install_dir,
        "staging_dir": staging_dir,
        "backup_dir": backup_dir,
        "backed_up": backed_up,
        "installed": installed,
    }
    try:
        entries = [e for e in os.listdir(package_root) if e != "__MACOSX"]
        for name in entries:
            dst = os.path.join(install_dir, name)
            if os.path.lexists(dst):
                bak = os.path.join(backup_dir, name)
                _replace_with_retry(dst, bak, timeout=15.0)
                backed_up.append((dst, bak))
        for name in entries:
            src = os.path.join(package_root, name)
            dst = os.path.join(install_dir, name)
            _replace_with_retry(src, dst, timeout=15.0)
            installed.append(dst)
    except Exception:
        _rollback_update(state)
        raise

    if verify_launch:
        try:
            verify_and_launch_target(target_exe, verify_seconds=verify_seconds)
        except Exception as launch_err:
            rolled = _rollback_update(state)
            if backed_up and rolled:
                raise RuntimeError(f"新版本启动验证失败（{launch_err}），已自动回滚到原有可用版本。")
            raise RuntimeError(f"新版本启动验证失败：{launch_err}")

    _commit_cleanup(state)
    return target_exe


def _create_shortcut(lnk_path, target_exe, work_dir):
    """通过 Windows WScript.Shell 创建 .lnk 快捷方式。"""
    os.makedirs(os.path.dirname(lnk_path), exist_ok=True)
    ps_script = (
        "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:CAP_LNK);"
        "$s.TargetPath=$env:CAP_TGT;"
        "$s.WorkingDirectory=$env:CAP_DIR;"
        "$s.IconLocation=$env:CAP_TGT;"
        "$s.Save()"
    )
    env = dict(os.environ)
    env["CAP_LNK"] = lnk_path
    env["CAP_TGT"] = target_exe
    env["CAP_DIR"] = work_dir
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
        env=env,
        creationflags=flags,
        check=True,
        timeout=15,
    )


def create_shortcuts(target_exe, desktop=True, start_menu=True):
    install_dir = os.path.dirname(target_exe)
    if desktop:
        desk_dir = os.path.join(os.path.expanduser("~"), "Desktop")
        if os.path.isdir(desk_dir):
            _create_shortcut(os.path.join(desk_dir, "Capture.lnk"), target_exe, install_dir)
    if start_menu:
        appdata = os.environ.get("APPDATA") or os.path.expanduser("~")
        sm_dir = os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs", APP_NAME)
        _create_shortcut(os.path.join(sm_dir, "Capture.lnk"), target_exe, install_dir)


class InstallerApp:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("Capture 安装程序")
        self.root.resizable(False, False)
        self.root.configure(bg="#FAFAFA")

        ico = _get_resource_path("app_icon.ico")
        if os.path.isfile(ico):
            try:
                self.root.iconbitmap(ico)
            except Exception:
                pass

        style = ttk.Style(self.root)
        style.configure("TCheckbutton", background="#FAFAFA", font=("Microsoft YaHei UI", 9))
        style.configure("TButton", padding=(12, 4), font=("Microsoft YaHei UI", 9))

        self._cancel_flag = threading.Event()
        self._installing = False
        self._committing = False
        self._installed_exe = None

        self.var_dir = tk.StringVar(value=_default_install_dir())
        self.var_desktop = tk.BooleanVar(value=True)
        self.var_start_menu = tk.BooleanVar(value=True)
        self.var_launch = tk.BooleanVar(value=True)
        self.var_status = tk.StringVar(value="准备就绪，将从 GitHub Releases 自动下载最新版本")

        self._build_ui()
        self._fit_and_center()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _fit_and_center(self):
        self.root.update_idletasks()
        w = max(560, self.root.winfo_reqwidth() + 24)
        h = self.root.winfo_reqheight() + 8
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 2)
        self.root.geometry(f"{w}x{h}+{x}+{y}")
        self.root.minsize(w, h)

    def _build_ui(self):
        pad = {"padx": 24}
        header = tk.Frame(self.root, bg="#FFFFFF", pady=16)
        header.pack(fill="x", side="top")
        tk.Label(header, text="Capture 安装向导", font=("Microsoft YaHei UI", 14, "bold"), bg="#FFFFFF", fg="#0D0D0D").pack(anchor="w", **pad)
        tk.Label(header, text="高效截图 · OCR 取字 · 多引擎 AI 翻译 · 屏幕录制", font=("Microsoft YaHei UI", 9), bg="#FFFFFF", fg="#6B7280").pack(anchor="w", padx=24, pady=(3, 0))
        tk.Frame(self.root, bg="#E5E7EB", height=1).pack(fill="x", side="top")

        # 先 pack 底部按钮栏，确保任何 DPI 缩放下按钮都不会被中间内容挤出窗口
        footer = tk.Frame(self.root, bg="#FAFAFA", pady=14)
        footer.pack(fill="x", side="bottom")
        self.btn_cancel = ttk.Button(footer, text="取消", command=self._on_close)
        self.btn_cancel.pack(side="right", padx=(8, 24))
        self.btn_install = ttk.Button(footer, text="立即安装", command=self._start_install)
        self.btn_install.pack(side="right")

        body = tk.Frame(self.root, bg="#FAFAFA", pady=16)
        body.pack(fill="both", expand=True)

        tk.Label(body, text="安装目录", font=("Microsoft YaHei UI", 9, "bold"), bg="#FAFAFA", fg="#111827").pack(anchor="w", **pad)
        dir_row = tk.Frame(body, bg="#FAFAFA")
        dir_row.pack(fill="x", padx=24, pady=(6, 12))
        self.entry_dir = ttk.Entry(dir_row, textvariable=self.var_dir)
        self.entry_dir.pack(side="left", fill="x", expand=True, ipady=3)
        self.btn_browse = ttk.Button(dir_row, text="浏览...", command=self._browse_dir)
        self.btn_browse.pack(side="left", padx=(8, 0))

        opts = tk.Frame(body, bg="#FAFAFA")
        opts.pack(fill="x", padx=24, pady=(0, 14))
        self.chk_desk = ttk.Checkbutton(opts, text="创建桌面快捷方式", variable=self.var_desktop)
        self.chk_desk.pack(anchor="w", pady=2)
        self.chk_sm = ttk.Checkbutton(opts, text="创建开始菜单快捷方式", variable=self.var_start_menu)
        self.chk_sm.pack(anchor="w", pady=2)
        self.chk_run = ttk.Checkbutton(opts, text="安装完成后立即启动 Capture", variable=self.var_launch)
        self.chk_run.pack(anchor="w", pady=2)

        self.progress = ttk.Progressbar(body, mode="determinate", maximum=100)
        self.progress.pack(fill="x", padx=24, pady=(2, 6))
        tk.Label(body, textvariable=self.var_status, font=("Microsoft YaHei UI", 9), bg="#FAFAFA", fg="#4B5563").pack(anchor="w", **pad)

    def _browse_dir(self):
        chosen = filedialog.askdirectory(initialdir=self.var_dir.get() or os.path.expanduser("~"))
        if chosen:
            chosen = os.path.normpath(chosen)
            if os.path.basename(chosen).lower() != APP_NAME.lower():
                chosen = os.path.join(chosen, APP_NAME)
            self.var_dir.set(chosen)

    def _set_controls_enabled(self, enabled):
        state = "normal" if enabled else "disabled"
        for w in (self.entry_dir, self.btn_browse, self.chk_desk, self.chk_sm, self.chk_run, self.btn_install):
            w.configure(state=state)

    def _update_progress(self, pct, msg):
        self.root.after(0, lambda: (self.progress.configure(value=pct), self.var_status.set(msg)))

    def _start_install(self):
        install_dir = self.var_dir.get().strip()
        if not install_dir:
            messagebox.showwarning("提示", "请选择有效的安装目录。")
            return
        self._cancel_flag.clear()
        self._installing = True
        self._committing = False
        self._set_controls_enabled(False)
        self.btn_cancel.configure(state="normal", text="取消")
        self.progress.configure(value=0)
        threading.Thread(target=self._worker, args=(install_dir,), daemon=True).start()

    def _enter_commit_phase(self):
        self._committing = True
        def _apply_ui():
            self.btn_cancel.configure(state="disabled")
            self.progress.configure(value=99)
            self.var_status.set("正在写入安装文件并校验，请勿关闭窗口...")
        self.root.after(0, _apply_ui)

    def _worker(self, install_dir):
        temp_zip = os.path.join(tempfile.gettempdir(), f"Capture-Setup-{int(time.time())}.zip")
        try:
            self._update_progress(2, "正在获取最新版本信息...")
            version, url, sha256, size = fetch_latest_release_asset()
            if self._cancel_flag.is_set():
                raise RuntimeError("已取消安装。")
            if not is_valid_sha256(sha256):
                raise RuntimeError("发布信息缺少有效的 SHA256 校验摘要，为确保安全已停止安装。")
            self._update_progress(5, f"发现 v{version}，开始下载...")
            download_release_zip(
                url, temp_zip, expected_sha256=sha256, expected_size=size,
                progress_cb=self._update_progress, cancel_flag=self._cancel_flag,
            )
            if self._cancel_flag.is_set():
                raise RuntimeError("已取消安装。")
            self._update_progress(99, f"正在解压并校验 Capture v{version}...")
            want_launch = bool(self.var_launch.get())
            target_exe = install_zip_to_dir(
                temp_zip,
                install_dir,
                expected_sha256=sha256,
                cancel_flag=self._cancel_flag,
                on_commit_start=self._enter_commit_phase,
                verify_launch=want_launch,
            )
            try:
                create_shortcuts(target_exe, desktop=self.var_desktop.get(), start_menu=self.var_start_menu.get())
            except Exception:
                pass
            _safe_remove(temp_zip)
            self._installed_exe = target_exe
            self.root.after(0, lambda: self._on_success(version, target_exe, already_launched=want_launch))
        except Exception as e:
            _safe_remove(temp_zip)
            self.root.after(0, lambda err=str(e): self._on_error(err))

    def _on_success(self, version, target_exe, already_launched=False):
        self._installing = False
        self._committing = False
        self.btn_cancel.configure(state="normal")
        self.progress.configure(value=100)
        self.var_status.set(f"Capture v{version} 安装完成！")
        if already_launched:
            self.root.destroy()
            return
        if self.var_launch.get() and os.path.isfile(target_exe):
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            subprocess.Popen([target_exe], cwd=os.path.dirname(target_exe), close_fds=True, creationflags=flags)
            self.root.destroy()
            return
        self.btn_cancel.configure(text="完成")
        self.btn_install.configure(state="disabled")
        messagebox.showinfo("安装完成", f"Capture v{version} 已成功安装到：\n{os.path.dirname(target_exe)}")

    def _on_error(self, err):
        self._installing = False
        self._committing = False
        self._set_controls_enabled(True)
        self.btn_cancel.configure(state="normal", text="取消")
        self.progress.configure(value=0)
        self.var_status.set("已取消安装" if "取消" in err else "安装未完成")
        if "取消" not in err:
            messagebox.showerror("安装失败", err)

    def _on_close(self):
        if self._installing:
            if self._committing:
                self.var_status.set("正在写入安装文件，请等待当前步骤完成...")
                return
            self._cancel_flag.set()
            self.btn_cancel.configure(state="disabled")
            self.var_status.set("正在取消...")
            return
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    _enable_dpi_awareness()
    InstallerApp().run()
