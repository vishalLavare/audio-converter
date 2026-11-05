@echo off
cd /d "%~dp0"
title Audio Converter - Batch Downloader

set "CSV_FILE=%~1"
if "%CSV_FILE%"=="" set "CSV_FILE=sample_urls.csv"

echo ========================================================
echo  Audio Batch Downloader (YouTube, Instagram, Facebook)
echo ========================================================
echo Target CSV: %CSV_FILE%
echo.

if not exist "%CSV_FILE%" (
    echo [-] Error: File not found: "%CSV_FILE%"
    echo Please make sure the CSV file exists or drag-and-drop it onto this .bat file.
    echo.
    pause
    exit /b 1
)

if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" batch_downloader.py "%CSV_FILE%"
) else (
    python batch_downloader.py "%CSV_FILE%"
)

echo.
pause

