# AX-20 — Architecture SaaS : données, isolation, sécurité

**Statut** : documentation consolidée — couvre les chantiers livrés le
31/12/2026 (quotas par plan AX-19, backoffice UI P2, sync LiteLLM↔plan,
migration control DB persistante) et l'architecture qui les sous-tend.

---

## 1. Vue d'ensemble

Axora est un SaaS **multi-tenant à deux niveaux de base de données** :

```
┌──────────────────────────┐         ┌──────────────────────────────┐
│  CONTROL PLANE (Postgres)│         │   TENANT DB (SQLite × N)     │
│  base axora_control      │         │   data/orgs/<org>/<proj>/    │
│                          │         │   tenant.db                  │
│  comptes, orgs, projets, │         │  conversations, messages,    │
│  billing, paiements,     │         │  fichiers, tables métier     │
│  quotas, credentials LLM │         │  (manifeste YAML par projet) │
└──────────┬───────────────┘         └──────────────▲───────────────┘
           │                                        │
           │  projects.db_url / manifest_path       │
           └────────────── OrgService ──────────────┘
                        resolve_project()
```

- **Control plane** : tout ce qui est *transverse* — identité, tenancy,
  facturation, gouvernance. **PostgreSQL** (base `axora_control`), tous
  les tenants. Fallback dev/tests : SQLite via `CONTROL_PLANE_DATABASE_URL`.
- **Tenant DB** : une base SQLite **par projet** — données métier
  isolées physiquement, un manifeste YAML décrit le schéma métier.

```mermaid
flowchart LR
    subgraph Clients
        U1[Utilisateur A]
        U2[Utilisateur B]
    end
    subgraph Axora["Axora API :8018"]
        AUTH[Auth<br/>session cookie]
        ORG[OrgService<br/>resolve_project]
        AGENT[AgentRuntime<br/>par projet]
        BILL[BillingService<br/>crédits]
    end
    subgraph CP["Control Plane — PostgreSQL axora_control"]
        ACC[(accounts)]
        ORGS[(organizations<br/>projects)]
        BIL[(subscriptions<br/>credit_ledger<br/>plan_limits)]
    end
    subgraph TD["Tenant DBs — data/orgs/…"]
        T1[(tenant.db<br/>projet 1)]
        T2[(tenant.db<br/>projet 2)]
    end
    U1 --> AUTH --> ORG
    U2 --> AUTH
    ORG --> CP
    ORG --> AGENT
    AGENT --> TD
    BILL --> CP
```

---

## 2. LiteLLM Proxy — introduction

### Qu'est-ce que c'est ?

**LiteLLM Proxy** (BerriAI, ~66k stars, MIT) est une **gateway LLM** :
un point d'entrée unique au format OpenAI qui traduit et route vers
140+ providers (Gemini, OpenAI, Groq, Anthropic, modèles locaux…).
Axora l'utilise en **POC actif** (:4000, docker `compose.litellm.yaml`).

### Pourquoi chez Axora ?

Sans gateway, tous les tenants partagent les **mêmes clés providers**
(dans `.env`) — impossible de savoir qui consomme quoi, et un seul
client peut saturer le budget global. LiteLLM apporte trois garde-fous
que notre code ne peut pas garantir seul :

| Besoin | Mécanisme LiteLLM |
|---|---|
| **Clé dédiée par client** | *Virtual keys* — `POST /key/generate` avec alias `tenant-<account_id>` |
| **Plafond de dépense dur** | `max_budget` + `budget_duration` (ex. 20 $/30 j) — refus 429 côté gateway, impossible à contourner même si Axora bug |
| **Coût réel par client** | Spend logs par clé : tokens, latence, **$ réel** provider — rapprochement `key_alias ↔ account_id` |

### Concepts clés

```
Master key (LITELLM_MASTER_KEY)          ← admin gateway, dans .env
   └─► génère des virtual keys :
         sk-…  alias=tenant-<id>  budget=$20/30d  models=[gemini-flash-lite]
              │
              └─► stockée dans llm_credentials (scope=tenant,
                   provider=openai-compatible) → résolue par
                   CredentialResolver à chaque requête agent
```

- **Model aliases** : `config.yaml` expose `gemini-flash-lite`,
  `gemini-flash`, `groq-default`, `gpt-4o-mini` — Axora appelle
  l'alias, la gateway traduit vers le vrai modèle provider.
- **Fallbacks** : `fallbacks:` dans `config.yaml` + notre
  `LLM_ROUTING.fallback` (deux niveaux : provider-level et
  tâche-level).
- **`drop_params: true`** : tolère les paramètres non supportés par
  certains providers (évite des 400).
- **UI admin** : `http://127.0.0.1:4000/ui` — clés, budgets, spend,
  logs par requête.

### Complémentarité avec nos systèmes

LiteLLM ne **remplace** rien — il s'ajoute en dessous :

```
Crédits Axora (facturation client, AX-16)   ← ce que le client PAIE
Quotas plan_limits (espaces, AX-19)         ← ce que le plan AUTORISE
Budgets LiteLLM (coût provider, AX-18)      ← ce que le provider COÛTE
```

Un client peut épuiser ses crédits sans toucher son budget $, et
inverse-versa. La sync `set_plan → sync_tenant_litellm` (AX-18)
provisionne/révoque automatiquement la clé à l'upgrade/downgrade.

### Limites actuelles (POC)

- Postgres dédié requis pour virtual keys/budgets persistants
- Version `main-stable` — à épingler en prod
- Clés `llm_credentials` en clair dans PostgreSQL (chiffrement = backlog)
- Budget par **plan**, pas par tenant (override manuel possible)

→ Détail complet : [axora_5.3-LiteLLM_Proxy_POC.md](axora_5.3-LiteLLM_Proxy_POC.md)

---

## 3. MCD — Control Plane

```mermaid
erDiagram
    accounts ||--o| subscriptions : "possède"
    accounts ||--o{ oauth_identities : "lie"
    accounts ||--o{ credit_ledger : "solde"
    accounts ||--o{ usage_events : "consomme"
    accounts ||--o{ payments : "paie"
    accounts ||--o{ organizations : "owner_account_id"
    accounts ||--o{ organization_members : "membre"
    accounts ||--o{ project_members : "assigné"

    organizations ||--o{ organization_members : "contient"
    organizations ||--o{ projects : "regroupe"
    organizations ||--o{ org_invites : "invite"
    projects ||--o{ project_members : "accès"
    projects ||--o{ org_invites : "cible"

    accounts {
        varchar id PK
        varchar email UK
        varchar password_hash
        varchar display_name
        varchar role "client|admin"
        varchar tenant_db_url "legacy"
        varchar manifest_path "legacy"
        datetime created_at
        datetime disabled_at
    }
    oauth_identities {
        varchar provider PK "google|linkedin|github"
        varchar provider_sub PK
        varchar account_id FK
        varchar email
    }
    organizations {
        varchar id PK
        varchar name
        varchar owner_account_id FK "UNIQUE → 1 org/account"
        datetime created_at
    }
    organization_members {
        varchar org_id PK,FK
        varchar account_id PK,FK
        varchar org_role "owner|admin|member"
        varchar status "active|invited"
        datetime joined_at
    }
    projects {
        varchar id PK
        varchar org_id FK
        varchar name
        varchar slug
        varchar dir_path
        varchar db_url "sqlite+aiosqlite:///…/tenant.db"
        varchar manifest_path
        varchar status "active|archived"
        varchar created_by FK
        datetime created_at
        datetime archived_at
    }
    project_members {
        varchar project_id PK,FK
        varchar account_id PK,FK
        varchar role "viewer|editor|admin"
        varchar status
        varchar invited_by
    }
    org_invites {
        varchar id PK
        varchar org_id FK
        varchar email
        varchar project_id FK
        varchar role
        varchar org_role
        varchar token
        varchar status "pending|accepted"
        datetime expires_at
    }
    subscriptions {
        varchar account_id PK,FK
        varchar plan "trial|standard|pro"
        varchar status
        datetime trial_ends_at
        datetime current_period_end
    }
    credit_ledger {
        int id PK
        varchar account_id FK
        int delta "signé"
        varchar reason "topup|usage|trial|restore"
        varchar ref_id
        int balance_after "snapshot"
        datetime created_at
    }
    usage_events {
        int id PK
        varchar account_id FK
        varchar conversation_id
        varchar model
        int iterations "réel (AX-16)"
        int credits_charged "N × CREDITS_PER_ITERATION"
        datetime created_at
    }
    payments {
        varchar id PK
        varchar account_id FK
        varchar provider "fedapay|stripe"
        varchar provider_ref
        varchar pack_id
        int credits
        int amount
        varchar currency
        varchar status "pending|paid|failed"
        datetime created_at
        datetime paid_at
    }
    plan_limits {
        varchar plan PK "trial|standard|pro|default"
        varchar metric PK "max_projects|…"
        int value "-1 = illimité"
        varchar updated_by FK
        datetime updated_at
    }
    llm_credentials {
        varchar scope PK "tenant|plan"
        varchar scope_key PK "account_id|plan"
        varchar provider PK "gemini|openai-compatible|…"
        varchar api_key
        varchar base_url
        varchar model
        datetime updated_at
    }
    admin_audit_log {
        int id PK
        varchar admin_id
        varchar admin_email
        varchar action "account.plan|plan_limit.set|…"
        varchar target_type
        varchar target_id
        text detail
        datetime created_at
    }
```

**Contraintes notables** :

- `uq_organizations_owner` (index unique sur `owner_account_id`) —
  **1 organisation par compte**, anti-race avec retry `IntegrityError`.
- `plan_limits` PK composite `(plan, metric)` — overrides backoffice,
  fallback `PLAN_LIMITS_JSON`.
- `credit_ledger.balance_after` = snapshot → solde vérifiable sans
  recalcul.

---

## 4. MCD — Tenant DB (par projet)

```mermaid
erDiagram
    axora_conversations ||--o{ axora_messages : "contient"
    axora_conversations {
        varchar id PK
        varchar title
        varchar status
        text summary "compaction AX-13"
        bigint summary_seq
        int summarized_count
        int message_count
        varchar context_entity
        json known_entities
        datetime created_at
        datetime updated_at
    }
    axora_messages {
        varchar id PK
        varchar conversation_id FK
        bigint seq
        varchar role "user|assistant|system|tool"
        text content
        varchar view_type "table|kanban|calendar|…"
        json view_data
        int tokens_estimate
        datetime created_at
    }
    axora_files {
        varchar id PK
        varchar conversation_id FK
        varchar filename
        varchar mime
        int size_bytes
        varchar storage_path
        datetime created_at
    }
```

+ **tables métier** instanciées depuis `manifest.yaml` du projet
(ex. `epic`, `sprint`, `user_story`, `tache` pour agile_scrum ;
`madatech_employes`, `madatech_conges` pour madatech_rh).

Le `manifest.yaml` (versionné dans le dépôt du projet) décrit les
entités → l'agent traduit le langage naturel en SQL sur ces tables.

---

## 5. Isolation multi-tenant

```mermaid
sequenceDiagram
    participant U as Utilisateur
    participant API as FastAPI :8018
    participant AUTH as Auth (cookie JWT)
    participant ORG as OrgService
    participant CP as PostgreSQL
    participant TDB as tenant.db (projet)

    U->>API: POST /api/v1/chat {message, project_id?}
    API->>AUTH: current_account (cookie axora_session)
    AUTH-->>API: Account{id, role}
    API->>ORG: resolve_project(account_id, project_id)
    ORG->>CP: organization_members → org_id, org_role
    ORG->>CP: projects → Project{db_url, manifest_path}
    Note over ORG: ORDER BY joined_at (déterministe)<br/>ProjectAccessDenied si non-membre
    ORG-->>API: (Project, effective_role)
    API->>API: quota crédits (itération, AX-16)
    API->>TDB: runtime agent → SQLite projet uniquement
    TDB-->>U: réponse + vue interactive
```

**Règles d'isolation** :

| Niveau | Mécanisme |
|---|---|
| Compte → Org | `organization_members` (1 org active par compte — index unique owner) |
| Org → Projets | `projects.org_id` ; owner/admin voient tout, member voit ses `project_members` |
| Projet → Données | `db_url` SQLite **dédié** — aucune jointure cross-tenant possible |
| Runtime | `TenantRuntime` par (account, project) — engine SQLAlchemy isolé |
| Écriture membre | rôle `viewer` = runtime sans outils d'écriture |

**Fail-safes** : `resolve_project` sans `project_id` → premier projet
actif (ORDER BY `created_at`) ; quota `max_projects` vérifié à la
création uniquement (grandfathering) ; toute erreur de lecture de
quota → fail-open (log warning).

---

## 6. Sécurité — authentification & autorisation

```mermaid
sequenceDiagram
    participant U as Utilisateur
    participant FE as Web UI
    participant API as FastAPI
    participant AUTH as AuthService
    participant OIDC as Google OIDC
    participant DB as PostgreSQL

    alt Login password
        U->>FE: email + password
        FE->>API: POST /auth/login
        API->>AUTH: authenticate()
        AUTH->>DB: verify_password(hash)
        AUTH-->>FE: Set-Cookie axora_session (JWT, HttpOnly, SameSite=Lax)
    else OAuth Google
        U->>FE: « Continuer avec Google »
        FE->>API: GET /auth/oauth/google/start
        API->>OIDC: redirect (state + PKCE)
        OIDC-->>U: consentement
        U->>API: GET /auth/oauth/google/callback?code&state
        API->>OIDC: échange code → id_token
        OIDC-->>API: sub, email, name
        API->>AUTH: find_or_create_oauth_account()
        Note over AUTH: signup implicite si nouveau,<br/>promu admin si email ∈ ADMIN_EMAILS
        AUTH-->>FE: Set-Cookie axora_session
    end
```

**Contrôles d'accès** :

```mermaid
flowchart TD
    REQ[Requête API] --> CK{Cookie axora_session ?}
    CK -- non --> R401[401 → /ui login]
    CK -- oui --> JWT{JWT valide ?<br/>signature + expiry}
    JWT -- non --> R401
    JWT -- oui --> ACC[Account chargé]
    ACC --> DIS{disabled_at ?}
    DIS -- oui --> R403[403 compte désactivé]
    DIS -- non --> ROUTE{Type de route}
    ROUTE -- /account/* --> OWNER[compte authentifié suffit]
    ROUTE -- /admin/* --> ADM{role == admin ?}
    ADM -- non --> R403
    ADM -- oui --> EXEC[AdminService<br/>+ audit_log obligatoire]
    ROUTE -- /api/v1/* projet --> MEM{membre org/projet ?}
    MEM -- non --> DENY[ProjectAccessDenied]
    MEM -- oui --> ROLE{rôle effectif}
    ROLE -- viewer --> READ[lecture seule]
    ROLE -- editor/admin --> WRITE[outils CRUD]
```

- **Mots de passe** : hash (`auth/security.py`), jamais stockés en clair ;
  OAuth = `password_hash="!oauth$…"` (impossible à authentifier par
  password).
- **JWT** : signé `AUTH_SECRET_KEY`, TTL `AUTH_TOKEN_TTL_SECONDS`,
  HttpOnly + SameSite=Lax (`secure` à activer derrière HTTPS).
- **Admin** : bootstrap `ADMIN_EMAILS` (promu à signup/login/OAuth) ;
  `require_admin` sur chaque route `/admin/*` ; chaque `execute()` des
  outils chat `admin_*` **re-vérifie** le rôle via ContextVar.
- **Audit** : `admin_audit_log` — admin_id/email, action, cible, détail,
  timestamp. Écrit sur **toute** mutation backoffice (topup, plan,
  disable, role, llm_credential, plan_limit).
- **Limites de surface** : quota `max_projects` (AX-19), crédits par
  itération LLM (AX-16), budgets LiteLLM par clé (AX-18), quotas
  fichiers `FILE_QUOTAS_JSON`.

---

## 7. Sécurité — chaîne LLM & facturation

```mermaid
flowchart TD
    MSG[Message utilisateur] --> GATE{crédits suffisent ?<br/>CREDITS_PER_ITERATION}
    GATE -- non --> STOP["Arrêt propre :<br/>'Crédits épuisés…'"]
    GATE -- oui --> LOOP[Boucle agent ≤ 8 itérations]
    LOOP --> CRED{CredentialResolver}
    CRED --> R1["tenant:&lt;account_id&gt;<br/>clé virtuelle LiteLLM"]
    CRED --> R2["plan:&lt;plan&gt;<br/>override backoffice"]
    CRED --> R3["variables d'env<br/>provider direct"]
    R1 --> GW[LiteLLM Proxy :4000]
    R2 --> GW
    R3 --> ENV[Providers directs]
    GW --> VKEY{budget clé OK ?}
    VKEY -- dépassé --> GWERR[429 LiteLLM → fallback route]
    VKEY -- ok --> LLM[Appel LLM]
    LLM --> DEBIT[debit(CREDITS_PER_ITERATION)<br/>credit_ledger + usage_events]
    DEBIT --> LOOP
    style GATE fill:#7f1d1d,color:#fff
    style VKEY fill:#78350f,color:#fff
```

**Trois couches de coût indépendantes** :

| Couche | Unité | Où | Rôle |
|---|---|---|---|
| Crédits Axora | itération LLM | `credit_ledger` | facturation client |
| Quota espaces | projet actif/org | `plan_limits` + `create_project` | coût fixe |
| Budget LiteLLM | USD/mois | clé virtuelle gateway | coût provider |

**Sync plan → clé** (AX-18) : `set_plan` → `sync_tenant_litellm` →
`provisioned | updated | revoked | noop | skipped` — audité, best-effort.

---

## 8. Persistance & exploitation

| Donnée | Chemin / emplacement | Risque |
|---|---|---|
| Control DB | **PostgreSQL** base `axora_control` (conteneur `axora_db`, volume `axora-postgres-data`) | **persistante** — survit aux reboots et au nettoyage `/tmp` |
| Tenant DBs | `data/orgs/<org>/<proj>/tenant.db` | données métier, gitignorées |
| Secrets | `.env` (gitignoré) | `LITELLM_MASTER_KEY`, `AUTH_SECRET_KEY`, clés providers |

`CONTROL_PLANE_DATABASE_URL` accepte `postgresql://…` (mappé
automatiquement vers `postgresql+psycopg://` — driver async psycopg3,
déjà présent via `psycopg[binary]`) ou `sqlite+aiosqlite:///…` pour le
dev local et les tests (fixtures `tmp_path`).

Déploiement : `compose.saas.yaml` pointe par défaut vers le service `db`
(postgres:17-alpine) — la base `axora_control` est créée au premier boot
par `deploy/postgres/initdb/01-axora-control.sql`. K8s : `deploy/k8s/`
avec `postgres.yaml` (désormais dans kustomization + CI).

### Sauvegarde — `scripts/backup.sh`

```bash
./scripts/backup.sh [--out DIR] [--keep DAYS]   # défaut ./backups, 14 j
```

Produit par run : `control-<ts>.dump` (`pg_dump -Fc`, via `docker exec`
dans le conteneur postgres local ou `pg_dump` réseau) + `tenant-<ts>.tar.gz`
(`data/orgs/**` : tenant.db, manifest.yaml, files/) + `BACKUP_INFO.txt`.
Restore control plane : `pg_restore -d axora_control control-<ts>.dump`.
SQLite fallback : copie simple du fichier si `CONTROL_PLANE_DATABASE_URL=sqlite`.
Rétention glissante via `--keep` (supprime les dossiers `axora-*` plus vieux).
K8s : `kubectl -n axora exec deploy/axora-postgres -- pg_dump -U axora axora_control`.

### Migrations — Alembic

Le schéma du control plane est géré par **Alembic** (`alembic/` +
`alembic.ini`, révision initiale `d8bb817ab163` = 14 tables) :

- `src/axora/platform/control_metadata.py` fusionne les `MetaData`
  éparpillés des modules en une seule pour l'autogenerate
- `src/axora/platform/migrations.py::run_control_migrations` est appelé
  au startup (`main.py`) : DB vierge → `upgrade head` ; DB pré-Alembic
  (tables sans `alembic_version`) → `stamp head` automatique ; sinon
  `upgrade head` (no-op ou nouvelles révisions). `ensure_*_schema`
  reste le fallback si Alembic échoue
- Workflow évolution : modifier le `Table` **ne suffit pas** — créer la
  révision `alembic revision --autogenerate -m "…"` puis commit ;
  le prochain boot applique
- ⚠️ stamp/upgrade non verrouillé → `replicas: 1` tant que tenant.db
  reste sur PVC RWO ; job de migration dédié si multi-réplicas

---

## 9. Incident du 31/12 — perte control DB et reprise

**Déroulé** : la control DB était dans `/tmp` (volatil) → fichier
supprimé → recréée vide au boot → comptes/orgs/billing perdus.

**Constat clé** : les `tenant.db` sous `data/orgs/` ont **toujours**
survécu — les IDs org/projet sont encodés dans les chemins.

**Reprise appliquée** :

1. Comptes recréés via signup/OAuth (signup implicite — IDs neufs)
2. Reconstruction SQL des lignes `projects` : `org_id` = nouvelle org,
   `dir_path`/`db_url`/`manifest_path` = **anciens chemins absolus**
   (données intactes, zéro copie)
3. Plans/crédits réattribués, clés LiteLLM re-provisionnées
4. **Fix structurel** : DB déplacée vers `data/control.db` puis
   **migration PostgreSQL** (`scripts/migrate_sqlite_to_pg.py`, 50 lignes,
   ordre FK-safe, refus si tables cibles non vides) — le control plane
   n'est plus un fichier volatile

---

## 10. Fichiers clés

| Composant | Fichier |
|---|---|
| Control DB schema | `src/axora/auth/service.py`, `billing/models.py`, `orgs/models.py`, `payments/models.py`, `llm/credentials.py` |
| Isolation/tenancy | `src/axora/orgs/service.py` (`resolve_project`, `_check_project_quota`) |
| Auth/OAuth | `src/axora/auth/routes.py`, `auth/oauth.py`, `auth/deps.py` |
| Admin/backoffice | `src/axora/admin/service.py`, `admin/tools.py`, `billing/routes.py`, `web/backoffice.html` |
| Billing itération | `agent/loop.py` (`credit_gate`), `api/routes.py` |
| LiteLLM | `llm/litellm_keys.py`, `llm/litellm_sync.py`, `deploy/litellm/config.yaml`, `compose.litellm.yaml` |
| Quotas plan | `billing/service.py` (`plan_limit`), `config.py` (`PLAN_LIMITS_JSON`) |
| Migrations schéma | `alembic/`, `src/axora/platform/migrations.py`, `control_metadata.py` |
| Backup | `scripts/backup.sh`, `scripts/migrate_sqlite_to_pg.py` |

## 11. Docs associées

- [Facturation à l'itération LLM (v5.1)](axora_5.1-Facturation_a_l_Iteration_LLM.md)
- [Routage LLM dynamique et credentials (v5.2)](axora_5.2-Routage_LLM_Dynamique_et_Credentials.md)
- [LiteLLM Proxy POC (v5.3)](axora_5.3-LiteLLM_Proxy_POC.md)
- [Quotas par plan : espaces (v5.4)](axora_5.4-Quotas_par_Plan_Espaces.md)
