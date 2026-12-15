@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_gemini_http_mcp.ps1" %*
pause
endlocal
