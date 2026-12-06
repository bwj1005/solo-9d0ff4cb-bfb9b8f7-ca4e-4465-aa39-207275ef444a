"""FastAPI application: offline segment-routing orchestration."""
from __future__ import annotations

from fastapi import FastAPI, HTTPException

from .models import (
    CostUpdateRequest,
    CostUpdateResponse,
    PlanRequest,
    PlanResponse,
    RegistrationCreate,
    RegistrationResponse,
    RevalidateResponse,
    SimulationCheckpoint,
    SimulationCreate,
    SimulationListItem,
    SimulationResponse,
    SimulationSnapshot,
    SnapshotFlow,
    SnapshotLinkCapacity,
    TopologyCreate,
    TopologyResponse,
)
from .simulation import (
    FlowSpec,
    SimError,
    checkpoint_view,
    run_simulation,
    snapshot_at,
    validate_flow_path,
)
from .sr import Graph, GraphError, Segment, plan, revalidate, validate_stack
from .store import Store

app = FastAPI(
    title="Offline Segment Routing Orchestrator",
    summary=(
        "Plan minimum-label segment stacks that realise a specified "
        "hop-by-hop line, register adopted stacks, and re-validate them "
        "after link re-pricing."
    ),
    version="1.0.0",
)
store = Store()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _topology_or_404(topology_id: str) -> dict:
    topo = store.get_topology(topology_id)
    if topo is None:
        raise HTTPException(status_code=404, detail=f"unknown topology {topology_id!r}")
    return topo


def _registration_or_404(topo: dict, registration_id: str) -> dict:
    reg = store.get_registration(topo, registration_id)
    if reg is None:
        raise HTTPException(
            status_code=404, detail=f"unknown registration {registration_id!r}"
        )
    return reg


def _simulation_or_404(topo: dict, simulation_id: str) -> dict:
    rec = store.get_simulation(topo, simulation_id)
    if rec is None:
        raise HTTPException(
            status_code=404, detail=f"unknown simulation {simulation_id!r}"
        )
    return rec


def _topology_response(rec: dict) -> TopologyResponse:
    graph: Graph = rec["graph"]
    return TopologyResponse(
        id=rec["id"],
        name=rec["name"],
        version=rec["version"],
        nodes=graph.nodes(),
        edges=graph.edges(),
        created_at=rec["created_at"],
    )


def _registration_response(reg: dict) -> RegistrationResponse:
    return RegistrationResponse(
        id=reg["id"],
        topology_id=reg["topology_id"],
        path=reg["path"],
        label_limit=reg["label_limit"],
        segments=reg["segments"],
        topology_version=reg["topology_version"],
        created_at=reg["created_at"],
        history=reg["history"],
    )


# ---------------------------------------------------------------------------
# routes
# ---------------------------------------------------------------------------
@app.get("/", include_in_schema=False)
def root() -> dict:
    return {
        "service": "offline segment routing orchestrator",
        "docs": "/docs",
        "health": "/health",
    }


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/topologies", status_code=201, response_model=TopologyResponse)
def create_topology(body: TopologyCreate) -> TopologyResponse:
    """Register a directed topology with positive integer link costs."""
    graph = Graph()
    try:
        for edge in body.edges:
            graph.add_edge(edge.source, edge.target, edge.cost)
    except GraphError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _topology_response(store.create_topology(body.name, graph))


@app.get("/topologies/{topology_id}", response_model=TopologyResponse)
def get_topology(topology_id: str) -> TopologyResponse:
    return _topology_response(_topology_or_404(topology_id))


@app.post("/topologies/{topology_id}/plans", response_model=PlanResponse)
def create_plan(topology_id: str, body: PlanRequest) -> PlanResponse:
    """Compute a minimum-label segment stack for a specified line.

    Adjacency segments follow the specified hop; a node segment is used
    only when every shortest path to its target matches the specified
    sub-path.  Returns the stack and its label count, or reports that no
    stack fits within the label limit.
    """
    topo = _topology_or_404(topology_id)
    try:
        result = plan(topo["graph"], body.path, body.label_limit)
    except GraphError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return PlanResponse(**result.to_dict())


@app.post(
    "/topologies/{topology_id}/registrations",
    status_code=201,
    response_model=RegistrationResponse,
)
def create_registration(
    topology_id: str, body: RegistrationCreate
) -> RegistrationResponse:
    """Register an adopted segment stack (validated against current costs)."""
    topo = _topology_or_404(topology_id)
    try:
        segments = [Segment.from_dict(s.model_dump()) for s in body.segments]
        validate_stack(topo["graph"], body.path, segments, body.label_limit)
    except GraphError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    reg = store.create_registration(topo, body.path, body.label_limit, segments)
    return _registration_response(reg)


@app.get(
    "/topologies/{topology_id}/registrations",
    response_model=list[RegistrationResponse],
)
def list_registrations(topology_id: str) -> list[RegistrationResponse]:
    topo = _topology_or_404(topology_id)
    return [_registration_response(r) for r in store.list_registrations(topo)]


@app.get(
    "/topologies/{topology_id}/registrations/{registration_id}",
    response_model=RegistrationResponse,
)
def get_registration(topology_id: str, registration_id: str) -> RegistrationResponse:
    """Fetch the original registered stack (kept for audit) plus its
    revalidation history."""
    topo = _topology_or_404(topology_id)
    return _registration_response(_registration_or_404(topo, registration_id))


@app.post("/topologies/{topology_id}/cost-updates", response_model=CostUpdateResponse)
def update_costs(topology_id: str, body: CostUpdateRequest) -> CostUpdateResponse:
    """Re-price existing links; bumps the topology version."""
    topo = _topology_or_404(topology_id)
    updates = [(u.source, u.target, u.cost) for u in body.updates]
    try:
        version = store.apply_cost_updates(topo, updates)
    except GraphError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return CostUpdateResponse(
        topology_id=topology_id, version=version, applied=len(updates)
    )


@app.post(
    "/topologies/{topology_id}/registrations/{registration_id}/revalidate",
    response_model=RevalidateResponse,
)
def revalidate_registration(topology_id: str, registration_id: str) -> RevalidateResponse:
    """Re-check a registered stack against the current costs.

    If the original stack may drift off the specified line, the response
    pinpoints the earliest possibly deviating hop and carries an
    alternative stack (or reports that none fits the label limit).  The
    original registration is kept unchanged for audit.
    """
    topo = _topology_or_404(topology_id)
    reg = _registration_or_404(topo, registration_id)
    segments = [Segment.from_dict(s) for s in reg["segments"]]
    try:
        result = revalidate(topo["graph"], reg["path"], segments, reg["label_limit"])
    except GraphError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    store.append_history(
        reg,
        {
            "topology_version": topo["version"],
            "status": result.status,
            "deviation": result.deviation.to_dict() if result.deviation else None,
        },
    )

    if result.status == "valid":
        detail = "registered stack still realises the specified line under current costs"
        alternative = None
    else:
        assert result.alternative is not None
        alternative = PlanResponse(**result.alternative.to_dict())
        if result.alternative.feasible:
            detail = (
                "registered stack may deviate from the specified line; "
                "an alternative stack is provided"
            )
        else:
            detail = (
                "registered stack may deviate from the specified line and "
                "no alternative stack fits within the label limit"
            )
    return RevalidateResponse(
        registration_id=reg["id"],
        topology_id=topo["id"],
        topology_version=topo["version"],
        status=result.status,
        deviation=result.deviation.to_dict() if result.deviation else None,
        alternative=alternative,
        detail=detail,
    )


# ---------------------------------------------------------------------------
# Offline transfer trial runs
# ---------------------------------------------------------------------------
def _snapshot_response(sim, time: float) -> SimulationSnapshot:
    snap = snapshot_at(sim, time)
    return SimulationSnapshot(
        time=snap["time"],
        checkpoint_time=snap["checkpoint_time"],
        window_end=snap["window_end"],
        link_capacity=[SnapshotLinkCapacity(**c) for c in snap["link_capacity"]],
        flows=[SnapshotFlow(**f) for f in snap["flows"]],
    )


def _simulation_response(rec: dict, query_time: float | None = None) -> SimulationResponse:
    sim = rec["simulation"]
    if query_time is None:
        query_time = sim.window_end if sim.window_end is not None else sim.final_time
    return SimulationResponse(
        id=rec["id"],
        topology_id=rec["topology_id"],
        topology_version=rec["topology_version"],
        window_end=sim.window_end,
        final_time=sim.final_time,
        created_at=rec["created_at"],
        snapshot=_snapshot_response(sim, query_time),
        checkpoints=[
            SimulationCheckpoint(**checkpoint_view(sim, cp)) for cp in sim.checkpoints
        ],
    )


@app.post(
    "/topologies/{topology_id}/simulations",
    status_code=201,
    response_model=SimulationResponse,
)
def create_simulation(topology_id: str, body: SimulationCreate) -> SimulationResponse:
    """Replay an offline transfer scenario over registered, acyclic lines.

    Pick at most 8 registrations on this topology, give each line its start
    instant and data volume, and give every directed link the lines traverse
    a piecewise-constant available-bandwidth schedule (initial value at
    t = 0, plus change instants).  Active lines share each link under max-min
    fairness; a zero fair rate pauses a line without losing its progress.
    The response carries a snapshot (by default at the window end, else at
    the last event) and every event checkpoint for time-travel queries.
    """
    topo = _topology_or_404(topology_id)
    graph: Graph = topo["graph"]

    try:
        flows: list[FlowSpec] = []
        for item in body.flows:
            reg = store.get_registration(topo, item.registration_id)
            if reg is None:
                raise SimError(
                    f"unknown registration {item.registration_id!r} on this topology"
                )
            path = list(reg["path"])
            validate_flow_path(graph, path)
            flows.append(
                FlowSpec(
                    registration_id=item.registration_id,
                    path=tuple(path),
                    start_time=float(item.start_time),
                    volume=float(item.volume),
                )
            )

        schedules: dict[tuple[str, str], list[tuple[float, float]]] = {}
        for link_schedule in body.link_schedules:
            key = (link_schedule.source, link_schedule.target)
            if not graph.has_edge(*key):
                raise SimError(
                    f"no link {key[0]!r} -> {key[1]!r} in topology"
                )
            if key in schedules:
                raise SimError(
                    f"duplicate bandwidth schedule for link {key[0]!r} -> {key[1]!r}"
                )
            schedules[key] = [
                (float(point.time), float(point.available_bandwidth))
                for point in link_schedule.schedule
            ]

        window_end = None if body.window_end is None else float(body.window_end)
        sim = run_simulation(
            topology_id=topo["id"],
            topology_version=topo["version"],
            flows=flows,
            schedules=schedules,
            window_end=window_end,
        )
    except SimError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    rec = store.create_simulation(topo, sim)
    return _simulation_response(rec, body.query_time)


@app.get(
    "/topologies/{topology_id}/simulations",
    response_model=list[SimulationListItem],
)
def list_simulations(topology_id: str) -> list[SimulationListItem]:
    topo = _topology_or_404(topology_id)
    return [
        SimulationListItem(
            id=rec["id"],
            topology_id=rec["topology_id"],
            topology_version=rec["topology_version"],
            window_end=rec["simulation"].window_end,
            final_time=rec["simulation"].final_time,
            created_at=rec["created_at"],
        )
        for rec in store.list_simulations(topo)
    ]


@app.get(
    "/topologies/{topology_id}/simulations/{simulation_id}",
    response_model=SimulationResponse,
)
def get_simulation(
    topology_id: str,
    simulation_id: str,
    time: float | None = None,
) -> SimulationResponse:
    """Fetch a stored trial run; ``time`` selects the queried instant.

    Without ``time`` the snapshot is taken at the window end (or the last
    event).  Any earlier instant may be queried: rates, remaining volumes
    and completion times are interpolated between event checkpoints.
    """
    topo = _topology_or_404(topology_id)
    rec = _simulation_or_404(topo, simulation_id)
    try:
        return _simulation_response(rec, time)
    except SimError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
