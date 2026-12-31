"""Asigna pistas a un lote a partir de candidatas evaluadas por playlist."""

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, replace
from fractions import Fraction

from .candidates import Candidate, playlist_tracks, preference, prepare_pools, read_candidates
from .catalog import mbid
from .runs import matches_run, run_manifest
from .validation import validate_batch


MIN_EXCLUSIVE_FIT = Fraction(97, 100)
RECIPE_LIMITS = {
    "max_tracks_per_artist_per_list": "per_artist",
    "max_tracks_per_album_per_list": "per_album",
    "max_tracks_per_artist_in_batch": "artist_in_batch",
    "max_lists_per_recording": "max_lists",
}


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
            and all(self.artists[artist] < self.limits.artist_in_batch
                    and self.local_artists[name, artist] < self.limits.per_artist
                    for artist in item.artists)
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
        for artist in item.artists:
            self.artists[artist] += delta
            self.local_artists[name, artist] += delta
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
                            if (previous.identity != item.identity and not same_album
                                    and set(previous.artists).isdisjoint(item.artists)):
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


def resolve_limits(recipe: dict, limits: Limits, explicit_max_lists: int | None) -> tuple[Limits, int | None]:
    if not isinstance(recipe, dict):
        raise ValueError("La receta debe ser un objeto.")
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
    return replace(limits, **overrides), explicit_max_lists


def batch_inputs(db, recipe, snapshots, limits):
    if limits.new and not snapshots:
        raise ValueError("Se necesita --capture para pedir descubrimientos.")
    return read_candidates(db, recipe, snapshots, include_known=limits.known > 0, include_new=limits.new > 0)


def batch_run(evidence, recipe, snapshots, limits, explicit_max_lists):
    return run_manifest("batch", evidence.get("input_manifest_sha256"), evidence.get("as_of"),
                        recipe, snapshots, {**asdict(limits), "explicit_max_lists": explicit_max_lists})


def revalidate(db, recipe: dict, snapshots: list[dict], report: dict) -> dict:
    """Permite reordenar las pistas, verifica entradas y topes sin resolver otra vez."""
    if not isinstance(report, dict) or not isinstance(report.get("run"), dict):
        raise ValueError("Falta la huella de ejecución del lote. Regenera el informe.")
    try:
        params = report["run"]["parameters"]
        explicit = params["explicit_max_lists"]
        limits, explicit = resolve_limits(recipe, Limits(known=params["known"], new=params["new"]), explicit)
        pools, evidence = batch_inputs(db, recipe, snapshots, limits)
        maximum = report["limits"]["max_lists"]
        if (type(maximum) is not int or maximum < 1 or (explicit and maximum != explicit)
                or (not explicit and maximum not in (1, 2))):
            raise ValueError("Política de repeticiones incompatible con el informe.")
        limits = replace(limits, max_lists=maximum)
        if report["limits"] != asdict(limits) or not matches_run(
                report, batch_run(evidence, recipe, snapshots, limits, explicit)):
            raise ValueError("Cambiaron las entradas o las reglas. Regenera el lote.")
        return validate_batch(report["playlists"], pools, limits)
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError("El informe del lote está incompleto o mal formado.") from error


def build_batch(db, recipe: dict, snapshots: list[dict], limits: Limits, *,
                explicit_max_lists: int | None = None) -> dict:
    limits, explicit_max_lists = resolve_limits(recipe, limits, explicit_max_lists)
    pools, evidence = batch_inputs(db, recipe, snapshots, limits)
    baselines, baseline_statuses = independent_baselines(pools, limits)
    scores = {name: sum(item.fit for item in baseline) for name, baseline in baselines.items()}
    assignment, policy = assign_batch(pools, limits, scores, explicit_max_lists)
    if len(pools) == 1:
        name, = pools
        reference = baselines[name]
        current = assignment.lists[name].values()
        if (len(reference), scores[name]) > (len(current), sum(t.fit for t in current)):
            assignment = Assignment(pools, assignment.limits)
            for item in reference:
                assignment.change(name, item, 1)
            policy.update(method="cp_sat", solver={"status": baseline_statuses[name]})
    playlists = {}
    for name, pool in pools.items():
        baseline = baselines[name]
        selected = sorted(assignment.lists[name].values(), key=preference)
        known = [{**item.track, "fit": item.fit} for item in selected if item.novelty == "known"]
        new = [{**item.track, "fit": item.fit} for item in selected if item.novelty == "discovery"]
        playlist = playlist_tracks(known, new, [])
        fit = sum(item.fit for item in selected)
        baseline_fit = scores[name]
        deficit = None
        if len(selected) < limits.known + limits.new:
            if len(new) < limits.new and evidence.get("capture_health", {}).get("status") in ("partial", "no_evidence"):
                deficit = "capture_incomplete"
            elif len(baseline) < limits.known + limits.new and baseline_statuses[name] in ("optimal", "no_candidates"):
                deficit = "insufficient_local_capacity"
            else:
                deficit = "batch_constraints_or_search"
        playlists[name] = {
            "deficit": deficit,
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
    validation = validate_batch(playlists, pools, assignment.limits)
    run = batch_run(evidence, recipe, snapshots, assignment.limits, explicit_max_lists)
    return {
        "run": run, "validation": validation,
        "issue_counts": Counter(issue["reason"] for rows in evidence.get("issues", {}).values()
                                for issue in rows),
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
