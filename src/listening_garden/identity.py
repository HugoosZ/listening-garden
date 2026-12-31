"""Contraste de títulos y créditos. Un parecido nunca crea una equivalencia de IDs."""

from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
import re
from unicodedata import normalize

import duckdb

from .catalog import mbid


IDENTITY_VERSION = 2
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


@lru_cache(maxsize=65536)
def compact(text: str) -> str:
    folded = "".join(c for c in normalize("NFKD", key(text)) if c.isalnum())
    return folded or key(text)


def title_key(title: str) -> str:
    # También hay exportaciones con "ft." suelto al final del título.
    return compact(lead_credit_key(song_key(title))) or compact(title)


def principal_keys(credit: str, known: set[str], names=()) -> tuple[str, ...]:
    """Conservar bandas. Separar coprincipales con evidencia, excluir invitados."""
    lead = lead_credit_key(credit)
    whole = compact(lead) or compact(credit)
    parts = tuple(dict.fromkeys(compact(part) for part in
                  re.split(r"\s+(?:&|x|×)\s+|,\s+", lead) if part.strip()))
    structured = {compact(name) for name in names}
    supported = all(p in known or p in structured for p in parts)
    if len(parts) > 1 and (set(parts) <= structured or (whole not in known and supported)):
        return parts
    return (whole,)


def song_keys(title: str, credit: str, known: set[str], names=()) -> set[tuple[str, str]]:
    # Para detectar dudas basta un crédito en común, incluso si faltan metadatos.
    lead = lead_credit_key(credit)
    artists = {compact(lead), *(compact(name) for name in names)}
    if compact(lead) not in known:
        artists.update(compact(part) for part in re.split(r"\s+(?:&|x|×)\s+|,\s+", lead)
                       if part.strip())
    base = title_key(title)
    return {(base, artist) for artist in artists if artist and base}


def artist_keys(track: dict) -> tuple[str, ...]:
    return tuple(track.get("principal_keys") or principal_keys(track["artist"], set(),
                                                             track.get("artist_names", ())))


def selection_keys(track: dict) -> set[tuple[str, str]]:
    return {(title_key(track["title"]), artist) for artist in artist_keys(track)}


@dataclass
class History:
    titles: set[tuple[str, str]]
    songs: set[tuple[str, str]]
    lead_credits: set[tuple[str, str]]
    short_titles: set[tuple[str, str]]
    artists: set[str]
    spotify: set[str]
    recordings: set[str]
    compatible: set[tuple[str, str]] = field(default_factory=set)
    artist_keys: set[str] = field(default_factory=set)

    @classmethod
    def read(cls, db: duckdb.DuckDBPyConnection, as_of: date | None = None) -> "History":
        rows = db.execute("""
            SELECT DISTINCT title, album_artist, source, source_track_id
            FROM plays
            WHERE (played_at AT TIME ZONE 'UTC')::DATE <= ?
        """, [as_of or date.max]).fetchall()
        names = {(title, artist) for title, artist, _, _ in rows if title and artist}
        if not rows:
            raise ValueError("Importa un historial con garden prepare antes de buscar candidatas.")
        recording_ids = db.execute("""
            SELECT DISTINCT ids.source_track_id FROM recording_ids AS ids
            WHERE ids.source = 'musicbrainz'
              AND EXISTS (SELECT 1 FROM plays WHERE plays.recording_id = ids.recording_id
                          AND (played_at AT TIME ZONE 'UTC')::DATE <= ?)
        """, [as_of or date.max]).fetchall()
        artist_keys = {compact(artist) for _, artist, _, _ in rows if artist}
        return cls(
            compatible={pair for title, artist in names
                        for pair in song_keys(title, artist, artist_keys)},
            artist_keys=artist_keys,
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
        if self.compatible.intersection(song_keys(title, credit, self.artist_keys, artists)):
            return "possible_version", "compatible_title_and_credit"
        return "not_in_history", "no_matching_identity_or_title_and_artist"

    def annotate(self, track: dict) -> dict:
        """Recalcular también en capturas antiguas sin perder advertencias de la fuente."""
        names = track.get("artist_names", [])
        credit = track["artist"]
        principals = principal_keys(credit, self.artist_keys, names)
        status, evidence = self.classify(mbid(track["mbid"]), track["title"], credit, names,
                                         set(track.get("spotify_uris", [])))
        if any(mbid(alias) in self.recordings for alias in track["equivalent_mbids"]):
            status, evidence = "known", "musicbrainz_recording_id"
        previous = track["history_status"]
        if previous == "known" or (previous == "possible_version" and status == "not_in_history"):
            status, evidence = previous, track.get("history_evidence", "capture_match")
        found = any(k in self.artist_keys for k in (*principals, *map(compact, names)))
        return {**track, "principal_keys": list(principals),
                "artist_in_history": found or bool(track.get("artist_in_history")),
                "history_status": status, "history_evidence": evidence}
