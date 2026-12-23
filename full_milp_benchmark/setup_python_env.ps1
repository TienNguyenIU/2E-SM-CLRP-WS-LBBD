param(
    [string]$BasePython = '',
    [string]$VenvDir = '',
    [string]$RequirementsFile = ''
)
$ErrorActionPreference = 'Stop'
$here = $PSScriptRoot
if (-not $VenvDir) { $VenvDir = Join-Path $here '.venv' }
if (-not $BasePython) {
    $py = Get-Command py.exe -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($py) {
        $BasePython = (& $py.Source -3 -c "import sys; print(sys.executable)" | Select-Object -Last 1)
        if ($LASTEXITCODE -ne 0) { throw 'Python launcher failed' }
    } else {
        $cmd = Get-Command python.exe -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($cmd) { $BasePython = $cmd.Source }
    }
}
if (-not $BasePython -or -not (Test-Path -LiteralPath $BasePython)) {
    throw "No Python found: install Python 3.13 (python.org) or pass -BasePython"
}
if ($VenvDir -like '*OneDrive*') {
    Write-Warning "$VenvDir is inside OneDrive: the environment has thousands of files to sync. Consider -VenvDir outside OneDrive."
}
Write-Host "[SETUP] base Python: $BasePython"
& $BasePython -m venv $VenvDir
if ($LASTEXITCODE -ne 0) { throw "venv creation failed" }
$venvPy = Join-Path $VenvDir 'Scripts\python.exe'
& $venvPy -m pip install --upgrade pip
if (-not $RequirementsFile) { $RequirementsFile = Join-Path $here 'requirements.txt' }
& $venvPy -m pip install -r $RequirementsFile
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
& $venvPy -c "import gurobipy, numpy, psutil, sys; print('[SETUP] OK: Python', sys.version.split()[0], 'gurobipy', gurobipy.gurobi.version(), 'numpy', numpy.__version__)"
if ($LASTEXITCODE -ne 0) { throw "Python dependency import check failed" }
Write-Host "[SETUP] environment: $venvPy"
Write-Host "[SETUP] next: powershell -ExecutionPolicy Bypass -File run_full_milp.ps1 -Data instance_3_2_4_15_3.json -WallSeconds 3600 -DryRun"
