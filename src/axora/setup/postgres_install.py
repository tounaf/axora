"""Installation PostgreSQL dédiée : dump SQL → base importée → manifeste → env API.

Contrairement à `install-mysql` ( orchestrateur Docker ), ce module cible un
PostgreSQL **déjà accessible** (local, Docker, managé) : il introspecte le
dump, crée la base si besoin, importe le SQL via psycopg3 et écrit un fichier
d'environnement protégé pour lancer l'API Axora.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote_plus

import psycopg

from axora.extensions.bdd.introspector import introspect_sql_file
from axora.progress import ProgressCallback, publish_progress
from axora.setup.private_files import ensure_private_dir, write_private_file

DEFAULT_STATE_DIR = Path.home() / ".config" / "axora" / "installations"
_PG_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
_PSQL_META = re.compile(r"^\\", re.MULTILINE)


class PostgresInstallError(RuntimeError):
    """Raised when the PostgreSQL installation workflow cannot continue safely."""


@dataclass(frozen=True)
class PostgresInstallPlan:
    sql_file: Path
    database_name: str
    model_name: str
    manifest_path: Path | None


@dataclass(frozen=True)
class PostgresInstallResult:
    database_name: str
    manifest_path: Path | None
    env_path: Path
    api_url: str


def _identifier(value: str, label: str) -> str:
    if not _PG_IDENTIFIER.fullmatch(value):
        raise PostgresInstallError(
            f"Nom de {label} invalide : 1-63 caractères [A-Za-z0-9_], "
            "commençant par une lettre ou '_' (identifiant PostgreSQL)."
        )
    return value


def _default_name(sql_file: Path) -> str:
    stem = re.sub(r"[^A-Za-z0-9_]", "_", sql_file.stem).lower()
    if not stem or not (stem[0].isalpha() or stem[0] == "_"):
        stem = f"axora_{stem}"
    return stem[:63]


def build_postgres_install_plan(
    sql_file: str | Path,
    database_name: str | None = None,
    model_name: str | None = None,
    manifest_path: str | Path | None = None,
    overwrite: bool = False,
) -> PostgresInstallPlan:
    source = Path(sql_file).expanduser()
    if not source.is_file():
        raise PostgresInstallError(f"Fichier SQL introuvable : {source}")
    name = _identifier(database_name or _default_name(source), "base de données")
    model = _identifier(model_name or name, "modèle sémantique")
    manifest = Path(manifest_path).expanduser() if manifest_path else None
    if manifest is not None and manifest.exists() and not overwrite:
        raise PostgresInstallError(
            f"Manifeste existant : {manifest} (utilisez --overwrite pour remplacer)."
        )
    return PostgresInstallPlan(
        sql_file=source,
        database_name=name,
        model_name=model,
        manifest_path=manifest,
    )


def _connect_kwargs(host: str, port: int, user: str, password: str, dbname: str) -> dict:
    return {
        "host": host,
        "port": port,
        "user": user,
        "password": password,
        "dbname": dbname,
        "connect_timeout": 15,
    }


def _database_exists(conn: psycopg.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone()
    return row is not None


def install_postgres_from_dump(
    plan: PostgresInstallPlan,
    *,
    host: str = "127.0.0.1",
    port: int = 5432,
    user: str,
    password: str,
    admin_dbname: str = "postgres",
    api_port: int = 8000,
    state_dir: Path | None = None,
    import_timeout: int = 1800,
    llm_provider: str | None = None,
    llm_model: str | None = None,
    llm_api_key: str | None = None,
    llm_base_url: str | None = None,
    progress_callback: ProgressCallback | None = None,
) -> PostgresInstallResult:
    """Introspect the dump, create/import the database, write the API env file."""
    _identifier(user, "utilisateur")
    _identifier(admin_dbname, "base d'administration")

    # 1. Semantic manifest
    publish_progress(progress_callback, phase="installation", status="started",
                     message="Génération du manifeste sémantique…")
    manifest_path = plan.manifest_path or Path("manifest") / f"{plan.model_name}.yaml"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    introspect_sql_file(plan.sql_file, output_yaml=manifest_path, model_name=plan.model_name)
    publish_progress(progress_callback, phase="installation", status="completed",
                     message=f"Manifeste généré : {manifest_path}")

    # 2. Ensure target database exists
    _ensure_database(host, port, user, password, admin_dbname, plan.database_name,
                     progress_callback=progress_callback)

    # 3. Import dump (psycopg3 exécute les scripts multi-statements)
    publish_progress(progress_callback, phase="installation", status="started",
                     message="Import du dump SQL en cours…")
    sql_text = _PSQL_META.sub("", plan.sql_file.read_text(encoding="utf-8", errors="replace"))
    db_kwargs = _connect_kwargs(host, port, user, password, plan.database_name)
    with psycopg.connect(**db_kwargs, autocommit=False) as db:
        db.execute(sql_text)
        db.commit()
    publish_progress(progress_callback, phase="installation", status="completed",
                     message="Import terminé.")

    # 4. Protected env file for the API
    env_path = _write_api_env(
        state_dir=state_dir,
        model_name=plan.model_name,
        manifest_path=manifest_path,
        host=host,
        port=port,
        user=user,
        password=password,
        database_name=plan.database_name,
        llm_provider=llm_provider,
        llm_model=llm_model,
        llm_api_key=llm_api_key,
        llm_base_url=llm_base_url,
    )

    return PostgresInstallResult(
        database_name=plan.database_name,
        manifest_path=manifest_path,
        env_path=env_path,
        api_url=f"http://127.0.0.1:{api_port}",
    )


def _ensure_database(
    host: str,
    port: int,
    user: str,
    password: str,
    admin_dbname: str,
    database_name: str,
    *,
    progress_callback: ProgressCallback | None = None,
) -> None:
    admin_kwargs = _connect_kwargs(host, port, user, password, admin_dbname)
    with psycopg.connect(**admin_kwargs, autocommit=True) as admin:
        if not _database_exists(admin, database_name):
            publish_progress(progress_callback, phase="installation", status="started",
                             message=f"Création de la base '{database_name}'…")
            admin.execute(f'CREATE DATABASE "{database_name}"')


def _write_api_env(
    *,
    state_dir: Path | None,
    model_name: str,
    manifest_path: Path,
    host: str,
    port: int,
    user: str,
    password: str,
    database_name: str,
    llm_provider: str | None,
    llm_model: str | None,
    llm_api_key: str | None,
    llm_base_url: str | None,
    schema_evolution: bool = False,
) -> Path:
    install_state_dir = Path(state_dir) if state_dir else DEFAULT_STATE_DIR
    ensure_private_dir(install_state_dir)
    env_path = install_state_dir / f"postgres-{model_name}.env"
    database_url = (
        "postgresql+psycopg://"
        f"{quote_plus(user)}:{quote_plus(password)}@{host}:{port}/{database_name}"
    )

    def _q(value: str) -> str:
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

    provider = (llm_provider or "mock").lower()
    env_lines = [
        f"DATABASE_URL={_q(database_url)}",
        f"SEMANTIC_MODEL_PATH={_q(str(manifest_path.resolve()))}",
        f"LLM_PROVIDER={_q(provider)}",
    ]
    if schema_evolution:
        env_lines.append("SCHEMA_EVOLUTION_ENABLED=true")
    provider_vars = {
        "groq": ("GROQ_API_KEY", "GROQ_MODEL", "GROQ_BASE_URL"),
        "nvidia": ("NVIDIA_API_KEY", "NVIDIA_MODEL", "NVIDIA_BASE_URL"),
        "gemini": ("GEMINI_API_KEY", "GEMINI_MODEL", "GEMINI_BASE_URL"),
        "openai": ("OPENAI_COMPAT_API_KEY", "OPENAI_COMPAT_MODEL", "OPENAI_COMPAT_BASE_URL"),
        "openai-compatible": ("OPENAI_COMPAT_API_KEY", "OPENAI_COMPAT_MODEL", "OPENAI_COMPAT_BASE_URL"),
        "ollama": ("OLLAMA_API_KEY", "OLLAMA_MODEL", "OLLAMA_BASE_URL"),
    }
    vars_ = provider_vars.get(provider)
    if vars_:
        key_var, model_var, url_var = vars_
        if llm_api_key:
            env_lines.append(f"{key_var}={_q(llm_api_key)}")
        if llm_model:
            env_lines.append(f"{model_var}={_q(llm_model)}")
        if llm_base_url:
            env_lines.append(f"{url_var}={_q(llm_base_url)}")
    elif llm_api_key:
        env_lines.append(f"LLM_API_KEY={_q(llm_api_key)}")
    if llm_model and not vars_:
        env_lines.append(f"LLM_MODEL={_q(llm_model)}")
    write_private_file(env_path, "\n".join(env_lines) + "\n")
    return env_path


def install_schema_from_scratch(
    manifest_path: str | Path,
    *,
    database_name: str,
    host: str = "127.0.0.1",
    port: int = 5432,
    user: str,
    password: str,
    admin_dbname: str = "postgres",
    state_dir: Path | None = None,
    llm_provider: str | None = None,
    llm_model: str | None = None,
    llm_api_key: str | None = None,
    llm_base_url: str | None = None,
    seed: bool = False,
    seed_per_entity: int = 5,
    progress_callback: ProgressCallback | None = None,
) -> PostgresInstallResult:
    """AX-10c.1 — Profil 3 : aucune base initiale.

    Crée la base PostgreSQL, applique le schéma du manifeste sémantique via
    DynamicSchemaMigrator (tables + colonnes), puis écrit le fichier env API.
    Le manifeste est une entrée (fichier YAML) — sa co-construction
    conversationnelle est le chantier AX-10a.
    """
    import asyncio

    from sqlalchemy.ext.asyncio import create_async_engine

    from axora.data.migrations import DynamicSchemaMigrator
    from axora.semantic.service import SemanticModelService

    manifest = Path(manifest_path).expanduser()
    if not manifest.is_file():
        raise PostgresInstallError(f"Manifeste introuvable : {manifest}")
    _identifier(database_name, "base de données")
    _identifier(user, "utilisateur")

    semantic_service = SemanticModelService.from_yaml(manifest)
    model_name = semantic_service.model_name or database_name

    _ensure_database(host, port, user, password, admin_dbname, database_name,
                     progress_callback=progress_callback)

    database_url = (
        "postgresql+psycopg://"
        f"{quote_plus(user)}:{quote_plus(password)}@{host}:{port}/{database_name}"
    )
    publish_progress(progress_callback, phase="installation", status="started",
                     message="Application du schéma depuis le manifeste…")

    async def _migrate() -> dict[str, list[str]]:
        engine = create_async_engine(database_url)
        try:
            migrator = DynamicSchemaMigrator(semantic_service, db_engine=engine)
            return await migrator.run_migrations()
        finally:
            await engine.dispose()

    actions = asyncio.run(_migrate())

    if seed:
        async def _seed() -> dict[str, int]:
            from sqlalchemy.ext.asyncio import AsyncSession
            from axora.data.generic_seed import seed_model
            engine = create_async_engine(database_url)
            try:
                async with AsyncSession(engine) as session:
                    counts = await seed_model(session, semantic_service, per_entity=seed_per_entity)
                    await session.commit()
                    return counts
            finally:
                await engine.dispose()

        seed_counts = asyncio.run(_seed())
        publish_progress(progress_callback, phase="installation", status="completed",
                         message=f"Seed démo : {sum(seed_counts.values())} enregistrement(s).")
    publish_progress(progress_callback, phase="installation", status="completed",
                     message=(
                         f"Schéma appliqué : {len(actions['created_tables'])} table(s) créée(s), "
                         f"{len(actions['added_columns'])} colonne(s) ajoutée(s)."
                     ))

    env_path = _write_api_env(
        state_dir=state_dir,
        model_name=model_name,
        manifest_path=manifest,
        host=host,
        port=port,
        user=user,
        password=password,
        database_name=database_name,
        llm_provider=llm_provider,
        llm_model=llm_model,
        llm_api_key=llm_api_key,
        llm_base_url=llm_base_url,
        schema_evolution=True,
    )

    return PostgresInstallResult(
        database_name=database_name,
        manifest_path=manifest,
        env_path=env_path,
        api_url="",
    )
