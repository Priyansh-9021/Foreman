"""Shared supervisor and process entry points for a hosted Foreman instance."""

import os

from kombu import Queue

from foreman.agent_memory import agent_memory
from foreman.api import create_app
from foreman.llm import llm_client
from foreman.queue import task_queue
from foreman.supervisor import WorkerSpec, supervisor_route
from foreman.tools import tool_registry
from foreman.worker import worker_agent


database_url = os.environ["DATABASE_URL"]
memory = agent_memory(database_url)
model = llm_client(timeout=30)
summarizer = worker_agent(model, tool_registry(), instructions="Summarize the supplied text.")
supervisor = supervisor_route(
    model,
    {"summarizer": WorkerSpec(summarizer, "Summarizes supplied text.")},
    memory=memory,
)

app = create_app(database_url=database_url, supervisor=supervisor, memory_embeddings=memory.embeddings)
celery_app = task_queue(supervisor, database_url=database_url)
celery_app.conf.task_queues = (Queue(celery_app.conf.task_default_queue),)
