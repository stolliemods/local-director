@echo off
cd /d "%~dp0"
set "VENV_PY=%~dp0.venv\Scripts\python.exe"

if not exist "%VENV_PY%" (
  echo First run: creating Python environment...
  where py >nul 2>&1 && py -3 -m venv .venv
  if not exist "%VENV_PY%" python -m venv .venv
)
if not exist "%VENV_PY%" (
  echo ERROR: Could not create .venv. Install Python 3 and tick "Add Python to PATH".
  pause
  exit /b 1
)

REM Use this folder's venv directly. activate.bat hard-codes the path from when
REM the venv was created, so a copied folder would otherwise run system Python
REM and fail with ModuleNotFoundError: No module named 'requests'.
"%VENV_PY%" -m pip install -q -r requirements.txt
if errorlevel 1 (
  echo ERROR: Could not install packages from requirements.txt.
  pause
  exit /b 1
)
"%VENV_PY%" -c "import requests,flask,websocket" 2>nul
if errorlevel 1 (
  echo ERROR: The app environment is missing packages ^(requests/flask^).
  pause
  exit /b 1
)

start "" /b cmd /c "timeout /t 3 >nul & start http://127.0.0.1:7860"
"%VENV_PY%" app.py
pause
