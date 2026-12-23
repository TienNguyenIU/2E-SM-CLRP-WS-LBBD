param(
    [string]$Instance = 'instance_5_4_8_15_5.json',
    [ValidateRange(0,604800)][int]$WallSeconds = 0,
    [datetime]$Until = (Get-Date -Hour 19 -Minute 55 -Second 0),
    [double]$Gap = 0.000001,
    [double]$SpWall = 0,
    [int]$Workers = 0,
    [double]$NativeMemoryGB = 0,
    [int]$LpWorkers = 0,
    [int]$MasterThreads = 0,
    [double]$ElasticPenalty = 100000,
    [string]$OutRoot = '',
    [string]$Python = '',
    [string]$LicenseFile = '',
    [string]$NativeExe = '',
    [string]$CplexBin = '',
    [string]$BoostLib = ''
)
$ErrorActionPreference = 'Stop'
$inv = [System.Globalization.CultureInfo]::InvariantCulture
$d2 = Split-Path -Parent $PSScriptRoot
if (-not $OutRoot) {
    $OutRoot = if ($d2 -match '\\OneDrive') { 'C:\opt\capstone_runs' } else { Join-Path $d2 'results' }
}
if (-not $Python) {
    $Python = @((Join-Path $d2 '.venv\Scripts\python.exe'),
                (Join-Path $d2 '..\.venv\Scripts\python.exe'),
                (Join-Path $d2 '..\..\gurobi-project\.venv\Scripts\python.exe')) |
        Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
    if (-not $Python) {
        $cmd = Get-Command python.exe -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($cmd) { $Python = $cmd.Source }
    }
    if (-not $Python) { throw "Python not found: run setup_python_env.ps1 in $d2, or set -Python" }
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
$data = $Instance
if (-not (Test-Path -LiteralPath $data)) { $data = Join-Path $d2 ('instances\' + $Instance) }
if (-not (Test-Path -LiteralPath $data)) { throw "Instance not found: $Instance" }
$data = (Resolve-Path -LiteralPath $data).Path
$wall = if ($WallSeconds -gt 0) { $WallSeconds } else { [int]($Until - (Get-Date)).TotalSeconds }
if ($wall -lt 300) { throw "Time limit below 5 minutes ($wall s); set -WallSeconds or a later -Until" }
$stamp = (Get-Date -Format 'yyyyMMdd_HHmmss') + '_' + [guid]::NewGuid().ToString('N').Substring(0,8)
$name = [IO.Path]::GetFileNameWithoutExtension($data) -replace '^instance_', ''
$gapText = $Gap.ToString($inv)

function Start-Detached([string]$cmdLine, [string]$cwd) {
    $r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
        CommandLine = $cmdLine; CurrentDirectory = $cwd }
    if ($r.ReturnValue -ne 0) { throw "Win32_Process.Create failed ($($r.ReturnValue)): $cmdLine" }
    return $r.ProcessId
}

function Quote([string]$s) { return '"' + $s + '"' }

$opts = @('--data', (Quote $data), '--wall', $wall, '--threads', 2, '--gap', $gapText,
          '--elastic-penalty', $ElasticPenalty.ToString($inv), '--native-workers', $Workers,
          '--native-memory-gb', $NativeMemoryGB.ToString($inv),
          '--lp-workers', $LpWorkers, '--master-threads', $MasterThreads)
if ($SpWall -gt 0) { $opts += @('--sp-wall', $SpWall.ToString($inv)) }
if ($LicenseFile) { $opts += @('--license-file', (Quote $LicenseFile)) }
if ($NativeExe) { $opts += @('--native-exe', (Quote $NativeExe)) }
if ($CplexBin) { $opts += @('--native-cplex-bin', (Quote $CplexBin)) }
if ($BoostLib) { $opts += @('--native-boost-lib', (Quote $BoostLib)) }

$checkArgs = @((Join-Path $d2 'run_direction2.py'), '--check') + ($opts | ForEach-Object { $_ -replace '^"(.*)"$', '$1' })
& $Python @checkArgs
if ($LASTEXITCODE -ne 0) { throw "Preflight failed (see [PREFLIGHT_FAILED] above); nothing was started." }

New-Item -ItemType Directory -Path $OutRoot -Force | Out-Null
$OutRoot = (Resolve-Path -LiteralPath $OutRoot).Path
$out = Join-Path $OutRoot ("long_{0}_d2_{1}" -f $name, $stamp)
New-Item -ItemType Directory -Force -Path $out | Out-Null
$runArgs = @((Quote (Join-Path $d2 'run_direction2.py')), '--solve', '--output', (Quote $out)) + $opts
$superviseArgs = @((Quote (Join-Path $d2 'tools\ws_supervise.py')), '--output', (Quote $out), '--wall', $wall, '--', (Quote $Python)) + $runArgs
$cmd = 'cmd.exe /c ""' + $Python + '" ' + ($superviseArgs -join ' ') + ' > "' + (Join-Path $out 'console.log') +
       '" 2> "' + (Join-Path $out 'console.err') + '""'
$procId = Start-Detached $cmd $d2
Set-Content -LiteralPath (Join-Path $out 'launcher_pid.txt') -Value $procId -Encoding ASCII
Write-Host "direction 2 (gap=$gapText): launcher pid=$procId wall=$wall s out=$out"
