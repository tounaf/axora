# Axora — Guide d Installation et de Lancement Local sans Docker (Windows & Linux)

**Version :** 1.0
**Statut :** Guide officiel de configuration hors container pour développeurs
**Systèmes supportés :** Windows 10/11 (PowerShell & WSL2) et Linux (Ubuntu / Debian / RHEL)

---

## 1. Prérequis Système Obligatoires

Avant de commencer l installation d Axora en local sans Docker, assurez-vous de disposer des éléments suivants :

1. **Python 3.12+**
   - Téléchargement officiel : [python.org/downloads](https://www.python.org/downloads/)
   - **Important Windows :** Cochez la case **"Add python.exe to PATH"** lors de l installation.
2. **PostgreSQL 16 ou 17**
   - Windows : Installez PostgreSQL via l installateur graphique EDB ([enterprisedb.com/downloads](https://www.enterprisedb.com/downloads/postgres-postgresql-downloads)).
   - Linux : Installez via le gestionnaire de paquets de votre distribution (`apt` ou `dnf`).
3. **Git**
   - [git-scm.com/downloads](https://git-scm.com/downloads)

---

## 2. Procédure d Installation Détaillée sous WINDOWS (PowerShell)

### Étape 1 : Cloner le dépôt et ouvrir le dossier

Ouvrez un terminal **PowerShell** :

```powershell
git clone <repository-url>
cd axora
```

### Étape 2 : Créer et activer l environnement virtuel Python

```powershell
# Création de l environnement virtuel
python -m "venv" .venv

# Activation sous PowerShell
.\.venv\Scripts\Activate.ps1
```

> **Note de sécurité PowerShell :** Si vous obtenez une erreur du type *"L exécution de scripts est désactivée"*, exécutez d abord cette commande :
> `Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope Process`

### Étape 3 : Installer les dépendances Python requises

```powershell
# Mettre à jour pip et installer toutes les dépendances
python -m pip install --upgrade pip
pip install -r requirements.txt
```

### Étape 4 : Configurer la base de données PostgreSQL sous Windows

1. Ouvrez l outil **pgAdmin 4** ou **SQL Shell (psql)** fourni avec PostgreSQL.
2. Créez la base de données et l utilisateur :
   ```sql
   CREATE USER postgres WITH PASSWORD "postgres";
   CREATE DATABASE axora OWNER postgres;
   GRANT ALL PRIVILEGES ON DATABASE axora TO postgres;
   ```

### Étape 5 : Configurer le fichier `.env` sous Windows

Copiez le fichier exemple :

```powershell
Copy-Item .env.example .env
```

Éditez le fichier `.env` (ex: avec Notepad ou VS Code) et configurez les variables d accès local :

```env
# Configuration locale sans Docker (Windows)
PROJECT_NAME=Axora
API_V1_PREFIX=/api/v1
DATABASE_URL=postgresql+psycopg://postgres:postgres@localhost:5432/axora

# Clés et modèle LLM
LLM_PROVIDER=openai
LLM_API_KEY=sk-proj-votre-cle-api-ici
LLM_MODEL=gpt-4o-mini
```

---

## 3. Procédure d Installation Détaillée sous LINUX (Ubuntu / Debian)

### Étape 1 : Installer les paquets système requis

Ouvrez votre terminal Linux :

```bash
sudo apt update
sudo apt install -y python3.12 python3.12-venv python3-pip postgresql postgresql-contrib git
```

### Étape 2 : Configurer PostgreSQL local sous Linux

```bash
# Démarrer le service PostgreSQL
sudo systemctl start postgresql
sudo systemctl enable postgresql

# Se connecter en tant qu utilisateur postgres pour créer la base et l utilisateur
sudo -u postgres psql -c "CREATE USER postgres WITH PASSWORD 'postgres';"
sudo -u postgres psql -c "CREATE DATABASE axora OWNER postgres;"
sudo -u postgres psql -c "GRANT ALL PRIVILEGES ON DATABASE axora TO postgres;"
```

### Étape 3 : Cloner le projet et configurer l environnement

```bash
git clone <repository-url>
cd axora

# Créer et activer l environnement virtuel
python3 -m "venv" .venv
source .venv/bin/activate

# Installer les dépendances
pip install --upgrade pip
pip install -r requirements.txt
```

### Étape 4 : Configurer le fichier `.env` sous Linux

```bash
cp .env.example .env
```

Éditez `.env` pour cibler `localhost` :

```env
DATABASE_URL=postgresql+psycopg://postgres:postgres@localhost:5432/axora
LLM_PROVIDER=openai
LLM_API_KEY=sk-proj-votre-cle-api-ici
```

---

## 4. Guide de Lancement et Démarrage de l Application

Une fois l installation terminée (environnement virtuel active), vous disposez de deux modes d exécution :

### Mode A : Lancer le Serveur API HTTP FastAPI

#### Windows (PowerShell) :
```powershell
$env:PYTHONPATH="src"
uvicorn axora.main:app --reload --host 127.0.0.1 --port 8000
```

#### Linux (Bash) :
```bash
PYTHONPATH=src uvicorn axora.main:app --reload --host 127.0.0.1 --port 8000
```

- **Lien Swagger UI :** [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs)
- **Health Check :** [http://127.0.0.1:8000/health](http://127.0.0.1:8000/health)

---

### Mode B : Lancer l Interface Interactive Terminal CLI

L interface CLI interactive vous permet de dialoguer directement avec l agent Axora depuis votre terminal local :

#### Windows (PowerShell) :
```powershell
$env:PYTHONPATH="src"
python -m axora.cli
```

#### Linux (Bash) :
```bash
PYTHONPATH=src python3 -m axora.cli
```

---

## 5. Exécution de la Suite de Tests Unitaires en Local

Pour vérifier que tout fonctionne parfaitement sur votre machine locale :

#### Windows (PowerShell) :
```powershell
$env:PYTHONPATH="src"
pytest
```

#### Linux (Bash) :
```bash
PYTHONPATH=src pytest
```

---

## 6. Installation automatisée native (recommandé — sans Docker ni PostgreSQL)

Depuis la spec v3.9, Axora propose un parcours d'installation **automatisé sans Docker** : environnement virtuel Python isolé + base **SQLite embarquée** + scripts de lancement générés. Il fonctionne sous **Windows, Linux et macOS** (hôte, non conteneurisé) avec seulement **Python 3.12+** comme prérequis.

### Windows (PowerShell ou invite de commandes)

```powershell
cd <dépôt axora>
$env:PYTHONPATH = "src"
python -m axora.cli install --native --seed --yes
```

Le dossier d'installation est créé sous `%LOCALAPPDATA%\axora\installations\native\` et contient :

- `venv/` — environnement Python isolé avec toutes les dépendances ;
- `axora-native.env` — configuration privée (`DATABASE_URL` SQLite, fournisseur LLM) ;
- `axora.db` — base SQLite (schéma appliqué, seed optionnel via `--seed`) ;
- `axora-api.cmd` / `axora-api.ps1` — lance l'API FastAPI sur `http://127.0.0.1:8000` ;
- `axora-chat.cmd` / `axora-chat.ps1` — lance le chat CLI.

Pour démarrer l'API :

```powershell
& "$env:LOCALAPPDATA\axora\installations\native\axora-api.ps1"
# ou : C:\Users\<vous>\AppData\Local\axora\installations\native\axora-api.cmd
```

Puis ouvrez `http://127.0.0.1:8000/ui` (tableau de bord) ou `http://127.0.0.1:8000/health/components` (état détaillé).

### Linux / macOS

```bash
cd <dépôt axora>
PYTHONPATH=src python -m axora.cli install --native --seed --yes
```

Le dossier d'installation est `~/.config/axora/installations/native/` avec les scripts `axora-api.sh` et `axora-chat.sh` :

```bash
~/.config/axora/installations/native/axora-api.sh
```

### Options utiles

| Option | Effet |
|---|---|
| `--api-port 8080` | Choisir un autre port que 8000 |
| `--state-dir <chemin>` | Installer dans un dossier personnalisé |
| `--seed` | Charger les données de démonstration (base neuve uniquement) |
| `--llm-provider gemini` (+ `--llm-model`, `--llm-base-url`) | Configurer un fournisseur LLM réel ; la clé est demandée de façon masquée ou via `AXORA_LLM_API_KEY` |
| `install --check` | Inventaire lecture seule : affiche la faisabilité des profils Docker **et** natif |

> **Limites du profil natif :** base SQLite (mono-utilisateur, pas de PostgreSQL) ; Axora reste dépendant du code source (`PYTHONPATH=src`) ; aucune désinstallation automatique — supprimez simplement le dossier d'installation. Pour un déploiement multi-utilisateur ou des volumes importants, préférez le profil Docker (`install --demo`, Linux) ou le guide manuel ci-dessus avec PostgreSQL.

---

**Axora — From intent to action.**
