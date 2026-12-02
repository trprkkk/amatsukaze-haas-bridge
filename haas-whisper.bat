@echo off
rem ---------------------------------------------------------------------------
rem Manual test wrapper.
rem For Amatsukaze, set the Whisper path to haas-whisper.exe, NOT this .bat.
rem Amatsukaze launches the path directly with CreateProcess, which cannot run
rem a batch file.
rem ---------------------------------------------------------------------------
chcp 65001 >nul
setlocal
set "DIR=%~dp0"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"
set "SPEECH_NO_UPDATE_CHECK=1"
set "NO_COLOR=1"

rem Prefer speech.exe / ffmpeg.exe next to this file.
if exist "%DIR%speech.exe" set "HAAS_BRIDGE_SPEECH=%DIR%speech.exe"
if exist "%DIR%ffmpeg.exe" set "HAAS_BRIDGE_FFMPEG=%DIR%ffmpeg.exe"

rem Use the exe launcher when available (same path as Amatsukaze).
if exist "%DIR%haas-whisper.exe" (
    "%DIR%haas-whisper.exe" %*
    exit /b %ERRORLEVEL%
)

python "%DIR%haas_whisper_bridge.py" %*
if not errorlevel 9009 exit /b %ERRORLEVEL%

rem Fallback to the Python launcher.
py -3 "%DIR%haas_whisper_bridge.py" %*
exit /b %ERRORLEVEL%
