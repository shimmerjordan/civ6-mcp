@echo off
setlocal
cd /d "%~dp0.."
if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" -m civ_mcp.gui
) else if exist ".venv\Scripts\python.exe" (
    start "" ".venv\Scripts\python.exe" -m civ_mcp.gui
) else (
    uv run --no-sync python -m civ_mcp.gui
)
endlocal
