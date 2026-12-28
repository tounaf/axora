# AXORA - Jalon 7 suite : Installation Native sans Docker

> **Spécification d'Implémentation (v3.9)**  
> **Statut :** Implémenté et validé sur Windows 10 (test d'installation réel bout en bout)  
> *Permettre à un client d'installer Axora sur un poste sans Docker : environnement virtuel Python, base SQLite embarquée, configuration privée et scripts de lancement — Windows en priorité, tout OS non conteneurisé en cible.*

---

## 1. Contexte et Décision

Le Jalon 7 (doc 3.7) a livré le bootstrapper `axora install` avec deux profils : `demo` (PostgreSQL + API via Docker Compose) et `mysql` (conteneur MySQL 8.4 + import de dump). Les deux exigent Docker. Le lot 5 prévoyait explicitement « installation native » parmi les extensions de plateformes, soumises à un test d'installation dédié — c'est l'objet du présent document.

**Décisions actées :**

| Sujet | Décision |
|---|---|
| Base de données | **SQLite embarqué** — fichier dans le dossier d'état, aucune installation de SGBD |
| Portée OS | **Tous OS non conteneurisés** — Windows en cible prioritaire, Linux et macOS bénéficient du même code path |
| Cycle de vie | **Préparation seule** — l'installateur prépare tout ; l'utilisateur lance l'API/CLI via des scripts générés (pas de démon géré) |
| Docker | **Préféré quand disponible** — le profil `demo` reste le chemin par défaut si Docker est présent ; `--native` est un choix explicite (ou le repli proposé quand Docker est absent) |

L'application Axora elle-même n'a jamais eu besoin de Docker : le runtime FastAPI/CLI fonctionne avec n'importe quelle `DATABASE_URL` (doc 1.0). Ce qui manquait était un **parcours d'installation automatisé** sans conteneur.

---

## 2. Périmètre

### Inclus

- Nouvelle commande `axora install --native` (Windows, Linux, macOS non conteneurisés).
- Détection des prérequis natifs : Python ≥ 3.12, `pip`, `venv`, espace disque, droits d'écriture.
- Création d'un environnement virtuel Python isolé dans le dossier d'état.
- Installation des dépendances (`requirements.txt`) dans ce venv, avec consignation des versions (`pip freeze`).
- Génération d'une configuration privée `axora-native.env` : `DATABASE_URL` SQLite, `SEMANTIC_MODEL_PATH` absolu, `LLM_PROVIDER=mock` par défaut.
- Application du schéma depuis le manifeste sémantique via `DynamicSchemaMigrator` (réutilisation du code du profil démo).
- Seed de démonstration **opt-in** (`--seed`), base neuve uniquement.
- Configuration LLM post-installation réutilisant `llm_setup.py` (aucun redémarrage nécessaire : l'utilisateur lance l'API lui-même).
- Scripts de lancement générés dans le dossier d'état : API (`axora-api`), chat CLI (`axora-chat`), formes `.cmd`/`.ps1` sous Windows et `.sh` sous Unix.
- État d'installation `native-install.json` : étapes, reprise idempotente, aucune secret.
- `install --check` / `--plan` affichent la faisabilité du profil natif en plus du profil Docker.

### Non inclus (lots ultérieurs)

- Service/démon géré (démarrage automatique, `start`/`stop`/`status` persistants, service Windows).
- PostgreSQL local ou autre SGBD externe en profil natif.
- Base de données native chiffrée (SQLCipher) ou sauvegarde intégrée.
- Packaging de Axora en wheel/installable (le code source reste requis : `PYTHONPATH=src`).
- Interface web de consentement.
- macOS : implémenté au même titre que Windows/Linux dès que les chemins génériques sont en place, mais **non annoncé** tant qu'aucun test d'installation réel n'a été mené sur cette plateforme (règle du Jalon 7 : on n'annonce que ce qui est testé).

---

## 3. Architecture

```text
dossier d'état (ex. %LOCALAPPDATA%\axora\installations\native-<instance>\)
├── axora-native.env          # configuration privée (DATABASE_URL SQLite, LLM…)
├── axora-native-install.json # état d'installation, aucune secret
├── axora.db                  # base SQLite (créée au premier accès)
├── requirements-freeze.txt   # versions exactes installées dans le venv
├── venv/                     # environnement Python isolé
├── axora-api.cmd / .ps1 / .sh
└── axora-chat.cmd / .ps1 / .sh

src/axora/setup/
├── private_files.py          # + support Windows (ACL / profil utilisateur)
├── native_install.py         # orchestrateur du profil natif (nouveau)
└── llm_setup.py              # réutilisé tel quel

src/axora/extensions/environment/
├── detector.py               # + RAM Windows, chemins d'état multi-OS
├── planner.py                # + actions du profil natif
└── report.py                 # checks adaptés au profil demandé
```

### Choix structurants

**Dossier d'état par OS.** `_default_state_dir()` devient :

- Windows : `%LOCALAPPDATA%\axora\installations` (repli `%USERPROFILE%\.axora\installations`)
- Linux/macOS : `~/.config/axora/installations` (inchangé)

Le dossier est **par utilisateur par construction** sous Windows : c'est la barrière d'isolation principale. La protection POSIX (0700/0600) reste obligatoire sur Unix ; sur Windows, `private_files.py` applique une stratégie dédiée (voir §4.2).

**Python et dépendances.** L'installateur tourne déjà sous un Python ≥ 3.12 (prérequis de `axora.cli`). Le venv est créé avec l'interpréteur courant (`sys.executable`), garantissant la même version. `pip install -r requirements.txt` s'exécute dans le venv ; les versions sont figées dans `requirements-freeze.txt` pour la reproductibilité et le support.

**Code source requis.** Axora n'est pas un paquet installable : le venv fournit les *dépendances*, le code reste dans le dépôt (`PYTHONPATH=<racine>/src` injecté par les scripts de lancement). Le `SEMANTIC_MODEL_PATH` du `.env` pointe vers le manifeste absolu du dépôt.

**SQLite.** `DATABASE_URL=sqlite+aiosqlite:///<chemin absolu>/axora.db`. Le connecteur `SqliteConnector` (Jalon 1) et le `GUID` multi-dialecte de `dynamic_models.py` rendent la couche données compatible ; la migration applique `CREATE TABLE` via SQLAlchemy (portable) et les `ALTER TABLE … ADD COLUMN` avec identifiants entre guillemets doubles — syntaxe commune SQLite/PostgreSQL. Toute incompatibilité découverte pendant le test réel sera documentée ici.

**Lancement manuel.** Les scripts générés encapsulent : activation du venv, `PYTHONPATH`, chargement du `.env` (via `pydantic-settings`, déjà supporté), puis `uvicorn axora.main:app` ou `python -m axora.cli chat`. Aucun process Axora n'est laissé tourner par l'installateur — il se contente de vérifier l'état.

---

## 4. Spécifications Détaillées

### 4.1 Commande CLI

```text
axora install --native [--yes] [--seed]
               [--api-port PORT] [--state-dir DIR]
               [--llm-provider …] [--llm-model …] [--llm-base-url …]
```

- `--native` entre dans le groupe exclusif existant (`--check` / `--plan` / `--demo`).
- `--plan` et `--check` restent valides seuls : ils rapportent désormais **les deux** faisabilités (profil Docker et profil natif) sans exécution.
- `--api-port` (défaut 8000) est vérifié libre avant écriture de la config.
- `--instance` n'est pas requis en v1 : une seule installation native par dossier d'état ; `--state-dir` permet des installations parallèles.

### 4.2 Fichiers privés sous Windows

`private_files.py` devient multi-plateforme :

| Comportement | POSIX | Windows |
|---|---|---|
| `ensure_private_dir` | `mkdir(mode=0700)` + refus si `mode & 0o077` | Vérifie que le chemin est sous le profil utilisateur (`%LOCALAPPDATA%`, `%USERPROFILE%`) ; applique `icacls <dir> /inheritance:r /grant:r "%USERNAME%:(OI)(CI)F"` en **best-effort** ; échec → avertissement tracé, pas de blocage (le dossier utilisateur est déjà la barrière) |
| `write_private_file` | `O_EXCL` + `0600` + `os.replace` | Écriture atomique identique (tmp + `os.replace`) ; `os.chmod(0o600)` remplacé par un no-op Windows (l'attribut read-only n'est pas un contrôle d'accès) ; icacls best-effort sur le fichier |
| Vérification `.env` existant | `st_mode & 0o077` | Sous Windows : pas de contrôle de mode ; la confiance repose sur l'emplacement sous le profil utilisateur |

Les secrets ne sont jamais écrits ailleurs que dans `axora-native.env`. Aucun secret n'apparaît dans `axora-native-install.json`, les scripts de lancement ou les logs.

### 4.3 Étapes d'installation (`install_native`)

Chaque étape est idempotente et journalisée dans l'état ; une relance reprend où elle s'était arrêtée.

1. **`check_prereqs`** — Python ≥ 3.12 (`sys.version_info`), `venv`/`ensurepip` disponibles, espace disque minimal (≥ 500 Mo), port API libre, projet Axora trouvé (`compose.yaml` + `Dockerfile` **non requis** : on accepte la racine contenant `src/axora` et `requirements.txt` — nouveau critère `find_axora_source_root`).
2. **`prepare_state_dir`** — dossier d'état + fichiers privés (§4.2).
3. **`create_venv`** — `python -m venv <state>/venv` ; ignoré si `.venv` déjà créé avec le même `sys.executable` (empreinte dans l'état).
4. **`install_dependencies`** — `<venv>/python -m pip install -r requirements.txt` ; timeout configurable ; `pip freeze > requirements-freeze.txt`.
5. **`write_env`** — `axora-native.env` avec `DATABASE_URL=sqlite+aiosqlite:///<state>/axora.db`, `SEMANTIC_MODEL_PATH=<absolu>`, `LLM_PROVIDER=mock`, `API_PORT`, `MAX_AGENT_ITERATIONS=8`.
6. **`apply_schema`** — `DynamicSchemaMigrator` sur la base SQLite ; distinction base neuve/existante ; base existante → diff + approbation explicite (même politique que le profil démo, `approve_existing_schema`).
7. **`seed`** (opt-in) — `seed_database` uniquement si base neuve.
8. **`write_launchers`** — scripts `axora-api` / `axora-chat` aux formats OS.
9. **`llm_config`** — choix fournisseur, saisie `getpass`, test de connectivité, mise à jour du `.env` (pas de redémarrage : rien ne tourne).
10. **`verify`** — revérification schéma post-migration ; rapport final avec chemins et instructions de lancement.

### 4.4 Scripts de lancement générés

Contenu type (chemins réels injectés, aucune donnée secrète — la clé LLM reste dans le `.env` lu par `pydantic-settings`) :

```bat
:: axora-api.cmd (Windows)
@echo off
call "%~dp0venv\Scripts\activate.bat"
set "PYTHONPATH=<racine_repo>\src"
set "AXORA_ENV_FILE=%~dp0axora-native.env"
python -m uvicorn axora.main:app --host 127.0.0.1 --port 8000
```

```powershell
# axora-api.ps1 (Windows)
& "$PSScriptRoot\venv\Scripts\Activate.ps1"
$env:PYTHONPATH = "<racine_repo>\src"
$env:AXORA_ENV_FILE = "$PSScriptRoot\axora-native.env"
python -m uvicorn axora.main:app --host 127.0.0.1 --port 8000
```

```sh
#!/usr/bin/env bash
# axora-api.sh (Unix)
source "$(dirname "$0")/venv/bin/activate"
export PYTHONPATH="<racine_repo>/src"
export AXORA_ENV_FILE="$(dirname "$0")/axora-native.env"
exec python -m uvicorn axora.main:app --host 127.0.0.1 --port 8000
```

⚠️ **Point d'attention :** `config.py` charge `.env` depuis le CWD, pas depuis une variable. Pour que les scripts fonctionnent depuis n'importe quel répertoire, il faut soit (a) ajouter le support de `AXORA_ENV_FILE` dans `Settings.model_config` (`env_file` peut être surchargé par la variable d'environnement `AXORA_ENV_FILE` si on lit `os.environ` à la construction), soit (b) faire `cd` vers le dossier d'état dans les scripts. **Décision : (a)** — `Settings` lira `AXORA_ENV_FILE` en priorité, repli `.env`. C'est un changement minimal et explicite.

`axora-chat` suit le même gabarit avec `python -m axora.cli chat --model-file <SEMANTIC_MODEL_PATH>`.

### 4.5 `--check` / `--plan` enrichis

Le rapport gagne une section « Profil natif » :

- `native_python` : version de l'interpréteur courant (OK si ≥ 3.12) ;
- `native_disk` : espace disque disponible ;
- `native_state_dir` : dossier cible résolvable et accessible en écriture ;
- `native_port` : port API demandé libre ;
- `docker_*` : inchangés, mais rétrogradés de BLOQUÉ à WARNING quand le profil natif est viable — le verdict global devient « compatible (profil natif) » au lieu d'« incompatible ».

`build_install_plan` accepte `profile="native"` et produit les actions du §4.3 au lieu des actions Compose.

### 4.6 Refus explicites maintenus

- Processus conteneurisé → profil natif refusé (inutile : le code tourne déjà isolé ; le mode dev doc 1.0 suffit).
- `install-mysql` inchangé (Docker requis, c'est son objet).
- `--demo` sur Windows reste refusé tel quel (le parcours officiel Windows = WSL2 ou `--native`).

---

## 5. Politique de Consentement (rappel Jalon 7)

| Action | Politique |
|---|---|
| Détection OS/outils/disque | Automatique, lecture seule |
| Création venv + `pip install` | Après plan affiché + confirmation (`--yes` pour non-interactif) |
| Écriture `.env`, `.db`, scripts | Idem — première exécution seulement ; réutilisation ensuite |
| Migration base existante | Diff + approbation explicite obligatoire |
| Seed | Opt-in, base neuve uniquement |
| Clé LLM | `getpass` local, jamais affichée ni journalisée |
| Désinstallation/suppression | Hors périmètre (l'utilisateur supprime le dossier d'état) |

---

## 6. Tests

### Unitaires (`tests/test_native_install.py`)

- Sélection du dossier d'état par OS (patch `platform.system`) ;
- `private_files` : chemin sous profil utilisateur accepté, hors profil refusé, icacls mocké ;
- venv : création ignorée si empreinte identique, réinstall si interpréteur différent ;
- `.env` : contenu généré (DATABASE_URL SQLite correcte, aucun secret en clair hors clé LLM), réécriture refusée si existant non privé ;
- schéma : base neuve → tables créées ; base existante → diff + refus sans approbation ;
- seed : jamais exécuté sur base existante ;
- scripts : contenus générés par OS, chemins corrects, aucun secret ;
- état : reprise après échec simulé à chaque étape, `last_error` sans secret ;
- `--check`/`--plan` : verdict « compatible (profil natif) » quand Docker absent mais Python OK.

### Intégration / réel

- Sur la machine Windows de dev : `install --native --seed --yes` puis lancement `axora-api` → `/health/components` ready, question chat test.
- Idempotence : seconde exécution sans `--yes` → réutilisation, aucun doublon.

---

## 7. Lots d'Implémentation

| Lot | Contenu | État |
|---|---|---|
| A | `private_files` Windows (ACL icacls best-effort + borne profil utilisateur), `detector` RAM Windows (`GlobalMemoryStatusEx`), `default_state_dir()` multi-OS (`%LOCALAPPDATA%` / `~/.config`), `AXORA_ENV_FILE` dans `Settings` | ✅ fait |
| B | `report.py`/`planner.py`/`models.py` : checks `native_*`, `docker_path_ready`/`native_ready`, rétrogradation BLOQUÉ→WARNING des checks Docker quand le natif est viable, verdict « compatible (profils : …) », plan `native_profile` | ✅ fait |
| C | `native_install.py` : orchestrateur complet (§4.3) — venv, pip install + freeze, `.env` SQLite, schéma via `DynamicSchemaMigrator`, seed opt-in, scripts `axora-api`/`axora-chat` (.cmd/.ps1/.sh), état `axora-native-install.json` | ✅ fait |
| D | CLI `--native` + `_configure_native_llm` (pas de redémarrage), `installation_status` expose `docker_path_ready`/`native_ready`, 19 tests `test_native_install.py` | ✅ fait |
| E | Validation réelle Windows + doc 1.0 §6 | ✅ fait — voir ci-dessous |

**Validation réelle (Windows 10, sans Docker) :** `install --native --seed --yes` → venv créé, dépendances installées, 7 tables SQLite appliquées, seed 100 membres, scripts générés dans `%LOCALAPPDATA%\axora\installations\native\`. Lancement de `axora-api.cmd` → `/health/components` = `ready` (api/database/schema/llm), requête `/api/v1/chat` répondue avec données SQLite. Rejeu `install --native` idempotent (réutilisation complète). `install --check` → verdict « compatible (profils : natif) », exit 0.

**Régressions connues hors périmètre :** 9 tests pré-existants échouent sous Windows car ils assertent des modes POSIX (`stat.S_IMODE == 0o600/0o700`) impossibles à reproduire sous `os.name == "nt"` — ils échouaient déjà avant ce chantier (CI Linux uniquement). Le test `test_environment_setup` a été adapté à la nouvelle sémantique bi-profils.

---

## 8. Critères de Sortie

- [x] `install --check` sur Windows sans Docker → verdict compatible via profil natif.
- [x] `install --native --seed` → venv, `.env`, `axora.db` peuplée, scripts générés.
- [x] `axora-api` lance l'API → `/health/components` = ready (api/database/schema/llm).
- [x] `axora-chat`/API chat répond via le provider configuré (mock par défaut — réponse réelle vérifiée via `/api/v1/chat`).
- [x] Rejeu de `install --native` idempotent ; aucune suppression de données.
- [x] Suite de tests verte sur la zone touchée ; doc 1.0 §6 complétée.
- [ ] Tests d'installation réels Linux/macOS (le code est générique ; non encore exécuté sur ces OS).
- [ ] Annonce macOS uniquement après test réel (règle Jalon 7).
