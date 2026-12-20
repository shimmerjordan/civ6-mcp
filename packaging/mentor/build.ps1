# Build dist\CivMentor\CivMentor.exe (one folder; the target PC needs no Python).
# Usage (from anywhere):  powershell -ExecutionPolicy Bypass -File packaging\mentor\build.ps1
# Needs uv (https://docs.astral.sh/uv/). PyInstaller is pulled in for the build only.
$ErrorActionPreference = "Stop"
$root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
Set-Location $root

$uvArgs = @("run", "--extra", "gui", "--extra", "mentor", "--with", "pyinstaller>=6.11")
$dist = Join-Path $root "dist\CivMentor"
$tools = Join-Path $dist "tools"
$kept = Join-Path $root "build\kept-tools"

Write-Host "== icon"
& uv @uvArgs python packaging\mentor\make_icon.py
if ($LASTEXITCODE -ne 0) { throw "icon failed ($LASTEXITCODE)" }

# PyInstaller replaces dist\CivMentor: keep the tools downloaded next to the exe
# (the speech model, Qoder's command line) and put them back afterwards.
if (Test-Path $kept) { throw "$kept is left over from an interrupted build: move it back to $tools first" }
if (Test-Path $tools) {
    New-Item -ItemType Directory -Force (Split-Path $kept) | Out-Null
    Move-Item $tools $kept
}
try {
    Write-Host "== pyinstaller"
    & uv @uvArgs pyinstaller --noconfirm --clean --log-level WARN --distpath dist --workpath build\pyinstaller packaging\mentor\CivMentor.spec
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed ($LASTEXITCODE)" }
}
finally {
    if (Test-Path $kept) {
        New-Item -ItemType Directory -Force $dist | Out-Null
        Move-Item $kept $tools
    }
}

Write-Host "== self test"
$exe = Join-Path $dist "CivMentor.exe"
$report = Join-Path $root "build\civmentor-selftest.json"
Remove-Item $report -ErrorAction SilentlyContinue
$p = Start-Process -FilePath $exe -ArgumentList @("selftest", "--out", "`"$report`"") -Wait -PassThru
Get-Content $report -Encoding UTF8
if ($p.ExitCode -ne 0) { throw "self test failed ($($p.ExitCode)); see $report" }
$size = (Get-ChildItem $dist -Recurse -File | Where-Object { -not $_.FullName.StartsWith($tools) } | Measure-Object Length -Sum).Sum / 1MB
Write-Host ("OK: {0} ({1:N0} MB without tools)" -f $exe, $size)
