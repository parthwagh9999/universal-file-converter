@echo off
setlocal EnableExtensions EnableDelayedExpansion

REM ============================================================================
REM Universal File Converter - Windows Debug Launcher
REM Keeps console visible with verbose logs, Python dev mode, and engine audit.
REM ============================================================================

pushd "%~dp0" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Could not switch to repository directory "%~dp0".
    if not defined UFC_NO_PAUSE pause
    exit /b 1
)

set "APP_TITLE=Universal File Converter (Debug Mode)"
set "VENV_DIR=%CD%\.venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
set "REQ_FILE=%CD%\requirements.txt"

echo ============================================================================
echo  %APP_TITLE%
echo  Working Directory: %CD%
echo ============================================================================

REM ----------------------------------------------------------------------------
REM 1. Locate Python 3.12+
REM ----------------------------------------------------------------------------
set "SYS_PY="
if not exist "%VENV_PY%" goto :find_sys_py
"%VENV_PY%" -c "import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)" >nul 2>&1
if not errorlevel 1 set "SYS_PY=%VENV_PY%"
if defined SYS_PY goto :venv_ready

:find_sys_py

for %%C in ("py -3.13" "py -3.12" "py -3" "python" "python3") do call :try_python %%C
if defined SYS_PY goto :venv_ready

echo [ERROR] Python 3.12+ not found. Please install Python 3.12 or 3.13.
if not defined UFC_NO_PAUSE pause
popd >nul 2>&1
exit /b 1

:try_python
if defined SYS_PY goto :eof
%~1 -c "import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)" >nul 2>&1
if not errorlevel 1 set "SYS_PY=%~1"
goto :eof

:venv_ready
if exist "%VENV_PY%" goto :check_deps
echo [SETUP] Creating .venv using %SYS_PY% ...
%SYS_PY% -m venv "%VENV_DIR%"
if not errorlevel 1 goto :check_deps
echo [ERROR] Failed to create .venv.
if not defined UFC_NO_PAUSE pause
popd >nul 2>&1
exit /b 1

:check_deps
echo [ENV] Python executable: %VENV_PY%
"%VENV_PY%" --version

"%VENV_PY%" -c "import PySide6; print('[ENV] PySide6:', PySide6.__version__)" 2>nul
if not errorlevel 1 goto :probe_engines

if not exist "%REQ_FILE%" (
    echo [ERROR] PySide6 not installed and requirements.txt missing.
    if not defined UFC_NO_PAUSE pause
    popd >nul 2>&1
    exit /b 1
)
echo [SETUP] Installing dependencies from requirements.txt ...
"%VENV_PY%" -m pip install -r "%REQ_FILE%"
if errorlevel 1 (
    echo [ERROR] Dependency installation failed.
    if not defined UFC_NO_PAUSE pause
    popd >nul 2>&1
    exit /b 1
)

:probe_engines
echo.
echo [ENGINES] Probing optional external binaries on PATH:
for %%E in (ffmpeg.exe ffprobe.exe 7z.exe soffice.exe gswin64c.exe pandoc.exe ebook-convert.exe inkscape.exe magick.exe) do call :probe_one %%E
echo   Note: C:\Windows\System32\convert.exe is Windows NTFS utility, never ImageMagick.
echo.
goto :launch

:probe_one
where %1 >nul 2>&1
if errorlevel 1 (
    echo   - %1 : not found on PATH ^(pure-Python routes still active^)
    goto :eof
)
for /f "delims=" %%P in ('where %1 2^>nul') do echo   - %1 : %%P
goto :eof

:launch
set "PYTHONPATH=%CD%"
set "UFC_DEBUG=1"
set "UFC_LOG_LEVEL=DEBUG"
set "PYTHONFAULTHANDLER=1"
set "PYTHONUNBUFFERED=1"

echo [LAUNCH] Starting: "%VENV_PY%" -X dev -m app.main --verbose --console %*
echo ----------------------------------------------------------------------------
"%VENV_PY%" -X dev -m app.main --verbose --console %*
set "EXIT_CODE=%ERRORLEVEL%"

echo ----------------------------------------------------------------------------
echo [EXIT] Process exited with code %EXIT_CODE%.
if not "%EXIT_CODE%"=="0" echo [HINT] Check logs under %%LOCALAPPDATA%%\Universal File Converter\logs\converter.log
if not defined UFC_NO_PAUSE pause
popd >nul 2>&1
exit /b %EXIT_CODE%
