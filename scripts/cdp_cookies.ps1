# Windows-side: dump all cookies from a Chrome instance's DevTools endpoint as JSON (stdout).
param([int]$Port = 9333)
$ErrorActionPreference = 'Stop'
$v = (Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$Port/json/version" -TimeoutSec 10).Content | ConvertFrom-Json
$ws = New-Object System.Net.WebSockets.ClientWebSocket
$ws.ConnectAsync([Uri]$v.webSocketDebuggerUrl, [Threading.CancellationToken]::None).Wait()
$msg = [Text.Encoding]::UTF8.GetBytes('{"id":1,"method":"Storage.getCookies"}')
$ws.SendAsync([ArraySegment[byte]]$msg, 'Text', $true, [Threading.CancellationToken]::None).Wait()
$buf = New-Object byte[] 65536; $sb = New-Object Text.StringBuilder
do { $r = $ws.ReceiveAsync([ArraySegment[byte]]$buf, [Threading.CancellationToken]::None).Result
     [void]$sb.Append([Text.Encoding]::UTF8.GetString($buf, 0, $r.Count)) } until ($r.EndOfMessage)
$ws.Dispose()
$sb.ToString()
