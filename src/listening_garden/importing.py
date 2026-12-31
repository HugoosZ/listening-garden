"""Reconcilia y activa una entrega completa por fuente en DuckDB."""

from collections import Counter
from hashlib import sha256
import json
from pathlib import Path

import duckdb

from . import spotify


def manifest_fingerprint(db: duckdb.DuckDBPyConnection) -> str | None:
    fingerprint, = db.execute("""
        SELECT sha256(to_json(list(struct_pack(
            source := source, filename := filename, fingerprint := sha256,
            importer_version := importer_version
        ) ORDER BY source, filename))::VARCHAR)
        FROM import_files
    """).fetchone()
    return fingerprint


SOURCES = {"spotify": spotify}
IMPORTER_VERSION = 1
CATEGORIES = ("track", "episode", "audiobook", "unidentified", "invalid")

PLAY_FIELDS = {
    "source_track_id": "VARCHAR",
    "played_at": "TIMESTAMPTZ",
    "played_ms": "INTEGER",
    "title": "VARCHAR",
    "album_artist": "VARCHAR",
    "album": "VARCHAR",
    "reason_start": "VARCHAR",
    "reason_end": "VARCHAR",
    "skipped": "BOOLEAN",
    "shuffle": "BOOLEAN",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS import_files (
    source VARCHAR NOT NULL,
    filename VARCHAR NOT NULL,
    sha256 VARCHAR NOT NULL,
    medium VARCHAR NOT NULL,
    importer_version INTEGER NOT NULL,
    counts JSON NOT NULL,
    PRIMARY KEY (source, filename)
);

CREATE TABLE IF NOT EXISTS recording_ids (
    source VARCHAR NOT NULL,
    source_track_id VARCHAR NOT NULL,
    recording_id VARCHAR NOT NULL,
    PRIMARY KEY (source, source_track_id)
);

CREATE TABLE IF NOT EXISTS plays (
    source VARCHAR NOT NULL,
    source_track_id VARCHAR NOT NULL,
    recording_id VARCHAR NOT NULL,
    played_at TIMESTAMPTZ NOT NULL,
    played_ms INTEGER NOT NULL,
    occurrence INTEGER NOT NULL,
    title VARCHAR,
    album_artist VARCHAR,
    album VARCHAR,
    reason_start VARCHAR,
    reason_end VARCHAR,
    skipped BOOLEAN,
    shuffle BOOLEAN,
    PRIMARY KEY (source, source_track_id, played_at, played_ms, occurrence)
);

CREATE OR REPLACE VIEW recordings AS
SELECT recording_id,
       first(title ORDER BY played_at DESC, source, source_track_id, occurrence)
           FILTER (WHERE title IS NOT NULL) AS title,
       first(album_artist ORDER BY played_at DESC, source, source_track_id, occurrence)
           FILTER (WHERE album_artist IS NOT NULL) AS album_artist,
       first(album ORDER BY played_at DESC, source, source_track_id, occurrence)
           FILTER (WHERE album IS NOT NULL) AS album
FROM plays
GROUP BY recording_id;
"""


class ImportError(Exception):
    """Error de entrega que se puede mostrar sin exponer filas."""


def prepare(database: Path, source: str, directory: Path, *, allow_invalid: bool = False,
            allow_smaller: bool = False) -> dict:
    adapter = SOURCES[source]
    files = adapter.export_files(directory)
    if not files:
        raise ImportError("No se encontraron archivos de historial de la fuente.")

    database.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(database)) as db:
        db.execute("BEGIN")
        db.execute(SCHEMA)
        field_types = ", ".join(f"{name} {kind}" for name, kind in PLAY_FIELDS.items())
        db.execute(f"CREATE TEMP TABLE incoming (file_number INTEGER, {field_types})")

        manifest = []
        counts = {medium: Counter(dict.fromkeys(CATEGORIES, 0)) for medium in ("audio", "video")}
        for file_number, (path, medium) in enumerate(files, start=1):
            contents = path.read_bytes()
            try:
                rows = json.loads(contents)
            except (ValueError, UnicodeError, RecursionError):
                raise ImportError(f"Archivo {file_number}: JSON ilegible.") from None
            if not isinstance(rows, list):
                raise ImportError(f"Archivo {file_number}: se esperaba un arreglo JSON.")

            file_counts = Counter()
            plays = []
            for row in rows:
                category, play = adapter.normalize(row, medium)
                file_counts[category] += 1
                if play is not None:
                    plays.append(play)

            counts[medium].update(file_counts)
            manifest.append((source, path.name, sha256(contents).hexdigest(), medium,
                             IMPORTER_VERSION, json.dumps(file_counts)))
            db.execute(
                "INSERT INTO incoming BY NAME "
                "SELECT ? AS file_number, unnest(play) "
                "FROM (SELECT unnest(from_json(?, ?)) AS play)",
                [file_number, json.dumps(plays), json.dumps([PLAY_FIELDS])],
            )

        imported, = db.execute("SELECT count(*) FROM incoming").fetchone()
        if not imported:
            raise ImportError("La entrega no contiene pistas de audio válidas.")
        if imported != counts["audio"]["track"]:
            raise ImportError("Los conteos por tipo no coinciden con las pistas preparadas.")
        invalid = sum(by_category["invalid"] for by_category in counts.values())
        if invalid and not allow_invalid:
            raise ImportError(
                f"La entrega contiene {invalid} registros inválidos. "
                "Revisa la entrega o usa --allow-invalid para activarla omitiendo esos registros."
            )

        # Numerar las repeticiones dentro de cada archivo. Entre archivos, una
        # misma ocurrencia cuenta una vez, aun si cambia la ficha descriptiva.
        db.execute("""
            CREATE TEMP TABLE reconciled AS
            WITH numbered AS (
                SELECT *, row_number() OVER (
                    PARTITION BY file_number, source_track_id, played_at, played_ms
                    ORDER BY title, album_artist, album, reason_start, reason_end, skipped, shuffle
                ) AS occurrence
                FROM incoming
            )
            SELECT * EXCLUDE (file_number)
            FROM numbered
            QUALIFY row_number() OVER (
                PARTITION BY source_track_id, played_at, played_ms, occurrence
                ORDER BY file_number DESC
            ) = 1
        """)
        active, = db.execute("SELECT count(*) FROM reconciled").fetchone()

        previous, = db.execute("SELECT count(*) FROM plays WHERE source = ?", [source]).fetchone()
        if active < previous and not allow_smaller:
            raise ImportError(
                f"La entrega reduciría el historial de {previous} a {active} eventos. "
                "Verifica que esté completa o usa --allow-smaller para aceptar la reducción."
            )

        # Conservar equivalencias existentes. Un adaptador nuevo puede aportar
        # IDs de su propia fuente sin reemplazar escuchas de las demás.
        db.execute("""
            INSERT INTO recording_ids
            SELECT DISTINCT ?, source_track_id, sha256(? || ':' || source_track_id)
            FROM reconciled
            ON CONFLICT DO NOTHING
        """, [source, source])
        db.execute("DELETE FROM plays WHERE source = ?", [source])
        db.execute("""
            INSERT INTO plays BY NAME
            SELECT ? AS source, ids.recording_id, r.*
            FROM reconciled AS r
            JOIN recording_ids AS ids USING (source_track_id)
            WHERE ids.source = ?
        """, [source, source])
        stored, recordings = db.execute(
            "SELECT count(*), count(DISTINCT recording_id) FROM plays WHERE source = ?", [source]
        ).fetchone()
        if stored != active:
            raise ImportError("La cantidad de pistas activas no coincide con la conciliación.")

        db.execute("DELETE FROM import_files WHERE source = ?", [source])
        db.executemany("INSERT INTO import_files VALUES (?, ?, ?, ?, ?, ?)", manifest)
        db.execute("COMMIT")

    excluded = sum(sum(by_category.values()) for by_category in counts.values()) - imported
    return {
        "source": source,
        "files": len(files),
        "read": imported + excluded,
        "classified": counts,
        "excluded": excluded,
        "overlap": imported - active,
        "plays": stored,
        "recordings": recordings,
    }
