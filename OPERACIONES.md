# Operación del agente de Pets Garden

- **URL pública:** https://agente.petsgardenpanama.com (panel: `/admin/`)
- **Servidor:** VPS `31.220.53.118` (compartido, Plesk + nginx). Acceso: `ssh -i $env:USERPROFILE\.ssh\vps_innov4te root@31.220.53.118`
- **Carpeta de la app:** `/var/www/vhosts/petsgardenpanama.com/agente.petsgardenpanama.com`
- **Servicio:** `petsgarden-agent` (systemd, uvicorn en 127.0.0.1:8000, nginx hace de proxy)
- **Stack:** Meta Cloud API (WhatsApp) + Gemini (IA) + SQLite (`agentkit.db`)

## Desplegar cambios

Desde la raíz del repo, en PowerShell:

```powershell
.\ops\deploy.ps1
```

Respalda código y base, sube `agent/` y `config/`, reinicia y verifica `/`. Si la verificación falla, restaura solo el código anterior. No toca `.env` ni `agentkit.db`.
Al reiniciar, las sesiones del panel `/admin` se cierran (hay que volver a entrar).

## Cambiar el comportamiento del bot (sin tocar código)

Edita `config/prompts.yaml` (textos, precios, respuestas guionadas) y despliega. Para cambiar de modelo o ajustar claves, edita el `.env` **en el servidor** y reinicia:

```bash
nano /var/www/vhosts/petsgardenpanama.com/agente.petsgardenpanama.com/.env
systemctl restart petsgarden-agent
```

## Revisar que todo esté bien

```bash
curl -s https://agente.petsgardenpanama.com/            # debe decir "status":"ok" y calidad GREEN
systemctl status petsgarden-agent
journalctl -u petsgarden-agent -f                       # logs en vivo (Ctrl+C para salir)
journalctl -u petsgarden-agent --no-pager | grep -E "ERROR|Traceback|No se pudo"
```

Si `status` sale `degradado`, el campo `conexion.detalle` dice por qué (normalmente el token de Meta venció o fue revocado).

## Respaldos

| Qué | Dónde (en el VPS) | Cuándo |
|---|---|---|
| Base `agentkit.db` | `/root/backups-pets/db/*.db.gz` | Diario 3:30 (cron), se conservan 30 días |
| Código + base antes de cada deploy | `/root/backups-pets/code/` y `/root/backups-pets/pre-deploy-*.db` | En cada deploy |
| `.env` | `/root/backups-pets/env-*.bak` | Manual |

Script del respaldo: `ops/backup-db.sh` (instalado en `/usr/local/bin/backup-pets-db.sh`). Log: `/var/log/backup-pets-db.log`.
**Pendiente recomendado:** copiar `/root/backups-pets/db` fuera del VPS (por ejemplo a Google Drive), porque hoy los respaldos viven en el mismo disco.

Restaurar la base:

```bash
systemctl stop petsgarden-agent
gunzip -c /root/backups-pets/db/agentkit-FECHA.db.gz > /var/www/vhosts/petsgardenpanama.com/agente.petsgardenpanama.com/agentkit.db
chown petsgardenpanama.com_f2m5ddfdyxc:psacln /var/www/vhosts/petsgardenpanama.com/agente.petsgardenpanama.com/agentkit.db
systemctl start petsgarden-agent
```

## Volver a una versión anterior del código

```bash
cd /var/www/vhosts/petsgardenpanama.com/agente.petsgardenpanama.com
tar xzf /root/backups-pets/code/code-FECHA.tgz && systemctl restart petsgarden-agent
```

## Monitoreo

Un cron en el VPS (`ops/monitor-bot.sh`, instalado en `/usr/local/bin/monitor-pets-bot.sh`) revisa `https://agente.petsgardenpanama.com/` cada 5 minutos. Si no responde `"status":"ok"` (caída, o token de Meta vencido), manda un correo a `reportes@it4nova.cloud` con asunto `[ALERTA]`, lo repite cada 6 horas mientras siga mal y avisa con `[OK]` cuando se recupera. Cambiar el destinatario: variable `TO` en el script.

Limitación: corre en el mismo VPS, así que **no detecta que todo el servidor se caiga**. Para eso, agregar además un monitor gratuito externo (UptimeRobot, tipo *Keyword*, texto `"status":"ok"`).

## Notas

- Las credenciales (Meta, Gemini, admin) viven solo en el `.env` del servidor; nunca van al repo.
- El historial vive en SQLite: no borrar `agentkit.db`.
- `/docs` está desactivado en producción (`ENVIRONMENT=production`).
