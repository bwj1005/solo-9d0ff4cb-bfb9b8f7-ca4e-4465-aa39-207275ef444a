#!/usr/bin/env python3
"""End-to-end demo of the offline transfer trial-run API.

Scenario (nightly backup over a shared backbone):

    A ---> B ---> C      line r1 (registered path A-B-C), 100 GB from t=0
    A ---> D ---> C      line r2 (registered path A-D-C),  60 GB from t=2

The two lines use disjoint links, but A-B is re-priced in bandwidth at t=5
and the demo also queries arbitrary past instants to show time travel.

Run against a live server (default http://localhost:8000):

    python3 scripts/demo_simulation.py
"""
from __future__ import annotations

import json
import sys
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"

EDGES = [
    {"source": "A", "target": "B", "cost": 1},
    {"source": "B", "target": "C", "cost": 1},
    {"source": "A", "target": "D", "cost": 1},
    {"source": "D", "target": "C", "cost": 1},
]
LINE_1 = ["A", "B", "C"]
LINE_2 = ["A", "D", "C"]
LABEL_LIMIT = 4


def call(method: str, path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(
        BASE + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read())


def show(title: str, payload: dict) -> None:
    print(f"\n=== {title} ===")
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def register(tid: str, path: list[str]) -> str:
    planned = call(
        "POST", f"/topologies/{tid}/plans",
        {"path": path, "label_limit": LABEL_LIMIT},
    )
    reg = call(
        "POST", f"/topologies/{tid}/registrations",
        {"path": path, "label_limit": LABEL_LIMIT, "segments": planned["segments"]},
    )
    return reg["id"]


def main() -> None:
    topo = call("POST", "/topologies", {"name": "backup-fabric", "edges": EDGES})
    tid = topo["id"]
    r1 = register(tid, LINE_1)
    r2 = register(tid, LINE_2)
    print(f"topology {tid}: registered lines {r1} (A-B-C) and {r2} (A-D-C)")

    body = {
        "flows": [
            {"registration_id": r1, "start_time": 0, "volume": 100},
            {"registration_id": r2, "start_time": 2, "volume": 60},
        ],
        "link_schedules": [
            # A-B shares the nightly window: 10 GB/min initially, trimmed to
            # 4 GB/min at t=5 when another tenant takes capacity.
            {"source": "A", "target": "B",
             "schedule": [
                 {"time": 0, "available_bandwidth": 10},
                 {"time": 5, "available_bandwidth": 4},
             ]},
            {"source": "B", "target": "C",
             "schedule": [{"time": 0, "available_bandwidth": 100}]},
            {"source": "A", "target": "D",
             "schedule": [{"time": 0, "available_bandwidth": 8}]},
            {"source": "D", "target": "C",
             "schedule": [{"time": 0, "available_bandwidth": 100}]},
        ],
        "window_end": 20,
    }
    created = call("POST", f"/topologies/{tid}/simulations", body)
    sid = created["id"]
    show(
        "trial run created (default snapshot at the window end t=20)",
        created["snapshot"],
    )
    print("\nevent checkpoints:", [cp["time"] for cp in created["checkpoints"]])

    for t in (1, 3, 6, 12):
        snap = call(
            "GET", f"/topologies/{tid}/simulations/{sid}?time={t}"
        )["snapshot"]
        print(f"\n--- time travel to t={t} ---")
        for flow in snap["flows"]:
            print(
                f"  {flow['registration_id']}: status={flow['status']:<9} "
                f"rate={flow['rate']:<5} sent={flow['transmitted']:<7} "
                f"remaining={flow['remaining']:<7} completed_at={flow['completed_at']}"
            )

    listed = call("GET", f"/topologies/{tid}/simulations")
    print("\nstored trial runs:", [item["id"] for item in listed])


if __name__ == "__main__":
    main()
