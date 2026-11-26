# Copies the committed add-on (printer_share/) to Home Assistant's local add-ons share.
#
#   .\scripts\deploy.ps1            check, back up the share, copy what changed
#   .\scripts\deploy.ps1 -DryRun    only show what would change
#   .\scripts\deploy.ps1 -Force     deploy even if the share was changed by someone else
#
# Rules it enforces:
#   - printer_share/ must be committed (a deploy = a commit; it is tagged v<version>)
#   - config.yaml's version must be new (HA only offers an update for a new version)
#   - the share must still hold what we deployed last (.deployed), otherwise
#     another session changed it and you must look first (-Force skips this)
# Afterwards Home Assistant has to install it: Settings > Apps > Check for
# updates > Sir prints-a-lot > Update (Claude: ha_manage_app check_updates, then
# update local_printer_share), then check the app's log.
param([switch]$DryRun, [switch]$Force)
$ErrorActionPreference = 'Stop'
$Root = Split-Path $PSScriptRoot
$Src = Join-Path $Root 'printer_share'
$HaHost = (Get-Content (Join-Path $Root 'local.json') -Raw | ConvertFrom-Json).ha_host
if (-not $HaHost) { throw 'Set ha_host in local.json (repo root)' }
$Share = "\\$HaHost\addons\printer_share"
$StateFile = Join-Path $Root '.deployed'

function Get-Files($base) {
    Get-ChildItem $base -Recurse -File | Where-Object { $_.FullName -notmatch '\\__pycache__\\' } |
        ForEach-Object { $_.FullName.Substring($base.Length + 1).Replace('\', '/') }
}
# Line endings don't count (share copies edited over Samba may be CRLF).
function Get-Norm([byte[]]$bytes, [string]$rel) {
    if ($rel -match '\.(png|jpg|ico|webp)$') { return [Convert]::ToBase64String($bytes) }
    return ([Text.Encoding]::UTF8.GetString($bytes)) -replace "`r`n", "`n"
}
function Same($a, $b, $rel) { (Get-Norm $a $rel) -ceq (Get-Norm $b $rel) }

Push-Location $Root
try {
    $dirty = git status --porcelain -- printer_share
    if ($dirty -and -not $DryRun) { throw "printer_share/ has uncommitted changes; commit first:`n$dirty" }
    $head = (git rev-parse --short HEAD).Trim()
    $version = (Select-String -Path (Join-Path $Src 'config.yaml') -Pattern '^version:\s*"?([^"\s]+)').Matches[0].Groups[1].Value
    $shareVersion = (Select-String -Path (Join-Path $Share 'config.yaml') -Pattern '^version:\s*"?([^"\s]+)').Matches[0].Groups[1].Value
    "Repo: $version at $head   Share: $shareVersion"

    # Did anyone change the share since our last deploy?
    if (Test-Path $StateFile) {
        $last = (Get-Content $StateFile -Raw).Trim()
        $changed = @()
        foreach ($rel in Get-Files $Share) {
            $was = git show "${last}:addon/$rel" 2>$null
            if ($LASTEXITCODE -ne 0) { $changed += "$rel (not in $last)"; continue }
            $tmp = [IO.Path]::GetTempFileName()
            cmd /c "git show ${last}:addon/$rel > `"$tmp`"" | Out-Null
            if (-not (Same ([IO.File]::ReadAllBytes($tmp)) ([IO.File]::ReadAllBytes((Join-Path $Share $rel))) $rel)) { $changed += $rel }
            Remove-Item $tmp
        }
        if ($changed) {
            "The share differs from the last deploy ($last):"; $changed | ForEach-Object { "  $_" }
            if (-not $Force) { throw "Someone else changed the share. Look at it (or use -Force)." }
        }
    } else { "No .deployed yet: skipping the 'changed by someone else' check." }

    $copy = @(); $gone = @()
    foreach ($rel in Get-Files $Src) {
        $dst = Join-Path $Share $rel
        if (-not (Test-Path $dst) -or -not (Same ([IO.File]::ReadAllBytes((Join-Path $Src $rel))) ([IO.File]::ReadAllBytes($dst)) $rel)) { $copy += $rel }
    }
    $srcSet = @(Get-Files $Src)
    foreach ($rel in Get-Files $Share) { if ($srcSet -notcontains $rel) { $gone += $rel } }
    if (-not $copy -and -not $gone) { "Nothing to deploy."; return }
    "To copy:"; $copy | ForEach-Object { "  $_" }
    if ($gone) { "On the share but not in the repo (left alone, remove by hand if obsolete):"; $gone | ForEach-Object { "  $_" } }
    if ($DryRun) { return }
    if ($version -eq $shareVersion) { throw "config.yaml still says $version (same as the share): bump the version first." }

    $backup = Join-Path $Root "backups\printer_share_${shareVersion}_$(Get-Date -Format yyyyMMdd_HHmm)"
    Copy-Item $Share $backup -Recurse
    Get-ChildItem $backup -Recurse -Directory -Filter __pycache__ | Remove-Item -Recurse -Force
    "Backup: $backup"
    foreach ($rel in $copy) {
        $dst = Join-Path $Share $rel
        New-Item -ItemType Directory -Force (Split-Path $dst) | Out-Null
        Copy-Item (Join-Path $Src $rel) $dst -Force
    }
    Set-Content $StateFile $head
    git tag -f "v$version" | Out-Null
    "Copied $($copy.Count) file(s); tagged v$version. Now: HA > Apps > Check for updates > Sir prints-a-lot > Update, then check its log."
} finally { Pop-Location }
