[CmdletBinding()]
param(
    [string]$HealthUrl = 'https://2-25-21-84.sslip.io/api/v1/health',
    [string]$AdminUrl = 'https://2-25-21-84.sslip.io/admin/login',
    [string]$DemoUrl = 'https://2-25-21-84.sslip.io/onssa',
    [string]$StateDirectory = (Join-Path $env:LOCALAPPDATA 'ChatbotDemoMonitor'),
    [switch]$NoNotification
)
$ErrorActionPreference = 'Stop'
New-Item -ItemType Directory -Force -Path $StateDirectory | Out-Null
$stateFile = Join-Path $StateDirectory 'state.json'
$logFile = Join-Path $StateDirectory 'events.log'
$previous = $null
if (Test-Path -LiteralPath $stateFile -PathType Leaf) {
    try { $previous = Get-Content -LiteralPath $stateFile -Raw | ConvertFrom-Json } catch {}
}
$targets = @(
    @{ key = 'api'; label = 'API'; url = $HealthUrl },
    @{ key = 'admin'; label = 'Administration'; url = $AdminUrl },
    @{ key = 'demo'; label = 'Démo ONSSA'; url = $DemoUrl }
)
$checks = [ordered]@{}
$messages = @()
$anyFailure = $false
$anyAlert = $false
$maxFailures = 0
foreach ($target in $targets) {
    $prior = $null
    if ($previous -and $previous.checks) { $prior = $previous.checks.($target.key) }
    # Preserve the existing API alert counter during the one-time state upgrade.
    if (-not $prior -and $target.key -eq 'api' -and $previous -and -not $previous.checks) { $prior = $previous }
    $failures = 0
    $wasAlerting = $false
    if ($prior) {
        try { $failures = [Math]::Max(0, [int]$prior.failures); $wasAlerting = [bool]$prior.alerting } catch {}
    }
    $healthy = $false
    try {
        if ($target.key -eq 'api') {
            $response = Invoke-RestMethod -Uri $target.url -Method Get -TimeoutSec 15
            $healthy = $response.status -eq 'healthy'
        } else {
            $response = Invoke-WebRequest -Uri $target.url -Method Get -TimeoutSec 15 -UseBasicParsing
            $healthy = $response.StatusCode -eq 200
        }
    } catch { # A local network failure may affect every target.
    }
    if ($healthy) { $failures = 0; $alerting = $false }
    else { $failures = [Math]::Min($failures + 1, 1000); $alerting = $failures -ge 2; $anyFailure = $true }
    if ($alerting) { $anyAlert = $true }
    $maxFailures = [Math]::Max($maxFailures, $failures)
    $checks[$target.key] = [ordered]@{ healthy = $healthy; failures = $failures; alerting = $alerting }
    if ($alerting -ne $wasAlerting) {
        if ($alerting) { $messages += "$($target.label) : deux échecs depuis ce PC. Vérifiez aussi votre connexion Internet." }
        else { $messages += "$($target.label) : le contrôle répond de nouveau depuis ce PC." }
    }
}
$state = [ordered]@{ checked_utc = [DateTime]::UtcNow.ToString('o'); failures = $maxFailures; alerting = $anyAlert; healthy = -not $anyFailure; checks = $checks }
$tempFile = Join-Path $StateDirectory ('state-' + [guid]::NewGuid().ToString('N') + '.tmp')
$state | ConvertTo-Json -Depth 5 -Compress | Set-Content -LiteralPath $tempFile -Encoding UTF8
Move-Item -LiteralPath $tempFile -Destination $stateFile -Force
foreach ($message in $messages) {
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
        } catch {
            Add-Content -LiteralPath $logFile -Encoding UTF8 -Value ("{0} Notification Windows indisponible." -f [DateTime]::UtcNow.ToString('o'))
        }
    }
}
if (-not $anyFailure) { Write-Output 'HEALTH_OK'; exit 0 }
Write-Output ("HEALTH_FAILED consecutive={0} alerting={1}" -f $maxFailures, $anyAlert)
exit 1
