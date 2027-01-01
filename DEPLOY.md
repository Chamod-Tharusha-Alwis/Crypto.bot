# AegisQuant Deployment Guide (Ubuntu ARM64 · Binance Futures Demo Only)

> **Safety Reminder:** AegisQuant runs strictly in `TRADING_MODE=paper_demo` against `demo-fapi.binance.com` and `demo-api.binance.com`. Never put real-money API keys in `.env` and never commit `.env` to Git.

---

## 0. Required Environment Variables (Check `.env` — Do NOT overwrite existing demo keys)

Ensure your server `.env` in `~/aegisquant/.env` keeps your existing `BINANCE_DEMO_API_KEY`, `BINANCE_DEMO_API_SECRET`, `RESEND_API_KEY`, `ALERT_EMAIL_TO`, `POSTGRES_*`, `JWT_SECRET_KEY`, and `ADMIN_*` values.

Optionally add a dedicated 32-byte Fernet encryption key outside the database for per-user encrypted demo keys and 2FA secrets (if omitted, the backend safely derives one from `JWT_SECRET_KEY`, though a separate key is recommended for production):

```bash
# Generate once and append to .env (do NOT print or commit):
python3 -c "import secrets, base64; print('CREDENTIALS_MASTER_KEY=' + base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())" >> ~/aegisquant/.env
```

---

## 1. Mandatory Pre-Deploy PostgreSQL Backup (ALWAYS run before migrating)

```bash
cd ~/aegisquant
mkdir -p ~/backups
TS=$(date -u +%Y%m%dT%H%M%SZ)
docker compose -f docker-compose.prod.yml exec -T postgres \
  pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom \
  > ~/backups/aegisquant_${TS}.dump
sha256sum ~/backups/aegisquant_${TS}.dump > ~/backups/aegisquant_${TS}.dump.sha256
ls -lh ~/backups/aegisquant_${TS}.dump*
```

*(If `$POSTGRES_USER` / `$POSTGRES_DB` are not exported in your shell, run `set -a; source .env; set +a` first.)*

---

## 2. Pull Code, Build Containers, Migrate Database, and Restart

```bash
cd ~/aegisquant
set -a; source .env; set +a

# 1. Pull latest main
git fetch origin
git checkout main
git pull --ff-only origin main

# 2. Rebuild backend & frontend images (Ubuntu ARM64)
docker compose -f docker-compose.prod.yml build backend frontend

# 3. Apply Alembic migrations (preserves all existing trades, positions, and settings)
docker compose -f docker-compose.prod.yml run --rm backend alembic upgrade head

# 4. Recreate running containers cleanly
docker compose -f docker-compose.prod.yml up -d backend frontend caddy

# 5. Verify container status & Alembic head
docker compose -f docker-compose.prod.yml ps
docker compose -f docker-compose.prod.yml exec backend alembic current
```

Expected Alembic head: `0014_aggressive_demo_profile (head)`.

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

# 4. Check backend logs for startup preflight & reconcile status (zero tracebacks)
docker compose -f docker-compose.prod.yml logs backend --tail 80
```

---

## 4. Tested Backup Restore Check (Safe Scratch Database)

```bash
cd ~/aegisquant
set -a; source .env; set +a
LATEST=$(ls -t ~/backups/aegisquant_*.dump | head -1)
sha256sum -c "${LATEST}.sha256"

docker compose -f docker-compose.prod.yml exec -T postgres psql -U "$POSTGRES_USER" -d postgres -c "DROP DATABASE IF EXISTS trading_bot_restore_check; CREATE DATABASE trading_bot_restore_check;"
docker compose -f docker-compose.prod.yml exec -T postgres pg_restore -U "$POSTGRES_USER" -d trading_bot_restore_check --no-owner --no-acl < "$LATEST"
docker compose -f docker-compose.prod.yml exec -T postgres psql -U "$POSTGRES_USER" -d trading_bot_restore_check -c "\dt"
docker compose -f docker-compose.prod.yml exec -T postgres psql -U "$POSTGRES_USER" -d postgres -c "DROP DATABASE trading_bot_restore_check;"
```

---

## 5. Emergency Rollback Procedure

If a deploy causes issues, roll back both code and database cleanly:

```bash
cd ~/aegisquant
set -a; source .env; set +a

# 1. Stop backend to prevent writes during restore
docker compose -f docker-compose.prod.yml stop backend

# 2. (Optional) Restore pre-deploy PostgreSQL dump
LATEST=$(ls -t ~/backups/aegisquant_*.dump | head -1)
docker compose -f docker-compose.prod.yml exec -T postgres \
  pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists --no-owner --no-acl < "$LATEST"

# 3. Check out previous known-good commit (e.g., d12af67) and rebuild
git checkout d12af67
docker compose -f docker-compose.prod.yml build backend frontend
docker compose -f docker-compose.prod.yml up -d backend frontend caddy

# 4. Verify /health
curl -sS https://trade.chamodtharusha.com.lk/health
```
