from io import BytesIO, StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from uuid import UUID

from listening_garden.catalog import CatalogClient, CatalogError, MAX_ATTEMPTS
from listening_garden.cli import main
from listening_garden.discovery import History, discovery_results, merge_equivalent, recording_metadata, resolve_seed
from test_garden import track


def identity(number: int) -> str:
    return str(UUID(int=number))


class DiscoveryTest(unittest.TestCase):
    def test_metadata_keeps_discoveries_when_release_enrichment_fails(self):
        mid = identity(1)
        recording = {"recording": {"name": "Pista"}}
        release = {"mbid": identity(2), "name": "Álbum"}
        invalid = CatalogError("respuesta inválida")
        client = Mock()
        client.get.side_effect = [invalid, {mid: recording}, {mid: {"release": release}}]
        self.assertEqual(recording_metadata(client, [mid]), {mid: {**recording, "release": release}})
        client.get.side_effect = [invalid, {mid: recording}, invalid]
        self.assertEqual(recording_metadata(client, [mid]), {mid: recording})

    def test_discover_resolves_and_excludes_known_and_ambiguous_from_novelty(self):
        seed, alternate, artist = map(identity, (1, 2, 3))
        familiar, variant, new, duplicate, missing, linked, clean = map(identity, range(4, 11))
        short, unrelated, seed_variant, seed_alias = map(identity, range(12, 16))
        credit = [{"name": "Uno", "artist": {"id": artist}}]
        standard = {"id": seed, "title": "Referencia", "artist-credit": credit}
        seed_details = {**standard, "genres": [{"name": "pop", "count": 2}], "isrcs": ["CLABC2600002"]}
        radio = {
            artist: [{"recording_mbid": mid, "similar_artist_mbid": artist,
                      "similar_artist_name": "Uno", "total_listen_count": 4}
                     for mid in (seed, familiar, variant, new, duplicate, missing, linked, clean,
                                 short, unrelated, seed_variant, seed_alias)],
            identity(11): [{"recording_mbid": new, "similar_artist_mbid": identity(11),
                            "similar_artist_name": "Dos"}],
        }
        fields = {
            familiar: ("Escuchada", {}),
            variant: ("Escuchada (movie mix)", {}),
            new: ("Nueva", {"isrcs": ["CLABC2600001"]}),
            duplicate: ("Nueva", {"isrcs": ["CLABC2600001"]}),
            clean: ("Nueva", {"isrcs": ["CLABC2600001"]}),
            linked: ("Otro título", {"url_rels": [
                {"url": "https://open.spotify.com/track/ABCDEFGHIJKLMNOPQRSTUV"}]}),
            short: ("Girasol", {}),
            unrelated: ("Girasol", {}),
            seed_variant: ("Referencia", {"isrcs": ["CLABC2600002"]}),
            seed_alias: ("Referencia", {"isrcs": ["CLABC2600002"]}),
        }
        metadata = {
            mid: {"recording": {"name": name, **extra},
                  "artist": {"name": "Otro" if mid == unrelated else "Uno"},
                  "tag": {"recording": [{"tag": "pop", "count": 1}]}
                  if mid == new else {"artist": [{"tag": "soul"}]}}
            for mid, (name, extra) in fields.items()
        }
        metadata[duplicate]["release"] = {
            "mbid": identity(16), "name": "Álbum de prueba", "album_artist_name": "Crédito del lanzamiento",
        }

        recordings = {
            seed: seed_details,
            new: {**standard, "id": new, "title": "Nueva"},
            duplicate: {**standard, "id": new, "title": "Nueva"},
            clean: {**standard, "id": clean, "title": "Nueva", "disambiguation": "clean"},
            seed_variant: {**seed_details, "id": seed_variant, "disambiguation": "radio edit"},
            seed_alias: seed_details,
        }

        def fetch(request, **kwargs):
            path = urlparse(request.full_url).path
            if path == "/ws/2/recording":
                self.assertIn('recording:"Referencia" AND artist:Uno',
                              parse_qs(urlparse(request.full_url).query)["query"])
                result = {"recordings": [
                    {**standard, "id": alternate, "disambiguation": "Dolby Atmos mix"}, standard,
                ]}
            elif path.startswith("/ws/2/recording/"):
                result = recordings[path.rsplit("/", 1)[1]]
            elif path == f"/1/lb-radio/artist/{artist}":
                self.assertEqual(parse_qs(urlparse(request.full_url).query)["pop_begin"], ["0"])
                result = radio
            else:
                self.assertEqual(path, "/1/metadata/recording/")
                result = metadata
            return BytesIO(json.dumps(result).encode())

        with TemporaryDirectory() as directory:
            data = Path(directory)
            database = data / "garden.duckdb"
            source = data / "Streaming_History_Audio_2024.json"
            source.write_text(json.dumps([
                track("A", "2024-01-01", artist="Uno", master_metadata_track_name="Referencia"),
                track("B", "2024-01-02", artist="Uno", master_metadata_track_name="Escuchada"),
                track("ABCDEFGHIJKLMNOPQRSTUV", "2024-01-03", artist="Uno"),
                track("C", "2024-01-04", artist="Uno feat. Dos",
                      master_metadata_track_name="Girasol - Película: La ciudad"),
            ]))
            with patch("builtins.print"):
                self.assertEqual(main(["--db", str(database), "prepare", "--source", "spotify",
                                       "--input", directory]), 0)
            options = ["--db", str(database), "discover", "--title", "Referencia", "--artist", "Uno"]
            first = data / "first.json"
            with patch("listening_garden.catalog.urlopen", side_effect=fetch) as request:
                with patch("listening_garden.catalog.sleep"), patch("builtins.print"):
                    self.assertEqual(main([*options, "--output", str(first)]), 0)
                self.assertEqual(request.call_count, 9)
            repeated = data / "repeated.json"
            with patch("listening_garden.catalog.urlopen") as request, patch("builtins.print"):
                self.assertEqual(main([*options, "--output", str(repeated)]), 0)
                request.assert_not_called()

            report = json.loads(first.read_text())
            copied = json.loads(repeated.read_text())
            self.assertEqual(report.pop("cache"), {"hits": 0, "http_requests": 9})
            self.assertEqual(copied.pop("cache"), {"hits": 9, "http_requests": 0})
            self.assertEqual(report, copied)
            self.assertEqual(report["seed"]["mbid"], seed)
            self.assertEqual(report["seed"]["history_status"], "known")
            self.assertEqual(report["unresolved_mbids"], [missing])
            self.assertEqual(report["coverage"]["candidate_statuses"],
                             {"known": 3, "possible_version": 2, "not_in_history": 3})
            self.assertEqual(report["coverage"]["by_seed_genre"][0]["with_matching_tag"]["recording"], 1)
            candidates = {item["mbid"]: item for item in report["candidates"]}
            self.assertEqual(candidates[new]["equivalent_mbids"], [duplicate])
            self.assertEqual(candidates[new]["release_mbid"], identity(16))
            self.assertEqual(candidates[new]["album"], "Álbum de prueba")
            self.assertEqual(candidates[new]["album_artist"], "Crédito del lanzamiento")
            self.assertEqual(candidates[clean]["equivalent_mbids"], [])
            self.assertEqual(candidates[clean]["disambiguation"], "clean")
            self.assertEqual(len(candidates[new]["provenance"]), 2)
            self.assertEqual(candidates[linked]["history_evidence"], "spotify_id")
            self.assertEqual(candidates[short]["history_status"], "possible_version")
            self.assertEqual(candidates[short]["history_evidence"], "short_title_and_compatible_credit")
            self.assertEqual(candidates[unrelated]["history_status"], "not_in_history")
            self.assertEqual(candidates[seed_variant]["disambiguation"], "radio edit")
            self.assertNotIn(seed_alias, candidates)

            with patch("listening_garden.catalog.urlopen") as request, patch("sys.stderr", StringIO()) as stderr:
                with self.assertRaises(SystemExit) as error:
                    main(["--db", str(database), "discover", "--title", "Otra canción", "--artist", "Uno", "--mbid", seed,
                          "--output", str(data / "wrong-seed.json")])
                self.assertEqual(error.exception.code, 1)
                self.assertIn("corresponde a «Referencia» de Uno", stderr.getvalue())
                request.assert_not_called()
            self.assertFalse((data / "wrong-seed.json").exists())

    def test_invalid_search_response_does_not_poison_cache_and_old_entries_are_replaced(self):
        with TemporaryDirectory() as directory, patch("listening_garden.catalog.sleep"):
            cache = Path(directory)
            client = CatalogClient(cache)
            with patch("listening_garden.catalog.urlopen", return_value=BytesIO(b'{"recordings": null}')):
                with self.assertRaisesRegex(CatalogError, "respuesta de catálogo inválida"):
                    resolve_seed(client, "Referencia", "Uno", None)
            self.assertEqual(list(cache.iterdir()), [])

            search = {"query": 'recording:"Referencia" AND artist:Uno', "limit": 5, "fmt": "json"}
            with patch("listening_garden.catalog.urlopen", return_value=BytesIO(b'{"recordings": []}')):
                self.assertEqual(client.get("musicbrainz", "recording", **search), {"recordings": []})
            entry, = cache.iterdir()
            entry.write_text(json.dumps({"body": {"recordings": None}, "saved_at": time()}))

            client = CatalogClient(cache)
            with patch("listening_garden.catalog.urlopen", return_value=BytesIO(b'{"recordings": []}')) as request:
                for _ in range(2):
                    with self.assertRaisesRegex(CatalogError, "no encontró una coincidencia exacta"):
                        resolve_seed(client, "Referencia", "Uno", None)
                request.assert_called_once()
            self.assertEqual(client.cache_hits, 1)
            self.assertEqual(json.loads(entry.read_text())["body"], {"recordings": []})

    def test_redirected_recording_is_checked_against_history(self):
        client = Mock()
        current = identity(4)
        client.get.return_value = {
            "id": current, "title": "Título actual",
            "artist-credit": [{"name": "Nombre actual", "artist": {"id": identity(5)}}],
        }
        match = ("título actual", "nombre actual")
        history = History({match}, {match}, {match}, set(), {"nombre actual"}, set(), set())
        shared = {"title": "Título anterior", "artist": "Nombre anterior", "isrcs": ["CLABC2600001"],
                  "disambiguation": None, "provenance": [], "tags": [], "spotify_uris": [],
                  "history_status": "not_in_history", "artist_in_history": False}
        candidates = [{**shared, "mbid": identity(n)} for n in (1, 2)]
        seed = {**shared, "mbid": identity(3), "title": "Referencia"}

        resolved, = merge_equivalent(client, candidates, seed, history)

        self.assertEqual(resolved["mbid"], current)
        self.assertEqual(resolved["equivalent_mbids"], [identity(1), identity(2)])
        self.assertEqual((resolved["title"], resolved["artist"]), ("Título actual", "Nombre actual"))
        self.assertEqual(resolved["history_status"], "known")
        self.assertEqual(resolved["history_evidence"], "title_and_artist")
        self.assertTrue(resolved["artist_in_history"])

        history.titles.clear()
        candidates[0].update(history_status="known", history_evidence="musicbrainz_recording_id")
        resolved, = merge_equivalent(client, candidates, seed, history)
        self.assertEqual(resolved["history_status"], "known")
        self.assertEqual(resolved["history_evidence"], "musicbrainz_recording_id")

    def test_unavailable_recording_lookup_preserves_cached_equivalences(self):
        shared = {"title": "Nueva", "artist": "Uno", "isrcs": ["CLABC2600001"],
                  "disambiguation": None, "provenance": [], "tags": [], "spotify_uris": []}
        known = {**shared, "mbid": identity(1), "history_status": "known", "history_evidence": "spotify_id"}
        candidate = {**shared, "mbid": identity(2), "history_status": "not_in_history"}
        seed = {**shared, "mbid": identity(3), "history_status": "not_in_history"}
        history = History(set(), set(), set(), set(), set(), set(), set())
        cached_title = {**candidate, "title": "Otra pista", "isrcs": ["CLABC2600002"]}
        candidates = [known, candidate, *({**cached_title, "mbid": identity(n)} for n in (4, 5))]
        recording = {"id": identity(5), "title": "Otra pista",
                     "artist-credit": [{"name": "Uno", "artist": {"id": identity(6)}}]}
        unavailable = HTTPError("https://musicbrainz.org", 503, "error", {"Retry-After": "60"}, BytesIO())

        with TemporaryDirectory() as directory, patch("listening_garden.catalog.sleep"):
            cache = Path(directory)
            with patch("listening_garden.catalog.urlopen",
                       side_effect=lambda *args, **kwargs: BytesIO(json.dumps(recording).encode())):
                client = CatalogClient(cache)
                for value in (4, 5):
                    client.get("musicbrainz", f"recording/{identity(value)}", fmt="json",
                               inc="artist-credits+genres+isrcs")
            client = CatalogClient(cache)
            with patch("listening_garden.catalog.urlopen", side_effect=unavailable) as request:
                resolved = merge_equivalent(client, candidates, seed, history)
                request.assert_called_once()
            self.assertEqual(client.cache_hits, 2)

        self.assertEqual([item["mbid"] for item in resolved], [identity(1), identity(2), identity(5)])
        self.assertEqual([item["equivalent_mbids"] for item in resolved], [[], [], [identity(4)]])
        self.assertEqual(resolved[1]["history_status"], "possible_version")
        self.assertEqual(resolved[1]["history_evidence"], "shared_isrc_with_history_match")

    def test_radio_rejects_invalid_mbid_rows_and_caches_empty_results(self):
        artist = identity(1)
        with TemporaryDirectory() as directory, patch("listening_garden.catalog.sleep"):
            cache = Path(directory)
            client = CatalogClient(cache)
            for row in ({}, {"recording_mbid": None}, {"recording_mbid": "inválido"}):
                with self.subTest(row=row):
                    invalid = {artist: [row]}
                    response = BytesIO(json.dumps(invalid).encode())
                    with patch("listening_garden.catalog.urlopen", return_value=response):
                        with self.assertRaisesRegex(CatalogError, "respuesta de catálogo inválida"):
                            discovery_results(client, artist, "medium", 3, 2)
                    self.assertEqual(list(cache.iterdir()), [])

            with patch("listening_garden.catalog.urlopen", return_value=BytesIO(b'{}')) as request:
                self.assertEqual(discovery_results(client, artist, "medium", 3, 2), {})
                request.assert_called_once()
            entry, = cache.iterdir()
            entry.write_text(json.dumps({"body": invalid, "saved_at": time()}))

            client = CatalogClient(cache)
            empty = {artist: []}
            response = BytesIO(json.dumps(empty).encode())
            with patch("listening_garden.catalog.urlopen", return_value=response) as request:
                for _ in range(2):
                    self.assertEqual(discovery_results(client, artist, "medium", 3, 2), {})
                request.assert_called_once()
            self.assertEqual(client.cache_hits, 1)
            self.assertEqual(json.loads(entry.read_text())["body"], empty)

    def test_temporary_http_errors_are_retried_and_hard_failures_are_not_cached(self):
        def error(code, delay=None):
            return HTTPError("https://musicbrainz.org", code, "error",
                             {"Retry-After": delay} if delay else {}, BytesIO())

        with TemporaryDirectory() as directory:
            client = CatalogClient(Path(directory))
            with patch("listening_garden.catalog.urlopen", side_effect=[
                error(503, "2"), BytesIO(b'{"recordings": []}'),
            ]) as request, patch("listening_garden.catalog.sleep") as sleep:
                self.assertEqual(client.get("musicbrainz", "recording", fmt="json"), {"recordings": []})
                self.assertEqual(request.call_count, 2)
                sleep.assert_any_call(2)
            with patch("listening_garden.catalog.urlopen", side_effect=error(400)) as request:
                with patch("listening_garden.catalog.sleep"), self.assertRaisesRegex(CatalogError, "400"):
                    client.get("musicbrainz", "recording", query="other")
                self.assertEqual(request.call_count, 1)
            self.assertEqual(len(list(Path(directory).iterdir())), 1)

    def test_extended_retries_stop_on_success_or_at_the_attempt_limit(self):
        def unavailable():
            return HTTPError("https://musicbrainz.org", 503, "error", {}, BytesIO())

        with TemporaryDirectory() as directory:
            cache = Path(directory)
            with patch("listening_garden.catalog.urlopen", side_effect=[
                unavailable(), unavailable(), unavailable(), unavailable(), BytesIO(b'{"recordings": []}'),
            ]) as request, patch("listening_garden.catalog.sleep"):
                client = CatalogClient(cache)
                self.assertEqual(client.get("musicbrainz", "recording", query="ok"), {"recordings": []})
                self.assertEqual(request.call_count, 5)

            with patch("listening_garden.catalog.urlopen", side_effect=[
                unavailable() for _ in range(MAX_ATTEMPTS)
            ]) as request, patch("listening_garden.catalog.sleep") as wait, patch(
                "listening_garden.catalog.monotonic", side_effect=range(0, 6 * MAX_ATTEMPTS, 2),
            ):
                with self.assertRaisesRegex(CatalogError, "503"):
                    CatalogClient(cache).get("musicbrainz", "recording", query="unavailable")
                self.assertEqual(request.call_count, MAX_ATTEMPTS)
                self.assertEqual([call.args[0] for call in wait.call_args_list if call.args[0]],
                                 [1, 2, 4, 8, 10, 10, 10])
                self.assertEqual(len(list(cache.iterdir())), 1)

    def test_retry_after_longer_than_the_wait_budget_stops_without_retrying(self):
        unavailable = HTTPError("https://musicbrainz.org", 503, "error", {"Retry-After": "60"}, BytesIO())
        with TemporaryDirectory() as directory, patch("listening_garden.catalog.sleep") as wait:
            with patch("listening_garden.catalog.urlopen", side_effect=unavailable) as request:
                with self.assertRaisesRegex(CatalogError, "503"):
                    CatalogClient(Path(directory)).get("musicbrainz", "recording", query="unavailable")
                request.assert_called_once()
            wait.assert_not_called()
