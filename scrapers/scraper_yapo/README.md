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


## Política operativa v11: prioridad de captación

Para búsquedas mediante `run_operational_search`, el orden es:
1. Identidad confirmada del publicador (catálogo o nombre comercial inmobiliario). Resultado CORREDOR_SEGURO, ruta canje potencial; sin llamada IA.
2. Otros anuncios inmobiliarios atribuibles al mismo publicador, con IDs distintos. Excluir republicaciones identificables; si faltan metadatos para confirmar inmuebles distintos, marcarlo explícitamente. Resultado comercial CORREDOR_SEGURO, no prueba jurídica de ocupación.
3. Título y descripción. Solo los restantes que cumplen los filtros reciben adjudicación semántica si está activada. Si no hay IA, falla, no hay evidencia o se agota el presupuesto, quedan INCIERTO, pendientes de IA o revisión según estado.

Activar explícitamente mediante `--use-ai` con `DEEPSEEK_API_KEY`, `DEEPSEEK_MAX_CALLS_PER_SESSION` y `DEEPSEEK_MAX_BUDGET_USD_PER_SESSION` positivos. El límite monetario usa una reserva estimada conservadora de USD 0,02 por llamada, no una garantía de facturación. Solo se transmite texto del título y descripción con sanitización del adjudicador existente. El caché queda en datos locales de PROCASA/Yapo. No se realizan llamadas reales al probar con adjudicadores simulados.

Vivaqui Propiedades se añadió al catálogo con sitio oficial. El catálogo no es exhaustivo: actualizar las fuentes públicas, en particular el registro UAF al 30/06/2026, sin almacenar RUT ni agregar nombres comerciales sin evidencia. No sustituir decisiones humanas ya registradas.

Antes de integrar con PR #359: reconciliar cambios de `pilot.py` y `run_operational_search.py`, exponer activación de IA y sus límites en la interfaz sin mostrar credenciales, y ejecutar la suite completa, incluyendo `test_operational_classifier.py`. No ejecutar consultas nuevas hasta que el acceso autorizado esté restablecido. Validar contra HTML guardado y etiquetas humanas independientes.
