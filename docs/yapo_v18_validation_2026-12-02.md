# Validación V18 del scraper Yapo — PROCASA

Fecha local de ejecución: 2 de diciembre de 2026. El PR #363 permanece abierto y en borrador.

## Alcance

Se integró la cabeza actual del PR, `08de162b`, que incluye el commit V18 solicitado (`49571ad0`) y dos mejoras posteriores: las consultas remotas de perfiles quedan desactivadas por defecto y el agrupamiento local por perfil se conserva. La configuración efectiva del acceso directo confirma ese modo. Se mantuvieron las correcciones locales de V17 y se añadieron validaciones de integridad, atribución y persistencia. El acceso directo del escritorio apunta al worktree de esta rama.

No se consultó Yapo ni FlashProxy durante el reproceso; no se llamó a IA. La lectura del registro de corredores y del historial de perfiles en MongoDB fue de solo lectura.

## Clasificación automática

Las tres versiones se compararon sobre las mismas 651 publicaciones activas.

| Estado automático | V13 | V17 | V18 |
|---|---:|---:|---:|
| Corredor seguro | 568 | 569 | 562 |
| Corredor probable | 0 | 3 | 5 |
| Dueño probable | 9 | 68 | 68 |
| Dueño seguro | 0 | 0 | 0 |
| Incierto | 74 | 11 | 16 |
| **Total** | **651** | **651** | **651** |

El filtro decisivo V18 clasificó 481 por identidad del publicador, 79 por actividad de varios inmuebles y 91 por título/descripción. El primer filtro encontró 350 coincidencias en el registro de identidades, 99 en el catálogo nacional y 32 mediante términos comerciales. No hubo conflictos en las 223 identidades consultadas.

## Auditoría del filtro 2

Se revisaron offline las 87 publicaciones que V17 había asignado al filtro 2, correspondientes a 59 perfiles. De ellas, 79 permanecieron como corredor seguro; 8 pasaron al tercer filtro: 4 quedaron inciertas, 2 como corredor probable y 2 como dueño probable. No se consideró suficiente contar anuncios ni observar IDs distintos por sí solos.

En las comparaciones de actividad hubo 429 resultados `DISTINCT`, 4 `SAME` y 197 `UNKNOWN`; 45 publicaciones conservaron actividad no resuelta. La evidencia se limita a perfiles exactos, tarjetas atribuidas al publicador, propiedades comparables y el historial Mongo disponible. El estado histórico de una ficha no se presenta como disponibilidad actual.

Los dos anuncios del caso de republicación regresaron al tercer filtro y quedaron como dueños probables. Sus HTML guardados muestran `Área construida: 230 m²` en ambos, pero el texto de descripción no confirma los 104 m² indicados en el requerimiento; se conservaron los valores extraídos sin sustituirlos por una cifra no respaldada por el HTML. En el caso del corredor, las republicaciones no borraron la evidencia de cinco inmuebles distintos, por lo que el filtro 2 se mantuvo pese a otras tres comparaciones no resueltas.

En todo el lote, 11 estados automáticos cambiaron respecto de V17: 4 de corredor seguro a incierto, 2 a corredor probable, 2 a dueño probable, 2 de dueño probable a incierto y 1 de incierto a corredor seguro. No hubo dueños seguros.

## Extracción y calidad documental

| Campo | Presente | Cobertura |
|---|---:|---:|
| Precio y moneda | 651/651 | 100% |
| Dirección explícita | 174/651 | 26,73% |
| Superficie | 597/651 | 91,71% |
| Descripción | 651/651 | 100% |
| Fotografías extraídas del HTML | 651/651 | 100% |
| Identidad del publicador | 651/651 | 100% |
| Botón de contacto | 651/651 | 100% |
| Datos de contacto utilizables | 0/651 | 0% |
| Enlace de anuncio | 651/651 | 100% |

El `quality_score` documental promedio fue 90,04. Mide integridad, identidad, disponibilidad observada y calidad de extracción; no estima si el anunciante es propietario. Las correcciones recuperan la superficie construida y total en expresiones separadas, dejan señales de corretaje explícitas como evidencia comercial y bloquean la captación cuando la comuna descrita contradice la comuna del anuncio.

La disponibilidad almacenada corresponde al chequeo del piloto del 2 de diciembre. No se hizo una comprobación actual del portal, dado que la instrucción prohibía volver a consultarlo. El score y la disponibilidad no se actualizaron a partir de HTML antiguo como si fueran datos actuales.

## Conciliación MongoDB y CRM

Destino: `URLS.propiedades_captacion`, lote `operational_maipu_casa_uf3000_6000_20261202`.

- Respaldo local previo: 669 documentos; SHA-256 `e2b0894b0957e5b6a72717af3f218eed19d6e4681b1464eee3cbd74c5ea5d578`.
- 651/651 fichas activas actualizadas y verificadas mediante lectura posterior.
- 18 publicaciones desactivadas permanecieron byte por byte idénticas.
- 0 inserciones, 0 upserts y 0 `$unset`; la actualización usó `$set` selectivo.
- 39 fichas con evidencia de revisión manual conservaron su decisión visible; 246 fichas con gestión o asignación conservaron esos campos.
- El snapshot automático `yapo_batch_classification` refleja V18: 562 corredor seguro, 5 corredor probable, 68 dueño probable y 16 incierto.
- Clasificación visible del CRM, que conserva decisiones humanas: 548 corredor seguro, 12 corredor probable, 58 dueño probable y 33 incierto.
- Evidencia V18 conciliada: `property_activity_audit`, IDs y fuente decisivos, reglas de clasificación y marca de metadatos incompletos.
- Una segunda ejecución independiente de solo lectura confirmó clasificación, filtro, versión, ruta comercial y barreras de asignación visibles; sin discrepancias y sin escrituras.
- Se guardó una foto solamente en las 33 fichas cuyo estado visible es incierto; las otras 618 no conservan fotos.

El tamaño BSON del lote pasó de 12.760.801 bytes (promedio 19.074,44) a 14.093.525 bytes (promedio 21.066,55). El incremento de 1.332.724 bytes corresponde a la evidencia auditable del filtro V18; no se eliminaron campos históricos.

## Revisión humana

Se generó una muestra aleatoria estratificada local de 35 fichas: 20 dueños probables, 5 inciertos, 5 corredores seguros y 5 corredores probables. También se regeneró el informe HTML local con descripción completa, evidencia, controles de decisión manual y exportación CSV. No se han ingresado etiquetas humanas; por ello no se afirma precisión estadística ni matriz de confusión.

Los HTML, filas individuales, muestra de revisión y respaldo permanecen fuera del repositorio, bajo `%LOCALAPPDATA%\PROCASA\Yapo\`.

## Pruebas, recursos y límites

- Suite completa de Yapo: **689 aprobadas, 2 omitidas**.
- Suite CRM, visibilidad, seguimiento, asignaciones e integración relacionada: **257 aprobadas**. Hubo dos advertencias no bloqueantes de dependencias (compatibilidad futura de Google API y un coroutine no esperado en un fake de test).
- `compileall` y `git diff --check`: aprobados.
- Reproceso offline de 651 HTML válidos: 620,153 s; refresco de la clasificación desde extracción local en caché: 4,693 s.
- Escritura y primera lectura posterior de MongoDB: 369,599 s; conciliación independiente de solo lectura: 298,508 s.
- Solicitudes Yapo: 0; solicitudes FlashProxy: 0; llamadas IA: 0.
- No se calculó precisión, porque no existen etiquetas humanas independientes.

La muestra satisface la meta de revisión, pero los datos utilizables de contacto son nulos y la disponibilidad requiere una comprobación futura autorizada. Las 18 publicaciones retiradas permanecen preservadas y no se incluyeron en el reproceso activo.
