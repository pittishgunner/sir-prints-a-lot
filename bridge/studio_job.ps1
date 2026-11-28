<#
Drives a separate Bambu Studio window for the print bridge. Never touches the
user's own Studio windows (it starts its own process and only talks to that).
Writes one JSON object per line to stdout: {"step": ...} progress lines, then a
final {"ok": true|false, ...}.

  -Action prepare -File <3mf> [-TimeoutSlice 900]
      open the file in a new Studio, Slice plate, Print plate, read the
      "Send print job" dialog. Final line: {ok, pid, details{project, time,
      grams, printer, plate, warnings[], send_enabled}} or {ok:false, error, pid}
  -Action send -ProcessId <pid>
      press Send in that window's dialog, wait for the dialog to close.
      Final line: {ok, texts[]} or {ok:false, error, texts[]}
  -Action close -ProcessId <pid>
      end that Studio process (no save prompts; the user's project is not in it).
#>
param(
    [Parameter(Mandatory)] [ValidateSet('prepare', 'send', 'close')] [string]$Action,
    [string]$File,
    [int]$ProcessId,
    [string]$StudioExe = 'C:\Program Files\Bambu Studio\bambu-studio.exe',
    [int]$TimeoutSlice = 900
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'uia.ps1')

function Out-Json($obj) { [Console]::Out.WriteLine(($obj | ConvertTo-Json -Compress -Depth 6)); [Console]::Out.Flush() }
function Step($name) { Out-Json @{ step = $name } }
function Fail($msg, $extra = @{}) { Out-Json (@{ ok = $false; error = $msg; pid = $script:procId } + $extra); exit 1 }

function Main-Window([int]$id) {
    Get-StudioWindows $id | Where-Object { $_.Current.Name -match ' - BambuStudio$' -and $_.Current.Name -notmatch '^Untitled' } | Select-Object -First 1
}

# Any extra window (a question/error dialog) owned by our Studio: its texts.
function Dialog-Texts([int]$id, $main) {
    $texts = @()
    $wins = @(Get-StudioWindows $id | Where-Object { -not $main -or $_.Current.NativeWindowHandle -ne $main.Current.NativeWindowHandle })
    if ($main) {
        $cond = New-Object System.Windows.Automation.PropertyCondition($AE::ControlTypeProperty, [System.Windows.Automation.ControlType]::Window)
        $wins += @($main.FindAll([System.Windows.Automation.TreeScope]::Children, $cond))
    }
    foreach ($w in $wins) {
        if ($w.Current.Name -eq 'Send print job') { continue }
        $names = Get-Tree $w 10 | ForEach-Object { ($_ -replace "^\s*\w+ '", '' -replace "' \[.*$", '').Trim() } |
            Where-Object { $_ -and $_ -notin @('panel', 'control') }
        $texts += ("[" + $w.Current.Name + "] " + (($names | Select-Object -First 12) -join ' | '))
    }
    $texts
}

function Read-SendDialog($dlg) {
    $names = @(Get-Tree $dlg 16 | ForEach-Object {
        if ($_ -match "^\s*(\w+) '(.*)' \[") { [pscustomobject]@{ type = $Matches[1]; name = $Matches[2] } }
    } | Where-Object { $_.name -and $_.name -notin @('panel', 'control') })
    $time = ($names | Where-Object { $_.name -match '^(\d+d)?\s*(\d+h)?\s*\d+m(\d+s)?$|^\d+h$' } | Select-Object -First 1).name
    $grams = ($names | Where-Object { $_.name -match '^[\d.,]+\s*g$' } | Select-Object -First 1).name
    $send = Find-ByName $dlg 'Send' 16
    $label = @('Printer', 'Filament', 'Timelapse', 'Auto Bed Leveling', 'Send', 'Multi-color with external')
    $warn = @($names | Where-Object { $_.name.Length -gt 38 -or $_.name -match 'incompatib|insufficient|mismatch|not match|please|error|fail|warning|unsupported' } |
        ForEach-Object { ($_.name -replace '\s+', ' ').Trim() } | Where-Object { $_ -notin $label })
    $printer = $null
    $pIdx = [array]::IndexOf(@($names.name), 'Printer')
    if ($pIdx -ge 0 -and $pIdx + 1 -lt $names.Count) { $printer = $names[$pIdx + 1].name }
    @{
        project      = $names[0].name
        time         = $time
        grams        = $grams
        printer      = $printer
        warnings     = $warn
        send_enabled = [bool]($send -and $send.Current.IsEnabled)
    }
}

switch ($Action) {
    'prepare' {
        if (-not $File -or -not (Test-Path -LiteralPath $File)) { Fail "File not found: $File" }
        if ($File -notmatch '\.3mf$') { Fail "Not a .3mf file: $File" }
        Step 'opening'
        $p = Start-Process -FilePath $StudioExe -ArgumentList ('"' + $File + '"') -PassThru
        $script:procId = $p.Id
        $main = Wait-For { Main-Window $p.Id } 180 1000
        if (-not $main) {
            $t = Dialog-Texts $p.Id $null
            Fail ("Bambu Studio did not open the project within 3 min. " + ($t -join ' ; '))
        }
        Start-Sleep -Seconds 6   # project load finishes after the title changes
        $t = Dialog-Texts $p.Id $main
        if ($t) { Fail ("Bambu Studio asked something while opening: " + ($t -join ' ; ')) }

        Step 'slicing'
        $slice = Wait-For { $s = Find-ByName $main 'Slice plate'; if ($s -and $s.Current.IsEnabled) { $s } } 60 1000
        if (-not $slice) { Fail 'The "Slice plate" button was not available.' }
        Invoke-Click $slice
        $plate = Wait-For {
            $pp = Find-ByName $main 'Print plate'
            if ($pp -and $pp.Current.IsEnabled) { return $pp }
            $d = Dialog-Texts $p.Id $main
            if ($d) { return @{ dialog = $d } }
        } $TimeoutSlice 1500
        if (-not $plate) { Fail "Slicing did not finish within $([int]($TimeoutSlice/60)) min." }
        if ($plate -is [hashtable]) { Fail ("Bambu Studio reported while slicing: " + ($plate.dialog -join ' ; ')) }

        Step 'ready'
        Start-Sleep -Seconds 2
        Invoke-Click $plate
        $dlg = Wait-For { Find-ByName $main 'Send print job' 6 } 90 1000
        if (-not $dlg) {
            $t = Dialog-Texts $p.Id $main
            Fail ("The send dialog did not open. " + ($t -join ' ; '))
        }
        Start-Sleep -Seconds 4   # printer list and filament mapping fill in
        Out-Json @{ ok = $true; pid = $p.Id; details = (Read-SendDialog $dlg) }
    }
    'send' {
        $script:procId = $ProcessId
        $main = Main-Window $ProcessId
        if (-not $main) { Fail 'That Bambu Studio window is gone.' }
        $dlg = Find-ByName $main 'Send print job' 6
        if (-not $dlg) { Fail 'The send dialog is not open any more.' }
        $send = Find-ByName $dlg 'Send' 16
        if (-not $send -or -not $send.Current.IsEnabled) { Fail 'The Send button is not enabled.' }
        Step 'sending'
        Invoke-Click $send
        # The dialog shows upload progress and closes when the job is handed over.
        $closed = Wait-For { if (-not (Find-ByName $main 'Send print job' 6)) { $true } } 300 2000
        $texts = @()
        if (-not $closed) {
            $d = Find-ByName $main 'Send print job' 6
            if ($d) { $texts = @(Get-Tree $d 16 | Where-Object { $_ -match 'fail|error|timeout|retry|unable|cannot|success' }) }
            Fail 'The send dialog was still open after 5 min.' @{ texts = $texts }
        }
        $texts = Dialog-Texts $ProcessId $main
        Out-Json @{ ok = $true; texts = @($texts) }
    }
    'close' {
        $script:procId = $ProcessId
        $proc = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
        if ($proc -and $proc.ProcessName -eq 'bambu-studio') { Stop-Process -Id $ProcessId -Force; Start-Sleep -Seconds 2 }
        # Studio keeps a project backup per process and deletes it only on a
        # normal exit; remove the one our killed window left behind.
        Get-ChildItem (Join-Path $env:LOCALAPPDATA 'Temp\bamboo_model') -Directory -ErrorAction SilentlyContinue |
            ForEach-Object { Get-ChildItem $_.FullName -Directory -Filter "*#$ProcessId#*" -ErrorAction SilentlyContinue } |
            Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
        Out-Json @{ ok = $true }
    }
}
