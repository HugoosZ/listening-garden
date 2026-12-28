"""Traduce una exportación extendida de Spotify al formato de importación."""

from datetime import datetime, timezone
from pathlib import Path
from typing import TypedDict


class Play(TypedDict):
    source_track_id: str
    played_at: str
    played_ms: int
    title: str | None
    album_artist: str | None
    album: str | None
    reason_start: str | None
    reason_end: str | None
    skipped: bool | None
    shuffle: bool | None


def export_files(directory: Path) -> list[tuple[Path, str]]:
    return sorted(
        (path, medium.lower())
        for medium in ("Audio", "Video")
        for path in directory.glob(f"Streaming_History_{medium}_*.json")
        if path.is_file()
    )


def optional_text(value: object) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def normalize(row: object, medium: str) -> tuple[str, Play | None]:
    if not isinstance(row, dict):
        return "invalid", None

    milliseconds = row.get("ms_played")
    timestamp = row.get("ts")
    if type(milliseconds) is not int or not 0 <= milliseconds <= 2**31 - 1:
        return "invalid", None
    if not isinstance(timestamp, str):
        return "invalid", None
    try:
        played_at = datetime.fromisoformat(timestamp)
        if played_at.tzinfo is None:
            return "invalid", None
        played_at = played_at.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return "invalid", None
    uri = row.get("spotify_track_uri")
    if isinstance(uri, str) and uri.startswith("spotify:track:") and uri[14:].isalnum():
        category = "track"
    elif row.get("spotify_episode_uri") or row.get("episode_name"):
        category = "episode"
    elif row.get("audiobook_uri") or row.get("audiobook_chapter_uri"):
        category = "audiobook"
    elif uri:
        return "invalid", None
    else:
        category = "unidentified"

    if medium != "audio" or category != "track":
        return category, None

    skipped, shuffle = row.get("skipped"), row.get("shuffle")
    return category, {
        "source_track_id": uri,
        "played_at": played_at.isoformat(),
        "played_ms": milliseconds,
        "title": optional_text(row.get("master_metadata_track_name")),
        "album_artist": optional_text(row.get("master_metadata_album_artist_name")),
        "album": optional_text(row.get("master_metadata_album_album_name")),
        "reason_start": optional_text(row.get("reason_start")),
        "reason_end": optional_text(row.get("reason_end")),
        "skipped": skipped if isinstance(skipped, bool) else None,
        "shuffle": shuffle if isinstance(shuffle, bool) else None,
    }
