@echo off
setlocal
pushd "%~dp0"
if errorlevel 1 (echo Could not open the app folder.& pause & exit /b 1)
if not exist requirements.txt (
  echo The app files are incomplete in this folder.
  echo Extract the complete REINFORCE_ENERGY_source.zip and run this script from that folder.
  echo Do not copy this .bat file to the desktop by itself.
  pause
  popd
  exit /b 1
)
if not exist .venv\Scripts\python.exe (
  python -m venv .venv
  if errorlevel 1 (echo Python 3.11 or newer was not found. Install Python first.& pause & popd & exit /b 1)
)
.venv\Scripts\python.exe -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 (echo Dependency installation failed. Check your internet connection.& pause & popd & exit /b 1)
start "" ".venv\Scripts\pythonw.exe" main.py
popd
