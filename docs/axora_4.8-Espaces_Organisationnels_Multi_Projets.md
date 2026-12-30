# AX-14 — Espaces organisationnels : multi-utilisateurs, multi-projets, via le chat

**Statut** : proposition — en attente de validation avant implémentation.

## 1. Vision (rappel utilisateur)

> Axora reste un chat. Le client dit *« crée un espace CRM »*, *« invite
> Marie comme lectrice du projet ERP »* — l'agent fait le reste. Pas de
> menus, pas de consoles d'admin : **l'organisation est un objet métier
> géré conversationnellement**, comme les données.

Cas d'usage : une entreprise utilise Axora pour son **CRM**, un autre
**ERP**, un cabinet pour plusieurs clients — chaque projet = un espace
isolé, chaque collaborateur = un accès assigné par espace.

## 2. État actuel (ce qui existe déjà)

| Brique | Aujourd'hui |
|---|---|
| Identité | `accounts` (control plane), JWT, rôles `client`/`admin` |
| Espace de données | **1 compte = 1 base dédiée** (SQLite fichier ou PG) + `manifest.yaml` propre |
| Isolation | Par construction : engine/session/schema/manifest **par compte** |
| Conversations | Tables `axora_*` **dans la base du tenant** → historique déjà scopé par espace |
| Outils agent | Tous bound à UN runtime tenant |
| Billing | Crédits par `account_id` (ledger control plane) |

**Le point clé** : l'isolation par base est déjà exactement ce qu'il faut
pour les projets. Un « projet » organisationnel = une base de plus,
exactement comme un tenant aujourd'hui.

## 3. Modèle de données (control plane)

Nouvelles tables — l'`account` reste l'identité de connexion :

```sql
organizations
  id, name, owner_account_id, plan, created_at

organization_members          -- qui appartient à l'org
  org_id, account_id, org_role (owner|admin|member), status, joined_at

projects                       -- un espace de données = une base
  id, org_id, name, slug, db_url, manifest_path,
  created_by, created_at

project_members                -- qui accède à quel projet, avec quel rôle
  project_id, account_id, role (viewer|editor|admin), invited_by, status
```

### Migration douce (zéro rupture)

Chaque compte existant → **org personnelle implicite** :
`organizations` (1 membre owner) + `projects` (1 projet « Espace
principal » reprenant `account.tenant_db_url`/`manifest_path`).
Un compte solo se comporte **exactement** comme aujourd'hui — la couche
org est invisible tant qu'il n'y a qu'un projet.

## 4. Résolution runtime — le cœur du chantier

Aujourd'hui : `account → TenantRuntime` (1 base).
Demain : `account + project_id → TenantRuntime`.

```
POST /chat {message, project_id?}
  → auth (qui es-tu)
  → membership check (project_members / org_role)
  → tenant_manager.resolve(project)   # engine + manifest DE CE PROJET
  → billing débité sur… (voir §7)
```

- `TenantManager.resolve` est **généralisé** : il prend un `Project`
  (db_url + manifest_path) au lieu d'un `Account`. La mécanique interne
  (engine, schema, tools, store) est **inchangée** — c'est du pur
  refactor de la clé de cache (`account.id` → `project.id`).
- **Multi-espaces simultanés** : un utilisateur peut avoir plusieurs
  runtimes chauds (un par projet utilisé) — le cache existant scale
  déjà (`dict[project_id → TenantRuntime]`).
- **Historique** : les conversations vivent dans la base du projet →
  `GET /conversations` liste automatiquement les discussions **de
  l'espace actif**. Changer d'espace = changer d'historique, gratuit.

## 5. Rôles et permissions

Trois niveaux, enforceés **avant** la résolution runtime :

| Rôle | Portée | Effet concret |
|---|---|---|
| `org owner` | toute l'org | tout faire, gérer org + tous projets, facturation |
| `org admin` | toute l'org | idem sauf suppression org / transfert ownership |
| `org member` | ses projets assignés | accès uniquement aux projets où il est `project_member` |
| `project viewer` | 1 projet | **runtime sans outils d'écriture** : pas de `create_record`, `update_record`, `install_domain`, `evolve_schema`, `design_model` — lecture + questions + vues seulement |
| `project editor` | 1 projet | runtime complet (défaut) |
| `project admin` | 1 projet | editor + inviter/retirer des membres de CE projet |

**Le `viewer` est élégant** : au lieu de filtrer les tools à l'exécution,
on **n'enregistre tout simplement pas** les outils d'écriture dans son
ToolRegistry — impossible structurellement d'écrire, zéro risque de
contournement.

V1 = isolation **par projet** (on voit ou pas l'espace). Granularité
fine (par entité/attribut) = phase ultérieure si besoin.

## 6. L'agent org — les nouveaux outils (via le chat)

Outils **control-plane** (pas tenant), enregistrés dans un registry à
côté des outils métier :

| Outil | Usage | Exemple utilisateur |
|---|---|---|
| `org_overview` | liste orgs, projets, membres, rôles | *« montre mes espaces et qui y a accès »* |
| `project_manage` | create / rename / (archive) projet → **provisionne la base + manifest** | *« crée un espace CRM »* |
| `member_manage` | inviter par email, assigner rôle projet, retirer, lister | *« ajoute Marie en lectrice sur le projet ERP »* |

Flux type :

```
User : « crée un espace CRM pour mon équipe »
Agent : project_manage(create, "CRM") → base provisionnée + manifest bootstrap
       → « Espace CRM créé. Voulez-vous que je configure le modèle CRM ? »
User : « oui, et invite paul@x.com comme éditeur »
Agent : member_manage(invite paul@x.com → role editor sur CRM)
       → « Invitation envoyée — Paul la verra à sa prochaine connexion »
```

**Onboarding d'un invité** : `member_manage` accepte un email existant
ou crée une **invitation en attente** — à sa première connexion/signup
avec cet email, il rejoint l'org automatiquement (compte déjà existant
→ rattachement direct).

Le contexte « espace actif » de la conversation permet des phrases
naturelles : *« dans le projet CRM, ajoute ce client… »* → l'agent
résout le projet par nom avant d'appeler les outils métier.

## 7. Billing en organisation

Proposition : **le crédit appartient à l'organisation**, pas à
l'utilisateur — une équipe partage un pool, l'owner recharge.

- `billing_service` est déjà clé par string → on passe `org_id` comme
  `account_id` pour les débits en contexte projet.
- Solde/usage visibles par owner/admin (`/account` affiche l'org).
- Les comptes solo = org implicite d'1 membre → **rien ne change**.
- Alternative si tu préfères : crédits par utilisateur + quota org —
  plus complexe, à discuter.

## 8. Frontend

- **Sidebar** : section « Espaces » au-dessus de « Discussions » —
  liste des projets de l'org, clic = espace actif (envoie
  `project_id` avec chaque message).
- **Pastille membre** dans la topbar : nombre de projets / rôle.
- Page `/account` : onglet Organisation (membres, invitations, projets).
- Toujours zéro menu profond : l'espace se change en **1 clic**, tout
  le reste reste conversationnel.

## 9. Scale (exigence millions d'utilisateurs)

- Control plane : `organizations`/`projects`/`members` = tables
  indexées, volumétrie faible (≈ nb orgs × quelques lignes).
- Données métier : **inchangées** — 1 base par projet, charge
  répartie, isolation par construction, RGPD = drop DB projet.
- Runtime : cache par `project_id` — un serveur chaud par projet
  actif, éviction LRU à ajouter si mémoire devient un sujet
  (aujourd'hui : pas de limite, à surveiller à l'usage).
- Invitations : table `org_invites` (email, org, rôle, token, expiry)
  — pas de service email externe en V1 (lien d'invitation affiché à
  l'admin + rattachement auto à la prochaine connexion du bon email).

## 10. Phasage proposé

| Phase | Contenu | Critère de sortie |
|---|---|---|
| **O0 — Modèle** | tables org/projects/members + migration comptes existants + `TenantManager.resolve(project)` | 2 comptes dans 1 org, chacun ne voit que ses projets |
| **O1 — Rôles** | `project_members` + viewer-sans-outils-écriture + guard 403 | un viewer ne peut pas écrire, même en forgeant la requête |
| **O2 — Outils chat** | `org_overview`, `project_manage`, `member_manage` + invitations | *« crée un espace CRM »* fonctionne de bout en bout en chat |
| **O3 — Front** | sélecteur d'espaces sidebar + page org compte | switcher d'espace sans quitter le chat |
| **O4 — Billing org** | crédits pool org + `/account` org | owner recharge → toute l'équipe consomme |

## 11. Questions ouvertes (à trancher)

1. **Multi-org** : un utilisateur peut appartenir à plusieurs
   organisations ? *(proposition : oui — un consultant/ cabinet en a
   plusieurs)*
2. **Crédits** : pool unique par org (proposition) ou par utilisateur ?
3. **Rôles** : viewer/editor/admin d'espace suffisent en V1, ou besoin
   d'un rôle « comptable » (lecture financière seule) ?
4. **Projets solo** : un compte personnel garde son espace unique
   (proposition) ou peut aussi créer des projets personnels ?
5. **Suppression projet** : soft-delete (archive) ou drop DB immédiat ?
   *(proposition : archive + drop différé, RGPD-friendly)*
