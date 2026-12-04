@echo off
setlocal
cd /d "%~dp0"

if not exist .venv (
  echo Tao moi truong ao...
  py -3.15 -m venv .venv 2>nul || py -3 -m venv .venv
  .venv\Scripts\python -m pip install --upgrade pip >nul
  .venv\Scripts\pip install -q -r requirements.txt
)

.venv\Scripts\python run.py %*
