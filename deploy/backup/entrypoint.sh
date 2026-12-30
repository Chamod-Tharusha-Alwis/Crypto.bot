#!/bin/sh
set -eu

# Run daily backup at 02:00 UTC (07:30 Asia/Colombo) inside container via BusyBox crond.
echo "0 2 * * * /bin/sh /scripts/backup.sh >> /proc/1/fd/1 2>&1" > /etc/crontabs/root

echo "[db-backup] Cron scheduled daily at 02:00 UTC (07:30 Asia/Colombo). Running initial verification backup..."
/bin/sh /scripts/backup.sh

exec crond -f -l 2
