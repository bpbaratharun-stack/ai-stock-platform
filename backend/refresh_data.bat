@echo off
REM ============================================================================
REM  Refresh all NSE data for the dashboard, then hot-reload the running server.
REM  Double-click to run. Uses the venv Python (system python has no pandas).
REM ============================================================================
cd /d "C:\Barath_Dashboard\ai-stock-platform\backend"
set PY=venv\Scripts\python.exe

echo.
echo [1/4] Ingesting latest NSE bhavcopy (fetch + consolidate)...
%PY% ingest_bhavcopy.py daily
if errorlevel 1 goto :err

echo.
echo [2/4] Scoring the universe...
%PY% score_universe.py score
if errorlevel 1 goto :err

echo.
echo [3/4] Weekly momentum breakouts (latest complete week)...
%PY% weekly_momentum.py --complete-weeks-only
if errorlevel 1 goto :err

echo.
echo [4/4] VCP / Stage-2 breakouts (latest complete week)...
%PY% weekly_breakout_vcp.py --complete-weeks-only
if errorlevel 1 goto :err

echo.
echo Hot-reloading scores into the running server (if it is up)...
curl -s -X POST http://127.0.0.1:8000/admin/reload >nul 2>&1

echo.
echo ============================================================
echo  DONE. Data refreshed. (Weekly/VCP CSVs are read live; the
echo  admin/reload above refreshed scores in the running server.)
echo ============================================================
goto :end

:err
echo.
echo *** A step FAILED (see the messages above). Data may be partially updated. ***

:end
echo.
pause
