"""Route a task to specialist workers in a LangGraph workflow."""

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Annotated, Any, Literal
from uuid import UUID

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import SystemMessage, ToolCall, messages_from_dict
from langchain_core.runnables import Runnable, RunnableConfig
from langchain_groq import ChatGroq
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from typing_extensions import TypedDict

from foreman.agent_memory import AgentMemory, _MEMORY_GUIDANCE, _task_message
from foreman.events import _emit_event, _worker_events
from foreman.llm import _GROQ_GPT_OSS_MODELS
from foreman.worker import WorkerInput, WorkerOutcome, WorkerResult, _WorkerResume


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


class TaskAssignment(TypedDict):
    worker: str
    task: str


class SubtaskResult(TaskAssignment):
    result: WorkerResult


class SupervisorResult(TypedDict):
    assignments: list[TaskAssignment]
    subtasks: list[SubtaskResult]
    outcome: SupervisorOutcome


class _SupervisorResume(TypedDict):
    result: SupervisorResult
    approved_calls: tuple[ToolCall, ...]


class SupervisorInput(TypedDict, total=False):
    task: str
    task_id: UUID
    resume: _SupervisorResume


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
    routing_confidence: float | None
    paused_worker: _WorkerResume | None


def supervisor_route(
    model: BaseChatModel,
    workers: Mapping[str, WorkerSpec],
    *,
    min_confidence: float = 0.7,
    max_subtasks: int = 4,
    memory: AgentMemory | None = None,
) -> CompiledStateGraph[_SupervisorState, None, SupervisorInput, SupervisorResult]:
    """Build a supervisor that validates a routing plan and dispatches one worker at a time."""
    if not 0 <= min_confidence <= 1:
        raise ValueError("The minimum routing confidence must be between zero and one.")
    if type(max_subtasks) is not int or max_subtasks < 1:
        raise ValueError("The subtask limit must be a positive integer.")

    registered = dict(workers)
    planner = None
    if registered:
        if isinstance(model, ChatGroq) and model.model_name in _GROQ_GPT_OSS_MODELS:
            planner = model.with_structured_output(_RoutingPlan, method="json_schema", strict=True, include_raw=True)
        else:
            planner = model.with_structured_output(_RoutingPlan, include_raw=True)
    catalog = json.dumps({name: spec.description for name, spec in registered.items()}, ensure_ascii=False)
    instructions = SystemMessage(
        "Plan work for the supplied task. Use only the exact worker names in the catalog. "
        f"Return at most {max_subtasks} assignments in execution order. "
        "Make each assignment self-contained because workers will see only their own task. "
        "Keep dependent steps together in one assignment. Report your confidence in the plan from 0 to 1. "
        "If the task lacks information or no worker fits, return an empty plan and a short reason. "
        f"Worker catalog: {catalog}"
        + (f"\n{_MEMORY_GUIDANCE}" if memory is not None else "")
    )

    def route(state: _SupervisorState, config: RunnableConfig) -> Command[Literal["delegate", "__end__"]]:
        resume = state.get("resume")
        if resume is not None:
            saved = resume["result"]
            assignments, subtasks = saved["assignments"], saved["subtasks"]
            attempted = [TaskAssignment(worker=item["worker"], task=item["task"]) for item in subtasks]
            if (
                saved["outcome"].status != "approval_required"
                or not 0 < len(subtasks) <= len(assignments) <= max_subtasks
                or attempted != assignments[:len(subtasks)]
                or any(item["worker"] not in registered for item in assignments[len(subtasks) - 1:])
            ):
                raise ValueError("The paused supervisor plan cannot be resumed.")
            return Command(
                update={
                    "assignments": assignments,
                    "subtasks": subtasks[:-1],
                    "routing_confidence": saved["outcome"].routing_confidence,
                    "paused_worker": _WorkerResume(
                        messages=subtasks[-1]["result"]["messages"], approved_calls=resume["approved_calls"]
                    ),
                },
                goto="delegate",
            )

        task = state.get("task")
        if not isinstance(task, str) or not task.strip():
            raise ValueError("A supervisor task must be nonempty text.")

        _emit_event("supervisor.routing")
        if planner is None:
            return _escalate_routing("No workers are registered.")

        references = memory.recall(task, task_id=state.get("task_id")) if memory is not None else []
        response = planner.invoke([instructions, _task_message(task, references)], config=config)
        plan = response["parsed"]
        if response["parsing_error"] is not None or not isinstance(plan, _RoutingPlan):
            return _escalate_routing("The model returned an invalid routing plan.")

        reason = _routing_issue(plan, registered, min_confidence, max_subtasks)
        if reason is not None:
            return _escalate_routing(reason, confidence=plan.confidence)

        assignments = [TaskAssignment(worker=item.worker, task=item.task) for item in plan.assignments]
        _emit_event("supervisor.planned", workers=[item["worker"] for item in assignments])
        return Command(
            update={"assignments": assignments, "routing_confidence": plan.confidence, "subtasks": []},
            goto="delegate",
        )

    def delegate(state: _SupervisorState) -> Command[Literal["delegate", "__end__"]]:
        assignments = state["assignments"]
        step = len(state["subtasks"])
        assignment = assignments[step]
        worker_name = assignment["worker"]
        task_id = state.get("task_id")
        # The worker inherits tracing context and applies its own graph configuration.
        paused_worker = state.get("paused_worker")
        worker_input = WorkerInput(task=assignment["task"])
        if paused_worker is not None:
            worker_input = WorkerInput(resume=paused_worker)
        with _worker_events(worker_name):
            if memory is not None and paused_worker is None:
                references = memory.recall(assignment["task"], task_id=task_id)
                if references:
                    worker_input["memory_references"] = references
            result = registered[worker_name].agent.invoke(worker_input)
            worker_outcome = result["outcome"]
            _emit_event("worker.finished", status=worker_outcome.status, output=worker_outcome.output)
            if (
                memory is not None and task_id is not None
                and worker_outcome.status == "completed" and worker_outcome.output
            ):
                memory.remember(task_id=task_id, step=step, worker=worker_name, output=worker_outcome.output)
        subtask = SubtaskResult(**assignment, result=result)
        subtasks = [*state["subtasks"], subtask]

        confidence = state["routing_confidence"]
        if worker_outcome.status == "approval_required":
            outcome = SupervisorOutcome("approval_required", confidence, f"Worker {worker_name!r} requested approval.")
        elif worker_outcome.status == "blocked":
            reason = worker_outcome.reason or f"Worker {worker_name!r} could not finish its subtask."
            outcome = SupervisorOutcome("escalation_required", confidence, reason)
        elif len(subtasks) < len(assignments):
            return Command(update={"subtasks": subtasks, "paused_worker": None}, goto="delegate")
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


def _serialize_result(result: SupervisorResult) -> dict[str, Any]:
    subtasks = []
    for subtask in result["subtasks"]:
        worker_result = subtask["result"]
        outcome = asdict(worker_result["outcome"])
        outcome["pending_tool_calls"] = list(outcome["pending_tool_calls"])
        messages = [
            {"type": message.type, "data": message.model_dump(mode="json")}
            for message in worker_result["messages"]
        ]
        subtasks.append({**subtask, "result": {"outcome": outcome, "messages": messages}})
    return {
        "assignments": result["assignments"],
        "outcome": asdict(result["outcome"]),
        "subtasks": subtasks,
    }


def _restore_result(payload: dict[str, Any]) -> SupervisorResult:
    subtasks = []
    for subtask in payload["subtasks"]:
        worker_result = subtask["result"]
        outcome = worker_result["outcome"]
        subtasks.append(SubtaskResult(
            worker=subtask["worker"],
            task=subtask["task"],
            result=WorkerResult(
                messages=messages_from_dict(worker_result["messages"]),
                outcome=WorkerOutcome(**{**outcome, "pending_tool_calls": tuple(outcome["pending_tool_calls"])}),
            ),
        ))
    return SupervisorResult(
        assignments=payload["assignments"], subtasks=subtasks, outcome=SupervisorOutcome(**payload["outcome"])
    )
