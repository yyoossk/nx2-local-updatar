@echo off
setlocal
cd /d %~dp0
set NX2_POKELDN_PATH=%~dp0refs\pokeldn
if not exist .venv (
  py -3.12 -m venv .venv
  .venv\Scripts\python -m pip install -r requirements.txt
)
.venv\Scripts\python app\main.py
endlocal
