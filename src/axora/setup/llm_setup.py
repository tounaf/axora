from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class LLMProviderSpec:
    name: str
    label: str
    env_key: str
    model_env_key: str
    default_model: str
    base_url_env_key: str
    default_base_url: str
    key_required: bool
    local: bool


PROVIDER_SPECS: dict[str, LLMProviderSpec] = {
    "mock": LLMProviderSpec(
        name="mock",
        label="Mode démo local (aucune clé, réponses simulées)",
        env_key="",
        model_env_key="",
        default_model="",
        base_url_env_key="",
        default_base_url="",
        key_required=False,
        local=True,
    ),
    "groq": LLMProviderSpec(
        name="groq",
        label="Groq (API gratuite, très rapide)",
        env_key="GROQ_API_KEY",
        model_env_key="GROQ_MODEL",
        default_model="openai/gpt-oss-20b",
        base_url_env_key="GROQ_BASE_URL",
        default_base_url="https://api.groq.com/openai/v1",
        key_required=True,
        local=False,
    ),
    "nvidia": LLMProviderSpec(
        name="nvidia",
        label="NVIDIA NIM (API gratuite)",
        env_key="NVIDIA_API_KEY",
        model_env_key="NVIDIA_MODEL",
        default_model="meta/llama-3.1-70b-instruct",
        base_url_env_key="NVIDIA_BASE_URL",
        default_base_url="https://integrate.api.nvidia.com/v1",
        key_required=True,
        local=False,
    ),
    "gemini": LLMProviderSpec(
        name="gemini",
        label="Google Gemini (Google AI Studio)",
        env_key="GEMINI_API_KEY",
        model_env_key="GEMINI_MODEL",
        default_model="gemini-3.5-flash-lite",
        base_url_env_key="GEMINI_BASE_URL",
        default_base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        key_required=True,
        local=False,
    ),
    "openai": LLMProviderSpec(
        name="openai",
        label="OpenAI",
        env_key="LLM_API_KEY",
        model_env_key="LLM_MODEL",
        default_model="gpt-4o-mini",
        base_url_env_key="",
        default_base_url="",
        key_required=True,
        local=False,
    ),
    "openai-compatible": LLMProviderSpec(
        name="openai-compatible",
        label="Endpoint OpenAI-compatible (OpenRouter, GitHub Models, Cerebras, vLLM…)",
        env_key="OPENAI_COMPAT_API_KEY",
        model_env_key="OPENAI_COMPAT_MODEL",
        default_model="",
        base_url_env_key="OPENAI_COMPAT_BASE_URL",
        default_base_url="",
        key_required=True,
        local=False,
    ),
    "ollama": LLMProviderSpec(
        name="ollama",
        label="Ollama (modèle local sur cette machine)",
        env_key="OLLAMA_API_KEY",
        model_env_key="OLLAMA_MODEL",
        default_model="llama3:latest",
        base_url_env_key="OLLAMA_BASE_URL",
        default_base_url="http://localhost:11434/v1",
        key_required=False,
        local=True,
    ),
}


def get_provider_spec(provider: str) -> LLMProviderSpec:
    spec = PROVIDER_SPECS.get(provider.lower())
    if spec is None:
        raise ValueError(
            f"Fournisseur LLM inconnu : {provider}. "
            f"Choix disponibles : {', '.join(PROVIDER_SPECS)}."
        )
    return spec


def upsert_env_values(env_path: Path, updates: dict[str, str]) -> None:
    """Update or append KEY=value lines in an env file, preserving other content."""
    lines = env_path.read_text(encoding="utf-8").splitlines()
    remaining = dict(updates)
    output: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in remaining:
                import shlex

                output.append(f"{key}={shlex.quote(remaining.pop(key))}")
                continue
        output.append(line)
    for key, value in remaining.items():
        import shlex

        output.append(f"{key}={shlex.quote(value)}")
    env_path.write_text("\n".join(output) + "\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(env_path, 0o600)


def env_updates_for_provider(
    spec: LLMProviderSpec,
    *,
    api_key: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
) -> dict[str, str]:
    """Build the env-file updates needed to activate a provider."""
    updates = {"LLM_PROVIDER": spec.name}
    if spec.name == "mock":
        return updates

    key = api_key or os.environ.get("AXORA_LLM_API_KEY", "")
    chosen_model = model or spec.default_model
    resolved_base_url = base_url or spec.default_base_url

    if spec.name != "mock" and not chosen_model:
        raise ValueError(
            f"Un modèle est requis pour le fournisseur '{spec.name}' "
            "(paramètre --llm-model)."
        )

    if spec.env_key:
        updates[spec.env_key] = key or ("ollama" if spec.name == "ollama" else "")
    else:
        updates["LLM_API_KEY"] = key
    if spec.model_env_key:
        updates[spec.model_env_key] = chosen_model
    else:
        updates["LLM_MODEL"] = chosen_model
    if spec.base_url_env_key:
        if not resolved_base_url:
            raise ValueError(
                f"Une URL de base est requise pour le fournisseur '{spec.name}' "
                "(paramètre --llm-base-url)."
            )
        updates[spec.base_url_env_key] = resolved_base_url
    return updates


def test_provider_connectivity(
    spec: LLMProviderSpec,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    timeout: float = 10.0,
) -> tuple[bool, str]:
    """Check provider reachability/auth without sending any business data."""
    if spec.name == "mock":
        return True, "mode démo local (aucun appel réseau)"

    url = base_url or spec.default_base_url
    if not url:
        return False, "aucune URL de base configurée"

    headers = {}
    key = api_key or os.environ.get("AXORA_LLM_API_KEY", "")
    if spec.key_required and not key:
        return False, "clé API manquante"
    if key:
        headers["Authorization"] = f"Bearer {key}"

    try:
        import httpx

        with httpx.Client(timeout=timeout) as client:
            response = client.get(f"{url.rstrip('/')}/models", headers=headers)
        if response.status_code in (200, 401, 403):
            # 401/403 still proves reachability; report auth separately.
            if response.status_code == 200:
                return True, f"fournisseur joignable ({spec.name})"
            return False, f"authentification refusée (HTTP {response.status_code})"
        return False, f"réponse inattendue (HTTP {response.status_code})"
    except Exception as exc:
        return False, f"fournisseur injoignable : {exc}"
