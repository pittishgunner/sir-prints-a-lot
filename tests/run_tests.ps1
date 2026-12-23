# Offline tests against a throwaway MariaDB: never the live app or its data.
#
#   .\tests\run_tests.ps1            run tests/test_auth.py, test_plate.py, test_ledger.py, test_nozzles.py, test_swaps.py, test_projects.py, test_print_files.py, test_eta.py, test_import.py, test_orders.py, test_bridge_mac.py, test_mwfiles.py, test_convert.py, test_bambu.py, test_uploads.py, test_notify.py
#   .\tests\run_tests.ps1 -Preview   serve the login/account pages on http://127.0.0.1:8799 instead
#
# Uses the MariaDB install on this PC only for its programs: a separate
# server on port 3399 with its own data folder in tests\.scratch (git-ignored),
# stopped again at the end. The PC's own MariaDB server (port 3307) is not touched.
param([switch]$Preview)
$ErrorActionPreference = 'Stop'
$env:PYTHONIOENCODING = 'utf-8'      # test names contain non-ASCII signs (cp1252 consoles can't print them)
$Here = $PSScriptRoot
$Scratch = Join-Path $Here '.scratch'
# Any local MariaDB install (only its programs are used); Python: local.json "python", else the one on PATH.
$MariaBin = (Get-ChildItem 'C:\Program Files\MariaDB*\bin' -Directory | Select-Object -Last 1).FullName
$Py = (Get-Content (Join-Path $Here '..\local.json') -Raw -ErrorAction SilentlyContinue | ConvertFrom-Json).python
if (-not $Py) { $Py = (Get-Command python -ErrorAction Stop).Source }
$Data = Join-Path $Scratch 'mdb'
$Venv = Join-Path $Scratch 'venv'
New-Item -ItemType Directory -Force $Scratch | Out-Null

if (-not (Test-Path "$Venv\Scripts\python.exe")) {
    & $Py -m venv $Venv
    & "$Venv\Scripts\python.exe" -m pip install --quiet --disable-pip-version-check "aiohttp>=3.11,<4" "PyMySQL>=1.1,<2"
}
if (-not (Test-Path "$Data\my.ini")) {
    & "$MariaBin\mariadb-install-db.exe" "--datadir=$Data" --port=3399 --password=testroot | Out-Null
}
$server = Start-Process "$MariaBin\mariadbd.exe" -ArgumentList "--defaults-file=`"$Data\my.ini`"", '--innodb-buffer-pool-size=64M' `
    -WindowStyle Hidden -PassThru
try {
    for ($i = 0; $i -lt 30; $i++) {
        & "$MariaBin\mariadb-admin.exe" -h 127.0.0.1 -P 3399 -u root -ptestroot ping 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) { break }
        Start-Sleep -Milliseconds 500
    }
    if ($Preview) {
        "Preview on http://127.0.0.1:8799 (test admin: alex / changed-pass-xyz after a test run). Ctrl+C stops it."
        & "$Venv\Scripts\python.exe" (Join-Path $Here 'preview.py')
    } else {
        $code = 0
        foreach ($t in 'test_auth.py', 'test_plate.py', 'test_ledger.py', 'test_nozzles.py', 'test_swaps.py', 'test_projects.py', 'test_print_files.py', 'test_eta.py', 'test_import.py', 'test_orders.py', 'test_bridge_mac.py', 'test_mwfiles.py', 'test_convert.py', 'test_bambu.py', 'test_uploads.py', 'test_notify.py') {
            "### $t"
            & "$Venv\Scripts\python.exe" (Join-Path $Here $t)
            if ($LASTEXITCODE -ne 0) { $code = 1 }
        }
    }
} finally {
    & "$MariaBin\mariadb-admin.exe" -h 127.0.0.1 -P 3399 -u root -ptestroot shutdown 2>$null | Out-Null
    if (-not $server.HasExited) { $server.WaitForExit(10000) | Out-Null }
}
if (-not $Preview) { exit $code }
