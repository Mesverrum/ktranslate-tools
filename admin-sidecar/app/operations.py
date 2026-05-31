"""
Signal pollers via docker compose. The generator is no longer the sidecar's
job — CI renders config/*.yaml + compose-groups.generated.yaml from
groups/*.env and commits them back to the repo. The sidecar just signals
SIGUSR2 to the matching poller container after each new commit lands.
"""
from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path


log = logging.getLogger("ktranslate-admin.ops")


class OperationError(RuntimeError):
    """A shelled-out command failed; the message contains its stderr."""


def _detect_project_name() -> str | None:
    """Find the docker compose project this stack is running under.

    The sidecar invokes `docker compose ...` from inside its own container
    where the compose files live at /workspace/* — but the user's stack was
    started from a different cwd and so registered under a different
    project name. Read com.docker.compose.project from any running
    container to learn the right name.
    """
    result = subprocess.run(
        ["docker", "ps",
         "--filter", "label=com.docker.compose.project",
         "--format", '{{index .Labels "com.docker.compose.project"}}'],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        log.warning("docker ps failed during project detection: %s", result.stderr.strip())
        return None
    projects = {p.strip() for p in result.stdout.splitlines() if p.strip()}
    if len(projects) == 1:
        return next(iter(projects))
    if len(projects) > 1:
        log.warning(
            "multiple compose projects running (%s); set COMPOSE_PROJECT_NAME to disambiguate",
            ", ".join(sorted(projects)),
        )
    return None


def _compose_args(workspace: Path) -> list[str]:
    args = ["docker", "compose"]
    project = os.environ.get("COMPOSE_PROJECT_NAME") or _detect_project_name()
    if project:
        args += ["-p", project]
    args += [
        "-f", str(workspace / "compose-base.yaml"),
        "-f", str(workspace / "compose-groups.generated.yaml"),
    ]
    return args


def reload_poller(workspace: Path, group: str) -> bool:
    """Send SIGUSR2 to the matching poller so it re-reads its config.

    ktranslate's SNMP input handles SIGUSR2 as 'reload config and restart
    the main loop' (see pkg/inputs/snmp/snmp.go upstream). SIGHUP has no
    handler and falls through to the default disposition, which
    terminates the container — so don't send that one.

    Returns True if a signal was sent, False if the container wasn't
    running (e.g. first-time setup, or the group is brand-new and the
    operator hasn't run `docker compose up -d` yet). Failing to signal a
    stopped container is not an error — the new config will take effect
    when it starts.
    """
    service = f"ktranslate_snmp_{group}"
    base = _compose_args(workspace)
    log.debug("checking poller status: service=%s args=%s", service, " ".join(base))

    check = subprocess.run(
        base + ["ps", "--status", "running", "--services"],
        capture_output=True, text=True, check=False,
    )
    running = [s.strip() for s in check.stdout.splitlines() if s.strip()]

    if service not in running:
        log.warning(
            "service %s not in running set; skipping reload signal. "
            "If this is a brand-new group, run `docker compose ... up -d` "
            "to bring up the new pollers.",
            service,
        )
        return False

    result = subprocess.run(
        base + ["kill", "-s", "USR2", service],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        raise OperationError(
            f"docker compose kill failed (rc={result.returncode}):\n"
            f"stderr:\n{result.stderr}"
        )
    log.info("sent SIGUSR2 to %s", service)
    return True
