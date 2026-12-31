"""Asignación opcional de playlists con CP-SAT."""

from collections import defaultdict
from time import monotonic

from .batch import Assignment, assignment_value
from .candidates import preference


TIME_LIMIT_SECONDS = 3
FIT_SCALE = 10_000


def solve(initial: Assignment, baselines: dict[str, int]) -> tuple[Assignment, dict]:
    from ortools.sat.python import cp_model

    model = cp_model.CpModel()
    limits = initial.limits
    entries = [(name, item) for name in initial.lists
               for item in sorted(initial.choices[name], key=preference)]
    if not entries:
        return initial, {"status": "no_candidates", "stages": {}}

    selected = [model.new_bool_var(f"x{index}") for index in range(len(entries))]
    quotas, artists, local_artists, albums, songs = (defaultdict(list) for _ in range(5))
    scores = defaultdict(list)
    for (name, item), chosen in zip(entries, selected):
        quotas[name, item.novelty].append(chosen)
        for artist in item.artists:
            artists[artist].append(chosen)
            local_artists[name, artist].append(chosen)
        if item.album:
            albums[name, item.album].append(chosen)
        songs[item.identity].append(chosen)
        scores[name].append(item.fit * chosen)

    for (_, novelty), group in quotas.items():
        model.add(sum(group) <= initial.quotas[novelty])
    for groups, cap in ((artists, limits.artist_in_batch), (local_artists, limits.per_artist),
                        (albums, limits.per_album), (songs, 1)):
        for group in groups.values():
            model.add(sum(group) <= cap)

    # Solo se invoca para exclusividad. Se maximiza primero la cobertura y luego el encaje.
    worst = model.new_int_var(0, FIT_SCALE, "worst")
    for name, baseline in baselines.items():
        if baseline:
            model.add(baseline * worst <= FIT_SCALE * sum(scores[name]))
    stages = {"slots": sum(selected)}
    if baselines:
        stages["worst_fit"] = worst
    stages["total_fit"] = sum(sum(score) for score in scores.values())
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    deadline = monotonic() + TIME_LIMIT_SECONDS
    best = initial
    statuses = {}

    for name, objective in stages.items():
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        model.clear_hints()
        for (playlist, item), chosen in zip(entries, selected):
            model.add_hint(chosen, int(item.identity in best.lists[playlist]))
        model.maximize(objective)
        solver.parameters.max_time_in_seconds = remaining
        status = solver.solve(model)
        statuses[name] = solver.status_name(status).lower()
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            break
        candidate = Assignment(initial.choices, limits)
        for (playlist, item), chosen in zip(entries, selected):
            if solver.value(chosen):
                candidate.change(playlist, item, 1)
        if objective_value(candidate, baselines) >= objective_value(best, baselines):
            best = candidate
        if status != cp_model.OPTIMAL:
            break
        model.add(objective == solver.value(objective))

    if best is initial:
        return initial, {"status": "heuristic_retained", "stages": statuses}
    status = "optimal" if len(statuses) == len(stages) and set(statuses.values()) == {"optimal"} else "feasible"
    return best, {"status": status, "stages": statuses}


def objective_value(assignment: Assignment, baselines: dict[str, int]) -> tuple[int, int, int]:
    slots, ratio, total = assignment_value(assignment, baselines)
    return slots, min(FIT_SCALE, int(ratio * FIT_SCALE)), total
