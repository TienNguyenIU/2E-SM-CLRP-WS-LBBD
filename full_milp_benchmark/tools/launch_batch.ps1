param(
    [Parameter(Mandatory=$true)][string]$Plan,
    [Parameter(Mandatory=$true)][string]$OutRoot,
    [string]$Python = '',
    [string]$LicenseFile = '',
    [string]$NodeFileDir = '',
    [string]$BapcodRoot = '',
    [string]$BapcodPython = ''
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
if (-not $Python) {
    $Python = @((Join-Path $root '.venv\Scripts\python.exe')) |
        Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
    if (-not $Python) { $cmd = Get-Command python.exe -ErrorAction SilentlyContinue; if ($cmd) { $Python = $cmd.Source } }
}
if (-not $Python) { throw 'Python not found: set -Python or run setup_python_env.ps1' }
$Python = (Resolve-Path -LiteralPath $Python).Path
$Plan = (Resolve-Path -LiteralPath $Plan).Path
New-Item -ItemType Directory -Force -Path $OutRoot | Out-Null
$OutRoot = (Resolve-Path -LiteralPath $OutRoot).Path
$script = Join-Path $root 'tools\run_experiments.py'
$opts = @('--plan',$Plan,'--out-root',$OutRoot)
if (-not $LicenseFile -and $env:GRB_LICENSE_FILE -and (Test-Path -LiteralPath $env:GRB_LICENSE_FILE)) { $LicenseFile=$env:GRB_LICENSE_FILE }
if ($NodeFileDir) { New-Item -ItemType Directory -Force -Path $NodeFileDir | Out-Null }
foreach ($pair in @(@('LicenseFile','--license-file'),@('NodeFileDir','--node-file-dir'),@('BapcodRoot','--bapcod-root'),@('BapcodPython','--bapcod-python'))) {
    $v = Get-Variable -Name $pair[0] -ValueOnly
    if ($v) { $opts += @($pair[1], (Resolve-Path -LiteralPath $v).Path) }
}
& $Python $script @opts --check-plan
if ($LASTEXITCODE -ne 0) { throw 'Batch plan invalid; nothing started.' }
if ($LicenseFile) { $env:GRB_LICENSE_FILE = (Resolve-Path -LiteralPath $LicenseFile).Path }
$pre=@('--out-root',$OutRoot)
if ($NodeFileDir) { $pre+=@('--node-file-dir',$NodeFileDir) }
& $Python (Join-Path $root 'tools\preflight.py') @pre
if ($LASTEXITCODE -ne 0) { throw 'Install requirements.txt (psutil) in the selected Python environment.' }
$stamp = (Get-Date -Format 'yyyyMMdd_HHmmss') + '_' + [guid]::NewGuid().ToString('N').Substring(0,8)
$logdir = Join-Path $OutRoot ('launch_' + $stamp)
New-Item -ItemType Directory -Path $logdir | Out-Null
function Quote([string]$s) { return '"' + $s + '"' }
$parts = @((Quote $script)) + @($opts | ForEach-Object { Quote $_ })
$cmdline = 'cmd.exe /c ""' + $Python + '" ' + ($parts -join ' ') + ' > "' + (Join-Path $logdir 'batch.log') + '" 2> "' + (Join-Path $logdir 'batch.err') + '""'
$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = $cmdline; CurrentDirectory = $root }
if ($r.ReturnValue -ne 0) { throw "Win32_Process.Create failed ($($r.ReturnValue))" }
Set-Content -LiteralPath (Join-Path $logdir 'launcher_pid.txt') -Value $r.ProcessId -Encoding ASCII
Write-Host "Sequential batch launched: launcher pid=$($r.ProcessId); log directory=$logdir; result root=$OutRoot"
