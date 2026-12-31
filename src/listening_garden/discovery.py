"""Resuelve una referencia y contrasta candidatas de catálogo con el historial."""

from collections import Counter, defaultdict
from dataclasses import dataclass
import re
from unicodedata import normalize
from urllib.parse import urlparse

import duckdb

from .catalog import CatalogClient, CatalogError, RETRYABLE_HTTP_STATUSES, mbid


VERSION = re.compile(
    r"\b(?:mix|remix|live|directo|instrumental|acoustic|ac[uú]stic[oa]|"
    r"demo|remaster(?:ed)?|edit|clean|explicit|uncensored|censored|mono|stereo|dolby atmos)\b",
    re.IGNORECASE,
)
TITLE_SUFFIX = re.compile(r"\s*(?:\(([^()]*)\)|\[([^\[\]]*)\]|\s[-–—]\s(.+))\s*$")
SUBTITLE_SEPARATOR = re.compile(r"\s+[-–—]\s+")
GUEST_CREDIT = re.compile(r"^(?:feat\.?|ft\.?|featuring)\s", re.IGNORECASE)
CREDIT_WITH_GUEST = re.compile(r"(?:\s*\(\s*|\s+)(?:feat\.?|ft\.?|featuring)\s+", re.IGNORECASE)


def key(text: str) -> str:
    return " ".join(normalize("NFKC", text).replace("’", "'").casefold().split())


def song_key(title: str) -> str:
    while match := TITLE_SUFFIX.search(title):
        suffix = next(part for part in match.groups() if part is not None)
        if not (VERSION.search(suffix) or GUEST_CREDIT.match(suffix)):
            break
        title = title[:match.start()]
    return key(title)


def short_title_key(title: str) -> str:
    return song_key(SUBTITLE_SEPARATOR.split(title, maxsplit=1)[0])


def lead_credit_key(credit: str) -> str:
    return key(CREDIT_WITH_GUEST.split(credit, maxsplit=1)[0])


def search_term(text: str) -> str:
    # Escapar las dos secuencias especiales dentro de una frase Lucene.
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def credit_name(credits: list[dict]) -> str:
    return "".join(f'{credit.get("name") or ""}{credit.get("joinphrase") or ""}' for credit in credits)


def resolve_seed(client: CatalogClient, title: str, artist: str, selected_id: str | None) -> dict:
    if selected_id is None:
        artist_query = artist if artist.isalnum() else search_term(artist)
        try:
            result = client.get("musicbrainz", "recording",
                                query=f"recording:{search_term(title)} AND artist:{artist_query}",
                                limit=5, fmt="json")
        except CatalogError as error:
            if error.status not in RETRYABLE_HTTP_STATUSES:
                raise
            raise CatalogError(
                f"{error} Si puedes abrir la ficha de la grabación exacta en MusicBrainz, "
                "copia el ID que sigue a /recording/ y vuelve a ejecutar el comando con --mbid."
            ) from None
        exact = {
            mbid(row["id"]): row for row in result.get("recordings", ())
            if mbid(row.get("id")) and key(row.get("title") or "") == key(title)
            and key(credit_name(row.get("artist-credit") or [])) == key(artist)
        }
        standard = [identity for identity, row in exact.items()
                    if not (row.get("disambiguation") or "").strip()]
        if len(standard) == 1:
            selected_id = standard[0]
        elif len(exact) == 1:
            selected_id = next(iter(exact))
        elif exact:
            choices = ", ".join(sorted(exact))
            raise CatalogError(f"Hay varias grabaciones posibles. Usa --mbid con uno de: {choices}.")
        else:
            raise CatalogError("MusicBrainz no encontró una coincidencia exacta. Indica --mbid si conoces la versión.")

    seed = client.get("musicbrainz", f"recording/{selected_id}", fmt="json",
                      inc="artist-credits+genres+isrcs")
    seed_artist = credit_name(seed["artist-credit"])
    if key(seed["title"]) != key(title) or key(seed_artist) != key(artist):
        raise CatalogError(
            f"La ficha {selected_id} corresponde a «{seed['title']}» de {seed_artist}. "
            "Revisa el título, el artista o el MBID de la referencia."
        )
    return seed


def spotify_ids(recording: dict) -> set[str]:
    ids = set()
    for link in recording.get("url_rels") or ():
        try:
            parsed = urlparse(link.get("url") or "")
        except ValueError:
            continue
        parts = parsed.path.strip("/").split("/")
        if parsed.hostname == "open.spotify.com" and len(parts) >= 2 and parts[-2] == "track":
            if re.fullmatch(r"[A-Za-z0-9]{22}", parts[-1]):
                ids.add(f"spotify:track:{parts[-1]}")
    return ids


@dataclass
class History:
    titles: set[tuple[str, str]]
    songs: set[tuple[str, str]]
    lead_credits: set[tuple[str, str]]
    short_titles: set[tuple[str, str]]
    artists: set[str]
    spotify: set[str]
    recordings: set[str]

    @classmethod
    def read(cls, db: duckdb.DuckDBPyConnection) -> "History":
        rows = db.execute("""
            SELECT DISTINCT title, album_artist, source, source_track_id
            FROM plays
        """).fetchall()
        names = {(title, artist) for title, artist, _, _ in rows if title and artist}
        if not rows:
            raise ValueError("Importa un historial con garden prepare antes de buscar candidatas.")
        recording_ids = db.execute("""
            SELECT DISTINCT ids.source_track_id FROM recording_ids AS ids
            WHERE ids.source = 'musicbrainz'
              AND EXISTS (SELECT 1 FROM plays WHERE plays.recording_id = ids.recording_id)
        """).fetchall()
        return cls(
            titles={(key(title), key(artist)) for title, artist in names},
            songs={(song_key(title), key(artist)) for title, artist in names},
            lead_credits={(song_key(title), lead_credit_key(artist)) for title, artist in names},
            short_titles={(short_title_key(title), lead_credit_key(artist)) for title, artist in names
                          if SUBTITLE_SEPARATOR.search(title)},
            artists={key(artist) for _, artist, _, _ in rows if artist},
            spotify={identity for _, _, source, identity in rows if source == "spotify"},
            recordings={identity for value, in recording_ids if (identity := mbid(value))},
        )

    def classify(self, identity: str, title: str, credit: str,
                 artists: list[str], links: set[str]) -> tuple[str, str]:
        if identity in self.recordings:
            return "known", "musicbrainz_recording_id"
        if self.spotify & links:
            return "known", "spotify_id"
        if (key(title), key(credit)) in self.titles:
            return "known", "title_and_artist"
        base = song_key(title)
        credit_key = key(credit)
        if (base, credit_key) in self.songs:
            return "possible_version", "same_base_title_and_artist"
        if any((base, key(artist)) in self.songs for artist in artists):
            return "possible_version", "same_base_title_and_overlapping_credit"
        credit_keys = {lead_credit_key(name) for name in [credit, *artists]}
        if any((base, name) in self.lead_credits for name in credit_keys):
            return "possible_version", "same_base_title_and_compatible_credit"
        short = short_title_key(title)
        for artist in credit_keys:
            if (base, artist) in self.short_titles or (short != base and (short, artist) in self.lead_credits):
                return "possible_version", "short_title_and_compatible_credit"
        return "not_in_history", "no_matching_identity_or_title_and_artist"


def candidate_tags(item: dict) -> list[dict]:
    tags = item.get("tag")
    if not isinstance(tags, dict):
        return []
    return [
        {"name": tag["tag"], "scope": scope, "count": tag.get("count"), "genre_mbid": tag.get("genre_mbid"),
         "source": "listenbrainz", "catalog": "musicbrainz"}
        for scope, entries in tags.items()
        if scope in {"recording", "artist", "release_group"}
        for tag in (entries or ()) if tag.get("tag")
    ]


def release_fields(item: dict) -> dict:
    release = item.get("release") or {}
    return {
        "album": release.get("name") or None,
        "album_artist": release.get("album_artist_name") or None,
        "release_mbid": mbid(release.get("mbid")),
    }


def recording_metadata(client: CatalogClient, ids: list[str]) -> dict:
    parameters = {"recording_mbids": ",".join(ids)}
    path = "metadata/recording/"
    try:
        return client.get("listenbrainz", path, **parameters, inc="artist tag release")
    except CatalogError:
        # Conservar la consulta de descubrimiento si falla el enriquecimiento de álbum.
        tracks = client.get("listenbrainz", path, **parameters, inc="artist tag")
        try:
            releases = client.get("listenbrainz", path, **parameters, inc="release")
        except CatalogError:
            return tracks
        return {
            identity: {**item, "release": (releases.get(identity) or {}).get("release")}
            if item is not None else None
            for identity, item in tracks.items()
        }


def discovery_results(client: CatalogClient, artist_id: str, mode: str,
                      max_artists: int, max_recordings: int) -> dict[str, list[dict]]:
    result = client.get("listenbrainz", f"lb-radio/artist/{artist_id}", mode=mode,
                        max_similar_artists=max_artists, max_recordings_per_artist=max_recordings,
                        pop_begin=0, pop_end=100)
    matches = defaultdict(list)
    for group in result.values():
        for entry in group:
            identity = mbid(entry.get("recording_mbid"))
            if identity:
                matches[identity].append({
                    "source": "listenbrainz",
                    "group_artist_mbid": entry.get("similar_artist_mbid"),
                    "group_artist": entry.get("similar_artist_name"),
                    "listen_count": entry.get("total_listen_count"),
                })
    return matches


def merge_equivalent(client: CatalogClient, candidates: list[dict], seed: dict,
                     history: History) -> list[dict]:
    """Usa el ISRC para detectar colisiones y el MBID de MusicBrainz para confirmarlas."""
    by_isrc = defaultdict(set)
    for item in [*candidates, seed]:
        for code in item["isrcs"]:
            by_isrc[key(item["title"]), key(item["artist"]), code.upper()].add(item["mbid"])
    collisions = set().union(*(ids for ids in by_isrc.values() if len(ids) > 1))

    groups = defaultdict(list)
    confirmed = {}
    catalog_unavailable = False
    for item in candidates:
        identity = item["mbid"]
        if identity in collisions:
            try:
                recording = client.get("musicbrainz", f"recording/{identity}", fmt="json",
                                       inc="artist-credits+genres+isrcs",
                                       cache_only=catalog_unavailable)
            except CatalogError as error:
                # Un 404 afecta solo a esta ficha. Tras otros fallos aún se puede leer la caché.
                catalog_unavailable = catalog_unavailable or error.status != 404
            else:
                resolved_id = mbid(recording["id"])
                if resolved_id not in confirmed or resolved_id == identity:
                    confirmed[resolved_id] = recording
                identity = resolved_id
        if identity != seed["mbid"]:
            groups[identity].append(item)
    merged = []
    for identity, group in groups.items():
        variants = sorted(group,
                          key=lambda item: (item["history_status"] != "known",
                                            item["history_status"] == "not_in_history",
                                            item["mbid"] != identity,
                                            item["mbid"]))
        chosen = variants[0].copy()
        chosen["mbid"] = identity
        chosen["equivalent_mbids"] = sorted({item["mbid"] for item in group} - {identity})
        for field in ("provenance", "tags", "isrcs", "spotify_uris"):
            values = []
            for variant in variants:
                values.extend(value for value in variant[field] if value not in values)
            chosen[field] = values
        release = next((item for item in variants if item.get("release_mbid")), None)
        if release is None:
            release = next((item for item in variants if item.get("album")), None)
        if release:
            chosen.update(album=release.get("album"), album_artist=release.get("album_artist"),
                          release_mbid=release.get("release_mbid"))
        if recording := confirmed.get(identity):
            credits = recording["artist-credit"]
            title, artist = recording["title"], credit_name(credits)
            artist_names = [credit["name"] for credit in credits if credit.get("name")]
            status, evidence = history.classify(identity, title, artist, artist_names,
                                                set(chosen["spotify_uris"]))
            chosen.update(title=title, artist=artist, disambiguation=recording.get("disambiguation") or None,
                          artist_in_history=any(key(name) in history.artists for name in [artist, *artist_names]))
            if status != "not_in_history" and (
                chosen["history_status"] != "known" or evidence == "musicbrainz_recording_id"
            ):
                chosen.update(history_status=status, history_evidence=evidence)
            if (chosen["history_status"] == "not_in_history" and key(artist) == key(seed["artist"])
                    and song_key(title) == song_key(seed["title"])):
                chosen.update(history_status="possible_version", history_evidence="same_song_as_seed")
        merged.append(chosen)

    heard = {(key(item["title"]), key(item["artist"]), code.upper())
             for item in [*merged, seed] if item["history_status"] != "not_in_history"
             for code in item["isrcs"]}
    for item in merged:
        if item["history_status"] == "not_in_history" and any(
            (key(item["title"]), key(item["artist"]), code.upper()) in heard for code in item["isrcs"]
        ):
            item["history_status"] = "possible_version"
            item["history_evidence"] = "shared_isrc_with_history_match"
    return merged


def discover(db: duckdb.DuckDBPyConnection, client: CatalogClient, *, title: str, artist: str,
             selected_id: str | None, mode: str, max_artists: int, max_recordings: int) -> dict:
    history = History.read(db)
    seed = resolve_seed(client, title, artist, selected_id)
    return discover_from_seed(history, client, seed, mode=mode, max_artists=max_artists,
                              max_recordings=max_recordings)


def discover_from_seed(history: History, client: CatalogClient, seed: dict, *, mode: str,
                       max_artists: int, max_recordings: int) -> dict:
    credits = seed["artist-credit"]
    artist_id = mbid((credits[0].get("artist") or {}).get("id"))
    if artist_id is None:
        raise CatalogError("Falta el identificador del artista de referencia.")
    seed_id = mbid(seed["id"])
    seed_isrcs = {code.upper() for code in (seed.get("isrcs") or ())}
    seed_artist = credit_name(credits)
    seed_status, seed_evidence = history.classify(seed_id, seed["title"], seed_artist,
                                                  [credit["name"] for credit in credits if credit.get("name")],
                                                  set())
    matches = discovery_results(client, artist_id, mode, max_artists, max_recordings)
    matches.pop(seed_id, None)
    items = {}
    ids = sorted(matches)
    for start in range(0, len(ids), 20):
        items.update(recording_metadata(client, ids[start:start + 20]))

    candidates = []
    unresolved = []
    for identity, provenance in matches.items():
        item = items.get(identity) or {}
        recording = item.get("recording") or {}
        credit = item.get("artist") or {}
        name, artist_name = recording.get("name"), credit.get("name")
        if not name or not artist_name:
            unresolved.append(identity)
            continue
        isrcs = recording.get("isrcs") or []
        artist_names = [entry["name"] for entry in (credit.get("artists") or ()) if entry.get("name")]
        links = spotify_ids(recording)
        status, evidence = history.classify(identity, name, artist_name, artist_names, links)
        if (status == "not_in_history" and key(artist_name) == key(seed_artist)
                and song_key(name) == song_key(seed["title"])):
            status, evidence = "possible_version", "same_song_as_seed"
        candidates.append({
            "mbid": identity, "title": name, "artist": artist_name, "isrcs": isrcs,
            **release_fields(item),
            "disambiguation": None,
            "spotify_uris": sorted(links), "tags": candidate_tags(item),
            "history_status": status, "history_evidence": evidence,
            "artist_in_history": any(key(name) in history.artists for name in [artist_name, *artist_names]),
            "provenance": provenance,
        })

    candidates = merge_equivalent(client, candidates, {
        "mbid": seed_id, "title": seed["title"], "artist": seed_artist, "isrcs": seed_isrcs,
        "history_status": seed_status,
    }, history)
    statuses = Counter(item["history_status"] for item in candidates)
    candidates.sort(key=lambda item: (item["history_status"] != "not_in_history",
                                      key(item["artist"]), key(item["title"]), item["mbid"]))
    styles = [
        {"name": genre["name"], "source": "musicbrainz", "scope": "recording",
         "count": genre.get("count")}
        for genre in (seed.get("genres") or ()) if genre.get("name")
    ]
    discoveries = [item for item in candidates if item["history_status"] == "not_in_history"]
    scopes = ("recording", "release_group", "artist")
    tags_by_scope = {
        scope: [{key(tag["name"]) for tag in item["tags"] if tag["scope"] == scope}
                for item in discoveries]
        for scope in scopes
    }
    return {
        "seed": {"mbid": seed_id, "title": seed["title"], "artist": seed_artist,
                 "artist_mbid": artist_id, "isrcs": sorted(seed_isrcs), "genres": styles,
                 "disambiguation": seed.get("disambiguation") or None,
                 "history_status": seed_status, "history_evidence": seed_evidence,
                 "lookup_source": "musicbrainz"},
        "radio": {"mode": mode, "max_similar_artists": max_artists,
                  "max_recordings_per_artist": max_recordings, "popularity": [0, 100]},
        "coverage": {
            "radio_recordings_after_removing_seed": len(matches),
            "resolved_recordings": len(matches) - len(unresolved),
            "candidate_statuses": dict(statuses),
            "discoveries_with_tags": {scope: sum(map(bool, tags))
                                      for scope, tags in tags_by_scope.items()},
            "by_seed_genre": [
                {"style": style["name"], "discoveries_checked": len(discoveries),
                 "with_matching_tag": {
                     scope: sum(key(style["name"]) in tags for tags in tags_by_scope[scope])
                     for scope in scopes
                 }}
                for style in styles
            ],
        },
        "cache": {"hits": client.cache_hits, "http_requests": client.http_requests},
        "candidates": candidates,
        "unresolved_mbids": unresolved,
    }
