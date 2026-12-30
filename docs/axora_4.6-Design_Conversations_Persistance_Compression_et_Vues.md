# AX-13 — Design technique : persistance, compression et rejeu des vues

> **Statut** : proposition technique détaillée — en attente de validation.
> **Suite de** : `axora_4.5-Persistance_et_Historique_Conversations.md` (étude).
> **Périmètre** : H1 (persistance) + H2 (fenêtre bornée) + H3 (rejeu vues)
> + H4 (résumé roulant). H5 (rétention, FTS) reste en phase ultérieure.

---

## 1. Vue d'ensemble

```
Utilisateur ──► /chat/stream ──► TenantRuntime
                                 ├── conversation_store (NOUVEAU)
                                 │     ├── SqlConversationStore  → base tenant
                                 │     └── InMemoryStore         → legacy/evals
                                 ├── agent_runtime
                                 │     └── contexte = résumé + fenêtre bornée
                                 └── billing (débit/crédit)

Après réponse : append user+assistant (avec view_data compact)
                → trigger compaction si seuil dépassé (async, flash-lite)
```

Trois garanties de conception :

1. **Coût LLM constant** : le prompt ne contient jamais plus de
   `AGENT_HISTORY_TOKEN_BUDGET` tokens d'historique, quelle que soit
   la longueur de la conversation.
2. **Rejeu complet** : texte + graphiques/tableaux/diagrammes après F5.
3. **Isolation par construction** : l'historique vit dans la base du
   tenant — aucun `account_id` à filtrer, aucune fuite possible.

---

## 2. Modèle de données (base tenant, tables techniques `axora_`)

Tables **hors manifeste métier** — créées par une migration technique
idempotente, invisibles pour `DynamicSchema`/`discover_model`.

```sql
axora_conversations (
  id                CHAR(36) PRIMARY KEY,
  title             VARCHAR(160),              -- auto : 1er msg user tronqué
  status            VARCHAR(16) DEFAULT 'active',
  summary           TEXT,                      -- résumé roulant (H4)
  summary_seq       BIGINT DEFAULT 0,          -- seq dernier msg résumé
  summarized_count  INT DEFAULT 0,             -- messages couverts par summary
  message_count     INT DEFAULT 0,             -- dénormalisé (évite COUNT)
  created_at        TIMESTAMP WITH TIME ZONE,
  updated_at        TIMESTAMP WITH TIME ZONE
);

axora_messages (
  id               CHAR(36) PRIMARY KEY,
  conversation_id  CHAR(36) NOT NULL
                   REFERENCES axora_conversations(id) ON DELETE CASCADE,
  seq              BIGINT NOT NULL,            -- ordre monotone par conversation
  role             VARCHAR(16) NOT NULL,       -- user | assistant
  content          TEXT NOT NULL,
  view_type        VARCHAR(32),                -- table|chart|grid|diagram|metric_cards
  view_data        JSON,                       -- payload compact (voir §6)
  tokens_estimate  INT NOT NULL DEFAULT 0,     -- len(content)/4 approx.
  created_at       TIMESTAMP WITH TIME ZONE,
  UNIQUE (conversation_id, seq)
);
```

**Index** :

- `axora_messages(conversation_id, seq)` — fenêtre, pagination, tri.
- `axora_conversations(updated_at DESC, id)` — liste clé-antéro.
- `axora_conversations(status)` — optionnel, faible cardinalité.

**Choix portability** : `CHAR(36)` pour UUID (SQLite + Postgres),
`JSON` générique (JSONB côté PG via dialect), `TIMESTAMP WITH TIME ZONE`
(naïf côté SQLite). Aucun type spécifique dialecte.

**`seq` plutôt que `created_at` pour l'ordre** : deux messages dans la
même microseconde arrivent en pratique (user+assistant d'un même tour) ;
`seq` est attribué `MAX(seq)+1` à l'insert dans la transaction —
authoritative pour fenêtre, résumé et pagination.

---

## 3. Port `ConversationStore` (extractible)

```python
# src/axora/conversations/store.py
from typing import Protocol

class ConversationStore(Protocol):
    async def get_or_create(self, conversation_id: str | None,
                            first_user_message: str | None = None) -> ConversationMeta: ...
    async def append(self, conversation_id: str, role: str, content: str,
                     view: ViewRef | None = None) -> MessageRecord: ...
    async def list_conversations(self, cursor: str | None,
                                 limit: int) -> ConversationPage: ...
    async def list_messages(self, conversation_id: str, cursor: str | None,
                            limit: int) -> MessagePage: ...
    async def context_for_agent(self, conversation_id: str
                                ) -> AgentContextWindow: ...
    async def rename(self, conversation_id: str, title: str) -> None: ...
    async def delete(self, conversation_id: str) -> None: ...
    async def maybe_compact(self, conversation_id: str) -> None: ...
```

`AgentContextWindow = { summary: str | None, messages: list[{role, content}] }`

### Implémentations

| Impl | Usage | Persistance |
|---|---|---|
| `SqlConversationStore(session_factory)` | SaaS / tenant | tables `axora_*` de la base tenant |
| `InMemoryConversationStore()` | legacy `AUTH_REQUIRED=false`, evals | dict (remplace `ConversationRepository` actuel, même interface) |

Le store SQL est **lié à la session_factory du tenant** → pas de
`owner_id` dans les signatures : l'isolation est celle de la base.
L'impl mémoire garde la clé `owner::session_id` pour la parité legacy.

### Branchement

- `TenantRuntime` gagne le champ `conversation_store` (construit dans
  `_build_runtime` avec le `session_factory` tenant).
- `_legacy_runtime` (routes.py) expose un `InMemoryConversationStore`.
- `routes.py` remplace `conversation_repo.*` par `runtime.conversation_store.*`
  — le runtime devient la seule source (fini le global).

---

## 4. Migration technique des tables

Nouveau module `src/axora/conversations/schema.py` :

```sql
CREATE TABLE IF NOT EXISTS axora_conversations (...);
CREATE TABLE IF NOT EXISTS axora_messages (...);
CREATE INDEX IF NOT EXISTS ...;
```

- Exécuté **au build du TenantRuntime** (`engine.begin()` →
  `run_sync(create_all)` sur un `MetaData` dédié `axora_meta`) —
  idempotent, multi-worker safe (`IF NOT EXISTS`).
- Déclaré via `sqlalchemy.MetaData()` séparé de `data/dynamic_models`
  → `build_dynamic_tables`/`discover_model` ne voient jamais ces tables.
- Tenants existants : tables créées à leur prochain `resolve()` —
  aucune migration de données (l'historique était en mémoire, rien à
  reprendre).

---

## 5. Fenêtre de contexte bornée (H2)

### 5.1 Sélection

`context_for_agent(cid)` retourne :

1. **`summary`** : texte du résumé roulant s'il existe (H4), injecté
   en tête de prompt sous `=== Conversation Summary ===`.
2. **`messages`** : les derniers messages tels que :
   - au plus `AGENT_HISTORY_WINDOW` messages (défaut **20**), **et**
   - au plus `AGENT_HISTORY_TOKEN_BUDGET` tokens estimés (défaut
     **6000**, ≈ 24 Ko de texte),
   - toujours ≥ 2 messages (le tour courant user+assistant ne peut
     pas être vide).

Sélection par `seq DESC` + accumulation jusqu'au budget — O(N) sur la
fenêtre, jamais de scan complet.

### 5.2 Estimation tokens

`tokens_estimate = ceil(len(content) / 4)` — heuristique classique
(~4 chars/token pour du texte mixte FR/EN). Stockée à l'insert,
jamais recalculée. Précision suffisante pour borner le budget ; le
vrai comptage tokens (si le provider le retourne) viendra avec le
metering H4 du backlog AX-12.

### 5.3 Injection dans le prompt

`AgentContext` gagne `history_prefix: str | None` ; `build_prompt()`
ajoute :

```
=== Conversation Summary (older exchanges, compressed) ===
<résumé>
=== End Summary ===
=== Conversation History ===   ← fenêtre bornée uniquement
```

Le résumé est **séparé** de l'historique pour que le modèle distingue
contexte compressé vs verbatim — réduit le risque de confondre un
résumé avec une citation exacte.

---

## 6. Rejeu des vues (H3)

### 6.1 Ce qui est persisté

Sur le message `assistant` : `view_type` + `view_data` **compact** :

| view_type | view_data stocké | Taille typique |
|---|---|---|
| `table` | `{columns, rows}` (rows cappées à 100) | 2-15 Ko |
| `chart` | `{chart_type, labels, series}` | 1-8 Ko |
| `grid` | `{columns, cards}` (cartes cappées 50) | 3-20 Ko |
| `diagram` | `{diagram_type, source}` (Mermaid texte) | 0.5-5 Ko |
| `metric_cards` | `{cards}` | <2 Ko |

Règles :

- **Données, pas rendu** — le frontend re-construit la vue avec
  ECharts/Mermaid vendorés (offline OK).
- **Plafond** `VIEW_DATA_MAX_BYTES = 32 Ko` : au-delà, `view_data`
  reste NULL → fallback texte (comportement actuel).
- Extraction : `routes.py` utilise déjà `_extract_view()` après le
  run → on compacte ce payload avant `store.append()`.

### 6.2 API

`GET /conversations/{id}` retourne les messages avec `view_type` +
`view_data` → le frontend rejoue via les **mêmes fonctions de rendu**
que le flux live (`renderDynChart`, `renderDynTable`, mermaid…).

### 6.3 Endpoints conversations

| Endpoint | Réponse |
|---|---|
| `GET /conversations?cursor=&limit=` | `{items:[{id,title,updated_at,message_count}], next_cursor}` |
| `GET /conversations/{id}?cursor=&limit=` | `{conversation, messages:[…], next_cursor}` (chronologique, curseur sur seq) |
| `PATCH /conversations/{id}` | `{title}` → rename |
| `DELETE /conversations/{id}` | 204 — cascade messages |
| `POST /conversations` | crée vide (optionnel ; le chat crée à la volée) |

**Pagination curseur** : `cursor = base64(updated_at|id)` pour la
liste, `base64(seq)` pour les messages — jamais d'OFFSET.

**Ownership** : en mode SaaS, `conversation_id` est résolu dans la
base **du tenant de la requête** — un id d'un autre compte = 404
naturel. En legacy, `owner_id=None` → comportement actuel.

---

## 7. Résumé roulant / compaction (H4)

### 7.1 Déclencheur

Après chaque `append` assistant :

````
unsummarized = messages avec seq > summary_seq
si count(unsummarized au-delà de la fenêtre) > COMPACTION_THRESHOLD (30)
   → asyncio.create_task(compact(conversation_id))
````

Fire-and-forget **après** la réponse streamée — zéro latence ajoutée
au tour courant. Crash du task = retry au prochain seuil (idempotent
via `summary_seq`).

### 7.2 Algorithme

1. `lock` par conversation (asyncio.Lock en mémoire du runtime —
   un seul worker compaction à la fois ; multi-worker : le lock DB
   `UPDATE … WHERE summary_seq = :seen` fait foi, le perdant abandonne).
2. Messages à résumer : `seq <= (min(seq de la fenêtre) - 1)` et
   `seq > summary_seq` — tout ce qui sortira de la fenêtre.
3. Par batches de 40 messages si le volume dépasse ~12 Ko de texte.
4. Prompt de compaction (flash-lite, `COMPACTION_MODEL`) :

   ```
   Tu résumes une conversation entre un utilisateur et un assistant
   métier. Résumé précédent : <summary|néant>
   Nouveaux échanges : <messages>
   Produis un résumé structuré : objectif utilisateur, entités/données
   créées ou consultées, décisions, échéances, actions en cours.
   10 lignes max, faits uniquement, pas de bavardage.
   ```

5. `UPDATE axora_conversations SET summary=?, summary_seq=?,
   summarized_count=?` — transaction unique.
6. Le résumé est **injecté tel quel** dans `context_for_agent` (§5.3).

### 7.3 Coût & billing

- 1 appel flash-lite par palier de ~30 messages compressés —
  **pas par message utilisateur** → coût marginal.
- Enregistré dans `usage_events` (`model=flash-lite`,
  `kind='compaction'`) pour transparence billing ; décision à
  trancher : débiter les crédits client ou coût plateforme absorbé.
  **Proposition : absorbé en V1** (rétention qualité), refacturable
  via le port `CreditGate`.

### 7.4 Repli sans LLM (option)

Si le provider est indisponible : résumé extractif minimal =
1er message user + liste des `create_record`/`evolve_schema`
effectifs — mieux que rien, jamais bloquant.

---

## 8. Frontend

### 8.1 Sidebar conversations

- `GET /conversations` au chargement + après chaque réponse
  (debounce ~1 s).
- Items : titre, date relative, hover → supprimer/renommer.
- Bouton « ＋ Nouvelle discussion » → `conversation_id = null`.
- Conversation active surlignée.

### 8.2 Reprise après F5 / reconnexion

- `localStorage["axora_conv_<accountId>"]` = dernier
  `conversation_id` (clé par compte → multi-comptes safe).
- Au load : si id présent → `GET /conversations/{id}` → rend
  bulles + vues persistées → `activeConversationId` restauré.
- 404 (conversation supprimée ailleurs) → fallback nouvelle.

### 8.3 Rendu historique

- Messages `user`/`assistant` → bulles existantes.
- `view_type`+`view_data` → appel des renderers existants
  (`renderDynChart`…) avec `view_data` au lieu du payload live —
  même format `{view_type,title,data}` pour réutilisation directe.
- `tokens_estimate`/`seq` non affichés.

---

## 9. Performance à l'échelle (rappel & ajouts)

| Mécanisme | Garantie |
|---|---|
| Fenêtre bornée (§5) | prompt ≤ ~6k tokens d'historique **constant** → coût/message constant → billing crédits viable |
| `seq` + curseur | pagination O(log n), jamais d'OFFSET ; liste = index `updated_at` |
| `message_count` dénormalisé | sidebar sans COUNT par conversation |
| `tokens_estimate` à l'insert | fenêtre sans re-tokenisation |
| Tables par tenant | charge répartie ; tenant chaud = quelques milliers de lignes |
| Compaction async | aucun appel LLM ajouté au chemin critique du chat |
| Plafond `view_data` | pas de JSON géant en base ni en mémoire |
| Multi-worker | store DB = cohérent partout ; locks compaction par tenant |

**Volumétrie indicative** : 1M users × 50 conv × 40 msg ≈ 2 Md
messages — répartis sur 1M bases tenant = ~40 lignes/conv actives
par base. Aucun goulot central.

---

## 10. Config

```env
AGENT_HISTORY_WINDOW=20            # messages dans le prompt
AGENT_HISTORY_TOKEN_BUDGET=6000    # ~24 Ko de texte max
COMPACTION_THRESHOLD=30            # msgs non résumés au-delà fenêtre
COMPACTION_BATCH=40                # messages par appel de résumé
VIEW_DATA_MAX_BYTES=32768          # plafond JSON vue persistée
```

---

## 11. Plan de test

**Unitaire**
- store SQL : CRUD, seq monotone, cascade delete, curseur stable,
  fenêtre (N msgs / budget tokens / min 2), titre auto.
- compaction : déclenchement seuil, watermark idempotent, summary
  injecté, batch > seuil, échec → retry.
- vue : compactage/arrondi view_data, plafond 32 Ko → NULL.

**API**
- liste/get/delete/rename owner-scoped (2 tenants : id croisé → 404).
- pagination : curseur ne saute ni ne répète.
- `/chat/stream` : user+assistant persistés avec view_data ;
  `GET /conversations/{id}` rejoue la vue.

**Non-régression**
- mode legacy (`AUTH_REQUIRED=false`) : InMemoryStore, evals inchangés.
- prompt borné : test sur conversation 200 msgs → taille prompt
  constante (assert tokens_estimate fenêtre ≤ budget).

**Manuel**
- F5 → historique + graphique rejoués ; logout/login → idem ;
  sidebar → changement de conversation ; « Nouvelle » → reset.

---

## 12. Risques & décisions ouvertes

| Sujet | Proposition | Alternative |
|---|---|---|
| Résumé par LLM | flash-lite, absorbé V1 | extractif sans LLM (repli §7.4) |
| `view_data` volumineux | plafond 32 Ko → texte seul | compaction des rows |
| Multi-onglets | dernier écrit gagne (V1) | SSE sync (plus tard) |
| Compaction multi-worker | lock optimiste sur `summary_seq` | lock DB dédié |
| Titre conversation | 1er msg user tronqué (V1) | flash-lite sémantique (V2) |
| Billing compaction | absorbé V1 | débité via CreditGate |

**Hors périmètre** (inchangé) : `observation_store` reste éphémère
(les vues persistées ne dépendent plus de lui) ; H5 (rétention, FTS)
phase ultérieure.
