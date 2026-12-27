#!/usr/bin/env bash
#
# argus-backup.sh: copy the ARGUS database into a folder, encrypted, after
# proving that the copy restores. docs/BACKUPS.md has the whole set-up.
#
#   backup          the nightly run. Reads DATABASE_URL, BACKUP_PASSPHRASE and,
#                   if set, BACKUP_DIR (/backups) and HEALTHCHECK_URL
#   rehearse FILE   prove that FILE restores, and count its rows. Reads
#                   BACKUP_PASSPHRASE
#   restore FILE    put FILE into an empty database. Reads BACKUP_PASSPHRASE and
#                   TARGET_DATABASE_URL
#
# What Postgres and gpg have to say about a failure is thrown away on purpose:
# they name the server and quote the row they stopped at, and this ends in a log.

PATH="/usr/lib/postgresql/16/bin:$PATH"     # Debian keeps some of the tools only there

task='' work='' stored='' passphrase='' address=''

say() { printf '%s\n' "$*"; }

fail() {
  printf 'argus-backup: %s\n' "$*" >&2
  exit 1
}

# ── Before and after ──────────────────────────────────────────────────────

signal() {
  [[ -n ${HEALTHCHECK_URL:-} ]] || return 0
  curl --silent --fail --max-time 5 --retry 2 --output /dev/null "${HEALTHCHECK_URL%/}$1" 2>/dev/null ||
    say "(The signal to HEALTHCHECK_URL could not be sent.)"
}

# Runs on every way out, a stop request included.
finish() {
  local status=$?
  trap '' TERM INT HUP
  trap - ERR
  set +e
  stop_server
  [[ -z $work ]] || rm -rf -- "$work"
  if ((status)); then
    [[ -z $stored ]] || rm -f -- "$stored"
    [[ $task != backup ]] || signal /fail
  fi
  exit "$status"
}

# Neon's pooled address has "-pooler" in the host, and pg_dump needs the direct
# one, which is the same without it. A password is left alone.
direct_address() {
  local scheme="${1%%://*}://" rest=${1#*://} user='' host
  [[ ${rest%%/*} != *@* ]] || user="${rest%%@*}@"
  rest=${rest#"$user"}
  host=${rest%%[/?]*}
  say "$scheme$user${host/-pooler./.}${rest#"$host"}"
}

# Sets $address from the variable with this name.
read_address() {
  [[ ${!1:-} =~ ^postgres(ql)?://. ]] || fail "$1 is not set, or does not start with postgresql://"
  address=$(direct_address "${!1}")
}

# ── The file ──────────────────────────────────────────────────────────────

# The passphrase goes in through a pipe: a command line can be read by every
# program on the machine.
with_passphrase() {
  gpg --batch --quiet --no-autostart --pinentry-mode loopback --passphrase-fd 3 "$@" \
    3< <(printf '%s\n' "$passphrase") 2>/dev/null
}

# A fixed --s2k-count (this is the highest) also keeps gpg from starting its key
# agent to choose one. The agent would go on running after us.
encrypt() {
  with_passphrase --symmetric --cipher-algo AES256 --s2k-digest-algo SHA256 --s2k-count 65011712 \
    --compress-algo none --output "$2" "$1"
}

# gpg also "decrypts" a file that was never encrypted, whatever the passphrase,
# so its exit code is not enough.
decrypt() {
  with_passphrase --status-fd 1 --output "$work/opened" --decrypt "$1" | grep DECRYPTION_OKAY >/dev/null ||
    fail "opening the file failed: the passphrase is wrong, or the file is damaged."
}

# ── The database ──────────────────────────────────────────────────────────

# Runs the SQL on standard input, prints bare values.
ask() {
  psql --no-psqlrc --no-password --quiet --tuples-only --no-align --field-separator=' ' \
    --set=ON_ERROR_STOP=1 --dbname="$1" 2>/dev/null
}

print_counts() {
  local counts table rows
  counts=$(ask "$1" <<'SQL'
SELECT format('SELECT %L, count(*) FROM public.%I', tablename, tablename)
FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename
\gexec
SQL
  ) || fail "counting the restored rows failed."
  while read -r table rows; do printf '  %-20s %8d rows\n' "$table" "$rows"; done <<<"$counts"
}

# Postgres refuses to run as root, which is what the container runs as.
as_server_user() {
  if ((EUID)); then "$@"; else
    (cd / && exec setpriv --reuid=postgres --regid=postgres --clear-groups "$@")
  fi
}

# A server of our own, reachable only through a socket in our private folder.
start_server() {
  mkdir "$work/server"
  if ((!EUID)); then
    chmod 711 "$work"
    chown postgres:postgres "$work/server"
  fi
  {
    as_server_user initdb --pgdata="$work/server/data" --username=postgres --auth=trust \
      --encoding=UTF8 --no-locale --no-sync --set=listen_addresses='' --set=fsync=off \
      --set=unix_socket_directories="$work/server" &&
      as_server_user pg_ctl start --pgdata="$work/server/data" --log="$work/server/log" \
        --wait --timeout=60
  } >/dev/null 2>&1 ||
    fail "the rehearsal failed: its throwaway Postgres server did not start."
}

stop_server() {
  [[ -n $work && -e $work/server/data/postmaster.pid ]] || return 0
  as_server_user pg_ctl stop --pgdata="$work/server/data" --mode=immediate --wait >/dev/null 2>&1
}

# ── The three commands ────────────────────────────────────────────────────

rehearse() {
  local practice="host='$work/server' user=postgres dbname=postgres" found
  decrypt "$1"
  start_server
  pg_restore --exit-on-error --no-owner --no-acl --no-password --dbname="$practice" "$work/opened" >/dev/null 2>&1 ||
    fail "the rehearsal failed: the file does not restore."
  found=$(ask "$practice" <<<"SELECT count(*) FROM pg_tables
    WHERE schemaname = 'public' AND tablename IN ('users', 'positions', 'meta')") || found=0
  [[ $found == 3 ]] ||
    fail "the rehearsal failed: the tables users, positions and meta are not all there, so this is not an ARGUS database."
  say "The file opens and restores. It holds:"
  print_counts "$practice"
  stop_server
}

backup() {
  local folder=${BACKUP_DIR:-/backups} name
  # Never make the folder: when the bucket is not mounted, the file would vanish
  # with the container.
  [[ -d $folder ]] || fail "BACKUP_DIR ($folder) is not a folder. Is the bucket mounted there?"
  read_address DATABASE_URL
  name="argus-$(date -u +%Y-%m-%dT%H%M%SZ).dump.gpg"

  pg_dump --format=custom --no-owner --no-acl --no-password --file="$work/dump" --dbname="$address" >/dev/null 2>&1 ||
    fail "copying failed: pg_dump could not read the database in DATABASE_URL."
  encrypt "$work/dump" "$work/$name" || fail "encrypting the copy failed."
  rm "$work/dump"
  say "Copied and encrypted. Trying the file out on a throwaway server."
  rehearse "$work/$name"

  stored="$folder/$name"
  cp "$work/$name" "$stored" 2>/dev/null || fail "storing the file failed: could not write to $folder."
  cmp --silent "$work/$name" "$stored" || fail "storing the file failed: the copy in $folder is not the same."
  stored=''                   # from here on it is a good backup, whatever happens
  say "Stored $name ($(wc -c <"$work/$name") bytes)."
  signal ''
}

restore() {
  local held
  read_address TARGET_DATABASE_URL
  decrypt "$1"
  held=$(ask "$address" <<<"SELECT count(*) FROM pg_tables
    WHERE schemaname NOT IN ('pg_catalog', 'information_schema')") ||
    fail "could not open the database in TARGET_DATABASE_URL. Nothing was written."
  [[ $held == 0 ]] ||
    fail "the database in TARGET_DATABASE_URL is not empty. Nothing was written. Make a new, empty one."

  # Everything but the rows of the two tables that hold sign-ins.
  pg_restore --list "$work/opened" >"$work/list" 2>/dev/null || fail "the file has no list of contents."
  grep -vE ' TABLE DATA public (user_)?sessions ' "$work/list" >"$work/wanted"
  (($(wc -l <"$work/list") - $(wc -l <"$work/wanted") == 2)) ||
    fail "the sign-ins in the file could not be left out. Nothing was written."
  pg_restore --exit-on-error --single-transaction --use-list="$work/wanted" --no-owner --no-acl \
    --no-password --dbname="$address" "$work/opened" >/dev/null 2>&1 ||
    fail "the restore failed. Nothing was written."

  say "Restored, and everyone is signed out:"
  print_counts "$address"
  cat <<'TEXT'

Left to do by hand, because it is newer than this backup. docs/BACKUPS.md says how:
  1. Delete again anyone who deleted their account since then.
  2. Suspend again anyone you suspended, and revoke again any key you revoked.
  3. Then change DATABASE_URL to this database, for the site and for the backup.
TEXT
}

main() {
  set -Eeuo pipefail
  umask 077
  task=${1:-}
  trap finish EXIT
  trap 'fail "the run was stopped before it finished."' TERM INT HUP
  trap 'fail "the run stopped unexpectedly, at line $LINENO."' ERR
  export -n DATABASE_URL TARGET_DATABASE_URL BACKUP_PASSPHRASE HEALTHCHECK_URL   # ours, not our tools'
  export PGCONNECT_TIMEOUT=15

  case "$task/$#" in
    backup/1) ;;
    # Does not repeat what it was given: it may be an address, pasted by mistake.
    rehearse/2 | restore/2) [[ -f $2 ]] || fail "there is no such file." ;;
    *) fail "use one of: backup, rehearse FILE, restore FILE" ;;
  esac
  passphrase=${BACKUP_PASSPHRASE:-}
  passphrase=${passphrase%%[$'\r\n']*}        # gpg reads one line
  [[ -n $passphrase ]] || fail "BACKUP_PASSPHRASE is not set."
  work=$(mktemp -d "${TMPDIR:-/tmp}/argus-backup.XXXXXX") || fail "there is no temporary folder to work in."
  export GNUPGHOME="$work/gnupg"
  mkdir "$GNUPGHOME"

  "$@"
}

# Sourced by scripts/verify_backup.py, it only defines the functions.
[[ ${BASH_SOURCE[0]} != "$0" ]] || main "$@"
