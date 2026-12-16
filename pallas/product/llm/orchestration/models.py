from __future__ import annotations

import time
from typing import Any

from pydantic import BaseModel, Field


class Artifact(BaseModel):
    artifact_id: str = ""
    kind: str = "text"
    content: str = ""
    created_at: int = Field(default_factory=lambda: int(time.time()))


class TaskRecord(BaseModel):
    task_id: str
    name: str
    status: str = "pending"
    payload: dict[str, Any] = Field(default_factory=dict)
    bot_id: int | None = Field(default=None, strict=True)
    group_id: int | None = Field(default=None, strict=True)
    user_id: int | None = Field(default=None, strict=True)
    run_at: int | None = Field(default=None, strict=True)
    expires_at: int | None = Field(default=None, strict=True)
    interval_sec: int = 0
    created_at: int = Field(default_factory=lambda: int(time.time()))
    updated_at: int = Field(default_factory=lambda: int(time.time()))
    error: str | None = None
    artifacts: list[Artifact] = Field(default_factory=list)


class StepCheckpoint(BaseModel):
    step: int
    status: str = "pending"
    tools: list[str] = Field(default_factory=list)


class SubAgentRun(BaseModel):
    run_id: str
    task_id: str
    status: str = "planned"
    allowed_tools: list[str] = Field(default_factory=list)
    budget: int = 3
    deadline: int | None = None
    planned_steps: list[str] = Field(default_factory=list)
    checkpoints: list[StepCheckpoint] = Field(default_factory=list)
    artifacts: list[Artifact] = Field(default_factory=list)
