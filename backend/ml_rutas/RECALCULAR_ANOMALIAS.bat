@echo off
rem Recalcula las anomalias reincidentes (regla de ciclos consecutivos) con todos los Detallados de Drive.
rem Copia el resultado tambien a Argos y lo publica a la otra PC si esta configurado.
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
set PY=python
if exist "%~dp0..\..\.venv\Scripts\python.exe" set PY="%~dp0..\..\.venv\Scripts\python.exe"
if exist "%~dp0..\.venv\Scripts\python.exe" set PY="%~dp0..\.venv\Scripts\python.exe"

echo Recalculando anomalias reincidentes (tarda unos minutos)...
%PY% anomalias_reincidentes.py
if errorlevel 1 (echo ERROR al recalcular. & pause & exit /b 1)

set ARGOS=%USERPROFILE%\Documents\Argos\backend\ml_rutas\store
if exist "%ARGOS%" (
  copy /y "store\anomalias_reincidentes.json" "%ARGOS%\" >nul
  copy /y "store\anomalias.json" "%ARGOS%\" >nul
  copy /y "store\anomalias_reincidentes_reporte.txt" "%ARGOS%\" >nul
  echo Copiado tambien a Argos.
)
%PY% publicar.py >nul 2>&1

echo.
echo Listo. Reporte: store\anomalias_reincidentes_reporte.txt
echo Reinicia el servidor (o recarga /ml/reload) para ver los cambios en el mapa.
pause
