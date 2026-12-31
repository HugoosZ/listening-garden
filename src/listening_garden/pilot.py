"""Piloto reproducible de búsqueda por rondas para una sola playlist."""

from collections import Counter
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone

from . import discovery, profile
from .catalog import CatalogClient, CatalogError, mbid
from .importing import manifest_fingerprint


QUERY_SIZES = {"base": (3, 2), "more_tracks": (3, 4), "more_artists": (5, 2)}
STRATEGIES = ("fixed", "more_tracks", "more_artists", "switch_reference", "undercovered_style")
MIN_KNOWN_DAYS = 3
TAG_STRENGTH = {"artist": 1, "release_group": 2, "recording": 3}


@dataclass(frozen=True)
class Reference:
    title: str
    artist: str
    mbid: str | None
    style: str

    @classmethod
    def read(cls, row: object) -> "Reference":
        if not isinstance(row, dict) or not all(isinstance(row.get(field), str) and row[field].strip()
                                               for field in ("title", "artist", "style")):
            raise ValueError("Cada referencia necesita title, artist y style.")
        identity = mbid(row.get("mbid"))
        if row.get("mbid") is not None and identity is None:
            raise ValueError("Una referencia tiene un MBID inválido.")
        return cls(row["title"].strip(), row["artist"].strip(), identity, row["style"].strip())


def capture(db, client: CatalogClient, recipe: dict) -> dict:
    if not isinstance(recipe, dict) or not isinstance(recipe.get("references"), list):
        raise ValueError("La receta necesita una lista references.")
    references = [Reference.read(row) for row in recipe["references"]]
    if len({discovery.key(ref.artist) for ref in references}) < 2:
        raise ValueError("Usa al menos dos referencias de artistas distintos.")
    history = discovery.History.read(db)
    seed_artists = set()
    seeds = []
    queries = []
    for ref in references:
        try:
            seed = discovery.resolve_seed(client, ref.title, ref.artist, ref.mbid)
        except CatalogError as error:
            seeds.append({**asdict(ref), "error": str(error)})
            continue
        artist_id = mbid(seed["artist-credit"][0]["artist"]["id"])
        if artist_id in seed_artists:
            raise ValueError("Usa una sola referencia por artista de MusicBrainz.")
        seed_artists.add(artist_id)
        seeds.append({**asdict(ref), "artist_mbid": artist_id, "mbid": seed["id"],
                      "genres": [tag["name"] for tag in (seed.get("genres") or ()) if tag.get("name")]})
        for name, (max_artists, per_artist) in QUERY_SIZES.items():
            query = {"reference": len(seeds) - 1, "kind": name}
            try:
                report = discovery.discover_from_seed(history, client, seed, mode="medium",
                                                      max_artists=max_artists, max_recordings=per_artist)
            except CatalogError as error:
                query["error"] = str(error)
            else:
                query.update(candidates=report["candidates"], unresolved=len(report["unresolved_mbids"]))
            queries.append(query)
    return {
        "version": 1, "captured_at": datetime.now(timezone.utc).isoformat(),
        "input_manifest_sha256": manifest_fingerprint(db),
        "as_of": profile.cutoff(db, None).isoformat(),
        "references": seeds, "query_sizes": QUERY_SIZES, "queries": queries,
        "capture_cost": {"http_requests": client.http_requests, "cache_hits": client.cache_hits},
    }


def known_tracks(db, as_of: date) -> list[dict]:
    return profile.dictionaries(db.execute(profile.HISTORY + profile.TRACK_STATS + f"""
        SELECT credits.recording_id, title, artist, album, meaningful_days, recent_score,
               (SELECT list(struct_pack(source := ids.source, id := ids.source_track_id)
                            ORDER BY ids.source, ids.source_track_id)
                FROM recording_ids AS ids WHERE ids.recording_id = credits.recording_id) AS identifiers
        FROM track_stats JOIN credits USING (recording_id)
        WHERE meaningful_days >= ? AND title IS NOT NULL AND artist IS NOT NULL
        ORDER BY {profile.RECENT_ORDER}
    """, [profile.MIN_PLAY_MS, as_of, as_of, profile.HALF_LIFE_DAYS, MIN_KNOWN_DAYS]))


def song_identity(track: dict) -> tuple[str, str]:
    return discovery.song_key(track["title"]), discovery.lead_credit_key(track["artist"])


def track_ids(track: dict) -> set[tuple[str, str]]:
    ids = {(item["source"], item["id"]) for item in (track.get("identifiers") or ())}
    ids.update(("spotify", uri) for uri in track.get("spotify_uris", ()))
    if track.get("mbid"):
        ids.update(("musicbrainz", identity) for identity in [track["mbid"], *track["equivalent_mbids"]])
    return ids


def style_match(track: dict, styles: dict[str, set[str]], preferred: str) -> tuple[str | None, int]:
    strength = {
        style: max((TAG_STRENGTH.get(tag["scope"], 0) for tag in track["tags"]
                    if discovery.key(tag["name"]) in aliases), default=0)
        for style, aliases in styles.items()
    }
    best = max(strength, key=lambda style: (strength[style], style == preferred))
    return (best, strength[best]) if strength[best] else (None, 0)


def select_tracks(candidates: dict, known: list[dict], known_count: int, new_count: int,
                  max_per_artist: int, reserve_count: int) -> tuple[list, list, list]:
    used_songs = set()
    used_ids = set()
    artists = Counter()
    selected_new = []
    selected_known = []
    ranked = sorted(candidates.values(), key=lambda item: (
        -item["style_strength"], -len(item["references"]), item["mbid"],
    ))
    known_capacity = Counter(artist for _, artist in {song_identity(track) for track in known})
    known_slots = sum(min(count, max_per_artist) for count in known_capacity.values())
    known_target = min(known_count, known_slots)
    reserves = []

    for pool, selected, limit in ((ranked, selected_new, new_count), (known, selected_known, known_count),
                                  (ranked, reserves, reserve_count)):
        for track in pool:
            if len(selected) == limit:
                break
            identity = song_identity(track)
            ids = track_ids(track)
            artist = identity[1]
            if identity in used_songs or ids & used_ids or artists[artist] >= max_per_artist:
                continue
            if selected is selected_new and known_capacity[artist] >= max_per_artist - artists[artist]:
                if known_slots <= known_target:
                    continue
                known_slots -= 1
            selected.append(track)
            used_songs.add(identity)
            used_ids.update(ids)
            artists[artist] += 1
    return selected_known, selected_new, reserves


def next_query(strategy: str, queries: dict, attempted: set, rounds: list[dict],
               references: list[dict], selected: list[dict]) -> tuple | None:
    base = [query for query in queries if query[1] == "base" and query not in attempted]
    if len(rounds) < 2 or strategy == "fixed":
        return base[0] if base else None

    if strategy in {"more_tracks", "more_artists"}:
        expandable = [row for row in rounds if row["kind"] == "base"
                      and row["style_matches"] and (row["reference"], strategy) not in attempted
                      and (row["reference"], strategy) in queries]
        if expandable:
            best = max(expandable, key=lambda row: (row["style_matches"], row["added"]))
            return best["reference"], strategy
    elif strategy == "switch_reference":
        previous = rounds[-1]
        wider = previous["reference"], "more_tracks"
        if previous["kind"] == "base" and previous["net_slots"] > 0 and wider not in attempted and wider in queries:
            return wider
    elif strategy == "undercovered_style" and base:
        covered = Counter(track["style"] for track in selected)
        return min(base, key=lambda query: covered[references[query[0]]["style"]])

    if base:
        return base[0]
    if strategy == "undercovered_style":
        covered = Counter(track["style"] for track in selected)
        remaining = [query for query in queries if query not in attempted]
        return min(remaining, key=lambda query: covered[references[query[0]]["style"]], default=None)
    return None


def compare(db, capture: dict, recipe: dict, *, known_count: int, new_count: int,
            reserve_count: int, budget: int, max_per_artist: int, min_style_scope: str) -> dict:
    if not isinstance(capture, dict) or capture.get("version") != 1:
        raise ValueError("La captura de descubrimiento debe tener versión 1.")
    if capture["input_manifest_sha256"] != manifest_fingerprint(db):
        raise ValueError("La captura corresponde a otra entrega del historial.")
    if not isinstance(recipe, dict) or not isinstance(recipe.get("styles"), dict) or not recipe["styles"]:
        raise ValueError("La receta necesita styles con etiquetas por estilo.")
    styles = {}
    for name, aliases in recipe["styles"].items():
        if not isinstance(name, str) or not name.strip() or not isinstance(aliases, list) or not all(
            isinstance(alias, str) and alias.strip() for alias in aliases
        ):
            raise ValueError("Cada estilo necesita una lista de etiquetas de texto.")
        styles[name] = {discovery.key(alias) for alias in [name, *aliases]}
    excluded = recipe.get("exclude_mbids", [])
    if not isinstance(excluded, list) or any(mbid(identity) is None for identity in excluded):
        raise ValueError("exclude_mbids debe contener MBID válidos.")
    exclusions = {mbid(identity) for identity in excluded}
    references = capture.get("references")
    if not isinstance(references, list) or not all(isinstance(ref, dict) and ref.get("style") in styles
                                                  for ref in references):
        raise ValueError("Todos los estilos de las referencias deben figurar en styles.")
    rows = capture.get("queries")
    if not isinstance(rows, list) or not all(
        isinstance(row, dict) and type(row.get("reference")) is int
        and 0 <= row["reference"] < len(references) and isinstance(row.get("kind"), str)
        and row["kind"] in QUERY_SIZES and ("error" in row or isinstance(row.get("candidates"), list))
        for row in rows
    ):
        raise ValueError("La captura tiene consultas inválidas.")
    queries = {(query["reference"], query["kind"]): query for query in rows}
    if len(queries) != len(rows):
        raise ValueError("La captura repite una consulta para la misma referencia.")
    as_of = date.fromisoformat(capture["as_of"])
    known = known_tracks(db, as_of)
    known_artists = recipe.get("known_artists", [])
    if not isinstance(known_artists, list) or not all(isinstance(name, str) and name.strip() for name in known_artists):
        raise ValueError("known_artists debe ser una lista de nombres.")
    artist_keys = {discovery.lead_credit_key(name) for name in known_artists}
    if artist_keys:
        known = [track for track in known if song_identity(track)[1] in artist_keys]
    runs = {}
    playlists = {}
    for strategy in STRATEGIES:
        runs[strategy], playlists[strategy] = run_strategy(
            strategy, references, queries, styles, exclusions, known,
            known_count=known_count, new_count=new_count, reserve_count=reserve_count,
            budget=budget, max_per_artist=max_per_artist, min_style_strength=TAG_STRENGTH[min_style_scope],
        )
    best = max(runs, key=lambda name: (
        runs[name]["discoveries"], runs[name]["known"], runs[name]["recording_or_release_matches"],
        runs[name]["distinct_discovery_artists"], runs[name]["reserves"], -runs[name]["queries"],
    ))
    return {
        "version": 1, "input_manifest_sha256": capture["input_manifest_sha256"],
        "as_of": as_of, "captured_at": capture["captured_at"], "query_sizes": capture["query_sizes"],
        "capture_cost": capture["capture_cost"], "references": references,
        "request": {"known": known_count, "discoveries": new_count, "reserves": reserve_count,
                    "radio_query_budget": budget, "max_tracks_per_artist": max_per_artist,
                    "min_style_scope": min_style_scope,
                    "min_known_days": MIN_KNOWN_DAYS, "min_play_ms": profile.MIN_PLAY_MS,
                    "styles": {name: sorted(aliases) for name, aliases in styles.items()},
                    "known_artists": known_artists,
                    "exclude_mbids": sorted(exclusions)},
        "best_in_pilot": best, "strategies": runs, "playlist": playlists[best],
    }


def run_strategy(strategy: str, references: list[dict], queries: dict, styles: dict,
                 exclusions: set, known: list[dict], *, known_count: int, new_count: int,
                 reserve_count: int, budget: int, max_per_artist: int,
                 min_style_strength: int) -> tuple[dict, dict]:
    rounds = []
    attempted = set()
    candidates = {}
    blocked = set()
    selected_known, selected_new, reserves = select_tracks(
        candidates, known, known_count, new_count, max_per_artist, reserve_count,
    )
    stop = "budget"
    while len(rounds) < budget:
        if len(selected_new) == new_count and len(reserves) == reserve_count:
            stop = "discovery_goal"
            break
        action = next_query(strategy, queries, attempted, rounds, references, selected_new)
        if action is None:
            stop = "no_more_queries"
            break
        attempted.add(action)
        ref, kind = action
        response = queries[action]
        row = {"reference": ref, "kind": kind, "added": 0, "style_matches": 0, "net_slots": 0}
        if "error" in response:
            row["error"] = response["error"]
            rounds.append(row)
            continue

        counts = Counter()
        for item in response["candidates"]:
            identity = item["mbid"]
            aliases = {identity, *item["equivalent_mbids"]}
            if item["history_status"] != "not_in_history":
                counts[item["history_status"]] += 1
                blocked.update(aliases)
                continue
            if exclusions & aliases:
                counts["excluded"] += 1
                continue
            style, strength = style_match(item, styles, references[ref]["style"])
            if style is None:
                counts["outside_style_or_unconfirmed" if item["tags"] else "no_style_tags"] += 1
                continue
            if strength < min_style_strength:
                counts["weak_style_match"] += 1
                continue
            row["style_matches"] += 1
            existing = candidates.get(identity)
            if not existing or strength > existing["style_strength"]:
                candidates[identity] = {**item, "style": style, "style_strength": strength,
                                        "references": [] if not existing else existing["references"]}
            if ref not in candidates[identity]["references"]:
                candidates[identity]["references"].append(ref)
            if existing:
                counts["duplicates"] += 1
            else:
                row["added"] += 1
        eligibles = {identity: item for identity, item in candidates.items()
                     if not blocked.intersection({identity, *item["equivalent_mbids"]})}
        previous_slots = len(selected_new) + len(reserves)
        selected_known, selected_new, reserves = select_tracks(
            eligibles, known, known_count, new_count, max_per_artist, reserve_count,
        )
        row.update(counts=counts, reviewed=len(response["candidates"]),
                   discoveries=len(selected_new), reserves=len(reserves),
                   net_slots=len(selected_new) + len(reserves) - previous_slots,
                   unresolved=response["unresolved"])
        rounds.append(row)

    if len(selected_new) == new_count and len(reserves) == reserve_count:
        stop = "discovery_goal"
    return {
        "queries": len(rounds), "query_errors": sum("error" in row for row in rounds), "stop": stop,
        "candidate_rows_reviewed": sum(row.get("reviewed", 0) for row in rounds),
        "known": len(selected_known), "discoveries": len(selected_new), "reserves": len(reserves),
        "missing_known": known_count - len(selected_known),
        "missing_discoveries": new_count - len(selected_new),
        "discovery_styles": dict(Counter(track["style"] for track in selected_new)),
        "distinct_discovery_artists": len({song_identity(track)[1] for track in selected_new}),
        "recording_or_release_matches": sum(track["style_strength"] >= 2 for track in selected_new),
        "selected_discovery_mbids": [track["mbid"] for track in selected_new],
        "rounds": rounds,
    }, playlist_tracks(selected_known, selected_new, reserves)


def playlist_tracks(known: list[dict], new: list[dict], reserves: list[dict]) -> dict:
    selected = [{**track, "novelty": "known",
                 "reason": track.get("reason") or f"{track['meaningful_days']} días de escucha y posición por recencia."}
                for track in known]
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
