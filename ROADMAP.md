# Listening Garden · Hoja de ruta

**Objetivo.** Convertir las exportaciones personales de escucha en playlists que cada persona pueda explicar, ajustar y llevar a su servicio de música. El primer caso de uso es recuperar música propia y dosificar los descubrimientos. La preparación corre localmente, una vez por entrega de datos. Cada pedido reutiliza el perfil.

**Estado del proyecto.** Implementados los hitos 1 a 5.5. La CLI local prepara Spotify, evalúa el historial, recupera favoritas y distribuye candidatas de una receta editorial JSON. El piloto compara estrategias sobre respuestas guardadas. Sigue pendiente el hito 6, que construirá la receta a partir de un pedido y retomará el trabajo entre conversaciones. El [README](README.md) documenta los comandos disponibles. El YAML de la sección 6 describe la intención futura.

## 1. Qué debería poder pedir una persona

> Recupera canciones que escuchaba mucho entre 2018 y 2021, que llevo al menos un año sin escuchar y cuyos artistas todavía escucho. Muéstrame por qué las elegiste.

> Propón diez estilos de mi historial o déjame elegirlos. Arma una lista de 30 canciones por estilo, con tres descubrimientos por lista, sin repetir grabaciones entre listas. Quiero escucharlas en Apple Music.

> Hoy quiero solo música que no aparezca en mi historial. Usa como referencia tres canciones que me gustan y evita los artistas que escuché demasiado este mes.

El primer pedido es la prueba de extremo a extremo más pequeña. El segundo comprueba la cobertura de géneros, la novedad y la asignación conjunta. El tercero exige conseguir candidatos externos. Preguntar si «géneros nuevos» significa **listas nuevas de géneros conocidos** o **explorar géneros desconocidos** cuando la intención sea ambigua.

## 2. Decisiones de arquitectura

| Área | Decisión inicial | Cuándo reconsiderarla |
|---|---|---|
| Ejecución | Python coordina una CLI local. DuckDB guarda tablas y ejecuta SQL. | Separar servicios solo si aparecen usuarios concurrentes o sincronización permanente. |
| Recomendación | Empezar con recurrencia por día y antigüedad. Comparar una variante que use vecindad entre canciones. | Promover un método más complejo si mejora el resultado para el objetivo elegido. |
| Curaduría | Codex o Claude Code interpreta el pedido, consulta resúmenes, propone estilos, revisa casos ambiguos y ordena la lista. | Evaluar una API de LLM si hace falta operación desatendida o si el volumen medido justifica el costo. |
| Datos externos | Consultar metadatos por demanda, conservar procedencia y reutilizar resultados. | Incorporar otro proveedor si la cobertura es insuficiente o se necesita mayor diversidad. |
| Publicación | Generar primero una lista portable. Resolver cada grabación en el destino y territorio del usuario. | Incorporar adaptadores según las vías de acceso disponibles. |
| Extensibilidad | Un adaptador por formato de entrada y otro por destino. | Verificar cada formato con una muestra antes de declarar compatibilidad. |

**Qué hace cada herramienta.** DuckDB es un motor analítico que corre dentro del proceso de Python y puede persistir la base en un archivo. Permite preguntar con SQL cuántos días escuchaste cada canción sin levantar un servidor. Parquet es un formato de archivos por columnas, comprimible y fácil de intercambiar. Sería útil para exportar una tabla o compartirla entre herramientas locales. Polars permite transformar tablas desde Python usando DataFrames. Para la primera versión alcanza con Python y DuckDB. Agregar Parquet, Polars, NumPy o bibliotecas de ML cuando una operación concreta los justifique. [DuckDB](https://duckdb.org/docs/stable/clients/python/overview) · [Parquet](https://parquet.apache.org/) · [Polars](https://docs.pola.rs/)

## 3. Recorrido de los datos

```mermaid
flowchart TD
    A[Exportaciones personales] --> B[Importadores]
    B --> C[Eventos de escucha]
    B --> D[Grabaciones e identificadores]
    C --> E[Métricas por período y sesiones]
    D --> E
    D --> F[Etiquetas con procedencia]
    E --> G[Perfil y candidatos conocidos]
    F --> G
    H[Fuentes de descubrimiento] --> I[Candidatos externos verificados]
    G --> J[Selección conjunta según el pedido]
    I --> J
    K[Pedido en lenguaje natural o YAML] --> J
    J --> L[Lista portable y motivos]
    L --> M[Resolución por destino y territorio]
    M --> N[Publicación e informe]
    N --> O[Memoria local para la próxima importación]
```

### Paso A · Preservar la fuente

Leer los archivos en su ubicación original bajo `data/`. El importador no mueve, edita ni agrega campos a los JSON. Mantener la base, la caché, los resultados y los estados de ejecución dentro de `data/`, excluida de Git. Versionar únicamente código, ejemplos sintéticos, reglas y documentación.

En la exportación extendida de Spotify inspeccionada, cada JSON es un arreglo de objetos. Los archivos de audio y video comparten esquema. El sufijo del archivo no identifica un trimestre. Usar `ts` para calcular cobertura. En Spotify representa **el final** del evento en UTC. Hay episodios en los archivos de audio y referencias de pista en los de video. Clasificar medio y tipo de contenido por separado. La primera versión usa pistas de audio y contabiliza aparte video, episodios y eventos sin identificar. [Campos de Spotify](https://support.spotify.com/au/article/understanding-your-data/)

Ejemplo reducido y ficticio de un objeto de entrada. En la exportación real hay otros campos, entre ellos información de conexión que no hace falta importar.

```json
{
  "ts": "2020-08-10T19:03:00Z",
  "ms_played": 180000,
  "master_metadata_track_name": "Jardín de agosto",
  "master_metadata_album_artist_name": "Mar de Papel",
  "master_metadata_album_album_name": "Patio",
  "spotify_track_uri": "spotify:track:ejemploA",
  "reason_start": "clickrow",
  "reason_end": "trackdone",
  "skipped": false,
  "shuffle": false
}
```

Registrar origen, versión del importador y huella del archivo. Reimportar la misma entrega debe producir los mismos conteos. Ante archivos que se solapan, comparar las ocurrencias de eventos equivalentes y conservar la multiplicidad legítima. Una marca temporal sola puede repetirse. Conciliar registros leídos, importados, excluidos y dudosos antes de sustituir la versión activa.

### Paso B · Separar lo ocurrido de la identidad musical

La base local `data/garden.duckdb` contiene varias tablas relacionadas. Cada fila de `plays` describe una escucha. Aquí se muestra una selección de columnas. La fecha se abrevia para facilitar la lectura.

| Evento | Fecha UTC | Grabación | Segundos escuchados | Inicio | Fin |
|---|---|---|---:|---|---|
| E1 | 2020-08-10 | T1 | 180 | clickrow | trackdone |
| E2 | 2020-08-10 | T2 | 8 | trackdone | fwdbtn |
| E3 | 2020-09-14 | T1 | 174 | clickrow | trackdone |
| E4 | 2021-02-02 | T1 | 169 | clickrow | trackdone |
| E5 | 2025-12-08 | T3 | 202 | clickrow | trackdone |

El catálogo `recordings` guarda una fila por grabación identificada. `recording_ids` permite que distintos identificadores apunten a esa misma fila. La tabla combina ambas vistas para ilustrarlo.

| Grabación | Título | Artista | Identificadores de ejemplo |
|---|---|---|---|
| T1 | Jardín de agosto | Mar de Papel | Spotify A, más adelante Apple X si se verifica |
| T2 | Andén | Río Sur | Spotify B |
| T3 | Diciembre | Mar de Papel | Spotify C |

Una nueva escucha de T1 agrega un evento. Una coincidencia verificada de Apple agrega un identificador. Una versión en vivo conserva su propia grabación. Preferir ID de la plataforma y luego ISRC compatible. Sin identificador compartido, contrastar título, artistas, versión, álbum y duración si existe. Dejar coincidencias ambiguas pendientes. Registrar disponibilidad por servicio, territorio y fecha en una tabla separada. Conservar también las grabaciones retiradas.

### Paso C · Construir las métricas personales

Las consultas `track_stats` y `artist_stats` calculan las métricas desde `plays` para cada fecha de corte. En el ejemplo el corte es el 1 de enero de 2026 y se toma una escucha de al menos 30 segundos como señal exploratoria.

| Grabación | Eventos | Días con escucha ≥30 s | Segundos totales | Última escucha ≥30 s |
|---|---:|---:|---:|---|
| T1 | 3 | 3 | 523 | 2021-02-02 |
| T2 | 1 | 0 | 8 | Desconocida |
| T3 | 1 | 1 | 202 | 2025-12-08 |

Si se pide «olvidadas de artistas que aún escucho», T1 cumple tres criterios de ejemplo. Aparece en tres días del período 2018–2021, lleva más de doce meses sin una escucha significativa y su artista reaparece en los últimos 90 días gracias a T3. El agente puede explicar la selección con esos hechos. T2 queda registrada como exposición breve con evidencia insuficiente para inferir gusto o rechazo.

### Paso D · Enriquecer solo lo que aporta al pedido

Guardar en `tags` una fila por atributo, entidad y fuente. Por ejemplo, T1 puede tener la etiqueta de género «indie pop» de una fuente comunitaria y la etiqueta de ambiente «nostálgica» sugerida por el agente. Registrar si la etiqueta corresponde al artista, álbum o grabación, su confianza, fecha y procedencia. Una etiqueta de artista solo orienta la clasificación de sus canciones.

### Paso E · Generar, resolver y registrar

El pedido anterior produce una lista portable. El ejemplo muestra una sola selección del lote.

```json
{
  "run_id": "demo-01",
  "playlist_id": "lista-01",
  "name": "[LG] Volver al patio",
  "tracks": [
    {
      "position": 1,
      "recording_id": "T1",
      "title": "Jardín de agosto",
      "artist": "Mar de Papel",
      "version": "estudio",
      "novelty_at_selection": "rediscovery",
      "reason": "Tres días de escucha en 2020–2021 y otra canción del artista escuchada en diciembre de 2025."
    }
  ]
}
```

Si Apple reconoce T1 como X y Spotify ya retiró A, la misma propuesta da dos informes diferentes. Apple puede añadir X. Spotify intenta encontrar otra edición de la misma grabación y, si no la encuentra, omite T1 con el motivo. Si toda la lista queda vacía, evitar crearla. La decisión de omitir afecta solo a esa publicación.

## 4. Cómo estimar preferencias

Las métricas son evidencia. Las etiquetas «favorita», «obsesión temporal» o «posible saturación» son hipótesis que se pueden contrastar. Cada resultado debe mostrar qué señales lo sustentan, cuántas observaciones hay y qué datos faltan.

| Señal | Cómo interpretarla | Precaución |
|---|---|---|
| Eventos, tiempo y días distintos | Separar intensidad de recurrencia. | Una tarde en bucle puede dominar el conteo bruto. |
| Meses, años y concentración temporal | Distinguir una racha de un favorito persistente. | Ajustar por la antigüedad y los meses con cobertura. |
| Última escucha y retornos tras pausas | Encontrar redescubrimientos. | Una migración de servicio puede parecer abandono. |
| Inicio, fin, salto y reproducción aleatoria | Estimar selección voluntaria o descarte. | Evaluar por fuente y período. Avanzar de pista no equivale necesariamente a rechazo. |
| Duración y finalización | Distinguir exposiciones breves y escuchas prolongadas. | El historial revisado trae tiempo escuchado, pero carece de duración total. Sin duración fiable, dejar la proporción desconocida. |
| Frecuencia reciente y cambios en el tiempo | Detectar rotación intensa o posible desgaste. | No penalizar automáticamente una favorita en rotación. |

**Calidad.** En la muestra inicial, el indicador de salto cambia de comportamiento entre años, aunque existen finales por avance en ambos períodos. Antes de usarlo, perfilar por año la proporción de valores verdaderos, nulos, avances y escuchas cortas. Si una señal es poco fiable, excluirla de la puntuación de ese período. Conservar los valores originales necesarios para revisar la decisión. Al añadir otro servicio, mantener fecha UTC, zona de análisis configurable y campos desconocidos explícitos.

**Primera referencia para gusto actual.** Contar un voto por día con al menos una escucha de 30 segundos o más. Cada día aporta `2^(-antigüedad_en_días / 180)`. Hoy vale 1, hace seis meses aproximadamente 0,5. La exploración inicial favoreció este criterio frente al conteo bruto para predecir recurrencia. Tanto el umbral como la semivida son hipótesis. Evaluar también canciones cortas terminadas y otras ventanas. Para nostalgia, calcular recurrencia dentro de la época solicitada y aplicar por separado el filtro de ausencia reciente.

### Cuándo usar vectores y grupos

1. **Comportamiento.** De los eventos salen sesiones. Cada canción conocida puede representarse por las sesiones en que aparece. Dos canciones que coinciden repetidamente tienen una relación personal. Para el primer experimento, cortar tras 30 minutos entre finales de escuchas elegibles, mirar las tres posiciones vecinas anteriores, ignorar pares del mismo artista y contar cada par una vez por sesión. Dividir las coincidencias por la raíz del producto de los conteos de sesiones de ambas canciones. Probar un mínimo de tres sesiones compartidas. Es una similitud local normalizada, con vecindad más estricta que el coseno de sesiones completas.
2. **Contenido.** Los vectores de géneros, etiquetas o descripciones se calculan una vez por grabación relevante, también para candidatas nuevas. Compararlos con varios favoritos de referencia permite puntuar canciones sin historial propio. Empezar con etiquetas ponderadas. Evaluar embeddings si mejoran la cobertura o coherencia musical.
3. **Grupos de gusto.** Son opcionales. El número de playlists lo decide la persona. El número de grupos internos depende de los datos. Una grabación puede corresponder a varios géneros y un grupo puede sustentar varias listas.

**Selección automática propuesta.** Empezar con la referencia por días. Si hay suficiente historial, evaluar la variante con vecinos y respaldo por recurrencia. La exploración inicial tuvo resultados mixtos según el año. Si una canción no tiene vecinos fiables, usar la referencia o el contenido disponible. Para usuarios con poco historial, pedir canciones de referencia y aprovechar etiquetas. El gusto musical define los candidatos. La densidad de datos, la tarea y las pruebas de cada perfil determinan el método.

En `strategy: auto` el agente puede elegir el método y los parámetros a partir de la tarea y de las evaluaciones disponibles para esa versión del perfil. Reutilizar las pruebas mientras los insumos sean los mismos. Guardar en la receta resuelta el método efectivo, los parámetros, el motivo y las métricas que lo respaldan. Si falta evidencia, explicitar la referencia elegida. El usuario puede fijar valores en YAML. Esta elección es independiente del modelo de lenguaje de la conversación.

Si se incorpora agrupamiento, probar varios valores de `k` dentro de un rango viable para el perfil. Evaluar estabilidad al repetir el ajuste con distintas muestras de sesiones, separación, tamaño y variedad de artistas de cada grupo, cobertura y utilidad posterior de las listas. Preferir la solución más simple entre las de rendimiento similar. Permitir que el agente nombre, explique o proponga fusionar grupos. Un valor manual sirve para experimentar. Si no hay una partición estable, ofrecer búsquedas por etiquetas o canciones de referencia.

## 5. Descubrimiento y catálogos

Hay tres responsabilidades independientes. **Importar** una escucha histórica, **encontrar** música candidata y **comprobar** si se puede reproducir en la cuenta de destino. Spotify puede ser el origen y Apple Music el destino sin que el catálogo de Spotify filtre lo que existe en Apple.

| Fuente | Papel propuesto | Acceso y límites |
|---|---|---|
| Historial personal | Exposiciones, recurrencia, sesiones y gustos | Lectura local. Mantener cada perfil aislado. |
| MusicBrainz | Identificar grabaciones, discografías, géneros y relaciones | Consultas públicas sin clave para este uso. Identificar el cliente, respetar límites y guardar caché. [API](https://musicbrainz.org/doc/MusicBrainz_API) · [Límites](https://musicbrainz.org/doc/MusicBrainz_API/Rate_Limiting) |
| Last.fm | Encontrar canciones similares a partir de patrones de escucha de su comunidad y consultar etiquetas populares | Integración opcional con clave propia de Last.fm. Una etiqueta popular no demuestra preferencia personal. [Similares](https://www.last.fm/api/show/track.getSimilar) · [Etiquetas](https://www.last.fm/api/show/track.getTopTags) |
| ListenBrainz | Buscar grabaciones de un artista de referencia y de artistas similares mediante LB Radio | Usar el identificador MusicBrainz del artista. Probar cobertura y límites del servicio antes de elegirlo por defecto. [LB Radio](https://listenbrainz.readthedocs.io/en/latest/users/api/core.html) |
| Agente | Interpretar el pedido, clasificar casos dudosos con evidencia y proponer candidatos | Guardar inferencias aparte. Verificar título, artista y versión. Evitar inventar atributos acústicos. |
| Apple Music | Buscar coincidencias por territorio y publicar cuando esté autorizado | Ofrece búsquedas por ISRC y también exportaciones masivas para miembros de programas de desarrolladores. [ISRC](https://developer.apple.com/documentation/applemusicapi/get-multiple-catalog-songs-by-isrc) · [Apple Music Feed](https://developer.apple.com/help/account/service-configurations/apple-music-feed/) |
| Spotify | Resolver coincidencias en el mercado de destino y publicar con autorización | Una grabación puede tener varias ediciones. Revisar las condiciones de cada integración, especialmente las restricciones de análisis e IA sobre contenido de su plataforma. [Disponibilidad](https://developer.spotify.com/business/documentation/web-api/concepts/track-relinking) · [Política](https://developer.spotify.com/policy) |

**Estrategia de costo.** Preparar las métricas de todo el historial local. Para perfilar géneros, priorizar artistas recurrentes y una muestra por época, incluyendo gustos antiguos. Afinar por canción cuando el pedido o una ambigüedad lo exijan. Para descubrir música, partir de varios favoritos representativos, consultar discografías, relaciones y canciones similares, y reunir candidatos hasta cubrir cada cupo o agotar el presupuesto. Deduplicar, verificar y guardar caché por entidad, proveedor y versión. No hace falta una descarga mundial ni enviar cada reproducción a un LLM.

### Alcance del enriquecimiento

| Momento | Qué se procesa | Cuándo parar |
|---|---|---|
| Importación local | Todos los eventos y los identificadores personales. Construir catálogo, relaciones y métricas con los campos disponibles. | Al conciliar los eventos y registrar los casos dudosos. |
| Perfil inicial | Priorizar artistas de grabaciones escuchadas al menos 30 s en tres o más días distintos y añadir muestras de cada época. | Al obtener una primera distribución de estilos y medir qué proporción queda sin clasificar. El umbral es una prioridad configurable. |
| Pedido concreto | Completar las fichas relevantes, incluidas pistas menos frecuentes. Comprobar la versión y las etiquetas de canción si el artista mezcla estilos. | Al disponer de candidatos suficientes y reservas para validar la selección, o alcanzar el presupuesto de consultas. |
| Descubrimiento | Añadir solo candidatos externos relacionados con el pedido. Mantenerlos separados de las escuchas propias. | Al cubrir el cupo y las reservas o explicar el déficit. |

Los temas recurrentes son una cola de prioridad. No se exige clasificar esa cola completa antes de generar la primera lista ni recorrer automáticamente todo el resto después. Una petición de favoritas olvidadas puede resolverse solo con fechas y recurrencia. Medir la cobertura por grabaciones, días de escucha y época para detectar sesgos hacia los artistas frecuentes.

**Ejemplo de R&B/soul y pop.** Para un pedido de 30 pistas con 20 % de novedad, buscar 24 conocidas y seis sin registro. Elegir inicialmente de tres a cinco referencias por estilo, procurando cubrir distintos artistas y épocas. Consultar canciones relacionadas mediante Last.fm si se dispone de acceso, o buscar artistas y discografías con MusicBrainz y LB Radio de ListenBrainz. Esta segunda vía parte del artista y necesita un filtro posterior por estilo. Excluir coincidencias con el historial del cupo nuevo. Puntuar cada descubrimiento contra las referencias, verificar su identidad y conservar el motivo. Las referencias se pueden reutilizar aunque no entren en la selección final.

### Ampliación por rondas

El hito 4 permite ajustar cada consulta manualmente con `--max-artists` y `--per-artist`. El hito 5 compara decisiones de ampliación sin conexión sobre capturas de tres tamaños. La búsqueda adaptativa en vivo queda pendiente. El hito 5.5 permite reintentar fallos sin repetir las consultas de radio válidas. Por ejemplo, si el pedido requiere seis descubrimientos y solo hay una pista elegible, quedan cinco cupos por cubrir. La radio parte del artista, por lo que cambiar de canción dentro del mismo artista con los mismos parámetros equivale a pedir la misma consulta.

**Reglas candidatas del hito 5.** Los incrementos, umbrales y tamaños de reserva son ejemplos para comparar. La lista queda abierta a otras reglas y a combinar las que funcionen bien.

| Señal observada | Acción candidata |
|---|---|
| Varios artistas encajan, pero cada uno aporta pocas pistas elegibles. | Pedir más pistas por artista con `--per-artist`, por ejemplo de 2 a 4. |
| Muchas pistas encajan, pero el límite por artista deja varias fuera. | Explorar más artistas relacionados con `--max-artists`, por ejemplo de 3 a 5. |
| Una ampliación aporta pocas pistas elegibles porque repite resultados o trae pistas de estilos distintos del pedido. | Probar una referencia de otro artista que represente el estilo buscado. |
| Quedan cupos de un estilo y otro estilo ya tiene suficientes opciones. | Priorizar referencias del estilo con el mayor faltante. |
| Se necesita una estrategia simple para comparar. | Alternar referencias de artistas distintos con parámetros fijos hasta cubrir el cupo o agotar el presupuesto. |

Medir por ronda cuántas candidatas únicas pasaron los filtros de historial, estilo y variedad. Registrar aparte las repetidas, las que se desvían del pedido y las que carecen de evidencia suficiente sobre su estilo. Comparar estrategias con los mismos pedidos y presupuesto de consultas, usando las mismas respuestas guardadas cuando sea posible. Revisar cuántos cupos cubre cada estrategia, cuántas consultas consume y qué variedad logra. Se puede probar una reserva fija, por ejemplo dos pistas adicionales para seis descubrimientos, o una reserva proporcional al cupo. Elegir la política con los resultados del piloto.

Cuando se incorpore la verificación del destino, una grabación ausente deja el cupo libre antes de publicar y puede cubrirse con una reserva que cumpla el pedido. Para cambios de disponibilidad al momento del envío rige la política `on_unavailable: skip`. Si se agota el presupuesto, informar cuántos descubrimientos faltan para respetar la proporción solicitada.

**Clasificación de novedad.** Separar «registrada», «solo exposición breve», «conocida», «olvidada», «sin registro de este artista conocido» y «sin registro de un artista nuevo». La etiqueta de novedad se calcula sobre todas las fuentes importadas a la fecha de corte, incluyendo exposiciones breves para el modo estricto. Una versión remasterizada requiere comprobar si se trata de la misma grabación. Documentar la cobertura de las fuentes. «Sin registro» no garantiza que la persona jamás haya oído la canción.

**Identidad y duplicados.** Aplicar la regla por código. Un mismo MBID de grabación cuenta una vez aunque aparezca en varios álbumes, ediciones o resultados de búsqueda. Conservar la procedencia de cada resultado y las opciones de publicación. Si los MBID difieren o faltan, usar ISRC y otros metadatos compatibles como evidencia de equivalencia. Título, artista o duración parecida por sí solos dejan el caso pendiente. Conservar por separado las mezclas, versiones en vivo y ediciones censuradas cuando cambie el audio.

**Remixes y modo estricto.** Un remix puede contar como descubrimiento si es una grabación distinta y no aparece en el historial importado, aunque ya se haya escuchado la versión original. En modo estricto, el cupo se reserva para canciones sin registro de ninguna de sus versiones, así que el remix de una canción conocida queda fuera. Una reedición con el mismo audio cuenta como la misma grabación. Las equivalencias dudosas quedan pendientes de revisión.

## 6. Un pedido, varias listas

El agente convierte la conversación en una receta revisable. Los valores siguientes son propuestas para el piloto. Guardar parámetros musicales en YAML, preferencias del usuario en su perfil privado y credenciales fuera del repositorio. La prioridad es pedido explícito, perfil personal y valores predeterminados del proyecto, en ese orden.

```yaml
request:
  playlist_count: 10
  tracks_per_playlist: 30
  genres: auto
  moods: []
  novelty_ratio: 0.10
  reference_period: all
  avoid_overplayed: true
  allow_new_artists: true
  allow_adjacent_genres: true
  sequencing: gradual
limits:
  max_tracks_per_artist_per_list: 2
  max_tracks_per_album_per_list: 2
  max_tracks_per_artist_in_batch: 6
  max_lists_per_recording: 2  # Ejemplo de límite explícito. Omitir para usar el modo automático.
engine:
  strategy: auto
  clusters: auto
  seed: 42
publication:
  destination: apple_music
  on_unavailable: skip
```

Modos iniciales de novedad sugeridos para el pedido. Biblioteca 0 %, familiar 10 %, equilibrado 30 %, exploración 70 % y descubrimiento 100 %. Permitir cualquier proporción intermedia y controlar por separado artistas nuevos y distancia al estilo habitual.

### Cómo proteger la calidad de todas las listas

Separar tres tareas. El agente trabaja con un resumen y una selección corta por estilo. El motor asigna IDs entre todas las listas usando las puntuaciones de cada una. El agente puede afinar la secuencia por lista y el código vuelve a validar el lote. Evitar enviar todas las candidatas de diez listas en un único prompt.

Las referencias musicales se comparten libremente. Dentro de una playlist se evita repetir grabaciones. Entre listas distintas, cada aparición adicional requiere encaje alto en todas las listas que usen la canción y se penaliza. La política automática depende del tamaño del lote. Una preferencia explícita de repetición prevalece sobre ese valor por defecto. [Política y validación](#política-automática-de-repetición-y-asignación)

1. **Estimar viabilidad.** Contar candidatos por género, novedad y artista tras aplicar las exclusiones. Con diez listas de 30 al 10 % se necesitan 270 conocidas y 30 nuevas distintas si se prohíben repeticiones. Para porcentajes fraccionarios, redondear el total del lote y distribuir el resto entre listas. Así, 15 % de 300 equivale a 45 descubrimientos, cinco listas con cuatro y cinco con cinco.
2. **Puntuar por lista.** Combinar afinidad personal, adecuación al estilo y señales de los temas de referencia. Mantener por separado el puntaje de una pista conocida y el de una inédita. Penalizar saturación y concentración de artistas solo donde corresponda.
3. **Asignar en conjunto.** Crear un contador de usos por grabación, artista y álbum. Atender primero los cupos con menos opciones y repartir en rondas. Si una grabación encaja en varias listas, reservarla para donde haya menos sustitutos. Intentar intercambios antes de declarar un faltante. Si la heurística deja huecos evitables, evaluar un optimizador de restricciones.
4. **Validar el lote.** Los límites duros y las exclusiones se comprueban por código. La coherencia, variedad de épocas y progresión son preferencias ajustables. Si solo hay 19 conocidas para un cupo de 27, mostrar el déficit y ofrecer acortar la lista, ampliar el género o sumar descubrimientos. El agente debe consultar antes de cambiar el pedido. Distinguir falta de candidatos de un fallo del algoritmo de asignación.
5. **Resolver en destino.** Informar coincidencias exactas, equivalentes confirmadas, ambiguas, ausentes y errores temporales. En la primera versión se omiten las ausentes o ambiguas y se reportan las proporciones finales. Reintentar errores transitorios con límite. En una etapa posterior, ofrecer reemplazos del mismo tipo y volver a validar todo el lote.

Al repetir una publicación, consultar primero el ID remoto y el progreso guardado. Si una escritura quedó en estado incierto, reconciliar la lista remota antes de volver a enviar pistas. Verificar orden, cantidad y duplicados cuando el destino lo permita.

**Comprobar la calidad con 3 y 10 listas.** Generar primero la mejor selección independiente de cada estilo respetando los límites internos. Comparar la puntuación de cada lista conjunta con su propia referencia independiente. Si los puntajes son positivos, medir la proporción conservada y revisar especialmente la peor lista. Favorecer primero la calidad de la más perjudicada, luego la suma del lote y la variedad. Comparar solapamiento, tiempo y cuota consumida, e invertir el orden de los pedidos para detectar si las últimas listas quedan sistemáticamente perjudicadas. Contrastar los resultados con una revisión musical de muestras.

**CP-SAT para exclusividad.** El solucionador de OR-Tools crea una variable binaria por par válido de grabación y lista. Un 1 significa incluirla. Los cupos solicitados, por ejemplo 24 conocidas y 6 descubrimientos, son máximos. El solver maximiza los cupos cubiertos y luego el encaje de la peor lista y el puntaje total. Respeta los topes por artista, álbum y grabación. Si se agota el tiempo, se conserva la mejor solución encontrada bajo los mismos límites. [Guía de CP-SAT](https://developers.google.com/optimization/cp/cp_solver)

### Publicación y verificación por destino

**Versión solicitada.** Buscar la misma grabación en el territorio de destino, incluida otra edición del álbum si corresponde al mismo audio. Si solo se encuentra otra mezcla o la versión estándar de un *movie mix*, evaluarla como candidata distinta y volver a comprobar que encaje y cumpla el cupo de novedad. Con `on_unavailable: skip`, omitir la versión solicitada si falta y explicar el motivo. Una sustitución se registra de forma explícita cuando esté habilitada.

**Preferencia de contenido.** Permitir excluir ediciones censuradas y preferir la original sin censura cuando existan ambas. Para Apple Music, comprobar `contentRating` de la pista concreta y rechazar sustituciones marcadas `clean` cuando esta preferencia esté activa. En Spotify, `explicit: false` también puede significar que el estado es desconocido. Las pistas originalmente sin contenido explícito pueden entrar. Si la única opción está censurada o la identidad de una alternativa es ambigua, omitir e indicar el motivo en el informe. Conservar la versión y el estado de contenido verificados en destino. [Versiones y calificaciones en Apple Music](https://developer.apple.com/documentation/applemusicapi/managing-content-ratings-alternate-versions-and-equivalencies) · [Ficha de pista en Spotify](https://developer.spotify.com/personal/documentation/web-api/reference/get-track)

Priorizar una integración estructurada que pueda crear, añadir y volver a leer las pistas con autorización del usuario. Implementar el contrato en la CLI para reutilizarlo desde Codex o Claude Code. Si conviene, un servidor MCP local puede exponer esas mismas operaciones a los agentes. MCP requiere un adaptador que acceda al servicio y conserve las credenciales localmente. [Arquitectura de MCP](https://modelcontextprotocol.io/docs/learn/architecture)

| Servicio | Crear y añadir | Comprobar |
|---|---|---|
| Spotify | `POST /v1/me/playlists` con visibilidad privada y `POST /v1/playlists/{id}/items` en lotes de hasta 100. | `GET /v1/playlists/{id}/items` paginado. Validar permisos de lectura y escritura, cuenta y límites del proyecto. [Crear](https://developer.spotify.com/documentation/web-api/reference/create-playlist) · [Añadir](https://developer.spotify.com/documentation/web-api/reference/add-items-to-playlist) · [Leer](https://developer.spotify.com/documentation/web-api/reference/get-playlists-items) |
| Apple Music | `POST /v1/me/library/playlists` con pistas o `POST /v1/me/library/playlists/{id}/tracks`. | Consultar la relación `tracks` de la lista de biblioteca, recorrer páginas y tolerar demoras de sincronización con reintentos acotados. Requiere acceso de desarrollador y autorización del usuario. [Crear](https://developer.apple.com/documentation/applemusicapi/create-a-new-library-playlist) · [Añadir](https://developer.apple.com/documentation/applemusicapi/add-tracks-to-a-library-playlist) · [Leer](https://developer.apple.com/documentation/applemusicapi/get-a-library-playlist) |

Con la interfaz gráfica como alternativa, volver a abrir la lista y comparar lo observable. Registrar por separado las pistas enviadas y las verificadas. Comparar identidad, versión, orden y multiplicidad contra la propuesta original. Solo mostrar OK cuando coincida el contenido completo. Si se detectan omisiones, extras, duplicados o diferencias de orden, detallar únicamente los problemas. Una lectura incompleta se marca como pendiente. Ejemplos independientes de salida:

```text
OK        Spotify      30/30 verificadas · orden correcto
PARCIAL   Apple Music  28/30 verificadas
  #07  Mar de Papel — Patio      Sin coincidencia en el territorio
  #19  Río Sur — Andén           Versión ambigua
PENDIENTE Apple Music  30 enviadas · verificación incompleta
```

Guardar el detalle privado por pista desde la primera publicación para reanudar e incorporar retroalimentación futura. No imprimir credenciales, respuestas completas ni una línea por éxito. El denominador siempre es la cantidad solicitada. Si se omiten dos pistas, el informe debe decir 28/30 aunque se hayan agregado correctamente las 28 disponibles. En una segunda etapa, `on_unavailable: replace_similar` buscará sustituciones y conservará el registro de cada reemplazo.

## 7. Experiencia de uso con Codex o Claude Code

**Una conversación de entrada, tres etapas recuperables.** El usuario abre el repo y pide «Prepara mi historial y ayúdame a armar playlists». El agente identifica lo que ya existe y conduce el flujo. Quien prefiera dividirlo puede iniciar otro chat y pedir «Continúa la última ejecución». Los tres roles comparten archivos y contratos. El flujo básico funciona sin depender de que un cliente pueda crear otros chats o delegar tareas.

| Etapa | Trabajo del agente | Resultado local propuesto |
|---|---|---|
| Preparar | Detectar formatos, validar cobertura, importar, perfilar y resumir anomalías. | Base y resumen del perfil con fecha de corte. |
| Curar | Interpretar la intención, proponer géneros con evidencia, pedir solo decisiones pendientes y validar el lote. | Receta, candidatos seleccionados, orden, motivos y advertencias. |
| Publicar | Resolver el destino solicitado, mostrar omisiones, ejecutar la publicación autorizada y verificarla. | Informe por destino, ID remoto y registro de resultados. |

En el hito 6, crear en la raíz `AGENTS.md` con el flujo compartido y un `CLAUDE.md` mínimo que importe `@AGENTS.md` para clientes que lo necesiten. Mantener las reglas en un solo sitio. Documentar cómo reconocer el estado, qué comandos ejecutar, qué campos puede consultar el agente y cuándo pedir al usuario una decisión. El README tendrá un recorrido corto para principiantes y una alternativa manual por etapa. [Codex](https://learn.chatgpt.com/docs/agent-configuration/agents-md) · [Claude Code](https://code.claude.com/docs/en/memory)

Pedido de entrada una vez implementado el flujo:

> Hola, quiero preparar mi historial musical y crear playlists personalizadas. Reutiliza mi perfil si ya está listo, propón estilos basados en mi historial y pregúntame cuánta música nueva quiero descubrir y dónde quiero guardar las listas.

El modelo principal se elige en el cliente. Las instrucciones del repositorio guían la conversación y no garantizan cambios de modelo ni creación de chats independientes. En clientes compatibles, la delegación explícita a subagentes con perfiles propios es una mejora opcional. Medir su costo frente al flujo de un único agente y evitar que dos agentes publiquen la misma lista. [Modelos](https://learn.chatgpt.com/docs/models) · [Subagentes](https://learn.chatgpt.com/docs/agent-configuration/subagents)

Comandos disponibles para la preparación y la lista histórica.

```sh
garden prepare --source spotify --input "data/Spotify Extended Streaming History"
garden profile
garden forgotten --from-year 2018 --to-year 2021 --output data/playlists/favoritas.json
```

Ejemplos para hitos posteriores.

```sh
garden generate --recipe data/requests/diez-estilos.yaml
garden status
garden resume --run demo-01
garden publish --run demo-01 --destination apple_music --dry-run
```

**Continuidad.** Mantener `data/runs/<run_id>/state.json` con versión del perfil, huella de los insumos, receta, semilla, versión del motor, último lote confirmado, pendientes, errores y próxima acción. Guardar de forma atómica después de cada bloque de trabajo, también durante el enriquecimiento. Si otra sesión continúa la tarea, validar las versiones y consultar el estado antes de ejecutar. Si se agotó la cuota del modelo, retomar cuando vuelva a haber capacidad. Abrir otro chat puede renovar el contexto disponible, pero no repone una cuota de cuenta.

**Modelo y costo.** Empezar con Sol alto para implementar y con Sol medio para etiquetar casos pendientes en lotes pequeños y curar listas. Para evaluar Luna alto, comparar una muestra idéntica con etiquetas revisadas, midiendo errores, capacidad de dejar casos desconocidos, tiempo y consumo. Reservar Astra para ambigüedades o curaduría exigente si mejora los resultados. El código calcula métricas, resuelve IDs y valida cupos. Son recomendaciones ajustables según disponibilidad. [Modelos](https://learn.chatgpt.com/docs/models)

**Cuándo evaluar una API de IA.** Mantener el piloto en el harness con la cuota de cada usuario. Reabrir la decisión si se requiere ejecución desatendida, una aplicación web independiente o si el volumen medido de clasificación justifica automatizarla fuera del chat. Antes de contratar, comparar costo por lote, tiempo, calidad y cobertura sobre la misma muestra. Las llamadas a una API de IA tienen facturación separada. Una clave de Last.fm y la autorización para publicar en un servicio musical cumplen funciones distintas. [Planes de Codex](https://learn.chatgpt.com/docs/pricing)

## 8. Cómo saber si mejora el recomendador

La evaluación cuantitativa es automática. La evaluación personal se reserva para comprobar aspectos que el registro no puede revelar, como si una transición se siente extraña, una recomendación sorprende o una lista resulta repetitiva.

### Prueba A · Volver a escuchar

1. Congelar el historial al 31 de diciembre de 2023. Generar perfiles y candidatos usando exclusivamente información disponible hasta ese día. Comparar sobre las mismas canciones elegibles y con desempate estable.
2. Obtener las primeras 100 de cada método. Tomar como señal futura que el usuario escuche una canción al menos 30 segundos en tres días distintos de 2024. Medir cuántas de las 100 cumplen la condición. Este criterio se puede ajustar antes de la prueba.
3. Comparar cantidad de reproducciones significativas, días distintos y días ponderados por antigüedad. Repetir con cortes progresivos. Medir precisión, recuperación de pistas conocidas, artistas distintos y posición de los aciertos. Evitar elegir parámetros con el mismo período que se usará para la evaluación final.

### Prueba B · Continuar una sesión

Aprender relaciones solo con la ventana de entrenamiento. Al observar la primera canción de cada sesión de prueba, recomendar hasta diez de otros artistas. Mirar las tres posiciones siguientes y descartar las del artista inicial. Excluir sesiones sin objetivos restantes. Contar un acierto por sesión si se anticipó al menos una de esas pistas. Reportar cuántas sesiones tienen vecinos disponibles y cuántas contienen algún objetivo elegible ya conocido. Comparar el conteo de reproducciones, los días recientes y dos variantes que priorizan hasta cinco o hasta diez vecinos y completan los espacios restantes con días recientes.

**Protocolo del piloto.** En A y B se usaron eventos de audio con URI de pista y al menos 30 segundos, días UTC, cortes al inicio de 2023, 2024 y 2025 y la URI como identidad provisional. La prueba B ordenó por hora final y separó sesiones ante brechas mayores a 30 minutos. Se usó el nombre del artista del álbum como aproximación al artista. Los cortes ya explorados sirven para desarrollar el método. Reservar un período todavía no evaluado para la validación final y reportar cualquier cambio de fuente o cobertura.

### Prueba C · Descubrir música

Excluir cualquier grabación ya registrada al corte. Congelar candidatos y señales externas disponibles en esa fecha y contrastar recomendaciones con primeras escuchas y retornos posteriores. Si solo se conocen las etiquetas, relaciones o disponibilidades de hoy, etiquetar el ejercicio como aproximado. No construir el universo de candidatos usando exclusivamente los descubrimientos futuros. Si falta un catálogo histórico fiable, registrar recomendaciones de hoy y medirlas en la próxima exportación. Una canción ausente en el futuro pudo no haberse mostrado al usuario.

### Memoria de recomendaciones

Desde la primera publicación guardar un ID local, fecha, pedido, lista, posición, grabación, novedad en ese momento, motivo, versión del motor y estado real por destino. El prefijo visible `[LG]` es opcional. El registro local y los IDs remotos permiten reconocer listas aunque se renombren.

En una etapa posterior cruzar solo pistas publicadas con escuchas posteriores a 7, 30 y 90 días. Distinguir recomendaciones previas, exposición confirmada, repetición en días distintos, respuestas explícitas y ausencia de evidencia. Si la exportación omite la playlist de origen, solo podemos afirmar que la canción se escuchó después. No atribuir automáticamente el descubrimiento a Listening Garden ni tratar una ausencia como rechazo.

## 9. Plan de implementación y criterios de cierre

| Estado | Hito | Se considera terminado cuando… |
|---|---|---|
| [x] | 0. Inspección inicial de Spotify | Se revisaron estructura, cobertura temporal, señales problemáticas y densidad. Se probaron referencias preliminares en memoria. |
| [x] | 1. Importación local | `garden prepare` concilia totales por tipo y omite campos de conexión. La reimportación real coincidió con la primera carga y las huellas de los archivos originales coincidieron antes y después. Las pruebas sintéticas cubren solapamiento, multiplicidad y entrega corrupta. |
| [x] | 2. Perfil y primera lista histórica | `garden profile` distingue rachas, persistencia y exposición breve. `garden forgotten` produjo una lista de 30 pistas y se comprobó cada motivo contra los eventos importados. Las pruebas sintéticas cubren los patrones, las fechas de corte y la actividad de otra grabación del mismo artista. |
| [x] | 3. Evaluación reproducible | `garden evaluate` ejecuta A y B por corte, guarda un informe privado y registra los parámetros utilizados. La validación usa tres cortes del piloto y una ventana parcial posterior. |
| [x] | 4. Enriquecimiento y descubrimiento | `garden discover` recupera metadatos con procedencia, reutiliza caché y contrasta candidatas con el historial. Hito cerrado tras la revisión final del fix. Se comprobó en vivo la búsqueda por título y artista y una consulta ampliada de 30 grabaciones. |
| [x] | 5. Generación de lotes | Se validaron lotes de 3 y 10 listas de 30 pistas con repetición limitada, exclusividad y orden inverso. Se compararon la heurística y CP-SAT con las mismas candidatas, y las reglas de búsqueda en pop alternativo, hip hop y electrónica. |
| [x] | 5.5. Consolidación y calidad musical | Se revisan ediciones antes de elegir olvidadas y se recalcula la novedad sobre el historial completo. Los lotes admiten solo conocidas, contemplan coprincipales y validan topes, faltantes y huellas. Hay pruebas de fallos parciales, reintentos y selección individual. |
| [ ] | 6. Agente y reanudación | Con instrucciones compartidas y un único pedido, el usuario puede interrumpir el flujo y retomarlo desde otro chat sin repetir trabajo confirmado. |
| [ ] | 7. Resolución y publicación | Verificar éxito completo, omisión, versión ambigua, reintento y lectura incompleta. Informar por destino con resumen y solo excepciones. La prueba manual previa en ambas apps acredita el flujo de interfaz con una pista. Falta validar la integración del proyecto. |
| [ ] | 8. Otras fuentes y portabilidad | Con una exportación de Apple Music se valida su esquema, se incorporan eventos y se resuelven coincidencias entre servicios. Otra persona puede repetir el flujo con sus propios datos. |
| [ ] | 9. Mejora basada en evidencia | Se comparan resultados posteriores, grupos, embeddings y sustituciones opcionales. Se incorporan únicamente mejoras justificadas para el perfil y la tarea. |

**Orden flexible.** El adaptador de Apple puede adelantarse en cuanto haya una muestra. La memoria de publicación se captura en el hito 7, aunque su análisis espere al 9.

### Segunda etapa opcional · Curaduría con fuentes externas

Después de escuchar el piloto del hito 4, identificar qué referencias y descubrimientos encajaron con el ambiente pedido. Si el usuario considera que la selección se aleja de lo que buscaba, puede optar por probar una segunda pasada con descripciones editoriales y reseñas públicas de las pistas candidatas. El objetivo es mejorar la selección en pedidos subjetivos como «para manejar de noche, envolvente pero con ritmo».

- Buscar evidencia para la grabación concreta. Guardar el enlace y distinguir las descripciones de la pista, las del artista y las inferencias del agente. Si la evidencia solo describe al artista o la versión es dudosa, marcar el ambiente como incierto.
- Probar ambas variantes con el mismo pedido, las mismas referencias iniciales y el mismo cupo de descubrimientos. Comparar cuáles pondría el usuario en ese contexto y registrar su decisión antes de incorporar esta capa al flujo habitual.

Esta mejora se evalúa después del piloto y su adopción queda a criterio del usuario. El cierre del hito 4 depende de obtener candidatas identificables con un vínculo explicable a las referencias.

### Evidencia de cierre de los hitos 1 y 2

- El 28 de diciembre de 2026 se ejecutó la CLI con Python 3.14 y DuckDB 2.0.1. La validación leyó la entrega real dos veces, verificó la conciliación por tipo y el manifiesto SHA-256 y comparó los perfiles de ambas cargas. El informe `data/validacion-hitos-1-2.json` y la lista resultante quedaron bajo `data/`, excluida de Git.
- La primera selección histórica usa 2018–2021 y un corte que coincide con el último día disponible en la exportación. Para cada pista se recalcularon sus días en el período, su última escucha significativa y la actividad reciente de otra pista del artista. Las pruebas versionadas generan su propia exportación sintética.
- La importación reemplaza en una transacción la entrega activa de la fuente seleccionada. Cada archivo aporta un conteo de ocurrencias por ID, instante UTC y milisegundos. En caso de solapamiento se conserva la mayor multiplicidad observada en un solo archivo. El ID inicial distingue las pistas por fuente. La tabla `recording_ids` permite asociar equivalencias verificadas en un hito posterior.
- Las consultas usan días UTC y el último día importado como corte predeterminado. La actividad de un artista se aproxima por el nombre de artista de álbum disponible al corte. La selección ordena por días históricos, cantidad de escuchas significativas y antigüedad de la última escucha. Los umbrales son configurables.
- La revisión de QA añadió dos reglas. Una entrega con filas inválidas conserva el historial activo salvo autorización explícita con `--allow-invalid`. La etiqueta `persistent` exige escuchas significativas en dos o más años calendario y al menos 30 días entre la primera y la última.

### Evidencia de cierre del hito 3

- Se compararon 2023, 2024 y 2025 con sus respectivos cortes del 31 de diciembre anterior. Después se ejecutaron los mismos parámetros sobre enero a noviembre de 2026. Los informes agregados quedan en `data/evaluation/` y registran fechas solicitadas y observadas, parámetros e identificación del manifiesto de entrada.
- Para A, los días con peso de recencia conservaron la mayor proporción de aciertos en los cuatro cortes. También concentraron el top 100 en menos artistas. Se mantienen como primera referencia para el gusto actual, con la variedad de artistas como métrica aparte.
- Para B, la variante de hasta cinco vecinos mejoró levemente frente a la recencia en tres de las cuatro ventanas, con una cobertura de vecinos inferior a la mitad de las sesiones. La recencia queda como referencia general y el método de hasta cinco vecinos como opción experimental para sugerencias dependientes de una pista inicial.
- La evaluación mide repeticiones observadas en Spotify. Un ID distinto puede representar la misma grabación, el orden puede reflejar playlists o autoplay y el último período tiene cobertura parcial. Ninguna prueba mide directamente la calidad percibida de una playlist de redescubrimiento.

### Primer piloto del hito 4

- La CLI resolvió una grabación de referencia por MBID en MusicBrainz, consultó LB Radio por artista y resolvió los títulos en lote. El cruce usó la base DuckDB de solo lectura. Solo se enviaron a los catálogos los términos públicos de la referencia y los identificadores devueltos por los proveedores.
- La CLI agrupa resultados con el mismo MBID. Ante un ISRC compartido con título y crédito compatibles, solo confirma la equivalencia si las fichas de MusicBrainz apuntan al mismo MBID. El informe conserva las fuentes, separa coincidencias conocidas de posibles variantes y deja los IDs sin ficha aparte. La ausencia de coincidencia depende de los identificadores y metadatos disponibles en el historial.
- La repetición con la misma referencia reutilizó todas las respuestas con cero llamadas HTTP. El buscador por título y artista respondió `503` en la sesión de prueba. El comando terminó correctamente al indicar el MBID confirmado. Las pruebas sintéticas cubren la selección estándar por texto, las dos consultas del catálogo, los duplicados, la caché y los reintentos.
- El informe privado mide cobertura por género de referencia y distingue etiquetas de grabación, lanzamiento y artista. La prueba solo cubre una referencia. La curaduría final, la disponibilidad en el servicio de destino y la preferencia contra ediciones censuradas se comprueban en sus etapas respectivas.
- El cliente amplió de tres a ocho los intentos ante fallos transitorios y conserva `--mbid` como alternativa a la búsqueda por texto. Cuando tampoco se pueda resolver la referencia con la ficha pública, el [README explica el cruce local con DuckDB](README.md#buscar-un-mbid-con-el-csv-de-musicbrainz) y enlaza el [índice oficial de descargas](https://data.metabrainz.org/pub/musicbrainz/canonical_data/). Si en el futuro se usa para todo el historial, medir la cobertura y revisar las versiones ambiguas antes de reutilizar sus MBID.

### QA del hito 4

Se corrigieron los cuatro casos reproducidos por QA.

- Un título abreviado con crédito compatible queda como `possible_version`. Una coincidencia de título con un artista distinto puede seguir siendo candidata nueva.
- Un ISRC compartido activa la revisión de las fichas. Si los MBID siguen siendo distintos o el proveedor falla, se conservan ambas versiones, incluida una variante de la referencia.
- La consulta se detiene antes de pedir recomendaciones si la ficha del `--mbid` corresponde a otro título o crédito.
- El cliente valida las respuestas de catálogo antes de guardarlas y al leer entradas anteriores. Una entrada inválida se ignora y puede reemplazarse con una respuesta válida.

Pasaron las 14 pruebas automatizadas. En la base privada abierta en solo lectura, «Sunflower» con título corto y crédito compatible quedó como `possible_version`.

La validación en vivo completó la búsqueda por título y artista con «Die for You». «Do I Wanna Know?» y «Around the World» tenían varias coincidencias por texto y se probaron con el MBID de sus grabaciones de álbum. Cada repetición reutilizó la caché con cero llamadas HTTP. Estos conteos corresponden a las respuestas de esa sesión y pueden variar entre consultas en vivo.

| Referencia | Fichas resueltas | Sin coincidencia en el historial | De esas, con etiquetas de grabación |
|---|---:|---:|---:|
| Joji | 8 | 5 | 0 |
| Arctic Monkeys | 8 | 4 | 2 |
| Daft Punk | 8 | 5 | 1 |

ListenBrainz también devolvió respuestas inválidas de forma intermitente. El comando informó el error y una ejecución posterior completó el flujo. La disponibilidad en el destino y las reservas para completar el cupo se validarán en los hitos de generación y publicación.

**Cierre del hito 4.** En la revisión final del fix `a8a49c4` pasaron las 16 pruebas automatizadas. Se verificó que el cruce con el historial se recalcula con el título y el crédito de la ficha confirmada, que un `503` permite seguir consultando las fichas válidas de la caché y que la radio rechaza filas con MBID inválido. En vivo se resolvieron 7 de 8 fichas con la búsqueda por título y artista y 30 de 30 con la consulta ampliada. Ambas repeticiones conservaron el informe con cero solicitudes HTTP.

### Primer piloto del hito 5

- Se generó una playlist de 30 pistas con 24 conocidas y 6 descubrimientos a partir del historial real. Se eligió R&B alternativo y pop alternativo como contexto del piloto. Las conocidas se eligieron por recencia entre artistas preseleccionados, con un mínimo de tres días de escucha de al menos 30 segundos. La lista y sus reservas respetaron el límite de dos pistas por artista según el crédito normalizado.
- Se guardaron 15 resultados de radio para cinco referencias y tres tamaños de consulta. La captura compartida costó 35 solicitudes HTTP y tuvo tres aciertos de caché. La comparación se reprodujo sin conexión con un máximo de cinco consultas de radio por estrategia. El costo en la tabla cuenta consultas de radio, cuyos tamaños de respuesta pueden diferir.
- Cada estrategia empieza con las mismas dos consultas de referencia. Después decide si cambia de artista, amplía una consulta que ya aportó opciones o atiende el estilo con menos descubrimientos seleccionados. Las tres pruebas mantuvieron fijo el pedido de 24 conocidas y 6 descubrimientos. Se variaron las reservas y la evidencia mínima de estilo para observar qué pasa cuando dos consultas son insuficientes.

| Regla candidata | 2 reservas, admite etiqueta de artista | 8 reservas, admite etiqueta de artista | 2 reservas, exige etiqueta de grabación o lanzamiento |
|---|---:|---:|---:|
| Alternar referencias con parámetros fijos | 2 | 4 | 5 |
| Pedir más pistas por artista | 2 | 3 | 3 |
| Pedir más artistas relacionados | 2 | 3 | 4 |
| Cambiar de referencia si no aporta cupos | 2 | 3 | 3 |
| Priorizar el estilo menos cubierto | 2 | 4 | 5 |

Todas cubrieron el pedido y las reservas de cada escenario. En el caso base seleccionaron los mismos seis descubrimientos. Con evidencia de grabación o lanzamiento, pedir más pistas por artista y cambiar de referencia si no aporta eligieron la misma ampliación y completaron el cupo en tres consultas. Con ocho reservas, pedir más artistas también completó en tres consultas y sus seis descubrimientos quedaron concentrados en pop alternativo. El balance de subestilos se registró como observación, porque la receta no fijó un reparto obligatorio.

Como política inicial de comparación se conserva la alternancia de referencias. Ampliar pistas por artista queda como candidata para cuando falten cupos con evidencia más fuerte. Los resultados provienen de una captura y un pedido con variaciones. La afinidad percibida al escuchar y la disponibilidad en el destino quedan pendientes. La receta, la captura y los informes se guardaron bajo `data/pilot/`. Pasaron las 16 pruebas automatizadas, incluidas las nuevas de comparación con presupuesto compartido, ausencia de relleno con candidatas débiles y reserva de cupos para conocidas.

### Piloto de tres playlists del hito 5

- `garden batch` valida candidatas de una receta editorial contra DuckDB y las capturas de descubrimiento. Asigna las pistas en conjunto, prioriza los cupos con menos opciones y prueba intercambios si quedan huecos. La receta de prueba evaluó el encaje de cada pista en su ambiente del 1 al 5. En este piloto, la segunda aparición requiere al menos 4 en ambas listas y recibe una penalización de medio punto.
- Se probaron «Para llorar», «Manejo nocturno melancólico» y «Manejo nocturno motivado» con el historial real. Cada lista completó 24 conocidas y 6 descubrimientos, con un máximo de dos pistas por artista en cada lista. Las candidatas se revisaron editorialmente usando el historial y metadatos disponibles. El encaje subjetivo y la disponibilidad en el destino quedan por confirmar.
- El lote con repetición limitada produjo 89 canciones distintas en 90 cupos. La única repetición fue «Die For You», con encaje de 5 en las dos listas melancólicas. En modo exclusivo se obtuvieron 90 canciones distintas y también se cubrieron todos los cupos.
- Con repetición limitada, el peor puntaje del lote conservó el 100 % de la selección independiente según la receta. Con exclusividad, la lista melancólica de manejo conservó el 99,3 %. Invertir el orden de las tres listas reprodujo la selección con repetición limitada. Se conservaron las recetas y los resultados privados bajo `data/pilot/`.

### Validación de diez playlists y comparación de asignadores

- Tras integrar el cierre del hito 4, se reprocesaron las dos capturas anteriores y se añadieron referencias de urbano, hip hop, soul, indie y pop. Las cuatro capturas reunieron 60 consultas de radio resueltas. Se reutilizaron las tres recetas iniciales y se sumaron siete ambientes. Cada lista mantuvo el pedido de 24 conocidas y 6 descubrimientos.
- La heurística y CP-SAT recibieron la misma receta, las mismas candidatas y los mismos topes por grabación, artista y álbum. Como referencia por lista se calculó su mejor selección independiente con CP-SAT. El porcentaje indica cuánto de ese puntaje editorial conserva la lista más afectada dentro del lote. Los tiempos incluyen el límite de 10 segundos por etapa del solver.

| Restricción | Asignador | Cupos | Apariciones repetidas | Peor lista frente a su selección independiente | Tiempo (s) |
|---|---|---:|---:|---:|---:|
| Hasta dos apariciones | Heurística | 300 | 26 | 99,30 % | 0,73 |
| Hasta dos apariciones | CP-SAT | 300 | 23 | 99,31 % | 10,87 |
| Exclusividad | Heurística | 300 | 0 | 93,92 % | 0,64 |
| Exclusividad | CP-SAT | 300 | 0 | 96,67 % | 11,08 |

- Invertir el orden dio las mismas selecciones con ambos asignadores y ambas restricciones. CP-SAT demostró el máximo de cupos y el mejor piso de encaje bajo las restricciones, con precisión de 0,01 puntos porcentuales. La etapa de mejorar la suma de puntajes y las repeticiones terminó con una solución factible dentro del tiempo asignado. En este experimento se usó OR-Tools 9.15 en un entorno temporal. La integración opcional en la CLI se documenta a continuación.
- Se repitió la comparación de reglas de búsqueda con el mismo presupuesto de cinco consultas por escenario. En hip hop, la regla fija y ampliar pistas por artista cubrieron seis descubrimientos y dos reservas en tres consultas. La ampliación aportó seis artistas distintos frente a cinco. En electrónica, la regla fija consiguió cinco descubrimientos y cero reservas en cuatro consultas. Ampliar pistas o artistas cubrió seis descubrimientos y dos reservas en tres consultas. Priorizar el estilo menos cubierto encontró seis artistas en cinco consultas, con cero reservas. Se conserva la regla fija como referencia para comparar, con la ampliación como candidata cuando falten cupos.
- Los informes, las recetas y el comparador quedaron en `data/pilot/`. Los puntajes reflejan el encaje editorial de este piloto. La verificación por destino corresponde al hito 7.

### Política automática de repetición y asignación

Las tablas del hito 5 recogen experimentos históricos anteriores al cierre del 5.5. Los resultados vigentes se registran al final de esta sección.

- Con 2–3 listas se usa exclusividad y se prueba CP-SAT. Con 4–9 se parte con la heurística exclusiva. Si quedan cupos libres o el peor puntaje relativo cae por debajo del 97 %, se prueba el solver. Si persiste el problema, se consideran hasta dos apariciones y se acepta ese resultado solo si cubre más cupos o logra un mejor puntaje para la peor lista con los mismos cupos. El 97 % es un umbral inicial del piloto. Con 10 o más listas se usa la heurística con hasta dos apariciones. Desde el hito 5.5, una lista aprovecha la referencia independiente si mejora cobertura o encaje.
- El argumento `--max-lists-per-recording` tiene prioridad sobre `limits.max_lists_per_recording` en la receta. Cualquiera de los dos prevalece sobre el tamaño del lote. Si se exige exclusividad, el modo automático conserva ese límite incluso si quedan vacantes. El extra opcional `solver` habilita la búsqueda de CP-SAT con tres segundos por resolución, incluidas las referencias individuales. Si el solver falta o no mejora al asignador inicial, se puede conservar la heurística con los mismos límites. El informe registra el método y la política efectivos.
- Se probaron las primeras 3, 5 y 10 listas de la receta privada y las mismas capturas, con 24 conocidas y 6 descubrimientos por lista. Los porcentajes siguientes comparan con la selección independiente de la CLI para cada lista. La comparación histórica de asignadores usó selecciones independientes optimizadas con CP-SAT.

| Pedido | Método efectivo | Cupos | Grabaciones repetidas | Peor puntaje relativo |
|---|---|---:|---:|---:|
| 3, automático | CP-SAT con exclusividad | 90/90 | 0 | 99,31 % |
| 5, automático | CP-SAT con exclusividad | 150/150 | 0 | 97,90 % |
| 10, automático | Heurística con repetición limitada | 300/300 | 26 | 99,30 % |
| 3, permitir repeticiones | Heurística con repetición limitada | 90/90 | 1 | 100 % |
| 10, exigir exclusividad | CP-SAT con exclusividad | 300/300 | 0 | 97,30 % |

En el lote de cinco, CP-SAT recuperó suficiente encaje para mantener la exclusividad. La prueba sintética también cubre el caso en que permitir repeticiones llena un cupo faltante y confirma que una exclusividad explícita se respeta en ese mismo escenario.

### QA del hito 5

- El lote y el piloto resuelven cadenas de identificadores equivalentes antes de contar descubrimientos. Una coincidencia conocida o dudosa bloquea todo el grupo. Al comparar reglas, el cruce de identidad es común a toda la captura y cada regla obtiene candidatas de las rondas que consulta.
- El tope por álbum usa el MBID de lanzamiento cuando existe, independientemente del crédito de cada pista. Si falta, se agrupa por título y crédito de álbum normalizados, con el artista de la pista como aproximación si falta el crédito. Se puede usar el mismo tope que un lanzamiento identificado si hay un único MBID para esa combinación. El informe indica la cobertura y cuenta las pistas sin datos de álbum. El lote también aplica los límites de la receta por artista, álbum y lote, y rechaza campos desconocidos. Una captura inválida informa el nombre del archivo y su campo.
- El perfil, el piloto y el lote convierten a día UTC en la consulta de historial. El corte y el mínimo de días se calculan con la misma regla aunque DuckDB esté configurado en otra zona. Las pruebas sintéticas cubren escuchas alrededor de medianoche y álbumes homónimos de artistas distintos, con y sin MBID.
- CP-SAT optimiza cada referencia individual para medir la calidad del lote y aplicar el umbral de 97 %. El informe marca si se obtuvo un óptimo o una estimación. La ejecución de QA obtuvo referencias óptimas para todas las listas.

Se repitieron los lotes con el mismo historial y las mismas candidatas, agregando los lanzamientos recuperados de ListenBrainz. Se completaron 90/90, 150/150 y 300/300 cupos con 24 conocidas y 6 descubrimientos por lista. Invertir las diez listas y el orden de las capturas conservó el resultado. Las 60 apariciones de descubrimiento del lote automático de diez tuvieron datos de álbum. Al exigir exclusividad se completaron los 300 cupos sin repeticiones y el peor puntaje relativo fue 96,67 % con la referencia independiente optimizada.

En electrónica, con las mismas respuestas de radio y cinco consultas como presupuesto, la regla fija obtuvo cinco descubrimientos y cero reservas en cuatro consultas. Ampliar pistas por artista obtuvo seis descubrimientos y dos reservas en tres consultas. Los informes privados están bajo `data/pilot/qa-hito-5/`.

En la segunda ronda de QA, se reprodujo el problema de zona horaria con la receta de diez listas y las capturas guardadas. Antes de la corrección, 8 de 10 listas variaron en pistas o en su orden entre UTC y `America/Santiago`. Después, los lotes de 3, 5 y 10 dieron las mismas selecciones en ambas zonas y completaron 90/90, 150/150 y 300/300 cupos, respectivamente. La comparación de electrónica devolvió el mismo informe en ambas zonas con el presupuesto de cinco consultas simuladas sobre la captura. Pasaron 30 pruebas automatizadas.

### Hito 5.5 · Consolidación y calidad musical

**Revisión del 31 de diciembre de 2026.** Punto de partida `6e2c6f6`. Los ID exactos preservan grabaciones y métricas. Una segunda comparación de títulos y créditos detecta versiones dudosas sin mezclar conteos. Una reproducción en una cuenta acredita actividad. El reconocimiento personal y el gusto requieren evidencia adicional.

| Módulo | Responsabilidad |
|---|---|
| `identity.py` y `recordings.py` | Normalizar títulos, conservar créditos y contrastar identidades, versiones y alias. |
| `candidates.py` | Preparar conocidas y externas, documentar ediciones, ordenar y componer la salida. |
| `snapshots.py` y `pilot.py` | Validar y reclasificar capturas al corte, separar errores y reintentar consultas pendientes. |
| `batch.py` y `batch_solver.py` | Repartir los cupos, contar coprincipales y conservar la mejor solución individual. |
| `validation.py` y `runs.py` | Verificar las restricciones tras la selección o una reordenación. Registrar huellas de historial, receta y capturas, parámetros, versiones y día UTC. |

**Resultados verificados sobre la exportación local.** Dos importaciones en una base temporal reprodujeron 404.999 eventos, 32.729 IDs y 7.828 ediciones con tres días significativos. La reducción de eventos requiere `--allow-smaller`. Los aciertos de recencia por ID en las ventanas 2023 a 2026 parcial se mantuvieron en 97, 90, 92 y 92 de 100.

Para olvidadas de 2018–2021 al 4 de noviembre de 2026 se pasó de 22 coincidencias recientes en 30 puestos a cero, y de dos puestos duplicados a cero. Quedaron 157 candidatas. El filtro revisa otras ediciones antes de limitar la selección y exige otra canción del artista.

**Prueba de lote.** Receta de diez listas, 24 conocidas y 6 descubrimientos por lista, cuatro capturas locales de repetición, días UTC y OR-Tools 9.15.6755. Las seis candidatas inicialmente sospechosas de un mismo estilo se sustituyeron. Las 60 apariciones externas del nuevo lote automático corresponden a 51 MBID distintos. La verificación de identidad es conservadora y no demuestra que nadie haya oído una pista por otras vías.

| Pedido | Cupos | Repetidas | Peor encaje relativo |
|---|---:|---:|---:|
| 3 automático | 90/90 | 0 | 99,31 % |
| 5 automático | 150/150 | 0 | 97,90 % |
| 10 automático | 300/300 | 26 | 99,30 % |
| 10 exclusivo | 300/300 | 0 | 96,64 % |
| 10 solo conocidas, 24 por lista | 240/240 | 19 | 99,13 % |

El encaje mide conservación de la puntuación editorial. Las 649 candidatas iniciales tenían notas de 4 o 5. El agente del hito 6 deberá justificar y contrastar la preselección. Invertir entradas y cambiar entre UTC y Santiago conservó las selecciones y el orden para 3, 5 y 10. Las cuatro capturas de repetición tuvieron 60 respuestas válidas y 26 fichas sin resolver. Con las cuatro capturas originales, 22 consultas fallidas dejan 280/300 puestos. Se informa cobertura parcial además del número de vacantes.

**Verificación local.** Pasaron 41 pruebas con solver, y 40 con una omitida en el entorno sin solver. La prueba de reintento empleó un proveedor simulado. No hubo consultas en vivo ni publicación en esta revisión. Los JSON originales y las capturas previas siguen intactos.

**Prueba de entrada del hito 6.** Pedir 30 temas de R&B y pop, seis sin registro, sin una receta editorial previa. Interrumpir tras la captura y reanudar desde otro chat. Verificar las huellas, regenerar solo las etapas afectadas y ejecutar `validate-batch` después de ordenar. Repetir con 100 % conocidas sin red. Distinguir falta de candidatas, fallos de proveedor y problemas de asignación. La publicación corresponde al hito 7.

## 10. Registro de decisiones

| Hito | Motivo | Decisión y revisión pendiente |
|---|---|---|
| Diseño inicial | El historial incluye reproducciones breves y señales cuya calidad varía por año. | Separar exposición de afinidad. Revisar umbrales y cobertura por fuente antes de puntuar. |
| Exploración | La recurrencia reciente funcionó bien para recuperar favoritas. Los vecinos tuvieron resultados variables. | Usar días ponderados como referencia para gusto actual. Evaluar vecindad por tarea y perfil. |
| Portabilidad | Las cuentas tienen territorios y catálogos diferentes. | Mantener el catálogo personal independiente del destino. Omitir e informar faltantes en la primera versión. |
| Uso compartido | La sesión puede terminar y los usuarios tienen distintas herramientas. | Guardar estado privado y contratos estables entre etapas. Compartir instrucciones y datos ficticios. |
| Curaduría por lotes | Un reparto secuencial puede agotar las opciones de los últimos estilos. | Compartir referencias, puntuar por estilo y repartir IDs en conjunto. Probar repeticiones limitadas y medir el efecto. |
| Publicación | Un envío aceptado puede quedar incompleto. | Leer de vuelta, conciliar por destino y mostrar solo excepciones. Guardar memoria desde el primer envío. |
| Modelo de ejecución | Se busca una experiencia sencilla para uso personal. | Una conversación por defecto. Evaluar API de IA por autonomía, aplicación web o volumen demostrado. |
| Hitos 1 y 2 | Reimportación y motivos comprobados con la exportación local. | Persistir eventos y un manifiesto de archivos de origen. Calcular las métricas al consultar para permitir cortes reproducibles. La equivalencia entre servicios queda en el hito 8. |
| Hito 3 | Los rankings y las sugerencias de sesión responden a objetivos distintos. | Mantener días ponderados por recencia como referencia general. Evaluar hasta cinco vecinos cuando haya pista inicial y evidencia suficiente. |
| Hito 4 | Cerrado el 29 de diciembre de 2026. QA final del fix `a8a49c4` con 16 pruebas y una consulta ampliada de 30/30 fichas. | Confirmar equivalencias por identidad de grabación y retener versiones dudosas. Un remix sin registro puede contar como descubrimiento fuera del modo estricto. La cobertura de etiquetas de grabación sigue siendo irregular. |
| Hito 5 | Los lotes de 3, 5 y 10 llenaron todos sus cupos. Se comprobó la prioridad de preferencias explícitas. | Aplicar la política automática por tamaño y usar CP-SAT como extra opcional para exclusividad. |
| Hito 5.5 · 31 dic 2026 | Las ediciones de una misma plataforma ya producen falsos descubrimientos y olvidadas. | Adelantar la detección de versiones sin fusionar IDs por texto. Mantener la integración de Apple y la equivalencia entre servicios en el hito 8. |

Al cerrar cada hito, actualizar su estado y añadir una fila con fecha, decisión, evidencia, restricciones pendientes y referencia al cambio. Conservar mediciones, ejemplos personales y reportes de cada ejecución bajo `data/`. El roadmap documenta el comportamiento compartido del proyecto.
