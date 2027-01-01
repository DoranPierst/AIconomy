"""Host app detection (Unity/Blender/TRELLIS), GPU VRAM visibility, and setup wizard bridge controller."""
from __future__ import annotations

import os
import pathlib
import threading
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QDialog, QFileDialog, QPushButton

from ...catalog import ToolSpec, profile_title
from ...environment import (
    EnvironmentSnapshot,
    OFFICIAL_URLS,
    WINGET_IDS,
    active_oauth_cli_runtimes,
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
    get_missing_host_dependencies,
    is_unity_project_dir,
    launch_host_app_for_tool,
    open_unity_hub,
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
            win._refresh_plugins_tab(lazy=True)
            if tool.enabled:
                win.runtime_ctrl.sync_live_environment_async(target_tools=[tool])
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
        oauth_clis = active_oauth_cli_runtimes(ws)
        return win._env_snapshot.missing_summary_count(
            ws_ids, required_runtimes=req_rts, oauth_cli_runtimes=oauth_clis
        )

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
            win.runtime_ctrl.sync_live_environment_async(target_tools=list(win.workspace_tools()))
            QTimer.singleShot(1200, win, win.run_health_scan)
            if retry_tid:
                retry_tool = next((t for t in win.tools if t.id == retry_tid), None)
                if retry_tool is not None:
                    QTimer.singleShot(400, win, lambda t=retry_tool: win.update_ctrl.run_library_install([t], enable_after=False))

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
        if getattr(win, "_vram_free_busy", False):
            return
        win._vram_free_busy = True
        if hasattr(win, "btn_vram_free"):
            win.btn_vram_free.setEnabled(False)
        lang_snap = win.lang

        def worker() -> None:
            ok, msg = free_trellis_vram(lang=lang_snap)
            safe_emit(win.bridge.vram_free_done, ok, msg)

        threading.Thread(target=worker, daemon=True).start()

    def on_free_vram_done(self, ok: bool, msg: str) -> None:
        win = self._win
        win._vram_free_busy = False
        if hasattr(win, "btn_vram_free"):
            win.btn_vram_free.setEnabled(True)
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

    def on_dcc_done(self, cur: dict[str, Any]) -> None:
        win = self._win
        win._dcc_busy = False
        prev = dict(win.last_detected_apps)
        unity_now = bool(cur.get("unity"))
        blender_now = bool(cur.get("blender"))
        u_proj = (
            str(cur.get("unity_project_path") or win._latest_live_map.get("unity_project_path") or "").strip()
            if unity_now
            else ""
        )
        cur_state = dict(cur)
        cur_state["unity_project_path"] = u_proj
        prev_u_proj = str(prev.get("unity_project_path") or "").strip()

        ws = win.workspace_tools()
        has_unity_ws = any(t.id in ("unity_mcp", "unity_pipeline") for t in ws)
        unity_already_on = any(t.id in ("unity_mcp", "unity_pipeline") and t.enabled for t in ws)
        has_blender_ws = any(t.id == "blender_mcp" for t in ws)
        blender_already_on = any(t.id == "blender_mcp" and t.enabled for t in ws)

        unity_transition = unity_now and (
            not prev.get("unity")
            or (u_proj and os.path.normcase(u_proj) != os.path.normcase(prev_u_proj))
        )
        blender_transition = blender_now and not prev.get("blender")

        dismissed: set[tuple[str, str]] = getattr(win, "_dismissed_profile_suggestions", set())
        if not unity_now and dismissed:
            dismissed.difference_update({k for k in dismissed if k[0] == "unity"})
        if not blender_now and dismissed:
            dismissed.difference_update({k for k in dismissed if k[0] == "blender"})

        if self._clear_stale_suggested_profile(unity_open=unity_now, blender_open=blender_now):
            self.refresh_host_dep_banner()

        if unity_transition or blender_transition:
            src_app = "unity" if unity_transition else "blender"
            prof_id, prof_lbl, ctx_lbl, is_proj_specific = win.resolve_matching_profile_for_context(
                u_proj if unity_transition else "",
                unity_open=unity_transition,
                blender_open=blender_transition and not unity_transition,
            )
            engine_relevant = (
                is_proj_specific
                or (unity_transition and has_unity_ws and not unity_already_on)
                or (blender_transition and not unity_transition and has_blender_ws and not blender_already_on)
            )
            if prof_id and engine_relevant and win.meta.get("active_profile") != prof_id:
                auto_switch = bool(win.meta.get("auto_switch_profiles", True))
                has_unsaved_custom = (not win.meta.get("active_profile")) and any(t.enabled for t in ws)
                if auto_switch and not has_unsaved_custom:
                    win._suggested_auto_profile = None
                    if win.apply_profile_by_id(prof_id, ask_confirm=False):
                        sw_msg = tr(win.lang, "msg_auto_profile_switched", ctx=ctx_lbl, prof=prof_lbl)
                        win.logs.add("INFO", tr(win.lang, "log_src_profile"), sw_msg)
                        win.set_status(sw_msg)
                        win._refresh_logs_tab()
                elif (src_app, prof_id) not in dismissed:
                    win._suggested_auto_profile = {
                        "profile_id": prof_id,
                        "profile_title": prof_lbl,
                        "context": ctx_lbl,
                        "source_app": src_app,
                    }
                    win.set_status(tr(win.lang, "msg_dcc_detected", app=ctx_lbl, prof=prof_lbl))
                    self.refresh_host_dep_banner()

        win.last_detected_apps = cur_state
        self.update_vram_visibility()

    def _clear_stale_suggested_profile(self, *, unity_open: bool, blender_open: bool) -> bool:
        """Clear `_suggested_auto_profile` when its triggering host app is no longer open or auto-detect is off."""
        win = self._win
        sugg = getattr(win, "_suggested_auto_profile", None)
        if not isinstance(sugg, dict) or not sugg.get("profile_id"):
            return False
        if not win.meta.get("auto_detect_apps", True):
            win._suggested_auto_profile = None
            return True
        src_app = str(sugg.get("source_app") or "").lower()
        is_closed = (
            (src_app == "unity" and not unity_open)
            or (src_app == "blender" and not blender_open)
            or (src_app not in ("unity", "blender") and not unity_open and not blender_open)
        )
        if is_closed:
            win._suggested_auto_profile = None
            return True
        return False

    def reconcile_suggested_profile_with_live_map(self, live_map: dict[str, str]) -> bool:
        """Keep `_suggested_auto_profile` in sync with 3s live process scans so closed apps clear immediately."""
        win = self._win
        unity_open = live_map.get("unity_open") == "1"
        blender_open = live_map.get("blender_open") == "1"
        dismissed: set[tuple[str, str]] = getattr(win, "_dismissed_profile_suggestions", set())
        if not unity_open and dismissed:
            dismissed.difference_update({k for k in dismissed if k[0] == "unity"})
        if not blender_open and dismissed:
            dismissed.difference_update({k for k in dismissed if k[0] == "blender"})
        return self._clear_stale_suggested_profile(unity_open=unity_open, blender_open=blender_open)

    def dismiss_suggested_profile(self) -> None:
        """Dismiss the current profile-switch suggestion banner until the host app is reopened."""
        win = self._win
        sugg = getattr(win, "_suggested_auto_profile", None)
        if isinstance(sugg, dict) and sugg.get("profile_id"):
            dismissed = getattr(win, "_dismissed_profile_suggestions", None)
            if not isinstance(dismissed, set):
                dismissed = set()
                win._dismissed_profile_suggestions = dismissed
            src_app = str(sugg.get("source_app") or "").lower()
            dismissed.add((src_app, str(sugg["profile_id"])))
        win._suggested_auto_profile = None
        self.refresh_host_dep_banner()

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
        sugg = getattr(win, "_suggested_auto_profile", None)
        if isinstance(sugg, dict) and sugg.get("profile_id"):
            if not win.meta.get("auto_detect_apps", True) or win.meta.get("active_profile") == sugg["profile_id"]:
                win._suggested_auto_profile = None
            else:
                p_lbl = str(sugg.get("profile_title") or "")
                c_lbl = str(sugg.get("context") or "")
                missing.append(
                    {
                        "action": "apply_suggested_profile",
                        "profile_id": str(sugg["profile_id"]),
                        "host": "profile",
                        "title": tr(win.lang, "banner_prof_match", ctx=c_lbl, prof=p_lbl),
                        "detail": tr(win.lang, "banner_prof_match_tip", prof=p_lbl),
                        "btn_label": tr(win.lang, "banner_btn_switch_prof", prof=p_lbl),
                    }
                )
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
        has_host_missing = any(m.get("host") not in ("profile", "clients") for m in missing)
        win.host_dep_lbl.setText(
            tr(win.lang, "banner_host_missing", titles=titles) if has_host_missing else titles
        )
        for m in missing:
            btn = QPushButton(m["btn_label"])
            btn.setObjectName("warnBtn")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setToolTip(m["detail"])
            btn.clicked.connect(lambda _=False, info=m: self.handle_launch_host_app(info))
            win.host_dep_btns_lay.addWidget(btn)
            if m.get("action") == "apply_suggested_profile":
                dismiss_btn = QPushButton(tr(win.lang, "banner_dismiss"))
                dismiss_btn.setObjectName("ghostBtn")
                dismiss_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                dismiss_btn.clicked.connect(self.dismiss_suggested_profile)
                win.host_dep_btns_lay.addWidget(dismiss_btn)
        win.host_dep_banner.show()

    def handle_launch_host_app(self, dep_info: dict[str, Any]) -> None:
        win = self._win
        action = str(dep_info.get("action") or "launch")
        lang_snap = win.lang

        if action == "open_setup":
            self.open_setup_wizard()
            return
        if action == "apply_suggested_profile":
            win._suggested_auto_profile = None
            pid = str(dep_info.get("profile_id") or "")
            if pid:
                win.apply_profile_by_id(pid, ask_confirm=False)
            self.refresh_host_dep_banner()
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
            if open_unity_hub(find_unity_hub_exe()):
                win.set_status(tr(win.lang, "setup_hub_launched"))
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
        if action == "install_companion":
            cid = str(dep_info.get("companion_id") or "")
            cname = str(dep_info.get("companion_name") or cid or "App")
            wg_id = WINGET_IDS.get(cid, "")
            dl_url = OFFICIAL_URLS.get(cid, "")
            if wg_id:
                self.run_inline_setup_action(
                    f"install_companion_{cid}",
                    tr(win.lang, "setup_installing", name=cname),
                    lambda p=wg_id, n=cname, u=dl_url: install_winget_package(p, n, u, lang=lang_snap),
                )
            elif cid:
                open_official_download(cid)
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
        if action == "reveal_blockbench_plugin":
            import subprocess
            from ...environment import find_blockbench_mcp_plugin_js
            from ...host_apps import clean_desktop_launch_env

            plug_path = str(dep_info.get("plugin_path") or "") or find_blockbench_mcp_plugin_js()
            if plug_path and pathlib.Path(plug_path).is_file():
                if os.name == "nt":
                    subprocess.Popen(
                        ["explorer.exe", f"/select,{plug_path}"],
                        env=clean_desktop_launch_env(),
                        close_fds=True,
                    )
                msg_bb = (
                    "1) Açılan blockbench_mcp.js dosyasını Blockbench penceresine sürükleyin (Always allow). "
                    "2) Blockbench -> File -> Preferences -> Settings -> General -> MCP Access Token'ı kopyalayıp BBMCP_TOKEN'a yapıştırın."
                    if lang_snap == "tr"
                    else "1) Drag blockbench_mcp.js onto Blockbench (Always allow). "
                    "2) Copy the token from Blockbench -> File -> Preferences -> Settings -> General -> MCP Access Token and paste into BBMCP_TOKEN."
                )
            else:
                msg_bb = (
                    "blockbench_mcp.js henüz indirilmemiş. Önce Eklentiler sekmesinden Blockbench Low-Poly 3D MCP paketini kurun."
                    if lang_snap == "tr"
                    else "blockbench_mcp.js is not downloaded yet. Install Blockbench Low-Poly 3D MCP from the Plugins tab first."
                )
            win.logs.add("INFO", tr(win.lang, "log_src_host"), msg_bb)
            win.set_status(msg_bb)
            win._refresh_logs_tab()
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
