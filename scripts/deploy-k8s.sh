#!/usr/bin/env bash
# =============================================================================
# Axora — déploiement Kubernetes
#
# Usage :   ./scripts/deploy-k8s.sh [--tag <image-tag>] [--skip-build]
#
# Étapes :
#   1. Vérifie kubectl + accès cluster
#   2. Build & push de l'image axora (sauf --skip-build)
#   3. Génère deploy/k8s/secret.yaml (gitignoré) avec secrets aléatoires
#   4. Applique les manifests (kustomize)
#   5. Attend que le déploiement soit ready
#
# Variables d'environnement optionnelles lues AVANT lancement :
#   AXORA_IMAGE        image cible (défaut axora:latest — kind/minikube OK)
#   AXORA_REGISTRY     registry pour le push (ex. ghcr.io/votreorg)
#   ADMIN_EMAILS       emails promus admin (backoffice)
#   LLM_PROVIDER       groq|nvidia|gemini|openai|openai-compatible|ollama|mock
#   LLM_API_KEY        clé LLM (optionnel si mock)
#   LLM_MODEL          modèle LLM
#   OAUTH_BASE_URL     URL publique (https://axora.mg) — requis pour OAuth
#   OAUTH_GOOGLE_CLIENT_ID / OAUTH_GOOGLE_CLIENT_SECRET
#   INGRESS_HOST       host de l'ingress (défaut axora.example.com)
# =============================================================================
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"
K8S_DIR="deploy/k8s"
NAMESPACE="axora"
IMAGE="${AXORA_IMAGE:-axora:latest}"
TAG="${TAG:-latest}"
SKIP_BUILD=false

while [[ $# -gt 0 ]]; do
  case "$1" in
    --tag)        TAG="$2"; shift 2 ;;
    --skip-build) SKIP_BUILD=true; shift ;;
    -h|--help)    sed -n '2,26p' "$0"; exit 0 ;;
    *) echo "Option inconnue : $1" >&2; exit 1 ;;
  esac
done

say()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[!]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[x]\033[0m %s\n' "$*" >&2; exit 1; }

# ---------- 1. Prérequis ----------
say "Vérification kubectl"
command -v kubectl >/dev/null 2>&1 || die "kubectl non installé : https://kubernetes.io/docs/tasks/tools/"
kubectl cluster-info >/dev/null 2>&1 || die "Cluster inaccessible — kubeconfig valide ?"
command -v kustomize >/dev/null 2>&1 || command -v kubectl >/dev/null 2>&1 || die "kustomize/kubectl manquant"

# ---------- 2. Image ----------
if ! $SKIP_BUILD; then
  if command -v docker >/dev/null 2>&1; then
    say "Build de l'image ${IMAGE}:${TAG}"
    docker build -t "${IMAGE}:${TAG}" .
    if [[ -n "${AXORA_REGISTRY:-}" ]]; then
      REMOTE="${AXORA_REGISTRY}/axora:${TAG}"
      say "Push vers ${REMOTE}"
      docker tag "${IMAGE}:${TAG}" "$REMOTE"
      docker push "$REMOTE"
      IMAGE="$REMOTE"
      # Retirer le tag local du manifest via kustomize
      cat > "$K8S_DIR/kustomization.yaml" <<EOF
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
namespace: $NAMESPACE
resources:
  - namespace.yaml
  - configmap.yaml
  - pvc.yaml
  - postgres.yaml
  - deployment.yaml
  - service.yaml
  - ingress.yaml
images:
  - name: axora
    newName: ${REMOTE%:*}
    newTag: "${TAG}"
EOF
    else
      # Cluster local (kind/minikube) : charger l'image dans le cluster
      if command -v kind >/dev/null 2>&1; then
        say "Chargement de l'image dans kind"
        kind load docker-image "${IMAGE}:${TAG}" --name "${KIND_CLUSTER:-axora}"
      elif command -v minikube >/dev/null 2>&1; then
        say "Chargement de l'image dans minikube"
        minikube image load "${IMAGE}:${TAG}"
      else
        warn "Ni registry ni kind/minikube détecté — le pod risque de ne pas trouver axora:${TAG}."
        warn "Utilisez AXORA_REGISTRY=<votre-registry> ou --skip-build avec une image existante."
      fi
    fi
  else
    die "Docker requis pour builder l'image (ou --skip-build avec une image déjà poussée)."
  fi
fi

# Injecter l'image dans le deployment si différente de axora:latest
if [[ "$IMAGE" != "axora:latest" && -z "${AXORA_REGISTRY:-}" ]]; then
  sed -i "s|image: axora:latest|image: ${IMAGE}|" "$K8S_DIR/deployment.yaml"
fi

# ---------- 3. Secrets ----------
say "Génération de $K8S_DIR/secret.yaml"
gen_secret() { python3 -c 'import secrets; print(secrets.token_hex(32))' 2>/dev/null || openssl rand -hex 32; }

cat > "$K8S_DIR/secret.yaml" <<EOF
apiVersion: v1
kind: Secret
metadata:
  name: axora-secrets
  namespace: $NAMESPACE
  labels:
    app.kubernetes.io/name: axora
type: Opaque
stringData:
  AUTH_SECRET_KEY: "$(gen_secret)"
EOF

[[ -n "${LLM_API_KEY:-}" ]]    && echo "  LLM_API_KEY: \"${LLM_API_KEY}\"" >> "$K8S_DIR/secret.yaml"
[[ -n "${OAUTH_GOOGLE_CLIENT_SECRET:-}" ]] && echo "  OAUTH_GOOGLE_CLIENT_SECRET: \"${OAUTH_GOOGLE_CLIENT_SECRET}\"" >> "$K8S_DIR/secret.yaml"
[[ -n "${DATABASE_URL:-}" ]]    && echo "  DATABASE_URL: \"${DATABASE_URL}\"" >> "$K8S_DIR/secret.yaml"
[[ -n "${FILE_S3_ACCESS_KEY:-}" ]] && echo "  FILE_S3_ACCESS_KEY: \"${FILE_S3_ACCESS_KEY}\"" >> "$K8S_DIR/secret.yaml"
[[ -n "${FILE_S3_SECRET_KEY:-}" ]] && echo "  FILE_S3_SECRET_KEY: \"${FILE_S3_SECRET_KEY}\"" >> "$K8S_DIR/secret.yaml"

# Control plane PostgreSQL (postgres.yaml) — credentials + URL complète.
# CONTROL_PLANE_DATABASE_URL fourni = Postgres externe ; sinon le service
# axora-postgres du namespace est utilisé (base axora_control).
POSTGRES_USER="${POSTGRES_USER:-axora}"
POSTGRES_PASSWORD="${POSTGRES_PASSWORD:-$(gen_secret)}"
echo "  POSTGRES_USER: \"${POSTGRES_USER}\"" >> "$K8S_DIR/secret.yaml"
echo "  POSTGRES_PASSWORD: \"${POSTGRES_PASSWORD}\"" >> "$K8S_DIR/secret.yaml"
CONTROL_PLANE_PG_URL="${CONTROL_PLANE_DATABASE_URL:-postgresql+psycopg://${POSTGRES_USER}:${POSTGRES_PASSWORD}@axora-postgres:5432/axora_control}"
echo "  CONTROL_PLANE_DATABASE_URL: \"${CONTROL_PLANE_PG_URL}\"" >> "$K8S_DIR/secret.yaml"

# ConfigMap : injecter les variables non sensibles optionnelles
python3 - "$K8S_DIR/configmap.yaml" <<'PYEOF'
import sys, re, os
path = sys.argv[1]
s = open(path).read()
optional = {
    "LLM_PROVIDER": os.environ.get("LLM_PROVIDER"),
    "LLM_MODEL": os.environ.get("LLM_MODEL"),
    "ADMIN_EMAILS": os.environ.get("ADMIN_EMAILS"),
    "OAUTH_BASE_URL": os.environ.get("OAUTH_BASE_URL"),
    "OAUTH_GOOGLE_CLIENT_ID": os.environ.get("OAUTH_GOOGLE_CLIENT_ID"),
    "FILE_STORAGE_PROVIDER": os.environ.get("FILE_STORAGE_PROVIDER"),
}
insert = ""
for k, v in optional.items():
    if v:
        insert += f'  {k}: "{v}"\n'
if insert:
    s = s.replace('data:\n', 'data:\n' + insert, 1)
    open(path, "w").write(s)
PYEOF

# Ingress host
if [[ -n "${INGRESS_HOST:-}" ]]; then
  sed -i "s|axora.example.com|${INGRESS_HOST}|g" "$K8S_DIR/ingress.yaml"
fi

# ---------- 4. Apply ----------
say "Application des manifests"
if kubectl kustomize "$K8S_DIR" >/dev/null 2>&1; then
  kubectl apply -k "$K8S_DIR"
else
  kubectl apply -f "$K8S_DIR/namespace.yaml"
  for f in configmap.yaml pvc.yaml postgres.yaml deployment.yaml service.yaml ingress.yaml secret.yaml; do
    kubectl apply -f "$K8S_DIR/$f"
  done
fi

# ---------- 5. Wait ready ----------
say "Attente que axora-api soit ready"
kubectl -n "$NAMESPACE" rollout status deploy/axora-api --timeout=300s || {
  warn "Timeout — logs : kubectl -n $NAMESPACE logs deploy/axora-api"
  exit 1
}

cat <<EOF

────────────────────────────────────────────────────────────
 Axora déployé sur Kubernetes (namespace: $NAMESPACE)
────────────────────────────────────────────────────────────
 Pods     : kubectl -n $NAMESPACE get pods
 Logs     : kubectl -n $NAMESPACE logs -f deploy/axora-api
 Port-fwd : kubectl -n $NAMESPACE port-forward svc/axora-api 8000:80
 Ingress  : ${INGRESS_HOST:-axora.example.com} (adapter host + TLS)

 Rappels :
 - replicas: 1 obligatoire (tenant DBs SQLite sur PVC ReadWriteOnce ;
   control plane = PostgreSQL via postgres.yaml)
 - Control DB : PostgreSQL axora-postgres / base axora_control —
   backup : kubectl -n $NAMESPACE exec deploy/axora-postgres -- \
     pg_dump -U axora axora_control > control-$(date +%F).sql
 - Données tenant : PVC axora-data — backup via snapshot/velero
 - Admin  : ajouter ADMIN_EMAILS=... dans configmap.yaml puis
            kubectl -n $NAMESPACE rollout restart deploy/axora-api
────────────────────────────────────────────────────────────
EOF
