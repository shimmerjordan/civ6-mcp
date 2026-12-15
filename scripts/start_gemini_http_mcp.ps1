<#
.SYNOPSIS
    Start Civ 6 MCP Advisor in Streamable HTTP + OAuth 2.0 mode for official Gemini App Custom Apps.
.EXAMPLE
    .\scripts\start_gemini_http_mcp.ps1
    .\scripts\start_gemini_http_mcp.ps1 -PublicUrl https://my-pc.tail1234.ts.net -Passcode "MyStrongSecret!2026"
#>
param(
    [int]$Port = 8765,
    [ValidateSet("compact", "readonly")]
    [string]$Profile = "compact",
    [string]$PublicUrl = "",
    [string]$Passcode = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$PyExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $PyExe)) {
    throw "Python venv not found at $PyExe. Run 'uv sync' first."
}

# Auto-detect Tailscale MagicDNS hostname when -PublicUrl is omitted
if (-not $PublicUrl) {
    $tsCmd = Get-Command tailscale -ErrorAction SilentlyContinue
    $tsExe = if ($tsCmd) { $tsCmd.Source } elseif (Test-Path "C:\Program Files\Tailscale\tailscale.exe") { "C:\Program Files\Tailscale\tailscale.exe" } else { $null }
    if ($tsExe) {
        try {
            $statusJson = & $tsExe status --json 2>$null | ConvertFrom-Json
            if ($statusJson.BackendState -eq "Running" -and $statusJson.Self.DNSName) {
                $dns = $statusJson.Self.DNSName.TrimEnd(".")
                $PublicUrl = "https://$dns"
                Write-Host "[Tailscale] Detected MagicDNS URL: $PublicUrl" -ForegroundColor Cyan
                Write-Host "[Tailscale] In a second terminal, expose port $Port on demand with:" -ForegroundColor Yellow
                Write-Host "    `"$tsExe`" funnel $Port" -ForegroundColor White
            }
        } catch {}
    }
}

if (-not $PublicUrl) {
    Write-Host "[Tip] No -PublicUrl passed and Tailscale is not active." -ForegroundColor Yellow
    Write-Host "      To connect official Gemini App (Custom apps), start an HTTPS tunnel first:" -ForegroundColor Yellow
    Write-Host "        Tailscale : tailscale funnel $Port  -> pass -PublicUrl https://<your-node>.ts.net" -ForegroundColor White
    Write-Host "        Cloudflare: cloudflared tunnel --url http://127.0.0.1:$Port -> pass -PublicUrl https://<xxx>.trycloudflare.com" -ForegroundColor White
    Write-Host "      Starting on local loopback http://127.0.0.1:$Port/mcp for now..." -ForegroundColor Cyan
}

$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

$argsList = @(
    "-m", "civ_mcp",
    "--transport", "streamable-http",
    "--profile", $Profile,
    "--host", "127.0.0.1",
    "--port", "$Port"
)
if ($PublicUrl) {
    $argsList += @("--public-url", $PublicUrl)
}
if ($Passcode) {
    $argsList += @("--passcode", $Passcode)
}

Write-Host "Starting Civ 6 MCP Advisor (Streamable HTTP | profile=$Profile)..." -ForegroundColor Green
& $PyExe @argsList
