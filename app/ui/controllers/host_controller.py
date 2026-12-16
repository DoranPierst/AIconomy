"""Host app detection (Unity/Blender/TRELLIS), GPU VRAM visibility, and setup wizard bridge controller."""
from __future__ import annotations

import pathlib
import subprocess
import threading
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QDialog, QFileDialog, QPushButton

from ...catalog import ToolSpec, profile_title
from ...environment import (
    EnvironmentSnapshot,
    WINGET_IDS,
    enable_unity_mcp_auto_start,
    find_unity_hub_exe,
    initialize_ai_client_config,
    inspect_full_environment,
    install_and_enable_blender_addon,
    install_unity_mcp_server,
    install_unity_mcp_upm_package,
    install_uv_windows,
    install_winget_package,
    open_official_download,
    required_runtimes_for_tools,
)
from ...host_apps import (
    clean_desktop_launch_env,
    get_missing_host_dependencies,
    is_unity_project_dir,
    launch_host_app_for_tool,
)
from ...i18n import tr
from ...mcp_config import unique_project_key
from ...processes import detect_running_dcc_apps, free_trellis_vram, query_gpu_vram, resolve_disk_location
from ..dialogs import SetupWizardDialog, TrellisInstallerDialog
from ..icons import icon_color, make_icon
from ..workers import safe_emit

if TYPE_CHECKING:
    from ..main_window import MainWindow


class HostController:
    """Owns Unity/Blender/TRELLIS host detection, VRAM telemetry, inline setup actions, and Setup Wizard."""

    def __init__(self, win: "MainWindow") -> None:
        self._win = win

    def open_trellis_installer(self, tool: ToolSpec) -> bool:
        """Open the interactive TRELLIS GPU tier installer (Q4 8GB+ / Q8 12-16GB+ / F16 24GB+)."""
        win = self._win
        dlg = TrellisInstallerDialog(win, tool)
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.result_dest_dir:
            return False
        tool.param_value = dlg.result_dest_dir
        if dlg.result_version:
            clean_v = dlg.result_version.strip().lstrip("vV")
            if clean_v:
                tool.version = f"v{clean_v}"
        if dlg.result_tier == "q4" and tool.modes:
            tool.mode_index = 0
        elif dlg.result_tier in ("q8", "f16") and len(tool.modes) > 1:
            tool.mode_index = 1
        if not getattr(tool, "in_workspace", True):
            win.add_tool_to_workspace(tool)
        else:
            tool.installed = True
            tool.live_location_detail = resolve_disk_location(tool, win.projects_map, win._latest_live_map, lang=win.lang)
            win._save_state()
            win._refresh_table()
            win._refresh_plugins_tab()
        self.update_vram_visibility()
        return True

    def open_setup_wizard(self) -> None:
        win = self._win
        dlg = SetupWizardDialog(win, initial_snapshot=win._env_snapshot)
        dlg.exec()
        self.run_env_readiness_scan()

    def setup_missing_count(self) -> int:
        win = self._win
        if win._env_snapshot is None:
            return 0
        ws = win.workspace_tools()
        ws_ids = {t.id for t in ws}
        req_rts = set(required_runtimes_for_tools(ws).keys())
        return win._env_snapshot.missing_summary_count(ws_ids, required_runtimes=req_rts)

    def update_setup_button_label(self) -> None:
        win = self._win
        if not hasattr(win, "btn_setup"):
            return
        miss = self.setup_missing_count()
        win.btn_setup.setText(tr(win.lang, "btn_setup_issues", n=miss) if miss > 0 else tr(win.lang, "btn_setup"))
        win.btn_setup.setToolTip(tr(win.lang, "tip_setup"))
        is_light = win.meta.get("theme", "dark") == "light"
        col = "#b45309" if (miss > 0 and is_light) else ("#fcd34d" if miss > 0 else icon_color(is_light, muted=False))
        win.btn_setup.setIcon(make_icon("download" if miss > 0 else "check", col, 15))

    def run_env_readiness_scan(self) -> None:
        win = self._win
        if win._env_scan_busy or not win.sync_live_environment:
            return
        win._env_scan_busy = True
        proj_snap = dict(win.projects_map)

        def worker() -> None:
            try:
                snap = inspect_full_environment(proj_snap, fetch_versions=False)
                safe_emit(win.bridge.env_scan_done, snap)
            except Exception:
                win._env_scan_busy = False

        threading.Thread(target=worker, daemon=True).start()

    def on_bg_env_scan_done(self, snap: EnvironmentSnapshot) -> None:
        win = self._win
        win._env_scan_busy = False
        self.apply_env_snapshot(snap)

    def apply_env_snapshot(self, snap: EnvironmentSnapshot) -> None:
        win = self._win
        prev_clients = set(win.installed_clients)
        win._env_snapshot = snap
        win.installed_clients = set(snap.installed_client_codes)
        self.update_setup_button_label()
        if hasattr(win, "table") and win.installed_clients != prev_clients and not win.meta.get("visible_clients"):
            win._refresh_table()
        elif hasattr(win, "bulk_client_btns"):
            win._update_bulk_client_buttons()
        self.refresh_host_dep_banner()

    def run_inline_setup_action(
        self,
        action_id: str,
        busy_msg: str,
        fn: Any,
        retry_tool_id: str = "",
    ) -> None:
        win = self._win
        if win._setup_action_busy:
            return
        win._setup_action_busy = True
        win._pending_retry_install_tool_id = retry_tool_id
        win.set_status(busy_msg)

        def worker() -> None:
            try:
                ok, msg = fn()
            except Exception as exc:
                ok, msg = False, str(exc)
            safe_emit(win.bridge.setup_action_done, action_id, ok, msg)

        threading.Thread(target=worker, daemon=True).start()

    def on_bg_setup_action_done(self, action_id: str, ok: bool, msg: str) -> None:
        win = self._win
        win._setup_action_busy = False
        retry_tid = win._pending_retry_install_tool_id
        win._pending_retry_install_tool_id = ""
        win.logs.add("INFO" if ok else "WARN", tr(win.lang, "setup_log_src"), msg)
        win.set_status(msg)
        win._refresh_logs_tab()
        self.run_env_readiness_scan()
        if ok and win.sync_live_environment:
            win._sync_live_environment_async(target_tools=list(win.workspace_tools()))
            QTimer.singleShot(1200, win, win.run_health_scan)
            if retry_tid:
                retry_tool = next((t for t in win.tools if t.id == retry_tid), None)
                if retry_tool is not None:
                    QTimer.singleShot(400, win, lambda t=retry_tool: win._run_library_install([t], enable_after=False))

    def update_vram_bar(self) -> None:
        win = self._win
        if win._vram_busy:
            return
        win._vram_busy = True

        def worker() -> None:
            name, used_mb, total_mb = "", 0, 0
            try:
                name, used_mb, total_mb = query_gpu_vram()
            finally:
                safe_emit(win.bridge.vram_done, name, used_mb, total_mb)

        threading.Thread(target=worker, daemon=True).start()

    def should_show_trellis_controls(self) -> bool:
        win = self._win
        trellis_on = any(t.id == "trellis" and getattr(t, "in_workspace", True) and t.enabled for t in win.tools)
        trellis_running = bool(win.last_detected_apps.get("trellis_server")) or ("trellis" in win._latest_live_map)
        return bool(trellis_running or (win._has_nvidia_gpu and trellis_on))

    def has_trellis_installed_or_active(self) -> bool:
        win = self._win
        if self.should_show_trellis_controls():
            return True
        tr_tool = next((t for t in win.tools if t.id == "trellis"), None)
        if tr_tool is None or not tr_tool.param_value:
            return False
        rt_dir = pathlib.Path(tr_tool.param_value) / "runtime"
        return (rt_dir / "trellis-server.exe").is_file() or (rt_dir / "trellis-cli.exe").is_file()

    def update_vram_visibility(self) -> None:
        win = self._win
        trellis_on = any(t.id == "trellis" and getattr(t, "in_workspace", True) and t.enabled for t in win.tools)
        trellis_running = bool(win.last_detected_apps.get("trellis_server")) or ("trellis" in win._latest_live_map)
        show_vram = win._has_nvidia_gpu and (trellis_on or trellis_running)
        win.vram_bar.setVisible(show_vram)
        win.btn_vram_free.setVisible(show_vram)
        show_tray_vram = self.should_show_trellis_controls()
        if getattr(win, "_last_tray_vram_visible", None) != show_tray_vram:
            win._last_tray_vram_visible = show_tray_vram
            win._rebuild_tray_menu()

    def on_vram_done(self, name: str, used_mb: int, total_mb: int) -> None:
        win = self._win
        win._vram_busy = False
        win._has_nvidia_gpu = total_mb > 0
        win._gpu_total_mb = max(0, int(total_mb or 0))
        if total_mb > 0:
            win.vram_bar.setMaximum(total_mb)
            win.vram_bar.setValue(used_mb)
            short_gpu = name.replace("NVIDIA GeForce ", "")
            fmt = f"{short_gpu}: {used_mb / 1024:.1f} / {total_mb / 1024:.1f} GB"
            win.vram_bar.setFormat(fmt)
            win.vram_lbl.setText(fmt)
        else:
            win.vram_bar.setMaximum(100)
            win.vram_bar.setValue(0)
            win.vram_bar.setFormat("")
            win.vram_lbl.setText("")
        self.update_vram_visibility()

    def handle_free_vram(self) -> None:
        win = self._win
        ok, msg = free_trellis_vram(lang=win.lang)
        win.logs.add("INFO" if ok else "WARN", "TRELLIS", msg)
        self.update_vram_bar()
        win._refresh_logs_tab()
        win.set_status(msg)

    def check_dcc_auto_switch(self) -> None:
        win = self._win
        if win._dcc_busy:
            return
        win._dcc_busy = True
        fallback = dict(win.last_detected_apps)

        def worker() -> None:
            cur = fallback
            try:
                cur = detect_running_dcc_apps()
            finally:
                safe_emit(win.bridge.dcc_done, cur)

        threading.Thread(target=worker, daemon=True).start()

    def on_dcc_done(self, cur: dict[str, bool]) -> None:
        win = self._win
        win._dcc_busy = False
        ws = win.workspace_tools()
        has_unity_ws = any(t.id in ("unity_mcp", "unity_pipeline") for t in ws)
        unity_already_on = any(t.id in ("unity_mcp", "unity_pipeline") and t.enabled for t in ws)
        has_blender_ws = any(t.id == "blender_mcp" for t in ws)
        blender_already_on = any(t.id == "blender_mcp" and t.enabled for t in ws)
        if cur.get("unity") and not win.last_detected_apps.get("unity") and has_unity_ws and not unity_already_on:
            win.set_status(
                tr(win.lang, "msg_dcc_detected", app="Unity Editor", prof=profile_title("unity_shader", win.lang))
            )
        elif cur.get("blender") and not win.last_detected_apps.get("blender") and has_blender_ws and not blender_already_on:
            win.set_status(
                tr(win.lang, "msg_dcc_detected", app="Blender", prof=profile_title("modeling_3d", win.lang))
            )
        win.last_detected_apps = cur
        self.update_vram_visibility()

    def refresh_host_dep_banner(self) -> None:
        win = self._win
        self.update_setup_button_label()
        if not hasattr(win, "host_dep_banner"):
            return
        while win.host_dep_btns_lay.count():
            item = win.host_dep_btns_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        missing: list[dict[str, Any]] = []
        snap = win._env_snapshot
        if snap is not None:
            if not snap.installed_client_codes:
                missing.append(
                    {
                        "action": "open_setup",
                        "host": "clients",
                        "title": tr(win.lang, "banner_no_clients"),
                        "detail": tr(win.lang, "setup_no_clients_warn"),
                        "btn_label": tr(win.lang, "banner_btn_open_setup"),
                    }
                )
            elif snap.unopened_client_codes:
                unopened_names = ", ".join(c.name for c in snap.clients if c.state == "installed_unopened")
                missing.append(
                    {
                        "action": "init_unopened_clients",
                        "host": "clients",
                        "title": tr(win.lang, "banner_unopened_clients", names=unopened_names),
                        "detail": tr(win.lang, "setup_client_unopened_hint"),
                        "btn_label": tr(win.lang, "banner_btn_init_clients"),
                        "codes": sorted(snap.unopened_client_codes),
                    }
                )

        if win.runtime_started:
            missing.extend(
                get_missing_host_dependencies(
                    win.workspace_tools(), win._latest_live_map, win.projects_map, lang=win.lang
                )
            )
        if not missing:
            win.host_dep_banner.hide()
            return

        titles = "  |  ".join(m["title"] for m in missing)
        win.host_dep_lbl.setText(tr(win.lang, "banner_host_missing", titles=titles))
        for m in missing:
            btn = QPushButton(m["btn_label"])
            btn.setObjectName("warnBtn")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setToolTip(m["detail"])
            btn.clicked.connect(lambda _=False, info=m: self.handle_launch_host_app(info))
            win.host_dep_btns_lay.addWidget(btn)
        win.host_dep_banner.show()

    def handle_launch_host_app(self, dep_info: dict[str, Any]) -> None:
        win = self._win
        action = str(dep_info.get("action") or "launch")
        lang_snap = win.lang

        if action == "open_setup":
            self.open_setup_wizard()
            return
        if action == "pick_unity_project":
            folder = QFileDialog.getExistingDirectory(win, tr(win.lang, "set_proj_pick"))
            if not folder:
                return
            p_path = pathlib.Path(folder)
            if not is_unity_project_dir(p_path):
                win.set_status(tr(win.lang, "setup_unity_invalid_proj"))
                return
            key = unique_project_key(p_path, win.projects_map)
            win.projects_map[key] = str(p_path)
            for t in win.tools:
                if t.id in ("unity_mcp", "unity_pipeline") and t.project_scope == str(dep_info.get("scope", "")):
                    if t.project_scope != "GLOBAL":
                        t.project_scope = key
            win._save_state()
            win._rebuild_project_filter_combo()
            win._refresh_table()
            self.run_env_readiness_scan()
            win.set_status(tr(win.lang, "msg_proj_added", name=key))
            return
        if action == "init_unopened_clients":
            codes = list(dep_info.get("codes") or [])

            def _init_all() -> tuple[bool, str]:
                msgs: list[str] = []
                all_ok = True
                for c in codes:
                    ok_c, m_c = initialize_ai_client_config(c, lang=lang_snap)
                    msgs.append(m_c)
                    if not ok_c:
                        all_ok = False
                return all_ok, " | ".join(msgs)

            self.run_inline_setup_action("init_unopened", tr(win.lang, "setup_initializing", name=", ".join(codes)), _init_all)
            return
        if action == "install_uv":
            self.run_inline_setup_action(
                "install_uv",
                tr(win.lang, "setup_installing", name="uv / uvx"),
                lambda: install_uv_windows(lang=lang_snap),
            )
            return
        if action == "install_node":
            self.run_inline_setup_action(
                "install_node",
                tr(win.lang, "setup_installing", name="Node.js"),
                lambda: install_winget_package(WINGET_IDS["node"], "Node.js", "https://nodejs.org/en/download", lang=lang_snap),
            )
            return
        if action == "install_git":
            self.run_inline_setup_action(
                "install_git",
                tr(win.lang, "setup_installing", name="Git"),
                lambda: install_winget_package(WINGET_IDS["git"], "Git", "https://git-scm.com/download/win", lang=lang_snap),
            )
            return
        if action == "install_blender":
            self.run_inline_setup_action(
                "install_blender",
                tr(win.lang, "setup_installing", name="Blender"),
                lambda: install_winget_package(WINGET_IDS["blender"], "Blender", "https://www.blender.org/download/", lang=lang_snap),
            )
            return
        if action == "install_blender_addon":
            self.run_inline_setup_action(
                "install_blender_addon",
                tr(win.lang, "setup_installing", name="Blender MCP Addon"),
                lambda: install_and_enable_blender_addon(lang=lang_snap),
            )
            return
        if action == "install_unity":
            self.run_inline_setup_action(
                "install_unity",
                tr(win.lang, "setup_installing", name="Unity Hub"),
                lambda: install_winget_package(WINGET_IDS["unity"], "Unity Hub", "https://unity.com/download", lang=lang_snap),
            )
            return
        if action == "open_unity_hub":
            hub_exe = find_unity_hub_exe()
            if hub_exe is not None:
                subprocess.Popen([str(hub_exe)], env=clean_desktop_launch_env())
                win.set_status(tr(win.lang, "setup_hub_launched"))
            else:
                open_official_download("unity")
            return
        if action == "install_unity_server":
            um_t = next((t for t in win.tools if t.id == "unity_mcp"), None)
            u_port = int(dep_info.get("port") or (um_t.port if um_t and um_t.port else 8080))
            self.run_inline_setup_action(
                "install_unity_server",
                tr(win.lang, "setup_installing", name="mcpforunityserver"),
                lambda p=u_port: install_unity_mcp_server(lang=lang_snap, port=p),
            )
            return
        if action == "download_renderdoc":
            open_official_download("renderdoc")
            return
        if action == "install_unity_upm":
            p_path = str(dep_info.get("project_path") or "")
            if not p_path:
                self.open_setup_wizard()
                return
            self.run_inline_setup_action(
                "install_unity_upm",
                tr(win.lang, "setup_installing", name="com.coplaydev.unity-mcp"),
                lambda p=p_path: install_unity_mcp_upm_package(p, lang=lang_snap),
            )
            return
        if action == "enable_unity_autostart":
            u_port = int(dep_info.get("port") or 8080)
            self.run_inline_setup_action(
                "enable_unity_autostart",
                tr(win.lang, "setup_enabling_as"),
                lambda p=u_port: enable_unity_mcp_auto_start(port=p, lang=lang_snap),
            )
            return

        tr_tool = next((t for t in win.tools if t.id == "trellis"), None)
        bm_tool = next((t for t in win.tools if t.id == "blender_mcp"), None)
        um_tool = next((t for t in win.tools if t.id == "unity_mcp"), None)
        tr_res_map = {0: 512, 1: 1024, 2: 1536}
        tr_res = tr_res_map.get(int(tr_tool.mode_index), 1024) if tr_tool else 1024
        ok, msg = launch_host_app_for_tool(
            host_kind=str(dep_info.get("host", "")),
            projects_map=win.projects_map,
            target_scope=str(dep_info.get("scope", "GLOBAL")),
            headless=bool(dep_info.get("headless", False)),
            trellis_root=tr_tool.param_value if tr_tool else "",
            lang=win.lang,
            blender_port=int(dep_info.get("port") or (bm_tool.port if bm_tool and bm_tool.port else 9876)),
            unity_port=int(dep_info.get("port") or (um_tool.port if um_tool and um_tool.port else 8080)),
            trellis_port=int(tr_tool.port or 8790) if tr_tool else 8790,
            trellis_res=tr_res,
        )
        win.logs.add("INFO" if ok else "WARN", tr(win.lang, "log_src_host"), msg)
        win.set_status(msg)
        win._refresh_logs_tab()
        QTimer.singleShot(2500, win, win.run_health_scan)
