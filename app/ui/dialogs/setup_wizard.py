"""Setup & Readiness Center dialog: guides beginners from zero installs to full Unity/Blender/AI readiness."""
from __future__ import annotations

import pathlib
import threading
import time
from typing import TYPE_CHECKING, Callable

from PySide6.QtCore import QEvent, QTimer, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ...environment import (
    EnvironmentSnapshot,
    WINGET_IDS,
    active_oauth_cli_runtimes,
    enable_unity_mcp_auto_start,
    find_android_studio_exe,
    initialize_ai_client_config,
    inspect_full_environment,
    install_and_enable_blender_addon,
    install_unity_mcp_server,
    install_unity_mcp_upm_package,
    install_uv_windows,
    install_winget_package,
    launch_ai_client_app,
    launch_android_studio,
    open_official_download,
    required_runtimes_for_tools,
    run_auto_setup_fixes,
)
from ...host_apps import _find_renderdoc_exe, is_unity_project_dir, launch_host_app_for_tool
from ...i18n import tr
from ...mcp_config import unique_project_key
from ..workers import WorkerBridge, safe_emit

if TYPE_CHECKING:
    from ..main_window import MainWindow


class SetupWizardDialog(QDialog):
    """Unified Setup & Readiness Center for AI editors, runtimes (uv/Node/Git), Unity, and Blender."""

    def __init__(
        self,
        parent: "MainWindow",
        initial_snapshot: EnvironmentSnapshot | None = None,
    ) -> None:
        super().__init__(parent)
        self.main_win = parent
        self.lang = parent.lang
        self._busy = False
        self._cancel_event: threading.Event | None = None
        self._last_action_msg = ""
        self._awaiting_external_rescan = False
        self._last_auto_rescan_ts = 0.0
        self._show_other_clients = False
        self._show_all_runtimes = False
        self._show_all_engines = False
        self._snapshot: EnvironmentSnapshot | None = initial_snapshot
        self._bridge = WorkerBridge(self)
        self._bridge.env_scan_done.connect(self._on_scan_done)
        self._bridge.setup_action_progress.connect(self._on_action_progress)
        self._bridge.setup_action_done.connect(self._on_action_done)

        self.setWindowTitle(tr(self.lang, "setup_title"))
        self.setMinimumSize(760, 560)
        self.resize(840, 650)

        root = QVBoxLayout(self)
        root.setSpacing(10)

        intro = QLabel(tr(self.lang, "setup_desc"))
        intro.setWordWrap(True)
        root.addWidget(intro)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.viewport().setObjectName("cellBox")

        self.body_host = QWidget()
        self.body_host.setObjectName("cellBox")
        self.body_lay = QVBoxLayout(self.body_host)
        self.body_lay.setContentsMargins(0, 0, 6, 0)
        self.body_lay.setSpacing(10)
        self.scroll.setWidget(self.body_host)
        root.addWidget(self.scroll, stretch=1)

        self.prog = QProgressBar()
        self.prog.setRange(0, 0)
        self.prog.setFixedHeight(6)
        self.prog.setTextVisible(False)
        self.prog.hide()
        root.addWidget(self.prog)

        foot = QHBoxLayout()
        foot.setSpacing(8)
        self.status_lbl = QLabel(tr(self.lang, "setup_scanning"))
        self.status_lbl.setWordWrap(True)
        self.status_lbl.setStyleSheet("color: #94a3b8; font-weight: 600;")
        foot.addWidget(self.status_lbl, stretch=1)

        self.btn_stop = QPushButton(tr(self.lang, "btn_stop_install"))
        self.btn_stop.setObjectName("dangerBtn")
        self.btn_stop.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_stop.clicked.connect(self._on_cancel_action)
        self.btn_stop.hide()
        foot.addWidget(self.btn_stop)

        self.btn_auto_fix = QPushButton(tr(self.lang, "setup_btn_auto_fix"))
        self.btn_auto_fix.setObjectName("successBtn")
        self.btn_auto_fix.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_auto_fix.setToolTip(tr(self.lang, "setup_btn_auto_fix_tip"))
        self.btn_auto_fix.clicked.connect(self._run_auto_fix_all)
        foot.addWidget(self.btn_auto_fix)

        self.btn_rescan = QPushButton(tr(self.lang, "setup_btn_rescan"))
        self.btn_rescan.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_rescan.clicked.connect(self.refresh_scan)
        foot.addWidget(self.btn_rescan)

        self.btn_close = QPushButton(tr(self.lang, "btn_close"))
        self.btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_close.clicked.connect(self.accept)
        foot.addWidget(self.btn_close)
        root.addLayout(foot)

        if self._snapshot is not None:
            self._render_snapshot(self._snapshot)
            self.status_lbl.setText(tr(self.lang, "setup_ready_hint"))
        else:
            QTimer.singleShot(50, self, self.refresh_scan)

    def _is_light(self) -> bool:
        return self.main_win.meta.get("theme", "dark") == "light"

    def _pill_style(self, kind: str) -> str:
        is_light = self._is_light()
        if kind == "ok":
            return (
                "background-color: #ecfdf5; color: #047857; border: 1px solid #a7f3d0; border-radius: 4px; padding: 2px 8px; font-size: 11px; font-weight: 700;"
                if is_light
                else "background-color: #0d281e; color: #6ee7b7; border: 1px solid #14533c; border-radius: 4px; padding: 2px 8px; font-size: 11px; font-weight: 700;"
            )
        if kind == "warn":
            return (
                "background-color: #fffbeb; color: #b45309; border: 1px solid #fcd34d; border-radius: 4px; padding: 2px 8px; font-size: 11px; font-weight: 700;"
                if is_light
                else "background-color: #2b1d08; color: #fcd34d; border: 1px solid #78350f; border-radius: 4px; padding: 2px 8px; font-size: 11px; font-weight: 700;"
            )
        return (
            "background-color: #f1f5f9; color: #64748b; border: 1px solid #cbd5e1; border-radius: 4px; padding: 2px 8px; font-size: 11px; font-weight: 600;"
            if is_light
            else "background-color: #141c28; color: #94a3b8; border: 1px solid #263549; border-radius: 4px; padding: 2px 8px; font-size: 11px; font-weight: 600;"
        )

    def _workspace_tool_ids(self) -> set[str]:
        return {t.id for t in self.main_win.workspace_tools()}

    def _required_runtimes_map(self) -> dict[str, list[str]]:
        return required_runtimes_for_tools(self.main_win.workspace_tools())

    def _unity_port(self) -> int:
        u_tool = next((t for t in self.main_win.tools if t.id == "unity_mcp"), None)
        return int(u_tool.port or 8080) if u_tool else 8080

    def _update_auto_fix_btn_state(self) -> None:
        if self._busy:
            self.btn_auto_fix.setEnabled(False)
            return
        if self._snapshot is None:
            self.btn_auto_fix.setEnabled(True)
            return
        req_rts = set(self._required_runtimes_map().keys())
        fix_cnt = self._snapshot.count_auto_fixable(self._workspace_tool_ids(), required_runtimes=req_rts)
        self.btn_auto_fix.setEnabled(fix_cnt > 0)
        if fix_cnt > 0:
            self.btn_auto_fix.setText(f"{tr(self.lang, 'setup_btn_auto_fix')} ({fix_cnt})")
        else:
            self.btn_auto_fix.setText(tr(self.lang, "setup_btn_auto_fix"))

    def _set_busy(self, busy: bool, status_text: str = "", cancellable: bool = False) -> None:
        self._busy = busy
        if busy:
            self.prog.setRange(0, 0)
            self.prog.setFixedHeight(6)
            self.prog.setTextVisible(False)
        else:
            self.prog.setRange(0, 0)
            self.prog.setFixedHeight(6)
            self.prog.setTextVisible(False)
            self._cancel_event = None
        self.prog.setVisible(busy)
        self.btn_stop.setVisible(busy and cancellable)
        self.btn_stop.setEnabled(busy and cancellable)
        self.btn_rescan.setEnabled(not busy)
        self._update_auto_fix_btn_state()
        if status_text:
            self.status_lbl.setText(status_text)

    def _on_cancel_action(self) -> None:
        if self._cancel_event is not None:
            self._cancel_event.set()
            self.btn_stop.setEnabled(False)
            self.status_lbl.setText(tr(self.lang, "msg_stopping_install"))

    def _emit_progress(self, pct: int, text: str) -> None:
        safe_emit(self._bridge.setup_action_progress, int(pct), str(text))

    def _on_action_progress(self, pct: int, text: str) -> None:
        if not self._busy:
            return
        if pct >= 0:
            clamped = max(0, min(100, int(pct)))
            if self.prog.maximum() != 100:
                self.prog.setRange(0, 100)
                self.prog.setFixedHeight(16)
                self.prog.setTextVisible(True)
                self.prog.setFormat("%p%")
            self.prog.setValue(clamped)
        else:
            if self.prog.maximum() != 0:
                self.prog.setRange(0, 0)
                self.prog.setFixedHeight(6)
                self.prog.setTextVisible(False)
        if text:
            self.status_lbl.setText(text)

    def refresh_scan(self) -> None:
        if self._busy:
            return
        self._set_busy(True, tr(self.lang, "setup_scanning"))
        proj_snap = dict(self.main_win.projects_map)

        def worker() -> None:
            snap = inspect_full_environment(proj_snap, fetch_versions=True)
            safe_emit(self._bridge.env_scan_done, snap)

        threading.Thread(target=worker, daemon=True).start()

    def _on_scan_done(self, snap: EnvironmentSnapshot) -> None:
        self._snapshot = snap
        self._set_busy(False)
        self._render_snapshot(snap)
        self.main_win._apply_env_snapshot(snap)
        if self._last_action_msg:
            self.status_lbl.setText(self._last_action_msg)
            self._last_action_msg = ""
        else:
            req_rts = set(self._required_runtimes_map().keys())
            oauth_clis = active_oauth_cli_runtimes(self.main_win.workspace_tools())
            missing_cnt = snap.missing_summary_count(
                self._workspace_tool_ids(), required_runtimes=req_rts, oauth_cli_runtimes=oauth_clis
            )
            if missing_cnt == 0:
                self.status_lbl.setText(tr(self.lang, "setup_all_ok"))
            else:
                self.status_lbl.setText(tr(self.lang, "setup_issues_found", n=missing_cnt))
        self._update_auto_fix_btn_state()

    def _run_bg_action(
        self,
        action_id: str,
        busy_msg: str,
        fn: Callable[[], tuple[bool, str]],
        cancellable: bool = False,
    ) -> None:
        if self._busy:
            return
        self._cancel_event = threading.Event() if cancellable else None
        self._set_busy(True, busy_msg, cancellable=cancellable)

        def worker() -> None:
            try:
                ok, msg = fn()
            except Exception as exc:
                ok, msg = False, str(exc)
            safe_emit(self._bridge.setup_action_done, action_id, ok, msg)

        threading.Thread(target=worker, daemon=True).start()

    def _on_action_done(self, action_id: str, ok: bool, msg: str) -> None:
        self._last_action_msg = msg
        if ok and (
            action_id in ("open_android_studio", "install_unity_hub", "install_blender")
            or action_id.startswith(("wg_", "launch_"))
        ):
            self._awaiting_external_rescan = True
        self._set_busy(False, msg)
        self.main_win.logs.add("INFO" if ok else "WARN", tr(self.lang, "setup_log_src"), msg)
        self.main_win.set_status(msg)
        self.main_win._refresh_logs_tab()
        if ok and getattr(self.main_win, "sync_live_environment", True):
            self.main_win.runtime_ctrl.sync_live_environment_async(target_tools=list(self.main_win.workspace_tools()))
        self.refresh_scan()

    def _run_auto_fix_all(self) -> None:
        proj_snap = dict(self.main_win.projects_map)
        ws_ids = self._workspace_tool_ids()
        req_rts = set(self._required_runtimes_map().keys())
        u_port = self._unity_port()
        lang_snap = self.lang

        def _do() -> tuple[bool, str]:
            ok, notes = run_auto_setup_fixes(
                proj_snap,
                lang=lang_snap,
                workspace_tool_ids=ws_ids,
                required_runtimes=req_rts,
                unity_port=u_port,
            )
            return ok, "  |  ".join(notes)

        self._run_bg_action("auto_fix_all", tr(self.lang, "setup_running_auto"), _do)

    def _on_toggle_show_other_clients(self, checked: bool) -> None:
        self._show_other_clients = bool(checked)
        if self._snapshot is not None:
            self._render_snapshot(self._snapshot)

    def _on_toggle_show_all_runtimes(self, checked: bool) -> None:
        self._show_all_runtimes = bool(checked)
        if self._snapshot is not None:
            self._render_snapshot(self._snapshot)

    def _on_toggle_show_all_engines(self, checked: bool) -> None:
        self._show_all_engines = bool(checked)
        if self._snapshot is not None:
            self._render_snapshot(self._snapshot)

    def _pick_unity_project(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, tr(self.lang, "set_proj_pick"))
        if not folder:
            return
        p_path = pathlib.Path(folder)
        if not is_unity_project_dir(p_path):
            self.status_lbl.setText(tr(self.lang, "setup_unity_invalid_proj"))
            return
        key = unique_project_key(p_path, self.main_win.projects_map)
        self.main_win.projects_map[key] = str(p_path)
        self.main_win._save_state()
        self.main_win._rebuild_project_filter_combo()
        self.main_win._refresh_table()
        self.refresh_scan()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if (
            event.type() == QEvent.Type.ActivationChange
            and self.isActiveWindow()
            and self._awaiting_external_rescan
            and not self._busy
            and (time.monotonic() - self._last_auto_rescan_ts) >= 3.0
        ):
            self._last_auto_rescan_ts = time.monotonic()
            self._awaiting_external_rescan = False
            self.refresh_scan()

    def _open_unity_hub(self, hub_exe: str) -> None:
        from ...host_apps import open_unity_hub

        try:
            if open_unity_hub(hub_exe):
                self._awaiting_external_rescan = True
                self.status_lbl.setText(tr(self.lang, "setup_hub_launched"))
        except Exception as exc:
            self.status_lbl.setText(str(exc))

    def _clear_body(self) -> None:
        while self.body_lay.count():
            item = self.body_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    def _make_section_card(self, title: str, subtitle: str = "") -> tuple[QFrame, QVBoxLayout]:
        card = QFrame()
        card.setObjectName("card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(8)
        hdr = QLabel(f"<b>{title}</b>")
        hdr.setStyleSheet("font-size: 13px;")
        lay.addWidget(hdr)
        if subtitle:
            sub = QLabel(subtitle)
            sub.setWordWrap(True)
            sub.setStyleSheet("color: #94a3b8; font-size: 11px;")
            lay.addWidget(sub)
        return card, lay

    def _add_status_row(
        self,
        parent_lay: QVBoxLayout,
        title: str,
        subtitle: str,
        badge_text: str,
        badge_kind: str,
        buttons: list[tuple[str, str, Callable[[], None]]],
    ) -> None:
        row_w = QWidget()
        row_w.setObjectName("cellBox")
        r = QHBoxLayout(row_w)
        r.setContentsMargins(0, 3, 0, 3)
        r.setSpacing(8)

        left = QVBoxLayout()
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(2)
        t_lbl = QLabel(f"<b>{title}</b>")
        left.addWidget(t_lbl)
        if subtitle:
            s_lbl = QLabel(subtitle)
            s_lbl.setWordWrap(True)
            s_lbl.setStyleSheet("color: #94a3b8; font-size: 11px;")
            left.addWidget(s_lbl)
        r.addLayout(left, stretch=1)

        pill = QLabel(badge_text)
        pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
        pill.setFixedHeight(22)
        pill.setStyleSheet(self._pill_style(badge_kind))
        r.addWidget(pill, alignment=Qt.AlignmentFlag.AlignVCenter)

        for b_txt, obj_name, cb in buttons:
            btn = QPushButton(b_txt)
            if obj_name:
                btn.setObjectName(obj_name)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _=False, fn=cb: fn())
            r.addWidget(btn, alignment=Qt.AlignmentFlag.AlignVCenter)

        parent_lay.addWidget(row_w)

    def _render_snapshot(self, snap: EnvironmentSnapshot) -> None:
        self._clear_body()
        lang = self.lang

        # --- SECTION 1: AI CODING EDITORS (shows detected editors; uninstalled editors behind toggle when >=1 detected) ---
        c_card, c_lay = self._make_section_card(
            tr(lang, "setup_sec_clients"),
            tr(lang, "setup_sec_clients_sub"),
        )
        has_any_client = bool(snap.installed_client_codes)
        has_uninstalled_clients = any(cl.state == "not_installed" for cl in snap.clients)
        if not has_any_client:
            warn_f = QFrame()
            warn_f.setObjectName("bannerWarn")
            wl = QHBoxLayout(warn_f)
            wl.setContentsMargins(10, 7, 10, 7)
            w_lbl = QLabel(tr(lang, "setup_no_clients_warn"))
            w_lbl.setWordWrap(True)
            w_lbl.setStyleSheet("font-weight: 600;")
            wl.addWidget(w_lbl)
            c_lay.addWidget(warn_f)
        elif has_uninstalled_clients:
            cb_other_cl = QCheckBox(tr(lang, "setup_show_other_clients_cb"))
            cb_other_cl.setChecked(self._show_other_clients)
            cb_other_cl.setCursor(Qt.CursorShape.PointingHandCursor)
            cb_other_cl.toggled.connect(self._on_toggle_show_other_clients)
            c_lay.addWidget(cb_other_cl)

        ordered_clients = sorted(
            snap.clients,
            key=lambda x: (0 if x.state == "ready" else (1 if x.state == "installed_unopened" else 2)),
        )
        for cl in ordered_clients:
            if has_any_client and cl.state == "not_installed" and not self._show_other_clients:
                continue
            btns: list[tuple[str, str, Callable[[], None]]] = []
            if cl.state == "ready":
                badge_txt = tr(lang, "setup_st_ready")
                badge_kind = "ok"
                sub = cl.config_path
                if cl.exe_path:
                    btns.append(
                        (
                            tr(lang, "setup_btn_open"),
                            "",
                            lambda code=cl.code: self._run_bg_action(
                                f"launch_{code}",
                                tr(lang, "setup_opening", name=cl.name),
                                lambda c=code: launch_ai_client_app(c, lang=lang),
                            ),
                        )
                    )
            elif cl.state == "installed_unopened":
                badge_txt = tr(lang, "setup_st_unopened")
                badge_kind = "warn"
                sub = tr(lang, "setup_client_unopened_hint")
                btns.append(
                    (
                        tr(lang, "setup_btn_init_cfg"),
                        "primaryBtn",
                        lambda code=cl.code, nm=cl.name: self._run_bg_action(
                            f"init_{code}",
                            tr(lang, "setup_initializing", name=nm),
                            lambda c=code: initialize_ai_client_config(c, lang=lang),
                        ),
                    )
                )
                if cl.exe_path:
                    btns.append(
                        (
                            tr(lang, "setup_btn_open"),
                            "",
                            lambda code=cl.code, nm=cl.name: self._run_bg_action(
                                f"launch_{code}",
                                tr(lang, "setup_opening", name=nm),
                                lambda c=code: launch_ai_client_app(c, lang=lang),
                            ),
                        )
                    )
            else:
                badge_txt = tr(lang, "setup_st_not_installed")
                badge_kind = "muted"
                sub = tr(lang, "setup_client_missing_hint")
                if cl.winget_id and snap.winget_available:
                    btns.append(
                        (
                            tr(lang, "setup_btn_install"),
                            "primaryBtn",
                            lambda pid=cl.winget_id, nm=cl.name, u=cl.download_url: self._run_bg_action(
                                f"wg_{pid}",
                                tr(lang, "setup_installing", name=nm),
                                lambda pid=pid, nm=nm, u=u: install_winget_package(
                                    pid, nm, u, lang=lang, progress_cb=self._emit_progress, cancel_event=self._cancel_event
                                ),
                                cancellable=True,
                            ),
                        )
                    )
                btns.append(
                    (
                        tr(lang, "setup_btn_download"),
                        "",
                        lambda code=cl.code: open_official_download(code),
                    )
                )

            self._add_status_row(c_lay, f"{cl.name} ({cl.code})", sub, badge_txt, badge_kind, btns)
        self.body_lay.addWidget(c_card)

        # --- SECTION 2: RUNTIMES (dynamically filtered to runtimes required by workspace plugins) ---
        req_rt_map = self._required_runtimes_map()
        r_card, r_lay = self._make_section_card(
            tr(lang, "setup_sec_runtimes"),
            tr(lang, "setup_sec_runtimes_sub"),
        )
        if len(req_rt_map) < len(snap.runtimes):
            cb_all_rt = QCheckBox(tr(lang, "setup_show_all_runtimes_cb"))
            cb_all_rt.setChecked(self._show_all_runtimes)
            cb_all_rt.setCursor(Qt.CursorShape.PointingHandCursor)
            cb_all_rt.toggled.connect(self._on_toggle_show_all_runtimes)
            r_lay.addWidget(cb_all_rt)

        rt_hints = {
            "uv": tr(lang, "setup_rt_uv_hint"),
            "node": tr(lang, "setup_rt_node_hint"),
            "git": tr(lang, "setup_rt_git_hint"),
            "flutter": tr(lang, "setup_rt_flutter_hint"),
            "android_sdk": tr(lang, "setup_rt_android_sdk_hint"),
            "gh": tr(lang, "setup_rt_gh_hint"),
            "az": tr(lang, "setup_rt_az_hint"),
            "gcloud": tr(lang, "setup_rt_gcloud_hint"),
        }
        active_oauth_clis = active_oauth_cli_runtimes(self.main_win.workspace_tools())
        shown_rts = [rt for rt in snap.runtimes if (rt.id in req_rt_map) or self._show_all_runtimes]
        if not shown_rts:
            none_rt_lbl = QLabel(tr(lang, "setup_rt_none_needed"))
            none_rt_lbl.setWordWrap(True)
            none_rt_lbl.setStyleSheet("color: #94a3b8; font-size: 11px; padding: 4px 0px;")
            r_lay.addWidget(none_rt_lbl)

        for rt in shown_rts:
            btns = []
            users_list = req_rt_map.get(rt.id, [])
            used_by_note = (
                tr(lang, "setup_rt_used_by", tools=", ".join(users_list[:4]) + ("..." if len(users_list) > 4 else ""))
                if users_list
                else tr(lang, "setup_rt_optional_unused")
            )
            if rt.installed:
                badge_txt = f"{tr(lang, 'setup_st_ready')} {rt.version}".strip()
                badge_kind = "ok"
                sub = f"{rt.exe_path}  ·  {used_by_note}" if rt.exe_path else used_by_note
            else:
                is_opt_oauth_cli = rt.id in ("gh", "az", "gcloud") and rt.id not in active_oauth_clis
                if users_list and is_opt_oauth_cli:
                    badge_txt = tr(lang, "setup_st_optional_oauth")
                    badge_kind = "warn"
                else:
                    badge_txt = tr(lang, "setup_st_missing") if users_list else tr(lang, "setup_st_not_installed")
                    badge_kind = "warn" if users_list else "muted"
                sub = f"{used_by_note} — {rt_hints.get(rt.id, '')}" if users_list else rt_hints.get(rt.id, "")
                if rt.id == "uv":
                    btns.append(
                        (
                            tr(lang, "setup_btn_auto_install"),
                            "primaryBtn",
                            lambda: self._run_bg_action(
                                "install_uv",
                                tr(lang, "setup_installing", name="uv / uvx"),
                                lambda: install_uv_windows(lang=lang, progress_cb=self._emit_progress, cancel_event=self._cancel_event),
                                cancellable=True,
                            ),
                        )
                    )
                else:
                    studio_exe = find_android_studio_exe() if rt.id == "android_sdk" else ""
                    if studio_exe:
                        badge_txt = tr(lang, "setup_st_sdk_pending")
                        badge_kind = "warn"
                        hint_txt = tr(lang, "setup_rt_android_studio_open_hint")
                        sub = f"{used_by_note} — {hint_txt}" if users_list else hint_txt
                        btns.append(
                            (
                                tr(lang, "setup_btn_open_android_studio"),
                                "primaryBtn",
                                lambda: self._run_bg_action(
                                    "open_android_studio",
                                    tr(lang, "setup_btn_open_android_studio"),
                                    lambda: launch_android_studio(lang=lang),
                                ),
                            )
                        )
                    else:
                        if rt.winget_id and snap.winget_available:
                            btns.append(
                                (
                                    tr(lang, "setup_btn_auto_install"),
                                    "primaryBtn",
                                    lambda pid=rt.winget_id, nm=rt.name, u=rt.download_url: self._run_bg_action(
                                        f"wg_{pid}",
                                        tr(lang, "setup_installing", name=nm),
                                        lambda pid=pid, nm=nm, u=u: install_winget_package(
                                            pid, nm, u, lang=lang, progress_cb=self._emit_progress, cancel_event=self._cancel_event
                                        ),
                                        cancellable=True,
                                    ),
                                )
                            )
                        btns.append(
                            (
                                tr(lang, "setup_btn_download"),
                                "",
                                lambda rid=rt.id: open_official_download(rid),
                            )
                        )
            self._add_status_row(r_lay, rt.name, sub, badge_txt, badge_kind, btns)
        self.body_lay.addWidget(r_card)

        # --- SECTION 3: DYNAMIC PLUGIN BRIDGES (only engines needed by workspace plugins, unless Show All is checked) ---
        ws_ids = self._workspace_tool_ids()
        need_unity = bool(ws_ids & {"unity_mcp", "unity_pipeline"})
        need_blender = "blender_mcp" in ws_ids
        need_renderdoc = "renderdoc_mcp" in ws_ids
        need_trellis = "trellis" in ws_ids
        show_unity = need_unity or self._show_all_engines
        show_blender = need_blender or self._show_all_engines
        show_renderdoc = need_renderdoc or self._show_all_engines
        ws_tool_names = {t.id: t.name for t in self.main_win.workspace_tools()}
        shown_companions = [
            comp
            for comp in getattr(snap, "companion_apps", ())
            if (set(comp.tool_ids) & ws_ids) or (self._show_all_engines and comp.show_in_all_engines)
        ]

        d_card, d_lay = self._make_section_card(
            tr(lang, "setup_sec_dcc"),
            tr(lang, "setup_sec_dcc_sub"),
        )
        cb_all = QCheckBox(tr(lang, "setup_show_all_engines_cb"))
        cb_all.setChecked(self._show_all_engines)
        cb_all.setCursor(Qt.CursorShape.PointingHandCursor)
        cb_all.toggled.connect(self._on_toggle_show_all_engines)
        d_lay.addWidget(cb_all)

        if not show_unity and not show_blender and not show_renderdoc and not need_trellis and not shown_companions:
            none_lbl = QLabel(tr(lang, "setup_sec_dcc_none_needed"))
            none_lbl.setWordWrap(True)
            none_lbl.setStyleSheet("color: #94a3b8; font-size: 11px; padding: 4px 0px;")
            d_lay.addWidget(none_lbl)

        if show_unity:
            u = snap.unity
            u_btns: list[tuple[str, str, Callable[[], None]]] = []
            if u.editor_installed:
                u_badge = f"{tr(lang, 'setup_st_ready')} ({u.editor_versions[0]})" if u.editor_versions else tr(lang, "setup_st_ready")
                u_kind = "ok"
                u_sub = u.editor_exe
            elif u.hub_installed:
                u_badge = tr(lang, "setup_st_hub_only")
                u_kind = "warn"
                u_sub = tr(lang, "setup_unity_hub_only_hint")
                u_btns.append((tr(lang, "setup_btn_open_hub"), "primaryBtn", lambda h=u.hub_exe: self._open_unity_hub(h)))
            else:
                u_badge = tr(lang, "setup_st_not_installed")
                u_kind = "muted"
                u_sub = tr(lang, "setup_unity_missing_hint")
                if snap.winget_available:
                    u_btns.append(
                        (
                            tr(lang, "setup_btn_install_hub"),
                            "primaryBtn",
                            lambda: self._run_bg_action(
                                "install_unity_hub",
                                tr(lang, "setup_installing", name="Unity Hub"),
                                lambda: install_winget_package(
                                    WINGET_IDS["unity"],
                                    "Unity Hub",
                                    "https://unity.com/download",
                                    lang=lang,
                                    progress_cb=self._emit_progress,
                                    cancel_event=self._cancel_event,
                                ),
                                cancellable=True,
                            ),
                        )
                    )
                u_btns.append((tr(lang, "setup_btn_download"), "", lambda: open_official_download("unity")))
            self._add_status_row(d_lay, "Unity Hub / Editor", u_sub, u_badge, u_kind, u_btns)

            if u.editor_installed or need_unity:
                u_port = self._unity_port()
                srv_btns: list[tuple[str, str, Callable[[], None]]] = []
                if u.server_installed:
                    srv_badge, srv_kind, srv_sub = tr(lang, "setup_st_ready"), "ok", u.server_exe
                else:
                    srv_badge, srv_kind = tr(lang, "setup_st_missing"), "warn"
                    srv_sub = tr(lang, "setup_unity_srv_hint_port", port=u_port)
                    srv_btns.append(
                        (
                            tr(lang, "setup_btn_install_srv"),
                            "primaryBtn",
                            lambda p=u_port: self._run_bg_action(
                                "install_unity_srv",
                                tr(lang, "setup_installing", name="mcpforunityserver"),
                                lambda: install_unity_mcp_server(lang=lang, port=p),
                            ),
                        )
                    )
                self._add_status_row(d_lay, tr(lang, "setup_unity_srv_lbl"), srv_sub, srv_badge, srv_kind, srv_btns)

                upm_btns: list[tuple[str, str, Callable[[], None]]] = [
                    (tr(lang, "setup_btn_pick_proj"), "", self._pick_unity_project)
                ]
                if not u.project_path:
                    upm_badge, upm_kind = tr(lang, "setup_st_no_proj"), "warn"
                    upm_sub = tr(lang, "setup_unity_no_proj_hint")
                elif u.project_has_upm:
                    upm_badge, upm_kind = tr(lang, "setup_st_installed"), "ok"
                    upm_sub = u.project_path
                else:
                    upm_badge, upm_kind = tr(lang, "setup_st_missing"), "warn"
                    upm_sub = f"{u.project_path} — {tr(lang, 'setup_unity_upm_hint')}"
                    upm_btns.insert(
                        0,
                        (
                            tr(lang, "setup_btn_install_upm"),
                            "primaryBtn",
                            lambda p=u.project_path: self._run_bg_action(
                                "install_unity_upm",
                                tr(lang, "setup_installing", name="com.coplaydev.unity-mcp"),
                                lambda: install_unity_mcp_upm_package(p, lang=lang),
                            ),
                        ),
                    )
                self._add_status_row(d_lay, tr(lang, "setup_unity_upm_lbl"), upm_sub, upm_badge, upm_kind, upm_btns)

                as_btns: list[tuple[str, str, Callable[[], None]]] = []
                u_tool = next((t for t in self.main_win.tools if t.id == "unity_mcp"), None)
                u_port = int(u_tool.port or 8080) if u_tool else 8080
                if u.auto_start_enabled:
                    as_badge, as_kind = tr(lang, "setup_st_active"), "ok"
                    as_sub = tr(lang, "setup_unity_as_on_hint")
                else:
                    as_badge, as_kind = tr(lang, "setup_st_off"), "warn"
                    as_sub = tr(lang, "setup_unity_as_off_hint")
                    as_btns.append(
                        (
                            tr(lang, "setup_btn_enable_as"),
                            "primaryBtn",
                            lambda p=u_port: self._run_bg_action(
                                "enable_unity_as",
                                tr(lang, "setup_enabling_as"),
                                lambda: enable_unity_mcp_auto_start(port=p, lang=lang),
                            ),
                        )
                    )
                self._add_status_row(d_lay, tr(lang, "setup_unity_as_lbl"), as_sub, as_badge, as_kind, as_btns)

        if show_blender:
            b = snap.blender
            b_btns: list[tuple[str, str, Callable[[], None]]] = []
            if b.installed:
                b_badge = f"{tr(lang, 'setup_st_ready')} ({b.version_hint})" if b.version_hint else tr(lang, "setup_st_ready")
                b_kind = "ok"
                b_sub = b.exe_path
            else:
                b_badge = tr(lang, "setup_st_not_installed")
                b_kind = "muted"
                b_sub = tr(lang, "setup_blender_missing_hint")
                if snap.winget_available:
                    b_btns.append(
                        (
                            tr(lang, "setup_btn_install"),
                            "primaryBtn",
                            lambda: self._run_bg_action(
                                "install_blender",
                                tr(lang, "setup_installing", name="Blender"),
                                lambda: install_winget_package(
                                    WINGET_IDS["blender"],
                                    "Blender",
                                    "https://www.blender.org/download/",
                                    lang=lang,
                                    progress_cb=self._emit_progress,
                                    cancel_event=self._cancel_event,
                                ),
                                cancellable=True,
                            ),
                        )
                    )
                b_btns.append((tr(lang, "setup_btn_download"), "", lambda: open_official_download("blender")))
            self._add_status_row(d_lay, "Blender", b_sub, b_badge, b_kind, b_btns)

            if b.installed or need_blender:
                ba_btns: list[tuple[str, str, Callable[[], None]]] = []
                if b.addon_installed and not b.addon_outdated:
                    ver_suffix = f" (v{b.addon_version} / p{b.addon_protocol})" if b.addon_version and b.addon_protocol else ""
                    ba_badge, ba_kind = f"{tr(lang, 'setup_st_installed')}{ver_suffix}", "ok"
                    ba_sub = b.addon_paths[0] if b.addon_paths else "blender_mcp.py"
                elif b.addon_installed and b.addon_outdated:
                    ba_badge = tr(
                        lang,
                        "setup_st_addon_outdated",
                        ver=b.addon_version,
                        cur=b.addon_protocol,
                        exp=b.expected_protocol,
                    )
                    ba_kind = "warn"
                    ba_sub = b.addon_paths[0] if b.addon_paths else "blender_mcp.py"
                    if b.installed:
                        ba_btns.append(
                            (
                                tr(lang, "setup_btn_update_addon"),
                                "primaryBtn",
                                lambda bexe=b.exe_path: self._run_bg_action(
                                    "install_blender_addon",
                                    tr(lang, "setup_installing", name="Blender MCP Addon"),
                                    lambda: install_and_enable_blender_addon(bexe, lang=lang),
                                ),
                            )
                        )
                else:
                    ba_badge, ba_kind = tr(lang, "setup_st_missing"), "warn"
                    ba_sub = tr(lang, "setup_blender_addon_hint")
                    if b.installed:
                        ba_btns.append(
                            (
                                tr(lang, "setup_btn_install_addon"),
                                "primaryBtn",
                                lambda bexe=b.exe_path: self._run_bg_action(
                                    "install_blender_addon",
                                    tr(lang, "setup_installing", name="Blender MCP Addon"),
                                    lambda: install_and_enable_blender_addon(bexe, lang=lang),
                                ),
                            )
                        )
                self._add_status_row(d_lay, tr(lang, "setup_blender_addon_lbl"), ba_sub, ba_badge, ba_kind, ba_btns)

        if show_renderdoc:
            rd_exe = _find_renderdoc_exe()
            rd_btns: list[tuple[str, str, Callable[[], None]]] = []
            if rd_exe is not None:
                rd_badge, rd_kind, rd_sub = tr(lang, "setup_st_ready"), "ok", str(rd_exe)
                rd_btns.append(
                    (
                        tr(lang, "setup_btn_open_renderdoc"),
                        "",
                        lambda: self._run_bg_action(
                            "launch_renderdoc",
                            tr(lang, "setup_opening", name="RenderDoc"),
                            lambda: launch_host_app_for_tool("renderdoc", {}, lang=lang),
                        ),
                    )
                )
            else:
                rd_badge = tr(lang, "setup_st_missing") if need_renderdoc else tr(lang, "setup_st_not_installed")
                rd_kind = "warn" if need_renderdoc else "muted"
                rd_sub = tr(lang, "setup_renderdoc_missing_hint")
                rd_btns.append((tr(lang, "setup_btn_download"), "primaryBtn" if need_renderdoc else "", lambda: open_official_download("renderdoc")))
            self._add_status_row(d_lay, "RenderDoc", rd_sub, rd_badge, rd_kind, rd_btns)

        if need_trellis:
            from ...plugins import detect_manual_tool_installed
            from ...trellis_installer import detect_installed_trellis_info

            tr_tool = next((t for t in self.main_win.tools if t.id == "trellis"), None)
            if tr_tool is not None:
                tr_ok, tr_path = detect_manual_tool_installed(tr_tool)
                tr_info = detect_installed_trellis_info(tr_tool.param_value)
                tier_tag = str(tr_info.get("tier") or "").upper()
                bk_tag = str(tr_info.get("backend") or "").upper()
                if tr_ok:
                    tr_badge = f"{tr(lang, 'setup_st_ready')} ({tier_tag})" if tier_tag else tr(lang, "setup_st_ready")
                    tr_kind = "ok"
                    tr_sub = f"{tr_tool.param_value} ({tier_tag} · {bk_tag})" if tier_tag else tr_path
                else:
                    tr_badge, tr_kind = tr(lang, "setup_st_missing"), "warn"
                    tr_sub = tr(lang, "gear_trellis_tier_none")
                tr_btns = [
                    (
                        tr(lang, "gear_trellis_manage_btn"),
                        "primaryBtn" if not tr_ok else "",
                        lambda t_obj=tr_tool: (
                            self.main_win.open_trellis_installer(t_obj) and self.refresh_scan()
                        ),
                    )
                ]
                self._add_status_row(d_lay, "TRELLIS (local GPU)", tr_sub, tr_badge, tr_kind, tr_btns)

        for comp in shown_companions:
            matched_names = [ws_tool_names[tid] for tid in comp.tool_ids if tid in ws_tool_names]
            is_needed = bool(matched_names) and getattr(comp, "required_for_tool", True)
            c_btns: list[tuple[str, str, Callable[[], None]]] = []
            if comp.installed:
                c_badge, c_kind = tr(lang, "setup_st_ready"), "ok"
                used_txt = (
                    tr(lang, "setup_rt_used_by", tools=", ".join(matched_names))
                    if matched_names
                    else tr(lang, "setup_rt_optional_unused")
                )
                c_sub = f"{comp.exe_path}  ·  {used_txt}" if comp.exe_path else used_txt
            else:
                c_badge = tr(lang, "setup_st_missing") if is_needed else tr(lang, "setup_st_not_installed")
                c_kind = "warn" if is_needed else "muted"
                c_sub = (
                    tr(lang, "setup_companion_missing_hint", tools=", ".join(matched_names), app=comp.name)
                    if is_needed
                    else tr(lang, "setup_companion_optional_hint", app=comp.name)
                )
                if comp.winget_id and snap.winget_available:
                    c_btns.append(
                        (
                            tr(lang, "setup_btn_auto_install"),
                            "primaryBtn",
                            lambda pid=comp.winget_id, nm=comp.name, u=comp.download_url: self._run_bg_action(
                                f"wg_{pid}",
                                tr(lang, "setup_installing", name=nm),
                                lambda pid=pid, nm=nm, u=u: install_winget_package(
                                    pid,
                                    nm,
                                    u,
                                    lang=lang,
                                    progress_cb=self._emit_progress,
                                    cancel_event=self._cancel_event,
                                ),
                                cancellable=True,
                            ),
                        )
                    )
                c_btns.append(
                    (
                        tr(lang, "setup_btn_download"),
                        "" if c_btns else ("primaryBtn" if is_needed else ""),
                        lambda cid=comp.id: open_official_download(cid),
                    )
                )
            self._add_status_row(d_lay, comp.name, c_sub, c_badge, c_kind, c_btns)

        self.body_lay.addWidget(d_card)
        self.body_lay.addStretch()
        self._update_auto_fix_btn_state()
