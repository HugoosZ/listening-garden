"""Consultas públicas y caché local para los catálogos musicales."""

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic, sleep, time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from uuid import UUID


MUSICBRAINZ = "https://musicbrainz.org/ws/2"
LISTENBRAINZ = "https://api.listenbrainz.org/1"
USER_AGENT = "ListeningGarden/0.1 (https://github.com/HugoosZ/listening-garden)"
CACHE_TTL_SECONDS = 7 * 86400
MAX_ATTEMPTS = 8
MAX_RETRY_DELAY = 10
RETRYABLE_HTTP_STATUSES = {429, 502, 503, 504}


class CatalogError(Exception):
    """Error resumido para la CLI, sin volcar respuestas HTTP."""

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


def mbid(value: object) -> str | None:
    try:
        return str(UUID(value)) if isinstance(value, str) else None
    except ValueError:
        return None


def optional_fields(value: object, **fields: type) -> bool:
    return isinstance(value, dict) and all(
        value.get(name) is None or isinstance(value[name], kind)
        for name, kind in fields.items()
    )


def valid_recording(row: object) -> bool:
    if not optional_fields(row, title=str, disambiguation=str, isrcs=list, genres=list):
        return False
    credits = row.get("artist-credit")
    return (
        bool(mbid(row.get("id")) and (row.get("title") or "").strip())
        and (credits is None or isinstance(credits, list) and all(
            optional_fields(credit, name=str, joinphrase=str, artist=dict) for credit in credits
        ))
        and all(isinstance(code, str) for code in (row.get("isrcs") or ()))
        and all(optional_fields(genre, name=str) for genre in (row.get("genres") or ()))
    )


def valid_metadata(item: object) -> bool:
    if not optional_fields(item, recording=dict, artist=dict, tag=dict, release=dict):
        return False
    recording = item.get("recording") or {}
    artist = item.get("artist") or {}
    tags = item.get("tag") or {}
    return (
        optional_fields(item.get("release") or {}, name=str, mbid=str, album_artist_name=str)
        and optional_fields(recording, name=str, isrcs=list, url_rels=list)
        and all(isinstance(code, str) for code in (recording.get("isrcs") or ()))
        and all(optional_fields(link, url=str) for link in (recording.get("url_rels") or ()))
        and optional_fields(artist, name=str, artists=list)
        and all(optional_fields(credit, name=str) for credit in (artist.get("artists") or ()))
        and all(entries is None or isinstance(entries, list) and all(
            optional_fields(tag, tag=str) for tag in entries
        ) for scope, entries in tags.items() if scope in {"recording", "artist", "release_group"})
    )


def valid_response(service: str, path: str, body: object) -> bool:
    if not isinstance(body, dict):
        return False
    if service == "musicbrainz" and path == "recording":
        rows = body.get("recordings")
        return isinstance(rows, list) and all(valid_recording(row) for row in rows)
    if service == "musicbrainz" and path.startswith("recording/"):
        if not valid_recording(body) or not (credits := body.get("artist-credit")):
            return False
        lead = credits[0]
        return bool((lead.get("name") or "").strip() and mbid((lead.get("artist") or {}).get("id")))
    if service == "listenbrainz" and path.startswith("lb-radio/artist/"):
        return all(isinstance(group, list) and all(
            isinstance(row, dict) and mbid(row.get("recording_mbid")) is not None
            for row in group
        ) for group in body.values())
    if service == "listenbrainz" and path == "metadata/recording/":
        return all(item is None or valid_metadata(item) for item in body.values())
    return True


def retry_delay(header: str | None, attempt: int) -> float:
    if header:
        if header.isdecimal():
            return int(header)
        try:
            return max(0, (parsedate_to_datetime(header) - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            pass
    return min(2 ** attempt, MAX_RETRY_DELAY)


class CatalogClient:
    def __init__(self, cache_dir: Path):
        self.cache_dir = cache_dir
        self.last_request = {}
        self.cache_hits = 0
        self.http_requests = 0

    def get(self, service: str, path: str, *, cache_only: bool = False,
            **parameters: str | int) -> dict:
        base = MUSICBRAINZ if service == "musicbrainz" else LISTENBRAINZ
        url = f"{base}/{path}?{urlencode(parameters, quote_via=quote)}"
        cache_key = f"{base}/{path}?{urlencode(sorted(parameters.items()))}"
        key = sha256(cache_key.encode()).hexdigest()
        cache_file = self.cache_dir / f"{key}.json"
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            if (isinstance(cached, dict)
                    and isinstance(cached.get("saved_at"), (int, float))
                    and 0 <= time() - cached["saved_at"] < CACHE_TTL_SECONDS
                    and valid_response(service, path, cached.get("body"))):
                self.cache_hits += 1
                return cached["body"]
        except (FileNotFoundError, ValueError):
            pass

        if cache_only:
            raise CatalogError(f"{service}: no hay una ficha válida en caché.")

        request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        for attempt in range(MAX_ATTEMPTS):
            if service in self.last_request:
                sleep(max(0, 1.05 - (monotonic() - self.last_request[service])))
            self.last_request[service] = monotonic()
            self.http_requests += 1
            try:
                with urlopen(request, timeout=15) as response:
                    body = json.load(response)
                if not valid_response(service, path, body):
                    raise ValueError
                break
            except HTTPError as error:
                delay = retry_delay(error.headers.get("Retry-After"), attempt)
                error.close()
                if (error.code not in RETRYABLE_HTTP_STATUSES
                        or attempt == MAX_ATTEMPTS - 1 or delay > MAX_RETRY_DELAY):
                    raise CatalogError(f"{service}: HTTP {error.code} al consultar el catálogo.",
                                       status=error.code) from None
                sleep(delay)
            except (URLError, TimeoutError):
                if attempt == MAX_ATTEMPTS - 1:
                    raise CatalogError(f"{service}: no se pudo conectar con el catálogo.") from None
                sleep(retry_delay(None, attempt))
            except (ValueError, UnicodeError):
                raise CatalogError(f"{service}: respuesta de catálogo inválida.") from None

        self.cache_dir.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.cache_dir,
                                delete=False) as draft:
            temporary = Path(draft.name)
            try:
                json.dump({"saved_at": time(), "body": body}, draft, ensure_ascii=False)
                draft.close()
                temporary.replace(cache_file)
            finally:
                temporary.unlink(missing_ok=True)
        return body
