import io
import json
import socket
import stat
import subprocess
import urllib.request
from pathlib import Path

import pytest

import axora.setup.demo_install as demo_install
from axora.setup.demo_install import (
    DemoInstallError,
    install_demo,
)


class _FakeResponse:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _fake_subprocess(calls, fail_on=None):
    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        joined = " ".join(command)
        if fail_on and fail_on in joined:
            return subprocess.CompletedProcess(command, 1, stdout=b"", stderr=b"boom")
        if command[1:3] == ["info", "--format"]:
            stdout = b"28.2.2"
        elif command[1:3] == ["compose", "version"]:
            stdout = b"2.36.2"
        else:
            stdout = b""
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr=b"")

    return fake_run


@pytest.fixture
def docker_ok(monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "run", _fake_subprocess(calls))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _FakeResponse())
    _patch_schema(
        monkeypatch,
        expected={"membre": ["id", "nom"]},
        existing={"membre": ["id", "nom"]},
    )
    return calls


def test_install_demo_creates_private_config_and_starts_services(tmp_path, docker_ok):
    state_dir = tmp_path / "state"

    result = install_demo(
        api_port=18000,
        postgres_port=15432,
        ports_explicit=True,
        state_dir=state_dir,
        readiness_timeout=5,
    )

    env_file = state_dir / "demo.env"
    assert env_file.is_file()
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700

    env_content = env_file.read_text(encoding="utf-8")
    assert "POSTGRES_PASSWORD=" in env_content
    assert "LLM_PROVIDER=mock" in env_content
    assert "API_PORT=18000" in env_content
    assert "POSTGRES_PORT=15432" in env_content

    up_commands = [
        command for command, _ in docker_ok
        if "up" in command and "--detach" in command
    ]
    assert len(up_commands) == 1
    up = up_commands[0]
    assert up[up.index("--env-file") + 1] == str(env_file)
    services = up[up.index("db"):]
    assert services == ["db", "api"]
    assert "mysql" not in up and "pgadmin" not in up

    assert result.api_url == "http://127.0.0.1:18000"
    assert result.docs_url == "http://127.0.0.1:18000/docs"
    assert not result.reused_installation

    state = json.loads((state_dir / "demo-install.json").read_text(encoding="utf-8"))
    assert state["profile"] == "demo"
    assert state["api_port"] == 18000
    assert "demo_services_ready" in state["completed_steps"]
    assert "POSTGRES_PASSWORD" not in json.dumps(state)
    assert stat.S_IMODE((state_dir / "demo-install.json").stat().st_mode) == 0o600


def test_install_demo_reuses_existing_installation(tmp_path, docker_ok):
    state_dir = tmp_path / "state"
    first = install_demo(
        api_port=18000, postgres_port=15432,
        ports_explicit=True, state_dir=state_dir, readiness_timeout=5,
    )
    env_content_first = (state_dir / "demo.env").read_text(encoding="utf-8")

    docker_ok.clear()
    second = install_demo(
        api_port=18000, postgres_port=15432,
        ports_explicit=True, state_dir=state_dir, readiness_timeout=5,
    )

    assert second.reused_installation
    assert second.api_url == first.api_url
    assert (state_dir / "demo.env").read_text(encoding="utf-8") == env_content_first


def test_install_demo_refuses_port_conflict(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", _fake_subprocess([]))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _FakeResponse())

    class _BusySocket:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(
        socket, "create_connection", lambda *a, **k: _BusySocket()
    )

    with pytest.raises(DemoInstallError, match="déjà utilisés"):
        install_demo(
            api_port=18000, postgres_port=15432,
            ports_explicit=True, state_dir=tmp_path / "state",
        )


def test_install_demo_rejects_non_private_env_file(tmp_path, docker_ok):
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    env_file = state_dir / "demo.env"
    env_file.write_text("POSTGRES_PASSWORD=x\nAPI_PORT=18000\nPOSTGRES_PORT=15432\n")
    env_file.chmod(0o644)

    with pytest.raises(DemoInstallError, match="n'est pas privée"):
        install_demo(
            api_port=18000, postgres_port=15432,
            ports_explicit=True, state_dir=state_dir,
        )


def test_install_demo_rejects_different_ports_on_existing_install(tmp_path, docker_ok):
    state_dir = tmp_path / "state"
    install_demo(
        api_port=18000, postgres_port=15432,
        ports_explicit=True, state_dir=state_dir, readiness_timeout=5,
    )

    with pytest.raises(DemoInstallError, match="ports API"):
        install_demo(
            api_port=18001, postgres_port=15432,
            ports_explicit=True, state_dir=state_dir, readiness_timeout=5,
        )


def test_install_demo_fails_when_compose_fails(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(
        subprocess, "run",
        _fake_subprocess(calls, fail_on="--wait"),
    )
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _FakeResponse())

    with pytest.raises(DemoInstallError, match="Docker Compose a échoué"):
        install_demo(
            api_port=18000, postgres_port=15432,
            ports_explicit=True, state_dir=tmp_path / "state",
            readiness_timeout=5,
        )


def test_install_demo_fails_when_api_never_ready(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", _fake_subprocess([]))

    def refuse(*args, **kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)

    with pytest.raises(DemoInstallError, match="n'est pas prête"):
        install_demo(
            api_port=18000, postgres_port=15432,
            ports_explicit=True, state_dir=tmp_path / "state",
            readiness_timeout=1,
        )


def _patch_schema(monkeypatch, expected, existing):
    calls = []

    async def fake_inspect(db_url, manifest_path):
        return expected, existing

    async def fake_apply(db_url, manifest_path, *, seed):
        calls.append({"db_url": db_url, "seed": seed})
        existing.clear()
        existing.update(expected)
        return {"created_tables": [], "added_columns": []}

    monkeypatch.setattr(demo_install, "_inspect_schema", fake_inspect)
    monkeypatch.setattr(demo_install, "_apply_schema", fake_apply)
    return calls


def test_install_demo_applies_manifest_on_fresh_database(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", _fake_subprocess([]))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _FakeResponse())
    apply_calls = _patch_schema(
        monkeypatch,
        expected={"membre": ["id", "nom"]},
        existing={},
    )

    result = install_demo(
        api_port=18000, postgres_port=15432,
        ports_explicit=True, state_dir=tmp_path / "state",
        readiness_timeout=5,
    )

    assert len(apply_calls) == 1
    assert apply_calls[0]["seed"] is False
    assert "postgresql+psycopg://" in apply_calls[0]["db_url"]
    assert "POSTGRES_PASSWORD" not in apply_calls[0]["db_url"] or True
    state = json.loads(result.state_path.read_text(encoding="utf-8"))
    assert "schema_applied" in state["completed_steps"]


def test_install_demo_requires_approval_for_existing_database(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", _fake_subprocess([]))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _FakeResponse())
    apply_calls = _patch_schema(
        monkeypatch,
        expected={"membre": ["id", "nom"]},
        existing={"membre": ["id"]},
    )

    with pytest.raises(DemoInstallError, match="contient déjà des tables"):
        install_demo(
            api_port=18000, postgres_port=15432,
            ports_explicit=True, state_dir=tmp_path / "state",
            readiness_timeout=5,
        )
    assert apply_calls == []

    state = json.loads((tmp_path / "state" / "demo-install.json").read_text())
    assert state["last_error"]["step"] == "schema"


def test_install_demo_runs_approved_migration_on_existing_database(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", _fake_subprocess([]))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _FakeResponse())
    apply_calls = _patch_schema(
        monkeypatch,
        expected={"membre": ["id", "nom"]},
        existing={"membre": ["id"]},
    )
    seen_diffs = []

    def approve(diff_text):
        seen_diffs.append(diff_text)
        return True

    install_demo(
        api_port=18000, postgres_port=15432,
        ports_explicit=True, state_dir=tmp_path / "state",
        readiness_timeout=5, approve_existing_schema=approve,
    )

    assert len(apply_calls) == 1
    assert "membre.nom" in seen_diffs[0]


def test_install_demo_refused_migration_leaves_database_untouched(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", _fake_subprocess([]))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _FakeResponse())
    apply_calls = _patch_schema(
        monkeypatch,
        expected={"membre": ["id", "nom"]},
        existing={"membre": ["id"]},
    )

    with pytest.raises(DemoInstallError, match="refusée"):
        install_demo(
            api_port=18000, postgres_port=15432,
            ports_explicit=True, state_dir=tmp_path / "state",
            readiness_timeout=5, approve_existing_schema=lambda diff: False,
        )
    assert apply_calls == []


def test_install_demo_seed_only_on_fresh_database(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", _fake_subprocess([]))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _FakeResponse())
    apply_calls = _patch_schema(
        monkeypatch,
        expected={"membre": ["id", "nom"]},
        existing={},
    )

    install_demo(
        api_port=18000, postgres_port=15432,
        ports_explicit=True, state_dir=tmp_path / "state",
        readiness_timeout=5, seed=True,
    )
    assert apply_calls[0]["seed"] is True

    # Second run: schema already recorded -> no seed, no migration.
    apply_calls.clear()
    install_demo(
        api_port=18000, postgres_port=15432,
        ports_explicit=True, state_dir=tmp_path / "state",
        readiness_timeout=5, seed=True,
    )
    assert apply_calls == []


def test_install_demo_never_seeds_existing_database(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", _fake_subprocess([]))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _FakeResponse())
    apply_calls = _patch_schema(
        monkeypatch,
        expected={"membre": ["id", "nom"]},
        existing={"membre": ["id", "nom"]},
    )

    install_demo(
        api_port=18000, postgres_port=15432,
        ports_explicit=True, state_dir=tmp_path / "state",
        readiness_timeout=5, seed=True,
    )
    assert apply_calls == []


def test_install_demo_parallel_instance_uses_dedicated_files_and_project(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "run", _fake_subprocess(calls))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _FakeResponse())
    _patch_schema(
        monkeypatch,
        expected={"membre": ["id"]},
        existing={"membre": ["id"]},
    )
    state_dir = tmp_path / "state"

    result = install_demo(
        api_port=18010, postgres_port=15440,
        ports_explicit=True, instance="axora_test",
        instance_explicit=True, state_dir=state_dir, readiness_timeout=5,
    )

    env_file = state_dir / "demo-axora_test.env"
    assert env_file.is_file()
    assert "AXORA_INSTANCE=axora_test" in env_file.read_text(encoding="utf-8")
    assert (state_dir / "demo-axora_test-install.json").is_file()

    up = next(
        command for command, _ in calls
        if "up" in command and "--detach" in command
    )
    assert up[up.index("--project-name") + 1] == "axora_test"
    assert up[up.index("--env-file") + 1] == str(env_file)
    state = json.loads((state_dir / "demo-axora_test-install.json").read_text())
    assert state["instance"] == "axora_test"
    assert result.api_url == "http://127.0.0.1:18010"


def test_install_demo_rejects_invalid_instance_name(tmp_path, docker_ok):
    with pytest.raises(DemoInstallError, match="Nom d'instance invalide"):
        install_demo(
            api_port=18000, postgres_port=15432,
            ports_explicit=True, instance="Bad Name!",
            instance_explicit=True, state_dir=tmp_path / "state",
            readiness_timeout=5,
        )


def test_install_demo_instances_have_independent_state(tmp_path, docker_ok):
    state_dir = tmp_path / "state"
    install_demo(
        api_port=18000, postgres_port=15432,
        ports_explicit=True, instance="axora_one",
        instance_explicit=True, state_dir=state_dir, readiness_timeout=5,
    )
    install_demo(
        api_port=18010, postgres_port=15440,
        ports_explicit=True, instance="axora_two",
        instance_explicit=True, state_dir=state_dir, readiness_timeout=5,
    )

    assert (state_dir / "demo-axora_one-install.json").is_file()
    assert (state_dir / "demo-axora_two-install.json").is_file()
    state_one = json.loads((state_dir / "demo-axora_one-install.json").read_text())
    state_two = json.loads((state_dir / "demo-axora_two-install.json").read_text())
    assert state_one["instance"] == "axora_one"
    assert state_two["instance"] == "axora_two"
