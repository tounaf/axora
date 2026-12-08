# Axora — v4.2 : Conception de l'application et des données de l'assistant

**Statut :** Proposition d'implémentation à valider  
**Objet :** Définir comment Axora comprend, mémorise et exécute les intentions exprimées en conversation  
**Références :** [Vision produit v4.0](axora_4.0-Vision_Produit_et_Parcours_Client.md) et [proposition technique v4.1](axora_4.1-Proposition_Technique_Espace_Gere_Axora.md)

---

## 1. Décision de conception recherchée

Axora est une plateforme générique pilotée par conversation, pas un catalogue de modules ni une application dont le parcours est fixé à l'avance. L'utilisateur n'a pas besoin de connaître les capacités d'Axora ni de choisir un domaine avant de commencer : il décrit ce qu'il veut organiser, suivre, comprendre ou accomplir, dans sa vie personnelle comme professionnelle. Axora découvre le besoin avec lui et propose, si nécessaire, une structure de données compréhensible qui évolue par conversation.

Les projets, l'organisation personnelle et les ventes de ce document sont des exemples de validation de cette capacité générique, pas les limites du produit. L'architecture ne doit exiger ni un module préinstallé ni du code spécifique à chaque domaine/client. Axora doit distinguer une intention future, un fait passé, un état déclaré, une échéance, une demande d'information et une commande d'action; une phrase utilisateur ne devient pas automatiquement une mutation.

Cette conception pose le modèle fonctionnel et logique, compare les stratégies de persistance et propose maintenant un schéma PostgreSQL et un phasage d'implémentation. Ce document reste une proposition : il ne modifie pas le runtime ni la base de données.

**Recommandation provisoire :** modéliser les actes humains sous forme de commandes validées, de faits métier attribués à leur source et d'états courants consultables. Pour la première version, utiliser une base relationnelle avec un journal append-only d'événements métier transactionnel. Évaluer un event store dédié par prototype avant de le choisir comme source de vérité.

## 2. Pattern de compréhension : des paroles aux faits métier

### 2.1 Types d'actes exprimés par le client

Une même phrase peut contenir plusieurs actes. Par exemple, « Le projet IDP est en retard, il faut organiser un point » contient un état déclaré et un engagement à créer.

| Acte | Exemple | Interprétation Axora |
|---|---|---|
| **Intention / engagement** | « Je dois appeler le géomètre demain. » | Proposer une tâche due demain ; demander confirmation avant sa création. Ne pas prétendre que l'appel est fait ni promettre une notification. |
| **Fait accompli rapporté** | « J'ai fini le projet GDA aujourd'hui. » | Proposer le fait et la transition de clôture ; vérifier les tâches ouvertes et obtenir confirmation avant écriture. |
| **État déclaré** | « Le projet IDP est en retard. » | Préparer une mise à jour attribuée au client et la soumettre à confirmation avant écriture. |
| **Plan / échéance** | « La livraison d'ASAF est prévue le 18 décembre. » | Préparer une modification de date, la présenter et la confirmer ; ne pas la confondre avec une livraison réalisée. |
| **Mesure / observation** | « Le fournisseur dit qu'il a transporté 700 briques. » | Clarifier quantité, unité, métrique et caractère cumulatif si nécessaire ; présenter le rapport exact et obtenir confirmation avant écriture. |
| **Rapport agrégé de ventes** | « On a vendu 5 guitares électriques et 2 claviers ce mois. » | Préparer un bilan par produit pour la période calendaire exacte ; attribuer la déclaration au principal courant, présenter les quantités et confirmer avant enregistrement. Ne pas inventer prix, factures, clients ni mouvements de stock. |
| **Question** | « Combien de briques restent à transporter ? » | Lire la commande et les rapports de transport liés, puis calculer la quantité restante. |
| **Commande d'action** | « Annule cette commande. » | Identifier la commande, vérifier droits et impact, puis demander la confirmation requise avant une action externe. |

La différence entre « je dois annuler l'achat » et « annule l'achat » est importante : la première phrase exprime une tâche à faire ; la seconde peut demander une action réelle. Si le contexte ne permet pas de trancher, Axora clarifie.

Le domaine n'est pas choisi dans un menu préalable. Si la demande ne correspond pas au modèle actif de l'espace, Axora pose les questions utiles, propose en langage métier les objets, informations et liens qu'il lui faut, puis demande accord avant d'activer cette évolution. Cette proposition peut être simple et intégrée à la conversation; l'utilisateur ne doit pas concevoir lui-même un schéma technique.

### 2.2 Chaîne de traitement applicative

```text
Message reçu et persisté
  -> interprétation en actes candidats structurés
  -> vérification si le modèle actuel couvre le besoin; proposition d'évolution si nécessaire
  -> résolution des objets, dates, quantités et fuseau horaire
  -> vérification de provenance, permissions, règles et ambiguïtés
  -> question de clarification si une information matérielle manque
  -> aperçu exact de l'écriture métier proposée
  -> confirmation explicite OU abandon de la proposition
  -> transaction seulement après confirmation : état + événement + idempotence
  -> lecture du résultat enregistré
  -> réponse formulée à partir du résultat, jamais d'une action supposée
```

Le LLM propose une interprétation, mais n'est pas l'autorité qui écrit en base. Les étapes de résolution, validation, autorisation et transaction sont contrôlées par l'application. Toute écriture métier, même non destructive, attend une confirmation explicite liée à l'aperçu exact. La sortie du LLM doit respecter un schéma typé et peut être rejetée ou clarifiée. Les requêtes en lecture seule n'exigent pas de confirmation.

### 2.3 Contrat logique d'une interprétation

L'objet interne ci-dessous est une proposition éphémère, non encore un fait métier :

```json
{
  "acts": [
    {
      "kind": "report_quantity",
      "subject": {"type": "procurement_order", "reference": "commande de briques"},
      "measure": "transported",
      "quantity": 700,
      "unit": "brick",
      "quantity_basis": "unknown",
      "reported_by": "authenticated_user",
      "claimed_source": "supplier",
      "verification": "unverified_third_party_report",
      "occurred_on": null
    }
  ]
}
```

Avant toute écriture, Axora doit résoudre la commande concernée et le sens de `quantity_basis` : `incremental` (ce transport seulement) ou `cumulative` (total transporté à date). Si l'historique ne permet pas de le déterminer, Axora demande au client. Elle ne calcule pas un reste sur une hypothèse silencieuse.

Les expressions temporelles comme « aujourd'hui », « demain » et « la semaine dernière » sont résolues à partir de la date de réception et du fuseau IANA de l'espace. Une journée connue sans heure devient une date, pas un instant inventé.

## 3. Pattern de domaine : intention, tâche, événement, état

Axora conserve quatre concepts distincts :

1. **Intention candidate** : interprétation du message, en attente de résolution ou confirmation ; peut être abandonnée sans mutation métier.
2. **Tâche / engagement** : action future à accomplir par une personne ou un système, avec statut et échéance facultative.
3. **Événement métier** : fait qui a eu lieu ou information métier rapportée, avec date de l'événement et source. Il est append-only ; une correction ajoute un événement correctif au lieu de réécrire silencieusement le passé.
4. **État courant** : projection consultable du projet, de la tâche ou de la commande, mise à jour dans la même transaction que l'événement correspondant.

Le journal des événements métier ne doit pas être confondu avec :

- l'historique conversationnel, qui conserve les messages ;
- l'audit technique, qui consigne les mutations et accès effectués par Axora ;
- les activités accomplies, qui sont des faits métier présentés au client.

### 3.1 Cycles de vie séparés

Pour un projet, le cycle de vie peut être `planned`, `active`, `completed` ou `cancelled`. Son état de calendrier est indépendant : `on_track`, `at_risk` ou `delayed`. « En retard » ne signifie pas que le projet est terminé ou bloqué.

Une tâche peut suivre `open`, `in_progress`, `completed`, `cancelled` ou `blocked`. Sa clôture peut être rapportée par le client ou confirmée par une intégration. La provenance reste visible : Axora ne transforme pas une déclaration client en validation externe.

Les transitions ne sont pas déduites uniquement du ton de la conversation. Des règles explicites contrôlent notamment la clôture d'un projet avec tâches ouvertes, l'annulation d'une commande et la correction d'une quantité précédemment rapportée.

## 4. Modèle logique des données

Le modèle logique est indépendant du moteur retenu et extensible par espace. Les définitions versionnées viennent de la conversation; Axora les matérialise en tables relationnelles propres au workspace. Les domaines particuliers ne sont pas codés comme prérequis à toute utilisation.

| Objet logique | Données clés | Rôle |
|---|---|---|
| **Workspace** | `id`, propriétaire/membres, `timezone_name`, préférences | Périmètre d'accès et contexte temporel des expressions du client. |
| **WorkspaceModel / EntityDefinition** | version, entités, attributs, types, relations, règles | Structure compréhensible et évolutive proposée à partir des besoins exprimés dans la conversation. |
| **WorkspaceSchema / Migration** | schéma PostgreSQL, version active, révisions appliquées, empreinte | Suivi des tables physiques générées et de leur évolution contrôlée pour chaque espace géré. |
| **Conversation / Message** | conversation, séquence, rôle, contenu, horodatage | Historique du dialogue ; ne constitue pas le registre de vérité métier. |
| **Project** | nom, description, cycle de vie, santé calendrier, dates prévues et réelles | État courant du travail suivi. |
| **Task** | titre, état, échéance date/plage/instant, liens typés vers son sujet | Engagement à accomplir. Une tâche ouverte n'est pas un fait accompli. |
| **ProcurementOrder** | fournisseur, statut, lignes de commande | Engagement d'approvisionnement qui existe après validation qu'une commande a été passée. |
| **OrderLine** | article, quantité commandée, unité | Cible de comparaison des quantités transportées ou livrées. |
| **QuantityReport** | ligne concernée, quantité, unité, métrique, base incrémentale/cumulative, date, provenance | Mesure rapportée. « Transporté » et « livré » sont deux métriques distinctes. |
| **Entités métier du workspace** | entités, attributs typés, relations, règles et version du modèle | La conversation détermine quelles tables sont nécessaires; ventes, projets ou stocks ne sont pas préinstallés. |
| **BusinessEvent** | espace, type, agrégat, date de fait, date d'enregistrement, acteur, source, données | Historique métier immuable et traçable des changements acceptés. |
| **Current state / projection** | état courant des projets, tâches, commandes et quantités | Réponses rapides aux questions opérationnelles. |
| **TechnicalAuditEvent** | acteur, action technique, ressource, requête | Sécurité et diagnostic ; distinct de l'activité métier. |

### 4.1 Exemple de modèle relationnel physique

Pour une implémentation PostgreSQL relationnelle, le socle générique et ses adaptateurs éventuels utilisent notamment :

- `axora_workspaces`, `axora_workspace_members` ;
- `axora_conversations`, `axora_messages` ;
- `axora_workspaces`, `axora_workspace_models`, `axora_workspace_entities` et les tables de contrôle/conversation ;
- un schéma `ws_<uuid>` par espace géré, contenant uniquement les tables métier dérivées du modèle confirmé ;
- Aucune table métier d'approvisionnement précréée; les tables correspondantes sont générées dans le schéma du workspace si son modèle les demande.
- `axora_business_events`, `axora_technical_audit_events`.

Chaque table générée porte `workspace_id`; ses colonnes et clés étrangères sont typées. Le schéma PostgreSQL dédié isole les noms et évite les collisions, tandis que le contexte autorisé et les contraintes continuent d'empêcher les accès croisés.

Un rapport de quantité doit préserver au minimum :

- la métrique (`transported`, `delivered`, etc.) ;
- la valeur et l'unité ;
- la ligne de commande et la commande visées ;
- le mode `incremental` ou `cumulative` ;
- la date du fait, si connue, et l'instant de saisie ;
- la source (`user_reported`, `supplier_reported_by_user`, `connector_confirmed`) et l'acteur.

La quantité restante est calculée selon la métrique demandée et les rapports valides. Une quantité transportée n'est pas automatiquement une quantité livrée ou réceptionnée. Les doubles rapports cumulatifs ne doivent pas être additionnés comme des livraisons incrémentales.
Les entités de projet/tâche et le rapport de ventes illustrent des modèles possibles. Tout besoin nouveau est décrit dans le modèle sémantique de l'espace puis matérialisé en tables relationnelles; aucun enregistrement métier générique JSONB n'est la source de vérité par défaut.

## 5. Conception de l'application

### 5.1 Responsabilités

| Composant logique | Responsabilité | Peut-il écrire directement en base ? |
|---|---|---|
| API / authentification | Vérifier le principal, l'espace demandé et les limites de requête | Non ; construit le contexte autorisé. |
| Conversation service | Persister messages et état de conversation | Oui, via son dépôt, séparément des données métier. |
| Intent interpreter (LLM) | Proposer les actes, références et données structurées | Non. |
| Entity/time resolver | Résoudre références ambiguës, dates, unités et objets de l'espace | Non ; retourne une résolution ou une question. |
| Policy / clarification service | Déterminer les précisions manquantes, préparer l'aperçu et lier la confirmation à la commande exacte | Non ; autorise, diffère ou refuse une commande. |
| Command handlers / domaines | Valider invariants et exécuter des commandes métier | Oui, au travers de dépôts et transactions contrôlés. |
| Event recorder | Écrire les événements métier correspondant aux mutations acceptées | Seulement dans la même transaction que la mutation concernée. |
| Query handlers | Lire l'état courant et construire des résultats précis | Lecture seule. |
| Response composer | Expliquer succès, clarification ou échec d'après le résultat effectif | Non. |
| Notification adapter (futur) | Envoyer rappels selon des échéances confirmées | Hors périmètre initial. |

Ces composants sont des frontières de responsabilité, pas une obligation de créer autant de microservices. La première version peut les implémenter dans le monolithe FastAPI actuel.

### 5.2 Commandes internes candidates

- `CreateTask` / `CompleteTask` / `RescheduleTask` ;
- `SetProjectScheduleHealth` / `CompleteProject` ;
- `RecordProcurementOrder` ;
- `ReportQuantityTransported` / `ReportQuantityDelivered` ;
- `CorrectQuantityReport` ;
- requêtes `ListTasksDue` / `GetProjectProgress` / `ListAccomplishments`.

Les commandes représentent une intention d'écriture validable, pas un outil libre de manipulation SQL. Une commande peut produire zéro ou plusieurs événements, mais elle réussit entièrement ou échoue entièrement.

### 5.3 Règles d'écriture

- Le principal et le `workspace_id` viennent du contexte authentifié, jamais du LLM.
- Toute commande d'écriture passe par un handler qui vérifie permissions, préconditions, version et règles métier ; aucune commande métier n'est commise avant confirmation explicite.
- Les mutations d'état, événements métier et clés d'idempotence sont écrits dans une seule transaction locale.
- Si l'utilisateur déclare une information ambiguë, l'application peut conserver le message selon la politique de conversation, mais n'écrit pas de fait métier spéculatif.
- Une correction de fait historique ajoute une correction référant l'événement d'origine ; elle n'efface pas la provenance.
- Une réponse de succès est composée après commit et relit le résultat enregistré.
- Une panne après commit ne doit pas conduire à une duplication au retry : les commandes mutantes ont une clé d'idempotence.

### 5.4 Cycle obligatoire de confirmation métier

1. **Interpréter sans muter :** produire une proposition temporaire. Elle n'est ni une tâche, ni un événement métier, ni une ligne visible dans les rapports.
2. **Clarifier :** demander toute précision qui change l'objet, la date, le périmètre, la quantité, les participants, l'unité ou l'effet attendu.
3. **Prévisualiser :** résumer l'opération exacte, l'objet visé, toutes les valeurs qui seront écrites et les informations qui resteront inconnues. Afficher la provenance déclarée.
4. **Confirmer :** demander une réponse explicite. La confirmation est liée au principal, à l'espace, à la version et au contenu de cette proposition. Un « oui » sans proposition active et non modifiée ne vaut pas autorisation.
5. **Écrire :** vérifier à nouveau autorisation et préconditions, puis effectuer la mutation, l'événement métier et l'idempotence dans la même transaction.
6. **Annuler ou expirer :** ne rien écrire en cas de refus, d'ambiguïté persistante, de modification de la proposition ou d'expiration. Une proposition modifiée exige une nouvelle confirmation.

Cette confirmation concerne chaque changement métier, y compris une tâche simple, une activité rapportée, une mise à jour de statut ou une quantité. Les lectures sans effet de bord restent immédiates. Les messages et l'état technique permettant de reprendre une conversation sont distincts des faits métier ; leur persistance, leur rétention et le consentement associé doivent être décidés séparément. Une proposition en attente ne doit jamais apparaître dans les bilans comme un fait enregistré.

## 6. Déroulé des scénarios du client

| Message | Interprétation et commande candidate, non enregistrée | Événements / état après confirmation explicite |
|---|---|---|
| « Il faut contacter le fournisseur pour commander 1 000 briques. » | Intention d'approvisionnement ; créer une tâche de contact. Ne pas encore créer une commande ferme ni supposer un fournisseur. | `TaskCreated`; la commande d'achat n'existe pas encore. |
| « Commande de briques effectuée auprès du fournisseur X. » | Résoudre la tâche et le contexte ; si quantité ou article sont ambigus, demander. Sinon enregistrer la commande réelle et terminer la tâche de contact. | `ProcurementOrderRecorded`, `TaskCompleted`; fournisseur et source de l'information conservés. |
| « Je dois appeler demain pour demander combien ils ont transporté et ce qu'il reste. » | Créer une tâche de suivi liée à la commande et échéance demain. Aucun appel ni rappel n'est prétendu effectué. | `TaskCreated`; `due_on` résolu au fuseau de l'espace. |
| « Le fournisseur a dit qu'il a transporté 700 briques. » | Relier la déclaration à une ligne de commande. Demander si 700 est le total cumulé ou ce transport si le contexte ne le détermine pas. | `QuantityReported` avec métrique `transported`, quantité, unité, base et source rapportée. |
| « On a vendu 5 guitares électriques et 2 claviers ce mois. » | Interpréter comme un bilan agrégé sur le mois calendaire en cours, du premier jour du mois à la date locale de réception, dans le fuseau de l'espace. Normaliser les nombres en quantités d'articles, conserver les libellés, et ne pas inférer un chiffre d'affaires. | Après confirmation, créer un `SalesReport` et ses deux lignes (`guitare électrique`: 5 pièces; `clavier`: 2 pièces), avec période, auteur authentifié, source `user_reported` et événement métier. |
| « Combien de briques reste-t-il à transporter ? » | Calculer quantité commandée moins quantité transportée selon les rapports cumulés/incrémentaux validés. | Réponse dérivée ; ne pas confondre transport et livraison. |
| « Fais-moi la liste de ce que j'ai accompli jusque-là. » | Lire les tâches accomplies et les faits métier rapportés/confirmés dans l'espace, ordonnés dans le temps. | Synthèse avec dates et provenance ; les tâches ouvertes restent séparées. |
| « J'ai fini le projet GDA aujourd'hui. » | Résoudre le projet ; vérifier les tâches ouvertes ; clôturer seulement selon la règle et confirmation éventuelle. | `ProjectCompleted` et activité associée, même transaction que la projection de projet. |
| « Le projet IDP est en retard, il faut organiser un point. » | Enregistrer l'état de calendrier déclaré et créer une tâche de coordination liée au projet. Ne pas créer de rendez-vous externe. | `ProjectDelayReported`, `TaskCreated`; source déclarée et date conservées. |

Pour ce rapport, les nombres et les unités d'articles sont suffisamment clairs; Axora n'a pas besoin de demander une précision sur les quantités. Il doit toutefois confirmer l'effet et la période exacte avant la mutation. Si la date locale de réception est le 8 décembre 2026, l'aperçu indique « du 1er au 8 décembre 2026 (mois à date), 5 pièces — guitare électrique, 2 pièces — clavier; déclaration de l'utilisateur, sans prix ni détail de facture ». Axora demande ensuite si ce bilan est exact et peut être enregistré. Si le client voulait le mois complet, un autre intervalle ou un chiffre d'affaires, il doit le préciser; rien n'est créé avant confirmation.

Une « liste des accomplissements » ne doit pas être calculée à partir du seul journal d'audit ni à partir du contenu brut du chat. Elle repose sur les tâches terminées et événements métier confirmés, avec l'origine du fait clairement exprimée : déclaré par l'utilisateur, rapporté par un tiers, ou confirmé par une intégration. Les propositions non confirmées sont exclues.

### 6.1 Exemple : réunion annoncée sans détails suffisants

Client : « On a une réunion avec l'équipe cette semaine. »

Axora ne crée pas immédiatement un événement. Il relève les informations vagues qui affecteraient les recherches et rapports futurs : quelle équipe, sujet de la réunion, jour et heure. Il pose les questions nécessaires, par exemple : « De quelle équipe s'agit-il, quel est le sujet, et connaissez-vous le jour et l'heure ? Je ne l'enregistre pas encore. »

Après clarification, Axora présente une fiche récapitulative exacte : titre, équipe résolue, sujet, date/heure ou plage connue, fuseau et provenance « déclaré par l'utilisateur ». Il demande ensuite une confirmation explicite. Si le client confirme, un `PlannedEvent` est enregistré ; sinon aucun événement métier n'est créé. Une éventuelle période approximative ne remplace jamais silencieusement le jour ou l'heure manquants.

## 7. Choix de persistance à comparer

Le modèle métier ci-dessus ne dépend pas du choix d'un event store. Deux variantes doivent être considérées :

| Critère | A. PostgreSQL relationnel + journal métier append-only | B. EventStoreDB + projections relationnelles |
|---|---|---|
| Source de vérité | Tables métier relationnelles ; le journal append-only garde les faits et la provenance, mais n'est pas conçu pour reconstruire tout l'état. | Flux d'événements par agrégat ; projections SQL reconstruisibles pour les lectures. |
| Cohérence d'une commande | Une transaction SQL met à jour l'état, ajoute l'événement et enregistre l'idempotence. | Append du flux événementiel, puis projection asynchrone ou synchrone avec gestion de version. |
| Historique / correction | Historique explicite, correction par nouvel événement ; les règles de réconciliation sont applicatives. | Historique natif et reconstruction/rejeu ; les corrections sont modélisées comme nouveaux événements. |
| Questions opérationnelles | Requêtes SQL directes sur projets, tâches, commandes et rapports. | Nécessite des projections/read models pour les recherches métier et bilans. |
| Complexité / exploitation | Plus simple à intégrer au dépôt Axora actuel et aux connecteurs SQL disponibles. | Nouveau composant, supervision des projections, versions d'événements, reprise et opérations supplémentaires. |
| Cas où l'option est préférable | Premier produit, données structurées, équipe voulant limiter la complexité. | Besoin central de rejouer l'historique, audit détaillé, reconstructions et multiples projections. |

**Recommandation provisoire :** prototype A en premier, mais préserver une interface `UnitOfWork` / `BusinessEventStore` afin que le domaine ne dépende pas directement de PostgreSQL. Évaluer B si le rejeu complet, les reconstructions de projection ou des exigences fortes d'audit deviennent des critères produits. Ne pas qualifier A d'event sourcing complet.

Les bases NoSQL et graphes ne sont pas exclues pour tous les usages Axora, mais elles ne sont pas retenues ici comme source principale : le scénario requiert transactions, quantités exactes, relations commande-ligne-transport et isolation des espaces. Une base vectorielle/RAG peut compléter la recherche sur des documents non structurés ; elle ne doit pas calculer les quantités ni devenir l'autorité des états métier. Un moteur de workflow peut ultérieurement gérer les attentes, délais et notifications, mais ne remplace pas les objets métier.

## 8. Garanties et comportement en cas d'incertitude

- **Référence manquante :** « le projet » sans contexte unique déclenche une question de clarification.
- **Unité manquante ou incompatible :** aucune conversion implicite ; demander l'unité ou appliquer une conversion explicitement définie.
- **Période de vente exprimée relativement :** résoudre « ce mois » en période du premier jour du mois local jusqu'à la date locale de réception; montrer les deux bornes dans l'aperçu. Une demande de mois complet passé ou une période différente doit être précisée.
- **Bilan de ventes :** conserver les quantités et les libellés explicitement rapportés. Ne pas les traiter comme des ventes vérifiées, les convertir en montant, les joindre à un inventaire ou additionner deux rapports qui couvrent des périodes qui se chevauchent.
- **Quantité cumulative/incrémentale ambiguë :** ne pas calculer le reste avant clarification.
- **Information rapportée :** enregistrer qui a rapporté quoi, quand et avec quel niveau de confirmation ; ne pas la présenter comme vérifiée par Axora.
- **Action externe :** vérifier la cible et les droits, afficher l'effet attendu et confirmer lorsque l'action est irréversible ou sensible.
- **Tâche sans heure :** conserver une date/plage, sans prétendre qu'une notification sera envoyée.
- **Projet déclaré terminé avec tâches ouvertes :** exposer les tâches ouvertes et obtenir la décision prévue par la politique produit.
- **Question rétrospective :** répondre depuis les faits et événements persistés, pas depuis une supposition reconstruite par le modèle.
- **Toute écriture métier :** présenter les valeurs exactes et obtenir une confirmation explicite avant la transaction ; l'absence de réponse, une formulation vague ou une confirmation périmée ne vaut pas accord.
- **Conversation vs métier :** l'historique des messages ne doit pas être inclus dans les statistiques comme donnée métier. Sa persistance reste soumise à une politique explicite de confidentialité et de rétention.

Les seuils numériques de confiance du LLM ne doivent pas être la seule règle de décision. Les clarifications sont requises quand une référence, une unité, la temporalité, la provenance ou la sémantique de la quantité change matériellement le résultat.

## 9. Périmètre de la première version proposée

### Principe de portée

L'utilisateur commence par une conversation libre et n'a pas à sélectionner « projets », « ventes » ou « vie personnelle ». Axora identifie progressivement les objets et règles utiles, propose leur structure si elle n'existe pas, puis peut les lire ou les modifier à travers des commandes contrôlées. Les exemples ci-dessous servent à valider le moteur générique; ils ne constituent pas une liste fermée de domaines pris en charge.

### Inclus

- un utilisateur et un espace isolé ;
- modèle sémantique par espace, évolutif par conversation, avec entités, attributs, relations et migrations de tables typées ;
- commandes validées, faits attribués à leur source, échéances et journal des événements métier ;
- capacité à poser des questions et à enregistrer des informations dans des domaines définis par les besoins du client ;
- exemples d'acceptation couvrant projets/tâches, organisation personnelle et bilans agrégés de ventes ;
- confirmation, clarification, idempotence et historique persistant ;
- dates locales converties avec le fuseau de l'espace.

### Hors périmètre tant que non validé

- actions réelles auprès d'un fournisseur ou système externe ;
- calendrier partagé, envoi de notifications et rappels garantis ;
- collaboration multi-utilisateur et délégation ;
- import automatique de factures/contrats ;
- caisse, ventes transactionnelles avec prix/taxes/clients, et gestion ou décrémentation de stock ;
- réconciliation complexe de transports, retours, pertes et unités multiples ;
- EventStoreDB, base vectorielle et moteur de workflow en production.

Le suivi d'approvisionnement reste une extension conditionnelle à valider. Le rapport agrégé de ventes est inclus au périmètre de l'assistant v1 comme déclaration récapitulative; il ne constitue pas un module de caisse ou de comptabilité.
Le suivi d'approvisionnement et les ventes sont des exemples de domaines. L'enregistrement de ventes transactionnelles, la caisse et la comptabilité restent hors périmètre; le modèle générique doit toutefois permettre à Axora de comprendre d'autres besoins sans attendre le développement d'un module dédié.

## 10. Critères de validation de la conception

Avant l'implémentation, faire valider les éléments suivants :

1. Le vocabulaire des actes humains : intention, fait accompli, état déclaré, échéance, mesure, question et commande.
2. La distinction entre conversation, tâche, événement métier, projection d'état et audit technique.
3. Le principe de provenance : une déclaration client n'est pas une confirmation externe.
4. La confirmation explicite avant toute écriture métier, y compris les mutations simples, et l'aperçu obligatoire de ce qui sera enregistré.
5. La règle de clarification avant tout calcul ambigu, notamment sur quantité transportée cumulative ou incrémentale.
6. Les transitions projet/tâche et les confirmations pour clôture/annulation.
7. Le périmètre métier v1 : confirmer le rapport agrégé de ventes déclaré et décider séparément si les commandes d'approvisionnement et rapports de quantité sont inclus.
7. Le principe produit : l'utilisateur démarre en conversation libre, sans sélectionner un domaine; projets, organisation personnelle et ventes servent d'exemples de validation, pas de frontières de capacité.
8. Le choix de persistance A ou le besoin de prototype comparatif EventStoreDB avant décision.
9. Les notifications, calendrier, identité et rétention des conversations, qui nécessitent des décisions produit distinctes.

Une fois ces points acceptés, l'étape suivante est un prototype vertical limité à un espace et aux scénarios choisis, avec migrations, dépôts, handlers et tests. Aucun outil agentique de mutation multi-espace ne doit être ajouté avant les validations d'identité et d'isolation décrites dans la proposition v4.1.

## 11. Proposition d'implémentation

### 11.1 Décisions techniques proposées

- Garder le monolithe FastAPI et SQLAlchemy asynchrone existants. L'API, les dépôts, la validation métier et le runtime agent restent dans le même déploiement pour le MVP.
- Utiliser PostgreSQL partagé avec un schéma de contrôle Axora fixe et un schéma métier généré par workspace géré (`ws_<uuid>`). Créer les vraies tables métier demandées au fil des conversations; aucune liste de modules n'est imposée.
- Utiliser Alembic pour les tables fixes de contrôle et un migrateur de workspace versionné pour le DDL métier. Le `DynamicSchemaMigrator` actuel doit être refactoré : son `MetaData` et son registre sont globaux et il ne prend pas de contexte de workspace.
- Générer les tables, colonnes typées, relations, contraintes et index à partir du modèle sémantique versionné et confirmé. Le LLM ne fournit jamais du SQL exécutable; le serveur valide les noms et types autorisés, puis génère le DDL via SQLAlchemy.
- Exiger prévisualisation et confirmation pour la création et toute évolution de schéma. Les changements destructifs ou incompatibles exigent un plan de migration explicite, sauvegarde/stratégie de restauration et confirmation distincte.
- Garder UUID comme identifiant, `DATE` pour une date sans heure, `TIMESTAMPTZ` pour les instants et une liste blanche de types SQL. Les bases existantes connectées ne subissent aucun DDL Axora par défaut.
- Utiliser comme identité le couple stable `(issuer, subject)` du principal authentifié. Le choix du fournisseur d'identité reste un prérequis; cette proposition ne crée pas de mots de passe ni de système d'identité Axora.
- Isoler chaque requête par un `WorkspaceContext` serveur. Les dépôts exigent toujours `workspace_id`; les clés étrangères composites interdisent les relations entre espaces. PostgreSQL RLS peut être ajoutée ensuite comme défense en profondeur après définition du rôle d'exécution et de la transaction de contexte.

Le dépôt utilise déjà SQLAlchemy 2 asynchrone et `psycopg`, mais les conversations restent en mémoire et le migrateur dynamique actuel n'a ni versions de workspace, ni isolation de schéma, ni génération sûre des évolutions. Il doit être refactoré avant usage multi-client; il ne remplace pas Alembic pour le schéma fixe de contrôle.

### 11.2 Schéma PostgreSQL de référence

Le DDL de contrôle reste fixe et versionné par Alembic. Les définitions métier sont conservées dans le modèle sémantique versionné; le migrateur les matérialise en tables relationnelles réelles dans le schéma `ws_<uuid>`. La création et toute évolution de ces tables nécessitent un modèle confirmé. Les définitions métier ci-dessous sont des exemples, pas des tables à créer pour chaque client.

```sql
CREATE TABLE axora_workspaces (
  id UUID PRIMARY KEY,
  owner_issuer TEXT NOT NULL,
  owner_subject TEXT NOT NULL,
  name TEXT NOT NULL,
  timezone_name TEXT NOT NULL DEFAULT 'UTC',
  status TEXT NOT NULL DEFAULT 'active'
    CHECK (status IN ('active', 'suspended', 'archived')),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (id, owner_issuer, owner_subject)
);

CREATE TABLE axora_workspace_models (
  id UUID PRIMARY KEY,
  workspace_id UUID NOT NULL REFERENCES axora_workspaces(id) ON DELETE RESTRICT,
  version INTEGER NOT NULL CHECK (version > 0),
  definition_json JSONB NOT NULL CHECK (jsonb_typeof(definition_json) = 'object'),
  status TEXT NOT NULL CHECK (status IN ('draft', 'active', 'retired')),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (workspace_id, version),
  UNIQUE (workspace_id, id)
);

CREATE UNIQUE INDEX uq_axora_workspace_active_model
  ON axora_workspace_models (workspace_id) WHERE status = 'active';

CREATE TABLE axora_workspace_entities (
  id UUID PRIMARY KEY,
  workspace_id UUID NOT NULL,
  model_id UUID NOT NULL,
  entity_key TEXT NOT NULL,
  physical_table_name TEXT NOT NULL,
  definition_json JSONB NOT NULL CHECK (jsonb_typeof(definition_json) = 'object'),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (workspace_id, id),
  UNIQUE (workspace_id, model_id, entity_key),
  FOREIGN KEY (workspace_id, model_id)
    REFERENCES axora_workspace_models (workspace_id, id) ON DELETE RESTRICT
);

-- Les données métier vivent dans des tables SQL physiques créées dans ws_<workspace_uuid>.
-- Exemple d'un schéma déjà provisionné pour un workspace; en production, son nom est dérivé de l'UUID par le serveur.
CREATE SCHEMA IF NOT EXISTS ws_7f3a;

CREATE TABLE ws_7f3a.projects (
  id UUID PRIMARY KEY,
  workspace_id UUID NOT NULL REFERENCES public.axora_workspaces(id) ON DELETE RESTRICT,
  name TEXT NOT NULL,
  description TEXT,
  lifecycle_status TEXT NOT NULL DEFAULT 'planned'
    CHECK (lifecycle_status IN ('planned', 'active', 'completed', 'cancelled')),
  schedule_health TEXT NOT NULL DEFAULT 'on_track'
    CHECK (schedule_health IN ('on_track', 'at_risk', 'delayed')),
  delivery_date DATE,
  completed_on DATE,
  extra_json JSONB NOT NULL DEFAULT '{}'::jsonb
    CHECK (jsonb_typeof(extra_json) = 'object'),
  row_version INTEGER NOT NULL DEFAULT 1 CHECK (row_version > 0),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (workspace_id, id)
);

CREATE INDEX ix_projects_workspace_status
  ON ws_7f3a.projects (workspace_id, lifecycle_status);

CREATE TABLE ws_7f3a.tasks (
  id UUID PRIMARY KEY,
  workspace_id UUID NOT NULL REFERENCES public.axora_workspaces(id) ON DELETE RESTRICT,
  project_id UUID,
  title TEXT NOT NULL,
  description TEXT,
  status TEXT NOT NULL DEFAULT 'open'
    CHECK (status IN ('open', 'in_progress', 'completed', 'cancelled', 'blocked')),
  due_on DATE,
  due_period TEXT CHECK (due_period IS NULL OR due_period IN ('morning', 'afternoon', 'evening')),
  due_at TIMESTAMPTZ,
  completed_at TIMESTAMPTZ,
  extra_json JSONB NOT NULL DEFAULT '{}'::jsonb
    CHECK (jsonb_typeof(extra_json) = 'object'),
  row_version INTEGER NOT NULL DEFAULT 1 CHECK (row_version > 0),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (workspace_id, id),
  FOREIGN KEY (workspace_id, project_id)
    REFERENCES ws_7f3a.projects (workspace_id, id) ON DELETE RESTRICT,
  CHECK (due_period IS NULL OR due_on IS NOT NULL)
);

CREATE INDEX ix_tasks_workspace_due
  ON ws_7f3a.tasks (workspace_id, due_on, status);
CREATE INDEX ix_tasks_workspace_project
  ON ws_7f3a.tasks (workspace_id, project_id);

CREATE TABLE axora_conversations (
  id UUID PRIMARY KEY,
  workspace_id UUID NOT NULL REFERENCES public.axora_workspaces(id) ON DELETE RESTRICT,
  owner_issuer TEXT NOT NULL,
  owner_subject TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (workspace_id, id),
  FOREIGN KEY (workspace_id, owner_issuer, owner_subject)
    REFERENCES axora_workspaces (id, owner_issuer, owner_subject)
);

CREATE TABLE axora_messages (
  id UUID PRIMARY KEY,
  workspace_id UUID NOT NULL,
  conversation_id UUID NOT NULL,
  sequence BIGINT NOT NULL CHECK (sequence > 0),
  role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'system', 'tool')),
  content TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (conversation_id, sequence),
  FOREIGN KEY (workspace_id, conversation_id)
    REFERENCES axora_conversations (workspace_id, id) ON DELETE RESTRICT
);

CREATE TABLE axora_pending_commands (
  id UUID PRIMARY KEY,
  workspace_id UUID NOT NULL,
  conversation_id UUID NOT NULL,
  requested_by_issuer TEXT NOT NULL,
  requested_by_subject TEXT NOT NULL,
  command_type TEXT NOT NULL,
  payload_json JSONB NOT NULL CHECK (jsonb_typeof(payload_json) = 'object'),
  preview_hash TEXT NOT NULL,
  idempotency_key TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'awaiting_confirmation'
    CHECK (status IN ('awaiting_confirmation', 'confirmed', 'committed', 'rejected', 'expired', 'stale')),
  expires_at TIMESTAMPTZ NOT NULL,
  confirmed_at TIMESTAMPTZ,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (workspace_id, id),
  UNIQUE (workspace_id, idempotency_key),
  FOREIGN KEY (workspace_id, conversation_id)
    REFERENCES axora_conversations (workspace_id, id) ON DELETE RESTRICT,
  FOREIGN KEY (workspace_id, requested_by_issuer, requested_by_subject)
    REFERENCES axora_workspaces (id, owner_issuer, owner_subject)
);

CREATE TABLE axora_business_events (
  id UUID PRIMARY KEY,
  workspace_id UUID NOT NULL REFERENCES public.axora_workspaces(id) ON DELETE RESTRICT,
  command_id UUID,
  aggregate_type TEXT NOT NULL,
  aggregate_id UUID NOT NULL,
  event_type TEXT NOT NULL,
  payload_json JSONB NOT NULL CHECK (jsonb_typeof(payload_json) = 'object'),
  source TEXT NOT NULL CHECK (source IN ('user_reported', 'third_party_reported', 'connector_confirmed', 'axora_derived')),
  actor_issuer TEXT,
  actor_subject TEXT,
  occurred_on DATE,
  occurred_at TIMESTAMPTZ,
  recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (workspace_id, id),
  FOREIGN KEY (workspace_id, command_id)
    REFERENCES axora_pending_commands (workspace_id, id)
);

CREATE INDEX ix_axora_events_workspace_time
  ON axora_business_events (workspace_id, recorded_at DESC);
CREATE INDEX ix_axora_events_aggregate
  ON axora_business_events (workspace_id, aggregate_type, aggregate_id, recorded_at);
```

Les contraintes de clés composites garantissent notamment qu'une tâche ou un message ne peut référencer un projet ou une conversation d'un autre espace. Les clés étrangères bloquent la suppression physique directe d'un espace; le parcours courant l'archive, et une purge définitive sera une opération explicite de rétention/export. `owner_issuer/owner_subject` représentent le principal authentifié; l'autorisation reste vérifiée par l'API et les dépôts, pas par le LLM. Les modèles sémantiques actifs sont uniques par espace. Les définitions et attributs JSONB sont validés par Pydantic contre la version active avant écriture.
Les contraintes de clés composites garantissent notamment qu'un enregistrement générique, un lien, une tâche ou un message ne peut référencer un objet d'un autre espace. Une relation générique est validée contre la définition active par l'application; PostgreSQL garantit au minimum que ses deux extrémités existent dans le même espace. Les clés étrangères bloquent la suppression physique directe d'un espace; le parcours courant l'archive, et une purge définitive sera une opération explicite de rétention/export. `owner_issuer/owner_subject` représentent le principal authentifié; l'autorisation reste vérifiée par l'API et les dépôts, pas par le LLM. Les modèles sémantiques actifs sont uniques par espace. Les définitions et payloads JSONB sont validés contre la version active avant écriture.

`axora_business_events` est append-only par convention d'accès : le rôle applicatif reçoit `INSERT` et `SELECT`, mais pas `UPDATE` ni `DELETE` sur cette table. Les corrections sont de nouveaux événements référençant l'événement corrigé dans leur payload. La mutation de l'état courant, l'événement, le passage de la commande à `committed` et l'enregistrement de la réponse sont atomiques dans une transaction. Les événements ne remplacent pas les tables d'état courant.

### 11.3 Exemple de modèle créé par conversation : ventes agrégées

Le suivi de ventes est un exemple de besoin qui fait créer des tables métier réelles dans le schéma du workspace. Axora les propose après compréhension du besoin; elles ne sont ni préchargées ni sélectionnées dans un catalogue de modules au démarrage. Le modèle sémantique décrit les types et relations, puis le migrateur les matérialise en colonnes SQL typées.

```json
{
  "entities": [
    {
      "key": "sales_report",
      "attributes": {
        "period_start": "date",
        "period_end": "date",
        "period_kind": "enum(month_to_date, calendar_month, custom_range)",
        "source": "provenance"
      }
    },
    {
      "key": "sales_report_line",
      "attributes": {
        "item_label": "text",
        "sold_quantity": "number",
        "unit": "text"
      },
      "relations": {
        "report": "many_to_one(sales_report)"
      }
    }
  ]
}
```

Après l'approbation du modèle, un migrateur peut produire l'équivalent de ce DDL dans le schéma dédié. `ws_7f3a` est un exemple de nom déterministe calculé côté serveur; en production, le nom est dérivé de l'UUID complet et passé à SQLAlchemy comme identifiant quoté.

```sql
CREATE SCHEMA IF NOT EXISTS ws_7f3a;

CREATE TABLE ws_7f3a.sales_reports (
  id UUID PRIMARY KEY,
  workspace_id UUID NOT NULL REFERENCES public.axora_workspaces(id) ON DELETE RESTRICT,
  period_start DATE NOT NULL,
  period_end DATE NOT NULL,
  period_kind TEXT NOT NULL CHECK (period_kind IN ('month_to_date', 'calendar_month', 'custom_range')),
  source TEXT NOT NULL CHECK (source IN ('user_reported', 'third_party_reported', 'connector_confirmed')),
  reported_by_subject TEXT NOT NULL,
  recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (workspace_id, id),
  CHECK (period_end >= period_start)
);

CREATE TABLE ws_7f3a.sales_report_lines (
  id UUID PRIMARY KEY,
  workspace_id UUID NOT NULL,
  report_id UUID NOT NULL,
  item_label TEXT NOT NULL,
  sold_quantity NUMERIC(18, 3) NOT NULL CHECK (sold_quantity > 0),
  unit TEXT NOT NULL DEFAULT 'piece',
  FOREIGN KEY (workspace_id, report_id)
    REFERENCES ws_7f3a.sales_reports (workspace_id, id)
);
```

Pour une réception dont la date locale est le 8 décembre 2026, Axora propose un rapport du 1er au 8 décembre et deux enregistrements `sales_report_line` : `{ "item_label": "guitare électrique", "sold_quantity": 5, "unit": "pièce" }` et `{ "item_label": "clavier", "sold_quantity": 2, "unit": "pièce" }`. Le principal authentifié et la provenance sont ajoutés par le serveur, pas fournis par le LLM. La relation, les types, la période et les règles de requête sont validés par le modèle actif. Une confirmation reste obligatoire avant création; les périodes qui se chevauchent ne sont pas additionnées sans règle explicite.

Ce mécanisme propose à la demande les entités relationnelles nécessaires à d'autres concepts — rendez-vous, habitudes, contacts, budgets ou suivi professionnel — sans code spécifique ni module écrit à l'avance. Le vocabulaire, les champs et les relations sont confirmés avec l'utilisateur, puis matérialisés dans son schéma dédié.

Pour « ce mois », Axora calcule les bornes locales dans le fuseau du workspace et les présente dans l'aperçu; après confirmation, le rapport et ses lignes sont écrits dans les tables créées pour ce modèle. Les rapports couvrant des périodes chevauchantes ne sont pas cumulés automatiquement. La migration, l'activation du modèle et l'événement métier sont atomiques.

Le suivi d'approvisionnement est un exemple de modèle à proposer uniquement si la conversation le requiert. Il contient des tables relationnelles créées dans le schéma de ce workspace; aucune table d'approvisionnement commune n'est installée par défaut. Le modèle sémantique peut décrire les entités ainsi :

```json
{
  "entities": [
    {
      "key": "procurement_order",
      "attributes": {"supplier_name": "text", "status": "enum", "ordered_on": "date"}
    },
    {
      "key": "order_line",
      "attributes": {"item_name": "text", "ordered_quantity": "number", "unit": "text"},
      "relations": {"order": "many_to_one(procurement_order)"}
    },
    {
      "key": "quantity_report",
      "attributes": {
        "metric": "enum(transported, delivered)",
        "quantity": "number",
        "unit": "text",
        "quantity_basis": "enum(incremental, cumulative)",
        "source": "provenance",
        "occurred_on": "date"
      },
      "relations": {"order_line": "many_to_one(order_line)"}
    }
  ]
}
```

Après validation du modèle et confirmation de la création, le migrateur génère les tables, colonnes, relations, contraintes et index dans le schéma du workspace. Le calcul du reste est un service métier testé : les rapports cumulatifs ne sont pas additionnés entre eux, les rapports incrémentaux le sont, et une unité incompatible ou une base inconnue impose une clarification. Les rapports transportés et livrés restent distincts.

### 11.4 Révisions et compatibilité

Les révisions Alembic sont ordonnées, reproductibles et appliquées avant le démarrage des workers/API dans le déploiement. Chaque révision doit avoir un `downgrade` lorsque la perte de données n'est pas requise; une migration destructive ou irréversible est livrée séparément et documentée. L'ajout d'une colonne obligatoire suit un déploiement en étapes : colonne nullable, backfill, validation, puis contrainte `NOT NULL`.

La première révision crée uniquement les tables assistant ci-dessus. Elle ne modifie pas les tables du manifeste, les migrations de connecteurs, ni le contrat des routes `/api/v1/chat` existantes. La persistance conversationnelle du nouvel assistant est activée via le dépôt SQLAlchemy, puis raccordée au runtime derrière une interface; les sessions mémoire ne sont pas utilisées comme source de vérité. Les révisions doivent être testées sur PostgreSQL réel en CI; SQLite reste utile aux tests unitaires mais ne prouve pas les contraintes PostgreSQL, JSONB ou les comportements de verrouillage.

## 12. Jalons d'implémentation proposés

| Jalon | Travaux et livrables | Critère de sortie / démonstration |
|---|---|---|
| J0 — décisions et contrat | Confirmer identité (issuer/subject), utilisateur seul ou partage, rétention/export/suppression et confirmation explicite. Confirmer que l'utilisateur commence en conversation libre sans choisir un module; projets, organisation personnelle et ventes sont des scénarios de validation. | Décisions consignées; contrat de modèle sémantique évolutif accepté. Aucun domaine d'exemple n'est considéré comme une limite produit. |
| J1 — socle générique et migrations | Ajouter Alembic et une première révision PostgreSQL; modèles SQLAlchemy pour espaces, modèles/entités versionnés, enregistrements/liens génériques, conversations/messages, commandes en attente et événements. | Base vierge migrée; modèles d'entités et liens enregistrables; deux espaces isolés; conversations et données relues après redémarrage. |
| J2 — identité et isolation | Résoudre le principal authentifié et construire `WorkspaceContext`; dépôts filtrés par espace; contrôles propriétaire/permissions; clés composites et tests d'accès croisé. | Les requêtes sans contexte sont refusées; deux espaces ne peuvent ni lire ni relier leurs données, même avec un UUID connu. |
| J3 — conversations et propositions | Remplacer le singleton mémoire pour le nouveau parcours; séquencement transactionnel des messages; persister les propositions d'évolution du modèle et les commandes avec empreinte d'aperçu, expiration et idempotence. | L'utilisateur peut décrire un besoin non préconfiguré; Axora propose une structure compréhensible, la fait confirmer et reprend l'état après redémarrage. |
| J4 — vertical slice générique | Implémenter lecture/création/mise à jour des enregistrements et relations selon le modèle actif, les validations typées et événements append-only; ajouter les adaptateurs typés uniquement là où ils sont justifiés. | Sans sélectionner de module, valider au minimum une demande d'organisation personnelle, un projet/tâche et le bilan de 5 guitares + 2 claviers; aucun code ni DDL par domaine/client. |
| J5 — intégration agent et interface | Brancher interprétation typée, résolution, clarification, aperçu et confirmation sur le runtime et l'UI; conserver les routes historiques compatibles. | Scénarios de la section 6 passent par API/UI; aucune réponse ne prétend à un commit avant résultat confirmé en base. |
| J6 — approvisionnement optionnel | Seulement après accord : commandes, lignes, rapports quantitatifs et calcul séparant transport/livraison et cumulé/incrémental. | Cas 700 cumulés vs incrémentaux, unité incompatible, correction, doublon et provenance couverts par tests PostgreSQL. |
| J7 — préparation production | Tests de charge et concurrence ciblés, métriques, limites de payload/rétention, sauvegarde-restauration et procédure de migration; politique export/suppression; revue sécurité. | Restaurer une sauvegarde en environnement de test; vérifier auditabilité, isolation, reprise et absence de régression des connecteurs existants. |

Les jalons J0 à J4 forment le premier incrément utile; J5 livre le parcours utilisateur complet. J6 est explicitement conditionnel. Ne pas commencer les mutations multi-espace avant J1 et J2. Le lancement d'un déploiement multi-client attend J7 et les décisions d'identité, de conservation et de restauration.

### 12.1 Découpage applicatif de ce premier incrément

```text
src/axora/
  workspaces/       contexte autorisé, dépôts et modèle de contrôle
  assistant/        commandes candidates, confirmation et handlers métier
  conversations/    dépôt SQLAlchemy et modèles persistés
  data/             session SQLAlchemy existante, réutilisée sans toucher au migrateur dynamique
  api/              dépendances d'identité et routes workspace/assistant
alembic/            révisions versionnées des tables Axora statiques
tests/
  unit/             règles de domaine, transitions et calculs
  integration/      dépôts, contraintes et transactions PostgreSQL
```

Les noms sont des frontières proposées et peuvent être adaptés aux conventions réelles du dépôt. Les handlers reçoivent un contexte et une session explicites; aucun état d'espace mutable n'est conservé dans un singleton global.

## 13. Critères d'acceptation de l'implémentation

En complément des tests de conception de la section 10, la livraison doit démontrer :

1. Une base PostgreSQL vierge crée le schéma fixe de contrôle via Alembic; chaque schéma métier est créé uniquement par la migration versionnée et confirmée de son workspace.
2. Toute mutation métier confirme l'empreinte du contenu présenté, l'identité, l'espace et la version de l'objet; une modification entre aperçu et confirmation invalide la proposition.
3. La mise à jour métier, l'événement, le statut de commande et la clé d'idempotence sont atomiques; un échec ne laisse aucun état partiel.
4. Les clés étrangères composites bloquent une association inter-espace; les tests vérifient aussi les refus en API et dans les dépôts.
5. Le journal métier est consultable mais non modifiable par le rôle runtime; les corrections ajoutent un nouvel événement.
6. La séquence des messages reste unique sous requêtes concurrentes; les messages utilisateur, assistant et outils sont rechargés après redémarrage.
7. Les tests PostgreSQL couvrent les migrations, contraintes, transactions concurrentes et JSONB; la suite existante des connecteurs et du chat reste verte.
8. Les métriques ou bilans distinguent fait confirmé, déclaration utilisateur et déclaration rapportée par un tiers; les propositions non confirmées sont exclues.
9. Sans configuration ou module préalable, Axora peut proposer et faire confirmer un modèle adapté à un besoin nouveau, créer les tables relationnelles correspondantes et relire les données après redémarrage; le scénario de ventes est couvert sans module préinstallé.

Les tests fonctionnels minimums déjà listés en section 10 restent applicables; la présente section ajoute des critères vérifiables par révision et intégration plutôt que de les remplacer.

---

**Cette proposition recommande PostgreSQL et décrit une cible d'implémentation; elle ne crée pas de tables ni de code. Le démarrage des jalons J1 à J5 dépend de la validation des décisions J0 et des critères de la section 10.**