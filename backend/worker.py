"""Celery subscriber entry point for Vercel Queues."""

from main import celery_app as app

__all__ = ["app"]
