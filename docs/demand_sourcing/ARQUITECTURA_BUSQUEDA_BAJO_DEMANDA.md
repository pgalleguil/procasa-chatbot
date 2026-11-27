# Motor PROCASA de búsqueda y captación bajo demanda

Estado: integración local en curso; MongoDB no se modifica. El backend usa FastAPI loopback y la interfaz existente en HTML/CSS/JavaScript. La búsqueda externa se limita a Yapo y permanece bloqueada mientras no haya certificación local del scraper.

## Componentes y propiedad de los datos

| Componente | Contenido | Uso |
| --- | --- | --- |
| MongoDB Atlas | Cartera, clientes, leads, contactos, asignaciones, clasificaciones y actividad comercial | La aplicación no escribe; la sincronización opcional lee solo `URLS.universo_cartera_prop360` mediante `MONGODB_READONLY_URI` y verifica el rol `read` antes de consultar |
| `property_catalog_archive_v2.sqlite` | Snapshots, versiones, enlaces, verificaciones históricas y referencias comerciales | Archivo separado; no se incorpora a la búsqueda predeterminada |
| `catalog_operativo.db` | Cartera Prop360 normalizada, cambios, estado por operación, precios, fotos/URLs disponibles y procedencia | Fuente local preferida cuando existe; se mantienen filas no disponibles para trazabilidad, pero no entran como recomendaciones |
| `catalog_desktop.json` | Snapshot local histórico/compatibilidad | Se usa solo si aún no existe `catalog_operativo.db`; las fichas externas antiguas no se reactivan |
| `bge_m3_reranker-cuda.sqlite` | Caché persistente de embeddings BGE-M3 | Reutiliza embeddings por hash del texto; no vuelve a calcular textos sin cambios |
| `demand.sqlite` | Solicitudes, perfiles revisados, segmentos/cobertura, cola, eventos, anuncios Yapo, precios, matches y oportunidades | Escrituras locales idempotentes; los anuncios Yapo nacen pendientes y no aparecen en búsqueda hasta verificar identidad, publicación y precio |
| `announcement_verifications.sqlite` | Resultado/fecha de verificación pública y caché de robots.txt | Verificación progresiva y con TTL, sin interpretación de HTTP 200 como vigencia |
| `search_history.sqlite` | Historial de búsquedas y resultados exportables | Persistencia local para la UI y exportación CSV |

La instancia operativa de catálogo externo se representa como overlay SQLite de `demand.sqlite`: solo las filas `APPROVED` con estado `CURRENT` o `LINK_MODIFIED`, identidad verificada y precio verificado se agregan al índice. No se copia ni reactiva el scraping histórico. Las publicaciones `REMOVED` y `EXPIRED` se conservan en el ledger local, pero quedan fuera del índice; `BLOCKED`, errores de portal/conexión y pendientes no se tratan como bajas ni como vigentes.

Los perfiles se interpretan localmente con reglas deterministas. La interfaz muestra los criterios inferidos y exige revisión antes de buscar. Una operación ausente bloquea la búsqueda. Filtros obligatorios pasan antes del ranking; preferencias solo suman al orden. CLP y UF se comparan en su propia moneda. La comparación entre monedas requiere una tasa explícita con fecha y fuente; no se utiliza una UF promedio fija.

El orden comercial se basa exclusivamente en metadatos disponibles. El catálogo Prop360 se normaliza con el ID de oficina oficial; si falta, se acepta el nombre solo cuando `estado.oficina` y `resumen.oficina` coinciden exactamente con el registro de IDs. La evidencia queda guardada por ficha. Una oficina ausente o conflictiva se mantiene en `procasa_unknown_office`, separada de `unclassified` para anunciantes externos; no se presenta como Sucre ni como otra oficina.

## Flujo

1. Guardar borrador de demanda e interpretación.
2. El ejecutivo revisa operación, territorio, tipo, presupuesto, mínimos, características obligatorias/preferidas y fuentes.
3. Consultar cartera PROCASA activa y anuncios externos operativos previamente aprobados.
4. Verificar progresivamente candidatos externos seleccionados y descartar los eliminados/expirados o precios confirmados sobre presupuesto.
5. Si faltan cinco alternativas compatibles, buscar cobertura Yapo reciente y reutilizarla cuando su alcance completo cubra la nueva solicitud.
6. Si la cobertura falta, guardar trabajo persistente. El adaptador queda cerrado mientras `yapo_enabled=false` o no hay certificación aceptada.
7. Cuando habilitado, invocar el entrypoint Yapo ya existente en modo `--local-only --no-mongo`; normalizar el snapshot, rechazar identidad inconsistente, deduplicar por ID canónico y guardar precio/alias.
8. Dejar cada anuncio pendiente hasta que el verificador local confirme identidad, estado y precio publicado. Aplicar filtros duros, luego BM25 + BGE-M3 + BGE-reranker-v2-m3 con el mismo proceso/modelos ya cargados.
9. Registrar matches y una oportunidad informativa solo con clasificación particular respaldada por evidencia. No contactar ni crear actividad de CRM.

La cola conserva checkpoints y estados `PENDING`, `RUNNING`, `PAUSED`, `COMPLETED`, `PARTIAL`, `FAILED`, `CANCELLED`. En el estado actual la extracción no se marca como cobertura completa: el snapshot del scraper no demuestra paginación agotada ni filtros/cobertura auditados. Una cobertura parcial o bloqueada no contesta “no hay propiedades”.

El archivo histórico se consulta solo después de confirmar una solicitud, mediante `POST /api/demand/{request_id}/archive-search`. La búsqueda es BM25 local y solo lee particiones `historical` de PROCASA/Yapo con campos públicos permitidos. Exporta esas fichas con marca histórica y referencia comercial sí/no; nunca las promueve ni afirma su vigencia.

## Configuración local

El launcher acepta `demand_config.json` desde el directorio local de resultados. Valores iniciales: mínimo 5 alternativas, expiración de cobertura 24 horas, reverificación 24 horas, máximo 30 anuncios, 2 páginas, 600 segundos y hasta 2 intentos. `yapo_enabled` permanece `false`. La UF requiere tasa, fecha y fuente `SII`; por defecto se ignoran tasas con fecha futura o de más de 7 días. Para actualizar Prop360 desde la interfaz se necesita `MONGODB_READONLY_URI`, con un usuario exclusivamente de lectura en `URLS`; no se toma `MONGO_URI` ni se aceptan roles con escritura.

El servidor escucha en `127.0.0.1:8765`. El launcher usa un bloqueo de instancia antes de cargar CUDA y cierra el servidor mediante Ctrl+C o `/api/shutdown`. El acceso directo del escritorio inicia el launcher y abre la página local.

## Datos pendientes para operación comercial

- Certificar el parser Yapo con evidencia de filtros, paginación, identidad/deduplicación, anuncios retirados, errores/bloqueos y una muestra manual etiquetada de dueños/corredores con precisión de particulares >=95%.
- El entrypoint actual ofrece rutas observadas para cuatro categorías de venta/arriendo en RM; región, comuna, tipo, precio, atributos y anunciante se aplican localmente. No hay garantía de que una ruta devuelva cobertura exhaustiva.
- Incorporar metadatos de oficina PROCASA al snapshot de búsqueda si se quiere priorizar Sucre frente a otras oficinas. No deducirlo desde una URL o ejecutivo.
- Los 15 vínculos sin propiedad local se registran en `unmatched_commercial_references` con estado `UNMATCHED_LOCAL_PROPERTY`; son referencias pointer-only, no fichas inventadas. De las 2.140 referencias auditadas, 2.125 quedan enlazadas a una ficha y 15 explícitamente pendientes de recuperación por ID/alias. El respaldo actualizado `property_catalog_archive_v2.backup_reconciled_20261127.sqlite` pasó integridad SQLite, verificación de claves foráneas y restauración temporal: 10 tablas/159.197 filas con conteos iguales. El histórico permanece fuera de resultados predeterminados.
- La calidad actual de la cartera tiene precios no validados y publicación/sector faltantes. No debe etiquetarse una ficha operativa como disponibilidad comercial confirmada sin evidencia.

## Comprobaciones reproducibles

Desde la raíz del repositorio, usar el entorno del proyecto:

```powershell
& 'C:\Users\pgall\Desktop\Python\.venvs\procasa-search-validation-20261126\Scripts\python.exe' -m pytest tests\test_demand_sourcing_local.py tests\test_local_property_search.py tests\test_local_property_search_web.py -q
```

Las pruebas de integración usan fixtures y el verificador simulado; no se debe contar su resultado como anuncios reales ni como certificación de Yapo. Para estado operativo local, consultar `http://127.0.0.1:8765/api/status` y `/api/demand/stats`.
