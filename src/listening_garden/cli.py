"""Punto de entrada de la CLI local."""

import argparse
from datetime import date
import json
import os
from pathlib import Path
import tempfile

import duckdb

from . import discovery, evaluation, profile
from .catalog import CatalogClient, CatalogError, mbid
from .importing import SOURCES, ImportError, prepare


DEFAULT_DB = Path("data/garden.duckdb")


def positive(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("debe ser un entero positivo")
    return number


def recording_mbid(value: str) -> str:
    identity = mbid(value)
    if identity is None:
        raise argparse.ArgumentTypeError("debe ser un MBID de grabación válido")
    return identity


def write_report(path: Path, report: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as temporary:
        draft = Path(temporary) / "report.json"
        draft.write_text(json.dumps(report, ensure_ascii=False, default=str, indent=2) + "\n",
                         encoding="utf-8")
        # Publicar el archivo completo y proteger cualquier destino existente.
        draft.chmod(0o600)
        os.link(draft, path)


def parser_for_garden() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="garden", description="Historial musical local")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="archivo DuckDB")
    commands = parser.add_subparsers(dest="command", required=True)

    ingest = commands.add_parser("prepare", help="importar una entrega completa")
    ingest.add_argument("--source", choices=SOURCES, required=True)
    ingest.add_argument("--input", type=Path, required=True)
    ingest.add_argument("--allow-invalid", action="store_true",
                        help="activar la entrega aunque se omitan registros inválidos")

    summary = commands.add_parser("profile", help="consultar métricas del historial")
    summary.add_argument("--top", type=positive, help="incluir este número de favoritos actuales")

    benchmark = commands.add_parser("evaluate", help="comparar métodos con escuchas posteriores")
    benchmark.add_argument("--cutoff", type=date.fromisoformat, required=True,
                           help="último día disponible para los métodos, AAAA-MM-DD")
    benchmark.add_argument("--through", type=date.fromisoformat, required=True,
                           help="último día de la evaluación, AAAA-MM-DD")
    benchmark.add_argument("--min-play-ms", type=positive, default=profile.MIN_PLAY_MS)
    benchmark.add_argument("--output", type=Path, required=True, help="archivo JSON nuevo")

    discover = commands.add_parser("discover", help="buscar candidatas desde una canción de referencia")
    discover.add_argument("--title", required=True)
    discover.add_argument("--artist", required=True)
    discover.add_argument("--mbid", type=recording_mbid, help="elegir una grabación concreta")
    discover.add_argument("--mode", choices=("easy", "medium", "hard"), default="medium")
    discover.add_argument("--max-artists", type=int, choices=range(0, 11), default=3)
    discover.add_argument("--per-artist", type=int, choices=range(1, 11), default=2)
    discover.add_argument("--output", type=Path, required=True, help="archivo JSON nuevo")

    playlist = commands.add_parser("forgotten", help="generar una lista histórica")
    playlist.add_argument("--from-year", type=positive, required=True)
    playlist.add_argument("--to-year", type=positive, required=True)
    playlist.add_argument("--min-days", type=positive, default=3)
    playlist.add_argument("--forgotten-days", type=positive, default=365)
    playlist.add_argument("--artist-days", type=positive, default=90)
    playlist.add_argument("--limit", type=positive, default=30)
    playlist.add_argument("--output", type=Path, required=True, help="archivo JSON nuevo")

    for query in (summary, playlist):
        query.add_argument("--as-of", type=date.fromisoformat, help="fecha de corte, AAAA-MM-DD")
        query.add_argument("--min-play-ms", type=positive, default=profile.MIN_PLAY_MS)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = parser_for_garden()
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            result = prepare(args.db, args.source, args.input, allow_invalid=args.allow_invalid)
        else:
            if not args.db.is_file():
                raise ValueError("Importa un historial con garden prepare antes de consultar.")
            with duckdb.connect(str(args.db), read_only=True) as db:
                if args.command == "profile":
                    result = profile.summarize(db, args.as_of, args.min_play_ms, args.top or 0)
                elif args.command == "evaluate":
                    report = evaluation.evaluate(db, args.cutoff, args.through, args.min_play_ms)
                    write_report(args.output, report)
                    result = {**report, "output": str(args.output)}
                elif args.command == "discover":
                    if args.output.exists():
                        raise FileExistsError
                    client = CatalogClient(args.db.parent / "cache" / "catalog")
                    report = discovery.discover(
                        db, client, title=args.title, artist=args.artist, selected_id=args.mbid,
                        mode=args.mode, max_artists=args.max_artists, max_recordings=args.per_artist,
                    )
                    write_report(args.output, report)
                    result = {**report, "output": str(args.output)}
                else:
                    playlist = profile.forgotten(
                        db, from_year=args.from_year, to_year=args.to_year, as_of=args.as_of,
                        min_ms=args.min_play_ms, min_days=args.min_days,
                        forgotten_days=args.forgotten_days, artist_days=args.artist_days,
                        limit=args.limit,
                    )
                    write_report(args.output, playlist)
                    result = {
                        "as_of": playlist["as_of"],
                        "candidate_count": playlist["candidate_count"],
                        "requested": playlist["requested"],
                        "selected": len(playlist["tracks"]),
                        "output": str(args.output),
                    }
    except (ImportError, CatalogError, ValueError) as error:
        parser.exit(1, f"garden: {error}\n")
    except FileExistsError:
        parser.exit(1, "garden: el archivo de salida ya existe. Elige otro nombre.\n")
    except (OSError, OverflowError, duckdb.Error):
        parser.exit(1, "garden: no se pudo completar la operación. Revisa rutas, permisos y la base.\n")

    print(json.dumps(result, ensure_ascii=False, default=str, indent=2))
    return 0
