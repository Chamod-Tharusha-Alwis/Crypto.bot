#!/usr/bin/env bash
# Encrypt .env (including CREDENTIALS_MASTER_KEY and JWT_SECRET_KEY) with AES-256 GPG
# for off-server disaster recovery. NEVER commit .env or .env.gpg to Git!
#
# Usage on Ubuntu server:
#   chmod +x deploy/backup/backup_secrets_offsite.sh
#   ./deploy/backup/backup_secrets_offsite.sh /path/to/secure-offsite-staging
# Then copy the resulting .env.<ts>.gpg file to your password manager / encrypted S3 bucket / offline USB,
# and delete the temporary local .gpg file.
set -euo pipefail

ENV_FILE="${ENV_FILE:-.env}"
OUT_DIR="${1:-./backups_secrets_tmp}"
TS="$(date -u +%Y%m%dT%H%M%SZ)"

if [ ! -f "${ENV_FILE}" ]; then
  echo "[secrets-backup] ERROR: ${ENV_FILE} not found." >&2
  exit 1
fi

mkdir -p "${OUT_DIR}"
chmod 700 "${OUT_DIR}"
OUT_GPG="${OUT_DIR}/aegisquant_env_${TS}.gpg"

echo "[secrets-backup] Encrypting ${ENV_FILE} with GPG AES-256 (you will be prompted for a strong passphrase)..."
gpg --symmetric --cipher-algo AES256 --output "${OUT_GPG}" "${ENV_FILE}"
chmod 600 "${OUT_GPG}"
sha256sum "${OUT_GPG}" > "${OUT_GPG}.sha256"

echo "[secrets-backup] Encrypted archive created: ${OUT_GPG}"
echo "[secrets-backup] NEXT STEP: Move ${OUT_GPG} off this server (password manager / private S3 / offline USB), then shred/rm the local copy."
