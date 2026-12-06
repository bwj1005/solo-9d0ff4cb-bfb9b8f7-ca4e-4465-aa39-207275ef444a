"""Offline transfer simulation core.

A set of at most 8 *registered*, acyclic dedicated lines (flows) on one
topology is replayed against a piecewise-constant available-bandwidth
schedule of the directed links they traverse.

Rules implemented
-----------------
- Every hop of a line keeps the same rate (the rate is the flow rate).
- Active flows share link bandwidth by **max-min fairness** (progressive
  filling / water filling), recomputed whenever the set of active flows or
  any link capacity changes.
- At every start, completion or bandwidth-change instant, the data already
  transmitted is first settled at the *old* rates, then all changes at the
  same instant are applied together and bandwidth is reallocated once.
- A flow whose fair rate becomes zero (every route blocked) is paused and
  keeps its progress; it resumes automatically once capacity returns.
- The simulation records a checkpoint per event so any past instant can be
  queried ("time travel"): rate, remaining bytes and, once finished, the
  completion time.

Units are conventional but must be consistent: times in minutes, volumes in
GB and bandwidth in GB/minute.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

# Relative tolerance used when comparing simulation times.  Rates only enter
# through division, so errors stay close to floating-point round-off.
TOL = 1e-9


class SimError(ValueError):
    """Raised for invalid simulation input (bad flow, schedule or query)."""


def _is_close(a: float, b: float) -> bool:
    return abs(a - b) <= TOL * max(1.0, abs(a), abs(b))


# ---------------------------------------------------------------------------
# Input objects
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class FlowSpec:
    """One registered dedicated line included in the trial run."""

    registration_id: str
    path: tuple[str, ...]
    start_time: float
    volume: float

    def links(self) -> list[tuple[str, str]]:
        return list(zip(self.path, self.path[1:]))


def validate_flow_path(graph, path: list[str]) -> None:
    """Reject unknown nodes/links, self loops and cycles on a flow path."""
    if len(path) < 2:
        raise SimError("a line must contain at least two nodes")
    seen: set[str] = set()
    for u, v in zip(path, path[1:]):
        if u == v:
            raise SimError(f"self-loop on node {u!r} is not allowed")
        if not graph.has_edge(u, v):
            raise SimError(f"no link {u!r} -> {v!r} in topology")
        if v in seen or v == path[0]:
            raise SimError(
                f"line {list(path)!r} is cyclic: node {v!r} repeats; "
                "only acyclic registered lines can be simulated"
            )
        seen.add(u)


# ---------------------------------------------------------------------------
# Max-min fair allocation (progressive filling)
# ---------------------------------------------------------------------------
def max_min_fair_rates(
    active: list[FlowSpec],
    remaining: dict[str, float],
    capacity: dict[tuple[str, str], float],
) -> dict[str, float]:
    """Max-min fair rates for the currently active, unfinished flows.

    Standard progressive filling.  Every open flow receives a common rate
    level that rises in increments.  The next increment is bounded by:

    - each open flow's own residual demand (it then freezes at that rate),
    - each link's residual capacity divided by the number of open flows on
      it (every flow crossing a saturating link freezes at that level).

    Frozen flows keep their rate and leave the open set; at least one flow
    freezes per round, so the loop always terminates.
    """
    rates = {f.registration_id: 0.0 for f in active}
    if not active:
        return rates

    links_of: dict[str, set[tuple[str, str]]] = {
        f.registration_id: set(f.links()) for f in active
    }
    open_flows = set(rates)
    level = 0.0

    while open_flows:
        # Capacity already claimed on each link by flows frozen earlier.
        claimed: dict[tuple[str, str], float] = {}
        for fid in set(rates) - open_flows:
            for link in links_of[fid]:
                claimed[link] = claimed.get(link, 0.0) + rates[fid]

        # Open-flow demand on each still-relevant link.
        link_users: dict[tuple[str, str], set[str]] = {}
        for fid in open_flows:
            for link in links_of[fid]:
                link_users.setdefault(link, set()).add(fid)

        # Increment to the next binding event, measured from the current
        # level.  Two kinds of bounds exist:
        #   * a flow's own residual demand: remaining(f) - level;
        #   * a link: every open user already draws ``level`` on it, so the
        #     headroom per user is (residual capacity / users) - level.
        increments = [remaining[fid] - level for fid in open_flows]
        for link, users in link_users.items():
            headroom = capacity[link] - claimed.get(link, 0.0)
            increments.append(headroom / len(users) - level)
        delta = min(increments)
        if delta < -TOL:
            # Defensive: schedules are validated non-negative, so this should
            # never trigger; refuse to emit negative rates rather than corrupt
            # the progress bookkeeping.
            raise SimError("internal error: negative link capacity during allocation")
        delta = max(delta, 0.0)
        new_level = level + delta

        # Flows bound at the new level: residual demand met, or crossing a
        # link whose headroom is exhausted at the new common level.
        frozen: set[str] = {
            fid
            for fid in open_flows
            if _is_close(remaining[fid], new_level)
        }
        for link, users in link_users.items():
            headroom = capacity[link] - claimed.get(link, 0.0)
            if _is_close(headroom, new_level * len(users)):
                frozen.update(users)

        if not frozen:  # pragma: no cover - defensive, min() guarantees one
            raise SimError("internal error: water filling made no progress")

        for fid in frozen:
            rates[fid] = min(new_level, remaining[fid])
        open_flows -= frozen
        level = new_level

    return rates


# ---------------------------------------------------------------------------
# Simulation
# ---------------------------------------------------------------------------
@dataclass
class _FlowRuntime:
    spec: FlowSpec
    transmitted: float = 0.0
    rate: float = 0.0
    finished_at: Optional[float] = None

    @property
    def remaining(self) -> float:
        return max(0.0, self.spec.volume - self.transmitted)

    @property
    def status(self) -> str:
        if self.finished_at is not None:
            return "completed"
        return "active" if self.rate > TOL else "paused"


@dataclass
class Simulation:
    topology_id: str
    topology_version: int
    flows: list[FlowSpec]
    # Piecewise-constant available bandwidth: for each traversed link a list
    # of (change_time, new_capacity), sorted by time and starting at zero.
    schedules: dict[tuple[str, str], list[tuple[float, float]]]
    window_end: Optional[float]
    checkpoints: list[dict] = field(default_factory=list)
    final_time: float = 0.0

    def flow(self, registration_id: str) -> FlowSpec:
        for f in self.flows:
            if f.registration_id == registration_id:
                return f
        raise KeyError(registration_id)


def _capacity_at(
    schedules: dict[tuple[str, str], list[tuple[float, float]]],
    links: set[tuple[str, str]],
    time: float,
) -> dict[tuple[str, str], float]:
    capacity: dict[tuple[str, str], float] = {}
    for link in links:
        value = schedules[link][0][1]
        for change_time, new_value in schedules[link]:
            if change_time <= time or _is_close(change_time, time):
                value = new_value
            else:
                break
        capacity[link] = value
    return capacity


def _checkpoint(
    time: float,
    runtimes: dict[str, _FlowRuntime],
    capacity: dict[tuple[str, str], float],
    events: list[str],
) -> dict:
    return {
        "time": time,
        "events": list(events),
        "link_capacity": [
            {"source": u, "target": v, "available_bandwidth": cap}
            for (u, v), cap in sorted(capacity.items())
        ],
        "flows": [
            {
                "registration_id": rt.spec.registration_id,
                "rate": rt.rate,
                "transmitted": rt.transmitted,
                "remaining": rt.remaining,
                "status": rt.status,
                "completed_at": rt.finished_at,
            }
            for rt in runtimes.values()
        ],
    }


def run_simulation(
    topology_id: str,
    topology_version: int,
    flows: list[FlowSpec],
    schedules: dict[tuple[str, str], list[tuple[float, float]]],
    window_end: Optional[float] = None,
) -> Simulation:
    """Replay the whole scenario and retain one checkpoint per event."""
    if not 1 <= len(flows) <= 8:
        raise SimError("a trial run covers between 1 and 8 registered lines")
    if len({f.registration_id for f in flows}) != len(flows):
        raise SimError("each registration may be included only once")
    for f in flows:
        if f.start_time < 0.0:
            raise SimError("start time must be non-negative")
        if f.volume <= 0.0:
            raise SimError("data volume must be positive")

    all_links: set[tuple[str, str]] = set()
    static_changes: set[float] = set()
    for f in flows:
        all_links.update(f.links())
    for link in all_links:
        schedule = schedules.get(link)
        if not schedule:
            u, v = link
            raise SimError(
                f"no bandwidth schedule supplied for link {u!r} -> {v!r}"
            )
        times = [t for t, _ in schedule]
        if any(t < 0.0 for t in times) or times != sorted(times) or len(times) != len(
            set(times)
        ):
            raise SimError(
                f"bandwidth schedule for link {link[0]!r} -> {link[1]!r} must "
                "list strictly increasing non-negative change times"
            )
        if not _is_close(times[0], 0.0):
            raise SimError(
                f"bandwidth schedule for link {link[0]!r} -> {link[1]!r} must "
                "start at time 0 with the initial available bandwidth"
            )
        if any(cap < 0.0 for _, cap in schedule):
            raise SimError("available bandwidth must be non-negative")
        static_changes.update(times[1:])

    runtimes = {f.registration_id: _FlowRuntime(spec=f) for f in flows}
    # Start times at t=0 are handled by the initial allocation below; only
    # strictly later instants become discrete events.
    start_times = {f.start_time for f in flows if f.start_time > TOL}
    static_events = sorted(static_changes | start_times)

    checkpoints: list[dict] = []
    now = 0.0
    capacity = _capacity_at(schedules, all_links, 0.0)
    events: list[str] = ["simulation starts"]
    _allocate(now, runtimes, capacity, events, announce=False)
    checkpoints.append(_checkpoint(now, runtimes, capacity, events))

    # Event-driven loop.  At every iteration we settle progress up to the
    # next event (a flow completion, a start or a capacity change), then
    # apply every change occurring at that instant and reallocate once.
    # Each iteration freezes at least one flow or consumes one static event,
    # so the bound below is a conservative loop guard.
    max_steps = len(flows) * 2 + len(static_events) + 1
    for _ in range(max_steps):
        active_unfinished = [
            rt
            for rt in runtimes.values()
            if rt.finished_at is None and rt.spec.start_time <= now + TOL
        ]
        next_completion: Optional[float] = None
        for rt in active_unfinished:
            if rt.rate > TOL:
                finish_at = now + rt.remaining / rt.rate
                if next_completion is None or finish_at < next_completion:
                    next_completion = finish_at

        future_static = [t for t in static_events if t > now + TOL]
        if next_completion is None and not future_static:
            break
        if next_completion is None and all(rt.rate <= TOL for rt in active_unfinished):
            # Everything still open is paused and no completion is pending;
            # jump to the next static event, which may restore capacity.
            next_time = future_static[0]
        else:
            candidates = list(future_static)
            if next_completion is not None:
                candidates.append(next_completion)
            next_time = min(candidates)

        if next_time <= now + TOL:
            # Defensive guard against zero-advance loops.
            raise SimError("internal error: simulation did not advance")
        elapsed = next_time - now

        # 1) settle at the *old* rates over the interval.
        for rt in active_unfinished:
            rt.transmitted += rt.rate * elapsed

        now = next_time
        events = []

        # 2a) flows finishing at this instant.
        for rt in runtimes.values():
            if (
                rt.finished_at is None
                and rt.spec.start_time <= now + TOL
                and rt.remaining <= TOL * max(1.0, rt.spec.volume)
            ):
                rt.transmitted = rt.spec.volume
                rt.finished_at = now
                rt.rate = 0.0
                events.append(
                    f"line {rt.spec.registration_id!r} finished at t={_fmt(now)}"
                )

        # 2b) flows starting at this instant.
        for rt in runtimes.values():
            if rt.finished_at is None and _is_close(rt.spec.start_time, now):
                events.append(
                    f"line {rt.spec.registration_id!r} started at t={_fmt(now)}"
                )

        # 2c) every capacity change at this instant, applied together.
        capacity = _capacity_at(schedules, all_links, now)
        changed_links = [
            link
            for link in all_links
            if any(_is_close(t, now) for t, _ in schedules[link])
            and not _is_close(now, 0.0)
        ]
        for u, v in sorted(changed_links):
            events.append(
                f"link {u!r} -> {v!r} bandwidth set to "
                f"{_fmt(capacity[(u, v)])} at t={_fmt(now)}"
            )

        # 3) reallocate once over all changes at this instant.
        _allocate(now, runtimes, capacity, events)
        checkpoints.append(_checkpoint(now, runtimes, capacity, events))
    else:  # pragma: no cover - defensive guard against logic regressions
        raise SimError("internal error: simulation did not converge")

    final_time = now
    if window_end is not None and window_end > final_time:
        final_time = window_end

    return Simulation(
        topology_id=topology_id,
        topology_version=topology_version,
        flows=list(flows),
        schedules=schedules,
        window_end=window_end,
        checkpoints=checkpoints,
        final_time=final_time,
    )


def _allocate(
    now: float,
    runtimes: dict[str, _FlowRuntime],
    capacity: dict[tuple[str, str], float],
    events: list[str],
    announce: bool = True,
) -> dict[str, float]:
    """Recompute max-min fair rates for active, unfinished flows.

    ``announce`` suppresses pause/resume log lines for the initial t=0
    allocation, where nothing was running before.
    """
    active = [
        rt.spec
        for rt in runtimes.values()
        if rt.finished_at is None and rt.spec.start_time <= now + TOL
    ]
    remaining = {f.registration_id: runtimes[f.registration_id].remaining for f in active}
    rate_map = max_min_fair_rates(active, remaining, capacity)
    for rt in runtimes.values():
        if rt.finished_at is not None:
            continue
        if rt.spec.registration_id not in rate_map:
            rt.rate = 0.0  # not started yet
            continue
        old_rate = rt.rate
        new_rate = rate_map[rt.spec.registration_id]
        was_paused = old_rate <= TOL
        rt.rate = new_rate
        if not announce:
            continue
        if new_rate <= TOL:
            if not was_paused:
                events.append(
                    f"line {rt.spec.registration_id!r} paused (zero fair rate) "
                    f"at t={_fmt(now)}"
                )
        elif was_paused:
            events.append(
                f"line {rt.spec.registration_id!r} resumed at rate "
                f"{_fmt(new_rate)} at t={_fmt(now)}"
            )
    return rate_map


def _fmt(value: float) -> str:
    """Compact numeric rendering for event messages."""
    if _is_close(value, round(value)):
        return str(int(round(value)))
    return f"{value:.6g}"


# ---------------------------------------------------------------------------
# Time-travel queries
# ---------------------------------------------------------------------------
def _enrich_flow_entry(sim: "Simulation", entry: dict, at_time: float, rate: float) -> dict:
    """Add the immutable flow fields and derive the status at query time."""
    spec = sim.flow(entry["registration_id"])
    if entry["status"] == "completed":
        status, effective_rate = "completed", 0.0
    elif spec.start_time > at_time + TOL:
        status, effective_rate = "waiting", 0.0
    else:
        effective_rate = rate
        status = "active" if rate > TOL else "paused"
    return {
        "registration_id": entry["registration_id"],
        "path": list(spec.path),
        "status": status,
        "rate": effective_rate,
        "transmitted": entry["transmitted"],
        "remaining": entry["remaining"],
        "start_time": spec.start_time,
        "volume": spec.volume,
        "completed_at": entry["completed_at"],
    }


def snapshot_at(sim: "Simulation", time: float) -> dict:
    """State of every line at ``time``, interpolating between checkpoints.

    Rates are constant between two consecutive events, so the transmitted
    volume grows linearly there.  Queries at or beyond the last event use the
    final checkpoint (completed lines stay completed).
    """
    if time < 0.0:
        raise SimError("query time must be non-negative")
    checkpoints = sim.checkpoints
    # Find the last checkpoint whose time is not after the query.
    idx = 0
    for k, cp in enumerate(checkpoints):
        if cp["time"] <= time + TOL:
            idx = k
        else:
            break
    cp = checkpoints[idx]
    if idx + 1 < len(checkpoints):
        next_cp = checkpoints[idx + 1]
        elapsed = max(0.0, min(time, next_cp["time"]) - cp["time"])
    else:
        elapsed = max(0.0, time - cp["time"])

    flows: list[dict] = []
    for entry in cp["flows"]:
        if entry["status"] == "completed":
            flows.append(_enrich_flow_entry(sim, entry, time, 0.0))
            continue
        rate = entry["rate"]
        spec = sim.flow(entry["registration_id"])
        transmitted = min(entry["transmitted"] + rate * elapsed, spec.volume)
        interpolated = dict(entry)
        interpolated["transmitted"] = transmitted
        interpolated["remaining"] = max(0.0, spec.volume - transmitted)
        flows.append(_enrich_flow_entry(sim, interpolated, time, rate))

    return {
        "time": time,
        "checkpoint_time": cp["time"],
        "window_end": sim.window_end,
        "link_capacity": cp["link_capacity"],
        "flows": flows,
    }


def checkpoint_view(sim: "Simulation", cp: dict) -> dict:
    """Serializable view of a stored checkpoint with full flow fields."""
    flows = [
        _enrich_flow_entry(sim, entry, cp["time"], entry["rate"])
        for entry in cp["flows"]
    ]
    return {
        "time": cp["time"],
        "events": list(cp["events"]),
        "link_capacity": cp["link_capacity"],
        "flows": flows,
    }
