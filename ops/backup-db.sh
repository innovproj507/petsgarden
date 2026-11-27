#!/bin/bash
# Respaldo diario de la base del agente de Pets Garden. Se instala en el VPS (ver OPERACIONES.md).
# Usa el .backup de sqlite3: es consistente aunque el agente este escribiendo.
set -euo pipefail
APP=/var/www/vhosts/petsgardenpanama.com/agente.petsgardenpanama.com
DEST=/root/backups-pets/db
KEEP_DAYS=30
mkdir -p "$DEST"
OUT="$DEST/agentkit-$(date +%Y%m%d-%H%M%S).db"
sqlite3 "$APP/agentkit.db" ".backup '$OUT'"
gzip "$OUT"
find "$DEST" -name 'agentkit-*.db.gz' -mtime +$KEEP_DAYS -delete
echo "$(date -Is) respaldo ok: $OUT.gz ($(du -h "$OUT.gz" | cut -f1))"
