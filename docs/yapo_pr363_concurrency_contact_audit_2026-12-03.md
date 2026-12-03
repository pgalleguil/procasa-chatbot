# PR #363 — concurrencia y auditoría de contacto

Validación realizada desde el commit base `18738aad77b7bc3ee47edbe29a1dc5f8eb4139c2`. Este cambio conserva V18, mantiene apagadas las consultas remotas a perfiles y no altera las reglas de clasificación.

## Descargas configurables

- La interfaz local permite seleccionar 1, 2, 3 o 4 trabajadores; el valor inicial es 2.
- La opción se valida en la GUI, la CLI y el motor de búsqueda. El prefetch mantiene el orden de los anuncios y limita las solicitudes en curso al número seleccionado.
- Una detención del usuario o un bloqueo del portal cancela el trabajo en cola. Las respuestas en vuelo se limitan al tamaño de la ventana configurada.
- La búsqueda operativa fuerza `yapo_profile_lookup_enabled=False` y `yapo_profile_max_profiles=0`, incluso si el entorno local tiene otro valor.
- El acceso directo del escritorio ya apuntaba a este worktree y al `.env` local autorizado; se verificó que el perfil remoto estaba desactivado, FlashProxy estaba configurado y el destino de MongoDB era `URLS.propiedades_captacion`.

### Benchmark simulado

120 respuestas sintéticas por corrida, 25 ms simulados por respuesta y tres repeticiones por límite. No hubo solicitudes de red durante este benchmark.

| Trabajadores | Mediana | Respuestas/s | Aceleración vs. 1 |
|---:|---:|---:|---:|
| 1 | 3,0663 s | 39,14 | 1,00× |
| 2 | 1,5335 s | 78,25 | 2,00× |
| 4 | 0,7666 s | 156,53 | 4,00× |

El benchmark mide latencia simulada y coordinación de tareas; no estima rendimiento real ni autoriza un lote masivo. El JSON local completo está en `reports/worker_benchmark_simulated_20261203.json` dentro del directorio de datos de PROCASA.

## Contradicciones de los anuncios 25939035 y 26100706

Lectura de MongoDB limitada a esos dos anuncios; no se ejecutaron escrituras.

| Publicación | Clasificación visible | Evidencia V18 preservada | Resultado de la compuerta |
|---|---|---|---|
| 25939035 | `DUEÑO_PROBABLE` manual | Filtro `2_MULTIPLE_PUBLISHER_ADS`; un inmueble distinto atribuido al publicador (`25877314`) | No elegible; `yapo_manual_owner_activity_contradiction` |
| 26100706 | `DUEÑO_PROBABLE` manual | Filtro `2_MULTIPLE_PUBLISHER_ADS`; un inmueble distinto atribuido al publicador (`27206361`) | No elegible; `yapo_manual_owner_activity_contradiction` |

Las decisiones manuales se conservaron. Los dos documentos ya estaban almacenados con `assignment_ready=false`; la compuerta central ahora expone el motivo de contradicción y bloquea la elegibilidad aunque la etiqueta manual siga siendo dueño probable. No se escribió MongoDB, no se distribuyeron anuncios ni se ejecutaron asignaciones.

## Datos de contacto

El análisis offline de 651 HTML locales encontró:

- 651/651 fichas tienen la señal de botón/acción “Llamar” extraída de `ActionLeadButtons`.
- 0/651 tienen teléfono, email o WhatsApp utilizables en los campos extraídos.
- 0/651 contienen teléfono o email en los campos estructurados JSON-LD inspeccionados, texto visible o los valores HTML ocultos examinados.
- La plantilla local usa botones de acción modernos, no el antiguo elemento `.show-phone` con `data-contact`; por eso la existencia del botón no prueba que se obtenga un número.

Se hicieron cuatro comprobaciones limitadas, solo sobre candidatos `DUEÑO_PROBABLE` activos: tres iniciales y una validación después de ampliar la lectura de respuestas JSON y atributos DOM ligados al botón. En las cuatro el botón era visible; se obtuvieron 0 contactos utilizables y no se detectó bloqueo del portal. La última interacción registró una respuesta estructurada posterior al clic, pero no contenía un teléfono normalizable. No hubo consultas de perfil, formularios enviados, mensajes, llamadas telefónicas ni escritura de números en MongoDB.

El capturador del botón solo utiliza Playwright con el FlashProxy configurado. Ahora examina también atributos `href`, `aria-label`, `data-phone` y `data-contact` de los controles de contacto después del clic, y respuestas JSON/contacto posteriores al clic. Los resultados individuales locales no guardan el número capturado.

## Evidencia offline estratificada

Se consolidó una fila individual por cada uno de los 651 anuncios activos, con estado, filtro, evidencia, actividad del publicador, disponibilidad, calidad, señal de contacto y profundidad de página. Las filas individuales permanecen exclusivamente en el computador.

| Profundidad | Corredor seguro | Corredor probable | Dueño probable | Incierto | Total |
|---|---:|---:|---:|---:|---:|
| Páginas 1–5 | 94 | 0 | 2 | 0 | 96 |
| Páginas 6–10 | 94 | 0 | 3 | 1 | 98 |
| Páginas 11–20 | 188 | 1 | 4 | 0 | 193 |
| Páginas 21–34 | 186 | 4 | 59 | 15 | 264 |
| **Total** | **562** | **5** | **68** | **16** | **651** |

La muestra de revisión humana existente tiene 35 filas, pero 0 etiquetas humanas cargadas. Por eso estos resultados son evidencia y clasificación automática para revisión, no una auditoría de exactitud con etiquetas independientes; no se afirma precisión ni se calcula matriz de confusión.

Ruta local del dossier individual: `%LOCALAPPDATA%\PROCASA\Yapo\reports\yapo_individual_stratified_evidence_20261203.csv`. Su resumen está en `yapo_individual_stratified_evidence_20261203_summary.json` en el mismo directorio.

## Pruebas y límites

- Suite Yapo: **709 aprobadas, 2 omitidas, 23,22 s**.
- Pruebas focalizadas GUI/concurrencia/compuerta/contacto: **56 aprobadas, 0 omitidas, 0,98 s**.
- `python -m pytest -q` para todo el repositorio no llegó a ejecutar la suite: falló durante la recolección con 46 errores de imports y módulos/configuración de otras áreas. En parte de la recolección se resolvieron imports contra el checkout del escritorio, mientras que otros módulos y símbolos estaban ausentes. El detalle está en la salida local de pytest; no se cambió código ajeno para ocultar esos errores.
- No se realizó scraping de publicaciones en este cambio. Solo se consultaron cuatro botones públicos de contacto de candidatos a propietario.
- MongoDB se usó exclusivamente en lectura para verificar los dos anuncios indicados. No hubo cambios de producción, distribución, mensajes, notificaciones ni despliegue.
