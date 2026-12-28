from __future__ import annotations

import asyncio
import json
import re
import secrets
import shlex
import socket
import stat
import subprocess
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from axora.config import settings
from axora.progress import ProgressCallback, publish_progress
from axora.setup.private_files import (
    PrivateFileError,
    ensure_private_dir,
    write_private_file,
)

DEFAULT_STARTUP_TIMEOUT = 300
DEFAULT_READINESS_TIMEOUT = 120
COMPOSE_PROJECT_NAME = "axora"
INSTANCE_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,30}$")
SCHEMA_STEP = "schema_applied"


class DemoInstallError(RuntimeError):
    """Raised when the local demo installation cannot continue safely."""


@dataclass(frozen=True)
class DemoInstallResult:
    api_url: str
    docs_url: str
    env_file: Path
    state_path: Path
    reused_installation: bool


def _run(
    command: list[str],
    *,
    cwd: Path,
    timeout: int,
) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            command,
            cwd=cwd,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise DemoInstallError(
            "Docker CLI introuvable. Installez Docker et relancez la commande."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise DemoInstallError(
            f"La commande Docker a dépassé le délai autorisé ({timeout} s)."
        ) from exc


def _project_root() -> Path:
    root = Path(__file__).resolve().parents[3]
    if not (root / "compose.yaml").is_file() or not (root / "Dockerfile").is_file():
        raise DemoInstallError(
            "compose.yaml ou Dockerfile introuvable. Lancez cette commande depuis "
            "une installation Axora complète."
        )
    return root


def _port_in_use(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    except OSError:
        return False


def _default_state_dir() -> Path:
    from axora.setup.private_files import default_state_dir

    return default_state_dir()


def _validate_ports(api_port: int, postgres_port: int) -> None:
    if not 1024 <= api_port <= 65535 or not 1024 <= postgres_port <= 65535:
        raise DemoInstallError("Les ports locaux doivent être compris entre 1024 et 65535.")
    if api_port == postgres_port:
        raise DemoInstallError("Les ports API et PostgreSQL doivent être différents.")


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
        raise DemoInstallError(f"Configuration locale illisible : {env_path}") from exc
    return values


def _ensure_env_file(
    env_path: Path,
    *,
    api_port: int,
    postgres_port: int,
    ports_explicit: bool,
    instance: str = COMPOSE_PROJECT_NAME,
    instance_explicit: bool = False,
) -> tuple[dict[str, str], bool]:
    """Return (env values, created). Reuses an existing private env file unchanged."""
    if env_path.exists():
        try:
            env_mode = stat.S_IMODE(env_path.stat().st_mode)
        except OSError as exc:
            raise DemoInstallError(f"Impossible d'inspecter la configuration : {env_path}") from exc
        if env_mode & 0o077:
            raise DemoInstallError(
                f"La configuration locale n'est pas privée (permissions {env_mode:04o}) : "
                f"{env_path}. Restreignez ses permissions à l'utilisateur courant."
            )
        values = _read_env_values(env_path)
        stored_api = int(values.get("API_PORT", "0") or 0)
        stored_pg = int(values.get("POSTGRES_PORT", "0") or 0)
        if not values.get("POSTGRES_PASSWORD"):
            raise DemoInstallError(
                f"La configuration locale est incomplète : {env_path}. "
                "Aucune ressource n'a été modifiée."
            )
        if ports_explicit and (api_port != stored_api or postgres_port != stored_pg):
            raise DemoInstallError(
                f"Cette installation utilise déjà les ports API {stored_api} et "
                f"PostgreSQL {stored_pg}. Relancez sans modifier les ports pour la réutiliser."
            )
        stored_instance = values.get("AXORA_INSTANCE") or COMPOSE_PROJECT_NAME
        if instance_explicit and instance != stored_instance:
            raise DemoInstallError(
                f"Cette installation utilise déjà l'instance « {stored_instance} ». "
                "Relancez sans --instance pour la réutiliser."
            )
        return values, False

    _validate_ports(api_port, postgres_port)
    conflicts = [
        port
        for port in (api_port, postgres_port)
        if _port_in_use(port)
    ]
    if conflicts:
        raise DemoInstallError(
            f"Les ports locaux {', '.join(map(str, conflicts))} sont déjà utilisés. "
            "Choisissez d'autres ports ou arrêtez le service concerné."
        )

    if not INSTANCE_NAME_PATTERN.fullmatch(instance):
        raise DemoInstallError(
            "Nom d'instance invalide : utilisez 1 à 31 caractères "
            "alphanumériques minuscules, '_' ou '-', en commençant par une lettre ou un chiffre."
        )

    values = {
        "PROJECT_NAME": "Axora",
        "AXORA_INSTANCE": instance,
        "API_V1_PREFIX": "/api/v1",
        "API_PORT": str(api_port),
        "POSTGRES_USER": "axora",
        "POSTGRES_PASSWORD": secrets.token_urlsafe(32),
        "POSTGRES_DB": "axora",
        "POSTGRES_PORT": str(postgres_port),
        "DATABASE_URL": "",
        "LLM_PROVIDER": "mock",
        "LLM_API_KEY": "",
        "MAX_AGENT_ITERATIONS": "8",
        "AXORA_API_ENV_FILE": str(env_path.resolve()),
    }
    content = "".join(
        f"{key}={shlex.quote(value)}\n" for key, value in values.items()
    )
    write_private_file(env_path, content)
    return values, True


def _load_state(state_path: Path) -> dict[str, object]:
    if not state_path.exists():
        return {"version": 1, "profile": "demo", "completed_steps": []}
    try:
        state_mode = stat.S_IMODE(state_path.stat().st_mode)
    except OSError as exc:
        raise DemoInstallError(f"Impossible d'inspecter l'état local : {state_path}") from exc
    if state_mode & 0o077:
        raise DemoInstallError(
            f"L'état local n'est pas privé (permissions {state_mode:04o}) : {state_path}. "
            "Restreignez ses permissions à l'utilisateur courant."
        )
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DemoInstallError(f"État d'installation Axora illisible : {state_path}") from exc
    if not isinstance(state, dict):
        raise DemoInstallError(f"État d'installation invalide : {state_path}")
    state.setdefault("completed_steps", [])
    return state


def _save_state(state_path: Path, state: dict[str, object]) -> None:
    write_private_file(
        state_path,
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
    )


def _compose_command(env_path: Path, project_name: str, *args: str) -> list[str]:
    compose_path = _project_root() / "compose.yaml"
    return [
        "docker", "compose",
        "--project-name", project_name,
        "--file", str(compose_path),
        "--env-file", str(env_path),
        *args,
    ]


def _wait_api_ready(api_url: str, timeout: int) -> None:
    import time

    start = time.monotonic()
    last_error = ""
    while time.monotonic() - start < timeout:
        try:
            with urllib.request.urlopen(f"{api_url}/health/ready", timeout=3) as response:
                if response.status == 200:
                    return
        except Exception as exc:  # noqa: BLE001 - readiness probe must tolerate any failure
            last_error = str(exc)[:200]
        time.sleep(2)
    raise DemoInstallError(
        f"L'API Axora n'est pas prête après {timeout} s ({api_url}/health/ready). "
        f"Dernière erreur : {last_error or 'aucune réponse'}. "
        "Les conteneurs existants sont conservés ; relancez la commande pour réessayer."
    )


def _semantic_manifest_path(root: Path) -> Path:
    manifest = Path(settings.SEMANTIC_MODEL_PATH)
    if not manifest.is_absolute():
        manifest = root / manifest
    if not manifest.is_file():
        raise DemoInstallError(
            f"Manifeste sémantique introuvable : {manifest}. "
            "Vérifiez SEMANTIC_MODEL_PATH."
        )
    return manifest


def _database_url(env_values: dict[str, str], postgres_port: int) -> str:
    user = quote(env_values.get("POSTGRES_USER", "axora"), safe="")
    password = quote(env_values.get("POSTGRES_PASSWORD", ""), safe="")
    dbname = quote(env_values.get("POSTGRES_DB", "axora"), safe="")
    return (
        f"postgresql+psycopg://{user}:{password}"
        f"@127.0.0.1:{postgres_port}/{dbname}"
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


def _record_state_error(state_path: Path, state: dict[str, object], step: str, exc: Exception) -> None:
    state["last_error"] = {
        "step": step,
        "message": str(exc)[:500],
    }
    try:
        _save_state(state_path, state)
    except DemoInstallError:
        pass


def install_demo(
    *,
    api_port: int = 8000,
    postgres_port: int = 5432,
    ports_explicit: bool = False,
    startup_timeout: int = DEFAULT_STARTUP_TIMEOUT,
    readiness_timeout: int = DEFAULT_READINESS_TIMEOUT,
    state_dir: str | Path | None = None,
    instance: str = COMPOSE_PROJECT_NAME,
    instance_explicit: bool = False,
    seed: bool = False,
    approve_existing_schema: Callable[[str], bool] | None = None,
    progress_callback: ProgressCallback | None = None,
) -> DemoInstallResult:
    """Execute the demo-profile install plan. Idempotent; never deletes resources."""
    if startup_timeout <= 0 or readiness_timeout <= 0:
        raise DemoInstallError("Les délais d'attente doivent être positifs.")
    if not INSTANCE_NAME_PATTERN.fullmatch(instance):
        raise DemoInstallError(
            "Nom d'instance invalide : utilisez 1 à 31 caractères "
            "alphanumériques minuscules, '_' ou '-', en commençant par une lettre ou un chiffre."
        )

    publish_progress(
        progress_callback,
        phase="installation",
        status="started",
        message="Vérification des prérequis de l'environnement…",
    )
    root = _project_root()
    docker_version = _check_docker(root)
    compose_version = _check_compose(root)
    publish_progress(
        progress_callback,
        phase="installation",
        status="completed",
        message=f"Docker {docker_version} et Compose {compose_version} sont disponibles.",
    )

    install_state_dir = Path(state_dir or _default_state_dir()).expanduser().resolve()
    try:
        ensure_private_dir(install_state_dir)
    except PrivateFileError as exc:
        raise DemoInstallError(str(exc)) from exc
    suffix = "" if instance == COMPOSE_PROJECT_NAME else f"-{instance}"
    env_path = install_state_dir / f"demo{suffix}.env"
    state_path = install_state_dir / f"demo{suffix}-install.json"
    state = _load_state(state_path)

    publish_progress(
        progress_callback,
        phase="installation",
        status="started",
        message="Préparation de la configuration locale protégée…",
    )
    env_values, env_created = _ensure_env_file(
        env_path,
        api_port=api_port,
        postgres_port=postgres_port,
        ports_explicit=ports_explicit,
        instance=instance,
        instance_explicit=instance_explicit,
    )
    project_name = env_values.get("AXORA_INSTANCE") or COMPOSE_PROJECT_NAME
    effective_api_port = int(env_values["API_PORT"])
    effective_pg_port = int(env_values["POSTGRES_PORT"])
    api_url = f"http://127.0.0.1:{effective_api_port}"
    publish_progress(
        progress_callback,
        phase="installation",
        status="completed",
        message=(
            "Configuration locale créée (permissions 0600)."
            if env_created
            else "Configuration locale existante réutilisée."
        ),
    )

    publish_progress(
        progress_callback,
        phase="installation",
        status="started",
        message="Démarrage des services PostgreSQL et API Axora…",
    )
    compose = _compose_command(env_path, project_name)
    config = _run_compose(
        [*compose, "config", "--quiet"],
        cwd=root,
        timeout=30,
    )
    del config
    _run_compose(
        [
            *compose,
            "up", "--detach", "--wait",
            "--wait-timeout", str(startup_timeout),
            "db", "api",
        ],
        cwd=root,
        timeout=startup_timeout + 30,
    )
    publish_progress(
        progress_callback,
        phase="installation",
        status="completed",
        message="Services PostgreSQL et API démarrés.",
    )

    publish_progress(
        progress_callback,
        phase="installation",
        status="started",
        message="Vérification de la disponibilité de l'API et de la base…",
    )
    _wait_api_ready(api_url, readiness_timeout)
    publish_progress(
        progress_callback,
        phase="installation",
        status="completed",
        message="API et base de données opérationnelles.",
    )

    steps = state.setdefault("completed_steps", [])
    if not isinstance(steps, list):
        steps = []
        state["completed_steps"] = steps

    manifest_path = _semantic_manifest_path(root)
    db_url = _database_url(env_values, effective_pg_port)

    if SCHEMA_STEP not in steps:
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
                        raise DemoInstallError(
                            "La base PostgreSQL contient déjà des tables. "
                            "Diff détecté :\n" + diff + "\n"
                            "Aucune modification n'a été faite. Relancez en mode "
                            "interactif pour approuver explicitement la migration."
                        )
                    approved = approve_existing_schema(diff)
                    if not approved:
                        raise DemoInstallError(
                            "Migration de la base existante refusée. "
                            "Aucune donnée n'a été modifiée."
                        )
                    publish_progress(
                        progress_callback,
                        phase="installation",
                        status="started",
                        message="Application du manifeste sur la base existante (approuvée)…",
                    )
                asyncio.run(_apply_schema(db_url, manifest_path, seed=seed and database_is_new))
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
                raise DemoInstallError(
                    f"Le schéma reste incomplet après migration : {', '.join(missing)}."
                )
        except DemoInstallError as exc:
            _record_state_error(state_path, state, "schema", exc)
            raise
        except Exception as exc:
            wrapped = DemoInstallError(
                f"La préparation du schéma a échoué : {exc}"
            )
            _record_state_error(state_path, state, "schema", wrapped)
            raise wrapped from exc

        steps.append(SCHEMA_STEP)
        state["schema_manifest"] = str(manifest_path)
        publish_progress(
            progress_callback,
            phase="installation",
            status="completed",
            message="Schéma vérifié et à jour.",
        )

    if "demo_services_ready" not in steps:
        steps.append("demo_services_ready")
    state.update(
        {
            "profile": "demo",
            "instance": project_name,
            "api_port": effective_api_port,
            "postgres_port": effective_pg_port,
            "env_file": str(env_path),
            "api_url": api_url,
        }
    )
    _save_state(state_path, state)

    return DemoInstallResult(
        api_url=api_url,
        docs_url=f"{api_url}/docs",
        env_file=env_path,
        state_path=state_path,
        reused_installation=not env_created,
    )


def restart_demo_services(
    env_file: Path,
    *,
    startup_timeout: int = DEFAULT_STARTUP_TIMEOUT,
    readiness_timeout: int = DEFAULT_READINESS_TIMEOUT,
    progress_callback: ProgressCallback | None = None,
) -> str:
    """Re-apply Compose config (e.g. after an env-file change) and wait for readiness."""
    root = _project_root()
    env_path = Path(env_file).expanduser().resolve()
    values = _read_env_values(env_path)
    api_port = int(values.get("API_PORT", "8000"))
    project_name = values.get("AXORA_INSTANCE") or COMPOSE_PROJECT_NAME
    api_url = f"http://127.0.0.1:{api_port}"

    publish_progress(
        progress_callback,
        phase="installation",
        status="started",
        message="Recréation des services avec la nouvelle configuration…",
    )
    compose = _compose_command(env_path, project_name)
    _run_compose(
        [
            *compose,
            "up", "--detach", "--wait",
            "--wait-timeout", str(startup_timeout),
            "db", "api",
        ],
        cwd=root,
        timeout=startup_timeout + 30,
    )
    _wait_api_ready(api_url, readiness_timeout)
    publish_progress(
        progress_callback,
        phase="installation",
        status="completed",
        message="Services redémarrés et prêts.",
    )
    return api_url


def record_llm_provider(state_path: Path, provider: str, model: str | None) -> None:
    """Persist the active LLM provider in install state (never the API key)."""
    state = _load_state(state_path)
    state["llm"] = {"provider": provider, "model": model or ""}
    _save_state(state_path, state)


def _run_compose(command: list[str], *, cwd: Path, timeout: int) -> subprocess.CompletedProcess[bytes]:
    result = _run(command, cwd=cwd, timeout=timeout)
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise DemoInstallError(f"La commande Docker Compose a échoué. {detail[:1000]}")
    return result


def _check_docker(cwd: Path) -> str:
    result = _run(
        ["docker", "info", "--format", "{{.ServerVersion}}"],
        cwd=cwd,
        timeout=15,
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise DemoInstallError(
            "Docker est installé mais son daemon est inaccessible. "
            f"Vérifiez son état et les permissions de l'utilisateur. {detail[:500]}"
        )
    return result.stdout.decode("utf-8", errors="replace").strip()


def _check_compose(cwd: Path) -> str:
    result = _run(
        ["docker", "compose", "version", "--short"],
        cwd=cwd,
        timeout=15,
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise DemoInstallError(
            f"Le plugin Docker Compose est inaccessible. {detail[:500]}"
        )
    return result.stdout.decode("utf-8", errors="replace").strip()
