"""Asigna pistas a un lote a partir de candidatas evaluadas por playlist."""

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import date
from fractions import Fraction
import json

from . import discovery, pilot
from .catalog import mbid
from .importing import manifest_fingerprint
from .recordings import RecordingIndex, song_identity
from .snapshots import validate_snapshot


MIN_EXCLUSIVE_FIT = Fraction(97, 100)
RECIPE_LIMITS = {
    "max_tracks_per_artist_per_list": "per_artist",
    "max_tracks_per_album_per_list": "per_album",
    "max_tracks_per_artist_in_batch": "artist_in_batch",
    "max_lists_per_recording": "max_lists",
}


@dataclass(frozen=True)
class Candidate:
    identity: tuple
    novelty: str
    fit: int
    track: dict
    album_key: tuple[str, ...] | None = None

    @property
    def artist(self) -> str:
        return song_identity(self.track)[1]

    @property
    def album_title_and_artist(self) -> tuple[str, str] | None:
        title = discovery.key(self.track.get("album") or "")
        artist = discovery.key(self.track.get("album_artist") or "") or discovery.key(self.track["artist"])
        return (title, artist) if title and artist else None

    @property
    def album(self) -> tuple[str, ...] | None:
        if self.album_key is not None:
            return self.album_key
        if identity := mbid(self.track.get("release_mbid")):
            return "release", identity
        if title_and_artist := self.album_title_and_artist:
            return "title", *title_and_artist
        return None


@dataclass(frozen=True)
class Limits:
    known: int = 24
    new: int = 6
    per_artist: int = 2
    per_album: int = 2
    artist_in_batch: int = 6
    max_lists: int = 2
    min_repeat_fit: int = 4
    repeat_penalty: float = 0.5


def read_candidates(db, recipe: dict, snapshots: list[dict]) -> tuple[dict, dict]:
    stamp = manifest_fingerprint(db)
    if not isinstance(recipe, dict) or not isinstance(recipe.get("playlists"), list) or not recipe["playlists"]:
        raise ValueError("La receta necesita una lista playlists.")
    for snapshot in snapshots:
        validate_snapshot(snapshot)
    if not snapshots or any(snapshot["input_manifest_sha256"] != stamp for snapshot in snapshots):
        raise ValueError("Las capturas deben corresponder al historial activo.")
    dates = {snapshot["as_of"] for snapshot in snapshots}
    if len(dates) != 1:
        raise ValueError("Las capturas necesitan la misma fecha de corte.")
    as_of = dates.pop()
    known = {}
    known_tracks = pilot.known_tracks(db, date.fromisoformat(as_of))
    for track in known_tracks:
        known.setdefault((discovery.key(track["title"]), discovery.key(track["artist"])), track)

    captured = [track for snapshot in snapshots for query in snapshot["queries"]
                for track in query.get("candidates", ())]
    index = RecordingIndex([*known_tracks, *captured])
    external = {}
    for group, tracks in index.groups.items():
        if group in index.blocked:
            continue
        # Mejor ficha del grupo, con un desempate estable entre capturas.
        track = min(tracks, key=lambda row: (
            not mbid(row.get("release_mbid")), not row.get("album"), not row.get("album_artist"), row["mbid"],
            json.dumps(row, sort_keys=True),
        ))
        track = index.with_aliases(track, group)
        for source, identity in index.ids[group]:
            if source == "musicbrainz":
                external[identity] = track

    pools = {}
    unavailable = {}
    for playlist in recipe["playlists"]:
        if not isinstance(playlist, dict) or not isinstance(playlist.get("name"), str) or not playlist["name"].strip():
            raise ValueError("Cada playlist necesita un name.")
        name = playlist["name"].strip()
        if name in pools:
            raise ValueError("Cada playlist necesita un nombre distinto.")
        pools[name] = []
        unavailable[name] = Counter()
        for novelty, field in (("known", "known"), ("discovery", "discoveries")):
            rows = playlist.get(field)
            if not isinstance(rows, list):
                raise ValueError("Cada playlist necesita las listas known y discoveries.")
            for row in rows:
                if (not isinstance(row, dict) or type(row.get("fit")) is not int
                        or not 1 <= row["fit"] <= 5
                        or not isinstance(row.get("reason"), str) or not row["reason"].strip()):
                    raise ValueError("Cada candidata necesita fit de 1 a 5 y un reason.")
                if novelty == "known":
                    if not all(isinstance(row.get(field), str) and row[field].strip() for field in ("title", "artist")):
                        raise ValueError("Una conocida necesita title y artist.")
                    track = known.get((discovery.key(row["title"]), discovery.key(row["artist"])))
                else:
                    identity = mbid(row.get("mbid"))
                    if identity is None:
                        raise ValueError("Un descubrimiento necesita un MBID válido.")
                    track = external.get(identity)
                if track is None:
                    unavailable[name][novelty] += 1
                    continue
                pools[name].append(Candidate(
                    index.group(track), novelty, row["fit"],
                    {**track, "reason": row["reason"].strip()},
                ))
    return prepare_pools(pools), {"as_of": as_of, "input_manifest_sha256": stamp, "unavailable": unavailable}


def prepare_pools(pools: dict[str, list[Candidate]]) -> dict[str, list[Candidate]]:
    releases = defaultdict(set)
    for pool in pools.values():
        for item in pool:
            album = item.album
            if album and album[0] == "release" and (title_and_artist := item.album_title_and_artist):
                releases[title_and_artist].add(album)
    # Conservar la deduplicación conservadora por título sin publicar esos pares como aliases confirmados.
    parents = {item.identity: item.identity for pool in pools.values() for item in pool}
    songs = {}

    def root(identity: tuple) -> tuple:
        while identity != parents[identity]:
            parents[identity] = parents[parents[identity]]
            identity = parents[identity]
        return identity

    for pool in pools.values():
        for item in pool:
            previous = songs.setdefault(song_identity(item.track), item.identity)
            first, second = sorted((root(item.identity), root(previous)))
            parents[second] = first
    result = {}
    for name, pool in pools.items():
        chosen = {}
        for item in sorted(pool, key=preference):
            album = item.album
            if album and album[0] == "title" and len(releases[album[1:]]) == 1:
                album = next(iter(releases[album[1:]]))
            identity = root(item.identity)
            chosen.setdefault(identity, replace(item, identity=identity, album_key=album))
        result[name] = list(chosen.values())
    return result


def preference(item: Candidate) -> tuple:
    return (-item.fit, -(item.track.get("recent_score") or 0), item.identity,
            discovery.key(item.track["title"]), item.track.get("mbid") or item.track.get("recording_id", ""))


class Assignment:
    def __init__(self, choices: dict, limits: Limits):
        self.choices = choices
        self.limits = limits
        self.quotas = {"known": limits.known, "discovery": limits.new}
        self.lists = {name: {} for name in sorted(choices)}
        self.usages = defaultdict(dict)
        self.artists = Counter()
        self.local_artists = Counter()
        self.albums = Counter()
        self.filled = Counter()

    def can_add(self, name: str, item: Candidate) -> bool:
        usage = self.usages.get(item.identity, {})
        return (
            name not in usage
            and len(usage) < self.limits.max_lists
            and (not usage or min(item.fit, *(row.fit for row in usage.values())) >= self.limits.min_repeat_fit)
            and self.filled[name, item.novelty] < self.quotas[item.novelty]
            and self.artists[item.artist] < self.limits.artist_in_batch
            and self.local_artists[name, item.artist] < self.limits.per_artist
            and (not item.album or self.albums[name, item.album] < self.limits.per_album)
        )

    def change(self, name: str, item: Candidate, delta: int) -> None:
        if delta == 1:
            self.lists[name][item.identity] = item
            self.usages[item.identity][name] = item
        else:
            del self.lists[name][item.identity]
            del self.usages[item.identity][name]
        self.filled[name, item.novelty] += delta
        self.artists[item.artist] += delta
        self.local_artists[name, item.artist] += delta
        if item.album:
            self.albums[name, item.album] += delta

    def options(self, name: str, novelty: str) -> list[Candidate]:
        def rank(item: Candidate) -> tuple:
            repeats = len(self.usages.get(item.identity, {}))
            return (-item.fit + self.limits.repeat_penalty * repeats, repeats, *preference(item))

        return sorted((item for item in self.choices[name] if item.novelty == novelty and self.can_add(name, item)),
                      key=rank)

    def fill(self) -> None:
        while True:
            groups = []
            for name in self.lists:
                for novelty, target in self.quotas.items():
                    remaining = target - self.filled[name, novelty]
                    if remaining and (options := self.options(name, novelty)):
                        groups.append((len(options) / remaining, -remaining, name, novelty, options[0]))
            if not groups:
                break
            _, _, name, _, item = min(groups)
            self.change(name, item, 1)

    def repair_one(self) -> bool:
        for name in self.lists:
            for novelty, target in self.quotas.items():
                if self.filled[name, novelty] == target:
                    continue
                for item in self.choices[name]:
                    if item.novelty != novelty or item.identity in self.lists[name]:
                        continue
                    for other in self.lists:
                        for previous in sorted(self.lists[other].values(), key=preference, reverse=True):
                            same_album = other == name and item.album and item.album == previous.album
                            if previous.identity != item.identity and previous.artist != item.artist and not same_album:
                                continue
                            self.change(other, previous, -1)
                            if self.can_add(name, item):
                                self.change(name, item, 1)
                                options = self.options(other, previous.novelty)
                                if options:
                                    self.change(other, options[0], 1)
                                    return True
                                self.change(name, item, -1)
                            self.change(other, previous, 1)
        return False


def allocate(pools: dict[str, list[Candidate]], limits: Limits) -> Assignment:
    assignment = Assignment(pools, limits)
    assignment.fill()
    while assignment.repair_one():
        assignment.fill()
    return assignment


def score_ratio(assignment: Assignment, baselines: dict[str, int]) -> Fraction:
    return min((Fraction(sum(item.fit for item in assignment.lists[name].values()), score)
                for name, score in baselines.items() if score), default=Fraction(1))


def assignment_value(assignment: Assignment, baselines: dict[str, int]) -> tuple:
    items = [item for tracks in assignment.lists.values() for item in tracks.values()]
    return len(items), score_ratio(assignment, baselines), sum(item.fit for item in items)


def needs_more_options(assignment: Assignment, baselines: dict[str, int]) -> bool:
    slots, worst_fit, _ = assignment_value(assignment, baselines)
    return slots < len(assignment.lists) * sum(assignment.quotas.values()) or worst_fit < MIN_EXCLUSIVE_FIT


def assign_batch(pools: dict, limits: Limits, baselines: dict[str, int],
                 explicit_max_lists: int | None) -> tuple[Assignment, dict]:
    size = len(pools)
    max_lists = explicit_max_lists if explicit_max_lists is not None else (1 if size < 10 else 2)
    resolved = replace(limits, max_lists=max_lists)
    assignment = allocate(pools, resolved)
    method = "heuristic"
    solver = None
    try_solver = size > 1 and resolved.max_lists == 1 and (
        explicit_max_lists is not None or size <= 3 or needs_more_options(assignment, baselines)
    )
    if try_solver:
        from .batch_solver import solve

        try:
            candidate, solver = solve(assignment, baselines)
        except ModuleNotFoundError as error:
            if error.name != "ortools":
                raise
            solver = {"status": "unavailable"}
        else:
            if candidate is not assignment:
                method = "cp_sat"
                assignment = candidate

    reason = ("explicit" if explicit_max_lists is not None else
              "single_playlist" if size == 1 else
              "large_batch" if size >= 10 else
              "small_batch" if size <= 3 else "medium_exclusivity")
    comparison = None
    if explicit_max_lists is None and 4 <= size <= 9 and needs_more_options(assignment, baselines):
        exclusive_value = assignment_value(assignment, baselines)
        alternative = allocate(pools, replace(limits, max_lists=2))
        limited_value = assignment_value(alternative, baselines)
        comparison = {
            "exclusive_slots": exclusive_value[0], "exclusive_fit_ratio": float(exclusive_value[1]),
            "limited_slots": limited_value[0], "limited_fit_ratio": float(limited_value[1]),
        }
        if limited_value[:2] > exclusive_value[:2]:
            assignment = alternative
            reason = "medium_repetition_improved"
            method = "heuristic"
    return assignment, {"source": "explicit" if explicit_max_lists is not None else "automatic",
                        "reason": reason, "method": method, "solver": solver, "comparison": comparison}


def build_batch(db, recipe: dict, snapshots: list[dict], limits: Limits, *,
                explicit_max_lists: int | None = None) -> dict:
    pools, evidence = read_candidates(db, recipe, snapshots)
    recipe_limits = recipe.get("limits", {})
    if not isinstance(recipe_limits, dict):
        raise ValueError("limits debe ser un objeto.")
    overrides = {}
    for name, value in recipe_limits.items():
        if name not in RECIPE_LIMITS:
            raise ValueError(f"limits.{name} no está admitido.")
        if type(value) is not int or value < 1:
            raise ValueError(f"limits.{name} debe ser un entero positivo.")
        overrides[RECIPE_LIMITS[name]] = value
    if explicit_max_lists is None:
        explicit_max_lists = overrides.get("max_lists")
    limits = replace(limits, **overrides)
    baselines, baseline_statuses = independent_baselines(pools, limits)
    scores = {name: sum(item.fit for item in baseline) for name, baseline in baselines.items()}
    assignment, policy = assign_batch(pools, limits, scores, explicit_max_lists)
    playlists = {}
    for name, pool in pools.items():
        baseline = baselines[name]
        selected = sorted(assignment.lists[name].values(), key=preference)
        known = [{**item.track, "fit": item.fit} for item in selected if item.novelty == "known"]
        new = [{**item.track, "fit": item.fit} for item in selected if item.novelty == "discovery"]
        playlist = pilot.playlist_tracks(known, new, [])
        fit = sum(item.fit for item in selected)
        baseline_fit = scores[name]
        playlists[name] = {
            **playlist, "known": len(known), "discoveries": len(new),
            "missing_known": limits.known - len(known), "missing_discoveries": limits.new - len(new),
            "eligible": Counter(item.novelty for item in pool),
            "independent_known": sum(item.novelty == "known" for item in baseline),
            "independent_discoveries": sum(item.novelty == "discovery" for item in baseline),
            "fit_sum": fit, "independent_fit_sum": baseline_fit,
            "independent_status": baseline_statuses[name],
            "fit_ratio": round(fit / baseline_fit, 4) if baseline_fit else None,
            "album_coverage": {
                "release_mbid": sum(bool(mbid(item.track.get("release_mbid"))) for item in selected),
                "title_only": sum(item.album is not None and not mbid(item.track.get("release_mbid"))
                                  for item in selected),
                "unknown": sum(item.album is None for item in selected),
                "unknown_discoveries": sum(item.album is None and item.novelty == "discovery" for item in selected),
            },
        }
    repeated = [{"title": item.track["title"], "artist": item.track["artist"],
                  "playlists": {name: occurrence.fit for name, occurrence in usage.items()}}
                for _, usage in sorted(assignment.usages.items()) if len(usage) > 1
                for item in [next(iter(usage.values()))]]
    return {
        "version": 1, **evidence, "limits": asdict(assignment.limits), "policy": policy, "playlists": playlists,
        "repeated": repeated, "worst_fit_ratio": min(
            (row["fit_ratio"] for row in playlists.values() if row["fit_ratio"] is not None), default=None,
        ),
    }


def independent_baselines(pools: dict, limits: Limits) -> tuple[dict, dict]:
    from .batch_solver import solve

    baselines = {}
    statuses = {}
    solver_available = True
    for name, pool in sorted(pools.items()):
        independent = allocate({name: pool}, replace(limits, max_lists=1))
        status = "heuristic"
        if solver_available:
            try:
                independent, evidence = solve(independent, {})
                status = evidence["status"]
            except ModuleNotFoundError as error:
                if error.name != "ortools":
                    raise
                solver_available = False
        baselines[name] = list(independent.lists[name].values())
        statuses[name] = status
    return baselines, statuses
