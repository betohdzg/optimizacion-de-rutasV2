@echo off
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
set LOG=%~dp0sync_log.txt
set DRIVE_ROOT=G:\Mi unidad\CFE_Valles_Detallados

echo ========== %date% %time% ========== >> "%LOG%"
echo DRIVE=%DRIVE_ROOT% >> "%LOG%"

if not exist "historial" mkdir historial

xcopy "%DRIVE_ROOT%\urbanas\*.xlsx"   "historial\" /D /Y >> "%LOG%" 2>&1
xcopy "%DRIVE_ROOT%\rurales\*.xlsx"   "historial\" /D /Y >> "%LOG%" 2>&1
xcopy "%DRIVE_ROOT%\mensuales\*.xlsx" "historial\" /D /Y >> "%LOG%" 2>&1
xcopy "%DRIVE_ROOT%\urbanas\*.xls"    "historial\" /D /Y >> "%LOG%" 2>&1
xcopy "%DRIVE_ROOT%\rurales\*.xls"    "historial\" /D /Y >> "%LOG%" 2>&1
xcopy "%DRIVE_ROOT%\mensuales\*.xls"  "historial\" /D /Y >> "%LOG%" 2>&1

echo --- Ingest --- >> "%LOG%"
python ingest_detallado.py >> "%LOG%" 2>&1

echo --- Train --- >> "%LOG%"
python train_time_model.py >> "%LOG%" 2>&1

echo --- Anomalias --- >> "%LOG%"
python anomalias_reincidentes.py >> "%LOG%" 2>&1

echo OK %date% %time% >> "%LOG%"
echo. >> "%LOG%"