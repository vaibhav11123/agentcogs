#!/usr/bin/env bash
# Push local deploy credentials into GitHub Actions secrets (values never echoed).
# Usage: ./scripts/sync_deploy_secrets.sh
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

ENV_FILE="${DEPLOY_ENV_FILE:-.env.deploy.local}"
if [[ ! -f "$ENV_FILE" ]]; then
  echo "missing $ENV_FILE — copy from .env.deploy.local.example and add fresh tokens"
  exit 1
fi

set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a

set_secret() {
  local name="$1"
  local value="${2:-}"
  if [[ -z "$value" ]]; then
    echo "skip $name (empty)"
    return 0
  fi
  if [[ ${#value} -eq 36 && "$name" == RAILWAY_* ]]; then
    echo "refuse $name: 36-char value looks like a project UUID, not a Railway token"
    return 1
  fi
  printf '%s' "$value" | gh secret set "$name"
  echo "set $name (${#value} chars)"
}

# Prefer project deploy token for Actions; fall back to account token under the same name.
railway="${RAILWAY_TOKEN:-${RAILWAY_API_TOKEN:-}}"
set_secret RAILWAY_TOKEN "$railway" || true
set_secret VERCEL_TOKEN "${VERCEL_TOKEN:-}" || true

if [[ -f dashboard/.vercel/project.json ]]; then
  org=$(python3 -c 'import json; print(json.load(open("dashboard/.vercel/project.json"))["orgId"])')
  proj=$(python3 -c 'import json; print(json.load(open("dashboard/.vercel/project.json"))["projectId"])')
  printf '%s' "$org" | gh secret set VERCEL_ORG_ID
  printf '%s' "$proj" | gh secret set VERCEL_PROJECT_ID
  echo "set VERCEL_ORG_ID / VERCEL_PROJECT_ID from dashboard/.vercel/project.json"
fi

echo "done. Confirm with: gh secret list"
gh secret list
