"""FastAPI entry point for Vercel."""

import sys
from pathlib import Path

# The function runs from the deployed source tree without an editable install.
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from foreman.api import create_app
from foreman.deployment import database_url, memory, supervisor

app = create_app(database_url=database_url, supervisor=supervisor, memory_embeddings=memory.embeddings)
