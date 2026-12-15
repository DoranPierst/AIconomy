"""Interactive TRELLIS (trellis.cpp / TRELLIS.2 GGUF) installer wizard with VRAM tier selection."""
from __future__ import annotations

import pathlib
import threading
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
)

from ...catalog import ToolSpec
from ...i18n import tr
from ...plugins import detect_manual_tool_installed
from ...trellis_installer import (
    TRELLIS_BACKENDS,
    TRELLIS_TIERS,
    TRELLIS_TIERS_BY_ID,
    GpuHardwareInfo,
    detect_gpu_hardware,
    detect_installed_trellis_info,
    estimate_required_bytes,
    get_free_disk_bytes,
    install_trellis_local,
)
from ..workers import safe_emit

if TYPE_CHECKING:
    from ..main_window import MainWindow


class _TrellisBridge(QObject):
    gpu_ready = Signal(object)
    progress = Signal(object, object, int, int, str, str, float)
    finished = Signal(bool, str, str)


class TrellisInstallerDialog(QDialog):
    """Automatic resumable installer for native trellis.cpp with 8GB / 12-16GB / 24GB+ model tiers."""

    def __init__(
        self,
        parent: "MainWindow",
        tool: ToolSpec,
        *,
        initial_gpu: GpuHardwareInfo | None = None,
    ) -> None:
        super().__init__(parent)
        self.main_win = parent
        self.tool = tool
        self.lang = parent.lang
        self.is_light = parent.meta.get("theme", "dark") == "light"
        self.gpu_info: GpuHardwareInfo | None = initial_gpu
        self._busy = False
        self._cancel_event = threading.Event()
        self._bridge = _TrellisBridge(self)
        self._bridge.gpu_ready.connect(self._on_gpu_detected)
        self._bridge.progress.connect(self._on_progress)
        self._bridge.finished.connect(self._on_install_done)

        self.result_dest_dir: str = ""
        self.result_version: str = ""
        self.result_tier: str = ""
        self.result_backend: str = ""

        self.setWindowTitle(tr(self.lang, "trellis_inst_title"))
        self.setMinimumSize(680, 590)
        self.resize(740, 650)

        muted_col = "#475569" if self.is_light else "#94a3b8"

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        # 1. GPU detection summary card
        gpu_card = QFrame()
        gpu_card.setObjectName("card")
        g_lay = QVBoxLayout(gpu_card)
        g_lay.setContentsMargins(12, 9, 12, 9)
        g_lay.setSpacing(3)
        self.gpu_title_lbl = QLabel(f"<b>{tr(self.lang, 'trellis_inst_gpu_detecting')}</b>")
        g_lay.addWidget(self.gpu_title_lbl)
        self.gpu_sub_lbl = QLabel(tr(self.lang, "trellis_inst_gpu_detecting_sub"))
        self.gpu_sub_lbl.setWordWrap(True)
        self.gpu_sub_lbl.setStyleSheet(f"color: {muted_col}; font-size: 11px;")
        g_lay.addWidget(self.gpu_sub_lbl)
        root.addWidget(gpu_card)

        # 2. Honest warning banner (download size, duration, requirements)
        warn_card = QFrame()
        warn_card.setObjectName("bannerWarn")
        w_lay = QVBoxLayout(warn_card)
        w_lay.setContentsMargins(12, 8, 12, 8)
        w_lbl = QLabel(tr(self.lang, "trellis_inst_warn"))
        w_lbl.setWordWrap(True)
        w_lbl.setStyleSheet("font-size: 11px;")
        w_lay.addWidget(w_lbl)
        root.addWidget(warn_card)

        # 3. Model / VRAM tier selector (Q4 8GB+, Q8 12-16GB+, F16 24GB+)
        root.addWidget(QLabel(f"<b>{tr(self.lang, 'trellis_inst_tier_hdr')}</b>"))
        self.tier_group = QButtonGroup(self)
        self.tier_radios: dict[str, QRadioButton] = {}
        self.tier_badges: dict[str, QLabel] = {}

        existing_meta = detect_installed_trellis_info(tool.param_value)
        installed_tier = str(existing_meta.get("tier") or "")

        for tier in TRELLIS_TIERS:
            t_card = QFrame()
            t_card.setObjectName("card")
            t_lay = QVBoxLayout(t_card)
            t_lay.setContentsMargins(12, 8, 12, 8)
            t_lay.setSpacing(2)

            top_row = QHBoxLayout()
            top_row.setSpacing(8)
            title_txt = tier.title_tr if self.lang == "tr" else tier.title_en
            rb = QRadioButton(title_txt)
            rb.setStyleSheet("font-weight: 700;")
            rb.setCursor(Qt.CursorShape.PointingHandCursor)
            rb.toggled.connect(lambda checked, tid=tier.id: checked and self._on_selection_changed())
            self.tier_group.addButton(rb)
            self.tier_radios[tier.id] = rb
            top_row.addWidget(rb)

            rec_badge = QLabel("")
            rec_badge.setStyleSheet(
                "background-color: #ecfdf5; color: #047857; border: 1px solid #a7f3d0; "
                "border-radius: 4px; padding: 1px 6px; font-size: 10px; font-weight: 700;"
                if self.is_light
                else "background-color: #0d281e; color: #6ee7b7; border: 1px solid #14533c; "
                "border-radius: 4px; padding: 1px 6px; font-size: 10px; font-weight: 700;"
            )
            rec_badge.hide()
            self.tier_badges[tier.id] = rec_badge
            top_row.addWidget(rec_badge)

            if installed_tier == tier.id:
                cur_b = QLabel(tr(self.lang, "plug_badge_in_ws"))
                cur_b.setStyleSheet(
                    "background-color: #eff6ff; color: #1d4ed8; border: 1px solid #bfdbfe; "
                    "border-radius: 4px; padding: 1px 6px; font-size: 10px; font-weight: 700;"
                    if self.is_light
                    else "background-color: #132036; color: #93c5fd; border: 1px solid #1e3a5f; "
                    "border-radius: 4px; padding: 1px 6px; font-size: 10px; font-weight: 700;"
                )
                top_row.addWidget(cur_b)

            top_row.addStretch()
            t_lay.addLayout(top_row)

            desc_txt = tier.desc_tr if self.lang == "tr" else tier.desc_en
            d_lbl = QLabel(desc_txt)
            d_lbl.setWordWrap(True)
            d_lbl.setStyleSheet(f"color: {muted_col}; font-size: 11px; padding-left: 22px;")
            t_lay.addWidget(d_lbl)
            root.addWidget(t_card)

        self.vram_warn_lbl = QLabel("")
        self.vram_warn_lbl.setWordWrap(True)
        self.vram_warn_lbl.setStyleSheet("color: #f59e0b; font-size: 11px; font-weight: 600;")
        self.vram_warn_lbl.hide()
        root.addWidget(self.vram_warn_lbl)

        # 4. Backend + Install destination folder + disk space
        cfg_card = QFrame()
        cfg_card.setObjectName("card")
        c_lay = QVBoxLayout(cfg_card)
        c_lay.setContentsMargins(12, 9, 12, 9)
        c_lay.setSpacing(7)

        bk_row = QHBoxLayout()
        bk_row.setSpacing(8)
        bk_row.addWidget(QLabel(f"<b>{tr(self.lang, 'trellis_inst_backend_lbl')}</b>"))
        self.backend_cmb = QComboBox()
        for bk in TRELLIS_BACKENDS:
            self.backend_cmb.addItem(bk.label_tr if self.lang == "tr" else bk.label_en, bk.id)
        self.backend_cmb.currentIndexChanged.connect(lambda _idx: self._on_selection_changed())
        bk_row.addWidget(self.backend_cmb, stretch=1)
        c_lay.addLayout(bk_row)

        dir_row = QHBoxLayout()
        dir_row.setSpacing(8)
        dir_row.addWidget(QLabel(f"<b>{tr(self.lang, 'trellis_inst_dest_lbl')}</b>"))
        default_dir = (tool.param_value or "").strip() or str(pathlib.Path.home() / "Trellis")
        self.dest_inp = QLineEdit(default_dir)
        self.dest_inp.textChanged.connect(lambda _t: self._update_disk_status())
        dir_row.addWidget(self.dest_inp, stretch=1)
        self.btn_browse = QPushButton(tr(self.lang, "btn_browse"))
        self.btn_browse.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_browse.clicked.connect(self._browse_dest)
        dir_row.addWidget(self.btn_browse)
        c_lay.addLayout(dir_row)

        self.disk_lbl = QLabel("")
        self.disk_lbl.setStyleSheet(f"color: {muted_col}; font-size: 11px;")
        c_lay.addWidget(self.disk_lbl)
        root.addWidget(cfg_card)

        # 5. Live download & extraction progress
        self.prog_frame = QFrame()
        self.prog_frame.setObjectName("card")
        p_lay = QVBoxLayout(self.prog_frame)
        p_lay.setContentsMargins(12, 8, 12, 8)
        p_lay.setSpacing(5)
        self.prog_lbl = QLabel("")
        self.prog_lbl.setWordWrap(True)
        self.prog_lbl.setStyleSheet("font-size: 11px; font-weight: 600;")
        p_lay.addWidget(self.prog_lbl)
        self.prog_bar = QProgressBar()
        self.prog_bar.setRange(0, 1000)
        self.prog_bar.setValue(0)
        p_lay.addWidget(self.prog_bar)
        self.prog_frame.hide()
        root.addWidget(self.prog_frame)

        # 6. Action buttons
        bot = QHBoxLayout()
        bot.setSpacing(8)
        self.btn_link_existing = QPushButton(tr(self.lang, "trellis_inst_btn_link"))
        self.btn_link_existing.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_link_existing.clicked.connect(self._link_existing_folder)
        bot.addWidget(self.btn_link_existing)

        bot.addStretch()
        self.btn_cancel = QPushButton(tr(self.lang, "btn_cancel"))
        self.btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_cancel.clicked.connect(self._on_cancel_clicked)
        bot.addWidget(self.btn_cancel)

        self.btn_install = QPushButton(tr(self.lang, "trellis_inst_btn_start").replace("&", "&&"))
        self.btn_install.setObjectName("primaryBtn")
        self.btn_install.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_install.clicked.connect(self._start_install)
        bot.addWidget(self.btn_install)
        root.addLayout(bot)

        # Select sensible initial tier before GPU scan finishes
        init_tier = installed_tier if installed_tier in self.tier_radios else "q8"
        self.tier_radios[init_tier].setChecked(True)
        if existing_meta.get("backend"):
            idx_b = self.backend_cmb.findData(str(existing_meta["backend"]))
            if idx_b >= 0:
                self.backend_cmb.setCurrentIndex(idx_b)

        if initial_gpu is not None:
            self._on_gpu_detected(initial_gpu)
        else:
            self._update_disk_status()
            threading.Thread(target=self._bg_detect_gpu, daemon=True).start()

    def _bg_detect_gpu(self) -> None:
        info = detect_gpu_hardware()
        safe_emit(self._bridge.gpu_ready, info)

    def selected_tier_id(self) -> str:
        for tid, rb in self.tier_radios.items():
            if rb.isChecked():
                return tid
        return "q8"

    def selected_backend_id(self) -> str:
        return str(self.backend_cmb.currentData() or "cuda")

    def _on_gpu_detected(self, info: GpuHardwareInfo) -> None:
        self.gpu_info = info
        if info.name and info.vram_mb > 0 and info.vendor == "nvidia":
            vram_gb = info.vram_mb / 1024.0
            self.gpu_title_lbl.setText(
                f"<b>{tr(self.lang, 'trellis_inst_gpu_found', name=info.name, vram=f'{vram_gb:.1f}')}</b>"
            )
            rec_t = TRELLIS_TIERS_BY_ID[info.recommended_tier]
            rec_lbl = rec_t.title_tr if self.lang == "tr" else rec_t.title_en
            self.gpu_sub_lbl.setText(
                tr(self.lang, "trellis_inst_gpu_rec", tier=rec_lbl, backend=info.recommended_backend.upper())
            )
        elif info.name:
            self.gpu_title_lbl.setText(
                f"<b>{tr(self.lang, 'trellis_inst_gpu_vulkan', name=info.name)}</b>"
            )
            self.gpu_sub_lbl.setText(tr(self.lang, "trellis_inst_gpu_vulkan_sub"))
        else:
            self.gpu_title_lbl.setText(f"<b>{tr(self.lang, 'trellis_inst_gpu_none')}</b>")
            self.gpu_sub_lbl.setText(tr(self.lang, "trellis_inst_gpu_none_sub"))

        for tid, badge in self.tier_badges.items():
            if tid == info.recommended_tier:
                badge.setText(tr(self.lang, "trellis_inst_badge_rec"))
                badge.show()
            else:
                badge.hide()

        # Auto-select recommended tier & backend if user has not started installing
        if not self._busy:
            if info.recommended_tier in self.tier_radios:
                self.tier_radios[info.recommended_tier].setChecked(True)
            idx_b = self.backend_cmb.findData(info.recommended_backend)
            if idx_b >= 0:
                self.backend_cmb.setCurrentIndex(idx_b)
        self._on_selection_changed()

    def _on_selection_changed(self) -> None:
        self._update_vram_warning()
        self._update_disk_status()

    def _update_vram_warning(self) -> None:
        if self.gpu_info is None:
            self.vram_warn_lbl.hide()
            return
        tier = TRELLIS_TIERS_BY_ID[self.selected_tier_id()]
        if self.gpu_info.vendor == "nvidia" and self.gpu_info.vram_mb > 0:
            vram_gb = self.gpu_info.vram_mb / 1024.0
            if vram_gb + 0.8 < tier.vram_min_gb:
                self.vram_warn_lbl.setText(
                    tr(
                        self.lang,
                        "trellis_inst_vram_warn",
                        tier=tier.id.upper(),
                        req=tier.vram_min_gb,
                        have=f"{vram_gb:.1f}",
                    )
                )
                self.vram_warn_lbl.show()
                return
        elif self.gpu_info.vendor != "nvidia" and self.selected_backend_id() in ("cuda", "cuda12"):
            self.vram_warn_lbl.setText(tr(self.lang, "trellis_inst_cuda_warn"))
            self.vram_warn_lbl.show()
            return
        self.vram_warn_lbl.hide()

    def _update_disk_status(self) -> None:
        dest_str = self.dest_inp.text().strip()
        if not dest_str:
            self.disk_lbl.setText("")
            self.btn_install.setEnabled(False)
            return
        tier_id = self.selected_tier_id()
        bk_id = self.selected_backend_id()
        req_bytes = estimate_required_bytes(tier_id, bk_id)
        free_bytes = get_free_disk_bytes(pathlib.Path(dest_str))
        req_gb = req_bytes / (1024**3)
        free_gb = free_bytes / (1024**3)
        if free_bytes > 0 and free_bytes < req_bytes:
            self.disk_lbl.setStyleSheet("color: #ef4444; font-size: 11px; font-weight: 700;")
            self.disk_lbl.setText(
                tr(self.lang, "trellis_inst_disk_low", req=f"{req_gb:.1f}", free=f"{free_gb:.1f}")
            )
            self.btn_install.setEnabled(False)
        else:
            ok_col = "#047857" if self.is_light else "#34d399"
            self.disk_lbl.setStyleSheet(f"color: {ok_col}; font-size: 11px; font-weight: 600;")
            self.disk_lbl.setText(
                tr(self.lang, "trellis_inst_disk_ok", req=f"{req_gb:.1f}", free=f"{free_gb:.1f}")
            )
            if not self._busy:
                self.btn_install.setEnabled(True)

    def _browse_dest(self) -> None:
        cur = self.dest_inp.text().strip() or str(pathlib.Path.home())
        picked = QFileDialog.getExistingDirectory(self, tr(self.lang, "trellis_inst_pick_dest"), cur)
        if picked:
            self.dest_inp.setText(picked)

    def _link_existing_folder(self) -> None:
        if self._busy:
            return
        cur = self.dest_inp.text().strip() or str(pathlib.Path.home())
        folder = QFileDialog.getExistingDirectory(self, tr(self.lang, "manual_pick_trellis_title"), cur)
        if not folder:
            return
        probe_tool = ToolSpec(
            id="trellis",
            name=self.tool.name,
            kind=self.tool.kind,
            version=self.tool.version,
            repo_url=self.tool.repo_url,
            schema_tokens=self.tool.schema_tokens,
            param_value=folder,
        )
        ok_dir, _path = detect_manual_tool_installed(probe_tool)
        if not ok_dir:
            QMessageBox.warning(
                self,
                tr(self.lang, "trellis_inst_title"),
                tr(self.lang, "manual_folder_invalid_trellis", path=folder),
            )
            return
        meta = detect_installed_trellis_info(folder)
        self.result_dest_dir = folder
        self.result_version = str(meta.get("version") or self.tool.version)
        self.result_tier = str(meta.get("tier") or "")
        self.result_backend = str(meta.get("backend") or "")
        self.accept()

    def _set_controls_enabled(self, enabled: bool) -> None:
        for rb in self.tier_radios.values():
            rb.setEnabled(enabled)
        self.backend_cmb.setEnabled(enabled)
        self.dest_inp.setEnabled(enabled)
        self.btn_browse.setEnabled(enabled)
        self.btn_link_existing.setEnabled(enabled)
        self.btn_install.setEnabled(enabled)

    def _start_install(self) -> None:
        if self._busy:
            return
        dest_dir = self.dest_inp.text().strip()
        if not dest_dir:
            return
        tier_id = self.selected_tier_id()
        backend_id = self.selected_backend_id()
        self._busy = True
        self._cancel_event.clear()
        self._set_controls_enabled(False)
        self.btn_cancel.setText(tr(self.lang, "trellis_inst_btn_abort"))
        self.prog_frame.show()
        self.prog_bar.setValue(0)
        self.prog_lbl.setText(tr(self.lang, "trellis_inst_preparing"))

        lang_snap = self.lang

        def worker() -> None:
            ok, ver_tag, msg = install_trellis_local(
                tier_id,
                backend_id,
                dest_dir,
                lang=lang_snap,
                cancel_event=self._cancel_event,
                progress_cb=lambda bd, bt, fi, ft, fn, ph, sp: safe_emit(
                    self._bridge.progress, bd, bt, fi, ft, fn, ph, sp
                ),
            )
            safe_emit(self._bridge.finished, ok, ver_tag, msg)

        threading.Thread(target=worker, daemon=True).start()

    def _on_progress(
        self,
        bytes_done: int,
        bytes_total: int,
        file_idx: int,
        file_total: int,
        _filename: str,
        phase: str,
        speed_mbps: float,
    ) -> None:
        pct_permille = int((bytes_done / max(1, bytes_total)) * 1000)
        self.prog_bar.setValue(max(0, min(1000, pct_permille)))
        done_gb = bytes_done / (1024**3)
        tot_gb = bytes_total / (1024**3)
        parts = []
        if file_idx > 0 and file_total > 0:
            parts.append(f"[{file_idx}/{file_total}]")
        if phase:
            parts.append(phase)
        if bytes_total > 1024 * 1024:
            parts.append(f"{done_gb:.2f} / {tot_gb:.2f} GB")
        if speed_mbps >= 0.05:
            parts.append(f"{speed_mbps:.1f} MB/s")
        self.prog_lbl.setText("  ·  ".join(parts))

    def _on_install_done(self, ok: bool, ver_tag: str, msg: str) -> None:
        self._busy = False
        self._set_controls_enabled(True)
        self.btn_cancel.setEnabled(True)
        self.btn_cancel.setText(tr(self.lang, "btn_cancel"))
        if ok:
            self.prog_bar.setValue(1000)
            self.prog_lbl.setText(msg)
            self.result_dest_dir = self.dest_inp.text().strip()
            self.result_version = ver_tag
            self.result_tier = self.selected_tier_id()
            self.result_backend = self.selected_backend_id()
            QMessageBox.information(self, tr(self.lang, "trellis_inst_title"), msg)
            self.accept()
            return
        self.prog_lbl.setText(msg)
        if not self._cancel_event.is_set():
            QMessageBox.warning(self, tr(self.lang, "trellis_inst_title"), msg)
        self._update_disk_status()

    def _on_cancel_clicked(self) -> None:
        if self._busy:
            self._cancel_event.set()
            self.prog_lbl.setText(tr(self.lang, "trellis_inst_cancelling"))
            self.btn_cancel.setEnabled(False)
            return
        self.reject()

    def closeEvent(self, event) -> None:
        if self._busy:
            self._cancel_event.set()
        super().closeEvent(event)
