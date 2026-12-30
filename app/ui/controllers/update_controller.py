"""Plugin updates, library install/uninstall, remote catalog refresh, and app self-update controller."""
from __future__ import annotations

import copy
import threading
import time
from typing import TYPE_CHECKING

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QFileDialog, QMessageBox

from ...catalog import ToolSpec
from ...environment import WINGET_IDS, install_uv_windows, install_winget_package, open_official_download
from ...i18n import tr
from ...library_catalog import build_library_catalog, refresh_remote_catalog
from ...plugins import (
    PluginCheckResult,
    can_uninstall_tool_from_disk,
    check_all_tools_updates_parallel,
    detect_manual_tool_installed,
    install_library_tool,
    install_task_context,
    is_manual_local_tool,
    sync_pinned_version_on_tool,
    uninstall_library_tool,
    update_single_tool,
)
from ...processes import resolve_disk_location
from ...updater import (
    UpdateCheckResult,
    apply_self_update,
    check_for_app_updates,
    get_current_app_version,
    parse_semver,
    resolve_effective_app_repo,
)
from ..dialogs import AppUpdateDialog
from ..workers import safe_emit

if TYPE_CHECKING:
    from ..main_window import MainWindow


class UpdateController:
    """Owns plugin version checks, batch upgrades, library install/uninstall, remote catalog, and app self-update."""

    def __init__(self, win: "MainWindow") -> None:
        self._win = win
        self._install_cancel_event: threading.Event | None = None

    def cancel_active_install(self) -> None:
        """Cancel the currently running plugin install or update immediately."""
        win = self._win
        ev = self._install_cancel_event
        if ev is not None:
            ev.set()
            if hasattr(win, "btn_stop_install"):
                win.btn_stop_install.setEnabled(False)
            msg = tr(win.lang, "msg_stopping_install")
            win.update_prog.setFormat(msg)
            win.set_status(msg)

    def on_lib_install_subprogress(self, pct: int, label: str) -> None:
        win = self._win
        if not win.updating_busy:
            return
        clamped = max(0, min(100, int(pct)))
        if win.update_prog.maximum() != 100:
            win.update_prog.setMaximum(100)
        win.update_prog.setValue(clamped)
        if label:
            win.update_prog.setFormat(f"{label} (%{clamped})" if win.lang == "tr" else f"{label} ({clamped}%)")
            win.set_status(f"{label} (%{clamped})" if win.lang == "tr" else f"{label} ({clamped}%)")

    # --- PLUGIN VERSION CHECK & BATCH UPDATES ---
    def run_plugin_update_check(self, manual: bool = False) -> None:
        win = self._win
        if win.checking_plugins_busy or win.updating_busy:
            return

        ws_tools = [t for t in win.tools if getattr(t, "in_workspace", True)]
        if not ws_tools:
            win._refresh_plugins_tab(lazy=True)
            return

        if not manual:
            last_ts = float(win.meta.get("last_plugin_check_ts", 0.0) or 0.0)
            cached = win.meta.get("plugin_update_cache")
            if isinstance(cached, dict) and cached and (time.time() - last_ts) < 1800:
                for t in ws_tools:
                    entry = cached.get(t.id)
                    if isinstance(entry, dict):
                        lat = str(entry.get("latest_version", "") or "").strip()
                        if lat:
                            t.latest_version = lat
                            t.has_update = parse_semver(lat) > parse_semver(t.version)
                        notes = str(entry.get("release_notes_url", "") or "").strip()
                        if notes:
                            t.release_notes_url = notes
                win._update_tab_titles()
                win._refresh_table()
                win._refresh_plugins_tab(lazy=True)
                return

        win.checking_plugins_busy = True
        win.btn_plugins_check.setEnabled(False)
        win.plugins_banner_lbl.setText(tr(win.lang, "plug_banner_checking"))
        win.plugins_banner_lbl.setStyleSheet("color: #94a3b8; font-weight: 600;")
        if manual:
            win.set_status(tr(win.lang, "msg_plug_checking"))

        snap = copy.deepcopy(ws_tools)
        tok = win.vault.get_secret("GITHUB_TOKEN")
        lang_snap = win.lang

        def worker() -> None:
            results, chk_errs = check_all_tools_updates_parallel(snap, tok)
            for t_name, err_det in chk_errs:
                win.logs.add(
                    "WARN",
                    t_name,
                    tr(lang_snap, "log_upd_chk_err", err=err_det.splitlines()[0]),
                    err_det,
                )
            safe_emit(win.bridge.plugin_check_done, results, manual)

        threading.Thread(target=worker, daemon=True).start()

    def on_plugin_check_done(self, results: list[PluginCheckResult] | None, manual: bool) -> None:
        win = self._win
        win.checking_plugins_busy = False
        win.btn_plugins_check.setEnabled(True)
        win.btn_jump_err_logs.hide()

        if results:
            by_id = {t.id: t for t in win.tools}
            pin_changed_tools: list[ToolSpec] = []
            for item in results:
                t = by_id.get(item.tool_id)
                if t is None:
                    continue
                if item.local_version:
                    t.version = item.local_version
                    prev_args = list(t.mcp_args)
                    sync_pinned_version_on_tool(t, item.local_version)
                    if t.mcp_args != prev_args and getattr(t, "in_workspace", True) and t.enabled:
                        pin_changed_tools.append(t)
                t.latest_version = item.latest_version
                t.has_update = item.has_update
                t.release_notes_url = item.release_notes_url
            win.meta["last_plugin_check_ts"] = time.time()
            win.meta["plugin_update_cache"] = {
                t.id: {
                    "latest_version": t.latest_version,
                    "release_notes_url": t.release_notes_url,
                }
                for t in win.tools
                if getattr(t, "in_workspace", True)
            }
            win._save_state()
            if pin_changed_tools and getattr(win, "sync_live_environment", True):
                win.runtime_ctrl.sync_live_environment_async(target_tools=pin_changed_tools, restart_running=False)

        upd_count = sum(1 for t in win.tools if getattr(t, "in_workspace", True) and t.has_update)
        win._refresh_logs_tab()

        if upd_count == 0:
            if manual:
                win.set_status(tr(win.lang, "msg_plug_all_ok"))
        else:
            win.set_status(tr(win.lang, "msg_plug_updates_found", n=upd_count))
            if manual:
                win.tabs.setCurrentIndex(1)

        win._update_tab_titles()
        win._refresh_table()
        win._refresh_plugins_tab(lazy=True)

    def handle_start_available_updates(self) -> None:
        win = self._win
        targets = [t for t in win.tools if getattr(t, "in_workspace", True) and t.has_update]
        if not targets:
            win.set_status(tr(win.lang, "msg_plug_all_ok"))
            return
        self.run_batch_update(targets, install_if_missing=True)

    def run_batch_update(self, target_tools: list[ToolSpec], install_if_missing: bool = False) -> None:
        win = self._win
        uninstalling_ids = getattr(win, "_uninstalling_tool_ids", set())
        target_tools = [t for t in target_tools if t.id not in uninstalling_ids]
        if win.updating_busy or not target_tools:
            return
        win.updating_busy = True
        win._updating_tool_ids = {t.id for t in target_tools}
        win._updated_tool_ids = set()
        win.btn_plugins_check.setEnabled(False)
        win.btn_plugins_update_all.setEnabled(False)
        win._refresh_plugins_tab(lazy=True)

        total = len(target_tools)
        cancel_ev = threading.Event()
        self._install_cancel_event = cancel_ev
        win.update_prog.setMaximum(100)
        win.update_prog.setValue(0)
        win.update_prog.setFormat(tr(win.lang, "plug_prog_init", tot=total))
        if hasattr(win, "btn_stop_install"):
            win.btn_stop_install.setEnabled(True)
        if hasattr(win, "update_prog_row"):
            win.update_prog_row.show()
        else:
            win.update_prog.show()
        win.set_status(tr(win.lang, "msg_plug_updating", n=total))

        wanted_skills = set(win.active_skills)
        items = copy.deepcopy(target_tools)
        lang_snap = win.lang

        def worker() -> None:
            ok_cnt = 0
            fail_cnt = 0
            details: list[str] = []
            for idx, tool_snap in enumerate(items, start=1):
                if cancel_ev.is_set():
                    break
                safe_emit(win.bridge.update_progress, idx, total, tool_snap.name)
                prev_v = tool_snap.version.strip().lstrip("vV")
                base_pct = int(((idx - 1) / max(1, total)) * 100)
                span_pct = max(1, int(100 / max(1, total)))

                def _sub_cb(sub_p: int, _det: str, bp: int = base_pct, sp: int = span_pct, nm: str = tool_snap.name) -> None:
                    overall = min(99, bp + int(sp * max(0, min(100, sub_p)) / 100))
                    safe_emit(win.bridge.lib_install_subprogress, overall, f"{idx}/{total} {nm}")

                with install_task_context(cancel_ev, _sub_cb):
                    ok, new_ver, msg, raw_log = update_single_tool(
                        tool_snap, wanted_skills, install_if_missing=install_if_missing, lang=lang_snap
                    )
                if cancel_ev.is_set():
                    msg = tr(lang_snap, "msg_install_cancelled")
                    ok = False
                target_v = (tool_snap.latest_version or new_ver or tool_snap.version).strip().lstrip("vV")
                safe_emit(win.bridge.update_item_done, tool_snap.id, ok, prev_v, target_v, msg, raw_log)
                if ok:
                    ok_cnt += 1
                    ver_note = f"v{prev_v} -> v{target_v}" if prev_v != target_v else f"v{target_v}"
                    details.append(f"OK {tool_snap.name} ({ver_note}): {msg}")
                else:
                    fail_cnt += 1
                    details.append(f"ERR {tool_snap.name}: {msg}")
            safe_emit(win.bridge.update_all_done, ok_cnt, fail_cnt, "\n".join(details))

        threading.Thread(target=worker, daemon=True).start()

    def on_update_item_done(
        self, tool_id: str, ok: bool, prev_v: str, target_v: str, msg: str, raw_log: str
    ) -> None:
        win = self._win
        tool_obj = next((t for t in win.tools if t.id == tool_id), None)
        t_name = tool_obj.name if tool_obj else tool_id
        if ok:
            if tool_obj is not None:
                tool_obj.version = f"v{target_v}"
                tool_obj.latest_version = f"v{target_v}"
                tool_obj.has_update = False
                sync_pinned_version_on_tool(tool_obj, target_v)
                if hasattr(win, "_updated_tool_ids"):
                    win._updated_tool_ids.add(tool_obj.id)
            ver_note = f"v{prev_v} -> v{target_v}" if prev_v != target_v else f"v{target_v}"
            win.logs.add("INFO", t_name, tr(win.lang, "log_plug_updated", ver=ver_note), raw_log)
        else:
            win.logs.add("ERR", t_name, tr(win.lang, "log_plug_upd_fail", msg=msg), raw_log)

    def on_update_progress(self, idx: int, total: int, tool_name: str) -> None:
        win = self._win
        pct = int(((idx - 1) / max(1, total)) * 100)
        win.update_prog.setValue(pct)
        step = tr(win.lang, "plug_prog_step", idx=idx, tot=total, name=tool_name)
        win.update_prog.setFormat(f"{step} (%{pct})" if win.lang == "tr" else f"{step} ({pct}%)")
        win.set_status(step)

    def on_update_all_done(self, ok_cnt: int, fail_cnt: int, _summary_text: str) -> None:
        win = self._win
        was_cancelled = bool(self._install_cancel_event and self._install_cancel_event.is_set())
        self._install_cancel_event = None
        win.updating_busy = False
        if hasattr(win, "_updating_tool_ids"):
            win._updating_tool_ids.clear()
        win.btn_plugins_check.setEnabled(True)
        win.update_prog.setValue(win.update_prog.maximum())
        done_fmt = (
            tr(win.lang, "msg_install_cancelled")
            if was_cancelled
            else tr(win.lang, "plug_prog_done", ok=ok_cnt, fail=fail_cnt)
        )
        win.update_prog.setFormat(done_fmt)
        hide_target = win.update_prog_row if hasattr(win, "update_prog_row") else win.update_prog
        QTimer.singleShot(3500, win, hide_target.hide)

        self.on_plugin_check_done(None, manual=False)
        if fail_cnt > 0:
            win.plugins_banner_lbl.setText(tr(win.lang, "plug_banner_err", fail=fail_cnt, ok=ok_cnt))
            win.plugins_banner_lbl.setStyleSheet("color: #ef4444; font-weight: 600;")
            win.btn_jump_err_logs.show()
            win.set_status(tr(win.lang, "msg_plug_update_err", fail=fail_cnt))
        else:
            win.set_status(tr(win.lang, "msg_plug_update_ok", n=ok_cnt))
        win._save_state()
        win._refresh_logs_tab()
        updated_ids = set(getattr(win, "_updated_tool_ids", set()))
        if hasattr(win, "_updated_tool_ids"):
            win._updated_tool_ids.clear()
        if updated_ids and getattr(win, "sync_live_environment", True):
            updated_objs = [t for t in win.tools if t.id in updated_ids]
            need_restart = any(t.id in ("serena", "unity_mcp") and t.enabled for t in updated_objs)
            win.runtime_ctrl.sync_live_environment_async(target_tools=updated_objs, restart_running=need_restart)

    # --- LIBRARY INSTALL / UNINSTALL / WORKSPACE ORCHESTRATION ---
    def install_and_add_tool(self, tool: ToolSpec) -> None:
        """Download & install an uninstalled library/workspace plugin onto the PC, then add/sync it."""
        win = self._win
        in_ws = bool(getattr(tool, "in_workspace", True))
        is_inst = bool(getattr(tool, "installed", False))
        if in_ws and is_inst:
            return
        if is_inst:
            self.add_tool_to_workspace(tool)
            return
        want_enable = bool(in_ws and tool.enabled)
        if tool.id == "trellis":
            if not win.sync_live_environment or not win.isVisible():
                self.run_library_install([tool], enable_after=want_enable)
                return
            win.open_trellis_installer(tool)
            return
        if is_manual_local_tool(tool):
            found, _found_path = detect_manual_tool_installed(tool, win.projects_map)
            if found:
                tool.installed = True
                if not in_ws:
                    self.add_tool_to_workspace(tool)
                else:
                    win._save_state()
                    win._refresh_table()
                    win._refresh_plugins_tab(lazy=True)
                return
            if not win.sync_live_environment or not win.isVisible():
                self.run_library_install([tool], enable_after=want_enable)
                return
            title_key = "manual_unity_pipe_title"
            body_key = "manual_unity_pipe_body"
            box = QMessageBox(win)
            box.setIcon(QMessageBox.Icon.Information)
            box.setWindowTitle(tr(win.lang, title_key))
            box.setText(tr(win.lang, body_key))
            btn_pick = box.addButton(tr(win.lang, "manual_btn_pick_folder"), QMessageBox.ButtonRole.AcceptRole)
            btn_guide = box.addButton(tr(win.lang, "manual_btn_open_guide"), QMessageBox.ButtonRole.ActionRole)
            box.addButton(tr(win.lang, "btn_cancel"), QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(btn_pick)
            box.exec()
            clicked = box.clickedButton()
            if clicked == btn_guide:
                open_official_download(tool.repo_url)
                return
            if clicked != btn_pick:
                return
            folder = QFileDialog.getExistingDirectory(win, tr(win.lang, "manual_pick_unity_title"), tool.param_value or "")
            if not folder:
                return
            prev_val = tool.param_value
            tool.param_value = folder
            ok_dir, _p = detect_manual_tool_installed(tool, win.projects_map)
            if not ok_dir:
                tool.param_value = prev_val
                QMessageBox.warning(win, tr(win.lang, title_key), tr(win.lang, "manual_folder_invalid_unity", path=folder))
                return
            tool.installed = True
            if not in_ws:
                self.add_tool_to_workspace(tool)
            else:
                win._save_state()
                win._refresh_table()
                win._refresh_plugins_tab(lazy=True)
            return
        self.run_library_install([tool], enable_after=want_enable)

    def add_tool_to_workspace(self, tool: ToolSpec) -> None:
        """Add an installed tool to the active Tools workspace."""
        win = self._win
        if getattr(tool, "in_workspace", True):
            return
        was_installed = bool(getattr(tool, "installed", False))
        tool.installed = True
        tool.in_workspace = True
        tool.enabled = False
        if win.installed_clients and (
            not was_installed or not any(tool.clients.get(c, False) for c in win.installed_clients)
        ):
            tool.clients = win._default_active_clients_map()
        tool.health_state = "off"
        tool.last_ping = tr(win.lang, "st_disabled")
        tool.live_location_detail = resolve_disk_location(tool, win.projects_map, win._latest_live_map, lang=win.lang)
        win._save_state()
        win._rebuild_kind_filter_combo()
        win._rebuild_tag_filter_combo()
        win._rebuild_plugin_filter_combos()
        win._update_tab_titles()
        win.host_ctrl.update_setup_button_label()
        win._apply_runtime_button_visuals()
        win._rebuild_tray_menu()
        win._refresh_table()
        win._refresh_plugins_tab(lazy=True)
        if win._tool_needs_vault_key(tool):
            msg = tr(win.lang, "msg_ws_added_key", name=tool.name, key=tool.vault_key_name)
        else:
            msg = tr(win.lang, "msg_ws_added", name=tool.name)
        win.logs.add("INFO", tool.name, msg)
        win.set_status(msg)
        win._refresh_logs_tab()

    def remove_tool_from_workspace(self, tool: ToolSpec) -> None:
        """Remove a tool from the active Tools workspace (remains installed on disk & available in Plugins)."""
        win = self._win
        if not getattr(tool, "in_workspace", True):
            return
        was_enabled = bool(tool.enabled)
        tool.enabled = False
        tool.in_workspace = False
        tool.health_state = "off"
        tool.last_ping = tr(win.lang, "st_disabled")
        if win._runtime_state == "running" and not any(t.enabled for t in win.workspace_tools()):
            win.runtime_ctrl.set_runtime_ui_state("stopped")
        win._save_state()
        win._rebuild_kind_filter_combo()
        win._rebuild_tag_filter_combo()
        win._rebuild_plugin_filter_combos()
        win._update_tab_titles()
        win.host_ctrl.update_setup_button_label()
        win._apply_runtime_button_visuals()
        win._rebuild_tray_menu()
        win._refresh_table()
        win._refresh_plugins_tab(lazy=True)
        win._update_vram_visibility()
        msg = tr(win.lang, "msg_ws_removed", name=tool.name)
        win.logs.add("INFO", tool.name, msg)
        if was_enabled:
            win._set_config_status(msg)
            win.runtime_ctrl.sync_live_environment_async(target_tools=[tool])
        else:
            win.set_status(msg)
        win._refresh_logs_tab()

    def prompt_remove_or_uninstall_tool(self, tool: ToolSpec) -> None:
        """Offer 'Hide from Tools Only' vs 'Uninstall from PC' when removing a workspace tool."""
        win = self._win
        if not getattr(tool, "in_workspace", True):
            return
        if not win.sync_live_environment or not can_uninstall_tool_from_disk(tool) or not win.isVisible():
            self.remove_tool_from_workspace(tool)
            return

        box = QMessageBox(win)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(tr(win.lang, "rem_choice_title"))
        box.setText(f"<b>{tr(win.lang, 'rem_choice_hdr', name=tool.name)}</b>")
        box.setInformativeText(tr(win.lang, "rem_choice_body"))
        btn_hide = box.addButton(tr(win.lang, "rem_btn_hide_only"), QMessageBox.ButtonRole.AcceptRole)
        btn_uninst = box.addButton(tr(win.lang, "rem_btn_uninstall_pc"), QMessageBox.ButtonRole.DestructiveRole)
        btn_cancel = box.addButton(tr(win.lang, "btn_cancel"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(btn_hide)
        box.exec()

        clicked = box.clickedButton()
        if clicked == btn_cancel or clicked is None:
            return
        if clicked == btn_hide:
            self.remove_tool_from_workspace(tool)
            return
        if clicked == btn_uninst:
            self.run_library_uninstall(tool)

    def prompt_uninstall_library_tool(self, tool: ToolSpec) -> None:
        """Uninstall a hidden/library-installed tool directly from PC without re-adding it to Tools."""
        win = self._win
        if not can_uninstall_tool_from_disk(tool):
            return
        if not win.sync_live_environment or not win.isVisible():
            self.run_library_uninstall(tool)
            return
        box = QMessageBox(win)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(tr(win.lang, "rem_choice_title"))
        box.setText(f"<b>{tr(win.lang, 'rem_choice_hdr', name=tool.name)}</b>")
        box.setInformativeText(tr(win.lang, "rem_confirm_uninstall_body", name=tool.name))
        btn_uninst = box.addButton(tr(win.lang, "rem_btn_uninstall_pc"), QMessageBox.ButtonRole.DestructiveRole)
        btn_cancel = box.addButton(tr(win.lang, "btn_cancel"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(btn_cancel)
        box.exec()
        if box.clickedButton() == btn_uninst:
            self.run_library_uninstall(tool)

    def run_library_uninstall(self, tool: ToolSpec) -> None:
        win = self._win
        if tool.id in win._uninstalling_tool_ids or tool.id in getattr(win, "_updating_tool_ids", set()):
            return
        was_enabled = bool(tool.enabled)
        tool.enabled = False
        win._uninstalling_tool_ids.add(tool.id)
        win.set_status(tr(win.lang, "msg_tool_uninstalling", name=tool.name))
        win._refresh_plugins_tab(lazy=True)
        if was_enabled:
            win.runtime_ctrl.sync_live_environment_async(target_tools=[tool])

        snap = copy.deepcopy(tool)
        lang_snap = win.lang
        proj_snap = dict(win.projects_map)

        def worker() -> None:
            ok, msg, raw_log = uninstall_library_tool(snap, lang=lang_snap, projects_map=proj_snap)
            safe_emit(win.bridge.lib_uninstall_done, snap.id, ok, msg, raw_log)

        threading.Thread(target=worker, daemon=True).start()

    def finalize_tool_uninstalled_state(self, tool_obj: ToolSpec) -> None:
        win = self._win
        tool_obj.enabled = False
        tool_obj.in_workspace = False
        tool_obj.installed = False
        tool_obj.has_update = False
        tool_obj.latest_version = ""
        tool_obj.health_state = "off"
        tool_obj.last_ping = tr(win.lang, "st_disabled")
        if win._runtime_state == "running" and not any(t.enabled for t in win.workspace_tools()):
            win.runtime_ctrl.set_runtime_ui_state("stopped")
        win._save_state()
        win._rebuild_kind_filter_combo()
        win._rebuild_tag_filter_combo()
        win._rebuild_plugin_filter_combos()
        win._update_tab_titles()
        win.host_ctrl.update_setup_button_label()
        win._apply_runtime_button_visuals()
        win._rebuild_tray_menu()
        win._refresh_table()
        win._refresh_plugins_tab(lazy=True)
        win._update_vram_visibility()

    def on_lib_uninstall_done(self, tool_id: str, ok: bool, msg: str, raw_log: str) -> None:
        win = self._win
        win._uninstalling_tool_ids.discard(tool_id)
        tool_obj = next((t for t in win.tools if t.id == tool_id), None)
        t_name = tool_obj.name if tool_obj else tool_id
        if ok and tool_obj is not None:
            self.finalize_tool_uninstalled_state(tool_obj)
            st_msg = tr(win.lang, "msg_tool_uninstalled", name=t_name)
            win.logs.add("INFO", t_name, st_msg, raw_log or msg)
            win.set_status(st_msg)
        else:
            err_msg = tr(win.lang, "msg_tool_uninstall_err", name=t_name, msg=msg)
            win.logs.add("ERR", t_name, err_msg, raw_log or msg)
            win.set_status(err_msg)
            win._refresh_plugins_tab(lazy=True)
            if win.isVisible() and tool_obj is not None:
                box = QMessageBox(win)
                box.setIcon(QMessageBox.Icon.Warning)
                box.setWindowTitle(tr(win.lang, "rem_uninstall_fail_title"))
                box.setText(tr(win.lang, "rem_uninstall_fail_body", name=t_name, msg=msg))
                btn_force = box.addButton(tr(win.lang, "rem_btn_force_clean"), QMessageBox.ButtonRole.DestructiveRole)
                box.addButton(tr(win.lang, "btn_close"), QMessageBox.ButtonRole.RejectRole)
                box.exec()
                if box.clickedButton() == btn_force:
                    self.finalize_tool_uninstalled_state(tool_obj)
                    st_msg = tr(win.lang, "msg_tool_uninstalled", name=t_name)
                    win.logs.add("WARN", t_name, st_msg, f"Force-cleared after uninstall error: {msg}")
                    win.set_status(st_msg)
        win._refresh_logs_tab()

    def run_library_install(
        self,
        target_tools: list[ToolSpec],
        enable_after: bool = False,
        *,
        enable_after_ids: set[str] | None = None,
    ) -> None:
        """Download & install library tools on demand (never runs subprocesses when sync_live_environment=False)."""
        win = self._win
        if not target_tools:
            return
        en_ids = set(enable_after_ids or set())
        if not win.sync_live_environment:
            for t in target_tools:
                t.installed = True
                self.add_tool_to_workspace(t)
                if enable_after or t.id in en_ids:
                    t.enabled = True
                    if not any(t.clients.values()):
                        t.clients["AGY"] = True
            win._save_state()
            win._refresh_table()
            win._refresh_plugins_tab(lazy=True)
            return

        if win.updating_busy:
            return
        win.updating_busy = True
        win._updated_tool_ids = set()
        win.btn_plugins_check.setEnabled(False)
        win.btn_plugins_update_all.setEnabled(False)
        win.btn_jump_err_logs.hide()
        for t in target_tools:
            win._installing_tool_ids.add(t.id)

        total = len(target_tools)
        cancel_ev = threading.Event()
        self._install_cancel_event = cancel_ev
        win.update_prog.setMaximum(100)
        win.update_prog.setValue(0)
        win.update_prog.setFormat(tr(win.lang, "plug_prog_dl_init", tot=total))
        if hasattr(win, "btn_stop_install"):
            win.btn_stop_install.setEnabled(True)
        if hasattr(win, "update_prog_row"):
            win.update_prog_row.show()
        else:
            win.update_prog.show()
        win.set_status(tr(win.lang, "msg_lib_installing", n=total))
        win._refresh_plugins_tab(lazy=True)

        wanted_skills = set(win.active_skills)
        items = copy.deepcopy(target_tools)
        lang_snap = win.lang

        def worker() -> None:
            ok_cnt = 0
            fail_cnt = 0
            for idx, tool_snap in enumerate(items, start=1):
                if cancel_ev.is_set():
                    break
                safe_emit(win.bridge.lib_install_progress, idx, total, tool_snap.name)
                base_pct = int(((idx - 1) / max(1, total)) * 100)
                span_pct = max(1, int(100 / max(1, total)))

                def _sub_cb(sub_p: int, _det: str, bp: int = base_pct, sp: int = span_pct, nm: str = tool_snap.name) -> None:
                    overall = min(99, bp + int(sp * max(0, min(100, sub_p)) / 100))
                    safe_emit(win.bridge.lib_install_subprogress, overall, f"{idx}/{total} {nm}")

                with install_task_context(cancel_ev, _sub_cb):
                    ok, new_ver, msg, raw_log = install_library_tool(
                        tool_snap, wanted_skills, lang=lang_snap
                    )
                if cancel_ev.is_set():
                    msg = tr(lang_snap, "msg_install_cancelled")
                    ok = False
                item_enable = bool(enable_after or (tool_snap.id in en_ids))
                safe_emit(
                    win.bridge.lib_install_item_done,
                    tool_snap.id,
                    ok,
                    new_ver,
                    msg,
                    raw_log,
                    item_enable,
                )
                if ok:
                    ok_cnt += 1
                else:
                    fail_cnt += 1
            safe_emit(win.bridge.lib_install_all_done, ok_cnt, fail_cnt)

        threading.Thread(target=worker, daemon=True).start()

    def on_lib_install_progress(self, idx: int, total: int, tool_name: str) -> None:
        win = self._win
        pct = int(((idx - 1) / max(1, total)) * 100)
        win.update_prog.setValue(pct)
        step = tr(win.lang, "plug_prog_dl_step", idx=idx, tot=total, name=tool_name)
        win.update_prog.setFormat(f"{step} (%{pct})" if win.lang == "tr" else f"{step} ({pct}%)")
        win.set_status(step)

    def on_lib_install_item_done(
        self,
        tool_id: str,
        ok: bool,
        new_ver: str,
        msg: str,
        raw_log: str,
        enable_after: bool,
    ) -> None:
        win = self._win
        win._installing_tool_ids.discard(tool_id)
        tool_obj = next((t for t in win.tools if t.id == tool_id), None)
        t_name = tool_obj.name if tool_obj else tool_id
        if ok and tool_obj is not None:
            if new_ver:
                clean_v = new_ver.strip().lstrip("vV")
                if clean_v:
                    tool_obj.version = f"v{clean_v}"
                    sync_pinned_version_on_tool(tool_obj, clean_v)
            was_in_ws = bool(getattr(tool_obj, "in_workspace", False))
            tool_obj.installed = True
            self.add_tool_to_workspace(tool_obj)
            should_enable = bool(enable_after or (was_in_ws and tool_obj.enabled))
            if should_enable:
                is_rt_running = bool(win.runtime_started and win._runtime_state == "running")
                tool_obj.enabled = True
                if not any(tool_obj.clients.values()):
                    tool_obj.clients["AGY"] = True
                if win._tool_blocked_by_locked_vault(tool_obj):
                    tool_obj.health_state = "warn"
                    tool_obj.last_ping = tr(win.lang, "st_vault_locked")
                elif win._tool_needs_vault_key(tool_obj):
                    tool_obj.health_state = "warn"
                    tool_obj.last_ping = tr(win.lang, "st_missing_key")
                elif not is_rt_running:
                    tool_obj.health_state = "idle"
                    tool_obj.last_ping = tr(win.lang, "st_stopped_standby")
                else:
                    tool_obj.health_state = "ok"
                    tool_obj.last_ping = tr(win.lang, "st_ready")
                win.runtime_ctrl.sync_live_environment_async(target_tools=[tool_obj])
            elif tool_obj.id in ("caveman", "blender_skills") or tool_obj.kind in ("skill_pack", "rule"):
                win.runtime_ctrl.sync_live_environment_async(target_tools=[tool_obj])
            if was_in_ws:
                tool_obj.live_location_detail = resolve_disk_location(
                    tool_obj, win.projects_map, win._latest_live_map, lang=win.lang
                )
                win._save_state()
                win._refresh_table()
                win._refresh_plugins_tab(lazy=True)
            win.logs.add(
                "INFO",
                t_name,
                tr(win.lang, "log_plug_installed", ver=tool_obj.version, msg=msg),
                raw_log,
            )
        else:
            win.logs.add("ERR", t_name, tr(win.lang, "log_plug_inst_fail", msg=msg), raw_log)
            if win.isVisible() and tool_obj is not None:
                low_m = (msg or "").lower()
                miss_rt = ""
                if "uv " in low_m or "uvx" in low_m or "uv paket" in low_m or "uv package" in low_m:
                    miss_rt = "uv"
                elif "node.js" in low_m or "npm bulunamadı" in low_m or "npm not found" in low_m:
                    miss_rt = "node"
                elif "git bulunamadı" in low_m or "git executable not found" in low_m:
                    miss_rt = "git"
                if miss_rt:
                    self.prompt_missing_runtime_for_install(miss_rt, tool_obj)

    def prompt_missing_runtime_for_install(self, rt_id: str, tool_obj: ToolSpec) -> None:
        win = self._win
        rt_names = {"uv": "uv / uvx", "node": "Node.js / npm", "git": "Git"}
        rt_lbl = rt_names.get(rt_id, rt_id)
        box = QMessageBox(win)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(tr(win.lang, "plug_missing_rt_title", rt=rt_lbl))
        box.setText(tr(win.lang, "plug_missing_rt_body", name=tool_obj.name, rt=rt_lbl))
        btn_go = box.addButton(tr(win.lang, "plug_missing_rt_btn_install", rt=rt_lbl), QMessageBox.ButtonRole.AcceptRole)
        btn_wiz = box.addButton(tr(win.lang, "plug_missing_rt_btn_wizard"), QMessageBox.ButtonRole.ActionRole)
        box.addButton(tr(win.lang, "btn_cancel"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(btn_go)
        box.exec()
        clicked = box.clickedButton()
        if clicked == btn_wiz:
            win.open_setup_wizard()
            return
        if clicked != btn_go:
            return
        lang_snap = win.lang
        if rt_id == "uv":
            fn = lambda: install_uv_windows(lang=lang_snap)
        elif rt_id == "node":
            fn = lambda: install_winget_package(WINGET_IDS["node"], "Node.js", "https://nodejs.org/en/download", lang=lang_snap)
        else:
            fn = lambda: install_winget_package(WINGET_IDS["git"], "Git", "https://git-scm.com/download/win", lang=lang_snap)
        win.host_ctrl.run_inline_setup_action(
            f"install_{rt_id}_retry",
            tr(win.lang, "setup_installing", name=rt_lbl),
            fn,
            retry_tool_id=tool_obj.id,
        )

    def on_lib_install_all_done(self, ok_cnt: int, fail_cnt: int) -> None:
        win = self._win
        was_cancelled = bool(self._install_cancel_event and self._install_cancel_event.is_set())
        self._install_cancel_event = None
        win.updating_busy = False
        win._installing_tool_ids.clear()
        win.btn_plugins_check.setEnabled(True)
        win.update_prog.setValue(win.update_prog.maximum())
        done_fmt = (
            tr(win.lang, "msg_install_cancelled")
            if was_cancelled
            else tr(win.lang, "plug_prog_dl_done", ok=ok_cnt, fail=fail_cnt)
        )
        win.update_prog.setFormat(done_fmt)
        hide_target = win.update_prog_row if hasattr(win, "update_prog_row") else win.update_prog
        QTimer.singleShot(3500, win, hide_target.hide)

        if was_cancelled:
            win.set_status(tr(win.lang, "msg_install_cancelled"))
        elif fail_cnt > 0:
            win.plugins_banner_lbl.setText(tr(win.lang, "plug_banner_err", fail=fail_cnt, ok=ok_cnt))
            win.plugins_banner_lbl.setStyleSheet("color: #ef4444; font-weight: 600;")
            win.btn_jump_err_logs.show()
            win.set_status(tr(win.lang, "msg_lib_install_err", fail=fail_cnt))
        elif ok_cnt > 1:
            win.set_status(tr(win.lang, "msg_lib_install_ok", n=ok_cnt))

        win._save_state()
        win._rebuild_kind_filter_combo()
        win._rebuild_tag_filter_combo()
        win._rebuild_plugin_filter_combos()
        win._update_tab_titles()
        win._apply_runtime_button_visuals()
        win._rebuild_tray_menu()
        win._refresh_table()
        win._refresh_plugins_tab(lazy=True)
        win._refresh_logs_tab()
        win.host_ctrl.refresh_host_dep_banner()
        win._update_vram_visibility()
        win.run_health_scan()

    # --- REMOTE CATALOG REFRESH ---
    def handle_refresh_remote_catalog(self) -> None:
        win = self._win
        if getattr(win, "_remote_catalog_busy", False):
            return
        win._remote_catalog_busy = True
        data_dir_snap = win.data_dir
        lang_snap = win.lang

        def worker() -> None:
            ok, updated, msg = False, False, ""
            try:
                ok, updated, msg = refresh_remote_catalog(data_dir_snap, lang=lang_snap)
            finally:
                safe_emit(win.bridge.remote_catalog_done, ok, updated, msg)

        threading.Thread(target=worker, daemon=True).start()

    def on_remote_catalog_done(self, ok: bool, updated: bool, msg: str) -> None:
        win = self._win
        win._remote_catalog_busy = False
        win.logs.add("INFO" if ok else "WARN", "AIconomy", msg)
        win._refresh_logs_tab()
        win.set_status(msg)
        if updated:
            by_id = {t.id: t for t in win.tools}
            for new_t in build_library_catalog(win.data_dir):
                existing = by_id.get(new_t.id)
                if existing is None:
                    win.tools.append(new_t)
                    win.default_ids.add(new_t.id)
                elif new_t.id in win.default_ids:
                    # Refresh upstream metadata/commands while preserving user's workspace/enabled/client choices
                    existing.name = new_t.name
                    existing.version = new_t.version
                    existing.repo_url = new_t.repo_url
                    existing.schema_tokens = new_t.schema_tokens
                    existing.summary = new_t.summary
                    existing.details = new_t.details
                    existing.when_to_use = new_t.when_to_use
                    existing.install_cmd = new_t.install_cmd
                    existing.mcp_server_key = new_t.mcp_server_key
                    existing.mcp_command = new_t.mcp_command
                    existing.mcp_args = list(new_t.mcp_args)
                    existing.param_label = new_t.param_label
                    existing.param_help = new_t.param_help
                    existing.param_arg_flag = new_t.param_arg_flag
                    existing.param_env_var = new_t.param_env_var
                    existing.vault_key_required = new_t.vault_key_required
                    if new_t.vault_key_name:
                        existing.vault_key_name = new_t.vault_key_name
                    existing.vault_key_desc = new_t.vault_key_desc
                    existing.has_gear = new_t.has_gear
                    if not getattr(existing, "in_workspace", True):
                        existing.auth_mode = new_t.auth_mode
            win._save_state()
            win._rebuild_kind_filter_combo()
            win._rebuild_tag_filter_combo()
            win._rebuild_plugin_filter_combos()
            win._update_tab_titles()
            win._refresh_table()
            win._refresh_plugins_tab(lazy=True)

    # --- APP SELF-UPDATER (OFFICIAL REPO + SHA-256 + ATOMIC EXE SWAP) ---
    def apply_app_update_visual_state(self, res: UpdateCheckResult) -> None:
        win = self._win
        if res.ok and res.has_update:
            win.btn_do_app_upd.setText(tr(win.lang, "ver_btn_update", remote=res.remote_version))
            win.btn_do_app_upd.setObjectName("warnBtn")
            win.app_update_banner_lbl.setText(
                tr(win.lang, "banner_app_update", local=res.local_version, remote=res.remote_version)
            )
            if res.release_notes_url:
                win.app_update_notes_lbl.setText(
                    f"<a style='color:#93c5fd; font-weight:600;' href='{res.release_notes_url}'>{tr(win.lang, 'banner_release_notes')}</a>"
                )
            win.app_update_banner.show()
        elif res.ok:
            win.btn_do_app_upd.setText(tr(win.lang, "ver_btn", ver=res.local_version))
            win.btn_do_app_upd.setObjectName("ghostBtn")
            win.app_update_banner.hide()

        win.style().unpolish(win.btn_do_app_upd)
        win.style().polish(win.btn_do_app_upd)

    def run_startup_app_update_check(self) -> None:
        win = self._win
        repo = resolve_effective_app_repo()
        last_ts = float(win.meta.get("last_app_check_ts", 0.0) or 0.0)
        cached_remote = str(win.meta.get("cached_app_remote_ver", "") or "")
        if cached_remote and (time.time() - last_ts) < 1800:
            if parse_semver(cached_remote) <= parse_semver(get_current_app_version()):
                return
        tok = win.vault.get_secret("GITHUB_TOKEN")
        win._startup_app_check = True
        lang_snap = win.lang

        def worker() -> None:
            res = check_for_app_updates(repo, tok, lang=lang_snap)
            safe_emit(win.bridge.app_check_done, res)

        threading.Thread(target=worker, daemon=True).start()

    def handle_quick_check_app_update(self) -> None:
        win = self._win
        if win.latest_app_check and win.latest_app_check.has_update:
            self.open_app_update_dialog(win.latest_app_check)
            return
        repo = resolve_effective_app_repo()
        win.set_status(tr(win.lang, "msg_app_checking"))
        tok = win.vault.get_secret("GITHUB_TOKEN")
        win._silent_app_check = True
        lang_snap = win.lang

        def worker() -> None:
            res = check_for_app_updates(repo, tok, lang=lang_snap)
            safe_emit(win.bridge.app_check_done, res)

        threading.Thread(target=worker, daemon=True).start()

    def on_bg_app_check_done(self, res: UpdateCheckResult) -> None:
        win = self._win
        win.latest_app_check = res
        if res.ok and res.remote_version:
            win.meta["last_app_check_ts"] = time.time()
            win.meta["cached_app_remote_ver"] = res.remote_version
            win._save_state()
        self.apply_app_update_visual_state(res)

        if win._startup_app_check:
            win._startup_app_check = False
            if res.ok and res.has_update:
                win.set_status(
                    tr(win.lang, "msg_app_update_found", local=res.local_version, remote=res.remote_version)
                )
            return

        if not win._silent_app_check:
            return
        win._silent_app_check = False
        if res.has_update:
            win.set_status(
                tr(win.lang, "msg_app_update_found", local=res.local_version, remote=res.remote_version)
            )
            self.open_app_update_dialog(res)
        elif res.ok:
            win.set_status(tr(win.lang, "msg_app_up_to_date", ver=res.local_version))
        else:
            win.set_status(res.message)

    def open_app_update_dialog(self, initial_res: UpdateCheckResult | None = None) -> None:
        win = self._win
        win._silent_app_check = False
        win._startup_app_check = False
        dlg = AppUpdateDialog(win, initial_res)
        dlg.exec()

    def apply_app_self_update_async(
        self,
        check_res: UpdateCheckResult,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Download SHA-256 verified update and perform atomic EXE swap (or git pull) off the UI thread."""
        win = self._win
        tok = win.vault.get_secret("GITHUB_TOKEN")
        lang_snap = win.lang

        def worker() -> None:
            ok, mode, msg = apply_self_update(
                check_res,
                tok,
                progress_cb=lambda cur, tot: safe_emit(win.bridge.app_dl_progress, cur, tot),
                lang=lang_snap,
                cancel_event=cancel_event,
            )
            safe_emit(win.bridge.app_apply_done, ok, mode, msg)

        threading.Thread(target=worker, daemon=True).start()
