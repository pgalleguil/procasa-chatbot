# Validación final del scraper Yapo — PROCASA

Fecha: 2 de diciembre de 2026

Base: `b559537172bfa547146cca5b12393a55948654fc` en `codex/yapo-quality-gates-20261117`.

Este informe contiene solo métricas agregadas. HTML, checkpoints, CSV, archivos por publicación y evidencia individual permanecen en `%LOCALAPPDATA%\PROCASA\Yapo\` y no se publican en GitHub.

## Clasificador: reproceso offline

Se reutilizaron los HTML disponibles. No se hicieron solicitudes a Yapo ni escrituras Mongo durante esta fase. Los registros sin HTML verificado se cuentan como omitidos, no como publicaciones retiradas.

| Muestra | Reprocesadas | No verificadas | Antes: corredor seguro / probable / incierto | Después: corredor seguro / probable / dueño probable / dueño seguro / incierto | Cambio de categoría |
| --- | ---: | ---: | --- | --- | ---: |
| Subconjunto de 125 marcadas activas | 125 | 540 de 665 filas fuente | 125 / 0 / 0 | 100 / 19 / 0 / 0 / 6 | 25 |
| Piloto de 300 | 295 | 5 de 300 | 155 / 78 / 62 | 155 / 77 / 0 / 0 / 63 | 11 |

En la muestra de 125, los 25 cambios fueron 19 de `CORREDOR_SEGURO` a `CORREDOR_PROBABLE` y 6 a `INCIERTO`. Los seis inciertos no tienen evidencia positiva de propietario. En el piloto, seis pasaron de corredor probable a incierto y cinco de incierto a corredor probable. Las cinco filas sin HTML verificado no fueron etiquetadas como retiradas.

Filtros principales aplicados:

| Muestra | Actividad de publicaciones del perfil | Identidad del publicador | Título, descripción y contexto |
| --- | ---: | ---: | ---: |
| 125 | 105 | 8 | 12 |
| Piloto, 295 HTML válidos | 205 | 23 | 67 |

En los 63 inciertos del piloto, 41 contienen una señal declarativa de propietario y 22 no contienen esa señal. Las 41 señales requieren revisión; no son 41 propietarios confirmados. Hay dos contradicciones entre señales. No se detectaron reglas de parentesco o representación activadas por texto de marketing como «casa familiar».

La regla revisada conserva `CORREDOR_SEGURO` solo con identidad comercial u otra evidencia independiente sólida. La cantidad de anuncios de un perfil puede llevar a `CORREDOR_PROBABLE`, pero por sí sola no prueba corretaje. La muestra no tiene etiquetas humanas independientes; por ello no se declara precisión estadística ni matriz de confusión.

## Búsqueda operativa en Maipú

Filtros: casas en venta, 3.000–6.000 UF, todas las páginas disponibles, FlashProxy autorizado.

| Indicador | Resultado |
| --- | ---: |
| Páginas recorridas / completadas | 34 / 34 |
| Publicaciones únicas descubiertas | 669 |
| Truncamiento de búsqueda | No |
| Descargas correctas de páginas y detalles | 227 |
| Verificaciones actuales de disponibilidad | 193 |
| Disponibles confirmadas | 187 |
| Desactivadas confirmadas | 6 |
| Sin verificar | 476 (475 omitidas tras el bloqueo y 1 error de detalle) |
| Tiempo hasta la detención | 1.641,4 s (27 min 21 s) |

El portal respondió HTTP 403 durante la consulta de detalles. El scraper detuvo las consultas posteriores, sin reintentos ni intentos de eludir el bloqueo. La disponibilidad no verificada no se considera retirada. La búsqueda completa recibió `FAILED_QA` porque quedaron 476 fichas sin verificar y un error crítico; por tanto, el lote no superó el umbral de ejecución masiva.

La UF se obtuvo de la fuente oficial del SII: 41.453,67 CLP, fecha 2026-12-02. La calidad documental media fue 90,66 para los registros evaluados. No se hicieron llamadas de IA, asignaciones, distribución ni notificaciones.

## Escrituras verificadas y conciliación MongoDB

Destino validado: `URLS.propiedades_captacion`, esquema `yapo_propiedades_v1`. La deduplicación inicial encontró 543 de las 669 publicaciones. De las 186 fichas que superaron las puertas parciales, 151 ya tenían coincidencia y 35 eran nuevas.

| Resultado del replay desde checkpoint local | Cantidad |
| --- | ---: |
| Escrituras realizadas | 122 |
| Nuevas fichas insertadas | 20 |
| Fichas existentes actualizadas | 102 |
| IDs confirmados en lectura posterior | 122 |
| Fichas verificadas aún sin escribir | 64 |

Las 122 escrituras se confirmaron por lectura posterior. El replay se detuvo en la siguiente escritura porque Atlas informó que el clúster alcanzó su cuota de almacenamiento de 512 MB y bloqueó las escrituras. No se borraron registros ni se amplió el clúster; las 64 restantes siguen pendientes. Las fichas escritas quedaron bajo `operational_collection_hold` y `manual_review_required`. No se ejecutó distribución.

El arreglo de identidad Yapo ahora construye cláusulas `$or` con documentos Mongo válidos; una consulta de solo lectura reprodujo el camino de identidad antes del replay. La conciliación final del lote está parcial, no completa.

## Suite y entorno local

| Validación | Resultado |
| --- | --- |
| Suite Yapo, extractor, Mongo y políticas CRM | 633 aprobadas, 2 omitidas, 1 advertencia en 23,55 s |
| `compileall` para `scrapers/scraper_yapo` | Aprobado |
| `git diff --check` | Aprobado |
| Interfaz local | Apertura visual comprobada; filtros, Iniciar, Detener, Reanudar y avance visibles |
| Acceso directo | `%USERPROFILE%\Desktop\PROCASA - Scraper Yapo.lnk`; apunta al lanzador local con el entorno Python configurado |
| Exclusión de HTML y artefactos privados | Confirmada por `.gitignore` para `html_dumps/`, `reports/` y `local_runtime/` |

La advertencia de pytest es sobre el fin futuro del soporte de Python 3.11 en `google.api_core`; no produjo fallos.

## Uso diario y estado

Al abrir **PROCASA - Scraper Yapo**, selecciona región, comuna, operación, tipo de propiedad, moneda y rango de precio; pulsa **Iniciar**. La búsqueda recorre todas las páginas y la interfaz informa páginas, fichas, clasificaciones, escrituras y errores. **Detener** solicita una detención cooperativa; **Reanudar** reutiliza el checkpoint local después de confirmar que el acceso autorizado está restablecido. También puede iniciarse desde el entorno configurado con `python -m scrapers.scraper_yapo.launch_local`.

Antes de una nueva búsqueda hay que restablecer el acceso autorizado a Yapo y resolver la cuota de almacenamiento de Mongo. Hasta entonces, no iniciar otro lote. El scraper no está declarado listo para una ejecución masiva: el portal bloqueó la búsqueda y la conciliación quedó incompleta por la cuota del clúster.
