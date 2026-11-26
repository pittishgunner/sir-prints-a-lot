# Mirrors shareable print files (3MF/STL) from this PC to Home Assistant's
# share, where the Printer Share app offers them for download. Folder and HA
# address: share_source and ha_host in the repo's local.json.
# Run every 15 minutes by the "Printer Share - mirror print files" scheduled
# task (as the logged-on user, so the saved \\<ha_host> credentials apply).
#
# Never mirrored:
#   - folders named orig, src_dl, __pycache__ (downloaded originals, caches)
#   - a folder that contains a file named .noshare, when that file is empty
#   - files listed by name, one per line, in a folder's .noshare file
# The target is a mirror: files removed here (or newly excluded) are removed
# from the share too.

$ErrorActionPreference = 'Stop'
$Local = Get-Content (Join-Path $PSScriptRoot '..\local.json') -Raw | ConvertFrom-Json
if (-not $Local.ha_host -or -not $Local.share_source) { throw 'Set ha_host and share_source in local.json (repo root)' }
$Source = $Local.share_source
$Target = "\\$($Local.ha_host)\share\printer_files"
$LogDir = Join-Path $env:LOCALAPPDATA 'PrinterShare'
$Log = Join-Path $LogDir 'mirror.log'

New-Item -ItemType Directory -Force $LogDir | Out-Null

$excludeDirs = @('orig', 'src_dl', '__pycache__')
$excludeFiles = @()
foreach ($marker in Get-ChildItem -Path $Source -Recurse -Force -Filter '.noshare' -File) {
    $names = @(Get-Content $marker.FullName | ForEach-Object { $_.Trim() } | Where-Object { $_ -and -not $_.StartsWith('#') })
    if ($names.Count -eq 0) {
        $excludeDirs += $marker.DirectoryName
    } else {
        $excludeFiles += $names | ForEach-Object { Join-Path $marker.DirectoryName $_ }
    }
}

$rcArgs = @($Source, $Target, '*.3mf', '*.stl', '/MIR', '/R:1', '/W:5', '/NP', "/LOG:$Log", '/XD') + $excludeDirs
if ($excludeFiles.Count) { $rcArgs += @('/XF') + $excludeFiles }
& robocopy.exe @rcArgs | Out-Null
$code = $LASTEXITCODE
# robocopy: 0-7 = success (with or without copies), 8+ = failure
if ($code -ge 8) {
    Add-Content $Log "FAILED with robocopy exit code $code"
    exit 1
}

# /MIR never purges excluded paths, so remove anything excluded later on.
function Get-TargetPath([string]$path) { $Target + $path.Substring($Source.Length) }
$stale = @()
$stale += $excludeDirs | Where-Object { [IO.Path]::IsPathRooted($_) } | ForEach-Object { Get-TargetPath $_ }
$stale += $excludeFiles | ForEach-Object { Get-TargetPath $_ }
$stale += Get-ChildItem -Path $Target -Recurse -Directory -Force |
    Where-Object { $excludeDirs -contains $_.Name } | ForEach-Object { $_.FullName }
foreach ($path in $stale) {
    if (Test-Path -LiteralPath $path) {
        Remove-Item -LiteralPath $path -Recurse -Force -Confirm:$false
        Add-Content $Log "Removed excluded: $path"
    }
}
exit 0
