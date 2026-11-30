# Auditoría de perfiles y clasificación Yapo — PR #220

Fecha: 30-11-2026
Base: `2d8887a01ab4a5a375d085e1f96cde891d40f452`
Alcance: reprocesamiento offline de los 300 registros del piloto reequilibrado y reutilización de la única evidencia de perfil obtenida en la consulta controlada previa. No se repitió el scraping de publicaciones.

## Comparación de clasificación

| Estado | Anterior | Nueva | Cambio |
| --- | ---: | ---: | ---: |
| Corredor seguro | 155 | 155 | 0 |
| Corredor probable | 78 | 66 | -12 |
| Dueño probable | 0 | 0 | 0 |
| Dueño seguro | 0 | 0 | 0 |
| Incierto | 62 | 74 | +12 |
| Anuncio retirado | 5 | 5 | 0 |
| **Total** | **300** | **300** | **0** |

Los 16 cambios individuales fueron 14 `CORREDOR_PROBABLE → INCIERTO` y 2 `INCIERTO → CORREDOR_PROBABLE`. Los 14 primeros no tenían evidencia de propietario; sus señales previas de tipo de anunciante o «más anuncios» no bastaban para sostener una atribución probable. Trece perfiles no tenían fecha de observación; el restante tenía un snapshot reciente, pero no cumplía los mínimos de diversidad del perfil. No se etiquetan como falsos positivos confirmados: faltan etiquetas humanas independientes.

Los dos anuncios que pasaron a corredor probable pertenecen a un mismo perfil exacto observado en una página de Yapo. La página mostraba 20 publicaciones, 15 comunas, operaciones de venta y arriendo y tipos de inmueble distintos; no había declaración de propietario ni señales comerciales textuales en sus tarjetas. La enumeración estaba incompleta y no se encontraron duplicados exactos con los campos disponibles. Esta evidencia es media, solo permite `CORREDOR_PROBABLE` y mantiene revisión humana obligatoria.

Se revisaron offline 233 registros que antes eran corredor seguro o probable. Ninguno tenía evidencia de propietario o contradicción suficiente para cambiarlo a dueño; los 14 cambios fueron a `INCIERTO`, nunca a una clase de dueño. Esto mide el comportamiento de las reglas, no la exactitud real frente a una verdad etiquetada.

## Auditoría de perfiles

- 300 registros de entrada; 295 con HTML local válido y reprocesado; 5 anuncios retirados.
- De los 62 inciertos originales, 56 tenían identificador de perfil (51 perfiles únicos); 24 tenían la sección de anuncios inmobiliarios del publicador. En los inciertos restantes, 41 conservaban señales compatibles con propietario que requieren revisión, no prueba de identidad.
- La nueva clasificación dejó 60 perfiles únicos que requieren información adicional, asociados a 70 anuncios; 6 anuncios candidatos no tenían identificador de perfil.
- Entre los perfiles candidatos actuales, 51 ya aparecían en el alcance del análisis vivo previo y 9 surgieron de la revisión offline posterior. Solo 1 perfil único obtuvo una página válida; esa página aportó evidencia a 2 anuncios. En total, 59 de los 60 perfiles candidatos actuales siguen sin verificación viva.
- En la consulta anterior se intentaron 2 solicitudes de perfil. Tras un bloqueo del portal, se omitieron 48 solicitudes posteriores y no se insistió. El límite configurado era 50; la auditoría de perfiles es incompleta. No se sorteó el bloqueo ni se usó una ruta alternativa.
- Los snapshots locales se separan por estado y recencia; solo una observación explícita reciente se presenta como verificación viva. La evidencia en caché se usó para el análisis offline, no para afirmar disponibilidad actual.

## Reglas y cambios implementados

- La diversidad del perfil requiere atribución al identificador exacto, observación de no más de 30 días, al menos tres anuncios distintos, títulos distintos y dos ubicaciones. Duplicados exactos por título normalizado, comuna, operación y tipo se colapsan antes de contar.
- La repetición de señales de corretaje en dos publicaciones distintas del mismo perfil aporta evidencia media y solo puede producir corredor probable con revisión; cantidad de avisos por sí sola no confirma corretaje.
- Se extraen de tarjetas del perfil indicios textuales de declaraciones de propietario, señales comerciales y grupos potencialmente duplicados para mostrarlos como evidencia auditable.
- Los perfiles se priorizan según conflicto de identidad y señales de propietario. La auditoría compara todos los 300 estados, separa el resultado offline de la evidencia viva y reutiliza resultados previos únicamente cuando coinciden el anuncio y su estado anterior.
- El CSV completo conserva evidencia individual y URLs para revisión local. No se publica porque contiene identificadores y enlaces de anuncios.

## Revisión humana y límites

Se preparó una muestra local de 60 anuncios: los 16 cambios, los 5 retirados como controles y una selección determinista por estado de 20 corredores seguros, 8 corredores probables y 11 inciertos sin cambio. La etiqueta humana quedó vacía. El expediente local completo incluye los 300 anuncios y sus evidencias. Las etiquetas independientes permitirán construir después la matriz de confusión; en este corte hay 0 anuncios etiquetados independientemente, por lo que no se informa precisión, recall ni matriz de confusión.

No se afirma que una publicación sea de dueño solo por carecer de señales de corretaje. Tampoco se considera la ausencia de duplicados como confirmada cuando la página del perfil no se pudo enumerar por completo. La comparación mide cambios de reglas sobre los mismos registros, no cambios de mercado ni disponibilidad actual.

## Validación y restricciones

- Suite del scraper: **476 aprobadas, 2 omitidas, 55,08 s**. La suite incluye los 14 casos introducidos en la segunda ronda del PR; el archivo ahora contiene 20 casos parametrizados/individuales tras añadir cobertura para snapshots vencidos, duplicados, señales repetidas, comparación global y priorización.
- `compileall` y `git diff --check`: correctos.
- MongoDB: **0 escrituras**. Mensajes, notificaciones, asignaciones, distribución y despliegues: **0**.
- Solicitudes al portal: limitadas al intento previo descrito arriba; no se hizo otro scraping de publicaciones ni se reintentó tras el bloqueo.
- El PR #220 permanece en borrador.
