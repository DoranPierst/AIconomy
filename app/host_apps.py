"""Host desktop application discovery and launching (emoji-free, EN & TR)."""
from __future__ import annotations

import os
import pathlib
import re
import subprocess
from typing import Any

from .catalog import ToolSpec
from .security import resolve_executable_no_cwd, strip_pyinstaller_env, without_pyinstaller_dll_dir

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def clean_desktop_launch_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return an environment stripped of PyInstaller _MEI temp/Qt paths so child apps never conflict or lock _MEI."""
    env = strip_pyinstaller_env(dict(os.environ))
    if os.name == "nt":
        env["NoDefaultCurrentDirectoryInExePath"] = "1"
    if extra:
        env.update(extra)
    return env


def open_unity_hub(hub_exe: pathlib.Path | str | None = None) -> bool:
    """Launch Unity Hub safely without inheriting PyInstaller _MEI DLL locks, or open official download if missing."""
    from .environment import find_unity_hub_exe, open_official_download

    cand = pathlib.Path(hub_exe) if hub_exe else find_unity_hub_exe()
    if cand is None or not cand.is_file():
        open_official_download("unity")
        return False
    with without_pyinstaller_dll_dir():
        subprocess.Popen([str(cand)], env=clean_desktop_launch_env(), close_fds=True)
    return True


def is_unity_project_dir(folder: pathlib.Path | None) -> bool:
    if folder is None or not folder.is_dir():
        return False
    return (folder / "ProjectSettings" / "ProjectVersion.txt").is_file() or (
        (folder / "Assets").is_dir() and (folder / "Packages").is_dir()
    )


def _find_blender_exe() -> pathlib.Path | None:
    from .environment import find_blender_installations

    installs = find_blender_installations()
    return installs[0] if installs else None


def _find_unity_exe(project_dir: pathlib.Path | None = None) -> pathlib.Path | None:
    from .environment import find_unity_editors

    editors = find_unity_editors()
    if project_dir and project_dir.is_dir():
        ver_file = project_dir / "ProjectSettings" / "ProjectVersion.txt"
        if ver_file.is_file():
            m = re.search(
                r"m_EditorVersion:\s*([^\s\r\n]+)",
                ver_file.read_text(encoding="utf-8", errors="ignore"),
            )
            if m:
                want_ver = m.group(1).strip()
                for ed in editors:
                    if ed.parent.parent.name == want_ver:
                        return ed
                cand = pathlib.Path(r"C:\Program Files\Unity\Hub\Editor") / want_ver / "Editor" / "Unity.exe"
                if cand.is_file():
                    return cand
    if editors:
        return editors[0]
    found = resolve_executable_no_cwd("Unity")
    return pathlib.Path(found) if (found and pathlib.Path(found).is_file()) else None


def _find_renderdoc_exe() -> pathlib.Path | None:
    for cand in (
        pathlib.Path(r"C:\Program Files\RenderDoc\qrenderdoc.exe"),
        pathlib.Path(r"C:\Program Files (x86)\RenderDoc\qrenderdoc.exe"),
    ):
        if cand.is_file():
            return cand
    found = resolve_executable_no_cwd("qrenderdoc")
    return pathlib.Path(found) if (found and pathlib.Path(found).is_file()) else None


def get_missing_host_dependencies(
    tools: list[ToolSpec],
    live_map: dict[str, str],
    projects_map: dict[str, str],
    lang: str = "en",
) -> list[dict[str, Any]]:
    """Return enabled tools whose host app, bridge addon/UPM package, auto-start, or runtime is missing/closed."""
    from .environment import (
        detect_companion_app_exe,
        discover_unity_hub_projects,
        find_unity_hub_exe,
        find_unity_mcp_server_exe,
        inspect_blender_mcp_addon,
        inspect_unity_project_mcp,
        is_unity_mcp_auto_start_enabled,
    )

    is_tr = lang == "tr"
    by_id = {t.id: t for t in tools}
    missing: list[dict[str, Any]] = []

    enabled_tools = [t for t in tools if getattr(t, "in_workspace", True) and t.enabled]
    needs_uv = any(
        t.id in ("blender_mcp", "serena", "unity_mcp", "renderdoc_mcp")
        or (t.mcp_command or "").strip().lower() in ("uv", "uvx")
        for t in enabled_tools
    )
    if needs_uv and not (resolve_executable_no_cwd("uv") and resolve_executable_no_cwd("uvx")):
        missing.append(
            {
                "action": "install_uv",
                "host": "uv",
                "title": "uv / uvx kurulu değil" if is_tr else "uv / uvx not installed",
                "detail": (
                    "Aktif Python MCP araçları (Blender, Serena, Unity MCP vb.) için uv / uvx gerekir. Tek tıkla otomatik kurulur."
                    if is_tr
                    else "Enabled Python MCP tools require uv / uvx. Click to install automatically."
                ),
                "btn_label": "uv / uvx Kur" if is_tr else "Install uv / uvx",
                "headless": False,
                "scope": "GLOBAL",
            }
        )

    needs_npx = any((t.mcp_command or "").strip().lower() in ("npx", "npm", "node") for t in enabled_tools)
    if needs_npx and not resolve_executable_no_cwd("npx"):
        missing.append(
            {
                "action": "install_node",
                "host": "node",
                "title": "Node.js / npx eksik" if is_tr else "Node.js / npx missing",
                "detail": (
                    "Aktif Node tabanlı MCP araçları için Node.js (npm/npx) gerekir."
                    if is_tr
                    else "Enabled Node-based MCP tools require Node.js (npm/npx)."
                ),
                "btn_label": "Node.js Kur" if is_tr else "Install Node.js",
                "headless": False,
                "scope": "GLOBAL",
            }
        )

    needs_git = any(
        t.id in ("blender_skills", "caveman")
        or (t.install_cmd or "").strip().lower().startswith("git clone ")
        for t in enabled_tools
    )
    if needs_git and not resolve_executable_no_cwd("git"):
        missing.append(
            {
                "action": "install_git",
                "host": "git",
                "title": "Git kurulu değil" if is_tr else "Git not installed",
                "detail": (
                    "Aktif Git tabanlı skill paketleri için Git gerekir."
                    if is_tr
                    else "Enabled Git-based skill packs require Git."
                ),
                "btn_label": "Git Kur" if is_tr else "Install Git",
                "headless": False,
                "scope": "GLOBAL",
            }
        )

    bm = by_id.get("blender_mcp")
    if bm and bm.enabled:
        b_exe = _find_blender_exe()
        if b_exe is None:
            missing.append(
                {
                    "action": "install_blender",
                    "host": "blender",
                    "title": "Blender kurulu değil" if is_tr else "Blender not installed",
                    "detail": (
                        "Blender MCP açık ama bilgisayarda Blender bulunamadı. Tek tıkla kurabilir veya resmi siteden indirebilirsiniz."
                        if is_tr
                        else "Blender MCP is enabled, but Blender is not installed on this PC."
                    ),
                    "btn_label": "Blender Kur" if is_tr else "Install Blender",
                    "headless": False,
                    "scope": bm.project_scope,
                }
            )
        else:
            addon_ok, _ = inspect_blender_mcp_addon()
            if not addon_ok:
                missing.append(
                    {
                        "action": "install_blender_addon",
                        "host": "blender",
                        "title": "Blender MCP eklentisi eksik" if is_tr else "Blender MCP addon missing",
                        "detail": (
                            "Blender kurulu ancak MCP köprü eklentisi (blender_mcp.py) henüz yüklenmemiş. Tek tıkla kurulup etkinleştirilir."
                            if is_tr
                            else "Blender is installed, but the blender_mcp.py bridge addon is not installed yet."
                        ),
                        "btn_label": "Blender Eklentisini Kur" if is_tr else "Install Blender Addon",
                        "headless": False,
                        "scope": bm.project_scope,
                    }
                )
            elif live_map.get("blender_open") != "1":
                eff_b_port = int(bm.port or 9876)
                missing.append(
                    {
                        "action": "launch",
                        "host": "blender",
                        "title": "Blender kapalı" if is_tr else "Blender closed",
                        "detail": (
                            f"Blender MCP açık; bağlanabilmek için Blender simge durumunda başlatılıp :{eff_b_port} köprüsü açılır."
                            if is_tr
                            else f"Blender MCP is enabled; launches Blender minimized and starts the :{eff_b_port} socket bridge."
                        ),
                        "btn_label": "Blender'ı Başlat" if is_tr else "Launch Blender",
                        "headless": False,
                        "scope": bm.project_scope,
                        "port": eff_b_port,
                    }
                )

    um = by_id.get("unity_mcp")
    up = by_id.get("unity_pipeline")
    if (um and um.enabled) or (up and up.enabled):
        target_scope = (um.project_scope if um and um.enabled else up.project_scope) if (um or up) else "GLOBAL"
        u_proj: pathlib.Path | None = None
        scoped_missing_proj = False
        if target_scope != "GLOBAL" and target_scope in projects_map:
            cand = pathlib.Path(projects_map[target_scope])
            if is_unity_project_dir(cand):
                u_proj = cand
            else:
                scoped_missing_proj = True
        if u_proj is None and not scoped_missing_proj:
            for p_str in projects_map.values():
                cand = pathlib.Path(p_str)
                if is_unity_project_dir(cand):
                    u_proj = cand
                    break
        if u_proj is None and not scoped_missing_proj:
            hub_projs = discover_unity_hub_projects()
            if hub_projs:
                u_proj = hub_projs[0]

        u_exe = _find_unity_exe(u_proj)
        u_hub = find_unity_hub_exe()
        if u_exe is None and u_hub is None:
            missing.append(
                {
                    "action": "install_unity",
                    "host": "unity",
                    "title": "Unity kurulu değil" if is_tr else "Unity not installed",
                    "detail": (
                        "Unity MCP / Pipeline açık ama bilgisayarda Unity veya Unity Hub bulunamadı."
                        if is_tr
                        else "Unity MCP / Pipeline is enabled, but neither Unity Editor nor Unity Hub is installed."
                    ),
                    "btn_label": "Unity Hub Kur" if is_tr else "Install Unity Hub",
                    "headless": False,
                    "scope": target_scope,
                }
            )
        elif u_exe is None and u_hub is not None:
            missing.append(
                {
                    "action": "open_unity_hub",
                    "host": "unity",
                    "title": "Unity Editör kurulu değil" if is_tr else "Unity Editor not installed",
                    "detail": (
                        "Unity Hub kurulu ancak henüz bir Unity Editör sürümü indirilmemiş. Unity Hub'ı açıp bir Editör sürümü kurun."
                        if is_tr
                        else "Unity Hub is installed, but no Unity Editor version was found. Open Unity Hub to install an Editor."
                    ),
                    "btn_label": "Unity Hub'ı Aç" if is_tr else "Open Unity Hub",
                    "headless": False,
                    "scope": target_scope,
                }
            )
        else:
            if um and um.enabled and find_unity_mcp_server_exe() is None:
                missing.append(
                    {
                        "action": "install_unity_server",
                        "host": "unity",
                        "title": "Unity MCP sunucusu kurulu değil" if is_tr else "Unity MCP server not installed",
                        "detail": (
                            "mcpforunityserver paketi bilgisayarda bulunamadı. Tek tıkla kurulur ve otomatik bağlanma etkinleştirilir."
                            if is_tr
                            else "mcpforunityserver is not installed yet. Click to install and enable Auto-Start."
                        ),
                        "btn_label": "Unity MCP Sunucusu Kur" if is_tr else "Install Unity MCP Server",
                        "headless": False,
                        "scope": target_scope,
                        "port": int(um.port or 8080),
                    }
                )
            elif um and um.enabled and u_proj is not None and not inspect_unity_project_mcp(u_proj)[0]:
                missing.append(
                    {
                        "action": "install_unity_upm",
                        "host": "unity",
                        "title": f"Unity MCP paketi projede eksik ({u_proj.name})" if is_tr else f"Unity MCP package missing ({u_proj.name})",
                        "detail": (
                            f"'{u_proj.name}' projesinde com.coplaydev.unity-mcp paketi yok. Tek tıkla Packages/manifest.json dosyasına eklenir."
                            if is_tr
                            else f"Project '{u_proj.name}' does not have com.coplaydev.unity-mcp yet. Click to add it to Packages/manifest.json."
                        ),
                        "btn_label": "Projeye Paketi Kur" if is_tr else "Install UPM Package",
                        "headless": False,
                        "scope": target_scope,
                        "project_path": str(u_proj),
                    }
                )
            elif scoped_missing_proj:
                missing.append(
                    {
                        "action": "pick_unity_project",
                        "host": "unity",
                        "title": (
                            f"Unity projesi bulunamadı ({target_scope})"
                            if is_tr
                            else f"Unity project not found ({target_scope})"
                        ),
                        "detail": (
                            f"'{target_scope}' için kayıtlı Unity klasörü diskte bulunamadı. Lütfen geçerli bir Unity proje klasörü seçin."
                            if is_tr
                            else f"Saved Unity folder for '{target_scope}' no longer exists on disk. Select a valid Unity project folder."
                        ),
                        "btn_label": "Unity Projesi Seç..." if is_tr else "Select Unity Project...",
                        "headless": False,
                        "scope": target_scope,
                    }
                )
            elif u_proj is None and live_map.get("unity_open") != "1":
                missing.append(
                    {
                        "action": "pick_unity_project",
                        "host": "unity",
                        "title": "Unity projesi seçilmedi" if is_tr else "No Unity project selected",
                        "detail": (
                            "Unity Editör kurulu ancak bu bilgisayarda geçerli bir Unity projesi seçilmemiş. Proje seçin veya Unity Hub'da yeni proje oluşturun."
                            if is_tr
                            else "Unity Editor is installed, but no valid Unity project was found yet. Select a project folder or create one in Unity Hub."
                        ),
                        "btn_label": "Unity Projesi Seç..." if is_tr else "Select Unity Project...",
                        "headless": False,
                        "scope": target_scope,
                    }
                )
            elif live_map.get("unity_open") != "1":
                proj_lbl = u_proj.name if u_proj is not None else ""
                missing.append(
                    {
                        "action": "launch",
                        "host": "unity",
                        "title": (
                            f"Unity Editor kapalı ({proj_lbl})" if proj_lbl else "Unity Editor kapalı"
                        ) if is_tr else (
                            f"Unity Editor closed ({proj_lbl})" if proj_lbl else "Unity Editor closed"
                        ),
                        "detail": (
                            f"Unity MCP / Pipeline açık; Auto-Start etkinleştirilerek '{u_proj}' projesi simge durumunda açılır."
                            if is_tr
                            else f"Unity MCP / Pipeline is enabled; enables Auto-Start and opens '{u_proj}' minimized."
                        ),
                        "btn_label": "Unity'yi Başlat" if is_tr else "Launch Unity",
                        "headless": False,
                        "scope": target_scope,
                        "port": int(um.port or 8080) if um else 8080,
                    }
                )
            elif um and um.enabled and um.health_state == "warn":
                if not is_unity_mcp_auto_start_enabled():
                    missing.append(
                        {
                            "action": "enable_unity_autostart",
                            "host": "unity",
                            "title": "Unity Auto-Start kapalı" if is_tr else "Unity Auto-Start disabled",
                            "detail": (
                                "Unity açık ama MCP oturumu bağlı değil. Tek tıkla Unity 'Auto-Start on Load' ayarı açılır."
                                if is_tr
                                else "Unity is open but MCP session is disconnected. Click to enable Unity 'Auto-Start on Load'."
                            ),
                            "btn_label": "Otomatik Bağlanmayı Aç" if is_tr else "Enable Auto-Start",
                            "headless": False,
                            "scope": target_scope,
                            "port": int(um.port or 8080),
                        }
                    )
                else:
                    missing.append(
                        {
                            "action": "open_setup",
                            "host": "unity",
                            "title": "Unity oturumu bağlı değil" if is_tr else "Unity session disconnected",
                            "detail": (
                                "Otomatik bağlanma sonraki açılışlar için aktif. Açık Unity'de Window -> MCP for Unity -> Start/Connect tıklayın veya Unity'yi yeniden açın."
                                if is_tr
                                else "Auto-Start is enabled for future launches. In the open Unity window click Window -> MCP for Unity -> Start/Connect or reopen Unity."
                            ),
                            "btn_label": "Kurulum Rehberi" if is_tr else "Setup Guide",
                            "headless": False,
                            "scope": target_scope,
                        }
                    )

    rd = by_id.get("renderdoc_mcp")
    if rd and rd.enabled:
        if _find_renderdoc_exe() is None:
            missing.append(
                {
                    "action": "download_renderdoc",
                    "host": "renderdoc",
                    "title": "RenderDoc kurulu değil" if is_tr else "RenderDoc not installed",
                    "detail": (
                        "RenderDoc MCP açık ama bilgisayarda RenderDoc bulunamadı. Resmi sayfadan indirebilirsiniz."
                        if is_tr
                        else "RenderDoc MCP is enabled, but RenderDoc is not installed on this PC."
                    ),
                    "btn_label": "RenderDoc İndir" if is_tr else "Download RenderDoc",
                    "headless": False,
                    "scope": rd.project_scope,
                }
            )
        elif live_map.get("renderdoc_open") != "1":
            missing.append(
                {
                    "action": "launch",
                    "host": "renderdoc",
                    "title": "RenderDoc kapalı" if is_tr else "RenderDoc closed",
                    "detail": (
                        "RenderDoc MCP açık; GPU kare analizi için RenderDoc simge durumunda başlatılabilir."
                        if is_tr
                        else "RenderDoc MCP is enabled; launches RenderDoc minimized."
                    ),
                    "btn_label": "RenderDoc Başlat" if is_tr else "Launch RenderDoc",
                    "headless": False,
                    "scope": rd.project_scope,
                }
            )

    tr_tool = by_id.get("trellis")
    if tr_tool and tr_tool.enabled and "trellis" not in live_map:
        srv_exe = pathlib.Path(tr_tool.param_value) / "runtime" / "trellis-server.exe"
        if srv_exe.is_file():
            missing.append(
                {
                    "action": "launch",
                    "host": "trellis",
                    "title": "TRELLIS uykuda" if is_tr else "TRELLIS standby",
                    "detail": (
                        "TRELLIS açık; yerel GPU sunucusu arka planda başlatılabilir."
                        if is_tr
                        else "TRELLIS is enabled; starts the local GPU server in the background."
                    ),
                    "btn_label": "TRELLIS Başlat" if is_tr else "Start TRELLIS",
                    "headless": True,
                    "scope": tr_tool.project_scope,
                    "port": int(tr_tool.port or 8790),
                }
            )

    # Companion desktop apps & CLI engines (live-open check for Blockbench/Unreal/Docker/Obsidian; install check for Godot/FFmpeg)
    _comp_deps: tuple[tuple[str, str, str, bool], ...] = (
        ("blockbench_mcp", "blockbench", "Blockbench", True),
        ("unreal_mcp", "unreal", "Unreal Editor", True),
        ("docker_mcp", "docker", "Docker Desktop", True),
        ("obsidian_mcp", "obsidian", "Obsidian", True),
        ("godot_mcp", "godot", "Godot Engine", False),
        ("ffmpeg_media_mcp", "ffmpeg", "FFmpeg", False),
    )
    for tid, cid, app_lbl, needs_running in _comp_deps:
        ct = by_id.get(tid)
        if not (ct and ct.enabled):
            continue
        if not detect_companion_app_exe(cid):
            missing.append(
                {
                    "action": "install_companion",
                    "companion_id": cid,
                    "companion_name": app_lbl,
                    "host": cid,
                    "title": f"{app_lbl} kurulu değil" if is_tr else f"{app_lbl} not installed",
                    "detail": (
                        f"{ct.name} açık ancak bilgisayarda {app_lbl} bulunamadı. Tek tıkla kurulabilir."
                        if is_tr
                        else f"{ct.name} is enabled, but {app_lbl} is not installed on this PC."
                    ),
                    "btn_label": f"{app_lbl} Kur" if is_tr else f"Install {app_lbl}",
                    "headless": False,
                    "scope": ct.project_scope,
                }
            )
        elif needs_running and live_map.get(f"{cid}_open") != "1":
            missing.append(
                {
                    "action": "launch",
                    "host": cid,
                    "title": f"{app_lbl} kapalı" if is_tr else f"{app_lbl} closed",
                    "detail": (
                        f"{ct.name} açık; bağlanabilmek için {app_lbl} uygulamasını başlatın."
                        if is_tr
                        else f"{ct.name} is enabled; launch {app_lbl} so the MCP bridge can connect."
                    ),
                    "btn_label": f"{app_lbl} Başlat" if is_tr else f"Launch {app_lbl}",
                    "headless": False,
                    "scope": ct.project_scope,
                }
            )
        elif cid == "blockbench" and live_map.get("blockbench_mcp_ready") == "0":
            from .environment import find_blockbench_mcp_plugin_js

            plug_path = find_blockbench_mcp_plugin_js()
            missing.append(
                {
                    "action": "reveal_blockbench_plugin",
                    "host": "blockbench",
                    "plugin_path": plug_path,
                    "title": "Blockbench MCP eklentisi kapalı (:39742)" if is_tr else "Blockbench MCP plugin inactive (:39742)",
                    "detail": (
                        "Blockbench açık ama blockbench_mcp.js eklentisi :39742 portunda dinlemiyor. Dosyayı açıp Blockbench penceresine sürükleyin (Always allow) ve BBMCP_TOKEN'ı kasaya girin; sonraki açılışlarda otomatik başlar."
                        if is_tr
                        else "Blockbench is open, but blockbench_mcp.js is not listening on :39742. Open the plugin file, drag it onto Blockbench (Always allow), and save BBMCP_TOKEN once; future launches connect automatically."
                    ),
                    "btn_label": "Eklenti Dosyasını Aç (blockbench_mcp.js)" if is_tr else "Open Plugin File (blockbench_mcp.js)",
                    "headless": False,
                    "scope": ct.project_scope,
                }
            )

    return missing


def launch_host_app_for_tool(
    host_kind: str,
    projects_map: dict[str, str],
    target_scope: str = "GLOBAL",
    headless: bool = False,
    trellis_root: str = "",
    lang: str = "en",
    blender_port: int = 9876,
    unity_port: int = 8080,
    trellis_port: int = 8790,
    trellis_res: int = 1024,
) -> tuple[bool, str]:
    """Launch a required host app minimized (without stealing focus) or headless when supported."""
    is_tr = lang == "tr"
    si_minimized = None
    if os.name == "nt":
        si_minimized = subprocess.STARTUPINFO()
        si_minimized.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si_minimized.wShowWindow = 7  # SW_SHOWMINNOACTIVE

    if host_kind == "blender":
        b_exe = _find_blender_exe()
        if not b_exe:
            return False, ("blender.exe sistemde bulunamadı." if is_tr else "blender.exe was not found on this machine.")
        eff_b_port = int(blender_port or 9876)
        py_expr = (
            f"import bpy; "
            f"(bpy.ops.preferences.addon_enable(module='blender_mcp') if not hasattr(bpy.ops, 'blendermcp') else None); "
            f"setattr(bpy.context.scene, 'blendermcp_port', {eff_b_port}) if hasattr(bpy.context.scene, 'blendermcp_port') else None; "
            f"bpy.app.timers.register(lambda: ((bpy.ops.blendermcp.start_server() and None) if hasattr(bpy.ops, 'blendermcp') else None), first_interval=1.2)"
        )
        b_env = clean_desktop_launch_env({"BLENDER_PORT": str(eff_b_port)} if eff_b_port != 9876 else None)
        with without_pyinstaller_dll_dir():
            subprocess.Popen([str(b_exe), "--python-expr", py_expr], startupinfo=si_minimized, env=b_env, close_fds=True)
        return True, (
            f"Blender simge durumunda başlatıldı ve :{eff_b_port} MCP köprüsü tetiklendi."
            if is_tr
            else f"Launched Blender minimized and triggered the :{eff_b_port} MCP bridge."
        )

    if host_kind == "unity":
        from .environment import discover_unity_hub_projects, enable_unity_mcp_auto_start, find_unity_hub_exe

        proj_path: pathlib.Path | None = None
        if target_scope != "GLOBAL" and target_scope in projects_map:
            cand = pathlib.Path(projects_map[target_scope])
            if not is_unity_project_dir(cand):
                return False, (
                    f"Seçili Unity projesi diskte bulunamadı: {cand}"
                    if is_tr
                    else f"Selected Unity project does not exist on disk: {cand}"
                )
            proj_path = cand
        elif projects_map:
            for p_str in projects_map.values():
                cand = pathlib.Path(p_str)
                if is_unity_project_dir(cand):
                    proj_path = cand
                    break
        if proj_path is None:
            hub_projs = discover_unity_hub_projects()
            if hub_projs:
                proj_path = hub_projs[0]

        if proj_path is None or not is_unity_project_dir(proj_path):
            enable_unity_mcp_auto_start(port=int(unity_port or 8080), lang=lang)
            hub_exe = find_unity_hub_exe()
            if not headless and hub_exe is not None:
                open_unity_hub(hub_exe)
                return True, (
                    "Kayıtlı Unity projesi bulunamadı; proje seçmek veya oluşturmak için Unity Hub açıldı."
                    if is_tr
                    else "No local Unity project found; opened Unity Hub so you can select or create a project."
                )
            return False, (
                "Geçerli bir Unity proje klasörü bulunamadı. Önce Kurulum veya Ayarlar > Projeler bölümünden bir proje seçin."
                if is_tr
                else "No valid Unity project folder found. Select a Unity project in Setup or Settings > Projects first."
            )

        u_exe = _find_unity_exe(proj_path)
        if not u_exe:
            return False, ("Unity.exe kurulumu bulunamadı." if is_tr else "Unity.exe installation was not found.")
        enable_unity_mcp_auto_start(port=int(unity_port or 8080), lang=lang)
        cmd = [str(u_exe), "-projectPath", str(proj_path)]
        u_env = clean_desktop_launch_env()
        if headless:
            cmd.extend(["-batchmode", "-nographics"])
            with without_pyinstaller_dll_dir():
                subprocess.Popen(cmd, creationflags=NO_WINDOW, env=u_env, close_fds=True)
            return True, (
                f"Unity arka planda başlatıldı: {proj_path}"
                if is_tr
                else f"Started Unity in batchmode: {proj_path}"
            )
        with without_pyinstaller_dll_dir():
            subprocess.Popen(cmd, startupinfo=si_minimized, env=u_env, close_fds=True)
        return True, (
            f"Unity Editor (Auto-Start aktif) simge durumunda başlatıldı: {proj_path}"
            if is_tr
            else f"Launched Unity Editor minimized (Auto-Start enabled): {proj_path}"
        )

    if host_kind == "renderdoc":
        r_exe = _find_renderdoc_exe()
        if not r_exe:
            return False, ("qrenderdoc.exe bulunamadı." if is_tr else "qrenderdoc.exe was not found.")
        with without_pyinstaller_dll_dir():
            subprocess.Popen([str(r_exe)], startupinfo=si_minimized, env=clean_desktop_launch_env(), close_fds=True)
        return True, ("RenderDoc simge durumunda başlatıldı." if is_tr else "Launched RenderDoc minimized.")

    if host_kind == "trellis":
        root_dir = pathlib.Path(trellis_root or str(pathlib.Path.home() / "Trellis"))
        srv_exe = root_dir / "runtime" / "trellis-server.exe"
        if not srv_exe.is_file():
            return False, (
                f"TRELLIS sunucusu bulunamadı: {srv_exe}"
                if is_tr
                else f"TRELLIS server not found: {srv_exe}"
            )
        models_dir = root_dir / "models"
        eff_port = int(trellis_port or 8790)
        eff_res = int(trellis_res) if int(trellis_res or 0) in (512, 1024, 1536) else 1024
        cmd = [
            str(srv_exe),
            "--host",
            "127.0.0.1",
            "--port",
            str(eff_port),
            "--models",
            str(models_dir),
            "--gpu",
            "0",
            "--res",
            str(eff_res),
        ]
        with without_pyinstaller_dll_dir():
            subprocess.Popen(
                cmd,
                cwd=str(srv_exe.parent),
                creationflags=NO_WINDOW,
                env=clean_desktop_launch_env(),
                close_fds=True,
            )
        return True, (
            f"TRELLIS GPU sunucusu arka planda başlatıldı (:{eff_port}, res {eff_res})."
            if is_tr
            else f"Started TRELLIS GPU server in the background (:{eff_port}, res {eff_res})."
        )

    if host_kind in ("blockbench", "unreal", "docker", "obsidian"):
        from .environment import detect_companion_app_exe

        app_names = {
            "blockbench": "Blockbench",
            "unreal": "Unreal Engine",
            "docker": "Docker Desktop",
            "obsidian": "Obsidian",
        }
        disp = app_names[host_kind]
        exe_str = ""
        if host_kind == "docker":
            dd_cand = pathlib.Path(os.environ.get("ProgramFiles") or r"C:\Program Files") / "Docker" / "Docker" / "Docker Desktop.exe"
            if dd_cand.is_file():
                exe_str = str(dd_cand)
        if not exe_str:
            exe_str = detect_companion_app_exe(host_kind)
        if not exe_str or not pathlib.Path(exe_str).is_file():
            return False, (f"{disp} kurulumu bulunamadı." if is_tr else f"{disp} executable was not found.")
        with without_pyinstaller_dll_dir():
            subprocess.Popen([exe_str], startupinfo=si_minimized, env=clean_desktop_launch_env(), close_fds=True)
        return True, (
            f"{disp} başlatıldı." if is_tr else f"Launched {disp}."
        )

    return False, (f"Bilinmeyen hedef program: {host_kind}" if is_tr else f"Unknown host application: {host_kind}")
