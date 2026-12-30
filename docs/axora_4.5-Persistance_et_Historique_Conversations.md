# AX-13 — Persistance & historique des conversations

> **Statut** : étude — aucune implémentation engagée.
> **Contexte** : en mode SaaS (AX-12), l'utilisateur constate qu'après
> déconnexion/reconnexion (ou simple rechargement de page) l'historique
> de discussion avec Axora a disparu. Cible long terme : plateforme
> multi-tenant à très grande échelle (ordre de grandeur : millions
> d'utilisateurs). La performance et la durabilité doivent être des
> choix de conception, pas des correctifs.

---

## 1. État des lieux (constats vérifiés dans le code)

### 1.1 Stockage actuel : mémoire vive uniquement

`src/axora/conversations/repository.py` — `ConversationRepository`
est un simple `dict` en mémoire indexé par `owner::session_id` :

- **Perdu à chaque redémarrage** du process (déploiement, crash, scale-out).
- **Perdu entre workers** : avec N workers uvicorn, une conversation
  créée sur le worker A est invisible sur le worker B.
- **Fuite mémoire** : croissance non bornée, aucun TTL, aucun quota.
- L'isolation par `owner_id` fonctionne (cloisonnement logique) mais
  le magasin est **global et partagé** entre tous les tenants — un
  bug de clé exposerait les conversations d'autrui.

### 1.2 Frontend : l'identifiant de conversation est volatile

`src/axora/web/index.html` — `activeConversationId` est une variable
JS :

- **F5 = nouvelle conversation.** L'utilisateur ne peut pas rouvrir
  une discussion précédente, même sans se déconnecter.
- Aucun endpoint de liste : impossible d'afficher « mes conversations ».

### 1.3 Contexte agent : historique intégral à chaque tour

`get_history_for_agent()` renvoie **tous** les messages à chaque appel.
Le `AgentContext` les injecte dans le prompt sans fenêtre ni résumé :

- **Coût tokens quadratique** : à chaque message utilisateur, tout
  l'historique est renvoyé au LLM. 100 messages ≈ 100× le volume.
- **Latence et coût en hausse libre** — incompatible avec un modèle
  de crédits par message (AX-12) : plus la conversation est longue,
  plus chaque message coûte cher, sans que ce soit visible.
- Risque de **débordement de contexte** sur les longs échanges.

### 1.4 Effets de bord déjà visibles

- Les `observation_id` stockés dans l'historique ne survivent pas au
  restart (`observation_store` est aussi en mémoire) — normal : les
  vues sont régénérées, mais le message assistant persisté ne doit
  pas promettre un rendu rejouable.
- Le mode legacy (`AUTH_REQUIRED=false`, evals, :8015) utilise le même
  repository — toute persistance doit conserver ce mode sans base
  tenant.

---

## 2. Objectifs & exigences non fonctionnelles

| Exigence | Cible |
|---|---|
| Durabilité | Historique survit restart, déploiement, multi-worker |
| Isolation | Un compte ne voit jamais la conversation d'un autre — **par construction**, pas par filtrage |
| Échelle | Des millions d'utilisateurs, des milliards de messages à terme |
| Coût LLM | Le contexte envoyé au modèle reste **borné** quelle que soit la longueur de la conversation |
| RGPD | Suppression de compte = suppression de tout l'historique (déjà couvert par « drop DB tenant ») |
| UX | Liste des conversations, reprise au dernier échange, titre lisible |
| Modularité | extractible en service (règles AX-12 §3) : port `ConversationStore` |

---

## 3. Options d'architecture

### Option A — Tables dans la base tenant *(recommandée)*

Chaque compte possède déjà sa base (`data/tenants/<id>/tenant.db` ou
base PostgreSQL dédiée). On y ajoute :

```sql
axora_conversations (
  id            TEXT/UUID PRIMARY KEY,
  title         TEXT,                -- auto-généré
  created_at    TIMESTAMPTZ,
  updated_at    TIMESTAMPTZ,
  message_count INTEGER DEFAULT 0
);
axora_messages (
  id              UUID PRIMARY KEY,
  conversation_id UUID NOT NULL REFERENCES axora_conversations(id),
  role            TEXT NOT NULL,    -- user|assistant|system|tool
  content         TEXT NOT NULL,
  view_payload    JSONB,             -- optionnel : vue rendue (chart/table)
  tokens_estimate INTEGER,           -- pour metering/fenêtre
  created_at      TIMESTAMPTZ
);
-- index : (conversation_id, created_at), (created_at) pour rétention
```

- **Isolation par construction** : la conversation vit dans LA base du
  tenant — aucune clé étrangère vers un autre compte n'est possible.
- **RGPD gratuit** : drop de la base tenant = suppression totale.
- **Cohérent avec AX-12** : « base par tenant » est déjà le modèle ;
  l'historique est une donnée métier comme une autre.
- Multi-worker : chaque requête ouvre sa session tenant → cohérent.
- Extractible : `ConversationStore` peut plus tard pointer vers un
  service HTTP sans changer le moteur.

**Limites** : pas de stats globales « combien de conversations par jour
sur toute la plateforme » sans scanner N bases — acceptable, le
control plane peut recevoir des compteurs agrégés si besoin.

### Option B — Store central (control_plane ou DB dédiée)

Une table `conversations(account_id, …)` + `messages(…)` unique :

- **Avantages** : une seule base, recherche globale, stats transverse
  immédiates, sauvegarde unique.
- **Inconvénients** : les messages contiennent des données métier
  (noms, montants, clients du tenant) → la base centrale devient le
  point de concentration maximal ; une fuite = tous les clients ;
  rétention/sauvegarde doivent être pensées pour des milliards de
  lignes ; le cloisonnement repose sur `account_id` (filtrage, pas
  isolation physique).
- C'est le modèle de ChatGPT/Slack — viable, mais il **contredit** le
  choix « isolation par base » fait pour AX-12.

### Option C — Hybride

Messages dans la base tenant (Option A) + table d'index légère dans le
control plane (`account_id, conversation_id, title, updated_at`) pour
la liste sans ouvrir N bases :

- Utile seulement si la liste des conversations doit être servie par
  le control plane. Avec l'Option A, `GET /conversations` interroge la
  base tenant directement — **inutile en V1**. À réévaluer si un jour
  un service central d'historique émerge.

### Recommandation : **Option A**, avec port `ConversationStore`

```python
class ConversationStore(Protocol):
    async def create(self, owner_id, title=None) -> Conversation: ...
    async def list(self, owner_id, cursor=None, limit=50) -> Page: ...
    async def get(self, owner_id, conversation_id) -> Conversation: ...
    async def append(self, conversation_id, role, content, view=None) -> Message: ...
    async def history_window(self, conversation_id, max_messages=20) -> list[Message]: ...
    async def delete(self, owner_id, conversation_id) -> None: ...
```

Implémentations : `SqlConversationStore` (tenant DB, prod) et
`InMemoryConversationStore` (legacy/evals — remplace le repo actuel).

---

## 4. Gestion du contexte LLM — le vrai sujet de performance

Persister ne suffit pas : il faut que le **coût par message reste
constant** quelle que soit la longueur de la conversation.

### 4.1 Fenêtre glissante (V1 — simple, efficace)

`history_window(max_messages=N)` — seuls les **N derniers messages**
(N ≈ 20, configurable) partent au LLM. Les anciens restent en base,
visibles dans l'UI, mais hors prompt.

- Coût par appel borné : O(N) au lieu de O(historique).
- Limite : le modèle « oublie » les décisions anciennes → mitigé par
  les artefacts persistés (le schéma métier, les observations récentes).

### 4.2 Résumé roulant (V2 — qualité)

Quand la conversation dépasse un seuil (ex. 40 messages), un job
**asynchrone** génère un résumé des messages exclus (« l'utilisateur a
créé 3 projets, la tâche DAT est en cours ») injecté en tête de
contexte. Le résumé est persisté (`conversations.summary`,
`summary_through_message_id`) → régénéré incrementalement.

- Coût : 1 appel LLM par palier de seuil, pas par message.
- Nécessite un mode « modèle rapide/économique » pour le résumé
  (flash-lite) —/router déjà prévu en AX-07.

### 4.3 Déclencheurs de compaction

- Par nombre de messages (simple).
- Par **tokens estimés** (`tokens_estimate` par message, somme de la
  fenêtre) — plus juste, à prévoir dès le schéma.

### 4.4 Ce qui NE doit PAS être rejoué

- Les messages `tool`/`observation` ne sont **pas** des messages
  conversationnels : ils vivent dans le contexte d'exécution, pas dans
  l'historique utilisateur. Ne persister que `user`/`assistant`
  (+ éventuellement le `view_payload` de la réponse assistant pour
  réafficher les graphiques après rechargement — voir §5).

---

## 5. UX & endpoints proposés

| Endpoint | Rôle |
|---|---|
| `GET /conversations` | liste paginée (curseur `updated_at`) : id, title, updated_at, message_count |
| `POST /conversations` | nouvelle conversation explicite (optionnel — le chat en crée une à la volée) |
| `GET /conversations/{id}` | historique complet paginé (curseur) pour l'UI |
| `DELETE /conversations/{id}` | suppression unitaire (« oublier cette discussion ») |
| `PATCH /conversations/{id}` | renommer (titre éditable) |

Frontend (`index.html`) :

- Sidebar : liste des conversations récentes + bouton « Nouvelle ».
- `localStorage` : dernier `conversation_id` → reprise après F5.
- À l'ouverture d'une conversation : `GET /conversations/{id}` →
  rend les bulles texte ; les `view_payload` persistés (si activé)
  permettent de **rejouer les graphiques** — sinon texte seul.
- Après chaque réponse : maj `updated_at` + titre si premier échange.

**Titre automatique** : dérivé du 1er message utilisateur
(tronqué à ~60 car.) — pas d'appel LLM dédié en V1 ; un titre
sémantique par flash-lite en V2 si besoin.

---

## 6. Considérations « millions d'utilisateurs »

| Sujet | Réponse par conception |
|---|---|
| **Volume** | Messages partitionnés par tenant → la charge est répartie sur N bases ; la table chaude d'un tenant reste petite (des milliers de lignes). Index `(conversation_id, created_at)` = lookup O(log n). |
| **Pagination** | Liste : curseur `(updated_at, id)` — jamais d'OFFSET profond. Historique : idem. |
| **Rétention** | Politique configurable : messages > N jours archivés/purgés par job (données tenant, pas control plane). À brancher sur le plan (Standard = 12 mois, Pro = illimité). |
| **Coût LLM** | Fenêtre bornée (§4.1) rend le coût **par message constant** — c'est LA condition pour que le billing par crédits soit viable à grande échelle. |
| **Multi-worker** | Store DB = cohérent quel que soit le worker. Fini le dict mémoire. |
| **Search** | V1 : liste par date. V2 : FTS (SQLite FTS5 / `tsvector` Postgres) **dans la base tenant** — jamais de moteur central. |
| **Observation store** | Reste en mémoire par design (liens query↔view éphémères, TTL court). Les messages persistés ne référencent pas d'observation_id. |
| **Migrations** | Le `DynamicSchemaMigrator` crée les tables `axora_*` à la création du tenant — indépendante du manifeste métier (tables techniques préfixées, hors modèle sémantique). |
| **SQLite → Postgres** | Le store est du SQLAlchemy async standard → la migration tenant vers Postgres (déjà prévue pour les gros clients) ne change pas le code. |

---

## 7. Plan phasé proposé

| Phase | Contenu | Effort |
|---|---|---|
| **H1 — Persistance** | `SqlConversationStore` (tables `axora_conversations`/`axora_messages` créées à la migration tenant), port + fallback mémoire, endpoints liste/get/delete, titre auto, frontend sidebar + localStorage + rejeu texte | M |
| **H2 — Fenêtre contexte** | `history_window` bornée dans `get_history_for_agent` + `tokens_estimate` par message ; config `AGENT_HISTORY_WINDOW` | S |
| **H3 — Vues persistées** | `view_payload` JSON sur message assistant → graphiques rejouables après F12 ; fallback texte sinon | M |
| **H4 — Résumé roulant** | compaction asynchrone + resume injecté (flash-lite) quand seuil dépassé | M/L |
| **H5 — Durcissement scale** | rétention par plan, FTS, rate-limit conversations, métriques (taille, p95 latence store) | L |

Ordre recommandé : **H1 + H2 ensemble** (persistance sans borne de
contexte ne résout pas le coût ; la borne sans persistance ne résout
pas l'historique). H3 est le « wow » UX. H4/H5 quand le volume le
demande.

---

## 8. Risques & points ouverts

- **Régression evals** : le mode legacy doit continuer à fonctionner
  avec le store mémoire — les evals `run_evals.py` ne doivent pas
  dépendre d'une base.
- **Taille des `view_payload`** : un chart ECharts peut faire ~50-200 Ko
  de JSON → persister uniquement les données (records/séries), pas le
  payload rendu ; prévoira une colonne `view_data JSONB` compacte ou
  un plafond de taille.
- **Suppression unitaire vs compte** : `DELETE /conversations/{id}`
  doit vérifier l'ownership (owner_id) — le store tenant rend cela
  trivial (la base EST le tenant) mais le endpoint doit quand même
  passer par le runtime tenant, jamais le global.
- **Multi-device** : deux ongles ouverts → `updated_at` diverge ;
  acceptable en V1 (dernier écrit gagne), SSE de sync = plus tard.
- **Nom de tables** : préfixe `axora_` pour ne pas collisionner avec
  le modèle métier du client (`DynamicSchema` ne doit pas les voir —
  tables techniques hors manifeste).
