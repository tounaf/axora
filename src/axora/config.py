from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Central application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # API Settings
    PROJECT_NAME: str = "Axora"
    API_V1_PREFIX: str = "/api/v1"

    # Database Settings
    DATABASE_URL: str = "postgresql+psycopg://postgres:postgres@db:5432/axora"

    SEMANTIC_MODEL_PATH: str = "src/axora/semantic/definitions/gestion_paroissiale.yaml"

    # LLM Settings
    LLM_PROVIDER: str = "mock"  # Options: groq, nvidia, gemini, openai, anthropic, ollama, mock
    LLM_API_KEY: str = ""
    LLM_MODEL: str = "gpt-4o-mini"

    # Groq Specific Settings (Free Ultra-Fast API Tokens)
    GROQ_API_KEY: str = ""
    GROQ_BASE_URL: str = "https://api.groq.com/openai/v1"
    GROQ_MODEL: str = "openai/gpt-oss-20b"

    # NVIDIA NIM Specific Settings (Free API Tokens)
    NVIDIA_API_KEY: str = ""
    NVIDIA_BASE_URL: str = "https://integrate.api.nvidia.com/v1"
    NVIDIA_MODEL: str = "meta/llama-3.1-70b-instruct"

    # Google Gemini / Google AI Studio Settings (Free API Tokens at aistudio.google.com)
    GEMINI_API_KEY: str = ""
    GEMINI_BASE_URL: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    GEMINI_MODEL: str = "gemini-3.5-flash-lite"

    # OpenAI-compatible endpoint (OpenRouter, GitHub Models, Cerebras, etc.)
    OPENAI_COMPAT_API_KEY: str = ""
    OPENAI_COMPAT_BASE_URL: str = ""
    OPENAI_COMPAT_MODEL: str = ""

    # Ollama Specific Settings (Local LLM via Ollama)
    OLLAMA_API_KEY: str = "ollama"
    OLLAMA_BASE_URL: str = "http://localhost:11434/v1"
    OLLAMA_MODEL: str = "llama3:latest"
    OLLAMA_TIMEOUT: float = 180.0

    # Routage LLM dynamique (JSON) — vide = comportement statique LLM_PROVIDER.
    # Format : {"default": {"provider":"gemini","model":"..."},
    #           "by_task": {"compaction": {"provider":"groq"}},
    #           "fallback": ["groq","openai","mock"]}
    # Chaque entrée peut être une string "provider" ou un objet
    # {provider, model?, api_key?, base_url?}. Les credentials par
    # tenant/plan (table llm_credentials) priment sur l'env.
    LLM_ROUTING: str = ""

    # LiteLLM Proxy (gateway optionnelle — virtual keys par tenant,
    # budgets, spend tracking). Vide = pas de gateway admin.
    LITELLM_BASE_URL: str = ""       # ex. http://litellm:4000 ou http://127.0.0.1:4000
    LITELLM_MASTER_KEY: str = ""     # clé admin pour /key/generate, /key/delete…
    # Budgets LLM auto par plan (USD/mois) — provisionnés à l'upgrade.
    # Plan absent ou budget 0/absent = pas de clé dédiée (fallback env).
    # LITELLM_PLAN_BUDGETS_JSON={"standard":10.0,"pro":20.0}
    LITELLM_PLAN_BUDGETS_JSON: str = '{"standard":10.0,"pro":20.0}'
    LITELLM_KEY_BUDGET_DURATION: str = "30d"

    # Agent Loop Settings
    MAX_AGENT_ITERATIONS: int = 8

    # AX-10b : autorise l'agent à faire évoluer le schéma (evolve_schema).
    # À n'activer que pour les installations "from scratch" (profil 3) ou
    # sur opt-in explicite — jamais sur les dumps clients par défaut.
    SCHEMA_EVOLUTION_ENABLED: bool = False

    # AX-12 — Plateforme SaaS : identité, billing, multi-tenant
    # Control-plane DB (comptes/crédits) — jamais les données métier.
    CONTROL_PLANE_DATABASE_URL: str = "sqlite+aiosqlite:///./axora_control.db"
    # Secret de signature JWT — À surcharger en production (env).
    AUTH_SECRET_KEY: str = "axora-dev-secret-change-me"
    AUTH_TOKEN_TTL_SECONDS: int = 60 * 60 * 24 * 7  # 7 jours
    # Si false : mode legacy mono-tenant (dev/evals). Si true : auth requise.
    AUTH_REQUIRED: bool = True
    # OAuth2/OIDC — un provider est « activé » dès que ses credentials
    # sont renseignés. Pattern : ajouter une classe dans auth/oauth.py
    # + ses variables ici (LinkedIn, GitHub…).
    OAUTH_BASE_URL: str = ""                # ex. https://app.axora.mg — sinon déduit de la requête
    OAUTH_GOOGLE_CLIENT_ID: str = ""
    OAUTH_GOOGLE_CLIENT_SECRET: str = ""
    # Crédits offerts à l'inscription (essai).
    TRIAL_CREDITS: int = 500
    # Backoffice : emails (séparés par des virgules) promus role=admin à
    # chaque login/signup — bootstrap plateforme sans endpoint dédié.
    ADMIN_EMAILS: str = ""
    # Coût en crédits par message utilisateur traité par l'agent.
    CREDITS_PER_MESSAGE: int = 1
    # Facturation à l'itération LLM (0 = désactivé → flat CREDITS_PER_MESSAGE).
    # Si > 0 : chaque appel LLM de la boucle agent débite ce montant ;
    # l'agent s'arrête proprement quand le solde est insuffisant.
    CREDITS_PER_ITERATION: int = 0

    # Limites par plan (JSON) — surcoucheables par le backoffice
    # (table plan_limits, PUT /admin/plan-limits). -1 = illimité.
    # PLAN_LIMITS_JSON={"default":{"max_projects":1},"trial":{"max_projects":1},
    #                   "standard":{"max_projects":3},"pro":{"max_projects":10}}
    PLAN_LIMITS_JSON: str = (
        '{"default":{"max_projects":1},'
        '"trial":{"max_projects":1},'
        '"standard":{"max_projects":3},'
        '"pro":{"max_projects":10}}'
    )

    # AX-13 — Historique des conversations : fenêtre bornée pour le LLM
    # (coût constant quel que soit la longueur) + compaction en résumé.
    AGENT_HISTORY_WINDOW: int = 20          # messages verbatim max dans le prompt
    AGENT_HISTORY_TOKEN_BUDGET: int = 6000  # ~24 Ko de texte d'historique max
    COMPACTION_THRESHOLD: int = 30          # msgs non résumés au-delà fenêtre → resume
    COMPACTION_BATCH: int = 40              # messages par appel de résumé
    VIEW_DATA_MAX_BYTES: int = 32768        # plafond JSON de vue persistée

    # AX-12 P3 — Paiements (port PaymentProvider, jamais d'appel PSP direct)
    # none = recharges manuelles admin uniquement.
    PAYMENT_PROVIDER: str = "none"          # none|fedapay|stripe
    PAYMENT_PUBLIC_URL: str = ""            # ex. https://app.axora.mg — base des URLs de retour/webhook
    FEDAPAY_SECRET_KEY: str = ""
    FEDAPAY_WEBHOOK_SECRET: str = ""
    FEDAPAY_ENVIRONMENT: str = "sandbox"    # sandbox|live
    STRIPE_SECRET_KEY: str = ""
    STRIPE_WEBHOOK_SECRET: str = ""
    # Packs de crédits JSON : [{"id","label","credits","amount","currency"}]
    # amount en unité majeure (ex. Ariary pour MGA).
    CREDIT_PACKS_JSON: str = ""

    # AX-15 — Import de fichiers & pièces jointes
    # Stockage : local (disque projet) ou s3 (bucket compatible S3).
    FILE_STORAGE_PROVIDER: str = "local"     # local|s3
    FILE_MAX_BYTES: int = 10 * 1024 * 1024   # 10 Mo par fichier (défaut)
    FILE_EXTRACT_MAX_CHARS: int = 200_000    # borne du texte injecté au prompt
    # S3 (PREPROD/PROD) — endpoint optionnel pour MinIO & cie.
    FILE_S3_BUCKET: str = ""
    FILE_S3_ENDPOINT: str = ""
    FILE_S3_ACCESS_KEY: str = ""
    FILE_S3_SECRET_KEY: str = ""
    FILE_S3_REGION: str = "us-east-1"
    # Quotas par plan (JSON) : {"trial": {"max_file_bytes","max_files","max_total_bytes"}, ...}
    # Plans inconnus → quota "default".
    FILE_QUOTAS_JSON: str = (
        '{"default":{"max_file_bytes":10485760,"max_files":50,"max_total_bytes":524288000},'
        '"trial":{"max_file_bytes":5242880,"max_files":20,"max_total_bytes":104857600},'
        '"standard":{"max_file_bytes":10485760,"max_files":100,"max_total_bytes":1073741824},'
        '"pro":{"max_file_bytes":26214400,"max_files":500,"max_total_bytes":5368709120}}'
    )


settings = Settings()
