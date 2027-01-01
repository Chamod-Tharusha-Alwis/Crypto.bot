#!/usr/bin/env bash
# External host health watchdog (run via cron every 2 minutes on the Ubuntu host or an external monitor).
# Sends an instant Resend email alert if AegisQuant /health is unreachable or returns non-200.
# Does NOT print or log secrets.
#
# Example crontab entry (Ubuntu host):
#   */2 * * * * /home/ubuntu/aegisquant/deploy/health_watchdog.sh >> /var/log/aegisquant_watchdog.log 2>&1
set -euo pipefail

APP_DIR="${APP_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"
if [ -f "${APP_DIR}/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  source "${APP_DIR}/.env"
  set +a
fi

HEALTH_URL="${HEALTH_URL:-https://${DOMAIN:-trade.chamodtharusha.com.lk}/health}"
STATE_FILE="${STATE_FILE:-/tmp/aegisquant_watchdog_down.flag}"

HTTP_CODE="$(curl -sS -o /tmp/aegisquant_health_body.json -w '%{http_code}' --max-time 10 "${HEALTH_URL}" || echo "000")"

if [ "${HTTP_CODE}" = "200" ]; then
  if [ -f "${STATE_FILE}" ]; then
    rm -f "${STATE_FILE}"
    echo "[$(date -u +%FT%TZ)] RECOVERED: ${HEALTH_URL} returned 200 OK."
  fi
  exit 0
fi

echo "[$(date -u +%FT%TZ)] CRITICAL: ${HEALTH_URL} returned HTTP ${HTTP_CODE}."

# Avoid alert spam: notify once per outage until recovered
if [ -f "${STATE_FILE}" ]; then
  exit 1
fi
touch "${STATE_FILE}"

if [ -n "${RESEND_API_KEY:-}" ] && [ -n "${ALERT_EMAIL_TO:-}" ]; then
  FROM_ADDR="${ALERT_EMAIL_FROM:-onboarding@resend.dev}"
  curl -sS -X POST "https://api.resend.com/emails" \
    -H "Authorization: Bearer ${RESEND_API_KEY}" \
    -H "Content-Type: application/json" \
    -d "{\"from\":\"${FROM_ADDR}\",\"to\":[\"${ALERT_EMAIL_TO}\"],\"subject\":\"[AegisQuant CRITICAL] Backend Health Check Failed (HTTP ${HTTP_CODE})\",\"text\":\"AegisQuant health endpoint ${HEALTH_URL} failed at $(date -u +%FT%TZ) with HTTP ${HTTP_CODE}. Check docker compose ps and backend logs immediately.\"}" \
    > /dev/null || true
fi

exit 1
