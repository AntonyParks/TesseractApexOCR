# start.ps1 — Launch and auto-restart ocr.py, api.py, and Cloudflare Tunnel
# Run from the project root: .\start.ps1
#
# Requirements:
#   - cloudflared.exe must be on PATH or in the project root
#     Download: https://github.com/cloudflare/cloudflared/releases/latest
#     (Windows AMD64: cloudflared-windows-amd64.exe → rename to cloudflared.exe)

$Python    = "$PSScriptRoot\.venv\Scripts\python.exe"
$OcrScript = "$PSScriptRoot\ocr.py"
$ApiScript = "$PSScriptRoot\api.py"

# ── Single-supervisor lock ──────────────────────────────────────────────────
# A process-list guard cannot see an ELEVATED supervisor from a non-elevated shell (its
# CommandLine and ExecutablePath read as empty), which is how two stacks ran in parallel on
# 2026-08-30. A PID file works across elevation: Get-Process -Id can always see the process.
$PidFile = "$PSScriptRoot\logs\stack.pid"
if (Test-Path $PidFile) {
    $owner = Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($owner -match '^\d+$' -and $owner -ne "$PID") {
        $proc = Get-Process -Id ([int]$owner) -ErrorAction SilentlyContinue
        if ($proc -and $proc.ProcessName -eq 'powershell') {
            Write-Host "[supervisor] another stack is running (PID $owner) - exiting." -ForegroundColor Yellow
            exit 0
        }
    }
}
New-Item -ItemType Directory -Force -Path "$PSScriptRoot\logs" | Out-Null
Set-Content -Path $PidFile -Value $PID

# Vercel credentials / .env are no longer needed here: the named tunnel gives a stable API
# hostname, so NEXT_PUBLIC_API_URL is set once in Vercel and never patched per-restart. The Python
# processes still read .env directly via config.py.

# Find cloudflared — project root first, then PATH
$Cloudflared = "$PSScriptRoot\cloudflared.exe"
if (-not (Test-Path $Cloudflared)) {
    $cmd = Get-Command cloudflared -ErrorAction SilentlyContinue
    if ($cmd) { $Cloudflared = $cmd.Source } else { $Cloudflared = $null }
}
if (-not $Cloudflared) {
    Write-Host "[tunnel] cloudflared.exe not found. Download from:" -ForegroundColor Red
    Write-Host "  https://github.com/cloudflare/cloudflared/releases/latest" -ForegroundColor Red
    Write-Host "  Place cloudflared.exe in the project root or on PATH." -ForegroundColor Red
}

# ── api.py background job ──────────────────────────────────────────────────
$apiJob = Start-Job -ScriptBlock {
    param($py, $script, $dir)
    Set-Location $dir
    while ($true) {
        & $py $script
        Start-Sleep -Seconds 10
    }
} -ArgumentList $Python, $ApiScript, $PSScriptRoot -Name "apex-api"
Write-Host "[api] Started (job id $($apiJob.Id))" -ForegroundColor Cyan

# ── Cloudflare named tunnel -> stable https://api.apex-elo.com ─────────────
# The named tunnel apex-api routes api.apex-elo.com -> localhost:8080 with a PERMANENT hostname
# (config: ~/.cloudflared/config.yml, creds: ~/.cloudflared/<uuid>.json). Because the URL never
# changes, Vercel's NEXT_PUBLIC_API_URL is set ONCE and needs no per-restart patch/redeploy. This
# replaced the old quick tunnel, whose throwaway URL rotated every launch and required PATCHing
# Vercel + hitting a deploy hook here (which silently broke when the frontend repo was reconciled).
if ($Cloudflared) {
    $tunnelJob = Start-Job -ScriptBlock {
        param($cf)
        while ($true) {
            & $cf tunnel run apex-api 2>&1
            Start-Sleep -Seconds 10
        }
    } -ArgumentList $Cloudflared -Name "apex-tunnel"
    Write-Host "[tunnel] Started named tunnel apex-api -> https://api.apex-elo.com (job id $($tunnelJob.Id))" -ForegroundColor Cyan
}

# ── ocr.py foreground with auto-restart ───────────────────────────────────
try {
    while ($true) {
        Write-Host "[ocr] Starting..." -ForegroundColor Cyan
        & $Python $OcrScript
        Write-Host "[ocr] Exited. Restarting in 10s..." -ForegroundColor Yellow
        Start-Sleep -Seconds 10
    }
} finally {
    Write-Host "Shutting down..." -ForegroundColor Yellow
    Stop-Job $apiJob;    Remove-Job $apiJob
    if ($Cloudflared) { Stop-Job $tunnelJob; Remove-Job $tunnelJob }
}
