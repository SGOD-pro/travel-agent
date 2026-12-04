"""AWS Lambda ASGI entrypoint for the FastAPI application."""

from __future__ import annotations

from mangum import Mangum

from functions.api.app import app

handler = Mangum(app, lifespan="off")
