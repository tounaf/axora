# Axora 4.4 — Plateforme SaaS : identité, billing et présentation

**Statut** : proposition validée (2026-12-29)
**Décisions actées** : SaaS hébergé · paiement manuel en V1 (crédits offerts + recharge admin) · tout dans le repo `axora/` · modularité extractible en services indépendants.

## 1. Vision

Trois surfaces sur une seule application FastAPI :

| Surface | Route | Rôle |
|---|---|---|
| Site vitrine | `/` (`landing.html`) | Marketing : features, tarifs, CTA inscription |
| Espace client | `/ui` (existant) + `/account` | Chat Axora + suivi crédits/usage |
| Back-office | `/admin` | Recharges manuelles, gestion comptes |

## 2. Deux niveaux de données

```
control_plane.db          tenants/<account_id>/  (ou DB dédiée)
├── accounts               ├── manifest.yaml (sémantique métier)
├── subscriptions          └── base métier (tables métier)
├── credit_ledger               ex-ventes, ex-scolarite_live
└── usage_events
```

- **Control plane** : unique, partagé — comptes, plans, crédits, usage.
- **Tenant** : une base PostgreSQL + un manifeste par client — isolation totale,
  réutilise la machinerie `install-postgres`/`install_domain` existante.

## 3. Modularité extractible (contrainte de design)

Chaque domaine est un **module auto-contenu** : ses propres modèles, router,
service — et ne communique avec l'extérieur que via des **interfaces
(ports)** stables. Aujourd'hui l'implémentation est in-process ; demain le
module peut être extrait en service HTTP sans toucher le reste.

```
src/axora/
├── auth/          # port : IdentityProvider (authenticate, current_account)
├── billing/       # port : CreditGate (balance, debit, topup)
├── tenants/       # port : TenantResolver (account_id → session_factory)
├── api/           # routers minces : HTTP → services, rien d'autre
└── core/          # moteur métier existant (semantic, query, tools, views)
```

Règles :

1. **Pas d'import croisé d'internes** — `billing` n'importe jamais
   `tenants.models`, etc. Communication par interfaces Python (Protocols).
2. **Routers minces** — la logique métier vit dans les services, pas dans
   les endpoints (facilite le remplacement par des appels HTTP plus tard).
3. **Dépendances injectées** — `CreditGate` est injecté dans le runtime
   agent ; aujourd'hui = implémentation locale, demain = client HTTP.
4. **Événements métier** — `usage_events` écrits via un `UsageSink` ;
   implémentation locale = insert SQL, version distribuée = outbox/queue.
5. **Contrats documentés** — chaque port a sa signature figée dans ce doc ;
   toute évolution = nouvelle version de l'interface, pas de breaking change.

## 4. Module `auth`

- `Account` : `id, email (unique), password_hash (bcrypt), display_name,
  role (client|admin), created_at, disabled_at`.
- Signup/login → session **JWT** (cookie httpOnly ou Bearer).
- `TenantResolver` : JWT → `account_id` → `session_factory` du tenant
  (cache d'engines par compte).
- Middleware : toutes les routes `/chat`, `/account`, `/admin/*` exigent
  un compte ; `/` (vitrine) et `/health` restent publics.

## 5. Module `billing`

### Plans (V1)

| Plan | Prix indicatif | Crédits | Modèle LLM |
|---|---|---|---|
| `trial` | 0 | 500 crédits offerts | flash-lite |
| `standard` | à définir | recharges | flash-lite |
| `pro` | à définir | recharges | flash (3.5) |

### Ledger append-only

`credit_ledger(id, account_id, delta, reason [trial|topup|usage|refund|expiry],
ref_id, balance_after, created_at)` — le solde = somme des deltas ;
chaque écriture fige `balance_after` pour l'audit.

### Usage events

`usage_events(id, account_id, conversation_id, model, tokens_in, tokens_out,
credits_charged, created_at)` — **obligatoire de stocker le vrai modèle**
utilisé (flash vs flash diffèrent en coût).

### Flux débit

1. `metering.py` encapsule l'appel LLM dans la boucle agent.
2. Après chaque réponse : tokens → `credits_charged` (barème par modèle) →
   `usage_events` + `credit_ledger(delta négatif)`.
3. Solde insuffisant → `CreditGate.debit` refuse **avant** l'appel LLM →
   réponse propre "crédits épuisés" + lien `/account`.
4. **Check optimiste** : solde > 0 requis pour engager une conversation ;
   débit par appel (pas de réservation).

### Recharge manuelle V1

`POST /admin/accounts/{id}/credits` (role=admin) → `credit_ledger(+N,
reason=topup)`. Pas d'intégration PSP en V1.

### Phase P3 — paiements automatiques

Port `PaymentProvider` (`create_checkout`, `handle_webhook`,
`verify_payment`) — implémentations : FedaPay (Mobile Money MG), Stripe.
Le module billing ne connaît que l'interface.

## 6. Endpoints

```
Publics    GET  /                      landing.html
           POST /auth/signup|login|logout
           GET  /health
Client     GET  /account               page solde/usage/historique
           GET  /account/usage         usage_events paginé
           POST /chat, /chat/stream    (existant, + tenant + metering)
Admin      GET  /admin/accounts        liste comptes + soldes
           POST /admin/accounts/{id}/credits
           POST /admin/accounts/{id}/plan
```

## 7. Phasage

| Phase | Contenu | Critère de sortie |
|---|---|---|
| **P0 Identité** | auth, control_plane.db, TenantResolver, provisionnement DB/tenant | 2 comptes isolés, JWT requis |
| **P1 Billing V1** | plans, ledger, metering LLM, `/account`, admin recharge | essai 500 crédits → épuisement → recharge admin |
| **P2 Vitrine** | `landing.html`, page compte complète | site présentable + tunnel inscription→chat |
| **P3 Paiements** | PaymentProvider + FedaPay/Stripe | recharge en self-service |

## 8. Migration du code existant

- `config.DATABASE_URL` global → **conservé pour le control plane** ;
  le tenant DB vient du `TenantResolver` (fini la lecture directe dans
  `session_factory` global — injection par requête).
- `routes.py` : chaque handler résout `account = Depends(current_account)`
  puis `session_factory = await tenants.resolve(account.id)`.
- Instance de dev actuelle (`ventes`) → compte admin + tenant de test,
  pour ne rien perdre.
- `SemanticModelService`/`QueryEngine` : **inchangés** — ils reçoivent
  déjà la session en paramètre, le multi-tenant est transparent pour eux.

## 9. Risques

- **Refactor session globale** : le point le plus délicat de P0 — les
  tools (`query_data`, `create_record`…) reçoivent `session_factory`
  aujourd'hui ; il faudra la variante par-tenant (wrapper lazy).
- **Coût LLM réel** : `usage_events` doit logger tokens exacts du
  provider (Gemini retourne `usage_metadata`) — sinon facturation fausse.
- **Isolation fuites** : `observation_store` et conversations sont
  en mémoire globales → **devront être cloisonnées par account_id** en P0.
- **RGPD** : suppression compte = drop DB tenant + purge control_plane.
