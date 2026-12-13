"""LangGraph worker for a single delegated task."""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, cast

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    SystemMessage,
    ToolCall,
    ToolMessage,
)
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command
from typing_extensions import TypedDict

from foreman.agent_memory import _MEMORY_GUIDANCE, _task_message
from foreman.events import _emit_event
from foreman.tools import ToolSpec


@dataclass(frozen=True, slots=True)
class WorkerOutcome:
    status: Literal["completed", "approval_required", "blocked"]
    output: str | None = None
    reason: str | None = None
    pending_tool_calls: tuple[ToolCall, ...] = ()


class _WorkerResume(TypedDict):
    messages: list[AnyMessage]
    approved_calls: tuple[ToolCall, ...]


class WorkerInput(TypedDict, total=False):
    task: str
    original_task: str
    memory_references: list[str]
    resume: _WorkerResume


class WorkerResult(TypedDict):
    messages: list[AnyMessage]
    outcome: WorkerOutcome


class _WorkerState(WorkerInput, total=False):
    messages: list[AnyMessage]
    outcome: WorkerOutcome


def worker_agent(
    model: BaseChatModel,
    tools: Mapping[str, ToolSpec],
    *,
    instructions: str = "Complete the assigned task. Use tools when needed and state any uncertainties.",
    max_tool_calls: int = 8,
) -> CompiledStateGraph[_WorkerState, None, WorkerInput, WorkerResult]:
    """Build a reusable worker that invokes registered tools subject to their approval flags."""
    if type(max_tool_calls) is not int or max_tool_calls < 0:
        raise ValueError("The worker tool call limit must be a nonnegative integer.")

    registered = dict(tools)
    chat = model.bind_tools([spec.tool for spec in registered.values()]) if registered else model

    def ask_model(
        state: _WorkerState, config: RunnableConfig
    ) -> Command[Literal["tools", "__end__"]]:
        messages = state.get("messages")
        if messages is None:
            resume = state.get("resume")
            if resume is not None:
                saved = resume["messages"]
                if not saved or not isinstance(saved[-1], AIMessage):
                    raise ValueError("The paused worker must end with a tool request.")
                paused = _decide(saved[-1], saved[:-1], registered, max_tool_calls)
                if (
                    paused is None
                    or paused.status != "approval_required"
                    or json.dumps(paused.pending_tool_calls, sort_keys=True)
                    != json.dumps(resume["approved_calls"], sort_keys=True)
                ):
                    raise ValueError("The saved tool batch no longer matches its approval.")
                return Command(update={"messages": saved}, goto="tools")
            task = state.get("task")
            if not isinstance(task, str) or not task.strip():
                raise ValueError("A worker task must be nonempty text.")
            references = state.get("memory_references", [])
            system = f"{instructions}\n{_MEMORY_GUIDANCE}" if references else instructions
            messages = [
                SystemMessage(system),
                _task_message(task, references, original_task=state.get("original_task")),
            ]

        reply = chat.invoke(messages, config=config)
        if not isinstance(reply, AIMessage):
            raise TypeError("The worker model must return an AIMessage.")

        outcome = _decide(reply, messages, registered, max_tool_calls)
        transcript = [*messages, reply]
        if outcome is None:
            return Command(update={"messages": transcript}, goto="tools")
        return Command(update={"messages": transcript, "outcome": outcome}, goto=END)

    def run_tools(state: _WorkerState, config: RunnableConfig) -> dict[str, list[AnyMessage]]:
        messages = state["messages"]
        reply = cast(AIMessage, messages[-1])
        results: list[ToolMessage] = []
        for call in reply.tool_calls:
            _emit_event("tool.started", tool=call["name"], call_id=call["id"])
            try:
                result = registered[call["name"]].tool.invoke({**call, "type": "tool_call"}, config=config)
                if not isinstance(result, ToolMessage) or result.tool_call_id != call["id"]:
                    raise TypeError(f"Tool {call['name']!r} must return a result for its own call ID.")
            except Exception:
                _emit_event("tool.finished", tool=call["name"], call_id=call["id"], status="error")
                raise
            _emit_event("tool.finished", tool=call["name"], call_id=call["id"], status=result.status)
            results.append(result)
        return {"messages": [*messages, *results]}

    graph = StateGraph(_WorkerState, input_schema=WorkerInput, output_schema=WorkerResult)
    graph.add_node("model", ask_model)
    graph.add_node("tools", run_tools)
    graph.add_edge(START, "model")
    graph.add_edge("tools", "model")
    return graph.compile().with_config({"recursion_limit": 2 * max_tool_calls + 3})


def _decide(
    reply: AIMessage,
    messages: Sequence[AnyMessage],
    tools: Mapping[str, ToolSpec],
    max_tool_calls: int,
) -> WorkerOutcome | None:
    if reply.invalid_tool_calls:
        return WorkerOutcome("blocked", reason="The model returned a malformed tool call.")

    calls = reply.tool_calls
    if not calls:
        if reply.text.strip():
            return WorkerOutcome("completed", output=reply.text)
        return WorkerOutcome("blocked", reason="The model returned no answer.")

    call_ids = {call["id"] for call in calls}
    used_ids = {message.tool_call_id for message in messages if isinstance(message, ToolMessage)}
    if (
        any(not call_id or not call_id.strip() for call_id in call_ids)
        or len(call_ids) != len(calls)
        or not call_ids.isdisjoint(used_ids)
    ):
        return WorkerOutcome("blocked", reason="Tool calls must have unique, nonempty IDs.")
    if any(call["name"] not in tools for call in calls):
        return WorkerOutcome("blocked", reason="The model requested an unregistered tool.")
    if len(used_ids) + len(calls) > max_tool_calls:
        return WorkerOutcome("blocked", reason="The worker reached its tool call limit.")

    gated_calls = tuple(call for call in calls if tools[call["name"]].requires_approval)
    if gated_calls:
        return WorkerOutcome("approval_required", pending_tool_calls=gated_calls)
    return None
