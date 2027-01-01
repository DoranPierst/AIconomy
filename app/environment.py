"""Zero-to-ready environment readiness checks, Unity Auto-Start automation, and 1-click setup helpers (EN & TR)."""
from __future__ import annotations

import contextlib
import ctypes
import dataclasses
import io
import json
import os
import pathlib
import platform
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
import zipfile
from typing import Any, Callable

from .security import build_isolated_child_env, resolve_executable_no_cwd, without_pyinstaller_dll_dir
from .updater import _SafeCrossOriginRedirectHandler, get_current_app_version

if os.name == "nt":
    import winreg
else:
    winreg = None  # type: ignore[assignment]

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

UNITY_EDITOR_PREFS_SUBKEY = r"Software\Unity Technologies\Unity Editor 5.x"
UNITY_MCP_UPM_KEY = "com.coplaydev.unity-mcp"
UNITY_MCP_UPM_URL = "https://github.com/CoplayDev/unity-mcp.git?path=/MCPForUnity#main"

UV_RELEASE_X64_URL = "https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip"
UV_RELEASE_ARM64_URL = "https://github.com/astral-sh/uv/releases/latest/download/uv-aarch64-pc-windows-msvc.zip"

OFFICIAL_URLS: dict[str, str] = {
    "AGY": "https://antigravity.google/",
    "CDX": "https://openai.com/codex/",
    "CLD": "https://docs.anthropic.com/en/docs/claude-code",
    "CUR": "https://cursor.com/",
    "uv": "https://docs.astral.sh/uv/getting-started/installation/",
    "node": "https://nodejs.org/en/download",
    "git": "https://git-scm.com/download/win",
    "unity": "https://unity.com/download",
    "blender": "https://www.blender.org/download/",
    "renderdoc": "https://renderdoc.org/builds",
    "flutter": "https://docs.flutter.dev/get-started/install/windows",
    "android_sdk": "https://developer.android.com/studio",
    "gh": "https://cli.github.com/",
    "az": "https://learn.microsoft.com/en-us/cli/azure/install-azure-cli",
    "gcloud": "https://cloud.google.com/sdk/docs/install",
    "godot": "https://godotengine.org/download/windows/",
    "blockbench": "https://www.blockbench.net/downloads",
    "unreal": "https://www.unrealengine.com/en-US/download",
    "docker": "https://www.docker.com/products/docker-desktop/",
    "obsidian": "https://obsidian.md/download",
    "ffmpeg": "https://ffmpeg.org/download.html",
    "figma": "https://www.figma.com/downloads/",
}

WINGET_IDS: dict[str, str] = {
    "node": "OpenJS.NodeJS.LTS",
    "git": "Git.Git",
    "unity": "Unity.UnityHub",
    "blender": "BlenderFoundation.Blender",
    "android_sdk": "Google.AndroidStudio",
    "gh": "GitHub.cli",
    "az": "Microsoft.AzureCLI",
    "gcloud": "Google.CloudSDK",
    "godot": "GodotEngine.GodotEngine",
    "blockbench": "JannisX11.Blockbench",
    "unreal": "EpicGames.EpicGamesLauncher",
    "docker": "Docker.DockerDesktop",
    "obsidian": "Obsidian.Obsidian",
    "ffmpeg": "Gyan.FFmpeg",
    "figma": "Figma.Figma",
    "AGY": "Google.Antigravity",
    "CDX": "OpenAI.Codex",
    "CLD": "Anthropic.ClaudeCode",
    "CUR": "Anysphere.Cursor",
}


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class ClientReadiness:
    code: str
    name: str
    state: str  # "ready" | "installed_unopened" | "not_installed"
    exe_path: str
    config_path: str
    download_url: str
    winget_id: str = ""


@dataclasses.dataclass(frozen=True)
class RuntimeReadiness:
    id: str  # "uv" | "node" | "git"
    name: str
    installed: bool
    exe_path: str
    version: str
    download_url: str
    winget_id: str = ""


@dataclasses.dataclass(frozen=True)
class UnityReadiness:
    hub_installed: bool
    hub_exe: str
    editor_installed: bool
    editor_exe: str
    editor_versions: tuple[str, ...]
    project_path: str
    project_has_upm: bool
    server_installed: bool
    server_exe: str
    auto_start_enabled: bool
    discovered_projects: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class BlenderReadiness:
    installed: bool
    exe_path: str
    version_hint: str
    addon_installed: bool
    addon_paths: tuple[str, ...]
    uvx_ready: bool = False
    addon_version: str = ""
    addon_protocol: int = 0
    expected_protocol: int = 0
    addon_outdated: bool = False


@dataclasses.dataclass(frozen=True)
class CompanionAppReadiness:
    id: str
    name: str
    tool_ids: tuple[str, ...]
    installed: bool
    exe_path: str
    download_url: str
    winget_id: str = ""
    show_in_all_engines: bool = False
    required_for_tool: bool = True


@dataclasses.dataclass(frozen=True)
class EnvironmentSnapshot:
    clients: tuple[ClientReadiness, ...]
    runtimes: tuple[RuntimeReadiness, ...]
    unity: UnityReadiness
    blender: BlenderReadiness
    winget_available: bool
    companion_apps: tuple[CompanionAppReadiness, ...] = ()

    @property
    def installed_client_codes(self) -> set[str]:
        return {c.code for c in self.clients if c.state in ("ready", "installed_unopened")}

    @property
    def unopened_client_codes(self) -> set[str]:
        return {c.code for c in self.clients if c.state == "installed_unopened"}

    def runtime_by_id(self, rid: str) -> RuntimeReadiness | None:
        return next((r for r in self.runtimes if r.id == rid), None)

    def missing_summary_count(
        self,
        enabled_tool_ids: set[str] | None = None,
        required_runtimes: set[str] | None = None,
        oauth_cli_runtimes: set[str] | None = None,
    ) -> int:
        cnt = 0
        if not self.installed_client_codes:
            cnt += 1
        elif self.unopened_client_codes:
            cnt += len(self.unopened_client_codes)
        if required_runtimes is not None:
            eff_rts = set(required_runtimes)
        elif enabled_tool_ids is None:
            eff_rts = {"uv"}
        else:
            eff_rts = {"uv"} if enabled_tool_ids else set()
        for rid in ("uv", "node", "git", "flutter", "android_sdk"):
            if rid in eff_rts:
                rt_obj = self.runtime_by_id(rid)
                if rt_obj is not None and not rt_obj.installed:
                    cnt += 1
        for rid in ("gh", "az", "gcloud"):
            if oauth_cli_runtimes and rid in oauth_cli_runtimes:
                rt_obj = self.runtime_by_id(rid)
                if rt_obj is not None and not rt_obj.installed:
                    cnt += 1
        want_unity = enabled_tool_ids is None or bool(enabled_tool_ids & {"unity_mcp", "unity_pipeline"})
        if want_unity:
            if self.unity.editor_installed:
                if not self.unity.auto_start_enabled:
                    cnt += 1
                if not self.unity.server_installed:
                    cnt += 1
                if self.unity.project_path and not self.unity.project_has_upm:
                    cnt += 1
            elif enabled_tool_ids is not None:
                cnt += 1
        want_blender = enabled_tool_ids is None or ("blender_mcp" in enabled_tool_ids)
        if want_blender:
            if self.blender.installed and (not self.blender.addon_installed or self.blender.addon_outdated):
                cnt += 1
            elif enabled_tool_ids is not None and not self.blender.installed:
                cnt += 1
        if enabled_tool_ids is not None:
            for comp in self.companion_apps:
                if comp.required_for_tool and (set(comp.tool_ids) & enabled_tool_ids) and not comp.installed:
                    cnt += 1
        return cnt

    def count_auto_fixable(
        self,
        workspace_tool_ids: set[str] | None = None,
        required_runtimes: set[str] | None = None,
    ) -> int:
        """Count only safe, non-optional fixes that run_auto_setup_fixes will actually perform."""
        cnt = 0
        need_uv = (
            ("uv" in required_runtimes)
            if required_runtimes is not None
            else (workspace_tool_ids is None or bool(workspace_tool_ids))
        )
        uv_r = self.runtime_by_id("uv")
        if need_uv and uv_r is not None and not uv_r.installed:
            cnt += 1
        cnt += len(self.unopened_client_codes)
        want_unity = workspace_tool_ids is None or bool(workspace_tool_ids & {"unity_mcp", "unity_pipeline"})
        if want_unity and self.unity.editor_installed:
            if not self.unity.auto_start_enabled:
                cnt += 1
            if not self.unity.server_installed:
                cnt += 1
            if self.unity.project_path and not self.unity.project_has_upm:
                cnt += 1
        want_blender = workspace_tool_ids is None or ("blender_mcp" in workspace_tool_ids)
        if want_blender and self.blender.installed and (not self.blender.addon_installed or self.blender.addon_outdated):
            cnt += 1
        return cnt


def required_runtimes_for_tools(tools: list[Any] | tuple[Any, ...] | None) -> dict[str, list[str]]:
    """Dynamically map each needed runtime ('uv', 'node', 'git') to the tool names requiring it."""
    if not tools:
        return {}
    from .oauth import get_oauth_spec, supports_oauth

    req: dict[str, list[str]] = {}

    def _add(rid: str, name: str) -> None:
        lst = req.setdefault(rid, [])
        if name not in lst:
            lst.append(name)

    for t in tools:
        tid = str(getattr(t, "id", "") or "")
        tname = str(getattr(t, "name", "") or tid)
        cmd = str(getattr(t, "mcp_command", "") or "").strip().lower()
        icmd = str(getattr(t, "install_cmd", "") or "").strip().lower()

        if tid in ("serena", "unity_mcp", "blender_mcp", "renderdoc_mcp", "earshot_skills") or cmd in ("uv", "uvx") or icmd.startswith(("uv ", "uvx ")):
            _add("uv", tname)

        is_remote_oauth = False
        if getattr(t, "auth_mode", "key") == "oauth" and supports_oauth(tid):
            ospec = get_oauth_spec(tid)
            is_remote_oauth = bool(ospec is not None and ospec.kind == "remote_mcp")
        if cmd in ("npx", "npm", "node") or icmd.startswith(("npx ", "npm ")) or is_remote_oauth:
            _add("node", tname)

        if tid in ("blender_skills", "caveman", "unity_mcp") or icmd.startswith("git clone "):
            _add("git", tname)

        if tid in ("flutter_dart_mcp", "flutter_dart_skills") or cmd in ("dart", "flutter") or icmd.startswith(("dart ", "flutter ")):
            _add("flutter", tname)

        if tid in ("mobile_mcp", "android_cli_skills"):
            _add("android_sdk", tname)

        if supports_oauth(tid):
            ospec_cli = get_oauth_spec(tid)
            if ospec_cli is not None and ospec_cli.kind == "cli_login" and ospec_cli.cli_binary in ("gh", "az", "gcloud"):
                _add(ospec_cli.cli_binary, tname)

    return req


def active_oauth_cli_runtimes(tools: list[Any] | tuple[Any, ...] | None) -> set[str]:
    """Return CLI runtime IDs ('gh', 'az', 'gcloud') required by tools currently configured in OAuth mode."""
    if not tools:
        return set()
    from .oauth import get_oauth_spec, supports_oauth

    out: set[str] = set()
    for t in tools:
        tid = str(getattr(t, "id", "") or "")
        if getattr(t, "auth_mode", "key") != "oauth" or not supports_oauth(tid):
            continue
        ospec = get_oauth_spec(tid)
        if ospec is not None and ospec.kind == "cli_login" and ospec.cli_binary in ("gh", "az", "gcloud"):
            out.add(ospec.cli_binary)
    return out


# ---------------------------------------------------------------------------
# Unity EditorPrefs exact DJB2-XOR Registry helpers
# ---------------------------------------------------------------------------


def unity_editor_pref_key(pref_name: str) -> str:
    """Compute Unity's exact Windows EditorPrefs registry value name (``<key>_h<djb2_xor_u32>``)."""
    h = 5381
    for b in pref_name.encode("utf-8"):
        h = ((h * 33) ^ b) & 0xFFFFFFFF
    return f"{pref_name}_h{h}"


def read_unity_editor_pref_bool(
    pref_name: str,
    default: bool = False,
    *,
    subkey: str = UNITY_EDITOR_PREFS_SUBKEY,
) -> bool:
    if os.name != "nt" or winreg is None:
        return default
    reg_name = unity_editor_pref_key(pref_name)
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as key:
            val, _rtype = winreg.QueryValueEx(key, reg_name)
            return bool(int(val))
    except OSError:
        return default
    except Exception:
        return default


def write_unity_editor_pref_bool(
    pref_name: str,
    value: bool,
    *,
    subkey: str = UNITY_EDITOR_PREFS_SUBKEY,
) -> bool:
    if os.name != "nt" or winreg is None:
        return False
    reg_name = unity_editor_pref_key(pref_name)
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, reg_name, 0, winreg.REG_DWORD, 1 if value else 0)
        return True
    except OSError:
        return False


def write_unity_editor_pref_str(
    pref_name: str,
    value: str,
    *,
    subkey: str = UNITY_EDITOR_PREFS_SUBKEY,
) -> bool:
    if os.name != "nt" or winreg is None:
        return False
    reg_name = unity_editor_pref_key(pref_name)
    raw_bytes = value.encode("utf-8") + b"\x00"
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, reg_name, 0, winreg.REG_BINARY, raw_bytes)
        return True
    except OSError:
        return False


def is_unity_mcp_auto_start_enabled(*, subkey: str = UNITY_EDITOR_PREFS_SUBKEY) -> bool:
    return read_unity_editor_pref_bool("MCPForUnity.AutoStartOnLoad", False, subkey=subkey)


def enable_unity_mcp_auto_start(
    port: int = 8080,
    lang: str = "en",
    *,
    subkey: str = UNITY_EDITOR_PREFS_SUBKEY,
) -> tuple[bool, str]:
    """Enable MCP for Unity HTTP Auto-Start on Editor Load directly in Unity's Windows EditorPrefs."""
    is_tr = lang == "tr"
    if os.name != "nt" or winreg is None:
        return False, (
            "Otomatik Unity EditorPrefs yazımı yalnızca Windows'ta desteklenir."
            if is_tr
            else "Automatic Unity EditorPrefs configuration is only supported on Windows."
        )
    ok_all = (
        write_unity_editor_pref_bool("MCPForUnity.AutoStartOnLoad", True, subkey=subkey)
        and write_unity_editor_pref_bool("MCPForUnity.UseHttpTransport", True, subkey=subkey)
        and write_unity_editor_pref_str("MCPForUnity.HttpTransportScope", "local", subkey=subkey)
        and write_unity_editor_pref_bool("MCPForUnity.HttpServerLaunchConfirmed", True, subkey=subkey)
        and write_unity_editor_pref_bool("MCPForUnity.SetupCompleted", True, subkey=subkey)
    )
    eff_port = int(port or 8080)
    if ok_all:
        ok_all = write_unity_editor_pref_str("MCPForUnity.HttpUrl", f"http://127.0.0.1:{eff_port}", subkey=subkey)
    if ok_all:
        msg = (
            f"Unity MCP 'Auto-Start on Load' (:{eff_port}) otomatik etkinleştirildi."
            if is_tr
            else f"Enabled Unity MCP 'Auto-Start on Load' (:{eff_port}) automatically."
        )
        return True, msg
    return False, (
        "Unity EditorPrefs kayıt defteri anahtarı yazılamadı."
        if is_tr
        else "Could not write Unity EditorPrefs registry values."
    )


# ---------------------------------------------------------------------------
# PATH / Registry / Runtimes helpers
# ---------------------------------------------------------------------------


def refresh_process_path_from_registry() -> None:
    """Reload HKLM + HKCU PATH into the current process so freshly installed binaries resolve immediately."""
    if os.name != "nt" or winreg is None:
        return
    parts: list[str] = []
    home_local_bin = str(pathlib.Path.home() / ".local" / "bin")
    if os.path.isdir(home_local_bin):
        parts.append(home_local_bin)

    for root, subkey in (
        (winreg.HKEY_CURRENT_USER, r"Environment"),
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
    ):
        try:
            with winreg.OpenKey(root, subkey, 0, winreg.KEY_READ) as key:
                val, _ = winreg.QueryValueEx(key, "Path")
                if isinstance(val, str):
                    for seg in val.split(os.pathsep):
                        exp = os.path.expandvars(seg.strip().strip('"'))
                        if exp:
                            parts.append(exp)
        except OSError:
            continue

    for seg in os.environ.get("PATH", "").split(os.pathsep):
        s = seg.strip().strip('"')
        if s:
            parts.append(s)

    seen: set[str] = set()
    deduped: list[str] = []
    for p in parts:
        norm = os.path.normcase(os.path.normpath(p))
        if norm not in seen:
            seen.add(norm)
            deduped.append(p)
    if deduped:
        os.environ["PATH"] = os.pathsep.join(deduped)


def _ensure_user_path_contains(dir_path: pathlib.Path) -> None:
    """Persist ``dir_path`` into HKCU\\Environment\\Path and notify Windows shell."""
    if os.name != "nt" or winreg is None:
        return
    target = str(dir_path.resolve())
    target_norm = os.path.normcase(os.path.normpath(target))
    try:
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER,
            r"Environment",
            0,
            winreg.KEY_READ | winreg.KEY_SET_VALUE,
        ) as key:
            try:
                cur_val, cur_type = winreg.QueryValueEx(key, "Path")
                cur_str = cur_val if isinstance(cur_val, str) else ""
            except OSError:
                cur_str = ""
                cur_type = winreg.REG_EXPAND_SZ

            existing = [s.strip() for s in cur_str.split(os.pathsep) if s.strip()]
            existing_norms = {os.path.normcase(os.path.normpath(os.path.expandvars(s.strip('"')))) for s in existing}
            if target_norm not in existing_norms:
                new_path = os.pathsep.join([target, *existing]) if existing else target
                winreg.SetValueEx(key, "Path", 0, cur_type or winreg.REG_EXPAND_SZ, new_path)
                with contextlib.suppress(Exception):
                    ctypes.windll.user32.SendMessageTimeoutW(
                        0xFFFF,  # HWND_BROADCAST
                        0x001A,  # WM_SETTINGCHANGE
                        0,
                        "Environment",
                        0x0002,  # SMTO_ABORTIFHUNG
                        1500,
                        None,
                    )
    except OSError:
        pass
    refresh_process_path_from_registry()


def _quick_cmd_version(exe: str, args: list[str]) -> str:
    if not exe or not os.path.isfile(exe):
        return ""
    try:
        with without_pyinstaller_dll_dir():
            proc = subprocess.run(
                [exe, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3.5,
                creationflags=NO_WINDOW,
                env=build_isolated_child_env({}),
                close_fds=True,
            )
        out = (proc.stdout or proc.stderr or "").strip()
        if not out:
            return ""
        first = out.splitlines()[0].strip()
        m = re.search(r"(\d+\.\d+(?:\.\d+)?)", first)
        return f"v{m.group(1)}" if m else first[:24]
    except Exception:
        return ""


def inspect_runtimes(fetch_versions: bool = True) -> tuple[RuntimeReadiness, ...]:
    uv_exe = resolve_executable_no_cwd("uv")
    uvx_exe = resolve_executable_no_cwd("uvx")
    uv_ok = bool(uv_exe and os.path.isfile(uv_exe) and uvx_exe and os.path.isfile(uvx_exe))
    uv_ver = _quick_cmd_version(uv_exe, ["--version"]) if (uv_ok and fetch_versions) else ""

    node_exe = resolve_executable_no_cwd("node")
    npm_exe = resolve_executable_no_cwd("npm")
    npx_exe = resolve_executable_no_cwd("npx")
    node_ok = bool(node_exe and os.path.isfile(node_exe) and npm_exe and os.path.isfile(npm_exe) and npx_exe and os.path.isfile(npx_exe))
    node_ver = _quick_cmd_version(node_exe, ["--version"]) if (node_ok and fetch_versions) else ""

    git_exe = resolve_executable_no_cwd("git")
    git_ok = bool(git_exe and os.path.isfile(git_exe))
    git_ver = _quick_cmd_version(git_exe, ["--version"]) if (git_ok and fetch_versions) else ""

    from .plugins import resolve_dart_executable

    flutter_exe = resolve_executable_no_cwd("flutter")
    dart_exe = resolve_dart_executable()
    flutter_ok = bool((flutter_exe and os.path.isfile(flutter_exe)) or (dart_exe and os.path.isfile(dart_exe)))
    flutter_primary = flutter_exe if (flutter_exe and os.path.isfile(flutter_exe)) else dart_exe
    flutter_ver = ""
    if flutter_ok and fetch_versions:
        if dart_exe and os.path.isfile(dart_exe):
            flutter_ver = _quick_cmd_version(dart_exe, ["--version"])
        elif flutter_exe and os.path.isfile(flutter_exe):
            flutter_ver = _quick_cmd_version(flutter_exe, ["--version"])

    adb_exe = resolve_executable_no_cwd("adb")
    if not adb_exe or not os.path.isfile(adb_exe):
        sdk_candidates: list[pathlib.Path] = []
        for env_k in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
            ev = os.environ.get(env_k, "").strip()
            if ev:
                sdk_candidates.append(pathlib.Path(ev))
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            sdk_candidates.append(pathlib.Path(local_app) / "Android" / "Sdk")
        for sdk_root in sdk_candidates:
            cand_adb = sdk_root / "platform-tools" / ("adb.exe" if os.name == "nt" else "adb")
            if cand_adb.is_file():
                adb_exe = str(cand_adb)
                break
    android_ok = bool(adb_exe and os.path.isfile(adb_exe))
    android_ver = _quick_cmd_version(adb_exe, ["version"]) if (android_ok and fetch_versions) else ""

    gh_exe = resolve_executable_no_cwd("gh")
    gh_ok = bool(gh_exe and os.path.isfile(gh_exe))
    gh_ver = _quick_cmd_version(gh_exe, ["--version"]) if (gh_ok and fetch_versions) else ""

    az_exe = resolve_executable_no_cwd("az")
    az_ok = bool(az_exe and os.path.isfile(az_exe))
    az_ver = ""

    gcloud_exe = resolve_executable_no_cwd("gcloud")
    gcloud_ok = bool(gcloud_exe and os.path.isfile(gcloud_exe))
    gcloud_ver = ""

    return (
        RuntimeReadiness(
            id="uv",
            name="uv / uvx (Python MCP)",
            installed=uv_ok,
            exe_path=uv_exe if uv_ok else "",
            version=uv_ver,
            download_url=OFFICIAL_URLS["uv"],
            winget_id="astral-sh.uv",
        ),
        RuntimeReadiness(
            id="node",
            name="Node.js / npm / npx",
            installed=node_ok,
            exe_path=node_exe if node_ok else "",
            version=node_ver,
            download_url=OFFICIAL_URLS["node"],
            winget_id=WINGET_IDS["node"],
        ),
        RuntimeReadiness(
            id="git",
            name="Git",
            installed=git_ok,
            exe_path=git_exe if git_ok else "",
            version=git_ver,
            download_url=OFFICIAL_URLS["git"],
            winget_id=WINGET_IDS["git"],
        ),
        RuntimeReadiness(
            id="flutter",
            name="Flutter & Dart CLI",
            installed=flutter_ok,
            exe_path=flutter_primary if flutter_ok else "",
            version=flutter_ver,
            download_url=OFFICIAL_URLS["flutter"],
            winget_id="",
        ),
        RuntimeReadiness(
            id="android_sdk",
            name="Android SDK / ADB",
            installed=android_ok,
            exe_path=adb_exe if android_ok else "",
            version=android_ver,
            download_url=OFFICIAL_URLS["android_sdk"],
            winget_id=WINGET_IDS["android_sdk"],
        ),
        RuntimeReadiness(
            id="gh",
            name="GitHub CLI (gh)",
            installed=gh_ok,
            exe_path=gh_exe if gh_ok else "",
            version=gh_ver,
            download_url=OFFICIAL_URLS["gh"],
            winget_id=WINGET_IDS["gh"],
        ),
        RuntimeReadiness(
            id="az",
            name="Azure CLI (az)",
            installed=az_ok,
            exe_path=az_exe if az_ok else "",
            version=az_ver,
            download_url=OFFICIAL_URLS["az"],
            winget_id=WINGET_IDS["az"],
        ),
        RuntimeReadiness(
            id="gcloud",
            name="Google Cloud CLI (gcloud)",
            installed=gcloud_ok,
            exe_path=gcloud_exe if gcloud_ok else "",
            version=gcloud_ver,
            download_url=OFFICIAL_URLS["gcloud"],
            winget_id=WINGET_IDS["gcloud"],
        ),
    )


def install_uv_windows(
    lang: str = "en",
    *,
    dest_dir: pathlib.Path | None = None,
    download_url: str = "",
    progress_cb: Callable[[int, str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[bool, str]:
    """Download official Astral uv/uvx binaries into ``%USERPROFILE%\\.local\\bin`` and add to User PATH."""
    is_tr = lang == "tr"
    if os.name != "nt" and dest_dir is None:
        return False, (
            "Otomatik uv kurulumu Windows için optimize edilmiştir."
            if is_tr
            else "Automatic uv installation is optimized for Windows."
        )

    is_arm = "arm" in (platform.machine() or "").lower()
    url = download_url or (UV_RELEASE_ARM64_URL if is_arm else UV_RELEASE_X64_URL)
    target_dir = dest_dir or (pathlib.Path.home() / ".local" / "bin")
    target_dir.mkdir(parents=True, exist_ok=True)

    def _emit(pct: int, text: str) -> None:
        if progress_cb is not None:
            with contextlib.suppress(Exception):
                progress_cb(pct, text)

    _emit(2, "uv / uvx indiriliyor..." if is_tr else "Downloading uv / uvx...")
    ua = f"AIconomy/{get_current_app_version()}"
    opener = urllib.request.build_opener(_SafeCrossOriginRedirectHandler())
    req = urllib.request.Request(url, headers={"User-Agent": ua})
    try:
        with opener.open(req, timeout=45) as resp:
            total_hdr = int(resp.headers.get("Content-Length") or 0) if getattr(resp, "headers", None) else 0
            chunks: list[bytes] = []
            read_bytes = 0
            max_bytes = 64 * 1024 * 1024
            last_emit = 0.0
            while read_bytes < max_bytes:
                if cancel_event is not None and cancel_event.is_set():
                    return False, (
                        "uv / uvx kurulumu kullanıcı tarafından durduruldu."
                        if is_tr
                        else "uv / uvx installation cancelled by user."
                    )
                chunk = resp.read(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                read_bytes += len(chunk)
                now = time.monotonic()
                if total_hdr > 0 and (now - last_emit >= 0.12 or read_bytes >= total_hdr):
                    dl_pct = min(100, int(read_bytes * 100 / total_hdr))
                    bar_pct = max(5, min(85, int(5 + dl_pct * 0.80)))
                    mb_done = read_bytes / (1024 * 1024)
                    mb_tot = total_hdr / (1024 * 1024)
                    _emit(
                        bar_pct,
                        f"uv / uvx indiriliyor... %{dl_pct} ({mb_done:.1f} / {mb_tot:.1f} MB)"
                        if is_tr
                        else f"Downloading uv / uvx... {dl_pct}% ({mb_done:.1f} / {mb_tot:.1f} MB)",
                    )
                    last_emit = now
            raw_zip = b"".join(chunks)
    except Exception as exc:
        return False, (
            f"uv indirilemedi: {exc}" if is_tr else f"Failed to download uv: {exc}"
        )

    _emit(90, "uv / uvx arşivi çıkarılıyor..." if is_tr else "Extracting uv / uvx archive...")

    extracted: list[str] = []
    try:
        with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                base_name = pathlib.PurePosixPath(member.filename.replace("\\", "/")).name
                if base_name.lower() not in ("uv.exe", "uvx.exe", "uvw.exe"):
                    continue
                data = zf.read(member)
                dst = target_dir / base_name
                tmp = target_dir / f".{base_name}.tmp"
                tmp.write_bytes(data)
                os.replace(tmp, dst)
                extracted.append(base_name)
    except Exception as exc:
        return False, (
            f"uv arşivi açılamadı: {exc}" if is_tr else f"Failed to extract uv archive: {exc}"
        )

    if "uv.exe" not in {e.lower() for e in extracted} or "uvx.exe" not in {e.lower() for e in extracted}:
        return False, (
            "İndirilen uv arşivinde uv.exe / uvx.exe bulunamadı."
            if is_tr
            else "uv.exe / uvx.exe not found in downloaded archive."
        )

    if dest_dir is None:
        _ensure_user_path_contains(target_dir)

    uv_ver = _quick_cmd_version(str(target_dir / "uv.exe"), ["--version"])
    ver_note = f" ({uv_ver})" if uv_ver else ""
    msg = (
        f"uv / uvx başarıyla kuruldu{ver_note}: {target_dir}"
        if is_tr
        else f"Installed uv / uvx successfully{ver_note}: {target_dir}"
    )
    _emit(100, msg)
    return True, msg


def is_winget_available() -> bool:
    wg = resolve_executable_no_cwd("winget")
    return bool(wg and os.path.isfile(wg))


def find_android_studio_exe() -> str:
    """Locate installed Android Studio executable (`studio64.exe` / `studio.exe`) on Windows."""
    candidates: list[pathlib.Path] = []
    for env_k in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(env_k, "").strip()
        if base:
            candidates.append(pathlib.Path(base) / "Android" / "Android Studio" / "bin" / "studio64.exe")
            candidates.append(pathlib.Path(base) / "Android" / "Android Studio" / "bin" / "studio.exe")
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        candidates.append(pathlib.Path(local_app) / "Programs" / "Android Studio" / "bin" / "studio64.exe")
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return ""


def launch_android_studio(lang: str = "en") -> tuple[bool, str]:
    """Launch Android Studio cleanly (stripping PyInstaller env) so its first-run SDK wizard can install `adb`."""
    from .host_apps import clean_desktop_launch_env

    is_tr = lang == "tr"
    exe = find_android_studio_exe()
    if not exe:
        return False, (
            "Android Studio bulunamadı." if is_tr else "Android Studio executable not found."
        )
    try:
        detached = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        with without_pyinstaller_dll_dir():
            subprocess.Popen(
                [exe],
                cwd=str(pathlib.Path(exe).parent),
                env=clean_desktop_launch_env(),
                creationflags=detached,
                close_fds=True,
            )
        return True, (
            "Android Studio açıldı — ilk açılış sihirbazından Android SDK (adb) kurulumunu tamamlayıp Yeniden Tara'ya tıklayın."
            if is_tr
            else "Android Studio launched — complete its Android SDK (adb) setup wizard, then click Rescan."
        )
    except Exception as exc:
        return False, (
            f"Android Studio başlatılamadı: {exc}" if is_tr else f"Could not launch Android Studio: {exc}"
        )


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_WINGET_SIZE_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(B|KB|KiB|MB|MiB|GB|GiB)\s*/\s*(\d+(?:[.,]\d+)?)\s*(B|KB|KiB|MB|MiB|GB|GiB)",
    re.IGNORECASE,
)
_WINGET_PCT_RE = re.compile(r"\b(\d{1,3})\s*%")
_UNIT_MULT: dict[str, float] = {
    "b": 1.0,
    "kb": 1024.0,
    "kib": 1024.0,
    "mb": 1024.0**2,
    "mib": 1024.0**2,
    "gb": 1024.0**3,
    "gib": 1024.0**3,
}


def parse_winget_progress_line(line: str, display_name: str, is_tr: bool = False) -> tuple[int, str] | None:
    """Parse a single winget stdout/stderr progress or phase line into ``(bar_percent, status_label)``."""
    clean = _ANSI_ESCAPE_RE.sub("", line or "").strip()
    if not clean:
        return None

    m_sz = _WINGET_SIZE_RE.search(clean)
    if m_sz:
        try:
            cur_v = float(m_sz.group(1).replace(",", "."))
            cur_u = m_sz.group(2)
            tot_v = float(m_sz.group(3).replace(",", "."))
            tot_u = m_sz.group(4)
            cur_b = cur_v * _UNIT_MULT.get(cur_u.lower(), 1.0)
            tot_b = tot_v * _UNIT_MULT.get(tot_u.lower(), 1.0)
            if tot_b > 0:
                dl_pct = max(0, min(100, int(cur_b * 100.0 / tot_b)))
                bar_pct = max(5, min(85, int(5 + dl_pct * 0.80)))
                lbl = (
                    f"{display_name} indiriliyor... %{dl_pct} ({m_sz.group(1)} {cur_u} / {m_sz.group(3)} {tot_u})"
                    if is_tr
                    else f"Downloading {display_name}... {dl_pct}% ({m_sz.group(1)} {cur_u} / {m_sz.group(3)} {tot_u})"
                )
                return bar_pct, lbl
        except ValueError:
            pass

    m_pct = _WINGET_PCT_RE.search(clean)
    if m_pct:
        dl_pct = max(0, min(100, int(m_pct.group(1))))
        bar_pct = max(5, min(85, int(5 + dl_pct * 0.80)))
        lbl = (
            f"{display_name} indiriliyor... %{dl_pct}"
            if is_tr
            else f"Downloading {display_name}... {dl_pct}%"
        )
        return bar_pct, lbl

    low = clean.lower()
    if "successfully installed" in low or "başarıyla yüklendi" in low:
        return 100, (f"{display_name} kurulumu tamamlandı." if is_tr else f"{display_name} installation complete.")
    if "starting package install" in low or "paket yüklemesi başlatılıyor" in low:
        return 92, (
            f"{display_name} kuruluyor... (Windows yükleyicisi çalışıyor)"
            if is_tr
            else f"Installing {display_name}... (running installer)"
        )
    if "successfully verified installer hash" in low or "yükleyici karması başarıyla doğrulandı" in low:
        return 88, (
            f"{display_name} dosyası doğrulandı, kurulum başlatılıyor..."
            if is_tr
            else f"{display_name} hash verified, starting installer..."
        )
    if low.startswith("downloading ") or "indiriliyor" in low:
        return 6, (f"{display_name} indiriliyor..." if is_tr else f"Downloading {display_name}...")
    if low.startswith("found ") or "bulundu" in low:
        return 4, (
            f"{display_name} paketi bulundu, indirme başlatılıyor..."
            if is_tr
            else f"Found {display_name} package, starting download..."
        )
    return None


def install_winget_package(
    pkg_id: str,
    display_name: str,
    fallback_url: str = "",
    lang: str = "en",
    progress_cb: Callable[[int, str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[bool, str]:
    """Install a Windows software prerequisite via ``winget`` with live download/install progress reporting."""
    is_tr = lang == "tr"
    wg = resolve_executable_no_cwd("winget")
    if not (wg and os.path.isfile(wg)):
        if fallback_url:
            with contextlib.suppress(Exception):
                webbrowser.open(fallback_url)
        return False, (
            f"winget bulunamadı; {display_name} indirme sayfası tarayıcıda açıldı."
            if is_tr
            else f"winget not found; opened the official {display_name} download page."
        )

    def _emit(pct: int, text: str) -> None:
        if progress_cb is not None:
            with contextlib.suppress(Exception):
                progress_cb(pct, text)

    _emit(2, f"{display_name} paketi aranıyor..." if is_tr else f"Locating {display_name} package...")
    cmd = [
        wg,
        "install",
        "--id",
        pkg_id,
        "-e",
        "--accept-package-agreements",
        "--accept-source-agreements",
        "--disable-interactivity",
    ]
    collected: list[str] = []
    rc = -1
    try:
        with without_pyinstaller_dll_dir():
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                creationflags=NO_WINDOW,
                env=build_isolated_child_env({}),
                close_fds=True,
            )
        deadline = time.monotonic() + 900.0
        buf = ""
        last_pct = 2
        if proc.stdout is not None:
            def _kill_proc_tree(p: subprocess.Popen[Any]) -> None:
                try:
                    import psutil

                    parent = psutil.Process(p.pid)
                    for ch in parent.children(recursive=True):
                        with contextlib.suppress(Exception):
                            ch.kill()
                except Exception:
                    pass
                with contextlib.suppress(Exception):
                    p.kill()

            if cancel_event is not None:
                def _cancel_watch() -> None:
                    while proc.poll() is None:
                        if cancel_event.is_set():
                            _kill_proc_tree(proc)
                            return
                        time.sleep(0.15)

                threading.Thread(target=_cancel_watch, daemon=True).start()

            while True:
                if cancel_event is not None and cancel_event.is_set():
                    _kill_proc_tree(proc)
                    return False, (
                        f"{display_name} kurulumu kullanıcı tarafından durduruldu."
                        if is_tr
                        else f"{display_name} installation cancelled by user."
                    )
                if time.monotonic() > deadline:
                    _kill_proc_tree(proc)
                    return False, (
                        f"{display_name} kurulumu zaman aşımına uğradı."
                        if is_tr
                        else f"{display_name} installation timed out."
                    )
                chunk = proc.stdout.read(256)
                if not chunk:
                    break
                buf += chunk.decode("utf-8", errors="replace")
                while "\r" in buf or "\n" in buf:
                    idx_r = buf.find("\r")
                    idx_n = buf.find("\n")
                    sep_idx = min(i for i in (idx_r, idx_n) if i >= 0)
                    line = buf[:sep_idx]
                    buf = buf[sep_idx + 1 :]
                    stripped = _ANSI_ESCAPE_RE.sub("", line).strip()
                    if stripped:
                        collected.append(stripped)
                        if len(collected) > 200:
                            del collected[:100]
                        parsed = parse_winget_progress_line(stripped, display_name, is_tr=is_tr)
                        if parsed is not None:
                            pct, lbl = parsed
                            if pct >= last_pct:
                                last_pct = pct
                                _emit(pct, lbl)
            if cancel_event is not None and cancel_event.is_set():
                return False, (
                    f"{display_name} kurulumu kullanıcı tarafından durduruldu."
                    if is_tr
                    else f"{display_name} installation cancelled by user."
                )
            if buf.strip():
                stripped = _ANSI_ESCAPE_RE.sub("", buf).strip()
                collected.append(stripped)
                parsed = parse_winget_progress_line(stripped, display_name, is_tr=is_tr)
                if parsed is not None:
                    _emit(max(last_pct, parsed[0]), parsed[1])
        rc = proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        return False, (
            f"{display_name} kurulumu zaman aşımına uğradı."
            if is_tr
            else f"{display_name} installation timed out."
        )
    except Exception as exc:
        return False, (
            f"{display_name} kurulumu başlatılamadı: {exc}"
            if is_tr
            else f"Could not start {display_name} installation: {exc}"
        )

    refresh_process_path_from_registry()
    comb = "\n".join(collected).strip()
    low = comb.lower()
    if rc == 0 or "already installed" in low or "no available upgrade found" in low:
        if pkg_id == WINGET_IDS.get("android_sdk"):
            adb_now = resolve_executable_no_cwd("adb")
            local_app = os.environ.get("LOCALAPPDATA", "").strip()
            default_adb = pathlib.Path(local_app) / "Android" / "Sdk" / "platform-tools" / "adb.exe" if local_app else None
            has_adb = bool((adb_now and os.path.isfile(adb_now)) or (default_adb and default_adb.is_file()))
            if not has_adb and find_android_studio_exe():
                launched, _lmsg = launch_android_studio(lang=lang)
                if launched:
                    done_msg = (
                        "Android Studio kuruldu ve SDK kurulumu için otomatik açıldı — sihirbazı bitirip Yeniden Tara'ya tıklayın."
                        if is_tr
                        else "Android Studio installed and launched automatically for SDK setup — finish its wizard, then click Rescan."
                    )
                    _emit(100, done_msg)
                    return True, done_msg
        _emit(100, f"{display_name} kuruldu ve PATH yenilendi." if is_tr else f"{display_name} installed and PATH refreshed.")
        return True, (
            f"{display_name} kuruldu ve PATH yenilendi."
            if is_tr
            else f"{display_name} installed and PATH refreshed."
        )

    first_err = next((ln.strip() for ln in reversed(collected) if ln.strip()), f"exit {rc}")
    if fallback_url:
        with contextlib.suppress(Exception):
            webbrowser.open(fallback_url)
    return False, (
        f"{display_name} winget kurulumu tamamlanamadı ({first_err}); indirme sayfası açıldı."
        if is_tr
        else f"winget install for {display_name} did not complete ({first_err}); opened official download page."
    )


def open_official_download(key: str) -> bool:
    url = OFFICIAL_URLS.get(key, "")
    if not url:
        return False
    try:
        return bool(webbrowser.open(url))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# AI Clients (3-state detection + zero-touch initialization)
# ---------------------------------------------------------------------------


def _find_agy_exe(local_app: pathlib.Path) -> str:
    for cand in (
        local_app / "Programs" / "Antigravity" / "Antigravity.exe",
        pathlib.Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Antigravity" / "Antigravity.exe",
    ):
        if cand.is_file():
            return str(cand)
    found = resolve_executable_no_cwd("antigravity")
    return found if (found and os.path.isfile(found)) else ""


def _find_cursor_exe(local_app: pathlib.Path) -> str:
    for cand in (
        local_app / "Programs" / "cursor" / "Cursor.exe",
        local_app / "cursor" / "Cursor.exe",
        pathlib.Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "cursor" / "Cursor.exe",
    ):
        if cand.is_file():
            return str(cand)
    found = resolve_executable_no_cwd("cursor")
    return found if (found and os.path.isfile(found)) else ""


def _find_codex_exe(local_app: pathlib.Path, *, check_global_paths: bool = True) -> str:
    if check_global_paths:
        found = resolve_executable_no_cwd("codex")
        if found and os.path.isfile(found):
            return found
        chat_exe = local_app / "Microsoft" / "WindowsApps" / "ChatGPT.exe"
        if chat_exe.exists():
            return str(chat_exe)
    return ""


def _find_claude_exe(local_app: pathlib.Path, *, check_global_paths: bool = True) -> str:
    if check_global_paths:
        found = resolve_executable_no_cwd("claude")
        if found and os.path.isfile(found):
            return found
        for cand in (
            local_app / "AnthropicClaude" / "claude.exe",
            local_app / "Programs" / "claude-desktop" / "Claude.exe",
        ):
            if cand.is_file():
                return str(cand)
    return ""


def inspect_ai_clients(
    home_dir: pathlib.Path | None = None,
    local_app_dir: pathlib.Path | None = None,
) -> tuple[ClientReadiness, ...]:
    """Inspect all 4 supported AI clients with accurate 3-state status (ready | installed_unopened | not_installed)."""
    home = home_dir or pathlib.Path.home()
    isolated = home_dir is not None
    if local_app_dir is not None:
        local_app = local_app_dir
    elif isolated:
        local_app = home / "AppData" / "Local"
    else:
        local_app = pathlib.Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))

    # AGY (Google Antigravity)
    agy_cfg = home / ".gemini" / "config" / "mcp_config.json"
    agy_dir_ready = agy_cfg.is_file() or (home / ".gemini" / "config").is_dir()
    agy_exe = _find_agy_exe(local_app) if not isolated else (
        str(local_app / "Programs" / "Antigravity" / "Antigravity.exe")
        if (local_app / "Programs" / "Antigravity" / "Antigravity.exe").is_file()
        else ""
    )
    agy_app_dir = (local_app / "Programs" / "Antigravity").is_dir() or (home / ".gemini").is_dir()
    if agy_dir_ready:
        agy_state = "ready"
    elif agy_exe or agy_app_dir:
        agy_state = "installed_unopened"
    else:
        agy_state = "not_installed"

    # CDX (OpenAI Codex)
    cdx_cfg = home / ".codex" / "config.toml"
    cdx_dir_ready = cdx_cfg.is_file() or (home / ".codex").is_dir()
    cdx_exe = _find_codex_exe(local_app, check_global_paths=not isolated)
    if cdx_dir_ready:
        cdx_state = "ready"
    elif cdx_exe:
        cdx_state = "installed_unopened"
    else:
        cdx_state = "not_installed"

    # CLD (Claude Code)
    cld_cfg = home / ".claude.json"
    cld_dir_ready = cld_cfg.is_file() or (home / ".claude").is_dir()
    cld_exe = _find_claude_exe(local_app, check_global_paths=not isolated)
    if cld_dir_ready:
        cld_state = "ready"
    elif cld_exe:
        cld_state = "installed_unopened"
    else:
        cld_state = "not_installed"

    # CUR (Cursor)
    cur_cfg = home / ".cursor" / "mcp.json"
    cur_dir_ready = cur_cfg.is_file() or (home / ".cursor").is_dir()
    cur_exe = _find_cursor_exe(local_app) if not isolated else (
        str(local_app / "Programs" / "cursor" / "Cursor.exe")
        if (local_app / "Programs" / "cursor" / "Cursor.exe").is_file()
        else ""
    )
    cur_app_dir = (local_app / "Programs" / "cursor").is_dir() or (local_app / "cursor").is_dir()
    if cur_dir_ready:
        cur_state = "ready"
    elif cur_exe or cur_app_dir:
        cur_state = "installed_unopened"
    else:
        cur_state = "not_installed"

    return (
        ClientReadiness("AGY", "Google Antigravity", agy_state, agy_exe, str(agy_cfg), OFFICIAL_URLS["AGY"], WINGET_IDS["AGY"]),
        ClientReadiness("CDX", "OpenAI Codex", cdx_state, cdx_exe, str(cdx_cfg), OFFICIAL_URLS["CDX"], WINGET_IDS["CDX"]),
        ClientReadiness("CLD", "Claude Code", cld_state, cld_exe, str(cld_cfg), OFFICIAL_URLS["CLD"], WINGET_IDS["CLD"]),
        ClientReadiness("CUR", "Cursor", cur_state, cur_exe, str(cur_cfg), OFFICIAL_URLS["CUR"], WINGET_IDS["CUR"]),
    )


def initialize_ai_client_config(
    code: str,
    home_dir: pathlib.Path | None = None,
    lang: str = "en",
) -> tuple[bool, str]:
    """Create minimal valid config skeleton for an AI client that has never been opened yet (non-destructive)."""
    is_tr = lang == "tr"
    home = home_dir or pathlib.Path.home()
    try:
        if code == "AGY":
            cfg = home / ".gemini" / "config" / "mcp_config.json"
            (home / ".gemini" / "config" / "skills").mkdir(parents=True, exist_ok=True)
            (home / ".gemini" / "config" / "plugins").mkdir(parents=True, exist_ok=True)
            if not cfg.exists():
                cfg.write_text('{\n  "mcpServers": {}\n}\n', encoding="utf-8")
        elif code == "CDX":
            cfg = home / ".codex" / "config.toml"
            cfg.parent.mkdir(parents=True, exist_ok=True)
            if not cfg.exists():
                cfg.write_text("", encoding="utf-8")
        elif code == "CLD":
            cfg = home / ".claude.json"
            (home / ".claude").mkdir(parents=True, exist_ok=True)
            if not cfg.exists():
                cfg.write_text('{\n  "mcpServers": {}\n}\n', encoding="utf-8")
        elif code == "CUR":
            cfg = home / ".cursor" / "mcp.json"
            cfg.parent.mkdir(parents=True, exist_ok=True)
            if not cfg.exists():
                cfg.write_text('{\n  "mcpServers": {}\n}\n', encoding="utf-8")
        else:
            return False, (f"Bilinmeyen istemci: {code}" if is_tr else f"Unknown client: {code}")
        msg = (
            f"{code} config klasörü hazırlandı: {cfg}"
            if is_tr
            else f"Initialized {code} config directory: {cfg}"
        )
        return True, msg
    except OSError as exc:
        return False, (
            f"{code} config oluşturulamadı: {exc}" if is_tr else f"Could not initialize {code} config: {exc}"
        )


def launch_ai_client_app(code: str, lang: str = "en") -> tuple[bool, str]:
    """Launch an installed GUI AI coding client (Antigravity / Cursor)."""
    from .host_apps import clean_desktop_launch_env, without_pyinstaller_dll_dir

    is_tr = lang == "tr"
    clients = {c.code: c for c in inspect_ai_clients()}
    c = clients.get(code)
    if c is None or not c.exe_path or not os.path.isfile(c.exe_path):
        return False, (
            f"{code} uygulaması bilgisayarda bulunamadı."
            if is_tr
            else f"{code} executable was not found on this machine."
        )
    try:
        with without_pyinstaller_dll_dir():
            subprocess.Popen([c.exe_path], env=clean_desktop_launch_env(), close_fds=True)
        return True, (
            f"{c.name} başlatıldı." if is_tr else f"Launched {c.name}."
        )
    except Exception as exc:
        return False, (
            f"{c.name} başlatılamadı: {exc}" if is_tr else f"Could not launch {c.name}: {exc}"
        )


# ---------------------------------------------------------------------------
# Unity discovery, UPM package & server installation
# ---------------------------------------------------------------------------


def natural_version_key(val: Any) -> tuple[Any, ...]:
    parts = re.split(r"(\d+)", str(val))
    return tuple(int(p) if p.isdigit() else p.lower() for p in parts)


_natural_ver_key = natural_version_key


def find_unity_hub_exe() -> pathlib.Path | None:
    local_app = pathlib.Path(os.environ.get("LOCALAPPDATA", str(pathlib.Path.home() / "AppData" / "Local")))
    for cand in (
        pathlib.Path(r"C:\Program Files\Unity Hub\Unity Hub.exe"),
        pathlib.Path(r"C:\Program Files (x86)\Unity Hub\Unity Hub.exe"),
        local_app / "Programs" / "Unity Hub" / "Unity Hub.exe",
    ):
        if cand.is_file():
            return cand
    return None


def find_unity_editors(*, appdata_dir: pathlib.Path | None = None) -> list[pathlib.Path]:
    roots: list[pathlib.Path] = [pathlib.Path(r"C:\Program Files\Unity\Hub\Editor")]
    appdata = appdata_dir or pathlib.Path(os.environ.get("APPDATA", str(pathlib.Path.home() / "AppData" / "Roaming")))
    sec_file = appdata / "UnityHub" / "secondaryInstallPath.json"
    if sec_file.is_file():
        with contextlib.suppress(Exception):
            raw = sec_file.read_text(encoding="utf-8", errors="ignore").strip()
            parsed = json.loads(raw) if raw else ""
            if isinstance(parsed, str) and parsed.strip():
                roots.append(pathlib.Path(parsed.strip()))
            elif isinstance(parsed, dict):
                for v in parsed.values():
                    if isinstance(v, str) and v.strip():
                        roots.append(pathlib.Path(v.strip()))

    found: list[pathlib.Path] = []
    seen: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        for cand in root.glob("*/Editor/Unity.exe"):
            if cand.is_file():
                norm = os.path.normcase(str(cand.resolve()))
                if norm not in seen:
                    seen.add(norm)
                    found.append(cand)
    if not found:
        exe_path = resolve_executable_no_cwd("Unity")
        if exe_path and os.path.isfile(exe_path):
            found.append(pathlib.Path(exe_path))
    found.sort(key=lambda p: _natural_ver_key(p.parent.parent.name), reverse=True)
    return found


def discover_unity_hub_projects(*, appdata_dir: pathlib.Path | None = None) -> list[pathlib.Path]:
    """Read Unity Hub's ``hub.db`` and ``projects-v1.json`` (read-only) to discover valid local Unity projects."""
    import sqlite3

    appdata = appdata_dir or pathlib.Path(os.environ.get("APPDATA", str(pathlib.Path.home() / "AppData" / "Roaming")))
    out: list[tuple[int, pathlib.Path]] = []
    seen: set[str] = set()

    def _add_candidate(p_str: str, ts: int) -> None:
        if not p_str:
            return
        p_obj = pathlib.Path(p_str)
        if not p_obj.is_dir():
            return
        if not (
            (p_obj / "ProjectSettings" / "ProjectVersion.txt").is_file()
            or ((p_obj / "Assets").is_dir() and (p_obj / "Packages").is_dir())
        ):
            return
        norm = os.path.normcase(str(p_obj.resolve()))
        if norm not in seen:
            seen.add(norm)
            out.append((ts, p_obj))

    # 1. Unity Hub 3.x SQLite database (%APPDATA%\UnityHub\hub.db)
    hub_db = appdata / "UnityHub" / "hub.db"
    if hub_db.is_file():
        con = None
        try:
            con = sqlite3.connect(f"file:{hub_db.as_posix()}?mode=ro", uri=True, timeout=1.0)
            for row in con.execute("SELECT * FROM projects").fetchall():
                if not row:
                    continue
                p_str = str(row[0] or "").strip()
                ts = 0
                if len(row) >= 3 and isinstance(row[2], (int, float)):
                    ts = int(row[2])
                if len(row) >= 2 and isinstance(row[1], str) and row[1].startswith("{"):
                    with contextlib.suppress(Exception):
                        meta = json.loads(row[1])
                        if isinstance(meta, dict):
                            p_str = str(meta.get("path") or p_str).strip()
                            ts = max(ts, int(meta.get("lastModified", 0) or 0))
                _add_candidate(p_str, ts)
        except Exception:
            pass
        finally:
            if con is not None:
                with contextlib.suppress(Exception):
                    con.close()

    # 2. Legacy Unity Hub JSON (%APPDATA%\UnityHub\projects-v1.json)
    hub_json = appdata / "UnityHub" / "projects-v1.json"
    if hub_json.is_file():
        try:
            doc = json.loads(hub_json.read_text(encoding="utf-8", errors="replace"))
            data = doc.get("data") if isinstance(doc, dict) else None
            if isinstance(data, dict):
                for key_path, entry in data.items():
                    p_str = str((entry.get("path") if isinstance(entry, dict) else "") or key_path).strip()
                    ts = int(entry.get("lastModified", 0) or 0) if isinstance(entry, dict) else 0
                    _add_candidate(p_str, ts)
        except Exception:
            pass

    out.sort(key=lambda item: item[0], reverse=True)
    return [p for _ts, p in out]


def inspect_unity_project_mcp(proj_dir: pathlib.Path | str | None) -> tuple[bool, str]:
    if not proj_dir:
        return False, ""
    manifest = pathlib.Path(proj_dir) / "Packages" / "manifest.json"
    if not manifest.is_file():
        return False, ""
    try:
        doc = json.loads(manifest.read_text(encoding="utf-8", errors="replace"))
        deps = doc.get("dependencies") if isinstance(doc, dict) else None
        if isinstance(deps, dict) and UNITY_MCP_UPM_KEY in deps:
            return True, str(deps[UNITY_MCP_UPM_KEY])
    except Exception:
        pass
    return False, ""


def install_unity_mcp_upm_package(proj_dir: pathlib.Path | str, lang: str = "en") -> tuple[bool, str]:
    """Atomically add ``com.coplaydev.unity-mcp`` to a Unity project's ``Packages/manifest.json`` (with backup)."""
    is_tr = lang == "tr"
    p_root = pathlib.Path(proj_dir)
    manifest = p_root / "Packages" / "manifest.json"
    if not manifest.is_file():
        return False, (
            f"Geçerli Unity projesi bulunamadı (Packages/manifest.json yok): {p_root}"
            if is_tr
            else f"Valid Unity project not found (missing Packages/manifest.json): {p_root}"
        )
    try:
        orig_txt = manifest.read_text(encoding="utf-8-sig")
        doc = json.loads(orig_txt)
        if not isinstance(doc, dict):
            raise ValueError("manifest.json root must be an object")
        deps = doc.setdefault("dependencies", {})
        if not isinstance(deps, dict):
            raise ValueError("dependencies must be an object")
        if UNITY_MCP_UPM_KEY in deps:
            return True, (
                f"Unity MCP paketi projede zaten kurulu ({p_root.name})."
                if is_tr
                else f"Unity MCP package is already installed in {p_root.name}."
            )

        # Preserve user's key order by inserting at the top of dependencies
        new_deps = {UNITY_MCP_UPM_KEY: UNITY_MCP_UPM_URL}
        new_deps.update(deps)
        doc["dependencies"] = new_deps
        serialized = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
        json.loads(serialized)

        bak = manifest.with_name("manifest.json.aiconomy.bak")
        if not bak.exists():
            shutil.copyfile(manifest, bak)
        fd, tmp_name = tempfile.mkstemp(prefix=".manifest.", suffix=".tmp", dir=str(manifest.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                fh.write(serialized)
            os.replace(tmp_name, manifest)
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise

        return True, (
            f"'{UNITY_MCP_UPM_KEY}' paketi '{p_root.name}' projesine eklendi. Unity açıldığında paketi otomatik indirecek."
            if is_tr
            else f"Added '{UNITY_MCP_UPM_KEY}' to '{p_root.name}'. Unity will download it automatically on open."
        )
    except Exception as exc:
        return False, (
            f"manifest.json güncellenemedi: {exc}" if is_tr else f"Failed to update manifest.json: {exc}"
        )


def find_unity_mcp_server_exe(*, home_dir: pathlib.Path | None = None) -> pathlib.Path | None:
    home = home_dir or pathlib.Path.home()
    local_bin = home / ".local" / "bin"
    for nm in ("mcp-for-unity.exe", "unity-mcp.exe"):
        cand = local_bin / nm
        if cand.is_file():
            return cand
    if home_dir is None:
        for nm in ("mcp-for-unity", "unity-mcp"):
            found = resolve_executable_no_cwd(nm)
            if found and os.path.isfile(found):
                return pathlib.Path(found)
    return None


def install_unity_mcp_server(lang: str = "en", port: int = 8080) -> tuple[bool, str]:
    """Install ``mcpforunityserver`` via ``uv`` (installing ``uv`` automatically first if missing)."""
    is_tr = lang == "tr"
    uv_exe = resolve_executable_no_cwd("uv")
    if not (uv_exe and os.path.isfile(uv_exe)):
        ok_uv, msg_uv = install_uv_windows(lang=lang)
        if not ok_uv:
            return False, msg_uv
        uv_exe = resolve_executable_no_cwd("uv")
    if not (uv_exe and os.path.isfile(uv_exe)):
        return False, ("uv bulunamadı." if is_tr else "uv executable not found.")

    try:
        with without_pyinstaller_dll_dir():
            proc = subprocess.run(
                [uv_exe, "tool", "install", "--python", "3.12", "--upgrade", "mcpforunityserver"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
                creationflags=NO_WINDOW,
                env=build_isolated_child_env({}),
                close_fds=True,
            )
    except Exception as exc:
        return False, (f"Unity MCP sunucu kurulum hatası: {exc}" if is_tr else f"Unity MCP server install error: {exc}")

    comb = (proc.stdout + "\n" + proc.stderr).strip()
    if proc.returncode == 0 or "already installed" in comb.lower():
        enable_unity_mcp_auto_start(int(port or 8080), lang=lang)
        return True, (
            "Unity MCP sunucusu (mcpforunityserver) kuruldu ve Auto-Start etkinleştirildi."
            if is_tr
            else "Installed Unity MCP server (mcpforunityserver) and enabled Auto-Start."
        )
    err = (proc.stderr.strip() or proc.stdout.strip() or "uv tool install error").splitlines()[0]
    return False, (f"Unity MCP sunucu kurulamadı: {err}" if is_tr else f"Unity MCP server install failed: {err}")


def inspect_unity_readiness(
    projects_map: dict[str, str] | None = None,
    *,
    appdata_dir: pathlib.Path | None = None,
    home_dir: pathlib.Path | None = None,
    subkey: str = UNITY_EDITOR_PREFS_SUBKEY,
) -> UnityReadiness:
    hub = find_unity_hub_exe() if appdata_dir is None else None
    editors = find_unity_editors(appdata_dir=appdata_dir) if appdata_dir is None else []
    discovered = discover_unity_hub_projects(appdata_dir=appdata_dir)

    chosen_proj = ""
    for p_str in (projects_map or {}).values():
        p_obj = pathlib.Path(p_str)
        if p_obj.is_dir() and (
            (p_obj / "ProjectSettings" / "ProjectVersion.txt").is_file()
            or ((p_obj / "Assets").is_dir() and (p_obj / "Packages").is_dir())
        ):
            chosen_proj = str(p_obj)
            break
    if not chosen_proj and discovered:
        chosen_proj = str(discovered[0])

    has_upm, _upm_val = inspect_unity_project_mcp(chosen_proj)
    srv_exe = find_unity_mcp_server_exe(home_dir=home_dir)
    auto_on = is_unity_mcp_auto_start_enabled(subkey=subkey)
    vers = tuple(e.parent.parent.name for e in editors[:5])
    return UnityReadiness(
        hub_installed=hub is not None,
        hub_exe=str(hub) if hub else "",
        editor_installed=bool(editors),
        editor_exe=str(editors[0]) if editors else "",
        editor_versions=vers,
        project_path=chosen_proj,
        project_has_upm=has_upm,
        server_installed=srv_exe is not None,
        server_exe=str(srv_exe) if srv_exe else "",
        auto_start_enabled=auto_on,
        discovered_projects=tuple(str(p) for p in discovered[:6]),
    )


# ---------------------------------------------------------------------------
# Blender discovery & Addon installation
# ---------------------------------------------------------------------------


def find_blender_installations() -> list[pathlib.Path]:
    found: list[pathlib.Path] = []
    seen: set[str] = set()

    def _add(p: pathlib.Path) -> None:
        if p.is_file():
            norm = os.path.normcase(str(p.resolve()))
            if norm not in seen:
                seen.add(norm)
                found.append(p)

    base = pathlib.Path(r"C:\Program Files\Blender Foundation")
    if base.is_dir():
        for cand in base.glob("Blender */blender.exe"):
            _add(cand)
    for steam_cand in (
        pathlib.Path(r"C:\Program Files (x86)\Steam\steamapps\common\Blender\blender.exe"),
        pathlib.Path(r"D:\SteamLibrary\steamapps\common\Blender\blender.exe"),
    ):
        _add(steam_cand)
    exe_p = resolve_executable_no_cwd("blender")
    if exe_p:
        _add(pathlib.Path(exe_p))

    found.sort(key=lambda p: _natural_ver_key(p.parent.name), reverse=True)
    return found


def inspect_blender_mcp_addon(*, appdata_dir: pathlib.Path | None = None) -> tuple[bool, list[pathlib.Path]]:
    appdata = appdata_dir or pathlib.Path(os.environ.get("APPDATA", str(pathlib.Path.home() / "AppData" / "Roaming")))
    b_root = appdata / "Blender Foundation" / "Blender"
    if not b_root.is_dir():
        return False, []
    hits: list[pathlib.Path] = []
    for ver_dir in sorted(b_root.iterdir(), key=lambda p: _natural_ver_key(p.name), reverse=True):
        if not ver_dir.is_dir():
            continue
        for rel in (
            pathlib.Path("scripts") / "addons" / "blender_mcp.py",
            pathlib.Path("scripts") / "addons" / "addon.py",
            pathlib.Path("scripts") / "addons" / "blender_mcp" / "__init__.py",
            pathlib.Path("extensions") / "user_default" / "blender_mcp" / "__init__.py",
        ):
            cand = ver_dir / rel
            if cand.is_file():
                hits.append(cand)
    return bool(hits), hits


def inspect_blender_mcp_addon_versions(
    *,
    appdata_dir: pathlib.Path | None = None,
    localappdata_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Compare installed Blender `blender_mcp.py` addon version/protocol against bundled `mcp-for-blender` package."""
    ok, paths = inspect_blender_mcp_addon(appdata_dir=appdata_dir)
    installed_ver = ""
    installed_proto = 0
    addon_path = str(paths[0]) if paths else ""
    ver_re = re.compile(r'"version"\s*:\s*\(\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*(\d+))?\s*\)')
    proto_re = re.compile(r"(?m)^\s*ADDON_PROTOCOL_VERSION\s*=\s*(\d+)")
    exp_proto_re = re.compile(r"(?m)^\s*EXPECTED_ADDON_PROTOCOL_VERSION\s*=\s*(\d+)")

    if paths:
        try:
            head = paths[0].read_text(encoding="utf-8", errors="ignore")[:8192]
            mv = ver_re.search(head)
            if mv:
                parts = [p for p in mv.groups() if p is not None]
                installed_ver = ".".join(parts)
            mp = proto_re.search(head)
            if mp:
                installed_proto = int(mp.group(1))
        except Exception:
            pass

    expected_proto = 0
    expected_ver = ""
    roaming = appdata_dir or pathlib.Path(os.environ.get("APPDATA", str(pathlib.Path.home() / "AppData" / "Roaming")))
    local_app = localappdata_dir or pathlib.Path(os.environ.get("LOCALAPPDATA", str(pathlib.Path.home() / "AppData" / "Local")))
    search_roots: list[pathlib.Path] = [
        roaming / "uv" / "tools" / "mcp-for-blender" / "Lib" / "site-packages" / "blender_mcp",
        roaming / "uv" / "tools" / "blender-mcp" / "Lib" / "site-packages" / "blender_mcp",
    ]
    uv_arch = local_app / "uv" / "cache" / "archive-v0"
    if uv_arch.is_dir():
        try:
            for item in uv_arch.iterdir():
                cand = item / "Lib" / "site-packages" / "blender_mcp"
                if cand.is_dir():
                    search_roots.append(cand)
        except OSError:
            pass

    for bm_dir in search_roots:
        am_file = bm_dir / "addon_manager.py"
        if not am_file.is_file():
            continue
        try:
            am_txt = am_file.read_text(encoding="utf-8", errors="ignore")[:4096]
            mep = exp_proto_re.search(am_txt)
            if mep:
                cand_p = int(mep.group(1))
                if cand_p >= expected_proto:
                    expected_proto = cand_p
                    bundled = bm_dir / "bundled" / "addon.py"
                    if bundled.is_file():
                        b_head = bundled.read_text(encoding="utf-8", errors="ignore")[:4096]
                        mbv = ver_re.search(b_head)
                        if mbv:
                            expected_ver = ".".join(p for p in mbv.groups() if p is not None)
        except Exception:
            continue

    outdated = bool(ok and expected_proto > 0 and installed_proto > 0 and installed_proto < expected_proto)
    return {
        "installed": ok,
        "addon_path": addon_path,
        "installed_version": installed_ver,
        "installed_protocol": installed_proto,
        "expected_version": expected_ver,
        "expected_protocol": expected_proto,
        "outdated": outdated,
    }


def install_and_enable_blender_addon(
    blender_exe: pathlib.Path | str | None = None,
    lang: str = "en",
    *,
    package_spec: str = "",
) -> tuple[bool, str]:
    """Install/update ``blender_mcp.py`` into Blender via ``uvx --refresh mcp-for-blender install-addon`` and enable it."""
    from .host_apps import clean_desktop_launch_env

    is_tr = lang == "tr"
    b_exe = pathlib.Path(blender_exe) if blender_exe else None
    if b_exe is None:
        installs = find_blender_installations()
        b_exe = installs[0] if installs else None
    if b_exe is None or not b_exe.is_file():
        return False, (
            "Blender kurulumu bulunamadı. Önce Blender kurun."
            if is_tr
            else "Blender installation not found. Please install Blender first."
        )

    uvx_exe = resolve_executable_no_cwd("uvx")
    if not (uvx_exe and os.path.isfile(uvx_exe)):
        ok_uv, msg_uv = install_uv_windows(lang=lang)
        if not ok_uv:
            return False, msg_uv
        uvx_exe = resolve_executable_no_cwd("uvx")
    if not (uvx_exe and os.path.isfile(uvx_exe)):
        return False, ("uvx bulunamadı." if is_tr else "uvx executable not found.")

    eff_spec = (package_spec or "").strip() or "mcp-for-blender"
    try:
        with without_pyinstaller_dll_dir():
            proc = subprocess.run(
                [uvx_exe, "--refresh", eff_spec, "install-addon"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
                creationflags=NO_WINDOW,
                env=build_isolated_child_env({}),
                close_fds=True,
            )
    except Exception as exc:
        return False, (
            f"Blender eklentisi kurulamadı: {exc}" if is_tr else f"Could not install Blender addon: {exc}"
        )

    if proc.returncode != 0:
        err = (proc.stderr.strip() or proc.stdout.strip() or "install-addon error").splitlines()[0]
        return False, (
            f"Blender eklenti kurulumu başarısız: {err}" if is_tr else f"Blender addon install failed: {err}"
        )

    # Enable the addon in Blender user preferences cleanly without resetting existing user addons
    enable_expr = (
        "import bpy; "
        "mod = 'blender_mcp'; "
        "bpy.ops.preferences.addon_refresh(); "
        "bpy.ops.preferences.addon_enable(module=mod); "
        "bpy.ops.wm.save_userpref(); "
        "print('AICONOMY_BLENDER_ADDON_ENABLED')"
    )
    enabled_ok = False
    try:
        with without_pyinstaller_dll_dir():
            en_proc = subprocess.run(
                [str(b_exe), "--background", "--python-expr", enable_expr],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=45,
                creationflags=NO_WINDOW,
                env=clean_desktop_launch_env(),
                close_fds=True,
            )
        enabled_ok = en_proc.returncode == 0 and "AICONOMY_BLENDER_ADDON_ENABLED" in (en_proc.stdout or "")
    except Exception:
        enabled_ok = False

    if enabled_ok:
        return True, (
            "Blender MCP eklentisi kuruldu ve Blender tercihlerinde otomatik etkinleştirildi."
            if is_tr
            else "Installed and enabled the Blender MCP addon in Blender user preferences."
        )
    return True, (
        "Blender MCP eklentisi kopyalandı; Blender başlatıldığında otomatik etkinleştirilecek."
        if is_tr
        else "Copied Blender MCP addon; it will be enabled automatically when Blender starts."
    )


def inspect_blender_readiness(*, appdata_dir: pathlib.Path | None = None) -> BlenderReadiness:
    installs = find_blender_installations() if appdata_dir is None else []
    exe_p = installs[0] if installs else None
    ver_hint = exe_p.parent.name if exe_p else ""
    addon_ok, addon_paths = inspect_blender_mcp_addon(appdata_dir=appdata_dir)
    addon_info = inspect_blender_mcp_addon_versions(appdata_dir=appdata_dir) if addon_ok else {}
    uvx_exe = resolve_executable_no_cwd("uvx")
    return BlenderReadiness(
        installed=exe_p is not None,
        exe_path=str(exe_p) if exe_p else "",
        version_hint=ver_hint,
        addon_installed=addon_ok,
        addon_paths=tuple(str(p) for p in addon_paths),
        uvx_ready=bool(uvx_exe and os.path.isfile(uvx_exe)),
        addon_version=str(addon_info.get("installed_version") or ""),
        addon_protocol=int(addon_info.get("installed_protocol") or 0),
        expected_protocol=int(addon_info.get("expected_protocol") or 0),
        addon_outdated=bool(addon_info.get("outdated", False)),
    )


# ---------------------------------------------------------------------------
# Full Snapshot & 1-Click Auto-Setup
# ---------------------------------------------------------------------------


def find_blockbench_mcp_plugin_js(
    home_dir: pathlib.Path | None = None,
    appdata_dir: pathlib.Path | None = None,
) -> str:
    """Locate the bundled ``@anningui/blockbench-mcp`` desktop plugin JS file (``dist/blockbench_mcp.js``)."""
    home = home_dir or pathlib.Path.home()
    roaming = (
        appdata_dir
        if appdata_dir is not None
        else pathlib.Path(os.environ.get("APPDATA") or (home / "AppData" / "Roaming"))
    )
    local_app = (
        home / "AppData" / "Local"
        if home_dir is not None
        else pathlib.Path(os.environ.get("LOCALAPPDATA") or (home / "AppData" / "Local"))
    )
    global_cand = roaming / "npm" / "node_modules" / "@anningui" / "blockbench-mcp" / "dist" / "blockbench_mcp.js"
    if global_cand.is_file():
        return str(global_cand)
    for npx_root in (local_app / "npm-cache" / "_npx", home / ".npm" / "_npx"):
        if not npx_root.is_dir():
            continue
        try:
            for child in npx_root.iterdir():
                if not child.is_dir():
                    continue
                cand = child / "node_modules" / "@anningui" / "blockbench-mcp" / "dist" / "blockbench_mcp.js"
                if cand.is_file():
                    return str(cand)
        except OSError:
            continue
    return ""


def detect_companion_app_exe(app_id: str, home_dir: pathlib.Path | None = None) -> str:
    """Detect whether a desktop engine/app companion (Godot, Blockbench, Unreal, Docker, Obsidian, FFmpeg, Figma) is installed."""
    home = home_dir or pathlib.Path.home()
    local_app = (
        home / "AppData" / "Local"
        if home_dir is not None
        else pathlib.Path(os.environ.get("LOCALAPPDATA") or (home / "AppData" / "Local"))
    )
    prog_files = pathlib.Path(os.environ.get("ProgramFiles") or r"C:\Program Files")
    prog_x86 = pathlib.Path(os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)")

    if app_id == "godot":
        for cmd in ("godot", "godot4", "Godot"):
            found = resolve_executable_no_cwd(cmd)
            if found and os.path.isfile(found):
                return found
        for base in (local_app / "Microsoft" / "WinGet" / "Packages", prog_files / "Godot", home / "Godot", pathlib.Path(r"C:\Godot")):
            if base.is_dir():
                for cand in base.rglob("Godot*.exe"):
                    if cand.is_file() and "console" not in cand.name.lower():
                        return str(cand)
        return ""

    if app_id == "blockbench":
        found = resolve_executable_no_cwd("blockbench")
        if found and os.path.isfile(found):
            return found
        for cand in (
            local_app / "Programs" / "Blockbench" / "Blockbench.exe",
            prog_files / "Blockbench" / "Blockbench.exe",
        ):
            if cand.is_file():
                return str(cand)
        return ""

    if app_id == "unreal":
        for epic_root in (prog_files / "Epic Games", pathlib.Path(r"D:\Epic Games"), pathlib.Path(r"E:\Epic Games")):
            if epic_root.is_dir():
                for ue_dir in sorted(epic_root.glob("UE_*"), reverse=True):
                    ed = ue_dir / "Engine" / "Binaries" / "Win64" / "UnrealEditor.exe"
                    if ed.is_file():
                        return str(ed)
        for cand in (
            prog_x86 / "Epic Games" / "Launcher" / "Portal" / "Binaries" / "Win64" / "EpicGamesLauncher.exe",
            prog_files / "Epic Games" / "Launcher" / "Portal" / "Binaries" / "Win64" / "EpicGamesLauncher.exe",
        ):
            if cand.is_file():
                return str(cand)
        return ""

    if app_id == "docker":
        found = resolve_executable_no_cwd("docker")
        if found and os.path.isfile(found):
            return found
        cand = prog_files / "Docker" / "Docker" / "Docker Desktop.exe"
        return str(cand) if cand.is_file() else ""

    if app_id == "obsidian":
        for cand in (
            local_app / "Programs" / "obsidian" / "Obsidian.exe",
            local_app / "Obsidian" / "Obsidian.exe",
            prog_files / "Obsidian" / "Obsidian.exe",
        ):
            if cand.is_file():
                return str(cand)
        return ""

    if app_id == "ffmpeg":
        found = resolve_executable_no_cwd("ffmpeg")
        return found if (found and os.path.isfile(found)) else ""

    if app_id == "figma":
        for cand in (
            local_app / "Figma" / "Figma.exe",
            prog_files / "Figma" / "Figma.exe",
        ):
            if cand.is_file():
                return str(cand)
        return ""

    return ""


def inspect_companion_apps(home_dir: pathlib.Path | None = None) -> tuple[CompanionAppReadiness, ...]:
    """Inspect local availability of plugin-specific desktop engines and companion applications."""
    specs: tuple[tuple[str, str, tuple[str, ...], bool, bool], ...] = (
        ("godot", "Godot Engine", ("godot_mcp",), True, True),
        ("blockbench", "Blockbench", ("blockbench_mcp",), True, True),
        ("unreal", "Unreal Engine 5 / Epic Games Launcher", ("unreal_mcp",), True, True),
        ("docker", "Docker Desktop", ("docker_mcp",), False, True),
        ("obsidian", "Obsidian", ("obsidian_mcp",), False, True),
        ("ffmpeg", "FFmpeg", ("ffmpeg_media_mcp",), False, True),
        ("figma", "Figma", ("figma_context_mcp",), False, False),
    )
    out: list[CompanionAppReadiness] = []
    for app_id, name, tool_ids, show_in_all, req_for_tool in specs:
        exe = detect_companion_app_exe(app_id, home_dir=home_dir)
        out.append(
            CompanionAppReadiness(
                id=app_id,
                name=name,
                tool_ids=tool_ids,
                installed=bool(exe),
                exe_path=exe,
                download_url=OFFICIAL_URLS[app_id],
                winget_id=WINGET_IDS.get(app_id, ""),
                show_in_all_engines=show_in_all,
                required_for_tool=req_for_tool,
            )
        )
    return tuple(out)


def inspect_full_environment(
    projects_map: dict[str, str] | None = None,
    *,
    home_dir: pathlib.Path | None = None,
    fetch_versions: bool = True,
) -> EnvironmentSnapshot:
    clients = inspect_ai_clients(home_dir=home_dir)
    runtimes = inspect_runtimes(fetch_versions=fetch_versions)
    unity = inspect_unity_readiness(projects_map, home_dir=home_dir)
    blender = inspect_blender_readiness()
    companions = inspect_companion_apps(home_dir=home_dir)
    return EnvironmentSnapshot(
        clients=clients,
        runtimes=runtimes,
        unity=unity,
        blender=blender,
        winget_available=is_winget_available(),
        companion_apps=companions,
    )


def run_auto_setup_fixes(
    projects_map: dict[str, str] | None = None,
    lang: str = "en",
    workspace_tool_ids: set[str] | None = None,
    required_runtimes: set[str] | None = None,
    unity_port: int = 8080,
) -> tuple[bool, list[str]]:
    """Run safe, non-destructive automatic setup fixes in one click.

    NEVER installs optional desktop applications (Antigravity, Codex, Claude Code, Cursor,
    Unity Hub, or Blender). Engine bridges (Unity / Blender) and runtimes (uv) are only
    configured when the matching plugin is present in ``workspace_tool_ids`` / ``required_runtimes``.
    """
    is_tr = lang == "tr"
    snap = inspect_full_environment(projects_map, fetch_versions=False)
    notes: list[str] = []
    any_err = False
    eff_u_port = int(unity_port or 8080)

    # 1. Install uv/uvx automatically only when needed by active/workspace plugins
    need_uv = (
        ("uv" in required_runtimes)
        if required_runtimes is not None
        else (workspace_tool_ids is None or bool(workspace_tool_ids))
    )
    uv_rt = snap.runtime_by_id("uv")
    if need_uv and uv_rt is not None and not uv_rt.installed:
        ok, msg = install_uv_windows(lang=lang)
        notes.append(msg)
        if not ok:
            any_err = True

    # 2. Initialize config folders for any already-installed-but-never-opened AI editors
    for c in snap.clients:
        if c.state == "installed_unopened":
            ok, msg = initialize_ai_client_config(c.code, lang=lang)
            notes.append(msg)
            if not ok:
                any_err = True

    # 3. Unity bridges: only when Unity plugin is in workspace (or unspecified) and Unity Editor is installed
    want_unity = workspace_tool_ids is None or bool(workspace_tool_ids & {"unity_mcp", "unity_pipeline"})
    if want_unity and snap.unity.editor_installed:
        if not snap.unity.auto_start_enabled:
            ok, msg = enable_unity_mcp_auto_start(eff_u_port, lang=lang)
            notes.append(msg)
            if not ok:
                any_err = True
        if not snap.unity.server_installed:
            ok, msg = install_unity_mcp_server(lang=lang, port=eff_u_port)
            notes.append(msg)
            if not ok:
                any_err = True
        if snap.unity.project_path and not snap.unity.project_has_upm:
            ok, msg = install_unity_mcp_upm_package(snap.unity.project_path, lang=lang)
            notes.append(msg)
            if not ok:
                any_err = True

    # 4. Blender addon: only when Blender MCP is in workspace (or unspecified) and Blender is installed
    want_blender = workspace_tool_ids is None or ("blender_mcp" in workspace_tool_ids)
    if want_blender and snap.blender.installed and (not snap.blender.addon_installed or snap.blender.addon_outdated):
        ok, msg = install_and_enable_blender_addon(snap.blender.exe_path, lang=lang)
        notes.append(msg)
        if not ok:
            any_err = True

    if not notes:
        notes.append(
            "Otomatik düzeltilecek eksik bileşen yok — kurulu araçlar hazır."
            if is_tr
            else "No automatic fixes needed — installed components are ready."
        )
    return (not any_err), notes
