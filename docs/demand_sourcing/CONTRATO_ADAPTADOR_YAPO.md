# Contrato local del adaptador Yapo

Versión de contrato: `yapo_local_snapshot_v1`. El adaptador vive en `chatbot/demand_sourcing_local.py`; la interfaz no llama al scraper ni conoce sus módulos internos. Invoca exclusivamente `scraper_yapo/scraping_yapo_proxys_yapo.py`, que ya existe en el repositorio. No hay un segundo scraper.

## Entrada al adaptador

`YapoSearchContract` serializable:

| Campo | Tipo/uso |
| --- | --- |
| `request_id` | Identificador local de demanda |
| `region`, `communes` | Territorio solicitado; el route conocido actualmente cubre RM y consulta la región completa |
| `operation` | `venta` o `arriendo` |
| `property_types` | Tipos normalizados; postfiltro local |
| `minimum_price`, `maximum_price`, `currency` | Presupuesto en CLP o UF; postfiltro local |
| `bedrooms`, `bathrooms`, `parking`, `minimum_surface_m2` | Requisitos; postfiltro local |
| `maximum_results`, `maximum_pages`, `maximum_seconds` | Límites locales: hasta 30 anuncios, 2 páginas y 1–1800 segundos |
| `scrape_job_id` | Identificador persistente del trabajo |
| `force` | Evita reutilizar una cobertura en esta consulta |
| `source_filters` | Debe ser únicamente `yapo` |

La forma CLI usada actualmente es `--base-url <ruta observada> --discover --local-only --no-mongo --max-pages N --max-urls N --target-new N --local-output <snapshot nuevo>`. El proceso está limitado por tiempo y puede terminarse con seguridad. El output se crea en una ruta nueva y nunca sobrescribe un snapshot previo. No se construyen query parameters ni filtros de URL supuestos.

## Matriz de filtros soportados

| Filtro | Portal directo observado | Motor local |
| --- | --- | --- |
| Región Metropolitana y operación/categoría | Ruta de entrada existente; el route trae la RM completa | Confirmar operación y región |
| Comunas | No confirmado como filtro del portal en el entrypoint actual | Coincidencia estricta de comuna |
| Tipo | Las rutas separan apartamentos/casas solo en las categorías observadas; el adaptador exige ruta compatible, pero declara el tipo como filtro local | Coincidencia estricta de tipo |
| Precio y moneda | No confirmado | Comparar moneda idéntica o conversión explícita con fecha/fuente |
| Dormitorios/baños/estacionamientos/superficie | No confirmado | Comparar mínimos y descartar excesos/incompatibilidades |
| Clasificación del anunciante | No confirmada como filtro directo | Clasificación conservadora con evidencia; `INCIERTO` no se transforma en dueño |
| Vigencia | No determinada por el listado/código HTTP del scraper | Verificador separado: identidad y contenido del detalle, precio y estado |

El número de páginas devueltas actualmente está limitado por configuración, pero el scraper no informa que alcanzó el final de resultados, el total disponible ni que la paginación es exhaustiva. Por eso el adaptador no puede crear cobertura `COMPLETED`; marca el segmento `PARTIAL` y no usa un resultado vacío como evidencia de ausencia.

## Salida normalizada

La salida es un snapshot JSON `yapo_local_snapshot_v1` con `mode="local_only"`, `source_portal="yapo"`, `request_scope`, `results[]` y fecha de generación. Campos de cada anuncio:

```json
{
  "portal": "yapo",
  "listing_id": "<ID original observado>",
  "url": "https://www.yapo.cl/<ID>",
  "canonical_url": "https://www.yapo.cl/<ID>",
  "title": "<título publicado>",
  "description": "<texto público sanitizado>",
  "operacion": "venta | arriendo | desconocida",
  "tipo_propiedad": "<tipo observado o null>",
  "region": "<si el detalle la informa>",
  "comuna": "<si el detalle la informa>",
  "sector": null,
  "precio_original_num": 150000000,
  "precio_moneda_original": "CLP | UF | desconocida",
  "precio_raw": "$ 150.000.000",
  "dormitorios": null,
  "banos": null,
  "estacionamientos": null,
  "m2_construidos": null,
  "m2_totales": null,
  "gastos_comunes": null,
  "image_urls": [],
  "fecha_publicacion": null,
  "processed_at": "<fecha de extracción>",
  "last_verified_at": null,
  "classification_state": "INCIERTO",
  "classification_evidence": [],
  "html_validation_status": "OK | otro valor del parser",
  "html_validation_evidence": "<evidencia del parser>",
  "scrape_stage": "parsed",
  "scraper_version": "<versión del parser>",
  "publication_state": "PENDING"
}
```

Este ejemplo es un esquema, no un anuncio. El normalizador deja desconocidos como null/vacío, sanitiza texto público y permite solo URL canónica HTTPS de Yapo con ID coincidente. `html_validation_status=OK` acredita que el parser extrajo una ficha, no que el aviso siga vigente. No incorpora datos privados del anunciante.

El modo `--local-only` del scraper actual deshabilita su clasificación de vendedor y su proyección local no entrega el objeto `classification`; por diseño, esos resultados se guardan como `INCIERTO`. Hasta que la rama dedicada entregue estado y evidencia públicos sin datos personales, este motor no podrá generar oportunidades nuevas de dueño para esos anuncios. No se reemplaza con una regla “sin señales de corredor = dueño”.

Los valores de vigencia local (`CURRENT`, `EXPIRED`, `REMOVED`, `LINK_MODIFIED`, `BLOCKED`, `CONNECTION_ERROR`, `PORTAL_ERROR`, `PENDING`) y de precio (`PRICE_MATCH`, `PRICE_CHANGED`, `PRICE_UNREADABLE`, `UNKNOWN_CURRENCY`) provienen del verificador, no del scraper. Promoción al catálogo operativo exige `CURRENT` o `LINK_MODIFIED`, identidad y datos comerciales suficientes. Todas las clasificaciones de anunciante se conservan si pasan esos controles: dueño/corredor/incierto ordena y permite filtrar, no veta una propiedad válida. Aun así, “vigente” es la observación de la página pública; no confirma disponibilidad comercial con el propietario. Las oportunidades locales de captación son separadas y requieren evidencia de particular.

## Ingestión e idempotencia

- Clave canónica: `external:yapo:<listing_id>` y URL sin tracking.
- Un ID con URL discordante se rechaza; una URL canónica ya asignada a otro ID crea conflicto de identidad y no se fusiona.
- Alias y cambios de precio se registran en `external_properties` y `external_price_history`.
- Cada fila nueva queda pendiente; no entra al motor semántico hasta verificación.
- Un anuncio repetido con hash idéntico solo actualiza `last_seen_at`; no genera embedding ni evento de precio duplicado.
- La caché de embedding persistente existente es la autoridad; se recalcula solo si cambia el texto indexable y la clave de caché lo requiere.

## Puerta de certificación pendiente

El archivo local `yapo_scraper_certification.json` debe tener `state="CERTIFIED"`, `pagination_complete=true`, `filters_verified=true`, `deduplication_reliable=true`, `removed_ads_excluded=true`, `detail_errors=0`, una muestra manual no vacía (`owner_audit_sample>0`) y `owner_precision>=0.95`. La evidencia debe ser reproducible e incluir además rutas/filtros, identidad/URL canónica, detalle frente a página genérica, eliminados/expirados frente a bloqueo/error, precio/moneda, fotos/campos ausentes y respeto de límites. El adaptador permanece deshabilitado si falta el archivo o falla un control.

No realizar una extracción real hasta superar esa puerta. Las pruebas actuales usan snapshots fixtures y simulaciones locales; no demuestran vigencia de anuncios del portal.
