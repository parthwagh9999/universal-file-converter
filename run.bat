@echo off
setlocal EnableExtensions EnableDelayedExpansion

REM ============================================================================
REM Universal File Converter - Windows One-Click Launcher
REM Local-first, zero telemetry, never modifies user data.
REM Fast-path: zero extra subprocesses when .venv and .deps_stamp are current.
REM ============================================================================

pushd "%~dp0" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Could not switch to repository directory "%~dp0".
    if not defined UFC_NO_PAUSE pause
    exit /b 1
)

set "APP_TITLE=Universal File Converter"
set "VENV_DIR=%CD%\.venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
set "VENV_PYW=%VENV_DIR%\Scripts\pythonw.exe"
set "REQ_FILE=%CD%\requirements.txt"
set "STAMP_FILE=%VENV_DIR%\.deps_stamp"

REM ----------------------------------------------------------------------------
REM Fast-Path: if .venv\Scripts\pythonw.exe + .deps_stamp match requirements.txt
REM metadata (size + mtime), launch pythonw.exe immediately with 0 extra spawns.
REM ----------------------------------------------------------------------------
if defined UFC_FORCE_CHECK goto :full_check
if not exist "%VENV_PYW%" goto :full_check
if not exist "%STAMP_FILE%" goto :full_check
if not exist "%REQ_FILE%" goto :launch_gui

set "REQ_SIG="
set "OLD_SIG="
for %%A in ("%REQ_FILE%") do set "REQ_SIG=%%~tA_%%~zA"
set /p OLD_SIG=<"%STAMP_FILE%"
if "!REQ_SIG!"=="!OLD_SIG!" goto :launch_gui

REM ----------------------------------------------------------------------------
REM 1. Full Setup / First-Run Check: Locate existing .venv or Python 3.12+
REM ----------------------------------------------------------------------------
:full_check
set "SYS_PY="
if not exist "%VENV_PY%" goto :find_sys_py
"%VENV_PY%" -c "import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)" >nul 2>&1
if not errorlevel 1 set "SYS_PY=%VENV_PY%"
if defined SYS_PY goto :venv_check

:find_sys_py

for %%C in ("py -3.13" "py -3.12" "py -3" "python" "python3") do call :try_python %%C
if defined SYS_PY goto :venv_check

call :fatal_error "Python 3.12 or newer was not found." "Install Python 3.12 or 3.13 from https://www.python.org/downloads/ and ensure Python or the py launcher is on PATH."
exit /b 1

:try_python
if defined SYS_PY goto :eof
%~1 -c "import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)" >nul 2>&1
if not errorlevel 1 set "SYS_PY=%~1"
goto :eof

REM ----------------------------------------------------------------------------
REM 2. Create .venv if missing
REM ----------------------------------------------------------------------------
:venv_check
if exist "%VENV_PY%" goto :deps_check
echo [%APP_TITLE%] Creating virtual environment in .venv ...
%SYS_PY% -m venv "%VENV_DIR%"
if not errorlevel 1 goto :deps_check
call :fatal_error "Failed to create Python virtual environment .venv." "Verify write permissions in %CD% and that Python venv module is installed."
exit /b 1

REM ----------------------------------------------------------------------------
REM 3. Install/verify pinned dependencies from requirements.txt if needed
REM ----------------------------------------------------------------------------
:deps_check
set "NEEDS_INSTALL=0"
set "REQ_SIG="
set "OLD_SIG="

if not exist "%REQ_FILE%" goto :check_core_imports
for %%A in ("%REQ_FILE%") do set "REQ_SIG=%%~tA_%%~zA"
if exist "%STAMP_FILE%" set /p OLD_SIG=<"%STAMP_FILE%"
if not "!REQ_SIG!"=="!OLD_SIG!" set "NEEDS_INSTALL=1"

:check_core_imports

"%VENV_PY%" -c "import PySide6, PIL, pymupdf, pikepdf, pandas" >nul 2>&1
if errorlevel 1 set "NEEDS_INSTALL=1"

if "!NEEDS_INSTALL!"=="0" goto :preflight_check

if not exist "%REQ_FILE%" (
    call :fatal_error "requirements.txt is missing and core dependencies are not installed." "Restore requirements.txt or install dependencies manually into .venv."
    exit /b 1
)

REM Offline check: if all active pinned requirements match .venv (PEP 508 marker aware) and import cleanly, skip pip
"%VENV_PY%" -c "import importlib.metadata as m, pathlib, sys; from packaging.requirements import Requirement; b=pathlib.Path(sys.argv[1]).read_bytes(); txt=b.decode('utf-16') if b[:2] in (b'\xff\xfe',b'\xfe\xff') else b.decode('utf-8-sig'); reqs=[Requirement(l.strip()) for l in txt.splitlines() if l.strip() and not l.strip().startswith(('#','-'))]; [sys.exit(1) for r in reqs if (not r.marker or r.marker.evaluate()) and not r.specifier.contains(m.version(r.name), prereleases=True)]" "%REQ_FILE%" >nul 2>&1
if errorlevel 1 goto :run_pip
"%VENV_PY%" -c "import PySide6, PIL, pymupdf, pikepdf, pandas" >nul 2>&1
if errorlevel 1 goto :run_pip
if defined REQ_SIG >"%STAMP_FILE%" echo !REQ_SIG!
goto :preflight_check

:run_pip
echo [%APP_TITLE%] Installing/verifying pinned dependencies from requirements.txt ...
"%VENV_PY%" -m pip install --upgrade pip >nul 2>&1
"%VENV_PY%" -m pip install -r "%REQ_FILE%"
if not errorlevel 1 (
    if defined REQ_SIG >"%STAMP_FILE%" echo !REQ_SIG!
    goto :preflight_check
)
call :fatal_error "Failed to install required Python dependencies." "Check your network connection or run run_debug.bat for detailed pip logs."
exit /b 1

REM ----------------------------------------------------------------------------
REM 4. Preflight import check on first/updated setup before detaching pythonw.exe
REM ----------------------------------------------------------------------------
:preflight_check
set "PREFLIGHT_ERR=%TEMP%\ufc_startup_error.log"
"%VENV_PY%" -c "import app.main, ui.main_window" >nul 2>"%PREFLIGHT_ERR%"
if not errorlevel 1 (
    del "%PREFLIGHT_ERR%" >nul 2>&1
    goto :launch_gui
)

if exist "%PREFLIGHT_ERR%" type "%PREFLIGHT_ERR%"
del "%PREFLIGHT_ERR%" >nul 2>&1
call :fatal_error "Application startup preflight failed: app.main or ui.main_window could not be loaded." "Run run_debug.bat for full traceback details."
exit /b 1

REM ----------------------------------------------------------------------------
REM 5. Launch GUI cleanly with pythonw.exe (single instance, no console window)
REM ----------------------------------------------------------------------------
:launch_gui
set "PYTHONPATH=%CD%"
if exist "%VENV_PYW%" (
    start "" "%VENV_PYW%" -m app.main %*
) else (
    start "" "%VENV_PY%" -m app.main %*
)

popd >nul 2>&1
exit /b 0

:fatal_error
set "MSG_MAIN=%~1"
set "MSG_HINT=%~2"
echo.
echo ============================================================================
echo  [FATAL STARTUP ERROR] %APP_TITLE%
echo ============================================================================
echo  %MSG_MAIN%
echo  %MSG_HINT%
echo ============================================================================
echo.
if not defined UFC_NO_PAUSE (
    powershell -NoProfile -Command "Add-Type -AssemblyName PresentationFramework; [System.Windows.MessageBox]::Show('%MSG_MAIN%' + [Environment]::NewLine + [Environment]::NewLine + '%MSG_HINT%', '%APP_TITLE% - Startup Error', 'OK', 'Error') | Out-Null" >nul 2>&1
    pause
)
popd >nul 2>&1
exit /b 1
