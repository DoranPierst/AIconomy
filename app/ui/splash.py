"""Frameless, theme-aware startup splash screen with official logo, progress bar, percentage, and live step details."""
from __future__ import annotations

import json
import pathlib
import sys

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QVBoxLayout,
    QWidget,
)

from ..i18n import normalize_language, tr

_STATE_FILENAME = "aiconomy-state.json"


def _fast_current_app_version() -> str:
    """Read version.json directly without importing heavy updater/network modules before splash renders."""
    candidates: list[pathlib.Path] = []
    if getattr(sys, "frozen", False):
        candidates.append(pathlib.Path(sys.executable).resolve().parent / "version.json")
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            candidates.append(pathlib.Path(meipass) / "version.json")
    candidates.append(pathlib.Path(__file__).resolve().parent.parent.parent / "version.json")
    for cand in candidates:
        if cand.is_file():
            try:
                ver = str(json.loads(cand.read_text(encoding="utf-8")).get("version", "")).strip()
                if ver:
                    return ver.lstrip("vV")
            except Exception:
                pass
    return "0.0.0"


def read_startup_prefs(data_dir: pathlib.Path) -> tuple[str, str]:
    """Quickly read saved (lang, theme) from state JSON before MainWindow initializes."""
    lang = normalize_language("")
    theme = "dark"
    state_file = data_dir / _STATE_FILENAME
    if state_file.is_file():
        try:
            raw = json.loads(state_file.read_text(encoding="utf-8"))
            meta = raw.get("meta") if isinstance(raw, dict) else None
            if isinstance(meta, dict):
                if meta.get("lang"):
                    lang = normalize_language(str(meta.get("lang") or ""))
                if meta.get("theme") in ("dark", "light"):
                    theme = str(meta["theme"])
        except Exception:
            pass
    return lang, theme


def _load_logo_pixmap(size: int = 84) -> QPixmap:
    candidates: list[pathlib.Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            candidates.append(pathlib.Path(meipass) / "assets" / "aiconomy.png")
        candidates.append(pathlib.Path(sys.executable).resolve().parent / "assets" / "aiconomy.png")
    candidates.append(pathlib.Path(__file__).resolve().parent.parent.parent / "assets" / "aiconomy.png")
    for cand in candidates:
        if cand.is_file():
            pix = QPixmap(str(cand))
            if not pix.isNull():
                return pix.scaled(
                    size,
                    size,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
    from .theme import create_app_icon

    return create_app_icon().pixmap(size, size)


class StartupSplashScreen(QWidget):
    """Sleek rounded startup splash with logo, gradient progress bar, percentage, and live operation status."""

    def __init__(self, lang: str = "en", theme: str = "dark") -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.SplashScreen,
        )
        self.lang = normalize_language(lang)
        self.is_light = theme == "light"
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedSize(468, 276)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 10)

        card = QFrame(self)
        card.setObjectName("splashCard")
        outer.addWidget(card)

        bg = "#ffffff" if self.is_light else "#0d1420"
        border = "#cbd5e1" if self.is_light else "#1e293b"
        title_fg = "#0f172a" if self.is_light else "#f8fafc"
        sub_fg = "#475569" if self.is_light else "#94a3b8"
        detail_fg = "#64748b" if self.is_light else "#64748b"
        track_bg = "#e2e8f0" if self.is_light else "#162030"
        ver_bg = "#eff6ff" if self.is_light else "#132036"
        ver_fg = "#1d4ed8" if self.is_light else "#93c5fd"
        ver_bd = "#bfdbfe" if self.is_light else "#1e3a5f"

        card.setStyleSheet(
            f"""
            QFrame#splashCard {{
                background-color: {bg};
                border: 1px solid {border};
                border-radius: 16px;
            }}
            QProgressBar#splashBar {{
                background-color: {track_bg};
                border: none;
                border-radius: 4px;
            }}
            QProgressBar#splashBar::chunk {{
                border-radius: 4px;
                background: qlineargradient(
                    x1:0, y1:0, x2:1, y2:0,
                    stop:0 #2563eb, stop:1 #10b981
                );
            }}
            """
        )

        lay = QVBoxLayout(card)
        lay.setContentsMargins(28, 22, 28, 20)
        lay.setSpacing(6)

        # Logo
        self.logo_lbl = QLabel(card)
        self.logo_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.logo_lbl.setPixmap(_load_logo_pixmap(84))
        lay.addWidget(self.logo_lbl)

        # Brand title + version badge
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        title_row.addStretch()

        title_lbl = QLabel("AIconomy", card)
        title_lbl.setStyleSheet(
            f"color: {title_fg}; font-family: 'Segoe UI'; font-size: 20px; font-weight: 700;"
        )
        title_row.addWidget(title_lbl)

        ver_lbl = QLabel(f"v{_fast_current_app_version()}", card)
        ver_lbl.setStyleSheet(
            f"background-color: {ver_bg}; color: {ver_fg}; border: 1px solid {ver_bd}; "
            "border-radius: 5px; padding: 1px 7px; font-family: Consolas, monospace; "
            "font-size: 10px; font-weight: 700;"
        )
        title_row.addWidget(ver_lbl, alignment=Qt.AlignmentFlag.AlignVCenter)
        title_row.addStretch()
        lay.addLayout(title_row)

        sub_lbl = QLabel(tr(self.lang, "splash_subtitle"), card)
        sub_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sub_lbl.setStyleSheet(f"color: {sub_fg}; font-family: 'Segoe UI'; font-size: 11px;")
        lay.addWidget(sub_lbl)

        lay.addSpacing(10)

        # Current step + percentage row
        step_row = QHBoxLayout()
        step_row.setSpacing(8)
        self.step_lbl = QLabel(tr(self.lang, "splash_step_init"), card)
        self.step_lbl.setStyleSheet(
            f"color: {title_fg}; font-family: 'Segoe UI'; font-size: 11.5px; font-weight: 600;"
        )
        step_row.addWidget(self.step_lbl, stretch=1)

        self.pct_lbl = QLabel(self._fmt_pct(0), card)
        self.pct_lbl.setStyleSheet(
            "color: #38bdf8; font-family: Consolas, monospace; font-size: 11.5px; font-weight: 700;"
            if not self.is_light
            else "color: #2563eb; font-family: Consolas, monospace; font-size: 11.5px; font-weight: 700;"
        )
        step_row.addWidget(self.pct_lbl)
        lay.addLayout(step_row)

        # Progress bar
        self.progress = QProgressBar(card)
        self.progress.setObjectName("splashBar")
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setFixedHeight(8)
        self.progress.setTextVisible(False)
        lay.addWidget(self.progress)

        # Technical detail line underneath
        self.detail_lbl = QLabel("", card)
        self.detail_lbl.setStyleSheet(
            f"color: {detail_fg}; font-family: Consolas, monospace; font-size: 10px;"
        )
        lay.addWidget(self.detail_lbl)

        self._center_on_screen()

    def _fmt_pct(self, value: int) -> str:
        return tr(self.lang, "splash_pct", val=value)

    def _center_on_screen(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        x = geo.x() + (geo.width() - self.width()) // 2
        y = geo.y() + (geo.height() - self.height()) // 2
        self.move(x, y)

    def set_progress(self, percent: int, step_text: str, detail_text: str = "") -> None:
        """Update progress bar, percentage, step description, and detail command text immediately."""
        clamped = max(0, min(100, int(percent)))
        self.progress.setValue(clamped)
        self.pct_lbl.setText(self._fmt_pct(clamped))
        if step_text:
            self.step_lbl.setText(step_text)
        self.detail_lbl.setText(detail_text or "")
        if self.isVisible():
            self.repaint()
        app = QApplication.instance()
        if app is not None:
            app.processEvents()
