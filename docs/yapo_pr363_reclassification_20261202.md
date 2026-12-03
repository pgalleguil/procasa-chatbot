# Informe agregado — Integración V13 Yapo PROCASA

Fecha: 2026-12-02. Lote: `operational_maipu_casa_uf3000_6000_20261202`.

## Integración

- Filtro 1 conserva la consulta directa y de solo lectura a `URLS.broker_identities`.
- Filtro 2 conserva la atribución de múltiples publicaciones inmobiliarias del mismo perfil, incluidos publicadores con nombres de una palabra y descarte de republicaciones.
- Filtro 3 V13 usa reglas deterministas y marcas comerciales activas de fuentes públicas del registro MongoDB. Las coincidencias se buscan en títulos y descripciones y deben tener atribución comercial; no se usan menciones ambiguas como prueba.
- El consumo de API de IA está desactivado en el flujo operativo y en el reproceso offline. La ejecución registró cero llamadas, lecturas de caché o costo.
- El acceso directo del escritorio lanza `scrapers.scraper_yapo.web_local` desde este worktree, por lo que ejecuta esta versión.

## Reclasificación V12 → V13

Se volvieron a analizar **651/651 publicaciones activas** usando exclusivamente los HTML locales. No hubo consultas a Yapo ni a FlashProxy. La disponibilidad ACTIVO y su hora se heredaron del control previo; no se hizo una comprobación en vivo.

| Estado automático | V12 anterior | V13 nuevo | Transición |
| --- | ---: | ---: | --- |
| CORREDOR_SEGURO | 568 | 568 | 568 permanecen |
| INCIERTO | 83 | 74 | 74 permanecen; 9 pasan a DUEÑO_PROBABLE |
| DUEÑO_PROBABLE | 0 | 9 | +9 desde INCIERTO |

Los 9 cambios se atribuyeron a declaraciones explícitas de venta propia: 8 señales `OWNER_SALE_BY_OWNER` y 1 `OWNER_SUBJECT_SELLS`, sin contradicciones registradas.

| Filtro decisivo | Anuncios | Perfiles distintos | Resultado V13 |
| --- | ---: | ---: | --- |
| 1 — identidad del publicador | 481 | 86 | 481 CORREDOR_SEGURO |
| 2 — varios anuncios atribuibles | 87 | 59 | 87 CORREDOR_SEGURO |
| 3 — reglas de texto y marcas | 83 | 78 | 9 DUEÑO_PROBABLE; 74 INCIERTO |

En el registro se leyeron 594 identidades nacionales activas. Se evaluaron 223 perfiles y hubo 350 coincidencias de anuncios con identidades registradas, sin conflictos. El Filtro 1 también contó 99 coincidencias de catálogo y 32 nombres comerciales confirmados. En 57 perfiles la metadata de otros anuncios fue incompleta.

No hay etiquetas humanas independientes, por lo que no se afirma precisión ni matriz de confusión. Se generó una muestra estratificada local de 107 fichas.

## Calidad documental

| Campo | Cobertura |
| --- | ---: |
| Precio y moneda | 651/651 (100%) |
| Dirección | 174/651 (26,73%) |
| Superficie | 619/651 (95,08%) |
| Descripción | 651/651 (100%) |
| Fotografías detectadas en HTML | 651/651 (100%) |
| Identidad del publicador | 651/651 (100%) |
| Botón de contacto | 651/651 (100%) |
| Datos de contacto utilizables | 0/651 (0%) |
| Enlace de publicación | 651/651 (100%) |

El `quality_score` promedio V13 fue **89,63**. Mide integridad, identidad, disponibilidad y extracción; no representa probabilidad de propietario. Los botones de contacto no se contaron como datos utilizables.

## Actualización y conciliación MongoDB

- 651 actualizaciones, 0 inserciones; 651/651 documentos leídos de vuelta y 0 IDs duplicados en el lote.
- El snapshot automático quedó en V13 para 651/651; los estados, filtros y versión coincidieron en 651/651.
- Se preservaron exactamente las 39 clasificaciones/manuales auditadas y los filtros/evidencia asociados; también las gestiones y asignaciones de 246/246 fichas.
- Estado automático: 568 CORREDOR_SEGURO, 74 INCIERTO, 9 DUEÑO_PROBABLE.
- Estado visible en CRM, conservando decisiones manuales: 551 CORREDOR_SEGURO, 77 INCIERTO, 14 DUEÑO_PROBABLE y 9 CORREDOR_PROBABLE. El filtro CRM de INCIERTO devuelve 77.
- El lote conserva 669 documentos y el total de la colección permanece en 6.777.

Se alineó el almacenamiento de fotografías con el estado visible en CRM: se añadieron 5 primeras fotos HTTPS a fichas visibles INCIERTO y se retiraron 2 de fichas con decisión manual visible distinta. La lectura posterior confirma **77/77 inciertos con una primera foto HTTPS**, cero fotos en los demás estados visibles y ninguna ficha con más de una foto. No se modificaron las clasificaciones manuales al aplicar este ajuste.

El respaldo previo a V13 permanece local: `yapo_651_pre_v13_20261202T235153Z.ndjson` (13.115.668 bytes). Los HTML, JSON por anuncio, auditoría y muestra humana permanecen exclusivamente en el computador.

Tiempos medidos: reproceso offline **568,645 s**; actualización/clasificación MongoDB **347,921 s**; corrección de fotos **5,94 s**.

## Pruebas

- Suite Yapo: **602 aprobadas, 2 omitidas**.
- Visibilidad CRM: **10 aprobadas**, con una advertencia de compatibilidad de Python 3.11.
- La suite amplia del proyecto había fallado en recolección en 13 módulos ajenos al scraper (imports incompatibles y módulos que requieren `OPENAI_API_KEY`). Las suites del scraper y visibilidad CRM sí pasaron; no se configuraron claves ni se realizaron llamadas de IA.

## Pendientes conocidos

1. Obtener contactos utilizables mediante mecanismos autorizados; cobertura actual 0%.
2. Mejorar la extracción de direcciones; cobertura actual 26,73%.
3. Revisar humanamente la muestra local antes de estimar precisión del clasificador.
4. Actualizar disponibilidad solo en una ejecución futura autorizada; esta reclasificación no consultó el portal.

No se distribuyeron propiedades, no se enviaron mensajes y no hubo despliegue.
