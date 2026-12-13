@echo off
setlocal
cd /d "%~dp0.."
for %%F in (worker-token remote-config.json oauth.sqlite3 relay-url.txt) do (
  if not exist "data\%%F" (
    echo Missing data\%%F. Restore the existing worker configuration first.
    exit /b 1
  )
)
".venv\Scripts\python.exe" scripts\start_windows_worker.py
exit /b %errorlevel%
