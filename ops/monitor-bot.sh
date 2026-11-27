#!/bin/bash
# Monitor del agente de Pets Garden. Corre por cron cada 5 minutos en el VPS.
# Avisa por correo cuando el bot cae o queda "degradado" (por ejemplo token de Meta vencido),
# y cuando se recupera. Mientras siga mal, repite el aviso cada 6 horas.
# Limitacion: corre en el mismo VPS, asi que no detecta la caida total del servidor.
URL="${URL:-https://agente.petsgardenpanama.com/}"
TO="reportes@it4nova.cloud"
STATE="${STATE:-/var/tmp/petsgarden-monitor.state}"
REMIND=21600   # segundos entre recordatorios

body=$(curl -s -m 20 "$URL" || true)
if echo "$body" | grep -q '"status":"ok"'; then now=ok; else now=fail; fi

prev=ok; last=0
[ -f "$STATE" ] && read -r prev last < "$STATE"
t=$(date +%s)

enviar() {
  { echo "To: $TO"; echo "From: monitor@srv.it4nova.cloud"; echo "Subject: $1"; echo
    echo "$2"; echo; echo "Respuesta del health check:"; echo "${body:-<sin respuesta>}"
    echo; echo "Revisar: journalctl -u petsgarden-agent -n 50 --no-pager"; } | ${SENDMAIL:-/usr/sbin/sendmail -t}
}

if [ "$now" = fail ]; then
  # Reintento antes de alarmar, para no avisar por un parpadeo
  sleep 20; body=$(curl -s -m 20 "$URL" || true)
  echo "$body" | grep -q '"status":"ok"' && now=ok
fi

if [ "$now" = fail ]; then
  if [ "$prev" = ok ] || [ $((t-last)) -ge $REMIND ]; then
    enviar "[ALERTA] Bot de Pets Garden con problemas" "El agente de WhatsApp de Pets Garden no responde bien ($URL)."
    echo "fail $t" > "$STATE"
  fi
else
  if [ "$prev" = fail ]; then
    enviar "[OK] Bot de Pets Garden recuperado" "El agente de WhatsApp de Pets Garden volvio a la normalidad."
  fi
  echo "ok $t" > "$STATE"
fi
