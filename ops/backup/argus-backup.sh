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

task='' work='' partial='' passphrase='' address=''

say() { printf '%s\n' "$*"; }

fail() {
  printf 'argus-backup: %s\n' "$*" >&2
  exit 1
}

# Runs a tool for at most this many seconds. In the background, because bash acts
# on a stop request only between two commands, and `wait` is the one it interrupts.
# Cloud Run kills the job 10 seconds after asking, and after 10 minutes in any
# case, so the limits of a night add up to less than that. The tool's error text
# goes here and not at each call, where it would take our own message with it.
limited() {
  timeout --kill-after=2 "$@" <&0 2>/dev/null &
  wait "$!"
}

# ── Before and after ──────────────────────────────────────────────────────

signal() {
  [[ -n ${HEALTHCHECK_URL:-} ]] || return 0
  limited 20 curl --silent --fail --max-time 5 --retry 2 --output /dev/null "${HEALTHCHECK_URL%/}$1" ||
    say "(The signal to HEALTHCHECK_URL could not be sent.)"
}

# Runs on every way out, a stop request included.
finish() {
  local status=$? tool
  trap '' TERM INT HUP
  trap - ERR
  set +e
  for tool in $(jobs -pr); do kill "$tool"; wait "$tool"; done 2>/dev/null
  stop_server
  [[ -z $work ]] || rm -rf -- "$work"
  if ((status)); then
    [[ -z $partial ]] || rm -f -- "$partial"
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
  limited 30 gpg --batch --quiet --no-autostart --pinentry-mode loopback --passphrase-fd 3 "$@" \
    3< <(printf '%s\n' "$passphrase")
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
  { with_passphrase --status-fd 1 --output "$work/opened" --decrypt "$1" >"$work/status" &&
    grep --quiet DECRYPTION_OKAY "$work/status"; } ||
    fail "opening the file failed: the passphrase is wrong, or the file is damaged."
}

# Lists what a restore puts back: everything but the rows of the two tables that
# hold sign-ins. A backup is tested for this too, so that none is stored that a
# restore would refuse.
leave_out_sign_ins() {
  limited 10 pg_restore --list "$work/opened" >"$work/list" &&
    grep -vE ' TABLE DATA public (user_)?sessions ' "$work/list" >"$work/wanted" &&
    (($(wc -l <"$work/list") - $(wc -l <"$work/wanted") == 2))
}

# ── The database ──────────────────────────────────────────────────────────

# Runs the SQL on standard input in this database; the answer is in $work/answer.
ask() {
  limited 15 psql --no-psqlrc --no-password --quiet --tuples-only --no-align --field-separator=' ' \
    --set=ON_ERROR_STOP=1 --dbname="$1" >"$work/answer"
}

print_counts() {
  local table rows
  ask "$1" <<'SQL' || return 1
SELECT format('SELECT %L, count(*) FROM public.%I', tablename, tablename)
FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename
\gexec
SQL
  while read -r table rows; do printf '  %-20s %8d rows\n' "$table" "$rows"; done <"$work/answer"
}

# Postgres refuses to run as root, which is what the container runs as.
server_user=()
((EUID)) || server_user=(env --chdir=/ setpriv --reuid=postgres --regid=postgres --clear-groups)

# A server of our own, reachable only through a socket in our private folder.
start_server() {
  mkdir "$work/server"
  if ((!EUID)); then
    chmod 711 "$work"
    chown postgres:postgres "$work/server"
  fi
  # pg_ctl is not run with `limited`: stopped halfway, it leaves a server that
  # nobody knows about. It is done in a moment, and has a limit of its own.
  { limited 30 "${server_user[@]}" initdb --pgdata="$work/server/data" --username=postgres --auth=trust \
    --encoding=UTF8 --no-locale --no-sync --set=listen_addresses='' --set=fsync=off \
    --set=unix_socket_directories="$work/server" >/dev/null &&
    "${server_user[@]}" pg_ctl start --pgdata="$work/server/data" --log="$work/server/log" --wait --timeout=20 \
      >/dev/null 2>&1; } ||
    fail "the rehearsal failed: its throwaway Postgres server did not start."
}

stop_server() {
  [[ -n $work && -e $work/server/data/postmaster.pid ]] || return 0
  "${server_user[@]}" pg_ctl stop --pgdata="$work/server/data" --mode=immediate --wait --timeout=5 >/dev/null 2>&1
}

# ── The three commands ────────────────────────────────────────────────────

rehearse() {
  local practice="host='$work/server' user=postgres dbname=postgres"
  decrypt "$1"
  start_server
  limited 120 pg_restore --exit-on-error --no-owner --no-acl --no-password --dbname="$practice" \
    "$work/opened" >/dev/null || fail "the rehearsal failed: the file does not restore."
  { ask "$practice" <<<"SELECT count(*) FROM pg_tables
    WHERE schemaname = 'public' AND tablename IN ('users', 'positions', 'meta')" &&
    [[ $(<"$work/answer") == 3 ]]; } ||
    fail "the rehearsal failed: the tables users, positions and meta are not all there, so this is not an ARGUS database."
  leave_out_sign_ins ||
    fail "the rehearsal failed: the tables sessions and user_sessions are not both there, so a restore would refuse the file."
  say "The file opens and restores. It holds:"
  print_counts "$practice" || fail "the rehearsal failed: counting the rows did not work."
  stop_server
}

backup() {
  local folder=${BACKUP_DIR:-/backups} name
  # Never make the folder: when the bucket is not mounted, the file would vanish
  # with the container.
  [[ -d $folder ]] || fail "BACKUP_DIR ($folder) is not a folder. Is the bucket mounted there?"
  read_address DATABASE_URL
  name="argus-$(date -u +%Y-%m-%dT%H%M%SZ).dump.gpg"

  limited 180 pg_dump --format=custom --no-owner --no-acl --no-password --file="$work/dump" \
    --dbname="$address" >/dev/null ||
    fail "copying failed: pg_dump could not read the database in DATABASE_URL within 3 minutes."
  encrypt "$work/dump" "$work/$name" || fail "encrypting the copy failed."
  rm "$work/dump"
  say "Copied and encrypted. Trying the file out on a throwaway server."
  rehearse "$work/$name"

  # Under a name of its own first, and never over another file: a second run in
  # the same second wants the same name. Deleting $partial can only hit our own.
  partial="$folder/.partial-${work##*.}"
  limited 30 cp "$work/$name" "$partial" || fail "storing the file failed: could not write to $folder."
  limited 20 cmp --silent "$work/$name" "$partial" ||
    fail "storing the file failed: the copy in $folder is not the same."
  limited 20 mv --no-clobber "$partial" "$folder/$name" || true     # what counts is whether it moved
  [[ ! -e $partial && -f $folder/$name ]] ||
    fail "storing the file failed: could not name it $name. Is there one already?"
  say "Stored $name ($(wc -c <"$work/$name") bytes)."
  signal ''
}

restore() {
  local counted=yes
  read_address TARGET_DATABASE_URL
  decrypt "$1"
  leave_out_sign_ins || fail "the sign-ins in the file could not be left out. Nothing was written."
  ask "$address" <<<"SELECT count(*) FROM pg_tables
    WHERE schemaname NOT IN ('pg_catalog', 'information_schema')" ||
    fail "could not open the database in TARGET_DATABASE_URL. Nothing was written."
  [[ $(<"$work/answer") == 0 ]] ||
    fail "the database in TARGET_DATABASE_URL is not empty. Nothing was written. Make a new, empty one."

  # An hour: a person is waiting for this one, and it may be a slow line.
  limited 3600 pg_restore --exit-on-error --single-transaction --use-list="$work/wanted" --no-owner --no-acl \
    --no-password --dbname="$address" "$work/opened" >/dev/null ||
    fail "the restore failed. Nothing was written."

  say "Restored, and everyone is signed out:"
  print_counts "$address" || counted=no
  cat <<'TEXT'

Left to do by hand, because it is newer than this backup. docs/BACKUPS.md says how:
  1. Delete again anyone who deleted their account since then.
  2. Suspend again anyone you suspended, and revoke again any key you revoked.
  3. Then change DATABASE_URL to this database, for the site and for the backup.
TEXT
  [[ $counted == yes ]] || fail "the data IS restored. Only counting its rows afterwards failed."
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
