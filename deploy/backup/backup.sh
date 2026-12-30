#!/bin/sh
set -eu

BACKUP_DIR="${BACKUP_DIR:-/backups}"
RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-14}"
PGHOST="${PGHOST:-postgres}"
PGPORT="${PGPORT:-5432}"
PGUSER="${PGUSER:-trader}"
PGDATABASE="${PGDATABASE:-trading_bot}"

mkdir -p "${BACKUP_DIR}"
TS="$(date -u +%Y%m%dT%H%M%SZ)"
OUT_FILE="${BACKUP_DIR}/${PGDATABASE}_${TS}.dump"
TMP_FILE="${OUT_FILE}.tmp"

echo "[backup] Starting pg_dump for ${PGDATABASE} at ${TS}..."
pg_dump \
  --host="${PGHOST}" \
  --port="${PGPORT}" \
  --username="${PGUSER}" \
  --format=custom \
  --compress=9 \
  --no-owner \
  --no-privileges \
  --file="${TMP_FILE}" \
  "${PGDATABASE}"

mv "${TMP_FILE}" "${OUT_FILE}"
sha256sum "${OUT_FILE}" > "${OUT_FILE}.sha256"
chmod 600 "${OUT_FILE}" "${OUT_FILE}.sha256"

# Prune backups older than retention window
find "${BACKUP_DIR}" -type f \( -name "*.dump" -o -name "*.dump.sha256" \) -mtime "+${RETENTION_DAYS}" -delete

echo "[backup] Completed: ${OUT_FILE} ($(wc -c < "${OUT_FILE}") bytes)"
