# Validación Yapo V17 — PROCASA

Fecha de validación: 2026-12-02 (Chile). Código integrado sobre `005b14426aedc7271af32c799b88cb452593e8ec` del PR #363.

## Alcance y seguridad

- Se reprocesaron offline los 651 anuncios activos usando sus HTML locales. Los 18 anuncios desactivados quedaron fuera del reproceso y de las escrituras.
- MongoDB se consultó en lectura para el registro de corredores y antes de escribir. Se guardó una copia local de los 669 documentos del lote.
- La actualización se limitó a los 651 documentos activos del lote, con coincidencia estricta de `_id`, `batch_id` y estado. Inserciones: 0.
- Todas las escrituras usaron `$set`; no se aplicó `$unset`.
- Solicitudes a Yapo: 0. Solicitudes a FlashProxy: 0. Llamadas DeepSeek/IA y costo: 0.
- Las decisiones manuales, campos de gestión y asignaciones existentes se preservaron. No hubo distribución, mensajes ni despliegue.

## Clasificación comparable

Los conteos siguientes son la clasificación determinista del lote; la clasificación visible del CRM puede diferir cuando hay evidencia de revisión manual.

| Estado | V13 | V17 | Cambio neto |
|---|---:|---:|---:|
| Corredor seguro | 568 | 569 | +1 |
| Corredor probable | 0 | 3 | +3 |
| Dueño probable | 9 | 68 | +59 |
| Dueño seguro | 0 | 0 | 0 |
| Incierto | 74 | 11 | -63 |
| Anuncio retirado dentro del lote activo | 0 | 0 | 0 |
| **Total** | **651** | **651** | — |

Transiciones V13 → V17: 568 corredores seguros permanecieron iguales; de los 74 inciertos, 60 pasaron a dueño probable, 10 permanecieron inciertos, 3 pasaron a corredor probable y 1 a corredor seguro. De los 9 dueños probables V13, 8 permanecieron y 1 volvió a incierto.

De los 83 anuncios que estaban inciertos antes de V13, el resultado final V17 es: 68 dueño probable, 11 incierto, 3 corredor probable y 1 corredor seguro. No se generó ningún dueño seguro. Esto es una comparación de reglas, no una medición de precisión: no hay etiquetas humanas independientes.

Filtros decisivos V17: filtro 1 (identidad del publicador), 481; filtro 2 (múltiples anuncios atribuibles), 87; filtro 3 (reglas deterministas de título y descripción), 83. Se consultaron 223 perfiles contra el registro nacional; hubo 350 coincidencias por anuncio y 0 conflictos de identidad.

Con las 39 fichas con evidencia de revisión manual preservadas, los estados visibles posteriores en CRM son: 552 corredor seguro, 11 corredor probable, 60 dueño probable y 28 incierto.

## Cobertura y calidad de extracción

| Campo/validación | Resultado |
|---|---:|
| Precio y moneda | 651/651 (100%) |
| Dirección | 174/651 (26,73%) |
| Superficie reconciliada | 593/651 (91,09%) |
| Descripción completa, sin marca de truncamiento | 651/651 (100%) |
| Copias de descripción con longitud íntegra | 651/651 |
| Fotografías presentes en HTML | 651/651 (100%) |
| Identidad del publicador | 651/651 (100%) |
| Botón de contacto | 651/651 (100%) |
| Datos de contacto utilizables extraídos | 0/651 (0%) |
| Enlace Yapo válido | 651/651 (100%) |
| IDs duplicados en el lote local | 0 |
| Disponibilidad almacenada del piloto | 651/651 activa; 18/18 desactivada |

V17 encontró discrepancias de superficie en 166 fichas (184 señales: construida 92, total 90, útil 2). Los valores contradictorios se conservaron como evidencia y el valor normalizado conflictivo quedó sin resolver; no se escogió una cifra arbitrariamente. La dirección no está publicada o no es extraíble en la mayoría de los anuncios.

El `quality_score` documental promedio pasó de 89,63 en V13 a 90,04 en V17 (+0,41 puntos). Resume integridad, identidad, disponibilidad registrada y extracción; no es probabilidad de propietario.

La disponibilidad fue preservada del chequeo del piloto. Este reproceso no verificó disponibilidad actual: hacerlo habría requerido consultar el portal, lo cual no se realizó.

## MongoDB y CRM

- Antes de escribir: respaldo local de 669 documentos únicos (651 activos, 18 desactivados), 0 IDs duplicados. SHA-256: `e876dc4f6924221ccbefc1d5a9f4fd8ffe42e7f156c099b1db92c710cbc84914`.
- Resultado: 651 coincidencias, 651 documentos modificados, 0 insertados; 669 documentos y 669 IDs únicos después de la lectura posterior.
- Las 18 fichas desactivadas quedaron idénticas a la copia previa.
- Las 39 fichas con evidencia de revisión manual conservaron exactamente su objeto `classification` y campos de filtro/evidencia protegidos.
- 246 fichas con gestión comercial permanecieron intactas en los campos de gestión/asignación verificados; diferencias: 0.
- El snapshot `yapo_batch_classification` coincide con estado, filtro y versión V17 en 651/651; diferencias: 0.
- Política de fotografías posterior: 28 inciertos visibles con una primera fotografía HTTPS; 623 fichas sin fotografías; errores: 0.
- Tamaño BSON: promedio 18.818,2 bytes antes y 19.074,4 bytes después; total 12.589.370 → 12.760.801 bytes. El aumento refleja los campos V17 y descripciones íntegras. No se compactaron campos existentes mediante `$unset`.

## UF, pruebas y ejecución

La actualización diaria de UF ya consulta la tabla oficial del Servicio de Impuestos Internos y rechaza valores sin fecha exacta o una fecha futura. Se agregaron pruebas unitarias para el parseo oficial y la validación de fecha. En esta tarea offline no se consultó el SII ni se reemplazó el valor almacenado.

- Suite `scrapers/scraper_yapo/tests`: **652 aprobadas, 2 omitidas** (21,57 s).
- `tests/test_captacion_yapo_visibility.py`: **10 aprobadas** (24,91 s); una advertencia de soporte futuro para Python 3.11.
- `git diff --check` y `compileall`: correctos.
- Reproceso offline V17: 651 fichas completas en 317,437 s.
- Actualización MongoDB: 651 documentos en 298,82 s, seguida de lectura y conciliación sin diferencias.

## Auditoría humana local

La muestra estratificada contiene 107 fichas para revisión independiente (12 del filtro 1, 12 del filtro 2 y 83 del filtro 3; 79 corresponden además a la cobertura transversal de propietarios/inciertos). No se afirma precisión ni matriz de confusión antes de recibir etiquetas humanas.

HTML de auditoría, CSV de muestra, registros individuales, HTML fuente y respaldo Mongo permanecen en `%LOCALAPPDATA%\PROCASA\Yapo\offline_reprocess_v17_20261203\` y `%LOCALAPPDATA%\PROCASA\Yapo\backups\`; no se publican en este repositorio.
