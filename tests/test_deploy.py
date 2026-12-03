"""Offline smoke tests for the deployment entrypoint and container manifests."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
DEPLOY_FILES = (
    "requirements.txt",
    "src/api/asgi.py",
    "Dockerfile",
    ".dockerignore",
    "render.yaml",
    "Procfile",
    "start.sh",
)
RUNTIME_REQUIREMENTS = [
    "fastapi>=0.115,<1.0",
    "httpx>=0.27,<1.0",
    "pydantic>=2.7,<3.0",
    "python-dotenv>=1.0,<2.0",
    "uvicorn>=0.30,<1.0",
]
API_ROUTES = {
    "/api/backtests/walk-forward",
    "/api/health",
    "/api/pools",
    "/api/pools/{pool_address}",
    "/api/risk/quote",
}


def _read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def test_asgi_module_imports_without_credentials() -> None:
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"COINGECKO_API_KEY", "COINGECKO_PRO_API_KEY"}
    }
    env["DATA_MODE"] = "fixture"
    env["TAILGUARD_DISABLE_DOTENV"] = "1"
    env["PYTHONPATH"] = str(ROOT)
    result = subprocess.run(
        [sys.executable, "-B", "-c", "import src.api.asgi as module; print(bool(module.app))"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("True")


def test_asgi_app_serves_fixture_entrypoints_and_openapi() -> None:
    from src.api import asgi

    with TestClient(asgi.app) as client:
        index = client.get("/")
        assert index.status_code == 200
        assert "Data by Coingecko API" in index.text

        health = client.get("/api/health")
        assert health.status_code == 200
        payload = health.json()
        assert payload["mode"] == "fixture"
        assert payload["key_configured"] is False

        openapi = client.get("/openapi.json")
        assert openapi.status_code == 200
        assert set(openapi.json()["paths"]) == API_ROUTES


def test_requirements_match_runtime_dependencies() -> None:
    lines = [
        line.strip()
        for line in _read("requirements.txt").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert lines == RUNTIME_REQUIREMENTS


def test_dockerignore_blocks_secrets_and_internal_files() -> None:
    lines = {line.strip() for line in _read(".dockerignore").splitlines() if line.strip()}
    for entry in (
        ".env",
        ".env.*",
        ".git",
        ".venv",
        ".collab",
        "tests",
        "__pycache__",
        "*.pyc",
        ".pytest_cache",
        "*.bundle",
        "*.log",
    ):
        assert entry in lines
    assert "!.env.example" in lines


def test_dockerfile_runs_non_root_and_honours_port() -> None:
    text = _read("Dockerfile")
    assert "FROM python:3.12-slim" in text
    assert "DATA_MODE=fixture" in text
    assert re.search(r"^USER\s+appuser\s*$", text, re.MULTILINE)
    assert 'CMD ["./start.sh"]' in text
    entrypoint = _read("start.sh")
    assert "${PORT:-8000}" in entrypoint
    assert "uvicorn src.api.asgi:app" in entrypoint


def test_render_blueprint_keeps_api_key_out_of_source() -> None:
    text = _read("render.yaml")
    assert "name: tailguard" in text
    assert "runtime: docker" in text
    assert "healthCheckPath: /api/health" in text
    assert re.search(r"key:\s*COINGECKO_API_KEY\s*\n\s*sync:\s*false", text)
    assert "value: live" in text


def test_deploy_files_contain_no_secrets_or_personal_email() -> None:
    key_like = re.compile(r"CG-[A-Za-z0-9]{24,}")
    email_like = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
    for name in DEPLOY_FILES:
        text = _read(name)
        assert key_like.search(text) is None, name
        assert email_like.search(text) is None, name
