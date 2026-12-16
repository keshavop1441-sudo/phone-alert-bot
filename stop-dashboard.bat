@echo off
setlocal
set "PORT=8787"
if defined DASHBOARD_PORT set "PORT=%DASHBOARD_PORT%"
set "HEALTH=http://127.0.0.1:%PORT%/api/health"

powershell -NoProfile -ExecutionPolicy Bypass -Command "try { $r = Invoke-RestMethod -Uri '%HEALTH%' -TimeoutSec 2; if ($r.app -eq 'news-alert-dashboard' -and $r.pid) { Stop-Process -Id ([int]$r.pid) -Force; Write-Output ('Stopped News Alert Dashboard (PID ' + $r.pid + ')') } else { Write-Output 'Dashboard is not running.' } } catch { Write-Output 'Dashboard is not running.' }"
endlocal
exit /b 0
