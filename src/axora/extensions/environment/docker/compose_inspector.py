from __future__ import annotations

import json
from pathlib import Path

from axora.extensions.environment.docker.client import CommandRunner, _default_runner, _run, _stderr, _text
from axora.extensions.environment.models import ComposeInventory, ComposeService

_CONFIG_TIMEOUT = 30.0


def _compose_base(project_root: Path) -> list[str]:
    compose_file = project_root / "compose.yaml"
    return [
        "docker", "compose",
        "--project-directory", str(project_root),
        "--file", str(compose_file),
    ]


def _published_ports(service_config: dict) -> tuple[str, ...]:
    ports: list[str] = []
    for entry in service_config.get("ports") or []:
        if not isinstance(entry, dict):
            continue
        published = entry.get("published") or entry.get("target")
        target = entry.get("target")
        if published is None:
            continue
        host_ip = entry.get("host_ip") or ""
        prefix = f"{host_ip}:" if host_ip else ""
        ports.append(f"{prefix}{published}->{target}")
    return tuple(ports)


def _sanitize_config(config: dict) -> tuple[tuple[ComposeService, ...], tuple[str, ...]]:
    """Extract only non-sensitive fields; environment values are never copied."""
    services: list[ComposeService] = []
    for name, service_config in (config.get("services") or {}).items():
        if not isinstance(service_config, dict):
            continue
        services.append(
            ComposeService(
                name=name,
                image=service_config.get("image"),
                published_ports=_published_ports(service_config),
                profiles=tuple(service_config.get("profiles") or ()),
            )
        )
    volumes = tuple((config.get("volumes") or {}).keys())
    return tuple(services), volumes


def _compose_profiles(
    base: list[str], run: CommandRunner
) -> tuple[str, ...]:
    """List declared Compose profiles so optional services are inventoried too."""
    result = _run(run, [*base, "config", "--profiles"], _CONFIG_TIMEOUT)
    if result is None or result.returncode != 0:
        return ()
    return tuple(
        line.strip() for line in _text(result).splitlines() if line.strip()
    )


def inspect_compose(
    project_root: Path,
    *,
    runner: CommandRunner | None = None,
) -> ComposeInventory:
    """Validate the resolved Compose configuration and inventory Axora services.

    Read-only: ``docker compose config`` never mutates state. Resolved
    environment values are deliberately excluded from the inventory so secrets
    cannot leak into plans or logs.
    """
    run = runner or _default_runner
    compose_file = project_root / "compose.yaml"
    if not compose_file.is_file():
        return ComposeInventory(
            compose_file_present=False,
            config_valid=False,
            error="compose.yaml introuvable dans la racine du projet Axora.",
        )

    base = _compose_base(project_root)
    profiles = _compose_profiles(base, run)
    profile_flags = [flag for profile in profiles for flag in ("--profile", profile)]
    check = _run(run, [*base, *profile_flags, "config", "--quiet"], _CONFIG_TIMEOUT)
    if check is None or check.returncode != 0:
        detail = _stderr(check)[:500] if check is not None else ""
        return ComposeInventory(
            compose_file_present=True,
            config_valid=False,
            error=detail or "La configuration Compose ne peut pas être résolue.",
        )

    resolved = _run(
        run, [*base, *profile_flags, "config", "--format", "json"], _CONFIG_TIMEOUT
    )
    if resolved is None or resolved.returncode != 0:
        detail = _stderr(resolved)[:500] if resolved is not None else ""
        return ComposeInventory(
            compose_file_present=True,
            config_valid=False,
            error=detail or "Impossible de lire la configuration Compose résolue.",
        )

    try:
        config = json.loads(_text(resolved))
    except json.JSONDecodeError:
        return ComposeInventory(
            compose_file_present=True,
            config_valid=False,
            error="La configuration Compose résolue n'est pas du JSON valide.",
        )
    if not isinstance(config, dict):
        return ComposeInventory(
            compose_file_present=True,
            config_valid=False,
            error="La configuration Compose résolue a un format inattendu.",
        )

    services, volumes = _sanitize_config(config)
    return ComposeInventory(
        compose_file_present=True,
        config_valid=True,
        services=services,
        volumes=volumes,
    )
