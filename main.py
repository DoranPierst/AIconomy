"""AIconomy — single-instance desktop launcher.

* Single instance: the first instance owns a named mutex and a QLocalServer. A second launch
  connects to that server, asks the running window to come to the front and exits. This does
  not depend on the (localized) window title, so it works in every UI language.
* Data folder: user data lives in %LOCALAPPDATA%\\AIconomy\\data so the app also works when the
  .exe is placed in a read-only location (e.g. Program Files). Data from the legacy
  "<exe folder>\\data" location is copied over once. Create an empty "portable.txt" next to the
  .exe to keep using the legacy folder.
"""
from __future__ import annotations

import sys

# Ultra-fast pre-Qt RAM secret bridge for stdio MCP servers
if len(sys.argv) >= 3 and sys.argv[1] == "--mcp-exec":
    try:
        import pyi_splash  # type: ignore[import-not-found]

        pyi_splash.close()
    except Exception:
        pass
    from app.mcp_bridge import run_mcp_exec_cli

    raise SystemExit(run_mcp_exec_cli(sys.argv[2:]))

import base64
import contextlib
import ctypes
from ctypes import wintypes
import json
import os
import pathlib
import shutil
import time

import psutil
from typing import TYPE_CHECKING
from PySide6.QtCore import QTimer
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication

if TYPE_CHECKING:
    from app.ui.main_window import MainWindow

APP_USER_MODEL_ID = "DoranPierst.AIconomy.App"
_SESSION_SUFFIX = (os.environ.get("USERNAME") or "user").replace(" ", "_")
MUTEX_NAME = f"Local\\AIconomy.SingleInstance.{_SESSION_SUFFIX}"
SERVER_NAME = (os.environ.get("AICONOMY_PIPE_NAME") or "").strip() or f"AIconomy.SingleInstance.{_SESSION_SUFFIX}"
LEGACY_MUTEX_NAME = "Local\\AIAracMerkeziPySide6Mutex"
# Strictly pre-rename legacy binaries ONLY — never terminate a running modern AIconomy.exe!
LEGACY_EXE_NAMES = ("ai-arac-merkezi.exe",)
_TRUSTED_GUI_PATH = os.environ.get("PATH", "")


def _win32_kernel32() -> ctypes.WinDLL:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateMutexW.restype = wintypes.HANDLE
    k32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    k32.OpenMutexW.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.GetNamedPipeClientProcessId.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG)]
    k32.GetNamedPipeClientProcessId.restype = wintypes.BOOL
    return k32


def _app_root_dir() -> pathlib.Path:
    if getattr(sys, "frozen", False):
        return pathlib.Path(sys.executable).resolve().parent
    return pathlib.Path(__file__).resolve().parent


def _wait_for_relaunch_parent_pids(max_wait_s: float = 30.0) -> None:
    """Wait for exiting pre-update Python & PyInstaller bootloader PIDs passed via clean relaunch env."""
    wait_pids: set[int] = set()
    self_pids = {os.getpid(), os.getppid()}
    for env_key in ("AICONOMY_PARENT_PID", "AICONOMY_BOOT_PID", "AICONOMY_CUR_EXE", "AICONOMY_NEW_EXE", "AICONOMY_OLD_EXE", "AICONOMY_WORK_DIR"):
        raw = (os.environ.pop(env_key, "") or "").strip()
        if env_key in ("AICONOMY_PARENT_PID", "AICONOMY_BOOT_PID") and raw.isdigit():
            pid_val = int(raw)
            if pid_val > 0 and pid_val not in self_pids:
                wait_pids.add(pid_val)
    if not wait_pids:
        return
    deadline = time.monotonic() + max(0.5, float(max_wait_s))
    while time.monotonic() < deadline:
        alive = {p for p in wait_pids if psutil.pid_exists(p)}
        if not alive:
            break
        wait_pids = alive
        time.sleep(0.12)


def _cleanup_old_exe_swap(retry_attempts: int = 1) -> None:
    """Remove leftover ``AIconomy.exe.old`` files left behind after an atomic NTFS self-update swap."""
    if not getattr(sys, "frozen", False):
        return
    cur_exe = pathlib.Path(sys.executable).resolve()
    targets = [cur_exe.with_suffix(".exe.old"), *cur_exe.parent.glob(f"{cur_exe.name}.*.old")]
    for attempt in range(max(1, int(retry_attempts))):
        remaining: list[pathlib.Path] = []
        for cand in targets:
            try:
                if cand.is_file():
                    cand.unlink(missing_ok=True)
            except OSError:
                remaining.append(cand)
        if not remaining:
            break
        targets = remaining
        if attempt + 1 < retry_attempts:
            time.sleep(0.12)


def resolve_data_dir(root_dir: pathlib.Path) -> pathlib.Path:
    legacy_dir = root_dir / "data"
    if (root_dir / "portable.txt").is_file():
        legacy_dir.mkdir(parents=True, exist_ok=True)
        return legacy_dir

    base = os.environ.get("LOCALAPPDATA") or str(pathlib.Path.home() / "AppData" / "Local")
    data_dir = pathlib.Path(base) / "AIconomy" / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    # One-time migration: copy (not move) legacy files so the old folder stays as a backup.
    has_data = any(data_dir.iterdir())
    if not has_data and legacy_dir.is_dir():
        for item in legacy_dir.iterdir():
            try:
                if item.is_file():
                    shutil.copy2(item, data_dir / item.name)
                elif item.is_dir():
                    shutil.copytree(item, data_dir / item.name, dirs_exist_ok=True)
            except OSError:
                continue
    return data_dir


def _is_bootloader_splash_alive() -> bool:
    if not getattr(sys, "frozen", False):
        return False
    try:
        import pyi_splash  # type: ignore[import-not-found]

        return bool(pyi_splash.is_alive())
    except Exception:
        return False


def _close_bootloader_splash() -> None:
    if not getattr(sys, "frozen", False):
        return
    try:
        import pyi_splash  # type: ignore[import-not-found]

        if pyi_splash.is_alive():
            pyi_splash.close()
    except Exception:
        pass


def _activate_running_instance(timeout_ms: int = 1200) -> bool:
    """Asks an already running instance to show its window. Returns True on success."""
    sock = QLocalSocket()
    sock.connectToServer(SERVER_NAME)
    if not sock.waitForConnected(timeout_ms):
        return False
    sock.write(b"activate\n")
    sock.flush()
    sock.waitForBytesWritten(500)
    sock.disconnectFromServer()
    return True


def _acquire_single_instance_mutex(kernel32: ctypes.WinDLL, *, is_relaunch: bool = False) -> tuple[int, bool]:
    """Acquire named Win32 single-instance mutex with bounded retry for post-update/shutdown races."""
    mutex = int(kernel32.CreateMutexW(None, False, MUTEX_NAME) or 0)
    last_err = ctypes.get_last_error()
    if last_err != 183:  # Not ERROR_ALREADY_EXISTS
        legacy = kernel32.OpenMutexW(0x00100000, False, LEGACY_MUTEX_NAME)  # SYNCHRONIZE
        if legacy:
            kernel32.CloseHandle(legacy)
            _terminate_stale_instances()
        return mutex, True

    if not is_relaunch and _activate_running_instance(timeout_ms=1200):
        if mutex:
            kernel32.CloseHandle(mutex)
        return 0, False

    if _terminate_stale_instances() > 0:
        return mutex, True

    # Previous instance may be mid-shutdown (QLocalServer closed, mutex about to release).
    # Close our duplicate handle BEFORE sleeping so Windows destroys the named mutex as soon as the exiting instance closes its handle.
    max_attempts = 100 if is_relaunch else 8
    sleep_s = 0.15 if is_relaunch else 0.25
    for _ in range(max_attempts):
        if mutex:
            kernel32.CloseHandle(mutex)
            mutex = 0
        time.sleep(sleep_s)
        mutex = int(kernel32.CreateMutexW(None, False, MUTEX_NAME) or 0)
        last_err = ctypes.get_last_error()
        if last_err != 183:
            return mutex, True
        if not is_relaunch and _activate_running_instance(timeout_ms=350):
            if mutex:
                kernel32.CloseHandle(mutex)
            return 0, False

    if _activate_running_instance(timeout_ms=800):
        if mutex:
            kernel32.CloseHandle(mutex)
        return 0, False
    if mutex:
        kernel32.CloseHandle(mutex)
    return 0, False


def _terminate_stale_instances() -> int:
    """Close pre-1.3.4 legacy builds that hold the old mutex without an activation server."""
    self_pids = {os.getpid(), os.getppid()}
    stale: list[psutil.Process] = []
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            if proc.info.get("pid") in self_pids:
                continue
            if (proc.info.get("name") or "").lower() in LEGACY_EXE_NAMES:
                proc.terminate()
                stale.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    if stale:
        psutil.wait_procs(stale, timeout=2.0)
    return len(stale)


def _bring_to_front(win: MainWindow) -> None:
    win.showNormal()
    win.raise_()
    win.activateWindow()


def _is_trusted_bridge_peer(conn: QLocalSocket, data_dir: pathlib.Path) -> bool:
    """Verify via Win32 kernel ``GetNamedPipeClientProcessId`` and binary SHA-256 that the caller is authentic."""
    if os.name != "nt":
        return False
    try:
        desc = int(conn.socketDescriptor())
        if desc <= 0:
            return False
        k32 = _win32_kernel32()
        client_pid = wintypes.ULONG(0)
        ok = k32.GetNamedPipeClientProcessId(
            wintypes.HANDLE(desc),
            ctypes.byref(client_pid),
        )
        if not ok or not client_pid.value:
            return False
        pid = int(client_pid.value)
        if pid == os.getpid():
            return True

        from app.mcp_bridge import BRIDGE_EXE_NAME, verify_bridge_binary_hash

        peer = psutil.Process(pid)
        peer_exe = pathlib.Path(peer.exe()).resolve()
        self_exe = pathlib.Path(sys.executable).resolve()
        bridge_exe = (data_dir / "bin" / BRIDGE_EXE_NAME).resolve()

        if peer_exe == bridge_exe:
            return verify_bridge_binary_hash(peer_exe, data_dir)
        if peer_exe == self_exe:
            if getattr(sys, "frozen", False):
                return True
            cmdline = [str(x) for x in (peer.cmdline() or [])]
            if "--mcp-exec" not in cmdline or len(cmdline) < 2:
                return False
            expected_script = pathlib.Path(__file__).resolve()
            for arg in cmdline[1 : cmdline.index("--mcp-exec")]:
                with contextlib.suppress(OSError):
                    if pathlib.Path(arg).resolve() == expected_script:
                        return True
            return False
    except Exception:
        return False
    return False


def _tool_requires_vault_unlock(t_obj: object) -> bool:
    from app.oauth import get_tool_auth_mode
    from app.security import contains_embedded_secret

    if get_tool_auth_mode(t_obj) == "oauth":  # type: ignore[arg-type]
        return False
    vk = str(getattr(t_obj, "vault_key_name", "") or "").strip()
    pv = str(getattr(t_obj, "param_value", "") or "").strip()
    return bool(vk or contains_embedded_secret(pv))


def _authorize_bridge_tool_request(
    conn: QLocalSocket,
    raw_payload: str,
    win: MainWindow,
    data_dir: pathlib.Path,
    require_dir_binding: bool,
) -> tuple[str, object | None]:
    """Validate kernel peer identity, exact data_dir match, running runtime, enabled tool, and vault lock."""
    if not _is_trusted_bridge_peer(conn, data_dir):
        return "DENIED", None

    if "|" in raw_payload:
        req_tid, dir_b64 = raw_payload.split("|", 1)
        req_tid = req_tid.strip()
        try:
            decoded_dir = base64.b64decode(dir_b64.strip().encode("ascii")).decode("utf-8")
            if pathlib.Path(decoded_dir).resolve() != data_dir.resolve():
                return "DENIED", None
        except Exception:
            return "DENIED", None
    elif require_dir_binding:
        return "DENIED", None
    else:
        req_tid = raw_payload.strip()

    if not (win.runtime_started and getattr(win, "_runtime_state", "") == "running"):
        return "DENIED", None

    t_obj = next(
        (t for t in win.tools if t.id == req_tid and getattr(t, "in_workspace", True) and t.enabled),
        None,
    )
    if t_obj is None:
        return "DENIED", None
    if win.vault.is_locked() and _tool_requires_vault_unlock(t_obj):
        return "LOCKED", None
    return "OK", t_obj


def handle_ipc_message(
    msg: bytes,
    conn: QLocalSocket,
    win: MainWindow,
    data_dir: pathlib.Path,
) -> tuple[bytes | None, bool]:
    """Process a single local pipe frame and return ``(optional_reply_bytes, should_activate_window)``."""
    clean = msg.strip()
    if not clean:
        return None, False

    if clean == b"activate":
        return b"OK\n", True

    # Never expose raw Master Passphrase PBKDF2 entropy or raw standalone secrets over IPC!
    if clean == b"request_entropy" or clean.startswith(b"resolve_secret:"):
        return b"DENIED\n", False

    if clean.startswith(b"resolve_launch:"):
        from app.mcp_config import build_effective_stdio_spec
        from app.oauth import OAUTH_TOOL_SPECS, get_tool_auth_mode
        from app.security import resolve_executable_no_cwd

        raw_arg = clean.split(b":", 1)[1].decode("ascii", errors="ignore").strip()
        status, t_obj = _authorize_bridge_tool_request(conn, raw_arg, win, data_dir, require_dir_binding=True)
        if status != "OK" or t_obj is None:
            return f"{status}\n".encode("ascii"), False

        tid = str(getattr(t_obj, "id", ""))
        is_oauth = get_tool_auth_mode(t_obj) == "oauth"  # type: ignore[arg-type]
        ospec = OAUTH_TOOL_SPECS.get(tid) if is_oauth else None
        use_deferred_cli_oauth = bool(
            is_oauth and ospec is not None and ospec.kind == "cli_login" and ospec.token_args
        )

        spec = build_effective_stdio_spec(
            t_obj,  # type: ignore[arg-type]
            win.vault,
            wrap_windows_npx=False,
            defer_cli_oauth=use_deferred_cli_oauth,
        )
        if spec is None:
            return b"DENIED\n", False
        cmd, args, env = spec
        resolved_cmd = resolve_executable_no_cwd(cmd, path_env=_TRUSTED_GUI_PATH)
        launch_doc: dict[str, object] = {
            "name": getattr(t_obj, "name", ""),
            "cmd": resolved_cmd,
            "args": args,
            "env": env,
            "vault_key": getattr(t_obj, "vault_key_name", ""),
        }
        if use_deferred_cli_oauth and ospec is not None:
            launch_doc.update(
                {
                    "oauth_mode": True,
                    "oauth_cli_bin": resolve_executable_no_cwd(ospec.cli_binary, path_env=_TRUSTED_GUI_PATH),
                    "oauth_token_args": list(ospec.token_args),
                    "vault_required": bool(getattr(t_obj, "vault_key_required", False)),
                    "secret_arg_flag": "",
                    "secret_env_var": str(getattr(t_obj, "vault_key_name", "") or ""),
                }
            )
        b64 = base64.b64encode(json.dumps(launch_doc, ensure_ascii=False).encode("utf-8")).decode("ascii")
        return f"LAUNCH:{b64}\n".encode("ascii"), False

    return b"DENIED\n", False


def main() -> int:
    is_relaunch = "--post-update-relaunch" in sys.argv[1:]
    start_in_tray = "--start-in-tray" in sys.argv[1:]
    if is_relaunch:
        _wait_for_relaunch_parent_pids()
    _cleanup_old_exe_swap(retry_attempts=15 if is_relaunch else 1)
    if os.name == "nt":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
        except Exception:
            pass

    qt_argv = [
        sys.argv[0],
        *[a for a in sys.argv[1:] if a not in ("--post-update-relaunch", "--start-in-tray")],
    ]
    app = QApplication(qt_argv)
    app.setApplicationName("AIconomy")

    kernel32 = _win32_kernel32()
    mutex, should_continue = _acquire_single_instance_mutex(kernel32, is_relaunch=is_relaunch)
    if not should_continue:
        _close_bootloader_splash()
        return 0

    server = QLocalServer()
    server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    QLocalServer.removeServer(SERVER_NAME)
    server.listen(SERVER_NAME)

    data_dir = resolve_data_dir(_app_root_dir())
    win_holder: list[MainWindow] = []
    from app.crash_guard import install_crash_guard, uninstall_crash_guard

    install_crash_guard(data_dir, win_provider=lambda: win_holder[0] if win_holder else None)

    from app.i18n import tr
    from app.ui.splash import StartupSplashScreen, read_startup_prefs

    boot_splash_active = _is_bootloader_splash_alive() and not start_in_tray
    init_lang, init_theme = read_startup_prefs(data_dir)
    splash = StartupSplashScreen(lang=init_lang, theme=init_theme)

    def _report_splash(pct: int, step_text: str, detail_text: str = "") -> None:
        if start_in_tray:
            return
        if boot_splash_active:
            eff_pct = 100 if pct >= 100 else min(98, 55 + int(round(max(0, pct) * 0.44)))
        else:
            eff_pct = pct
        splash.set_progress(eff_pct, step_text, detail_text)

    if start_in_tray:
        _close_bootloader_splash()
    else:
        _report_splash(6, tr(init_lang, "splash_step_init"), tr(init_lang, "splash_det_init"))
        splash.show()
        splash.repaint()
        app.processEvents()
        _close_bootloader_splash()

    from app.ui.theme import create_app_icon

    app.setWindowIcon(create_app_icon())

    from app.ui.main_window import MainWindow

    startup_shown = False

    def _reveal_main_window() -> None:
        nonlocal startup_shown
        if startup_shown or not win_holder:
            return
        startup_shown = True
        w_obj = win_holder[0]
        eff_l = getattr(w_obj, "lang", init_lang)
        _report_splash(100, tr(eff_l, "splash_step_ready"), tr(eff_l, "splash_det_ready"))
        _close_bootloader_splash()

        def _finish_swap() -> None:
            if start_in_tray and getattr(w_obj, "tray", None) is not None:
                w_obj.meta["minimize_to_tray"] = True
                app.setQuitOnLastWindowClosed(False)
                w_obj.hide()
            else:
                w_obj.show()
                w_obj.raise_()
                w_obj.activateWindow()
            splash.close()
            splash.deleteLater()

        QTimer.singleShot(0, _finish_swap)

    win = MainWindow(
        data_dir=data_dir,
        progress_cb=_report_splash,
        on_startup_ready=_reveal_main_window,
    )
    win_holder.append(win)
    # Safety cap: never stay on splash longer than 3.5s even if disk/process probes run slowly
    QTimer.singleShot(3500, _reveal_main_window)
    active_conns: set[QLocalSocket] = set()

    def _on_new_connection() -> None:
        while server.hasPendingConnections():
            conn = server.nextPendingConnection()
            if conn is None:
                continue
            active_conns.add(conn)
            rx_buf = bytearray()
            handled = False

            def _dispatch_frame(c: QLocalSocket = conn, buf: bytearray = rx_buf) -> None:
                nonlocal handled
                if handled or not buf:
                    return
                handled = True
                frame = bytes(buf).splitlines()[0] if b"\n" in buf else bytes(buf)
                reply, should_activate = handle_ipc_message(frame, c, win, data_dir)
                if reply is not None:
                    c.write(reply)
                    c.flush()
                    c.waitForBytesWritten(200)
                c.disconnectFromServer()
                if should_activate:
                    if not startup_shown:
                        _reveal_main_window()
                    _bring_to_front(win)

            def _cleanup(c: QLocalSocket = conn, buf: bytearray = rx_buf) -> None:
                if not handled and buf:
                    _dispatch_frame(c, buf)
                active_conns.discard(c)
                c.deleteLater()

            def _process_ready(c: QLocalSocket = conn, buf: bytearray = rx_buf) -> None:
                if handled:
                    return
                chunk = bytes(c.readAll())
                if not chunk:
                    return
                if len(buf) + len(chunk) > 16384:
                    c.disconnectFromServer()
                    return
                buf.extend(chunk)
                if b"\n" in buf:
                    _dispatch_frame(c, buf)
                else:
                    # Compatibility fallback for legacy unframed callers that wait without sending '\n'
                    QTimer.singleShot(60, c, lambda cc=c, bb=buf: _dispatch_frame(cc, bb) if cc in active_conns else None)

            conn.readyRead.connect(_process_ready)
            conn.disconnected.connect(_cleanup)
            QTimer.singleShot(1500, conn, lambda c=conn: c.disconnectFromServer() if c in active_conns else None)
            if conn.bytesAvailable() > 0:
                _process_ready()

    server.newConnection.connect(_on_new_connection)
    try:
        code = app.exec()
    finally:
        uninstall_crash_guard()
        server.close()
        if mutex:
            kernel32.CloseHandle(mutex)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
