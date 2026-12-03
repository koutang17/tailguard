"""Standard ASGI entrypoint for Docker, Render and Railway deployments."""

from __future__ import annotations

from src.api.app import create_app

app = create_app()
