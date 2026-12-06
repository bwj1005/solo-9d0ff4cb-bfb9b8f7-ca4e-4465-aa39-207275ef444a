"""Pydantic schemas for the HTTP API."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

class EdgeIn(BaseModel):
    source: str = Field(min_length=1, examples=["A"])
    target: str = Field(min_length=1, examples=["B"])
    cost: int = Field(gt=0, examples=[10])


class TopologyCreate(BaseModel):
    name: str = Field(min_length=1, examples=["backbone"])
    edges: list[EdgeIn] = Field(min_length=1)


class TopologyResponse(BaseModel):
    id: str
    name: str
    version: int
    nodes: list[str]
    edges: list[EdgeIn]
    created_at: str


class PlanRequest(BaseModel):
    path: list[str] = Field(
        min_length=2,
        description="Specified hop-by-hop line, as an ordered node list.",
        examples=[["A", "B", "C", "D"]],
    )
    label_limit: int = Field(
        ge=1, description="Maximum labels the ingress device can push.", examples=[3]
    )


class SegmentModel(BaseModel):
    type: Literal["node", "adjacency"]
    source: str
    target: str
    hops: list[str] = Field(
        min_length=2, description="Specified sub-path this segment covers."
    )


class PlanResponse(BaseModel):
    feasible: bool
    label_count: Optional[int]
    min_labels_required: int
    segments: Optional[list[SegmentModel]]
    detail: str


class RegistrationCreate(BaseModel):
    path: list[str] = Field(min_length=2)
    label_limit: int = Field(ge=1)
    segments: list[SegmentModel] = Field(min_length=1)


class RegistrationResponse(BaseModel):
    id: str
    topology_id: str
    path: list[str]
    label_limit: int
    segments: list[SegmentModel]
    topology_version: int
    created_at: str
    history: list[dict]


class CostUpdateRequest(BaseModel):
    updates: list[EdgeIn] = Field(
        min_length=1, description="New costs for existing links."
    )


class CostUpdateResponse(BaseModel):
    topology_id: str
    version: int
    applied: int


class DeviationModel(BaseModel):
    segment_index: int
    hop_index: int
    from_node: str
    expected_next: Optional[str]
    alternative_next: Optional[str]
    reason: str


class RevalidateResponse(BaseModel):
    registration_id: str
    topology_id: str
    topology_version: int
    status: Literal["valid", "at_risk"]
    deviation: Optional[DeviationModel]
    alternative: Optional[PlanResponse]
    detail: str


# ---------------------------------------------------------------------------
# Offline transfer trial runs
# ---------------------------------------------------------------------------
class SimulationFlowIn(BaseModel):
    registration_id: str = Field(
        min_length=1, description="A registered line on this topology."
    )
    start_time: float = Field(
        ge=0,
        description="Transfer start instant in minutes (window origin = 0).",
        examples=[0.0],
    )
    volume: float = Field(
        gt=0, description="Data volume to transfer, e.g. GB.", examples=[100.0]
    )


class BandwidthPoint(BaseModel):
    time: float = Field(
        ge=0,
        description="Change instant in minutes. The first point must be at 0.",
        examples=[0.0],
    )
    available_bandwidth: float = Field(
        ge=0,
        description="Available bandwidth from this instant on, e.g. GB/minute.",
        examples=[10.0],
    )


class LinkBandwidthSchedule(BaseModel):
    source: str = Field(min_length=1)
    target: str = Field(min_length=1)
    schedule: list[BandwidthPoint] = Field(
        min_length=1,
        description=(
            "Piecewise-constant available bandwidth of this directed link. "
            "Times must be strictly increasing, starting at 0."
        ),
    )


class SimulationCreate(BaseModel):
    flows: list[SimulationFlowIn] = Field(
        min_length=1,
        max_length=8,
        description="At most 8 registered, acyclic dedicated lines.",
    )
    link_schedules: list[LinkBandwidthSchedule] = Field(
        min_length=1,
        description="Bandwidth schedule of every directed link the lines use.",
    )
    window_end: Optional[float] = Field(
        default=None,
        ge=0,
        description="Optional backup-window end (minutes); used for the "
        "remaining-data estimate in the default snapshot.",
    )
    query_time: Optional[float] = Field(
        default=None,
        ge=0,
        description="Instant to report in the response snapshot (defaults to "
        "the window end, else the last event).",
    )


class SnapshotFlow(BaseModel):
    registration_id: str
    path: list[str]
    status: Literal["active", "paused", "completed", "waiting"]
    rate: float = Field(description="Current per-hop rate, same on every hop.")
    transmitted: float
    remaining: float
    start_time: float
    volume: float
    completed_at: Optional[float]


class SnapshotLinkCapacity(BaseModel):
    source: str
    target: str
    available_bandwidth: float


class SimulationSnapshot(BaseModel):
    time: float
    checkpoint_time: float
    window_end: Optional[float]
    link_capacity: list[SnapshotLinkCapacity]
    flows: list[SnapshotFlow]


class SimulationCheckpoint(BaseModel):
    time: float
    events: list[str]
    link_capacity: list[SnapshotLinkCapacity]
    flows: list[SnapshotFlow]


class SimulationResponse(BaseModel):
    id: str
    topology_id: str
    topology_version: int
    window_end: Optional[float]
    final_time: float
    created_at: str
    snapshot: SimulationSnapshot
    checkpoints: list[SimulationCheckpoint]


class SimulationListItem(BaseModel):
    id: str
    topology_id: str
    topology_version: int
    window_end: Optional[float]
    final_time: float
    created_at: str
