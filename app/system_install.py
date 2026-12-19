"""Windows permanent installation (`%LOCALAPPDATA%\\Programs\\AIconomy`), zero-subprocess `.lnk` shortcuts, and tray autostart."""
from __future__ import annotations

import contextlib
import ctypes
from ctypes import wintypes
import os
import pathlib
import shutil
import struct
import subprocess
import sys
import uuid

import psutil

from .host_apps import clean_desktop_launch_env

if os.name == "nt":
    import winreg
else:
    winreg = None  # type: ignore[assignment]

RUN_REG_SUBKEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_REG_VALUE_NAME = "AIconomy"

# Standard Windows KnownFolder GUIDs (handles redirected folders such as D:\Windows Klasörleri\Desktop)
FOLDERID_DESKTOP = "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}"
FOLDERID_PROGRAMS = "{A77F5D77-2E2B-44C3-A6A2-ABA601054A51}"
FOLDERID_DOWNLOADS = "{374DE290-123F-4565-9164-39C4925E467B}"

# [MS-SHLLINK] ShellLinkHeader constants
_LNK_HEADER_SIZE = 0x0000004C
_CLSID_SHELL_LINK = bytes.fromhex("0114020000000000c000000000000046")
_LF_HAS_TARGET_IDLIST = 0x00000001
_LF_HAS_NAME = 0x00000004
_LF_HAS_RELATIVE_PATH = 0x00000008
_LF_HAS_WORKING_DIR = 0x00000010
_LF_HAS_ARGUMENTS = 0x00000020
_LF_HAS_ICON_LOCATION = 0x00000040
_LF_IS_UNICODE = 0x00000080
_LF_FORCE_NO_LINKINFO = 0x00000100
_FILE_ATTRIBUTE_ARCHIVE = 0x00000020
_SW_SHOWNORMAL = 1


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _guid_from_str(guid_str: str) -> _GUID:
    u = uuid.UUID(guid_str)
    b = u.bytes_le
    d1, d2, d3 = struct.unpack("<IHH", b[:8])
    d4 = (ctypes.c_ubyte * 8)(*b[8:])
    return _GUID(d1, d2, d3, d4)


def get_windows_known_folder(folder_guid: str, fallback: pathlib.Path) -> pathlib.Path:
    """Resolve a Windows KnownFolder dynamically via `SHGetKnownFolderPath` (supports redirected drives/locales)."""
    if os.name != "nt":
        return fallback
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        ole32 = ctypes.WinDLL("ole32", use_last_error=True)
        shell32.SHGetKnownFolderPath.argtypes = [
            ctypes.POINTER(_GUID),
            wintypes.DWORD,
            wintypes.HANDLE,
            ctypes.POINTER(ctypes.c_wchar_p),
        ]
        shell32.SHGetKnownFolderPath.restype = ctypes.c_long
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ole32.CoTaskMemFree.restype = None

        guid = _guid_from_str(folder_guid)
        out_ptr = ctypes.c_wchar_p()
        hr = shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(out_ptr))
        if hr == 0 and out_ptr.value:
            resolved = pathlib.Path(out_ptr.value)
            ole32.CoTaskMemFree(out_ptr)
            return resolved
        if out_ptr:
            ole32.CoTaskMemFree(out_ptr)
    except Exception:
        pass
    return fallback


def get_desktop_dir() -> pathlib.Path:
    return get_windows_known_folder(FOLDERID_DESKTOP, pathlib.Path.home() / "Desktop")


def get_start_menu_programs_dir() -> pathlib.Path:
    roaming = pathlib.Path(os.environ.get("APPDATA") or (pathlib.Path.home() / "AppData" / "Roaming"))
    fallback = roaming / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    return get_windows_known_folder(FOLDERID_PROGRAMS, fallback)


def get_downloads_dir() -> pathlib.Path:
    return get_windows_known_folder(FOLDERID_DOWNLOADS, pathlib.Path.home() / "Downloads")


def get_permanent_install_exe(localappdata_dir: pathlib.Path | None = None) -> pathlib.Path:
    """Return standard per-user Windows install path `%LOCALAPPDATA%\\Programs\\AIconomy\\AIconomy.exe`."""
    base = localappdata_dir or pathlib.Path(
        os.environ.get("LOCALAPPDATA") or (pathlib.Path.home() / "AppData" / "Local")
    )
    return base / "Programs" / "AIconomy" / "AIconomy.exe"


def resolve_current_app_exe() -> pathlib.Path:
    if getattr(sys, "frozen", False):
        return pathlib.Path(sys.executable).resolve()
    return (pathlib.Path(__file__).resolve().parent.parent / "main.py").resolve()


def is_running_from_permanent_install(
    exe_path: pathlib.Path | None = None,
    *,
    localappdata_dir: pathlib.Path | None = None,
) -> bool:
    """Return True when the active executable runs from `%LOCALAPPDATA%\\Programs\\AIconomy` or `Program Files`."""
    cur = (exe_path or (pathlib.Path(sys.executable) if getattr(sys, "frozen", False) else None))
    if cur is None:
        return False
    try:
        cur_norm = os.path.normcase(str(cur.resolve()))
    except OSError:
        cur_norm = os.path.normcase(str(cur))

    perm_dir = get_permanent_install_exe(localappdata_dir=localappdata_dir).parent
    allowed_roots = [perm_dir]
    for env_k in ("ProgramFiles", "ProgramFiles(x86)"):
        pf = os.environ.get(env_k, "").strip()
        if pf:
            allowed_roots.append(pathlib.Path(pf))

    for root in allowed_roots:
        try:
            r_norm = os.path.normcase(str(root.resolve()))
        except OSError:
            r_norm = os.path.normcase(str(root))
        if cur_norm == r_norm or cur_norm.startswith(r_norm.rstrip("\\/") + os.sep):
            return True
    return False


def is_running_from_volatile_folder(
    exe_path: pathlib.Path | None = None,
    *,
    localappdata_dir: pathlib.Path | None = None,
) -> bool:
    """Return True when the active `.exe` runs from `Downloads` or `Temp` (and is not in the permanent install dir)."""
    if is_running_from_permanent_install(exe_path, localappdata_dir=localappdata_dir):
        return False
    cur = exe_path or (pathlib.Path(sys.executable) if getattr(sys, "frozen", False) else None)
    if cur is None:
        return False
    try:
        cur_norm = os.path.normcase(str(cur.resolve()))
    except OSError:
        cur_norm = os.path.normcase(str(cur))

    volatile_dirs = [
        get_downloads_dir(),
        pathlib.Path.home() / "Downloads",
        pathlib.Path(os.environ.get("TEMP") or (pathlib.Path.home() / "AppData" / "Local" / "Temp")),
    ]
    for vd in volatile_dirs:
        try:
            v_norm = os.path.normcase(str(vd.resolve()))
        except OSError:
            v_norm = os.path.normcase(str(vd))
        if cur_norm.startswith(v_norm.rstrip("\\/") + os.sep):
            return True
    return "\\downloads\\" in cur_norm or "\\temp\\" in cur_norm


def _build_pidl_bytes(target_path: pathlib.Path) -> bytes:
    """Build Win32 `ITEMIDLIST` bytes via `shell32.ILCreateFromPathW` in-process (zero child processes)."""
    if os.name != "nt":
        return b""
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.ILCreateFromPathW.argtypes = [wintypes.LPCWSTR]
        shell32.ILCreateFromPathW.restype = ctypes.c_void_p
        shell32.ILGetSize.argtypes = [ctypes.c_void_p]
        shell32.ILGetSize.restype = wintypes.UINT
        shell32.ILFree.argtypes = [ctypes.c_void_p]
        shell32.ILFree.restype = None

        pidl = shell32.ILCreateFromPathW(str(target_path))
        if not pidl:
            return b""
        try:
            sz = int(shell32.ILGetSize(pidl))
            return ctypes.string_at(pidl, sz) if sz > 0 else b""
        finally:
            shell32.ILFree(pidl)
    except Exception:
        return b""


def _pack_lnk_unicode_str(text: str) -> bytes:
    return struct.pack("<H", len(text)) + text.encode("utf-16-le")


def create_windows_shortcut(
    lnk_path: pathlib.Path,
    target_path: pathlib.Path,
    *,
    arguments: str = "",
    working_dir: pathlib.Path | None = None,
    description: str = "AIconomy - MCP & Token Control Center",
    icon_path: pathlib.Path | None = None,
) -> pathlib.Path:
    """Write a standards-compliant `[MS-SHLLINK]` `.lnk` file directly in Python (zero PowerShell/wscript spawns)."""
    target_abs = target_path.resolve()
    work_abs = (working_dir or target_abs.parent).resolve()
    icon_abs = (icon_path or target_abs).resolve()

    lnk_path.parent.mkdir(parents=True, exist_ok=True)
    rel_str = ""
    with contextlib.suppress(ValueError, OSError):
        rel_str = os.path.relpath(str(target_abs), str(lnk_path.parent.resolve()))

    idlist_bytes = _build_pidl_bytes(target_abs)
    flags = _LF_IS_UNICODE | _LF_FORCE_NO_LINKINFO
    if idlist_bytes:
        flags |= _LF_HAS_TARGET_IDLIST
    if description:
        flags |= _LF_HAS_NAME
    if rel_str:
        flags |= _LF_HAS_RELATIVE_PATH
    work_str = str(work_abs)
    if work_str:
        flags |= _LF_HAS_WORKING_DIR
    if arguments:
        flags |= _LF_HAS_ARGUMENTS
    icon_str = str(icon_abs)
    if icon_str:
        flags |= _LF_HAS_ICON_LOCATION

    file_size = 0
    with contextlib.suppress(OSError):
        if target_abs.is_file():
            file_size = int(target_abs.stat().st_size) & 0xFFFFFFFF

    header = struct.pack(
        "<I16sIIQQQIIiHHII",
        _LNK_HEADER_SIZE,
        _CLSID_SHELL_LINK,
        flags,
        _FILE_ATTRIBUTE_ARCHIVE,
        0,
        0,
        0,
        file_size,
        0,
        _SW_SHOWNORMAL,
        0,
        0,
        0,
        0,
    )
    chunks: list[bytes] = [header]
    if idlist_bytes:
        chunks.append(struct.pack("<H", len(idlist_bytes)) + idlist_bytes)
    if description:
        chunks.append(_pack_lnk_unicode_str(description))
    if rel_str:
        chunks.append(_pack_lnk_unicode_str(rel_str))
    if work_str:
        chunks.append(_pack_lnk_unicode_str(work_str))
    if arguments:
        chunks.append(_pack_lnk_unicode_str(arguments))
    if icon_str:
        chunks.append(_pack_lnk_unicode_str(icon_str))
    chunks.append(struct.pack("<I", 0))  # Terminal ExtraData block

    payload = b"".join(chunks)
    tmp_lnk = lnk_path.with_name(f".{lnk_path.name}.{os.getpid()}.tmp")
    try:
        tmp_lnk.write_bytes(payload)
        os.replace(tmp_lnk, lnk_path)
    finally:
        with contextlib.suppress(OSError):
            if tmp_lnk.exists():
                tmp_lnk.unlink()
    return lnk_path


def create_app_shortcuts(
    target_exe: pathlib.Path,
    *,
    start_menu_dir: pathlib.Path | None = None,
    desktop_dir: pathlib.Path | None = None,
    create_start_menu: bool = True,
    create_desktop: bool = True,
    lang: str = "en",
) -> tuple[bool, list[pathlib.Path], str]:
    """Create Start Menu and/or Desktop `.lnk` shortcuts pointing to `target_exe`."""
    is_tr = lang == "tr"
    created: list[pathlib.Path] = []
    try:
        if create_start_menu:
            sm_dir = start_menu_dir or get_start_menu_programs_dir()
            created.append(create_windows_shortcut(sm_dir / "AIconomy.lnk", target_exe))
        if create_desktop:
            dk_dir = desktop_dir or get_desktop_dir()
            created.append(create_windows_shortcut(dk_dir / "AIconomy.lnk", target_exe))
    except Exception as exc:
        msg = f"Kısayol oluşturulamadı: {exc}" if is_tr else f"Failed to create shortcut: {exc}"
        return False, created, msg

    locs = ", ".join(str(p) for p in created)
    msg = (
        f"Kısayollar oluşturuldu: {locs}"
        if is_tr
        else f"Shortcuts created: {locs}"
    )
    return True, created, msg


def build_autostart_command(
    exe_path: pathlib.Path | None = None,
    *,
    localappdata_dir: pathlib.Path | None = None,
) -> str:
    """Build the `HKCU\\...\\Run` command line launching AIconomy minimized in the system tray."""
    if exe_path is not None:
        return f'"{exe_path.resolve()}" --start-in-tray'
    perm_exe = get_permanent_install_exe(localappdata_dir=localappdata_dir)
    if perm_exe.is_file():
        return f'"{perm_exe.resolve()}" --start-in-tray'
    if getattr(sys, "frozen", False):
        return f'"{pathlib.Path(sys.executable).resolve()}" --start-in-tray'
    py_exe = pathlib.Path(sys.executable).resolve()
    pyw = py_exe.with_name("pythonw.exe")
    runner = pyw if pyw.is_file() else py_exe
    main_script = (pathlib.Path(__file__).resolve().parent.parent / "main.py").resolve()
    return f'"{runner}" "{main_script}" --start-in-tray'


def is_windows_autostart_enabled() -> bool:
    """Return True if `HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run\\AIconomy` is configured."""
    if os.name != "nt" or winreg is None:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_SUBKEY, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, RUN_REG_VALUE_NAME)
            return bool(str(val or "").strip())
    except OSError:
        return False


def set_windows_autostart_enabled(
    enabled: bool,
    *,
    exe_path: pathlib.Path | None = None,
    localappdata_dir: pathlib.Path | None = None,
    lang: str = "en",
) -> tuple[bool, str]:
    """Enable or disable `HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run\\AIconomy` (`--start-in-tray`)."""
    is_tr = lang == "tr"
    if os.name != "nt" or winreg is None:
        msg = "Windows kayıt defteri yalnızca Windows'ta desteklenir." if is_tr else "Windows registry autostart is only supported on Windows."
        return False, msg
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_REG_SUBKEY, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                cmd = build_autostart_command(exe_path=exe_path, localappdata_dir=localappdata_dir)
                winreg.SetValueEx(key, RUN_REG_VALUE_NAME, 0, winreg.REG_SZ, cmd)
                msg = (
                    "Windows açılışında sistem tepsisinde otomatik başlatma etkinleştirildi."
                    if is_tr
                    else "Enabled automatic launch in system tray on Windows startup."
                )
                return True, msg
            with contextlib.suppress(FileNotFoundError, OSError):
                winreg.DeleteValue(key, RUN_REG_VALUE_NAME)
            msg = (
                "Windows açılışında otomatik başlatma kapatıldı."
                if is_tr
                else "Disabled automatic launch on Windows startup."
            )
            return True, msg
    except OSError as exc:
        msg = f"Oto-başlatma ayarı güncellenemedi: {exc}" if is_tr else f"Failed to update Windows startup setting: {exc}"
        return False, msg


def install_app_to_local_programs(
    *,
    source_exe: pathlib.Path | None = None,
    localappdata_dir: pathlib.Path | None = None,
    start_menu_dir: pathlib.Path | None = None,
    desktop_dir: pathlib.Path | None = None,
    create_start_menu: bool = True,
    create_desktop: bool = True,
    relaunch_installed: bool = False,
    lang: str = "en",
) -> tuple[bool, pathlib.Path, str]:
    """Atomically install `AIconomy.exe` to `%LOCALAPPDATA%\\Programs\\AIconomy\\AIconomy.exe` and create shortcuts."""
    is_tr = lang == "tr"
    src = source_exe or (pathlib.Path(sys.executable).resolve() if getattr(sys, "frozen", False) else None)
    dest = get_permanent_install_exe(localappdata_dir=localappdata_dir)

    if src is None or not src.is_file() or src.suffix.lower() != ".exe":
        msg = (
            "Kalıcı kurulum yalnızca derlenmiş AIconomy.exe üzerinden çalıştırılabilir."
            if is_tr
            else "Permanent installation requires running from a compiled AIconomy.exe binary."
        )
        return False, dest, msg

    try:
        src_resolved = src.resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest_resolved = dest.resolve()

        if src_resolved != dest_resolved:
            tmp_dest = dest.with_name(f".{dest.name}.{os.getpid()}.tmp")
            try:
                shutil.copy2(src_resolved, tmp_dest)
                os.replace(tmp_dest, dest)
            finally:
                with contextlib.suppress(OSError):
                    if tmp_dest.exists():
                        tmp_dest.unlink()

        create_app_shortcuts(
            dest,
            start_menu_dir=start_menu_dir,
            desktop_dir=desktop_dir,
            create_start_menu=create_start_menu,
            create_desktop=create_desktop,
            lang=lang,
        )

        # Keep HKCU Run pointing to the permanent executable if autostart is already enabled
        if is_windows_autostart_enabled():
            set_windows_autostart_enabled(True, exe_path=dest, localappdata_dir=localappdata_dir, lang=lang)

        if relaunch_installed and src_resolved != dest_resolved:
            boot_pid = 0
            ppid = os.getppid()
            if ppid > 0 and ppid != os.getpid():
                with contextlib.suppress(Exception):
                    if psutil.Process(ppid).name().lower() == src_resolved.name.lower():
                        boot_pid = ppid
            clean_env = clean_desktop_launch_env()
            clean_env["AICONOMY_PARENT_PID"] = str(os.getpid())
            if boot_pid:
                clean_env["AICONOMY_BOOT_PID"] = str(boot_pid)
            subprocess.Popen(
                [str(dest), "--post-update-relaunch"],
                cwd=str(dest.parent),
                env=clean_env,
                creationflags=0,
                close_fds=True,
            )

        msg = (
            f"AIconomy kalıcı olarak kuruldu ve kısayollar oluşturuldu: {dest}"
            if is_tr
            else f"Installed AIconomy permanently and created shortcuts: {dest}"
        )
        return True, dest, msg
    except Exception as exc:
        msg = f"Kalıcı kurulum başarısız: {exc}" if is_tr else f"Permanent installation failed: {exc}"
        return False, dest, msg
