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

# Optional off-server replication (recommended for production: S3, R2, B2, or rclone remote)
if [ -n "${OFFSITE_S3_URI:-}" ] && command -v aws >/dev/null 2>&1; then
  echo "[backup] Copying dump + sha256 to ${OFFSITE_S3_URI}..."
  aws s3 cp "${OUT_FILE}" "${OFFSITE_S3_URI}/" --only-show-errors
  aws s3 cp "${OUT_FILE}.sha256" "${OFFSITE_S3_URI}/" --only-show-errors
elif [ -n "${OFFSITE_RCLONE_REMOTE:-}" ] && command -v rclone >/dev/null 2>&1; then
  echo "[backup] Copying dump + sha256 to ${OFFSITE_RCLONE_REMOTE}..."
  rclone copy "${OUT_FILE}" "${OFFSITE_RCLONE_REMOTE}"
  rclone copy "${OUT_FILE}.sha256" "${OFFSITE_RCLONE_REMOTE}"
else
  echo "[backup] Local backup stored. Configure OFFSITE_S3_URI or host cron rsync/aws s3 cp (see DEPLOY.md) to replicate off-server."
fi

# Prune local backups older than retention window
find "${BACKUP_DIR}" -type f \( -name "*.dump" -o -name "*.dump.sha256" \) -mtime "+${RETENTION_DAYS}" -delete

echo "[backup] Completed: ${OUT_FILE} ($(wc -c < "${OUT_FILE}") bytes)"
