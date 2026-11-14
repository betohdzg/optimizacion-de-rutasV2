@echo off
chcp 65001 >nul
powershell -NoProfile -Command "Unregister-ScheduledTask -TaskName 'CFE Optimizador - Entrenamiento diario' -Confirm:$false; Write-Host 'Tarea eliminada.'"
pause
