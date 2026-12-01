# -*- coding: utf-8 -*-
"""独立更新器：等待主程序退出，校验并替换 Capture.exe（支持单文件 exe 与目录版 zip），清理临时更新文件后重启。"""
import argparse
import ctypes
import hashlib
import logging
import os
import shutil
import subprocess
import sys
import time
import zipfile

APP_NAME = "Capture"
ERROR_TITLE = "Capture 更新失败"


def show_error(message):
    try:
        ctypes.windll.user32.MessageBoxW(0, str(message), ERROR_TITLE, 0x10)
    except Exception:
        pass


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def wait_for_pid(pid, timeout=60):
    if not pid:
        return
    try:
        SYNCHRONIZE = 0x00100000
        handle = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, int(pid))
        if handle:
            ctypes.windll.kernel32.WaitForSingleObject(handle, int(timeout * 1000))
            ctypes.windll.kernel32.CloseHandle(handle)
    except Exception:
        pass


def wait_until_writable(path, timeout=120):
    end = time.time() + timeout
    while time.time() < end:
        if not os.path.exists(path):
            return True
        try:
            with open(path, "rb+"):
                return True
        except (PermissionError, OSError):
            time.sleep(0.5)
    return False


def _safe_remove(path):
    """Best-effort remove file or directory without raising."""
    if not path or not os.path.lexists(path):
        return
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path, ignore_errors=True)
        else:
            os.remove(path)
    except OSError:
        pass


def _replace_with_retry(src, dst, timeout=30.0):
    """Move/replace file or directory on the same volume, retrying briefly while DLLs unload."""
    end = time.time() + timeout
    last_err = None
    while True:
        try:
            os.replace(src, dst)
            return
        except (PermissionError, OSError) as e:
            last_err = e
            if time.time() >= end:
                raise last_err
            time.sleep(0.3)


def _extract_update_zip(zip_path, staging_dir, target_exe_name):
    """Safely extract update zip into staging_dir and locate the package root containing target_exe_name."""
    _safe_remove(staging_dir)
    os.makedirs(staging_dir, exist_ok=True)
    abs_staging = os.path.abspath(staging_dir)
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            rel = member.filename.replace("\\", "/")
            if not rel or rel.startswith("/") or ":" in rel.split("/")[0]:
                raise RuntimeError(f"更新包包含非法路径: {member.filename}")
            norm_parts = [p for p in rel.split("/") if p not in ("", ".")]
            if any(p == ".." for p in norm_parts):
                raise RuntimeError(f"更新包包含越界路径: {member.filename}")
            dest = os.path.abspath(os.path.join(abs_staging, *norm_parts))
            if dest != abs_staging and not dest.startswith(abs_staging + os.sep):
                raise RuntimeError(f"更新包路径越界: {member.filename}")
            if member.is_dir():
                os.makedirs(dest, exist_ok=True)
            else:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with zf.open(member, "r") as src_f, open(dest, "wb") as dst_f:
                    shutil.copyfileobj(src_f, dst_f, length=1024 * 1024)

    def _find_exe(root_dir):
        for name in os.listdir(root_dir):
            if name.lower() == target_exe_name.lower() and os.path.isfile(os.path.join(root_dir, name)):
                return os.path.join(root_dir, name)
        return None

    package_root = abs_staging
    if not _find_exe(package_root):
        entries = [
            e for e in os.listdir(abs_staging)
            if e != "__MACOSX" and os.path.isdir(os.path.join(abs_staging, e))
        ]
        if len(entries) == 1:
            candidate = os.path.join(abs_staging, entries[0])
            if _find_exe(candidate):
                package_root = candidate

    exe_in_pkg = _find_exe(package_root)
    if not exe_in_pkg or os.path.getsize(exe_in_pkg) < 512 * 1024:
        raise RuntimeError("更新包结构异常，未找到有效的主程序")
    return package_root


def _apply_zip_update(source, target, pid):
    """Apply an onedir zip update to target's directory with backup/rollback and cleanup."""
    target_dir = os.path.dirname(target)
    target_exe_name = os.path.basename(target)
    staging_dir = os.path.join(target_dir, "_update_staging")
    backup_dir = os.path.join(target_dir, "_update_backup_old")

    package_root = _extract_update_zip(source, staging_dir, target_exe_name)
    logging.info("更新包解压完成: package_root=%s", package_root)

    wait_for_pid(pid, timeout=60)
    if not wait_until_writable(target, timeout=120):
        raise RuntimeError("等待 Capture.exe 退出超时")

    _safe_remove(backup_dir)
    os.makedirs(backup_dir, exist_ok=True)

    backed_up = []
    installed = []
    try:
        entries = [e for e in os.listdir(package_root) if e != "__MACOSX"]
        for name in entries:
            dst = os.path.join(target_dir, name)
            if os.path.lexists(dst):
                bak = os.path.join(backup_dir, name)
                _replace_with_retry(dst, bak, timeout=30.0)
                backed_up.append((dst, bak))
                logging.info("已备份旧文件: %s", dst)

        for name in entries:
            src = os.path.join(package_root, name)
            dst = os.path.join(target_dir, name)
            _replace_with_retry(src, dst, timeout=15.0)
            installed.append(dst)
    except Exception:
        for dst in installed:
            _safe_remove(dst)
        for dst, bak in reversed(backed_up):
            try:
                if os.path.lexists(bak) and not os.path.lexists(dst):
                    _replace_with_retry(bak, dst, timeout=10.0)
            except Exception:
                logging.exception("回滚恢复失败: %s", dst)
        _safe_remove(staging_dir)
        raise

    _safe_remove(staging_dir)
    _safe_remove(backup_dir)
    _safe_remove(source)
    logging.info("目录版替换与清理完成")


def _apply_exe_update(source, target, pid, expected_sha256):
    """Apply a legacy single-file exe update with backup/rollback and cleanup."""
    backup = target + ".old"
    staging = target + ".new"

    # 先等主进程退出，再等目标 exe 解锁；PyInstaller 单文件可能还有子进程持有文件
    wait_for_pid(pid, timeout=60)
    if not wait_until_writable(target, timeout=120):
        raise RuntimeError("等待 Capture.exe 退出超时")

    _safe_remove(backup)
    os.replace(target, backup)
    logging.info("已备份旧版本: %s", backup)

    try:
        shutil.copy2(source, staging)
        if expected_sha256 and sha256_file(staging) != expected_sha256.lower():
            raise RuntimeError("复制后的文件校验失败")
        os.replace(staging, target)
    except Exception:
        if os.path.exists(backup) and not os.path.exists(target):
            os.replace(backup, target)
        _safe_remove(staging)
        raise

    _safe_remove(backup)
    _safe_remove(source)
    logging.info("单文件替换与清理完成")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--pid", type=int, default=0)
    parser.add_argument("--source", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--sha256", default="")
    parser.add_argument("--log", default="")
    parser.add_argument("--restart", action="store_true")
    args = parser.parse_args()

    log_path = args.log or os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
                                        "Capture", "updates", "updater.log")
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        logging.basicConfig(
            filename=log_path,
            level=logging.INFO,
            format="%(asctime)s [%(levelname)s] %(message)s",
            encoding="utf-8",
        )
    except Exception:
        logging.basicConfig(level=logging.INFO)

    source = os.path.abspath(args.source)
    target = os.path.abspath(args.target)

    logging.info("更新开始: source=%s target=%s pid=%s", source, target, args.pid)
    try:
        if not os.path.isfile(source):
            raise RuntimeError("更新文件不存在")
        if os.path.getsize(source) < 1024 * 1024:
            raise RuntimeError("更新文件大小异常")
        if args.sha256:
            actual = sha256_file(source)
            if actual != args.sha256.lower():
                raise RuntimeError("更新文件 SHA256 校验失败")

        if source.lower().endswith(".zip") and zipfile.is_zipfile(source):
            _apply_zip_update(source, target, args.pid)
        else:
            _apply_exe_update(source, target, args.pid, args.sha256)

        logging.info("替换完成，准备启动新版本")
        if args.restart:
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            subprocess.Popen([target], cwd=os.path.dirname(target), close_fds=True, creationflags=flags)
        logging.info("更新成功")
        return 0
    except Exception as e:
        logging.exception("更新失败: %s", e)
        show_error(f"{e}\n\n可以到 GitHub Releases 页面手动下载最新版本。")
        return 1


if __name__ == "__main__":
    sys.exit(main())
