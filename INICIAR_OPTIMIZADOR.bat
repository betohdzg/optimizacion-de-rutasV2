@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Primero ejecute INSTALAR.bat
  pause & exit /b 1
)
echo === Optimizador de rutas CFE ===

rem 1) Codigo nuevo desde GitHub (si esta carpeta es un clon del repositorio)
where git >nul 2>&1 && if exist ".git" (
  echo Buscando actualizaciones del programa...
  git pull --ff-only || echo No se pudo actualizar el codigo; se usa la version actual.
)

rem 2) Datos entrenados desde la carpeta compartida
".venv\Scripts\python.exe" actualizar_datos.py

rem 3) Abrir la aplicacion
echo.
echo Se abrira el navegador en http://localhost:8000
echo NO cierre esta ventana mientras use la aplicacion.
start "" cmd /c "timeout /t 6 >nul & start http://localhost:8000"
cd backend
"..\.venv\Scripts\python.exe" -m uvicorn main:app --host 127.0.0.1 --port 8000
pause
