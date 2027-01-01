"""Per-tool technical settings dialog with mode selector, real CLI options, API key shortcut, and reset."""
from __future__ import annotations

import threading
from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ...catalog import (
    ToolSpec,
    get_default_tool_spec,
    localized_option_text,
    localized_tool_modes,
    localized_tool_text,
)
from ...environment import (
    OFFICIAL_URLS,
    WINGET_IDS,
    install_winget_package,
    is_winget_available,
)
from ...i18n import tr
from ...oauth import check_cli_oauth_ready, get_oauth_spec, launch_browser_oauth_flow, supports_oauth
from ...security import auto_vault_key_for_tool, contains_embedded_secret, resolve_executable_no_cwd
from ..widgets import create_option_help_badge
from ..workers import safe_emit

if TYPE_CHECKING:
    from ..main_window import MainWindow


class ToolGearDialog(QDialog):
    """Configure a tool's active mode, parameter, real CLI options, API key shortcut, and defaults."""

    _oauth_probe_done = Signal(int, bool)
    _oauth_url_ready = Signal(str)
    _oauth_err_ready = Signal(str)
    _oauth_cli_install_done = Signal(bool, str)
    _gpu_vram_ready = Signal(int)

    def __init__(
        self,
        parent: "MainWindow",
        tool: ToolSpec,
        scope_display: str,
    ) -> None:
        super().__init__(parent)
        self.main_win = parent
        self.tool = tool
        self.vault = parent.vault
        self.lang = parent.lang
        self.reset_requested = False
        self._oauth_probe_gen = 0
        self._oauth_cli_installing = False
        self._oauth_probe_done.connect(self._on_oauth_probe_done)
        self._oauth_url_ready.connect(self._on_oauth_url_ready)
        self._oauth_err_ready.connect(self._on_oauth_err_ready)
        self._oauth_cli_install_done.connect(self._on_oauth_cli_install_done)
        self._gpu_vram_mb = int(getattr(parent, "_gpu_total_mb", 0) or 0)
        self._gpu_vram_ready.connect(self._on_gpu_vram_ready)
        self.setWindowTitle(tr(self.lang, "gear_title", name=tool.name))
        self.setMinimumWidth(620)
        self.resize(650, 460)

        lay = QVBoxLayout(self)
        lay.setSpacing(10)

        loc_card = QFrame()
        loc_card.setObjectName("card")
        loc_lay = QVBoxLayout(loc_card)
        loc_lay.setContentsMargins(12, 8, 12, 8)
        loc_lay.addWidget(QLabel(f"<b>{tr(self.lang, 'gear_scope_lbl')}</b> {scope_display}"))
        if tool.live_location_detail:
            det = QLabel(f"<span style='color:#94a3b8; font-size:11px;'>{tool.live_location_detail}</span>")
            det.setWordWrap(True)
            loc_lay.addWidget(det)
        lay.addWidget(loc_card)

        self.mode_cmb: QComboBox | None = None
        self._trellis_res_warn_lbl: QLabel | None = None
        modes_loc = localized_tool_modes(tool, self.lang)
        if len(modes_loc) > 1:
            m_card = QFrame()
            m_card.setObjectName("card")
            m_outer = QVBoxLayout(m_card)
            m_outer.setContentsMargins(12, 8, 12, 8)
            m_outer.setSpacing(4)
            m_lay = QHBoxLayout()
            m_lay.setSpacing(10)
            mode_lbl_key = "gear_trellis_res_lbl" if tool.id == "trellis" else "gear_mode_lbl"
            m_lay.addWidget(QLabel(f"<b>{tr(self.lang, mode_lbl_key)}</b>"))
            self.mode_cmb = QComboBox()
            self.mode_cmb.addItems(modes_loc)
            self.mode_cmb.setCurrentIndex(max(0, min(tool.mode_index, len(modes_loc) - 1)))
            self.mode_cmb.setMinimumWidth(260 if tool.id == "trellis" else 220)
            m_lay.addWidget(self.mode_cmb)
            m_lay.addStretch()
            m_outer.addLayout(m_lay)
            if tool.id == "trellis":
                self._trellis_res_warn_lbl = QLabel("")
                self._trellis_res_warn_lbl.setWordWrap(True)
                self._trellis_res_warn_lbl.setStyleSheet("color: #f59e0b; font-size: 11px; font-weight: 600;")
                self.mode_cmb.currentIndexChanged.connect(lambda _idx: self._update_trellis_res_warning())
                m_outer.addWidget(self._trellis_res_warn_lbl)
                self._update_trellis_res_warning()
                if self._gpu_vram_mb <= 0 and getattr(parent, "sync_live_environment", True):
                    def _detect_vram() -> None:
                        from ...trellis_installer import detect_gpu_hardware

                        hw = detect_gpu_hardware()
                        if hw.vram_mb > 0:
                            safe_emit(self._gpu_vram_ready, int(hw.vram_mb))

                    threading.Thread(target=_detect_vram, daemon=True).start()
            lay.addWidget(m_card)

        self.opt_help_card = QFrame()
        self.opt_help_card.setObjectName("bannerInfo")
        oh_lay = QVBoxLayout(self.opt_help_card)
        oh_lay.setContentsMargins(12, 8, 12, 8)
        oh_lay.setSpacing(4)
        self.opt_help_title = QLabel(f"<b>{tr(self.lang, 'gear_help_hdr')}</b>")
        self.opt_help_body = QLabel("")
        self.opt_help_body.setWordWrap(True)
        self.opt_help_body.setStyleSheet("font-size: 11px;")
        oh_lay.addWidget(self.opt_help_title)
        oh_lay.addWidget(self.opt_help_body)

        param_lbl = localized_tool_text(tool, "param_label", self.lang)
        param_help = localized_tool_text(tool, "param_help", self.lang)
        if param_lbl:
            p_card = QFrame()
            p_card.setObjectName("card")
            p_lay = QVBoxLayout(p_card)
            p_lay.setContentsMargins(12, 8, 12, 8)
            p_hdr = QHBoxLayout()
            p_hdr.setSpacing(6)
            p_hdr.addWidget(QLabel(f"<b>{param_lbl}</b>"))
            if param_help:
                p_hdr.addWidget(
                    create_option_help_badge(
                        param_help,
                        lambda lbl=param_lbl, h=param_help: self._show_option_help(lbl, h),
                    )
                )
            p_hdr.addStretch()
            p_lay.addLayout(p_hdr)
            self.param_inp = QLineEdit(tool.param_value)
            if param_help:
                self.param_inp.setToolTip(param_help)
            p_lay.addWidget(self.param_inp)
            lay.addWidget(p_card)
        else:
            self.param_inp = None

        self.auth_cmb: QComboBox | None = None
        self._oauth_status_lbl: QLabel | None = None
        self._oauth_btn: QPushButton | None = None
        self._oauth_install_cli_btn: QPushButton | None = None
        self._oauth_spec = get_oauth_spec(tool.id) if supports_oauth(tool.id) else None
        if self._oauth_spec is not None:
            a_card = QFrame()
            a_card.setObjectName("card")
            a_outer = QVBoxLayout(a_card)
            a_outer.setContentsMargins(12, 8, 12, 8)
            a_outer.setSpacing(6)

            a_top = QHBoxLayout()
            a_top.setSpacing(8)
            a_top.addWidget(QLabel(f"<b>{tr(self.lang, 'gear_auth_lbl')}</b>"))
            self.auth_cmb = QComboBox()
            if tool.vault_key_name:
                self.auth_cmb.addItem(tr(self.lang, "gear_auth_mode_key"), "key")
            self.auth_cmb.addItem(
                tr(self.lang, "gear_auth_mode_oauth", provider=self._oauth_spec.provider_label),
                "oauth",
            )
            cur_auth = getattr(tool, "auth_mode", "key")
            if not tool.vault_key_name:
                cur_auth = "oauth"
            idx_a = self.auth_cmb.findData(cur_auth)
            self.auth_cmb.setCurrentIndex(max(0, idx_a))
            self.auth_cmb.setMinimumWidth(240)
            self.auth_cmb.currentIndexChanged.connect(lambda _idx: self._refresh_auth_ui())
            a_top.addWidget(self.auth_cmb)
            a_top.addStretch()

            self._oauth_install_cli_btn = QPushButton("")
            self._oauth_install_cli_btn.setObjectName("warnBtn")
            self._oauth_install_cli_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._oauth_install_cli_btn.clicked.connect(self._handle_install_oauth_cli)
            self._oauth_install_cli_btn.hide()
            a_top.addWidget(self._oauth_install_cli_btn)

            self._oauth_btn = QPushButton(tr(self.lang, "gear_oauth_btn"))
            self._oauth_btn.setObjectName("primaryBtn")
            self._oauth_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._oauth_btn.clicked.connect(self._handle_oauth_login)
            a_top.addWidget(self._oauth_btn)
            a_outer.addLayout(a_top)

            self._oauth_status_lbl = QLabel("")
            self._oauth_status_lbl.setWordWrap(True)
            self._oauth_status_lbl.setOpenExternalLinks(True)
            self._oauth_status_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
            self._oauth_status_lbl.setStyleSheet("font-size: 11px;")
            a_outer.addWidget(self._oauth_status_lbl)
            lay.addWidget(a_card)

        self._vault_card: QFrame | None = None
        self._key_status_lbl: QLabel | None = None
        if tool.vault_key_name:
            v_card = QFrame()
            v_card.setObjectName("card")
            v_outer = QVBoxLayout(v_card)
            v_outer.setContentsMargins(12, 8, 12, 8)
            v_outer.setSpacing(6)
            v_lay = QHBoxLayout()
            v_lay.setSpacing(8)
            self._key_status_lbl = QLabel()
            v_lay.addWidget(self._key_status_lbl, stretch=1)
            btn_set_key = QPushButton(tr(self.lang, "gear_set_key_btn"))
            btn_set_key.clicked.connect(self._open_api_keys)
            v_lay.addWidget(btn_set_key)
            v_outer.addLayout(v_lay)
            vk_desc = localized_tool_text(tool, "vault_key_desc", self.lang)
            if vk_desc:
                vk_guide = QLabel(vk_desc)
                vk_guide.setWordWrap(True)
                vk_guide.setStyleSheet("color:#94a3b8; font-size:11px;")
                v_outer.addWidget(vk_guide)
            if tool.id == "blockbench_mcp":
                btn_bb_plug = QPushButton(
                    "Eklenti Dosyasını Aç (blockbench_mcp.js)"
                    if self.lang == "tr"
                    else "Open Plugin File (blockbench_mcp.js)"
                )
                btn_bb_plug.clicked.connect(
                    lambda: self.main_win.host_ctrl.handle_host_dep_action({"action": "reveal_blockbench_plugin"})
                )
                v_outer.addWidget(btn_bb_plug, alignment=Qt.AlignmentFlag.AlignLeft)
            lay.addWidget(v_card)
            self._vault_card = v_card
            self._refresh_key_status()

        if self._oauth_spec is not None:
            self._refresh_auth_ui()

        if tool.id == "trellis":
            from ...trellis_installer import detect_installed_trellis_info

            tr_card = QFrame()
            tr_card.setObjectName("card")
            tr_lay = QHBoxLayout(tr_card)
            tr_lay.setContentsMargins(12, 8, 12, 8)
            tr_meta = detect_installed_trellis_info(tool.param_value)
            tier_tag = str(tr_meta.get("tier") or "").upper()
            bk_tag = str(tr_meta.get("backend") or "").upper()
            mod_gb = tr_meta.get("models_gb")
            if tier_tag and mod_gb:
                tr_txt = tr(self.lang, "gear_trellis_tier_cur_gb", tier=tier_tag, backend=bk_tag or "GPU", gb=f"{float(mod_gb):.1f}")
            elif tier_tag:
                tr_txt = tr(self.lang, "gear_trellis_tier_cur", tier=tier_tag, backend=bk_tag or "GPU")
            else:
                tr_txt = tr(self.lang, "gear_trellis_tier_none")
            self._trellis_tier_lbl = QLabel(tr_txt)
            self._trellis_tier_lbl.setWordWrap(True)
            tr_lay.addWidget(self._trellis_tier_lbl, stretch=1)
            btn_tr_mgr = QPushButton(tr(self.lang, "gear_trellis_manage_btn"))
            btn_tr_mgr.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_tr_mgr.clicked.connect(self._open_trellis_manager)
            tr_lay.addWidget(btn_tr_mgr)
            lay.addWidget(tr_card)

        self.opt_checks: dict[str, QCheckBox] = {}
        if tool.options:
            opt_card = QFrame()
            opt_card.setObjectName("card")
            opt_lay = QVBoxLayout(opt_card)
            opt_lay.setContentsMargins(12, 10, 12, 10)
            opt_lay.setSpacing(6)
            opt_lay.addWidget(
                QLabel(
                    f"<b>{tr(self.lang, 'gear_opts_hdr')}</b>  "
                    f"<span style='color:#94a3b8; font-size:11px;'>({tr(self.lang, 'gear_opts_hint')})</span>"
                )
            )
            for opt in tool.options:
                o_lbl, o_help = localized_option_text(tool.id, opt, self.lang)
                row_w = QWidget()
                row_w.setObjectName("cellBox")
                r_lay = QHBoxLayout(row_w)
                r_lay.setContentsMargins(2, 2, 2, 2)
                r_lay.setSpacing(8)

                cb = QCheckBox(o_lbl)
                cb.setChecked(opt.enabled)
                cb.setCursor(Qt.CursorShape.PointingHandCursor)
                if o_help:
                    cb.setToolTip(o_help)
                cb.installEventFilter(self)
                cb.setProperty("opt_title", o_lbl)
                cb.setProperty("opt_help", o_help)
                self.opt_checks[opt.key] = cb
                r_lay.addWidget(cb)

                if o_help:
                    info_btn = create_option_help_badge(
                        o_help,
                        lambda lbl=o_lbl, h=o_help: self._show_option_help(lbl, h),
                    )
                    r_lay.addWidget(info_btn)
                r_lay.addStretch()
                opt_lay.addWidget(row_w)
            lay.addWidget(opt_card)

        lay.addWidget(self.opt_help_card)

        if tool.options:
            first_lbl, first_help = localized_option_text(tool.id, tool.options[0], self.lang)
            self._show_option_help(first_lbl, first_help)
        elif param_lbl and param_help:
            self._show_option_help(param_lbl, param_help)
        else:
            self.opt_help_card.hide()

        lay.addStretch()

        bot = QHBoxLayout()
        self.btn_reset = QPushButton(tr(self.lang, "btn_reset_defaults"))
        self.btn_reset.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_reset.clicked.connect(self._reset_to_defaults)

        btn_cancel = QPushButton(tr(self.lang, "btn_cancel"))
        btn_save = QPushButton(tr(self.lang, "btn_save"))
        btn_save.setObjectName("primaryBtn")

        btn_cancel.clicked.connect(self.reject)
        btn_save.clicked.connect(self._save)

        bot.addWidget(self.btn_reset)
        bot.addStretch()
        bot.addWidget(btn_cancel)
        bot.addWidget(btn_save)
        lay.addLayout(bot)

    def _on_gpu_vram_ready(self, vram_mb: int) -> None:
        self._gpu_vram_mb = max(0, int(vram_mb or 0))
        if hasattr(self.main_win, "_gpu_total_mb") and self._gpu_vram_mb > 0:
            self.main_win._gpu_total_mb = self._gpu_vram_mb
        self._update_trellis_res_warning()

    def _update_trellis_res_warning(self) -> None:
        if self._trellis_res_warn_lbl is None or self.mode_cmb is None:
            return
        from ...trellis_installer import TRELLIS_TIERS_BY_ID

        idx = self.mode_cmb.currentIndex()
        tier_for_idx = {0: (512, "q4"), 1: (1024, "q8"), 2: (1536, "f16")}
        res_px, tier_key = tier_for_idx.get(idx, (1024, "q8"))
        req_gb = TRELLIS_TIERS_BY_ID[tier_key].vram_min_gb if tier_key in TRELLIS_TIERS_BY_ID else 12
        if self._gpu_vram_mb > 0:
            have_gb = self._gpu_vram_mb / 1024.0
            if have_gb + 0.8 < req_gb:
                self._trellis_res_warn_lbl.setText(
                    tr(self.lang, "gear_trellis_res_vram_warn", res=res_px, req=req_gb, have=f"{have_gb:.1f}")
                )
                self._trellis_res_warn_lbl.show()
            else:
                self._trellis_res_warn_lbl.hide()
            return
        if idx == 2:
            self._trellis_res_warn_lbl.setText(tr(self.lang, "gear_trellis_res_1536_warn"))
            self._trellis_res_warn_lbl.show()
        else:
            self._trellis_res_warn_lbl.hide()

    def _open_trellis_manager(self) -> None:
        if hasattr(self.main_win, "open_trellis_installer") and self.main_win.open_trellis_installer(self.tool):
            if self.param_inp is not None:
                self.param_inp.setText(self.tool.param_value)
            from ...trellis_installer import detect_installed_trellis_info

            tr_meta = detect_installed_trellis_info(self.tool.param_value)
            tier_tag = str(tr_meta.get("tier") or "").upper()
            bk_tag = str(tr_meta.get("backend") or "").upper()
            mod_gb = tr_meta.get("models_gb")
            if hasattr(self, "_trellis_tier_lbl"):
                if tier_tag and mod_gb:
                    txt = tr(self.lang, "gear_trellis_tier_cur_gb", tier=tier_tag, backend=bk_tag or "GPU", gb=f"{float(mod_gb):.1f}")
                elif tier_tag:
                    txt = tr(self.lang, "gear_trellis_tier_cur", tier=tier_tag, backend=bk_tag or "GPU")
                else:
                    txt = tr(self.lang, "gear_trellis_tier_none")
                self._trellis_tier_lbl.setText(txt)

    def _selected_auth_mode(self) -> str:
        if self.auth_cmb is not None:
            return str(self.auth_cmb.currentData() or "key")
        return getattr(self.tool, "auth_mode", "key")

    def _refresh_auth_ui(self) -> None:
        is_oauth = self._selected_auth_mode() == "oauth" and self._oauth_spec is not None
        if self._vault_card is not None:
            self._vault_card.setVisible(not is_oauth)
        if self._oauth_btn is not None:
            self._oauth_btn.setVisible(is_oauth)
        if self._oauth_install_cli_btn is not None:
            self._oauth_install_cli_btn.setVisible(False)
        if self._oauth_status_lbl is not None:
            self._oauth_status_lbl.setVisible(is_oauth)
            if is_oauth and self._oauth_spec is not None:
                if not getattr(self.main_win, "sync_live_environment", True):
                    key_lbl = "gear_oauth_remote_ready" if self._oauth_spec.kind == "remote_mcp" else "gear_oauth_cli_missing"
                    col_lbl = "#38bdf8" if self._oauth_spec.kind == "remote_mcp" else "#f59e0b"
                    txt = tr(self.lang, key_lbl)
                    self._oauth_status_lbl.setText(f"<span style='color:{col_lbl}; font-weight:600;'>{txt}</span>")
                else:
                    self._oauth_probe_gen += 1
                    cur_gen = self._oauth_probe_gen
                    tid_snap = self.tool.id
                    wait_txt = tr(self.lang, "st_scanning")
                    self._oauth_status_lbl.setText(f"<span style='color:#94a3b8; font-weight:600;'>{wait_txt}</span>")

                    def _probe() -> None:
                        ok_cli = check_cli_oauth_ready(tid_snap)
                        safe_emit(self._oauth_probe_done, cur_gen, ok_cli)

                    threading.Thread(target=_probe, daemon=True).start()

    def _on_oauth_probe_done(self, gen: int, cli_ok: bool) -> None:
        if gen != self._oauth_probe_gen or self._oauth_status_lbl is None or self._oauth_spec is None:
            return
        cli_bin = self._oauth_spec.cli_binary
        missing_cli_bin = bool(
            self._oauth_spec.kind == "cli_login"
            and cli_bin in WINGET_IDS
            and not resolve_executable_no_cwd(cli_bin)
        )
        if self._oauth_install_cli_btn is not None:
            can_wg = missing_cli_bin and is_winget_available()
            self._oauth_install_cli_btn.setText(tr(self.lang, "gear_oauth_btn_install_cli", cli=cli_bin))
            self._oauth_install_cli_btn.setVisible(can_wg)
            self._oauth_install_cli_btn.setEnabled(not self._oauth_cli_installing)
        if cli_ok:
            txt = tr(self.lang, "gear_oauth_cli_ok", provider=self._oauth_spec.provider_label)
            col = "#10b981"
        elif self._oauth_spec.kind == "remote_mcp":
            txt = tr(self.lang, "gear_oauth_remote_ready")
            col = "#38bdf8"
        elif missing_cli_bin:
            txt = tr(self.lang, "gear_oauth_cli_install_needed", cli=cli_bin)
            col = "#f59e0b"
        else:
            txt = tr(self.lang, "gear_oauth_cli_missing")
            col = "#f59e0b"
        self._oauth_status_lbl.setText(f"<span style='color:{col}; font-weight:600;'>{txt}</span>")

    def _handle_install_oauth_cli(self) -> None:
        if self._oauth_cli_installing or self._oauth_spec is None:
            return
        cli_bin = self._oauth_spec.cli_binary
        wg_id = WINGET_IDS.get(cli_bin, "")
        if not wg_id:
            return
        self._oauth_cli_installing = True
        if self._oauth_install_cli_btn is not None:
            self._oauth_install_cli_btn.setEnabled(False)
        if self._oauth_btn is not None:
            self._oauth_btn.setEnabled(False)
        busy_msg = tr(self.lang, "setup_installing", name=f"{cli_bin} CLI")
        if self._oauth_status_lbl is not None:
            self._oauth_status_lbl.setText(f"<span style='color:#38bdf8; font-weight:600;'>{busy_msg}</span>")
        lang_snap = self.lang
        dl_url = OFFICIAL_URLS.get(cli_bin, "")

        def _worker() -> None:
            try:
                ok, msg = install_winget_package(wg_id, f"{cli_bin} CLI", dl_url, lang=lang_snap)
            except Exception as exc:
                ok, msg = False, str(exc)
            safe_emit(self._oauth_cli_install_done, ok, msg)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_oauth_cli_install_done(self, ok: bool, msg: str) -> None:
        self._oauth_cli_installing = False
        if self._oauth_btn is not None:
            self._oauth_btn.setEnabled(True)
        self.main_win.logs.add("INFO" if ok else "WARN", self.tool.name, msg)
        self.main_win.set_status(msg)
        self.main_win._refresh_logs_tab()
        if ok:
            self._refresh_auth_ui()
            if getattr(self.main_win, "host_ctrl", None) is not None:
                self.main_win.host_ctrl.run_env_readiness_scan()
        else:
            if self._oauth_install_cli_btn is not None:
                self._oauth_install_cli_btn.setEnabled(True)
            if self._oauth_status_lbl is not None:
                self._oauth_status_lbl.setText(f"<span style='color:#ef4444; font-weight:600;'>{msg}</span>")

    def _handle_oauth_login(self) -> None:
        if not getattr(self.main_win, "sync_live_environment", True):
            return
        ok, msg = launch_browser_oauth_flow(
            self.tool.id,
            lang=self.lang,
            on_url=lambda url: safe_emit(self._oauth_url_ready, url),
            on_error=lambda err: safe_emit(self._oauth_err_ready, err),
        )
        self.main_win.logs.add("INFO" if ok else "WARN", self.tool.name, msg)
        self.main_win.set_status(msg)
        self.main_win._refresh_logs_tab()
        if self._oauth_status_lbl is not None:
            col = "#10b981" if ok else "#ef4444"
            self._oauth_status_lbl.setText(f"<span style='color:{col}; font-weight:600;'>{msg}</span>")
            self._oauth_status_lbl.show()

    def _on_oauth_url_ready(self, auth_url: str) -> None:
        import html as _html

        if self._oauth_status_lbl is None or not auth_url:
            return
        safe_url = _html.escape(auth_url, quote=True)
        short_url = _html.escape(auth_url if len(auth_url) <= 88 else auth_url[:85] + "...")
        lbl_open = "Tarayıcı açılmazsa buraya tıklayın:" if self.lang == "tr" else "If the browser did not open, click here:"
        self._oauth_status_lbl.setText(
            f"<span style='color:#10b981; font-weight:600;'>{lbl_open}</span><br>"
            f"<a href='{safe_url}' style='color:#38bdf8;'>{short_url}</a>"
        )
        self._oauth_status_lbl.show()

    def _on_oauth_err_ready(self, err_detail: str) -> None:
        import html as _html

        if self._oauth_status_lbl is None or not err_detail:
            return
        prefix = "OAuth bağlantı hatası:" if self.lang == "tr" else "OAuth connection error:"
        safe_err = _html.escape(err_detail)
        self._oauth_status_lbl.setText(
            f"<span style='color:#ef4444; font-weight:600;'>{prefix} {safe_err}</span>"
        )
        self._oauth_status_lbl.show()
        self.main_win.logs.add("WARN", self.tool.name, f"{prefix} {err_detail}")
        self.main_win._refresh_logs_tab()

    def _refresh_key_status(self) -> None:
        if self._key_status_lbl is None:
            return
        if self.vault.is_locked() and (self.tool.vault_key_required or self.vault.has_key_entry(self.tool.vault_key_name)):
            status_txt = tr(self.lang, "st_vault_locked")
            col = "#f59e0b"
        elif self.vault.has_secret(self.tool.vault_key_name):
            status_txt = tr(self.lang, "gear_key_set")
            col = "#22c55e"
        elif self.tool.vault_key_required:
            status_txt = tr(self.lang, "gear_key_missing")
            col = "#f59e0b"
        else:
            status_txt = tr(self.lang, "gear_key_optional")
            col = "#94a3b8"
        self._key_status_lbl.setText(
            f"<b>{self.tool.vault_key_name}:</b> <span style='color:{col}; font-weight:600;'>{status_txt}</span>"
        )

    def _open_api_keys(self) -> None:
        from .settings import SettingsDialog

        self.main_win.open_settings(initial_tab=SettingsDialog.TAB_KEYS, focus_key=self.tool.vault_key_name)
        self._refresh_key_status()

    def _show_option_help(self, title: str, help_body: str) -> None:
        if not help_body:
            return
        self.opt_help_title.setText(f"<b>{title}</b>")
        self.opt_help_body.setText(help_body)
        self.opt_help_card.show()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.Enter:
            t = watched.property("opt_title")
            h = watched.property("opt_help")
            if t and h:
                self._show_option_help(str(t), str(h))
        return super().eventFilter(watched, event)

    def _reset_to_defaults(self) -> None:
        self.reset_requested = True
        default_spec = get_default_tool_spec(self.tool.id)
        if default_spec is not None:
            if self.auth_cmb is not None:
                def_auth = default_spec.auth_mode if default_spec.vault_key_name else "oauth"
                idx_a = self.auth_cmb.findData(def_auth)
                self.auth_cmb.setCurrentIndex(max(0, idx_a))
            if self.param_inp is not None:
                self.param_inp.setText(default_spec.param_value)
            if self.mode_cmb is not None and default_spec.modes:
                self.mode_cmb.setCurrentIndex(max(0, min(default_spec.mode_index, self.mode_cmb.count() - 1)))
            def_opts = {o.key: o.enabled for o in default_spec.options}
            for key, cb in self.opt_checks.items():
                cb.setChecked(def_opts.get(key, False))
        else:
            if self.auth_cmb is not None:
                self.auth_cmb.setCurrentIndex(0)
            if self.param_inp is not None:
                self.param_inp.setText("")
            if self.mode_cmb is not None:
                self.mode_cmb.setCurrentIndex(0)
            for cb in self.opt_checks.values():
                cb.setChecked(False)
        self._show_option_help(tr(self.lang, "btn_reset_defaults"), tr(self.lang, "gear_reset_loaded"))

    def _save(self) -> None:
        if self.param_inp is not None:
            raw_pv = self.param_inp.text().strip()
            if contains_embedded_secret(raw_pv):
                vk = self.tool.vault_key_name or auto_vault_key_for_tool(self.tool.id)
                if self.vault.is_locked():
                    QMessageBox.warning(
                        self,
                        tr(self.lang, "st_vault_locked"),
                        tr(self.lang, "gear_vault_locked_save"),
                    )
                    return
                self.tool.vault_key_name = vk
                self.vault.set_secret(vk, raw_pv)
                self.tool.param_value = ""
            else:
                self.tool.param_value = raw_pv
            if self.tool.port and self.tool.param_value.isdigit():
                p_val = int(self.tool.param_value)
                if 1 <= p_val <= 65535:
                    old_port = int(self.tool.port)
                    self.tool.port = p_val
                    if self.tool.health_url and f":{old_port}" in self.tool.health_url:
                        self.tool.health_url = self.tool.health_url.replace(f":{old_port}", f":{p_val}", 1)
        if self.auth_cmb is not None:
            self.tool.auth_mode = self._selected_auth_mode()
        if self.mode_cmb is not None:
            self.tool.mode_index = self.mode_cmb.currentIndex()
        for opt in self.tool.options:
            opt.enabled = self.opt_checks[opt.key].isChecked()
        if self.reset_requested:
            default_spec = get_default_tool_spec(self.tool.id)
            if default_spec is not None:
                if self.tool.scope_selectable:
                    self.tool.project_scope = default_spec.project_scope
                self.tool.clients = dict(default_spec.clients)
                if self.param_inp is None and default_spec.port is not None:
                    self.tool.port = default_spec.port
        self.accept()
