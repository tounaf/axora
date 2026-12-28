from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Callable
from typing import Any

from axora.extensions.environment.models import AxoraResource, DockerEnvironment, DockerErrorKind

CommandRunner = Callable[[list[str], float], "subprocess.CompletedProcess[bytes]"]

_DEFAULT_TIMEOUT = 15.0
_VERSION_PATTERN = re.compile(r"(\d+\.\d+\.\d+[\w.\-]*)")


def _default_runner(command: list[str], timeout: float) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        command,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _text(result: subprocess.CompletedProcess[bytes]) -> str:
    return result.stdout.decode("utf-8", errors="replace").strip()


def _stderr(result: subprocess.CompletedProcess[bytes]) -> str:
    return result.stderr.decode("utf-8", errors="replace").strip()


def _extract_version(output: str) -> str | None:
    match = _VERSION_PATTERN.search(output)
    return match.group(1) if match else (output.strip() or None)


def _classify_daemon_error(stderr: str) -> DockerErrorKind:
    lowered = stderr.lower()
    if "permission denied" in lowered or "operation not permitted" in lowered:
        return DockerErrorKind.PERMISSION_DENIED
    if (
        "cannot connect" in lowered
        or "daemon" in lowered
        or "is the docker daemon running" in lowered
        or ("no such file" in lowered and "docker.sock" in lowered)
    ):
        return DockerErrorKind.DAEMON_UNAVAILABLE
    return DockerErrorKind.UNKNOWN


def _run(
    runner: CommandRunner,
    command: list[str],
    timeout: float = _DEFAULT_TIMEOUT,
) -> subprocess.CompletedProcess[bytes] | None:
    try:
        return runner(command, timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None


def detect_docker(
    *,
    which: Callable[[str], str | None] | None = None,
    runner: CommandRunner | None = None,
) -> DockerEnvironment:
    """Inspect Docker CLI, daemon, Compose plugin and context. Read-only only."""
    resolve = which or shutil.which
    run = runner or _default_runner

    if resolve("docker") is None:
        return DockerEnvironment(
            cli_available=False,
            cli_version=None,
            daemon_available=False,
            server_version=None,
            compose_version=None,
            context_name=None,
            error_kind=DockerErrorKind.CLI_ABSENT,
            error_detail="Docker CLI introuvable dans le PATH.",
        )

    cli_version = None
    version_result = _run(run, ["docker", "--version"])
    if version_result is not None and version_result.returncode == 0:
        cli_version = _extract_version(_text(version_result))

    daemon_result = _run(run, ["docker", "info", "--format", "{{.ServerVersion}}"])
    daemon_available = (
        daemon_result is not None and daemon_result.returncode == 0
    )
    server_version = (
        _extract_version(_text(daemon_result)) if daemon_available else None
    )

    compose_version = None
    compose_error = DockerErrorKind.NONE
    compose_result = _run(run, ["docker", "compose", "version", "--short"])
    if compose_result is not None and compose_result.returncode == 0:
        compose_version = _extract_version(_text(compose_result))
    else:
        compose_error = DockerErrorKind.COMPOSE_MISSING

    context_name = None
    context_result = _run(run, ["docker", "context", "show"])
    if context_result is not None and context_result.returncode == 0:
        context_name = _text(context_result) or None

    if not daemon_available:
        detail = _stderr(daemon_result) if daemon_result is not None else ""
        error_kind = (
            _classify_daemon_error(detail)
            if detail
            else DockerErrorKind.DAEMON_UNAVAILABLE
        )
        return DockerEnvironment(
            cli_available=True,
            cli_version=cli_version,
            daemon_available=False,
            server_version=None,
            compose_version=compose_version,
            context_name=context_name,
            error_kind=error_kind,
            error_detail=detail[:500] or "Docker daemon inaccessible.",
        )

    error_kind = compose_error if compose_error != DockerErrorKind.NONE else DockerErrorKind.NONE
    error_detail = ""
    if compose_error != DockerErrorKind.NONE:
        detail = _stderr(compose_result) if compose_result is not None else ""
        error_detail = detail[:500] or "Le plugin Docker Compose est introuvable."

    return DockerEnvironment(
        cli_available=True,
        cli_version=cli_version,
        daemon_available=True,
        server_version=server_version,
        compose_version=compose_version,
        context_name=context_name,
        error_kind=error_kind,
        error_detail=error_detail,
    )


def list_axora_resources(
    *,
    runner: CommandRunner | None = None,
    timeout: float = _DEFAULT_TIMEOUT,
) -> tuple[AxoraResource, ...]:
    """List only containers and volumes belonging to the Axora project. Read-only."""
    run = runner or _default_runner
    resources: list[AxoraResource] = []

    containers = _run(
        run,
        ["docker", "ps", "--all", "--filter", "name=axora", "--format", "{{.Names}}"],
        timeout,
    )
    if containers is not None and containers.returncode == 0:
        for name in _text(containers).splitlines():
            if name.strip():
                resources.append(AxoraResource(kind="container", name=name.strip()))

    volumes = _run(
        run,
        ["docker", "volume", "ls", "--filter", "name=axora", "--format", "{{.Name}}"],
        timeout,
    )
    if volumes is not None and volumes.returncode == 0:
        for name in _text(volumes).splitlines():
            if name.strip():
                resources.append(AxoraResource(kind="volume", name=name.strip()))

    return tuple(resources)
