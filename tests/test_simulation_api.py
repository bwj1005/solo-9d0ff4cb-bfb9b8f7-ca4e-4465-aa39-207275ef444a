"""End-to-end API tests for the offline transfer trial-run endpoints."""
import pytest
from fastapi.testclient import TestClient

from app.main import app, store

EDGES = [
    {"source": "A", "target": "B", "cost": 1},
    {"source": "B", "target": "C", "cost": 1},
    {"source": "A", "target": "D", "cost": 1},
    {"source": "D", "target": "C", "cost": 1},
]
PATHS = {
    "r1": ["A", "B", "C"],
    "r2": ["A", "D", "C"],
}


@pytest.fixture()
def client():
    store.reset()
    return TestClient(app)


@pytest.fixture()
def topology_id(client):
    resp = client.post("/topologies", json={"name": "sim-demo", "edges": EDGES})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


@pytest.fixture()
def registrations(client, topology_id):
    ids = {}
    for key, path in PATHS.items():
        plan = client.post(
            f"/topologies/{topology_id}/plans",
            json={"path": path, "label_limit": 4},
        ).json()
        resp = client.post(
            f"/topologies/{topology_id}/registrations",
            json={"path": path, "label_limit": 4, "segments": plan["segments"]},
        )
        assert resp.status_code == 201, resp.text
        ids[key] = resp.json()["id"]
    return ids


def base_body(reg_ids):
    return {
        "flows": [
            {"registration_id": reg_ids["r1"], "start_time": 0, "volume": 100},
            {"registration_id": reg_ids["r2"], "start_time": 2, "volume": 60},
        ],
        "link_schedules": [
            {
                "source": "A",
                "target": "B",
                "schedule": [
                    {"time": 0, "available_bandwidth": 10},
                    {"time": 5, "available_bandwidth": 4},
                ],
            },
            {
                "source": "B",
                "target": "C",
                "schedule": [{"time": 0, "available_bandwidth": 100}],
            },
            {
                "source": "A",
                "target": "D",
                "schedule": [{"time": 0, "available_bandwidth": 8}],
            },
            {
                "source": "D",
                "target": "C",
                "schedule": [{"time": 0, "available_bandwidth": 100}],
            },
        ],
        "window_end": 20,
    }


class TestSimulationLifecycle:
    def test_create_and_default_snapshot_at_window_end(self, client, topology_id, registrations):
        body = base_body(registrations)
        resp = client.post(f"/topologies/{topology_id}/simulations", json=body)
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["topology_id"] == topology_id
        assert data["window_end"] == 20
        assert data["snapshot"]["time"] == 20
        # Every line finishes before the window ends.
        for flow in data["snapshot"]["flows"]:
            assert flow["status"] == "completed"
            assert flow["remaining"] == pytest.approx(0.0)
            assert flow["completed_at"] is not None
            assert flow["path"] in (PATHS["r1"], PATHS["r2"])
        assert [cp["time"] for cp in data["checkpoints"]] == sorted(
            cp["time"] for cp in data["checkpoints"]
        )

    def test_time_travel_query(self, client, topology_id, registrations):
        body = base_body(registrations)
        sid = client.post(
            f"/topologies/{topology_id}/simulations", json=body
        ).json()["id"]
        resp = client.get(
            f"/topologies/{topology_id}/simulations/{sid}?time=3"
        )
        assert resp.status_code == 200
        snap = resp.json()["snapshot"]
        assert snap["time"] == 3
        by_id = {f["registration_id"]: f for f in snap["flows"]}
        r1 = by_id[registrations["r1"]]
        r2 = by_id[registrations["r2"]]
        # r1 alone on A-B at rate 10 during [0, 2): 20 sent before r2 starts.
        # The two lines share no link (r1 via A-B-C, r2 via A-D-C), so after
        # t=2 each keeps its own full rate (r1=10, r2=8 on A-D).
        assert r1["status"] == "active"
        assert r2["status"] == "active"
        assert r1["transmitted"] == pytest.approx(30.0)
        assert r2["transmitted"] == pytest.approx(8.0)

    def test_list_and_get_simulation(self, client, topology_id, registrations):
        body = base_body(registrations)
        created = client.post(
            f"/topologies/{topology_id}/simulations", json=body
        ).json()
        listed = client.get(f"/topologies/{topology_id}/simulations").json()
        assert len(listed) == 1
        assert listed[0]["id"] == created["id"]
        got = client.get(
            f"/topologies/{topology_id}/simulations/{created['id']}"
        ).json()
        assert got["id"] == created["id"]
        assert len(got["checkpoints"]) == len(created["checkpoints"])

    def test_shared_bottleneck_scenario(self, client, topology_id, registrations):
        # Both lines traverse no common link in this topology, so build a
        # shared-bottleneck case via two registrations over the same first hop.
        plan = client.post(
            f"/topologies/{topology_id}/plans",
            json={"path": PATHS["r1"], "label_limit": 4},
        ).json()
        other = client.post(
            f"/topologies/{topology_id}/registrations",
            json={"path": PATHS["r1"], "label_limit": 4, "segments": plan["segments"]},
        ).json()["id"]
        body = {
            "flows": [
                {"registration_id": registrations["r1"], "start_time": 0, "volume": 100},
                {"registration_id": other, "start_time": 0, "volume": 100},
            ],
            "link_schedules": [
                {"source": "A", "target": "B",
                 "schedule": [{"time": 0, "available_bandwidth": 10}]},
                {"source": "B", "target": "C",
                 "schedule": [{"time": 0, "available_bandwidth": 100}]},
            ],
            "window_end": 5,
        }
        data = client.post(
            f"/topologies/{topology_id}/simulations", json=body
        ).json()
        for flow in data["snapshot"]["flows"]:
            assert flow["rate"] == pytest.approx(5.0) or flow["status"] == "completed"
        # At the window end each line has sent 5 * 5 = 25 and has 75 left.
        snap = client.get(
            f"/topologies/{topology_id}/simulations/{data['id']}?time=5"
        ).json()["snapshot"]
        for flow in snap["flows"]:
            assert flow["remaining"] == pytest.approx(75.0)


class TestSimulationValidation:
    def test_unknown_registration_400(self, client, topology_id, registrations):
        body = base_body(registrations)
        body["flows"][0]["registration_id"] = "nope"
        resp = client.post(f"/topologies/{topology_id}/simulations", json=body)
        assert resp.status_code == 400
        assert "unknown registration" in resp.json()["detail"]

    def test_missing_link_schedule_400(self, client, topology_id, registrations):
        body = base_body(registrations)
        body["link_schedules"] = body["link_schedules"][:3]
        resp = client.post(f"/topologies/{topology_id}/simulations", json=body)
        assert resp.status_code == 400
        assert "no bandwidth schedule" in resp.json()["detail"]

    def test_schedule_must_start_at_zero_400(self, client, topology_id, registrations):
        body = base_body(registrations)
        body["link_schedules"][0]["schedule"] = [
            {"time": 1, "available_bandwidth": 10}
        ]
        resp = client.post(f"/topologies/{topology_id}/simulations", json=body)
        assert resp.status_code == 400
        assert "start at time 0" in resp.json()["detail"]

    def test_negative_bandwidth_400(self, client, topology_id, registrations):
        body = base_body(registrations)
        body["link_schedules"][0]["schedule"] = [
            {"time": 0, "available_bandwidth": -1}
        ]
        resp = client.post(f"/topologies/{topology_id}/simulations", json=body)
        assert resp.status_code in (400, 422)

    def test_more_than_eight_flows_422(self, client, topology_id, registrations):
        body = base_body(registrations)
        body["flows"] = [
            {"registration_id": registrations["r1"], "start_time": 0, "volume": 10}
            for _ in range(9)
        ]
        resp = client.post(f"/topologies/{topology_id}/simulations", json=body)
        assert resp.status_code == 422

    def test_duplicate_registration_400(self, client, topology_id, registrations):
        body = base_body(registrations)
        body["flows"].append(
            {"registration_id": registrations["r1"], "start_time": 1, "volume": 5}
        )
        resp = client.post(f"/topologies/{topology_id}/simulations", json=body)
        assert resp.status_code == 400
        assert "only once" in resp.json()["detail"]

    def test_unknown_topology_and_simulation_404(self, client, topology_id, registrations):
        assert client.get("/topologies/nope/simulations").status_code == 404
        body = base_body(registrations)
        sid = client.post(
            f"/topologies/{topology_id}/simulations", json=body
        ).json()["id"]
        assert (
            client.get(
                f"/topologies/{topology_id}/simulations/nope?time=1"
            ).status_code
            == 404
        )
        assert sid  # fixture sanity

    def test_negative_query_time_400(self, client, topology_id, registrations):
        body = base_body(registrations)
        sid = client.post(
            f"/topologies/{topology_id}/simulations", json=body
        ).json()["id"]
        resp = client.get(
            f"/topologies/{topology_id}/simulations/{sid}?time=-1"
        )
        assert resp.status_code in (400, 422)

    def test_schedule_for_unknown_link_400(self, client, topology_id, registrations):
        body = base_body(registrations)
        body["link_schedules"].append(
            {"source": "X", "target": "Y",
             "schedule": [{"time": 0, "available_bandwidth": 1}]}
        )
        resp = client.post(f"/topologies/{topology_id}/simulations", json=body)
        assert resp.status_code == 400
