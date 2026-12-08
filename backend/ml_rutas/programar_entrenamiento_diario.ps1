# Crea (o reemplaza) la tarea diaria que revisa Drive y reentrena el optimizador.
param([string]$Hora = "14:30")

$bat = Join-Path $PSScriptRoot 'auto_entrenar.bat'
$accion = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument "/c `"$bat`"" -WorkingDirectory $PSScriptRoot
$disparo = New-ScheduledTaskTrigger -Daily -At $Hora
$ajustes = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
           -ExecutionTimeLimit (New-TimeSpan -Hours 8) -Priority 4
# -Priority 4 = prioridad normal. Por defecto Windows corre las tareas programadas en prioridad baja (7)
# y el entrenamiento completo tardaba ~10 veces más.

Register-ScheduledTask -TaskName 'CFE Optimizador - Entrenamiento diario' `
    -Action $accion -Trigger $disparo -Settings $ajustes `
    -Description 'Revisa Detallados nuevos en Google Drive y reentrena el optimizador de rutas' -Force | Out-Null

Write-Host "Tarea creada: todos los dias a las $Hora (si la PC estaba apagada, corre al encenderse)."

# La tarea vieja "CFE Detallados noche" copiaba todo Drive a historial\ y reentrenaba otra vez cada noche
# (duplicaba el trabajo y el espacio). Si existe, se desactiva (no se borra).
$vieja = Get-ScheduledTask -TaskName 'CFE Detallados noche' -ErrorAction SilentlyContinue
if ($vieja) {
    Disable-ScheduledTask -TaskName 'CFE Detallados noche' | Out-Null
    Write-Host "Tarea vieja 'CFE Detallados noche' desactivada."
}
