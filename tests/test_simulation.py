"""Unit tests for the offline transfer simulation engine."""
import pytest

from app.simulation import (
    FlowSpec,
    SimError,
    max_min_fair_rates,
    run_simulation,
    snapshot_at,
    validate_flow_path,
)
from app.sr import Graph


def make_graph(edges):
    g = Graph()
    for u, v in edges:
        g.add_edge(u, v, 1)
    return g


TOPO = make_graph(
    [("A", "B"), ("B", "C"), ("B", "D"), ("A", "E"), ("E", "C"), ("A", "C")]
)


def schedules(mapping):
    """mapping: (u, v) -> list of (time, capacity)."""
    return {key: [(0.0, cap)] if isinstance(cap, (int, float)) else list(cap)
            for key, cap in mapping.items()}


class TestMaxMinFairness:
    def test_equal_share_on_shared_bottleneck(self):
        flows = [
            FlowSpec("r1", ("A", "B", "C"), 0.0, 100.0),
            FlowSpec("r2", ("A", "B", "D"), 0.0, 100.0),
        ]
        cap = {("A", "B"): 10.0, ("B", "C"): 100.0, ("B", "D"): 100.0}
        rates = max_min_fair_rates(flows, {"r1": 100.0, "r2": 100.0}, cap)
        assert rates == {"r1": 5.0, "r2": 5.0}

    def test_demand_caps_rate_when_unconstrained(self):
        flows = [FlowSpec("r1", ("A", "B"), 0.0, 3.0)]
        rates = max_min_fair_rates(flows, {"r1": 3.0}, {("A", "B"): 10.0})
        assert rates == {"r1": 3.0}

    def test_tiered_bottlenecks(self):
        # r1, r2 share A-B (cap 4); r3 alone on A-C (cap 6).
        flows = [
            FlowSpec("r1", ("A", "B"), 0.0, 100.0),
            FlowSpec("r2", ("A", "B"), 0.0, 100.0),
            FlowSpec("r3", ("A", "C"), 0.0, 100.0),
        ]
        cap = {("A", "B"): 4.0, ("A", "C"): 6.0}
        rates = max_min_fair_rates(
            flows, {"r1": 100.0, "r2": 100.0, "r3": 100.0}, cap
        )
        assert rates == {"r1": 2.0, "r2": 2.0, "r3": 6.0}

    def test_small_demand_does_not_seize_fair_share(self):
        # Under max-min fairness the water level rises equally: r1's small
        # demand does not let it jump ahead of the common level.  Both flows
        # sit at 5 until r1 is satisfied, then r2 rises to the full capacity.
        flows = [
            FlowSpec("r1", ("A", "B"), 0.0, 5.0),
            FlowSpec("r2", ("A", "B"), 0.0, 100.0),
        ]
        cap = {("A", "B"): 10.0}
        rates = max_min_fair_rates(flows, {"r1": 5.0, "r2": 100.0}, cap)
        assert rates == {"r1": 5.0, "r2": 5.0}

    def test_flow_freed_on_completion_lets_other_rise_in_simulation(self):
        # The post-completion speed-up is observable in the event replay:
        # r1 (volume 25) finishes at t=5 while sharing the link 5/5, after
        # which r2 takes the full capacity 10 by itself.
        flows = [
            FlowSpec("r1", ("A", "B"), 0.0, 25.0),
            FlowSpec("r2", ("A", "B"), 0.0, 100.0),
        ]
        sim = run_simulation("t", 1, flows, schedules({("A", "B"): 10.0}))
        at5 = snapshot_at(sim, 5.0)
        by_id = {x["registration_id"]: x for x in at5["flows"]}
        assert by_id["r1"]["status"] == "completed"
        assert by_id["r2"]["rate"] == 10.0

    def test_zero_capacity_gives_zero_rates(self):
        flows = [FlowSpec("r1", ("A", "B"), 0.0, 10.0)]
        rates = max_min_fair_rates(flows, {"r1": 10.0}, {("A", "B"): 0.0})
        assert rates == {"r1": 0.0}

    def test_no_link_over_subscription_in_random_topologies(self):
        import random

        random.seed(7)
        nodes = ["n%d" % i for i in range(8)]
        for _ in range(300):
            order = nodes[:]
            random.shuffle(order)
            edges, flows = set(), []
            k = random.randint(1, 8)
            for i in range(k):
                length = random.randint(1, 4)
                start = random.randint(0, len(order) - length - 1)
                path = tuple(order[start:start + length + 1])
                for a, b in zip(path, path[1:]):
                    edges.add((a, b))
                flows.append(
                    FlowSpec(f"f{i}", path, 0.0, float(random.randint(1, 400)))
                )
            cap = {e: float(random.randint(0, 30)) for e in edges}
            remaining = {f.registration_id: f.volume for f in flows}
            rates = max_min_fair_rates(flows, remaining, cap)
            links_of = {f.registration_id: set(f.links()) for f in flows}
            load: dict[tuple[str, str], float] = {}
            for fid, rate in rates.items():
                for link in links_of[fid]:
                    load[link] = load.get(link, 0.0) + rate
            for link, used in load.items():
                assert used <= cap[link] + 1e-9

    def test_max_min_raises_require_hurting_not_faster_flow(self):
        # The defining property: any rate increase for a still-hungry flow x
        # must take capacity from a flow whose rate is no greater than x's.
        import random

        random.seed(11)
        nodes = ["n%d" % i for i in range(7)]
        for _ in range(300):
            order = nodes[:]
            random.shuffle(order)
            edges, flows = set(), []
            k = random.randint(1, 8)
            for i in range(k):
                length = random.randint(1, 3)
                start = random.randint(0, len(order) - length - 1)
                path = tuple(order[start:start + length + 1])
                for a, b in zip(path, path[1:]):
                    edges.add((a, b))
                flows.append(
                    FlowSpec(f"f{i}", path, 0.0, float(random.randint(1, 400)))
                )
            cap = {e: float(random.randint(1, 25)) for e in edges}
            remaining = {f.registration_id: f.volume for f in flows}
            rates = max_min_fair_rates(flows, remaining, cap)
            links_of = {f.registration_id: set(f.links()) for f in flows}
            load: dict[tuple[str, str], float] = {}
            for fid, rate in rates.items():
                for link in links_of[fid]:
                    load[link] = load.get(link, 0.0) + rate
            for flow in flows:
                fid = flow.registration_id
                if rates[fid] >= remaining[fid] - 1e-9:
                    continue
                protecting = [
                    link
                    for link in links_of[fid]
                    if abs(load[link] - cap[link]) <= 1e-9
                    and all(
                        rates[other] <= rates[fid] + 1e-9
                        for other in (
                            x for x in rates if link in links_of[x] and x != fid
                        )
                    )
                ]
                assert protecting, f"flow {fid} could be raised freely"


class TestFlowValidation:
    def test_acyclic_required(self):
        g = make_graph([("A", "B"), ("B", "A"), ("B", "C"), ("C", "B")])
        for bad in (["A", "B", "A"], ["A", "B", "C", "B"]):
            with pytest.raises(SimError):
                validate_flow_path(g, bad)

    def test_unknown_link_rejected(self):
        with pytest.raises(SimError):
            validate_flow_path(TOPO, ["A", "X"])

    def test_self_loop_rejected(self):
        with pytest.raises(SimError):
            validate_flow_path(TOPO, ["A", "A"])


class TestRunSimulation:
    def test_shared_bottleneck_then_speedup_after_completion(self):
        flows = [
            FlowSpec("r1", ("A", "B", "C"), 0.0, 50.0),
            FlowSpec("r2", ("A", "B", "D"), 0.0, 200.0),
        ]
        sim = run_simulation(
            "t", 1, flows,
            schedules({("A", "B"): 10.0, ("B", "C"): 100.0, ("B", "D"): 100.0}),
        )
        # Each gets 5; r1 finishes at t=10 and r2 then takes the full 10.
        first = sim.checkpoints[0]["flows"]
        assert {x["registration_id"]: x["rate"] for x in first} == {
            "r1": 5.0,
            "r2": 5.0,
        }
        at10 = snapshot_at(sim, 10.0)
        by_id = {x["registration_id"]: x for x in at10["flows"]}
        assert by_id["r1"]["status"] == "completed"
        assert by_id["r1"]["completed_at"] == 10.0
        assert by_id["r2"]["rate"] == 10.0
        assert by_id["r2"]["transmitted"] == pytest.approx(50.0)
        # r2: 50 sent by t=10, 150 left at rate 10 -> finishes at t=25.
        assert by_id["r2"]["remaining"] == pytest.approx(150.0)
        final = snapshot_at(sim, 25.0)["flows"]
        assert all(x["status"] == "completed" for x in final)
        assert {x["registration_id"]: x["completed_at"] for x in final} == {
            "r1": 10.0,
            "r2": pytest.approx(25.0),
        }

    def test_zero_bandwidth_pauses_and_preserves_progress(self):
        flows = [FlowSpec("r1", ("A", "B"), 0.0, 100.0)]
        sim = run_simulation(
            "t", 1, flows,
            schedules({("A", "B"): [(0.0, 10.0), (4.0, 0.0), (10.0, 10.0)]}),
        )
        assert snapshot_at(sim, 4.0)["flows"][0]["status"] == "paused"
        mid = snapshot_at(sim, 7.0)["flows"][0]
        assert mid["status"] == "paused"
        assert mid["transmitted"] == 40.0
        assert mid["remaining"] == 60.0
        done = snapshot_at(sim, 16.0)["flows"][0]
        assert done["status"] == "completed"
        assert done["completed_at"] == 16.0

    def test_completion_and_capacity_change_at_same_instant(self):
        # r1 and r2 share A-B (cap 10): 5 each. r1's 50 units finish exactly
        # at t=10, the same instant A-B is raised to 20. Settlement at the old
        # rate happens first, then the combined change is reallocated once.
        flows = [
            FlowSpec("r1", ("A", "B"), 0.0, 50.0),
            FlowSpec("r2", ("A", "B", "C"), 0.0, 200.0),
        ]
        sim = run_simulation(
            "t", 1, flows,
            schedules({("A", "B"): [(0.0, 10.0), (10.0, 20.0)], ("B", "C"): 100.0}),
        )
        cp10 = next(cp for cp in sim.checkpoints if cp["time"] == 10.0)
        kinds = " ".join(cp10["events"])
        assert "finished" in kinds and "bandwidth set to 20" in kinds
        snap = snapshot_at(sim, 10.0)
        by_id = {x["registration_id"]: x for x in snap["flows"]}
        assert by_id["r1"]["status"] == "completed"
        assert by_id["r2"]["rate"] == 20.0
        assert by_id["r2"]["transmitted"] == pytest.approx(50.0)
        # Remaining 150 at rate 20 finishes at t = 10 + 7.5 = 17.5.
        done = snapshot_at(sim, 17.5)
        r2 = next(x for x in done["flows"] if x["registration_id"] == "r2")
        assert r2["status"] == "completed"
        assert r2["completed_at"] == pytest.approx(17.5)

    def test_start_and_capacity_change_at_same_instant(self):
        flows = [
            FlowSpec("r1", ("A", "B"), 0.0, 100.0),
            FlowSpec("r2", ("A", "B"), 5.0, 100.0),
        ]
        sim = run_simulation(
            "t", 1, flows,
            schedules({("A", "B"): [(0.0, 10.0), (5.0, 4.0)]}),
        )
        at5 = snapshot_at(sim, 5.0)
        assert at5["flows"][0]["transmitted"] == pytest.approx(50.0)
        assert all(x["rate"] == pytest.approx(2.0) for x in at5["flows"])
        # Before t=5 the second line is still waiting.
        before = snapshot_at(sim, 3.0)
        r2 = next(x for x in before["flows"] if x["registration_id"] == "r2")
        assert r2["status"] == "waiting"
        assert r2["rate"] == 0.0

    def test_time_travel_interpolates_between_checkpoints(self):
        flows = [FlowSpec("r1", ("A", "B"), 0.0, 100.0)]
        sim = run_simulation("t", 1, flows, schedules({("A", "B"): 10.0}))
        snap = snapshot_at(sim, 3.5)
        flow = snap["flows"][0]
        assert flow["status"] == "active"
        assert flow["rate"] == 10.0
        assert flow["transmitted"] == pytest.approx(35.0)
        assert flow["remaining"] == pytest.approx(65.0)

    def test_window_end_reports_remaining_data(self):
        flows = [FlowSpec("r1", ("A", "B"), 0.0, 100.0)]
        sim = run_simulation(
            "t", 1, flows, schedules({("A", "B"): 10.0}), window_end=4.0
        )
        snap = snapshot_at(sim, 4.0)
        assert snap["window_end"] == 4.0
        assert snap["flows"][0]["remaining"] == pytest.approx(60.0)
        assert sim.final_time == 10.0

    def test_multi_hop_line_keeps_one_rate_on_every_hop(self):
        flows = [FlowSpec("r1", ("A", "B", "C"), 0.0, 100.0)]
        sim = run_simulation(
            "t", 1, flows, schedules({("A", "B"): 6.0, ("B", "C"): 4.0})
        )
        # The tightest hop (B-C, cap 4) determines the single flow rate.
        assert sim.checkpoints[0]["flows"][0]["rate"] == 4.0

    def test_rejects_bad_inputs(self):
        good = FlowSpec("r1", ("A", "B"), 0.0, 10.0)
        with pytest.raises(SimError):
            run_simulation("t", 1, [], schedules({("A", "B"): 1.0}))
        with pytest.raises(SimError):
            run_simulation("t", 1, [good, good], schedules({("A", "B"): 1.0}))
        with pytest.raises(SimError):
            run_simulation("t", 1, [good], {})
        with pytest.raises(SimError):
            run_simulation(
                "t", 1, [good], schedules({("A", "B"): [(1.0, 1.0)]})
            )
        with pytest.raises(SimError):
            run_simulation(
                "t", 1, [good],
                schedules({("A", "B"): [(0.0, 1.0), (5.0, -1.0)]}),
            )

    def test_snapshot_rejects_negative_time(self):
        sim = run_simulation(
            "t", 1,
            [FlowSpec("r1", ("A", "B"), 0.0, 10.0)],
            schedules({("A", "B"): 1.0}),
        )
        with pytest.raises(SimError):
            snapshot_at(sim, -1.0)
