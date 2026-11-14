@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === Instalando el Optimizador de rutas (solo la primera vez) ===
set PY=
where py >nul 2>&1 && set PY=py -3
if not defined PY where python >nul 2>&1 && set PY=python
if not defined PY (
  echo.
  echo No se encontro Python. Instale Python desde https://www.python.org/downloads/
  echo marcando "Add python.exe to PATH". Si el equipo no lo permite, pida apoyo a TI.
  pause & exit /b 1
)
%PY% --version
if not exist ".venv\Scripts\python.exe" %PY% -m venv .venv || (echo No se pudo crear el entorno. & pause & exit /b 1)
".venv\Scripts\python.exe" -m pip install --upgrade pip
set REQ=requirements_fijo.txt
if not exist "%REQ%" set REQ=backend\requirements.txt
".venv\Scripts\python.exe" -m pip install -r %REQ% || (echo Fallo la instalacion. Revise internet o el proxy de CFE. & pause & exit /b 1)
echo.
echo Listo. Para usarlo, abra INICIAR_OPTIMIZADOR.bat
pause
