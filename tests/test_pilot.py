from collections import Counter
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID

import duckdb

from listening_garden.cli import main
from listening_garden.importing import manifest_fingerprint
from listening_garden.pilot import run_strategy, select_tracks, song_identity
from test_garden import track


def candidate(number, artist, *, history="not_in_history", scope="recording", aliases=()):
    return {
        "mbid": str(UUID(int=number)), "equivalent_mbids": list(aliases), "title": f"Tema {number}",
        "artist": artist, "history_status": history,
        "tags": [{"name": "soul", "scope": scope}], "spotify_uris": [],
    }


def response(ref, kind, *rows):
    return {"reference": ref, "kind": kind, "candidates": list(rows), "unresolved": 0}


class PlaylistPilotTest(unittest.TestCase):
    def test_pilot_cli_builds_playlist_and_compares_policies_from_same_capture(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        database = root / "garden.duckdb"
        (root / "Streaming_History_Audio_2024.json").write_text(json.dumps([
            track(f"Local{index}", day, artist=f"Artista {index // 2}",
                  master_metadata_track_name=f"Favorita {index}")
            for index in range(24) for day in ("2024-01-01", "2024-01-02", "2024-01-03")
        ]))
        with patch("builtins.print"):
            self.assertEqual(main(["--db", str(database), "prepare", "--source", "spotify",
                                   "--input", str(root)]), 0)
        with duckdb.connect(str(database), read_only=True) as db:
            fingerprint = manifest_fingerprint(db)
        references = [{"style": "Soul", "artist": f"Referencia {index}"} for index in range(4)]
        first = candidate(1, "Nuevo A")
        duplicate = candidate(8, "Nuevo A", aliases=[first["mbid"]])
        queries = [
            response(0, "base", first, candidate(2, "Nuevo B")),
            response(0, "more_tracks", first, duplicate, candidate(9, "Nuevo I"), candidate(10, "Nuevo J"),
                     candidate(11, "Nuevo K"), candidate(12, "Nuevo L"), candidate(13, "Nuevo M"),
                     candidate(14, "Nuevo N")),
            response(0, "more_artists", candidate(15, "Nuevo O")),
            response(1, "base", first, candidate(21, "Otro", history="possible_version")),
            response(2, "base", candidate(3, "Nuevo C"), candidate(4, "Nuevo D")),
            response(3, "base", candidate(5, "Nuevo E"), candidate(6, "Nuevo F")),
        ]
        capture = root / "capture.json"
        capture.write_text(json.dumps({
            "version": 1, "as_of": "2024-01-03", "captured_at": "2024-01-04T00:00:00Z",
            "input_manifest_sha256": fingerprint, "references": references, "queries": queries,
            "query_sizes": {}, "capture_cost": {"http_requests": 6, "cache_hits": 0},
        }))
        recipe = root / "recipe.json"
        recipe.write_text(json.dumps({"styles": {"Soul": []}}))
        output = root / "playlist.json"
        with patch("sys.stdout", StringIO()), patch("listening_garden.catalog.urlopen") as network:
            self.assertEqual(main(["--db", str(database), "pilot", "--recipe", str(recipe),
                                   "--capture", str(capture), "--budget", "4", "--output", str(output)]), 0)
            network.assert_not_called()

        report = json.loads(output.read_text())
        self.assertEqual(report["best_in_pilot"], "more_tracks")
        self.assertEqual(report["strategies"]["fixed"]["queries"], 4)
        self.assertEqual(report["strategies"]["more_tracks"]["queries"], 3)
        self.assertEqual(report["strategies"]["more_tracks"]["reserves"], 2)
        self.assertEqual(report["strategies"]["switch_reference"]["rounds"][2]["kind"], "base")
        self.assertEqual(report["strategies"]["fixed"]["reserves"], 0)
        playlist = report["playlist"]["tracks"]
        self.assertEqual(Counter(item["novelty"] for item in playlist), {"known": 24, "discovery": 6})
        self.assertEqual([item["position"] for item in playlist], list(range(1, 31)))
        self.assertEqual(len({song_identity(item) for item in playlist}), 30)
        self.assertLessEqual(max(Counter(song_identity(item)[1] for item in playlist).values()), 2)
        self.assertNotIn(duplicate["mbid"], {item.get("mbid") for item in playlist})
        self.assertEqual(report["playlist"]["destination_status"], "unverified")


def eligible(number, artist):
    return {**candidate(number, artist), "style_strength": 3, "references": [0]}


class CandidateSelectionTest(unittest.TestCase):
    def test_stronger_labels_cannot_hide_a_known_alias_or_end_the_search_early(self):
        first = candidate(1, "Uno", scope="artist")
        bridge = candidate(2, "Dos")
        heard = candidate(3, "Tres", history="known")
        first["equivalent_mbids"] = [bridge["mbid"]]
        bridge["equivalent_mbids"] = [heard["mbid"]]
        report, _ = run_strategy(
            "fixed", [{"style": "Soul"}] * 3, {
                (0, "base"): response(0, "base", first),
                (1, "base"): response(1, "base", candidate(1, "Uno"), bridge),
                (2, "base"): response(2, "base", heard, candidate(4, "Cuatro")),
            }, {"Soul": {"soul"}}, set(), [], known_count=0, new_count=1, reserve_count=0,
            budget=3, max_per_artist=2, min_style_strength=1,
        )
        self.assertEqual(report["queries"], 3)
        self.assertEqual(report["selected_discovery_mbids"], [candidate(4, "Cuatro")["mbid"]])

    def test_reserves_known_capacity_and_excludes_weak_or_already_heard_candidates(self):
        local = [{"title": "Favorita", "artist": "Uno"}]
        known, discoveries, _ = select_tracks(
            {"1": eligible(1, "Uno"), "2": eligible(2, "Dos")},
            local, known_count=1, new_count=1, max_per_artist=1, reserve_count=0,
        )
        self.assertEqual(known, local)
        self.assertEqual([item["artist"] for item in discoveries], ["Dos"])

        report, playlist = run_strategy(
            "fixed", [{"style": "Soul"}], {(0, "base"): response(
                0, "base", candidate(21, "Dos", history="known"),
                candidate(22, "Tres", scope="artist"), candidate(23, "Cuatro"),
            )}, {"Soul": {"soul"}}, set(), [], known_count=0, new_count=2,
            reserve_count=0, budget=1, max_per_artist=2, min_style_strength=2,
        )
        self.assertEqual(report["missing_discoveries"], 1)
        self.assertEqual(report["rounds"][0]["counts"], {"known": 1, "weak_style_match": 1})
        self.assertEqual([item["artist"] for item in playlist["tracks"]], ["Cuatro"])
