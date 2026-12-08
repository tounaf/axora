# Axora — v4.1 : Proposition technique pour l'espace géré

**Statut :** Proposition à valider avant implémentation  
**Périmètre :** Assistant conversationnel d'espace Axora pour le suivi des projets, tâches, activités et échéances  
**Document de référence :** [Vision produit et parcours client](axora_4.0-Vision_Produit_et_Parcours_Client.md)

---

## 1. Objet de la proposition

Ce document traduit le parcours prioritaire de la vision v4.0 en une architecture réalisable par étapes. Il vise à faire valider les décisions structurantes avant de modifier le runtime ou le modèle de données.

La première version doit permettre à un utilisateur de décrire un besoin, d'examiner une proposition de structure, de l'approuver, puis de suivre projets, tâches, activités et échéances par conversation. Axora distingue ce que l'utilisateur prévoit de faire de ce qu'il déclare avoir fait. Les données de cet espace restent distinctes des données de contrôle Axora et des sources externes connectées.

### Pourquoi PostgreSQL pour le stockage géré ?

Le choix ne vient pas d'une incapacité de MySQL ou d'un besoin d'imposer PostgreSQL à toutes les sources Axora. Il s'agit du moteur recommandé pour la nouvelle capacité « espace géré », compte tenu du parcours v1, du stockage JSON proposé et du socle actuel du dépôt.

Le scénario exige à la fois des enregistrements souples, décrits par un modèle évolutif, et des opérations métier fiables : créer un projet et ses tâches dans une transaction, vérifier leurs relations, filtrer les échéances et isoler chaque espace. PostgreSQL fournit ces garanties relationnelles et transactionnelles tout en offrant `JSONB` pour les attributs variables du modèle. Il permet de commencer sans DDL par espace, puis d'ajouter des index JSONB ou des index ciblés si les mesures de performance le justifient.

Le choix minimise également l'écart avec le dépôt : `DATABASE_URL` pointe par défaut vers PostgreSQL, le projet utilise déjà le pilote `psycopg`, le connecteur PostgreSQL et un type UUID natif. Le stockage envisagé pourra donc partager le moteur et l'exploitation existants tout en utilisant ses propres tables et dépôts. Cela ne signifie pas que le stockage conversationnel ou les nouvelles tables existent déjà : ils restent à construire.

| Option | Pourquoi elle convient ou non au stockage géré v1 |
|---|---|
| **PostgreSQL — recommandé** | Transactions, contraintes relationnelles, UUID et JSONB sont adaptés aux projets/tâches avec attributs versionnés. C'est aussi le moteur par défaut du dépôt. Le coût accepté est une dépendance initiale à PostgreSQL pour cette capacité et une implémentation de filtres JSON à valider. |
| **MySQL / MariaDB — alternative crédible** | Le dépôt possède déjà un connecteur MySQL/MariaDB et ses pilotes : ce n'est pas une option rejetée ni une fonction impossible. MySQL sait gérer les transactions et les colonnes JSON. PostgreSQL est préféré ici pour réduire le décalage avec le moteur par défaut et bénéficier directement de JSONB et de ses possibilités d'indexation. Si l'environnement cible Axora est déjà MySQL, il faut comparer l'implémentation et l'exploitation avant de verrouiller ce choix ; une base portable SQLAlchemy/JSON peut alors être préférable à des fonctions PostgreSQL spécifiques. |
| **Base NoSQL documentaire** | La flexibilité du document est attractive, mais le parcours comporte des relations et invariants à contrôler (une tâche appartient à un projet du même espace), des mises à jour cohérentes et un historique/audit. Une base documentaire peut les implémenter, mais cela impose un nouveau connecteur, des règles de cohérence et une stratégie de transactions sans bénéfice démontré pour le volume ou le modèle v1. Le connecteur MongoDB est une piste d'architecture future, pas un moteur géré actuellement enregistré dans le code. |
| **Base vectorielle / « base RAG »** | RAG est une méthode de recherche augmentée, généralement appuyée sur un index vectoriel ; ce n'est pas le système de référence adapté aux mutations structurées. Les embeddings ne garantissent ni l'exactitude d'un statut, ni l'unicité d'un identifiant, ni l'intégrité de la relation projet/tâche. Une base vectorielle pourrait compléter Axora pour retrouver plus tard des documents ou notes non structurés, mais elle ne remplace pas le stockage transactionnel des projets et tâches. |

**Conclusion de décision :** utiliser PostgreSQL comme source de vérité pour les données structurées du mode géré, et conserver les connecteurs MySQL/SQLite pour les usages qu'ils couvrent déjà. N'ajouter une base vectorielle que si un besoin distinct de recherche sémantique sur du contenu non structuré est validé. Ce choix devra être réévalué en phase 0 si l'environnement de déploiement impose MySQL ou si les exigences d'exploitation diffèrent.

### Recommandation en bref

1. Conserver le runtime agentique, le service sémantique et les connecteurs existants pour le mode « connecter ».
2. Créer un parcours et des outils dédiés au mode « espace géré », exécutés avec un contexte d'espace fourni côté serveur.
3. Persister les projets, tâches et activités dans des tables relationnelles Axora communes à tous les espaces ; réserver `JSONB` aux attributs personnalisés, sans générer de tables SQL par utilisateur.
4. Utiliser PostgreSQL comme moteur de référence de la première version, avec des dates typées et des relations contrôlées par clés étrangères ; conserver SQLite pour les tests locaux si les migrations et requêtes nécessaires sont compatibles.
5. Exiger une identité authentifiée en production. En l'absence actuelle d'authentification dans l'API, traiter son choix et son implémentation comme un prérequis explicite, pas comme une hypothèse silencieuse.

## 2. État de départ constaté

Le dépôt apporte déjà plusieurs briques réutilisables :

- boucle d'agent bornée et adaptateurs LLM dans `src/axora/agent/` et `src/axora/llm/` ;
- descriptions d'entités et d'attributs dans le service sémantique ;
- outils génériques de lecture et de mutation pour le modèle chargé ;
- abstraction de connecteurs SQL PostgreSQL/SQLite.

Le parcours actuel n'est toutefois pas multi-espace :

- l'API charge un modèle sémantique global et construit un registre d'outils global ;
- les outils de données s'ouvrent sur le même `AsyncSessionLocal` et n'acceptent pas de contexte de propriétaire ;
- les tables sont construites dans un registre SQLAlchemy global à partir d'un manifeste unique ;
- le dépôt de conversations est un singleton en mémoire ; un redémarrage perd donc l'historique ;
- aucune dépendance d'authentification ni vérification d'appartenance à un espace n'est visible sur les routes examinées.

Les chemins concernés sont notamment `src/axora/api/routes.py`, `src/axora/data/dynamic_models.py`, `src/axora/conversations/repository.py` et `src/axora/tools/`.

**Conséquence :** brancher simplement `create_record` sur l'interface actuelle ne suffit pas. Le contexte d'espace doit être vérifié et appliqué par le serveur pour chaque lecture, écriture et historique.

## 3. Décisions d'architecture proposées

### 3.1 Stockage géré hybride, sans DDL par client

Le mode géré d'un espace vide crée progressivement de vraies tables relationnelles adaptées au besoin exprimé par son propriétaire. Les entités, colonnes, types, relations, contraintes et index sont proposés en langage métier, validés par le modèle sémantique versionné puis générés par Axora dans un schéma PostgreSQL dédié à cet espace (`ws_<uuid>`). Projets, ventes, stocks ou fournisseurs ne sont pas des modules préinstallés : ils deviennent des entités et relations seulement si l'usage de la personne les requiert.

Les tables de contrôle Axora restent fixes et séparées des schémas de données gérées. Chaque évolution approuvée produit une migration de schéma déterministe et historisée. L'application n'exécute jamais du SQL brut produit par le LLM; elle traduit un modèle validé en opérations SQLAlchemy/DDL avec noms d'identifiants générés et échappés. Les changements destructifs (suppression ou changement incompatible de type) exigent un plan de migration explicite, prévisualisé et confirmé.

Les sources existantes connectées suivent un parcours distinct : Axora introspecte leur schéma et n'y applique aucune création ou migration de table, sauf demande explicite et capacités d'écriture autorisées par le propriétaire de la source. Une base vide fournie par le client n'est traitée comme espace géré uniquement après consentement et vérification qu'Axora en a bien l'administration.

### 3.2 Séparation logique des données

Les données de contrôle Axora résident dans un schéma fixe; les données métier de chaque espace géré résident dans un schéma PostgreSQL dédié. Ces schémas peuvent partager la même instance PostgreSQL au MVP, avec migrations et dépôts distincts. La séparation par schéma et le contrôle applicatif ne constituent pas une isolation physique de sauvegarde : une séparation en bases ou instances différentes reste possible si les exigences d'exploitation l'imposent.

Les bases des sources connectées restent administrées par leurs propriétaires et ne sont ni copiées ni fusionnées avec les enregistrements gérés sans demande explicite.

### 3.3 Modèle partagé, données cloisonnées

Un espace appartient à un propriétaire. Le schéma prévoit une table de membres d'espace pour permettre le partage ultérieur, mais le MVP peut limiter l'accès au propriétaire. Chaque requête d'accès doit combiner l'identité authentifiée et l'espace autorisé ; aucun identifiant de propriétaire transmis par le LLM ou librement fourni dans le corps HTTP ne fait autorité.

L'identifiant de l'espace est injecté dans un `WorkspaceContext` côté serveur et transmis aux outils d'espace géré. Les outils ne proposent pas au modèle de langage un paramètre `workspace_id` modifiable.

## 4. Architecture cible

```text
Client Web / API
    │ identité authentifiée + workspace demandé
    ▼
API Axora ── vérifie l'appartenance et construit WorkspaceContext
    │
    ├── ChatRepository ── conversations et messages persistés
    │
    └── Runtime de requête (outils limités à cet espace)
          ├── WorkspaceProposalService ── proposition / confirmation du modèle
          ├── ManagedQueryTool ── lecture filtrée des données gérées
          ├── ManagedCreateTool ── création validée
          └── ManagedUpdateTool ── mise à jour validée
                       │
                       ▼
              ManagedDataRepository
                       │
           PostgreSQL : tables Axora dédiées
```

Le runtime conserve son cycle borné `intention → décision → outil → observation`. Pour le parcours géré, les outils et dépôts sont construits ou liés au contexte authentifié de la requête ; un registre global ne doit pas conserver le dernier espace utilisé ni son modèle comme état mutable partagé.

Le mode connecté conserve son connecteur et son modèle propres à la source. Une requête ne peut pas basculer implicitement du stockage géré vers une source externe.

## 5. Modèle de données proposé

Les noms ci-dessous sont indicatifs ; les contraintes d'unicité et les clés étrangères devront être définies dans les migrations SQLAlchemy/Alembic utilisées par le dépôt.

| Table | Rôle | Champs principaux proposés |
|---|---|---|
| `axora_users` | Identité Axora, si elle est gérée par Axora | `id`, `subject`, `created_at`, `status` |
| `axora_workspaces` | Espace de contrôle et préférences temporelles | `id`, `owner_user_id`, `name`, `timezone_name`, `status`, `created_at`, `updated_at` |
| `axora_workspace_members` | Préparer le partage et les rôles | `workspace_id`, `user_id`, `role`, `created_at` |
| `axora_workspace_models` | Versions immuables du modèle sémantique | `id`, `workspace_id`, `version`, `definition_json`, `status`, `created_at` |
| `axora_projects` | Projets suivis par l'espace | `id`, `workspace_id`, `name`, `lifecycle_status`, `schedule_health`, `delivery_date`, `completed_on`, `extra_json`, `created_at`, `updated_at` |
| `axora_tasks` | Actions à effectuer, éventuellement liées à un projet | `id`, `workspace_id`, `project_id`, `title`, `status`, `due_date`, `due_period`, `due_at`, `completed_at`, `extra_json`, `created_at`, `updated_at` |
| `axora_activities` | Activités déclarées ou résultant d'une tâche terminée | `id`, `workspace_id`, `actor_user_id`, `project_id`, `task_id`, `kind`, `description`, `occurred_on`, `occurred_at`, `source`, `recorded_at` |
| `axora_workspace_records` | Autres entités métier personnalisées | `id`, `workspace_id`, `entity_key`, `model_version`, `payload_json`, `created_at`, `updated_at`, `deleted_at` |
| `axora_conversations` | Conversations persistées et rattachées à un utilisateur/espace | `id`, `owner_user_id`, `workspace_id` nullable, `created_at`, `updated_at` |
| `axora_messages` | Messages ordonnés d'une conversation | `id`, `conversation_id`, `role`, `content`, `created_at`, `sequence` |
| `axora_workspace_proposals` | Modifications de structure en attente d'approbation | `id`, `workspace_id`, `conversation_id`, `proposed_definition_json`, `status`, `expires_at`, `created_at`, `approved_at` |
| `axora_audit_events` | Historique des opérations significatives | `id`, `workspace_id`, `actor_user_id`, `action`, `entity_key`, `record_id`, `request_id`, `created_at` |

Contraintes proposées :

- identifiants UUID générés par Axora ;
- unicité du couple `(workspace_id, version)` pour les modèles ;
- index sur `(workspace_id, lifecycle_status)`, `(workspace_id, due_date, status)`, `(workspace_id, occurred_on)` et `(conversation_id, sequence)` ;
- clés étrangères composites incluant `workspace_id` pour que les tâches et activités ne référencent que des projets du même espace ;
- `delivery_date`, `due_date` et `occurred_on` sont des `DATE` si seule la journée est connue ; les instants exacts utilisent `TIMESTAMPTZ` ;
- `due_period` représente une plage telle que « après-midi » et ne vaut pas une heure précise ; `due_at` reste nul tant qu'aucune heure exacte n'est fournie ;
- les index de recherche JSONB ne sont ajoutés qu'après mesure et validation des filtres autorisés ;
- suppression logique pour les enregistrements dans le MVP ; suppression définitive et export complet relèvent d'un parcours explicite à spécifier.

Les tables de contrôle contiennent les identités, les permissions et l'historique de conversation. Les données projets/tâches/activités sont séparées des contrôles. `axora_audit_events` trace les opérations du système ; il ne remplace pas `axora_activities`, qui décrit les faits métier que l'utilisateur dit avoir accomplis.

## 6. Modèle sémantique du premier espace

La définition du modèle d'un espace reprend les concepts d'entité, attribut, type, relation, synonymes et règles déjà présents dans les modèles sémantiques Axora. Elle est enregistrée en JSON validé par les modèles Pydantic, avec un numéro de version. Le MVP ne génère pas un fichier YAML sur le disque par client.

Modèle initial suggéré :

| Entité | Attributs minimum | Relation |
|---|---|---|
| `Project` | `name` requis, `description`, `lifecycle_status`, `schedule_health`, `start_date`, `due_date`, `delivery_date`, `completed_on` | un projet possède plusieurs tâches et activités |
| `Task` | `title` requis, `description`, `status`, `priority`, `due_date`, `due_period`, `due_at`, `completed_at` | une tâche appartient à un projet, si applicable |
| `Activity` | `kind`, `description`, `occurred_on`, `occurred_at` facultatif, `source` | peut être reliée à un projet et/ou une tâche |

Les valeurs de cycle de vie (`planned`, `active`, `completed`, `cancelled`) sont distinctes de l'état de calendrier (`on_track`, `at_risk`, `delayed`). Les statuts des tâches sont également contrôlés. Les dates sont enregistrées dans le type correspondant ; les expressions relatives comme « aujourd'hui » sont résolues dans le fuseau IANA de l'espace. Une journée connue sans heure précise est conservée comme `DATE`, sans inventer d'heure.

Une activité métier n'est créée que si l'utilisateur déclare avoir réalisé une action, ou lorsqu'une tâche est marquée comme terminée. La date de l'événement (`occurred_on`) est distincte de l'heure à laquelle Axora l'a enregistré (`recorded_at`). Une tâche planifiée mais non terminée n'apparaît donc pas parmi les choses faites aujourd'hui.

L'évolution automatique du modèle en version 1 est limitée à l'ajout d'attributs optionnels et de synonymes. Une modification de type, la suppression d'attributs ou d'entités, et toute évolution pouvant rendre des données illisibles exigent un plan de migration présenté à l'utilisateur ; elles ne sont pas exécutées implicitement.

## 7. Parcours de proposition et de confirmation

### 7.1 Création initiale

1. Axora crée au besoin un espace de contrôle en état `draft`, sans créer de données métier.
2. Le service de proposition transforme la demande en une définition candidate structurée.
3. Le serveur valide les noms, types, champs requis, relations et règles autorisés ; il produit un résumé métier lisible et un identifiant de proposition.
4. Axora expose les entités, champs et règles proposés et attend une approbation explicite.
5. La confirmation vérifie à nouveau l'utilisateur, l'appartenance à l'espace, l'état et l'expiration de la proposition. Elle est atomique et idempotente.
6. La version approuvée devient le modèle actif ; l'espace passe à `active`. Les opérations de données peuvent alors commencer.

Le LLM peut rédiger la proposition mais ne peut pas l'approuver lui-même. Une phrase comme « oui » ne vaut confirmation que si elle répond sans ambiguïté à une proposition en attente de cette conversation. Pour le MVP, une action explicite de confirmation côté interface/API est préférable et doit appeler la même commande métier.

### 7.2 Modifications des données

- lecture sans effet de bord ;
- création et mise à jour exécutées dans une transaction ;
- avant toute mutation, validation des champs, contraintes métier, relations et permissions ;
- réponse indiquant l'opération réalisée et les valeurs effectivement enregistrées ;
- demande de précision si un champ requis manque ou si plusieurs enregistrements correspondent ;
- lors de la clôture d'un projet, vérifier les tâches ouvertes ; les signaler et demander confirmation avant de clôturer malgré ces tâches ;
- lorsqu'un utilisateur signale un retard, mettre à jour l'état de calendrier et créer une action de suivi liée au projet, sans inventer la cause ni un rendez-vous ;
- confirmation supplémentaire pour toute évolution de modèle ou action destructive ;
- les outils de suppression définitive et d'exécution SQL arbitraire ne sont pas exposés au modèle dans le MVP.

### 7.3 Scénarios conversationnels de validation

| Message du client | Traitement et données persistées | Réponse / clarification attendue |
|---|---|---|
| « Je dois appeler le géomètre cet après-midi. » | Créer une tâche ouverte, avec `due_date` égal à aujourd'hui dans le fuseau de l'espace et `due_period = afternoon`. | Confirmer la tâche. Ne pas promettre une notification ; demander l'heure uniquement si un rappel horaire est demandé et pris en charge. |
| « Qu'est-ce que j'ai fait aujourd'hui ? » | Lire `axora_activities` pour `occurred_on` égal à la date locale d'aujourd'hui. | Présenter les activités réalisées ; distinguer explicitement les tâches encore ouvertes. Si aucune activité n'est enregistrée, le dire. |
| « Je dois annuler l'achat de terrain à Analavory. » | Créer une tâche ouverte « Annuler l'achat du terrain à Analavory ». | Ne pas exécuter ni simuler l'annulation d'une transaction. Une demande directe d'annulation dans un système connecté relève d'un autre parcours avec permissions et confirmation. |
| « La livraison du projet ASAF est prévue ce 18 Dec 2026. » | Résoudre le projet puis enregistrer `delivery_date = 2026-12-18`. | Si le projet est unique, confirmer la mise à jour ; s'il y a plusieurs projets ASAF, demander lequel. |
| « J'ai fini le projet GDA aujourd'hui. » | Résoudre le projet, puis mettre `lifecycle_status = completed` et `completed_on` à la date locale du jour ; créer une activité `project_completed` dans la même transaction. | Si le projet est unique et sans tâche ouverte, confirmer la clôture. S'il reste des tâches ouvertes, les signaler et demander si le client veut clôturer malgré tout. En cas d'ambiguïté sur GDA, demander une précision. |
| « Le projet IDP est en retard, il faut qu'on organise un point avec l'équipe. » | Mettre `schedule_health = delayed`, enregistrer l'activité de signalement et créer une tâche ouverte liée à IDP : « Organiser un point avec l'équipe ». | Confirmer l'état et l'action créés. Ne pas inventer date, participants ou cause du retard. Ne pas créer un événement calendrier sans date/heure et intégration calendrier. |

Pour « aujourd'hui », Axora utilise `timezone_name` de l'espace. La date métier est enregistrée en `DATE` quand le client ne donne pas d'heure ; `recorded_at` conserve séparément l'instant UTC de saisie. Les notifications planifiées nécessitent un service distinct et sont hors périmètre tant qu'elles ne sont pas explicitement activées.

## 8. Contrats API proposés

Les routes exactes seront harmonisées avec le routeur FastAPI existant. Les identifiants d'espace et de conversation doivent être autorisés pour l'utilisateur courant avant toute lecture ou écriture.

| Méthode et route indicative | But |
|---|---|
| `POST /api/v1/workspaces` | Créer un espace brouillon à partir du compte authentifié |
| `GET /api/v1/workspaces` | Lister uniquement les espaces accessibles à l'utilisateur |
| `GET /api/v1/workspaces/{workspace_id}` | Lire les métadonnées et l'état de son espace |
| `POST /api/v1/workspaces/{workspace_id}/proposals` | Produire et enregistrer une proposition de modèle |
| `POST /api/v1/workspaces/{workspace_id}/proposals/{proposal_id}/confirm` | Approuver une proposition en attente |
| `POST /api/v1/workspaces/{workspace_id}/chat` | Converser dans le contexte de cet espace |
| `GET /api/v1/workspaces/{workspace_id}/conversations/{conversation_id}` | Retrouver l'historique si l'appelant en est autorisé |

L'actuel `POST /api/v1/chat` peut rester compatible pendant la transition pour le mode existant, mais il ne doit pas devenir un chemin de contournement des vérifications d'espace. L'API doit renvoyer une erreur d'autorisation ou une réponse `404` cohérente quand l'espace n'appartient pas à l'appelant ; elle ne doit pas créer un espace implicite à partir d'un UUID arbitraire.

Les appels de création/confirmation devraient accepter une clé d'idempotence pour empêcher les doubles espaces ou doubles approbations lors d'une nouvelle tentative réseau. Les événements SSE existants peuvent être conservés pour informer l'interface de la progression sans émettre de prompts, d'arguments bruts ni de raisonnement interne.

## 9. Identité, autorisations et protection des données

### Prérequis d'identité

Les routes examinées ne comportent actuellement ni identité authentifiée ni vérification de propriété. Avant une ouverture à des clients réels, il faut sélectionner le mode d'identité (fournisseur externe OIDC/OAuth ou identité locale Axora) et obtenir le principal depuis une dépendance serveur vérifiée. Le MVP local peut utiliser un principal de développement explicitement activé hors production ; un `user_id` librement envoyé par le navigateur n'est pas une solution d'isolation.

### Contrôles obligatoires

- vérifier l'accès à l'espace au début de chaque requête ;
- transmettre le principal et l'espace autorisé dans un contexte non modifiable par l'agent ;
- inclure `workspace_id` dans tous les dépôts de données gérées, et rejeter toute opération dépourvue de contexte ;
- construire les requêtes avec SQLAlchemy et des attributs issus du modèle approuvé ; jamais interpoler du SQL généré par le LLM ;
- borner la taille des messages, des définitions, des résultats et des limites de requête ;
- ne jamais journaliser de secrets de connexion ni de contenu métier complet par défaut ;
- conserver un journal d'audit minimal pour les approbations et mutations ;
- tester explicitement les accès croisés entre deux espaces ;
- considérer les politiques PostgreSQL RLS comme une défense en profondeur possible, et non comme le remplacement du contrôle d'accès applicatif.

Les règles de chiffrement, rétention, export et suppression doivent être documentées avant une mise en production multi-client. La proposition ne prétend pas résoudre ces exigences par la seule séparation des tables.

## 10. Organisation des composants

```text
src/axora/
├── workspaces/
│   ├── models.py             # WorkspaceContext et modèles de domaine de contrôle
│   ├── repository.py         # Espaces, membres et modèles versionnés
│   ├── proposals.py          # Génération, validation, confirmation et expiration
│   └── managed_store.py      # Accès filtré aux enregistrements métier
├── conversations/
│   ├── repository.py         # Remplacer le stockage mémoire par SQLAlchemy
│   └── models.py             # Conversations et messages persistés
├── tools/
│   ├── managed_discover.py   # Outils limités au modèle approuvé de l'espace
│   ├── managed_query.py
│   ├── managed_create.py
│   └── managed_update.py
└── api/
    ├── dependencies.py       # Principal authentifié et résolution WorkspaceContext
    └── workspace_routes.py   # Routes espace/proposition/chat
```

Cette arborescence est indicative. Les responsabilités et interfaces priment sur les noms de fichiers ; les outils métier existants connectés ne doivent pas être dupliqués ou modifiés sans nécessité.

## 11. Transactions et cohérence

- une confirmation de proposition et l'activation du modèle sont réalisées dans une transaction ;
- chaque création ou mise à jour métier valide puis écrit l'enregistrement et son activité associée dans la même transaction ;
- une tâche ne peut référencer qu'un projet du même espace ; la base impose cette règle par clé étrangère composite ;
- la clôture d'un projet et l'activité `project_completed` sont atomiques et idempotentes ;
- une tâche terminée peut produire une activité une seule fois ; les répétitions de requête ne dupliquent pas l'événement ;
- le signalement de retard, la mise à jour du calendrier et la création de l'action de réunion sont atomiques ;
- une mise à jour utilise une version d'enregistrement ou un contrôle `updated_at` pour éviter l'écrasement silencieux d'une modification concurrente ;
- les doublons créés par une répétition HTTP sont neutralisés par une clé d'idempotence pour les commandes concernées ;
- l'ordre des messages d'une conversation est assuré par un numéro de séquence généré en base ;
- une réponse d'agent en échec ne doit pas être présentée comme une mutation réussie. Le statut de l'opération et l'historique de conversation doivent permettre de distinguer demande, résultat et erreur.

## 12. Phasage proposé

| Phase | Livrable | Critère de sortie |
|---|---|---|
| 0. Décisions | Identité, stockage cible, utilisateur seul ou partage, limites de conservation validés | Les décisions de la section 15 sont tranchées |
| 1. Socle de persistance | Migrations pour espaces, modèles, enregistrements, conversations et messages ; dépôts testables | Persistance après redémarrage et tests de cloisonnement |
| 2. Identité et contexte | Principal authentifié, contrôle d'accès, `WorkspaceContext` | Accès refusé par défaut sans principal/espace autorisé |
| 3. Proposition | Création de modèle candidat, résumé, attente d'approbation, idempotence | Aucun modèle actif ni donnée métier avant approbation |
| 4. Assistant de suivi | Outils projets, tâches, activités, dates de livraison, clôture et signalement de retard | Les six parcours de la section 7.3 passent de bout en bout |
| 5. Interface | Sélection/création d'espace, aperçu et approbation, historique persistant | Parcours testable depuis l'application Web |
| 6. Durcissement | Tests d'isolation, migration, limites de requête, export/suppression selon décision | Critères de sécurité et d'exploitation satisfaits |

L'implémentation devrait commencer par les phases 0 à 2. Écrire des outils de mutation multi-espace avant d'avoir une identité et un dépôt qui impose le cloisonnement créerait une voie d'accès non défendable.

## 13. Tests et critères d'acceptation

### Tests techniques minimums

- unitaires : validation de modèle et d'attributs, types, champs requis, relations, transitions d'état des propositions ;
- dépôts : isolation de deux espaces, transactions, concurrence et clés d'idempotence ;
- API : accès authentifié, refus d'accès croisé, création/confirmation, conversation et historique persistants ;
- agent : impossible d'appeler une mutation avant activation ou sans `WorkspaceContext` ;
- intégration : tâches/rappels datés, lecture des activités du jour, création de projet et tâche, date de livraison, clôture avec et sans tâches ouvertes, retard et tâche de coordination, redémarrage puis relecture ;
- régression : tests actuels du chat, des outils, du moteur de mutation, des vues et des connecteurs.

### Réussite fonctionnelle

1. Un utilisateur authentifié commence sans source externe.
2. Il reçoit une proposition Projects/Tasks compréhensible et peut la refuser ou la confirmer.
3. Aucun enregistrement métier n'est créé avant confirmation.
4. Il crée un projet et des tâches, les consulte et les modifie en langage naturel.
5. Axora peut retrouver les tâches en retard et rattacher chaque tâche au bon projet.
6. Les conversations et les données persistent après redémarrage.
7. Un utilisateur d'un autre espace ne peut ni lire ni modifier ces données, même en fournissant des identifiants connus.
8. Les évolutions destructives ou incompatibles exigent un aperçu et une confirmation explicite.
9. Les demandes de création ambiguës conduisent à une clarification, pas à une mutation supposée.

Les tests existants du dépôt, dont `tests/test_chat_api.py`, couvrent actuellement l'API et l'historique en mémoire ; ils devront être adaptés/complétés plutôt que considérés comme preuve de persistance durable.

## 14. Options écartées pour la première version

| Option | Motif de non-sélection pour le MVP |
|---|---|
| DDL arbitraire ou table nommée directement par le client/LLM | Risque d'injection, collisions, évolutions non reproductibles et accès croisés; Axora génère les identifiants depuis le modèle validé et applique des migrations contrôlées dans le schéma isolé de l'espace |
| Réutiliser directement le manifeste métier global actuel | Mélange les espaces et les modèles connectés ; ne fournit pas de cloisonnement par utilisateur |
| Utiliser un fichier SQLite par utilisateur comme architecture serveur | Simplifie le mode local mais complique l'exploitation multi-instance, les sauvegardes et la concurrence ; peut rester une option desktop ultérieure |
| Exécuter le SQL produit par le LLM | Pas de validation fiable du périmètre, des autorisations ou des requêtes ; option exclue |
| Ajouter une base vectorielle pour le premier scénario | Les entités et opérations projets/tâches sont relationnelles et structurées ; ce composant n'est pas nécessaire pour valider la promesse |

## 15. Points à valider par le propriétaire du produit

Merci de confirmer ou corriger les choix suivants avant le démarrage :

1. **Stockage géré v1 :** tables de contrôle partagées et schéma PostgreSQL dédié par espace, avec tables métier dynamiques générées depuis le modèle sémantique confirmé.
2. **Identité :** choix entre fournisseur OIDC/OAuth et comptes locaux Axora ; un mode de développement local ne servira qu'aux tests/démos.
3. **Partage :** MVP réservé au propriétaire de l'espace, avec structure de membres préparée pour le partage ultérieur.
4. **Domaine initial :** projets, tâches et activités déclarées ; statuts, date de livraison et suivi de retard proposés par Axora, modifiables ensuite de manière contrôlée.
5. **Évolution du modèle :** ajout d'attributs optionnels possible après confirmation ; changement de type/suppression reportés à un flux de migration distinct.
6. **Données :** suppression logique dans le parcours courant ; définir si l'export et la suppression définitive sont exigés avant le premier déploiement client.
7. **Mode connecté :** conserver le parcours et les stockages des sources connectées séparés ; aucune copie automatique vers l'espace géré.
8. **Rappels et calendrier :** la v1 enregistre les tâches avec une date/plage horaire, mais n'envoie pas de notification et ne crée pas de rendez-vous externe sans service et intégration dédiés.

Une validation partielle est possible : les décisions non approuvées seront traitées comme hors périmètre jusqu'à clarification, sans être considérées comme implicitement acceptées.

## 16. Décision proposée

Valider le stockage PostgreSQL géré avec schéma et tables relationnelles générés par espace à partir d'un modèle sémantique confirmé; les données de contrôle restent dans un schéma fixe et les sources connectées ne sont pas migrées par défaut. Valider séparément l'identité, le partage, les règles de mutation et les politiques de conservation. Après approbation, convertir les phases en tâches d'implémentation et critères de test.

---

**Fin de la proposition — aucune modification du runtime n'est incluse dans ce document.**