@echo off
setlocal
cd /d "%~dp0.."
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -m civ_mcp --transport streamable-http --profile compact --host 127.0.0.1 --port 8765 --no-auth %*
) else (
    uv run --no-sync python -m civ_mcp --transport streamable-http --profile compact --host 127.0.0.1 --port 8765 --no-auth %*
)
pause
endlocal
