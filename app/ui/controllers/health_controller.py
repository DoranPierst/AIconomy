"""Health, diagnostics, auto-heal, zombie port cleanup, and duplicate/bloat scan controller."""
from __future__ import annotations

import copy
import pathlib
import threading
import time
from typing import TYPE_CHECKING

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget

from ...auto_heal import HealPlan, detect_background_heal_plans, execute_background_heal_plan
from ...catalog import ToolSpec
from ...duplicate_detector import DuplicateScanReport, scan_duplicate_configs_and_bloat
from ...i18n import tr
from ...oauth import supports_oauth
from ...processes import (
    enforce_tool_runtime_state,
    find_port_owner,
    kill_zombie_port_process,
    probe_tool_health,
    scan_live_process_locations,
)
from ...tokens import fmt_tokens
from ..dialogs import DiagnosticsDialog, SettingsDialog
from ..workers import safe_emit

if TYPE_CHECKING:
    from ..main_window import MainWindow


class HealthController:
    """Owns periodic health scans, silent live watch, auto-heal, port cleanup, diagnostics, and duplicate scans."""

    def __init__(self, win: "MainWindow") -> None:
        self._win = win

    def open_diagnostics(self, initial_tab: int = 0) -> None:
        win = self._win
        dlg = DiagnosticsDialog(win, initial_tab=initial_tab)
        dlg.exec()

    def on_second_tick(self) -> None:
        win = self._win
        # Adaptive Tray Sleep Mode: when minimized/hidden, throttle polling to 60s and pause VRAM/DCC checks
        if not win.isVisible():
            win._tray_sleep_ticks += 1
            if win._tray_sleep_ticks % 10 == 0:
                win._check_idle_http_autostop()
            if win._tray_sleep_ticks >= 60:
                win._tray_sleep_ticks = 0
                self.run_silent_live_watch()
            return

        win._tray_sleep_ticks = 0
        win.seconds_left -= 1
        if win.seconds_left <= 0:
            self.run_health_scan()
        elif win.seconds_left % 3 == 0:
            self.run_silent_live_watch()

        if win.seconds_left % 10 == 0:
            ws_ids = {t.id for t in win.workspace_tools()}
            if "trellis" in ws_ids or win._should_show_trellis_controls():
                win._update_vram_bar()
            win._check_idle_http_autostop()
            has_dcc_tools = bool(ws_ids & {"unity_mcp", "unity_pipeline", "blender_mcp", "trellis"})
            if win.meta.get("auto_detect_apps", True) and (has_dcc_tools or win.last_detected_apps.get("trellis_server")):
                win._check_dcc_auto_switch()

    def run_silent_live_watch(self) -> None:
        win = self._win
        if win._live_watch_busy:
            return
        win._live_watch_busy = True
        snap_tools = copy.deepcopy(win.workspace_tools())
        sk_cnt = len(win.active_skills)
        proj_snap = dict(win.projects_map)
        missing_keys = win._missing_required_vault_keys()
        locked_keys = win._locked_vault_keys()
        rt_active = bool(win.runtime_started and win._runtime_state == "running")
        epoch_snap = win._runtime_epoch

        def worker() -> None:
            try:
                eff_lang = win.lang
                live_map = scan_live_process_locations(lang=eff_lang)
                out = []
                for t in snap_tools:
                    ok, h_state, ping_str, ms, detail, loc_detail = probe_tool_health(
                        t,
                        sk_cnt,
                        proj_snap,
                        live_map,
                        lang=eff_lang,
                        missing_required_keys=missing_keys,
                        runtime_active=rt_active,
                        locked_vault_keys=locked_keys,
                    )
                    out.append((t.id, ok, h_state, ping_str, ms, detail, loc_detail))
                if win.lang == eff_lang and win._runtime_epoch == epoch_snap:
                    safe_emit(win.bridge.health_done, out, live_map, True, epoch_snap)
            finally:
                win._live_watch_busy = False

        threading.Thread(target=worker, daemon=True).start()

    def run_health_scan(self, silent: bool = False) -> None:
        win = self._win
        win.seconds_left = 30
        if win._health_busy:
            win._health_pending = True
            return
        win._health_busy = True
        win._health_pending = False
        if not silent:
            win.set_status(tr(win.lang, "msg_scanning"))
        snap_tools = copy.deepcopy(win.workspace_tools())
        sk_cnt = len(win.active_skills)
        proj_snap = dict(win.projects_map)
        lang_snap = win.lang
        missing_keys = win._missing_required_vault_keys()
        locked_keys = win._locked_vault_keys()
        rt_active = bool(win.runtime_started and win._runtime_state == "running")
        epoch_snap = win._runtime_epoch

        def worker() -> None:
            out = []
            live_map: dict[str, str] = {}
            try:
                live_map = scan_live_process_locations(lang=lang_snap)
                for t in snap_tools:
                    ok, h_state, ping_str, ms, detail, loc_detail = probe_tool_health(
                        t,
                        sk_cnt,
                        proj_snap,
                        live_map,
                        lang=lang_snap,
                        missing_required_keys=missing_keys,
                        runtime_active=rt_active,
                        locked_vault_keys=locked_keys,
                    )
                    out.append((t.id, ok, h_state, ping_str, ms, detail, loc_detail))
            finally:
                win._health_busy = False
            if win._runtime_epoch != epoch_snap:
                return
            if win.lang == lang_snap:
                safe_emit(win.bridge.health_done, out, live_map, silent, epoch_snap)
            else:
                win._health_pending = True
                safe_emit(win.bridge.health_done, [], None, True, epoch_snap)

        threading.Thread(target=worker, daemon=True).start()

    def on_health_results(
        self,
        results: list[tuple[str, bool, str, str, int, str, str]],
        live_map: dict[str, str] | None = None,
        silent: bool = False,
        epoch: int = -1,
    ) -> None:
        win = self._win
        if getattr(win, "_shutdown_done", False) or getattr(win, "_is_closing", False) or not win.data_dir.is_dir():
            return
        if epoch >= 0 and epoch != win._runtime_epoch:
            return
        if getattr(win, "_health_pending", False) and not win._health_busy:
            win._health_pending = False
            QTimer.singleShot(20, win, self.run_health_scan)
            if not results:
                return
        if isinstance(live_map, dict):
            win._latest_live_map = live_map
        by_id = {t.id: t for t in win.tools}
        state_changed = False

        for tid, ok, h_state, ping_str, ms, detail, loc_detail in results:
            if tid in by_id:
                t = by_id[tid]
                if t.enabled and h_state == "off":
                    t.live_location_detail = loc_detail
                    continue
                if not t.enabled and h_state != "off":
                    t.health_state = "off"
                    t.last_ping = tr(win.lang, "st_disabled")
                    t.last_latency_ms = -1
                    t.live_location_detail = loc_detail
                    continue
                if t.health_state != h_state or t.live_location_detail != loc_detail or (
                    h_state != "ok" and t.last_ping != ping_str
                ):
                    state_changed = True
                t.health_state = h_state
                t.last_ping = ping_str
                t.last_latency_ms = ms
                t.live_location_detail = loc_detail
                now_mono = time.monotonic()
                if t.enabled and t.port and not ok and h_state in ("warn", "error") and tid != "trellis":
                    if not silent and now_mono - win._last_warn_time.get(tid, 0.0) > 300.0:
                        win._last_warn_time[tid] = now_mono
                        win.logs.add(
                            "WARN",
                            t.name,
                            tr(win.lang, "log_srv_no_resp", status=ping_str),
                            detail,
                            t.port,
                        )
                elif t.enabled and h_state in ("warn", "error") and not silent:
                    if now_mono - win._last_warn_time.get(tid, 0.0) > 300.0:
                        win._last_warn_time[tid] = now_mono
                        win.logs.add(
                            "WARN",
                            t.name,
                            tr(win.lang, "log_issue_detected", status=ping_str),
                            detail,
                            t.port,
                        )

        if win.sync_live_environment:
            bg_plans = detect_background_heal_plans(
                win.tools,
                win._latest_live_map,
                results,
                runtime_running=bool(win.runtime_started and win._runtime_state == "running"),
                lang=win.lang,
                projects_map=win.projects_map,
            )
            now_h = time.monotonic()
            for plan in bg_plans:
                cool_key = f"{plan.action_id}:{plan.tool_id}:{plan.port}"
                if now_h - win._auto_heal_cooldown.get(cool_key, 0.0) > 60.0:
                    win._auto_heal_cooldown[cool_key] = now_h
                    self.run_log_auto_heal(plan, auto_triggered=True)

        win._update_vram_visibility()
        win._schedule_unity_reconnect_poll_if_needed()
        has_open_popup = QApplication.activePopupWidget() is not None
        if silent:
            if not has_open_popup:
                win._refresh_host_dep_banner()
                if state_changed:
                    win._refresh_table()
            return

        if not has_open_popup:
            win._refresh_table()
            win._refresh_host_dep_banner()
        win._refresh_logs_tab()
        win._update_vram_bar()
        win.set_status(tr(win.lang, "msg_scan_done"))

    def run_log_auto_heal(self, plan: HealPlan, auto_triggered: bool = False) -> None:
        """Execute an Auto-Heal plan from either a Logs 'Fix Issue' button or background health monitoring."""
        win = self._win
        if plan.action_id == "unlock_vault_pin":
            win.open_settings(SettingsDialog.TAB_KEYS)
            return
        if plan.action_id == "configure_vault_key":
            tool = next((t for t in win.tools if t.id == plan.tool_id), None)
            if tool is not None and supports_oauth(tool.id) and tool.has_gear:
                win.open_gear(tool)
            else:
                win.open_settings(SettingsDialog.TAB_KEYS, focus_key=plan.vault_key_name)
            return
        if plan.action_id == "refresh_plugin_updates":
            win.run_plugin_update_check(manual=True)
            return

        if win._heal_busy:
            return
        win._heal_busy = True
        if not auto_triggered:
            win.set_status(tr(win.lang, "msg_heal_running", label=plan.label))

        tools_snap = copy.deepcopy(win.tools)
        skills_snap = set(win.active_skills)
        proj_snap = dict(win.projects_map)
        lang_snap = win.lang
        rt_active = bool(win.runtime_started and win._runtime_state == "running")

        def worker() -> None:
            ok, summary, raw = False, "", ""
            try:
                with win._sync_lock:
                    ok, summary, raw = execute_background_heal_plan(
                        plan,
                        tools_snap,
                        skills_snap,
                        proj_snap,
                        win.vault,
                        lang=lang_snap,
                        runtime_active=rt_active,
                    )
            finally:
                safe_emit(win.bridge.auto_heal_done, ok, plan.tool_name or tr(lang_snap, "log_src_heal"), summary, raw)

        threading.Thread(target=worker, daemon=True).start()

    def on_auto_heal_done(self, ok: bool, tool_name: str, summary: str, raw_detail: str) -> None:
        win = self._win
        win._heal_busy = False
        msg_key = "msg_heal_ok" if ok else "msg_heal_fail"
        status_msg = tr(win.lang, msg_key, tool=tool_name, msg=summary)
        win.logs.add(
            "INFO" if ok else "WARN",
            tool_name or tr(win.lang, "log_src_heal"),
            tr(win.lang, "log_auto_heal", note=f" ({summary})") if ok else status_msg,
            raw_detail or summary,
        )
        win.set_status(status_msg)
        win._refresh_table()
        win._refresh_plugins_tab()
        win._refresh_logs_tab()
        QTimer.singleShot(1200, win, self.run_health_scan)

    def auto_heal_tool_async(self, tool: ToolSpec) -> None:
        win = self._win
        tool_snap = copy.deepcopy(tool)
        proj_snap = dict(win.projects_map)
        sk_cnt = len(win.active_skills)
        lang_snap = win.lang
        epoch_snap = win._runtime_epoch
        missing_keys = win._missing_required_vault_keys()
        locked_keys = win._locked_vault_keys()

        def worker() -> None:
            with win._sync_lock:
                if win._runtime_epoch != epoch_snap:
                    return
                rt_active = bool(win.runtime_started and win._runtime_state == "running")
                if not rt_active:
                    return
                note = enforce_tool_runtime_state(
                    tool_snap, proj_snap, allow_stop=False, allow_start=True, lang=lang_snap
                )
            if note:
                win.logs.add("INFO", tool_snap.name, tr(lang_snap, "log_auto_heal", note=note))
                time.sleep(1.5)
                if win._runtime_epoch != epoch_snap:
                    return
                live_map = scan_live_process_locations(lang=lang_snap)
                ok, h_state, ping_str, ms, detail, loc_detail = probe_tool_health(
                    tool_snap,
                    sk_cnt,
                    proj_snap,
                    live_map,
                    lang=lang_snap,
                    missing_required_keys=missing_keys,
                    runtime_active=True,
                    locked_vault_keys=locked_keys,
                )
                if win._runtime_epoch == epoch_snap:
                    safe_emit(
                        win.bridge.health_done,
                        [(tool_snap.id, ok, h_state, ping_str, ms, detail, loc_detail)],
                        live_map,
                        True,
                        epoch_snap,
                    )

        threading.Thread(target=worker, daemon=True).start()

    def handle_kill_zombie_port(self, port: int, parent_widget: QWidget | None = None) -> None:
        win = self._win
        owner_pid, owner_name = find_port_owner(port)
        if owner_pid:
            ans = QMessageBox.question(
                parent_widget or win,
                tr(win.lang, "diag_port_confirm_title"),
                tr(win.lang, "diag_port_confirm_msg", port=port, name=owner_name, pid=owner_pid),
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
        win.set_status(tr(win.lang, "msg_port_cleaning", port=port))
        lang_snap = win.lang
        bm_t = next((t for t in win.tools if t.id == "blender_mcp"), None)
        b_port_snap = int(bm_t.port or 9876) if bm_t else 9876

        def worker() -> None:
            ok, msg = False, ""
            try:
                ok, msg = kill_zombie_port_process(port, lang=lang_snap, blender_port=b_port_snap)
            except Exception as exc:
                msg = tr(lang_snap, "log_port_err", port=port, err=exc)
            finally:
                safe_emit(win.bridge.port_kill_done, port, ok, msg)

        threading.Thread(target=worker, daemon=True).start()

    def on_port_kill_done(self, port: int, _ok: bool, msg: str) -> None:
        win = self._win
        win.logs.add("INFO", f"Port :{port}", msg, msg, port)
        win._refresh_logs_tab()
        win.set_status(msg)
        QTimer.singleShot(500, win, self.run_health_scan)

    # --- DUPLICATE REGISTRATION & 2X TOKEN BLOAT DETECTOR ---
    def run_duplicate_scan_async(
        self,
        manual: bool = False,
        home_dir: pathlib.Path | None = None,
    ) -> None:
        """Run a read-only background duplicate/bloat scan across installed AI editors."""
        win = self._win
        if getattr(win, "_shutdown_done", False) or getattr(win, "_is_closing", False):
            return
        if not win.sync_live_environment and not manual and home_dir is None:
            return
        if getattr(win, "_dup_scan_busy", False):
            return
        win._dup_scan_busy = True
        tools_snap = copy.deepcopy(win.tools)
        data_dir_snap = win.data_dir
        lang_snap = win.lang

        def worker() -> None:
            report: DuplicateScanReport | None = None
            try:
                report = scan_duplicate_configs_and_bloat(
                    tools_snap,
                    home_dir=home_dir,
                    data_dir=data_dir_snap,
                    lang=lang_snap,
                )
            except Exception:
                report = DuplicateScanReport(lang=lang_snap)
            finally:
                win._dup_scan_busy = False
                safe_emit(win.bridge.dup_scan_done, report)

        threading.Thread(target=worker, daemon=True).start()

    def on_duplicate_scan_done(self, report: DuplicateScanReport | None) -> None:
        win = self._win
        if getattr(win, "_shutdown_done", False) or getattr(win, "_is_closing", False):
            return
        win._latest_dup_report = report
        self.refresh_duplicate_banner()

    def refresh_duplicate_banner(self) -> None:
        win = self._win
        if not hasattr(win, "dup_conflict_banner"):
            return
        report: DuplicateScanReport | None = getattr(win, "_latest_dup_report", None)
        if report is None or not report.has_issues:
            win.dup_conflict_banner.hide()
            return
        win.dup_conflict_lbl.setText(
            tr(
                win.lang,
                "banner_dup_conflict",
                n=len(report.issues),
                tok=fmt_tokens(report.total_wasted_tokens_est),
            )
        )
        win.btn_dup_review.setText(tr(win.lang, "banner_dup_btn_review"))
        win.dup_conflict_banner.show()
