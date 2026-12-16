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
root="$(mktemp -d "${RUNNER_TEMP:?}/mysql-fixture.XXXXXXXX")"
data="$root/data"
# Keep the fixture private to the runner while allowing mysql to traverse its
# root and own only the data directory.
chmod 0711 "$root"
sudo install -d -o mysql -g mysql -m 0700 "$data"
log="$(mktemp "${RUNNER_TEMP:?}/mysql-fixture.XXXXXXXX.log")"
sudo chown mysql:mysql "$log"
if ! sudo -u mysql timeout 60s "$mysqld" --no-defaults --initialize-insecure --datadir="$data" \
    --log-error="$log"; then
  sudo chmod 0644 "$log"
  [[ ! -f "$log" ]] || tail -n 40 "$log"
  exit 1
fi
if ! sudo -u mysql timeout 60s "$mysqld" --no-defaults --daemonize --datadir="$data" \
    --socket="$socket" --pid-file="$data/mysqld.pid" --log-error="$log" \
    --skip-networking --mysqlx=OFF; then
  sudo chmod 0644 "$log"
  [[ ! -f "$log" ]] || tail -n 40 "$log"
  exit 1
fi
sudo chmod 0644 "$log"
sudo chown "mysql:$(id -gn)" "$socket"
sudo chmod 0660 "$socket"
timeout 15s mysql --no-defaults --protocol=SOCKET --socket="$socket" -uroot --batch \
  --skip-column-names -e 'SELECT 1' | grep -Fxq 1
