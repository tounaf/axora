# AX-18 — LiteLLM Proxy : POC virtual keys par tenant

**Statut** : POC **actif en dev** (:8018) — gateway docker up, clé
virtuelle provisionnée pour le tenant de test, routing Axora →
`openai-compatible` avec fallback Gemini direct. Prod : non déployé.

## 1. Objectif

Donner à chaque client payant une **clé LLM dédiée** avec **budget dur**
côté provider — la consommation réelle ($) est mesurable par client chez
le gateway, indépendamment du système de crédits interne (AX-16).

```
Axora agent
  └─► OpenAICompatLLMAdapter ──► LiteLLM Proxy :4000
        api_key = virtual key tenant (llm_credentials)   budget: $20/30d
                              │
                              ├─► gemini-flash-lite → Google
                              ├─► groq-default      → Groq
                              └─► gpt-4o-mini       → OpenAI
        spend logs par clé → coût $ réel par client
```

## 2. Livrables

| Élément | Fichier |
|---|---|
| Config proxy (modèles, fallbacks, drop_params) | `deploy/litellm/config.yaml` |
| Services docker (proxy + postgres dédié) | `compose.litellm.yaml` (profil `litellm`) |
| Client admin (generate/delete/info/spend) | `src/axora/llm/litellm_keys.py` |
| Script de provisioning tenant | `scripts/provision_litellm_key.py` |
| Settings | `LITELLM_BASE_URL`, `LITELLM_MASTER_KEY` (`config.py`) |
| Tests | `tests/test_llm_litellm_keys.py` (5 tests, MockTransport) |

## 3. Déploiement POC

```bash
# 1. Variables dans .env
LITELLM_MASTER_KEY=sk-axora-$(openssl rand -hex 24)
LITELLM_DB_PASSWORD=$(openssl rand -hex 16)

# 2. Démarrer la gateway (postgres interne inclus)
docker compose -f compose.yaml -f compose.saas.yaml -f compose.litellm.yaml \
    --profile litellm up -d litellm-db litellm

# 3. Vérifier
curl http://127.0.0.1:4000/health/liveliness
curl -H "Authorization: Bearer $LITELLM_MASTER_KEY" http://127.0.0.1:4000/v1/models

# 4. Router Axora via la gateway
#    .env :
#    LLM_ROUTING={"default":{"provider":"openai-compatible",
#                  "base_url":"http://127.0.0.1:4000",
#                  "model":"gemini-flash-lite"},
#                 "fallback":["gemini","mock"]}
#    OPENAI_COMPAT_API_KEY=sk-...   # master key (fallback sans clé tenant)
#    puis redémarrer Axora.
```

En docker-compose, `base_url` = `http://litellm:4000` (nom du service) ;
en dev local (uvicorn hors docker), `http://127.0.0.1:4000`.

## 4. Provisioning d'un tenant

```bash
PYTHONPATH=src \
LITELLM_BASE_URL=http://127.0.0.1:4000 \
LITELLM_MASTER_KEY=sk-... \
CONTROL_PLANE_DATABASE_URL=sqlite+aiosqlite:////tmp/axora_saas_control.db \
python scripts/provision_litellm_key.py <account_id> --budget 20 --duration 30d
```

Effet : `POST /key/generate` (alias `tenant-<id>`, `max_budget`,
`budget_duration`, metadata `axora_account_id`) puis stockage dans
`llm_credentials` (`scope=tenant`, `provider=openai-compatible`,
`api_key=<virtual key>`, `base_url=<gateway>`).

Dès la requête suivante, `CredentialResolver` résout la clé virtuelle
pour ce compte — **zéro changement de code applicatif**.

### Budgets par plan (mapping suggéré)

| Plan Axora | max_budget | budget_duration |
|---|---|---|
| trial | 2 $ | 30d (ou OneTime) |
| starter ($10) | 3 $ | 30d |
| pro ($20) | 8 $ | 30d |
| business ($50) | 25 $ | 30d |

Règle : budget ≈ 40 % du prix mensuel — marge LLM préservée même si le
client consomme tout son quota de crédits sur des modèles coûteux.

## 5. Reporting coût réel

```python
from axora.llm.litellm_keys import litellm_admin

await litellm_admin.spend_logs()          # agrégats par clé/user/team
await litellm_admin.key_info(key)         # spend, budget restant, expiration
```

Ou dashboard admin intégré : `http://127.0.0.1:4000/ui` (connecté avec la
master key).

Le `key_alias` (`tenant-<account_id>`) et `metadata.axora_account_id`
permettent de rapprocher spend ↔ compte Axora pour le backoffice.

## 6. Points de vigilance

- **Tool calling** : la gateway translate le format OpenAI ; vérifier que
  `gemini-flash-lite` passe les `tools_schema` (function calling Gemini
  OK ; certains modèles Groq ont des restrictions → tester).
- **`drop_params: true`** dans `config.yaml` : évite les 400 sur champs
  non supportés, mais peut masquer des paramètres importants — à
  surveiller en POC.
- **Version** : `main-stable` suit le track stable ; pour la prod
  épingler un tag exact (`v1.80.8-stable` ou LTS `v1.108.x`).
- **Latence** : ~8 ms médian d'overhead par requête (mesuré par
  LiteLLM à 1k RPS) — négligeable vs latence LLM.
- **Secrets** : `LITELLM_MASTER_KEY` et les clés providers vivent dans
  `.env`/secrets — jamais dans `config.yaml` ni côté client.
- **Double garde-fou** : crédits Axora (facturation client, AX-16) +
  budgets LiteLLM (coût provider) — complémentaires, pas redondants.
  Un client peut épuiser ses crédits sans jamais toucher son budget $.

## 7. Sync automatique clé ↔ plan (implémenté)

`AdminService.set_plan` (route `/admin/accounts/{id}/plan` **et** outil
chat `admin_accounts set_plan` — même chemin) appelle
`sync_tenant_litellm(account_id, plan)` après le changement de plan :

```
plan → budget (LITELLM_PLAN_BUDGETS_JSON)
  ├─ budget défini (ex. pro=20$)
  │    ├─ credential tenant existant → POST /key/update (max_budget)
  │    └─ sinon → POST /key/generate + store llm_credentials
  └─ pas de budget (trial / plan non listé)
       └─ credential existant → POST /key/delete + delete credential
          (retour au routing env partagé)
```

- **Config** : `LITELLM_PLAN_BUDGETS_JSON` (défaut `{"standard":10,
  "pro":20}` USD/mois) + `LITELLM_KEY_BUDGET_DURATION` (`30d`).
  JSON vide → sync désactivée ; gateway non configurée → `skipped`.
- **Best-effort** : toute erreur gateway est loguée, le changement de
  plan aboutit quand même — l'audit `account.plan` mentionne le résultat
  (`litellm: provisioned|updated|revoked|noop|skipped|erreur`).
- **Fichier** : `src/axora/llm/litellm_sync.py` + `update_key()` dans
  `litellm_keys.py` ; tests `tests/test_litellm_sync.py` (6 tests).
- **Limite connue** : le budget est **par plan**, pas par tenant — tous
  les `pro` ont le même plafond $. Un override par tenant reste possible
  via `PUT /admin/llm-credentials` ou le script de provisioning.

## 8. Vers prod

- [ ] Épingler version LiteLLM + tests de charge
- [ ] Postgres mutualisé avec le control plane (schéma dédié) ou garder
      le postgres dédié — décision infra
- [x] Hook auto : à l'upgrade payant → `generate_key` + store
      `llm_credentials` (§7)
- [ ] Endpoint admin Axora `GET /admin/llm-spend` adossé à `spend_logs`
      pour le backoffice
- [ ] Chiffrement des clés dans `llm_credentials` (aujourd'hui en clair
      dans SQLite — OK POC, pas OK multi-tenant exposé)
