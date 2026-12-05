@echo off
rem Status-aware agent TEST launcher: visible console window, real-time output.
rem For long-term background use run_windows.bat instead.
rem Usage: double-click this file, press Ctrl+C to stop.
cd /d "%~dp0"
where pythonw >nul 2>nul
if %errorlevel%==0 (
  python windows_agent.py
) else (
  powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0windows_agent.ps1"
)
echo.
echo Agent exited.
pause
