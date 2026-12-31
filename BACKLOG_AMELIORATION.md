# Backlog d'amélioration Axora

> Fichier de suivi actif. Chaque item est découpé en tâches avec un statut :
> **[ ] à faire · [~] en cours · [x] terminé · [!] partiel**
>
> Règle : avant d'implémenter une tâche, passer son statut à **[~] en cours** ;
> à la fin, **[x] terminé** ou **[!] partiel** (avec note de ce qui reste).
> Mettre à jour ce fichier dans le même commit que le code.

Contexte : améliorations identifiées lors des tests réels (base église MySQL,
dump POS `ventes.sql` PostgreSQL, interface `/ui`). Objectif : un agent plus
intelligent, plus fiable et plus économe en itérations, dans l'esprit d'un
agent autonome type Devin.

---

## AX-01 — `render_view` déterministe (référence d'observation)

**Problème** : `render_view` demande au LLM de recopier toutes les lignes dans
`data`. Source d'hallucinations (observé : vue "Products" affichant 10 mauvais
produits au lieu de l'agrégation), prompts énormes, tokens gaspillés.

**Cible** : `query_data` retourne un `observation_id` ; `render_view` accepte
`{"observation_id": "...", "view_type": "table"}` et le backend construit la
vue depuis les données réelles. Fallback : comportement actuel (data inline)
conservé pour compatibilité.

### Tâches

- [x] T1.1 — `ToolResult`/observation : stocker les records bruts des
      `query_data` réussis dans un cache par `conversation_id`
      (TTL court, ex. 10 min). → `tools/observation_store.py`
      (`ObservationStore`, TTL 10 min, 200 entrées max, store partagé
      `default_observation_store` — pas besoin de conversation_id,
      les ids `obs-xxx` sont uuid).
- [x] T1.2 — `render_view` : nouveau param `observation_id` ; si présent,
      récupérer les records du cache et les passer au `ViewRegistry`
      (`data` = liste de records, + `entity`/`title` optionnels).
      Fichier : `src/axora/tools/render_view.py`.
- [x] T1.3 — Schéma JSON de `render_view` : `observation_id` documenté
      comme alternative à `data` ; `data` n'est plus requis
      (`required: ["view_type"]`).
- [x] T1.4 — Prompt système (`agent/loop.py`) : consigne "utilise
      `observation_id` de la query_data pertinente ; ne recopie jamais
      les lignes à la main". + `query_data` retourne `observation_id`
      dans `data` et un `message` indice pour le LLM.
- [x] T1.5 — Injection du store : param optionnel `observation_store`
      sur les deux tools, défaut = store global partagé → aucun
      recâblage nécessaire (routes.py, cli.py inchangés).
- [x] T1.6 — Tests : `tests/test_render_view_observation.py` (4 tests :
      render par id, id invalide → OBSERVATION_NOT_FOUND, fallback
      inline, observation_id retourné). 206 tests passent.
- [x] T1.7 — Test réel : "top 5 produits 2026" sur :8011 → vue =
      exactement la ligne agrégée (`product.name`, `product.sku`,
      `sum_quantity`), plus de produits hallucinés.

---

## AX-02 — Planification explicite dans la boucle agent

**Problème** : l'agent enchaîne les outils sans stratégie visible ; boucles
stériles (12 itérations sans conclusion), `discover_model` répété.

**Cible** : avant les appels d'outils, le LLM peut émettre un plan structuré
(2-5 étapes) ; la boucle l'affiche via SSE (`phase="plan"`) et l'utilise pour
recadrer les itérations.

### Tâches

- [x] T2.1 — `AgentDecision.type` accepte `"plan"` + champ `steps: list[str]`
      (`agent/decisions.py`). `parse_agent_decision_from_json` gère plan
      (steps liste ou content multi-lignes) ; les 4 schémas JSON des
      adapters (Groq/OpenAI-compat/Nvidia/Gemini/Ollama) incluent plan+steps.
- [x] T2.2 — `agent/loop.py` : décision plan → `context.plan_steps` +
      `ProgressEvent(phase="plan", steps=[...])` puis `continue`.
      `AgentContext.plan_steps` injecté dans `build_prompt` (section
      "=== Current Plan ===").
- [x] T2.3 — `ProgressEvent.steps: list[str]` ajouté ; `index.html`
      affiche un encart "Plan d'action" numéroté dans le fil de
      raisonnement ; ChatCanvas affiche le message (pas de liste — à
      enrichir si besoin).
- [x] T2.4 — Anti-boucle : `AgentContext._explored_concepts()` scanne les
      observations `discover_model` → section "=== Already Explored ==="
      dans le prompt.
- [x] T2.5 — Prompt système : consigne plan pour questions multi-étapes
      ("may first return type plan, 2-5 steps, do not plan for simple
      lookups").
- [x] T2.6 — Tests `test_agent_loop.py` (+4) : plan → event SSE +
      plan_steps, plan depuis content, prompt contient plan+explored,
      parsing JSON plan. 213 tests passent.
- [!] T2.7 — Test réel : pipeline SSE validé (champ `steps` sérialisé,
      mode dégradé confirmé en live). MAIS gemini-3.5-flash-lite n'émet
      pas de plan spontanément (consigne "may") — l'usage réel dépend
      du modèle ; à revérifier avec un modèle plus costaud (AX-07) ou
      en rendant la consigne plus directive.

---

## AX-03 — Sortie du repli silencieux sur Mock

**Problème** : quand le provider distant échoue (429, timeout, 5xx), l'adaptateur
bascule sur `MockLLMAdapter` **silencieusement** → réponses aberrantes
indétectables (observé avec Groq/OpenRouter).

**Cible** : la réponse porte un marqueur de dégradation, ou l'API renvoie une
erreur explicite si aucune observation fiable n'existe.

### Tâches

- [x] T3.1 — `llm/provider.py` : `_decide_via_mock_fallback()` centralise
      les 9 sites de repli (clé absente + erreur API après retry) et
      incrémente `adapter.degraded_calls`.
- [x] T3.2 — `agent/loop.py` : baseline `degraded_calls` capturée en
      début de run, comparée après chaque `decide` → `context.degraded`.
      `agent/runtime.py` : suffixe "Mode dégradé : le service IA est
      temporairement indisponible…" ajouté à la réponse.
- [x] T3.3 — `api/routes.py` : `ChatResponse.degraded: bool` propagé
      depuis `context.degraded` (visible aussi dans le flux SSE
      `completed`).
- [x] T3.4 — `index.html` + `ChatCanvas.tsx` : badge ambre
      "Mode dégradé" dans l'en-tête de la carte réponse.
- [x] T3.5 — Tests `test_agent_loop.py` (+3) : adapter Gemini avec clé
      placeholder → `context.degraded=True` + `degraded_calls>=1` ;
      adapter sain → `degraded=False` ; runtime → notice dans la réponse.

---

## AX-04 — Fonctions de date dans les filtres

**Problème** : "par mois", "en 2026", "ce trimestre" obligent le LLM à
calculer des bornes `greater_than`/`less_than` — il se trompe souvent
(bornes fausses, format invalide → crash avant le fix date).

**Cible** : opérateur `during` ou fonctions de troncature
(`year`, `month`, `quarter`) utilisables dans `path`/`operator`/`value`.

### Tâches

- [x] T4.1 — `_apply_filter` (`data/query_engine.py`) : opérateur `during`
      → `_during_bounds()` traduit 'YYYY' / 'YYYY-MM' / 'YYYY-Qn' /
      'YYYY-MM-DD' en bornes `>= start AND < end` ; valeur invalide →
      `sa.false()` (0 ligne, jamais de filtre ignoré silencieusement).
- [x] T4.2 — Approche retenue : bornes Python (pas d'`extract` SQL) —
      portable SQLite/MySQL/PG ; types date vs datetime respectés ;
      valeurs déjà coercées en date/datetime acceptées (jour unique).
- [x] T4.3 — Schéma `query_data.py` : `during` dans l'enum + formats
      documentés dans `value`.
- [x] T4.4 — Prompt système : "préférer `during` aux bornes
      greater_than/less_than calculées à la main".
- [x] T4.5 — Tests : année/mois/jour/invalide sur `date_naissance`
      (sqlite) + vérif directe PG : 2026→200+, 2026-06→168,
      2026-Q1→200+, 2026-06-15→5.
- [x] T4.6 — Test réel : "combien de commandes en juin 2026 ?" →
      **168** (exact, correspond au SQL direct). 216 tests passent.

---

## AX-05 — Mémoire de session et contexte conversationnel

**Problème** : l'agent ré-explore (`discover_model` ×4), retente des filtres
qui ont déjà retourné 0 résultat, et ne garde pas l'entité "courante" entre
questions de suivi ("et ses cotisations ?").

**Cible** : le contexte porte l'état exploré et les résultats vides pour
éviter les répétitions ; les questions de suivi héritent de l'entité
précédente.

### Tâches

- [x] T5.1 — `agent/context.py` : section "Queries Already Tried This Turn"
      (entity + filtres + statut + count, dédup, flag `EMPTY: do not retry
      identical filters`) + guideline prompt anti-répétition.
- [x] T5.2 — `AgentContext.context_entity` : `extract_focus_entity()` depuis
      les observations (query_data/render_view/create/update) ; injecté via
      section "=== Conversation Context ===" ("Focus entity from the
      previous exchange… resolve pronouns against it").
- [x] T5.3 — Mémoire inter-tours : `ConversationSession.context_entity` +
      `known_entities` (persistés par session dans `routes.py` via
      `extract_known_entities()` → section "Entities Already Discovered").
      CLI : `inherit_session_state=True` dérive l'état depuis
      `runtime.last_context` (session unique).
- [x] T5.4 — Tests `test_agent_loop.py` : sections prompt, dédup, extraction,
      héritage runtime avec/sans flag (7 tests ajoutés).
- [x] T5.5 — Test réel :8011 (ventes) — Q1 "canaux de vente + CA" puis
      Q2 "et combien de commandes ont été passées ?" → contexte ventes
      résolu sans re-préciser l'entité. ⚠ Anomalie découverte : réponse
      "6000 commandes par canal, 24000 total" alors que `sales_orders`
      contient 6000 lignes — le `count` agrégé sur jointure surestime
      (à couvrir par AX-06 auto-vérification).

---

## AX-06 — Auto-vérification et détection de données dégénérées

**Problème** : Axora répond sans vérifier la plausibilité — le dump POS ne
contient de ventes que pour 1 produit sur 80, et l'agent l'a découvert par
hasard. Un agent "intelligent" signale les anomalies.

**Cible** : checks de cohérence déterministes + signalement proactif.

### Tâches

- [x] T6.1 — Backend : check "données peu diversifiées" — version simple
      retenue : guideline LLM (T6.2) plutôt que count distinct supplémentaire.
- [x] T6.2 — Guideline prompt : "Verify plausibility before answering" —
      groupe unique, counts incompatibles avec le total, données
      dégénérées → le signaler honnêtement ; ne jamais inventer de totaux.
- [x] T6.3 — `find_unverified_numbers()` dans `runtime.py` : extrait les
      nombres du `final_answer` (formats FR/US gérés), les compare aux
      observations + message user + historique (tolérance 1%) ; absent →
      `logger.warning("[AX-06] …")`, non bloquant.
- [x] T6.4 — Tests `test_response_verification.py` (5 tests) + test réel
      :8011 — "commandes par canal" → 1491+1493+1516+1500 = 6000 exact,
      aucun warning (chiffres tous tracés).

### Note investigation (2026-12-28)

Le "24000 commandes" observé sur :8011 n'est **pas** un bug du moteur :
`group_by sales_channel + count` retourne 1516+1500+1493+1491 = 6000
exact. L'agent a probablement fait 4 `count` non filtrés puis sommé.
→ Confirme le besoin T6.3 (vérification) + T6.2 (guideline).

---

## AX-07 — Choix du modèle LLM pour la boucle agent

**Problème** : `gemini-3.5-flash-lite` est rapide mais faible en raisonnement
agentique (ne conclut pas, filtres malformés, réutilise des observations).

**Cible** : évaluer et configurer un modèle plus costaud pour la boucle,
garder le lite pour les réponses simples si pertinent (routing par
complexité = phase ultérieure).

### Tâches

- [x] T7.1 — Benchmark partiel (quota free tier). Protocole : 8 questions
      identiques sur :8011 (flash-lite) et :8012 (flash), puis 4 questions
      espacées de 70s sur lite.
- [x] T7.2 — Résultats documentés ci-dessous.
- [x] T7.3 — `.env.example` documente la contrainte quota par modèle.
- [ ] T7.4 — (Plus tard) routing : classifier la demande → modèle lite
      ou costaud.

### Résultats benchmark (2026-12-28, base ventes POS)

| Modèle | Quota free tier observé | Résultat |
|---|---|---|
| `gemini-3.5-flash-lite` | **15 req/min** (+ TPM) | 3 premières questions OK (~18-20s) puis 429 → Mock. Avec espacement 70s : **4/4 correctes** (14-41s), zéro dégradé |
| `gemini-3.5-flash` (résolu en `gemini-3.6-flash` côté API) | **20 req/JOUR** par projet+modèle | Épuisé dès les 2-3 premières questions (boucle agent = 5-10 appels/question) → `retryDelay` ~18h. **Inutilisable en gratuit pour l'agentique** |

**Recommandation** : `gemini-3.5-flash-lite` reste le défaut free-tier
raisonnable. Pour un vrai gain qualité il faut : tier payant Gemini,
Groq payant, ou un provider type OpenRouter payant. Le plan (AX-02)
pourra être re-testé sur un modèle costaud quand un budget sera dispo.

**Anomalie détectée** : "produits les plus vendus 2026" → lite a répondu
19 750 unités là où une requête précédente disait 19 800 — écart à
investiguer (probablement filtres de dates légèrement différents).
À couvrir par les evals AX-08.

### Notes

- Instance :8012 (flash) arrêtée après benchmark — quota journalier mort.

---

## AX-08 — Jeu d'évaluation (evals) par domaine

**Problème** : on teste à la main ; aucune régression mesurable.

**Cible** : ~30 questions par domaine avec réponses attendues, exécutables
en CI ou script local.

### Tâches

- [x] T8.1 — Format YAML dans `evals/` : `question`, `session` (regroupe les
      suites de questions dans une même conversation), `expect`
      (`contains_any`/`contains_all`/`not_contains`/`regex`/
      `min_response_length`/`degraded_must_be_false`), `note`.
- [x] T8.2 — Seed eval : `evals_pos.yaml` (12 questions, ground truth SQL
      relevé : 6000 commandes, 80 produits, 300 clients, 168 commandes
      juin 2026, CA 64,8 Md, produit dégénéré…) + `evals_eglise.yaml`
      (12 questions : 206 membres, 9 fiangonana, 10 événements, suite
      de suivi AX-05).
- [x] T8.3 — Runner `evals/run_evals.py` : `--domain pos|eglise|all`,
      `--base-url`, `--limit`, `--delay` (quota LLM), `--timeout`,
      `--verbose` ; code de sortie = nb d'échecs (CI-friendly) ;
      normalisation espaces/casse pour le matching.
- [x] T8.4 — Baseline POS exécutée (2026-12-29, :8011, delay 60s) :
      **1/12 PASS** — mais décomposer honnêtement :

      | Catégorie | Questions | Verdict |
      |---|---|---|
      | Quota Gemini (429 → Mock → degraded) | pos-06 → pos-12 (7) | infra, pas qualité — free tier ~500 req/jour ou TPM saturé par les gros prompts |
      | Réponses fausses non dégradées | pos-01 "1 commande", pos-02 "1 produit", pos-03 "10 clients" | **vrai signal qualité** : l'agent déduit le count des lignes retournées au lieu de l'agrégat |
      | Chiffre faux | pos-04 CA "65 145 875 400" vs SQL "64 844 133 888" (~0,5% d'écart) | **vrai signal** : probablement somme sur le mauvais champ (payments/items vs orders.total_amount) |
      | Correct | pos-05 (168 commandes juin 2026) | PASS |

      **Enseignements** :
      1. Les evals consomment ~5-10 appels LLM/question → le free tier
         Gemini ne peut pas faire une baseline complète ; il faut
         `--delay 120+` ou un tier payant / autre provider.
      2. Bug qualité réel à investiguer : counts erronés sur lookups
         simples (pos-01/02/03) — l'agent semble compter les lignes
         d'observation plutôt que utiliser `count`/`group_by`.
      3. pos-04 : vérifier quel champ le LLM agrège pour le CA.
      4. Prochaine baseline : relancer avec `--delay 120` ou quota payant,
         et église (:8001) séquentiellement (quota partagé).

- [x] T8.5 — **Baseline payante exécutée** (2026-12-29, :8015,
      gemini-3.5-flash, tier payant Google AI Studio) : **12/12 PASS**
      en 335s. Cause racine des échecs précédents identifiée et corrigée :
      `func.count()` sans field perdait le FROM SQL (count=1 partout) —
      fix `ba95f85`. pos-04 (CA) passe aussi : le modèle payant choisit
      le bon agrégat. Reste à faire : baseline église (:8001) et
      régression flash-lite pour mesurer l'écart modèle.

---

## AX-09 — Parcours d'installation PostgreSQL dédié

**Problème** : `install-mysql` est MySQL-only ; pour `ventes.sql` on a dû
faire introspect → import → uvicorn à la main. Un client POS ne peut pas
suivre ce parcours.

**Cible** : commande d'installation générique par dialecte ou
`install-postgres` miroir de `install-mysql`.

### Tâches

- [x] T9.1 — `cli.py` : commande `install-postgres` (plan, confirmation
      `--yes`, options PG + LLM, impression de la commande de lancement).
- [x] T9.2 — Réutilise `introspect_sql_file` ; import via psycopg3
      (multi-statements natif, pas de psql requis) ; identifiants validés
      par regex PostgreSQL ; méta-commandes `\` du dump ignorées.
- [x] T9.3 — `setup/postgres_install.py` : `build_postgres_install_plan`
      + `install_postgres_from_dump` (manifeste → CREATE DATABASE si
      absente → import transactionnel → env 0600 avec DATABASE_URL,
      SEMANTIC_MODEL_PATH, LLM_*).
- [x] T9.4 — Test de bout en bout réussi : `ventes.sql` → base
      `ventes_ax09` (6000 commandes vérifiées) → env → API :8013
      servant le modèle `ventes_ax09`.
- [x] T9.5 — Doc ajoutée dans
      `docs/axora_3.7-Jalon_7_Installation_Autonome_Axora.md` (Lot 3).

### Limites connues

- Le serveur PostgreSQL doit être **déjà accessible** (pas de bootstrap
  Docker comme install-mysql) — volontaire pour viser les PG managés.
- L'import suppose un dump "monobase" sans `CREATE DATABASE`/`\c`
  (meta-commandes ignorées, mais un changement de base en cours de dump
  casserait l'import).
- Pas de réimport idempotent : la base existante n'est jamais écrasée
  (CREATE DATABASE IF NOT EXISTS implicite ; le dump est rejoué tel quel —
  à documenter : prévu pour base neuve).

---

## AX-10 — Onboarding "from scratch" : Axora co-construit le modèle (profil 3)

**Contexte** : 3e profil client — **aucune base de données initiale**.
Axora doit préparer tout l'environnement : base, schéma, manifeste
sémantique, données de démo, API. Capacité native partiellement existante
(`install --demo` + `DynamicSchemaMigrator`), mais codée en dur sur le
manifeste paroissial.

**Cas d'usage client** : gestion des paiements de scolarité. Le client ne
connaît ni "entité", ni "attribut", ni "table" — il décrit son métier en
langage naturel ("je veux suivre les paiements des élèves par classe et
par mois") et Axora doit concevoir le modèle pour lui.

**Spécificité majeure** : pour ce profil, **Axora a le droit de faire
évoluer le schéma en fonction de l'intention de l'utilisateur** —
l'utilisateur peut demander "ajoute le suivi des bourses", "il me faut
aussi les notes", et Axora modifie le schéma (nouvelle entité, nouvel
attribut, nouvelle relation) de façon contrôlée et réversible.

### Sous-chantiers

#### AX-10a — Outil de conception de modèle (`design_model`)

- [x] T10a.1 — `src/axora/tools/design_model.py` : l'agent soumet un
      manifeste candidat (dict ou string YAML, wrapper `model` accepté) →
      validation `SemanticModel` (pydantic) + validation croisée
      (cibles de relations existantes, cardinalités, types supportés par
      `dynamic_models._column_type`). Résumé **métier** retourné
      (entités, attributs, relations — jamais le YAML brut). Enregistré
      dans `routes.py` + `cli.py` ; guideline prompt "from scratch".
- [x] T10a.2 — Validation : schéma pydantic + types
      (`uuid/integer/number/boolean/date/datetime/text/string`) +
      relations cohérentes. Erreurs retournéesgroupées à l'agent.
- [x] T10a.3 — Boucle d'entretien : `ask_user` existant + guideline
      prompt (interviewer avant de figer). Reste à valider en réel avec
      un modèle costaud (flash-lite ne planifie pas — AX-02).
- [x] T10a.4 — Preview : le `data` retourné contient le résumé métier
      par entité ; `save_path` persiste le YAML validé (prêt pour
      `install-postgres --from-scratch`). Confirmation explicite requise
      par la guideline — à durcir en T10d.2.

#### AX-10b — Évolution du schéma à l'intention

- [x] T10b.1 — `tools/evolve_schema.py` : `changes.add_entities` /
      `add_attributes` ({Entité: {attr}}) / `add_relationships` — merge
      dans le manifeste courant puis `DynamicSchemaMigrator` applique au
      schéma DB. Additif uniquement : doublons, cibles inconnues et
      entités existantes rejetés.
- [x] T10b.2 — Guideline : l'outil est exposé à l'agent ; la détection
      d'intention reste à affiner (même limite flash-lite qu'AX-02).
- [x] T10b.3 — Versioning : backup `<manifeste>.versions/<nom>-v<x.y>.yaml`
      avant écriture ; version mineure incrémentée (1.0→1.1).
      Rollback = restaurer le backup (manuel pour l'instant).
- [x] T10b.4 — Garde-fou : `SCHEMA_EVOLUTION_ENABLED` (config.py, défaut
      **false**) — l'outil refuse sinon ; `install-postgres
      --from-scratch` écrit `SCHEMA_EVOLUTION_ENABLED=true` dans le env
      API. Validation du manifeste fusionné réutilise `design_model`.
      Audit : backup + version dans la réponse de l'outil.

#### AX-10c — Bootstrap from scratch bout en bout

- [x] T10c.1 — `install-postgres --from-scratch --manifest <yaml>` :
      `install_schema_from_scratch()` dans `postgres_install.py` — base
      créée si absente → `DynamicSchemaMigrator` applique le schéma →
      env API via `_write_api_env` (factorisé, valeurs quotées). Plan +
      confirmation `--yes`/`--plan` comme le mode dump.
      **Testé** : manifeste `gestion_scolarite` (4 entités) → base
      `scolarite_ax10` → 4 tables avec FK → API :8014 OK.
- [x] T10c.2 — `data/generic_seed.py` : `seed_model()` générique —
      valeurs plausibles par type, ordre topologique (Kahn) pour les FK
      many-to-one, skip des tables non vides. `install-postgres
      --from-scratch --seed [--seed-per-entity N]`. **Testé** :
      scolarite_seed2 → 16 enregistrements, FK 4/4 remplies (bug colonnes
      FK hors attributs corrigé).
- [x] T10c.3 — **Boucle onboarding prouvée en réel** (2026-12-29,
      gemini-3.5-flash payant, :8016→:8017) : client "gestion des
      paiements de scolarité" sans vocabulaire technique → interview
      `ask_user` en langage métier → proposition 4 entités → confirmation
      → `design_model` + `save_path` → `scolarite_manifest.yaml` (v1.0)
      → `install-postgres --from-scratch --seed` → base `scolarite_live`
      + API :8017 répondant en métier ("5 élèves, 5 classes").
      Pas de commande one-shot `axora onboard` — la chaîne multi-tours
      via `/api/v1/chat` suffit ; un wrapper CLI reste un nice-to-have.
      Fix inclus : seed PK uuid (`generic_seed.py`) + hot-reload du
      modèle après `evolve_schema` (`SemanticModelService.reload` +
      rebuild tables — l'agent voit les nouvelles entités sans restart).
      **Testé aussi** : "ajoute le suivi des parents" → proposition →
      confirmation → v1.1 + table `parents` ; puis "ajoute les notes" →
      v1.2 + table `notes` + requête immédiate OK (hot-reload).
      Note : au 1er appel evolve_schema l'agent a répondu "non
      disponible" sans appeler l'outil (le `confirmed` manquait
      probablement) — au 2e essai explicite ça a marché. À surveiller :
      la guideline pourrait insister sur retry après CONFIRMATION_REQUIRED.
- [x] T10c.4 — Réutilisation respectée : `postgres_install.py` +
      `DynamicSchemaMigrator` + `SemanticModelService` partagés ; pas de
      duplication du flux `install --demo`.

#### AX-10d — UX conversationnelle

- [x] T10d.1 — Langage métier : `design_model`/`evolve_schema` retournent
      des résumés métier ; guideline prompt interdit YAML/tables/colonnes.
- [x] T10d.2 — Confirmation **déterministe** : `design_model` refuse
      `save_path` sans `confirmed=true` ; `evolve_schema` refuse tout
      appel sans `confirmed=true` — l'agent doit obtenir un oui explicite.
- [x] T10d.3 — Parcours "nouveau client sans base" **validé en réel**
      le 2026-12-29 (voir T10c.3) : bootstrap manifest vide (:8016) →
      interview → design_model → install --from-scratch → evolve_schema
      à chaud. Reste à écrire la doc utilisateur `docs/` (prochain
      commit doc).

### Fichiers concernés (probables)

- `src/axora/tools/` : nouveaux `design_model.py`, `evolve_schema.py`
- `src/axora/setup/postgres_install.py` : mode from-scratch
- `src/axora/setup/demo_install.py` : généraliser seed/migration
- `src/axora/semantic/` : versioning manifeste
- `src/axora/data/` : DynamicSchemaMigrator (existant, à réutiliser)

### Statut global

**[x] terminé** — boucle complète prouvée en réel le 2026-12-29 avec
gemini-3.5-flash (tier payant) : onboarding from scratch + seed +
évolution de schéma à l'intention avec hot-reload. Reste uniquement la
doc utilisateur (T10d.3 partiellement — validation faite, page `docs/`
à rédiger).

---

## AX-11 — Vues enrichies : statistiques et diagrammes

**Problème** : les vues actuelles sont limitées — `chart` ne rend que
des barres CSS et une légende sans camembert, `line` déclaré mais non
implémenté, aucun diagramme.

**Spec complète** : `docs/axora_4.3-Vues_Enrichies_Statistiques_et_Diagrammes.md`

### Tâches

- [x] T11.1 — Vendor local ECharts 5.5.1 + Mermaid 10.9.3 dans
      `src/axora/web/vendor/` + `app.mount("/static")` dans main.py.
      Offline-first, pas de CDN pour ces libs.
- [x] T11.2 — `DiagramViewBuilder` (view_type `diagram` :
      flowchart/er/org/sequence/graph, source Mermaid, fallback
      nodes/edges) + `DynamicGridViewBuilder` (view_type `grid` :
      rôles title/subtitle/badge/image/meta + déduction auto via
      allowed_values) + `series_groups` multi-séries dans
      DynamicChartViewBuilder ; enregistrés dans routes.py.
- [x] T11.3 — Frontend : `renderEChartsView` (bar/line/area/pie/donut
      + multi-séries groups), `renderMermaidView` (securityLevel
      strict + fallback source si syntaxe invalide), grille `grid`
      responsive, init post-injection, erreurs gracieuses.
- [x] T11.4 — Guideline agent `render_view` : correspondance
      intention → vue (grid=parcours visuel, chart=stats avec choix
      pie/line/bar/stacked, diagram=relations/flux Mermaid).
- [x] T11.5 — Tests : +7 unitaires (diagram, grid, series_groups,
      endpoint view types) — 244 verts. **Vérifié en réel** :8015 —
      chart CA/canal, diagramme ER mermaid, grille produits.
      Reste V2 : stacked/scatter/heatmap complets, sequence/org
      dédiés, Cytoscape graphes libres, cartes cliquables.

---

## AX-12 — Plateforme SaaS : identité, billing, vitrine

**Spec complète** : `docs/axora_4.4-Plateforme_SaaS_Identite_Billing_et_Presentation.md`

**Décisions** : SaaS hébergé · paiement manuel V1 · tout dans `axora/` ·
modularité extractible (ports/adapters, routers minces, dépendances
injectées — chaque domaine extractible en service HTTP sans casser le reste).

### Tâches

#### P0 — Identité & multi-tenant

- [x] T12.1 — `auth/` : Account (control_plane.db), bcrypt, JWT session,
      `IdentityProvider` (port). Signup/login/logout/me.
- [x] T12.2 — `tenants/` : `TenantResolver` (account_id → session_factory,
      cache engines) + `TenantProvisioner` (crée DB + manifest via la
      machinerie install existante). Base par tenant, isolation totale.
- [x] T12.3 — Refactor injection : `routes.py`/`runtime.py` résolvent
      `current_account` + session tenant par requête (fini le
      `session_factory` global unique pour les routes métier).
- [x] T12.4 — Cloisonner `observation_store` + conversations par
      `account_id` (aujourd'hui global en mémoire → fuite inter-clients).
- [x] T12.5 — Middleware auth : `/chat*` `/account` `/admin/*` protégés ;
      `/` vitrine + `/health` publics. Tests d'isolation 2 comptes.

#### P1 — Billing V1

- [x] T12.6 — `billing/models.py` : Subscription (trial/standard/pro),
      CreditLedger append-only (balance_after figé), UsageEvent
      (model + tokens_exact requis).
- [~] T12.7 — `CreditGate` (port) + `metering.py` : encapsule l'appel LLM
      dans la boucle agent, débite par tokens réels, refuse si solde
      insuffisant avant l'appel. **Partiel** : débit forfaitaire
      `CREDITS_PER_MESSAGE`=1/message implémenté ; metering
      tokens réel à affiner (usage_events stocke model+iterations).
- [x] T12.8 — `/account` : solde, usage paginé, historique ledger.
- [x] T12.9 — `/admin` : liste comptes, recharge manuelle crédits,
      changement plan (role=admin).
- [x] T12.10 — Essai : 500 crédits bootstrap, `trial_ends_at`, politique
      de blocage à l'expiration (lecture seule vs coupure — à trancher).

#### P2 — Vitrine & compte

- [x] T12.11 — `web/landing.html` sur `/` : features, tarifs, CTA
      inscription (statique, zéro build).
- [x] T12.12 — Page `/account` complète : jauge crédits, graphe usage,
      recharge (en attendant P3 : instructions virement).

#### P3 — Paiements automatiques

- [x] T12.13 — Port `PaymentProvider` (create_checkout, webhook,
      verify) — jamais d'appel PSP direct depuis billing.
- [x] T12.14 — Impl FedaPay (Mobile Money MG) puis Stripe ;
      webhook → `credit_ledger(+N, reason=payment)`.
      **Activation différée** : en attente environnements UAT/PREPROD/PROD —
      guide complet `docs/axora_4.7-Gestion_Paiements_FedaPay_Stripe.md`
      (clés sandbox/live, webhook, checklist go-live).

#### Transverse

- [ ] T12.15 — RGPD : suppression compte = drop DB tenant + purge
      control_plane ; anonymisation usage_events.
- [ ] T12.16 — Doc utilisateur parcours SaaS (suite de T10d.3).

---

## AX-13 — Persistance & historique des conversations

**Étude complète** : `docs/axora_4.5-Persistance_et_Historique_Conversations.md`

**Constat** : conversations en dict mémoire (perdues au restart,
invisibles multi-worker) ; `conversation_id` volatile côté front (F5 =
nouvelle discussion) ; historique **intégral** renvoyé au LLM à chaque
tour → coût tokens quadratique, incompatible avec le billing crédits
et l'échelle cible (millions d'utilisateurs).

**Recommandation étude** : Option A — tables `axora_conversations` /
`axora_messages` dans la **base tenant** (isolation par construction,
RGPD = drop DB), derrière un port `ConversationStore` extractible ;
fenêtre glissante bornée pour le contexte LLM ; sidebar conversations +
localStorage côté front ; vues persistées en JSON pour rejouer les
graphiques.

### Tâches

#### H1 — Persistance (socle)

- [x] T13.1 — Port `ConversationStore` (Protocol) + `InMemoryConversationStore`
      (remplace le repo dict actuel, mode legacy/evals inchangé).
- [x] T13.2 — `SqlConversationStore` : tables `axora_conversations` /
      `axora_messages` créées par le migrateur tenant (hors manifeste
      métier, préfixe `axora_`) ; cursor pagination ; titre auto.
- [x] T13.3 — Endpoints : `GET /conversations` (liste), `GET /{id}`
      (historique paginé), `DELETE /{id}`, `PATCH /{id}` (renommer) —
      tous owner-scoped via le runtime tenant.
- [x] T13.4 — Frontend : sidebar « Conversations », `localStorage`
      dernier conversation_id, chargement historique à l'ouverture,
      bouton « Nouvelle conversation ».

#### H2 — Fenêtre de contexte (coût borné)

- [x] T13.5 — `history_window(max_messages=N)` dans le store +
      `tokens_estimate` par message ; `AGENT_HISTORY_WINDOW` configurable.
- [x] T13.6 — Tests : coût prompt constant sur conversation longue ;
      messages anciens toujours visibles dans l'historique UI.

#### H3 — Vues persistées

- [x] T13.7 — `view_data JSONB` sur message assistant → charts/tableaux
      rejouables après F5 (données compactes, pas payload rendu ; plafond
      de taille) ; fallback texte si absent.

#### H4 — Résumé roulant (qualité long terme)

- [x] T13.8 — Compaction asynchrone : résumé des messages exclus
      (flash-lite) injecté en tête de contexte ; `summary_through_message_id`
      persisté, régénération incrémentale.

#### H5 — Durcissement scale

- [ ] T13.9 — Rétention par plan (Standard 12 mois / Pro illimité),
      purge par job tenant.
- [ ] T13.10 — FTS dans la base tenant (SQLite FTS5 / tsvector PG) —
      jamais de moteur central ; métriques taille/latence du store.

---

## Ordre suggéré

1. **AX-01** render_view déterministe — impact immédiat, purement backend.
2. **AX-03** sortie du repli silencieux — petit, fiabilise tout le reste.
3. **AX-02** planification — plus gros morceau, meilleur ressenti "agent".
4. **AX-04** dates `during` — suite logique des filtres.
5. **AX-05 / AX-06** mémoire & auto-vérification.
6. **AX-07 / AX-08** modèle & evals — transverse, à planifier.
7. **AX-09** install PostgreSQL — chantier produit à part.

## Résultats / notes de session

- 2026-… : bugs corrigés avant ce backlog — coercition types filtres
  (`f8dc506`), agrégations group_by/measures/sort + fix `date.strptime`
  + filtres malformés (`72373ea`), prompt render_view (commit à venir).
- Donnée POS dégénérée constatée : 30000 lignes `sales_order_items`
  pointent toutes `product_id=47` → "top 5" = 1 produit légitime.

---

## AX-14 — Espaces organisationnels (multi-utilisateurs, multi-projets via chat)

**Étude** : `docs/axora_4.8-Espaces_Organisationnels_Multi_Projets.md`

**Vision** : organisations avec plusieurs utilisateurs et plusieurs
projets (CRM, ERP…) — chaque projet = une base isolée, chaque membre =
un accès assigné par rôle (viewer/editor/admin). **Tout via le chat** :
« crée un espace CRM », « ajoute Marie en lectrice sur l'ERP ».

**Socle existant réutilisé** : isolation par base tenant (engine,
manifest, conversations `axora_*` déjà scopés par projet), port
`CreditGate`, runtime par clé → généralisé `account → project`.

### Tâches (phases O0→O4)

- [x] O0 — Tables `organizations`/`projects`/`project_members` +
      migration compte→org implicite + `TenantManager.resolve(project)`
      *(commit a908d09 — migration live vérifiée sur :8018)*
- [x] O1 — Rôles : viewer = runtime sans outils d'écriture (structurel),
      guard 403 membership, endpoints `/org/members` (+ rôle projet,
      retrait, invitation email inconnu)
- [x] O2 — Outils chat control-plane : `org_overview`, `project_manage`,
      `member_manage` + invitations par email (acceptation au login,
      migration solo auto) — *commit b86de71, vérifié live sur :8018*
- [~] O3 — Frontend : sélecteur d'espaces sidebar **fait** (b86de71) ;
      reste page org `/account` (membres, invitations, suppression)
- [ ] O4 — Billing pool org + quotas

**Décisions actées** : une org par compte ; crédits **poolés au niveau
org** (modèle ChatGPT Team) ; rôles viewer/editor/admin par projet ;
suppression projet = archive puis drop différé ; org personnelle
solitaire migrée automatiquement quand le membre rejoint une équipe.

**Reste** : acceptance des invitations (`org_invites`), suppression de
projet (archive), sélection d'espace dans l'UI.

---

## AX-15 — Import de fichiers & pièces jointes (chat)

**Étude** : `docs/axora_4.9-Import_Fichiers_Pieces_Jointes.md`

**Vision** : l'utilisateur dépose un fichier dans le chat (CSV, Excel,
PDF, Word, texte, image) et Axora l'exploite — comme ChatGPT/Gemini.
Chaque fichier appartient à un **espace de travail** (isolation AX-14).

**Architecture** : port `FileStore` (impl locale V1 → S3-compatible V2,
pattern `ConversationStore`), table `axora_files` dans la base projet,
extraction de texte async (pdf/docx/xlsx/csv), injection bornée dans le
prompt + outil `read_file` paginé.

### Tâches (phases F1→F4)

- [x] F1 — Port `FileStore` + impl locale + `axora_files` + endpoints
      `/files` (upload/list/get/delete) + validation MIME/taille
- [x] F2 — Extraction texte async (pdf/docx/xlsx/csv/txt) + injection
      prompt + outil `read_file` paginé
- [x] F3 — Pièces jointes UI chat (paperclip, chips, statuts) + quotas
      par plan (`FILE_QUOTAS_JSON`, plan billing résolu par requête)
- [x] F4 — `S3FileStore` (boto3, env vars) + `storage_bytes` par projet
      dans `/org/projects` — *commit 6da4467*

**Reste / différé** : test live S3 (bucket réel), antivirus (ClamAV ou
service), OCR/images, suppression fichiers en lot, fichiers dans le mode
legacy (:8015 — SaaS uniquement pour l'instant).

**Décisions appliquées** : 10 Mo défaut (5 Mo trial / 25 Mo pro),
formats pdf/docx/xlsx/csv/txt/md/json + images stockées, viewer =
lecture (read_file disponible, pas d'upload restrictif V1), stockage
**inclus dans les plans** avec quotas.

---

## AX-16 — Vues interactives (édition directe dans les vues)

**Étude** : `docs/axora_5.0-Vues_Interactives_Edition_Directe.md`

**Vision** : les vues générées (tableaux, grilles) deviennent vivantes —
clic ligne → modifier/supprimer/ajouter un enregistrement sans quitter
le chat. Le chat pour les intents complexes, le clic pour le répétitif.

### Tâches (phases V1→V3)

- [x] V1 — Endpoints `/records` (schema/get/create/patch/delete) +
      `delete_record` dans MutationEngine + guard viewer + modal
      édition/suppression/ajout sur vues table & grid
      *(implémenté — 279 tests verts, vérifié live : CRUD Contact,
      viewer → 403 + `can_write=false`)*
- [x] V2 — Tri clic en-tête, édition inline cellule, pagination
      *(client-side 25/page ; pagination serveur réelle à faire si >200 lignes)*
- [x] V3 — Drag & drop (si attribut `position|ordre|rank` dans le
      manifeste) + pièces jointes liées aux enregistrements
      *(colonnes entity/record_id sur axora_files, POST /files?entity&
      record_id, POST /files/{id}/link, GET /files?entity&record_id,
      section PJ dans la modale, outil agent list_attachments)*
- [ ] V4 — Soft-delete / audit trail des suppressions directes
      (actuellement hard delete, cohérent avec delete_record agent)
- [x] Pagination serveur réelle : spec de requête persistée dans
      l'observation → propagée au payload de vue (`data.query`) →
      `POST /records/query` (mêmes filtres/tris, COUNT DISTINCT pk,
      ORDER BY chemins relationnels) — le frontend pagine/serve 25
      lignes/page sur TOUTE la table, plus seulement les 200 premières
- [x] Export CSV/XLSX depuis les vues : `POST /records/export` respecte
      les filtres de la vue (≤5000 lignes, BOM UTF-8, en-têtes = labels
      manifeste) + fallback CSV client pour les vues sans spec ;
      bouton « ⤓ Exporter » sur tables et grilles
- [x] Fix enrichissement relations : libellé via attributs sémantiques
      de la cible (avant : m.get("nom") sur colonnes brutes → UUID
      brut pour les manifestes à colonnes ≠ noms d'attributs)

**Correctif import en masse (post-test live MadaTech)** :
- [x] `_map_and_convert_payload` tolère les noms de colonnes bruts
      (ex. `hire_date` → attribut `date_embauche`) + cast UUID
      non-UUID en string ne plante plus
- [x] Outil agent `import_records` (batch ≤200, savepoint/ligne,
      erreurs collectées par index, `unique_attribute` pour réimport
      idempotent) — enregistré SaaS + legacy, guideline agent
- [x] Upsert : `on_conflict='update'` met à jour les doublons
      (index valeur_unique → pk, update_record validé)
- [x] Résolution FK par code métier : `manager_id='EMP001'` est
      résolu automatiquement contre les attributs string/number de
      l'entité cible (exactement 1 match requis, ambigu → erreur
      rapportée) — passe POST-insert donc auto-références OK quel
      que soit l'ordre des lignes. Vérifié live sur MadaTech.

**Socle existant** : rows contiennent déjà l'ID ; MutationEngine valide
les règles métier ; rôles projet déjà résolus.

---

## AX-17 — Photos de profil & images dans les vues

**Problème** : un fichier image uploadé n'apparaissait pas dans le
profil d'un collaborateur — il était stocké sans lien vers
l'enregistrement (`entity`/`record_id` NULL), non servi en inline,
et aucune convention « photo » n'existait.

**Livré** :
- [x] Convention `_photo_url` : la **première image** `image/*` liée
      à un enregistrement (`axora_files.entity`/`record_id`) est
      injectée dans chaque ligne par `QueryEngine` (execute_query +
      query_page) — une seule requête groupée par page, silencieuse
      si `axora_files` absente (legacy)
- [x] Outil agent **`attach_file`** : lie un fichier (id ou nom)
      à entity+record_id, ou détache — l'agent peut donc poser la
      photo d'un profil en une phrase ; `list_attachments` expose
      désormais `mime` + `url`
- [x] `GET /files/{id}/download?inline=1` → `Content-Disposition:
      inline` (affichage `<img>` navigateur) ; sans param = attachment
- [x] Builders table/grid : union des clés des ~10 premières lignes
      → la colonne `_photo_url` apparaît même si la 1ʳᵉ ligne n'a
      pas d'image ; grille déduit role `image` (token `url`)
- [x] Frontend : vignette ronde dans la cellule `_photo_url`
      (non éditable), `axoraAssetUrl()` ajoute `project_id` aux URLs
      `/api/` internes (multi-projets), miniatures `image/*` dans la
      section pièces jointes de la modale
- [x] Guideline agent : utiliser `attach_file` pour illustrer un
      enregistrement (photo de profil, document)

**Vérifié live** : `avatar1.jpeg` attaché à un employé MadaTech →
`_photo_url` injecté → `download?inline=1` sert le JPEG (200,
image/jpeg, 32 Ko).

**Reste possible** : recadrage/redimensionnement à l'upload,
OCR sur les images, image principale explicite (vs convention
« première image »), upload direct de photo depuis la modale.
- [x] Flag `hidden: true` sur AttributeDefinition : attribut conservé en
      base/vues/export mais masqué du formulaire d'édition — appliqué à
      `id_employe` et `nom_complet` du manifeste MadaTech (doublons
      techniques/dérivés)
- [x] Fix pré-remplissage modale : lookup `record[attribut]` puis
      `record[colonne]` (les lignes de vue sont sémantiques, GET /records
      renvoie les colonnes) + applyRecordToView écrit la clé sémantique
- [x] Couleurs sémantiques dans les vues : tons pastel inline pour les
      badges/statuts (vert=actif/validé, rouge=inactif/bloqué, ambre=
      attente/brouillon, cyan/homme, rose/femme) + hash stable → même
      valeur = même couleur partout ; nombres alignés droite
      (tabular-nums), dates subtiles, rayures de lignes, en-têtes
      uppercase, cartes KPI dégradées colorées, accent dans les titres
      de vues table/grid
- [x] evolve_schema : résolution de manifest_path tolérante (chemin
      repo-relatif, workspace_dir, défaut runtime) + normalisation
      `many_to_one`→`many-to-one` + description outillée (types,
      cardinalités, ne pas passer manifest_path) — corrige l'échec
      « manifeste introuvable » du module congés MadaTech
- [x] Guideline agent : evolve_schema → proposer en termes métier,
      confirmed=true, relayer le vrai message d'erreur (fini les
      diagnostics inventés type installation_status)
- [x] Module Congé MadaTech : entité Conge (type_conge, dates,
      statut à allowed_values, motif, relation employe) + solde_conge
      sur Employe — labels FR, badges colorés, migration DB appliquée
- [x] Vues : exclusion des clés pointées (`employe.nom`) des colonnes —
      l'enrichissement relation écrivait à la fois `employe` et
      `employe.nom` → colonne en double « Tovo Andria / Tovo Andria »
      (les clés pointées restent dans les records pour tri/filtres)
- [ ] Congés : `duree_jours` calculé automatiquement + workflow de
      validation (En attente → Approuvé) + décrément `solde_conge`
      — aujourd'hui l'agent choisit le statut et les durées ne sont
      pas vérifiées (ex. « 2 semaines » = 12 joursCalendaires)

---

## AX-18 — Audit « zéro domaine codé en dur »

**Constat** : le code métier (entités, attributs, seeds) vit dans les
manifestes YAML par projet — pas dans le code. Restes de domaine
trouvés et traités :

- [x] Sidebar frontend : alertes en dur « gestion_paroissiale /
      Paroisse, Membre… » et liste d'outils obsolète → remplacées par
      fetch dynamique `/model/overview` + `/tools`
- [x] Descriptions d'outils (discover/create/query/update) :
      exemples « Membre/Paroisse/église » → exemples neutres
      (Employe/Client/manager.nom) — le LLM n'est plus biaisé vers
      le domaine paroissial
- [ ] MockLLMAdapter : fallback dégradé codé en dur sur le domaine
      paroissial (Membre/Paroisse/attributs) — acceptable pour la
      démo offline (badge « Mode dégradé » affiché) mais à rendre
      agnostique si le mode dégradé doit servir tous les projets
- [ ] `semantic/service.py` : alias member→membre codé en dur
      (vocabulairer générique, pas une entité métier — à généraliser
      ou retirer)
- [ ] `data/seed.py` + `data/models.py` + `semantic/definitions/*.yaml` :
      domaine paroissial = profil démo/legacy volontaire
      (AUTH_REQUIRED=false ou `axora install --demo`) — hors SaaS

---

## AX-19 — Vue calendrier (planning, événements, congés)

**Demande** : un type de vue `calendar` pour toute donnée planifiée —
congés, événements, planning, échéances, RDV.

**Livré** :

- [x] `DynamicCalendarViewBuilder` (`views/builders.py`) :
      auto-détection des champs date début/fin (`_pick_fields` :
      `date_*`/`*_debut`/`start*` typés `date`/`datetime` d'abord),
      titre = affichage de relation sinon 1er attribut texte,
      `kind` = attribut `allowed_values` nommé statut/status/état
      en priorité (couleur parlante), `detail` = résumé, spans
      multi-jours, garde 62 jours, tri par date
- [x] Enregistrement runtime SaaS (`tenants/manager.py`) + legacy
      (`api/routes.py`)
- [x] `render_view` : params `start_field`/`end_field`/`title_field`
      + guideline agent « préférer calendar pour données datées »
- [x] Frontend `renderCalendarView` : grille mensuelle Lu→Di,
      navigation ‹Mois/Aujourd'hui/Mois›, chips colorés par `kind`
      (badges sémantiques existants), événements multi-jours
      (chip au début, pastille ensuite), « +n autres », anneau
      aujourd'hui, clic événement → modale d'édition, « + Ajouter »
- [x] CRUD : `applyRecordToView`/`removeRecordFromView` mettent à
      jour `d.records` (le calendrier reconstruit ses events à
      chaque rendu — pas de payload `events` figé côté client)
- [x] Payload : `query` propagé (cohérent avec table/grid/chart)
- [x] Vérifié live : 3 congés Tovo Andria → 3 événements
      2027-01-04→05, 2027-03-08→12, 2027-06-14→25, kind=statut
      (« Approuvé » → vert)

**Limites / suite possible** :

- [ ] Vue semaine / jour (aujourd'hui = mois seul)
- [ ] Filtres par employé/type dans la vue calendrier
- [ ] Congés : `duree_jours` calculé + workflow validation +
      décrément `solde_conge` (cf. reliquat AX-16)

---

## AX-20 — Vue Kanban (tickets, user stories, pipeline)

**Demande** : présentation Kanban des user stories / tickets du
projet agile (MadaFlow) — avant : simple liste ou grille de fiches.

**Livré** :

- [x] `DynamicKanbanViewBuilder` (`views/builders.py`, hérite des
      helpers du builder calendrier) :
      - `group_field` auto : allowed_values nommé statut/état/phase…
        sinon **attribut string nommé statut même sans
        allowed_values** (cas réel MadaFlow), surchargeable via
        param `group_field`
      - colonnes ordonnées par `allowed_values` du manifeste, sinon
        **heuristique workflow** (backlog→à faire→en cours→revue→
        terminé→annulé, accents normalisés)
      - titre : attribut `titre/title/sujet/nom…` sinon affichage de
        relation ; badges = allowed_values + priorités ; meta =
        number/date (story points, échéances)
      - payload : `columns`, `fields` (group/title/badges/meta),
        `column_order`, `records`, `query`
- [x] Enregistrement SaaS + legacy ; `render_view` param
      `group_field` ; guideline agent « kanban pour workflow/statuts »
- [x] Frontend `renderKanbanView` : colonnes scrollables, en-tête
      coloré + compteur, cartes (titre, badges colorés, meta,
      photo), **drag & drop** carte→colonne = PATCH du champ groupe
      (avec rollback visuel + alerte si erreur), clic carte →
      modale d'édition, « + Ajouter » global et **par colonne**
      (statut pré-rempli), colonnes reconstruites depuis
      `d.records` après CRUD, ordre workflow préservé côté client
- [x] Vérifié live : Ticket MadaFlow → colonnes À faire / En cours
      / Supprimé, titre=titre, badge priorite, meta story_points

**Limites / suite possible** :

- [ ] Sous-colonnes / swimlanes (par priorité, par assigné)
- [ ] WIP limits par colonne
- [ ] Filtre rapide par projet/assigné dans la vue
