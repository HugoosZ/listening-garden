from collections import Counter
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID

import duckdb

from listening_garden.batch import Candidate, Limits, allocate, assign_batch
from listening_garden.cli import main
from listening_garden.importing import manifest_fingerprint
from listening_garden.pilot import song_identity
from test_garden import track


def choice(title, artist, fit, novelty="known"):
    payload = {"title": title, "artist": artist}
    return Candidate(song_identity(payload), novelty, fit, payload)


class BatchTest(unittest.TestCase):
    def test_medium_batch_only_relaxes_automatic_exclusivity_when_it_helps(self):
        shared = choice("Compartida", "Uno", 5)
        pools = {"A": [shared], "B": [shared]}
        pools.update({name: [choice(name, name, 5)] for name in ("C", "D", "E")})
        scores = dict.fromkeys(pools, 5)
        limits = Limits(known=1, new=0)
        unavailable = ModuleNotFoundError(name="ortools")
        with patch("listening_garden.batch_solver.solve", side_effect=unavailable):
            automatic, policy = assign_batch(pools, limits, scores, None)
            explicit, explicit_policy = assign_batch(pools, limits, scores, 1)
        self.assertEqual(policy["reason"], "medium_repetition_improved")
        self.assertEqual(policy["solver"], {"status": "unavailable"})
        self.assertEqual(policy["comparison"]["exclusive_slots"], 4)
        self.assertEqual(policy["comparison"]["limited_slots"], 5)
        self.assertEqual(automatic.limits.max_lists, 2)
        self.assertEqual(explicit.limits.max_lists, 1)
        self.assertEqual(explicit_policy["source"], "explicit")
        self.assertIsNone(explicit_policy["comparison"])

        pools["B"].append(choice("Alternativa", "B", 5))
        with patch("listening_garden.batch_solver.solve") as solver:
            sufficient, policy = assign_batch(pools, limits, scores, None)
        solver.assert_not_called()
        self.assertEqual(sufficient.limits.max_lists, 1)
        self.assertEqual(policy["method"], "heuristic")
        self.assertIsNone(policy["comparison"])

    def test_strong_fit_can_repeat_and_request_order_does_not_change_selection(self):
        shared = choice("Favorita", "Uno", 5)
        pools = {
            "Llorar": [shared, choice("Suplente", "Dos", 3)],
            "Melancólico": [shared, choice("Suplente", "Tres", 4)],
            "Motivado": [choice("Favorita", "Uno", 3), choice("Enérgica", "Cuatro", 4)],
        }
        permissive = Limits(known=1, new=0)
        relaxed = allocate(pools, permissive)
        exclusive = allocate(pools, Limits(known=1, new=0, max_lists=1))
        self.assertEqual(set(relaxed.usages[shared.identity]), {"Llorar", "Melancólico"})
        self.assertEqual(len(exclusive.usages[shared.identity]), 1)
        self.assertIn(("enérgica", "cuatro"), relaxed.lists["Motivado"])
        self.assertEqual(relaxed.lists, allocate(dict(reversed(list(pools.items()))), permissive).lists)

    def test_low_fit_cannot_be_repeated_even_if_it_would_fill_a_slot(self):
        pools = {
            "A": [choice("La misma", "Uno", 5)],
            "B": [choice("La misma", "Uno", 3)],
        }
        assignment = allocate(pools, Limits(known=1, new=0))
        self.assertEqual(sum(map(len, assignment.lists.values())), 1)

    def test_cli_uses_history_and_blocks_ambiguous_aliases_across_captures(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "garden.duckdb"
            historical = root / "Streaming_History_Audio_2024.json"
            historical.write_text(json.dumps([
                track("J", f"2024-01-0{day}", artist="Uno", master_metadata_track_name="Favorita")
                for day in range(1, 4)
            ]))
            with patch("builtins.print"):
                main(["--db", str(database), "prepare", "--source", "spotify", "--input", str(root)])
            with duckdb.connect(str(database), read_only=True) as db:
                stamp = manifest_fingerprint(db)
            new, alias, ambiguous = (str(UUID(int=n)) for n in range(1, 4))
            snapshots = []
            for index, rows in enumerate((
                [{"mbid": new, "title": "Pista", "artist": "Dos", "history_status": "not_in_history",
                  "equivalent_mbids": [alias]}],
                [{"mbid": ambiguous, "title": "Otra ficha", "artist": "Dos", "history_status": "possible_version",
                  "equivalent_mbids": [alias]}],
            )):
                path = root / f"snapshot-{index}.json"
                path.write_text(json.dumps({"version": 1, "input_manifest_sha256": stamp,
                                            "as_of": "2024-01-03", "queries": [{"candidates": rows}]}))
                snapshots.extend(("--capture", str(path)))
            recipe = root / "recipe.json"
            recipe.write_text(json.dumps({"limits": {"max_lists_per_recording": 2}, "playlists": [{
                "name": "A",
                "known": [{"title": "Favorita", "artist": "Uno", "fit": 5, "reason": "Prueba de historial"}],
                "discoveries": [{"mbid": new, "fit": 5, "reason": "Prueba de identidad"}],
            }]}))
            output = root / "batch.json"
            with patch("sys.stdout", StringIO()), patch("listening_garden.catalog.urlopen") as network:
                self.assertEqual(main(["--db", str(database), "batch", "--recipe", str(recipe),
                                       *snapshots, "--known", "1", "--new", "1", "--output", str(output)]), 0)
                network.assert_not_called()
            report = json.loads(output.read_text())
            playlist = report["playlists"]["A"]
            self.assertEqual(Counter(track["novelty"] for track in playlist["tracks"]), {"known": 1})
            self.assertEqual(playlist["missing_discoveries"], 1)
            self.assertEqual(report["unavailable"]["A"], {"discovery": 1})
            self.assertEqual(report["limits"]["max_lists"], 2)
            self.assertEqual(report["policy"]["source"], "explicit")
            override = root / "override.json"
            with patch("sys.stdout", StringIO()):
                self.assertEqual(main(["--db", str(database), "batch", "--recipe", str(recipe),
                                       *snapshots, "--known", "1", "--new", "1", "--output", str(override),
                                       "--max-lists-per-recording", "1"]), 0)
            self.assertEqual(json.loads(override.read_text())["limits"]["max_lists"], 1)
