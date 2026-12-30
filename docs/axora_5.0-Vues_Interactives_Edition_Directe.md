# AX-16 — Vues interactives (édition directe dans les vues générées)

> Le chat accélère, mais pour les actions répétitives un clic reste plus
> rapide qu'une phrase. Les vues générées par Axora (tableaux, grilles)
> deviennent **vivantes** : cliquer une ligne → modifier/supprimer un
> enregistrement, ajouter une ligne — sans quitter la conversation.

## 1. État des lieux

- Les vues `table`/`grid` affichent des `rows` qui **contiennent déjà
  l'ID** d'enregistrement (le builder exclut `id` des colonnes, pas des
  données) — la base est là.
- `MutationEngine` sait `create_record`/`update_record` (validation des
  règles métier incluse) — **pas de delete**.
- Aucun endpoint REST de mutation n'existe : tout passe par les outils
  agent.
- Rôles AX-14 : `viewer` = runtime sans outils d'écriture → l'UI doit
  refléter ça (pas de boutons d'édition pour un viewer).

## 2. Design

### Backend — endpoints records (par projet, via `_resolve_runtime`)

```
GET    /records/schema?entity=X     → attributs (label, type, required, allowed_values)
GET    /records/{entity}/{id}       → fiche complète
POST   /records                     → {entity, data} créer
PATCH  /records/{entity}/{id}       → {data} modifier (règles métier validées)
DELETE /records/{entity}/{id}       → supprimer
```

- Mutations via `MutationEngine` (mêmes validations que les outils agent)
- **Guard rôle** : `project_role == 'viewer'` → 403 sur POST/PATCH/DELETE
- Entité résolue par nom canonique ou synonyme (`get_entity_details`)
- `delete_record` ajouté au `MutationEngine` (soft delete ? → non, hard
  delete V1, cohérent avec le chat ; l'historique conversation garde la trace)

### Frontend — vues vivantes

- **Tableau** : clic ligne → tiroir/modal d'édition ; icône poubelle par
  ligne (confirm) ; bouton « + Ajouter » dans l'en-tête → formulaire de
  création ; sauvegarde → PATCH → mise à jour de la ligne en place
- **Grille** : clic carte → même modal
- **Formulaire dynamique** : champs générés depuis `/records/schema`
  (label métier, type date/number/select via `allowed_values`)
- **Permissions UI** : `role` du projet exposé au front → viewer voit la
  vue mais aucun bouton d'action
- Après mutation : mise à jour locale de la ligne (pas de re-requête) ;
  toast de confirmation ; l'historique chat n'est pas pollué

### Cohérence avec la philosophie Axora

L'édition manuelle et le chat écrivent **au même endroit** (même moteur,
mêmes règles) — pas de divergence. Les deux restent complémentaires :
le chat pour les intents complexes, le clic pour le répétitif.

## 3. Phasage

- **V1** — endpoints records + `delete_record` + modal édition/suppression
  + ajout sur vues table/grid + guard viewer
- **V2** — édition inline (cellule cliquable), tri/clic en-tête,
  pagination serveur des grosses listes
- **V3** — drag & drop (réordonner des enregistrements si attribut
  `position` existe), pièces jointes liées aux enregistrements

## 4. Sécurité

- Toute mutation repasse par le moteur → règles métier + types respectés
- Isolation projet par `_resolve_runtime` (un membre d'un espace ne peut
  pas éditer un autre)
- Viewer structurellement bloqué (403 + UI sans actions)
