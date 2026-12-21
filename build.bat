@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
    call setup.bat
    if errorlevel 1 exit /b 1
)
".venv\Scripts\python.exe" -m PyInstaller --version >nul 2>&1
if errorlevel 1 (
    echo Installing PyInstaller into .venv...
    ".venv\Scripts\python.exe" -m pip install pyinstaller
    if errorlevel 1 goto failed
)
echo Building standalone Windows executable...
".venv\Scripts\python.exe" -X utf8 -c "import PyInstaller.__main__ as m; m.run(['--noconfirm','--clean','--onefile','--windowed','--name','scroll-ocr-tool','--icon','scroll_ocr.ico','--add-data','scroll_ocr.ico;.','--add-data','docs/\u4f7f\u7528\u8bf4\u660e.md;docs','--hidden-import','pynput.keyboard._win32','--hidden-import','pynput.mouse._win32','--exclude-module','PyAutoGUI','--exclude-module','shapely','--exclude-module','matplotlib','--exclude-module','scipy','--exclude-module','pytest','app.py'])"
if errorlevel 1 goto failed
echo Build succeeded: %~dp0dist\scroll-ocr-tool.exe
exit /b 0
:failed
echo Build failed. Check the errors above.
exit /b 1
