# PROCASA — Seguimiento técnico del HTTP 403 de Yapo

Fecha: 3 de diciembre de 2026. Este apéndice amplía el informe local de causa raíz; no repite ni reemplaza la investigación previa. No se consultó Yapo, MongoDB ni se reanudó el lote.

## Evidencia y límites de atribución

- La respuesta archivada tiene título `Just a moment...`, referencias a Cloudflare y la ruta `/cdn-cgi/challenge-platform/`, junto con contenido de Yapo. Es evidencia fuerte de una página de desafío de Cloudflare.
- El archivo histórico no tiene cabeceras de respuesta. No se puede demostrar qué componente emitió el 403 ni si FlashProxy lo generó, lo reescribió o retransmitió el estado de origen. Tampoco hay `CF-Ray`, `cf-mitigated`, `Server` o `Via` históricos.
- El error ocurrió el 3 de diciembre a las 08:56:41 America/Santiago (11:56:41 UTC), en la fase de descarga de fichas, después de terminar las 176 páginas de descubrimiento. El lote ya tenía 3.505 URLs únicas; 123 fichas activas con HTML reciente; quedaban 3.382 sin verificación vigente.
- El resumen viejo contiene `proxy_requests=1.699` y `request_attempts=1.700`, incluido el 403. Los registros de transición conservan 1.576 URLs observadas del navegador (351 POST de analítica ClickHouse y 1.225 otros POST de Yapo), con tope de diez por transición. Estos valores no equivalen a telemetría del proveedor: no tenían ID de proveedor, duración ni resultado upstream y la captura del navegador estaba truncada. No es posible afirmar el total facturado ni conciliar por fase las solicitudes efectivamente recibidas por FlashProxy.
- El resumen registra 123 comprobaciones de disponibilidad, todas derivadas de una descarga fresca de detalle; no hubo una segunda solicitud de disponibilidad para esas 123 fichas. El downloader guardó 123 fichas exitosas y una respuesta denegada. Para descubrimiento, el único conteo completo y confiable del artefacto es 176 páginas completadas; las llamadas auxiliares del navegador no se pueden reconstruir exactamente. Las 351 llamadas de analítica parecen no ser contenido, pero no se bloquearon sin evidencia de que el portal pueda funcionar correctamente sin ellas.
- El HTML permite atribuir el tipo de respuesta a un desafío Cloudflare con alta confianza, pero no probar su emisor técnico ni que cuota, límite de concurrencia, autenticación o el cliente HTTP lo causaran. La prueba externa previa de proxy a `example.com` solo mostró una conexión autenticada en ese momento posterior; no acredita el estado del servicio durante el incidente.

## FlashProxy: datos pendientes

La documentación pública consultada presenta formatos Residential en `adam.flashproxy.io` por HTTP 8080/SOCKS5 1080 y Unlimited en `beta.flashproxy.io` por 30/31; no documenta el endpoint local `lite.flashproxy.io:6969`. El endpoint no basta para inferir el producto o el límite contratado. El endpoint documentado de balance requiere Bearer API key; no hay clave ni integración de panel disponible localmente. Las páginas consultadas tampoco establecen una concurrencia permitida para esta cuenta. [Residential Proxies](https://reseller-docs.flashproxy.io/residential-proxies), [Unlimited Proxies](https://reseller-docs.flashproxy.io/unlimited-proxies), [Get balance](https://reseller-docs.flashproxy.io/reseller/get-balance).

Para cerrar la causa con FlashProxy, solicitar en el panel o a soporte, sin compartir secretos por chat:

1. Tipo/nombre del plan y protocolo/endpoint asociado a la subcuenta, con usuario parcialmente oculto.
2. Cuota inicial, consumo y saldo a las 08:56 hora de Chile del 3 de diciembre; además, los bytes facturados para esa ventana.
3. Límites contratados de solicitudes por segundo y concurrencia.
4. Registro entre 08:56:35 y 08:56:50 Chile (11:56:35–11:56:50 UTC), buscando 08:56:41: ID de petición, status upstream y status del proxy, duración, bytes, concurrencia vigente, motivo de rechazo, y cabeceras `Server`, `CF-Ray`, `cf-mitigated`, `Via` y `Retry-After` si fueron capturadas.
5. Confirmación explícita de si el 403 fue creado por FlashProxy o recibido desde Yapo/Cloudflare.

La API pública documentada de balance requiere una API key Bearer. No se debe enviar esa clave ni las credenciales del proxy por este chat.

## Revisión y correcciones adicionales

- Se comparó el [PR #366](https://github.com/pgalleguil/procasa-chatbot/pull/366) con el worktree local, sin integrarlo automáticamente. Ya existían el controlador común, pausa global, sesión por trabajador, limpieza y diagnósticos básicos. La cabecera `cf-mitigated` faltaba en la allowlist local; ahora queda en eventos y sidecar junto con el tipo de contenido. Las demás mejoras compatibles del PR ya estaban representadas localmente y se conservó la arquitectura local.
- La detección de HTTP 200 podía omitir un interstitial corto porque el validador descartaba primero HTML de menos de 200 caracteres normalizados. La detección de señales claras de bloqueo ahora ocurre antes de ese umbral; una página normal del portal que solo referencia el script de Cloudflare y contiene evidencia del aviso sigue sin clasificarse como desafío.
- El callback Playwright detiene el controlador sincrónicamente cuando llegan status/cabeceras de denegación. Así ninguna nueva ruta puede adquirir un permiso luego de detectar esa respuesta. La respuesta se termina de registrar de forma asíncrona para evitar bloquear el loop de Playwright.
- El cierre del navegador ahora libera explícitamente cualquier permiso pendiente, incluso si no llega `requestfailed`. Las cancelaciones de espera async tienen prueba de limpieza y no bloquean el loop de navegador.
- Se cerraron las rutas de red directa de utilidades legacy que no tenían el controlador, incluida la descarga de imágenes para OCR. La extracción de teléfono por HTTP/Playwright queda bloqueada hasta migrar su adaptador sync al controlador compartido; el envío de formularios generados queda desactivado. El flujo activo del acceso directo sigue siendo `run_operational_search`.
- La auditoría offline validó los artefactos originales: 176 páginas del checkpoint, 3.505 IDs finales únicos, 123 registros recientes reutilizables y 3.382 pendientes. Detectó una discrepancia de ID en un registro contra su URL terminal. Se corrige al cargar el snapshot y la continuación añade una marca `supersedes_listing_id` al checkpoint, sin reescribir ni eliminar el historial original.
- El modo de recuperación valida alcance, manifiesto, resumen completo, páginas, URLs y universo del checkpoint antes del procesamiento. Reusa las páginas descubiertas y empieza por los registros de fichas; no vuelve a ejecutar las 176 páginas de descubrimiento. La prueba de integración es offline y verifica que no se invoque el descubridor.

## Rendimiento y límites operativos

Al intervalo conservador ya configurado de 5 segundos por inicio y concurrencia 1, 3.382 solicitudes frescas requieren como mínimo 16.910 segundos: 4 h 41 min 50 s, sin contar latencia, procesamiento ni pausas. Se elimina legítimamente el redescubrimiento de 176 páginas y se reutilizan las 123 fichas que aún estén dentro de la ventana de frescura. La disponibilidad actual de cada publicación pendiente requiere una consulta actual; reutilizar HTML antiguo sirve para parsing, no para declarar disponibilidad vigente. No se aumentó la frecuencia y no se bloqueó ninguna llamada del portal sin validar que sea prescindible.

La próxima recuperación está técnicamente preparada mediante replay del checkpoint. Sigue bloqueada para operación hasta recibir confirmación del proveedor de que el acceso está permitido y conocer los límites vigentes; luego debe comenzar con una prueba operativa controlada, detenida globalmente ante cualquier denegación.

## Validación de esta revisión

- Suite completa `scrapers/scraper_yapo/tests`: **730 passed, 2 skipped**.
- `python -m compileall -q scrapers/scraper_yapo`: correcto; `git diff --check` también pasó al indicar a Git que los CRLF existentes son finales de línea.
- Además se ejecutó `tests/test_post_scrape_distribution.py`: dos casos no pudieron leer `scraper_toctoc/run_toctoc.py` y `scraper_toctoc/run_toctoc_incremental.py`, archivos que no existen en este checkout. No dependen del scraper Yapo y no se modificaron.
- El HTML histórico 403 se validó offline como `BLOCKED`; conserva el título de desafío y el marcador Cloudflare.
- El loader offline volvió a validar los 3.505 registros y los 176 páginas sin consultas remotas ni escrituras. No hubo scraping, solicitudes a FlashProxy/Yapo ni escrituras en MongoDB.
