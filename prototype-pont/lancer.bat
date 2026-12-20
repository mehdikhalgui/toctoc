@echo off
rem Lance le pont en mode service (--serve), parametres par defaut du README.md.
cd /d "%~dp0"
if "%TOCTOC_PONT_SECRET%"=="" set /p TOCTOC_PONT_SECRET="Secret du pont (TOCTOC_PONT_SECRET) : "
.\.venv\Scripts\python.exe .\pont.py --serve
pause
