from collections import Counter
from datetime import date
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID

import duckdb

from listening_garden import profile
from listening_garden.batch import Candidate, Limits, allocate, assign_batch, build_batch, prepare_pools, read_candidates
from listening_garden.cli import main
from listening_garden.importing import manifest_fingerprint
from listening_garden.pilot import known_tracks, song_identity
from test_garden import track


def choice(title, artist, fit, novelty="known"):
    payload = {"title": title, "artist": artist}
    return Candidate(song_identity(payload), novelty, fit, payload)


class BatchTest(unittest.TestCase):
    def test_known_tracks_and_profile_use_utc_near_midnight(self):
        rows = [
            track("Local", "2024-01-02", time="01:00:00Z"),
            track("Local", "2024-01-02", time="05:00:00Z"),
            track("Local", "2024-01-03", time="05:00:00Z"),
            track("UTC", "2024-01-01", time="23:30:00Z"),
            track("UTC", "2024-01-02", time="02:30:00Z"),
            track("UTC", "2024-01-03", time="02:30:00Z"),
            track("UTC", "2024-01-04", time="01:00:00Z"),
        ]
        cutoff = date(2024, 1, 3)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "garden.duckdb"
            (root / "Streaming_History_Audio_2024.json").write_text(json.dumps(rows))
            with patch("builtins.print"):
                self.assertEqual(main(["--db", str(database), "prepare", "--source", "spotify",
                                       "--input", directory]), 0)
            results = []
            for zone in ("UTC", "America/Santiago"):
                with duckdb.connect(str(database), read_only=True) as db:
                    db.execute("SET TimeZone = ?", [zone])
                    known = known_tracks(db, cutoff)
                    self.assertEqual([(row["title"], row["meaningful_days"]) for row in known],
                                     [("Canción UTC", 3)])
                    summary = profile.summarize(db, cutoff, profile.MIN_PLAY_MS, top=2)
                    self.assertEqual(db.execute("SELECT current_setting('TimeZone')").fetchone(), (zone,))
                    self.assertEqual(profile.cutoff(db, None), date(2024, 1, 4))
                self.assertEqual(summary["events"], 6)
                results.append((known, summary))
            self.assertEqual(results[0], results[1])

    def test_homonymous_albums_do_not_share_a_cap(self):
        first = choice("Primera", "Uno", 5)
        second = choice("Segunda", "Dos", 4)
        for item in (first, second):
            item.track["album"] = "Grandes éxitos"
        limits = Limits(known=2, new=0, per_album=1)
        for release in (None, str(UUID(int=12))):
            with self.subTest(release=release):
                first.track["release_mbid"] = release
                pools = prepare_pools({"A": [first, second]})
                selected = allocate(pools, limits).lists["A"]
                self.assertEqual(set(selected), {first.identity, second.identity})

    def test_same_album_credit_can_link_to_a_release(self):
        first = choice("Primera", "Intérprete uno", 5)
        second = choice("Segunda", "Intérprete dos", 4)
        release = str(UUID(int=12))
        first.track.update(album="Grandes éxitos", album_artist="Artista del álbum", release_mbid=release)
        second.track.update(album="Grandes éxitos", album_artist="Artista del álbum")
        unrelated = choice("Tercera", "Artista del álbum", 3)
        unrelated.track.update(album="Grandes éxitos", album_artist="Otro artista")
        pools = prepare_pools({"A": [first, second, unrelated]})
        self.assertEqual([item.album == first.album for item in pools["A"]], [True, True, False])
        limits = Limits(known=3, new=0, per_album=1)
        selected = allocate(pools, limits).lists["A"]
        self.assertEqual(set(selected), {first.identity, unrelated.identity})

    def test_capture_equivalence_is_transitive_and_independent_of_order(self):
        first, alias, heard = (str(UUID(int=n)) for n in range(1, 4))
        tracks = [
            {"mbid": first, "title": "Una", "equivalent_mbids": [alias], "history_status": "not_in_history"},
            {"mbid": alias, "title": "Dos", "equivalent_mbids": [heard], "history_status": "not_in_history"},
            {"mbid": heard, "title": "Tres", "equivalent_mbids": [], "history_status": "known"},
        ]
        snapshots = [
            {"version": 1, "input_manifest_sha256": "fixture", "as_of": "2024-01-01",
             "queries": [{"candidates": [{**item, "artist": "Artista"}]}]}
            for item in tracks
        ]
        recipe = {"playlists": [{"name": "Lista", "known": [], "discoveries": [
            {"mbid": identity, "fit": 4, "reason": "Prueba"} for identity in (first, alias)
        ]}]}
        with patch("listening_garden.candidates.manifest_fingerprint", return_value="fixture"), patch(
            "listening_garden.candidates.known_tracks", return_value=[],
        ), patch("listening_garden.snapshots.History.read") as history:
            history.return_value.annotate.side_effect = lambda t: t
            for order in (snapshots, list(reversed(snapshots))):
                pools, evidence = read_candidates(None, recipe, order)
                self.assertEqual(pools["Lista"], [])
                self.assertEqual(evidence["unavailable"]["Lista"]["discovery"], 2)

    def test_album_cap_groups_different_credits_and_verifies_recipe_limits(self):
        release = str(UUID(int=12))
        pools = {"A": [
            Candidate((str(n),), "known", 5, {
                "title": f"Tema {n}", "artist": f"Crédito {n}", "album": f"Edición {n}",
                "release_mbid": release, "meaningful_days": 3,
            })
            for n in range(3)
        ]}
        pools["A"].append(choice("Otra", "Crédito 0", 4))
        pools["A"][-1].track["meaningful_days"] = 3
        recipe = {"limits": {"max_tracks_per_artist_per_list": 1,
                             "max_tracks_per_artist_in_batch": 1,
                             "max_tracks_per_album_per_list": 1}}
        with patch("listening_garden.batch.read_candidates", return_value=(pools, {})):
            report = build_batch(None, recipe, [], Limits(known=4, new=0))
            recipe["limits"]["prefer_unique_recordings"] = True
            with self.assertRaisesRegex(ValueError, "prefer_unique_recordings"):
                build_batch(None, recipe, [], Limits())
        self.assertEqual(report["playlists"]["A"]["known"], 2)
        self.assertEqual(report["playlists"]["A"]["album_coverage"]["release_mbid"], 1)
        self.assertEqual(report["playlists"]["A"]["album_coverage"]["unknown"], 1)
        self.assertEqual(report["limits"]["per_artist"], 1)
        self.assertEqual(report["limits"]["artist_in_batch"], 1)

    def test_independent_score_is_optimized_when_solver_is_installed(self):
        try:
            import ortools
        except ModuleNotFoundError:
            self.skipTest("Extra solver no instalado")
        from listening_garden.batch import independent_baselines

        # La primera elección (X/Uno) bloquea las dos alternativas por álbum y artista.
        tracks = [("X", "Uno", "Compartido", 5), ("Y", "Uno", "Otro", 4), ("Z", "Dos", "Compartido", 4)]
        pool = [Candidate((title,), "known", fit, {"title": title, "artist": artist, "album": album})
                for title, artist, album, fit in tracks]
        pool[0].track["album_artist"] = pool[2].track["album_artist"] = "Amigos"
        limits = Limits(known=2, new=0, per_album=1, per_artist=1)
        baselines, statuses = independent_baselines({"A": pool}, limits)
        self.assertEqual(statuses["A"], "optimal")
        self.assertEqual(sum(item.fit for item in baselines["A"]), 8)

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
            invalid = root / "captura-invalida.json"
            invalid.write_text(json.dumps({"version": 1, "input_manifest_sha256": stamp,
                                           "as_of": "2024-01-03", "queries": None}))
            with patch("sys.stderr", StringIO()) as stderr, self.assertRaises(SystemExit) as error:
                main(["--db", str(database), "batch", "--recipe", str(recipe),
                      "--capture", str(invalid), "--output", str(root / "invalid.json")])
            self.assertEqual(error.exception.code, 1)
            self.assertIn("Captura captura-invalida.json: campo queries inválido", stderr.getvalue())
