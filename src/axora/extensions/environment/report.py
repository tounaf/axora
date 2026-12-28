from __future__ import annotations

import platform
import sys
from dataclasses import replace
from pathlib import Path
from collections.abc import Callable

from axora.extensions.environment.detector import (
    detect_system,
    find_axora_root,
    find_axora_source_root,
)
from axora.setup.private_files import default_state_dir
from axora.extensions.environment.docker.client import (
    CommandRunner,
    detect_docker,
    list_axora_resources,
)
from axora.extensions.environment.docker.compose_inspector import inspect_compose
from axora.extensions.environment.models import (
    ComposeInventory,
    DockerErrorKind,
    EnvironmentReport,
    InstallPlan,
    PrerequisiteCheck,
    Status,
)

_STATUS_LABELS = {
    Status.OK: "OK",
    Status.WARNING: "ATTENTION",
    Status.BLOCKED: "BLOQUÉ",
    Status.UNKNOWN: "INCONNU",
}


def _port_in_use(port: int) -> bool:
    import socket

    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    except OSError:
        return False


def _dir_writable(path: Path) -> bool:
    """Read-only check: is the nearest existing ancestor of ``path`` writable?"""
    import os

    candidate = path
    while not candidate.exists():
        parent = candidate.parent
        if parent == candidate:
            return False
        candidate = parent
    try:
        return os.access(candidate, os.W_OK)
    except OSError:
        return False


def _native_viable(native_checks: tuple[PrerequisiteCheck, ...], containerized: bool) -> bool:
    return (
        not containerized
        and bool(native_checks)
        and all(check.status != Status.BLOCKED for check in native_checks)
    )


def _build_native_checks(profile) -> tuple[PrerequisiteCheck, ...]:
    checks: list[PrerequisiteCheck] = []

    if profile.containerized:
        checks.append(
            PrerequisiteCheck(
                "native_context",
                Status.BLOCKED,
                "Processus exécuté dans un conteneur",
                "Le profil natif est destiné à une installation sur l'hôte ; "
                "en conteneur, utilisez le mode développement (doc 1.0).",
            )
        )
        return tuple(checks)

    version = sys.version_info
    python_detail = f"Python {version.major}.{version.minor}.{version.micro}"
    if version >= (3, 12):
        checks.append(PrerequisiteCheck("native_python", Status.OK, python_detail))
    else:
        checks.append(
            PrerequisiteCheck(
                "native_python",
                Status.BLOCKED,
                python_detail,
                "Python 3.12 ou supérieur est requis pour le profil natif.",
            )
        )

    source_root = find_axora_source_root()
    if source_root is not None:
        checks.append(
            PrerequisiteCheck("native_source", Status.OK, str(source_root))
        )
    else:
        checks.append(
            PrerequisiteCheck(
                "native_source",
                Status.BLOCKED,
                "src/axora et requirements.txt introuvables",
                "Lancez la commande depuis une installation source Axora complète.",
            )
        )

    state_dir = default_state_dir()
    if _dir_writable(state_dir):
        checks.append(
            PrerequisiteCheck("native_state_dir", Status.OK, str(state_dir))
        )
    else:
        checks.append(
            PrerequisiteCheck(
                "native_state_dir",
                Status.BLOCKED,
                f"Dossier d'état non accessible en écriture : {state_dir}",
                "Vérifiez les permissions ou utilisez --state-dir vers un "
                "dossier accessible.",
            )
        )

    if profile.disk_free_mb is None:
        checks.append(
            PrerequisiteCheck("native_disk", Status.UNKNOWN, "Espace disque non mesurable")
        )
    elif profile.disk_free_mb < 100:
        checks.append(
            PrerequisiteCheck(
                "native_disk",
                Status.BLOCKED,
                f"{profile.disk_free_mb} Mo libres",
                "Moins de 100 Mo libres : libérez de l'espace avant l'installation.",
            )
        )
    elif profile.disk_free_mb < 500:
        checks.append(
            PrerequisiteCheck(
                "native_disk",
                Status.WARNING,
                f"{profile.disk_free_mb} Mo libres",
                "Moins de 500 Mo libres : l'installation et le venv peuvent être justes.",
            )
        )
    else:
        checks.append(
            PrerequisiteCheck(
                "native_disk", Status.OK, f"{profile.disk_free_mb} Mo libres"
            )
        )

    if _port_in_use(8000):
        checks.append(
            PrerequisiteCheck(
                "native_port",
                Status.WARNING,
                "Le port local 8000 est déjà utilisé",
                "Choisissez un autre port via --api-port lors de l'installation.",
            )
        )
    else:
        checks.append(
            PrerequisiteCheck("native_port", Status.OK, "Port local 8000 libre")
        )

    return tuple(checks)


def _demote_if_native(check: PrerequisiteCheck, native_ok: bool) -> PrerequisiteCheck:
    """Turn Docker-path blockers into warnings when the native profile is viable."""
    if check.status == Status.BLOCKED and native_ok:
        remediation = check.remediation
        if "--native" not in remediation:
            remediation = (
                f"{remediation} Le profil natif sans Docker reste disponible "
                "(axora install --native)."
            ).strip()
        return PrerequisiteCheck(
            check.name,
            Status.WARNING,
            check.detail,
            remediation,
        )
    return check


def _build_checks(
    profile, docker, compose
) -> tuple[PrerequisiteCheck, ...]:

    checks: list[PrerequisiteCheck] = []
    native_checks = _build_native_checks(profile)
    native_ok = _native_viable(native_checks, profile.containerized)

    if platform.system() == "Linux":
        checks.append(
            PrerequisiteCheck("os_supported", Status.OK, f"{profile.os_name} {profile.os_version}".strip())
        )
    else:
        os_name = profile.os_name.lower()
        if "windows" in os_name:
            remediation = (
                "Le profil démo Docker nécessite Linux (ou WSL2). "
                "Le profil natif sans Docker est disponible : "
                "axora install --native."
            )
            status = Status.WARNING
        elif "darwin" in os_name:
            remediation = (
                "Le profil démo Docker nécessite Linux. Le profil natif sans "
                "Docker est disponible : axora install --native (macOS non "
                "encore annoncé : test d'installation dédié requis)."
            )
            status = Status.WARNING
        else:
            remediation = (
                "Seule une installation sur Linux est prise en charge pour le "
                "profil démo ; les autres plateformes seront annoncées "
                "uniquement après un test d'installation dédié."
            )
            status = Status.BLOCKED
        checks.append(
            PrerequisiteCheck(
                "os_supported",
                status,
                f"{profile.os_name} {profile.os_version}".strip(),
                remediation,
            )
        )

    if profile.containerized:
        checks.append(
            PrerequisiteCheck(
                "execution_context",
                Status.WARNING,
                "Processus exécuté dans un conteneur",
                "Lancez le bootstrapper sur l'hôte pour contrôler le daemon Docker.",
            )
        )
    else:
        checks.append(
            PrerequisiteCheck("execution_context", Status.OK, "Exécution sur l'hôte")
        )

    if profile.project_root is not None:
        checks.append(
            PrerequisiteCheck("axora_project", Status.OK, str(profile.project_root))
        )
    else:
        checks.append(
            PrerequisiteCheck(
                "axora_project",
                Status.BLOCKED,
                "compose.yaml et Dockerfile introuvables",
                "Lancez la commande depuis une installation Axora complète.",
            )
        )

    if docker.cli_available:
        remediation = ""
    else:
        remediation = (
            "Installez Docker Engine puis relancez, ou utilisez le profil "
            "natif sans Docker : axora install --native."
        )
    checks.append(
        PrerequisiteCheck(
            "docker_cli",
            Status.OK if docker.cli_available else Status.BLOCKED,
            docker.cli_version or "Docker CLI introuvable",
            remediation,
        )
    )

    if docker.daemon_available:
        checks.append(
            PrerequisiteCheck(
                "docker_daemon",
                Status.OK,
                f"Docker {docker.server_version} (contexte : {docker.context_name or 'inconnu'})",
            )
        )
    else:
        remediation = {
            DockerErrorKind.PERMISSION_DENIED: "Vérifiez que votre utilisateur appartient au groupe docker.",
            DockerErrorKind.DAEMON_UNAVAILABLE: "Démarrez le daemon Docker puis relancez.",
            DockerErrorKind.CLI_ABSENT: "Installez Docker Engine puis relancez.",
        }.get(docker.error_kind, "Vérifiez l'installation Docker puis relancez.")
        checks.append(
            PrerequisiteCheck(
                "docker_daemon",
                Status.BLOCKED,
                docker.error_detail or "Daemon Docker inaccessible",
                remediation,
            )
        )

    if docker.compose_version:
        checks.append(
            PrerequisiteCheck("compose_plugin", Status.OK, f"Docker Compose {docker.compose_version}")
        )
    else:
        checks.append(
            PrerequisiteCheck(
                "compose_plugin",
                Status.BLOCKED,
                "Plugin Docker Compose introuvable ou non fonctionnel",
                "Installez le plugin Compose (docker compose version) puis relancez.",
            )
        )

    if compose.compose_file_present and compose.config_valid:
        checks.append(
            PrerequisiteCheck(
                "compose_config",
                Status.OK,
                f"{len(compose.services)} services, {len(compose.volumes)} volumes persistants",
            )
        )
    elif compose.compose_file_present:
        checks.append(
            PrerequisiteCheck(
                "compose_config",
                Status.WARNING,
                compose.error or "Configuration Compose non résolue",
                "Une configuration locale sera générée pendant l'installation si nécessaire.",
            )
        )
    else:
        checks.append(
            PrerequisiteCheck(
                "compose_config",
                Status.BLOCKED,
                "compose.yaml absent",
                "Restaurez le fichier compose.yaml du projet Axora.",
            )
        )

    if compose.axora_resources:
        names = ", ".join(r.name for r in compose.axora_resources)
        checks.append(
            PrerequisiteCheck(
                "existing_resources",
                Status.WARNING,
                f"Ressources Axora existantes : {names}",
                "Elles seront réutilisées ; aucune suppression automatique n'est prévue.",
            )
        )

    checks = [_demote_if_native(check, native_ok) for check in checks]
    checks.extend(native_checks)
    return tuple(checks)


def build_environment_report(
    *,
    start: Path | None = None,
    which: Callable[[str], str | None] | None = None,
    runner: CommandRunner | None = None,
) -> EnvironmentReport:
    """Collect a read-only inventory of the host and the Axora project."""
    root = find_axora_root(start)
    profile = detect_system(project_root=root)
    docker = detect_docker(which=which, runner=runner)

    if root is not None:
        compose = inspect_compose(root, runner=runner)
    else:
        compose = ComposeInventory(
            compose_file_present=False,
            config_valid=False,
            error="Racine du projet Axora introuvable.",
        )

    axora_resources = (
        list_axora_resources(runner=runner)
        if docker.daemon_available
        else ()
    )
    compose = replace(compose, axora_resources=axora_resources)

    return EnvironmentReport(
        profile=profile,
        docker=docker,
        compose=compose,
        checks=_build_checks(profile, docker, compose),
    )


def render_check_report(report: EnvironmentReport) -> str:
    lines = [
        "=" * 60,
        "   AXORA — INVENTAIRE ENVIRONNEMENT (LECTURE SEULE)",
        "=" * 60,
        f"OS            : {report.profile.os_name} {report.profile.os_version}".rstrip(),
        f"Architecture  : {report.profile.architecture}",
        (
            f"CPU / RAM     : {report.profile.cpu_count} cœurs / "
            f"{report.profile.memory_mb} Mo"
            if report.profile.memory_mb is not None
            else f"CPU          : {report.profile.cpu_count} cœurs / RAM : n/a"
        ),
        f"Disque libre  : {report.profile.disk_free_mb} Mo"
        if report.profile.disk_free_mb is not None
        else "Disque libre  : n/a",
        f"Contexte      : {'conteneur' if report.profile.containerized else 'hôte'}",
        f"Projet Axora  : {report.profile.project_root or 'introuvable'}",
        "",
        "-- Prérequis --",
    ]
    for check in report.checks:
        suffix = f" — {check.detail}" if check.detail else ""
        remediation = f" (→ {check.remediation})" if check.remediation else ""
        lines.append(
            f"[{_STATUS_LABELS[check.status]:9}] {check.name}{suffix}{remediation}"
        )

    if report.compose.services:
        lines += ["", "-- Services Compose --"]
        for service in report.compose.services:
            ports = ", ".join(service.published_ports) or "aucun port publié"
            profiles = ", ".join(service.profiles) or "par défaut"
            lines.append(f"  - {service.name} (image: {service.image or 'build local'}, ports: {ports}, profils: {profiles})")
        lines.append(f"  Volumes : {', '.join(report.compose.volumes) or 'aucun'}")

    if report.compose.axora_resources:
        lines += ["", "-- Ressources Axora existantes --"]
        for resource in report.compose.axora_resources:
            lines.append(f"  - {resource.kind} : {resource.name}")

    viable = []
    if report.docker_path_ready:
        viable.append("docker")
    if report.native_ready:
        viable.append("natif")
    if viable:
        verdict = f"compatible (profils : {', '.join(viable)})"
    else:
        verdict = "incompatible"

    lines += [
        "",
        "Mode lecture seule : aucune ressource n'a été créée ni modifiée.",
        f"Verdict      : {verdict}",
        "=" * 60,
    ]
    return "\n".join(lines)


def render_install_plan(plan: InstallPlan) -> str:
    report = plan.report
    lines = [
        render_check_report(report),
        "",
        "=" * 60,
        f"   PLAN D'INSTALLATION — profil « {plan.profile_name} »",
        "=" * 60,
        "",
        "-- Actions prévues --",
    ]
    for index, action in enumerate(plan.actions, start=1):
        marker = "🔒" if action.requires_authorization else "  "
        lines.append(f"{index}. {marker} {action.description}")
    lines.append("")
    lines.append("🔒 = nécessite une autorisation explicite du client")

    if plan.risks:
        lines += ["", "-- Risques et points d'attention --"]
        for risk in plan.risks:
            lines.append(f"  [{risk.severity.upper()}] {risk.description}")
    else:
        lines += ["", "-- Risques et points d'attention --", "  Aucun risque détecté."]

    lines += [
        "",
        "-- Autorisations requises --",
    ]
    for authorization in plan.authorizations_required:
        lines.append(f"  - {authorization}")

    lines += [
        "",
        "Mode plan : ce document est en lecture seule.",
        "Aucune action n'a été exécutée et aucune ressource n'a été créée.",
        "=" * 60,
    ]
    return "\n".join(lines)
