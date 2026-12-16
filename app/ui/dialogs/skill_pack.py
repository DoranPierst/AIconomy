"""Dynamic selective skill-pack manager dialog for any cloned SKILL.md pack (EN & TR)."""
from __future__ import annotations

import html
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ...catalog import ToolSpec
from ...i18n import tr
from ...tokens import fmt_tokens


class SkillPackDialog(QDialog):
    """Generic searchable checkbox manager for any Git-cloned skill pack (Superpowers, Anthropic, Vercel, custom)."""

    def __init__(
        self,
        parent: QWidget,
        tool: ToolSpec,
        items: list[dict[str, str]],
        disabled_subskills: set[str] | list[str] | None = None,
        lang: str = "en",
    ) -> None:
        super().__init__(parent)
        self.tool = tool
        self.lang = lang
        self.items: list[dict[str, str]] = list(items)
        all_ids = [it["id"] for it in self.items]
        dis_init = {str(s).strip() for s in (disabled_subskills or []) if str(s).strip()}
        self.draft_active: set[str] = {sid for sid in all_ids if sid not in dis_init}
        self.saved_disabled: list[str] | None = None
        self._row_widgets: list[tuple[dict[str, str], QFrame, QCheckBox]] = []

        self.setWindowTitle(tr(lang, "skpack_title", name=tool.name))
        self.resize(740, 560)

        root = QVBoxLayout(self)
        root.setSpacing(8)

        desc = QLabel(tr(lang, "skpack_desc", name=tool.name))
        desc.setWordWrap(True)
        root.addWidget(desc)

        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.btn_all_on = QPushButton(tr(lang, "skills_all_on"))
        self.btn_all_off = QPushButton(tr(lang, "skills_all_off"))
        self.btn_all_on.clicked.connect(self._enable_all)
        self.btn_all_off.clicked.connect(self._disable_all)
        bar.addWidget(self.btn_all_on)
        bar.addWidget(self.btn_all_off)
        bar.addStretch()

        self.search_inp = QLineEdit()
        self.search_inp.setPlaceholderText(tr(lang, "skills_search_ph"))
        self.search_inp.setFixedWidth(220)
        self.search_inp.textChanged.connect(self._apply_filter)
        bar.addWidget(self.search_inp)
        root.addLayout(bar)

        self.scroll = QScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.host = QWidget(self.scroll)
        self.host_lay = QVBoxLayout(self.host)
        self.host_lay.setContentsMargins(0, 0, 4, 0)
        self.host_lay.setSpacing(6)

        if not self.items:
            empty = QLabel(tr(lang, "skpack_empty"))
            empty.setWordWrap(True)
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty.setStyleSheet("color: #94a3b8; padding: 28px;")
            self.host_lay.addWidget(empty)
            self.btn_all_on.setEnabled(False)
            self.btn_all_off.setEnabled(False)
        else:
            for item in self.items:
                card = QFrame(self.host)
                card.setObjectName("card")
                c_lay = QHBoxLayout(card)
                c_lay.setContentsMargins(10, 7, 10, 7)
                c_lay.setSpacing(10)

                sid = item["id"]
                cb = QCheckBox()
                cb.setChecked(sid in self.draft_active)
                cb.toggled.connect(lambda checked, s=sid: self._on_toggled(s, checked))
                c_lay.addWidget(cb, alignment=Qt.AlignmentFlag.AlignTop)

                txt_col = QVBoxLayout()
                txt_col.setSpacing(2)
                disp_name = item.get("name") or sid
                hdr_txt = f"<b>{html.escape(disp_name)}</b>"
                if disp_name.lower() != sid.lower():
                    hdr_txt += f" <span style='color:#94a3b8; font-size:10.5px;'>({html.escape(sid)})</span>"
                lbl_name = QLabel(hdr_txt)
                lbl_name.setWordWrap(True)
                txt_col.addWidget(lbl_name)

                s_desc = (item.get("description") or "").strip()
                if s_desc:
                    lbl_desc = QLabel(html.escape(s_desc[:220] + ("…" if len(s_desc) > 220 else "")))
                    lbl_desc.setWordWrap(True)
                    lbl_desc.setStyleSheet("color: #94a3b8; font-size: 11px;")
                    txt_col.addWidget(lbl_desc)

                c_lay.addLayout(txt_col, stretch=1)
                self.host_lay.addWidget(card)
                self._row_widgets.append((item, card, cb))

        self.host_lay.addStretch()
        self.scroll.setWidget(self.host)
        root.addWidget(self.scroll, stretch=1)

        bot = QHBoxLayout()
        bot.setSpacing(8)
        self.summary_lbl = QLabel()
        self.summary_lbl.setStyleSheet("font-weight: 600;")
        bot.addWidget(self.summary_lbl, stretch=1)

        btn_cancel = QPushButton(tr(lang, "btn_cancel"))
        btn_cancel.clicked.connect(self.reject)
        self.btn_save = QPushButton(tr(lang, "btn_save"))
        self.btn_save.setObjectName("primaryBtn")
        self.btn_save.setEnabled(bool(self.items))
        self.btn_save.clicked.connect(self._on_save)
        bot.addWidget(btn_cancel)
        bot.addWidget(self.btn_save)
        root.addLayout(bot)

        self._update_summary()

    def _on_toggled(self, sid: str, checked: bool) -> None:
        if checked:
            self.draft_active.add(sid)
        else:
            self.draft_active.discard(sid)
        self._update_summary()

    def _enable_all(self) -> None:
        for item, card, cb in self._row_widgets:
            if not card.isHidden():
                self.draft_active.add(item["id"])
                cb.blockSignals(True)
                cb.setChecked(True)
                cb.blockSignals(False)
        self._update_summary()

    def _disable_all(self) -> None:
        for item, card, cb in self._row_widgets:
            if not card.isHidden():
                self.draft_active.discard(item["id"])
                cb.blockSignals(True)
                cb.setChecked(False)
                cb.blockSignals(False)
        self._update_summary()

    def _apply_filter(self, query: str) -> None:
        q = (query or "").strip().lower()
        for item, card, _cb in self._row_widgets:
            if not q:
                card.show()
                continue
            blob = f"{item.get('id', '')} {item.get('name', '')} {item.get('description', '')}".lower()
            card.setVisible(q in blob)

    def _update_summary(self) -> None:
        tot = len(self.items)
        on = len(self.draft_active)
        if tot <= 0:
            self.summary_lbl.setText(tr(self.lang, "skpack_empty"))
            return
        est_tok = int(round(int(self.tool.schema_tokens or 0) * (on / max(1, tot))))
        self.summary_lbl.setText(
            tr(self.lang, "skpack_summary", on=on, tot=tot, tok=fmt_tokens(est_tok))
        )

    def _on_save(self) -> None:
        all_ids = [it["id"] for it in self.items]
        self.saved_disabled = sorted(sid for sid in all_ids if sid not in self.draft_active)
        self.accept()
