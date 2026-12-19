@echo off
REM ================================================================
REM  LBAG Installer launcher
REM  1) Make sure Python exists (install via winget if missing)
REM  2) Hand over to install.py in the same folder
REM
REM  IMPORTANT: keep this file ASCII-only with CRLF line endings.
REM  cmd.exe misparses LF-only files inside if/for blocks, and
REM  non-ASCII bytes get garbled on the default GBK console.
REM  All Chinese messages are printed by install.py instead.
REM ================================================================
chcp 65001 >nul
setlocal enabledelayedexpansion

REM Python ??? UTF-8?????? chcp 65001 ???????
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"

set "SCRIPT_DIR=%~dp0"
set "INSTALL_PY=%SCRIPT_DIR%install.py"

if not exist "%INSTALL_PY%" (
    echo [ERROR] install.py was not found next to install.bat
    pause
    exit /b 1
)

set "PYEXE="

REM ---- 1) py launcher ----
where py >nul 2>nul
if not errorlevel 1 (
    py -3 -c "import sys" >nul 2>nul
    if not errorlevel 1 set "PYEXE=py -3"
)

REM ---- 2) python on PATH ----
if not defined PYEXE (
    where python >nul 2>nul
    if not errorlevel 1 (
        python -c "import sys" >nul 2>nul
        if not errorlevel 1 set "PYEXE=python"
    )
)

REM ---- 3) common install locations (py/python not on PATH) ----
if not defined PYEXE (
    if exist "C:\python\python.exe" set "PYEXE=C:\python\python.exe"
)
if not defined PYEXE (
    if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" set "PYEXE=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
)
if not defined PYEXE (
    if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PYEXE=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
)

REM ---- 4) last resort: install Python via winget ----
if not defined PYEXE (
    echo [INFO] Python not found, trying to install it with winget ...
    where winget >nul 2>nul
    if errorlevel 1 (
        echo [ERROR] winget is not available. Please install Python 3.10+ manually:
        echo         https://www.python.org/downloads/
        echo         Remember to tick "Add Python to PATH".
        pause
        exit /b 2
    )
    winget install --silent --accept-package-agreements --accept-source-agreements Python.Python.3.12
    if errorlevel 1 (
        echo [ERROR] winget failed. Please install Python 3.10+ manually.
        pause
        exit /b 2
    )
    where py >nul 2>nul
    if not errorlevel 1 (set "PYEXE=py -3") else (set "PYEXE=python")
)

echo [INFO] Using Python: !PYEXE!
echo.

REM ???????? install.py?? --dir?--no-shortcut?--no-run?
!PYEXE! "%INSTALL_PY%" %*
set "RC=%errorlevel%"

echo.
if "%RC%"=="0" (
    echo [DONE] LBAG installed successfully.
) else (
    echo [FAILED] installation did not finish, exit code %RC%
)
pause
exit /b %RC%
