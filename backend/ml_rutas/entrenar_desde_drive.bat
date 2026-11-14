@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ========== %date% %time% ==========
echo CFE Valles — entrenar desde Drive (SIN copiar a historial)
echo.

set DRIVE=G:\Mi unidad\CFE_Valles_Detallados
if not exist "%DRIVE%" (
  echo ERROR: No existe "%DRIVE%"
  echo 1^) Abre Google Drive para escritorio
  echo 2^) Espera a que sincronice CFE_Valles_Detallados
  exit /b 1
)

echo --- 1/5 Ingest (lee Drive directo^) ---
python ingest_detallado.py
if errorlevel 1 exit /b 1

echo --- 2/5 Anomalias reincidentes ---
python anomalias_reincidentes.py
if errorlevel 1 exit /b 1

echo --- 3/5 Train modelo tiempos ---
python train_time_model.py
if errorlevel 1 exit /b 1

echo --- 4/5 Productividad por ruta + real vs optimizado (dashboard^) ---
python generar_productividad.py --optimizar
if errorlevel 1 exit /b 1

echo --- 5/5 Sugerencias de reasignacion entre rutas ---
python reasignacion.py
if errorlevel 1 exit /b 1

echo.
echo OK. Solo se actualizaron store\ y models\ (proyecto liviano^).
echo Los Excel siguen solo en Drive.
