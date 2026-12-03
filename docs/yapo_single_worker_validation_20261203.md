# PROCASA — Validación de concurrencia conservadora Yapo

Base: commit `3e7764f4`. Se aplicó una configuración temporal de un trabajador de descarga, una solicitud de portal en vuelo y cuatro parsers locales. No se hizo ninguna consulta a Yapo o FlashProxy ni ninguna lectura/escritura de MongoDB: no llegó confirmación de que el acceso autorizado se hubiera restablecido.

## Configuración efectiva

- Descarga: un trabajador por defecto y único valor aceptado por la interfaz local, su API, CLI operativa y motor de búsqueda live.
- Tráfico: `ProxyRequestController` rechaza configuraciones con más de una solicitud en vuelo; `AppConfig` fija el límite en uno incluso si el entorno pide otro valor.
- Procesamiento local: cuatro trabajadores de parsing, independientes de las descargas y sin tráfico al portal.
- Transporte: Playwright de descubrimiento y Requests de fichas/estado usan la misma compuerta en el flujo operativo. Una respuesta 403/429 detiene la compuerta antes de admitir solicitudes posteriores.
- El límite no se aumentará hasta verificar los límites autorizados y completar un canario estable.

## Pruebas

- Suite completa `scrapers/scraper_yapo/tests`: **736 aprobadas, 2 omitidas**.
- Suite focalizada (`python -m pytest`): **117 aprobadas, 2 omitidas** en concurrencia, descarga, UI, operación y denegación.
- Casos simulados: cuatro hilos compitiendo por una sola concesión; HTTP 403 y 429 rechazan los tres trabajadores en espera; ruta Playwright usa el controlador y aborta la siguiente navegación después de 429; Requests conserva la cabecera 403 y detiene el controlador; el downloader por defecto crea un solo trabajador.
- Verificación de separación: la ruta operativa fija cuatro workers locales aunque la descarga quede en uno.
- `python -m compileall -q scrapers/scraper_yapo` y `git diff --check`: correctos.

## Recuperación offline

El loader volvió a validar 176 páginas y el universo original de 3.505 publicaciones: 123 HTML/fichas reutilizables y 3.382 pendientes. Los 123 registros recientes continúan elegibles para reutilización dentro de su ventana de frescura. La huella SHA-256 del checkpoint fue idéntica antes y después de validarlo. La ruta de `--resume` consume el snapshot local y no repite descubrimiento.

## Estado operativo

El código está listo para un canario controlado, pero el acceso actual sigue **sin confirmar**. El siguiente paso de red requiere confirmación del panel/soporte de FlashProxy sobre servicio activo y límites permitidos; al primer 403/429 el proceso se detendrá y conservará JSONL, HTML de respuesta y checkpoint. Esta validación no reanudó las 3.382 fichas ni alteró las 123 ya descargadas.
