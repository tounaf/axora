from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from axora.tools.interface import ToolResult

_STATE_DIR_CANDIDATES = (
    Path.home() / ".config" / "axora" / "installations",
)
_SECRET_KEY_PARTS = ("password", "secret", "token", "key", "credential")


def _sanitize_state(state: dict[str, Any]) -> dict[str, Any]:
    """Return install state without any credential-like value."""
    safe: dict[str, Any] = {}
    for key, value in state.items():
        lowered = key.lower()
        if any(part in lowered for part in _SECRET_KEY_PARTS):
            continue
        if isinstance(value, dict):
            safe[key] = _sanitize_state(value)
        elif isinstance(value, list):
            safe[key] = [
                _sanitize_state(item) if isinstance(item, dict) else item
                for item in value
            ]
        else:
            safe[key] = value
    return safe


def _load_install_states() -> list[dict[str, Any]]:
    states: list[dict[str, Any]] = []
    for directory in _STATE_DIR_CANDIDATES:
        if not directory.is_dir():
            continue
        for state_file in sorted(directory.glob("*.json")):
            try:
                state = json.loads(state_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(state, dict):
                entry = _sanitize_state(state)
                entry["state_file"] = state_file.name
                states.append(entry)
    return states


class InstallationStatusTool:
    """Read-only agent tool exposing the Axora installation diagnostic.

    Lets the agent explain prerequisite failures, the install plan and the
    recorded progress of previous runs — without ever exposing secrets.
    """

    @property
    def name(self) -> str:
        return "installation_status"

    @property
    def description(self) -> str:
        return (
            "Diagnose the Axora installation: host prerequisites (OS, Docker, Compose, "
            "project), blocking issues with remediation hints, the pending install "
            "plan, and progress recorded by previous install runs. Read-only; use it "
            "when the user asks why an installation failed or what remains to do."
        )

    @property
    def parameters_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "detail": {
                    "type": "string",
                    "enum": ["summary", "full"],
                    "description": "Level of detail: 'summary' (default) or 'full' including every check.",
                },
            },
            "required": [],
        }

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        from axora.extensions.environment.planner import build_install_plan
        from axora.extensions.environment.report import build_environment_report

        try:
            report = build_environment_report()
        except Exception as exc:  # noqa: BLE001 - diagnostic must degrade gracefully
            return ToolResult(
                status="error",
                error_code="ENVIRONMENT_SCAN_FAILED",
                message=f"L'inventaire de l'environnement a échoué : {exc}",
            )

        detail = arguments.get("detail", "summary")
        checks = [
            {
                "name": check.name,
                "status": check.status.value,
                "detail": check.detail,
                "remediation": check.remediation,
            }
            for check in report.checks
        ]
        if detail == "summary":
            checks = [check for check in checks if check["status"] != "ok"] or checks[:3]

        plan = build_install_plan(report)
        blocking = [check for check in checks if check["status"] == "blocked"]
        warnings = [check for check in checks if check["status"] == "warning"]

        if report.docker_path_ready:
            guidance = (
                "Axora est installable via le profil démo Docker : lancez "
                "`axora install --demo` pour démarrer l'installation guidée."
            )
        elif report.native_ready:
            guidance = (
                "Axora est installable sans Docker via le profil natif : "
                "lancez `axora install --native` (venv Python + SQLite, "
                "scripts de lancement générés)."
            )
        else:
            guidance = (
                "Des prérequis bloquent l'installation. Corrigez les points "
                "« blocked » ci-dessous (procédures indiquées dans "
                "remediation), puis relancez `axora install --check` pour "
                "revérifier."
            )

        return ToolResult(
            status="success",
            data={
                "compatible": report.compatible,
                "docker_path_ready": report.docker_path_ready,
                "native_ready": report.native_ready,
                "os": f"{report.profile.os_name} {report.profile.os_version}".strip(),
                "checks": checks,
                "blocking_count": len(blocking),
                "warning_count": len(warnings),
                "install_plan": {
                    "profile": plan.profile_name,
                    "actions": [
                        {
                            "description": action.description,
                            "requires_authorization": action.requires_authorization,
                        }
                        for action in plan.actions
                    ],
                    "risks": [
                        {"severity": risk.severity, "description": risk.description}
                        for risk in plan.risks
                    ],
                },
                "previous_runs": _load_install_states(),
                "guidance": guidance,
            },
            metadata={"read_only": True},
        )
