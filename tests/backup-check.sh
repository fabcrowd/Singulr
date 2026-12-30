#!/bin/sh
set -eu
work=$(mktemp -d)
export PATH="$work:$PATH" BACKUP_DIR="$work/backups"
cat > "$work/docker" <<'EOF'
#!/bin/sh
case "$*" in
  'exec singulr-db-1 pg_dump -U singulr -Fc singulr')
    echo data
    [ "${FAIL:-}" != dump ] ;;
  'exec -i singulr-db-1 pg_restore --list')
    grep -qx data && [ "${FAIL:-}" != check ] ;;
  *) exit 2 ;;
esac
EOF
chmod 700 "$work/docker"
sh deploy/backup.sh
set -- "$BACKUP_DIR"/day-*.dump
test "$#" = 1
grep -qx data "$1"
test "$(stat -c %a "$1")" = 600
test "$(stat -c %a "$BACKUP_DIR")" = 700
echo previous > "$1"
for fail in dump check; do
    if FAIL=$fail sh deploy/backup.sh; then exit 1; fi
    grep -qx previous "$1"
done
echo "Backup and failure checks passed"
