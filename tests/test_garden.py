import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import duckdb


def track(identifier, day, *, artist="Mar de Papel", ms=80_000, time="00:00:00Z", **fields):
    return {
        "ts": f"{day}T{time}",
        "ms_played": ms,
        "spotify_track_uri": f"spotify:track:{identifier}",
        "master_metadata_track_name": f"Canción {identifier}",
        "master_metadata_album_artist_name": artist,
        "master_metadata_album_album_name": "Patio",
        "ip_addr": "192.0.2.1",
        "username": "fixture-only",
        **fields,
    }


class GardenTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.database = self.directory / "garden.duckdb"

    def save(self, name, rows):
        path = self.directory / f"Streaming_History_{name}.json"
        path.write_text(json.dumps(rows), encoding="utf-8")
        return path

    def cli(self, *args, success=True):
        result = subprocess.run(
            [sys.executable, "-m", "listening_garden", "--db", str(self.database), *args],
            capture_output=True, text=True, check=False,
        )
        if success:
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)
        self.assertNotEqual(result.returncode, 0)
        return result.stderr

    def prepare(self, *args, **options):
        return self.cli("prepare", "--source", "spotify", "--input", str(self.directory),
                        *args, **options)

    def test_classifies_and_reconciles_overlaps_without_exposing_private_fields(self):
        a = track("A", "2021-05-01")
        b = track("B", "2021-05-01")
        original = self.save("Audio_2021", [
            a, a, b, track("E", "2021-05-02", spotify_track_uri=None, spotify_episode_uri="episode"),
            track("U", "2021-05-02", spotify_track_uri=None),
            track("I", "2021-05-02", ms=-1),
            track("K", "2021-05-02", spotify_track_uri=None, audiobook_chapter_uri="book"),
        ])
        before = original.read_bytes()
        self.save("Audio_2021_1", [
            {**a, "ts": "2021-04-30T20:00:00-04:00", "master_metadata_track_name": "Otra ficha"},
            track("A", "2021-05-01", ms=1000),
        ])
        self.save("Video_2021", [a])
        result = self.prepare("--allow-invalid")
        self.assertEqual(result, self.prepare("--allow-invalid"))
        self.assertEqual((result["read"], result["plays"], result["overlap"], result["excluded"]),
                         (10, 4, 1, 5))
        self.assertEqual(result["classified"]["video"]["track"], 1)
        self.assertEqual(result["classified"]["audio"]["episode"], 1)
        self.assertEqual(result["classified"]["audio"]["audiobook"], 1)
        self.assertEqual(result["classified"]["audio"]["invalid"], 1)
        self.assertEqual(original.read_bytes(), before)
        with duckdb.connect(str(self.database), read_only=True) as db:
            allowed_columns = {
                "source", "source_track_id", "recording_id", "played_at", "played_ms",
                "occurrence", "title", "album_artist", "album", "reason_start", "reason_end",
                "skipped", "shuffle",
            }
            self.assertEqual({row[0] for row in db.execute("DESCRIBE plays").fetchall()},
                             allowed_columns)
            self.assertEqual(db.execute("SELECT count(*) FROM import_files").fetchone(), (3,))
            self.assertEqual(db.execute("SELECT count(*) FROM recordings").fetchone(), (2,))

    def test_bad_delivery_keeps_previous_snapshot_and_redacts_error(self):
        self.save("Audio_2020", [track("A", "2020-01-01")])
        self.prepare()
        malformed = self.save("Audio_2021", [])
        malformed.write_text('{"username":"private-value"', encoding="utf-8")
        self.assertNotIn("private-value", self.prepare("--allow-invalid", success=False))
        self.assertEqual(self.cli("profile")["events"], 1)
        self.save("Audio_2020", [track("B", "2020-01-01"), track("C", "2020-01-01")])
        self.save("Audio_2021", [])
        self.assertEqual(self.prepare()["plays"], 2)
        self.assertEqual(self.cli("profile")["events"], 2)

    def test_invalid_rows_require_explicit_permission_to_replace_the_active_delivery(self):
        self.save("Audio_2020", [track("A", "2020-01-01"), track("B", "2020-02-01")])
        self.prepare()
        before = self.cli("profile", "--top", "10")

        self.save("Audio_2020", [track("C", "2020-03-01"),
                                 track("Invalid", "2020-04-01", ms=-1)])
        self.save("Video_2020", [None])
        error = self.prepare(success=False)
        self.assertIn("2 registros inválidos", error)
        self.assertIn("--allow-invalid", error)
        self.assertEqual(self.cli("profile", "--top", "10"), before)

        report = self.prepare("--allow-invalid")
        self.assertEqual((report["read"], report["plays"], report["excluded"]), (3, 1, 2))
        self.assertEqual(self.cli("profile", "--top", "10")["top_tracks"][0]["title"], "Canción C")

        self.save("Audio_2020", [None])
        self.assertIn("no contiene pistas de audio válidas",
                      self.prepare("--allow-invalid", success=False))
        self.assertEqual(self.cli("profile")["events"], 1)

    def test_meaningful_plays_must_span_at_least_thirty_days_to_be_persistent(self):
        self.save("Audio_2026", [
            track("NewYear", "2025-12-31"),
            track("NewYear", "2026-01-01"),
            track("NewYear", "2026-03-01", ms=8_000),
            track("Boundary", "2025-12-31"),
            track("Boundary", "2026-01-29"),
            track("Boundary", "2026-01-30"),
            track("SameYear", "2026-01-01"),
            track("SameYear", "2026-03-01"),
        ])
        self.prepare()

        previous = self.cli("profile", "--as-of", "2026-01-29")
        self.assertEqual(previous["persistent"], 0)
        report = self.cli("profile", "--top", "10")
        patterns = {row["title"]: row["listening_pattern"] for row in report["top_tracks"]}
        self.assertEqual(report["persistent"], 1)
        self.assertEqual(patterns, {"Canción NewYear": "other", "Canción Boundary": "persistent",
                                    "Canción SameYear": "other"})

    def test_profile_and_forgotten_use_days_and_respect_the_cutoff(self):
        rows = [
            track("Persistent", day)
            for day in ("2019-01-01", "2020-02-01", "2021-03-01")
        ]
        rows.extend(track("Burst", "2021-02-01", time=f"00:00:{i:02d}Z") for i in range(8))
        rows.extend(track("InactiveArtist", day, artist="Río Sur")
                    for day in ("2019-01-01", "2019-05-01", "2021-02-01"))
        rows.extend([
            track("Brief", "2020-01-01", ms=8_000),
            track("Persistent", "2025-12-10", ms=8_000),
            track("Recent", "2025-12-08"),
            track("Persistent", "2026-05-01", master_metadata_track_name="Ficha futura"),
        ])
        self.save("Audio_2026", rows)
        self.prepare()

        summary = self.cli("profile", "--as-of", "2026-01-01", "--top", "10")
        self.assertEqual((summary["brief_exposure"], summary["concentrated"], summary["persistent"]),
                         (1, 1, 2))
        self.assertEqual(summary["top_tracks"][0]["title"], "Canción Recent")
        self.assertEqual(summary["top_tracks"][0]["meaningful_days"], 1)

        output = self.directory / "playlist.json"
        args = ("forgotten", "--from-year", "2018", "--to-year", "2021",
                "--as-of", "2026-01-01", "--output", str(output))
        result = self.cli(*args)
        self.assertEqual((result["candidate_count"], result["selected"]), (1, 1))
        original = output.read_text()
        selected, = json.loads(original)["tracks"]
        self.assertEqual(selected["title"], "Canción Persistent")
        self.assertEqual(selected["period_days"], 3)
        self.assertEqual(selected["last_listen"], "2021-03-01")
        self.assertEqual(selected["artist_last_listen"], "2025-12-08")
        self.assertEqual(selected["identifiers"], [{"source": "spotify", "id": "spotify:track:Persistent"}])
        self.assertIn("3 días de escucha", selected["reason"])
        self.assertIn("ya existe", self.cli(*args, success=False))
        self.assertEqual(output.read_text(), original)

    def test_forgotten_requires_another_recording_even_if_windows_overlap(self):
        self.save("Audio_2026", [track("A", "2026-01-01", artist="Río Sur"),
                                 track("B", "2026-01-02", artist="Mar de Papel"),
                                 track("C", "2026-01-05", artist="mar de papel")])
        self.prepare()
        output = self.directory / "playlist.json"
        result = self.cli("forgotten", "--from-year", "2026", "--to-year", "2026",
                          "--min-days", "1", "--forgotten-days", "3",
                          "--artist-days", "7", "--output", str(output))
        self.assertEqual(result["selected"], 1)
        self.assertEqual(json.loads(output.read_text())["tracks"][0]["title"], "Canción B")
