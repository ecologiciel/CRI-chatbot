[CmdletBinding()]
param(
    [string]$CliPath = (Join-Path $env:LOCALAPPDATA 'ChatbotDemoMonitor\bin\hostinger.exe'),
    [string]$ServerId = '2190583',
    [string]$Project = 'chatbot-demo',
    [string]$StateDirectory = (Join-Path $env:LOCALAPPDATA 'ChatbotDemoMonitor\workers'),
    [string]$FixturePath = '',
    [string]$RequireHealthFor = '',
    [switch]$NoNotification
)
$ErrorActionPreference = 'Stop'
$workers = @('ingestion-worker','purge-worker','learning-worker','dossier-import-worker',
    'dossier-outbox-worker','agent-reply-worker','whatsapp-inbox-worker')
$requiredHealthWorkers = @($RequireHealthFor -split ',' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
foreach ($worker in $requiredHealthWorkers) {
    if ($worker -notin $workers) { throw 'Unknown worker in RequireHealthFor' }
}

function Read-Containers {
    if ($FixturePath) { return Get-Content -LiteralPath $FixturePath -Raw -Encoding UTF8 }
    if (-not (Test-Path -LiteralPath $CliPath -PathType Leaf)) { throw 'CLI unavailable' }
    if ($ServerId -notmatch '^\d+$' -or $Project -notmatch '^[a-zA-Z0-9_-]+$') { throw 'Invalid monitor configuration' }
    $start = [System.Diagnostics.ProcessStartInfo]::new()
    $start.FileName = $CliPath
    $start.Arguments = "vps docker containers $ServerId $Project --format json"
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $process = [System.Diagnostics.Process]::new()
    $process.StartInfo = $start
    try {
        if (-not $process.Start()) { throw 'CLI start failed' }
        $outTask = $process.StandardOutput.ReadToEndAsync()
        $errTask = $process.StandardError.ReadToEndAsync()
        if (-not $process.WaitForExit(30000)) { $process.Kill(); throw 'CLI timeout' }
        $output = $outTask.GetAwaiter().GetResult()
        $null = $errTask.GetAwaiter().GetResult()
        if ($process.ExitCode -ne 0) { throw 'CLI request failed' }
        return $output
    } finally { $process.Dispose() }
}

New-Item -ItemType Directory -Force -Path $StateDirectory | Out-Null
$stateFile = Join-Path $StateDirectory 'state.json'
$logFile = Join-Path $StateDirectory 'events.log'
$previous = $null
if (Test-Path -LiteralPath $stateFile -PathType Leaf) {
    try { $previous = Get-Content -LiteralPath $stateFile -Raw | ConvertFrom-Json } catch {}
}
$outcome = 'unknown'
$unhealthy = @()
try {
    $raw = Read-Containers
    if (-not $raw.TrimStart().StartsWith('[')) { throw 'Unexpected container response' }
    $items = @(ConvertFrom-Json -InputObject $raw | ForEach-Object { $_ })
    if ($items.Count -eq 0) { throw 'Empty container listing' }
    foreach ($item in $items) {
        if (-not ($item.name -is [string]) -or -not ($item.state -is [string])) { throw 'Invalid container entry' }
    }
    foreach ($worker in $workers) {
        $containerPattern = '^' + [regex]::Escape("$Project-$worker-") + '[1-9][0-9]*$'
        $matched = @($items | Where-Object { $_.name -match $containerPattern })
        $failed = @($matched | Where-Object { $_.state -ne 'running' -or $_.health -eq 'unhealthy' -or ($worker -in $requiredHealthWorkers -and $_.health -ne 'healthy') })
        if ($matched.Count -eq 0 -or $failed.Count -gt 0) {
            $unhealthy += $worker
        }
    }
    $outcome = if ($unhealthy.Count) { 'worker_problem' } else { 'running' }
} catch { $outcome = 'unknown'; $unhealthy = @() }

$priorOutcome = if ($previous) { [string]$previous.outcome } else { '' }
$priorCount = if ($previous -and $priorOutcome -eq $outcome) { [int]$previous.consecutive } else { 0 }
$count = [Math]::Min($priorCount + 1, 1000)
$priorAlert = if ($previous) { [string]$previous.alert } else { '' }
$alert = if ($outcome -ne 'running' -and $count -ge 2) { $outcome } elseif ($outcome -eq 'running') { '' } else { $priorAlert }
$state = [ordered]@{checked_utc=[DateTime]::UtcNow.ToString('o');outcome=$outcome;consecutive=$count;alert=$alert;workers_with_problem=$unhealthy}
$tmp = Join-Path $StateDirectory ('state-' + [guid]::NewGuid().ToString('N') + '.tmp')
$state | ConvertTo-Json -Depth 5 -Compress | Set-Content -LiteralPath $tmp -Encoding UTF8
Move-Item -LiteralPath $tmp -Destination $stateFile -Force
if ($alert -ne $priorAlert) {
    $message = switch ($alert) {
        'worker_problem' { 'Un ou plusieurs workers sont absents, arrêtés ou ne présentent pas le contrôle de santé attendu. Vérifiez la plateforme.' }
        'unknown' { 'Contrôle Hostinger indisponible depuis ce poste ; vérifiez sa connexion et son accès.' }
        default { 'Le contrôle Hostinger des workers répond de nouveau.' }
    }
    Add-Content -LiteralPath $logFile -Encoding UTF8 -Value ("{0} {1}" -f [DateTime]::UtcNow.ToString('o'), $message)
    if (-not $NoNotification) {
        try {
            Add-Type -AssemblyName System.Windows.Forms
            Add-Type -AssemblyName System.Drawing
            $notification = New-Object System.Windows.Forms.NotifyIcon
            $notification.Icon = [System.Drawing.SystemIcons]::Information
            $notification.Visible = $true
            $notification.ShowBalloonTip(10000, 'Surveillance chatbot', $message, [System.Windows.Forms.ToolTipIcon]::Warning)
            Start-Sleep -Seconds 12
            $notification.Dispose()
        } catch { Add-Content -LiteralPath $logFile -Encoding UTF8 -Value 'Notification Windows indisponible.' }
    }
}
Write-Output "WORKER_MONITOR outcome=$outcome consecutive=$count alert=$alert"
if ($outcome -ne 'running') { exit 1 }
