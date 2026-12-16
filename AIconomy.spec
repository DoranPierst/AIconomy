# -*- mode: python ; coding: utf-8 -*-
import os
import pathlib
import subprocess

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

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="AIconomy",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=["assets/aiconomy.ico"],
)
