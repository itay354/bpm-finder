@echo off
title BPM Finder
echo Starting BPM Finder...
echo.

:: Start Flask app in background
start /b "" "%~dp0venv\Scripts\python.exe" "%~dp0app.py" 2>nul

:: Wait for Flask to start
timeout /t 3 /nobreak >nul

:: Start Cloudflare tunnel (shows URL in this window)
echo Flask app running on http://localhost:5050
echo Starting Cloudflare tunnel...
echo.
"%ProgramFiles(x86)%\cloudflared\cloudflared.exe" tunnel --url http://localhost:5050
