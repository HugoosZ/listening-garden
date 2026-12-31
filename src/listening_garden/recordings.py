"""Identidad compartida de grabaciones en el piloto y los lotes."""

from collections import defaultdict

from .identity import lead_credit_key, selection_keys, song_key
from .catalog import mbid


def song_identity(track: dict) -> tuple[str, str]:
    return song_key(track["title"]), lead_credit_key(track["artist"])


def track_ids(track: dict) -> set[tuple[str, str]]:
    ids = {(item["source"], item["id"]) for item in (track.get("identifiers") or ())}
    ids.update(("spotify", uri) for uri in track.get("spotify_uris", ()))
    if track.get("mbid"):
        ids.update(("musicbrainz", identity)
                   for value in [track["mbid"], *track["equivalent_mbids"]]
                   if (identity := mbid(value)))
    return ids


class RecordingIndex:
    def __init__(self, tracks):
        self.parents = {}
        rows = [(track, sorted(track_ids(track))) for track in tracks]
        for _, ids in rows:
            for key in ids[1:]:
                first, second = sorted((self.root(ids[0]), self.root(key)))
                self.parents[second] = first

        self.groups = defaultdict(list)
        self.ids = defaultdict(set)
        heard_songs = set()
        for track, ids in rows:
            group = self.group(track)
            self.groups[group].append(track)
            self.ids[group].update(ids)
            if track.get("history_status") != "not_in_history":
                heard_songs.update(selection_keys(track))
        self.blocked = {group for group, tracks in self.groups.items()
                        if any(selection_keys(track) & heard_songs for track in tracks)}

    def root(self, key: tuple) -> tuple:
        self.parents.setdefault(key, key)
        while self.parents[key] != key:
            self.parents[key] = self.parents[self.parents[key]]
            key = self.parents[key]
        return key

    def group(self, track: dict) -> tuple:
        ids = track_ids(track)
        return self.root(min(ids)) if ids else ("song", *song_identity(track))

    def with_aliases(self, track: dict, group: tuple) -> dict:
        ids = self.ids[group]
        return {
            **track,
            "equivalent_mbids": sorted(value for source, value in ids
                                       if source == "musicbrainz" and value != mbid(track["mbid"])),
            "spotify_uris": sorted(value for source, value in ids if source == "spotify"),
        }
