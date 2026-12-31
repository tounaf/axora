# AX-19 — Quotas par plan : espaces/projets (backoffice)

**Statut** : implémenté — `max_projects` actif, modifiable à chaud via
backoffice API + outil chat, `PLAN_LIMITS_JSON` en fallback.

## 1. Objectif

Avant ce chantier, un compte Axora pouvait créer un nombre **illimité
d'espaces** (projets) — chaque espace = une base SQLite + un manifest + un
runtime agent en mémoire. Coût fixe non maîtrisé, et aucun levier de
monétisation sur la dimension « nombre de projets ».

Objectif : **limiter le nombre d'espaces actifs par plan**, avec des
valeurs **pilotables depuis le backoffice sans redeploy**.

## 2. Mécanique

```
create_project(account_id, name)          ← SEUL point d'entrée
  ├─ rôle owner/admin vérifié (existant)
  ├─ _check_project_quota(session, org_id)
  │    ├─ owner_id = organizations.owner_account_id   ← le payeur = owner de l'org
  │    ├─ plan    = subscription(owner_id).plan        ← trial|standard|pro|None
  │    ├─ limit   = plan_limit(plan, "max_projects")   ← chaîne de fallback §3
  │    ├─ count   = COUNT(projects WHERE org_id=? AND status='active')
  │    └─ count >= limit → OrgError « Quota d'espaces atteint (N max
  │         pour le plan X). Archivez un espace ou passez à un plan supérieur. »
  └─ _create_project_row(...)
```

Règles :

- **Par org, pas par compte** : les membres partagent les espaces ;
  c'est l'organisation (via son owner) qui paie.
- **Uniquement à la création** : les orgs déjà au-dessus du quota ne sont
  pas pénalisées — elles ne peuvent juste plus créer (grandfathering).
- **`status='active'` uniquement** : archiver un espace libère une place
  (sous réserve de ne pas être le dernier espace actif — règle existante).
- **`ensure_personal_org` non compté deux fois** : « Espace principal »
  est un projet actif normal → il **consomme une place** du quota.
  Avec `max_projects=1` (trial), l'utilisateur n'a que son espace perso.
- **Fail-open** : toute erreur de lecture (DB billing down…) → log
  warning + création autorisée. Un quota ne doit jamais casser le
  produit.
- **`-1` = illimité** (override backoffice).

## 3. Chaîne de résolution d'une limite

```
plan_limit(plan, metric)
  1. table plan_limits (control DB) : (plan, metric) puis ("default", metric)
  2. PLAN_LIMITS_JSON               : [plan] puis ["default"]
  3. None → pas de limite
```

`PLAN_LIMITS_JSON` par défaut
(`src/axora/config.py:105`) :

```json
{"default":{"max_projects":1},
 "trial":{"max_projects":1},
 "standard":{"max_projects":3},
 "pro":{"max_projects":10}}
```

Le plan `"default"` s'applique aux comptes **sans subscription** et sert
de filet pour tout plan non explicitement configuré.

## 4. Backoffice — pilotage à chaud

| Endpoint | Rôle |
|---|---|
| `GET /admin/plan-limits` | overrides DB + limites effectives |
| `PUT /admin/plan-limits` | `{plan, metric, value}` — upsert, `value ≥ -1` |
| `DELETE /admin/plan-limits/{plan}/{metric}` | retire l'override → retour JSON |

Outil chat `admin_plan_limits` (actions `list`/`set`/`delete`, réservé
admin, audité `plan_limit.set` / `plan_limit.delete` dans
`admin_audit_log`).

Exemples :

```bash
# Passer le plan pro à 25 espaces
curl -X PUT -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"plan":"pro","metric":"max_projects","value":25}' \
  http://localhost:8018/admin/plan-limits

# Pro illimité
curl -X PUT ... -d '{"plan":"pro","metric":"max_projects","value":-1}' ...

# Revenir au défaut JSON
curl -X DELETE ... /admin/plan-limits/pro/max_projects
```

Ou en chat admin : « passe le quota d'espaces du plan pro à 25 ».

## 5. Implémentation

| Fichier | Rôle |
|---|---|
| `src/axora/billing/models.py` | table `plan_limits` (PK plan+metric, `updated_by`, `updated_at`) dans `ensure_billing_schema` |
| `src/axora/config.py` | `PLAN_LIMITS_JSON` (défauts + doc) |
| `src/axora/billing/service.py` | `plan_limit()` (fallback DB→JSON), `list/set/delete_plan_limit()` |
| `src/axora/orgs/service.py` | `OrgService(billing=…)` injectable ; `_check_project_quota` dans `create_project` |
| `src/axora/admin/service.py` | `plan_limits_effective`, `plan_limit_set/delete` + audit |
| `src/axora/billing/routes.py` | 3 endpoints `/admin/plan-limits*` + `PlanLimitRequest` |
| `src/axora/admin/tools.py` | outil chat `AdminPlanLimitsTool` |
| `tests/test_orgs.py` | 3 tests : quota par plan + archive, illimité/fallback, CRUD limites |
| `.env.example` | documentation `PLAN_LIMITS_JSON` |

## 6. Choix de quotas initiaux

| Plan | `max_projects` | Logique |
|---|---|---|
| trial | 1 | découverte — juste l'espace perso |
| standard | 3 | solo/PM — quelques projets clients |
| pro | 10 | agences/équipes — portefeuille de projets |
| default | 1 | filet pour comptes sans subscription |

Pro=10 plutôt qu'illimité : chaque espace = SQLite + manifest + runtime
agent → coût mémoire/stockage réel par espace.

## 7. Limites / évolutions

- **Une seule métrique câblée** (`max_projects`) — le mécanisme
  `plan_limit(plan, metric)` est générique : `max_members`,
  `max_file_bytes`… suffisent à brancher d'autres compteurs sans nouveau
  code de pilotage.
- **Pas de warning préventif** : le blocage arrive à la création ;
  afficher « 2/3 espaces » dans l'UI `/account` ou `/org` reste à faire
  (endpoint de lecture déjà disponible via `plan_limits_effective`).
- **Pas de quota par membre** ni de distinction owner/member — le quota
  est au niveau org.
- **Course possible** : deux créations simultanées peuvent passer le
  check (count=limit-1 pour les deux). Impact faible (dépassement de 1) ;
  un verrou par org serait le durcissement si nécessaire.
