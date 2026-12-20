@echo off
rem Lance le pont externe en mode developpeur.
cd /d "%~dp0"
.\.venv\Scripts\python.exe .\bridge.py --dev
pause
