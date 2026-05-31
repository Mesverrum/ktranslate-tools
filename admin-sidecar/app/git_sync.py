"""
Pull-mode reconciler — keep the local checkout in sync with the remote.

The sidecar treats /workspace as an existing git working tree (the host's
checkout of this repo). Every poll cycle it does:

  1. git fetch origin <branch>
  2. git reset --hard origin/<branch>
  3. Compare the new HEAD against the last-applied SHA. For each
     config/poller-*.yaml that changed between those two SHAs, send
     SIGUSR2 to the matching poller container via docker compose.
  4. Track HEAD as last-applied.

CI is responsible for rendering config/*.yaml and compose-groups.generated.yaml
from groups/*.env via .github/workflows/render-configs.yaml. The sidecar
never runs the generator — it only consumes the rendered outputs.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .operations import OperationError, reload_poller


log = logging.getLogger("ktranslate-admin.git")


@dataclass
class SyncStatus:
    """Captured on each sync attempt — read by /status for ops visibility."""
    last_attempt_at: datetime | None = None
    last_success_at: datetime | None = None
    last_applied_sha: str | None = None
    last_error: str | None = None
    last_changed_groups: list[str] = field(default_factory=list)
    total_attempts: int = 0
    total_failures: int = 0


@dataclass
class GitConfig:
    branch: str
    token: str | None

    @classmethod
    def from_env(cls) -> "GitConfig":
        return cls(
            branch=os.environ.get("GIT_BRANCH", "main"),
            token=os.environ.get("GIT_TOKEN") or None,
        )


def configure_auth(token: str | None) -> None:
    """Inject the PAT into all github.com requests via url.insteadOf.

    Stored in /root/.gitconfig inside the container — the token is visible
    to anyone with shell access to the sidecar but never written to a
    bind-mounted host path. No-op when token is unset (public repo case).
    """
    if not token:
        return
    subprocess.run(
        ["git", "config", "--global",
         f"url.https://x-access-token:{token}@github.com/.insteadOf",
         "https://github.com/"],
        check=False,
    )


def _git(args: list[str], cwd: Path) -> str:
    """Invoke git; raise OperationError on non-zero, return stripped stdout."""
    log.debug("git %s (cwd=%s)", " ".join(args), cwd)
    result = subprocess.run(
        ["git"] + args,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    if result.returncode != 0:
        raise OperationError(
            f"git {' '.join(args)} failed (rc={result.returncode}): "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    return result.stdout.strip()


_POLLER_CONFIG_RE = re.compile(r"^config/poller-(.+)\.yaml$")


def _changed_groups(workspace: Path, from_sha: str | None, to_sha: str) -> list[str]:
    """Group names whose config/poller-*.yaml changed between two SHAs.

    First-sync case (`from_sha is None`): every group is treated as
    changed so we signal every running poller to reload. That's
    intentional — on initial container start we don't know what state
    the pollers were last running, so reloading them is safer than
    assuming they're already aligned.
    """
    if not from_sha:
        out = _git(["ls-tree", "-r", "--name-only", to_sha, "config/"], workspace)
    else:
        out = _git(["diff", "--name-only", f"{from_sha}..{to_sha}", "--", "config/"], workspace)
    groups = set()
    for line in out.splitlines():
        m = _POLLER_CONFIG_RE.match(line.strip())
        if m:
            groups.add(m.group(1))
    return sorted(groups)


def sync_once(cfg: GitConfig, workspace: Path, status: SyncStatus) -> None:
    """One reconcile pass: fetch → reset → diff → signal."""
    status.last_attempt_at = datetime.now(timezone.utc)
    status.total_attempts += 1
    try:
        if not (workspace / ".git").exists():
            raise OperationError(
                f"{workspace} is not a git checkout — bind-mount must point at "
                "the host's cloned ktranslate-tools repo"
            )

        _git(["fetch", "origin", cfg.branch], workspace)
        _git(["reset", "--hard", f"origin/{cfg.branch}"], workspace)

        head_sha = _git(["rev-parse", "HEAD"], workspace)
        if head_sha == status.last_applied_sha:
            log.debug("sync: HEAD unchanged at %s", head_sha[:8])
            status.last_success_at = status.last_attempt_at
            status.last_error = None
            status.last_changed_groups = []
            return

        changed = _changed_groups(workspace, status.last_applied_sha, head_sha)
        if changed:
            log.info(
                "HEAD %s → %s; reloading %s",
                (status.last_applied_sha or "(initial)")[:8],
                head_sha[:8],
                changed,
            )
            for group in changed:
                try:
                    reload_poller(workspace, group)
                except OperationError as exc:
                    log.error("reload failed for %s: %s", group, exc)
        else:
            log.info(
                "HEAD advanced to %s but no poller configs changed",
                head_sha[:8],
            )

        status.last_applied_sha = head_sha
        status.last_changed_groups = changed
        status.last_success_at = status.last_attempt_at
        status.last_error = None
    except Exception as exc:
        status.last_error = f"{type(exc).__name__}: {exc}"
        status.total_failures += 1
        log.exception("sync failed: %s", exc)
        raise
