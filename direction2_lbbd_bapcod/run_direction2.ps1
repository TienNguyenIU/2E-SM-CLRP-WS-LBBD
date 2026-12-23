param(
    [string]$Data = 'instance_3_2_4_15_3.json',
    [ValidateRange(60,604800)][int]$WallSeconds = 25200,
    [ValidateRange(1e-12,1.0)][double]$Gap = 0.000001,
    [ValidateRange(0,86400)][double]$SpWall = 0,
    [ValidateRange(0,256)][int]$NativeWorkers = 0,
    [ValidateRange(0,4096)][double]$NativeMemoryGB = 0,
    [ValidateRange(0,256)][int]$LpWorkers = 0,
    [ValidateRange(0,256)][int]$MasterThreads = 0,
    [ValidateRange(1,20)][int]$Threads = 2,
    [string]$LicenseFile = '',
    [switch]$KeepNativeLogs,
    [ValidateRange(1,1e9)][double]$ElasticPenalty = 100000,
    [string]$OutRoot = '',
    [string]$Python = '',
    [string]$NativeExe = '',
    [string]$CplexBin = '',
    [string]$BoostLib = '',
    [switch]$DryRun
)
$ErrorActionPreference = 'Stop'
$here = $PSScriptRoot
$inv = [System.Globalization.CultureInfo]::InvariantCulture
if (-not $Python) {
    $Python = @((Join-Path $here '.venv\Scripts\python.exe'),
                (Join-Path $here '..\.venv\Scripts\python.exe'),
                (Join-Path $here '..\..\gurobi-project\.venv\Scripts\python.exe')) |
        Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
    if (-not $Python) {
        $cmd = Get-Command python.exe -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($cmd) { $Python = $cmd.Source }
    }
    if (-not $Python) { throw "Python not found: run setup_python_env.ps1 here, or set -Python" }
}
if (-not (Test-Path -LiteralPath $Python)) {
    throw "Python not found: $Python (set -Python to the venv that has gurobipy and numpy)"
}
$Python = (Resolve-Path -LiteralPath $Python).Path
foreach ($paramName in @('LicenseFile','NativeExe','CplexBin','BoostLib')) {
    $v = Get-Variable -Name $paramName -ValueOnly
    if ($v) { Set-Variable -Name $paramName -Value (Resolve-Path -LiteralPath $v).Path }
}
Write-Host "[DIRECTION2] Python: $Python"
if (-not (Test-Path -LiteralPath $Data)) {
    $cand = Join-Path $here ('instances\' + $Data)
    if (-not (Test-Path -LiteralPath $cand)) { throw "Instance not found: $Data" }
    $Data = $cand
}
$dataPath = (Resolve-Path -LiteralPath $Data).Path
$common = @('--data', $dataPath, '--wall', $WallSeconds, '--threads', $Threads,
            '--elastic-penalty', $ElasticPenalty.ToString($inv), '--gap', $Gap.ToString($inv),
            '--native-workers', $NativeWorkers, '--native-memory-gb', $NativeMemoryGB.ToString($inv),
            '--lp-workers', $LpWorkers, '--master-threads', $MasterThreads)
if ($SpWall -gt 0) { $common += @('--sp-wall', $SpWall.ToString($inv)) }
if ($LicenseFile) { $common += @('--license-file', $LicenseFile) }
if ($NativeExe) { $common += @('--native-exe', $NativeExe) }
if ($CplexBin) { $common += @('--native-cplex-bin', $CplexBin) }
if ($BoostLib) { $common += @('--native-boost-lib', $BoostLib) }
$spText = if ($SpWall -gt 0) { '{0} s (-SpWall)' -f $SpWall.ToString($inv) } else {
    '{0} s (auto)' -f [math]::Min(3000, [math]::Max(900, [math]::Round($WallSeconds / 86.4, 3))).ToString($inv) }
Write-Host "[DIRECTION2] Instance: $dataPath"
Write-Host ("[DIRECTION2] Time limit {0} s; stop at gap {1} or the time limit (unlimited retries)." -f
            $WallSeconds, $Gap.ToString($inv))
Write-Host (("[DIRECTION2] Base budgets: IP-SP {0}, LP-SP 240 s, Master 60 s; x2 per (t,s) after an " +
             "uncertified attempt. Elastic penalty {1}; V2 + V4 + monotone cuts (always on).") -f
            $spText, $ElasticPenalty.ToString($inv))
if ($DryRun) {
    & $Python (Join-Path $here 'run_direction2.py') --check @common
    exit $LASTEXITCODE
}
$stamp = (Get-Date -Format 'yyyyMMdd_HHmmss') + '_' + [guid]::NewGuid().ToString('N').Substring(0,8)
$name = [IO.Path]::GetFileNameWithoutExtension($dataPath)
if (-not $OutRoot) { $OutRoot = Join-Path $here 'results' }
New-Item -ItemType Directory -Path $OutRoot -Force | Out-Null
$OutRoot = (Resolve-Path -LiteralPath $OutRoot).Path
$runDir = Join-Path $OutRoot ($name + '_' + $stamp)
New-Item -ItemType Directory -Path $runDir -Force | Out-Null
$args2 = @((Join-Path $here 'run_direction2.py'), '--solve', '--output', $runDir) + $common
if ($KeepNativeLogs) { $args2 += @('--native-keep-dir', (Join-Path $runDir 'native')) }
Write-Host "[DIRECTION2] Results:  $runDir"
& $Python (Join-Path $here 'tools\ws_supervise.py') --output $runDir --wall $WallSeconds -- $Python @args2
if ($LASTEXITCODE -ne 0) { throw "Direction 2 run failed. See $runDir\error.json (or the [PREFLIGHT_FAILED] line above)" }
