#!/usr/bin/env bash
# External host health watchdog (run via cron every 2 minutes on the Ubuntu host).
#
# Notification policy (protects Resend daily quota):
#   - 1 email when the site transitions UP -> DOWN
#   - At most 1 reminder email every 6 hours (21600s) while still DOWN
#   - 1 email when the site transitions DOWN -> UP (recovered)
#
# Security & reliability:
#   - Parses .env safely line-by-line (NEVER uses `source`, `.`, or `eval`)
#   - Strictly checks Resend HTTP status (only reports sent on 2xx; logs errors otherwise)
#   - Never prints or logs API keys
#
# Example crontab entry (Ubuntu host):
#   */2 * * * * /home/ubuntu/aegisquant/deploy/health_watchdog.sh >> /var/log/aegisquant_watchdog.log 2>&1
set -euo pipefail

APP_DIR="${APP_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"
ENV_FILE="${ENV_FILE:-${APP_DIR}/.env}"
REMINDER_INTERVAL_SECONDS="${REMINDER_INTERVAL_SECONDS:-21600}"  # 6 hours
STATE_FILE="${STATE_FILE:-/tmp/aegisquant_watchdog_down.state}"
RESEND_API_URL="${RESEND_API_URL:-https://api.resend.com/emails}"

# Safe .env parser: reads only allowlisted KEY=VALUE pairs without executing any shell syntax.
load_safe_env_file() {
  local file="$1"
  [ -f "$file" ] || return 0
  local raw line key val
  while IFS= read -r raw || [ -n "$raw" ]; do
    line="${raw%$'\r'}"
    # Trim leading whitespace
    line="${line#"${line%%[![:space:]]*}"}"
    [ -z "$line" ] && continue
    case "$line" in
      \#*) continue ;;
      export\ *) line="${line#export }" ;;
    esac
    case "$line" in
      *=*) ;;
      *) continue ;;
    esac
    key="${line%%=*}"
    val="${line#*=}"
    # Trim trailing whitespace from key
    key="${key%"${key##*[![:space:]]}"}"
    # Allowlist strictly needed variables — never execute or overwrite arbitrary env vars
    case "$key" in
      DOMAIN|RESEND_API_KEY|ALERT_EMAIL_TO|ALERT_EMAIL_FROM|EMAIL_ALERTS_ENABLED|HEALTH_URL|REMINDER_INTERVAL_SECONDS)
        ;;
      *)
        continue
        ;;
    esac
    # Strip matching surrounding single or double quotes literally (no expansion)
    if [ "${#val}" -ge 2 ]; then
      if [ "${val:0:1}" = '"' ] && [ "${val: -1}" = '"' ]; then
        val="${val:1:${#val}-2}"
      elif [ "${val:0:1}" = "'" ] && [ "${val: -1}" = "'" ]; then
        val="${val:1:${#val}-2}"
      fi
    fi
    # Only populate if not already explicitly provided by caller environment
    if [ -z "${!key+x}" ]; then
      printf -v "$key" '%s' "$val"
    fi
  done < "$file"
}

load_safe_env_file "${ENV_FILE}"

HEALTH_URL="${HEALTH_URL:-https://${DOMAIN:-trade.chamodtharusha.com.lk}/health}"
EMAIL_ALERTS_ENABLED="${EMAIL_ALERTS_ENABLED:-true}"
NOW_EPOCH="${NOW_EPOCH:-$(date -u +%s)}"
NOW_ISO="$(date -u -d "@${NOW_EPOCH}" +%FT%TZ 2>/dev/null || date -u +%FT%TZ)"

json_escape() {
  local s="$1"
  s="${s//\\/\\\\}"
  s="${s//\"/\\\"}"
  s="${s//$'\n'/\\n}"
  s="${s//$'\r'/}"
  printf '%s' "$s"
}

read_state_var() {
  local file="$1"
  local want_key="$2"
  [ -f "$file" ] || return 0
  local line k v
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    k="${line%%=*}"
    v="${line#*=}"
    if [ "$k" = "$want_key" ] && [[ "$v" =~ ^[0-9]+$ ]]; then
      printf '%s' "$v"
      return 0
    fi
  done < "$file"
}

write_state_file() {
  local down_since="$1"
  local last_notified="$2"
  local tmp="${STATE_FILE}.tmp.$$"
  printf 'DOWN_SINCE=%s\nLAST_NOTIFIED=%s\n' "$down_since" "$last_notified" > "$tmp"
  chmod 600 "$tmp"
  mv "$tmp" "$STATE_FILE"
}

send_watchdog_email() {
  local subject="$1"
  local body="$2"

  case "${EMAIL_ALERTS_ENABLED}" in
    0|false|FALSE|no|NO)
      echo "[${NOW_ISO}] INFO: EMAIL_ALERTS_ENABLED=${EMAIL_ALERTS_ENABLED}; skipping Resend email (${subject})."
      return 0
      ;;
  esac

  if [ -z "${RESEND_API_KEY:-}" ] || [ -z "${ALERT_EMAIL_TO:-}" ]; then
    echo "[${NOW_ISO}] WARNING: RESEND_API_KEY or ALERT_EMAIL_TO not set; cannot send email (${subject})."
    return 1
  fi

  local from_addr="${ALERT_EMAIL_FROM:-onboarding@resend.dev}"
  local esc_from esc_to esc_subj esc_body payload resp_file http_status resp_body
  esc_from="$(json_escape "$from_addr")"
  esc_to="$(json_escape "$ALERT_EMAIL_TO")"
  esc_subj="$(json_escape "$subject")"
  esc_body="$(json_escape "$body")"
  payload="{\"from\":\"${esc_from}\",\"to\":[\"${esc_to}\"],\"subject\":\"${esc_subj}\",\"text\":\"${esc_body}\"}"

  resp_file="$(mktemp /tmp/aegisquant_resend_resp.XXXXXX)"
  http_status="$(curl -sS -o "$resp_file" -w '%{http_code}' --max-time 15 \
    -X POST "${RESEND_API_URL}" \
    -H "Authorization: Bearer ${RESEND_API_KEY}" \
    -H "Content-Type: application/json" \
    -d "${payload}" || echo "000")"
  resp_body="$(head -c 300 "$resp_file" 2>/dev/null || true)"
  rm -f "$resp_file"

  if [ "${http_status}" -ge 200 ] 2>/dev/null && [ "${http_status}" -lt 300 ] 2>/dev/null; then
    echo "[${NOW_ISO}] INFO: Resend email sent (HTTP ${http_status}): ${subject}"
    return 0
  else
    echo "[${NOW_ISO}] ERROR: Resend email FAILED (HTTP ${http_status}) for '${subject}': ${resp_body}" >&2
    return 1
  fi
}

format_duration() {
  local secs="$1"
  local hrs=$((secs / 3600))
  local mins=$(((secs % 3600) / 60))
  printf '%dh %dm' "$hrs" "$mins"
}

HEALTH_BODY_FILE="$(mktemp /tmp/aegisquant_health_body.XXXXXX)"
HTTP_CODE="$(curl -sS -o "$HEALTH_BODY_FILE" -w '%{http_code}' --max-time 10 "${HEALTH_URL}" || echo "000")"
rm -f "$HEALTH_BODY_FILE"

if [ "${HTTP_CODE}" = "200" ]; then
  if [ -f "${STATE_FILE}" ]; then
    DOWN_SINCE="$(read_state_var "${STATE_FILE}" "DOWN_SINCE")"
    DOWN_SINCE="${DOWN_SINCE:-${NOW_EPOCH}}"
    OUTAGE_SECS=$((NOW_EPOCH - DOWN_SINCE))
    [ "$OUTAGE_SECS" -lt 0 ] && OUTAGE_SECS=0
    DUR_TEXT="$(format_duration "$OUTAGE_SECS")"
    echo "[${NOW_ISO}] RECOVERED: ${HEALTH_URL} returned 200 OK after ${DUR_TEXT}."
    send_watchdog_email \
      "[AegisQuant RECOVERED] Backend Health Restored (after ${DUR_TEXT})" \
      "AegisQuant health endpoint ${HEALTH_URL} recovered at ${NOW_ISO} (HTTP 200 OK) after ${DUR_TEXT} of downtime." || true
    rm -f "${STATE_FILE}"
  fi
  exit 0
fi

echo "[${NOW_ISO}] CRITICAL: ${HEALTH_URL} returned HTTP ${HTTP_CODE}."

if [ ! -f "${STATE_FILE}" ]; then
  # Transition UP -> DOWN: notify once immediately
  write_state_file "${NOW_EPOCH}" "${NOW_EPOCH}"
  send_watchdog_email \
    "[AegisQuant CRITICAL] Backend Health Check Failed (HTTP ${HTTP_CODE})" \
    "AegisQuant health endpoint ${HEALTH_URL} went DOWN at ${NOW_ISO} with HTTP ${HTTP_CODE}. Check docker compose ps and backend logs immediately. Next reminder in 6 hours if still down." || true
  exit 1
fi

# Still DOWN: send at most one reminder every REMINDER_INTERVAL_SECONDS (default 6h)
DOWN_SINCE="$(read_state_var "${STATE_FILE}" "DOWN_SINCE")"
LAST_NOTIFIED="$(read_state_var "${STATE_FILE}" "LAST_NOTIFIED")"
DOWN_SINCE="${DOWN_SINCE:-${NOW_EPOCH}}"
LAST_NOTIFIED="${LAST_NOTIFIED:-${NOW_EPOCH}}"
ELAPSED_SINCE_LAST=$((NOW_EPOCH - LAST_NOTIFIED))

if [ "${ELAPSED_SINCE_LAST}" -ge "${REMINDER_INTERVAL_SECONDS}" ]; then
  OUTAGE_SECS=$((NOW_EPOCH - DOWN_SINCE))
  [ "$OUTAGE_SECS" -lt 0 ] && OUTAGE_SECS=0
  DUR_TEXT="$(format_duration "$OUTAGE_SECS")"
  write_state_file "${DOWN_SINCE}" "${NOW_EPOCH}"
  send_watchdog_email \
    "[AegisQuant REMINDER] Backend Still Down (${DUR_TEXT}, HTTP ${HTTP_CODE})" \
    "AegisQuant health endpoint ${HEALTH_URL} is STILL DOWN at ${NOW_ISO} (HTTP ${HTTP_CODE}; down for ${DUR_TEXT})." || true
else
  echo "[${NOW_ISO}] INFO: Outage already notified (${ELAPSED_SINCE_LAST}s ago < ${REMINDER_INTERVAL_SECONDS}s reminder interval); suppressing duplicate email."
fi

exit 1
