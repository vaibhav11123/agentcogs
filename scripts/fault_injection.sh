#!/usr/bin/env bash
# One command: disposable Postgres database, private Redis, real API, two kills.
# No Docker and no model provider. The database is dropped on exit.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ADMIN_URL="${ADMIN_DATABASE_URL:-postgresql://postgres:postgres@127.0.0.1:5432/postgres}"
DB_NAME="fault_injection_$$"

if [[ -n "${DATABASE_URL_BASE:-}" ]]; then
  export DATABASE_URL="${DATABASE_URL_BASE%/}/$DB_NAME"
else
  export DATABASE_URL="$(python3 - "$ADMIN_URL" "$DB_NAME" <<'PY'
import sys
from urllib.parse import urlsplit, urlunsplit

url, name = sys.argv[1], sys.argv[2]
parts = urlsplit(url)
print(urlunsplit((parts.scheme, parts.netloc, "/" + name, parts.query, parts.fragment)))
PY
)"
fi

cleanup() {
  local status=$?
  psql "$ADMIN_URL" -v ON_ERROR_STOP=1 \
    -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '$DB_NAME' AND pid <> pg_backend_pid()" >/dev/null 2>&1 || true
  psql "$ADMIN_URL" -v ON_ERROR_STOP=1 -c "DROP DATABASE IF EXISTS \"$DB_NAME\"" >/dev/null 2>&1 || true
  exit "$status"
}
trap cleanup EXIT

command -v psql >/dev/null || { echo "psql is not on PATH (install postgresql-client)" >&2; exit 1; }
command -v redis-server >/dev/null || { echo "redis-server is not on PATH" >&2; exit 1; }
command -v python3 >/dev/null || { echo "python3 is not on PATH" >&2; exit 1; }

psql "$ADMIN_URL" -v ON_ERROR_STOP=1 -c "CREATE DATABASE \"$DB_NAME\"" >/dev/null
for migration in "$ROOT"/backend/migrations/versions/*.sql; do
  psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f "$migration" >/dev/null
done

cd "$ROOT"
python3 bench/fault_injection.py
