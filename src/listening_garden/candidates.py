"""Preparación común de candidatas y composición del resultado musical."""

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import date
import json

from . import profile
from .catalog import mbid
from .identity import artist_keys, compact, key, principal_keys, selection_keys
from .importing import manifest_fingerprint
from .recordings import RecordingIndex
from .snapshots import diagnostics, refresh_queries, validate_snapshot


MIN_KNOWN_DAYS = 3


def known_tracks(db, as_of: date) -> list[dict]:
    tracks = profile.dictionaries(db.execute(profile.HISTORY + profile.TRACK_STATS + f"""
        SELECT credits.recording_id, title, artist, album, meaningful_days, recent_score,
               first_meaningful_day, last_meaningful_day,
               starts.after_track, starts.after_skip, starts.significant_events,
               (SELECT list(struct_pack(source := ids.source, id := ids.source_track_id)
                            ORDER BY ids.source, ids.source_track_id)
                FROM recording_ids AS ids WHERE ids.recording_id = credits.recording_id) AS identifiers
        FROM track_stats JOIN credits USING (recording_id)
        JOIN (
            SELECT recording_id, countif(reason_start = 'trackdone') AS after_track,
                   countif(reason_start = 'fwdbtn') AS after_skip, count(*) AS significant_events
            FROM history WHERE meaningful GROUP BY recording_id
        ) AS starts USING (recording_id)
        WHERE meaningful_days >= ? AND title IS NOT NULL AND artist IS NOT NULL
        ORDER BY {profile.RECENT_ORDER}
    """, [profile.MIN_PLAY_MS, as_of, as_of, profile.HALF_LIFE_DAYS, MIN_KNOWN_DAYS]))
    artists = {compact(artist) for artist, in db.execute(f"""
        SELECT DISTINCT album_artist FROM plays
        WHERE album_artist IS NOT NULL AND {profile.UTC_DAY} <= ?
    """, [as_of]).fetchall()}
    for track in tracks:
        track["principal_keys"] = list(principal_keys(track["artist"], artists))
        track["last_meaningful_day"] = track["last_meaningful_day"].isoformat()
        track["first_meaningful_day"] = track["first_meaningful_day"].isoformat()
    return tracks


@dataclass(frozen=True)
class Candidate:
    identity: tuple
    novelty: str
    fit: int
    track: dict
    album_key: tuple[str, ...] | None = None

    @property
    def artists(self) -> tuple[str, ...]:
        return artist_keys(self.track)

    @property
    def album_title_and_artist(self) -> tuple[str, str] | None:
        title = key(self.track.get("album") or "")
        artist = key(self.track.get("album_artist") or "") or key(self.track["artist"])
        return (title, artist) if title and artist else None

    @property
    def album(self) -> tuple[str, ...] | None:
        if self.album_key is not None:
            return self.album_key
        if identity := mbid(self.track.get("release_mbid")):
            return "release", identity
        if title_and_artist := self.album_title_and_artist:
            return "title", *title_and_artist
        return None


def read_candidates(db, recipe: dict, snapshots: list[dict], *,
                    include_known: bool = True, include_new: bool = True) -> tuple[dict, dict]:
    stamp = manifest_fingerprint(db)
    if not isinstance(recipe, dict) or not isinstance(recipe.get("playlists"), list) or not recipe["playlists"]:
        raise ValueError("La receta necesita una lista playlists.")
    for snapshot in snapshots:
        validate_snapshot(snapshot)
    if any(snapshot["input_manifest_sha256"] != stamp for snapshot in snapshots):
        raise ValueError("Las capturas deben corresponder al historial activo.")
    dates = {snapshot["as_of"] for snapshot in snapshots}
    if len(dates) > 1:
        raise ValueError("Las capturas necesitan la misma fecha de corte.")
    as_of = dates.pop() if dates else profile.cutoff(db, None).isoformat()
    edition_policy = recipe.get("edition_policy", "recent")
    if edition_policy not in ("recent", "require_id"):
        raise ValueError("edition_policy debe ser recent o require_id.")
    known = defaultdict(list)
    by_id = {}
    favorites = known_tracks(db, date.fromisoformat(as_of)) if include_known else []
    for track in favorites:
        known[key(track["title"]), key(track["artist"])].append(track)
        by_id[track["recording_id"]] = track

    queries = refresh_queries(db, snapshots, date.fromisoformat(as_of)) if snapshots else []
    captured = [track for query in queries for track in query["candidates"]]
    index = RecordingIndex([*favorites, *captured])
    external = {}
    blocked = {}
    for group, tracks in index.groups.items():
        if group in index.blocked:
            reason = min((t.get("history_evidence", "linked_to_history") for t in tracks
                          if t.get("history_status") in ("known", "possible_version")), default="linked_to_history")
            for source, identity in index.ids[group]:
                if source == "musicbrainz":
                    blocked[identity] = reason
            continue
        # Mejor ficha del grupo, con un desempate estable entre capturas.
        track = min(tracks, key=lambda row: (
            not mbid(row.get("release_mbid")), not row.get("album"), not row.get("album_artist"), row["mbid"],
            json.dumps(row, sort_keys=True),
        ))
        track = index.with_aliases(track, group)
        for source, identity in index.ids[group]:
            if source == "musicbrainz":
                external[identity] = track

    pools = {}
    unavailable = {}
    issues = defaultdict(list)
    for playlist in recipe["playlists"]:
        if not isinstance(playlist, dict) or not isinstance(playlist.get("name"), str) or not playlist["name"].strip():
            raise ValueError("Cada playlist necesita un name.")
        name = playlist["name"].strip()
        if name in pools:
            raise ValueError("Cada playlist necesita un nombre distinto.")
        pools[name] = []
        unavailable[name] = Counter()
        for novelty, field in (("known", "known"), ("discovery", "discoveries")):
            if (novelty == "known" and not include_known) or (novelty == "discovery" and not include_new):
                continue
            rows = playlist.get(field)
            if not isinstance(rows, list):
                raise ValueError("known y discoveries deben ser listas.")
            for row in rows:
                if (not isinstance(row, dict) or type(row.get("fit")) is not int
                        or not 1 <= row["fit"] <= 5
                        or not isinstance(row.get("reason"), str) or not row["reason"].strip()):
                    raise ValueError("Cada candidata necesita fit de 1 a 5 y un reason.")
                if novelty == "known":
                    if "recording_id" in row:
                        rid = row["recording_id"]
                        if not isinstance(rid, str) or not rid.strip():
                            raise ValueError("recording_id debe ser texto no vacío.")
                        track = by_id.get(rid)
                        if track and any(f in row and (not isinstance(row[f], str)
                                         or key(row[f]) != key(track[f])) for f in ("title", "artist")):
                            raise ValueError("El recording_id no coincide con el título o artista.")
                    elif not all(isinstance(row.get(field), str) and row[field].strip() for field in ("title", "artist")):
                        raise ValueError("Una conocida necesita title y artist.")
                    else:
                        options = known[key(row["title"]), key(row["artist"])]
                        track = options[0] if options else None
                        if len(options) > 1:
                            strict = edition_policy == "require_id"
                            issues[name].append({"reason": "multiple_editions", "title": row["title"],
                                                 "artist": row["artist"],
                                                 "selected": None if strict else track["recording_id"],
                                                 "options": [opt["recording_id"] for opt in options]})
                            if strict:
                                unavailable[name][novelty] += 1
                                continue
                else:
                    identity = mbid(row.get("mbid"))
                    if identity is None:
                        raise ValueError("Un descubrimiento necesita un MBID válido.")
                    track = external.get(identity)
                if track is None:
                    unavailable[name][novelty] += 1
                    if novelty == "discovery":
                        issues[name].append({"mbid": identity, "reason": blocked.get(identity, "not_captured")})
                    else:
                        issues[name].append({"reason": "not_eligible", "recording_id": row.get("recording_id"),
                                             "title": row.get("title"), "artist": row.get("artist")})
                    continue
                pools[name].append(Candidate(
                    index.group(track), novelty, row["fit"],
                    {**track, "reason": row["reason"].strip()},
                ))
    return prepare_pools(pools), {"as_of": as_of, "input_manifest_sha256": stamp, "unavailable": unavailable,
                                  "issues": dict(issues), "capture_health": diagnostics(snapshots)}


def prepare_pools(pools: dict[str, list[Candidate]]) -> dict[str, list[Candidate]]:
    releases = defaultdict(set)
    for pool in pools.values():
        for item in pool:
            album = item.album
            if album and album[0] == "release" and (title_and_artist := item.album_title_and_artist):
                releases[title_and_artist].add(album)
    # Conservar la deduplicación conservadora por título sin publicar esos pares como aliases confirmados.
    parents = {item.identity: item.identity for pool in pools.values() for item in pool}
    songs = {}

    def root(identity: tuple) -> tuple:
        while identity != parents[identity]:
            parents[identity] = parents[parents[identity]]
            identity = parents[identity]
        return identity

    for pool in pools.values():
        for item in pool:
            for pair in selection_keys(item.track):
                previous = songs.setdefault(pair, item.identity)
                first, second = sorted((root(item.identity), root(previous)))
                parents[second] = first
    result = {}
    for name, pool in pools.items():
        chosen = {}
        for item in sorted(pool, key=preference):
            album = item.album
            if album and album[0] == "title" and len(releases[album[1:]]) == 1:
                album = next(iter(releases[album[1:]]))
            identity = root(item.identity)
            chosen.setdefault(identity, replace(item, identity=identity, album_key=album))
        result[name] = list(chosen.values())
    return result


def preference(item: Candidate) -> tuple:
    return (-item.fit, -(item.track.get("recent_score") or 0), item.identity,
            key(item.track["title"]), item.track.get("mbid") or item.track.get("recording_id", ""))


def playlist_tracks(known: list[dict], new: list[dict], reserves: list[dict]) -> dict:
    selected = []
    for track in known:
        evidence = f'{track["meaningful_days"]} días de escucha significativa de esta edición.'
        if track.get("last_meaningful_day"):
            evidence += f' Última escucha registrada el {track["last_meaningful_day"]}.'
        if "significant_events" in track:
            evidence += (f' De {track["significant_events"]} reproducciones significativas, '
                         f'{track["after_track"]} empezaron al terminar otra pista y '
                         f'{track["after_skip"]} tras un avance.')
        reason = " ".join(filter(None, [track.get("reason"), evidence]))
        selected.append({**track, "novelty": "known", "reason": reason})
    for offset, track in enumerate(new, start=1):
        position = offset * (len(known) + len(new) + 1) // (len(new) + 1) - 1
        reason = track.get("reason")
        if not reason:
            scope = {1: "artista", 2: "grupo de lanzamiento", 3: "grabación"}[track["style_strength"]]
            reason = f"Sin registro en el historial. {track['style']} según etiquetas de {scope}."
        selected.insert(position, {**track, "novelty": "discovery", "reason": reason})
    for position, track in enumerate(selected, start=1):
        track["position"] = position
    return {"tracks": selected, "reserves": reserves, "destination_status": "unverified"}
