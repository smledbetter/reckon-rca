"""Receipt schemas. Pydantic-typed; deterministic re-run via hash match."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

DiscoverySource = Literal[
    "compiled_from_telemetry",
    "human_curated",
    "semantic_layer_extracted",
    "hybrid",
]

StageType = Literal["adapter", "kernel", "specialist", "fusion", "falsification", "verdict"]

StageSubtype = str


class DiscoveryReceipt(BaseModel):
    """How a substrate adapter derived its typed outputs.

    Pinned to an adapter version so a later substrate-adapter bug fix can
    mechanically flip affected verdicts to ``unidentifiable`` via the receipt
    chain. See ARCHITECTURE.md §"Substrate adapter".
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    source: DiscoverySource
    adapter_version: str
    substrate_kind: str
    notes: str | None = None


class StageReceipt(BaseModel):
    """Typed receipt for any pipeline stage. Audit re-run hashes inputs +
    code version, re-runs the stage, asserts ``outputs_hash`` matches.

    See V0.1-PLAN.md Gate 5 — re-runnability is non-negotiable.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    stage: StageType
    stage_subtype: StageSubtype
    inputs_hash: str = Field(..., description="Deterministic hash of inputs")
    outputs_hash: str = Field(..., description="Deterministic hash of outputs")
    payload: dict[str, Any] = Field(..., description="The actual stage output")
    code_version: str = Field(..., description="Git SHA or package version")
    substrate_adapter_version: str
    timestamp: datetime
