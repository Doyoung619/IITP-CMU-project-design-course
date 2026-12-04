@echo off
cd /d "%~dp0"
python -B -u console.py resume --deploy --open
if errorlevel 1 pause
