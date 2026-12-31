# AX-16 — Facturation à l'itération LLM

**Statut** : implémenté, testé (310 tests verts) et **activé**
(`CREDITS_PER_ITERATION=1` dans `.env`). Commit `88af00b`.

## 1. Problème résolu

Avant ce chantier, la facturation était **flat** : `CREDITS_PER_MESSAGE = 1`
crédit débité une fois par message utilisateur, *après* coup, quelle que
soit la consommation LLM réelle.

Or la boucle agent (`run_agent_loop`) effectue **jusqu'à
`MAX_AGENT_ITERATIONS = 8` appels LLM par message**. Un message complexe
(plusieurs outils, plan, clarifications) coûtait donc jusqu'à 8× le coût
d'un message simple pour le même prix — sous-facturation sur les power
users et exposition au coût provider non bornée.

## 2. Solution : débit par itération, prépayé

Chaque appel LLM de la boucle agent est désormais **prépayé** via un
`credit_gate` : le débit a lieu *avant* le `decide()`, pas après la
réponse.

```
message utilisateur
  └─► boucle agent, itération N :
        credit_gate() → billing_service.debit(CREDITS_PER_ITERATION)
          ├─ solde suffisant → itération tourne, compteur++
          └─ solde insuffisant → arrêt propre :
             "Crédits épuisés : il reste X crédit(s) et cette étape
              en coûte Y. Rechargez vos crédits pour poursuivre."
  └─► record_usage(iterations=N réel, credits_charged=N × coût)
```

### Sémantique

| Aspect | Comportement |
|---|---|
| Moment du débit | **Avant** chaque appel LLM (prépayé — impossible de consommer sans payer) |
| Arrêt sur solde insuffisant | Message clair retourné comme réponse normale, boucle terminée proprement, événement `completed` émis (compatible SSE) |
| `usage_events` | `iterations` = nombre réel d'appels LLM, `credits_charged` = `iterations × CREDITS_PER_ITERATION` |
| `credit_ledger` | une ligne `usage` par itération (traçabilité fine) |
| Solde minimum upfront | `max(CREDITS_PER_ITERATION, CREDITS_PER_MESSAGE)` selon le mode actif — HTTP 402 / événement SSE `INSUFFICIENT_CREDITS` |

## 3. Configuration

```bash
# .env
CREDITS_PER_ITERATION=1   # coût en crédits par appel LLM
                          # 0 (défaut) = facturation flat par message
```

- **`0`** → comportement legacy inchangé : 1 crédit/message débité
  post-hoc, `iterations=None` dans `usage_events`.
- **`> 0`** → facturation à l'itération. Actif à `1` en ce moment.

Le coût par itération est **par appel LLM**, pas par itération de boucle
au sens strict : le gate est appelé en tête de chaque itération *avant*
le `decide()`, donc `iterations_billed` = nombre d'appels LLM tentés.

## 4. Implémentation

| Fichier | Rôle |
|---|---|
| `src/axora/config.py` | `CREDITS_PER_ITERATION: int = 0` |
| `src/axora/agent/loop.py` | param `credit_gate: Callable[[], Awaitable[str \| None]]` — appelé en tête de chaque itération ; retourne un message d'arrêt ou `None` |
| `src/axora/agent/runtime.py` | pass-through `credit_gate` → `run_agent_loop` |
| `src/axora/api/routes.py` | `_process_chat_message` : construit le gate (`billing_service.debit`, compte les itérations, retourne le message d'arrêt sur `InsufficientCredits`) ; sauter le débit flat quand le mode itération est actif ; `record_usage` avec valeurs réelles ; contrôles de solde upfront sur `/chat` et `/chat/stream` |
| `tests/test_agent_loop.py` | 3 tests : gate appelé 1×/itération, arrêt propre sur solde insuffisant (1 seul appel LLM réel), `None` = comportement legacy |

Le gate est une **closure** par requête : elle capture `owner_id`,
`meta.id` (conversation) et le compteur `iterations_billed`, le tout en
`nonlocal`. Aucune donnée de facturation ne transite par `AgentContext`
ou le LLM.

### Compatibilité

- **Mode legacy / pas de compte** (`owner_id=None`) : `credit_gate=None`,
  aucun débit — identique à avant.
- **Streaming** (`/chat/stream`) : même `_process_chat_message`, le même
  gate s'applique ; l'arrêt pour crédits apparaît comme un événement
  `completed` avec le message d'arrêt.
- **Autres canaux** (CLI, Telegram…) : ils passent par
  `process_intent*` sans `credit_gate` → non facturés à l'itération
  (à brancher si ces canaux deviennent facturables).

## 5. Impact économique

Hypothèses : `gemini-3.5-flash-lite` ~$0,0006/appel LLM (mesuré :
11,1M tokens entrée / 383k sortie sur 1 994 requêtes ≈ $1,26/28j).

| Message | Itérations | Coût LLM | Crédits débités | Avant |
|---|---|---|---|---|
| Simple (« liste les congés ») | 1–2 | ~$0,001 | 1–2 | 1 |
| Complexe (multi-outils) | 4–6 | ~$0,003 | 4–6 | 1 |
| Maximum (`MAX_AGENT_ITERATIONS`) | 8 | ~$0,005 | 8 | 1 |

→ Le revenu suit désormais le coût réel. Un power user à 8 itérations
consomme 8× plus de crédits qu'un utilisateur simple — la marge par
crédit reste >80 % sur modèle économique.

## 6. Limites connues

- **Compaction non facturée** : `schedule_compaction` appelle le LLM
  hors boucle agent (résumé d'historique) sans passer par le gate.
  Coût marginal (appels occasionnels sur modèle cheap) ; à brancher
  via le même mécanisme si nécessaire.
- **Débit même si l'appel échoue** : le gate est prépayé — si `decide()`
  lève ensuite une erreur, l'itération est tout de même comptée. Cohérent
  avec le modèle flat historique (usage tracé même en cas d'échec).
- **Pas de plafond de coût par message** au-delà de `MAX_AGENT_ITERATIONS`
  — déjà borné à 8.

## 7. Exploitation / monitoring

```sql
-- Consommation réelle par compte (control plane)
SELECT account_id, COUNT(*) AS iterations, SUM(credits_charged) AS credits
FROM usage_events
WHERE created_at >= :since
GROUP BY account_id ORDER BY credits DESC;

-- Détail par conversation
SELECT conversation_id, iterations, credits_charged, model, created_at
FROM usage_events ORDER BY created_at DESC LIMIT 50;
```

Le backoffice (`admin_stats`, `admin_accounts`) et le ledger
`credit_ledger` (raison `usage`) permettent de suivre la consommation ;
le passage à `iterations` non-null dans `usage_events` est le signal que
le mode itération est actif pour un compte.

## 8. Évolutions possibles

- **Coût différencié par tâche** : `chat` vs `compaction` à des tarifs
  différents (aujourd'hui la compaction n'est pas facturée).
- **Itération gratuite pour les messages triviaux** : ne débiter qu'à
  partir de la 2e itération (1 appel = réponse directe).
- **Plafond de crédits par message** : `min(itérations, plafond)` pour
  lisser les pics.
- **Reporting coût réel** : croiser `iterations` avec les tokens
  remontés par les providers (API `usage`) pour un coût USD exact par
  tenant — prépare LiteLLM Proxy / budgets par tenant.
