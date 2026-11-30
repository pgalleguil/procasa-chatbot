# Buscador local PROCASA: multimedia V2 experimental

## Estado

Esta rama incorpora un flujo local, opt-in y acotado para registrar referencias de galerías de PROCASA, validar el contenido de imágenes y guardar evidencia vinculada a una fotografía. **La búsqueda visual aún no está habilitada para uso comercial.** No se encontró un modelo local de visión compatible en la caché disponible, y no se usó ningún servicio externo.

La recuperación manual conserva una galería como parcial/desconocida salvo que una fuente confirme explícitamente que la galería está completa. No convierte un bloqueo de acceso en una baja de la propiedad. Una publicación interna de Prop360 y su publicación pública siguen siendo estados separados.

## Diagnóstico respaldado por esta revisión

- La carga local anterior consultada tenía cero referencias de fotografía en SQLite. Eso no prueba que las fichas públicas carezcan de imágenes.
- Se consultó una sola vez la ficha pública `/17392` mediante el verificador existente. La respuesta fue HTTP 200, pero el verificador detectó un desafío/bloqueo y no confirmó la identidad del anuncio. No se reintentó ni se intentó eludir ese control.
- No se obtuvo HTML público inspeccionable. Por esa razón `tests/fixtures/procasa_property_gallery_synthetic.html` es **sintético**, no un fixture de la ficha real. Sus patrones prueban atributos diferidos, `srcset`, `picture`, miniaturas y exclusión de recomendaciones/códigos ajenos; no demuestra que la plantilla pública actual use esos mismos selectores.
- La aplicación y el motor de búsqueda existentes se conservan. El texto de las fotos, cuando exista con procedencia actual, se integra a la misma ruta BM25/BGE-M3 y se beneficia de la caché de embeddings por contenido. Los requisitos obligatorios se aplican antes del ranking.

## Flujo multimedia

1. Desde una ficha PROCASA, el ejecutivo solicita manualmente **Recuperar galería**. La búsqueda normal no inicia solicitudes web.
2. La tarea valida el código contra el catálogo local, consulta el verificador vigente, aplica `robots.txt`, espera mínima por host, límite de solicitudes, tamaño máximo, cantidad de fotografías, MIME y decodificación con Pillow.
3. La navegación sigue solo dominios de imagen autorizados; cada redirección se valida y se rechazan credenciales, puertos no estándar, hosts externos y destinos DNS no públicos.
4. Se guardan metadatos, hash SHA-256, dimensiones, resultado y fecha en tablas SQLite aditivas. Los bytes de la imagen solo permanecen en memoria durante la validación/análisis; no se guarda una biblioteca binaria.
5. Una respuesta parcial, bloqueada o con integridad desconocida no retira fotos anteriores. Solo un resultado expresamente completo puede marcar una referencia como histórica.
6. Si en el futuro se configura un proveedor **local** compatible, la descripción y las etiquetas se guardan como `AUTOMATIC`, nunca como confirmación. El análisis se cachea por hash de imagen + revisión del modelo + prompt/esquema. Las embeddings visuales se cachean por hash + namespace. La venta y el arriendo comparten el análisis de contenido, pero cada evidencia conserva su `listing_key` de operación.
7. La confirmación humana se limita a la fotografía, el hash actual, el código PROCASA y la operación exacta. Cambiar la foto invalida la evidencia anterior. El modelo no decide precio, disponibilidad, sector, distancia, orientación ni que una vista exterior se observe desde el interior.

## API local añadida

- `GET /api/media/stats`: estado del almacenamiento y cola local.
- `GET /api/media/properties/{codigo}?listing_key=...`: referencias, estado de galería y evidencia de la operación.
- `POST /api/media/properties/{codigo}/refresh`: encola una sola propiedad del catálogo local.
- `GET /api/media/jobs/{id}` y `POST /api/media/jobs/{id}/control`: consultar, pausar, reanudar o cancelar.
- `POST /api/media/evidence/{id}/review`: guardar decisión humana local.

La cola multimedia tiene un trabajador propio, límites conservadores y persistencia SQLite. Reanudar/reintentar actualmente vuelve a consultar la galería de **esa propiedad** de forma idempotente; no salta directamente a la fotografía exacta donde se interrumpió. Los checkpoints guardan estado/consumo para diagnóstico y recuperación. No se recorren las 26.508 propiedades.

## Estado de los cuatro diseños

El arnés define la comparación con las mismas revisiones fijas de BGE-M3 y BGE-reranker-v2-m3:

| Variante | Texto de fotos en BM25/BGE | Recuperación vectorial texto-a-imagen |
|---|---:|---:|
| A | No | No |
| B | Sí | No |
| C | No | Sí |
| D | Sí | Sí |

`benchmarks/procasa_multimodal_queries_v2.json` contiene 50 consultas sintéticas, 25 de desarrollo y 25 de evaluación, redactadas para esta prueba sin leer conversaciones ni leads. **No contiene fotografías observadas ni juicios de relevancia.** Por eso aún no existe una comparación válida de Precision@5/10, Recall@10/20, NDCG@10, MRR, falsos positivos/negativos o latencias representativas de calidad. Las pruebas unitarias de arquitectura usan fixtures, no cuentan como benchmark comercial.

No se deben ajustar pesos con el grupo `evaluation`. Los juicios deben etiquetarse manualmente a partir de fichas e imágenes reales. Un grade 0 indica no coincidencia/contradicción; 1 débil; 2 parcial; 3 coincidencia clara. Las etiquetas deben identificar el requisito observado, si la imagen es del inmueble o del entorno y si la vista aparece desde un espacio interior/exterior.

## Ejecución

Pruebas locales enfocadas:

```powershell
python -m pytest -q -o addopts= tests/test_local_property_multimodal.py tests/test_local_property_search.py tests/test_local_property_search_web.py tests/test_local_procasa_catalog.py tests/pricing_intelligence/test_owner_portal_property_media.py --tb=short
```

El benchmark solo se ejecuta tras preparar un JSON de juicios humanos en este formato:

```json
{
  "queries": [
    {
      "query_id": "q009",
      "profile": {
        "operation": "venta",
        "comunas": ["Viña del Mar"],
        "property_types": ["DEPARTAMENTO"],
        "required_features": ["vista al mar/playa"],
        "max_price_clp": 100000000000
      },
      "relevance": {
        "procasa:CODIGO:venta": 3,
        "procasa:OTRO:venta": 0
      }
    }
  ]
}
```

Completa todos los campos requeridos por `validate_profile` con filtros revisados por una persona. El comando mantiene BGE-M3/reranker en las revisiones indicadas y no descarga modelos:

```powershell
python scripts/benchmark_local_property_search_multimodal.py `
  --catalog C:\ruta\catalog_operativo.db `
  --cache C:\ruta\embeddings.db `
  --judgments C:\ruta\juicios_humanos.json `
  --output C:\ruta\benchmark_multimodal.json
```

C y D quedan como `NOT_RUN` hasta que exista un proveedor de visión local confiable y embeddings visuales actuales en SQLite. El proveedor se puede suministrar solo como adaptador local explícito y con una carpeta de pesos que ya exista; este programa no descarga modelos ni llama APIs.

## Limitaciones abiertas

- Falta obtener, con acceso permitido, un HTML público real de PROCASA que permita preparar el fixture sanitizado solicitado y confirmar los contenedores/atributos actuales. El parser sintético no sustituye esa verificación.
- Falta un modelo visual local apropiado y su envoltorio comprobablemente offline. BGE-M3 y el reranker actual son modelos de texto; no se reinterpretan como encoders de imágenes.
- El snapshot auditado no tenía fotografías vinculadas ni análisis visual. No hay etiquetas humanas ni benchmark de calidad; no hay resultados reales A/B/C/D.
- El flujo de análisis automático está implementado detrás del protocolo local, pero ninguna fotografía se ha enriquecido porque no hay proveedor instalado/configurado.
- No se midieron consumo de VRAM, rendimiento de visión ni costo por imagen. No se usaron APIs de pago; costo de API observado: cero.
- La acción manual de galería depende de que el sitio permita el acceso normal. Si vuelve a responder con bloqueo, se registra `BLOCKED` y no se recomienda como prueba de vigencia.

La recomendación actual es mantener esta rama experimental. No habilitar búsqueda multimodal para ejecutivos hasta contar con acceso permitido a galerías, proveedor local comprobado, fotos actuales, muestra de juicios humanos y benchmark final sin fuga de etiquetas.
