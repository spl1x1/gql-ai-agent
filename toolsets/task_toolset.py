from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from context import AgentContext

try:
    from pydantic_ai import RunContext
    from pydantic_ai.toolsets import FunctionToolset
except ImportError:  # pragma: no cover
    RunContext = Any  # type: ignore[misc,assignment]
    FunctionToolset = Any  # type: ignore[misc,assignment]

PLAN_FILE_NAME = ".agent_plan.json"


@dataclass
class TaskStep:
    index: int
    description: str
    status: str = "pending"  # pending | in_progress | done | skipped
    notes: str = ""
    updated_at: str = ""


@dataclass
class AgentPlan:
    title: str
    steps: list[TaskStep] = field(default_factory=list)
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "created_at": self.created_at,
            "steps": [
                {
                    "index": s.index,
                    "description": s.description,
                    "status": s.status,
                    "notes": s.notes,
                    "updated_at": s.updated_at,
                }
                for s in self.steps
            ],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AgentPlan":
        plan = cls(title=data.get("title", ""), created_at=data.get("created_at", ""))
        for s in data.get("steps", []):
            plan.steps.append(
                TaskStep(
                    index=s["index"],
                    description=s["description"],
                    status=s.get("status", "pending"),
                    notes=s.get("notes", ""),
                    updated_at=s.get("updated_at", ""),
                )
            )
        return plan

    def render(self) -> str:
        lines = [f"# Plan: {self.title}"]
        if self.created_at:
            lines.append(f"Created: {self.created_at}")
        lines.append("")
        STATUS_ICONS = {
            "pending": "[ ]",
            "in_progress": "[→]",
            "done": "[✓]",
            "skipped": "[—]",
        }
        for s in self.steps:
            icon = STATUS_ICONS.get(s.status, "[?]")
            line = f"{s.index}. {icon} {s.description}"
            if s.notes:
                line += f"\n   Note: {s.notes}"
            lines.append(line)
        total = len(self.steps)
        done = sum(1 for s in self.steps if s.status == "done")
        skipped = sum(1 for s in self.steps if s.status == "skipped")
        lines.append(f"\nProgress: {done + skipped}/{total} complete ({done} done, {skipped} skipped)")
        return "\n".join(lines)


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _load_plan(workspace_dir: Path) -> AgentPlan | None:
    plan_file = workspace_dir / PLAN_FILE_NAME
    if not plan_file.exists():
        return None
    try:
        data = json.loads(plan_file.read_text(encoding="utf-8"))
        return AgentPlan.from_dict(data)
    except Exception:
        return None


def _save_plan(workspace_dir: Path, plan: AgentPlan) -> None:
    plan_file = workspace_dir / PLAN_FILE_NAME
    plan_file.write_text(json.dumps(plan.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")


def create_task_toolset() -> FunctionToolset[AgentContext]:
    """Tools for creating and tracking a structured multi-step plan during long tasks."""
    toolset = FunctionToolset[AgentContext]()

    @toolset.tool
    async def plan_create(
        ctx: RunContext[AgentContext],
        title: str,
        steps: list[str],
    ) -> str:
        """
        Create a new multi-step plan for a complex task.

        Replaces any existing plan. Persist the plan to workspace so it survives restarts.
        Use plan_show to review progress and plan_step_update to advance steps.

        Args:
            title: Short title describing the overall task.
            steps: Ordered list of step descriptions.
        """
        if not steps:
            return "Error: steps must not be empty."
        plan = AgentPlan(
            title=title,
            created_at=_utc_now(),
            steps=[
                TaskStep(index=i + 1, description=desc, status="pending")
                for i, desc in enumerate(steps)
            ],
        )
        _save_plan(ctx.deps.workspace_dir, plan)
        return f"Plan created with {len(steps)} steps.\n\n{plan.render()}"

    @toolset.tool
    async def plan_show(
        ctx: RunContext[AgentContext],
    ) -> str:
        """
        Show the current plan and progress status of all steps.
        """
        plan = _load_plan(ctx.deps.workspace_dir)
        if plan is None:
            return "No active plan. Use plan_create to start one."
        return plan.render()

    @toolset.tool
    async def plan_step_update(
        ctx: RunContext[AgentContext],
        step_index: int,
        status: str,
        notes: str = "",
    ) -> str:
        """
        Update the status of a plan step.

        Args:
            step_index: 1-based step number from the plan.
            status: New status — one of: pending, in_progress, done, skipped.
            notes: Optional short note about what was done or why the step was skipped.
        """
        valid_statuses = {"pending", "in_progress", "done", "skipped"}
        if status not in valid_statuses:
            return f"Invalid status '{status}'. Must be one of: {', '.join(sorted(valid_statuses))}."
        plan = _load_plan(ctx.deps.workspace_dir)
        if plan is None:
            return "No active plan. Use plan_create to start one."
        matches = [s for s in plan.steps if s.index == step_index]
        if not matches:
            return f"Step {step_index} not found in plan."
        step = matches[0]
        step.status = status
        step.notes = notes
        step.updated_at = _utc_now()
        _save_plan(ctx.deps.workspace_dir, plan)
        return f"Step {step_index} marked as '{status}'.\n\n{plan.render()}"

    @toolset.tool
    async def plan_clear(
        ctx: RunContext[AgentContext],
    ) -> str:
        """
        Delete the current plan file from the workspace.
        """
        plan_file = ctx.deps.workspace_dir / PLAN_FILE_NAME
        if plan_file.exists():
            plan_file.unlink()
            return "Plan cleared."
        return "No plan file found."

    return toolset
