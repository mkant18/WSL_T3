# Registers 'WSL_T3 Docker Boot' in Windows Task Scheduler (beside 'Boot WSL2 T3Code'). Self-elevates (UAC).
# At boot, +45 s: start WSL's docker.service and warm the pinned image's layers. Idempotent (-Force). Remove: Unregister-ScheduledTask 'WSL_T3 Docker Boot' -Confirm:$false
$me = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
  Start-Process powershell.exe -Verb RunAs -Wait -ArgumentList "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`""
  if (Get-ScheduledTask -TaskName 'WSL_T3 Docker Boot' -ErrorAction SilentlyContinue) { 'WSL_T3 Docker Boot: registered'; exit 0 } else { 'WSL_T3 Docker Boot: NOT registered (UAC declined?)'; exit 1 }
}
$a = New-ScheduledTaskAction -Execute 'wsl.exe' -Argument '-d Ubuntu -u root --exec /bin/sh -c "systemctl start docker.service"'
$t = New-ScheduledTaskTrigger -AtStartup; $t.Delay = 'PT45S'
$p = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType S4U -RunLevel Highest
$s = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -StartWhenAvailable
Register-ScheduledTask -TaskName 'WSL_T3 Docker Boot' -Action $a -Trigger $t -Principal $p -Settings $s -Force | Out-Null
'WSL_T3 Docker Boot: registered'
