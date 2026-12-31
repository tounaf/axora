# AX-17 — Routage LLM dynamique et credentials par tenant/plan

**Statut** : implémenté, testé et actif (`LLM_ROUTING` dans `.env`).
Commit `9f3dced`.

## 1. Problème résolu

Avant : un seul provider/modèle pour tout le processus, choisi
statiquement par `LLM_PROVIDER` / `*_MODEL`. Pas de fallback entre
providers (une panne Gemini = mode dégradé Mock pour tous), pas de
credentials par client, pas de différenciation par tâche.

## 2. Architecture

```
requête agent / compaction
  └─► RoutedLLMAdapter.decide(task="chat"|"compaction")
        └─► chaîne de routes (config LLM_ROUTING)
              ├─ route résolue : by_task[task] → default
              ├─ par route : build_adapter(provider, task)
              │     └─ CredentialResolver : tenant > plan > env
              │           (table llm_credentials, control plane)
              ├─ adapter.decide() → réponse
              └─ si degraded_calls ↑ (provider tombé en Mock interne)
                    → provider suivant dans fallback[]
              └─ tout échoué → Mock + degraded flaggé UI
```

Fichiers : `src/axora/llm/router.py` (`RoutedLLMAdapter`,
`chain_for_task`, `get_llm_adapter_routed`),
`src/axora/llm/credentials.py` (`llm_credentials_table`,
`CredentialResolver`), câblage dans `tenants/manager.py`,
`api/routes.py`, `main.py` (startup), compaction via
`decide_for_task("compaction")`.

## 3. Configuration

```bash
# .env — JSON : default / by_task / fallback
LLM_ROUTING={"default":{"provider":"gemini","model":"gemini-3.5-flash-lite"},
             "by_task":{"compaction":{"provider":"gemini","model":"gemini-3.5-flash-lite"}},
             "fallback":["groq","nvidia","openai","mock"]}
```

- **Vide** → comportement statique legacy (`LLM_PROVIDER`), rien ne change.
- `by_task` : `chat` (boucle agent) et `compaction` (résumé historique).
- `fallback` : chaîne ordonnée tentée quand le provider dégrade.

Config active actuelle : tout sur `gemini-3.5-flash-lite`, fallback
`groq → nvidia → openai → mock`.

## 4. Credentials par tenant/plan (BYOK)

Table `llm_credentials` (control plane) — priorité de résolution :

| Scope | Exemple | Effet |
|---|---|---|
| `tenant:<account_id>` | clé perso d'un client | ce compte utilise SA clé/modèle |
| `plan:<plan>` | clé dédiée aux abonnés pro | tous les `pro` l'utilisent |
| *(env)* | `GEMINI_API_KEY`… | défaut plateforme |

Le `account_id` vient du ContextVar `caller_account_id` (posé par l'API),
le `plan` via `billing_service.subscription` — résolution **par
requête**, safe avec runtimes partagés.

### Pilotage backoffice

- **API** : `GET/PUT/DELETE /admin/llm-credentials`
- **Chat admin** : outil `admin_llm_credentials`
- **Audit** : chaque set/delete tracé (`llm_credential.set`) — la clé
  n'est jamais loguée (seulement `key=oui`).

## 5. Détection de dégradation

Les adaptateurs existants **dégradent déjà en Mock silencieusement** en
cas d'erreur provider. Le router compare `degraded_calls` avant/après
chaque `decide()` : une hausse = le provider n'a pas vraiment répondu →
la route suivante est essayée. Si tout échoue, le Mock répond et le flag
`degraded` est propagé jusqu'à l'UI (« Mode dégradé »).

## 6. Limites connues

- Pas (encore) de routage par plan pour *choisir le modèle* — seules
  les credentials sont par tenant/plan ; ajouter `by_plan` dans
  `LLM_ROUTING` serait trivial.
- La facturation à l'itération (AX-16) compte les appels LLM quels que
  soient le provider/modèle réellement utilisés — un fallback vers un
  modèle cher n'est pas refacturé différemment.
- `llm_credentials` ne chiffre pas les clés au repos (SQLite control
  plane) — chiffrement à prévoir avant prod multi-tenant exposée.

## 7. Évolutions

- `by_plan` dans `LLM_ROUTING` (trial → cheap, pro → premium).
- LiteLLM Proxy : virtual keys par tenant avec budgets durs côté
  provider — la table `llm_credentials` (scope tenant) est déjà le
  point d'injection.
- Tokens réels par provider (champ `usage` des API) → coût USD exact
  par tenant pour le reporting.
