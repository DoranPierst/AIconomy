"""Curated 100-Tool Plugins Library & Workspace Manager tab mixin (zero auto-downloads, EN & TR, K9 thread-safe)."""
from __future__ import annotations

import re
from typing import Any

from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from ...catalog import (
    ALL_TAG_IDS,
    LIBRARY_CATEGORY_IDS,
    ToolSpec,
    category_label,
    localized_tool_text,
    tag_label,
    tool_kind_label,
)
from ...i18n import tr
from ...oauth import supports_oauth
from ...plugins import (
    can_uninstall_tool_from_disk,
    is_manual_local_tool,
)
from ...tokens import fmt_tokens
from ..dialogs.add_repo import AddRepoDialog
from ..dialogs.tool_info import ToolInfoDialog
from ..theme import active_tag_combo_qss, tag_button_qss


_URL_HOST_PREFIX_RE = re.compile(r"https?://[^\s/]+/", re.IGNORECASE)


def _plugin_search_rank(t: ToolSpec, q_low: str, lang: str) -> int | None:
    """Return relevance rank (0 = best) for library search, stripping URL host noise (e.g. https://github.com/)."""
    name_low = (t.name or "").lower()
    id_low = (t.id or "").lower()
    if name_low.startswith(q_low) or id_low.startswith(q_low):
        return 0
    if q_low in name_low or q_low in id_low:
        return 1
    summary = localized_tool_text(t, "summary", lang).lower()
    t_cat = getattr(t, "category", "coding_dev")
    cat_lbl = category_label(t_cat, lang).lower()
    tags_joined = " ".join(tag_label(tg, lang).lower() for tg in t.tags)
    if (
        q_low in summary
        or q_low in cat_lbl
        or q_low in tags_joined
        or q_low in (t.vault_key_name or "").lower()
    ):
        return 2
    cleaned_cmd = _URL_HOST_PREFIX_RE.sub("", (t.install_cmd or "").lower())
    if q_low in cleaned_cmd:
        return 3
    return None


class PluginsTabMixin:
    """Mixin implementing Tab 1 (Curated 100-Tool Plugins Library + Workspace Updates)."""

    def _init_plugins_tab(self) -> None:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)

        # 1. LIBRARY FILTER BAR (Search + Category + Tag + Status)
        self._plug_search_debounce = QTimer(self)
        self._plug_search_debounce.setSingleShot(True)
        self._plug_search_debounce.setInterval(120)
        self._plug_search_debounce.timeout.connect(self._refresh_plugins_tab)

        flt = QHBoxLayout()
        flt.setSpacing(8)

        self.plug_search_inp = QLineEdit()
        self.plug_search_inp.setPlaceholderText(tr(self.lang, "plug_search_ph"))
        self.plug_search_inp.setMinimumWidth(240)
        self.plug_search_inp.textChanged.connect(lambda _txt: self._plug_search_debounce.start())
        flt.addWidget(self.plug_search_inp, stretch=1)

        self.plug_cat_cmb = QComboBox()
        self.plug_cat_cmb.setMinimumWidth(175)
        self.plug_cat_cmb.currentIndexChanged.connect(self._refresh_plugins_tab)
        flt.addWidget(self.plug_cat_cmb)

        self.plug_tag_cmb = QComboBox()
        self.plug_tag_cmb.setMinimumWidth(155)
        self.plug_tag_cmb.currentIndexChanged.connect(self._refresh_plugins_tab)
        flt.addWidget(self.plug_tag_cmb)

        self.plug_status_checks: dict[str, QCheckBox] = {}
        self.plug_status_menu = QMenu(tab)
        self.plug_status_btn = QPushButton(tr(self.lang, "plug_flt_all"))
        self.plug_status_btn.setMinimumWidth(175)
        self.plug_status_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.plug_status_btn.setMenu(self.plug_status_menu)
        self._build_plugin_status_menu()
        flt.addWidget(self.plug_status_btn)

        lay.addLayout(flt)

        # 2. SUMMARY & WORKSPACE UPDATE BAR
        banner = QFrame()
        banner.setObjectName("card")
        b_lay = QHBoxLayout(banner)
        b_lay.setContentsMargins(12, 7, 12, 7)
        b_lay.setSpacing(8)

        self.plugins_banner_lbl = QLabel("")
        self.plugins_banner_lbl.setStyleSheet("font-weight: 600;")
        b_lay.addWidget(self.plugins_banner_lbl, stretch=1)

        self.btn_jump_err_logs = QPushButton(tr(self.lang, "plug_btn_view_errs"))
        self.btn_jump_err_logs.setObjectName("warnBtn")
        self.btn_jump_err_logs.hide()
        self.btn_jump_err_logs.clicked.connect(self._jump_to_error_logs)
        b_lay.addWidget(self.btn_jump_err_logs)

        self.btn_plugins_check = QPushButton(tr(self.lang, "plug_check"))
        self.btn_plugins_check.clicked.connect(lambda: self.run_plugin_update_check(manual=True))
        b_lay.addWidget(self.btn_plugins_check)

        self.btn_plugins_update_all = QPushButton(tr(self.lang, "plug_upd_avail", n=0))
        self.btn_plugins_update_all.setObjectName("successBtn")
        self.btn_plugins_update_all.setEnabled(False)
        self.btn_plugins_update_all.clicked.connect(self.update_ctrl.handle_start_available_updates)
        b_lay.addWidget(self.btn_plugins_update_all)

        self.btn_add_github = QPushButton(tr(self.lang, "plug_add_github"))
        self.btn_add_github.clicked.connect(self._open_add_repo_dialog)
        b_lay.addWidget(self.btn_add_github)

        lay.addWidget(banner)

        self.update_prog_row = QWidget()
        prog_lay = QHBoxLayout(self.update_prog_row)
        prog_lay.setContentsMargins(0, 0, 0, 0)
        prog_lay.setSpacing(8)
        self.update_prog = QProgressBar()
        self.update_prog.setRange(0, 100)
        prog_lay.addWidget(self.update_prog, stretch=1)
        self.btn_stop_install = QPushButton(tr(self.lang, "btn_stop_install"))
        self.btn_stop_install.setObjectName("dangerBtn")
        self.btn_stop_install.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_stop_install.clicked.connect(self.update_ctrl.cancel_active_install)
        prog_lay.addWidget(self.btn_stop_install)
        self.update_prog_row.hide()
        lay.addWidget(self.update_prog_row)

        # 3. SCROLLABLE CURATED LIBRARY CARDS
        self.plugins_scroll = QScrollArea()
        self.plugins_scroll.setWidgetResizable(True)
        self.plugins_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.plugins_scroll.viewport().setObjectName("cellBox")
        self.plugins_host = QWidget()
        self.plugins_host.setObjectName("cellBox")
        self.plugins_lay = QVBoxLayout(self.plugins_host)
        self.plugins_lay.setContentsMargins(0, 0, 4, 0)
        self.plugins_lay.setSpacing(6)
        self.plugins_scroll.setWidget(self.plugins_host)
        lay.addWidget(self.plugins_scroll, stretch=1)

        self._plugin_card_cache: dict[str, tuple[tuple[Any, ...], QFrame]] = {}
        self._plugins_cards_dirty: bool = True
        self._rebuild_plugin_filter_combos()
        self.tabs.addTab(tab, tr(self.lang, "tab_plugins_cnt", n=len(self.tools)))
        self.tabs.currentChanged.connect(self._on_main_tab_changed_for_plugins)

    def _on_main_tab_changed_for_plugins(self, idx: int) -> None:
        if idx == 1 and getattr(self, "_plugins_cards_dirty", True):
            self._refresh_plugins_tab(force_cards=True)

    def _rebuild_plugin_filter_combos(self) -> None:
        if not hasattr(self, "plug_cat_cmb"):
            return

        cur_cat = self.plug_cat_cmb.currentData() if self.plug_cat_cmb.count() else "ALL"
        cat_counts: dict[str, int] = {}
        for t in self.tools:
            c = getattr(t, "category", "coding_dev")
            cat_counts[c] = cat_counts.get(c, 0) + 1

        self.plug_cat_cmb.blockSignals(True)
        self.plug_cat_cmb.clear()
        self.plug_cat_cmb.addItem(f"{tr(self.lang, 'cat_all')} ({len(self.tools)})", "ALL")
        for cid in LIBRARY_CATEGORY_IDS:
            cnt = cat_counts.get(cid, 0)
            self.plug_cat_cmb.addItem(f"{category_label(cid, self.lang)} ({cnt})", cid)
        idx_c = self.plug_cat_cmb.findData(cur_cat)
        self.plug_cat_cmb.setCurrentIndex(max(0, idx_c))
        self.plug_cat_cmb.blockSignals(False)

        cur_tag = self.plug_tag_cmb.currentData() if self.plug_tag_cmb.count() else "ALL"
        present_lib_tags = {tg for t in self.tools for tg in t.tags}
        self.plug_tag_cmb.blockSignals(True)
        self.plug_tag_cmb.clear()
        self.plug_tag_cmb.addItem(tr(self.lang, "tag_all"), "ALL")
        for tid in ALL_TAG_IDS:
            if tid in present_lib_tags:
                self.plug_tag_cmb.addItem(tag_label(tid, self.lang), tid)
        idx_t = self.plug_tag_cmb.findData(cur_tag)
        self.plug_tag_cmb.setCurrentIndex(max(0, idx_t))
        self.plug_tag_cmb.blockSignals(False)

        self._update_plugin_status_menu_labels()

    def _build_plugin_status_menu(self) -> None:
        self.plug_status_menu.clear()
        self.plug_status_checks.clear()

        def _add_cb_item(code: str) -> None:
            w = QWidget(self.plug_status_menu)
            w.setObjectName("cellBox")
            rl = QHBoxLayout(w)
            rl.setContentsMargins(10, 4, 12, 4)
            cb = QCheckBox("", w)
            cb.setCursor(Qt.CursorShape.PointingHandCursor)
            cb.toggled.connect(self._on_plugin_status_filter_changed)
            rl.addWidget(cb)
            wa = QWidgetAction(self.plug_status_menu)
            wa.setDefaultWidget(w)
            self.plug_status_menu.addAction(wa)
            self.plug_status_checks[code] = cb

        for code in ("WORKSPACE", "HIDDEN_INSTALLED", "LIBRARY"):
            _add_cb_item(code)
        self.plug_status_menu.addSeparator()
        for code in ("FREE", "UPDATES"):
            _add_cb_item(code)
        self.plug_status_menu.addSeparator()
        self.act_plug_flt_clear = QAction(tr(self.lang, "plug_flt_clear"), self.plug_status_menu)
        self.act_plug_flt_clear.triggered.connect(lambda: self.set_plugin_status_filters(set()))
        self.plug_status_menu.addAction(self.act_plug_flt_clear)

    def get_plugin_status_filters(self) -> set[str]:
        return {code for code, cb in getattr(self, "plug_status_checks", {}).items() if cb.isChecked()}

    def set_plugin_status_filters(self, codes: set[str]) -> None:
        target = set(codes)
        for code, cb in getattr(self, "plug_status_checks", {}).items():
            cb.blockSignals(True)
            cb.setChecked(code in target)
            cb.blockSignals(False)
        self._update_plugin_status_menu_labels()
        self._refresh_plugins_tab()

    def _on_plugin_status_filter_changed(self, _checked: bool = False) -> None:
        self._update_plugin_status_menu_labels()
        self._refresh_plugins_tab()

    def _update_plugin_status_menu_labels(self) -> tuple[int, int, int]:
        ws_cnt = sum(1 for t in self.tools if getattr(t, "in_workspace", True))
        hidden_cnt = sum(
            1 for t in self.tools if not getattr(t, "in_workspace", True) and getattr(t, "installed", False)
        )
        lib_cnt = len(self.tools) - ws_cnt - hidden_cnt
        if not hasattr(self, "plug_status_btn") or not hasattr(self, "plug_status_checks"):
            return ws_cnt, hidden_cnt, lib_cnt
        upd_cnt = sum(1 for t in self.tools if getattr(t, "in_workspace", True) and t.has_update)

        labels = {
            "WORKSPACE": f"{tr(self.lang, 'plug_flt_workspace')} ({ws_cnt})",
            "HIDDEN_INSTALLED": f"{tr(self.lang, 'plug_flt_hidden')} ({hidden_cnt})",
            "LIBRARY": f"{tr(self.lang, 'plug_flt_library')} ({lib_cnt})",
            "FREE": tr(self.lang, "plug_flt_free"),
            "UPDATES": f"{tr(self.lang, 'plug_flt_updates')} ({upd_cnt})",
        }
        active_labels: list[str] = []
        for code, txt in labels.items():
            cb = self.plug_status_checks.get(code)
            if cb is not None:
                cb.setText(txt.replace("&", "&&"))
                if cb.isChecked():
                    active_labels.append(txt)
        if hasattr(self, "act_plug_flt_clear"):
            self.act_plug_flt_clear.setText(tr(self.lang, "plug_flt_clear"))
            self.act_plug_flt_clear.setEnabled(bool(active_labels))

        if not active_labels:
            btn_txt = tr(self.lang, "plug_flt_all")
            self.plug_status_btn.setToolTip(btn_txt)
            self.plug_status_btn.setStyleSheet("")
        elif len(active_labels) == 1:
            btn_txt = active_labels[0]
            self.plug_status_btn.setToolTip(btn_txt)
            is_light = self.meta.get("theme", "dark") == "light"
            self.plug_status_btn.setStyleSheet(
                "QPushButton { border: 1px solid #2563eb; color: #1d4ed8; font-weight: 600; }"
                if is_light
                else "QPushButton { border: 1px solid #3b82f6; color: #93c5fd; font-weight: 600; }"
            )
        else:
            btn_txt = tr(self.lang, "plug_flt_selected", n=len(active_labels))
            self.plug_status_btn.setToolTip("\n".join(active_labels))
            is_light = self.meta.get("theme", "dark") == "light"
            self.plug_status_btn.setStyleSheet(
                "QPushButton { border: 1px solid #2563eb; color: #1d4ed8; font-weight: 600; }"
                if is_light
                else "QPushButton { border: 1px solid #3b82f6; color: #93c5fd; font-weight: 600; }"
            )
        self.plug_status_btn.setText(btn_txt.replace("&", "&&"))
        return ws_cnt, hidden_cnt, lib_cnt

    def _filter_plugins_by_tag(self, tag_code: str) -> None:
        cur = str(self.plug_tag_cmb.currentData() or "ALL")
        target = "ALL" if cur == tag_code else tag_code
        idx = self.plug_tag_cmb.findData(target)
        if idx >= 0:
            self.plug_tag_cmb.setCurrentIndex(idx)

    def _open_add_repo_dialog(self) -> None:
        dlg = AddRepoDialog(self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.added_tool is not None:
            new_tool = dlg.added_tool
            needs_git_clone = (new_tool.install_cmd or "").strip().startswith("git clone ")
            if needs_git_clone and self.sync_live_environment:
                new_tool.installed = False
                new_tool.in_workspace = False
                self.tools.append(new_tool)
                self._save_state()
                self._rebuild_kind_filter_combo()
                self._rebuild_tag_filter_combo()
                self._rebuild_plugin_filter_combos()
                self._update_tab_titles()
                self._refresh_plugins_tab()
                self.update_ctrl.run_library_install([new_tool], enable_after=False)
                self.set_status(tr(self.lang, "msg_repo_added", name=new_tool.name))
                return
            self.tools.append(new_tool)
            self._save_state()
            self._rebuild_kind_filter_combo()
            self._rebuild_tag_filter_combo()
            self._rebuild_plugin_filter_combos()
            self._update_tab_titles()
            self._apply_runtime_button_visuals()
            self._rebuild_tray_menu()
            self._refresh_table()
            self._refresh_plugins_tab()
            self.tabs.setCurrentIndex(0)
            self.set_status(tr(self.lang, "msg_repo_added", name=new_tool.name))

    def _filtered_plugin_tools(self) -> list[ToolSpec]:
        q = self.plug_search_inp.text().strip().lower()
        cat_f = str(self.plug_cat_cmb.currentData() or "ALL")
        tag_f = str(self.plug_tag_cmb.currentData() or "ALL")
        selected_flt = self.get_plugin_status_filters()
        selected_states = selected_flt & {"WORKSPACE", "HIDDEN_INSTALLED", "LIBRARY"}

        out: list[ToolSpec] = []
        for t in self.tools:
            in_ws = bool(getattr(t, "in_workspace", True))
            is_inst = bool(getattr(t, "installed", False))
            t_cat = getattr(t, "category", "coding_dev")
            if cat_f != "ALL" and t_cat != cat_f:
                continue
            if tag_f != "ALL" and tag_f not in t.tags:
                continue
            if selected_states:
                tool_state = "WORKSPACE" if in_ws else ("HIDDEN_INSTALLED" if is_inst else "LIBRARY")
                if tool_state not in selected_states:
                    continue
            if "FREE" in selected_flt and bool(t.vault_key_required) and not supports_oauth(t.id):
                continue
            if "UPDATES" in selected_flt and not (in_ws and t.has_update):
                continue
            if q:
                if _plugin_search_rank(t, q, self.lang) is None:
                    continue
            out.append(t)

        if q:
            out.sort(
                key=lambda x: (
                    _plugin_search_rank(x, q, self.lang) or 0,
                    0 if (getattr(x, "in_workspace", True) and x.has_update) else 1,
                    0 if getattr(x, "in_workspace", True) else 1,
                    x.name.lower(),
                )
            )
        else:
            out.sort(
                key=lambda x: (
                    0 if (getattr(x, "in_workspace", True) and x.has_update) else 1,
                    0 if getattr(x, "in_workspace", True) else 1,
                    x.name.lower(),
                )
            )
        return out

    def _build_plugin_card(
        self,
        t: ToolSpec,
        *,
        is_light: bool,
        muted_col: str,
        tag_f: str,
        cat_pill_style: str,
        kind_pill_style: str,
        ws_badge_style: str,
        not_dl_badge_style: str,
    ) -> QFrame:
        in_ws = bool(getattr(t, "in_workspace", True))
        parent_host = getattr(self, "plugins_host", None)
        card = QFrame(parent_host)
        card.setObjectName("card")
        row = QHBoxLayout(card)
        row.setContentsMargins(12, 8, 12, 8)
        row.setSpacing(10)

        info_col = QVBoxLayout()
        info_col.setSpacing(3)

        title_row = QHBoxLayout()
        title_row.setSpacing(7)

        name_btn = QPushButton(t.name.replace("&", "&&"))
        name_btn.setObjectName("ghostBtn")
        name_btn.setStyleSheet("font-weight: 700; padding: 0px; text-align: left;")
        name_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        name_btn.clicked.connect(lambda _=False, tool_obj=t: ToolInfoDialog(self, tool_obj).exec())
        title_row.addWidget(name_btn)

        cat_lbl = QLabel(category_label(getattr(t, "category", "coding_dev"), self.lang))
        cat_lbl.setStyleSheet(cat_pill_style)
        title_row.addWidget(cat_lbl)

        kind_lbl = QLabel(tool_kind_label(t.kind, self.lang))
        kind_lbl.setStyleSheet(kind_pill_style)
        title_row.addWidget(kind_lbl)

        tok_lbl = QLabel(f"~{fmt_tokens(t.schema_tokens)}")
        tok_lbl.setStyleSheet(f"color: {muted_col}; font-family: Consolas, monospace; font-size: 10.5px;")
        title_row.addWidget(tok_lbl)

        cur_v = t.version.strip().lstrip("vV")
        lat_v = (t.latest_version or t.version).strip().lstrip("vV")
        if in_ws and t.has_update and lat_v != cur_v:
            ver_html = (
                f"<span style='color:#f59e0b; font-weight:700;'>"
                f"{tr(self.lang, 'plug_ver_update', cur=cur_v, lat=lat_v)}</span>"
            )
        else:
            ver_html = f"<span style='color:{muted_col}; font-size:11px;'>v{cur_v}</span>"
        title_row.addWidget(QLabel(ver_html))

        has_oauth = supports_oauth(t.id)
        if has_oauth and getattr(t, "auth_mode", "key") == "oauth":
            oa_lbl = QLabel(tr(self.lang, "plug_oauth_active"))
            oa_lbl.setStyleSheet("color: #10b981; font-size: 10.5px; font-weight: 700;")
            title_row.addWidget(oa_lbl)
        else:
            if t.vault_key_name:
                has_secret = self.vault.has_secret(t.vault_key_name)
                if self.vault.is_locked() and (t.vault_key_required or has_secret):
                    k_txt = tr(self.lang, "st_vault_locked")
                    k_col = "#f59e0b"
                elif has_secret:
                    k_txt = tr(self.lang, "plug_key_ready")
                    k_col = "#10b981"
                elif t.vault_key_required:
                    k_txt = tr(self.lang, "plug_key_req", key=t.vault_key_name)
                    k_col = "#f59e0b"
                else:
                    k_txt = tr(self.lang, "plug_key_opt")
                    k_col = muted_col
                k_lbl = QLabel(k_txt)
                k_lbl.setStyleSheet(f"color: {k_col}; font-size: 10.5px; font-weight: 600;")
                title_row.addWidget(k_lbl)
            if has_oauth:
                oa_col = "#0284c7" if is_light else "#38bdf8"
                oa_lbl = QLabel(tr(self.lang, "plug_oauth_avail"))
                oa_lbl.setStyleSheet(f"color: {oa_col}; font-size: 10.5px; font-weight: 600;")
                title_row.addWidget(oa_lbl)

        title_row.addStretch()
        info_col.addLayout(title_row)

        summary = localized_tool_text(t, "summary", self.lang)
        if summary:
            desc_lbl = QLabel(summary)
            desc_lbl.setStyleSheet(f"color: {muted_col}; font-size: 11px;")
            desc_lbl.setWordWrap(True)
            info_col.addWidget(desc_lbl)

        if t.tags:
            tg_row = QHBoxLayout()
            tg_row.setContentsMargins(0, 0, 0, 0)
            tg_row.setSpacing(5)
            for tg in t.tags[:3]:
                tg_txt = tag_label(tg, self.lang)
                is_hi = tag_f != "ALL" and tg == tag_f
                tg_btn = QPushButton(tg_txt.replace("&", "&&"))
                tg_btn.setStyleSheet(tag_button_qss(tg, is_highlighted=is_hi, is_light=is_light))
                tg_btn.setFixedHeight(16)
                tg_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                tg_btn.setToolTip(tr(self.lang, "tag_filter_tip", tag=tg_txt))
                tg_btn.clicked.connect(lambda _=False, code=tg: self._filter_plugins_by_tag(code))
                tg_row.addWidget(tg_btn)
            tg_row.addStretch()
            info_col.addLayout(tg_row)

        row.addLayout(info_col, stretch=1)

        if in_ws and t.release_notes_url:
            notes_lbl = QLabel(
                f"<a style='color:#60a5fa;' href='{t.release_notes_url}'>{tr(self.lang, 'plug_release_notes')}</a>"
            )
            notes_lbl.setOpenExternalLinks(True)
            notes_lbl.setToolTip(t.release_notes_url)
            row.addWidget(notes_lbl)

        copy_cmd = QPushButton(tr(self.lang, "plug_btn_copy_cmd"))
        copy_cmd.setCursor(Qt.CursorShape.PointingHandCursor)
        copy_cmd.setToolTip(t.install_cmd or t.repo_url)
        copy_cmd.clicked.connect(
            lambda _=False, c=(t.install_cmd or t.repo_url), nm=t.name: (
                QApplication.clipboard().setText(c),
                self.set_status(tr(self.lang, "msg_cmd_copied", name=nm)),
            )
        )
        row.addWidget(copy_cmd)

        if not in_ws:
            is_inst = bool(getattr(t, "installed", False))
            installing_ids = getattr(self, "_installing_tool_ids", set())
            uninstalling_ids = getattr(self, "_uninstalling_tool_ids", set())
            is_busy_this = t.id in installing_ids
            is_uninst = t.id in uninstalling_ids
            if not is_inst:
                if t.id == "trellis":
                    nd_lbl = QLabel(tr(self.lang, "plug_badge_trellis_gpu"))
                    nd_lbl.setFixedHeight(26)
                    nd_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                    nd_lbl.setStyleSheet(
                        "background-color: #fffbeb; color: #b45309; border: 1px solid #fde68a; border-radius: 4px; padding: 2px 7px; font-size: 10px; font-weight: 700;"
                        if is_light
                        else "background-color: #291d09; color: #fbbf24; border: 1px solid #78350f; border-radius: 4px; padding: 2px 7px; font-size: 10px; font-weight: 700;"
                    )
                    row.addWidget(nd_lbl, alignment=Qt.AlignmentFlag.AlignVCenter)

                    dl_btn = QPushButton(tr(self.lang, "plug_btn_trellis_setup").replace("&", "&&"))
                    dl_btn.setObjectName("primaryBtn")
                    dl_btn.setEnabled(not self.updating_busy and not is_busy_this)
                    dl_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                    dl_btn.setToolTip(tr(self.lang, "plug_btn_trellis_setup_tip"))
                    dl_btn.clicked.connect(lambda _=False, tool_obj=t: self.install_and_add_tool(tool_obj))
                    row.addWidget(dl_btn)
                elif is_manual_local_tool(t):
                    nd_lbl = QLabel(tr(self.lang, "plug_badge_manual_unity"))
                    nd_lbl.setFixedHeight(26)
                    nd_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                    nd_lbl.setStyleSheet(
                        "background-color: #fffbeb; color: #b45309; border: 1px solid #fde68a; border-radius: 4px; padding: 2px 7px; font-size: 10px; font-weight: 700;"
                        if is_light
                        else "background-color: #291d09; color: #fbbf24; border: 1px solid #78350f; border-radius: 4px; padding: 2px 7px; font-size: 10px; font-weight: 700;"
                    )
                    row.addWidget(nd_lbl, alignment=Qt.AlignmentFlag.AlignVCenter)

                    dl_btn = QPushButton(tr(self.lang, "plug_btn_manual_setup").replace("&", "&&"))
                    dl_btn.setEnabled(not self.updating_busy and not is_busy_this)
                    dl_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                    dl_btn.setToolTip(tr(self.lang, "plug_btn_manual_tip"))
                    dl_btn.clicked.connect(lambda _=False, tool_obj=t: self.install_and_add_tool(tool_obj))
                    row.addWidget(dl_btn)
                else:
                    nd_lbl = QLabel(tr(self.lang, "plug_badge_not_dl"))
                    nd_lbl.setFixedHeight(26)
                    nd_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                    nd_lbl.setStyleSheet(not_dl_badge_style)
                    row.addWidget(nd_lbl, alignment=Qt.AlignmentFlag.AlignVCenter)

                    dl_txt = tr(self.lang, "plug_btn_installing" if is_busy_this else "plug_btn_install_add")
                    dl_btn = QPushButton(dl_txt.replace("&", "&&"))
                    dl_btn.setObjectName("primaryBtn")
                    dl_btn.setEnabled(not self.updating_busy and not is_busy_this)
                    dl_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                    dl_btn.setToolTip(tr(self.lang, "plug_btn_install_add_tip"))
                    dl_btn.clicked.connect(lambda _=False, tool_obj=t: self.install_and_add_tool(tool_obj))
                    row.addWidget(dl_btn)
            else:
                ih_lbl = QLabel(tr(self.lang, "plug_badge_installed_hidden"))
                ih_lbl.setFixedHeight(26)
                ih_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                ih_lbl.setStyleSheet(not_dl_badge_style)
                row.addWidget(ih_lbl, alignment=Qt.AlignmentFlag.AlignVCenter)

                add_btn = QPushButton(tr(self.lang, "plug_btn_add_ws").replace("&", "&&"))
                add_btn.setObjectName("primaryBtn")
                add_btn.setEnabled(not is_uninst)
                add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                add_btn.setToolTip(tr(self.lang, "plug_btn_add_ws_tip"))
                add_btn.clicked.connect(lambda _=False, tool_obj=t: self.add_tool_to_workspace(tool_obj))
                row.addWidget(add_btn)

                if can_uninstall_tool_from_disk(t):
                    un_txt = tr(self.lang, "plug_btn_uninstalling" if is_uninst else "plug_btn_uninstall_pc")
                    un_btn = QPushButton(un_txt.replace("&", "&&"))
                    un_btn.setEnabled(not is_uninst and not self.updating_busy)
                    un_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                    un_btn.setToolTip(tr(self.lang, "plug_btn_uninstall_pc_tip"))
                    un_btn.clicked.connect(
                        lambda _=False, tool_obj=t: self.update_ctrl.prompt_uninstall_library_tool(tool_obj)
                    )
                    row.addWidget(un_btn)
        else:
            is_inst = bool(getattr(t, "installed", False))
            installing_ids = getattr(self, "_installing_tool_ids", set())
            uninstalling_ids = getattr(self, "_uninstalling_tool_ids", set())
            updating_ids = getattr(self, "_updating_tool_ids", set())
            is_busy_this = t.id in installing_ids
            is_uninst = t.id in uninstalling_ids
            is_upd = t.id in updating_ids

            if not is_inst:
                warn_badge_style = (
                    "background-color: #fffbeb; color: #b45309; border: 1px solid #fde68a; border-radius: 4px; padding: 2px 7px; font-size: 10px; font-weight: 700;"
                    if is_light
                    else "background-color: #291d09; color: #fbbf24; border: 1px solid #78350f; border-radius: 4px; padding: 2px 7px; font-size: 10px; font-weight: 700;"
                )
                nd_lbl = QLabel(tr(self.lang, "plug_badge_not_dl"))
                nd_lbl.setFixedHeight(26)
                nd_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                nd_lbl.setStyleSheet(warn_badge_style)
                row.addWidget(nd_lbl, alignment=Qt.AlignmentFlag.AlignVCenter)

                if t.id == "trellis":
                    dl_txt = tr(self.lang, "plug_btn_trellis_setup")
                    dl_tip = tr(self.lang, "plug_btn_trellis_setup_tip")
                elif is_manual_local_tool(t):
                    dl_txt = tr(self.lang, "plug_btn_manual_setup")
                    dl_tip = tr(self.lang, "plug_btn_manual_tip")
                else:
                    dl_txt = tr(self.lang, "plug_btn_installing" if is_busy_this else "plug_btn_install_add")
                    dl_tip = tr(self.lang, "plug_btn_install_add_tip")
                dl_btn = QPushButton(dl_txt.replace("&", "&&"))
                dl_btn.setObjectName("primaryBtn")
                dl_btn.setEnabled(not self.updating_busy and not is_busy_this and not is_uninst)
                dl_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                dl_btn.setToolTip(dl_tip)
                dl_btn.clicked.connect(lambda _=False, tool_obj=t: self.install_and_add_tool(tool_obj))
                row.addWidget(dl_btn)
            else:
                ws_lbl = QLabel(tr(self.lang, "plug_badge_in_ws"))
                ws_lbl.setFixedHeight(26)
                ws_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                ws_lbl.setStyleSheet(ws_badge_style)
                row.addWidget(ws_lbl, alignment=Qt.AlignmentFlag.AlignVCenter)

                if t.has_update:
                    upd_one = QPushButton(tr(self.lang, "plug_btn_update"))
                    upd_one.setObjectName("warnBtn")
                    upd_one.setEnabled(not is_uninst and not is_upd and not self.updating_busy)
                    upd_one.setCursor(Qt.CursorShape.PointingHandCursor)
                    upd_one.clicked.connect(
                        lambda _=False, tool_obj=t: self.update_ctrl.run_batch_update([tool_obj], install_if_missing=True)
                    )
                    row.addWidget(upd_one)

            rem_txt = tr(self.lang, "plug_btn_uninstalling" if is_uninst else "plug_btn_remove_ws")
            rem_btn = QPushButton(rem_txt)
            rem_btn.setEnabled(not is_uninst and not is_upd and not is_busy_this)
            rem_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            rem_btn.setToolTip(tr(self.lang, "plug_btn_remove_ws_tip"))
            rem_btn.clicked.connect(
                lambda _=False, tool_obj=t: self.update_ctrl.prompt_remove_or_uninstall_tool(tool_obj)
            )
            row.addWidget(rem_btn)

        return card

    def clear_plugin_card_cache(self) -> None:
        """Purge all cached plugin QFrames when self.tools is rebuilt (e.g. state import)."""
        cache = getattr(self, "_plugin_card_cache", None)
        if not isinstance(cache, dict):
            return
        if hasattr(self, "plugins_lay"):
            while self.plugins_lay.count():
                item = self.plugins_lay.takeAt(0)
                w = item.widget()
                if w is not None:
                    w.hide()
                    w.deleteLater()
        for _sig, old_w in list(cache.values()):
            old_w.hide()
            old_w.deleteLater()
        cache.clear()
        self._plugins_cards_dirty = True

    def _refresh_plugins_tab(self, *_args: Any, lazy: bool = False, force_cards: bool = False) -> None:
        if not hasattr(self, "plugins_lay"):
            return
        should_build = bool(force_cards or not lazy or (hasattr(self, "tabs") and self.tabs.currentIndex() == 1))
        if not should_build:
            self._plugins_cards_dirty = True
            self._refresh_plugins_tab_inner(build_cards=False)
            return
        host_w = getattr(self, "plugins_host", None)
        if host_w is not None:
            host_w.setUpdatesEnabled(False)
        try:
            self._plugins_cards_dirty = False
            self._refresh_plugins_tab_inner(build_cards=True)
        finally:
            if host_w is not None:
                host_w.setUpdatesEnabled(True)

    def _refresh_plugins_tab_inner(self, *, build_cards: bool = True) -> None:

        # Keep multi-select status checkbox counts fresh without re-triggering signal recursion
        ws_cnt, _hidden_cnt, lib_cnt = self._update_plugin_status_menu_labels()

        upd_count = sum(1 for t in self.tools if getattr(t, "in_workspace", True) and t.has_update)
        self.btn_plugins_update_all.setText(tr(self.lang, "plug_upd_avail", n=upd_count))
        self.btn_plugins_update_all.setEnabled(upd_count > 0 and not self.updating_busy)

        filtered = self._filtered_plugin_tools()
        is_light = self.meta.get("theme", "dark") == "light"
        muted_col = "#64748b" if is_light else "#94a3b8"
        tag_f = str(self.plug_tag_cmb.currentData() or "ALL")
        self.plug_tag_cmb.setStyleSheet(active_tag_combo_qss(tag_f, is_light=is_light))

        cache: dict[str, tuple[tuple[Any, ...], QFrame]] = getattr(self, "_plugin_card_cache", None)
        if cache is None:
            cache = {}
            self._plugin_card_cache = cache

        cur_lang_theme = (self.lang, is_light)
        if getattr(self, "_plugin_cache_lang_theme", None) != cur_lang_theme:
            while self.plugins_lay.count():
                self.plugins_lay.takeAt(0)
            for _sig, old_w in list(cache.values()):
                old_w.hide()
                old_w.deleteLater()
            cache.clear()
            self._plugin_cache_lang_theme = cur_lang_theme

        valid_ids = {t.id for t in self.tools}
        for stale_id in [tid for tid in cache if tid not in valid_ids]:
            _sig, stale_w = cache.pop(stale_id)
            self.plugins_lay.removeWidget(stale_w)
            stale_w.hide()
            stale_w.deleteLater()

        if not self.checking_plugins_busy:
            base_txt = tr(
                self.lang,
                "plug_banner_library",
                shown=len(filtered),
                tot=len(self.tools),
                ws=ws_cnt,
                lib=lib_cnt,
            )
            if upd_count > 0:
                upd_txt = tr(self.lang, "plug_banner_updates", n=upd_count)
                self.plugins_banner_lbl.setText(f"{base_txt}  |  {upd_txt}")
                self.plugins_banner_lbl.setStyleSheet("color: #f59e0b; font-weight: 600;")
            else:
                self.plugins_banner_lbl.setText(base_txt)
                self.plugins_banner_lbl.setStyleSheet(f"color: {muted_col}; font-weight: 600;")

        if not build_cards:
            return

        cached_widgets = {w for _sig, w in cache.values()}

        while self.plugins_lay.count():
            item = self.plugins_lay.takeAt(0)
            w = item.widget()
            if w is not None and w not in cached_widgets:
                w.hide()
                w.deleteLater()

        filtered_ids = {t.id for t in filtered}
        for tid, (_sig, cw) in cache.items():
            if tid not in filtered_ids:
                cw.hide()

        cat_pill_style = (
            "background-color: #eff6ff; color: #1d4ed8; border: 1px solid #bfdbfe; border-radius: 4px; padding: 1px 6px; font-size: 10px; font-weight: 600;"
            if is_light
            else "background-color: #132036; color: #93c5fd; border: 1px solid #1e3a5f; border-radius: 4px; padding: 1px 6px; font-size: 10px; font-weight: 600;"
        )
        kind_pill_style = (
            "background-color: #e2e8f0; color: #475569; border-radius: 4px; padding: 1px 6px; font-size: 10px; font-weight: 600;"
            if is_light
            else "background-color: #1a2434; color: #94a3b8; border: 1px solid #263549; border-radius: 4px; padding: 1px 6px; font-size: 10px; font-weight: 600;"
        )
        ws_badge_style = (
            "background-color: #ecfdf5; color: #047857; border: 1px solid #a7f3d0; border-radius: 4px; padding: 2px 7px; font-size: 10px; font-weight: 700;"
            if is_light
            else "background-color: #0d281e; color: #6ee7b7; border: 1px solid #14533c; border-radius: 4px; padding: 2px 7px; font-size: 10px; font-weight: 700;"
        )
        not_dl_badge_style = (
            "background-color: #f1f5f9; color: #64748b; border: 1px solid #cbd5e1; border-radius: 4px; padding: 2px 7px; font-size: 10px; font-weight: 600;"
            if is_light
            else "background-color: #141c28; color: #94a3b8; border: 1px solid #263549; border-radius: 4px; padding: 2px 7px; font-size: 10px; font-weight: 600;"
        )

        if not filtered:
            empty_card = QFrame(getattr(self, "plugins_host", None))
            empty_card.setObjectName("card")
            e_lay = QVBoxLayout(empty_card)
            e_lay.setContentsMargins(16, 22, 16, 22)
            e_lbl = QLabel(tr(self.lang, "plug_empty_match"))
            e_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            e_lbl.setStyleSheet(f"color: {muted_col};")
            e_lay.addWidget(e_lbl)
            self.plugins_lay.addWidget(empty_card)
            self.plugins_lay.addStretch()
            return

        installing_ids = getattr(self, "_installing_tool_ids", set())
        uninstalling_ids = getattr(self, "_uninstalling_tool_ids", set())
        updating_ids = getattr(self, "_updating_tool_ids", set())
        vault_locked = self.vault.is_locked()

        for t in filtered:
            has_secret = bool(self.vault.has_secret(t.vault_key_name)) if t.vault_key_name else False
            sig = (
                self.lang,
                is_light,
                tag_f if (tag_f != "ALL" and tag_f in t.tags[:3]) else "",
                t.name,
                t.kind,
                getattr(t, "category", "coding_dev"),
                t.schema_tokens,
                t.version,
                t.latest_version,
                bool(t.has_update),
                bool(getattr(t, "in_workspace", True)),
                bool(getattr(t, "installed", False)),
                getattr(t, "auth_mode", "key"),
                has_secret,
                vault_locked if t.vault_key_name else False,
                t.release_notes_url,
                t.install_cmd,
                tuple(t.tags[:3]),
                bool(self.updating_busy),
                t.id in installing_ids,
                t.id in uninstalling_ids,
                t.id in updating_ids,
            )
            cached = cache.get(t.id)
            if cached is not None and cached[0] == sig:
                card = cached[1]
            else:
                if cached is not None:
                    cached[1].hide()
                    cached[1].deleteLater()
                card = self._build_plugin_card(
                    t,
                    is_light=is_light,
                    muted_col=muted_col,
                    tag_f=tag_f,
                    cat_pill_style=cat_pill_style,
                    kind_pill_style=kind_pill_style,
                    ws_badge_style=ws_badge_style,
                    not_dl_badge_style=not_dl_badge_style,
                )
                cache[t.id] = (sig, card)
            self.plugins_lay.addWidget(card)
            card.show()
        self.plugins_lay.addStretch()
