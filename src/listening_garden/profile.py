"""Métricas reproducibles y selección histórica a partir de las escuchas."""

from collections import defaultdict
from datetime import date, timedelta

import duckdb

from .identity import compact, principal_keys, selection_keys
from .importing import manifest_fingerprint
from .runs import run_manifest


MIN_PLAY_MS = 30_000
HALF_LIFE_DAYS = 180
MIN_PERSISTENT_SPAN_DAYS = 30
RECENT_ORDER = "recent_score DESC, meaningful_days DESC, recording_id"

# Los cortes son inclusivos y las consultas usan días UTC.
UTC_DAY = "(played_at AT TIME ZONE 'UTC')::DATE"
HISTORY = f"""
WITH history AS (
    SELECT *, {UTC_DAY} AS day, played_ms >= ? AS meaningful
    FROM plays WHERE {UTC_DAY} <= ?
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
    latest, = db.execute(f"SELECT max({UTC_DAY}) FROM plays").fetchone()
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
    # Evaluar todas las ediciones antes de limitar la selección. Mantener sus
    # métricas separadas y vetar coincidencias recientes incluso bajo otro ID.
    rows = dictionaries(db.execute(HISTORY + """
        , stats AS (
            SELECT recording_id,
                   count(DISTINCT day) FILTER (WHERE day BETWEEN ? AND ?) AS period_days,
                   count(*) FILTER (WHERE day BETWEEN ? AND ?) AS period_plays,
                   max(day) AS last_listen
            FROM history WHERE meaningful GROUP BY recording_id
        )
        SELECT stats.*, title, artist, album, identifiers
        FROM stats JOIN credits USING (recording_id)
        JOIN (
            SELECT recording_id, list(struct_pack(source := source, id := source_track_id)
                   ORDER BY source, source_track_id) AS identifiers
            FROM recording_ids GROUP BY recording_id
        ) USING (recording_id)
        WHERE title IS NOT NULL AND artist IS NOT NULL
        ORDER BY period_days DESC, period_plays DESC, last_listen ASC, recording_id
    """, [min_ms, anchor, start, end, start, end]))

    artists = {compact(track["artist"]) for track in rows}
    latest = {}
    recent = defaultdict(list)
    for track in rows:
        track["principal_keys"] = list(principal_keys(track["artist"], artists))
        for pair in selection_keys(track):
            latest[pair] = max(latest.get(pair, date.min), track["last_listen"])
            if track["last_listen"] >= artist_since:
                recent[pair[1]].append((pair[0], track["last_listen"]))

    used = set()
    matches = []
    for track in rows:
        if track["period_days"] < min_days:
            break
        keys = selection_keys(track)
        last_song = max(latest[pair] for pair in keys)
        if last_song > forgotten_before or used.intersection(keys):
            continue
        other = max((day for title, artist in keys for other_title, day in recent[artist]
                     if other_title != title), default=None)
        if other is None:
            continue
        used.update(keys)
        matches.append({**track, "artist_last_listen": other, "last_compatible_listen": last_song})

    candidate_count = len(matches)
    matches = matches[:limit]
    for position, track in enumerate(matches, start=1):
        track["position"] = position
        track["novelty_at_selection"] = "rediscovery"
        track["reason"] = (
            f'{track["period_days"]} días de escucha en {from_year}–{to_year}. '
            f'Última escucha significativa de esta edición el {track["last_listen"]}. '
            f'Última escucha compatible el {track["last_compatible_listen"]}. '
            f'Otra canción del artista tuvo una escucha significativa el {track["artist_last_listen"]}.'
        )

    return {
        "run": run_manifest("forgotten", manifest_fingerprint(db), anchor, {}, [], {
            "from_year": from_year, "to_year": to_year, "min_ms": min_ms, "min_days": min_days,
            "forgotten_days": forgotten_days, "artist_days": artist_days, "limit": limit,
        }),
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
