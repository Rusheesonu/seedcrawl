"""Run the API and the workers in one container.

    python -m seedcrawl.serve

Applies the schema once (it is idempotent), then starts uvicorn on $PORT and
the worker supervisor (seedcrawl/worker.py) as child processes. SIGTERM and
SIGINT are forwarded to both. If either child exits on its own, the other is
stopped and this process exits non-zero so the host restarts the container.

Exits with status 2 before starting anything if ANTHROPIC_API_KEY or DATABASE_URL is missing.

Environment: PORT (default 8000), WORKERS (default 2), CONCURRENCY (default 4).
"""

import logging
import os
import signal
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from typing import Protocol

from seedcrawl import db
from seedcrawl.config import Settings
from seedcrawl.worker import SHUTDOWN_GRACE_SECONDS

logger = logging.getLogger(__name__)

DEFAULT_PORT = 8000
DEFAULT_WORKERS = 2
DEFAULT_CONCURRENCY = 4
POLL_SECONDS = 0.5
# The worker supervisor needs up to its own grace period to drain; leave it a margin.
STOP_GRACE_SECONDS = SHUTDOWN_GRACE_SECONDS + 15.0


class Child(Protocol):
    def poll(self) -> int | None: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...


def _positive_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name, "")
    if not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        raise SystemExit(f"{name} must be an integer, got {raw!r}") from None
    if value < 1:
        raise SystemExit(f"{name} must be at least 1, got {value}")
    return value


def build_commands(env: Mapping[str, str]) -> dict[str, list[str]]:
    port = _positive_int(env, "PORT", DEFAULT_PORT)
    workers = _positive_int(env, "WORKERS", DEFAULT_WORKERS)
    concurrency = _positive_int(env, "CONCURRENCY", DEFAULT_CONCURRENCY)
    python = sys.executable
    return {
        "api": [
            python, "-m", "uvicorn", "--factory", "seedcrawl.api:create_app",
            "--host", "0.0.0.0", "--port", str(port),
        ],
        "worker": [
            python, "-m", "seedcrawl.worker",
            "--workers", str(workers), "--concurrency", str(concurrency),
        ],
    }  # fmt: skip


def watch(
    children: Mapping[str, Child],
    stop_requested: Sequence[bool] | None = None,
    *,
    sleep=time.sleep,
    clock=time.monotonic,
    grace: float = STOP_GRACE_SECONDS,
) -> int:
    """Wait until a child exits or a stop is requested, then stop the rest.

    `stop_requested` is a one-element list that a signal handler sets to True.
    Returns 0 after a requested stop and 1 when a child died by itself.
    """
    stop = stop_requested if stop_requested is not None else [False]
    died = None
    while not stop[0] and died is None:
        died = next((name for name, child in children.items() if child.poll() is not None), None)
        if died is None:
            sleep(POLL_SECONDS)
    if died is not None:
        logger.error("%s exited with status %s, stopping", died, children[died].poll())
    _stop_all(children, sleep, clock, grace)
    return 1 if died is not None else 0


def _stop_all(children: Mapping[str, Child], sleep, clock, grace: float) -> None:
    for child in children.values():
        if child.poll() is None:
            child.terminate()
    deadline = clock() + grace
    while clock() < deadline and any(c.poll() is None for c in children.values()):
        sleep(POLL_SECONDS)
    for child in children.values():
        if child.poll() is None:
            child.kill()


def check_settings(settings: Settings) -> None:
    missing = []
    if settings.anthropic_api_key is None:
        missing.append("ANTHROPIC_API_KEY")
    if "database_url" not in settings.model_fields_set:
        missing.append("DATABASE_URL")
    if missing:
        print(f"missing required environment: {', '.join(missing)}", file=sys.stderr)
        raise SystemExit(2)


def start_all(commands: Mapping[str, list[str]]) -> dict[str, subprocess.Popen]:
    children: dict[str, subprocess.Popen] = {}
    try:
        for name, command in commands.items():
            children[name] = subprocess.Popen(command)
    except Exception:
        for child in children.values():
            child.terminate()
        raise
    return children


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    stop = [False]

    def request_stop(signum, frame):
        stop[0] = True

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    settings = Settings()
    check_settings(settings)
    commands = build_commands(os.environ)
    with db.connect(settings.database_url) as conn:
        db.apply_schema(conn)
    if stop[0]:
        sys.exit(0)
    sys.exit(watch(start_all(commands), stop))


if __name__ == "__main__":
    main()
