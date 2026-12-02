# Owner-hunt Yapo scraper

Este proyecto reconstruye el flujo owner-hunt de Yapo.cl dentro de la carpeta raíz `scraper/`.

## Búsqueda operativa exhaustiva

El punto de entrada para una búsqueda filtrada completa es `run_operational_search.py` (no el piloto de 300 avisos). Ejecutar desde la raíz del repositorio:

```powershell
python -m scrapers.scraper_yapo.run_operational_search --comuna Maipu --operacion venta --tipo casa --moneda UF --precio-min 3000 --precio-max 6000 --dry-run
```

Para una búsqueda en pesos, utilizar `--moneda CLP --precio-min 120000000 --precio-max 240000000`. El modo operativo no admite límites de páginas ni avisos; procesa también los registros ya presentes en Mongo. Requiere las variables `MONGO_URI`, `MONGO_DB=URLS`, `CAPTACION_COLLECTION_NAME=propiedades_captacion` y el transporte autorizado configurado. No incluir credenciales ni resultados individuales en GitHub.

Primero validar la suite y el dry-run. Al retirar `--dry-run`, se escriben las fichas válidas en la colección existente usando upsert, con retención de revisión para evitar distribución automática. Las gestiones y clasificaciones manuales permanecen protegidas. La clasificación final conserva los tres filtros acordados: otros anuncios del publicador, identidad comercial, título/descripción. No se ejecuta revelado de teléfonos.

La fecha de publicación exacta se almacena con origen, texto original, estado y evidencia. No se sustituye por la fecha de scraping ni se inventa cuando no está disponible. Los resultados inválidos y retirados se conservan en el checkpoint local, sin sobrescribir fichas útiles. Los perfiles tienen presupuesto acotado; ante bloqueos o paginación no verificable, se informa ejecución incompleta.

Consultar el resumen `yapo_operational_<batch>_summary.json` y el checkpoint JSONL local. El código de salida 0 exige cobertura exhaustiva y persistencia conciliada; 2 indica ejecución incompleta. El comando no distribuye, asigna ni envía mensajes. Las escrituras se realizan después de la correlación de perfiles del lote; si la ejecución se interrumpe antes de esa fase quedan los checkpoints locales y debe repetirse de forma idempotente.

## Flujo activo

- `run_owner_hunt.py`: CLI principal.
- `verify_clean_owner_hunt.py`: verificación automática de limpieza.
- `discovery.py`: discovery y paginación.
- `downloader.py`: descarga y validación HTML.
- `extractor.py`: extracción de campos del aviso.
- `classifier_rules.py`: carga centralizada de reglas activas.
- `deepseek_classifier.py`: análisis de casos no obvios.
- `mongo_store.py`: upsert con `$set`.
- `export_reports.py`: export CSV y summary.

## JSON activos

- `data/known_broker_brands.json`
- `data/hard_broker_terms.json`
- `data/company_shape_terms.json`
- `data/listing_removed_patterns.json`
- `data/search_terms.json`
- `data/owner_keywords.json`

## JSON archivados

Los JSON obsoletos quedaron fuera de la raíz `data/` en:

- `data/_deprecated_unused/known_companies.json`
- `data/_deprecated_unused/broker_keywords.json`
- `data/_deprecated_unused/negative_owner_keywords.json`

## Carpetas

- HTML: `html_dumps/`
- Cache LLM: `html_dumps/llm_cache/`
- Reportes: `reports/`
- Reglas: `data/`

## Guardado HTML

Cada aviso procesado guarda su HTML en una ruta local por batch, por ejemplo:

`html_dumps/owner_hunt_20260708_001/{fid}.html`

Mongo guarda solo `html_path`, no el HTML completo.

Los CSV también incluyen la columna `html_path`.

## Descripción para DeepSeek

La descripción completa se conserva en el extractor con metadatos de origen y truncación lógica.
DeepSeek recibe un resumen inteligente con inicio, final y fragmentos relevantes, nunca el HTML completo.

Variables configurables:

```env
DEEPSEEK_DESCRIPTION_MAX_CHARS=6000
DEEPSEEK_DESCRIPTION_HEAD_CHARS=2500
DEEPSEEK_DESCRIPTION_TAIL_CHARS=2500
DEEPSEEK_DESCRIPTION_SNIPPET_RADIUS=350
```

## Configuración DeepSeek

En `.env`:

```env
DEEPSEEK_API_KEY=...
DEEPSEEK_BASE_URL=https://api.deepseek.com
DEEPSEEK_MODEL=deepseek-v4-flash
DEEPSEEK_ENABLED=true
DEEPSEEK_TIMEOUT_SECONDS=12
DEEPSEEK_MAX_TOKENS=500
DEEPSEEK_THINKING=false
DEEPSEEK_MAX_CALLS_PER_SESSION=0
```

Si `DEEPSEEK_MODEL` contiene `pro`, la ejecución se detiene.

## Comandos

```bash
python run_owner_hunt.py discover --start-url "https://www.yapo.cl/..." --max-pages 10 --max-urls 500
python run_owner_hunt.py discover --start-url "https://www.yapo.cl/..." --until-end --max-urls 2000
python run_owner_hunt.py process --limit 100 --write-db
python run_owner_hunt.py process --limit 100 --offset 100 --write-db
python run_owner_hunt.py run-full --start-url "https://www.yapo.cl/..." --max-pages 10 --max-urls 500 --write-db
python run_owner_hunt.py run-full --start-url "https://www.yapo.cl/..." --until-end --max-urls 2000 --write-db
python run_owner_hunt.py export --batch-id owner_hunt_20260708_001
python verify_clean_owner_hunt.py
```
