# Owner-hunt Yapo scraper

Este proyecto reconstruye el flujo owner-hunt de Yapo.cl dentro de la carpeta raíz `scraper/`.

## Búsqueda operativa exhaustiva

Ejecutar desde la raíz del repositorio:

```powershell
python -m scrapers.scraper_yapo.run_operational_search --comuna Maipu --operacion venta --tipo casa --moneda UF --precio-min 3000 --precio-max 6000 --dry-run
```

Sin `--dry-run`, el modo operativo guarda las fichas válidas en MongoDB. Si el lote queda incompleto, solo persiste fichas individuales verificadas, con filtros confirmados, identificación, datos esenciales, evidencia de disponibilidad y calidad mínima; quedan bajo retención de revisión. El lote sigue incompleto y devuelve código 2. No se distribuyen ni asignan automáticamente. El modo dry-run nunca escribe.

Destino requerido: `URLS.propiedades_captacion`, `MONGO_URI` y transporte autorizado configurado. Los registros anteriores y decisiones manuales deben conservarse.

### Archivos locales

El modo operativo utiliza por defecto `%LOCALAPPDATA%/PROCASA/Yapo/html_dumps` y `%LOCALAPPDATA%/PROCASA/Yapo/reports` en Windows (en otros sistemas, el directorio de datos local del usuario). Los HTML, CSV, JSON individuales y checkpoints nunca deben añadirse a GitHub. No usar git add -f para datos de ejecución. Las rutas históricas personalizadas siguen disponibles mediante `YAPO_HTML_DUMPS_DIR` y `--output-dir`.

### Recuperación y auditoría

Tras restablecer el acceso autorizado, repetir los mismos filtros con `--batch-id ID_ANTERIOR --resume` y el mismo directorio de informes. Solo se reutilizan fichas recientes (24 h), válidas, presentes en el checkpoint y con filtros revalidados. Se vuelven a verificar las páginas de búsqueda; las fechas de disponibilidad reutilizadas no se convierten en observaciones nuevas. Los lotes históricos sin manifiesto no son reanudables automáticamente.

Para reextraer los HTML sin consultas a Yapo ni escrituras en Mongo:

```powershell
python -m scrapers.scraper_yapo.reprocess_local "RUTA_AL_CHECKPOINT.jsonl" --output-dir "RUTA_LOCAL_DE_AUDITORIA"
```

También admite el JSON de registros original. Comparar clases anteriores y nuevas, procedencia de fechas, evidencia y filas que no pudieron reextraerse. Una etiqueta comercial de múltiples inmuebles no es prueba independiente de profesión. Las fechas de actualización/extracción no se sustituyen por fechas de publicación.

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


## Panel web local (Windows)

- Hacer doble clic en `scrapers/scraper_yapo/Abrir_Scraper_Yapo.cmd`.
- El lanzador utiliza el entorno definido en `YAPO_PYTHON`, luego .venv/venv del repositorio, luego Python del PATH. Debe ser el entorno ya instalado para el scraper.
- Para crear un acceso directo en el escritorio: `powershell -NoProfile -File scrapers/scraper_yapo/Instalar_Acceso_Directo.ps1`.
- Se abre `http://127.0.0.1:8766/`. No se expone en red ni requiere instalar FastAPI, Node, Tkinter o desplegar en Render.
- Dejar el servidor local abierto mientras se ejecuta. Una sola búsqueda por servidor. No ejecutar simultáneamente el CLI/Tkinter de otro proceso.
- Validación sin escritura seleccionada por defecto. Desmarcar únicamente después de validar la integración, confirmar acceso autorizado y comprender que las fichas se guardan bajo retención de revisión.
- Comunas separadas por comas; rangos opcionales de dormitorios, baños, estacionamientos, superficie construida y total; términos de inclusión (todos) y exclusión (cualquiera). No se infiere superficie construida desde superficie útil. Datos faltantes quedan pendientes.
- Dormitorios utiliza URL nativa solo en los rangos compatibles; los demás filtros avanzados se verifican en detalle, sin fabricar parámetros de Yapo.
- El progreso utiliza eventos reales de páginas, fichas, perfiles, clasificación y persistencia. El ETA se calcula durante extracción cuando existe muestra de ritmo; no se inventa un total global para fases de duración variable.
- Detener solicita parada cooperativa en el próximo evento seguro; se conservan checkpoints, aunque una detención manual puede ocurrir antes de la persistencia. No se reintenta automáticamente un bloqueo del portal.
- El historial permite reanudar lotes con manifiesto compatible. Los HTML y reportes individuales permanecen locales; el HTML de `web_ui` es código fuente de la aplicación, no HTML descargado de Yapo.
- Validar con `python -m pytest scrapers/scraper_yapo/tests/test_web_local.py` y la suite completa. Comprobar en Windows con el entorno real, sin lanzar nuevas consultas si el acceso sigue bloqueado.
## Política operativa v11: prioridad de captación

Para búsquedas mediante `run_operational_search`, el orden es:
1. Identidad confirmada del publicador (catálogo o nombre comercial inmobiliario). Resultado CORREDOR_SEGURO, ruta canje potencial; sin llamada IA.
2. Otros anuncios inmobiliarios atribuibles al mismo publicador, con IDs distintos. Excluir republicaciones identificables; si faltan metadatos para confirmar inmuebles distintos, marcarlo explícitamente. Resultado comercial CORREDOR_SEGURO, no prueba jurídica de ocupación.
3. Título y descripción. Solo los restantes que cumplen los filtros reciben adjudicación semántica si está activada. Si no hay IA, falla, no hay evidencia o se agota el presupuesto, quedan INCIERTO, pendientes de IA o revisión según estado.

Activar explícitamente mediante `--use-ai` con la API configurada y límites por sesión entre 1–187 llamadas y USD 0,01–3,74. Cada intento reserva hasta USD 0,02 antes de enviar la solicitud. El reporte muestra tokens y una estimación de costo basada en las tarifas máximas sin caché; no equivale a una factura del proveedor. Solo se transmite texto de título y descripción saneado; el caché queda en datos locales de PROCASA/Yapo. La interfaz web permite activar esta opción con límites explícitos y muestra consumo durante la clasificación.

Vivaqui Propiedades se añadió al catálogo con sitio oficial. El modelo de clasificación es `deepseek-flash`; el alias legado `deepseek-v4-flash` sigue siendo aceptado por el proveedor. El catálogo no es exhaustivo: actualizar las fuentes públicas, en particular el registro UAF al 30/06/2026, sin almacenar RUT ni agregar nombres comerciales sin evidencia. No sustituir decisiones humanas ya registradas.

La interfaz web local de PR #359 y el clasificador por etapas de PR #360 están integrados. La activación de IA es opcional, con límites visibles y sin exponer credenciales. Validar sobre HTML local y revisar las etiquetas con evaluación humana independiente antes de interpretar precisión o abrir una ejecución masiva.
