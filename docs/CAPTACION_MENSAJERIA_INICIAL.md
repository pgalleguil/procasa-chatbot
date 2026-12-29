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
