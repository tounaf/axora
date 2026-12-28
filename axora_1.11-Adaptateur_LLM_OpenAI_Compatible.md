# Axora — Adaptateur LLM OpenAI-Compatible (OpenRouter, GitHub Models, Cerebras, vLLM)

**Version :** 1.11  
**Statut :** Documentation technique et guide d'utilisation de l'adaptateur générique OpenAI-compatible  
**Composants :** `src/axora/llm/provider.py` (`OpenAICompatLLMAdapter`), `src/axora/config.py`, `src/axora/setup/llm_setup.py`

---

## 1. Pourquoi un adaptateur générique ?

Les adaptateurs historiques (`groq`, `nvidia`, `gemini`) sont codés en dur sur leurs endpoints respectifs. De nombreux fournisseurs exposent however une API **compatible OpenAI** (`POST {base_url}/chat/completions`, en-tête `Authorization: Bearer <clé>`). L'adaptateur `openai-compatible` permet de brancher Axora sur **n'importe lequel d'entre eux** sans écrire de nouvel adaptateur :

- **OpenRouter** — agrégateur de modèles, variantes `:free` (20 req/min, 50 req/jour hors achat de crédits ; 1 000 req/jour après ≥ 10 $ d'achat)
- **GitHub Models** — modèles gratuits avec un compte GitHub (`https://models.github.ai/inference`)
- **Cerebras** — inférence ultra-rapide, $5 de crédits d'essai (CB requis)
- **vLLM / TGI auto-hébergé** — tout serveur compatible OpenAI sur votre infrastructure

> **Remarque :** l'adaptateur `openai` historique (`OpenAILLMAdapter`) est un stub qui ne contacte pas l'API OpenAI. Pour OpenAI réel ou tout endpoint compatible, utilisez `openai-compatible` avec `https://api.openai.com/v1`.

---

## 2. Configuration

### 2.1 Via `.env` (installation manuelle)

```env
LLM_PROVIDER=openai-compatible
OPENAI_COMPAT_BASE_URL=https://openrouter.ai/api/v1
OPENAI_COMPAT_API_KEY=sk-or-v1-...
OPENAI_COMPAT_MODEL=meta-llama/llama-3.3-70b-instruct:free
```

`OPENAI_COMPAT_BASE_URL` et `OPENAI_COMPAT_MODEL` sont **obligatoires** ; sans eux, l'adaptateur retombe sur `MockLLMAdapter`.

### 2.2 Via l'installateur (recommandé)

Profil démo :

```bash
axora install --demo \
  --llm-provider openai-compatible \
  --llm-model meta-llama/llama-3.3-70b-instruct:free \
  --llm-base-url https://openrouter.ai/api/v1
```

Profil MySQL :

```bash
axora install-mysql --sql-file mon_dump.sql \
  --llm-provider openai-compatible \
  --llm-model <modele> \
  --llm-base-url https://openrouter.ai/api/v1 \
  --yes
```

La clé est saisie de façon masquée (`getpass`) ou lue depuis `AXORA_LLM_API_KEY`. La connectivité (`GET {base_url}/models`) est testée avant application ; en cas d'échec, le mode `mock` est conservé.

---

## 3. Exemples d'endpoints gratuits

| Fournisseur | `OPENAI_COMPAT_BASE_URL` | Modèles `:free` / gratuits |
|---|---|---|
| OpenRouter | `https://openrouter.ai/api/v1` | `meta-llama/llama-3.3-70b-instruct:free`, etc. |
| GitHub Models | `https://models.github.ai/inference` | `openai/gpt-4o-mini`, `meta/Llama-3.3-70B-Instruct` |
| Cerebras | `https://api.cerebras.ai/v1` | `gpt-oss-120b`, `qwen-3.8-27b` (crédits d'essai) |

---

## 4. Architecture et Fonctionnement

`OpenAICompatLLMAdapter` hérite de `GroqLLMAdapter` et n'en change que la configuration :

```text
[Prompt Utilisateur]
       │
       ▼
[Agent Loop / Runtime]
       │
       ▼
[OpenAICompatLLMAdapter]
       │ (lit OPENAI_COMPAT_API_KEY / _BASE_URL / _MODEL)
       ▼
POST {OPENAI_COMPAT_BASE_URL}/chat/completions
       │
       ▼ (tool_calls OpenAI ou JSON AgentDecision)
[parse_agent_decision_from_json]
       │
       ▼
[AgentDecision: call_tool | final_answer | ask_user]
```

### Comportements hérités de l'adaptateur Groq :
- **Tool calling natif** : envoie `tools` + `tool_choice: auto` quand le schéma est fourni, sinon `response_format: json_object`.
- **Repli Mock** : clé absence, URL non configurée, erreur HTTP ou exception réseau → `MockLLMAdapter` (la session continue en mode démo).
- **Alias de provider** : `openai_compat` et `custom` sont acceptés par `get_llm_adapter()`.

---

## 5. Vérification & Tests

```bash
PYTHONPATH=src pytest tests/test_llm_adapter.py -k openai_compat -v
PYTHONPATH=src pytest tests/test_llm_setup.py -k openai_compatible -v
```

Tests couverts : factory `get_llm_adapter`, repli sans `base_url`, écriture des variables `OPENAI_COMPAT_*`, et rejet quand `--llm-model` ou `--llm-base-url` manquent.

### Vérification en ligne de commande

```bash
curl -s http://127.0.0.1:8001/health/components | python -m json.tool
# → components.llm.provider == "openai-compatible", status "ready"
```
