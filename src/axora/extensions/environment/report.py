from __future__ import annotations

import platform
from dataclasses import replace
from pathlib import Path
from collections.abc import Callable

from axora.extensions.environment.detector import detect_system, find_axora_root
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


def _build_checks(
    profile, docker, compose
) -> tuple[PrerequisiteCheck, ...]:

    checks: list[PrerequisiteCheck] = []

    if platform.system() == "Linux":
        checks.append(
            PrerequisiteCheck("os_supported", Status.OK, f"{profile.os_name} {profile.os_version}".strip())
        )
    else:
        os_name = profile.os_name.lower()
        if "windows" in os_name:
            remediation = (
                "Windows n'est pas encore pris en charge par le bootstrapper. "
                "Procédure : installez Docker Desktop avec WSL2, puis exécutez "
                "le parcours depuis un terminal WSL2 Linux ou attendez la prise "
                "en charge Windows (test d'installation dédié requis)."
            )
        elif "darwin" in os_name:
            remediation = (
                "macOS n'est pas encore pris en charge par le bootstrapper. "
                "Procédure : utilisez une machine Linux ou attendez la prise en "
                "charge macOS (test d'installation dédié requis)."
            )
        else:
            remediation = (
                "Seule une installation sur Linux est prise en charge dans "
                "cette version ; les autres plateformes seront annoncées "
                "uniquement après un test d'installation dédié."
            )
        checks.append(
            PrerequisiteCheck(
                "os_supported",
                Status.BLOCKED,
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
            "Installez Docker Engine puis relancez. L'installation native sans "
            "Docker et les bases externes ne sont pas prises en charge dans "
            "cette version : elles seront annoncées uniquement après un test "
            "d'installation dédié."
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

    lines += [
        "",
        "Mode lecture seule : aucune ressource n'a été créée ni modifiée.",
        f"Verdict      : {'compatible' if report.compatible else 'incompatible'}",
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
