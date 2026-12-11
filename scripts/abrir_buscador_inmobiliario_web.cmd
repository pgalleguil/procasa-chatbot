@echo off
setlocal
set "REPO=%~dp0.."
set "HF_HOME=C:\Users\pgall\Desktop\Python\procasa-search-local-results-20261126\benchmark-20261126-run03\hf-cache"
set "HF_HUB_OFFLINE=1"
set "TRANSFORMERS_OFFLINE=1"
set "HF_HUB_DISABLE_TELEMETRY=1"
set "TOKENIZERS_PARALLELISM=false"
set "PYTHON=C:\Users\pgall\Desktop\Python\.venvs\procasa-search-validation-20261126\Scripts\python.exe"
set "CATALOG=C:\Users\pgall\Desktop\Python\procasa-search-local-results-20261126\catalog_operativo.db"
if not exist "%CATALOG%" (
  echo ERROR: No existe el catalogo operativo SQLite: "%CATALOG%"
  echo Sincroniza Prop360 con una credencial de solo lectura o restaura el respaldo validado.
  pause
  exit /b 2
)
set "CACHE=C:\Users\pgall\Desktop\Python\procasa-search-local-results-20261126\benchmark-20261126-variants\bge_m3_reranker\cache\bge_m3_reranker-cuda.sqlite"
set "HISTORY=C:\Users\pgall\Desktop\Python\procasa-search-local-results-20261126\search_history.sqlite"
set "VERIFICATION=C:\Users\pgall\Desktop\Python\procasa-search-local-results-20261126\announcement_verifications.sqlite"
set "DEMAND=C:\Users\pgall\Desktop\Python\procasa-search-local-results-20261126\demand.sqlite"
set "DEMAND_CONFIG=C:\Users\pgall\Desktop\Python\procasa-search-local-results-20261126\demand_config.json"
set "YAPO_CERTIFICATION=C:\Users\pgall\Desktop\Python\procasa-search-local-results-20261126\yapo_scraper_certification.json"
pushd "%REPO%"
start /min "PROCASA · Buscador inmobiliario local" "%PYTHON%" "%REPO%\scripts\run_local_property_search_web.py" --catalog "%CATALOG%" --cache "%CACHE%" --history "%HISTORY%" --verification "%VERIFICATION%" --demand "%DEMAND%" --demand-config "%DEMAND_CONFIG%" --yapo-certification "%YAPO_CERTIFICATION%" --device cuda --host 127.0.0.1 --port 8765
popd
endlocal
