param([switch]$SkipInstall, [switch]$SkipTests)
$ErrorActionPreference='Stop'
$Base=Split-Path -Parent $PSScriptRoot
Set-Location $Base
$Python=Join-Path $Base '.venv\Scripts\python.exe'
if(-not (Test-Path -LiteralPath $Python)) {
    & py.exe -3.12 -m venv (Join-Path $Base '.venv')
    if($LASTEXITCODE -ne 0){throw 'Python 3.12 is required to build the app'}
}
if(-not $SkipInstall){
    $Deps=if(Test-Path -LiteralPath 'requirements-lock.txt'){'requirements-lock.txt'}else{'requirements-build.txt'}
    & $Python -m pip install --disable-pip-version-check -r $Deps
    if($LASTEXITCODE -ne 0){throw 'Dependency installation failed'}
}
& $Python -X utf8 scripts\prepare-assets.py
if($LASTEXITCODE -ne 0){throw 'Official dependency preparation failed'}
if(-not $SkipTests){
    & $Python -X utf8 -m unittest discover -s tests -v
    if($LASTEXITCODE -ne 0){throw 'Windows integration tests failed'}
}
& $Python -X utf8 scripts\build.py --skip-assets
if($LASTEXITCODE -ne 0){throw 'Windows package build failed'}
