from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from axora.progress import ProgressCallback, publish_progress
from axora.setup.private_files import (
    PrivateFileError,
    default_state_dir,
    ensure_private_dir,
    is_windows,
    write_private_file,
)

DEFAULT_PIP_TIMEOUT = 900
MINIMUM_DISK_MB = 500
HARD_MINIMUM_DISK_MB = 100
DEFAULT_API_PORT = 8000
PROFILE_NAME = "native"


class NativeInstallError(RuntimeError):
    """Raised when the native (no-Docker) installation cannot continue safely."""


@dataclass(frozen=True)
class NativeInstallResult:
    state_dir: Path
    env_file: Path
    db_path: Path
    api_url: str
    api_launcher: Path
    chat_launcher: Path
    venv_dir: Path
    reused_installation: bool


def _project_source_root() -> Path:
    from axora.extensions.environment.detector import find_axora_source_root

    root = find_axora_source_root()
    if root is None:
        raise NativeInstallError(
            "Installation source Axora introuvable (src/axora et "
            "requirements.txt requis). Lancez cette commande depuis le dépôt."
        )
    return root


def _port_in_use(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    except OSError:
        return False


def _check_prerequisites(api_port: int) -> None:
    if sys.version_info < (3, 12):
        raise NativeInstallError(
            f"Python 3.12 ou supérieur requis (détecté : "
            f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro})."
        )
    try:
        import ensurepip  # noqa: F401
        import venv  # noqa: F401
    except ImportError as exc:
        raise NativeInstallError(
            "Le module venv/ensurepip est indisponible : installez Python "
            "complet (python.org ou distribution avec ensurepip)."
        ) from exc

    if not 1024 <= api_port <= 65535:
        raise NativeInstallError("Le port API doit être compris entre 1024 et 65535.")

    root = _project_source_root()
    try:
        free_mb = shutil.disk_usage(root).free // (1024 * 1024)
    except OSError:
        free_mb = None
    if free_mb is not None:
        if free_mb < HARD_MINIMUM_DISK_MB:
            raise NativeInstallError(
                f"Espace disque insuffisant : {free_mb} Mo libres "
                f"(minimum requis : {HARD_MINIMUM_DISK_MB} Mo)."
            )
        if free_mb < MINIMUM_DISK_MB:
            import logging

            logging.getLogger("axora.setup.native_install").warning(
                "Espace disque faible : %s Mo libres", free_mb
            )


def _default_install_dir() -> Path:
    return default_state_dir() / PROFILE_NAME


def _venv_python(venv_dir: Path) -> Path:
    if is_windows():
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _quote_env_value(value: str) -> str:
    """Minimal dotenv-safe quoting: raw when safe, double-quoted otherwise."""
    if value and all(
        ch.isalnum() or ch in "_./:@\\-+" for ch in value
    ):
        return value
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _render_env(values: dict[str, str]) -> str:
    return "".join(
        f"{key}={_quote_env_value(value)}\n" for key, value in values.items()
    )


def _read_env_values(env_path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip().strip("'\"")
    except OSError as exc:
        raise NativeInstallError(f"Configuration locale illisible : {env_path}") from exc
    return values


def _env_file_is_private(env_path: Path) -> bool:
    """POSIX enforces 0600; Windows relies on the per-user state directory."""
    if is_windows():
        return True
    import stat

    try:
        return stat.S_IMODE(env_path.stat().st_mode) & 0o077 == 0
    except OSError:
        return False


def _ensure_env_file(
    env_path: Path,
    *,
    db_path: Path,
    manifest_path: Path,
    api_port: int,
    ports_explicit: bool,
) -> tuple[dict[str, str], bool]:
    """Return (env values, created). Reuses an existing private env file unchanged."""
    if env_path.exists():
        if not _env_file_is_private(env_path):
            raise NativeInstallError(
                f"La configuration locale n'est pas privée : {env_path}. "
                "Restreignez ses permissions à l'utilisateur courant."
            )
        values = _read_env_values(env_path)
        stored_port = int(values.get("API_PORT", "0") or 0)
        if ports_explicit and api_port != stored_port:
            raise NativeInstallError(
                f"Cette installation utilise déjà le port API {stored_port}. "
                "Relancez sans modifier le port pour la réutiliser."
            )
        if not values.get("DATABASE_URL"):
            raise NativeInstallError(
                f"La configuration locale est incomplète : {env_path}. "
                "Aucune ressource n'a été modifiée."
            )
        return values, False

    if _port_in_use(api_port):
        raise NativeInstallError(
            f"Le port local {api_port} est déjà utilisé. "
            "Choisissez un autre port via --api-port."
        )

    db_url = f"sqlite+aiosqlite:///{db_path.resolve().as_posix()}"
    values = {
        "PROJECT_NAME": "Axora",
        "API_V1_PREFIX": "/api/v1",
        "API_PORT": str(api_port),
        "DATABASE_URL": db_url,
        "SEMANTIC_MODEL_PATH": str(manifest_path.resolve()),
        "LLM_PROVIDER": "mock",
        "LLM_API_KEY": "",
        "MAX_AGENT_ITERATIONS": "8",
        "AXORA_ENV_FILE": str(env_path.resolve()),
    }
    write_private_file(env_path, _render_env(values))
    return values, True


def _load_state(state_path: Path) -> dict[str, object]:
    if not state_path.exists():
        return {"version": 1, "profile": PROFILE_NAME, "completed_steps": []}
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise NativeInstallError(f"État d'installation Axora illisible : {state_path}") from exc
    if not isinstance(state, dict):
        raise NativeInstallError(f"État d'installation invalide : {state_path}")
    state.setdefault("completed_steps", [])
    return state


def _save_state(state_path: Path, state: dict[str, object]) -> None:
    write_private_file(
        state_path,
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
    )


def _record_state_error(state_path: Path, state: dict[str, object], step: str, exc: Exception) -> None:
    state["last_error"] = {"step": step, "message": str(exc)[:500]}
    try:
        _save_state(state_path, state)
    except NativeInstallError:
        pass


def _run_venv_python(
    venv_dir: Path,
    args: list[str],
    *,
    cwd: Path,
    timeout: int,
) -> subprocess.CompletedProcess[bytes]:
    python = _venv_python(venv_dir)
    if not python.is_file():
        raise NativeInstallError(f"Interpréteur du venv introuvable : {python}")
    try:
        return subprocess.run(
            [str(python), *args],
            cwd=cwd,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise NativeInstallError(
            f"La commande a dépassé le délai autorisé ({timeout} s)."
        ) from exc


def _create_venv(venv_dir: Path, *, state: dict[str, object], state_path: Path) -> None:
    marker = venv_dir / ".axora-python"
    expected = str(Path(sys.executable).resolve())
    if _venv_python(venv_dir).is_file() and marker.is_file():
        try:
            if marker.read_text(encoding="utf-8").strip() == expected:
                return
        except OSError:
            pass
        raise NativeInstallError(
            f"Un venv existe déjà avec un autre interpréteur Python : {venv_dir}. "
            "Supprimez ce dossier pour réinstaller ou utilisez un autre --state-dir."
        )
    if venv_dir.exists() and any(venv_dir.iterdir()):
        raise NativeInstallError(
            f"Le dossier venv existe déjà sans marqueur Axora : {venv_dir}. "
            "Supprimez-le pour réinstaller ou utilisez un autre --state-dir."
        )
    venv_dir.mkdir(parents=True, exist_ok=True)
    try:
        result = subprocess.run(
            [sys.executable, "-m", "venv", str(venv_dir)],
            capture_output=True,
            timeout=300,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NativeInstallError(f"Création du venv impossible : {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()[:300]
        raise NativeInstallError(f"Création du venv échouée : {detail or 'erreur inconnue'}")
    write_private_file(marker, expected + "\n")
    state["venv_python"] = expected
    _save_state(state_path, state)


def _install_dependencies(
    venv_dir: Path,
    source_root: Path,
    freeze_path: Path,
    *,
    pip_timeout: int,
) -> None:
    requirements = source_root / "requirements.txt"
    if not requirements.is_file():
        raise NativeInstallError(f"requirements.txt introuvable : {requirements}")
    result = _run_venv_python(
        venv_dir,
        ["-m", "pip", "install", "--disable-pip-version-check", "-r", str(requirements)],
        cwd=source_root,
        timeout=pip_timeout,
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()[-500:]
        raise NativeInstallError(
            f"L'installation des dépendances a échoué : {detail or 'erreur inconnue'}"
        )
    freeze = _run_venv_python(
        venv_dir,
        ["-m", "pip", "freeze", "--disable-pip-version-check"],
        cwd=source_root,
        timeout=120,
    )
    if freeze.returncode == 0:
        freeze_path.write_text(
            freeze.stdout.decode("utf-8", errors="replace"), encoding="utf-8"
        )


def _semantic_manifest_path(source_root: Path) -> Path:
    candidates = [
        source_root / "src/axora/semantic/definitions/gestion_paroissiale.yaml",
    ]
    for manifest in candidates:
        if manifest.is_file():
            return manifest
    raise NativeInstallError(
        "Manifeste sémantique introuvable : "
        f"{candidates[0]}. Vérifiez SEMANTIC_MODEL_PATH ou le dépôt."
    )


async def _inspect_schema(db_url: str, manifest_path: Path):
    """Return (expected_tables, existing_tables) where each maps table -> column names."""
    from sqlalchemy import inspect
    from sqlalchemy.ext.asyncio import create_async_engine

    from axora.data.dynamic_models import build_dynamic_tables
    from axora.semantic.service import SemanticModelService

    semantic_service = SemanticModelService.from_yaml(manifest_path)
    expected = {
        table.name: [column.name for column in table.columns]
        for table in build_dynamic_tables(semantic_service).values()
    }

    engine = create_async_engine(db_url)
    try:
        async with engine.connect() as conn:
            def sync_inspect(connection):
                inspector = inspect(connection)
                return {
                    name: [col["name"] for col in inspector.get_columns(name)]
                    for name in inspector.get_table_names()
                }

            existing = await conn.run_sync(sync_inspect)
    finally:
        await engine.dispose()
    return expected, existing


def _schema_diff_text(
    expected: dict[str, list[str]], existing: dict[str, list[str]]
) -> str:
    lines = []
    for table, columns in sorted(expected.items()):
        if table not in existing:
            lines.append(f"  - table manquante : {table} ({len(columns)} colonnes)")
            continue
        missing = [col for col in columns if col not in existing[table]]
        for col in missing:
            lines.append(f"  - colonne manquante : {table}.{col}")
    return "\n".join(lines) if lines else "  (aucune différence)"


async def _apply_schema(db_url: str, manifest_path: Path, *, seed: bool) -> dict[str, list[str]]:
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    from axora.data.dynamic_models import build_dynamic_tables  # noqa: F401 - registers tables
    from axora.data.migrations import DynamicSchemaMigrator
    from axora.semantic.service import SemanticModelService

    semantic_service = SemanticModelService.from_yaml(manifest_path)
    engine = create_async_engine(db_url)
    try:
        migrator = DynamicSchemaMigrator(semantic_service, db_engine=engine)
        actions = await migrator.run_migrations()
        if seed:
            from axora.data.seed import seed_database

            async with AsyncSession(engine) as session:
                await seed_database(session=session)
        return actions
    finally:
        await engine.dispose()


def _apply_schema_step(
    db_url: str,
    manifest_path: Path,
    *,
    seed: bool,
    state_path: Path,
    state: dict[str, object],
    approve_existing_schema,
    progress_callback: ProgressCallback | None,
) -> None:
    steps = state.setdefault("completed_steps", [])
    if not isinstance(steps, list):
        steps = []
        state["completed_steps"] = steps
    if "schema_applied" in steps:
        return

    publish_progress(
        progress_callback,
        phase="installation",
        status="started",
        message="Vérification du schéma par rapport au manifeste sémantique…",
    )
    try:
        expected, existing = asyncio.run(_inspect_schema(db_url, manifest_path))
        database_is_new = not existing
        diff = _schema_diff_text(expected, existing)

        needs_migration = any(
            table not in existing
            or any(col not in existing[table] for col in columns)
            for table, columns in expected.items()
        )

        if needs_migration:
            if database_is_new:
                publish_progress(
                    progress_callback,
                    phase="installation",
                    status="started",
                    message="Application du manifeste sur la base neuve…",
                )
            else:
                if approve_existing_schema is None:
                    raise NativeInstallError(
                        "La base SQLite contient déjà des tables. "
                        "Diff détecté :\n" + diff + "\n"
                        "Aucune modification n'a été faite. Relancez en mode "
                        "interactif pour approuver explicitement la migration."
                    )
                approved = approve_existing_schema(diff)
                if not approved:
                    raise NativeInstallError(
                        "Migration de la base existante refusée. "
                        "Aucune donnée n'a été modifiée."
                    )
                publish_progress(
                    progress_callback,
                    phase="installation",
                    status="started",
                    message="Application du manifeste sur la base existante (approuvée)…",
                )
            asyncio.run(
                _apply_schema(db_url, manifest_path, seed=seed and database_is_new)
            )
            if seed and database_is_new:
                steps.append("seed_applied")
        elif seed and database_is_new and "seed_applied" not in steps:
            publish_progress(
                progress_callback,
                phase="installation",
                status="started",
                message="Chargement des données de démonstration…",
            )
            asyncio.run(_apply_schema(db_url, manifest_path, seed=True))
            steps.append("seed_applied")

        expected_after, existing_after = asyncio.run(
            _inspect_schema(db_url, manifest_path)
        )
        missing = [
            table
            for table, columns in expected_after.items()
            if table not in existing_after
            or any(col not in existing_after[table] for col in columns)
        ]
        if missing:
            raise NativeInstallError(
                f"Le schéma reste incomplet après migration : {', '.join(missing)}."
            )
    except NativeInstallError as exc:
        _record_state_error(state_path, state, "schema", exc)
        raise
    except Exception as exc:
        wrapped = NativeInstallError(f"La préparation du schéma a échoué : {exc}")
        _record_state_error(state_path, state, "schema", wrapped)
        raise wrapped from exc

    steps.append("schema_applied")
    state["schema_applied_at"] = _utc_now()
    _save_state(state_path, state)
    publish_progress(
        progress_callback,
        phase="installation",
        status="completed",
        message="Schéma de la base SQLite vérifié.",
    )


def _utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def _launcher_scripts(
    install_dir: Path,
    source_root: Path,
    env_file: Path,
    manifest_path: Path,
    api_port: int,
) -> dict[str, Path]:
    """Generate OS-appropriate launcher scripts. No secret is embedded."""
    src_path = (source_root / "src").resolve()
    env_resolved = env_file.resolve()
    manifest_resolved = manifest_path.resolve()
    scripts: dict[str, Path] = {}

    if is_windows():
        venv_python = _venv_python(install_dir / "venv")
        api_cmd = install_dir / "axora-api.cmd"
        api_cmd.write_text(
            "@echo off\r\n"
            f'set "AXORA_ENV_FILE={env_resolved}"\r\n'
            f'set "PYTHONPATH={src_path}"\r\n'
            f'"{venv_python}" -m uvicorn axora.main:app '
            f"--host 127.0.0.1 --port {api_port}\r\n",
            encoding="utf-8",
        )
        api_ps1 = install_dir / "axora-api.ps1"
        api_ps1.write_text(
            f'$env:AXORA_ENV_FILE = "{env_resolved}"\r\n'
            f'$env:PYTHONPATH = "{src_path}"\r\n'
            f'& "{venv_python}" -m uvicorn axora.main:app '
            f"--host 127.0.0.1 --port {api_port}\r\n",
            encoding="utf-8",
        )
        chat_cmd = install_dir / "axora-chat.cmd"
        chat_cmd.write_text(
            "@echo off\r\n"
            f'set "AXORA_ENV_FILE={env_resolved}"\r\n'
            f'set "PYTHONPATH={src_path}"\r\n'
            f'"{venv_python}" -m axora.cli chat '
            f'--model-file "{manifest_resolved}"\r\n',
            encoding="utf-8",
        )
        chat_ps1 = install_dir / "axora-chat.ps1"
        chat_ps1.write_text(
            f'$env:AXORA_ENV_FILE = "{env_resolved}"\r\n'
            f'$env:PYTHONPATH = "{src_path}"\r\n'
            f'& "{venv_python}" -m axora.cli chat '
            f'--model-file "{manifest_resolved}"\r\n',
            encoding="utf-8",
        )
        scripts = {
            "api_cmd": api_cmd,
            "api_ps1": api_ps1,
            "chat_cmd": chat_cmd,
            "chat_ps1": chat_ps1,
        }
    else:
        venv_python = _venv_python(install_dir / "venv")
        api_sh = install_dir / "axora-api.sh"
        api_sh.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            f'export AXORA_ENV_FILE="{env_resolved}"\n'
            f'export PYTHONPATH="{src_path}"\n'
            f'exec "{venv_python}" -m uvicorn axora.main:app '
            f"--host 127.0.0.1 --port {api_port}\n",
            encoding="utf-8",
        )
        api_sh.chmod(0o755)
        chat_sh = install_dir / "axora-chat.sh"
        chat_sh.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            f'export AXORA_ENV_FILE="{env_resolved}"\n'
            f'export PYTHONPATH="{src_path}"\n'
            f'exec "{venv_python}" -m axora.cli chat '
            f'--model-file "{manifest_resolved}"\n',
            encoding="utf-8",
        )
        chat_sh.chmod(0o755)
        scripts = {"api_sh": api_sh, "chat_sh": chat_sh}

    return scripts


def record_llm_provider(state_path: Path, provider: str, model: str | None) -> None:
    """Persist the active LLM provider in install state (never the API key)."""
    state = _load_state(state_path)
    state["llm"] = {"provider": provider, "model": model or ""}
    _save_state(state_path, state)


def install_native(
    *,
    api_port: int = DEFAULT_API_PORT,
    ports_explicit: bool = False,
    state_dir: str | Path | None = None,
    seed: bool = False,
    pip_timeout: int = DEFAULT_PIP_TIMEOUT,
    approve_existing_schema=None,
    progress_callback: ProgressCallback | None = None,
) -> NativeInstallResult:
    """Execute the native (no-Docker) install plan. Idempotent; never deletes data."""
    if pip_timeout <= 0:
        raise NativeInstallError("Le délai d'installation des dépendances doit être positif.")

    publish_progress(
        progress_callback,
        phase="installation",
        status="started",
        message="Vérification des prérequis natifs…",
    )
    _check_prerequisites(api_port)
    source_root = _project_source_root()
    manifest_path = _semantic_manifest_path(source_root)
    publish_progress(
        progress_callback,
        phase="installation",
        status="completed",
        message="Prérequis natifs vérifiés.",
    )

    install_dir = (
        Path(state_dir).expanduser().resolve()
        if state_dir
        else _default_install_dir()
    )
    try:
        ensure_private_dir(install_dir)
    except PrivateFileError as exc:
        raise NativeInstallError(str(exc)) from exc

    env_path = install_dir / "axora-native.env"
    state_path = install_dir / "axora-native-install.json"
    db_path = install_dir / "axora.db"
    freeze_path = install_dir / "requirements-freeze.txt"
    venv_dir = install_dir / "venv"

    state = _load_state(state_path)
    reused = env_path.exists()

    publish_progress(
        progress_callback,
        phase="installation",
        status="started",
        message="Préparation de la configuration locale protégée…",
    )
    env_values, env_created = _ensure_env_file(
        env_path,
        db_path=db_path,
        manifest_path=manifest_path,
        api_port=api_port,
        ports_explicit=ports_explicit,
    )
    effective_port = int(env_values.get("API_PORT", str(api_port)))
    db_url = env_values["DATABASE_URL"]
    publish_progress(
        progress_callback,
        phase="installation",
        status="completed",
        message=(
            "Configuration locale créée (permissions privées)."
            if env_created
            else "Configuration locale existante réutilisée."
        ),
    )

    steps = state.setdefault("completed_steps", [])
    if not isinstance(steps, list):
        steps = []
        state["completed_steps"] = steps

    if "venv_created" not in steps:
        publish_progress(
            progress_callback,
            phase="installation",
            status="started",
            message="Création de l'environnement virtuel Python…",
        )
        try:
            _create_venv(venv_dir, state=state, state_path=state_path)
        except NativeInstallError as exc:
            _record_state_error(state_path, state, "venv", exc)
            raise
        steps.append("venv_created")
        _save_state(state_path, state)
        publish_progress(
            progress_callback,
            phase="installation",
            status="completed",
            message="Environnement virtuel Python créé.",
        )

    if "dependencies_installed" not in steps:
        publish_progress(
            progress_callback,
            phase="installation",
            status="started",
            message="Installation des dépendances Python (peut prendre plusieurs minutes)…",
        )
        try:
            _install_dependencies(venv_dir, source_root, freeze_path, pip_timeout=pip_timeout)
        except NativeInstallError as exc:
            _record_state_error(state_path, state, "dependencies", exc)
            raise
        steps.append("dependencies_installed")
        _save_state(state_path, state)
        publish_progress(
            progress_callback,
            phase="installation",
            status="completed",
            message="Dépendances installées.",
        )

    _apply_schema_step(
        db_url,
        manifest_path,
        seed=seed,
        state_path=state_path,
        state=state,
        approve_existing_schema=approve_existing_schema,
        progress_callback=progress_callback,
    )

    if "launchers_written" not in steps:
        publish_progress(
            progress_callback,
            phase="installation",
            status="started",
            message="Génération des scripts de lancement…",
        )
        scripts = _launcher_scripts(
            install_dir, source_root, env_path, manifest_path, effective_port
        )
        steps.append("launchers_written")
        _save_state(state_path, state)
        publish_progress(
            progress_callback,
            phase="installation",
            status="completed",
            message="Scripts de lancement générés.",
        )
    else:
        scripts = _launcher_scripts(
            install_dir, source_root, env_path, manifest_path, effective_port
        )

    api_launcher = scripts.get("api_cmd") or scripts.get("api_sh")
    chat_launcher = scripts.get("chat_cmd") or scripts.get("chat_sh")
    if api_launcher is None or chat_launcher is None:
        raise NativeInstallError("Scripts de lancement non générés.")

    state["completed_at"] = _utc_now()
    _save_state(state_path, state)

    return NativeInstallResult(
        state_dir=install_dir,
        env_file=env_path,
        db_path=db_path,
        api_url=f"http://127.0.0.1:{effective_port}",
        api_launcher=api_launcher,
        chat_launcher=chat_launcher,
        venv_dir=venv_dir,
        reused_installation=reused,
    )
