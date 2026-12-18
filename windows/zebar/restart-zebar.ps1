# The main widget's get_lwm_workspaces.ps1 subscriber (and its lwm.exe child)
# inherits zebar.exe's handles, including the listening socket on 127.0.0.1:6124
# that serves widget assets. It outlives a killed Zebar and keeps that port
# held, so a relaunched Zebar's WebView hangs on a blank page while the bar
# window still reserves its app-bar space. The whole tree has to go.

$zebarExe = "C:\Program Files\glzr.io\Zebar\zebar.exe"
$leftoverPattern = 'get_lwm_workspaces\.ps1|lwm(\.exe)?"?\s+subscribe|com\.glzr\.zebar|\\zebar\\webview-cache\\'

function Get-Leftovers {
  Get-CimInstance Win32_Process |
    Where-Object { $_.CommandLine -match $leftoverPattern }
}

Get-Process zebar -ErrorAction SilentlyContinue | Stop-Process -Force

foreach ($proc in Get-Leftovers) {
  Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
}

$deadline = (Get-Date).AddSeconds(10)

while ((Get-Date) -lt $deadline) {
  $portHeld = Get-NetTCPConnection -LocalPort 6124 -State Listen -ErrorAction SilentlyContinue

  if (-not (Get-Leftovers) -and -not $portHeld) {
    break
  }

  Start-Sleep -Milliseconds 250
}

Start-Process $zebarExe
