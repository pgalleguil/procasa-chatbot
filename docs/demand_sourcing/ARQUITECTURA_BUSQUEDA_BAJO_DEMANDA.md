# Motor PROCASA de búsqueda y captación bajo demanda

Estado: integración local validada por API para cartera PROCASA; MongoDB no se modifica. El backend usa FastAPI loopback y la interfaz existente en HTML/CSS/JavaScript. La búsqueda externa se limita a Yapo y permanece bloqueada mientras no haya certificación local del scraper.

## Componentes y propiedad de los datos

| Componente | Contenido | Uso |
| --- | --- | --- |
| MongoDB Atlas | Cartera, clientes, leads, contactos, asignaciones, clasificaciones y actividad comercial | No se escribe; al iniciar (por defecto `procasa_sync_on_start=true`) se lee solo `URLS.universo_cartera_prop360` mediante `MONGODB_READONLY_URI` y se exige un rol personalizado con `find` únicamente en esa colección |
| `property_catalog_archive_v2.sqlite` | Snapshots, versiones, enlaces, verificaciones históricas y referencias comerciales | Archivo separado; no se incorpora a la búsqueda predeterminada |
| `catalog_operativo.db` | Cartera Prop360 normalizada, cambios, estado interno por operación, estado de publicación externa, precios, fotos/URLs disponibles y procedencia | Fuente operativa; disponibilidad interna y estado de página pública son campos distintos |
| `catalog_desktop.json` | Snapshot local histórico/compatibilidad | Solo referencia de migración; el servidor y el acceso directo fallan claramente si SQLite falta o no es íntegro, sin fallback automático |
| `bge_m3_reranker-cuda.sqlite` | Caché persistente de embeddings BGE-M3 | Reutiliza embeddings por hash del texto; no vuelve a calcular textos sin cambios |
| `demand.sqlite` | Solicitudes, perfiles revisados, segmentos/cobertura, cola, eventos, anuncios Yapo, precios, matches y oportunidades | Escrituras locales idempotentes; los anuncios Yapo nacen pendientes y no aparecen en búsqueda hasta verificar identidad, publicación y precio |
| `announcement_verifications.sqlite` | Resultado/fecha de verificación pública y caché de robots.txt | Verificación progresiva y con TTL, sin interpretación de HTTP 200 como vigencia |
| `search_history.sqlite` | Historial de búsquedas y resultados exportables | Persistencia local para la UI y exportación CSV |

La instancia operativa de catálogo externo se representa como overlay SQLite de `demand.sqlite`: solo las filas `APPROVED` con estado `CURRENT` o `LINK_MODIFIED`, identidad verificada y precio verificado se agregan al índice. No se copia ni reactiva el scraping histórico. Las publicaciones `REMOVED` y `EXPIRED` se conservan en el ledger local, pero quedan fuera del índice; `BLOCKED`, errores de portal/conexión y pendientes no se tratan como bajas ni como vigentes.

Los perfiles se interpretan localmente con reglas deterministas. La interfaz muestra los criterios inferidos y exige revisión antes de buscar. Una operación ausente bloquea la búsqueda. Filtros obligatorios pasan antes del ranking; preferencias solo suman al orden. CLP y UF se comparan en su propia moneda. La comparación entre monedas usa el valor diario publicado por SII, con fecha y URL de origen, obtenido al iniciar el servidor y guardado localmente junto al historial. Reutiliza la validación de fecha del servicio UF existente; si SII falla, solo admite una cotización SII almacenada para la misma fecha chilena.

Para PROCASA, `estado_prop360`, los dos indicadores `disponible_prop360`, la operación activa y la fecha de actualización componen la disponibilidad interna. `publicaciones.procasa.publicaciones.*.publicada` y la comprobación HTTP pública se conservan como estado de publicación separado. Un bloqueo o baja de la página pública no revoca por sí solo una disponibilidad interna vigente. La fecha se muestra en cada ficha; el límite de antigüedad predeterminado es 180 días y se ajusta con `procasa_source_max_age_days` en `demand_config.json`. Una fecha antigua o desconocida queda para revisión.

Al completar la sincronización, el motor vuelve a materializar el catálogo desde SQLite y actualiza el índice. BGE-M3 usa la caché incremental por hash del texto inmobiliario: calcula vectores para textos nuevos o modificados y reutiliza los existentes sin cambios. Cambios solo en precio, operación o disponibilidad actualizan filtros y ranking sin recalcular ese embedding. Las operaciones no disponibles y las fichas ausentes de una lectura completa se excluyen del índice, manteniendo su historial local. Una lectura parcial no marca fichas como retiradas. Si falta `MONGODB_READONLY_URI` o falla la lectura, se carga la copia SQLite disponible y la interfaz informa su fecha; no se usa `MONGO_URI`.

La búsqueda lee fotografías disponibles en los campos allowlist de Prop360 mediante `owner_portal.property_media.verified_media_from_property_record`, que valida que el código de la ficha coincida y restringe hosts de imagen. También reutiliza `verified_media_for_property` cuando el registro ya contiene metadatos persistidos con código, URL e imagen verificables. El helper `fetch_verified_property_media` comprueba identidad canónica y respuesta de imagen desde la página pública, pero pertenece a la preparación mensual del portal de propietarios y no se ejecuta desde solicitudes de búsqueda. `parse_public_property_page` devuelve solo `og:image` como imagen principal; aunque `_ListingMetadata` acumula etiquetas `<img src>`, no las entrega como galería. La web pública sí publica galerías en las fichas, así que la integración pendiente es recuperar y mapear esas imágenes por código canónico, reutilizando este helper y sin crear otro scraper. El buscador no consulta `propiedades_captacion`, campañas, correos ni portales de propietarios. La ausencia en los campos allowlist queda como “no encontrado en estos campos”; no prueba que no exista otra copia atribuible.

Las leyendas locales de imágenes se guardan como `image_captions` y se agregan a `property_text`; la caché BGE-M3 por hash recalcula solo las fichas cuyo texto cambie al incorporar una leyenda. Una leyenda automática puede mejorar recuperación y ranking, pero no confirma por sí sola un requisito visual: la vista al mar/playa solo cuenta como evidencia completa si `image_captions_verified=true` o `visual_features_verified=true`. Si el anuncio afirma que existe una vista pero el catálogo no contiene imagen/caption verificable, se conserva como pendiente, no como compatible. En la copia operativa comprobada el 30-11-2026, `photo_rows=0` de 1.798 fichas; por ello no hay base visual disponible para confirmar vistas hasta recuperar fotografías atribuibles desde las fuentes aprobadas.

El orden comercial se basa exclusivamente en metadatos disponibles. El catálogo Prop360 se normaliza con el ID de oficina oficial; si falta, se acepta el nombre solo cuando `estado.oficina` y `resumen.oficina` coinciden exactamente con el registro de IDs. La evidencia queda guardada por ficha. Una oficina ausente o conflictiva se mantiene en `procasa_unknown_office`, separada de `unclassified` para anunciantes externos; no se presenta como Sucre ni como otra oficina.

## Flujo

1. Guardar borrador de demanda e interpretación.
2. El ejecutivo revisa operación, territorio, tipo, presupuesto, mínimos, características obligatorias/preferidas y fuentes.
3. Consultar cartera PROCASA activa y anuncios externos operativos previamente aprobados.
4. Verificar progresivamente candidatos externos seleccionados y descartar sus anuncios eliminados/expirados o precios confirmados sobre presupuesto. Para PROCASA, la búsqueda consulta solo un resultado público guardado y aún vigente en SQLite; no hace una solicitud a la página pública. La recomendación se decide por estado Prop360, fecha de origen y precio interno válidos. Un estado público bloqueado, pendiente, eliminado o expirado se muestra aparte y no invalida una ficha que Prop360 respalde como disponible.
5. Si faltan cinco alternativas compatibles, buscar cobertura Yapo reciente y reutilizarla cuando su alcance completo cubra la nueva solicitud.
6. Si la cobertura falta, guardar trabajo persistente. El adaptador queda cerrado mientras `yapo_enabled=false` o no hay certificación aceptada.
7. Cuando habilitado, invocar el entrypoint Yapo ya existente en modo `--local-only --no-mongo`; normalizar el snapshot, rechazar identidad inconsistente, deduplicar por ID canónico y guardar precio/alias.
8. Dejar cada anuncio pendiente hasta que el verificador local confirme identidad, estado y precio publicado. Admitir en el catálogo todas las clasificaciones de anunciante que superen los controles de calidad; la clasificación ordena y filtra, pero no veta alternativas válidas. Aplicar filtros duros, luego BM25 + BGE-M3 + BGE-reranker-v2-m3 con el mismo proceso/modelos ya cargados.
9. Registrar matches y una oportunidad informativa solo con clasificación particular respaldada por evidencia. No contactar ni crear actividad de CRM.

La cola conserva checkpoints y estados `PENDING`, `RUNNING`, `PAUSED`, `COMPLETED`, `PARTIAL`, `FAILED`, `CANCELLED`. En el estado actual la extracción no se marca como cobertura completa: el snapshot del scraper no demuestra paginación agotada ni filtros/cobertura auditados. Una cobertura parcial o bloqueada no contesta “no hay propiedades”.

El archivo histórico se consulta solo después de confirmar una solicitud, mediante `POST /api/demand/{request_id}/archive-search`. La búsqueda es BM25 local y solo lee particiones `historical` de PROCASA/Yapo con campos públicos permitidos. Exporta esas fichas con marca histórica y referencia comercial sí/no; nunca las promueve ni afirma su vigencia.

## Configuración local

El launcher acepta `demand_config.json` desde el directorio local de resultados. Valores iniciales: mínimo 5 alternativas, `procasa_sync_on_start=true`, expiración de cobertura 24 horas, reverificación 24 horas, antigüedad Prop360 máxima 180 días, máximo 30 anuncios, 2 páginas, 600 segundos y hasta 2 intentos. `yapo_enabled` permanece `false`. Para actualizar Prop360 se necesita `MONGODB_READONLY_URI` con privilegio personalizado `find` solo en `URLS.universo_cartera_prop360`; los pasos exactos están en [MONGODB_READONLY_SETUP.md](MONGODB_READONLY_SETUP.md). Nunca se usa `MONGO_URI` ni se aceptan permisos de escritura.

El servidor escucha en `127.0.0.1:8765`. En la validación cargó 1.798 filas con NVIDIA RTX 3060 Laptop; `model_component_loads=2` e `index_build_count=1` se mantuvieron tras cuatro búsquedas reales. El launcher usa un bloqueo de instancia antes de cargar CUDA y cierra el servidor mediante Ctrl+C o `/api/shutdown`. El acceso directo del escritorio inicia el launcher y abre la página local.

## Datos pendientes para operación comercial

- Certificar el parser Yapo con evidencia de filtros, paginación, identidad/deduplicación, anuncios retirados, errores/bloqueos y una muestra manual etiquetada de dueños/corredores con precisión de particulares >=95%.
- El desarrollo Yapo paralelo sigue sin certificación: PR #95 (rama `codex/yapo-scraper-context-20261102`) y PR #220 (rama `codex/yapo-quality-gates-20261117`) están abiertos como borrador; PR #245 (captación bajo demanda) también está abierto como borrador. El archivo `scraper_yapo/scraping_yapo_proxys_yapo.py` tiene cambios locales paralelos sin commit en este checkout; esta integración no los modifica. `yapo_enabled` continúa `false` hasta validar el contrato y el scraper.
- El entrypoint actual ofrece rutas observadas para cuatro categorías de venta/arriendo en RM; región, comuna, tipo, precio, atributos y anunciante se aplican localmente. No hay garantía de que una ruta devuelva cobertura exhaustiva.
- La cartera se prioriza por grupo PROCASA Sucre y otras oficinas usando metadatos de Prop360. En Yapo, una clasificación dueño/corredor ordena y filtra categorías, pero no veta una propiedad aprobada por calidad; las oportunidades de captación sí requieren evidencia de particular.
- Los 15 vínculos sin propiedad local se registran en `unmatched_commercial_references` con estado `UNMATCHED_LOCAL_PROPERTY`; son referencias pointer-only, no fichas inventadas. De las 2.140 referencias auditadas, 2.125 quedan enlazadas a una ficha y 15 explícitamente pendientes de recuperación por ID/alias. El respaldo actualizado `property_catalog_archive_v2.backup_reconciled_20261127.sqlite` pasó integridad SQLite, verificación de claves foráneas y restauración temporal: 10 tablas/159.197 filas con conteos iguales. El histórico permanece fuera de resultados predeterminados.
- La calidad actual de la cartera tiene precios no validados y publicación/sector faltantes. No debe etiquetarse una ficha operativa como disponibilidad comercial confirmada sin evidencia.

## Comprobaciones reproducibles

Desde la raíz del repositorio, usar el entorno del proyecto:

```powershell
& 'C:\Users\pgall\Desktop\Python\.venvs\procasa-search-validation-20261126\Scripts\python.exe' -m pytest tests\test_demand_sourcing_local.py tests\test_local_property_search.py tests\test_local_property_search_web.py -q
```

Las pruebas de integración usan fixtures y el verificador simulado; no se debe contar su resultado como anuncios reales ni como certificación de Yapo. Para estado operativo local, consultar `http://127.0.0.1:8765/api/status` y `/api/demand/stats`.
