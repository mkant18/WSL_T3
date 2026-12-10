# One shot, run from Windows PowerShell (NOT inside Claude Code: it restarts WSL and kills every WSL session):
#   powershell -ExecutionPolicy Bypass -File \\wsl.localhost\Ubuntu\home\micha\dev\wsl_t3\scripts\windows\restart_and_integrate.ps1
# (or from a plain WSL terminal:  powershell.exe -ExecutionPolicy Bypass -File "$(wslpath -w scripts/windows/restart_and_integrate.ps1)")
# 1) post_merge_setup.sh  (docker, boot task [UAC], MCP 'web', fallback hook; auto --skip-sync unless on main)
# 2) wsl --shutdown, relaunch, wait for systemd
# 3) post_integrate_check.sh in the fresh WSL so the docker group is really active
param([string]$Distro = 'Ubuntu', [string]$Repo = '', [switch]$DryRun)
$ErrorActionPreference = 'Stop'
if (-not $Repo) {
  if ($PSScriptRoot -match '^\\\\wsl(\.localhost|\$)\\([^\\]+)\\(.*)\\scripts\\windows$') { $Distro = $Matches[2]; $Repo = '/' + ($Matches[3] -replace '\\', '/') }
  else { throw "Pass -Repo /home/<you>/dev/wsl_t3 (could not infer it from $PSScriptRoot)" }
}
function W($cmd) { wsl.exe -d $Distro --cd $Repo -- bash -lc $cmd; if ($LASTEXITCODE -ne 0) { throw "failed (exit $LASTEXITCODE): $cmd" } }
Write-Host "== 1/3 integrate (${Distro}:$Repo)"
W "bash scripts/post_merge_setup.sh $(if ($DryRun) { '--dry-run' })"
if ($DryRun) { Write-Host 'dry run: not restarting WSL'; exit 0 }
Write-Host '== 2/3 restarting WSL'
wsl.exe --shutdown
Start-Sleep -Seconds 8
wsl.exe -d $Distro --exec /bin/true
$ready = $false
for ($i = 0; $i -lt 30 -and -not $ready; $i++) {
  $st = (wsl.exe -d $Distro --exec systemctl is-system-running 2>$null) -join ''
  if ($st -match 'running|degraded') { $ready = $true } else { Start-Sleep -Seconds 2 }
}
if (-not $ready) { throw 'WSL systemd did not come up in 60 s' }
Write-Host '== 3/3 verify in the fresh WSL'
W 'bash scripts/post_integrate_check.sh'
Write-Host 'Done. Restart Claude Code so new sessions load the web MCP and the hook.'
