# -*- mode: python ; coding: utf-8 -*-
import json
import os
import pathlib
import re
import subprocess
import sys

from PyInstaller.building import splash_templates
from PyInstaller.building.splash import Splash
from PyInstaller.utils.win32 import versioninfo

ROOT = pathlib.Path(SPECPATH).resolve()
BRIDGE_CS = ROOT / "app" / "bridge_host.cs"
BRIDGE_OUT = ROOT / "assets" / "aiconomy-bridge.exe"

# Ensure native RAM secret bridge is compiled and up-to-date before bundling
if os.name == "nt" and BRIDGE_CS.is_file():
    need_compile = (not BRIDGE_OUT.is_file()) or (BRIDGE_CS.stat().st_mtime > BRIDGE_OUT.stat().st_mtime)
    if need_compile:
        csc = pathlib.Path(os.environ.get("WINDIR", r"C:\Windows")) / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"
        if csc.is_file():
            subprocess.check_call(
                [
                    str(csc),
                    "/nologo",
                    "/optimize+",
                    "/target:exe",
                    "/r:System.Web.Extensions.dll",
                    f"/out:{BRIDGE_OUT}",
                    str(BRIDGE_CS),
                ]
            )


def _read_spec_version() -> str:
    ver_json = ROOT / "version.json"
    if ver_json.is_file():
        try:
            ver = str(json.loads(ver_json.read_text(encoding="utf-8")).get("version", "0.0.0")).strip().lstrip("vV")
            if ver:
                return ver
        except Exception:
            pass
    return "0.0.0"


def _build_pe_version_info():
    """Build dynamic Windows PE VSVersionInfo resource from version.json to prevent AV anonymous-binary flags."""
    if os.name != "nt":
        return None
    ver_str = _read_spec_version()
    nums = [int(x) for x in re.findall(r"\d+", ver_str)[:4]]
    while len(nums) < 4:
        nums.append(0)
    ver_tuple = (nums[0], nums[1], nums[2], nums[3])
    file_ver_str = ".".join(str(x) for x in ver_tuple)
    return versioninfo.VSVersionInfo(
        ffi=versioninfo.FixedFileInfo(
            filevers=ver_tuple,
            prodvers=ver_tuple,
            mask=0x3F,
            flags=0x0,
            OS=0x40004,
            fileType=0x1,
            subtype=0x0,
            date=(0, 0),
        ),
        kids=[
            versioninfo.StringFileInfo(
                [
                    versioninfo.StringTable(
                        "040904B0",
                        [
                            versioninfo.StringStruct("CompanyName", "DoranPierst"),
                            versioninfo.StringStruct("FileDescription", "AIconomy - MCP & Token Control Center"),
                            versioninfo.StringStruct("FileVersion", file_ver_str),
                            versioninfo.StringStruct("InternalName", "AIconomy"),
                            versioninfo.StringStruct("LegalCopyright", "Copyright (c) DoranPierst (MIT License)"),
                            versioninfo.StringStruct("OriginalFilename", "AIconomy.exe"),
                            versioninfo.StringStruct("ProductName", "AIconomy"),
                            versioninfo.StringStruct("ProductVersion", ver_str),
                        ],
                    )
                ]
            ),
            versioninfo.VarFileInfo([versioninfo.VarStruct("Translation", [1033, 1200])]),
        ],
    )


def _generate_bootloader_splash_png() -> pathlib.Path:
    """Render a 468x276 version-stamped dark card PNG for the instant (<120ms) C-bootloader splash."""
    ver = _read_spec_version()
    out_dir = ROOT / "build" / "splash_assets"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_png = out_dir / f"bootloader_splash_v{ver}.png"
    logo_png = ROOT / "assets" / "aiconomy.png"

    render_code = """
import os, pathlib, sys
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontMetrics, QGuiApplication, QImage, QPainter, QPainterPath, QPen, QPixmap

app = QGuiApplication([])
win_fonts = pathlib.Path(os.environ.get("WINDIR", r"C:\\Windows")) / "Fonts"
for fn in ("segoeui.ttf", "segoeuib.ttf", "consola.ttf", "consolab.ttf", "arial.ttf", "arialbd.ttf"):
    fp = win_fonts / fn
    if fp.is_file():
        QFontDatabase.addApplicationFont(str(fp))

out_path = pathlib.Path(sys.argv[1])
logo_path = pathlib.Path(sys.argv[2])
ver_str = f"v{sys.argv[3]}"

img = QImage(468, 276, QImage.Format.Format_RGB32)
# Pure #ff00ff magenta color-key for Win32 bootloader transparent corners (zero antialiased purple halo)
img.fill(QColor(255, 0, 255))

p = QPainter(img)
p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
card_path = QPainterPath()
card_path.addRoundedRect(QRectF(10, 10, 448, 256), 16.0, 16.0)
p.fillPath(card_path, QColor("#0d1420"))
p.setPen(QPen(QColor("#1e293b"), 1.0))
p.drawPath(card_path)

p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

if logo_path.is_file():
    pix = QPixmap(str(logo_path))
    if not pix.isNull():
        scaled = pix.scaled(84, 84, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        p.drawPixmap((468 - scaled.width()) // 2, 32, scaled)

title_font = QFont("Segoe UI")
title_font.setPixelSize(20)
title_font.setBold(True)
t_fm = QFontMetrics(title_font)

ver_font = QFont("Consolas")
ver_font.setPixelSize(10)
ver_font.setBold(True)
v_fm = QFontMetrics(ver_font)

title_txt = "AIconomy"
tw = t_fm.horizontalAdvance(title_txt)
vw = v_fm.horizontalAdvance(ver_str) + 14
vh = 18
row_w = tw + 8 + vw
start_x = (468 - row_w) // 2

p.setFont(title_font)
p.setPen(QColor("#f8fafc"))
p.drawText(QRectF(start_x, 122, tw + 4, 28), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, title_txt)

badge_rect = QRectF(start_x + tw + 8, 128, vw, vh)
badge_path = QPainterPath()
badge_path.addRoundedRect(badge_rect, 5.0, 5.0)
p.fillPath(badge_path, QColor("#132036"))
p.setPen(QPen(QColor("#1e3a5f"), 1.0))
p.drawPath(badge_path)
p.setFont(ver_font)
p.setPen(QColor("#93c5fd"))
p.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, ver_str)

sub_font = QFont("Segoe UI")
sub_font.setPixelSize(11)
p.setFont(sub_font)
p.setPen(QColor("#94a3b8"))
p.drawText(QRectF(38, 154, 392, 18), Qt.AlignmentFlag.AlignCenter, "MCP & Token Control Center")

track_path = QPainterPath()
track_path.addRoundedRect(QRectF(38, 214, 392, 8), 4.0, 4.0)
p.fillPath(track_path, QColor("#162030"))

p.end()
img.save(str(out_path), "PNG")
"""
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    subprocess.check_call([sys.executable, "-c", render_code, str(out_png), str(logo_png), ver], env=env)
    return out_png


class AIconomyBootSplash(Splash):
    """Native C-bootloader splash updating a real canvas progress bar as each archive file extracts."""

    def __init__(self, image_file: str, binaries: list, datas: list, total_items: int, **kwargs) -> None:
        self._total_unpack_items = max(1, int(total_items))
        super().__init__(image_file, binaries, datas, **kwargs)

    def generate_script(self) -> str:
        pos_block = (
            splash_templates.position_window_on_top
            if self.always_on_top
            else splash_templates.position_window
        )
        live_progress_tcl = f"""
set ::aic_unpack_idx 0
set ::aic_unpack_total {self._total_unpack_items}

font create aicStepFont -family "Segoe UI" -size -12 -weight bold
font create aicPctFont -family "Consolas" -size -12 -weight bold
font create aicDetFont -family "Consolas" -size -10

.root.canvas create text 38 206 -fill "#f8fafc" -anchor sw -font aicStepFont -tag steptext -text "Extracting runtime components..."
.root.canvas create text 430 206 -fill "#38bdf8" -anchor se -font aicPctFont -tag pcttext -text "2%"
.root.canvas create rectangle 38 214 46 222 -fill "#2563eb" -outline "" -tag progbar
.root.canvas create text 38 228 -fill "#64748b" -anchor nw -font aicDetFont -tag vartext -text "Initializing bootloader..."

proc aic_on_status_write {{_var - -}} {{
    upvar $_var val
    incr ::aic_unpack_idx
    set pct [expr {{2 + int((52.0 * $::aic_unpack_idx) / $::aic_unpack_total)}}]
    if {{$pct < 2}} {{ set pct 2 }}
    if {{$pct > 54}} {{ set pct 54 }}
    set x2 [expr {{38 + int((392.0 * $pct) / 100.0)}}]
    if {{$x2 < 46}} {{ set x2 46 }}
    if {{$x2 > 430}} {{ set x2 430 }}
    .root.canvas coords progbar 38 214 $x2 222
    .root.canvas itemconfigure pcttext -text "${{pct}}%"
    set clean [string map {{"\\\\" "/"}} $val]
    if {{[string length $clean] > 54}} {{
        set clean "...[string range $clean end-50 end]"
    }}
    .root.canvas itemconfigure vartext -text $clean
    update idletasks
}}
trace add variable status_text write aic_on_status_write
"""
        parts = [
            splash_templates.ipc_script,
            splash_templates.image_script,
            splash_templates.splash_canvas_setup,
            live_progress_tcl,
            splash_templates.transparent_setup,
            splash_templates.pack_widgets,
            pos_block,
            splash_templates.raise_window,
        ]
        script = "\n".join(parts)
        with open(self.script_name, "w", encoding="utf-8") as script_file:
            script_file.write(script)
        return script


# Bundle ONLY runtime-read files (excludes README screenshot_dark.png and PE-only aiconomy.ico)
RUNTIME_DATAS = [
    ("version.json", "."),
    ("assets/aiconomy.png", "assets"),
    ("assets/catalog.json", "assets"),
    ("assets/catalog.sha256", "assets"),
    ("assets/chevron_dark.png", "assets"),
    ("assets/chevron_light.png", "assets"),
]
if BRIDGE_OUT.is_file():
    RUNTIME_DATAS.append(("assets/aiconomy-bridge.exe", "assets"))

# NOTE: PySide6.QtNetwork MUST NEVER BE EXCLUDED (main.py uses QLocalServer & QLocalSocket for single-instance IPC).
a = Analysis(
    ["main.py"],
    pathex=[],
    binaries=[],
    datas=RUNTIME_DATAS,
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "PySide6.QtWebEngineCore",
        "PySide6.QtWebEngineWidgets",
        "PySide6.QtPdf",
        "PySide6.QtPdfWidgets",
        "PySide6.QtQml",
        "PySide6.QtQuick",
        "PySide6.QtQuickWidgets",
        "PySide6.QtOpenGL",
        "PySide6.QtOpenGLWidgets",
        "PySide6.QtSvg",
        "PySide6.QtSvgWidgets",
        "PySide6.QtVirtualKeyboard",
    ],
    noarchive=False,
    optimize=0,
)

_EXCLUDED_BIN_NAMES = {
    "opengl32sw.dll",
    "qt6quick.dll",
    "qt6qml.dll",
    "qt6qmlmodels.dll",
    "qt6qmlmeta.dll",
    "qt6qmlworkerscript.dll",
    "qt6pdf.dll",
    "qt6opengl.dll",
    "qt6svg.dll",
    "qt6virtualkeyboard.dll",
    "qsvgicon.dll",
    "qtvirtualkeyboardplugin.dll",
    "qtuiotouchplugin.dll",
    "qnetworklistmanager.dll",
    "qdirect2d.dll",
    "qminimal.dll",
    "qgif.dll",
    "qicns.dll",
    "qjpeg.dll",
    "qpdf.dll",
    "qsvg.dll",
    "qtga.dll",
    "qtiff.dll",
    "qwbmp.dll",
    "qwebp.dll",
}


def _keep_binary(entry: tuple) -> bool:
    dst_norm = str(entry[0]).replace("/", "\\").lower()
    base = dst_norm.rsplit("\\", 1)[-1]
    if base in _EXCLUDED_BIN_NAMES:
        return False
    if "\\plugins\\qmltooling\\" in dst_norm or "\\plugins\\virtualkeyboard\\" in dst_norm:
        return False
    return True


def _keep_data(entry: tuple) -> bool:
    dst_norm = str(entry[0]).replace("/", "\\").lower()
    if dst_norm.startswith("pyside6\\translations\\") and dst_norm.endswith(".qm"):
        return False
    return True


a.binaries = [b for b in a.binaries if _keep_binary(b)]
a.datas = [d for d in a.datas if _keep_data(d)]

BOOT_SPLASH_PNG = _generate_bootloader_splash_png()
splash = AIconomyBootSplash(
    str(BOOT_SPLASH_PNG),
    binaries=a.binaries,
    datas=a.datas,
    total_items=len(a.binaries) + len(a.datas),
    always_on_top=True,
    center="primary",
    minify_script=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    splash,
    splash.binaries,
    [],
    name="AIconomy",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version=_build_pe_version_info(),
    icon=["assets/aiconomy.ico"],
)
