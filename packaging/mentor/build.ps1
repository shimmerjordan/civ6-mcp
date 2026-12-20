# Build dist\CivMentor\CivMentor.exe (one folder; the target PC needs no Python).
# Usage (from anywhere):  powershell -ExecutionPolicy Bypass -File packaging\mentor\build.ps1
# Needs uv (https://docs.astral.sh/uv/). PyInstaller is pulled in for the build only.
$ErrorActionPreference = "Stop"
$root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
Set-Location $root

$uvArgs = @("run", "--extra", "gui", "--extra", "mentor", "--with", "pyinstaller>=6.11")

Write-Host "== icon"
& uv @uvArgs python packaging\mentor\make_icon.py
if ($LASTEXITCODE -ne 0) { throw "icon failed ($LASTEXITCODE)" }

Write-Host "== pyinstaller"
& uv @uvArgs pyinstaller --noconfirm --clean --log-level WARN --distpath dist --workpath build\pyinstaller packaging\mentor\CivMentor.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed ($LASTEXITCODE)" }

Write-Host "== self test"
$exe = Join-Path $root "dist\CivMentor\CivMentor.exe"
$report = Join-Path $root "build\civmentor-selftest.json"
Remove-Item $report -ErrorAction SilentlyContinue
$p = Start-Process -FilePath $exe -ArgumentList @("selftest", "--out", "`"$report`"") -Wait -PassThru
Get-Content $report -Encoding UTF8
if ($p.ExitCode -ne 0) { throw "self test failed ($($p.ExitCode)); see $report" }
$size = (Get-ChildItem (Join-Path $root "dist\CivMentor") -Recurse | Measure-Object Length -Sum).Sum / 1MB
Write-Host ("OK: {0} ({1:N0} MB)" -f $exe, $size)
