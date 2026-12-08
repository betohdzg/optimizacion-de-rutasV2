@echo off
rem Entrena a mano con los Detallados de Drive (G:\Mi unidad\CFE_Valles_Detallados\Comercial).
rem Corre todos los pasos aunque no haya archivos nuevos, pero SOLO abre los Detallados nuevos o cambiados:
rem los demas salen del registro de procesados (%LOCALAPPDATA%\CFE_Valles\registro_detallados).
rem Para releer TODO desde cero:  set CFE_SIN_CACHE=1  y luego este .bat
call "%~dp0auto_entrenar.bat" --forzar
pause
