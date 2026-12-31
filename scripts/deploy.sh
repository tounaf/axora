#!/usr/bin/env bash
# =============================================================================
# Axora — script de déploiement SaaS
#
# Usage :   ./scripts/deploy.sh [--update] [--port 8000]
#
# Ce que fait le script :
#   1. Vérifie Docker + Compose
#   2. Génère .env avec secrets aléatoires (premier lancement)
#   3. Crée le volume de données ./data
#   4. Build + démarre api + postgres via compose.yaml + compose.saas.yaml
#   5. Attend le healthcheck et affiche le récapitulatif
#
# Données persistées dans ./data (bind mount) — sauvegarde = copier ce dossier.
# =============================================================================
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

COMPOSE_FILES=(-f compose.yaml -f compose.saas.yaml)
DATA_DIR="${AXORA_DATA_DIR:-./data}"
ENV_FILE=".env"
API_PORT="${API_PORT:-8000}"
DO_UPDATE=false

while [[ $# -gt 0 ]]; do
  case "$1" in
    --update)   DO_UPDATE=true; shift ;;
    --port)     API_PORT="$2"; shift 2 ;;
    -h|--help)  sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "Option inconnue : $1" >&2; exit 1 ;;
  esac
done

say()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[!]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[x]\033[0m %s\n' "$*" >&2; exit 1; }

# ---------- 1. Prérequis ----------
say "Vérification des prérequis"
command -v docker >/dev/null 2>&1 || die "Docker non installé : https://docs.docker.com/engine/install/"
docker compose version >/dev/null 2>&1 || die "Plugin Docker Compose manquant : https://docs.docker.com/compose/install/"
docker info >/dev/null 2>&1 || die "Daemon Docker inaccessible — lancer 'sudo usermod -aG docker $USER' puis reconnecter, ou sudo."

# ---------- 2. .env ----------
if [[ ! -f "$ENV_FILE" ]]; then
  say "Génération de $ENV_FILE"
  cp .env.example "$ENV_FILE"

  gen_secret() { python3 -c 'import secrets; print(secrets.token_hex(32))' 2>/dev/null || openssl rand -hex 32; }

  # Secrets obligatoires
  sed -i "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=$(gen_secret)|" "$ENV_FILE"
  if ! grep -q "^AUTH_SECRET_KEY=." "$ENV_FILE"; then
    echo "AUTH_SECRET_KEY=$(gen_secret)" >> "$ENV_FILE"
  fi

  # Mode SaaS + port API
  grep -q "^AUTH_REQUIRED=" "$ENV_FILE" && sed -i "s|^AUTH_REQUIRED=.*|AUTH_REQUIRED=true|" "$ENV_FILE" || echo "AUTH_REQUIRED=true" >> "$ENV_FILE"
  grep -q "^API_PORT=" "$ENV_FILE" && sed -i "s|^API_PORT=.*|API_PORT=$API_PORT|" "$ENV_FILE" || echo "API_PORT=$API_PORT" >> "$ENV_FILE"

  warn ".env créé — à personnaliser :"
  warn "  • ADMIN_EMAILS=vous@domaine.com  (backoffice / rôle admin)"
  warn "  • LLM_PROVIDER + LLM_API_KEY     (sinon mode mock/dégradé)"
  warn "  • OAUTH_GOOGLE_CLIENT_ID/SECRET + OAUTH_BASE_URL=https://votre-domaine"
else
  say "$ENV_FILE existe déjà — conservé"
fi

# ---------- 3. Volume de données ----------
mkdir -p "$DATA_DIR"
say "Données persistées dans $(cd "$DATA_DIR" && pwd)"

# ---------- 4. Build & démarrage ----------
if $DO_UPDATE; then
  say "Mise à jour : git pull recommandé avant — rebuild des images"
fi
say "Build + démarrage (api + postgres)"
docker compose "${COMPOSE_FILES[@]}" up -d --build

# ---------- 5. Healthcheck ----------
say "Attente du healthcheck API (peut prendre ~1 min au premier build)"
for i in $(seq 1 60); do
  if curl -sf "http://127.0.0.1:$API_PORT/health/ready" >/dev/null 2>&1; then
    say "Axora est UP ✅"
    break
  fi
  if [[ $i -eq 60 ]]; then
    warn "Healthcheck non répondu après 60s — voir : docker compose ${COMPOSE_FILES[*]} logs api"
    exit 1
  fi
  sleep 2
done

cat <<EOF

────────────────────────────────────────────────────────────
 Axora SaaS déployé
────────────────────────────────────────────────────────────
 URL          : http://$(hostname -I 2>/dev/null | awk '{print $1}' || echo localhost):$API_PORT
 Health       : http://127.0.0.1:$API_PORT/health/ready
 Données      : $(cd "$DATA_DIR" && pwd)  ← tenant.db + manifest (backup = ce dossier)
 Control DB   : PostgreSQL axora_control (service db / volume axora-postgres-data)

 Prochaines étapes :
 1. Connecte-toi avec un compte dont l'email est dans ADMIN_EMAILS
    (éditer .env puis : docker compose ${COMPOSE_FILES[*]} up -d)
 2. Pour HTTPS : reverse proxy nginx/caddy devant le port $API_PORT,
    puis OAUTH_BASE_URL=https://ton-domaine dans .env.
 3. Backup : ./scripts/backup.sh  (pg_dump control plane + tar des tenant.db)

 Commandes utiles :
   Logs   : docker compose ${COMPOSE_FILES[*]} logs -f api
   Stop   : docker compose ${COMPOSE_FILES[*]} down
   DB     : docker compose ${COMPOSE_FILES[*]} exec db sh -c 'psql -U "\$POSTGRES_USER" -d axora_control'
   Update : git pull && $0 --update
────────────────────────────────────────────────────────────
EOF
