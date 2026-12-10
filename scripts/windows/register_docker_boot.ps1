# Registers 'WSL_T3 Docker Boot' in Windows Task Scheduler (beside 'Boot WSL2 T3Code'). Self-elevates (UAC). Log: %TEMP%\wsl_t3_docker_boot.log
# At boot +45 s: start the WSL distro's docker.service (it is also systemd-enabled, so this is belt and braces).
# Idempotent (-Force). Remove: Unregister-ScheduledTask 'WSL_T3 Docker Boot' -Confirm:$false
param([string]$Distro = 'Ubuntu')
$log = Join-Path $env:TEMP 'wsl_t3_docker_boot.log'
$me = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
  $copy = Join-Path $env:TEMP 'wsl_t3_register_docker_boot.ps1'; Copy-Item $PSCommandPath $copy -Force
  Start-Process powershell.exe -Verb RunAs -Wait -ArgumentList "-NoProfile -ExecutionPolicy Bypass -File `"$copy`" -Distro `"$Distro`""
  if (Get-ScheduledTask -TaskName 'WSL_T3 Docker Boot' -ErrorAction SilentlyContinue) { 'WSL_T3 Docker Boot: registered'; exit 0 }
  "WSL_T3 Docker Boot: NOT registered (UAC declined or error; see $log)"; exit 1
}
Start-Transcript -Path $log -Force | Out-Null
try {
  $a = New-ScheduledTaskAction -Execute 'wsl.exe' -Argument "-d $Distro -u root --exec /bin/sh -c `"systemctl start docker.service`""
  $t = New-ScheduledTaskTrigger -AtStartup; $t.Delay = 'PT45S'
  $p = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType S4U -RunLevel Highest
  $s = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -StartWhenAvailable
  Register-ScheduledTask -TaskName 'WSL_T3 Docker Boot' -Action $a -Trigger $t -Principal $p -Settings $s -Force | Out-Null
  'registered'
} finally { Stop-Transcript | Out-Null }
