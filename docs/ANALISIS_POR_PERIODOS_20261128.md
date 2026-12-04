# Análisis por fechas, comparación y evidencia territorial

Implementado y comprobado localmente el **28 de noviembre de 2026**.

## Opinión sobre Johan

- **Desde / Hasta → Aplicar fechas** filtra el resumen, los apoyos, las críticas, temas y comentarios. Ambos días son inclusivos en `America/Bogota`. También admite un límite abierto o todo el histórico.
- Se usa la fecha del comentario, no la antigüedad de su publicación. Una respuesta reciente en un post antiguo puede estar en el período.
- El selector mensual se obtiene de los meses de los comentarios capturados, no de los meses de las publicaciones.
- Las fechas ISO con zona horaria se convierten a Colombia; se reconocen las fechas textuales guardadas con meses españoles/ingleses. Fechas relativas o imposibles quedan sin fecha interpretable; no se completan por suposición. Se conservan al consultar todo el histórico y se informa su cantidad.
- **Filtrar por rango / Comparar fechas** son modos separados: los campos Desde / Hasta y el selector de comparación no aparecen juntos. En **Comparar fechas → Comparar por** se eligen **Días específicos, Semanas o Meses**, con entre uno y sesenta períodos independientes del mismo tipo, incluso de años distintos. La selección aparece en una lista con fechas legibles y se consulta mediante un botón explícito. Se muestran volumen, apoyo, crítica, mixtos, neutrales y pendientes; la variación se calcula respecto al período seleccionado anterior. Sin denominador anterior se indica que no hay base.
- Los días usan la fecha de Colombia. Las semanas son ISO completas, de lunes a domingo, con límites explícitos; pueden cruzar de mes o año. Cambiar de tipo limpia la selección anterior. Pulsar un período aplica sus límites exactos al listado y al detalle.
- **Detalle de la conversación** agrupa por semana o día y muestra los temas registrados y su distribución. Las semanas empiezan el lunes. Pulsar una fecha permite consultar ese día o semana. La tabla tiene paginación; no se dibujan ceros inventados en días sin captura.
- Los trabajos de análisis con `gpt-4o-mini` guardan los límites seleccionados y procesan comentarios dentro de ese alcance. Reanudar conserva el alcance original; consultar métricas no invoca la IA ni recaptura Meta.

## Indicadores e informes

Los indicadores admiten el mismo rango y detalle semanal/diario de los comentarios de Facebook. La comparación por día, semana o mes corresponde a esa conversación, no a una reconstrucción histórica del estado de los expedientes.

Cada dato tiene una base temporal explícita:

| Dato | Fecha aplicada |
| --- | --- |
| Comentarios y posturas | Fecha propia del comentario |
| Expedientes | `date_time`, fecha guardada del reporte |
| Publicaciones y sus métricas acumuladas | Fecha de publicación |
| Estados de expedientes | Estado actual de los expedientes del período; no estado a esa fecha |
| Menciones territoriales | Fecha del comentario de origen |

Los informes incluyen el período aplicado en su alcance. Las fechas de reporte o comentario no certifican cuándo ocurrió el hecho descrito; si falta esa evidencia debe verificarse. Los conteos acumulados de publicaciones no son una serie de reacciones ocurridas dentro del rango.

## Mapa: cobertura y precisión

La auditoría previa del mapa encontró **695 registros guardados, de los cuales 66 tenían comentario original y mención del lugar verificables**. Los otros registros no se eliminaron.

La nueva lectura `/map/reports` revisa los comentarios capturados de las publicaciones conectadas, tengan o no expediente o fila previa en `incidents`. Recupera referencias territoriales a partir del texto original y del catálogo local, sin crear expedientes automáticamente.

La comprobación de la captura local de esta fecha encontró 630 referencias territoriales en 589 comentarios; 516 referencias no tenían expediente vinculado. Son menciones para revisar, no 630 incidentes confirmados. Indicadores y Mapa utilizan la misma lectura territorial. Estos conteos pueden cambiar con nuevas capturas.

- El rango usa la fecha del comentario. Los filtros locales de prioridad, categoría, estado, fuente y comuna operan sobre los puntos recuperados.
- La búsqueda textual también consulta lugares reconocidos y normaliza acentos.
- El detalle presenta comentario, fecha, lugar mencionado, precisión, contexto de municipio, enlace de origen disponible y expediente vinculado si existe. Una mención sin expediente no recibe un ID de caso ficticio.
- Los puntos representan barrios o comunas de un catálogo de referencias. **No son direcciones exactas ni coordenadas GPS confirmadas.** Se explicita si Neiva aparece en el comentario. Se detectan algunos conflictos textuales explícitos con otros municipios; no es un geocodificador nacional exhaustivo.
- La bandeja **Comentarios sin ubicación por confirmar** conserva y pagina los comentarios sin un lugar reconocible o con conflicto territorial. No todos describen problemas. No se atribuyen por defecto a una comuna.
- El conteo de cobertura corresponde al período y texto consultados; la bandeja sin ubicación no se asigna a la comuna filtrada. Varias menciones de lugares de un comentario pueden producir varios puntos; se distingue número de puntos y comentarios.
- Se muestran pasos de verificación y atención: revisar origen y vigencia, confirmar municipio/dirección, determinar si hay una solicitud, identificar equipo competente y registrar gestión y resultado. No se generan recomendaciones de persuasión electoral por barrio o perfil.

**Pendiente de evidencia externa:** registrar y verificar direcciones o coordenadas reales del hecho para ofrecer puntos exactos. No hay coordenadas exactas verificadas en el alcance actual. La falta de evidencia se informa; no se rellena con coordenadas inventadas ni offsets aleatorios.

## Reacciones dentro de Opinión sobre Johan

Las reacciones se muestran por publicación, separadas de las posturas expresadas en comentarios. El rango selecciona publicaciones por su fecha; la captura disponible no aporta la fecha individual de cada reacción.

Se utilizan los totales y tipos disponibles de `publication_snapshots`. Las identidades capturadas se deduplican por ID para contar tipos, pero no se exponen ni se convierten en perfiles de afinidad. Se informa si falta el desglose o si es parcial; los totales ausentes se muestran como no disponibles. Conteos inconsistentes no se distribuyen.

Administrador o Secretaría puede revisar el contexto de una publicación y asignar cada tipo a **apoyo interpretado, crítica interpretada o sin determinar**, con justificación. Se conserva revisión, autor, fecha y auditoría; una edición sobre una revisión obsoleta se rechaza para evitar sobrescrituras silenciosas.

No se presupone que Me gusta sea un voto, que Me enoja rechace a Johan ni que una misma persona reaccionando en varias publicaciones sean personas diferentes. Los conteos interpretados son agregados revisables por publicación, no opiniones individuales demostradas. La IA no adivina una postura personal a partir de un emoji.

## Código y compatibilidad

- `periods.py`: fechas, límites inclusivos, zona horaria y agrupación temporal.
- `conversation.py` / API de conversación: filtros, meses disponibles, comparación y alcance de análisis.
- `analytics.py`: agregados con bases temporales explícitas; se reutiliza la lectura contextual para no analizar dos veces la misma captura.
- `territorial_analysis.py`: reconstrucción de menciones y bandeja sin ubicación, sin mutar datos capturados ni casos.
- `reaction_opinion.py`: métricas agregadas y políticas de interpretación; evita cargar comentarios y portadas al consultar reacciones.
- Migración aditiva `20261128_reaction_interpretations.sql`. No modifica comentarios, clasificaciones previas, expedientes ni coordenadas originales.
- Las rutas anteriores siguen disponibles. Rangos inválidos responden 422. Las consultas de lectura no envían mensajes ni consumen el proveedor de IA.

## Validación

301 pruebas de backend aprobadas (1 omitida), incluidas 12 específicas de períodos, límites de Colombia, comentarios en posts antiguos, comparación, mapa sin filas previas y revisión de reacciones. Tras los últimos ajustes se repitieron las suites afectadas. Compilación de producción y lint sin errores.

40 comprobaciones de navegador con BFF y PostgreSQL temporal: rangos, filtro a favor, tres meses, detalle día/semana, revisión persistida de reacciones, períodos de indicadores, mención territorial trazable, conflicto con otro municipio y responsive en 320, 390, 768, 1024, 1440, 2560 y 3440 píxeles. No se usaron servicios externos de IA, Meta ni correo para las pruebas. Los datos ficticios de comprobación quedaron exclusivamente en la base temporal, retirada al finalizar.


### Ampliación del comparador

Se comprobaron 55 pruebas de las suites afectadas, incluidas seis nuevas sobre comparación diaria y semanal, límites ISO entre años, períodos vacíos y validación. Se aprobaron 25 comprobaciones de navegador para meses, días y semanas en Opinión e Indicadores, selección duplicada, acceso al detalle y anchos 320, 390, 768, 1440 y 2560. Compilación y lint sin errores. Se usaron exclusivamente datos temporales, sin llamadas a IA de pago, Meta ni correo. La API conserva la consulta mensual anterior mediante `months`; el nuevo comparador utiliza `unit=month|week|day` y `periods`.

### Corrección de la selección de fechas independientes

Se puede consultar una sola fecha o comparar varias; por ejemplo, 01/01/2026, 01/01/2025 y 01/02/2026. Añadir o quitar fechas invalida resultados anteriores y no lanza consultas hasta pulsar Consultar/Comparar. No se permiten fechas repetidas. El rango continuo no recorta las fechas comparadas.

Mientras se compara, se ocultan los indicadores del rango y el botón de análisis de IA de Opinión; así no se mezclan alcances. Al pulsar una fila se vuelve al modo de rango con las fechas exactas de esa fila. Un cambio de publicación invalida el resultado anterior. Los cambios de rango todavía sin aplicar se señalan expresamente.

La API nueva periods admite 1–60 fechas/meses/semanas; la consulta anterior months conserva su validación de 2–12 meses para compatibilidad.

Comprobado: 56 pruebas de backend afectadas, compilación de producción, TypeScript y lint sin errores; 34 comprobaciones en navegador con PostgreSQL temporal y BFF real. Incluyen el ejemplo entre años, consulta individual, trece fechas, duplicados, acción explícita, semanas/meses, consulta de detalle y anchos de 320, 390, 768, 1440, 2560 y 3440 px. Sin llamadas a IA, Meta o correo. Los datos de prueba solo se crearon en la base temporal.
