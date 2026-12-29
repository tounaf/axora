# Axora 4.3 — Vues enrichies : statistiques et diagrammes

> Statut : **spécification** (rédigée le 2026-12-29, à implémenter)
> Chantier backlog : à créer (AX-11 proposé)

## 1. Contexte et constat

Le contrat de vues (`ViewPayload` dans `src/axora/views/interface.py`)
est déjà extensible : `view_type` + `title` + `description` + `data`.
Trois builders sont enregistrés (`views/builders.py`) :

| view_type | État backend | État frontend (`web/index.html`) |
|---|---|---|
| `table` | ✅ complet (colonnes typées, tri) | ✅ rendu correct |
| `chart` (bar) | ✅ série label/value/couleur | ⚠️ rendu = barres CSS artisanales (pas un vrai graphique) |
| `chart` (pie/donut) | ✅ | ⚠️ **légende seule — aucun camembert dessiné** |
| `chart` (line) | ✅ déclaré | ❌ non géré côté front |
| `metric_cards` | ✅ | ✅ correct |

L'agent choisit la vue via l'outil `render_view`. Aujourd'hui il ne
peut produire que des tableaux, des pseudo-graphiques et des KPI —
l'utilisateur final n'a pas de vraies visualisations statistiques ni
de diagrammes métier.

## 2. Objectif

Enrichir le catalogue de vues pour couvrir les besoins d'analyse
métier les plus courants :

1. **Graphiques statistiques réels** — camembert, histogramme,
   courbe temporelle, aires, barres empilées, heatmap.
2. **Diagrammes métier** — organigramme, flux de processus, modèle
   relationnel simplifié (type Mermaid / GoJS).
3. **Guidance agent** — le LLM doit savoir *quand* choisir chaque
   type de vue et *quel format de données* fournir.

## 3. Catalogue cible des vues

### 3.1 Graphiques statistiques (`view_type: "chart"` étendu)

Le `chart_type` existant est conservé et étendu :

| chart_type | Usage métier | Exemple Axora |
|---|---|---|
| `bar` | Comparaison de catégories | CA par canal de vente |
| `line` | Série temporelle | CA par mois, paiements par semaine |
| `area` | Volume cumulé / tendance | Évolution des inscrits |
| `pie` / `donut` | Parts d'un tout (≤ 6 segments idéal) | Répartition paiements par mode |
| `stacked_bar` | Deux dimensions catégorielles | CA par canal **et** par trimestre |
| `scatter` | Corrélation deux variables | Budget vs dépenses par projet |
| `heatmap` | Matrice densité | Activité par jour × heure, notes par matière |

Format `data` (contrat inchangé, étendu) :

```json
{
  "chart_type": "line",
  "title": "Chiffre d'affaires mensuel",
  "x_label": "Mois",
  "y_label": "Montant (Ar)",
  "series": [
    {"label": "2026-01", "value": 1234567},
    {"label": "2026-02", "value": 2345678}
  ],
  "series_groups": [   // pour stacked/scatter : plusieurs séries
    {"name": "Canal A", "points": [{"x": "T1", "y": 10}, ...]}
  ]
}
```

Règles de choix (à intégrer à la guideline agent) :
- `pie/donut` : parts d'un tout, **max ~6 catégories** (sinon `bar`)
- `line/area` : axe temporel obligatoire (dates, mois, trimestres)
- `bar` : comparaison de catégories, tri décroissant si top-N
- `stacked_bar` : 2 dimensions catégorielles seulement
- `heatmap` : 2 dimensions continues/catégorielles denses
- `scatter` : deux mesures numériques corrélées

### 3.2 Diagrammes (`view_type: "diagram"` — nouveau)

Deux sous-types, un seul `view_type` pour simplifier le contrat :

| diagram_type | Rendu | Cas d'usage Axora |
|---|---|---|
| `flowchart` | Mermaid `flowchart` | Parcours métier : inscription → paiement → reçu |
| `er` | Mermaid `erDiagram` ou graphe custom | Schéma du modèle sémantique (entités + relations) |
| `org` | Mermaid `flowchart` orienté | Organigramme (rôles, responsabilités) |
| `sequence` | Mermaid `sequenceDiagram` | Flux d'un processus (ex. cycle de paiement) |
| `graph` (nœuds/arêtes libres) | Cytoscape.js | Réseau de relations métier arbitraire |

Format `data` :

```json
{
  "diagram_type": "flowchart",
  "source": "flowchart LR\n  A[Inscription] --> B[Paiement] --> C[Reçu]",
  "title": "Cycle de scolarité"
}
```

`source` = définition **Mermaid** texte (le LLM la connaît bien et la
génère naturellement) — le front se contente de la rendre. Pour les
graphes libres non-Mermaid, format alternatif `nodes`/`edges` rendu
par Cytoscape.js (phase ultérieure).

### 3.3 Vue grille (`view_type: "grid"` — nouveau)

Rendu **cartes** en grille responsive pour le parcours visuel des
entités — là où `table` sert l'analyse tabulaire, `grid` sert la
navigation visuelle :

- *"montre-moi les produits"*, *"liste des élèves"*, *"membres de
  l'église"* → cartes avec titre, sous-titre, badges, image optionnelle.

Format `data` :

```json
{
  "columns": [
    {"key": "nom", "label": "Nom", "role": "title"},
    {"key": "classe.nom", "label": "Classe", "role": "subtitle"},
    {"key": "statut", "label": "Statut", "role": "badge"},
    {"key": "photo_url", "label": "Photo", "role": "image"}
  ],
  "rows": [...]
}
```

`role` ∈ `title` | `subtitle` | `badge` | `image` | `meta` — si absent,
le builder déduit : 1er champ string → title, champs `allowed_values`
→ badges, URL/image → image. Cartes cliquables plus tard (détail
record) — phase V2.

### 3.4 Vues existantes conservées

`table`, `metric_cards` inchangés. `render_view` gagne les nouveaux
`view_type` automatiquement via `ViewRegistry` (aucun changement de
schéma outil — la description liste les types disponibles).

## 4. Choix technologiques frontend

### Graphiques : **Apache ECharts** (recommandé) vs Chart.js

| Critère | ECharts | Chart.js |
|---|---|---|
| Types couverts (line, area, stacked, heatmap, scatter, gauge) | ✅ tout natif | ⚠️ heatmap/stacked via plugins |
| Données FR (formats, i18n) | ✅ | ✅ |
| Poids (~1 Mo minifié) | lourd mais acceptable | plus léger (~200 Ko) |
| Interactivité (tooltips, zoom, export) | ✅ riche | ✅ correct |
| Rendu offline | nécessite vendor local | idem |

**Recommandation : ECharts**, pour la couverture native heatmap /
stacked / gauge sans plugins. Alternative si la sobriété prime :
Chart.js + chartjs-chart-matrix (heatmap).

### Diagrammes : **Mermaid** (recommandé) — pas GoJS

- **GoJS** : bibliothèque commerciale (license payante au-delà de
  l'évaluation), poids lourd, surdimensionné pour nos besoins.
- **Mermaid** : gratuit, MIT, ~2 Mo, le LLM génère la syntaxe
  naturellement (flowchart, erDiagram, sequence, org, gantt).
  Rendement : `mermaid.render()` → SVG injecté dans la carte.
- **Cytoscape.js** : phase 2 si besoin de graphes libres (nœuds/
  arêtes positionnés) — plus flexible que Mermaid mais plus verbeux
  pour le LLM.

### Stratégie de chargement : **vendor local**

Axora doit fonctionner hors-ligne (cas d'usage : poste client sans
accès Internet). Les librairies sont **téléchargées une fois dans
`src/axora/web/vendor/`** et servies par FastAPI (`/static/vendor/…`)
— pas de CDN, pas de dépendance réseau à l'exécution.

Fichiers prévus :
```
src/axora/web/
  index.html            (rendu des nouvelles vues)
  vendor/echarts.min.js
  vendor/mermaid.min.js
```

Route statique à ajouter dans `main.py` : `app.mount("/static",
StaticFiles(directory="src/axora/web"), name="static")`.

## 5. Travaux backend

1. **`views/builders.py`** — `DynamicChartViewBuilder` : accepter
   `series_groups` (multi-séries) et normaliser `points` pour
   scatter/heatmap ; nouveau `DiagramViewBuilder` (`view_type:
   "diagram"`) qui valide `diagram_type` ∈ {flowchart, er, org,
   sequence, graph} et passe `source`/`nodes`/`edges` tel quel.
2. **`views/registry.py`** — enregistrer `diagram` et `grid`
   (chart existe déjà).
3. **`DynamicGridViewBuilder`** — `view_type: "grid"` : normalise les
   `columns` avec `role` (title/subtitle/badge/image/meta), déduction
   automatique si absente, réutilise la logique de typage de
   `DynamicTableViewBuilder` (label, allowed_values → badge).
4. **`agent/loop.py`** — guideline `render_view` enrichie : tableau
   de correspondance question → vue ("répartition" → pie/donut,
   "évolution" → line, "organigramme/qui dépend de qui" → diagram
   org/flowchart, "modèle de données" → diagram er).
5. **Tests** — builders diagram/chart multi-séries, rejet
   `diagram_type` inconnu, rendu `render_view` avec observation_id.

## 6. Travaux frontend (`index.html`)

1. Helper `renderChart(container, payload)` : mappe `chart_type` →
   option ECharts (bar/line/area/pie/donut/stacked/scatter/heatmap),
   thème couleurs aligné sur la charte existante (slate/blue).
2. Helper `renderDiagram(container, payload)` : `mermaid.render()`
   avec `securityLevel: 'strict'`, fallback texte si erreur de syntaxe
   (afficher `source` en `<pre>` + message).
3. `renderGrid()` : grille responsive de cartes (role title en
   gras, subtitle, badges colorés, image optionnelle en tête de carte).
4. Remplacer les rendus artisanaux `bar`/`pie` par ECharts — les
   formats `data` actuels restent compatibles (series label/value).
5. Gestion d'erreur : librairie absente → message gracieux
   "visualisation indisponible" sans casser la carte réponse.
6. Grille `grid` : CSS grid responsive (1→2→4 colonnes selon écran),
   badges via `allowed_values`, image `object-cover` si rôle image.

## 7. Phasage proposé

| Phase | Contenu | Effort |
|---|---|---|
| **V1** | Vendor ECharts + Mermaid ; `chart` réel (bar/line/area/pie/donut) ; `diagram` flowchart/er via Mermaid ; **`grid` cartes** ; guideline agent | M |
| **V2** | stacked_bar, scatter, heatmap ; diagram sequence/org ; multi-séries ; cartes grid cliquables (détail record) | M |
| **V3** | Cytoscape pour graphes libres ; export PNG/SVG ; dashboard multi-vues | L |

V1 suffit à couvrir ~80 % des demandes d'analyse métier.

## 8. Risques et points d'attention

- **Syntaxe Mermaid générée par le LLM** : peut être invalide →
  fallback obligatoire (afficher le source + erreur).
- **Volume de données** : heatmap/scatter sur grosses tables →
  l'agent doit agréger avant de rendre (rappel guideline `limit`).
- **Poids page** : ~3 Mo de JS vendor — acceptable pour une app
  interne, à surveiller si mobile.
- **Multi-domaines** : les vues sont domain-agnostic par design —
  aucun couplage au manifeste sémantique (sauf labels via
  `entity_def.label` existant).
