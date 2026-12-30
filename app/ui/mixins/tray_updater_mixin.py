"""System tray, settings backup/restore, and config sync mixin (updater delegated to UpdateController)."""
from __future__ import annotations

import copy
import json
import pathlib
import threading
from typing import Any

from PySide6.QtGui import QAction
from PySide6.QtWidgets import QApplication, QFileDialog, QMenu, QMessageBox, QSystemTrayIcon

from ...catalog import PROFILES, ToolSpec, build_default_catalog, default_projects_map, profile_title
from ...i18n import normalize_language, tr
from ...mcp_config import (
    sync_blender_skills_on_disk,
    sync_caveman_on_disk,
    sync_custom_skill_tools_on_disk,
    sync_mcp_json_clients,
)
from ...plugins import is_manual_local_tool
from ...processes import resolve_disk_location
from ...storage import _atomic_write_text
from ...tokens import is_tool_installed_for_tokens
from ..theme import create_app_icon
from ..workers import safe_emit


class TrayUpdaterMixin:
    """Mixin handling system tray lifecycle, adaptive wake, backup/import, catalog sync, and self-updater."""

    def _build_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = None
            return
        self.tray = QSystemTrayIcon(create_app_icon(), self)
        self.tray.activated.connect(
            lambda reason: self._restore_from_tray()
            if reason == QSystemTrayIcon.ActivationReason.Trigger
            else None
        )
        self._rebuild_tray_menu()
        self.tray.show()

    def _rebuild_tray_menu(self) -> None:
        if not getattr(self, "tray", None):
            return
        self.tray.setToolTip(tr(self.lang, "tray_tooltip"))
        menu = QMenu()

        act_open = QAction(tr(self.lang, "tray_open"), self)
        act_open.triggered.connect(self._restore_from_tray)
        menu.addAction(act_open)

        st = getattr(self, "_runtime_state", "stopped")
        has_enabled_ws = any(t.enabled for t in self.workspace_tools())
        if st in ("probing", "starting"):
            act_rt = QAction(tr(self.lang, "btn_starting_tools"), self)
            act_rt.setEnabled(False)
        elif st == "stopping":
            act_rt = QAction(tr(self.lang, "btn_stopping_tools"), self)
            act_rt.setEnabled(False)
        elif st == "running":
            act_rt = QAction(tr(self.lang, "btn_stop_tools"), self)
            act_rt.triggered.connect(self.stop_all_tools)
        else:
            act_rt = QAction(tr(self.lang, "btn_start_tools"), self)
            act_rt.setEnabled(has_enabled_ws)
            act_rt.triggered.connect(self.start_all_tools)
        menu.addAction(act_rt)
        menu.addSeparator()

        cur_active_prof = str(self.meta.get("active_profile", "") or "")
        prof_menu = menu.addMenu(tr(self.lang, "tray_profiles").replace("&", "&&"))
        for p_key in PROFILES:
            act_p = QAction(profile_title(p_key, self.lang).replace("&", "&&"), self)
            act_p.setCheckable(True)
            act_p.setChecked(cur_active_prof == f"builtin:{p_key}")
            act_p.triggered.connect(lambda _=False, k=p_key: self.apply_builtin_profile(k, ask_confirm=False))
            prof_menu.addAction(act_p)

        presets = self._get_custom_presets()
        if presets:
            prof_menu.addSeparator()
            for p_name in sorted(presets.keys()):
                act_c = QAction(p_name.replace("&", "&&"), self)
                act_c.setCheckable(True)
                act_c.setChecked(cur_active_prof == f"custom:{p_name}")
                act_c.triggered.connect(lambda _=False, nm=p_name: self.apply_custom_preset(nm))
                prof_menu.addAction(act_c)

        menu.addSeparator()
        act_app_upd = QAction(tr(self.lang, "tray_check_app"), self)
        act_app_upd.triggered.connect(
            lambda: (self._restore_from_tray(), self.update_ctrl.handle_quick_check_app_update())
        )
        menu.addAction(act_app_upd)

        act_upd_all = QAction(tr(self.lang, "tray_check_plugins"), self)
        act_upd_all.setEnabled(bool(self.workspace_tools()))
        act_upd_all.triggered.connect(lambda: self.run_plugin_update_check(manual=True))
        menu.addAction(act_upd_all)

        if hasattr(self, "host_ctrl") and self.host_ctrl.should_show_trellis_controls():
            act_vram = QAction(tr(self.lang, "tray_free_vram"), self)
            act_vram.triggered.connect(self.host_ctrl.handle_free_vram)
            menu.addAction(act_vram)

        menu.addSeparator()
        act_quit = QAction(tr(self.lang, "tray_quit"), self)
        act_quit.triggered.connect(self._quit_app)
        menu.addAction(act_quit)

        self._tray_menu = menu
        self.tray.setContextMenu(menu)

    def _restore_from_tray(self) -> None:
        was_hidden = not self.isVisible()
        QApplication.setQuitOnLastWindowClosed(True)
        self.showNormal()
        self.raise_()
        self.activateWindow()
        if was_hidden:
            # Instant refresh when waking from adaptive tray sleep
            self._tray_sleep_ticks = 0
            self.run_health_scan()
            self.host_ctrl.update_vram_bar()

    def _quit_app(self) -> None:
        self.force_quit = True
        self._save_state()
        self.runtime_ctrl.shutdown_managed_runtime_sync()
        if self.tray:
            self.tray.hide()
        QApplication.quit()

    def closeEvent(self, event: Any) -> None:  # noqa: N802
        self._save_state()
        minimize_to_tray = bool(self.meta.get("minimize_to_tray", False))
        if not self.force_quit and minimize_to_tray and self.tray and self.tray.isVisible():
            event.ignore()
            self.hide()
            if not self.tray_notified:
                self.tray.showMessage(
                    tr(self.lang, "tray_bg_title"),
                    tr(self.lang, "tray_bg_msg"),
                    QSystemTrayIcon.MessageIcon.Information,
                    3000,
                )
                self.tray_notified = True
            return
        self.runtime_ctrl.shutdown_managed_runtime_sync()
        super().closeEvent(event)

    # --- CONFIG SYNC & IMPORT / EXPORT ---
    def _handle_sync_configs(self) -> None:
        if getattr(self, "_sync_cfg_busy", False):
            return
        self._sync_cfg_busy = True
        tools_snap = copy.deepcopy(self.tools)
        skills_snap = set(self.active_skills)
        proj_snap = dict(self.projects_map)
        lang_snap = self.lang
        rt_active = bool(self.runtime_started and self._runtime_state == "running")
        state_file_snap = self.store.state_file
        relevant_clients_snap = (
            set(self.installed_clients)
            | set(self.get_visible_client_codes())
            | {c for t in tools_snap if getattr(t, "in_workspace", True) and t.enabled for c, on in t.clients.items() if on}
        )

        def worker() -> None:
            summary = ""
            paths_info = ""
            try:
                with self._sync_lock:
                    bs_tool = next((t for t in tools_snap if t.id == "blender_skills"), None)
                    if bs_tool:
                        sync_blender_skills_on_disk(
                            skills_snap,
                            bool(getattr(bs_tool, "in_workspace", True) and bs_tool.enabled),
                            bs_tool.project_scope,
                            proj_snap,
                            lang=lang_snap,
                            clients=dict(bs_tool.clients),
                            runtime_active=rt_active,
                        )
                    cv_tool = next((t for t in tools_snap if t.id == "caveman"), None)
                    if cv_tool:
                        sync_caveman_on_disk(
                            cv_tool, lang=lang_snap, runtime_active=rt_active, projects_map=proj_snap
                        )
                    sync_custom_skill_tools_on_disk(
                        tools_snap, lang=lang_snap, runtime_active=rt_active, projects_map=proj_snap
                    )
                    msgs = sync_mcp_json_clients(
                        tools_snap, self.vault, proj_snap, lang=lang_snap, runtime_active=rt_active
                    )
                summary = " | ".join(msgs) if msgs else tr(lang_snap, "log_no_cfg_files")
                home = pathlib.Path.home()
                all_path_lines = [
                    ("AGY", f"AGY: {home / '.gemini' / 'config' / 'mcp_config.json'} (+ <project>/.agents/plugins/aiconomy-scoped/mcp_config.json)"),
                    ("CDX", f"CDX: {home / '.codex' / 'config.toml'} (+ <project>/.codex/config.toml)"),
                    ("CLD", f"CLD: {home / '.claude.json'} (+ <project>/.mcp.json)"),
                    ("CUR", f"CUR: {home / '.cursor' / 'mcp.json'} (+ <project>/.cursor/mcp.json)"),
                ]
                shown_paths = [
                    line for code, line in all_path_lines
                    if not relevant_clients_snap or code in relevant_clients_snap
                ]
                paths_info = "\n".join([summary, "", *shown_paths, f"State: {state_file_snap}"])
            finally:
                self._sync_cfg_busy = False
                safe_emit(self.bridge.sync_configs_done, summary, paths_info)

        threading.Thread(target=worker, daemon=True).start()

    def _on_sync_configs_done(self, summary: str, paths_info: str) -> None:
        if not summary:
            return
        self.logs.add("INFO", tr(self.lang, "log_src_cfg_sync"), summary)
        self._refresh_logs_tab()
        self._set_config_status(tr(self.lang, "msg_configs_synced", summary=summary))
        if self.isVisible() and paths_info:
            QMessageBox.information(self, tr(self.lang, "msg_configs_synced_title"), paths_info)

    def _export_settings(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self,
            tr(self.lang, "menu_export"),
            "aiconomy-settings.json",
            "AIconomy Settings (*.json *.aiconomy *.aihub)",
        )
        if not path:
            return
        self.export_to_file(pathlib.Path(path))
        self.set_status(tr(self.lang, "msg_exported", path=path))

    def export_to_file(self, target_path: pathlib.Path) -> None:
        self._save_state()
        payload = self.store.serialize(
            self.tools,
            self.active_skills,
            self.meta,
            self.default_ids,
            for_export=True,
        )
        target_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def _import_settings(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            tr(self.lang, "menu_import"),
            "",
            "AIconomy Settings (*.json *.aiconomy *.aihub)",
        )
        if not path:
            return
        try:
            missing_tools = self.import_from_file(pathlib.Path(path))
            self.set_status(tr(self.lang, "msg_imported", path=path))
            if missing_tools:
                self._prompt_install_missing_imported_tools(missing_tools)
            else:
                QMessageBox.information(
                    self, tr(self.lang, "msg_import_ok_title"), tr(self.lang, "msg_import_ok_msg")
                )
        except Exception as exc:
            QMessageBox.warning(
                self, tr(self.lang, "msg_import_err_title"), tr(self.lang, "msg_import_err_msg", err=exc)
            )

    def _prompt_install_missing_imported_tools(self, missing_tools: list[ToolSpec]) -> bool:
        """Ask the user whether to download/install missing workspace tools found in an imported settings JSON."""
        auto_missing = [t for t in missing_tools if not is_manual_local_tool(t)]
        manual_missing = [t for t in missing_tools if is_manual_local_tool(t)]
        shown_names = ", ".join(t.name for t in missing_tools[:6])
        if len(missing_tools) > 6:
            shown_names += f" (+{len(missing_tools) - 6})"

        body = tr(self.lang, "msg_import_missing_body", n=len(missing_tools), names=shown_names)
        if manual_missing:
            man_names = ", ".join(t.name for t in manual_missing)
            body += "\n\n" + tr(self.lang, "msg_import_missing_manual_note", names=man_names)

        if not auto_missing:
            QMessageBox.information(self, tr(self.lang, "msg_import_missing_title"), body)
            return False

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(tr(self.lang, "msg_import_missing_title"))
        box.setText(body)
        btn_yes = box.addButton(tr(self.lang, "btn_import_install_now"), QMessageBox.ButtonRole.AcceptRole)
        box.addButton(tr(self.lang, "btn_import_keep_uninstalled"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(btn_yes)
        box.exec()
        if box.clickedButton() != btn_yes:
            return False

        desired_enabled_ids = {t.id for t in auto_missing if t.enabled}
        if hasattr(self, "tabs"):
            self.tabs.setCurrentIndex(1)
        self.update_ctrl.run_library_install(auto_missing, enable_after=False, enable_after_ids=desired_enabled_ids)
        return True

    def import_from_file(self, source_path: pathlib.Path, *, home_dir: pathlib.Path | None = None) -> list[ToolSpec]:
        txt = source_path.read_text(encoding="utf-8")
        raw_doc = json.loads(txt)
        if not isinstance(raw_doc, dict) or (
            not isinstance(raw_doc.get("tools"), dict) and not isinstance(raw_doc.get("meta"), dict)
        ):
            raise ValueError("Invalid AIconomy settings schema (expected 'tools' or 'meta' object).")
        prev_presets = copy.deepcopy(self._get_custom_presets())
        _atomic_write_text(self.store.state_file, txt)
        if hasattr(self, "clear_plugin_card_cache"):
            self.clear_plugin_card_cache()
        self.tools = build_default_catalog(data_dir=self.data_dir)
        self.default_ids = {t.id for t in self.tools}
        self.active_skills, self.meta = self.store.load_into(self.tools, vault=self.vault, home_dir=home_dir)
        merged_presets = self._get_custom_presets()
        for p_name, p_data in prev_presets.items():
            merged_presets.setdefault(p_name, p_data)
        self.store._scrub_custom_presets_in_meta(self.meta, {t.id: t for t in self.tools}, self.vault)
        self.default_ids = {t.id for t in self.tools if t.id in self.default_ids}
        if not isinstance(self.meta.get("projects"), dict):
            self.meta["projects"] = default_projects_map()

        self.sort_key = str(self.meta.get("sort_key", "enabled"))
        if self.sort_key not in ("name", "project", "ping", "enabled"):
            self.sort_key = "enabled"
        self.sort_desc = bool(self.meta.get("sort_desc", True))
        self.lang = normalize_language(str(self.meta.get("lang") or self.lang))
        self.meta["lang"] = self.lang

        missing_tools: list[ToolSpec] = []
        if self.sync_live_environment or home_dir is not None:
            which_cache: dict[str, bool] = {}
            for t in self.tools:
                if not getattr(t, "in_workspace", True):
                    continue
                on_disk = is_tool_installed_for_tokens(
                    t,
                    self.projects_map,
                    home_dir=home_dir,
                    which_cache=which_cache,
                    require_cached_package=True,
                    ignore_installed_flag=True,
                )
                t.installed = bool(on_disk)
                if not on_disk:
                    missing_tools.append(t)

        self._save_state()
        self._apply_theme(self.meta.get("theme", "dark"))

        rt_active = bool(self.runtime_started and self._runtime_state == "running")
        for t in self.tools:
            if getattr(t, "in_workspace", True):
                t.live_location_detail = resolve_disk_location(t, self.projects_map, {}, lang=self.lang)
                if not getattr(t, "installed", True):
                    t.last_ping = tr(self.lang, "st_not_installed")
                    t.health_state = "warn"
                elif not t.enabled:
                    t.last_ping = tr(self.lang, "st_disabled")
                    t.health_state = "off"
                elif self._tool_blocked_by_locked_vault(t):
                    t.last_ping = tr(self.lang, "st_vault_locked")
                    t.health_state = "warn"
                elif not rt_active:
                    t.last_ping = tr(self.lang, "st_stopped_standby")
                    t.health_state = "idle"
            else:
                t.last_ping = tr(self.lang, "st_disabled")
                t.health_state = "off"

        if self.sync_live_environment:
            self.runtime_ctrl.sync_live_environment_async(target_tools=list(self.tools), restart_running=True)

        self._retranslate_ui()
        self._rebuild_kind_filter_combo()
        self._rebuild_tag_filter_combo()
        self._rebuild_project_filter_combo()
        self._rebuild_plugin_filter_combos()
        self._rebuild_profile_combo()
        self._rebuild_tray_menu()
        self._refresh_first_run_banner()
        self._refresh_table()
        self._refresh_plugins_tab(lazy=True)
        self.run_health_scan()
        return missing_tools
