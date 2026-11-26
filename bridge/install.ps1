# Sets up the Printer Share print bridge on this PC (run again after moving it):
#  - .venv with pystray + Pillow (tray icon, image checks), like Clawdmeter
#  - scheduled task "Printer Share - print bridge": at logon (1 min delay) and
#    every 5 min runs the base pythonw.exe with bridge.py. A copy that finds
#    the bridge already running exits at once (named mutex), so the 5-minute
#    run only matters after a crash or a failed start.
#  - removes the old HKCU Run entry (replaced by the task)
#  - starts it now
param([switch]$NoStart)
$ErrorActionPreference = 'Stop'
$here = $PSScriptRoot
# Python: local.json "python" (repo root), else the one on PATH.
$py = (Get-Content (Join-Path $here '..\local.json') -Raw -ErrorAction SilentlyContinue | ConvertFrom-Json).python
if (-not $py) { $py = (Get-Command python -ErrorAction Stop).Source }
$pyw = Join-Path (Split-Path $py) 'pythonw.exe'
if (-not (Test-Path "$here\.venv\Scripts\python.exe")) { & $py -m venv "$here\.venv" }
& "$here\.venv\Scripts\python.exe" -m pip install --quiet --disable-pip-version-check pystray Pillow

$name = 'Printer Share - print bridge'
$action = New-ScheduledTaskAction -Execute $pyw -Argument ('"' + (Join-Path $here 'bridge.py') + '"') -WorkingDirectory $here
$logon = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$logon.Delay = 'PT1M'
$every = New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes 5)
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $name -Action $action -Trigger @($logon, $every) -Settings $settings -Principal $principal `
    -Description 'Printer Share print bridge: sends queued prints via Bambu Studio, camera plate check, Claude session notifications.' -Force | Out-Null
"Task: $name"
Remove-ItemProperty -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run' -Name 'PrinterShareBridge' -ErrorAction SilentlyContinue
if (-not $NoStart) { Start-ScheduledTask -TaskName $name; "Started." }
