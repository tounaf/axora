# Axora — From intent to action.

Axora est une application de données nativement orientée IA et pilotée par l'intention métier. Elle permet aux utilisateurs d'interagir avec leurs données métier en langage naturel, sans nécessiter le développement d'API ou d'interfaces dédiées pour chaque nouveau besoin.

---

## 🚀 Démarrage Rapide (Onboarding Développeur)

Le projet Axora est entièrement containerisé avec **Docker Compose** pour garantir un environnement de développement simple, reproductible et identique pour toute l'équipe.

### Prérequis

- **Docker Engine** (v24.0+) et **Docker Compose** (v2.20+)
- **Git**
- *(Optionnel)* Python 3.12+ pour le développement hors container

---

## 🛠️ Installation et Lancement

### 1. Cloner le dépôt

```bash
git clone <repository-url>
cd axora
```

### 2. Configurer les variables d'environnement

Copier le fichier d'exemple `.env.example` vers `.env` :

```bash
cp .env.example .env
```

Définir `POSTGRES_PASSWORD` avec un secret aléatoire URL-safe avant le démarrage. Exemple :

```bash
openssl rand -hex 32
```

Copier la valeur produite dans `POSTGRES_PASSWORD` dans `.env`. Ne pas réutiliser cette valeur dans un dépôt ou un ticket.

Autres paramètres :
- Le profil par défaut utilise `LLM_PROVIDER=mock` et ne nécessite aucune clé. Pour activer un fournisseur distant, configurer uniquement sa clé dans `.env`.
- Les profils optionnels `admin` (pgAdmin) et `mysql` exigent leurs propres identifiants ; ils ne sont pas démarrés par défaut.

### 3. Démarrer l'application avec Docker Compose

Lancer les containers en arrière-plan :

```bash
docker compose up --build -d
```

Cette commande démarre deux services :
- `db` : Base de données PostgreSQL 17
- `api` : Application FastAPI / Runtime Agent Axora sur le port `8000`

Le démarrage échoue explicitement si `POSTGRES_PASSWORD` n'est pas défini. Le mot de passe est généré localement et n'est pas fourni par le dépôt.

### 4. Vérifier l'état des services

- **Liveness API :** [http://localhost:8000/health](http://localhost:8000/health)
- **Readiness API + PostgreSQL :** [http://localhost:8000/health/ready](http://localhost:8000/health/ready)
- **Documentation API Swagger :** [http://localhost:8000/docs](http://localhost:8000/docs)

Le profil pgAdmin n'est pas exposé par défaut. Après avoir renseigné `PGADMIN_DEFAULT_EMAIL` et `PGADMIN_DEFAULT_PASSWORD` dans `.env`, le démarrer explicitement :

```bash
docker compose --profile admin up -d pgadmin
```

Le profil MySQL est réservé aux environnements qui ont renseigné `MYSQL_ROOT_PASSWORD` et `MYSQL_PASSWORD` :

```bash
docker compose --profile mysql up -d mysql
```

### 3bis. Déploiement SaaS sur serveur (recommandé)

Pour une installation de production, le script `scripts/deploy.sh` automatise tout :

```bash
git clone <repo> axora && cd axora
./scripts/deploy.sh
```

Le script :
1. vérifie Docker + Compose,
2. génère `.env` avec des secrets aléatoires (`POSTGRES_PASSWORD`, `AUTH_SECRET_KEY`) si absent,
3. crée `./data` — **tout le persistant y vit** : bases SQLite des projets, manifestes, fichiers joints, control plane (`control.db`),
4. build et démarre `api` + `db` via `compose.yaml` + `compose.saas.yaml`,
5. attend le healthcheck et affiche le récapitulatif.

```bash
./scripts/deploy.sh --update   # rebuild après git pull
./scripts/deploy.sh --port 8080
```

Après le premier lancement, éditez `.env` : `ADMIN_EMAILS` (backoffice), `LLM_PROVIDER`/`LLM_API_KEY`, `OAUTH_*`, puis `docker compose -f compose.yaml -f compose.saas.yaml up -d`.

**Sauvegarde** : `tar czf backup.tar.gz data/` — compte, billing, projets et fichiers sont tous dans `./data`.

### 3ter. Déploiement Kubernetes

Manifests dans `deploy/k8s/` + script `scripts/deploy-k8s.sh` :

```bash
# Optionnel : builder/pousser l'image vers votre registry
export AXORA_REGISTRY=ghcr.io/votreorg
export ADMIN_EMAILS=admin@axora.mg
export LLM_PROVIDER=gemini LLM_API_KEY=... LLM_MODEL=gemini-2.0-flash
export OAUTH_BASE_URL=https://axora.mg INGRESS_HOST=axora.mg

./scripts/deploy-k8s.sh --tag 1.0.0
```

Contenu : namespace `axora`, ConfigMap (env non sensibles), Secret généré (gitignoré), PVC 10Gi pour `/app/data`, Deployment (1 réplique — SQLite), Service ClusterIP, Ingress nginx. `postgres.yaml` optionnel pour un control plane Postgres.

⚠️ **`replicas: 1` obligatoire** : les données sont des SQLite sur PVC `ReadWriteOnce`. Le multi-réplicas nécessite une migration Postgres des tenants — pas encore supportée.

---

## 🧪 Exécution des Tests

Les tests automatiques s'exécutent directement dans le container de l'application :

```bash
docker compose exec api pytest
```

## Importer un dump SQL dans MySQL (prototype)

Le parcours prototype `install-mysql` suppose que Docker, son daemon et le plugin Compose sont déjà installés et accessibles. Il réutilise le service `mysql` existant de `compose.yaml`, construit et démarre l'API depuis le `Dockerfile` du dépôt avec le manifeste généré, importe le dump SQL fourni, puis génère le manifeste sémantique à partir du schéma détecté.

Commencer par valider le plan sans créer de ressources :

```bash
PYTHONPATH=src python -m axora.cli install-mysql \
  --sql-file /chemin/vers/mon_dump.sql \
  --output ./manifest_test.yaml \
  --plan
```

Après vérification, lancer le parcours interactif :

```bash
PYTHONPATH=src python -m axora.cli install-mysql \
  --sql-file /chemin/vers/mon_dump.sql \
  --output ./manifest_test.yaml
```

L'installation demande confirmation avant de démarrer Compose et d'exécuter le SQL. Les ports publiés par défaut sont `127.0.0.1:3307` pour MySQL et `127.0.0.1:8001` pour l'API ; si l'un est déjà utilisé, choisissez un autre avec `--port` ou `--api-port`. Le healthcheck MySQL vérifie le serveur final sur TCP, et non le socket temporaire utilisé pendant l'initialisation. Axora réutilise le projet Compose `axora` et son volume persistant `axora_axora-mysql-data` lors des lancements suivants ; le même dump n'est pas réimporté. Une base déjà présente mais non enregistrée par Axora n'est jamais écrasée. Le manifeste est créé sous `src/axora/semantic/definitions/` par défaut, et l'état/les secrets de connexion sont enregistrés dans `~/.config/axora/installations/` avec des permissions privées. Ne partagez pas ces fichiers.

Un dump qui contient `USE` ou `CREATE DATABASE` doit cibler une seule base ; son nom est détecté automatiquement, ou doit correspondre à `--database`. `--database`, `--name`, `--output`, `--port` et `--api-port` permettent de personnaliser ces valeurs. Si le manifeste existe déjà, choisissez un autre `--output` ou confirmez son remplacement avec `--overwrite`. `--yes` supprime la confirmation interactive et ne doit être utilisé que si le plan est accepté.

Cette première tranche n'installe pas Docker ni ne configure de fournisseur LLM. Sans clé LLM fournie par l'utilisateur, l'application reste en mode démo. L'import exécute le fichier SQL comme `root` dans le service MySQL du Compose Axora : n'utilisez que des dumps de confiance. Les conteneurs et volumes ne sont jamais supprimés automatiquement.

---

## 📁 Architecture et Structure du Projet

```text
axora/
├── compose.yaml                # Déploiement courant Docker Compose (API + PostgreSQL)
├── Dockerfile                  # Image Docker pour l'application Python
├── .env.example                # Modèle des variables d'environnement
├── requirements.txt            # Dépendances Python du projet
├── docs/                       # Documentation projet (specs, jalons, guides)
│   ├── CONTRIBUTING.md          # Guide des règles & bonnes pratiques de développement
│   └── axora_*.md               # Spécifications versionnées (architecture, FEAT, jalons)
├── README.md                   # Guide principal d'installation & onboarding
├── src/
│   └── axora/                  # Code source principal
│       ├── main.py             # Point d'entrée de l'application FastAPI
│       ├── config.py           # Configuration centralisée Pydantic
│       ├── api/                # Enpoints REST HTTP
│       ├── agent/              # Runtime, boucle d'exécution et décisions de l'agent
│       ├── llm/                # Adaptateurs et interfaces LLM
│       ├── semantic/           # Service du modèle sémantique
│       ├── tools/              # Registre et outils génériques (discover_model, query_data)
│       └── data/               # Connexion DB, modèles ORM SQLAlchemy, moteur de requête
└── tests/                      # Tests unitaires et d'intégration (pytest)
```

---

## 📖 Documents de Référence

- [Règles de Contribution & Bonnes Pratiques](docs/CONTRIBUTING.md)
- [Architecture Technique du MVP](docs/axora_0.2-Architecture_technique_du_MVP.md)
- [Modèle de Données et Modèle Sémantique (v0.2)](docs/axora_0.2-Modele_de_donnees_initial_et_modele_semantique.md)
- [Guide de Développement de l'Agent Métier (v0.3)](docs/axora_0.3-Guide_de_developpement_de_l_agent.md)
- [Adaptateur LLM NVIDIA NIM & Tokens Gratuits (v1.7)](docs/axora_1.7-Adaptateur_LLM_NVIDIA_et_Configuration_Tokens_Gratuits.md)
- [Adaptateur LLM Groq & Tokens Gratuits (v1.8)](docs/axora_1.8-Adaptateur_LLM_Groq_et_Configuration_Tokens_Gratuits.md)
- [Adaptateur LLM Google Gemini / AI Studio (v1.9)](docs/axora_1.9-Adaptateur_LLM_Gemini_Google_AI_Studio.md)
- [Adaptateur LLM Local Ollama & Llama 3 (v1.10)](docs/axora_1.10-Adaptateur_LLM_Ollama_Local_Llama3.md)
- [Adaptateur LLM OpenAI-Compatible : OpenRouter, GitHub Models, Cerebras (v1.11)](docs/axora_1.11-Adaptateur_LLM_OpenAI_Compatible.md)
- [Suivi de progression de l'agent et des parcours (v3.8)](docs/axora_3.8-Suivi_de_Progression_Agent_et_Parcours.md)
- [Vision produit et parcours client (v4.0)](docs/axora_4.0-Vision_Produit_et_Parcours_Client.md)
- [Architecture des Connecteurs BDD Pluggables v3.0](docs/axora_3.0-Architecture_Connecteurs_BDD_Pluggables_Extensions.md)
- [Jalon 1 : Conception & Implémentation Connecteurs Core (Postgres & SQLite) v3.1](docs/axora_3.1-Jalon_1_Conception_et_Implementation_Connecteurs_BDD_Core_Postgres_SQLite.md)
- [Jalon 2 : Conception & Implémentation Connecteur MySQL & MariaDB v3.2](docs/axora_3.2-Jalon_2_Conception_et_Implementation_Connecteur_MySQL_MariaDB.md)
- [Jalon 6 : Auto-Introspection & Reverse-Engineering v3.6](docs/axora_3.6-Jalon_6_Auto-Introspection_Reverse-Engineering.md)
- [Jalon 7 : Installation Autonome et Préparation de l'Environnement v3.7](docs/axora_3.7-Jalon_7_Installation_Autonome_Axora.md)
- [Facturation à l'itération LLM (v5.1)](docs/axora_5.1-Facturation_a_l_Iteration_LLM.md)
- [Routage LLM dynamique et credentials par tenant/plan (v5.2)](docs/axora_5.2-Routage_LLM_Dynamique_et_Credentials.md)
- [LiteLLM Proxy : POC virtual keys par tenant (v5.3)](docs/axora_5.3-LiteLLM_Proxy_POC.md)
- [Quotas par plan : espaces/projets, pilotables au backoffice (v5.4)](docs/axora_5.4-Quotas_par_Plan_Espaces.md)
- [Architecture SaaS : MCD, isolation multi-tenant, sécurité (v5.5)](docs/axora_5.5-Architecture_SaaS_Donnees_Securite.md)

---

**Axora — From intent to action.**


---

---

## 🌐 Interface Web Dashboard (FEAT-08)

Axora propose un **Dashboard Web 3 Colonnes** interactif (`/ui`) intégrant :
1. **Sidebar Navigation** (`Assistant`, `Modèle Métier`, `Données`, `Outils`).
2. **Zone de Chat Centrale** avec accordéons d'exécution (`discover_model`, `query_data`), tableaux interactifs et boutons d'actions rapides.
3. **Inspecteur Contextuel Droit** affichant les concepts canoniques mobilisés, les jointures SQL et les règles métier appliquées.

### Lancement du Frontend Next.js (Application Autonome)

```bash
cd web

# 1. Installation des dépendances
npm install

# 2. Configuration d'environnement
echo "NEXT_PUBLIC_AXORA_API_URL=http://localhost:8000/api/v1" > .env.local

# 3. Lancement en Mode Développement
npm run dev

# 4. Lancement en Mode Production
npm run build && npm run start
```

### URLs d'Accès

- **Dashboard Web (FastAPI App)** : [http://localhost:8000/ui](http://localhost:8000/ui)
- **Dashboard Web (Next.js App)** : [http://localhost:3000](http://localhost:3000)
- **Documentation API Swagger** : [http://localhost:8000/docs](http://localhost:8000/docs)
- **Spécification Technique FEAT-08** : [Conception Web Dashboard](docs/axora_2.1-FEAT-08_Conception_Interface_Web_Dashboard.md)
