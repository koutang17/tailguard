#!/bin/sh
set -e

exec uvicorn src.api.asgi:app --host 0.0.0.0 --port "${PORT:-8000}"
