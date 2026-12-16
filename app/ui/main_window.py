"""Thin MainWindow orchestrator for AIconomy (modular controllers, mixins, adaptive sleep, EN & TR)."""
from __future__ import annotations

import pathlib
import threading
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
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..auto_heal import HealPlan
from ..catalog import (
    AI_CLIENTS,
    DEFAULT_ACTIVE_BLENDER_SKILLS,
    ToolSpec,
    build_default_catalog,
    get_default_tool_spec,
)
from ..duplicate_detector import DuplicateScanReport
from ..environment import EnvironmentSnapshot
from ..i18n import SUPPORTED_LANGUAGES, normalize_language, tr
from ..mcp_config import detect_installed_ai_clients
from ..oauth import supports_oauth
from ..plugins import PluginCheckResult
from ..processes import resolve_disk_location
from ..storage import (
    LOG_DB_FILENAME,
    STATE_FILENAME,
    VAULT_FILENAME,
    LogDatabase,
    StateStore,
    WindowsDpapiVault,
    migrate_legacy_data_files,
)
from ..updater import UpdateCheckResult, get_current_app_version
from .controllers import HealthController, HostController, RuntimeController, UpdateController
from .dialogs import (
    BlenderSkillsDialog,
    DiagnosticsDialog,
    SettingsDialog,
    SkillPackDialog,
    TokenBreakdownDialog,
    ToolGearDialog,
)
from .icons import icon_color, make_icon
from .mixins import ProfilesMixin, TrayUpdaterMixin
from .tabs import LogsTabMixin, PluginsTabMixin, ToolsTabMixin
from .theme import MinimalStyle, create_app_icon, get_stylesheet
from .workers import WorkerBridge


class MainWindow(ToolsTabMixin, PluginsTabMixin, LogsTabMixin, ProfilesMixin, TrayUpdaterMixin, QMainWindow):
    """Thin desktop window orchestrator delegating business flows to modular controllers."""

    def __init__(
        self,
        data_dir: pathlib.Path,
        sync_live_environment: bool = True,
        progress_cb: Any = None,
        on_startup_ready: Any = None,
    ) -> None:
        super().__init__()
        self.data_dir = data_dir
        self.sync_live_environment = sync_live_environment
        self._startup_progress_cb = progress_cb
        self._on_startup_ready = on_startup_ready
        self._startup_ready_fired = False

        def _report_init(pct: int, step_key: str, det_key: str = "", **fmt: Any) -> None:
            if callable(self._startup_progress_cb):
                eff_l = getattr(self, "lang", normalize_language(""))
                self._startup_progress_cb(
                    pct,
                    tr(eff_l, step_key, **fmt),
                    tr(eff_l, det_key, **fmt) if det_key else "",
                )

        _report_init(12, "splash_step_vault", "splash_det_vault")
        migrate_legacy_data_files(self.data_dir)

        self.vault = WindowsDpapiVault(self.data_dir / VAULT_FILENAME)
        self.logs = LogDatabase(self.data_dir / LOG_DB_FILENAME, vault=self.vault)
        self.store = StateStore(self.data_dir / STATE_FILENAME, vault=self.vault)

        self.tools: list[ToolSpec] = build_default_catalog(data_dir=self.data_dir)
        self.default_ids: set[str] = {t.id for t in self.tools}
        self.active_skills, self.meta = self.store.load_into(self.tools, vault=self.vault)
        self.lang = normalize_language(str(self.meta.get("lang") or ""))
        self.meta["lang"] = self.lang
        _report_init(26, "splash_step_catalog", "splash_det_catalog", n=len(self.tools))

        _report_init(38, "splash_step_clients", "splash_det_clients")
        self.installed_clients: set[str] = detect_installed_ai_clients()

        self.sort_key = str(self.meta.get("sort_key", "enabled"))
        if self.sort_key not in ("name", "project", "ping", "enabled"):
            self.sort_key = "enabled"
        self.sort_desc = bool(self.meta.get("sort_desc", True))
        self.seconds_left = 30
        self._tray_sleep_ticks = 0
        self._no_client_seconds = 0
        self._live_watch_busy = False
        self.last_detected_apps = {"unity": False, "blender": False, "trellis_server": False}
        self.tray_notified = False
        self.force_quit = False
        self._has_nvidia_gpu = False
        self._gpu_total_mb = 0

        # Modular controllers (single-responsibility, unit-testable)
        self.runtime_ctrl = RuntimeController(self)
        self.health_ctrl = HealthController(self)
        self.update_ctrl = UpdateController(self)
        self.host_ctrl = HostController(self)

        self.bridge = WorkerBridge()
        self.bridge.health_done.connect(self._on_health_results)
        self.bridge.plugin_check_done.connect(self._on_plugin_check_done)
        self.bridge.update_progress.connect(self._on_update_progress)
        self.bridge.update_item_done.connect(self._on_update_item_done)
        self.bridge.update_all_done.connect(self._on_update_all_done)
        self.bridge.app_check_done.connect(self._on_bg_app_check_done)
        self.bridge.vram_done.connect(self._on_vram_done)
        self.bridge.dcc_done.connect(self._on_dcc_done)
        self.bridge.port_kill_done.connect(self._on_port_kill_done)
        self.bridge.runtime_transition_done.connect(self._on_runtime_transition_done)
        self.bridge.lib_install_progress.connect(self._on_lib_install_progress)
        self.bridge.lib_install_item_done.connect(self._on_lib_install_item_done)
        self.bridge.lib_install_all_done.connect(self._on_lib_install_all_done)
        self.bridge.lib_uninstall_done.connect(self._on_lib_uninstall_done)
        self.bridge.schema_measure_done.connect(self._on_bg_schema_measure_done)
        self.bridge.auto_heal_done.connect(self._on_auto_heal_done)
        self.bridge.remote_catalog_done.connect(self._on_remote_catalog_done)
        self.bridge.sync_configs_done.connect(self._on_sync_configs_done)
        self.bridge.env_scan_done.connect(self._on_bg_env_scan_done)
        self.bridge.setup_action_done.connect(self._on_bg_setup_action_done)
        self.bridge.dup_scan_done.connect(self._on_duplicate_scan_done)

        self._installing_tool_ids: set[str] = set()
        self._uninstalling_tool_ids: set[str] = set()
        self._updating_tool_ids: set[str] = set()
        self._heal_busy = False
        self._remote_catalog_busy = False
        self._env_scan_busy = False
        self._setup_action_busy = False
        self._dup_scan_busy = False
        self._latest_dup_report: DuplicateScanReport | None = None
        self._env_snapshot: EnvironmentSnapshot | None = None
        self._pending_retry_install_tool_id: str = ""

        self.runtime_started = False
        self._runtime_state = "probing"  # probing | stopped | starting | running | stopping
        self._runtime_epoch = 0
        self._shutdown_done = False
        self._health_busy = False
        self._health_pending = False
        self._vram_busy = False
        self._unity_reconnect_poll_pending = False
        self._dcc_busy = False
        self._sync_lock = threading.Lock()
        self._sync_pending_ids: set[str] = set()
        self._sync_stop_ids: set[str] = set()
        self._sync_restart_ids: set[str] = set()
        self._sync_force_remove_keys: set[str] = set()
        self._sync_debounce = QTimer(self)
        self._sync_debounce.setSingleShot(True)
        self._sync_debounce.setInterval(400)
        self._sync_debounce.timeout.connect(self._flush_live_sync)

        self.checked_log_ids: set[int] = set()
        self.log_row_checks: dict[int, QCheckBox] = {}
        self._auto_heal_cooldown: dict[str, float] = {}
        self._last_warn_time: dict[str, float] = {}
        self._latest_live_map: dict[str, str] = {}

        self.updating_busy = False
        self.checking_plugins_busy = False
        self.latest_app_check: UpdateCheckResult | None = None
        self._silent_app_check = False
        self._startup_app_check = False

        app_ver = get_current_app_version()
        self.setWindowTitle(tr(self.lang, "app_title", ver=app_ver))
        self.setWindowIcon(create_app_icon())
        self.resize(1280, 740)

        _report_init(52, "splash_step_ui", "splash_det_ui")
        self._build_ui()
        self._build_tray()
        self._apply_theme(self.meta.get("theme", "dark"))
        self._retranslate_ui()
        for t in self.tools:
            if not getattr(t, "in_workspace", True):
                t.enabled = False
                t.last_ping = tr(self.lang, "st_disabled")
                t.health_state = "off"
                continue
            t.live_location_detail = resolve_disk_location(t, self.projects_map, {}, lang=self.lang)
            if not t.enabled:
                t.last_ping = tr(self.lang, "st_disabled")
                t.health_state = "off"
            elif self._tool_blocked_by_locked_vault(t):
                t.last_ping = tr(self.lang, "st_vault_locked")
                t.health_state = "warn"
            else:
                t.last_ping = tr(self.lang, "st_stopped_standby")
                t.health_state = "idle"
        self._rebuild_project_filter_combo()
        self._rebuild_profile_combo()
        self._refresh_table()
        _report_init(68, "splash_step_plugins", "splash_det_plugins", n=len(self.tools))
        self._refresh_plugins_tab()
        self._refresh_logs_tab()
        self._update_vram_bar()
        _report_init(82, "splash_step_probe", "splash_det_probe")

        app_inst = QApplication.instance()
        if app_inst is not None:
            app_inst.aboutToQuit.connect(self._shutdown_managed_runtime_sync)

        self.tick_timer = QTimer(self)
        self.tick_timer.timeout.connect(self._on_second_tick)
        self.tick_timer.start(1000)

        # Passive startup: never auto-start services on open; probe live state first
        QTimer.singleShot(200, self, self._run_initial_runtime_probe)
        QTimer.singleShot(550, self, self._run_env_readiness_scan)
        QTimer.singleShot(900, self, lambda: self.run_plugin_update_check(manual=False))
        QTimer.singleShot(1400, self, self._run_startup_app_update_check)
        if self.sync_live_environment:
            QTimer.singleShot(
                1600,
                self,
                lambda: self.run_duplicate_scan_async(manual=False) if self._latest_dup_report is None else None,
            )

    @property
    def projects_map(self) -> dict[str, str]:
        return self.meta.setdefault("projects", {})

    def workspace_tools(self) -> list[ToolSpec]:
        return [t for t in self.tools if getattr(t, "in_workspace", True)]

    def _default_active_clients_map(self) -> dict[str, bool]:
        """Default client map targeting detected installed AI clients (fallback to AGY if none detected)."""
        inst = set(getattr(self, "installed_clients", set()) or set())
        if not inst:
            return {c: (c == "AGY") for c, _ in AI_CLIENTS}
        return {c: (c in inst) for c, _ in AI_CLIENTS}

    def get_visible_client_codes(self) -> list[str]:
        all_codes = [c for c, _ in AI_CLIENTS]
        raw = self.meta.get("visible_clients")
        if isinstance(raw, list):
            filtered = [c for c in all_codes if c in raw]
            if filtered:
                return filtered
        inst = set(getattr(self, "installed_clients", set()) or set())
        used = {
            c
            for t in self.workspace_tools()
            for c, on in t.clients.items()
            if on
        }
        auto_vis = [c for c in all_codes if c in (inst | used)]
        return auto_vis if auto_vis else all_codes

    def _tool_needs_vault_key(self, t: ToolSpec) -> bool:
        if getattr(t, "auth_mode", "key") == "oauth" and supports_oauth(t.id):
            return False
        return bool(t.vault_key_required and t.vault_key_name and not self.vault.has_secret(t.vault_key_name))

    def _missing_required_vault_keys(self) -> set[str]:
        return {
            t.vault_key_name
            for t in self.tools
            if getattr(t, "in_workspace", True)
            and self._tool_needs_vault_key(t)
        }

    def _tool_blocked_by_locked_vault(self, t: ToolSpec) -> bool:
        if not self.vault.is_locked():
            return False
        if getattr(t, "auth_mode", "key") == "oauth" and supports_oauth(t.id):
            return False
        if not t.vault_key_name:
            return False
        return bool(t.vault_key_required or self.vault.has_key_entry(t.vault_key_name))

    def _locked_vault_keys(self) -> set[str]:
        if not self.vault.is_locked():
            return set()
        return {
            t.vault_key_name
            for t in self.tools
            if getattr(t, "in_workspace", True) and self._tool_blocked_by_locked_vault(t)
        }

    def _format_scope_display(self, t: ToolSpec) -> str:
        if not t.scope_selectable:
            return self._format_scope_short(t)
        if t.project_scope == "GLOBAL":
            return tr(self.lang, "scope_global")
        p_dir = self.projects_map.get(t.project_scope, "")
        return f"{t.project_scope} ({p_dir})" if p_dir else t.project_scope

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        main_lay = QVBoxLayout(central)
        main_lay.setContentsMargins(14, 12, 14, 10)
        main_lay.setSpacing(10)

        top_bar = QHBoxLayout()
        top_bar.setSpacing(8)

        self.lbl_profile = QLabel(tr(self.lang, "profile_lbl"))
        self.lbl_profile.setStyleSheet("font-weight: 600; color: #94a3b8;")
        top_bar.addWidget(self.lbl_profile)

        self.profile_cmb = QComboBox()
        self.profile_cmb.setMinimumWidth(230)
        self.profile_cmb.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.profile_cmb.setCursor(Qt.CursorShape.PointingHandCursor)
        self.profile_cmb.activated.connect(self._on_profile_combo_activated)
        top_bar.addWidget(self.profile_cmb)

        self.btn_new_profile = QPushButton(tr(self.lang, "btn_new_profile"))
        self.btn_new_profile.setObjectName("newProfileBtn")
        self.btn_new_profile.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_new_profile.setToolTip(tr(self.lang, "tip_new_profile"))
        self.btn_new_profile.clicked.connect(self.open_profile_wizard)
        top_bar.addWidget(self.btn_new_profile)

        self.btn_runtime = QPushButton(tr(self.lang, "btn_start_tools"))
        self.btn_runtime.setObjectName("runtimeStartBtn")
        self.btn_runtime.setMinimumWidth(148)
        self.btn_runtime.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_runtime.setEnabled(False)
        self.btn_runtime.clicked.connect(self._on_runtime_btn_clicked)
        top_bar.addWidget(self.btn_runtime)

        top_bar.addStretch()

        self.btn_setup = QPushButton(tr(self.lang, "btn_setup"))
        self.btn_setup.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_setup.setToolTip(tr(self.lang, "tip_setup"))
        self.btn_setup.clicked.connect(self.open_setup_wizard)
        top_bar.addWidget(self.btn_setup)

        self.btn_diagnostics = QPushButton(tr(self.lang, "btn_diagnostics"))
        self.btn_diagnostics.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_diagnostics.clicked.connect(lambda: self.open_diagnostics(0))
        top_bar.addWidget(self.btn_diagnostics)

        self.btn_settings = QPushButton(tr(self.lang, "btn_settings"))
        self.btn_settings.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_settings.clicked.connect(lambda: self.open_settings(0))
        top_bar.addWidget(self.btn_settings)

        self.btn_more = QPushButton()
        self.btn_more.setFixedSize(32, 28)
        self.btn_more.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_more.setToolTip(tr(self.lang, "btn_more_tip"))
        self.btn_more.clicked.connect(self._show_more_menu)
        top_bar.addWidget(self.btn_more)

        main_lay.addLayout(top_bar)

        self.app_update_banner = QFrame()
        self.app_update_banner.setObjectName("bannerWarn")
        ub_lay = QHBoxLayout(self.app_update_banner)
        ub_lay.setContentsMargins(12, 6, 12, 6)
        self.app_update_banner_lbl = QLabel("")
        self.app_update_banner_lbl.setStyleSheet("font-weight: 600;")
        ub_lay.addWidget(self.app_update_banner_lbl, stretch=1)

        self.app_update_notes_lbl = QLabel("")
        self.app_update_notes_lbl.setOpenExternalLinks(True)
        ub_lay.addWidget(self.app_update_notes_lbl)

        self.btn_banner_upd = QPushButton(tr(self.lang, "banner_update_now"))
        self.btn_banner_upd.setObjectName("warnBtn")
        self.btn_banner_upd.clicked.connect(lambda: self._open_app_update_dialog(self.latest_app_check))
        ub_lay.addWidget(self.btn_banner_upd)
        self.app_update_banner.hide()
        main_lay.addWidget(self.app_update_banner)

        # Duplicate-registration & 2x token bloat warning banner (shown ONLY when real issues exist)
        self.dup_conflict_banner = QFrame()
        self.dup_conflict_banner.setObjectName("bannerWarn")
        dc_lay = QHBoxLayout(self.dup_conflict_banner)
        dc_lay.setContentsMargins(12, 6, 12, 6)
        dc_lay.setSpacing(8)
        self.dup_conflict_lbl = QLabel("")
        self.dup_conflict_lbl.setStyleSheet("font-weight: 600;")
        self.dup_conflict_lbl.setWordWrap(True)
        dc_lay.addWidget(self.dup_conflict_lbl, stretch=1)
        self.btn_dup_review = QPushButton(tr(self.lang, "banner_dup_btn_review"))
        self.btn_dup_review.setObjectName("warnBtn")
        self.btn_dup_review.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_dup_review.clicked.connect(lambda: self.open_diagnostics(DiagnosticsDialog.TAB_DUPLICATES))
        dc_lay.addWidget(self.btn_dup_review)
        self.dup_conflict_banner.hide()
        main_lay.addWidget(self.dup_conflict_banner)

        self.tabs = QTabWidget()
        main_lay.addWidget(self.tabs, stretch=1)

        self._init_panel_tab()
        self._init_plugins_tab()
        self._init_logs_tab()

        foot = QHBoxLayout()
        foot.setSpacing(10)
        self.status_lbl = QLabel(tr(self.lang, "status_ready"))
        self.status_lbl.setMinimumWidth(160)
        self.status_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.status_lbl.setStyleSheet("color: #94a3b8;")
        foot.addWidget(self.status_lbl, stretch=1)

        self.vram_bar = QProgressBar()
        self.vram_bar.setFixedWidth(180)
        self.vram_bar.setFixedHeight(19)
        self.vram_bar.setFormat("")
        self.vram_bar.hide()
        foot.addWidget(self.vram_bar)

        self.vram_lbl = QLabel("")
        self.vram_lbl.hide()

        self.btn_vram_free = QPushButton(tr(self.lang, "vram_free"))
        self.btn_vram_free.setToolTip(tr(self.lang, "vram_free_tip"))
        self.btn_vram_free.clicked.connect(self._handle_free_vram)
        self.btn_vram_free.hide()
        foot.addWidget(self.btn_vram_free)

        self.btn_do_app_upd = QPushButton(tr(self.lang, "ver_btn", ver=get_current_app_version()))
        self.btn_do_app_upd.setObjectName("ghostBtn")
        self.btn_do_app_upd.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_do_app_upd.setToolTip(tr(self.lang, "ver_btn_tip"))
        self.btn_do_app_upd.clicked.connect(lambda: self._open_app_update_dialog(self.latest_app_check))
        foot.addWidget(self.btn_do_app_upd)

        self.token_summary_btn = QPushButton()
        self.token_summary_btn.setObjectName("tokenSummaryBtn")
        self.token_summary_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.token_summary_btn.setToolTip(tr(self.lang, "token_summary_tip"))
        self.token_summary_btn.clicked.connect(self.open_token_breakdown)
        self.token_summary_lbl = self.token_summary_btn
        foot.addWidget(self.token_summary_btn)
        main_lay.addLayout(foot)

    def _refresh_toolbar_icons(self) -> None:
        is_light = self.meta.get("theme", "dark") == "light"
        col = icon_color(is_light, muted=False)
        if hasattr(self, "btn_setup"):
            self.btn_setup.setIcon(make_icon("download" if self._setup_missing_count() > 0 else "check", col, 15))
        self.btn_diagnostics.setIcon(make_icon("activity", col, 15))
        self.btn_settings.setIcon(make_icon("sliders", col, 15))
        self.btn_more.setIcon(make_icon("more", col, 15))
        self._apply_runtime_button_visuals()

    def _show_more_menu(self) -> None:
        menu = QMenu(self)
        act_setup = QAction(tr(self.lang, "menu_open_setup"), self)
        act_setup.triggered.connect(self.open_setup_wizard)
        menu.addAction(act_setup)

        act_scan = QAction(tr(self.lang, "menu_scan_now"), self)
        act_scan.triggered.connect(self.run_health_scan)
        menu.addAction(act_scan)

        act_reapply = QAction(tr(self.lang, "menu_reapply_configs"), self)
        act_reapply.triggered.connect(self._handle_sync_configs)
        menu.addAction(act_reapply)

        act_cat = QAction(tr(self.lang, "menu_refresh_catalog"), self)
        act_cat.triggered.connect(self._handle_refresh_remote_catalog)
        menu.addAction(act_cat)

        act_upd = QAction(tr(self.lang, "menu_check_app_update"), self)
        act_upd.triggered.connect(self._handle_quick_check_app_update)
        menu.addAction(act_upd)

        menu.addSeparator()

        act_exp = QAction(tr(self.lang, "menu_export"), self)
        act_exp.triggered.connect(self._export_settings)
        menu.addAction(act_exp)

        act_imp = QAction(tr(self.lang, "menu_import"), self)
        act_imp.triggered.connect(self._import_settings)
        menu.addAction(act_imp)

        menu.exec(self.btn_more.mapToGlobal(self.btn_more.rect().bottomLeft()))

    # --- STATE, THEME, LANGUAGE ---
    def set_status(self, msg: str) -> None:
        self.status_lbl.setText(msg)
        self.status_lbl.setToolTip(msg)

    def _set_config_status(self, msg: str) -> None:
        hint_key = "msg_cfg_reload_hint" if self.runtime_started else "msg_cfg_staged_stopped"
        self.set_status(f"{msg}  ({tr(self.lang, hint_key)})")

    def _save_state(self) -> None:
        self.meta["sort_key"] = self.sort_key
        self.meta["sort_desc"] = self.sort_desc
        self.store.save(self.tools, self.active_skills, self.meta, self.default_ids)

    def set_theme(self, mode: str) -> None:
        if mode not in ("dark", "light"):
            return
        self._apply_theme(mode)
        self._refresh_table()
        self._refresh_plugins_tab()
        self._save_state()

    def set_language(self, code: str) -> None:
        norm = normalize_language(code)
        if norm == self.lang:
            return
        self.lang = norm
        self.meta["lang"] = norm
        is_rt_running = bool(self.runtime_started and self._runtime_state == "running")
        for t in self.tools:
            if not getattr(t, "in_workspace", True):
                t.last_ping = tr(self.lang, "st_disabled")
                continue
            if not t.enabled:
                t.last_ping = tr(self.lang, "st_disabled")
            elif self._tool_blocked_by_locked_vault(t):
                t.last_ping = tr(self.lang, "st_vault_locked")
            elif not is_rt_running:
                t.last_ping = tr(self.lang, "st_stopped_standby")
            else:
                t.last_ping = tr(self.lang, "st_scanning")
            t.live_location_detail = resolve_disk_location(t, self.projects_map, {}, lang=self.lang)
        self._save_state()
        self._retranslate_ui()
        self._rebuild_kind_filter_combo()
        self._rebuild_tag_filter_combo()
        self._rebuild_project_filter_combo()
        self._rebuild_plugin_filter_combos()
        self._rebuild_profile_combo()
        self._rebuild_tray_menu()
        self._refresh_first_run_banner()
        self._refresh_host_dep_banner()
        if self._latest_dup_report is not None and getattr(self._latest_dup_report, "lang", self.lang) != self.lang:
            if self.sync_live_environment:
                self.run_duplicate_scan_async(manual=False)
        self._refresh_duplicate_banner()
        self._refresh_table()
        self._refresh_plugins_tab()
        self._refresh_logs_tab()
        self.run_health_scan()
        lang_lbl = dict(SUPPORTED_LANGUAGES).get(norm, norm)
        self.set_status(tr(self.lang, "msg_lang_changed", lang=lang_lbl))

    def _update_tab_titles(self) -> None:
        if not hasattr(self, "tabs") or self.tabs.count() < 3:
            return
        ws_tools = self.workspace_tools()
        self.tabs.setTabText(0, tr(self.lang, "tab_tools", n=len(ws_tools)))
        upd_cnt = sum(1 for t in ws_tools if t.has_update)
        if upd_cnt > 0:
            key = "tab_plugins_upd_one" if upd_cnt == 1 else "tab_plugins_upd"
            self.tabs.setTabText(1, tr(self.lang, key, n=upd_cnt))
        else:
            self.tabs.setTabText(1, tr(self.lang, "tab_plugins_cnt", n=len(self.tools)))
        counts = self.logs.counts_by_level()
        if counts["ERR"] > 0 or counts["WARN"] > 0:
            self.tabs.setTabText(2, tr(self.lang, "tab_logs_counts", err=counts["ERR"], warn=counts["WARN"]))
        else:
            self.tabs.setTabText(2, tr(self.lang, "tab_logs"))

    def _retranslate_ui(self) -> None:
        app_ver = get_current_app_version()
        self.setWindowTitle(tr(self.lang, "app_title", ver=app_ver))
        self.lbl_profile.setText(tr(self.lang, "profile_lbl"))
        self.btn_new_profile.setText(tr(self.lang, "btn_new_profile"))
        self.btn_new_profile.setToolTip(tr(self.lang, "tip_new_profile"))
        self._apply_runtime_button_visuals()
        self._update_setup_button_label()
        self.btn_diagnostics.setText(tr(self.lang, "btn_diagnostics"))
        self.btn_settings.setText(tr(self.lang, "btn_settings"))
        self.btn_more.setToolTip(tr(self.lang, "btn_more_tip"))
        self.btn_banner_upd.setText(tr(self.lang, "banner_update_now"))
        self._refresh_duplicate_banner()
        self.btn_vram_free.setText(tr(self.lang, "vram_free"))
        self.btn_vram_free.setToolTip(tr(self.lang, "vram_free_tip"))
        if not (self.latest_app_check and self.latest_app_check.has_update):
            self.btn_do_app_upd.setText(tr(self.lang, "ver_btn", ver=app_ver))
        self.btn_do_app_upd.setToolTip(tr(self.lang, "ver_btn_tip"))
        self.token_summary_btn.setToolTip(tr(self.lang, "token_summary_tip"))

        self.search_inp.setPlaceholderText(tr(self.lang, "search_ph"))
        self.plug_search_inp.setPlaceholderText(tr(self.lang, "plug_search_ph"))
        self.btn_plugins_check.setText(tr(self.lang, "plug_check"))
        self.btn_add_github.setText(tr(self.lang, "plug_add_github"))
        self.btn_jump_err_logs.setText(tr(self.lang, "plug_btn_view_errs"))
        if self.checking_plugins_busy:
            self.plugins_banner_lbl.setText(tr(self.lang, "plug_banner_checking"))

        self.lbl_log_level.setText(tr(self.lang, "log_level_lbl"))
        if self.log_lvl_cmb.count() > 0:
            self.log_lvl_cmb.setItemText(0, tr(self.lang, "log_level_all"))
        self.log_search_inp.setPlaceholderText(tr(self.lang, "log_search_ph"))
        self.btn_log_wipe.setText(tr(self.lang, "log_clear_all"))
        self.btn_log_all.setText(tr(self.lang, "log_sel_all"))
        self.btn_log_err.setText(tr(self.lang, "log_sel_issues"))
        self.btn_log_clr.setText(tr(self.lang, "log_sel_clear"))
        if hasattr(self, "btn_log_fix"):
            self.btn_log_fix.setText(tr(self.lang, "log_btn_fix"))
        self.log_raw_view.setPlaceholderText(tr(self.lang, "log_raw_ph"))
        self._update_log_headers()
        self._update_log_selection_ui()
        self._update_panel_header_indicators()
        self._retranslate_empty_workspace_card()
        self._update_tab_titles()

    def _apply_theme(self, mode: str) -> None:
        self.meta["theme"] = mode
        app = QApplication.instance()
        if app is not None:
            app.setStyle(MinimalStyle(is_light=(mode == "light")))
        self.setStyleSheet(get_stylesheet(mode))
        self._refresh_toolbar_icons()
        if hasattr(self, "bulk_client_btns"):
            self._update_bulk_client_buttons()

    # --- TOOL & CLIENT TOGGLE CONTROLS ---
    def _toggle_tool(self, tool: ToolSpec, prompt_missing_key: bool = True) -> None:
        tool.enabled = not tool.enabled
        self.meta["active_profile"] = ""
        self.meta["first_run_dismissed"] = True
        self._refresh_first_run_banner()
        self._rebuild_profile_combo()
        is_rt_running = bool(self.runtime_started and self._runtime_state == "running")
        if not tool.enabled:
            tool.health_state = "off"
            tool.last_ping = tr(self.lang, "st_disabled")
        elif self._tool_blocked_by_locked_vault(tool):
            tool.health_state = "warn"
            tool.last_ping = tr(self.lang, "st_vault_locked")
            if prompt_missing_key and self.isVisible():
                self.open_settings(SettingsDialog.TAB_KEYS, focus_key=tool.vault_key_name)
                if not self._tool_blocked_by_locked_vault(tool) and not self._tool_needs_vault_key(tool):
                    tool.health_state = "ok" if is_rt_running else "idle"
                    tool.last_ping = tr(self.lang, "st_ready" if is_rt_running else "st_stopped_standby")
        elif self._tool_needs_vault_key(tool):
            tool.health_state = "warn"
            tool.last_ping = tr(self.lang, "st_missing_key")
            if prompt_missing_key and self.isVisible():
                ans = QMessageBox.question(
                    self,
                    tr(self.lang, "key_req_prompt_title"),
                    tr(self.lang, "key_req_prompt_msg", name=tool.name, key=tool.vault_key_name),
                )
                if ans == QMessageBox.StandardButton.Yes:
                    self.open_settings(SettingsDialog.TAB_KEYS, focus_key=tool.vault_key_name)
                    if not self._tool_needs_vault_key(tool):
                        tool.health_state = "ok" if is_rt_running else "idle"
                        tool.last_ping = tr(self.lang, "st_ready" if is_rt_running else "st_stopped_standby")
        elif not is_rt_running:
            tool.health_state = "idle"
            tool.last_ping = tr(self.lang, "st_stopped_standby")
        elif tool.port:
            tool.health_state = "idle"
            tool.last_ping = tr(self.lang, "st_scanning")
        elif tool.id == "blender_skills":
            tool.health_state = "ok"
            tool.last_ping = tr(self.lang, "st_active_count", on=len(self.active_skills))
        else:
            tool.health_state = "ok"
            tool.last_ping = tr(self.lang, "st_ready")
        self._save_state()
        if self._runtime_state == "running" and not any(t.enabled for t in self.workspace_tools()):
            self._set_runtime_ui_state("stopped")
        else:
            self._apply_runtime_button_visuals()
            self._rebuild_tray_menu()
        state_word = tr(self.lang, "client_on" if tool.enabled else "client_off").lower()
        self.logs.add("DBG", tool.name, tr(self.lang, "log_tool_toggled", state=state_word))
        self._set_config_status(tr(self.lang, "msg_tool_toggled", name=tool.name, state=state_word))
        self._refresh_table()
        self._refresh_logs_tab()
        self._update_vram_visibility()
        fkeys = {tool.mcp_server_key} if (not tool.enabled and tool.mcp_server_key) else None
        self._sync_live_environment_async(target_tools=[tool], force_remove_keys=fkeys)

    def _toggle_client(self, tool: ToolSpec, client_code: str, checked: bool) -> None:
        tool.clients[client_code] = checked
        self.meta["active_profile"] = ""
        self._rebuild_profile_combo()
        self._save_state()
        state_word = tr(self.lang, "client_on" if checked else "client_off").lower()
        self._set_config_status(tr(self.lang, "msg_client_toggled", name=tool.name, code=client_code, state=state_word))
        self._refresh_table()
        fkeys = {tool.mcp_server_key} if (not checked and tool.mcp_server_key) else None
        self._sync_live_environment_async(target_tools=[], force_remove_keys=fkeys)

    def _update_bulk_client_buttons(self) -> None:
        ws_tools = self.workspace_tools()
        total = len(ws_tools)
        is_light = self.meta.get("theme", "dark") == "light"
        for code, full_lbl in AI_CLIENTS:
            btn = self.bulk_client_btns.get(code)
            if not btn:
                continue
            on_cnt = sum(1 for t in ws_tools if t.clients.get(code, False))
            is_installed = code in self.installed_clients
            btn.setText(code)
            if total > 0 and on_cnt == total:
                btn.setStyleSheet(
                    "background-color: #2563eb; color: #ffffff; border: 1px solid #60a5fa; "
                    "border-radius: 5px; font-size: 10px; font-weight: 700; padding: 0px;"
                )
            elif on_cnt > 0:
                btn.setStyleSheet(
                    "background-color: #dbeafe; color: #1d4ed8; border: 1px dashed #2563eb; "
                    "border-radius: 5px; font-size: 10px; font-weight: 700; padding: 0px;"
                    if is_light
                    else "background-color: #172554; color: #bfdbfe; border: 1px dashed #3b82f6; "
                    "border-radius: 5px; font-size: 10px; font-weight: 700; padding: 0px;"
                )
            elif not is_installed:
                btn.setStyleSheet(
                    "background-color: #f8fafc; color: #94a3b8; border: 1px dashed #cbd5e1; "
                    "border-radius: 5px; font-size: 10px; font-weight: 600; padding: 0px;"
                    if is_light
                    else "background-color: #090d13; color: #475569; border: 1px dashed #1e293b; "
                    "border-radius: 5px; font-size: 10px; font-weight: 600; padding: 0px;"
                )
            else:
                btn.setStyleSheet(
                    "background-color: #f1f5f9; color: #64748b; border: 1px solid #cbd5e1; "
                    "border-radius: 5px; font-size: 10px; font-weight: 600; padding: 0px;"
                    if is_light
                    else "background-color: #0c1117; color: #64748b; border: 1px solid #263549; "
                    "border-radius: 5px; font-size: 10px; font-weight: 600; padding: 0px;"
                )
            tip_lbl = full_lbl if is_installed else f"{full_lbl} ({tr(self.lang, 'client_not_detected')})"
            btn.setToolTip(
                tr(self.lang, "bulk_client_tip", full=tip_lbl, code=code, on=on_cnt, tot=total)
            )

    def _toggle_client_all(self, client_code: str, mode: str = "auto") -> None:
        ws_tools = self.workspace_tools()
        if mode == "auto":
            any_on = any(t.clients.get(client_code, False) for t in ws_tools)
            target_state = not any_on
            for t in ws_tools:
                t.clients[client_code] = target_state
        elif mode == "all_on":
            for t in ws_tools:
                t.clients[client_code] = True
        elif mode == "active_only":
            for t in ws_tools:
                t.clients[client_code] = bool(t.enabled)
        else:
            for t in ws_tools:
                t.clients[client_code] = False

        self.meta["active_profile"] = ""
        self._rebuild_profile_combo()
        self._save_state()
        msg = tr(self.lang, "msg_bulk_client", code=client_code)
        self.logs.add("INFO", tr(self.lang, "log_src_clients", code=client_code), msg)
        self._set_config_status(msg)
        self._refresh_table()
        self._refresh_logs_tab()
        fkeys = {t.mcp_server_key for t in ws_tools if t.mcp_server_key and not t.clients.get(client_code, False)}
        self._sync_live_environment_async(target_tools=[], force_remove_keys=fkeys)

    def _show_bulk_client_menu(self, client_code: str, btn: QPushButton, pos: Any) -> None:
        menu = QMenu(self)
        act_all_on = QAction(tr(self.lang, "bulk_all_on", code=client_code), self)
        act_act_on = QAction(tr(self.lang, "bulk_active_only", code=client_code), self)
        act_all_off = QAction(tr(self.lang, "bulk_all_off", code=client_code), self)
        act_all_on.triggered.connect(lambda: self._toggle_client_all(client_code, "all_on"))
        act_act_on.triggered.connect(lambda: self._toggle_client_all(client_code, "active_only"))
        act_all_off.triggered.connect(lambda: self._toggle_client_all(client_code, "all_off"))
        menu.addAction(act_all_on)
        menu.addAction(act_act_on)
        menu.addAction(act_all_off)
        menu.exec(btn.mapToGlobal(pos))

    def reset_tool_to_defaults(self, tool: ToolSpec) -> None:
        """Reset a single tool's mode, parameters, options, scope, and client bindings to factory defaults."""
        default_spec = get_default_tool_spec(tool.id)
        if tool.id == "blender_skills":
            self.active_skills = set(DEFAULT_ACTIVE_BLENDER_SKILLS)
            self.meta["checked_blender_skills"] = []

        if default_spec is not None:
            tool.clients = dict(default_spec.clients)
            if tool.scope_selectable:
                tool.project_scope = default_spec.project_scope
            tool.auth_mode = default_spec.auth_mode
            tool.mode_index = default_spec.mode_index
            tool.param_value = default_spec.param_value
            tool.port = default_spec.port
            def_opts = {o.key: o.enabled for o in default_spec.options}
            for o in tool.options:
                o.enabled = def_opts.get(o.key, False)
        else:
            tool.clients = self._default_active_clients_map()
            if tool.scope_selectable:
                tool.project_scope = "GLOBAL"
            tool.auth_mode = "key"
            tool.mode_index = 0
            tool.param_value = ""
            for o in tool.options:
                o.enabled = False

        self.meta["active_profile"] = ""
        self._rebuild_profile_combo()
        self._save_state()
        self.logs.add("INFO", tool.name, tr(self.lang, "log_tool_reset"))
        self._set_config_status(tr(self.lang, "msg_tool_reset", name=tool.name))
        self._refresh_table()
        self._refresh_logs_tab()
        self._sync_live_environment_async(
            target_tools=[tool],
            restart_running=(tool.id in ("serena", "unity_mcp") and tool.enabled),
        )

    # --- DIALOG LAUNCHERS ---
    def open_gear(self, tool: ToolSpec) -> None:
        if tool.gear_kind == "skills94":
            saved_chk = set(self.meta.get("checked_blender_skills", []))
            dlg = BlenderSkillsDialog(self, self.active_skills, saved_chk, lang=self.lang)
            if dlg.exec() == QDialog.DialogCode.Accepted and dlg.saved_result is not None:
                self.active_skills = dlg.saved_result
                self.meta["checked_blender_skills"] = sorted(dlg.saved_checked)
                tool.enabled = len(self.active_skills) > 0
                is_rt_running = bool(self.runtime_started and self._runtime_state == "running")
                if not tool.enabled:
                    tool.health_state = "off"
                    tool.last_ping = tr(self.lang, "st_disabled")
                elif is_rt_running:
                    tool.health_state = "ok"
                    tool.last_ping = tr(self.lang, "st_active_count", on=len(self.active_skills))
                else:
                    tool.health_state = "idle"
                    tool.last_ping = tr(self.lang, "st_stopped_standby")
                self._save_state()
                self._apply_runtime_button_visuals()
                self._rebuild_tray_menu()
                disk_msg = f"{len(self.active_skills)}/94"
                self.logs.add(
                    "INFO",
                    tool.name,
                    tr(self.lang, "log_skills_saved", n=len(self.active_skills)),
                    disk_msg,
                )
                self._set_config_status(tr(self.lang, "msg_skills_saved", on=len(self.active_skills), detail=disk_msg))
                self._refresh_table()
                self._refresh_logs_tab()
                self._sync_live_environment_async(target_tools=[tool])
        elif tool.gear_kind == "skill_pack":
            from ..mcp_config import discover_custom_skill_pack_items

            items = discover_custom_skill_pack_items(tool.id)
            dlg = SkillPackDialog(self, tool, items, getattr(tool, "disabled_subskills", []), lang=self.lang)
            if dlg.exec() == QDialog.DialogCode.Accepted and dlg.saved_disabled is not None:
                tool.disabled_subskills = list(dlg.saved_disabled)
                on_cnt = max(0, len(items) - len(tool.disabled_subskills))
                tool.enabled = on_cnt > 0
                is_rt_running = bool(self.runtime_started and self._runtime_state == "running")
                if not tool.enabled:
                    tool.health_state = "off"
                    tool.last_ping = tr(self.lang, "st_disabled")
                elif is_rt_running:
                    tool.health_state = "ok"
                    tool.last_ping = tr(self.lang, "st_ready")
                else:
                    tool.health_state = "idle"
                    tool.last_ping = tr(self.lang, "st_stopped_standby")
                self._save_state()
                self._apply_runtime_button_visuals()
                self._rebuild_tray_menu()
                status_msg = tr(self.lang, "skpack_saved_status", name=tool.name, on=on_cnt, tot=len(items))
                self.logs.add("INFO", tool.name, status_msg, f"{on_cnt}/{len(items)}")
                self._set_config_status(status_msg)
                self._refresh_table()
                self._refresh_logs_tab()
                self._sync_live_environment_async(target_tools=[tool])
        else:
            prev_snap = (
                tool.port,
                tool.param_value,
                tool.mode_index,
                getattr(tool, "auth_mode", "key"),
                tuple(o.enabled for o in tool.options),
            )
            dlg = ToolGearDialog(self, tool, self._format_scope_display(tool))
            if dlg.exec() == QDialog.DialogCode.Accepted:
                new_snap = (
                    tool.port,
                    tool.param_value,
                    tool.mode_index,
                    getattr(tool, "auth_mode", "key"),
                    tuple(o.enabled for o in tool.options),
                )
                changed = new_snap != prev_snap
                is_rt_running = bool(self.runtime_started and self._runtime_state == "running")
                if tool.enabled:
                    if self._tool_blocked_by_locked_vault(tool):
                        tool.health_state = "warn"
                        tool.last_ping = tr(self.lang, "st_vault_locked")
                    elif self._tool_needs_vault_key(tool):
                        tool.health_state = "warn"
                        tool.last_ping = tr(self.lang, "st_missing_key")
                    elif not is_rt_running:
                        tool.health_state = "idle"
                        tool.last_ping = tr(self.lang, "st_stopped_standby")
                    elif tool.health_state == "warn" and not tool.port:
                        tool.health_state = "ok"
                        tool.last_ping = tr(self.lang, "st_ready")
                self._save_state()
                self.logs.add("INFO", tool.name, tr(self.lang, "log_gear_saved"))
                self._set_config_status(tr(self.lang, "msg_gear_saved", name=tool.name))
                self._refresh_table()
                self._refresh_plugins_tab()
                self._refresh_logs_tab()
                self._sync_live_environment_async(
                    target_tools=[tool],
                    restart_running=(changed and tool.id in ("serena", "unity_mcp") and tool.enabled),
                )

    def open_settings(self, initial_tab: int = 0, focus_key: str = "") -> None:
        dlg = SettingsDialog(self, initial_tab=initial_tab, focus_key=focus_key)
        dlg.exec()

    def open_token_breakdown(self) -> None:
        dlg = TokenBreakdownDialog(self)
        dlg.exec()

    # =========================================================================
    # BACKWARD-COMPATIBLE CONTROLLER DELEGATES
    # =========================================================================

    # --- RuntimeController ---
    def _apply_runtime_button_visuals(self) -> None:
        self.runtime_ctrl.apply_runtime_button_visuals()

    def _set_runtime_ui_state(self, new_state: str) -> None:
        self.runtime_ctrl.set_runtime_ui_state(new_state)

    def _pause_all_configs_and_skills_on_disk(
        self, tools_snap: list[ToolSpec], skills_snap: set[str], proj_snap: dict[str, str], lang_snap: str
    ) -> None:
        self.runtime_ctrl.pause_all_configs_and_skills_on_disk(tools_snap, skills_snap, proj_snap, lang_snap)

    def _shutdown_managed_runtime_sync(self) -> None:
        self.runtime_ctrl.shutdown_managed_runtime_sync()

    def _run_initial_runtime_probe(self) -> None:
        self.runtime_ctrl.run_initial_runtime_probe()

    def _on_runtime_btn_clicked(self) -> None:
        self.runtime_ctrl.on_runtime_btn_clicked()

    def start_all_tools(self) -> None:
        self.runtime_ctrl.start_all_tools()

    def stop_all_tools(self) -> None:
        self.runtime_ctrl.stop_all_tools()

    def _on_runtime_transition_done(
        self,
        target_state: str,
        results: list[tuple[str, bool, str, str, int, str, str]],
        live_map: dict[str, str] | None,
        summary_msg: str,
    ) -> None:
        self.runtime_ctrl.on_runtime_transition_done(target_state, results, live_map, summary_msg)

    def _on_bg_schema_measure_done(self, measured: dict[str, int], _count: int) -> None:
        self.runtime_ctrl.on_bg_schema_measure_done(measured, _count)

    def _sync_live_environment_async(
        self,
        target_tools: list[ToolSpec] | None = None,
        allow_stop: bool = True,
        restart_running: bool = False,
        force_remove_keys: set[str] | None = None,
    ) -> None:
        self.runtime_ctrl.sync_live_environment_async(
            target_tools=target_tools,
            allow_stop=allow_stop,
            restart_running=restart_running,
            force_remove_keys=force_remove_keys,
        )

    def _flush_live_sync(self) -> None:
        self.runtime_ctrl.flush_live_sync()

    def _check_idle_http_autostop(self) -> None:
        self.runtime_ctrl.check_idle_http_autostop()

    def _schedule_unity_reconnect_poll_if_needed(self) -> None:
        self.runtime_ctrl.schedule_unity_reconnect_poll_if_needed()

    # --- HealthController ---
    def open_diagnostics(self, initial_tab: int = 0) -> None:
        self.health_ctrl.open_diagnostics(initial_tab=int(initial_tab))

    def _on_second_tick(self) -> None:
        self.health_ctrl.on_second_tick()

    def _run_silent_live_watch(self) -> None:
        self.health_ctrl.run_silent_live_watch()

    def run_health_scan(self, silent: bool = False) -> None:
        self.health_ctrl.run_health_scan(silent=silent)

    def _on_health_results(
        self,
        results: list[tuple[str, bool, str, str, int, str, str]],
        live_map: dict[str, str] | None = None,
        silent: bool = False,
        epoch: int = -1,
    ) -> None:
        self.health_ctrl.on_health_results(results, live_map=live_map, silent=silent, epoch=epoch)

    def _run_log_auto_heal(self, plan: HealPlan, auto_triggered: bool = False) -> None:
        self.health_ctrl.run_log_auto_heal(plan, auto_triggered=auto_triggered)

    def _on_auto_heal_done(self, ok: bool, tool_name: str, summary: str, raw_detail: str) -> None:
        self.health_ctrl.on_auto_heal_done(ok, tool_name, summary, raw_detail)

    def _auto_heal_tool_async(self, tool: ToolSpec) -> None:
        self.health_ctrl.auto_heal_tool_async(tool)

    def _handle_kill_zombie_port(self, port: int, parent_widget: QWidget | None = None) -> None:
        self.health_ctrl.handle_kill_zombie_port(port, parent_widget=parent_widget)

    def _on_port_kill_done(self, port: int, _ok: bool, msg: str) -> None:
        self.health_ctrl.on_port_kill_done(port, _ok, msg)

    def run_duplicate_scan_async(self, manual: bool = False, home_dir: pathlib.Path | None = None) -> None:
        self.health_ctrl.run_duplicate_scan_async(manual=manual, home_dir=home_dir)

    def _on_duplicate_scan_done(self, report: DuplicateScanReport | None) -> None:
        self.health_ctrl.on_duplicate_scan_done(report)

    def _refresh_duplicate_banner(self) -> None:
        self.health_ctrl.refresh_duplicate_banner()

    # --- UpdateController ---
    def run_plugin_update_check(self, manual: bool = False) -> None:
        self.update_ctrl.run_plugin_update_check(manual=manual)

    def _on_plugin_check_done(self, results: list[PluginCheckResult] | None, manual: bool) -> None:
        self.update_ctrl.on_plugin_check_done(results, manual)

    def _handle_start_available_updates(self) -> None:
        self.update_ctrl.handle_start_available_updates()

    def _run_batch_update(self, target_tools: list[ToolSpec], install_if_missing: bool = False) -> None:
        self.update_ctrl.run_batch_update(target_tools, install_if_missing=install_if_missing)

    def _on_update_item_done(
        self, tool_id: str, ok: bool, prev_v: str, target_v: str, msg: str, raw_log: str
    ) -> None:
        self.update_ctrl.on_update_item_done(tool_id, ok, prev_v, target_v, msg, raw_log)

    def _on_update_progress(self, idx: int, total: int, tool_name: str) -> None:
        self.update_ctrl.on_update_progress(idx, total, tool_name)

    def _on_update_all_done(self, ok_cnt: int, fail_cnt: int, _summary_text: str) -> None:
        self.update_ctrl.on_update_all_done(ok_cnt, fail_cnt, _summary_text)

    def install_and_add_tool(self, tool: ToolSpec) -> None:
        self.update_ctrl.install_and_add_tool(tool)

    def add_tool_to_workspace(self, tool: ToolSpec) -> None:
        self.update_ctrl.add_tool_to_workspace(tool)

    def remove_tool_from_workspace(self, tool: ToolSpec) -> None:
        self.update_ctrl.remove_tool_from_workspace(tool)

    def prompt_remove_or_uninstall_tool(self, tool: ToolSpec) -> None:
        self.update_ctrl.prompt_remove_or_uninstall_tool(tool)

    def prompt_uninstall_library_tool(self, tool: ToolSpec) -> None:
        self.update_ctrl.prompt_uninstall_library_tool(tool)

    def _run_library_uninstall(self, tool: ToolSpec) -> None:
        self.update_ctrl.run_library_uninstall(tool)

    def _finalize_tool_uninstalled_state(self, tool_obj: ToolSpec) -> None:
        self.update_ctrl.finalize_tool_uninstalled_state(tool_obj)

    def _on_lib_uninstall_done(self, tool_id: str, ok: bool, msg: str, raw_log: str) -> None:
        self.update_ctrl.on_lib_uninstall_done(tool_id, ok, msg, raw_log)

    def _run_library_install(self, target_tools: list[ToolSpec], enable_after: bool = False) -> None:
        self.update_ctrl.run_library_install(target_tools, enable_after=enable_after)

    def _on_lib_install_progress(self, idx: int, total: int, tool_name: str) -> None:
        self.update_ctrl.on_lib_install_progress(idx, total, tool_name)

    def _on_lib_install_item_done(
        self, tool_id: str, ok: bool, new_ver: str, msg: str, raw_log: str, enable_after: bool
    ) -> None:
        self.update_ctrl.on_lib_install_item_done(tool_id, ok, new_ver, msg, raw_log, enable_after)

    def _prompt_missing_runtime_for_install(self, rt_id: str, tool_obj: ToolSpec) -> None:
        self.update_ctrl.prompt_missing_runtime_for_install(rt_id, tool_obj)

    def _on_lib_install_all_done(self, ok_cnt: int, fail_cnt: int) -> None:
        self.update_ctrl.on_lib_install_all_done(ok_cnt, fail_cnt)

    def _handle_refresh_remote_catalog(self) -> None:
        self.update_ctrl.handle_refresh_remote_catalog()

    def _on_remote_catalog_done(self, ok: bool, updated: bool, msg: str) -> None:
        self.update_ctrl.on_remote_catalog_done(ok, updated, msg)

    def _apply_app_update_visual_state(self, res: UpdateCheckResult) -> None:
        self.update_ctrl.apply_app_update_visual_state(res)

    def _run_startup_app_update_check(self) -> None:
        self.update_ctrl.run_startup_app_update_check()

    def _handle_quick_check_app_update(self) -> None:
        self.update_ctrl.handle_quick_check_app_update()

    def _on_bg_app_check_done(self, res: UpdateCheckResult) -> None:
        self.update_ctrl.on_bg_app_check_done(res)

    def _open_app_update_dialog(self, initial_res: UpdateCheckResult | None = None) -> None:
        self.update_ctrl.open_app_update_dialog(initial_res=initial_res)

    # --- HostController ---
    def open_trellis_installer(self, tool: ToolSpec) -> bool:
        return self.host_ctrl.open_trellis_installer(tool)

    def open_setup_wizard(self) -> None:
        self.host_ctrl.open_setup_wizard()

    def _setup_missing_count(self) -> int:
        return self.host_ctrl.setup_missing_count()

    def _update_setup_button_label(self) -> None:
        self.host_ctrl.update_setup_button_label()

    def _run_env_readiness_scan(self) -> None:
        self.host_ctrl.run_env_readiness_scan()

    def _on_bg_env_scan_done(self, snap: EnvironmentSnapshot) -> None:
        self.host_ctrl.on_bg_env_scan_done(snap)

    def _apply_env_snapshot(self, snap: EnvironmentSnapshot) -> None:
        self.host_ctrl.apply_env_snapshot(snap)

    def _run_inline_setup_action(
        self, action_id: str, busy_msg: str, fn: Any, retry_tool_id: str = ""
    ) -> None:
        self.host_ctrl.run_inline_setup_action(action_id, busy_msg, fn, retry_tool_id=retry_tool_id)

    def _on_bg_setup_action_done(self, action_id: str, ok: bool, msg: str) -> None:
        self.host_ctrl.on_bg_setup_action_done(action_id, ok, msg)

    def _update_vram_bar(self) -> None:
        self.host_ctrl.update_vram_bar()

    def _should_show_trellis_controls(self) -> bool:
        return self.host_ctrl.should_show_trellis_controls()

    def _has_trellis_installed_or_active(self) -> bool:
        return self.host_ctrl.has_trellis_installed_or_active()

    def _update_vram_visibility(self) -> None:
        self.host_ctrl.update_vram_visibility()

    def _on_vram_done(self, name: str, used_mb: int, total_mb: int) -> None:
        self.host_ctrl.on_vram_done(name, used_mb, total_mb)

    def _handle_free_vram(self) -> None:
        self.host_ctrl.handle_free_vram()

    def _check_dcc_auto_switch(self) -> None:
        self.host_ctrl.check_dcc_auto_switch()

    def _on_dcc_done(self, cur: dict[str, bool]) -> None:
        self.host_ctrl.on_dcc_done(cur)

    def _refresh_host_dep_banner(self) -> None:
        self.host_ctrl.refresh_host_dep_banner()

    def _handle_launch_host_app(self, dep_info: dict[str, Any]) -> None:
        self.host_ctrl.handle_launch_host_app(dep_info)
