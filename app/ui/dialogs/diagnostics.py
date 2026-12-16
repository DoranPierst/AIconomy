"""Unified Diagnostics dialog: Tab 0 E2E MCP tests + Tab 1 Dynamic Duplicate & 2x Token Bloat scanner."""
from __future__ import annotations

import copy
import datetime as dt
import html
import os
import pathlib
import threading
from typing import TYPE_CHECKING

from PySide6.QtCore import QTimer, QUrl, Qt
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ...catalog import AI_CLIENTS, normalize_tool_kind
from ...diagnostics import inspect_client_config_file, test_tool_for_client_e2e
from ...duplicate_detector import (
    DuplicateIssue,
    DuplicateScanReport,
    backup_native_plugin_dir,
    clean_direct_config_conflict,
    disable_native_plugin_to_backup,
    restore_disabled_native_plugin,
    scan_duplicate_configs_and_bloat,
)
from ...i18n import tr
from ...processes import find_port_owner
from ...tokens import fmt_tokens
from ..workers import WorkerBridge, safe_emit

if TYPE_CHECKING:
    from ..main_window import MainWindow


class DiagnosticsDialog(QDialog):
    """Run E2E MCP handshakes (Tab 0) and inspect/clean duplicate MCP & skill token bloat (Tab 1)."""

    TAB_E2E = 0
    TAB_DUPLICATES = 1

    def __init__(self, parent: "MainWindow", initial_tab: int = 0) -> None:
        super().__init__(parent)
        self.main_win = parent
        self.lang = parent.lang
        self.tools = [copy.deepcopy(t) for t in parent.tools if getattr(t, "in_workspace", True) and t.enabled]
        self._running = False
        self._run_gen = 0
        self._dup_scanning = False
        self._dup_home_dir: pathlib.Path | None = None
        self._dup_report: DuplicateScanReport | None = getattr(parent, "_latest_dup_report", None)
        self._bridge = WorkerBridge(self)
        self._bridge.conn_test_row.connect(self._on_row_result)
        self._bridge.conn_test_cfg.connect(self._on_client_cfg_status)
        self._bridge.conn_test_done.connect(self._on_all_done)
        self._bridge.dup_scan_done.connect(self._on_dup_scan_done)

        self.setWindowTitle(tr(self.lang, "diag_title"))
        self.resize(940, 640)

        outer_lay = QVBoxLayout(self)
        outer_lay.setSpacing(10)

        self.diag_tabs = QTabWidget(self)
        outer_lay.addWidget(self.diag_tabs, stretch=1)

        # --- TAB 0: E2E CONNECTION TESTS (all existing widget names preserved) ---
        e2e_tab = QWidget()
        lay = QVBoxLayout(e2e_tab)
        lay.setSpacing(10)

        info = QLabel(tr(self.lang, "diag_desc"))
        info.setWordWrap(True)
        lay.addWidget(info)

        top_actions = QHBoxLayout()
        top_actions.setSpacing(6)

        lbl_target = QLabel(tr(self.lang, "diag_target_lbl"))
        lbl_target.setStyleSheet("font-weight: 600;")
        top_actions.addWidget(lbl_target)

        self.client_cmb = QComboBox()
        self.client_cmb.setMinimumWidth(165)
        self._populate_client_combo()
        self.client_cmb.currentIndexChanged.connect(lambda _idx: self.start_tests(force_dry_run=True, interrupt_running=True))
        top_actions.addWidget(self.client_cmb)

        self.btn_retest = QPushButton(tr(self.lang, "diag_btn_retest"))
        self.btn_retest.setObjectName("primaryBtn")
        self.btn_retest.clicked.connect(lambda: self.start_tests(force_dry_run=True))
        top_actions.addWidget(self.btn_retest)

        self.btn_start_now = QPushButton(tr(self.lang, "diag_btn_start_now"))
        self.btn_start_now.setObjectName("successBtn")
        self.btn_start_now.hide()
        self.btn_start_now.clicked.connect(self._handle_start_and_retest)
        top_actions.addWidget(self.btn_start_now)

        btn_scan = QPushButton(tr(self.lang, "diag_btn_scan"))
        btn_scan.clicked.connect(self.main_win.run_health_scan)
        top_actions.addWidget(btn_scan)

        top_actions.addStretch()

        btn_copy_en = QPushButton(tr(self.lang, "diag_btn_copy_enabled"))
        btn_copy_en.clicked.connect(lambda: self.copy_diagnostics_report(enabled_only=True))
        top_actions.addWidget(btn_copy_en)

        btn_copy_all = QPushButton(tr(self.lang, "diag_btn_copy_all"))
        btn_copy_all.clicked.connect(lambda: self.copy_diagnostics_report(enabled_only=False))
        top_actions.addWidget(btn_copy_all)
        lay.addLayout(top_actions)

        self.client_cfg_lbl = QLabel("")
        self.client_cfg_lbl.setWordWrap(True)
        self.client_cfg_lbl.setStyleSheet("padding: 6px 10px; border-radius: 6px; font-weight: 600;")
        self.client_cfg_lbl.hide()
        lay.addWidget(self.client_cfg_lbl)

        self.tbl = QTableWidget(len(self.tools), 4, self)
        self.tbl.setAlternatingRowColors(True)
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.tbl.setHorizontalHeaderLabels(
            [
                tr(self.lang, "diag_col_tool"),
                tr(self.lang, "diag_col_status"),
                tr(self.lang, "diag_col_latency"),
                tr(self.lang, "diag_col_detail"),
            ]
        )
        hh = self.tbl.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.tbl.itemSelectionChanged.connect(self._on_row_selected)
        lay.addWidget(self.tbl, stretch=1)

        self.detail_box = QPlainTextEdit()
        self.detail_box.setReadOnly(True)
        self.detail_box.setFixedHeight(95)
        self.detail_box.setPlaceholderText(tr(self.lang, "diag_raw_ph"))
        lay.addWidget(self.detail_box)

        # Dynamic stuck port release bar
        self.port_card = QFrame()
        self.port_card.setObjectName("card")
        self.port_lay = QHBoxLayout(self.port_card)
        self.port_lay.setContentsMargins(10, 7, 10, 7)
        self.port_lay.setSpacing(6)
        self.port_lay.addWidget(QLabel(tr(self.lang, "diag_ports_hdr")))
        self.port_btns_lay = QHBoxLayout()
        self.port_btns_lay.setSpacing(6)
        self.port_lay.addLayout(self.port_btns_lay)
        self.port_lay.addStretch()
        self.port_card.hide()
        lay.addWidget(self.port_card)
        self._rebuild_port_bar()

        self.diag_tabs.addTab(e2e_tab, tr(self.lang, "diag_tab_e2e"))

        # --- TAB 1: DUPLICATE REGISTRATION & 2X TOKEN BLOAT ---
        dup_tab = QWidget()
        d_lay = QVBoxLayout(dup_tab)
        d_lay.setSpacing(8)

        dup_info = QLabel(tr(self.lang, "dup_desc"))
        dup_info.setWordWrap(True)
        d_lay.addWidget(dup_info)

        dup_bar = QHBoxLayout()
        dup_bar.setSpacing(8)
        self.dup_summary_lbl = QLabel(tr(self.lang, "dup_scanning"))
        self.dup_summary_lbl.setWordWrap(True)
        self.dup_summary_lbl.setStyleSheet("font-weight: 600;")
        dup_bar.addWidget(self.dup_summary_lbl, stretch=1)

        self.btn_dup_rescan = QPushButton(tr(self.lang, "dup_btn_rescan"))
        self.btn_dup_rescan.setObjectName("primaryBtn")
        self.btn_dup_rescan.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_dup_rescan.clicked.connect(lambda: self.run_duplicate_scan())
        dup_bar.addWidget(self.btn_dup_rescan)
        d_lay.addLayout(dup_bar)

        self.dup_scroll = QScrollArea()
        self.dup_scroll.setWidgetResizable(True)
        self.dup_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.dup_scroll.viewport().setObjectName("cellBox")
        self.dup_cards_host = QWidget()
        self.dup_cards_host.setObjectName("cellBox")
        self.dup_cards_lay = QVBoxLayout(self.dup_cards_host)
        self.dup_cards_lay.setContentsMargins(0, 0, 4, 0)
        self.dup_cards_lay.setSpacing(8)
        self.dup_scroll.setWidget(self.dup_cards_host)
        d_lay.addWidget(self.dup_scroll, stretch=1)

        self.diag_tabs.addTab(dup_tab, tr(self.lang, "diag_tab_duplicates").replace("&", "&&"))

        bot = QHBoxLayout()
        self.summary_lbl = QLabel(tr(self.lang, "status_ready"))
        self.summary_lbl.setStyleSheet("font-weight: 600;")
        bot.addWidget(self.summary_lbl, stretch=1)

        btn_close = QPushButton(tr(self.lang, "btn_close"))
        btn_close.clicked.connect(self.accept)
        bot.addWidget(btn_close)
        outer_lay.addLayout(bot)

        self._raw_details: list[str] = [""] * len(self.tools)
        self._row_results: list[tuple[bool, int, str, str] | None] = [None] * len(self.tools)
        self._ok_count = 0
        self._fail_count = 0

        if initial_tab in (self.TAB_E2E, self.TAB_DUPLICATES):
            self.diag_tabs.setCurrentIndex(initial_tab)

        if self._dup_report is not None and getattr(self._dup_report, "lang", self.lang) == self.lang:
            self.render_duplicate_report(self._dup_report)
        elif getattr(self.main_win, "sync_live_environment", True):
            self.run_duplicate_scan()
        elif self._dup_report is not None:
            self.render_duplicate_report(self._dup_report)
        else:
            self.render_duplicate_report(DuplicateScanReport(lang=self.lang))

        self.start_tests(force_dry_run=False)

    # --- TAB 1: DUPLICATE SCANNER ACTIONS ---
    @staticmethod
    def _qt_tab_label(text: str) -> str:
        return (text or "").replace("&", "&&")

    def _update_dup_tab_title(self, issue_count: int) -> None:
        if issue_count > 0:
            raw_lbl = tr(self.lang, "diag_tab_duplicates_cnt", n=issue_count)
        else:
            raw_lbl = tr(self.lang, "diag_tab_duplicates")
        self.diag_tabs.setTabText(self.TAB_DUPLICATES, self._qt_tab_label(raw_lbl))

    def run_duplicate_scan(self, home_dir: pathlib.Path | None = None) -> None:
        if self._dup_scanning:
            return
        if home_dir is not None:
            self._dup_home_dir = home_dir
        eff_home = home_dir if home_dir is not None else self._dup_home_dir
        self._dup_scanning = True
        self.btn_dup_rescan.setEnabled(False)
        self.dup_summary_lbl.setText(tr(self.lang, "dup_scanning"))
        tools_snap = copy.deepcopy(self.main_win.tools)
        data_dir_snap = self.main_win.data_dir
        lang_snap = self.lang

        def worker() -> None:
            rep = DuplicateScanReport(lang=lang_snap)
            try:
                rep = scan_duplicate_configs_and_bloat(
                    tools_snap,
                    home_dir=eff_home,
                    data_dir=data_dir_snap,
                    lang=lang_snap,
                )
            finally:
                self._dup_scanning = False
                safe_emit(self._bridge.dup_scan_done, rep)

        threading.Thread(target=worker, daemon=True).start()

    def _on_dup_scan_done(self, report: DuplicateScanReport) -> None:
        self.btn_dup_rescan.setEnabled(True)
        self.main_win._on_duplicate_scan_done(report)
        self.render_duplicate_report(report)

    def render_duplicate_report(self, report: DuplicateScanReport) -> None:
        """Render all detected duplicate & token-bloat issues as actionable cards."""
        self._dup_report = report
        while self.dup_cards_lay.count():
            item = self.dup_cards_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.deleteLater()

        cnt = len(report.issues)
        self._update_dup_tab_title(cnt)
        is_light = self.main_win.meta.get("theme", "dark") == "light"
        muted_col = "#64748b" if is_light else "#94a3b8"

        if cnt == 0:
            self.dup_summary_lbl.setText(
                tr(self.lang, "dup_summary_clean", plugins=report.native_plugin_count)
            )
            self.dup_summary_lbl.setStyleSheet("color: #22c55e; font-weight: 600;")
            empty_card = QFrame(self.dup_cards_host)
            empty_card.setObjectName("card")
            e_lay = QVBoxLayout(empty_card)
            e_lay.setContentsMargins(16, 20, 16, 20)
            e_lbl = QLabel(tr(self.lang, "dup_empty_state"))
            e_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            e_lbl.setWordWrap(True)
            e_lbl.setStyleSheet(f"color: {muted_col};")
            e_lay.addWidget(e_lbl)
            self.dup_cards_lay.addWidget(empty_card)
            self._append_disabled_backups_section(report, muted_col)
            self.dup_cards_lay.addStretch()
            return

        self.dup_summary_lbl.setText(
            tr(
                self.lang,
                "dup_summary_found",
                n=cnt,
                tok=fmt_tokens(report.total_wasted_tokens_est),
                plugins=report.native_plugin_count,
            )
        )
        self.dup_summary_lbl.setStyleSheet("color: #f59e0b; font-weight: 700;")

        cat_meta = {
            "direct_config_conflict": (
                tr(self.lang, "dup_cat_direct"),
                "background-color: #fef2f2; color: #b91c1c; border: 1px solid #fecaca;"
                if is_light
                else "background-color: #2b1215; color: #fca5a5; border: 1px solid #7f1d1d;",
            ),
            "aiconomy_native_conflict": (
                tr(self.lang, "dup_cat_aiconomy"),
                "background-color: #fffbeb; color: #b45309; border: 1px solid #fde68a;"
                if is_light
                else "background-color: #291d09; color: #fcd34d; border: 1px solid #78350f;",
            ),
            "intra_editor_bloat": (
                tr(self.lang, "dup_cat_bloat"),
                "background-color: #eff6ff; color: #1d4ed8; border: 1px solid #bfdbfe;"
                if is_light
                else "background-color: #132036; color: #93c5fd; border: 1px solid #1e3a5f;",
            ),
        }

        for issue in report.issues:
            card = QFrame(self.dup_cards_host)
            card.setObjectName("card")
            c_lay = QHBoxLayout(card)
            c_lay.setContentsMargins(12, 9, 12, 9)
            c_lay.setSpacing(10)

            left = QVBoxLayout()
            left.setSpacing(4)
            hdr = QHBoxLayout()
            hdr.setSpacing(6)

            cat_lbl_txt, cat_css = cat_meta.get(issue.category, (issue.category, ""))
            badge = QLabel(cat_lbl_txt)
            badge.setStyleSheet(f"{cat_css} border-radius: 4px; padding: 1px 6px; font-size: 10px; font-weight: 700;")
            hdr.addWidget(badge)

            tok_badge = QLabel(tr(self.lang, "dup_tok_est_badge", tok=fmt_tokens(issue.wasted_tokens_est)))
            tok_badge.setStyleSheet("color: #f59e0b; font-family: Consolas, monospace; font-size: 10.5px; font-weight: 700;")
            hdr.addWidget(tok_badge)

            title_lbl = QLabel(f"<b>{html.escape(issue.title)}</b>")
            title_lbl.setWordWrap(True)
            hdr.addWidget(title_lbl, stretch=1)
            left.addLayout(hdr)

            det_lbl = QLabel(issue.detail)
            det_lbl.setWordWrap(True)
            det_lbl.setStyleSheet(f"color: {muted_col}; font-size: 11px;")
            left.addWidget(det_lbl)

            if issue.category == "intra_editor_bloat" and issue.native_plugin_targets:
                targets = list(issue.native_plugin_targets)
                shown_targets = targets[:4]
                for tgt in shown_targets:
                    t_row = QHBoxLayout()
                    t_row.setSpacing(6)
                    t_row.setContentsMargins(0, 2, 0, 0)
                    p_name = str(tgt.get("display_name") or tgt.get("plugin_id") or "")
                    p_dir = str(tgt.get("plugin_dir") or "")
                    p_meta = tr(
                        self.lang,
                        "dup_plugin_meta_counts",
                        skills=int(tgt.get("skill_count", 0) or 0),
                        mcps=int(tgt.get("mcp_count", 0) or 0),
                    )
                    p_lbl = QLabel(f"• <b>{html.escape(p_name)}</b> <span style='color:{muted_col};'>({html.escape(p_meta)})</span>")
                    p_lbl.setStyleSheet("font-size: 11px;")
                    t_row.addWidget(p_lbl, stretch=1)

                    b_dis_ag = QPushButton(tr(self.lang, "dup_btn_disable_agent"))
                    b_dis_ag.setToolTip(tr(self.lang, "dup_btn_disable_agent_tip"))
                    b_dis_ag.setCursor(Qt.CursorShape.PointingHandCursor)
                    b_dis_ag.setStyleSheet("padding: 2px 8px; font-size: 11px;")
                    b_dis_ag.clicked.connect(lambda _=False, p=p_dir: self._handle_disable_native_plugin(p))
                    t_row.addWidget(b_dis_ag)

                    b_bak = QPushButton(tr(self.lang, "dup_btn_backup_plugin"))
                    b_bak.setToolTip(tr(self.lang, "dup_btn_backup_plugin_tip"))
                    b_bak.setCursor(Qt.CursorShape.PointingHandCursor)
                    b_bak.setStyleSheet("padding: 2px 8px; font-size: 11px;")
                    b_bak.clicked.connect(lambda _=False, p=p_dir: self._handle_backup_native_plugin(p))
                    t_row.addWidget(b_bak)
                    left.addLayout(t_row)

            c_lay.addLayout(left, stretch=1)

            btns = QVBoxLayout()
            btns.setSpacing(5)
            if issue.category == "direct_config_conflict":
                btn_clean = QPushButton(tr(self.lang, "dup_btn_clean_cfg"))
                btn_clean.setObjectName("warnBtn")
                btn_clean.setCursor(Qt.CursorShape.PointingHandCursor)
                btn_clean.clicked.connect(lambda _=False, iss=issue: self._handle_clean_direct_conflict(iss))
                btns.addWidget(btn_clean)
            elif issue.category == "aiconomy_native_conflict":
                if issue.native_plugin_dir and pathlib.Path(issue.native_plugin_dir).is_dir():
                    btn_dis_agent = QPushButton(tr(self.lang, "dup_btn_disable_agent"))
                    btn_dis_agent.setObjectName("primaryBtn")
                    btn_dis_agent.setToolTip(tr(self.lang, "dup_btn_disable_agent_tip"))
                    btn_dis_agent.setCursor(Qt.CursorShape.PointingHandCursor)
                    btn_dis_agent.clicked.connect(
                        lambda _=False, p=issue.native_plugin_dir: self._handle_disable_native_plugin(p)
                    )
                    btns.addWidget(btn_dis_agent)

                btn_dis = QPushButton(tr(self.lang, "dup_btn_disable_aiconomy"))
                btn_dis.setCursor(Qt.CursorShape.PointingHandCursor)
                btn_dis.clicked.connect(lambda _=False, iss=issue: self._handle_disable_aiconomy_copy(iss))
                btns.addWidget(btn_dis)

                if issue.native_plugin_dir and pathlib.Path(issue.native_plugin_dir).is_dir():
                    btn_bak = QPushButton(tr(self.lang, "dup_btn_backup_plugin"))
                    btn_bak.setToolTip(tr(self.lang, "dup_btn_backup_plugin_tip"))
                    btn_bak.setCursor(Qt.CursorShape.PointingHandCursor)
                    btn_bak.clicked.connect(
                        lambda _=False, p=issue.native_plugin_dir: self._handle_backup_native_plugin(p)
                    )
                    btns.addWidget(btn_bak)
            else:
                if issue.native_plugin_targets and len(issue.native_plugin_targets) > 4:
                    btn_all = QPushButton(tr(self.lang, "dup_btn_manage_all_plugins", n=len(issue.native_plugin_targets)))
                    btn_all.setObjectName("primaryBtn")
                    btn_all.setCursor(Qt.CursorShape.PointingHandCursor)
                    btn_all.clicked.connect(
                        lambda _=False, tgts=list(issue.native_plugin_targets): self._open_manage_native_plugins_dialog(tgts)
                    )
                    btns.addWidget(btn_all)
                if issue.native_plugin_dir and pathlib.Path(issue.native_plugin_dir).is_dir():
                    btn_dir = QPushButton(tr(self.lang, "dup_btn_open_folder"))
                    btn_dir.setCursor(Qt.CursorShape.PointingHandCursor)
                    btn_dir.clicked.connect(lambda _=False, p=issue.native_plugin_dir: self._open_plugin_folder(p))
                    btns.addWidget(btn_dir)
            btns.addStretch()
            c_lay.addLayout(btns)
            self.dup_cards_lay.addWidget(card)

        self._append_disabled_backups_section(report, muted_col)
        self.dup_cards_lay.addStretch()

    def _append_disabled_backups_section(self, report: DuplicateScanReport, muted_col: str) -> None:
        backups = list(getattr(report, "disabled_backups", []) or [])
        if not backups:
            return
        sec_card = QFrame(self.dup_cards_host)
        sec_card.setObjectName("card")
        s_lay = QVBoxLayout(sec_card)
        s_lay.setContentsMargins(12, 10, 12, 10)
        s_lay.setSpacing(6)
        hdr = QLabel(f"<b>{html.escape(tr(self.lang, 'dup_disabled_section_hdr', n=len(backups)))}</b>")
        s_lay.addWidget(hdr)
        for bk in backups:
            row = QHBoxLayout()
            row.setSpacing(8)
            ed = str(bk.get("editor") or "")
            pid = str(bk.get("plugin_id") or "")
            bname = str(bk.get("backup_name") or "")
            bdir = str(bk.get("backup_dir") or "")
            lbl = QLabel(f"[{html.escape(ed)}] <b>{html.escape(pid)}</b> <span style='color:{muted_col};'>({html.escape(bname)})</span>")
            lbl.setStyleSheet("font-size: 11px;")
            row.addWidget(lbl, stretch=1)
            btn_res = QPushButton(tr(self.lang, "dup_btn_restore_plugin"))
            btn_res.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_res.setStyleSheet("padding: 2px 10px; font-size: 11px;")
            btn_res.clicked.connect(lambda _=False, p=bdir: self._handle_restore_native_plugin(p))
            row.addWidget(btn_res)
            s_lay.addLayout(row)
        self.dup_cards_lay.addWidget(sec_card)

    def _handle_disable_native_plugin(self, plugin_dir: str) -> None:
        ok, msg, _dest = disable_native_plugin_to_backup(plugin_dir, lang=self.lang)
        self.main_win.logs.add("INFO" if ok else "WARN", tr(self.lang, "log_src_dup"), msg)
        self.main_win._refresh_logs_tab()
        self.main_win.set_status(msg)
        self.summary_lbl.setText(msg)
        if not ok and self.isVisible():
            QMessageBox.warning(self, tr(self.lang, "diag_tab_duplicates"), msg)
        self.run_duplicate_scan()

    def _handle_backup_native_plugin(self, plugin_dir: str) -> None:
        ok, msg, _dest = backup_native_plugin_dir(plugin_dir, lang=self.lang)
        self.main_win.logs.add("INFO" if ok else "WARN", tr(self.lang, "log_src_dup"), msg)
        self.main_win._refresh_logs_tab()
        self.main_win.set_status(msg)
        self.summary_lbl.setText(msg)
        if not ok and self.isVisible():
            QMessageBox.warning(self, tr(self.lang, "diag_tab_duplicates"), msg)

    def _handle_restore_native_plugin(self, backup_dir: str) -> None:
        ok, msg = restore_disabled_native_plugin(backup_dir, lang=self.lang)
        self.main_win.logs.add("INFO" if ok else "WARN", tr(self.lang, "log_src_dup"), msg)
        self.main_win._refresh_logs_tab()
        self.main_win.set_status(msg)
        self.summary_lbl.setText(msg)
        if not ok and self.isVisible():
            QMessageBox.warning(self, tr(self.lang, "diag_tab_duplicates"), msg)
        self.run_duplicate_scan()

    def _open_manage_native_plugins_dialog(self, targets: list[dict[str, object]]) -> None:
        dlg = QDialog(self)
        dlg.setWindowTitle(tr(self.lang, "dup_manage_all_title"))
        dlg.resize(680, 480)
        lay = QVBoxLayout(dlg)
        lay.setSpacing(8)
        info = QLabel(tr(self.lang, "dup_manage_all_desc"))
        info.setWordWrap(True)
        lay.addWidget(info)

        scroll = QScrollArea(dlg)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        host = QWidget(scroll)
        h_lay = QVBoxLayout(host)
        h_lay.setSpacing(6)
        is_light = self.main_win.meta.get("theme", "dark") == "light"
        muted_col = "#64748b" if is_light else "#94a3b8"

        for tgt in targets:
            row_card = QFrame(host)
            row_card.setObjectName("card")
            r_lay = QHBoxLayout(row_card)
            r_lay.setContentsMargins(10, 7, 10, 7)
            r_lay.setSpacing(8)
            p_name = str(tgt.get("display_name") or tgt.get("plugin_id") or "")
            p_dir = str(tgt.get("plugin_dir") or "")
            p_meta = tr(
                self.lang,
                "dup_plugin_meta_counts",
                skills=int(tgt.get("skill_count", 0) or 0),
                mcps=int(tgt.get("mcp_count", 0) or 0),
            )
            lbl = QLabel(f"<b>{html.escape(p_name)}</b> <span style='color:{muted_col};'>({html.escape(p_meta)})</span>")
            r_lay.addWidget(lbl, stretch=1)

            b_dis = QPushButton(tr(self.lang, "dup_btn_disable_agent"))
            b_dis.setObjectName("warnBtn")
            b_dis.setCursor(Qt.CursorShape.PointingHandCursor)

            def _do_dis(_checked: bool = False, p: str = p_dir, rc: QFrame = row_card) -> None:
                ok, msg, _dst = disable_native_plugin_to_backup(p, lang=self.lang)
                self.main_win.logs.add("INFO" if ok else "WARN", tr(self.lang, "log_src_dup"), msg)
                self.main_win._refresh_logs_tab()
                self.main_win.set_status(msg)
                if ok:
                    rc.hide()
                else:
                    QMessageBox.warning(dlg, tr(self.lang, "dup_manage_all_title"), msg)

            b_dis.clicked.connect(_do_dis)
            r_lay.addWidget(b_dis)

            b_bak = QPushButton(tr(self.lang, "dup_btn_backup_plugin"))
            b_bak.setCursor(Qt.CursorShape.PointingHandCursor)
            b_bak.clicked.connect(lambda _=False, p=p_dir: self._handle_backup_native_plugin(p))
            r_lay.addWidget(b_bak)
            h_lay.addWidget(row_card)

        h_lay.addStretch()
        scroll.setWidget(host)
        lay.addWidget(scroll, stretch=1)

        btn_done = QPushButton(tr(self.lang, "btn_close"))
        btn_done.clicked.connect(dlg.accept)
        lay.addWidget(btn_done, alignment=Qt.AlignmentFlag.AlignRight)
        dlg.exec()
        self.run_duplicate_scan()

    def _handle_clean_direct_conflict(self, issue: DuplicateIssue) -> None:
        ok, msg = clean_direct_config_conflict(
            issue.config_path,
            issue.server_key,
            issue.config_format,
            lang=self.lang,
        )
        self.main_win.logs.add("INFO" if ok else "WARN", tr(self.lang, "log_src_dup"), msg)
        self.main_win._refresh_logs_tab()
        self.main_win.set_status(msg)
        self.summary_lbl.setText(msg)
        if not ok and self.isVisible():
            QMessageBox.warning(self, tr(self.lang, "diag_tab_duplicates"), msg)
        self.run_duplicate_scan()

    def _handle_disable_aiconomy_copy(self, issue: DuplicateIssue) -> None:
        tool = next((t for t in self.main_win.tools if t.id == issue.aiconomy_tool_id), None)
        if tool is None:
            return
        if tool.enabled:
            self.main_win._toggle_tool(tool, prompt_missing_key=False)
        msg = tr(self.lang, "dup_msg_disabled_tool", name=tool.name)
        self.main_win.logs.add("INFO", tr(self.lang, "log_src_dup"), msg)
        self.main_win._refresh_logs_tab()
        self.main_win.set_status(msg)
        self.summary_lbl.setText(msg)
        if getattr(self.main_win, "sync_live_environment", False):
            QTimer.singleShot(650, self, lambda: self.run_duplicate_scan())
        else:
            self.run_duplicate_scan()

    def _handle_manage_in_aiconomy_guide(self, issue: DuplicateIssue) -> None:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Information)
        box.setWindowTitle(tr(self.lang, "dup_manage_guide_title"))
        box.setText(
            tr(
                self.lang,
                "dup_manage_guide_body",
                tool=issue.aiconomy_tool_name or issue.aiconomy_tool_id,
                editor=issue.editor,
                plugin=issue.native_plugin_id,
                path=issue.native_plugin_dir or "—",
            )
        )
        btn_open = None
        if issue.native_plugin_dir and pathlib.Path(issue.native_plugin_dir).is_dir():
            btn_open = box.addButton(tr(self.lang, "dup_btn_open_folder"), QMessageBox.ButtonRole.ActionRole)
        box.addButton(tr(self.lang, "btn_close"), QMessageBox.ButtonRole.AcceptRole)
        box.exec()
        if btn_open is not None and box.clickedButton() == btn_open:
            self._open_plugin_folder(issue.native_plugin_dir)

    def _open_plugin_folder(self, folder_path: str) -> None:
        p = pathlib.Path(folder_path)
        if not p.is_dir():
            return
        try:
            if hasattr(os, "startfile"):
                os.startfile(str(p))  # type: ignore[attr-defined]
            else:
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))
        except OSError:
            pass

    # --- TAB 0: E2E CONNECTION TESTS ---
    def _populate_client_combo(self) -> None:
        cur_data = self.client_cmb.currentData() if self.client_cmb.count() else "ALL"
        inst = set(getattr(self.main_win, "installed_clients", set()) or set())
        active_on_tools = {
            c
            for t in self.main_win.workspace_tools()
            if t.enabled
            for c, on in t.clients.items()
            if on
        }
        relevant = inst | active_on_tools
        if not relevant:
            relevant = {c for c, _ in AI_CLIENTS}
        self.client_cmb.blockSignals(True)
        self.client_cmb.clear()
        self.client_cmb.addItem(tr(self.lang, "diag_target_all"), "ALL")
        for code, full_name in AI_CLIENTS:
            if code in relevant:
                self.client_cmb.addItem(f"{full_name} ({code})", code)
        idx = self.client_cmb.findData(cur_data)
        self.client_cmb.setCurrentIndex(max(0, idx))
        self.client_cmb.blockSignals(False)

    def _rebuild_port_bar(self) -> None:
        while self.port_btns_lay.count():
            item = self.port_btns_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        port_targets: list[tuple[int, str]] = []
        seen_ports: set[int] = set()
        short_port_names = {
            "unity_mcp": "Unity",
            "blender_mcp": "Blender",
            "serena": "Serena",
            "trellis": "TRELLIS",
        }
        for wt in self.main_win.workspace_tools():
            if not wt.port:
                continue
            p_num = int(wt.port)
            if p_num in seen_ports:
                continue
            is_enabled = bool(wt.enabled)
            has_live_listener = False
            if not is_enabled:
                if getattr(self.main_win, "sync_live_environment", True):
                    pid_owner, _ = find_port_owner(p_num)
                    has_live_listener = bool(pid_owner)
                if not has_live_listener:
                    continue
            seen_ports.add(p_num)
            short_nm = short_port_names.get(wt.id, wt.name.split()[0])
            port_targets.append((p_num, short_nm))

        if not port_targets:
            self.port_card.hide()
            return

        for port_num, name in port_targets:
            pb = QPushButton(tr(self.lang, "diag_port_btn", port=port_num, name=name))
            pb.clicked.connect(lambda _=False, p=port_num: self.main_win._handle_kill_zombie_port(p, parent_widget=self))
            self.port_btns_lay.addWidget(pb)
        self.port_card.show()

    def copy_diagnostics_report(self, enabled_only: bool = True) -> None:
        """Copy the actual live Diagnostics E2E test results (including failed stderr details) to clipboard."""
        now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        target_lbl = self.client_cmb.currentText()
        lines = [
            f"=== AIconomy Diagnostics Report ({now_str}) ===",
            f"Target: {target_lbl} | Result: {self._ok_count} passed, {self._fail_count} failed ({len(self.tools)} tested)",
        ]
        if self.client_cfg_lbl.isVisible() and self.client_cfg_lbl.text().strip():
            lines.append(f"Config: {self.client_cfg_lbl.text().strip()}")
        lines.append("")
        for idx, t in enumerate(self.tools):
            res = self._row_results[idx] if idx < len(self._row_results) else None
            ver_s = f"v{t.version.strip().lstrip('vV')}"
            port_s = f" · :{t.port}" if t.port else ""
            if res is not None:
                ok, ms, msg, badge = res
                tag = "PASS" if ok else ("FAIL" if badge == "fail" else badge.upper())
                ms_s = f" ({ms}ms)" if ms >= 0 else ""
                lines.append(f"{idx + 1}. [{tag}] {t.name} ({ver_s}{port_s}){ms_s} — {msg}")
                raw = (self._raw_details[idx] or "").strip() if idx < len(self._raw_details) else ""
                if not ok and raw:
                    for raw_l in raw.splitlines()[:8]:
                        lines.append(f"     {raw_l}")
            else:
                st_txt = self.tbl.item(idx, 1).text() if self.tbl.item(idx, 1) else "—"
                det_txt = self.tbl.item(idx, 3).text() if self.tbl.item(idx, 3) else ""
                lines.append(f"{idx + 1}. [{st_txt}] {t.name} ({ver_s}{port_s}) — {det_txt}")

        if not enabled_only:
            disabled_ws = [t for t in self.main_win.workspace_tools() if not t.enabled]
            if disabled_ws:
                lines.append("")
                lines.append(f"Disabled workspace tools ({len(disabled_ws)}):")
                for dt_tool in sorted(disabled_ws, key=lambda x: x.name.lower()):
                    lines.append(f"  - [OFF] {dt_tool.name} (v{dt_tool.version.strip().lstrip('vV')})")

        QApplication.clipboard().setText("\n".join(lines))
        cnt = len(self.tools) if enabled_only else len(self.main_win.workspace_tools())
        self.main_win.set_status(tr(self.lang, "msg_report_copied", n=cnt))
        self.summary_lbl.setText(tr(self.lang, "msg_report_copied", n=cnt))

    def _selected_client_code(self) -> str:
        return str(self.client_cmb.currentData() or "ALL")

    def _handle_start_and_retest(self) -> None:
        if self.main_win._runtime_state == "stopped":
            self.main_win.start_all_tools()
            self.btn_start_now.setEnabled(False)
            self.summary_lbl.setText(tr(self.lang, "msg_tools_starting"))

            def _poll_ready() -> None:
                if not self.isVisible():
                    return
                if self.main_win._runtime_state == "running":
                    self.btn_start_now.setEnabled(True)
                    self.start_tests(force_dry_run=False)
                elif self.main_win._runtime_state == "starting":
                    QTimer.singleShot(350, self, _poll_ready)
                else:
                    self.btn_start_now.setEnabled(True)

            QTimer.singleShot(350, self, _poll_ready)
        elif self.main_win._runtime_state == "running":
            self.start_tests(force_dry_run=False)

    def start_tests(self, force_dry_run: bool = False, interrupt_running: bool = False) -> None:
        if self._running and not interrupt_running:
            return
        self._run_gen += 1
        cur_gen = self._run_gen
        self._populate_client_combo()
        self._rebuild_port_bar()
        self.tools = [copy.deepcopy(t) for t in self.main_win.tools if getattr(t, "in_workspace", True) and t.enabled]
        self.tbl.setRowCount(len(self.tools))
        self._running = True
        self._ok_count = 0
        self._fail_count = 0
        self.btn_retest.setEnabled(False)
        self._raw_details = [""] * len(self.tools)
        self._row_results = [None] * len(self.tools)

        is_rt_running = self.main_win._runtime_state == "running"
        target_client = self._selected_client_code()
        self.btn_retest.setText(tr(self.lang, "diag_btn_retest" if is_rt_running else "diag_btn_dryrun"))

        if not self.tools:
            self.btn_start_now.hide()
            self.client_cfg_lbl.hide()
            self.summary_lbl.setText(tr(self.lang, "diag_no_enabled"))
            self._running = False
            self.btn_retest.setEnabled(True)
            return

        if not is_rt_running and not force_dry_run:
            self.btn_start_now.show()
            self.btn_start_now.setEnabled(self.main_win._runtime_state == "stopped")
            self.client_cfg_lbl.hide()
            stopped_lbl = tr(self.lang, "st_stopped_standby")
            stopped_det = tr(self.lang, "diag_stopped_row")
            for r, t in enumerate(self.tools):
                self.tbl.setItem(r, 0, QTableWidgetItem(t.name))
                st_item = QTableWidgetItem(stopped_lbl)
                st_item.setForeground(QColor("#f59e0b"))
                self.tbl.setItem(r, 1, st_item)
                self.tbl.setItem(r, 2, QTableWidgetItem("—"))
                self.tbl.setItem(r, 3, QTableWidgetItem(stopped_det))
                self._raw_details[r] = tr(self.lang, "diag_stopped_banner")
            self.summary_lbl.setText(tr(self.lang, "diag_stopped_banner"))
            self._running = False
            self.btn_retest.setEnabled(True)
            return

        if is_rt_running:
            self.btn_start_now.hide()
        else:
            self.btn_start_now.show()
            self.btn_start_now.setEnabled(self.main_win._runtime_state == "stopped")

        if target_client == "ALL":
            self.client_cfg_lbl.hide()

        self.summary_lbl.setText(tr(self.lang, "diag_running", n=len(self.tools)))
        for r, t in enumerate(self.tools):
            self.tbl.setItem(r, 0, QTableWidgetItem(t.name))
            self.tbl.setItem(r, 1, QTableWidgetItem(tr(self.lang, "diag_waiting")))
            self.tbl.setItem(r, 2, QTableWidgetItem("—"))
            self.tbl.setItem(r, 3, QTableWidgetItem(tr(self.lang, "diag_trying")))

        snap = list(self.tools)
        proj = dict(self.main_win.projects_map)
        sk = len(self.main_win.active_skills)
        lang = self.lang
        rt_active = bool(is_rt_running)
        client_snap = target_client

        def worker() -> None:
            from ...diagnostics import measure_tool_schema_tokens
            from ...tokens import schema_cache_key

            if client_snap != "ALL":
                parse_ok, cfg_msg, _act, _dis, _cpath = inspect_client_config_file(
                    client_snap, projects_map=proj, lang=lang
                )
                banner_txt = f"[{client_snap}] {cfg_msg}"
                if parse_ok and rt_active:
                    banner_txt = f"{banner_txt}  —  {tr(lang, 'diag_client_reload_hint')}"
                safe_emit(self._bridge.conn_test_cfg, cur_gen, parse_ok, banner_txt)

            measured: dict[str, int] = {}
            for idx, t in enumerate(snap):
                if cur_gen != self._run_gen:
                    return
                ok, ms, msg, raw, badge = test_tool_for_client_e2e(
                    t,
                    client_snap,
                    self.main_win.vault,
                    proj,
                    sk,
                    runtime_active=rt_active,
                    lang=lang,
                )
                if cur_gen != self._run_gen:
                    return
                safe_emit(self._bridge.conn_test_row, cur_gen, idx, ok, ms, msg, raw, badge)
                if ok and rt_active and client_snap == "ALL" and normalize_tool_kind(t.kind) == "http" and t.port:
                    tok_val = measure_tool_schema_tokens(t, self.main_win.vault)
                    if isinstance(tok_val, int) and tok_val > 0:
                        measured[schema_cache_key(t)] = tok_val
            if measured and cur_gen == self._run_gen:
                safe_emit(self.main_win.bridge.schema_measure_done, measured, len(measured))
            safe_emit(self._bridge.conn_test_done, cur_gen, not rt_active)

        threading.Thread(target=worker, daemon=True).start()

    def _on_client_cfg_status(self, gen: int, parse_ok: bool, msg: str) -> None:
        if gen != self._run_gen:
            return
        self.client_cfg_lbl.setText(msg)
        if parse_ok:
            self.client_cfg_lbl.setStyleSheet(
                "padding: 6px 10px; border-radius: 6px; font-weight: 600; "
                "background: rgba(16, 185, 129, 0.14); color: #34d399; border: 1px solid rgba(16, 185, 129, 0.35);"
            )
        else:
            self.client_cfg_lbl.setStyleSheet(
                "padding: 6px 10px; border-radius: 6px; font-weight: 600; "
                "background: rgba(239, 68, 68, 0.14); color: #f87171; border: 1px solid rgba(239, 68, 68, 0.4);"
            )
            self.main_win.logs.add("ERR", self._selected_client_code(), msg, msg)
            self.main_win._refresh_logs_tab()
        self.client_cfg_lbl.show()

    def _on_row_result(self, gen: int, row: int, ok: bool, ms: int, msg: str, raw: str, badge_state: str) -> None:
        if gen != self._run_gen or row < 0 or row >= len(self.tools):
            return
        self._raw_details[row] = raw
        if row < len(self._row_results):
            self._row_results[row] = (ok, ms, msg, badge_state)
        if ok:
            self._ok_count += 1
        else:
            self._fail_count += 1
            t_obj = self.tools[row]
            self.main_win.logs.add(
                "WARN",
                t_obj.name,
                tr(self.lang, "log_diag_fail", msg=msg),
                raw or msg,
                t_obj.port,
            )
            self.main_win._refresh_logs_tab()

        badge_map = {
            "pass": (tr(self.lang, "diag_pass"), "#22c55e"),
            "ready_stopped": (tr(self.lang, "diag_st_ready_stopped"), "#38bdf8"),
            "stopped": (tr(self.lang, "st_stopped_standby"), "#f59e0b"),
            "off_client": (tr(self.lang, "diag_st_off_client"), "#94a3b8"),
            "fail": (tr(self.lang, "diag_fail"), "#ef4444"),
        }
        st_lbl, st_col = badge_map.get(badge_state, (tr(self.lang, "diag_pass" if ok else "diag_fail"), "#22c55e" if ok else "#ef4444"))
        st_item = QTableWidgetItem(st_lbl)
        st_item.setForeground(QColor(st_col))
        self.tbl.setItem(row, 1, st_item)
        self.tbl.setItem(row, 2, QTableWidgetItem(f"{ms}ms" if ms >= 0 else "—"))
        self.tbl.setItem(row, 3, QTableWidgetItem(msg))

    def _on_all_done(self, gen: int, was_dry_run: bool) -> None:
        if gen != self._run_gen:
            return
        self._running = False
        self.btn_retest.setEnabled(True)
        key = "diag_done_stopped" if was_dry_run else "diag_done"
        self.summary_lbl.setText(
            tr(self.lang, key, ok=self._ok_count, fail=self._fail_count, tot=len(self.tools))
        )

    def _on_row_selected(self) -> None:
        idxs = self.tbl.selectionModel().selectedRows()
        if not idxs:
            return
        r = idxs[0].row()
        if 0 <= r < len(self._raw_details):
            self.detail_box.setPlainText(self._raw_details[r])

    def done(self, result: int) -> None:
        self._run_gen += 1
        self._running = False
        super().done(result)

    def closeEvent(self, event: object) -> None:  # noqa: N802
        self._run_gen += 1
        self._running = False
        super().closeEvent(event)  # type: ignore[arg-type]
