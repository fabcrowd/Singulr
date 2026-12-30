#!/bin/sh
set -eu
umask 077
dir=${BACKUP_DIR:-/var/backups/singulr}
mkdir -p "$dir"
chmod 700 "$dir"
slot=$(date -u +%u)
tmp=$(mktemp "$dir/.singulr.XXXXXXXX")
trap 'rm -f "$tmp"' EXIT
docker exec singulr-db-1 pg_dump -U singulr -Fc singulr > "$tmp"
docker exec -i singulr-db-1 pg_restore --list < "$tmp" > /dev/null
mv -f "$tmp" "$dir/day-$slot.dump"
