#!/usr/bin/env bash
# The runner tears down this isolated daemon and its temporary data at the end of the job.
set -euo pipefail
umask 077
socket=/tmp/mysql.sock
if [[ -e "$socket" || -L "$socket" ]]; then
  echo "::error::Existing MySQL socket at $socket; not replacing it"
  exit 1
fi
mysqld="$(command -v mysqld || true)"
if [[ -z "$mysqld" && -x /usr/sbin/mysqld ]]; then
  mysqld=/usr/sbin/mysqld
fi
if [[ -z "$mysqld" ]] || ! command -v mysql >/dev/null; then
  echo "::error::The selected hosted Ubuntu runner does not provide MySQL server and client"
  exit 1
fi
# Keep the data under /tmp: Ubuntu's mysqld AppArmor profile allows writes there, but not
# under the runner's work tree (RUNNER_TEMP), where it fails with EACCES (errno 13).
root="$(mktemp -d /tmp/mysql-fixture.XXXXXXXX)"
# mysqld initializes and creates its own data directory.
log="$root/mysqld.log"
if ! timeout 60s "$mysqld" --no-defaults --initialize-insecure --datadir="$root/data" \
    --log-error="$log"; then
  [[ ! -f "$log" ]] || tail -n 40 "$log"
  exit 1
fi
if ! timeout 60s "$mysqld" --no-defaults --daemonize --datadir="$root/data" \
    --socket="$socket" --pid-file="$root/mysqld.pid" --log-error="$log" \
    --skip-networking --mysqlx=OFF; then
  [[ ! -f "$log" ]] || tail -n 40 "$log"
  exit 1
fi
timeout 15s mysql --no-defaults --protocol=SOCKET --socket="$socket" -uroot --batch \
  --skip-column-names -e 'SELECT 1' | grep -Fxq 1
