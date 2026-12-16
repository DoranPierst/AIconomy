"""Runtime lifecycle controller: Start/Stop state machine, initial probe, live sync, Unity reconnect grace."""
from __future__ import annotations

import copy
import threading
from typing import TYPE_CHECKING

from PySide6.QtCore import QTimer

from ...catalog import ToolSpec
from ...diagnostics import measure_tool_schema_tokens
from ...i18n import tr
from ...mcp_config import (
    sync_blender_skills_on_disk,
    sync_caveman_on_disk,
    sync_custom_skill_tools_on_disk,
    sync_mcp_json_clients,
)
from ...processes import (
    enforce_tool_runtime_state,
    has_running_ai_client_processes,
    probe_tool_health,
    scan_live_process_locations,
    stop_all_managed_services,
    wait_for_started_ports,
)
from ...tokens import fmt_tokens, schema_cache_key
from ..icons import make_icon
from ..workers import safe_emit

if TYPE_CHECKING:
    from ..main_window import MainWindow


class RuntimeController:
    """Owns Start/Stop transitions, initial probe, debounced live config sync, idle auto-stop, and Unity grace polling."""

    def __init__(self, win: "MainWindow") -> None:
        self._win = win

    def apply_runtime_button_visuals(self) -> None:
        win = self._win
        if not hasattr(win, "btn_runtime"):
            return
        is_light = win.meta.get("theme", "dark") == "light"
        st = win._runtime_state
        if st == "probing":
            obj_name = "runtimeStartBtn"
            text = tr(win.lang, "btn_start_tools")
            tip = tr(win.lang, "tip_probing_tools")
            enabled = False
            icon_name = "play"
            ic_col = "#047857" if is_light else "#6ee7b7"
        elif st == "starting":
            obj_name = "runtimeStartBtn"
            text = tr(win.lang, "btn_starting_tools")
            tip = tr(win.lang, "msg_tools_starting")
            enabled = False
            icon_name = "play"
            ic_col = "#047857" if is_light else "#6ee7b7"
        elif st == "running":
            obj_name = "runtimeStopBtn"
            text = tr(win.lang, "btn_stop_tools")
            tip = tr(win.lang, "tip_stop_tools")
            enabled = True
            icon_name = "stop"
            ic_col = "#ffffff" if is_light else "#fef3c7"
        elif st == "stopping":
            obj_name = "runtimeStopBtn"
            text = tr(win.lang, "btn_stopping_tools")
            tip = tr(win.lang, "msg_tools_stopping")
            enabled = False
            icon_name = "stop"
            ic_col = "#92400e" if is_light else "#fcd34d"
        else:
            has_enabled = any(t.enabled for t in win.workspace_tools())
            obj_name = "runtimeStartBtn"
            text = tr(win.lang, "btn_start_tools")
            tip = tr(win.lang, "tip_start_tools" if has_enabled else "tip_start_no_enabled")
            enabled = has_enabled
            icon_name = "play"
            ic_col = "#ffffff" if has_enabled else ("#64748b" if is_light else "#94a3b8")

        prev_obj = win.btn_runtime.objectName()
        win.btn_runtime.setObjectName(obj_name)
        win.btn_runtime.setText(text)
        win.btn_runtime.setToolTip(tip)
        win.btn_runtime.setEnabled(enabled)
        win.btn_runtime.setIcon(make_icon(icon_name, ic_col, 14))
        if prev_obj != obj_name:
            win.style().unpolish(win.btn_runtime)
            win.style().polish(win.btn_runtime)
        win.btn_runtime.update()

    def set_runtime_ui_state(self, new_state: str) -> None:
        win = self._win
        win._runtime_state = new_state
        win.runtime_started = new_state == "running"
        self.apply_runtime_button_visuals()
        win._rebuild_tray_menu()
        if hasattr(win, "token_summary_btn") and hasattr(win, "table"):
            active_tok, saved_tok = win._calculate_token_economy()
            tok_key = "token_summary" if win.runtime_started else "token_summary_stopped"
            win.token_summary_btn.setText(
                tr(win.lang, tok_key, act=fmt_tokens(active_tok), sav=fmt_tokens(saved_tok))
            )

    def pause_all_configs_and_skills_on_disk(
        self,
        tools_snap: list[ToolSpec],
        skills_snap: set[str],
        proj_snap: dict[str, str],
        lang_snap: str,
    ) -> None:
        """Pause AIconomy-managed MCP entries and skills on disk without mutating saved tool toggles."""
        win = self._win
        bs_tool = next((x for x in tools_snap if x.id == "blender_skills"), None)
        if bs_tool:
            sync_blender_skills_on_disk(
                skills_snap,
                False,
                bs_tool.project_scope,
                proj_snap,
                lang=lang_snap,
                clients=dict(bs_tool.clients),
                runtime_active=False,
            )
        cv_tool = next((x for x in tools_snap if x.id == "caveman"), None)
        if cv_tool:
            sync_caveman_on_disk(cv_tool, lang=lang_snap, runtime_active=False, projects_map=proj_snap)
        sync_custom_skill_tools_on_disk(tools_snap, lang=lang_snap, runtime_active=False, projects_map=proj_snap)
        sync_mcp_json_clients(tools_snap, win.vault, proj_snap, lang=lang_snap, runtime_active=False)

    def shutdown_managed_runtime_sync(self) -> None:
        """Synchronously stop all managed servers and pause configs/skills on application exit."""
        win = self._win
        if getattr(win, "_shutdown_done", False):
            return
        win._shutdown_done = True
        win._runtime_epoch += 1
        try:
            win.tick_timer.stop()
            win._sync_debounce.stop()
        except Exception:
            pass
        if not win.sync_live_environment:
            return
        tools_snap = copy.deepcopy(win.tools)
        skills_snap = set(win.active_skills)
        proj_snap = dict(win.projects_map)
        lang_snap = win.lang
        with win._sync_lock:
            try:
                stop_all_managed_services(tools_snap, lang=lang_snap)
            except Exception:
                pass
            try:
                self.pause_all_configs_and_skills_on_disk(tools_snap, skills_snap, proj_snap, lang_snap)
            except Exception:
                pass

    def run_initial_runtime_probe(self) -> None:
        """Always start cleanly in stopped state: clean orphaned servers & pause configs until user clicks Start."""
        win = self._win
        self.set_runtime_ui_state("probing")
        all_tools_snap = copy.deepcopy(win.tools)
        snap_tools = [t for t in all_tools_snap if getattr(t, "in_workspace", True)]
        skills_snap = set(win.active_skills)
        sk_cnt = len(skills_snap)
        proj_snap = dict(win.projects_map)
        lang_snap = win.lang
        missing_keys = win._missing_required_vault_keys()
        locked_keys = win._locked_vault_keys()

        def worker() -> None:
            live_map: dict[str, str] = {}
            out: list[tuple[str, bool, str, str, int, str, str]] = []
            try:
                if win.sync_live_environment:
                    with win._sync_lock:
                        stop_all_managed_services(
                            all_tools_snap,
                            lang=lang_snap,
                            preserve_connected_unity=True,
                        )
                        self.pause_all_configs_and_skills_on_disk(all_tools_snap, skills_snap, proj_snap, lang_snap)
                live_map = scan_live_process_locations(lang=lang_snap)
                for t in snap_tools:
                    ok, h_state, ping_str, ms, detail, loc_detail = probe_tool_health(
                        t,
                        sk_cnt,
                        proj_snap,
                        live_map,
                        lang=lang_snap,
                        missing_required_keys=missing_keys,
                        runtime_active=False,
                        locked_vault_keys=locked_keys,
                    )
                    out.append((t.id, ok, h_state, ping_str, ms, detail, loc_detail))
            except Exception:
                pass
            finally:
                safe_emit(win.bridge.runtime_transition_done, "stopped", out, live_map, "")

        threading.Thread(target=worker, daemon=True).start()

    def on_runtime_btn_clicked(self) -> None:
        win = self._win
        if win._runtime_state == "stopped":
            self.start_all_tools()
        elif win._runtime_state == "running":
            self.stop_all_tools()

    def start_all_tools(self) -> None:
        """Start all enabled tool servers, sync AI client configs, measure HTTP schemas, and verify ports."""
        win = self._win
        if win._runtime_state != "stopped":
            return
        enabled_tools = [t for t in win.workspace_tools() if t.enabled]
        if not enabled_tools:
            win.set_status(tr(win.lang, "msg_no_enabled_to_start"))
            return

        win._sync_debounce.stop()
        win._sync_pending_ids.clear()
        win._sync_stop_ids.clear()
        win._sync_restart_ids.clear()
        win._sync_force_remove_keys.clear()
        win._runtime_epoch += 1
        self.set_runtime_ui_state("starting")
        win.set_status(tr(win.lang, "msg_tools_starting"))

        tools_snap = copy.deepcopy(win.tools)
        ws_snap = [x for x in tools_snap if getattr(x, "in_workspace", True)]
        skills_snap = set(win.active_skills)
        proj_snap = dict(win.projects_map)
        lang_snap = win.lang
        missing_keys = win._missing_required_vault_keys()
        locked_keys = win._locked_vault_keys()

        def worker() -> None:
            started_ports: list[int] = []
            measured_schemas: dict[str, int] = {}
            with win._sync_lock:
                if win.sync_live_environment:
                    for t_obj in ws_snap:
                        if t_obj.enabled:
                            note = enforce_tool_runtime_state(
                                t_obj, proj_snap, allow_stop=False, allow_start=True, lang=lang_snap
                            )
                            if note and t_obj.port:
                                started_ports.append(int(t_obj.port))
                    bs_tool = next((x for x in tools_snap if x.id == "blender_skills"), None)
                    if bs_tool:
                        sync_blender_skills_on_disk(
                            skills_snap,
                            bool(getattr(bs_tool, "in_workspace", True) and bs_tool.enabled),
                            bs_tool.project_scope,
                            proj_snap,
                            lang=lang_snap,
                            clients=dict(bs_tool.clients),
                            runtime_active=True,
                        )
                    cv_tool = next((x for x in tools_snap if x.id == "caveman"), None)
                    if cv_tool:
                        sync_caveman_on_disk(cv_tool, lang=lang_snap, projects_map=proj_snap)
                    sync_custom_skill_tools_on_disk(tools_snap, lang=lang_snap, projects_map=proj_snap)
                    sync_mcp_json_clients(tools_snap, win.vault, proj_snap, lang=lang_snap)
                    if started_ports:
                        wait_for_started_ports(started_ports, timeout=2.5)
                    for t_obj in ws_snap:
                        if t_obj.enabled and t_obj.id in ("serena", "unity_mcp"):
                            tok_val = measure_tool_schema_tokens(t_obj, win.vault)
                            if isinstance(tok_val, int) and tok_val > 0:
                                measured_schemas[schema_cache_key(t_obj)] = tok_val

                live_map = scan_live_process_locations(lang=lang_snap)
                out = []
                for x in ws_snap:
                    ok, h_state, ping_str, ms, detail, loc_detail = probe_tool_health(
                        x,
                        len(skills_snap),
                        proj_snap,
                        live_map,
                        lang=lang_snap,
                        missing_required_keys=missing_keys,
                        locked_vault_keys=locked_keys,
                    )
                    out.append((x.id, ok, h_state, ping_str, ms, detail, loc_detail))

            if measured_schemas:
                safe_emit(win.bridge.schema_measure_done, measured_schemas, len(measured_schemas))
            en_cnt = sum(1 for x in ws_snap if x.enabled)
            summary = tr(lang_snap, "msg_tools_started", n=en_cnt)
            safe_emit(win.bridge.runtime_transition_done, "running", out, live_map, summary)

        threading.Thread(target=worker, daemon=True).start()

    def stop_all_tools(self) -> None:
        """Stop all managed tool processes and keep the button locked until processes and ports close."""
        win = self._win
        if win._runtime_state != "running":
            return
        win._sync_debounce.stop()
        win._sync_pending_ids.clear()
        win._sync_stop_ids.clear()
        win._sync_restart_ids.clear()
        win._sync_force_remove_keys.clear()
        win._runtime_epoch += 1
        self.set_runtime_ui_state("stopping")
        win.set_status(tr(win.lang, "msg_tools_stopping"))

        tools_snap = copy.deepcopy(win.tools)
        ws_snap = [x for x in tools_snap if getattr(x, "in_workspace", True)]
        skills_snap = set(win.active_skills)
        proj_snap = dict(win.projects_map)
        lang_snap = win.lang
        missing_keys = win._missing_required_vault_keys()
        locked_keys = win._locked_vault_keys()

        def worker() -> None:
            detail_msg = ""
            with win._sync_lock:
                if win.sync_live_environment:
                    _cnt, detail_msg = stop_all_managed_services(ws_snap, lang=lang_snap)
                    self.pause_all_configs_and_skills_on_disk(tools_snap, skills_snap, proj_snap, lang_snap)
                live_map = scan_live_process_locations(lang=lang_snap)
                out = []
                for x in ws_snap:
                    ok, h_state, ping_str, ms, detail, loc_detail = probe_tool_health(
                        x,
                        len(skills_snap),
                        proj_snap,
                        live_map,
                        lang=lang_snap,
                        missing_required_keys=missing_keys,
                        runtime_active=False,
                        locked_vault_keys=locked_keys,
                    )
                    out.append((x.id, ok, h_state, ping_str, ms, detail, loc_detail))

            summary = tr(lang_snap, "msg_tools_stopped")
            if detail_msg:
                summary = f"{summary} ({detail_msg})"
            safe_emit(win.bridge.runtime_transition_done, "stopped", out, live_map, summary)

        threading.Thread(target=worker, daemon=True).start()

    def on_runtime_transition_done(
        self,
        target_state: str,
        results: list[tuple[str, bool, str, str, int, str, str]],
        live_map: dict[str, str] | None,
        summary_msg: str,
    ) -> None:
        win = self._win
        if live_map is not None:
            win._latest_live_map = live_map
        by_id = {t.id: t for t in win.tools}
        for tid, _ok, h_state, ping_str, ms, _detail, loc_detail in results:
            t = by_id.get(tid)
            if t is not None:
                t.live_location_detail = loc_detail
                if t.enabled and h_state == "off":
                    continue
                if not t.enabled and h_state != "off":
                    t.health_state = "off"
                    t.last_ping = tr(win.lang, "st_disabled")
                    t.last_latency_ms = -1
                    continue
                t.health_state = h_state
                t.last_ping = ping_str
                t.last_latency_ms = ms

        self.set_runtime_ui_state(target_state)
        win._refresh_table()
        win.host_ctrl.refresh_host_dep_banner()
        win.host_ctrl.update_vram_bar()
        if summary_msg:
            win.logs.add("INFO", tr(win.lang, "log_src_runtime"), summary_msg)
            win._refresh_logs_tab()
            win.set_status(summary_msg)
        self.schedule_unity_reconnect_poll_if_needed()
        if win.sync_live_environment:
            win.run_duplicate_scan_async(manual=False)
        if not win._startup_ready_fired:
            win._startup_ready_fired = True
            cb = getattr(win, "_on_startup_ready", None)
            win._on_startup_ready = None
            win._startup_progress_cb = None
            if callable(cb):
                cb()

    def on_bg_schema_measure_done(self, measured: dict[str, int], _count: int) -> None:
        win = self._win
        if not isinstance(measured, dict) or not measured:
            return
        cache = win.meta.setdefault("schema_token_cache", {})
        if isinstance(cache, dict):
            cache.update(measured)
        win._save_state()
        win._refresh_table()

    def sync_live_environment_async(
        self,
        target_tools: list[ToolSpec] | None = None,
        allow_stop: bool = True,
        restart_running: bool = False,
        force_remove_keys: set[str] | None = None,
    ) -> None:
        win = self._win
        if not win.sync_live_environment:
            return
        targets = list(target_tools) if target_tools is not None else list(win.tools)
        ids = {t.id for t in targets}
        win._sync_pending_ids.update(ids)
        if allow_stop:
            win._sync_stop_ids.update(ids)
        if restart_running:
            win._sync_restart_ids.update(ids)
        if force_remove_keys:
            win._sync_force_remove_keys.update(k for k in force_remove_keys if k)
        win._sync_debounce.start()

    def flush_live_sync(self) -> None:
        win = self._win
        target_ids = set(win._sync_pending_ids)
        stop_ids = set(win._sync_stop_ids)
        restart_ids = set(win._sync_restart_ids)
        explicit_force_keys = set(win._sync_force_remove_keys)
        win._sync_pending_ids.clear()
        win._sync_stop_ids.clear()
        win._sync_restart_ids.clear()
        win._sync_force_remove_keys.clear()

        tools_snap = copy.deepcopy(win.tools)
        ws_snap = [x for x in tools_snap if getattr(x, "in_workspace", True)]
        skills_snap = set(win.active_skills)
        proj_snap = dict(win.projects_map)
        lang_snap = win.lang
        epoch_snap = win._runtime_epoch
        missing_keys = win._missing_required_vault_keys()
        locked_keys = win._locked_vault_keys()

        def worker() -> None:
            measured_schemas: dict[str, int] = {}
            started_ports: list[int] = []
            restarted_http: list[ToolSpec] = []
            with win._sync_lock:
                if win._runtime_epoch != epoch_snap:
                    return
                allow_start_flag = bool(win.runtime_started and win._runtime_state == "running")
                for t_obj in tools_snap:
                    if t_obj.id in target_ids and (getattr(t_obj, "in_workspace", True) or t_obj.id in stop_ids):
                        note = enforce_tool_runtime_state(
                            t_obj,
                            proj_snap,
                            allow_stop=(t_obj.id in stop_ids),
                            allow_start=(allow_start_flag and getattr(t_obj, "in_workspace", True)),
                            restart_if_running=(t_obj.id in restart_ids),
                            lang=lang_snap,
                        )
                        if note and t_obj.port and t_obj.enabled and allow_start_flag:
                            started_ports.append(int(t_obj.port))
                        if (note or t_obj.id in restart_ids) and t_obj.enabled and allow_start_flag and t_obj.id in ("serena", "unity_mcp"):
                            restarted_http.append(t_obj)
                bs_tool = next((x for x in tools_snap if x.id == "blender_skills"), None)
                if bs_tool:
                    sync_blender_skills_on_disk(
                        skills_snap,
                        bool(getattr(bs_tool, "in_workspace", True) and bs_tool.enabled),
                        bs_tool.project_scope,
                        proj_snap,
                        lang=lang_snap,
                        clients=dict(bs_tool.clients),
                        runtime_active=allow_start_flag,
                    )
                cv_tool = next((x for x in tools_snap if x.id == "caveman"), None)
                if cv_tool:
                    sync_caveman_on_disk(
                        cv_tool, lang=lang_snap, runtime_active=allow_start_flag, projects_map=proj_snap
                    )
                sync_custom_skill_tools_on_disk(
                    tools_snap, lang=lang_snap, runtime_active=allow_start_flag, projects_map=proj_snap
                )
                removed_keys = {
                    x.mcp_server_key
                    for x in tools_snap
                    if x.id in stop_ids and x.mcp_server_key and not getattr(x, "in_workspace", True)
                } | explicit_force_keys
                sync_mcp_json_clients(
                    tools_snap,
                    win.vault,
                    proj_snap,
                    lang=lang_snap,
                    runtime_active=allow_start_flag,
                    extra_managed_keys=removed_keys,
                )
                if started_ports:
                    wait_for_started_ports(started_ports, timeout=2.5)
                for t_http in restarted_http:
                    tok_val = measure_tool_schema_tokens(t_http, win.vault)
                    if isinstance(tok_val, int) and tok_val > 0:
                        measured_schemas[schema_cache_key(t_http)] = tok_val
                eff_lang = win.lang
                live_map = scan_live_process_locations(lang=eff_lang)
                out = []
                for x in ws_snap:
                    ok, h_state, ping_str, ms, detail, loc_detail = probe_tool_health(
                        x,
                        len(skills_snap),
                        proj_snap,
                        live_map,
                        lang=eff_lang,
                        missing_required_keys=missing_keys,
                        runtime_active=allow_start_flag,
                        locked_vault_keys=locked_keys,
                    )
                    out.append((x.id, ok, h_state, ping_str, ms, detail, loc_detail))
            if win._runtime_epoch != epoch_snap:
                return
            if win.sync_live_environment:
                win._dup_rescan_pending = True
            if measured_schemas:
                safe_emit(win.bridge.schema_measure_done, measured_schemas, len(measured_schemas))
            if win.lang == eff_lang:
                safe_emit(win.bridge.health_done, out, live_map, True, epoch_snap)

        threading.Thread(target=worker, daemon=True).start()

    def check_idle_http_autostop(self) -> None:
        win = self._win
        if not win.sync_live_environment or not win.meta.get("auto_stop_idle_http", False):
            win._no_client_seconds = 0
            return
        if win._runtime_state != "running":
            win._no_client_seconds = 0
            return
        if has_running_ai_client_processes():
            win._no_client_seconds = 0
            return
        win._no_client_seconds += 10
        if win._no_client_seconds >= 300:
            win._no_client_seconds = 0
            msg = tr(win.lang, "msg_idle_autostop")
            win.logs.add("INFO", tr(win.lang, "log_src_runtime"), msg)
            win._refresh_logs_tab()
            win.set_status(msg)
            self.stop_all_tools()

    def schedule_unity_reconnect_poll_if_needed(self) -> None:
        """While Unity MCP is inside its post-start reconnect grace window, auto-reprobe every 3.5s until green."""
        win = self._win
        if win._runtime_state != "running" or getattr(win, "_shutdown_done", False):
            return
        um = next((t for t in win.tools if t.id == "unity_mcp" and t.enabled and getattr(t, "in_workspace", True)), None)
        if um is None:
            return
        connecting_lbl = tr(win.lang, "st_unity_connecting", port=int(um.port or 8080))
        if um.health_state == "idle" and um.last_ping == connecting_lbl:
            if not win._unity_reconnect_poll_pending:
                win._unity_reconnect_poll_pending = True

                def _fire() -> None:
                    win._unity_reconnect_poll_pending = False
                    if win._runtime_state == "running" and not getattr(win, "_shutdown_done", False):
                        win.run_health_scan(silent=True)

                QTimer.singleShot(3500, win, _fire)
