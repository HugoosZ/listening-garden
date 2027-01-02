# Listening Garden

## Qué es Listening Garden

Listening Garden es una herramienta local para crear playlists a partir de tu historial de escucha. Cargas tu historial una vez y reutilizas el perfil para distintos pedidos. Tú eliges la proporción de canciones conocidas y descubrimientos.

> Quiero 30 canciones de R&B y pop para manejar de noche. Que 24 sean de mi historial y 6 sean descubrimientos.

Listening Garden distingue entre una canción que repetiste diez veces en una tarde y otra a la que volviste durante diez días. Para encontrar tus favoritas actuales, da más peso a los días recientes. Para recuperar las olvidadas, busca canciones que escuchabas con frecuencia en una época y que llevan tiempo fuera de tu rotación. Para explorar música nueva, parte de canciones de referencia, consulta MusicBrainz y ListenBrainz y aparta las coincidencias dudosas con tu historial.

### Cómo obtener tu historial

Listening Garden está pensado para Spotify y Apple Music. Puedes solicitar el historial de cada servicio por separado. Si usas ambos, pide las dos exportaciones para cubrir las escuchas de cada plataforma. Inicia sesión en cada portal con la cuenta que usas para escuchar música.

- **Spotify** · En [Privacidad de la cuenta](https://www.spotify.com/account/privacy/), busca la opción de descarga de datos y solicita el **historial de reproducción ampliado**. Cuando recibas el ZIP, descomprímelo y usa la carpeta que contiene los archivos `Streaming_History_*.json`. [Qué incluye la exportación de Spotify](https://support.spotify.com/es/article/understanding-your-data/)
- **Apple Music** · En [Datos y privacidad de Apple](https://privacy.apple.com/), solicita una copia de tus datos y selecciona la categoría que incluye la actividad de Apple Music. La disponibilidad depende de tu región. [Cómo solicitar una copia a Apple](https://support.apple.com/es-es/102208)

**Compatibilidad actual.** Ya puedes [importar el historial de Spotify](#preparar-el-historial). Si usas Apple Music, conserva su exportación por separado. La importación de Apple Music y la combinación de ambos historiales están previstas en el [hito 8](ROADMAP.md#9-plan-de-implementación-y-criterios-de-cierre).

### Qué puedes hacer hoy

- [Recuperar favoritas olvidadas](#recuperar-favoritas-olvidadas) de una época concreta entre artistas que todavía escuchas.
- [Explorar descubrimientos](#buscar-descubrimientos-a-partir-de-una-canción) a partir de una canción que te gusta.
- [Armar varias playlists en conjunto](#armar-varias-playlists-en-conjunto) con una receta JSON. Puedes fijar cuántas canciones nuevas quieres y limitar las repeticiones por artista, álbum y canción.

El resultado es un archivo JSON local con las canciones, el motivo de cada elección y los cupos que quedaron libres. Tu historial se procesa en tu equipo. Al buscar descubrimientos, se envían a los catálogos externos los datos de las referencias necesarias para la consulta.

La creación de listas por conversación y la reanudación entre chats están en desarrollo. La publicación en servicios de música figura en la [hoja de ruta](ROADMAP.md).

## Instalar

Requiere Python 3.11 o superior. Desde la raíz del repositorio:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .
```

## Preparar el historial

```sh
.venv/bin/garden prepare --source spotify --input "data/Spotify Extended Streaming History"
.venv/bin/garden profile
```

Indica la carpeta que contiene los JSON originales `Streaming_History_*.json`. Usa la **entrega completa**. Una importación válida vuelve a construir las escuchas activas de Spotify en `data/garden.duckdb`. El resumen informa los registros leídos, clasificados, excluidos, solapados y conservados. Si reimportas los mismos archivos, obtendrás los mismos conteos.

Si hay registros inválidos, `prepare` detiene la importación y conserva el historial activo. Tras revisar la entrega, puedes repetir el comando con `--allow-invalid` para activar los registros válidos y omitir las filas inválidas. Si baja el número de eventos activos de esa fuente, revisa la cobertura y usa `--allow-smaller` solo cuando la reducción sea intencional. Ambos controles son independientes. Un archivo JSON ilegible o una entrega sin pistas de audio válidas sigue impidiendo la importación.

`profile` muestra métricas agregadas. Agrega `--top 10` para ver tus canciones con mayor recurrencia reciente. Los indicadores `concentrated`, `persistent` y `brief_exposure` describen patrones de escucha. La etiqueta `persistent` requiere escuchas significativas en al menos dos años calendario y un intervalo de al menos 30 días entre la primera y la última.

## Recuperar favoritas olvidadas

```sh
.venv/bin/garden forgotten --from-year 2018 --to-year 2021 --limit 30 \
  --output data/playlists/favoritas-olvidadas.json
```

Por defecto, una candidata debe tener escuchas de al menos 30 segundos en tres días distintos del período elegido. Su última escucha significativa debe quedar al menos 365 días atrás, y debe haber una escucha significativa de otra canción de su artista en los últimos 90 días. La lista incluye identificadores, métricas y un motivo por canción. Si ya existe el archivo de salida, elige un nombre nuevo.

Antes de aplicar el límite, se descartan otras ediciones compatibles escuchadas recientemente y se exige actividad en una canción distinta del artista. `last_listen` describe la edición y `last_compatible_listen` considera otros IDs compatibles. Se conservan los ID y eventos originales.

Los tres umbrales se ajustan con `--min-days`, `--forgotten-days` y `--artist-days`. Tanto `profile` como `forgotten` admiten `--min-play-ms` y `--as-of AAAA-MM-DD`. El corte es inclusivo y usa días UTC. Por defecto se toma la fecha del último evento importado, lo que permite repetir el pedido aunque pase el tiempo.

## Evaluar el recomendador

Para comparar las estrategias del recomendador con tu historial, ejecuta:

```sh
.venv/bin/garden evaluate --cutoff 2023-12-31 --through 2024-12-31 \
  --output data/evaluation/2024.json
```

El corte incluye el último día disponible para formar los rankings y aprender relaciones. La evaluación va desde el día siguiente hasta `--through`, inclusive. Las fechas usan UTC. El comando lee DuckDB en modo de solo lectura y escribe un informe agregado. Para repetirlo, indica un archivo de salida nuevo.

- `returning` compara tres listas de hasta 100 pistas conocidas. Un `hit` es una pista que escuchaste en al menos tres días de la ventana de evaluación. Compara los aciertos, su posición en el ranking y la cantidad de artistas distintos. `recall_known` mide qué fracción de las pistas recurrentes que ya conocías quedó en la lista.
- `session` muestra cuántas veces alguna de hasta diez sugerencias coincidió con una de las tres posiciones posteriores a la primera pista, al evaluar canciones de otros artistas. `recent_days` usa favoritas recientes. `neighbors_5` y `neighbors_10` usan primero hasta cinco o diez pistas que aparecían cerca de la inicial en sesiones anteriores y completan con favoritas recientes. `plays` usa el conteo histórico.

Los dos experimentos usan escuchas de al menos 30 segundos por defecto y agrupan por ID interno. El informe muestra las fechas con escuchas observadas, la cobertura de cada experimento y los parámetros utilizados.

## Buscar descubrimientos a partir de una canción

```sh
.venv/bin/garden discover --title "Die for You" --artist Joji \
  --output data/discovery/joji.json
```

MusicBrainz resuelve la grabación y sus géneros. ListenBrainz devuelve grabaciones del artista de referencia y de artistas relacionados. El comando cruza sus metadatos con el historial local y reporta pistas conocidas, posibles variantes y pistas sin coincidencia. Incluye la procedencia y la cobertura de etiquetas por separado para grabación, lanzamiento y artista. La recomendación de ListenBrainz se basa en el artista de referencia y el informe todavía requiere curaduría y verificación en el destino.

El cliente hace hasta ocho intentos por consulta ante errores transitorios. Se detiene al recibir una respuesta válida y respeta `Retry-After` cuando el proveedor lo indica. Si el proveedor pide esperar más de diez segundos, la consulta termina para poder retomarla más tarde.

Las coincidencias plausibles por título abreviado, tildes, puntuación, guiones o invitados y crédito compatible quedan como `possible_version`. Estas dudas excluyen candidatas del cupo de descubrimientos sin fusionar grabaciones. Una coincidencia de texto puede ocultar versiones diferentes. Los lotes y el piloto vuelven a comprobar las capturas contra el historial al corte, incluidas las exposiciones breves. Las advertencias de identidad previas se conservan. Cuando dos MBID comparten título, crédito e ISRC, el comando consulta MusicBrainz. Solo agrupa los IDs que apuntan a la misma grabación y conserva ambos si siguen siendo distintos o falta confirmación.

El tamaño de la consulta se controla con `--max-artists` y `--per-artist`. Los valores predeterminados sirven para un piloto. Si quedan pocas candidatas, puedes ampliar la consulta o usar otra referencia de un artista que represente el estilo. La búsqueda por rondas hasta llenar el cupo de la playlist queda en el roadmap.

Si falla el buscador por texto o la coincidencia es ambigua, abre la ficha de la grabación exacta en MusicBrainz y copia el identificador que aparece después de `/recording/` en la URL. Pásalo con `--mbid` para saltar la búsqueda por texto. La CLI comprueba que la ficha corresponda al título y al crédito indicados. Para el piloto de Joji se usó `--mbid 90703a64-dd81-49db-95d4-e51f606a5e9c`. Las consultas restantes requieren una respuesta en caché o acceso al proveedor.

El informe y la caché quedan bajo `data/` si se usa la base predeterminada y la salida del ejemplo. La caché conserva siete días las respuestas exitosas y el informe cuenta las consultas HTTP y los aciertos de caché. Si repites el pedido, indica otro archivo de salida.

### Buscar un MBID con el CSV de MusicBrainz

Si el agente tampoco puede resolver la referencia mediante la ficha pública, puede usar el CSV local. Para prepararlo, abre el [índice de descargas de MetaBrainz](https://data.metabrainz.org/pub/musicbrainz/canonical_data/), elige una edición fechada, descarga el archivo `.tar.zst` y extrae `canonical_musicbrainz_data.csv` bajo `data/`. El paquete verificado en diciembre de 2026 ocupa alrededor de 2 GB comprimido. Si el agente carece de acceso web, puedes proporcionarle el CSV ya extraído o indicarle el MBID desde la ficha pública.

Con DuckDB, compara `recording_name` y `artist_credit_name` con el título y el crédito de la referencia. Usa `release_name` si conoces el lanzamiento. Si la coincidencia identifica la versión solicitada, pasa el `recording_mbid` a `garden discover --mbid` junto al título y el artista. Si quedan varias versiones plausibles, conserva las opciones para revisión. El CSV ofrece grabaciones canónicas con cobertura variable para mezclas y ediciones específicas. El cruce se hace localmente y las consultas de descubrimiento siguen usando la caché o el proveedor. [Columnas y alcance del CSV](https://musicbrainz.org/doc/Canonical_MusicBrainz_data)

## Probar una playlist de 30 pistas

Prepara una receta JSON con `references` y `styles`. Cada referencia lleva `title`, `artist` y `style`, y puede incluir un `mbid` confirmado. Usa al menos dos artistas distintos. En `styles`, cada nombre de estilo apunta a una lista de etiquetas equivalentes. Puedes indicar `known_artists` para acotar las favoritas por artista y `exclude_mbids` para omitir grabaciones concretas.

```sh
.venv/bin/garden capture-discovery --recipe data/pilot/receta.json \
  --output data/pilot/captura.json
.venv/bin/garden pilot --recipe data/pilot/receta.json --capture data/pilot/captura.json \
  --known 24 --new 6 --reserves 2 --budget 5 --min-style-scope release_group \
  --output data/pilot/playlist.json
```

`capture-discovery` consulta los catálogos y guarda los resultados de los tres tamaños de búsqueda por referencia. `pilot` compara las estrategias sin conexión sobre la misma captura y la misma entrega del historial. El presupuesto es un máximo de consultas de **radio por estrategia**. El costo de preparar la captura, incluidos los reintentos y las fichas de metadatos, se informa aparte.

Si una captura falla parcialmente, reutiliza las consultas de radio exitosas en un archivo nuevo. Mantén el mismo historial, corte, orden de referencias y tamaños. Solo se vuelven a pedir las referencias necesarias y las consultas ausentes o fallidas. Las fichas sin resolver dentro de una consulta exitosa se contabilizan aparte. Para actualizarlas hay que repetir la captura sin `--retry-from`.

```sh
.venv/bin/garden capture-discovery --recipe data/pilot/receta.json \
  --retry-from data/pilot/captura.json --output data/pilot/reintento.json
```

El resumen separa `failed_references`, `failed_queries`, `valid_queries` y `unresolved`. El detalle se conserva en el informe local. Si ninguna estrategia obtiene una respuesta de radio válida, `best_in_pilot` queda en `null`.

Las conocidas se ordenan por recencia ponderada y requieren escuchas de al menos 30 s en tres días distintos. El perfil, el piloto y los lotes agrupan las escuchas y aplican el corte de la misma forma, con días UTC. Las nuevas requieren ausencia de una coincidencia conocida o dudosa en el historial y alguna etiqueta compatible con la receta. Por defecto basta una etiqueta de artista. Con `--min-style-scope release_group` se exige evidencia de grabación o grupo de lanzamiento. El informe guarda los cupos logrados, las reservas, el resultado de cada ronda y la lista propuesta. La disponibilidad de las pistas queda pendiente de verificar en el servicio de destino.

## Armar varias playlists en conjunto

`garden batch` recibe una receta JSON con `playlists`. Cada entrada tiene `name`, `known` y `discoveries`. Para fijar una edición usa `recording_id` de `garden profile --top 100`. Si añades `title` y `artist`, deben coincidir. También puedes usar solo título y artista. Si hay varias ediciones elegibles, `edition_policy` en la raíz de la receta admite `recent` (predeterminado, elige por recencia e informa las opciones) o `require_id` (deja la elección pendiente). Los descubrimientos llevan `mbid` y se verifican contra las capturas de `capture-discovery`. Cada candidata incluye `fit` de 1 a 5 y `reason` para justificar su encaje en esa playlist.

```sh
.venv/bin/garden batch --recipe data/pilot/lote-receta.json \
  --capture data/pilot/captura.json --known 24 --new 6 \
  --output data/pilot/lote.json
```

Para una lista local de 30 conocidas usa `--known 30 --new 0` y omite `--capture`. Cuando un cupo es cero puedes omitir su colección en la receta. Para una lista de descubrimientos usa `--known 0 --new 30` con las capturas. La evidencia de una conocida incluye días, última fecha significativa e inicios tras el fin de otra pista o tras un avance. Estos datos describen la actividad de la cuenta. El gusto y el reconocimiento personal siguen siendo inciertos.

Cuando dejas la política de repetición en automático, `garden batch` usa el tamaño del pedido.

| Cantidad de playlists | Política automática |
|---|---|
| 1 | Se conserva la mejor selección individual disponible, incluido el resultado de CP-SAT si mejora la cobertura o el encaje. |
| 2–3 | Exclusividad. Usa CP-SAT si está disponible. |
| 4–9 | Empieza con exclusividad y la heurística. Si quedan vacantes o la peor lista conserva menos del 97 % de su puntaje independiente, intenta mejorar con CP-SAT. Si persiste el problema, considera hasta dos apariciones si gana cupos o mejora el puntaje de la peor lista con los mismos cupos. |
| 10 o más | Usa la heurística y admite hasta dos apariciones. |

Una preferencia explícita prevalece sobre el tamaño. Usa `--max-lists-per-recording 1` para exigir exclusividad o `--max-lists-per-recording 2` para permitir repeticiones. También puedes indicarlo en `limits.max_lists_per_recording` en la receta JSON. El argumento de la CLI tiene prioridad si se proporcionan ambos. Las apariciones repetidas requieren un encaje de al menos 4 de 5 en cada lista y reciben una penalización de medio punto.

En `limits` puedes fijar `max_tracks_per_artist_per_list`, `max_tracks_per_album_per_list`, `max_tracks_per_artist_in_batch` y `max_lists_per_recording` con enteros positivos. Los campos desconocidos se informan como error. El tope por artista incluye coprincipales respaldados por créditos estructurados o por artistas individuales del historial, y deja fuera a invitados marcados con ft. o feat. Si el crédito completo se conoce como una unidad, se respeta salvo evidencia estructurada. El tope de álbum usa el MBID del lanzamiento cuando está disponible. Si falta el MBID, se agrupa por título y artista del álbum normalizados, usando el crédito de la pista como aproximación si falta el del álbum. El informe cuenta las pistas sin datos para comprobar el tope.

Para activar CP-SAT, instala el extra opcional con `.venv/bin/python -m pip install -e '.[solver]'`. El solver optimiza las referencias independientes y puede asignar un lote exclusivo según la política de la tabla. Cada resolución tiene un presupuesto de tres segundos. Si el solver falta o se agota el tiempo, se conserva la mejor asignación encontrada. El informe registra en `independent_status` si la referencia individual es óptima o si el puntaje es una estimación.

El informe local incluye las canciones, la política y el asignador efectivos, los cupos sin cubrir, las repeticiones y el puntaje de cada playlist frente a su selección independiente. Los descubrimientos se cotejan con todo el grupo de identificadores vinculados antes de ocupar un cupo. La disponibilidad en el servicio de destino queda pendiente de verificar.

### Validar el resultado

`validation` indica cupos solicitados, seleccionados y únicos. `capture_health` informa la cobertura de las fuentes por separado. Si faltan cupos, `deficit` distingue cobertura incompleta del catálogo, insuficiencia local demostrada y posibles restricciones globales o límites de la búsqueda. El cociente de encaje compara puntuaciones editoriales. No predice la probabilidad de que te guste la lista.

Para reordenar, actualiza también `position` desde 1. Comprueba las pistas, cuotas, topes y repetición contra la misma receta y capturas. El comando lee el informe sin modificarlo ni ejecutar de nuevo el solver. Si cambian las entradas, la versión de identidad o el entorno registrado, genera un lote nuevo. Las capturas antiguas siguen siendo utilizables con el mismo historial.

```sh
.venv/bin/garden validate-batch --recipe data/pilot/lote-receta.json \
  --capture data/pilot/captura.json --report data/pilot/lote.json
```

## Pruebas sintéticas

```sh
.venv/bin/python -m unittest discover -s tests -v
```

Las pruebas crean una exportación ficticia y una base temporal. Consulta el [roadmap](ROADMAP.md) para el alcance y la evidencia de cada hito.
