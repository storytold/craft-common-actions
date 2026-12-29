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
expected="${EXPECTED_MYSQL_VERSION:-}"
if [[ -n "$expected" && ! "$expected" =~ ^[0-9]+\.[0-9]+$ ]]; then
  echo "::error::expected-mysql-version must be major.minor, such as 8.4; got '$expected'"
  exit 1
fi
version_line="$("$mysqld" --version)"
echo "mysqld reports: $version_line"
if [[ -z "$expected" ]]; then
  echo "expected-mysql-version is not set; using the runner's installed MySQL without a version check"
else
  if [[ ! "$version_line" =~ Ver\ ([0-9]+\.[0-9]+)\. ]]; then
    echo "::error::Could not read a MySQL major.minor version from '$version_line'; expected $expected"
    exit 1
  fi
  found="${BASH_REMATCH[1]}"
  if [[ "$found" != "$expected" ]]; then
    echo "::error::MySQL version mismatch: the runner image ships MySQL $found, but this fixture expects $expected (set expected-mysql-version to match the image, or leave it unset)"
    exit 1
  fi
  echo "MySQL $found matches the expected $expected"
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
# The URL that sonarcloud.yml exports selects this database, so create it before the tests connect.
timeout 15s mysql --no-defaults --protocol=SOCKET --socket="$socket" -uroot \
  -e 'CREATE DATABASE IF NOT EXISTS coverage_test'
