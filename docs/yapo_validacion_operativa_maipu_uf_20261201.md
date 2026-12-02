# Validación operativa Yapo — Maipú, casas en venta, 3.000–6.000 UF

**Fecha de ejecución:** 1 de diciembre de 2026 (America/Santiago)

**PR:** [#220](https://github.com/pgalleguil/procasa-chatbot/pull/220), mantener en borrador

**Base validada:** `b14fc6c29ec8274ca9a0df2cee8b16fe3da5d2b8`
**Veredicto:** validación parcial; no habilita almacenamiento operativo ni una ejecución masiva.

## Alcance y salvaguardas

Se ejecutó el comando operativo pedido en modo `--dry-run`, con FlashProxy configurado, filtros UF y sin cuotas artificiales de páginas, publicaciones ni candidatos. El destino configurado fue `URLS.propiedades_captacion`, esquema `yapo_propiedades_v1`. MongoDB se consultó solo para deduplicación y para historial de perfiles.

No se obtuvieron teléfonos ni se revelaron contactos. No hubo escrituras en MongoDB, asignaciones, distribución, mensajes, notificaciones, llamadas de DeepSeek ni despliegue.

## Resultado de búsqueda y disponibilidad

| Métrica | Resultado |
|---|---:|
| Páginas visitadas / completas | 34 / 34 |
| Fin de paginación | Confirmado por `explicit_total_pages_reached` |
| Anuncios descubiertos / únicos | 665 / 665 |
| Duplicados por ID / URL canónica | 0 / 0 |
| Existentes en MongoDB / nuevos | 543 / 122 |
| Fichas consultadas antes del bloqueo | 129 |
| Disponibles / retiradas confirmadas | 125 / 4 |
| Sin disponibilidad verificable | 536 |
| Cambios de enlace observados | 0 |
| Duración | 1.264,9 s (21 min 4,9 s) |

El sitio devolvió `YAPO_BLOCKED: HTTP 403` durante la consulta de fichas. El scraper detuvo las consultas en ese punto y marcó las restantes como no verificadas. No se reintentó el portal. La paginación terminó, pero el lote de detalles no.

## Filtros y clasificación observada

De los 665 anuncios, 124 pasaron los filtros del detalle y uno quedó fuera de filtro; cuatro fueron confirmados como retirados. Entre las 125 fichas activas procesadas, las 125 quedaron como `CORREDOR_SEGURO` por la regla de multiplicidad de publicaciones del anunciante. No se obtuvo una clasificación de propietario en la porción procesada. Los 536 anuncios pendientes **no** se contabilizan como `INCIERTO`: carecen de verificación y clasificación final.

La regla observó 44 perfiles en el historial de MongoDB en modo lectura; 40 tuvieron historial coincidente. La distribución por profundidad para las fichas verificadas fue:

| Profundidad | Corredor seguro | Retirado confirmado | Sin verificar |
|---|---:|---:|---:|
| Primeras páginas (1–2) | 39 | 1 | 0 |
| Intermedias (3–5) | 58 | 2 | 0 |
| Profundas (6+) | 28 | 1 | 536 |

No hay etiquetas humanas independientes; por lo tanto, no se estima precisión ni matriz de confusión. La clasificación anterior cubre solo 125 de 665 anuncios.

## Datos extraídos

Cobertura en las 125 fichas activas que sí se procesaron:

| Campo | Disponible |
|---|---:|
| Título | 125/125 (100%) |
| Precio y moneda | 125/125 (100%) |
| Dirección exacta | 36/125 (28,8%) |
| Superficie | 124/125 (99,2%) |
| Descripción | 125/125 (100%) |
| Fotografías | 125/125 (100%) |
| Enlace | 125/125 (100%) |
| Botón/formulario de contacto | 125/125 (100%) |
| Datos de contacto utilizables obtenidos | 0/125 (0%); no se intentó revelar teléfonos |

El campo de fecha de publicación exacta quedó disponible en **0/665 (0%)**. No se sustituyó por la fecha de extracción ni por la de actualización. Una inspección offline determinista de 25 HTML de detalle encontró cero candidatos de fecha de publicación y cero claves `datePosted`, `datePublished` o equivalentes; el escaneo local de los HTML de búsqueda tampoco encontró esos campos. En la misma muestra, 25/25 fechas de actualización se reprocesaron sin diferencias y su valor bruto estaba presente en el HTML. En las 125 fichas activas, 123 fechas de actualización fueron exactas y 2 no se pudieron normalizar.

La UF se obtuvo desde el SII: **$41.446,78 CLP**, con fecha **2026-12-01** y fuente oficial `sii.cl/valores_y_fechas/uf/uf2026.htm`.

## Puntaje documental y QA

Se cambió `quality_score` a v2 para asignar cinco puntos de extracción a una fecha de publicación exacta. El puntaje sigue midiendo calidad documental y no probabilidad de propietario. En los mismos 125 registros, el promedio cambió de **94,82 (v1)** a **90,54 (v2, reprocesado offline)**.

QA terminó en **`FAILED_QA`**, de forma esperada: 536 registros quedaron sin clasificar por el bloqueo y hubo un error crítico de consulta. El promedio v2 de 90,54 supera el umbral documental de 75 para las fichas puntuables, pero no compensa la falta de cobertura y verificación del lote.

La compuerta de persistencia no pasó. Se conciliaron 124 candidatos, 4 retirados, 1 fuera de filtro y 536 pendientes (total 665). MongoDB recibió **0 escrituras**; tampoco se ejecutó una pasada operativa de almacenamiento.

## Pruebas

- Suite Yapo y regresiones de Mongo/CRM/asignación: **616 passed, 2 skipped, 1 warning** (23,04 s).
- `compileall`: pasó.
- `git diff --check`: pasó.

## Cambios incluidos

- Escritura diferida hasta completar paginación, filtros, deduplicación, extracción, disponibilidad, historial de perfiles, UF oficial y QA.
- Coincidencia de identidad Yapo por ID con alcance de portal y variantes de URL, incluyendo registros legados.
- Protección de decisiones manuales y datos de gestión/CRM; conservación de fechas válidas cuando el nuevo HTML no aporta una fecha.
- Fechas de publicación, actualización y extracción separadas; sin fechas inventadas.
- `quality_score` v2 documenta el peso de publicación exacta y permanece independiente del clasificador.
- El bloqueo del portal se redujo a una etiqueta de estado HTTP segura en el resumen para futuras ejecuciones.

**Criterio para reanudar:** una nueva ejecución real solo podrá persistir cuando un dry-run complete los detalles sin bloqueo, pase QA y concilie todos los anuncios. Este informe no declara el lote completo ni listo para una carga masiva.
