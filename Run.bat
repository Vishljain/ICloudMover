@echo off
REM Run iCloud Mover straight from source, no build step needed.
cd /d "%~dp0"
start "" pythonw main.py
