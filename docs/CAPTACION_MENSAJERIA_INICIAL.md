# Mensajería inicial de captación (fase de previsualización)

Página privada para supervisión: /captacion/mensajeria-inicial.
Endpoint GET: /api/captacion/campana-inicial/preview. No llama al proveedor ni
escribe en Mongo. El límite de 5 es por ejecutivo activo y fecha de Santiago,
descontando reservas anteriores (incluyendo resultados inciertos).

La preselección exige estado NUEVO, venta, teléfono guardado/consistente,
membresía explícita activa, ausencia de gestiones históricas e intentos, ausencia
de mensajes/hilos de Captaciones o conflictos con Leads, y un teléfono único
en la cartera. La vista distingue los preliminares de los listos para revisión.
La vigencia debe ser ACTIVO con verificación reciente según la política de
distribución; la clasificación debe ser DUENO probable/seguro sin veto.

**La publicación de un teléfono no constituye autorización para recibir
marketing por WhatsApp.** El modelo de autorización separado exige teléfono
canónico, ficha, alcance PROCASA_CAPTACION_INITIAL_WHATSAPP, canal WHATSAPP,
otorgamiento, evidencia revisada y ausencia de revocación/expiración. No existe
un endpoint público que cree autorizaciones. Los registros faltantes bloquean.

Se prepara el adaptador interno dispatch_approved, no conectado a scheduler
ni a una ruta de envío, con bandera PROCASA_CAPTACION_INITIAL_SEND_ENABLED
apagada por defecto. Requiere lote APPROVED vigente de un supervisor activo,
lista exacta de fichas, ciclos, hash del teléfono y del texto, y autorización
documentada de cada propietario. El envío usa la integración existente de
captacion_whatsapp, incluida la identidad del emisor y el historial inbound,
no una segunda integración. Dentro del bloqueo de envío se repiten las
comprobaciones de asignación, permiso, aprobación, historial y hora hábil.

La reserva atómica usa _id único por teléfono global e índice compuesto único
por ejecutivo, fecha y slot (1..5). Una reserva incierta no se libera ni reintenta
automáticamente. La aceptación del proveedor conserva la semántica existente
de gestión intentada, no prueba entrega o lectura.

Antes de activar un scheduler hace falta validar los permisos de contacto,
aprobar el texto exacto y los destinatarios, y comprobar el recorrido de
recepción en el piloto autorizado. Las pruebas actuales usan únicamente
fixtures sintéticos y un proveedor simulado. Los contactos que no aparecen
en el historial CRM por gestión externa no pueden certificarse como nuevos.

## Puente del scraper Yapo (deshabilitado por defecto)

El scraper genera un manifiesto `DRAFT_NOT_APPROVED` con fecha Santiago,
`limit` (1–5), `start`, `end`, `interval` (30–3600 s), la lista ordenada de
items con propiedad, ejecutivo, hash del teléfono, ciclo, texto y hash del
texto, y SHA256 del JSON canónico. Un supervisor autenticado puede revisar el
manifiesto desde el flujo interno autorizado y aprobarlo solo tras verificar nuevamente
el consentimiento, vigencia, clasificación, asignación, historial CRM y
historial disponible de la API. No se utiliza el número de la oficina. La
aprobación se limita a un lote por día y emite un token de alcance exclusivo
al lote que caduca a la hora de término. No se guarda el token en claro en
MongoDB. El token no es el consentimiento del propietario.

El puente `POST /api/captacion/campana-inicial/bridge` admite `status`, `pause`,
`resume`, `stop` y `dispatch`. Los intentos son atómicos y persistentes en
`captacion_initial_batch_dispatches`; un fallo incierto queda sin reintento.
La única función que envía es `dispatch_approved` del CRM, que reserva un
cupo y teléfono global y reutiliza la mensajería existente; esta conserva el
registro de gestión y el webhook de respuestas del PR #423. Un lote pausado o
detenido no permite nuevas solicitudes; una llamada ya aceptada no se puede
anular. El puente exige simultáneamente flags `PROCASA_CAPTACION_INITIAL_BRIDGE_ENABLED=1`,
`PROCASA_CAPTACION_INITIAL_SEND_ENABLED=1` y el envío de Captaciones existente.
**No establecer los flags durante piloto DRY_RUN.** El historial de WaSender
se comprueba mediante GET oficiales: si está truncado o deshabilitado, no se
autoriza un primer contacto. No se exponen números ni tokens en logs.

## Prueba interna de administrador
El panel local contiene el formulario y los resultados de prueba del administrador.
Solo el supervisor cuyo ID se configura en `PROCASA_CAPTACION_ADMIN_TEST_USER_ID`
puede elegir un ejecutivo activo y confirmar una prueba al propio teléfono
registrado. No admite un número ni texto arbitrarios. Se verifica la sesión
real y su identidad antes de usar el token individual de WaSender, no el
teléfono de la oficina. Una prueba por ejecutivo y día; un timeout consume
el intento y no se reenvía. No activa la campaña de propietarios.
El administrador responde con `PRUEBA PROCASA <código> <texto>`; se reconoce
únicamente el marcador, sesión, teléfono, plazo y webhook firmado. Se guardan
el envío, su eco y la respuesta clasificada en las colecciones aisladas
`captacion_admin_test_jobs` y `captacion_admin_test_messages`. La clasificación
usa las mismas reglas del panel local de respuestas. Un mensaje ajeno no
se captura; los ecos etiquetados de la oficina no crean leads. No se
modifican propiedades ni estados comerciales. El registro de aceptación no
constituye confirmación de lectura; la respuesta verifica la recepción.

## Interfaz exclusivamente local
No existe una página ni un acceso de mensajería inicial en las vistas del CRM.
El scraper contiene el formulario de prueba y la vista de resultados. La ruta
servidor a servidor admin-test-local valida un token dedicado, la identidad
del supervisor configurado y el ejecutivo activo; solamente envía al teléfono
registrado del administrador. El secreto se conserva fuera del código y de la
interfaz. No se habilita ninguna bandera de campaña.
