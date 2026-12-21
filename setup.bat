@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if exist ".venv\Scripts\python.exe" goto install
py -3.12 -m venv .venv
if errorlevel 1 python -m venv .venv
if not exist ".venv\Scripts\python.exe" goto failed
:install
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -c "import tkinter, cv2, mss, numpy, PIL, pynput, rapidocr_onnxruntime"
if errorlevel 1 goto failed
exit /b 0
:failed
echo Setup failed. Check Python 3.12, network access, and the errors above.
pause
exit /b 1
