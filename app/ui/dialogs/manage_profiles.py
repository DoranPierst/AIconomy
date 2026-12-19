"""Manage saved user profiles dialog (Apply, Rename, Delete, Export, Import)."""
from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QInputDialog,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from ...i18n import tr

if TYPE_CHECKING:
    from ..main_window import MainWindow


class ManageProfilesDialog(QDialog):
    """Apply, rename, delete, export, or import saved user profiles."""

    def __init__(self, parent: "MainWindow") -> None:
        super().__init__(parent)
        self.main_win = parent
        self.lang = parent.lang
        self.setWindowTitle(tr(self.lang, "prof_manage_title"))
        self.resize(520, 360)

        lay = QVBoxLayout(self)
        lay.setSpacing(10)

        self.list_w = QListWidget()
        self.list_w.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.list_w.currentItemChanged.connect(lambda *_: self._update_buttons())
        self.list_w.itemSelectionChanged.connect(self._update_buttons)
        self.list_w.itemDoubleClicked.connect(lambda _item: self._apply_selected())
        self._del_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Delete), self.list_w)
        self._del_shortcut.activated.connect(self._delete_selected)
        lay.addWidget(self.list_w, stretch=1)

        row1 = QHBoxLayout()
        self.btn_apply = QPushButton(tr(self.lang, "prof_btn_apply"))
        self.btn_apply.setObjectName("primaryBtn")
        self.btn_apply.clicked.connect(self._apply_selected)
        row1.addWidget(self.btn_apply)

        self.btn_rename = QPushButton(tr(self.lang, "prof_btn_rename"))
        self.btn_rename.clicked.connect(self._rename_selected)
        row1.addWidget(self.btn_rename)

        self.btn_delete = QPushButton(tr(self.lang, "prof_btn_delete"))
        self.btn_delete.clicked.connect(self._delete_selected)
        row1.addWidget(self.btn_delete)

        row1.addStretch()
        btn_exp = QPushButton(tr(self.lang, "set_cfg_export"))
        btn_exp.clicked.connect(self.main_win._export_settings)
        row1.addWidget(btn_exp)

        btn_imp = QPushButton(tr(self.lang, "set_cfg_import"))
        btn_imp.clicked.connect(lambda: (self.main_win._import_settings(), self._reload()))
        row1.addWidget(btn_imp)
        lay.addLayout(row1)

        bot = QHBoxLayout()
        btn_new = QPushButton(tr(self.lang, "btn_new_profile"))
        btn_new.setObjectName("newProfileBtn")
        btn_new.clicked.connect(self._create_profile_from_dialog)
        bot.addWidget(btn_new)
        bot.addStretch()
        btn_close = QPushButton(tr(self.lang, "btn_close"))
        btn_close.clicked.connect(self.accept)
        bot.addWidget(btn_close)
        lay.addLayout(bot)

        self._reload()

    def _create_profile_from_dialog(self) -> None:
        self.main_win.open_profile_wizard(ask_save_current=True, parent=self)
        self._reload()

    def _reload(self) -> None:
        self.list_w.clear()
        presets = self.main_win._get_custom_presets()
        if not presets:
            empty = QListWidgetItem(tr(self.lang, "prof_manage_empty"))
            empty.setFlags(Qt.ItemFlag.NoItemFlags)
            self.list_w.addItem(empty)
        else:
            cur_active = str(self.main_win.meta.get("active_profile", "") or "")
            ordered = sorted(
                presets.items(),
                key=lambda kv: (str(kv[1].get("saved_at") or ""), kv[0].lower()),
                reverse=True,
            )
            select_row = 0
            for idx, (name, pdata) in enumerate(ordered):
                cnt = int(pdata.get("enabled_count", 0) or 0)
                ts = str(pdata.get("saved_at") or "")
                sub = tr(self.lang, "prof_manage_info", count=cnt, ts=ts)
                is_act = cur_active == f"custom:{name}"
                prefix = f"{tr(self.lang, 'prof_active_badge')} " if is_act else ""
                item = QListWidgetItem(f"{prefix}{name}   ({sub})")
                item.setData(Qt.ItemDataRole.UserRole, name)
                self.list_w.addItem(item)
                if is_act:
                    select_row = idx
            if self.list_w.count() > 0:
                self.list_w.setCurrentRow(select_row)
        self._update_buttons()

    def _selected_names(self) -> list[str]:
        names: list[str] = []
        for it in self.list_w.selectedItems():
            nm = str(it.data(Qt.ItemDataRole.UserRole) or "")
            if nm and nm not in names:
                names.append(nm)
        if not names:
            cur = self.list_w.currentItem()
            if cur is not None:
                nm = str(cur.data(Qt.ItemDataRole.UserRole) or "")
                if nm:
                    names.append(nm)
        return names

    def _selected_name(self) -> str:
        names = self._selected_names()
        return names[0] if len(names) == 1 else ""

    def _update_buttons(self) -> None:
        names = self._selected_names()
        single = len(names) == 1
        self.btn_apply.setEnabled(single)
        self.btn_rename.setEnabled(single)
        self.btn_delete.setEnabled(bool(names))

    def _apply_selected(self) -> None:
        name = self._selected_name()
        if not name:
            return
        self.main_win.apply_custom_preset(name)
        self.accept()

    def _rename_selected(self) -> None:
        old = self._selected_name()
        if not old:
            return
        new_name, ok = QInputDialog.getText(
            self,
            tr(self.lang, "prof_rename_title"),
            tr(self.lang, "prof_rename_prompt", name=old),
            text=old,
        )
        if not ok:
            return
        new_name = new_name.strip()
        if not new_name:
            QMessageBox.warning(
                self,
                tr(self.lang, "prof_invalid_name_title"),
                tr(self.lang, "prof_invalid_name_msg"),
            )
            return
        if new_name == old:
            return
        presets = self.main_win._get_custom_presets()
        if new_name in presets:
            ans = QMessageBox.question(
                self,
                tr(self.lang, "prof_overwrite_title"),
                tr(self.lang, "prof_overwrite_msg", name=new_name),
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
        pdata = presets.pop(old, None)
        if isinstance(pdata, dict):
            pdata["name"] = new_name
            presets[new_name] = pdata
            if self.main_win.meta.get("active_profile") == f"custom:{old}":
                self.main_win.meta["active_profile"] = f"custom:{new_name}"
            proj_profs = self.main_win.meta.get("project_profiles")
            if isinstance(proj_profs, dict):
                for pk, pv in list(proj_profs.items()):
                    if pv == f"custom:{old}":
                        proj_profs[pk] = f"custom:{new_name}"
            self.main_win._save_state()
            self.main_win._rebuild_profile_combo()
            self.main_win._rebuild_tray_menu()
            msg = tr(self.lang, "msg_profile_renamed", old=old, new=new_name)
            self.main_win.logs.add("INFO", tr(self.lang, "log_src_profile"), msg)
            self.main_win.set_status(msg)
            self.main_win._refresh_logs_tab()
            self._reload()

    def _delete_selected(self) -> None:
        names = self._selected_names()
        if not names:
            return
        prompt_msg = (
            tr(self.lang, "prof_delete_msg", name=names[0])
            if len(names) == 1
            else tr(self.lang, "prof_delete_multi_msg", n=len(names))
        )
        ans = QMessageBox.question(
            self,
            tr(self.lang, "prof_delete_title"),
            prompt_msg,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        presets = self.main_win._get_custom_presets()
        proj_profs = self.main_win.meta.get("project_profiles")
        for nm in names:
            presets.pop(nm, None)
            if self.main_win.meta.get("active_profile") == f"custom:{nm}":
                self.main_win.meta["active_profile"] = ""
            if isinstance(proj_profs, dict):
                for pk in [k for k, v in proj_profs.items() if v == f"custom:{nm}"]:
                    proj_profs.pop(pk, None)
        self.main_win._save_state()
        self.main_win._rebuild_profile_combo()
        self.main_win._rebuild_tray_menu()
        msg = (
            tr(self.lang, "msg_profile_deleted", name=names[0])
            if len(names) == 1
            else tr(self.lang, "msg_profiles_deleted_multi", n=len(names))
        )
        self.main_win.logs.add("INFO", tr(self.lang, "log_src_profile"), msg)
        self.main_win.set_status(msg)
        self.main_win._refresh_logs_tab()
        self._reload()
