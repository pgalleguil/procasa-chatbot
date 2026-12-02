@echo off
setlocal
cd /d "%~dp0..\.."
set "PYTHONUTF8=1"
if defined YAPO_PYTHON (
  if not exist "%YAPO_PYTHON%" (
    echo La ruta YAPO_PYTHON no existe.
    pause
    exit /b 1
  )
  set "PY=%YAPO_PYTHON%"
  goto :launch
)
if exist ".venv\Scripts\python.exe" (
  set "PY=%CD%\.venv\Scripts\python.exe"
  goto :launch
)
if exist "venv\Scripts\python.exe" (
  set "PY=%CD%\venv\Scripts\python.exe"
  goto :launch
)
where python >nul 2>nul
if errorlevel 1 (
  echo Python no encontrado. Configura YAPO_PYTHON con el entorno del scraper.
  pause
  exit /b 1
)
set "PY=python"
:launch
"%PY%" -m scrapers.scraper_yapo.web_local
if errorlevel 1 (
  echo No se pudo iniciar. Revisa el entorno Python y el puerto 8766.
  pause
)
endlocal
