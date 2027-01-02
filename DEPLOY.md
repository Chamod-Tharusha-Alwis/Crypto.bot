# AegisQuant Deployment Guide (Ubuntu ARM64 · Binance Futures Demo Only)

> **Safety Reminder:** AegisQuant runs strictly in `TRADING_MODE=paper_demo` against `demo-fapi.binance.com` and `demo-api.binance.com`. Never put real-money API keys in `.env` and never commit `.env` to Git.

---

## 0. Required Environment Variables & Encrypted Off-Server Secret Backup

Ensure `~/aegisquant/.env` keeps your existing `BINANCE_DEMO_API_KEY`, `BINANCE_DEMO_API_SECRET`, `RESEND_API_KEY`, `ALERT_EMAIL_TO`, `POSTGRES_*`, `JWT_SECRET_KEY`, and `ADMIN_*` values.

Add a dedicated 32-byte Fernet encryption key outside the database for per-user encrypted demo keys and 2FA secrets (if not already present):

```bash
# Generate once and append to .env (do NOT print or commit):
python3 -c "import secrets, base64; print('CREDENTIALS_MASTER_KEY=' + base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())" >> ~/aegisquant/.env
```

### Backing Up `.env` and `CREDENTIALS_MASTER_KEY` Off-Server (REQUIRED for Disaster Recovery)
If the server disk fails, database backups alone cannot decrypt per-user keys or 2FA secrets without `CREDENTIALS_MASTER_KEY` and `JWT_SECRET_KEY`. Store an encrypted copy off-server:

```bash
cd ~/aegisquant
chmod +x deploy/backup/backup_secrets_offsite.sh
./deploy/backup/backup_secrets_offsite.sh /tmp/secrets_export
# Download /tmp/secrets_export/aegisquant_env_*.gpg to your password manager / private S3 / offline USB
# Then immediately remove the temporary file on the server:
rm -rf /tmp/secrets_export
```

---

## 1. Mandatory Pre-Deploy PostgreSQL Backup (ALWAYS run before migrating)

```bash
cd ~/aegisquant
POSTGRES_USER=$(grep -E '^POSTGRES_USER=' .env | head -n1 | cut -d= -f2- | tr -d "\"'\r")
POSTGRES_DB=$(grep -E '^POSTGRES_DB=' .env | head -n1 | cut -d= -f2- | tr -d "\"'\r")
mkdir -p ~/backups
TS=$(date -u +%Y%m%dT%H%M%SZ)
docker compose -f docker-compose.prod.yml exec -T postgres \
  pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom --compress=9 --no-owner --no-privileges \
  > ~/backups/aegisquant_${TS}.dump
sha256sum ~/backups/aegisquant_${TS}.dump > ~/backups/aegisquant_${TS}.dump.sha256
chmod 600 ~/backups/aegisquant_${TS}.dump*
ls -lh ~/backups/aegisquant_${TS}.dump*
```

### Daily Off-Server Backup Sync (Recommended Cron on Ubuntu Host)
The `db-backup` container creates daily compressed `pg_dump` files in `~/aegisquant/backups/`. Replicate them off the server daily (pick S3, Cloudflare R2, Backblaze B2, or `rclone`/`rsync`):

```bash
# Example crontab -e entry (runs daily at 03:30 UTC):
30 3 * * * aws s3 sync /home/ubuntu/aegisquant/backups/ s3://YOUR-PRIVATE-BUCKET/aegisquant-backups/ --sse AES256 >> /var/log/aegisquant_offsite.log 2>&1
# Or with rclone:
# 30 3 * * * rclone copy /home/ubuntu/aegisquant/backups/ remote:aegisquant-backups/ >> /var/log/aegisquant_offsite.log 2>&1
```

### Backend-Down External Watchdog Alert (Cron every 2 minutes)
```bash
chmod +x ~/aegisquant/deploy/health_watchdog.sh
# Add to crontab -e:
# */2 * * * * /home/ubuntu/aegisquant/deploy/health_watchdog.sh >> /var/log/aegisquant_watchdog.log 2>&1
```

---

## 2. Pull Code, Build Containers, Migrate Database, and Restart

```bash
cd ~/aegisquant

# 1. Pull latest main
git fetch origin
git checkout main
git pull --ff-only origin main

# 2. Rebuild backend & frontend images (Ubuntu ARM64)
docker compose -f docker-compose.prod.yml build backend frontend

# 3. Apply Alembic migrations (preserves all existing trades, positions, and settings;
#    resets experimental_demo_auto bots back to signal_only until explicitly confirmed)
docker compose -f docker-compose.prod.yml run --rm backend alembic upgrade head

# 4. Recreate running containers cleanly (also applies Docker log rotation)
docker compose -f docker-compose.prod.yml up -d backend frontend caddy db-backup

# 5. Verify container status & Alembic head
docker compose -f docker-compose.prod.yml ps
docker compose -f docker-compose.prod.yml exec backend alembic current

# 6. Resolve duplicate Trade #1 & sync open-position entry fees/funding from Binance Demo
docker compose -f docker-compose.prod.yml exec -T backend python -m app.runtime.repair_trades --apply
```

Expected Alembic head: `0017_cap_5x_and_perf_indexes (head)`.

---

## 3. Post-Deploy Health & Security Verification

```bash
# 1. Verify /health reports paper_demo and real_money_enabled=false
curl -sS https://trade.chamodtharusha.com.lk/health | python3 -m json.tool

# 2. Verify security headers on HTTPS
curl -sI https://trade.chamodtharusha.com.lk/ | grep -iE "strict-transport|x-frame-options|content-security-policy|x-content-type-options"

# 3. Verify unauthenticated API requests are rejected with 401
curl -s -o /dev/null -w "%{http_code}\n" https://trade.chamodtharusha.com.lk/api/dashboard/overview
# Expected: 401

# 4. Verify ONLY ports 80 and 443 are exposed by Docker
docker compose -f docker-compose.prod.yml ps --format "table {{.Name}}\t{{.Status}}\t{{.Ports}}"

# 5. Check backend logs for startup preflight, SL watchdog, and zero tracebacks
docker compose -f docker-compose.prod.yml logs backend --tail 80
```

---

## 4. Tested Backup Restore Check (Fresh Scratch Database — Non-Destructive)

```bash
cd ~/aegisquant
POSTGRES_USER=$(grep -E '^POSTGRES_USER=' .env | head -n1 | cut -d= -f2- | tr -d "\"'\r")
POSTGRES_DB=$(grep -E '^POSTGRES_DB=' .env | head -n1 | cut -d= -f2- | tr -d "\"'\r")
LATEST=$(ls -t ~/backups/aegisquant_*.dump | head -1)
sha256sum -c "${LATEST}.sha256"

docker compose -f docker-compose.prod.yml exec -T postgres psql -U "$POSTGRES_USER" -d postgres \
  -c "DROP DATABASE IF EXISTS trading_bot_restore_check; CREATE DATABASE trading_bot_restore_check;"
docker compose -f docker-compose.prod.yml exec -T postgres pg_restore -U "$POSTGRES_USER" -d trading_bot_restore_check \
  --no-owner --no-privileges --exit-on-error < "$LATEST"
docker compose -f docker-compose.prod.yml exec -T postgres psql -U "$POSTGRES_USER" -d trading_bot_restore_check \
  -c "SELECT version_num FROM alembic_version; SELECT count(*) AS tables FROM information_schema.tables WHERE table_schema='public';"
docker compose -f docker-compose.prod.yml exec -T postgres psql -U "$POSTGRES_USER" -d postgres \
  -c "DROP DATABASE trading_bot_restore_check;"
```

---

## 5. Safe Emergency Rollback Procedure (Clean Fresh-Database Restore)

This procedure takes a pre-rollback safety dump, verifies checksums, restores into a freshly recreated database (preventing partial schema/constraint conflicts from `--clean`), checks out the target commit, and verifies `/health`.

```bash
cd ~/aegisquant
POSTGRES_USER=$(grep -E '^POSTGRES_USER=' .env | head -n1 | cut -d= -f2- | tr -d "\"'\r")
POSTGRES_DB=$(grep -E '^POSTGRES_DB=' .env | head -n1 | cut -d= -f2- | tr -d "\"'\r")

TARGET_COMMIT="0e3b484"   # Previous known-good commit SHA before migration 0017
TARGET_DUMP=$(ls -t ~/backups/aegisquant_*.dump | head -1)

# 1. Verify target dump integrity BEFORE stopping anything
sha256sum -c "${TARGET_DUMP}.sha256"

# 2. Stop backend & db-backup so no active connections write to PostgreSQL
docker compose -f docker-compose.prod.yml stop backend db-backup

# 3. Take a pre-rollback safety backup of current state just in case
SAFETY_TS=$(date -u +%Y%m%dT%H%M%SZ)
docker compose -f docker-compose.prod.yml exec -T postgres \
  pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom --no-owner --no-privileges \
  > ~/backups/pre_rollback_${SAFETY_TS}.dump

# 4. Terminate active DB connections and recreate a clean fresh database
docker compose -f docker-compose.prod.yml exec -T postgres psql -U "$POSTGRES_USER" -d postgres -c \
  "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '${POSTGRES_DB}' AND pid <> pg_backend_pid();"
docker compose -f docker-compose.prod.yml exec -T postgres psql -U "$POSTGRES_USER" -d postgres -c \
  "DROP DATABASE ${POSTGRES_DB}; CREATE DATABASE ${POSTGRES_DB};"

# 5. Restore verified dump cleanly with --exit-on-error
docker compose -f docker-compose.prod.yml exec -T postgres \
  pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --no-privileges --exit-on-error < "$TARGET_DUMP"

# 6. Check out previous known-good commit, rebuild, and start
git checkout "$TARGET_COMMIT"
docker compose -f docker-compose.prod.yml build backend frontend
docker compose -f docker-compose.prod.yml up -d backend frontend caddy db-backup

# 7. Verify Alembic version & /health
docker compose -f docker-compose.prod.yml exec backend alembic current
curl -sS https://trade.chamodtharusha.com.lk/health | python3 -m json.tool
```
