"""Validación de las capturas locales de descubrimiento."""

from datetime import date
import json
from pathlib import Path

from .catalog import mbid


def load_snapshot(path: Path, *, for_pilot: bool = False) -> dict:
    try:
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        validate_snapshot(snapshot, for_pilot=for_pilot)
    except (OSError, ValueError) as error:
        reason = "no se pudo leer el archivo" if isinstance(error, OSError) else str(error)
        raise ValueError(f"Captura {path.name}: {reason}") from None
    return snapshot


def require(condition: bool, field: str) -> None:
    if not condition:
        raise ValueError(f"campo {field} inválido.")


def validate_snapshot(snapshot: dict, *, for_pilot: bool = False) -> None:
    require(isinstance(snapshot, dict), "raíz")
    require(type(snapshot.get("version")) is int and snapshot["version"] == 1, "version")
    require(isinstance(snapshot.get("input_manifest_sha256"), str), "input_manifest_sha256")
    try:
        date.fromisoformat(snapshot.get("as_of"))
    except (TypeError, ValueError):
        require(False, "as_of")
    require(isinstance(snapshot.get("queries"), list), "queries")
    if for_pilot:
        require(isinstance(snapshot.get("captured_at"), str), "captured_at")
        require(isinstance(snapshot.get("query_sizes"), dict), "query_sizes")
        require(isinstance(snapshot.get("capture_cost"), dict), "capture_cost")
        references = snapshot.get("references")
        require(isinstance(references, list) and all(
            isinstance(ref, dict) and isinstance(ref.get("style"), str) for ref in references
        ), "references")
    for index, query in enumerate(snapshot["queries"]):
        field = f"queries[{index}]"
        require(isinstance(query, dict), field)
        if for_pilot:
            require(type(query.get("reference")) is int and 0 <= query["reference"] < len(references),
                    f"{field}.reference")
            require(isinstance(query.get("kind"), str), f"{field}.kind")
        if "error" in query:
            require(isinstance(query["error"], str), f"{field}.error")
            if "candidates" not in query:
                continue
        require(isinstance(query.get("candidates"), list), f"{field}.candidates")
        if for_pilot:
            require(type(query.get("unresolved")) is int and query["unresolved"] >= 0,
                    f"{field}.unresolved")
        for number, track in enumerate(query["candidates"]):
            name = f"{field}.candidates[{number}]"
            require(isinstance(track, dict), name)
            require(mbid(track.get("mbid")) is not None, f"{name}.mbid")
            for part in ("title", "artist"):
                require(isinstance(track.get(part), str) and bool(track[part].strip()), f"{name}.{part}")
            require(track.get("history_status") in ("known", "possible_version", "not_in_history"),
                    f"{name}.history_status")
            aliases = track.get("equivalent_mbids")
            require(isinstance(aliases, list) and all(mbid(alias) is not None for alias in aliases),
                    f"{name}.equivalent_mbids")
            links = track.get("spotify_uris", [])
            require(isinstance(links, list) and all(isinstance(link, str) for link in links),
                    f"{name}.spotify_uris")
            for part in ("album", "album_artist", "release_mbid"):
                require(track.get(part) is None or isinstance(track[part], str), f"{name}.{part}")
            if for_pilot:
                tags = track.get("tags")
                require(isinstance(tags, list) and all(isinstance(tag, dict)
                        and isinstance(tag.get("name"), str) and isinstance(tag.get("scope"), str)
                        for tag in tags), f"{name}.tags")
