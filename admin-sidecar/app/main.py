"""
Pull-mode admin sidecar for KtransToGrafana's multi-credential-group layout.

The sidecar runs a background poll loop that reconciles a git repo's
groups/*.env against the local workspace, then regenerates the
KtransToGrafana configs and signals affected pollers. No inbound write
endpoints — admins author config via a Grafana Business Forms dashboard
that commits to the same git repo.

A small FastAPI server stays up for /healthz and /status so ops can
spot a stuck reconciler at a glance.
"""
import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

from .git_sync import GitConfig, SyncStatus, sync_once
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
    """Background reconciler — fetch + diff + apply on a fixed cadence."""
    if _git_config is None:
        log.error("GIT_REPO_URL not set; sidecar will idle. Configure it and restart.")
        return
    log.info(
        "reconciler starting: repo=%s branch=%s interval=%ds workspace=%s",
        _git_config.repo_url, _git_config.branch, POLL_INTERVAL, WORKSPACE,
    )
    while True:
        try:
            # sync_once is sync (subprocess heavy); run it off the event loop.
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
    task = asyncio.create_task(_poll_loop())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(
    title="ktranslate-tools admin (pull mode)",
    description=(
        "Reconciles a git repo's groups/*.env into a local KtransToGrafana "
        "checkout and signals pollers. Read-only /healthz and /status only — "
        "no inbound write endpoints."
    ),
    version="0.2.0",
    lifespan=lifespan,
)


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/status")
def status() -> dict:
    return {
        "repo_url": _git_config.repo_url if _git_config else None,
        "branch": _git_config.branch if _git_config else None,
        "poll_interval_sec": POLL_INTERVAL,
        "last_attempt_at": _status.last_attempt_at.isoformat() if _status.last_attempt_at else None,
        "last_success_at": _status.last_success_at.isoformat() if _status.last_success_at else None,
        "last_error": _status.last_error,
        "last_changed_groups": _status.last_changed_groups,
        "total_attempts": _status.total_attempts,
        "total_failures": _status.total_failures,
    }
