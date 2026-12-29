"""Métricas reproducibles y selección histórica a partir de las escuchas."""

from datetime import date, timedelta

import duckdb


MIN_PLAY_MS = 30_000
HALF_LIFE_DAYS = 180
MIN_PERSISTENT_SPAN_DAYS = 30
RECENT_ORDER = "recent_score DESC, meaningful_days DESC, recording_id"

# Los cortes son inclusivos y las consultas usan días UTC.
HISTORY = """
WITH history AS (
    SELECT *, played_at::DATE AS day, played_ms >= ? AS meaningful
    FROM plays WHERE played_at::DATE <= ?
),
credits AS (
    SELECT recording_id,
           first(title ORDER BY played_at DESC, source, source_track_id, occurrence)
               FILTER (WHERE title IS NOT NULL) AS title,
           first(album_artist ORDER BY played_at DESC, source, source_track_id, occurrence)
               FILTER (WHERE album_artist IS NOT NULL) AS artist,
           first(album ORDER BY played_at DESC, source, source_track_id, occurrence)
               FILTER (WHERE album IS NOT NULL) AS album
    FROM history GROUP BY recording_id
)
"""

TRACK_STATS = """
, daily AS (
    SELECT recording_id, day, count(*) AS events, sum(played_ms) AS milliseconds,
           countif(meaningful) AS meaningful_events
    FROM history GROUP BY recording_id, day
),
track_stats AS (
    SELECT recording_id, sum(events)::BIGINT AS events,
           sum(milliseconds)::BIGINT AS played_ms,
           sum(meaningful_events)::BIGINT AS meaningful_events,
           countif(meaningful_events > 0) AS meaningful_days,
           count(DISTINCT year(day)) FILTER (WHERE meaningful_events > 0) AS meaningful_years,
           max(meaningful_events) AS peak_day_events,
           min(day) FILTER (WHERE meaningful_events > 0) AS first_meaningful_day,
           max(day) FILTER (WHERE meaningful_events > 0) AS last_meaningful_day,
           sum(pow(2, -(CAST(? AS DATE) - day) / ?) ORDER BY day)
               FILTER (WHERE meaningful_events > 0) AS recent_score
    FROM daily GROUP BY recording_id
)
"""

PROFILE_STATS = """
, artist_stats AS (
    SELECT lower(credits.artist) AS artist_key,
           count(DISTINCT history.day) FILTER (WHERE history.meaningful) AS meaningful_days
    FROM history JOIN credits USING (recording_id)
    WHERE credits.artist IS NOT NULL
    GROUP BY artist_key
),
signals AS (
    SELECT *,
           CASE WHEN meaningful_days = 0 THEN 'brief_exposure'
                WHEN meaningful_years >= 2
                     AND last_meaningful_day - first_meaningful_day >= ? THEN 'persistent'
                WHEN meaningful_days <= 3 AND peak_day_events >= 3
                     AND 2 * peak_day_events >= meaningful_events THEN 'concentrated'
                ELSE 'other' END AS listening_pattern
    FROM track_stats
)
"""


def cutoff(db: duckdb.DuckDBPyConnection, as_of: date | None) -> date:
    db.execute("SET TimeZone = 'UTC'")
    latest, = db.execute("SELECT max(played_at::DATE) FROM plays").fetchone()
    if latest is None:
        raise ValueError("Importa un historial con garden prepare antes de consultar el perfil.")
    return as_of if as_of is not None else latest


def dictionaries(result: duckdb.DuckDBPyConnection) -> list[dict]:
    columns = [column[0] for column in result.description]
    return [dict(zip(columns, row)) for row in result.fetchall()]


def summarize(db: duckdb.DuckDBPyConnection, as_of: date | None, min_ms: int, top: int) -> dict:
    anchor = cutoff(db, as_of)
    parameters = [min_ms, anchor, anchor, HALF_LIFE_DAYS, MIN_PERSISTENT_SPAN_DAYS]
    totals, = dictionaries(db.execute(HISTORY + TRACK_STATS + PROFILE_STATS + """
        SELECT (SELECT min(day) FROM history) AS first_day,
               (SELECT max(day) FROM history) AS last_day,
               coalesce(sum(events), 0)::BIGINT AS events,
               coalesce(sum(meaningful_events), 0)::BIGINT AS meaningful_events,
               count(*) AS recordings,
               (SELECT count(*) FROM artist_stats) AS artists,
               countif(meaningful_days >= 3) AS recordings_with_three_days,
               countif(listening_pattern = 'brief_exposure') AS brief_exposure,
               countif(listening_pattern = 'persistent') AS persistent,
               countif(listening_pattern = 'concentrated') AS concentrated
        FROM signals
    """, parameters))
    report = {
        "as_of": anchor,
        "day_timezone": "UTC",
        "min_play_ms": min_ms,
        "half_life_days": HALF_LIFE_DAYS,
        **totals,
    }
    if top:
        report["top_tracks"] = dictionaries(db.execute(HISTORY + TRACK_STATS + PROFILE_STATS + f"""
            SELECT recording_id, title, artist, album, events, played_ms,
                   meaningful_days, meaningful_years, peak_day_events,
                   last_meaningful_day, recent_score, listening_pattern
            FROM signals JOIN credits USING (recording_id)
            WHERE meaningful_days > 0
            ORDER BY {RECENT_ORDER}
            LIMIT ?
        """, [*parameters, top]))
    return report


def forgotten(
    db: duckdb.DuckDBPyConnection,
    *,
    from_year: int,
    to_year: int,
    as_of: date | None,
    min_ms: int,
    min_days: int,
    forgotten_days: int,
    artist_days: int,
    limit: int,
) -> dict:
    anchor = cutoff(db, as_of)
    start = date(from_year, 1, 1)
    end = min(date(to_year, 12, 31), anchor)
    if start > end:
        raise ValueError("El período histórico debe comenzar antes del final y del corte.")
    forgotten_before = anchor - timedelta(days=forgotten_days)
    artist_since = anchor - timedelta(days=artist_days - 1)
    matches = dictionaries(db.execute(HISTORY + """
        , eligible AS (
            SELECT recording_id,
                   count(DISTINCT day) FILTER (WHERE day BETWEEN ? AND ?) AS period_days,
                   count(*) FILTER (WHERE day BETWEEN ? AND ?) AS period_plays,
                   max(day) AS last_listen
            FROM history WHERE meaningful
            GROUP BY recording_id
            HAVING period_days >= ? AND last_listen <= ?
        ),
        recent_artist_tracks AS (
            SELECT lower(artist) AS artist_key, recording_id, max(day) AS artist_last_listen
            FROM history JOIN credits USING (recording_id)
            WHERE meaningful AND day >= ? AND artist IS NOT NULL
            GROUP BY artist_key, recording_id
            QUALIFY row_number() OVER (
                PARTITION BY artist_key ORDER BY artist_last_listen DESC, recording_id
            ) <= 2
        ),
        ranked AS (
            SELECT e.recording_id, c.title, c.artist, c.album, e.period_days,
                   e.period_plays, e.last_listen, max(a.artist_last_listen) AS artist_last_listen,
                   count(*) OVER () AS candidate_count
            FROM eligible AS e JOIN credits AS c USING (recording_id)
            JOIN recent_artist_tracks AS a
                ON lower(c.artist) = a.artist_key AND e.recording_id <> a.recording_id
            WHERE c.title IS NOT NULL
            GROUP BY ALL
            ORDER BY period_days DESC, period_plays DESC, last_listen ASC, e.recording_id
            LIMIT ?
        )
        SELECT ranked.*,
               (
                   SELECT list(
                       struct_pack(source := ids.source, id := ids.source_track_id)
                       ORDER BY ids.source, ids.source_track_id
                   )
                   FROM recording_ids AS ids WHERE ids.recording_id = ranked.recording_id
               ) AS identifiers
        FROM ranked
        ORDER BY period_days DESC, period_plays DESC, last_listen ASC, recording_id
    """, [
        min_ms, anchor, start, end, start, end, min_days, forgotten_before, artist_since, limit,
    ]))

    candidate_count = matches[0]["candidate_count"] if matches else 0
    for position, track in enumerate(matches, start=1):
        del track["candidate_count"]
        track["position"] = position
        track["novelty_at_selection"] = "rediscovery"
        track["reason"] = (
            f'{track["period_days"]} días de escucha en {from_year}–{to_year}. '
            f'Última escucha significativa de la canción el {track["last_listen"]}. '
            f'Otra canción del artista tuvo una escucha significativa el {track["artist_last_listen"]}.'
        )

    return {
        "name": f"Favoritas olvidadas de {from_year}–{to_year}",
        "as_of": anchor,
        "day_timezone": "UTC",
        "criteria": {
            "period_start": start,
            "period_end": end,
            "min_play_ms": min_ms,
            "min_days": min_days,
            "forgotten_days": forgotten_days,
            "artist_days": artist_days,
            "ordering": ["period_days_desc", "period_plays_desc", "last_listen_asc", "recording_id"],
        },
        "requested": limit,
        "candidate_count": candidate_count,
        "tracks": matches,
    }
