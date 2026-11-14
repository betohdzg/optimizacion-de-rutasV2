@echo off
rem Lo ejecuta el Programador de tareas una vez al día. También se puede abrir con doble clic.
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1

rem Usa el Python del entorno del proyecto si existe; si no, el del sistema.
set PY=python
if exist "%~dp0..\..\.venv\Scripts\python.exe" set PY="%~dp0..\..\.venv\Scripts\python.exe"
if exist "%~dp0..\.venv\Scripts\python.exe" set PY="%~dp0..\.venv\Scripts\python.exe"

%PY% auto_entrenar.py %*
