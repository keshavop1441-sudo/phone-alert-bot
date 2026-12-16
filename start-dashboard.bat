@echo off
setlocal
cd /d "%~dp0"

set "PORT=8787"
if defined DASHBOARD_PORT set "PORT=%DASHBOARD_PORT%"
set "URL=http://127.0.0.1:%PORT%/"
set "HEALTH=http://127.0.0.1:%PORT%/api/health"
set "OPEN_TAB=1"
set "IS_STARTUP=0"

for %%A in (%*) do (
  if /i "%%~A"=="--no-open" set "OPEN_TAB=0"
  if /i "%%~A"=="--startup" set "IS_STARTUP=1"
)

if "%IS_STARTUP%"=="1" (
  timeout /t 4 /nobreak >nul
)

set "PYTHONW=%~dp0.venv\Scripts\pythonw.exe"
if not exist "%PYTHONW%" set "PYTHONW=%~dp0.venv\Scripts\python.exe"
if not exist "%PYTHONW%" (
  echo Python virtual environment not found at .venv\Scripts\pythonw.exe
  if "%IS_STARTUP%"=="0" pause
  exit /b 1
)

powershell -NoProfile -ExecutionPolicy Bypass -Command "try { $r = Invoke-RestMethod -Uri '%HEALTH%' -TimeoutSec 2; if ($r.app -eq 'news-alert-dashboard') { exit 0 } else { exit 1 } } catch { exit 1 }" >nul 2>&1
if errorlevel 1 (
  start "" "%PYTHONW%" "%~dp0dashboard.py" --port %PORT%
  set "READY=0"
  for /l %%I in (1,1,16) do (
    powershell -NoProfile -ExecutionPolicy Bypass -Command "try { $r = Invoke-RestMethod -Uri '%HEALTH%' -TimeoutSec 1; if ($r.app -eq 'news-alert-dashboard') { exit 0 } else { exit 1 } } catch { exit 1 }" >nul 2>&1
    if not errorlevel 1 (
      set "READY=1"
      goto :server_ready
    )
    powershell -NoProfile -Command "Start-Sleep -Milliseconds 500" >nul 2>&1
  )
)

:server_ready
if "%OPEN_TAB%"=="1" (
  if exist "%ProgramFiles%\Google\Chrome\Application\chrome.exe" (
    start "" "%ProgramFiles%\Google\Chrome\Application\chrome.exe" "%URL%"
  ) else if exist "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe" (
    start "" "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe" "%URL%"
  ) else if exist "%LocalAppData%\Google\Chrome\Application\chrome.exe" (
    start "" "%LocalAppData%\Google\Chrome\Application\chrome.exe" "%URL%"
  ) else (
    start "" "%URL%"
  )
)

endlocal
exit /b 0
