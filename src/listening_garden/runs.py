"""Huellas de entrada para distinguir ejecuciones y reutilizar sus etapas."""

from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
import json

import duckdb

from .identity import IDENTITY_VERSION


def fingerprint(value) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def run_manifest(stage: str, stamp: str, as_of, recipe: dict, snapshots: list[dict], parameters: dict) -> dict:
    try:
        solver = version("ortools") if stage == "batch" else None
    except PackageNotFoundError:
        solver = None
    inputs = {
        "stage": stage, "protocol": 2, "identity_version": IDENTITY_VERSION,
        "day_timezone": "UTC", "as_of": str(as_of), "input_manifest_sha256": stamp,
        "recipe_sha256": fingerprint(recipe), "capture_sha256": sorted(map(fingerprint, snapshots)),
        "parameters": parameters, "ortools": solver, "duckdb": duckdb.__version__,
    }
    return {**inputs, "run_sha256": fingerprint(inputs)}


def matches_run(report: dict, expected: dict) -> bool:
    """Un informe anterior a las huellas debe regenerarse."""
    return bool(expected.get("run_sha256")) and fingerprint(report.get("run")) == fingerprint(expected)
