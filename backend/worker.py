"""Celery subscriber entry point for Vercel Queues."""

from foreman.deployment import celery_app as app

__all__ = ["app"]
