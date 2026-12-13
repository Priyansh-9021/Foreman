"""Celery subscriber entry point for Vercel Queues."""

import sys
from pathlib import Path

from kombu import Queue

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from foreman.deployment import database_url, supervisor
from foreman.queue import task_queue

app = task_queue(supervisor, database_url=database_url)
app.conf.task_queues = (Queue(app.conf.task_default_queue),)
app.set_current()
