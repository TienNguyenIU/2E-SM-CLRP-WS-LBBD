param(
    [Parameter(Mandatory=$true)][string]$Data,
    [Parameter(Mandatory=$true)][ValidateRange(1,2147483647)][int]$WallSeconds,
    [ValidateRange(0,1024)][int]$Threads = 0,
    [ValidateRange(0,1.0)][double]$Gap = 0.000001,
    [string]$OutRoot = '', [string]$Python = '', [string]$LicenseFile = '',
    [string]$NodeFileDir = '', [double]$NodeFileStart = -1, [double]$SoftMemLimit = -1,
    [ValidateRange(0,3)][int]$NumericFocus = 2,
    [double]$FeasibilityTol = 1e-8, [double]$IntFeasTol = 1e-8,
    [int]$Seed = 0, [switch]$DryRun
)
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
if (-not $Python) { $Python = Join-Path $root '.venv\Scripts\python.exe' }
if (-not (Test-Path -LiteralPath $Python)) { throw 'Run setup_python_env.ps1 or pass -Python <absolute path>.' }
$Python = (Resolve-Path -LiteralPath $Python).Path
if ($LicenseFile) { $env:GRB_LICENSE_FILE = (Resolve-Path -LiteralPath $LicenseFile).Path }
elseif (-not $env:GRB_LICENSE_FILE) { foreach ($candidate in @('C:\opt\gurobi_wls.lic','C:\gurobi\gurobi.lic')) { if (Test-Path -LiteralPath $candidate) { $env:GRB_LICENSE_FILE=$candidate; break } } }
if (-not (Test-Path -LiteralPath $Data)) { $Data = Join-Path (Join-Path $root 'instances') $Data }
$Data = (Resolve-Path -LiteralPath $Data).Path
if (-not $OutRoot) { $OutRoot=Join-Path $root 'results' }
New-Item -ItemType Directory -Force -Path $OutRoot | Out-Null
$OutRoot=(Resolve-Path -LiteralPath $OutRoot).Path
if ($NodeFileDir) { New-Item -ItemType Directory -Force -Path $NodeFileDir | Out-Null; $NodeFileDir=(Resolve-Path -LiteralPath $NodeFileDir).Path }
$pre = @('--data',$Data,'--out-root',$OutRoot)
if ($NodeFileDir) { $pre+=@('--node-file-dir',$NodeFileDir) }
& $Python (Join-Path $root 'tools\preflight.py') @pre
if ($LASTEXITCODE -ne 0) { throw 'Preflight failed; no experiment started.' }
if ($DryRun) { return }
$stamp=(Get-Date -Format 'yyyyMMdd_HHmmss')+'_'+[guid]::NewGuid().ToString('N').Substring(0,8)
$out=Join-Path $OutRoot (([IO.Path]::GetFileNameWithoutExtension($Data))+'_'+$stamp)
New-Item -ItemType Directory -Path $out | Out-Null
$inv=[Globalization.CultureInfo]::InvariantCulture
$opts=@('--data',$Data,'--output',$out,'--time-limit',$WallSeconds,'--threads',$Threads,'--gap',$Gap.ToString($inv),'--numeric-focus',$NumericFocus,'--feasibility-tol',$FeasibilityTol.ToString($inv),'--int-feas-tol',$IntFeasTol.ToString($inv),'--seed',$Seed)
if ($NodeFileDir) { $opts+=@('--node-file-dir',$NodeFileDir) }
if ($NodeFileStart -ge 0) { $opts+=@('--node-file-start',$NodeFileStart.ToString($inv)) }
if ($SoftMemLimit -ge 0) { $opts+=@('--soft-mem-limit',$SoftMemLimit.ToString($inv)) }
Write-Host "[MILP] Results: $out"
& $Python (Join-Path $root 'tools\ws_supervise.py') --output $out --wall $WallSeconds -- $Python (Join-Path $root 'full_milp.py') @opts
if ($LASTEXITCODE -ne 0) { throw "Full MILP failed or interrupted. Saved results remain in $out" }
