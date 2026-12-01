# Validación robusta textual V3 — entrega a Codex

## Instalación local
- PR #351, rama `chatgpt/local-search-text-v3-20261130`. Verificar HEAD y CI. Mantener PR #350 aparte.
- Guardar cambios locales sin destruirlos, conservar SQLite y caché de embeddings, no tocar scraper Yapo ni producción. Instalar con el procedimiento existente; comprobar CUDA y modelos BGE-M3 / Cross-Encoder cargados de verdad. No instalar modelos de visión ni descargar fotografías.
- Abrir Chrome en el servicio local. Verificar flujo de nueva consulta, revisión de criterios, búsqueda, filtro por comuna, % match, precio, origen, selección, exportación, lista/cuadrícula/plano, historial, estados vacíos, responsive y que el resultado anterior no se confunda con uno nuevo.

## Evaluación con catálogo real
Usar `benchmarks/procasa_text_semantic_v3_queries.json` (60 consultas, 30 desarrollo / 30 evaluación). El texto es sintético; las fichas y evidencias deben ser reales. Congelar snapshot de SQLite, fecha de referencia, UF, modelos/revisiones, operación y disponibilidad. Baseline: `8f4a729d46fb3f15c4d5f39fce8c2d5e6e97e54c`; candidato: HEAD del PR #351. Comparar dos worktrees, sin sobrescribir instalación actual ni caché de producción. No ejecutar Yapo en vivo, no contactar clientes. No leer leads. 

Por consulta registrar perfil interpretado, condiciones no interpretadas, top 20 por estado, código/operación, fuente, precio, evidencia literal/estructurada por criterio, score léxico/denso/reranker, latencia. Hacer ablation BM25, BGE-M3, híbrido, híbrido+Cross-Encoder; comparar consulta única versus expansión por facetas sin cambiar otros factores. Usar el mismo universo y condiciones; si una variante no se ejecuta, marcar NOT_RUN.

Crear qrels revisando fichas reales, sin mostrar al evaluador cuál versión recuperó cada ficha: 0 irrelevante, 1 sugerida/pendiente, 2 cumple requisitos documentados, 3 cumple obligatorios y preferencias documentadas. Reunir pool unión top 20 de todas variantes y muestrear candidatos no recuperados. Si relevancia del universo no está completa, indicar recall relativo al pool, no recall absoluto. No etiquetar con el mismo parser/ranker evaluado. Si no hay revisión humana, publicar candidatos y marcar métricas de relevancia pendientes; no inventarlas. Verificar caso por caso las contradicciones, datos desconocidos, presupuesto y clasificación.

Métricas por familia y global: P@5, P@10, NDCG@10, MRR, recall relativo@20, falsas confirmaciones, omisiones, cobertura de criterios, p50/p95 con índice cargado, tiempo de arranque, VRAM y RAM, reuso de caché. Reportar también resultados sin coincidencia. Probar equivalencia de paráfrasis y negaciones; no optimizar con evaluación reservada. Una consulta con restricciones contradictorias debe pedir revisión y no ampliarse silenciosamente.

## Reglas semánticas
- Vista al mar: ficha que dice vista al mar es candidata pendiente de verificación visual, proximidad a la playa no equivale a vista; no inventar fotografías.
- Metro/colegio/mall: distinguir cercanía declarada de distancia geográfica acreditada; colegio con nombre debe corresponder al nombre, no basta colegio genérico. No inferir cercanía por comuna o por mención aislada. Si no existe fuente geográfica autorizada, mantener pendiente la validación de distancia real.
- Sol: orientación oriente no demuestra sol efectivo en jardín, ni sol por la mañana acredita jardín soleado. Aislación acústica no prueba barrio silencioso. Ficha textual es una declaración, no inspección física.
- Si no hay coincidencia total, presentar candidatas pendientes con razón específica; nunca pasar sobre presupuesto, operación, ubicación u obligatorios sin solicitud explícita de flexibilización.
- BGE y Cross-Encoder ordenan; no acreditan hechos por similitud. No ocultar preferencias no reconocidas ni declarar 100% si un criterio explícito se perdió. Incluir casos libres adicionales, faltas ortográficas, lenguaje coloquial, rangos, referencias indirectas y múltiples intenciones. Reportar límites detectados.

## Aceptación
Cero bypass de restricciones duras y falsas confirmaciones en casos revisados. Cero regresiones en controles simples. Evidencia de mejora en evaluación reservada; informar resultados negativos y no seleccionar retrospectivamente sólo éxitos. Pruebas unitarias e integración + Chrome real, al menos 60 consultas; repetir fallos corregidos. Reportar métricas antes/después, ejemplos de top resultados, dudas, archivos, commit, estado instalación. No confundir prueba sintética con desempeño de producción.