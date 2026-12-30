#!/bin/sh
set -eu

if [ "$#" -lt 1 ]; then
  echo "Usage: $0 <path-to-backup.dump> [target_database]" >&2
  exit 1
fi

DUMP_FILE="$1"
TARGET_DB="${2:-${PGDATABASE:-trading_bot}}"
PGHOST="${PGHOST:-postgres}"
PGPORT="${PGPORT:-5432}"
PGUSER="${PGUSER:-trader}"

if [ ! -f "${DUMP_FILE}" ]; then
  echo "[restore] ERROR: Backup file not found: ${DUMP_FILE}" >&2
  exit 1
fi

if [ -f "${DUMP_FILE}.sha256" ]; then
  echo "[restore] Verifying SHA-256 checksum..."
  sha256sum -c "${DUMP_FILE}.sha256"
fi

echo "[restore] Restoring ${DUMP_FILE} into database ${TARGET_DB}..."
pg_restore \
  --host="${PGHOST}" \
  --port="${PGPORT}" \
  --username="${PGUSER}" \
  --dbname="${TARGET_DB}" \
  --clean \
  --if-exists \
  --no-owner \
  --no-privileges \
  --exit-on-error \
  "${DUMP_FILE}"

TABLE_COUNT="$(psql --host="${PGHOST}" --port="${PGPORT}" --username="${PGUSER}" --dbname="${TARGET_DB}" -tAc "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public';")"
echo "[restore] Restore succeeded into ${TARGET_DB} (public tables: ${TABLE_COUNT})"
