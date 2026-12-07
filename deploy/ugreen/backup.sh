#!/bin/sh
# Daily backup for the CBS Portal containers: database dump plus attachment files.
# Usage: sh deploy/ugreen/backup.sh /path/to/backup/folder
# Schedule it daily from the NAS task scheduler. Keep the output off the NAS disk you back up
# from, or copy it to a second drive or cloud storage.
set -eu

DEST="${1:?Give a backup folder, e.g. /volume1/backups/cbs}"
STAMP="$(date +%Y-%m-%d_%H%M)"
PROJECT="${CBS_PROJECT:-cbs-portal}"
KEEP_DAYS="${CBS_BACKUP_KEEP_DAYS:-30}"

mkdir -p "$DEST"

# 1. Database (custom format, compressed).
docker exec cbs-portal-db pg_dump -U cbs -d cbs_portal -Fc > "$DEST/db_$STAMP.dump"

# 2. Attachments: copy the storage volume out as a tarball.
docker run --rm \
  -v "${PROJECT}_cbs_storage:/data:ro" \
  -v "$DEST:/backup" \
  alpine tar czf "/backup/attachments_$STAMP.tar.gz" -C /data .

# 3. Delete backups older than KEEP_DAYS.
find "$DEST" -name 'db_*.dump' -mtime +"$KEEP_DAYS" -delete
find "$DEST" -name 'attachments_*.tar.gz' -mtime +"$KEEP_DAYS" -delete

echo "Backup written to $DEST at $STAMP"
