import argparse
import json
import subprocess
from pathlib import Path

import pytest

from axora.cli import run_install
from axora.extensions.environment import detector
from axora.extensions.environment.docker import client as docker_client
from axora.extensions.environment.docker import compose_inspector
from axora.extensions.environment.models import (
    ComposeInventory,
    DockerEnvironment,
    DockerErrorKind,
    EnvironmentReport,
    PrerequisiteCheck,
    Status,
    SystemProfile,
)
from axora.extensions.environment.planner import build_install_plan
from axora.extensions.environment import report as report_module


def _completed(command, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(
        args=command,
        returncode=returncode,
        stdout=stdout.encode("utf-8"),
        stderr=stderr.encode("utf-8"),
    )


def _docker_runner(command, timeout):
    """Fake a fully working Docker environment (CLI, daemon, Compose, context)."""
    joined = " ".join(command)
    if command[:2] == ["docker", "--version"]:
        return _completed(command, 0, "Docker version 27.3.1, build abc123")
    if "docker info" in joined:
        return _completed(command, 0, "27.3.1")
    if "compose version" in joined:
        return _completed(command, 0, "2.29.7")
    if "context show" in joined:
        return _completed(command, 0, "default")
    if "docker ps" in joined:
        return _completed(command, 0, "axora_api\naxora_db\n")
    if "volume ls" in joined:
        return _completed(command, 0, "axora_axora-postgres-data\n")
    return _completed(command, 0, "")


def _profile(tmp_path: Path, containerized: bool = False) -> SystemProfile:
    return SystemProfile(
        os_name="Ubuntu",
        os_version="24.04",
        architecture="x86_64",
        cpu_count=8,
        memory_mb=32768,
        disk_free_mb=102400,
        containerized=containerized,
        project_root=tmp_path,
    )


def _docker_env(**overrides) -> DockerEnvironment:
    base = dict(
        cli_available=True,
        cli_version="27.3.1",
        daemon_available=True,
        server_version="27.3.1",
        compose_version="2.29.7",
        context_name="default",
        error_kind=DockerErrorKind.NONE,
        error_detail="",
    )
    base.update(overrides)
    return DockerEnvironment(**base)


def _compose_inventory(**overrides) -> ComposeInventory:
    base = dict(
        compose_file_present=True,
        config_valid=True,
        services=(),
        volumes=(),
        error=None,
        axora_resources=(),
    )
    base.update(overrides)
    return ComposeInventory(**base)


def _report(tmp_path: Path, **overrides) -> EnvironmentReport:
    parts = {
        "profile": _profile(tmp_path),
        "docker": _docker_env(),
        "compose": _compose_inventory(),
        "checks": (),
    }
    parts.update(overrides)
    return EnvironmentReport(**parts)


# --- detector ---


def test_find_axora_root_locates_project(tmp_path):
    (tmp_path / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    (tmp_path / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    nested = tmp_path / "a" / "b"
    nested.mkdir(parents=True)

    assert detector.find_axora_root(nested) == tmp_path


def test_find_axora_root_returns_none_outside_project(tmp_path):
    assert detector.find_axora_root(tmp_path) is None


def test_detect_system_reports_containerized_context(monkeypatch):
    monkeypatch.setattr(detector, "_is_containerized", lambda: True)
    monkeypatch.setattr(detector, "find_axora_root", lambda: None)

    profile = detector.detect_system()

    assert profile.containerized is True
    assert profile.project_root is None


# --- docker client ---


def test_detect_docker_cli_absent():
    env = docker_client.detect_docker(which=lambda name: None)

    assert env.cli_available is False
    assert env.error_kind == DockerErrorKind.CLI_ABSENT


def test_detect_docker_daemon_unavailable():
    def runner(command, timeout):
        if "docker info" in " ".join(command):
            return _completed(
                command,
                1,
                "",
                "Cannot connect to the Docker daemon at unix:///var/run/docker.sock",
            )
        return _completed(command, 0, "27.3.1" if "version" in command else "")

    env = docker_client.detect_docker(which=lambda name: "/usr/bin/docker", runner=runner)

    assert env.cli_available is True
    assert env.daemon_available is False
    assert env.error_kind == DockerErrorKind.DAEMON_UNAVAILABLE


def test_detect_docker_permission_denied():
    def runner(command, timeout):
        if "docker info" in " ".join(command):
            return _completed(command, 1, "", "permission denied while trying to connect")
        return _completed(command, 0, "27.3.1")

    env = docker_client.detect_docker(which=lambda name: "/usr/bin/docker", runner=runner)

    assert env.daemon_available is False
    assert env.error_kind == DockerErrorKind.PERMISSION_DENIED


def test_detect_docker_compatible_environment():
    env = docker_client.detect_docker(
        which=lambda name: "/usr/bin/docker", runner=_docker_runner
    )

    assert env.cli_available is True
    assert env.daemon_available is True
    assert env.server_version == "27.3.1"
    assert env.compose_version == "2.29.7"
    assert env.context_name == "default"
    assert env.error_kind == DockerErrorKind.NONE


def test_detect_docker_compose_plugin_missing():
    def runner(command, timeout):
        if "compose version" in " ".join(command):
            return _completed(command, 1, "", "docker: 'compose' is not a docker command")
        return _docker_runner(command, timeout)

    env = docker_client.detect_docker(
        which=lambda name: "/usr/bin/docker", runner=runner
    )

    assert env.daemon_available is True
    assert env.compose_version is None
    assert env.error_kind == DockerErrorKind.COMPOSE_MISSING


def test_list_axora_resources_scoped_to_axora():
    resources = docker_client.list_axora_resources(runner=_docker_runner)

    assert {r.kind for r in resources} == {"container", "volume"}
    assert all("axora" in r.name for r in resources)


# --- compose inspector ---


def _compose_json() -> str:
    return json.dumps(
        {
            "name": "axora",
            "services": {
                "api": {
                    "image": "axora:local",
                    "environment": {"DATABASE_URL": "postgresql://u:SUPERSECRET@db:5432/x"},
                    "ports": [
                        {
                            "mode": "ingress",
                            "target": 8000,
                            "published": "8000",
                            "protocol": "tcp",
                        }
                    ],
                    "profiles": [],
                },
                "db": {
                    "image": "postgres:17-alpine",
                    "environment": {"POSTGRES_PASSWORD": "SUPERSECRET"},
                    "ports": [
                        {
                            "mode": "ingress",
                            "host_ip": "127.0.0.1",
                            "target": 5432,
                            "published": "5432",
                            "protocol": "tcp",
                        }
                    ],
                    "profiles": [],
                },
            },
            "volumes": {"axora-postgres-data": {"name": "axora_axora-postgres-data"}},
        }
    )


def test_inspect_compose_extracts_services_without_secrets(tmp_path):
    (tmp_path / "compose.yaml").write_text("services: {}\n", encoding="utf-8")

    def runner(command, timeout):
        joined = " ".join(command)
        if "config --quiet" in joined:
            return _completed(command, 0, "")
        if "config --format json" in joined:
            return _completed(command, 0, _compose_json())
        return _completed(command, 1, "", "unexpected command")

    inventory = compose_inspector.inspect_compose(tmp_path, runner=runner)

    assert inventory.compose_file_present is True
    assert inventory.config_valid is True
    assert {s.name for s in inventory.services} == {"api", "db"}
    assert inventory.volumes == ("axora-postgres-data",)
    assert "SUPERSECRET" not in repr(inventory)
    api = next(s for s in inventory.services if s.name == "api")
    assert api.published_ports == ("8000->8000",)
    db = next(s for s in inventory.services if s.name == "db")
    assert db.published_ports == ("127.0.0.1:5432->5432",)


def test_inspect_compose_missing_file(tmp_path):
    inventory = compose_inspector.inspect_compose(tmp_path, runner=_docker_runner)

    assert inventory.compose_file_present is False
    assert inventory.config_valid is False


def test_inspect_compose_invalid_config_reports_error(tmp_path):
    (tmp_path / "compose.yaml").write_text("services: {}\n", encoding="utf-8")

    def runner(command, timeout):
        return _completed(command, 1, "", "required variable POSTGRES_PASSWORD is missing")

    inventory = compose_inspector.inspect_compose(tmp_path, runner=runner)

    assert inventory.compose_file_present is True
    assert inventory.config_valid is False
    assert "POSTGRES_PASSWORD" in inventory.error


# --- planner ---


def test_build_install_plan_is_read_only_and_requires_authorizations(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "axora.extensions.environment.planner._port_in_use", lambda port: False
    )
    report = _report(tmp_path)

    plan = build_install_plan(report)

    assert plan.read_only is True
    assert plan.profile_name == "demo"
    assert plan.actions
    assert all(action.reversible for action in plan.actions if action.id != "import-sql-dump")
    assert plan.authorizations_required
    assert any("Compose" in action.description for action in plan.actions)


def test_build_install_plan_mysql_profile_adds_import_actions(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "axora.extensions.environment.planner._port_in_use", lambda port: False
    )
    plan = build_install_plan(_report(tmp_path), mysql_profile=True)

    assert plan.profile_name == "mysql"
    action_ids = {action.id for action in plan.actions}
    assert {"import-sql-dump", "generate-manifest"} <= action_ids
    assert any(not action.reversible for action in plan.actions)


def test_build_install_plan_reports_existing_resources_and_busy_ports(
    tmp_path, monkeypatch
):
    from axora.extensions.environment.models import AxoraResource, ComposeService

    monkeypatch.setattr(
        "axora.extensions.environment.planner._port_in_use", lambda port: port == 8000
    )
    report = _report(
        tmp_path,
        compose=_compose_inventory(
            services=(
                ComposeService(
                    name="api",
                    image="axora:local",
                    published_ports=("8000->8000",),
                    profiles=(),
                ),
            ),
            axora_resources=(AxoraResource(kind="container", name="axora_api"),),
        ),
    )

    plan = build_install_plan(report)

    assert any("axora_api" in risk.description for risk in plan.risks)
    assert any("8000" in risk.description for risk in plan.risks)


# --- report orchestration ---


def _mock_native_checks(monkeypatch, checks=()):
    """Isolate Docker-path assertions from the real native-profile checks."""
    monkeypatch.setattr(
        report_module, "_build_native_checks", lambda profile: tuple(checks)
    )


def test_build_environment_report_marks_blocked_checks(tmp_path, monkeypatch):
    monkeypatch.setattr(report_module, "find_axora_root", lambda start=None: tmp_path)
    monkeypatch.setattr(
        report_module,
        "detect_system",
        lambda project_root=None: _profile(tmp_path),
    )
    _mock_native_checks(monkeypatch)
    monkeypatch.setattr(
        report_module,
        "detect_docker",
        lambda **kwargs: _docker_env(
            daemon_available=False,
            server_version=None,
            error_kind=DockerErrorKind.DAEMON_UNAVAILABLE,
            error_detail="Cannot connect to the Docker daemon",
        ),
    )
    monkeypatch.setattr(
        report_module,
        "inspect_compose",
        lambda root, runner=None: _compose_inventory(),
    )
    monkeypatch.setattr(
        report_module, "list_axora_resources", lambda runner=None: ()
    )

    report = report_module.build_environment_report()

    assert report.compatible is False
    assert report.docker_path_ready is False
    assert report.native_ready is False
    statuses = {check.name: check.status for check in report.checks}
    assert statuses["docker_daemon"] == Status.BLOCKED
    assert statuses["docker_cli"] == Status.OK


def test_build_environment_report_demotes_docker_when_native_viable(tmp_path, monkeypatch):
    monkeypatch.setattr(report_module, "find_axora_root", lambda start=None: tmp_path)
    monkeypatch.setattr(
        report_module,
        "detect_system",
        lambda project_root=None: _profile(tmp_path),
    )
    _mock_native_checks(
        monkeypatch,
        checks=(
            PrerequisiteCheck("native_python", Status.OK, "Python 3.15.3"),
            PrerequisiteCheck("native_source", Status.OK, str(tmp_path)),
        ),
    )
    monkeypatch.setattr(
        report_module,
        "detect_docker",
        lambda **kwargs: _docker_env(
            cli_available=False,
            cli_version=None,
            daemon_available=False,
            server_version=None,
            compose_version=None,
            error_kind=DockerErrorKind.CLI_ABSENT,
            error_detail="Docker CLI introuvable",
        ),
    )
    monkeypatch.setattr(
        report_module,
        "inspect_compose",
        lambda root, runner=None: _compose_inventory(),
    )
    monkeypatch.setattr(
        report_module, "list_axora_resources", lambda runner=None: ()
    )

    report = report_module.build_environment_report()

    assert report.compatible is True
    assert report.native_ready is True
    assert report.docker_path_ready is False
    statuses = {check.name: check.status for check in report.checks}
    assert statuses["docker_cli"] == Status.WARNING
    assert statuses["docker_daemon"] == Status.WARNING


def test_build_environment_report_compatible(tmp_path, monkeypatch):
    monkeypatch.setattr(report_module, "find_axora_root", lambda start=None: tmp_path)
    monkeypatch.setattr(
        report_module, "detect_system", lambda project_root=None: _profile(tmp_path)
    )
    monkeypatch.setattr(
        report_module, "detect_docker", lambda **kwargs: _docker_env()
    )
    monkeypatch.setattr(
        report_module,
        "inspect_compose",
        lambda root, runner=None: _compose_inventory(),
    )
    monkeypatch.setattr(
        report_module,
        "list_axora_resources",
        lambda runner=None: (),
    )

    report = report_module.build_environment_report()

    assert report.compatible is True


# --- CLI ---


def _cli_report(tmp_path: Path, blocked: bool) -> EnvironmentReport:
    checks = (
        PrerequisiteCheck(
            "docker_daemon",
            Status.BLOCKED if blocked else Status.OK,
            "daemon inaccessible" if blocked else "Docker 27.3.1",
        ),
    )
    return _report(tmp_path, checks=checks)


def test_run_install_check_exits_one_when_blocked(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        report_module,
        "build_environment_report",
        lambda: _cli_report(tmp_path, blocked=True),
    )

    with pytest.raises(SystemExit) as excinfo:
        run_install(argparse.Namespace(check=True, plan=False, mysql=False))

    assert excinfo.value.code == 1
    assert "BLOQUÉ" in capsys.readouterr().out


def test_run_install_check_succeeds_when_compatible(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        report_module,
        "build_environment_report",
        lambda: _cli_report(tmp_path, blocked=False),
    )

    run_install(argparse.Namespace(check=True, plan=False, mysql=False))

    out = capsys.readouterr().out
    assert "compatible" in out
    assert "Mode lecture seule" in out


def test_run_install_plan_prints_plan_without_mutation(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        report_module,
        "build_environment_report",
        lambda: _cli_report(tmp_path, blocked=False),
    )

    run_install(argparse.Namespace(check=False, plan=True, mysql=True))

    out = capsys.readouterr().out
    assert "PLAN D'INSTALLATION" in out
    assert "profil « mysql »" in out
    assert "import-sql-dump" in out or "Importer le dump SQL" in out
    assert "Aucune action n'a été exécutée" in out
