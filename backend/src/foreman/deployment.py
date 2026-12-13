"""Shared supervisor and process entry points for a hosted Foreman instance."""

import os

from foreman.agent_memory import agent_memory
from foreman.llm import llm_client
from foreman.supervisor import WorkerSpec, supervisor_route
from foreman.tools import tool_registry
from foreman.worker import worker_agent


database_url = os.environ["DATABASE_URL"]
memory = agent_memory(database_url)
model = llm_client(timeout=30)
capabilities = {
    "summarizer": "Condense supplied material into key points, decisions, and action items.",
    "researcher": "Synthesize supplied sources, distinguish evidence from claims, and identify unanswered questions.",
    "analyst": "Interpret supplied data, compare options, and explain trade-offs, calculations, and assumptions.",
    "planner": "Turn goals into ordered steps with priorities, dependencies, and practical next actions.",
    "writer": "Draft clear messages, reports, and documents for the requested audience.",
    "engineer": "Design solutions, diagnose supplied code, and write code examples and tests.",
    "reviewer": "Check a draft or plan for errors, omissions, and unsupported claims, and suggest specific corrections.",
}
tools = tool_registry()
workers = {
    name: WorkerSpec(
        worker_agent(
            model,
            tools,
            instructions=(
                f"{capability} Deliver your assigned contribution to the user's request. "
                "Use supplied facts and relevant earlier work. State any assumptions that affect the result."
            ),
        ),
        capability,
    )
    for name, capability in capabilities.items()
}
supervisor = supervisor_route(model, workers, memory=memory)
