@echo off
setlocal
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (echo Run ����_REINFORCE_ENERGY.bat and complete verification first.& pause & exit /b 1)
.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --windowed --name "REINFORCE ENERGY" --collect-all pyqtgraph main.py
if errorlevel 1 (echo Packaging failed.& pause & exit /b 1)
echo EXE created under dist\REINFORCE ENERGY\
pause
