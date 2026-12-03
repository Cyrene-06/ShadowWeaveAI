[CmdletBinding()]
param(
    [string]$WebOrigins = '*'
)

$ErrorActionPreference = 'Stop'
$RepoRoot = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $RepoRoot '.venv\Scripts\python.exe'
$PreviewDir = Join-Path $RepoRoot 'artifacts\public-preview'
$LocalUrl = 'http://127.0.0.1:8000'
$Processes = @()
$SavedEnv = @{}

if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw 'Python environment missing. From the repo root run: py -3.12 -m venv .venv; .venv\Scripts\python.exe -m pip install -e .'
}
if (Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue) {
    throw 'Port 8000 is already in use. Stop the existing listener before starting the public preview.'
}

New-Item -ItemType Directory -Path $PreviewDir -Force | Out-Null
$PreviewEnv = @{
    APP_ENV = 'staging'
    MOCK_AI = 'true'
    ENABLE_PHASE_ONE_REPLAY = 'false'
    WEB_ORIGINS = $WebOrigins
    ARTIFACT_DIR = $PreviewDir
    DATABASE_URL = 'sqlite:///' + ((Join-Path $PreviewDir 'preview.sqlite3') -replace '\\', '/')
    JWT_SECRET = $null
}

Push-Location -LiteralPath $RepoRoot
try {
    foreach ($Name in $PreviewEnv.Keys) {
        $SavedEnv[$Name] = [Environment]::GetEnvironmentVariable($Name, 'Process')
        [Environment]::SetEnvironmentVariable($Name, $PreviewEnv[$Name], 'Process')
    }

    & $Python -c "import importlib.util, sys; sys.exit(importlib.util.find_spec('websockets') is None)"
    if ($LASTEXITCODE -ne 0) {
        & $Python -m pip install -e .
        if ($LASTEXITCODE -ne 0) { throw 'Unable to install the API WebSocket dependency.' }
    }

    $CloudflaredCommand = Get-Command cloudflared.exe -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($CloudflaredCommand) {
        $Cloudflared = $CloudflaredCommand.Source
    } else {
        $Architecture = if ($env:PROCESSOR_ARCHITEW6432) {
            $env:PROCESSOR_ARCHITEW6432
        } else {
            $env:PROCESSOR_ARCHITECTURE
        }
        $Asset = switch ($Architecture) {
            'AMD64' { 'cloudflared-windows-amd64.exe' }
            'ARM64' { 'cloudflared-windows-amd64.exe' } # Windows x64 emulation
            'x86' { 'cloudflared-windows-386.exe' }
            default { throw "Unsupported Windows architecture $Architecture." }
        }
        $Cloudflared = Join-Path $PreviewDir 'cloudflared.exe'
        if (-not (Test-Path -LiteralPath $Cloudflared -PathType Leaf)) {
            Write-Host 'Downloading cloudflared from the official Cloudflare GitHub release...'
            $Download = "$Cloudflared.download"
            Invoke-WebRequest -UseBasicParsing -Uri "https://github.com/cloudflare/cloudflared/releases/latest/download/$Asset" -OutFile $Download
            Move-Item -LiteralPath $Download -Destination $Cloudflared
        }
    }

    & $Python -m alembic upgrade head
    if ($LASTEXITCODE -ne 0) { throw 'Alembic migration failed.' }

    $ApiLog = Join-Path $PreviewDir 'uvicorn.stderr.log'
    $Api = Start-Process -FilePath $Python -ArgumentList @(
        '-m', 'uvicorn', 'sw_api.app:app', '--host', '127.0.0.1', '--port', '8000',
        '--proxy-headers', '--forwarded-allow-ips=127.0.0.1', '--no-access-log'
    ) -RedirectStandardError $ApiLog -WindowStyle Hidden -PassThru
    $Processes += $Api

    $Ready = $false
    $Deadline = [DateTime]::UtcNow.AddSeconds(30)
    while ([DateTime]::UtcNow -lt $Deadline) {
        if ($Api.HasExited) { throw "API exited. See $ApiLog." }
        try {
            $Health = Invoke-WebRequest -UseBasicParsing -Uri "$LocalUrl/api/v1/health" -TimeoutSec 2
            if ($Health.StatusCode -eq 200) {
                $Ready = $true
                break
            }
        } catch {
            Start-Sleep -Milliseconds 300
        }
    }
    if (-not $Ready) { throw "API health check timed out. See $ApiLog." }

    $WorkerLog = Join-Path $PreviewDir 'worker.stderr.log'
    $Worker = Start-Process -FilePath $Python -ArgumentList @('-m', 'sw_worker.media_jobs') -RedirectStandardError $WorkerLog -WindowStyle Hidden -PassThru
    $Processes += $Worker

    # An explicit empty config keeps personal named-tunnel settings out of the preview.
    $Config = Join-Path $PreviewDir 'quick-tunnel.yaml'
    Set-Content -LiteralPath $Config -Value '{}' -Encoding Ascii
    $TunnelLog = Join-Path $PreviewDir 'cloudflared.stderr.log'
    $Tunnel = Start-Process -FilePath $Cloudflared -ArgumentList @(
        'tunnel', '--config', ('"{0}"' -f $Config), '--no-autoupdate', '--url', $LocalUrl
    ) -RedirectStandardError $TunnelLog -WindowStyle Hidden -PassThru
    $Processes += $Tunnel

    $PublicUrl = $null
    $Deadline = [DateTime]::UtcNow.AddSeconds(60)
    while ([DateTime]::UtcNow -lt $Deadline) {
        if ($Api.HasExited) { throw "API exited. See $ApiLog." }
        if ($Worker.HasExited) { throw "Media worker exited. See $WorkerLog." }
        if ($Tunnel.HasExited) { throw "Cloudflare Quick Tunnel exited. See $TunnelLog." }
        $Output = Get-Content -LiteralPath $TunnelLog -Raw
        if ($Output -match 'https://[a-z0-9-]+\.trycloudflare\.com') {
            $PublicUrl = $Matches[0]
            try {
                $Health = Invoke-WebRequest -UseBasicParsing -Uri "$PublicUrl/api/v1/health" -TimeoutSec 3
                if ($Health.StatusCode -eq 200) { break }
            } catch {
                # The public hostname can be assigned before the tunnel is connected.
            }
        }
        $PublicUrl = $null
        Start-Sleep -Milliseconds 300
    }
    if (-not $PublicUrl) { throw "Public health check timed out. See $TunnelLog." }

    Write-Host ""
    Write-Host "HTTPS API: $PublicUrl/api/v1"
    Write-Host "Swagger:   $PublicUrl/docs"
    Write-Host "WSS:       $($PublicUrl -replace '^https:', 'wss:')/ws/projects/{project_id}/shooting"
    Write-Host 'Press Ctrl+C to stop the preview.'
    while (-not $Tunnel.HasExited -and -not $Api.HasExited -and -not $Worker.HasExited) {
        Start-Sleep -Seconds 1
    }
    throw "A preview process exited. See $ApiLog, $WorkerLog and $TunnelLog."
} finally {
    foreach ($Process in $Processes) {
        if (-not $Process.HasExited) {
            Stop-Process -InputObject $Process -ErrorAction SilentlyContinue
        }
        $Process.Dispose()
    }
    foreach ($Name in $SavedEnv.Keys) {
        [Environment]::SetEnvironmentVariable($Name, $SavedEnv[$Name], 'Process')
    }
    Pop-Location
}
