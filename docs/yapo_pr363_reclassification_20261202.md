# Informe agregado — PR #363, Yapo PROCASA

Fecha de ejecución: 2026-12-02. Alcance: lote `operational_maipu_casa_uf3000_6000_20261202`.

## Cambios integrados

- Filtro 1 consulta el registro de identidades de corredores en `URLS.broker_identities` en modo de solo lectura.
- Filtro 2 atribuye varias publicaciones inmobiliarias al mismo perfil, admite nombres de una palabra y descarta republicaciones mediante identificadores de inmueble distintos.
- Filtro 3 se mantuvo sin cambios funcionales. El reproceso no habilitó ni ejecutó IA.
- La rama remota recibió cambios posteriores que sustituían el Filtro 3 por reglas V13. Se conservaron fuera de esta integración para respetar la instrucción de no modificar ese filtro; el código final mantiene el comportamiento previo.
- El acceso directo del escritorio ya apunta a este worktree y ejecuta la interfaz local que llama al flujo operativo actualizado.

## Reclasificación offline

Se reprocesaron 651 de 651 publicaciones activas desde HTML local. El lote de origen contiene 669 documentos; los 18 anuncios retirados en el control del piloto no se reprocesaron. No se hicieron solicitudes a Yapo ni a FlashProxy.

| Estado automático | Antes | Después | Cambio |
| --- | ---: | ---: | ---: |
| CORREDOR_SEGURO | 556 | 568 | +12 |
| INCIERTO | 95 | 83 | -12 |

Los 12 cambios fueron de INCIERTO a CORREDOR_SEGURO: 9 por Filtro 1 y 3 por Filtro 2. Entre los nueve del Filtro 1, ocho se apoyaron en el registro de corredores y uno en identidad comercial del publicador.

| Filtro decisivo | Publicaciones | Perfiles distintos |
| --- | ---: | ---: |
| 1 — identidad del publicador | 481 | 86 |
| 2 — múltiples anuncios atribuibles | 87 | 59 |
| 3 — título/descripción | 83 | 78 |

El Filtro 1 registró 350 coincidencias de anuncios con 594 registros activos leídos; se consideraron 223 perfiles y no hubo conflictos reportados. Los otros orígenes decisivos del Filtro 1 fueron 99 coincidencias de catálogo y 32 nombres comerciales confirmados. En 57 casos el detalle de anuncios del perfil fue incompleto.

No se afirma precisión estadística: no existen etiquetas humanas independientes. Se generó una muestra estratificada local de 107 fichas para revisión.

## Calidad documental observada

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

El promedio de `quality_score` fue 90,28. Mide integridad, identidad, disponibilidad y extracción; no representa probabilidad de propietario. En MongoDB quedaron exactamente 83 inciertos con una primera fotografía HTTPS cada uno, y sin fotografías en los demás registros activos. La existencia de un botón no se contabilizó como contacto utilizable.

## Escritura y conciliación de MongoDB

- 651 actualizaciones, 0 inserciones; conteo global de la colección: 6.777 antes y después.
- 651/651 estados automáticos, filtros y versión `yapo-operational-v12-registry-and-ads` conciliados tras lectura posterior.
- Se preservaron 39 decisiones/clasificaciones manuales y 246 fichas con gestiones o asignaciones.
- Los 83 inciertos del clasificador aparecen en el filtro CRM. El selector visible arroja 88 porque también incluye 5 fichas marcadas manualmente como INCIERTO.
- Total de documentos del lote en lectura posterior: 669.
- Tamaño BSON promedio del lote activo: 19.299 bytes; máximo: 34.148 bytes. Tamaño lógico de colección: 98.498.404 bytes; almacenamiento asignado: 109.400.064 bytes.

La actualización local tomó 391,38 s. El reproceso de HTML tomó 720,584 s. Las cifras de tamaño son lecturas posteriores a la escritura.

## Pruebas

- `python -m pytest scrapers/scraper_yapo/tests -q`: **575 aprobadas, 2 omitidas**.
- `python -m pytest tests/test_captacion_yapo_visibility.py -q`: **10 aprobadas**, una advertencia de compatibilidad de Python 3.11.
- Suite oficial amplia (`$env:PYTHONPATH='.;tests'; python -m pytest -c pytest-procasa.ini`): no completó la recolección; falló en 13 módulos ajenos al scraper, incluyendo imports faltantes/incompatibles del chatbot y módulos que requieren `OPENAI_API_KEY` durante la importación. No se configuró una clave ni se hicieron llamadas de IA.

## Límites pendientes

1. Conseguir datos de contacto utilizables por los mecanismos autorizados del portal; hoy la cobertura es 0%, aunque los botones se detectaron.
2. Aumentar la cobertura de dirección (26,73%).
3. Obtener etiquetas humanas independientes para calcular precisión y matriz de confusión. La muestra de 107 fichas es local.
4. Resolver los 13 errores de recolección de la suite amplia en el código/configuración general del proyecto; no se atribuyen al conjunto de pruebas Yapo, que pasó.

No se distribuyeron propiedades, no se enviaron mensajes y no hubo despliegue. No se hicieron llamadas a Yapo, FlashProxy ni IA durante el reproceso.
