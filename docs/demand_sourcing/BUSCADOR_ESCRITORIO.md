# Buscador inmobiliario local PROCASA

Interfaz web local en HTML5, CSS y JavaScript, servida por FastAPI. El motor reutiliza BGE-M3, BM25, Cross-Encoder, CUDA y la caché incremental SQLite ya existentes. No se conecta al chatbot, conversaciones, CRM, Atlas ni Render. El backend escucha únicamente en `127.0.0.1`.

## Abrir en Windows

Usa **PROCASA – Buscador inmobiliario** en el Escritorio. El acceso directo inicia el servidor local con CUDA y abre Chrome o Edge en `http://127.0.0.1:8765`. Se abre una ventana de consola para mostrar el estado. Para detener el programa, usa **Detener buscador** en la interfaz o `Ctrl+C` en la consola. Si lo abres otra vez mientras ya está activo, se reutiliza la instancia existente.

El lanzador `scripts/abrir_buscador_inmobiliario_web.cmd` usa:

- Catálogo sanitizado: `C:\Users\pgall\Desktop\Python\procasa-search-local-results-20261126\catalog_desktop.json`.
- Caché de embeddings: `C:\Users\pgall\Desktop\Python\procasa-search-local-results-20261126\benchmark-20261126-variants\bge_m3_reranker\cache\bge_m3_reranker-cuda.sqlite`.
- Historial local: `C:\Users\pgall\Desktop\Python\procasa-search-local-results-20261126\search_history.sqlite`.
- Modelos BGE-M3 `5617a9f61b028005a4858fdac845db406aefb181` y Cross-Encoder `953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e`, en modo offline.
- CUDA FP16, lote de embeddings 16 y lote Cross-Encoder 4.

El catálogo, historial, caché de vigencia y embeddings no se incluyen en Git. La app no descarga modelos.

## Buscar y compartir alternativas

Escribe una consulta en lenguaje natural o selecciona criterios: venta/arriendo, comunas, tipos, portales, rangos de CLP, dormitorios, baños, estacionamientos, bodegas, superficies y características incluidas o excluidas. Se reconocen expresiones explícitas como “hasta 8.000 UF”, “3 dormitorios” y “sin piscina”. El filtro de UF se expresa en CLP con la tasa de referencia UF/CLP mediana encontrada en el snapshot; la interfaz lo muestra. Cada precio UF de una propiedad se normaliza con la tasa guardada en su propia ficha.

La búsqueda consulta primero las fichas mejor posicionadas y revisa anuncios progresivamente hasta reunir la cantidad solicitada de anuncios con identidad y precio confirmados o agotar su conjunto de candidatos. Los anuncios eliminados y los precios vigentes que superen el presupuesto se excluyen. Los bloqueos, problemas de conexión, enlaces modificados y precios no legibles se distinguen; las fichas pendientes aparecen en **Por revisar**, nunca cuentan como alternativas comercialmente confirmadas y el CSV conserva su estado. La última fecha de revisión se muestra en cada ficha. La caché local evita repetir consultas antes de vencer el plazo de cada estado.

El usuario puede incluir o excluir grupos de anunciantes y reordenar su prioridad: PROCASA Sucre, otras oficinas PROCASA, propietarios particulares, otras corredoras y anunciantes sin clasificación. Solo se usan metadatos explícitos para asignar oficina o tipo de anunciante. En el snapshot instalado no hay oficina PROCASA ni tipo de anunciante; esas fichas quedan sin clasificación hasta recibir esos campos en una exportación inmobiliaria autorizada. No se infiere que alguien sea dueño o corredor por el texto del aviso.

Selecciona fichas y pulsa **Exportar** para descargar un CSV local. El historial también es local y permite repetir una búsqueda con el catálogo actual. El orden de fuentes se aplica antes de limitar los candidatos entregados al verificador, y BGE-M3/Cross-Encoder se mantienen cargados entre búsquedas.

Las fotografías se muestran solo si el catálogo contiene enlaces HTTPS públicos sanitizados. El backend no descarga imágenes. El mapa usa exclusivamente coordenadas que tienen `verified: true`, sin solicitar mapas ni teselas a servicios externos.

El preflight del snapshot instalado reporta 26.508 fichas, 0 con fotos, 0 con región, 0 con sector y 0 con coordenadas verificadas. Cuando una página pública se verifica, sus imágenes HTTPS se guardan en la caché local de vigencia y se muestran desde ese momento. Las coordenadas solo se aceptan desde un registro con `geo.verified: true`; no se geocodifican direcciones ni se deduce ubicación desde una comuna.

## Actualizar el catálogo

El botón **Actualizar catálogo** vuelve a leer el archivo local seleccionado por el lanzador. Si un operador incorpora un snapshot nuevo, conserva el anterior, prepara y valida el candidato fuera del repositorio, y reemplaza el archivo indicado antes de pulsar el botón. El índice detecta el cambio y la caché SQLite conserva vectores para textos idénticos; codifica los nuevos o modificados.

Para preparar un candidato desde un **JSON de propiedades exclusivamente**:

```powershell
.\.venvs\procasa-search-validation-20261126\Scripts\python.exe scripts\prepare_local_property_search_catalog.py --input "RUTA\exportacion-normalizada.json" --output "RUTA\catalogo-candidato.json"
.\.venvs\procasa-search-validation-20261126\Scripts\python.exe scripts\validate_local_property_search_catalog.py --catalog "RUTA\catalogo-candidato.json"
```

La interfaz y estos scripts procesan archivos locales. El verificador hace exclusivamente solicitudes HTTP GET a anuncios públicos y consulta `robots.txt` antes de abrir una ficha. Si el portal bloquea la política, deniega el acceso o prohíbe el rastreo, no se intenta acceder a la publicación. MongoDB no está configurado en este entorno y no se consultó. Si un proceso independiente obtiene una exportación, la cuenta de MongoDB debe tener permisos de solo lectura y la proyección debe limitarse a campos inmobiliarios; no se deben exportar conversaciones, contactos, documentos CRM ni documentos completos.

## Recuperación de imágenes y ubicación

La revisión del código inmobiliario local identifica estos campos de imagen: `universo_cartera_prop360` expone `main_image_url`, `image_url`, `photo_url`, `foto_principal`, `imagen_principal`, `image_urls`, `images`, `photos`, `fotos` o `imagenes`; `propiedades_captacion` usa `listing_id`/`property_code` y los campos de imagen `main_image_url`, `image_urls` o `images`. El lector existente valida que el código de la ficha coincida antes de aceptar una foto. La preparación local ya normaliza estos alias a `photos`, conserva hasta seis enlaces HTTPS públicos y descarta credenciales, contactos y otros campos.

El resolver de propiedades identifica `ubicacion.region`, `ubicacion.comuna` y `ubicacion.sector` (con variantes planas `region`, `comuna` y `sector`). Para PROCASA, el clasificador requiere `estado.oficina` como dato de origen. El preparador local lleva esos campos, oficina y los alias de fotografías al esquema del buscador sin exportar calle ni dirección. Para agregar anuncios nuevos o reflejar modificaciones, la fuente debe producir un snapshot inmobiliario actualizado con una fila por ficha y `listing_key` estable; el preparador y la recarga del catálogo reutilizan en SQLite los embeddings cuyos textos no cambiaron.

No encontré en el código local una ruta fuente documentada y verificada para latitud/longitud. No se geocodifican direcciones ni se derivan coordenadas desde una comuna. La vista de plano solo acepta `geo.latitude`, `geo.longitude` y `geo.verified: true`; mientras no exista una fuente/procedimiento de verificación trazable, seguirá vacía.
