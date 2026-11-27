@echo off
rem Starts the Offload helper on Windows. Needs Python 3 and iTunes or Apple Devices installed.
cd /d "%~dp0"
where python >nul 2>nul || (echo Python 3 is required. Get it from https://www.python.org/downloads/ & pause & exit /b 1)
if not exist .venv ( echo First run: setting things up... & python -m venv .venv )
call .venv\Scripts\activate.bat
pip install -q --disable-pip-version-check -r requirements.txt
pip install -q --disable-pip-version-check -r requirements-optional.txt >nul 2>nul
python helper\server.py %*
pause
