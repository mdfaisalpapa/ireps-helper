@echo off
setlocal enabledelayedexpansion

set "SERVER_URL=%~1"
if "%SERVER_URL%"=="" set "SERVER_URL=http://127.0.0.1:8000"
set "ROOT_DIR=%~dp0"
if "%ROOT_DIR:~-1%"=="\" set "ROOT_DIR=%ROOT_DIR:~0,-1%"

if exist "%ROOT_DIR%\runtime\python.exe" (
    set "PY_EXE=%ROOT_DIR%\runtime\python.exe"
) else (
    set "PY_EXE=python"
)

"%PY_EXE%" -m venv "%ROOT_DIR%\.venv"
"%ROOT_DIR%\.venv\Scripts\python.exe" -m pip install --no-index --find-links "%SERVER_URL%/wheels/" playwright pymupdf pytesseract pillow markdown-it-py
"%ROOT_DIR%\.venv\Scripts\python.exe" "%ROOT_DIR%\bootstrap.py" "%SERVER_URL%"
