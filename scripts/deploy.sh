#!/usr/bin/env bash
# Deploy or update the MCP server with kubectl, without Portainer.
# Run on a machine with kubectl access to the cluster, inside a clone of this repository:
#
#   ./scripts/deploy.sh v0.2.0                     # pinned release (public-facing cluster, e.g. hereisyourapp)
#   ./scripts/deploy.sh main                       # latest main (internal tools cluster, e.g. core)
#   ./scripts/deploy.sh v0.2.0 --networkpolicy     # also apply deploy/k8s/networkpolicy.yaml
#
# Manifests are read straight from the fetched Git ref (git show <ref>:<file>), so the
# working copy is never checked out or modified, and no separate `git pull` is needed.
set -euo pipefail

VERSION="${1:-}"
if [[ -z "$VERSION" || "$VERSION" == -* ]]; then
  echo "usage: $0 <vX.Y.Z|main> [--networkpolicy]" >&2
  exit 1
fi
shift
NETPOL=false
for arg in "$@"; do
  case "$arg" in
    --networkpolicy) NETPOL=true ;;
    *) echo "unknown option: $arg" >&2; exit 1 ;;
  esac
done

REPO_IMAGE="ghcr.io/js-csco/isovalent-enterprise-mcp"
NS="mcp"
cd "$(git rev-parse --show-toplevel)"

echo "==> Fetching from GitHub"
git fetch --quiet --tags --force origin
if [[ "$VERSION" == "main" ]]; then
  git fetch --quiet origin main
  REF="origin/main"
else
  REF="refs/tags/$VERSION"
  if ! git rev-parse --verify --quiet "$REF" >/dev/null; then
    echo "Release $VERSION not found. Available releases:" >&2
    git tag --list 'v*' --sort=-version:refname | head -10 >&2
    exit 1
  fi
fi
echo "    deploying $VERSION ($(git rev-parse --short "$REF"))"

manifest() { git show "$REF:deploy/k8s/$1"; }

kubectl get namespace "$NS" >/dev/null 2>&1 || kubectl create namespace "$NS"

echo "==> Applying RBAC and deployment"
manifest rbac.yaml | kubectl apply -f -
# The manifest references :main; pin the image to the requested release.
manifest deployment.yaml | sed "s#${REPO_IMAGE}:main#${REPO_IMAGE}:${VERSION}#" | kubectl apply -f -
if $NETPOL; then
  echo "==> Applying network policy"
  manifest networkpolicy.yaml | kubectl apply -f -
fi

if [[ "$VERSION" == "main" ]]; then
  # Same tag (:main), new content: restart so the pod pulls the latest image.
  kubectl -n "$NS" rollout restart deployment/isovalent-mcp
fi
echo "==> Waiting for the rollout"
kubectl -n "$NS" rollout status deployment/isovalent-mcp --timeout=180s

echo "==> Checks"
kubectl -n "$NS" get secret isovalent-mcp-tokens >/dev/null 2>&1 \
  || echo "    WARNING: Secret $NS/isovalent-mcp-tokens missing: authentication is OFF"
kubectl -n "$NS" get configmap hubble-ca-cert >/dev/null 2>&1 \
  || kubectl -n kube-system get configmap hubble-ca-cert >/dev/null 2>&1 \
  || echo "    WARNING: no hubble-ca-cert ConfigMap: Timescape (TLS) will not be reachable"
kubectl -n "$NS" get configmap isovalent-mcp-settings >/dev/null 2>&1 \
  || echo "    NOTE: no ConfigMap $NS/isovalent-mcp-settings (e.g. CLUSTER_NAME) - optional"
kubectl -n "$NS" get pods -l app.kubernetes.io/name=isovalent-mcp -o wide
echo "==> Done. Check: curl http://<node-ip>:30810/healthz"
