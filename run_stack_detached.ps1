# run_stack_detached.ps1 - launch the Apex OCR stack detached, with a duplicate-supervisor guard.
# Used by the "ApexOCRStack-2am-oneshot" scheduled task and safe to run manually.
# Guard: if an ocr.py / start.ps1 supervisor is already running, do NOT launch a second one
# (multiple supervisors = duplicate workers = double-logged kill events - see memory
# restart-kills-children-not-supervisor).
$proj = 'g:\PycharmProjects\TesseractApexOCR'
Set-Location $proj

$running = @(Get-CimInstance Win32_Process | Where-Object { ($_.CommandLine -match 'ocr\.py|start\.ps1') -and ($_.CommandLine -notmatch 'run_stack_detached') })
if ($running.Count -gt 0) {
    Write-Output ("[{0}] stack already running ({1} procs) - not launching a second supervisor" -f (Get-Date -Format o), $running.Count)
    exit 0
}
# The process-list check above is blind to an ELEVATED stack (empty CommandLine from a
# non-elevated shell). start.ps1's PID file is visible across elevation -- check it BEFORE
# Start-Process below truncates logs\live_stack.out.
$pidFile = $proj + '\logs\stack.pid'
if (Test-Path $pidFile) {
    $owner = Get-Content $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($owner -match '^\d+$') {
        $proc = Get-Process -Id ([int]$owner) -ErrorAction SilentlyContinue
        if ($proc -and $proc.ProcessName -eq 'powershell') {
            Write-Output ("[{0}] stack already running (supervisor PID {1}, per stack.pid) - not launching" -f (Get-Date -Format o), $owner)
            exit 0
        }
    }
}

$args = @('-NoProfile','-ExecutionPolicy','Bypass','-File', ($proj + '\start.ps1'))
Start-Process powershell.exe -ArgumentList $args -WorkingDirectory $proj -RedirectStandardOutput ($proj + '\logs\live_stack.out') -RedirectStandardError ($proj + '\logs\live_stack.err') -WindowStyle Hidden
Write-Output ("[{0}] launched start.ps1 detached" -f (Get-Date -Format o))
