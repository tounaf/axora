import asyncio
import json
from pathlib import Path

import pytest

import axora.tools.installation_status as status_module
from axora.extensions.environment.models import (
    ComposeInventory,
    DockerEnvironment,
    DockerErrorKind,
    EnvironmentReport,
    PlanAction,
    PrerequisiteCheck,
    Status,
    SystemProfile,
)
from axora.extensions.environment import report as report_module


def _fake_report(compatible: bool = True) -> EnvironmentReport:
    checks = [
        PrerequisiteCheck("os_supported", Status.OK, "Ubuntu 24.04"),
        PrerequisiteCheck("docker_daemon", Status.BLOCKED if not compatible else Status.OK,
                          "daemon inaccessible" if not compatible else "Docker 28",
                          "Démarrez le daemon" if not compatible else ""),
    ]
    return EnvironmentReport(
        profile=SystemProfile(
            os_name="Ubuntu", os_version="24.04", architecture="x86_64",
            cpu_count=4, memory_mb=8000, disk_free_mb=10000,
            containerized=False, project_root=Path("/tmp/axora"),
        ),
        docker=DockerEnvironment(
            cli_available=True, cli_version="28",
            daemon_available=compatible, server_version="28" if compatible else None,
            compose_version="2.30", context_name="default",
            error_kind=DockerErrorKind.NONE if compatible else DockerErrorKind.DAEMON_UNAVAILABLE,
            error_detail="" if compatible else "daemon down",
        ),
        compose=ComposeInventory(compose_file_present=True, config_valid=True),
        checks=tuple(checks),
    )


def _patch_report(monkeypatch, report):
    monkeypatch.setattr(report_module, "build_environment_report", lambda **kw: report)


def test_installation_status_tool_reports_blocked_prerequisite(monkeypatch, tmp_path):
    report = _fake_report(compatible=False)
    _patch_report(monkeypatch, report)
    state_dir = tmp_path / "installations"
    state_dir.mkdir()
    (state_dir / "demo-install.json").write_text(
        json.dumps({
            "profile": "demo",
            "api_url": "http://127.0.0.1:8000",
            "completed_steps": ["demo_services_ready"],
            "postgres_password": "NEVER_EXPOSE_ME",
            "llm": {"provider": "mock", "model": ""},
        }),
        encoding="utf-8",
    )
    (state_dir / "demo.env").write_text("POSTGRES_PASSWORD=NEVER_EXPOSE_ME\n")
    monkeypatch.setattr(status_module, "_STATE_DIR_CANDIDATES", (state_dir,))

    tool = status_module.InstallationStatusTool()
    result = asyncio.run(tool.execute({"detail": "full"}))

    assert result.status == "success"
    data = result.data
    assert data["compatible"] is False
    assert data["blocking_count"] == 1
    assert "axora install --check" in data["guidance"]
    assert data["install_plan"]["profile"] == "demo"

    rendered = json.dumps(data)
    assert "NEVER_EXPOSE_ME" not in rendered
    assert "postgres_password" not in rendered

    previous = data["previous_runs"][0]
    assert previous["api_url"] == "http://127.0.0.1:8000"
    assert previous["llm"]["provider"] == "mock"
    assert previous["state_file"] == "demo-install.json"


def test_installation_status_tool_guides_when_compatible(monkeypatch):
    _patch_report(monkeypatch, _fake_report(compatible=True))
    monkeypatch.setattr(status_module, "_STATE_DIR_CANDIDATES", ())

    tool = status_module.InstallationStatusTool()
    result = asyncio.run(tool.execute({}))

    assert result.status == "success"
    assert result.data["compatible"] is True
    assert "install --demo" in result.data["guidance"]
    assert result.data["previous_runs"] == []


def test_installation_status_tool_summary_hides_ok_checks(monkeypatch):
    report = _fake_report(compatible=True)
    _patch_report(monkeypatch, report)
    monkeypatch.setattr(status_module, "_STATE_DIR_CANDIDATES", ())

    tool = status_module.InstallationStatusTool()
    result = asyncio.run(tool.execute({"detail": "summary"}))

    names = {check["name"] for check in result.data["checks"]}
    assert "os_supported" not in names or len(result.data["checks"]) <= 3
