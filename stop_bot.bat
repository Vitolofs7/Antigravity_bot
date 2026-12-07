@echo off
chcp 65001 >nul
cd /d "%~dp0"

powershell -NoProfile -Command ^
  "$botDir = (Resolve-Path '.').Path; " ^
  "$pidFile = Join-Path $botDir 'data\bot.pid'; " ^
  "if (Test-Path $pidFile) { " ^
  "  $targetPid = [int](Get-Content $pidFile -ErrorAction SilentlyContinue); " ^
  "  $proc = Get-Process -Id $targetPid -ErrorAction SilentlyContinue; " ^
  "  if ($proc -and $proc.ProcessName -like 'python*') { " ^
  "    Stop-Process -Id $targetPid -Force; " ^
  "    Write-Host ('Bot detenido (PID ' + $targetPid + ')'); " ^
  "  } " ^
  "  Remove-Item $pidFile -Force -ErrorAction SilentlyContinue; " ^
  "} else { " ^
  "  Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -like ($botDir + '*') -and $_.CommandLine -like '*src.main*' } | ForEach-Object { " ^
  "    Stop-Process -Id $_.ProcessId -Force; " ^
  "    Write-Host ('Proceso detenido PID ' + $_.ProcessId); " ^
  "  }; " ^
  "}"
pause
