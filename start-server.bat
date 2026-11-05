@echo off
title Instagram Reel to MP3 Converter - Local Server
echo =======================================================
echo Starting Local Backend Server on http://127.0.0.1:8000
echo =======================================================
echo.
cd /d "%~dp0backend"
".venv\Scripts\python.exe" -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
pause
