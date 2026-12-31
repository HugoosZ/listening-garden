"""Verificación de la salida, independiente del método de asignación."""

from collections import Counter, defaultdict

from .identity import artist_keys, selection_keys
from .recordings import track_ids


def validate_tracks(tracks: list[dict], max_per_artist: int) -> Counter:
    ids, songs, artists = set(), set(), Counter()
    for track in tracks:
        keys, links = selection_keys(track), track_ids(track)
        if songs.intersection(keys) or ids.intersection(links):
            raise ValueError("Selección con canción repetida.")
        songs.update(keys)
        ids.update(links)
        artists.update(artist_keys(track))
        if (track.get("novelty") == "discovery" or track.get("mbid")) and track.get("history_status") != "not_in_history":
            raise ValueError("Descubrimiento con registro o identidad dudosa.")
    if any(n > max_per_artist for n in artists.values()):
        raise ValueError("Se excedió el límite por artista en una playlist.")
    return artists


def track_key(track: dict) -> tuple:
    return track.get("recording_id"), track.get("mbid"), track["title"], track["artist"]


def validate_batch(playlists: dict, pools: dict, limits) -> dict:
    if playlists.keys() != pools.keys():
        raise ValueError("Las listas no corresponden al pedido.")
    global_artists = Counter()
    usages = defaultdict(list)
    slots = 0
    for name, playlist in playlists.items():
        allowed = {track_key(item.track): item for item in pools[name]}
        tracks = playlist["tracks"]
        global_artists.update(validate_tracks(tracks, limits.per_artist))
        albums, types = Counter(), Counter()
        seen = set()
        for position, track in enumerate(tracks, 1):
            item = allowed.get(track_key(track))
            if (item is None or item.identity in seen or item.fit != track["fit"]
                    or item.novelty != track["novelty"] or track["position"] != position
                    or item.artists != artist_keys(track) or track_ids(item.track) != track_ids(track)
                    or any(item.track.get(k) != track.get(k) for k in ("album", "album_artist", "release_mbid"))):
                raise ValueError("Pista, posición o encaje incompatible con las candidatas.")
            seen.add(item.identity)
            usages[item.identity].append(item.fit)
            if item.album:
                albums[item.album] += 1
            types[item.novelty] += 1
        if any(count > limits.per_album for count in albums.values()):
            raise ValueError("Se excedió el límite por álbum.")
        for kind, field, target in (("known", "known", limits.known), ("discovery", "discoveries", limits.new)):
            if (types[kind] > target or types[kind] != playlist[field]
                    or target - types[kind] != playlist["missing_" + field]):
                raise ValueError("Cupos o faltantes inconsistentes.")
        slots += len(tracks)
    if any(count > limits.artist_in_batch for count in global_artists.values()):
        raise ValueError("Se excedió el límite global por artista.")
    if any(len(fits) > limits.max_lists or (len(fits) > 1 and min(fits) < limits.min_repeat_fit)
           for fits in usages.values()):
        raise ValueError("Repetición incompatible con el pedido.")
    requested = len(playlists) * (limits.known + limits.new)
    return {"status": "complete" if slots == requested else "partial",
            "requested": requested, "selected": slots, "unique": len(usages)}
