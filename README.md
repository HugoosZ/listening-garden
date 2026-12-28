# Listening Garden

Importa tu historial extendido de Spotify y genera una lista local de favoritas olvidadas. La selección combina recurrencia en la época solicitada, tiempo desde la última escucha y actividad reciente del artista.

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

Si hay registros inválidos, `prepare` detiene la importación y conserva el historial activo. Tras revisar la entrega, puedes repetir el comando con `--allow-invalid` para activar los registros válidos y omitir las filas inválidas. Un archivo JSON ilegible o una entrega sin pistas de audio válidas sigue impidiendo la importación.

`profile` muestra métricas agregadas. Agrega `--top 10` para ver tus canciones con mayor recurrencia reciente. Los indicadores `concentrated`, `persistent` y `brief_exposure` describen patrones de escucha. La etiqueta `persistent` requiere escuchas significativas en al menos dos años calendario y un intervalo de al menos 30 días entre la primera y la última.

## Recuperar favoritas olvidadas

```sh
.venv/bin/garden forgotten --from-year 2018 --to-year 2021 --limit 30 \
  --output data/playlists/favoritas-olvidadas.json
```

Por defecto, una candidata debe tener escuchas de al menos 30 segundos en tres días distintos del período elegido. Su última escucha significativa debe quedar al menos 365 días atrás, y debe haber una escucha significativa de otra canción de su artista en los últimos 90 días. La lista incluye identificadores, métricas y un motivo por canción. Si ya existe el archivo de salida, elige un nombre nuevo.

Los tres umbrales se ajustan con `--min-days`, `--forgotten-days` y `--artist-days`. Tanto `profile` como `forgotten` admiten `--min-play-ms` y `--as-of AAAA-MM-DD`. El corte es inclusivo y usa días UTC. Por defecto se toma la fecha del último evento importado, lo que permite repetir el pedido aunque pase el tiempo.

## Pruebas

```sh
.venv/bin/python -m unittest discover -s tests -v
```

Las pruebas crean una exportación ficticia y una base temporal. Consulta el [roadmap](ROADMAP.md) para el alcance y la evidencia de cada hito.
