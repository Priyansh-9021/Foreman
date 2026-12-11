"""Route a task to specialist workers in a LangGraph workflow."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Literal, TypedDict

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import Runnable, RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from foreman.worker import WorkerInput, WorkerResult


@dataclass(frozen=True, slots=True)
class WorkerSpec:
    """A worker runnable and the capability description used for routing."""

    agent: Runnable[WorkerInput, WorkerResult]
    description: str


@dataclass(frozen=True, slots=True)
class SupervisorOutcome:
    status: Literal["completed", "approval_required", "escalation_required"]
    routing_confidence: float | None = None
    reason: str | None = None


class SupervisorInput(TypedDict):
    task: str


class TaskAssignment(TypedDict):
    worker: str
    task: str


class SubtaskResult(TaskAssignment):
    result: WorkerResult


class SupervisorResult(TypedDict):
    assignments: list[TaskAssignment]
    subtasks: list[SubtaskResult]
    outcome: SupervisorOutcome


class _Assignment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    worker: str = Field(min_length=1)
    task: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class _RoutingPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    assignments: list[_Assignment]
    confidence: float = Field(ge=0, le=1, strict=True)
    reason: str = ""


class _SupervisorState(SupervisorInput, SupervisorResult, total=False):
    routing_confidence: float


def supervisor_route(
    model: BaseChatModel,
    workers: Mapping[str, WorkerSpec],
    *,
    min_confidence: float = 0.7,
    max_subtasks: int = 4,
) -> CompiledStateGraph[_SupervisorState, None, SupervisorInput, SupervisorResult]:
    """Build a supervisor that validates a routing plan and dispatches one worker at a time."""
    if not 0 <= min_confidence <= 1:
        raise ValueError("The minimum routing confidence must be between zero and one.")
    if type(max_subtasks) is not int or max_subtasks < 1:
        raise ValueError("The subtask limit must be a positive integer.")

    registered = dict(workers)
    planner = model.with_structured_output(_RoutingPlan, include_raw=True) if registered else None
    catalog = json.dumps({name: spec.description for name, spec in registered.items()}, ensure_ascii=False)
    instructions = SystemMessage(
        "Plan work for the supplied task. Use only the exact worker names in the catalog. "
        f"Return at most {max_subtasks} assignments in execution order. "
        "Make each assignment self-contained because workers will see only their own task. "
        "Keep dependent steps together in one assignment. Report your confidence in the plan from 0 to 1. "
        "If the task lacks information or no worker fits, return an empty plan and a short reason. "
        f"Worker catalog: {catalog}"
    )

    def route(state: _SupervisorState, config: RunnableConfig) -> Command[Literal["delegate", "__end__"]]:
        task = state.get("task")
        if not isinstance(task, str) or not task.strip():
            raise ValueError("A supervisor task must be nonempty text.")

        if planner is None:
            return _escalate_routing("No workers are registered.")

        response = planner.invoke([instructions, HumanMessage(task)], config=config)
        plan = response["parsed"]
        if response["parsing_error"] is not None or not isinstance(plan, _RoutingPlan):
            return _escalate_routing("The model returned an invalid routing plan.")

        reason = _routing_issue(plan, registered, min_confidence, max_subtasks)
        if reason is not None:
            return _escalate_routing(reason, confidence=plan.confidence)

        assignments = [TaskAssignment(worker=item.worker, task=item.task) for item in plan.assignments]
        return Command(
            update={"assignments": assignments, "routing_confidence": plan.confidence, "subtasks": []},
            goto="delegate",
        )

    def delegate(state: _SupervisorState) -> Command[Literal["delegate", "__end__"]]:
        assignments = state["assignments"]
        assignment = assignments[len(state["subtasks"])]
        worker_name = assignment["worker"]
        # The worker inherits tracing context and applies its own graph configuration.
        result = registered[worker_name].agent.invoke({"task": assignment["task"]})
        subtask = SubtaskResult(**assignment, result=result)
        subtasks = [*state["subtasks"], subtask]

        confidence = state["routing_confidence"]
        worker_outcome = result["outcome"]
        if worker_outcome.status == "approval_required":
            outcome = SupervisorOutcome("approval_required", confidence, f"Worker {worker_name!r} requested approval.")
        elif worker_outcome.status == "blocked":
            reason = worker_outcome.reason or f"Worker {worker_name!r} could not finish its subtask."
            outcome = SupervisorOutcome("escalation_required", confidence, reason)
        elif len(subtasks) < len(assignments):
            return Command(update={"subtasks": subtasks}, goto="delegate")
        else:
            outcome = SupervisorOutcome("completed", confidence)
        return Command(update={"subtasks": subtasks, "outcome": outcome}, goto=END)

    graph = StateGraph(_SupervisorState, input_schema=SupervisorInput, output_schema=SupervisorResult)
    graph.add_node("route", route)
    graph.add_node("delegate", delegate)
    graph.add_edge(START, "route")
    return graph.compile().with_config({"recursion_limit": max_subtasks + 3})


def _routing_issue(
    plan: _RoutingPlan, workers: Mapping[str, WorkerSpec], min_confidence: float, max_subtasks: int
) -> str | None:
    if plan.confidence < min_confidence:
        return plan.reason.strip() or "The routing confidence is below the minimum."
    if not plan.assignments:
        return plan.reason.strip() or "The model proposed no worker assignments."
    if len(plan.assignments) > max_subtasks:
        return "The routing plan exceeds the subtask limit."
    if any(assignment.worker not in workers for assignment in plan.assignments):
        return "The routing plan contains an unregistered worker."
    return None


def _escalate_routing(reason: str, *, confidence: float | None = None) -> Command[Literal["__end__"]]:
    outcome = SupervisorOutcome("escalation_required", confidence, reason)
    return Command(update={"assignments": [], "subtasks": [], "outcome": outcome}, goto=END)
