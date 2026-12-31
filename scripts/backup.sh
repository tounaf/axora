#!/usr/bin/env bash
# =============================================================================
# Axora — sauvegarde
#
# Usage :   ./scripts/backup.sh [--out DIR] [--keep DAYS]
#
# Produit dans --out (défaut ./backups) un dossier daté :
#   control-<ts>.dump    → pg_dump -Fc du control plane (PostgreSQL)
#                        → ou control-<ts>.db si CONTROL_PLANE_DATABASE_URL=sqlite
#   tenant-<ts>.tar.gz   → data/orgs/** (tenant.db, manifest.yaml, files/)
#   BACKUP_INFO.txt      → date, git sha, contenu
#
# Sources de config (dans l'ordre) : variables d'env → .env
#   CONTROL_PLANE_DATABASE_URL   ex. postgresql://user:pass@host:5432/axora_control
#   PG_CONTAINER                  conteneur docker postgres (auto-détecté sinon)
#   DATA_DIR                      défaut ./data
# =============================================================================
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

OUT_DIR="./backups"
KEEP_DAYS=14
while [[ $# -gt 0 ]]; do
  case "$1" in
    --out)  OUT_DIR="$2"; shift 2 ;;
    --keep) KEEP_DAYS="$2"; shift 2 ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    *) echo "Option inconnue : $1" >&2; exit 1 ;;
  esac
done

say()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[!]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[x]\033[0m %s\n' "$*" >&2; exit 1; }

# ---------- Config ----------
if [[ -f .env ]]; then
  # shellcheck disable=SC2046
  set -a; source <(grep -E '^(CONTROL_PLANE_DATABASE_URL|PG_CONTAINER|DATA_DIR)=' .env); set +a
fi
DATA_DIR="${DATA_DIR:-./data}"
TS="$(date +%Y%m%d-%H%M%S)"
DEST="$OUT_DIR/axora-$TS"
mkdir -p "$DEST"

# ---------- 1. Control plane ----------
DB_URL="${CONTROL_PLANE_DATABASE_URL:-}"
if [[ -z "$DB_URL" ]]; then
  warn "CONTROL_PLANE_DATABASE_URL non défini — control plane non sauvegardé"
elif [[ "$DB_URL" == sqlite* ]]; then
  # Fallback SQLite : copie simple du fichier
  SQLITE_PATH="$(echo "$DB_URL" | sed -E 's|sqlite\+aiosqlite:///||; s|sqlite:///||')"
  [[ "$SQLITE_PATH" != /* ]] && SQLITE_PATH="$REPO_ROOT/$SQLITE_PATH"
  [[ -f "$SQLITE_PATH" ]] && cp "$SQLITE_PATH" "$DEST/control-$TS.db" \
    && say "Control plane (SQLite) copié : $SQLITE_PATH" \
    || warn "Fichier SQLite introuvable : $SQLITE_PATH"
else
  # PostgreSQL : parser l'URL postgresql://user:pass@host:port/db
  PG_URL="$(echo "$DB_URL" | sed -E 's|^postgresql\+psycopg://|postgresql://|; s|^postgresql\+asyncpg://|postgresql://|')"
  PG_USER="$(echo "$PG_URL" | sed -E 's|.*//([^:/@]+).*|\1|')"
  PG_DB="$(echo "$PG_URL" | sed -E 's|.*/([^/?]+).*|\1|')"
  PG_HOST="$(echo "$PG_URL" | sed -E 's|.*@([^:/]+).*|\1|')"
  case "$PG_HOST" in
    localhost|127.0.0.1|::1)
      # Instance locale : préférer docker exec (pas de mot de passe réseau).
      # On teste chaque conteneur postgres jusqu'à trouver celui qui
      # répond pour ce user+db (évite axora_litellm_db, autre projet…).
      CONTAINER=""
      CANDIDATES="${PG_CONTAINER:-$(docker ps --format '{{.Names}} {{.Image}}' 2>/dev/null | grep -i postgres | awk '{print $1}')}"
      for c in $CANDIDATES; do
        if docker exec "$c" psql -U "$PG_USER" -d "$PG_DB" -tAc 'select 1' >/dev/null 2>&1; then
          CONTAINER="$c"; break
        fi
      done
      if [[ -n "$CONTAINER" ]]; then
        say "pg_dump via conteneur $CONTAINER"
        docker exec "$CONTAINER" pg_dump -U "$PG_USER" -d "$PG_DB" -Fc > "$DEST/control-$TS.dump"
      elif command -v pg_dump >/dev/null 2>&1; then
        PG_PASS="$(echo "$PG_URL" | sed -E 's|.*//[^:]+:([^@]+)@.*|\1|')"
        say "pg_dump local ($PG_HOST)"
        PGPASSWORD="$PG_PASS" pg_dump -h "$PG_HOST" -U "$PG_USER" -d "$PG_DB" -Fc > "$DEST/control-$TS.dump"
      else
        warn "pg_dump indisponible et conteneur docker non détecté — control plane non sauvegardé"
      fi ;;
    *)
      if command -v pg_dump >/dev/null 2>&1; then
        PG_PASS="$(echo "$PG_URL" | sed -E 's|.*//[^:]+:([^@]+)@.*|\1|')"
        PG_PORT="$(echo "$PG_URL" | sed -E 's|.*@[^:/]+:([0-9]+)/.*|\1|; t; s|.*|5432|')"
        say "pg_dump distant ($PG_HOST:$PG_PORT)"
        PGPASSWORD="$PG_PASS" pg_dump -h "$PG_HOST" -p "$PG_PORT" -U "$PG_USER" -d "$PG_DB" -Fc > "$DEST/control-$TS.dump"
      else
        warn "pg_dump non installé — control plane non sauvegardé"
      fi ;;
  esac
fi

# ---------- 2. Tenant DBs ----------
if [[ -d "$DATA_DIR/orgs" ]]; then
  say "Archivage des tenant.db ($DATA_DIR/orgs)"
  tar czf "$DEST/tenant-$TS.tar.gz" -C "$DATA_DIR" orgs
else
  warn "Pas de $DATA_DIR/orgs — aucune donnée tenant à archiver"
fi

# ---------- 3. Manifest ----------
GIT_SHA="$(git rev-parse --short HEAD 2>/dev/null || echo unknown)"
cat > "$DEST/BACKUP_INFO.txt" <<EOF
Axora backup — $TS
Git   : $GIT_SHA
DB URL: ${DB_URL:-non défini}
Contenu:
$(ls -lh "$DEST" | awk 'NR>1 {print "  " $NF " (" $5 ")"}')
EOF

# ---------- 4. Rétention ----------
if [[ "$KEEP_DAYS" -gt 0 ]]; then
  find "$OUT_DIR" -maxdepth 1 -type d -name 'axora-*' -mtime "+$KEEP_DAYS" -exec rm -rf {} + 2>/dev/null || true
fi

say "Backup terminé → $DEST"
ls -lh "$DEST"
