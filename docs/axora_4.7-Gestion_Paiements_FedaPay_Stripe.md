# AX-12 P3 — Guide d'exploitation des paiements (FedaPay / Stripe)

**Statut** : implémenté et testé unitairement — **non activé** en attendant
les environnements UAT / PREPROD / PROD. Le module tourne en
`PAYMENT_PROVIDER=none` : la page `/account` affiche « recharges en ligne
bientôt disponibles » et les recharges manuelles admin restent le
fallback opérationnel.

## 1. Architecture (rappel)

```
/account (UI) → POST /account/checkout → PaymentService
                                          ├── payments table (control plane)
                                          └── PaymentProvider (port)
                                               ├── FedaPayProvider  ← Mobile Money MG
                                               └── StripeProvider   ← cartes (USD/EUR…)

PSP → POST /payments/webhook/{provider} → vérif signature →
      claim atomique pending→paid → credit_ledger(+crédits, reason=payment)
```

Règles d'or déjà en place :
- **Idempotence** : un webhook dupliqué ne crédite jamais deux fois
  (claim `pending → paid` atomique sur la table `payments`).
- **Signature obligatoire** : endpoint public, la confiance vient
  uniquement de la vérification HMAC — jamais de `account_id` dans l'URL.
- **Aucun secret côté client** : seules les clés *publiques* de checkout
  transitent par le navigateur (l'URL de paiement hébergée chez le PSP).

## 2. Variables d'environnement

| Variable | Rôle | Exemple |
|---|---|---|
| `PAYMENT_PROVIDER` | `none` / `fedapay` / `stripe` | `fedapay` |
| `PAYMENT_PUBLIC_URL` | Base publique de l'app (retours + webhooks) | `https://app.axora.mg` |
| `FEDAPAY_SECRET_KEY` | Clé API FedaPay | `sk_sandbox_...` / `sk_live_...` |
| `FEDAPAY_WEBHOOK_SECRET` | Secret de l'endpoint webhook | `wh_sandbox_...` / `wh_live_...` |
| `FEDAPAY_ENVIRONMENT` | `sandbox` ou `live` | `sandbox` |
| `STRIPE_SECRET_KEY` | Clé secrète Stripe | `sk_live_...` |
| `STRIPE_WEBHOOK_SECRET` | Secret webhook Stripe | `whsec_...` |
| `CREDIT_PACKS_JSON` | Packs personnalisés (optionnel) | voir §5 |

## 3. Activation FedaPay — par environnement

### UAT (sandbox FedaPay)

1. **Compte** : https://sandbox.fedapay.com → créer un compte → mode sandbox.
2. **Clé API** : Workbench → Settings → API Keys → copier `sk_sandbox_...`.
3. **URL publique** : l'environnement UAT doit être joignable depuis
   Internet (domaine ou tunnel `cloudflared tunnel --url http://<hôte>:<port>`).
   `PAYMENT_PUBLIC_URL=https://<url-uat>`.
4. **Webhook** : Workbench → Webhooks → Create :
   - URL : `https://<url-uat>/payments/webhook/fedapay`
   - Événements : `transaction.approved`, `transaction.declined`, `transaction.canceled`
   - Copier le **secret endpoint** → `FEDAPAY_WEBHOOK_SECRET`.
5. `.env` UAT :
   ```
   PAYMENT_PROVIDER=fedapay
   PAYMENT_PUBLIC_URL=https://<url-uat>
   FEDAPAY_SECRET_KEY=sk_sandbox_...
   FEDAPAY_WEBHOOK_SECRET=wh_sandbox_...
   FEDAPAY_ENVIRONMENT=sandbox
   ```
6. Redémarrer l'instance UAT.

### PREPROD / PROD (live FedaPay)

Identique mais : compte **live** (api.fedapay.com), clés `sk_live_...` /
`wh_live_...` (⚠️ le secret webhook diffère entre sandbox et live même pour
le même endpoint), `FEDAPAY_ENVIRONMENT=live`, `PAYMENT_PUBLIC_URL` = domaine
prod, et webhook recréé côté dashboard live.

**Checklist go-live** :
- [ ] Webhook prod déclaré + test « send test event » → 200 dans les logs
- [ ] Paiement test réel faible montant (ex. 100 Ar) → crédits visibles
      dans `/account` (ledger `reason=payment`)
- [ ] Double livraison webhook simulée → solde inchangé (idempotence)
- [ ] `PAYMENT_PUBLIC_URL` en HTTPS (FedaPay exige TLS ≥ 1.2)
- [ ] Secrets dans le gestionnaire de secrets de l'hébergeur, jamais en repo

## 4. Test de bout en bout (sandbox)

1. `/account` → section « Recharger mes crédits » → pack Starter.
2. Redirection vers `checkout.fedapay.com` → payer avec une méthode Mobile
   Money sandbox (numéro de test fourni par FedaPay) ou carte test.
3. Retour auto sur `/account?payment=success&ref=...` → polling statut.
4. Webhook `transaction.approved` → `payments.status=paid` →
   `credit_ledger(+1000, reason=payment)` → solde mis à jour.
5. Vérifier : `GET /payments/{ref}` → `status: paid` ; `/account` ledger
   montre la ligne `payment`.

## 5. Packs de crédits

Défauts (MGA) : Starter 1 000 cr / 5 000 Ar · Pro 6 000 cr / 25 000 Ar ·
Business 15 000 cr / 50 000 Ar. Surcharge possible sans déploiement :

```bash
CREDIT_PACKS_JSON='[{"id":"eco","label":"Éco","credits":500,"amount":2000,"currency":"MGA"}]'
```

Pour Stripe : la devise doit être supportée par le compte marchand
(MGA non supporté → packer en USD avec `"currency":"USD"` et ajuster
`amount` en cents gérés automatiquement par le provider).

## 6. Exploitation

- **Réconciliation** : table `payments` (control plane) = source de vérité ;
  `credit_ledger.ref_id = payments.id` permet de tracer chaque crédit.
- **Webhook en échec** : FedaPay retente 9× (backoff ≤ 2 min) puis désactive
  l'endpoint après 10 échecs — surveiller les logs `axora.payments`.
- **Paiement `pending` bloqué** : si le client abandonne, la ligne reste
  `pending` (pas de débit). Un job d'expiration pourra passer les
  `pending` > 24 h en `expired` (amélioration future).
- **Support** : l'utilisateur cite sa `reference` (visible dans l'URL de
  retour et `GET /payments/{ref}`) → lookup direct en base control plane.
