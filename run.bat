@echo off
REM ============================================================================
REM  Ultimate Music Bot -- launcher (Windows)
REM
REM  ASCII-ONLY BY DESIGN -- do not put Vietnamese text in this file.
REM  cmd.exe parses a .bat using the *current* console codepage, so diacritics
REM  get mangled on any machine that is not already at cp65001, and a UTF-8 BOM
REM  would break the very first line. All Vietnamese output comes from the bot
REM  itself, after the chcp below.
REM
REM  Usage:
REM      run.bat                 create/reuse .venv, install deps, start bot
REM      run.bat --update        force a reinstall of requirements.txt
REM      run.bat --recreate      delete .venv and rebuild it from scratch
REM      run.bat --selftest      start with AUDIO_SELFTEST=1 (probe ffmpeg
REM                              filters against the real binary)
REM      run.bat --help
REM ============================================================================

setlocal EnableExtensions

REM UTF-8 console + UTF-8 Python. The bot also calls _force_utf8_streams(),
REM but setting these first means even an early crash traceback is readable.
chcp 65001 >nul 2>&1
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

REM Run from the script's own folder, whatever the caller's cwd was.
cd /d "%~dp0"

set "VENV_DIR=.venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
set "BOT=main.py"
set "REQ=requirements.txt"
set "STAMP=%VENV_DIR%\.requirements.sha256"

set "FORCE_UPDATE=0"
set "RECREATE=0"

REM --------------------------------------------------------------- arguments
:parse_args
if "%~1"=="" goto args_done
if /i "%~1"=="--help" goto show_help
if /i "%~1"=="-h" goto show_help
if /i "%~1"=="/?" goto show_help
if /i "%~1"=="--update" (
    set "FORCE_UPDATE=1"
    shift
    goto parse_args
)
if /i "%~1"=="--recreate" (
    set "RECREATE=1"
    shift
    goto parse_args
)
if /i "%~1"=="--selftest" (
    set "AUDIO_SELFTEST=1"
    shift
    goto parse_args
)
echo [ERROR] Unknown option: %~1
echo         Run "run.bat --help" to see the supported options.
goto fail

:args_done

echo ============================================================
echo   Ultimate Music Bot
echo ============================================================
echo.

REM ------------------------------------------------------------ sanity check
if not exist "%BOT%" (
    echo [ERROR] Bot script not found: %BOT%
    echo         Expected it next to run.bat, in:
    echo         %CD%
    goto fail
)
if not exist "%REQ%" (
    echo [ERROR] %REQ% not found next to run.bat.
    goto fail
)

REM -------------------------------------------------------- find a base python
REM Only needed to *create* the venv. Requires 3.10+ (yt-dlp / yt-dlp-ejs /
REM the deno wheel all floor there). Also rejects the Microsoft Store stub,
REM which exits nonzero instead of running code.
if exist "%VENV_PY%" if "%RECREATE%"=="0" goto have_python

call :try_py "py -3"
if defined BASE_PY goto have_python
call :try_py "python"
if defined BASE_PY goto have_python
call :try_py "python3"
if defined BASE_PY goto have_python
goto no_python

:have_python

REM ------------------------------------------------------------------- venv
if "%RECREATE%"=="1" (
    if exist "%VENV_DIR%" (
        echo [*] --recreate: removing "%VENV_DIR%" ...
        rmdir /s /q "%VENV_DIR%"
    )
)

if not exist "%VENV_PY%" (
    echo [*] Creating virtual environment in "%VENV_DIR%" using: %BASE_PY%
    %BASE_PY% -m venv "%VENV_DIR%"
    if errorlevel 1 (
        echo [ERROR] Failed to create the virtual environment.
        echo         On some systems the venv module is a separate package.
        goto fail
    )
    echo [*] Upgrading pip ...
    "%VENV_PY%" -m pip install --disable-pip-version-check --upgrade pip
    REM A brand-new venv always needs the requirements installed.
    set "FORCE_UPDATE=1"
)

if not exist "%VENV_PY%" (
    echo [ERROR] "%VENV_PY%" is missing even after venv creation.
    goto fail
)

REM ------------------------------------------------- activate-equivalent PATH
REM This is the part that "activate" does and that launching python.exe by
REM absolute path does NOT: put the venv's Scripts dir on PATH.
REM Without it, shutil.which("deno") returns None inside the bot, yt-dlp has no
REM JS runtime, and YouTube answers 403/SABR -- even though deno.exe is sitting
REM right there in .venv\Scripts. Verified: prepending this makes which() resolve.
set "VIRTUAL_ENV=%CD%\%VENV_DIR%"
set "PATH=%CD%\%VENV_DIR%\Scripts;%PATH%"

REM ------------------------------------------- install deps only when needed
REM Hash requirements.txt and compare against the stamp written after the last
REM successful install. Avoids a pip run on every single launch.
set "REQ_HASH="
set "OLD_HASH="
for /f "skip=1 delims=" %%H in ('certutil -hashfile "%REQ%" SHA256 2^>nul') do (
    if not defined REQ_HASH set "REQ_HASH=%%H"
)
if exist "%STAMP%" set /p OLD_HASH=<"%STAMP%"

set "NEED_INSTALL=0"
if "%FORCE_UPDATE%"=="1" set "NEED_INSTALL=1"
if not defined REQ_HASH set "NEED_INSTALL=1"
if not "%REQ_HASH%"=="%OLD_HASH%" set "NEED_INSTALL=1"

if "%NEED_INSTALL%"=="1" (
    echo [*] Installing dependencies from %REQ% ...
    echo     First run pulls about 42 MB of wheels; Deno unpacks to ~97 MB.
    "%VENV_PY%" -m pip install --disable-pip-version-check -r "%REQ%"
    if errorlevel 1 (
        echo.
        echo [ERROR] Dependency installation failed.
        echo         Common causes:
        echo           - no network / proxy blocking PyPI
        echo           - Python older than 3.10
        echo           - discord.py[voice] cannot resolve PyNaCl; if so, try:
        echo               "%VENV_PY%" -m pip install "discord.py==2.7.1" "PyNaCl" "davey" "audioop-lts"
        goto fail
    )
    REM Redirect first: "echo %VAR%>file" would eat a trailing digit into the ">".
    if defined REQ_HASH (>"%STAMP%" echo %REQ_HASH%)
    echo [*] Dependencies installed.
) else (
    echo [*] Dependencies already up to date. Use --update to force a reinstall.
)

REM ------------------------------------------------------------------- .env
if not exist ".env" (
    if exist ".env.example" (
        echo [*] No .env found -- creating one from .env.example ...
        copy /y ".env.example" ".env" >nul
        echo.
        echo [ACTION REQUIRED] Open .env and set DISCORD_TOKEN, then run this again.
        echo                   Token: Discord Developer Portal ^> Bot ^> Reset Token
        goto fail
    )
    echo [WARN] No .env and no .env.example found.
    echo        The bot will only start if DISCORD_TOKEN is set in the environment.
)

REM Presence check only -- never echo the value. A missing token here is a WARN,
REM not a failure: it may legitimately live in data\.env or in the real
REM environment. Python's own error is the authority.
if exist ".env" (
    set "TOKEN_OK="
    findstr /r /c:"^ *DISCORD_TOKEN *=[^ ]" /c:"^ *BOT_TOKEN *=[^ ]" /c:"^ *TOKEN *=[^ ]" ".env" >nul 2>&1
    if not errorlevel 1 set "TOKEN_OK=1"
    if not defined TOKEN_OK (
        echo [WARN] .env has no non-empty DISCORD_TOKEN line.
        echo        Open .env, paste the token after "DISCORD_TOKEN=", and save.
        echo        The bot cannot log in until you do.
    )
)

REM ----------------------------------------------------------- JS runtime check
REM yt-dlp needs a JS runtime to solve YouTube's challenges. requirements.txt
REM installs one into the venv; this confirms the PATH fix above worked.
where deno >nul 2>&1
if errorlevel 1 (
    echo [WARN] No "deno" on PATH. yt-dlp has no JS runtime, so YouTube will
    echo        likely answer 403. Reinstall deps with: run.bat --update
) else (
    echo [*] JS runtime: deno found.
)

REM ----------------------------------------------------------------- ffmpeg
REM The bot's main() raises before login if ffmpeg cannot be resolved, so this
REM is the single most common first-run blocker. WARN rather than fail: the
REM user may have pointed FFMPEG_PATH at an absolute path we cannot see here.
where ffmpeg >nul 2>&1
if errorlevel 1 (
    echo.
    echo [WARN] ffmpeg was not found on PATH.
    echo        The bot REFUSES to start without it -- no audio decoding otherwise.
    echo        Install one of:
    echo            winget install --id Gyan.FFmpeg -e
    echo            choco install ffmpeg-full
    echo        Or set an absolute path in .env:
    echo            FFMPEG_PATH=C:\ffmpeg\bin\ffmpeg.exe
    echo        Ignore this if FFMPEG_PATH in .env already points at a real binary.
    echo.
) else (
    echo [*] ffmpeg found.
)

REM ------------------------------------------------------------------ launch
echo.
echo [*] Starting bot. Press Ctrl+C to stop.
echo ------------------------------------------------------------
echo.
"%VENV_PY%" "%BOT%"
set "RC=%ERRORLEVEL%"
echo.
echo ------------------------------------------------------------
if not "%RC%"=="0" (
    echo [*] Bot exited with code %RC%.
    echo     Scroll up for the traceback -- it is the real explanation.
    echo.
    pause
    endlocal
    exit /b %RC%
)
echo [*] Bot exited cleanly.
endlocal
exit /b 0

REM ============================================================ subroutines
:try_py
REM %~1 is a launcher command, e.g. "py -3". Sets BASE_PY only if it exists
REM and reports Python >= 3.10. No setlocal here, so the assignment persists.
%~1 -c "import sys; raise SystemExit(0 if sys.version_info[:2] >= (3,10) else 1)" >nul 2>&1
if errorlevel 1 exit /b 0
set "BASE_PY=%~1"
exit /b 0

REM ================================================================== labels
:show_help
echo Ultimate Music Bot -- launcher
echo.
echo   run.bat                 create/reuse .venv, install deps, start the bot
echo   run.bat --update        force a reinstall of requirements.txt
echo   run.bat --recreate      delete .venv and rebuild it from scratch
echo   run.bat --selftest      start with AUDIO_SELFTEST=1
echo   run.bat --help          show this text
echo.
echo Files it expects next to itself:
echo   %BOT%
echo   requirements.txt
echo   .env              (auto-created from .env.example on first run)
echo.
echo Requires Python 3.10 or newer, plus ffmpeg on PATH or FFMPEG_PATH in .env.
endlocal
exit /b 0

:no_python
echo [ERROR] No suitable Python found.
echo         Tried: "py -3", "python", "python3" -- none reported version 3.10+.
echo.
echo         Install from https://www.python.org/downloads/ and tick
echo         "Add python.exe to PATH", or:
echo             winget install --id Python.Python.3.13 -e
echo.
echo         Note: the Microsoft Store "python.exe" stub is rejected on purpose.
goto fail

:fail
echo.
pause
endlocal
exit /b 1
