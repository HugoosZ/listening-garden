"""Piloto reproducible de búsqueda por rondas para una sola playlist."""

from collections import Counter
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone

from . import discovery, profile
from .catalog import CatalogClient, CatalogError, mbid
from .importing import manifest_fingerprint
from .recordings import RecordingIndex, song_identity, track_ids
from .candidates import MIN_KNOWN_DAYS, known_tracks, playlist_tracks
from .identity import History, artist_keys, compact, key, selection_keys
from .validation import validate_tracks
from .runs import fingerprint, run_manifest
from .snapshots import diagnostics, refresh_queries, validate_snapshot


QUERY_SIZES = {"base": (3, 2), "more_tracks": (3, 4), "more_artists": (5, 2)}
STRATEGIES = ("fixed", "more_tracks", "more_artists", "switch_reference", "undercovered_style")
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


def check_references(references: list[Reference], saved: list[dict]) -> None:
    if len(references) != len(saved):
        raise ValueError("Las referencias no corresponden a la captura.")
    for ref, previous in zip(references, saved):
        if (any(getattr(ref, field) != previous.get(field) for field in ("title", "artist", "style"))
                or (ref.mbid and ref.mbid != previous.get("requested_mbid", previous.get("mbid")))):
            raise ValueError("Las referencias no corresponden a la captura.")


def capture(db, client: CatalogClient, recipe: dict, *, retry_from: dict | None = None) -> dict:
    if not isinstance(recipe, dict) or not isinstance(recipe.get("references"), list):
        raise ValueError("La receta necesita una lista references.")
    references = [Reference.read(row) for row in recipe["references"]]
    if len({key(ref.artist) for ref in references}) < 2:
        raise ValueError("Usa al menos dos referencias de artistas distintos.")
    stamp = manifest_fingerprint(db)
    as_of = profile.cutoff(db, None)
    completed = {}
    seen = set()
    if retry_from is not None:
        validate_snapshot(retry_from, for_pilot=True)
        if retry_from["input_manifest_sha256"] != stamp or retry_from["as_of"] != as_of.isoformat():
            raise ValueError("La captura anterior corresponde a otro historial o corte.")
        check_references(references, retry_from["references"])
        if fingerprint(retry_from["query_sizes"]) != fingerprint(QUERY_SIZES):
            raise ValueError("La captura anterior tiene otros tamaños de consulta.")
        for query in retry_from["queries"]:
            pair = (query["reference"], query["kind"])
            if pair in seen or pair[1] not in QUERY_SIZES:
                raise ValueError("La captura anterior contiene consultas duplicadas o inválidas.")
            seen.add(pair)
            if "error" not in query:
                completed[pair] = query
    history = History.read(db)
    seed_artists = set()
    seeds = []
    queries = []
    reused = 0
    for i, ref in enumerate(references):
        prior = retry_from["references"][i] if retry_from else None
        if prior and "error" not in prior and all((i, kind) in completed for kind in QUERY_SIZES):
            artist_id = mbid(prior.get("artist_mbid"))
            if not artist_id or artist_id in seed_artists:
                raise ValueError("Artista de referencia ausente o repetido en la captura.")
            seed_artists.add(artist_id)
            seeds.append(prior)
            queries.extend(completed[i, kind] for kind in QUERY_SIZES)
            reused += len(QUERY_SIZES)
            continue
        try:
            seed = discovery.resolve_seed(client, ref.title, ref.artist,
                                          ref.mbid or (prior or {}).get("mbid"))
        except CatalogError as error:
            seeds.append({**(prior or asdict(ref)), "error": str(error)})
            queries.extend(completed[i, kind] for kind in QUERY_SIZES if (i, kind) in completed)
            reused += sum((i, kind) in completed for kind in QUERY_SIZES)
            continue
        artist_id = mbid(seed["artist-credit"][0]["artist"]["id"])
        if prior and prior.get("artist_mbid") and prior["artist_mbid"] != artist_id:
            raise ValueError("El artista de la referencia cambió desde la captura.")
        if artist_id in seed_artists:
            raise ValueError("Usa una sola referencia por artista de MusicBrainz.")
        seed_artists.add(artist_id)
        seeds.append({**asdict(ref), "requested_mbid": ref.mbid, "artist_mbid": artist_id, "mbid": seed["id"],
                      "genres": [tag["name"] for tag in (seed.get("genres") or ()) if tag.get("name")]})
        for name, (max_artists, per_artist) in QUERY_SIZES.items():
            if (i, name) in completed:
                queries.append(completed[i, name])
                reused += 1
                continue
            query = {"reference": i, "kind": name}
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
        "input_manifest_sha256": stamp, "as_of": as_of.isoformat(),
        "run": run_manifest("capture", stamp, as_of, {"references": recipe["references"]},
                            [retry_from] if retry_from else [], QUERY_SIZES),
        "reused_queries": reused,
        "references": seeds, "query_sizes": QUERY_SIZES, "queries": queries,
        "capture_cost": {"http_requests": client.http_requests, "cache_hits": client.cache_hits},
    }


def style_match(track: dict, styles: dict[str, set[str]], preferred: str) -> tuple[str | None, int]:
    strength = {
        style: max((TAG_STRENGTH.get(tag["scope"], 0) for tag in track["tags"]
                    if key(tag["name"]) in aliases), default=0)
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
    def capacity(counts):
        occupied, seen = counts.copy(), set()
        total = 0
        for song in known:
            credits = artist_keys(song)
            if any(occupied[a] >= max_per_artist for a in credits):
                continue
            keys = selection_keys(song)
            if seen.isdisjoint(keys):
                seen.update(keys)
                occupied.update(credits)
                total += 1
                if total >= known_count:
                    break
        return total

    known_target = capacity(artists) if known_count else 0
    reserves = []

    for pool, selected, limit in ((ranked, selected_new, new_count), (known, selected_known, known_count),
                                  (ranked, reserves, reserve_count)):
        for track in pool:
            if len(selected) == limit:
                break
            keys = selection_keys(track)
            ids = track_ids(track)
            credits = artist_keys(track)
            if keys & used_songs or ids & used_ids or any(artists[a] >= max_per_artist for a in credits):
                continue
            if selected is selected_new and known_target and capacity(artists + Counter(credits)) < known_target:
                continue
            selected.append(track)
            used_songs.update(keys)
            used_ids.update(ids)
            artists.update(credits)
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
    validate_snapshot(capture, for_pilot=True)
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
        styles[name] = {key(alias) for alias in [name, *aliases]}
    excluded = recipe.get("exclude_mbids", [])
    if not isinstance(excluded, list) or any(mbid(identity) is None for identity in excluded):
        raise ValueError("exclude_mbids debe contener MBID válidos.")
    exclusions = {mbid(identity) for identity in excluded}
    references = capture["references"]
    if "references" in recipe:
        if not isinstance(recipe["references"], list):
            raise ValueError("La receta necesita una lista references.")
        check_references([Reference.read(row) for row in recipe["references"]], references)
    if any(ref["style"] not in styles for ref in references):
        raise ValueError("Todos los estilos de las referencias deben figurar en styles.")
    as_of = date.fromisoformat(capture["as_of"])
    rows = refresh_queries(db, [capture], as_of)
    if any(row["kind"] not in QUERY_SIZES for row in rows):
        raise ValueError("La captura tiene consultas inválidas.")
    queries = {(query["reference"], query["kind"]): query for query in rows}
    if len(queries) != len(rows):
        raise ValueError("La captura repite una consulta para la misma referencia.")
    known = known_tracks(db, as_of)
    known_artists = recipe.get("known_artists", [])
    if not isinstance(known_artists, list) or not all(isinstance(name, str) and name.strip() for name in known_artists):
        raise ValueError("known_artists debe ser una lista de nombres.")
    allowed = {compact(name) for name in known_artists}
    if allowed:
        known = [track for track in known if not allowed.isdisjoint(artist_keys(track))]
    runs = {}
    playlists = {}
    for strategy in STRATEGIES:
        runs[strategy], playlists[strategy] = run_strategy(
            strategy, references, queries, styles, exclusions, known,
            known_count=known_count, new_count=new_count, reserve_count=reserve_count,
            budget=budget, max_per_artist=max_per_artist, min_style_strength=TAG_STRENGTH[min_style_scope],
        )
    successful = [name for name, run in runs.items() if run["queries"] > run["query_errors"]]
    best = max(successful, default=None, key=lambda name: (
        runs[name]["discoveries"], runs[name]["known"], runs[name]["recording_or_release_matches"],
        runs[name]["distinct_discovery_artists"], runs[name]["reserves"], -runs[name]["queries"],
    ))
    selected = playlists[best] if best else playlist_tracks([], [], [])
    run = run_manifest("pilot", capture["input_manifest_sha256"], as_of, recipe, [capture],
                       {"known": known_count, "new": new_count, "reserve": reserve_count,
                        "budget": budget, "per_artist": max_per_artist, "scope": min_style_scope})
    return {
        "run": run, "capture_health": diagnostics([capture]),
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
        "best_in_pilot": best, "strategies": runs, "playlist": selected,
    }


def run_strategy(strategy: str, references: list[dict], queries: dict, styles: dict,
                 exclusions: set, known: list[dict], *, known_count: int, new_count: int,
                 reserve_count: int, budget: int, max_per_artist: int,
                 min_style_strength: int) -> tuple[dict, dict]:
    rounds = []
    attempted = set()
    candidates = {}
    # Las reglas ven candidatas solo al consultar una ronda. Comparten el mismo cruce de identidad.
    identity_index = RecordingIndex([*known, *(item for query in queries.values()
                                    for item in query.get("candidates", ()))])
    excluded_groups = {identity_index.root(("musicbrainz", identity)) for identity in exclusions}
    eligible_groups = set()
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
            identity = mbid(item["mbid"])
            group = identity_index.group(item)
            if item["history_status"] != "not_in_history":
                counts[item["history_status"]] += 1
                continue
            if group in identity_index.blocked:
                counts["linked_to_history"] += 1
                continue
            if group in excluded_groups:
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
        eligibles = {}
        for item in sorted(candidates.values(), key=lambda row: (-row["style_strength"], row["mbid"])):
            group = identity_index.group(item)
            if group not in eligibles:
                eligibles[group] = identity_index.with_aliases(item, group)
                eligibles[group]["references"] = []
            eligibles[group]["references"] = sorted(set(eligibles[group]["references"]) | set(item["references"]))
        row["added"] = len(eligibles.keys() - eligible_groups)
        eligible_groups = set(eligibles)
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
    playlist = playlist_tracks(selected_known, selected_new, reserves)
    validate_tracks([*playlist["tracks"], *reserves], max_per_artist)
    return {
        "queries": len(rounds), "query_errors": sum("error" in row for row in rounds), "stop": stop,
        "candidate_rows_reviewed": sum(row.get("reviewed", 0) for row in rounds),
        "known": len(selected_known), "discoveries": len(selected_new), "reserves": len(reserves),
        "missing_known": known_count - len(selected_known),
        "missing_discoveries": new_count - len(selected_new),
        "discovery_styles": dict(Counter(track["style"] for track in selected_new)),
        "distinct_discovery_artists": len({a for t in selected_new for a in artist_keys(t)}),
        "recording_or_release_matches": sum(track["style_strength"] >= 2 for track in selected_new),
        "selected_discovery_mbids": [track["mbid"] for track in selected_new],
        "rounds": rounds,
    }, playlist
