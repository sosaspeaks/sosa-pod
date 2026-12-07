@echo off
cd /d "%~dp0"
start "" "http://127.0.0.1:8000"

py -m uvicorn app:app --host 127.0.0.1 --port 8000
if %errorlevel% neq 0 (
    python -m uvicorn app:app --host 127.0.0.1 --port 8000
)
pause