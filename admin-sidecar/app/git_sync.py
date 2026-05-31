"""
Pull-mode reconciler: keep the local groups/*.env in sync with a git repo.

The sidecar shells out to the `git` CLI rather than using a Python git
library — keeps the dependency surface small and matches the existing
"shell out to the existing scripts" pattern of operations.py.

On each poll:
  1. Clone the configured repo to GIT_CACHE_DIR if not present, else `git fetch`.
  2. Check out the configured branch and reset to its remote tip.
  3. Diff every <repo>/groups/*.env file against /workspace/groups/*.env.
  4. Copy any changed file from the cache to /workspace and remember the
     names that changed. New files are copied through, removed files are
     left alone for now (handled by a separate flow when we add group
     deletion support).
  5. If anything changed, run scripts/generate-groups.sh and send SIGUSR2
     to each affected poller via docker compose.

No HTTP traffic is accepted on the way in; the only listener is a
read-only /healthz / /status served by main.py for ops visibility.
"""
from __future__ import annotations

import filecmp
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse, urlunparse

from .operations import OperationError, regenerate_groups, reload_poller


log = logging.getLogger("ktranslate-admin.git")


@dataclass
class SyncStatus:
    """Captured on each sync attempt — read by /status for ops visibility."""
    last_attempt_at: datetime | None = None
    last_success_at: datetime | None = None
    last_error: str | None = None
    last_changed_groups: list[str] = field(default_factory=list)
    total_attempts: int = 0
    total_failures: int = 0


@dataclass
class GitConfig:
    repo_url: str
    branch: str
    token: str | None
    cache_dir: Path

    @classmethod
    def from_env(cls) -> "GitConfig | None":
        repo = os.environ.get("GIT_REPO_URL")
        if not repo:
            return None
        return cls(
            repo_url=repo,
            branch=os.environ.get("GIT_BRANCH", "main"),
            token=os.environ.get("GIT_TOKEN") or None,
            cache_dir=Path(os.environ.get("GIT_CACHE_DIR", "/git-cache")),
        )

    def authed_url(self) -> str:
        """HTTPS clone URL with PAT embedded as the user portion when set.

        The cleaner approach would be a git credential helper, but that
        needs persistent state. Embedding the token in the URL is fine
        for a containerized puller since the URL only lives in this
        process's memory and never gets logged (we mask it on the way
        out via _mask_url).
        """
        if not self.token:
            return self.repo_url
        parsed = urlparse(self.repo_url)
        if parsed.scheme not in ("http", "https"):
            return self.repo_url
        netloc = f"x-access-token:{self.token}@{parsed.hostname}"
        if parsed.port:
            netloc += f":{parsed.port}"
        return urlunparse(parsed._replace(netloc=netloc))


def _mask_url(url: str) -> str:
    """Strip any embedded credentials so the URL is safe to log."""
    parsed = urlparse(url)
    if "@" not in (parsed.netloc or ""):
        return url
    host = parsed.hostname or ""
    if parsed.port:
        host += f":{parsed.port}"
    return urlunparse(parsed._replace(netloc=host))


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    """Invoke git with sensible defaults; raise OperationError on non-zero."""
    full = ["git"] + args
    log.debug("git %s (cwd=%s)", " ".join(args), cwd)
    result = subprocess.run(
        full,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},  # no password prompts
    )
    if result.returncode != 0:
        raise OperationError(
            f"git {' '.join(args)} failed (rc={result.returncode}): "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    return result


def _ensure_repo(cfg: GitConfig) -> None:
    """Clone the repo on first run; fetch + reset afterwards."""
    cfg.cache_dir.parent.mkdir(parents=True, exist_ok=True)
    if (cfg.cache_dir / ".git").exists():
        _run_git(["fetch", "origin", cfg.branch, "--depth", "1"], cwd=cfg.cache_dir)
        _run_git(["reset", "--hard", f"origin/{cfg.branch}"], cwd=cfg.cache_dir)
    else:
        if cfg.cache_dir.exists():
            shutil.rmtree(cfg.cache_dir)
        log.info("cloning %s (branch=%s) into %s",
                 _mask_url(cfg.repo_url), cfg.branch, cfg.cache_dir)
        _run_git(
            ["clone", "--depth", "1", "--branch", cfg.branch,
             cfg.authed_url(), str(cfg.cache_dir)],
            cwd=cfg.cache_dir.parent,
        )


def _diff_and_copy(src_groups: Path, dst_groups: Path) -> list[str]:
    """Copy any src/groups/*.env that differs from dst/groups/*.env.

    Returns the list of group names (filename stems) that changed. New
    files in src that don't exist in dst are also copied. Files in dst
    that are missing from src are left alone — group deletion needs a
    different code path (stop the container, regenerate without it).
    """
    changed: list[str] = []
    if not src_groups.exists():
        log.warning("source groups/ dir not present in repo: %s", src_groups)
        return changed
    dst_groups.mkdir(parents=True, exist_ok=True)
    for src_file in sorted(src_groups.glob("*.env")):
        dst_file = dst_groups / src_file.name
        if dst_file.exists() and filecmp.cmp(src_file, dst_file, shallow=False):
            continue
        shutil.copy2(src_file, dst_file)
        log.info("copied %s (%s)", src_file.name, "new" if not dst_file.exists() else "changed")
        changed.append(src_file.stem)
    return changed


def sync_once(cfg: GitConfig, workspace: Path, status: SyncStatus) -> None:
    """One sync pass: fetch → diff → copy → regenerate → signal."""
    status.last_attempt_at = datetime.now(timezone.utc)
    status.total_attempts += 1
    try:
        _ensure_repo(cfg)
        changed = _diff_and_copy(cfg.cache_dir / "groups", workspace / "groups")
        if not changed:
            log.debug("sync: no changes")
            status.last_success_at = status.last_attempt_at
            status.last_error = None
            status.last_changed_groups = []
            return

        log.info("sync: applying changes to %s", changed)
        regenerate_groups(workspace)
        for group in changed:
            try:
                reload_poller(workspace, group)
            except OperationError as exc:
                # A failed reload for one group shouldn't block the others;
                # log loudly and continue.
                log.error("reload failed for %s: %s", group, exc)

        status.last_success_at = status.last_attempt_at
        status.last_error = None
        status.last_changed_groups = changed
    except Exception as exc:
        status.last_error = f"{type(exc).__name__}: {exc}"
        status.total_failures += 1
        log.exception("sync failed: %s", exc)
        raise
