@echo off
rem Status-aware agent launcher: auto-detects pythonw; falls back to PowerShell.
rem Config file: agent_config.json (auto-generated from template if missing).
rem Log file: agent.log in this folder.
cd /d "%~dp0"
where pythonw >nul 2>nul
if %errorlevel%==0 (
  start "" /min pythonw windows_agent.py
) else (
  start "" /min powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%~dp0windows_agent.ps1"
)
exit /b 0
