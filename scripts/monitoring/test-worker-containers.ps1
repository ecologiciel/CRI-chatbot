$ErrorActionPreference = 'Stop'
$dir = Join-Path $env:TEMP ('worker-monitor-test-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $dir | Out-Null
$fixture = Join-Path $dir 'containers.json'
$stateDir = Join-Path $dir 'state'
$script = Join-Path $PSScriptRoot 'check-worker-containers.ps1'
$names = @('ingestion-worker','purge-worker','learning-worker','dossier-import-worker',
    'dossier-outbox-worker','agent-reply-worker','whatsapp-inbox-worker')
function Write-Fixture([string]$stopped) {
    $items = @($names | ForEach-Object {
        @{name="chatbot-demo-$_-1";state=$(if ($_ -eq $stopped) {'exited'} else {'running'});health=''}
    })
    ConvertTo-Json -InputObject $items -Depth 3 -Compress | Set-Content -LiteralPath $fixture -Encoding UTF8
}
function Run-Check {
    & powershell.exe -NoProfile -NonInteractive -File $script -FixturePath $fixture -StateDirectory $stateDir -NoNotification | Out-Null
    return Get-Content -LiteralPath (Join-Path $stateDir 'state.json') -Raw | ConvertFrom-Json
}
Write-Fixture ''
$s = Run-Check
if ($s.outcome -ne 'running' -or $s.alert) { throw 'Healthy fixture failed' }
# Une deuxième instance en défaut doit être signalée même si la première fonctionne.
$items = @(Get-Content -LiteralPath $fixture -Raw | ConvertFrom-Json | ForEach-Object { $_ })
$items += @{name='chatbot-demo-ingestion-worker-2';state='running';health='unhealthy'}
ConvertTo-Json -InputObject $items -Depth 3 -Compress | Set-Content -LiteralPath $fixture -Encoding UTF8
$s = Run-Check
if ($s.outcome -ne 'worker_problem' -or @($s.workers_with_problem) -notcontains 'ingestion-worker') { throw 'Unhealthy replica not detected' }
Write-Fixture ''
$s = Run-Check
if ($s.outcome -ne 'running') { throw 'Replica recovery failed' }
Write-Fixture 'ingestion-worker'
$s = Run-Check
if ($s.outcome -ne 'worker_problem' -or $s.alert) { throw 'First failure should not alert' }
$s = Run-Check
if ($s.alert -ne 'worker_problem' -or @($s.workers_with_problem).Count -ne 1) { throw 'Worker alert missing' }
Set-Content -LiteralPath $fixture -Value '{"error":"private-example"}' -Encoding UTF8
$s = Run-Check
if ($s.outcome -ne 'unknown' -or $s.alert -ne 'worker_problem') { throw 'Unknown state lost previous alert' }
$s = Run-Check
if ($s.alert -ne 'unknown') { throw 'Unavailable Hostinger alert missing' }
Write-Fixture ''
$s = Run-Check
if ($s.outcome -ne 'running' -or $s.alert) { throw 'Recovery failed' }
$events = Get-Content -LiteralPath (Join-Path $stateDir 'events.log') -Raw
if ($events -match 'private-example') { throw 'Raw provider data leaked into event log' }
Write-Output 'WORKER_MONITOR_FIXTURES_OK'
