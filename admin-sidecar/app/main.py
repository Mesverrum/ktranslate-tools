"""
Pull-mode admin sidecar.

Polls the same git repo the sidecar lives in (its bind-mount /workspace
is the host's checkout), reconciles HEAD against the last-applied SHA,
and signals affected pollers. CI is responsible for rendering the
poller configs and compose snippet; the sidecar only consumes them.

A small FastAPI server stays up for /healthz and /status so ops can
spot a stuck reconciler at a glance. No write endpoints — admins
author changes via the Grafana Business Forms dashboard that commits
to git, CI renders the outputs, sidecar pulls and applies.
"""
import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

from .git_sync import GitConfig, SyncStatus, configure_auth, sync_once
from .operations import OperationError


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
)
log = logging.getLogger("ktranslate-admin")

WORKSPACE = Path(os.environ.get("WORKSPACE", "/workspace"))
POLL_INTERVAL = int(os.environ.get("GIT_POLL_INTERVAL", "60"))

_status = SyncStatus()
_git_config: GitConfig | None = None


async def _poll_loop() -> None:
    if _git_config is None:
        log.error("GitConfig not initialized; sidecar will idle.")
        return
    log.info(
        "reconciler starting: branch=%s interval=%ds workspace=%s",
        _git_config.branch, POLL_INTERVAL, WORKSPACE,
    )
    while True:
        try:
            await asyncio.to_thread(sync_once, _git_config, WORKSPACE, _status)
        except OperationError as exc:
            log.error("sync error: %s", exc)
        except Exception:
            # Already logged inside sync_once; we only sleep + retry.
            pass
        await asyncio.sleep(POLL_INTERVAL)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _git_config
    _git_config = GitConfig.from_env()
    configure_auth(_git_config.token)
    task = asyncio.create_task(_poll_loop())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(
    title="ktranslate-tools admin (pull mode)",
    description=(
        "Reconciles this repo's git remote against the local checkout and "
        "signals affected pollers. Read-only /healthz and /status — no "
        "inbound write endpoints."
    ),
    version="0.3.0",
    lifespan=lifespan,
)


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/status")
def status() -> dict:
    return {
        "branch": _git_config.branch if _git_config else None,
        "poll_interval_sec": POLL_INTERVAL,
        "last_attempt_at": _status.last_attempt_at.isoformat() if _status.last_attempt_at else None,
        "last_success_at": _status.last_success_at.isoformat() if _status.last_success_at else None,
        "last_applied_sha": _status.last_applied_sha,
        "last_error": _status.last_error,
        "last_changed_groups": _status.last_changed_groups,
        "total_attempts": _status.total_attempts,
        "total_failures": _status.total_failures,
    }
