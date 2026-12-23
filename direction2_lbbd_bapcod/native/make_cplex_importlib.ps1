param(
    [string]$Dll = (Join-Path $PSScriptRoot 'bin\cplex2220.dll'),
    [string]$OutDir = (Join-Path $PSScriptRoot 'third_party\cplex'),
    [string]$VsDevCmd = ''
)
$ErrorActionPreference = 'Stop'
if (-not $VsDevCmd) {
    $vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
    $vs = & $vswhere -latest -prerelease -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
    $VsDevCmd = Join-Path $vs 'Common7\Tools\VsDevCmd.bat'
}
if (-not (Test-Path -LiteralPath $VsDevCmd)) { throw "VsDevCmd.bat not found: $VsDevCmd" }
if (-not (Test-Path -LiteralPath $Dll)) { throw "CPLEX DLL not found: $Dll" }
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
$exports = Join-Path $OutDir 'cplex2220_exports.txt'
$def = Join-Path $OutDir 'cplex2220.def'
$lib = Join-Path $OutDir 'cplex2220.lib'
cmd /c "`"$VsDevCmd`" -arch=amd64 >nul && dumpbin /nologo /exports `"$Dll`" > `"$exports`""
if ($LASTEXITCODE -ne 0) { throw 'dumpbin failed' }
# dumpbin export table rows: ordinal hint RVA name
$names = Get-Content -LiteralPath $exports | ForEach-Object {
    if ($_ -match '^\s+\d+\s+[0-9A-F]+\s+[0-9A-F]{8}\s+(\S+)') { $Matches[1] }
} | Sort-Object -Unique
if ($names.Count -lt 100) { throw "Unexpected export count $($names.Count)" }
@('LIBRARY cplex2220', 'EXPORTS') + ($names | ForEach-Object { "    $_" }) |
    Set-Content -LiteralPath $def -Encoding ascii
cmd /c "`"$VsDevCmd`" -arch=amd64 >nul && lib /nologo /def:`"$def`" /machine:x64 /out:`"$lib`""
if ($LASTEXITCODE -ne 0) { throw 'lib /def failed' }
Write-Host "[CPLEX] import library: $lib ($($names.Count) exports)"
