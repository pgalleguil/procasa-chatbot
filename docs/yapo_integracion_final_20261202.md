# Integración y auditoría final del scraper Yapo — PROCASA

Fecha: 2 de diciembre de 2026

Base local: `e67013cd2f7d76e0ff96ddc8d8c53816ac059f52` del PR #220.
Integración: [PR #359, panel local](https://github.com/pgalleguil/procasa-chatbot/pull/359) y [PR #360, clasificador por etapas](https://github.com/pgalleguil/procasa-chatbot/pull/360).

Este informe contiene solo cifras agregadas. HTML, fichas, URLs, CSV con identificadores y decisiones individuales permanecen fuera del repositorio, en `%LOCALAPPDATA%\PROCASA\Yapo\`.

## Alcance y seguridad operativa

Se reprocesaron únicamente los **187 HTML locales** del lote Maipú, casas en venta de 3.000–6.000 UF, que ya estaban marcados activos. La extracción original descubrió 669 publicaciones: 187 activas verificadas, 6 retiradas y 476 sin verificar. El HTML guardado se usó para parseo, no como una nueva comprobación de disponibilidad.

En esta etapa:

- Solicitudes a Yapo: **0**; solicitudes a FlashProxy: **0**.
- Escrituras en MongoDB: **0**; lectura de registro de identidad: solo lectura.
- Distribución, asignaciones, mensajes, notificaciones y despliegues: **0**.
- La auditoría local conserva la fecha y el estado de disponibilidad observados en el piloto; no los presenta como una comprobación actual.
- Las 122 fichas conciliadas en la ejecución anterior no se modificaron. Las 64 elegibles que quedaron pendientes no se reintentaron: el clúster había alcanzado su cuota de 512 MB.

El lote original quedó incompleto después de un HTTP 403 del portal: las 476 publicaciones sin verificar no son consideradas retiradas. El scraper **no está habilitado para ejecución masiva** mientras no se restablezca el acceso autorizado y la capacidad de MongoDB.

## Clasificación sobre las mismas 187 publicaciones

| Estado | Antes | Después |
| --- | ---: | ---: |
| Corredor seguro | 146 | 181 |
| Corredor probable | 25 | 0 |
| Dueño probable | 1 | 1 |
| Dueño seguro | 0 | 0 |
| Incierto | 15 | 5 |
| Anuncio retirado | 0 | 0 |
| **Total** | **187** | **187** |

Cambiaron **35** publicaciones: 25 pasaron de `CORREDOR_PROBABLE` a `CORREDOR_SEGURO` por evidencia atribuible de otras publicaciones; 10 pasaron de `INCIERTO` a `CORREDOR_SEGURO` por evidencia de identidad. El estado de dueño probable permaneció en un caso; no se asignó `DUEÑO_SEGURO` sin evidencia independiente suficiente. La regla comercial de multiplicidad puede dar corredor seguro dentro del lote, pero la cantidad de anuncios por sí sola no confirma permanentemente una identidad en el catálogo.

| Filtro decisivo | Publicaciones | Perfiles distintos |
| --- | ---: | ---: |
| 1. Identidad del publicador | 159 | 39 |
| 2. Otras publicaciones atribuibles | 22 | 16 |
| 3. Título, descripción e IA | 6 | 6 |

Se investigaron 61 perfiles. El registro de identidades de Mongo, consultado en solo lectura, coincidió con 92 filas de publicaciones correspondientes a 17 perfiles; no hubo conflictos. Además, hubo 55 coincidencias de filas en el catálogo local y 12 por nombre comercial explícito. En 11 de las 22 publicaciones del segundo filtro faltan metadatos para confirmar que los inmuebles sean distintos, por lo que la evidencia requiere cautela y revisión.

El catálogo local quedó con 1.474 nombres comerciales deduplicados; se incorporaron 197 candidatos de la lista privada UAF al 30/06/2026, únicamente con marcadores comerciales o de entidad jurídica explícitos y sin almacenar RUT. La [página oficial de la UAF](https://www.uaf.cl/es-cl/sujetos-obligados/sector-privado/inscritos-en-la-uaf) identifica esa lista como la publicada el 6 de agosto de 2026.

## IA y datos extraídos

Se utilizó `deepseek-flash` solo en el filtro 3. El reproceso final tardó **117,072 s**; los seis resultados provinieron de caché y no generaron llamadas. En las dos pasadas previas de IA se realizaron 6 llamadas en total: 6.213 tokens de entrada y 865 de salida. El costo estimado acumulado, usando tarifa Flash máxima sin caché, es **USD 0,0029019**; es una estimación de consumo, no una factura. No hubo errores de IA. Referencia: [tarifas oficiales de DeepSeek](https://api-docs.deepseek.com/quick_start/pricing/).

| Campo | Presente | Cobertura |
| --- | ---: | ---: |
| Precio y moneda | 187/187 | 100% |
| Dirección exacta | 62/187 | 33,16% |
| Superficie | 187/187 | 100% |
| Descripción | 187/187 | 100% |
| Fotografías detectadas | 187/187 | 100% |
| Identidad del publicador | 187/187 | 100% |
| Botón de contacto | 187/187 | 100% |
| Dato de contacto utilizable | 0/187 | 0% |
| Enlace al anuncio | 187/187 | 100% |
| Chequeo de disponibilidad almacenado del piloto | 187/187 | 100% |

La calidad documental media fue **90,63/100**. `quality_score` pondera integridad, identidad, disponibilidad almacenada y calidad de extracción; no es una probabilidad de que el publicador sea dueño.

## Tamaño de payload y conciliación

Con los mismos 187 registros locales se serializó el payload previo y posterior a la compactación como BSON, sin conectarse para escribir en MongoDB:

| Medida estimada por documento | Antes | Después |
| --- | ---: | ---: |
| Promedio | 148.103 bytes | 14.662 bytes |
| Mediana | 144.235 bytes | 14.491 bytes |

Reducción promedio: **90,10%**. Es una simulación del payload a persistir; no hubo escritura ni lectura posterior para verificar documentos compactados en el clúster. La ejecución anterior sí registró 122 fichas conciliadas por lectura posterior (20 inserciones y 102 actualizaciones); 64 elegibles permanecen pendientes.

## Revisión humana local

Se generaron:

- Auditoría HTML de las 187 fichas: `%LOCALAPPDATA%\PROCASA\Yapo\offline_reprocess_20261202\yapo_human_audit.html`.
- CSV estratificado: `%LOCALAPPDATA%\PROCASA\Yapo\offline_reprocess_20261202\human_review_stratified.csv`.
- **26 publicaciones únicas** para revisión: 10 del filtro 1, 10 del filtro 2 y las 6 del filtro 3. Estas seis cubren todos los casos de dueño probable o incierto.

No hay etiquetas humanas independientes todavía: precisión y matriz de confusión quedan **sin calcular**. Las decisiones del HTML se guardan en el navegador local y se exportan a CSV; no cambian la clasificación almacenada.

## Interfaz y pruebas

El acceso directo `%USERPROFILE%\Desktop\PROCASA - Scraper Yapo.lnk` conserva la configuración local y ahora abre `web_local`; `launch_local.py` queda como alias compatible sin Tkinter. El servidor se probó solo en loopback (`127.0.0.1:8767`): la página y `app.js` respondieron HTTP 200. No se inició una búsqueda.

| Validación | Resultado |
| --- | --- |
| Suite `scrapers/scraper_yapo/tests` y pruebas compartidas Yapo | 562 aprobadas, 2 omitidas, 1 advertencia en 24,37 s |
| Pruebas heredadas en `scraper/tests`, ejecutadas desde su carpeta | 4 aprobadas |
| `compileall scrapers/scraper_yapo` | Aprobado |
| `git diff --check` con tratamiento de CRLF de Windows | Aprobado |
| `python -m pytest -q` desde la raíz de todo el monorepo | No completó la recolección: 15 errores de importación/configuración; 13 corresponden a módulos ajenos a Yapo y 2 pruebas heredadas requieren ejecutarse desde `scraper/` (allí pasaron las 4 pruebas) |

La única advertencia de la suite Yapo es el aviso de soporte futuro de Python 3.11 emitido por `google.api_core`.

## Resultado

La integración de la interfaz web local y el clasificador por etapas está validada sobre datos guardados. La extracción documental tiene cobertura alta, pero dirección exacta y contacto utilizable siguen siendo brechas. La disponibilidad no se actualizó, no hay etiquetas humanas y el bloqueo del portal dejó 476 publicaciones sin verificar. Por eso, el resultado prepara la siguiente auditoría y **no autoriza aún una ejecución masiva**.
