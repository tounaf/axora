import json
import stat
import subprocess
import sys
from pathlib import Path

import pytest

import axora.setup.native_install as native_install
from axora.setup.native_install import (
    NativeInstallError,
    _create_venv,
    _ensure_env_file,
    _launcher_scripts,
    _load_state,
    _quote_env_value,
    _read_env_values,
    _render_env,
    _save_state,
    install_native,
    record_llm_provider,
)
from axora.setup import private_files


def _manifest(tmp_path: Path) -> Path:
    manifest = tmp_path / "model.yaml"
    manifest.write_text("model: {}\n", encoding="utf-8")
    return manifest


# ---------- env file ----------

def test_quote_env_value_safe_and_unsafe():
    assert _quote_env_value("sqlite+aiosqlite:///D:/data/axora.db") == \
        "sqlite+aiosqlite:///D:/data/axora.db"
    assert _quote_env_value("plain") == "plain"
    quoted = _quote_env_value('va"l ue')
    assert quoted.startswith('"') and quoted.endswith('"')


def test_render_env_roundtrip(tmp_path):
    env_path = tmp_path / "axora-native.env"
    values = {"DATABASE_URL": "sqlite+aiosqlite:///tmp/a.db", "LLM_PROVIDER": "mock"}
    env_path.write_text(_render_env(values), encoding="utf-8")
    assert _read_env_values(env_path) == values


def test_ensure_env_file_creates_private_config(tmp_path):
    env_path = tmp_path / "axora-native.env"
    db_path = tmp_path / "axora.db"
    manifest = _manifest(tmp_path)

    values, created = _ensure_env_file(
        env_path, db_path=db_path, manifest_path=manifest,
        api_port=18000, ports_explicit=True,
    )

    assert created is True
    assert values["DATABASE_URL"].startswith("sqlite+aiosqlite:///")
    assert values["LLM_PROVIDER"] == "mock"
    assert values["API_PORT"] == "18000"
    assert values["SEMANTIC_MODEL_PATH"] == str(manifest.resolve())
    assert "AXORA_ENV_FILE" in values


def test_ensure_env_file_reuses_existing(tmp_path):
    env_path = tmp_path / "axora-native.env"
    db_path = tmp_path / "axora.db"
    manifest = _manifest(tmp_path)
    _ensure_env_file(
        env_path, db_path=db_path, manifest_path=manifest,
        api_port=18000, ports_explicit=True,
    )
    values, created = _ensure_env_file(
        env_path, db_path=db_path, manifest_path=manifest,
        api_port=18000, ports_explicit=False,
    )
    assert created is False
    assert values["API_PORT"] == "18000"


def test_ensure_env_file_rejects_port_change_on_existing(tmp_path):
    env_path = tmp_path / "axora-native.env"
    db_path = tmp_path / "axora.db"
    manifest = _manifest(tmp_path)
    _ensure_env_file(
        env_path, db_path=db_path, manifest_path=manifest,
        api_port=18000, ports_explicit=True,
    )
    with pytest.raises(NativeInstallError, match="port API"):
        _ensure_env_file(
            env_path, db_path=db_path, manifest_path=manifest,
            api_port=18001, ports_explicit=True,
        )


def test_ensure_env_file_rejects_incomplete_existing(tmp_path):
    env_path = tmp_path / "axora-native.env"
    env_path.write_text("FOO=bar\n", encoding="utf-8")
    with pytest.raises(NativeInstallError, match="incomplète"):
        _ensure_env_file(
            env_path, db_path=tmp_path / "a.db", manifest_path=_manifest(tmp_path),
            api_port=18000, ports_explicit=False,
        )


# ---------- state ----------

def test_state_roundtrip_and_error(tmp_path):
    state_path = tmp_path / "native-install.json"
    state = _load_state(state_path)
    assert state["profile"] == "native"
    assert state["completed_steps"] == []
    _save_state(state_path, state)
    assert _load_state(state_path)["profile"] == "native"

    record_llm_provider(state_path, "gemini", "gemini-3.5-flash-lite")
    loaded = _load_state(state_path)
    assert loaded["llm"] == {"provider": "gemini", "model": "gemini-3.5-flash-lite"}
    # never stores secrets
    assert "key" not in json.dumps(loaded).lower()


# ---------- venv ----------

def test_create_venv_runs_venv_module(tmp_path, monkeypatch):
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    venv_dir = tmp_path / "venv"
    state = {}
    state_path = tmp_path / "state.json"
    _create_venv(venv_dir, state=state, state_path=state_path)

    assert calls and calls[0][1:3] == ["-m", "venv"]
    python = native_install._venv_python(venv_dir)
    assert not python.exists()  # fake run did not create it; marker still written


def test_create_venv_reuses_same_interpreter(tmp_path, monkeypatch):
    venv_dir = tmp_path / "venv"
    python = native_install._venv_python(venv_dir)
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")
    marker = venv_dir / ".axora-python"
    marker.write_text(str(Path(sys.executable).resolve()) + "\n", encoding="utf-8")

    def fail_run(*a, **k):
        raise AssertionError("venv must not be recreated")

    monkeypatch.setattr(subprocess, "run", fail_run)
    _create_venv(venv_dir, state={}, state_path=tmp_path / "s.json")


def test_create_venv_rejects_foreign_venv(tmp_path, monkeypatch):
    venv_dir = tmp_path / "venv"
    python = native_install._venv_python(venv_dir)
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")
    (venv_dir / ".axora-python").write_text("C:/other/python.exe\n", encoding="utf-8")

    with pytest.raises(NativeInstallError, match="autre interpréteur"):
        _create_venv(venv_dir, state={}, state_path=tmp_path / "s.json")


# ---------- launchers ----------

def test_launcher_scripts_windows(tmp_path, monkeypatch):
    monkeypatch.setattr(private_files, "is_windows", lambda: True)
    # native_install imported is_windows by name; patch both references
    monkeypatch.setattr(native_install, "is_windows", lambda: True)

    install_dir = tmp_path / "inst"
    install_dir.mkdir()
    source_root = tmp_path / "repo"
    (source_root / "src").mkdir(parents=True)
    env_file = install_dir / "axora-native.env"
    manifest = _manifest(source_root)

    scripts = _launcher_scripts(
        install_dir, source_root, env_file, manifest, api_port=18000
    )

    api_cmd = scripts["api_cmd"].read_text(encoding="utf-8")
    assert "AXORA_ENV_FILE=" in api_cmd
    assert "PYTHONPATH=" in api_cmd
    assert "uvicorn axora.main:app" in api_cmd
    assert "--port 18000" in api_cmd
    assert "axora-native.env" in api_cmd
    # no secret material
    assert "PASSWORD" not in api_cmd and "API_KEY" not in api_cmd

    chat_cmd = scripts["chat_cmd"].read_text(encoding="utf-8")
    assert "axora.cli chat" in chat_cmd
    assert "--model-file" in chat_cmd


def test_launcher_scripts_posix(tmp_path, monkeypatch):
    monkeypatch.setattr(native_install, "is_windows", lambda: False)

    install_dir = tmp_path / "inst"
    install_dir.mkdir()
    source_root = tmp_path / "repo"
    (source_root / "src").mkdir(parents=True)
    env_file = install_dir / "axora-native.env"
    manifest = _manifest(source_root)

    scripts = _launcher_scripts(
        install_dir, source_root, env_file, manifest, api_port=18000
    )

    api_sh = scripts["api_sh"]
    content = api_sh.read_text(encoding="utf-8")
    assert content.startswith("#!/usr/bin/env bash")
    assert "uvicorn axora.main:app" in content
    assert "--port 18000" in content
    if sys.platform != "win32":
        assert api_sh.stat().st_mode & 0o111


# ---------- orchestration (mocked heavy steps) ----------

def _patch_orchestration(monkeypatch, tmp_path):
    """Bypass venv/pip/schema/launcher heavy work; keep env+state real."""
    monkeypatch.setattr(native_install, "_check_prerequisites", lambda port: None)
    monkeypatch.setattr(native_install, "_project_source_root", lambda: tmp_path / "repo")
    monkeypatch.setattr(native_install, "_semantic_manifest_path", lambda root: _manifest(root))
    monkeypatch.setattr(native_install, "_create_venv", lambda *a, **k: None)
    monkeypatch.setattr(native_install, "_install_dependencies", lambda *a, **k: None)
    monkeypatch.setattr(native_install, "_apply_schema_step", lambda *a, **k: None)
    monkeypatch.setattr(
        native_install, "_launcher_scripts",
        lambda *a, **k: {"api_cmd": tmp_path / "axora-api.cmd",
                          "chat_cmd": tmp_path / "axora-chat.cmd"},
    )
    repo = tmp_path / "repo"
    (repo / "src" / "axora").mkdir(parents=True)
    (repo / "requirements.txt").write_text("", encoding="utf-8")


def test_install_native_end_to_end_mocked(tmp_path, monkeypatch):
    _patch_orchestration(monkeypatch, tmp_path)
    install_dir = tmp_path / "state" / "native"

    result = install_native(state_dir=install_dir, api_port=18000, ports_explicit=True)

    assert result.env_file.is_file()
    assert result.db_path == install_dir / "axora.db"
    assert result.api_url == "http://127.0.0.1:18000"
    env = _read_env_values(result.env_file)
    assert env["DATABASE_URL"].startswith("sqlite+aiosqlite:///")
    state = _load_state(install_dir / "axora-native-install.json")
    assert "venv_created" in state["completed_steps"]
    assert "dependencies_installed" in state["completed_steps"]
    assert "launchers_written" in state["completed_steps"]


def test_install_native_reuses_existing_installation(tmp_path, monkeypatch):
    _patch_orchestration(monkeypatch, tmp_path)
    install_dir = tmp_path / "state" / "native"
    install_native(state_dir=install_dir, api_port=18000, ports_explicit=True)
    result = install_native(state_dir=install_dir, api_port=18000, ports_explicit=True)
    assert result.reused_installation is True


def test_install_native_rejects_low_python(tmp_path, monkeypatch):
    from collections import namedtuple

    fake_version = namedtuple("version_info", "major minor micro releaselevel serial")(
        3, 10, 0, "final", 0
    )
    monkeypatch.setattr(native_install.sys, "version_info", fake_version)
    with pytest.raises(NativeInstallError, match="3.12"):
        install_native(state_dir=tmp_path / "s", api_port=18000)


# ---------- private_files Windows ----------

def test_private_files_windows_under_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(private_files, "is_windows", lambda: True)
    monkeypatch.setattr(private_files, "_harden_windows_acl", lambda p: None)
    monkeypatch.setattr(private_files.Path, "home", classmethod(lambda cls: tmp_path))
    target = tmp_path / "axora" / "installations"
    private_files.ensure_private_dir(target)
    assert target.is_dir()


def test_private_files_windows_outside_profile_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(private_files, "is_windows", lambda: True)
    monkeypatch.setattr(private_files.Path, "home", classmethod(lambda cls: tmp_path / "home"))
    outside = tmp_path / "elsewhere"
    with pytest.raises(private_files.PrivateFileError, match="profil utilisateur"):
        private_files.ensure_private_dir(outside)


def test_write_private_file_windows_skips_chmod(tmp_path, monkeypatch):
    monkeypatch.setattr(private_files, "is_windows", lambda: True)
    monkeypatch.setattr(private_files, "_harden_windows_acl", lambda p: None)
    target = tmp_path / "secret.env"
    private_files.write_private_file(target, "A=1\n")
    assert target.read_text(encoding="utf-8") == "A=1\n"


# ---------- report / planner ----------

def test_native_plan_actions():
    from axora.extensions.environment.models import (
        ComposeInventory, DockerEnvironment, DockerErrorKind,
        EnvironmentReport, SystemProfile,
    )
    from axora.extensions.environment.planner import build_install_plan

    profile = SystemProfile(
        os_name="Windows", os_version="10", architecture="AMD64",
        cpu_count=4, memory_mb=16000, disk_free_mb=100000,
        containerized=False, project_root=None,
    )
    report = EnvironmentReport(
        profile=profile,
        docker=DockerEnvironment(
            cli_available=False, cli_version=None, daemon_available=False,
            server_version=None, compose_version=None, context_name=None,
            error_kind=DockerErrorKind.CLI_ABSENT, error_detail="absent",
        ),
        compose=ComposeInventory(compose_file_present=False, config_valid=False),
        checks=(),
    )
    plan = build_install_plan(report, native_profile=True)
    assert plan.profile_name == "native"
    assert len(plan.actions) == 8
    assert any(a.id == "create-venv" for a in plan.actions)
    assert plan.read_only is True
