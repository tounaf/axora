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

    # Agent Loop Settings
    MAX_AGENT_ITERATIONS: int = 8

    # AX-10b : autorise l'agent à faire évoluer le schéma (evolve_schema).
    # À n'activer que pour les installations "from scratch" (profil 3) ou
    # sur opt-in explicite — jamais sur les dumps clients par défaut.
    SCHEMA_EVOLUTION_ENABLED: bool = False


settings = Settings()
