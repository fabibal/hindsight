#!/bin/bash
# Daily local snapshot of data/ (gitignored, so auto_backup.sh never covers it).
# Excludes bulky reproducible/derived dirs. Keeps the newest 14. Installed as:
#   45 3 * * * ~/pilot_trader/scripts/backup_data.sh >> ~/pilot_trader/backup_data.log 2>&1
set -eu
ts() { date -u '+%Y-%m-%d %H:%M:%S UTC'; }
SRC="${HOME}/pilot_trader"
DEST="${HOME}/backups/pilot_trader_data"
KEEP=14
mkdir -p "${DEST}"; chmod 700 "${DEST}"
out="${DEST}/pilot_trader_data_$(date -u +%Y%m%d).tar.zst"
tmp="${out}.part"
tar -C "${SRC}" --zstd -cf "${tmp}" \
    --exclude=data/coin_signals --exclude=data/cache --exclude=data/video_frames \
    --exclude=data/backups --exclude='data/*.lock' data
tar --zstd -tf "${tmp}" >/dev/null          # fail (set -e) on a corrupt archive
chmod 600 "${tmp}"; mv "${tmp}" "${out}"
ls -1t "${DEST}"/pilot_trader_data_*.tar.zst | tail -n +$((KEEP + 1)) | xargs -r rm --
echo "$(ts) SUCCESS: ${out} ($(du -h "${out}" | cut -f1))"
