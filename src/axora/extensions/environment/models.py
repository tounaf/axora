from __future__ import annotations

import enum
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path


class Status(str, enum.Enum):
    OK = "ok"
    WARNING = "warning"
    BLOCKED = "blocked"
    UNKNOWN = "unknown"


class DockerErrorKind(str, enum.Enum):
    NONE = "none"
    CLI_ABSENT = "cli_absent"
    DAEMON_UNAVAILABLE = "daemon_unavailable"
    PERMISSION_DENIED = "permission_denied"
    COMPOSE_MISSING = "compose_missing"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class PrerequisiteCheck:
    name: str
    status: Status
    detail: str
    remediation: str = ""


@dataclass(frozen=True)
class SystemProfile:
    os_name: str
    os_version: str
    architecture: str
    cpu_count: int
    memory_mb: int | None
    disk_free_mb: int | None
    containerized: bool
    project_root: Path | None


@dataclass(frozen=True)
class DockerEnvironment:
    cli_available: bool
    cli_version: str | None
    daemon_available: bool
    server_version: str | None
    compose_version: str | None
    context_name: str | None
    error_kind: DockerErrorKind
    error_detail: str


@dataclass(frozen=True)
class AxoraResource:
    kind: str  # "container" or "volume"
    name: str


@dataclass(frozen=True)
class ComposeService:
    name: str
    image: str | None
    published_ports: tuple[str, ...]
    profiles: tuple[str, ...]


@dataclass(frozen=True)
class ComposeInventory:
    compose_file_present: bool
    config_valid: bool
    services: tuple[ComposeService, ...] = field(default_factory=tuple)
    volumes: tuple[str, ...] = field(default_factory=tuple)
    error: str | None = None
    axora_resources: tuple[AxoraResource, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class PlanAction:
    id: str
    description: str
    requires_authorization: bool
    reversible: bool


@dataclass(frozen=True)
class Risk:
    description: str
    severity: str  # "info", "warning" or "critical"


@dataclass(frozen=True)
class EnvironmentReport:
    profile: SystemProfile
    docker: DockerEnvironment
    compose: ComposeInventory
    checks: tuple[PrerequisiteCheck, ...]
    generated_at: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc)
    )

    @property
    def compatible(self) -> bool:
        return all(check.status != Status.BLOCKED for check in self.checks)

    @property
    def docker_path_ready(self) -> bool:
        """True when the Docker Compose profile has every prerequisite OK.

        Docker-path checks demoted to WARNING (because the native profile is
        viable) must not count as ready: WARNING is not OK.
        """
        required_ok = {
            "os_supported",
            "docker_cli",
            "docker_daemon",
            "compose_plugin",
            "axora_project",
        }
        required_not_blocked = {"compose_config"}
        ok = all(
            check.status == Status.OK
            for check in self.checks
            if check.name in required_ok
        )
        not_blocked = all(
            check.status != Status.BLOCKED
            for check in self.checks
            if check.name in required_not_blocked
        )
        return ok and not_blocked

    @property
    def native_ready(self) -> bool:
        """True when the native (no-Docker) profile has no blocking prerequisite."""
        if self.profile.containerized:
            return False
        native_checks = [
            check for check in self.checks if check.name.startswith("native_")
        ]
        return bool(native_checks) and all(
            check.status != Status.BLOCKED for check in native_checks
        )


@dataclass(frozen=True)
class InstallPlan:
    report: EnvironmentReport
    profile_name: str
    actions: tuple[PlanAction, ...]
    risks: tuple[Risk, ...]
    authorizations_required: tuple[str, ...]
    read_only: bool = True
