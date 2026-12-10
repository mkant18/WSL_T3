# Launch the dedicated WSL_T3 Chrome profile in the interactive desktop session (WSL interop alone lands in session 0, invisible).
$a = New-ScheduledTaskAction -Execute 'C:\Program Files\Google\Chrome\Application\chrome.exe' -Argument "--remote-debugging-port=9333 --user-data-dir=$env:LOCALAPPDATA\wsl_t3\chrome-profile --no-first-run https://www.instagram.com/accounts/login/"
$p = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive
Register-ScheduledTask -TaskName wsl_t3_login -Action $a -Principal $p -Force | Out-Null
Start-ScheduledTask -TaskName wsl_t3_login
