"""Profile management mixin: built-in profiles, custom presets, and task-wizard profile application."""
from __future__ import annotations

import datetime as dt
import os
import pathlib
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QStandardItem, QStandardItemModel
from PySide6.QtWidgets import QComboBox, QDialog, QInputDialog, QMessageBox

from ...catalog import PROFILES, ToolSpec, profile_desc, profile_title
from ...i18n import tr
from ...processes import resolve_disk_location
from ...security import turkish_casefold
from ...storage import normalize_custom_presets
from ..dialogs import ManageProfilesDialog, ProfileWizardDialog


class ProfilesMixin:
    """Mixin handling profile selector combobox, custom presets, and task-wizard profiles."""

    def _get_custom_presets(self) -> dict[str, dict[str, Any]]:
        presets, _ = normalize_custom_presets(self.meta)
        return presets

    def get_active_profile_tags(self) -> set[str]:
        """Return the canonical tag IDs associated with the currently selected top profile, if any."""
        cur_active = str(self.meta.get("active_profile", "") or "")
        if cur_active.startswith("builtin:"):
            p_key = cur_active.split(":", 1)[1]
            return {str(x) for x in PROFILES.get(p_key, {}).get("tags", [])}
        if cur_active.startswith("custom:"):
            p_name = cur_active.split(":", 1)[1]
            pdata = self._get_custom_presets().get(p_name, {})
            if isinstance(pdata, dict) and isinstance(pdata.get("tags"), list):
                return {str(x) for x in pdata["tags"]}
        return set()

    def _add_combo_header(self, cmb: QComboBox, title: str) -> None:
        model = cmb.model()
        if isinstance(model, QStandardItemModel):
            item = QStandardItem(title)
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            item.setData("__HEADER__", Qt.ItemDataRole.UserRole)
            model.appendRow(item)

    def _rebuild_profile_combo(self) -> None:
        if not hasattr(self, "profile_cmb"):
            return
        cur_active = str(self.meta.get("active_profile", "") or "")
        presets = self._get_custom_presets()
        is_valid_active = (
            (cur_active.startswith("builtin:") and cur_active.split(":", 1)[1] in PROFILES)
            or (cur_active.startswith("custom:") and cur_active.split(":", 1)[1] in presets)
        )
        if cur_active and not is_valid_active:
            cur_active = ""
            self.meta["active_profile"] = ""

        self.profile_cmb.blockSignals(True)
        self.profile_cmb.clear()

        if not cur_active:
            self.profile_cmb.addItem(tr(self.lang, "profile_custom"), "")

        self._add_combo_header(self.profile_cmb, tr(self.lang, "profile_sec_builtin"))
        for p_key in PROFILES:
            self.profile_cmb.addItem(f"  {profile_title(p_key, self.lang)}", f"builtin:{p_key}")
            idx = self.profile_cmb.count() - 1
            self.profile_cmb.setItemData(idx, profile_desc(p_key, self.lang), Qt.ItemDataRole.ToolTipRole)

        if presets:
            self._add_combo_header(self.profile_cmb, tr(self.lang, "profile_sec_custom"))
            ordered = sorted(
                presets.items(),
                key=lambda kv: (str(kv[1].get("saved_at") or ""), kv[0].lower()),
                reverse=True,
            )
            for p_name, p_data in ordered:
                en_cnt = int(p_data.get("enabled_count", 0) or 0)
                self.profile_cmb.addItem(f"  {p_name} ({en_cnt})", f"custom:{p_name}")

        self.profile_cmb.insertSeparator(self.profile_cmb.count())
        self.profile_cmb.addItem(tr(self.lang, "profile_create_wizard"), "__WIZARD__")
        self.profile_cmb.addItem(tr(self.lang, "profile_save_as"), "__SAVE_AS__")
        self.profile_cmb.addItem(tr(self.lang, "profile_manage"), "__MANAGE__")

        target_idx = self.profile_cmb.findData(cur_active)
        if target_idx < 0:
            target_idx = 0
        self.profile_cmb.setCurrentIndex(target_idx)
        self.profile_cmb.blockSignals(False)

    def _on_profile_combo_activated(self, idx: int) -> None:
        data = str(self.profile_cmb.itemData(idx) or "")
        if not data or data == "__HEADER__":
            self._rebuild_profile_combo()
            return
        if data == "__WIZARD__":
            self._rebuild_profile_combo()
            self.open_profile_wizard(ask_save_current=False)
            return
        if data == "__SAVE_AS__":
            self._save_custom_preset()
            self._rebuild_profile_combo()
            return
        if data == "__MANAGE__":
            ManageProfilesDialog(self).exec()
            self._rebuild_profile_combo()
            return
        if data == self.meta.get("active_profile"):
            return
        if data.startswith("builtin:"):
            self.apply_builtin_profile(data.split(":", 1)[1], ask_confirm=True)
        elif data.startswith("custom:"):
            self.apply_custom_preset(data.split(":", 1)[1])

    def apply_builtin_profile(self, profile_key: str, ask_confirm: bool = True) -> None:
        if profile_key not in PROFILES:
            return
        title = profile_title(profile_key, self.lang)
        has_custom_active = (not self.meta.get("active_profile")) and any(t.enabled for t in self.workspace_tools())
        if ask_confirm and has_custom_active:
            msg_box = QMessageBox(self)
            msg_box.setIcon(QMessageBox.Icon.Question)
            msg_box.setWindowTitle(tr(self.lang, "prof_confirm_title"))
            msg_box.setText(f"<b>{tr(self.lang, 'prof_confirm_hdr', name=title)}</b>")
            msg_box.setInformativeText(tr(self.lang, "prof_confirm_body"))
            btn_save_go = msg_box.addButton(tr(self.lang, "prof_btn_save_switch"), QMessageBox.ButtonRole.AcceptRole)
            msg_box.addButton(tr(self.lang, "prof_btn_switch"), QMessageBox.ButtonRole.DestructiveRole)
            btn_cancel = msg_box.addButton(tr(self.lang, "btn_cancel"), QMessageBox.ButtonRole.RejectRole)
            msg_box.setDefaultButton(btn_save_go)
            msg_box.exec()

            clicked = msg_box.clickedButton()
            if clicked == btn_cancel or clicked is None:
                self._rebuild_profile_combo()
                return
            if clicked == btn_save_go:
                if not self._save_custom_preset():
                    self._rebuild_profile_combo()
                    return

        is_rt_running = bool(self.runtime_started and self._runtime_state == "running")
        target_enable = set(PROFILES[profile_key]["enable"])
        need_download: list[ToolSpec] = []
        for t in self.tools:
            if t.id in target_enable and not getattr(t, "in_workspace", True):
                if not getattr(t, "installed", False) and self.sync_live_environment:
                    need_download.append(t)
                else:
                    t.installed = True
                    t.in_workspace = True
                    t.live_location_detail = resolve_disk_location(
                        t, self.projects_map, self._latest_live_map, lang=self.lang
                    )
        for t in self.tools:
            if not getattr(t, "in_workspace", True):
                t.enabled = False
                continue
            t.enabled = t.id in target_enable
            if not t.enabled:
                t.health_state = "off"
                t.last_ping = tr(self.lang, "st_disabled")
            elif self._tool_blocked_by_locked_vault(t):
                t.health_state = "warn"
                t.last_ping = tr(self.lang, "st_vault_locked")
            elif not is_rt_running:
                t.health_state = "idle"
                t.last_ping = tr(self.lang, "st_stopped_standby")
            elif self._tool_needs_vault_key(t):
                t.health_state = "warn"
                t.last_ping = tr(self.lang, "st_missing_key")

        self.meta["active_profile"] = f"builtin:{profile_key}"
        self.meta["first_run_dismissed"] = True
        self._refresh_first_run_banner()
        self._save_state()
        self._rebuild_kind_filter_combo()
        self._rebuild_tag_filter_combo()
        self._rebuild_plugin_filter_combos()
        self._update_tab_titles()
        self._rebuild_profile_combo()
        self._apply_runtime_button_visuals()
        self._rebuild_tray_menu()

        en_cnt = sum(1 for t in self.workspace_tools() if t.enabled)
        msg = tr(self.lang, "msg_profile_applied", name=title, n=en_cnt)
        self.logs.add("INFO", tr(self.lang, "log_src_profile"), msg)
        self._set_config_status(msg)
        self._refresh_table()
        self._refresh_plugins_tab(lazy=True)
        self._refresh_logs_tab()
        self.runtime_ctrl.sync_live_environment_async(target_tools=list(self.tools))
        if need_download:
            self.tabs.setCurrentIndex(1)
            self.update_ctrl.run_library_install(need_download, enable_after=True)

    def _save_custom_preset(self, *, parent: Any = None, as_new: bool = False) -> bool:
        dlg_parent = parent if parent is not None else self
        presets = self._get_custom_presets()
        cur_active = str(self.meta.get("active_profile", "") or "")
        cur_name = cur_active.split(":", 1)[1] if cur_active.startswith("custom:") else ""
        base_default = (
            ("" if as_new else cur_name)
            or next(iter(self.projects_map.keys()), "")
            or tr(self.lang, "prof_default_name")
        )
        default_name = base_default
        if (as_new or not cur_name) and default_name in presets:
            n = 2
            while f"{base_default} ({n})" in presets:
                n += 1
            default_name = f"{base_default} ({n})"

        name, ok = QInputDialog.getText(
            dlg_parent,
            tr(self.lang, "prof_save_title"),
            tr(self.lang, "prof_save_prompt"),
            text=default_name,
        )
        if not ok:
            return False
        name = name.strip()
        if not name:
            QMessageBox.warning(
                dlg_parent,
                tr(self.lang, "prof_invalid_name_title"),
                tr(self.lang, "prof_invalid_name_msg"),
            )
            return False

        if name in presets:
            ans = QMessageBox.question(
                dlg_parent,
                tr(self.lang, "prof_overwrite_title"),
                tr(self.lang, "prof_overwrite_msg", name=name),
            )
            if ans != QMessageBox.StandardButton.Yes:
                return False

        presets[name] = {
            "name": name,
            "saved_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
            "enabled_count": sum(1 for t in self.workspace_tools() if t.enabled),
            "active_blender_skills": sorted(self.active_skills),
            "tools": {
                t.id: {
                    "in_workspace": True,
                    "enabled": bool(t.enabled),
                    "auth_mode": str(getattr(t, "auth_mode", "key")),
                    "clients": dict(t.clients),
                    "project_scope": t.project_scope,
                    "mode_index": int(t.mode_index),
                    "param_value": t.param_value,
                    "options": {o.key: bool(o.enabled) for o in t.options},
                }
                for t in self.workspace_tools()
            },
        }
        self.meta["active_profile"] = f"custom:{name}"
        self._save_state()
        self._rebuild_profile_combo()
        self._rebuild_tray_menu()
        msg = tr(self.lang, "msg_profile_saved", name=name)
        self.logs.add("INFO", tr(self.lang, "log_src_profile"), msg)
        self.set_status(msg)
        self._refresh_logs_tab()
        return True

    def apply_custom_preset(self, name: str) -> None:
        presets = self._get_custom_presets()
        pdata = presets.get(name)
        if not isinstance(pdata, dict):
            return

        prev_srv_cfg = {
            t.id: (t.port, t.param_value, t.mode_index, t.project_scope, tuple(o.enabled for o in t.options))
            for t in self.tools
            if t.id in ("serena", "unity_mcp")
        }
        tools_snap = pdata.get("tools", {})
        need_download: list[ToolSpec] = []
        if isinstance(tools_snap, dict):
            for t in self.tools:
                saved = tools_snap.get(t.id)
                if not isinstance(saved, dict):
                    t.enabled = False
                    continue
                wants_ws = bool(saved.get("enabled") or saved.get("in_workspace"))
                if wants_ws and not getattr(t, "in_workspace", True):
                    if not getattr(t, "installed", False) and self.sync_live_environment:
                        if saved.get("enabled"):
                            need_download.append(t)
                    else:
                        t.installed = True
                        t.in_workspace = True
                if "enabled" in saved:
                    t.enabled = bool(saved["enabled"]) and bool(getattr(t, "in_workspace", True))
                if saved.get("auth_mode") in ("key", "oauth"):
                    t.auth_mode = str(saved["auth_mode"])
                if isinstance(saved.get("clients"), dict):
                    for k, v in saved["clients"].items():
                        if k in t.clients:
                            t.clients[k] = bool(v)
                if "project_scope" in saved and t.scope_selectable:
                    sc = str(saved["project_scope"])
                    t.project_scope = sc if (sc == "GLOBAL" or sc in self.projects_map) else "GLOBAL"
                if "mode_index" in saved and t.modes:
                    t.mode_index = max(0, min(int(saved["mode_index"]), len(t.modes) - 1))
                if "param_value" in saved:
                    t.param_value = str(saved["param_value"])
                    if self.store._migrate_tool_secret_in_ram(t, self.vault):
                        saved["param_value"] = ""
                    if t.port and t.param_value.isdigit():
                        p_int = int(t.param_value)
                        if 1 <= p_int <= 65535:
                            t.port = p_int
                if isinstance(saved.get("options"), dict):
                    for o in t.options:
                        if o.key in saved["options"]:
                            o.enabled = bool(saved["options"][o.key])

        is_rt_running = bool(self.runtime_started and self._runtime_state == "running")
        for t in self.workspace_tools():
            if not t.enabled:
                t.health_state = "off"
                t.last_ping = tr(self.lang, "st_disabled")
            elif self._tool_blocked_by_locked_vault(t):
                t.health_state = "warn"
                t.last_ping = tr(self.lang, "st_vault_locked")
            elif not is_rt_running:
                t.health_state = "idle"
                t.last_ping = tr(self.lang, "st_stopped_standby")
            elif self._tool_needs_vault_key(t):
                t.health_state = "warn"
                t.last_ping = tr(self.lang, "st_missing_key")

        if isinstance(pdata.get("active_blender_skills"), list):
            self.active_skills = {str(s) for s in pdata["active_blender_skills"]}

        self.meta["active_profile"] = f"custom:{name}"
        self.meta["first_run_dismissed"] = True
        self._refresh_first_run_banner()
        self._save_state()
        self._rebuild_kind_filter_combo()
        self._rebuild_tag_filter_combo()
        self._rebuild_plugin_filter_combos()
        self._update_tab_titles()
        self._rebuild_profile_combo()
        self._apply_runtime_button_visuals()
        self._rebuild_tray_menu()

        en_cnt = sum(1 for t in self.workspace_tools() if t.enabled)
        msg = tr(self.lang, "msg_profile_applied", name=name, n=en_cnt)
        self.logs.add("INFO", tr(self.lang, "log_src_profile"), msg)
        self._set_config_status(msg)
        need_srv_restart = any(
            t.enabled
            and (t.port, t.param_value, t.mode_index, t.project_scope, tuple(o.enabled for o in t.options))
            != prev_srv_cfg.get(t.id)
            for t in self.tools
            if t.id in ("serena", "unity_mcp")
        )
        self._refresh_table()
        self._refresh_plugins_tab(lazy=True)
        self._refresh_logs_tab()
        self.runtime_ctrl.sync_live_environment_async(target_tools=list(self.tools), restart_running=need_srv_restart)
        if need_download:
            self.tabs.setCurrentIndex(1)
            self.update_ctrl.run_library_install(need_download, enable_after=True)

    def _ask_save_current_before_create(self, parent: Any = None) -> str:
        """Ask whether to save the current setup ('yes'), build a 0-based profile ('no'), or abort ('cancel')."""
        msg_box = QMessageBox(parent if parent is not None else self)
        msg_box.setIcon(QMessageBox.Icon.Question)
        msg_box.setWindowTitle(tr(self.lang, "prof_create_ask_title"))
        msg_box.setText(f"<b>{tr(self.lang, 'prof_create_ask_hdr')}</b>")
        msg_box.setInformativeText(tr(self.lang, "prof_create_ask_body"))
        btn_yes = msg_box.addButton(tr(self.lang, "btn_yes"), QMessageBox.ButtonRole.YesRole)
        btn_no = msg_box.addButton(tr(self.lang, "btn_no"), QMessageBox.ButtonRole.NoRole)
        btn_cancel = msg_box.addButton(tr(self.lang, "btn_cancel"), QMessageBox.ButtonRole.RejectRole)
        msg_box.setDefaultButton(btn_yes)
        msg_box.setEscapeButton(btn_cancel)
        msg_box.exec()

        clicked = msg_box.clickedButton()
        if clicked == btn_yes:
            return "yes"
        if clicked == btn_no:
            return "no"
        return "cancel"

    def open_profile_wizard(
        self,
        _checked: bool = False,
        *,
        ask_save_current: bool = True,
        parent: Any = None,
    ) -> None:
        eff_parent = parent if parent is not None else self
        if ask_save_current:
            choice = self._ask_save_current_before_create(parent=eff_parent)
            if choice == "cancel":
                return
            if choice == "yes":
                self._save_custom_preset(parent=eff_parent, as_new=True)
                return

        dlg = ProfileWizardDialog(self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.result_name:
            self.apply_wizard_profile(
                dlg.result_name,
                dlg.result_tool_ids,
                dlg.result_skills,
                dlg.result_tags,
            )

    def apply_wizard_profile(
        self,
        name: str,
        enabled_tool_ids: set[str],
        blender_skills: set[str],
        selected_tags: list[str] | None = None,
    ) -> None:
        """Save a task-wizard profile, activate installed tools, and download any newly selected library tools."""
        need_download: list[ToolSpec] = []
        for t in self.tools:
            if t.id in enabled_tool_ids and not getattr(t, "in_workspace", True):
                if not getattr(t, "installed", False) and self.sync_live_environment:
                    need_download.append(t)
                else:
                    t.installed = True
                    t.in_workspace = True
                    t.live_location_detail = resolve_disk_location(
                        t, self.projects_map, self._latest_live_map, lang=self.lang
                    )

        is_rt_running = bool(self.runtime_started and self._runtime_state == "running")
        for t in self.tools:
            if not getattr(t, "in_workspace", True):
                t.enabled = False
                continue
            t.enabled = t.id in enabled_tool_ids
            if t.enabled and not any(t.clients.values()):
                t.clients = self._default_active_clients_map()
            if not t.enabled:
                t.health_state = "off"
                t.last_ping = tr(self.lang, "st_disabled")
            elif self._tool_blocked_by_locked_vault(t):
                t.health_state = "warn"
                t.last_ping = tr(self.lang, "st_vault_locked")
            elif not is_rt_running:
                t.health_state = "idle"
                t.last_ping = tr(self.lang, "st_stopped_standby")
            elif self._tool_needs_vault_key(t):
                t.health_state = "warn"
                t.last_ping = tr(self.lang, "st_missing_key")
            elif t.port:
                t.health_state = "idle"
                t.last_ping = tr(self.lang, "st_scanning")
            elif t.id == "blender_skills":
                t.health_state = "ok"
                t.last_ping = tr(self.lang, "st_active_count", on=len(blender_skills))
            else:
                t.health_state = "ok"
                t.last_ping = tr(self.lang, "st_ready")

        self.active_skills = set(blender_skills)
        presets = self._get_custom_presets()
        saved_tools_pool = [
            t for t in self.tools if getattr(t, "in_workspace", True) or t.id in enabled_tool_ids
        ]
        presets[name] = {
            "name": name,
            "saved_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
            "enabled_count": sum(1 for t in saved_tools_pool if t.id in enabled_tool_ids),
            "tags": list(selected_tags or []),
            "active_blender_skills": sorted(self.active_skills),
            "tools": {
                t.id: {
                    "in_workspace": True,
                    "enabled": bool(t.id in enabled_tool_ids),
                    "auth_mode": str(getattr(t, "auth_mode", "key")),
                    "clients": dict(t.clients),
                    "project_scope": t.project_scope,
                    "mode_index": int(t.mode_index),
                    "param_value": t.param_value,
                    "options": {o.key: bool(o.enabled) for o in t.options},
                }
                for t in saved_tools_pool
            },
        }
        self.meta["active_profile"] = f"custom:{name}"
        self.meta["first_run_dismissed"] = True
        self._refresh_first_run_banner()
        self._save_state()
        self._rebuild_kind_filter_combo()
        self._rebuild_tag_filter_combo()
        self._rebuild_plugin_filter_combos()
        self._update_tab_titles()
        self._rebuild_profile_combo()
        self._apply_runtime_button_visuals()
        self._rebuild_tray_menu()

        en_cnt = sum(1 for t in self.workspace_tools() if t.enabled)
        msg = tr(self.lang, "msg_profile_applied", name=name, n=en_cnt)
        self.logs.add("INFO", tr(self.lang, "log_src_profile"), msg)
        self._set_config_status(msg)
        self._refresh_table()
        self._refresh_plugins_tab(lazy=True)
        self._refresh_logs_tab()
        self.runtime_ctrl.sync_live_environment_async(target_tools=list(self.tools))
        if need_download:
            self.tabs.setCurrentIndex(1)
            self.update_ctrl.run_library_install(need_download, enable_after=True)

    @staticmethod
    def _norm_project_path(raw_path: str) -> str:
        s = (raw_path or "").strip()
        if not s:
            return ""
        try:
            return os.path.normcase(str(pathlib.Path(s).resolve())).rstrip("\\/")
        except OSError:
            return os.path.normcase(s).rstrip("\\/")

    def get_project_profiles_map(self) -> dict[str, str]:
        """Return validated `project_key -> profile_id` bindings from `self.meta['project_profiles']`."""
        raw = self.meta.get("project_profiles")
        if not isinstance(raw, dict):
            self.meta["project_profiles"] = {}
            return self.meta["project_profiles"]
        presets = self._get_custom_presets()
        cleaned: dict[str, str] = {}
        for p_key, prof_id in raw.items():
            ks = str(p_key or "").strip()
            ps = str(prof_id or "").strip()
            if not ks or ks not in self.projects_map or not ps:
                continue
            if ps.startswith("custom:") and ps.split(":", 1)[1] in presets:
                cleaned[ks] = ps
            elif ps.startswith("builtin:") and ps.split(":", 1)[1] in PROFILES:
                cleaned[ks] = ps
        self.meta["project_profiles"] = cleaned
        return cleaned

    def format_profile_display_title(self, profile_id: str) -> str:
        pid = (profile_id or "").strip()
        if pid.startswith("custom:"):
            nm = pid.split(":", 1)[1]
            return nm if nm in self._get_custom_presets() else ""
        if pid.startswith("builtin:"):
            pk = pid.split(":", 1)[1]
            return profile_title(pk, self.lang) if pk in PROFILES else ""
        return ""

    def apply_profile_by_id(self, profile_id: str, *, ask_confirm: bool = False) -> bool:
        pid = (profile_id or "").strip()
        if pid.startswith("custom:"):
            nm = pid.split(":", 1)[1]
            if nm in self._get_custom_presets():
                self.apply_custom_preset(nm)
                return True
        elif pid.startswith("builtin:"):
            pk = pid.split(":", 1)[1]
            if pk in PROFILES:
                self.apply_builtin_profile(pk, ask_confirm=ask_confirm)
                return True
        return False

    def resolve_matching_profile_for_context(
        self,
        unity_project_path: str = "",
        *,
        unity_open: bool = False,
        blender_open: bool = False,
    ) -> tuple[str, str, str, bool]:
        """Resolve `(profile_id, display_title, context_label, is_project_specific)` for an opened project or engine."""
        presets = self._get_custom_presets()
        proj_bindings = self.get_project_profiles_map()
        norm_u_path = self._norm_project_path(unity_project_path)

        matched_proj_key = ""
        if norm_u_path:
            for p_key, p_dir in self.projects_map.items():
                if self._norm_project_path(p_dir) == norm_u_path:
                    matched_proj_key = p_key
                    break

        folder_name = pathlib.Path(unity_project_path.rstrip("\\/")).name.strip() if unity_project_path.strip() else ""
        ctx_label = matched_proj_key or folder_name or ("Unity Editor" if unity_open else ("Blender" if blender_open else ""))

        # 1. Explicit project -> profile binding configured in Settings > Projects
        if matched_proj_key and matched_proj_key in proj_bindings:
            bound_id = proj_bindings[matched_proj_key]
            bound_title = self.format_profile_display_title(bound_id)
            if bound_title:
                return bound_id, bound_title, matched_proj_key, True

        # 2. Automatic name match between project key / folder basename and saved custom profiles
        name_candidates = [c for c in dict.fromkeys((matched_proj_key, folder_name)) if c]
        if name_candidates and presets:
            for cand in name_candidates:
                cand_fold = turkish_casefold(cand)
                for p_name in presets:
                    if turkish_casefold(p_name) == cand_fold:
                        return f"custom:{p_name}", p_name, (matched_proj_key or folder_name), True

        # 3. Saved custom profile whose enabled tools specifically target `matched_proj_key` or `unity_project_path`
        if (matched_proj_key or norm_u_path) and presets:
            ordered = sorted(
                presets.items(),
                key=lambda kv: (str(kv[1].get("saved_at") or ""), kv[0].lower()),
                reverse=True,
            )
            for p_name, p_data in ordered:
                t_map = p_data.get("tools") if isinstance(p_data, dict) else None
                if not isinstance(t_map, dict):
                    continue
                for t_cfg in t_map.values():
                    if not isinstance(t_cfg, dict) or not t_cfg.get("enabled"):
                        continue
                    sc = str(t_cfg.get("project_scope") or "")
                    pv_norm = self._norm_project_path(str(t_cfg.get("param_value") or ""))
                    if (matched_proj_key and sc == matched_proj_key) or (norm_u_path and pv_norm == norm_u_path):
                        return f"custom:{p_name}", p_name, (matched_proj_key or folder_name or p_name), True

        # 4. Engine-level fallback
        if unity_open:
            return "builtin:unity_shader", profile_title("unity_shader", self.lang), (ctx_label or "Unity Editor"), False
        if blender_open:
            return "builtin:modeling_3d", profile_title("modeling_3d", self.lang), "Blender", False
        return "", "", "", False
