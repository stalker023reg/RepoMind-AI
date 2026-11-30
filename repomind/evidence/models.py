"""Stage 8 evidence bundle contracts."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from repomind.pipeline.models import (
    EvidenceItem,
    Finding,
    TestExecution,
    ToolExecution,
    ToolFailure,
)


class EvidenceBundle(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    job_id: str
    repo: str
    commit_sha: str
    snapshot_sha256: str
    executions: list[ToolExecution] = Field(default_factory=list)
    test_executions: list[TestExecution] = Field(default_factory=list)
    evidence_items: list[EvidenceItem] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)
    tool_failures: list[ToolFailure] = Field(default_factory=list)
    skipped_tools: list[dict[str, str]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
