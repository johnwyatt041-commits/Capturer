# -*- coding: utf-8 -*-
"""独立更新器：等待主程序退出，校验并替换 Capture.exe（支持单文件 exe 与目录版 zip），清理临时更新文件后重启。"""
import argparse
import ctypes
import hashlib
import logging
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import zipfile

APP_NAME = "Capture"
ERROR_TITLE = "Capture 更新失败"
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def is_valid_sha256(digest):
    return bool(_SHA256_RE.match(str(digest or "").strip()))


def validate_pe_executable(path, min_size=1024):
    """校验文件是否为结构有效的 Windows PE 可执行程序（MZ + PE\\0\\0）。"""
    if not path or not os.path.isfile(path):
        raise RuntimeError("未找到目标可执行文件")
    size = os.path.getsize(path)
    if size < min_size:
        raise RuntimeError(f"可执行文件大小异常（{size} 字节）")
    try:
        with open(path, "rb") as f:
            dos_hdr = f.read(64)
            if len(dos_hdr) < 64 or dos_hdr[:2] != b"MZ":
                raise RuntimeError("文件头不是有效的 Windows 可执行程序 (缺少 MZ 标识)")
            pe_offset = struct.unpack_from("<I", dos_hdr, 0x3C)[0]
            if pe_offset < 64 or pe_offset + 4 > size:
                raise RuntimeError("可执行文件 PE 偏移异常，文件可能已损坏")
            f.seek(pe_offset)
            if f.read(4) != b"PE\x00\x00":
                raise RuntimeError("可执行文件缺少有效 PE 签名，文件可能已损坏")
    except RuntimeError:
        raise
    except OSError as e:
        raise RuntimeError(f"读取可执行文件失败: {e}")


def detect_package_type(source, min_exe_size=1024):
    """严格区分 ZIP 与 EXE 更新包，拒绝后缀与内容不匹配的坏包。"""
    low = str(source or "").lower()
    if low.endswith(".zip"):
        if not zipfile.is_zipfile(source):
            raise RuntimeError("更新包为 .zip 后缀，但文件内容不是有效的 ZIP 压缩包")
        return "zip"
    if low.endswith(".exe"):
        if zipfile.is_zipfile(source):
            raise RuntimeError("更新包为 .exe 后缀，但文件内容实际为压缩包，已拒绝")
        validate_pe_executable(source, min_size=min_exe_size)
        return "exe"
    raise RuntimeError("不支持的更新包格式，仅支持 .zip 或 .exe")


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


def _extract_update_zip(zip_path, staging_dir, target_exe_name, cancel_flag=None, min_exe_size=1024):
    """Safely extract update zip into staging_dir and locate the package root containing target_exe_name."""
    _safe_remove(staging_dir)
    os.makedirs(staging_dir, exist_ok=True)
    abs_staging = os.path.abspath(staging_dir)
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            bad_member = zf.testzip()
            if bad_member is not None:
                raise RuntimeError(f"更新包损坏，CRC 校验失败: {bad_member}")
            infos = zf.infolist()
            if not infos:
                raise RuntimeError("更新压缩包为空")
            for member in infos:
                if cancel_flag is not None and cancel_flag.is_set():
                    raise RuntimeError("已取消安装。")
                rel = member.filename.replace("\\", "/")
                if not rel or rel.startswith("/") or ":" in rel.split("/")[0]:
                    raise RuntimeError(f"更新包包含非法路径: {member.filename}")
                # 拒绝 zip 内的符号链接，避免路径逃逸
                if (member.external_attr >> 16) & 0o170000 == 0o120000:
                    raise RuntimeError(f"更新包包含不支持的符号链接: {member.filename}")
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
                        while True:
                            if cancel_flag is not None and cancel_flag.is_set():
                                raise RuntimeError("已取消安装。")
                            chunk = src_f.read(1024 * 1024)
                            if not chunk:
                                break
                            dst_f.write(chunk)
    except Exception:
        _safe_remove(staging_dir)
        raise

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
    if not exe_in_pkg:
        _safe_remove(staging_dir)
        raise RuntimeError(f"更新包结构异常，未找到主程序 {target_exe_name}")
    try:
        validate_pe_executable(exe_in_pkg, min_size=min_exe_size)
    except Exception as e:
        _safe_remove(staging_dir)
        raise RuntimeError(f"更新包主程序校验失败：{e}")
    return package_root


def _rollback_update(state):
    """回滚已替换的文件，尽量完整恢复旧版本。"""
    if not state:
        return True
    ok = True
    kind = state.get("kind")
    if kind == "zip":
        for dst in state.get("installed") or []:
            try:
                _safe_remove(dst)
                if os.path.lexists(dst):
                    time.sleep(0.3)
                    _safe_remove(dst)
            except Exception:
                ok = False
        for dst, bak in reversed(state.get("backed_up") or []):
            try:
                if os.path.lexists(bak):
                    if os.path.lexists(dst):
                        _safe_remove(dst)
                    _replace_with_retry(bak, dst, timeout=15.0)
            except Exception:
                ok = False
                logging.exception("回滚恢复失败: %s", dst)
        if ok:
            _safe_remove(state.get("backup_dir"))
    elif kind == "exe":
        target = state.get("target")
        backup = state.get("backup_file")
        try:
            if backup and os.path.lexists(backup):
                if target and os.path.lexists(target):
                    _safe_remove(target)
                _replace_with_retry(backup, target, timeout=15.0)
        except Exception:
            ok = False
            logging.exception("单文件回滚恢复失败: %s", target)
        _safe_remove(state.get("staging_file"))
    _safe_remove(state.get("staging_dir"))
    return ok


def _commit_cleanup(state, source=None):
    """新版确认可用后清理临时目录、旧版备份与下载包。"""
    if state:
        _safe_remove(state.get("staging_dir"))
        _safe_remove(state.get("backup_dir"))
        _safe_remove(state.get("backup_file"))
        _safe_remove(state.get("staging_file"))
    if source:
        _safe_remove(source)


def verify_and_launch_target(target, verify_seconds=2.5):
    """启动新版本并在短暂窗口内确认进程未立即崩溃；启动失败时抛出异常触发回滚。"""
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        proc = subprocess.Popen(
            [target],
            cwd=os.path.dirname(target),
            close_fds=True,
            creationflags=flags,
        )
    except OSError as e:
        raise RuntimeError(f"无法启动新版本程序: {e}")

    deadline = time.time() + max(0.0, float(verify_seconds))
    while time.time() < deadline:
        rc = proc.poll()
        if rc is not None:
            if rc != 0:
                raise RuntimeError(f"新版本启动后立即退出（退出码 {rc}）")
            return proc
        time.sleep(0.1)
    rc = proc.poll()
    if rc is not None and rc != 0:
        raise RuntimeError(f"新版本启动后立即退出（退出码 {rc}）")
    return proc


def _apply_zip_update(source, target, pid, min_exe_size=1024):
    """Apply an onedir zip update to target's directory, keeping backup until caller confirms launch."""
    target_dir = os.path.dirname(target)
    target_exe_name = os.path.basename(target)
    staging_dir = os.path.join(target_dir, "_update_staging")
    backup_dir = os.path.join(target_dir, "_update_backup_old")

    package_root = _extract_update_zip(source, staging_dir, target_exe_name, min_exe_size=min_exe_size)
    logging.info("更新包解压并校验完成: package_root=%s", package_root)

    wait_for_pid(pid, timeout=60)
    if not wait_until_writable(target, timeout=120):
        _safe_remove(staging_dir)
        raise RuntimeError("等待 Capture.exe 退出超时")

    _safe_remove(backup_dir)
    os.makedirs(backup_dir, exist_ok=True)

    backed_up = []
    installed = []
    state = {
        "kind": "zip",
        "target": target,
        "target_dir": target_dir,
        "staging_dir": staging_dir,
        "backup_dir": backup_dir,
        "backed_up": backed_up,
        "installed": installed,
    }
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
        _rollback_update(state)
        raise

    _safe_remove(staging_dir)
    logging.info("目录版替换完成（保留旧版备份等待启动校验）")
    return state


def _apply_exe_update(source, target, pid, expected_sha256, min_exe_size=1024):
    """Apply a legacy single-file exe update, keeping backup until caller confirms launch."""
    validate_pe_executable(source, min_size=min_exe_size)
    backup = target + ".old"
    staging = target + ".new"

    wait_for_pid(pid, timeout=60)
    if not wait_until_writable(target, timeout=120):
        raise RuntimeError("等待 Capture.exe 退出超时")

    _safe_remove(backup)
    _safe_remove(staging)
    if os.path.exists(target):
        _replace_with_retry(target, backup, timeout=30.0)
        logging.info("已备份旧版本: %s", backup)

    state = {
        "kind": "exe",
        "target": target,
        "backup_file": backup,
        "staging_file": staging,
    }
    try:
        shutil.copy2(source, staging)
        if sha256_file(staging) != expected_sha256.lower():
            raise RuntimeError("复制后的文件校验失败")
        validate_pe_executable(staging, min_size=min_exe_size)
        _replace_with_retry(staging, target, timeout=15.0)
    except Exception:
        _rollback_update(state)
        raise

    logging.info("单文件替换完成（保留旧版备份等待启动校验）")
    return state


def apply_update(source, target, expected_sha256, pid=0, restart=False, verify_seconds=2.5, min_exe_size=1024):
    """执行完整校验、备份替换、启动确认及失败自动回滚。"""
    source = os.path.abspath(source)
    target = os.path.abspath(target)

    if not os.path.isfile(source):
        raise RuntimeError("更新文件不存在")
    expected_sha = str(expected_sha256 or "").lower().replace("sha256:", "").strip()
    if not is_valid_sha256(expected_sha):
        raise RuntimeError("缺少有效的更新包 SHA256 摘要，为确保安全已停止更新。")
    actual_sha = sha256_file(source)
    if actual_sha != expected_sha:
        raise RuntimeError("更新文件 SHA256 校验失败，文件可能已损坏或被篡改")

    pkg_type = detect_package_type(source, min_exe_size=min_exe_size)
    if pkg_type == "zip":
        state = _apply_zip_update(source, target, pid, min_exe_size=min_exe_size)
    else:
        state = _apply_exe_update(source, target, pid, expected_sha, min_exe_size=min_exe_size)

    if restart:
        logging.info("替换完成，正在启动并验证新版本")
        try:
            verify_and_launch_target(target, verify_seconds=verify_seconds)
        except Exception as launch_err:
            logging.error("新版本启动验证失败，开始自动回滚: %s", launch_err)
            rolled_back = _rollback_update(state)
            if rolled_back:
                raise RuntimeError(f"新版本启动失败（{launch_err}），已自动回滚到原有可用版本。")
            raise RuntimeError(f"新版本启动失败（{launch_err}），自动回滚未完全成功，旧版备份仍保留在安装目录。")

    _commit_cleanup(state, source=source)
    logging.info("更新验证成功并已清理备份")
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--pid", type=int, default=0)
    parser.add_argument("--source", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--sha256", default="")
    parser.add_argument("--log", default="")
    parser.add_argument("--restart", action="store_true")
    parser.add_argument("--verify-seconds", type=float, default=2.5)
    parser.add_argument("--no-ui", action="store_true")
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

    logging.info("更新开始: source=%s target=%s pid=%s", args.source, args.target, args.pid)
    try:
        apply_update(
            args.source,
            args.target,
            args.sha256,
            pid=args.pid,
            restart=args.restart,
            verify_seconds=args.verify_seconds,
        )
        return 0
    except Exception as e:
        logging.exception("更新失败: %s", e)
        if not args.no_ui:
            show_error(f"{e}\n\n可以到 GitHub Releases 页面手动下载最新版本。")
        return 1


if __name__ == "__main__":
    sys.exit(main())
