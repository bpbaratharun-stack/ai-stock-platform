@echo off
REM Auto-start the NSE Factor Screener backend (FastAPI + MCP mount) on 127.0.0.1:8000.
REM Skips if something is already listening on 8000 (e.g. a manual instance).
netstat -ano | findstr ":8000 " | findstr LISTENING >nul && exit /b 0
cd /d "C:\Barath_Dashboard\ai-stock-platform\backend"
"venv\Scripts\python.exe" -m uvicorn main:app --host 127.0.0.1 --port 8000 --log-level warning
