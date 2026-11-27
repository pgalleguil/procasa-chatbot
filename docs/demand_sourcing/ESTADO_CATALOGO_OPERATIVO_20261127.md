# Estado del catálogo PROCASA operativo — 27-11-2026

## Ingestión y controles

Se añadió una ingestión aditiva de `URLS.universo_cartera_prop360` a `catalog_operativo.db`. La extracción inicial leyó 2.131 documentos en 22 páginas ordenadas por `codigo`; el conteo fue 2.131 antes y después. La consulta pidió una proyección allowlist y excluyó propietarios, ejecutivos, gestiones, contactos, historiales comerciales y vectores. Los campos de texto públicos se limpiaron de correos y teléfonos antes de almacenarlos. No se consultaron leads ni conversaciones. MongoDB no recibió ninguna escritura.

El importador admite snapshots locales completos o parciales. Solo un conteo esperado coincidente puede marcar un lote como completo y señalar una propiedad ausente en la fuente; los snapshots parciales no retiran otras filas ni actualizan `last_successful_sync_at`. Las bajas de fuente y de operación quedan como tombstones en el historial SQLite, sin borrar datos. Una corrida rechaza códigos duplicados y aplica el lote en una transacción local.

La base operativa final mide 22.974.464 bytes y `PRAGMA integrity_check` responde `ok`. Contiene 2.131 fichas y 2.055 filas de operación. El snapshot seguro intermedio se eliminó tras validar la importación para no conservar una copia JSON duplicada.

## Resultado de la normalización Prop360

| Medida | Resultado | Criterio |
| --- | ---: | --- |
| PROCASA Sucre | 472 | 177 con ID de oficina 7; 295 con dos campos oficiales concordantes y mapa de oficinas |
| Otras oficinas PROCASA | 1.658 | IDs oficiales o dos campos de oficina concordantes |
| Oficina desconocida | 1 | No se infiere desde ejecutivo, dirección ni URL |
| Disponible según las tres señales Prop360 | 1.846 | Estado `Activa` y ambos indicadores true |
| No disponible según Prop360 | 257 | Estado `Pasiva` y ambos indicadores false |
| Conflicto de disponibilidad | 15 | `Activa` contradice ambos indicadores false; queda pendiente |
| Disponibilidad incompleta | 13 | No hay evidencia suficiente; queda pendiente |
| Filas de operación venta / arriendo | 1.508 / 547 | Las tres propiedades con ambos flags aparecen una vez por operación |
| Propiedades sin operación estándar | 79 | 78 con snapshot `Arr.Temp.` y 1 sin operación identificable; no se convierten en arriendo normal |
| Precio validado con moneda explícita | 2.008 | Estado `VALID_EXPLICIT_CURRENCY` |
| Precio con moneda deducida de un único campo unitario | 15 | Se marca `CURRENCY_FROM_UNIT_FIELD` |
| Conflicto de moneda | 10 | La ficha queda sin precio comparable |
| Precio ausente | 22 | No participa como precio validado |
| Región / comuna | 2.130 / 2.130 | La ubicación faltante permanece desconocida |
| Sector / fotografías encontradas en campos permitidos | 13 / 0 | Cero significa que no se encontraron URLs en estos campos; no es una auditoría de todos los mecanismos multimedia |

Los 1.770 registros de operación cuyo estado puede ingresar al índice aparecen como `ACTIVE`; otros 28 están `PENDING` para revisión y 257 están `NOT_AVAILABLE` y se filtran de recomendaciones. La cantidad de filas de operación activas es menor que los 1.846 inmuebles con señales de disponibilidad porque 78 anuncios temporales y una ficha sin operación no se convierten automáticamente en operaciones estándar.

El buscador obtiene la UF de la tabla diaria oficial del SII, la guarda con fecha, URL y momento de consulta en `search_history.sqlite`, y la aplica a ambos sentidos CLP/UF. En la validación del 27-11-2026 se usó **$41.419,22 CLP por UF**, publicada por el SII para ese día. Si la consulta falla, solo se reutiliza una tasa SII guardada para la misma fecha; nunca se marca como vigente la tasa de otro día.

## Uso desde la aplicación

- `scripts/sync_local_procasa_catalog.py` sincroniza snapshots JSON con `--input` y `--expected-count`, o consulta Mongo con `--mongo`.
- El modo en línea solo reconoce `MONGODB_READONLY_URI`. Comprueba el privilegio efectivo y exige exactamente `find` en `URLS.universo_cartera_prop360`; no consulta `MONGO_URI` ni conecta si la variable de solo lectura falta. La configuración exacta está en [MONGODB_READONLY_SETUP.md](MONGODB_READONLY_SETUP.md).
- El botón **Sincronizar cartera PROCASA** ejecuta la lectura validada y después solicita la recarga local del índice. El refresco local separado no conecta con Mongo.
- El launcher exige `catalog_operativo.db` íntegro y nunca sustituye un SQLite faltante o dañado por `catalog_desktop.json`.
- En el equipo no se configuró `MONGODB_READONLY_URI`: la base se inicializó a partir de la proyección segura de la auditoría. Por ello la sincronización en línea desde la interfaz requiere instalar primero una credencial dedicada con privilegio de lectura; la cuenta Atlas `atlasAdmin` no satisface ese control y no se ha utilizado en la aplicación.
- No se lanzó una extracción nueva de Yapo. Los PR de calidad del scraper revisados siguen sin certificación aceptada; `yapo_enabled` permanece false y el adaptador existente no se sustituyó.

## Validación ejecutada

- `py_compile` de los módulos de sincronización, motor, verificador y FastAPI: aprobado. `node --check chatbot/local_search_web_ui/app.js`: aprobado.
- `pytest` focalizado actual: **100 aprobadas** en demanda local, ranking, FastAPI, caché, sincronización Prop360, verificador y medios; incluye disponibilidad Prop360 separada, bloqueo público no vinculante, consulta interna sin red, precio UF/CLP con tasa fechada, datos de foto verificados, normalización de flags Prop360 0/1 en registros nuevos y snapshots SQLite existentes, y rechazo del JSON histórico como fallback.
- Integridad SQLite: `ok`; búsqueda normalizada: 2.055 filas de operación, cero patrones de email en las filas expuestas por el adaptador.
- Suite con fixtures y mocks; no representa una auditoría manual de dueño/corredor ni una verificación HTTP de los portales. No certifica disponibilidad comercial ni fotos/sectores no existentes en la fuente.
- Servidor FastAPI en `127.0.0.1:8765`: listo, `phase=ready`, `rows=1.798`, GPU **NVIDIA RTX 3060 Laptop**, `model_component_loads=2` e `index_build_count=1`. Los cuatro casos siguientes se ejecutaron en el mismo proceso; esos contadores no aumentaron y la caché BGE-M3 permaneció activa.

| Búsqueda API real | Filtro de oficina | Resultado | Tiempo |
| --- | --- | ---: | ---: |
| Departamento en venta, Santiago, tope 8.000 UF | PROCASA Sucre | 3 compatibles / 3 mostradas | 3.409 ms (primera consulta) |
| Departamento en venta, Santiago, tope 8.000 UF | Otras oficinas PROCASA | 3 compatibles / 3 mostradas | 557 ms |
| Departamento en arriendo, Santiago, tope CLP 1.200.000 | PROCASA Sucre | 2 compatibles y 1 pendiente | 157 ms |
| Departamento en arriendo, Santiago, tope CLP 1.200.000 | Otras oficinas PROCASA | 3 compatibles / 3 mostradas | 121 ms |

Las fichas compatibles se respaldaron en `AVAILABLE_PER_PROP360`, precio/moneda válidos y fecha Prop360 dentro del límite de 180 días. Sus páginas públicas quedaron `PENDING` porque la búsqueda interna ya no las consulta ni depende de ellas; el estado externo se conserva separado. La tercera alternativa de arriendo Sucre queda pendiente por conflicto/incompletitud interna y no se cuenta como compatible. No hubo precios sobre presupuesto entre las alternativas compatibles. El nombre real de la oficina se incluye en cada tarjeta, y los flags 0/1 de características se normalizan para no mostrar decenas de atributos falsos como texto técnico.

## Límites pendientes

1. Crear por el canal administrativo normal un usuario Atlas de solo lectura limitado a `URLS.universo_cartera_prop360`; luego configurar `MONGODB_READONLY_URI` fuera del repositorio y comprobar sincronización sin habilitar una cuenta con escritura.
2. La auditoría de proyección encontró 13 sectores y 0 URLs de foto en los campos revisados. Esto no significa que PROCASA no tenga fotos: `owner_portal/property_media.py` ofrece validación de medios ya persistidos y una recuperación pública por código con comprobación de identidad e imagen; la función de red está reservada a preparación mensual y no se ejecutó desde el buscador. El normalizador ahora reutiliza metadatos fotográficos existentes que verifican el mismo código. Las coordenadas siguen sin datos verificadas en la proyección.
3. Corregir precios marcados como conflicto o faltantes en el sistema de origen; el buscador los mantiene pendientes.
4. Completar manualmente una muestra etiquetada de vendedores y certificar paginación, cobertura, anuncios retirados y bloqueos de Yapo antes de habilitar ese portal.
5. Validar presentación visual desde Chrome en una próxima pasada; aquí las cuatro búsquedas se verificaron por API local y el servidor queda listo. No se hizo automatización visual.
