"""Compara referencias sobre dos ventanas de escucha separadas por fecha."""

from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from datetime import date, datetime, timedelta
from itertools import chain, islice
from math import fsum, log2, sqrt

import duckdb

from .profile import HALF_LIFE_DAYS, HISTORY, RECENT_ORDER, TRACK_STATS


RETURN_TOP = 100
RETURN_DAYS = 3
SESSION_TOP = 10
SESSION_GAP = timedelta(minutes=30)
NEIGHBOR_WINDOW = 3
MIN_PAIR_SESSIONS = 3
NEIGHBOR_LIMITS = (5, 10)

Play = tuple[datetime, str, str | None]


def ratio(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def evaluate_returns(rankings: dict, artists: dict, returned: set[str]) -> dict:
    eligible_returns = returned & artists.keys()
    ideal_gain = fsum(1 / log2(position + 1)
                      for position in range(1, min(RETURN_TOP, len(eligible_returns)) + 1))
    results = {}
    for method, ranking in rankings.items():
        predicted = ranking[:RETURN_TOP]
        hits = [position for position, recording in enumerate(predicted, start=1)
                if recording in returned]
        known_artists = {artists[recording] for recording in predicted if artists[recording]}
        results[method] = {
            "recommended": len(predicted),
            "hits": len(hits),
            "precision": ratio(len(hits), len(predicted)),
            "recall_known": ratio(len(hits), len(eligible_returns)),
            "ndcg": fsum(1 / log2(position + 1) for position in hits) / ideal_gain
                    if ideal_gain else None,
            "distinct_artists": len(known_artists),
        }
    return {
        "known_candidates": len(artists),
        "returned_tracks": len(returned),
        "returned_known_tracks": len(eligible_returns),
        "returned_track_coverage": ratio(len(eligible_returns), len(returned)),
        "methods": results,
    }


def sessions(plays: Iterable[Play]) -> Iterator[list[Play]]:
    session = []
    for play in plays:
        if session and play[0] - session[-1][0] > SESSION_GAP:
            yield session
            session = []
        session.append(play)
    if session:
        yield session


def learn_neighbors(training: Iterable[Play]) -> dict[str, list[str]]:
    support = Counter()
    pair_support = Counter()
    for session in sessions(training):
        support.update({recording for _, recording, _ in session})
        pairs = set()
        for position, (_, recording, artist) in enumerate(session):
            if artist is None:
                continue
            for _, other, other_artist in session[max(0, position - NEIGHBOR_WINDOW):position]:
                if recording != other and other_artist is not None and artist != other_artist:
                    pairs.add(tuple(sorted((recording, other))))
        pair_support.update(pairs)

    scored = defaultdict(list)
    for (left, right), count in pair_support.items():
        if count >= MIN_PAIR_SESSIONS:
            score = count / sqrt(support[left] * support[right])
            scored[left].append((score, right))
            scored[right].append((score, left))
    return {
        recording: [other for _, other in sorted(candidates, key=lambda pair: (-pair[0], pair[1]))]
        for recording, candidates in scored.items()
    }


def recommend(ranking: Iterable[str], artists: dict, seed: str, artist: str,
              limit: int) -> list[str]:
    eligible = (track for track in ranking
                if track != seed and artists[track] is not None and artists[track] != artist)
    return list(islice(eligible, limit))


def evaluate_sessions(test: Iterable[Play], rankings: dict, artists: dict, neighbors: dict) -> dict:
    names = ["plays", "recent_days", *(f"neighbors_{limit}" for limit in NEIGHBOR_LIMITS)]
    hits = dict.fromkeys(names, 0)
    hits_with_neighbors = dict.fromkeys(names, 0)
    suggested = dict.fromkeys(names, 0)
    evaluated = with_neighbors = reachable = skipped = 0
    for session in sessions(test):
        _, seed, artist = session[0]
        targets = {track for _, track, other_artist in session[1:NEIGHBOR_WINDOW + 1]
                   if track != seed and other_artist is not None and other_artist != artist}
        if artist is None or not targets:
            skipped += 1
            continue
        evaluated += 1
        reachable += any(artists.get(track) not in (None, artist) for track in targets)
        local = recommend(neighbors.get(seed, ()), artists, seed, artist, SESSION_TOP)
        with_neighbors += bool(local)
        recent = recommend(rankings["recent_days"], artists, seed, artist, SESSION_TOP)
        suggestions = {
            "plays": recommend(rankings["plays"], artists, seed, artist, SESSION_TOP),
            "recent_days": recent,
            **{
                f"neighbors_{limit}": list(dict.fromkeys(chain(local[:limit], recent)))[:SESSION_TOP]
                for limit in NEIGHBOR_LIMITS
            },
        }
        for method, tracks in suggestions.items():
            hit = not targets.isdisjoint(tracks)
            hits[method] += hit
            hits_with_neighbors[method] += bool(local) and hit
            suggested[method] += len(tracks)
    return {
        "evaluated_sessions": evaluated,
        "skipped_sessions": skipped,
        "sessions_with_known_target": reachable,
        "sessions_with_neighbors": with_neighbors,
        "neighbor_coverage": ratio(with_neighbors, evaluated),
        "methods": {
            method: {
                "hits": hits[method],
                "hit_rate": ratio(hits[method], evaluated),
                "hits_with_neighbors": hits_with_neighbors[method],
                "hit_rate_with_neighbors": ratio(hits_with_neighbors[method], with_neighbors),
                "mean_recommended": ratio(suggested[method], evaluated),
            }
            for method in names
        },
    }


def read_plays(db: duckdb.DuckDBPyConnection, start: date, end: date, min_ms: int
               ) -> Iterator[Play]:
    result = db.execute("""
        SELECT played_at, recording_id, album_artist
        FROM plays
        WHERE played_at::DATE BETWEEN ? AND ? AND played_ms >= ?
        ORDER BY played_at, source, source_track_id, played_ms, occurrence
    """, [start, end, min_ms])
    while rows := result.fetchmany(10_000):
        for timestamp, recording, artist in rows:
            yield timestamp, recording, artist.casefold() if artist else None


def evaluate(db: duckdb.DuckDBPyConnection, cutoff: date, through: date, min_ms: int) -> dict:
    if cutoff >= through:
        raise ValueError("--through debe ser posterior a --cutoff.")
    db.execute("SET TimeZone = 'UTC'")
    # Todas las consultas del informe deben ver la misma entrega.
    db.execute("BEGIN TRANSACTION")
    first_day, last_day = db.execute(
        "SELECT min(played_at::DATE), max(played_at::DATE) FROM plays"
    ).fetchone()
    if first_day is None or cutoff < first_day or cutoff >= last_day:
        raise ValueError("El corte requiere historial importado antes y después.")
    test_start = cutoff + timedelta(days=1)
    observed_start, observed_end = db.execute("""
        SELECT min(played_at::DATE), max(played_at::DATE)
        FROM plays WHERE played_at::DATE BETWEEN ? AND ?
    """, [test_start, through]).fetchone()
    if observed_start is None:
        raise ValueError("La ventana de evaluación no contiene escuchas importadas.")

    training = db.execute(HISTORY + TRACK_STATS + f"""
        SELECT s.recording_id, c.artist,
               row_number() OVER (ORDER BY meaningful_events DESC, s.recording_id) AS play_rank,
               row_number() OVER (ORDER BY meaningful_days DESC, s.recording_id) AS day_rank
        FROM track_stats AS s JOIN credits AS c USING (recording_id)
        WHERE meaningful_days > 0
        ORDER BY {RECENT_ORDER}
    """, [min_ms, cutoff, cutoff, HALF_LIFE_DAYS]).fetchall()
    if not training:
        raise ValueError("El historial hasta el corte no contiene escuchas que alcancen el umbral.")
    rankings = {
        "plays": [row[0] for row in sorted(training, key=lambda row: row[2])],
        "distinct_days": [row[0] for row in sorted(training, key=lambda row: row[3])],
        "recent_days": [row[0] for row in training],
    }
    artists = {recording: artist.casefold() if artist else None
               for recording, artist, _, _ in training}
    returned = {recording for recording, in db.execute("""
        SELECT recording_id FROM plays
        WHERE played_at::DATE BETWEEN ? AND ? AND played_ms >= ?
        GROUP BY recording_id
        HAVING count(DISTINCT played_at::DATE) >= ?
    """, [test_start, through, min_ms, RETURN_DAYS]).fetchall()}
    snapshot, = db.execute("""
        SELECT sha256(to_json(list(struct_pack(
            source := source, filename := filename, fingerprint := sha256,
            importer_version := importer_version
        ) ORDER BY source, filename))::VARCHAR)
        FROM import_files
    """).fetchone()

    neighbors = learn_neighbors(read_plays(db, first_day, cutoff, min_ms))
    session_results = evaluate_sessions(
        read_plays(db, test_start, through, min_ms), rankings, artists, neighbors
    )
    db.execute("COMMIT")
    return {
        "protocol_version": 1,
        "input_manifest_sha256": snapshot,
        "cutoff": cutoff,
        "test_from": test_start,
        "test_through": through,
        "observed_test_from": observed_start,
        "observed_test_through": observed_end,
        "snapshot_last_day": last_day,
        "parameters": {
            "day_timezone": "UTC",
            "identity": "recording_id",
            "min_play_ms": min_ms,
            "half_life_days": HALF_LIFE_DAYS,
            "return_top": RETURN_TOP,
            "return_min_days": RETURN_DAYS,
            "session_top": SESSION_TOP,
            "session_gap_minutes": SESSION_GAP // timedelta(minutes=1),
            "session_window": NEIGHBOR_WINDOW,
            "neighbor_min_sessions": MIN_PAIR_SESSIONS,
            "neighbor_limits": list(NEIGHBOR_LIMITS),
        },
        "returning": evaluate_returns(rankings, artists, returned),
        "session": session_results,
    }
