import argparse
import asyncio
import sys
from pathlib import Path
from axora.progress import ProgressEvent, publish_progress


def _display_progress(event: ProgressEvent) -> None:
    marker = "[!]" if event.type == "error" or event.status == "failed" else "[*]"
    print(f"{marker} {event.message}", flush=True)


def run_introspect(args: argparse.Namespace) -> None:
    """Executes database schema reverse-engineering into a semantic model YAML."""
    from axora.extensions.bdd.introspector import introspect_live_db, introspect_sql_file

    publish_progress(
        _display_progress,
        phase="bootstrap",
        status="started",
        message="Préparation de l'introspection du modèle…",
    )
    print("=" * 60)
    print("   AXORA SCHEMA INTROSPECTION & REVERSE-ENGINEERING")
    print("=" * 60)

    if args.sql_file:
        sql_path = Path(args.sql_file)
        if not sql_path.is_file():
            print(f"[!] Error: SQL file not found at {sql_path.absolute()}")
            sys.exit(1)

        model_name = args.name or sql_path.stem
        output_yaml = args.output or f"src/axora/semantic/definitions/{model_name}.yaml"

        publish_progress(
            _display_progress,
            phase="installation",
            status="started",
            message="Analyse du fichier SQL…",
        )
        print(f"[*] Parsing SQL DDL file: {sql_path}")
        print(f"[*] Target Model Name:   {model_name}")
        manifest = introspect_sql_file(sql_path, output_yaml=output_yaml, model_name=model_name)

    elif args.db_url:
        model_name = args.name or "live_db"
        output_yaml = args.output or f"src/axora/semantic/definitions/{model_name}.yaml"

        publish_progress(
            _display_progress,
            phase="installation",
            status="started",
            message="Connexion à la base et inspection du schéma…",
        )
        print(f"[*] Introspecting Live Database: {args.db_url}")
        print(f"[*] Target Model Name:          {model_name}")
        manifest = introspect_live_db(args.db_url, output_yaml=output_yaml, model_name=model_name)

    else:
        print("[!] Error: Either --sql-file or --db-url must be provided.")
        sys.exit(1)

    entities = manifest.get("model", {}).get("entities", {})
    print(f"[+] Introspection successful!")
    print(f"[+] Generated {len(entities)} semantic entities:")
    for entity_name, entity_def in sorted(entities.items()):
        storage_table = entity_def.get("storage", {}).get("table", "")
        rels = list(entity_def.get("relationships", {}).keys())
        print(f"    - {entity_name:18} (table: {storage_table:18} | {len(rels)} relationships)")

    print(f"\n[+] Manifest written to: {Path(output_yaml).resolve()}")
    print("=" * 60)
    publish_progress(
        _display_progress,
        phase="installation",
        status="completed",
        message="Introspection terminée ; le manifeste sémantique est prêt.",
    )


def run_mysql_install(args: argparse.Namespace) -> None:
    from axora.setup.mysql_install import (
        MysqlInstallError,
        build_mysql_install_plan,
        check_compose,
        check_docker,
        install_mysql_from_dump,
    )

    try:
        publish_progress(
            _display_progress,
            phase="installation",
            status="started",
            message="Validation du plan d'installation…",
        )
        if not 1024 <= args.port <= 65535 or not 1024 <= args.api_port <= 65535:
            raise MysqlInstallError("Les ports locaux doivent être compris entre 1024 et 65535.")
        if args.port == args.api_port:
            raise MysqlInstallError("Les ports MySQL et API doivent être différents.")
        if args.startup_timeout <= 0 or args.import_timeout <= 0:
            raise MysqlInstallError("Les délais d'attente doivent être positifs.")
        plan = build_mysql_install_plan(
            sql_file=args.sql_file,
            database_name=args.database,
            model_name=args.name,
            manifest_path=args.output,
            overwrite=args.overwrite,
        )
        publish_progress(
            _display_progress,
            phase="installation",
            status="completed",
            message="Plan d'installation validé.",
        )
        print("Plan d'installation Axora — MySQL")
        print(f"- Fichier SQL : {plan.sql_file}")
        print(f"- Tables détectées : {plan.table_count}")
        print(f"- Base cible neuve : {plan.database_name}")
        print(f"- Manifeste : {plan.manifest_path}")
        print(f"- Image Docker : mysql:8.4")
        print("- Fichier Compose : compose.yaml (service mysql et API Axora)")
        print("- Image API : construite depuis le Dockerfile du dépôt.")
        print("- Les services MySQL et API sont gérés par le projet Compose Axora.")
        print("- Aucun conteneur ou volume existant ne sera supprimé.")

        docker_version = check_docker()
        compose_version = check_compose()
        print(f"Docker {docker_version} et Compose {compose_version} accessibles.")
        if args.plan:
            print("Mode plan : aucune ressource n'a été créée ni modifiée.")
            return

        if not args.yes:
            try:
                answer = input(
                    "Confirmez-vous le démarrage du conteneur MySQL et l'exécution "
                    "de ce fichier SQL dans cette base neuve ? [oui/Non] "
                ).strip().lower()
            except EOFError as exc:
                raise MysqlInstallError(
                    "Confirmation interactive indisponible. Relancez avec --yes "
                    "uniquement si vous acceptez le plan affiché."
                ) from exc
            if answer not in ("oui", "o", "yes", "y"):
                print("Installation annulée ; aucune ressource n'a été créée.")
                return

        result = install_mysql_from_dump(
            plan,
            host_port=args.port,
            api_port=args.api_port,
            startup_timeout=args.startup_timeout,
            import_timeout=args.import_timeout,
            state_dir=args.state_dir,
            overwrite=args.overwrite,
            progress_callback=_display_progress,
        )
        print("Installation de la base MySQL terminée.")
        print(f"- Hôte/port local : 127.0.0.1:{args.port}")
        print(f"- Base : {result.database_name}")
        print("- Conteneurs : axora_mysql et axora_api_mysql (Compose)")
        print("- Volume MySQL persistant : axora_axora-mysql-data")
        print(f"- Manifeste sémantique : {result.manifest_path}")
        print(f"- Configuration privée : {result.state_path} (permissions 0600)")
        print(f"- API Axora : {result.api_url}")
        if result.reused_database:
            print("- Base déjà importée : dump non réexécuté, services Compose réutilisés.")
        _configure_mysql_llm(args, result)
    except MysqlInstallError as exc:
        publish_progress(
            _display_progress,
            phase="installation",
            event_type="error",
            status="failed",
            message="L'installation MySQL d'Axora a échoué.",
        )
        raise SystemExit(f"Échec installation MySQL : {exc}") from exc


def run_postgres_install(args: argparse.Namespace) -> None:
    """Import a PostgreSQL dump into an existing server and emit the API env file."""
    import os
    from axora.setup.postgres_install import (
        PostgresInstallError,
        build_postgres_install_plan,
        install_postgres_from_dump,
    )

    try:
        publish_progress(
            _display_progress,
            phase="installation",
            status="started",
            message="Validation du plan d'installation PostgreSQL…",
        )
        if not 1 <= args.port <= 65535 or not 1024 <= args.api_port <= 65535:
            raise PostgresInstallError("Ports invalides (1-65535, API ≥ 1024).")
        if args.from_scratch:
            if not args.manifest:
                raise PostgresInstallError("--from-scratch requiert --manifest <fichier.yaml>.")
            if args.sql_file:
                raise PostgresInstallError("--from-scratch et --sql-file sont mutuellement exclusifs.")
        elif not args.sql_file:
            raise PostgresInstallError("Fournissez --sql-file (dump) ou --from-scratch --manifest <yaml>.")
        password = args.password or os.environ.get("AXORA_PG_PASSWORD") or os.environ.get("PGPASSWORD")
        if not password:
            raise PostgresInstallError(
                "Mot de passe PostgreSQL requis : --password ou variable AXORA_PG_PASSWORD."
            )
        # --- Phase plan : validation + affichage (les deux modes) ---
        plan = None
        scratch_db_name = None
        if args.from_scratch:
            from pathlib import Path as _Path
            from axora.setup.postgres_install import _default_name
            manifest_path = _Path(args.manifest).expanduser()
            if not manifest_path.is_file():
                raise PostgresInstallError(f"Manifeste introuvable : {manifest_path}")
            scratch_db_name = args.database or _default_name(manifest_path)
            publish_progress(
                _display_progress,
                phase="installation",
                status="completed",
                message="Plan d'installation validé.",
            )
            print("Plan d'installation Axora — PostgreSQL from scratch")
            print(f"- Manifeste : {manifest_path}")
            print(f"- Base cible (créée si absente) : {scratch_db_name} @ {args.host}:{args.port}")
            print("- Le schéma du manifeste est appliqué (tables + colonnes).")
            confirm_target = f"le schéma de {manifest_path} dans la base '{scratch_db_name}'"
        else:
            plan = build_postgres_install_plan(
                sql_file=args.sql_file,
                database_name=args.database,
                model_name=args.name,
                manifest_path=args.output,
                overwrite=args.overwrite,
            )
            publish_progress(
                _display_progress,
                phase="installation",
                status="completed",
                message="Plan d'installation validé.",
            )
            print("Plan d'installation Axora — PostgreSQL")
            print(f"- Fichier SQL : {plan.sql_file}")
            print(f"- Base cible : {plan.database_name} @ {args.host}:{args.port}")
            print(f"- Manifeste : {plan.manifest_path or 'auto'}")
            print("- La base est créée si absente ; le dump est importé en une transaction.")
            confirm_target = f"{plan.sql_file} dans la base '{plan.database_name}'"

        if args.plan:
            print("Mode plan : aucune ressource n'a été créée ni modifiée.")
            return
        if not args.yes:
            try:
                answer = input(
                    f"Confirmez-vous l'installation de {confirm_target} ? [oui/Non] "
                ).strip().lower()
            except EOFError as exc:
                raise PostgresInstallError(
                    "Confirmation interactive indisponible. Relancez avec --yes "
                    "uniquement si vous acceptez le plan affiché."
                ) from exc
            if answer not in ("oui", "o", "yes", "y"):
                print("Installation annulée ; aucune ressource n'a été créée.")
                return

        # --- Phase exécution ---
        if args.from_scratch:
            from axora.setup.postgres_install import install_schema_from_scratch
            result = install_schema_from_scratch(
                args.manifest,
                database_name=scratch_db_name,
                host=args.host,
                port=args.port,
                user=args.user,
                password=password,
                admin_dbname=args.admin_db,
                state_dir=args.state_dir,
                llm_provider=args.llm_provider,
                llm_model=args.llm_model,
                llm_api_key=args.llm_key,
                llm_base_url=args.llm_base_url,
                seed=args.seed,
                seed_per_entity=args.seed_per_entity,
                progress_callback=_display_progress,
            )
        else:
            result = install_postgres_from_dump(
                plan,
                host=args.host,
                port=args.port,
                user=args.user,
                password=password,
                admin_dbname=args.admin_db,
                api_port=args.api_port,
                state_dir=args.state_dir,
                import_timeout=args.import_timeout,
                llm_provider=args.llm_provider,
                llm_model=args.llm_model,
                llm_api_key=args.llm_key,
                llm_base_url=args.llm_base_url,
                progress_callback=_display_progress,
            )
        print("Installation PostgreSQL terminée.")
        print(f"- Base : {result.database_name}")
        print(f"- Manifeste : {result.manifest_path}")
        print(f"- Fichier env API (protgé) : {result.env_path}")
        print()
        print("Pour démarrer l'API :")
        print(f"  set -a && . {result.env_path} && set +a")
        print(f"  PYTHONPATH=src python -m uvicorn axora.main:app --port {args.api_port}")
    except PostgresInstallError as exc:
        print(f"[!] {exc}")
        raise SystemExit(1)


def run_install(args: argparse.Namespace) -> None:
    """Environment inventory, install plan and demo-profile bootstrapper."""
    from axora.extensions.environment.planner import build_install_plan
    from axora.extensions.environment.report import (
        build_environment_report,
        render_check_report,
        render_install_plan,
    )

    publish_progress(
        _display_progress,
        phase="installation",
        status="started",
        message="Analyse de l'environnement et du projet Axora…",
    )
    report = build_environment_report()
    publish_progress(
        _display_progress,
        phase="installation",
        status="completed",
        message="Inventaire terminé.",
    )

    if getattr(args, "demo", False):
        _run_demo_install(args, report)
        return

    if args.check:
        print(render_check_report(report))
        if not report.compatible:
            raise SystemExit(1)
        return

    plan = build_install_plan(report, mysql_profile=args.mysql)
    print(render_install_plan(plan))


def _run_demo_install(args: argparse.Namespace, report) -> None:
    from axora.extensions.environment.report import render_install_plan
    from axora.setup.demo_install import DemoInstallError, install_demo
    from axora.extensions.environment.planner import build_install_plan

    if args.mysql:
        raise SystemExit(
            "--demo et --mysql sont mutuellement exclusifs : le profil démo "
            "démarre uniquement PostgreSQL et l'API. Utilisez install-mysql "
            "pour le profil MySQL."
        )

    plan = build_install_plan(report)
    print(render_install_plan(plan))
    if not report.compatible:
        print("Installation interrompue : des prérequis sont bloqués (voir ci-dessus).")
        raise SystemExit(1)

    if not args.yes:
        try:
            answer = input(
                "Confirmez-vous le démarrage des services Axora "
                "(PostgreSQL et API) avec la configuration locale générée ? [oui/Non] "
            ).strip().lower()
        except EOFError as exc:
            raise DemoInstallError(
                "Confirmation interactive indisponible. Relancez avec --yes "
                "uniquement si vous acceptez le plan affiché."
            ) from exc
        if answer not in ("oui", "o", "yes", "y"):
            print("Installation annulée ; aucune ressource n'a été créée.")
            return

    def _approve_existing_schema(diff_text: str) -> bool:
        print("La base PostgreSQL contient déjà des tables. Diff prévu :")
        print(diff_text)
        try:
            answer = input(
                "Appliquer ces modifications sur la base existante ? [oui/Non] "
            ).strip().lower()
        except EOFError:
            return False
        return answer in ("oui", "o", "yes", "y")

    try:
        result = install_demo(
            api_port=args.api_port,
            postgres_port=args.postgres_port,
            ports_explicit=(
                args.api_port != 8000 or args.postgres_port != 5432
            ),
            startup_timeout=args.startup_timeout,
            readiness_timeout=args.readiness_timeout,
            state_dir=args.state_dir,
            instance=getattr(args, "instance", "axora"),
            instance_explicit=getattr(args, "instance", "axora") != "axora",
            seed=getattr(args, "seed", False),
            approve_existing_schema=_approve_existing_schema,
            progress_callback=_display_progress,
        )
    except DemoInstallError as exc:
        publish_progress(
            _display_progress,
            phase="installation",
            event_type="error",
            status="failed",
            message="L'installation démo d'Axora a échoué.",
        )
        raise SystemExit(f"Échec installation Axora : {exc}") from exc

    print("Installation Axora (profil démo) terminée.")
    print(f"- API Axora      : {result.api_url}")
    print(f"- Documentation  : {result.docs_url}")
    print(f"- Table de bord  : {result.api_url}/ui")
    print(f"- Santé détaillée: {result.api_url}/health/components")
    print(f"- Configuration  : {result.env_file} (permissions 0600, non affichée)")
    print(f"- État local     : {result.state_path} (aucun secret enregistré)")
    if result.reused_installation:
        print("- Installation existante réutilisée : configuration et volumes conservés.")
    _configure_llm(args, result)


def _configure_mysql_llm(args: argparse.Namespace, result) -> None:
    import getpass
    import os

    from axora.setup.llm_setup import (
        get_provider_spec,
        test_provider_connectivity,
    )
    from axora.setup.mysql_install import MysqlInstallError, configure_mysql_llm

    provider = getattr(args, "llm_provider", None)
    if provider is None:
        provider = "mock" if args.yes else _choose_llm_provider()

    try:
        spec = get_provider_spec(provider)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc

    api_key = os.environ.get("AXORA_LLM_API_KEY", "")
    if spec.key_required and not api_key and not args.yes:
        try:
            api_key = getpass.getpass(
                f"Clé API {spec.label} (saisie masquée, jamais affichée ni journalisée) : "
            ).strip()
        except EOFError:
            api_key = ""
    model = getattr(args, "llm_model", None) or spec.default_model
    base_url = getattr(args, "llm_base_url", None)

    if spec.name == "openai-compatible" and (not model or not (base_url or spec.default_base_url)):
        print(
            "- Fournisseur LLM : openai-compatible exige --llm-model et "
            "--llm-base-url (ex. https://openrouter.ai/api/v1). "
            "Mode démo (mock) conservé."
        )
        return

    if spec.key_required and not api_key:
        print(
            "- Fournisseur LLM : aucune clé fournie ; mode démo (mock) conservé. "
            "Relancez avec AXORA_LLM_API_KEY ou une saisie interactive."
        )
        return

    if spec.name != "mock":
        ok, detail = test_provider_connectivity(
            spec, api_key=api_key or None, base_url=base_url
        )
        if not ok:
            print(
                f"- Fournisseur LLM : connectivité impossible ({detail}). "
                "Mode démo (mock) conservé ; vérifiez la clé et le réseau puis relancez."
            )
            return

    try:
        provider_name, chosen_model = configure_mysql_llm(
            state_dir=result.state_path.parent,
            provider=spec.name,
            model=model,
            api_key=api_key or None,
            base_url=base_url,
            startup_timeout=getattr(args, "startup_timeout", 180),
            progress_callback=_display_progress,
        )
    except MysqlInstallError as exc:
        raise SystemExit(f"Échec configuration LLM : {exc}") from exc

    if provider_name == "mock":
        print(
            "- Fournisseur LLM : mock (mode démo). Aucune clé externe n'a été "
            "configurée ; relancez avec --llm-provider pour activer un modèle réel."
        )
    else:
        print(
            f"- Fournisseur LLM : {provider_name} (modèle : {chosen_model}) — "
            "connectivité vérifiée, API MySQL redémarrée."
        )


def _choose_llm_provider() -> str:
    from axora.setup.llm_setup import PROVIDER_SPECS

    print("\n-- Fournisseur LLM --")
    for index, spec in enumerate(PROVIDER_SPECS.values(), start=1):
        print(f"  {index}. {spec.label}")
    try:
        answer = input("Choisissez un fournisseur [1/Entrée = mode démo] : ").strip()
    except EOFError:
        return "mock"
    if not answer:
        return "mock"
    try:
        return list(PROVIDER_SPECS.values())[int(answer) - 1].name
    except (ValueError, IndexError):
        print("Choix invalide : mode démo conservé.")
        return "mock"


def _configure_llm(args: argparse.Namespace, result) -> None:
    import getpass
    import os

    from axora.setup.demo_install import (
        DemoInstallError,
        record_llm_provider,
        restart_demo_services,
    )
    from axora.setup.llm_setup import (
        env_updates_for_provider,
        get_provider_spec,
        test_provider_connectivity,
        upsert_env_values,
    )

    provider = getattr(args, "llm_provider", None)
    if provider is None:
        provider = "mock" if args.yes else _choose_llm_provider()

    try:
        spec = get_provider_spec(provider)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc

    if spec.name == "mock":
        record_llm_provider(result.state_path, "mock", None)
        print(
            "- Fournisseur LLM : mock (mode démo). Aucune clé externe n'a été "
            "configurée ; relancez avec --llm-provider pour activer un modèle réel."
        )
        return

    api_key = os.environ.get("AXORA_LLM_API_KEY", "")
    if not api_key and not args.yes:
        try:
            api_key = getpass.getpass(
                f"Clé API {spec.label} (saisie masquée, jamais affichée ni journalisée) : "
            ).strip()
        except EOFError:
            api_key = ""
    model = getattr(args, "llm_model", None) or spec.default_model
    base_url = getattr(args, "llm_base_url", None)

    if spec.name == "openai-compatible" and (not model or not (base_url or spec.default_base_url)):
        print(
            "- Fournisseur LLM : openai-compatible exige --llm-model et "
            "--llm-base-url (ex. https://openrouter.ai/api/v1). "
            "Mode démo (mock) conservé."
        )
        record_llm_provider(result.state_path, "mock", None)
        return

    if spec.key_required and not api_key:
        print(
            "- Fournisseur LLM : aucune clé fournie ; mode démo (mock) conservé. "
            "Relancez avec AXORA_LLM_API_KEY ou une saisie interactive."
        )
        record_llm_provider(result.state_path, "mock", None)
        return

    ok, detail = test_provider_connectivity(
        spec, api_key=api_key or None, base_url=base_url
    )
    if not ok:
        print(
            f"- Fournisseur LLM : connectivité impossible ({detail}). "
            "Mode démo (mock) conservé ; vérifiez la clé et le réseau puis relancez."
        )
        record_llm_provider(result.state_path, "mock", None)
        return

    try:
        updates = env_updates_for_provider(
            spec, api_key=api_key or None, model=model, base_url=base_url
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    try:
        upsert_env_values(result.env_file, updates)
        restart_demo_services(
            result.env_file,
            startup_timeout=args.startup_timeout,
            readiness_timeout=args.readiness_timeout,
            progress_callback=_display_progress,
        )
    except DemoInstallError as exc:
        raise SystemExit(f"Échec redémarrage après configuration LLM : {exc}") from exc

    record_llm_provider(result.state_path, spec.name, model)
    print(f"- Fournisseur LLM : {spec.name} (modèle : {model}) — connectivité vérifiée.")


async def run_cli(model_file: str | None = None):
    from axora.agent.runtime import AgentRuntime
    from axora.config import settings
    from axora.data.database import AsyncSessionLocal
    from axora.data.dynamic_models import build_dynamic_tables
    from axora.llm.provider import get_llm_adapter
    from axora.semantic.service import SemanticModelService
    from axora.tools.create_record import CreateRecordTool
    from axora.tools.design_model import DesignModelTool
    from axora.tools.discover_model import DiscoverModelTool
    from axora.tools.evolve_schema import EvolveSchemaTool
    from axora.tools.install_domain import InstallDomainTool
    from axora.tools.installation_status import InstallationStatusTool
    from axora.tools.query_data import QueryDataTool
    from axora.tools.registry import ToolRegistry
    from axora.tools.update_record import UpdateRecordTool

    publish_progress(
        _display_progress,
        phase="bootstrap",
        status="started",
        message="Chargement du fournisseur de langage…",
    )
    llm_adapter = get_llm_adapter()
    publish_progress(
        _display_progress,
        phase="bootstrap",
        status="completed",
        message="Fournisseur de langage prêt.",
    )

    print("=" * 60)
    print("   AXORA INTERACTIVE CLI — From intent to action.")
    print("=" * 60)
    print(f"[*] Loaded Provider: {llm_adapter.provider_name}")
    print(f"[*] Loaded Model:    {llm_adapter.model_name}")

    yaml_path = Path(model_file or "src/axora/semantic/definitions/gestion_paroissiale.yaml")
    if not yaml_path.is_file():
        print(f"[!] Error: Semantic model file not found at {yaml_path}")
        sys.exit(1)

    publish_progress(
        _display_progress,
        phase="bootstrap",
        status="started",
        message="Chargement du modèle sémantique…",
    )
    semantic_service = SemanticModelService.from_yaml(yaml_path)
    build_dynamic_tables(semantic_service)
    publish_progress(
        _display_progress,
        phase="bootstrap",
        status="completed",
        message="Modèle sémantique et tables prêts.",
    )

    publish_progress(
        _display_progress,
        phase="bootstrap",
        status="started",
        message="Enregistrement des outils de l'agent…",
    )
    registry = ToolRegistry()
    registry.register(DiscoverModelTool(semantic_service))
    registry.register(QueryDataTool(semantic_service, AsyncSessionLocal))
    registry.register(CreateRecordTool(semantic_service, AsyncSessionLocal))
    registry.register(UpdateRecordTool(semantic_service, AsyncSessionLocal))
    registry.register(DesignModelTool())
    registry.register(EvolveSchemaTool(semantic_service))
    registry.register(InstallDomainTool(semantic_service, AsyncSessionLocal))
    registry.register(InstallationStatusTool())
    publish_progress(
        _display_progress,
        phase="bootstrap",
        status="completed",
        message="Outils enregistrés.",
    )

    runtime = AgentRuntime(tool_registry=registry, llm_adapter=llm_adapter)
    publish_progress(
        _display_progress,
        phase="bootstrap",
        event_type="completed",
        status="completed",
        message="Axora est prêt à recevoir vos demandes.",
    )

    print(f"[*] Semantic Model:  {semantic_service.model_name} (v{semantic_service.version})")
    print(f"[*] Registered Tools: {[t.name for t in registry.list_tools()]}")
    print("-" * 60)
    print("Tapez vos intentions métier ou 'exit' pour quitter.\n")

    history: list[dict[str, str]] = []

    while True:
        try:
            user_input = input("Axora User > ").strip()
            if not user_input:
                continue
            if user_input.lower() in ("exit", "quit", "q"):
                print("[*] Fermeture du CLI Axora. Au revoir!")
                break

            print("[*] Traitement par le Runtime Agent...")
            response = await runtime.process_intent(
                user_input,
                history=history,
                progress_callback=_display_progress,
                inherit_session_state=True,
            )

            print(f"\nAxora Agent > {response}\n")
            print("-" * 60)

            history.append({"role": "user", "content": user_input})
            history.append({"role": "assistant", "content": response})

        except (KeyboardInterrupt, EOFError):
            print("\n[*] Fermeture du CLI Axora.")
            break


def main():
    parser = argparse.ArgumentParser(description="Axora CLI — Conversational Agent and Introspection Platform")
    subparsers = parser.add_subparsers(dest="subcommand")

    # Introspect subcommand
    parser_introspect = subparsers.add_parser("introspect", help="Reverse-engineer SQL schema into a semantic model YAML")
    source_group = parser_introspect.add_mutually_exclusive_group(required=True)
    source_group.add_argument("--sql-file", type=str, help="Path to SQL dump or DDL file")
    source_group.add_argument("--db-url", type=str, help="Live database connection string")
    parser_introspect.add_argument("--output", "-o", type=str, help="Path to write generated YAML manifest")
    parser_introspect.add_argument("--name", "-n", type=str, help="Semantic model identifier")

    parser_install = subparsers.add_parser(
        "install-mysql",
        help="Create an isolated MySQL container, import a SQL dump, and generate its semantic manifest",
    )
    parser_install.add_argument("--sql-file", required=True, help="MySQL-compatible SQL dump to import")
    parser_install.add_argument("--database", help="Target database name (default: derived from the SQL filename)")
    parser_install.add_argument("--name", "-n", help="Semantic model name (default: derived from the SQL filename)")
    parser_install.add_argument("--output", "-o", help="Path for the generated YAML manifest")
    parser_install.add_argument("--port", type=int, default=3307, help="Loopback host port for MySQL (default: 3307)")
    parser_install.add_argument("--api-port", type=int, default=8001, help="Loopback host port for the MySQL-backed API (default: 8001)")
    parser_install.add_argument("--state-dir", help="Directory for protected local installation state")
    parser_install.add_argument("--startup-timeout", type=int, default=180, help="MySQL startup timeout in seconds")
    parser_install.add_argument("--import-timeout", type=int, default=1800, help="SQL import timeout in seconds")
    parser_install.add_argument("--plan", action="store_true", help="Validate prerequisites and show the plan without changes")
    parser_install.add_argument("--yes", action="store_true", help="Confirm Docker startup and SQL import without prompting")
    parser_install.add_argument("--overwrite", action="store_true", help="Allow replacing an existing manifest file")
    parser_install.add_argument("--llm-provider", choices=["mock", "groq", "nvidia", "gemini", "openai", "openai-compatible", "ollama"], help="Fournisseur LLM à configurer après l'installation")
    parser_install.add_argument("--llm-model", help="Modèle LLM (défaut : modèle recommandé du fournisseur)")
    parser_install.add_argument("--llm-base-url", help="URL de base du fournisseur LLM (ex. Ollama joint depuis Docker : http://172.22.0.1:11434/v1)")

    parser_install_pg = subparsers.add_parser(
        "install-postgres",
        help="Import a PostgreSQL SQL dump into an existing server and generate its semantic manifest",
    )
    parser_install_pg.add_argument("--sql-file", help="PostgreSQL-compatible SQL dump to import")
    parser_install_pg.add_argument("--from-scratch", action="store_true", help="AX-10 : aucune base initiale — crée le schéma depuis un manifeste sémantique")
    parser_install_pg.add_argument("--manifest", help="Chemin du manifeste YAML (requis avec --from-scratch)")
    parser_install_pg.add_argument("--database", help="Target database name (default: derived from the SQL filename)")
    parser_install_pg.add_argument("--name", "-n", help="Semantic model name (default: derived from the SQL filename)")
    parser_install_pg.add_argument("--output", "-o", help="Path for the generated YAML manifest")
    parser_install_pg.add_argument("--host", default="127.0.0.1", help="PostgreSQL host (default: 127.0.0.1)")
    parser_install_pg.add_argument("--port", type=int, default=5432, help="PostgreSQL port (default: 5432)")
    parser_install_pg.add_argument("--user", required=True, help="PostgreSQL user (must be able to CREATE DATABASE)")
    parser_install_pg.add_argument("--password", help="PostgreSQL password (or env AXORA_PG_PASSWORD)")
    parser_install_pg.add_argument("--admin-db", default="postgres", help="Admin database for CREATE DATABASE (default: postgres)")
    parser_install_pg.add_argument("--api-port", type=int, default=8000, help="Port announced for the API (default: 8000)")
    parser_install_pg.add_argument("--state-dir", help="Directory for protected local installation state")
    parser_install_pg.add_argument("--import-timeout", type=int, default=1800, help="SQL import timeout in seconds")
    parser_install_pg.add_argument("--seed", action="store_true", help="AX-10 : générer des données de démonstration cohérentes avec le manifeste (from-scratch, base vide)")
    parser_install_pg.add_argument("--seed-per-entity", type=int, default=5, help="Enregistrements par entité pour --seed (défaut : 5)")
    parser_install_pg.add_argument("--plan", action="store_true", help="Validate and show the plan without changes")
    parser_install_pg.add_argument("--yes", action="store_true", help="Skip the confirmation prompt")
    parser_install_pg.add_argument("--overwrite", action="store_true", help="Allow replacing an existing manifest file")
    parser_install_pg.add_argument("--llm-provider", choices=["mock", "groq", "nvidia", "gemini", "openai", "openai-compatible", "ollama"], help="Fournisseur LLM à configurer pour l'API")
    parser_install_pg.add_argument("--llm-model", help="Modèle LLM")
    parser_install_pg.add_argument("--llm-key", help="Clé API LLM (écrite dans le fichier env protégé)")
    parser_install_pg.add_argument("--llm-base-url", help="URL de base du fournisseur LLM")

    parser_install_env = subparsers.add_parser(
        "install",
        help="Inventaire en lecture seule de l'environnement et plan d'installation",
    )
    install_mode = parser_install_env.add_mutually_exclusive_group(required=True)
    install_mode.add_argument(
        "--check",
        action="store_true",
        help="Afficher l'état des prérequis sans rien modifier (code de sortie 1 si bloqué)",
    )
    install_mode.add_argument(
        "--plan",
        action="store_true",
        help="Afficher le plan d'installation détaillé sans rien modifier",
    )
    install_mode.add_argument(
        "--demo",
        action="store_true",
        help="Exécuter l'installation du profil démo (PostgreSQL + API) après confirmation",
    )
    parser_install_env.add_argument(
        "--mysql",
        action="store_true",
        help="Inclure le profil MySQL (import de dump et API dédiée) dans le plan",
    )
    parser_install_env.add_argument("--api-port", type=int, default=8000, help="Port local de l'API (défaut : 8000)")
    parser_install_env.add_argument("--postgres-port", type=int, default=5432, help="Port local de PostgreSQL (défaut : 5432)")
    parser_install_env.add_argument("--startup-timeout", type=int, default=300, help="Délai de démarrage des services en secondes")
    parser_install_env.add_argument("--readiness-timeout", type=int, default=120, help="Délai d'attente de /health/ready en secondes")
    parser_install_env.add_argument("--state-dir", help="Dossier de configuration et d'état local protégé")
    parser_install_env.add_argument("--yes", action="store_true", help="Confirmer le démarrage sans invite interactive")
    parser_install_env.add_argument("--seed", action="store_true", help="Charger les données de démonstration (base neuve uniquement)")
    parser_install_env.add_argument("--llm-provider", choices=["mock", "groq", "nvidia", "gemini", "openai", "openai-compatible", "ollama"], help="Fournisseur LLM à configurer après l'installation")
    parser_install_env.add_argument("--llm-model", help="Modèle LLM (défaut : modèle recommandé du fournisseur)")
    parser_install_env.add_argument("--llm-base-url", help="URL de base du fournisseur LLM (requis pour openai-compatible et Ollama dans Docker)")
    parser_install_env.add_argument("--instance", default="axora", help="Nom d'instance Compose pour une installation parallèle (défaut : axora)")

    # Chat subcommand
    parser_chat = subparsers.add_parser("chat", help="Start conversational agent CLI")
    parser_chat.add_argument("--model-file", "-m", type=str, default="src/axora/semantic/definitions/gestion_paroissiale.yaml", help="Path to semantic model YAML")

    args = parser.parse_args()

    if args.subcommand == "introspect":
        run_introspect(args)
    elif args.subcommand == "install-mysql":
        run_mysql_install(args)
    elif args.subcommand == "install-postgres":
        run_postgres_install(args)
    elif args.subcommand == "install":
        run_install(args)
    else:
        model_file = getattr(args, "model_file", None)
        asyncio.run(run_cli(model_file))


if __name__ == "__main__":
    main()
