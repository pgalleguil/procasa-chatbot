# Auditoría y plan de catálogo local — 27-11-2026

## Resumen

La auditoría separa tres cosas que antes estaban mezcladas: el catálogo normalizado local, los registros de captación en MongoDB y el inventario operativo PROCASA. El catálogo local de inicio tenía 26.508 filas; las dos colecciones de propiedades consultadas en Mongo contienen 26.653 documentos en conjunto. La diferencia inicial es 145 filas y aún no está reconciliada por identidad. Después del canario Yapo, el catálogo local tiene 26.525 filas y quedan 128 diferencias respecto de la suma de documentos fuente.

Se identificaron **2.140 propiedades con evidencia de gestión humana** en `URLS.propiedades_captacion`. De ellas, 2.125 se vinculan con SQLite tras normalizar la URL canónica: 2.034 están en candidatos de búsqueda y 91 en la partición histórica (todas Toctoc). Quince no tienen fila local (14 Toctoc, 1 Yapo) y quedan señaladas para reconciliación, no para eliminación.

Las consultas a MongoDB fueron exclusivamente de lectura: conteos, agregaciones de campos/estados y métricas de tamaño. La credencial Atlas disponible tenía rol `atlasAdmin`, no un rol limitado de solo lectura; no ejecuté operaciones de escritura. Ningún documento fue modificado o eliminado. No se consultó contenido de conversaciones.

## Conteos: catálogo local frente a fuentes Mongo

| Portal/fuente | Snapshot local inicial | MongoDB | Catálogo local tras canario Yapo | Diferencia Mongo vs. catálogo local actual |
|---|---:|---:|---:|---:|
| PROCASA (`universo_cartera_prop360`) | 2.129 | 2.131 | 2.129 | 2 |
| chilepropiedades | 7.186 | 7.186 | 7.186 | 0 |
| economicos | 5 | 5 | 5 | 0 |
| toctoc | 7.966 | 7.974 | 7.966 | 8 |
| yapo | 9.222 | 9.357 | 9.239 | 118 |
| **Total** | **26.508** | **26.653** | **26.525** | **128** |

El recuento Mongo suma 24.522 documentos de `propiedades_captacion` y 2.131 de `universo_cartera_prop360`. La diferencia no se atribuye automáticamente a duplicados: requiere reconciliar `_id`, portal, ID de aviso y URL canónica, y comprobar filtros del export local.

### Estado y control de precio en la copia local inicial

Este resumen es del snapshot local de 26.508 filas anterior a Yapo. `EXTERNAL_REVIEW` es una categoría de revisión, no confirmación de disponibilidad. `price_valid` reproduce el control que traía ese snapshot.

| Portal | Filas | Estado local | Precio válido / inválido | `published_at` ausente |
|---|---:|---|---:|---:|
| PROCASA | 2.129 | ACTIVE 1.845; NOT_AVAILABLE 284 | 357 / 1.772 | 2.129 |
| chilepropiedades | 7.186 | EXTERNAL_REVIEW 7.186 | 4.784 / 2.402 | 7.186 |
| economicos | 5 | EXTERNAL_REVIEW 5 | 0 / 5 | 0 |
| toctoc | 7.966 | EXTERNAL_REVIEW 7.852; REMOVED 114 | 6.570 / 1.396 | 1.954 |
| yapo | 9.222 | EXTERNAL_REVIEW 9.190; REMOVED 32 | 0 / 9.222 | 124 |
| **Total** | **26.508** | **EXTERNAL_REVIEW 24.233; ACTIVE 1.845; NOT_AVAILABLE 284; REMOVED 146** | **11.711 / 14.797** | **11.393** |
### Antigüedad según `fecha_publicacion` de Mongo

Se intentó convertir ese campo a fecha BSON y calcular su edad al 27-11-2026. “Sin fecha parseable” incluye fechas ausentes o en formatos que el conversor no reconoce; no se asumió una fecha alternativa.

| Portal | 0–30 d | 31–90 d | 91–180 d | 181–365 d | >365 d | Sin fecha parseable |
|---|---:|---:|---:|---:|---:|---:|
| chilepropiedades | 0 | 506 | 4.171 | 1.763 | 745 | 1 |
| economicos | 0 | 0 | 5 | 0 | 0 | 0 |
| toctoc | 0 | 0 | 0 | 0 | 0 | 7.974 |
| yapo | 0 | 0 | 2.567 | 3.304 | 2.165 | 1.321 |
| **Total** | **0** | **506** | **6.743** | **5.067** | **2.910** | **9.296** |

Las fechas Toctoc no fueron interpretables con esta conversión. Para comparación, la copia local inicial usa `source_updated_at`, que refleja actualización registrada por el catálogo y no necesariamente publicación original: PROCASA 143/936/1.050 días (0–30/31–90/91–180); chilepropiedades 0/7.186/0; economicos 0/0/5; toctoc 0/4.804/3.162; yapo 516/523/8.183. La fecha local `published_at` faltaba en 11.393 filas del snapshot inicial.

### Estado y disponibilidad: campos separados

En Mongo, `availability_status` estaba ausente en 24.003/24.522 captaciones: chilepropiedades 7.186, economicos 5, toctoc 7.974 y yapo 8.838. En Yapo había 512 `NO_VERIFICADO` y 7 `DESACTIVADO`; no equivale a una verificación completa de disponibilidad.

El campo guardado `last_publication_validation_status` tenía estos resultados:

| Portal | OK | Eliminado | Sin resultado guardado | Total |
|---|---:|---:|---:|---:|
| chilepropiedades | 0 | 0 | 7.186 | 7.186 |
| economicos | 0 | 0 | 5 | 5 |
| toctoc | 141 | 112 | 7.721 | 7.974 |
| yapo | 63 | 0 | 9.294 | 9.357 |

Este campo no reportaba bloqueos ni errores para esos portales; la ausencia de resultado sigue siendo pendiente. El antiguo `html_validation_status` es otro indicador y no debe leerse como disponibilidad: chilepropiedades tenía 7.186 sin registro; economicos 5 OK; toctoc 5.898 OK, 116 `LISTING_REMOVED`, 1.960 valores vacíos; yapo 9.088 OK, 144 `LISTING_REMOVED`, 6 `BLOCKED`, 1 `NO_VERIFICADO` y 118 sin registro.

El verificador local progresivo, consultado el 27-11-2026 13:30 hora de Santiago, informa:

| Portal | Vigente clasificada | Enlace modificado | Eliminado | Bloqueado | Error conexión | Error portal | Pendiente | Universo no histórico |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| PROCASA | 0 | 0 | 0 | 0 | 0 | 0 | 1.845 | 1.845 |
| chilepropiedades | 0 | 0 | 0 | 0 | 0 | 0 | 7.186 | 7.186 |
| economicos | 0 | 0 | 0 | 0 | 0 | 0 | 5 | 5 |
| toctoc | 0 | 0 | 0 | 0 | 0 | 0 | 7.852 | 7.852 |
| yapo | 65 | 2 | 12 | 0 | 0 | 0 | 9.128 | 9.207 |

Es una caché incremental, no una pasada por los 26.508 avisos. Los 430 registros que el catálogo local ya retenía como históricos no aparecen en el universo no histórico de esta tabla.

La colección PROCASA tenía 2.131 filas: 1.861 con `estado.estado_prop360=Activa`, 257 `Pasiva`, 13 sin ese estado; `disponible_prop360` era true en 1.846 y false en 285. Estado y disponibilidad no coinciden uno a uno. Había 2.130 filas con datos de propietario, observaciones, historial de cambios, versiones y publicaciones; 2.076 tenían `vector_descripcion_v2`. `embedding_pending` era false en 145 y faltaba en 1.986; no se interpretó la ausencia como pendiente ni se escribió ningún embedding en Mongo.

## Gestiones comerciales y dependencias

En `propiedades_captacion`, 4.912 documentos tenían objeto `gestion`. Aplicando la regla del CRM (`gestion.estado` distinto de NUEVO/DETECTADO/vacío, fecha de última gestión, notas o actividades), y uniendo el ledger por `property_id`, se obtuvieron 2.140 propiedades con evidencia de gestión. El cruce por ledger no añadió propiedades que carecieran de las otras señales.

| Portal | Con evidencia de gestión | Con ejecutivo actualmente asignado | Coinciden tras normalización de URL | Sin coincidencia tras normalización |
|---|---:|---:|---:|---:|
| chilepropiedades | 279 | 313 | 279 | 0 |
| toctoc | 1.517 | 360 | 1.412 en candidatos + 91 históricas | 14 sin fila local |
| yapo | 344 | 468 | 343 | 1 sin fila local |
| **Total** | **2.140** | **1.141** | **2.034 en búsqueda + 91 históricas** | **15** |

Asignación actual no equivale a gestión histórica. Las 15 propiedades sin fila local pueden reflejar falta de cobertura o URL/ID cambiado; requieren cruce por ID de aviso antes de archivar. Las 91 propiedades históricas continúan protegidas por la referencia comercial local.

El ledger `captacion_management_events` tenía 1.433 eventos; `crm_tasks` 479 tareas; `followup_events` 2.057 eventos y `captacion_detail_open_uniques` 801 registros. Son documentos/eventos, no conteos de propiedades únicas. El esquema en código también identifica contactos, `classification.*`, ejecutivo, notas, actividades, `status_history`, próximas gestiones y seguimientos. Estos datos permanecen en Mongo.

El archivo local `managed_properties_readonly_audit_20261127.json` contiene 2.140 filas de referencia (`_id`, ID de aviso, URL canónica, portal, estado de clasificación y banderas de evidencia). No contiene teléfonos, correos, nombres, notas, observaciones ni texto de seguimiento. SQLite mapeó 2.125 referencias en `commercial_references` como `MANAGED_REFERENCE_MAPPED_READONLY`, rellenando el ID Mongo y el ID del aviso. Las otras 24.400 referencias siguen en estado pendiente; las 15 sin fila local permanecen en el manifiesto.

## Almacenamiento Mongo y posibilidad de ahorro

Tamaños lógicos BSON calculados con suma de `$bsonSize` por documento; los bytes de subgrupos se estimaron sobre listas explícitas de campos. No son tamaños físicos de disco ni una promesa de espacio recuperable.

| Colección | Documentos | Tamaño lógico BSON | Subgrupo de campos de scraping | Subgrupo comercial/CRM | Otros campos |
|---|---:|---:|---:|---:|---:|
| `propiedades_captacion` | 24.522 | 276.963.618 B (264,13 MiB) | 140.826.029 B (50,8%) | 95.007.491 B (34,3%) | 41.130.098 B (14,9%) |
| `universo_cartera_prop360` | 2.131 | 108.296.437 B (103,28 MiB) | No se separó: incluye datos de propietario, observaciones, historial/versiones, publicaciones y vectores | Conservación operativa | — |

Una unión de los indicadores guardados `scrape_stage=ad_removed`, `availability_status=DESACTIVADO`, validación de publicación `LISTING_REMOVED` y validación HTML `LISTING_REMOVED` marca 272 documentos (116 Toctoc, 156 Yapo). El subgrupo seleccionado de campos de scraping de esas filas suma 2.573.780 B (2,45 MiB) lógicos. Es una señal de retiro histórica guardada, no una revalidación actual ni un ahorro físico garantizado; cada fila aún debe cruzarse con el CRM.

`propiedades_captacion` tiene 23 índices. El grupo de scraping incluye campos actuales de aviso, descripción, precio, imágenes, origen, metadatos de extracción y estados de validación; por eso 140,8 MB es un límite de bytes lógicos seleccionados, no solo anuncios históricos. La colección mezcla scraping con asignación, clasificación, contactos y gestión. El tamaño físico por colección e índices no se pudo desglosar con las métricas usadas; tampoco se puede afirmar que eliminar o archivar 140,8 MB recuperaría esa cantidad de disco.

La copia local inicial no tenía fotos; en Mongo `image_urls` aparece en 21.317 captaciones y `main_image_url` en 21.313. La extracción nueva agregó fotos a 18 propiedades. La colección PROCASA tiene campos `ubicacion.comuna`, `region` y `sector` en 2.130 filas; no hay coordenadas en esa estructura. En `propiedades_captacion`, `direccion_exacta` está presente en 16.727 filas y permanece en Mongo; el sanitizador del buscador local no copia direcciones exactas. El catálogo local no inventa datos territoriales o coordenadas si no están verificados.

## Extracción Yapo y arquitectura local

Se reparó el parseo del scraper y se ejecutaron dos canarios públicos acotados (venta y arriendo): 20 páginas de detalle únicas respondieron correctamente; eso no prueba disponibilidad para contratar. 18 anuncios coherentes se integraron localmente (8 nuevos venta, 1 actualización venta y 9 nuevos arriendo; +17 filas netas); 2 conflictos de categoría/título quedaron en revisión manual. Las 18 filas aceptadas tienen URL de foto. No se exportó información privada del vendedor.

La SQLite local v2 conserva snapshots, payloads direccionados por hash, historial, verificaciones, corridas, cola de revisión y referencias comerciales. Integridad `PRAGMA integrity_check=ok`; tamaño tras registrar los 2.125 vínculos gestionados: 102.187.008 B. Se creó antes una copia local de respaldo de 101.392.384 B. El staging anterior (264.839.168 B) y snapshot original (43.161.557 B) también se conservaron.

La partición local actual (26.525 filas): 1.863 operativas, 24.232 pendientes de revisión/verificación y 430 históricas retenidas. La exportación al buscador omite el histórico y los 2 registros contradictorios; carga 26.095 candidatos y 26.095 vectores. BGE-M3, Cross-Encoder y BM25 están listos en CUDA (NVIDIA RTX 3060 Laptop); dos componentes se inicializaron y los modelos permanecieron cargados entre búsquedas.

La API local se validó con búsquedas reales de venta y arriendo. Venta Yapo `external:yapo:32112793` dio `CURRENT`/`PRICE_MATCH`, pero quedó en revisión por comuna no verificada. Un resultado real de arriendo indicó precio actual CLP 750.000 frente a CLP 790.000 guardado (`PRICE_CHANGED`). Ninguna clasificación sustituye una confirmación con el anunciante.

## Migración segura y controles

1. Crear/validar una credencial de solo lectura antes de futuras lecturas automatizadas; la cuenta usada en esta auditoría tenía rol `atlasAdmin` aunque aquí solo se ejecutaron operaciones de lectura.
2. Reconciliar las 128 diferencias restantes entre catálogo local y conteos de fuente, las 15 propiedades gestionadas sin fila local y las 91 que están solo en la partición histórica y las dos propiedades PROCASA sin coincidencia; probar alias por ID/URL modificada.
3. Confirmar respaldo restaurable, permisos, referencias e integridad antes de cualquier cambio. Preservar en Mongo contactos, datos de propietario, clasificaciones, observaciones, tareas, ledger, actividades e historial.
4. Migrar a SQLite local solamente extracción histórica, snapshots, verificaciones y embeddings, con hashes, ID Mongo, portal e ID de anuncio. Ejecutar validación de conteos y reconciliación CRM completa en paralelo.
5. No borrar registros ni índices de Mongo hasta que la reconciliación esté completa, el respaldo restaurado en prueba y exista aprobación para una fase separada. No se hizo ninguna eliminación en este trabajo.

## Pruebas y artefactos

- Suite focalizada: **29 pruebas aprobadas**; compilación de scraper/scripts aprobada.
- Una sola API local permanece lista en `127.0.0.1:8765`, con modelos cargados en CUDA.
- Scraper: `scraper_yapo/scraping_yapo_proxys_yapo.py`.
- Fusión local Yapo: `scripts/merge_yapo_local_snapshot.py`.
- Partición SQLite: `scripts/migrate_local_property_catalog_to_sqlite.py`.
- Exportación de candidatos: `scripts/export_sqlite_search_candidates.py`.

La auditoría no elimina ni modifica documentos de MongoDB y no modifica producción, Render, chatbot ni CRM. El tamaño histórico exacto que podría retirarse sigue sin ser determinable hasta reconciliar por propiedad qué campos son puramente de scraping y qué valores/historiales necesita el CRM.

## Validación del flujo bajo demanda (27-11-2026, tarde)

- Suite focalizada actualizada: **51 pruebas aprobadas**; `py_compile` de los módulos Python y `node --check` de la interfaz también finalizaron correctamente. La única advertencia de pytest es la deprecación de `anyio.abc.BlockingPortal` en Starlette/TestClient.
- El catálogo cargado por la aplicación es el conjunto operativo filtrado: 1.845 fichas PROCASA, 1.845 embeddings listos, cero anuncios en el overlay Yapo y ninguna fila de los demás portales. El snapshot externo sigue separado del catálogo operativo.
- Una búsqueda local controlada en Chrome para casa en arriendo en Las Condes, tres dormitorios, dos baños, estacionamiento y máximo CLP 1.200.000 tardó 719 ms y encontró cero candidatos: las 1.845 fichas operativas del snapshot son `VENTA`. Una solicitud de venta en Las Condes encontró 27 candidatos, pero el verificador dejó los 27 en `PENDING / INTERNAL_SOURCE_URL_NOT_PUBLIC`: sus URLs son de backoffice y no se solicitó ninguna página de detalle. No se mostró ninguno como vigente. La caché activa sigue en 1.845 pendientes, 0 vigentes confirmados, 0 eliminados y 0 bloqueados; esos ceros no representan un sondeo de las 1.845 fichas. Oficina y disponibilidad comercial no se infieren.
- El runtime quedó listo en `127.0.0.1:8765`, solo en loopback, con RTX 3060 Laptop, `model_component_loads=2` e `index_build_count=1` después de la búsqueda. La interfaz en Chrome muestra el acceso a Yapo deshabilitado con motivo de certificación; la API rechaza el forzado sin crear trabajos si falta esa certificación.
- No se inició una nueva extracción ni una verificación masiva de Yapo. El adaptador permanece `yapo_enabled=false` porque falta la evidencia de certificación descrita arriba. El resumen de caché anterior de Yapo (65 vigentes clasificados, 2 enlaces modificados, 12 eliminados y 9.128 pendientes de 9.207) pertenece a la consulta del 27-11-2026 13:30; no se presenta como resultado de una pasada actual.
- Se corrigió el launcher `.cmd` de finales LF a CRLF: antes `cmd.exe` perdía la primera letra de cada instrucción. Se verificó el acceso directo de escritorio y que el servidor renovado mantiene exactamente un proceso Python escuchando en `127.0.0.1`.
- Los borradores sintéticos de prueba se marcaron `CANCELLED` por la API local; no se eliminaron solicitudes ni historiales. MongoDB no estuvo conectado.
- La reconciliación aditiva contabiliza las 2.140 referencias de gestión: 2.125 mapeadas y 15 registradas como `UNMATCHED_LOCAL_PROPERTY` en SQLite, sin copiar notas/contactos ni vincularlas a avisos similares. El respaldo restaurable actualizado es `property_catalog_archive_v2.backup_reconciled_20261127.sqlite` (10 tablas, 159.197 filas, 102.207.488 bytes; integridad `ok`, cero errores de FK, conteos/restauración coincidentes).
