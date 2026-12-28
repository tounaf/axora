from __future__ import annotations

import socket

from axora.extensions.environment.models import (
    EnvironmentReport,
    InstallPlan,
    PlanAction,
    Risk,
)


def _port_in_use(port: int, connect=socket.create_connection) -> bool:
    try:
        with connect(("127.0.0.1", port), timeout=0.3):
            return True
    except OSError:
        return False


def _demo_actions() -> tuple[PlanAction, ...]:
    return (
        PlanAction(
            id="verify-environment",
            description="Vérifier les prérequis (OS, Docker, Compose, projet Axora) en lecture seule.",
            requires_authorization=False,
            reversible=True,
        ),
        PlanAction(
            id="prepare-local-config",
            description="Générer une configuration locale (.env) avec des secrets aléatoires, permissions 0600.",
            requires_authorization=True,
            reversible=True,
        ),
        PlanAction(
            id="start-demo-services",
            description="Démarrer les services PostgreSQL et API Axora via Docker Compose (profil démo).",
            requires_authorization=True,
            reversible=True,
        ),
        PlanAction(
            id="wait-api-readiness",
            description="Attendre la disponibilité réelle de l'API et de la base via /health/ready.",
            requires_authorization=False,
            reversible=True,
        ),
        PlanAction(
            id="verify-installation",
            description="Vérifier le modèle sémantique et produire le rapport final sans secrets.",
            requires_authorization=False,
            reversible=True,
        ),
    )


def _mysql_actions() -> tuple[PlanAction, ...]:
    return (
        PlanAction(
            id="prepare-mysql-environment",
            description="Démarrer le service MySQL 8.4 dédié et préparer son état local protégé.",
            requires_authorization=True,
            reversible=True,
        ),
        PlanAction(
            id="import-sql-dump",
            description="Importer le dump SQL fourni dans une base MySQL neuve (exécuté en root dans le conteneur).",
            requires_authorization=True,
            reversible=False,
        ),
        PlanAction(
            id="generate-manifest",
            description="Générer le manifeste sémantique YAML à partir du schéma importé.",
            requires_authorization=False,
            reversible=True,
        ),
        PlanAction(
            id="start-mysql-api",
            description="Démarrer l'API Axora adossée à MySQL et vérifier sa disponibilité.",
            requires_authorization=True,
            reversible=True,
        ),
    )


def _native_actions() -> tuple[PlanAction, ...]:
    return (
        PlanAction(
            id="verify-native-prereqs",
            description="Vérifier les prérequis natifs (Python, disque, dossier d'état, port) en lecture seule.",
            requires_authorization=False,
            reversible=True,
        ),
        PlanAction(
            id="prepare-state-dir",
            description="Créer le dossier d'installation local protégé (état, configuration, base SQLite).",
            requires_authorization=True,
            reversible=True,
        ),
        PlanAction(
            id="create-venv",
            description="Créer un environnement virtuel Python isolé et y installer les dépendances Axora.",
            requires_authorization=True,
            reversible=True,
        ),
        PlanAction(
            id="write-config",
            description="Générer la configuration locale (DATABASE_URL SQLite, modèle sémantique) avec permissions privées.",
            requires_authorization=True,
            reversible=True,
        ),
        PlanAction(
            id="apply-schema",
            description="Appliquer le schéma du manifeste sémantique sur la base SQLite (approbation explicite si base existante).",
            requires_authorization=True,
            reversible=False,
        ),
        PlanAction(
            id="write-launchers",
            description="Générer les scripts de lancement axora-api et axora-chat adaptés à l'OS.",
            requires_authorization=True,
            reversible=True,
        ),
        PlanAction(
            id="configure-llm",
            description="Configurer le fournisseur LLM choisi (clé saisie localement, jamais affichée).",
            requires_authorization=False,
            reversible=True,
        ),
        PlanAction(
            id="verify-installation",
            description="Revérifier le schéma et produire le rapport final avec les instructions de lancement.",
            requires_authorization=False,
            reversible=True,
        ),
    )


def _collect_risks(report: EnvironmentReport) -> tuple[Risk, ...]:
    risks: list[Risk] = []

    if report.compose.axora_resources:
        names = ", ".join(
            f"{resource.kind}:{resource.name}" for resource in report.compose.axora_resources
        )
        risks.append(
            Risk(
                description=(
                    f"Des ressources Axora existent déjà ({names}). Elles seront "
                    "réutilisées ; aucune suppression automatique n'est prévue."
                ),
                severity="warning",
            )
        )

    for service in report.compose.services:
        for binding in service.published_ports:
            published = binding.split(":", 1)[-1].split("->", 1)[0]
            if not published.isdigit():
                continue
            port = int(published)
            if _port_in_use(port):
                risks.append(
                    Risk(
                        description=(
                            f"Le port local {port} (service {service.name}) est déjà "
                            "utilisé ; le démarrage Compose peut échouer."
                        ),
                        severity="warning",
                    )
                )

    if report.profile.containerized:
        risks.append(
            Risk(
                description=(
                    "Axora tourne dans un conteneur : le bootstrapper doit être lancé "
                    "sur l'hôte pour contrôler Docker."
                ),
                severity="warning",
            )
        )

    return tuple(risks)


def _collect_native_risks(report: EnvironmentReport) -> tuple[Risk, ...]:
    risks: list[Risk] = []
    for check in report.checks:
        if check.name.startswith("native_") and check.status == "warning":
            risks.append(Risk(description=check.detail, severity="warning"))
    if report.profile.containerized:
        risks.append(
            Risk(
                description=(
                    "Axora tourne dans un conteneur : le profil natif est "
                    "destiné à l'hôte."
                ),
                severity="critical",
            )
        )
    return tuple(risks)


def build_install_plan(
    report: EnvironmentReport,
    *,
    mysql_profile: bool = False,
    native_profile: bool = False,
) -> InstallPlan:
    """Build an explicit, read-only installation plan. No mutation is performed."""
    if native_profile:
        actions = list(_native_actions())
    else:
        actions = list(_demo_actions())
        if mysql_profile:
            actions.extend(_mysql_actions())

    return InstallPlan(
        report=report,
        profile_name="native" if native_profile else ("mysql" if mysql_profile else "demo"),
        actions=tuple(actions),
        risks=(
            _collect_native_risks(report)
            if native_profile
            else _collect_risks(report)
        ),
        authorizations_required=tuple(
            action.description for action in actions if action.requires_authorization
        ),
        read_only=True,
    )
