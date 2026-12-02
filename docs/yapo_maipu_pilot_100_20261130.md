# Auditoría piloto Yapo Maipú — 30-11-2026

## Alcance y ejecución

- Búsqueda real: casas en venta en Maipú, Región Metropolitana, entre 3.000 y 6.000 UF.
- Límite de muestra: 100 publicaciones. Se recorrieron 34 páginas; la búsqueda mostró 667 enlaces y el detalle se procesó solo para la muestra de 100.
- 100/100 publicaciones aparecieron en la búsqueda live. La deduplicación de solo lectura encontró 88 ya presentes en MongoDB y 12 nuevas; MongoDB no recibió escrituras.
- 96 páginas de detalle pasaron validación y 4 fueron identificadas como `AD_REMOVED`; quedaron sin reintento (`scrape_stage=ad_removed`). No hubo descargas que requirieran `needs_rescrape`.
- Playwright con Chrome headless y FlashProxy completó la paginación. La corrida live tardó 570,134 s (9 min 30 s); procesó 295 solicitudes proxy, 101 respuestas desde caché y 33 descargas exitosas.
- La relectura offline de los 96 HTML válidos tardó 27,462 s. El recálculo del filtro con UF fresca tardó 0,007 s. Esta etapa no hizo solicitudes nuevas.

## Cobertura observada

Porcentaje sobre las 100 publicaciones; los cuatro anuncios eliminados permanecen en el denominador.

| Campo | Cobertura |
|---|---:|
| Precio y moneda | 96% |
| Región | 96% |
| Tipo de propiedad | 96% |
| Comuna confirmada en el detalle | 96% |
| Superficie | 94% |
| Descripción completa | 96% |
| Fotografías | 96% |
| Identidad del contacto | 95% |
| Algún canal de contacto | 96% |
| Teléfono disponible | 96% |
| WhatsApp disponible | 96% |
| Formulario de contacto | 72% |
| Correo disponible | 0% |
| Dirección exacta de calle | 29% |
| Enlace de publicación | 100% |
| Motivo y evidencia de clasificación | 100% |

Se encontraron 37 precios nativos en UF y 59 en CLP. Los 96 precios válidos quedaron dentro del filtro de 3.000–6.000 UF al recalcular con $40.820,31 por UF para el 30-11-2026, valor publicado por el [SII](https://www.sii.cl/valores_y_fechas/uf/uf2026.htm). La fecha de UF configurada localmente estaba obsoleta; el recálculo se aplicó solo a los archivos del piloto. No se modificó `.env`.

La cobertura de dirección exacta es baja porque varias publicaciones no exponen calle y número; el scraper conserva ese dato como ausente en vez de inferirlo desde la comuna. Los HTML de detalle reutilizados desde caché no permiten afirmar disponibilidad actual: las 100 filas mantienen `availability_status=NO_VERIFICADO`, aunque las 100 estaban presentes en la página de resultados live.

## Clasificador propietario/corredor

| Resultado | Publicaciones |
|---|---:|
| `CORREDOR_SEGURO` | 72 |
| `CORREDOR_PROBABLE` | 18 |
| `INCIERTO` | 6 |
| `AD_REMOVED` | 4 |

Los 90 resultados de corredor tienen evidencia adjunta; los 72 marcados como seguros contienen al menos una señal de fuerza alta. Dos avisos con tipo de anunciante “Propietario” quedaron como `INCIERTO`, sin confirmar dueño. Hubo señales de parentesco o representación en 45 avisos y 83 de los 96 con detalle requieren revisión manual. No se encontraron contradicciones registradas.

La precisión propietario/corredor no se puede cuantificar todavía: cero publicaciones recibieron etiquetas humanas independientes y las confianzas no son probabilidades calibradas. La cobertura de evidencia no equivale a precisión. No hay candidatos listos para asignación automática.

## QA y decisión

Las reglas medibles pasan: motivo y evidencia 100%, descripción 96% (mínimo 90%), región 96% (mínimo 95%), tipo de propiedad 96% (mínimo 95%), cero documentos sin clasificación y cero errores críticos. Los cuatro `AD_REMOVED` se contabilizan como eventos esperados, no como errores críticos.

**Veredicto: `FAILED_QA`; no certificar todavía la corrida masiva.** El motor de esta rama no calcula `quality_score`, por lo que no se pudo comprobar el promedio mínimo de 75. Además, la disponibilidad actual de los detalles sigue sin verificar y la precisión del clasificador aún no tiene adjudicación humana. La dirección exacta solo se encontró en 29% de la muestra y debe tratarse según el requisito comercial de PROCASA.

Durante el piloto: 0 escrituras MongoDB, 0 asignaciones, 0 distribuciones, 0 notificaciones y 0 llamadas a DeepSeek. Las filas completas del lote permanecen en la carpeta local de auditoría; solo este resumen agregado se incorpora al repositorio.
