# The nightly backup of the ARGUS database. docs/BACKUPS.md says how to run it.
#
# Postgres 16 to match the live database: its tools make the copy, and its server
# is where every copy is tried out before it is stored.
FROM postgres:16

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl gnupg \
    && rm -rf /var/lib/apt/lists/*

COPY argus-backup.sh /usr/local/bin/argus-backup
RUN chmod 755 /usr/local/bin/argus-backup

# There is no /backups folder in here on purpose. If the bucket is not mounted,
# the run fails instead of storing the file in a container that is about to go.
ENTRYPOINT ["argus-backup"]
CMD ["backup"]
