# Despliega el agente al VPS. Uso (desde la raiz del repo):  .\ops\deploy.ps1
# Hace: respaldo del codigo y la base -> sube agent/ y config/ -> reinicia -> verifica /
# Si la verificacion falla, restaura el codigo anterior automaticamente.
# NUNCA sube .env ni agentkit.db (son del servidor).
$ErrorActionPreference = 'Stop'
$key  = "$env:USERPROFILE\.ssh\vps_innov4te"
$host_ = 'root@31.220.53.118'
$app  = '/var/www/vhosts/petsgardenpanama.com/agente.petsgardenpanama.com'
$ts   = Get-Date -Format 'yyyyMMdd-HHmmss'
$sshOpts = @('-i', $key, '-o', 'BatchMode=yes')

Set-Location (Split-Path $PSScriptRoot -Parent)
if (git status --porcelain) { Write-Warning 'Hay cambios sin commit; se despliega lo que esta en disco.' }

Write-Host '1/4 Respaldo en el servidor...'
$cmd = "mkdir -p /root/backups-pets/code && cd $app && tar czf /root/backups-pets/code/code-$ts.tgz agent config requirements.txt && sqlite3 agentkit.db '.backup /root/backups-pets/pre-deploy-$ts.db' && ls -la /root/backups-pets/code/code-$ts.tgz /root/backups-pets/pre-deploy-$ts.db"
ssh @sshOpts $host_ $cmd

Write-Host '2/4 Subiendo codigo...'
$tmp = Join-Path $env:TEMP "agent-$ts.tgz"
tar --exclude=__pycache__ -czf $tmp agent config requirements.txt
scp @sshOpts $tmp "${host_}:/tmp/agent-$ts.tgz"
Remove-Item $tmp
ssh @sshOpts $host_ "cd $app && tar xzf /tmp/agent-$ts.tgz && rm /tmp/agent-$ts.tgz && chown -R petsgardenpanama.com_f2m5ddfdyxc:psacln agent config requirements.txt && venv/bin/pip install -q -r requirements.txt 2>&1 | tail -2"

Write-Host '3/4 Reiniciando...'
ssh @sshOpts $host_ "systemctl restart petsgarden-agent; sleep 6; systemctl is-active petsgarden-agent"

Write-Host '4/4 Verificando...'
$h = ssh @sshOpts $host_ "curl -s -m 15 http://127.0.0.1:8000/"
Write-Host $h
if ($h -notmatch '"status":"ok"') {
  Write-Warning 'FALLO la verificacion: restaurando codigo anterior...'
  ssh @sshOpts $host_ "cd $app && tar xzf /root/backups-pets/code/code-$ts.tgz && systemctl restart petsgarden-agent && sleep 5 && curl -s -m 15 http://127.0.0.1:8000/"
  exit 1
}
Write-Host 'Deploy OK.' -ForegroundColor Green
