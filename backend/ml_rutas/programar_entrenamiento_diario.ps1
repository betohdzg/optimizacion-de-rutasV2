# Crea (o reemplaza) la tarea diaria que revisa Drive y reentrena el optimizador.
param([string]$Hora = "14:30")

$bat = Join-Path $PSScriptRoot 'auto_entrenar.bat'
$accion = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument "/c `"$bat`"" -WorkingDirectory $PSScriptRoot
$disparo = New-ScheduledTaskTrigger -Daily -At $Hora
$ajustes = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
           -ExecutionTimeLimit (New-TimeSpan -Hours 4)

Register-ScheduledTask -TaskName 'CFE Optimizador - Entrenamiento diario' `
    -Action $accion -Trigger $disparo -Settings $ajustes `
    -Description 'Revisa Detallados nuevos en Google Drive y reentrena el optimizador de rutas' -Force | Out-Null

Write-Host "Tarea creada: todos los dias a las $Hora (si la PC estaba apagada, corre al encenderse)."
