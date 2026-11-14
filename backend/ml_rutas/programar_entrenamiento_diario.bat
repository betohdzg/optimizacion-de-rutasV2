@echo off
rem Crea la tarea "CFE Optimizador - Entrenamiento diario" en el Programador de tareas de Windows.
rem Uso:  programar_entrenamiento_diario.bat          (todos los dias a las 14:30)
rem       programar_entrenamiento_diario.bat 08:15    (otra hora)
chcp 65001 >nul
set HORA=%1
if "%HORA%"=="" set HORA=14:30

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0programar_entrenamiento_diario.ps1" -Hora %HORA%

if errorlevel 1 (
  echo.
  echo No se pudo crear la tarea. Prueba con clic derecho ^> "Ejecutar como administrador" o pide apoyo a TI.
) else (
  echo.
  echo Listo. La puedes ver en: Inicio ^> Programador de tareas ^> Biblioteca del Programador de tareas.
  echo El resultado de cada revision queda en ultimo_entrenamiento.txt y auto_entrenar_log.txt
)
pause
