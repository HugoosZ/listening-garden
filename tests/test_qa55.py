"""Regresiones de identidad, selección y reanudación de capturas."""

from copy import deepcopy
from datetime import date
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

import duckdb

from listening_garden import batch, pilot, profile
from listening_garden.candidates import known_tracks, read_candidates
from listening_garden.catalog import CatalogError
from listening_garden.cli import main
from listening_garden.identity import History, principal_keys
from listening_garden.importing import manifest_fingerprint, prepare
from listening_garden.runs import matches_run, run_manifest
from listening_garden.snapshots import diagnostics
from listening_garden.validation import validate_batch, validate_tracks
from test_garden import track
from test_pilot import candidate, response


def favorite(code, title, day, artist="Brisa", **fields):
    return track(code, day, artist=artist, master_metadata_track_name=title, **fields)


def requested(tracks):
    return {"playlists": [{"name": "Una", "known": [], "discoveries": [
        {"mbid": t["mbid"], "fit": 5, "reason": "Afinidad"} for t in tracks
    ]}]}


class LocalGarden(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "test.duckdb"

    def load(self, rows):
        (self.root / "Streaming_History_Audio_2026.json").write_text(json.dumps(rows))
        prepare(self.path, "spotify", self.root)
        self.db = duckdb.connect(str(self.path), read_only=True)
        self.addCleanup(self.db.close)
        self.day = profile.cutoff(self.db, None)

    def snapshot(self, tracks):
        return {"version": 1, "as_of": self.day.isoformat(), "captured_at": "2026-01-01",
                "input_manifest_sha256": manifest_fingerprint(self.db), "references": [{"style": "Soul"}],
                "query_sizes": {}, "capture_cost": {}, "queries": [response(0, "base", *tracks)]}

    def compare(self, snapshot):
        return pilot.compare(self.db, snapshot, {"styles": {"Soul": []}}, known_count=1, new_count=1,
                             reserve_count=0, budget=2, max_per_artist=2, min_style_scope="artist")

    def test_recheck_partial_exposure_and_old_capture_without_network(self):
        self.load([favorite("old", "Día-fi ft. Sur", "2022-01-01", "Rio", ms=7000)])
        old = {**candidate(1, "Río & Sur"), "title": "Día‐fi"}
        fresh = {**candidate(2, "Otro"), "title": "Día-fi"}
        snap = self.snapshot([old, fresh])
        original = deepcopy(snap)
        with patch("listening_garden.catalog.urlopen") as network:
            report = batch.build_batch(self.db, requested([old, fresh]), [snap], batch.Limits(known=0, new=2))
            result = self.compare(snap)
            network.assert_not_called()
        self.assertEqual(report["validation"]["selected"], 1)
        self.assertEqual(report["issue_counts"]["compatible_title_and_credit"], 1)
        self.assertEqual(result["playlist"]["tracks"][0]["mbid"], fresh["mbid"])
        self.assertEqual(snap, original)

    def test_live_title_stays_separate_and_later_plays_do_not_leak(self):
        self.load([favorite("a", "Desde el mar", "2025-01-01"),
                   favorite("b", "Desde el mar (Live)", "2026-01-01")])
        self.assertEqual(self.db.execute("SELECT count(*) FROM recordings").fetchone(), (2,))
        history = History.read(self.db, date(2025, 12, 31))
        classified = history.classify("id", "Desde el mar (Live)", "Brisa", [], {"spotify:track:b"})
        self.assertEqual(classified[0], "possible_version")
        self.assertEqual(history.classify("id", "Desde el mar", "Otras", [], set())[0], "not_in_history")

    def test_forgotten_before_limit_and_artist_requires_another_song(self):
        rows = [favorite("a", "Día", "2020-01-01"), favorite("a", "Día", "2020-01-02"),
                favorite("b", "Dia - Remastered", "2026-01-01"),
                favorite("c", "Noche", "2020-02-02"), favorite("d", "Noche", "2020-03-02")]
        self.load(rows)
        options = dict(from_year=2020, to_year=2020, as_of=None, min_ms=30000,
                       min_days=1, forgotten_days=365, artist_days=90, limit=1)
        result = profile.forgotten(self.db, **options)
        self.assertEqual(result["candidate_count"], 1)
        only, = result["tracks"]
        self.assertEqual(only["title"], "Noche")
        self.assertEqual(only["last_compatible_listen"], date(2020, 3, 2))
        self.assertEqual(only["artist_last_listen"], date(2026, 1, 1))
        # Dos IDs de Noche sin otra canción dentro de la ventana del artista.
        options.update(as_of=date(2020, 3, 3), artist_days=35, forgotten_days=1, from_year=2020, limit=10)
        result = profile.forgotten(self.db, **options)
        self.assertNotIn("Noche", {t["title"] for t in result["tracks"]})

    def test_editions_and_start_signals_and_local_cli(self):
        self.load([favorite(code, "Viento", f"2025-0{month}-0{d}", reason_start="trackdone")
                   for code, month in [("a", 1), ("b", 2)] for d in range(1, 4)])
        options = known_tracks(self.db, self.day)
        row = {"title": "Viento", "artist": "Brisa", "fit": 4, "reason": "Noche"}
        recipe = {"playlists": [{"name": "Una", "known": [row]}]}
        report = batch.build_batch(self.db, recipe, [], batch.Limits(known=1, new=0))
        self.assertEqual(report["issue_counts"]["multiple_editions"], 1)
        recipe["edition_policy"] = "require_id"
        report = batch.build_batch(self.db, recipe, [], batch.Limits(known=1, new=0))
        self.assertEqual(report["validation"]["selected"], 0)
        row["recording_id"] = options[1]["recording_id"]
        path, out = self.root / "recipe.json", self.root / "result.json"
        path.write_text(json.dumps(recipe))
        with patch("sys.stdout", StringIO()), patch("listening_garden.catalog.urlopen") as network:
            main(["--db", str(self.path), "batch", "--recipe", str(path), "--output", str(out),
                  "--known", "1", "--new", "0"])
            network.assert_not_called()
        report = json.loads(out.read_text())
        selected, = report["playlists"]["Una"]["tracks"]
        self.assertEqual(selected["recording_id"], options[1]["recording_id"])
        self.assertEqual(selected["after_track"], 3)
        self.assertIn("3 días", selected["reason"])
        row["title"] = "Incorrecto"
        with self.assertRaisesRegex(ValueError, "no coincide"):
            read_candidates(self.db, recipe, [], include_new=False)

    def test_no_winner_on_provider_failure(self):
        self.load([favorite("x", "Cielo", "2024-01-01")])
        snapshot = self.snapshot([])
        snapshot["queries"] = [{"reference": 0, "kind": "base", "error": "Falló consulta"}]
        report = self.compare(snapshot)
        self.assertIsNone(report["best_in_pilot"])
        self.assertFalse(report["playlist"]["tracks"])
        self.assertEqual(report["capture_health"]["failed_queries"], 1)
        result = batch.build_batch(self.db, requested([candidate(1, "A")]), [snapshot],
                                   batch.Limits(known=0, new=1))
        self.assertEqual(result["capture_health"]["status"], "no_evidence")
        self.assertEqual(result["playlists"]["Una"]["deficit"], "capture_incomplete")

    def test_retry_only_failed_radio_and_reference(self):
        self.load([favorite("x", "Cielo", "2024-01-01")])
        recipe = {"references": [{"title": "Tema", "artist": a, "style": "Soul"} for a in ("A", "B")]}
        client = Mock(http_requests=0, cache_hits=0)
        seeds = [{"id": str(UUID(int=n)), "artist-credit": [{"artist": {"id": str(UUID(int=n+10))}}]}
                 for n in (1, 2)]
        ok = {"candidates": [candidate(3, "C")], "unresolved_mbids": []}
        with patch("listening_garden.discovery.resolve_seed", side_effect=[seeds[0], CatalogError("503")]), \
             patch("listening_garden.discovery.discover_from_seed", side_effect=[ok, CatalogError("503"), ok]):
            first = pilot.capture(self.db, client, recipe)
        self.assertEqual(diagnostics([first])["failed_references"], 1)
        self.assertEqual(diagnostics([first])["failed_queries"], 1)
        with patch("listening_garden.discovery.resolve_seed", side_effect=seeds), \
             patch("listening_garden.discovery.discover_from_seed", return_value=ok) as radio:
            repaired = pilot.capture(self.db, client, recipe, retry_from=first)
        self.assertEqual((repaired["reused_queries"], radio.call_count), (2, 4))
        self.assertEqual(diagnostics([repaired])["status"], "complete")
        with patch("listening_garden.discovery.resolve_seed") as lookup:
            result = pilot.capture(self.db, client, recipe, retry_from=repaired)
            self.assertEqual(result["reused_queries"], 6)
            lookup.assert_not_called()
        recipe["references"].reverse()
        with self.assertRaisesRegex(ValueError, "referencias"):
            pilot.capture(self.db, client, recipe, retry_from=repaired)

    def test_solver_preserves_better_single_solution(self):
        self.load([favorite("x", "Cielo", "2024-01-01")])
        tracks = [{**candidate(i, artist), "album": album, "album_artist": "Grupo"}
                  for i, (artist, album) in enumerate([("A", "X"), ("B", "Y"), ("A", "Z"),
                                                       ("B", "X"), ("C", "Y")], 1)]
        recipe = requested(tracks)
        for row in recipe["playlists"][0]["discoveries"][2:]:
            row["fit"] = 4
        limits = batch.Limits(known=0, new=3, per_album=1, per_artist=1)
        result = batch.build_batch(self.db, recipe, [self.snapshot(tracks)], limits)
        pl = result["playlists"]["Una"]
        self.assertEqual(pl["discoveries"], pl["independent_discoveries"])
        if pl["independent_status"] == "optimal":
            self.assertEqual(pl["discoveries"], 3)
            self.assertEqual(result["policy"]["method"], "cp_sat")
        with patch("listening_garden.batch_solver.solve", side_effect=ModuleNotFoundError(name="ortools")):
            fallback = batch.build_batch(self.db, recipe, [self.snapshot(tracks)], limits)
        self.assertEqual(fallback["playlists"]["Una"]["independent_status"], "heuristic")
        self.assertEqual(fallback["validation"]["status"], "partial")

    def test_credit_limits_and_final_validation(self):
        self.load([favorite("x", "Otro", "2024-01-01", artist=a) for a in ("A", "B")])
        tracks = [{**candidate(1, "A & B feat. C"), "artist_names": ["A", "B", "C"]}, candidate(2, "B")]
        recipe = requested(tracks)
        limits = batch.Limits(known=0, new=2, per_artist=1)
        snapshots = [self.snapshot(tracks)]
        result = batch.build_batch(self.db, recipe, snapshots, limits)
        self.assertEqual(result["validation"]["selected"], 1)
        pools, _ = read_candidates(self.db, recipe, snapshots)
        self.assertEqual(len(batch.allocate(pools, limits).lists["Una"]), 1)
        altered = deepcopy(result["playlists"])
        altered["Una"]["tracks"][0]["fit"] = 2
        with self.assertRaises(ValueError):
            validate_batch(altered, pools, limits)
        self.assertEqual(principal_keys("Mar & Sol", {"marsol", "mar", "sol"}), ("marsol",))
        with self.assertRaisesRegex(ValueError, "artista"):
            validate_tracks([{"artist": "Díaz", "title": "Uno"}, {"artist": "Diaz", "title": "Dos"}], 1)

    def test_validate_after_reordering_rejects_stale_or_inconsistent_report(self):
        self.load([favorite("x", "Cielo", "2024-01-01")])
        external = [candidate(1, "Uno"), candidate(2, "Dos")]
        snap = self.snapshot(external)
        recipe = requested(external)
        result = batch.build_batch(self.db, recipe, [snap], batch.Limits(known=0, new=2))
        saved = json.loads(json.dumps(result))
        tracks = saved["playlists"]["Una"]["tracks"]
        tracks.reverse()
        for i, t in enumerate(tracks, 1):
            t["position"] = i
        self.assertEqual(batch.revalidate(self.db, recipe, [snap], saved)["selected"], 2)
        changed = deepcopy(recipe)
        changed["playlists"][0]["discoveries"][0]["reason"] = "Otra razón"
        with self.assertRaisesRegex(ValueError, "Cambiaron"):
            batch.revalidate(self.db, changed, [snap], saved)
        with self.assertRaisesRegex(ValueError, "huella"):
            batch.revalidate(self.db, recipe, [snap], {})
        tracks[1] = deepcopy(tracks[0])
        tracks[1]["position"] = 2
        with self.assertRaisesRegex(ValueError, "repetida"):
            batch.revalidate(self.db, recipe, [snap], saved)

    def test_failures_are_distinct_from_empty_results(self):
        self.load([favorite("x", "Cielo", "2024-01-01")])
        snapshot = self.snapshot([])
        result = self.compare(snapshot)
        self.assertEqual(result["capture_health"]["status"], "complete")
        self.assertIsNotNone(result["best_in_pilot"])
        snapshot["queries"][0]["unresolved"] = 2
        health = diagnostics([snapshot])
        self.assertEqual(health["unresolved"], 2)
        self.assertEqual(health["status"], "partial")
        snapshot["queries"][0]["error"] = "503"
        snapshot["queries"][0]["candidates"] = [candidate(1, "Uno")]
        result = batch.build_batch(self.db, requested([candidate(1, "Uno")]), [snapshot],
                                   batch.Limits(known=0, new=1))
        self.assertEqual(result["validation"]["selected"], 0)

    def test_run_fingerprints(self):
        args = ("batch", "history", "2024-01-01", {"playlists": []})
        run = run_manifest(*args, [{"a": 1}, {"b": 2}], {"new": 3})
        self.assertTrue(matches_run({"run": run}, run_manifest(*args, [{"b": 2}, {"a": 1}], {"new": 3})))
        self.assertFalse(matches_run({}, run))
        self.assertFalse(matches_run({"run": run}, run_manifest(*args, [{"a": 2}], {"new": 3})))
        self.assertFalse(matches_run({"run": run}, run_manifest(*args, [{"a": 1}, {"b": 2}], {"new": 4})))
