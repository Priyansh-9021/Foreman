"""FastAPI entry point for Vercel."""

import sys
from pathlib import Path

# The function runs from the deployed source tree without an editable install.
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from foreman.deployment import app, celery_app

__all__ = ["app", "celery_app"]
