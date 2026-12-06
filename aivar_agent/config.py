"""Centralized configuration for the AIVAR coding agent."""

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(encoding="utf-8-sig")

BASE_DIR = Path(__file__).resolve().parent.parent
WORKSPACE_DIR = (BASE_DIR / "workspace").resolve()
WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)

TRACES_DIR = BASE_DIR / "traces"
TRACES_DIR.mkdir(parents=True, exist_ok=True)

STATIC_DIR = BASE_DIR / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)

EVAL_RESULTS_DIR = BASE_DIR / "evals" / "results"

MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-3.5-flash",
]

MAX_HISTORY_TURNS = 40
FAILOVER_PASSES = 2
FAILOVER_COOLDOWN_SEC = 10
MAX_OUTPUT_CHARS = 8000

COMMAND_DENYLIST = [
    r"\.\.",
    r"\.env",
    r"rm\s+-rf",
    r"\bsudo\b",
    r"\bcurl\b|\bwget\b|\bInvoke-WebRequest\b",
]


def get_server_port() -> int | None:
    """Returns the configured server port from AIVAR_PORT or PORT, if set."""
    raw = os.getenv("AIVAR_PORT") or os.getenv("PORT")
    if not raw:
        return None
    try:
        port = int(raw)
        return port if 1 <= port <= 65535 else None
    except ValueError:
        return None


def build_allowed_origins(host_header: str | None = None) -> list[str]:
    """Builds allowed localhost CORS origins from env port and/or the validated Host header."""
    origins: list[str] = []
    port = get_server_port()
    if port is not None:
        for hostname in ("127.0.0.1", "localhost", "[::1]"):
            origins.append(f"http://{hostname}:{port}")
    if host_header:
        host_only = host_header.strip()
        if host_only:
            for scheme in ("http", "https"):
                candidate = f"{scheme}://{host_only}"
                if candidate not in origins:
                    origins.append(candidate)
    return origins


def get_exec_mode() -> str:
    """Returns command execution mode ('local' or 'docker')."""
    mode = (os.getenv("AIVAR_EXEC_MODE") or "local").strip().lower()
    return mode if mode in {"local", "docker"} else "local"


DOCKER_IMAGE = os.getenv("AIVAR_DOCKER_IMAGE", "python:3.11-slim")
DOCKER_MEMORY = os.getenv("AIVAR_DOCKER_MEMORY", "512m")
DOCKER_CPUS = os.getenv("AIVAR_DOCKER_CPUS", "1")
COMMAND_TIMEOUT = int(os.getenv("AIVAR_COMMAND_TIMEOUT", "60"))
