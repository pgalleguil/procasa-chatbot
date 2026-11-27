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
| Sector / fotografías | 13 / 0 | Solo se cuentan campos presentes en la proyección actual |

Los 1.770 registros de operación cuyo estado puede ingresar al índice aparecen como `ACTIVE`; otros 28 están `PENDING` para revisión y 257 están `NOT_AVAILABLE` y se filtran de recomendaciones. La cantidad de filas de operación activas es menor que los 1.846 inmuebles con señales de disponibilidad porque 78 anuncios temporales y una ficha sin operación no se convierten automáticamente en operaciones estándar.

No se aplicó conversión UF a CLP al lote inicial. La tasa que existía en la base auxiliar era del 10-08-2026 y, al superar la tolerancia configurada de 7 días, se considera vencida. Sin una tasa explícita, reciente, fechada y con fuente declarada, una operación UF no se cuenta como compatible con un presupuesto CLP.

## Uso desde la aplicación

- `scripts/sync_local_procasa_catalog.py` sincroniza snapshots JSON con `--input` y `--expected-count`, o consulta Mongo con `--mongo`.
- El modo en línea solo reconoce `MONGODB_READONLY_URI`. La aplicación comprueba que el usuario tenga exclusivamente el rol MongoDB `read` para `URLS` o `readAnyDatabase`; no consulta `MONGO_URI` ni conecta si la variable de solo lectura falta.
- El botón **Sincronizar cartera PROCASA** ejecuta la lectura validada y después solicita la recarga local del índice. El refresco local separado no conecta con Mongo.
- El launcher elige `catalog_operativo.db` cuando existe y conserva `catalog_desktop.json` como compatibilidad para una instalación sin SQLite operativo.
- En el equipo no se configuró `MONGODB_READONLY_URI`: la base se inicializó a partir de la proyección segura de la auditoría. Por ello la sincronización en línea desde la interfaz requiere instalar primero una credencial dedicada con privilegio de lectura; la cuenta Atlas `atlasAdmin` no satisface ese control y no se ha utilizado en la aplicación.
- No se lanzó una extracción nueva de Yapo. Los PR de calidad del scraper revisados siguen sin certificación aceptada; `yapo_enabled` permanece false y el adaptador existente no se sustituyó.

## Validación ejecutada

- `py_compile` de los módulos de sincronización, motor y FastAPI: aprobado.
- `pytest` focalizado: **82 aprobadas**, incluidos tests de oficinas, precios/monedas, flags contradictorios, doble operación, tombstones seguros, deduplicación, idempotencia SQLite y el rechazo de credenciales Mongo con escritura.
- Integridad SQLite: `ok`; búsqueda normalizada: 2.055 filas de operación, cero patrones de email en las filas expuestas por el adaptador.
- Suite con fixtures y mocks; no representa una auditoría manual de dueño/corredor ni una verificación HTTP de los portales. No certifica disponibilidad comercial ni fotos/sectores no existentes en la fuente.
- Carga local con CUDA: RTX 3060 Laptop; BGE-M3 y Cross-Encoder se inicializaron una vez, `model_component_loads=2`, `index_build_count=1`, 1.798 filas cargadas y 1.783 textos únicos calculados en la primera indexación.
- Búsqueda API real de arriendo en Las Condes (casa, 3 dormitorios, 2 baños, estacionamiento, patio, tope CLP 1.200.000): 95 ms, cero fichas que cumplieran los filtros. No se verificaron anuncios porque no hubo candidatos.
- Búsqueda API real de venta en Maipú (casa, 3 dormitorios, tope CLP 250.000.000): 6 candidatos; el verificador recorrió el pool completo. Los 6 enlaces PROCASA respondieron como `BLOCKED`, ninguno como eliminado ni vigente; 5 fichas se conservaron para revisión y 0 fueron recomendables como vigentes. Resultado persistido en caché local: PROCASA 0 vigentes, 0 enlaces modificados, 0 eliminados, 6 bloqueados, 0 errores de conexión, 1.792 pendientes (1.798 total).
- Se realizaron estas verificaciones de detalle solo en enlaces originales PROCASA. No se consultó Yapo ni se ejecutó extracción externa. La interfaz sigue mostrando los bloqueos como bloqueos y no como publicaciones eliminadas.

## Límites pendientes

1. Crear por el canal administrativo normal un usuario Atlas de solo lectura limitado a `URLS.universo_cartera_prop360`; luego configurar `MONGODB_READONLY_URI` fuera del repositorio y comprobar sincronización sin habilitar una cuenta con escritura.
2. Recuperar sectores, fotografías y coordenadas solo desde campos o servicios originales que se puedan atribuir y verificar. La proyección auditada no encontró fotos ni coordenadas; no se fabricaron.
3. Corregir precios marcados como conflicto o faltantes en el sistema de origen; el buscador los mantiene pendientes.
4. Completar manualmente una muestra etiquetada de vendedores y certificar paginación, cobertura, anuncios retirados y bloqueos de Yapo antes de habilitar ese portal.
5. Verificar la nueva selección SQLite desde la interfaz cuando se reinicie el servidor local. La automatización Chrome no se ejecutó en esta vuelta; las rutas API y pruebas automatizadas siguen disponibles.
