"""Process, port, GPU VRAM, visible GUI window detection, and live health probing (emoji-free, EN & TR)."""
from __future__ import annotations

import csv
import ctypes
from ctypes import wintypes
import io
import json
import os
import pathlib
import socket
import subprocess
import time
from typing import Any
import urllib.request

import psutil

from .catalog import ToolSpec, build_default_catalog, localized_tool_modes
from .host_apps import NO_WINDOW, _find_blender_exe, without_pyinstaller_dll_dir
from .i18n import tr
from .security import build_isolated_child_env, resolve_executable_no_cwd
from .storage import _atomic_write_text

PROTECTED_EXES = {
    "unity.exe",
    "blender.exe",
    "blockbench.exe",
    "code.exe",
    "antigravity.exe",
    "cursor.exe",
    "claude.exe",
    "codex.exe",
    "explorer.exe",
}
_PY_HOST_EXES = {"python.exe", "pythonw.exe", "uv.exe", "uvx.exe"}
_SAFE_KILLABLE_MCP_EXES = frozenset(
    {
        "serena.exe",
        "serena-agent.exe",
        "mcp-for-unity.exe",
        "unity-mcp.exe",
        "blender-mcp.exe",
        "mcp-for-blender.exe",
        "trellis-server.exe",
        "aiconomy-bridge.exe",
    }
)
_SAFE_KILLABLE_MCP_KEYWORDS = (
    "serena",
    "mcp-for-unity",
    "mcpforunityserver",
    "unity-mcp",
    "blender-mcp",
    "mcp-for-blender",
    "--mcp-exec",
)

# Unity MCP WebSocketTransportClient uses ReconnectSchedule {0,1,3,5,10,30s} + ReconnectTailInterval=30s.
# When mcp-for-unity.exe has just started while Unity Editor is open, Unity automatically reconnects
# on its next backoff tick (<= 30s) without any manual user click.
UNITY_RECONNECT_GRACE_SECONDS = 36.0
_UNITY_SERVER_STARTED_AT: dict[int, float] = {}
_SERENA_READONLY_EXCLUDED_TOOLS = (
    "create_text_file",
    "delete_lines",
    "delete_memory",
    "edit_memory",
    "execute_shell_command",
    "insert_after_symbol",
    "insert_at_line",
    "insert_before_symbol",
    "jet_brains_inline_symbol",
    "jet_brains_move",
    "jet_brains_rename",
    "jet_brains_safe_delete",
    "onboarding",
    "rename_memory",
    "rename_symbol",
    "replace_content",
    "replace_in_files",
    "replace_lines",
    "replace_symbol_body",
    "safe_delete_symbol",
    "serena_repl",
    "write_memory",
)

_IGNORED_WIN_TITLES = {
    "",
    "n/a",
    "yok",
    "default ime",
    "msctfime ui",
    "olemainthreadwndname",
    "pyinstaller onefile hidden window",
}


_AI_CLIENT_PROCESS_NAMES = frozenset(
    {
        "antigravity.exe",
        "cursor.exe",
        "claude.exe",
        "codex.exe",
        "chatgpt.exe",
        "windsurf.exe",
    }
)


class _NvmlMemory(ctypes.Structure):
    _fields_ = [
        ("total", ctypes.c_ulonglong),
        ("free", ctypes.c_ulonglong),
        ("used", ctypes.c_ulonglong),
    ]


class _NvmlVramReader:
    """In-process ctypes wrapper around Windows nvml.dll (zero subprocess overhead, <0.1ms)."""

    def __init__(self) -> None:
        self._initialized = False
        self._unavailable = False
        self._dll: Any = None
        self._handle = ctypes.c_void_p()
        self._gpu_name = ""

    def _ensure_init(self) -> bool:
        if self._initialized:
            return True
        if self._unavailable or os.name != "nt":
            return False
        candidates = ["nvml.dll"]
        prog_files = os.environ.get("ProgramFiles", r"C:\Program Files")
        nvsmi_dll = pathlib.Path(prog_files) / "NVIDIA Corporation" / "NVSMI" / "nvml.dll"
        if nvsmi_dll.is_file():
            candidates.append(str(nvsmi_dll))
        for cand in candidates:
            try:
                dll = ctypes.WinDLL(cand)
                if dll.nvmlInit_v2() != 0:
                    continue
                handle = ctypes.c_void_p()
                if dll.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(handle)) != 0:
                    continue
                name_buf = ctypes.create_string_buffer(96)
                if dll.nvmlDeviceGetName(handle, name_buf, 96) == 0:
                    self._gpu_name = name_buf.value.decode("utf-8", errors="replace").strip()
                else:
                    self._gpu_name = "NVIDIA GPU"
                self._dll = dll
                self._handle = handle
                self._initialized = True
                return True
            except Exception:
                continue
        self._unavailable = True
        return False

    def read_vram_mb(self) -> tuple[str, int, int]:
        if not self._ensure_init() or self._dll is None:
            return "", 0, 0
        try:
            mem = _NvmlMemory()
            if self._dll.nvmlDeviceGetMemoryInfo(self._handle, ctypes.byref(mem)) == 0 and mem.total > 0:
                used_mb = int(mem.used // (1024 * 1024))
                total_mb = int(mem.total // (1024 * 1024))
                return self._gpu_name, used_mb, total_mb
        except Exception:
            pass
        return "", 0, 0


_NVML_READER = _NvmlVramReader()


def query_gpu_vram() -> tuple[str, int, int]:
    """Return (gpu_name, used_mb, total_mb) in-process via nvml.dll (zero subprocesses)."""
    return _NVML_READER.read_vram_mb()


def has_running_ai_client_processes() -> bool:
    """Return True when at least one AI coding client process (Antigravity, Cursor, Claude, Codex) is running."""
    for proc in psutil.process_iter(["name"]):
        try:
            nm = (proc.info.get("name") or "").lower()
            if nm in _AI_CLIENT_PROCESS_NAMES:
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return False


def _is_interactive_default_desktop() -> bool:
    """Return True when the current thread runs on the interactive Windows 'Default' desktop."""
    if os.name != "nt":
        return False
    try:
        u32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        hdesk = u32.GetThreadDesktop(k32.GetCurrentThreadId())
        if not hdesk:
            return False
        buf = ctypes.create_unicode_buffer(128)
        needed = wintypes.DWORD(0)
        if u32.GetUserObjectInformationW(hdesk, 2, buf, 256, ctypes.byref(needed)):
            return buf.value.strip().lower() == "default"
    except Exception:
        pass
    return False


def get_gui_window_titles(target_pids_by_img: dict[str, list[int]] | None = None) -> dict[int, str]:
    """Return {pid: window_title} for processes owning a visible (WS_VISIBLE) top-level window."""
    titles: dict[int, str] = {}
    if os.name != "nt":
        return titles
    if target_pids_by_img is not None and not target_pids_by_img:
        return titles

    try:
        user32 = ctypes.windll.user32
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]

        @WNDENUMPROC
        def _enum_cb(hwnd: int, _lparam: int) -> bool:
            if user32.IsWindowVisible(hwnd):
                length = user32.GetWindowTextLengthW(hwnd)
                if length > 0:
                    buf = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, buf, length + 1)
                    t_str = buf.value.strip()
                    if t_str and t_str.lower() not in _IGNORED_WIN_TITLES and "hidden window" not in t_str.lower():
                        pid = wintypes.DWORD(0)
                        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                        if pid.value and int(pid.value) not in titles:
                            titles[int(pid.value)] = t_str
            return True

        user32.EnumWindows(_enum_cb, 0)
    except Exception:
        pass

    if _is_interactive_default_desktop():
        return titles

    imgs = set(target_pids_by_img.keys()) if target_pids_by_img is not None else {"blender.exe", "Unity.exe"}
    for img in imgs:
        try:
            import locale

            oem_enc = "utf-8"
            if os.name == "nt":
                try:
                    cp_num = int(ctypes.windll.kernel32.GetOEMCP())
                    oem_enc = f"cp{cp_num}" if cp_num > 0 else "oem"
                except Exception:
                    oem_enc = locale.getpreferredencoding(False) or "utf-8"
            proc = subprocess.run(
                ["tasklist", "/v", "/fo", "csv", "/nh", "/fi", f"IMAGENAME eq {img}"],
                capture_output=True,
                text=True,
                encoding=oem_enc,
                errors="replace",
                timeout=2.5,
                creationflags=NO_WINDOW,
            )
            for row in csv.reader(io.StringIO(proc.stdout)):
                if len(row) >= 9 and row[1].isdigit():
                    w_title = row[8].strip()
                    if w_title and w_title.lower() not in _IGNORED_WIN_TITLES and "hidden window" not in w_title.lower():
                        titles[int(row[1])] = w_title
        except Exception:
            pass
    return titles


def detect_running_dcc_apps() -> dict[str, Any]:
    """Detect whether Unity Editor (plus active `-projectPath`), Blender (visible GUI window), or TRELLIS server is running."""
    running: dict[str, Any] = {"unity": False, "blender": False, "trellis_server": False, "unity_project_path": ""}
    pids_by_img: dict[str, list[int]] = {}
    candidates: list[tuple[int, str, str]] = []
    unity_proj_by_pid: dict[int, str] = {}
    try:
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                nm = (proc.info.get("name") or "").lower()
                if nm not in ("unity.exe", "blender.exe", "trellis-server.exe"):
                    continue
                pid = int(proc.info.get("pid") or 0)
                if nm == "unity.exe":
                    exe = (proc.exe() or "").lower()
                    if "unity hub" in exe:
                        continue
                    cmdline = [str(x) for x in (proc.cmdline() or [])]
                    cmd_low = " ".join(x.lower() for x in cmdline)
                    if "-batchmode" in cmd_low or "assetimportworker" in cmd_low:
                        continue
                    proj_val = ""
                    for idx, arg in enumerate(cmdline):
                        if arg.lower() == "-projectpath" and idx + 1 < len(cmdline):
                            proj_val = cmdline[idx + 1]
                            break
                    if proj_val:
                        unity_proj_by_pid[pid] = proj_val
                    pids_by_img.setdefault("Unity.exe", []).append(pid)
                    candidates.append((pid, "unity", exe))
                elif nm == "blender.exe":
                    pids_by_img.setdefault("blender.exe", []).append(pid)
                    candidates.append((pid, "blender", ""))
                elif nm == "trellis-server.exe":
                    running["trellis_server"] = True
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
                continue
    except Exception:
        pass

    if pids_by_img:
        win_titles = get_gui_window_titles(pids_by_img)
        for pid, kind, _exe in candidates:
            if pid in win_titles or (kind == "unity" and pid in unity_proj_by_pid):
                running[kind] = True
                if kind == "unity" and not running["unity_project_path"] and pid in unity_proj_by_pid:
                    running["unity_project_path"] = unity_proj_by_pid[pid]
    return running


def scan_live_process_locations(lang: str = "en") -> dict[str, str]:
    """Inspect active managed and DCC processes to determine live project paths and window states."""
    live: dict[str, str] = {}
    dcc_procs: list[tuple[int, str, str, list[str]]] = []
    pids_by_img: dict[str, list[int]] = {}
    is_tr = lang == "tr"

    for proc in psutil.process_iter(["pid", "name"]):
        try:
            p_info = getattr(proc, "info", None)
            raw_nm = p_info.get("name") if isinstance(p_info, dict) else proc.name()
            nm = (raw_nm or "").lower()
            if nm not in (
                "serena.exe",
                "python.exe",
                "pythonw.exe",
                "unity.exe",
                "blender.exe",
                "blender-mcp.exe",
                "mcp-for-blender.exe",
                "trellis-server.exe",
                "qrenderdoc.exe",
                "blockbench.exe",
                "unrealeditor.exe",
                "ue4editor.exe",
                "docker desktop.exe",
                "dockerd.exe",
                "com.docker.backend.exe",
                "obsidian.exe",
            ):
                continue
            exe = proc.exe() or ""
            cmdline = proc.cmdline() or []
            pid = int(p_info["pid"]) if (isinstance(p_info, dict) and p_info.get("pid")) else proc.pid
            cmd_joined = " ".join(cmdline)

            if nm == "serena.exe" or (
                "python" in nm and "serena" in cmd_joined.lower() and "start-mcp-server" in cmd_joined.lower()
            ):
                proj_val = ""
                for idx, arg in enumerate(cmdline):
                    if arg == "--project" and idx + 1 < len(cmdline):
                        proj_val = cmdline[idx + 1]
                        break
                    if arg.startswith("--project="):
                        proj_val = arg.split("=", 1)[1]
                        break
                if proj_val:
                    live["serena"] = (
                        f"Canlı proje: {proj_val}  |  {exe or nm} (PID {pid})"
                        if is_tr
                        else f"Live project: {proj_val}  |  {exe or nm} (PID {pid})"
                    )
                else:
                    live["serena"] = (
                        f"Çalışıyor: {exe or nm} (PID {pid})"
                        if is_tr
                        else f"Running: {exe or nm} (PID {pid})"
                    )

            elif nm == "unity.exe":
                if "unity hub" in exe.lower():
                    continue
                cmd_low = cmd_joined.lower()
                if "-batchmode" in cmd_low or "assetimportworker" in cmd_low:
                    continue
                pids_by_img.setdefault("Unity.exe", []).append(pid)
                dcc_procs.append((pid, "unity", exe, cmdline))

            elif nm == "blender.exe":
                pids_by_img.setdefault("blender.exe", []).append(pid)
                dcc_procs.append((pid, "blender", exe, cmdline))

            elif nm in ("blender-mcp.exe", "mcp-for-blender.exe"):
                live["blender_mcp_bridge_pid"] = str(pid)

            elif nm == "trellis-server.exe":
                live["trellis"] = (
                    f"GPU sunucusu aktif: {exe} (PID {pid})"
                    if is_tr
                    else f"GPU server active: {exe} (PID {pid})"
                )

            elif nm == "qrenderdoc.exe":
                live["renderdoc_open"] = "1"
                live["renderdoc"] = (
                    f"RenderDoc açık: {exe} (PID {pid})"
                    if is_tr
                    else f"RenderDoc open: {exe} (PID {pid})"
                )

            elif nm == "blockbench.exe":
                if any(str(a).startswith("--type=") for a in cmdline):
                    continue
                pids_by_img.setdefault("Blockbench.exe", []).append(pid)
                dcc_procs.append((pid, "blockbench", exe, cmdline))

            elif nm in ("unrealeditor.exe", "ue4editor.exe"):
                live["unreal_open"] = "1"
                live["unreal"] = (
                    f"Unreal Editor açık: {exe} (PID {pid})"
                    if is_tr
                    else f"Unreal Editor open: {exe} (PID {pid})"
                )

            elif nm in ("docker desktop.exe", "dockerd.exe", "com.docker.backend.exe"):
                live["docker_open"] = "1"
                live["docker"] = (
                    f"Docker çalışıyor: {exe or nm} (PID {pid})"
                    if is_tr
                    else f"Docker running: {exe or nm} (PID {pid})"
                )

            elif nm == "obsidian.exe":
                live["obsidian_open"] = "1"
                live["obsidian"] = (
                    f"Obsidian açık: {exe} (PID {pid})"
                    if is_tr
                    else f"Obsidian open: {exe} (PID {pid})"
                )
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
            continue

    win_titles = get_gui_window_titles(pids_by_img) if pids_by_img else {}

    for pid, kind, _exe, cmdline in dcc_procs:
        w_title = win_titles.get(pid, "")
        if kind == "unity":
            proj_val = ""
            for idx, arg in enumerate(cmdline):
                if arg.lower() == "-projectpath" and idx + 1 < len(cmdline):
                    proj_val = cmdline[idx + 1]
                    break
            if w_title or proj_val:
                live["unity_open"] = "1"
                if proj_val:
                    live["unity_project_path"] = proj_val
                    live["unity"] = (
                        f"Açık Unity projesi: {proj_val} (PID {pid})"
                        if is_tr
                        else f"Open Unity project: {proj_val} (PID {pid})"
                    )
                else:
                    live["unity"] = (
                        f"Unity Editor açık: {w_title} (PID {pid})"
                        if is_tr
                        else f"Unity Editor open: {w_title} (PID {pid})"
                    )

        elif kind == "blender":
            blend_files = [a for a in cmdline if a.lower().endswith(".blend")]
            cmd_low = [str(a).lower() for a in cmdline]
            is_batch_render = "-b" in cmd_low or "--background" in cmd_low
            if w_title:
                live["blender_open"] = "1"
                live["blender_pid"] = str(pid)
                live["blender_title"] = w_title
                if blend_files:
                    live["blender"] = (
                        f"Açık sahne: {blend_files[0]}  |  {w_title} (PID {pid})"
                        if is_tr
                        else f"Open scene: {blend_files[0]}  |  {w_title} (PID {pid})"
                    )
                else:
                    live["blender"] = (
                        f"Blender açık: {w_title} (PID {pid})"
                        if is_tr
                        else f"Blender open: {w_title} (PID {pid})"
                    )
            elif is_batch_render:
                if "blender_open" not in live:
                    live["blender"] = (
                        f"Arka plan render: blender.exe (PID {pid})"
                        if is_tr
                        else f"Headless batch render: blender.exe (PID {pid})"
                    )
            elif "blender_open" not in live:
                live["blender_zombie_pid"] = str(pid)
                live["blender"] = (
                    f"Penceresiz asılı süreç: blender.exe (PID {pid})"
                    if is_tr
                    else f"Windowless stuck process: blender.exe (PID {pid})"
                )

        elif kind == "blockbench":
            bb_port_ok = False
            if "blockbench_mcp_ready" in live:
                bb_port_ok = live["blockbench_mcp_ready"] == "1"
            else:
                try:
                    with socket.create_connection(("127.0.0.1", 39742), timeout=0.15):
                        bb_port_ok = True
                except OSError:
                    bb_port_ok = False
            if w_title or bb_port_ok:
                live["blockbench_open"] = "1"
                live["blockbench_mcp_ready"] = "1" if bb_port_ok else "0"
                live["blockbench"] = (
                    f"Blockbench açık: {w_title or _exe} (PID {pid})"
                    if is_tr
                    else f"Blockbench open: {w_title or _exe} (PID {pid})"
                )

    return live


def _find_listening_port_pids(ports: set[int]) -> dict[int, int]:
    """Return {port: pid} for all requested TCP LISTEN ports in a single OS socket table pass."""
    out: dict[int, int] = {}
    if not ports:
        return out
    try:
        for conn in psutil.net_connections(kind="tcp"):
            if conn.status == psutil.CONN_LISTEN and conn.laddr and conn.laddr.port in ports and conn.pid:
                out.setdefault(conn.laddr.port, int(conn.pid))
    except Exception:
        pass
    return out


def find_port_owner(port: int) -> tuple[int | None, str]:
    """Return (pid, process_name) for the TCP listener bound to ``port``, or (None, '')."""
    pid = _find_listening_port_pids({port}).get(port)
    if pid:
        try:
            p = psutil.Process(pid)
            return pid, p.name()
        except Exception:
            return pid, "unknown"
    return None, ""


_ORIG_FIND_PORT_OWNER = find_port_owner


def _is_safe_managed_port_process(proc: psutil.Process, port: int, blender_port: int = 9876) -> bool:
    """Verify ``proc`` is an AIconomy-managed MCP server (never an unrelated user app or headless render)."""
    try:
        nm = (proc.name() or "").lower()
        cmd_tokens = [str(x).lower() for x in (proc.cmdline() or [])]
        cmd_s = " ".join(cmd_tokens)
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return False

    if nm == "blender.exe":
        if port != int(blender_port or 9876):
            return False
        if "-b" in cmd_tokens or "--background" in cmd_tokens:
            return False
        return True
    if nm in _SAFE_KILLABLE_MCP_EXES:
        return True
    if nm in (_PY_HOST_EXES | {"node.exe", "aiconomy.exe"}):
        return any(kw in cmd_s for kw in _SAFE_KILLABLE_MCP_KEYWORDS)
    return False


def kill_zombie_port_process(port: int, lang: str = "en", blender_port: int = 9876) -> tuple[bool, str]:
    """Terminate a stuck AIconomy-managed background server on ``port`` while protecting user apps & editors."""
    is_tr = lang == "tr"
    eff_b_port = int(blender_port or 9876)
    cleaned_extra: list[str] = []
    if port == eff_b_port:
        for p in psutil.process_iter(["pid", "name"]):
            try:
                nm = (p.info.get("name") or "").lower()
                if nm in ("blender-mcp.exe", "mcp-for-blender.exe"):
                    _terminate_all([p], nm, wait_timeout=1.5)
                    cleaned_extra.append(f"{nm} (PID {p.info['pid']})")
                elif nm in ("uv.exe", "uvx.exe"):
                    cmd_s = " ".join(str(x).lower() for x in (p.cmdline() or []))
                    if "blender-mcp" in cmd_s or "mcp-for-blender" in cmd_s:
                        _terminate_all([p], nm, wait_timeout=1.5)
                        cleaned_extra.append(f"{nm} (PID {p.info['pid']})")
            except Exception:
                pass

    pid, name = find_port_owner(port)
    if not pid:
        if cleaned_extra:
            msg = (
                f"Asılı köprü temizlendi: {', '.join(cleaned_extra)}."
                if is_tr
                else f"Cleaned up stuck bridge: {', '.join(cleaned_extra)}."
            )
            return True, msg
        msg = (
            f"Port :{port} üzerinde dinleyen süreç bulunamadı."
            if is_tr
            else f"No active process is listening on port :{port}."
        )
        return False, msg

    win_titles = get_gui_window_titles({name: [pid]}) if name.lower() in PROTECTED_EXES else {}
    if name.lower() in PROTECTED_EXES and pid in win_titles:
        msg = (
            f"Port :{port} açık pencere '{win_titles[pid]}' (PID {pid}) tarafından kullanılıyor; editör korundu."
            if is_tr
            else f"Port :{port} is used by open editor '{win_titles[pid]}' (PID {pid}); left running to prevent data loss."
        )
        return False, msg
    try:
        proc = psutil.Process(pid)
        if not _is_safe_managed_port_process(proc, port, blender_port=eff_b_port):
            msg = (
                f"Port :{port} harici sürece ({name}, PID {pid}) ait; veri kaybını önlemek için korundu."
                if is_tr
                else f"Port :{port} belongs to external process ({name}, PID {pid}); left running to prevent data loss."
            )
            return False, msg
        _terminate_all([proc], name, wait_timeout=3.0)
        _wait_for_port_release(port, timeout=1.5)
        extra_note = f" + {', '.join(cleaned_extra)}" if cleaned_extra else ""
        msg = (
            f"Port :{port} üzerindeki süreç temizlendi ({name}, PID {pid}{extra_note})."
            if is_tr
            else f"Released port :{port} ({name}, PID {pid}{extra_note})."
        )
        return True, msg
    except Exception as exc:
        msg = (
            f"PID {pid} ({name}) sonlandırılamadı: {exc}"
            if is_tr
            else f"Could not terminate PID {pid} ({name}): {exc}"
        )
        return False, msg


def _find_managed_processes(
    exe_names: set[str],
    host_keywords: tuple[str, ...] = (),
    require_all: tuple[str, ...] = (),
    *,
    _snapshot: list[psutil.Process] | None = None,
) -> list[psutil.Process]:
    """Find only processes explicitly managed by AIconomy (never matches by port ownership)."""
    out: list[psutil.Process] = []
    self_pid = os.getpid()
    proc_source = _snapshot if _snapshot is not None else psutil.process_iter(["pid", "name"])
    for p in proc_source:
        try:
            p_info = getattr(p, "info", None)
            pid_val = p_info.get("pid") if isinstance(p_info, dict) else p.pid
            if pid_val == self_pid:
                continue
            raw_nm = p_info.get("name") if isinstance(p_info, dict) else p.name()
            nm = (raw_nm or "").lower()
            if nm in exe_names:
                out.append(p)
                continue
            if nm in _PY_HOST_EXES and host_keywords:
                cmd_s = " ".join(str(x).lower() for x in (p.cmdline() or []))
                if any(k in cmd_s for k in host_keywords) and all(k in cmd_s for k in require_all):
                    out.append(p)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return out


def _terminate_all(procs: list[psutil.Process], label: str, wait_timeout: float = 3.5) -> list[str]:
    stopped: list[str] = []
    targeted: list[psutil.Process] = []
    seen_pids: set[int] = {os.getpid()}
    for p in procs:
        if p.pid in seen_pids:
            continue
        seen_pids.add(p.pid)
        try:
            for ch in p.children(recursive=True):
                if ch.pid not in seen_pids:
                    seen_pids.add(ch.pid)
                    try:
                        ch.terminate()
                        targeted.append(ch)
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        pass
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
        try:
            p.terminate()
            targeted.append(p)
            stopped.append(f"{label} (PID {p.pid})")
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    if targeted:
        _gone, alive = psutil.wait_procs(targeted, timeout=wait_timeout)
        still_alive: list[psutil.Process] = []
        for p in alive:
            try:
                p.kill()
                still_alive.append(p)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        if still_alive:
            psutil.wait_procs(still_alive, timeout=1.5)
    return stopped


def _wait_for_port_release(port: int, timeout: float = 2.5) -> None:
    """Wait until no TCP listener holds ``port`` (or ``timeout`` elapses)."""
    if port <= 0:
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        owner_pid, _ = find_port_owner(port)
        if not owner_pid:
            return
        time.sleep(0.15)


def wait_for_started_ports(ports: list[int], timeout: float = 2.5) -> None:
    """Wait until all given local TCP ports accept connections (or ``timeout`` elapses)."""
    pending = {int(p) for p in ports if p}
    if not pending:
        return
    deadline = time.monotonic() + timeout
    while pending and time.monotonic() < deadline:
        ready: set[int] = set()
        for port in pending:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    ready.add(port)
            except OSError:
                pass
        pending -= ready
        if pending:
            time.sleep(0.2)


def stop_all_managed_services(
    tools: list[ToolSpec],
    lang: str = "en",
    *,
    preserve_connected_unity: bool = False,
) -> tuple[int, str]:
    """Stop all AIconomy-managed background servers and wait until processes and ports fully close.

    When ``preserve_connected_unity=True`` (used during passive app startup), an already-running
    ``mcp-for-unity`` server with at least one active Unity Editor WebSocket session is kept alive
    so opening AIconomy does not sever Unity's live bridge and push Unity into its 30s reconnect backoff.
    """
    is_tr = lang == "tr"
    stopped_labels: list[str] = []
    stopped_pids: set[int] = set()

    um_tool = next((t for t in tools if t.id == "unity_mcp"), None)
    u_port = int(um_tool.port or 8080) if um_tool else 8080
    keep_unity_bridge = False
    if preserve_connected_unity:
        try:
            u_ok, u_insts, _ = probe_unity_mcp_instances(u_port, timeout=0.6)
            if u_ok and u_insts:
                keep_unity_bridge = True
        except Exception:
            keep_unity_bridge = False

    proc_snapshot = list(psutil.process_iter(["pid", "name"]))
    groups: list[tuple[list[psutil.Process], str]] = [
        (
            _find_managed_processes(
                {"serena.exe", "serena-agent.exe"},
                host_keywords=("serena",),
                require_all=("start-mcp-server",),
                _snapshot=proc_snapshot,
            ),
            "Serena",
        ),
        (
            _find_managed_processes(
                {"blender-mcp.exe", "mcp-for-blender.exe"},
                host_keywords=("blender-mcp", "mcp-for-blender"),
                _snapshot=proc_snapshot,
            ),
            "mcp-for-blender",
        ),
        (
            _find_managed_processes({"trellis-server.exe"}, _snapshot=proc_snapshot),
            "TRELLIS",
        ),
        (
            _find_managed_processes(set(), host_keywords=("--mcp-exec",), _snapshot=proc_snapshot),
            "MCP Bridge",
        ),
    ]
    if not keep_unity_bridge:
        groups.insert(
            1,
            (
                _find_managed_processes(
                    {"mcp-for-unity.exe", "unity-mcp.exe"},
                    host_keywords=("mcp-for-unity", "mcpforunityserver", "unity-mcp"),
                    _snapshot=proc_snapshot,
                ),
                "Unity MCP",
            ),
        )
        _UNITY_SERVER_STARTED_AT.pop(u_port, None)

    # Also find frozen AIconomy.exe --mcp-exec / aiconomy-bridge.exe child bridge processes (never self)
    self_pid = os.getpid()
    bridge_exes: list[psutil.Process] = []
    for p in proc_snapshot:
        try:
            p_info = getattr(p, "info", None)
            pid_val = p_info.get("pid") if isinstance(p_info, dict) else p.pid
            if pid_val == self_pid:
                continue
            raw_nm = p_info.get("name") if isinstance(p_info, dict) else p.name()
            nm = (raw_nm or "").lower()
            if nm == "aiconomy-bridge.exe":
                bridge_exes.append(p)
            elif nm == "aiconomy.exe":
                cmd_s = " ".join(str(x).lower() for x in (p.cmdline() or []))
                if "--mcp-exec" in cmd_s:
                    bridge_exes.append(p)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    if bridge_exes:
        groups.append((bridge_exes, "MCP Bridge"))

    all_procs: list[psutil.Process] = []
    seen_pids: set[int] = set()
    for procs, label in groups:
        for p in procs:
            if p.pid in seen_pids or p.pid == self_pid:
                continue
            # Terminate full child trees (pyright, OmniSharp, dashboard WebView, npx/node/uvx) for all managed servers
            try:
                for ch in p.children(recursive=True):
                    if ch.pid not in seen_pids and ch.pid != self_pid:
                        seen_pids.add(ch.pid)
                        try:
                            ch.terminate()
                            all_procs.append(ch)
                            stopped_pids.add(ch.pid)
                        except (psutil.NoSuchProcess, psutil.AccessDenied):
                            pass
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
            seen_pids.add(p.pid)
            try:
                p.terminate()
                all_procs.append(p)
                stopped_pids.add(p.pid)
                stopped_labels.append(f"{label} (PID {p.pid})")
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

    # Also clean windowless non-batch blender.exe holding :9876 (K2 safe: never touches GUI or -b batch jobs)
    bm_tool = next((t for t in tools if t.id == "blender_mcp"), None)
    b_port = int(bm_tool.port or 9876) if bm_tool else 9876
    owner_pid, owner_name = find_port_owner(b_port)
    if owner_pid and owner_name.lower() == "blender.exe" and owner_pid not in seen_pids:
        try:
            bproc = psutil.Process(owner_pid)
            cmd = [str(x).lower() for x in (bproc.cmdline() or [])]
            is_batch_job = "-b" in cmd or "--background" in cmd
            has_window = owner_pid in get_gui_window_titles({"blender.exe": [owner_pid]})
            if not is_batch_job and not has_window:
                bproc.terminate()
                all_procs.append(bproc)
                stopped_pids.add(owner_pid)
                stopped_labels.append(f"blender.exe (PID {owner_pid})")
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

    if all_procs:
        _gone, alive = psutil.wait_procs(all_procs, timeout=3.5)
        force_list: list[psutil.Process] = []
        for p in alive:
            try:
                p.kill()
                force_list.append(p)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        if force_list:
            psutil.wait_procs(force_list, timeout=1.5)

    # Confirm OS TCP ports previously held by terminated PIDs are completely released (dynamic across configured tool ports)
    if stopped_pids:
        default_ports = {int(t.port) for t in build_default_catalog() if t.port}
        ports_to_check = {int(t.port) for t in tools if t.port} | default_ports | {b_port}
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if find_port_owner is _ORIG_FIND_PORT_OWNER:
                active_map = _find_listening_port_pids(ports_to_check)
                still_bound = any(pid in stopped_pids for pid in active_map.values())
            else:
                still_bound = False
                for p_num in ports_to_check:
                    cur_pid, _ = find_port_owner(p_num)
                    if cur_pid and cur_pid in stopped_pids:
                        still_bound = True
                        break
            if not still_bound:
                break
            time.sleep(0.15)

    if not stopped_labels:
        msg = "Çalışan yönetilen servis yok." if is_tr else "No managed services were running."
        return 0, msg

    joined = ", ".join(stopped_labels)
    msg = f"Durduruldu: {joined}." if is_tr else f"Stopped: {joined}."
    return len(stopped_labels), msg


def _ensure_serena_readonly_context_yaml(data_dir: pathlib.Path | None = None) -> pathlib.Path | None:
    """Materialize a Serena context YAML that excludes all editing/shell tools even when base_modes includes editing."""
    if data_dir is not None:
        ctx_path = data_dir / "serena-readonly-context.yml"
    else:
        base = os.environ.get("LOCALAPPDATA") or str(pathlib.Path.home() / "AppData" / "Local")
        ctx_path = pathlib.Path(base) / "AIconomy" / "data" / "serena-readonly-context.yml"
    ctx_path.parent.mkdir(parents=True, exist_ok=True)
    excluded_lines = "\n".join(f"  - {tname}" for tname in _SERENA_READONLY_EXCLUDED_TOOLS)
    yaml_txt = (
        "description: AIconomy strict read-only analysis context for Serena MCP\n"
        "prompt: |\n"
        "  You are running in AIconomy strict Read-Only (Planning/Analysis) mode.\n"
        "  Use Serena's read-only LSP navigation, symbol search, and diagnostics tools.\n"
        "  File modification and shell execution tools are disabled in this mode.\n"
        "excluded_tools:\n"
        f"{excluded_lines}\n"
        "included_optional_tools: []\n"
        "tool_description_overrides: {}\n"
    )
    try:
        existing = ctx_path.read_text(encoding="utf-8") if ctx_path.is_file() else ""
        if existing != yaml_txt:
            _atomic_write_text(ctx_path, yaml_txt)
        return ctx_path
    except OSError:
        return None


def enforce_tool_runtime_state(
    tool: ToolSpec,
    projects_map: dict[str, str],
    allow_stop: bool = True,
    allow_start: bool = True,
    restart_if_running: bool = False,
    lang: str = "en",
) -> str:
    """Align managed background bridge processes with a tool's enabled state."""
    is_tr = lang == "tr"
    if tool.id == "blender_mcp" and not tool.enabled:
        if not allow_stop:
            return ""
        killed = _terminate_all(
            _find_managed_processes({"blender-mcp.exe", "mcp-for-blender.exe"}, host_keywords=("blender-mcp", "mcp-for-blender")),
            "mcp-for-blender",
        )
        owner_pid, owner_name = find_port_owner(int(tool.port or 9876))
        if owner_pid and owner_name.lower() == "blender.exe":
            try:
                bproc = psutil.Process(owner_pid)
                cmd = [str(x).lower() for x in (bproc.cmdline() or [])]
                is_batch_job = "-b" in cmd or "--background" in cmd
                has_window = owner_pid in get_gui_window_titles({"blender.exe": [owner_pid]})
                if not is_batch_job and not has_window:
                    bproc.terminate()
                    psutil.wait_procs([bproc], timeout=2.5)
                    killed.append(f"blender.exe (PID {owner_pid})")
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        if not killed:
            return ""
        return f" ({', '.join(killed)} {'durduruldu' if is_tr else 'stopped'})"

    if tool.id == "trellis":
        port = int(tool.port or 8790)
        if not tool.enabled:
            if not allow_stop:
                return ""
            ok, msg = free_trellis_vram(lang=lang)
            return f" ({msg})" if ok and "PID" in msg else ""
        if not allow_start:
            return ""
        root_str = (tool.param_value or "").strip()
        if not root_str:
            return ""
        root_dir = pathlib.Path(root_str)
        srv_exe = root_dir / "runtime" / "trellis-server.exe"
        if not srv_exe.is_file():
            return ""
        from .host_apps import launch_host_app_for_tool
        from .trellis_installer import repair_legacy_trellis_start_script

        repair_legacy_trellis_start_script(root_dir)
        if restart_if_running:
            free_trellis_vram(lang=lang)
            _wait_for_port_release(port, timeout=2.5)
        owner_pid, _owner_name = find_port_owner(port)
        if not owner_pid:
            tr_res_map = {0: 512, 1: 1024, 2: 1536}
            eff_res = tr_res_map.get(int(getattr(tool, "mode_index", 1)), 1024)
            ok_l, _msg_l = launch_host_app_for_tool(
                "trellis",
                projects_map,
                headless=True,
                trellis_root=str(root_dir),
                lang=lang,
                trellis_port=port,
                trellis_res=eff_res,
            )
            if ok_l:
                return f" (TRELLIS :{port} {'başlatıldı' if is_tr else 'started'})"
        return ""

    if tool.id == "blockbench_mcp":
        if not tool.enabled or not allow_start:
            return ""
        bb_running = False
        try:
            for p in psutil.process_iter(["name"]):
                if (p.info.get("name") or "").lower() == "blockbench.exe":
                    bb_running = True
                    break
        except Exception:
            bb_running = False
        if not bb_running:
            from .environment import detect_companion_app_exe
            from .host_apps import launch_host_app_for_tool

            if detect_companion_app_exe("blockbench"):
                ok_bb, _msg_bb = launch_host_app_for_tool("blockbench", projects_map, lang=lang)
                if ok_bb:
                    return f" (Blockbench {'başlatıldı' if is_tr else 'started'})"
        return ""

    if tool.id == "unity_mcp":
        port = int(tool.port or 8080)
        if not tool.enabled:
            if not allow_stop:
                return ""
            killed = _terminate_all(
                _find_managed_processes(
                    {"mcp-for-unity.exe", "unity-mcp.exe"},
                    host_keywords=("mcp-for-unity", "mcpforunityserver", "unity-mcp"),
                ),
                "Unity MCP",
            )
            _wait_for_port_release(port, timeout=2.0)
            _UNITY_SERVER_STARTED_AT.pop(port, None)
            return f" ({', '.join(killed)} {'durduruldu' if is_tr else 'stopped'})" if killed else ""
        if not allow_start:
            return ""
        try:
            from .environment import enable_unity_mcp_auto_start, find_unity_editors, find_unity_hub_exe

            if find_unity_editors() or find_unity_hub_exe():
                enable_unity_mcp_auto_start(port=port, lang=lang)
        except Exception:
            pass
        if restart_if_running:
            _terminate_all(
                _find_managed_processes(
                    {"mcp-for-unity.exe", "unity-mcp.exe"},
                    host_keywords=("mcp-for-unity", "mcpforunityserver", "unity-mcp"),
                ),
                "Unity MCP",
            )
            _wait_for_port_release(port, timeout=2.5)
        owner_pid, _owner_name = find_port_owner(port)
        if not owner_pid:
            local_bin = pathlib.Path.home() / ".local" / "bin"
            cmd: list[str] | None = None
            for exe_name in ("mcp-for-unity.exe", "unity-mcp.exe"):
                cand = local_bin / exe_name
                if cand.is_file():
                    cmd = [str(cand), "--transport", "http", "--http-host", "127.0.0.1", "--http-port", str(port)]
                    break
            if cmd is None:
                which_exe = resolve_executable_no_cwd("mcp-for-unity")
                if not (which_exe and pathlib.Path(which_exe).is_file()):
                    which_exe = resolve_executable_no_cwd("unity-mcp")
                if which_exe and pathlib.Path(which_exe).is_file():
                    cmd = [which_exe, "--transport", "http", "--http-host", "127.0.0.1", "--http-port", str(port)]
                else:
                    uvx_exe = resolve_executable_no_cwd("uvx")
                    if uvx_exe and pathlib.Path(uvx_exe).is_file():
                        cmd = [
                            uvx_exe,
                            "--python",
                            "3.12",
                            "mcpforunityserver",
                            "--transport",
                            "http",
                            "--http-host",
                            "127.0.0.1",
                            "--http-port",
                            str(port),
                        ]
            if cmd:
                try:
                    with without_pyinstaller_dll_dir():
                        subprocess.Popen(cmd, creationflags=NO_WINDOW, env=build_isolated_child_env({}), close_fds=True)
                    _UNITY_SERVER_STARTED_AT[port] = time.monotonic()
                    return f" (Unity MCP :{port} {'başlatıldı' if is_tr else 'started'})"
                except Exception:
                    return ""

    if tool.id == "serena":
        port = int(tool.port or 9121)
        if not tool.enabled:
            if not allow_stop:
                return ""
            killed = _terminate_all(
                _find_managed_processes(
                    {"serena.exe", "serena-agent.exe"},
                    host_keywords=("serena",),
                    require_all=("start-mcp-server",),
                ),
                "Serena",
            )
            _wait_for_port_release(port, timeout=2.0)
            _UNITY_SERVER_STARTED_AT.pop(port, None)
            return f" ({', '.join(killed)} {'durduruldu' if is_tr else 'stopped'})" if killed else ""
        if not allow_start:
            return ""
        if restart_if_running:
            _terminate_all(
                _find_managed_processes(
                    {"serena.exe", "serena-agent.exe"},
                    host_keywords=("serena",),
                    require_all=("start-mcp-server",),
                ),
                "Serena",
            )
            _wait_for_port_release(port, timeout=2.5)
        owner_pid, _ = find_port_owner(port)
        if not owner_pid:
            local_cand = pathlib.Path.home() / ".local" / "bin" / "serena.exe"
            if local_cand.is_file():
                serena_bin = str(local_cand)
            else:
                resolved_s = resolve_executable_no_cwd("serena")
                serena_bin = resolved_s if (resolved_s and pathlib.Path(resolved_s).is_file()) else ""
            if serena_bin:
                is_editing = int(tool.mode_index) == 1
                serena_mode = "editing" if is_editing else "planning"
                ro_ctx = None if is_editing else _ensure_serena_readonly_context_yaml()
                ctx_arg = str(ro_ctx) if (ro_ctx is not None and ro_ctx.is_file()) else "desktop-app"
                cmd = [
                    serena_bin,
                    "start-mcp-server",
                    "--transport",
                    "streamable-http",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--context",
                    ctx_arg,
                    "--mode",
                    serena_mode,
                    "--mode",
                    "no-onboarding",
                ]
                proj_dir = projects_map.get(tool.project_scope, "")
                if tool.project_scope != "GLOBAL" and proj_dir and pathlib.Path(proj_dir).is_dir():
                    cmd.extend(["--project", proj_dir])
                opt_map = {o.key: o.enabled for o in tool.options}
                if opt_map.get("no_dashboard", True):
                    cmd.extend(
                        [
                            "--enable-web-dashboard",
                            "False",
                            "--open-web-dashboard",
                            "False",
                            "--enable-gui-log-window",
                            "False",
                        ]
                    )
                try:
                    with without_pyinstaller_dll_dir():
                        subprocess.Popen(cmd, creationflags=NO_WINDOW, env=build_isolated_child_env({}), close_fds=True)
                    return f" (Serena :{port} {'başlatıldı' if is_tr else 'started'})"
                except Exception:
                    return ""
    return ""


def free_trellis_vram(lang: str = "en") -> tuple[bool, str]:
    """Terminate trellis-server.exe (with force-kill fallback) to release GPU VRAM."""
    is_tr = lang == "tr"
    stopped: list[int] = []
    procs_to_wait: list[psutil.Process] = []
    try:
        for proc in psutil.process_iter(["pid", "name"]):
            if (proc.info.get("name") or "").lower() == "trellis-server.exe":
                proc.terminate()
                stopped.append(int(proc.info["pid"]))
                procs_to_wait.append(proc)
        if procs_to_wait:
            _gone, alive = psutil.wait_procs(procs_to_wait, timeout=2.5)
            for stuck in alive:
                try:
                    stuck.kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            if alive:
                psutil.wait_procs(alive, timeout=1.0)
    except Exception as exc:
        return False, (f"TRELLIS kontrol hatası: {exc}" if is_tr else f"TRELLIS check failed: {exc}")

    if not stopped:
        return True, (
            "TRELLIS GPU sunucusu zaten kapalı (VRAM boşta)."
            if is_tr
            else "TRELLIS GPU server is already stopped (VRAM free)."
        )
    pids = ", ".join(map(str, stopped))
    return True, (
        f"TRELLIS sunucusu (PID {pids}) kapatıldı ve VRAM boşaltıldı."
        if is_tr
        else f"Stopped TRELLIS server (PID {pids}) and released GPU VRAM."
    )


def resolve_disk_location(
    tool: ToolSpec,
    projects_map: dict[str, str],
    live_map: dict[str, str],
    lang: str = "en",
) -> str:
    """Resolve the active disk path or live process location string for a tool."""
    is_tr = lang == "tr"
    if tool.id == "serena":
        if "serena" in live_map:
            return live_map["serena"]
        exe = pathlib.Path.home() / ".local" / "bin" / "serena.exe"
        proj_dir = projects_map.get(tool.project_scope, "Global")
        return (
            f"Kurulu: {exe if exe.is_file() else 'serena'}  |  Hedef: {proj_dir}"
            if is_tr
            else f"Binary: {exe if exe.is_file() else 'serena'}  |  Target: {proj_dir}"
        )

    if tool.id in ("unity_mcp", "unity_pipeline"):
        if "unity" in live_map:
            return live_map["unity"]
        proj_dir = projects_map.get(tool.project_scope, tool.param_value) or "Global"
        return f"Unity projesi: {proj_dir}" if is_tr else f"Unity project: {proj_dir}"

    if tool.id == "blender_mcp":
        if "blender" in live_map:
            return live_map["blender"]
        b_exe = _find_blender_exe()
        if b_exe:
            return f"Kurulu: {b_exe}" if is_tr else f"Installed: {b_exe}"
        return f"Blender (:{int(tool.port or 9876)})"

    if tool.id == "trellis":
        if "trellis" in live_map:
            return live_map["trellis"]
        return f"Kurulum: {tool.param_value}" if is_tr else f"Install path: {tool.param_value}"

    if tool.id == "blender_skills":
        if tool.project_scope != "GLOBAL" and tool.project_scope in projects_map:
            p = pathlib.Path(projects_map[tool.project_scope]) / ".agents" / "skills"
            return f"Proje skill dizini: {p}" if is_tr else f"Project skills path: {p}"
        p = pathlib.Path.home() / ".gemini" / "config" / "plugins" / "blender-skills"
        return f"Global plugin dizini: {p}" if is_tr else f"Global plugin path: {p}"

    if tool.id == "caveman":
        if tool.project_scope != "GLOBAL" and tool.project_scope in projects_map:
            p_base = pathlib.Path(projects_map[tool.project_scope])
            p_agy = p_base / ".agent" / "skills" / "caveman" / "SKILL.md"
            p_ag = p_base / ".agents" / "skills" / "caveman" / "SKILL.md"
            if p_agy.is_file() or p_ag.is_file():
                p_show = p_ag if p_ag.is_file() else p_agy
                return f"Proje kuralı: {p_show}" if is_tr else f"Project rule: {p_show}"
            return f"Proje skill dizini: {p_base / '.agents' / 'skills'}" if is_tr else f"Project skills path: {p_base / '.agents' / 'skills'}"
        active_md = pathlib.Path.home() / ".agents" / "skills" / "caveman" / "SKILL.md"
        agy_md = pathlib.Path.home() / ".gemini" / "config" / "skills" / "caveman" / "SKILL.md"
        disabled_md = pathlib.Path.home() / ".agents" / "skills_disabled" / "caveman" / "SKILL.md"
        if active_md.is_file() and agy_md.is_file():
            return f"Dosya: {active_md}  |  AGY: {agy_md}" if is_tr else f"File: {active_md}  |  AGY: {agy_md}"
        if agy_md.is_file():
            return f"AGY: {agy_md}"
        if active_md.is_file():
            return f"Dosya: {active_md}" if is_tr else f"File: {active_md}"
        if disabled_md.is_file():
            return f"Devre dışı kural: {disabled_md}" if is_tr else f"Disabled rule: {disabled_md}"
        return "Global kural" if is_tr else "Global rule"

    if (
        tool.id not in ("blender_skills", "caveman")
        and not tool.mcp_server_key
        and (tool.kind in ("skill_pack", "rule") or (tool.install_cmd or "").strip().startswith("git clone "))
    ):
        if tool.scope_selectable and tool.project_scope != "GLOBAL" and tool.project_scope in projects_map:
            p_base = pathlib.Path(projects_map[tool.project_scope])
            return (
                f"Proje skill dizini: {p_base / '.agents' / 'skills'}"
                if is_tr
                else f"Project skills path: {p_base / '.agents' / 'skills'}"
            )
        home = pathlib.Path.home()
        act_dir = home / ".agents" / "skills" / tool.id
        dis_dir = home / ".agents" / "skills_disabled" / tool.id
        agy_root = home / ".gemini" / "config" / "skills"
        agy_direct = agy_root / tool.id
        has_agy = agy_direct.is_dir() or (
            agy_root.is_dir() and any(c.name.startswith(f"{tool.id}__") for c in agy_root.iterdir() if c.is_dir())
        )
        if act_dir.is_dir() and has_agy:
            return f"Skill klasörü: {act_dir}  |  AGY: {agy_root}" if is_tr else f"Skills folder: {act_dir}  |  AGY: {agy_root}"
        if has_agy:
            return f"AGY: {agy_direct if agy_direct.is_dir() else agy_root}"
        if act_dir.is_dir():
            return f"Skill klasörü: {act_dir}" if is_tr else f"Skills folder: {act_dir}"
        if dis_dir.is_dir():
            return f"Devre dışı skill: {dis_dir}" if is_tr else f"Disabled skills: {dis_dir}"
        return "Skill (kurulu değil)" if is_tr else "Skill (not installed)"

    if tool.scope_selectable and tool.project_scope != "GLOBAL" and tool.project_scope in projects_map:
        return (
            f"Proje klasörü: {projects_map[tool.project_scope]}"
            if is_tr
            else f"Project folder: {projects_map[tool.project_scope]}"
        )

    return "Kapsam: Global" if is_tr else "Scope: Global"


def probe_unity_mcp_instances(port: int, timeout: float = 1.5) -> tuple[bool, list[dict[str, Any]], str]:
    """Query `mcp-for-unity` `/api/instances` directly over loopback to verify live Unity Editor sessions.

    Returns ``(endpoint_supported, instances_list, error_detail)``.
    """
    import http.client

    conn: http.client.HTTPConnection | None = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
        conn.request("GET", "/api/instances", headers={"Accept": "application/json", "Connection": "close"})
        resp = conn.getresponse()
        raw = resp.read(16384).decode("utf-8", errors="replace")
        if resp.status != 200:
            return False, [], f"HTTP {resp.status}"
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get("instances"), list):
            insts = [x for x in data["instances"] if isinstance(x, dict)]
            return True, insts, ""
        return False, [], "Unexpected JSON schema"
    except Exception as exc:
        return False, [], str(exc)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def is_unity_editor_running(live_map: dict[str, str] | None = None) -> bool:
    """Return True if a non-batch interactive Unity Editor process is currently running."""
    if live_map is not None:
        return live_map.get("unity_open") == "1"
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            nm = (proc.info.get("name") or "").lower()
            if nm != "unity.exe":
                continue
            cmd_low = " ".join(str(x).lower() for x in (proc.info.get("cmdline") or []))
            if "-batchmode" in cmd_low or "assetimportworker" in cmd_low:
                continue
            return True
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return False


def get_unity_mcp_server_age_seconds(port: int) -> float | None:
    """Return uptime in seconds for a real `mcp-for-unity` process listening on `port`.

    Returns ``None`` if no managed Unity MCP server owns the port (e.g. a mock server inside the current process).
    """
    eff_port = int(port or 8080)
    owner_pid, owner_name = find_port_owner(eff_port)
    if owner_pid and owner_pid != os.getpid():
        nm_low = (owner_name or "").lower()
        try:
            proc = psutil.Process(owner_pid)
            cmd_low = " ".join(str(x).lower() for x in (proc.cmdline() or []))
            is_unity_srv = (
                nm_low in ("mcp-for-unity.exe", "unity-mcp.exe")
                or any(k in cmd_low for k in ("mcp-for-unity", "mcpforunityserver", "unity-mcp"))
            )
            if is_unity_srv:
                age = max(0.0, time.time() - float(proc.create_time()))
                if eff_port in _UNITY_SERVER_STARTED_AT:
                    age = min(age, max(0.0, time.monotonic() - _UNITY_SERVER_STARTED_AT[eff_port]))
                return age
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
            pass
    if eff_port in _UNITY_SERVER_STARTED_AT and owner_pid != os.getpid():
        return max(0.0, time.monotonic() - _UNITY_SERVER_STARTED_AT[eff_port])
    return None


def wait_for_unity_mcp_session(
    port: int,
    timeout: float = 34.0,
    poll_interval: float = 1.2,
) -> tuple[bool, list[dict[str, Any]], str]:
    """Poll `mcp-for-unity` `/api/instances` until a Unity Editor session connects or `timeout` elapses."""
    inst_ok, insts, inst_err = probe_unity_mcp_instances(port, timeout=1.5)
    if not inst_ok or insts or timeout <= 0:
        return inst_ok, insts, inst_err
    deadline = time.monotonic() + float(timeout)
    while time.monotonic() < deadline:
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        time.sleep(min(float(poll_interval), rem))
        inst_ok, insts, inst_err = probe_unity_mcp_instances(port, timeout=1.5)
        if not inst_ok or insts:
            return inst_ok, insts, inst_err
    return inst_ok, insts, inst_err


def probe_tool_health(
    tool: ToolSpec,
    active_skills_count: int,
    projects_map: dict[str, str],
    live_map: dict[str, str],
    lang: str = "en",
    missing_required_keys: set[str] | None = None,
    runtime_active: bool = True,
    locked_vault_keys: set[str] | None = None,
) -> tuple[bool, str, str, int, str, str]:
    """Return (is_healthy, health_state, short_status_str, latency_ms, detail_msg, location_detail).

    ``health_state`` is one of: ``'ok'``, ``'warn'``, ``'error'``, ``'idle'``, ``'off'``.
    """
    loc_detail = resolve_disk_location(tool, projects_map, live_map, lang=lang)

    if (
        tool.enabled
        and getattr(tool, "auth_mode", "key") != "oauth"
        and tool.vault_key_name
        and locked_vault_keys is not None
        and tool.vault_key_name in locked_vault_keys
    ):
        return (
            False,
            "warn",
            tr(lang, "st_vault_locked"),
            -1,
            f"Vault locked ({tool.vault_key_name})",
            loc_detail,
        )

    if tool.enabled and not runtime_active:
        return True, "idle", tr(lang, "st_stopped_standby"), -1, loc_detail, loc_detail

    if (
        tool.enabled
        and getattr(tool, "auth_mode", "key") != "oauth"
        and tool.vault_key_required
        and tool.vault_key_name
        and missing_required_keys is not None
        and tool.vault_key_name in missing_required_keys
    ):
        return (
            False,
            "warn",
            tr(lang, "st_missing_key"),
            -1,
            f"Missing {tool.vault_key_name}",
            loc_detail,
        )

    if tool.id == "blender_skills":
        plugin_dir = pathlib.Path.home() / ".gemini" / "config" / "plugins" / "blender-skills"
        installed = (plugin_dir / "skills").is_dir() or (plugin_dir / "skills_disabled").is_dir()
        if not tool.enabled:
            return False, "off", tr(lang, "st_disabled"), -1, loc_detail, loc_detail
        if not installed:
            return True, "warn", tr(lang, "st_not_installed"), -1, loc_detail, loc_detail
        return True, "ok", tr(lang, "st_active_count", on=active_skills_count), 1, loc_detail, loc_detail

    if tool.id == "caveman":
        if not tool.enabled:
            return False, "off", tr(lang, "st_disabled"), -1, loc_detail, loc_detail
        is_proj_scope = tool.project_scope != "GLOBAL" and tool.project_scope in projects_map
        if is_proj_scope:
            p_base = pathlib.Path(projects_map[tool.project_scope])
            agy_md = p_base / ".agent" / "skills" / "caveman" / "SKILL.md"
            active_md = p_base / ".agents" / "skills" / "caveman" / "SKILL.md"
        else:
            active_md = pathlib.Path.home() / ".agents" / "skills" / "caveman" / "SKILL.md"
            agy_md = pathlib.Path.home() / ".gemini" / "config" / "skills" / "caveman" / "SKILL.md"
        disabled_md = pathlib.Path.home() / ".agents" / "skills_disabled" / "caveman" / "SKILL.md"
        modes = localized_tool_modes(tool, lang)
        mode_short = modes[min(tool.mode_index, len(modes) - 1)].split()[0] if modes else ""
        label = f"{tr(lang, 'st_ready')} ({mode_short})" if mode_short else tr(lang, "st_ready")
        want_agy = bool(tool.clients.get("AGY", False))
        want_agents = bool(tool.clients.get("CDX", False) or tool.clients.get("CLD", False) or tool.clients.get("CUR", False))
        agy_satisfied = agy_md.is_file() or (not is_proj_scope and want_agents and active_md.is_file())
        if (want_agy and agy_satisfied and (not want_agents or active_md.is_file())) or (
            want_agents and not want_agy and active_md.is_file()
        ):
            src_str = str(agy_md if (want_agy and agy_md.is_file()) else active_md)
            return True, "ok", label, 1, src_str, loc_detail
        if (pathlib.Path.home() / ".agents" / "skills" / "caveman" / "SKILL.md").is_file() or disabled_md.is_file():
            return True, "idle", label, 1, str(disabled_md), loc_detail
        return False, "warn", tr(lang, "st_not_installed"), -1, str(active_md), loc_detail

    if tool.id == "blender_mcp":
        port = int(tool.port or 9876)
        blender_window_open = live_map.get("blender_open") == "1"
        zombie_pid = live_map.get("blender_zombie_pid", "")
        if not tool.enabled:
            return False, "off", tr(lang, "st_disabled"), -1, loc_detail, loc_detail

        if not blender_window_open:
            if zombie_pid:
                return False, "warn", tr(lang, "st_blender_zombie", pid=zombie_pid), -1, loc_detail, loc_detail
            if _find_blender_exe() is None:
                miss_app = (
                    "Bilgisayarda Blender kurulumu bulunamadı. Kurulum merkezinden tek tıkla kurabilirsiniz."
                    if lang == "tr"
                    else "Blender is not installed on this PC. Open Setup to install it."
                )
                return False, "warn", tr(lang, "st_app_not_installed", app="Blender"), -1, miss_app, loc_detail
            return False, "idle", tr(lang, "st_blender_closed", port=port), -1, loc_detail, loc_detail

        t0 = time.perf_counter()
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.65):
                ms = max(1, int((time.perf_counter() - t0) * 1000))
                mcp_cmd = (tool.mcp_command or "uvx").strip()
                if mcp_cmd and not resolve_executable_no_cwd(mcp_cmd):
                    miss_det = (
                        f"Blender soketi (:{port}) açık ama AI istemcilerinin köprüyü başlatması için '{mcp_cmd}' bulunamadı."
                        if lang == "tr"
                        else f"Blender socket (:{port}) is open, but '{mcp_cmd}' was not found on PATH for AI clients."
                    )
                    return False, "warn", tr(lang, "st_missing_cmd", cmd=mcp_cmd), ms, miss_det, loc_detail
                return True, "ok", tr(lang, "st_running", ms=ms), ms, f"127.0.0.1:{port} active", loc_detail
        except OSError as exc:
            from .environment import inspect_blender_mcp_addon

            addon_ok, _ = inspect_blender_mcp_addon()
            if not addon_ok:
                ad_det = (
                    "Blender açık ancak Blender MCP eklentisi (blender_mcp.py) kurulu değil. Kurulum merkezinden tek tıkla kurun."
                    if lang == "tr"
                    else "Blender is open, but the Blender MCP addon (blender_mcp.py) is not installed. Use Setup to install it."
                )
                return False, "warn", tr(lang, "st_addon_missing"), -1, ad_det, loc_detail
            return False, "warn", tr(lang, "st_blender_no_sock", port=port), -1, str(exc), loc_detail

    if tool.port:
        port = int(tool.port)
        if not tool.enabled:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.35):
                    return False, "off", tr(lang, "st_port_open_disabled", port=port), -1, loc_detail, loc_detail
            except OSError:
                return False, "off", tr(lang, "st_disabled"), -1, loc_detail, loc_detail

        t0 = time.perf_counter()
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.65):
                ms = max(1, int((time.perf_counter() - t0) * 1000))
                if tool.id == "unity_mcp":
                    inst_ok, insts, _inst_err = probe_unity_mcp_instances(port, timeout=0.9)
                    if inst_ok:
                        if not insts:
                            unity_open = live_map.get("unity_open") == "1"
                            srv_age = get_unity_mcp_server_age_seconds(port)
                            if unity_open and srv_age is not None and srv_age < UNITY_RECONNECT_GRACE_SECONDS:
                                rem_s = max(1, int(UNITY_RECONNECT_GRACE_SECONDS - srv_age))
                                conn_det = (
                                    f"MCP sunucusu (:{port}) yeni başlatıldı; açık Unity Editör köprüsünün otomatik "
                                    f"yeniden bağlanması bekleniyor (~{rem_s} sn içinde)."
                                    if lang == "tr"
                                    else f"MCP server (:{port}) just started; waiting for open Unity Editor bridge "
                                    f"to reconnect automatically (~{rem_s}s remaining)."
                                )
                                return False, "idle", tr(lang, "st_unity_connecting", port=port), ms, conn_det, loc_detail
                            if not unity_open and srv_age is not None:
                                closed_det = (
                                    f"MCP sunucusu (:{port}) açık ancak Unity Editör kapalı (0 oturum). "
                                    "Unity açıldığında Auto-Start ile otomatik bağlanacaktır."
                                    if lang == "tr"
                                    else f"MCP server (:{port}) is running, but Unity Editor is closed (0 sessions). "
                                    "Unity will connect automatically on launch via Auto-Start."
                                )
                                return False, "warn", tr(lang, "st_unity_closed", port=port), ms, closed_det, loc_detail
                            no_sess_det = (
                                f"MCP sunucusu (:{port}) açık ancak Unity Editör köprüsü bağlı değil (0 oturum). "
                                "Unity'de Window -> MCP for Unity -> Start/Connect tıklayın (kalıcı olması için Advanced -> Auto-Start on Load açın)."
                                if lang == "tr"
                                else f"MCP server (:{port}) is running, but no Unity Editor session is connected (0 sessions). "
                                "In Unity open Window -> MCP for Unity -> Start/Connect (enable Advanced -> Auto-Start on Load)."
                            )
                            return False, "warn", tr(lang, "st_unity_no_session", port=port), ms, no_sess_det, loc_detail
                        proj_names = ", ".join(
                            str(x.get("project") or x.get("hash") or "Unity") for x in insts[:3]
                        )
                        return (
                            True,
                            "ok",
                            tr(lang, "st_running", ms=ms),
                            ms,
                            f"Unity MCP OK ({len(insts)} session: {proj_names})",
                            loc_detail,
                        )
                if tool.health_url and tool.health_url != "None":
                    import http.client
                    import urllib.parse

                    eff_url = f"http://127.0.0.1:{port}/health" if tool.id == "trellis" else tool.health_url
                    try:
                        parsed_h = urllib.parse.urlparse(eff_url)
                        if parsed_h.scheme == "http" and parsed_h.hostname in ("127.0.0.1", "localhost"):
                            h_conn = http.client.HTTPConnection(
                                parsed_h.hostname, int(parsed_h.port or port), timeout=1.2
                            )
                            try:
                                path_q = parsed_h.path or "/"
                                if parsed_h.query:
                                    path_q = f"{path_q}?{parsed_h.query}"
                                h_conn.request("GET", path_q, headers={"Connection": "close"})
                                h_resp = h_conn.getresponse()
                                body = h_resp.read(64).decode("utf-8", errors="replace").strip()
                                if 200 <= h_resp.status < 400:
                                    return True, "ok", tr(lang, "st_running", ms=ms), ms, f"HTTP {h_resp.status}: {body}", loc_detail
                                return False, "error", tr(lang, "st_http_err", port=port), ms, f"HTTP {h_resp.status}: {body}", loc_detail
                            finally:
                                h_conn.close()
                        with urllib.request.urlopen(eff_url, timeout=1.2) as resp:
                            body = resp.read(64).decode("utf-8", errors="replace").strip()
                            return True, "ok", tr(lang, "st_running", ms=ms), ms, f"HTTP 200: {body}", loc_detail
                    except Exception as exc:
                        return False, "error", tr(lang, "st_http_err", port=port), ms, str(exc), loc_detail
                return True, "ok", tr(lang, "st_running", ms=ms), ms, f"127.0.0.1:{port} TCP OK", loc_detail
        except OSError as exc:
            if tool.id == "unity_mcp":
                from .environment import find_unity_editors, find_unity_hub_exe, find_unity_mcp_server_exe

                if not find_unity_editors() and not find_unity_hub_exe():
                    u_miss = (
                        "Bilgisayarda Unity veya Unity Hub kurulu değil. Kurulum merkezinden tek tıkla kurabilirsiniz."
                        if lang == "tr"
                        else "Unity / Unity Hub is not installed on this PC. Open Setup to install it."
                    )
                    return False, "warn", tr(lang, "st_app_not_installed", app="Unity"), -1, u_miss, loc_detail
                if find_unity_mcp_server_exe() is None and not resolve_executable_no_cwd("uvx"):
                    s_miss = (
                        "Unity MCP sunucusu için uv / uvx bulunamadı. Kurulum merkezinden tek tıkla kurabilirsiniz."
                        if lang == "tr"
                        else "uv / uvx is missing for Unity MCP server. Open Setup to install automatically."
                    )
                    return False, "warn", tr(lang, "st_missing_cmd", cmd="uvx"), -1, s_miss, loc_detail
            if tool.id == "trellis":
                cli_exe = pathlib.Path(tool.param_value) / "runtime" / "trellis-cli.exe"
                if cli_exe.is_file():
                    return False, "idle", tr(lang, "st_standby", port=port), -1, str(cli_exe), loc_detail
            return False, "error", tr(lang, "st_offline", port=port), -1, str(exc), loc_detail

    if tool.id == "unity_pipeline":
        if not tool.enabled:
            return False, "off", tr(lang, "st_disabled"), -1, loc_detail, loc_detail
        target_proj = projects_map.get(tool.project_scope, tool.param_value)
        manifest = pathlib.Path(target_proj) / "Packages" / "manifest.json"
        if manifest.is_file() and "com.unity.pipeline" in manifest.read_text(encoding="utf-8", errors="ignore"):
            return True, "ok", tr(lang, "st_installed"), 2, str(manifest), loc_detail
        return False, "warn", tr(lang, "st_missing_pkg"), -1, str(manifest), loc_detail

    if not tool.enabled:
        return False, "off", tr(lang, "st_disabled"), -1, loc_detail, loc_detail

    if (
        tool.id not in ("blender_skills", "caveman")
        and not tool.mcp_server_key
        and (tool.kind in ("skill_pack", "rule") or (tool.install_cmd or "").strip().startswith("git clone "))
    ):
        home = pathlib.Path.home()
        act_dir = home / ".agents" / "skills" / tool.id
        dis_dir = home / ".agents" / "skills_disabled" / tool.id
        want_agy = bool(tool.clients.get("AGY", False))
        want_agents = bool(tool.clients.get("CDX", False) or tool.clients.get("CLD", False) or tool.clients.get("CUR", False))
        is_proj_scope = (
            getattr(tool, "scope_selectable", True)
            and tool.project_scope != "GLOBAL"
            and tool.project_scope in projects_map
        )
        if is_proj_scope:
            p_base = pathlib.Path(projects_map[tool.project_scope])
            p_agy_root = p_base / ".agent" / "skills"
            p_ag_root = p_base / ".agents" / "skills"
            has_agy = (p_agy_root / tool.id).is_dir() or (
                p_agy_root.is_dir() and any(c.name.startswith(f"{tool.id}__") for c in p_agy_root.iterdir() if c.is_dir())
            )
            has_agents = (p_ag_root / tool.id).is_dir() or (
                p_ag_root.is_dir() and any(c.name.startswith(f"{tool.id}__") for c in p_ag_root.iterdir() if c.is_dir())
            )
            target_ref = str(p_agy_root if want_agy else p_ag_root)
        else:
            agents_skills_dir = home / ".agents" / "skills"
            agy_root = home / ".gemini" / "config" / "skills"
            has_agy = (agy_root / tool.id).is_dir() or (
                agy_root.is_dir() and any(c.name.startswith(f"{tool.id}__") for c in agy_root.iterdir() if c.is_dir())
            )
            has_agents = act_dir.is_dir() or (
                agents_skills_dir.is_dir()
                and any(c.name.startswith(f"{tool.id}__") for c in agents_skills_dir.iterdir() if c.is_dir())
            )
            agents_covers_agy = want_agents and has_agents and (
                bool(getattr(tool, "disabled_subskills", None))
                or (act_dir / "SKILL.md").is_file()
                or (dis_dir / "SKILL.md").is_file()
            )
            has_agy = has_agy or agents_covers_agy
            target_ref = str(agy_root if (want_agy and not agents_covers_agy) else (act_dir if act_dir.is_dir() else agents_skills_dir))

        if (want_agy and has_agy and (not want_agents or has_agents)) or (
            want_agents and not want_agy and has_agents
        ):
            return True, "ok", tr(lang, "st_ready"), 1, target_ref, loc_detail
        raw_dis_sub = getattr(tool, "disabled_subskills", None) or []
        dis_sub_set = {str(s).strip() for s in raw_dis_sub if str(s).strip()}
        if dis_sub_set and (want_agy or want_agents) and dis_dir.is_dir() and not act_dir.is_dir() and not has_agy and not has_agents:
            from .mcp_config import discover_custom_skill_pack_items

            disc_items = discover_custom_skill_pack_items(tool.id, agents_root=home / ".agents")
            if disc_items and all(it["id"] in dis_sub_set for it in disc_items):
                return True, "ok", tr(lang, "st_active_count", on=0), 1, str(dis_dir), loc_detail
        if act_dir.is_dir() or dis_dir.is_dir():
            return True, "idle", tr(lang, "st_ready"), 1, str(act_dir if act_dir.is_dir() else dis_dir), loc_detail
        return False, "warn", tr(lang, "st_not_installed"), -1, str(act_dir), loc_detail

    if tool.mcp_command and not resolve_executable_no_cwd(tool.mcp_command):
        miss_std = (
            f"'{tool.mcp_command}' komutu bilgisayarda bulunamadı. Kurulum merkezinden kurabilirsiniz."
            if lang == "tr"
            else f"Command '{tool.mcp_command}' was not found on this PC. Open Setup to install it."
        )
        return False, "warn", tr(lang, "st_missing_cmd", cmd=tool.mcp_command), -1, miss_std, loc_detail

    if tool.mcp_command in ("npx", "uvx") or (tool.install_cmd or "").strip().startswith(("npx ", "npm ", "uvx ", "uv ")):
        from .diagnostics import inspect_stdio_package_integrity

        pkg_ok, pkg_err = inspect_stdio_package_integrity(tool, lang=lang)
        if not pkg_ok:
            return False, "warn", tr(lang, "st_corrupt_pkg"), -1, pkg_err, loc_detail

    _companion_host_rules: dict[str, tuple[str, str, bool]] = {
        "blockbench_mcp": ("blockbench", "Blockbench", True),
        "unreal_mcp": ("unreal", "Unreal Editor", True),
        "docker_mcp": ("docker", "Docker Desktop", True),
        "obsidian_mcp": ("obsidian", "Obsidian", True),
        "godot_mcp": ("godot", "Godot", False),
        "ffmpeg_media_mcp": ("ffmpeg", "FFmpeg", False),
    }
    if tool.id in _companion_host_rules:
        from .environment import detect_companion_app_exe

        comp_id, comp_label, needs_running = _companion_host_rules[tool.id]
        if not detect_companion_app_exe(comp_id):
            miss_app = (
                f"Bilgisayarda {comp_label} kurulu değil. Kurulum merkezinden tek tıkla kurabilirsiniz."
                if lang == "tr"
                else f"{comp_label} is not installed on this PC. Open Setup to install it."
            )
            return False, "warn", tr(lang, "st_app_not_installed", app=comp_label), -1, miss_app, loc_detail
        if needs_running and live_map.get(f"{comp_id}_open") != "1":
            closed_app = (
                f"{tool.name} çalışabilmek için {comp_label} açık olmalıdır."
                if lang == "tr"
                else f"{comp_label} must be running for {tool.name} to connect."
            )
            return False, "idle", tr(lang, "st_app_closed", app=comp_label), -1, closed_app, loc_detail
        if tool.id == "blockbench_mcp" and live_map.get("blockbench_mcp_ready") == "0":
            from .environment import find_blockbench_mcp_plugin_js

            plug_js = find_blockbench_mcp_plugin_js()
            plug_hint = f" ({plug_js})" if plug_js else ""
            plug_lbl = "Eklenti kapalı (:39742)" if lang == "tr" else "Plugin inactive (:39742)"
            plug_det = (
                f"Blockbench açık ama blockbench_mcp.js eklentisi :39742 portunda dinlemiyor{plug_hint}. "
                "Blockbench penceresine sürükleyip 'Always allow' onaylayın, sonra Tools -> MCP Server Status / Token'dan BBMCP_TOKEN kopyalayın."
                if lang == "tr"
                else f"Blockbench is running, but the blockbench_mcp.js plugin is not listening on :39742{plug_hint}. "
                "Drag it onto Blockbench (Always allow), then copy BBMCP_TOKEN from Tools -> MCP Server Status / Token."
            )
            return False, "warn", plug_lbl, -1, plug_det, loc_detail

    return True, "ok", tr(lang, "st_ready"), 2, tool.mcp_command or tool.install_cmd or "stdio", loc_detail
