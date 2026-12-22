@echo off
title Media Sorter
cd /d "%~dp0"
set "PY=%~dp0..\ComfyUI\.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo Could not find ComfyUI's Python at "%PY%". See README.md.
  pause
  exit /b 1
)
"%PY%" -m sorter.server %*
if errorlevel 1 pause
