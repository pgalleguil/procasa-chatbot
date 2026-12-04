# Persistencia incremental y recuperación Yapo

- Cada publicación descubierta se agrega primero a un JSONL local con `fsync`; luego se registra como pendiente en `URLS.propiedades_captacion` con escritura `w=majority`.
- Descarga/extracción y clasificación generan eventos progresivos. La cola solo confirma un evento cuando MongoDB respondió y el acuse local también quedó sincronizado a disco.
- La cola vive bajo `%LOCALAPPDATA%/PROCASA/Yapo/reports/operational_search/mongo_outbox`. Al reabrir el scraper, las colas anteriores se reintentan idempotentemente junto con los checkpoints, sin volver a descargar HTML válido.
- Si MongoDB no está disponible, los eventos permanecen en la cola local. Un lote mantiene `operational_batch_incomplete` y retención de revisión hasta que todas las fichas y la conciliación hayan sido confirmadas. No asigna ni distribuye.
- MongoDB recibe campos compactos: no se envía HTML completo, extractos duplicados del parser ni rutas locales. Las altas usan `$setOnInsert`; las actualizaciones usan `$set` y conservan gestiones, asignaciones y clasificaciones manuales.
- El importador `persist_completed_batch` trabaja solo sobre un export local; por defecto hace prevalidación y no visita Yapo. `--apply` exige capacidad suficiente, realiza un respaldo local, reanuda por bloques confirmados y termina con lectura posterior.
- Los HTML, exports individuales, telemetría, respaldos y checkpoints quedan fuera del repositorio bajo `%LOCALAPPDATA%/PROCASA/Yapo`.
