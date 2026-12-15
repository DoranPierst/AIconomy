@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
echo Stopping any running AIconomy instance...
taskkill /f /im AIconomy.exe >nul 2>&1
timeout /t 1 /nobreak >nul
if exist "dist\AIconomy.exe" del /f /q "dist\AIconomy.exe"
if exist "dist\AIconomy.exe.sha256" del /f /q "dist\AIconomy.exe.sha256"

echo [1/3] Compiling native RAM secret bridge (aiconomy-bridge.exe)...
if not exist "%WINDIR%\Microsoft.NET\Framework64\v4.0.30319\csc.exe" (
  echo ERROR: csc.exe not found under Framework64\v4.0.30319!
  exit /b 1
)
"%WINDIR%\Microsoft.NET\Framework64\v4.0.30319\csc.exe" /nologo /optimize+ /target:exe /r:System.Web.Extensions.dll /out:"assets\aiconomy-bridge.exe" "app\bridge_host.cs"
if errorlevel 1 (
  echo ERROR: Failed to compile app\bridge_host.cs!
  exit /b 1
)

echo [2/3] Syncing dependencies and PyInstaller...
uv sync --dev
if errorlevel 1 (
  echo ERROR: uv sync failed!
  exit /b 1
)

echo [3/3] Building AIconomy.exe...
uv run pyinstaller --noconfirm --onefile --windowed --name "AIconomy" ^
  --icon "assets/aiconomy.ico" ^
  --add-data "version.json;." ^
  --add-data "assets;assets" ^
  --exclude-module PySide6.QtWebEngineCore ^
  --exclude-module PySide6.QtWebEngineWidgets ^
  --exclude-module PySide6.QtPdf ^
  --exclude-module PySide6.QtQml ^
  --exclude-module PySide6.QtQuick ^
  main.py
if errorlevel 1 (
  echo ERROR: PyInstaller build failed!
  exit /b 1
)
if not exist "dist\AIconomy.exe" (
  echo ERROR: dist\AIconomy.exe was not produced!
  exit /b 1
)
uv run python -c "import hashlib, pathlib; p=pathlib.Path('dist/AIconomy.exe'); d=hashlib.sha256(p.read_bytes()).hexdigest().lower(); pathlib.Path('dist/AIconomy.exe.sha256').write_text(f'{d}  AIconomy.exe\n', encoding='utf-8')"
if errorlevel 1 (
  echo ERROR: Failed to generate SHA-256 manifest!
  exit /b 1
)
echo.
echo Done! Standalone executable: %~dp0dist\AIconomy.exe
pause
